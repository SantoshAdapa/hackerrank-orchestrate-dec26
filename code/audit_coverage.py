"""Structure/content audit independent of the scorer and planner."""

import argparse
import ast
import csv
import json
import re
import sqlite3
from collections import Counter, defaultdict
from decimal import Decimal, ROUND_HALF_EVEN
from pathlib import Path


TABLE_IDS = {
    "ads": "ad_id", "case_scopes": "scope_id", "delivery_report": "delivery_id",
    "outcome_reports": "report_id", "secondary_reports": "report_id", "ad_limits": "limit_id",
    "video_segment_metrics": "segment_report_id", "ab_tests": "comparison_id",
}


def load(path):
    with path.open(encoding="utf-8", newline="") as f:
        return {r["case_id"]: r for r in csv.DictReader(f)}


def rows(root, table):
    file = root / f"{table}.sqlite"
    with sqlite3.connect(file.resolve().as_uri() + "?mode=ro&immutable=1", uri=True) as c:
        c.row_factory = sqlite3.Row
        return [dict(r) for r in c.execute("SELECT * FROM " + table)]


def rx(pattern, value):
    return re.search(pattern, value, re.I)


def requests_checks(q, caps, analyzed, proposed, creative, rec):
    """A matched request clause and its minimum checkable output element."""
    full, q = q, q.lower()
    results = {}
    rationale = rec["rationale"].lower()
    targets = rec["decision_metrics_json"]
    has_alloc = bool(rec["allocations_json"])

    def check(name, asked, supplied):
        if asked:
            results[name] = bool(supplied)

    asks_brief = rx(r"needs a brief for one new|design a new (?:still|image|ad)|new still-image ad|give a usable creative brief", q)
    asks_idea = rx(r"suggest one idea from the peer creative|recommend.*(?:opening edit|copy edit)|"
                   r"one next creative variation|what exactly should we keep visible", q)
    check("new creative brief", asks_brief, any(x.get("ad_variant_id") is None and rx(r"headline|caption|copy", x["proposed_change"])
          and rx(r"cta|button|call.to.action", x["proposed_change"]) and rx(r"\bstill\b|image|video|scene", x["proposed_change"])
          for x in creative))
    check("creative cue or idea", asks_idea, creative)
    requests_test = rx(r"\b(?:propose|draft|sketch|design|recommend|specify)\b.{0,95}\b(?:test|comparison|experiment)\b"
                       r"|\btestable sentence\b|\b(?:give|design) a (?:controlled|clean|useful) follow-up"
                       r"|what (?:should a follow-up isolate|to test next)|how would you test|"
                       r"one way to reduce the return risk|could an isolated|(?:would|should) .{0,90}(?:improve verified opens|"
                       r"lead the ad|reduce location errors|before the high-level benefit|before the festive montage)"
                       r"|ready creative|suggest a controlled next test", q)
    zero_condition = "only if" in q and "settled count of zero" in q
    if zero_condition:
        test_ok = (bool(proposed) if "has a settled zero" in rationale else
                   not proposed and ("no verified settled zero" in rationale))
    else:
        test_ok = any(x["arms"] and x["varied"] and x["held_fixed"] and x.get("decision_rule") for x in proposed)
    check("follow-up test or documented gate", requests_test or zero_condition, test_ok)
    wants_comparison = rx(r"completed (?:a/b|comparison|test|trial)|past readout|assigned.arm readout|review the a/b|"
                          r"what can we claim|single creative edit|both completed arms|reported caption lift|"
                          r"what did the historical (?:test|comparison)|what did the (?:finished |existing )?(?:trial|experiment|comparison)", q)
    check("completed arms and claim assessment", wants_comparison,
          any(a.get("arm_results") and a.get("finding") and a.get("varied") and len(a["arms"]) >= 2 for a in analyzed))
    signed_quote = [cap for cap in caps if rx(
        r"\bcosts \$\d+.*total|\$\d+(?:\.\d+)?(?: of media)? (?:for )?(?:each|per) arm", cap)]
    quote = rx(r"\$\d+(?:\.\d+)?(?:[^.]{0,35})\b(?:per[- ]arm|for each arm|each arm|one-time fee)\b", full) or (
        signed_quote and rx(r"test|experiment|settled result|readout|arms can report", full))
    check("priced test feasibility", quote,
          any(all(x.get(k) is not None for k in ("estimated_cost_usd", "available_for_test_usd", "fits_budget"))
              for x in proposed))
    due = (requests_test or quote) and rx(r"\b(?:\d{4}-\d\d-\d\d|(?:january|february|march|april|may|june|july|"
          r"august|september|october|november|december)\s+\d{1,2})\b", q) and rx(
          r"report by|settle by|result (?:deadline|by)|review is on|readout|test deadline", q)
    check("test result deadline", due, any(all(x.get(k) is not None for k in
          ("test_result_deadline", "estimated_readout", "delivery_days", "reporting_days", "fits_deadline")) for x in proposed))
    check("fixed-block alternative forecasts", rx(r"no partial blocks|full-budget alternatives", q),
          any(x.get("booking_option") for x in targets))
    check("signed bundle forecasts", rx(r"bundle overlaps", q), any(x.get("forecast") for x in targets))
    check("bounded audit or counterfactual", rx(r"worst-case rate|stress.test.*(?:one additional|a second)|"
          r"largest number of .{0,35} could tolerate", q),
          any("worst_case_rate_pct" in x["secondary"] or x.get("sensitivity") for x in targets))
    check("peer/archived benchmark judgement", rx(r"benchmark|engagement target", q),
          rx(r"no numeric (?:target|benchmark)|not (?:a |an )?(?:fair|valid|defensible)?\s*benchmark|"
             r"not comparable as a benchmark|benchmark.*(?:match|not)", rationale))
    check("served window and cue", rx(r"playback window|portion viewers saw|what played|served cut|footage that actually played", q)
          and has_alloc, any(rx(r"playback span|reported window|served (?:interval|window)", x["detail"])
          for x in rec["evidence_refs_json"]))
    check("visible creative clearance", rx(r"what exactly should we keep visible|what can go live today|check the address visible", q),
          any(rx(r"approved .*cue|approved catalog wording", x["element"]) for x in creative))
    check("funnel comparison", rx(r"final result disagree|form.submission story|order starts|client asks why", q),
          any(rx(r"upstream|/.*qualifying|confirmed.{0,25}from.{0,25}starts", s["detail"])
              for s in rec["evidence_refs_json"]) or "upstream" in rationale)
    return results


