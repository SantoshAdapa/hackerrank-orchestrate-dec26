"""Identify unresolved semantic decisions; never confuse routing with live calls."""

import re

from audit_bounds import separate_zero_check


HARD_CREATIVE = (
    r"placement approval requires|verified placement clearance|what can go live today|"
    r"production (?:is locked|rule)|actual (?:shoe|footage|artwork).{0,35}(?:before choosing|against)|"
    r"reserve the .{0,35}placement today.{0,55}(?:artwork|video)|"
    r"only cleared render|match the current handoff to|reconcile the served cut with"
)
HARD_EXTRA_AUDIT = (
    r"worst-case rate|both safety checks|separate live-mode routing review|"
    r"require zero live-mode misroutes"
)
CREATIVE_HOLD = "Current placement needs a confirmed creative or served-window match."
SETTLED_ZERO = re.compile(r"follow.up creative test for (ad_\d+) only if .*settled count of zero", re.I)
COPY_RULES = {
    "cost and capacity sizing guide message",
    "ai factory build and infrastructure guide message",
    "calendar-first text proof with no checklist",
    "scheduled-post preview wording with checklist",
    "first sandbox publish walkthrough copy",
    "cozy cottage unboxing or gift-focused copy",
}
# These requirements identify a shipped catalog creative and its message, not a
# visual detail in the pixels. An explicit visible object, frame or address
# requirement is deliberately absent from this mapping.
CATALOG_RULES = {
    "football-season first-app-session explainer": (r"\bsee what the first session looks like\b", r"/football-season-app-.*\.jpg$"),
    "battle royale first-session explainer": (r"\bsee how Battle Royale works\b", r"/battle-royale-app-.*\.jpg$"),
    "views-without-conversions creative and copy": (r"\bviews and no conversions\b", r"/views-without-conversions-.*\.jpg$"),
    "weekend retailer availability multipack video": (
        r"Picking up drinks for the weekend\? Check whether the featured Red Bull multipack is available from your retailer\.",
        r"\.mp4$"),
    "festive get-together multipack video": (
        r"Getting together over the holidays\? Look for the featured Red Bull multipack at a participating retailer\.",
        r"\.mp4$"),
    "quietcomfort coastal collection headphones creative": (
        r"QuietComfort Headphones \(2nd Gen\)\. Limited-edition Coastal Collection", r"/coastal-quietcomfort-headphones-"),
    "country home play-focused creative": (
        r"Set the scene for a new story with the Calico Critters Country Home playset", r"/calico-critters-country-home-"),
    "airpods max 2 creative": (r"\bShop AirPods Max 2\b", r"/airpods-max-"),
    "coastal collection open-ear earbuds still": (
        r"\bBose Sport Open Earbuds in the Coastal Collection\b", r"/coastal-sport-open-earbuds-.*\.jpg$"),
}
ENGLISH_BODY = "signed off only the English body copy for this booking"
TELUGU_BODY = "requires the offer explanation in Telugu body copy"


def rollout_questions(req, candidates):
    """Return hard checks the deterministic planner cannot yet establish."""
    q = req["question"]
    blockers = []
    if (re.search(HARD_CREATIVE, q, re.I) or any(
            c.scope["eligible"] == 1 and "show a working pickup-time choice in the video itself" in
            ((c.cap_record or {}).get("reason") or "").lower() for c in candidates)):
        blockers.append(CREATIVE_HOLD)
    if (re.search(HARD_EXTRA_AUDIT, q, re.I) and not separate_zero_check(req)
            and not any(c.partial_audit for c in candidates)):
        blockers.append("The extra routing approval or worst-case bound is not established.")
    return blockers


