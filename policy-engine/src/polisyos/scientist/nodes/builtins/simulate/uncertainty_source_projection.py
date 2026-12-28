"""Science-owned uncertainty source validation and fixed IR entrypoints."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, ClassVar, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    ValidationError,
    model_validator,
)

from polisyos.core.artifacts import FileSystemCAS, is_artifact_id, profile_bound_ref
from polisyos.core.artifacts.canonical_profile import (
    read_core_manifest_profile,
    validate_core_model_json_artifact,
)
from polisyos.core.artifacts.ids import ArtifactID
from polisyos.core.artifacts.ir_adapter import ensure_ir_artifact_store
from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.core.contracts import (
    CalibrationReportRef,
    IdentifiabilityDiagnosticRef,
    SimulationResult,
    SimulationResultRef,
    UncertaintyEnvelopeRef,
)
from polisyos.foundry.calibration.identifiability import (
    ActiveAgentSumBinding,
    ExecuteResponseSourceIdentity,
)
from polisyos.foundry.uncertainty.config import PropagationConfig
from polisyos.ir.analytics.uncertainty import (
    PersistedUncertaintyAdmission,
    PersistedUncertaintySubjectProjection,
    PosteriorSamplesCarrier,
    load_simulation_result_subject_uncertainty_projection,
    load_simulation_result_uncertainty_admission,
)
from polisyos.ir.registry import ArtifactRefModel

if TYPE_CHECKING:
    from polisyos.foundry.uncertainty import (
        SingleDrawExecutionBindingRecord,
        SingleDrawExecutionBindingRef,
        SingleDrawInputWitness,
        SingleDrawInputWitnessRef,
    )

_SHA256_PATTERN = r"^(?:sha256:)?[0-9a-f]{64}$"


@dataclass(frozen=True, slots=True)
class _ValidatedUncertaintySourceRead:
    # Produced and consumed inside this fixed Science bridge; never accepted as input.
    simulation_result_ref: ArtifactRefModel
    simulation_result: SimulationResult
    propagation_report_ref: ArtifactRefModel
    propagation_report: (
        PropagationReportV11 | PropagationReportV12 | PropagationReportV13 | PropagationReportV14
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class ReplayedStateSlotColumn:
    """One candidate output, in the logical row order of the selected ledger."""

    subject_id: str
    unit_id: str
    envelope_ref: UncertaintyEnvelopeRef
    samples: tuple[float, ...]
    aggregation: ActiveAgentSumBinding | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class VerifiedStateSlotDrawProjection(PersistedUncertaintySubjectProjection):
    """Expose recomputed local draw arithmetic with the original candidate scope."""

    draw_ledger_ref: ArtifactRefModel
    joint_draw_indices: tuple[int, ...] = ()
    joint_columns: tuple[ReplayedStateSlotColumn, ...] = ()
    # Population covariance of these exact rows, in joint_columns order.
    # This is not a parameter covariance or an external uncertainty certificate.
    joint_population_covariance: tuple[tuple[float, ...], ...] = ()
    draw_basis_verification: Literal["recomputed"] = "recomputed"


class _ReportMetricDiagnostic(BaseModel):
    """Match one diagnostic row emitted by the current propagation producer."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    metric_id: StrictStr = Field(min_length=1)
    method: Literal["delta_method", "monte_carlo", "analytical", "none"]
    diagnostics: dict[StrictStr, Any]


class _ReportResponseBasisCandidate(BaseModel):
    """Match the full candidate response-basis projection persisted by Science."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["1.0"]
    evidence_grade: Literal["candidate"]
    gate_eligible: Literal[False]
    mapping_status: Literal["candidate_only", "partial"]
    mapping_basis_status: Literal["candidate_only"]
    state_slot_to_moment: dict[StrictStr, StrictStr]
    source_inputs: dict[StrictStr, ExecuteResponseSourceIdentity]
    selected_simulation_result_ref: SimulationResultRef
    source_simulation_result_ref: SimulationResultRef
    diagnostic_ref: IdentifiabilityDiagnosticRef
    sensitivity_matrix_ref: ArtifactRef
    calibration_report_ref: CalibrationReportRef
    calibration_execution_input_basis_ref: ArtifactRef
    propagation_config_ref: ArtifactRef
    limitation_codes: list[StrictStr]
    missing_parameter_envelopes: list[StrictStr]


class _ReportInputEnvelopeSource(BaseModel):
    """Match the complete calibration-envelope source projection in the report."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    source_form: Literal["embedded_in_selected_report"]
    calibration_report_ref: CalibrationReportRef
    calibration_execution_input_basis_ref: ArtifactRef
    content_sha256: StrictStr = Field(pattern=_SHA256_PATTERN)
    standalone_envelope_ref: UncertaintyEnvelopeRef | None = None


class _ReportStateSlotOutput(BaseModel):
    """Match one state-slot output row emitted by the propagation producer."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    subject_kind: Literal["state_slot"]
    subject_id: StrictStr = Field(min_length=1)
    state_path: StrictStr = Field(min_length=1)
    unit_id: StrictStr = Field(min_length=1)
    response_moment: StrictStr = Field(min_length=1)
    envelope_ref: UncertaintyEnvelopeRef | None
    evidence_grade: Literal["candidate"]
    gate_eligible: Literal[False]
    input_envelope_sources: dict[StrictStr, _ReportInputEnvelopeSource]


class _ReportSamplingRecipe(BaseModel):
    """Match the full shared sampling recipe persisted by Monte Carlo."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    config: PropagationConfig
    input_param_names: list[StrictStr]
    input_envelope_sha256: dict[StrictStr, StrictStr | None]
    sample_axis: StrictStr = Field(min_length=1)
    joint_sample_id: StrictStr | None


