"""Run exactly one 50-case offline diagnostic and prepare provisional review cards."""

import argparse
import hashlib
import json
import re
from collections import defaultdict
from datetime import date
from pathlib import Path

from archetypes import rollout_subtype
from evaluation.main import RawReview, run as evaluate
from evidence import EvidenceStore, requests_from
from experiments import detect_deadline
from main import run as generate
from judgment import CREATIVE_HOLD, HARD_CREATIVE, SETTLED_ZERO, caption_clearances, rollout_questions
from model_assist import assess
from numbers_policy import decimal, text
from planner import candidates_for


def select_stratum(req, raw):
    q = req["question"].lower()
    if detect_deadline(q, date.fromisoformat(req["as_of"])) and ("test" in q or "arms" in q or "experiment" in q
                                                                or "booth cut" in q or "readout" in q):
        return "test deadlines"
    for label, signals in (
        ("overlapping bundles", r"bundle overlaps"),
        ("fixed blocks", r"no partial blocks|full-budget alternatives"),
        ("shared caps", r"shared cap covers"),
        ("audit rules", r"audited rate|worst-case rate|routing audit|quality floor"),
        ("creative clearances", r"placement approval|actually visible|production rule|served cut|"
                                r"decide what can go live|creative clearance|current handoff"),
        ("peer benchmarks", r"benchmark|engagement target"),
        ("comparison claims", r"single creative edit|assignment audit|credit to the translation|"
                              r"reconstruct the .{0,25}(?:test|experiment)|review the a/b"),
        ("funnel mismatches", r"final result disagree|order starts|form-submission story"),
    ):
        if re.search(signals, q):
            return label
    # Sampling may inspect publication metadata after cutoff; the planner never receives these rows.
    for s in raw.group["case_scopes"][req["case_id"]]:
        for d in raw.group["delivery_report"][s["scope_id"]]:
            if any(o["event"] == req["success_event"] and o["stage"] == "outcome"
                   and o["reported_on"] > req["as_of"] for o in raw.group["outcome_reports"][d["delivery_id"]]):
                return "primary cutoff exposure"
    return "other rollout"


def pick(groups, target, salt, mandatory=(), minimum=2):
    ordered = {
        name: sorted(items, key=lambda req: hashlib.sha256((salt + req["case_id"]).encode()).digest())
        for name, items in groups.items()
    }
    take = {g: min(len(items), len(items) if g in mandatory else minimum) for g, items in groups.items()}
    if sum(take.values()) > target:
        raise ValueError("Mandatory sample is larger than target")
    while sum(take.values()) < target:
        g = max((g for g in take if take[g] < len(groups[g])),
                key=lambda g: (len(groups[g]) / (take[g] + 1), g))
        take[g] += 1
    return {g: ordered[g][:n] for g, n in take.items()}


