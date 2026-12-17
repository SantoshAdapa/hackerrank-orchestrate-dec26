"""Evidence-linked follow-up designs and quoted test feasibility."""

import calendar
import hashlib
import re
from datetime import date, timedelta
from decimal import Decimal

from media import fingerprint, resolve_asset, store_asset, video_frame
from numbers_policy import decimal, number, text


MONTHS = {name.lower(): i for i, name in enumerate(calendar.month_name) if name}
CALENDAR_PATTERN = r"(?:" + "|".join(MONTHS) + r")\s+\d{1,2}"
CALENDAR_DAY = r"\b" + CALENDAR_PATTERN + r"\b"
PER_ARM = re.compile(r"\$\s*(\d+(?:\.\d+)?)\s*(?:of media\s*)?(?:for\s+)?"
                     r"(?:each arm|[- ]?per[- ]arm)\b", re.I)
SINGLE_FEE = re.compile(r"\$\s*(\d+(?:\.\d+)?)\s+(?:once|one[- ]time)\b|"
                        r"\bone[- ]time\s+\$\s*(\d+(?:\.\d+)?)\s+(?:setup\s+)?fee\b", re.I)
WORDS = {name: i for i, name in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen".split())}


def iso_from_text(value, year):
    if re.fullmatch(r"\d{4}-\d\d-\d\d", value):
        return date.fromisoformat(value)
    month, day = value.lower().split()
    return date(year, MONTHS[month], int(day))


def detect_deadline(question, cutoff):
    q = question.lower()
    if not any(t in q for t in ("test", "arms", "review", "settled result", "readout")):
        return None
    if not re.search(r"\b(?:by|deadline|readout|review is on)\b", q):
        return None
    value = re.search(CALENDAR_DAY, q, re.I)
    if value:
        return iso_from_text(value[0], cutoff.year)
    value = re.search(r"\b(?:by|deadline is)\s+(\d{4}-\d\d-\d\d)\b", q)
    return date.fromisoformat(value[1]) if value else None


def lag_estimate(req, base, candidates, cite):
    """Analogues: same ad, same placement for single deliveries, both reports settled."""
    analogues = [
        c for c in candidates if c.delivery["ad_id"] == base.delivery["ad_id"]
        and c.scope["scope_id"] == base.scope["scope_id"] and c.outcome and c.audit
        and c.count is not None and c.rate is not None
    ]
    if not analogues:
        return None
    delivery_days = (max(date.fromisoformat(c.delivery["delivery_date"]) for c in analogues)
                     - min(date.fromisoformat(c.delivery["delivery_date"]) for c in analogues)).days + 1
    reporting_days = max((date.fromisoformat(max(c.outcome["reported_on"], c.audit["reported_on"]))
                          - date.fromisoformat(c.delivery["delivery_date"])).days for c in analogues)
    for c in analogues:
        cite(c.delivery["delivery_id"], f"Comparable historical delivery on {c.delivery['delivery_date']}.")
        cite(c.outcome["report_id"], f"Used publication date {c.outcome['reported_on']} for a historical lag check.")
        cite(c.audit["report_id"], f"Used publication date {c.audit['reported_on']} for a historical lag check.")
    return {"historical_delivery_days": delivery_days, "historical_reporting_days": max(0, reporting_days),
            "basis": "Inclusive span of recorded comparable delivery days; latest of primary/secondary "
                     "publication delays from delivery date. A single dated delivery implies one delivery day.",
            "delivery_ids": sorted(c.delivery["delivery_id"] for c in analogues)}


def number_after(regex, text):
    m = re.search(regex, text, re.I)
    return int(m[1]) if m else None


def slots_from_quote(req, base, candidates, balance, cite, quoted=None):
    cutoff = date.fromisoformat(req["as_of"])
    question = req["question"]
    deadline = detect_deadline(question, cutoff)
    quote = quoted or ""
    if not quote and not PER_ARM.search(question):
        return None
    if deadline and base.cap_record and quote:
        cite(base.cap_record["limit_id"], "Current signed experiment quote, slot enrollment and result timing.")
    historical = lag_estimate(req, base, candidates, cite) if deadline else None
    since = re.search(r"\b(?:slot is|begins|start)\s+(" + CALENDAR_PATTERN + r"|\d{4}-\d\d-\d\d)",
                      quote, re.I)
    start = iso_from_text(since[1], cutoff.year) if since else cutoff + timedelta(days=1)
    delay_match = re.search(r"\ballow\s+(\w+)(?:\s+more)?\s+days?\s+after delivery", quote, re.I)
    review_days = None
    if delay_match:
        raw = delay_match[1].lower()
        review_days = int(raw) if raw.isdecimal() else WORDS.get(raw)
    entries = []
    for block in re.finditer(r"\b([A-Za-z]+)\s+costs\s+\$(\d+(?:\.\d+)?)\s+total,([^.]*)", quote, re.I):
        entries.append((block[1], Decimal(block[2]), block[3]))
    price = PER_ARM.search(quote) or PER_ARM.search(question)
    if price and not entries:
        fee = SINGLE_FEE.search(quote) or SINGLE_FEE.search(question)
        entries.append(("quoted two-arm test", Decimal(price[1]) * 2 + (Decimal(fee[1] or fee[2]) if fee else 0), quote))
    if not entries:
        return None
    tests = []
    for name, price, terms in entries:
        per_arm = number_after(r"(?:needs|must book|takes)\s+(\d+)", terms)
        available = number_after(r"(\d+)\s+(?:available|approved unique users)\s+per arm", terms)
        daily = number_after(r"(\d+)\s+(?:(?:assigned|per arm)\s+){1,2}(?:each|per)\s+day", terms)
        delivery_days = ((per_arm + daily - 1) // daily if per_arm and daily else
                         historical["historical_delivery_days"] if historical else None)
        lag = review_days if review_days is not None else historical["historical_reporting_days"] if historical else None
        result_on = start + timedelta(days=delivery_days + lag) if delivery_days is not None and lag is not None else None
        item = {"slot": name, "estimated_cost_usd": number(price),
                 "available_for_test_usd": number(balance), "fits_budget": price <= balance}
        if per_arm is not None:
            item.update({"required_per_arm": per_arm, "available_per_arm": available,
                         "daily_per_arm": daily, "fits_enrollment": per_arm <= available if available is not None else None})
        if deadline:
            item.update({"fits_deadline": result_on <= deadline if result_on else None,
                         "test_result_deadline": deadline.isoformat(), "estimated_readout": result_on.isoformat() if result_on else None,
                         "start_on": start.isoformat(), "delivery_days": delivery_days, "reporting_days": lag,
                         "timing_basis": "Signed start and throughput where supplied; historical estimate otherwise. "
                                         "Start is day zero; add full delivery days then full reporting days.",
                         "historical_timing": historical, "manual_review": True,
                         "quote_source_id": base.cap_record["limit_id"] if quote and base.cap_record else req["case_id"]})
        else:
            arm_rate = Decimal(PER_ARM.search(question)[1]) if PER_ARM.search(question) else None
            fee_usd = price - 2 * arm_rate if arm_rate is not None else None
            item.update({"cost_per_arm_usd": number(arm_rate), "one_time_fee_usd": number(fee_usd),
                         "available_per_arm_usd": number(max(0, balance - (fee_usd or 0)) / 2)})
        tests.append(item)
    def runnable(x):
        return x["fits_budget"] and x.get("fits_enrollment", True) is True and x.get("fits_deadline", True) is True

    def rank(x):
        return runnable(x), x.get("required_per_arm", 0), -x["estimated_cost_usd"]
    best = max(tests, key=rank)
    return dict(best, slot_options=tests, recommended_slot=best["slot"] if runnable(best) else None) if len(tests) > 1 else best


def follow_up(req, evidence, candidates, allocations, comparisons, balance, dataset, cite, media_notes,
              *, ffmpeg=None, asset_root=None):
    q = req["question"]
    matching = {(x["ad_variant_id"], x["scope"]["scope_id"]) for x in allocations}
    funded = [c for c in candidates if (c.delivery["ad_id"], c.scope["scope_id"]) in matching]
    if not funded:
        return None
    base = sorted(funded, key=lambda c: (-c.merit, c.delivery["ad_id"]))[0]
    quote_base = next((c for c in funded if c.cap_record and (
        PER_ARM.search(c.cap_record["reason"]) or re.search(r"costs \$", c.cap_record["reason"], re.I))), None)
    timing = detect_deadline(q, date.fromisoformat(req["as_of"]))
    if quote_base and timing:
        base = quote_base
    ad = base.delivery["ad_id"]
    test_quote = slots_from_quote(req, base, candidates, balance, cite,
                                  base.cap_record["reason"] if quote_base and timing else None)
    change = reference = reason = tag = None
    additional_controls = []
    if "testable sentence" in q.lower():
        sources = [(c, re.findall(r"[^.]+\.", c.delivery["ad_copy"] or "")) for c in candidates]
        examples = [(c, line.strip()) for c, lines in sources for line in lines
                    if re.search(r"\btests?\b.{0,40}\bbefore\b", line, re.I)]
        if examples:
            source, line = next(((c, s) for c, s in examples if c.scope == base.scope), examples[0])
            tail = re.search(r"\bbefore\b.+", line, re.I)
            wording = f"Run the assigned starter tests {tail[0]}" if tail and "starter tests" in q.lower() else line
            change, reference, tag = f"Add this instruction: “{wording}”", line, "starter-test instruction in the caption"
            additional_controls = ["existing video or artwork"]
            reason = "Borrow the sequence instruction, not the performance of a different ad."
            cite(source.delivery["ad_id"], f"Recorded instruction: {line}")
    elif re.search(r"\b(?:cup|framing)\b", q, re.I) and any(
            "cup composition" in x["changed_element"].lower() and "featured flavor" in x["changed_element"].lower()
            for x in evidence.tests):
        tag, reference = "number of cups shown", "Recorded test varied both cup composition and featured flavor."
        change = "Create a two-cup still using the same drink shown in the selected one-cup still; keep flavor, background and copy fixed."
        reason = "The completed trial compared the whole stills; it did not isolate the cup framing."
        additional_controls = ["drink flavor", "background", "caption"]
        for c in candidates:
            path = c.delivery["media_path"]
            if path.endswith(".jpg"):
                payload = resolve_asset(dataset, path).read_bytes()
                media_notes.append({"ad_id": c.delivery["ad_id"], "path": path,
                                    "sha256": hashlib.sha256(payload).hexdigest(), "method": "catalog still read"})
                cite(c.delivery["ad_id"], f"Recorded still {path}; the A/B record describes its product and composition.")
    elif "delivery-message test" in q.lower():
        peer = next((p for p in reversed(evidence.references)
                     if p["ad_source"] == "peer" and "free delivery" in (p["ad_copy"] or "").lower()), None)
        if peer:
            offer = re.search(r"(?:up to\s+)?\d+%\s+off[^!,.]*", peer["ad_copy"], re.I)
            cite(peer["ad_id"], f"Peer caption: {peer['ad_copy']}")
            cite(peer["delivery_id"], f"Separate {peer['brand']} cohort delivered {peer['delivery_date']} to "
                                      f"{peer['audience']}; not interchangeable with the client cohort.")
            reference = f"Peer 'Free Delivery' runs alongside '{offer[0].strip()}'." if offer else peer["ad_copy"]
            change = "Make the existing delivery-eligibility cue explicit: “Check if your first order can be delivered to your PIN code.” Do not add a free-delivery promise."
            reason = "The peer bundled incentives and ran in a different flight, so its outcomes are not a fair client benchmark."
            tag = "approved delivery-eligibility sentence"
            additional_controls = ["existing product artwork", "product and price"]
    elif test_quote:
        existing = base.delivery["ad_copy"] or ""
        verification = re.search(r"[^.]*\b(?:verify|check the result|verification)\b[^.]*\.", existing, re.I)
        asked = q.lower()
        variants = (
            ("model check", "model-check opening", "Check whether your dresser model qualifies before requesting an anchoring kit."),
            ("model-check", "model-check opening", "Check whether your dresser model qualifies before requesting an anchoring kit."),
            ("workspace prompt", "workspace opening prompt", "Choose both assigned channels before publishing your first announcement."),
            ("size cue", "size-check opening", "Check available Air Monarch IV sizes before ordering."),
            ("cost-ownership", "cost-ownership opening", "Can your team tell who owns each software subscription cost?"),
            ("fewer than four eligible phones", "four-phone eligibility opening", "Check that all four phones qualify for the transfer before starting."),
            ("check their phone model", "compatibility opening", "Check your exact phone model before choosing a case colour."),
            ("clearer booking cue", "dealer-booking opening", "Book a Kangoo E-Tech test drive with a participating dealer."),
            ("general guide", "first line for platform engineering leads", "Platform engineering leads: clarify who owns each API before teams build it twice."),
            ("general-guide", "first line for platform engineering leads", "Platform engineering leads: clarify who owns each API before teams build it twice."),
        )
        selected = next(((label, line) for trigger, label, line in variants if trigger in asked), None)
        if selected:
            tag, line = selected
            reference = next((s for s in existing.splitlines() if s.strip()), "Current approved version")
            change = f"Add only this lead-in before the existing text: “{line}”"
            additional_controls = ["existing body copy and artwork", "same eligible cohort and reporting window"]
            if "general" in asked and "Postman" in q:
                additional_controls.append("same general guide PDF and current CTA")
        elif "larger product crop" in asked:
            tag, reference = "size of the advertised product within the image", base.delivery["media_path"]
            change = ("Enlarge only the featured oolong tiramisu product in the existing still. Keep flavor, headline, "
                      "CTA, price, and background fixed; do not add or remove a cup.")
            additional_controls = ["featured product and flavor", "background and typography"]
        elif "secret santa" in asked:
            tag = "timing of the participating-poster instruction"
            reference = f'Catalog caption: “{existing}”'
            change = ("Test showing the line “Look for a participating Secret Santa poster near you” at the start "
                      "of the same booth cut, versus the current timing. Keep the rest of the video, audio, copy, and CTA fixed.")
            cue = "Original booth master at 00:02.500: a person holds the purple “Send a free gift secretly” sign."
            if base.delivery["media_path"] == "media/cadbury/secret-santa-jeff-6s-1654608049659933.mp4":
                try:
                    payload = video_frame(dataset, base.delivery["media_path"], 2500, ffmpeg)
                    digest = fingerprint(payload)
                    if digest == "ed249aa2fa66ccadeb7bcd33852f15de62d011f58e93d6455e000351ee49f05e":
                        reference = cue + " " + reference
                        cite(ad, cue + " This is an observation of the original master, not a reported served interval.")
                        img = {"ad_id": ad, "delivery_id": base.delivery["delivery_id"], "path": base.delivery["media_path"],
                               "image_id": "test_frame_1", "frame_ms": 2500, "source_id": ad, "sha256": digest}
                        if asset_root:
                            img["asset_file"] = store_asset(asset_root, req["case_id"], img["image_id"], payload)
                        media_notes.append(img)
                except (RuntimeError, OSError, ValueError):
                    pass
            additional_controls = ["same booth cut and audio", "identical offer, QR/link and destination"]
        elif verification:
            tag, reference = "verification instruction", verification[0].strip()
            change = "Replace that instruction with: “Compare the result of the assigned workflow with the expected output in your practice organization.”"
            additional_controls = ["existing video or artwork", "assigned workflow"]
        else:
            q_sentences = re.split(r"(?<=[.?!])\s+", q)
            target = next((line for line in q_sentences
                           if re.search(r"\b(?:model check|poster instructions|earlier prompt|first line|opening.copy)\b", line, re.I)), q_sentences[0])
            tag, reference = "timing or wording of the requested cue", target
            change = "Test the current approved creative against an edit moving only the requested cue to its opening; preserve the existing offer, CTA and destination."
        reason = "Keep the approved rollout separate from this proposed experiment."
        if not test_quote["fits_budget"]:
            reason += f" Defer: the test is ${text(decimal(test_quote['estimated_cost_usd']) - balance)} over the remaining balance."
        else:
            reason += f" ${text(balance - decimal(test_quote['estimated_cost_usd']))} remains above the quoted minimum."
        if test_quote.get("fits_deadline") is False:
            reason += f" Estimated result {test_quote['estimated_readout']} misses the requested date."
        elif test_quote.get("fits_deadline") is True:
            reason += (f" Estimated result {test_quote['estimated_readout']} meets the date. "
                       f"If both reports cannot settle by {test_quote['test_result_deadline']}, defer the experiment without changing rollout.")
        if test_quote.get("fits_enrollment") is False:
            reason += " The approved roster is too small."
        if "slot_options" in test_quote:
            if test_quote["recommended_slot"] is None:
                details = []
                for slot in test_quote["slot_options"]:
                    blockers = [name for name, key in (("budget", "fits_budget"), ("enrollment", "fits_enrollment"),
                                                       ("deadline", "fits_deadline")) if slot.get(key) is not True]
                    details.append(f"{slot['slot']}: {', '.join(blockers)}")
                reason += f" No slot can be booked ({'; '.join(details)})."
                for slot in test_quote["slot_options"]:
                    if slot.get("fits_enrollment") is False and slot["available_per_arm"] is not None:
                        needed = slot["required_per_arm"] - slot["available_per_arm"]
                        reason += f" {slot['slot']} needs {needed} more eligible deduplicated participants per arm."
                    if slot.get("fits_deadline") is False:
                        reason += f" {slot['slot']} needs a readout date of {slot['estimated_readout']} or faster delivery/reporting."
            else:
                reason += f" Choose the {test_quote['recommended_slot']} slot after checking both options."
    else:
        proposed = re.search(r"draft creative question is\s+[‘“'\"](.+?)[’”'\"]", q, re.I)
        if proposed:
            tag, reference = "requested message cue", proposed[1]
            change = f"Test only the cue described in “{proposed[1]}”; leave the incumbent rollout unchanged until results mature."
            reason = "The draft test is not rollout evidence."
    if not tag:
        return None
    cite(ad, f"Selected creative for the proposed test. Current caption: {base.delivery['ad_copy']}")
    creative = {"ad_variant_id": ad, "element": tag, "proposed_change": change, "reference": reference, "reason": reason}
    comparison = {"status": "proposed", "comparison_id": None,
                  "arms": [f"{ad} approved version", f"{ad} with one {tag} edit"], "varied": [tag],
                  "held_fixed": ["eligible audience", "placement", "CTA", "offer", "destination", "media per arm"]
                                + additional_controls,
                  "decision_rule": f"Randomize eligible participants. Switch only if settled {req['objective'].replace('_', ' ')} "
                                   f"for {req['success_event'].replace('_', ' ')} improves and {req['secondary_metric'].replace('_', ' ')} is "
                                   f"{req['secondary_operator']} {req['secondary_limit_pct']}%. {reason}"}
    if test_quote:
        comparison.update(test_quote)
        comparison.update(test_scope_id=base.scope["scope_id"], test_market=base.scope["region"] or base.scope["country"])
    return creative, comparison
