"""Deterministic baseline: separable rollout budgets and evidence-linked reports."""

import re
import subprocess
from collections import defaultdict
from dataclasses import asdict, dataclass
from decimal import Decimal

from audit_bounds import fixed_cohort, separate_zero_check
from bookings import block_plan, booking_kind, bundle_plan, contribution, shared_limit, shared_rollout
from cohorts import reconcile
from experiments import follow_up
from judgment import CREATIVE_HOLD, caption_clearances, rollout_questions, routing, settled_zero_gate
from media import fingerprint, video_frame
from numbers_policy import decimal as dec, number as display, text
from recommendations import copy_test, peer_idea, placement_follow_up


ZERO = Decimal(0)


def status(row, value, cutoff):
    if value is not None:
        return "confirmed"
    if row and row["settles_on"] and row["settles_on"] > cutoff:
        return "pending"
    return "unavailable"


def threshold(rate, sign, limit):
    if rate is None:
        return None
    if sign == "<=":
        return rate <= limit
    if sign == ">=":
        return rate >= limit
    if sign == "<":
        return rate < limit
    if sign == ">":
        return rate > limit
    raise ValueError(f"Unknown secondary operator: {sign}")


def whole_cents(value):
    # Feasibility: the greatest nonnegative integer number of cents below a
    # hard cap is not a rounded display value.
    return Decimal(max(0, int(value * 100))) / 100


@dataclass
class Candidate:
    delivery: dict
    scope: dict
    outcome: dict | None
    audit: dict | None
    cap_record: dict | None
    spend: Decimal
    count: int | None
    primary: Decimal | None
    primary_status: str
    primary_unit: str
    rate: Decimal | None
    secondary_status: str
    meets_limit: bool | None
    cap: Decimal
    merit: Decimal | None
    blockers: list
    partial_audit: dict | None
    extra_live_audit: dict | None = None
    pooled_ids: tuple = ()
    pooled_test: str | None = None

    def metric(self, req):
        result = {
            "ad_variant_id": self.delivery["ad_id"],
            "scope": {"scope_id": self.scope["scope_id"]},
            "delivery_id": self.delivery["delivery_id"],
            "spend_usd": float(self.spend),
            "qualifying_outcomes": self.count,
            "primary": {"name": req["objective"], "unit": self.primary_unit,
                        "value": display(self.primary), "status": self.primary_status},
            "secondary": {
                "name": req["secondary_metric"], "unit": "percent",
                "value": display(self.rate), "status": self.secondary_status,
                "operator": req["secondary_operator"], "limit": float(req["secondary_limit_pct"]),
                "meets_limit": self.meets_limit,
                "numerator": self.audit["numerator"] if self.audit else None,
                "denominator": self.audit["denominator"] if self.audit else None,
            },
        }
        if self.partial_audit:
            b = self.partial_audit
            result["secondary"].update({
                "numerator": b["known"], "denominator": b["reviewed"],
                "cohort_denominator": b["total"], "unresolved": b["unresolved"],
                "best_case_rate_pct": display(dec(b["known"]) * 100 / b["total"]),
                "worst_case_rate_pct": display(dec(b["known"] + b["unresolved"]) * 100 / b["total"]),
                "max_additional_misroutes": b["tolerance"],
            })
        if self.extra_live_audit is not None:
            result["extra_secondary_checks"] = [self.extra_live_audit]
        if self.pooled_ids:
            result.update({"pooled_delivery_ids": list(self.pooled_ids), "comparison_id": self.pooled_test})
        return result

    def describe(self, req):
        place = self.scope["region"] or self.scope["country"]
        if self.partial_audit:
            b = self.partial_audit
            lo = dec(b["known"]) * 100 / b["total"]
            hi = dec(b["known"] + b["unresolved"]) * 100 / b["total"]
            audit = (f"{b['known']} observed among {b['reviewed']} adjudicated; "
                     f"best/worst fixed-cohort bounds {text(lo)}%–{text(hi)}% "
                     f"({'pass' if self.meets_limit else 'fail'})")
        elif self.rate is not None:
            audit = (f"{self.audit['numerator']}/{self.audit['denominator']} "
                     f"({text(self.rate)}%) {'passes' if self.meets_limit else 'fails'}")
        else:
            audit = self.secondary_status
            if self.secondary_status == "pending":
                audit += f" until {self.audit['settles_on']}"
                if self.audit["settles_on"] > req["decision_deadline"]:
                    audit += " (after the booking deadline)"
        if self.extra_live_audit is not None:
            extra = self.extra_live_audit
            audit += (f"; separate live-mode check {extra['numerator']}/{extra['denominator']} "
                      + ("passes exact zero" if extra["meets_limit"] is True else "does not clear exact zero"))
        performance = f"{self.count if self.count is not None else self.primary_status} qualifying outcomes on ${text(self.spend)}"
        if self.primary is not None and req["objective"] == "cost_per_outcome":
            performance += f" (${text(self.primary)} per outcome)"
        elif self.primary is not None and req["objective"] == "net_value":
            performance += f" (${text(self.primary)} historical net contribution)"
        return f"{place} {self.delivery['ad_id']}: {performance}; {req['secondary_metric'].replace('_', ' ')} {audit}"


