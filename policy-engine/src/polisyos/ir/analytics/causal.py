"""Define causal effect reports, proof bundles, and readiness diagnostics."""

from __future__ import annotations

import logging
import math
import re
from enum import Enum
from itertools import pairwise
from typing import Any, ClassVar, Literal, Protocol, TypeGuard

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.ir._internal.validation import ensure_confidence_interval, ensure_finite_numeric
from polisyos.ir.analytics._owner_admission import (
    OwnedJSONRepresentation as _OwnedJSONRepresentation,
)
from polisyos.ir.analytics._owner_admission import (
    declare_model_owner as _declare_model_owner,
)
from polisyos.ir.analytics._owner_admission import (
    owner_profile_for_spec as _owner_profile_for_spec,
)
from polisyos.ir.analytics.administrative_missingness import (
    AdministrativeMissingnessClass,
    MissingnessAssessmentReport,
    MissingnessAssessmentStatus,
)
from polisyos.ir.analytics.dynamic_causal_semantics import (
    DynamicReductionStatus,
    DynamicSemanticsAttachment,
    DynamicSemanticsFamily,
    ForecastInterventionAttachment,
    InterventionKind,
    InterventionScope,
    LocalIndependenceAttachment,
)
from polisyos.ir.analytics.estimand import EstimandAST, SideConditionKind
from polisyos.ir.analytics.negative_certificate import NegativeCertificate
from polisyos.ir.analytics.observed_treatment_support import ObservedTreatmentSupport
from polisyos.ir.analytics.proximal import (
    ProximalIdentificationCertificate,  # noqa: TC001
    ProximalMediationCertificate,  # noqa: TC001
)
from polisyos.ir.analytics.recoverability import (
    JointDecisionCertificate,
    RecoverabilityCertificate,
)
from polisyos.ir.analytics.survey_quality import SurveyQualityCertificate
from polisyos.ir.analytics.transportability import (
    TransportabilityResult,
    TransportabilityStatus,
    TransportMode,
)
from polisyos.ir.analytics.uncertainty import (
    DistributionFamily,
    IntervalSemantics,
    NativeValueEstimandBinding,
    NumericPolicySpec,
    NumericToleranceMode,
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
)
from polisyos.ir.governance.phase1 import Phase1GateSummary
from polisyos.ir.migrations.base import (
    CompatibilityMode as _CompatibilityMode,
)
from polisyos.ir.migrations.base import (
    IRRepresentationKey as _IRRepresentationKey,
)
from polisyos.ir.model_layer.canon import CanonSpec
from polisyos.ir.registry.refs import (
    BridgePlausibilityReportRef,
    CausalEffectReportRef,
    CausalGraphModelRef,
    DataReadinessReportRef,
    DPRobustnessCertificateRef,
    EvidenceBundleRef,
    FrontierSketchRef,
    JointDecisionCertificateRef,
    ProofBundleRef,
    ProofComposabilityCertificateRef,
    ProofWitnessIndexRef,
    ProximalIdentificationCertificateRef,
    RecoverabilityCertificateRef,
    SurveyQualityCertificateRef,
)

logger = logging.getLogger(__name__)

EstimandASTType = EstimandAST
NegativeCertificateType = NegativeCertificate
JointDecisionCertificateType = JointDecisionCertificate
RecoverabilityCertificateType = RecoverabilityCertificate
Phase1GateSummaryType = Phase1GateSummary
EstimandInput = EstimandASTType | dict[str, Any] | None
RecoverabilityInput = (
    RecoverabilityCertificateType | JointDecisionCertificateType | dict[str, Any] | None
)


class _ProofComposabilityCertificateLike(Protocol):
    """Structural input consumed when projecting proof-composability state."""

    @property
    def status(self) -> object: ...

    @property
    def witness_index_ref(self) -> object: ...

    @property
    def proof_support_projection_hash(self) -> str | None: ...

    @property
    def invalidated_by_graph_hashes(self) -> tuple[str, ...]: ...


ComposabilityInput = _ProofComposabilityCertificateLike | dict[str, Any] | None
JointDecisionInput = JointDecisionCertificateType | dict[str, Any] | None


class _IdentificationResultLike(Protocol):
    """Producer-owned ID result fields consumed by the canonical proof adapter."""

    status: object
    algorithm_version: str
    estimand_ast: EstimandInput
    trace: list[str]
    query_str: str
    required_distributions: list[Any]
    metadata: dict[str, Any]


class CausalMethod(str, Enum):
    """Declare which estimator family produced a ``CausalEffectReport``.

    Reporting, diagnostics, and uncertainty conversion use this enum to explain
    estimator provenance and to select method-specific governance checks.
    """

    SYNTHETIC_CONTROL = "synthetic_control"
    DIFFERENCE_IN_DIFFERENCES = "difference_in_differences"
    REGRESSION_DISCONTINUITY = "regression_discontinuity"
    STRUCTURAL_TIME_SERIES = "structural_time_series"
    DOWHY_BACKDOOR = "dowhy_backdoor"
    DOWHY_IV = "dowhy_iv"
    DOWHY_FRONTDOOR = "dowhy_frontdoor"
    PROXIMAL_BRIDGE = "proximal_bridge"
    DISTRIBUTIONAL_TREATMENT_EFFECT = "distributional_treatment_effect"
    ENDOGENOUS_GROUP_INEQUALITY_DECOMPOSITION = "endogenous_group_inequality_decomposition"
    KERNEL_CME = "kernel_cme"
    KERNEL_FRONTDOOR = "kernel_frontdoor"
    KERNEL_TRANSPORT = "kernel_transport"
    KERNEL_DR_CME = "kernel_dr_cme"
    KERNEL_IV = "kernel_iv"
    KERNEL_PROXIMAL_MINIMAX = "kernel_proximal_minimax"
    INTERFERENCE_CATE = "interference_cate"
    CAUSAL_FOREST = "causal_forest"
    FOREST_DR = "forest_dr"
    CAUSAL_BCF = "causal_bcf"
    DOUBLE_ML = "double_ml"
    AIPW = "aipw"
    TMLE = "tmle"
    S_LEARNER = "s_learner"
    T_LEARNER = "t_learner"
    X_LEARNER = "x_learner"
    POLICY_TREE = "policy_tree"
    G_COMPUTATION = "g_computation"
    ST_DSCM_SPDE = "st_dscm_spde"
    ICE_G_FORMULA = "ice_g_formula"
    LTMLE = "ltmle"
    G_ESTIMATION = "g_estimation"
    Q_LEARNING_DTR = "q_learning_dtr"
    A_LEARNING_DTR = "a_learning_dtr"
    OUTCOME_WEIGHTED_LEARNING = "outcome_weighted_learning"
    DOUBLY_ROBUST_DTR = "doubly_robust_dtr"
    OFF_POLICY_EVALUATION = "off_policy_evaluation"
    CAUSAL_BANDIT = "causal_bandit"


_SIGNED_CONTRAST_METHODS = frozenset(
    {
        CausalMethod.AIPW,
        CausalMethod.CAUSAL_BANDIT,
        CausalMethod.CAUSAL_BCF,
        CausalMethod.CAUSAL_FOREST,
        CausalMethod.DIFFERENCE_IN_DIFFERENCES,
        CausalMethod.DISTRIBUTIONAL_TREATMENT_EFFECT,
        CausalMethod.DOUBLE_ML,
        CausalMethod.DOWHY_BACKDOOR,
        CausalMethod.DOWHY_FRONTDOOR,
        CausalMethod.DOWHY_IV,
        CausalMethod.FOREST_DR,
        CausalMethod.INTERFERENCE_CATE,
        CausalMethod.PROXIMAL_BRIDGE,
        CausalMethod.REGRESSION_DISCONTINUITY,
        CausalMethod.S_LEARNER,
        CausalMethod.STRUCTURAL_TIME_SERIES,
        CausalMethod.SYNTHETIC_CONTROL,
        CausalMethod.T_LEARNER,
        CausalMethod.TMLE,
        CausalMethod.X_LEARNER,
    }
)
_UNSIGNED_EFFECT_ESTIMANDS = frozenset(
    {"kernel_distributional_effect", "operator-valued causal effect"}
)


class EstimationStatus(str, Enum):
    """Report whether a causal run produced decision-grade output or failed a gate.

    ``CausalEffectReport`` and its uncertainty conversion read this enum to
    decide whether an estimate is gate-eligible or should emit a non-actionable
    failure envelope.
    """

    SUCCESS = "success"
    INPUT_INVALID = "input_invalid"
    ASSUMPTION_FAILED = "assumption_failed"
    NUMERICAL_FAILURE = "numerical_failure"


class RefutationTestType(str, Enum):
    """Identify which robustness/refutation check generated a diagnostic result."""

    PLACEBO_TREATMENT = "placebo_treatment"
    RANDOM_COMMON_CAUSE = "random_common_cause"
    DATA_SUBSET = "data_subset"
    BOOTSTRAP = "bootstrap"
    UNOBSERVED_COMMON_CAUSE = "unobserved_common_cause"

    @classmethod
    def required_for_dowhy(cls) -> frozenset[RefutationTestType]:
        """Return the checks required to credit a DoWhy estimate."""
        return frozenset(
            (cls.PLACEBO_TREATMENT, cls.RANDOM_COMMON_CAUSE, cls.DATA_SUBSET, cls.BOOTSTRAP)
        )

    @classmethod
    def required_for_method(cls, method: CausalMethod) -> frozenset[RefutationTestType]:
        """Identify the mandatory checks for a supported estimator."""
        if method in (
            CausalMethod.DOWHY_BACKDOOR,
            CausalMethod.DOWHY_IV,
            CausalMethod.DOWHY_FRONTDOOR,
        ):
            return cls.required_for_dowhy()
        return frozenset()


class RefutationResult(BaseModel):
    """Outcome of a single causal refutation or robustness check."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    test_type: RefutationTestType
    original_estimate: float
    refuted_estimate: float | None
    p_value: float | None = Field(default=None, ge=0.0, le=1.0)
    passed: bool
    effect_ratio: float | None
    details: dict[str, Any] = Field(default_factory=dict)

    def passes_current_check(self, original_estimate: float | None) -> bool:
        """Recognize only a current, corroborated positive result."""
        return self.current_verdict(original_estimate) is True

    def current_verdict(self, original_estimate: float | None) -> bool | None:
        """Recheck observed evidence, returning None for absent or inconsistent inputs."""
        if self.details.get("rule") != "refuter_target.v2":
            return None
        if (
            original_estimate is None
            or self.refuted_estimate is None
            or self.p_value is None
            or not math.isclose(
                self.original_estimate, original_estimate, rel_tol=1e-9, abs_tol=1e-12
            )
        ):
            return None
        target = (
            0.0
            if self.test_type == RefutationTestType.PLACEBO_TREATMENT
            else self.original_estimate
        )
        tolerance = self.details.get("effect_tolerance")
        threshold = self.details.get("p_value_threshold")
        if any(
            type(x) not in (float, int) or not math.isfinite(x) or x < 0
            for x in (tolerance, threshold)
        ):
            return None
        if threshold > 1 or self.details.get("reference_effect") != target:
            return None
        measured_pass = (
            self.p_value >= threshold and abs(self.refuted_estimate - target) <= tolerance
        )
        return measured_pass if measured_pass is self.passed else None

    @staticmethod
    def assess_checks(
        rows: list[RefutationResult],
        *,
        method: CausalMethod,
        point: float | None,
    ) -> dict[RefutationTestType, bool | None]:
        """Reconcile observed checks with required coverage and reject duplicates."""
        required = RefutationTestType.required_for_method(method)
        result: dict[RefutationTestType, bool | None] = {}
        for row in rows:
            kind = row.test_type
            result[kind] = None if kind in result else row.current_verdict(point)
        for kind in sorted(required, key=lambda item: item.value):
            result.setdefault(kind, None)
        return result

    @model_validator(mode="after")
    def _check_available_effect(self) -> RefutationResult:
        if self.refuted_estimate is None and (self.passed or self.effect_ratio is not None):
            raise ValueError("missing_refuted_estimate")
        if any(
            v is not None and not math.isfinite(v)
            for v in (self.original_estimate, self.refuted_estimate, self.effect_ratio)
        ):
            raise ValueError("non_finite_refutation")
        return self


class PlaceboResult(BaseModel):
    """Per-unit placebo diagnostic for synthetic-control style methods."""

    model_config = ConfigDict(extra="forbid")

    unit_id: str | int
    effect_estimate: float
    rmspe_pre: float | None = None
    rmspe_post: float | None = None
    rmspe_ratio: float | None = None


class DiagnosticTest(BaseModel):
    """Named diagnostic emitted alongside a causal estimate."""

    model_config = ConfigDict(extra="forbid")

    test_name: str
    statistic: float | None = None
    p_value: float | None = Field(default=None, ge=0.0, le=1.0)
    passed: bool
    details: dict[str, Any] = Field(default_factory=dict)


class ProofBundle(BaseModel):
    """Canonical public proof artifact for causal identification."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: str = Field("1.1", pattern=r"^\d+\.\d+$")
    proof_status: Literal["identified", "non_identified", "oracle_needed"]
    proof_stratum: Literal["A0_trusted", "A1_extended", "A1_dynamic", "A2_oracle_backed"]
    theorem_family: str
    completeness_regime: Literal["complete", "sound_incomplete", "heuristic_backed"]
    implementation_coverage: str
    graph_ref: str | None = None
    query_ref: str | None = None
    proof_trace_ref: EvidenceBundleRef | None = None
    dp_robustness_ref: DPRobustnessCertificateRef | None = None
    frontier_sketch_ref: FrontierSketchRef | None = None
    bridge_plausibility_report_ref: BridgePlausibilityReportRef | None = None
    proximal_certificate_ref: ProximalIdentificationCertificateRef | None = None
    recoverability_certificate_ref: RecoverabilityCertificateRef | None = None
    joint_decision_ref: JointDecisionCertificateRef | None = None
    composability_certificate_ref: ProofComposabilityCertificateRef | None = None
    witness_index_ref: ProofWitnessIndexRef | None = None
    estimand_ast: dict[str, Any] | None = None
    dynamic_semantics: DynamicSemanticsAttachment | None = None
    negative_certificate_summary: str | None = None
    proof_trace: list[str] = Field(default_factory=list)
    composability_status: Literal["reusable", "revalidate", "rederive", "unknown"] = "unknown"
    proof_support_projection_hash: str | None = None
    invalidated_by_graph_hashes: list[str] = Field(default_factory=list)
    uniform_probe_class_ref: str | None = None
    operator_lift_allowed: bool = False
    operator_lift_scope: Literal["none", "finite_audit_basis", "whole_probe_space"] = "none"
    operator_lift_reason: str | None = None
    operator_lift_failure_reason: str | None = None
    assumptions: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class TransportabilityProofReviewGrade(str, Enum):
    """Review disposition for a transport result before protected reuse.

    ``NO_ADDITIONAL_REVIEW`` requires an independently verified proof basis;
    this result-only classifier does not currently have one. A backend label is
    not proof provenance. Y0 results remain review required while source-data
    predicates are unresolved. ``UNKNOWN`` means the producer or its operation
    scope could not be validated and must fail closed.
    """

    NOT_APPLICABLE = "not_applicable"
    NO_ADDITIONAL_REVIEW = "no_additional_review"
    REVIEW_REQUIRED = "review_required"
    UNKNOWN = "unknown"


