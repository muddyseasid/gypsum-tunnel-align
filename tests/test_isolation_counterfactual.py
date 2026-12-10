"""Acceptance tests for over-bake isolation counterfactual alignment.

Covers the first two clauses of the task statement through the *existing batch
interface* (orchestrator + HTTP dispatcher):

* once a zone is reported over-bake and isolated, the moisture summary must not
  contain that zone and must be exactly the summary of the run that never received
  the over-bake samples;
* healthy-zone valve gradients, clipping factors and final openings must be
  bit-for-bit identical to that counterfactual run (the isolated zone's gradient
  must not participate in the shared global L2 clip);
* high baseline (1e7) mixed with empty-slot / broken-board / sentinel records and
  submitted as out-of-order split batches must reduce to exactly the whole batch.
"""

from __future__ import annotations

import unittest

from gypsum_tunnel_align.deck_board_ingest import BoardMoistureSample
from gypsum_tunnel_align.http_api import DryerHTTPDispatcher
from gypsum_tunnel_align.orchestrator import GypsumTunnelOrchestrator


def _mixed_scenario() -> list[BoardMoistureSample]:
    """Healthy A/B/C samples plus one decisively over-baked ZONE-D sample."""
    return [
        BoardMoistureSample("A1", "ZONE-A", 1, 100, 14.0, 152.0),
        BoardMoistureSample("A2", "ZONE-A", 2, 101, 13.4, 150.0),
        BoardMoistureSample("B1", "ZONE-B", 1, 102, 12.8, 160.0),
        BoardMoistureSample("C1", "ZONE-C", 2, 103, 11.6, 164.0),
        BoardMoistureSample("D-HOT", "ZONE-D", 4, 104, 7.2, 189.5),
    ]


_HEALTHY_ZONES = ("ZONE-A", "ZONE-B", "ZONE-C")


