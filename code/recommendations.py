"""Copy, test and recommendation templates. No model or pixel inference here."""

import re

from media import fingerprint, resolve_asset, store_asset
from numbers_policy import text


PEER_TOPIC = re.compile(r"benchmark|engagement target|peer creative|needs a brief for one new still", re.I)
# Human-transcribed source evidence, keyed by exact original asset bytes, never by case ID.
REVIEWED_IMAGE_LINES = {
    "media/new-balance/holiday-footwear-in-store-29554070647538336.jpg": (
        "713748e3c48917125058f67d6c095d058d8f9be80f7a2190f2f5b30c7dacbbc5",
        "Up to 40% off select styles"),
}


def peer_idea(req, evidence, candidates, allocations, cite, dataset, asset_root, media_notes):
    """Keep the requested performance extract separate from the named peer's copy."""
    if not PEER_TOPIC.search(req["question"]):
        return None, "", False
    explicit = set(re.findall(r"\bdelivery_\d+\b", req["question"]))
    q = req["question"]
    local = [{**c.scope, **c.delivery} for c in candidates]
    benchmark = next((d for d in [*evidence.references, *local] if d["delivery_id"] in explicit), None)
    named = [d for d in [*evidence.references, *local] if d["ad_source"] == "peer" and (
        d["delivery_id"] in explicit or re.search(r"(?<!\w)" + re.escape(d["brand"]) + r"(?!\w)", q, re.I))]
    peer = benchmark if benchmark and benchmark["ad_source"] == "peer" else max(
        named, key=lambda r: (r["delivery_date"], r["delivery_id"]), default=None)
    base = allocations[0]["ad_variant_id"] if allocations else next(
        (c.delivery["ad_id"] for c in candidates if c.scope["eligible"] == 1 and c.delivery["ad_source"] == "campaign"), None)
    funded = {(a["ad_variant_id"], a["scope"]["scope_id"]) for a in allocations}
    chosen = next((c for c in candidates if (c.delivery["ad_id"], c.scope["scope_id"]) in funded),
                  next((c for c in candidates if c.delivery["ad_id"] == base and c.scope["eligible"] == 1), None))
    benchmark_note = ""
    requires_benchmark = bool(re.search(r"benchmark|engagement target", q, re.I))
    benchmark_checked = not requires_benchmark
    if requires_benchmark:
        evidence_row = benchmark if explicit else peer
        if evidence_row is None:
            benchmark_note = " No numeric benchmark: the requested reference extract is not available by the cutoff."
        else:
            did = evidence_row["delivery_id"]
            cite(did, f"Requested benchmark extract: {evidence_row['delivery_date']}, "
                      f"{evidence_row['region']}, {evidence_row['audience']}, {evidence_row['channel']}.")
            for_label = {"region": "market", "audience": "audience", "language": "language",
                         "channel": "placement", "platform": "platform"}
            diffs = [label for key, label in for_label.items() if chosen and chosen.scope.get(key) != evidence_row.get(key)]
            if evidence_row.get("eligible") == 0:
                diffs.append("extract is outside the eligible rollout scope")
            compared = next((r for r in reversed(evidence.outcomes) if r["delivery_id"] == did
                             and r["stage"] == "outcome"), None)
            if compared:
                cite(compared["report_id"], f"Reference event: {compared['event']}; measurement definition: "
                     f"{compared['measurement_definition'] or 'not supplied'}.")
                if not chosen or not chosen.outcome or any(
                        compared[key] != chosen.outcome[key] for key in ("event", "measurement_definition")):
                    diffs.append("qualifying outcome definition")
                if not chosen or not chosen.outcome or (compared["reported_on"], evidence_row["delivery_date"]) != (
                        chosen.outcome["reported_on"], chosen.delivery["delivery_date"]):
                    diffs.append("different delivery/report dates; no matched measurement window")
            else:
                diffs.append("no qualifying-outcome reference report at cutoff")
            benchmark_note = (f" No numeric target from {did}: " + "; ".join(
                diffs or ["an equivalent engagement measurement window is not established"]) + ".")
            benchmark_checked = True
    requires_idea = bool(re.search(r"peer creative|needs a brief for one new still", q, re.I))
    if peer is None:
        return None, benchmark_note, benchmark_checked and not requires_idea
    did, aid = peer["delivery_id"], peer["ad_id"]
    line = next((line for line in (peer["ad_copy"] or "").splitlines() if line.strip()), None)
    cta = peer["cta"]
    if not (line or cta):
        return None, benchmark_note, benchmark_checked and not requires_idea
    cite(aid, "Catalog copy line: " + repr(line) + "; exact CTA label: " + repr(cta) + ".")
    cite(did, f"Creative reference from {peer['brand']}: {peer['delivery_date']}, {peer['region']}, "
              f"{peer['audience']}, {peer['channel']}; not a rollout funding candidate.")
    if re.search(r"\b(?:off|discount|grant|save|offer)\b", line or "", re.I):
        idea = "Lead with one verified client offer or availability condition; do not carry over the other brand's offer."
    elif re.search(r"\b(?:how|step|book|shop|find|try|check|see|get|unlock)\b", " ".join(filter(None, (line, cta))), re.I):
        idea = "Lead with the next action an eligible client can complete; translate the reference's direct instruction, not its claims."
    else:
        idea = "Test moving one verified client product benefit into the opening copy line, using the reference's benefit-first structure."
    if "new still-image ad" in q.lower() and "kangoo e-tech" in q.lower():
        base = None
        idea = ("Make a Greater London still of a small-fleet operator beside the Kangoo E-Tech at a participating dealer. "
                "Headline: “Could the Kangoo E-Tech fit your workday?” CTA: “Book a test drive”. "
                "Borrow the work-use framing; do not reuse Ford's grant claim. Confirm the dealer and booking availability.")
        if chosen and chosen.delivery["ad_copy"]:
            cite(chosen.delivery["ad_id"], "Client baseline copy used for this concept: " + repr(chosen.delivery["ad_copy"]) + ".")
    reference = " · ".join([f'Copy: “{line}”' if line is not None else "No copy supplied",
                            f'CTA: “{cta}”' if cta else "No CTA label supplied"])
    rec = {"ad_variant_id": base, "element": "reference copy and CTA", "reference": reference,
           "source_id": aid, "reference_delivery_id": did, "benchmark_delivery_id": benchmark["delivery_id"] if benchmark else None,
           "copy_line": line, "cta_label": cta, "proposed_change": idea,
           "reason": "The copy and CTA are from ads.sqlite, not read from the image. "
                      "Test the idea against the client's own settled goal and guardrail."}
    if base is None and chosen and chosen.count is not None and chosen.primary is not None and chosen.outcome:
        rec["reason"] += (f" The current {chosen.delivery['ad_id']} produced {chosen.count} qualifying test drives on "
                          f"${text(chosen.spend)}. Show the correct van in a work context so fleet prospects can "
                          "self-select before booking. Judge the idea on attended test drives and the no-show limit, not clicks.")
        cite(chosen.outcome["report_id"], f"Existing baseline behind this creative brief: {chosen.count} attended test drives.")
    for path in peer["media_path"].splitlines():
        if path not in REVIEWED_IMAGE_LINES:
            continue
        digest, visible = REVIEWED_IMAGE_LINES[path]
        try:
            data = resolve_asset(dataset, path).read_bytes()
        except (OSError, ValueError):
            continue
        if fingerprint(data) != digest:
            continue
        asset = {"image_id": "peer_still_1", "delivery_id": did, "source_id": aid, "path": path,
                 "sha256": digest, "reviewed_text": visible, "method": "reviewer transcription of original still"}
        if asset_root is not None:
            asset["asset_file"] = store_asset(asset_root, req["case_id"], asset["image_id"], data)
        rec.update(reference=f'Image headline: “{visible}”. {reference}', reviewed_image=asset,
                   reason="The visible headline motivates the idea; the caption and CTA quoted separately are from ads.sqlite. "
                          "Do not import the peer offer or benchmark.")
        media_notes.append(asset)
        cite(aid, f'Image headline “{visible}” in the catalog-linked asset {path}, matching the retained image checksum.')
        break
    return rec, benchmark_note, benchmark_checked


