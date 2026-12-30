"""Public search stages module API."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from math import isclose, isfinite
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.common.logger import get_logger
from polisyos.core.artifacts.manifest import ArtifactRef, InputRef, SchemaInfo
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.canon import CanonSpec
from polisyos.scientist.methods.search.objective import (
    ObjectiveScoreAdmission as ObjectiveScoreAdmission,
)
from polisyos.scientist.methods.search.objective import (
    ObjectiveScoreAssessment as ObjectiveScoreAssessment,
)
from polisyos.scientist.methods.search.objective import (
    ObjectiveScoreStatus,
    _apply_default_search_objective_limitations,
    _assess_default_search_objective,
    reconcile_objective_score_assessment,
)
from polisyos.scientist.methods.search.stage_contracts import SearchStage, StageResult
from polisyos.scientist.orchestration.workflows.engine_base import WorkflowEngine

logger = get_logger(__name__)


class CheapStage(SearchStage):
    """
    Stage A: Fast, cheap evaluation using heuristics/surrogate.

    Purpose:
        Filter obviously bad candidates before expensive Foundry runs.
    """

    def __init__(
        self,
        threshold: float | None = None,
        enable_parameter_checks: bool = True,
        enable_structure_checks: bool = True,
    ):
        from polisyos.scientist.methods.autotune.cheap_stage import (
            resolve_cheap_stage_threshold,
        )

        self._threshold = resolve_cheap_stage_threshold(threshold)
        self._param_checks = enable_parameter_checks
        self._struct_checks = enable_structure_checks

    @property
    def stage_name(self) -> str:
        return "cheap"

    def evaluate(
        self,
        candidate: dict[str, Any],
        context: dict[str, Any],
    ) -> StageResult:
        start = datetime.now(UTC)

        issues: list[str] = []
        score = 0.0

        semantic = candidate.get("semantic", {})
        interventions = semantic.get("interventions", [])

        if self._struct_checks:
            score += self._check_structure(candidate, issues)

        if self._param_checks:
            score += self._check_parameters(interventions, issues)

        duration = (datetime.now(UTC) - start).total_seconds()
        is_promising = score < self._threshold

        if not is_promising:
            logger.debug(
                f"CheapStage rejected candidate: score={score:.4f}, "
                f"threshold={self._threshold}, issues={issues}"
            )

        return StageResult(
            policy_candidate=candidate,
            objective_value=score,
            is_promising=is_promising,
            stage_name=self.stage_name,
            duration_seconds=duration,
            predicted_score=score,
        )

    def _check_structure(
        self,
        candidate: dict[str, Any],
        issues: list[str],
    ) -> float:
        """Check policy structure completeness."""
        score = 0.0

        if "semantic" not in candidate:
            issues.append("Missing 'semantic' layer")
            score += 0.3

        semantic = candidate.get("semantic", {})

        if not semantic.get("interventions"):
            issues.append("No interventions defined")
            score += 0.2

        if not semantic.get("objectives"):
            issues.append("No objectives defined")
            score += 0.1

        return score

    def _check_parameters(
        self,
        interventions: list[dict[str, Any]],
        issues: list[str],
    ) -> float:
        """Check parameter sanity."""
        score = 0.0

        for i, intervention in enumerate(interventions):
            params = intervention.get("parameters", {})

            for key, value in params.items():
                if not isinstance(value, (int, float)):
                    continue

                if value != value:
                    issues.append(f"Intervention {i}: NaN value for {key}")
                    score += 0.5

                if abs(value) == float("inf"):
                    issues.append(f"Intervention {i}: Infinite value for {key}")
                    score += 0.5

                if "rate" in key.lower() or "tax" in key.lower():
                    if value < 0 or value > 1:
                        issues.append(f"Intervention {i}: {key}={value} outside [0,1]")
                        score += 0.5

                if abs(value) > 1e6:
                    issues.append(f"Intervention {i}: Extreme value {key}={value}")
                    score += 0.1

        return score


class ExpensiveStage(SearchStage):
    """
    Stage B: Full Foundry simulation.

    Purpose:
        Run complete simulation workflow for accurate evaluation.
        Only executed for candidates that pass Stage A.
    """

    def __init__(
        self,
        workflow_engine: WorkflowEngine,
        *,
        expected_objective_unit: str | None = None,
    ):
        self._engine = workflow_engine
        self._expected_objective_unit = expected_objective_unit

    @property
    def stage_name(self) -> str:
        return "expensive"

    def evaluate(
        self,
        candidate: dict[str, Any],
        context: dict[str, Any],
    ) -> StageResult:
        start = datetime.now(UTC)

        initial_state = {
            "ir": candidate,
            "user_request": context.get("user_request", ""),
            "optimize": True,
            **{
                k: v
                for k, v in context.items()
                if k not in ("ir", "user_request") and not k.startswith("_funnel_")
            },
        }

        try:
            result = self._engine.run(initial_state)
        except Exception as exc:
            logger.error(f"ExpensiveStage workflow failed: {exc}")
            return StageResult(
                policy_candidate=candidate,
                objective_value=None,
                is_promising=False,
                score_status=ObjectiveScoreStatus.UNAVAILABLE,
                stage_name=self.stage_name,
                duration_seconds=(datetime.now(UTC) - start).total_seconds(),
                feedback={"verdict": "REJECT", "issues": [{"message": str(exc)}]},
            )

        duration = (datetime.now(UTC) - start).total_seconds()

        sim_results = result.get("simulation_results", {})
        selected_period_ref = context.get("selected_period_deficit_projection_ref")
        if (
            selected_period_ref is not None
            and isinstance(sim_results, dict)
            and "selected_period_deficit_projection_ref" not in sim_results
        ):
            sim_results = {
                **sim_results,
                "selected_period_deficit_projection_ref": selected_period_ref.model_dump(
                    mode="json"
                ),
            }
        feedback = result.get("feedback", {})
        feedback = dict(feedback) if isinstance(feedback, dict) else {}
        verdict = feedback.get("verdict", "UNKNOWN")

        from polisyos.scientist.nodes.builtins.decide.policy_runtime_method_metrics import (
            admit_funnel_method_metric_objective_score,
        )

        method_metric_admission = admit_funnel_method_metric_objective_score(context)
        if method_metric_admission is None:
            objective_assessment = _assess_default_search_objective(
                sim_results,
                expected_unit=self._expected_objective_unit,
                selected_period_deficit_projection_ref=selected_period_ref,
                owner_context=context.get("store"),
            )
            candidate_score_assessment = objective_assessment.candidate_score_assessment
            score_admission = (
                reconcile_objective_score_assessment(
                    candidate_score_assessment,
                    sim_results,
                    reported_status=candidate_score_assessment.status,
                    reported_value=candidate_score_assessment.value,
                    owner_context=context.get("store"),
                )
                if candidate_score_assessment.status is ObjectiveScoreStatus.AVAILABLE
                else None
            )
            score_status = (
                candidate_score_assessment.status
                if score_admission is None
                else score_admission.status
            )
            objective = (
                score_admission.recomputed_assessment.value
                if score_admission is not None
                and score_status is ObjectiveScoreStatus.AVAILABLE
                and score_admission.recomputed_assessment is not None
                else None
            )
            _apply_default_search_objective_limitations(feedback, objective_assessment)
            feedback["objective_score_status"] = score_status.value
        else:
            score_admission = method_metric_admission
            objective_assessment = None
            candidate_score_assessment = score_admission.reported_assessment
            score_status = score_admission.status
            objective = (
                score_admission.recomputed_assessment.value
                if score_status is ObjectiveScoreStatus.AVAILABLE
                and score_admission.recomputed_assessment is not None
                else None
            )
            feedback["completed_method_metric_objective_score"] = {
                "status": score_status.value,
                "reason": score_admission.reason,
            }
        is_promising = verdict == "APPROVE" and score_status is ObjectiveScoreStatus.AVAILABLE
        if verdict == "APPROVE" and score_status is not ObjectiveScoreStatus.AVAILABLE:
            feedback["selected_objective_admission"] = score_status.value

        return StageResult(
            policy_candidate=candidate,
            objective_value=objective,
            is_promising=is_promising,
            score_status=score_status,
            score_assessment=candidate_score_assessment,
            score_admission=score_admission,
            stage_name=self.stage_name,
            duration_seconds=duration,
            simulation_results=sim_results,
            feedback=feedback,
            actual_score=objective,
        )

    def _compute_default_objective(self, results: dict[str, Any]) -> float | None:
        """Compute the existing scalar objective using supplied fiscal aliases."""
        assessment = _assess_default_search_objective(
            results, expected_unit=self._expected_objective_unit
        )
        return assessment.objective_value


# ─────────────────────────────────────────────────────────────────────────────
# Correlation Tracking (Risk Mitigation B)
# ─────────────────────────────────────────────────────────────────────────────


@dataclass
class CorrelationRecord:
    """Record for tracking cheap-to-expensive calibration health."""

    candidate_hash: str
    stage_a_score: float
    stage_b_score: float
    stage_a_passed: bool
    stage_b_approved: bool
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))
    is_sentinel: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DriftAlert:
    """Structured calibration alert emitted by the tracker."""

    code: str
    severity: str
    message: str
    metrics: dict[str, Any] = field(default_factory=dict)
    recommended_action: str | None = None


def _is_finite_correlation_score(value: object) -> bool:
    """Return whether a score is a finite real scalar rather than a bool or sentinel."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return isfinite(value)
    except OverflowError:
        return False


