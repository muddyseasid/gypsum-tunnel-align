"""Deterministic intervention timing arbitration for the steam drying tunnel.

The arbiter consumes per-zone thermal/wetness evidence (typically the
``CalcineDriftReport`` assessments over the current effective or raw snapshot) and
decides one of three actions per zone:

* ``reduce_steam``        — over-bake evidence is already decisive; cut steam now;
* ``wait_for_samples``    — evidence is incomplete and wet-board risk dominates;
* ``maintain``            — no protective action; the gradient controller keeps
                            regulating valves from active samples.

The tunnel-level decision is ``intervene_now`` when any zone needs a reduction,
otherwise ``wait_for_samples`` when any zone is waiting, else ``maintain``.
Every decision carries explicit basis lines quoting the measured values against
the active rule thresholds, so the system can explain *when* and *why* it acted.
"""

from __future__ import annotations

from typing import Any, Sequence

from gypsum_tunnel_align.calcine_drift_guard.api import CalcineDriftGuard, evaluate_calcine_drift
from gypsum_tunnel_align.deck_board_ingest.api import DeckBoardIngestor
from gypsum_tunnel_align.deck_board_ingest.types import BoardMoistureSample, IngestPolicy
from gypsum_tunnel_align.dryer_ckpt_store.types import DryerRuleVersion
from gypsum_tunnel_align.intervention_arbiter.types import (
    ACTION_MAINTAIN,
    ACTION_REDUCE_STEAM,
    ACTION_WAIT_FOR_SAMPLES,
    DECISION_INTERVENE_NOW,
    DECISION_MAINTAIN,
    DECISION_WAIT_FOR_SAMPLES,
    URGENCY_CRITICAL,
    URGENCY_HIGH,
    URGENCY_LOW,
    URGENCY_MEDIUM,
    InterventionArbitrationReport,
    InterventionPolicy,
    ZoneEvidence,
    ZoneInterventionDecision,
)
from gypsum_tunnel_align.tunnel_tier_reduce.api import reduce_records_to_tiers
from gypsum_tunnel_align.calcine_drift_guard.types import CalcineDriftReport
from gypsum_tunnel_align.tunnel_tier_reduce.types import TierReductionSnapshot


