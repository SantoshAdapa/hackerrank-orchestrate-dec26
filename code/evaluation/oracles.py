"""Exhaustive allocation oracles. No planner modules or parsed planner terms."""

import itertools
import re
from collections import defaultdict
from fractions import Fraction


def amount(value):
    return Fraction(str(value))


def value_per_outcome(req, variant, approval):
    credit = amount(req["incentive_cost_usd"] or 0)
    if req["outcome_value_usd"]:
        return amount(req["outcome_value_usd"]) - credit
    clauses = re.split(r"\. +", req["question"])
    for clause in clauses:
        date = re.search(r"\b(20\d\d-\d\d-\d\d)\b", clause)
        if date is None or date[0] > req["as_of"] or "contribution terms" not in clause.lower():
            continue
        term = re.search(r"\$([\d.]+)[^$]*?\bfor\s+" + re.escape(variant) + r"\b", clause)
        if term:
            return amount(term[1]) - (0 if "already reflect returns and offer credits" in req["question"].lower() else credit)
    reason = approval["reason"] if approval else ""
    price = re.search(r"\$([\d.]+)\s+per qualifying", reason)
    return amount(price[1]) - credit if price and "contribution" in reason.lower() else None


def rule_type(question):
    question = question.lower()
    if "bundle overlaps" in question:
        return "overlap"
    if "full-budget alternatives" in question or "no partial blocks" in question:
        return "indivisible"
    if "shared cap covers" in question:
        return "shared"
    return "separable"


def shared_terms(req):
    q = req["question"]
    assignments = re.search(r"shared cap covers.*?\.", q, re.I)
    if assignments is None:
        return None
    group = set(re.findall(r"ad_[0-9]+", assignments[0]))
    approved = {}
    for sentence in re.split(r"\. +", q):
        if "shared cap published and effective" not in sentence.lower():
            continue
        stamp, price = re.search(r"\d{4}-\d{2}-\d{2}", sentence), re.search(r"\$([0-9.]+)", sentence)
        if stamp and price and stamp[0] <= req["as_of"]:
            approved[stamp[0]] = amount(price[1].rstrip("."))
    return group, approved[max(approved)] if approved else None


def intersection(rows):
    n = len(rows)
    matrix = [list(map(Fraction, a)) + [Fraction(b)] for a, b in rows]
    for i in range(n):
        pivot = next((j for j in range(i, n) if matrix[j][i]), None)
        if pivot is None:
            return None
        matrix[i], matrix[pivot] = matrix[pivot], matrix[i]
        factor = matrix[i][i]
        matrix[i] = [x / factor for x in matrix[i]]
        for j in range(n):
            if j != i and matrix[j][i]:
                factor = matrix[j][i]
                matrix[j] = [x - factor * y for x, y in zip(matrix[j], matrix[i])]
    return [r[-1] for r in matrix]


def shared_oracle(candidates, budget, shared):
    """Enumerate every vertex of the bounded feasible polytope, with exact math."""
    ad_group, shared_cap = shared
    people = [c for c in candidates.values() if c["feasible"]]
    if not people:
        return Fraction(), {}
    if len(people) > 7 or shared_cap is None:
        raise ValueError("shared-cap oracle needs a bounded, fully parsed option set")
    pairs = [c["variant"] for c in people]
    weights = [c["weight"] for c in people]
    n = len(pairs)
    constraints = [([1] * n, budget), ([int(aid in ad_group) for aid, _ in pairs], shared_cap)]
    for sid in sorted({s for _, s in pairs}):
        row = [int(s == sid) for _, s in pairs]
        constraints.append((row, next(c["scope_cap"] for c in people if c["variant"][1] == sid)))
    for i, c in enumerate(people):
        constraints.append(([int(j == i) for j in range(n)], c["cap"]))
        constraints.append(([-int(j == i) for j in range(n)], 0))
    best = Fraction(), {}
    for boundary in itertools.combinations(constraints, n):
        corner = intersection(boundary)
        if (corner is None or any((x * 100).denominator != 1 for x in corner) or
                any(sum(x * p for x, p in zip(row, corner)) > bound for row, bound in constraints)):
            continue
        value = sum(x * w for x, w in zip(corner, weights))
        if value > best[0]:
            best = value, {k: x for k, x in zip(pairs, corner) if x}
    return best


