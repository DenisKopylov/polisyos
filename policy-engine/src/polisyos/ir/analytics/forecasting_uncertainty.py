"""Forecasting-specific uncertainty contracts for multi-horizon predictions."""

from __future__ import annotations

import itertools
import json
import math
from enum import Enum
from typing import TYPE_CHECKING, Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.ir.analytics._interval_coverage import (
    IntervalCoverageTests,
    _CoverageObservations,
    evaluate_interval_coverage_tests,
)
from polisyos.ir.analytics._owner_admission import (
    OwnedJSONRepresentation,
    declare_model_owner,
    owner_profile_for_spec,
)
from polisyos.ir.analytics._truthfulness import (
    TruthfulnessReceipt,
    TruthfulnessScope,
    TruthfulnessTier,
)
from polisyos.ir.analytics.uncertainty import (
    DistributionFamily,
    IntervalSemantics,
    NativeValueEstimandBinding,
    NumericPolicySpec,
    OutputContractDeclaration,
    PropagationMethod,
    UncertaintyEnvelope,
    UncertaintySource,
    ValueUncertaintyProjectionKind,
    value_uncertainty_output_contract,
)
from polisyos.ir.artifacts import ArtifactStore, InputRef  # noqa: TC001
from polisyos.ir.artifacts.io import (
    _get_owned_json_artifact,
    _put_owned_json_artifact,
    _validate_return_selected_profile_flag,
    get_json_artifact,
)
from polisyos.ir.migrations.base import CompatibilityMode, IRRepresentationKey
from polisyos.ir.model_layer.canon import CanonSpec, CanonViolation, to_canonical_bytes
from polisyos.ir.registry.refs import ArtifactRefModel, ForecastingUncertaintyBundleRef

if TYPE_CHECKING:
    from datetime import datetime
else:
    from datetime import datetime


type _NormalizedNumericPayload = float | tuple[_NormalizedNumericPayload, ...]
type _NumericPayloadShape = tuple[int | str | _NumericPayloadShape, ...]
FORECAST_INTERVAL_HIT_SCHEMA_VERSION = "1.1"
_COVERAGE_EVIDENCE_KEY = "coverage_test_observations_by_horizon"
_GARCH_METHOD = "econometrics.panel.nonstationary_garch"
_PIT_SUMMARY_KIND = "ir.forecasting_pit_summary"
_LEGACY_ROLLING_COVERAGE_FLAG = "conditional_coverage_unavailable_in_full_generalitiy"


def _coerce_python_numeric(value: object) -> object:
    if isinstance(value, (str, bytes)):
        return value
    if hasattr(value, "tolist") and not isinstance(value, (list, tuple, dict)):
        converted = None
        try:
            converted = value.tolist()
        except Exception:
            converted = None
        if converted is not None:
            return converted
    if hasattr(value, "item") and not isinstance(value, (list, tuple, dict)):
        converted = None
        try:
            converted = value.item()
        except Exception:
            converted = None
        if converted is not None:
            return converted
    return value


def _canonicalize_required_float(value: float, policy: NumericPolicySpec) -> float:
    canonical = policy.canonicalize(value)
    if canonical is None:
        raise ValueError("numeric policy returned None for a present value")
    return canonical


def _normalize_numeric_payload(
    value: object, policy: NumericPolicySpec
) -> _NormalizedNumericPayload:
    value = _coerce_python_numeric(value)
    if isinstance(value, (list, tuple)):
        if not value:
            raise ValueError("numeric payload collections must be non-empty")
        return tuple(_normalize_numeric_payload(item, policy) for item in value)
    try:
        numeric = _canonicalize_required_float(float(value), policy)
    except Exception as exc:  # pragma: no cover - defensive guard
        raise ValueError(f"numeric payload value {value!r} is not coercible to float") from exc
    if not math.isfinite(numeric):
        raise ValueError("numeric payload values must be finite")
    return numeric


def _shape_signature(value: _NormalizedNumericPayload) -> _NumericPayloadShape:
    if isinstance(value, tuple):
        child = _shape_signature(value[0])
        for item in value[1:]:
            if _shape_signature(item) != child:
                raise ValueError("ragged numeric payloads are not supported")
        return (len(value), child)
    return ("scalar",)


def _flatten_numeric_payload(value: _NormalizedNumericPayload) -> list[float]:
    if isinstance(value, tuple):
        flattened: list[float] = []
        for item in value:
            flattened.extend(_flatten_numeric_payload(item))
        return flattened
    return [float(value)]


def _canonicalize_optional_float_mapping(
    mapping: dict[Any, Any] | None,
    policy: NumericPolicySpec,
) -> dict[int, float | None]:
    if not mapping:
        return {}
    normalized: dict[int, float | None] = {}
    for key, value in mapping.items():
        horizon = int(key)
        if value is None:
            normalized[horizon] = None
            continue
        numeric = _canonicalize_required_float(float(value), policy)
        if not math.isfinite(numeric):
            raise ValueError("diagnostic mapping values must be finite when provided")
        normalized[horizon] = numeric
    return dict(sorted(normalized.items()))


class ForecastIntervalSemantics(str, Enum):
    """Semantic meaning of the multi-horizon interval surface."""

    PREDICTION_INTERVAL = "prediction_interval"
    CREDIBLE_INTERVAL = "credible_interval"
    CONFORMALIZED_PREDICTION_INTERVAL = "conformalized_prediction_interval"
    HEURISTIC_RANGE = "heuristic_range"


class ForecastCalibrationMethod(str, Enum):
    """Construction family used to populate the bundle."""

    NONE = "none"
    PARAMETRIC = "parametric"
    BOOTSTRAP = "bootstrap"
    CONFORMAL = "conformal"
    BAYESIAN = "bayesian"
    BAYESIAN_PLUS_CONFORMAL = "bayesian_plus_conformal"
    GAUSSIAN_RECONCILIATION = "gaussian_reconciliation"
    COHERENT_BOOTSTRAP = "coherent_bootstrap"
    CONFORMAL_AFTER_RECONCILIATION = "conformal_after_reconciliation"