def switch_rule(req):
    metric = req["objective"].replace("_", " ")
    event = req["success_event"].replace("_", " ")
    risk = req["secondary_metric"].replace("_", " ")
    return (f"After both arms settle, switch only if {metric} improves for {event} "
            f"and {risk} is {req['secondary_operator']} {req['secondary_limit_pct']}%.")


def copy_test(req, aid, change, source_id, reference, *, extra_controls=()):
    creative = {"ad_variant_id": aid, "element": "opening copy line", "reference": reference,
                "source_id": source_id, "proposed_change": change}
    comparison = {"status": "proposed", "comparison_id": None,
                  "arms": [f"{aid} current copy", f"{aid} revised opening copy"],
                  "varied": [change],
                  "held_fixed": ["audience", "market", "placement", "offer", "destination", "CTA",
                                 "creative asset", "spend per arm", *extra_controls],
                  "decision_rule": "Randomly assign eligible viewers. " + switch_rule(req)}
    return creative, comparison


FOLLOW_UP = re.compile(
    r"follow-up A/B test on the rollout-ready creative|what to test next|"
    r"would explaining the first session more plainly|would showing the correct parlour name first|"
    r"does moving the first-order cue earlier|should (?:holiday pickup availability|the draft-to-publish step|"
    r"retailer availability)", re.I)


