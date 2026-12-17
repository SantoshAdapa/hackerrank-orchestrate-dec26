"""Measure the original evaluator's oracle branch by instrumenting the extracted artifact."""

import argparse
import json
import sys
from collections import Counter
from pathlib import Path


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--extract", type=Path, required=True)
    p.add_argument("--report", type=Path, required=True)
    a = p.parse_args()
    sys.path.insert(0, str(a.extract / "code"))
    from evaluation.main import RawReview, evaluate_case

    area = a.extract / "evaluation"
    count, skipped, better = Counter(), [], []
    raw = RawReview(Path("dataset"))

    def profile(frame, event, arg):
        if event != "return" or frame.f_code is not evaluate_case.__code__:
            return
        loc = frame.f_locals
        cid = loc["req"]["case_id"]
        if loc["supported_complexity"]:
            count[loc["shape"]] += 1
            if loc["score"] < loc["best"]:
                better.append(cid)
        else:
            skipped.append(cid)

    sys.setprofile(profile)
    try:
        for t in map(json.loads, (area / "scored-traces.jsonl").open(encoding="utf-8")):
            evaluate_case(raw, t["request"], t["decision"], t, asset_root=area)
    finally:
        sys.setprofile(None)
    lines = ["# Original evaluator — actual better-plan branch execution", "",
             f"Executed: {sum(count.values())}/500; `{dict(count)}`.",
             f"Better plans flagged by the original evaluator: {better or 'none'}.",
             f"Skipped: {len(skipped)}/500.", "", ", ".join(skipped)]
    a.report.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines[:5]))


if __name__ == "__main__":
    main()
