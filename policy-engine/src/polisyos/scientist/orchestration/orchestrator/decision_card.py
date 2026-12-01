"""Public orchestrator decision card module API."""

from __future__ import annotations

import json
import math
import re
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import Any

from polisyos.common.logger import get_logger
from polisyos.core.canon import truncated_hash
from polisyos.ir.analytics import (
    CohortDimension,
    CohortImpact,
    modeled_cohort_denominator_metadata,
    reconcile_modeled_cohort_denominator,
)

logger = get_logger(__name__)


class Verdict(str, Enum):
    """Verdict public type."""

    APPROVE = "APPROVE"
    REJECT = "REJECT"
    REVIEW = "REVIEW"


class Confidence(str, Enum):
    """Confidence public type."""

    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"

    @classmethod
    def from_blocker_count(cls, blocker_count: int, warning_count: int) -> Confidence:
        if blocker_count > 0:
            return cls.LOW
        if warning_count > 0:
            return cls.MEDIUM
        return cls.HIGH


@dataclass(frozen=True)
class KeyMetric:
    """Key metric public type."""

    name: str
    value: float
    formatted: str
    unit: str = ""
    ci_lower: float | None = None
    ci_upper: float | None = None
    ci_level: float | None = None
    interval_semantics: str | None = None
    interval_method: str | None = None
    interval_inference_method: str | None = None
    interval_source: str | None = None
    interval_envelope_ref: dict[str, str] | None = None


@dataclass(frozen=True)
class DiagnosticBadge:
    """Diagnostic badge public type."""

    label: str
    kind: str = "info"


@dataclass(frozen=True)
class IssuesSummary:
    """Counts and blocked-pass ids that explain why governance approved, warned, or blocked a run."""

    blocker_count: int = 0
    warning_count: int = 0
    info_count: int = 0
    blocked_passes: tuple[str, ...] = ()


@dataclass(frozen=True)
class CohortSummaryRow:
    """Cohort summary row public type."""

    cohort_label: str
    population_share: float | None
    primary_delta: float | None
    direction: str | None
    is_vulnerable: bool = False
    primary_metric_unit: str | None = None
    member_count: int | None = None
    denominator_count: int | None = None
    denominator_scope: str | None = None
    population_coverage_status: str | None = None
    cohort_id: str | None = None


@dataclass(frozen=True)
class DistributionalSummary:
    """Compact distributional-impact snapshot rendered on the final decision card."""

    breakdowns: list[tuple[str, list[CohortSummaryRow], str | None, str | None]]
    gini_before: float | None = None
    gini_after: float | None = None
    gini_delta: float | None = None
    winners_count: int | None = None
    losers_count: int | None = None
    neutral_count: int | None = None
    winners_share: float | None = None
    losers_share: float | None = None
    neutral_share: float | None = None
    vulnerable_losers_count: int | None = None
    report_ref: str | None = None
    report_selector_ref: dict[str, str] | None = None
    outcome_basis: dict[str, Any] | None = None
    source_simulation_ref: str | None = None
    methodology: str | None = None


@dataclass(frozen=True)
class TrustProvenanceSummary:
    """Compact trust/provenance hooks for frontend decision-card rendering."""

    claims_ref: str
    research_dag_ref: str
    claim_count: int = 0
    blocked_claim_count: int = 0
    research_step_count: int = 0
    research_dag_status: str | None = None
    continuous_governance_status: str | None = None


