"""Calibration report builder for funnel health and degraded-mode visibility."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import (
    artifact_ref_for_manifest,
    load_core_json_artifact,
    read_core_manifest_profile,
)
from polisyos.core.artifacts.manifest import ArtifactRef, InputRef, SchemaInfo
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.canon import CanonSpec
from polisyos.scientist.methods.search.cold_start import BurnInRunReport
from polisyos.scientist.methods.search.lessons import (
    LessonIndexSnapshot,
    LessonPattern,
    LessonRegistry,
)
from polisyos.scientist.methods.search.sentinels import SentinelObservation, SentinelSet
from polisyos.scientist.methods.search.stages import (
    CorrelationTracker,
    CorrelationTrackerSnapshot,
    DescriptiveCorrelationMetricsV2,
    DriftAlert,
    LegacyCorrelationMetricsV1,
)
from polisyos.scientist.methods.search.transfer_context import TransferContext

_CALIBRATION_REPORT_KIND = "scientist.search.calibration_report"
_CALIBRATION_REPORT_SCHEMA = SchemaInfo(
    name="polisyos.scientist.search.FunnelCalibrationReport",
    version="1.2",
)


class CorrelationRoutingHealthV2(BaseModel):
    """Strict current routing projection bound to the retained tracker snapshot."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    sample_count: int = Field(ge=0)
    rolling_sample_count: int = Field(ge=0)
    false_positive_rate: float = Field(ge=0.0, le=1.0, allow_inf_nan=False)
    false_negative_rate: float = Field(ge=0.0, le=1.0, allow_inf_nan=False)
    spearman_correlation: float = Field(ge=-1.0, le=1.0, allow_inf_nan=False)
    rolling_spearman_correlation: float = Field(ge=-1.0, le=1.0, allow_inf_nan=False)
    promotion_ban_active: bool
    legacy_metrics_v1: LegacyCorrelationMetricsV1
    descriptive_metrics: DescriptiveCorrelationMetricsV2


class AcceptanceCriterionStatus(BaseModel):
    """Single acceptance criterion verdict."""

    model_config = ConfigDict(extra="forbid")

    name: str
    target: str
    actual: float | None = Field(default=None, allow_inf_nan=False)
    passed: bool | None = None
    note: str | None = None


