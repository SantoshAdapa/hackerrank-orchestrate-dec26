"""Planner-side parsing of explicit, dated booking terms."""

import re
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from itertools import combinations


NUM = r"[0-9]+(?:\.[0-9]+)?"
USD = rf"\$({NUM})"


def shared_limit(request):
    q = request["question"]
    members = re.search(r"shared cap covers ([^.]+)\.", q, re.I)
    if not members:
        return None
    ads = frozenset(re.findall(r"\bad_\d+\b", members[1]))
    prices = [(day, Decimal(price)) for day, price in re.findall(
        rf"shared cap published and effective on (\d{{4}}-\d{{2}}-\d{{2}}) (?:was|is) {USD}", q, re.I)
              if day <= request["as_of"]]
    if not ads or not prices:
        raise ValueError("Shared cap stated without usable signed terms at cutoff")
    return ads, max(prices)[1]


def booking_kind(request):
    q = request["question"].lower()
    if "bundle overlaps" in q and "cannot be prorated" in q:
        return "bundle"
    if "no partial blocks" in q or "full-budget alternatives" in q:
        return "one_block"
    return "shared" if "shared cap covers" in q else "linear"


def contribution(request, ad_id, cap_record):
    """Unit contribution before the explicit incentive, unless terms already net it."""
    incentive = Decimal(request["incentive_cost_usd"] or "0")
    if request["outcome_value_usd"]:
        return Decimal(request["outcome_value_usd"]) - incentive
    q = request["question"]
    dated = re.search(r"contribution terms published and effective on (\d{4}-\d\d-\d\d) are ([^.]+)", q, re.I)
    if dated and dated[1] <= request["as_of"]:
        for price, ad in re.findall(rf"{USD}(?: per qualifying unit)? for (ad_\d+)", dated[2]):
            if ad == ad_id:
                return Decimal(price) if "already reflect returns and offer credits" in q.lower() else Decimal(price) - incentive
    source = cap_record["reason"] if cap_record else ""
    terms = re.search(rf"\bcontribution(?:\s+is|\s+of)?\s+{USD}\s+per qualifying", source, re.I)
    if terms:
        return Decimal(terms[1]) - incentive
    return None


@dataclass(frozen=True)
class Leg:
    ad: str
    scope: str
    price: Decimal
    count: int
    bad: int | None = None
    reviewed: int | None = None


def line(leg):
    return {"ad_variant_id": leg.ad, "scope": {"scope_id": leg.scope}, "allocation_usd": float(leg.price)}


def shared_rollout(candidates, budget, shared):
    """Min-cost flow for crossing scope and shared-ad caps; capacities are cents."""
    ads, amount = shared
    source, sink = "start", "end"
    edges, choices = [], []

    def cents(x):
        return int(x * 100)

    def add(a, b, capacity, cost=Fraction()):
        i = len(edges)
        edges.extend(([a, b, capacity, cost], [b, a, 0, -cost]))
        return i

    add(source, "budget", cents(budget))
    add("budget", "grouped", cents(amount))
    scope_nodes = set()
    for c in sorted((x for x in candidates if not x.blockers),
                    key=lambda x: (x.scope["scope_id"], x.delivery["ad_id"])):
        aid, sid = c.delivery["ad_id"], c.scope["scope_id"]
        if sid not in scope_nodes:
            scope_nodes.add(sid)
            cap = Decimal(str(c.scope["max_spend_usd"])) if c.scope["max_spend_usd"] is not None else budget
            add(sid, sink, cents(cap))
        key = add("grouped" if aid in ads else "budget", sid, cents(c.cap), -Fraction(c.merit))
        choices.append((aid, sid, key))

    # Shortest residual paths may reroute earlier choices via reverse edges.
    nodes = {source, sink, "budget", "grouped"} | scope_nodes
    while True:
        cost, previous = {source: Fraction()}, {}
        for _ in range(len(nodes) - 1):
            changed = False
            for i, (a, b, left, marginal) in enumerate(edges):
                if left <= 0 or a not in cost:
                    continue
                next_cost = cost[a] + marginal
                if b not in cost or next_cost < cost[b]:
                    cost[b], previous[b] = next_cost, i
                    changed = True
            if not changed:
                break
        if cost.get(sink, 0) >= 0:
            break
        vertex, path = sink, []
        while vertex != source:
            index = previous[vertex]
            if index in path:
                raise ArithmeticError("Unexpected residual cycle in shared spend optimization")
            path.append(index)
            vertex = edges[index][0]
        push = min(edges[i][2] for i in path)
        for i in path:
            edges[i][2] -= push
            edges[i ^ 1][2] += push
    result, spend = [], Decimal(0)
    for aid, sid, index in choices:
        money = Decimal(edges[index ^ 1][2]) / 100
        if money > 0:
            result.append(line(Leg(aid, sid, money, 0)))
            spend += money
    return result, budget - spend