@dataclass(frozen=True)
class DecisionCard:
    """Decision card public type."""

    run_id: str
    source_hash: str | None = None
    verdict: Verdict = Verdict.REVIEW
    confidence: Confidence = Confidence.MEDIUM
    policy_summary: str = "N/A"
    intervention_count: int = 0
    key_metrics: list[KeyMetric] = field(default_factory=list)
    diagnostic_badges: list[DiagnosticBadge] = field(default_factory=list)
    issues: IssuesSummary = field(default_factory=IssuesSummary)
    distributional: DistributionalSummary | None = None
    trust_provenance: TrustProvenanceSummary | None = None
    total_duration_ms: int = 0
    generated_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    @classmethod
    def from_packet(cls, packet: Any) -> DecisionCard:
        decision_grade_export = _read(packet, "decision_grade_export", None)
        if decision_grade_export is not None:
            return cls.from_decision_grade_export(decision_grade_export)

        run_id = str(_read(packet, "run_id", "unknown"))
        generated_at = _parse_datetime(_read(packet, "generated_at", None))

        feedback = _read(packet, "feedback", None)
        if not isinstance(feedback, dict):
            feedback = _read(packet, "governance", {})
        verdict = _extract_verdict(feedback)
        issues = _extract_issues_summary(feedback)
        confidence = Confidence.from_blocker_count(issues.blocker_count, issues.warning_count)

        simulation_results = _read(packet, "simulation_results", None)
        if not isinstance(simulation_results, dict):
            simulation_results = {}
        uncertainty_bounds = _read(packet, "uncertainty_bounds", None)
        key_metrics = _extract_key_metrics(
            simulation_results,
            uncertainty_bounds=uncertainty_bounds,
            uncertainty=_read(packet, "uncertainty", None),
        )
        diagnostic_badges = _extract_diagnostic_badges(packet)

        distributional = _extract_distributional_summary(_read(packet, "distributional", None))

        policy_ir = _read(packet, "policy_ir", None)
        policy_summary, intervention_count = _extract_policy_summary(policy_ir)

        total_duration_ms = _extract_duration_ms(packet)
        source_hash = _compute_source_hash(packet)

        return cls(
            run_id=run_id,
            source_hash=source_hash,
            verdict=verdict,
            confidence=confidence,
            policy_summary=policy_summary,
            intervention_count=intervention_count,
            key_metrics=key_metrics,
            diagnostic_badges=diagnostic_badges,
            issues=issues,
            distributional=distributional,
            total_duration_ms=total_duration_ms,
            generated_at=generated_at,
        )

    @classmethod
    def from_decision_grade_export(cls, export: Any) -> DecisionCard:
        """Build a compact card from a Phase 2.7 decision-grade compiler export."""

        payload = _read(export, "payload", {})
        if not isinstance(payload, dict):
            payload = {}
        run_id = str(_read(export, "run_id", payload.get("run_id", "unknown")))
        generated_at = _parse_datetime(payload.get("generated_at"))
        trust = _extract_trust_provenance_summary(payload.get("trust_provenance"))
        blocked_summary = payload.get("blocked_claim_summary")
        if not isinstance(blocked_summary, dict):
            blocked_summary = {}
        blocker_count = int(blocked_summary.get("blocked_count", 0) or 0)
        warning_count = (
            1
            if payload.get("continuous_governance", {}).get("status")
            in {
                "review_required",
                "stale",
            }
            else 0
        )
        issues = IssuesSummary(blocker_count=blocker_count, warning_count=warning_count)
        policy_summary = _compiler_policy_summary(payload)
        claim_count = trust.claim_count if trust is not None else 0
        audience_label = _enum_or_text(_read(export, "audience", "unknown"))
        badges = [
            DiagnosticBadge(label=f"compiler:{audience_label}", kind="info"),
            DiagnosticBadge(
                label=f"claims:{claim_count}", kind="ok" if blocker_count == 0 else "warn"
            ),
        ]
        if trust is not None and trust.research_dag_status:
            badges.append(
                DiagnosticBadge(
                    label=f"research:{trust.research_dag_status}",
                    kind="ok" if trust.research_dag_status == "available" else "warn",
                )
            )
        return cls(
            run_id=run_id,
            source_hash=_compute_source_hash(payload),
            verdict=Verdict.REVIEW if blocker_count else Verdict.APPROVE,
            confidence=Confidence.from_blocker_count(blocker_count, warning_count),
            policy_summary=policy_summary,
            intervention_count=0,
            diagnostic_badges=badges[:5],
            issues=issues,
            trust_provenance=trust,
            generated_at=generated_at,
        )

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        if payload["distributional"] is not None:
            distributional = payload["distributional"]
            if distributional["neutral_count"] is None:
                distributional.pop("neutral_count")
        payload["verdict"] = self.verdict.value
        payload["confidence"] = self.confidence.value
        payload["generated_at"] = self.generated_at.isoformat()
        return payload

    def render_markdown(self) -> str:
        lines: list[str] = []
        lines.append(f"# Decision Card: {self.run_id}")
        lines.append("")
        lines.append(f"**Generated:** {self.generated_at.isoformat()}")
        lines.append("")

        icon = {
            Verdict.APPROVE: "✅",
            Verdict.REJECT: "❌",
            Verdict.REVIEW: "⚠️",
        }.get(self.verdict, "❓")
        lines.append(f"## Verdict: {icon} **{self.verdict.value}**")
        lines.append("")
        lines.append(f"**Confidence:** {self.confidence.value}")
        lines.append("")

        if self.diagnostic_badges:
            lines.append("## Diagnostics")
            lines.append("")
            lines.append(
                " | ".join(f"`{badge.kind}` {badge.label}" for badge in self.diagnostic_badges)
            )
            lines.append("")

        lines.append("## Policy")
        lines.append("")
        lines.append(self.policy_summary)
        if self.intervention_count > 0:
            lines.append("")
            lines.append(f"Interventions: **{self.intervention_count}**")
        lines.append("")

        metric_intervals = [(metric, _format_interval(metric)) for metric in self.key_metrics]
        if metric_intervals:
            lines.append("## Key Metrics")
            lines.append("")
            lines.append("| Metric | Value | Interval |")
            lines.append("|--------|-------|----------|")
            for metric, interval in metric_intervals:
                unit = f" {metric.unit}" if metric.unit else ""
                lines.append(f"| {metric.name} | {metric.formatted}{unit} | {interval or '—'} |")
            lines.append("")

        metrics_with_intervals = [
            (metric, interval) for metric, interval in metric_intervals if interval is not None
        ]
        if metrics_with_intervals:
            lines.append("## Uncertainty Summary")
            lines.append("")
            for metric, interval in metrics_with_intervals:
                assert metric.ci_lower is not None
                assert metric.ci_upper is not None
                lines.append(f"- **{metric.name}:** {interval}")
                if metric.value != 0:
                    width = metric.ci_upper - metric.ci_lower
                    rel_width = width / abs(metric.value) * 100.0
                    if math.isfinite(rel_width):
                        bar_fill = int(min(rel_width / 5.0, 20))
                        bar = "█" * bar_fill + "░" * (20 - bar_fill)
                        lines.append(f"  relative width: `{bar}` {rel_width:.1f}%")
            lines.append("")

        if self.distributional is not None:
            lines.extend(_render_distributional(self.distributional))

        if self.trust_provenance is not None:
            lines.append("## Trust And Provenance")
            lines.append("")
            lines.append(
                f"Claims: **{self.trust_provenance.claim_count}** | "
                f"Blocked: **{self.trust_provenance.blocked_claim_count}** | "
                f"Research steps: **{self.trust_provenance.research_step_count}**"
            )
            if self.trust_provenance.continuous_governance_status:
                lines.append(
                    f"Continuous governance: {self.trust_provenance.continuous_governance_status}"
                )
            lines.append("")

        lines.append("## Issues")
        lines.append("")
        lines.append(
            f"**Blockers**: {self.issues.blocker_count} | "
            f"**Warnings**: {self.issues.warning_count} | "
            f"**Info**: {self.issues.info_count}"
        )
        if self.issues.blocked_passes:
            blocked = ", ".join(self.issues.blocked_passes)
            lines.append(f"Blocked passes: {blocked}")
        lines.append("")
        lines.append("---")
        lines.append("")
        lines.append(f"*Duration: {self.total_duration_ms}ms*")
        lines.append("")
        return "\n".join(lines)