class ReconciliationStatus(str, Enum):
    """Certification status for hierarchical or grouped forecast reconciliation."""

    CERTIFIED = "certified"
    FALLBACK = "fallback"


class ReconciliationMethod(str, Enum):
    """Reconciliation family used before uncertainty calibration."""

    NONE = "none"
    BOTTOM_UP = "bottom_up"
    OLS = "ols"
    MINT_SHRINK = "mint_shrink"
    GAUSSIAN_PROJECTION = "gaussian_projection"
    GENERAL_LINEAR_PROJECTION = "general_linear_projection"
    CONDITIONING_BUIS = "conditioning_buis"


class ReconciliationCertificate(BaseModel):
    """Typed evidence surface for forecast reconciliation coverage claims."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: ReconciliationStatus
    method: ReconciliationMethod
    constraints_kind: Literal["hierarchical", "grouped", "general_linear"]
    coherent_points: bool
    coherent_paths: bool
    coverage_scope: Literal[
        "per_series_marginal",
        "per_series_marginal_with_beta_mixing_penalty",
        "uncertified",
    ]
    preconditions_passed: bool
    preconditions: dict[str, bool | str | int | float | None] = Field(default_factory=dict)
    diagnostics: dict[str, Any] = Field(default_factory=dict)
    coherent_sample_paths_ref: ArtifactRefModel | None = None
    node_level_diagnostics_ref: ArtifactRefModel | None = None
    fallback_reason: str | None = None

    @model_validator(mode="after")
    def _validate_certificate(self) -> ReconciliationCertificate:
        if self.status is ReconciliationStatus.CERTIFIED:
            if not self.preconditions_passed:
                raise ValueError("certified reconciliation requires passed preconditions")
            if self.coverage_scope == "uncertified":
                raise ValueError("certified reconciliation requires a coverage scope")
        if self.status is ReconciliationStatus.FALLBACK and not self.fallback_reason:
            raise ValueError("fallback reconciliation requires fallback_reason")
        return self


class HorizonDiagnosticState(str, Enum):
    """Health state for one horizon block."""

    GREEN = "green"
    AMBER = "amber"
    RED = "red"


class HorizonInterval(BaseModel):
    """One forecast horizon with point and interval endpoints."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    horizon: int = Field(ge=1)
    point: Any
    lower: Any
    upper: Any
    coverage_target: float | None = Field(default=None, gt=0.0, lt=1.0)
    constructor: ForecastCalibrationMethod
    sample_count: int | None = Field(default=None, ge=1)
    diagnostics: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_interval(self) -> HorizonInterval:
        point_sig = _shape_signature(self.point)
        lower_sig = _shape_signature(self.lower)
        upper_sig = _shape_signature(self.upper)
        if point_sig != lower_sig or point_sig != upper_sig:
            raise ValueError("point/lower/upper payloads must share the same shape")
        flat_point = _flatten_numeric_payload(self.point)
        flat_lower = _flatten_numeric_payload(self.lower)
        flat_upper = _flatten_numeric_payload(self.upper)
        for point, lower, upper in zip(flat_point, flat_lower, flat_upper, strict=True):
            if lower > upper:
                raise ValueError("interval lower bounds must not exceed upper bounds")
            if not lower <= point <= upper:
                raise ValueError("point values must lie inside interval bounds")
        return self


class HorizonQuantileSet(BaseModel):
    """Fan-chart quantiles for one forecast horizon."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    horizon: int = Field(ge=1)
    quantiles: dict[str, Any]

    @model_validator(mode="after")
    def _validate_quantiles(self) -> HorizonQuantileSet:
        if not self.quantiles:
            raise ValueError("fan-chart horizon requires at least one quantile")
        parsed_quantiles = {float(key): value for key, value in self.quantiles.items()}
        ordered_levels = sorted(parsed_quantiles)
        if any(level < 0.0 or level > 1.0 for level in ordered_levels):
            raise ValueError("fan-chart quantile levels must be within [0, 1]")
        reference_shape: tuple[Any, ...] | None = None
        ordered_payloads: list[list[float]] = []
        for level in ordered_levels:
            payload = parsed_quantiles[level]
            payload_shape = _shape_signature(payload)
            if reference_shape is None:
                reference_shape = payload_shape
            elif payload_shape != reference_shape:
                raise ValueError("fan-chart quantile payloads must share the same shape")
            ordered_payloads.append(_flatten_numeric_payload(payload))
        for position in range(len(ordered_payloads[0])):
            values = [payload[position] for payload in ordered_payloads]
            if any(left > right for left, right in itertools.pairwise(values)):
                raise ValueError(
                    "fan-chart quantiles must be monotone within each payload position"
                )
        return self


class FanChartSpec(BaseModel):
    """Machine-readable fan chart surface used to render nested forecast bands."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    quantile_levels: tuple[float, ...] = ()
    horizons: tuple[HorizonQuantileSet, ...] = ()

    @model_validator(mode="after")
    def _validate_fan_chart(self) -> FanChartSpec:
        if any(level < 0.0 or level > 1.0 for level in self.quantile_levels):
            raise ValueError("fan-chart levels must be within [0, 1]")
        if tuple(sorted(self.quantile_levels)) != self.quantile_levels:
            raise ValueError("fan-chart levels must be sorted ascending")
        if len(set(self.quantile_levels)) != len(self.quantile_levels):
            raise ValueError("fan-chart levels must be unique")
        expected_keys = {float(level) for level in self.quantile_levels}
        seen_horizons: set[int] = set()
        for entry in self.horizons:
            if entry.horizon in seen_horizons:
                raise ValueError("fan-chart horizons must be unique")
            seen_horizons.add(entry.horizon)
            if expected_keys and {float(key) for key in entry.quantiles} != expected_keys:
                raise ValueError("fan-chart horizon quantiles must match quantile_levels exactly")
        return self


