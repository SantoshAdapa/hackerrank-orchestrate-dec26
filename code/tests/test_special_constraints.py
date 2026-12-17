import sys
import unittest
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bookings import bundle_plan, shared_rollout
from evaluation.oracles import indivisible_options, overlapping_options, shared_oracle
from experiments import slots_from_quote


def option(ad, scope, rate, *, expected=12, cost=20, cap=100, market=None):
    raw_cap = {"limit_id": "fixture-approval", "max_spend_usd": cap,
               "reason": "Signed indivisible booking: total price."}
    scopes = {"scope_id": scope, "region": market, "max_spend_usd": cap, "eligible": 1}
    return {"variant": (ad, scope), "scope": scopes, "feasible": True, "authorized": True,
            "cap": Fraction(cap), "scope_cap": Fraction(cap), "weight": Fraction(rate),
            "cap_row": raw_cap, "spend": Fraction(cost), "outcomes": expected}


def to_plan(c):
    return SimpleNamespace(
        delivery={"ad_id": c["variant"][0], "ad_source": "campaign", "campaign_id": "fixture"},
        scope=c["scope"], cap_record=c["cap_row"], cap=Decimal(c["cap"].numerator)/c["cap"].denominator,
        merit=Decimal(c["weight"].numerator)/c["weight"].denominator, blockers=[],
    )


class SpecialConstraintGate(unittest.TestCase):
    def test_whole_blocks_rank_projected_total_not_efficiency(self):
        candidates = {"a": option("ad_a", "scope_1", 2, expected=20, cost=10, cap=35),
                      "b": option("ad_b", "scope_1", 1, expected=15, cost=15, cap=90)}
        quotes = indivisible_options({"objective": "max_confirmed_outcomes"}, candidates, Fraction(100))
        best = max(quotes, key=lambda x: x[1])
        self.assertEqual(best[:2], ({("ad_b", "scope_1"): Fraction(90)}, 90))
        self.assertNotIn({("ad_a", "scope_1"): Fraction(35), ("ad_b", "scope_1"): Fraction(65)},
                         [q[0] for q in quotes])

    def test_shared_optimum_can_require_replacing_the_top_ranked_placement(self):
        candidates = {"first": option("ad_a", "scope_1", 10),
                      "backup": option("ad_b", "scope_1", 9),
                      "other": option("ad_c", "scope_2", 8)}
        best, chosen = shared_oracle(candidates, Fraction(200), ({"ad_a", "ad_c"}, Fraction(100)))
        self.assertEqual(best, 1700)
        self.assertEqual(chosen, {("ad_b", "scope_1"): 100, ("ad_c", "scope_2"): 100})
        planned, left = shared_rollout([to_plan(c) for c in candidates.values()], Decimal(200),
                                       ({"ad_a", "ad_c"}, Decimal(100)))
        self.assertEqual({(a["ad_variant_id"], a["scope"]["scope_id"]): a["allocation_usd"] for a in planned}, chosen)
        self.assertEqual(left, 0)

    def test_overlapping_bundle_and_per_market_guardrail(self):
        req = {"question": "Four options below use quoted results. "
               "East first: spend $50 on ad_1 in East for 14 qualifying orders from 20 installs with 3 expected uninstalls. "
               "West first: spend $50 on ad_2 in West for 9 qualifying orders from 20 installs with 1 expected uninstall. "
               "Two-market bundle: spend $30 on East ad_1 for 11 qualifying orders and $50 on West ad_2 for 8. "
               "The bundle projects 1 uninstall from 10 East installs and 1 from 15 West installs. "
               "The bundle overlaps both standalone buys. Options cannot be prorated.",
               "campaign_id": "fixture", "secondary_limit_pct": "10"}
        candidates = {"a": option("ad_1", "scope_1", 1, market="East"),
                      "b": option("ad_2", "scope_2", 1, market="West")}
        base = max(overlapping_options(req, candidates, Fraction(100)), key=lambda x: x[1])
        self.assertEqual(base[:2], ({("ad_1", "scope_1"): 50, ("ad_2", "scope_2"): 50}, 23))
        req["question"] += " There is also a 12% uninstall cap in every funded market."
        restricted = max(overlapping_options(req, candidates, Fraction(100)), key=lambda x: x[1])
        self.assertEqual(restricted[:2], ({("ad_1", "scope_1"): 30, ("ad_2", "scope_2"): 50}, 19))
        actual, balance, _ = bundle_plan(req, [to_plan(c) for c in candidates.values()], Decimal(100))
        self.assertEqual({(a["ad_variant_id"], a["scope"]["scope_id"]): a["allocation_usd"] for a in actual},
                         restricted[0])
        self.assertEqual(balance, 20)

    def test_signed_timeline_can_miss_even_when_the_test_fits_the_budget(self):
        base = SimpleNamespace(cap_record={"limit_id": "fixture-quote"}, delivery={"ad_id": "ad_1"})
        q = {"as_of": "2026-01-27", "case_id": "fixture", "question": "Can both test arms report by January 31?"}
        terms = ("The slot is January 29. The approved media floor is $19 for each arm. The fee is $4 once. "
                 "Each arm must book 19 distinct eligible recipients, with 26 available per arm in total and "
                 "12 assigned per arm per day. Allow two days after delivery for reports.")
        result = slots_from_quote(q, base, [], Decimal(50), lambda *_: None, terms)
        self.assertEqual((result["estimated_cost_usd"], result["fits_budget"]), (42, True))
        self.assertEqual((result["delivery_days"], result["reporting_days"]), (2, 2))
        self.assertEqual((result["estimated_readout"], result["fits_deadline"]), ("2026-02-02", False))
        self.assertTrue(result["manual_review"])

    def test_historical_lag_reads_both_publication_dates(self):
        base = SimpleNamespace(cap_record=None, delivery={"ad_id": "ad_1", "delivery_date": "2026-01-15",
                                                          "delivery_id": "fixture-delivery"},
                               scope={"scope_id": "scope_1"}, count=3, rate=1,
                               outcome={"report_id": "fixture-outcome", "reported_on": "2026-01-17"},
                               audit={"report_id": "fixture-audit", "reported_on": "2026-01-19"})
        req = {"as_of": "2026-01-25", "case_id": "fixture",
               "question": "The test costs $20 per arm. Can both test arms report by January 31?"}
        value = slots_from_quote(req, base, [base], Decimal(50), lambda *_: None)
        self.assertEqual((value["delivery_days"], value["reporting_days"]), (1, 4))
        self.assertEqual(value["estimated_readout"], "2026-01-31")
        self.assertTrue(value["fits_deadline"])
