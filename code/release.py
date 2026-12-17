"""Generate the approved 500-case release, evaluation, and actual runtime usage."""

import argparse
import datetime as dt
import hashlib
import json
import re
import shutil
import time
from collections import Counter, defaultdict
from pathlib import Path

from evaluation.main import run as evaluate
from evidence import requests_from
from local_runtime import DEFAULT_URL, LOCAL_PROVIDER, OllamaRuntime
from main import run as generate
from model_runtime import encoded
from numbers_policy import decimal, text
from report_run import validate_output

DEFAULT_VISUAL = Path(__file__).with_name("reviewed_visual.json")


def cache_from_receipts(source, destination):
    """Rehydrate exact responses from scored trace receipts, not a shipped cache."""
    identity, responses = None, {}
    with source.open(encoding="utf-8") as stream:
        for line in stream:
            row = json.loads(line)
            for call in row["model_calls"]:
                item = {k: call[k] for k in ("provider", "model", "model_digest", "runtime_version")}
                key, reply = call["cache_key"], call.get("reply_receipt")
                if (not re.fullmatch(r"[a-f0-9]{64}", key) or not isinstance(reply, dict)
                        or key in responses or identity and item != identity):
                    raise ValueError("Invalid or mixed exact-response trace receipts.")
                responses[key] = reply
                identity = item
    if not identity or identity["provider"] != LOCAL_PROVIDER or destination.exists():
        raise ValueError("Replay receipts must be local and the reconstructed cache path must be new.")
    destination.write_bytes(encoded({"identity": identity, "responses": responses}) + b"\n")