def _format_interval(metric: KeyMetric) -> str | None:
    lower, upper = metric.ci_lower, metric.ci_upper
    if lower is None or upper is None or not math.isfinite(lower) or not math.isfinite(upper):
        return None
    if lower > upper:
        return None
    meaning = (
        metric.interval_semantics.replace("_", " ") if metric.interval_semantics else "interval"
    )
    if metric.ci_level is not None and 0 < metric.ci_level < 1:
        meaning = f"{metric.ci_level * 100:g}% {meaning}"
    elif metric.interval_semantics not in {"deterministic_bounds", "heuristic_range"}:
        meaning = f"{meaning}, level unavailable"
    details = [meaning]
    if metric.interval_source:
        details.append(metric.interval_source.replace("_", " "))
    if metric.interval_inference_method:
        details.append(metric.interval_inference_method.replace("_", " "))
    if metric.interval_method and metric.interval_method != "none":
        details.append(metric.interval_method.replace("_", " "))
    return f"[{lower:+.2f}, {upper:+.2f}] ({', '.join(details)})"


def _render_distributional(summary: DistributionalSummary) -> list[str]:
    lines: list[str] = ["## Distributional Impact", ""]
    if summary.gini_before is not None and summary.gini_after is not None:
        change = f" ({summary.gini_delta:+.4f})" if summary.gini_delta is not None else ""
        lines.append(f"**Gini:** {summary.gini_before:.4f} → {summary.gini_after:.4f}{change}")
        lines.append("")

    groups = []
    for label, count, share in (
        ("Winners", summary.winners_count, summary.winners_share),
        ("Losers", summary.losers_count, summary.losers_share),
    ):
        group_count = f"{count} groups" if count is not None else "count unavailable"
        group_share = f"{share * 100:g}% share" if share is not None else "share unavailable"
        groups.append(f"**{label}:** {group_count} ({group_share})")
    lines.append(" | ".join(groups))
    if summary.outcome_basis and summary.outcome_basis.get("kind") == "modeled_cohort_partition":
        dimension = summary.outcome_basis.get("dimension", "").replace("_", " ")
        lines.append(f"Basis: modeled cohort partition ({dimension})")
    if summary.vulnerable_losers_count is not None and summary.vulnerable_losers_count > 0:
        lines.append(f"⚠️ Vulnerable losers: {summary.vulnerable_losers_count}")
    lines.append("")

    for dimension_label, rows, *_ in summary.breakdowns:
        lines.append(f"### {dimension_label}")
        lines.append("")
        contexts = {
            (row.denominator_count, row.denominator_scope, row.population_coverage_status)
            for row in rows
        }
        context = next(iter(contexts)) if len(contexts) == 1 else None
        denominator_count, denominator_scope, coverage_status = context or (None, None, None)
        denominator_is_known = (
            denominator_count is not None and denominator_scope == "selected_modeled_agent_rows"
        )
        share_heading = (
            f"Share of {denominator_count} selected modeled rows"
            if denominator_is_known
            else "Recorded share (denominator unavailable)"
        )
        lines.append(f"| Cohort | {share_heading} | Δ Primary | Dir. | Vuln. |")
        lines.append("|--------|-----------:|----------:|:----:|:-----:|")
        for row in rows:
            vulnerable = "⚠️" if row.is_vulnerable else ""
            if (
                denominator_is_known
                and row.member_count is not None
                and row.denominator_count is not None
                and row.population_share is not None
            ):
                share = (
                    f"{row.member_count}/{row.denominator_count} ({row.population_share * 100:g}%)"
                )
            elif row.population_share is not None:
                share = f"{row.population_share * 100:g}% (count unavailable)"
            else:
                share = "—"
            unit = "%" if row.primary_metric_unit == "percent" else ""
            delta = f"{row.primary_delta:+.2f}{unit}" if row.primary_delta is not None else "—"
            lines.append(
                f"| {row.cohort_label} | {share} | {delta} | {row.direction or '—'} | {vulnerable} |"
            )
        lines.append("External target-population coverage: not established.")
        lines.append("")

    return lines