class _GaussianValidationTolerances(BaseModel):
    """Record the numerical thresholds used when validating the declared law."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)

    diagonal_rtol: StrictFloat = Field(ge=0)
    diagonal_atol: StrictFloat = Field(ge=0)
    symmetry_rtol: StrictFloat = Field(ge=0)
    symmetry_atol: StrictFloat = Field(ge=0)
    negative_eigenvalue_scale_rtol: StrictFloat = Field(ge=0)


class _GaussianDrawBatch(BaseModel):
    """Record the actual transform types and seed context of one draw batch."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    first_draw: StrictInt = Field(ge=0)
    draw_count: StrictInt = Field(gt=0)
    source_dtype: StrictStr = Field(min_length=1)
    factor_dtype: StrictStr = Field(min_length=1)
    mean_dtype: StrictStr = Field(min_length=1)
    joint_dtype: StrictStr = Field(min_length=1)
    device: StrictStr = Field(min_length=1)
    prng_implementation: StrictStr | None
    replicate_index: StrictInt | None = Field(ge=0)
    replicate_seed: StrictInt | None


class _GaussianNumericProfile(BaseModel):
    """Record actual numeric execution details, without asserting source authority."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)

    backend: Literal["jax_random", "scipy_qmc"]
    jax_version: StrictStr = Field(min_length=1)
    jaxlib_version: StrictStr = Field(min_length=1)
    numpy_version: StrictStr = Field(min_length=1)
    scipy_version: StrictStr | None
    covariance_validation_dtype: StrictStr = Field(min_length=1)
    covariance_storage_dtype: StrictStr = Field(min_length=1)
    factor_dtype: StrictStr = Field(min_length=1)
    means: list[StrictFloat] = Field(min_length=1)
    factor_rows: list[list[StrictFloat]] = Field(min_length=1)
    draw_batches: list[_GaussianDrawBatch] = Field(min_length=1)
    summary_dtypes: list[StrictStr] = Field(min_length=1)
    validation_tolerances: _GaussianValidationTolerances
    qmc_uniform_clip: list[StrictFloat] | None


class _ReportSamplingRecipeV12(_ReportSamplingRecipe):
    """Bind the axis and assumption of an executed Gaussian joint sampler."""

    gaussian_joint_names: list[StrictStr] = Field(min_length=1)
    gaussian_joint_assumption: Literal["multivariate_normal_with_declared_covariance"]
    gaussian_numeric_profile: _GaussianNumericProfile

    @model_validator(mode="after")
    def validate_gaussian_joint_declaration(self) -> _ReportSamplingRecipeV12:
        """Require the declared Gaussian axes to match the emitted input order."""
        if (
            self.gaussian_joint_names != self.input_param_names
            or self.gaussian_joint_names != sorted(set(self.gaussian_joint_names))
            or set(self.gaussian_joint_names) != set(self.input_envelope_sha256)
            or self.sample_axis != "draw"
            or self.joint_sample_id is not None
        ):
            raise ValueError("Gaussian joint declaration does not match the input axes")
        profile = self.gaussian_numeric_profile
        dimension = len(self.gaussian_joint_names)
        if (
            len(profile.means) != dimension
            or len(profile.factor_rows) != dimension
            or any(len(row) != dimension for row in profile.factor_rows)
        ):
            raise ValueError("Gaussian transform dimensions do not match the input axes")
        qmc = self.config.mc_sampling_method != "random"
        if qmc:
            clip = profile.qmc_uniform_clip
            if (
                profile.backend != "scipy_qmc"
                or not profile.scipy_version
                or clip is None
                or len(clip) != 2
                or not 0.0 <= clip[0] < clip[1] <= 1.0
            ):
                raise ValueError("QMC Gaussian execution profile is incomplete")
        elif (
            profile.backend != "jax_random"
            or profile.scipy_version is not None
            or profile.qmc_uniform_clip is not None
        ):
            raise ValueError("random Gaussian execution profile is inconsistent")
        next_draw = 0
        for batch in profile.draw_batches:
            if batch.first_draw != next_draw:
                raise ValueError("Gaussian draw batches must be contiguous")
            next_draw += batch.draw_count
            if qmc:
                if (
                    batch.prng_implementation is not None
                    or batch.replicate_index is None
                    or batch.replicate_seed != self.config.mc_seed + batch.replicate_index
                ):
                    raise ValueError("QMC Gaussian batch seed context is inconsistent")
            elif (
                not batch.prng_implementation
                or batch.replicate_index is not None
                or batch.replicate_seed is not None
            ):
                raise ValueError("random Gaussian batch seed context is inconsistent")
        return self


class _ReportDrawOutputOutcome(BaseModel):
    """Match one persisted output failure classification."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    output_metric_id: StrictStr = Field(min_length=1)
    outcome_code: Literal[
        "simulation_exception",
        "invalid_response",
        "missing_output",
        "non_numeric_output",
        "non_finite_output",
    ]
    error_type: StrictStr | None = None


class _ReportDrawFailureFields(BaseModel):
    """Match the common identity of one persisted draw-level failure."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    draw_index: StrictInt = Field(ge=0)
    sampled_input_sha256: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")


class _ReportDrawFailure(_ReportDrawFailureFields):
    """Match a historical draw failure with the historical outcome grammar."""

    output_outcomes: list[_ReportDrawOutputOutcome] = Field(min_length=1)


class _ReportNumericResolutionOutcome(BaseModel):
    """Match loss of nonzero support in the admitted float32 output profile."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    output_metric_id: StrictStr = Field(min_length=1)
    outcome_code: Literal["numeric_resolution_lost"]
    error_type: Literal["float32_projection_underflow"]


class _ReportDrawFailureV13(_ReportDrawFailureFields):
    """Match one numeric-profile-aware draw failure."""

    output_outcomes: list[_ReportDrawOutputOutcome | _ReportNumericResolutionOutcome] = Field(
        min_length=1
    )