def block_plan(candidates, budget, req):
    options, forecasts = [], {}
    for c in candidates:
        cap = c.cap_record
        if (c.scope["eligible"] != 1 or c.delivery["ad_source"] != "campaign"
                or c.delivery["campaign_id"] != req["campaign_id"] or not cap or cap["max_spend_usd"] is None
                or not re.search(r"signed.*(?:block|booking|reservation)", cap["reason"], re.I)):
            continue
        price = Decimal(str(cap["max_spend_usd"]))
        count = (Fraction(price) * c.count // Fraction(c.spend)) if c.count is not None and c.spend > 0 else None
        value = count
        note = {"status": "projected" if count is not None else "unavailable", "quoted_cost_usd": float(price),
                "qualifying_outcomes": count, "approval_id": cap["limit_id"],
                "method": "signed whole block, rounded down"}
        if req["objective"] == "net_value":
            term = contribution(req, c.delivery["ad_id"], cap)
            value = count * term - price if count is not None and term is not None else None
            note.update(net_value_usd=float(value) if value is not None else None,
                        net_contribution_per_outcome_usd=float(term) if term is not None else None,
                        incentive_per_outcome_usd=float(req["incentive_cost_usd"] or 0))
        # Forecast both options, including a losing or negative-value option.
        blockers = [x for x in c.blockers if x != "no confirmed positive objective value"]
        if not 0 < price <= min(budget, c.cap):
            blockers.append("quoted amount exceeds the authorized spend room")
        if value is None or value <= 0:
            blockers.append("no positive whole-booking value established")
        note.update(feasible=not blockers, blockers=blockers)
        key = (c.delivery["ad_id"], c.scope["scope_id"])
        forecasts[key] = note
        if not blockers:
            options.append((value, -price, key[0], Leg(*key, price, count)))
    if not options:
        return [], budget, forecasts
    _, _, _, leg = max(options, key=lambda x: x[:3])
    return [line(leg)], budget - leg.price, forecasts


def bundle_plan(req, candidates, budget):
    q = req["question"]
    parts = re.split(r"\.\s+", q)
    market_cap = re.search(r"(\d+(?:\.\d+)?)% uninstall cap in every funded market", q, re.I)
    account_limit = Decimal(req["secondary_limit_pct"])
    options = {}
    bundle_terms = []
    bundle_counts = {}
    scopes = {}
    authorized = {}
    for c in candidates:
        if c.scope["eligible"] == 1 and c.delivery["ad_source"] == "campaign" and c.delivery["campaign_id"] == req["campaign_id"]:
            market = (c.scope["region"] or c.scope["country"]).casefold()
            scopes[c.scope["scope_id"]] = c.scope
            per_ad = c.cap_record["max_spend_usd"] if c.cap_record else None
            allowed = budget if per_ad is None else Decimal(str(per_ad))
            key = c.delivery["ad_id"], market
            if key in authorized and authorized[key][0] != c.scope["scope_id"]:
                raise ValueError(f"Ambiguous projected booking market {market}")
            authorized[key] = c.scope["scope_id"], allowed

    def bind(ad, market, price, count, bad, reviewed):
        market = market.strip().casefold()
        entry = authorized.get((ad, market))
        if entry is None:
            return None
        sid, _ = entry
        return Leg(ad, sid, Decimal(price), int(count), int(bad), int(reviewed))

    for sentence in parts:
        m = re.search(rf"^([^:]+):\s+spend {USD} on (ad_\d+) in (.+?) for (\d+) qualifying orders"
                      r" from (\d+) installs with (\d+) expected uninstalls?\b", sentence, re.I)
        if m:
            name, price, ad, market, good, reviewed, bad = m.groups()
            leg = bind(ad, market, price, good, bad, reviewed)
            if leg:
                options[name] = [leg]
        if "bundle:" in sentence.lower():
            bundle_terms = re.findall(rf"{USD}\s+on (.+?)\s+(ad_\d+)\s+for\s+(\d+)", sentence, re.I)
        if "bundle projects" in sentence.lower():
            bundle_counts = {market.strip().casefold(): (bad, reviewed) for bad, reviewed, market in
                             re.findall(r"(\d+)(?: uninstalls?)? from (\d+) (.+?) installs", sentence, re.I)}
    if bundle_terms and all(m.strip().casefold() in bundle_counts for _, m, _, _ in bundle_terms):
        bundle = [bind(ad, market, price, good, *bundle_counts[market.strip().casefold()])
                  for price, market, ad, good in bundle_terms]
        if all(bundle):
            options["bundle"] = bundle
    if not options:
        return [], budget, {}
    limits = {v[0]: Decimal(str(scopes[v[0]]["max_spend_usd"]))
              if scopes[v[0]]["max_spend_usd"] is not None else budget for v in authorized.values()}
    caps = {(aid, v[0]): v[1] for (aid, _), v in authorized.items()}
    best = (0, Decimal(0), ())
    for n in range(1, len(options) + 1):
        for selection in combinations(sorted(options), n):
            if "bundle" in selection and n != 1:
                continue
            legs = tuple(leg for k in selection for leg in options[k])
            spend = sum(x.price for x in legs)
            if spend > budget:
                continue
            if any(sum(x.price for x in legs if x.scope == s) > cap for s, cap in limits.items()):
                continue
            if any(sum(x.price for x in legs if (x.ad, x.scope) == key) > cap for key, cap in caps.items()):
                continue
            if sum(x.bad for x in legs) * 100 > sum(x.reviewed for x in legs) * account_limit:
                continue
            if market_cap and any(
                    sum(x.bad for x in legs if x.scope == s) * 100 >
                    sum(x.reviewed for x in legs if x.scope == s) * Decimal(market_cap[1]) for s in limits):
                continue
            gain = sum(x.count for x in legs)
            if (gain, -spend) > best[:2]:
                best = gain, -spend, legs
    chosen = best[2]
    return [line(x) for x in chosen], budget + best[1], {(x.ad, x.scope): {
        "status": "projected", "qualifying_outcomes": x.count, "secondary_numerator": x.bad,
        "secondary_denominator": x.reviewed,
        "method": "fixed signed projection, secondary guardrail checked across booked legs",
    } for x in chosen}
