"""Public analytics sensitivity module API."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.ir.analytics.estimand import DistributionDomain, DistributionRef, load_estimand_ast
from polisyos.ir.artifacts.contracts import ArtifactOwnerDeclaration, CanonInfo, InputRef
from polisyos.ir.artifacts.io import _get_owned_json_artifact, _put_owned_json_artifact
from polisyos.ir.migrations.base import (
    CompatibilityMode,
    IRCompatibilityKind,
    IRRepresentationKey,
    IRRepresentationRegistration,
    ResolvedSchemaAdmission,
    register_ir_representation,
    register_schema_version,
)
from polisyos.ir.model_layer.canon import CanonSpec
from polisyos.ir.registry.refs import (
    ArtifactRefModel,
    CausalSensitivityResultRef,
    EstimandASTRef,
    SensitivityAnalysisBundleRef,
)

if TYPE_CHECKING:
    from polisyos.ir.artifacts import ArtifactStore


def e_value_from_risk_ratio(risk_ratio: float) -> float:
    """Convert a finite positive risk ratio into a confounding E-value."""
    if not math.isfinite(risk_ratio) or risk_ratio <= 0.0:
        raise ValueError("E-value requires a finite positive risk ratio")
    rr = risk_ratio if risk_ratio >= 1.0 else 1.0 / risk_ratio
    e_value = rr + math.sqrt(rr * (rr - 1.0))
    if not math.isfinite(e_value):
        raise ValueError("E-value must be finite")
    return e_value


class BinaryRiskSensitivityCandidate(BaseModel):
    """Candidate-only E-value basis for a selected full-population binary TMLE."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    profile: Literal["selected_binary_tmle_risk_ratio.v1"] = "selected_binary_tmle_risk_ratio.v1"
    authority_purpose: Literal["diagnostic_candidate_only"] = "diagnostic_candidate_only"
    effect_scale: Literal["risk_ratio"] = "risk_ratio"
    run_id: str = Field(min_length=1)
    observational_data_ref: ArtifactRefModel
    estimand_ref: EstimandASTRef
    method_result_ref: ArtifactRefModel
    method_evidence_ref: ArtifactRefModel
    risk_control: float = Field(strict=True, gt=0.0, lt=1.0)
    risk_treated: float = Field(strict=True, gt=0.0, lt=1.0)
    control_event_count: int = Field(strict=True, ge=1)
    control_count: int = Field(strict=True, ge=2)
    treated_event_count: int = Field(strict=True, ge=1)
    treated_count: int = Field(strict=True, ge=2)

    @model_validator(mode="after")
    def _validate_basis(self) -> BinaryRiskSensitivityCandidate:
        if (
            self.control_event_count >= self.control_count
            or self.treated_event_count >= self.treated_count
        ):
            raise ValueError("binary risk candidate requires both outcomes in each selected arm")
        if (
            self.method_result_ref.kind != "scientist.method_result.causal.treatment_effects"
            or self.method_evidence_ref.kind != "scientist.method_evidence"
        ):
            raise ValueError("binary risk candidate requires the causal method result and evidence")
        if any(
            ref.manifest_profile_sha256 is None or ref.media_type != "application/json"
            for _, ref in self._lineage_refs()
        ):
            raise ValueError("binary risk candidate requires exact selected JSON input views")
        e_value_from_risk_ratio(self.risk_ratio)
        return self

    @property
    def risk_ratio(self) -> float:
        """Risk under treatment divided by risk under control for the same target."""
        return self.risk_treated / self.risk_control

    @property
    def e_value(self) -> float:
        """The finite explanatory diagnostic on the selected risk-ratio scale."""
        return e_value_from_risk_ratio(self.risk_ratio)

    def _lineage_refs(self) -> tuple[tuple[str, ArtifactRefModel], ...]:
        return (
            ("causal_observational_data", self.observational_data_ref),
            ("causal_binary_event_estimand", self.estimand_ref),
            ("causal_method_result", self.method_result_ref),
            ("causal_method_evidence", self.method_evidence_ref),
        )

    def lineage_inputs(self) -> list[InputRef]:
        """Return the exact input roles bound by this candidate."""
        return [
            InputRef(
                artifact_id=ref.artifact_id,
                role=role,
                manifest_profile_sha256=ref.manifest_profile_sha256,
            )
            for role, ref in self._lineage_refs()
        ]