class _ReportDrawOutcomeFields(BaseModel):
    """Shared count and failure fields of the versioned Monte Carlo ledger."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    requested_draw_count: StrictInt = Field(ge=0)
    attempted_draw_count: StrictInt = Field(ge=0)
    simulation_attempt_count: StrictInt = Field(ge=0)
    retry_attempt_count: StrictInt = Field(ge=0)
    successful_draw_count: StrictInt = Field(ge=0)
    unattempted_draw_count: StrictInt = Field(ge=0)
    outcome_denominator_complete: StrictBool
    input_identity_status: Literal["content_hashed", "not_established"]
    implementation_identity_status: Literal["not_established"]
    draw_identity_basis: Literal["sampling_recipe+draw_index+sampled_input_sha256"]


class _ReportDrawOutcomeProvenance(_ReportDrawOutcomeFields):
    """Match the historical schema-1.0 Monte Carlo ledger."""

    schema_version: Literal["1.0"]
    sampling_recipe: _ReportSamplingRecipe
    failure_records: list[_ReportDrawFailure]


class _ReportDrawOutcomeProvenanceV12(_ReportDrawOutcomeFields):
    """Match schema-1.1 of the Gaussian-joint Monte Carlo ledger."""

    schema_version: Literal["1.1"]
    sampling_recipe: _ReportSamplingRecipeV12
    failure_records: list[_ReportDrawFailure]

    @model_validator(mode="after")
    def validate_batch_denominator(self) -> _ReportDrawOutcomeProvenanceV12:
        """Require the batch trace to cover exactly the attempted draw ledger."""
        if (
            sum(
                batch.draw_count
                for batch in self.sampling_recipe.gaussian_numeric_profile.draw_batches
            )
            != self.attempted_draw_count
        ):
            raise ValueError("Gaussian batch trace does not cover attempted draws")
        return self


class _ReportDrawOutcomeProvenanceV13(_ReportDrawOutcomeFields):
    """Match a float32-resolution-aware ledger without changing old grammars."""

    schema_version: Literal["1.2"]
    sampling_recipe: _ReportSamplingRecipeV12 | _ReportSamplingRecipe
    failure_records: list[_ReportDrawFailureV13]
    output_numeric_profile: Literal["float32_finite_support_v1"]

    @model_validator(mode="after")
    def validate_numeric_profile(self) -> _ReportDrawOutcomeProvenanceV13:
        """Require an actual resolution loss and any Gaussian batch denominator."""
        if not any(
            outcome.outcome_code == "numeric_resolution_lost"
            or (
                outcome.outcome_code == "non_finite_output"
                and outcome.error_type == "float32_projection_overflow"
            )
            for record in self.failure_records
            for outcome in record.output_outcomes
        ):
            raise ValueError("float32 numeric profile requires an output resolution loss")
        if (
            isinstance(self.sampling_recipe, _ReportSamplingRecipeV12)
            and sum(
                batch.draw_count
                for batch in self.sampling_recipe.gaussian_numeric_profile.draw_batches
            )
            != self.attempted_draw_count
        ):
            raise ValueError("Gaussian batch trace does not cover attempted draws")
        return self


class _IndependentProfile(BaseModel):
    """Freeze the source of standard draws separately from the host transform."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    transform: Literal["jax_standard_host_binary64_v1"]
    parameter_names: list[StrictStr] = Field(min_length=1)
    source_dtype: Literal["float32", "float64"]
    prng_implementation: StrictStr = Field(min_length=1)
    jax_version: StrictStr = Field(min_length=1)
    jaxlib_version: StrictStr = Field(min_length=1)


class _IndependentRecipe(_ReportSamplingRecipe):
    independent_numeric_profile: _IndependentProfile

    @model_validator(mode="after")
    def validate_selected_axes(self) -> _IndependentRecipe:
        """Reject a profile attached to unrelated, duplicated or reordered inputs."""
        names = self.independent_numeric_profile.parameter_names
        selected = set(names)
        if (
            self.config.mc_sampling_method != "random"
            or len(selected) != len(names)
            or self.input_param_names != sorted(set(self.input_param_names))
            or set(self.input_envelope_sha256) != set(self.input_param_names)
            or [key for key in self.input_param_names if key in selected] != names
        ):
            raise ValueError("independent numeric profile does not bind its sampled inputs")
        return self


class _SpreadLossOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    output_metric_id: StrictStr = Field(min_length=1)
    outcome_code: Literal["numeric_resolution_lost"]
    error_type: Literal[
        "float32_projection_range_collapse",
        "independent_draw_spread_not_established",
        "qmc_draw_spread_not_established",
        "gaussian_draw_spread_not_established",
        "affine_response_spread_not_established",
    ]


class _ReportDrawFailureV14(_ReportDrawFailureFields):
    output_outcomes: list[
        _ReportDrawOutputOutcome | _ReportNumericResolutionOutcome | _SpreadLossOutcome
    ] = Field(min_length=1)


