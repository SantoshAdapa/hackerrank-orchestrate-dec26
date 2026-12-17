"""Independent certificate for fully specified, signed timing and price terms."""

import re
from datetime import date, datetime, timedelta
from fractions import Fraction


MONTH_DATE = r"\b(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2}\b"
NUMBER = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7}


def find_num(pattern, s):
    m = re.search(pattern, s, re.I)
    return int(m[1]) if m else None


def parse_day(s, year):
    return date.fromisoformat(s) if s[:1].isdigit() else datetime.strptime(f"{s.title()} {year}", "%B %d %Y").date()


def verify_signed_timing(req, plan, actual, candidates):
    """Return (is fully checkable, evidence disagreements)."""
    current = {c["cap_row"]["limit_id"]: c["cap_row"] for c in candidates.values() if c["cap_row"]}
    approval = current.get(actual.get("quote_source_id"))
    if approval is None:
        return False, []
    terms = approval["reason"]
    year = int(req["as_of"][:4])
    calendar_due = re.search(MONTH_DATE, req["question"], re.I)
    start = re.search(MONTH_DATE + r"|\b20\d\d-\d\d-\d\d\b", terms, re.I)
    delay_word = re.search(r"\ballow ([a-z]+|\d+) (?:more )?days? after delivery", terms, re.I)
    if not all((calendar_due, start, delay_word)) or "day zero" not in terms.lower():
        return False, []
    delay = int(delay_word[1]) if delay_word[1].isdigit() else NUMBER.get(delay_word[1].lower())
    if delay is None:
        return False, []
    start_date = parse_day(start[0], year)
    due = parse_day(calendar_due[0], year)
    proposed = re.findall(r"(\w+) costs \$([0-9]+(?:\.[0-9]+)?) total,\s*([^.]*)", terms, re.I)
    if proposed:
        details = [(title, Fraction(price), block) for title, price, block in proposed]
    else:
        prices = re.findall(r"\$([0-9]+(?:\.[0-9]+)?)\s+([^.$]+)", terms)
        per_arm = next((Fraction(x) for x, rest in prices if re.search(r"^(?:for each|per) arm\b", rest, re.I)), None)
        if per_arm is None:
            return False, []
        fee = sum((Fraction(x) for x, rest in prices if rest.strip().lower().startswith("once")), Fraction())
        details = [("quoted two-arm test", 2 * per_arm + fee, terms)]
    remaining = Fraction(str(plan["unallocated_budget_usd"]))
    expected = {}
    for label, usd, details_blob in details:
        needed = find_num(r"(?:takes|needs|must book)\s+(\d+)\b", details_blob)
        room = find_num(r"(\d+)\s+(?:available|approved unique users) per arm", details_blob)
        slots = find_num(r"(\d+) (?:assigned )?per arm (?:each|per) day", details_blob)
        if not needed or room is None or not slots:
            return False, []
        days = -(-needed // slots)
        readout = start_date + timedelta(days=days + delay)
        expected[label] = {
            "estimated_cost_usd": usd, "fits_budget": usd <= remaining,
            "required_per_arm": needed, "available_per_arm": room, "daily_per_arm": slots,
            "fits_enrollment": room >= needed, "start_on": start_date.isoformat(),
            "delivery_days": days, "reporting_days": delay,
            "test_result_deadline": due.isoformat(), "estimated_readout": readout.isoformat(),
            "fits_deadline": readout <= due,
        }
    issues = []
    items = actual.get("slot_options", [actual])
    if set(x.get("slot") for x in items) != set(expected):
        issues.append("Test alternatives do not match the active signed quote.")
    for item in items:
        for key, value in expected.get(item.get("slot"), {}).items():
            actual_value = item.get(key)
            if key == "estimated_cost_usd" and actual_value is not None:
                actual_value = Fraction(str(actual_value))
            if actual_value != value:
                issues.append(f"{item.get('slot')}: {key} disagrees with the active signed quote.")
    if len(expected) > 1:
        eligible = [s for s, v in expected.items() if v["fits_budget"] and v["fits_enrollment"] and v["fits_deadline"]]
        winner = max(eligible, key=lambda s: (expected[s]["required_per_arm"], -expected[s]["estimated_cost_usd"]),
                     default=None)
        if actual.get("recommended_slot") != winner:
            issues.append("Recommended test is not the largest independently feasible signed slot.")
    return True, issues
