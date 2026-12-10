"""End-to-end orchestrator propagating active rule versions across all drying tunnel modules.

The orchestrator is the single batch-interface coordination point. When the drift
guard reports an over-calcination zone from a submitted batch, the zone is:

1. recorded in the durable ``zone_isolations`` table (survives sampling
   interruption / process resume until explicitly released);
2. excluded from the *effective* moisture summary so ``tiers`` is exactly the
   reduction that would have resulted if the over-bake samples had never arrived;
3. excluded from steam-gradient accumulation and the shared global L2 clip, so
   healthy-zone valve positions are byte-for-byte the counterfactual run without
   the over-bake samples;
4. handed to the ``InterventionArbiter``, which decides whether to cut steam now
   or wait for the remaining samples and records the evidence-bound rationale.

The raw committed ledger (``deck_commits`` / ``tier_checkpoints``) is never
rewritten: isolation is an enforced effective view plus a durable lifecycle
registry, preserving exact idempotent commit and precise retraction invariants.
"""

from __future__ import annotations

from typing import Any, Sequence

from gypsum_tunnel_align.board_batch_replay.api import verify_five_mode_parity
from gypsum_tunnel_align.calcine_drift_guard.api import CalcineDriftGuard
from gypsum_tunnel_align.core_wetness_align.api import CoreWetnessAligner
from gypsum_tunnel_align.deck_board_ingest.api import DeckBoardIngestor, make_synthetic_deck_samples
from gypsum_tunnel_align.deck_board_ingest.types import BoardMoistureSample, IngestPolicy
from gypsum_tunnel_align.dryer_ckpt_store.api import DryerCheckpointStore
from gypsum_tunnel_align.dryer_ckpt_store.types import DryerRuleVersion
from gypsum_tunnel_align.intervention_arbiter.api import InterventionArbiter, adjudicate_samples
from gypsum_tunnel_align.intervention_arbiter.types import InterventionPolicy, InterventionArbitrationReport
from gypsum_tunnel_align.steam_valve_step.api import SteamValveController
from gypsum_tunnel_align.tunnel_tier_reduce.api import (
    accumulator_from_checkpoint,
    accumulator_to_delta,
    filter_snapshot_zones,
    merge_tier_maps,
    reduce_records_to_tiers,
)
from gypsum_tunnel_align.tunnel_tier_reduce.types import TierReductionSnapshot