class ForecastCoverageDiagnostic(BaseModel):
    """Coverage and calibration diagnostics attached to the bundle."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    nominal_coverage: float = Field(gt=0.0, lt=1.0)
    empirical_coverage_by_horizon: dict[int, float] = Field(default_factory=dict)
    coverage_gap_by_horizon: dict[int, float] = Field(default_factory=dict)
    mean_interval_width_by_horizon: dict[int, float | None] = Field(default_factory=dict)
    conditional_coverage_pvalue_by_horizon: dict[int, float | None] = Field(default_factory=dict)
    independence_pvalue_by_horizon: dict[int, float | None] = Field(default_factory=dict)
    wis_by_horizon: dict[int, float | None] = Field(default_factory=dict)
    sample_count_by_horizon: dict[int, int] = Field(default_factory=dict)
    pit_summary_ref: ArtifactRefModel | None = None
    regime_flags: tuple[str, ...] = ()
    recommended_fallback: ForecastCalibrationMethod | None = None
    calibration_window: int = Field(default=0, ge=0)
    last_recalibrated_at: datetime

    @model_validator(mode="after")
    def _validate_mappings(self) -> ForecastCoverageDiagnostic:
        for mapping in (
            self.empirical_coverage_by_horizon,
            self.conditional_coverage_pvalue_by_horizon,
            self.independence_pvalue_by_horizon,
        ):
            for horizon, value in mapping.items():
                if horizon < 1:
                    raise ValueError("diagnostic horizons must be >= 1")
                if value is not None and not 0.0 <= value <= 1.0:
                    raise ValueError("coverage and p-value diagnostics must be within [0, 1]")
        for horizon, value in self.mean_interval_width_by_horizon.items():
            if horizon < 1:
                raise ValueError("width horizons must be >= 1")
            if value is not None and value < 0.0:
                raise ValueError("interval widths must be non-negative")
        for horizon, count in self.sample_count_by_horizon.items():
            if horizon < 1:
                raise ValueError("sample-count horizons must be >= 1")
            if count < 0:
                raise ValueError("sample counts must be non-negative")
        return self


class HorizonPolicyRule(BaseModel):
    """Routing policy for a contiguous horizon block."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    horizon_start: int = Field(ge=1)
    horizon_end: int = Field(ge=1)
    diagnostic_state: HorizonDiagnosticState
    allowed_methods: tuple[ForecastCalibrationMethod, ...] = ()
    gate_eligible: bool = True
    regime: str | None = None
    fallback: ForecastCalibrationMethod | None = None
    note: str | None = None

    @model_validator(mode="after")
    def _validate_rule(self) -> HorizonPolicyRule:
        if self.horizon_start > self.horizon_end:
            raise ValueError("horizon_start must be <= horizon_end")
        if not self.allowed_methods and self.gate_eligible:
            raise ValueError("gate-eligible horizon rules must declare at least one allowed method")
        return self


