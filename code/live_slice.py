"""Bounded model-assisted diagnostic: this command cannot run the scored set."""

import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path

from archetypes import rollout_subtype
from dry_run import select_stratum
from evaluation.main import RawReview, evaluate_case, run as evaluate
from evidence import requests_from
from local_runtime import DEFAULT_URL, LOCAL_PROVIDER, LOCAL_SOURCE, OllamaRuntime
from main import run as generate
from model_runtime import ConfigurationError, PRICE_SOURCE, Runtime, cost
from numbers_policy import decimal, text


SMOKE_CASES = (("case_132", "creative_clearance_vision"), ("case_379", "served_video_window"))
SMOKE_EXPECTATIONS = Path(__file__).with_name("tests") / "fixtures" / "local_media_probes.json"


class SmokeGateError(RuntimeError):
    pass


def smoke_gate(raw, stage, *, expectations=None):
    """Keep the rest of the manifest behind both live media probes."""
    checks = []
    if expectations is None:
        expectations = json.loads(SMOKE_EXPECTATIONS.read_text(encoding="utf-8"))
    expected = {r["case_id"]: r for r in expectations}
    if set(expected) != set(dict(SMOKE_CASES)):
        raise ValueError("Media smoke fixtures must describe both diagnostic probes.")

    def check(req, row, trace):
        cid = req["case_id"]
        if cid not in expected:
            return
        media = trace["media"]
        call = next(iter(trace["model_calls"]), {})
        assessment = trace.get("model_assessment") or {}
        approved = assessment.get("approved", {})
        known = {m["image_id"]: m for m in media if "image_id" in m}
        matched = [known[source] for a in approved.values() for source in a["evidence_ids"] if source in known]
        valid = [m for m in matched if m.get("served_segment_ms") and
                 m["served_segment_ms"][0] <= m["frame_ms"] < m["served_segment_ms"][1]] if cid == "case_379" else [
                     m for m in matched if m["path"].endswith(".jpg") and m.get("frame_ms") is None]
        verdict, errors, reviews, *_ = evaluate_case(raw, req, row, trace, asset_root=stage)
        ready = (call.get("call_type") == expected[cid]["call_type"]
                 and call.get("status") in {"live", "replay", "cache_hit"} and bool(valid)
                 and set(approved) == {expected[cid]["expected_delivery"]}
                 and not assessment.get("manual_issues") and verdict != "FAIL")
        outcome = {
            "case_id": cid, "gate": "PASS" if ready else "BLOCKED", "call": call,
            "matched_media": valid, "clearance_ids": sorted(approved), "issues": errors,
            "reviews": reviews, "assessment_issues": assessment.get("manual_issues", []),
            "diagnostic_expected_cue": expected[cid]["cue"],
        }
        checks.append(outcome)
        (stage / "smoke-checks.json").write_text(json.dumps(checks, ensure_ascii=False, indent=2) + "\n",
                                                 encoding="utf-8", newline="\n")
        print(f"Media smoke check {cid}: {outcome['gate']}; {len(valid)} grounded image(s); "
              f"model {call.get('status')}; evaluator {verdict}", flush=True)
        if len(checks) == len(expected) and any(c["gate"] != "PASS" for c in checks):
            raise SmokeGateError("The two-case media gate did not pass. Remaining pilot cases were not started.")

    return check


