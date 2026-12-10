"""Acceptance tests for isolation retention across sampling interruption/resume.

Uses a file-backed SQLite database and a brand-new orchestrator instance to model
a process restart after a sampling interruption. The not-yet-lifted isolation must
survive, keep excluding the zone from summaries/valves, and the resume path must
stay streaming O(Z*D) with bounded peak memory and small latency.
"""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import time
import tracemalloc
import unittest

from gypsum_tunnel_align.deck_board_ingest import BoardMoistureSample, make_synthetic_deck_samples
from gypsum_tunnel_align.dryer_ckpt_store import DryerCheckpointStore
from gypsum_tunnel_align.orchestrator import GypsumTunnelOrchestrator


HOT_BATCH = [
    BoardMoistureSample("RES-A1", "ZONE-A", 1, 1000, 14.0, 152.0),
    BoardMoistureSample("RES-B1", "ZONE-B", 1, 1001, 12.8, 160.0),
    BoardMoistureSample("RES-D1", "ZONE-D", 4, 1002, 7.2, 189.5),
]

CONTINUATION = [
    BoardMoistureSample("RES-A2", "ZONE-A", 1, 2000, 13.9, 151.0),
    BoardMoistureSample("RES-B2", "ZONE-B", 1, 2001, 13.0, 159.0),
    BoardMoistureSample("RES-D2", "ZONE-D", 4, 2002, 8.1, 181.0),
]


class TestIsolationPersistenceResume(unittest.TestCase):
    def test_active_isolation_survives_orchestrator_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "tunnel.db")

            first = GypsumTunnelOrchestrator(db_path)
            try:
                resp = first.submit_deck_batch("resume-batch-1", HOT_BATCH)
                self.assertEqual(resp["isolated_zones"], ["ZONE-D"])
                self.assertEqual(
                    first.store.active_isolated_zones("v1.0-std-gypsum"), ("ZONE-D",)
                )
            finally:
                first.close()

            # The database file (plus WAL) is the durable checkpoint artifact.
            self.assertTrue(Path(db_path).exists())

            # Simulate interruption + resume with a fresh orchestrator/process state.
            resumed = GypsumTunnelOrchestrator(db_path)
            try:
                state = resumed.get_state()
                self.assertEqual(state["isolation"]["active_isolated_zones"], ["ZONE-D"])
                records = {r["zone_id"]: r for r in state["isolation"]["records"]}
                self.assertEqual(records["ZONE-D"]["status"], "active")
                self.assertEqual(records["ZONE-D"]["reason"], "tier_exhaust_temp_exceeded")
                self.assertNotIn("ZONE-D", {s["zone_id"] for s in state["tiers"]["summaries"]})
                # The advisory adjudication is recomputed from persisted checkpoints.
                self.assertEqual(state["intervention"]["decision"], "intervene_now")
                self.assertIn("ZONE-D", state["intervention"]["reduce_zones"])

                # Direct repository reopen sees the same durable isolation.
                raw_store = DryerCheckpointStore(db_path)
                try:
                    self.assertEqual(
                        raw_store.active_isolated_zones("v1.0-std-gypsum"), ("ZONE-D",)
                    )
                finally:
                    raw_store.close()

                # Continuation batch: the still-isolated ZONE-D stays excluded even
                # though new hot ZONE-D samples arrive after resume.
                cont = resumed.submit_deck_batch("resume-batch-2", CONTINUATION)
                cont_zones = {s["zone_id"] for s in cont["tiers"]["summaries"]}
                self.assertEqual(cont_zones, {"ZONE-A", "ZONE-B"})
                self.assertEqual(cont["isolated_zones"], ["ZONE-D"])
                self.assertNotIn("ZONE-D", {u["zone_id"] for u in cont["valve_step"]["updates"]})
                self.assertIn("ZONE-D", cont["valve_state"]["openings_pct"])
                self.assertLess(cont["valve_state"]["openings_pct"]["ZONE-D"], 55.0)

                # Explicit lift is the only way the zone re-enters the effective view.
                released = resumed.release_zone_isolation("ZONE-D", release_reason="line_verified")
                self.assertTrue(released["released"])
                state_after = resumed.get_state()
                self.assertEqual(state_after["isolation"]["active_isolated_zones"], [])
                self.assertIn("ZONE-D", {s["zone_id"] for s in state_after["tiers"]["summaries"]})

                # A further restart keeps the released state.
            finally:
                resumed.close()

            reopened = GypsumTunnelOrchestrator(db_path)
            try:
                state = reopened.get_state()
                self.assertEqual(state["isolation"]["active_isolated_zones"], [])
                released_records = [r for r in state["isolation"]["records"] if r["zone_id"] == "ZONE-D"]
                self.assertEqual(released_records[0]["status"], "released")
                self.assertEqual(released_records[0]["release_reason"], "line_verified")
            finally:
                reopened.close()

    def test_resume_path_keeps_bounded_memory_and_latency(self) -> None:
        """Streaming isolation enforcement must not add O(N) history or hot latency."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "perf-tunnel.db")
            orch = GypsumTunnelOrchestrator(db_path)
            try:
                tracemalloc.start()
                t_start = time.perf_counter()
                batches = 12
                for b in range(batches):
                    samples = make_synthetic_deck_samples(
                        count=40, seed=3100 + b, include_faults=True,
                        base_ts=1_700_000_000 + b * 10_000,
                    )
                    # Every other batch carries a fresh decisive over-bake sample.
                    if b % 2 == 0:
                        samples.append(
                            BoardMoistureSample(
                                f"PERF-HOT-{b}", "ZONE-D", 4,
                                1_700_000_000 + b * 10_000 + 9_000,
                                7.0, 190.0,
                            )
                        )
                    resp = orch.submit_deck_batch(f"perf-batch-{b}", samples)
                    self.assertIn("ZONE-D", resp["isolated_zones"])
                elapsed = time.perf_counter() - t_start
                _, peak_bytes = tracemalloc.get_traced_memory()
                tracemalloc.stop()

                state = orch.get_state()
                # Fixed zone/deck bucket cardinality regardless of sample count.
                self.assertLessEqual(len(state["tiers"]["summaries"]), 4 * 12)
                # Generous absolute guards for CI/containers; the design is O(Z*D).
                self.assertLess(peak_bytes, 8 * 1024 * 1024, msg=f"peak={peak_bytes}")
                self.assertLess(elapsed, 15.0, msg=f"elapsed={elapsed:.2f}s")
            finally:
                orch.close()
                for suffix in ("-wal", "-shm"):
                    p = Path(db_path + suffix)
                    if p.exists():
                        try:
                            os.remove(p)
                        except OSError:
                            pass


if __name__ == "__main__":
    unittest.main()
