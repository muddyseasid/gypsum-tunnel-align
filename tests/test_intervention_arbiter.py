"""Acceptance tests for the deterministic intervention timing arbiter.

The arbiter must resolve the trade-off between waiting for complete samples (risk
of over-bake) and cutting steam early (risk of wet boards), and must return an
explicit, evidence-bound basis for every decision.
"""

from __future__ import annotations

import json
import unittest

from gypsum_tunnel_align.cli import run_cli
from gypsum_tunnel_align.deck_board_ingest import BoardMoistureSample
from gypsum_tunnel_align.dryer_ckpt_store import DEFAULT_RULE_V1, DEFAULT_RULE_V2
from gypsum_tunnel_align.http_api import DryerHTTPDispatcher
from gypsum_tunnel_align.intervention_arbiter import (
    InterventionArbiter,
    InterventionPolicy,
    ZoneEvidence,
    adjudicate_samples,
    arbitrate_intervention,
)
from gypsum_tunnel_align.orchestrator import GypsumTunnelOrchestrator
from gypsum_tunnel_align.tunnel_tier_reduce import reduce_records_to_tiers
from gypsum_tunnel_align.deck_board_ingest import DeckBoardIngestor


def _evidence(**overrides) -> ZoneEvidence:
    base = dict(
        zone_id="ZONE-C",
        rule_version=DEFAULT_RULE_V1.rule_version,
        active_count=10,
        mean_wetness=11.6,
        mean_exhaust_temp_c=164.0,
        max_tier_temp_c=165.0,
        temp_std=1.2,
        raw_risk_score=-6.7,
        isolated=False,
        isolation_reason="nominal",
        received_count=10,
        expected_count=10,
        completeness=1.0,
    )
    base.update(overrides)
    return ZoneEvidence(**base)


class TestInterventionArbiter(unittest.TestCase):
    def setUp(self) -> None:
        self.arbiter = InterventionArbiter()

    def test_confirmed_overbake_orders_immediate_reduction_with_basis(self) -> None:
        ev = _evidence(
            zone_id="ZONE-D", active_count=1, mean_wetness=7.2,
            mean_exhaust_temp_c=173.3, max_tier_temp_c=189.5, temp_std=0.0,
            raw_risk_score=22.45, isolated=True,
            isolation_reason="tier_exhaust_temp_exceeded",
            received_count=1, expected_count=1, completeness=1.0,
        )
        decision = self.arbiter.arbitrate_zone(ev, DEFAULT_RULE_V1)
        self.assertEqual(decision.action, "reduce_steam")
        self.assertEqual(decision.decision, "intervene_now")
        self.assertEqual(decision.urgency, "critical")
        self.assertAlmostEqual(decision.steam_delta_pct, -2.0)
        joined = " ".join(decision.basis)
        self.assertIn("189.50", joined)
        self.assertIn("175.0", joined)
        self.assertIn("越限", joined)
        self.assertTrue(any("不可逆" in line or "过烧" in line for line in decision.basis))
        self.assertEqual(decision.evidence["max_temp_excess_c"], 14.5)

    def test_incomplete_wet_approaching_zone_waits_with_explicit_tradeoff(self) -> None:
        ev = _evidence(
            mean_wetness=14.3, mean_exhaust_temp_c=169.0, max_tier_temp_c=173.0,
            raw_risk_score=-0.9, active_count=1, received_count=1,
            expected_count=12, completeness=0.25,
        )
        decision = self.arbiter.arbitrate_zone(ev, DEFAULT_RULE_V1)
        self.assertEqual(decision.action, "wait_for_samples")
        self.assertEqual(decision.decision, "wait_for_samples")
        self.assertEqual(decision.steam_delta_pct, 0.0)
        joined = " ".join(decision.basis)
        # Basis must state both sides of the dilemma and the re-evaluation trigger.
        self.assertIn("等齐", joined)
        self.assertIn("湿板", joined)
        self.assertIn("173.00", joined)
        self.assertIn("75%", joined)

    def test_complete_elevated_zone_gets_small_early_reduction(self) -> None:
        ev = _evidence(
            mean_wetness=13.0, mean_exhaust_temp_c=169.0, max_tier_temp_c=172.5,
            raw_risk_score=4.2, completeness=1.0,
        )
        decision = self.arbiter.arbitrate_zone(ev, DEFAULT_RULE_V1)
        self.assertEqual(decision.action, "reduce_steam")
        self.assertEqual(decision.urgency, "high")
        self.assertAlmostEqual(decision.steam_delta_pct, -0.75)

    def test_cool_wet_zone_is_maintained_and_not_cut(self) -> None:
        ev = _evidence(
            mean_wetness=15.6, mean_exhaust_temp_c=150.0, max_tier_temp_c=151.0,
            raw_risk_score=-25.0, completeness=0.25,
        )
        decision = self.arbiter.arbitrate_zone(ev, DEFAULT_RULE_V1)
        self.assertEqual(decision.action, "maintain")
        self.assertEqual(decision.steam_delta_pct, 0.0)
        self.assertIn("湿", " ".join(decision.basis))

    def test_rule_version_changes_adjudication(self) -> None:
        ev = _evidence(
            rule_version=DEFAULT_RULE_V2.rule_version,
            mean_wetness=11.0, mean_exhaust_temp_c=170.0, max_tier_temp_c=171.5,
            raw_risk_score=2.0,
        )
        v1 = self.arbiter.arbitrate_zone(ev, DEFAULT_RULE_V1)
        v2 = self.arbiter.arbitrate_zone(ev, DEFAULT_RULE_V2)
        # 171.5 is below v1's 175 limit and outside the 3°C approach band -> maintain.
        self.assertEqual(v1.action, "maintain")
        # The same evidence breaches v2's tighter 168 limit -> critical reduction.
        self.assertEqual(v2.action, "reduce_steam")
        self.assertEqual(v2.urgency, "critical")

    def test_decision_is_deterministic_and_serializable(self) -> None:
        ev = _evidence(
            zone_id="ZONE-D", mean_wetness=7.2, max_tier_temp_c=189.5,
            isolated=True, isolation_reason="tier_exhaust_temp_exceeded",
            raw_risk_score=22.45,
        )
        d1 = self.arbiter.arbitrate_zone(ev, DEFAULT_RULE_V1).to_dict()
        d2 = self.arbiter.arbitrate_zone(ev, DEFAULT_RULE_V1).to_dict()
        self.assertEqual(json.dumps(d1, sort_keys=True, ensure_ascii=False),
                         json.dumps(d2, sort_keys=True, ensure_ascii=False))

    def test_snapshot_and_samples_entrypoints_agree(self) -> None:
        samples = [
            BoardMoistureSample("A1", "ZONE-A", 1, 100, 14.0, 152.0),
            BoardMoistureSample("D1", "ZONE-D", 4, 104, 7.2, 189.5),
        ]
        report_samples = adjudicate_samples(samples, rule=DEFAULT_RULE_V1)
        self.assertEqual(report_samples.decision, "intervene_now")
        self.assertEqual(report_samples.reduce_zones, ("ZONE-D",))
        self.assertTrue(report_samples.basis)

        records = DeckBoardIngestor().ingest(samples).records
        snap = reduce_records_to_tiers(records, DEFAULT_RULE_V1)
        report_snap = arbitrate_intervention(snap, DEFAULT_RULE_V1)
        self.assertEqual(report_snap.decision, report_samples.decision)
        self.assertEqual(report_snap.reduce_zones, report_samples.reduce_zones)

    def test_custom_policy_tightens_wait_threshold(self) -> None:
        policy = InterventionPolicy(min_completeness_to_reduce=0.9)
        arbiter = InterventionArbiter(policy)
        ev = _evidence(
            mean_wetness=14.3, max_tier_temp_c=173.0, raw_risk_score=-0.9,
            completeness=0.25,
        )
        decision = arbiter.arbitrate_zone(ev, DEFAULT_RULE_V1)
        self.assertEqual(decision.action, "wait_for_samples")
        self.assertIn("90%", " ".join(decision.basis))


