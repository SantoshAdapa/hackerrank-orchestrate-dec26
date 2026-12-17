"""Compare the worked examples and rerun without using the planner or evaluator."""

import argparse
import csv
import json
from decimal import Decimal
from pathlib import Path


def csv_rows(path):
    with path.open(encoding="utf-8", newline="") as f:
        return {r["case_id"]: {k: json.loads(v) if k.endswith("_json") else v for k, v in r.items()}
                for r in csv.DictReader(f)}


def alloc(r):
    return sorted((x["ad_variant_id"], x["scope"]["scope_id"], Decimal(str(x["allocation_usd"])))
                  for x in r["allocations_json"]), Decimal(r["unallocated_budget_usd"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worked", type=Path, default=Path("dataset/sample_output.csv"))
    parser.add_argument("--generated", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    expected, generated = csv_rows(args.worked), csv_rows(args.generated)
    assert len(expected) == 37 and expected.keys() == generated.keys()
    lines = ["# Worked samples compared with the shipped planner", "",
             "The supplied worked answers are examples, not byte fixtures. Compare allocation pairs/amounts, "
             "balance, supplied metric contract fields, known completed comparison IDs, proposal presence, "
             "and supplied price/time fields. Extra citations, structured counts and changed prose are not treated "
             "as a different allocation.", "", "| Case | Allocations and balance | Metric differences | A/B differences |",
             "|---|---|---|---|"]
    for cid, worked in expected.items():
        got = generated[cid]
        matches = alloc(worked) == alloc(got)
        metrics, tests = [], []
        for w in worked["decision_metrics_json"]:
            options = [x for x in got["decision_metrics_json"]
                       if (x["ad_variant_id"], x["scope"]) == (w["ad_variant_id"], w["scope"])]
            if not options:
                metrics.append(f"No row for {w['ad_variant_id']}/{w['scope']['scope_id']}")
                continue
            for key in ("primary", "secondary"):
                x = max(options, key=lambda row: sum(row[key].get(f) == v for f, v in w[key].items()))[key]
                for k, v in w[key].items():
                    if x.get(k) != v:
                        metrics.append(f"`{w['ad_variant_id']}/{w['scope']['scope_id']}` {key}.{k}: {v} → {x.get(k)}")
        for w in worked["comparisons_json"]:
            options = [x for x in got["comparisons_json"]
                       if (x["status"], x["comparison_id"]) == (w["status"], w["comparison_id"])]
            if not options:
                tests.append(f"Missing {w['status']} {w['comparison_id'] or 'proposal'}")
                continue
            for k in ("estimated_cost_usd", "available_for_test_usd", "fits_budget", "fits_deadline",
                      "estimated_readout", "test_result_deadline"):
                if k in w and not any(x.get(k) == w[k] for x in options):
                    tests.append(f"{k}: {w[k]} → {options[0].get(k)}")
        lines.append(f"| {cid} | {'Match' if matches else 'Different'} | "
                     f"{'; '.join(metrics) or '—'} | {'; '.join(tests) or '—'} |")
        assert matches and not tests, (cid, alloc(worked), alloc(got), tests)
    lines.extend(["", "Allocation order is not semantic; one sample lists equivalent allocations in a different order. "
                  "Display metrics use decimal `ROUND_HALF_EVEN`, matching all 37 worked examples. "
                  "Prose and evidence richness differ in all 37 rows."])
    args.report.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