class _ReportDrawOutcomeProvenanceV14(_ReportDrawOutcomeFields):
    """Keep the range-loss and transform fields out of historical schemas."""

    schema_version: Literal["1.3"]
    sampling_recipe: _IndependentRecipe | _ReportSamplingRecipeV12 | _ReportSamplingRecipe
    failure_records: list[_ReportDrawFailureV14]
    output_numeric_profile: Literal["float32_finite_support_v1"]

    @model_validator(mode="after")
    def validate_draw_profile(self) -> _ReportDrawOutcomeProvenanceV14:
        """Require a matching numeric profile or a recorded output collapse."""
        recipe = self.sampling_recipe
        reasons = {
            item.error_type
            for record in self.failure_records
            for item in record.output_outcomes
            if isinstance(item, _SpreadLossOutcome)
        }
        if not isinstance(recipe, _IndependentRecipe) and (
            not reasons or "independent_draw_spread_not_established" in reasons
        ):
            raise ValueError("independent numeric profile is missing")
        if "qmc_draw_spread_not_established" in reasons and (
            recipe.config.mc_sampling_method not in {"sobol", "halton"}
            or isinstance(recipe, (_IndependentRecipe, _ReportSamplingRecipeV12))
        ):
            raise ValueError("QMC input resolution loss requires a marginal QMC recipe")
        if "gaussian_draw_spread_not_established" in reasons and not isinstance(
            recipe, _ReportSamplingRecipeV12
        ):
            raise ValueError("Gaussian numeric profile is missing")
        if (
            isinstance(recipe, _ReportSamplingRecipeV12)
            and sum(batch.draw_count for batch in recipe.gaussian_numeric_profile.draw_batches)
            != self.attempted_draw_count
        ):
            raise ValueError("Gaussian batch trace does not cover attempted draws")
        return self


class _PropagationReportFields(BaseModel):
    """Shared fields of Science-owned propagation reports."""

    ARTIFACT_SCHEMA_NAME: ClassVar[str] = "polisyos.foundry.PropagationReport"
    ARTIFACT_KIND: ClassVar[Literal["foundry.propagation_report"]] = "foundry.propagation_report"
    ARTIFACT_MEDIA_TYPE: ClassVar[Literal["application/json"]] = "application/json"

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    input_envelope_count: StrictInt = Field(ge=0)
    output_metric_count: StrictInt = Field(ge=0)
    mapped_param_count: StrictInt = Field(ge=0)
    mapped_params: list[StrictStr]
    mapping_status: Literal[
        "candidate_only", "consumer_asserted", "partial", "resolved", "unresolved"
    ]
    mapping_source: Literal["execute_response_matrix", "caller_parameters", "not_established"]
    mapping_basis_status: Literal["candidate_only", "consumer_asserted", "not_established"]
    unmapped_metric_ids: list[StrictStr]
    missing_output_metric_ids: list[StrictStr]
    methods: list[Literal["delta_method", "monte_carlo", "analytical", "none"]]
    diagnostics: list[_ReportMetricDiagnostic]
    incomplete_output_metric_ids: list[StrictStr]
    response_basis_candidate: _ReportResponseBasisCandidate | None = None
    state_slot_outputs: dict[StrictStr, _ReportStateSlotOutput] | None = None


class PropagationReportV11(_PropagationReportFields):
    """Science-owned strict DTO for the historical PropagationReport 1.1 grammar."""

    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.1"
    schema_version: Literal["1.1"]
    draw_outcome_provenance: _ReportDrawOutcomeProvenance | None = None


class PropagationReportV12(_PropagationReportFields):
    """Science-owned strict DTO for Gaussian-joint PropagationReport 1.2."""

    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.2"
    schema_version: Literal["1.2"]
    draw_outcome_provenance: _ReportDrawOutcomeProvenanceV12


class PropagationReportV13(_PropagationReportFields):
    """Science-owned DTO for output-resolution-aware propagation reports."""

    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.3"
    schema_version: Literal["1.3"]
    draw_outcome_provenance: _ReportDrawOutcomeProvenanceV13


class PropagationReportV14(_PropagationReportFields):
    """Bind independent binary64 transforms and erased ranges to the actual draws."""

    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.4"
    schema_version: Literal["1.4"]
    draw_outcome_provenance: (
        _ReportDrawOutcomeProvenanceV14
        | _ReportDrawOutcomeProvenanceV13
        | _ReportDrawOutcomeProvenanceV12
    )
    state_aggregates: dict[StrictStr, ActiveAgentSumBinding] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )

    @model_validator(mode="after")
    def validate_aggregate_subjects(self) -> PropagationReportV14:
        """Require a distinct bound descriptor for every selected derived subject."""
        outputs = self.state_slot_outputs or {}
        derived = {key for key in outputs if key.startswith("aggregate.")}
        if not derived and not isinstance(
            self.draw_outcome_provenance, _ReportDrawOutcomeProvenanceV14
        ):
            raise ValueError("a scalar 1.4 report requires the 1.3 sampling ledger")
        if derived != set(self.state_aggregates):
            raise ValueError("state aggregate roster differs from the selected derived subjects")
        for key, binding in self.state_aggregates.items():
            output = outputs[key]
            if (
                binding.subject_id != key
                or output.subject_id != key
                or binding.state_path != output.state_path
                or binding.unit_id != output.unit_id
            ):
                raise ValueError("state aggregate differs from the selected subject or unit")
        return self


def _simulation_result_ref(selector: object) -> SimulationResultRef:
    """Normalize a caller selector to the Core-owned typed SimulationResult ref."""
    if isinstance(selector, str) or is_artifact_id(selector):
        return SimulationResultRef(artifact_id=ArtifactID.model_validate(selector))
    if isinstance(selector, BaseModel):
        payload: object = selector.model_dump(mode="python")
    else:
        payload = selector
    if not isinstance(payload, Mapping):
        raise TypeError("simulation_result_selector_malformed")
    return SimulationResultRef.model_validate(dict(payload))


def _neutral_ref(ref: BaseModel) -> ArtifactRefModel:
    """Project an owner ref into the neutral IR carrier without changing its selection."""
    return ArtifactRefModel.model_validate(ref.model_dump(mode="python"))


