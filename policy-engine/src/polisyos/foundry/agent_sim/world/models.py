"""Typed contracts for synthetic worlds, truth manifests, and evaluation runs."""

from __future__ import annotations

import json
from collections.abc import Mapping
from enum import Enum
from pathlib import Path
from typing import Any, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_serializer, model_validator

from polisyos.core.artifacts import ArtifactRef
from polisyos.ir.model_layer.canon import CanonSpec, content_hash, to_canonical_bytes


class WorldFamily(str, Enum):
    """Supported synthetic-world families."""

    CROSS_SECTIONAL = "cross_sectional"
    PANEL_DYNAMIC = "panel_dynamic"
    SPATIO_TEMPORAL = "spatio_temporal"
    SURVEY_REPEATED_CROSS_SECTION = "survey_repeated_cross_section"


class MissingnessMechanism(str, Enum):
    """Canonical missingness operators."""

    NONE = "none"
    MCAR = "mcar"
    MAR = "mar"
    MNAR = "mnar"


class MeasurementErrorKind(str, Enum):
    """Measurement-error operators."""

    NONE = "none"
    CLASSICAL_ADDITIVE = "classical_additive"
    BERKSON = "berkson"
    MISCLASSIFICATION = "misclassification"
    HEAPING = "heaping"
    TOP_CODING = "top_coding"


class SamplingDesignKind(str, Enum):
    """Sampling design operators for observed datasets."""

    CENSUS = "census"
    BERNOULLI = "bernoulli"
    STRATIFIED = "stratified"
    CLUSTERED = "clustered"


class InterventionStyle(str, Enum):
    """How interventions are assigned in the latent world."""

    STATIC = "static"
    DYNAMIC = "dynamic"
    SPATIAL = "spatial"
    SURVEY_WAVE = "survey_wave"


class TruthComputationMode(str, Enum):
    """How Bayesian/posterior ground truth is produced."""

    EXACT_POSTERIOR = "exact_posterior"
    REFERENCE_POSTERIOR = "reference_posterior"


