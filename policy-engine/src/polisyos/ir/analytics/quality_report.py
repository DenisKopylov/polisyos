"""CausalQualityReport — composite quality score for a causal analysis run.

Aggregates three orthogonal quality dimensions:
    - data_quality   (ESS, overlap, data provenance quality scores)
    - method_quality (fidelity tier, determinism, convergence)
    - robustness     (sensitivity analysis, falsification tests)

into a single composite score and letter grade used for audit, publication
readiness checks, and policy decision support.

Grade thresholds (composite score):
    A ≥ 0.85 — publication-ready
    B ≥ 0.70 — suitable for policy use with caveats
    C ≥ 0.55 — exploratory use only
    D ≥ 0.40 — major quality concerns
    F < 0.40 — unreliable
"""

from __future__ import annotations

import logging
import math
from typing import Any, TypeGuard

from pydantic import BaseModel, ConfigDict, Field

logger = logging.getLogger(__name__)

_SENSITIVITY_NUMBER_FIELDS = (
    "robustness_value",
    "partial_r2_treatment",
    "rosenbaum_gamma",
    "rosenbaum_p_value",
)
_NON_E_SENSITIVITY_FIELDS = (
    "schema_version",
    *_SENSITIVITY_NUMBER_FIELDS,
    "benchmark_results",
    "benchmark_covariates",
)
_BENCHMARK_NUMBER_FIELDS = ("r2yd_x", "r2td_x", "bias_scale", "rv_benchmarked")
_SENSITIVITY_METRICS = ("robustness_value", "rosenbaum_gamma")
_E_VALUE_FIELDS = ("e_value", "e_value_ci_lower", "conversion_method", "e_value_result")
_E_VALUE_UNAVAILABLE = "selected_effect_scale_not_established"

_GRADE_THRESHOLDS = [
    (0.85, "A"),
    (0.70, "B"),
    (0.55, "C"),
    (0.40, "D"),
]


def _score_to_grade(score: float) -> str:
    for threshold, grade in _GRADE_THRESHOLDS:
        if score >= threshold:
            return grade
    return "F"


def project_sensitivity_diagnostic(sr: object) -> tuple[dict[str, Any], str | None]:
    """Project the sensitivity view supported by CausalEngine node outputs.

    Neither a conversion option nor a typed result binds the ratio to the
    selected effect scale. An unbound E-value also leaves the combined
    verdict unavailable. Independent metrics and their numeric checks
    remain visible. The projection emits the supported scalar, benchmark,
    and metadata shapes from live and retained results.

    Args:
        sr: Live or retained payload from the sensitivity output slot.

    Returns:
        The supported diagnostic view and an optional serialization warning.
    """
    payload, warning = _serialize_sensitivity(sr)
    sensitivity: dict[str, Any] = {
        **_project_number_fields(payload, _SENSITIVITY_NUMBER_FIELDS),
        **_project_string_array_fields(payload, ("benchmark_covariates",)),
    }
    if isinstance(schema_version := payload.get("schema_version"), str):
        sensitivity["schema_version"] = schema_version
    benchmarks = _project_benchmarks(payload.get("benchmark_results"))
    if benchmarks is not None:
        sensitivity["benchmark_results"] = benchmarks

    metadata = payload.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    projected_metadata: dict[str, Any] = {
        **_project_number_fields(metadata, ("alpha", "ess_fraction")),
        **_project_string_array_fields(metadata, ("covariates_used", "warnings")),
    }
    sample_size = metadata.get("sample_size")
    if type(sample_size) is int:
        projected_metadata["sample_size"] = sample_size
    thresholds = metadata.get("thresholds")
    thresholds = thresholds if isinstance(thresholds, dict) else {}
    recorded_checks = metadata.get("metric_checks")
    recorded_checks = recorded_checks if isinstance(recorded_checks, dict) else {}
    present_metrics = {
        name: value for name in _SENSITIVITY_METRICS if (value := payload.get(name)) is not None
    }
    retained_thresholds = {
        name: value
        for name in _SENSITIVITY_METRICS
        if _is_finite_number(value := thresholds.get(name))
    }
    checks = {
        name: value >= retained_thresholds[name]
        for name, value in present_metrics.items()
        if _is_finite_number(value) and name in retained_thresholds
    }
    has_unbound_e_value = "e_value" in recorded_checks or any(
        payload.get(field) is not None for field in _E_VALUE_FIELDS
    )
    if has_unbound_e_value or _E_VALUE_UNAVAILABLE in projected_metadata.get("warnings", ()):
        sensitivity["e_value_status"] = "not_established"
        sensitivity["e_value_reason"] = _E_VALUE_UNAVAILABLE

    sensitivity["is_robust"] = (
        all(checks.values())
        if not has_unbound_e_value
        and checks
        and checks.keys() == present_metrics.keys() == recorded_checks.keys()
        and all(recorded_checks[name] is passed for name, passed in checks.items())
        else None
    )
    if retained_thresholds:
        projected_metadata["thresholds"] = retained_thresholds
    if checks:
        projected_metadata["metric_checks"] = checks
    if projected_metadata:
        sensitivity["metadata"] = projected_metadata
    return sensitivity, warning