class CorrelationRecordSnapshot(BaseModel):
    """Serializable snapshot record for correlation tracker persistence."""

    model_config = ConfigDict(extra="forbid")

    candidate_hash: str
    stage_a_score: float = Field(allow_inf_nan=False)
    stage_b_score: float = Field(allow_inf_nan=False)
    stage_a_passed: bool
    stage_b_approved: bool
    timestamp: datetime
    is_sentinel: bool = False
    metadata: dict[str, Any] = Field(default_factory=dict)


class CorrelationTrackerSnapshot(BaseModel):
    """Serializable tracker snapshot used by burn-in/reporting helpers."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = Field(default="1.0", pattern=r"^\d+\.\d+$")
    max_records: int = Field(ge=1)
    drift_window_size: int = Field(ge=2)
    spearman_warning_threshold: float
    promotion_ban_threshold: float
    false_negative_ceiling: float
    sentinel_pass_floor: float
    records: list[CorrelationRecordSnapshot] = Field(default_factory=list)


class LegacyCorrelationDefinitionsV1(BaseModel):
    """Historical metric names and formulas retained without reinterpretation."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    false_positive_rate: Literal["FP/(TP+FP) [legacy false discovery rate]"]
    true_positive_rate: Literal["TP/(TP+FP) [legacy precision]"]
    false_negative_rate: Literal["FN/(FN+TN) [legacy false omission rate]"]
    spearman_correlation: Literal["legacy 0.0 for short windows or constant ranks"]


