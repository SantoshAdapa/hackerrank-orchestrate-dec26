"""Separate raw-input allocation audit. Standard library only; no production imports."""

import argparse
import csv
import json
import operator
import re
import sqlite3
from collections import Counter, defaultdict
from fractions import Fraction as Q
from pathlib import Path


def exact(x):
    return Q(str(x))


def money(x):
    return int(100 * exact(x))


def csv_read(path):
    with path.open(encoding="utf-8", newline="") as f:
        return {r["case_id"]: r for r in csv.DictReader(f)}


def tables(root):
    data = {}
    for path in sorted(root.glob("*.sqlite")):
        with sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True) as db:
            db.row_factory = sqlite3.Row
            data[path.stem] = [dict(r) for r in db.execute(f'SELECT * FROM "{path.stem}"')]
    return data


def index(table, *fields):
    result = defaultdict(list)
    for row in table:
        result[tuple(row[k] for k in fields)].append(row)
    return result


def snapshots(table, as_of, key):
    rows = [x for x in table if x["reported_on"] <= as_of and x.get("effective_on", "") <= as_of]
    return max(rows, key=key) if rows else {}


def served_eligibility(req, entries, prior):
    """Independent request constraints, with legacy positive observations treated as given evidence."""
    q = req["question"].lower()
    quotes = {
        "cost and capacity sizing guide message": r"cost and capacity",
        "ai factory build and infrastructure guide message": r"planning an ai factory.*infrastructure",
        "first sandbox publish walkthrough copy": r"first campaign from draft to published",
        "cozy cottage unboxing or gift-focused copy": r"(?:shopping for a calico critters fan|unboxing).*cozy cottage",
        "calendar-first text proof with no checklist": r"open on the calendar",
        "scheduled-post preview wording with checklist": r"open on the scheduled post preview\s+scheduling checklist",
        "football-season first-app-session explainer": r"see what the first session looks like",
        "battle royale first-session explainer": r"see how battle royale works",
        "views-without-conversions creative and copy": r"views and no conversions",
        "weekend retailer availability multipack video": r"picking up drinks for the weekend",
        "festive get-together multipack video": r"getting together over the holidays",
        "quietcomfort coastal collection headphones creative": r"quietcomfort headphones.*limited-edition coastal collection",
        "country home play-focused creative": r"new story with the calico critters country home",
        "airpods max 2 creative": r"shop airpods max 2",
        "coastal collection open-ear earbuds still": r"bose sport open earbuds in the coastal collection",
    }
    for rule, pattern in quotes.items():
        if "creative to use " + rule in q:
            return {d["delivery_id"] for d, a in entries if re.search(pattern, a.get("ad_copy") or "", re.I | re.S)}, "catalog"
    if any("body copy" in d["approval"].get("reason", "").lower() for d, a in entries):
        approved = set()
        for d, a in entries:
            approval = d["approval"].get("reason", "").lower()
            copy = a["ad_copy"] or ""
            telugu = bool(re.search(r"[\u0c00-\u0c7f]", copy))
            if ("only the english body copy" in approval and "New to Flipkart?" in copy and not telugu
                    or "offer explanation in telugu body copy" in approval and telugu):
                approved.add(d["delivery_id"])
        if approved:
            return approved, "catalog"
    if (re.search(r"what can go live today|placement approval requires|both arms use the same storefront image|"
                  r"production is locked|only cleared render|verified placement clearance|"
                  r"match the current handoff to|reconcile the served cut with|actual (?:shoe|artwork|footage).{0,35}"
                  r"(?:before choosing|against)|reserve the .{0,35}placement today.{0,55}(?:artwork|video)", q)
            or any("working pickup-time choice" in d["approval"].get("reason", "") for d, a in entries)):
        return set(prior.get(req["case_id"], ())), "prior exact-asset observations" if prior.get(req["case_id"]) else "visual gate closed"
    return None, "raw reports"