class TestIsolationCounterfactual(unittest.TestCase):
    """With-hot run must equal a fresh run without the over-bake samples."""

    def setUp(self) -> None:
        self.hot_samples = _mixed_scenario()
        self.clean_samples = [s for s in self.hot_samples if s.zone_id != "ZONE-D"]

    def test_submit_enforces_isolation_in_summary_and_valves(self) -> None:
        hot_orch = GypsumTunnelOrchestrator(":memory:")
        clean_orch = GypsumTunnelOrchestrator(":memory:")
        try:
            hot = hot_orch.submit_deck_batch("batch-hot", self.hot_samples)
            clean = clean_orch.submit_deck_batch("batch-clean", self.clean_samples)

            # The detector still reports ZONE-D as isolated with its evidence.
            self.assertEqual(hot["calcine_drift"]["isolated_zones"], ["ZONE-D"])
            # Enforcement exposes the durable active set.
            self.assertEqual(hot["isolated_zones"], ["ZONE-D"])
            self.assertEqual(hot["isolation"]["active_isolated_zones"], ["ZONE-D"])
            self.assertEqual(hot["isolation"]["newly_isolated_zones"], ["ZONE-D"])
            self.assertTrue(hot["isolation"]["persisted"])

            # Moisture summary: isolated zone gone; every remaining tier identical.
            hot_tiers = {(s["zone_id"], s["deck_level"]): s for s in hot["tiers"]["summaries"]}
            clean_tiers = {(s["zone_id"], s["deck_level"]): s for s in clean["tiers"]["summaries"]}
            self.assertEqual(set(hot_tiers), set(clean_tiers))
            self.assertNotIn(("ZONE-D", 4), hot_tiers)
            self.assertEqual(hot["tiers"]["digest"], clean["tiers"]["digest"])
            self.assertEqual(hot["isolation"]["effective_tier_digest"], clean["tiers"]["digest"])
            for key in clean_tiers:
                self.assertEqual(hot_tiers[key], clean_tiers[key], msg=f"tier mismatch at {key}")

            # Valve step: identical global clipping and identical healthy updates.
            self.assertEqual(hot["valve_step"]["global_grad_norm"], clean["valve_step"]["global_grad_norm"])
            self.assertEqual(hot["valve_step"]["clip_factor"], clean["valve_step"]["clip_factor"])
            hot_updates = {u["zone_id"]: u for u in hot["valve_step"]["updates"]}
            clean_updates = {u["zone_id"]: u for u in clean["valve_step"]["updates"]}
            self.assertEqual(set(hot_updates), set(_HEALTHY_ZONES))
            self.assertEqual(set(hot_updates), set(clean_updates))
            for zone in _HEALTHY_ZONES:
                for field in (
                    "active_count", "raw_mean_gradient", "clipped_gradient",
                    "prev_opening_pct", "new_opening_pct", "delta_opening_pct",
                ):
                    self.assertEqual(
                        hot_updates[zone][field], clean_updates[zone][field],
                        msg=f"healthy valve {zone}.{field} diverged from counterfactual",
                    )

            # Persisted valve openings for healthy zones match exactly.
            hot_openings = {z: v for z, v in hot["valve_state"]["openings_pct"].items() if z in _HEALTHY_ZONES}
            self.assertEqual(hot_openings, clean["valve_state"]["openings_pct"])

            # The isolated zone receives a separate protective cut, not a gradient
            # update coupled through the healthy L2 norm.
            self.assertIn("ZONE-D", hot["valve_state"]["openings_pct"])
            self.assertLess(hot["valve_state"]["openings_pct"]["ZONE-D"], 55.0)
            actions = hot["intervention"]["applied_actions"]
            self.assertEqual([a["zone_id"] for a in actions], ["ZONE-D"])
            self.assertEqual(actions[0]["new_opening_pct"], 53.0)
            self.assertTrue(actions[0]["basis"])

            # GET /state projects the same enforced view.
            state = hot_orch.get_state()
            state_zones = {s["zone_id"] for s in state["tiers"]["summaries"]}
            self.assertEqual(state_zones, set(_HEALTHY_ZONES))
            self.assertEqual(state["isolation"]["active_isolated_zones"], ["ZONE-D"])
        finally:
            hot_orch.close()
            clean_orch.close()

    def test_http_batch_interface_matches_counterfactual(self) -> None:
        import json

        hot_orch = GypsumTunnelOrchestrator(":memory:")
        clean_orch = GypsumTunnelOrchestrator(":memory:")
        try:
            hot_disp = DryerHTTPDispatcher(hot_orch)
            clean_disp = DryerHTTPDispatcher(clean_orch)
            hot_body = json.dumps(
                {"batch_key": "http-hot", "samples": [s.to_dict() for s in self.hot_samples]}
            ).encode()
            clean_body = json.dumps(
                {"batch_key": "http-clean", "samples": [s.to_dict() for s in self.clean_samples]}
            ).encode()
            c_hot, hot = hot_disp.dispatch("POST", "/api/v1/dryer/decks", hot_body)
            c_clean, clean = clean_disp.dispatch("POST", "/api/v1/dryer/decks", clean_body)
            self.assertEqual(c_hot, 200)
            self.assertEqual(c_clean, 200)

            hot_tiers = {(s["zone_id"], s["deck_level"]): s for s in hot["tiers"]["summaries"]}
            clean_tiers = {(s["zone_id"], s["deck_level"]): s for s in clean["tiers"]["summaries"]}
            self.assertEqual(set(hot_tiers), set(clean_tiers))
            self.assertEqual(hot["tiers"]["digest"], clean["tiers"]["digest"])

            hot_open = {
                u["zone_id"]: u["new_opening_pct"]
                for u in hot["valve_step"]["updates"]
            }
            clean_open = {
                u["zone_id"]: u["new_opening_pct"]
                for u in clean["valve_step"]["updates"]
            }
            self.assertEqual(hot_open, clean_open)

            c_state, state = hot_disp.dispatch("GET", "/api/v1/dryer/state")
            self.assertEqual(c_state, 200)
            self.assertNotIn("ZONE-D", {s["zone_id"] for s in state["tiers"]["summaries"]})
        finally:
            hot_orch.close()
            clean_orch.close()

    def test_enforce_isolation_false_keeps_raw_legacy_view(self) -> None:
        orch = GypsumTunnelOrchestrator(":memory:")
        try:
            raw = orch.submit_deck_batch("raw-hot", self.hot_samples, enforce_isolation=False)
            self.assertEqual(raw["tiers"]["digest"], raw["raw_tiers"]["digest"])
            self.assertIn("ZONE-D", {s["zone_id"] for s in raw["tiers"]["summaries"]})
            self.assertEqual(raw["isolation"]["active_isolated_zones"], [])
        finally:
            orch.close()


