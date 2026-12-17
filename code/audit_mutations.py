"""Exercise the actual final CSV evaluator on isolated, disposable single-field mutations."""

import argparse
import copy
import hashlib
import json
from decimal import Decimal
from pathlib import Path

from evaluation.main import RawReview, csv_rows, evaluate_case


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--dataset", type=Path, default=Path("dataset"))
    p.add_argument("--csv", required=True, type=Path)
    p.add_argument("--report", required=True, type=Path)
    a = p.parse_args()
    path = a.csv
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    _, request_rows = csv_rows(a.dataset / "marketing_requests.csv")
    requests = {r["case_id"]: r for r in request_rows}
    _, raw_csv = csv_rows(path)
    plans = {r["case_id"]: {k: json.loads(v) if k.endswith("_json") else v for k, v in r.items()} for r in raw_csv}
    raw = RawReview(a.dataset)
    targets = []

    def add(label, cid, mutate, required):
        targets.append((label, cid, mutate, required))

    # Deliberately omit the trace for both control and mutation, so a CSV/trace
    # mismatch cannot masquerade as catching one of the errors below.
    future = None
    for cid, req in requests.items():
        _, d, _ = raw.read_case(req)
        future = next((x["report_id"] for did in d for x in raw.group["outcome_reports"][did]
                       if x["reported_on"] > req["as_of"]
                       and x["report_id"] not in {r["source_id"] for r in plans[cid]["evidence_refs_json"]}), None)
        if future and evaluate_case(raw, req, plans[cid])[0] != "FAIL":
            break
    assert future
    add("Future citation", cid,
        lambda r: r["evidence_refs_json"].append({"source_id": future, "detail": "Claim cites a future snapshot."}),
        "after cutoff")
    metric_case = "case_49"
    add("Wrong denominator", metric_case,
        lambda r: r["decision_metrics_json"][0]["secondary"].__setitem__(
            "denominator", r["decision_metrics_json"][0]["secondary"]["denominator"] + 1),
        "secondary denominator is incorrect")
    add("Reversed operator", metric_case,
        lambda r: r["decision_metrics_json"][0]["secondary"].__setitem__(
            "operator", "<=" if r["decision_metrics_json"][0]["secondary"]["operator"] == ">=" else ">="),
        "secondary metric does not match")
    cid, i = next((c, i) for c, r in plans.items() for i, m in enumerate(r["decision_metrics_json"])
                  if m["secondary"]["value"] == 0 and m["secondary"]["status"] == "confirmed"
                  and evaluate_case(raw, requests[c], r)[0] != "FAIL")
    add("Measured zero replaced by null", cid,
        lambda r: r["decision_metrics_json"][i]["secondary"].__setitem__("value", None),
        "secondary metric does not match")
    missing_cid, missing_i = next((c, j) for c, r in plans.items() for j, m in enumerate(r["decision_metrics_json"])
                                 if m["secondary"]["value"] is None and m["secondary"]["status"] == "pending"
                                 and evaluate_case(raw, requests[c], r)[0] != "FAIL")
    add("Pending null replaced by measured zero", missing_cid,
        lambda r: r["decision_metrics_json"][missing_i]["secondary"].__setitem__("value", 0),
        "secondary metric does not match")
    cid = "case_82"

    def excess_shared(r):
        x = r["allocations_json"][0]
        x["allocation_usd"] = float(Decimal(str(x["allocation_usd"])) + Decimal(".01"))
        r["unallocated_budget_usd"] = str(Decimal(r["unallocated_budget_usd"]) - Decimal(".01"))

    add("Shared cap exceeded by one cent; budget reconciled", cid, excess_shared, "exceeds the latest shared cap")
    add("Unallocated balance off by one cent", metric_case,
        lambda r: r.__setitem__("unallocated_budget_usd", str(Decimal(r["unallocated_budget_usd"]) + Decimal(".01"))),
        "do not reconcile to the request budget")
    add("Fee omitted even though both arms are priced", "case_121",
        lambda r: next(c for c in r["comparisons_json"] if c["status"] == "proposed").__setitem__("estimated_cost_usd", 54),
        "does not match both arms and any one-time fee")

    lines = ["# Final CSV evaluator mutation checks", "", f"Input SHA-256: `{digest}`.", "",
             "Each control and mutation omits the production trace. A failure must contain the expected substantive "
             "finding, not merely a trace-versus-CSV mismatch.", "",
             "| Mutation | Case | Control | Mutant | Specific failure evidence |", "|---|---|---|---|---|"]
    for label, c, edit, required in targets:
        control = plans[c]
        mutant = copy.deepcopy(control)
        edit(mutant)
        assert control != mutant
        control_state, control_defects, *_ = evaluate_case(raw, requests[c], control)
        state, defects, *_ = evaluate_case(raw, requests[c], mutant)
        assert control_state != "FAIL", (c, control_defects)
        assert state == "FAIL" and any(required in text for text in defects), (label, c, defects)
        lines.append(f"| {label} | {c} | {control_state} | {state} | " +
                     " ".join(x for x in defects if required in x).replace("|", r"\|") + " |")
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
    a.report.parent.mkdir(parents=True, exist_ok=True)
    a.report.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