def _read(obj: Any, key: str, default: Any) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _parse_datetime(raw: Any) -> datetime:
    if isinstance(raw, datetime):
        return raw
    if isinstance(raw, str):
        try:
            return datetime.fromisoformat(raw)
        except (TypeError, ValueError):
            logger.debug(
                "Failed to parse datetime from string: %r",
                raw,
                exc_info=True,
            )
            return datetime.now(UTC)
    return datetime.now(UTC)


def _compute_source_hash(packet: Any) -> str:
    payload = {
        "run_id": _read(packet, "run_id", None),
        "generated_at": _read(packet, "generated_at", None),
        "simulation_results": _read(packet, "simulation_results", None),
        "feedback": _read(packet, "feedback", _read(packet, "governance", None)),
        "distributional": _read(packet, "distributional", None),
        "diagnostics_summary": _read(packet, "diagnostics_summary", None),
        "analysis_limits": _read(packet, "analysis_limits", None),
    }
    canonical = json.dumps(payload, sort_keys=True, default=str, ensure_ascii=True)
    return truncated_hash(canonical, length=16)


def _extract_verdict(feedback: Any) -> Verdict:
    if not isinstance(feedback, dict):
        return Verdict.REVIEW
    raw = str(feedback.get("verdict", "REVIEW")).strip().upper()
    if raw in {"APPROVE", "APPROVED", "PASS"}:
        return Verdict.APPROVE
    if raw in {"REJECT", "DENY", "BLOCK"}:
        return Verdict.REJECT
    return Verdict.REVIEW


def _extract_policy_summary(policy_ir: Any) -> tuple[str, int]:
    if policy_ir is None:
        return "N/A", 0
    if isinstance(policy_ir, dict):
        interventions = (
            _read(_read(policy_ir, "policy_spec", {}), "interventions", [])
            if isinstance(_read(policy_ir, "policy_spec", {}), dict)
            else []
        )
        if isinstance(interventions, list):
            count = len(interventions)
            return f"Policy with {count} intervention(s)", count
    return "Policy data attached", 0


def _extract_key_metrics(
    results: dict[str, Any] | None,
    *,
    uncertainty_bounds: Any | None = None,
    uncertainty: Any | None = None,
) -> list[KeyMetric]:
    if not results or not isinstance(results, dict):
        return []

    bounds = uncertainty_bounds if isinstance(uncertainty_bounds, dict) else {}
    raw_intervals = (
        uncertainty.get("intervals_by_metric") if isinstance(uncertainty, dict) else None
    )
    intervals = raw_intervals if isinstance(raw_intervals, dict) else {}
    specs: list[tuple[str, str, float, str]] = [
        ("gdp_change", "GDP Change", 100.0, "%"),
        ("unemployment_change", "Unemployment Change", 100.0, "%"),
        ("inflation_change", "Inflation Change", 100.0, "%"),
        ("gini_coefficient", "Gini Coefficient", 1.0, ""),
    ]
    specs = [spec for spec in specs if isinstance(results.get(spec[0]), (int, float))] or [
        (key, key.replace("_", " ").title(), 1.0, "")
        for key, value in sorted(results.items())
        if isinstance(value, (int, float))
    ]

    metrics: list[KeyMetric] = []
    for key, display_name, scale, unit in specs:
        value_raw = _safe_float(results[key])
        if value_raw is None or not math.isfinite(value := value_raw * scale):
            continue
        raw_interval = intervals.get(key)
        interval = raw_interval if isinstance(raw_interval, dict) else {}
        lower, upper = _safe_float(interval.get("lower")), _safe_float(interval.get("upper"))
        raw_level = interval.get("confidence_level")
        level = _confidence_level(raw_level)
        semantics = _read_text(interval.get("interval_semantics"))
        statistical = semantics in {"confidence_interval", "credible_interval"}
        nonstatistical = semantics in {"deterministic_bounds", "heuristic_range"}
        if (
            lower is None
            or upper is None
            or lower > upper
            or not (statistical or nonstatistical)
            or (raw_level is not None and (not statistical or level is None))
        ):
            interval = {}
            semantics = None
            lower = _safe_float(bounds.get(f"{key}_lower"))
            upper = _safe_float(bounds.get(f"{key}_upper"))
            level = _confidence_level(bounds.get(f"{key}_ci_level"))
        if lower is None or upper is None or lower > upper:
            lower, upper, level = None, None, None
        metrics.append(
            KeyMetric(
                name=display_name,
                value=value,
                formatted=f"{value:+.2f}",
                unit=unit,
                ci_lower=lower * scale if lower is not None else None,
                ci_upper=upper * scale if upper is not None else None,
                ci_level=level,
                interval_semantics=semantics,
                interval_method=_read_text(interval.get("propagation_method")),
                interval_inference_method=_read_text(interval.get("inference_method")),
                interval_source=_read_text(interval.get("source")),
                interval_envelope_ref=_string_mapping(interval.get("envelope_ref")),
            )
        )

    return metrics