class InterventionArbiter:
    """Pure, deterministic wait-vs-intervene adjudicator with auditable basis."""

    def __init__(self, policy: InterventionPolicy | None = None) -> None:
        self._policy = policy or InterventionPolicy()

    @property
    def policy(self) -> InterventionPolicy:
        return self._policy

    def _completeness(self, evidence: ZoneEvidence) -> float:
        if evidence.completeness is not None:
            return max(0.0, min(1.0, float(evidence.completeness)))
        if evidence.expected_count and int(evidence.expected_count) > 0 and evidence.received_count is not None:
            return max(0.0, min(1.0, int(evidence.received_count) / int(evidence.expected_count)))
        # No completion expectation supplied: the available evidence is treated as
        # complete for this adjudication (callers can pass expected counts to model
        # the "samples still arriving" dilemma).
        return 1.0

    def arbitrate_zone(
        self,
        evidence: ZoneEvidence,
        rule: DryerRuleVersion,
    ) -> ZoneInterventionDecision:
        """Adjudicate a single zone from its evidence bundle."""
        p = self._policy
        completeness = self._completeness(evidence)
        temp_limit = float(rule.max_exhaust_temp_c)
        target_wet = float(rule.target_wetness_pct)

        max_excess = float(evidence.max_tier_temp_c) - temp_limit
        mean_excess = float(evidence.mean_exhaust_temp_c) - temp_limit
        wet_gap = float(evidence.mean_wetness) - target_wet
        over_dry_deficit = max(0.0, target_wet - float(evidence.mean_wetness))

        hard_breach = bool(
            evidence.isolated
            or max_excess > p.hard_temp_excess_c
            or mean_excess > p.hard_temp_excess_c
        )
        approaching = max_excess >= -abs(p.temp_approach_margin_c)
        risk_high = float(evidence.raw_risk_score) >= p.isolation_risk_threshold
        risk_elevated = float(evidence.raw_risk_score) >= p.elevated_risk_threshold
        wet_concern = wet_gap >= p.wet_board_gap_pct
        incomplete = completeness < p.min_completeness_to_reduce

        signals: list[str] = []
        basis: list[str] = []
        evidence_dict = {
            "mean_wetness_pct": round(float(evidence.mean_wetness), 6),
            "target_wetness_pct": target_wet,
            "wetness_gap_pct": round(wet_gap, 6),
            "over_dry_deficit_pct": round(over_dry_deficit, 6),
            "mean_exhaust_temp_c": round(float(evidence.mean_exhaust_temp_c), 4),
            "max_tier_temp_c": round(float(evidence.max_tier_temp_c), 4),
            "temp_limit_c": temp_limit,
            "max_temp_excess_c": round(max_excess, 4),
            "mean_temp_excess_c": round(mean_excess, 4),
            "temp_std_c": round(float(evidence.temp_std), 4),
            "raw_risk_score": round(float(evidence.raw_risk_score), 6),
            "risk_threshold": p.isolation_risk_threshold,
            "isolated": bool(evidence.isolated),
            "isolation_reason": evidence.isolation_reason,
            "completeness": round(completeness, 6),
            "received_count": evidence.received_count,
            "expected_count": evidence.expected_count,
        }

        if hard_breach:
            temp_breached = max_excess > p.hard_temp_excess_c or mean_excess > p.hard_temp_excess_c
            if evidence.isolated and not temp_breached:
                signals.append(f"zone_isolated:{evidence.isolation_reason}")
                basis.append(
                    f"{evidence.zone_id} 已被过烧漂移守卫隔离（原因 {evidence.isolation_reason}）："
                    f"综合过烧风险分 {evidence.raw_risk_score:.2f} 达到隔离阈值 "
                    f"{p.isolation_risk_threshold:.1f}；最高层排温 {evidence.max_tier_temp_c:.2f}°C、"
                    f"均值 {evidence.mean_exhaust_temp_c:.2f}°C（规则 {rule.rule_version} 温度上限 "
                    f"{temp_limit:.1f}°C），湿份 {evidence.mean_wetness:.2f}%（目标 {target_wet:.1f}%）。"
                )
            elif evidence.isolated:
                signals.append(f"zone_isolated:{evidence.isolation_reason}")
                basis.append(
                    f"{evidence.zone_id} 已被过烧漂移守卫隔离（原因 {evidence.isolation_reason}）："
                    f"最高层排湿风温 {evidence.max_tier_temp_c:.2f}°C，规则 {rule.rule_version} 上限 "
                    f"{temp_limit:.1f}°C，越限 {max_excess:+.2f}°C；风险分 "
                    f"{evidence.raw_risk_score:.2f}（隔离阈值 {p.isolation_risk_threshold:.1f}）。"
                )
            else:
                signals.append("temperature_limit_breach")
                basis.append(
                    f"{evidence.zone_id} 排温越限：最高层 {evidence.max_tier_temp_c:.2f}°C / 均值 "
                    f"{evidence.mean_exhaust_temp_c:.2f}°C，均高于规则上限 {temp_limit:.1f}°C"
                    f"（最高越限 {max_excess:+.2f}°C），过烧证据已确凿。"
                )
            basis.append(
                "过烧（板面煅烧）损伤不可逆，而继续等齐剩余样本只会推迟干预；"
                "依据当前已到样本的温度与风险证据，裁决立即对该温区执行保护性降汽。"
            )
            if incomplete:
                basis.append(
                    f"当前样本完整度仅 {completeness:.0%}"
                    f"（{evidence.received_count if evidence.received_count is not None else evidence.active_count}/"
                    f"{evidence.expected_count if evidence.expected_count is not None else '?'}），"
                    "但温度越限属于已确认的过烧信号，其风险优先于提前降汽可能导致的湿板风险。"
                )
            return ZoneInterventionDecision(
                zone_id=evidence.zone_id,
                rule_version=rule.rule_version,
                action=ACTION_REDUCE_STEAM,
                decision=DECISION_INTERVENE_NOW,
                urgency=URGENCY_CRITICAL,
                steam_delta_pct=-abs(p.protective_step_pct),
                confidence=p.critical_confidence,
                completeness=completeness,
                triggered_signals=tuple(signals),
                basis=tuple(basis),
                evidence=evidence_dict,
            )

        if risk_high or approaching or risk_elevated:
            if incomplete and wet_concern:
                signals.append("elevated_overbake_risk")
                signals.append("incomplete_evidence")
                signals.append("wet_board_risk")
                basis.append(
                    f"{evidence.zone_id} 出现过烧苗头：最高层排温 {evidence.max_tier_temp_c:.2f}°C，"
                    f"距上限 {temp_limit:.1f}°C 仅剩 {-max_excess:.2f}°C；风险分 "
                    f"{evidence.raw_risk_score:.2f}（升高阈值 {p.elevated_risk_threshold:.1f}）。"
                )
                basis.append(
                    f"但样本完整度只有 {completeness:.0%}（低于提前干预门槛 "
                    f"{p.min_completeness_to_reduce:.0%}），且平均干基湿份 "
                    f"{evidence.mean_wetness:.2f}% 高于目标锚点 {target_wet:.1f}%"
                    f"（+{wet_gap:.2f} 个百分点），此时提前降汽可能把湿板留在烘道内。"
                )
                basis.append(
                    "裁决：暂不降汽、保持当前阀位等齐样本；一旦最高温越限、风险分达到 "
                    f"{p.isolation_risk_threshold:.1f} 或完整度达到 "
                    f"{p.min_completeness_to_reduce:.0%}，立即升级为降汽干预。"
                )
                return ZoneInterventionDecision(
                    zone_id=evidence.zone_id,
                    rule_version=rule.rule_version,
                    action=ACTION_WAIT_FOR_SAMPLES,
                    decision=DECISION_WAIT_FOR_SAMPLES,
                    urgency=URGENCY_MEDIUM,
                    steam_delta_pct=0.0,
                    confidence=p.medium_confidence,
                    completeness=completeness,
                    triggered_signals=tuple(signals),
                    basis=tuple(basis),
                    evidence=evidence_dict,
                )

            signals.append("elevated_overbake_risk")
            if approaching:
                signals.append("temperature_approaching_limit")
            if risk_elevated:
                signals.append("risk_score_elevated")
            basis.append(
                f"{evidence.zone_id} 过烧风险升高但尚未越限：最高层排温 "
                f"{evidence.max_tier_temp_c:.2f}°C（上限 {temp_limit:.1f}°C，余量 {-max_excess:.2f}°C），"
                f"风险分 {evidence.raw_risk_score:.2f}；样本完整度 {completeness:.0%}，"
                f"湿份距目标 {target_wet:.1f}% 为 {wet_gap:+.2f} 个百分点。"
            )
            basis.append(
                "证据已足以支持预防性、小步降汽以把峰值温度压回安全余量内，"
                "同时幅度受控以避免欠烘湿板；裁决提前降汽并继续观测。"
            )
            return ZoneInterventionDecision(
                zone_id=evidence.zone_id,
                rule_version=rule.rule_version,
                action=ACTION_REDUCE_STEAM,
                decision=DECISION_INTERVENE_NOW,
                urgency=URGENCY_HIGH,
                steam_delta_pct=-abs(p.early_reduce_step_pct),
                confidence=p.high_confidence,
                completeness=completeness,
                triggered_signals=tuple(signals),
                basis=tuple(basis),
                evidence=evidence_dict,
            )

        if wet_concern:
            signals.append("wet_board_risk")
            basis.append(
                f"{evidence.zone_id} 温度安全（最高层 {evidence.max_tier_temp_c:.2f}°C ≤ 上限 "
                f"{temp_limit:.1f}°C），但平均湿份 {evidence.mean_wetness:.2f}% 高于目标 "
                f"{target_wet:.1f}%（+{wet_gap:.2f}）；没有过烧干预必要，"
                "保持阀位并由梯度控制器按湿份偏差适度补汽，避免提前降汽造成湿板。"
            )
        else:
            basis.append(
                f"{evidence.zone_id} 温湿度均在规则 {rule.rule_version} 包络内：最高排温 "
                f"{evidence.max_tier_temp_c:.2f}°C ≤ {temp_limit:.1f}°C，风险分 "
                f"{evidence.raw_risk_score:.2f} < {p.elevated_risk_threshold:.1f}，"
                f"湿份偏差 {wet_gap:+.2f} 个百分点；无需保护性干预。"
            )
        return ZoneInterventionDecision(
            zone_id=evidence.zone_id,
            rule_version=rule.rule_version,
            action=ACTION_MAINTAIN,
            decision=DECISION_MAINTAIN,
            urgency=URGENCY_LOW,
            steam_delta_pct=0.0,
            confidence=1.0,
            completeness=completeness,
            triggered_signals=tuple(signals),
            basis=tuple(basis),
            evidence=evidence_dict,
        )

    def arbitrate_report(
        self,
        evidences: Sequence[ZoneEvidence],
        rule: DryerRuleVersion,
        *,
        received_records: int | None = None,
        expected_records: int | None = None,
    ) -> InterventionArbitrationReport:
        """Adjudicate every zone and aggregate a tunnel-level decision with basis."""
        decisions = tuple(self.arbitrate_zone(ev, rule) for ev in sorted(evidences, key=lambda e: e.zone_id))
        received = int(received_records if received_records is not None else sum(e.active_count for e in evidences))
        if expected_records and int(expected_records) > 0:
            completeness = max(0.0, min(1.0, received / int(expected_records)))
        else:
            completeness = max((d.completeness for d in decisions), default=1.0)

        reduce_decisions = [d for d in decisions if d.action == ACTION_REDUCE_STEAM]
        wait_decisions = [d for d in decisions if d.action == ACTION_WAIT_FOR_SAMPLES]

        tunnel_basis: list[str] = []
        if reduce_decisions:
            primary = sorted(reduce_decisions, key=lambda d: (d.urgency != URGENCY_CRITICAL, d.zone_id))[0]
            action = ACTION_REDUCE_STEAM
            decision = DECISION_INTERVENE_NOW
            tunnel_basis.append(
                f"系统裁决立即干预：{', '.join(d.zone_id for d in reduce_decisions)} "
                f"判定需要降汽（最高优先级 {primary.zone_id}，{primary.urgency}）。"
            )
            tunnel_basis.append(
                "裁决依据：过烧风险来自已到达样本的确定性越限/高分证据，等待全量样本的过烤代价"
                "（不可逆煅烧）高于受控提前降汽的湿板代价；健康温区仍由去隔离后的梯度控制器"
                "独立调节，不受过烧温区 L2 限幅耦合影响。"
            )
            if wait_decisions:
                tunnel_basis.append(
                    f"同时 {', '.join(d.zone_id for d in wait_decisions)} 证据不完整且湿板风险占优，"
                    "这些温区本周期保持等待，不随过烧温区联动降汽。"
                )
        elif wait_decisions:
            action = ACTION_WAIT_FOR_SAMPLES
            decision = DECISION_WAIT_FOR_SAMPLES
            tunnel_basis.append(
                f"系统裁决暂不干预、等齐样本：{', '.join(d.zone_id for d in wait_decisions)} "
                "出现过烧苗头但未越限，且样本完整度/湿份条件表明提前降汽可能留下湿板。"
            )
            tunnel_basis.append(
                "重估触发条件：最高排温越限、风险分达到隔离阈值，或样本完整度达到 "
                f"{self._policy.min_completeness_to_reduce:.0%}；满足任一即重新裁决并可转为降汽。"
            )
        else:
            action = ACTION_MAINTAIN
            decision = DECISION_MAINTAIN
            tunnel_basis.append(
                "所有活跃温区的温度、风险分与湿份均在规则包络内，本周期无需时序干预；"
                "蒸汽阀按定点梯度与全局限幅正常调节。"
            )

        return InterventionArbitrationReport(
            rule_version=rule.rule_version,
            decision=decision,
            action=action,
            should_reduce_steam=bool(reduce_decisions),
            should_wait_for_samples=bool(wait_decisions) and not reduce_decisions,
            completeness=round(completeness, 9),
            received_records=received,
            expected_records=int(expected_records) if expected_records is not None else None,
            policy={
                "temp_approach_margin_c": self._policy.temp_approach_margin_c,
                "hard_temp_excess_c": self._policy.hard_temp_excess_c,
                "isolation_risk_threshold": self._policy.isolation_risk_threshold,
                "elevated_risk_threshold": self._policy.elevated_risk_threshold,
                "wet_board_gap_pct": self._policy.wet_board_gap_pct,
                "min_completeness_to_reduce": self._policy.min_completeness_to_reduce,
                "protective_step_pct": self._policy.protective_step_pct,
                "early_reduce_step_pct": self._policy.early_reduce_step_pct,
            },
            decisions=decisions,
            basis=tuple(tunnel_basis),
        )

    def arbitrate_snapshot(
        self,
        snapshot: TierReductionSnapshot,
        rule: DryerRuleVersion,
        drift_report: CalcineDriftReport | None = None,
        *,
        expected_records: int | None = None,
    ) -> InterventionArbitrationReport:
        """Arbitrate from a tier snapshot, optionally reusing a drift report."""
        report = drift_report or evaluate_calcine_drift(snapshot, rule)
        assessments = {a.zone_id: a for a in report.assessments}
        received = int(snapshot.total_active_count)
        completeness: float | None = None
        if expected_records and int(expected_records) > 0:
            completeness = max(0.0, min(1.0, received / int(expected_records)))
        evidences: list[ZoneEvidence] = []
        for zone_id in sorted({acc.zone_id for acc in snapshot.accumulators.values()}):
            assessment = assessments.get(zone_id)
            if assessment is None or assessment.active_count <= 0:
                continue
            evidences.append(
                ZoneEvidence.from_assessment(
                    assessment,
                    received_count=assessment.active_count,
                    expected_count=expected_records,
                    completeness=completeness,
                )
            )
        return self.arbitrate_report(
            evidences, rule,
            received_records=received,
            expected_records=expected_records,
        )

    # Fluent alias matching the task vocabulary ("adjudicate when to intervene").
    def arbitrate(self, *args: Any, **kwargs: Any) -> InterventionArbitrationReport:
        return self.arbitrate_snapshot(*args, **kwargs)