def citation_review(req, row, known):
    cite = row["evidence_refs_json"]
    failures, verified, unresolved = [], 0, 0
    year = req["as_of"]
    def number(s):
        return Decimal(s.replace("$", "").replace(",", ""))

    def is_visible(r):
        return all((r.get(k) or "") <= year for k in ("reported_on", "effective_on", "delivery_date"))

    scope_ids = {r["scope_id"] for r in known.get(req["case_id"], []) if "scope_id" in r}
    cited = {r["source_id"] for r in cite}
    delivery_support = {r["delivery_id"] for ident in cited for r in known.get(ident, [])
                        if "delivery_date" in r and is_visible(r)}
    eligible_references = set(re.findall(r"\bdelivery_\d+\b", req["question"]))

    def allowed_did(did):
        for d in known.get(did, []):
            if "delivery_date" in d and is_visible(d):
                if d["scope_id"] in scope_ids or did in eligible_references:
                    return True
                if did not in delivery_support:
                    continue
                for a in known[d["ad_id"]]:
                    if (a.get("ad_source") == "peer" and a.get("campaign_id") == req["campaign_id"]
                            and rx(r"(?<!\w)" + re.escape(a["brand"]) + r"(?!\w)", req["question"])):
                        return True
        return False

    for rec in row["creative_recommendations_json"]:
        if rec.get("source_id") and rec["source_id"] not in cited:
            failures.append((rec["source_id"], "Recommendation source is absent from evidence_refs_json"))
    for comp in row["comparisons_json"]:
        source = comp.get("quote_source_id")
        if source and source not in cited:
            failures.append((source, "Test quote is not bound to a cited source"))
    for note in cite:
        key, detail = note["source_id"], note["detail"]
        raw = known.get(key, [])
        if key == req["case_id"]:
            m = rx(r"Case budget \$([\d.]+); evidence cutoff (\d{4}-\d\d-\d\d)", detail)
            if not m or number(m[1]) != number(req["budget_usd"]) or m[2] != year:
                failures.append((key, "Request budget or cutoff citation is incorrect"))
            verified += 1
            continue
        if key == req["campaign_id"]:
            bool_brief = bool(raw)
            if not bool_brief:
                failures.append((key, "Campaign brief does not exist"))
            else:
                verified += 1
            continue
        if not raw:
            failures.append((key, "Source ID does not exist"))
            continue
        eligible = [r for r in raw if is_visible(r)]
        if not eligible:
            failures.append((key, "Only post-cutoff records exist"))
            continue
        tests = []
        if any("delivery_id" in x for x in eligible):
            tests.append(any(allowed_did(x.get("delivery_id")) for x in eligible if x.get("delivery_id")))
        elif any("limit_id" in x or "case_id" in x for x in eligible):
            tests.append(any(x.get("scope_id") in scope_ids for x in eligible))
        elif any("ad_source" in x for x in eligible):
            matching = [x for x in eligible if x.get("campaign_id") == req["campaign_id"]]
            tests.append(bool(matching and (
                any(known[did][0].get("ad_id") == key for did in delivery_support)
                or any(rx(r"(?<!\w)" + re.escape(x["brand"]) + r"(?!\w)", req["question"])
                       for x in matching if x["ad_source"] == "peer"))))
        if m := rx(r"(ad_\d+) spent \$([\d.,]+); delivery dated (\d{4}-\d\d-\d\d)", detail):
            tests.append(any((r.get("ad_id"), str(r.get("delivery_date"))) == (m[1], m[3]) and
                             number(m[2]) == Decimal(str(r["spend_usd"])) for r in eligible))
        if m := rx(r"Qualifying outcomes: (\d+|None); reported (\d{4}-\d\d-\d\d)", detail):
            tests.append(any(str(r.get("count")) == m[1] and r.get("reported_on") == m[2] for r in eligible))
        if m := rx(r"Secondary review: (\d+|None)/(\d+|None); [^;]+; reported (\d{4}-\d\d-\d\d)", detail):
            tests.append(any((str(r.get("numerator")), str(r.get("denominator")), r.get("reported_on")) ==
                             (m[1], m[2], m[3]) for r in eligible))
        if m := rx(r"Exact caption proof for the placement rule: “(.+?)”", detail):
            tests.append(any(m[1] in (r.get("ad_copy") or "") for r in eligible))
        if m := rx(r"Catalog copy line: (.+?); exact CTA label: (.+?)\.(?:\s|$)", detail):
            try:
                copy, button = (ast.literal_eval(m[i]) for i in (1, 2))
                tests.append(any((copy is None or copy in (r.get("ad_copy") or "").splitlines())
                                 and button == r.get("cta") for r in eligible))
            except (SyntaxError, ValueError):
                tests.append(False)
        if m := rx(r"Current ad cap \$([\d.]+|None); capacity=(\d+|None)", detail):
            tests.append(any(str(r.get("max_spend_usd")) == m[1] and str(r.get("remaining_capacity")) == m[2] for r in eligible))
        if m := rx(r"Upstream (.+?): (\d+), reported (\d{4}-\d\d-\d\d)", detail):
            tests.append(any(r.get("event") == m[1].replace(" ", "_") and r.get("count") == int(m[2])
                             and r.get("reported_on") == m[3] and r.get("stage") == "funnel" for r in eligible))
        if m := rx(r"(\d+)/(\d+) CTA clicks per playback", detail):
            tests.append(any(r.get("cta_clicks") == int(m[1]) and r.get("playbacks_at_start") == int(m[2])
                             for r in eligible))
        if m := rx(r"Grounded creative clearance check: (.+)", detail):
            # File provenance can be verified separately; this expression is a
            # semantic assertion rather than an inference from a row number.
            unresolved += 1
        if tests and not all(tests):
            failures.append((key, "Structured detail differs from raw source"))
        if tests:
            verified += 1
        else:
            unresolved += 1
    return failures, verified, unresolved


