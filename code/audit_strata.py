"""Build the fixed request-text stratification report from independent audit outputs."""

import argparse
import csv
import json
import re
from pathlib import Path


STRATA = {
    "Delivery efficiency / scope": r"where would the next spend be backed|latest performance deck credits",
    "Guardrail tradeoff": r"which creative earns the next",
    "Funnel disagreement": r"final result disagree|form.submission story|order starts",
    "Minimum mature evidence": r"require at least \d+ confirmed outcomes",
    "Spend and fulfillment caps": r"which additional spend can we actually use",
    "Dated shared cap": r"the shared cap covers",
    "Indivisible outcome block": r"no partial blocks",
    "Indivisible net value": r"full-budget alternatives",
    "Overlapping bundle": r"bundle overlaps",
    "Dated variable contribution": r"contribution terms published and effective",
    "Completed experiment / pooling / language": r"completed comparison|reported caption lift|assigned-arm readout|primary ad copy language",
    "Claim attribution": r"account team credits a single creative edit|what did the historical test isolate",
    "Peer / archived benchmark": r"benchmark|engagement target",
    "New creative brief": r"needs a brief for one new still-image ad",
    "Settled zero versus pending": r"only if .*settled count of zero",
    "Audit / floor / worst-case bound": r"audited rate must|first-attempt routing|worst-case rate",
    "Quoted test / rollout separation": r"media per arm|signed quote|signed test inventory|signed timeline|arms can report",
    "Served creative / caption clearance": r"placement approval requires|what can go live today|check the address visible",
    "Reconciled report overrides early data": r"signed seven-day reconciliation",
}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--dataset", type=Path, default=Path("dataset"))
    p.add_argument("--baseline", required=True, type=Path)
    p.add_argument("--final", required=True, type=Path)
    p.add_argument("--report", required=True, type=Path)
    a = p.parse_args()
    base = json.loads(a.baseline.read_text(encoding="utf-8"))
    final = json.loads(a.final.read_text(encoding="utf-8"))
    with (a.dataset / "marketing_requests.csv").open(encoding="utf-8", newline="") as f:
        reqs = {r["case_id"]: r for r in csv.DictReader(f)}
    selected = set()
    lines = ["# Independent raw-input re-derivation", "",
             "`audit_allocations.py` uses only the standard library, original CSV and SQLite databases, "
             "signed notes, and explicitly tagged qualitative observations. It neither imports nor calls "
             "the production planner or evaluator. It solves all 500; the table records a deterministic "
             "stratified cross-check rather than claiming all visual alternatives were proven.", "",
             "For each matching stratum, select up to six evenly spaced case IDs in numeric order, plus "
             "all original full abstentions. Exact placement and cents are compared separately from "
             "objective value. No flags or verdicts from the production evaluator enter the calculation.", "",
             "| Stratum | Population | Cases |", "|---|---:|---|"]
    for label, pattern in STRATA.items():
        ids = sorted((ci for ci, req in reqs.items() if re.search(pattern, req["question"], re.I)),
                     key=lambda ci: int(ci.split("_")[1]))
        count = min(len(ids), 6)
        pick = ids if len(ids) <= count else [ids[j * (len(ids) - 1) // (count - 1)] for j in range(count)]
        selected.update(pick)
        lines.append(f"| {label} | {len(ids)} | {', '.join(pick) or 'none'} |")
    abstained = {ci for ci, r in base.items() if not r["observed"]}
    selected.update(abstained)
    count = sum(final[ci]["exact_match"] for ci in selected)
    assert len(abstained) == 14 and len(selected) >= 60 and len(final) == 500
    lines.extend(["", f"**{len(selected)} distinct stratified cases**, including all {len(abstained)} original abstentions; "
                  f"final allocation agreement {count}/{len(selected)}. "
                  f"Of the 500 total, {sum(r['exact_match'] for r in final.values())} match on dollars and pairs.", "",
                  "## Original CSV disagreements", "",
                  "| Case | Independent plan (cents) | Original plan (cents) | Basis |",
                  "|---|---|---|---|"])
    for ci, r in base.items():
        if not r["exact_match"]:
            lines.append(f"| {ci} | `{r['independent']}` | `{r['observed']}` | {r['evidence']} |")
    lines.extend(["", "## Final CSV disagreements", ""])
    remaining = [(ci, r) for ci, r in final.items() if not r["exact_match"]]
    lines.extend([f"- {ci}: {r['independent']} vs {r['observed']}" for ci, r in remaining] or
                 ["None within the assessed feasible set. Visual results remain conditional on independently verified cues "
                  "or the explicitly supplied prior exact-asset observations."])
    lines.extend(["", "## Original full abstentions and disposition", "",
                  "See [abstention evidence](abstentions.md) for per-case raw records, decisive missing evidence, "
                  "and whether a supported plan exists. [Machine-readable re-derivations](final/independent-allocations.json) "
                  "provide the exact fractions and blockers for every scored case."])
    a.report.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    print(f"{len(selected)} unique stratified cases; {len(remaining)} final allocation differences")


if __name__ == "__main__":
    main()