def transportability_proof_review_grade(
    result: TransportabilityResult,
) -> TransportabilityProofReviewGrade:
    """Recompute the transport-result review grade from its scoped producer data.

    A caller-provided review Boolean can only raise the grade. Backend labels
    cannot lower an unknown grade or establish verifier provenance. This
    function never grants data, legal, publication, or institutional authority.
    """
    if result.requires_expert_review or result.expert_review_reasons:
        return TransportabilityProofReviewGrade.REVIEW_REQUIRED

    metadata = result.metadata if isinstance(result.metadata, dict) else {}
    ast = result.estimand_ast if isinstance(result.estimand_ast, dict) else {}
    operation = metadata.get("backend_operation")
    y0_signals = (
        result.identification_engine == "y0"
        or metadata.get("backend_id") == "y0"
        or operation in {"identify_outcomes", "identify_target_outcomes"}
        or str(result.algorithm_version).startswith("y0_")
        or ast.get("identification_method") == "y0_oracle"
        or isinstance(metadata.get("operation_scope"), dict)
    )
    if result.status is not TransportabilityStatus.IDENTIFIED:
        return (
            TransportabilityProofReviewGrade.UNKNOWN
            if y0_signals
            else TransportabilityProofReviewGrade.NOT_APPLICABLE
        )
    if y0_signals:
        if _is_scoped_y0_direct_result(result, metadata, ast):
            # The real mathematical operation is scoped, but the source-data
            # predicates remain unresolved, so the result cannot clear review.
            return TransportabilityProofReviewGrade.REVIEW_REQUIRED
        return TransportabilityProofReviewGrade.UNKNOWN

    # The result object has no source-bound native proof basis or verifier
    # receipt. Treating its engine string as a trusted origin would let an
    # external report self-assert its way past the protected pass.
    return TransportabilityProofReviewGrade.UNKNOWN


def _is_scoped_y0_direct_result(
    result: TransportabilityResult,
    metadata: dict[str, Any],
    ast: dict[str, Any],
) -> bool:
    """Check the direct Y0 operation, typed query, graph scope, and gate inputs."""
    query_match = re.fullmatch(r"P\*\(([^|()]+)\|do\(([^()]+)\)\)", result.query)
    if query_match is None:
        return False
    outcome, treatment = (part.strip() for part in query_match.groups())
    operation_scope = metadata.get("operation_scope")
    if not isinstance(operation_scope, dict):
        return False
    gate_predicates = metadata.get("gate_predicates")
    if not isinstance(gate_predicates, dict):
        return False
    graph_digest = operation_scope.get("graph_sha256")
    capability_digest = operation_scope.get("capability_fingerprint")
    if not isinstance(graph_digest, str) or re.fullmatch(r"[0-9a-f]{64}", graph_digest) is None:
        return False
    if (
        not isinstance(capability_digest, str)
        or re.fullmatch(r"[0-9a-f]{64}", capability_digest) is None
    ):
        return False
    if (
        result.status is not TransportabilityStatus.IDENTIFIED
        or result.transport_mode not in {TransportMode.DIRECT, TransportMode.TRANSPORT_FORMULA}
        or result.identification_engine != "y0"
        or metadata.get("backend_id") != "y0"
        or metadata.get("backend_operation") != "identify_outcomes"
        or metadata.get("backend_call_attempted") is not True
        or metadata.get("backend_call_established") is not True
        or metadata.get("backend_result") != "expression_returned"
        or not isinstance(metadata.get("backend_version"), str)
        or not metadata.get("backend_version")
        or not str(result.algorithm_version).startswith("y0_")
        or operation_scope.get("schema_version") != "policyos.transport.operation-scope.v1"
        or operation_scope.get("family") != "direct"
        or operation_scope.get("operation") != "identify_outcomes"
        or operation_scope.get("query") != result.query
        or operation_scope.get("treatment") != treatment
        or operation_scope.get("outcome") != outcome
        or operation_scope.get("capability_family_supported") is not True
        or ast.get("identification_method") != "y0_oracle"
        or ast.get("treatment") != treatment
        or ast.get("outcome") != outcome
        or gate_predicates.get("backend_family_support") != "recomputed"
        or gate_predicates.get("backend_operation_result") != "recomputed"
        or gate_predicates.get("query_input_scope") != "recomputed"
        or gate_predicates.get("source_data_exists") != "not_established"
        or gate_predicates.get("source_data_currentness") != "not_established"
        or gate_predicates.get("source_data_authority") != "not_established"
        or metadata.get("source_data_exists") != "not_established"
        or metadata.get("source_data_currentness") != "not_established"
        or metadata.get("source_data_authority") != "not_established"
    ):
        return False
    graph_gate = gate_predicates.get("graph_input") or gate_predicates.get("graph_admission")
    if graph_gate != "recomputed":
        return False
    expected_trace = f"y0_operation_scope_sha256:{graph_digest}"
    return expected_trace in result.identification_trace


def proof_bundle_from_transportability_result(
    result: TransportabilityResult,
    *,
    existing_bundle: ProofBundle | None = None,
    negative_certificate_summary: str | None = None,
    blocking_type: str | None = None,
) -> ProofBundle:
    """Project one typed transport result into its paired causal proof bundle.

    The mathematical status and available theorem/AST are preserved. An
    independently scoped Y0 result is A2/sound-incomplete and review-required;
    an unverified result remains A1/sound-incomplete with an unknown grade.
    Backend labels alone never establish a protected proof origin.
    """
    grade = transportability_proof_review_grade(result)
    limited_scope = grade in {
        TransportabilityProofReviewGrade.REVIEW_REQUIRED,
        TransportabilityProofReviewGrade.UNKNOWN,
    }
    if existing_bundle is not None and not limited_scope:
        return existing_bundle

    if result.status is TransportabilityStatus.IDENTIFIED:
        proof_status: Literal["identified", "non_identified", "oracle_needed"] = "identified"
    elif negative_certificate_summary is not None:
        proof_status = "non_identified"
    else:
        proof_status = "oracle_needed"

    metadata = dict(result.metadata)
    metadata.update(
        {
            "status": result.status.value,
            "transport_mode": result.transport_mode.value,
            "transport_review_grade": grade.value,
            "proof_scope": (
                "conditional_graph_mathematics"
                if result.status is TransportabilityStatus.IDENTIFIED
                else "not_established"
            ),
            "requires_expert_review": result.requires_expert_review,
            "expert_review_reasons": list(result.expert_review_reasons),
        }
    )
    if result.unsupported_reason:
        metadata["limitation_reason"] = result.unsupported_reason
    if blocking_type:
        metadata["blocking_type"] = blocking_type
    if grade in {
        TransportabilityProofReviewGrade.REVIEW_REQUIRED,
        TransportabilityProofReviewGrade.UNKNOWN,
    }:
        for predicate in ("source_data_exists", "source_data_currentness", "source_data_authority"):
            metadata.setdefault(predicate, "not_established")
    assumptions = list(result.warnings)
    if grade is TransportabilityProofReviewGrade.REVIEW_REQUIRED and not assumptions:
        assumptions.append(
            "Source-data authority is unresolved; this is a mathematical candidate only."
        )
    elif grade is TransportabilityProofReviewGrade.UNKNOWN:
        assumptions.append("Producer scope is unknown; protected authority is not established.")

    scoped_y0_operation = _is_scoped_y0_direct_result(
        result,
        result.metadata if isinstance(result.metadata, dict) else {},
        result.estimand_ast if isinstance(result.estimand_ast, dict) else {},
    )
    if scoped_y0_operation:
        theorem_family = "y0.identify_outcomes"
        implementation_coverage = "y0_direct_id_adapter"
    elif limited_scope:
        # Preserve the conditional mathematical theorem name when present, but
        # do not use it as an authority or producer-verification signal.
        theorem_family = (
            result.algorithm_version
            or (existing_bundle.theorem_family if existing_bundle is not None else "")
            or "transportability_candidate_scope_unknown"
        )
        implementation_coverage = "transportability_producer_unverified"
    else:
        theorem_family = (
            result.identification_engine or result.algorithm_version or "transportability"
        )
        implementation_coverage = "transportability_result_projection"

    proof_bundle = ProofBundle(
        proof_status=proof_status,
        proof_stratum="A2_oracle_backed" if scoped_y0_operation else "A1_extended",
        theorem_family=theorem_family,
        completeness_regime=(
            "sound_incomplete"
            if limited_scope
            or (
                result.status is not TransportabilityStatus.IDENTIFIED
                and negative_certificate_summary is None
            )
            else "complete"
        ),
        implementation_coverage=implementation_coverage,
        query_ref=result.query or None,
        estimand_ast=result.estimand_ast if isinstance(result.estimand_ast, dict) else None,
        negative_certificate_summary=negative_certificate_summary,
        proof_trace=list(result.identification_trace),
        assumptions=assumptions,
        metadata=metadata,
    )
    if existing_bundle is None:
        return proof_bundle

    existing = existing_bundle.model_dump(mode="python")
    projected = proof_bundle.model_dump(mode="python")
    for field in (
        "proof_status",
        "proof_stratum",
        "theorem_family",
        "completeness_regime",
        "implementation_coverage",
        "query_ref",
        "estimand_ast",
        "negative_certificate_summary",
    ):
        if projected.get(field) is not None:
            existing[field] = projected[field]
    existing["proof_trace"] = list(
        dict.fromkeys([*existing.get("proof_trace", []), *projected["proof_trace"]])
    )
    existing["assumptions"] = list(
        dict.fromkeys([*existing.get("assumptions", []), *projected["assumptions"]])
    )
    existing["metadata"] = {**existing.get("metadata", {}), **projected["metadata"]}
    return ProofBundle.model_validate(existing)


_ECONML_HTE_METHODS = frozenset(
    {
        CausalMethod.CAUSAL_FOREST,
        CausalMethod.FOREST_DR,
        CausalMethod.DOUBLE_ML,
        CausalMethod.S_LEARNER,
        CausalMethod.T_LEARNER,
        CausalMethod.X_LEARNER,
    }
)
_ATE_INTERVAL_SOURCES = {
    **dict.fromkeys(_ECONML_HTE_METHODS, "econml"),
    CausalMethod.CAUSAL_BCF: "bcf",
}
_ATE_INTERVAL_EVIDENCE_KEY = "ate_interval_evidence"