def rationale_numbers(req, row, known):
    """Check each numeric narrative template against the row and fall back to raw event receipts."""
    s = row["rationale"]
    metrics = row["decision_metrics_json"]
    alloc = row["allocations_json"]
    actual = {(x["ad_variant_id"], x["scope"]["scope_id"]): Decimal(str(x["allocation_usd"])) for x in alloc}
    by_pair = defaultdict(list)
    for x in metrics:
        by_pair[x["ad_variant_id"], x["scope"]["scope_id"]].append(x)
    dec = lambda v: Decimal(str(v))
    issues, seen = [], 0

    def check(ok, claim):
        nonlocal seen
        seen += 1
        if not ok:
            issues.append(claim)

    splits = re.findall(r"Book \$([\d.]+): .*? (ad_\d+):", s)
    for a, ad in splits:
        check(any(k[0] == ad and price == dec(a) for k, price in actual.items()), f"booked amount {ad} ${a}")
    for m in re.finditer(r"(ad_\d+): (\d+|pending|unavailable) qualifying outcomes on \$([\d.]+)"
                         r"(?: \(\$(-?[\d.]+) (?:per outcome|historical net contribution)\))?; "
                         r"[^;.]+?(?:(\d+)/(\d+) \(([\d.]+)%\)|(\d+) observed among (\d+) adjudicated; "
                         r"best/worst fixed-cohort bounds ([\d.]+)%–([\d.]+)%|\b(?:pending|unavailable)\b)", s):
        ad, qty, past, primary, a, b, pct, known_n, reviewed, lo, hi = m.groups()
        check(any(
            x["ad_variant_id"] == ad and dec(x["spend_usd"]) == dec(past) and (
                x["qualifying_outcomes"] == int(qty) if qty.isdecimal() else x["qualifying_outcomes"] is None)
            and (primary is None or x["primary"]["value"] is not None and dec(x["primary"]["value"]) == dec(primary))
            and (a is None or (x["secondary"].get("numerator"), x["secondary"].get("denominator"))
                 == (int(a), int(b)) and dec(x["secondary"]["value"]) == dec(pct))
            and (known_n is None or (x["secondary"].get("numerator"), x["secondary"].get("denominator"))
                 == (int(known_n), int(reviewed)) and dec(x["secondary"]["best_case_rate_pct"]) == dec(lo)
                 and dec(x["secondary"]["worst_case_rate_pct"]) == dec(hi)) for x in metrics), m[0])
    for m in re.finditer(r"(ad_\d+)/(scope_\d+) at \$([\d.]+): (\d+|unknown) whole (?:qualifying )?outcomes"
                         r"(?:, \$(-?[\d.]+) net)?", s):
        ad, sid, price, outcomes, gain = m.groups()
        check(any(f and dec(f["quoted_cost_usd"]) == dec(price) and
                  f["qualifying_outcomes"] == (int(outcomes) if outcomes.isdecimal() else None) and
                  (gain is None or dec(f["net_value_usd"]) == dec(gain))
                  for x in by_pair[ad, sid] for f in [x.get("forecast")]), m[0])
    for m in re.finditer(r"(ad_\d+) can tolerate at most (\d+) additional misroutes", s):
        check(any(x["ad_variant_id"] == m[1] and x["secondary"].get("max_additional_misroutes") == int(m[2])
                  for x in metrics), m[0])
    for m in re.finditer(r"Book the signed \$([\d.]+) .*? (ad_\d+) leg: (\d+) projected qualifying outcomes, "
                         r"(\d+)/(\d+) projected uninstalls", s):
        check(any(ad == m[2] and value == dec(m[1]) and any(
            f.get("qualifying_outcomes") == int(m[3]) and f.get("secondary_numerator") == int(m[4])
            and f.get("secondary_denominator") == int(m[5]) for f in
            (x.get("forecast", {}) for x in by_pair[ad, sid]))
                  for (ad, sid), value in actual.items()), m[0])
    for m in re.finditer(r"The fixed block projects (\d+) whole qualifying outcomes\.", s):
        check(any(f.get("qualifying_outcomes") == int(m[1]) for k in actual for f in
                  (x.get("forecast", {}) for x in by_pair[k])), m[0])
    for m in re.finditer(r"Projected net contribution is \$(-?[\d.]+)\.", s):
        check(any(f.get("net_value_usd") is not None and dec(f["net_value_usd"]) == dec(m[1]) for k in actual for f in
                  (x.get("forecast", {}) for x in by_pair[k])), m[0])
    for m in re.finditer(r"separate live-mode check (\d+|None)/(\d+|None)", s):
        check(any((str(c["numerator"]), str(c["denominator"])) == (m[1], m[2])
                  for x in metrics for c in x.get("extra_secondary_checks", [])), m[0])
    for m in re.finditer(r"(?:has a settled zero|has no verified settled zero) \(([^)]+)\)", s):
        for piece in m[1].split(", "):
            if part := rx(r"(scope_\d+): (\d+|pending until \d{4}-\d\d-\d\d|unavailable)$", piece):
                obs = part[2]
                cited = {v["source_id"] for v in row["evidence_refs_json"] if "Settled-zero gate:" in v["detail"]}
                if obs.isdecimal():
                    check(any(x["scope"]["scope_id"] == part[1] and x["qualifying_outcomes"] == int(obs)
                              for x in metrics) and any(r.get("count") == int(obs) for id in cited for r in known[id]),
                          part[0])
                elif obs.startswith("pending"):
                    check(any(r.get("settles_on") == obs[-10:] and r.get("count") is None for id in cited for r in known[id]),
                          part[0])
    for m in re.finditer(r"pending until (\d{4}-\d\d-\d\d)", s):
        check(any(r.get("settles_on") == m[1] and r.get("reported_on", "") <= req["as_of"]
                  for e in row["evidence_refs_json"] for r in known[e["source_id"]]), m[0])
    for m in re.finditer(r"(ad_\d+) in (scope_\d+) recorded (\d+) (.+?) but (\d+) qualifying outcomes", s):
        check(any(x.get("qualifying_outcomes") == int(m[5]) and any(
            r.get("delivery_id") == x["delivery_id"] and r.get("event") == m[4].replace(" ", "_")
            and r.get("count") == int(m[3]) for ref in row["evidence_refs_json"] for r in known.get(ref["source_id"], []))
                  for x in by_pair[m[1], m[2]]), m[0])
    for m in re.finditer(r"Combined projected uninstall rate: (\d+)/(\d+) \(([\d.]+)%\)", s):
        fs = [x["forecast"] for x in metrics if x.get("forecast") and "secondary_numerator" in x["forecast"]]
        num, den = [sum(f[k] for f in fs) for k in ("secondary_numerator", "secondary_denominator")]
        rounded = (dec(100 * num) / den).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN) if den else None
        check((int(m[1]), int(m[2]), dec(m[3])) == (num, den, rounded), m[0])
    if m := re.search(r"\$([\d.]+) unallocated after rollout\.$", s):
        check(dec(m[1]) == dec(row["unallocated_budget_usd"]) == dec(req["budget_usd"]) - sum(actual.values()), m[0])
    else:
        check(False, "Unallocated balance not stated")
    return issues, seen


