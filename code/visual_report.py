"""Verify the reviewed policy against exact trial replies and write per-call telemetry."""

import argparse
import json
from pathlib import Path

from evaluation.main import run as evaluate
from evidence import requests_from
from local_runtime import OllamaRuntime
from main import run as generate


REJECTIONS = {
    "case_71": "Wrong cue: the selected runners are seen from behind, not forward-facing.",
    "case_86": "Wrong cue: a hand and a wrapper are visible, but the train rider is not.",
    "case_435": "Ambiguous: the selected shot shows a solo subject, but does not clearly establish the kitchen-counter setup.",
    "case_456": "Ambiguous: “Quick Share” is an overlay beside the device, not clearly a label on the visible device screen.",
}


def rows(path):
    return {r["case_id"]: r for r in map(json.loads, path.read_text(encoding="utf-8").splitlines())}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--dataset", type=Path, default=Path("dataset"))
    p.add_argument("--trial", required=True, type=Path)
    p.add_argument("--stage", required=True, type=Path)
    p.add_argument("--ffmpeg", required=True)
    args = p.parse_args()
    before = rows(args.trial / "traces.jsonl")
    neutral = json.loads((args.trial / "negative-controls.json").read_text(encoding="utf-8"))
    assert len(before) == 33 and all(a.get("answer") == {"image_id": "none"} for a in neutral)
    visual = json.loads(Path(__file__).with_name("reviewed_visual.json").read_text(encoding="utf-8"))
    requests = args.dataset / "marketing_requests.csv"
    subset = [r for r in requests_from(requests) if r["case_id"] in before]
    cache = args.trial / "response-cache.json"
    runtime = OllamaRuntime(cache, replay=True)
    out, trace = args.stage / "predictions.csv", args.stage / "traces.jsonl"
    generate(args.dataset, subset, out, trace, args.ffmpeg, runtime, visual_policy=visual)
    verdicts = evaluate(args.dataset, requests, out, args.stage / "evaluation.md", trace, args.stage / "cards", set(before))
    after = rows(trace)
    booked = {cid for cid, t in after.items() if t["decision"]["allocations_json"]}
    expected = {cid for cid, t in before.items() if (s := (t.get("model_assessment") or {})).get("selected_media")
                and s["visual_rule"] + "|" + s["selected_media"]["sha256"] in visual["verified"]}
    wrong = booked - expected
    lines = ["# Held creative clearances — visual trial and reviewed replay", "",
             f"33 held cases: **{len(booked)} resolved, {33-len(booked)} still abstained, {len(wrong)} wrongly cleared** "
             "against the independently inspected selections. No case was cleared by the raw trial alone.",
             "The model returned `none` on both known cue-absent controls. It also proposed two wrong and two ambiguous "
             "positive selections, which were not authorized. Five real calls returned `none`; three rules could not "
             "be decided from one frame without additional sequence or conflicting-address evidence.", "",
             f"Reviewed replay evaluator: {verdicts}. REVIEW on a funded visual case concerns independent comparison "
             "of every viable creative or a requested follow-up; it is not a mismatched file, scope, or cost.", "",
             "| Request | Raw reply | Input tokens | Output tokens | Reviewed result |",
             "|---|---|---:|---:|---|"]
    for n in neutral:
        call = n["call"]
        lines.append(f"| {call['case_id']} | none | {call['input_tokens']} | {call['output_tokens']} | Absent-cue control passed |")
    for cid, t in before.items():
        call = (t["model_calls"] or [{}])[0]
        response = call.get("returned_image_id") or ("no usable reply" if call else "not called")
        note = (REJECTIONS.get(cid) or "Funded after asset verification" if cid in booked else
                REJECTIONS.get(cid, "; ".join(after[cid]["gaps"]) or "Held"))
        selection = (t.get("model_assessment") or {}).get("selected_media")
        if selection:
            response = f"[{response}](../visual-trial/{selection['asset_file']})"
        lines.append(f"| [{cid}](cards/{cid}.md) | {response} | {call.get('input_tokens') or '—'} | "
                     f"{call.get('output_tokens') or '—'} | {note} |")
    lines += ["", "This report is diagnostic only. Its tokens are excluded from the final submission usage report.", ""]
    (args.stage / "summary.md").write_text("\n".join(lines), encoding="utf-8", newline="\n")
    print("\n".join(lines[:9]))
    if verdicts.get("FAIL") or wrong or booked != expected:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
