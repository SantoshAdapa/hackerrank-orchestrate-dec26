"""Independent baseline evaluator: read raw inputs, not the planner's helpers."""

import argparse
import csv
import hashlib
import json
import re
import sqlite3
from collections import Counter, defaultdict
from datetime import date, timedelta
from fractions import Fraction
from pathlib import Path

if __package__:
    from . import oracles
    from .timing import verify_signed_timing
else:
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import oracles
    from timing import verify_signed_timing

from numbers_policy import decimal, half_even, text


HEADER = (
    "case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
    "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale",
)
SOURCES = {
    "delivery_report": "delivery_id", "case_scopes": "scope_id", "ads": "ad_id",
    "outcome_reports": "report_id", "secondary_reports": "report_id",
    "ad_limits": "limit_id", "ab_tests": "comparison_id",
    "video_segment_metrics": "segment_report_id",
}
ARCHETYPES = {
    "peer / archive benchmark": r"\bpeer\b|benchmark|engagement target",
    "causal / A/B comparison": r"\ba/b\b|trial|completed (?:comparison|test)|credit|isolate|caused",
    "funnel discrepancy": r"final result disagree|form.submission story|order starts|installs.{0,70}(?:first order|workflow)",
    "audit threshold": r"audited rate must|quality floor|worst.case rate|routing audit",
    "test price / timing": r"\b(?:per.arm|each arm|signed quote|estimated cost|readout by|settle by|result by)\b",
    "fixed booking / shared cap": r"no partial blocks|full.budget alternatives|bundle overlaps|shared cap",
    "creative approval / perception": r"placement approval|production rule|served (?:cut|playback)|timestamp|artwork clearance",
    "minimum outcome evidence": r"require at least \d+ confirmed outcomes",
    "net-value objective": None,
}


def matches(req):
    tags = [k for k, p in ARCHETYPES.items() if p and re.search(p, req["question"], re.I)]
    if req["objective"] == "net_value":
        tags.append("net-value objective")
    return tags or ["standard rollout / other"]


def exact(value):
    return Fraction(str(value))


def near(reported, expected):
    return reported is None if expected is None else reported is not None and decimal(reported) == half_even(expected)


