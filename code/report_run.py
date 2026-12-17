"""Measure archetype outcomes and validate the CSV contract for a completed run."""

import argparse
import csv
import io
import json
import re
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path

from archetypes import rollout_subtype
from dry_run import select_stratum
from evaluation.main import RawReview
from evidence import requests_from
from judgment import SETTLED_ZERO
from main import HEADERS
from numbers_policy import text


def run_archetype(req, trace, raw):
    label = select_stratum(req, raw)
    if trace["caption_clearances"] is not None:
        return "creative clearances — literal caption rule"
    if trace["model_routing"]["needs_model"]:
        return "creative clearances — bounded pixel check"
    if SETTLED_ZERO.search(req["question"]):
        return "settled-zero versus pending launch result"
    return rollout_subtype(req["question"]) if label == "other rollout" else label


def validate_output(path, requests):
    raw = path.read_bytes()
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8"), newline=""), strict=True)
    rows = list(reader)
    if tuple(reader.fieldnames or ()) != HEADERS or b"\r" in raw or raw.count(b"\n") != len(rows) + 1:
        raise ValueError("Expected the exact header and one UTF-8/LF physical line per CSV record.")
    ids = [r["case_id"] for r in rows]
    if set(ids) != set(requests) or len(ids) != len(requests):
        raise ValueError("Case ID coverage or uniqueness failed.")

    def required(row, names):
        if not set(names) <= row.keys():
            raise ValueError(f"Required JSON fields missing: {set(names) - row.keys()}")

    def invalid_number(value):
        raise ValueError(f"Non-finite JSON number {value}")

    for line in rows:
        cid = line["case_id"]
        if set(line) != set(HEADERS) or not line["rationale"].strip():
            raise ValueError(f"{cid}: malformed columns or empty rationale.")
        fields = {}
        for key in HEADERS[1:-1]:
            if key.endswith("_json"):
                items = json.loads(line[key], parse_float=Decimal, parse_constant=invalid_number)
                if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
                    raise ValueError(f"{cid}: {key} is not an array of objects.")
                fields[key] = items
        balance = Decimal(line["unallocated_budget_usd"])
        if not balance.is_finite() or balance < 0:
            raise ValueError(f"{cid}: invalid unallocated amount.")
        spend = Decimal(0)
        for item in fields["allocations_json"]:
            required(item, ("ad_variant_id", "scope", "allocation_usd"))
            required(item["scope"], ("scope_id",))
            value = Decimal(item["allocation_usd"])
            if value <= 0 or value * 100 != int(value * 100):
                raise ValueError(f"{cid}: allocation must be positive whole cents.")
            spend += value
        if spend + balance != Decimal(requests[cid]["budget_usd"]):
            raise ValueError(f"{cid}: allocations and balance do not sum to the requested budget.")
        for m in fields["decision_metrics_json"]:
            required(m, ("ad_variant_id", "scope", "primary", "secondary"))
            required(m["scope"], ("scope_id",))
            required(m["primary"], ("name", "value", "unit", "status"))
            required(m["secondary"], ("name", "value", "unit", "status", "operator", "limit", "meets_limit"))
            for cell in (m["primary"], m["secondary"]):
                if cell["status"] not in {"confirmed", "pending", "unavailable", "partial_window", "projected"}:
                    raise ValueError(f"{cid}: invalid metric status.")
            if m["secondary"]["meets_limit"] is not None and type(m["secondary"]["meets_limit"]) is not bool:
                raise ValueError(f"{cid}: secondary limit flag is neither boolean nor null.")
        for item in fields["creative_recommendations_json"]:
            required(item, ("ad_variant_id", "element", "proposed_change"))
        for item in fields["comparisons_json"]:
            required(item, ("status", "comparison_id", "arms", "varied", "held_fixed"))
            if any(not isinstance(item[k], list) or any(not isinstance(v, str) for v in item[k])
                   for k in ("arms", "varied", "held_fixed")):
                raise ValueError(f"{cid}: invalid comparison array fields.")
        for item in fields["evidence_refs_json"]:
            required(item, ("source_id", "detail"))
    return rows


def summarize(stage, dataset):
    requests = {r["case_id"]: r for r in requests_from(dataset / "marketing_requests.csv")}
    raw = RawReview(dataset)
    ep = stage / "evaluation"
    eval_text = (ep / "evaluation.md").read_text(encoding="utf-8")
    verdicts = dict(re.findall(r"^## (case_\d+) — (PASS|REVIEW|FAIL)$", eval_text, re.M))
    trace = {t["case_id"]: t for t in map(json.loads, (ep / "scored-traces.jsonl").read_text(encoding="utf-8").splitlines())}
    if set(requests) != set(verdicts) or set(requests) != set(trace) or len(requests) != 500:
        raise ValueError("Completed run lacks full verdict or trace coverage.")
    csv_path = stage / "output.csv"
    target = csv_path if csv_path.is_file() else ep / "scored-predictions.csv"
    validate_output(target, requests)
    counts = defaultdict(Counter)
    for cid, r in requests.items():
        st = counts[run_archetype(r, trace[cid], raw)]
        st["n"] += 1
        st[verdicts[cid]] += 1
        if Decimal(r["budget_usd"]) > 0:
            st["budget"] += 1
            st["abstain"] += not trace[cid]["decision"]["allocations_json"]
    elapsed = Decimal((stage / "wall-time-seconds.txt").read_text(encoding="ascii").strip())
    total = sum(counts.values(), Counter())
    elapsed_text = text(elapsed)
    lines = ["# Run 1 — 500-case baseline (not submission)", "",
             f"Verdicts: **{total['PASS']} PASS, {total['REVIEW']} REVIEW, {total['FAIL']} FAIL**. "
             f"Full abstentions: **{total['abstain']} / {total['budget']}** positive-budget cases.",
             f"Wall time: **{elapsed_text} s** including portable Ollama startup, generation, and independent evaluation.",
             "CSV checks passed: exact contract header, 500 distinct expected IDs, UTF-8/LF and one CSV record per line, "
             "valid JSON arrays and required fields, metric states, whole cents, and per-row budget reconciliation.", "",
             "Counts below are measured over all 500, not expanded from the dry slice. Primary archetypes are disjoint.", "",
             "| Archetype | Rows | PASS | REVIEW | FAIL | Abstain / positive budget |",
             "|---|---:|---:|---:|---:|---:|"]
    for label, st in sorted(counts.items()):
        lines.append(f"| {label} | {st['n']} | {st['PASS']} | {st['REVIEW']} | {st['FAIL']} | {st['abstain']} / {st['budget']} |")
    lines += ["", "Files: [baseline CSV](output.csv) and [independent baseline verdicts](evaluation/evaluation.md).", ""]
    (stage / "summary.md").write_text("\n".join(lines), encoding="utf-8", newline="\n")
    print("\n".join(lines))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--stage", required=True, type=Path)
    p.add_argument("--dataset", type=Path, default=Path("dataset"))
    args = p.parse_args()
    summarize(args.stage, args.dataset)


if __name__ == "__main__":
    main()