def _load_validated_uncertainty_source_read(
    store: object,
    selector: object,
) -> _ValidatedUncertaintySourceRead:
    """Read Core and Science uncertainty source DTOs from exact selected CAS profiles.

    The result is a typed transport projection, not an admissibility decision.
    Core validates SimulationResult with its selected-profile reader. Science
    validates PropagationReport against its selected version's strict DTO.
    """
    simulation_ref = profile_bound_ref(store, _simulation_result_ref(selector))
    simulation_result = validate_core_model_json_artifact(
        SimulationResult,
        store,
        simulation_ref,
        manifest_profile_sha256=simulation_ref.manifest_profile_sha256,
    )
    if simulation_result.propagation_report_ref is None:
        raise ValueError("uncertainty_source_propagation_report_ref_missing")

    report_ref = ArtifactRef.model_validate(
        simulation_result.propagation_report_ref.model_dump(mode="python")
    )
    selected_report_ref = profile_bound_ref(store, report_ref)
    report_manifest, _ = read_core_manifest_profile(
        store,
        selected_report_ref,
        manifest_profile_sha256=selected_report_ref.manifest_profile_sha256,
    )
    report_version = (
        None if report_manifest.artifact_schema is None else report_manifest.artifact_schema.version
    )
    report: (
        PropagationReportV11 | PropagationReportV12 | PropagationReportV13 | PropagationReportV14
    )
    if report_version == "1.1":
        report = validate_core_model_json_artifact(
            PropagationReportV11,
            store,
            selected_report_ref,
            manifest_profile_sha256=selected_report_ref.manifest_profile_sha256,
        )
    elif report_version == "1.2":
        report = validate_core_model_json_artifact(
            PropagationReportV12,
            store,
            selected_report_ref,
            manifest_profile_sha256=selected_report_ref.manifest_profile_sha256,
        )
    elif report_version == "1.3":
        report = validate_core_model_json_artifact(
            PropagationReportV13,
            store,
            selected_report_ref,
            manifest_profile_sha256=selected_report_ref.manifest_profile_sha256,
        )
    elif report_version == "1.4":
        report = validate_core_model_json_artifact(
            PropagationReportV14,
            store,
            selected_report_ref,
            manifest_profile_sha256=selected_report_ref.manifest_profile_sha256,
        )
    else:
        raise ValueError("uncertainty_source_propagation_report_version_unsupported")
    return _ValidatedUncertaintySourceRead(
        simulation_result_ref=_neutral_ref(simulation_ref),
        simulation_result=simulation_result,
        propagation_report_ref=_neutral_ref(selected_report_ref),
        propagation_report=report,
    )


_SOURCE_OWNER_READ_ERRORS = (
    AttributeError,
    KeyError,
    OSError,
    RuntimeError,
    TypeError,
    ValidationError,
    ValueError,
)


def _reconcile_source_owner_validation(
    limitation_codes: tuple[str, ...],
) -> tuple[str, ...]:
    return tuple(
        code for code in limitation_codes if code != "source_owner_validation_not_performed"
    )


_DRAW_REPLAY_GAPS = frozenset(
    {
        "draw_success_ledger_missing",
        "draw_basis_verifier_missing",
        "execute_response_basis_revalidation_not_performed_by_ir",
    }
)
_EXPECTED_DRAW_READER_LIMITATIONS = _DRAW_REPLAY_GAPS | {
    "source_owner_validation_not_performed",
    "external_parameter_unit_authority_not_established",
}


def _selected_draw_members(
    store: FileSystemCAS,
    projection: _ValidatedUncertaintySourceRead,
    result: PersistedUncertaintySubjectProjection,
) -> dict[str, PersistedUncertaintySubjectProjection]:
    """Read every output of the selected propagation in actual evaluator order."""
    report = projection.propagation_report
    outputs = report.state_slot_outputs or {}
    slots = tuple(row.metric_id for row in report.diagnostics)
    simulation = projection.simulation_result
    references = simulation.uncertainty_envelopes or {}
    if (
        not slots
        or result.subject_id not in outputs
        or len(slots) != len(set(slots))
        or report.output_metric_count != len(slots)
        or set(outputs) != set(slots)
        or set(references) != set(slots)
        or report.methods != ["monte_carlo"] * len(slots)
        or any(row.method != "monte_carlo" for row in report.diagnostics)
        or report.mapping_source != "execute_response_matrix"
    ):
        raise ValueError("draw outcome ledger output roster mismatch")
    selected = ArtifactRef.model_validate(
        projection.simulation_result_ref.model_dump(mode="python")
    )
    edges = store.get_manifest(selected).inputs
    bound_slots = sorted(
        edge.role for edge in edges if edge.role.startswith("state_slot_envelope.")
    )
    if bound_slots != sorted(f"state_slot_envelope.{slot}" for slot in slots):
        raise ValueError("draw outcome ledger simulation slot roster mismatch")

    members: dict[str, PersistedUncertaintySubjectProjection] = {}
    reader = ensure_ir_artifact_store(store)
    for slot in slots:
        member = (
            result
            if slot == result.subject_id
            else load_simulation_result_subject_uncertainty_projection(
                reader,
                projection.simulation_result_ref,
                subject_kind="state_slot",
                subject_id=slot,
            )
        )
        if (
            member.envelope is None
            or member.envelope_ref is None
            or member.envelope_ref.manifest_profile_sha256 is None
            or member.envelope_ref != references[slot]
            or outputs[slot].envelope_ref != references[slot]
            or set(member.limitation_codes) - _EXPECTED_DRAW_READER_LIMITATIONS
        ):
            raise ValueError("draw outcome ledger selected member is unavailable")
        members[slot] = member
    return members