def _project_number_fields(
    payload: dict[str, Any], fields: tuple[str, ...]
) -> dict[str, float | int | None]:
    return {
        field: value
        for field in fields
        if field in payload and ((value := payload[field]) is None or _is_finite_number(value))
    }


def _project_string_array_fields(
    payload: dict[str, Any], fields: tuple[str, ...]
) -> dict[str, list[str]]:
    arrays: dict[str, list[str]] = {}
    for field in fields:
        raw = payload.get(field)
        if isinstance(raw, (list, tuple)):
            values = [entry for entry in raw if isinstance(entry, str)]
            if values or not raw:
                arrays[field] = values
    return arrays


def _project_benchmarks(value: object) -> list[dict[str, Any]] | None:
    if not isinstance(value, (list, tuple)):
        return None
    results: list[dict[str, Any]] = []
    for raw in value:
        if not isinstance(raw, dict) or not isinstance(name := raw.get("covariate_name"), str):
            continue
        row: dict[str, Any] = {
            "covariate_name": name,
            **_project_number_fields(raw, _BENCHMARK_NUMBER_FIELDS),
        }
        if isinstance(interpretation := raw.get("interpretation"), str):
            row["interpretation"] = interpretation
        results.append(row)
    return results if results or not value else None


def _is_finite_number(value: object) -> TypeGuard[float | int]:
    if isinstance(value, int):
        return not isinstance(value, bool)
    return isinstance(value, float) and math.isfinite(value)


def _serialize_sensitivity(sr: object) -> tuple[dict[str, Any], str | None]:
    if isinstance(sr, dict):
        return sr, None
    try:
        model_dump = getattr(sr, "model_dump", None)
        if not callable(model_dump):
            raise TypeError("Sensitivity payload has no model dump")
        serialized = model_dump(mode="json")
        if not isinstance(serialized, dict):
            raise TypeError("Sensitivity serialization must be an object")
        return serialized, None
    except (AttributeError, TypeError, ValueError, RuntimeError) as exc:
        logger.warning("Sensitivity serialization fell back to diagnostic attributes: %s", exc)
        return {
            field: getattr(sr, field, None)
            for field in (*_NON_E_SENSITIVITY_FIELDS, *_E_VALUE_FIELDS)
        }, "sensitivity_serialize_fallback"


class QualityDimension(BaseModel):
    """Score and breakdown for one quality dimension."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    score: float | None = Field(ge=0.0, le=1.0)
    """Normalised score [0, 1], when the dimension can be assessed."""

    grade: str | None
    """Letter grade A / B / C / D / F when the score is available."""

    components: dict[str, float] = Field(default_factory=dict)
    """Individual component scores that were averaged into this dimension's score."""

    warnings: tuple[str, ...] = ()
    """Human-readable warnings about this dimension."""

    is_blocking: bool = False
    """True when score < 0.30 — this dimension blocks a passing composite grade."""


class CausalQualityReport(BaseModel):
    """Composite quality report for a single causal analysis run."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: str
    query_str: str = ""

    data_quality: QualityDimension
    method_quality: QualityDimension
    robustness: QualityDimension

    composite_score: float | None = Field(ge=0.0, le=1.0)
    """Weighted average when all three dimension scores are available."""

    composite_grade: str | None
    """Letter grade when the composite score is available."""

    is_publication_ready: bool
    """True when the composite is available, at least 0.70, and no dimension blocks."""

    caveats: tuple[str, ...] = ()
    """Human-readable caveats for policy consumers."""

    weights: dict[str, float] = Field(
        default_factory=lambda: {"data": 0.35, "method": 0.35, "robustness": 0.30}
    )
    """Weights applied to data / method / robustness dimensions."""

    created_at: str = ""

    def to_summary(self) -> str:
        """Return the quality summary, including unavailable scores."""
        grade = self.composite_grade or "unavailable"
        return (
            f"QualityReport[{self.run_id}] "
            f"composite={_format_score(self.composite_score)} ({grade}) "
            f"data={_format_score(self.data_quality.score)} "
            f"method={_format_score(self.method_quality.score)} "
            f"robustness={_format_score(self.robustness.score)} "
            f"pub_ready={self.is_publication_ready}"
        )


def _format_score(score: float | None) -> str:
    return "unavailable" if score is None else f"{score:.2f}"


__all__ = [
    "CausalQualityReport",
    "QualityDimension",
    "_score_to_grade",
    "project_sensitivity_diagnostic",
]