def arbitrate_intervention(
    snapshot: TierReductionSnapshot,
    rule: DryerRuleVersion,
    drift_report: CalcineDriftReport | None = None,
    policy: InterventionPolicy | None = None,
    expected_records: int | None = None,
) -> InterventionArbitrationReport:
    """Functional shortcut: adjudicate intervention timing from a tier snapshot."""
    return InterventionArbiter(policy).arbitrate_snapshot(
        snapshot, rule, drift_report, expected_records=expected_records
    )


def adjudicate_samples(
    samples: Sequence[BoardMoistureSample],
    rule: DryerRuleVersion | None = None,
    policy: InterventionPolicy | None = None,
    *,
    watermark_ts: int | None = None,
    expected_records: int | None = None,
    config: Any = None,
) -> InterventionArbitrationReport:
    """Ingest raw samples and adjudicate the wait/reduce decision without committing.

    This is the batch-interface-friendly probe used by the HTTP arbitration route
    and the CLI ``arbitrate`` command.
    """
    active_rule = rule or _default_rule()
    ingest_report = DeckBoardIngestor().ingest(
        samples, policy=IngestPolicy(watermark_ts=watermark_ts)
    )
    snapshot = reduce_records_to_tiers(ingest_report.records, active_rule)
    drift = CalcineDriftGuard(config=config).evaluate(snapshot, active_rule) if config else evaluate_calcine_drift(
        snapshot, active_rule
    )
    return InterventionArbiter(policy).arbitrate_snapshot(
        snapshot, active_rule, drift, expected_records=expected_records
    )


def _default_rule() -> DryerRuleVersion:
    from gypsum_tunnel_align.dryer_ckpt_store.api import DEFAULT_RULE_V1

    return DEFAULT_RULE_V1