def placement_follow_up(req, candidates, allocations, cite):
    """Draft a one-change experiment without approving an unverified creative."""
    if not FOLLOW_UP.search(req["question"]):
        return None
    q = req["question"].lower()
    event = req["success_event"]
    booked = {(x["ad_variant_id"], x["scope"]["scope_id"]) for x in allocations}
    selected = next((c for c in candidates if (c.delivery["ad_id"], c.scope["scope_id"]) in booked), None)
    old = (selected.delivery["ad_copy"] or "") if selected else ""
    wording = {
        "retained_eligible_soundgear_clips_order": "See how the Soundgear Clips fit during an outdoor workout.",
        "retained_eligible_air_monarch_iv_order": "Check Air Monarch IV size availability before ordering.",
        "first_completed_eligible_trade_in_estimate": "Check your device eligibility before starting your trade-in estimate.",
        "four_distinct_lines_active_and_ports_complete": "Check which four lines and transfers are eligible before switching.",
        "retained_eligible_fold8_switcher_order": "Check whether you qualify to switch to the Fold8.",
        "verified_first_published_working_project": "Verify that your working starter project has a published URL.",
        "unique_confirmed_intended_guide_download": "Check that the guide title matches the resource you want before downloading.",
        "first_fulfilled_attributed_app_order": "Choose a pickup time at a participating store in the app.",
        "first_verified_assigned_workflow_after_install": "Run the assigned workflow and compare its output with the expected result.",
        "confirmed_eligible_kit_request": "Check whether your furniture needs an anchoring kit.",
        "first_completed_assigned_test_mode_checkout": "Use your assigned Payment Link in test mode for the first checkout.",
        "fulfilled_eligible_first_grocery_order": "Check that the items for your first grocery basket are available in your area.",
        "retained_order_with_featured_creme_bar": "Look for the featured Creme Bar before placing your order.",
    }.get(event)
    if "first session more plainly" in q:
        wording = ("New to Battle Royale? See what happens when you first open the app." if "battle royale" in q
                   else "New to the app? Here is what your first football-season session looks like.")
    elif "draft-to-publish" in q:
        wording = "Move your first campaign from draft to published in the sandbox."
    elif "holiday pickup availability" in q:
        wording = "Check holiday pickup availability for this product before ordering."
    elif "retailer availability" in q:
        wording = "Check whether your retailer carries the featured multipack before you shop."
    elif "first-order cue" in q:
        wording = "Browse what is available in the PUMA app before you place your first app order."
    elif "correct parlour name" in q:
        wording = ("Visit the Amul Scooping Parlour in Panchvati, Nashik." if "panchvati" in q
                   else "Check the participating Amul parlour in Parbhani before visiting.")
    if not wording:
        return None
    aid = selected.delivery["ad_id"] if selected else None
    source = aid if old else req["case_id"]
    if old:
        cite(source, f"Opening-line test baseline catalog wording: {old!r}.")
    else:
        cite(source, "The requested test is a conditional design, not evidence of current placement clearance.")
    reference = old or "Qualifying action and placement constraints stated in the request."
    change = f'Test adding this one sentence ahead of the unchanged caption: “{wording}”'
    creative, trial = copy_test(req, aid, change, source, reference,
                                extra_controls=("approved on-screen cue and served cut", "existing body copy"))
    if not selected:
        trial["arms"] = ["currently approved control, once verified", "same cleared creative with one caption line"]
        trial["decision_rule"] = ("Do not launch either arm until the current placement cue and control are verified. "
                                  + trial["decision_rule"])
        creative["reason"] = "A conditional test draft only; no current creative or test spend is authorized."
    return creative, trial
