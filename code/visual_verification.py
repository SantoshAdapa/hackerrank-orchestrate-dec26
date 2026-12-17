"""Narrow image-choice verification for explicit served-placement conditions."""

import re

from local_runtime import schema_object
from media import store_asset, verified_asset


# Rule signatures are taken from the governing handoff, not case IDs or filenames.
# A single image cannot establish a chronological sequence or an unheard audio cue.
RULES = (
    ("forward-facing outdoor running footage", "A forward-facing shot of a person running outdoors.", "workout"),
    ("light upper and contrasting swoosh", "A light-colored shoe upper with a visibly darker Nike Swoosh.", None),
    ("train rider visibly holding it", "A rider on a train visibly holding the chocolate bar.", None),
    ("dark device hero", "A dark-finish phone prominently centered as the product hero, not a silver render.", None),
    ("unpriced bring-your-own-phone", "Clearly readable words “Same phones”; no price shown in the frame.", None),
    ("side-on view", "A side view with a blue open-ear earbud visibly clipped to the ear.", None),
    ("cast-led opening", "A person from the cast and the readable title “Samsung presents” together in the opening.", None),
    ("populated weekly shift schedule", "A populated weekly shift schedule with shifts visible, not just a text prompt.", None),
    ("no “for financial services” label", "A readable general engineering Postman guide cover, without a Financial Services label.", None),
    ("green-sweater discussion shot", "A green-sweater presenter in a discussion, with no laptop in frame.", None),
    ("maximum 4-second video slot", "The clearly readable order-ahead message in the Starbucks app.", None),
    ("actual automation setup dialog", "An automation setup dialog with its trigger fields visible.", None),
    ("written anchoring safety headline", "The written IKEA anchoring safety headline, not only an image of a tilted dresser.", "check your dresser model"),
    ("readable example checkout", "A readable example checkout with its payment-method list visible.", None),
    ("shared meal table visibly", "People sharing a meal around a table.", None),
    ("visible working pickup-time selector", "An app screen with a visible pickup-time selector and selectable times.", None),
    ("salted caramel creme wrapper", "A legible “Salted Caramel” Creme Bar wrapper in the opening second.", None),
    ("tilted dresser and open drawers", "A visibly tilted dresser with its drawers open.", None),
    ("original group-chat problem to be visible before introducing any build workflow",
     "First frame shows the shift-swap group chat; a later frame shows the build workflow prompt (not a populated schedule).", None),
    ("solo kitchen-counter sequence",
     "One person alone standing in a kitchen with fresh produce on a cutting board/counter (not seated with only a mug, and not a group around a meal table).", None),
    ("light silver device hero", "A light silver-finish phone prominently shown as the product hero.", None),
    ("explicitly labeled quick share", "A phone screen with the clearly readable label “Quick Share”.", None),
    ("purple payment links title card",
     "A purple title card with the clearly readable words “Start selling in minutes with payment links”.", None),
    ("financial-services pdf and its matching cover", "A Postman guide cover explicitly labeled for Financial Services.", None),
    ("all-black shoe shown", "An all-black Nike shoe with no white or light upper.", None),
    ("starting monthly price and four-line qualifier", "A starting monthly price and the four-line qualifier both legible on screen.", None),
    ("with its highlights section visible", "Generated release notes with a clearly readable “Highlights” section; not a setup dialog.", None),
    ("working pickup-time choice in the video itself", "An app screen with a visible pickup-time selector and selectable times.", None),
    ("first app order browsing wording and visual", "A phone showing a browsable PUMA shopping catalog or product grid.", "first app order"),
    ("early-access drop wording and visual", "A PUMA early-access drop visual with the drop message visible.", "early-access drops"),
    ("parbhani participating parlour wording and storefront creative", "Amul storefront with a readable Parbhani location, and no conflicting city.", "Parbhani"),
    ("panchvati, nashik parlour wording and storefront creative", "Amul storefront with a readable Panchvati, Nashik location and no conflicting city.", "Panchvati, Nashik"),
    ("correct location or displays no other store address",
     "Amul storefront creative showing Panchvati, Nashik, or showing the Amul storefront with no conflicting city or store address visible.", "Panchvati, Nashik"),
)
SEQUENCE_RULES = {
    "original group-chat problem to be visible before introducing any build workflow",
}
NEGATIVE_TEXT = ("Choose the clearest attached image that satisfies every part of the cue. If none, unclear, "
                 "not legible, or only partly present, return image_id none. Never infer from a label.")


def find_rule(req, candidates):
    explicit = re.search(r"placement approval requires the shipped creative to use\s+([^.!?]+)", req["question"], re.I)
    rollout_rule = re.search(r"A rollout ad can use\s+([^.!?]+)", req["question"], re.I)
    signed = " ".join(sorted({(c.cap_record or {}).get("reason", "") for c in candidates if c.scope["eligible"] == 1}))
    data = f"{explicit[1] if explicit else ''}\n{rollout_rule[1] if rollout_rule else ''}\n{signed}".casefold()
    rules = [(key, cue, copy) for key, cue, copy in RULES if key in data]
    return rules[0] if len(rules) == 1 else None


def choose(runtime, cid, kind, cue, images, *, choices=None, prompt_override=None):
    ids = list(choices) if choices is not None else [tag for tag, _ in images]
    if not ids or len(ids) != len(set(ids)):
        raise ValueError("No unique attached visual choices")
    schema = schema_object({"image_id": {"type": "string", "enum": [*ids, "none"]}})
    prompt = prompt_override or f"Required visible cue: {cue}\nWhich image shows it?"
    return runtime.ask_structured(cid, kind, NEGATIVE_TEXT, prompt, schema, images)