def audit(root, target, output):
    scored, plans = load(root / "marketing_requests.csv"), load(target)
    if set(scored) != set(plans):
        raise ValueError("Incomplete case coverage")
    known = defaultdict(list)
    for table, key in TABLE_IDS.items():
        for row in rows(root, table):
            known[row[key]].append(row)
            if table == "case_scopes":
                known[row["case_id"]].append(row)
    for f in root.glob("campaign_briefs/*.md"):
        s = f.read_text(encoding="utf-8")
        m = rx(r"\*\*Campaign ID\*\*\s+`([^`]+)`", s)
        if m:
            known[m[1]].append({"text": s})
    caps = defaultdict(list)
    scope_index = {s["scope_id"]: s["case_id"] for s in rows(root, "case_scopes")}
    for row in rows(root, "ad_limits"):
        caps[scope_index[row["scope_id"]]].append(row)
    content, bad_refs, bad_nums, v, u, n = {}, [], [], 0, 0, 0
    for cid, req in scored.items():
        row = {k: json.loads(x) if k.endswith("_json") else x for k, x in plans[cid].items()}
        proposed = [x for x in row["comparisons_json"] if x["status"] == "proposed"]
        analyzed = [x for x in row["comparisons_json"] if x["status"] == "analyzed"]
        content[cid] = requests_checks(req["question"], [x["reason"] for x in caps[cid] if
              max(x["effective_on"], x["reported_on"]) <= req["as_of"]], analyzed, proposed, row["creative_recommendations_json"], row)
        bad, checked, unknown = citation_review(req, row, known)
        v += checked
        u += unknown
        bad_refs.extend([(cid, k, s) for k, s in bad])
        mismatches, counts = rationale_numbers(req, row, known)
        bad_nums.extend((cid, value) for value in mismatches)
        n += counts
    fail = defaultdict(list)
    totals = Counter()
    for cid, tags in content.items():
        totals.update(tags.keys())
        for tag, passed in tags.items():
            if not passed:
                fail[tag].append(cid)
    output.mkdir(parents=True, exist_ok=True)
    (output / "request-matrix.json").write_text(json.dumps({
        "cases": {cid: {"request": scored[cid]["question"], "checks": tests} for cid, tests in content.items()},
        "missing": fail, "citation_errors": bad_refs, "rationale_errors": bad_nums}, ensure_ascii=False, indent=2)
        + "\n", encoding="utf-8")
    lines = ["# Request and citation audit (500 cases)", "",
             "All rows were scanned against request clauses. These are minimum content checks, not proof of every semantic claim. "
             "No allocation is inferred from a missing optional answer. Overlapping asks are counted separately.", "",
             "| Request element | Required | Missing |", "|---|---:|---:|"]
    lines.extend(f"| {k} | {v2} | {len(fail[k])} |" for k, v2 in sorted(totals.items()))
    for k, ids in sorted(fail.items()):
        if ids:
            lines.extend(["", f"## Missing {k}", "", ", ".join(ids)])
    lines += ["", f"Citation checks: {len(bad_refs)} missing, future, or numerically contradicted source references; "
              f"{v} directly tested source bindings and {u} freeform/source-presence-only checks (some are also numerically checked).",
              "Undated brief/catalog/scope records have no fabricated publication date. Human or semantic evidence remains unverified where not parsed."]
    lines.extend(f"- {cid} / {key}: {s}" for cid, key, s in bad_refs)
    lines += ["", f"Rationale numeric matches in recognized templates: {n - len(bad_nums)}/{n}."]
    lines.extend(f"- {cid}: {claim}" for cid, claim in bad_nums)
    (output / "request-and-citations.md").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    print("\n".join(lines[:7 + len(totals)] + lines[7 + len(totals):][-min(18, 3 + len(bad_refs) + len(bad_nums)):]))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--dataset", type=Path, default=Path("dataset"))
    p.add_argument("--csv", type=Path, required=True)
    p.add_argument("--stage", type=Path, required=True)
    a = p.parse_args()
    audit(a.dataset, a.csv, a.stage)
