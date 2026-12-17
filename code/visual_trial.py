"""Bounded diagnostic for the 33 previously held clearances and absent-cue controls."""

import argparse
import json
from pathlib import Path

from evidence import requests_from
from local_runtime import OllamaRuntime
from main import run
from visual_verification import choose


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--dataset", type=Path, default=Path("dataset"))
    p.add_argument("--stage", type=Path, required=True)
    p.add_argument("--preflight", type=Path, required=True)
    p.add_argument("--baseline", type=Path, required=True)
    p.add_argument("--ffmpeg", required=True)
    args = p.parse_args()
    args.stage.mkdir(parents=True, exist_ok=True)
    ids = set()
    for line in (args.preflight / "traces.jsonl").read_text(encoding="utf-8").splitlines():
        t = json.loads(line)
        if not t["decision"]["allocations_json"] and t.get("model_assessment"):
            ids.add(t["case_id"])
    if len(ids) != 33:
        p.error("This trial requires exactly the 33 held creative cases.")
    rt = OllamaRuntime(args.stage / "response-cache.json")
    checks = []
    rows = {t["case_id"]: t for t in map(json.loads, (args.baseline / "scored-traces.jsonl").read_text(encoding="utf-8").splitlines())}
    for cid, wrong, cue, kind in (
        ("case_132", "still_2", "An Apple Watch close-up.", "creative_clearance_vision"),
        ("case_379", "frame_1", "A presenter seated behind an open laptop.", "served_video_window"),
    ):
        item = next(m for m in rows[cid]["media"] if m["image_id"] == wrong)
        reply, event = choose(rt, f"{cid}_absent", kind, cue, [(wrong, (args.baseline / item["asset_file"]).read_bytes())])
        checks.append({"case_id": cid, "asset": item["asset_file"], "expected": "none", "answer": reply, "call": event})
        print(f"Negative control {cid}: {reply}", flush=True)
    (args.stage / "negative-controls.json").write_text(json.dumps(checks, indent=2) + "\n", encoding="utf-8")
    if any(c["answer"] != {"image_id": "none"} for c in checks):
        print("An absent-cue control failed. Expanded visual clearance is disabled.", flush=True)
        return 2
    cases = [r for r in requests_from(args.dataset / "marketing_requests.csv") if r["case_id"] in ids]

    def progress(req, _, t):
        e = (t["model_calls"] or [{}])[0]
        print(f"{req['case_id']} {e.get('returned_image_id', 'not called')} {e.get('input_tokens')} / {e.get('output_tokens')}",
              flush=True)

    run(args.dataset, cases, args.stage / "trial-predictions.csv", args.stage / "traces.jsonl", args.ffmpeg, rt,
        on_case=progress, visual_policy={"diagnostic": True})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