def _extract_issues_summary(feedback: Any) -> IssuesSummary:
    if not isinstance(feedback, dict):
        return IssuesSummary()
    issues = feedback.get("issues", [])
    if not isinstance(issues, list):
        return IssuesSummary()

    blocker_count = 0
    warning_count = 0
    info_count = 0
    blocked_passes: set[str] = set()
    for issue in issues:
        if not isinstance(issue, dict):
            continue
        severity = str(issue.get("severity", "")).strip().lower()
        pass_id = issue.get("pass_id")
        if severity == "blocker":
            blocker_count += 1
            if isinstance(pass_id, str):
                blocked_passes.add(pass_id)
        elif severity == "warning":
            warning_count += 1
        elif severity == "info":
            info_count += 1

    return IssuesSummary(
        blocker_count=blocker_count,
        warning_count=warning_count,
        info_count=info_count,
        blocked_passes=tuple(sorted(blocked_passes)),
    )


def _extract_diagnostic_badges(packet: Any) -> list[DiagnosticBadge]:
    badges_payload = _read(packet, "diagnostic_badges", None)
    if isinstance(badges_payload, list):
        badges: list[DiagnosticBadge] = []
        for item in badges_payload:
            if isinstance(item, dict):
                label = item.get("label")
                if isinstance(label, str):
                    kind = item.get("kind")
                    badges.append(
                        DiagnosticBadge(
                            label=label,
                            kind=str(kind) if isinstance(kind, str) else "info",
                        )
                    )
        if badges:
            return badges[:5]

    summary = _read(packet, "diagnostics_summary", None)
    if not isinstance(summary, dict):
        return []

    badges = [
        DiagnosticBadge(
            label=f"transport:{summary.get('transport_status', 'not_available')}",
            kind=_badge_kind_for_transport(summary.get("transport_status")),
        ),
        DiagnosticBadge(
            label=("legal:checked" if summary.get("legal_executed") is True else "legal:not_run"),
            kind="ok" if summary.get("legal_executed") is True else "warn",
        ),
        DiagnosticBadge(
            label=f"replay:{summary.get('replay_readiness', 'not_available')}",
            kind=_badge_kind_for_replay(summary.get("replay_readiness")),
        ),
        DiagnosticBadge(
            label=(
                "human-review:required"
                if summary.get("human_review_needed") is True
                else "human-review:not_required"
            ),
            kind="warn" if summary.get("human_review_needed") is True else "ok",
        ),
        DiagnosticBadge(
            label=(
                "uncertainty:available"
                if summary.get("uncertainty_available") is True
                else "uncertainty:not_available"
            ),
            kind="ok" if summary.get("uncertainty_available") is True else "warn",
        ),
    ]
    return badges[:5]


_MAX_SAFE_DISTRIBUTION_COUNT = (1 << 53) - 1
_CANONICAL_SHA256_REF = re.compile(r"^sha256:[0-9a-f]{64}$")