class LegacyCorrelationWindowBasisV1(BaseModel):
    """Historical window selection for the legacy correlation fields."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    false_positive_rate: Literal["full_window"]
    true_positive_rate: Literal["full_window"]
    false_negative_rate: Literal["rolling_window"]
    spearman_correlation: Literal["full_window"]


class LegacyCorrelationMetricsV1(BaseModel):
    """Typed compatibility projection for historical correlation fields."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    contract_version: Literal["1.0"]
    definitions: LegacyCorrelationDefinitionsV1
    window_basis: LegacyCorrelationWindowBasisV1
    false_positive_rate: float = Field(ge=0.0, le=1.0, allow_inf_nan=False)
    true_positive_rate: float = Field(ge=0.0, le=1.0, allow_inf_nan=False)
    false_negative_rate: float = Field(ge=0.0, le=1.0, allow_inf_nan=False)
    spearman_correlation: float = Field(ge=-1.0, le=1.0, allow_inf_nan=False)


class CorrelationConfusionCountsV2(BaseModel):
    """Strict observed confusion counts in a descriptive correlation window."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    true_positive: int = Field(ge=0)
    false_positive: int = Field(ge=0)
    false_negative: int = Field(ge=0)
    true_negative: int = Field(ge=0)


class CorrelationRateMetricV2(BaseModel):
    """A descriptive rate with an explicit numerator, denominator and availability."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    value: float | None = Field(default=None, ge=0.0, le=1.0, allow_inf_nan=False)
    numerator: int = Field(ge=0)
    denominator: int = Field(ge=0)
    status: Literal["observed", "unavailable"]
    reason: Literal["zero_denominator"] | None
    formula: Literal[
        "FP/(TP+FP)",
        "TP/(TP+FP)",
        "FN/(FN+TN)",
        "TN/(FN+TN)",
        "FP/(FP+TN)",
        "TP/(TP+FN)",
        "FN/(TP+FN)",
    ]

    @model_validator(mode="after")
    def _validate_denominator(self) -> CorrelationRateMetricV2:
        if self.numerator > self.denominator:
            raise ValueError("correlation rate numerator exceeds denominator")
        if self.denominator == 0:
            if (
                self.status != "unavailable"
                or self.value is not None
                or self.reason != "zero_denominator"
            ):
                raise ValueError("zero-denominator correlation rate must be unavailable")
            return self
        expected = self.numerator / self.denominator
        if (
            self.status != "observed"
            or self.value is None
            or self.reason is not None
            or not isclose(self.value, expected, rel_tol=1e-12, abs_tol=1e-12)
        ):
            raise ValueError("observed correlation rate does not match its denominator")
        return self


class CorrelationSpearmanMetricV2(BaseModel):
    """Spearman observation with short and constant windows explicitly unavailable."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    value: float | None = Field(default=None, ge=-1.0, le=1.0, allow_inf_nan=False)
    paired_record_count: int = Field(ge=0)
    status: Literal["observed", "insufficient_window", "undefined_variation"]
    reason: str | None

    @model_validator(mode="after")
    def _validate_availability(self) -> CorrelationSpearmanMetricV2:
        if self.paired_record_count < 3:
            if (
                self.status != "insufficient_window"
                or self.value is not None
                or self.reason != "fewer_than_3_paired_records"
            ):
                raise ValueError("short-window Spearman must be explicitly unavailable")
        elif self.status == "observed":
            if self.value is None or self.reason is not None:
                raise ValueError("observed Spearman requires a finite value without a reason")
        elif self.status == "undefined_variation":
            if self.value is not None or not (
                self.reason
                and self.reason.startswith("constant_rank_input:")
                and set(self.reason.removeprefix("constant_rank_input:").split(","))
                <= {"stage_a_score", "stage_b_score"}
            ):
                raise ValueError("constant-rank Spearman must be explicitly unavailable")
        else:
            raise ValueError("Spearman status is inconsistent with the window size")
        return self


class CorrelationWindowMetricSetV2(BaseModel):
    """Named descriptive metrics for one paired-record window."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    false_discovery_rate: CorrelationRateMetricV2
    precision: CorrelationRateMetricV2
    false_omission_rate: CorrelationRateMetricV2
    negative_predictive_value: CorrelationRateMetricV2
    false_positive_rate: CorrelationRateMetricV2
    true_positive_rate: CorrelationRateMetricV2
    false_negative_rate: CorrelationRateMetricV2
    spearman_correlation: CorrelationSpearmanMetricV2


