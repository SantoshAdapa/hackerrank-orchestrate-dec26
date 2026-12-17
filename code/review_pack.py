"""Build a targeted review pack and a bounded live-slice manifest, never all 500 plans."""

import argparse
import hashlib
import itertools
import json
import re
from collections import Counter, defaultdict
from difflib import SequenceMatcher
from pathlib import Path

from archetypes import rollout_subtype
from dry_run import select_stratum
from evaluation.main import RawReview, run as evaluate
from evidence import requests_from
from main import run as generate


def primary_future(raw, req):
    return [
        o for s in raw.group["case_scopes"][req["case_id"]]
        for d in raw.group["delivery_report"][s["scope_id"]]
        for o in raw.group["outcome_reports"][d["delivery_id"]]
        if o["stage"] == "outcome" and o["event"] == req["success_event"] and o["reported_on"] > req["as_of"]
    ]


def differences(x, y):
    a, b = x["question"], y["question"]
    priority = []
    for attr, label in (("budget_usd", "rollout budget"), ("secondary_operator", "guardrail operator"),
                        ("secondary_limit_pct", "guardrail limit (%)"), ("objective", "objective")):
        if x[attr] != y[attr]:
            priority.append(f"{label}: {x[attr]} → {y[attr]}")
    for label, pattern in (
        ("requested benchmark", r"\bUse (delivery_\d+)\b"),
        ("required creative", r"placement approval requires the shipped creative to use ([^.]+)"),
        ("known routing errors", r"handoff records (\d+) misroutes among"),
    ):
        previous, current = re.search(pattern, a, re.I), re.search(pattern, b, re.I)
        if previous and current and previous[1] != current[1]:
            priority.append(f"{label}: {previous[1]} → {current[1]}")
    combined = "uninstall cap in every funded market"
    if (combined in a.lower()) != (combined in b.lower()):
        priority.append(f"per-market uninstall cap: {'present' if combined in a.lower() else 'not specified'} "
                        f"→ {'present' if combined in b.lower() else 'not specified'}")
    if a == b:
        return "; ".join(priority + [
            "Identical request text; do not assume the linked deliveries, signed notes or reports are identical."])
    if priority:
        return "; ".join(priority) + "."
    words_a, words_b = a.split(), b.split()
    changes = []
    for tag, i, j, k, l in SequenceMatcher(None, words_a, words_b, autojunk=False).get_opcodes():
        if tag != "equal":
            removed = " ".join(words_a[max(0, i - 2):j + 2])
            added = " ".join(words_b[max(0, k - 2):l + 2])
            changes.append(f"“{removed[:190] or '—'}” → “{added[:190] or '—'}”")
    return "; ".join(changes[:5]) + ("; see raw requests for additional wording changes." if len(changes) > 5 else ".")


def choose_report_cases(rows, raw, baseline):
    eligible = [r for r in rows.values() if primary_future(raw, r)]
    chosen = [cid for cid in ("case_164", "case_406", "case_390") if cid in {r["case_id"] for r in eligible}]
    for req in sorted(eligible, key=lambda r: hashlib.sha256(("cutoff-review" + r["case_id"]).encode()).digest()):
        if req["case_id"] not in chosen:
            chosen.append(req["case_id"])
        if len(chosen) == 8:
            break
    groups = {
        "Post-cutoff qualifying outcome": chosen,
        "Fixed-block bookings": ["case_54", "case_307", "case_59", "case_470", "case_477"],
        "Peer benchmarks": ["case_170", "case_300", "case_176", "case_68", "case_72"],
        "Credit a single edit": ["case_41", "case_134", "case_318", "case_347", "case_427"],
        "Audit floors (>=)": ["case_76", "case_380", "case_209", "case_389"],
        "Priced tests": ["case_50", "case_88"],
        "Abstentions from baseline": ["case_132", "case_379", "case_599"],
        "Deadline feasibility": ["case_50", "case_88", "case_138", "case_426", "case_433", "case_459"],
        "Overlapping bundles": ["case_293", "case_442"],
        "Matched counterfactual requests": ["case_326", "case_599", "case_642", "case_643"],
    }
    assert all(not baseline[cid]["decision"]["allocations_json"] for cid in groups["Abstentions from baseline"])
    assert all(rows[cid]["secondary_operator"] == ">=" for cid in groups["Audit floors (>=)"])
    return groups


def live_manifest(baseline):
    routed = {cid for cid, trace in baseline.items() if trace["model_routing"]["needs_model"]}
    ids = routed | {"case_68", "case_72"}  # two more actual competitor creatives, not internal archive extracts
    required = {"case_132", "case_267", "case_379", "case_599", "case_133", "case_170", "case_176", "case_314", "case_642"}
    if not required <= ids or not 13 <= len(ids) <= 17:
        raise ValueError("The accepted baseline no longer defines the requested live cohort")
    return sorted(ids)