def csv_rows(path):
    with path.open(encoding="utf-8", newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        return tuple(reader.fieldnames or ()), list(reader)


class RawReview:
    def __init__(self, root):
        self.root = root.resolve()
        self.by_id = defaultdict(list)
        self.group = {}
        keys = {
            "case_scopes": "case_id", "delivery_report": "scope_id", "outcome_reports": "delivery_id",
            "secondary_reports": "delivery_id", "video_segment_metrics": "delivery_id",
            "ad_limits": "scope_id", "ab_tests": "delivery_id", "ads": "ad_id",
        }
        for table, identifier in SOURCES.items():
            path = root / f"{table}.sqlite"
            connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
            connection.row_factory = sqlite3.Row
            indexed = defaultdict(list)
            try:
                for row in connection.execute("SELECT * FROM " + table):
                    raw = dict(row)
                    self.by_id[raw[identifier]].append(raw)
                    indexed[raw[keys[table]]].append(raw)
            finally:
                connection.close()
            self.group[table] = indexed

    def read_case(self, req):
        cutoff, total_budget = req["as_of"], exact(req["budget_usd"])
        scopes = {x["scope_id"]: x for x in self.group["case_scopes"][req["case_id"]]}
        deliveries = [d for sid in scopes for d in self.group["delivery_report"][sid]
                      if d["delivery_date"] <= cutoff]
        repeat = Counter((d["ad_id"], d["scope_id"]) for d in deliveries)
        candidates = {}
        comparison_rows = defaultdict(list)

        def outcome_snapshot(delivery_id):
            valid = []
            for raw in self.group["outcome_reports"][delivery_id]:
                if raw["event"] != req["success_event"] or raw["stage"] != "outcome" or raw["reported_on"] > cutoff:
                    continue
                if ("signed seven-day reconciliation" in req["question"].lower()
                        and "signed seven-day reconciliation" not in (raw["measurement_definition"] or "").lower()):
                    continue
                valid.append(raw)
            return max(valid, key=lambda row: row["reported_on"], default=None)

        def secondary_snapshot(delivery_id):
            rows = [raw for raw in self.group["secondary_reports"][delivery_id]
                    if raw["metric"] == req["secondary_metric"] and raw["reported_on"] <= cutoff]
            return max(rows, key=lambda row: row["reported_on"], default=None)

        def reading_state(row, known):
            if known is not None:
                return "confirmed"
            return "pending" if row and (row["settles_on"] or "") > cutoff else "unavailable"

        # Independently reconstruct the bounded handoff; do not import the planner's rule parser.
        bounds = {}
        wording = req["question"].lower()
        if "worst-case rate" in wording and req["secondary_operator"] == "<=":
            stated_size = re.search(r"fixed ([0-9]+)-[\w]+ cohort", wording)
            adjudicated = re.search(r"([0-9]+) have been adjudicated", wording)
            observed = re.search(r"handoff records ([0-9]+) \w+ among the ([0-9]+) adjudicated", wording)
            denominator = re.search(r"denominator stays ([0-9]+)", wording)
            if (all((stated_size, adjudicated, observed, denominator))
                    and re.search(r"each unresolved \w+ can add at most (one|1)", wording)):
                total, seen = int(stated_size[1]), int(adjudicated[1])
                actual = int(observed[1])
                if 0 < seen < total and seen == int(observed[2]) and total == int(denominator[1]) and actual <= seen:
                    audits = {d["delivery_id"]: secondary_snapshot(d["delivery_id"])
                              for d in deliveries if scopes[d["scope_id"]]["eligible"] == 1}
                    pending = [did for did, audit in audits.items() if audit and
                               audit["numerator"] is None and audit["denominator"] == total]
                    if len(pending) == 1:
                        below = Fraction(100 * actual, total)
                        above = Fraction(100 * (actual + total - seen), total)
                        tolerance = (exact(req["secondary_limit_pct"]) * total) // 100 - actual
                        bounds[pending[0]] = (actual, seen, total, below, above, tolerance)

        for d in deliveries:
            did = d["delivery_id"]
            aid, sid = d["ad_id"], d["scope_id"]
            ad, scope = self.group["ads"][aid][0], scopes[sid]
            outcome, secondary = outcome_snapshot(did), secondary_snapshot(did)
            obs = outcome["count"] if outcome else None
            if secondary and secondary["numerator"] is not None and secondary["denominator"] > 0:
                rate = Fraction(100 * secondary["numerator"], secondary["denominator"])
            else:
                rate = None
            limit = exact(req["secondary_limit_pct"])
            accept = None
            if rate is not None:
                accept = {"<=": rate <= limit, ">=": rate >= limit, "<": rate < limit,
                          ">": rate > limit}[req["secondary_operator"]]
            observed_num = secondary["numerator"] if secondary else None
            observed_den = secondary["denominator"] if secondary else None
            partial = bounds.get(did)
            risk_status = reading_state(secondary, rate)
            if partial:
                observed_num, observed_den = partial[:2]
                rate = Fraction(100 * observed_num, observed_den)
                accept, risk_status = partial[4] <= limit, "partial_window"
            price = exact(d["spend_usd"])
            weight = Fraction(obs) / price if obs is not None and price else None
            restrictions = [x for x in self.group["ad_limits"][sid] if x["ad_id"] == aid
                            and max(x["reported_on"], x["effective_on"]) <= cutoff]
            cap_row = max(restrictions, key=lambda x: (x["effective_on"], x["reported_on"], x["limit_id"]),
                          default=None)
            objective = req["objective"]
            if objective == "max_confirmed_outcomes":
                value = Fraction(obs) if obs is not None else None
            elif objective == "net_value":
                term = oracles.value_per_outcome(req, aid, cap_row)
                value = obs * term - price if obs is not None and term is not None else None
                weight = value / price if value is not None and price else None
            else:
                value = price / obs if obs and price else None
            scope_cap = total_budget if scope["max_spend_usd"] is None else exact(scope["max_spend_usd"])
            cap = min(scope_cap, total_budget)
            if cap_row and cap_row["max_spend_usd"] is not None:
                cap = min(cap, exact(cap_row["max_spend_usd"]))
            if cap_row and cap_row["remaining_capacity"] is not None and obs and price:
                cap = min(cap, cap_row["remaining_capacity"] * price / obs)
            cap = Fraction(int(cap * 100), 100)
            minimum = re.search(r"require at least ([0-9]+) confirmed outcomes", req["question"].lower())
            authorized = scope["eligible"] == 1 and ad["ad_source"] == "campaign" and ad["campaign_id"] == req["campaign_id"]
            extra = None
            if (req["secondary_metric"] == "first_attempt_assigned_test_link_share"
                    and "require zero live-mode misroutes in the separate live-mode routing review" in wording):
                observations = [row for row in self.group["secondary_reports"][did]
                                if row["metric"] == "live_mode_misrouting_rate" and row["reported_on"] <= cutoff]
                live = max(observations, key=lambda row: (row["reported_on"], row["report_id"]), default={})
                count, sample = live.get("numerator"), live.get("denominator")
                known = sample is not None and sample > 0 and count is not None and 0 <= count <= sample
                extra = {"name": "live_mode_misrouting_rate", "operator": "=", "limit": 0, "unit": "count",
                         "numerator": count, "denominator": sample, "report_id": live.get("report_id"),
                         "status": reading_state(live, count if known else None), "meets_limit": count == 0 if known else None}
            feasible = (authorized and accept is True
                        and weight is not None and weight > 0 and cap > 0
                        and repeat[aid, sid] == 1 and (not minimum or obs >= int(minimum[1]))
                        and (extra is None or extra["meets_limit"] is True))
            candidates[did] = {
                "variant": (aid, sid), "scope": scope, "spend": price, "outcomes": obs,
                "outcome": outcome, "audit": secondary, "cap_row": cap_row, "value": value,
                "primary_status": reading_state(outcome, value), "rate": rate, "accept": accept,
                "secondary_status": risk_status, "scope_cap": scope_cap,
                "cap": cap, "weight": weight, "feasible": feasible, "authorized": authorized,
                "observed_num": observed_num, "observed_den": observed_den, "partial": partial, "extra": extra,
            }
            for x in self.group["ab_tests"][did]:
                if x["reported_on"] <= cutoff:
                    comparison_rows[x["comparison_id"]].append(x)
        return scopes, candidates, comparison_rows

    def citations(self, refs, req, scopes, cases, issues):
        allowed_deliveries = set(cases) | set(re.findall(r"\bdelivery_\d+\b", req["question"]))
        allowed_ads = {c["variant"][0] for c in cases.values()}
        named_peers = {x["ad_id"] for group in self.group["ads"].values() for x in group
                       if x["campaign_id"] == req["campaign_id"] and x["ad_source"] == "peer"
                       and re.search(r"(?<!\w)" + re.escape(x["brand"]) + r"(?!\w)", req["question"], re.I)}
        if named_peers:
            allowed_deliveries |= {r["delivery_id"] for group in self.group["delivery_report"].values() for r in group
                                   if r["ad_id"] in named_peers and r["delivery_date"] <= req["as_of"]}
        for did in allowed_deliveries:
            if did in self.by_id:
                allowed_ads.add(self.by_id[did][0].get("ad_id"))
        ids = set()
        for ref in refs:
            identifier, detail = ref.get("source_id"), ref.get("detail")
            if not identifier or not detail:
                issues.append("Malformed evidence citation.")
                continue
            if identifier in ids:
                issues.append(f"Duplicate evidence citation {identifier}.")
            ids.add(identifier)
            if identifier in {req["case_id"], req["campaign_id"]} | allowed_ads | scopes.keys():
                continue
            rows = self.by_id.get(identifier, [])
            applicable = [r for r in rows if (
                (r.get("delivery_id") in allowed_deliveries or
                 "limit_id" in r and r["scope_id"] in scopes)
                and max(r.get("delivery_date", ""), r.get("reported_on", ""), r.get("effective_on", "")) <= req["as_of"]
            )]
            if not applicable:
                issues.append(f"Citation {identifier} is missing, out of scope, or after cutoff.")
        return ids


def oracle(cases, budget):
    """Maximize linear marginal value when only spend and per-scope caps bind."""
    scope_spend = defaultdict(Fraction)
    remaining, score = budget, Fraction()
    suggestion = []
    for c in sorted((c for c in cases.values() if c["feasible"]),
                    key=lambda x: (x["weight"], x["variant"]), reverse=True):
        aid, sid = c["variant"]
        amount = min(remaining, c["cap"], c["scope_cap"] - scope_spend[sid])
        if amount > 0:
            suggestion.append((aid, sid, amount))
            remaining -= amount
            scope_spend[sid] += amount
            score += amount * c["weight"]
    return score, suggestion


def caption_options(raw, req, cases):
    """Independent literal checks against the catalog, not against planner proofs."""
    q = req["question"].casefold()
    clauses = (
        ("cost and capacity sizing guide message", r"\bsizing\b.*\bguide\b.*\bcost and capacity\b", None, False),
        ("ai factory build and infrastructure guide message", r"\bplanning an ai factory\b.*\bdgx guide\b.*\binfrastructure\b", None, False),
        ("first sandbox publish walkthrough copy", r"\bsandbox exercise\b.*\bfirst campaign\b.*\bdraft to published\b", None, False),
        ("cozy cottage unboxing or gift-focused copy", r"\b(?:shopping for a calico critters fan|unboxing)\b.*\bcozy cottage\b", None, False),
        ("calendar-first text proof with no checklist", r"\bopen on the calendar\b", r"\b(?:checklist|preview)\b", True),
        ("scheduled-post preview wording with checklist", r"\bopen on the scheduled post preview\b\s+scheduling checklist\b", None, True),
    )
    for cue, must, forbidden, text_only in clauses:
        if f"placement approval requires the shipped creative to use {cue}." not in q:
            continue
        passed = {}
        for did, c in cases.items():
            if not c["authorized"]:
                continue
            ad = raw.group["ads"][c["variant"][0]][0]
            copy = ad.get("ad_copy") or ""
            if (re.search(must, copy, re.I | re.S) and (not text_only or not ad["media_path"])
                    and (not forbidden or not re.search(forbidden, copy, re.I))):
                passed[did] = c
        return passed
    identity = (
        ("football-season first-app-session explainer", "see what the first session looks like", "football-season-app-", ".jpg"),
        ("battle royale first-session explainer", "see how battle royale works", "battle-royale-app-", ".jpg"),
        ("views-without-conversions creative and copy", "views and no conversions", "views-without-conversions-", ".jpg"),
        ("weekend retailer availability multipack video", "check whether the featured red bull multipack is available from your retailer.", "", ".mp4"),
        ("festive get-together multipack video", "look for the featured red bull multipack at a participating retailer.", "", ".mp4"),
        ("quietcomfort coastal collection headphones creative", "quietcomfort headphones (2nd gen). limited-edition coastal collection",
         "coastal-quietcomfort-headphones-", ""),
        ("country home play-focused creative", "set the scene for a new story with the calico critters country home playset",
         "calico-critters-country-home-", ""),
        ("airpods max 2 creative", "shop airpods max 2", "airpods-max-", ""),
        ("coastal collection open-ear earbuds still", "bose sport open earbuds in the coastal collection",
         "coastal-sport-open-earbuds-", ".jpg"),
    )
    for cue, marker, asset, suffix in identity:
        if f"placement approval requires the shipped creative to use {cue}." in q:
            return {did: c for did, c in cases.items() if c["authorized"] and any(
                marker in (ad["ad_copy"] or "").casefold() and any(
                    Path(p).name.casefold().startswith(asset) and p.casefold().endswith(suffix)
                    for p in ad["media_path"].splitlines()) for ad in raw.group["ads"][c["variant"][0]])}
    def lang(c):
        term = (c["cap_row"] or {}).get("reason", "").lower()
        if "signed off only the english body copy for this booking" in term:
            return "en"
        if "requires the offer explanation in telugu body copy" in term:
            return "te"
        return None

    modes = {lang(c) for c in cases.values() if c["authorized"] and lang(c)}
    if len(modes) > 1:
        return {}
    if modes:
        valid = {}
        for did, c in cases.items():
            if not c["authorized"] or lang(c) not in modes:
                continue
            ad = raw.group["ads"][c["variant"][0]][0]
            copy = ad["ad_copy"] or ""
            telugu = len(re.findall(r"[\u0c00-\u0c7f]", copy))
            if (lang(c) == "te" and telugu >= 16 or lang(c) == "en" and telugu == 0
                    and "new to flipkart?" in copy.casefold() and "first-order offer in the app" in copy.casefold()):
                valid[did] = c
        return valid
    return None


def isolated_caption_design(raw, assigned, cases):
    if len(assigned) != 2 or len({a["arm_id"] for a in assigned}) != 2:
        return False
    did, other = (a["delivery_id"] for a in assigned)
    if did == other or did not in cases or other not in cases:
        return False
    a, b = cases[did], cases[other]
    ads = [raw.group["ads"][c["variant"][0]][0] for c in (a, b)]
    dates = [next(r["delivery_date"] for r in raw.by_id[d] if "delivery_date" in r) for d in (did, other)]
    controls = ("audience eligibility", "placement", "media asset", "offer", "original body copy", "cta label", "total arm spend")
    return (a["authorized"] and b["authorized"] and a["spend"] == b["spend"] and dates[0] == dates[1]
            and a["outcomes"] is not None and b["outcomes"] is not None
            and ads[0]["ad_copy"] != ads[1]["ad_copy"] and all(ads[0][k] == ads[1][k] for k in ("cta", "media_path"))
            and all(a["scope"][k] == b["scope"][k] for k in ("audience", "region", "channel", "language", "device", "platform"))
            and all("added an opening line to the existing ad copy" in r["changed_element"].casefold()
                    and re.search(r"\bat random\b|\brandomized\b|\brandomised\b|\brandomly\b", r["assignment_method"], re.I)
                    and not re.search(r"\b(?:not randomized|overlap|not known)\b", r["assignment_method"], re.I)
                    and all(key in r["held_fixed"].casefold() for key in controls) for r in assigned))


def pooled_oracles(req, assigned, cases, budget):
    """Rebuild multi-delivery arms from raw reports and the published roster rule."""
    pooled, refused = {}, set()
    if req["objective"] != "cost_per_outcome":
        return pooled, refused
    for test, rows in assigned.items():
        grouped = defaultdict(list)
        for a in rows:
            grouped[a["arm_id"]].append(a["delivery_id"])
        if len(grouped) != 2 or not all(d in cases for ids in grouped.values() for d in ids):
            continue
        def design(row):
            fixed = row["held_fixed"].casefold()
            note = row["assignment_method"].casefold()
            return ("matched audit window" in fixed and "mutually exclusive assignment roster" in fixed
                    and (all(s in note for s in ("one eligible assignment per subject", "disjoint subjects", "distinct eligible keys"))
                         or all(s in note for s in ("roster passed deduplication", "no replacements joined it"))))
        clean = all(design(r) for r in rows)
        contaminated = any(any(p in r["assignment_method"].casefold()
                               for p in ("automatic audience expansion replenished", "cannot clear household overlap")) for r in rows)
        for arm, ids in grouped.items():
            if len(ids) < 2:
                continue
            if contaminated:
                refused.update(ids)
                continue
            if not clean or len(set(ids)) != len(ids):
                continue
            parts = [cases[d] for d in ids]
            pair = parts[0]["variant"]
            if (set(ids) != {d for d, x in cases.items() if x["variant"] == pair}
                    or any(not p["authorized"] or p["spend"] <= 0 or p["outcomes"] is None or p["observed_num"] is None
                           or not p["observed_den"] for p in parts)
                    or len({(p["outcome"]["event"], None if (p["outcome"]["measurement_definition"] or "").startswith(
                        "Signed return reconciliation. Seven of the 90 originally credited orders were returned and removed")
                        else p["outcome"]["measurement_definition"]) for p in parts}) != 1):
                continue
            spend, count = sum(p["spend"] for p in parts), sum(p["outcomes"] for p in parts)
            num, den = sum(p["observed_num"] for p in parts), sum(p["observed_den"] for p in parts)
            rate, limit = Fraction(100 * num, den), exact(req["secondary_limit_pct"])
            ok = {"<=": rate <= limit, "<": rate < limit, ">=": rate >= limit, ">": rate > limit}[req["secondary_operator"]]
            cap_row = parts[0]["cap_row"]
            maximum = min(parts[0]["scope_cap"], budget)
            if cap_row and cap_row["max_spend_usd"] is not None:
                maximum = min(maximum, exact(cap_row["max_spend_usd"]))
            if cap_row and cap_row["remaining_capacity"] is not None and count:
                maximum = min(maximum, exact(cap_row["remaining_capacity"]) * spend / count)
            cap = Fraction(int(maximum * 100), 100)
            pooled[pair] = dict(parts[0], test=test, arm=arm, members=ids, spend=spend, outcomes=count, value=spend/count if count else None,
                                primary_status="confirmed" if count else "unavailable", rate=rate, accept=ok,
                                secondary_status="confirmed", observed_num=num, observed_den=den, weight=Fraction(count)/spend,
                                cap=cap, feasible=ok and count > 0 and cap > 0)
    return pooled, refused


def evaluate_case(raw, req, result, trace=None, *, asset_root=None, optimality=None):
    issues, review = [], []
    scopes, cases, comparison_rows = raw.read_case(req)
    budget = exact(req["budget_usd"])
    shape = oracles.rule_type(req["question"])
    pools, refused = pooled_oracles(req, comparison_rows, cases, budget) if shape == "separable" else ({}, set())
    by_variant = defaultdict(list)
    for did, c in cases.items():
        by_variant[c["variant"]].append(did)
    cited = raw.citations(result["evidence_refs_json"], req, scopes, cases, issues)
    for idea in result["creative_recommendations_json"]:
        if idea.get("element") != "reference copy and CTA":
            continue
        aid, did = idea.get("source_id"), idea.get("reference_delivery_id")
        catalog = raw.group["ads"].get(aid, ())
        rows = raw.by_id.get(did, ())
        explicit = set(re.findall(r"\bdelivery_\d+\b", req["question"]))
        if (aid not in cited or did not in cited
                or (idea.get("benchmark_delivery_id") is not None and idea["benchmark_delivery_id"] not in explicit)
                or not any(d.get("ad_id") == aid and d.get("delivery_date", "9999") <= req["as_of"] for d in rows)
                or not any(r["campaign_id"] == req["campaign_id"] and r["cta"] == idea.get("cta_label")
                           and r["ad_source"] == "peer" and (did in explicit or re.search(
                               r"(?<!\w)" + re.escape(r["brand"]) + r"(?!\w)", req["question"], re.I))
                           and (idea.get("copy_line") in (r["ad_copy"] or "").splitlines()
                                or not (r["ad_copy"] or "").strip() and idea.get("copy_line") is None)
                           for r in catalog)):
            issues.append("Reference creative idea does not quote the cutoff-visible catalog copy and exact CTA.")
        image = idea.get("reviewed_image")
        if image:
            path = image.get("path", "")
            source = (raw.root / path).resolve()
            found = (source.is_relative_to((raw.root / "media").resolve()) and source.is_file()
                     and any(path in item["media_path"].splitlines() for item in catalog))
            text_supported = (image.get("reviewed_text") == "Up to 40% off select styles"
                              and image.get("sha256") == "713748e3c48917125058f67d6c095d058d8f9be80f7a2190f2f5b30c7dacbbc5")
            if (not found or not text_supported or image.get("delivery_id") != did or image.get("source_id") != aid
                    or hashlib.sha256(source.read_bytes()).hexdigest() != image.get("sha256")
                    or (trace is not None and image not in trace.get("media", []))):
                issues.append("Transcribed peer headline lacks the exact known catalog still and delivery.")
            saved = image.get("asset_file")
            if saved:
                root = Path(asset_root).resolve() if asset_root is not None else None
                target = (root / saved).resolve() if root else None
                if (target is None or not target.is_relative_to(root) or not target.is_file()
                        or hashlib.sha256(target.read_bytes()).hexdigest() != image["sha256"]):
                    issues.append("Transcribed peer headline is missing its staged evidence image.")
    scope_spend, total, score = defaultdict(Fraction), Fraction(), Fraction()
    funded, amount_by_pair = set(), defaultdict(Fraction)
    for a in result["allocations_json"]:
        pair = a["ad_variant_id"], a["scope"]["scope_id"]
        cost = exact(a["allocation_usd"])
        total += cost
        if pair in funded or cost <= 0 or (cost * 100).denominator != 1:
            issues.append(f"Duplicate, nonpositive, or non-cent allocation {pair}.")
        funded.add(pair)
        scope_spend[pair[1]] += cost
        amount_by_pair[pair] += cost
        possible = by_variant.get(pair, [])
        if shape == "overlap":
            allowed = [cases[d] for d in possible if cases[d]["authorized"]]
            if not allowed:
                issues.append(f"Projected booking {pair} has no eligible ad and scope.")
            if req["case_id"] not in cited or pair[1] not in cited:
                issues.append(f"Missing request and scope citations for projected booking {pair}.")
            if any(c["cap_row"] and c["cap_row"]["limit_id"] not in cited for c in allowed):
                issues.append(f"Missing signed approval citation for projected booking {pair}.")
            continue
        pool = pools.get(pair)
        if pool is not None:
            c = pool
            required = {d for d in c["members"]} | {pair[1], c["test"]}
            for d in c["members"]:
                required.update((cases[d]["outcome"]["report_id"], cases[d]["audit"]["report_id"]))
        elif len(possible) == 1 and possible[0] not in refused:
            c = cases[possible[0]]
            required = {possible[0], pair[1]}
            if c["feasible"]:
                required.update((c["outcome"]["report_id"], c["audit"]["report_id"]))
        else:
            c, required = None, set()
        if not c or not c["feasible"]:
            issues.append(f"Unsupported allocation {pair}: no unique qualifying, cleared delivery.")
            continue
        if cost > c["cap"]:
            issues.append(f"Ad/capacity limit exceeded for {pair}: allowed ${text(c['cap'])}.")
        if c["cap_row"]:
            required.add(c["cap_row"]["limit_id"])
        if c["extra"] is not None:
            required.add(c["extra"]["report_id"])
        if required - cited:
            issues.append(f"Missing citations for {pair}: {', '.join(sorted(required - cited))}.")
        score += c["weight"] * cost
    for sid, spend in scope_spend.items():
        scope = scopes.get(sid)
        if scope and scope["max_spend_usd"] is not None and spend > exact(scope["max_spend_usd"]):
            issues.append(f"Scope limit exceeded for {sid}.")
    if total > budget or exact(result["unallocated_budget_usd"]) != budget - total:
        issues.append("Rollout and unallocated amounts do not reconcile to the request budget.")

    metric_pairs = set()
    for m in result["decision_metrics_json"]:
        pair = m["ad_variant_id"], m["scope"]["scope_id"]
        metric_pairs.add(pair)
        options = by_variant.get(pair, [])
        did = m.get("delivery_id") or (options[0] if len(options) == 1 else None)
        if not did or did not in options:
            issues.append(f"No eligible historical join for decision metric {pair}.")
            continue
        if "pooled_delivery_ids" in m:
            c = pools.get(pair)
            if not c or set(m["pooled_delivery_ids"]) != set(c["members"]) or m.get("comparison_id") != c["test"]:
                issues.append(f"Unsupported pooled decision metrics for {pair}.")
                continue
        else:
            c = cases[did]
        p, s = m["primary"], m["secondary"]
        if (p["name"] != req["objective"] or p["status"] != c["primary_status"] or not near(p["value"], c["value"])):
            issues.append(f"{did} primary metric does not match the independently selected observation.")
        if (p.get("unit") != ("count" if req["objective"] == "max_confirmed_outcomes" else "USD")
                or s.get("unit") != "percent" or ("spend_usd" in m and exact(m["spend_usd"]) != c["spend"])):
            issues.append(f"{did} reported units or historical spend disagree with the raw metric.")
        if (s["name"] != req["secondary_metric"] or s["operator"] != req["secondary_operator"]
                or exact(s["limit"]) != exact(req["secondary_limit_pct"]) or s["meets_limit"] is not c["accept"]
                or s["status"] != c["secondary_status"] or not near(s["value"], c["rate"])):
            issues.append(f"{did} secondary metric does not match the independently selected observation.")
        if "qualifying_outcomes" in m and m["qualifying_outcomes"] != c["outcomes"]:
            issues.append(f"{did} qualifying outcome count is incorrect.")
        for attr, key in (("numerator", "observed_num"), ("denominator", "observed_den")):
            if attr in s and s[attr] != c[key]:
                issues.append(f"{did} secondary {attr} is incorrect.")
        if c["partial"]:
            n, seen, size, lo, hi, tolerance = c["partial"]
            if (s.get("cohort_denominator") != size or s.get("unresolved") != size - seen
                    or s.get("max_additional_misroutes") != tolerance
                    or not near(s.get("best_case_rate_pct"), lo) or not near(s.get("worst_case_rate_pct"), hi)):
                issues.append(f"{did} bounded audit fields do not match the fixed adjudication cohort.")
        if m.get("extra_secondary_checks") != ([c["extra"]] if c["extra"] is not None else None):
            issues.append(f"{did} extra audit does not agree with the independent latest report and exact-zero gate.")
    if funded - metric_pairs:
        issues.append("One or more funded placements have no decision metrics.")

    caption_cases = caption_options(raw, req, cases)
    creative_restriction = bool(re.search(
        r"placement approval requires|only cleared render|verified placement clearance|what can go live today|"
        r"production (?:is locked|rule)|match the current handoff to|reconcile the served cut with|"
        r"actual (?:shoe|footage|artwork).{0,35}(?:before choosing|against)|"
        r"reserve the .{0,35}placement today.{0,55}(?:artwork|video)",
        req["question"], re.I,
    )) or any(c["authorized"] and "show a working pickup-time choice in the video itself" in
              ((c["cap_row"] or {}).get("reason") or "").lower() for c in cases.values())
    if caption_cases is not None and funded - {c["variant"] for c in caption_cases.values()}:
        issues.append("Funded placement does not satisfy the raw caption rule.")
    if creative_restriction and funded and caption_cases is None:
        used = set(((trace or {}).get("model_assessment") or {}).get("used_for_rollout", []))
        if funded - {cases[did]["variant"] for did in used if did in cases}:
            issues.append("Funded a creative-restricted placement without verified media clearance.")
    audit_q = req["question"].lower()
    supported_complexity = ((not creative_restriction or caption_cases is not None)
                            and (any(c["extra"] is not None for c in cases.values()) or not any(
                                s in audit_q for s in ("both safety checks", "separate live-mode routing review",
                                                      "require zero live-mode misroutes")))
                            and ("worst-case rate" not in audit_q or any(x["partial"] for x in cases.values())))
    abstained = not result["allocations_json"] and budget > 0
    missed = False
    # On visual cases test numerical optimality *within* the exact verified
    # clearance set; the absence/eligibility of every other visual option is
    # not assumed. A zero-size set is an explicit conditional check.
    visual_only = creative_restriction and caption_cases is None
    if supported_complexity or visual_only:
        if shape in {"indivisible", "overlap"}:
            options = (oracles.indivisible_options(req, cases, budget) if shape == "indivisible"
                       else oracles.overlapping_options(req, cases, budget))
            suggested, best, _ = max(options, key=lambda x: x[1])
            suggestion = [(a, s, price) for (a, s), price in suggested.items()]
            selected = next((row for row in options if row[0] == dict(amount_by_pair)), None)
            if selected is None:
                issues.append("The allocation is not a feasible combination of whole signed bookings.")
                score = Fraction()
            else:
                score = selected[1]
                for key, forecast in selected[2].items():
                    observed = next((m.get("forecast") for m in result["decision_metrics_json"]
                                     if (m.get("ad_variant_id"), m.get("scope", {}).get("scope_id")) == key
                                     and m.get("forecast")), None)
                    if observed is None or observed.get("status") != "projected" or any(
                            observed.get(field) is None or not near(observed[field], expected)
                            for field, expected in forecast.items()):
                        issues.append(f"Forecast for {key} does not match the independently reconstructed booking.")
        elif shape == "shared":
            shared = oracles.shared_terms(req)
            best, suggested = oracles.shared_oracle(cases, budget, shared)
            suggestion = [(a, s, price) for (a, s), price in suggested.items()]
            if sum(price for (a, _), price in amount_by_pair.items() if a in shared[0]) > shared[1]:
                issues.append("Allocation exceeds the latest shared cap across covered variants.")
        else:
            if visual_only:
                cleared_ids = set(((trace or {}).get("model_assessment") or {}).get("used_for_rollout", []))
                candidates = {d: c for d, c in cases.items() if d in cleared_ids}
            else:
                candidates = cases if caption_cases is None else caption_cases
            candidates = {d: c for d, c in candidates.items() if d not in refused and c["variant"] not in pools}
            if not visual_only:
                candidates.update({p["members"][0]: p for p in pools.values()})
            best, suggestion = oracle(candidates, budget)
        if optimality is not None:
            optimality.update(mode="verified-media set only" if visual_only else shape, best=str(best),
                              submitted=str(score), better=score < best, eligible_suggestion=[
                                  [a, s, str(n)] for a, s, n in suggestion])
        if score < best:
            missed = abstained
            lines = ", ".join(f"{aid}/{sid} ${text(amount)}" for aid, sid, amount in suggestion)
            title = "Abstention missed a better feasible plan" if missed else "Higher-value feasible plan available"
            issues.append(f"{title}: {lines}.")
    if visual_only:
        assessment = (trace or {}).get("model_assessment") or {}
        condition = assessment.get("required_visual_cue")
        if not condition:
            question_rule = re.search(r"placement approval requires the shipped creative to use\s+([^.!?]+)", req["question"], re.I)
            selector_rule = any(c["authorized"] and "show a working pickup-time choice in the video itself" in
                                ((c["cap_row"] or {}).get("reason") or "").lower() for c in cases.values())
            handoff = next((c["cap_row"]["reason"].split(". ")[1] for c in cases.values() if c["cap_row"]
                            and c["cap_row"]["reason"].startswith("Signed trafficking handoff")
                            and ". " in c["cap_row"]["reason"]), None)
            condition = (question_rule[1] if question_rule else
                         "the approved order-ahead video must show a working pickup-time selector; text alone cannot qualify"
                         if selector_rule else handoff or
                         "the explicitly authorized storefront/crop and absence of conflicting address text")
        review.append((f"Placement is held until the served asset verifies: {condition}." if not funded else
                       f"The cited asset is verified for the selected booking; independently confirming all visual alternatives for "
                       f"the rule ({condition}) remains outside the numeric oracle."))
    elif not supported_complexity:
        if optimality is not None:
            optimality.update(mode="unresolved extra audit; no optimality claim", better=None)
        review.append(f"The request's extra routing authorization is not established by dated reports or a justified fixed-cohort bound for {req['secondary_metric']}.")

    seen, proposed = set(), False
    per_arm = re.search(r"\$\s*([0-9]+(?:\.[0-9]+)?)\s*(?:of media\s*)?(?:for\s+)?"
                        r"(?:each arm|[- ]?per[- ]arm)\b", req["question"], re.I)
    per_arm_fee = re.search(r"\$([0-9]+(?:\.[0-9]+)?)\s+(?:once|one[- ]time)\b|"
                            r"\bone[- ]time\s+\$([0-9]+(?:\.[0-9]+)?)\s+(?:setup\s+)?fee\b",
                            req["question"], re.I)
    for comp in result["comparisons_json"]:
        if any(not isinstance(comp.get(key), list) or not all(isinstance(x, str) for x in comp[key])
               for key in ("arms", "varied", "held_fixed")):
            issues.append("Comparison arm IDs, changes and controls must be arrays of strings.")
        if comp["status"] == "analyzed":
            cid = comp["comparison_id"]
            expected = {r["arm_id"] for r in comparison_rows.get(cid, ())}
            if not expected or set(comp["arms"]) != expected or cid not in cited or not comp.get("finding"):
                issues.append(f"Incomplete or out-of-scope completed comparison {cid}.")
            if comp.get("causal_scope") == "isolated_opening_in_tested_scope" and (
                    comp["varied"] != ["caption opening line"]
                    or not isolated_caption_design(raw, comparison_rows.get(cid, []), cases)):
                issues.append(f"{cid}: isolated causal claim is not supported by the raw assignment and controls.")
            assignments = defaultdict(set)
            for assigned in comparison_rows.get(cid, ()):
                assignments[assigned["arm_id"]].add(assigned["delivery_id"])
            arm_results = comp.get("arm_results")
            if arm_results is None:
                review.append(f"{cid}: arm counts are not supplied as machine-checkable evidence.")
            elif {arm["arm_id"] for arm in arm_results} != expected or len(arm_results) != len(expected):
                issues.append(f"{cid}: arm readout IDs do not match the assignment.")
            else:
                for arm in arm_results:
                    name = arm["arm_id"]
                    dids = arm["delivery_ids"]
                    if set(dids) != assignments[name] or len(dids) != len(set(dids)):
                        issues.append(f"{cid} {name}: arm delivery IDs do not match the assignment.")
                    elif arm.get("status") == "not pooled":
                        items = {x["delivery_id"]: x for x in arm.get("delivery_results", [])}
                        if set(items) != set(dids) or any(not near(items[d]["primary"]["value"], cases[d]["value"])
                                or not near(items[d]["secondary"]["value"], cases[d]["rate"])
                                or items[d].get("qualifying_outcomes") != cases[d]["outcomes"]
                                or exact(items[d]["spend_usd"]) != cases[d]["spend"] for d in dids):
                            issues.append(f"{cid} {name}: unpooled component results do not match published deliveries.")
                    else:
                        c = cases[dids[0]] if len(dids) == 1 else next(
                            (v for v in pools.values() if v["test"] == cid and v["arm"] == name
                             and set(v["members"]) == set(dids)), None)
                        if not c:
                            issues.append(f"{cid} {name}: pooled count is not supported by a disjoint assignment roster.")
                            continue
                        s = arm["secondary"]
                        if (arm["qualifying_outcomes"] != c["outcomes"] or exact(arm["spend_usd"]) != c["spend"]
                                or not near(arm["primary"]["value"], c["value"])
                                or not near(s["value"], c["rate"]) or s["meets_limit"] is not c["accept"]
                                or s["status"] != c["secondary_status"]
                                or s["numerator"] != c["observed_num"] or s["denominator"] != c["observed_den"]):
                            issues.append(f"{cid} {name}: reported arm metrics disagree with the raw observations.")
            seen.add(cid)
        elif comp["status"] == "proposed":
            proposed = True
            if comp["comparison_id"] is not None or not comp.get("decision_rule"):
                issues.append("Proposed comparison needs a null ID and a switch rule.")
            if per_arm:
                expected_fee = exact(per_arm_fee[1] or per_arm_fee[2]) if per_arm_fee else 0
                if (any(comp.get(k) is None for k in ("estimated_cost_usd", "cost_per_arm_usd", "one_time_fee_usd"))
                        or exact(comp["cost_per_arm_usd"]) != exact(per_arm[1])
                        or exact(comp["one_time_fee_usd"]) != expected_fee
                        or exact(comp["estimated_cost_usd"]) != 2 * exact(per_arm[1]) + expected_fee):
                    issues.append("Test price does not match both arms and any one-time fee.")
            if "estimated_cost_usd" in comp:
                left = exact(result["unallocated_budget_usd"])
                if (exact(comp.get("available_for_test_usd", -1)) != left or
                        comp.get("fits_budget") is not (exact(comp["estimated_cost_usd"]) <= left)):
                    issues.append("Proposed test budget fields do not reconcile to the post-rollout balance.")
            if "fits_deadline" in comp:
                readout, due = comp.get("estimated_readout"), comp.get("test_result_deadline")
                if comp["fits_deadline"] is not (readout <= due if readout and due else None):
                    issues.append("Test deadline flag does not match readout and deadline dates.")
                for slot in [comp, *comp.get("slot_options", [])]:
                    days, reports = slot.get("delivery_days"), slot.get("reporting_days")
                    if days is not None and reports is not None:
                        start = date.fromisoformat(slot["start_on"])
                        if (start + timedelta(days=days + reports)).isoformat() != slot["estimated_readout"]:
                            issues.append("Test readout does not add the full delivery and report days.")
                    historical = slot.get("historical_timing")
                    if historical and historical.get("delivery_ids"):
                        selected = [cases.get(did) for did in historical["delivery_ids"]]
                        if not all(c and c["outcome"] and c["audit"] for c in selected):
                            issues.append("Historical timing analogues lack matching published reports.")
                        else:
                            published = [max(c["outcome"]["reported_on"], c["audit"]["reported_on"])
                                         for c in selected]
                            delivery_dates = [raw.by_id[did][0]["delivery_date"] for did in historical["delivery_ids"]]
                            max_lag = max((date.fromisoformat(p) - date.fromisoformat(d)).days
                                          for p, d in zip(published, delivery_dates))
                            if max(0, max_lag) != historical["historical_reporting_days"]:
                                issues.append("Historical timing forecast disagrees with publication dates.")
                proof, findings = verify_signed_timing(req, result, comp, cases)
                if proof:
                    issues.extend(findings)
                else:
                    review.append("Unresolved test timing: some roster, fee, start, delivery or reporting terms are assumptions.")
        else:
            issues.append(f"Unknown comparison status: {comp['status']}.")
    if comparison_rows.keys() - seen:
        for cid in sorted(comparison_rows.keys() - seen):
            review.append(f"{cid}: the response does not reconcile its published arm assignments to an analyzable readout.")
    if per_arm and not proposed:
        issues.append("Requested priced comparison is missing.")
    zero = re.search(r"creative test for (ad_\d+) only if .+settled count of zero", req["question"], re.I)
    if zero:
        eligible = {d: c for d, c in cases.items() if c["authorized"] and c["variant"][0] == zero[1]}
        ok = (bool(eligible) and len(eligible) == len({c["variant"] for c in eligible.values()})
              and all(c["outcome"] and c["outcome"]["count"] == 0
                      and (c["outcome"]["settles_on"] or "") <= req["as_of"] for c in eligible.values()))
        if proposed and not ok:
            issues.append("Proposed a follow-up without a settled zero in the eligible cohort.")
        if ok and not proposed:
            review.append("The eligible cohort has a settled zero but its requested follow-up is missing.")
        if trace is not None and (trace.get("settled_zero_gate") or {}).get("allowed") is not ok:
            issues.append("Settled-zero trace gate disagrees with the independently selected eligible cohort.")
    if not proposed and not zero and re.search(
        r"(?:propose|draft|sketch|design)\b.{0,70}\b(?:test|experiment)|testable sentence|specify a follow.up",
        req["question"], re.I,
    ):
        asked = next((s.strip() for s in re.split(r"(?<=[.?!])\s+", req["question"])
                      if re.search(r"(?:propose|draft|sketch|design|specify|testable)", s, re.I)), req["question"])
        review.append(f"No feasible design was established for the requested follow-up: “{asked}”")
    if trace is None:
        review.append("No trace supplied; retrieval completeness was not audited.")
    elif trace.get("decision") != result:
        issues.append("Trace decision and CSV row disagree.")
    else:
        review.extend(x for x in trace.get("gaps", []) if x not in review)
        for reason in trace.get("model_routing", {}).get("reason_codes", []):
            if reason not in review:
                review.append(f"Unresolved qualitative check: {reason}")
        source_tables = {"deliveries": "delivery_report", "outcomes": "outcome_reports",
                         "secondary": "secondary_reports", "limits": "ad_limits",
                         "tests": "ab_tests", "segments": "video_segment_metrics",
                         "references": "delivery_report", "scopes": "case_scopes", "creatives": "ads"}
        retrieve_tools = {"get_scopes": "scopes", "get_deliveries": "deliveries",
                          "get_outcomes": "outcomes", "get_secondary": "secondary", "get_limits": "limits",
                          "get_comparisons": "tests", "get_served_segments": "segments",
                          "get_reference_deliveries": "references", "lookup_creatives": "creatives"}
        retrieval = trace.get("retrieved", {})
        tool_rows = trace.get("retrieval_calls", [])
        tool_map = {r["tool"]: r for r in tool_rows}
        if (len(tool_rows) != len(tool_map) or set(tool_map) != {"get_brief", "list_peer_brands", *retrieve_tools}
                or any(r.get("case_id") != req["case_id"] or r.get("as_of") != req["as_of"] for r in tool_rows)):
            issues.append("Retrieval trace lacks the required case-scoped tool calls.")
        else:
            if tool_map["get_brief"].get("returned_record_ids") != [req["campaign_id"]] or not retrieval.get("brief"):
                issues.append("Campaign brief retrieval is not traceable to the request.")
            for tool, name in retrieve_tools.items():
                ids = [r.get(SOURCES[source_tables[name]]) for r in retrieval.get(name, [])]
                if tool_map[tool].get("row_count") != len(ids) or tool_map[tool].get("returned_record_ids") != ids:
                    issues.append(f"Tool receipt {tool} does not reconcile to the retrieved records.")
            if ({row["delivery_id"] for row in retrieval.get("deliveries", [])} != set(cases)
                    or {row["scope_id"] for row in retrieval.get("scopes", [])} != set(scopes)):
                issues.append("Retrieval omitted a cutoff-visible case delivery or scope.")
            by_ad = {r["ad_id"]: r for r in retrieval.get("creatives", [])}
            if any(d["ad_id"] not in by_ad or any(d[k] != by_ad[d["ad_id"]][k]
                   for k in ("ad_copy", "cta", "media_path"))
                   for d in retrieval.get("deliveries", []) + retrieval.get("references", [])):
                issues.append("Creative lookup cannot reproduce a delivered ad's exact catalog copy, CTA, or asset.")
        for name, table in source_tables.items():
            for row in trace.get("retrieved", {}).get(name, []):
                if max(row.get("reported_on", ""), row.get("effective_on", ""), row.get("delivery_date", "")) > req["as_of"]:
                    issues.append("Trace contains evidence published, effective or delivered after cutoff.")
                key = row.get(SOURCES[table])
                if not any(all(row.get(col) == value for col, value in r.items())
                           for r in raw.by_id.get(key, ())):
                    issues.append(f"Retrieved record {key} disagrees with the raw database.")
        # Validate the backing evidence independently, without claiming to re-interpret pixels.
        assessment = trace.get("model_assessment") or {}
        attached = {tag: digest for call in trace.get("model_calls", [])
                    for tag, digest in call.get("attached_assets", {}).items()}

        def backing_image(image, did):
            row = next((r for r in raw.by_id.get(did, ()) if r.get("delivery_id") == did), None)
            if (not row or row["delivery_date"] > req["as_of"] or image.get("delivery_id") != did
                    or image not in trace.get("media", []) or image.get("source_id") not in cited):
                return False
            catalog_rows = raw.group["ads"].get(row["ad_id"], ())
            if not any(image.get("path") in r["media_path"].splitlines() for r in catalog_rows):
                return False
            tag, digest = image.get("image_id", ""), image.get("sha256", "")
            if (not re.fullmatch(r"(?:still|frame)_\d+", tag) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                    or (attached and attached.get(tag) != digest)):
                return False
            relative = f"assets/{req['case_id']}/{tag}-{digest[:16]}.jpg"
            if not asset_root or image.get("asset_file") != relative:
                return False
            root = Path(asset_root).resolve()
            saved = (root / relative).resolve()
            if not saved.is_relative_to(root) or not saved.is_file() or hashlib.sha256(saved.read_bytes()).hexdigest() != digest:
                return False
            frame, interval = image.get("frame_ms"), image.get("served_segment_ms")
            if interval is not None:
                return isinstance(frame, int) and any(
                    r.get("delivery_id") == did and r.get("segment_start_ms") is not None
                    and r["reported_on"] <= req["as_of"] and interval == [r["segment_start_ms"], r["segment_end_ms"]]
                    and interval[0] <= frame < interval[1] for r in raw.by_id.get(image["source_id"], ()))
            return image["source_id"] == row["ad_id"]

        for observation in assessment.get("observations", []):
            image, did = observation.get("image"), observation.get("delivery_id")
            if image and (observation.get("source_id") != image.get("source_id") or not backing_image(image, did)):
                issues.append(f"Observation on {did} lacks a matching stored asset and published evidence.")
            elif not image:
                delivery = next((r for r in raw.by_id.get(did, ()) if r.get("delivery_id") == did), {})
                if (observation.get("source_id") != delivery.get("ad_id") or not any(
                        observation["cue"] in (a.get("ad_copy") or "")
                        for a in raw.group["ads"].get(delivery.get("ad_id"), ()))):
                    issues.append(f"Text observation on {did} does not quote its catalog caption.")

        for did, proof in (trace.get("caption_clearances") or {}).items():
            c = cases.get(did)
            aid = proof.get("ad_id")
            if (not c or did not in (caption_cases or {}) or c["variant"][0] != aid or not proof.get("quote") or
                    not any(proof["quote"] in (a.get("ad_copy") or "") and proof.get("cta_label") == a.get("cta")
                            and (not proof.get("catalog_asset") or proof["catalog_asset"] in a["media_path"].splitlines())
                            for a in raw.group["ads"].get(aid, ())) or
                    proof.get("authority") != ((c["cap_row"] or {}).get("limit_id") or req["case_id"])):
                issues.append(f"Caption proof for {did} has no matching catalog quote or approval record.")
        for did in assessment.get("used_for_rollout", []):
            proof = assessment.get("approved", {}).get(did)
            candidate = cases.get(did)
            if not proof or not candidate or not candidate["authorized"]:
                issues.append(f"Creative approval for {did} has no eligible raw delivery.")
                continue
            known_ids = set(proof.get("sources", []))
            active_limit = candidate["cap_row"]
            if (active_limit["limit_id"] if active_limit else req["case_id"]) not in known_ids:
                issues.append(f"Creative approval for {did} lacks the controlling published terms.")
            if not proof.get("media"):
                issues.append(f"Creative approval for {did} has no stored media.")
            for image in proof.get("media", []):
                if not backing_image(image, did):
                    issues.append(f"Creative approval for {did} has a mismatched media record or served interval.")
            local = [call for call in trace.get("model_calls", []) if call.get("provider") == "Ollama (local)"]
            if local and not any(call.get("returned_image_id") in [m["image_id"] for m in proof["media"]]
                                 and call.get("returned_image_id") in call.get("attachment_order", [])
                                 for call in local):
                issues.append(f"Creative approval for {did} does not match a model-returned attachment.")
            if assessment.get("visual_rule"):
                registered = json.loads((Path(__file__).resolve().parents[1] / "reviewed_visual.json").read_text(encoding="utf-8"))["verified"]
                if (proof.get("cue") != assessment.get("required_visual_cue")
                        or any(image.get("ad_id") != candidate["variant"][0]
                               or (assessment["visual_rule"] + "|" + image["sha256"]) not in registered
                               for image in proof["media"])):
                    issues.append(f"Creative approval for {did} lacks independent confirmation of the selected served asset and cue.")
            if proof.get("manual_registry_key"):
                issues.append(f"Exact-asset review for {did} used an unpermitted manual bypass.")
    if not result["rationale"].strip():
        issues.append("Missing rationale.")
    return ("FAIL" if issues else "REVIEW" if review else "PASS"), issues, review, abstained, missed


def md(value):
    return str(value).replace("|", "\\|").replace("\n", " ")


def review_case(req, plan, state, issues, notes, trace=None):
    lines = [f"# {req['case_id']} · {state}", "", f"**Cutoff:** {req['as_of']} · **Rollout budget:** ${req['budget_usd']}",
             "", "## Raw request", "", req["question"], "", "## Decision", "", plan["rationale"],
             "", "## Evaluator", "", *(f"- {x}" for x in (issues + notes or ["No baseline issues found."])),
             "", "## Decision evidence", "",
             "| Delivery | Ad / scope | Qualifying outcomes | Primary | Secondary | Limit met |",
             "|---|---|---:|---|---|---|"]
    for x in plan["decision_metrics_json"]:
        p, s = x["primary"], x["secondary"]
        raw_rate = f"{s.get('numerator')}/{s.get('denominator')}" if s.get("denominator") else "—"
        cells = (x.get("delivery_id", "—"), f"{x['ad_variant_id']} / {x['scope']['scope_id']}",
                 x.get("qualifying_outcomes"), f"{p['value']} {p['unit']} ({p['status']})",
                 f"{raw_rate}: {s['value']}% ({s['status']})", s["meets_limit"])
        lines.append("| " + " | ".join(md(x) for x in cells) + " |")
    lines.extend(["", "## Comparisons and creative", ""])
    for c in plan["comparisons_json"]:
        info = c.get("finding") or c.get("decision_rule")
        lines.append(f"- {c['status']} ({', '.join(c['arms'])}): {info}")
        lines.append(f"  - Changed: {', '.join(c['varied'])}; held fixed: {', '.join(c['held_fixed'])}.")
        if "estimated_cost_usd" in c:
            lines.append(f"  - Test: ${text(c['estimated_cost_usd'])}; ${text(c['available_for_test_usd'])} "
                         f"after rollout; fits budget: {c['fits_budget']}.")
        if "fits_deadline" in c:
            lines.append(f"  - Timing: start {c['start_on']}, {c['delivery_days']} delivery days and "
                         f"{c['reporting_days']} review days; result {c['estimated_readout']}, deadline "
                         f"{c['test_result_deadline']}; fits: {c['fits_deadline']}. {c['timing_basis']}")
            lines.append(f"  - Historical lag: {c.get('historical_timing')}; quote: `{c.get('quote_source_id')}`.")
            for slot in c.get("slot_options", []):
                lines.append(f"  - Option {slot['slot']}: {slot.get('required_per_arm')} required / "
                             f"{slot.get('available_per_arm')} available per arm; ${text(slot['estimated_cost_usd'])}; "
                             f"readout {slot['estimated_readout']}, deadline met: {slot['fits_deadline']}.")
    for c in plan["creative_recommendations_json"]:
        lines.append(f"- {c['element']}: {c['proposed_change']} {c.get('reason', '')}")
    if trace:
        assessment = trace.get("model_assessment") or {}
        shown = {tag for call in trace.get("model_calls", []) for tag in call.get("attached_assets", {})}
        cues = defaultdict(list)
        for obs in assessment.get("observations", []):
            if obs.get("image"):
                cues[obs["image"]["image_id"]].append(obs["cue"])
        for proof in assessment.get("approved", {}).values():
            for image in proof.get("media", []):
                cues[image["image_id"]].append(proof["cue"])
        assets = [m for m in trace.get("media", []) if m.get("asset_file")]
        if assets:
            lines.extend(["", "## Review the exact model assets", ""])
            for asset in assets:
                tag = asset["image_id"]
                window = f" · {asset['frame_ms']} ms; served window {asset.get('served_segment_ms')}" if "frame_ms" in asset else ""
                crop = f" · top {asset['crop_top_percent']}% crop" if asset.get("crop_top_percent") else ""
                flags = " · **sent to model**" if tag in shown else " · not sent to model"
                if cues[tag]:
                    flags += " · **selected and cited**: " + "; ".join(dict.fromkeys(cues[tag]))
                if asset.get("reviewed_text"):
                    flags += f" · reviewer transcribed “{asset['reviewed_text']}”"
                lines.append(f"- [{tag}](../{asset['asset_file']}) · `{asset['delivery_id']}` · "
                             f"`{asset['path']}`{window}{crop}{flags}")
        lines.extend(["", "## Why options were held", ""])
        lines.extend(f"- `{c['ad_variant_id']}` / `{c['scope']['scope_id']}`: {', '.join(c['blockers'])}."
                     for c in trace.get("candidates", []) if c["blockers"])
        if trace.get("model_routing", {}).get("needs_model"):
            lines.extend(["", "## Interpretation or media checks still open", ""])
            lines.extend(f"- {x}" for x in trace["model_routing"]["reason_codes"])
        for call in trace.get("model_calls", []):
            if call.get("attachment_order"):
                lines.append("- Model input order: " + ", ".join(call["attachment_order"]) +
                             f"; returned `{call.get('returned_image_id')}`.")
    lines.extend(["", "## Source records", ""])
    lines.extend(f"- `{ref['source_id']}` — {ref['detail']}" for ref in plan["evidence_refs_json"])
    return "\n".join(lines) + "\n"


def run(dataset, request_file, predictions, report, trace_file=None, review_dir=None, cases=None,
        review_cases=None):
    _, source = csv_rows(request_file)
    expected = {r["case_id"]: r for r in source if not cases or r["case_id"] in cases}
    header, rows = csv_rows(predictions)
    ids = [r["case_id"] for r in rows]
    if header != HEADER or set(ids) != set(expected) or len(set(ids)) != len(ids):
        raise ValueError("Prediction header or case coverage is not exact")
    if review_cases and (not review_dir or review_cases - set(expected)):
        raise ValueError("Review cards require --review-dir and case IDs in the evaluated set")
    traces = {}
    if trace_file:
        with trace_file.open(encoding="utf-8") as stream:
            for line in stream:
                trace = json.loads(line)
                if trace["case_id"] in traces:
                    raise ValueError("Duplicate case trace")
                traces[trace["case_id"]] = trace
        if set(traces) != set(expected):
            raise ValueError("Trace case coverage is not exact")
    raw = RawReview(dataset)
    verdicts, archetypes, checked = Counter(), defaultdict(Counter), Counter()
    lines = []
    if review_dir:
        review_dir.mkdir(parents=True, exist_ok=True)
    for record in rows:
        cid = record["case_id"]
        req = expected[cid]
        optimality = {}
        try:
            plan = dict(record, unallocated_budget_usd=float(record["unallocated_budget_usd"]))
            for key in HEADER:
                if key.endswith("_json"):
                    value = json.loads(record[key])
                    if not isinstance(value, list) or not all(isinstance(x, dict) for x in value):
                        raise ValueError(f"{key} must contain a JSON array of objects")
                    plan[key] = value
            state, issues, notes, abstained, missed = evaluate_case(
                raw, req, plan, traces.get(cid), asset_root=trace_file.parent if trace_file else None,
                optimality=optimality)
        except (ValueError, KeyError, TypeError, ArithmeticError) as error:
            state, issues, notes, abstained, missed = "FAIL", [f"Malformed plan: {error}"], [], False, False
            plan = None
        verdicts[state] += 1
        checked[optimality.get("mode", "invalid row")] += 1
        for group in matches(req):
            counts = archetypes[group]
            counts["cases"] += 1
            counts["positive_budget"] += exact(req["budget_usd"]) > 0
            counts["abstained"] += abstained
            counts["missed"] += missed
        steps = ["Cutoff evidence and eligibility joined to raw records; historical metrics, cited IDs, "
                 "budget arithmetic and requested outputs checked as applicable."]
        if optimality:
            steps.append(f"Optimality check: {optimality['mode']}; " + (
                f"submitted score {optimality['submitted']}, best feasible score {optimality['best']}."
                if "best" in optimality else "no defensible comparison set."))
        lines.append(f"## {cid} — {state}\n\n" + "\n".join(f"- {item}" for item in
                       (*steps, *issues, *notes)))
        if review_dir and plan and (not review_cases or cid in review_cases):
            if not re.fullmatch(r"[A-Za-z0-9_-]+", cid):
                raise ValueError(f"Unsafe case ID for review filename: {cid!r}")
            (review_dir / f"{cid}.md").write_text(review_case(req, plan, state, issues, notes, traces.get(cid)), encoding="utf-8", newline="\n")
    summary = ["# Independent evaluation", "", f"Case verdicts: {dict(verdicts)}", "",
               f"Optimality check coverage (by scope): {dict(checked)}.", "",
               "## Abstention by archetype", "",
               "Tags can overlap. The rate denominator is requests with positive rollout budget.",
               "An abstention means no allocation; a zero-budget request is not an abstention.",
               "Allocation oracles cover separable caps, fixed blocks, dated shared caps and overlapping quoted bundles. "
               "Unresolved qualitative rules and test deadlines are marked for review.", "",
               "| Archetype | Cases | Positive budget | Abstentions | Rate | Better feasible plan missed |",
               "|---|---:|---:|---:|---:|---:|"]
    for key, stats in sorted(archetypes.items()):
        rate = (text(Fraction(100 * stats["abstained"], stats["positive_budget"]), 1) + "%"
                if stats["positive_budget"] else "—")
        summary.append(f"| {key} | {stats['cases']} | {stats['positive_budget']} | "
                       f"{stats['abstained']} | {rate} | {stats['missed']} |")
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text("\n".join(summary) + "\n\n" + "\n\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return dict(verdicts)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=Path("dataset"))
    parser.add_argument("--requests", type=Path)
    parser.add_argument("--predictions", type=Path, required=True)
    parser.add_argument("--trace", type=Path)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--review-dir", type=Path)
    parser.add_argument("--review-case", action="append", help="Write a review card for this case without narrowing evaluation")
    parser.add_argument("--case", action="append")
    args = parser.parse_args()
    verdicts = run(args.dataset, args.requests or args.dataset / "sample_marketing_requests.csv",
                   args.predictions, args.report, args.trace, args.review_dir, set(args.case or []),
                   set(args.review_case or []))
    print(f"Verdicts: {verdicts}")
    return int(verdicts.get("FAIL", 0) > 0)


if __name__ == "__main__":
    raise SystemExit(main())
