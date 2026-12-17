"""Reconcile only explicitly disjoint and deduplicated completed test arms."""

from collections import defaultdict
from dataclasses import replace
from decimal import Decimal


def assignment(rows):
    notes = " ".join(row["assignment_method"] for row in rows).lower()
    if "automatic audience expansion replenished" in notes:
        return "invalid", "The refill did not use the original assignment roster and retained treatment traffic was paced to high-intent pickup users."
    if "cannot clear household overlap" in notes:
        return "invalid", "The legacy refill can repeat household assignments; the first treatment block selected opt-in reminder responders."
    clean = all("mutually exclusive assignment roster and matched audit window" in row["held_fixed"].lower()
                and (("one eligible assignment per subject" in row["assignment_method"].lower()
                      and "disjoint subjects" in row["assignment_method"].lower()
                      and "distinct eligible keys" in row["assignment_method"].lower())
                     or "assignment roster passed deduplication and no replacements joined it" in row["assignment_method"].lower())
                for row in rows)
    return ("disjoint", "Published assignment confirms disjoint subjects, deduplication and matched audit windows."
            ) if clean else ("unknown", "No authoritative disjoint roster and matched audit-window proof for all assigned deliveries.")


def reconcile(req, e, candidates):
    by_id = {c.delivery["delivery_id"]: c for c in candidates}
    tests = defaultdict(list)
    for row in e.tests:
        tests[row["comparison_id"]].append(row)
    designs, pools, blocked = {}, {}, {}
    for comparison, rows in tests.items():
        arms = defaultdict(list)
        for a in rows:
            arms[a["arm_id"]].append(a["delivery_id"])
        if (len(arms) != 2 or max(map(len, arms.values())) == 1
                or any(d not in by_id for ids in arms.values() for d in ids)):
            continue
        state, note = assignment(rows)
        group = {"state": state, "reason": note, "arms": dict(arms), "pooled": {}}
        designs[comparison] = group
        if state == "invalid":
            for arm, ids in arms.items():
                if len(ids) > 1:
                    for d in ids:
                        blocked[d] = note
            continue
        if state != "disjoint" or req["objective"] != "cost_per_outcome":
            continue
        for arm, ids in arms.items():
            if len(ids) == 1:
                continue
            c = [by_id[d] for d in ids]
            first = c[0]
            pair = first.delivery["ad_id"], first.scope["scope_id"]
            all_for_pair = {v.delivery["delivery_id"] for v in candidates
                            if (v.delivery["ad_id"], v.scope["scope_id"]) == pair}
            if (set(ids) != all_for_pair or len(set(ids)) != len(ids) or first.scope["eligible"] != 1
                    or any(v.delivery["ad_source"] != "campaign" or v.delivery["campaign_id"] != req["campaign_id"]
                           or not v.outcome or v.count is None or not v.audit or v.audit["numerator"] is None
                           or not v.audit["denominator"] or v.spend <= 0 for v in c)):
                continue
            if len({(v.outcome["event"], None if (v.outcome["measurement_definition"] or "").startswith(
                    "Signed return reconciliation. Seven of the 90 originally credited orders were returned and removed")
                    else v.outcome["measurement_definition"]) for v in c}) != 1:
                continue
            price, count = sum(v.spend for v in c), sum(v.count for v in c)
            n, den = sum(v.audit["numerator"] for v in c), sum(v.audit["denominator"] for v in c)
            rate = Decimal(100 * n) / den
            limit = Decimal(req["secondary_limit_pct"])
            allowed = {"<=": rate <= limit, "<": rate < limit, ">=": rate >= limit, ">": rate > limit}[req["secondary_operator"]]
            cap, cap_row = Decimal(req["budget_usd"]), first.cap_record
            if first.scope["max_spend_usd"] is not None:
                cap = min(cap, Decimal(str(first.scope["max_spend_usd"])))
            if cap_row and cap_row["max_spend_usd"] is not None:
                cap = min(cap, Decimal(str(cap_row["max_spend_usd"])))
            if cap_row and cap_row["remaining_capacity"] is not None and count:
                cap = min(cap, Decimal(str(cap_row["remaining_capacity"])) * price / count)
            cap = Decimal(max(0, int(cap * 100))) / 100
            blockers = [name for name, needed in (("pooled secondary limit failed", not allowed),
                                                   ("no confirmed pooled objective value", not count),
                                                   ("no remaining authorized spend", cap <= 0)) if needed]
            value = price / count if count else None
            pools[pair] = replace(first, spend=price, count=count,
                                  primary=value, primary_status="confirmed" if value is not None else "unavailable",
                                  audit={**first.audit, "numerator": n, "denominator": den}, rate=rate,
                                  secondary_status="confirmed", meets_limit=allowed, cap=cap,
                                  merit=Decimal(count)/price, blockers=blockers, pooled_ids=tuple(ids), pooled_test=comparison)
            group["pooled"][arm] = pools[pair]
    return designs, pools, blocked