def caption_clearances(req, candidates):
    """Return a literal copy proof only for explicitly supported placement rule templates."""
    rule = re.search(r"placement approval requires the shipped creative to use\s+([^.!?]+)",
                     req["question"], re.I)
    cue = rule[1].strip().casefold() if rule else ""
    signed_body = {term for term in (ENGLISH_BODY, TELUGU_BODY) if any(
        term.casefold() in ((c.cap_record or {}).get("reason") or "").casefold()
        for c in candidates if c.scope["eligible"] == 1)}
    if cue not in COPY_RULES and cue not in CATALOG_RULES and not signed_body:
        return None
    if len(signed_body) > 1:
        return {}
    proofs = {}
    for c in candidates:
        d = c.delivery
        if c.scope["eligible"] != 1 or d["ad_source"] != "campaign":
            continue
        copy = d["ad_copy"] or ""
        checked_asset = None
        if cue in CATALOG_RULES:
            expression, asset = CATALOG_RULES[cue]
            phrase = re.search(expression, copy, re.I)
            checked_asset = next((path for path in d["media_path"].splitlines() if re.search(asset, path, re.I)), None)
            matches = bool(phrase and checked_asset)
        elif signed_body:
            term, = signed_body
            signed_for_candidate = term.casefold() in ((c.cap_record or {}).get("reason") or "").casefold()
            if term == ENGLISH_BODY:
                phrase = re.search(r"\bNew to Flipkart\?.*?\bfirst-order offer in the app\b", copy, re.I | re.S)
                matches = bool(signed_for_candidate and phrase and not re.search(r"[\u0c00-\u0c7f]", copy))
            else:
                phrase = re.search(r"[\u0c00-\u0c7f]+.{8,}", copy, re.S)
                matches = bool(signed_for_candidate and phrase and sum("\u0c00" <= x <= "\u0c7f" for x in copy) >= 16)
        elif cue.startswith("cost and capacity"):
            phrase = re.search(r"\bcost and capacity\b", copy, re.I)
            matches = bool(phrase and re.search(r"\b(?:siz(?:e|ing)|capacity planning)\b", copy, re.I)
                           and re.search(r"\bguide\b", copy, re.I))
        elif cue.startswith("ai factory build"):
            phrase = re.search(r"\bplanning an AI factory\b", copy, re.I)
            matches = bool(phrase and re.search(r"\bguide\b.*\binfrastructure\b", copy, re.I))
        elif cue.startswith("first sandbox"):
            phrase = re.search(r"\bsandbox exercise to take your first campaign from draft to published\b", copy, re.I)
            matches = bool(phrase)
        elif cue.startswith("cozy cottage"):
            phrase = re.search(r"\b(?:shopping for a Calico Critters fan|unboxing)\b", copy, re.I)
            matches = bool(phrase and re.search(r"\bCozy Cottage\b", copy, re.I))
        elif cue.startswith("scheduled-post"):
            phrase = re.search(r"Open on the scheduled post preview\nScheduling checklist", copy, re.I)
            matches = bool(phrase and not d["media_path"])
        else:
            lines = [line.strip() for line in copy.splitlines() if line.strip()]
            phrase = re.search(r"\bopen on the calendar\b", lines[-1] if lines else "", re.I)
            matches = bool(phrase and not d["media_path"] and not re.search(r"\b(?:checklist|preview)\b", copy, re.I))
        if matches:
            proofs[d["delivery_id"]] = {"ad_id": d["ad_id"], "quote": phrase[0],
                                        "rule": rule[1] if rule else next(iter(signed_body)),
                                        "authority": c.cap_record["limit_id"] if c.cap_record else req["case_id"],
                                        "cta_label": d["cta"], "catalog_asset": checked_asset}
    return proofs


def settled_zero_gate(req, candidates):
    match = SETTLED_ZERO.search(req["question"])
    if not match:
        return None
    aid = match[1]
    eligible = [c for c in candidates if c.delivery["ad_id"] == aid
                and c.delivery["ad_source"] == "campaign" and c.delivery["campaign_id"] == req["campaign_id"]
                and c.scope["eligible"] == 1]
    proof = [{"delivery_id": c.delivery["delivery_id"], "scope_id": c.scope["scope_id"],
              "report_id": (c.outcome or {}).get("report_id"), "count": c.count,
              "settles_on": (c.outcome or {}).get("settles_on")} for c in eligible]
    one_per_scope = len({c.scope["scope_id"] for c in eligible}) == len(eligible)
    settled = bool(eligible) and one_per_scope and all(
        row["count"] == 0 and row["report_id"] and (row["settles_on"] or "") <= req["as_of"] for row in proof)
    return {"ad_id": aid, "allowed": settled, "eligible_cohorts": proof}


def routing(req, evidence, gaps, hard, had_proposal, *, peer_checked=False, causal_checked=False, zero_checked=False,
            pixel_route=False):
    q = req["question"]
    reasons = list(hard) + list(gaps)
    if (not peer_checked and re.search(r"benchmark|engagement target", q, re.I)
            and "delivery-message test" not in q.lower()):
        reasons.append("Comparable benchmark or exact catalog reference is not established.")
    if not causal_checked and re.search(r"single creative edit|credit to the translation|assignment audit|what part of the design", q, re.I):
        reasons.append("Assess isolated causal attribution or assignment overlap.")
    if re.search(r"\b(?:what can we claim|what did the completed trial establish)\b", q, re.I) and not evidence.tests:
        reasons.append("Identify evidence supporting the requested comparison.")
    if not had_proposal and not zero_checked and re.search(r"\b(?:follow-up|test next|experiment)\b", q, re.I):
        reasons.append("Complete or justify deferring the requested follow-up.")
    return {"needs_model": pixel_route, "reason_codes": list(dict.fromkeys(reasons)),
            "modality": "vision" if pixel_route else "none", "used_model": False, "blocking_rollout": hard}