class RawData:
    def __init__(self, root):
        data = tables(root)
        self.ads = {a["ad_id"]: a for a in data["ads"]}
        self.scopes = index(data["case_scopes"], "case_id")
        self.deliveries = index(data["delivery_report"], "scope_id")
        self.outcomes = index(data["outcome_reports"], "delivery_id", "event", "stage")
        self.checks = index(data["secondary_reports"], "delivery_id", "metric")
        self.caps = index(data["ad_limits"], "scope_id", "ad_id")
        self.tests = index(data["ab_tests"], "delivery_id")

    def candidates(self, req, prior):
        day, q = req["as_of"], req["question"]
        balance = money(req["budget_usd"])
        sign = {"<=": operator.le, ">=": operator.ge, "<": operator.lt, ">": operator.gt}[req["secondary_operator"]]
        risk = exact(req["secondary_limit_pct"])
        min_match = re.search(r"at least (\d+) confirmed outcomes", q, re.I)
        minimum = int(min_match[1]) if min_match else 1
        eligible, group = [], defaultdict(list)
        for scope in self.scopes[req["case_id"],]:
            if not scope["eligible"]:
                continue
            sid = scope["scope_id"]
            for raw in self.deliveries[sid,]:
                if raw["delivery_date"] > day:
                    continue
                did, aid = raw["delivery_id"], raw["ad_id"]
                ad = self.ads[aid]
                if (ad["ad_source"], ad["campaign_id"]) != ("campaign", req["campaign_id"]):
                    continue
                auth = snapshots(self.caps[sid, aid], day, lambda a: (a["effective_on"], a["reported_on"], a["limit_id"]))
                scope_cap = money(scope["max_spend_usd"]) if scope["max_spend_usd"] is not None else balance
                t = [x for x in self.outcomes[did, req["success_event"], "outcome"]
                     if "signed seven-day reconciliation" not in q.lower() or
                     "signed seven-day reconciliation" in (x["measurement_definition"] or "").lower()]
                o = snapshots(t, day, lambda a: (a["reported_on"], a["report_id"]))
                s = snapshots(self.checks[did, req["secondary_metric"]], day, lambda a: (a["reported_on"], a["report_id"]))
                extra = snapshots(self.checks[did, "live_mode_misrouting_rate"], day,
                                  lambda a: (a["reported_on"], a["report_id"]))
                num, den = s.get("numerator"), s.get("denominator")
                audit = Q(100 * num, den) if num is not None and den else None
                bounded = False
                if "worst-case rate" in q and den and num is None:
                    resolved = re.search(r"(\d+) have been adjudicated", q)
                    errors = re.search(r"records (\d+) misroutes", q)
                    fixed = re.search(r"denominator stays (\d+)", q)
                    if resolved and errors and fixed and int(fixed[1]) == den:
                        audit = Q(100 * (den - int(resolved[1]) + int(errors[1])), den)
                        bounded = True
                count = o.get("count")
                allowed = audit is not None and sign(audit, risk) and (bounded or (s.get("settles_on") or "") <= day)
                if "Require zero live-mode misroutes" in q:
                    allowed &= extra.get("numerator") == 0 and bool(extra.get("denominator"))
                spend = exact(raw["spend_usd"])
                grant = balance if auth.get("max_spend_usd") is None else money(auth["max_spend_usd"])
                record = dict(raw, approval=auth, scope_cap=scope_cap, grant=grant, good=count,
                              audit_ok=allowed, historical_spend=spend, secondary=s, outcome=o,
                              test_rows=[t for t in self.tests[did,] if t["reported_on"] <= day],
                              market=scope["region"] or scope["country"])
                eligible.append((record, ad))
                group[aid, sid].append(record)
        allowed_media, evidence_type = served_eligibility(req, eligible, prior)
        rows, facts = {}, []
        for pair, entries in group.items():
            a = entries[0].copy()
            why = []
            if len(entries) != 1:
                logs = [r["assignment_method"].lower() for x in entries for r in x["test_rows"]]
                ok = len(logs) == len(entries) and all(
                    ("disjoint subjects" in text and "distinct eligible keys across the entire experiment" in text)
                    or ("passed deduplication" in text and "no replacements" in text) for text in logs)
                if (ok and all(x["good"] is not None and x["secondary"].get("numerator") is not None
                               and (x["secondary"].get("settles_on") or "") <= day
                               and (x["outcome"].get("settles_on") or "") <= day for x in entries)
                        and len({x["secondary"]["window_days"] for x in entries}) == 1):
                    a["good"] = sum(x["good"] for x in entries)
                    a["historical_spend"] = sum(x["historical_spend"] for x in entries)
                    a["audit_ok"] = sign(Q(100 * sum(x["secondary"]["numerator"] for x in entries),
                                          sum(x["secondary"]["denominator"] for x in entries)), risk)
                else:
                    why.append("ambiguous or unsettled multi-delivery history")
            contam = any(re.search(r"automatic audience expansion|cannot clear household overlap", t["assignment_method"], re.I)
                         and "treatment" in t["assignment_method"].lower().split(".", 1)[0]
                         for x in entries for t in x["test_rows"])
            if contam:
                why.append("confounded assignment/exposure")
            if allowed_media is not None and not all(x["delivery_id"] in allowed_media for x in entries):
                why.append("asset does not establish the signed placement cue")
            if not a["audit_ok"]:
                why.append("secondary gate not established")
            count, spent = a["good"], a["historical_spend"]
            if count is None or count < minimum or spent <= 0 or (a["outcome"].get("settles_on") or "") > day:
                why.append("no settled qualifying yield meeting request conditions")
            cap = min(balance, a["scope_cap"], a["grant"])
            slots = a["approval"].get("remaining_capacity")
            if slots is not None and count and spent:
                cap = min(cap, int(slots * spent * 100 / count))
            if cap <= 0:
                why.append("no spend room")
            unit = unit_contribution(req, pair[0], a["approval"])
            k = Q(count, 1) / spent if count is not None and spent else Q()
            if req["objective"] == "net_value":
                k = k * unit - 1 if unit is not None else Q()
            if k <= 0:
                why.append("no positive marginal value")
            rows[pair] = dict(a, pair=pair, cap=cap, marginal=k, unit=unit, why=why)
            facts.append(dict(pair=pair, deliveries=[x["delivery_id"] for x in entries], count=count,
                              review=[a["secondary"].get("numerator"), a["secondary"].get("denominator")],
                              limit=a["approval"].get("limit_id"), cap=cap, blockers=why))
        return rows, evidence_type, facts