def indivisible_options(req, candidates, budget):
    options = [({}, Fraction(), {})]
    for c in candidates.values():
        approval = c["cap_row"]
        if not c["feasible"] or not approval or approval["max_spend_usd"] is None:
            continue
        reason = approval["reason"].lower()
        if "signed" not in reason or not any(n in reason for n in ("booking", "block", "reservation")):
            continue
        price = amount(approval["max_spend_usd"])
        if not 0 < price <= min(c["cap"], budget):
            continue
        quantity = (price * c["outcomes"]) // c["spend"]
        value = Fraction(quantity)
        forecast = {"qualifying_outcomes": quantity}
        if req["objective"] == "net_value":
            term = value_per_outcome(req, c["variant"][0], approval)
            if term is None:
                continue
            value = quantity * term - price
            forecast["net_value_usd"] = value
        if value > 0:
            k = c["variant"]
            options.append(({k: price}, value, {k: forecast}))
    return options


def overlapping_options(req, candidates, budget):
    """Read signed immutable leg projections and check every combination."""
    lines = re.split(r"\. +", req["question"])
    auth = {}
    for c in candidates.values():
        if not c["authorized"]:
            continue
        region = (c["scope"]["region"] or c["scope"]["country"]).casefold()
        auth[c["variant"][0], region] = c
    singles = []
    bundle = []
    bundle_inputs = {}
    for entry in lines:
        if re.search(r"\bspend\b.*\bexpected uninstalls?\b", entry, re.I):
            fields = re.search(r"\$([\d.]+)\s+on\s+(ad_\d+)\s+in\s+(.+?)\s+for\s+(\d+)", entry, re.I)
            counts = re.search(r"from (\d+) installs with (\d+)", entry, re.I)
            if fields and counts:
                price, aid, place, successes = fields.groups()
                singles.append((aid, place.casefold(), amount(price), int(successes), int(counts[2]), int(counts[1])))
        elif "bundle:" in entry.lower():
            bundle = [(aid, place.casefold(), amount(price), int(ok)) for price, place, aid, ok in
                      re.findall(r"\$([0-9.]+) on ([\w –]+?)\s+(ad_\d+) for (\d+)", entry)]
        elif "bundle projects " in entry.lower():
            bundle_inputs = {place.casefold(): (int(mis), int(total)) for mis, total, place in
                             re.findall(r"(\d+)(?: uninstalls?)? from (\d+) ([\w –]+?) installs", entry, re.I)}
    if not singles or not bundle or not all(leg[1] in bundle_inputs for leg in bundle):
        raise ValueError("signed overlapping booking terms could not be independently reconstructed")
    full_bundle = tuple((*leg, *bundle_inputs[leg[1]]) for leg in bundle)
    combinations = [seq for n in range(1, len(singles) + 1) for seq in itertools.combinations(singles, n)]
    combinations.append(full_bundle)  # the bundle cannot coexist with any standalone leg
    answers = [({}, Fraction(), {})]
    portfolio_cap = amount(req["secondary_limit_pct"])
    local = re.search(r"(\d+(?:\.\d+)?)% uninstall cap in every funded market", req["question"])
    for selection in combinations:
        if any((leg[0], leg[1]) not in auth for leg in selection):
            continue
        spend, scope_spend, by_market = defaultdict(Fraction), defaultdict(Fraction), defaultdict(lambda: [0, 0])
        projected = defaultdict(lambda: {"qualifying_outcomes": 0, "secondary_numerator": 0, "secondary_denominator": 0})
        cap_ok = True
        for aid, region, usd, good, bad, review in selection:
            row = auth[aid, region]
            key, sid = row["variant"], row["variant"][1]
            scope_spend[sid] += usd
            spend[key] += usd
            if (scope_spend[sid] > row["scope_cap"] or
                    row["cap_row"] and row["cap_row"]["max_spend_usd"] is not None
                    and spend[key] > amount(row["cap_row"]["max_spend_usd"])):
                cap_ok = False
            by_market[region][0] += bad
            by_market[region][1] += review
            projected[key]["qualifying_outcomes"] += good
            projected[key]["secondary_numerator"] += bad
            projected[key]["secondary_denominator"] += review
        num, den = [sum(pair[i] for pair in by_market.values()) for i in range(2)]
        if not cap_ok or sum(spend.values()) > budget or not den or Fraction(100 * num, den) > portfolio_cap:
            continue
        if local and any(100 * n > amount(local[1]) * d for n, d in by_market.values()):
            continue
        answers.append((dict(spend), Fraction(sum(x[3] for x in selection)), dict(projected)))
    return answers
