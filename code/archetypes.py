"""Diagnostic strata. These labels do not select or authorize ad spend."""

import re


OTHER_ROLLOUT_RULES = (
    ("delivery-level efficiency", r"where would the next spend be backed"),
    ("primary goal with secondary guardrail", r"which creative earns the next"),
    ("headline deck versus market-level performance", r"latest performance deck credits"),
    ("remaining capacity and current spend clearance", r"which additional spend can we actually use"),
    ("minimum confirmed outcome requirement", r"require at least \d+ confirmed outcomes"),
    ("rollout separate from unapproved draft comparison", r"draft creative question|test is awaiting approval"),
    ("settled-zero versus pending launch result", r"only if .*settled count of zero"),
    ("dated product-level contribution terms", r"signed contribution per qualifying unit|signed contribution terms published"),
    ("signed reconciliation supersedes dashboard", r"signed seven-day reconciliation"),
    ("new creative brief using a peer", r"needs a brief for one new still"),
    ("completed experiment and rollout decision", r"completed comparison|reported caption lift|experiment delivery|assigned-arm readout"),
    ("fixed approved rollout plus controlled test", r"use the mature evidence to fund|design a comparison|recommend a text-only a/b"),
    ("creative, destination or inventory clearance", r"slot|trafficking|placement|signed render|artwork|matching image"),
)


def rollout_subtype(question):
    matches = [name for name, signature in OTHER_ROLLOUT_RULES if re.search(signature, question, re.I)]
    return matches[0] if matches else "unclassified — inspect request"