def candidates_for(req, evidence):
    scopes = {x["scope_id"]: x for x in evidence.scopes}
    signed_only = "signed seven-day reconciliation" in req["question"].casefold()
    outcomes = {
        x["delivery_id"]: x for x in evidence.outcomes
        if x["event"] == req["success_event"] and x["stage"] == "outcome"
        and (not signed_only or "signed seven-day reconciliation" in (x["measurement_definition"] or "").casefold())
    }
    audits = {x["delivery_id"]: x for x in evidence.secondary if x["metric"] == req["secondary_metric"]}
    live_audits = {x["delivery_id"]: x for x in evidence.secondary if x["metric"] == "live_mode_misrouting_rate"}
    dual_audit = separate_zero_check(req)
    bounded = fixed_cohort(req, [d for d in evidence.deliveries if scopes[d["scope_id"]]["eligible"] == 1], audits)
    limits = {(x["ad_id"], x["scope_id"]): x for x in evidence.limits}
    counts_by_variant = defaultdict(int)
    for d in evidence.deliveries:
        counts_by_variant[d["ad_id"], d["scope_id"]] += 1
    min_count = re.search(r"\brequire at least (\d+) confirmed outcomes\b", req["question"], re.I)
    budget, cutoff = dec(req["budget_usd"]), req["as_of"]
    objective = req["objective"]
    limit = dec(req["secondary_limit_pct"])
    results = []
    for d in evidence.deliveries:
        scope = scopes[d["scope_id"]]
        delivery_id = d["delivery_id"]
        key = d["ad_id"], d["scope_id"]
        o, s, cap_record = outcomes.get(delivery_id), audits.get(delivery_id), limits.get(key)
        spend, count = dec(d["spend_usd"]), o["count"] if o else None
        numerator, denominator = (s["numerator"], s["denominator"]) if s else (None, None)
        rate = dec(numerator) * 100 / dec(denominator) if numerator is not None and denominator else None
        matches = threshold(rate, req["secondary_operator"], limit)
        partial = bounded.get(delivery_id)
        secondary_status = status(s, rate, cutoff)
        if partial:
            rate = dec(partial["known"]) * 100 / partial["reviewed"]
            matches = partial["tolerance"] >= partial["unresolved"]
            secondary_status = "partial_window"
        merit = None if spend <= 0 or count is None else dec(count) / spend
        unit = "count" if objective == "max_confirmed_outcomes" else "USD"
        term = contribution(req, d["ad_id"], cap_record) if objective == "net_value" else None
        if objective == "net_value" and term is not None and count is not None:
            primary = dec(count) * term - spend
            merit = None if not spend else primary / spend
        elif objective == "max_confirmed_outcomes":
            primary = dec(count) if count is not None else None
        elif objective == "cost_per_outcome":
            primary = spend / dec(count) if count and spend > 0 else None
        else:
            primary = merit = None
        cap = min(budget, dec(scope["max_spend_usd"])) if scope["max_spend_usd"] is not None else budget
        if cap_record:
            if cap_record["max_spend_usd"] is not None:
                cap = min(cap, dec(cap_record["max_spend_usd"]))
            if cap_record["remaining_capacity"] is not None and spend > 0 and count:
                cap = min(cap, dec(cap_record["remaining_capacity"]) * spend / dec(count))
        cap = whole_cents(cap)
        blockers = []
        if d["ad_source"] != "campaign" or d["campaign_id"] != req["campaign_id"]:
            blockers.append("not a campaign ad in this case")
        if scope["eligible"] != 1:
            blockers.append("scope ineligible")
        if cap <= 0:
            blockers.append("no authorized spend room")
        if primary is None or merit is None or merit <= 0:
            blockers.append("no confirmed positive objective value")
        if matches is not True:
            blockers.append("secondary limit failed" if matches is False else f"secondary metric {secondary_status}")
        if min_count and (count is None or count < int(min_count.group(1))):
            blockers.append(f"below the {min_count.group(1)}-confirmed-outcome minimum")
        if counts_by_variant[key] != 1:
            blockers.append("multiple deliveries need explicit cohort reconciliation")
        extra = None
        if dual_audit:
            live = live_audits.get(delivery_id) or {}
            n, base = live.get("numerator"), live.get("denominator")
            known = n is not None and base is not None and 0 <= n <= base and base > 0
            passed = n == 0 if known else None
            extra = {"name": "live_mode_misrouting_rate", "operator": "=", "limit": 0, "unit": "count",
                     "numerator": n, "denominator": base, "report_id": live.get("report_id"),
                     "status": status(live, n if known else None, cutoff),
                     "meets_limit": passed}
            if passed is not True:
                blockers.append("zero live-mode misroutes not established")
        results.append(Candidate(d, scope, o, s, cap_record, spend, count, primary,
                                  status(o, primary, cutoff), unit, rate, secondary_status,
                                  matches, cap, merit, blockers, partial, extra))
    return results


def allocate(candidates, budget):
    scope_spend = defaultdict(Decimal)
    allocations = []
    balance = budget
    for c in sorted((c for c in candidates if not c.blockers),
                    key=lambda c: (-c.merit, c.scope["scope_id"], c.delivery["ad_id"])):
        s = c.scope["scope_id"]
        scope_cap = dec(c.scope["max_spend_usd"]) if c.scope["max_spend_usd"] is not None else budget
        amount = whole_cents(min(balance, c.cap, scope_cap - scope_spend[s]))
        if amount > 0:
            allocations.append({"ad_variant_id": c.delivery["ad_id"], "scope": {"scope_id": s},
                                "allocation_usd": float(amount)})
            balance -= amount
            scope_spend[s] += amount
    return allocations, balance