class HorizonPolicySpec(BaseModel):
    """Bundle-level routing policy across forecast horizons."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    default_method: ForecastCalibrationMethod
    rules: tuple[HorizonPolicyRule, ...] = ()
    gate_eligible: bool = True
    summary: str | None = None

    @model_validator(mode="after")
    def _validate_rules(self) -> HorizonPolicySpec:
        seen: list[tuple[int, int]] = []
        for rule in self.rules:
            for start, end in seen:
                overlaps = not (rule.horizon_end < start or rule.horizon_start > end)
                if overlaps:
                    raise ValueError("horizon policy rules must not overlap")
            seen.append((rule.horizon_start, rule.horizon_end))
        return self


_FORECASTING_UNCERTAINTY_BUNDLE_OUTPUT_CONTRACT_DECLARATION: OutputContractDeclaration = (
    value_uncertainty_output_contract(
        "ir.forecasting_uncertainty_bundle.v1",
        projection_kind=ValueUncertaintyProjectionKind.FORECASTING,
    )
)


class ForecastingUncertaintyBundle(BaseModel):
    """Forecasting-specific specialization of PolicyOS uncertainty artifacts."""

    contract_id: ClassVar[str] = "ir.forecasting_uncertainty_bundle.v1"
    output_contract_declaration: ClassVar[OutputContractDeclaration] = (
        _FORECASTING_UNCERTAINTY_BUNDLE_OUTPUT_CONTRACT_DECLARATION
    )
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: str = Field(default="1.0", pattern=r"^\d+\.\d+$")
    numeric_policy: NumericPolicySpec = Field(default_factory=NumericPolicySpec)

    method_fqn: str
    source_method: str | None = None
    target_id: str
    generated_at: datetime

    prediction_interval: tuple[HorizonInterval, ...] = ()
    fan_chart: FanChartSpec
    posterior_predictive_ref: ArtifactRefModel | None = None
    coverage_diagnostic: ForecastCoverageDiagnostic
    horizon_policy: HorizonPolicySpec

    interval_semantics: ForecastIntervalSemantics
    calibration_method: ForecastCalibrationMethod
    nominal_coverage: float = Field(gt=0.0, lt=1.0)
    sample_size_assumption: str
    regime_assumption: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _canonicalize_payload(cls, value: object) -> object:
        if isinstance(value, ForecastingUncertaintyBundle):
            return value
        if not isinstance(value, dict):
            return value
        payload = dict(value)
        if payload.get("source_method") is None and payload.get("method_fqn") is not None:
            payload["source_method"] = str(payload["method_fqn"])
        policy = NumericPolicySpec.model_validate(payload.get("numeric_policy", {}))
        payload["numeric_policy"] = policy.model_dump(mode="python")
        payload["nominal_coverage"] = policy.canonicalize(float(payload["nominal_coverage"]))

        intervals: list[dict[str, Any]] = []
        for interval in payload.get("prediction_interval", ()):
            if isinstance(interval, BaseModel):
                interval = interval.model_dump(mode="python", round_trip=True)
            normalized = dict(interval)
            normalized["point"] = _normalize_numeric_payload(interval["point"], policy)
            normalized["lower"] = _normalize_numeric_payload(interval["lower"], policy)
            normalized["upper"] = _normalize_numeric_payload(interval["upper"], policy)
            if interval.get("coverage_target") is not None:
                normalized["coverage_target"] = policy.canonicalize(
                    float(interval["coverage_target"])
                )
            intervals.append(normalized)
        payload["prediction_interval"] = intervals

        fan_chart_payload = payload.get("fan_chart") or {}
        if isinstance(fan_chart_payload, BaseModel):
            fan_chart_payload = fan_chart_payload.model_dump(mode="python", round_trip=True)
        fan_chart = dict(fan_chart_payload)
        if fan_chart:
            fan_chart["quantile_levels"] = tuple(
                policy.canonicalize(float(level)) for level in fan_chart.get("quantile_levels", ())
            )
            normalized_horizons: list[dict[str, Any]] = []
            for entry in fan_chart.get("horizons", ()):
                if isinstance(entry, BaseModel):
                    entry = entry.model_dump(mode="python", round_trip=True)
                normalized_entry = dict(entry)
                normalized_entry["quantiles"] = {
                    str(level): _normalize_numeric_payload(level_value, policy)
                    for level, level_value in entry.get("quantiles", {}).items()
                }
                normalized_horizons.append(normalized_entry)
            fan_chart["horizons"] = normalized_horizons
        payload["fan_chart"] = fan_chart

        coverage_payload = payload.get("coverage_diagnostic") or {}
        if isinstance(coverage_payload, BaseModel):
            coverage_payload = coverage_payload.model_dump(mode="python", round_trip=True)
        coverage = dict(coverage_payload)
        if coverage:
            coverage["nominal_coverage"] = policy.canonicalize(float(coverage["nominal_coverage"]))
            for key in (
                "empirical_coverage_by_horizon",
                "coverage_gap_by_horizon",
                "mean_interval_width_by_horizon",
                "conditional_coverage_pvalue_by_horizon",
                "independence_pvalue_by_horizon",
                "wis_by_horizon",
            ):
                coverage[key] = _canonicalize_optional_float_mapping(coverage.get(key), policy)
        payload["coverage_diagnostic"] = coverage
        return payload

    @model_validator(mode="after")
    def _validate_bundle(self) -> ForecastingUncertaintyBundle:
        self._validate_bundle_contract()
        return self

    def _validate_bundle_contract(self) -> None:
        """Enforce ordering invariants shared by forecasting bundle versions."""

        prediction_horizons = [interval.horizon for interval in self.prediction_interval]
        if prediction_horizons and prediction_horizons != sorted(prediction_horizons):
            raise ValueError("prediction intervals must be sorted by horizon")
        if len(set(prediction_horizons)) != len(prediction_horizons):
            raise ValueError("prediction intervals must not repeat horizons")
        fan_horizons = [entry.horizon for entry in self.fan_chart.horizons]
        if fan_horizons and fan_horizons != sorted(fan_horizons):
            raise ValueError("fan-chart horizons must be sorted by horizon")

    def to_truthfulness_receipt(self) -> TruthfulnessReceipt:
        """Map forecasting uncertainty evidence into the shared runtime truthfulness surface."""

        tests = self._recompute_interval_coverage()
        joint_gate_held = self._requires_joint_coverage() and (
            not self.prediction_interval
            or any(
                not self._joint_gate_eligible(tests.get(interval.horizon))
                for interval in self.prediction_interval
            )
        )
        current_gate_eligible = self.horizon_policy.gate_eligible and not joint_gate_held
        coverage = self.coverage_diagnostic
        checked_joint_statistics = (
            self.schema_version == FORECAST_INTERVAL_HIT_SCHEMA_VERSION
            or self._requires_joint_coverage()
            or _LEGACY_ROLLING_COVERAGE_FLAG in coverage.regime_flags
        )

        scope = TruthfulnessScope.MARGINAL_COVERAGE
        if (
            self.interval_semantics is ForecastIntervalSemantics.HEURISTIC_RANGE
            or self.calibration_method is ForecastCalibrationMethod.NONE
        ):
            runtime_tier = TruthfulnessTier.UNVERIFIED
            scope = TruthfulnessScope.PREDICTIVE_CALIBRATION
        elif self.calibration_method in {
            ForecastCalibrationMethod.CONFORMAL,
            ForecastCalibrationMethod.BAYESIAN_PLUS_CONFORMAL,
        }:
            runtime_tier = TruthfulnessTier.APPROXIMATE_CALIBRATED
        else:
            runtime_tier = TruthfulnessTier.ASYMPTOTIC

        red_count = sum(
            1
            for rule in self.horizon_policy.rules
            if rule.diagnostic_state is HorizonDiagnosticState.RED
        )
        amber_count = sum(
            1
            for rule in self.horizon_policy.rules
            if rule.diagnostic_state is HorizonDiagnosticState.AMBER
        )
        degradation_reasons = list(self.coverage_diagnostic.regime_flags)
        if red_count > 0 or not current_gate_eligible:
            runtime_tier = TruthfulnessTier.UNVERIFIED
            degradation_reasons.append("uncalibrated_horizon_detected")
        elif amber_count > 0 and runtime_tier is TruthfulnessTier.ASYMPTOTIC:
            runtime_tier = TruthfulnessTier.APPROXIMATE_CALIBRATED
            degradation_reasons.append("amber_horizon_diagnostic")
        if joint_gate_held and not self._has_joint_evidence(tests):
            degradation_reasons.append("forecast_joint_coverage_not_established")

        evidence_ref: str | None = None
        if self.posterior_predictive_ref is not None:
            evidence_ref = str(self.posterior_predictive_ref.artifact_id)
        elif self.coverage_diagnostic.pit_summary_ref is not None:
            evidence_ref = str(self.coverage_diagnostic.pit_summary_ref.artifact_id)

        diagnostics = {
            "interval_semantics": self.interval_semantics.value,
            "calibration_method": self.calibration_method.value,
            "method_fqn": self.method_fqn,
            "source_method": self.source_method,
            "nominal_coverage": self.nominal_coverage,
            "bundle_gate_eligible": current_gate_eligible,
            "red_horizon_count": red_count,
            "amber_horizon_count": amber_count,
            "green_horizon_count": sum(
                1
                for rule in self.horizon_policy.rules
                if rule.diagnostic_state is HorizonDiagnosticState.GREEN and not joint_gate_held
            ),
            "empirical_coverage_by_horizon": self.coverage_diagnostic.empirical_coverage_by_horizon,
            "coverage_gap_by_horizon": self.coverage_diagnostic.coverage_gap_by_horizon,
            (
                "mean_interval_width_by_horizon"
            ): self.coverage_diagnostic.mean_interval_width_by_horizon,
            "conditional_coverage_pvalue_by_horizon": {
                horizon: value if not checked_joint_statistics or horizon in tests else None
                for horizon, value in coverage.conditional_coverage_pvalue_by_horizon.items()
            },
            "independence_pvalue_by_horizon": {
                horizon: value if not checked_joint_statistics or horizon in tests else None
                for horizon, value in coverage.independence_pvalue_by_horizon.items()
            },
            "wis_by_horizon": self.coverage_diagnostic.wis_by_horizon,
        }
        if checked_joint_statistics:
            diagnostics["joint_coverage_status_by_horizon"] = {
                item.horizon: (
                    "recomputed"
                    if item.horizon in tests and tests[item.horizon].conditional is not None
                    else "not_established"
                )
                for item in self.prediction_interval
            }
        return TruthfulnessReceipt(
            runtime_truthfulness_tier=runtime_tier,
            truthfulness_scope=scope,
            diagnostics=diagnostics,
            degradation_reasons=tuple(dict.fromkeys(degradation_reasons)),
            evidence_ref=evidence_ref,
        )

    def _requires_joint_coverage(self) -> bool:
        return (
            self.calibration_method is ForecastCalibrationMethod.PARAMETRIC
            and self.method_fqn.partition("@")[0] == _GARCH_METHOD
        )

    @staticmethod
    def _joint_gate_eligible(tests: IntervalCoverageTests | None) -> bool:
        return (
            tests is not None
            and tests.conditional is not None
            and tests.conditional.pvalue >= 0.05
            and tests.independence is not None
            and tests.independence.pvalue >= 0.05
        )

    @staticmethod
    def _has_joint_evidence(tests: dict[int, IntervalCoverageTests]) -> bool:
        return any(item.conditional is not None for item in tests.values())

    def _recompute_interval_coverage(self) -> dict[int, IntervalCoverageTests]:
        """Check the numerical result against the exact ordered hit and sequence basis."""
        observed = self.metadata.get(_COVERAGE_EVIDENCE_KEY)
        if (
            self.schema_version != FORECAST_INTERVAL_HIT_SCHEMA_VERSION
            or type(observed) is not dict
        ):
            return {}

        coverage = self.coverage_diagnostic
        verified: dict[int, IntervalCoverageTests] = {}
        for horizon, count in coverage.sample_count_by_horizon.items():
            evidence = observed.get(str(horizon))
            if count == 0 or evidence is None:
                continue
            try:
                inputs = _CoverageObservations.model_validate(evidence)
                hits = inputs.hits(count)
                tests = evaluate_interval_coverage_tests(
                    hits, inputs.nominal_coverage, sequence_lengths=inputs.sequence_lengths
                )
            except (TypeError, ValueError, OverflowError):
                continue
            policy = self.numeric_policy
            conditional = tests.conditional.pvalue if tests.conditional is not None else None
            independence = tests.independence.pvalue if tests.independence is not None else None
            if (
                policy.canonicalize(inputs.nominal_coverage)
                == self.nominal_coverage
                == coverage.nominal_coverage
                and policy.canonicalize(float(hits.mean()))
                == coverage.empirical_coverage_by_horizon.get(horizon)
                and policy.canonicalize(conditional)
                == coverage.conditional_coverage_pvalue_by_horizon.get(horizon)
                and policy.canonicalize(independence)
                == coverage.independence_pvalue_by_horizon.get(horizon)
            ):
                verified[horizon] = tests
        return verified

    def to_value_uncertainty(
        self,
        *,
        estimand: object,
        projection_binding: NativeValueEstimandBinding,
    ) -> UncertaintyEnvelope | None:
        """Project one explicitly requested scalar forecast horizon."""

        estimand_id = str(getattr(estimand, "estimand_id", "") or "")
        outcome = str(getattr(estimand, "outcome", "") or "")
        if self.target_id not in {estimand_id, outcome}:
            return None
        if (
            projection_binding.native_contract_id != self.contract_id
            or not projection_binding.matches(estimand)
        ):
            return None
        horizon_raw = str(getattr(estimand, "time_horizon", "") or "")
        try:
            horizon = int(horizon_raw)
        except ValueError:
            return None
        interval = next(
            (item for item in self.prediction_interval if item.horizon == horizon),
            None,
        )
        if interval is None:
            return None
        point = _flatten_numeric_payload(interval.point)
        lower = _flatten_numeric_payload(interval.lower)
        upper = _flatten_numeric_payload(interval.upper)
        if len(point) != 1 or len(lower) != 1 or len(upper) != 1:
            return None
        heuristic = self.interval_semantics is ForecastIntervalSemantics.HEURISTIC_RANGE
        covered_rules = tuple(
            rule
            for rule in self.horizon_policy.rules
            if rule.horizon_start <= horizon <= rule.horizon_end
        )
        gate_eligible = (
            self.horizon_policy.gate_eligible
            and all(rule.gate_eligible for rule in covered_rules)
            and not heuristic
        )
        if self._requires_joint_coverage():
            gate_eligible = gate_eligible and self._joint_gate_eligible(
                self._recompute_interval_coverage().get(horizon)
            )
        return UncertaintyEnvelope(
            point_estimate=point[0],
            confidence_interval=(lower[0], upper[0]),
            confidence_level=(
                None if heuristic else float(interval.coverage_target or self.nominal_coverage)
            ),
            distribution_family=DistributionFamily.UNKNOWN,
            source=UncertaintySource.CALIBRATION,
            propagation_method=PropagationMethod.NONE,
            interval_semantics=(
                IntervalSemantics.HEURISTIC_RANGE
                if heuristic
                else IntervalSemantics.CONFIDENCE_INTERVAL
            ),
            sample_size=interval.sample_count,
            is_heuristic_ci=heuristic,
            gate_eligible=gate_eligible,
            metadata={
                "method_fqn": self.method_fqn,
                "target_id": self.target_id,
                "horizon": horizon,
                "native_interval_semantics": self.interval_semantics.value,
                "calibration_method": self.calibration_method.value,
                "value_estimand_binding_content_hash": (projection_binding.content_hash),
                "value_estimand_binding_native_contract_id": (
                    projection_binding.native_contract_id
                ),
                "value_estimand_binding_producer_method_fqn": (
                    projection_binding.producer_method_fqn
                ),
            },
        )


_FORECASTING_UNCERTAINTY_BUNDLE_V2_OUTPUT_CONTRACT_DECLARATION: OutputContractDeclaration = (
    value_uncertainty_output_contract(
        "ir.forecasting_uncertainty_bundle.v2",
        projection_kind=ValueUncertaintyProjectionKind.FORECASTING,
    )
)


class ForecastingUncertaintyBundleV2(ForecastingUncertaintyBundle):
    """Forecasting uncertainty bundle with reconciliation certification metadata."""

    contract_id: ClassVar[str] = "ir.forecasting_uncertainty_bundle.v2"
    output_contract_declaration: ClassVar[OutputContractDeclaration] = (
        _FORECASTING_UNCERTAINTY_BUNDLE_V2_OUTPUT_CONTRACT_DECLARATION
    )

    schema_version: str = Field(default="2.0", pattern=r"^\d+\.\d+$")
    reconciliation_certificate: ReconciliationCertificate | None = None

    @model_validator(mode="after")
    def _validate_v2_bundle(self) -> ForecastingUncertaintyBundleV2:
        self._validate_bundle_contract()
        if self.calibration_method is ForecastCalibrationMethod.CONFORMAL_AFTER_RECONCILIATION:
            if self.reconciliation_certificate is None:
                raise ValueError(
                    "conformal-after-reconciliation bundles require a reconciliation certificate"
                )
            if self.reconciliation_certificate.status is not ReconciliationStatus.CERTIFIED:
                raise ValueError(
                    "conformal-after-reconciliation requires a certified reconciliation certificate"
                )
        return self

    def to_truthfulness_receipt(self) -> TruthfulnessReceipt:
        """Map v2 reconciliation evidence into the shared truthfulness surface."""

        receipt = super().to_truthfulness_receipt()
        certificate = self.reconciliation_certificate
        if certificate is None:
            return receipt

        diagnostics = dict(receipt.diagnostics)
        diagnostics["reconciliation_certificate"] = certificate.model_dump(mode="json")
        degradation_reasons = list(receipt.degradation_reasons)
        runtime_tier = receipt.runtime_truthfulness_tier
        scope = receipt.truthfulness_scope

        red_count = int(diagnostics.get("red_horizon_count", 0))
        if certificate.status is ReconciliationStatus.CERTIFIED:
            if (
                self.calibration_method is ForecastCalibrationMethod.CONFORMAL_AFTER_RECONCILIATION
                and certificate.coverage_scope
                in {
                    "per_series_marginal",
                    "per_series_marginal_with_beta_mixing_penalty",
                }
                and red_count == 0
                and self.horizon_policy.gate_eligible
            ):
                runtime_tier = TruthfulnessTier.APPROXIMATE_CALIBRATED
                scope = TruthfulnessScope.MARGINAL_COVERAGE
            else:
                degradation_reasons.append("reconciliation_certificate_not_gate_eligible")
        else:
            runtime_tier = TruthfulnessTier.UNVERIFIED
            scope = TruthfulnessScope.PREDICTIVE_CALIBRATION
            degradation_reasons.append("reconciliation_coverage_certificate_missing")

        return receipt.model_copy(
            update={
                "runtime_truthfulness_tier": runtime_tier,
                "truthfulness_scope": scope,
                "diagnostics": diagnostics,
                "degradation_reasons": tuple(dict.fromkeys(degradation_reasons)),
                "certificate_version": "2.0",
            }
        )


_FORECASTING_UNCERTAINTY_V1_WIRE_POLICY = (
    "polisyos.ir.analytics.forecasting_uncertainty.ForecastingUncertaintyBundle.wire",
    "1",
)
_FORECASTING_UNCERTAINTY_V1_CURRENT_WIRE_POLICY = (
    _FORECASTING_UNCERTAINTY_V1_WIRE_POLICY[0],
    "2",
)
_FORECASTING_UNCERTAINTY_V1_REPRESENTATIONS = (
    OwnedJSONRepresentation(
        schema_name="ir.forecasting_uncertainty_bundle",
        schema_version="1.0",
        payload_version="1.0",
        wire_policy_ref=_FORECASTING_UNCERTAINTY_V1_WIRE_POLICY[0],
        wire_policy_revision=_FORECASTING_UNCERTAINTY_V1_WIRE_POLICY[1],
        profile_ref=None,
        compatibility=CompatibilityMode.NONE,
        notes=(),
        readable=True,
        writable=True,
        current=False,
        default_write=False,
        readable_from=(),
    ),
    OwnedJSONRepresentation(
        schema_name="ir.forecasting_uncertainty_bundle",
        schema_version=FORECAST_INTERVAL_HIT_SCHEMA_VERSION,
        payload_version=FORECAST_INTERVAL_HIT_SCHEMA_VERSION,
        wire_policy_ref=_FORECASTING_UNCERTAINTY_V1_CURRENT_WIRE_POLICY[0],
        wire_policy_revision=_FORECASTING_UNCERTAINTY_V1_CURRENT_WIRE_POLICY[1],
        profile_ref=None,
        compatibility=CompatibilityMode.BACKWARD,
        notes=("Ordered hit-evidence replay qualifies the joint coverage projection.",),
        readable=True,
        writable=True,
        current=True,
        default_write=True,
        readable_from=(IRRepresentationKey("ir.forecasting_uncertainty_bundle", "1.0", "1.0"),),
    ),
)
_FORECASTING_UNCERTAINTY_V1_OWNER = declare_model_owner(
    ForecastingUncertaintyBundle,
    contract_id="ir.analytics.forecasting_uncertainty_bundle.v1",
    dto_fqn="polisyos.ir.analytics.forecasting_uncertainty.ForecastingUncertaintyBundle",
    abi_key="ir.forecasting_uncertainty_bundle.v1",
    registry_key="ir.forecasting_uncertainty_bundle",
    kind="ir.forecasting_uncertainty_bundle",
    media_type="application/json",
    purpose="forecasting_uncertainty_bundle",
    policy_revision="ir.analytics.forecasting_uncertainty_bundle.v1.owner-admission.r2",
    accepted_wire_policies=(
        _FORECASTING_UNCERTAINTY_V1_WIRE_POLICY,
        _FORECASTING_UNCERTAINTY_V1_CURRENT_WIRE_POLICY,
    ),
    payload_version_field="schema_version",
    validate_profile=owner_profile_for_spec(
        CanonSpec(forbid_floats=False),
        profile_ref=None,
    ),
    representations=_FORECASTING_UNCERTAINTY_V1_REPRESENTATIONS,
)


_FORECASTING_UNCERTAINTY_V2_WIRE_POLICY = (
    "polisyos.ir.analytics.forecasting_uncertainty.ForecastingUncertaintyBundleV2.wire",
    "1",
)
_FORECASTING_UNCERTAINTY_V2_REPRESENTATIONS = (
    OwnedJSONRepresentation(
        schema_name="ir.forecasting_uncertainty_bundle",
        schema_version="2.0",
        payload_version="2.0",
        wire_policy_ref=_FORECASTING_UNCERTAINTY_V2_WIRE_POLICY[0],
        wire_policy_revision=_FORECASTING_UNCERTAINTY_V2_WIRE_POLICY[1],
        profile_ref=None,
        compatibility=CompatibilityMode.NONE,
        notes=(),
        readable=True,
        writable=True,
        current=True,
        default_write=True,
        readable_from=(),
    ),
)
_FORECASTING_UNCERTAINTY_V2_OWNER = declare_model_owner(
    ForecastingUncertaintyBundleV2,
    contract_id="ir.analytics.forecasting_uncertainty_bundle.v2",
    dto_fqn="polisyos.ir.analytics.forecasting_uncertainty.ForecastingUncertaintyBundleV2",
    abi_key="ir.forecasting_uncertainty_bundle.v2",
    registry_key="ir.forecasting_uncertainty_bundle",
    kind="ir.forecasting_uncertainty_bundle",
    media_type="application/json",
    purpose="forecasting_uncertainty_bundle",
    policy_revision="ir.analytics.forecasting_uncertainty_bundle.v2.owner-admission.r1",
    accepted_wire_policies=(_FORECASTING_UNCERTAINTY_V2_WIRE_POLICY,),
    payload_version_field="schema_version",
    validate_profile=owner_profile_for_spec(
        CanonSpec(forbid_floats=False),
        profile_ref=None,
    ),
    representations=_FORECASTING_UNCERTAINTY_V2_REPRESENTATIONS,
)


class _DefaultForecastSchemaVersion(str):
    """Distinguish an omitted schema version from an explicit wire selection."""


_DEFAULT_FORECAST_SCHEMA_VERSION = _DefaultForecastSchemaVersion("1.0")


def _require_current_coverage_evidence(
    store: ArtifactStore, bundle: ForecastingUncertaintyBundle
) -> None:
    """Check any current joint claim and its optional selected PIT artifact."""
    if bundle.schema_version != FORECAST_INTERVAL_HIT_SCHEMA_VERSION:
        return
    tests = bundle._recompute_interval_coverage()
    diagnostic = bundle.coverage_diagnostic
    sizes = {
        item.horizon: len(_flatten_numeric_payload(item.point))
        for item in bundle.prediction_interval
    }
    sample_counts = diagnostic.sample_count_by_horizon
    scalar_horizons = {
        horizon for horizon, count in sample_counts.items() if count > 0 and sizes.get(horizon) == 1
    }
    asserted_horizons = {
        horizon
        for values in (
            diagnostic.conditional_coverage_pvalue_by_horizon,
            diagnostic.independence_pvalue_by_horizon,
        )
        for horizon, value in values.items()
        if value is not None
    }
    recorded_evidence = bundle.metadata.get(_COVERAGE_EVIDENCE_KEY)
    if (
        type(recorded_evidence) is not dict
        or set(recorded_evidence) != {str(horizon) for horizon in tests}
        or set(tests) != scalar_horizons
        or not asserted_horizons.issubset(scalar_horizons)
        or set(sample_counts) != set(sizes)
    ):
        raise CanonViolation("forecast_interval_hit_evidence_does_not_reproduce")

    ref = diagnostic.pit_summary_ref
    if ref is None:
        return
    if ref.kind != _PIT_SUMMARY_KIND or ref.manifest_profile_sha256 is None:
        raise CanonViolation("forecast_interval_hit_sidecar_not_selected")
    try:
        manifest = json.loads(store.get_manifest_bytes(ref))
        sidecar = get_json_artifact(store, ref)
    except (OSError, TypeError, ValueError) as exc:
        raise CanonViolation("forecast_interval_hit_sidecar_unresolved") from exc
    if (
        type(manifest) is not dict
        or manifest.get("schema")
        != {"name": _PIT_SUMMARY_KIND, "version": FORECAST_INTERVAL_HIT_SCHEMA_VERSION}
        or type(sidecar) is not dict
        or sidecar.get("summary_type") != "interval_hit_sequence"
        or sidecar.get("target_id") != bundle.target_id
        or sidecar.get("method_fqn") != bundle.method_fqn
        or sidecar.get("generated_at") != bundle.generated_at.isoformat()
        or sidecar.get("pit_available") is not False
        or type(sidecar.get("nominal_coverage")) not in (float, int)
        or bundle.numeric_policy.canonicalize(sidecar["nominal_coverage"])
        != bundle.nominal_coverage
    ):
        raise CanonViolation("forecast_interval_hit_sidecar_binding_mismatch")
    canon = CanonSpec(forbid_floats=False)
    if to_canonical_bytes(sidecar.get("sample_count_by_horizon"), canon) != to_canonical_bytes(
        {str(horizon): count for horizon, count in diagnostic.sample_count_by_horizon.items()},
        canon,
    ):
        raise CanonViolation("forecast_interval_hit_sidecar_evidence_mismatch")
    expected_horizons = {str(horizon) for horizon in diagnostic.sample_count_by_horizon}
    for key, expected in (
        ("empirical_coverage_by_horizon", diagnostic.empirical_coverage_by_horizon),
        (
            "conditional_coverage_pvalue_by_horizon",
            diagnostic.conditional_coverage_pvalue_by_horizon,
        ),
        ("independence_pvalue_by_horizon", diagnostic.independence_pvalue_by_horizon),
    ):
        observed = sidecar.get(key)
        if type(observed) is not dict or any(
            horizon not in expected_horizons
            or (value is not None and type(value) not in (float, int))
            for horizon, value in observed.items()
        ):
            raise CanonViolation("forecast_interval_hit_sidecar_evidence_mismatch")
        if {
            horizon: bundle.numeric_policy.canonicalize(value)
            for horizon, value in observed.items()
            if value is not None
        } != {str(horizon): value for horizon, value in expected.items() if value is not None}:
            raise CanonViolation("forecast_interval_hit_sidecar_evidence_mismatch")
    hits_by_horizon = sidecar.get("hit_sequences_by_horizon")
    sidecar_results = sidecar.get("coverage_likelihood_tests_by_horizon")
    if (
        type(hits_by_horizon) is not dict
        or set(hits_by_horizon)
        != {str(horizon) for horizon, count in sample_counts.items() if count}
        or type(sidecar_results) is not dict
        or set(sidecar_results) != expected_horizons
    ):
        raise CanonViolation("forecast_interval_hit_sidecar_missing_evidence")
    for horizon, count in sample_counts.items():
        hit_sequence = hits_by_horizon.get(str(horizon), [])
        if (
            type(hit_sequence) is not list
            or len(hit_sequence) != count * sizes[horizon]
            or any(type(hit) is not int or hit not in (0, 1) for hit in hit_sequence)
            or (
                count > 0
                and bundle.numeric_policy.canonicalize(sum(hit_sequence) / len(hit_sequence))
                != diagnostic.empirical_coverage_by_horizon.get(horizon)
            )
        ):
            raise CanonViolation("forecast_interval_hit_sidecar_evidence_mismatch")
        result = tests.get(horizon)
        if result is None:
            reason = "joint_nominal_coverage_not_established" if count else "no_observations"
            result = IntervalCoverageTests(count, int(count > 0), unavailable_reason=reason)
        observations = result.observations
        if (
            observations is not None and hit_sequence != observations.hits(count).tolist()
        ) or to_canonical_bytes(sidecar_results.get(str(horizon)), canon) != to_canonical_bytes(
            result.to_diagnostic(), canon
        ):
            raise CanonViolation("forecast_interval_hit_sidecar_evidence_mismatch")


def persist_forecasting_uncertainty_bundle(
    store: ArtifactStore,
    bundle: ForecastingUncertaintyBundle,
    *,
    inputs: list[InputRef] | None = None,
    schema_name: str = "ir.forecasting_uncertainty_bundle",
    schema_version: str = _DEFAULT_FORECAST_SCHEMA_VERSION,
    return_selected_profile: bool = False,
) -> ForecastingUncertaintyBundleRef:
    """Persist a forecasting uncertainty bundle as a typed JSON artifact.

    Args:
        store: IR artifact store used for the write.
        bundle: Validated forecasting uncertainty payload.
        inputs: Typed provenance inputs for the bundle.
        schema_name: Artifact schema name.
        schema_version: Artifact schema version.
        return_selected_profile: Return the exact manifest profile emitted by this write.

    Returns:
        The typed bundle reference, including its selected write profile when requested.
    """

    return_selected_profile = _validate_return_selected_profile_flag(return_selected_profile)

    if schema_version is _DEFAULT_FORECAST_SCHEMA_VERSION:
        schema_version = bundle.schema_version
    _require_current_coverage_evidence(store, bundle)

    selected_owner = (
        _FORECASTING_UNCERTAINTY_V2_OWNER
        if isinstance(bundle, ForecastingUncertaintyBundleV2)
        else _FORECASTING_UNCERTAINTY_V1_OWNER
    )
    ref = _put_owned_json_artifact(
        store,
        bundle.model_dump(mode="json", round_trip=True),
        owner=selected_owner,
        schema_name=schema_name,
        schema_version=schema_version,
        inputs=inputs,
        canon_spec=CanonSpec(forbid_floats=False),
    )
    selected_ref = ForecastingUncertaintyBundleRef.from_selected_write(ref)
    if not return_selected_profile:
        return selected_ref.model_copy(update={"manifest_profile_sha256": None})
    return selected_ref


def load_forecasting_uncertainty_bundle(
    store: ArtifactStore,
    ref: ForecastingUncertaintyBundleRef,
) -> ForecastingUncertaintyBundle | ForecastingUncertaintyBundleV2:
    """Load a forecasting uncertainty bundle from artifact storage."""

    try:
        bundle = _get_owned_json_artifact(
            store,
            ref,
            owner=_FORECASTING_UNCERTAINTY_V1_OWNER,
        )
    except CanonViolation as exc:
        if str(exc) != "ir_owned_artifact_representation_unregistered":
            raise
    else:
        _require_current_coverage_evidence(store, bundle)
        return bundle
    return _get_owned_json_artifact(
        store,
        ref,
        owner=_FORECASTING_UNCERTAINTY_V2_OWNER,
    )


__all__ = [
    "FORECAST_INTERVAL_HIT_SCHEMA_VERSION",
    "FanChartSpec",
    "ForecastCalibrationMethod",
    "ForecastCoverageDiagnostic",
    "ForecastIntervalSemantics",
    "ForecastingUncertaintyBundle",
    "ForecastingUncertaintyBundleV2",
    "HorizonDiagnosticState",
    "HorizonInterval",
    "HorizonPolicyRule",
    "HorizonPolicySpec",
    "HorizonQuantileSet",
    "IntervalCoverageTests",
    "ReconciliationCertificate",
    "ReconciliationMethod",
    "ReconciliationStatus",
    "evaluate_interval_coverage_tests",
    "load_forecasting_uncertainty_bundle",
    "persist_forecasting_uncertainty_bundle",
]