class TestHighBaselineOutOfOrderSplit(unittest.TestCase):
    """High baseline + masks + out-of-order split batches equal the whole batch."""

    def _build_samples(self) -> list[BoardMoistureSample]:
        baseline = 10_000_000.0
        offsets = {"ZONE-A": 12.5, "ZONE-B": 14.2, "ZONE-C": 11.6}
        temps = {"ZONE-A": 150.0, "ZONE-B": 158.0, "ZONE-C": 164.0}
        samples: list[BoardMoistureSample] = []
        idx = 0
        # Multiple samples per (zone, deck) so variance/second moments are exercised.
        for round_i in range(4):
            for zone in ("ZONE-A", "ZONE-B", "ZONE-C"):
                deck = (round_i % 3) + 1
                wet = baseline + offsets[zone] + (round_i - 2) * 0.37
                temp = temps[zone] + (round_i - 1.5) * 0.6
                samples.append(
                    BoardMoistureSample(
                        f"HB-{idx:03d}", zone, deck, 2000 + idx, wet, temp,
                        shard_id=f"shard-{idx % 3}",
                    )
                )
                idx += 1
        # Mixed dirty records that must contribute exactly zero.
        samples.extend(
            [
                BoardMoistureSample("HB-EMPTY", "ZONE-A", 1, 3000, 9999.0, 900.0, slot_mask=0),
                BoardMoistureSample("HB-BROKEN", "ZONE-B", 1, 3001, baseline - 500.0, 160.0, board_broken=True),
                BoardMoistureSample("HB-SENTINEL", "ZONE-C", 2, 3002, -999.0, 164.0),
                BoardMoistureSample("HB-INACTIVE", "ZONE-A", 2, 3003, baseline + 12.0, 150.0, slot_active=False),
            ]
        )
        return samples

    def test_shuffled_split_batches_match_whole_batch_exactly(self) -> None:
        samples = self._build_samples()

        whole_orch = GypsumTunnelOrchestrator(":memory:")
        split_orch = GypsumTunnelOrchestrator(":memory:")
        try:
            whole_resp = whole_orch.submit_deck_batch("whole-batch", samples)
            whole_state = whole_orch.get_state()

            # Six chunks, submitted in deliberately scrambled order with distinct keys.
            chunks = [samples[i::6] for i in range(6)]
            submission_order = [5, 1, 4, 0, 3, 2]
            for position, chunk_index in enumerate(submission_order):
                resp = split_orch.submit_deck_batch(f"split-{chunk_index}", chunks[chunk_index])
                # No zone may be isolated in this safe-temperature scenario.
                self.assertEqual(resp["isolated_zones"], [])

            split_state = split_orch.get_state()

            whole_tiers = sorted(whole_state["tiers"]["summaries"], key=lambda s: (s["zone_id"], s["deck_level"]))
            split_tiers = sorted(split_state["tiers"]["summaries"], key=lambda s: (s["zone_id"], s["deck_level"]))
            self.assertEqual(
                [(s["zone_id"], s["deck_level"], s["active_count"]) for s in whole_tiers],
                [(s["zone_id"], s["deck_level"], s["active_count"]) for s in split_tiers],
            )
            for w, s in zip(whole_tiers, split_tiers):
                self.assertEqual(w, s)
            self.assertEqual(whole_state["tiers"]["digest"], split_state["tiers"]["digest"])
            self.assertEqual(whole_state["checkpoint_digest"], split_state["checkpoint_digest"])
            # The masked dirty records never inflate the active count.
            self.assertEqual(whole_state["tiers"]["total_active_count"], 12)
            self.assertEqual(split_state["tiers"]["total_active_count"], 12)
        finally:
            whole_orch.close()
            split_orch.close()


if __name__ == "__main__":
    unittest.main()