def unit_contribution(req, ad, cap):
    credit = exact(req["incentive_cost_usd"] or 0)
    if req["outcome_value_usd"]:
        return exact(req["outcome_value_usd"]) - credit
    q = req["question"].lower()
    for m in re.finditer(r"\$([\d.]+)(?: per qualifying unit)? for (ad_\d+)", q):
        earlier = q[:m.start()]
        dates = re.findall(r"effective on (\d{4}-\d\d-\d\d)", earlier)
        if m[2] == ad and dates and dates[-1] <= req["as_of"]:
            return exact(m[1]) if "already reflect" in q else exact(m[1]) - credit
    m = re.search(r"contribution is \$([\d.]+) per qualifying", cap.get("reason", ""), re.I)
    return exact(m[1]) - credit if m else None


def options(req, rows):
    """Enumerate indivisible bookings directly; solve local caps by ordered marginal bands."""
    q = req["question"]
    lower = q.lower()
    budget = money(req["budget_usd"])
    if "bundle overlaps" in lower:
        lookup = {(a, r["market"]): (a, s) for (a, s), r in rows.items()}
        inputs = re.findall(r"spend \$(\d+) on (ad_\d+) in (\w+) for (\d+) qualifying orders from (\d+) installs with (\d+)", q)
        single = [(lookup[ad, market], 100 * int(c), int(y), int(n), int(k))
                  for c, ad, market, y, n, k in inputs]
        counts = {m: (int(n), int(k)) for k, n, m in re.findall(r"(\d+)(?: uninstall[s]?)? from (\d+) (\w+) installs", q)}
        b = re.search(r"Two-market bundle: (.+?)\. The bundle", q)[1]
        bundle = [(lookup[ad, m], 100 * int(c), int(y), *counts[m])
                  for c, m, ad, y in re.findall(r"\$(\d+) on (\w+) (ad_\d+) for (\d+)", b)]
        assert len(single) == len(bundle) == 2
        local = re.search(r"(\d+)% uninstall cap in every funded market", q)
        tests = [([], {})]
        for choice in ([single[0]], [single[1]], single, bundle):
            pay = {p: c for p, c, y, n, k in choice}
            if (sum(pay.values()) <= budget and all(c <= rows[p]["cap"] for p, c in pay.items())
                    and 100 * sum(k for _, _, _, _, k in choice) <=
                    exact(req["secondary_limit_pct"]) * sum(n for _, _, _, n, _ in choice)
                    and (not local or all(100 * k <= int(local[1]) * n for p, c, y, n, k in choice))):
                tests.append((choice, pay))
        return "bundle", [(Q(sum(leg[2] for leg in choice)), pay) for choice, pay in tests]
    if "full-budget alternatives" in lower or "no partial blocks" in lower:
        possible = [(Q(), {})]
        for pair, c in rows.items():
            cap = c["approval"]
            if not cap.get("max_spend_usd") or not re.search(r"signed.*(?:booking|block|reservation)", cap["reason"], re.I):
                continue
            price = money(cap["max_spend_usd"])
            why = set(c["why"]) - {"no positive marginal value"}
            if why or not 0 < price <= c["cap"]:
                continue
            count = Q(price, 100) * c["good"] // c["historical_spend"]
            gain = (count * c["unit"] - Q(price, 100) if c["unit"] is not None else Q()
                    ) if req["objective"] == "net_value" else Q(count)
            if gain > 0:
                possible.append((gain, {pair: price}))
        return "fixed block", possible
    if "shared cap covers" in lower:
        group, cap = shared(req)
        feasible = [x for x in rows.values() if not x["why"]]
        if len({x["pair"][1] for x in feasible}) != len(feasible):
            raise ValueError("New crossing scope structure needs an independent integer solver")
        balance = {True: cap, False: budget}
        mode = "shared cap"
    else:
        group, balance, mode = set(), {True: budget, False: budget}, "ordinary/capacity"
    room = {c["pair"][1]: c["scope_cap"] for c in rows.values()}
    spend, gain = {}, Q()
    for c in sorted(rows.values(), key=lambda x: (-x["marginal"], x["pair"][1], x["pair"][0])):
        if c["why"]:
            continue
        ad, sid = c["pair"]
        bucket = ad in group
        n = min(c["cap"], budget, room[sid], balance[bucket])
        if n > 0:
            spend[c["pair"]] = n
            budget -= n
            room[sid] -= n
            balance[bucket] -= n
            gain += c["marginal"] * n / 100
    return mode, [(gain, spend)]