class TestArbitrationWiredIntoBatchInterface(unittest.TestCase):
    def test_submit_response_carries_decision_basis_and_action(self) -> None:
        orch = GypsumTunnelOrchestrator(":memory:")
        try:
            samples = [
                BoardMoistureSample("A1", "ZONE-A", 1, 100, 14.0, 152.0),
                BoardMoistureSample("B1", "ZONE-B", 1, 101, 12.8, 160.0),
                BoardMoistureSample("D1", "ZONE-D", 4, 102, 7.2, 189.5),
            ]
            resp = orch.submit_deck_batch("arb-batch", samples)
            iv = resp["intervention"]
            self.assertEqual(iv["decision"], "intervene_now")
            self.assertEqual(iv["reduce_zones"], ["ZONE-D"])
            self.assertTrue(iv["basis"])
            self.assertEqual(iv["applied_actions"][0]["zone_id"], "ZONE-D")
            self.assertEqual(iv["applied_actions"][0]["new_opening_pct"], 53.0)
            # Healthy valve updates remain gradient-only and exclude D.
            self.assertEqual({u["zone_id"] for u in resp["valve_step"]["updates"]},
                             {"ZONE-A", "ZONE-B"})

            state = orch.get_state()
            self.assertEqual(state["intervention"]["decision"], "intervene_now")
        finally:
            orch.close()

    def test_http_intervention_routes(self) -> None:
        import json

        orch = GypsumTunnelOrchestrator(":memory:")
        disp = DryerHTTPDispatcher(orch)
        try:
            body = json.dumps({
                "batch_key": "arb-http",
                "samples": [BoardMoistureSample("D1", "ZONE-D", 4, 1, 7.2, 189.5).to_dict()],
            }).encode()
            code, _ = disp.dispatch("POST", "/api/v1/dryer/decks", body)
            self.assertEqual(code, 200)

            code, intervention = disp.dispatch("GET", "/api/v1/dryer/intervention")
            self.assertEqual(code, 200)
            self.assertEqual(intervention["decision"], "intervene_now")
            self.assertIn("ZONE-D", intervention["reduce_zones"])

            wait_body = json.dumps({
                "samples": [BoardMoistureSample("C1", "ZONE-C", 1, 2, 14.3, 173.0).to_dict()],
                "expected_sample_count": 12,
            }).encode()
            code, verdict = disp.dispatch("POST", "/api/v1/dryer/arbitrate", wait_body)
            self.assertEqual(code, 200)
            self.assertEqual(verdict["decision"], "wait_for_samples")
            self.assertIn("等齐", " ".join(verdict["basis"]))
        finally:
            orch.close()

    def test_cli_arbitrate_command(self) -> None:
        code, payload = run_cli(["arbitrate", "--seed", "11"])
        self.assertEqual(code, 0)
        assert payload is not None
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["confirmed_overbake"]["decision"], "intervene_now")
        self.assertEqual(payload["confirmed_overbake"]["reduce_zones"], ["ZONE-D"])
        self.assertEqual(payload["incomplete_wet_boards"]["decision"], "wait_for_samples")
        # Alias works too.
        code_alias, payload_alias = run_cli(["intervene", "--seed", "11"])
        self.assertEqual(code_alias, 0)
        assert payload_alias is not None
        self.assertEqual(payload_alias["confirmed_overbake"]["decision"], "intervene_now")


if __name__ == "__main__":
    unittest.main()