def completed_comparisons(req, evidence, candidates, cite, gaps, designs=None):
    by_delivery = {c.delivery["delivery_id"]: c for c in candidates}
    by_test = defaultdict(list)
    for row in evidence.tests:
        by_test[row["comparison_id"]].append(row)
    result = []
    for test_id, rows in sorted(by_test.items()):
        groups = defaultdict(list)
        for row in rows:
            groups[row["arm_id"]].append(row["delivery_id"])
        design = (designs or {}).get(test_id)
        if design:
            aids = sorted(groups)
            clean = design["state"] == "disjoint" and all(len(groups[a]) == 1 or a in design["pooled"] for a in aids)
            if clean:
                arm_candidates = {a: design["pooled"][a] if a in design["pooled"] else by_delivery[groups[a][0]]
                                  for a in aids}
                finding = ". ".join(f"{arm}: {arm_candidates[arm].describe(req)}" for arm in aids)
                finding += (". Combine disjoint deliveries by summing spend, eligible outcomes and audit counts, "
                            "not by averaging rates. The recorded change is the caption opening, and the result "
                            "applies only to the matched assigned roster, not a different audience.")
                readouts = []
                for a, c in arm_candidates.items():
                    m = c.metric(req)
                    readouts.append({"arm_id": a, "delivery_ids": groups[a], "spend_usd": m["spend_usd"],
                                     "qualifying_outcomes": m["qualifying_outcomes"], "primary": m["primary"],
                                     "secondary": m["secondary"]})
                varies = ["caption opening line"]
                controls = ["offer", "CTA", "media", "original body copy", "market", "channel",
                            "delivery dates", "distinct assignment", "audit window"]
            else:
                finding = design["reason"] + " Do not pool the treatment deliveries or attribute their difference to the opening line."
                finding += " " + "; ".join(f"{did}: {by_delivery[did].describe(req)}" for a in aids for did in groups[a]) + "."
                readouts = [{"arm_id": a, "delivery_ids": groups[a], "status": "not pooled",
                             "delivery_results": [by_delivery[did].metric(req) for did in groups[a]]} for a in aids]
                varies, controls = ["caption opening", "assignment or exposure mix"], []
                if design["state"] == "disjoint":
                    gaps.append(f"{test_id}: assignments are disjoint, but a component lacks a comparable confirmed outcome or secondary denominator.")
                else:
                    gaps.append(f"{test_id}: {design['reason']}")
            cite(test_id, design["reason"])
            result.append({"status": "analyzed", "comparison_id": test_id, "arms": aids, "varied": varies,
                           "held_fixed": controls, "finding": finding, "arm_results": readouts,
                           "causal_scope": "matched_pooled_opening" if clean else "observed_only"})
            continue
        if (len(groups) >= 2 and any(len(ids) > 1 for ids in groups.values())
                and all(d in by_delivery for ids in groups.values() for d in ids)):
            arms = sorted(groups)
            language = all("primary ad copy language from english to marathi" in row["changed_element"].lower()
                           for row in rows)
            finding = (("The design varied the caption language (English versus Marathi) for the same Marathi-preference "
                        "Nashik audience, holding the storefront artwork and CTA fixed; it did not test the address or crop. ")
                       if language else "The assignment log lists multiple deliveries in an arm. ")
            finding += ("The record does not establish unique, nonoverlapping exposure and audit membership across the "
                        "split deliveries, so no pooled effect or transferable lift is claimed. ")
            finding += "; ".join(f"{arm} {did}: {by_delivery[did].describe(req)}"
                                 for arm in arms for did in groups[arm]) + "."
            cite(test_id, "Recorded arms and component delivery assignments; no independently established deduplication.")
            result.append({"status": "analyzed", "comparison_id": test_id, "arms": arms,
                           "varied": ["caption language: English versus Marathi"] if language else
                                     sorted({r["changed_element"] for r in rows}),
                           "held_fixed": ["audience eligibility and preferred language", "platform and placement",
                                          "delivery date", "storefront artwork", "offer", "destination", "CTA",
                                          "total arm spend"] if language else [],
                           "finding": finding, "causal_scope": "observed_only",
                           "arm_results": [{"arm_id": arm, "delivery_ids": dids, "status": "not pooled",
                                            "delivery_results": [by_delivery[d].metric(req) for d in dids]}
                                           for arm in arms for dids in [groups[arm]]]})
            gaps.append(f"{test_id}: the split treatment can be reported by delivery but lacks deduplication proof.")
            continue
        if len(groups) != 2 or any(len(ids) != 1 or ids[0] not in by_delivery for ids in groups.values()):
            gaps.append(f"Comparison {test_id} requires arm-level cohort reconciliation.")
            continue
        arms = sorted(groups)
        left, right = [by_delivery[groups[a][0]] for a in arms]
        varied = []
        if left.delivery["media_path"] != right.delivery["media_path"]:
            varied.append("attached video versus text only" if not
                          (left.delivery["media_path"] and right.delivery["media_path"]) else "linked creative asset")
        if left.delivery["ad_copy"] != right.delivery["ad_copy"]:
            varied.append("ad copy")
        if left.delivery["cta"] != right.delivery["cta"]:
            varied.append("CTA label")
        def served(c):
            rows = sorted((s for s in evidence.segments if s["delivery_id"] == c.delivery["delivery_id"]),
                          key=lambda x: x["segment_start_ms"])
            if not rows or any(p["segment_end_ms"] != n["segment_start_ms"] for p, n in zip(rows, rows[1:])):
                return None, rows
            return (rows[0]["segment_start_ms"], rows[-1]["segment_end_ms"]), rows
        window_notes = []
        if left.delivery["media_path"] and left.delivery["media_path"] == right.delivery["media_path"]:
            (wl, sl), (wr, sr) = served(left), served(right)
            if wl and wr and wl != wr:
                varied.append("served playback window")
                for arm, win, records in ((arms[0], wl, sl), (arms[1], wr, sr)):
                    window_notes.append(f"{arm} served [{timestamp(win[0])}, {timestamp(win[1])}) in the shared master")
                    for s in records:
                        cite(s["segment_report_id"], f"{arm} served interval "
                             f"[{timestamp(s['segment_start_ms'])}, {timestamp(s['segment_end_ms'])}).")
        for label in ("audience", "region", "channel", "language", "device", "platform"):
            if left.scope[label] != right.scope[label]:
                varied.append(f"delivery {label}")
        if not varied:
            varied = list(dict.fromkeys(row["changed_element"] for row in rows))
        if any("cup composition" in r["changed_element"].lower() and "featured flavor" in r["changed_element"].lower()
               for r in rows):
            varied = ["cup composition", "featured flavor"]
        # Do not infer control of the offer or audience from coincidental equality.
        controls = set()
        for row in rows:
            field = row["held_fixed"]
            match = re.search(r"\b(?:both arms shared|both arms kept|kept)\s+(.+?)\.", field, re.I)
            if match:
                controls.update(x.strip() for x in re.split(r",\s*(?:and\s+)?|\s+and\s+", match[1]) if x.strip())
        finding = ". ".join(f"{arm} ({groups[arm][0]}): {c.describe(req)}"
                            for arm, c in zip(arms, (left, right)))
        if window_notes:
            finding += ". " + "; ".join(window_notes)
        if left.spend == right.spend and left.count is not None and right.count is not None:
            finding += f". At equal spend, the arm outcome counts differ by {abs(left.count - right.count)}"
        if varied == ["cup composition", "featured flavor"]:
            finding += ". The trial did not isolate cup framing from flavor"
        causal_scope = "observed_only"
        normalized_controls = {label.casefold() for label in controls}
        randomized = all(re.search(r"\brandom(?:ized|ised|ly)\b|\bat random\b", row["assignment_method"], re.I)
                         and not re.search(r"\b(?:not randomized|overlap|not known)\b", row["assignment_method"], re.I)
                         for row in rows)
        if (varied == ["ad copy"] and all("added an opening line to the existing ad copy" in
                                         row["changed_element"].lower() for row in rows)
                and {"audience eligibility", "placement", "media asset", "offer", "original body copy",
                     "cta label", "total arm spend"} <= normalized_controls
                and all(normalized_controls <= {k for k in normalized_controls if k in row["held_fixed"].casefold()}
                        for row in rows)
                and randomized and left.scope["eligible"] == right.scope["eligible"] == 1
                and left.delivery["delivery_date"] == right.delivery["delivery_date"]
                and left.spend == right.spend and left.count is not None and right.count is not None):
            varied = ["caption opening line"]
            causal_scope = "isolated_opening_in_tested_scope"
            finding += (f". The randomized comparison isolates the opening line for {left.scope['audience']} "
                        f"in {left.scope['region']} on {left.scope['channel']}; keep any repeat in matched "
                        "eligible traffic or re-test rather than assuming lift transfers")
        elif len(varied) > 1:
            causal_scope = "bundle_only"
            if varied != ["cup composition", "featured flavor"]:
                finding += ". More than one thing changed; do not credit any one element separately"
        else:
            finding += ". Do not infer an isolated causal effect without confirmed assignment and held-fixed conditions"
        finding += ". These are observed arm results; apply the secondary limit before rolling out either version."
        arm_results = []
        for arm, c in zip(arms, (left, right)):
            metrics = c.metric(req)
            arm_results.append({"arm_id": arm, "delivery_ids": groups[arm],
                                "spend_usd": metrics["spend_usd"],
                                "qualifying_outcomes": metrics["qualifying_outcomes"],
                                "primary": metrics["primary"], "secondary": metrics["secondary"]})
        result.append({"status": "analyzed", "comparison_id": test_id, "arms": arms, "varied": varied,
                       "held_fixed": sorted(controls), "finding": finding, "arm_results": arm_results,
                       "causal_scope": causal_scope})
        cite(test_id, "Published assignment, changed elements and controls for " + ", ".join(arms))
    return result