def _require_selected_inputs(expected: Sequence[InputRef], actual: object) -> None:
    for ref in expected:
        matches = (
            [item for item in actual if getattr(item, "role", None) == ref.role]
            if isinstance(actual, (tuple, list))
            else []
        )
        if len(matches) != 1 or (
            str(getattr(matches[0], "artifact_id", "")) != str(ref.artifact_id)
            or getattr(matches[0], "manifest_profile_sha256", None) != ref.manifest_profile_sha256
        ):
            raise ValueError(f"binary risk candidate selected input mismatch: {ref.role}")


def validate_binary_event_estimand(
    store: ArtifactStore, estimand_ref: EstimandASTRef, observation_ref: ArtifactRefModel
) -> None:
    """Admit the selected event P(outcome ∈ {1} | do(treatment)) on these rows."""
    if (
        estimand_ref.manifest_profile_sha256 is None
        or observation_ref.manifest_profile_sha256 is None
    ):
        raise ValueError("binary event estimand requires selected estimand and observation views")
    estimand = load_estimand_ast(store, estimand_ref)
    _require_selected_inputs(
        [
            InputRef(
                artifact_id=observation_ref.artifact_id,
                role="causal_observational_data",
                manifest_profile_sha256=observation_ref.manifest_profile_sha256,
            )
        ],
        getattr(store.get_manifest(estimand_ref), "inputs", None),
    )
    root = estimand.root
    if (
        estimand.object_kind != "scalar"
        or estimand.treatment != "treatment"
        or estimand.outcome != "outcome"
        or estimand.side_conditions
        or not isinstance(root, DistributionRef)
        or root.domain != DistributionDomain.SOURCE
        or root.variables != ("outcome",)
        or root.intervention_set != ("treatment",)
        or root.conditioning
        or root.side_conditions
        or root.dataset_ref not in (None, str(observation_ref.artifact_id))
        or root.event is None
        or root.event.variable != "outcome"
        or root.event.relation != "in_set"
        or root.event.value_ref != (1.0,)
    ):
        raise ValueError("selected estimand does not declare the supported binary event")


class BenchmarkResult(BaseModel):
    """Cinelli-Hazlett benchmarking result relative to a named observed covariate.

    Quantifies how much confounding would be needed (relative to this covariate's
    association strength) to explain away the estimated effect.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    covariate_name: str
    r2yd_x: float | None = None
    """Partial R² of this covariate on outcome (controlling for treatment + other covariates)."""
    r2td_x: float | None = None
    """Partial R² of this covariate on treatment (controlling for other covariates)."""
    bias_scale: float | None = None
    """How many times this covariate's confounding would be needed to explain away the effect.
    Computed as r2td_x / partial_r2_treatment. Values > 1 indicate the effect is more robust
    than a confounder with the same strength as this covariate."""
    rv_benchmarked: float | None = None
    """Robustness Value benchmarked relative to this covariate's partial R². Provided by
    sensemakr when available."""
    interpretation: str = ""
    """Human-readable summary of this benchmark."""

    @model_validator(mode="after")
    def _validate(self) -> BenchmarkResult:
        for field in ("r2yd_x", "r2td_x"):
            val = getattr(self, field)
            if val is not None:
                if not math.isfinite(val):
                    raise ValueError(f"{field} must be finite")
                if not (0.0 <= val <= 1.0):
                    raise ValueError(f"{field} must be in [0, 1]")
        return self


class EValueResult(BaseModel):
    """E value result data model."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    raw_effect: float
    rr_equivalent: float = Field(gt=0.0)
    method: str = Field(min_length=1)
    ci_rr: tuple[float, float] | None = None
    ci_crosses_null: bool = False
    details: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate(self) -> EValueResult:
        if not math.isfinite(self.raw_effect):
            raise ValueError("raw_effect must be finite")
        if not math.isfinite(self.rr_equivalent):
            raise ValueError("rr_equivalent must be finite")
        if self.ci_rr is not None:
            lo, hi = self.ci_rr
            if not math.isfinite(lo) or not math.isfinite(hi):
                raise ValueError("ci_rr bounds must be finite")
            if lo <= 0 or hi <= 0:
                raise ValueError("ci_rr bounds must be > 0")
            if lo > hi:
                raise ValueError("ci_rr lower bound cannot exceed upper bound")
        return self