def json_safe(value: Any) -> Any:
    """Convert arrays, numpy scalars, and nested payloads into JSON-safe values."""
    if isinstance(value, np.ndarray):
        return value.tolist()
    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, BaseModel):
        return json_safe(value.model_dump(mode="python"))
    if isinstance(value, Mapping):
        return {str(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [json_safe(item) for item in value]
    return value


class MissingnessSpec(BaseModel):
    """Parameterize missingness as a standalone observation operator."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    mechanism: MissingnessMechanism = MissingnessMechanism.NONE
    rate: float = Field(default=0.0, ge=0.0, le=0.95)
    strength: float = Field(default=1.0, ge=0.0, le=10.0)
    targets: tuple[str, ...] = ()


class MeasurementErrorSpec(BaseModel):
    """Parameterize measurement error independently from the latent process."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: MeasurementErrorKind = MeasurementErrorKind.NONE
    scale: float = Field(default=0.0, ge=0.0, le=10.0)
    misclassification_probability: float = Field(default=0.0, ge=0.0, le=0.5)
    heaping_base: float = Field(default=10.0, gt=0.0)
    top_code_quantile: float = Field(default=0.98, ge=0.5, le=0.999)
    targets: tuple[str, ...] = ()


class SamplingDesignSpec(BaseModel):
    """Parameterize the observed-sample design."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: SamplingDesignKind = SamplingDesignKind.CENSUS
    inclusion_rate: float = Field(default=1.0, gt=0.0, le=1.0)
    response_rate: float = Field(default=1.0, gt=0.0, le=1.0)
    n_strata: int = Field(default=4, ge=1)
    n_clusters: int = Field(default=8, ge=1)
    calibrate_weights: bool = True


class ParticipantResponseSpec(BaseModel):
    """Synthetic offers, availability, participant thresholds, groups, and shared capacity."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    offer_by_region: tuple[float | None, ...]
    available_by_region: tuple[bool, ...]
    minimum_support_by_region: tuple[float | None, ...]
    group_by_region: tuple[str, ...]
    priority_by_region: tuple[int, ...] = ()
    capacity: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _validate_region_rows(self) -> ParticipantResponseSpec:
        """Require one explicit response row per region and valid finite thresholds."""
        size = len(self.offer_by_region)
        if size == 0 or any(
            len(values) != size
            for values in (
                self.available_by_region,
                self.minimum_support_by_region,
                self.group_by_region,
            )
        ):
            raise ValueError("participant_response_region_rows_mismatch")
        if self.priority_by_region and len(self.priority_by_region) != size:
            raise ValueError("participant_response_priority_rows_mismatch")
        if any(
            value is not None and (not np.isfinite(value) or value < 0.0)
            for value in (*self.offer_by_region, *self.minimum_support_by_region)
        ):
            raise ValueError("participant_response_support_must_be_finite_non_negative")
        if any(not group or group != group.strip() for group in self.group_by_region):
            raise ValueError("participant_response_group_id_invalid")
        return self


class InterventionSpec(BaseModel):
    """Declare intervention assignment and time bounds.

    For spatio-temporal worlds, ``treatment_cancellation_time`` is an exclusive
    end instant measured in period units. A fractional instant creates partial-
    period treatment exposure.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    style: InterventionStyle = InterventionStyle.STATIC
    treatment_share: float = Field(default=0.5, ge=0.0, le=1.0)
    treatment_start_period: int | None = Field(default=None, ge=0)
    treatment_cancellation_time: float | None = Field(default=None, ge=0.0)
    instrument_strength: float = Field(default=0.5, ge=0.0, le=10.0)
    mediation_strength: float = Field(default=0.25, ge=0.0, le=10.0)
    participant_response: ParticipantResponseSpec | None = None


class TruthSpec(BaseModel):
    """Configure which truth families a world should materialize."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    posterior_mode: TruthComputationMode = TruthComputationMode.REFERENCE_POSTERIOR
    include_bayesian: bool = True
    include_ml: bool = True
    include_forecasting: bool = True
    include_econometrics: bool = True
    include_survey: bool = True
    include_distributional: bool = True
    include_causal: bool = True
    extra_targets: tuple[str, ...] = ()


class SpatialScreenRule(BaseModel):
    """Record the group and its synthetic diagnostic limits in the source design."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    regions: tuple[StrictInt, ...] = Field(min_length=1)
    interval_target: str = Field(min_length=1)
    max_overall_mae: float = Field(ge=0, strict=True)
    max_group_mae: float = Field(ge=0, strict=True)
    min_group_coverage: float = Field(ge=0, le=1, strict=True)

    @model_validator(mode="after")
    def _validate_group(self) -> SpatialScreenRule:
        if tuple(sorted(set(self.regions))) != self.regions:
            raise ValueError("spatial_screen_regions_must_be_distinct_and_sorted")
        return self


class SpatialHoldoutDesign(BaseModel):
    """Predeclare disjoint regions and half-open time windows for a spatial forecast."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    validation_start: int = Field(ge=1, strict=True)
    test_start: int = Field(ge=2, strict=True)
    test_regions: tuple[StrictInt, ...] = Field(min_length=1)
    screen: SpatialScreenRule | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def _validate_partition(self) -> SpatialHoldoutDesign:
        if self.validation_start >= self.test_start:
            raise ValueError("spatial_holdout_empty_validation")
        if min(self.test_regions) < 0 or tuple(sorted(set(self.test_regions))) != self.test_regions:
            raise ValueError("spatial_holdout_regions_must_be_distinct_and_sorted")
        if self.screen and not set(self.screen.regions).issubset(self.test_regions):
            raise ValueError("spatial_screen_group_outside_reserved_regions")
        return self


class SyntheticHoldoutScreen(BaseModel):
    """Diagnostic threshold comparison, scoped to an explicit group and source evaluation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    evaluation_ref: ArtifactRef
    authority_purpose: Literal["synthetic_diagnostic_only"] = "synthetic_diagnostic_only"
    rule_version: Literal["synthetic.group_screen.v2"] = "synthetic.group_screen.v2"
    limits_source: Literal["world_design", "consumer_asserted"]
    group_column: str
    group_values: tuple[int, ...]
    interval_target: str
    max_overall_mae: float
    max_group_mae: float
    min_group_coverage: float
    row_count: int
    distinct_group_count: int
    group_row_count: int
    covered_row_count: int
    overall_mae: float
    group_mae: float
    group_coverage: float
    failed_limits: tuple[str, ...]

    @property
    def requires_reassessment(self) -> bool:
        """Return whether the requested limits fail on this synthetic sample."""
        return bool(self.failed_limits)


class EvaluationSpec(BaseModel):
    """Default evaluation policy for truth-centric benchmarks."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    spatial_holdout: SpatialHoldoutDesign | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    default_metric_set: str = "default"
    default_hooks: tuple[str, ...] = ("coverage", "calibration", "wasserstein", "pehe")
    calibration_bins: int = Field(default=10, ge=4, le=50)
    interval_level: float = Field(default=0.9, gt=0.0, lt=1.0)


class SyntheticWorldDGP(BaseModel):
    """Versioned DGP specification for a synthetic world."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    world_id: str
    family: WorldFamily
    seed: int = 0

    world_spec_version: str = Field(default="1.0.0", pattern=r"^\d+\.\d+\.\d+$")
    truth_schema_version: str = Field(default="1.0.0", pattern=r"^\d+\.\d+\.\d+$")
    artifact_schema_version: str = Field(default="1.0.0", pattern=r"^\d+\.\d+\.\d+$")

    n_units: int = Field(default=128, ge=8)
    n_features: int = Field(default=4, ge=1)
    n_periods: int = Field(default=10, ge=3)
    n_regions: int = Field(default=8, ge=3)
    n_waves: int = Field(default=4, ge=2)
    n_strata: int = Field(default=4, ge=1)
    n_clusters: int = Field(default=8, ge=1)

    noise_scale: float = Field(default=0.4, gt=0.0)
    treatment_effect: float = Field(default=1.0, ge=-10.0, le=10.0)
    heterogeneity_scale: float = Field(default=0.3, ge=0.0, le=10.0)
    confounding_strength: float = Field(default=0.7, ge=0.0, le=10.0)
    autoregressive_scale: float = Field(default=0.65, ge=0.0, lt=0.999)
    spatial_scale: float = Field(default=0.2, ge=0.0, lt=0.999)
    classification_temperature: float = Field(default=1.0, gt=0.05, le=10.0)

    intervention: InterventionSpec = Field(default_factory=InterventionSpec)
    truth: TruthSpec = Field(default_factory=TruthSpec)
    evaluation: EvaluationSpec = Field(default_factory=EvaluationSpec)
    missingness: MissingnessSpec = Field(default_factory=MissingnessSpec)
    measurement: MeasurementErrorSpec = Field(default_factory=MeasurementErrorSpec)
    sampling: SamplingDesignSpec = Field(default_factory=SamplingDesignSpec)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_treatment_cancellation(self) -> SyntheticWorldDGP:
        """Validate cancellation and participant assignment against the world dimensions."""
        design = self.evaluation.spatial_holdout
        if design is not None:
            if self.family is not WorldFamily.SPATIO_TEMPORAL:
                raise ValueError("spatial_holdout_requires_spatio_temporal_world")
            if tuple(int(part) for part in self.world_spec_version.split(".")) < (1, 2, 0):
                raise ValueError("spatial_holdout_requires_world_spec_version_1_2")
            if (
                design.test_start >= self.n_periods
                or max(design.test_regions) >= self.n_regions
                or len(design.test_regions) >= self.n_regions
            ):
                raise ValueError("spatial_holdout_invalid_population_or_periods")
        response = self.intervention.participant_response
        if response is not None:
            if self.family is not WorldFamily.SPATIO_TEMPORAL:
                raise ValueError("participant_response_requires_spatio_temporal_world")
            if len(response.offer_by_region) != self.n_regions:
                raise ValueError("participant_response_region_count_mismatch")
            if tuple(int(part) for part in self.world_spec_version.split(".")) < (1, 1, 0):
                raise ValueError("participant_response_requires_world_spec_version_1_1")
        cancellation_time = self.intervention.treatment_cancellation_time
        if cancellation_time is None:
            return self
        if self.family is not WorldFamily.SPATIO_TEMPORAL:
            raise ValueError("treatment_cancellation_requires_spatio_temporal_world")
        start_period = self.intervention.treatment_start_period
        if start_period is None:
            start_period = max(1, self.n_periods // 2)
        if not float(start_period) < cancellation_time <= float(self.n_periods):
            raise ValueError("treatment_cancellation_time_outside_intervention_interval")
        return self

    def config_hash(self) -> str:
        """Stable hash over the configuration excluding the runtime seed."""
        payload = self.model_dump(mode="python", exclude={"seed"})
        if payload["intervention"].get("treatment_cancellation_time") is None:
            payload["intervention"].pop("treatment_cancellation_time", None)
        if payload["intervention"].get("participant_response") is None:
            payload["intervention"].pop("participant_response", None)
        canonical = to_canonical_bytes(payload, spec=CanonSpec(forbid_floats=False))
        return content_hash(canonical, prefix=True)

    @classmethod
    def from_path(cls, path: str | Path, *, seed: int | None = None) -> SyntheticWorldDGP:
        """Load a JSON/YAML world spec from disk."""
        file_path = Path(path)
        text = file_path.read_text(encoding="utf-8")
        if file_path.suffix.lower() in {".yaml", ".yml"}:
            import yaml

            payload = yaml.safe_load(text) or {}
        elif file_path.suffix.lower() == ".json":
            payload = json.loads(text)
        else:
            try:
                payload = json.loads(text)
            except json.JSONDecodeError:
                import yaml

                payload = yaml.safe_load(text) or {}
        if seed is not None:
            payload = {**payload, "seed": seed}
        return cls.model_validate(payload)


class WorldSpec(SyntheticWorldDGP):
    """Named public alias for the canonical synthetic-world spec."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class TruthQuery(BaseModel):
    """Declarative request for truth targets and required coordinate coverage."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    targets: tuple[str, ...] = ()
    prefixes: tuple[str, ...] = ()
    subset: dict[str, Any] = Field(default_factory=dict)
    required_axis_values: dict[str, tuple[Any, ...]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_required_axis_values(self) -> TruthQuery:
        for axis, values in self.required_axis_values.items():
            if not axis.strip() or not values:
                raise ValueError("truth_query_required_axis_values_invalid")
            if any(type(value) not in {str, int, float, bool} for value in values):
                raise ValueError("truth_query_required_coordinate_not_json_scalar")
            try:
                encoded = tuple(
                    json.dumps(value, sort_keys=True, allow_nan=False) for value in values
                )
            except (TypeError, ValueError) as exc:
                raise ValueError("truth_query_required_coordinate_not_json_scalar") from exc
            if len(encoded) != len(set(encoded)):
                raise ValueError("truth_query_required_coordinate_duplicate")
        return self


class TruthManifest(BaseModel):
    """Ground-truth manifest emitted by a synthetic world."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    world_id: str
    family: WorldFamily
    world_spec_version: str
    truth_schema_version: str
    seed: int
    config_hash: str
    truth_policy: dict[str, Any] = Field(default_factory=dict)
    available_targets: tuple[str, ...]
    target_families: tuple[str, ...]
    targets: dict[str, dict[str, Any]]

    @field_serializer("truth_policy", "targets", when_used="json")
    def _serialize_targets(self, value: Any) -> Any:
        return json_safe(value)


class WorldArtifact(BaseModel):
    """Materialized world lineage for replay and benchmark wiring."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    world_id: str
    family: WorldFamily
    world_spec_version: str
    truth_schema_version: str
    artifact_schema_version: str
    seed: int
    config_hash: str
    split: str
    row_count: int = Field(ge=0)
    observed_columns: tuple[str, ...]
    available_targets: tuple[str, ...]
    latent_hash: str | None = None
    observed_hash: str | None = None
    truth_hash: str | None = None
    replay_key: str | None = None
    latent_artifact_ref: str | None = None
    observed_artifact_ref: str | None = None
    truth_artifact_ref: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_serializer("metadata", when_used="json")
    def _serialize_metadata(self, value: dict[str, Any]) -> dict[str, Any]:
        return json_safe(value)


class SyntheticWorldSample(BaseModel):
    """Observed or latent slice emitted by ``SyntheticWorld.sample``."""

    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    world_id: str
    family: WorldFamily
    split: str
    seed: int
    config_hash: str
    row_count: int = Field(ge=0)
    format: str = "python"
    columns: dict[str, Any]
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_serializer("columns", "metadata", when_used="json")
    def _serialize_payload(self, value: Any) -> Any:
        return json_safe(value)


class _SyntheticHoldoutLinearModel(BaseModel):
    """Persisted linear diagnostic fitted from one synthetic training sample."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["policyos.foundry.synthetic_holdout_linear_model.v1"] = (
        "policyos.foundry.synthetic_holdout_linear_model.v1"
    )
    authority_purpose: Literal["synthetic_diagnostic_only"] = "synthetic_diagnostic_only"
    training_sample_ref: ArtifactRef
    world_id: str = Field(min_length=1)
    config_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    target_column: str = Field(min_length=1)
    feature_columns: tuple[str, ...] = Field(min_length=1)
    coefficients: tuple[float, ...] = Field(min_length=2)
    fit_method: Literal["numpy_lstsq_v1"] = "numpy_lstsq_v1"
    training_row_count: int = Field(gt=1)

    @model_validator(mode="after")
    def _validate_fitted_model(self) -> _SyntheticHoldoutLinearModel:
        if (
            type(self.training_sample_ref) is not ArtifactRef
            or self.training_sample_ref.kind != "foundry.agent_sim.synthetic_world_sample"
            or self.training_sample_ref.media_type != "application/json"
            or self.training_sample_ref.manifest_profile_sha256 is None
        ):
            raise ValueError("synthetic_holdout_model_training_ref_not_selected")
        if (
            not self.target_column.strip()
            or len(self.feature_columns) != len(set(self.feature_columns))
            or any(not name.strip() for name in self.feature_columns)
            or self.target_column in self.feature_columns
            or "unit_id" in self.feature_columns
            or len(self.coefficients) != len(self.feature_columns) + 1
            or not all(np.isfinite(coefficient) for coefficient in self.coefficients)
        ):
            raise ValueError("synthetic_holdout_model_parameters_invalid")
        return self


class _SyntheticHoldoutBinding(BaseModel):
    """Persist exact synthetic train/test sources and the predictions scored on test."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["policyos.foundry.synthetic_holdout_binding.v1"] = (
        "policyos.foundry.synthetic_holdout_binding.v1"
    )
    authority_purpose: Literal["synthetic_diagnostic_only"] = "synthetic_diagnostic_only"
    training_sample_ref: ArtifactRef
    heldout_sample_ref: ArtifactRef
    fitted_model_ref: ArtifactRef | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    actual_columns: dict[str, str] = Field(min_length=1)
    predictions: dict[str, Any] = Field(min_length=1)
    group_by: tuple[str, ...] = ()
    training_usage_status: Literal["consumer_asserted", "owner_recomputed_linear_fit"] = (
        "consumer_asserted"
    )

    @model_validator(mode="after")
    def _validate_binding(self) -> _SyntheticHoldoutBinding:
        for ref in (self.training_sample_ref, self.heldout_sample_ref):
            if (
                ref.kind != "foundry.agent_sim.synthetic_world_sample"
                or ref.media_type != "application/json"
                or ref.manifest_profile_sha256 is None
            ):
                raise ValueError("synthetic_holdout_sample_ref_not_selected")
        if (
            self.training_sample_ref.artifact_id == self.heldout_sample_ref.artifact_id
            and self.training_sample_ref.manifest_profile_sha256
            == self.heldout_sample_ref.manifest_profile_sha256
        ):
            raise ValueError("synthetic_holdout_training_and_test_sources_identical")
        if self.fitted_model_ref is not None and (
            type(self.fitted_model_ref) is not ArtifactRef
            or self.fitted_model_ref.kind != "foundry.agent_sim.synthetic_holdout_linear_model"
            or self.fitted_model_ref.media_type != "application/json"
            or self.fitted_model_ref.manifest_profile_sha256 is None
            or self.training_usage_status != "owner_recomputed_linear_fit"
        ):
            raise ValueError("synthetic_holdout_model_ref_not_selected")
        if self.fitted_model_ref is None and self.training_usage_status != "consumer_asserted":
            raise ValueError("synthetic_holdout_model_provenance_missing")
        if set(self.actual_columns) != set(self.predictions):
            raise ValueError("synthetic_holdout_prediction_target_binding_mismatch")
        if any(
            not target.strip() or not column.strip()
            for target, column in self.actual_columns.items()
        ):
            raise ValueError("synthetic_holdout_actual_column_invalid")
        if any(not name.strip() for name in self.group_by):
            raise ValueError("synthetic_holdout_group_column_invalid")
        if len(self.group_by) != len(set(self.group_by)):
            raise ValueError("synthetic_holdout_group_column_duplicate")
        return self


class EvaluationRun(BaseModel):
    """Truth-centric evaluation run shared by benchmarks and reports."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    world_id: str
    queried_targets: tuple[str, ...]
    metric_set: str = "default"
    metrics: dict[str, float]
    evaluation_policy: dict[str, Any] = Field(default_factory=dict)
    diagnostics: dict[str, Any] = Field(default_factory=dict)
    hooks: tuple[str, ...] = ()
    plots: dict[str, Any] = Field(default_factory=dict)
    holdout_binding: _SyntheticHoldoutBinding | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )

    @field_serializer("evaluation_policy", "diagnostics", "plots", when_used="json")
    def _serialize_payload(self, value: dict[str, Any]) -> dict[str, Any]:
        return json_safe(value)


class BenchmarkSuiteBinding(BaseModel):
    """Declare how one or more worlds land in the benchmark harness."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    suite_id: str
    benchmark_family: str
    case_ids: tuple[str, ...]
    world_ids: tuple[str, ...]