def _strict_count(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value <= _MAX_SAFE_DISTRIBUTION_COUNT else None


def _strict_share(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, int) and abs(value) > _MAX_SAFE_DISTRIBUTION_COUNT:
        return None
    share = float(value)
    return share if math.isfinite(share) and 0 <= share <= 1 else None


def _is_canonical_sha256_ref(value: Any) -> bool:
    return isinstance(value, str) and _CANONICAL_SHA256_REF.fullmatch(value) is not None


def _reconciled_breakdown_denominator(
    breakdown: dict[str, Any], cohorts: list[Any]
) -> tuple[int, tuple[int, ...]] | None:
    """Use the canonical typed verifier before exposing selected-row counts."""
    denominator_count = _strict_count(breakdown.get("denominator_count"))
    if (
        denominator_count is None
        or denominator_count < 1
        or breakdown.get("denominator_scope") != "selected_modeled_agent_rows"
        or not cohorts
    ):
        return None

    typed_cohorts: list[CohortImpact] = []
    for index, cohort in enumerate(cohorts):
        if not isinstance(cohort, dict):
            return None
        member_count = _strict_count(cohort.get("member_count"))
        share = _strict_share(cohort.get("population_share"))
        if member_count is None or share is None:
            return None
        typed_cohorts.append(
            CohortImpact(
                cohort_id=_read_text(cohort.get("cohort_id")) or f"row-{index}",
                cohort_label=_read_text(cohort.get("cohort_label")) or f"Row {index + 1}",
                population_share=share,
                metadata=modeled_cohort_denominator_metadata(
                    member_count=member_count,
                    denominator_count=denominator_count,
                ),
            )
        )
    try:
        return reconcile_modeled_cohort_denominator(typed_cohorts)
    except ValueError:
        return None


def _reconciled_outcome_basis(
    raw: dict[str, Any],
    breakdowns: list[Any],
    *,
    winners_count: int | None,
    losers_count: int | None,
    neutral_count: int | None,
    winners_share: float | None,
    losers_share: float | None,
) -> dict[str, Any] | None:
    """Retain a selected partition only when its exact report and groups reconcile."""
    supplied = raw.get("outcome_basis")
    if not isinstance(supplied, dict):
        return None
    basis = dict(supplied)
    dimension = _read_text(basis.get("dimension"))
    metric_id = _read_text(basis.get("metric_id"))
    report_ref = _read_text(raw.get("report_ref"))
    selector = raw.get("report_selector_ref")
    raw_source_ref = raw.get("source_simulation_ref")
    basis_source_ref = basis.get("source_simulation_ref")
    source_refs_match = (raw_source_ref is None and basis_source_ref is None) or (
        _is_canonical_sha256_ref(raw_source_ref) and basis_source_ref == raw_source_ref
    )
    if (
        basis.get("kind") != "modeled_cohort_partition"
        or dimension is None
        or dimension not in {item.value for item in CohortDimension}
        or metric_id is None
        or not _is_canonical_sha256_ref(report_ref)
        or basis.get("report_artifact_id") != report_ref
        or not isinstance(selector, dict)
        or set(selector)
        != {
            "artifact_id",
            "kind",
            "media_type",
            "manifest_profile_sha256",
        }
        or selector.get("artifact_id") != report_ref
        or selector.get("kind") != "ir.distributional_report"
        or selector.get("media_type") != "application/json"
        or not _is_canonical_sha256_ref(selector.get("manifest_profile_sha256"))
        or basis.get("report_manifest_profile_sha256") != selector.get("manifest_profile_sha256")
        or not source_refs_match
    ):
        return None

    dimension_breakdowns = [
        breakdown
        for breakdown in breakdowns
        if isinstance(breakdown, dict) and breakdown.get("dimension") == dimension
    ]
    if len(dimension_breakdowns) != 1 or dimension_breakdowns[0].get("primary_metric") != metric_id:
        return None
    selected = dimension_breakdowns[0]
    cohorts = selected.get("cohorts")
    if not isinstance(cohorts, list) or not cohorts:
        return None
    cohort_ids: list[str] = []
    cohort_by_id: dict[str, dict[str, Any]] = {}
    for cohort in cohorts:
        if not isinstance(cohort, dict):
            return None
        cohort_id = _read_text(cohort.get("cohort_id"))
        if cohort_id is None or cohort_id in cohort_by_id:
            return None
        cohort_ids.append(cohort_id)
        cohort_by_id[cohort_id] = cohort

    bucket_ids: dict[str, list[str]] = {}
    for bucket in ("winners", "losers", "neutral"):
        values = basis.get(f"{bucket}_cohort_ids")
        if (
            not isinstance(values, list)
            or any(not isinstance(value, str) or not value for value in values)
            or len(values) != len(set(values))
        ):
            return None
        bucket_ids[bucket] = values
    flattened_ids = [cohort_id for values in bucket_ids.values() for cohort_id in values]
    if len(flattened_ids) != len(set(flattened_ids)) or set(flattened_ids) != set(cohort_ids):
        return None

    reconciled = _reconciled_breakdown_denominator(selected, cohorts)
    if reconciled is None:
        return None
    denominator_count, member_counts = reconciled
    cohort_counts = dict(zip(cohort_ids, member_counts, strict=True))
    bucket_counts = {
        bucket: sum(cohort_counts[cohort_id] for cohort_id in values)
        for bucket, values in bucket_ids.items()
    }
    bucket_group_counts = {bucket: len(values) for bucket, values in bucket_ids.items()}
    if any(type(cohort.get("is_vulnerable")) is not bool for cohort in cohort_by_id.values()):
        return None
    vulnerable_loser_count = sum(
        cohort_by_id[cohort_id]["is_vulnerable"] for cohort_id in bucket_ids["losers"]
    )
    neutral_share = _strict_share(raw.get("neutral_share"))
    if (
        supplied.get("denominator_count") != str(denominator_count)
        or supplied.get("denominator_scope") != "selected_modeled_agent_rows"
        or winners_count != bucket_group_counts["winners"]
        or losers_count != bucket_group_counts["losers"]
        or neutral_count != bucket_group_counts["neutral"]
        or winners_count + losers_count + neutral_count != len(cohort_ids)
        or winners_share is None
        or losers_share is None
        or neutral_share is None
        or _strict_count(raw.get("vulnerable_losers_count")) != vulnerable_loser_count
        or not math.isclose(
            winners_share,
            bucket_counts["winners"] / denominator_count,
            rel_tol=1e-12,
            abs_tol=1e-12,
        )
        or not math.isclose(
            losers_share,
            bucket_counts["losers"] / denominator_count,
            rel_tol=1e-12,
            abs_tol=1e-12,
        )
        or not math.isclose(
            neutral_share,
            bucket_counts["neutral"] / denominator_count,
            rel_tol=1e-12,
            abs_tol=1e-12,
        )
    ):
        return None
    return {
        **basis,
        "denominator_count": str(denominator_count),
        "denominator_scope": "selected_modeled_agent_rows",
        "population_coverage_status": "not_established",
    }


def _extract_distributional_summary(raw: Any) -> DistributionalSummary | None:
    if not isinstance(raw, dict):
        return None
    breakdowns_raw = raw.get("breakdowns")
    if not isinstance(breakdowns_raw, list):
        breakdowns_raw = []

    selected_winners_count = _strict_count(raw.get("winners_count"))
    selected_losers_count = _strict_count(raw.get("losers_count"))
    selected_neutral_count = _strict_count(raw.get("neutral_count"))
    selected_winners_share = _strict_share(raw.get("winners_share"))
    selected_losers_share = _strict_share(raw.get("losers_share"))
    outcome_basis = _reconciled_outcome_basis(
        raw,
        breakdowns_raw,
        winners_count=selected_winners_count,
        losers_count=selected_losers_count,
        neutral_count=selected_neutral_count,
        winners_share=selected_winners_share,
        losers_share=selected_losers_share,
    )
    selected_dimension = outcome_basis.get("dimension") if outcome_basis else None
    selected_metric = outcome_basis.get("metric_id") if outcome_basis else None
    breakdowns: list[tuple[str, list[CohortSummaryRow], str | None, str | None]] = []
    direction_marks = {"positive": "+", "negative": "-", "neutral": "~", "mixed": "±"}
    for breakdown in breakdowns_raw:
        if not isinstance(breakdown, dict):
            continue
        label = str(breakdown.get("dimension_label", "Breakdown"))
        unit = _read_text(breakdown.get("primary_metric_unit"))
        cohorts = breakdown.get("cohorts")
        if not isinstance(cohorts, list):
            continue
        is_selected = (
            outcome_basis is not None
            and breakdown.get("dimension") == selected_dimension
            and breakdown.get("primary_metric") == selected_metric
        )
        denominator_basis = (
            _reconciled_breakdown_denominator(breakdown, cohorts) if is_selected else None
        )
        denominator_count = denominator_basis[0] if denominator_basis is not None else None
        rows: list[CohortSummaryRow] = []
        for index, cohort in enumerate(cohorts):
            if not isinstance(cohort, dict):
                continue
            direction = direction_marks.get(_read_text(cohort.get("impact_direction")) or "")
            is_vulnerable = bool(cohort.get("is_vulnerable", False))
            rows.append(
                CohortSummaryRow(
                    cohort_label=str(cohort.get("cohort_label", "Unknown")),
                    population_share=_share(cohort.get("population_share")),
                    primary_delta=_safe_float(cohort.get("delta")),
                    direction=direction,
                    is_vulnerable=is_vulnerable,
                    primary_metric_unit=unit,
                    member_count=(
                        denominator_basis[1][index] if denominator_basis is not None else None
                    ),
                    denominator_count=denominator_count,
                    denominator_scope=(
                        "selected_modeled_agent_rows" if denominator_basis is not None else None
                    ),
                    population_coverage_status="not_established",
                    cohort_id=_read_text(cohort.get("cohort_id")),
                )
            )
        if rows:
            breakdowns.append(
                (
                    label,
                    rows,
                    _read_text(breakdown.get("dimension")),
                    _read_text(breakdown.get("primary_metric")),
                )
            )

    if not breakdowns and not any(
        key in raw for key in ("winners_count", "losers_count", "winners_share", "losers_share")
    ):
        return None

    return DistributionalSummary(
        breakdowns=breakdowns,
        gini_before=_safe_float(raw.get("overall_gini_before")),
        gini_after=_safe_float(raw.get("overall_gini_after")),
        gini_delta=_safe_float(raw.get("overall_gini_delta")),
        winners_count=_count(raw.get("winners_count")),
        losers_count=_count(raw.get("losers_count")),
        neutral_count=_count(raw.get("neutral_count")),
        winners_share=_share(raw.get("winners_share")),
        losers_share=_share(raw.get("losers_share")),
        neutral_share=_share(raw.get("neutral_share")),
        vulnerable_losers_count=_count(raw.get("vulnerable_losers_count")),
        report_ref=_read_text(raw.get("report_ref")),
        report_selector_ref=_string_mapping(raw.get("report_selector_ref")),
        outcome_basis=outcome_basis,
        source_simulation_ref=_read_text(raw.get("source_simulation_ref")),
        methodology=_read_text(raw.get("methodology")),
    )


def _extract_duration_ms(packet: Any) -> int:
    run_timeline = _read(packet, "run_timeline", None)
    if not isinstance(run_timeline, dict):
        return 0
    summary = run_timeline.get("summary")
    if not isinstance(summary, dict):
        return 0
    value = summary.get("duration_ms")
    return int(value) if isinstance(value, (int, float)) else 0


def _extract_trust_provenance_summary(raw: Any) -> TrustProvenanceSummary | None:
    if not isinstance(raw, dict):
        return None
    claims_ref = raw.get("claims_ref")
    research_dag_ref = raw.get("research_dag_ref")
    if not isinstance(claims_ref, dict) or not isinstance(research_dag_ref, dict):
        return None
    claims_artifact_id = claims_ref.get("artifact_id")
    dag_artifact_id = research_dag_ref.get("artifact_id")
    if not isinstance(claims_artifact_id, str) or not isinstance(dag_artifact_id, str):
        return None
    return TrustProvenanceSummary(
        claims_ref=claims_artifact_id,
        research_dag_ref=dag_artifact_id,
        claim_count=int(raw.get("claim_count", 0) or 0),
        blocked_claim_count=int(raw.get("blocked_claim_count", 0) or 0),
        research_step_count=int(raw.get("research_step_count", 0) or 0),
        research_dag_status=(
            str(raw.get("research_dag_status")) if raw.get("research_dag_status") else None
        ),
        continuous_governance_status=(
            str(raw.get("continuous_governance_status"))
            if raw.get("continuous_governance_status")
            else None
        ),
    )


def _compiler_policy_summary(payload: dict[str, Any]) -> str:
    summary = payload.get("summary")
    if isinstance(summary, str) and summary.strip():
        return summary.strip()
    approved_claims = payload.get("approved_claims")
    if isinstance(approved_claims, list):
        for item in approved_claims:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                return item["text"]
    claim_export = payload.get("claim_ledger_export")
    if isinstance(claim_export, dict):
        for item in claim_export.get("claims", []) or []:
            if isinstance(item, dict) and item.get("visible") and isinstance(item.get("text"), str):
                return item["text"]
    return "Decision-grade output compiled from governed research artifacts."


def _enum_or_text(value: Any) -> str:
    enum_value = getattr(value, "value", None)
    if isinstance(enum_value, str):
        return enum_value
    return str(value)


def _safe_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _confidence_level(value: Any) -> float | None:
    level = _safe_float(value)
    return level if level is not None and 0 < level < 1 else None


def _count(value: Any) -> int | None:
    if type(value) is int:
        return value if 0 <= value <= _MAX_SAFE_DISTRIBUTION_COUNT else None
    number = _safe_float(value)
    return (
        int(number)
        if number is not None
        and 0 <= number <= _MAX_SAFE_DISTRIBUTION_COUNT
        and number.is_integer()
        else None
    )


def _share(value: Any) -> float | None:
    number = _safe_float(value)
    return number if number is not None and 0 <= number <= 1 else None


def _read_text(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _string_mapping(value: Any) -> dict[str, str] | None:
    if not isinstance(value, dict):
        return None
    return {k: v for k, v in value.items() if isinstance(k, str) and isinstance(v, str)} or None


def _badge_kind_for_transport(value: Any) -> str:
    normalized = str(value).strip().lower()
    if normalized in {"direct", "transportable"}:
        return "ok"
    if normalized in {"non_transportable"}:
        return "fail"
    return "warn"


def _badge_kind_for_replay(value: Any) -> str:
    normalized = str(value).strip().lower()
    if normalized == "complete":
        return "ok"
    if normalized == "incomplete":
        return "fail"
    return "warn"


__all__ = [
    "CohortSummaryRow",
    "Confidence",
    "DecisionCard",
    "DiagnosticBadge",
    "DistributionalSummary",
    "IssuesSummary",
    "KeyMetric",
    "TrustProvenanceSummary",
    "Verdict",
    "_extract_issues_summary",
    "_extract_key_metrics",
]