class CorrelationWindowMetricsV2(BaseModel):
    """Validated window-level correlation projections."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    paired_record_count: int = Field(ge=0)
    confusion_counts: CorrelationConfusionCountsV2
    metrics: CorrelationWindowMetricSetV2

    @model_validator(mode="after")
    def _validate_rates_and_counts(self) -> CorrelationWindowMetricsV2:
        counts = self.confusion_counts
        if (
            counts.true_positive
            + counts.false_positive
            + counts.false_negative
            + counts.true_negative
            != self.paired_record_count
        ):
            raise ValueError("correlation confusion counts do not match paired records")
        expected = {
            "false_discovery_rate": (
                counts.false_positive,
                counts.true_positive + counts.false_positive,
                "FP/(TP+FP)",
            ),
            "precision": (
                counts.true_positive,
                counts.true_positive + counts.false_positive,
                "TP/(TP+FP)",
            ),
            "false_omission_rate": (
                counts.false_negative,
                counts.false_negative + counts.true_negative,
                "FN/(FN+TN)",
            ),
            "negative_predictive_value": (
                counts.true_negative,
                counts.false_negative + counts.true_negative,
                "TN/(FN+TN)",
            ),
            "false_positive_rate": (
                counts.false_positive,
                counts.false_positive + counts.true_negative,
                "FP/(FP+TN)",
            ),
            "true_positive_rate": (
                counts.true_positive,
                counts.true_positive + counts.false_negative,
                "TP/(TP+FN)",
            ),
            "false_negative_rate": (
                counts.false_negative,
                counts.true_positive + counts.false_negative,
                "FN/(TP+FN)",
            ),
        }
        for name, (numerator, denominator, formula) in expected.items():
            metric = getattr(self.metrics, name)
            if (metric.numerator, metric.denominator, metric.formula) != (
                numerator,
                denominator,
                formula,
            ):
                raise ValueError(f"{name} does not match its confusion-count denominator")
        spearman = self.metrics.spearman_correlation
        if spearman.paired_record_count != self.paired_record_count:
            raise ValueError("Spearman window count does not match paired records")
        return self


class DescriptiveCorrelationMetricsV2(BaseModel):
    """Versioned descriptive metrics that do not qualify population performance."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    contract_version: Literal["2.0"]
    evidence_scope: Literal["observed_paired_records"]
    qualification_status: Literal["insufficient_evidence"]
    qualification_reason: Literal["sampling_design_not_established"]
    full_window: CorrelationWindowMetricsV2
    rolling_window: CorrelationWindowMetricsV2