def write_dry_report(stage, population, selected, selected_cards, verdicts):
    traces = {}
    with (stage / "dry-traces.jsonl").open(encoding="utf-8") as stream:
        for line in stream:
            trace = json.loads(line)
            traces[trace["case_id"]] = trace
    evaluation = (stage / "dry-evaluation.md").read_text(encoding="utf-8")
    states = dict(re.findall(r"^## (case_\d+) — (PASS|REVIEW|FAIL)$", evaluation, re.M))
    if set(states) != set(traces) or len(states) != 50:
        raise ValueError("Dry verdict coverage must exactly match the 50 trace IDs.")
    estimated_review = estimated_vision = 0.0
    dry_abstains = eligible_budget_n = dry_vision = 0
    lines = [
        "# 50-case offline diagnostic", "",
        f"Evaluator verdicts: {verdicts}", "",
        "Selection is deterministic and stratified, not a random holdout; all detected deadline, bundle and bounded-pixel cases are included. "
        "The worked samples are development examples and were not used in this slice. "
        "Each request belongs to one archetype below. Abstention rates use only positive-budget requests. "
        "Projection = population × observed REVIEW rate in each stratum, using a **no-model** slice. "
        "Small strata are noisy; zero observed is not proof of no reviews. Live pixel evidence can change decisions.", "",
        "| Archetype | Population | Dry cases | Abstain | REVIEW | FAIL | Projected REVIEW | Narrow vision routes |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    review = ["# 50-case dry-slice review cards", "",
              "This slice used no model calls. Read the request and compare the citations and evaluator notes.", ""]
    breakdown = {}
    for group, pop in sorted(population.items()):
        subset = selected[group]
        ds = [traces[r["case_id"]] for r in subset]
        n = sum(d["model_routing"]["needs_model"] for d in ds)
        positive = [d for d in ds if float(d["request"]["budget_usd"]) > 0]
        abstain = sum(not d["decision"]["allocations_json"] for d in positive)
        n_review = sum(states[d["case_id"]] == "REVIEW" for d in ds)
        fail = sum(states[d["case_id"]] == "FAIL" for d in ds)
        dry_vision += n
        dry_abstains += abstain
        eligible_budget_n += len(positive)
        expansion = len(pop) / len(ds)
        proj = n_review * expansion
        estimated_review += proj
        estimated_vision += n * expansion
        abstain_cell = f"{abstain}/{len(positive)} ({text(decimal(abstain)*100/len(positive), 0)}%)" if positive else "—"
        lines.append(f"| {group} | {len(pop)} | {len(ds)} | {abstain_cell} | "
                     f"{n_review}/{len(ds)} ({text(decimal(n_review)*100/len(ds), 0)}%) | {fail} | {text(proj, 1)} | {n}/{len(ds)} |")
        breakdown[group] = {"population": len(pop), "sample": len(ds), "positive_budget": len(positive),
                            "abstained": abstain, "review": n_review, "fail": fail,
                            "projected_review_count": proj, "narrow_vision_routes": n}
        if selected_cards.get(group):
            review.extend([f"## {group}", ""])
        for req in selected_cards.get(group, ()):
            cid = req["case_id"]
            review.append(f"- [{cid}](cards/{cid}.md) · {req['campaign_id']} · cutoff {req['as_of']}")
        review.append("")
    lines.extend([
        "", f"Offline totals: **{dry_abstains}/{eligible_budget_n}** positive-budget cases abstained; "
        f"**{verdicts.get('REVIEW', 0)}/50** REVIEW; {dry_vision}/50 were eligible for narrow local vision.",
        f"Weighted projection: **about {text(estimated_review, 0)} REVIEW out of 500**. This is a sample projection, "
        "not an actual count or a guarantee.",
        f"Read-only routing census: **{text(estimated_vision, 0)} eligible local vision routes**; all were included in this slice.",
        "Zero model calls and $0 API charges this slice. The approved scored configuration would use local vision only.",
        "", "See [independent verdicts](dry-evaluation.md) and [review cards](review-index.md).",
        "Do not consider approval for the scored run implied by this diagnostic.", "",
    ])
    (stage / "dry-summary.md").write_text("\n".join(lines), encoding="utf-8", newline="\n")
    (stage / "review-index.md").write_text("\n".join(review), encoding="utf-8", newline="\n")
    (stage / "dry-stats.json").write_text(json.dumps(
        {"by_archetype": breakdown, "estimated_review": estimated_review, "estimated_vision": estimated_vision},
        indent=2) + "\n", encoding="utf-8", newline="\n")
    print("\n".join(lines))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--dataset", type=Path, default=Path("dataset"))
    p.add_argument("--stage", type=Path, required=True)
    p.add_argument("--ffmpeg")
    args = p.parse_args()
    if args.stage.resolve().is_relative_to(args.dataset.resolve()):
        p.error("Use an output folder outside the supplied dataset")
    dataset = args.dataset
    request_file = dataset / "marketing_requests.csv"
    population = defaultdict(list)
    raw = RawReview(dataset)
    # A read-only route census, not a planner run. Preserve coverage of the narrowly supported
    # visual rules even though a proportionate 50-case draw may miss all of them.
    with EvidenceStore(dataset) as store:
        for req in requests_from(request_file):
            label = select_stratum(req, raw)
            if SETTLED_ZERO.search(req["question"]):
                label = "settled-zero versus pending launch result"
            elif label == "other rollout":
                label = rollout_subtype(req["question"])
            if re.search(HARD_CREATIVE, req["question"], re.I):
                ev = store.case(req)
                candidates = candidates_for(req, ev)
                if rollout_questions(req, candidates) == [CREATIVE_HOLD]:
                    if caption_clearances(req, candidates) is not None:
                        label = "creative clearances — literal caption rule"
                    else:
                        result, _, _ = assess(None, req, ev, candidates, dataset, args.ffmpeg)
                        if result["pixel_route"]:
                            label = "creative clearances — bounded pixel check"
            population[label].append(req)
    mandatory = ("test deadlines", "overlapping bundles", "creative clearances — bounded pixel check")
    selected = pick(population, 50, salt="december26-scope-cut-slice-v2", mandatory=mandatory, minimum=1)
    cards = selected
    sample = sorted((req for rs in selected.values() for req in rs), key=lambda req: req["case_id"])
    ids = {r["case_id"] for r in sample}
    review_ids = {r["case_id"] for rs in cards.values() for r in rs}
    assert len(ids) == len(review_ids) == 50
    stage = args.stage
    stage.mkdir(parents=True, exist_ok=True)
    (stage / "split.json").write_text(json.dumps({
        "dry_case_ids": sorted(ids), "review_case_ids": sorted(review_ids),
    }, indent=2) + "\n", encoding="utf-8", newline="\n")
    pred, trace, report = (stage / n for n in ("dry-output.csv", "dry-traces.jsonl", "dry-evaluation.md"))
    generate(dataset, sample, pred, trace, args.ffmpeg)
    verdicts = evaluate(dataset, request_file, pred, report, trace, stage / "cards", ids, review_ids)
    write_dry_report(stage, population, selected, cards, verdicts)
    return bool(verdicts.get("FAIL"))


if __name__ == "__main__":
    raise SystemExit(main())
