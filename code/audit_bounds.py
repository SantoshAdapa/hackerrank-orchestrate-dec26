"""Conservative authorization from a fixed partially-adjudicated cohort."""

import re
from decimal import Decimal


def separate_zero_check(request):
    return (request["secondary_metric"] == "first_attempt_assigned_test_link_share"
            and "require zero live-mode misroutes in the separate live-mode routing review" in request["question"].lower())


def fixed_cohort(request, deliveries, audit_by_delivery):
    q = request["question"]
    if "worst-case rate" not in q.lower() or request["secondary_operator"] != "<=":
        return {}
    counts = re.search(r"\bfixed (\d+)-\w+ cohort:\s+(\d+) have been adjudicated\b", q, re.I)
    findings = re.search(r"\brecords (\d+) \w+ among the (\d+) adjudicated\b", q, re.I)
    floor = re.search(r"at most (?:one|1) \w+.{0,70}\bdenominator stays (\d+)\b", q, re.I)
    if not counts or not findings or not floor:
        return {}
    total, reviewed = map(int, counts.groups())
    known, from_handoff = map(int, findings.groups())
    if not 0 < reviewed < total or from_handoff != reviewed or int(floor[1]) != total or known > reviewed:
        return {}
    pending = []
    for d in deliveries:
        row = audit_by_delivery.get(d["delivery_id"])
        if row and row["numerator"] is None and row["denominator"] == total and d["ad_source"] == "campaign":
            pending.append(d["delivery_id"])
    if len(pending) != 1:
        return {}
    # Largest feasible integer count. Presentation rounding must not raise a limit.
    limit_count = int(Decimal(request["secondary_limit_pct"]) * total / 100)
    return {pending[0]: {"known": known, "reviewed": reviewed, "total": total,
                          "unresolved": total - reviewed, "tolerance": limit_count - known,
                         "source_id": request["case_id"]}}
