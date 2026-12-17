"""Stage and verify the submission archives without bundling data or caches."""

import argparse
import hashlib
import json
import os
import re
import shutil
from pathlib import Path, PurePosixPath
from zipfile import ZIP_DEFLATED, ZipFile


SENSITIVE = {
    "private key PEM": r"-----BEGIN (?:ENCRYPTED |RSA |EC |DSA |OPENSSH )?PRIVATE KEY-----",
    "OpenAI key": r"\bsk-(?:proj-|svcacct-)?[A-Za-z0-9_/-]{24,}",
    "GitHub token": r"\b(?:gh[pousr]_[A-Za-z0-9]{25,}|github_pat_[A-Za-z0-9_]{30,})",
    "AWS key": r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b",
    "Google API key": r"\bAIza[A-Za-z0-9_-]{35}\b",
    "Google OAuth token": r"\bya29\.[A-Za-z0-9_-]{25,}",
    "Slack token": r"\bxox[baprs]-[0-9A-Za-z-]{18,}",
    "literal bearer": r"(?i)\bBearer[ \t]+eyJ[A-Za-z0-9._-]{20,}",
    "JWT": r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{15,}",
    "cookie or password assignment": r"""(?i)\b(?:password|cookie|api[_-]?key)\s*[:=]\s*["'][A-Za-z0-9+/_=-]{24,}["']""",
}
SENSITIVE = {title: re.compile(pattern) for title, pattern in SENSITIVE.items()}
TEXT = {".py", ".ps1", ".md", ".txt", ".json", ".jsonl", ".csv", ".html"}
CORE = (
    "main.py", "release.py", "report_run.py", "dry_run.py", "archetypes.py",
    "evidence.py", "planner.py", "judgment.py", "audit_bounds.py",
    "bookings.py", "cohorts.py", "experiments.py", "recommendations.py", "numbers_policy.py", "media.py",
    "model_assist.py", "model_runtime.py", "local_runtime.py", "visual_verification.py",
    "reviewed_visual.json", "requirements.txt", "evaluation/main.py", "evaluation/oracles.py",
    "evaluation/timing.py", "evaluation/README.md", "README.md",
    "runtime-config.example.json",
)


README = """# December Orchestrate campaign planner

## Reproduce the submitted CSV and evaluator, offline

Supply the original kickoff `dataset/` separately. Use Python 3.11+,
Pillow 13.0.0, and FFmpeg 7.1 (the decoder used for the run).

```powershell
py -3 -m pip install -r code/requirements.txt
py -3 -X utf8 -B code/release.py --dataset <kickoff-dataset-path> --stage replay --output replay/output.csv --receipts evaluation/scored-traces.jsonl --ffmpeg <ffmpeg-executable> --replay
```

Offline replay reads the model reply receipts already present in the scored
agent traces. It reconstructs lookup state only in the new replay stage;
no cache or model weights are shipped. No inference server, API credentials,
or network calls are needed. Compare the output bytes or its SHA-256 to
`evaluation/release-manifest.json`.

The command also regenerates `replay/evaluation/evaluation.md`. To run the
evaluator by itself against the replay and its retrieval/asset trace:

```powershell
py -3 -X utf8 -B code/evaluation/main.py --dataset <kickoff-dataset-path> --requests <kickoff-dataset-path>/marketing_requests.csv --predictions replay/output.csv --trace replay/evaluation/scored-traces.jsonl --report replay/evaluation/recheck.md
```

On macOS/Linux use `python3` in place of `py -3`; use a locally installed
FFmpeg executable. [Example live runtime settings](code/runtime-config.example.json)
document the loopback-only Ollama setup. Offline receipts remove variability
from a live model or runtime change; see the final-run usage report for cost.

See [tool architecture and evaluation notes](code/README.md), the
[independent verdicts](evaluation/evaluation.md), and
[final-run usage](evaluation/usage_report.md). The top-level reports are
identical copies of those contract paths. `evaluation/assets/` contains only
retained decision evidence (sent stills or derived served frames and the
reviewed peer headline), not the supplied data directory.
"""