class SensitivityResult(BaseModel):
    """Sensitivity result data model."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: str = Field("1.0", pattern=r"^\d+\.\d+$")

    e_value: float | None = None
    e_value_ci_lower: float | None = None
    conversion_method: str | None = None
    e_value_result: EValueResult | None = None

    robustness_value: float | None = None
    partial_r2_treatment: float | None = None

    rosenbaum_gamma: float | None = None
    rosenbaum_p_value: float | None = None

    interpretation: str = ""
    is_robust: bool = False
    metadata: dict[str, Any] = Field(default_factory=dict)

    benchmark_results: list[BenchmarkResult] = Field(default_factory=list)
    """Cinelli-Hazlett benchmarks relative to named observed covariates."""
    benchmark_covariates: list[str] = Field(default_factory=list)
    """Names of covariates used for benchmarking."""

    @model_validator(mode="after")
    def _validate(self) -> SensitivityResult:
        for field in (
            "e_value",
            "e_value_ci_lower",
            "robustness_value",
            "partial_r2_treatment",
            "rosenbaum_gamma",
            "rosenbaum_p_value",
        ):
            value = getattr(self, field)
            if value is None:
                continue
            if not math.isfinite(value):
                raise ValueError(f"{field} must be finite")

        if self.e_value is not None and self.e_value < 1.0:
            raise ValueError("E-value must be >= 1.0")
        if self.e_value_ci_lower is not None and self.e_value_ci_lower < 1.0:
            raise ValueError("E-value CI lower must be >= 1.0")
        if self.partial_r2_treatment is not None and not (0.0 <= self.partial_r2_treatment <= 1.0):
            raise ValueError("partial_r2_treatment must be in [0,1]")
        if self.rosenbaum_p_value is not None and not (0.0 <= self.rosenbaum_p_value <= 1.0):
            raise ValueError("rosenbaum_p_value must be in [0,1]")
        return self


class BinaryRiskSensitivityResult(SensitivityResult):
    """Sensitivity 1.1 with a required, separate binary-risk diagnostic candidate."""

    schema_version: Literal["1.1"] = "1.1"
    binary_risk_candidate: BinaryRiskSensitivityCandidate

    @model_validator(mode="after")
    def _require_separate_candidate(self) -> BinaryRiskSensitivityResult:
        if any(
            value is not None
            for value in (
                self.e_value,
                self.e_value_ci_lower,
                self.conversion_method,
                self.e_value_result,
            )
        ):
            raise ValueError("candidate E-value is separate from the general sensitivity result")
        return self


class SensitivityAnalysisIndex(BaseModel):
    """Canonical Phase-5 sensitivity index with required uncertainty evidence."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    parameter: str | None = None
    estimate: float | None = None
    standard_error: float | None = None
    ci: tuple[float, float] | None = None
    blocking_reason: str | None = None
    source: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_uncertainty_evidence(self) -> SensitivityAnalysisIndex:
        if self.standard_error is None and self.ci is None and not self.blocking_reason:
            raise ValueError(
                "sensitivity index requires standard_error, ci, or explicit blocking_reason"
            )
        if self.ci is not None and self.ci[0] > self.ci[1]:
            raise ValueError("ci lower bound cannot exceed upper bound")
        return self


