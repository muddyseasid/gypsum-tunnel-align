"""Public contracts for the steam intervention timing arbiter.

The arbiter resolves the operational dilemma described by the line: waiting for the
complete sample set may over-bake a hot zone, while cutting steam early may leave
wet boards. Every decision is deterministic, evidence-bound, and carries a human
readable ``basis`` so operators and downstream tests can audit *why* the system
intervened (or chose to wait).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


# Canonical action / decision vocabularies.
ACTION_REDUCE_STEAM = "reduce_steam"
ACTION_WAIT_FOR_SAMPLES = "wait_for_samples"
ACTION_MAINTAIN = "maintain"
ACTION_MONITOR = "monitor"

DECISION_INTERVENE_NOW = "intervene_now"
DECISION_WAIT_FOR_SAMPLES = "wait_for_samples"
DECISION_MAINTAIN = "maintain"

URGENCY_CRITICAL = "critical"
URGENCY_HIGH = "high"
URGENCY_MEDIUM = "medium"
URGENCY_LOW = "low"


@dataclass(frozen=True, slots=True)
class InterventionPolicy:
    """Thresholds governing the wait-vs-reduce-steam arbitration."""

    # A tier whose max exhaust temp is within this many degrees of the rule limit
    # is treated as an approaching over-bake condition even without a breach.
    temp_approach_margin_c: float = 3.0
    # Temperature excess (°C over the rule limit) that counts as a confirmed breach.
    hard_temp_excess_c: float = 0.0
    # Risk score at/above which the guard's own isolation threshold is reached.
    isolation_risk_threshold: float = 6.0
    # Lower risk band that triggers an early (small) protective reduction when the
    # evidence is sufficiently complete.
    elevated_risk_threshold: float = 3.0
    # Mean wetness above the rule target by at least this many percent points means
    # wet-board risk is material (cutting steam early is dangerous).
    wet_board_gap_pct: float = 1.0
    # Fraction of expected samples that must be present before an elevated but
    # non-breaching condition is allowed to trigger an early reduction.
    min_completeness_to_reduce: float = 0.75
    # Direct protective steam cut for a confirmed over-bake / isolated zone, in
    # percentage points of valve opening (negative = closing the steam valve).
    protective_step_pct: float = 2.0
    # Smaller early cut for an elevated-but-unconfirmed zone with complete evidence.
    early_reduce_step_pct: float = 0.75
    # Confidence floors used only for reporting; decisions are threshold deterministic.
    critical_confidence: float = 0.99
    high_confidence: float = 0.9
    medium_confidence: float = 0.7


@dataclass(frozen=True, slots=True)
class ZoneEvidence:
    """Minimal per-zone evidence bundle consumed by the arbiter."""

    zone_id: str
    rule_version: str
    active_count: int
    mean_wetness: float
    mean_exhaust_temp_c: float
    max_tier_temp_c: float
    temp_std: float
    raw_risk_score: float
    isolated: bool = False
    isolation_reason: str = "nominal"
    received_count: int | None = None
    expected_count: int | None = None
    completeness: float | None = None

    @classmethod
    def from_assessment(
        cls,
        assessment: Any,
        received_count: int | None = None,
        expected_count: int | None = None,
        completeness: float | None = None,
    ) -> "ZoneEvidence":
        return cls(
            zone_id=assessment.zone_id,
            rule_version=assessment.rule_version,
            active_count=int(assessment.active_count),
            mean_wetness=float(assessment.mean_wetness),
            mean_exhaust_temp_c=float(assessment.mean_exhaust_temp_c),
            max_tier_temp_c=float(assessment.max_tier_temp_c),
            temp_std=float(assessment.temp_std),
            raw_risk_score=float(assessment.raw_risk_score),
            isolated=bool(assessment.isolated),
            isolation_reason=str(assessment.isolation_reason),
            received_count=received_count,
            expected_count=expected_count,
            completeness=completeness,
        )


@dataclass(frozen=True, slots=True)
class ZoneInterventionDecision:
    """Adjudicated action for one zone with the exact evidence and rationale."""

    zone_id: str
    rule_version: str
    action: str
    decision: str
    urgency: str
    steam_delta_pct: float
    confidence: float
    completeness: float
    triggered_signals: tuple[str, ...] = ()
    basis: tuple[str, ...] = ()
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "zone_id": self.zone_id,
            "rule_version": self.rule_version,
            "action": self.action,
            "decision": self.decision,
            "urgency": self.urgency,
            "steam_delta_pct": self.steam_delta_pct,
            "confidence": self.confidence,
            "completeness": self.completeness,
            "triggered_signals": list(self.triggered_signals),
            "basis": list(self.basis),
            "evidence": dict(self.evidence),
        }


@dataclass(frozen=True, slots=True)
class InterventionArbitrationReport:
    """Tunnel-wide adjudication: intervene now, wait for samples, or maintain."""

    rule_version: str
    decision: str
    action: str
    should_reduce_steam: bool
    should_wait_for_samples: bool
    completeness: float
    received_records: int
    expected_records: int | None
    policy: dict[str, Any]
    decisions: tuple[ZoneInterventionDecision, ...]
    basis: tuple[str, ...]

    @property
    def reduce_zones(self) -> tuple[str, ...]:
        return tuple(d.zone_id for d in self.decisions if d.action == ACTION_REDUCE_STEAM)

    @property
    def wait_zones(self) -> tuple[str, ...]:
        return tuple(d.zone_id for d in self.decisions if d.action == ACTION_WAIT_FOR_SAMPLES)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_version": self.rule_version,
            "decision": self.decision,
            "action": self.action,
            "should_reduce_steam": self.should_reduce_steam,
            "should_wait_for_samples": self.should_wait_for_samples,
            "completeness": self.completeness,
            "received_records": self.received_records,
            "expected_records": self.expected_records,
            "reduce_zones": list(self.reduce_zones),
            "wait_zones": list(self.wait_zones),
            "policy": dict(self.policy),
            "decisions": [d.to_dict() for d in self.decisions],
            "basis": list(self.basis),
        }


# Convenience alias for callers that prefer the "arbitration" vocabulary.
ArbitrationReport = InterventionArbitrationReport
ZoneArbitrationDecision = ZoneInterventionDecision
ArbitrationPolicy = InterventionPolicy
