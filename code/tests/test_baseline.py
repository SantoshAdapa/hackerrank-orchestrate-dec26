import copy
import sys
import unittest
from pathlib import Path


CODE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CODE))

from evidence import EvidenceStore, requests_from
from evaluation.main import RawReview, evaluate_case
from planner import plan


DATASET = CODE.parent / "dataset"


class BaselineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.store = EvidenceStore(DATASET)
        cls.review = RawReview(DATASET)
        cls.requests = {r["case_id"]: r for r in requests_from(DATASET / "sample_marketing_requests.csv")}

    @classmethod
    def tearDownClass(cls):
        cls.store.connection.close()

    def intake(self, case, **changes):
        return dict(self.requests[case], **changes)

    def daily_plan(self, **changes):
        return plan(self.intake("case_01", **changes), self.store)

    def test_future_zero_is_not_current_zero(self):
        current, trace = self.daily_plan(question="Use the settled qualifying outcomes and guardrail.")
        updated, _ = self.daily_plan(as_of="2026-06-08", decision_deadline="2026-06-10",
                                     question="Use the settled qualifying outcomes and guardrail.")
        a = {m["delivery_id"]: m["secondary"] for m in current["decision_metrics_json"]}["delivery_04"]
        b = {m["delivery_id"]: m["secondary"] for m in updated["decision_metrics_json"]}["delivery_04"]
        self.assertEqual((a["value"], a["meets_limit"], a["status"]), (None, None, "pending"))
        self.assertEqual((b["value"], b["meets_limit"], b["status"]), (0, True, "confirmed"))
        self.assertNotIn("secondary-report_05", {r["report_id"] for r in trace["retrieved"]["secondary"]})

    def test_evaluator_rejects_after_cutoff_citation(self):
        req = self.intake("case_01", question="Use the settled qualifying outcomes and guardrail.")
        row, trace = plan(req, self.store)
        row["evidence_refs_json"].append({"source_id": "secondary-report_05", "detail": "Incorrect early approval."})
        state, issues, _, _, _ = evaluate_case(self.review, req, row, trace)
        self.assertEqual(state, "FAIL")
        self.assertTrue(any("secondary-report_05" in i and "after cutoff" in i for i in issues))

    def test_evaluator_rejects_wrong_denominator(self):
        req = self.intake("case_01", question="Use the settled qualifying outcomes and guardrail.")
        row, trace = plan(req, self.store)
        row["decision_metrics_json"][0]["secondary"]["denominator"] += 1
        state, issues, _, _, _ = evaluate_case(self.review, req, row, trace)
        self.assertEqual(state, "FAIL")
        self.assertTrue(any("secondary denominator" in i for i in issues))

    def test_evaluator_flags_missed_feasible_abstention(self):
        req = self.intake("case_01", question="Use independently reviewed performance for the booking.")
        row, trace = plan(req, self.store)
        row["allocations_json"] = []
        row["unallocated_budget_usd"] = 180
        trace["decision"] = row
        state, issues, _, abstained, missed = evaluate_case(self.review, req, row, trace)
        self.assertEqual(state, "FAIL")
        self.assertTrue(abstained and missed)
        self.assertTrue(any("Abstention missed a better feasible plan" in i for i in issues))

    def test_arm_record_is_checked_separately_from_decision_metrics(self):
        req = self.intake("case_01", question="Use the completed comparison and the settled results.")
        row, trace = plan(req, self.store)
        row["comparisons_json"][0]["arm_results"][0]["qualifying_outcomes"] += 1
        state, issues, _, _, _ = evaluate_case(self.review, req, row, trace)
        self.assertEqual(state, "FAIL")
        self.assertTrue(any("arm metrics" in i for i in issues))

    def test_threshold_is_inclusive(self):
        req = self.intake("case_25")
        row, _ = plan(req, self.store)
        rates = [m["secondary"] for m in row["decision_metrics_json"] if m["secondary"]["value"] == 94]
        self.assertTrue(rates)
        self.assertTrue(all(r["meets_limit"] is True for r in rates))
        tighter = dict(req, secondary_limit_pct="94.01")
        changed, _ = plan(tighter, self.store)
        rates = [m["secondary"] for m in changed["decision_metrics_json"] if m["secondary"]["value"] == 94]
        self.assertTrue(all(r["meets_limit"] is False for r in rates))

    def test_allocation_order_is_not_a_verdict_requirement(self):
        req = self.intake("case_01", question="Use independently reviewed performance for the booking.")
        row, trace = plan(req, self.store)
        alternative = copy.deepcopy(row)
        alternative["allocations_json"].reverse()
        trace["decision"] = alternative
        state, _, _, _, _ = evaluate_case(self.review, req, alternative, trace)
        self.assertEqual(state, "PASS")