class ATEIntervalEvidence(BaseModel):
    """Record backend aggregate inference for a numerical candidate."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)

    schema_version: Literal["1.0"] = "1.0"
    source: Literal["econml", "bcf"]
    status: Literal["native_interval", "interval_unavailable", "point_outside_native_interval"]
    requested_confidence_level: float = Field(gt=0.0, lt=1.0)
    native_route: (
        Literal["conf_int_mean", "conf_int", "posterior_draws", "refit_bootstrap"] | None
    ) = None
    native_interval: tuple[float, float] | None = None

    @model_validator(mode="after")
    def _validate_native_result(self) -> ATEIntervalEvidence:
        if self.status == "interval_unavailable":
            if self.native_route is not None or self.native_interval is not None:
                raise ValueError("unavailable_ate_interval_has_native_evidence")
        elif self.native_route is None or self.native_interval is None:
            raise ValueError("native_ate_interval_evidence_incomplete")
        else:
            admissible = (
                {"conf_int_mean", "conf_int"}
                if self.source == "econml"
                else {"posterior_draws", "refit_bootstrap"}
            )
            if self.native_route not in admissible:
                raise ValueError("ate_interval_route_does_not_match_source")
            ensure_confidence_interval(self.native_interval, label="native_ate_interval")
        return self

    def matches_method(self, method: CausalMethod) -> bool:
        """Check that the inference route belongs to this method family."""
        return _ATE_INTERVAL_SOURCES.get(method) == self.source

    @classmethod
    def from_metadata(cls, metadata: dict[str, Any]) -> ATEIntervalEvidence | None:
        """Validate the versioned observation embedded in a report or HTE result."""
        if _ATE_INTERVAL_EVIDENCE_KEY not in metadata:
            return None
        raw = metadata[_ATE_INTERVAL_EVIDENCE_KEY]
        if not isinstance(raw, dict) or raw.get("schema_version") != "1.0":
            raise ValueError("invalid_ate_interval_evidence")
        values = dict(raw)
        # JSON representations use arrays; do not coerce numeric values or member names.
        if isinstance(values.get("native_interval"), list):
            values["native_interval"] = tuple(values["native_interval"])
        return cls.model_validate(values)

    def validate_projection(
        self, *, point: float, interval: tuple[float, float] | None, level: float | None
    ) -> None:
        """Bind the exposed interval and its level or enforce the point-only branch."""
        if self.status == "native_interval":
            if (interval, level) != (self.native_interval, self.requested_confidence_level):
                raise ValueError("ate_interval_projection_does_not_match_native_evidence")
        elif interval is not None or level is not None:
            raise ValueError("point_only_ate_projection_carries_confidence")
        elif (
            self.native_interval is not None
            and self.native_interval[0] <= point <= self.native_interval[1]
        ):
            raise ValueError("ate_point_inside_rejected_native_interval")


class CausalEffectReport(BaseModel):
    """Canonical causal effect artifact emitted by Foundry methods.

    Combines the estimand, point estimate, uncertainty, diagnostics, placebo
    checks, and transportability context needed by Scientist governance and
    downstream reporting. ``SUCCESS`` describes numerical estimation, not
    independently verified causal identification. Its uncertainty projection
    remains a non-gating candidate until an accepted identification owner can
    verify the current source, graph, estimand, and target binding.
    """

    contract_id: ClassVar[str] = "ir.causal_effect_report.v1"
    output_contract_declaration: ClassVar[OutputContractDeclaration] = (
        value_uncertainty_output_contract(
            contract_id,
            projection_kind=ValueUncertaintyProjectionKind.CAUSAL,
        )
    )
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "if": {
                "required": ["schema_version"],
                "properties": {"schema_version": {"const": "2.0"}},
            },
            "then": {
                "required": ["metadata"],
                "properties": {"metadata": {"required": ["ate_interval_evidence"]}},
            },
        },
    )

    schema_version: Literal["1.0", "1.1", "2.0"] = "1.1"

    method: CausalMethod
    status: EstimationStatus = EstimationStatus.SUCCESS
    status_reason: str | None = None

    estimand: str
    identified_estimand: str | None = None
    estimand_type: str | None = None
    graph_ref: str | None = None
    point_estimate: float | None = None
    standard_error: float | None = Field(default=None, ge=0.0)
    confidence_interval: tuple[float, float] | None = None
    confidence_level: float | None = Field(default=0.95, gt=0.0, lt=1.0)
    p_value: float | None = Field(default=None, ge=0.0, le=1.0)

    inference_method: str
    n_bootstrap_samples: int | None = Field(default=None, ge=1)
    effect_size_cohen_d: float | None = None

    pre_treatment_fit: dict[str, float] = Field(default_factory=dict)
    diagnostics: list[DiagnosticTest] = Field(default_factory=list)
    refutation_results: list[RefutationResult] = Field(default_factory=list)
    placebo_results: list[PlaceboResult] = Field(default_factory=list)
    placebo_p_value: float | None = Field(default=None, ge=0.0, le=1.0)
    time_effects: dict[str, list[float]] = Field(default_factory=dict)

    method_params: dict[str, Any] = Field(default_factory=dict)
    assumptions: dict[str, str] = Field(default_factory=dict)
    sutva_assumed: bool = True
    sutva_violation_risk: Literal["high", "medium", "low"] | None = None
    transport_result: TransportabilityResult | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    sample_size: int = Field(ge=0)
    n_treated: int = Field(ge=0)
    n_control: int = Field(ge=0)
    pre_periods: int = Field(ge=0)
    post_periods: int = Field(ge=0)

    @property
    def required_refutations(self) -> frozenset[RefutationTestType]:
        """Identify the mandatory checks for this estimator."""
        return RefutationTestType.required_for_method(self.method)

    @property
    def refutation_checks(self) -> dict[RefutationTestType, bool | None]:
        """Report measured success, failure or unknown per distinct check."""
        return RefutationResult.assess_checks(
            self.refutation_results,
            method=self.method,
            point=self.point_estimate if self.status is EstimationStatus.SUCCESS else None,
        )

    @property
    def verified_refutations(self) -> frozenset[RefutationTestType]:
        """Credit each check once, refusing ambiguous or stale evidence."""
        return frozenset(
            kind for kind, verdict in self.refutation_checks.items() if verdict is True
        )

    @property
    def refutation_score(self) -> float:
        """Score required coverage, retaining the neutral prior for optional checks."""
        if self.status is not EstimationStatus.SUCCESS:
            return 0.0
        required = self.required_refutations
        if required:
            return len(required & self.verified_refutations) / len(required)
        if not self.refutation_results:
            return 0.5
        return len(self.verified_refutations) / len(self.refutation_results)

    @model_validator(mode="before")
    @classmethod
    def _read_candidate_confidence_level(cls, payload: object) -> object:
        if (
            isinstance(payload, dict)
            and payload.get("schema_version") == "2.0"
            and "confidence_level" not in payload
        ):
            # A missing level in current CAS bytes may represent only absence.
            return {**payload, "confidence_level": None}
        return payload

    @model_validator(mode="after")
    def _validate_numbers(self) -> CausalEffectReport:
        if (
            self.transport_result is not None
            and self.transport_result.schema_version == "2.2"
            and self.schema_version not in {"1.1", "2.0"}
        ):
            raise ValueError("transportability_result_2_2_requires_causal_report_schema_1_1")
        if (
            self.transport_result is not None
            and self.transport_result.candidate_diagnostics is not None
            and self.schema_version not in {"1.1", "2.0"}
        ):
            raise ValueError("candidate_diagnostic_requires_causal_report_schema_1_1")
        evidence = self.ate_interval_evidence
        if (evidence is not None) != (self.schema_version == "2.0"):
            raise ValueError("ate_interval_evidence_requires_causal_report_schema_2_0")
        if evidence is not None:
            if (
                self.status is not EstimationStatus.SUCCESS
                or not evidence.matches_method(self.method)
                or self.estimand != "ATE_from_CATE"
                or self.point_estimate is None
            ):
                raise ValueError("ate_interval_evidence_requires_successful_matching_method_point")
            if evidence.source == "bcf" and evidence.status == "native_interval":
                inference = (
                    "bayesian_posterior"
                    if evidence.native_route == "posterior_draws"
                    else "bootstrap"
                )
                if self.inference_method != inference:
                    raise ValueError("bcf_report_inference_method_does_not_match_draws")
            if evidence.status != "native_interval" and (
                self.p_value is not None or self.standard_error is not None
            ):
                raise ValueError("point_only_ate_projection_carries_inference_statistics")
            evidence.validate_projection(
                point=self.point_estimate,
                interval=self.confidence_interval,
                level=self.confidence_level,
            )
        if self.status is EstimationStatus.SUCCESS:
            if self.point_estimate is None:
                raise ValueError("point_estimate is required for successful estimates")
            if self.confidence_interval is None and evidence is None:
                raise ValueError("confidence_interval is required for successful estimates")

        if self.confidence_interval is not None:
            ensure_confidence_interval(
                self.confidence_interval,
                label="confidence_interval",
                point_estimate=self.point_estimate,
            )

        if self.point_estimate is not None:
            ensure_finite_numeric(self.point_estimate, field_name="point_estimate")
        if self.standard_error is not None:
            ensure_finite_numeric(self.standard_error, field_name="standard_error")
        if self.effect_size_cohen_d is not None:
            ensure_finite_numeric(self.effect_size_cohen_d, field_name="effect_size_cohen_d")
        return self

    @property
    def ate_interval_evidence(self) -> ATEIntervalEvidence | None:
        """Read the producer observation when the report carries one."""
        return ATEIntervalEvidence.from_metadata(self.metadata)

    @property
    def reported_confidence_interval(self) -> tuple[float, float] | None:
        """Read current confidence bounds, omitting unqualified legacy HTE ranges."""
        if (
            self.method in _ATE_INTERVAL_SOURCES
            and self.estimand == "ATE_from_CATE"
            and self.ate_interval_evidence is None
        ):
            return None
        return self.confidence_interval

    @staticmethod
    def is_successful_signed_contrast(*, method: object, estimand: object, status: object) -> bool:
        """Check effect semantics on a report or its persisted interval metadata."""
        return (
            isinstance(status, str)
            and status == EstimationStatus.SUCCESS.value
            and isinstance(method, str)
            and method in _SIGNED_CONTRAST_METHODS
            and isinstance(estimand, str)
            and bool(estimand.strip())
            and estimand.strip().casefold() not in _UNSIGNED_EFFECT_ESTIMANDS
        )

    @property
    def signed_effect_estimate(self) -> float | None:
        """Return a numerical signed outcome contrast when the report supports one.

        This projection leaves causal identification and policy authority to their
        respective evidence gates.
        """
        point = self.point_estimate
        if (
            isinstance(self.status, EstimationStatus)
            and isinstance(self.method, CausalMethod)
            and self.is_successful_signed_contrast(
                method=self.method, estimand=self.estimand, status=self.status
            )
            and isinstance(point, (float, int))
            and not isinstance(point, bool)
            and math.isfinite(point)
        ):
            return float(point)
        return None

    def to_uncertainty_envelope(self) -> UncertaintyEnvelope | None:
        if self.status is not EstimationStatus.SUCCESS:
            sentinel = 1.0e12
            point = 0.0 if self.point_estimate is None else float(self.point_estimate)
            point = max(-sentinel, min(sentinel, point))
            # Failure-mode envelope keeps governance visibility while remaining non-gate-eligible.
            return UncertaintyEnvelope(
                point_estimate=point,
                confidence_interval=(-sentinel, sentinel),
                confidence_level=None,
                distribution_family=DistributionFamily.UNKNOWN,
                source=UncertaintySource.CAUSAL,
                propagation_method=PropagationMethod.NONE,
                interval_semantics=IntervalSemantics.HEURISTIC_RANGE,
                sample_size=self.sample_size if self.sample_size > 0 else None,
                is_heuristic_ci=True,
                gate_eligible=False,
                metadata={
                    "causal_method": self.method.value,
                    "estimand": self.estimand,
                    "inference_method": self.inference_method,
                    "status": self.status.value,
                    "status_reason": self.status_reason,
                    "failure_envelope": True,
                    "assumptions": dict(self.assumptions),
                },
            )
        interval = self.reported_confidence_interval
        if self.point_estimate is None or interval is None:
            return None

        family_map = {
            "placebo_permutation": DistributionFamily.BOOTSTRAP,
            "bootstrap": DistributionFamily.BOOTSTRAP,
            "asymptotic": DistributionFamily.NORMAL,
            "state_space_simulation": DistributionFamily.UNKNOWN,
            "bayesian_posterior": DistributionFamily.BAYESIAN,
        }
        family = family_map.get(self.inference_method, DistributionFamily.UNKNOWN)
        interval_semantics = (
            IntervalSemantics.CREDIBLE_INTERVAL
            if self.inference_method == "bayesian_posterior"
            else IntervalSemantics.CONFIDENCE_INTERVAL
        )

        # A native interval is already a numerical result. The ordinary envelope
        # policy must not turn a valid open confidence level into 0/1, erase a
        # small interval, or move the point away from the report it projects.
        # Reuse the existing exact policy only when ordinary rounding changes
        # an emitted value; persisted envelopes retain their recorded policy.
        numeric_policy = NumericPolicySpec()
        native_values = [self.point_estimate, *interval]
        if self.confidence_level is not None:
            native_values.append(self.confidence_level)
        if any(numeric_policy.canonicalize(value) != value for value in native_values):
            numeric_policy = NumericPolicySpec(
                policy_id="causal_report_binary64_v1",
                mode=NumericToleranceMode.DECIMAL_EXACT,
                absolute_tolerance=0.0,
            )

        return UncertaintyEnvelope(
            numeric_policy=numeric_policy,
            point_estimate=self.point_estimate,
            confidence_interval=interval,
            confidence_level=self.confidence_level,
            distribution_family=family,
            source=UncertaintySource.CAUSAL,
            propagation_method=PropagationMethod.NONE,
            interval_semantics=interval_semantics,
            sample_size=self.sample_size if self.sample_size > 0 else None,
            is_heuristic_ci=False,
            # Estimator success, an interval, and producer-supplied proof labels
            # do not establish causal-identification authority. No accepted
            # identification verifier is bound by this report contract.
            gate_eligible=False,
            metadata={
                "causal_method": self.method.value,
                "estimand": self.estimand,
                "inference_method": self.inference_method,
                "status": self.status.value,
                "status_reason": self.status_reason,
                "gate_eligibility_reason": "causal_identification_admission_not_established",
                "p_value": self.p_value,
                "placebo_p_value": self.placebo_p_value,
                "assumptions": dict(self.assumptions),
            },
        )

    def to_value_uncertainty(
        self,
        *,
        estimand: object,
        projection_binding: NativeValueEstimandBinding,
    ) -> UncertaintyEnvelope | None:
        """Project the report's native statistical interval for one bound estimand.

        A successful numerical report remains non-gating until a separate causal
        identification owner verifies its source, graph, and target bindings.
        """

        if not isinstance(projection_binding, NativeValueEstimandBinding):
            raise TypeError("causal_report_value_projection_binding_untyped")
        estimand_id = str(getattr(estimand, "estimand_id", "") or "")
        estimand_unit = str(getattr(estimand, "unit", "") or "")
        if (
            self.status is not EstimationStatus.SUCCESS
            or self.point_estimate is None
            or self.confidence_interval is None
            or self.confidence_level is None
            or not estimand_id.strip()
            or not estimand_unit.strip()
            or self.estimand != estimand_id
            or projection_binding.native_contract_id != self.contract_id
            or projection_binding.authority_scope != "contract_only_nonproduction"
            or projection_binding.production_value_eligible
            or not projection_binding.matches(estimand)
        ):
            return None
        envelope = self.to_uncertainty_envelope()
        if envelope is None or envelope.is_heuristic_ci:
            return None
        metadata = dict(envelope.metadata)
        metadata.update(
            {
                "value_estimand_binding_content_hash": projection_binding.content_hash,
                "value_estimand_binding_native_contract_id": self.contract_id,
                "value_estimand_binding_producer_method_fqn": (
                    projection_binding.producer_method_fqn
                ),
                "value_estimand_id": estimand_id,
                "value_estimand_unit": estimand_unit,
            }
        )
        return envelope.model_copy(update={"gate_eligible": False, "metadata": metadata})


_CAUSAL_EFFECT_REPORT_OWNER = _declare_model_owner(
    CausalEffectReport,
    contract_id="ir.analytics.causal_effect_report.owner.v1",
    dto_fqn="polisyos.ir.analytics.causal.CausalEffectReport",
    abi_key="ir.analytics.causal_effect_report.owner.v1.dto-abi.v1",
    registry_key="ir.causal_effect_report",
    kind="ir.causal_effect_report",
    media_type="application/json",
    purpose="causal_effect_report",
    policy_revision="ir.analytics.causal_effect_report.owner.v1.admission.v1",
    accepted_wire_policies=(("ir.analytics.causal_effect_report.wire-law", "1"),),
    payload_version_field="schema_version",
    validate_profile=_owner_profile_for_spec(
        CanonSpec(forbid_floats=False),
        profile_ref=None,
    ),
    representations=(
        _OwnedJSONRepresentation(
            schema_name="ir.causal_effect_report",
            schema_version="1.0",
            payload_version="1.0",
            wire_policy_ref="ir.analytics.causal_effect_report.wire-law",
            wire_policy_revision="1",
            profile_ref=None,
            compatibility=_CompatibilityMode.NONE,
            notes=("Source-supported read-only causal-effect report predecessor.",),
            readable=True,
            writable=False,
            current=False,
            default_write=False,
            readable_from=(),
        ),
        _OwnedJSONRepresentation(
            schema_name="ir.causal_effect_report",
            schema_version="1.1",
            payload_version="1.1",
            wire_policy_ref="ir.analytics.causal_effect_report.wire-law",
            wire_policy_revision="1",
            profile_ref=None,
            compatibility=_CompatibilityMode.NONE,
            notes=("Causal-effect report tuple including candidate transport diagnostics.",),
            readable=True,
            writable=True,
            current=False,
            default_write=False,
            readable_from=(),
        ),
        _OwnedJSONRepresentation(
            schema_name="ir.causal_effect_report",
            schema_version="2.0",
            payload_version="2.0",
            wire_policy_ref="ir.analytics.causal_effect_report.wire-law",
            wire_policy_revision="1",
            profile_ref=None,
            compatibility=_CompatibilityMode.NONE,
            notes=("Causal-effect candidate with explicitly observed or absent ATE inference.",),
            readable=True,
            writable=True,
            current=True,
            default_write=True,
            readable_from=(
                _IRRepresentationKey("ir.causal_effect_report", "1.0", "1.0"),
                _IRRepresentationKey("ir.causal_effect_report", "1.1", "1.1"),
            ),
        ),
    ),
)


_PROOF_BUNDLE_OWNER = _declare_model_owner(
    ProofBundle,
    contract_id="ir.analytics.proof_bundle.owner.v1",
    dto_fqn="polisyos.ir.analytics.causal.ProofBundle",
    abi_key="ir.analytics.proof_bundle.owner.v1.dto-abi.v1",
    registry_key="ir.proof_bundle",
    kind="ir.proof_bundle",
    media_type="application/json",
    purpose="causal_proof_bundle",
    policy_revision="ir.analytics.proof_bundle.owner.v1.admission.v1",
    accepted_wire_policies=(("ir.analytics.proof_bundle.wire-law", "1"),),
    payload_version_field="schema_version",
    validate_profile=_owner_profile_for_spec(
        CanonSpec(forbid_floats=False),
        profile_ref=None,
    ),
    representations=(
        _OwnedJSONRepresentation(
            schema_name="ir.proof_bundle",
            schema_version="1.0",
            payload_version="1.1",
            wire_policy_ref="ir.analytics.proof_bundle.wire-law",
            wire_policy_revision="1",
            profile_ref=None,
            compatibility=_CompatibilityMode.NONE,
            notes=(
                (
                    "Current exact split tuple retained by the existing w"
                    "riter: manifest 1.0, payload 1.1."
                ),
            ),
            readable=True,
            writable=True,
            current=True,
            default_write=True,
            readable_from=(),
        ),
    ),
)


def persist_causal_effect_report(
    store: ArtifactStore,
    report: CausalEffectReport,
    *,
    inputs: list[InputRef] | None = None,
    schema_name: str = "ir.causal_effect_report",
    schema_version: str | None = None,
    return_selected_profile: bool = False,
) -> CausalEffectReportRef:
    """Persist a causal report, optionally returning the profile selected by this write.

    Args:
        store: Artifact store used for the CAS write.
        report: Typed causal report to persist.
        inputs: Optional upstream lineage references.
        schema_name: Artifact schema name.
        schema_version: Explicit artifact schema version, or the report's version by default.
        return_selected_profile: Whether to return the profile selected by this exact write.

    Returns:
        A typed report reference preserving historical default-reference behavior.
    """
    return_selected_profile = _validate_return_selected_profile_flag(return_selected_profile)
    ref = _put_owned_json_artifact(
        store,
        report.model_dump(mode="json"),
        owner=_CAUSAL_EFFECT_REPORT_OWNER,
        schema_name=schema_name,
        schema_version=report.schema_version if schema_version is None else schema_version,
        inputs=inputs,
        canon_spec=CanonSpec(forbid_floats=False),
    )
    if not return_selected_profile:
        ref.pop("manifest_profile_sha256", None)
    return CausalEffectReportRef.model_validate(ref)


def load_causal_effect_report(
    store: ArtifactStore,
    ref: CausalEffectReportRef,
) -> CausalEffectReport:
    """Load causal effect report."""
    return _get_owned_json_artifact(store, ref, owner=_CAUSAL_EFFECT_REPORT_OWNER)


def persist_proof_bundle(
    store: ArtifactStore,
    bundle: ProofBundle,
    *,
    inputs: list[InputRef] | None = None,
    schema_name: str = "ir.proof_bundle",
    schema_version: str = "1.0",
) -> ProofBundleRef:
    """Persist a proof bundle and return its typed artifact reference."""
    ref = _put_owned_json_artifact(
        store,
        bundle.model_dump(mode="json"),
        owner=_PROOF_BUNDLE_OWNER,
        schema_name=schema_name,
        schema_version=schema_version,
        inputs=inputs,
        canon_spec=CanonSpec(forbid_floats=False),
    )
    return ProofBundleRef.model_validate(ref)


def load_proof_bundle(
    store: ArtifactStore,
    ref: ProofBundleRef,
) -> ProofBundle:
    """Load proof bundle."""
    return _get_owned_json_artifact(store, ref, owner=_PROOF_BUNDLE_OWNER)


class PositivityDiagnosticReport(BaseModel):
    """Positivity / overlap diagnostic result for causal identification governance.

    Produced by ``causal.diagnostics.positivity_check@1.0.0`` and consumed by
    downstream estimators (AIPW, CrossFitOrchestrator) to gate estimation.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    passes_positivity: bool
    """Whether raw propensities and the observed arm comparisons pass the screen."""

    min_propensity_observed: float = Field(ge=0.0, le=1.0)
    max_propensity_observed: float = Field(ge=0.0, le=1.0)

    effective_sample_size: float = Field(ge=0.0)
    """Kish ESS = (Σw)² / Σw² where w = IPW weights."""

    ess_fraction: float = Field(ge=0.0, le=1.0)
    """ESS / n_obs — fraction of effective sample retained."""

    overlap_score: float = Field(ge=0.0, le=1.0)
    """Aggregate overlap: 1 = perfect, 0 = no common support."""

    n_obs: int = Field(ge=0)
    n_trimmed: int = Field(ge=0, default=0)
    """Number of observations trimmed due to extreme propensity."""

    support_status: (
        Literal[
            "supported", "weak_positive", "estimated_zero", "unknown", "missing_observed_contrast"
        ]
        | None
    ) = None
    support_status_basis: (
        Literal["raw_unclipped_propensity", "not_established", "observed_treatment_counts"] | None
    ) = None
    point_estimate_allowed: bool | None = Field(default=None, strict=True)
    n_estimated_zero_propensities: int | None = Field(default=None, ge=0, strict=True)
    n_weak_positive_propensities: int | None = Field(default=None, ge=0, strict=True)
    n_excluded_treated: int | None = Field(default=None, ge=0, strict=True)
    n_excluded_control: int | None = Field(default=None, ge=0, strict=True)
    raw_propensity_support_status: (
        Literal["supported", "weak_positive", "estimated_zero", "unknown"] | None
    ) = None
    observed_treatment_support: ObservedTreatmentSupport | None = None

    recommendations: list[str] = Field(default_factory=list)
    side_conditions_violated: list[SideConditionKind] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_support_status(self) -> PositivityDiagnosticReport:
        """Keep support classification and point-estimate permission consistent."""
        status_fields = (
            self.support_status,
            self.support_status_basis,
            self.point_estimate_allowed,
        )
        if all(value is None for value in status_fields):
            if any(
                value is not None
                for value in (
                    self.n_estimated_zero_propensities,
                    self.n_weak_positive_propensities,
                    self.n_excluded_treated,
                    self.n_excluded_control,
                    self.raw_propensity_support_status,
                    self.observed_treatment_support,
                )
            ):
                raise ValueError("positivity_support_counts_require_status")
            return self
        if any(value is None for value in status_fields):
            raise ValueError("positivity_support_status_fields_must_be_complete")

        observed = self.observed_treatment_support
        if observed is None:
            if (
                self.support_status == "missing_observed_contrast"
                or self.raw_propensity_support_status is not None
            ):
                raise ValueError("positivity_observed_counts_required")
            raw_status = self.support_status
        else:
            raw_status = self.raw_propensity_support_status
            if raw_status is None or observed.n_treated + observed.n_control != self.n_obs:
                raise ValueError("positivity_observed_counts_mismatch")
            expected_status = (
                "missing_observed_contrast" if observed.missing_contrast else raw_status
            )
            if self.support_status != expected_status or self.passes_positivity != (
                expected_status == "supported"
            ):
                raise ValueError("positivity_observed_contrast_status_mismatch")

        if self.support_status == "missing_observed_contrast":
            expected_basis = "observed_treatment_counts"
        elif self.support_status == "unknown":
            expected_basis = "not_established"
        else:
            expected_basis = "raw_unclipped_propensity"
        if self.support_status_basis != expected_basis:
            raise ValueError("positivity_support_status_basis_mismatch")
        expected_point_estimate = self.support_status in {"supported", "weak_positive"}
        if self.point_estimate_allowed is not expected_point_estimate:
            raise ValueError("positivity_point_estimate_permission_mismatch")

        count_fields = (
            self.n_estimated_zero_propensities,
            self.n_weak_positive_propensities,
            self.n_excluded_treated,
            self.n_excluded_control,
        )
        if any(value is not None for value in count_fields):
            if any(value is None for value in count_fields):
                raise ValueError("positivity_support_counts_must_be_complete")
            zero_count = self.n_estimated_zero_propensities or 0
            weak_count = self.n_weak_positive_propensities or 0
            if zero_count + weak_count > self.n_obs:
                raise ValueError("positivity_support_counts_exceed_sample")
            if (self.n_excluded_treated or 0) + (self.n_excluded_control or 0) != self.n_trimmed:
                raise ValueError("positivity_excluded_group_counts_mismatch")
            if raw_status == "supported" and (zero_count or weak_count):
                raise ValueError("supported_positivity_has_extreme_propensities")
            if raw_status == "weak_positive" and (
                weak_count == 0 or (observed is not None and zero_count)
            ):
                raise ValueError("weak_positive_status_requires_extreme_positive_scores")
            if raw_status == "estimated_zero" and zero_count == 0:
                raise ValueError("estimated_zero_status_requires_exact_extreme_score")
        return self


