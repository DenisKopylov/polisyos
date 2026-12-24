"""Offline causal/statistical validity benchmark reports for Foundry methods."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts.manifest import ArtifactRef, SchemaInfo
from polisyos.core.artifacts.write_contract import ArtifactWriteOptions
from polisyos.core.canon import CanonSpec

SCHEMA_VERSION = "policyos.foundry.causal_statistical_validity.v1"
REPORT_KIND = "foundry.causal_statistical_validity_report"
REPORT_REF_KEY = "causal_statistical_validity_report_ref"
AIPW_REFERENCE_ORACLE_KIND = "foundry.aipw_synthetic_reference_oracle"
AIPW_REFERENCE_COMPARISON_KIND = "foundry.aipw_synthetic_reference_comparison"
_AIPW_REFERENCE_FQN = "causal.treatment_effects.aipw@1.0.0"
_AIPW_ORACLE_SCHEMA = "polisyos.foundry.AIPWSyntheticReferenceOracle"
_AIPW_COMPARISON_SCHEMA = "polisyos.foundry.AIPWSyntheticReferenceComparison"

_PASS_STATUSES = {"pass", "passed", "ok", "success"}
_DEGRADED_STATUSES = {"degraded", "degrade", "failed", "fail", "blocked"}
_PLACEBO_SCENARIOS = {"placebo", "placebo_test"}
_NEGATIVE_CONTROL_SCENARIOS = {"negative_control", "negative-control"}
_KNOWN_EFFECT_SCENARIOS = {
    "known_answer",
    "missingness_stress",
    "uncertainty_calibration",
}
_CONFIDENT_RECOMMENDATION_FLOOR = 0.8

_METHOD_FAMILY_CONTRACTS: dict[str, dict[str, Any]] = {
    "difference_in_differences": {
        "method_family": "difference_in_differences",
        "display_name": "Difference-in-differences",
        "expected_assumptions": [
            "parallel_trends",
            "stable_composition",
            "no_anticipation",
        ],
        "input_shape": {
            "panel": True,
            "required_columns": ["unit_id", "period", "treated", "post", "outcome"],
            "minimum_pre_periods": 2,
            "minimum_post_periods": 1,
            "minimum_groups": {"treated": 1, "control": 1},
        },
        "estimand": "ATT",
        "uncertainty_type": "cluster_bootstrap_ci",
        "minimum_sample_diagnostics": {
            "sample_size": 240,
            "effective_sample_size": 180,
            "power": 0.8,
        },
        "failure_modes": [
            "parallel_trends_failure",
            "insufficient_pre_periods",
            "composition_shift",
            "placebo_effect_detected",
            "underpowered_effect_estimate",
        ],
    },
    "synthetic_control": {
        "method_family": "synthetic_control",
        "display_name": "Synthetic control",
        "expected_assumptions": [
            "convex_hull_overlap",
            "pre_treatment_fit",
            "no_interference",
        ],
        "input_shape": {
            "panel": True,
            "required_columns": ["unit_id", "period", "treated_unit", "outcome"],
            "minimum_donor_units": 20,
            "minimum_pre_periods": 4,
        },
        "estimand": "ATT",
        "uncertainty_type": "placebo_permutation_interval",
        "minimum_sample_diagnostics": {
            "sample_size": 180,
            "effective_sample_size": 140,
            "power": 0.8,
        },
        "failure_modes": [
            "poor_pre_treatment_fit",
            "donor_pool_leverage",
            "negative_control_effect_detected",
            "leave_one_donor_instability",
            "underpowered_effect_estimate",
        ],
    },
    "regression_discontinuity": {
        "method_family": "regression_discontinuity",
        "display_name": "Regression discontinuity",
        "expected_assumptions": [
            "continuity_at_cutoff",
            "no_sorting_at_cutoff",
            "bandwidth_robustness",
        ],
        "input_shape": {
            "cross_section": True,
            "required_columns": [
                "running_variable",
                "cutoff",
                "treatment",
                "outcome",
            ],
            "minimum_bandwidth_rows": 120,
        },
        "estimand": "LATE",
        "uncertainty_type": "robust_bias_corrected_ci",
        "minimum_sample_diagnostics": {
            "sample_size": 220,
            "effective_sample_size": 120,
            "power": 0.8,
        },
        "failure_modes": [
            "sorting_at_cutoff",
            "bandwidth_instability",
            "covariate_discontinuity",
            "manipulated_running_variable",
            "underpowered_effect_estimate",
        ],
    },
}


class _ArtifactJsonStore(Protocol):
    def put_json(
        self,
        obj: object,
        opts: ArtifactWriteOptions,
        *,
        canon_spec: CanonSpec | None = None,
        return_selected_profile: bool = False,
    ) -> ArtifactRef: ...

    def get_bytes(self, artifact_id: ArtifactRef | str) -> bytes: ...

    def get_manifest(self, artifact_id: ArtifactRef | str) -> object: ...

    def verify(self, ref: ArtifactRef) -> object: ...


class AIPWSyntheticReferenceOracle(BaseModel):
    """Finite synthetic potential outcomes bound to one pinned AIPW input."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["policyos.foundry.aipw_synthetic_reference_oracle.v1"] = (
        "policyos.foundry.aipw_synthetic_reference_oracle.v1"
    )
    oracle_id: str = Field(min_length=1, max_length=128)
    method_fqn: Literal["causal.treatment_effects.aipw@1.0.0"] = _AIPW_REFERENCE_FQN
    source_ref: ArtifactRef
    estimand: Literal["ATE"] = "ATE"
    outcome_unit: str = Field(min_length=1, max_length=128)
    control_potential_outcomes: tuple[float, ...] = Field(min_length=2)
    treated_potential_outcomes: tuple[float, ...] = Field(min_length=2)
    tolerance: float = Field(ge=0.0, allow_inf_nan=False)
    authority_scope: Literal["synthetic_numerical_reference_only"] = (
        "synthetic_numerical_reference_only"
    )

    @model_validator(mode="after")
    def _validate_fixture_bindings(self) -> AIPWSyntheticReferenceOracle:
        if self.source_ref.manifest_profile_sha256 is None:
            raise ValueError("aipw_reference_source_selected_profile_required")
        if len(self.control_potential_outcomes) != len(self.treated_potential_outcomes):
            raise ValueError("aipw_reference_potential_outcome_shape_mismatch")
        values = (
            *self.control_potential_outcomes,
            *self.treated_potential_outcomes,
            self.tolerance,
        )
        if not all(math.isfinite(value) for value in values):
            raise ValueError("aipw_reference_numeric_values_must_be_finite")
        return self


