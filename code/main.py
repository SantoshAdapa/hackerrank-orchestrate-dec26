"""Run the case planner on a set of kickoff requests."""

import argparse
import csv
import json
from contextlib import nullcontext
from pathlib import Path

from evidence import EvidenceStore, requests_from
from planner import plan


HEADERS = (
    "case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
    "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale",
)


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def run(dataset, requests, output, trace_path=None, ffmpeg=None, runtime=None, *, approved_full_run=False,
        force_model=False, on_case=None, assess_case=None, asset_root=None, visual_policy=None):
    """Generate a UTF-8/LF CSV from the planner API; traces describe the same run."""
    dataset, output = Path(dataset), Path(output)
    trace_path = Path(trace_path) if trace_path else None
    requests = list(requests)
    if len(requests) >= 500 and not approved_full_run:
        raise ValueError("Full scored generation requires explicit approval after the diagnostic.")
    if len({r["case_id"] for r in requests}) != len(requests):
        raise ValueError("Duplicate case ID in requests")
    protected = [output.resolve()] + ([trace_path.resolve()] if trace_path else [])
    if runtime is not None and asset_root is None:
        asset_root = output.parent
    if asset_root is not None and Path(asset_root).resolve().is_relative_to(dataset.resolve()):
        raise ValueError("Review assets must be stored outside the supplied dataset")
    if any(p.is_relative_to(dataset.resolve()) for p in protected):
        raise ValueError("Outputs must not overwrite or modify the supplied dataset")
    if len(set(protected)) != len(protected):
        raise ValueError("CSV and trace need separate paths")
    if not requests:
        raise ValueError("No requests selected")
    output.parent.mkdir(parents=True, exist_ok=True)
    if trace_path:
        trace_path.parent.mkdir(parents=True, exist_ok=True)
    trace_stream = trace_path.open("w", encoding="utf-8", newline="\n") if trace_path else nullcontext()
    with EvidenceStore(dataset) as store, trace_stream as traces:
        rows = []
        for req in requests:
            row, trace = plan(req, store, ffmpeg, runtime, force_model=force_model, asset_root=asset_root,
                              assess_case=assess_case, visual_policy=visual_policy)
            rows.append(row)
            if traces:
                traces.write(compact(trace) + "\n")
                traces.flush()
            if on_case:
                on_case(req, row, trace)
    with output.open("w", encoding="utf-8", newline="") as fp:
        writer = csv.DictWriter(fp, fieldnames=HEADERS, lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: compact(v) if k.endswith("_json") else v for k, v in row.items()})
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=Path("dataset"))
    parser.add_argument("--requests", type=Path, help="Optional request CSV; defaults to the worked-sample requests")
    parser.add_argument("--case", action="append", help="Restrict to named case IDs")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--trace", type=Path)
    parser.add_argument("--ffmpeg", help="Optional path to a local FFmpeg executable")
    parser.add_argument("--approved-full-run", action="store_true",
                        help="Use only after explicit participant approval of the scored run")
    parser.add_argument("--model-cache", type=Path, help="Enable triaged runtime model calls using this local cache file")
    parser.add_argument("--runtime", choices=("openai", "ollama"), default="openai")
    parser.add_argument("--ollama-url", default="http://127.0.0.1:11435")
    parser.add_argument("--replay", action="store_true", help="Use --model-cache and fail if a required response is missing")
    args = parser.parse_args()
    requests = requests_from(args.requests or args.dataset / "sample_marketing_requests.csv")
    if args.case:
        selected = set(args.case)
        requests = [r for r in requests if r["case_id"] in selected]
        if {r["case_id"] for r in requests} != selected:
            parser.error("Some --case values were not found")
    if len(requests) >= 500 and not args.approved_full_run:
        parser.error("Full scored generation requires explicit approval after the diagnostic")
    if args.replay and not args.model_cache:
        parser.error("--replay requires --model-cache")
    runtime = None
    if args.model_cache:
        from model_runtime import ConfigurationError, Runtime

        paths = [args.output.resolve(), args.model_cache.resolve()]
        if args.trace:
            paths.append(args.trace.resolve())
        if len(paths) != len(set(paths)) or args.model_cache.resolve().is_relative_to(args.dataset.resolve()):
            parser.error("Use a separate model-cache file outside the supplied dataset")
        try:
            if args.runtime == "ollama":
                from local_runtime import OllamaRuntime
                runtime = OllamaRuntime(args.model_cache, replay=args.replay, url=args.ollama_url)
            else:
                runtime = Runtime(args.model_cache, replay=args.replay)
        except ConfigurationError as error:
            parser.error(str(error))
    rows = run(args.dataset, requests, args.output, args.trace, args.ffmpeg, runtime,
               approved_full_run=args.approved_full_run)
    print(f"Wrote {len(rows)} plans to {args.output}")


if __name__ == "__main__":
    main()