def _verify_state_slot_draws(
    store: FileSystemCAS,
    projection: _ValidatedUncertaintySourceRead,
    result: PersistedUncertaintySubjectProjection,
) -> VerifiedStateSlotDrawProjection | None:
    """Reopen the exact source and replay local draws without physical executions."""
    import polisyos.foundry.uncertainty as foundry_uncertainty
    from polisyos.foundry.calibration.identifiability import load_execute_response_basis_candidate

    if foundry_uncertainty.PropagationDispatcher is None:
        raise ImportError("Foundry uncertainty dispatcher is unavailable")

    from polisyos.foundry.uncertainty import MonteCarloDrawOutcomeLedger
    from polisyos.scientist.nodes.builtins.simulate.propagate_uncertainty import (
        _DRAW_LEDGER_PRODUCER,
        _DRAW_LEDGER_ROLE,
        PropagationDispatcher,
        _build_execute_response_state_projection_fn,
        _input_ref,
        _load_calibration_response_source,
        _mark_sensitivity_mapping,
        _mark_state_slot_projection,
        _response_lineage_inputs,
        _selected_manifest,
        _supports_response_draw_replay,
    )

    report_ref = ArtifactRef.model_validate(
        projection.propagation_report_ref.model_dump(mode="python")
    )
    report_manifest = store.get_manifest(report_ref)
    edges = [edge for edge in report_manifest.inputs if edge.role == _DRAW_LEDGER_ROLE]
    if not edges:
        return None
    if len(edges) != 1 or edges[0].manifest_profile_sha256 is None:
        raise ValueError("draw outcome ledger must have one selected report edge")
    edge = edges[0]
    ledger_ref = ArtifactRef(
        artifact_id=edge.artifact_id,
        kind=MonteCarloDrawOutcomeLedger.ARTIFACT_KIND,
        media_type=MonteCarloDrawOutcomeLedger.ARTIFACT_MEDIA_TYPE,
        manifest_profile_sha256=edge.manifest_profile_sha256,
    )
    report = projection.propagation_report
    claim = report.response_basis_candidate
    outputs = report.state_slot_outputs or {}
    if (
        claim is None
        or not outputs
        or report.input_envelope_count != 1
        or report.output_metric_count != len(outputs)
        or projection.simulation_result.propagation_config_ref != claim.propagation_config_ref
    ):
        raise ValueError("draw outcome ledger lacks the bounded response projection")

    config_ref = claim.propagation_config_ref
    _selected_manifest(
        store,
        config_ref,
        expected_kind="foundry.propagation_config",
        model=PropagationConfig,
        expected_schema="polisyos.foundry.PropagationConfig",
        expected_version="1.0",
    )
    config = validate_core_model_json_artifact(
        PropagationConfig,
        store,
        config_ref,
        manifest_profile_sha256=config_ref.manifest_profile_sha256,
    )
    if not _supports_response_draw_replay(
        config, inputs=report.input_envelope_count, outputs=report.output_metric_count
    ):
        raise ValueError("draw outcome ledger is outside the bounded replay profile")

    members = _selected_draw_members(store, projection, result)
    candidate = load_execute_response_basis_candidate(store, claim.selected_simulation_result_ref)
    source = _load_calibration_response_source(store, claim.calibration_report_ref, candidate)
    if (
        len(source.input_envelopes) != 1
        or candidate.source_simulation_result_ref != claim.source_simulation_result_ref
        or candidate.diagnostic_ref != claim.diagnostic_ref
        or candidate.sensitivity_matrix_ref != claim.sensitivity_matrix_ref
        or candidate.source_inputs != claim.source_inputs
        or source.basis_ref != claim.calibration_execution_input_basis_ref
        or tuple(claim.limitation_codes) != source.limitation_codes
        or set(claim.state_slot_to_moment) != set(members)
        or any(
            {
                name: entry.model_dump(mode="json", exclude_unset=True)
                for name, entry in output.input_envelope_sources.items()
            }
            != source.input_envelope_sources
            for output in outputs.values()
        )
    ):
        raise ValueError("draw outcome ledger does not bind the recomputed response source")
    ledger_manifest = store.get_manifest(ledger_ref)
    expected_inputs = [
        *_response_lineage_inputs(candidate, source, config_ref=config_ref),
        *(
            _input_ref(ref, role=f"state_slot_envelope.{slot}")
            for slot, ref in (projection.simulation_result.uncertainty_envelopes or {}).items()
        ),
    ]
    if (
        ledger_manifest.producer != _DRAW_LEDGER_PRODUCER
        or sorted(ledger_manifest.inputs, key=lambda item: item.role)
        != sorted(expected_inputs, key=lambda item: item.role)
        or sorted(
            (item for item in report_manifest.inputs if item.role != _DRAW_LEDGER_ROLE),
            key=lambda item: item.role,
        )
        != sorted(expected_inputs, key=lambda item: item.role)
    ):
        raise ValueError("draw outcome ledger selected lineage mismatch")
    ledger = validate_core_model_json_artifact(
        MonteCarloDrawOutcomeLedger,
        store,
        ledger_ref,
        manifest_profile_sha256=edge.manifest_profile_sha256,
    )
    if ledger.requested_draw_count != config.mc_n_samples:
        raise ValueError("draw outcome ledger differs from the selected requested denominator")

    slots = list(members)
    if ledger.output_metric_ids != tuple(slots):
        raise ValueError("draw outcome ledger differs from the selected output order")
    fn, mapped, statuses, missing = _build_execute_response_state_projection_fn(
        candidate,
        selected_state_slot_ids=slots,
        input_envelopes=source.input_envelopes,
        response_source=source,
    )
    if (
        sorted(claim.missing_parameter_envelopes) != sorted(missing)
        or report.mapped_param_count != len(mapped)
        or report.mapped_params != sorted(mapped)
        or report.mapping_basis_status != "candidate_only"
        or report.mapping_status != claim.mapping_status
    ):
        raise ValueError("draw outcome ledger mapping differs from the selected response")
    aggregates = report.state_aggregates if isinstance(report, PropagationReportV14) else {}
    for slot, output in outputs.items():
        moment = output.response_moment
        if (
            candidate.response_slots.get(moment) != slot
            or aggregates.get(slot) != candidate.aggregate_bindings.get(moment)
            or output.state_path != candidate.state_paths[moment]
            or output.unit_id != candidate.moment_unit_ids[moment]
            or claim.state_slot_to_moment[slot] != moment
        ):
            raise ValueError("draw outcome ledger subject differs from the selected state slot")

    # Never join a successful subset as though all outputs shared its denominator.
    paired = len(slots) > 1
    if paired and (
        missing
        or report.incomplete_output_metric_ids
        or report.missing_output_metric_ids
        or report.unmapped_metric_ids
        or report.mapping_status != "candidate_only"
        or ledger.fully_successful_draw_count != ledger.requested_draw_count
        or ledger.input_identity_status != "content_hashed"
        or any(
            ledger.output_success_draw_indices_by_metric[slot] != ledger.draw_indices
            for slot in slots
        )
    ):
        raise ValueError("joint draw outcome coverage is incomplete")

    replay = PropagationDispatcher(config, capture_draw_outcome_ledger=True).propagate(
        simulation_fn=fn,
        nominal_params={name: env.point_estimate for name, env in source.input_envelopes.items()},
        input_envelopes=source.input_envelopes,
        output_metric_ids=slots,
    )
    if [item.metric_id for item in replay] != slots:
        raise ValueError("selected response replay differs from the requested output roster")
    if ledger != MonteCarloDrawOutcomeLedger.model_validate_json(
        json.dumps(replay[0].diagnostics[_DRAW_LEDGER_ROLE], allow_nan=False)
    ):
        raise ValueError("draw outcome ledger differs from local replay")
    columns: list[ReplayedStateSlotColumn] = []
    for emitted in replay:
        slot = emitted.metric_id
        output = outputs[slot]
        member = members[slot]
        replay_envelope = _mark_state_slot_projection(
            _mark_sensitivity_mapping(
                emitted,
                mapping_source="execute_response_matrix",
                mapping_status=statuses[slot],
            ),
            candidate=candidate,
            response_source=source,
            moment_name=output.response_moment,
        )
        if (
            replay_envelope != member.envelope
            or report.draw_outcome_provenance is None
            or report.draw_outcome_provenance.model_dump(mode="json")
            != emitted.diagnostics["draw_outcome_provenance"]
        ):
            raise ValueError("selected envelope or draw provenance differs from local replay")
        if paired:
            payload = replay_envelope.distribution_payload
            if (
                member.envelope_ref is None
                or not isinstance(payload, PosteriorSamplesCarrier)
                or payload.sample_axis != "draw"
                or payload.weights is not None
                or len(payload.samples) != ledger.requested_draw_count
                or replay_envelope.sample_size != ledger.requested_draw_count
            ):
                raise ValueError("selected output cannot be paired by logical draw index")
            columns.append(
                ReplayedStateSlotColumn(
                    subject_id=slot,
                    unit_id=output.unit_id,
                    envelope_ref=member.envelope_ref,
                    samples=payload.samples,
                    aggregation=aggregates.get(slot),
                )
            )
    covariance: tuple[tuple[float, ...], ...] = ()
    if paired:
        from polisyos.foundry.uncertainty import empirical_weighted_moments

        rows = tuple(zip(*(column.samples for column in columns), strict=True))
        _, moments = empirical_weighted_moments(rows, (1.0,) * len(rows))
        covariance = tuple(tuple(float(value) for value in row) for row in moments)
    retained = [code for code in result.limitation_codes if code not in _DRAW_REPLAY_GAPS]
    return VerifiedStateSlotDrawProjection(
        subject_kind=result.subject_kind,
        subject_id=result.subject_id,
        envelope=result.envelope,
        envelope_ref=result.envelope_ref,
        limitation_codes=tuple(dict.fromkeys([*retained, *source.limitation_codes])),
        draw_ledger_ref=_neutral_ref(ledger_ref),
        joint_draw_indices=ledger.draw_indices if paired else (),
        joint_columns=tuple(columns),
        joint_population_covariance=covariance,
    )


