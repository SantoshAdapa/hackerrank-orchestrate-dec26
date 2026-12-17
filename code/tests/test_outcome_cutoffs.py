"""Gate on synthetic publication histories, not the worked sample answers."""

import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path


SOURCE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SOURCE / "code"))

from evaluation.main import RawReview, evaluate_case
from evidence import EvidenceStore, requests_from
from planner import plan


class OutcomeCutoffGate(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.dataset = Path(self.scratch.name)
        supplied = SOURCE / "dataset"
        for path in supplied.glob("*.sqlite"):
            shutil.copy2(path, self.dataset / path.name)
        shutil.copytree(supplied / "campaign_briefs", self.dataset / "campaign_briefs")
        self.req = dict(requests_from(supplied / "sample_marketing_requests.csv")[0],
                        question="Allocate the remaining budget using the qualifying outcome and review limit.")
        self.event = self.req["success_event"]

    def outcome(self, delivery, count, published, *, expected=None, definition=None, id="fixture-revision"):
        connection = sqlite3.connect(self.dataset / "outcome_reports.sqlite")
        with connection:
            connection.execute("INSERT INTO outcome_reports VALUES (?, ?, ?, 'outcome', ?, ?, ?, ?)",
                               (id, delivery, self.event, count, published, expected, definition))
        connection.close()

    def run_case(self, **changes):
        request = dict(self.req, **changes)
        with EvidenceStore(self.dataset) as store:
            output, trace = plan(request, store)
        return request, output, trace

    @staticmethod
    def metric(output, delivery):
        return next(m for m in output["decision_metrics_json"] if m["delivery_id"] == delivery)

    @staticmethod
    def spend(output, scope):
        return sum(a["allocation_usd"] for a in output["allocations_json"] if a["scope"]["scope_id"] == scope)

    def test_future_revision_cannot_remove_today_winner(self):
        self.outcome("delivery_03", 0, "2026-06-06")
        request, today, trace = self.run_case()
        self.assertEqual(self.metric(today, "delivery_03")["qualifying_outcomes"], 15)
        self.assertEqual(self.spend(today, "scope_29"), 110)
        self.assertNotIn("fixture-revision", {r["report_id"] for r in trace["retrieved"]["outcomes"]})
        self.assertEqual(evaluate_case(RawReview(self.dataset), request, today, trace)[0], "PASS")
        _, tomorrow, _ = self.run_case(as_of="2026-06-06")
        m = self.metric(tomorrow, "delivery_03")
        self.assertEqual((m["qualifying_outcomes"], m["primary"]["value"], m["primary"]["status"]),
                         (0, None, "unavailable"))
        self.assertEqual(self.spend(tomorrow, "scope_29"), 0)

    def test_on_cutoff_primary_update_is_inclusive_and_changes_the_booking(self):
        self.outcome("delivery_02", 15, "2026-06-06")
        _, before, _ = self.run_case(budget_usd="60")
        req, on_date, trace = self.run_case(as_of="2026-06-06", budget_usd="60")
        self.assertEqual(self.spend(before, "scope_110"), 0)
        self.assertEqual(self.spend(on_date, "scope_110"), 55)
        self.assertEqual(self.spend(on_date, "scope_29"), 5)
        self.assertEqual(evaluate_case(RawReview(self.dataset), req, on_date, trace)[0], "PASS")

    def test_pending_snapshot_does_not_inherit_older_confirmed_count(self):
        self.outcome("delivery_03", None, "2026-06-04", expected="2026-06-06", id="fixture-pending")
        self.outcome("delivery_03", 25, "2026-06-06")
        req, output, trace = self.run_case()
        m = self.metric(output, "delivery_03")
        self.assertEqual((m["qualifying_outcomes"], m["primary"]["status"]), (None, "pending"))
        self.assertEqual(self.spend(output, "scope_29"), 0)
        self.assertEqual(evaluate_case(RawReview(self.dataset), req, output, trace)[0], "PASS")

    def test_signed_cutoff_picks_neither_future_signed_nor_newer_operational(self):
        self.outcome("delivery_03", 14, "2026-06-02", definition="Signed seven-day reconciliation.",
                     id="fixture-signed")
        self.outcome("delivery_03", 39, "2026-06-04", definition="Operational dashboard extract.",
                     id="fixture-operational")
        self.outcome("delivery_03", 2, "2026-06-07", definition="Signed seven-day reconciliation.")
        req, output, trace = self.run_case(
            question="For each delivery, use the latest signed seven-day reconciliation available at cutoff.")
        self.assertEqual(self.metric(output, "delivery_03")["qualifying_outcomes"], 14)
        self.assertEqual(evaluate_case(RawReview(self.dataset), req, output, trace)[0], "PASS")
        refs = {r["source_id"] for r in output["evidence_refs_json"]}
        self.assertTrue("fixture-signed" in refs and "fixture-operational" not in refs and "fixture-revision" not in refs)

    def test_oracle_rejects_fabricated_current_use_of_future_primary_snapshot(self):
        self.outcome("delivery_02", 30, "2026-06-06")
        req, output, trace = self.run_case()
        self.metric(output, "delivery_02")["qualifying_outcomes"] = 30
        self.metric(output, "delivery_02")["primary"]["value"] = 2.4
        output["evidence_refs_json"].append({"source_id": "fixture-revision", "detail": "Not yet public."})
        state, issues, *_ = evaluate_case(RawReview(self.dataset), req, output, trace)
        self.assertEqual(state, "FAIL")
        self.assertTrue(any("fixture-revision" in x and "after cutoff" in x for x in issues))
        self.assertTrue(any("primary metric" in x for x in issues))