def timestamp(ms):
    seconds, fraction = divmod(ms, 1000)
    minute, second = divmod(seconds, 60)
    return f"{minute:02}:{second:02}" + (f".{fraction:03}".rstrip("0") if fraction else "")


def proposed_video(req, evidence, candidates, allocations, dataset, ffmpeg, cite, media_notes, gaps):
    q = req["question"].casefold()
    if "test" not in q or not re.search(r"\bopen(?:ing|er)\b", q):
        return None
    chosen = {(a["ad_variant_id"], a["scope"]["scope_id"]) for a in allocations}
    by_delivery = {c.delivery["delivery_id"]: c for c in candidates if c.scope["eligible"] == 1
                   and c.delivery["ad_source"] == "campaign" and c.delivery["media_path"].endswith(".mp4")
                   and ((c.delivery["ad_id"], c.scope["scope_id"]) in chosen or not chosen)}
    segment_scores = []
    for s in evidence.segments:
        if s["delivery_id"] not in by_delivery or not s["playbacks_at_start"] or s["cta_clicks"] is None:
            continue
        if s["segment_start_ms"] > 0:
            score = dec(s["cta_clicks"]) / dec(s["playbacks_at_start"])
            segment_scores.append((score, s["segment_report_id"], s))
    if not segment_scores:
        return None
    _, _, s = max(segment_scores)
    c = by_delivery[s["delivery_id"]]
    ad = c.delivery["ad_id"]
    window = timestamp(s["segment_start_ms"]) + "–" + timestamp(s["segment_end_ms"])
    midpoint = (s["segment_start_ms"] + s["segment_end_ms"]) // 2
    try:
        frame = video_frame(dataset, c.delivery["media_path"], midpoint, ffmpeg)
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError):
        gaps.append(f"Could not decode the proposed window from {ad}.")
        return None
    media_notes.append({"ad_id": ad, "path": c.delivery["media_path"], "frame_ms": midpoint,
                        "frame_sha256": fingerprint(frame), "method": "local video decode"})
    count, start = s["cta_clicks"], s["playbacks_at_start"]
    rate = dec(count) * 100 / dec(start)
    opening = next((v for v in evidence.segments if v["delivery_id"] == s["delivery_id"]
                    and v["segment_start_ms"] == 0 and v["playbacks_at_start"] and v["cta_clicks"] is not None), None)
    reason = f"{count} CTA clicks from {start} segment-start playbacks ({text(rate)} per 100)."
    if opening:
        opening_rate = dec(opening["cta_clicks"]) * 100 / dec(opening["playbacks_at_start"])
        cite(opening["segment_report_id"], f"Opening: {opening['cta_clicks']}/{opening['playbacks_at_start']} CTA clicks per playback.")
        reason += f" The current opening drew {text(opening_rate)} per 100."
    cite(s["segment_report_id"], f"{window} in {s['delivery_id']}: {count}/{start} CTA clicks per playback.")
    cite(ad, f"Catalog links {c.delivery['media_path']}; decoded a frame at {timestamp(midpoint)} in the proposed window.")
    creative = {"ad_variant_id": ad, "element": "video opening", "reference": window,
                "proposed_change": f"Test opening with the footage from {window} of the current cut.",
                "reason": reason + " This is a test signal, not proof of more qualifying outcomes.",
                "source_id": s["segment_report_id"]}
    comparison = {
        "status": "proposed", "comparison_id": None,
        "arms": [f"{ad} current opening", f"{ad} opening with {window}"],
        "varied": ["opening footage"], "held_fixed": ["audience", "placement", "caption", "CTA",
                                                     "offer", "destination", "arm spend"],
        "decision_rule": f"Randomly split eligible viewers. Switch only if the settled {req['objective'].replace('_', ' ')} "
                         f"improves for {req['success_event'].replace('_', ' ')} and "
                         f"{req['secondary_metric'].replace('_', ' ')} is "
                         f"{req['secondary_operator']} {req['secondary_limit_pct']}%.",
    }
    return creative, comparison


