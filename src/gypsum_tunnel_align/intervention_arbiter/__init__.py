"""Deterministic intervention timing arbitration and evidence-bound rationale."""

from gypsum_tunnel_align.intervention_arbiter.api import (
    InterventionArbiter,
    adjudicate_samples,
    arbitrate_intervention,
)
from gypsum_tunnel_align.intervention_arbiter.types import (
    ACTION_MAINTAIN,
    ACTION_REDUCE_STEAM,
    ACTION_WAIT_FOR_SAMPLES,
    ArbitrationPolicy,
    ArbitrationReport,
    DECISION_INTERVENE_NOW,
    DECISION_MAINTAIN,
    DECISION_WAIT_FOR_SAMPLES,
    InterventionArbitrationReport,
    InterventionPolicy,
    ZoneArbitrationDecision,
    ZoneEvidence,
    ZoneInterventionDecision,
)

# Task-vocabulary aliases.
SteamInterventionArbiter = InterventionArbiter
InterventionReport = InterventionArbitrationReport
ArbitrationEngine = InterventionArbiter

__all__ = [
    "ACTION_MAINTAIN",
    "ACTION_REDUCE_STEAM",
    "ACTION_WAIT_FOR_SAMPLES",
    "ArbitrationEngine",
    "ArbitrationPolicy",
    "ArbitrationReport",
    "DECISION_INTERVENE_NOW",
    "DECISION_MAINTAIN",
    "DECISION_WAIT_FOR_SAMPLES",
    "InterventionArbiter",
    "InterventionArbitrationReport",
    "InterventionPolicy",
    "InterventionReport",
    "SteamInterventionArbiter",
    "ZoneArbitrationDecision",
    "ZoneEvidence",
    "ZoneInterventionDecision",
    "adjudicate_samples",
    "arbitrate_intervention",
]