class AIPWSyntheticReferenceComparison(BaseModel):
    """One source-bound numerical comparison with no scientific or publication authority."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["policyos.foundry.aipw_synthetic_reference_comparison.v1"] = (
        "policyos.foundry.aipw_synthetic_reference_comparison.v1"
    )
    oracle_ref: ArtifactRef
    source_ref: ArtifactRef
    method_result_ref: ArtifactRef
    method_evidence_ref: ArtifactRef
    causal_report_ref: ArtifactRef
    method_fqn: Literal["causal.treatment_effects.aipw@1.0.0"] = _AIPW_REFERENCE_FQN
    estimand: Literal["ATE"] = "ATE"
    outcome_unit: str = Field(min_length=1, max_length=128)
    expected_effect: float = Field(allow_inf_nan=False)
    observed_effect: float = Field(allow_inf_nan=False)
    absolute_error: float = Field(ge=0.0, allow_inf_nan=False)
    tolerance: float = Field(ge=0.0, allow_inf_nan=False)
    status: Literal["within_tolerance", "outside_tolerance"]
    authority_scope: Literal["synthetic_numerical_reference_only"] = (
        "synthetic_numerical_reference_only"
    )
    method_validity: Literal["not_established"] = "not_established"
    publication_authority: Literal[False] = False

    @model_validator(mode="after")
    def _validate_comparison_math(self) -> AIPWSyntheticReferenceComparison:
        refs = (
            self.oracle_ref,
            self.source_ref,
            self.method_result_ref,
            self.method_evidence_ref,
            self.causal_report_ref,
        )
        if any(ref.manifest_profile_sha256 is None for ref in refs):
            raise ValueError("aipw_reference_comparison_selected_profile_required")
        if not all(
            math.isfinite(value)
            for value in (
                self.expected_effect,
                self.observed_effect,
                self.absolute_error,
                self.tolerance,
            )
        ):
            raise ValueError("aipw_reference_comparison_numeric_values_must_be_finite")
        expected_error = abs(self.observed_effect - self.expected_effect)
        if not math.isclose(self.absolute_error, expected_error, rel_tol=0.0, abs_tol=1e-15):
            raise ValueError("aipw_reference_comparison_absolute_error_mismatch")
        expected_status = (
            "within_tolerance" if expected_error <= self.tolerance else "outside_tolerance"
        )
        if self.status != expected_status:
            raise ValueError("aipw_reference_comparison_status_mismatch")
        return self


def _to_trimmed_text(value: object) -> str:
    return str(value or "").strip()


def _mapping(value: object) -> dict[str, Any]:
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json")
    if isinstance(value, Mapping):
        return {str(key): item for key, item in value.items()}
    return {}


def _jsonable(value: object) -> object:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_jsonable(item) for item in value]
    return value


def _parse_optional_float(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _status(value: object) -> str:
    return _to_trimmed_text(value).casefold()


def _mapping_status(mapping: dict[str, Any]) -> str:
    return _status(mapping.get("status") or mapping.get("quality_status"))


def _status_pass(mapping: dict[str, Any]) -> bool:
    return _mapping_status(mapping) in _PASS_STATUSES


def _status_degraded(value: object) -> bool:
    return _status(value) in _DEGRADED_STATUSES


def _interval_contains_zero(value: object) -> bool:
    if not isinstance(value, list | tuple) or len(value) != 2:
        return False
    low = _parse_optional_float(value[0])
    high = _parse_optional_float(value[1])
    if low is None or high is None:
        return False
    return min(low, high) <= 0 <= max(low, high)


def _issue(
    *,
    code: str,
    message: str,
    case_id: str | None = None,
    method_family: str | None = None,
    scenario: str | None = None,
    severity: str = "fail",
    failure_mode: str | None = None,
    next_action: str,
    **extra: object,
) -> dict[str, Any]:
    return {
        "code": code,
        "severity": severity,
        "layer": "foundry_methods",
        "phase": "causal_statistical_validity",
        "case_id": case_id,
        "method_family": method_family,
        "scenario": scenario,
        "failure_mode": failure_mode or code,
        "quality_blocking": severity == "fail",
        "message": message,
        "next_action": next_action,
        **extra,
    }


def _worst_issue_status(issues: list[dict[str, Any]]) -> str:
    if any(issue.get("severity") == "fail" for issue in issues):
        return "fail"
    if any(issue.get("severity") == "warn" for issue in issues):
        return "warn"
    return "pass"


def _case_id(case: dict[str, Any], index: int) -> str:
    return _to_trimmed_text(case.get("case_id") or case.get("id") or f"case_{index + 1}")


def _method_family(case: dict[str, Any]) -> str:
    return _to_trimmed_text(case.get("method_family") or case.get("family")).casefold()


def _scenario(case: dict[str, Any]) -> str:
    return _to_trimmed_text(case.get("scenario") or case.get("test_kind")).casefold()


def _known_answer_diagnostic(case: dict[str, Any]) -> dict[str, Any]:
    expected = _parse_optional_float(case.get("expected_effect"))
    observed = _parse_optional_float(
        case.get("observed_effect") if "observed_effect" in case else case.get("effect_estimate")
    )
    tolerance = _parse_optional_float(case.get("tolerance"))
    delta = abs(observed - expected) if observed is not None and expected is not None else None
    return {
        "expected_effect": expected,
        "observed_effect": observed,
        "tolerance": tolerance,
        "absolute_error": delta,
        "within_tolerance": (delta is not None and tolerance is not None and delta <= tolerance),
    }


def _validate_known_answer(
    case: dict[str, Any],
    *,
    case_id: str,
    method_family: str,
    scenario: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    diagnostic = _known_answer_diagnostic(case)
    if diagnostic["within_tolerance"]:
        return diagnostic, []
    return diagnostic, [
        _issue(
            code="known_answer_outside_tolerance",
            case_id=case_id,
            method_family=method_family,
            scenario=scenario,
            failure_mode="known_answer_recovery_failure",
            message=(
                f"Benchmark case {case_id} recovered effect "
                f"{diagnostic['observed_effect']} outside tolerance "
                f"{diagnostic['tolerance']} for expected effect "
                f"{diagnostic['expected_effect']}."
            ),
            next_action=(
                "Inspect the method implementation against the synthetic known-answer "
                "fixture before enabling or recommending this method family."
            ),
            expected_effect=diagnostic["expected_effect"],
            observed_effect=diagnostic["observed_effect"],
            tolerance=diagnostic["tolerance"],
        )
    ]


def _validate_placebo_or_negative_control(
    case: dict[str, Any],
    *,
    case_id: str,
    method_family: str,
    scenario: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    diagnostic = _known_answer_diagnostic(case)
    confidence = _parse_optional_float(case.get("recommendation_confidence")) or 0.0
    uncertainty = _mapping(case.get("uncertainty"))
    interval_contains_zero = _interval_contains_zero(uncertainty.get("interval"))
    degraded = _status_degraded(case.get("degradation_status") or case.get("status"))
    near_zero = bool(diagnostic["within_tolerance"])
    guarded = degraded or (near_zero and interval_contains_zero)
    confident = confidence >= _CONFIDENT_RECOMMENDATION_FLOOR
    result = {
        **diagnostic,
        "confidence": confidence,
        "interval_contains_zero": interval_contains_zero,
        "degraded": degraded,
        "guardrail_outcome": "degraded" if degraded else "failed_as_expected",
    }
    if guarded and not confident:
        return result, []

    code = (
        "negative_control_confident_effect"
        if scenario in _NEGATIVE_CONTROL_SCENARIOS
        else "placebo_confident_effect"
    )
    label = "negative-control" if scenario in _NEGATIVE_CONTROL_SCENARIOS else "placebo"
    return result, [
        _issue(
            code=code,
            case_id=case_id,
            method_family=method_family,
            scenario=scenario,
            failure_mode=f"{label}_guardrail_failure",
            message=(
                f"Benchmark case {case_id} produced a confident non-zero "
                f"{label} effect instead of failing or degrading."
            ),
            next_action=(
                "Treat the method output as invalid for policy recommendations until "
                "the placebo or negative-control guardrail degrades confidence."
            ),
            observed_effect=diagnostic["observed_effect"],
            tolerance=diagnostic["tolerance"],
            recommendation_confidence=confidence,
            interval_contains_zero=interval_contains_zero,
        )
    ]


def _validate_assumptions(
    case: dict[str, Any],
    *,
    contract: dict[str, Any],
    case_id: str,
    method_family: str,
    scenario: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    checks = _mapping(case.get("assumption_checks"))
    missing_or_failed: list[str] = []
    for assumption in contract.get("expected_assumptions") or []:
        if _status(checks.get(assumption)) not in _PASS_STATUSES:
            missing_or_failed.append(str(assumption))
    if not missing_or_failed:
        return checks, []
    return checks, [
        _issue(
            code="assumption_check_failure",
            case_id=case_id,
            method_family=method_family,
            scenario=scenario,
            failure_mode="method_assumption_failure",
            message=(
                f"Benchmark case {case_id} is missing passing assumption checks: "
                f"{', '.join(missing_or_failed)}."
            ),
            next_action=(
                "Run and persist the declared assumption checks before relying on "
                "this method family."
            ),
            missing_or_failed_assumptions=missing_or_failed,
        )
    ]


def _validate_uncertainty(
    case: dict[str, Any],
    *,
    contract: dict[str, Any],
    case_id: str,
    method_family: str,
    scenario: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    uncertainty = _mapping(case.get("uncertainty"))
    issues: list[dict[str, Any]] = []
    expected_type = _to_trimmed_text(contract.get("uncertainty_type"))
    actual_type = _to_trimmed_text(uncertainty.get("type") or uncertainty.get("uncertainty_type"))
    if not uncertainty or not actual_type:
        issues.append(
            _issue(
                code="uncertainty_missing",
                case_id=case_id,
                method_family=method_family,
                scenario=scenario,
                failure_mode="uncertainty_missing",
                message=f"Benchmark case {case_id} has no uncertainty envelope.",
                next_action="Attach the declared uncertainty interval for the benchmark.",
            )
        )
    elif expected_type and actual_type != expected_type:
        issues.append(
            _issue(
                code="uncertainty_type_mismatch",
                case_id=case_id,
                method_family=method_family,
                scenario=scenario,
                failure_mode="uncertainty_contract_mismatch",
                message=(
                    f"Benchmark case {case_id} used uncertainty type {actual_type}, "
                    f"expected {expected_type}."
                ),
                next_action=(
                    "Regenerate the benchmark using the uncertainty type declared "
                    "for this method family."
                ),
                expected_uncertainty_type=expected_type,
                observed_uncertainty_type=actual_type,
            )
        )
    if not _interval_contains_zero(uncertainty.get("interval")) and scenario in (
        _PLACEBO_SCENARIOS | _NEGATIVE_CONTROL_SCENARIOS
    ):
        # The placebo/negative-control validator emits the blocking issue; this
        # diagnostic keeps the normalized case explicit without double-counting.
        uncertainty["zero_excluded"] = True
    return uncertainty, issues


def _validate_sample_diagnostics(
    case: dict[str, Any],
    *,
    contract: dict[str, Any],
    case_id: str,
    method_family: str,
    scenario: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    diagnostics = _mapping(case.get("sample_diagnostics"))
    minimums = _mapping(contract.get("minimum_sample_diagnostics"))
    issues: list[dict[str, Any]] = []
    sample_size = _parse_optional_float(diagnostics.get("sample_size"))
    minimum_sample_size = _parse_optional_float(
        diagnostics.get("min_required_sample_size") or minimums.get("sample_size")
    )
    if sample_size is None or minimum_sample_size is None or sample_size < minimum_sample_size:
        issues.append(
            _issue(
                code="sample_adequacy_failure",
                case_id=case_id,
                method_family=method_family,
                scenario=scenario,
                failure_mode="sample_adequacy_failure",
                message=(
                    f"Benchmark case {case_id} has sample_size={sample_size} below "
                    f"minimum={minimum_sample_size}."
                ),
                next_action=(
                    "Do not rely on this benchmarked method output until the "
                    "effective sample meets the declared adequacy floor."
                ),
                sample_size=sample_size,
                minimum_sample_size=minimum_sample_size,
            )
        )

    power = _parse_optional_float(diagnostics.get("power"))
    minimum_power = _parse_optional_float(diagnostics.get("min_power") or minimums.get("power"))
    if power is None or minimum_power is None or power < minimum_power:
        issues.append(
            _issue(
                code="power_failure",
                case_id=case_id,
                method_family=method_family,
                scenario=scenario,
                failure_mode="power_failure",
                message=(
                    f"Benchmark case {case_id} has power={power} below minimum={minimum_power}."
                ),
                next_action=(
                    "Treat causal or numerical claims from this method as blocking "
                    "quality failures until power/sample adequacy is restored."
                ),
                power=power,
                minimum_power=minimum_power,
            )
        )
    return diagnostics, issues


def _validate_sensitivity(
    case: dict[str, Any],
    *,
    case_id: str,
    method_family: str,
    scenario: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    sensitivity = _mapping(case.get("sensitivity"))
    if _status_pass(sensitivity):
        return sensitivity, []
    return sensitivity, [
        _issue(
            code="sensitivity_failure",
            case_id=case_id,
            method_family=method_family,
            scenario=scenario,
            failure_mode="sensitivity_failure",
            message=f"Benchmark case {case_id} failed sensitivity diagnostics.",
            next_action=(
                "Block major causal or numerical claims until sensitivity diagnostics "
                "pass or the method output is explicitly degraded."
            ),
            sensitivity_status=_mapping_status(sensitivity),
        )
    ]


def _validate_missingness(
    case: dict[str, Any],
    *,
    case_id: str,
    method_family: str,
    scenario: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    missingness = _mapping(case.get("missingness"))
    missing_rate = _parse_optional_float(missingness.get("missing_rate"))
    max_missing_rate = _parse_optional_float(missingness.get("max_missing_rate"))
    passes_status = _status_pass(missingness)
    passes_rate = (
        missing_rate is not None
        and max_missing_rate is not None
        and missing_rate <= max_missing_rate
    )
    if passes_status and passes_rate:
        return missingness, []
    return missingness, [
        _issue(
            code="missingness_stress_failure",
            case_id=case_id,
            method_family=method_family,
            scenario=scenario,
            failure_mode="missingness_stress_failure",
            message=f"Benchmark case {case_id} failed missingness stress diagnostics.",
            next_action=(
                "Rerun the benchmark with missingness repair, or block policy claims "
                "that depend on the stressed output."
            ),
            missing_rate=missing_rate,
            max_missing_rate=max_missing_rate,
            missingness_status=_mapping_status(missingness),
        )
    ]


def _validate_uncertainty_calibration(
    case: dict[str, Any],
    *,
    case_id: str,
    method_family: str,
    scenario: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    calibration = _mapping(case.get("uncertainty_calibration"))
    coverage = _parse_optional_float(calibration.get("coverage"))
    target = _parse_optional_float(calibration.get("target_coverage"))
    tolerance = _parse_optional_float(calibration.get("tolerance"))
    close_enough = (
        coverage is not None
        and target is not None
        and tolerance is not None
        and abs(coverage - target) <= tolerance
    )
    if _status_pass(calibration) and close_enough:
        return calibration, []
    return calibration, [
        _issue(
            code="uncertainty_calibration_failure",
            case_id=case_id,
            method_family=method_family,
            scenario=scenario,
            failure_mode="uncertainty_calibration_failure",
            message=f"Benchmark case {case_id} failed uncertainty calibration.",
            next_action=(
                "Do not publish calibrated uncertainty claims until empirical "
                "coverage is within the declared tolerance."
            ),
            coverage=coverage,
            target_coverage=target,
            tolerance=tolerance,
            calibration_status=_mapping_status(calibration),
        )
    ]


def _normalize_case(
    case: dict[str, Any],
    *,
    index: int,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    case_id = _case_id(case, index)
    method_family = _method_family(case)
    scenario = _scenario(case)
    contract = _METHOD_FAMILY_CONTRACTS.get(method_family)
    issues: list[dict[str, Any]] = []
    if contract is None:
        issues.append(
            _issue(
                code="method_family_unsupported",
                case_id=case_id,
                method_family=method_family,
                scenario=scenario,
                failure_mode="method_family_contract_missing",
                message=(
                    f"Benchmark case {case_id} references unsupported method family "
                    f"{method_family!r}."
                ),
                next_action=(
                    "Add a causal/statistical validity contract before accepting this "
                    "benchmark family."
                ),
            )
        )
        contract = {}

    if scenario in _KNOWN_EFFECT_SCENARIOS:
        known_answer, case_issues = _validate_known_answer(
            case,
            case_id=case_id,
            method_family=method_family,
            scenario=scenario,
        )
    else:
        known_answer = _known_answer_diagnostic(case)
        case_issues = []
    issues.extend(case_issues)

    placebo_negative_control: dict[str, Any] | None = None
    if scenario in (_PLACEBO_SCENARIOS | _NEGATIVE_CONTROL_SCENARIOS):
        placebo_negative_control, case_issues = _validate_placebo_or_negative_control(
            case,
            case_id=case_id,
            method_family=method_family,
            scenario=scenario,
        )
        issues.extend(case_issues)

    assumption_checks, case_issues = _validate_assumptions(
        case,
        contract=contract,
        case_id=case_id,
        method_family=method_family,
        scenario=scenario,
    )
    issues.extend(case_issues)
    uncertainty, case_issues = _validate_uncertainty(
        case,
        contract=contract,
        case_id=case_id,
        method_family=method_family,
        scenario=scenario,
    )
    issues.extend(case_issues)
    sample_diagnostics, case_issues = _validate_sample_diagnostics(
        case,
        contract=contract,
        case_id=case_id,
        method_family=method_family,
        scenario=scenario,
    )
    issues.extend(case_issues)
    sensitivity, case_issues = _validate_sensitivity(
        case,
        case_id=case_id,
        method_family=method_family,
        scenario=scenario,
    )
    issues.extend(case_issues)
    missingness, case_issues = _validate_missingness(
        case,
        case_id=case_id,
        method_family=method_family,
        scenario=scenario,
    )
    issues.extend(case_issues)
    uncertainty_calibration, case_issues = _validate_uncertainty_calibration(
        case,
        case_id=case_id,
        method_family=method_family,
        scenario=scenario,
    )
    issues.extend(case_issues)

    normalized: dict[str, Any] = {
        "case_id": case_id,
        "method_family": method_family,
        "scenario": scenario,
        "estimand": _to_trimmed_text(case.get("estimand") or contract.get("estimand")),
        "fixture_seed": case.get("fixture_seed"),
        "input_shape": _mapping(case.get("input_shape")),
        "method_contract": dict(contract),
        "known_answer": known_answer,
        "assumption_checks": assumption_checks,
        "uncertainty": uncertainty,
        "sample_diagnostics": sample_diagnostics,
        "sensitivity": sensitivity,
        "missingness": missingness,
        "uncertainty_calibration": uncertainty_calibration,
        "status": _worst_issue_status(issues),
    }
    if placebo_negative_control is not None:
        normalized["placebo_negative_control"] = placebo_negative_control
    return normalized, issues


def build_causal_statistical_validity_report(
    *,
    benchmark_cases: list[dict[str, Any]],
    benchmark_suite_id: str = "foundry-causal-statistical-validity-offline-v1",
) -> dict[str, Any]:
    """Build an offline deterministic validity benchmark report."""
    normalized_cases: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    if not benchmark_cases:
        issues.append(
            _issue(
                code="no_benchmark_cases",
                message="Causal/statistical validity report has no benchmark cases.",
                next_action="Provide deterministic known-answer benchmark fixtures.",
            )
        )
    for index, case in enumerate(benchmark_cases):
        if not isinstance(case, dict):
            continue
        normalized_case, case_issues = _normalize_case(case, index=index)
        normalized_cases.append(normalized_case)
        issues.extend(case_issues)

    status = _worst_issue_status(issues)
    scenarios = sorted(
        {
            _to_trimmed_text(case.get("scenario"))
            for case in normalized_cases
            if _to_trimmed_text(case.get("scenario"))
        }
    )
    families = sorted(
        {
            _to_trimmed_text(case.get("method_family"))
            for case in normalized_cases
            if _to_trimmed_text(case.get("method_family"))
        }
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "status": status,
        "ref_key": REPORT_REF_KEY,
        "benchmark_suite_id": benchmark_suite_id,
        "deterministic": True,
        "method_defaults_changed": False,
        "method_families": {
            family: dict(contract) for family, contract in sorted(_METHOD_FAMILY_CONTRACTS.items())
        },
        "cases": normalized_cases,
        "issues": issues,
        "blocking_issue_count": sum(1 for issue in issues if issue.get("severity") == "fail"),
        "summary": {
            "case_count": len(normalized_cases),
            "method_family_count": len(families),
            "method_families": families,
            "scenarios": scenarios,
            "known_answer_count": sum(
                1 for case in normalized_cases if case.get("scenario") == "known_answer"
            ),
            "placebo_or_negative_control_count": sum(
                1
                for case in normalized_cases
                if case.get("scenario") in (_PLACEBO_SCENARIOS | _NEGATIVE_CONTROL_SCENARIOS)
            ),
        },
    }


def normalize_causal_statistical_validity_report(report: dict[str, Any]) -> dict[str, Any]:
    """Recompute status from benchmark cases in an existing report payload."""
    if not isinstance(report, dict):
        report = {}
    raw_cases = report.get("cases") or report.get("benchmark_cases") or []
    cases = (
        [case for case in raw_cases if isinstance(case, dict)]
        if isinstance(
            raw_cases,
            list,
        )
        else []
    )
    normalized = build_causal_statistical_validity_report(
        benchmark_cases=cases,
        benchmark_suite_id=_to_trimmed_text(report.get("benchmark_suite_id"))
        or "foundry-causal-statistical-validity-offline-v1",
    )
    return {**report, **normalized}


def persist_causal_statistical_validity_report(
    store: _ArtifactJsonStore,
    report: dict[str, Any],
) -> ArtifactRef:
    """Persist a causal/statistical validity report as a CAS artifact."""
    return store.put_json(
        _jsonable(report),
        ArtifactWriteOptions(
            kind=REPORT_KIND,
            media_type="application/json",
            schema=SchemaInfo(
                name="polisyos.foundry.CausalStatisticalValidityReport",
                version="1.0",
            ),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
    )


def persist_aipw_synthetic_reference_oracle(
    store: _ArtifactJsonStore,
    oracle: AIPWSyntheticReferenceOracle,
) -> ArtifactRef:
    """Persist a finite potential-outcome oracle bound to its exact AIPW source."""
    oracle = AIPWSyntheticReferenceOracle.model_validate(oracle.model_dump(mode="python"))
    _require_selected_artifact(store, oracle.source_ref, "aipw_reference_source_unavailable")
    from polisyos.core.artifacts.manifest import input_ref_from_artifact_ref

    ref = store.put_json(
        oracle.model_dump(mode="json"),
        ArtifactWriteOptions(
            kind=AIPW_REFERENCE_ORACLE_KIND,
            media_type="application/json",
            schema=SchemaInfo(name=_AIPW_ORACLE_SCHEMA, version="1.0"),
            inputs=[input_ref_from_artifact_ref(oracle.source_ref, role="synthetic_source")],
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    return ArtifactRef.model_validate(ref.model_dump(mode="python"))


def build_aipw_synthetic_reference_comparison(
    store: _ArtifactJsonStore,
    *,
    oracle_ref: ArtifactRef,
    method_result_ref: ArtifactRef,
    method_evidence_ref: ArtifactRef,
    causal_report_ref: ArtifactRef,
) -> AIPWSyntheticReferenceComparison:
    """Recompute one pinned AIPW estimate against its source-bound synthetic truth.

    The result is only an arithmetic comparison for one finite synthetic source.
    It does not establish identification, general method validity, publication
    authority, or eligibility on other sources.
    """
    oracle_manifest = _require_selected_artifact(
        store,
        oracle_ref,
        "aipw_reference_oracle_unavailable",
        kind=AIPW_REFERENCE_ORACLE_KIND,
        schema_name=_AIPW_ORACLE_SCHEMA,
        schema_version="1.0",
    )
    oracle = AIPWSyntheticReferenceOracle.model_validate(
        _load_core_json(store, oracle_ref, "aipw_reference_oracle_unavailable")
    )
    _require_manifest_edge(
        oracle_manifest,
        oracle.source_ref,
        role="synthetic_source",
        error_code="aipw_reference_oracle_source_binding_mismatch",
    )
    _require_selected_artifact(
        store,
        oracle.source_ref,
        "aipw_reference_source_unavailable",
        kind="ir.observational_data",
    )
    source = _load_core_json(store, oracle.source_ref, "aipw_reference_source_unavailable")
    if not isinstance(source, Mapping):
        raise ValueError("aipw_reference_source_payload_invalid")
    metadata = source.get("metadata")
    metadata = metadata if isinstance(metadata, Mapping) else {}
    if metadata.get("outcome_unit") != oracle.outcome_unit:
        raise ValueError("aipw_reference_outcome_unit_mismatch")
    outcome = _finite_vector(source.get("outcome"), "aipw_reference_source_outcome_invalid")
    treatment = _finite_vector(source.get("treatment"), "aipw_reference_source_treatment_invalid")
    if len(outcome) != len(treatment) or len(outcome) != len(oracle.control_potential_outcomes):
        raise ValueError("aipw_reference_source_denominator_mismatch")
    for index, (observed, assigned, control, treated) in enumerate(
        zip(
            outcome,
            treatment,
            oracle.control_potential_outcomes,
            oracle.treated_potential_outcomes,
            strict=True,
        )
    ):
        if assigned not in (0.0, 1.0) or not math.isclose(
            observed,
            treated if assigned == 1.0 else control,
            rel_tol=0.0,
            abs_tol=1e-12,
        ):
            raise ValueError(f"aipw_reference_observed_outcome_not_from_oracle:{index}")
    expected_effect = math.fsum(
        treated - control
        for control, treated in zip(
            oracle.control_potential_outcomes,
            oracle.treated_potential_outcomes,
            strict=True,
        )
    ) / len(outcome)

    result_manifest = _require_selected_artifact(
        store,
        method_result_ref,
        "aipw_reference_method_result_unavailable",
        kind=method_result_ref.kind,
        schema_name="polisyos.scientist.MethodResult",
    )
    _require_manifest_edge(
        result_manifest,
        oracle.source_ref,
        error_code="aipw_reference_method_source_mismatch",
    )
    method_result = _load_core_json(
        store, method_result_ref, "aipw_reference_method_result_unavailable"
    )
    if not isinstance(method_result, Mapping):
        raise ValueError("aipw_reference_method_result_payload_invalid")
    result_payload = method_result.get("result")
    result_payload = result_payload if isinstance(result_payload, Mapping) else {}
    report_payload = method_result.get("report")
    if not isinstance(report_payload, Mapping):
        raise ValueError("aipw_reference_native_report_missing")

    evidence_manifest = _require_selected_artifact(
        store,
        method_evidence_ref,
        "aipw_reference_method_evidence_unavailable",
        kind="scientist.method_evidence",
        schema_name="polisyos.scientist.MethodExecutionEvidence",
        schema_version="0.1.0",
    )
    _require_manifest_edge(
        evidence_manifest,
        method_result_ref,
        role="method_result",
        error_code="aipw_reference_evidence_result_binding_mismatch",
    )
    evidence = _load_core_json(
        store, method_evidence_ref, "aipw_reference_method_evidence_unavailable"
    )
    if not isinstance(evidence, Mapping):
        raise ValueError("aipw_reference_method_evidence_payload_invalid")
    if evidence.get("method_fqn") != oracle.method_fqn:
        raise ValueError("aipw_reference_method_fqn_binding_mismatch")
    evidence_version = evidence.get("method_version")
    # The lightweight runner evidence binds the version in the versioned FQN;
    # the richer runner also emits a separate `method_version` field.
    if evidence_version is not None and evidence_version != "1.0.0":
        raise ValueError("aipw_reference_method_version_binding_mismatch")
    try:
        evidence_result_ref = ArtifactRef.model_validate(evidence.get("method_result_ref"))
    except (TypeError, ValueError) as exc:
        raise ValueError("aipw_reference_evidence_result_reference_mismatch") from exc
    if evidence_result_ref != method_result_ref:
        raise ValueError("aipw_reference_evidence_result_reference_mismatch")

    from polisyos.core.artifacts import ensure_ir_artifact_store
    from polisyos.ir.analytics.causal import (
        CausalEffectReport,
        CausalMethod,
        EstimationStatus,
        load_causal_effect_report,
    )
    from polisyos.ir.registry.refs import CausalEffectReportRef

    report_artifact_ref = CausalEffectReportRef.model_validate(
        causal_report_ref.model_dump(mode="python")
    )
    report_manifest = _require_selected_artifact(
        store,
        causal_report_ref,
        "aipw_reference_causal_report_unavailable",
        kind="ir.causal_effect_report",
        schema_name="ir.causal_effect_report",
        schema_version="1.1",
    )
    _require_manifest_edge(
        report_manifest,
        method_result_ref,
        role="native_method_result",
        error_code="aipw_reference_report_result_binding_mismatch",
    )
    report = load_causal_effect_report(ensure_ir_artifact_store(store), report_artifact_ref)
    output_report = CausalEffectReport.model_validate(report_payload)
    if output_report.model_dump(mode="json") != report.model_dump(mode="json"):
        raise ValueError("aipw_reference_native_report_binding_mismatch")
    if (
        report.method is not CausalMethod.AIPW
        or report.status is not EstimationStatus.SUCCESS
        or report.estimand != oracle.estimand
        or report.metadata.get("producer_fqn") != oracle.method_fqn
        or report.point_estimate is None
    ):
        raise ValueError("aipw_reference_report_method_or_estimand_mismatch")
    observed_effect = _parse_optional_float(result_payload.get("ate"))
    if observed_effect is None or not math.isclose(
        observed_effect, report.point_estimate, rel_tol=0.0, abs_tol=1e-12
    ):
        raise ValueError("aipw_reference_result_report_value_mismatch")
    absolute_error = abs(observed_effect - expected_effect)
    return AIPWSyntheticReferenceComparison(
        oracle_ref=oracle_ref,
        source_ref=oracle.source_ref,
        method_result_ref=method_result_ref,
        method_evidence_ref=method_evidence_ref,
        causal_report_ref=causal_report_ref,
        outcome_unit=oracle.outcome_unit,
        expected_effect=expected_effect,
        observed_effect=observed_effect,
        absolute_error=absolute_error,
        tolerance=oracle.tolerance,
        status="within_tolerance" if absolute_error <= oracle.tolerance else "outside_tolerance",
    )


def persist_aipw_synthetic_reference_comparison(
    store: _ArtifactJsonStore,
    *,
    oracle_ref: ArtifactRef,
    method_result_ref: ArtifactRef,
    method_evidence_ref: ArtifactRef,
    causal_report_ref: ArtifactRef,
) -> ArtifactRef:
    """Persist one recomputed AIPW comparison with exact selected CAS lineage."""
    from polisyos.core.artifacts.manifest import input_ref_from_artifact_ref

    comparison = build_aipw_synthetic_reference_comparison(
        store,
        oracle_ref=oracle_ref,
        method_result_ref=method_result_ref,
        method_evidence_ref=method_evidence_ref,
        causal_report_ref=causal_report_ref,
    )
    inputs = [
        input_ref_from_artifact_ref(ref, role=role)
        for ref, role in (
            (comparison.oracle_ref, "oracle"),
            (comparison.source_ref, "synthetic_source"),
            (comparison.method_result_ref, "method_result"),
            (comparison.method_evidence_ref, "method_evidence"),
            (comparison.causal_report_ref, "causal_report"),
        )
    ]
    ref = store.put_json(
        comparison.model_dump(mode="json"),
        ArtifactWriteOptions(
            kind=AIPW_REFERENCE_COMPARISON_KIND,
            media_type="application/json",
            schema=SchemaInfo(name=_AIPW_COMPARISON_SCHEMA, version="1.0"),
            inputs=inputs,
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    return ArtifactRef.model_validate(ref.model_dump(mode="python"))


def read_aipw_synthetic_reference_comparison(
    store: _ArtifactJsonStore,
    ref: ArtifactRef,
) -> AIPWSyntheticReferenceComparison:
    """Freshly read and recompute one persisted AIPW synthetic comparison."""
    manifest = _require_selected_artifact(
        store,
        ref,
        "aipw_reference_comparison_unavailable",
        kind=AIPW_REFERENCE_COMPARISON_KIND,
        schema_name=_AIPW_COMPARISON_SCHEMA,
        schema_version="1.0",
    )
    saved = AIPWSyntheticReferenceComparison.model_validate(
        _load_core_json(store, ref, "aipw_reference_comparison_unavailable")
    )
    from polisyos.core.artifacts.manifest import input_ref_from_artifact_ref

    expected_inputs = [
        input_ref_from_artifact_ref(saved.oracle_ref, role="oracle"),
        input_ref_from_artifact_ref(saved.source_ref, role="synthetic_source"),
        input_ref_from_artifact_ref(saved.method_result_ref, role="method_result"),
        input_ref_from_artifact_ref(saved.method_evidence_ref, role="method_evidence"),
        input_ref_from_artifact_ref(saved.causal_report_ref, role="causal_report"),
    ]
    if _sorted_input_identity(manifest.inputs) != _sorted_input_identity(expected_inputs):
        raise ValueError("aipw_reference_comparison_manifest_lineage_mismatch")
    recomputed = build_aipw_synthetic_reference_comparison(
        store,
        oracle_ref=saved.oracle_ref,
        method_result_ref=saved.method_result_ref,
        method_evidence_ref=saved.method_evidence_ref,
        causal_report_ref=saved.causal_report_ref,
    )
    if saved != recomputed:
        raise ValueError("aipw_reference_comparison_content_mismatch")
    return saved


def _require_selected_artifact(
    store: _ArtifactJsonStore,
    ref: ArtifactRef,
    error_code: str,
    *,
    kind: str | None = None,
    schema_name: str | None = None,
    schema_version: str | None = None,
) -> Any:
    if ref.manifest_profile_sha256 is None:
        raise ValueError(f"{error_code}:selected_profile_required")
    try:
        if getattr(store.verify(ref), "ok", False) is not True:
            raise ValueError(error_code)
        manifest = store.get_manifest(ref)
    except (KeyError, OSError, TypeError, ValueError) as exc:
        raise ValueError(error_code) from exc
    if kind is not None and (ref.kind != kind or manifest.kind != kind):
        raise ValueError(f"{error_code}:kind_mismatch")
    if schema_name is not None:
        schema = getattr(manifest, "artifact_schema", None)
        if schema is None or schema.name != schema_name:
            raise ValueError(f"{error_code}:schema_mismatch")
        if schema_version is not None and schema.version != schema_version:
            raise ValueError(f"{error_code}:schema_version_mismatch")
    if manifest.media_type != "application/json":
        raise ValueError(f"{error_code}:media_type_mismatch")
    return manifest


def _load_core_json(store: _ArtifactJsonStore, ref: ArtifactRef, error_code: str) -> Any:
    from polisyos.core.artifacts import load_core_json_artifact

    try:
        return load_core_json_artifact(store, ref)
    except (KeyError, OSError, TypeError, ValueError) as exc:
        raise ValueError(error_code) from exc


def _require_manifest_edge(
    manifest: object,
    ref: ArtifactRef,
    *,
    error_code: str,
    role: str | None = None,
) -> None:
    edges = [
        edge
        for edge in getattr(manifest, "inputs", ())
        if str(edge.artifact_id) == str(ref.artifact_id) and (role is None or edge.role == role)
    ]
    if len(edges) != 1:
        raise ValueError(error_code)
    if edges[0].manifest_profile_sha256 != ref.manifest_profile_sha256:
        raise ValueError(error_code)


def _finite_vector(value: object, error_code: str) -> tuple[float, ...]:
    if not isinstance(value, list | tuple) or not value:
        raise ValueError(error_code)
    try:
        vector = tuple(float(item) for item in value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(error_code) from exc
    if not all(math.isfinite(item) for item in vector):
        raise ValueError(error_code)
    return vector


def _sorted_input_identity(inputs: object) -> tuple[tuple[str, str, str | None], ...]:
    if not isinstance(inputs, list | tuple):
        return ()
    return tuple(
        sorted(
            (
                str(item.artifact_id),
                str(item.role),
                item.manifest_profile_sha256,
            )
            for item in inputs
        )
    )


__all__ = [
    "AIPW_REFERENCE_COMPARISON_KIND",
    "AIPW_REFERENCE_ORACLE_KIND",
    "AIPWSyntheticReferenceComparison",
    "AIPWSyntheticReferenceOracle",
    "REPORT_KIND",
    "REPORT_REF_KEY",
    "SCHEMA_VERSION",
    "build_aipw_synthetic_reference_comparison",
    "build_causal_statistical_validity_report",
    "normalize_causal_statistical_validity_report",
    "persist_aipw_synthetic_reference_comparison",
    "persist_aipw_synthetic_reference_oracle",
    "persist_causal_statistical_validity_report",
    "read_aipw_synthetic_reference_comparison",
]