class FunnelCalibrationReport(BaseModel):
    """Machine-readable funnel health report."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0", "1.1", "1.2"] = "1.1"
    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    current_mode: str = Field(min_length=1)
    gaps: list[str] = Field(default_factory=list)
    routing_health: dict[str, Any] = Field(default_factory=dict)
    expensive_stage_load_reduction: float | None = Field(default=None, ge=0.0, le=1.0)
    sentinel_health: dict[str, Any] = Field(default_factory=dict)
    top_lessons: list[LessonPattern] = Field(default_factory=list)
    recommended_actions: list[str] = Field(default_factory=list)
    acceptance_criteria: list[AcceptanceCriterionStatus] = Field(default_factory=list)
    legacy_correlation_acceptance_v1: list[AcceptanceCriterionStatus] | None = None
    drift_alerts: list[DriftAlert] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_legacy_grade(self) -> FunnelCalibrationReport:
        if self.schema_version == "1.0" and any(
            lesson.grade_basis == "current_effective" for lesson in self.top_lessons
        ):
            raise ValueError("calibration report 1.0 records historical lesson grades")
        if self.schema_version == "1.2":
            routing_health = CorrelationRoutingHealthV2.model_validate(self.routing_health)
            legacy = routing_health.legacy_metrics_v1
            descriptive = routing_health.descriptive_metrics
            snapshot = CorrelationTrackerSnapshot.model_validate(
                self.metadata.get("correlation_tracker_snapshot")
            )
            replayed_metrics = CorrelationTracker.from_snapshot(snapshot).compute_metrics()
            replayed_health = CorrelationRoutingHealthV2.model_validate(
                {
                    key: replayed_metrics[key]
                    for key in (
                        "sample_count",
                        "rolling_sample_count",
                        "false_positive_rate",
                        "false_negative_rate",
                        "spearman_correlation",
                        "rolling_spearman_correlation",
                        "promotion_ban_active",
                        "legacy_metrics_v1",
                        "descriptive_metrics",
                    )
                }
            )
            if (
                routing_health != replayed_health
                or self.current_mode != replayed_metrics["routing_mode"]
            ):
                raise ValueError(
                    "calibration report 1.2 metrics do not match retained tracker data"
                )
            acceptance_by_name = {item.name: item for item in self.acceptance_criteria}
            required_names = {
                "false_omission_rate_descriptive",
                "false_negative_rate_descriptive",
                "spearman_correlation_descriptive",
                "expensive_stage_load_reduction",
                "sentinel_pass_rate",
            }
            if (
                len(acceptance_by_name) != len(self.acceptance_criteria)
                or set(acceptance_by_name) != required_names
            ):
                raise ValueError("calibration report 1.2 acceptance criteria are incomplete")
            correlation_metric_names = {
                "false_omission_rate_descriptive": "false_omission_rate",
                "false_negative_rate_descriptive": "false_negative_rate",
                "spearman_correlation_descriptive": "spearman_correlation",
            }
            for criterion_name, metric_name in correlation_metric_names.items():
                criterion = acceptance_by_name[criterion_name]
                metric = getattr(descriptive.full_window.metrics, metric_name)
                expected_actual = metric.value if metric.status == "observed" else None
                note_parts = [
                    f"{metric.status}: {metric.reason or 'observed paired records'}",
                    f"qualification={descriptive.qualification_status}:{descriptive.qualification_reason}",
                ]
                if hasattr(metric, "numerator"):
                    note_parts.append(f"n={metric.numerator}/{metric.denominator}")
                else:
                    note_parts.append(f"paired_records={metric.paired_record_count}")
                if (
                    criterion.passed is not None
                    or criterion.actual != expected_actual
                    or criterion.target != "Observed-pair description only; no population threshold"
                    or criterion.note != "; ".join(note_parts)
                ):
                    raise ValueError(
                        "calibration report 1.2 correlation criteria cannot qualify population performance"
                    )
            historical_by_name = {
                item.name: item for item in self.legacy_correlation_acceptance_v1 or []
            }
            if set(historical_by_name) != {"false_negative_rate", "spearman_l2_l4"}:
                raise ValueError(
                    "calibration report 1.2 requires separate historical correlation criteria v1"
                )
            expected_legacy_acceptance = {
                "false_negative_rate": (
                    "< 0.02",
                    legacy.false_negative_rate,
                    legacy.false_negative_rate < 0.02,
                ),
                "spearman_l2_l4": (
                    "> 0.6",
                    legacy.spearman_correlation,
                    legacy.spearman_correlation > 0.6,
                ),
            }
            for name, (target, actual, passed) in expected_legacy_acceptance.items():
                criterion = historical_by_name[name]
                if (
                    criterion.target != target
                    or criterion.actual != actual
                    or criterion.passed is not passed
                    or criterion.note is not None
                ):
                    raise ValueError(
                        "calibration report 1.2 historical acceptance does not match legacy metrics"
                    )
            current_by_name = {item.name: item for item in self.acceptance_criteria}
            expense = current_by_name["expensive_stage_load_reduction"]
            expected_expense = self.expensive_stage_load_reduction
            if (
                expense.target != "> 0.5"
                or expense.actual != expected_expense
                or expense.passed
                is not (None if expected_expense is None else expected_expense > 0.5)
                or expense.note
                != (
                    "No burn-in or operational evaluation totals available."
                    if expected_expense is None
                    else None
                )
            ):
                raise ValueError(
                    "calibration report 1.2 expense acceptance does not match its reported value"
                )
            sentinel = current_by_name["sentinel_pass_rate"]
            expected_sentinel = self.sentinel_health.get("observed_pass_rate")
            if (
                sentinel.target != "> 0.95"
                or sentinel.actual != expected_sentinel
                or sentinel.passed
                is not (None if expected_sentinel is None else expected_sentinel > 0.95)
                or sentinel.note != ("Sentinel set missing." if expected_sentinel is None else None)
            ):
                raise ValueError(
                    "calibration report 1.2 sentinel acceptance does not match its reported value"
                )
        return self


def persist_funnel_calibration_report(
    store: FileSystemCAS,
    report: FunnelCalibrationReport,
    *,
    inputs: list[InputRef] | None = None,
) -> ArtifactRef:
    """Persist a funnel calibration report as a JSON artifact.

    Args:
        store: Content-addressed store that receives the report.
        report: Calibration report to persist.
        inputs: Optional source artifacts to record as provenance.

    Returns:
        Reference to the persisted report artifact.
    """
    return store.put_json(
        report,
        PutOptions(
            kind=_CALIBRATION_REPORT_KIND,
            media_type="application/json",
            schema=SchemaInfo(
                name=_CALIBRATION_REPORT_SCHEMA.name,
                version=report.schema_version,
            ),
            inputs=list(inputs or []),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )


def build_calibration_report(
    *,
    correlation_tracker: CorrelationTracker | None = None,
    lesson_registry: LessonRegistry | LessonIndexSnapshot | None = None,
    lesson_context: TransferContext | None = None,
    as_of: datetime | None = None,
    sentinel_set: SentinelSet | None = None,
    sentinel_observations: list[SentinelObservation] | None = None,
    burn_in_report: BurnInRunReport | None = None,
) -> FunnelCalibrationReport:
    """Build the funnel report and scope lesson grades to the requested evidence time."""

    tracker = correlation_tracker
    if (
        (tracker is None or tracker.record_count == 0)
        and burn_in_report is not None
        and burn_in_report.correlation_tracker_snapshot is not None
    ):
        tracker = CorrelationTracker.from_snapshot(burn_in_report.correlation_tracker_snapshot)
    if tracker is None:
        tracker = CorrelationTracker()
    metrics = tracker.compute_metrics()
    alerts = tracker.drift_alerts()
    observations = list(sentinel_observations or [])
    sentinel_pass_rate = metrics.get("sentinel_pass_rate")
    if sentinel_pass_rate is None and observations:
        sentinel_pass_rate = sum(1 for item in observations if item.stage_a_passed) / len(
            observations
        )

    gaps: list[str] = []
    if burn_in_report is None:
        gaps.append("missing_burn_in")
    if sentinel_set is None and sentinel_pass_rate is None:
        gaps.append("missing_sentinels")
    if int(metrics.get("rolling_sample_count", 0)) < 3:
        gaps.append("insufficient_correlation_window")

    top_lessons = _resolve_top_lessons(lesson_registry, context=lesson_context, as_of=as_of)
    expensive_stage_load_reduction = (
        burn_in_report.expensive_stage_load_reduction if burn_in_report is not None else None
    )
    descriptive = metrics["descriptive_metrics"]
    descriptive_full = descriptive["full_window"]
    descriptive_metrics = descriptive_full["metrics"]

    legacy_correlation_acceptance = [
        AcceptanceCriterionStatus(
            name="false_negative_rate",
            target="< 0.02",
            actual=float(metrics.get("false_negative_rate", 0.0)),
            passed=float(metrics.get("false_negative_rate", 0.0)) < 0.02,
        ),
        AcceptanceCriterionStatus(
            name="spearman_l2_l4",
            target="> 0.6",
            actual=float(metrics.get("spearman_correlation", 0.0)),
            passed=float(metrics.get("spearman_correlation", 0.0)) > 0.6,
        ),
    ]

    descriptive_acceptance: list[AcceptanceCriterionStatus] = []
    for name, metric_key, target in (
        (
            "false_omission_rate_descriptive",
            "false_omission_rate",
            "Observed-pair description only; no population threshold",
        ),
        (
            "false_negative_rate_descriptive",
            "false_negative_rate",
            "Observed-pair description only; no population threshold",
        ),
        (
            "spearman_correlation_descriptive",
            "spearman_correlation",
            "Observed-pair description only; no population threshold",
        ),
    ):
        metric = descriptive_metrics[metric_key]
        metric_status = str(metric.get("status", "unavailable"))
        actual_value = metric.get("value")
        actual = (
            float(actual_value)
            if metric_status == "observed" and actual_value is not None
            else None
        )
        note_parts = [
            f"{metric_status}: {metric.get('reason') or 'observed paired records'}",
            f"qualification={descriptive['qualification_status']}:{descriptive['qualification_reason']}",
        ]
        if "numerator" in metric and "denominator" in metric:
            note_parts.append(f"n={metric['numerator']}/{metric['denominator']}")
        elif "paired_record_count" in metric:
            note_parts.append(f"paired_records={metric['paired_record_count']}")
        descriptive_acceptance.append(
            AcceptanceCriterionStatus(
                name=name,
                target=target,
                actual=actual,
                passed=None,
                note="; ".join(note_parts),
            )
        )

    acceptance_criteria = [
        *descriptive_acceptance,
        AcceptanceCriterionStatus(
            name="expensive_stage_load_reduction",
            target="> 0.5",
            actual=expensive_stage_load_reduction,
            passed=(
                None
                if expensive_stage_load_reduction is None
                else expensive_stage_load_reduction > 0.5
            ),
            note=(
                "No burn-in or operational evaluation totals available."
                if expensive_stage_load_reduction is None
                else None
            ),
        ),
        AcceptanceCriterionStatus(
            name="sentinel_pass_rate",
            target="> 0.95",
            actual=None if sentinel_pass_rate is None else float(sentinel_pass_rate),
            passed=None if sentinel_pass_rate is None else float(sentinel_pass_rate) > 0.95,
            note="Sentinel set missing." if sentinel_pass_rate is None else None,
        ),
    ]

    recommended_actions = _recommended_actions(alerts, gaps)
    sentinel_health = {
        "configured_injection_rate": (
            None if sentinel_set is None else sentinel_set.injection_rate
        ),
        "configured_pass_rate_floor": (
            None if sentinel_set is None else sentinel_set.pass_rate_floor
        ),
        "observed_pass_rate": None if sentinel_pass_rate is None else float(sentinel_pass_rate),
        "observation_count": len(observations),
    }

    return FunnelCalibrationReport(
        schema_version="1.2",
        current_mode=str(metrics.get("routing_mode", "normal")),
        gaps=gaps,
        routing_health={
            "sample_count": metrics.get("sample_count", 0),
            "rolling_sample_count": metrics.get("rolling_sample_count", 0),
            "false_positive_rate": metrics.get("false_positive_rate", 0.0),
            "false_negative_rate": metrics.get("false_negative_rate", 0.0),
            "spearman_correlation": metrics.get("spearman_correlation", 0.0),
            "rolling_spearman_correlation": metrics.get("rolling_spearman_correlation", 0.0),
            "promotion_ban_active": metrics.get("promotion_ban_active", False),
            "legacy_metrics_v1": metrics["legacy_metrics_v1"],
            "descriptive_metrics": descriptive,
        },
        expensive_stage_load_reduction=expensive_stage_load_reduction,
        sentinel_health=sentinel_health,
        top_lessons=top_lessons,
        recommended_actions=recommended_actions,
        acceptance_criteria=acceptance_criteria,
        legacy_correlation_acceptance_v1=legacy_correlation_acceptance,
        drift_alerts=alerts,
        metadata={
            "burn_in_present": burn_in_report is not None,
            "lesson_pattern_count": len(top_lessons),
            "correlation_tracker_snapshot": tracker.to_snapshot().model_dump(mode="json"),
        },
    )


def render_calibration_report(
    report: FunnelCalibrationReport,
    *,
    format: str = "json",
) -> str:
    """Render calibration report as JSON or Markdown."""

    report = FunnelCalibrationReport.model_validate(report.model_dump(mode="python"))
    normalized = format.strip().lower()
    if normalized == "json":
        return report.model_dump_json(indent=2, exclude_none=True)
    if normalized != "md":
        raise ValueError(f"Unsupported calibration report format: {format}")

    lines = [
        "# Funnel Calibration Report",
        "",
        f"- Mode: `{report.current_mode}`",
        f"- Gaps: {', '.join(report.gaps) if report.gaps else 'none'}",
        f"- Sample count: {report.routing_health.get('sample_count', 0)}",
        f"- Legacy Spearman v1: {float(report.routing_health.get('spearman_correlation', 0.0)):.3f}",
        f"- Legacy false-negative rate v1: {float(report.routing_health.get('false_negative_rate', 0.0)):.3f}",
        "",
        (
            "## Current Acceptance Criteria"
            if report.schema_version == "1.2"
            else "## Acceptance Criteria"
        ),
    ]
    if report.schema_version == "1.2":
        descriptive = DescriptiveCorrelationMetricsV2.model_validate(
            report.routing_health["descriptive_metrics"]
        )
        false_omission = descriptive.full_window.metrics.false_omission_rate
        rate_value = false_omission.value
        formatted_rate = "n/a" if rate_value is None else f"{float(rate_value):.3f}"
        lines.insert(
            6,
            "- Observed-pair false omission rate v2: "
            f"{formatted_rate} ({false_omission.status}; "
            f"qualification={descriptive.qualification_status}:{descriptive.qualification_reason})",
        )
    for criterion in report.acceptance_criteria:
        status = (
            "PASS" if criterion.passed is True else "FAIL" if criterion.passed is False else "GAP"
        )
        actual = "n/a" if criterion.actual is None else f"{criterion.actual:.4f}"
        lines.append(f"- {criterion.name}: {status} (target {criterion.target}, actual {actual})")
    if report.schema_version == "1.2" and report.legacy_correlation_acceptance_v1:
        lines.extend(
            [
                "",
                "## Historical Correlation Acceptance (legacy v1; retained for compatibility, not current evidence)",
            ]
        )
        for criterion in report.legacy_correlation_acceptance_v1:
            status = (
                "PASS"
                if criterion.passed is True
                else "FAIL"
                if criterion.passed is False
                else "GAP"
            )
            actual = "n/a" if criterion.actual is None else f"{criterion.actual:.4f}"
            lines.append(
                f"- {criterion.name}: {status} (target {criterion.target}, actual {actual})"
            )
    lines.append("")
    lines.append("## Sentinel Health")
    lines.append(f"- Observed pass rate: {report.sentinel_health.get('observed_pass_rate', 'n/a')}")
    lines.append(
        f"- Configured floor: {report.sentinel_health.get('configured_pass_rate_floor', 'n/a')}"
    )
    lines.append("")
    lines.append("## Top Lessons")
    if report.top_lessons:
        for lesson in report.top_lessons:
            historical_confidence = (
                lesson.historical_confidence
                if lesson.historical_confidence is not None
                else lesson.confidence
            )
            historical_trust = lesson.historical_trust_level or lesson.trust_level
            assessment = "effective grade unavailable"
            if lesson.grade_basis == "current_effective":
                assert lesson.effective_as_of is not None
                assert lesson.evidence_anchor is not None
                assessment = (
                    f"effective grade {lesson.confidence:g} / {lesson.trust_level.value} "
                    f"as of {lesson.effective_as_of.isoformat()}, "
                    f"evidence anchor {lesson.evidence_anchor.isoformat()}"
                )
            lines.append(
                f"- [{lesson.stage_name}] {lesson.summary} "
                f"(occurrences={lesson.occurrence_count}, failure_type={lesson.failure_type}, "
                f"{assessment}, historical grade {historical_confidence:g} / {historical_trust.value})"
            )
    else:
        lines.append("- none")
    lines.append("")
    lines.append("## Recommended Actions")
    if report.recommended_actions:
        for action in report.recommended_actions:
            lines.append(f"- {action}")
    else:
        lines.append("- none")
    return "\n".join(lines)


def load_funnel_calibration_report(
    store: FileSystemCAS,
    ref: ArtifactRef | str,
) -> FunnelCalibrationReport:
    """Load the selected report with its matching manifest and payload versions."""
    manifest, _ = read_core_manifest_profile(store, ref)
    schema = manifest.artifact_schema
    if (
        manifest.kind != _CALIBRATION_REPORT_KIND
        or manifest.media_type != "application/json"
        or schema is None
        or schema.name != _CALIBRATION_REPORT_SCHEMA.name
        or schema.version not in {"1.0", "1.1", "1.2"}
    ):
        raise ValueError("calibration_report_manifest_schema_mismatch")
    selected_ref = artifact_ref_for_manifest(manifest)
    report = FunnelCalibrationReport.model_validate(load_core_json_artifact(store, selected_ref))
    if report.schema_version != schema.version:
        raise ValueError("calibration_report_payload_schema_mismatch")
    return report


def _resolve_top_lessons(
    source: LessonRegistry | LessonIndexSnapshot | None,
    *,
    context: TransferContext | None,
    as_of: datetime | None,
) -> list[LessonPattern]:
    if source is None:
        return []
    if isinstance(source, LessonRegistry):
        return source.top_patterns(limit=5, context=context, as_of=as_of)
    return LessonRegistry.historical_patterns(source, limit=5, context=context, as_of=as_of)


def _recommended_actions(alerts: list[DriftAlert], gaps: list[str]) -> list[str]:
    actions: list[str] = []
    for alert in alerts:
        if alert.recommended_action and alert.recommended_action not in actions:
            actions.append(alert.recommended_action)
    for gap in gaps:
        if gap == "missing_burn_in":
            actions.append("Run calibration burn-in to seed lessons and tracker baselines.")
        elif gap == "missing_sentinels":
            actions.append("Attach a SentinelSet and begin mandatory sentinel injection.")
        elif gap == "insufficient_correlation_window":
            actions.append("Collect more Level 2/Level 4 paired evaluations before trusting VOI.")
    return actions


__all__ = [
    "AcceptanceCriterionStatus",
    "FunnelCalibrationReport",
    "build_calibration_report",
    "load_funnel_calibration_report",
    "persist_funnel_calibration_report",
    "render_calibration_report",
]