def shared(req):
    q = req["question"]
    names = re.search(r"shared cap covers (.*?)\.", q, re.I)[1]
    group = set(re.findall(r"ad_\d+", names))
    cap = max((stamp, money(x)) for stamp, x in
              re.findall(r"published and effective on (\d{4}-\d\d-\d\d) (?:was|is) \$([\d.]+)", q)
              if stamp <= req["as_of"])[1]
    return group, cap


def run(args):
    dataset = RawData(args.dataset)
    prior = {}
    if args.prior_visual:
        for t in map(json.loads, args.prior_visual.open(encoding="utf-8")):
            for did in (t.get("model_assessment") or {}).get("used_for_rollout", []):
                prior.setdefault(t["case_id"], []).append(did)
    plans, reqs = csv_read(args.csv), csv_read(args.dataset / "marketing_requests.csv")
    assert plans.keys() == reqs.keys() and len(plans) == 500
    results = {}
    for ci, req in reqs.items():
        rows, evidence_type, facts = dataset.candidates(req, prior)
        shape, choices = options(req, rows)
        best, desired = max(choices, key=lambda x: (x[0], -sum(x[1].values())))
        offered = {(v["ad_variant_id"], v["scope"]["scope_id"]): money(v["allocation_usd"])
                   for v in json.loads(plans[ci]["allocations_json"])}
        if shape in ("fixed block", "bundle"):
            actual = next((score for score, allocation in choices if allocation == offered), None)
        else:
            scope = defaultdict(int)
            for k, cents in offered.items():
                scope[k[1]] += cents
            valid = (sum(offered.values()) <= money(req["budget_usd"]) and all(
                k in rows and not rows[k]["why"] and 0 < n <= rows[k]["cap"] and
                scope[k[1]] <= rows[k]["scope_cap"] for k, n in offered.items()))
            if valid and shape == "shared cap":
                group, cap = shared(req)
                valid = sum(n for k, n in offered.items() if k[0] in group) <= cap
            actual = sum((Q(n, 100) * rows[k]["marginal"] for k, n in offered.items()), Q()) if valid else None
        results[ci] = dict(shape=shape, evidence=evidence_type, objective=req["objective"], best=str(best),
                           submitted=None if actual is None else str(actual),
                           independent=[[*p, n] for p, n in sorted(desired.items())],
                           observed=[[*p, n] for p, n in sorted(offered.items())],
                           exact_match=desired == offered, better=actual is None or best > actual, facts=facts)
    args.stage.mkdir(parents=True, exist_ok=True)
    (args.stage / "independent-allocations.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    print("Independently enumerated", dict(Counter(v["shape"] for v in results.values())))
    for ci, v in results.items():
        if not v["exact_match"]:
            print(ci, v["shape"], v["evidence"], "oracle:", v["independent"], v["best"], "submitted:", v["observed"], v["submitted"])


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--dataset", type=Path, default=Path("dataset"))
    p.add_argument("--csv", required=True, type=Path)
    p.add_argument("--stage", required=True, type=Path)
    p.add_argument("--prior-visual", type=Path)
    run(p.parse_args())