def build(dataset, baseline_dir, dest, ffmpeg):
    source = dataset / "marketing_requests.csv"
    rows = {r["case_id"]: r for r in requests_from(source)}
    raw = RawReview(dataset)
    with (baseline_dir / "dry-traces.jsonl").open(encoding="utf-8") as stream:
        baseline = {v["case_id"]: v for v in map(json.loads, stream)}
    groups = choose_report_cases(rows, raw, baseline)
    ids = {cid for values in groups.values() for cid in values}
    if len(ids) > 45:
        raise ValueError("The targeted review pack exceeded its case bound")
    dest.mkdir(parents=True, exist_ok=True)
    pred, trace = dest / "review-predictions.csv", dest / "review-traces.jsonl"
    generate(dataset, [r for cid, r in rows.items() if cid in ids], pred, trace, ffmpeg)
    verdicts = evaluate(dataset, source, pred, dest / "review-evaluation.md", trace, dest / "cards", ids)
    pairs = defaultdict(list)
    index = ["# Targeted evidence review", "",
             "These cards are a reproducible audit trail, not a request for manual review.",
             "This is an offline diagnostic, not the scored output.", "",
             f"{len(ids)} distinct cards · review-slice verdicts: {verdicts}", "",
             "## Automated checks", "",
             "- [Independent verdicts](review-evaluation.md)",
             "- [Breakdown of the former other-rollout bucket](other-rollout.md)",
             "- [Bounded live-slice IDs](live-slice.json)", ""]
    for group, case_ids in groups.items():
        index.extend([f"## {group} ({len(case_ids)})", ""])
        for cid in case_ids:
            r = rows[cid]
            peers = sorted(a for a in ids if a != cid and
                           (rows[a]["campaign_id"], rows[a]["as_of"]) == (r["campaign_id"], r["as_of"]))
            label = f" · paired with {', '.join(peers)}" if peers else ""
            future = primary_future(raw, r)
            cutoff_note = ""
            if group == "Post-cutoff qualifying outcome":
                dates = ", ".join(sorted({x["reported_on"] for x in future}))
                cutoff_note = f" · excluded publication dates {dates}"
            index.append(f"- [{cid}](cards/{cid}.md) · {r['campaign_id']} · cutoff {r['as_of']}{label}{cutoff_note}")
            if cid not in pairs[r["campaign_id"], r["as_of"]]:
                pairs[r["campaign_id"], r["as_of"]].append(cid)
        index.append("")
    index.extend(["## Same-campaign, same-cutoff pairs", ""])
    for (campaign, stamp), items in sorted(pairs.items()):
        for a, b in itertools.combinations(sorted(items), 2):
            index.append(f"- **{a} ↔ {b}** ({campaign}, {stamp}): {differences(rows[a], rows[b])}")
    (dest / "review-index.md").write_text("\n".join(index) + "\n", encoding="utf-8", newline="\n")
    (dest / "live-slice.json").write_text(json.dumps(live_manifest(baseline), indent=2) + "\n",
                                         encoding="utf-8", newline="\n")
    population, examples, dry = Counter(), defaultdict(list), defaultdict(Counter)
    for r in rows.values():
        if select_stratum(r, raw) != "other rollout":
            continue
        label = rollout_subtype(r["question"])
        population[label] += 1
        if len(examples[label]) < 2:
            examples[label].append(r["case_id"])
        if r["case_id"] in baseline:
            rt = baseline[r["case_id"]]
            dry[label]["cases"] += 1
            dry[label]["needs_assistance"] += rt["model_routing"]["needs_model"]
    report = ["# What was in other rollout", "",
              f"Original bucket: {sum(population.values())} scored requests; "
              f"{sum(v['cases'] for v in dry.values())} in the accepted 50-case baseline.", "",
              "| Primary task | Population | In offline slice | Routed in offline slice | Examples |",
              "|---|---:|---:|---:|---|"]
    for tag, n in population.most_common():
        report.append(f"| {tag} | {n} | {dry[tag]['cases']} | {dry[tag]['needs_assistance']} | {', '.join(examples[tag])} |")
    report.extend(["", "First matching rule wins, so the population counts do not overlap. "
                   "The report reclassifies the old bucket without changing the accepted baseline.", ""])
    (dest / "other-rollout.md").write_text("\n".join(report), encoding="utf-8", newline="\n")
    print(f"Targeted review pack: {len(ids)} cases, {verdicts}; live manifest: {len(live_manifest(baseline))} cases")
    print("\n".join(report))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--dataset", type=Path, default=Path("dataset"))
    p.add_argument("--baseline", type=Path, required=True)
    p.add_argument("--stage", type=Path, required=True)
    p.add_argument("--ffmpeg")
    args = p.parse_args()
    if args.stage.resolve().is_relative_to(args.dataset.resolve()):
        p.error("Stage outside the supplied dataset")
    build(args.dataset, args.baseline, args.stage, args.ffmpeg)


if __name__ == "__main__":
    main()