class DataReadinessReport(BaseModel):
    """Canonical pre-estimation readiness gate for causal execution."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: str = Field("1.0", pattern=r"^\d+\.\d+$")
    decision: Literal["pass", "warn", "block", "unknown"]
    can_compile_estimation: bool
    can_run_estimation: bool
    sample_size: int | None = Field(default=None, ge=0)
    measurement_quality: Literal["known_good", "proxy_only", "unknown"] = "unknown"
    fallback_data_available: bool = False
    positivity: PositivityDiagnosticReport | None = None
    support_mismatch: dict[str, Any] | None = None
    recoverability: dict[str, Any] | None = None
    missingness_assessment: MissingnessAssessmentReport | None = None
    survey_quality_certificate_ref: SurveyQualityCertificateRef | None = None
    survey_quality_overall_pass: bool | None = None
    survey_quality_regime: str | None = None
    phase1_gate_passed: bool | None = None
    phase1_blocking_reasons: list[str] = Field(default_factory=list)
    recoverability_certificate_ref: RecoverabilityCertificateRef | None = None
    joint_decision_ref: JointDecisionCertificateRef | None = None
    dp_distortion: dict[str, Any] | None = None
    blocking_reasons: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    metrics: dict[str, float] = Field(default_factory=dict)


_DATA_READINESS_REPORT_OWNER = _declare_model_owner(
    DataReadinessReport,
    contract_id="ir.analytics.data_readiness_report.owner.v1",
    dto_fqn="polisyos.ir.analytics.causal.DataReadinessReport",
    abi_key="ir.analytics.data_readiness_report.owner.v1.dto-abi.v1",
    registry_key="ir.data_readiness_report",
    kind="ir.data_readiness_report",
    media_type="application/json",
    purpose="causal_data_readiness_report",
    policy_revision="ir.analytics.data_readiness_report.owner.v1.admission.v1",
    accepted_wire_policies=(("ir.analytics.data_readiness_report.wire-law", "1"),),
    payload_version_field="schema_version",
    validate_profile=_owner_profile_for_spec(
        CanonSpec(forbid_floats=False),
        profile_ref=None,
    ),
    representations=(
        _OwnedJSONRepresentation(
            schema_name="ir.data_readiness_report",
            schema_version="1.0",
            payload_version="1.0",
            wire_policy_ref="ir.analytics.data_readiness_report.wire-law",
            wire_policy_revision="1",
            profile_ref=None,
            compatibility=_CompatibilityMode.NONE,
            notes=("Exact owner-bound data-readiness report tuple.",),
            readable=True,
            writable=True,
            current=True,
            default_write=True,
            readable_from=(),
        ),
    ),
)


def persist_data_readiness_report(
    store: ArtifactStore,
    report: DataReadinessReport,
    *,
    inputs: list[InputRef] | None = None,
    schema_name: str = "ir.data_readiness_report",
    schema_version: str = "1.0",
) -> DataReadinessReportRef:
    """Persist a data-readiness report used by pre-estimation governance gates."""
    ref = _put_owned_json_artifact(
        store,
        report.model_dump(mode="json"),
        owner=_DATA_READINESS_REPORT_OWNER,
        schema_name=schema_name,
        schema_version=schema_version,
        inputs=inputs,
        canon_spec=CanonSpec(forbid_floats=False),
    )
    return DataReadinessReportRef.model_validate(ref)


def load_data_readiness_report(
    store: ArtifactStore,
    ref: DataReadinessReportRef,
) -> DataReadinessReport:
    """Load data readiness report."""
    return _get_owned_json_artifact(store, ref, owner=_DATA_READINESS_REPORT_OWNER)


def proof_bundle_from_identification_result(
    result: _IdentificationResultLike,
    *,
    graph_ref: str | None = None,
    selected_graph_ref: CausalGraphModelRef | None = None,
    query_ref: str | None = None,
    negative_certificate_summary: str | None = None,
    proof_trace_ref: EvidenceBundleRef | None = None,
    recoverability_certificate: RecoverabilityInput = None,
    recoverability_certificate_ref: RecoverabilityCertificateRef | None = None,
    joint_decision_ref: JointDecisionCertificateRef | None = None,
    composability_certificate: ComposabilityInput = None,
    composability_certificate_ref: ProofComposabilityCertificateRef | None = None,
    witness_index_ref: ProofWitnessIndexRef | None = None,
) -> ProofBundle:
    """Translate an identification result and retain its selected graph binding.

    ``graph_ref`` is an opaque caller-facing reference, such as a CAS artifact ID. It is
    not compared with ``source_graph_ref``, which is a graph-content fingerprint. An exact
    selected CAS profile is passed separately as ``selected_graph_ref`` and must agree
    with the producer's selection tuple before the producer-bound content fingerprint is
    recorded in the proof.
    """
    source_graph_ref = getattr(result, "source_graph_ref", None)
    raw_graph_selection = getattr(result, "source_graph_selection", None)
    producer_selected_graph_ref: CausalGraphModelRef | None = None
    if raw_graph_selection is not None:
        if (
            not isinstance(raw_graph_selection, tuple)
            or len(raw_graph_selection) != 2
            or any(type(value) is not str or not value for value in raw_graph_selection)
        ):
            raise ValueError("identification_proof_selected_graph_ref_invalid")
        try:
            producer_selected_graph_ref = CausalGraphModelRef(
                artifact_id=raw_graph_selection[0],
                manifest_profile_sha256=raw_graph_selection[1],
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("identification_proof_selected_graph_ref_invalid") from exc
        if not isinstance(source_graph_ref, str) or not source_graph_ref:
            raise ValueError("identification_proof_selected_graph_content_ref_missing")
    if selected_graph_ref is not None:
        if producer_selected_graph_ref is None:
            raise ValueError("identification_proof_selected_graph_binding_unavailable")
        if selected_graph_ref != producer_selected_graph_ref:
            raise ValueError("identification_proof_selected_graph_binding_mismatch")
    if producer_selected_graph_ref is not None:
        if graph_ref is not None:
            raise ValueError("identification_proof_selected_graph_requires_typed_ref")
        graph_ref = source_graph_ref
    status_raw = _status_value(getattr(result, "status", "oracle_needed"))
    algorithm_version = str(getattr(result, "algorithm_version", "") or "")
    theorem_family = algorithm_version or "id_unknown"
    dynamic_semantics = _extract_dynamic_semantics(getattr(result, "metadata", None))
    proof_status: Literal["identified", "non_identified", "oracle_needed"]
    if status_raw == "identified":
        proof_status = "identified"
    elif status_raw in {"hedge_found", "not_recoverable"}:
        proof_status = "non_identified"
    elif status_raw in {"oracle_needed", "pag_ambiguous"}:
        proof_status = "oracle_needed"
    else:
        proof_status = "oracle_needed"
    completeness_regime = _completeness_regime_for_result(
        status_raw=status_raw,
        theorem_family=theorem_family,
        dynamic_semantics=dynamic_semantics,
    )

    proof_stratum = _proof_stratum_for_result(
        status_raw=status_raw,
        theorem_family=theorem_family,
        dynamic_semantics=dynamic_semantics,
    )
    estimand_ast = getattr(result, "estimand_ast", None)
    assumptions = _extract_assumptions_from_estimand(estimand_ast)
    result_metadata = dict(getattr(result, "metadata", {}) or {})
    resolved_proof_trace_ref = _typed_ref_from_payload(
        proof_trace_ref or result_metadata.get("proof_trace_ref"),
        EvidenceBundleRef,
    )
    resolved_recoverability_ref = _typed_ref_from_payload(
        recoverability_certificate_ref or result_metadata.get("recoverability_certificate_ref"),
        RecoverabilityCertificateRef,
    )
    resolved_joint_decision_ref = _typed_ref_from_payload(
        joint_decision_ref or result_metadata.get("joint_decision_ref"),
        JointDecisionCertificateRef,
    )
    resolved_frontier_sketch_ref = _typed_ref_from_payload(
        result_metadata.get("frontier_sketch_ref"),
        FrontierSketchRef,
    )
    resolved_bridge_plausibility_report_ref = _typed_ref_from_payload(
        result_metadata.get("bridge_plausibility_report_ref"),
        BridgePlausibilityReportRef,
    )
    resolved_composability_ref = _typed_ref_from_payload(
        composability_certificate_ref or result_metadata.get("composability_certificate_ref"),
        ProofComposabilityCertificateRef,
    )
    resolved_witness_index_ref = _typed_ref_from_payload(
        witness_index_ref
        or result_metadata.get("witness_index_ref")
        or getattr(composability_certificate, "witness_index_ref", None),
        ProofWitnessIndexRef,
    )
    resolved_composability_status = _normalize_composability_status(
        result_metadata.get("composability_status")
        or getattr(composability_certificate, "status", None)
    )
    if producer_selected_graph_ref is None:
        result_metadata.pop("selected_graph_ref", None)
    else:
        result_metadata["selected_graph_ref"] = producer_selected_graph_ref.model_dump(mode="json")
        result_metadata["structural_basis"] = "conditional_on_selected_graph"
        result_metadata["empirical_graph_validity"] = "not_established"
        result_metadata["policy_authority"] = False
    proof_support_projection_hash = (
        str(
            result_metadata.get("proof_support_projection_hash")
            or getattr(composability_certificate, "proof_support_projection_hash", None)
            or ""
        ).strip()
        or None
    )
    invalidated_by_graph_hashes = _normalize_string_list(
        result_metadata.get("invalidated_by_graph_hashes")
        or getattr(composability_certificate, "invalidated_by_graph_hashes", None)
    )
    operator_lift_contract = _derive_operator_lift_contract(
        estimand_ast=estimand_ast,
        status_raw=status_raw,
        result_metadata=result_metadata,
    )
    uniform_probe_class_ref = operator_lift_contract["uniform_probe_class_ref"]
    operator_lift_allowed = operator_lift_contract["operator_lift_allowed"]
    operator_lift_scope = operator_lift_contract["operator_lift_scope"]
    operator_lift_reason = operator_lift_contract["operator_lift_reason"]
    operator_lift_failure_reason = operator_lift_contract["operator_lift_failure_reason"]
    recoverability_summary = _recoverability_summary(
        recoverability_certificate
        if recoverability_certificate is not None
        else result_metadata.get("recoverability_certificate")
    )
    joint_decision_summary = _joint_decision_summary(result_metadata.get("joint_decision"))
    return ProofBundle(
        proof_status=proof_status,
        proof_stratum=proof_stratum,
        theorem_family=theorem_family,
        completeness_regime=completeness_regime,
        implementation_coverage=_implementation_coverage_for_result(
            status_raw=status_raw,
            theorem_family=theorem_family,
            dynamic_semantics=dynamic_semantics,
        ),
        graph_ref=graph_ref,
        query_ref=query_ref or getattr(result, "query_str", None),
        proof_trace_ref=resolved_proof_trace_ref,
        frontier_sketch_ref=resolved_frontier_sketch_ref,
        bridge_plausibility_report_ref=resolved_bridge_plausibility_report_ref,
        recoverability_certificate_ref=resolved_recoverability_ref,
        joint_decision_ref=resolved_joint_decision_ref,
        composability_certificate_ref=resolved_composability_ref,
        witness_index_ref=resolved_witness_index_ref,
        estimand_ast=(
            estimand_ast.model_dump(mode="json")
            if estimand_ast is not None and hasattr(estimand_ast, "model_dump")
            else estimand_ast
        ),
        dynamic_semantics=dynamic_semantics,
        negative_certificate_summary=negative_certificate_summary,
        proof_trace=list(getattr(result, "trace", []) or []),
        composability_status=resolved_composability_status,
        proof_support_projection_hash=proof_support_projection_hash,
        invalidated_by_graph_hashes=invalidated_by_graph_hashes,
        uniform_probe_class_ref=uniform_probe_class_ref,
        operator_lift_allowed=operator_lift_allowed,
        operator_lift_scope=operator_lift_scope,
        operator_lift_reason=operator_lift_reason,
        operator_lift_failure_reason=operator_lift_failure_reason,
        assumptions=assumptions,
        metadata={
            **result_metadata,
            "status": status_raw,
            "required_distributions_count": len(
                getattr(result, "required_distributions", []) or []
            ),
            **(
                {"proof_trace_ref": resolved_proof_trace_ref.model_dump(mode="json")}
                if resolved_proof_trace_ref is not None
                else {}
            ),
            **(
                {
                    "bridge_plausibility_report_ref": (
                        resolved_bridge_plausibility_report_ref.model_dump(mode="json")
                    )
                }
                if resolved_bridge_plausibility_report_ref is not None
                else {}
            ),
            **(
                {"recoverability": recoverability_summary}
                if recoverability_summary is not None
                else {}
            ),
            **(
                {
                    "recoverability_certificate_ref": resolved_recoverability_ref.model_dump(
                        mode="json"
                    )
                }
                if resolved_recoverability_ref is not None
                else {}
            ),
            **(
                {"joint_decision": joint_decision_summary}
                if joint_decision_summary is not None
                else {}
            ),
            **(
                {"joint_decision_ref": resolved_joint_decision_ref.model_dump(mode="json")}
                if resolved_joint_decision_ref is not None
                else {}
            ),
            **(
                {"frontier_sketch_ref": resolved_frontier_sketch_ref.model_dump(mode="json")}
                if resolved_frontier_sketch_ref is not None
                else {}
            ),
            **(
                {
                    "composability_certificate_ref": resolved_composability_ref.model_dump(
                        mode="json"
                    )
                }
                if resolved_composability_ref is not None
                else {}
            ),
            **(
                {"witness_index_ref": resolved_witness_index_ref.model_dump(mode="json")}
                if resolved_witness_index_ref is not None
                else {}
            ),
            "composability_status": resolved_composability_status,
            "proof_support_projection_hash": proof_support_projection_hash,
            "invalidated_by_graph_hashes": invalidated_by_graph_hashes,
            "uniform_probe_class_ref": uniform_probe_class_ref,
            "operator_lift_allowed": operator_lift_allowed,
            "operator_lift_scope": operator_lift_scope,
            "operator_lift_reason": operator_lift_reason,
            "operator_lift_failure_reason": operator_lift_failure_reason,
            **(
                {
                    "operator_audit_basis_probe_refs": operator_lift_contract[
                        "operator_audit_basis_probe_refs"
                    ]
                }
                if operator_lift_contract["operator_audit_basis_probe_refs"]
                else {}
            ),
        },
    )


def proof_bundle_from_negative_certificate(
    certificate: NegativeCertificateType,
    *,
    graph_ref: str | None = None,
    query_ref: str | None = None,
    theorem_family: str | None = None,
    status_raw: str | None = None,
) -> ProofBundle:
    """Translate a canonical impossibility artifact into the public proof surface."""
    diagnostics = dict(getattr(certificate, "quantitative_diagnostics", {}) or {})
    blocking_type = str(getattr(getattr(certificate, "blocking_type", None), "value", "") or "")
    resolved_status = (
        str(status_raw or diagnostics.get("identification_status") or "").strip().lower()
    )
    if not resolved_status:
        resolved_status = "non_identified"
    resolved_theorem_family = (
        str(theorem_family or diagnostics.get("algorithm_version") or "").strip()
        or f"negative_{blocking_type or 'certificate'}"
    )
    dynamic_semantics = _extract_dynamic_semantics(diagnostics)
    if resolved_status in {"oracle_needed", "pag_ambiguous"}:
        proof_status: Literal["identified", "non_identified", "oracle_needed"] = "oracle_needed"
    else:
        proof_status = "non_identified"
    completeness_regime = _completeness_regime_for_result(
        status_raw=resolved_status,
        theorem_family=resolved_theorem_family,
        dynamic_semantics=dynamic_semantics,
    )

    proof_trace = diagnostics.get("proof_trace")
    if not isinstance(proof_trace, list):
        proof_trace = []
    metadata = {key: value for key, value in diagnostics.items() if key != "proof_trace"}
    recoverability_summary = _recoverability_summary(
        metadata.get("recoverability")
        or metadata.get("recoverability_certificate")
        or metadata.get("joint_decision")
    )
    recoverability_certificate_ref = _typed_ref_from_payload(
        metadata.get("recoverability_certificate_ref"),
        RecoverabilityCertificateRef,
    )
    joint_decision_ref = _typed_ref_from_payload(
        metadata.get("joint_decision_ref"),
        JointDecisionCertificateRef,
    )
    frontier_sketch_ref = _typed_ref_from_payload(
        metadata.get("frontier_sketch_ref"),
        FrontierSketchRef,
    )
    bridge_plausibility_report_ref = _typed_ref_from_payload(
        metadata.get("bridge_plausibility_report_ref"),
        BridgePlausibilityReportRef,
    )
    joint_decision_summary = _joint_decision_summary(metadata.get("joint_decision"))

    return ProofBundle(
        proof_status=proof_status,
        proof_stratum=_proof_stratum_for_result(
            status_raw=resolved_status,
            theorem_family=resolved_theorem_family,
            dynamic_semantics=dynamic_semantics,
        ),
        theorem_family=resolved_theorem_family,
        completeness_regime=completeness_regime,
        implementation_coverage=_implementation_coverage_for_result(
            status_raw=resolved_status,
            theorem_family=resolved_theorem_family,
            dynamic_semantics=dynamic_semantics,
        ),
        graph_ref=graph_ref,
        query_ref=query_ref,
        frontier_sketch_ref=frontier_sketch_ref,
        bridge_plausibility_report_ref=bridge_plausibility_report_ref,
        recoverability_certificate_ref=recoverability_certificate_ref,
        joint_decision_ref=joint_decision_ref,
        estimand_ast=None,
        dynamic_semantics=dynamic_semantics,
        negative_certificate_summary=(
            certificate.to_summary() if hasattr(certificate, "to_summary") else None
        ),
        proof_trace=[str(item) for item in proof_trace],
        assumptions=[],
        metadata={
            **metadata,
            "status": resolved_status,
            "blocking_type": blocking_type,
            "constructive_message": str(getattr(certificate, "constructive_message", "") or ""),
            **(
                {
                    "bridge_plausibility_report_ref": bridge_plausibility_report_ref.model_dump(
                        mode="json"
                    )
                }
                if bridge_plausibility_report_ref is not None
                else {}
            ),
            **(
                {"recoverability": recoverability_summary}
                if recoverability_summary is not None
                else {}
            ),
            **(
                {
                    "recoverability_certificate_ref": recoverability_certificate_ref.model_dump(
                        mode="json"
                    )
                }
                if recoverability_certificate_ref is not None
                else {}
            ),
            **(
                {"joint_decision": joint_decision_summary}
                if joint_decision_summary is not None
                else {}
            ),
            **(
                {"joint_decision_ref": joint_decision_ref.model_dump(mode="json")}
                if joint_decision_ref is not None
                else {}
            ),
            **(
                {"frontier_sketch_ref": frontier_sketch_ref.model_dump(mode="json")}
                if frontier_sketch_ref is not None
                else {}
            ),
        },
    )


def proof_bundle_from_proximal_certificate(
    certificate: ProximalIdentificationCertificate,
    *,
    graph_ref: str | None = None,
    query_ref: str | None = None,
    certificate_ref: ProximalIdentificationCertificateRef | None = None,
    frontier_sketch_ref: FrontierSketchRef | None = None,
) -> ProofBundle:
    """Translate a proximal bridge certificate into the public proof surface."""
    cert_payload = certificate.model_dump(mode="json")
    theorem_family = str(certificate.metadata.get("theorem_family", "proximal_id_pci_core"))
    completeness_regime = str(certificate.metadata.get("completeness_regime", "sound_incomplete"))
    implementation_coverage = str(
        certificate.metadata.get("implementation_coverage", "proximal_bridge_v1_pci_core")
    )
    method_name = str(certificate.metadata.get("method", CausalMethod.PROXIMAL_BRIDGE.value))
    proof_stratum = str(certificate.metadata.get("proof_stratum", "A1_extended"))
    spatial_proxy_specs = [
        spec.model_dump(mode="json")
        for spec in getattr(certificate.proxies, "spatial_proxy_specs", ())
    ]
    spatial_graph_checks = [
        check.model_dump(mode="json")
        for check in certificate.graph_checks
        if check.check in {"ring_specific_rank_support", "buffered_spatial_proxy_exclusion"}
    ]
    spillover_claims = sorted(
        {
            int(spec["spillover_radius_claim"])
            for spec in spatial_proxy_specs
            if spec.get("spillover_radius_claim") is not None
        }
    )
    metadata = {
        "status": "identified",
        "method": method_name,
        "proximal_certificate": cert_payload,
        **(
            {"proximal_certificate_ref": certificate_ref.model_dump(mode="json")}
            if certificate_ref is not None
            else {}
        ),
        **(
            {"frontier_sketch_ref": frontier_sketch_ref.model_dump(mode="json")}
            if frontier_sketch_ref is not None
            else {}
        ),
        "bridge_functions_count": len(certificate.bridge_functions),
        "graph_checks_count": len(certificate.graph_checks),
    }
    if spatial_proxy_specs:
        metadata.update(
            {
                "spatial_proxy_spec": spatial_proxy_specs,
                "proxy_ring_diagnostics": spatial_graph_checks,
                "spillover_radius_claim": (
                    spillover_claims[0] if len(spillover_claims) == 1 else spillover_claims
                ),
                "impact_functionals_declared": list(
                    certificate.metadata.get(
                        "impact_functionals_declared",
                        ["tau", "ADE", "AIE", "ATE_total"],
                    )
                ),
            }
        )
        if certificate.metadata.get("weight_matrix_hash") is not None:
            metadata["weight_matrix_hash"] = certificate.metadata["weight_matrix_hash"]
        if certificate.metadata.get("spatial_model_family") is not None:
            metadata["spatial_model_family"] = certificate.metadata["spatial_model_family"]
    return ProofBundle(
        proof_status="identified",
        proof_stratum=proof_stratum,
        theorem_family=theorem_family,
        completeness_regime=completeness_regime,
        implementation_coverage=implementation_coverage,
        graph_ref=graph_ref,
        query_ref=query_ref,
        frontier_sketch_ref=frontier_sketch_ref,
        proximal_certificate_ref=certificate_ref,
        estimand_ast=None,
        negative_certificate_summary=None,
        proof_trace=list(certificate.proof_trace),
        assumptions=list(certificate.assumptions),
        metadata=metadata,
    )


def proof_bundle_from_proximal_mediation_certificate(
    certificate: ProximalMediationCertificate,
    *,
    graph_ref: str | None = None,
    query_ref: str | None = None,
    oracle_assumptions_accepted: bool = False,
    frontier_sketch_ref: FrontierSketchRef | None = None,
) -> ProofBundle:
    """Translate a proximal mediation certificate into the public proof surface."""

    cert_payload = certificate.model_dump(mode="json")
    proof_status: Literal["identified", "oracle_needed"] = (
        "identified" if oracle_assumptions_accepted else "oracle_needed"
    )
    return ProofBundle(
        proof_status=proof_status,
        proof_stratum="A1_extended" if oracle_assumptions_accepted else "A2_oracle_backed",
        theorem_family="proximal_mediation_thm1_dukes_2023",
        completeness_regime=(
            "sound_incomplete" if oracle_assumptions_accepted else "heuristic_backed"
        ),
        implementation_coverage="proximal_mediation_v1_single_mediator",
        graph_ref=graph_ref,
        query_ref=query_ref,
        frontier_sketch_ref=frontier_sketch_ref,
        estimand_ast=None,
        negative_certificate_summary=None,
        proof_trace=list(certificate.proof_trace),
        assumptions=[
            "consistency",
            "positivity",
            "latent_exchangeability_given_U_X",
            "latent_cross_world_given_U_X",
            "proximal_mediation_bridge_existence",
            *[item.name for item in certificate.completeness_conditions],
        ],
        metadata={
            "status": proof_status,
            "method": "proximal_mediation",
            "proximal_mediation_certificate": cert_payload,
            "oracle_assumptions_accepted": oracle_assumptions_accepted,
            "bridge_equations_count": len(certificate.bridge_equations),
            "graph_checks_count": len(certificate.graph_checks),
            **(
                {"frontier_sketch_ref": frontier_sketch_ref.model_dump(mode="json")}
                if frontier_sketch_ref is not None
                else {}
            ),
        },
    )


def build_dynamic_proof_bundle(
    *,
    dynamic_semantics: DynamicSemanticsAttachment,
    theorem_family: str,
    proof_status: Literal["identified", "non_identified", "oracle_needed"],
    graph_ref: str | None = None,
    query_ref: str | None = None,
    estimand_ast: EstimandInput = None,
    negative_certificate_summary: str | None = None,
    proof_trace: list[str] | None = None,
    assumptions: list[str] | None = None,
    metadata: dict[str, Any] | None = None,
    frontier_sketch_ref: FrontierSketchRef | None = None,
) -> ProofBundle:
    """Construct a proof bundle directly from a dynamic-semantics attachment."""
    payload_metadata = dict(metadata or {})
    payload_metadata.setdefault("status", proof_status)
    if frontier_sketch_ref is not None:
        payload_metadata.setdefault(
            "frontier_sketch_ref",
            frontier_sketch_ref.model_dump(mode="json"),
        )
    return ProofBundle(
        proof_status=proof_status,
        proof_stratum=_proof_stratum_for_result(
            status_raw=proof_status,
            theorem_family=theorem_family,
            dynamic_semantics=dynamic_semantics,
        ),
        theorem_family=theorem_family,
        completeness_regime=_completeness_regime_for_result(
            status_raw=proof_status,
            theorem_family=theorem_family,
            dynamic_semantics=dynamic_semantics,
        ),
        implementation_coverage=_implementation_coverage_for_result(
            status_raw=proof_status,
            theorem_family=theorem_family,
            dynamic_semantics=dynamic_semantics,
        ),
        graph_ref=graph_ref,
        query_ref=query_ref,
        frontier_sketch_ref=frontier_sketch_ref,
        estimand_ast=(
            estimand_ast.model_dump(mode="json")
            if hasattr(estimand_ast, "model_dump")
            else estimand_ast
        ),
        dynamic_semantics=dynamic_semantics,
        negative_certificate_summary=negative_certificate_summary,
        proof_trace=list(proof_trace or []),
        assumptions=list(assumptions or []),
        metadata=payload_metadata,
    )


def build_forecast_intervention_proof_bundle(
    *,
    forecast_intervention: ForecastInterventionAttachment,
    dynamic_semantics: DynamicSemanticsAttachment | None = None,
    theorem_family: str = "forecast_local_independence_v1",
    graph_ref: str | None = None,
    query_ref: str | None = None,
    estimand_ast: EstimandInput = None,
    proof_trace: list[str] | None = None,
    assumptions: list[str] | None = None,
    metadata: dict[str, Any] | None = None,
    frontier_sketch_ref: FrontierSketchRef | None = None,
) -> ProofBundle:
    """Construct a ProofBundle for the forecast-as-treatment dynamic surface."""

    proof_status = forecast_intervention.proof_status
    resolved_dynamic_semantics = dynamic_semantics
    if resolved_dynamic_semantics is None:
        if proof_status == "identified":
            reduction_status = DynamicReductionStatus.VALIDATED_REDUCTION
        elif proof_status == "non_identified":
            reduction_status = DynamicReductionStatus.BLOCKED
        else:
            reduction_status = DynamicReductionStatus.HEURISTIC_ONLY
        resolved_dynamic_semantics = DynamicSemanticsAttachment(
            semantics_family=DynamicSemanticsFamily.LOCAL_INDEPENDENCE_GRAPH,
            reduction_status=reduction_status,
            intervention_scope=InterventionScope(
                kind=InterventionKind.FORECAST_PUBLICATION,
                targets=(forecast_intervention.announcement_node,),
                admissible=forecast_intervention.admissible_intervention,
                admissibility_theorem="forecast_publication_expectation_update_v1",
            ),
            continuous_time_attachment=LocalIndependenceAttachment(
                graphical_oracle=forecast_intervention.graphical_oracle,
                causal_validity_rule=forecast_intervention.causal_validity_rule,
                process_family="event_process",
                policy_semantics="forecast_publication",
                identification_method=forecast_intervention.identification_method.value,
                independent_censoring_checked=(
                    forecast_intervention.censoring_checks.independent_censoring_checked
                ),
                positivity_assumed=forecast_intervention.support_checks.positivity_passed,
            ),
            forecast_intervention=forecast_intervention,
        )
    payload_metadata = {
        "query_kind": "forecast_intervention",
        "forecast_intervention_certificate": forecast_intervention.model_dump(mode="json"),
        "forecast_intervention_status": proof_status,
        "forecast_replay_composability_status": (forecast_intervention.replay_composability_status),
        "forecast_missing_replay_fingerprints": list(
            forecast_intervention.missing_replay_fingerprints
        ),
        **dict(metadata or {}),
    }
    resolved_assumptions = list(assumptions or [])
    resolved_assumptions.extend(
        [
            "forecast_publication_intervenes_on_information_law",
            "post_announcement_belief_update_operator",
            "local_independence_causal_validity",
            "announcement_window_exogeneity",
            "forecast_contrast_positivity",
        ]
    )
    return build_dynamic_proof_bundle(
        dynamic_semantics=resolved_dynamic_semantics,
        theorem_family=theorem_family,
        proof_status=proof_status,
        graph_ref=graph_ref,
        query_ref=query_ref or forecast_intervention.query_ref,
        estimand_ast=estimand_ast,
        negative_certificate_summary=(
            "; ".join(forecast_intervention.blocking_reasons)
            if forecast_intervention.blocking_reasons
            else None
        ),
        proof_trace=proof_trace
        or [
            "forecast_publication_semantics",
            "expectation_update_channel",
            "continuous_time_local_independence",
        ],
        assumptions=sorted(set(resolved_assumptions)),
        metadata=payload_metadata,
        frontier_sketch_ref=frontier_sketch_ref,
    )


_BLOCKING_POSITIVITY_STATUS_REASONS = {
    "estimated_zero": "estimated_zero_propensity_support",
    "unknown": "raw_propensity_support_not_established",
    "missing_observed_contrast": "missing_observed_treatment_contrast",
}


def build_data_readiness_report(
    *,
    positivity: PositivityDiagnosticReport | dict[str, Any] | None = None,
    support_mismatch: dict[str, Any] | None = None,
    recoverability_certificate: RecoverabilityInput = None,
    missingness_assessment: MissingnessAssessmentReport | dict[str, Any] | None = None,
    survey_quality_certificate: SurveyQualityCertificate | dict[str, Any] | None = None,
    survey_quality_certificate_ref: SurveyQualityCertificateRef | dict[str, Any] | None = None,
    recoverability_certificate_ref: RecoverabilityCertificateRef | dict[str, Any] | None = None,
    joint_decision: JointDecisionInput = None,
    joint_decision_ref: JointDecisionCertificateRef | dict[str, Any] | None = None,
    phase1_gate_summary: Phase1GateSummaryType | dict[str, Any] | None = None,
    sample_size: int | None = None,
    measurement_quality: Literal["known_good", "proxy_only", "unknown"] = "unknown",
    fallback_data_available: bool = False,
    extra_metrics: dict[str, float] | None = None,
) -> DataReadinessReport:
    """Aggregate existing causal diagnostics into a canonical readiness gate."""
    positivity_report, positivity_warning = _normalize_positivity(positivity)
    missingness_report, missingness_warning = _normalize_missingness_assessment(
        missingness_assessment
    )
    survey_quality_report = _normalize_survey_quality_certificate(survey_quality_certificate)
    metrics = dict(extra_metrics or {})
    blocking_reasons: list[str] = []
    warnings: list[str] = []
    if positivity_warning is not None:
        warnings.append(positivity_warning)
    if missingness_warning is not None:
        warnings.append(missingness_warning)

    if positivity_report is not None:
        metrics.setdefault("ess_fraction", positivity_report.ess_fraction)
        metrics.setdefault("overlap_score", positivity_report.overlap_score)
        metrics.setdefault(
            "effective_sample_size",
            float(positivity_report.effective_sample_size),
        )
        support_reason = _BLOCKING_POSITIVITY_STATUS_REASONS.get(
            positivity_report.support_status or ""
        )
        if support_reason is not None:
            blocking_reasons.append("positivity_failed")
            blocking_reasons.append(support_reason)
        elif positivity_report.support_status == "weak_positive":
            warnings.append("weak_positive_overlap")
            if not positivity_report.passes_positivity:
                warnings.append("positivity_threshold_exclusion")
        elif not positivity_report.passes_positivity:
            blocking_reasons.append("positivity_failed")
        if positivity_report.ess_fraction < 0.30:
            blocking_reasons.append("low_ess_fraction")
        elif positivity_report.ess_fraction < 0.50:
            warnings.append("ess_fraction_warn")
        if positivity_report.overlap_score < 0.50:
            blocking_reasons.append("low_overlap_score")
        elif positivity_report.overlap_score < 0.70:
            warnings.append("overlap_score_warn")
    elif isinstance(positivity, dict):
        # Explicit negative support claims remain blocking if another field fails parsing.
        support_status = positivity.get("support_status")
        support_reason = (
            _BLOCKING_POSITIVITY_STATUS_REASONS.get(support_status)
            if isinstance(support_status, str)
            else None
        )
        has_observed_fields = any(
            positivity.get(key) is not None
            for key in ("observed_treatment_support", "raw_propensity_support_status")
        )
        if positivity.get("passes_positivity") is False or support_reason or has_observed_fields:
            blocking_reasons.append("positivity_failed")
            if support_reason:
                blocking_reasons.append(support_reason)
            if has_observed_fields:
                blocking_reasons.append("positivity_observed_counts_invalid")

    if support_mismatch is not None:
        passes_support = bool(support_mismatch.get("passes_support_check", True))
        support_score = support_mismatch.get("support_mismatch_score")
        if support_score is not None:
            try:
                metrics.setdefault("support_mismatch_score", float(support_score))
            except (TypeError, ValueError):
                warnings.append("support_mismatch_score_invalid")
                logger.warning(
                    "Data readiness report received non-numeric support_mismatch_score=%r",
                    support_score,
                )
        if not passes_support:
            blocking_reasons.append("support_mismatch_failed")

    recoverability_summary = _recoverability_summary(recoverability_certificate)
    if recoverability_summary is None:
        recoverability_summary = _recoverability_summary(joint_decision)
    resolved_recoverability_ref = _typed_ref_from_payload(
        recoverability_certificate_ref,
        RecoverabilityCertificateRef,
    )
    resolved_survey_quality_ref = _typed_ref_from_payload(
        survey_quality_certificate_ref,
        SurveyQualityCertificateRef,
    )
    resolved_joint_decision_ref = _typed_ref_from_payload(
        joint_decision_ref,
        JointDecisionCertificateRef,
    )
    if recoverability_summary is not None:
        status = str(recoverability_summary.get("status", "") or "")
        blocking_count = recoverability_summary.get("blocking_r_nodes_count")
        repair_count = recoverability_summary.get("minimal_repair_set_count")
        try:
            metrics.setdefault(
                "recoverability_blocking_r_nodes_count",
                float(blocking_count or 0.0),
            )
        except (TypeError, ValueError):
            warnings.append("recoverability_blocking_count_invalid")
        try:
            metrics.setdefault("recoverability_repair_set_count", float(repair_count or 0.0))
        except (TypeError, ValueError):
            warnings.append("recoverability_repair_count_invalid")
        if status == "not_recoverable":
            blocking_reasons.append("not_recoverable_missingness")
        elif status == "recoverable_under_assumptions":
            warnings.append("assumption_dependent_missingness_recovery")

    if missingness_report is not None:
        metrics.setdefault(
            "missingness_scenario_confidence", missingness_report.scenario_confidence
        )
        metrics.setdefault(
            "missingness_covariates_present_count",
            float(len(missingness_report.administrative_covariates_present)),
        )
        metrics.setdefault(
            "missingness_covariates_missing_count",
            float(len(missingness_report.administrative_covariates_missing)),
        )
        if missingness_report.testability_audit is not None:
            metrics.setdefault(
                "missingness_implications_tested",
                float(missingness_report.testability_audit.implications_tested),
            )
            metrics.setdefault(
                "missingness_implications_failed",
                float(len(missingness_report.testability_audit.implications_failed)),
            )
            if not missingness_report.testability_audit.overall_valid:
                warnings.append("missingness_implications_failed")
        metrics.setdefault(
            "missingness_estimands_at_risk_count",
            float(len(missingness_report.estimands_at_risk)),
        )
        metrics.setdefault(
            "missingness_identification_assumption_count",
            float(len(missingness_report.identification_assumptions)),
        )
        metrics.setdefault(
            "missingness_testable_implications_declared_count",
            float(len(missingness_report.testable_implications_declared)),
        )
        metrics.setdefault(
            "missingness_evidence_count",
            float(len(missingness_report.evidence)),
        )
        metrics.setdefault(
            "missingness_recommended_method_count",
            float(len(missingness_report.recommended_method_stack)),
        )
        metrics.setdefault(
            "missingness_sensitivity_plan_count",
            float(len(missingness_report.sensitivity_plan)),
        )
        metrics.setdefault(
            "missingness_target_population_restricted",
            1.0 if missingness_report.target_population_after_restriction else 0.0,
        )
        non_identifiable_estimands = sum(
            1 for item in missingness_report.estimands_at_risk if item.identifiable is False
        )
        partially_identified_estimands = sum(
            1 for item in missingness_report.estimands_at_risk if item.identifiable is None
        )
        high_risk_estimands = sum(
            1 for item in missingness_report.estimands_at_risk if item.risk_level == "high"
        )
        metrics.setdefault(
            "missingness_estimands_not_identifiable_count",
            float(non_identifiable_estimands),
        )
        metrics.setdefault(
            "missingness_estimands_partially_identified_count",
            float(partially_identified_estimands),
        )
        metrics.setdefault(
            "missingness_estimands_high_risk_count",
            float(high_risk_estimands),
        )
        methods_require_bounds = any(
            any(
                token in method
                for token in ("bound", "sensitivity", "restricted", "partial_identification")
            )
            for method in missingness_report.recommended_method_stack
        )
        metrics.setdefault(
            "missingness_bounds_or_sensitivity_required",
            1.0 if methods_require_bounds else 0.0,
        )
        if non_identifiable_estimands > 0:
            warnings.append("missingness_estimands_not_point_identified")
        elif partially_identified_estimands > 0:
            warnings.append("missingness_estimands_partially_identified")
        if methods_require_bounds:
            warnings.append("missingness_bounds_or_sensitivity_required")
        if missingness_report.target_population_after_restriction:
            warnings.append("missingness_target_population_restricted")
            if (
                missingness_report.scenario_class
                is AdministrativeMissingnessClass.RETENTION_EXPIRED
            ):
                warnings.append("retention_window_estimand_only")
            elif (
                missingness_report.scenario_class
                is AdministrativeMissingnessClass.LEGAL_RESTRICTION_OR_REDACTION
            ):
                warnings.append("access_restricted_estimand_only")
            elif (
                missingness_report.scenario_class is AdministrativeMissingnessClass.LINKAGE_FAILURE
            ):
                warnings.append("linked_population_estimand_only")
        if missingness_report.status is MissingnessAssessmentStatus.NOT_RECOVERABLE:
            blocking_reasons.append("missingness_not_recoverable")
            if non_identifiable_estimands > 0:
                blocking_reasons.append("missingness_estimands_not_identifiable")
        elif missingness_report.status is MissingnessAssessmentStatus.UNKNOWN:
            warnings.append("missingness_model_underspecified")
        elif missingness_report.status is MissingnessAssessmentStatus.PARTIALLY_RECOVERABLE:
            warnings.append("missingness_partially_recoverable")

    if survey_quality_report is not None:
        metrics.setdefault(
            "survey_quality_overall_pass",
            1.0 if survey_quality_report.overall_pass else 0.0,
        )
        if survey_quality_report.overlap_score is not None:
            metrics.setdefault("survey_overlap_score", float(survey_quality_report.overlap_score))
        if survey_quality_report.effective_sample_size is not None:
            metrics.setdefault(
                "survey_effective_sample_size",
                float(survey_quality_report.effective_sample_size),
            )
        regime_value = survey_quality_report.regime_validated.value
        if not survey_quality_report.overall_pass:
            blocking_reasons.append("survey_quality_failed")
        elif regime_value == "both_valid":
            pass
        elif regime_value in {
            "design_valid_only",
            "imputation_valid_only",
            "mnar_shadow_identified",
        }:
            warnings.append(f"survey_quality_{regime_value}")
        else:
            blocking_reasons.append("survey_quality_invalid_regime")

    phase1_passed = None
    phase1_blocking_reasons: list[str] = []
    if phase1_gate_summary is not None:
        summary_payload = (
            phase1_gate_summary.model_dump(mode="python")
            if hasattr(phase1_gate_summary, "model_dump")
            else dict(phase1_gate_summary)
        )
        phase1_passed = bool(summary_payload.get("overall_passed", False))
        phase1_blocking_reasons = _normalize_string_list(
            summary_payload.get("blocking_reasons", ())
        )
        if not phase1_passed:
            blocking_reasons.extend(phase1_blocking_reasons)

    if sample_size is not None:
        metrics.setdefault("sample_size", float(sample_size))
        if sample_size < 50:
            warnings.append("small_sample_size")

    if measurement_quality == "unknown":
        warnings.append("measurement_quality_unknown")
    elif measurement_quality == "proxy_only":
        warnings.append("proxy_measurement_only")

    if not fallback_data_available:
        warnings.append("fallback_arrays_unavailable")

    if (
        positivity_report is None
        and positivity is None
        and support_mismatch is None
        and recoverability_summary is None
        and missingness_report is None
        and sample_size is None
    ):
        decision: Literal["pass", "warn", "block", "unknown"] = "unknown"
    elif blocking_reasons:
        decision = "block"
    elif warnings:
        decision = "warn"
    else:
        decision = "pass"

    can_run_estimation = decision in {"pass", "warn"}
    return DataReadinessReport(
        decision=decision,
        can_compile_estimation=can_run_estimation,
        can_run_estimation=can_run_estimation,
        sample_size=sample_size,
        measurement_quality=measurement_quality,
        fallback_data_available=fallback_data_available,
        positivity=positivity_report,
        support_mismatch=dict(support_mismatch) if support_mismatch is not None else None,
        recoverability=recoverability_summary,
        missingness_assessment=missingness_report,
        survey_quality_certificate_ref=resolved_survey_quality_ref,
        survey_quality_overall_pass=(
            None if survey_quality_report is None else bool(survey_quality_report.overall_pass)
        ),
        survey_quality_regime=(
            None if survey_quality_report is None else survey_quality_report.regime_validated.value
        ),
        phase1_gate_passed=phase1_passed,
        phase1_blocking_reasons=phase1_blocking_reasons,
        recoverability_certificate_ref=resolved_recoverability_ref,
        joint_decision_ref=resolved_joint_decision_ref,
        blocking_reasons=_normalize_string_list(blocking_reasons),
        warnings=_normalize_string_list(warnings),
        metrics=metrics,
    )


_POSITIVITY_PRODUCER_EXTRA_FIELDS = frozenset({"propensity_percentiles", "n_treated", "n_control"})
_POSITIVITY_PERCENTILE_KEYS = ("p5", "p25", "p50", "p75", "p95")


def _validate_positivity_percentiles(
    percentiles: object,
    report: PositivityDiagnosticReport,
) -> None:
    """Validate the producer-only percentile summary without widening the IR DTO."""
    if not isinstance(percentiles, dict) or set(percentiles) != set(_POSITIVITY_PERCENTILE_KEYS):
        raise ValueError("positivity percentile summary has an invalid field set")

    values: list[float] = []
    for key in _POSITIVITY_PERCENTILE_KEYS:
        raw_value = percentiles[key]
        if isinstance(raw_value, bool) or not isinstance(raw_value, int | float):
            raise ValueError("positivity percentile values must be finite numbers")
        try:
            value = float(raw_value)
        except (OverflowError, TypeError, ValueError) as exc:
            raise ValueError("positivity percentile values must be finite numbers") from exc
        if not math.isfinite(value) or not 0.0 <= value <= 1.0:
            raise ValueError("positivity percentile values must be finite and within [0, 1]")
        values.append(value)

    if any(left > right for left, right in pairwise(values)):
        raise ValueError("positivity percentiles must be monotonically non-decreasing")
    if values[0] < report.min_propensity_observed or values[-1] > report.max_propensity_observed:
        raise ValueError("positivity percentiles fall outside observed propensity bounds")


def _normalize_positivity(
    positivity: PositivityDiagnosticReport | dict[str, Any] | None,
) -> tuple[PositivityDiagnosticReport | None, str | None]:
    if positivity is None:
        return None, None
    if isinstance(positivity, PositivityDiagnosticReport):
        return positivity, None
    try:
        producer_percentiles: object = None
        has_producer_extras = False
        payload = positivity
        if isinstance(positivity, dict):
            payload = dict(positivity)
            extra_fields = set(payload) - set(PositivityDiagnosticReport.model_fields)
            if extra_fields:
                if extra_fields != _POSITIVITY_PRODUCER_EXTRA_FIELDS:
                    raise ValueError("positivity payload has unknown or incomplete producer fields")
                has_producer_extras = True
                producer_percentiles = payload.pop("propensity_percentiles")
                n_treated = payload.pop("n_treated")
                n_control = payload.pop("n_control")
                n_obs = payload.get("n_obs")
                if any(
                    type(value) is not int or value < 0 for value in (n_obs, n_treated, n_control)
                ):
                    raise ValueError("positivity treatment counts must be non-negative integers")
                if n_treated + n_control != n_obs:
                    raise ValueError("positivity treatment counts must sum to n_obs")

        report = PositivityDiagnosticReport.model_validate(payload)
        if has_producer_extras:
            _validate_positivity_percentiles(producer_percentiles, report)
            observed = report.observed_treatment_support
            if observed is not None and (n_treated, n_control) != (
                observed.n_treated,
                observed.n_control,
            ):
                raise ValueError(
                    "positivity producer counts do not match observed treatment support"
                )
        return report, None
    except (TypeError, ValueError) as exc:
        logger.warning("Failed to parse positivity payload for readiness report: %s", exc)
        return None, "positivity_parse_failed"


def _recoverability_summary(payload: object) -> dict[str, Any] | None:
    if payload is None:
        return None
    if hasattr(payload, "to_summary_dict"):
        candidate: object = payload.to_summary_dict()
    elif hasattr(payload, "model_dump"):
        candidate = payload.model_dump(mode="json")
    elif isinstance(payload, dict):
        candidate = dict(payload)
    else:
        return None
    if not _is_string_keyed_dict(candidate):
        return None
    if "recoverability" in candidate and isinstance(candidate["recoverability"], dict):
        nested = candidate["recoverability"]
        if not _is_string_keyed_dict(nested):
            return None
        candidate = dict(nested)
    return candidate


def _normalize_missingness_assessment(
    missingness_assessment: MissingnessAssessmentReport | dict[str, Any] | None,
) -> tuple[MissingnessAssessmentReport | None, str | None]:
    if missingness_assessment is None:
        return None, None
    if isinstance(missingness_assessment, MissingnessAssessmentReport):
        return missingness_assessment, None
    try:
        return MissingnessAssessmentReport.model_validate(missingness_assessment), None
    except (TypeError, ValueError) as exc:
        logger.warning("Failed to parse missingness assessment for readiness report: %s", exc)
        return None, "missingness_assessment_parse_failed"


def _normalize_survey_quality_certificate(
    payload: SurveyQualityCertificate | dict[str, Any] | None,
) -> SurveyQualityCertificate | None:
    if payload is None:
        return None
    if isinstance(payload, SurveyQualityCertificate):
        return payload
    return SurveyQualityCertificate.model_validate(payload)


def _joint_decision_summary(payload: object) -> dict[str, Any] | None:
    if payload is None:
        return None
    if hasattr(payload, "to_summary_dict"):
        candidate: object = payload.to_summary_dict()
    elif hasattr(payload, "model_dump"):
        candidate = payload.model_dump(mode="json")
    elif isinstance(payload, dict):
        candidate = dict(payload)
    else:
        return None
    if not _is_string_keyed_dict(candidate):
        return None
    if "verdict" not in candidate:
        return None
    return candidate


def _is_string_keyed_dict(value: object) -> TypeGuard[dict[str, object]]:
    """Check the runtime key shape required by summary consumers."""
    return isinstance(value, dict) and all(isinstance(key, str) for key in value)


def _typed_ref_from_payload[RefModelT: BaseModel](
    payload: object, ref_cls: type[RefModelT]
) -> RefModelT | None:
    if payload is None:
        return None
    if isinstance(payload, ref_cls):
        return payload
    try:
        if hasattr(payload, "model_dump") and not isinstance(payload, dict):
            payload = payload.model_dump(mode="json")
        return ref_cls.model_validate(payload)
    except (TypeError, ValueError):
        return None


def _normalize_composability_status(
    payload: object,
) -> Literal["reusable", "revalidate", "rederive", "unknown"]:
    candidate = str(getattr(payload, "value", payload) or "").strip().lower()
    if candidate == "reusable":
        return "reusable"
    if candidate == "revalidate":
        return "revalidate"
    if candidate == "rederive":
        return "rederive"
    return "unknown"


def _derive_operator_lift_contract(
    *,
    estimand_ast: object,
    status_raw: str,
    result_metadata: dict[str, Any],
) -> dict[str, Any]:
    operator_target = _extract_operator_target_node(estimand_ast)
    if operator_target is None:
        uniform_probe_class_ref = (
            str(result_metadata.get("uniform_probe_class_ref") or "").strip() or None
        )
        operator_lift_allowed = bool(result_metadata.get("operator_lift_allowed"))
        operator_lift_scope = _normalize_operator_lift_scope(
            result_metadata.get("operator_lift_scope")
        )
        return {
            "uniform_probe_class_ref": uniform_probe_class_ref,
            "operator_lift_allowed": operator_lift_allowed,
            "operator_lift_scope": operator_lift_scope,
            "operator_lift_reason": (
                str(result_metadata.get("operator_lift_reason") or "").strip() or None
            ),
            "operator_lift_failure_reason": (
                str(result_metadata.get("operator_lift_failure_reason") or "").strip() or None
            ),
            "operator_audit_basis_probe_refs": _normalize_string_list(
                result_metadata.get("operator_audit_basis_probe_refs")
            ),
        }

    identification_method = (
        str(
            getattr(estimand_ast, "identification_method", "")
            or result_metadata.get("identification_method")
            or ""
        )
        .strip()
        .lower()
    )
    uniform_probe_class_ref = str(
        result_metadata.get("uniform_probe_class_ref") or ""
    ).strip() or _default_uniform_probe_class_ref(operator_target)
    operator_audit_basis_probe_refs = _normalize_string_list(
        result_metadata.get("operator_audit_basis_probe_refs")
    ) or _default_operator_audit_basis(operator_target)
    probe_contract_declared = (
        operator_target.probe_space_ref.kind == "rkhs"
        and bool(operator_target.probe_space_ref.kernel_ref)
        and operator_target.probe_space_ref.bounded_evaluation is not False
    )
    whole_space_allowed = bool(
        status_raw == "identified"
        and operator_target.identification_scope == "backdoor"
        and operator_target.operator_semantics == "conditional_mean_embedding_operator"
        and identification_method in {"backdoor", "g_formula"}
        and probe_contract_declared
        and uniform_probe_class_ref
    )
    if whole_space_allowed:
        return {
            "uniform_probe_class_ref": uniform_probe_class_ref,
            "operator_lift_allowed": True,
            "operator_lift_scope": "whole_probe_space",
            "operator_lift_reason": "backdoor_uniform_probe_class_identified",
            "operator_lift_failure_reason": None,
            "operator_audit_basis_probe_refs": operator_audit_basis_probe_refs,
        }

    if status_raw != "identified":
        failure_reason = "operator_lift_requires_identified_proof"
    elif operator_target.identification_scope != "backdoor":
        failure_reason = f"operator_lift_scope_deferred:{operator_target.identification_scope}"
    elif operator_target.operator_semantics != "conditional_mean_embedding_operator":
        failure_reason = f"operator_lift_semantics_deferred:{operator_target.operator_semantics}"
    elif not probe_contract_declared:
        failure_reason = "operator_probe_contract_missing"
    else:
        failure_reason = "operator_lift_degraded_to_audit_basis"
    return {
        "uniform_probe_class_ref": uniform_probe_class_ref,
        "operator_lift_allowed": False,
        "operator_lift_scope": "finite_audit_basis",
        "operator_lift_reason": None,
        "operator_lift_failure_reason": failure_reason,
        "operator_audit_basis_probe_refs": operator_audit_basis_probe_refs,
    }


def _extract_operator_target_node(estimand_ast: object) -> object | None:
    root = getattr(estimand_ast, "root", None)
    if root is None:
        return None
    node_type = getattr(root, "node_type", None)
    if node_type == "operator_target":
        return root
    if node_type == "operator_apply":
        operator = getattr(root, "operator", None)
        if getattr(operator, "node_type", None) == "operator_target":
            return operator
    return None


def _default_uniform_probe_class_ref(operator_target: object) -> str | None:
    probe_space = getattr(operator_target, "probe_space_ref", None)
    if probe_space is None:
        return None
    space_id = str(getattr(probe_space, "space_id", "") or "").strip()
    if not space_id:
        return None
    return f"rkhs://{space_id}/unit-ball"


def _default_operator_audit_basis(operator_target: object) -> list[str]:
    probe_space = getattr(operator_target, "probe_space_ref", None)
    space_id = str(getattr(probe_space, "space_id", "") or "").strip() or "probe_space"
    return [f"{space_id}::audit_basis::coord_0"]


def _normalize_operator_lift_scope(
    payload: object,
) -> Literal["none", "finite_audit_basis", "whole_probe_space"]:
    candidate = str(getattr(payload, "value", payload) or "").strip().lower()
    if candidate == "finite_audit_basis":
        return "finite_audit_basis"
    if candidate == "whole_probe_space":
        return "whole_probe_space"
    return "none"


def _normalize_string_list(payload: object) -> list[str]:
    if payload in (None, ""):
        return []
    if not isinstance(payload, (list, tuple, set)):
        return []
    return sorted({str(item).strip() for item in payload if str(item).strip()})


def _status_value(status: object) -> str:
    return str(getattr(status, "value", status) or "").strip().lower()


def _extract_dynamic_semantics(payload: object) -> DynamicSemanticsAttachment | None:
    if payload is None:
        return None
    if isinstance(payload, DynamicSemanticsAttachment):
        return payload
    if isinstance(payload, dict):
        if "dynamic_semantics" not in payload:
            return None
        candidate = payload.get("dynamic_semantics")
    else:
        candidate = getattr(payload, "dynamic_semantics", None)
        if candidate is None:
            candidate = getattr(payload, "metadata", None)
            if isinstance(candidate, dict):
                candidate = candidate.get("dynamic_semantics")
    if candidate is None:
        return None
    if isinstance(candidate, DynamicSemanticsAttachment):
        return candidate
    if hasattr(candidate, "model_dump"):
        candidate = candidate.model_dump(mode="json")
    if not isinstance(candidate, dict):
        return None
    try:
        return DynamicSemanticsAttachment.model_validate(candidate)
    except (TypeError, ValueError):
        logger.warning("Failed to parse dynamic semantics attachment", exc_info=True)
        return None


def _completeness_regime_for_result(
    *,
    status_raw: str,
    theorem_family: str,
    dynamic_semantics: DynamicSemanticsAttachment | None,
) -> Literal["complete", "sound_incomplete", "heuristic_backed"]:
    if dynamic_semantics is not None:
        if dynamic_semantics.reduction_status is DynamicReductionStatus.VALIDATED_REDUCTION:
            return "sound_incomplete"
        return "heuristic_backed"
    if status_raw in {"identified", "hedge_found", "not_recoverable"}:
        return "complete"
    if status_raw in {"oracle_needed", "pag_ambiguous"}:
        return "heuristic_backed"
    family = theorem_family.lower()
    if any(token in family for token in ("sigma", "cyclic", "local_independence", "dynamic")):
        return "heuristic_backed"
    return "sound_incomplete"


def _proof_stratum_for_result(
    *,
    status_raw: str,
    theorem_family: str,
    dynamic_semantics: DynamicSemanticsAttachment | None = None,
) -> Literal["A0_trusted", "A1_extended", "A1_dynamic", "A2_oracle_backed"]:
    family = theorem_family.lower()
    if status_raw in {"oracle_needed", "pag_ambiguous"}:
        return "A2_oracle_backed"
    if dynamic_semantics is not None or any(
        token in family for token in ("sigma", "cyclic", "local_independence", "dynamic")
    ):
        return "A1_dynamic"
    if any(
        token in family
        for token in (
            "sigma",
            "cyclic",
            "recover",
            "id_star",
            "idc_star",
            "ctf",
            "dist_",
            "proximal",
        )
    ):
        return "A1_extended"
    return "A0_trusted"


def _implementation_coverage_for_result(
    *,
    status_raw: str,
    theorem_family: str,
    dynamic_semantics: DynamicSemanticsAttachment | None = None,
) -> str:
    if dynamic_semantics is not None:
        forecast_attachment = getattr(dynamic_semantics, "forecast_intervention", None)
        if forecast_attachment is not None:
            forecast_status = getattr(forecast_attachment, "proof_status", status_raw)
            identified_component = str(
                getattr(getattr(forecast_attachment, "identified_component", None), "value", "")
                or getattr(forecast_attachment, "identified_component", "")
                or ""
            )
            semantics_class = str(
                getattr(getattr(forecast_attachment, "semantics_class", None), "value", "")
                or getattr(forecast_attachment, "semantics_class", "")
                or ""
            )
            if (
                dynamic_semantics.reduction_status is DynamicReductionStatus.VALIDATED_REDUCTION
                and forecast_status == "identified"
            ):
                if identified_component == "total_announcement":
                    return "declared-dynamic-scope:forecast_total_announcement_v1"
                return "declared-dynamic-scope:forecast_local_independence_v1"
            if semantics_class == "hybrid" and identified_component == "expectation_only":
                return "dynamic-research-boundary:forecast_hybrid_unseparated"
            if forecast_status == "non_identified":
                return "dynamic-research-boundary:forecast_non_identified"
            return "dynamic-research-boundary:forecast_oracle_needed_v1"
        if dynamic_semantics.reduction_status is DynamicReductionStatus.VALIDATED_REDUCTION:
            return f"declared-dynamic-scope:{theorem_family or 'dynamic'}"
        if dynamic_semantics.reduction_status is DynamicReductionStatus.BLOCKED:
            return f"dynamic-research-boundary:{theorem_family or 'dynamic'}"
        return f"heuristic-dynamic-scope:{theorem_family or 'dynamic'}"
    if status_raw == "oracle_needed":
        return f"conditional-coverage:{theorem_family or 'oracle'}"
    if status_raw == "pag_ambiguous":
        return "sound only under oriented-equivalence handling policy"
    return f"declared-scope:{theorem_family or 'native_id'}"


def _extract_assumptions_from_estimand(estimand_ast: object) -> list[str]:
    if estimand_ast is None:
        return []
    if isinstance(estimand_ast, dict):
        payload = estimand_ast.get("assumptions")
        if isinstance(payload, (list, tuple, set)):
            return [str(item).strip() for item in payload if str(item).strip()]
        return []
    payload = getattr(estimand_ast, "assumptions", None)
    if isinstance(payload, (list, tuple, set)):
        return [str(item).strip() for item in payload if str(item).strip()]
    side_conditions = getattr(estimand_ast, "side_conditions", None)
    if not side_conditions:
        return []
    assumptions: list[str] = []
    for item in side_conditions:
        kind = getattr(item, "kind", None)
        value = getattr(kind, "value", kind)
        if value is not None:
            assumptions.append(str(value))
    return assumptions


__all__ = [
    "CausalEffectReport",
    "CausalMethod",
    "DataReadinessReport",
    "DiagnosticTest",
    "EstimationStatus",
    "PlaceboResult",
    "PositivityDiagnosticReport",
    "ProofBundle",
    "RefutationResult",
    "RefutationTestType",
    "TransportabilityProofReviewGrade",
    "TransportabilityResult",
    "build_data_readiness_report",
    "build_dynamic_proof_bundle",
    "build_forecast_intervention_proof_bundle",
    "load_causal_effect_report",
    "load_data_readiness_report",
    "load_proof_bundle",
    "persist_causal_effect_report",
    "persist_data_readiness_report",
    "persist_proof_bundle",
    "proof_bundle_from_identification_result",
    "proof_bundle_from_negative_certificate",
    "proof_bundle_from_proximal_certificate",
    "proof_bundle_from_proximal_mediation_certificate",
    "proof_bundle_from_transportability_result",
    "transportability_proof_review_grade",
]