class GypsumTunnelOrchestrator:
    """Coordinates ingestion, alignment, fixed-point tier reduction, valve control, drift guard, and intervention arbitration."""

    def __init__(self, db_path: str = ":memory:") -> None:
        self._store = DryerCheckpointStore(db_path=db_path)
        self._ingestor = DeckBoardIngestor()
        self._aligner = CoreWetnessAligner()
        self._drift_guard = CalcineDriftGuard()
        self._arbiter = InterventionArbiter()
        self._valve_controller = SteamValveController(self._store.get_active_rule())
        self._last_watermark_ts: int | None = None
        self._last_quarantined_count: int = 0
        self._last_intervention: InterventionArbitrationReport | None = None
        self._last_applied_actions: list[dict[str, Any]] = []

    def close(self) -> None:
        self._store.close()

    @property
    def store(self) -> DryerCheckpointStore:
        return self._store

    @property
    def arbiter(self) -> InterventionArbiter:
        return self._arbiter

    def _hydrate_snapshot(self, rule_version: str) -> TierReductionSnapshot:
        rows = self._store.load_tier_checkpoints(rule_version)
        acc_map = {(r.zone_id, r.deck_level): accumulator_from_checkpoint(r) for r in rows if r.active_count > 0}
        return merge_tier_maps([acc_map], rule_version)

    def _rule_by_version(self, rule_version: str | None) -> tuple[DryerRuleVersion, DryerRuleVersion]:
        active = self._store.get_active_rule()
        if self._valve_controller.rule.rule_version != active.rule_version:
            self._valve_controller.switch_rule(active)
        if rule_version is None or rule_version == active.rule_version:
            return (active, active)
        target = next((r for r in self._store.list_rule_versions() if r.rule_version == rule_version), active)
        return (active, target)

    def _isolation_block(
        self,
        rule_version: str,
        enforced_zones: Sequence[str],
        newly_isolated: Sequence[str],
        effective_snap: TierReductionSnapshot,
        enforce: bool = True,
    ) -> dict[str, Any]:
        records = self._store.list_zone_isolations(rule_version=rule_version)
        active_records = [r for r in records if r.status == "active"]
        return {
            "rule_version": rule_version,
            "enforced": bool(enforce),
            "persisted": True,
            "active_isolated_zones": sorted(enforced_zones) if enforce else [],
            "newly_isolated_zones": sorted(newly_isolated),
            "released_zones": [r.zone_id for r in records if r.status == "released"],
            "effective_tier_digest": effective_snap.digest,
            "records": [r.to_dict() for r in records],
            "active_record_count": len(active_records),
        }

    def _persist_batch_isolations(
        self,
        rule: DryerRuleVersion,
        batch_key: str,
        detected_zones: Sequence[str],
        batch_drift: Any,
    ) -> tuple[set[str], list[str]]:
        """Upsert batch-detected isolations and return (active enforced set, newly set)."""
        previously_active = set(self._store.active_isolated_zones(rule.rule_version))
        assessments = {a.zone_id: a for a in getattr(batch_drift, "assessments", ())}
        newly: list[str] = []
        for zone_id in sorted(set(detected_zones)):
            assessment = assessments.get(zone_id)
            detail: dict[str, Any] = {}
            reason = "calcine_risk_detected"
            if assessment is not None:
                reason = assessment.isolation_reason
                detail = {
                    "active_count": assessment.active_count,
                    "mean_wetness": assessment.mean_wetness,
                    "mean_exhaust_temp_c": assessment.mean_exhaust_temp_c,
                    "max_tier_temp_c": assessment.max_tier_temp_c,
                    "temp_std": assessment.temp_std,
                    "raw_risk_score": assessment.raw_risk_score,
                    "rule_version": rule.rule_version,
                }
            was_active_before = zone_id in previously_active
            self._store.upsert_zone_isolation(
                rule.rule_version, zone_id, reason, detail=detail, batch_key=batch_key
            )
            if not was_active_before:
                newly.append(zone_id)
        active_now = set(self._store.active_isolated_zones(rule.rule_version))
        return active_now, sorted(newly)

    def _apply_intervention(
        self,
        report: InterventionArbitrationReport,
        apply_control: bool,
    ) -> dict[str, Any]:
        """Optionally translate reduce decisions into clamped controller actions."""
        applied: list[dict[str, Any]] = []
        if apply_control:
            for decision in report.decisions:
                if decision.action != "reduce_steam":
                    continue
                action = self._valve_controller.apply_protective_action(
                    decision.zone_id,
                    decision.steam_delta_pct,
                    action=decision.action,
                    urgency=decision.urgency,
                    reason=decision.triggered_signals[0] if decision.triggered_signals else report.decision,
                    basis=decision.basis,
                )
                applied.append(action.to_dict())
        self._last_intervention = report
        self._last_applied_actions = applied
        payload = report.to_dict()
        payload["applied_actions"] = applied
        payload["protective_valve_actions"] = applied
        return payload

    def submit_deck_batch(
        self, batch_key: str, samples: Sequence[BoardMoistureSample],
        watermark_ts: int | None = None, expected_lock_epoch: int | None = None,
        apply_valve_step: bool = True,
        expected_sample_count: int | None = None,
        enforce_isolation: bool = True,
        intervention_policy: InterventionPolicy | None = None,
    ) -> dict[str, Any]:
        """Ingest, align, reduce, persist, enforce isolation, step valves, and arbitrate intervention."""
        active_rule, _ = self._rule_by_version(None)
        if intervention_policy is not None:
            self._arbiter = InterventionArbiter(intervention_policy)
        ingest_report = self._ingestor.ingest(samples, policy=IngestPolicy(watermark_ts=watermark_ts))
        self._last_watermark_ts = watermark_ts
        self._last_quarantined_count = len(ingest_report.quarantined_future_ids)

        align_result = self._aligner.align(ingest_report.records, active_rule)

        # Raw batch reduction is the evidence used for same-batch isolation timing.
        raw_batch_snap = reduce_records_to_tiers(ingest_report.records, active_rule)
        batch_drift = self._drift_guard.evaluate(raw_batch_snap, active_rule)

        # Commit the exact raw deltas to the audit ledger/checkpoints first.
        deltas = [accumulator_to_delta(acc) for _, acc in sorted(raw_batch_snap.accumulators.items())]
        commit = self._store.commit_tier_deltas(
            batch_key, active_rule.rule_version, deltas, ingest_report.digest, expected_lock_epoch
        )

        # Cumulative raw view drives the operational drift dashboard.
        raw_full_snap = self._hydrate_snapshot(active_rule.rule_version)
        drift_report = self._drift_guard.evaluate(raw_full_snap, active_rule)

        # Durable, sticky isolation lifecycle (restored automatically on resume).
        if enforce_isolation and not commit.idempotent_replay:
            isolated_registry, newly_isolated = self._persist_batch_isolations(
                active_rule, batch_key, batch_drift.isolated_zones, batch_drift
            )
        else:
            isolated_registry = set(self._store.active_isolated_zones(active_rule.rule_version)) if enforce_isolation else set()
            newly_isolated = []
        enforced_zones = sorted(isolated_registry) if enforce_isolation else []
        iso_set = set(enforced_zones)

        # Counterfactual-effective batch reduction: isolated zones contribute exactly
        # zero, so the valve gradient/clip sees precisely the healthy samples.
        effective_records = tuple(r for r in ingest_report.records if r.zone_id not in iso_set)
        effective_batch_snap = reduce_records_to_tiers(effective_records, active_rule)

        valve_step_dict: dict[str, Any] | None = None
        if not commit.idempotent_replay:
            self._valve_controller.accumulate_snapshot(effective_batch_snap)
            if apply_valve_step:
                valve_step_dict = self._valve_controller.apply_step().to_dict()

        effective_full_snap = (
            filter_snapshot_zones(raw_full_snap, iso_set, active_rule.rule_version)
            if enforce_isolation else raw_full_snap
        )

        intervention_report = self._arbiter.arbitrate_snapshot(
            raw_full_snap,
            active_rule,
            drift_report,
            expected_records=expected_sample_count,
        )
        intervention_dict = self._apply_intervention(
            intervention_report, apply_control=bool(apply_valve_step and not commit.idempotent_replay)
        )

        isolation_block = self._isolation_block(
            active_rule.rule_version, enforced_zones, newly_isolated, effective_full_snap, enforce_isolation
        )

        return {
            "active_rule_version": active_rule.rule_version,
            "lock_epoch": commit.lock_epoch,
            "commit": commit.to_dict(),
            "ingest": ingest_report.to_dict(),
            "alignment": {
                "rule_version": align_result.rule_version,
                "zero_variance_zones": list(align_result.zero_variance_zones),
                "empty_zones": list(align_result.empty_zones),
            },
            "tiers": effective_full_snap.to_dict(),
            "raw_tiers": raw_full_snap.to_dict(),
            "isolated_zones": enforced_zones,
            "isolation": isolation_block,
            "zone_isolation": isolation_block,
            "valve_step": valve_step_dict,
            "valve_state": self._valve_controller.current_state().to_dict(),
            "calcine_drift": drift_report.to_dict(),
            "intervention": intervention_dict,
            "arbitration": intervention_dict,
            "intervention_decision": intervention_report.decision,
            "checkpoint_digest": commit.checkpoint_digest,
        }

    def retract_deck_batch(self, batch_key: str, rule_version: str | None = None) -> dict[str, Any]:
        """Retract a previously committed late-arriving batch with exact integer subtraction."""
        _, target_rule = self._rule_by_version(rule_version)
        outcome = self._store.retract_commit(batch_key, target_rule.rule_version)
        raw_full_snap = self._hydrate_snapshot(target_rule.rule_version)
        drift_report = self._drift_guard.evaluate(raw_full_snap, target_rule)
        iso_set = set(self._store.active_isolated_zones(target_rule.rule_version))
        effective_full_snap = filter_snapshot_zones(raw_full_snap, iso_set, target_rule.rule_version)
        intervention_report = self._arbiter.arbitrate_snapshot(
            raw_full_snap, target_rule, drift_report
        )
        intervention_dict = self._apply_intervention(intervention_report, apply_control=False)
        isolation_block = self._isolation_block(
            target_rule.rule_version, sorted(iso_set), (), effective_full_snap, True
        )
        return {
            "retract": outcome.to_dict(),
            "tiers": effective_full_snap.to_dict(),
            "raw_tiers": raw_full_snap.to_dict(),
            "isolated_zones": sorted(iso_set),
            "isolation": isolation_block,
            "zone_isolation": isolation_block,
            "calcine_drift": drift_report.to_dict(),
            "intervention": intervention_dict,
            "arbitration": intervention_dict,
            "checkpoint_digest": outcome.checkpoint_digest,
        }

    def rollback_rule_version(self, target_version: str, expected_lock_epoch: int | None = None) -> dict[str, Any]:
        """Switch or roll back active dryer rule version and isolate stale accumulators."""
        new_rule = self._store.switch_active_rule(target_version, expected_lock_epoch)
        valve_state = self._valve_controller.switch_rule(new_rule)
        raw_full_snap = self._hydrate_snapshot(new_rule.rule_version)
        drift_report = self._drift_guard.evaluate(raw_full_snap, new_rule)
        iso_set = set(self._store.active_isolated_zones(new_rule.rule_version))
        effective_full_snap = filter_snapshot_zones(raw_full_snap, iso_set, new_rule.rule_version)
        intervention_report = self._arbiter.arbitrate_snapshot(raw_full_snap, new_rule, drift_report)
        intervention_dict = self._apply_intervention(intervention_report, apply_control=False)
        isolation_block = self._isolation_block(
            new_rule.rule_version, sorted(iso_set), (), effective_full_snap, True
        )
        return {
            "active_rule": new_rule.to_dict(),
            "valve_state": valve_state.to_dict(),
            "tiers": effective_full_snap.to_dict(),
            "raw_tiers": raw_full_snap.to_dict(),
            "isolated_zones": sorted(iso_set),
            "isolation": isolation_block,
            "zone_isolation": isolation_block,
            "calcine_drift": drift_report.to_dict(),
            "intervention": intervention_dict,
            "arbitration": intervention_dict,
            "checkpoint_digest": self._store.version_digest(new_rule.rule_version),
        }

    def get_state(self, rule_version: str | None = None) -> dict[str, Any]:
        """Query current active rule, effective tier checkpoints, valve openings, drift, isolation, and arbitration."""
        active_rule, target_rule = self._rule_by_version(rule_version)
        raw_snap = self._hydrate_snapshot(target_rule.rule_version)
        drift = self._drift_guard.evaluate(raw_snap, target_rule)
        iso_set = set(self._store.active_isolated_zones(target_rule.rule_version))
        snap = filter_snapshot_zones(raw_snap, iso_set, target_rule.rule_version)
        intervention_report = self._arbiter.arbitrate_snapshot(raw_snap, target_rule, drift)
        intervention = intervention_report.to_dict()
        intervention["applied_actions"] = list(self._last_applied_actions) if target_rule.rule_version == active_rule.rule_version else []
        intervention["protective_valve_actions"] = intervention["applied_actions"]
        commits = self._store.list_commits(target_rule.rule_version)
        isolation_block = self._isolation_block(
            target_rule.rule_version, sorted(iso_set), (), snap, True
        )
        return {
            "active_rule_version": active_rule.rule_version,
            "queried_rule_version": target_rule.rule_version,
            "rule": target_rule.to_dict(),
            "available_rules": [r.rule_version for r in self._store.list_rule_versions()],
            "commit_count": len(commits),
            "active_commit_count": sum(1 for c in commits if not c["retracted"]),
            "checkpoint_digest": self._store.version_digest(target_rule.rule_version),
            "last_watermark_ts": self._last_watermark_ts,
            "last_quarantined_count": self._last_quarantined_count,
            "tiers": snap.to_dict(),
            "raw_tiers": raw_snap.to_dict(),
            "isolated_zones": sorted(iso_set),
            "isolation": isolation_block,
            "zone_isolation": isolation_block,
            "valve_state": self._valve_controller.current_state().to_dict(),
            "calcine_drift": drift.to_dict(),
            "intervention": intervention,
            "arbitration": intervention,
            "intervention_decision": intervention["decision"],
        }

    def list_isolations(self, rule_version: str | None = None) -> list[dict[str, Any]]:
        """List durable zone isolation records (optionally scoped to a rule)."""
        return [r.to_dict() for r in self._store.list_zone_isolations(rule_version=rule_version)]

    def release_zone_isolation(
        self, zone_id: str, rule_version: str | None = None,
        release_reason: str = "operator_release", *, reason: str | None = None,
    ) -> dict[str, Any]:
        """Lift a persistent zone isolation; the zone re-enters the effective summary."""
        _, target_rule = self._rule_by_version(rule_version)
        effective_reason = reason if reason is not None else release_reason
        record = self._store.release_zone_isolation(
            target_rule.rule_version, zone_id, release_reason=effective_reason
        )
        if record is None:
            raise KeyError(f"No isolation record for zone={zone_id}, rule={target_rule.rule_version}")
        return {"released": True, "isolation": record.to_dict(), "rule_version": target_rule.rule_version}

    def arbitrate_samples(
        self,
        samples: Sequence[BoardMoistureSample],
        rule_version: str | None = None,
        *,
        watermark_ts: int | None = None,
        expected_sample_count: int | None = None,
        policy: InterventionPolicy | None = None,
    ) -> dict[str, Any]:
        """Adjudicate wait-vs-intervene for raw samples without committing anything."""
        _, target_rule = self._rule_by_version(rule_version)
        report = adjudicate_samples(
            samples,
            rule=target_rule,
            policy=policy or self._arbiter.policy,
            watermark_ts=watermark_ts,
            expected_records=expected_sample_count,
        )
        return report.to_dict()

    def reconcile(self, rule_version: str | None = None) -> dict[str, Any]:
        """Reconcile persisted commits against materialized tier checkpoints and parity check."""
        _, target_rule = self._rule_by_version(rule_version)
        commits = self._store.list_commits(target_rule.rule_version)
        expected_active = sum(int(c["record_count"]) for c in commits if not bool(c["retracted"]))
        snap = self._hydrate_snapshot(target_rule.rule_version)
        probe = make_synthetic_deck_samples(count=24, seed=9909, include_faults=True)
        parity = verify_five_mode_parity(probe, target_rule, 4, 9909, 1_700_000_000 + 24 * 5)
        iso_set = set(self._store.active_isolated_zones(target_rule.rule_version))
        effective_snap = filter_snapshot_zones(snap, iso_set, target_rule.rule_version)
        return {
            "rule_version": target_rule.rule_version,
            "counts_reconciled": snap.total_active_count == expected_active,
            "expected_active_records": expected_active,
            "checkpoint_active_records": snap.total_active_count,
            "effective_active_records": effective_snap.total_active_count,
            "active_isolated_zones": sorted(iso_set),
            "checkpoint_digest": self._store.version_digest(target_rule.rule_version),
            "snapshot_digest": snap.digest,
            "effective_snapshot_digest": effective_snap.digest,
            "commit_ledger": commits,
            "parity_probe": parity.to_dict(),
        }

    def run_demo(self, seed: int = 9909) -> dict[str, Any]:
        """Execute a realistic end-to-end fiber-gypsum drying tunnel demonstration."""
        base_ts = 1_700_000_000
        samples = make_synthetic_deck_samples(count=48, seed=seed, include_faults=True, base_ts=base_ts)
        samples.append(
            BoardMoistureSample(
                f"BRD-{seed}-HOT01", "ZONE-D", 4, base_ts + 200, 7.2, 189.5, 452.0, shard_id="shard-2", batch_key=f"demo-{seed}"
            )
        )
        watermark_ts = base_ts + 48 * 5
        submission = self.submit_deck_batch(f"demo-{seed}", samples, watermark_ts=watermark_ts, apply_valve_step=True)
        active_rule = self._store.get_active_rule()
        parity = verify_five_mode_parity(samples, active_rule, 5, seed, watermark_ts)
        return {
            "status": "ok",
            "active_rule_version": active_rule.rule_version,
            "watermark_ts": watermark_ts,
            "quarantined_count": submission["ingest"]["quarantined_future_count"],
            "masked_count": submission["ingest"]["masked_count"],
            "active_count": submission["ingest"]["active_count"],
            "isolated_zones": submission["calcine_drift"]["isolated_zones"],
            "enforced_isolated_zones": submission["isolated_zones"],
            "isolation": submission["isolation"],
            "intervention": submission["intervention"],
            "batch_parity_max_delta": max(parity.max_tier_abs_delta, parity.max_valve_abs_delta, parity.padded_isolation_delta),
            "five_mode_parity_passed": parity.passed,
            "checkpoint_digest": submission["checkpoint_digest"],
            "valve_step": submission["valve_step"],
            "calcine_drift": submission["calcine_drift"],
        }

    def run_intervention_demo(self, seed: int = 9909) -> dict[str, Any]:
        """Demonstrate the wait-vs-reduce arbitration on two deterministic trade-off cases."""
        base_ts = 1_700_000_000 + seed
        confirmed_samples = [
            BoardMoistureSample("IV-A1", "ZONE-A", 1, base_ts + 1, 14.0, 152.0),
            BoardMoistureSample("IV-B1", "ZONE-B", 1, base_ts + 2, 12.8, 160.0),
            BoardMoistureSample("IV-C1", "ZONE-C", 2, base_ts + 3, 11.6, 164.0),
            BoardMoistureSample("IV-DHOT", "ZONE-D", 4, base_ts + 4, 7.2, 189.5),
        ]
        confirmed = self.submit_deck_batch(
            f"intervention-confirmed-{seed}", confirmed_samples, apply_valve_step=True
        )

        # Incomplete evidence + still-wet zone with temperatures approaching the
        # limit: the arbiter must choose to wait rather than cut steam early.
        wet_partial = [
            BoardMoistureSample("IW-A1", "ZONE-A", 1, base_ts + 10, 15.6, 150.0),
            BoardMoistureSample("IW-B1", "ZONE-B", 1, base_ts + 11, 15.1, 160.0),
            BoardMoistureSample("IW-C1", "ZONE-C", 1, base_ts + 12, 14.3, 173.0),
        ]
        waiting = self.arbitrate_samples(
            wet_partial, expected_sample_count=12
        )
        return {
            "status": "ok",
            "seed": seed,
            "confirmed_overbake": {
                "decision": confirmed["intervention"]["decision"],
                "reduce_zones": confirmed["intervention"]["reduce_zones"],
                "basis": confirmed["intervention"]["basis"],
                "applied_actions": confirmed["intervention"]["applied_actions"],
                "healthy_valve_openings": {
                    z: v for z, v in confirmed["valve_state"]["openings_pct"].items()
                    if z not in confirmed["isolated_zones"]
                },
                "effective_tier_digest": confirmed["isolation"]["effective_tier_digest"],
            },
            "incomplete_wet_boards": {
                "decision": waiting["decision"],
                "wait_zones": waiting["wait_zones"],
                "completeness": waiting["completeness"],
                "basis": waiting["basis"],
                "zone_decisions": waiting["decisions"],
            },
        }
