import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


CODE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CODE))

from evaluation.main import RawReview, evaluate_case
from evidence import EvidenceStore, requests_from
from model_runtime import ConfigurationError, Runtime, cost
from planner import plan


class RuntimeTests(unittest.TestCase):
    def test_unconfigured_runtime_does_not_call_a_provider(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ConfigurationError):
                Runtime(Path(d) / "cache.json")

    def test_real_response_shape_is_metered_and_cache_replay_is_not_counted(self):
        envelope = {
            "status": "completed",
            "usage": {"input_tokens": 1000, "output_tokens": 200, "input_tokens_details": {"cached_tokens": 100}},
            "output": [{"type": "message", "content": [{"type": "output_text", "text": '{"summary":"observed"}'}]}],
        }
        with tempfile.TemporaryDirectory() as d:
            cache = Path(d) / "cache.json"
            with patch("model_runtime.urlopen", return_value=io.BytesIO(json.dumps(envelope).encode())) as mock:
                model = Runtime(cache, key="unit-test-placeholder")
                value, live = model.ask("fixture", "test", "Observe only", "fixture data")
                self.assertEqual(mock.call_count, 1)
            with patch("model_runtime.urlopen", side_effect=AssertionError("Replay must be offline")):
                replayed, call = Runtime(cache, replay=True).ask("fixture", "test", "Observe only", "fixture data")
            self.assertEqual(replayed, value)
            self.assertEqual((live["input_tokens"], live["output_tokens"], live["cached_input_tokens"]), (1000, 200, 100))
            self.assertAlmostEqual(cost(live), .001905)
            self.assertEqual(call["status"], "replay")
            self.assertIsNone(call["input_tokens"])
            self.assertEqual(cost(call), 0)
            self.assertNotIn("unit-test-placeholder", cache.read_text())


class AuditHandoffTests(unittest.TestCase):
    def test_fixed_cohort_bound_changes_approval_without_claiming_settlement(self):
        dataset = CODE.parent / "dataset"
        requests = {r["case_id"]: r for r in requests_from(dataset / "marketing_requests.csv")}
        base = requests["case_642"]
        alternative = dict(base, question=base["question"].replace("records 0 misroutes", "records 1 misroutes"))
        raw = RawReview(dataset)
        with EvidenceStore(dataset) as store:
            for q, worst in [(base, 2.0), (alternative, 3.0)]:
                output, trace = plan(q, store)
                audit = next(m["secondary"] for m in output["decision_metrics_json"]
                             if m["secondary"]["status"] == "partial_window")
                self.assertEqual(audit["worst_case_rate_pct"], worst)
                self.assertEqual(audit["meets_limit"], worst <= 2)
                if worst == 2:
                    self.assertEqual(output["allocations_json"][0]["ad_variant_id"], "ad_191")
                else:
                    self.assertTrue(all(a["ad_variant_id"] != "ad_191" for a in output["allocations_json"]))
                self.assertNotEqual(evaluate_case(raw, q, output, trace)[0], "FAIL")

    def test_signed_timing_is_reconciled_even_if_fabricated_dates_are_internally_consistent(self):
        dataset = CODE.parent / "dataset"
        req = next(r for r in requests_from(dataset / "marketing_requests.csv") if r["case_id"] == "case_50")
        with EvidenceStore(dataset) as store:
            output, trace = plan(req, store)
        raw = RawReview(dataset)
        self.assertEqual(evaluate_case(raw, req, output, trace)[0], "PASS")
        test = next(x for x in output["comparisons_json"] if "fits_deadline" in x)
        test.update({"estimated_readout": "2026-01-30", "reporting_days": 1})
        verdict, issues, *_ = evaluate_case(raw, req, output, trace)
        self.assertEqual(verdict, "FAIL")
        self.assertTrue(any("active signed quote" in i for i in issues))