def load_science_simulation_result_uncertainty_admission(
    store: object,
    selector: object,
    metric_id: str,
) -> PersistedUncertaintyAdmission:
    # Only the store, selected SimulationResult ref, and metric subject are caller supplied.
    # Core SimulationResult and Science PropagationReport validators are hardwired here.
    try:
        projection = _load_validated_uncertainty_source_read(store, selector)
    except _SOURCE_OWNER_READ_ERRORS:
        return PersistedUncertaintyAdmission(None, ("source_owner_validation_refused",))

    admission = load_simulation_result_uncertainty_admission(
        ensure_ir_artifact_store(store),
        projection.simulation_result_ref,
        metric_id,
    )
    return replace(
        admission,
        limitation_codes=_reconcile_source_owner_validation(admission.limitation_codes),
    )


def load_science_simulation_result_subject_uncertainty_projection(
    store: object,
    selector: object,
    *,
    subject_kind: Literal["metric", "state_slot"],
    subject_id: str,
) -> PersistedUncertaintySubjectProjection:
    """Resolve the selected candidate and, when supported, verify its exact draws."""
    try:
        projection = _load_validated_uncertainty_source_read(store, selector)
    except _SOURCE_OWNER_READ_ERRORS:
        return PersistedUncertaintySubjectProjection(
            subject_kind=subject_kind,
            subject_id=str(subject_id),
            envelope=None,
            envelope_ref=None,
            limitation_codes=("source_owner_validation_refused",),
        )

    result = load_simulation_result_subject_uncertainty_projection(
        ensure_ir_artifact_store(store),
        projection.simulation_result_ref,
        subject_kind=subject_kind,
        subject_id=subject_id,
    )
    result = replace(
        result,
        limitation_codes=_reconcile_source_owner_validation(result.limitation_codes),
    )
    if (
        subject_kind != "state_slot"
        or result.envelope is None
        or not isinstance(store, FileSystemCAS)
        or _simulation_result_ref(selector).manifest_profile_sha256 is None
    ):
        return result
    try:
        verified = _verify_state_slot_draws(store, projection, result)
    except _SOURCE_OWNER_READ_ERRORS:
        return replace(
            result, limitation_codes=(*result.limitation_codes, "draw_basis_revalidation_refused")
        )
    if verified is None:
        return result
    return verified