class SensitivityAnalysisBundle(BaseModel):
    """Canonical Phase-5 wrapper over causal, dependent, distributional, and DOE indices."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: str = Field("1.0", pattern=r"^\d+\.\d+$")
    kind: Literal["scientist.sensitivity_analysis_bundle"] = "scientist.sensitivity_analysis_bundle"
    bundle_id: str
    indices: list[SensitivityAnalysisIndex] = Field(default_factory=list)
    source_refs: list[str] = Field(default_factory=list)
    source_payloads: dict[str, Any] = Field(default_factory=dict)
    diagnostics: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_indices(self) -> SensitivityAnalysisBundle:
        if not self.indices:
            raise ValueError("SensitivityAnalysisBundle requires at least one index")
        return self


_SENSITIVITY_WIRE_POLICY_REVISION = "1"


def _sensitivity_profile_is_supported(
    profile: CanonInfo, registration: IRRepresentationRegistration
) -> bool:
    """Require the exact canonical profile selected by sensitivity producers."""
    return registration.profile_ref is None and profile == CanonInfo.from_spec(
        CanonSpec(forbid_floats=False)
    )


def _register_sensitivity_owner(
    wire_models: Mapping[str, type[BaseModel]],
    *,
    registry_key: str,
    kind: str,
) -> ArtifactOwnerDeclaration[Any, Any]:
    """Declare the sensitivity family and the exact DTO for each source version."""
    versions = tuple(wire_models)
    schema_version = versions[0]
    model = wire_models[schema_version]
    contract_id = f"ir.analytics.{model.__name__}.owner.v1"
    policy = (f"{contract_id}.schema-version-wire-law", _SENSITIVITY_WIRE_POLICY_REVISION)
    dto_fqn = f"polisyos.ir.analytics.sensitivity.{model.__name__}"

    def payload_version_of(payload: object) -> str | None:
        if not isinstance(payload, Mapping):
            return None
        value = payload.get("schema_version")
        return value if type(value) is str else None

    def validate_source(payload: object, admission: ResolvedSchemaAdmission) -> BaseModel:
        if (
            admission.compatibility_kind
            not in (IRCompatibilityKind.EXACT, IRCompatibilityKind.DIRECT)
            or admission.migration_path
            or not isinstance(payload, Mapping)
        ):
            raise ValueError("sensitivity owner requires an exact or direct typed source")
        expected = admission.source_registration.payload_version
        supplied = payload.get("schema_version")
        if (
            type(expected) is not str
            or type(supplied) is not str
            or supplied != expected
            or expected not in wire_models
        ):
            raise ValueError("sensitivity payload version does not match its exact row")
        source = wire_models[expected].model_validate(payload)
        if getattr(source, "schema_version", None) != expected:
            raise ValueError("sensitivity DTO changed its admitted payload version")
        return source

    def project_for_consumer(source: BaseModel, admission: ResolvedSchemaAdmission) -> BaseModel:
        version = admission.source_registration.payload_version
        if version is None or type(source) is not wire_models.get(version):
            raise TypeError("sensitivity source DTO does not match its owner")
        return source

    owner = ArtifactOwnerDeclaration(
        contract_id=contract_id,
        dto_fqn=dto_fqn,
        abi_key=f"{contract_id}.dto-abi",
        registry_key=registry_key,
        kind=kind,
        media_type="application/json",
        purpose="sensitivity_analysis_artifact",
        policy_revision=f"{contract_id}.admission-policy.v1",
        accepted_wire_policies=(policy,),
        payload_version_of=payload_version_of,
        validate_source=validate_source,
        project_for_consumer=project_for_consumer,
        validate_profile=_sensitivity_profile_is_supported,
    )
    for version in versions:
        current = version == versions[-1]
        register_schema_version(
            registry_key,
            version,
            compatibility=CompatibilityMode.NONE,
            notes=("Owner-bound sensitivity tuple; unknown history remains opaque.",),
        )
        register_ir_representation(
            registry_key=registry_key,
            owner_ref=owner.contract_id,
            dto_abi=owner.dto_fqn,
            wire_policy_ref=policy[0],
            wire_policy_revision=policy[1],
            schema_name=registry_key,
            schema_version=version,
            payload_version=version,
            profile_ref=None,
            readable=True,
            writable=True,
            current=current,
            default_write=current,
            readable_from=(
                (IRRepresentationKey(registry_key, schema_version, schema_version),)
                if version != schema_version
                else ()
            ),
        )
    return owner


_SENSITIVITY_RESULT_WIRE_MODELS = {
    "1.0": SensitivityResult,
    "1.1": BinaryRiskSensitivityResult,
}
_SENSITIVITY_BUNDLE_WIRE_MODELS = {"1.0": SensitivityAnalysisBundle}

_SENSITIVITY_RESULT_OWNER = _register_sensitivity_owner(
    _SENSITIVITY_RESULT_WIRE_MODELS,
    registry_key="ir.sensitivity_result",
    kind="ir.sensitivity_result",
)
_SENSITIVITY_BUNDLE_OWNER = _register_sensitivity_owner(
    _SENSITIVITY_BUNDLE_WIRE_MODELS,
    registry_key="polisyos.scientist.sensitivity_analysis_bundle",
    kind="scientist.sensitivity_analysis_bundle",
)


def _sensitivity_owner_model(
    owner: ArtifactOwnerDeclaration[Any, Any], schema_version: str
) -> type[BaseModel] | None:
    if owner is _SENSITIVITY_RESULT_OWNER:
        return _SENSITIVITY_RESULT_WIRE_MODELS.get(schema_version)
    if owner is _SENSITIVITY_BUNDLE_OWNER:
        return _SENSITIVITY_BUNDLE_WIRE_MODELS.get(schema_version)
    raise ValueError("ir_sensitivity_owner_unknown")


def _persist_sensitivity_owner(
    store: ArtifactStore,
    payload: BaseModel,
    *,
    owner: ArtifactOwnerDeclaration[Any, Any],
    schema_name: str,
    schema_version: str,
    inputs: list[InputRef] | None,
) -> dict[str, str]:
    """Persist a sensitivity DTO only through its owner row."""
    if (
        type(payload) is not _sensitivity_owner_model(owner, schema_version)
        or schema_name != owner.registry_key
    ):
        raise ValueError("ir_sensitivity_owner_mismatch")
    return _put_owned_json_artifact(
        store,
        payload.model_dump(mode="json"),
        owner=owner,
        schema_name=schema_name,
        schema_version=schema_version,
        inputs=inputs,
        canon_spec=CanonSpec(forbid_floats=False),
    )


def persist_sensitivity_result(
    store: ArtifactStore,
    result: SensitivityResult,
    *,
    inputs: list[InputRef] | None = None,
    schema_name: str = "ir.sensitivity_result",
    schema_version: str = "1.0",
) -> CausalSensitivityResultRef:
    """Persist sensitivity result through its exact owner registration."""
    if isinstance(result, BinaryRiskSensitivityResult):
        _require_selected_inputs(result.binary_risk_candidate.lineage_inputs(), inputs)
    ref = _persist_sensitivity_owner(
        store,
        result,
        owner=_SENSITIVITY_RESULT_OWNER,
        schema_name=schema_name,
        schema_version=schema_version,
        inputs=inputs,
    )
    return CausalSensitivityResultRef.model_validate(ref)


def load_sensitivity_result(
    store: ArtifactStore,
    ref: CausalSensitivityResultRef,
) -> SensitivityResult:
    """Load sensitivity result after exact owner admission."""
    if ref.kind != _SENSITIVITY_RESULT_OWNER.kind or ref.media_type != "application/json":
        raise ValueError("ir_sensitivity_owner_mismatch")
    result = _get_owned_json_artifact(store, ref, owner=_SENSITIVITY_RESULT_OWNER)
    if isinstance(result, BinaryRiskSensitivityResult):
        if ref.manifest_profile_sha256 is None:
            raise ValueError("binary risk candidate requires a selected sensitivity view")
        _require_selected_inputs(
            result.binary_risk_candidate.lineage_inputs(),
            getattr(store.get_manifest(ref), "inputs", None),
        )
    return result


def sensitivity_analysis_bundle_from_result(
    result: SensitivityResult,
    *,
    bundle_id: str = "legacy_sensitivity_result",
    source_ref: str | None = None,
) -> SensitivityAnalysisBundle:
    """Wrap a legacy SensitivityResult in the canonical Phase-5 bundle surface."""

    indices: list[SensitivityAnalysisIndex] = []
    source = "legacy_sensitivity_result"
    if result.e_value is not None:
        indices.append(
            SensitivityAnalysisIndex(
                name="e_value",
                estimate=result.e_value,
                ci=(
                    (result.e_value_ci_lower, result.e_value)
                    if result.e_value_ci_lower is not None
                    else None
                ),
                blocking_reason=(
                    None
                    if result.e_value_ci_lower is not None
                    else "legacy e_value lacks uncertainty evidence"
                ),
                source=source,
            )
        )
    if result.robustness_value is not None:
        indices.append(
            SensitivityAnalysisIndex(
                name="robustness_value",
                estimate=result.robustness_value,
                blocking_reason="legacy robustness_value lacks uncertainty evidence",
                source=source,
            )
        )
    if result.rosenbaum_gamma is not None:
        indices.append(
            SensitivityAnalysisIndex(
                name="rosenbaum_gamma",
                estimate=result.rosenbaum_gamma,
                blocking_reason="legacy rosenbaum_gamma lacks uncertainty evidence",
                source=source,
            )
        )
    if not indices:
        indices.append(
            SensitivityAnalysisIndex(
                name="legacy_sensitivity_result",
                blocking_reason="legacy sensitivity result has no reportable index",
                source=source,
            )
        )
    return SensitivityAnalysisBundle(
        bundle_id=bundle_id,
        indices=indices,
        source_refs=[] if source_ref is None else [source_ref],
        source_payloads={"legacy": result.model_dump(mode="json")},
    )


def persist_sensitivity_analysis_bundle(
    store: ArtifactStore,
    bundle: SensitivityAnalysisBundle,
    *,
    inputs: list[InputRef] | None = None,
    schema_name: str = "polisyos.scientist.sensitivity_analysis_bundle",
    schema_version: str = "1.0",
) -> SensitivityAnalysisBundleRef:
    """Persist a canonical sensitivity bundle through its owner."""
    ref = _persist_sensitivity_owner(
        store,
        bundle,
        owner=_SENSITIVITY_BUNDLE_OWNER,
        schema_name=schema_name,
        schema_version=schema_version,
        inputs=inputs,
    )
    return SensitivityAnalysisBundleRef.model_validate(ref)


def load_sensitivity_analysis_bundle(
    store: ArtifactStore,
    ref: SensitivityAnalysisBundleRef,
) -> SensitivityAnalysisBundle:
    """Load a canonical sensitivity bundle after owner admission."""
    if ref.kind != _SENSITIVITY_BUNDLE_OWNER.kind or ref.media_type != "application/json":
        raise ValueError("ir_sensitivity_owner_mismatch")
    return _get_owned_json_artifact(store, ref, owner=_SENSITIVITY_BUNDLE_OWNER)


__all__ = [
    "BenchmarkResult",
    "EValueResult",
    "SensitivityAnalysisBundle",
    "SensitivityAnalysisIndex",
    "SensitivityResult",
    "load_sensitivity_analysis_bundle",
    "load_sensitivity_result",
    "persist_sensitivity_analysis_bundle",
    "persist_sensitivity_result",
    "sensitivity_analysis_bundle_from_result",
]
