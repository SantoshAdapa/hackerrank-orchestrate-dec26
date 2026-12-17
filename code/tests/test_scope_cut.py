import copy
import sys
import tempfile
import unittest
from pathlib import Path
from decimal import Decimal
from fractions import Fraction
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from evaluation.main import RawReview, evaluate_case, near
from evidence import EvidenceStore, requests_from
from planner import plan, whole_cents
from numbers_policy import half_even


class ScopeCutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dataset = Path(__file__).resolve().parents[2] / "dataset"
        cls.requests = {r["case_id"]: r for r in requests_from(cls.dataset / "marketing_requests.csv")}
        cls.raw = RawReview(cls.dataset)

    def reviewed(self, cid):
        req = self.requests[cid]
        no_inference = Mock()
        no_inference.ask.side_effect = AssertionError("These cases must not send inference calls")
        with EvidenceStore(self.dataset) as db:
            output, trace = plan(req, db, runtime=no_inference, force_model=True)
        state, failures, *_ = evaluate_case(self.raw, req, output, trace)
        self.assertNotEqual(state, "FAIL", failures)
        self.assertEqual(trace["model_calls"], [])
        return req, output, trace

    def test_pending_eligible_delivery_is_not_replaced_by_first_ad_match(self):
        _, output, trace = self.reviewed("case_406")
        gate = trace["settled_zero_gate"]
        self.assertFalse(gate["allowed"])
        self.assertEqual([d["delivery_id"] for d in gate["eligible_cohorts"]], ["delivery_1127"])
        self.assertIn("pending until 2026-02-08", output["rationale"])
        self.assertFalse(any(c["status"] == "proposed" for c in output["comparisons_json"]))

    def test_settled_zero_eligible_cohort_does_get_a_copy_test(self):
        _, output, trace = self.reviewed("case_124")
        self.assertTrue(trace["settled_zero_gate"]["allowed"])
        proposed = [c for c in output["comparisons_json"] if c["status"] == "proposed"]
        self.assertEqual(len(proposed), 1)
        self.assertEqual(proposed[0]["arms"][0], "ad_113 current copy")

    def test_peer_copy_keeps_named_campaign_extract_separate(self):
        req, output, trace = self.reviewed("case_193")
        item = next(c for c in output["creative_recommendations_json"] if c["element"] == "reference copy and CTA")
        self.assertEqual(item["benchmark_delivery_id"], "delivery_2078")
        self.assertEqual(item["source_id"], "ad_105")
        self.assertNotEqual(item["reference_delivery_id"], item["benchmark_delivery_id"])
        altered = copy.deepcopy(output)
        next(c for c in altered["creative_recommendations_json"] if c["element"] == "reference copy and CTA")["cta_label"] = "Not a real CTA"
        state, failures, *_ = evaluate_case(self.raw, req, altered)
        self.assertEqual(state, "FAIL")
        self.assertTrue(any("exact CTA" in f for f in failures))

    def test_causal_scope_is_limited_to_randomized_caption_change(self):
        _, output, _ = self.reviewed("case_318")
        causal, = output["comparisons_json"]
        self.assertEqual(causal["varied"], ["caption opening line"])
        self.assertEqual(causal["causal_scope"], "isolated_opening_in_tested_scope")
        self.assertIn("rather than assuming lift transfers", causal["finding"])

    def test_caption_clearance_keeps_a_verbatim_calendar_line(self):
        _, output, trace = self.reviewed("case_599")
        self.assertEqual(output["allocations_json"][0]["ad_variant_id"], "ad_58")
        self.assertEqual(trace["caption_clearances"]["delivery_2342"]["quote"], "Open on the calendar")

    def test_half_even_is_exact_and_does_not_raise_a_hard_cap(self):
        self.assertEqual(half_even("1.005"), Decimal("1.00"))
        self.assertEqual(half_even("1.015"), Decimal("1.02"))
        self.assertEqual(half_even("5.125"), Decimal("5.12"))
        self.assertEqual(half_even("9.875"), Decimal("9.88"))
        self.assertEqual(half_even("-1.005"), Decimal("-1.00"))
        self.assertTrue(near("5.12", Fraction(41, 8)))
        self.assertFalse(near("5.13", Fraction(41, 8)))
        self.assertTrue(near("1.00", Fraction(201, 200)))
        self.assertFalse(near("1.01", Fraction(201, 200)))
        self.assertTrue(near("1.02", Fraction(203, 200)))
        self.assertEqual(whole_cents(Decimal("2.999")), Decimal("2.99"))

    def test_audit_requires_both_independent_gates(self):
        req, output, trace = self.reviewed("case_382")
        self.assertEqual(output["allocations_json"][0]["ad_variant_id"], "ad_107")
        proof = next(m for m in output["decision_metrics_json"] if m["delivery_id"] == "delivery_1113")
        self.assertEqual(proof["secondary"]["value"], 95)
        self.assertEqual(proof["extra_secondary_checks"][0]["report_id"], "secondary-report_1182")
        missing = copy.deepcopy(output)
        next(m for m in missing["decision_metrics_json"] if m["delivery_id"] == "delivery_1113").pop("extra_secondary_checks")
        self.assertEqual(evaluate_case(self.raw, req, missing)[0], "FAIL")
        _, hold, _ = self.reviewed("case_429")
        self.assertEqual(hold["allocations_json"], [])

    def test_retrieval_receipts_cover_scopes_reports_limits_and_exact_catalog_rows(self):
        req, output, trace = self.reviewed("case_72")
        calls = {row["tool"]: row for row in trace["retrieval_calls"]}
        self.assertTrue({"get_brief", "get_scopes", "get_deliveries", "get_outcomes",
                         "get_secondary", "get_limits", "lookup_creatives"} <= calls.keys())
        self.assertIn("ad_91", calls["lookup_creatives"]["returned_record_ids"])
        calls["lookup_creatives"]["row_count"] -= 1
        self.assertEqual(evaluate_case(self.raw, req, output, trace)[0], "FAIL")

    def test_reviewed_peer_image_text_is_distinct_from_catalog_copy_and_cta(self):
        _, output, trace = self.reviewed("case_68")
        idea, = [item for item in output["creative_recommendations_json"] if item["source_id"] == "ad_95"]
        self.assertEqual(idea["reviewed_image"]["reviewed_text"], "Up to 40% off select styles")
        self.assertEqual(idea["cta_label"], "Get Directions")
        self.assertIn("No numeric target", output["rationale"])
        self.assertEqual(trace["model_calls"], [])

    def test_extended_visual_rejects_unattached_id_and_mismatched_bytes(self):
        req = self.requests["case_78"]
        for image_id, assets in (("foreign_99", {}), ("still_1", {"still_1": "wrong-hash"})):
            runtime = Mock()
            runtime.ask_structured.return_value = (
                {"image_id": image_id}, {"status": "live", "attached_assets": assets, "structured": True})
            with self.subTest(image=image_id), tempfile.TemporaryDirectory() as tmp, EvidenceStore(self.dataset) as db:
                output, trace = plan(req, db, runtime=runtime, asset_root=Path(tmp), visual_policy={"diagnostic": True})
                self.assertFalse(output["allocations_json"])
                self.assertFalse(trace["model_assessment"]["approved"])

    def test_pooled_arms_sum_cost_counts_and_guardrail_denominators(self):
        req, output, _ = self.reviewed("case_161")
        self.assertEqual(output["allocations_json"][0]["ad_variant_id"], "ad_92")
        treatment = next(m for m in output["decision_metrics_json"] if m.get("pooled_delivery_ids"))
        self.assertEqual(treatment["qualifying_outcomes"], 113)
        self.assertEqual((treatment["secondary"]["numerator"], treatment["secondary"]["denominator"]), (57, 545))
        self.assertFalse(treatment["secondary"]["meets_limit"])
        treatment["pooled_delivery_ids"][0] = "delivery_647"
        self.assertEqual(evaluate_case(self.raw, req, output)[0], "FAIL")

    def test_crop_and_unconfirmed_model_pick_do_not_use_manual_bypass(self):
        import json
        req = self.requests["case_638"]
        visual = json.loads((Path(__file__).resolve().parents[1] / "reviewed_visual.json").read_text(encoding="utf-8"))
        runtime = Mock()
        runtime.ask_structured.return_value = (
            {"image_id": "still_1"},
            {"status": "live", "attached_assets": {"still_1": "7600fc4fe0fea8f5e9af0f78dda5d892a5fd874387478fa30ee7514cf0392c15"},
             "attachment_order": ["still_1"], "provider": "Ollama (local)", "structured": True},
        )
        with tempfile.TemporaryDirectory() as tmp, EvidenceStore(self.dataset) as db:
            output, trace = plan(req, db, runtime=runtime, asset_root=Path(tmp), visual_policy=visual)
            self.assertEqual(runtime.ask_structured.call_count, 1)
            self.assertEqual(output["allocations_json"][0]["ad_variant_id"], "ad_71")
            self.assertEqual(output["allocations_json"][0]["allocation_usd"], 150)
            self.assertNotIn("manual_registry_key", trace["model_assessment"]["approved"]["delivery_2468"])
            state, failures, *_ = evaluate_case(self.raw, req, output, trace, asset_root=Path(tmp))
            self.assertEqual(state, "REVIEW", failures)
            self.assertFalse(failures)

        # Uncropped case_639 must never clear even if model returns still_1
        req_639 = self.requests["case_639"]
        runtime_639 = Mock()
        runtime_639.ask_structured.return_value = (
            {"image_id": "still_1"},
            {"status": "live", "attached_assets": {"still_1": "2ac05aa5357c7cbc24c51e39e489ca95f87fa4299b39242773f5fce6fa94cf84"},
             "attachment_order": ["still_1"], "provider": "Ollama (local)", "structured": True},
        )
        with tempfile.TemporaryDirectory() as tmp, EvidenceStore(self.dataset) as db:
            output, trace = plan(req_639, db, runtime=runtime_639, asset_root=Path(tmp), visual_policy=visual)
            self.assertEqual(runtime_639.ask_structured.call_count, 1)
            self.assertEqual(output["allocations_json"], [])
            self.assertFalse(trace["model_assessment"]["approved"])