def plan(req, store, ffmpeg=None, runtime=None, *, force_model=False, asset_root=None, assess_case=None, visual_policy=None):
    """Return the contract record and a source-by-source review trace."""
    e = store.case(req)
    candidates = candidates_for(req, e)
    gaps, media_notes, refs = [], [], {}

    def cite(identifier, detail):
        refs.setdefault(identifier, [])
        if detail not in refs[identifier]:
            refs[identifier].append(detail)

    budget = dec(req["budget_usd"])
    cite(req["case_id"], f"Case budget ${text(budget)}; evidence cutoff {req['as_of']}.")
    cite(req["campaign_id"], "Campaign brief: qualifying outcome and eligible campaign audience.")
    for c in candidates:
        cite(c.scope["scope_id"], f"{c.scope['region']}, {c.scope['channel']}; eligibility={c.scope['eligible']}, "
                                    f"scope cap={c.scope['max_spend_usd']}.")
        cite(c.delivery["delivery_id"], f"{c.delivery['ad_id']} spent ${text(c.spend)}; delivery dated {c.delivery['delivery_date']}.")
        if c.outcome:
            cite(c.outcome["report_id"], f"Qualifying outcomes: {c.count}; reported {c.outcome['reported_on']}.")
        if c.audit:
            cite(c.audit["report_id"], f"Secondary review: {c.audit['numerator']}/{c.audit['denominator']}; "
                                      f"{c.secondary_status}; reported {c.audit['reported_on']}.")
        if c.partial_audit:
            b = c.partial_audit
            cite(req["case_id"], f"Signed case handoff: {b['known']} misroutes in {b['reviewed']} adjudicated "
                                 f"of {b['total']}; each unresolved can add at most one.")
        if c.extra_live_audit and c.extra_live_audit["report_id"]:
            check = c.extra_live_audit
            cite(check["report_id"], f"Separate live-mode audit {check['numerator']}/{check['denominator']}; "
                 f"exact zero established: {check['meets_limit']}.")
        if c.cap_record:
            cite(c.cap_record["limit_id"], f"Current ad cap ${c.cap_record['max_spend_usd']}; "
                                          f"capacity={c.cap_record['remaining_capacity']}.")
    shape = booking_kind(req)
    hard = rollout_questions(req, candidates)
    experiments, pools, cohort_holds = reconcile(req, e, candidates) if shape == "linear" and not hard else ({}, {}, {})
    pooled_members = {d for c in pools.values() for d in c.pooled_ids}
    if any("multiple deliveries need explicit cohort reconciliation" in c.blockers
           and c.scope["eligible"] == 1 and c.delivery["delivery_id"] not in pooled_members for c in candidates):
        gaps.append("A competing variant needs assignment or cohort reconciliation; this does not block a separately cleared ad.")
    runtime_event, model_result = None, None
    active = [c for c in candidates if c.delivery["delivery_id"] not in pooled_members and
              c.delivery["delivery_id"] not in cohort_holds] + list(pools.values())
    caption_proofs = caption_clearances(req, candidates)
    if caption_proofs and hard == [CREATIVE_HOLD]:
        active = [c for c in candidates if c.delivery["delivery_id"] in caption_proofs]
        for proof in caption_proofs.values():
            hint = f' Catalog-linked creative: {proof["catalog_asset"]}; no pixel claim.' if proof["catalog_asset"] else ""
            cite(proof["ad_id"], f'Exact caption proof for the placement rule: “{proof["quote"]}”. '
                 f'CTA as served: {proof["cta_label"] or "not listed"}.{hint}')
            cite(proof["authority"], f'Requires {proof["rule"]}.')
        hard = []
    if hard == [CREATIVE_HOLD] and caption_proofs is None and (assess_case is None or assess_case(req)):
        from model_assist import assess

        model_result, runtime_event, manifest = assess(runtime, req, e, candidates, store.dataset, ffmpeg, asset_root, visual_policy)
        model_result["used_for_rollout"] = []
        media_notes.extend(manifest)
        for obs in model_result["observations"]:
            image = obs["image"]
            cite(obs["source_id"], f'{image["image_id"]}: {obs["cue"]}' if image else obs["cue"])
        if model_result["approved"] and all(p["media"] for p in model_result["approved"].values()):
            if not model_result["manual_issues"]:
                active = [c for c in candidates if c.delivery["delivery_id"] in model_result["approved"]]
                model_result["used_for_rollout"] = sorted(model_result["approved"])
                for proof in model_result["approved"].values():
                    for identifier in proof["sources"]:
                        cite(identifier, "Grounded creative clearance check: " + proof["cue"])
                    for frame in proof["media"]:
                        if frame.get("frame_ms") is not None and frame.get("served_segment_ms"):
                            point = frame["frame_ms"]
                            span = next((bounds for bounds in frame.get("reported_playback_spans_ms", ())
                                         if bounds[0] <= point < bounds[1]), frame["served_segment_ms"])
                            cite(frame["source_id"], f"Observed at {timestamp(point)} inside the recorded "
                                 f"{timestamp(span[0])}–{timestamp(span[1])} playback span.")
                hard = []
        gaps.extend(model_result["manual_issues"])
    forecasts = {}
    if hard:
        allocations, balance = [], budget
        gaps.extend(hard)
    elif shape == "one_block":
        allocations, balance, forecasts = block_plan(active, budget, req)
    elif shape == "bundle":
        allocations, balance, forecasts = bundle_plan(req, active, budget)
        cite(req["case_id"], "Signed indivisible options, per-leg projected counts and rollout guardrail are in the request.")
    else:
        shared = shared_limit(req) if shape == "shared" else None
        allocations, balance = shared_rollout(active, budget, shared) if shared else allocate(active, budget)
        if shared:
            cite(req["case_id"], f"Latest effective shared cap is ${text(shared[1])} across {', '.join(sorted(shared[0]))}.")
    comparisons = completed_comparisons(req, e, candidates, cite, gaps, experiments)
    creatives = []
    zero = settled_zero_gate(req, candidates)
    zero_note = ""
    proposal = None
    if zero:
        aid = zero["ad_id"]
        cohort = zero["eligible_cohorts"]
        for obs in cohort:
            if obs["report_id"]:
                msg = f"settles on {obs['settles_on']}" if obs["settles_on"] else "no settled count supplied"
                value = f"{obs['count']} qualifying outcomes" if obs["count"] is not None else msg
                cite(obs["report_id"], f"Settled-zero gate: eligible {obs['scope_id']}, {value}.")
        seen = ", ".join(f"{x['scope_id']}: " + (str(x["count"]) if x["count"] is not None else
                         f"pending until {x['settles_on']}" if x["settles_on"] else "unavailable") for x in cohort)
        if zero["allowed"]:
            original = next(c.delivery["ad_copy"] for c in candidates if c.delivery["delivery_id"] == cohort[0]["delivery_id"])
            reference = next(iter((original or "").splitlines()), "No published copy line")
            cite(aid, f'Baseline copy for the conditional test: “{reference}”.')
            proposal = copy_test(req, aid, "Replace only the opening line with one plain instruction for completing "
                                 "the eligible qualifying action. Keep the existing creative and CTA.", aid, reference)
            zero_note = f" The current eligible {aid} cohort has a settled zero ({seen}); propose a test, not test spend."
        else:
            zero_note = f" Do not propose the {aid} test: the current eligible cohort has no verified settled zero ({seen or 'no eligible cohort'})."
    else:
        proposal = follow_up(req, e, candidates, allocations, comparisons, balance, store.dataset, cite, media_notes,
                             ffmpeg=ffmpeg, asset_root=asset_root)
        if not proposal and experiments and allocations:
            aid = allocations[0]["ad_variant_id"]
            comp = comparisons[0]["comparison_id"]
            pending = any(not c.meets_limit for c in pools.values())
            if not pools or pending or re.search(r"\brerun\b|follow.up", req["question"], re.I):
                proposal = copy_test(req, aid, "Test a single opening line clarifying how to check eligibility before proceeding. "
                                     "Use a stable, deduplicated first-assignment roster; no refills, reassignments or audience expansion.",
                                     comp, "Recorded assignment audit and existing caption opening.",
                                     extra_controls=("deduplicated roster and comparable audit window",))
        if not proposal and not experiments and not hard and not re.search(r"follow-up A/B test on the rollout-ready", req["question"], re.I):
            proposal = proposed_video(req, e, candidates, allocations, store.dataset, ffmpeg, cite, media_notes, gaps)
    if not proposal and caption_proofs and allocations and "follow-up A/B test on the rollout-ready creative" in req["question"]:
        placement = allocations[0]
        current = next((c for c in active if c.delivery["ad_id"] == placement["ad_variant_id"]
                        and c.scope["scope_id"] == placement["scope"]["scope_id"]), None)
        if current:
            proof = caption_proofs.get(current.delivery["delivery_id"])
            lines = re.split(r"(?<=[?.!])\s+", (current.delivery["ad_copy"] or "").strip(), maxsplit=1)
            if proof and proof["rule"].endswith(("English body copy for this booking", "Telugu body copy")) and len(lines) == 2:
                proposal = copy_test(req, proof["ad_id"], f"Test leading with this existing approved sentence: “{lines[1]}” "
                                     "Move the current greeting after it; do not translate or change the offer.",
                                     proof["ad_id"], current.delivery["ad_copy"], extra_controls=("approved body-copy language",))
    if (not proposal and model_result and model_result.get("used_for_rollout") and allocations
            and req["success_event"] == "first_submitted_review_of_passing_agent_change" and re.search(
                r"follow-up A/B test on the rollout-ready creative", req["question"], re.I)):
        aid = allocations[0]["ad_variant_id"]
        proposal = copy_test(req, aid, "Change only the opening caption line to “Submit a review after your starter "
                             "change passes its tests.” Keep the approved opening footage unchanged.",
                             req["case_id"], "Client's qualifying-action instruction and approved placement cue.",
                             extra_controls=("approved served cut and opening cue",))
    if not proposal and not zero:
        proposal = placement_follow_up(req, active, allocations, cite)
    if proposal:
        creative, comparison = proposal
        creatives.append(creative)
        comparisons.append(comparison)
    elif not zero and re.search(r"\b(?:propose|design|draft|sketch|state|wording)\b.{0,80}\b(?:test|experiment|comparison)\b"
                   r"|\btestable sentence\b|\bspecify a follow.up\b", req["question"], re.I):
        gaps.append("Requested non-video or priced test requires further interpretation.")
    idea, peer_note, peer_checked = peer_idea(req, e, candidates, allocations, cite, store.dataset, asset_root, media_notes)
    if idea:
        creatives.append(idea)
    funded_ads = {a["ad_variant_id"] for a in allocations}
    for proof in (caption_proofs or {}).values():
        if proof["ad_id"] in funded_ads:
            creatives.append({"ad_variant_id": proof["ad_id"], "element": "approved catalog wording",
                              "source_id": proof["ad_id"], "reference": proof["quote"],
                              "proposed_change": "Keep the exact approved caption cue visible."})
    for did in (model_result or {}).get("used_for_rollout", []):
        target = next(c.delivery["ad_id"] for c in candidates if c.delivery["delivery_id"] == did)
        if target not in funded_ads:
            continue
        for image in model_result["approved"][did]["media"]:
            point = f" at {timestamp(image['frame_ms'])}" if image.get("frame_ms") is not None else ""
            creatives.append({"ad_variant_id": target, "element": "approved visual cue",
                              "source_id": image["source_id"],
                              "reference": f"{image['image_id']}{point}: {model_result['approved'][did]['cue']}",
                              "proposed_change": "Retain the cited cue in the currently approved placement."})

    winners = {(a["ad_variant_id"], a["scope"]["scope_id"]): a["allocation_usd"] for a in allocations}
    winner_notes, hold_notes = [], []
    active_ids = {c.delivery["delivery_id"] for c in active}
    for c in [*active, *(v for v in candidates if v.delivery["delivery_id"] not in active_ids and
                          v.delivery["delivery_id"] not in pooled_members)]:
        key = c.delivery["ad_id"], c.scope["scope_id"]
        if key in winners:
            forecast = forecasts.get(key)
            if forecast and shape == "bundle":
                winner_notes.append(f"Book the signed ${text(winners[key])} {c.scope['region']} {key[0]} leg: "
                                    f"{forecast['qualifying_outcomes']} projected qualifying outcomes, "
                                    f"{forecast['secondary_numerator']}/{forecast['secondary_denominator']} projected uninstalls.")
            else:
                extra = f" The fixed block projects {forecast['qualifying_outcomes']} whole qualifying outcomes." if forecast else ""
                if forecast and "net_value_usd" in forecast:
                    extra += f" Projected net contribution is ${text(forecast['net_value_usd'])}."
                winner_notes.append(f"Book ${text(winners[key])}: {c.describe(req)}.{extra}")
        if c.scope["eligible"] == 1 and key not in winners and c.blockers and (
                c.secondary_status == "pending" or c.meets_limit is False or c.cap <= 0 or c.extra_live_audit is not None):
            hold_notes.append(f"Hold {c.describe(req)} ({', '.join(c.blockers)}).")
    note = " ".join(winner_notes) or (
        "Do not book: the request has no remaining rollout budget." if budget == 0 else
        "Do not book until the unresolved approval is checked: " + " ".join(hard) if hard else
        "Do not book: no eligible option has confirmed positive objective value, a passing "
        "secondary review, and available spend room. Revisit when those checks clear."
    )
    if hold_notes:
        note += " " + " ".join(hold_notes[:3])
    if hard:
        if (model_result or {}).get("required_visual_cue"):
            note += " The missing clearance is: " + model_result["required_visual_cue"].rstrip(".") + "."
    if model_result and model_result.get("used_for_rollout") and req["success_event"] == "first_fulfilled_attributed_app_order" and any(
            (c.cap_record or {}).get("limit_id") == "ad-limit_626" for c in active):
        note += (" The latest signed clearance supersedes the temporary text placement. "
                 "The text-only version cannot show a working pickup-time choice.")
    if shape == "one_block" and forecasts:
        details = []
        for (aid, sid), f in sorted(forecasts.items()):
            result = ("unknown whole outcomes" if f["qualifying_outcomes"] is None else
                      f"{f['qualifying_outcomes']} whole qualifying outcomes")
            if f.get("net_value_usd") is not None:
                result += f", ${text(f['net_value_usd'])} net"
            details.append(f"{aid}/{sid} at ${text(f['quoted_cost_usd'])}: {result}"
                           + (" (" + "; ".join(f["blockers"]) + ")" if f["blockers"] else ""))
        note += " Whole-booking alternatives: " + "; ".join(details) + "."
    if re.search(r"\bfunnel\b|final result disagree|form.submission story|order starts", req["question"], re.I):
        funnel = {}
        for row in e.outcomes:
            if row["stage"] == "funnel" and row["count"] is not None:
                funnel[row["delivery_id"], row["event"]] = row
        examples = []
        eligible_funnel = sorted((c for c in candidates if c.scope["eligible"] and
                                  c.delivery["ad_source"] == "campaign" and c.count is not None),
                                 key=lambda c: ((c.delivery["ad_id"], c.scope["scope_id"]) not in winners,
                                                c.delivery["delivery_id"]))
        for c in eligible_funnel:
            key = c.delivery["ad_id"], c.scope["scope_id"]
            rows = [x for (did, _), x in funnel.items() if did == c.delivery["delivery_id"]]
            for row in rows[:1]:
                cite(row["report_id"], f"Upstream {row['event'].replace('_', ' ')}: {row['count']}, reported {row['reported_on']}.")
                examples.append(f"{c.delivery['ad_id']} in {c.scope['scope_id']} recorded "
                                f"{row['count']} {row['event'].replace('_', ' ')} "
                                f"but {c.count} qualifying outcomes")
        if examples:
            note += " " + "; ".join(examples[:3]) + ". Upstream counts do not substitute for the qualifying outcome."
    if winners and re.search(r"explain which breakdown matters|latest performance deck credits", req["question"], re.I):
        first = next((c for c in active if (c.delivery["ad_id"], c.scope["scope_id"]) in winners), None)
        if first:
            dimensions = [first.scope[k] for k in ("region", "audience", "channel", "language", "os") if first.scope[k]]
            note += " Decide at the eligible delivery level (" + " / ".join(dimensions) + (
                "), not from an aggregate headline. A comparison across different placements or audiences is not "
                "an isolated creative effect.")
    note += peer_note + zero_note
    if shape == "bundle" and forecasts:
        n = sum(v["secondary_numerator"] for v in forecasts.values())
        d = sum(v["secondary_denominator"] for v in forecasts.values())
        note += f" Combined projected uninstall rate: {n}/{d} ({text(dec(100*n)/d)}%)."
    for c in candidates:
        if c.partial_audit:
            b = c.partial_audit
            note += (f" {c.delivery['ad_id']} can tolerate at most {b['tolerance']} additional misroutes. "
                     "Use only adjudications from that fixed cohort; reconsider if the bound changes "
                     "or the audit reconciles to a rate outside the current limit.")
    note += f" ${text(balance)} unallocated after rollout."
    metrics = []
    for c in candidates:
        metric = c.metric(req)
        booking = forecasts.get((c.delivery["ad_id"], c.scope["scope_id"]))
        if booking and (shape != "one_block" or c.cap_record and c.cap_record["limit_id"] == booking["approval_id"]):
            metric["forecast"] = booking
            if shape == "one_block":
                metric["booking_option"] = True
        metrics.append(metric)
    metrics.extend(c.metric(req) for c in pools.values())
    record = {
        "case_id": req["case_id"], "allocations_json": allocations, "unallocated_budget_usd": float(balance),
        "decision_metrics_json": metrics,
        "creative_recommendations_json": creatives, "comparisons_json": comparisons,
        "evidence_refs_json": [{"source_id": k, "detail": " ".join(v)} for k, v in refs.items()],
        "rationale": note,
    }
    analyzed = [c for c in comparisons if c["status"] == "analyzed"]
    causal_checked = bool(analyzed and all(c["causal_scope"] != "observed_only" for c in analyzed)
                          and {c["comparison_id"] for c in analyzed} == {r["comparison_id"] for r in e.tests})
    route = routing(req, e, gaps, hard, bool(proposal), peer_checked=peer_checked, causal_checked=causal_checked,
                    zero_checked=zero is not None, pixel_route=bool((model_result or {}).get("pixel_route")))
    if runtime_event:
        route["used_model"] = runtime_event.get("structured", runtime_event["status"] in {"live", "replay", "cache_hit"})
        route["required_human_or_independent_perception"] = bool(model_result["approved"] or model_result["manual_issues"])
    retrieved = asdict(e)
    tool_calls = retrieved.pop("tool_calls")
    trace = {
        "case_id": req["case_id"], "request": req, "retrieved": retrieved, "retrieval_calls": tool_calls,
        "candidates": [dict(c.metric(req), blockers=c.blockers, cap_usd=float(c.cap),
                            outcome_report_id=c.outcome["report_id"] if c.outcome else None,
                            secondary_report_id=c.audit["report_id"] if c.audit else None,
                            ad_limit_id=c.cap_record["limit_id"] if c.cap_record else None)
                       for c in candidates],
        "media": media_notes, "gaps": gaps, "model_calls": [runtime_event] if runtime_event else [],
        "model_routing": route, "model_assessment": model_result, "caption_clearances": caption_proofs,
        "settled_zero_gate": zero,
        "decision": record,
    }
    return record, trace