class CorrelationTracker:
    """
    Tracks correlation between Stage A predictions and expensive-stage truth.

    Keeps the legacy CheapStage tuning API intact while adding drift alerts,
    rolling-window analysis, and optional sentinel monitoring for the funnel.
    """

    def __init__(
        self,
        max_records: int = 1000,
        *,
        drift_window_size: int = 20,
        spearman_warning_threshold: float = 0.6,
        promotion_ban_threshold: float = 0.5,
        false_negative_ceiling: float = 0.02,
        sentinel_pass_floor: float = 0.9,
    ):
        self._records: list[CorrelationRecord] = []
        self._max_records = max_records
        self._drift_window_size = max(2, int(drift_window_size))
        self._spearman_warning_threshold = float(spearman_warning_threshold)
        self._promotion_ban_threshold = float(promotion_ban_threshold)
        self._false_negative_ceiling = float(false_negative_ceiling)
        self._sentinel_pass_floor = float(sentinel_pass_floor)

    @property
    def record_count(self) -> int:
        return len(self._records)

    def record(
        self,
        stage_a_result: StageResult,
        stage_b_result: StageResult | None,
        candidate_hash: str,
        *,
        is_sentinel: bool = False,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Record a correlation data point."""
        if stage_b_result is None:
            return

        stage_a_score = (
            stage_a_result.predicted_score
            if stage_a_result.predicted_score is not None
            else stage_a_result.objective_value
        )
        stage_b_score = (
            stage_b_result.actual_score
            if stage_b_result.actual_score is not None
            else stage_b_result.objective_value
        )
        if not _is_finite_correlation_score(stage_a_score) or not _is_finite_correlation_score(
            stage_b_score
        ):
            return

        record = CorrelationRecord(
            candidate_hash=candidate_hash,
            stage_a_score=float(stage_a_score),
            stage_b_score=float(stage_b_score),
            stage_a_passed=stage_a_result.is_promising,
            stage_b_approved=stage_b_result.is_promising,
            is_sentinel=bool(is_sentinel),
            metadata=dict(metadata or {}),
        )

        self._records.append(record)

        if len(self._records) > self._max_records:
            self._records = self._records[-self._max_records :]

    def false_negative_rate(
        self,
        *,
        window_size: int | None = None,
    ) -> float:
        """Return legacy FN/(FN+TN) under the historical false-negative method name."""
        records = self._window(window_size)
        rejected = [record for record in records if not record.stage_a_passed]
        if not rejected:
            return 0.0
        false_negatives = sum(1 for record in rejected if record.stage_b_approved)
        return false_negatives / len(rejected)

    def sentinel_pass_rate(
        self,
        *,
        window_size: int | None = None,
    ) -> float | None:
        records = [record for record in self._window(window_size) if record.is_sentinel]
        if not records:
            return None
        passed = sum(1 for record in records if record.stage_a_passed)
        return passed / len(records)

    def drift_alerts(
        self,
        *,
        window_size: int | None = None,
    ) -> list[DriftAlert]:
        records = self._window(window_size)
        if not records:
            # No observations are an unestablished calibration state, not a
            # measured zero-correlation drift event.
            return []
        metrics = self._metrics_for_records(records)
        sentinel_pass_rate = self.sentinel_pass_rate(window_size=len(records))
        alerts: list[DriftAlert] = []

        spearman_observation = self._descriptive_metrics_for_records(records)["metrics"][
            "spearman_correlation"
        ]
        if spearman_observation["status"] != "observed":
            alerts.append(
                DriftAlert(
                    code="CALIBRATION_INSUFFICIENT_EVIDENCE",
                    severity="warning",
                    message="Correlation calibration cannot be measured from this window.",
                    metrics={
                        "paired_record_count": spearman_observation["paired_record_count"],
                        "spearman_status": spearman_observation["status"],
                        "spearman_reason": spearman_observation["reason"],
                    },
                    recommended_action=(
                        "Collect paired evaluations with score variation before enabling VOI routing."
                    ),
                )
            )
        else:
            spearman = float(spearman_observation["value"])
            if spearman < self._promotion_ban_threshold:
                alerts.append(
                    DriftAlert(
                        code="PROMOTION_BAN",
                        severity="critical",
                        message="Cheap-to-expensive correlation dropped below promotion-ban threshold.",
                        metrics={"spearman_correlation": spearman},
                        recommended_action="Disable promotions and run calibration burn-in.",
                    )
                )
            elif spearman < self._spearman_warning_threshold:
                alerts.append(
                    DriftAlert(
                        code="CALIBRATION_DRIFT",
                        severity="warning",
                        message="Cheap-to-expensive correlation dropped below warning threshold.",
                        metrics={"spearman_correlation": spearman},
                        recommended_action=(
                            "Disable VOI and route survivors sequentially through medium fidelity."
                        ),
                    )
                )

        false_negative_rate = float(metrics.get("false_negative_rate", 0.0))
        if false_negative_rate > self._false_negative_ceiling:
            alerts.append(
                DriftAlert(
                    code="FALSE_NEGATIVE_SPIKE",
                    severity="warning",
                    message="False-negative rate exceeded the configured ceiling.",
                    metrics={"false_negative_rate": false_negative_rate},
                    recommended_action="Recalibrate cheap-stage rejection thresholds.",
                )
            )

        if sentinel_pass_rate is not None and float(sentinel_pass_rate) < self._sentinel_pass_floor:
            alerts.append(
                DriftAlert(
                    code="SENTINEL_FAILURE",
                    severity="warning",
                    message="Sentinel pass rate dropped below the configured floor.",
                    metrics={"sentinel_pass_rate": sentinel_pass_rate},
                    recommended_action=(
                        "Inject calibration sentinels and inspect recent regressions."
                    ),
                )
            )

        return alerts

    def promotion_ban_active(self, *, window_size: int | None = None) -> bool:
        return any(
            alert.code == "PROMOTION_BAN" for alert in self.drift_alerts(window_size=window_size)
        )

    def routing_mode(self, *, window_size: int | None = None) -> str:
        if not self._records:
            # Keep the explicit no-promotion route aligned with compute_metrics
            # while reporting the reason as not-established rather than drift.
            return "no_promotion"
        spearman = self._descriptive_metrics_for_records(self._window(window_size))["metrics"][
            "spearman_correlation"
        ]
        if spearman["status"] != "observed":
            return "no_promotion"
        if self.promotion_ban_active(window_size=window_size):
            return "no_promotion"
        if self.drift_alerts(window_size=window_size):
            return "conservative_routing"
        return "normal"

    def compute_metrics(
        self,
        *,
        window_size: int | None = None,
    ) -> dict[str, Any]:
        """Compute legacy projections plus versioned descriptive observations."""
        if not self._records:
            legacy_metrics = self._metrics_for_records([])
            return {
                "sample_count": 0,
                **legacy_metrics,
                "rolling_window_size": 0,
                "rolling_sample_count": 0,
                "rolling_spearman_correlation": 0.0,
                "sentinel_pass_rate": None,
                "alert_count": 0,
                "promotion_ban_active": False,
                "calibration_state": "not_established",
                "routing_mode": self.routing_mode(window_size=window_size),
                "legacy_metrics_v1": self._legacy_metrics_projection(
                    full_metrics=legacy_metrics,
                    rolling_metrics=legacy_metrics,
                ),
                "descriptive_metrics": self._descriptive_metrics_projection(
                    full_window=[],
                    rolling_window=[],
                ),
            }

        full_metrics = self._metrics_for_records(self._records)
        window_records = self._window(window_size)
        rolling_metrics = self._metrics_for_records(window_records)
        descriptive = self._descriptive_metrics_projection(
            full_window=self._records,
            rolling_window=window_records,
        )
        alerts = self.drift_alerts(window_size=len(window_records))
        sentinel_rate = self.sentinel_pass_rate(window_size=len(window_records))

        return {
            "sample_count": len(self._records),
            "false_positive_rate": full_metrics["false_positive_rate"],
            "true_positive_rate": full_metrics["true_positive_rate"],
            "spearman_correlation": full_metrics["spearman_correlation"],
            "false_negative_rate": rolling_metrics["false_negative_rate"],
            "rolling_window_size": self._drift_window_size,
            "rolling_sample_count": len(window_records),
            "rolling_spearman_correlation": rolling_metrics["spearman_correlation"],
            "sentinel_pass_rate": sentinel_rate,
            "alert_count": len(alerts),
            "promotion_ban_active": any(alert.code == "PROMOTION_BAN" for alert in alerts),
            "calibration_state": (
                "observed"
                if descriptive["rolling_window"]["metrics"]["spearman_correlation"]["status"]
                == "observed"
                else "not_established"
            ),
            "routing_mode": self.routing_mode(window_size=window_size),
            "legacy_metrics_v1": self._legacy_metrics_projection(
                full_metrics=full_metrics,
                rolling_metrics=rolling_metrics,
            ),
            "descriptive_metrics": descriptive,
        }

    @staticmethod
    def _legacy_metrics_projection(
        *,
        full_metrics: dict[str, float],
        rolling_metrics: dict[str, float],
    ) -> dict[str, Any]:
        """Name historical formulas and window semantics without reinterpreting them."""
        payload = {
            "contract_version": "1.0",
            "definitions": {
                "false_positive_rate": "FP/(TP+FP) [legacy false discovery rate]",
                "true_positive_rate": "TP/(TP+FP) [legacy precision]",
                "false_negative_rate": "FN/(FN+TN) [legacy false omission rate]",
                "spearman_correlation": "legacy 0.0 for short windows or constant ranks",
            },
            "window_basis": {
                "false_positive_rate": "full_window",
                "true_positive_rate": "full_window",
                "false_negative_rate": "rolling_window",
                "spearman_correlation": "full_window",
            },
            "false_positive_rate": full_metrics["false_positive_rate"],
            "true_positive_rate": full_metrics["true_positive_rate"],
            "false_negative_rate": rolling_metrics["false_negative_rate"],
            "spearman_correlation": full_metrics["spearman_correlation"],
        }
        return LegacyCorrelationMetricsV1.model_validate(payload).model_dump(mode="python")

    def records(self) -> list[CorrelationRecord]:
        return [replace(record, metadata=dict(record.metadata)) for record in self._records]

    def to_snapshot(self) -> CorrelationTrackerSnapshot:
        """Serialize tracker state for CAS-backed reporting workflows."""
        return CorrelationTrackerSnapshot(
            max_records=self._max_records,
            drift_window_size=self._drift_window_size,
            spearman_warning_threshold=self._spearman_warning_threshold,
            promotion_ban_threshold=self._promotion_ban_threshold,
            false_negative_ceiling=self._false_negative_ceiling,
            sentinel_pass_floor=self._sentinel_pass_floor,
            records=[
                CorrelationRecordSnapshot(
                    candidate_hash=record.candidate_hash,
                    stage_a_score=record.stage_a_score,
                    stage_b_score=record.stage_b_score,
                    stage_a_passed=record.stage_a_passed,
                    stage_b_approved=record.stage_b_approved,
                    timestamp=record.timestamp,
                    is_sentinel=record.is_sentinel,
                    metadata=dict(record.metadata),
                )
                for record in self._records
            ],
        )

    @classmethod
    def from_snapshot(
        cls,
        snapshot: CorrelationTrackerSnapshot | dict[str, Any],
    ) -> CorrelationTracker:
        """Restore tracker state from a serialized snapshot."""
        payload = (
            snapshot
            if isinstance(snapshot, CorrelationTrackerSnapshot)
            else CorrelationTrackerSnapshot.model_validate(snapshot)
        )
        tracker = cls(
            max_records=payload.max_records,
            drift_window_size=payload.drift_window_size,
            spearman_warning_threshold=payload.spearman_warning_threshold,
            promotion_ban_threshold=payload.promotion_ban_threshold,
            false_negative_ceiling=payload.false_negative_ceiling,
            sentinel_pass_floor=payload.sentinel_pass_floor,
        )
        tracker._records = [
            CorrelationRecord(
                candidate_hash=record.candidate_hash,
                stage_a_score=record.stage_a_score,
                stage_b_score=record.stage_b_score,
                stage_a_passed=record.stage_a_passed,
                stage_b_approved=record.stage_b_approved,
                timestamp=record.timestamp,
                is_sentinel=record.is_sentinel,
                metadata=dict(record.metadata),
            )
            for record in payload.records
        ]
        return tracker

    def persist_snapshot(
        self,
        store: FileSystemCAS,
        *,
        inputs: list[InputRef] | None = None,
    ) -> ArtifactRef:
        """Persist the tracker snapshot to CAS."""
        return store.put_json(
            self.to_snapshot(),
            PutOptions(
                kind="scientist.search.correlation_tracker",
                media_type="application/json",
                schema=SchemaInfo(
                    name="polisyos.scientist.search.CorrelationTrackerSnapshot",
                    version="1.0",
                ),
                inputs=list(inputs or []),
            ),
            canon_spec=CanonSpec(forbid_floats=False),
        )

    @classmethod
    def load_snapshot(
        cls,
        store: FileSystemCAS,
        ref: ArtifactRef | str,
    ) -> CorrelationTracker:
        """Load tracker state from CAS snapshot."""
        from polisyos.core.artifacts import load_core_json_artifact

        snapshot = CorrelationTrackerSnapshot.model_validate(load_core_json_artifact(store, ref))
        return cls.from_snapshot(snapshot)

    def to_jsonl_rows(self) -> list[dict[str, Any]]:
        return [
            {
                "candidate_hash": record.candidate_hash,
                "stage_a_score": record.stage_a_score,
                "stage_b_score": record.stage_b_score,
                "stage_a_passed": record.stage_a_passed,
                "stage_b_approved": record.stage_b_approved,
                "timestamp": record.timestamp.isoformat(),
                "is_sentinel": record.is_sentinel,
                "metadata": record.metadata,
            }
            for record in self._records
        ]

    def write_dataset(
        self,
        *,
        output_dir: Path | None = None,
        suite_id: str = "cheap_stage_correlation",
        suite_version: str = "1.0",
        holdout_fraction: float = 0.2,
    ):
        from polisyos.scientist.methods.autotune.cheap_stage import (
            write_correlation_dataset,
        )

        return write_correlation_dataset(
            self.to_jsonl_rows(),
            output_dir=output_dir,
            suite_id=suite_id,
            suite_version=suite_version,
            holdout_fraction=holdout_fraction,
        )

    def _window(self, window_size: int | None) -> list[CorrelationRecord]:
        resolved = self._drift_window_size if window_size is None else max(1, int(window_size))
        if len(self._records) <= resolved:
            return list(self._records)
        return self._records[-resolved:]

    def _metrics_for_records(self, records: list[CorrelationRecord]) -> dict[str, float]:
        if not records:
            return {
                "false_positive_rate": 0.0,
                "true_positive_rate": 0.0,
                "false_negative_rate": 0.0,
                "spearman_correlation": 0.0,
            }

        passed_a = [record for record in records if record.stage_a_passed]
        rejected_a = [record for record in records if not record.stage_a_passed]

        true_positives = sum(1 for record in passed_a if record.stage_b_approved)
        false_positives = sum(1 for record in passed_a if not record.stage_b_approved)
        false_negatives = sum(1 for record in rejected_a if record.stage_b_approved)

        fp_rate = false_positives / len(passed_a) if passed_a else 0.0
        tp_rate = true_positives / len(passed_a) if passed_a else 0.0
        fn_rate = false_negatives / len(rejected_a) if rejected_a else 0.0

        if len(records) > 2:
            a_scores = [record.stage_a_score for record in records]
            b_scores = [record.stage_b_score for record in records]
            correlation = self._spearman(a_scores, b_scores)
        else:
            correlation = 0.0

        return {
            "false_positive_rate": fp_rate,
            "true_positive_rate": tp_rate,
            "false_negative_rate": fn_rate,
            "spearman_correlation": correlation,
        }

    def _descriptive_metrics_projection(
        self,
        *,
        full_window: list[CorrelationRecord],
        rolling_window: list[CorrelationRecord],
    ) -> dict[str, Any]:
        """Return versioned descriptive metrics without population qualification."""
        payload = {
            "contract_version": "2.0",
            "evidence_scope": "observed_paired_records",
            "qualification_status": "insufficient_evidence",
            "qualification_reason": "sampling_design_not_established",
            "full_window": self._descriptive_metrics_for_records(full_window),
            "rolling_window": self._descriptive_metrics_for_records(rolling_window),
        }
        return DescriptiveCorrelationMetricsV2.model_validate(payload).model_dump(mode="python")

    def _descriptive_metrics_for_records(
        self,
        records: list[CorrelationRecord],
    ) -> dict[str, Any]:
        """Describe paired classifications with explicit denominators and availability."""
        true_positives = sum(
            1 for record in records if record.stage_a_passed and record.stage_b_approved
        )
        false_positives = sum(
            1 for record in records if record.stage_a_passed and not record.stage_b_approved
        )
        false_negatives = sum(
            1 for record in records if not record.stage_a_passed and record.stage_b_approved
        )
        true_negatives = sum(
            1 for record in records if not record.stage_a_passed and not record.stage_b_approved
        )

        def rate(
            *,
            numerator: int,
            denominator: int,
            formula: str,
        ) -> dict[str, Any]:
            available = denominator > 0
            return {
                "value": numerator / denominator if available else None,
                "numerator": numerator,
                "denominator": denominator,
                "status": "observed" if available else "unavailable",
                "reason": None if available else "zero_denominator",
                "formula": formula,
            }

        spearman_status: str
        spearman_reason: str | None
        spearman_value: float | None
        if len(records) < 3:
            spearman_status = "insufficient_window"
            spearman_reason = "fewer_than_3_paired_records"
            spearman_value = None
        else:
            constant_inputs = [
                name
                for name, scores in (
                    ("stage_a_score", [record.stage_a_score for record in records]),
                    ("stage_b_score", [record.stage_b_score for record in records]),
                )
                if len(set(scores)) < 2
            ]
            if constant_inputs:
                spearman_status = "undefined_variation"
                spearman_reason = "constant_rank_input:" + ",".join(constant_inputs)
                spearman_value = None
            else:
                spearman_status = "observed"
                spearman_reason = None
                spearman_value = min(
                    1.0,
                    max(
                        -1.0,
                        self._spearman(
                            [record.stage_a_score for record in records],
                            [record.stage_b_score for record in records],
                        ),
                    ),
                )

        return {
            "paired_record_count": len(records),
            "confusion_counts": {
                "true_positive": true_positives,
                "false_positive": false_positives,
                "false_negative": false_negatives,
                "true_negative": true_negatives,
            },
            "metrics": {
                "false_discovery_rate": rate(
                    numerator=false_positives,
                    denominator=true_positives + false_positives,
                    formula="FP/(TP+FP)",
                ),
                "precision": rate(
                    numerator=true_positives,
                    denominator=true_positives + false_positives,
                    formula="TP/(TP+FP)",
                ),
                "false_omission_rate": rate(
                    numerator=false_negatives,
                    denominator=false_negatives + true_negatives,
                    formula="FN/(FN+TN)",
                ),
                "negative_predictive_value": rate(
                    numerator=true_negatives,
                    denominator=false_negatives + true_negatives,
                    formula="TN/(FN+TN)",
                ),
                "false_positive_rate": rate(
                    numerator=false_positives,
                    denominator=false_positives + true_negatives,
                    formula="FP/(FP+TN)",
                ),
                "true_positive_rate": rate(
                    numerator=true_positives,
                    denominator=true_positives + false_negatives,
                    formula="TP/(TP+FN)",
                ),
                "false_negative_rate": rate(
                    numerator=false_negatives,
                    denominator=true_positives + false_negatives,
                    formula="FN/(TP+FN)",
                ),
                "spearman_correlation": {
                    "value": spearman_value,
                    "paired_record_count": len(records),
                    "status": spearman_status,
                    "reason": spearman_reason,
                },
            },
        }

    @staticmethod
    def _spearman(x: list[float], y: list[float]) -> float:
        """Compute Spearman rank correlation."""
        n = len(x)
        if n < 2:
            return 0.0

        def rank(values: list[float]) -> list[float]:
            sorted_idx = sorted(range(n), key=lambda i: values[i])
            ranks = [0.0] * n
            start = 0
            while start < n:
                end = start + 1
                while end < n and values[sorted_idx[end]] == values[sorted_idx[start]]:
                    end += 1
                avg_rank = (start + 1 + end) / 2.0
                for idx in sorted_idx[start:end]:
                    ranks[idx] = avg_rank
                start = end
            return ranks

        rx = rank(x)
        ry = rank(y)

        mean_x = sum(rx) / n
        mean_y = sum(ry) / n

        num = sum((rx[i] - mean_x) * (ry[i] - mean_y) for i in range(n))
        den_x = sum((rx[i] - mean_x) ** 2 for i in range(n)) ** 0.5
        den_y = sum((ry[i] - mean_y) ** 2 for i in range(n)) ** 0.5

        if den_x * den_y == 0:
            return 0.0

        return num / (den_x * den_y)