def _verified_single_draw_witness_payload(
    store: FileSystemCAS,
    simulation_result_ref: SimulationResultRef | ArtifactRefModel,
    *,
    draw_index: int,
    subject_ids: tuple[str, ...],
) -> SingleDrawInputWitness:
    """Build an in-memory witness only from a freshly replayed paired projection."""
    from polisyos.foundry.uncertainty import SingleDrawInputColumn, SingleDrawInputWitness

    if type(draw_index) is not int or draw_index < 0:
        raise ValueError("single_draw_index_invalid")
    if not subject_ids or len(set(subject_ids)) != len(subject_ids):
        raise ValueError("single_draw_subject_set_requires_unique_values")
    if any(not subject or subject != subject.strip() for subject in subject_ids):
        raise ValueError("single_draw_subject_id_invalid")
    projection = load_science_simulation_result_subject_uncertainty_projection(
        store,
        simulation_result_ref,
        subject_kind="state_slot",
        subject_id=subject_ids[0],
    )
    if not isinstance(projection, VerifiedStateSlotDrawProjection):
        raise ValueError("single_draw_requires_recomputed_joint_state_slot_projection")
    if (
        projection.draw_ledger_ref.manifest_profile_sha256 is None
        or draw_index not in projection.joint_draw_indices
        or len(projection.joint_draw_indices) != len(set(projection.joint_draw_indices))
    ):
        raise ValueError("single_draw_index_not_in_selected_draw_ledger")
    position = projection.joint_draw_indices.index(draw_index)
    columns_by_id = {column.subject_id: column for column in projection.joint_columns}
    if len(columns_by_id) != len(projection.joint_columns):
        raise ValueError("single_draw_projection_subjects_not_unique")
    selected_columns = []
    for subject_id in subject_ids:
        column = columns_by_id.get(subject_id)
        if (
            column is None
            or column.aggregation is not None
            or len(column.samples) != len(projection.joint_draw_indices)
            or column.envelope_ref.manifest_profile_sha256 is None
        ):
            raise ValueError("single_draw_requires_direct_scalar_state_slot_columns")
        selected_columns.append(
            SingleDrawInputColumn(
                subject_id=column.subject_id,
                unit_id=column.unit_id,
                envelope_ref=column.envelope_ref,
                value=float(column.samples[position]),
            )
        )
    return SingleDrawInputWitness(
        simulation_result_ref=_neutral_ref(_simulation_result_ref(simulation_result_ref)),
        draw_ledger_ref=projection.draw_ledger_ref,
        draw_index=draw_index,
        columns=tuple(selected_columns),
    )


def _persist_verified_state_slot_draw_input_witness(
    store: FileSystemCAS,
    simulation_result_ref: SimulationResultRef | ArtifactRefModel,
    *,
    draw_index: int,
    subject_ids: tuple[str, ...],
) -> SingleDrawInputWitnessRef:
    """Persist one exact pair from Scientist's verified draw replay for Foundry."""
    from polisyos.foundry.uncertainty import persist_single_draw_input_witness

    witness = _verified_single_draw_witness_payload(
        store,
        simulation_result_ref,
        draw_index=draw_index,
        subject_ids=subject_ids,
    )
    return persist_single_draw_input_witness(store, witness)


def read_verified_single_draw_execution_binding(
    store: FileSystemCAS, ref: SingleDrawExecutionBindingRef
) -> SingleDrawExecutionBindingRecord:
    """Reopen one candidate graph binding and recheck its exact Science draw.

    This is the read entry point for offline inspection. It replays both the
    Foundry semantic input and output chain and the Scientist draw provenance;
    the lower-level Foundry artifact reader remains private so callers cannot
    mistake an unchecked witness for a verified draw.
    """
    from polisyos.foundry.uncertainty import (
        SingleDrawExecutionBindingRef,
        load_single_draw_input_witness,
        replay_single_draw_execution_binding_candidate,
    )

    selected_ref = SingleDrawExecutionBindingRef.model_validate(ref, strict=True)
    record = replay_single_draw_execution_binding_candidate(store, selected_ref)
    witness = load_single_draw_input_witness(store, record.witness_ref)
    expected = _verified_single_draw_witness_payload(
        store,
        witness.simulation_result_ref,
        draw_index=witness.draw_index,
        subject_ids=tuple(column.subject_id for column in witness.columns),
    )
    # The fresh projection may carry more specific ArtifactRef subclasses
    # than the generic ref fields in the persisted witness. Compare their
    # validated full payloads so profiles and values stay exact without
    # making Python subclass identity part of the evidence.
    if expected.model_dump(mode="json") != witness.model_dump(mode="json"):
        raise ValueError("single_draw_input_witness_science_replay_mismatch")
    return record


__all__ = [
    "PropagationReportV11",
    "PropagationReportV12",
    "PropagationReportV13",
    "PropagationReportV14",
    "ReplayedStateSlotColumn",
    "VerifiedStateSlotDrawProjection",
    "load_science_simulation_result_subject_uncertainty_projection",
    "load_science_simulation_result_uncertainty_admission",
    "read_verified_single_draw_execution_binding",
]