def dig(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def scan(text, label):
    found = [title for title, pattern in SENSITIVE.items() if pattern.search(text)]
    if found:
        raise ValueError(f"Potential credentials in {label}: {', '.join(found)} (values omitted)")


def scan_path(path):
    if path.suffix.lower() in TEXT:
        scan(path.read_text(encoding="utf-8-sig"), str(path))


def verify_zip(archive_path, expected=None):
    with ZipFile(archive_path) as archive:
        names = archive.namelist()
        if archive.testzip() is not None or len(names) != len(set(names)):
            raise ValueError("ZIP checksum or unique member validation failed.")
        if expected is not None and set(names) != expected:
            raise ValueError("ZIP root layout failed.")
        for name in names:
            p = PurePosixPath(name)
            if p.is_absolute() or ".." in p.parts:
                raise ValueError("Unsafe archive member name.")
            if p.suffix.lower() in TEXT:
                scan(archive.read(name).decode("utf-8-sig"), name)


def zip_tree(source, destination):
    with ZipFile(destination, "x", ZIP_DEFLATED) as archive:
        for path in sorted(source.rglob("*")):
            if path.is_file():
                if path.is_symlink():
                    raise ValueError("Not packaging symlinks.")
                scan_path(path)
                archive.write(path, path.relative_to(source).as_posix())
    verify_zip(destination)


def code_zip(repo, final, stage, destination):
    out = repo / "output.csv"
    area = final / "evaluation"
    manifest = json.loads((area / "release-manifest.json").read_text(encoding="utf-8"))
    if (manifest["cases"] != 500 or manifest["label"] != "final" or manifest["verdicts"].get("FAIL")
            or manifest["output_sha256"] != dig(out) or manifest["trace_sha256"] != dig(area / "scored-traces.jsonl")):
        raise ValueError("Not an accepted final run, or the root CSV differs from its manifest.")
    report = (area / "evaluation.md").read_text(encoding="utf-8")
    verdicts = re.findall(r"^## (case_\d+) — (PASS|REVIEW|FAIL)\n(.*?)(?=^## |\Z)", report, re.M | re.S)
    if (len(verdicts) != 500 or len({r[0] for r in verdicts}) != 500
            or any(not reason.strip().startswith("- ") for _, _, reason in verdicts)):
        raise ValueError("The evaluator must give one reasoned verdict for each scored request.")
    stage.mkdir(parents=True, exist_ok=False)
    (stage / "evaluation").mkdir()
    (stage / "README.md").write_text(README, encoding="utf-8", newline="\n")
    for path in CORE:
        dest = stage / "code" / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(repo / "code" / path, dest)
    for name in ("evaluation.md", "usage_report.md", "scored-traces.jsonl", "release-manifest.json"):
        dest = stage / "evaluation" / name
        shutil.copyfile(area / name, dest)
        if name.endswith(".md"):
            shutil.copyfile(area / name, stage / name)
    if (area / "assets").is_dir():
        shutil.copytree(area / "assets", stage / "evaluation/assets")
    zip_tree(stage, destination)
    with ZipFile(destination) as archive:
        for n in archive.namelist():
            parts = PurePosixPath(n).parts
            if any(x in parts for x in {"dataset", "review-packet", "venv", ".venv", "__pycache__", ".git"}) \
                    or n.endswith((".zip", ".csv", ".pyc")) or "cache" in PurePosixPath(n).name.lower():
                raise ValueError(f"Disallowed code ZIP entry: {n}")
    print(f"Validated and secret-scanned {destination}; SHA-256 {dig(destination)}")


def normalize_export(data):
    login = os.environ.get("USERNAME", "")
    if isinstance(data, str):
        if login:
            data = re.sub(rf"(?i)([\\/])Users([\\/]){re.escape(login)}(?=[\\/])",
                          r"\1Users\2[redacted]", data)
            data = re.sub(rf"(?i)([\\/])Users([\\/])([\\/]){re.escape(login)}(?=[\\/])",
                          r"\1Users\2\3[redacted]", data)
        return re.sub(r"\bssh-ed25519 [A-Za-z0-9+/=]{40,}", "[local public key redacted]", data)
    if isinstance(data, list):
        return [normalize_export(x) for x in data]
    if isinstance(data, dict):
        return {normalize_export(k): normalize_export(v) for k, v in data.items()}
    return data


def transcript_zip(repo, exported, stage, session):
    data = json.loads(exported.read_text(encoding="utf-8-sig"))
    if (not isinstance(data, dict) or data.get("info", {}).get("id") != session
            or not isinstance(data.get("messages"), list) or not data["messages"]):
        raise ValueError("This is not the selected challenge session.")
    trace = stage / "agent-trace" / "opencode" / f"{session}.json"
    trace.parent.mkdir(parents=True, exist_ok=False)
    trace.write_text(json.dumps(normalize_export(data), ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    scan_path(repo / "log.txt")
    scan_path(trace)
    inner = repo / "agent-trace.zip"
    with ZipFile(inner, "x", ZIP_DEFLATED) as archive:
        archive.write(trace, trace.relative_to(stage).as_posix())
    verify_zip(inner, {f"agent-trace/opencode/{session}.json"})
    outer = repo / "chat_transcript.zip"
    with ZipFile(outer, "x", ZIP_DEFLATED) as archive:
        archive.write(repo / "log.txt", "log.txt")
        archive.write(inner, "agent-trace.zip")
    verify_zip(outer, {"log.txt", "agent-trace.zip"})
    print(f"Validated and secret-scanned {outer}; SHA-256 {dig(outer)}")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sp = p.add_subparsers(dest="kind", required=True)
    c = sp.add_parser("code")
    c.add_argument("--repo", default=Path.cwd(), type=Path)
    c.add_argument("--run", type=Path, required=True)
    c.add_argument("--stage", type=Path, required=True)
    c.add_argument("--destination", type=Path, default=Path("code.zip"))
    t = sp.add_parser("transcript")
    t.add_argument("--repo", default=Path.cwd(), type=Path)
    t.add_argument("--exported", type=Path, required=True)
    t.add_argument("--stage", type=Path, required=True)
    t.add_argument("--session", required=True)
    args = p.parse_args()
    if args.kind == "code":
        code_zip(args.repo, args.run, args.stage, args.destination)
    else:
        if not re.fullmatch(r"ses_[a-zA-Z0-9]+", args.session):
            p.error("Pass the exact OpenCode session ID.")
        transcript_zip(args.repo, args.exported, args.stage, args.session)


if __name__ == "__main__":
    main()
