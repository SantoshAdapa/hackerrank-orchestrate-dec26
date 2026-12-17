"""Package the nine-case retest with the audited scores and replay inputs."""

import argparse
import hashlib
import json
import re
from collections import Counter
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from retest import dump, report


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write(path, text):
    path.write_text(text, encoding="utf-8", newline="\n")


def traces(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def slots(stage):
    log = (stage / "ollama-server.stderr.log").read_text(encoding="utf-8", errors="replace")
    return [(int(n), int(tokens)) for n, tokens in re.findall(
        r"new prompt, n_ctx_slot = (\d+), n_keep = \d+, task.n_tokens = ([1-9]\d*)", log)]


def verify_context(events, stage):
    measured = [e for e in events if e["input_tokens"] is not None]
    observed = slots(stage)
    if [(e["context_limit"], e["input_tokens"]) for e in measured] != observed:
        raise ValueError("Runner context disagrees with the call telemetry.")
    for event, (limit, _) in zip(measured, observed):
        event["runner_context_limit"] = limit


def diagnose(stage, old, diagnostic):
    events = [t["model_calls"][0] for t in traces(old / "live-traces.jsonl")]
    for e in events:
        e.update(thinking_requested=False, thinking_effective="not retained per call", context_limit=12288,
                 output_cap=1400 if e["case_id"] in {"case_132", "case_379", "case_267"} else 3200)
    verify_context(events, old)
    dump(stage / "pilot-call-diagnostics.json", events)
    dump(stage / "config-comparison.json", diagnostic)
    lines = ["# Why the pilot truncated", "",
             "Qwen3-VL 4B was the Thinking-weight variant. Ollama `/api/show` advertised `[false, true]` with "
             "default `true`. In a controlled comparison on the same version and digest, chat still emitted "
             "reasoning with `think:false`.", "",
             "| Same prompt | Endpoint | Stop | Prompt / context | Generated / cap | Reasoning chars | Visible chars | JSON keys matched |",
             "|---|---|---|---:|---:|---:|---:|---|"]
    for d in diagnostic["calls"]:
        transport = "raw generate, closed thinking block" if d["raw"] else "chat"
        lines.append(f"| {d['label']} | {transport} | {d['stop']} | {d['input']} / {d['context_limit']} | "
                     f"{d['generated']} / {d['output_cap']} | {d['thinking_chars']} | {d['visible_chars']} | {d['structured']} |")
    lines += ["", "The original full prompt still did not finish within 320 tokens in raw mode. On the unchanged "
              "watch prompt, raw mode took **12 generated tokens** versus **73** in chat. The retest combined this "
              "configuration fix with smaller schemas and task-specific prompts; it averaged **29.2 generated tokens**. "
              "No reasoning segment was emitted in the retest; this does not prove the model performed no internal computation.",
              "", "## Original pilot — per call", "",
              "Ollama reported 39,119 generated tokens across 15 metered attempts (2,608 average). Twelve stopped "
              "at 3,200 with **zero visible characters**. Metered inputs ranged from 627 to 5,241; runner logs "
              "confirmed a 12,288-token context, and the largest prompt plus its output cap was 8,441. The pilot "
              "did not retain reasoning lengths per call. The image-decode HTTP 400 was separate and did not recur "
              "after JPEG normalization.", "",
              "| Case · call type | Status / stop | Prompt / context cap | Thinking requested | Generated / cap | Visible chars |",
              "|---|---|---:|---|---:|---:|"]

    def show(value):
        return str(value) if value is not None else "—"

    for e in events:
        lines.append(f"| {e['case_id']} · {e['call_type']} | {e.get('stop_reason') or e['status']} | "
                     f"{show(e['input_tokens'])} / 12288 | off (actual not retained) | "
                     f"{show(e['output_tokens'])} / {e['output_cap']} | {show(e.get('visible_response_chars'))} |")
    lines += ["", "See [retest results](summary.md) and [cards and assets](review.html).", ""]
    write(stage / "diagnosis.md", "\n".join(lines))


README = """# Nine-case review and offline replay

Open `review.html` first. Click a case card or a thumbnail to inspect the
retained JPEG. `summary.md` contains the audited go/no-go; `diagnosis.md`
shows every original pilot call and the controlled configuration comparison.
The nine-case `predictions.csv` is not a scored-run output.

To replay using the included code, from this extracted directory:

```powershell
py -3 -m pip install -r code/requirements.txt
py -3 -X utf8 -B code/retest.py --dataset <repo-path>\\dataset --stage . --ffmpeg <ffmpeg-executable> --replay
```

Use the original kickoff inputs (not bundled), FFmpeg 7.1 as used in the
recorded run, and Pillow 13.0.0. Replay verifies the predictions byte-for-byte
and needs no server, model weights, account, or credentials. Different image
decoders can produce a cache miss, which fails without any inference call.

This packet is not a scored submission. Raw server logs, credentials, portable
executables, model weights, and local configuration are not included.
"""


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--stage", required=True, type=Path)
    p.add_argument("--pilot", required=True, type=Path)
    p.add_argument("--comparison", required=True, type=Path)
    p.add_argument("--archive", required=True, type=Path)
    args = p.parse_args()
    stage = args.stage
    if (stage / "predictions.csv").read_bytes() != (stage / "replay/predictions.csv").read_bytes():
        raise ValueError("A matching offline replay is required before packaging.")
    actual = read_json(stage / "calls.json")
    replayed = {e["case_id"]: e for e in read_json(stage / "replay/calls.json")}
    for e in actual:
        r = replayed[e["case_id"]]
        if e["cache_key"] != r["cache_key"] or r["status"] != "replay":
            raise ValueError("Replay did not hit the exact live call cache.")
        e.update(usable=r["usable"], check_note=r.get("check_note"))
    verify_context(actual, stage)
    rows = traces(stage / "traces.jsonl")
    ev = {e["case_id"]: e for e in actual}
    verdicts = Counter(re.findall(r"^## case_\d+ — (PASS|REVIEW|FAIL)$",
                                 (stage / "evaluation.md").read_text(encoding="utf-8"), re.M))
    if len(ev) != len(rows) or len(ev) != sum(verdicts.values()) or len(ev) != 9:
        raise ValueError("The diagnostic packet requires exactly nine cases.")
    report(stage, ev, ev, verdicts, {k: ev[k]["usable"] for k in ("case_132", "case_379")}, rows)
    dump(stage / "calls.json", actual)
    diagnose(stage, args.pilot, read_json(args.comparison))
    with (stage / "summary.md").open("a", encoding="utf-8", newline="\n") as fp:
        fp.write("\n[Truncation diagnosis and original per-call telemetry](diagnosis.md).\n\n"
                 "Review priority: the two peer photos (`case_68`, `case_72`) returned `image_id: none` with prose, "
                 "so the claims were dropped. `case_267` selected the correct delivery but altered its quote; the plan "
                 "used the exact caption. `case_318` returned a bundled-effect label; review the randomized assignment, "
                 "changed-element notes and scope on its card. The `case_379` follow-up test remains open despite its "
                 "passing visual check.\n\nOffline replay reproduced the nine predictions byte-for-byte with the "
                 "included response cache and no model calls.\n")
    write(stage / "README.md", README)
    fixed = ("README.md", "review.html", "summary.md", "diagnosis.md", "evaluation.md", "predictions.csv",
             "traces.jsonl", "calls.json", "response-cache.json", "pilot-call-diagnostics.json", "config-comparison.json")
    code = Path(__file__).resolve().parent
    with ZipFile(args.archive, "x", ZIP_DEFLATED) as archive:
        for name in fixed:
            archive.write(stage / name, name)
        for folder, suffix in (("cards", ".md"), ("assets", ".jpg")):
            for file in sorted((stage / folder).rglob(f"*{suffix}")):
                archive.write(file, file.relative_to(stage).as_posix())
        for file in sorted(code.rglob("*")):
            if file.is_file() and file.suffix in {".py", ".md", ".ps1", ".json", ".txt"} and "__pycache__" not in file.parts:
                archive.write(file, file.relative_to(code.parent).as_posix())
    with ZipFile(args.archive) as archive:
        if archive.testzip() is not None or len(read_json(stage / "response-cache.json")["responses"]) != 9:
            raise ValueError("Corrupt archive or incomplete response cache.")
        for t in rows:
            for media in t["media"]:
                if "asset_file" in media and hashlib.sha256(archive.read(media["asset_file"])).hexdigest() != media["sha256"]:
                    raise ValueError("Archive asset bytes do not match the recorded input.")
        print(f"Verified {len(archive.namelist())} files, nine cache records, and all staged asset hashes: {args.archive}")


if __name__ == "__main__":
    main()