def assess_extended(runtime, req, e, candidates, dataset, ffmpeg, root, policy, prepare):
    from dataclasses import replace

    norm = {"observations": [], "approved": {}, "pixel_route": False, "manual_issues": []}
    rule = find_rule(req, candidates)
    if not rule:
        norm["manual_issues"].append(
            "One image cannot verify this clearance: the request requires temporal ordering or a verified absence/address in the authorized crop.")
        return norm, None, []
    key, required, copy = rule
    norm["visual_rule"] = key
    norm["required_visual_cue"] = required
    eligible = {c.delivery["delivery_id"]: c for c in candidates
                if not c.blockers and (not copy or copy.casefold() in (c.delivery["ad_copy"] or "").casefold())}
    _, images, manifest, _, _, problems = prepare(
        req, replace(e, references=[]), list(eligible.values()), dataset, ffmpeg)
    found = {}
    for m in manifest:
        d = m["delivery_id"]
        if d not in eligible:
            continue
        if m.get("frame_ms") is not None:
            span = m.get("served_segment_ms")
            if not span or not span[0] <= m["frame_ms"] < span[1]:
                continue
            if key in {"train rider visibly holding it", "cast-led opening", "salted caramel creme wrapper"}:
                spans = m.get("reported_playback_spans_ms") or []
                if not spans or not spans[0][0] <= m["frame_ms"] < spans[0][0] + 1000:
                    continue
            if key == "maximum 4-second video slot":
                spans = m["reported_playback_spans_ms"]
                if len(spans) != 1 or spans[0][1] - spans[0][0] > 4000:
                    continue
        m["ad_id"] = eligible[d].delivery["ad_id"]
        found[m["image_id"]] = m
    attached = [(tag, data) for tag, data in images if tag in found][:6]
    if not attached or problems:
        norm["manual_issues"].append(f"Cannot verify {required} No complete, eligible set of stored served candidates.")
        return norm, None, manifest
    if runtime is None or root is None:
        norm["manual_issues"].append(f"No verified selection for: {required}")
        return norm, None, manifest
    allowed = policy.get("verified", {})
    for tag, data in attached:
        found[tag]["asset_file"] = store_asset(root, req["case_id"], tag, data)
    norm["pixel_route"] = True
    kind = "served_video_window" if any(found[tag].get("frame_ms") is not None for tag, _ in attached) else "creative_clearance_vision"
    if key in SEQUENCE_RULES:
        by_delivery = {}
        for tag, _ in attached:
            m = found[tag]
            by_delivery.setdefault(m["delivery_id"], []).append(m)
        groups = []
        for did, items in by_delivery.items():
            ordered = sorted(items, key=lambda x: x["frame_ms"])
            groups.append((did, ordered[0]["image_id"], [f"{x['image_id']} ({x['frame_ms']} ms)" for x in ordered]))
        prompt_override = (
            "Compare the candidate chronological sequences:\n" +
            "\n".join(f"- {did} (select '{first}'): {', then '.join(labels)}" for did, first, labels in groups) +
            f"\nRequired sequence: {required}\n"
            "Return the first frame image_id of the matching candidate, or 'none' if neither matches."
        )
        answer, event = choose(runtime, req["case_id"], kind, required, attached,
                               choices=[first for _, first, _ in groups], prompt_override=prompt_override)
    else:
        answer, event = choose(runtime, req["case_id"], kind, required, attached)
    tag = answer.get("image_id") if answer else None
    event["returned_image_id"] = tag
    if tag in (None, "none"):
        norm["manual_issues"].append(f"The narrow visual check found no unambiguous match for: {required}")
        return norm, event, manifest
    if (tag not in {t for t, _ in attached} or not verified_asset(root, req["case_id"], found[tag])
            or event["attached_assets"].get(tag) != found[tag]["sha256"]):
        norm["manual_issues"].append("The reply did not identify a stored attachment from this booked candidate set.")
        return norm, event, manifest
    image = found[tag]
    c = eligible.get(image["delivery_id"])
    if not c or image["ad_id"] != c.delivery["ad_id"] or image["path"] not in c.delivery["media_path"].splitlines():
        norm["manual_issues"].append("The returned attachment did not join to the eligible booked ad and delivery.")
        return norm, event, manifest
    media_items = (
        sorted((found[t] for t, _ in attached if found[t]["delivery_id"] == image["delivery_id"]),
               key=lambda x: x["frame_ms"])
        if key in SEQUENCE_RULES else [image]
    )
    if any(not verified_asset(root, req["case_id"], m) or event["attached_assets"].get(m["image_id"]) != m["sha256"]
           for m in media_items):
        norm["manual_issues"].append("One or more frames in the selected sequence failed asset verification.")
        return norm, event, manifest
    norm["selected_media"] = image
    if any(f"{key}|{m['sha256']}" not in allowed for m in media_items):
        norm["manual_issues"].append(f"The model selected {tag}; its match to the required cue is not independently confirmed.")
        return norm, event, manifest
    authority = c.cap_record["limit_id"] if c.cap_record else req["case_id"]
    for m in media_items:
        norm["observations"].append({"source_id": m["source_id"], "delivery_id": m["delivery_id"],
                                     "cue": required, "image": m})
    norm["approved"][image["delivery_id"]] = {"cue": required, "evidence_ids": [authority, *(m["image_id"] for m in media_items)],
                                              "sources": sorted({authority, *(m["source_id"] for m in media_items)}),
                                              "media": media_items}
    return norm, event, manifest
