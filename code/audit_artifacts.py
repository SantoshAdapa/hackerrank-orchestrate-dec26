"""Verify all submission artifacts together, including the nested trace and log."""

import csv
import hashlib
import io
import json
import re
from pathlib import Path
from zipfile import ZipFile

from pack_submission import CORE, TEXT, scan, verify_zip


def main():
    root = Path.cwd()
    output = (root / "output.csv").read_bytes()
    assert b"\r" not in output and not output.startswith(b"\xef\xbb\xbf")
    scan(output.decode("utf-8"), "output.csv")
    output_rows = list(csv.DictReader(io.StringIO(output.decode("utf-8"))))
    requests = list(csv.DictReader((root / "dataset/marketing_requests.csv").open(encoding="utf-8", newline="")))
    expected = {r["case_id"] for r in requests}
    assert len(output_rows) == len(expected) == 500 and {r["case_id"] for r in output_rows} == expected
    assert list(output_rows[0]) == (root / "dataset/output.csv").read_text(encoding="utf-8-sig").splitlines()[0].split(",")
    for row in output_rows:
        for key, cell in row.items():
            if key.endswith("_json"):
                value = json.loads(cell)
                assert isinstance(value, list) and all(isinstance(item, dict) for item in value)
                assert json.dumps(value, ensure_ascii=False, separators=(",", ":")) == cell

    verify_zip(root / "code.zip")
    with ZipFile(root / "code.zip") as z:
        members = set(z.namelist())
        trace_path = "evaluation/scored-traces.jsonl"
        report_names = ("evaluation.md", "usage_report.md")
        required = {"README.md", trace_path, "evaluation/release-manifest.json", *report_names,
                    *(f"evaluation/{name}" for name in report_names), *("code/" + name for name in CORE)}
        scored = [json.loads(x) for x in z.read(trace_path).decode().splitlines()]
        assert len(scored) == 500 and {v["case_id"] for v in scored} == expected
        model_cases = sum(bool(t["model_calls"]) for t in scored)
        assets = {}
        for t in scored:
            assert len(t["retrieval_calls"]) == 11
            for asset in t["media"]:
                if asset.get("asset_file") and asset.get("sha256"):
                    assets["evaluation/" + asset["asset_file"]] = asset["sha256"]
        assert members == required | assets.keys(), sorted(members - required - assets.keys())
        for path, dig in assets.items():
            payload = z.read(path)
            assert payload.startswith(b"\xff\xd8") and hashlib.sha256(payload).hexdigest() == dig
        for name in report_names:
            assert z.read(name) == z.read(f"evaluation/{name}")
        manifest = json.loads(z.read("evaluation/release-manifest.json"))
        assert manifest["output_sha256"] == hashlib.sha256(output).hexdigest()
        assert manifest["trace_sha256"] == hashlib.sha256(z.read(trace_path)).hexdigest()
        report = z.read("evaluation/evaluation.md").decode()
        sections = re.findall(r"^## (case_\d+) — (PASS|REVIEW|FAIL)\n", report, re.M)
        assert len(sections) == 500 and {ci for ci, _ in sections} == expected
        assert not any(state == "FAIL" for _, state in sections)
        assert report.count("- Optimality check:") == 500
        print(f"code.zip: {len(members)} approved members, {len(assets)} verified evidence images; "
              f"{len(scored)} scoped traces, {model_cases} model-use cases")

    log = (root / "log.txt").read_bytes()
    scan(log.decode("utf-8"), "log.txt")
    assert b"\r" not in log and b"SESSION START" in log
    labels = [b"User Prompt:", b"Agent Response Summary:", b"Actions:", b"Context:"]
    turn = log.rsplit(b"\n## [", 1)[-1]
    positions = [turn.index(k) for k in labels]
    assert positions == sorted(positions)
    verify_zip(root / "agent-trace.zip")
    verify_zip(root / "chat_transcript.zip", {"log.txt", "agent-trace.zip"})
    with ZipFile(root / "chat_transcript.zip") as outer:
        assert outer.read("log.txt") == log
        inner = outer.read("agent-trace.zip")
        assert inner == (root / "agent-trace.zip").read_bytes()
        with ZipFile(io.BytesIO(inner)) as z:
            items = z.namelist()
            assert z.testzip() is None and items
            for name in items:
                assert re.fullmatch(r"agent-trace/opencode/(ses_[a-zA-Z0-9]+)\.json", name)
                text = z.read(name).decode("utf-8")
                if Path(name).suffix in TEXT:
                    scan(text, name)
                data = json.loads(text)
                assert data["info"]["id"] == Path(name).stem and isinstance(data["messages"], list)
                assert b"Critical audit before upload" in log
                print(f"Trace identity verified, {len(data['messages'])} structured messages.")
    for path in ("output.csv", "code.zip", "agent-trace.zip", "chat_transcript.zip"):
        blob = (root / path).read_bytes()
        print(path, f"{len(blob):,} bytes", hashlib.sha256(blob).hexdigest())


if __name__ == "__main__":
    main()