def usage(trace_file, n, mode, started, elapsed):
    rows = [json.loads(line) for line in trace_file.read_text(encoding="utf-8").splitlines()]
    if len(rows) != n:
        raise ValueError("Usage report requires all case traces.")
    calls = [e for row in rows for e in row["model_calls"]]
    if any(e["provider"] != LOCAL_PROVIDER or e["call_type"] not in {"creative_clearance_vision", "served_video_window"}
           for e in calls):
        raise ValueError("Only local asset-grounded clearance calls are authorized.")
    fresh = [x for x in calls if x["status"] not in {"replay", "cache_hit"}]
    cached = len(calls) - len(fresh)
    inputs = sum(e["input_tokens"] or 0 for e in fresh)
    outputs = sum(e["output_tokens"] or 0 for e in fresh)
    measured = sum(e["input_tokens"] is not None and e["output_tokens"] is not None for e in fresh)
    model_names = {(e["provider"], e["model"], e["runtime_version"], e["model_digest"]) for e in calls}
    lines = ["# Full-run token usage and cost", "",
             f"Scope: the {n} scored requests in this release; mode `{mode}`. Started {started}; "
             f"agent and evaluator elapsed {text(elapsed, 1)} s. Coding-session, pilot, baseline and test activity is excluded.", ""]
    lines.extend(f"- {provider} · `{model}` · Ollama {version} · digest `{digest}`."
                 for provider, model, version, digest in sorted(model_names))
    if not model_names:
        lines.append("- No runtime model calls in this release.")
    lines.extend(["", f"Requests that made a fresh local model call: **{len({e['case_id'] for e in fresh})}/{n}**.",
                  f"Fresh model calls: **{len(fresh)}**; exact-cache reuses: {cached}; fresh calls with both counters: {measured}.",
                  f"Input: **{inputs:,}** tokens; output: **{outputs:,}** tokens; total: **{inputs + outputs:,}**.",
                  f"Average per scored request: {text(decimal(inputs)/n, 3)} input, "
                  f"{text(decimal(outputs)/n, 3)} output, {text(decimal(inputs+outputs)/n, 3)} total.",
                  "Estimated metered API charges: **$0.00 total; $0.00 per request**. Local hardware and electricity are not priced.",
                  "Provider counters: [Ollama Generate](https://docs.ollama.com/api/generate). Missing counters are unknown, not inferred.",
                  "", "| Provider and model / call type | Fresh calls | Reuses | Input tokens | Output tokens |",
                  "|---|---:|---:|---:|---:|"])
    groups = defaultdict(Counter)
    for e in calls:
        counts = groups[(e["provider"], e["model"], e["call_type"])]
        if e in fresh:
            counts["fresh"] += 1
            counts["input"] += e["input_tokens"] or 0
            counts["output"] += e["output_tokens"] or 0
        else:
            counts["reused"] += 1
    for (provider, model, kind), c in sorted(groups.items()):
        lines.append(f"| {provider} · {model} / {kind} | {c['fresh']} | {c['reused']} | {c['input']} | {c['output']} |")
    lines += ["", "## Per-case model activity", "",
              "| Case | Call type | Status | Stop reason | Input / context limit | Output / cap | Runtime seconds |",
              "|---|---|---|---|---:|---:|---:|"]
    for e in calls:
        lines.append(f"| {e['case_id']} | {e['call_type']} | {e['status']} | {e.get('stop_reason') or '—'} | "
                     f"{e['input_tokens']} / {e['context_limit']} | {e['output_tokens']} / {e['output_cap']} | "
                     f"{e.get('duration_seconds') or '—'} |")
    lines += ["", "Scored prediction and cache hashes are recorded in `release-manifest.json`.", ""]
    return "\n".join(lines)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--dataset", type=Path, default=Path("dataset"))
    p.add_argument("--stage", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--cache", type=Path, help="Defaults to <stage>/evaluation/response-cache.json")
    p.add_argument("--receipts", type=Path, help="Use scored trace receipts to build an exact cache in a fresh replay stage")
    p.add_argument("--visual-policy", type=Path, default=DEFAULT_VISUAL)
    p.add_argument("--narrow-only", action="store_true", help="Use the two original local vision checks only")
    p.add_argument("--label", default="final", choices=("final", "rehearsal"))
    p.add_argument("--ffmpeg")
    p.add_argument("--ollama-url", default=DEFAULT_URL)
    p.add_argument("--approved-full-run", action="store_true")
    modes = p.add_mutually_exclusive_group()
    modes.add_argument("--replay", action="store_true")
    modes.add_argument("--offline", action="store_true", help="Explicit no-inference fallback; holds unresolved visual spend")
    args = p.parse_args()
    if not args.approved_full_run and not args.replay:
        p.error("A new scored release requires explicit participant approval.")
    dataset, stage, output = args.dataset.resolve(), args.stage.resolve(), args.output.resolve()
    if any(x.is_relative_to(dataset) for x in (stage, output)):
        p.error("Keep generated files out of the kickoff data.")
    if output.exists():
        p.error("Output already exists; choose a new path or preserve the earlier output first.")
    source = dataset / "marketing_requests.csv"
    recs = requests_from(source)
    if len(recs) != 500 or len({x["case_id"] for x in recs}) != 500:
        p.error("Expected exactly 500 distinct scored requests.")
    eval_dir = stage / "evaluation"
    eval_dir.mkdir(parents=True, exist_ok=True)
    cache = (args.cache or eval_dir / "response-cache.json").resolve()
    if cache.is_relative_to(dataset) or cache == output:
        p.error("The inference cache needs a separate path outside the kickoff data.")
    if args.receipts:
        if not args.replay:
            p.error("Trace receipts are used only for a replay.")
        cache_from_receipts(args.receipts, cache)
    runtime = None if args.offline else OllamaRuntime(cache, replay=args.replay, url=args.ollama_url)
    policy = None if args.narrow_only else json.loads(args.visual_policy.read_text(encoding="utf-8"))
    start = time.monotonic()
    timestamp = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    count = 0

    def checkpoint(req, row, trace):
        nonlocal count
        count += 1
        if count % 50 == 0:
            print(f"{count}/500 generated", flush=True)

    predicted = eval_dir / "scored-predictions.csv"
    trace = eval_dir / "scored-traces.jsonl"
    generate(dataset, recs, predicted, trace, args.ffmpeg, runtime, approved_full_run=True,
             on_case=checkpoint, asset_root=eval_dir, visual_policy=policy)
    verdicts = evaluate(dataset, source, predicted, eval_dir / "evaluation.md", trace)
    validate_output(predicted, {r["case_id"]: r for r in recs})
    mode = "offline" if args.offline else "offline replay" if args.replay else "Ollama, narrow vision only"
    usage_file = "usage_report.md" if args.label == "final" and not args.replay else "run-telemetry.md"
    (eval_dir / usage_file).write_text(
        usage(trace, len(recs), mode, timestamp, time.monotonic() - start), encoding="utf-8", newline="\n")
    def digest(file):
        return hashlib.sha256(file.read_bytes()).hexdigest() if file.is_file() else None

    meta = {"cases": len(recs), "mode": mode, "label": args.label, "verdicts": verdicts, "started_at": timestamp,
            "narrow_only": args.narrow_only,
            "output_sha256": digest(predicted), "trace_sha256": digest(trace), "response_cache_sha256": digest(cache)}
    (eval_dir / "release-manifest.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(f"Independent verdicts: {verdicts}", flush=True)
    if verdicts.get("FAIL"):
        print("FAIL verdicts prevented promotion to the requested output path.", flush=True)
        return 1
    output.parent.mkdir(parents=True, exist_ok=True)
    # The evaluator checks coverage and the exact CSV header before promotion.
    with output.open("xb") as dst, predicted.open("rb") as src:
        shutil.copyfileobj(src, dst)
    print(f"Validated {len(recs)} rows at {output}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