def diagnostic_report(stage, population, baseline, traces, verdicts, labels=None):
    by_archetype = defaultdict(Counter)
    events, by_case = [], {}
    for trace in traces:
        cid = trace["case_id"]
        group = labels.get(cid, population[cid]) if labels else population[cid]
        by_archetype[group]["n"] += 1
        by_archetype[group]["abstain"] += not trace["decision"]["allocations_json"]
        for event in trace["model_calls"]:
            events.append(event)
            by_case[cid] = event
    local = any(e["provider"] == LOCAL_PROVIDER for e in events)
    pricing = ("Local inference: **$0 in API charges**; electricity and hardware are not priced here. "
               f"Token and duration fields come from the [Ollama chat response]({LOCAL_SOURCE})."
               if local else f"Pricing: [GPT-6.1 Terra standard]({PRICE_SOURCE}).")
    identity = next((e for e in events if e["provider"] == LOCAL_PROVIDER), {})
    identity_note = (f"Runtime: Ollama {identity['runtime_version']} · {identity['model']} · "
                     f"model digest `{identity['model_digest']}`." if identity else "")
    lines = ["# Model-assisted diagnostic", "", f"Verdicts: {verdicts}", "", pricing, identity_note,
             "Only runtime counters are tabulated; coding-session usage is excluded.", "",
             "| Case | Call type | Status | Input tokens | Output tokens | Cached input | Seconds | Est. charge |",
             "|---|---|---|---:|---:|---:|---:|---:|"]
    for e in events:
        computed = cost(e)
        cash = f"${text(computed, 6)}" if computed is not None else "unknown"
        columns = [e[k] for k in ("case_id", "call_type", "status", "input_tokens", "output_tokens", "cached_input_tokens")]
        lines.append("| " + " | ".join(str(x) if x is not None else "—" for x in
                                       columns + [e.get("duration_seconds"), cash]) + " |")
    measured = [e for e in events if e["status"] not in {"replay", "cache_hit"} and e["input_tokens"] is not None
                and e["output_tokens"] is not None]
    available = sum(t["model_routing"].get("used_model", False) for t in traces)
    previous = {t["case_id"]: t for t in baseline}
    paired = [(previous[t["case_id"]], t) for t in traces if t["case_id"] in previous]
    lines += ["", f"Measured fresh calls: {len(measured)}/{len(events)}. Input "
               f"{sum(e['input_tokens'] for e in measured):,}; output {sum(e['output_tokens'] for e in measured):,}.",
               f"Usable model responses: {available}/{len(traces)}.",
               f"Full abstentions: {sum(x['abstain'] for x in by_archetype.values())}/{len(traces)}."]
    if paired:
        old_count = sum(not a["decision"]["allocations_json"] for a, _ in paired)
        new_count = sum(not b["decision"]["allocations_json"] for _, b in paired)
        lines.append(f"Same-case comparison: offline abstentions {old_count}/{len(paired)}; "
                     f"current abstentions {new_count}/{len(paired)}.")
    lines += ["", "## Abstentions by archetype", "", "| Archetype | Abstained | Rate |", "|---|---:|---:|"]
    for label, s in sorted(by_archetype.items()):
        lines.append(f"| {label} | {s['abstain']}/{s['n']} | {text(decimal(s['abstain'])*100/s['n'], 0)}% |")
    lines += ["", "## Full-run projection", ""]
    counts = Counter(population.values())
    sampled = Counter(population[t["case_id"]] for t in baseline)
    limits = [t for t in baseline if t["model_routing"]["needs_model"]]
    projected_calls = projected_in = projected_out = estimated = seconds = 0.0
    missing = []
    for t in limits:
        cid = t["case_id"]
        e = by_case.get(cid)
        if (e is None or e["status"] in {"replay", "cache_hit"} or cost(e) is None or
                e["input_tokens"] is None or e["output_tokens"] is None):
            missing.append(cid)
            continue
        tag = population[cid]
        weight = counts[tag] / sampled[tag]
        projected_calls += weight
        projected_in += weight * e["input_tokens"]
        projected_out += weight * e["output_tokens"]
        seconds += weight * (e.get("duration_seconds") or 0)
        estimated += weight * cost(e)
    if missing:
        lines.append("No complete live-based projection; missing fresh runtime counters for " + ", ".join(missing) + ".")
    else:
        lines += [f"- Estimated assisted calls: {text(projected_calls, 0)}; input {text(projected_in, 0)}, "
                  f"output {text(projected_out, 0)} tokens.",
                  f"- Estimated full-run cost **${text(estimated)}**, or ${text(decimal(estimated) * decimal('1.25'))} "
                  "with a 25% contingency.",
                  "- Weighted by each accepted diagnostic stratum's population / sample count; the extra external-peer "
                   "probes are not multiplied into the estimates. Replays and failed calls without usage are excluded. "
                   "Measured attempts with unusable responses still consume inference time and tokens."]
        if local and seconds > 0:
            lines.append(f"- Projected sequential inference time at measured speed: about {text(decimal(seconds) / 60, 0)} minutes "
                         "on this machine before validation, uploads or retries; not a deadline promise.")
    lines.extend(["", ("**No-go:** runtime responses or evaluator checks need attention before a scored run."
                       if available != len(traces) or verdicts.get("FAIL") else
                       "**Pilot complete:** read unresolved REVIEW reasons before deciding whether to approve a scored run."),
                  "This is not the final `evaluation/usage_report.md`. No approval for all 500 is implied.", ""])
    (stage / "live-summary.md").write_text("\n".join(lines), encoding="utf-8", newline="\n")
    print("\n".join(lines))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--dataset", type=Path, default=Path("dataset"))
    p.add_argument("--manifest", required=True, type=Path)
    p.add_argument("--baseline", required=True, type=Path, help="Accepted offline slice folder")
    p.add_argument("--stage", required=True, type=Path)
    p.add_argument("--ffmpeg")
    p.add_argument("--runtime", choices=("ollama", "openai"), default="ollama")
    p.add_argument("--ollama-url", default=DEFAULT_URL)
    p.add_argument("--replay", action="store_true", help="Never make a paid/network call")
    args = p.parse_args()
    if args.stage.resolve().is_relative_to(args.dataset.resolve()):
        p.error("Stage outside the supplied dataset")
    cohort = json.loads(args.manifest.read_text(encoding="utf-8"))
    if not isinstance(cohort, list) or not all(isinstance(x, str) for x in cohort) or not 13 <= len(set(cohort)) == len(cohort) <= 17:
        p.error("The pilot requires 13–17 distinct explicit scored case IDs")
    ids = set(cohort)
    request_file = args.dataset / "marketing_requests.csv"
    population = requests_from(request_file)
    selected = [r for r in population if r["case_id"] in ids]
    if len(selected) != len(ids):
        p.error("Manifest contains case IDs outside the scored requests")
    raw = RawReview(args.dataset)
    on_case = None
    try:
        if args.runtime == "ollama":
            if not set(dict(SMOKE_CASES)) <= ids:
                p.error("The local pilot must include the still-image and served-window probes.")
            order = {case: index for index, (case, _) in enumerate(SMOKE_CASES)}
            selected.sort(key=lambda r: order.get(r["case_id"], len(order)))
            runtime = OllamaRuntime(args.stage / "response-cache.json", url=args.ollama_url, replay=args.replay)
            on_case = smoke_gate(raw, args.stage)
        else:
            runtime = Runtime(args.stage / "response-cache.json", replay=args.replay)
    except ConfigurationError as exc:
        p.error(str(exc))
    args.stage.mkdir(parents=True, exist_ok=True)
    pred, trace = args.stage / "live-predictions.csv", args.stage / "live-traces.jsonl"
    try:
        generate(args.dataset, selected, pred, trace, args.ffmpeg, runtime, force_model=True, on_case=on_case)
    except SmokeGateError as exc:
        print(str(exc))
        print(f"See {args.stage / 'smoke-checks.json'} and {trace}.", flush=True)
        return 2
    verdicts = evaluate(args.dataset, request_file, pred, args.stage / "live-evaluation.md", trace,
                        args.stage / "cards", ids)
    with trace.open(encoding="utf-8") as fp:
        traces = list(map(json.loads, fp))
    with (args.baseline / "dry-traces.jsonl").open(encoding="utf-8") as fp:
        baseline = list(map(json.loads, fp))
    strata = {r["case_id"]: select_stratum(r, raw) for r in population}
    refinements = {r["case_id"]: rollout_subtype(r["question"]) for r in selected
                   if strata[r["case_id"]] == "other rollout"}
    diagnostic_report(args.stage, strata, baseline, traces, verdicts, refinements)
    breakdown = Counter(refinements.values())
    print("Live requests from former other-rollout bucket:", dict(breakdown))
    return bool(verdicts.get("FAIL") or any(
        not t["model_routing"].get("used_model") for t in traces))


if __name__ == "__main__":
    raise SystemExit(main())
