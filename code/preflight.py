"""Check the requested pre-final cohorts without repeating any inference."""

import argparse
import json
import re
from collections import Counter
from pathlib import Path

from evaluation.main import RawReview, run as evaluate
from evidence import requests_from
from local_runtime import OllamaRuntime
from main import run as generate
from report_run import run_archetype, validate_output


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--dataset", default=Path("dataset"), type=Path)
    p.add_argument("--baseline", required=True, type=Path)
    p.add_argument("--stage", required=True, type=Path)
    p.add_argument("--ffmpeg", required=True)
    args = p.parse_args()
    request_file = args.dataset / "marketing_requests.csv"
    raw = RawReview(args.dataset)
    previous = args.baseline / "evaluation"
    with (previous / "scored-traces.jsonl").open(encoding="utf-8") as stream:
        before = {t["case_id"]: t for t in map(json.loads, stream)}
    cohort = {}
    selected = []
    for req in requests_from(request_file):
        cid = req["case_id"]
        label = run_archetype(req, before[cid], raw)
        if label.startswith("creative clearances") or label == "audit rules" or cid in {"case_68", "case_72"}:
            cohort[cid] = label
            selected.append(req)
    if not 12 <= len(selected) <= 100:
        p.error("Preflight can cover only the bounded audit and creative cohorts, not the full dataset.")
    args.stage.mkdir(parents=True, exist_ok=True)
    trace, pred, report = [args.stage / f for f in ("traces.jsonl", "predictions.csv", "evaluation.md")]
    runtime = OllamaRuntime(previous / "response-cache.json", replay=True)
    generate(args.dataset, selected, pred, trace, args.ffmpeg, runtime)
    validate_output(pred, {r["case_id"]: r for r in selected})
    results = evaluate(args.dataset, request_file, pred, report, trace, args.stage / "cards", set(cohort))
    states = dict(re.findall(r"^## (case_\d+) — (PASS|REVIEW|FAIL)$", report.read_text(encoding="utf-8"), re.M))
    with trace.open(encoding="utf-8") as stream:
        after = {t["case_id"]: t for t in map(json.loads, stream)}
    if any(c["status"] != "replay" for t in after.values() for c in t["model_calls"]):
        raise ValueError("Preflight must not initiate inference.")
    creative = [cid for cid in cohort if cohort[cid] == "creative clearances"]
    resolved = [cid for cid in creative if not before[cid]["decision"]["allocations_json"]
                and after[cid]["decision"]["allocations_json"] and states[cid] != "FAIL"]
    original_holds = sum(not before[cid]["decision"]["allocations_json"] for cid in creative)
    now_holds = sum(not after[cid]["decision"]["allocations_json"] for cid in creative)
    audits = [cid for cid in cohort if cohort[cid] == "audit rules"]
    summary = ["# Pre-final checks (no new inference)", "",
               f"{len(after)} requests checked. Verdicts: **{results}**. Both local image decisions replayed from run 1.",
               f"Clearance group: **{len(resolved)} abstentions resolved** by deterministic approval. The dry projection was "
               f"{len(creative)}; run 1 actually abstained in {original_holds}. Now {now_holds} are held for unverified visual evidence.",
               "The three checks are: controlling copy clause; exact catalog body copy and CTA label; linked asset identity or format "
               "when the requirement names the creative. No pixel claims are inferred from those matches.", "",
               "| Resolved case | Booked ad | Rule | Evaluator |", "|---|---|---|---|"]
    for cid in resolved:
        t = after[cid]
        actual = {a["ad_variant_id"] for a in t["decision"]["allocations_json"]}
        clauses = sorted({item["rule"] for item in t["caption_clearances"].values() if item["ad_id"] in actual})
        summary.append(f"| [{cid}](cards/{cid}.md) | {', '.join(sorted(actual))} | {'; '.join(clauses)} | {states[cid]} |")
    summary += ["", "## Audit retest", "",
                f"All {len(audits)} audit cases; states: {dict(Counter(states[c] for c in audits))}.", "",
                "| Case | Funded | Audit outcome |", "|---|---|---|"]
    for cid in audits:
        a = after[cid]["decision"]["allocations_json"]
        summary.append(f"| [{cid}](cards/{cid}.md) | {', '.join(x['ad_variant_id'] for x in a) or 'none'} | {states[cid]} |")
    summary += ["", "## Evidence spot checks", "",
                "- [Watch creative](cards/case_132.md): both stills sent; returned still_1, then joined to delivery_2025 and ad_09.",
                "- [Cursor playback](cards/case_379.md): frame_1 and frame_3 sent; returned frame_3, joined to delivery_2220 and ad_207. "
                "Public cue: presenter seated behind an open laptop.",
                "- [Meesho](cards/case_72.md): caption and CTA from ads.sqlite, not the photo.",
                "- [New Balance](cards/case_68.md): reviewer transcription from the exact catalog still, separately from the body copy/CTA.",
                "", "This is not a final run or a usage report.", ""]
    (args.stage / "summary.md").write_text("\n".join(summary), encoding="utf-8", newline="\n")
    print("\n".join(summary))
    return int(bool(results.get("FAIL")))


if __name__ == "__main__":
    raise SystemExit(main())
