"""Plain-language front door for the canonical recursive generation cycle."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import nullcontext, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta  # Pydantic resolves at runtime
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, ValidationError, model_validator

from polisyos.core import artifacts, canon
from polisyos.core.artifacts import (
    ArtifactRef,
    read_core_json_artifact,
    read_core_manifest_profile,
)
from polisyos.core.contracts import (
    AgentPipelineCostEvent,
    ControlJobResponse,
)
from polisyos.pdc import gy_artifact_self_identity_projection, gy_content_hash
from polisyos.runtime.http.services.control.nl_pipeline import (
    build_design_problem_from_nl_request,
)
from polisyos.runtime.quality.candidate_simulation import (
    CandidateSimulationContextHandoff,  # Pydantic model field
)
from polisyos.runtime.quality.design_axes.coupling_composition import (
    RECURSIVE_DESIGN_GRAPH_SCALE_SCHEMA_VERSION,
    RecursiveDesignGraph,
    derive_recursive_design_graph,
)
from polisyos.runtime.quality.design_axes.value_choice_provenance import (
    NORMATIVE_GENERATION_SOURCE_KIND,
    NormativeAuthorityTrust,
    NormativeGenerationBinding,
    NormativeGenerationDisposition,
    NormativeGenerationEvidenceRefs,
    NormativeValueScheduleOwner,
    P20NormativeChoiceError,
)
from polisyos.runtime.quality.design_problem import (
    DesignProblem,
    DesignProblemAuthorityError,
)
from polisyos.runtime.quality.generic_simulation_admission import (
    GenericCycleSimulationAdmissionOwner,
    GenericCycleSimulationContextHandoffV1,
)
from polisyos.runtime.quality.open_world_risk import (
    OpenWorldRiskPublicLimitation,
)
from polisyos.runtime.quality.promotion_sequence import CanonicalPromotionReceipt
from polisyos.runtime.quality.public_export import (
    PublicExportRedactionError,
    project_pre_n9_open_world_limitations,
    project_promotion_open_world_limitation,
)
from polisyos.runtime.quality.recursive_generation_cycle import (
    ExecutionIntent,
    RecursiveCycleBudget,
    RecursiveGenerationCyclePartialRunV2,
    RecursiveGenerationCyclePartialRunV3,
    RecursiveGenerationCyclePartialRunV4,
    RecursiveGenerationCycleRun,
    RecursiveLeafContextOwner,
    build_default_recursive_generation_cycle_controller,
    verify_recursive_standard_n5_capacity_partial_run,
)
from polisyos.scientist import BudgetState

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from contextlib import AbstractContextManager

    from polisyos.core.artifacts import ArtifactStore
    from polisyos.core.contracts import CapabilityResolverPort, CatalogRunProfile
    from polisyos.fabric import FastLaneResolutionPolicy
    from polisyos.runtime.http.services.control.framing_live import FramingLiveProfile
    from polisyos.runtime.http.services.control.nl_pipeline import (
        _DesignProblemGatewayClient,
        _SpanSupportVerifierClient,
    )
    from polisyos.runtime.http.services.control_registry_providers import (
        AdvisoryMemoryRetentionProfile,
    )
    from polisyos.runtime.http.services.framing_proposal_store import FramingProposalStore
    from polisyos.runtime.quality.acquisition_planner import (
        AcquisitionRequirementBasisBinding,
        AuthoredJointRequirementReportSource,
    )
    from polisyos.runtime.quality.acquisition_world_growth import NativeDerivationPlanningSelection
    from polisyos.runtime.quality.confidence_ledger import (
        N6DeploymentCurrentnessObservation,
    )
    from polisyos.runtime.quality.cycle_substrate import (
        CycleSubstrateContext,
        VerifiedNLJobBudgetScope,
        VerifiedNLJobScope,
    )
    from polisyos.runtime.quality.data_forge_binding import (
        MeasurementRootExecutionBinding,
    )
    from polisyos.runtime.quality.design_generation import (
        DesignGenerationOrganRun,
        GenerationUnderAResult,
        N4CandidateProposalSource,
        _N4FirstDraftAdvisory,
    )
    from polisyos.runtime.quality.evaluation_safety import (
        EvalSafetyVerifierPort,
        EvaluationExecutionContext,
    )
    from polisyos.runtime.quality.generation_cycle import N4GenerationPort, _CandidateN5Cut
    from polisyos.runtime.quality.generation_source import (
        GenerationSourceHandoff,
        GenerationSourceRepository,
    )
    from polisyos.runtime.quality.joint_simulation_horizon import JointSimulationRequest
    from polisyos.runtime.quality.open_world_risk import PromotionRuntime
    from polisyos.runtime.quality.recursive_generation_cycle import (
        ParentJointCandidateSelectionV2,
        ParentJointCandidateSelectionV3,
        ParentJointCandidateSelectionV4,
        RecursiveGenerationCycleController,
        _ConfiguredCandidateN5Replay,
    )
    from polisyos.runtime.quality.substrate_registry import CatalogServingSourcePaths
    from polisyos.scientist.orchestration.engine import BudgetMiddleware

COMPILED_RECURSIVE_GENERATION_CYCLE_SCHEMA_VERSION = (
    "policyos.runtime.http.compiled_recursive_generation_cycle.v1"
)
COMPILED_RECURSIVE_GENERATION_CYCLE_PARTIAL_SCHEMA_VERSION = (
    "policyos.runtime.http.compiled_recursive_generation_cycle.v2"
)
COMPILED_RECURSIVE_GENERATION_CYCLE_FAILED_PARTIAL_SCHEMA_VERSION = (
    "policyos.runtime.http.compiled_recursive_generation_cycle.v3"
)
COMPILED_RECURSIVE_GENERATION_CYCLE_COST_SCHEMA_VERSION = (
    "policyos.runtime.http.compiled_recursive_generation_cycle.v4"
)


COMPILED_RECURSIVE_GENERATION_CYCLE_GENERIC_PROFILE_SCHEMA_VERSION = (
    "policyos.runtime.http.compiled_recursive_generation_cycle.v5"
)
COMPILED_RECURSIVE_GENERATION_CYCLE_CREDAL_SOURCE_ATTEMPT_SCHEMA_VERSION = (
    "policyos.runtime.http.compiled_recursive_generation_cycle.v6"
)
COMPILED_RECURSIVE_GENERATION_CYCLE_CAPACITY_PARTIAL_SCHEMA_VERSION = (
    "policyos.runtime.http.compiled_recursive_generation_cycle.v7"
)
NORMATIVE_RUN_DISPOSITION_KIND = "runtime.normative_generation_composition"
NORMATIVE_RUN_DISPOSITION_V1_SCHEMA = "policyos.normative_generation_composition.v1"
NORMATIVE_RUN_DISPOSITION_SCHEMA = NORMATIVE_RUN_DISPOSITION_V1_SCHEMA
_NORMATIVE_OUTER_V1_CANON = canon.CanonSpec(
    name="polisyos.canon.json",
    version="0.2.0",
    forbid_floats=True,
    forbid_nan_inf=True,
    exclude_none=True,
    max_depth=128,
    sort_keys=True,
    separators=(",", ":"),
    ensure_ascii=False,
)
_NORMATIVE_OUTER_V1_FIELDS = (
    "schema_version",
    "compiled_run_ref",
    "leaf_disposition_refs",
    "leaf_dispositions",
    "authorization_status",
    "ranked_recommendations",
    "strangle_receipt",
)
_NORMATIVE_LEAF_V1_FIELDS = (
    "schema_version",
    "generation_binding",
    "compiled_membership_status",
    "case_id",
    "candidate_fronts",
    "dominance_status",
    "evidence",
    "input_limitation",
    "authorization_status",
    "ranked_recommendations",
    "decision_request",
    "ranking_bundle_ref",
    "admitted_at",
    "trust_epoch",
    "authoritative_for",
    "may_not_use_for",
)
_NORMATIVE_STRANGLE_V1_FIELDS = (
    "status",
    "default_entrypoint",
    "predecessor",
    "default_flipped",
    "compiled_run_ref",
    "source_node_refs",
    "disposition_node_refs",
)
_ROOT_EVALUATION_CONTEXT_UNSET = object()
_HTTP_RECURSIVE_MAX_DEPTH = 0
_HTTP_RECURSIVE_MAX_NODES = 1
_HTTP_RECURSIVE_MAX_CYCLES_PER_LEAF = 3


class RecursiveBudgetProjection(BaseModel):
    """The fixed recursive budget actually handed to the HTTP worker."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_depth: int = Field(ge=0)
    max_nodes: int = Field(ge=1)
    min_cycles_per_leaf: int = Field(ge=1)
    max_cycles_per_leaf: int = Field(ge=1)


class RecursiveBudgetResolution(BaseModel):
    """Requested/effective HTTP limits retained with the compiled run."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    requested_max_iterations: int
    effective_max_iterations: int = Field(ge=1)
    recursive_budget: RecursiveBudgetProjection
    clamp_reason: str
    requested_candidate_children: int | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    effective_candidate_children: int | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    child_budget_profile: (
        Literal[
            "candidate-lever-exploration-at-most-2.v1",
            "n4-source-complete-child-set.v1",
        ]
        | None
    ) = Field(default=None, exclude_if=lambda value: value is None)


def _resolve_http_recursive_budget(
    requested_max_iterations: object,
    *,
    candidate_child_count: int | None = None,
    generic_child_count: int | None = None,
) -> tuple[int, RecursiveBudgetResolution]:
    """Resolve HTTP cycles and an exact source-derived child-set budget."""

    if candidate_child_count is not None and (
        type(candidate_child_count) is not int or not 1 <= candidate_child_count <= 2
    ):
        raise DesignProblemAuthorityError("n4_recursive_child_count_outside_supported_profile")
    if generic_child_count is not None and (
        candidate_child_count is not None
        or type(generic_child_count) is not int
        or generic_child_count < 1
    ):
        raise DesignProblemAuthorityError("generic_n4_recursive_child_count_invalid")
    complete_child_count = (
        generic_child_count if generic_child_count is not None else candidate_child_count
    )
    requested = int(requested_max_iterations or 1)
    effective = max(1, min(requested, _HTTP_RECURSIVE_MAX_CYCLES_PER_LEAF))
    if requested > _HTTP_RECURSIVE_MAX_CYCLES_PER_LEAF:
        clamp_reason = "requested_max_iterations_above_http_cycle_cap_3"
    elif requested < 1:
        clamp_reason = "requested_max_iterations_below_http_minimum_1"
    else:
        clamp_reason = "none"
    return effective, RecursiveBudgetResolution(
        requested_max_iterations=requested,
        effective_max_iterations=effective,
        recursive_budget=RecursiveBudgetProjection(
            max_depth=1 if complete_child_count is not None else _HTTP_RECURSIVE_MAX_DEPTH,
            max_nodes=1 + complete_child_count
            if complete_child_count is not None
            else _HTTP_RECURSIVE_MAX_NODES,
            min_cycles_per_leaf=1,
            max_cycles_per_leaf=effective,
        ),
        clamp_reason=clamp_reason,
        requested_candidate_children=complete_child_count,
        effective_candidate_children=complete_child_count,
        child_budget_profile=(
            "n4-source-complete-child-set.v1"
            if generic_child_count is not None
            else "candidate-lever-exploration-at-most-2.v1"
            if candidate_child_count is not None
            else None
        ),
    )


def _derive_budgeted_recursive_graph(
    *,
    root_ref: str,
    child_refs: tuple[str, ...],
    recursive_budget: RecursiveCycleBudget,
    resolution: RecursiveBudgetResolution | None,
) -> RecursiveDesignGraph:
    """Bind graph representation to the already admitted complete N4 child set.

    Small graphs retain their historical identity. Expansion is available only
    after the existing source-owned child profile and its exact budget agree.
    """

    def derive(profile: Literal["legacy", "expanded"]) -> RecursiveDesignGraph:
        return derive_recursive_design_graph(
            design_ref=root_ref,
            module_refs=child_refs,
            parent_child_edges=tuple((root_ref, ref) for ref in child_refs),
            rule_version_ref="polisyos.runtime.recursive_generation_cycle.v1",
            scale_profile=profile,
        )

    try:
        return derive("legacy")
    except ValidationError as exc:
        errors = exc.errors(include_url=False)
        if len(errors) != 1 or str(errors[0].get("ctx", {}).get("error")) != (
            "recursive_design_graph_legacy_capacity_exceeded"
        ):
            raise
        if (
            resolution is None
            or resolution.child_budget_profile != "n4-source-complete-child-set.v1"
            or resolution.requested_candidate_children != len(child_refs)
            or resolution.effective_candidate_children != len(child_refs)
            or resolution.recursive_budget.model_dump(mode="python")
            != recursive_budget.model_dump(mode="python")
            or resolution.effective_max_iterations != recursive_budget.max_cycles_per_leaf
        ):
            raise DesignProblemAuthorityError(
                "recursive_expanded_graph_source_budget_not_established"
            ) from exc
        return derive("expanded")


class CompiledN4ChildProfileBinding(BaseModel):
    """One source-derived child problem and its exact owner-produced context handoff."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    node_ref: str = Field(min_length=1)
    design_problem_ref: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    handoff: CandidateSimulationContextHandoff

    @model_validator(mode="after")
    def _verify_node_binding(self) -> CompiledN4ChildProfileBinding:
        expected_node_ref = "design-problem://" + self.design_problem_ref.removeprefix("sha256:")
        if self.node_ref != expected_node_ref:
            raise ValueError("compiled_n4_child_profile_node_binding_mismatch")
        if self.handoff.context.design_problem_ref != self.design_problem_ref:
            raise ValueError("compiled_n4_child_profile_context_binding_mismatch")
        return self


class NormativeRunEvidenceRefs(BaseModel):
    """Data-only external evidence references, keyed by the actual source node."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    by_node: dict[str, NormativeGenerationEvidenceRefs] = Field(default_factory=dict)
    input_limitation: (
        Literal[
            "p20_normative_evidence_invalid",
            "p20_normative_generation_disposition_missing",
            "p20_normative_sidecar_replay_failed",
        ]
        | None
    ) = None


NORMATIVE_GENERATION_HEAD_KIND = "runtime.normative_generation_head"
NORMATIVE_GENERATION_HEAD_SCHEMA = "policyos.normative_generation_head.v1"


class NormativeEvidenceSubmissionRequest(BaseModel):
    """Attach external evidence to one exact completed job, without source or trust overrides."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    job_id: str = Field(min_length=1)
    expected_prior_head_ref: str | None = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    evidence: NormativeRunEvidenceRefs


class NormativeEvidenceHeadStrangleReceipt(BaseModel):
    """Run-emitted replacement witness for the current job's original worker-only sidecar."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    status: Literal["strangled"] = "strangled"
    default_entrypoint: Literal["ControlPlaneService._current_normative_job_record"] = (
        "ControlPlaneService._current_normative_job_record"
    )
    predecessor: Literal["worker_only_normative_disposition"] = "worker_only_normative_disposition"
    default_flipped: Literal[True] = True
    original_disposition_ref: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    current_disposition_ref: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")


class NormativeGenerationHead(BaseModel):
    """Immutable source-bound transition admitted by the existing job event owner."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    schema_version: Literal["policyos.normative_generation_head.v1"] = (
        NORMATIVE_GENERATION_HEAD_SCHEMA
    )
    job_id: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    compiled_run_ref: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    previous_head_ref: str | None = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    disposition_ref: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    evidence: NormativeRunEvidenceRefs
    evaluated_at: datetime
    strangle_receipt: NormativeEvidenceHeadStrangleReceipt


class NormativeEvidenceSubmissionResponse(BaseModel):
    """Durable intake outcome and the shared current job projection after compare-and-append."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    status: Literal["admitted", "refused", "conflict"]
    head_ref: str | None
    attempted_disposition_ref: str
    job: ControlJobResponse


def load_normative_generation_head(
    store: artifacts.ArtifactStore, head_ref: str
) -> NormativeGenerationHead:
    """Resolve one head's real CAS bytes and governed artifact epoch before projection."""
    payload = _read_normative_source(store, head_ref, kind=NORMATIVE_GENERATION_HEAD_KIND)
    manifest = store.get_manifest(artifacts.ArtifactID.model_validate(head_ref))
    if (
        manifest.artifact_schema is None
        or manifest.artifact_schema.version != NORMATIVE_GENERATION_HEAD_SCHEMA
    ):
        raise ValueError("normative_head_schema_epoch_mismatch")
    return NormativeGenerationHead.model_validate(payload)


def parse_normative_run_evidence(value: object) -> NormativeRunEvidenceRefs | None:
    """Keep malformed external evidence as a typed refusal instead of silently dropping it."""
    if value is None:
        return None
    try:
        return NormativeRunEvidenceRefs.model_validate(value)
    except ValueError:
        return NormativeRunEvidenceRefs(input_limitation="p20_normative_evidence_invalid")


class NormativeRunStrangleReceipt(BaseModel):
    """Run-emitted witness reconciling every source leaf with the required S8 result."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    status: Literal["strangled"] = "strangled"
    default_entrypoint: Literal["ControlPlaneService.resolve_generation_value_choices"] = (
        "ControlPlaneService.resolve_generation_value_choices"
    )
    predecessor: Literal["compiled_run_completion_without_normative_disposition"] = (
        "compiled_run_completion_without_normative_disposition"
    )
    default_flipped: Literal[True] = True
    compiled_run_ref: str
    source_node_refs: tuple[str, ...]
    disposition_node_refs: tuple[str, ...]


class NormativeRunDisposition(BaseModel):
    """Frozen outer-v1 projection; future schemas require a separate model."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    schema_version: Literal["policyos.normative_generation_composition.v1"] = (
        NORMATIVE_RUN_DISPOSITION_V1_SCHEMA
    )
    compiled_run_ref: str
    leaf_disposition_refs: dict[str, str]
    leaf_dispositions: dict[str, NormativeGenerationDisposition]
    authorization_status: Literal["authorized", "blocked"]
    ranked_recommendations: tuple[str, ...]
    strangle_receipt: NormativeRunStrangleReceipt
    disposition_ref: str | None = Field(default=None, exclude=True)
    _persisted_artifact_ref: ArtifactRef | None = PrivateAttr(default=None)

    @property
    def persisted_artifact_ref(self) -> ArtifactRef | None:
        """Return the exact store-selected manifest view for this produced artifact."""
        return self._persisted_artifact_ref


@dataclass(frozen=True, slots=True)
class NormativeRunDispositionHistory:
    """Immutable outer replay plus the persisted admission-currentness evidence per leaf."""

    disposition: NormativeRunDisposition
    admission_currentness_by_node: dict[str, N6DeploymentCurrentnessObservation | None]

    @property
    def admission_authority_established(self) -> bool:
        """Whether every historical leaf recorded currentness when it was admitted."""

        return bool(self.admission_currentness_by_node) and all(
            observation is not None and observation.status == "current"
            for observation in self.admission_currentness_by_node.values()
        )


def _normative_run_disposition_v1_payload(
    disposition: NormativeRunDisposition,
) -> dict[str, object]:
    """Freeze the persisted v1 fields independently of future model additions."""

    receipt = disposition.strangle_receipt
    return {
        "schema_version": NORMATIVE_RUN_DISPOSITION_V1_SCHEMA,
        "compiled_run_ref": disposition.compiled_run_ref,
        "leaf_disposition_refs": disposition.leaf_disposition_refs,
        "leaf_dispositions": {
            node_ref: leaf.model_dump(mode="json", include=set(_NORMATIVE_LEAF_V1_FIELDS))
            for node_ref, leaf in disposition.leaf_dispositions.items()
        },
        "authorization_status": disposition.authorization_status,
        "ranked_recommendations": list(disposition.ranked_recommendations),
        "strangle_receipt": {
            "status": receipt.status,
            "default_entrypoint": receipt.default_entrypoint,
            "predecessor": receipt.predecessor,
            "default_flipped": receipt.default_flipped,
            "compiled_run_ref": receipt.compiled_run_ref,
            "source_node_refs": list(receipt.source_node_refs),
            "disposition_node_refs": list(receipt.disposition_node_refs),
        },
    }


def _assert_normative_run_disposition_v1_shape(payload: object, *, producer: bool = False) -> None:
    """Reject a post-v1 outer or embedded field before v1 admission."""

    if not isinstance(payload, dict):
        raise P20NormativeChoiceError("p20_normative_outer_v1_shape_mismatch")
    leaves = payload.get("leaf_dispositions")
    receipt = payload.get("strangle_receipt")
    outer_keys = set(payload)
    expected_outer = set(_NORMATIVE_OUTER_V1_FIELDS)
    expected_leaf = set(_NORMATIVE_LEAF_V1_FIELDS)
    expected_receipt = set(_NORMATIVE_STRANGLE_V1_FIELDS)
    if (
        (outer_keys != expected_outer if producer else not outer_keys <= expected_outer)
        or not isinstance(leaves, dict)
        or any(
            not isinstance(leaf, dict)
            or (set(leaf) != expected_leaf if producer else not set(leaf) <= expected_leaf)
            for leaf in leaves.values()
        )
        or not isinstance(receipt, dict)
        or (set(receipt) != expected_receipt if producer else not set(receipt) <= expected_receipt)
    ):
        raise P20NormativeChoiceError("p20_normative_outer_v1_shape_mismatch")


def _read_normative_run_disposition_v1(
    store: artifacts.ArtifactStore, ref: str | ArtifactRef
) -> NormativeRunDisposition:
    """Resolve the exact historical outer-v1 bytes and manifest profile."""

    try:
        selected_ref = (
            ref if isinstance(ref, ArtifactRef) else artifacts.ArtifactID.model_validate(ref)
        )
        artifact_id = (
            selected_ref.artifact_id if isinstance(selected_ref, ArtifactRef) else selected_ref
        )
        raw = store.get_bytes(selected_ref)
        manifest = read_core_manifest_profile(store, selected_ref)[0]
    except (TypeError, ValueError, KeyError, OSError) as exc:
        raise P20NormativeChoiceError("p20_normative_outer_v1_unavailable") from exc
    if (
        (isinstance(ref, str) and str(artifact_id) != ref)
        or str(artifact_id) != f"sha256:{canon.content_hash(raw)}"
        or manifest.artifact_id != artifact_id
    ):
        raise P20NormativeChoiceError("p20_normative_outer_v1_content_mismatch")
    schema = manifest.artifact_schema
    if (
        manifest.kind != NORMATIVE_RUN_DISPOSITION_KIND
        or manifest.media_type != "application/json"
        or schema is None
        or schema.name != NORMATIVE_RUN_DISPOSITION_KIND
        or schema.version != NORMATIVE_RUN_DISPOSITION_V1_SCHEMA
    ):
        raise P20NormativeChoiceError("p20_normative_outer_v1_schema_mismatch")
    try:
        payload = read_core_json_artifact(store, selected_ref, raw_payload_bytes=raw).value
        _assert_normative_run_disposition_v1_shape(payload)
        recorded = NormativeRunDisposition.model_validate(payload)
    except P20NormativeChoiceError:
        raise
    except (TypeError, ValueError) as exc:
        raise P20NormativeChoiceError("p20_normative_outer_v1_invalid") from exc
    if raw != canon.to_canonical_bytes(
        _normative_run_disposition_v1_payload(recorded), _NORMATIVE_OUTER_V1_CANON
    ):
        raise P20NormativeChoiceError("p20_normative_outer_v1_bytes_mismatch")
    recorded._persisted_artifact_ref = (
        selected_ref if isinstance(selected_ref, ArtifactRef) else None
    )
    return recorded


def normative_owner_for_runtime_store(
    store: artifacts.ArtifactStore,
    trust: NormativeAuthorityTrust,
    *,
    signature_verifier: artifacts.SignatureVerifyingArtifactStore | None = None,
    repo_root: Path | None = None,
) -> NormativeValueScheduleOwner:
    """Reuse the exact runtime store and its optional signature capability."""
    try:
        required_operations = tuple(
            getattr(store, name, None) for name in ("get_bytes", "get_manifest", "put_json")
        )
    except (AttributeError, TypeError) as exc:
        raise P20NormativeChoiceError("p20_normative_signed_store_unavailable") from exc
    if not all(callable(operation) for operation in required_operations):
        raise P20NormativeChoiceError("p20_normative_signed_store_unavailable")
    if signature_verifier is not None:
        try:
            verifier_store = signature_verifier.guarded_store
            verify_signature = signature_verifier.verify_signature
        except (AttributeError, TypeError) as exc:
            raise P20NormativeChoiceError("p20_normative_signature_port_unavailable") from exc
        if verifier_store is not store:
            raise P20NormativeChoiceError("p20_normative_signature_store_mismatch")
        if not callable(verify_signature):
            raise P20NormativeChoiceError("p20_normative_signature_port_unavailable")
    return NormativeValueScheduleOwner(
        store=store,
        trust=trust,
        signature_verifier=signature_verifier,
        repo_root=repo_root,
    )


def _read_normative_source(
    store: artifacts.ArtifactStore, ref: str | ArtifactRef, *, kind: str
) -> dict[str, object]:
    selected_ref = ref if isinstance(ref, ArtifactRef) else artifacts.ArtifactID.model_validate(ref)
    artifact_id = (
        selected_ref.artifact_id if isinstance(selected_ref, ArtifactRef) else selected_ref
    )
    raw = store.get_bytes(selected_ref)
    manifest = read_core_manifest_profile(store, selected_ref)[0]
    if str(artifact_id) != f"sha256:{canon.content_hash(raw)}" or manifest.kind != kind:
        raise P20NormativeChoiceError("p20_normative_compiled_source_mismatch")
    payload = read_core_json_artifact(store, selected_ref, raw_payload_bytes=raw).value
    if not isinstance(payload, dict):
        raise P20NormativeChoiceError("p20_normative_compiled_source_invalid")
    return payload


def _normative_generation_sources(
    store: artifacts.ArtifactStore,
    compiled_run_ref: str,
    *,
    persist: bool,
    compiled_artifact_ref: ArtifactRef | None = None,
) -> dict[str, NormativeGenerationBinding]:
    compiled = CompiledRecursiveGenerationCycleRun.model_validate(
        _read_normative_source(
            store,
            compiled_artifact_ref or compiled_run_ref,
            kind="runtime.compiled_recursive_generation_cycle",
        )
    )
    if isinstance(
        compiled.recursive_run,
        (
            RecursiveGenerationCyclePartialRunV2,
            RecursiveGenerationCyclePartialRunV3,
            RecursiveGenerationCyclePartialRunV4,
        ),
    ):
        raise P20NormativeChoiceError("p20_normative_partial_compiled_run")
    sources = {}
    for node in compiled.recursive_run.leaf_nodes:
        if node.cycle_run is None or node.node_ref in sources:
            raise P20NormativeChoiceError("p20_normative_compiled_leaf_invalid")
        payload = node.cycle_run.model_dump(mode="json")
        raw = canon.to_canonical_bytes(payload, canon.CanonSpec(forbid_floats=False))
        source_ref = f"sha256:{canon.content_hash(raw)}"
        if persist:
            emitted = store.put_json(
                payload,
                artifacts.PutOptions(
                    kind=NORMATIVE_GENERATION_SOURCE_KIND,
                    media_type="application/json",
                    schema=artifacts.SchemaInfo(
                        name=NORMATIVE_GENERATION_SOURCE_KIND,
                        version=node.cycle_run.schema_version,
                    ),
                ),
                canon_spec=canon.CanonSpec(forbid_floats=False),
            )
            if str(emitted.artifact_id) != source_ref:
                raise P20NormativeChoiceError("p20_normative_leaf_persistence_mismatch")
        else:
            stored = _read_normative_source(
                store, source_ref, kind=NORMATIVE_GENERATION_SOURCE_KIND
            )
            if stored != payload:
                raise P20NormativeChoiceError("p20_normative_compiled_leaf_mismatch")
        sources[node.node_ref] = NormativeGenerationBinding(
            compiled_run_ref=compiled_run_ref,
            source_run_ref=source_ref,
            node_ref=node.node_ref,
        )
    if not sources:
        raise P20NormativeChoiceError("p20_normative_compiled_leaf_population_empty")
    return sources


def _project_normative_composition(
    *,
    store: artifacts.ArtifactStore,
    owner: NormativeValueScheduleOwner,
    compiled_run_ref: str,
    leaf_refs: dict[str, str],
    evaluated_at: datetime,
    historical: bool = False,
    compiled_artifact_ref: ArtifactRef | None = None,
) -> NormativeRunDisposition:
    sources = _normative_generation_sources(
        store,
        compiled_run_ref,
        persist=False,
        compiled_artifact_ref=compiled_artifact_ref,
    )
    if set(sources) != set(leaf_refs):
        raise P20NormativeChoiceError("p20_normative_compiled_leaf_population_mismatch")
    leaves = {}
    for node_ref, source in sources.items():
        leaf = (
            owner.replay_generation_disposition(leaf_refs[node_ref])
            if historical
            else owner.project_generation_disposition(
                leaf_refs[node_ref], evaluated_at=evaluated_at
            )
        )
        if leaf.generation_binding != source:
            raise P20NormativeChoiceError("p20_normative_compiled_leaf_binding_mismatch")
        leaves[node_ref] = leaf
    authorized = all(leaf.authorization_status == "authorized" for leaf in leaves.values())
    return NormativeRunDisposition(
        compiled_run_ref=compiled_run_ref,
        leaf_disposition_refs=leaf_refs,
        leaf_dispositions=leaves,
        authorization_status="authorized" if authorized else "blocked",
        # A mixed composition cannot silently turn a partial selection into a run recommendation.
        ranked_recommendations=tuple(
            choice for leaf in leaves.values() for choice in leaf.ranked_recommendations
        )
        if authorized
        else (),
        strangle_receipt=NormativeRunStrangleReceipt(
            compiled_run_ref=compiled_run_ref,
            source_node_refs=tuple(sorted(sources)),
            disposition_node_refs=tuple(sorted(leaves)),
        ),
    )


def produce_normative_run_disposition(
    *,
    store: artifacts.ArtifactStore,
    owner: NormativeValueScheduleOwner,
    compiled_run_ref: str,
    evidence: NormativeRunEvidenceRefs | None,
    evaluated_at: datetime,
    compiled_artifact_ref: ArtifactRef | None = None,
) -> NormativeRunDisposition:
    """Default production bridge from current compiled CAS bytes to every S8 leaf."""
    sources = _normative_generation_sources(
        store,
        compiled_run_ref,
        persist=True,
        compiled_artifact_ref=compiled_artifact_ref,
    )
    by_node = evidence.by_node if evidence else {}
    limitation = evidence.input_limitation if evidence else None
    if not set(by_node).issubset(sources):
        limitation = "p20_normative_evidence_node_mismatch"
    leaf_refs = {
        node_ref: owner.produce_generation_disposition(
            binding=binding,
            evidence=by_node.get(node_ref),
            evaluated_at=evaluated_at,
            input_limitation=limitation,
        )
        for node_ref, binding in sources.items()
    }
    projection = _project_normative_composition(
        store=store,
        owner=owner,
        compiled_run_ref=compiled_run_ref,
        leaf_refs=leaf_refs,
        evaluated_at=evaluated_at,
        compiled_artifact_ref=compiled_artifact_ref,
    )
    _assert_normative_run_disposition_v1_shape(projection.model_dump(mode="json"), producer=True)
    ref = store.put_json(
        _normative_run_disposition_v1_payload(projection),
        artifacts.PutOptions(
            kind=NORMATIVE_RUN_DISPOSITION_KIND,
            media_type="application/json",
            schema=artifacts.SchemaInfo(
                name=NORMATIVE_RUN_DISPOSITION_KIND,
                version=NORMATIVE_RUN_DISPOSITION_SCHEMA,
            ),
        ),
        canon_spec=_NORMATIVE_OUTER_V1_CANON,
    )
    disposition = project_normative_run_disposition(
        store=store,
        owner=owner,
        disposition_ref=ref,
        compiled_run_ref=compiled_run_ref,
        evaluated_at=evaluated_at,
        compiled_artifact_ref=compiled_artifact_ref,
    )
    disposition._persisted_artifact_ref = ref
    return disposition


def project_normative_run_disposition(
    *,
    store: artifacts.ArtifactStore,
    owner: NormativeValueScheduleOwner,
    disposition_ref: str | ArtifactRef,
    compiled_run_ref: str,
    evaluated_at: datetime,
    disposition_artifact_ref: ArtifactRef | None = None,
    compiled_artifact_ref: ArtifactRef | None = None,
) -> NormativeRunDisposition:
    """Recompute complete compiled membership and current S8 authority at every egress."""
    replay = replay_normative_run_disposition(
        store=store,
        owner=owner,
        disposition_ref=disposition_artifact_ref or disposition_ref,
        compiled_run_ref=compiled_run_ref,
        compiled_artifact_ref=compiled_artifact_ref,
    )
    current = _project_normative_composition(
        store=store,
        owner=owner,
        compiled_run_ref=compiled_run_ref,
        leaf_refs=replay.disposition.leaf_disposition_refs,
        evaluated_at=evaluated_at,
        compiled_artifact_ref=compiled_artifact_ref,
    )
    return current.model_copy(
        update={
            "disposition_ref": str(
                disposition_ref.artifact_id
                if isinstance(disposition_ref, ArtifactRef)
                else disposition_ref
            )
        }
    )


def replay_normative_run_disposition(
    *,
    store: artifacts.ArtifactStore,
    owner: NormativeValueScheduleOwner,
    disposition_ref: str | ArtifactRef,
    compiled_run_ref: str,
    compiled_artifact_ref: ArtifactRef | None = None,
) -> NormativeRunDispositionHistory:
    """Replay stored S8 history without sampling the live Confidence Ledger."""
    recorded = _read_normative_run_disposition_v1(store, disposition_ref)
    if recorded.compiled_run_ref != compiled_run_ref:
        raise P20NormativeChoiceError("p20_normative_compiled_run_substitution")
    historical_times = {leaf.admitted_at for leaf in recorded.leaf_dispositions.values()}
    if len(historical_times) != 1:
        raise P20NormativeChoiceError("p20_normative_composition_time_mismatch")
    historical = _project_normative_composition(
        store=store,
        owner=owner,
        compiled_run_ref=compiled_run_ref,
        leaf_refs=recorded.leaf_disposition_refs,
        evaluated_at=next(iter(historical_times)),
        historical=True,
        compiled_artifact_ref=compiled_artifact_ref,
    )
    # Persisted v1 equality is the contract here. Runtime-only ownership data
    # such as ``_persisted_artifact_ref`` is deliberately excluded from the
    # wire projection, so comparing the Pydantic models would reject a valid
    # replay whenever the selected manifest view is present on ``recorded``.
    if canon.to_canonical_bytes(
        _normative_run_disposition_v1_payload(historical), _NORMATIVE_OUTER_V1_CANON
    ) != canon.to_canonical_bytes(
        _normative_run_disposition_v1_payload(recorded), _NORMATIVE_OUTER_V1_CANON
    ):
        raise P20NormativeChoiceError("p20_normative_composition_content_mismatch")
    historical._persisted_artifact_ref = recorded._persisted_artifact_ref
    currentness = {
        node_ref: owner.generation_disposition_admission_currentness(leaf_ref)
        for node_ref, leaf_ref in recorded.leaf_disposition_refs.items()
    }
    return NormativeRunDispositionHistory(
        disposition=historical.model_copy(
            update={
                "disposition_ref": str(
                    disposition_ref.artifact_id
                    if isinstance(disposition_ref, ArtifactRef)
                    else disposition_ref
                )
            }
        ),
        admission_currentness_by_node=currentness,
    )


@dataclass(frozen=True, slots=True)
class _AuthoredJointCandidateRequirements:
    """Transport a verified candidate report to the existing compiled manifest writer."""

    binding: AcquisitionRequirementBasisBinding
    source: AuthoredJointRequirementReportSource


@dataclass(frozen=True, slots=True)
class _N4AdvisoryMemoryPublication:
    """Carry the selected server profile while the terminal Runtime event is written."""

    profile: AdvisoryMemoryRetentionProfile
    verified_scope: VerifiedNLJobScope | None
    source_repository: GenerationSourceRepository | None
    source_ref: ArtifactRef | None
    source_run_id: str | None
    context_job_ref: ArtifactRef | None
    profile_ref: ArtifactRef | None
    child_profile_family_ref: ArtifactRef | None
    repo_root: Path


class N4AdvisoryMemoryRetentionProfileSelectionV1(BaseModel):
    """Immutable server-selected retention rule bound to one creation scope."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["polisyos.runtime.n4_advisory_memory_retention_selection.v1"] = (
        "polisyos.runtime.n4_advisory_memory_retention_selection.v1"
    )
    purpose: Literal["advisory_run_memory.v1"] = "advisory_run_memory.v1"
    tenant_id: str = Field(min_length=1, max_length=256)
    cell_id: str = Field(min_length=1, max_length=256)
    retention_rule_id: str = Field(min_length=1, max_length=128)
    retention_rule_version: str = Field(min_length=1, max_length=64)
    lesson_registry_root_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")


class N4AdvisoryMemoryRetentionDeliveryV1(BaseModel):
    """Retry request for one server-profiled N4 advisory retention effect.

    The outbox row is only a durable retry locator. Runtime re-resolves the
    selected request, terminal event, compiler artifact, and configured profile
    before the Scientist registry can be changed.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["polisyos.runtime.n4_advisory_memory_retention_delivery.v1"] = (
        "polisyos.runtime.n4_advisory_memory_retention_delivery.v1"
    )
    purpose: Literal["advisory_run_memory.v1"] = "advisory_run_memory.v1"
    job_id: str = Field(min_length=1, max_length=128)
    run_id: str = Field(min_length=1, max_length=128)
    attempt: int = Field(ge=1, strict=True)
    worker_id: str = Field(min_length=1, max_length=128)
    tenant_id: str = Field(min_length=1, max_length=256)
    cell_id: str = Field(min_length=1, max_length=256)
    actor_subject_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    completed_event_id: int = Field(ge=1, strict=True)
    completed_event_payload_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    selected_request_ref: ArtifactRef
    compiled_artifact_ref: ArtifactRef
    retention_rule_id: str = Field(min_length=1, max_length=128)
    retention_rule_version: str = Field(min_length=1, max_length=64)
    lesson_registry_root_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _require_selected_profiles(self) -> N4AdvisoryMemoryRetentionDeliveryV1:
        """Require full-profile refs for both selected source artifacts."""
        selected = self.selected_request_ref
        compiled = self.compiled_artifact_ref
        if (
            type(selected) is not ArtifactRef
            or selected.kind != "runtime.control_job_payload.natural_language_run"
            or selected.media_type != "application/json"
            or selected.manifest_profile_sha256 is None
            or type(compiled) is not ArtifactRef
            or compiled.kind != "runtime.compiled_recursive_generation_cycle"
            or compiled.media_type != "application/json"
            or compiled.manifest_profile_sha256 is None
        ):
            raise ValueError("n4_advisory_memory_delivery_selected_ref_invalid")
        return self


class CompiledRecursiveGenerationCycleRun(BaseModel):
    """Content-bound plain-language problem and its canonical recursive run."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    _authored_joint_requirement_basis: _AuthoredJointCandidateRequirements | None = PrivateAttr(
        default=None
    )
    _n4_advisory_memory_publication: _N4AdvisoryMemoryPublication | None = PrivateAttr(default=None)

    schema_version: Literal[
        "policyos.runtime.http.compiled_recursive_generation_cycle.v1",
        "policyos.runtime.http.compiled_recursive_generation_cycle.v2",
        "policyos.runtime.http.compiled_recursive_generation_cycle.v3",
        "policyos.runtime.http.compiled_recursive_generation_cycle.v4",
        "policyos.runtime.http.compiled_recursive_generation_cycle.v5",
        "policyos.runtime.http.compiled_recursive_generation_cycle.v6",
        "policyos.runtime.http.compiled_recursive_generation_cycle.v7",
    ] = COMPILED_RECURSIVE_GENERATION_CYCLE_SCHEMA_VERSION
    design_problem_ref: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    design_problem: DesignProblem
    cycle_substrate_context_ref: str | None = Field(
        default=None,
        pattern=r"^sha256:[0-9a-f]{64}$",
    )
    recursive_run: (
        RecursiveGenerationCycleRun
        | RecursiveGenerationCyclePartialRunV2
        | RecursiveGenerationCyclePartialRunV3
        | RecursiveGenerationCyclePartialRunV4
    )
    recursive_budget_resolution: RecursiveBudgetResolution | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    nl_preflight_cost_events: tuple[AgentPipelineCostEvent, ...] = Field(
        default=(),
        exclude_if=lambda rows: not rows,
    )
    n4_generation_cost_events: tuple[AgentPipelineCostEvent, ...] = Field(
        default=(),
        exclude_if=lambda rows: not rows,
    )
    n4_recursive_source_ref: ArtifactRef | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    n4_recursive_source_job_id: str | None = Field(
        default=None,
        min_length=1,
        exclude_if=lambda value: value is None,
    )
    n4_recursive_source_run_id: str | None = Field(
        default=None,
        min_length=1,
        exclude_if=lambda value: value is None,
    )
    n4_recursive_source_tenant_id: str | None = Field(
        default=None,
        min_length=1,
        exclude_if=lambda value: value is None,
    )
    n4_recursive_source_cell_id: str | None = Field(
        default=None,
        min_length=1,
        exclude_if=lambda value: value is None,
    )
    n4_recursive_source_context_job_ref: ArtifactRef | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    n4_recursive_source_profile_config_ref: str | None = Field(
        default=None,
        min_length=1,
        exclude_if=lambda value: value is None,
    )
    n4_recursive_source_profile_selection_ref: str | None = Field(
        default=None,
        pattern=r"^sha256:[0-9a-f]{64}$",
        exclude_if=lambda value: value is None,
    )
    n4_recursive_source_result_status: (
        Literal[
            "generated",
            "generation_unavailable",
            "preflight_rejected",
        ]
        | None
    ) = Field(default=None, exclude_if=lambda value: value is None)
    n4_credal_source_attempt_ref: ArtifactRef | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    n4_child_profile_status: Literal[
        "not_attempted",
        "resolved",
        "not_established",
    ] = Field(default="not_attempted", exclude_if=lambda value: value == "not_attempted")
    n4_child_profile_bindings: tuple[CompiledN4ChildProfileBinding, ...] = Field(
        default=(),
        exclude_if=lambda rows: not rows,
    )
    n4_child_profile_limitation_code: str | None = Field(
        default=None,
        min_length=1,
        exclude_if=lambda value: value is None,
    )
    generic_cycle_simulation_handoff: GenericCycleSimulationContextHandoffV1 | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    generic_n4_child_profile_status: Literal[
        "not_attempted",
        "resolved",
        "not_established",
    ] = Field(default="not_attempted", exclude_if=lambda value: value == "not_attempted")
    n4_child_profile_set_ref: ArtifactRef | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    generic_n4_child_profile_limitation_code: str | None = Field(
        default=None,
        min_length=1,
        exclude_if=lambda value: value is None,
    )
    open_world_risk_limitations: tuple[OpenWorldRiskPublicLimitation, ...] = Field(
        default=(),
        exclude_if=lambda rows: not rows,
    )
    content_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _verify_bindings(self) -> CompiledRecursiveGenerationCycleRun:
        if (
            self.schema_version
            == COMPILED_RECURSIVE_GENERATION_CYCLE_GENERIC_PROFILE_SCHEMA_VERSION
        ):
            from polisyos.runtime.quality.cycle_substrate import (
                cycle_job_design_problem_ref,
            )

            expected_problem_ref = cycle_job_design_problem_ref(self.design_problem)
        else:
            expected_problem_ref = gy_content_hash(self.design_problem.model_dump(mode="json"))
        if self.design_problem_ref != expected_problem_ref:
            raise ValueError("compiled_recursive_design_problem_hash_mismatch")
        if self.recursive_run.root_design_problem_ref != self.design_problem_ref:
            raise ValueError("compiled_recursive_run_problem_binding_mismatch")
        if (
            self.recursive_run.recursive_graph.schema_version
            == RECURSIVE_DESIGN_GRAPH_SCALE_SCHEMA_VERSION
        ):
            resolution = self.recursive_budget_resolution
            child_count = len(self.recursive_run.recursive_graph.node_refs) - 1
            if (
                resolution is None
                or self.generic_n4_child_profile_status != "resolved"
                or resolution.child_budget_profile != "n4-source-complete-child-set.v1"
                or resolution.requested_candidate_children != child_count
                or resolution.effective_candidate_children != child_count
                or resolution.recursive_budget.model_dump(mode="python")
                != self.recursive_run.recursive_budget.model_dump(mode="python")
                or resolution.effective_max_iterations
                != self.recursive_run.recursive_budget.max_cycles_per_leaf
            ):
                raise ValueError("compiled_recursive_expanded_graph_budget_binding_mismatch")
        producer_events = (
            *self.nl_preflight_cost_events,
            *self.n4_generation_cost_events,
        )
        event_ids = tuple(event.event_id for event in producer_events)
        if len(event_ids) != len(set(event_ids)):
            raise ValueError("compiled_recursive_preflight_cost_event_duplicate")
        has_producer_events = bool(producer_events)
        has_scoped_n4_source = self.n4_recursive_source_ref is not None
        source_scope = (
            self.n4_recursive_source_job_id,
            self.n4_recursive_source_run_id,
            self.n4_recursive_source_tenant_id,
            self.n4_recursive_source_cell_id,
            self.n4_recursive_source_context_job_ref,
            self.n4_recursive_source_profile_config_ref,
            self.n4_recursive_source_profile_selection_ref,
            self.n4_recursive_source_result_status,
        )
        if has_scoped_n4_source:
            if (
                any(value is None for value in source_scope)
                or self.n4_recursive_source_ref.kind != "runtime.generation_source_handoff"
                or self.n4_recursive_source_ref.media_type != "application/json"
                or self.n4_recursive_source_context_job_ref is None
                or self.n4_recursive_source_context_job_ref.kind
                != "runtime.quality.cycle_substrate_context_job"
                or self.n4_recursive_source_context_job_ref.media_type != "application/json"
            ):
                raise ValueError("compiled_recursive_n4_source_binding_invalid")
        elif any(value is not None for value in source_scope):
            raise ValueError("compiled_recursive_n4_source_scope_without_ref")
        if self.n4_child_profile_status == "resolved" and (
            not has_scoped_n4_source
            or self.n4_child_profile_limitation_code is not None
            or not self.n4_child_profile_bindings
        ):
            raise ValueError("compiled_recursive_child_profile_resolution_invalid")
        if self.n4_child_profile_status == "not_established" and (
            self.n4_child_profile_limitation_code is None or self.n4_child_profile_bindings
        ):
            raise ValueError("compiled_recursive_child_profile_limitation_missing")
        if self.n4_child_profile_status != "not_established" and (
            self.n4_child_profile_limitation_code is not None
        ):
            raise ValueError("compiled_recursive_child_profile_limitation_unexpected")
        has_generic_handoff = self.generic_cycle_simulation_handoff is not None
        has_generic_family = self.n4_child_profile_set_ref is not None
        has_credal_source_attempt = self.n4_credal_source_attempt_ref is not None
        if has_credal_source_attempt:
            from polisyos.runtime.quality.cycle_substrate import (
                cycle_job_profile_selection_ref,
            )

            if (
                self.generic_cycle_simulation_handoff is None
                or self.generic_cycle_simulation_handoff.profile.profile_selection_ref
                != cycle_job_profile_selection_ref(self.design_problem)
            ):
                raise ValueError("compiled_recursive_credal_source_attempt_root_profile_mismatch")
        if has_credal_source_attempt and (
            type(self.n4_credal_source_attempt_ref) is not ArtifactRef
            or self.n4_credal_source_attempt_ref.kind
            != "runtime.quality.candidate_credal_source_attempt"
            or self.n4_credal_source_attempt_ref.media_type != "application/json"
            or not has_generic_handoff
            or not has_scoped_n4_source
            or self.n4_recursive_source_result_status
            not in {"generation_unavailable", "preflight_rejected"}
            or self.generic_n4_child_profile_status != "not_established"
            or self.generic_n4_child_profile_limitation_code is None
            or self.n4_recursive_source_job_id != self.generic_cycle_simulation_handoff.job_id
            or self.n4_recursive_source_run_id != self.generic_cycle_simulation_handoff.run_id
            or self.n4_recursive_source_tenant_id != self.generic_cycle_simulation_handoff.tenant_id
            or self.n4_recursive_source_cell_id != self.generic_cycle_simulation_handoff.cell_id
            or self.n4_recursive_source_context_job_ref
            != self.generic_cycle_simulation_handoff.context_job_ref
            or self.n4_recursive_source_profile_config_ref
            != self.generic_cycle_simulation_handoff.profile.profile_id
            or self.n4_recursive_source_profile_selection_ref
            != self.generic_cycle_simulation_handoff.profile.profile_selection_ref
            or self.generic_cycle_simulation_handoff.profile.profile_selection_kind != "problem"
        ):
            raise ValueError("compiled_recursive_credal_source_attempt_binding_invalid")
        if (
            "n4_credal_source_attempt_ref" in self.model_fields_set
            and self.schema_version
            != COMPILED_RECURSIVE_GENERATION_CYCLE_CREDAL_SOURCE_ATTEMPT_SCHEMA_VERSION
        ):
            raise ValueError("compiled_recursive_credal_source_attempt_requires_v6")
        if self.generic_n4_child_profile_status == "resolved":
            handoff = self.generic_cycle_simulation_handoff
            family_ref = self.n4_child_profile_set_ref
            if (
                not has_scoped_n4_source
                or handoff is None
                or family_ref is None
                or self.generic_n4_child_profile_limitation_code is not None
                or family_ref.kind != "runtime.quality.recursive_n4_child_profile_set"
                or family_ref.media_type != "application/json"
                or (
                    handoff.job_id,
                    handoff.run_id,
                    handoff.tenant_id,
                    handoff.cell_id,
                )
                != (
                    self.n4_recursive_source_job_id,
                    self.n4_recursive_source_run_id,
                    self.n4_recursive_source_tenant_id,
                    self.n4_recursive_source_cell_id,
                )
                or handoff.context_job_ref != self.n4_recursive_source_context_job_ref
            ):
                raise ValueError("compiled_recursive_generic_child_profile_resolution_invalid")
        elif self.generic_n4_child_profile_status == "not_established":
            if self.generic_n4_child_profile_limitation_code is None or has_generic_family:
                raise ValueError("compiled_recursive_generic_child_profile_limitation_missing")
        elif self.generic_n4_child_profile_limitation_code is not None or has_generic_family:
            raise ValueError("compiled_recursive_generic_child_profile_projection_unexpected")
        if has_generic_handoff and self.generic_n4_child_profile_status == "not_attempted":
            raise ValueError("compiled_recursive_generic_handoff_without_attempt")
        if self.n4_child_profile_status != "not_attempted" and has_generic_handoff:
            raise ValueError("compiled_recursive_candidate_and_generic_child_profile_conflict")
        has_generic_projection = (
            has_generic_handoff
            or has_generic_family
            or (self.generic_n4_child_profile_status != "not_attempted")
            or self.generic_n4_child_profile_limitation_code is not None
            or has_credal_source_attempt
        )
        child_nodes = tuple(row.node_ref for row in self.n4_child_profile_bindings)
        if len(child_nodes) != len(set(child_nodes)):
            raise ValueError("compiled_recursive_child_profile_binding_duplicate")
        if any(
            row.handoff.job_id != self.n4_recursive_source_job_id
            or row.handoff.run_id != self.n4_recursive_source_run_id
            or row.handoff.tenant_id != self.n4_recursive_source_tenant_id
            or row.handoff.cell_id != self.n4_recursive_source_cell_id
            or row.handoff.profile.profile_selection_ref
            == self.n4_recursive_source_profile_selection_ref
            for row in self.n4_child_profile_bindings
        ):
            raise ValueError("compiled_recursive_child_profile_source_scope_mismatch")
        has_n4_projection = self.n4_child_profile_status != "not_attempted" or bool(
            self.n4_child_profile_bindings
        )
        if has_generic_projection:
            expected_schema_version = (
                COMPILED_RECURSIVE_GENERATION_CYCLE_CREDAL_SOURCE_ATTEMPT_SCHEMA_VERSION
                if has_credal_source_attempt
                else COMPILED_RECURSIVE_GENERATION_CYCLE_GENERIC_PROFILE_SCHEMA_VERSION
            )
        elif has_producer_events or has_scoped_n4_source or has_n4_projection:
            expected_schema_version = COMPILED_RECURSIVE_GENERATION_CYCLE_COST_SCHEMA_VERSION
        elif isinstance(self.recursive_run, RecursiveGenerationCyclePartialRunV2):
            expected_schema_version = COMPILED_RECURSIVE_GENERATION_CYCLE_PARTIAL_SCHEMA_VERSION
        elif isinstance(self.recursive_run, RecursiveGenerationCyclePartialRunV3):
            expected_schema_version = (
                COMPILED_RECURSIVE_GENERATION_CYCLE_FAILED_PARTIAL_SCHEMA_VERSION
            )
        elif isinstance(self.recursive_run, RecursiveGenerationCyclePartialRunV4):
            expected_schema_version = (
                COMPILED_RECURSIVE_GENERATION_CYCLE_CAPACITY_PARTIAL_SCHEMA_VERSION
            )
        else:
            expected_schema_version = COMPILED_RECURSIVE_GENERATION_CYCLE_SCHEMA_VERSION
        if self.schema_version != expected_schema_version:
            raise ValueError("compiled_recursive_generation_cycle_schema_run_mismatch")
        if self.schema_version == COMPILED_RECURSIVE_GENERATION_CYCLE_COST_SCHEMA_VERSION and not (
            has_producer_events or has_scoped_n4_source or has_n4_projection
        ):
            raise ValueError("compiled_recursive_v4_payload_extension_missing")
        if has_credal_source_attempt:
            if (
                self.schema_version
                != COMPILED_RECURSIVE_GENERATION_CYCLE_CREDAL_SOURCE_ATTEMPT_SCHEMA_VERSION
            ):
                raise ValueError("compiled_recursive_v6_payload_extension_mismatch")
        elif (
            self.schema_version
            == COMPILED_RECURSIVE_GENERATION_CYCLE_GENERIC_PROFILE_SCHEMA_VERSION
        ) != has_generic_projection:
            raise ValueError("compiled_recursive_v5_payload_extension_mismatch")
        if (
            isinstance(
                self.recursive_run,
                (
                    RecursiveGenerationCyclePartialRunV2,
                    RecursiveGenerationCyclePartialRunV3,
                    RecursiveGenerationCyclePartialRunV4,
                ),
            )
            and self.open_world_risk_limitations
        ):
            raise ValueError("compiled_recursive_partial_open_world_projection_forbidden")
        payload = gy_artifact_self_identity_projection(self)
        recursive_run = dict(payload["recursive_run"])
        recursive_run.pop("leaf_nodes", None)
        payload["recursive_run"] = recursive_run
        if self.content_hash != gy_content_hash(payload):
            raise ValueError("compiled_recursive_generation_cycle_hash_mismatch")
        return self


@dataclass(frozen=True, slots=True)
class ProgramCompositionReviewExecution:
    """Stop before atom generation until program membership is resolved."""

    design_problem: DesignProblem
    nl_preflight_cost_events: tuple[AgentPipelineCostEvent, ...]


@dataclass(frozen=True, slots=True)
class N4CandidateProposalExecution:
    """Proposal-only N4 result stopped before recursive execution when scope is unknown."""

    design_problem: DesignProblem
    proposal: N4CandidateProposalSource | DesignGenerationOrganRun
    target_world_scope_profile_id: str | None = None
    target_world_scope_status: Literal["not_established"] = "not_established"
    target_world_scope_profile_status: Literal[
        "profile_not_requested",
        "profile_admission_missing",
        "profile_refresh_unavailable",
    ] = "profile_not_requested"
    target_world_scope_profile_limitation_code: str | None = None
    target_world_model_record_ref: str | None = None
    nl_preflight_cost_events: tuple[AgentPipelineCostEvent, ...] = ()
    n4_generation_cost_events: tuple[AgentPipelineCostEvent, ...] = ()


@dataclass(frozen=True, slots=True)
class N4CandidateScenarioProposalOnlyExecution:
    """Ephemeral HTTP outcome for one persisted profile-limited N4 proposal."""

    design_problem: DesignProblem
    source_ref: artifacts.ArtifactRef | None
    limitation_code: str


class _CandidateN5Composition(BaseModel):
    """The selected single-root candidate composition at an N5 pause."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    graph: RecursiveDesignGraph
    budget: RecursiveCycleBudget
    budget_state: BudgetState
    budget_resolution: RecursiveBudgetResolution | None
    cycle_substrate_context_ref: str
    nl_preflight_cost_events: tuple[AgentPipelineCostEvent, ...]
    n4_generation_cost_events: tuple[AgentPipelineCostEvent, ...]
    planning_n4_source_ref: ArtifactRef | None
    child_profile_limitation_code: str | None


class _NLCandidateN5PauseCallback(Protocol):
    """Receive a verified numerical cut and its owning HTTP composition."""

    def __call__(self, cut: _CandidateN5Cut, composition: _CandidateN5Composition, /) -> None: ...


@dataclass(frozen=True, slots=True)
class _NLCandidateN5Resume:
    """A selected historical N5 basis for continuing the candidate value stage."""

    composition: _CandidateN5Composition
    replay: _ConfiguredCandidateN5Replay
    planning_source: GenerationSourceHandoff | None


async def _resume_configured_candidate_composition(
    resume: _NLCandidateN5Resume,
    *,
    controller: RecursiveGenerationCycleController,
    handoff: CandidateSimulationContextHandoff,
    currentness: Callable[[], bool],
    leaf_context_owner: RecursiveLeafContextOwner,
) -> CompiledRecursiveGenerationCycleRun:
    composition, replay = resume.composition, resume.replay
    problem = replay.source.problem
    problem_ref = gy_content_hash(problem.model_dump(mode="json"))
    root = f"design-problem://{problem_ref.removeprefix('sha256:')}"
    if (
        composition.graph.node_refs != [root]
        or composition.graph.root_design_ref != root
        or handoff.context.content_hash != composition.cycle_substrate_context_ref
        or handoff.context_job_ref != replay.simulation.candidate_simulation_context_job_ref
        or handoff.profile_config_ref != replay.simulation.candidate_simulation_profile_config_ref
        or problem.candidate_acquisition_intents is not None
        or not currentness()
    ):
        raise DesignProblemAuthorityError("candidate_n5_resume_composition_changed")
    recursive_run = await controller.run(
        composition.graph,
        problems_by_node={root: problem},
        budget_state=composition.budget_state.model_copy(deep=True),
        recursive_budget=composition.budget,
        candidate_n5_replay=replay,
        cycle_substrate_contexts_by_node={root: handoff.context},
        candidate_simulation_handoffs_by_node={root: handoff},
        candidate_simulation_currentness_resolvers_by_node={root: currentness},
        execution_intents_by_node={root: "simulate_only"},
        leaf_context_owner=leaf_context_owner,
    )
    if type(recursive_run) is not RecursiveGenerationCycleRun:
        raise DesignProblemAuthorityError("candidate_n5_resume_result_unavailable")
    payload: dict[str, object] = {
        "schema_version": (
            COMPILED_RECURSIVE_GENERATION_CYCLE_COST_SCHEMA_VERSION
            if (
                composition.nl_preflight_cost_events
                or composition.n4_generation_cost_events
                or composition.planning_n4_source_ref is not None
                or composition.child_profile_limitation_code is not None
            )
            else COMPILED_RECURSIVE_GENERATION_CYCLE_SCHEMA_VERSION
        ),
        "design_problem_ref": problem_ref,
        "design_problem": problem.model_dump(mode="json"),
        "cycle_substrate_context_ref": composition.cycle_substrate_context_ref,
        "recursive_run": recursive_run.model_dump(mode="json", exclude={"leaf_nodes"}),
    }
    for key, values in (
        ("nl_preflight_cost_events", composition.nl_preflight_cost_events),
        ("n4_generation_cost_events", composition.n4_generation_cost_events),
    ):
        if values:
            payload[key] = [value.model_dump(mode="json") for value in values]
    if composition.budget_resolution is not None:
        payload["recursive_budget_resolution"] = composition.budget_resolution.model_dump(
            mode="json"
        )
    if composition.child_profile_limitation_code is not None:
        payload["n4_child_profile_status"] = "not_established"
        payload["n4_child_profile_limitation_code"] = composition.child_profile_limitation_code
    if composition.planning_n4_source_ref is not None:
        if resume.planning_source is None:
            raise DesignProblemAuthorityError("candidate_n5_resume_planning_source_unavailable")
        payload.update(
            n4_recursive_source_ref=composition.planning_n4_source_ref.model_dump(mode="json"),
            n4_recursive_source_job_id=handoff.job_id,
            n4_recursive_source_run_id=handoff.run_id,
            n4_recursive_source_tenant_id=handoff.tenant_id,
            n4_recursive_source_cell_id=handoff.cell_id,
            n4_recursive_source_context_job_ref=handoff.context_job_ref.model_dump(mode="json"),
            n4_recursive_source_profile_config_ref=handoff.profile_config_ref,
            n4_recursive_source_profile_selection_ref=handoff.profile.profile_selection_ref,
            n4_recursive_source_result_status=resume.planning_source.generation_result.status,
        )
    return CompiledRecursiveGenerationCycleRun.model_validate(
        {**payload, "recursive_run": recursive_run, "content_hash": gy_content_hash(payload)}
    )


def _parent_joint_simulation_requests_by_node(
    root_ref: str,
    root_problem: DesignProblem,
) -> dict[str, JointSimulationRequest]:
    """Read only an explicitly supplied, typed root N5 request candidate."""

    if "joint_simulation_request" not in root_problem.runtime_hints:
        return {}
    from polisyos.runtime.quality.joint_simulation_horizon import JointSimulationRequest

    try:
        request = JointSimulationRequest.model_validate(
            root_problem.runtime_hints["joint_simulation_request"]
        )
    except (TypeError, ValueError) as exc:
        raise DesignProblemAuthorityError(
            "recursive_parent_n5_request_invalid",
            str(exc),
        ) from exc
    return {root_ref: request}


def _compile_parent_joint_n4_atom_members(
    *,
    problem: DesignProblem,
    source_result: object,
    child_problems: Sequence[object],
    model_id: str,
    world_model_record_ref: str,
) -> tuple[object, ...]:
    """Select parent-frame atoms only from the exact N4 source groups.

    This compiler does not choose among multiple proposals in one semantic
    child group. A source group contributes a parent N5 member only when it has
    exactly one producer-owned atom; downstream child-frame refinement remains
    a separate, unresolved scope question.
    """

    from polisyos.runtime.quality.design_generation import (
        GenerationUnderAResult,
        N4CandidateChildProblem,
        ShadowGeneratedCandidate,
    )
    from polisyos.runtime.quality.intervention_atom_binding import (
        InterventionAtomBinding,
    )

    if type(problem) is not DesignProblem or type(source_result) is not GenerationUnderAResult:
        raise DesignProblemAuthorityError("recursive_parent_n5_source_untyped")
    normalized_problem = DesignProblem.model_validate(problem.model_dump(mode="python"))
    normalized_source = GenerationUnderAResult.model_validate(
        source_result.model_dump(mode="python")
    )
    problem_ref = gy_content_hash(normalized_problem.model_dump(mode="json"))
    source_ref = gy_content_hash(normalized_source.model_dump(mode="json"))
    if (
        normalized_source.design_problem_ref != problem_ref
        or normalized_source.model_id != model_id
        or normalized_source.status != "generated"
        or not normalized_source.candidates
    ):
        raise DesignProblemAuthorityError("recursive_parent_n5_source_binding_not_established")
    if len(child_problems) < 2 or any(
        type(child) is not N4CandidateChildProblem for child in child_problems
    ):
        raise DesignProblemAuthorityError("recursive_parent_n5_child_denominator_not_established")

    candidates_by_hash: dict[str, list[ShadowGeneratedCandidate]] = {}
    for candidate in normalized_source.candidates:
        if type(candidate) is not ShadowGeneratedCandidate:
            raise DesignProblemAuthorityError("recursive_parent_n5_source_candidate_untyped")
        candidates_by_hash.setdefault(candidate.atom.content_hash, []).append(candidate)
    if any(len(rows) != 1 for rows in candidates_by_hash.values()):
        raise DesignProblemAuthorityError("recursive_parent_n5_source_candidate_duplicate")

    selected: list[InterventionAtomBinding] = []
    selected_hashes: set[str] = set()
    outcome = normalized_problem.outcome_of_interest.target_variable
    for child in child_problems:
        child_source = child.problem.runtime_hints.get("n4_candidate_child_source")
        if (
            child.source_result_ref != source_ref
            or not isinstance(child_source, Mapping)
            or child_source.get("parent_design_problem_ref") != problem_ref
            or child_source.get("source_result_ref") != source_ref
        ):
            raise DesignProblemAuthorityError(
                "recursive_parent_n5_child_source_binding_not_established"
            )
        atom_refs = tuple(child.source_atom_refs)
        if len(atom_refs) != 1 or len(set(atom_refs)) != 1:
            raise DesignProblemAuthorityError(
                "recursive_parent_n5_source_member_selection_not_established"
            )
        source_atom_ref = atom_refs[0]
        source_candidates = candidates_by_hash.get(source_atom_ref, ())
        if len(source_candidates) != 1:
            raise DesignProblemAuthorityError("recursive_parent_n5_source_member_not_established")
        candidate = source_candidates[0]
        atom = candidate.atom
        estimand = atom.intended_downstream_estimand
        if (
            candidate.provenance.model_id != model_id
            or candidate.provenance.content_hash != atom.content_hash
            or type(atom) is not InterventionAtomBinding
            or atom.status != "candidate_unverified"
            or atom.problem_frame_ref != problem_ref
            or atom.world_model_record_ref != world_model_record_ref
            or estimand.outcome_variables != (outcome,)
            or estimand.target_population != normalized_problem.jurisdiction_time.region
            or (
                estimand.metric_id is not None
                and estimand.metric_id != normalized_problem.outcome_of_interest.metric_id
            )
        ):
            raise DesignProblemAuthorityError(
                "recursive_parent_n5_source_atom_binding_not_established"
            )
        if atom.content_hash in selected_hashes:
            raise DesignProblemAuthorityError("recursive_parent_n5_source_member_duplicate")
        selected_hashes.add(atom.content_hash)
        selected.append(atom)

    if selected_hashes != set(candidates_by_hash):
        raise DesignProblemAuthorityError("recursive_parent_n5_source_member_denominator_mismatch")
    return tuple(selected)


def _build_parent_joint_candidate_request(
    *,
    candidate_intent: Literal["n4_unique_parent_source_members.v1", "authored_joint_components.v1"]
    | None,
    problem: DesignProblem,
    source_result: object,
    source_ref: ArtifactRef,
    child_problems: Sequence[object],
    child_node_refs: Sequence[str],
    model_id: str,
    handoff: GenericCycleSimulationContextHandoffV1,
    admission_owner: GenericCycleSimulationAdmissionOwner,
    source_repository: GenerationSourceRepository | None = None,
    verified_nl_job_scope: VerifiedNLJobScope | None = None,
    request_payload_ref: ArtifactRef | None = None,
) -> tuple[
    ParentJointCandidateSelectionV2
    | ParentJointCandidateSelectionV3
    | ParentJointCandidateSelectionV4,
    JointSimulationRequest,
]:
    """Build an explicitly requested all-member hypothetical N5 diagnostic.

    The profile supplies every simulation axis. The selected atoms and child
    denominator are re-derived from the source artifact; this function accepts
    no caller- or model-authored request axes. The result is not an N4-authored
    compound design: source candidates remain alternatives, and composition
    and child-to-parent refinement stay not established.
    """

    if candidate_intent not in (
        "n4_unique_parent_source_members.v1",
        "authored_joint_components.v1",
    ):
        raise DesignProblemAuthorityError("recursive_parent_joint_candidate_intent_not_established")

    from polisyos.runtime.quality.cycle_substrate import cycle_job_design_problem_ref
    from polisyos.runtime.quality.design_generation import GenerationUnderAResult
    from polisyos.runtime.quality.generation_cycle import JointSimulationPort
    from polisyos.runtime.quality.joint_simulation_horizon import (
        JointSimulationRequest,
    )
    from polisyos.runtime.quality.recursive_generation_cycle import (
        ParentJointCandidateSelectionV2,
        ParentJointCandidateSelectionV3,
        ParentJointCandidateSelectionV4,
        ParentJointCandidateSourceMember,
    )

    if (
        type(source_result) is not GenerationUnderAResult
        or type(source_ref) is not ArtifactRef
        or type(handoff) is not GenericCycleSimulationContextHandoffV1
        or type(admission_owner) is not GenericCycleSimulationAdmissionOwner
        or handoff.profile.profile_selection_kind != "problem"
    ):
        raise DesignProblemAuthorityError("recursive_parent_joint_candidate_owner_untyped")
    parent_ref = cycle_job_design_problem_ref(problem)
    raw_parent_ref = gy_content_hash(problem.model_dump(mode="json"))
    world_record = handoff.profile.context_inputs.world_model_record
    if (
        source_result.design_problem_ref != raw_parent_ref
        or parent_ref != raw_parent_ref
        or handoff.context.design_problem_ref != parent_ref
        or len(child_problems) != len(child_node_refs)
        or len(child_problems) < 2
    ):
        raise DesignProblemAuthorityError(
            "recursive_parent_joint_candidate_parent_frame_not_established"
        )

    atoms = _compile_parent_joint_n4_atom_members(
        problem=problem,
        source_result=source_result,
        child_problems=child_problems,
        model_id=model_id,
        world_model_record_ref=world_record.world_model_record_id,
    )
    candidates_by_hash = {
        candidate.atom.content_hash: candidate for candidate in source_result.candidates
    }
    members = []
    for child, child_node_ref, atom in zip(
        child_problems,
        child_node_refs,
        atoms,
        strict=True,
    ):
        source_candidates = [
            candidate
            for candidate in source_result.candidates
            if candidate.atom.content_hash in child.source_atom_refs
        ]
        if (
            len(source_candidates) != 1
            or source_candidates[0].atom != atom
            or child.source_atom_refs != (atom.content_hash,)
            or atom.problem_frame_ref != parent_ref
        ):
            raise DesignProblemAuthorityError(
                "recursive_parent_joint_candidate_source_member_not_established"
            )
        candidate = source_candidates[0]
        members.append(
            ParentJointCandidateSourceMember(
                child_node_ref=child_node_ref,
                child_design_problem_ref=cycle_job_design_problem_ref(child.problem),
                semantic_ref=child.semantic_ref,
                source_candidate_id=candidate.candidate_id,
                source_candidate_content_hash=gy_content_hash(candidate.model_dump(mode="json")),
                source_atom_id=atom.atom_id,
                source_atom_content_hash=atom.content_hash,
                parent_problem_frame_ref=atom.problem_frame_ref,
            )
        )
    if set(candidates_by_hash) != {atom.content_hash for atom in atoms}:
        raise DesignProblemAuthorityError(
            "recursive_parent_joint_candidate_source_denominator_mismatch"
        )

    outcome = problem.outcome_of_interest.target_variable
    profile = handoff.profile
    if (
        profile.n5.resource != "ncm_parallel_worlds"
        or outcome not in profile.n5.baseline_state
        or profile.context_inputs.world_model_record.content_hash != world_record.content_hash
    ):
        raise DesignProblemAuthorityError(
            "recursive_parent_joint_candidate_profile_axes_not_established"
        )
    authored = candidate_intent == "authored_joint_components.v1"
    materializations = ()
    if authored:
        from polisyos.runtime.http.services.control.temporal_scope import (
            read_authored_joint_request_payload,
        )
        from polisyos.runtime.quality.cycle_substrate import VerifiedNLJobScope

        if (
            type(verified_nl_job_scope) is not VerifiedNLJobScope
            or not verified_nl_job_scope._was_issued_by_verified_nl_execution_owner
            or type(request_payload_ref) is not ArtifactRef
            or source_repository is None
        ):
            raise DesignProblemAuthorityError("recursive_authored_joint_request_owner_missing")
        original = read_authored_joint_request_payload(
            store=admission_owner.store,
            request_payload_ref=request_payload_ref,
            expected_job_id=handoff.job_id,
            expected_run_id=handoff.run_id,
            expected_tenant_id=handoff.tenant_id,
            expected_cell_id=handoff.cell_id,
            expected_intent_digest=verified_nl_job_scope.intent_digest,
        )
        if original["request"] != problem.nl_provenance.raw_request:
            raise DesignProblemAuthorityError("recursive_authored_joint_question_mismatch")
    from polisyos.runtime.quality.generic_simulation_admission import (
        GenericCycleN5RequestProfileV3,
    )

    if authored or isinstance(profile.n5, GenericCycleN5RequestProfileV3):
        materializations = admission_owner.materialize_source_atoms(
            handoff=handoff,
            source_ref=source_ref,
            source_run_id=handoff.run_id,
            candidate_ids=tuple(member.source_candidate_id for member in members),
        )
        if tuple(item.original_atom_hash for item in materializations) != tuple(
            member.source_atom_content_hash for member in members
        ):
            raise DesignProblemAuthorityError("recursive_authored_joint_original_atom_mismatch")
        atoms = tuple(item.derived_n5_atom for item in materializations)
    variable_map = JointSimulationPort._joint_simulation_variable_map(
        atoms=atoms, outcome=outcome, raw_hint=None
    )
    plans = admission_owner.build_engine_plans(
        profile=profile, world_record=world_record, outcome=outcome, variable_map=variable_map
    )
    request_fields = {
        "world_model_record_ref": world_record.world_model_record_id,
        "world_model_record": world_record,
        "intervention_atoms": atoms,
        "selected_outcomes": (outcome,),
        "horizon": profile.n5.horizon,
        "engine_plan": plans,
        "baseline_state": dict(profile.n5.baseline_state),
        "evidence_state": (
            dict(profile.n5.evidence_state) if profile.n5.evidence_state is not None else None
        ),
        "comparator_refs": profile.n5.comparator_refs,
        "comparator_profile": (
            profile.n5.comparator_profile.model_copy(deep=True)
            if profile.n5.comparator_profile is not None
            else None
        ),
        "budget_ref": profile.n5.budget_ref,
        "seed": profile.n5.seed,
        "replications": profile.n5.replications,
    }
    if not authored:
        request_fields.update(
            candidate_intent=candidate_intent,
            member_basis="hypothetical_all_unique_n4_source_members",
            source_candidate_relationship="alternatives",
            composition_status="not_established",
            composition_limitation_code=(
                "n4_source_candidates_are_alternatives_not_authored_compound_design"
            ),
            child_to_parent_refinement_status="not_established",
            child_to_parent_refinement_limitation_code=(
                "child_to_parent_refinement_rule_not_established"
            ),
        )
    request = JointSimulationRequest(**request_fields)
    if request.coupling_graph is not None:
        raise DesignProblemAuthorityError(
            "recursive_parent_joint_candidate_cannot_supply_coupling_graph"
        )

    selection_fields = {
        "candidate_intent": candidate_intent,
        "selection_rule": "hypothetical_all_unique_n4_source_members.v2",
        "member_basis": "hypothetical_all_unique_n4_source_members",
        "source_candidate_relationship": "alternatives",
        "composition_status": "not_established",
        "composition_limitation_code": (
            "n4_source_candidates_are_alternatives_not_authored_compound_design"
        ),
        "child_to_parent_refinement_status": "not_established",
        "child_to_parent_refinement_limitation_code": (
            "child_to_parent_refinement_rule_not_established"
        ),
        "joint_simulation_request_content_hash": gy_content_hash(request.model_dump(mode="json")),
        "parent_design_problem_ref": parent_ref,
        "n4_source_ref": source_ref,
        "n4_source_result_content_hash": gy_content_hash(source_result.model_dump(mode="json")),
        "context_job_ref": handoff.context_job_ref,
        "profile_ref": handoff.profile_ref,
        "profile_selection_ref": profile.profile_selection_ref,
        "world_model_record_ref": world_record.world_model_record_id,
        "world_model_record_content_hash": world_record.content_hash,
        "outcome_variable": outcome,
        "child_node_refs": tuple(child_node_refs),
        "members": tuple(members),
    }
    selection_type = ParentJointCandidateSelectionV2
    if materializations and not authored:
        selection_fields["component_materializations"] = materializations
        selection_type = ParentJointCandidateSelectionV4
    if authored:
        from polisyos.runtime.quality.recursive_generation_cycle import (
            persist_authored_joint_components,
        )

        relation, relation_ref = persist_authored_joint_components(
            source_ref=source_ref,
            source_run_id=handoff.run_id,
            source_repository=source_repository,
            parent_handoff=handoff,
            admission_owner=admission_owner,
            verified_nl_job_scope=verified_nl_job_scope,
            request_payload_ref=request_payload_ref,
            members=tuple(members),
            component_materializations=materializations,
            request=request,
            store=admission_owner.store,
        )
        for name in (
            "member_basis",
            "composition_limitation_code",
            "source_candidate_relationship",
        ):
            selection_fields.pop(name, None)
        selection_fields.update(
            selection_rule="authored_joint_components.v1",
            source_candidate_relationship="alternatives",
            selected_member_relationship="joint_components",
            composition_status="authored_candidate",
            request_payload_ref=request_payload_ref,
            relation_ref=relation_ref,
            relation_content_hash=relation.content_hash,
            derived_atom_ids=tuple(atom.atom_id for atom in atoms),
            derived_atom_content_hashes=tuple(atom.content_hash for atom in atoms),
        )
        selection_type = ParentJointCandidateSelectionV3
    provisional = selection_type.model_construct(
        **selection_fields,
        content_hash="sha256:" + "0" * 64,
    )
    selection_payload = provisional.model_dump(mode="json", exclude={"content_hash"})
    selection = selection_type.model_validate(
        {
            **selection_payload,
            "content_hash": gy_content_hash(selection_payload),
        }
    )
    expected_atom_ids = (
        selection.derived_atom_ids
        if authored
        else tuple(item.derived_n5_atom.atom_id for item in materializations)
        if materializations
        else tuple(member.source_atom_id for member in selection.members)
    )
    expected_atom_hashes = (
        selection.derived_atom_content_hashes
        if authored
        else tuple(item.derived_n5_atom.content_hash for item in materializations)
        if materializations
        else tuple(member.source_atom_content_hash for member in selection.members)
    )
    if expected_atom_ids != tuple(
        atom.atom_id for atom in request.intervention_atoms
    ) or expected_atom_hashes != tuple(atom.content_hash for atom in request.intervention_atoms):
        raise DesignProblemAuthorityError(
            "recursive_parent_joint_candidate_request_member_mismatch"
        )
    return selection, request


def _persist_authored_joint_candidate_requirements(
    *,
    selection: ParentJointCandidateSelectionV3,
    request: JointSimulationRequest,
    handoff: GenericCycleSimulationContextHandoffV1,
    admission_owner: GenericCycleSimulationAdmissionOwner,
    source_repository: GenerationSourceRepository,
    capability_resolver: CapabilityResolverPort | None,
    repo_root: Path | None,
) -> _AuthoredJointCandidateRequirements:
    """Compile only the verified parent members before handing off to the leaves."""
    from polisyos.data_requirement import (
        DataRequirementCompilationReport,
        DataRequirementCompiler,
        PolicyGrammarConceptSpineRefs,
        PolicyGrammarIntent,
        UniversalAuthorityProfile,
    )
    from polisyos.ir.governance import PolicyLayerLevel
    from polisyos.runtime.quality import RequirementToCapabilityResolver
    from polisyos.runtime.quality.acquisition_planner import (
        AuthoredJointRequirementReportSource,
        persist_and_verify_data_requirement_compilation_report,
    )
    from polisyos.runtime.quality.recursive_generation_cycle import load_authored_joint_components

    store = admission_owner.store
    relation = load_authored_joint_components(
        store=store,
        relation_ref=selection.relation_ref,
        source_repository=source_repository,
        parent_handoff=handoff,
        admission_owner=admission_owner,
        request=request,
        selection=selection,
    )
    source = source_repository.load(
        relation.n4_source_ref,
        run_id=relation.source_run_id,
        expected_run_id=relation.run_id,
        expected_job_id=relation.job_id,
        expected_tenant_id=relation.tenant_id,
        expected_cell_id=relation.cell_id,
        context_job_ref=relation.context_job_ref,
        profile_ref=relation.profile_ref,
        n4_child_profile_family_ref=handoff.n4_child_profile_family_ref,
    )
    if source.trinity_bundle is None or source.content_hash != relation.n4_source_content_hash:
        raise DesignProblemAuthorityError("authored_joint_requirement_source_mismatch")
    candidate_interventions = {
        candidate.candidate_id: candidate.intervention_id for candidate in source.candidate_sources
    }
    policy = source.trinity_bundle.policy_spec
    interventions_by_id = {item.intervention_id: item for item in policy.interventions}
    interventions = [
        interventions_by_id[candidate_interventions[member.source_candidate_id]]
        for member in relation.members
    ]
    selected_ids = {item.intervention_id for item in interventions}
    if len(selected_ids) != len(relation.members):
        raise DesignProblemAuthorityError("authored_joint_requirement_member_identity_mismatch")
    selected_bindings = [
        binding
        for binding in policy.mechanism_bindings
        if selected_ids.issuperset(binding.intervention_ids)
    ]
    has_split_mechanism = any(
        selected_ids.intersection(binding.intervention_ids)
        and not selected_ids.issuperset(binding.intervention_ids)
        for binding in policy.mechanism_bindings
    )
    design = policy.mechanism_design
    design_is_bound = design is None or set(design.mechanism_ids).issubset(
        binding.mechanism_id for binding in selected_bindings
    )
    selected_policy = policy.model_copy(
        update={
            "interventions": interventions,
            "parameters": [
                param for param in policy.parameters if param.intervention_id in selected_ids
            ],
            "mechanism_bindings": selected_bindings,
            "mechanism_design": design if design_is_bound else None,
        }
    )

    problem = source.problem
    if capability_resolver is None:
        with suppress(OSError, TypeError, ValueError):
            capability_resolver = RequirementToCapabilityResolver.governed_fixture(repo_root)
    compiler = DataRequirementCompiler(capability_resolver=capability_resolver)
    authority = UniversalAuthorityProfile(
        profile_id="authored_joint_compilation",
        authority_type=PolicyLayerLevel.ORGANIZATIONAL,
        source_classification="mixed",
        may_not_use_for=(
            "legal_authority",
            "data_authority",
            "method_authority",
            "closeout_authority",
            "publication_authority",
        ),
    )
    concept_refs = PolicyGrammarConceptSpineRefs(
        concept_spine_ref=str(relation.n4_source_ref.artifact_id),
        jurisdiction_spine_ref=str(relation.context_job_ref.artifact_id),
        canonical_concept_refs=(str(selection.relation_ref.artifact_id),),
    )
    basis = compiler.compile_obligation_basis(
        intent=PolicyGrammarIntent.from_problem_policy(
            intent_id=problem.design_problem_id,
            problem_frame=source.trinity_bundle.problem_frame,
            policy_spec=selected_policy,
        ),
        authority_profile=authority,
        concept_spine_refs=concept_refs,
        run_id=relation.run_id,
        generated_at=store.get_manifest(selection.relation_ref).created_at,
        intent_text=problem.problem_statement,
    )
    scope_declared = all(
        item.target_population_type and item.target_region_ids and item.identification_mode
        for item in interventions
    )
    context_is_bound = design_is_bound and not has_split_mechanism
    facets: tuple[Mapping[str, object], ...] = ()
    graph = None
    if (
        scope_declared
        and context_is_bound
        and basis.facets is not None
        and basis.obligation_graph is not None
    ):
        facets, graph = basis.facets, basis.obligation_graph
    # The authored parent only proposes obligations. The data compiler retains
    # their constructs without creating claims or treating them as requirements.
    report = compiler.compile_for_claim_ledger(
        run_id=relation.run_id,
        scenario_id=problem.design_problem_id,
        claim_ledger={"claims": ()},
        facet_snapshots=facets,
        obligation_graph=graph,
    )
    authored_report = DataRequirementCompilationReport.model_validate(
        {
            **report.model_dump(mode="python"),
            "authority_boundary": {
                "authoritative_for": ["component_requirement_compilation"],
                "may_not_use_for": [
                    *report.authority_boundary["may_not_use_for"],
                    "acquisition_dispatch",
                ],
            },
            "metadata": {
                **report.metadata,
                "authority_purpose": "candidate_only",
                "authored_joint_relation_ref": selection.relation_ref.model_dump(mode="json"),
                "policy_design_case": basis.case.model_dump(mode="json")
                if context_is_bound
                else None,
                **(
                    {
                        "candidate_obligation_frontier": [
                            bundle.model_dump(mode="json") for bundle in graph.candidate_frontier
                        ]
                    }
                    if graph is not None
                    else {}
                ),
                "declared_component_scope": "present" if scope_declared else "not_established",
                **(
                    {"limitation_code": "selected_mechanism_context_not_established"}
                    if not context_is_bound
                    else {}
                ),
            },
        }
    )
    authored_source = AuthoredJointRequirementReportSource(
        relation_ref=selection.relation_ref,
        n4_source_ref=relation.n4_source_ref,
        context_job_ref=relation.context_job_ref,
        profile_ref=relation.profile_ref,
        run_id=relation.run_id,
        job_id=relation.job_id,
        tenant_id=relation.tenant_id,
        cell_id=relation.cell_id,
    )
    binding = persist_and_verify_data_requirement_compilation_report(
        store,
        authored_report,
        expected_scenario_id=problem.design_problem_id,
        authored_source=authored_source,
    )
    return _AuthoredJointCandidateRequirements(binding=binding, source=authored_source)


def _generic_root_n4_generation_port(
    *,
    model_id: str,
    llm_client: object | None,
    repo_root: Path | None,
    cycle_substrate_context: CycleSubstrateContext,
    producer_run_id: str | None = None,
    producer_settlement_store: BudgetMiddleware | None = None,
    call_observer: Callable[[dict[str, object]], None] | None = None,
    prefetched_organ_run: DesignGenerationOrganRun | None = None,
    min_diverse_candidates: int = 3,
    first_draft_advisory: Callable[[], _N4FirstDraftAdvisory | None] | None = None,
) -> N4GenerationPort:
    """Keep the same configured N4 producer when reusing its cycle-zero organ."""
    from polisyos.runtime.quality.generation_cycle import N4GenerationPort

    return N4GenerationPort(
        model_id=model_id,
        llm_client=llm_client,
        repo_root=repo_root,
        cycle_substrate_context=cycle_substrate_context,
        producer_run_id=producer_run_id,
        producer_settlement_store=producer_settlement_store,
        call_observer=call_observer,
        prefetched_organ_run=prefetched_organ_run,
        min_diverse_candidates=min_diverse_candidates,
        **(
            {"first_draft_advisory": first_draft_advisory}
            if first_draft_advisory is not None
            else {}
        ),
    )


def _local_fixture_simulation_pair(
    *,
    fixture: object,
    handoff: GenericCycleSimulationContextHandoffV1,
    problem: DesignProblem,
    generic_owner: GenericCycleSimulationAdmissionOwner | None,
    leaf_owner: RecursiveLeafContextOwner | None,
    scope: VerifiedNLJobScope | None,
    repo_root: Path | None,
    candidate_intent: str | None,
) -> tuple[str, ...] | None:
    """Reopen the complete configured family before permitting a local child.

    Root-only jobs remain the default. The optional pair is a restriction on
    the server-owned simulation, not an issuer of worker or data permissions.
    """
    from .nl_fixture_bridge import LocalNLFixtureJob

    if type(fixture) is not LocalNLFixtureJob:
        raise DesignProblemAuthorityError("nl_fixture_simulation_scope_not_established")
    profile_hashes = fixture.issuer.simulation_profile_hashes
    configured_intent = fixture.issuer.simulation_candidate_intent
    family_ref = handoff.n4_child_profile_family_ref
    if profile_hashes is None and configured_intent is None and family_ref is None:
        return None
    if (
        type(profile_hashes) is not tuple
        or not 2 <= len(profile_hashes) <= 4
        or family_ref is None
        or generic_owner is None
        or leaf_owner is None
        or scope is None
        or handoff.profile.profile_selection_kind != "problem"
        or handoff.profile.content_hash != profile_hashes[0]
        or len(set(profile_hashes)) != len(profile_hashes)
        or configured_intent != candidate_intent
        or (len(profile_hashes) == 2 and configured_intent is not None)
        or (
            len(profile_hashes) > 2
            and configured_intent
            not in {"n4_unique_parent_source_members.v1", "authored_joint_components.v1"}
        )
    ):
        raise DesignProblemAuthorityError("nl_fixture_simulation_handoff_not_established")
    family = generic_owner.resolve_child_profile_family(
        family_ref,
        parent_handoff=handoff,
        parent_problem=problem,
        verified_nl_job_scope=scope,
        context_owner=leaf_owner._context_owner,
        repo_root=repo_root,
    )
    if (
        family.parent_profile_content_hash != profile_hashes[0]
        or tuple(row.profile_content_hash for row in family.children) != profile_hashes[1:]
    ):
        raise DesignProblemAuthorityError("nl_fixture_simulation_family_mismatch")
    return profile_hashes


def _require_local_fixture_simulation_binding(
    *,
    fixture: object,
    raw_request: str,
    producer_run_id: str | None,
    verified_nl_job_scope: VerifiedNLJobScope | None,
    physical_n5_budget_scope: VerifiedNLJobBudgetScope | None,
    generic_owner: GenericCycleSimulationAdmissionOwner | None,
    leaf_owner: RecursiveLeafContextOwner | None,
    generic_resolver: (
        Callable[[DesignProblem], GenericCycleSimulationContextHandoffV1 | None] | None
    ),
    currentness_resolver: Callable[[], bool] | None,
) -> None:
    """Bind an isolated proposal fixture to a separately admitted simulation job.

    The fixture grants only its own compiler/N4 calls. The generic owner must
    still select and re-open the exact simulation profile and context, and the
    physical executor must admit each simulation against its budget.
    """
    from polisyos.runtime.quality.cycle_substrate import (
        VerifiedNLJobBudgetScope,
        VerifiedNLJobScope,
    )

    from .nl_fixture_bridge import LocalNLFixtureJob

    scope = verified_nl_job_scope
    budget = physical_n5_budget_scope
    if (
        type(fixture) is not LocalNLFixtureJob
        or fixture.question != raw_request
        or type(scope) is not VerifiedNLJobScope
        or not scope._was_issued_by_verified_nl_execution_owner
        or type(budget) is not VerifiedNLJobBudgetScope
        or not budget._was_issued_by_verified_nl_budget_owner
        or type(generic_owner) is not GenericCycleSimulationAdmissionOwner
        or type(leaf_owner) is not RecursiveLeafContextOwner
        or leaf_owner._generic_admission_owner is not generic_owner
        or leaf_owner._verified_nl_job_scope is not scope
        or not callable(generic_resolver)
        or not callable(currentness_resolver)
        or budget.effective_execution_profile != "dev"
        or producer_run_id != scope.run_id
        or (
            fixture.authenticated.job_id,
            fixture.authenticated.run_id,
            fixture.authenticated.tenant_id,
            fixture.authenticated.cell_id,
            fixture.authenticated.actor_id,
        )
        != (scope.job_id, scope.run_id, scope.tenant_id, scope.cell_id, scope.actor_subject)
        or any(
            getattr(scope, key) != getattr(budget, key)
            for key in (
                "job_id",
                "run_id",
                "tenant_id",
                "cell_id",
                "worker_id",
                "attempt",
                "actor_subject",
                "intent_digest",
            )
        )
    ):
        raise DesignProblemAuthorityError(
            "nl_fixture_simulation_scope_not_established",
            "The simulation requires its own current job, profile and budget owners.",
        )
    try:
        if currentness_resolver() is not True:
            raise ValueError("nl_fixture_simulation_job_not_current")
        budget.require_current_physical_budget_scope()
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise DesignProblemAuthorityError(
            "nl_fixture_simulation_budget_not_current",
            "The simulation budget could not be replayed for this job.",
        ) from exc


def _require_local_fixture_candidate_root_binding(
    *,
    fixture: object,
    problem: DesignProblem,
    raw_request: str,
    producer_run_id: str | None,
    verified_nl_job_scope: VerifiedNLJobScope | None,
    physical_n5_budget_scope: VerifiedNLJobBudgetScope | None,
    handoff: object,
    currentness_resolver: Callable[[], bool] | None,
) -> Callable[[], bool]:
    """Bind one local N4 root proposal to the exact configured candidate N5 job."""
    from polisyos.runtime.quality.candidate_simulation import (
        CandidateSimulationContextHandoff,
        CandidateSimulationScenarioProfile,
        candidate_simulation_profile_ref,
    )
    from polisyos.runtime.quality.cycle_substrate import (
        VerifiedNLJobBudgetScope,
        VerifiedNLJobScope,
        cycle_job_profile_selection_ref,
    )

    from .nl_fixture_bridge import LocalNLFixtureJob

    scope = verified_nl_job_scope
    budget = physical_n5_budget_scope
    issuer = getattr(fixture, "issuer", None)
    profile_is_current = getattr(issuer, "candidate_simulation_profile_is_current", None)
    profile_config_ref = getattr(issuer, "candidate_simulation_profile_config_ref", None)
    profile_content_hash = getattr(issuer, "candidate_simulation_profile_content_hash", None)
    profile_selection_ref = getattr(issuer, "candidate_simulation_profile_selection_ref", None)
    if (
        type(fixture) is not LocalNLFixtureJob
        or fixture.question != raw_request
        or type(problem) is not DesignProblem
        or type(handoff) is not CandidateSimulationContextHandoff
        or handoff.profile.profile_selection_ref != cycle_job_profile_selection_ref(problem)
        or handoff.profile_config_ref != candidate_simulation_profile_ref(handoff.profile)
        or type(handoff.profile) is not CandidateSimulationScenarioProfile
        or type(scope) is not VerifiedNLJobScope
        or not scope._was_issued_by_verified_nl_execution_owner
        or type(budget) is not VerifiedNLJobBudgetScope
        or not budget._was_issued_by_verified_nl_budget_owner
        or not callable(currentness_resolver)
        or not callable(profile_is_current)
        or issuer.simulation_profile_hashes is not None
        or issuer.simulation_candidate_intent is not None
        or profile_config_ref != handoff.profile_config_ref
        or profile_content_hash != handoff.profile.content_hash
        or profile_selection_ref != handoff.profile.profile_selection_ref
        or budget.effective_execution_profile != "dev"
        or producer_run_id != scope.run_id
        or (
            fixture.authenticated.job_id,
            fixture.authenticated.run_id,
            fixture.authenticated.tenant_id,
            fixture.authenticated.cell_id,
            fixture.authenticated.actor_id,
        )
        != (scope.job_id, scope.run_id, scope.tenant_id, scope.cell_id, scope.actor_subject)
        or (handoff.job_id, handoff.run_id, handoff.tenant_id, handoff.cell_id)
        != (scope.job_id, scope.run_id, scope.tenant_id, scope.cell_id)
        or any(
            getattr(scope, key) != getattr(budget, key)
            for key in (
                "job_id",
                "run_id",
                "tenant_id",
                "cell_id",
                "worker_id",
                "attempt",
                "actor_subject",
                "intent_digest",
            )
        )
    ):
        raise DesignProblemAuthorityError(
            "nl_fixture_candidate_root_binding_not_established",
            "The local candidate proposal needs the exact app profile, worker lease and budget.",
        )

    def current_candidate_root_binding() -> bool:
        """Revalidate the owner, handoff and physical budget at each protected boundary."""
        try:
            if profile_is_current() is not True or currentness_resolver() is not True:
                return False
            budget.require_current_physical_budget_scope()
            return True
        except (OSError, RuntimeError, TypeError, ValueError):
            return False

    if current_candidate_root_binding() is not True:
        raise DesignProblemAuthorityError(
            "nl_fixture_candidate_root_binding_not_current",
            "The configured profile, worker lease or physical budget is no longer current.",
        )
    return current_candidate_root_binding


async def compile_and_run_recursive_generation_cycle(
    *,
    raw_request: str,
    context: Mapping[str, object],
    model_name: str,
    trusted_source_context: Mapping[str, object | None] | None = None,
    execution_intent: ExecutionIntent | None = None,
    joint_interaction_candidate_intent: Literal[
        "n4_unique_parent_source_members.v1", "authored_joint_components.v1"
    ]
    | None = None,
    joint_interaction_request_payload_ref: ArtifactRef | None = None,
    n4_proposal_only: bool = False,
    n4_proposal_only_origin: Literal["explicit", "derived_legacy_default"] = "explicit",
    producer_run_id: str | None = None,
    producer_settlement_store: BudgetMiddleware | None = None,
    _producer_budget_reconciler: Callable[[BudgetState], None] | None = None,
    compiler_gateway: _DesignProblemGatewayClient | None,
    controller: RecursiveGenerationCycleController | None = None,
    budget_state: BudgetState,
    recursive_budget: RecursiveCycleBudget,
    recursive_budget_resolution: RecursiveBudgetResolution | None = None,
    candidate_n5_pause_callback: _NLCandidateN5PauseCallback | None = None,
    candidate_n5_resume: _NLCandidateN5Resume | None = None,
    root_evaluation_context: EvaluationExecutionContext | None = (
        _ROOT_EVALUATION_CONTEXT_UNSET  # type: ignore[assignment]
    ),
    eval_safety_verifier: EvalSafetyVerifierPort | None = None,
    span_support_client: _SpanSupportVerifierClient | None = None,
    cycle_substrate_context: CycleSubstrateContext | None = None,
    cycle_substrate_context_resolver: Callable[[DesignProblem], object | None] | None = None,
    candidate_simulation_currentness_resolver: Callable[[], bool] | None = None,
    generic_cycle_simulation_handoff_resolver: (
        Callable[[DesignProblem], GenericCycleSimulationContextHandoffV1 | None] | None
    ) = None,
    generic_cycle_simulation_admission_owner: GenericCycleSimulationAdmissionOwner | None = None,
    native_derivation_planning_selector: Callable[
        ..., tuple[NativeDerivationPlanningSelection, ...]
    ]
    | None = None,
    verified_nl_job_scope: VerifiedNLJobScope | None = None,
    advisory_memory_retention_profile: AdvisoryMemoryRetentionProfile | None = None,
    physical_n5_budget_scope: VerifiedNLJobBudgetScope | None = None,
    generic_cycle_simulation_currentness_resolver: Callable[[], bool] | None = None,
    enable_contract_testing_credal_source_attempts: bool = False,
    root_n4_generation_port: N4GenerationPort | None = None,
    root_n4_generation_client: object | None = None,
    n4_recursive_source: GenerationUnderAResult | None = None,
    generation_source_repository: GenerationSourceRepository | None = None,
    recursive_leaf_context_owner: RecursiveLeafContextOwner | None = None,
    target_world_scope_profile_id: str | None = None,
    catalog_run_profile: CatalogRunProfile | None = None,
    catalog_serving_source: CatalogServingSourcePaths | None = None,
    fastlane_resolution_policy: FastLaneResolutionPolicy | None = None,
    capability_resolver: CapabilityResolverPort | None = None,
    promotion_runtime: PromotionRuntime | None = None,
    measurement_root_execution_binding: MeasurementRootExecutionBinding | None = None,
    problem_framing_store: ArtifactStore | None = None,
    framing_proposal_store: FramingProposalStore | None = None,
    framing_live_profiles: tuple[FramingLiveProfile, ...] = (),
    n4_advisory_preparer_for_domain: Callable[
        [str], Callable[[], _N4FirstDraftAdvisory | None] | None
    ]
    | None = None,
    repo_root: Path | None = None,
) -> (
    CompiledRecursiveGenerationCycleRun
    | N4CandidateProposalExecution
    | N4CandidateScenarioProposalOnlyExecution
    | ProgramCompositionReviewExecution
):
    """Compile natural language and run the appropriate candidate or authority path.

    ``trusted_source_context`` carries scope identities replayed by the served
    job owner. Caller and model context remain candidate input and cannot replace
    those identities in persisted DesignProblem provenance.
    """

    from polisyos.fabric import FastLaneResolutionPolicy

    if fastlane_resolution_policy is None:
        fastlane_resolution_policy = FastLaneResolutionPolicy()
    if type(fastlane_resolution_policy) is not FastLaneResolutionPolicy:
        raise DesignProblemAuthorityError("recursive_fastlane_resolution_policy_invalid")
    if (
        controller is not None
        and fastlane_resolution_policy != FastLaneResolutionPolicy()
        and getattr(controller, "_fastlane_resolution_policy", None) != fastlane_resolution_policy
    ):
        raise DesignProblemAuthorityError(
            "recursive_controller_fastlane_resolution_policy_mismatch"
        )

    if n4_proposal_only_origin not in {"explicit", "derived_legacy_default"}:
        raise DesignProblemAuthorityError("n4_proposal_only_origin_not_canonical")
    if type(enable_contract_testing_credal_source_attempts) is not bool:
        raise TypeError("contract_testing_credal_source_attempts_flag_must_be_bool")
    if enable_contract_testing_credal_source_attempts and (
        generic_cycle_simulation_admission_owner is None
        or generic_cycle_simulation_handoff_resolver is None
    ):
        raise DesignProblemAuthorityError(
            "contract_testing_credal_source_attempts_owner_missing",
            "The candidate source attempt requires the configured generic test lane.",
        )
    if promotion_runtime is None:
        raise DesignProblemAuthorityError(
            "promotion_runtime_not_established",
            "The production composition requires its container-owned promotion runtime.",
        )
    if eval_safety_verifier is None:
        raise DesignProblemAuthorityError(
            "eval_safety_verifier_not_established",
            "The production composition requires its verification-only EvalSafety port.",
        )
    if root_evaluation_context is _ROOT_EVALUATION_CONTEXT_UNSET:
        raise DesignProblemAuthorityError(
            "eval_safety_execution_context_not_established",
            "The caller must explicitly choose the ordinary simulation-only route "
            "or provide an EvalSafety context.",
        )
    if recursive_budget_resolution is not None:
        observed_budget = recursive_budget_resolution.recursive_budget
        if (
            observed_budget.max_depth != recursive_budget.max_depth
            or observed_budget.max_nodes != recursive_budget.max_nodes
            or observed_budget.min_cycles_per_leaf != recursive_budget.min_cycles_per_leaf
            or observed_budget.max_cycles_per_leaf != recursive_budget.max_cycles_per_leaf
            or recursive_budget_resolution.effective_max_iterations
            != recursive_budget.max_cycles_per_leaf
        ):
            raise DesignProblemAuthorityError(
                "recursive_budget_resolution_mismatch",
                "The visible HTTP budget resolution must match the recursive budget used.",
            )
    from polisyos.runtime.quality.evaluation_modes import (
        ExecutionIntentBand,
        execution_intent_band_for_mode,
    )
    from polisyos.runtime.quality.evaluation_safety import EvaluationExecutionContext
    from polisyos.runtime.quality.generation_cycle import (
        FOUNDRY_VALUE_PORT_EVALUATOR_ID,
    )

    if root_evaluation_context is not None and not isinstance(
        root_evaluation_context, EvaluationExecutionContext
    ):
        raise DesignProblemAuthorityError(
            "eval_safety_execution_context_not_canonical",
            "The root EvalSafety context must be the canonical typed contract.",
        )
    if execution_intent is None:
        # Direct internal callers predating the served intent map retain their
        # explicit context's mode. The HTTP worker always supplies this value.
        execution_intent = (
            root_evaluation_context.evaluation_mode
            if root_evaluation_context is not None
            else "candidate_only"
        )
    elif execution_intent_band_for_mode(execution_intent) is ExecutionIntentBand.NOT_ESTABLISHED:
        raise DesignProblemAuthorityError(
            "execution_intent_not_canonical",
            "Execution intent must be selected from the server-owned mode vocabulary.",
        )
    if execution_intent == "candidate_only" and root_evaluation_context is not None:
        raise DesignProblemAuthorityError(
            "candidate_execution_intent_context_mismatch",
            "Candidate-only execution cannot carry an attempted EvalSafety context.",
        )
    intent_band = execution_intent_band_for_mode(execution_intent)
    if joint_interaction_candidate_intent is not None and (
        joint_interaction_candidate_intent
        not in ("n4_unique_parent_source_members.v1", "authored_joint_components.v1")
        or execution_intent != "simulate_only"
        or generic_cycle_simulation_handoff_resolver is None
        or n4_proposal_only
    ):
        raise DesignProblemAuthorityError(
            "joint_interaction_candidate_intent_scope_mismatch",
            "The compound interaction diagnostic requires the simulate_only generic-profile route.",
        )
    if n4_proposal_only and (
        execution_intent != "simulate_only"
        or controller is not None
        or root_evaluation_context is not None
        or cycle_substrate_context is not None
        or root_n4_generation_port is not None
    ):
        raise DesignProblemAuthorityError(
            "n4_proposal_only_context_conflict",
            "The N4-only selector requires simulate_only and no admitted EvalSafety "
            "context, CycleSubstrateContext, recursive controller, or explicit N4 port.",
        )
    if cycle_substrate_context_resolver is not None and (
        (not n4_proposal_only and n4_recursive_source is None)
        or execution_intent != "simulate_only"
    ):
        raise DesignProblemAuthorityError(
            "cycle_substrate_context_resolver_scope_mismatch",
            "The served context resolver is restricted to the simulate_only N4 handoff.",
        )
    if intent_band is ExecutionIntentBand.DATA_TRUST_REQUIRED:
        raise DesignProblemAuthorityError(
            "data_trust_owner_not_established",
            "DataTrust mode cannot reuse EvalSafety context; its owner bridge is not wired here.",
        )
    if intent_band is ExecutionIntentBand.EVAL_SAFETY_REQUIRED:
        if root_evaluation_context is None:
            raise DesignProblemAuthorityError(
                "eval_safety_execution_context_not_established",
                "Protected evaluation intent requires its admitted current context.",
            )
        if root_evaluation_context.evaluation_mode != execution_intent:
            raise DesignProblemAuthorityError(
                "eval_safety_execution_mode_mismatch",
                "Execution intent must match the canonical EvalSafety context mode.",
            )
    if (
        root_evaluation_context is not None
        and intent_band
        not in {
            ExecutionIntentBand.CANDIDATE_ONLY,
            ExecutionIntentBand.SIMULATE_ONLY_ATTEMPT,
        }
        and root_evaluation_context.evaluation_mode != execution_intent
    ):
        raise DesignProblemAuthorityError(
            "eval_safety_execution_mode_mismatch",
            "Execution intent must match the canonical EvalSafety context mode.",
        )
    if (
        root_evaluation_context is not None
        and root_evaluation_context.evaluator_owner_id != FOUNDRY_VALUE_PORT_EVALUATOR_ID
    ):
        raise DesignProblemAuthorityError(
            "eval_safety_evaluator_owner_mismatch",
            "The root EvalSafety context must name the canonical Foundry value owner.",
        )
    if candidate_n5_resume is not None:
        if (
            execution_intent != "simulate_only"
            or root_evaluation_context is not None
            or joint_interaction_candidate_intent is not None
            or controller is not None
            or verified_nl_job_scope is None
            or not verified_nl_job_scope._was_issued_by_verified_nl_execution_owner
            or type(recursive_leaf_context_owner) is not RecursiveLeafContextOwner
            or recursive_leaf_context_owner._verified_nl_job_scope is not verified_nl_job_scope
            or cycle_substrate_context_resolver is None
            or candidate_simulation_currentness_resolver is None
            or promotion_runtime is None
            or eval_safety_verifier is None
        ):
            raise DesignProblemAuthorityError("candidate_n5_resume_owner_not_established")
        problem = candidate_n5_resume.replay.source.problem
        if problem.nl_provenance.raw_request != raw_request:
            raise DesignProblemAuthorityError("candidate_n5_resume_request_changed")
        handoff = cycle_substrate_context_resolver(problem)
        if type(handoff) is not CandidateSimulationContextHandoff:
            raise DesignProblemAuthorityError("candidate_n5_resume_context_not_established")
        return await _resume_configured_candidate_composition(
            candidate_n5_resume,
            controller=build_default_recursive_generation_cycle_controller(
                repo_root=repo_root,
                model_id=model_name,
                catalog_run_profile=catalog_run_profile,
                catalog_serving_source=catalog_serving_source,
                fastlane_resolution_policy=fastlane_resolution_policy,
                capability_resolver=capability_resolver,
                promotion_runtime=promotion_runtime,
                eval_safety_verifier=eval_safety_verifier,
                measurement_root_execution_binding=measurement_root_execution_binding,
                native_derivation_planning_selector=native_derivation_planning_selector,
            ),
            handoff=handoff,
            currentness=candidate_simulation_currentness_resolver,
            leaf_context_owner=recursive_leaf_context_owner,
        )
    from polisyos.runtime.http.services.control.response_shapes import (
        _project_call_event_cost,
    )

    nl_preflight_cost_events: list[AgentPipelineCostEvent] = []
    n4_generation_cost_events: list[AgentPipelineCostEvent] = []

    def _observe_preflight_call(event: dict[str, object]) -> None:
        projected = _project_call_event_cost(event)
        nl_preflight_cost_events.append(AgentPipelineCostEvent.model_validate(projected))

    def _observe_n4_call(event: dict[str, object]) -> None:
        projected = _project_call_event_cost(event)
        n4_generation_cost_events.append(AgentPipelineCostEvent.model_validate(projected))

    from .nl_fixture_bridge import LOCAL_FIXTURE_CONTEXT

    local_simulation_pair: tuple[str, ...] | None = None
    local_candidate_root_currentness: Callable[[], bool] | None = None
    fixture_simulation = LOCAL_FIXTURE_CONTEXT in context and execution_intent == "simulate_only"
    if LOCAL_FIXTURE_CONTEXT in context:
        from .nl_pipeline import _nl_gateway_client

        if (
            execution_intent not in {"candidate_only", "simulate_only"}
            or root_n4_generation_client is not None
            or root_n4_generation_port is not None
            or compiler_gateway is not None
        ):
            raise DesignProblemAuthorityError(
                "nl_fixture_owner_conflict", "The local job must own every candidate call."
            )
        if fixture_simulation:
            fixture = context[LOCAL_FIXTURE_CONTEXT]
            issuer = getattr(fixture, "issuer", None)
            candidate_root_profile = (
                getattr(issuer, "candidate_simulation_profile_config_ref", None) is not None
            )
            # The worker derives a temporary N4-only default before compiling the
            # candidate source profile. Only that exact root route may resolve
            # the default below. An explicit proposal-only request stays closed.
            if (
                (
                    n4_proposal_only
                    and (
                        not candidate_root_profile
                        or n4_proposal_only_origin != "derived_legacy_default"
                    )
                )
                or n4_recursive_source is not None
                or controller is not None
                or root_evaluation_context is not None
                or (candidate_root_profile and joint_interaction_candidate_intent is not None)
                or (
                    not candidate_root_profile
                    and getattr(issuer, "simulation_candidate_intent", None)
                    != joint_interaction_candidate_intent
                )
                or (
                    candidate_root_profile
                    and (
                        getattr(issuer, "simulation_profile_hashes", None) is not None
                        or not callable(
                            getattr(issuer, "candidate_simulation_profile_is_current", None)
                        )
                        or issuer.candidate_simulation_profile_is_current() is not True
                    )
                )
            ):
                raise DesignProblemAuthorityError("nl_fixture_simulation_route_not_established")
            if not candidate_root_profile:
                _require_local_fixture_simulation_binding(
                    fixture=fixture,
                    raw_request=raw_request,
                    producer_run_id=producer_run_id,
                    verified_nl_job_scope=verified_nl_job_scope,
                    physical_n5_budget_scope=physical_n5_budget_scope,
                    generic_owner=generic_cycle_simulation_admission_owner,
                    leaf_owner=recursive_leaf_context_owner,
                    generic_resolver=generic_cycle_simulation_handoff_resolver,
                    currentness_resolver=generic_cycle_simulation_currentness_resolver,
                )
        root_n4_generation_client = _nl_gateway_client(
            context=context,
            model_name=model_name,
            compiler=False,
            run_id=producer_run_id,
            call_observer=_observe_n4_call,
        )
        if root_n4_generation_client is None:
            raise DesignProblemAuthorityError(
                "nl_fixture_owner_missing", "The local candidate provider is unavailable."
            )

    from polisyos.runtime.quality.problem_framing import (
        FRAMING_CONTEXT_KEY,
        ProblemFramingRepository,
        ProblemFramingSelectionRequest,
    )

    if FRAMING_CONTEXT_KEY in context:
        if (
            execution_intent != "candidate_only"
            or root_n4_generation_port is not None
            or problem_framing_store is None
            or physical_n5_budget_scope is None
            or not physical_n5_budget_scope._was_issued_by_verified_nl_budget_owner
            or physical_n5_budget_scope.run_id != producer_run_id
        ):
            raise DesignProblemAuthorityError(
                "pdc_framing_n4_owner_required",
                "Select the frame through an authenticated candidate-only NL run.",
            )
        physical_n5_budget_scope.require_current_physical_budget_scope()
        try:
            selection = ProblemFramingSelectionRequest.model_validate(context[FRAMING_CONTEXT_KEY])
            repository = ProblemFramingRepository(problem_framing_store)
            selected = repository.read_for_actor(
                selection.revision_ref,
                tenant_id=physical_n5_budget_scope.tenant_id,
                cell_id=physical_n5_budget_scope.cell_id,
                actor_subject=physical_n5_budget_scope.actor_subject,
            )
            selected_case = selected.revision.submission.case_context
            source_fence: AbstractContextManager[Callable[[], None]] = nullcontext(lambda: None)
            if selected_case is not None and selected_case.producer_kind == "gateway":
                if framing_proposal_store is None:
                    raise DesignProblemAuthorityError("framing_live_currentness_owner_missing")
                from .framing_proposals import FramingProposals

                owner = FramingProposals(
                    repository,
                    framing_proposal_store,
                    physical_n5_budget_scope.tenant_id,
                    physical_n5_budget_scope.cell_id,
                    physical_n5_budget_scope.actor_subject,
                    live_profiles=framing_live_profiles,
                )
                owner.require_current(selection, question=raw_request)
                live_profile = owner._live_for(raw_request, selected_case.case_id)
                if live_profile is None:
                    raise DesignProblemAuthorityError("framing_live_admission_not_established")
                source_fence = live_profile.hold_delivery(raw_request)
            with source_fence as check_source_current:
                check_source_current()
                problem = repository.resolve_for_n4(
                    selection,
                    question=raw_request,
                    tenant_id=physical_n5_budget_scope.tenant_id,
                    cell_id=physical_n5_budget_scope.cell_id,
                    actor_subject=physical_n5_budget_scope.actor_subject,
                    job_id=physical_n5_budget_scope.job_id,
                    run_id=physical_n5_budget_scope.run_id,
                )
                check_source_current()
        except DesignProblemAuthorityError:
            raise
        except (artifacts.ArtifactUnavailableError, ValueError) as exc:
            raise DesignProblemAuthorityError(
                "pdc_framing_selection_unavailable",
                "Open the exact framing revision and resubmit its selected scope.",
            ) from exc
    else:
        problem = await build_design_problem_from_nl_request(
            nl_request=raw_request,
            context=context,
            trusted_source_context=trusted_source_context,
            model_name=model_name,
            run_id=producer_run_id,
            producer_settlement_store=producer_settlement_store,
            call_observer=_observe_preflight_call,
            gateway_client=compiler_gateway,
            span_support_client=span_support_client,
        )
    if problem.nl_provenance.raw_request != raw_request:
        raise DesignProblemAuthorityError(
            "cycle_plain_language_content_mismatch",
            "compiled DesignProblem does not preserve the caller's raw request",
        )
    from polisyos.runtime.quality.program_composition import candidate_program_review

    try:
        review = candidate_program_review(problem)
    except ValueError as exc:
        raise DesignProblemAuthorityError("program_composition_invalid", str(exc)) from exc
    # The lever space lists possible actions. An omitted relation permits
    # exploratory atom generation and separately admitted joint diagnostics,
    # but cannot establish membership of an authored program.
    if review is not None and review.status != "not_established":
        return ProgramCompositionReviewExecution(
            design_problem=problem,
            nl_preflight_cost_events=tuple(nl_preflight_cost_events),
        )

    from polisyos.runtime.quality.cycle_substrate import (
        CycleSubstrateContextArtifactOwner,
        CycleSubstrateContextOwnerError,
        VerifiedNLJobScope,
        candidate_cycle_substrate_source_profile_selection,
    )

    try:
        candidate_source_profile_selection = candidate_cycle_substrate_source_profile_selection(
            problem
        )
    except CycleSubstrateContextOwnerError as exc:
        raise DesignProblemAuthorityError(
            "candidate_cycle_source_profile_selection_invalid", str(exc)
        ) from exc
    if candidate_source_profile_selection is not None:
        if n4_proposal_only and n4_proposal_only_origin == "explicit":
            raise DesignProblemAuthorityError(
                "candidate_cycle_source_profile_proposal_only_conflict",
                "Explicit N4-only intent cannot be upgraded to selected-profile generation.",
            )
        if (
            controller is not None
            or root_n4_generation_port is not None
            or n4_recursive_source is not None
        ):
            raise DesignProblemAuthorityError(
                "candidate_cycle_source_profile_recursive_owner_bypass",
                "The selected source profile requires the standard recursive owner route.",
            )
        if root_evaluation_context is not None:
            raise DesignProblemAuthorityError(
                "candidate_cycle_source_profile_eval_safety_context_conflict"
            )
        if not isinstance(repo_root, Path):
            raise DesignProblemAuthorityError("candidate_cycle_source_profile_repo_root_missing")
        if type(recursive_leaf_context_owner) is not RecursiveLeafContextOwner:
            raise DesignProblemAuthorityError(
                "candidate_cycle_source_profile_recursive_owner_missing"
            )
        source_profile_context_owner = recursive_leaf_context_owner._context_owner
        if type(source_profile_context_owner) is not CycleSubstrateContextArtifactOwner:
            raise DesignProblemAuthorityError(
                "candidate_cycle_source_profile_context_owner_missing"
            )
        owner_scope = recursive_leaf_context_owner._verified_nl_job_scope
        if (
            type(owner_scope) is not VerifiedNLJobScope
            or not owner_scope._was_issued_by_verified_nl_execution_owner
        ):
            raise DesignProblemAuthorityError(
                "candidate_cycle_source_profile_verified_scope_missing"
            )
        if verified_nl_job_scope is not None and verified_nl_job_scope is not owner_scope:
            raise DesignProblemAuthorityError(
                "candidate_cycle_source_profile_verified_scope_mismatch"
            )
        verified_nl_job_scope = owner_scope
        if n4_proposal_only:
            # The HTTP worker's legacy proposal-only default is derived from a missing generic
            # handoff resolver. A selected candidate source profile requires the recursive
            # owner path, which persists and freshly resolves V5 before invoking N4.
            n4_proposal_only = False

    producer_problem_ref = gy_content_hash(problem.model_dump(mode="json"))
    problem_ref = producer_problem_ref
    candidate_simulation_handoff: CandidateSimulationContextHandoff | None = None
    generic_cycle_simulation_handoff: GenericCycleSimulationContextHandoffV1 | None = None
    context_refresh_limitation_code: str | None = None
    n4_recursive_source_ref: ArtifactRef | None = None
    n4_recursive_source_job_id: str | None = None
    n4_recursive_source_run_id: str | None = None
    n4_recursive_source_tenant_id: str | None = None
    n4_recursive_source_cell_id: str | None = None
    n4_recursive_source_context_job_ref: ArtifactRef | None = None
    n4_recursive_source_profile_ref: ArtifactRef | None = None
    n4_recursive_source_child_profile_family_ref: ArtifactRef | None = None
    n4_recursive_source_profile_config_ref: str | None = None
    n4_recursive_source_profile_selection_ref: str | None = None
    n4_recursive_source_result_status: str | None = None
    n4_child_profile_status: Literal["not_attempted", "resolved", "not_established"] = (
        "not_attempted"
    )
    n4_child_profile_bindings: tuple[CompiledN4ChildProfileBinding, ...] = ()
    n4_child_profile_limitation_code: str | None = None
    generic_n4_child_profile_status: Literal["not_attempted", "resolved", "not_established"] = (
        "not_attempted"
    )
    generic_n4_child_profile_limitation_code: str | None = None
    n4_child_profile_set_ref: ArtifactRef | None = None
    n4_credal_source_attempt_ref: ArtifactRef | None = None
    generic_child_handoffs_by_node: dict[str, GenericCycleSimulationContextHandoffV1] = {}
    prefetched_generic_root_organ: DesignGenerationOrganRun | None = None
    generic_root_min_diverse_candidates = 3
    planned_child_handoffs: dict[str, CandidateSimulationContextHandoff] = {}

    def _resolve_candidate_context() -> None:
        nonlocal candidate_simulation_handoff
        nonlocal context_refresh_limitation_code
        nonlocal cycle_substrate_context
        if cycle_substrate_context_resolver is None:
            return
        from polisyos.runtime.quality.candidate_simulation import (
            CandidateSimulationContextHandoff,
        )
        from polisyos.runtime.quality.cycle_substrate import (
            CycleSubstrateContextOwnerError,
        )

        try:
            resolved_context = cycle_substrate_context_resolver(problem)
        except CycleSubstrateContextOwnerError as exc:
            if exc.code != "candidate_simulation_context_evidence_refresh_not_established":
                raise
            if not (n4_proposal_only or execution_intent == "candidate_only"):
                raise
            context_refresh_limitation_code = exc.code
            resolved_context = None
        if type(resolved_context) is CandidateSimulationContextHandoff:
            candidate_simulation_handoff = resolved_context
            cycle_substrate_context = resolved_context.context
        else:
            cycle_substrate_context = resolved_context
        if cycle_substrate_context is not None:
            from polisyos.runtime.quality.cycle_substrate import CycleSubstrateContext

            if type(cycle_substrate_context) is not CycleSubstrateContext:
                raise DesignProblemAuthorityError(
                    "cycle_substrate_context_resolver_returned_untyped",
                    "The served context resolver must return the canonical typed artifact.",
                )

    if generic_cycle_simulation_handoff_resolver is not None:
        if (
            execution_intent != "simulate_only"
            or root_evaluation_context is not None
            or n4_proposal_only
            or type(generic_cycle_simulation_admission_owner)
            is not GenericCycleSimulationAdmissionOwner
            or type(recursive_leaf_context_owner) is not RecursiveLeafContextOwner
            or recursive_leaf_context_owner._generic_admission_owner
            is not generic_cycle_simulation_admission_owner
            or verified_nl_job_scope is None
            or recursive_leaf_context_owner._verified_nl_job_scope is not verified_nl_job_scope
        ):
            raise DesignProblemAuthorityError(
                "generic_cycle_simulation_handoff_scope_mismatch",
                "The generic N4/N5 route needs the configured owner and exact issued worker scope.",
            )
        resolved_generic_handoff = generic_cycle_simulation_handoff_resolver(problem)
        if resolved_generic_handoff is not None and (
            type(resolved_generic_handoff) is not GenericCycleSimulationContextHandoffV1
            or resolved_generic_handoff.profile.profile_selection_kind != "problem"
        ):
            raise DesignProblemAuthorityError(
                "generic_cycle_simulation_root_handoff_not_established",
                "The server resolver must return the configured root problem handoff or no match.",
            )
        if resolved_generic_handoff is not None:
            if candidate_simulation_handoff is not None:
                raise DesignProblemAuthorityError("candidate_and_generic_root_handoffs_conflict")
            if (
                generic_cycle_simulation_currentness_resolver is not None
                and not generic_cycle_simulation_currentness_resolver()
            ):
                raise DesignProblemAuthorityError(
                    "generic_cycle_simulation_currentness_not_established"
                )
            generic_cycle_simulation_handoff = (
                generic_cycle_simulation_admission_owner.resolve_handoff(
                    handoff=resolved_generic_handoff,
                    problem=problem,
                    verified_nl_job_scope=verified_nl_job_scope,
                    context_owner=recursive_leaf_context_owner._context_owner,
                    repo_root=repo_root,
                )
            )
            cycle_substrate_context = generic_cycle_simulation_handoff.context
            generic_n4_child_profile_status = "not_established"
            generic_n4_child_profile_limitation_code = "generic_n4_child_profile_not_resolved"
    if generic_cycle_simulation_handoff is None:
        _resolve_candidate_context()
    if LOCAL_FIXTURE_CONTEXT in context:
        if fixture_simulation:
            fixture = context[LOCAL_FIXTURE_CONTEXT]
            issuer = getattr(fixture, "issuer", None)
            if getattr(issuer, "candidate_simulation_profile_config_ref", None) is not None:
                if (
                    generic_cycle_simulation_handoff is not None
                    or candidate_simulation_handoff is None
                    or n4_recursive_source is not None
                    or (n4_proposal_only and n4_proposal_only_origin != "derived_legacy_default")
                    or recursive_leaf_context_owner is None
                    or recursive_leaf_context_owner._verified_nl_job_scope
                    is not verified_nl_job_scope
                ):
                    raise DesignProblemAuthorityError(
                        "nl_fixture_candidate_root_handoff_not_established"
                    )
                local_candidate_root_currentness = _require_local_fixture_candidate_root_binding(
                    fixture=fixture,
                    problem=problem,
                    raw_request=raw_request,
                    producer_run_id=producer_run_id,
                    verified_nl_job_scope=verified_nl_job_scope,
                    physical_n5_budget_scope=physical_n5_budget_scope,
                    handoff=candidate_simulation_handoff,
                    currentness_resolver=candidate_simulation_currentness_resolver,
                )
                candidate_simulation_currentness_resolver = local_candidate_root_currentness
                # A configured, independently resolved scenario owner authorizes
                # only its own root. The derived fallback would instead try to
                # issue a separate simulation profile for each N4 child.
                n4_proposal_only = False
            else:
                # An ordinary grant is root-only. A separate server-side pair
                # must name the complete pre-N4 family for child simulation.
                if (
                    generic_cycle_simulation_handoff is None
                    or candidate_simulation_handoff is not None
                    or n4_recursive_source is not None
                    or generic_cycle_simulation_currentness_resolver is None
                    or generic_cycle_simulation_currentness_resolver() is not True
                ):
                    raise DesignProblemAuthorityError(
                        "nl_fixture_simulation_handoff_not_established"
                    )
                local_simulation_pair = _local_fixture_simulation_pair(
                    fixture=fixture,
                    handoff=generic_cycle_simulation_handoff,
                    problem=problem,
                    generic_owner=generic_cycle_simulation_admission_owner,
                    leaf_owner=recursive_leaf_context_owner,
                    scope=verified_nl_job_scope,
                    repo_root=repo_root,
                    candidate_intent=joint_interaction_candidate_intent,
                )
            if local_simulation_pair is not None:
                from .nl_fixture_bridge import LocalNLFixtureClient

                if type(root_n4_generation_client) is not LocalNLFixtureClient:
                    raise DesignProblemAuthorityError("nl_fixture_simulation_client_missing")

                def require_current_simulation() -> None:
                    """Recheck the original worker and physical budget before every operation."""
                    if (
                        generic_cycle_simulation_currentness_resolver is None
                        or generic_cycle_simulation_currentness_resolver() is not True
                        or physical_n5_budget_scope is None
                    ):
                        raise DesignProblemAuthorityError("nl_fixture_simulation_lease_expired")
                    physical_n5_budget_scope.require_current_physical_budget_scope()

                root_n4_generation_client = replace(
                    root_n4_generation_client,
                    n4_subject_ref=producer_problem_ref,
                    require_current_simulation=require_current_simulation,
                    simulation_profile_content_hash=(
                        generic_cycle_simulation_handoff.profile.content_hash
                    ),
                    simulation_candidate_intent=joint_interaction_candidate_intent,
                )
            elif local_candidate_root_currentness is not None:
                from .nl_fixture_bridge import LocalNLFixtureClient

                if type(root_n4_generation_client) is not LocalNLFixtureClient:
                    raise DesignProblemAuthorityError("nl_fixture_simulation_client_missing")

                def require_current_candidate_root() -> None:
                    """Recheck the root, worker lease and budget before dispatch."""
                    if local_candidate_root_currentness() is not True:
                        raise DesignProblemAuthorityError(
                            "nl_fixture_candidate_root_lease_or_budget_expired"
                        )

                root_n4_generation_client = replace(
                    root_n4_generation_client,
                    n4_subject_ref=producer_problem_ref,
                    require_current_simulation=require_current_candidate_root,
                    simulation_profile_content_hash=(
                        candidate_simulation_handoff.profile.content_hash
                    ),
                    simulation_candidate_intent=None,
                )
        elif cycle_substrate_context is not None or n4_recursive_source is not None:
            raise DesignProblemAuthorityError(
                "nl_fixture_route_changed", "Local fixture calls are limited to the root candidate."
            )
    if generic_cycle_simulation_handoff is None and (
        generic_cycle_simulation_currentness_resolver is not None
        or (
            generic_cycle_simulation_admission_owner is not None
            and generic_cycle_simulation_handoff_resolver is None
        )
    ):
        raise DesignProblemAuthorityError("generic_cycle_simulation_owner_without_handoff")

    # The served simulate-only lane derives recursive children from a real N4
    # result. A root profile is used only to run this producer; each child must
    # independently resolve its own configured profile and job context.
    if (
        n4_recursive_source is None
        and n4_proposal_only
        and execution_intent == "simulate_only"
        and candidate_simulation_handoff is not None
    ):
        if generation_source_repository is None:
            n4_child_profile_status = "not_established"
            n4_child_profile_limitation_code = (
                "n4_recursive_generation_source_repository_not_established"
            )
        else:
            from polisyos.runtime.quality.design_generation import (
                DesignGenerationOrganRun,
                derive_n4_candidate_child_problems,
            )
            from polisyos.runtime.quality.generation_cycle import N4GenerationPort

            root_source_port = N4GenerationPort(
                model_id=model_name,
                llm_client=root_n4_generation_client,
                repo_root=repo_root,
                cycle_substrate_context=cycle_substrate_context,
                producer_run_id=producer_run_id,
                producer_settlement_store=producer_settlement_store,
                call_observer=_observe_n4_call,
            )
            root_organ = await root_source_port(problem, cycle_index=0)
            if type(root_organ) is not DesignGenerationOrganRun:
                raise DesignProblemAuthorityError(
                    "n4_recursive_source_producer_untyped",
                    "The configured N4 source port did not return its canonical organ run.",
                )
            root_handoff = candidate_simulation_handoff
            source_ref = generation_source_repository.persist_ref(
                run_id=root_handoff.run_id,
                cycle_index=0,
                problem=problem,
                organ=root_organ,
                job_id=root_handoff.job_id,
                tenant_id=root_handoff.tenant_id,
                cell_id=root_handoff.cell_id,
            )
            loaded_source = generation_source_repository.load(
                source_ref,
                run_id=root_handoff.run_id,
                expected_job_id=root_handoff.job_id,
                expected_tenant_id=root_handoff.tenant_id,
                expected_cell_id=root_handoff.cell_id,
            )
            if (
                gy_content_hash(loaded_source.problem.model_dump(mode="json")) != problem_ref
                or gy_content_hash(loaded_source.generation_result.model_dump(mode="json"))
                != gy_content_hash(root_organ.result.model_dump(mode="json"))
                or loaded_source.cycle_substrate_context is None
                or loaded_source.cycle_substrate_context.content_hash
                != cycle_substrate_context.content_hash
                or loaded_source.generation_result.design_problem_ref != problem_ref
            ):
                raise DesignProblemAuthorityError(
                    "n4_recursive_source_readback_binding_mismatch",
                    "Fresh N4 source readback did not match the producing problem and context.",
                )
            n4_recursive_source_ref = source_ref
            n4_recursive_source_job_id = root_handoff.job_id
            n4_recursive_source_run_id = root_handoff.run_id
            n4_recursive_source_tenant_id = root_handoff.tenant_id
            n4_recursive_source_cell_id = root_handoff.cell_id
            n4_recursive_source_context_job_ref = root_handoff.context_job_ref
            n4_recursive_source_profile_config_ref = root_handoff.profile_config_ref
            n4_recursive_source_profile_selection_ref = root_handoff.profile.profile_selection_ref
            n4_recursive_source_result_status = loaded_source.generation_result.status
            n4_recursive_source = loaded_source.generation_result

            if loaded_source.generation_result.status != "generated":
                n4_child_profile_status = "not_established"
                n4_child_profile_limitation_code = "n4_recursive_source_generation_not_complete"
            else:
                children = derive_n4_candidate_child_problems(
                    problem,
                    loaded_source.generation_result,
                    model_id=model_name,
                )
                if not 1 <= len(children) <= 2:
                    n4_child_profile_status = "not_established"
                    n4_child_profile_limitation_code = (
                        "n4_recursive_child_count_outside_supported_profile"
                    )
                elif cycle_substrate_context_resolver is None:
                    n4_child_profile_status = "not_established"
                    n4_child_profile_limitation_code = (
                        "n4_recursive_child_context_resolver_not_established"
                    )
                else:
                    child_handoffs: dict[str, CandidateSimulationContextHandoff] = {}
                    child_bindings: list[CompiledN4ChildProfileBinding] = []
                    root_scope = (
                        root_handoff.job_id,
                        root_handoff.run_id,
                        root_handoff.tenant_id,
                        root_handoff.cell_id,
                    )
                    child_context_missing = False
                    for child in children:
                        child_ref = "design-problem://" + gy_content_hash(
                            child.problem.model_dump(mode="json")
                        ).removeprefix("sha256:")
                        resolved_child_context = cycle_substrate_context_resolver(child.problem)
                        if type(resolved_child_context) is not CandidateSimulationContextHandoff:
                            child_context_missing = True
                            break
                        child_scope = (
                            resolved_child_context.job_id,
                            resolved_child_context.run_id,
                            resolved_child_context.tenant_id,
                            resolved_child_context.cell_id,
                        )
                        if (
                            child_scope != root_scope
                            or resolved_child_context.profile.profile_selection_ref
                            == root_handoff.profile.profile_selection_ref
                        ):
                            raise DesignProblemAuthorityError(
                                "n4_recursive_child_context_scope_or_profile_reused",
                                "Each generated child needs its own same-job configured profile.",
                            )
                        child_handoffs[child_ref] = resolved_child_context
                        child_bindings.append(
                            CompiledN4ChildProfileBinding(
                                node_ref=child_ref,
                                design_problem_ref=gy_content_hash(
                                    child.problem.model_dump(mode="json")
                                ),
                                handoff=resolved_child_context,
                            )
                        )
                    if child_context_missing:
                        n4_child_profile_status = "not_established"
                        n4_child_profile_limitation_code = (
                            "n4_recursive_child_configured_profile_not_established"
                        )
                    else:
                        requested_iterations = (
                            recursive_budget_resolution.requested_max_iterations
                            if recursive_budget_resolution is not None
                            else recursive_budget.max_cycles_per_leaf
                        )
                        _effective_iterations, child_budget_resolution = (
                            _resolve_http_recursive_budget(
                                requested_iterations,
                                candidate_child_count=len(children),
                            )
                        )
                        recursive_budget_resolution = child_budget_resolution
                        recursive_budget = type(recursive_budget).model_validate(
                            child_budget_resolution.recursive_budget.model_dump(mode="python")
                        )
                        planned_child_handoffs = child_handoffs
                        n4_child_profile_bindings = tuple(child_bindings)
                        n4_child_profile_status = "resolved"
                        n4_child_profile_limitation_code = None
    if (
        n4_recursive_source is None
        and generic_cycle_simulation_handoff is not None
        and execution_intent == "simulate_only"
    ):
        if generation_source_repository is None or recursive_leaf_context_owner is None:
            generic_n4_child_profile_status = "not_established"
            generic_n4_child_profile_limitation_code = (
                "generic_n4_source_or_family_owner_not_established"
            )
        else:
            from polisyos.runtime.quality.design_generation import (
                DesignGenerationOrganRun,
            )
            from polisyos.runtime.quality.generation_cycle import (
                _resolve_n4_program_graph_link_context,
            )
            from polisyos.runtime.quality.generation_source import (
                _canonical_model_content_hash,
            )
            from polisyos.runtime.quality.recursive_generation_cycle import (
                RecursiveGenerationCycleError,
            )

            root_handoff = generic_cycle_simulation_handoff
            if candidate_source_profile_selection is not None:
                from polisyos.runtime.quality.generation_cycle import GenerationCycleController

                preparation_controller = GenerationCycleController(
                    generation_port=_generic_root_n4_generation_port(
                        model_id=model_name,
                        llm_client=root_n4_generation_client,
                        repo_root=repo_root,
                        cycle_substrate_context=root_handoff.context,
                    ),
                    model_id=model_name,
                    repo_root=repo_root,
                    catalog_run_profile=catalog_run_profile,
                    catalog_serving_source=catalog_serving_source,
                    fastlane_resolution_policy=fastlane_resolution_policy,
                    cycle_substrate_context=root_handoff.context,
                    candidate_cycle_context_artifact_owner=(
                        recursive_leaf_context_owner._context_owner
                    ),
                    candidate_cycle_verified_nl_job_scope=verified_nl_job_scope,
                    physical_n5_budget_scope=physical_n5_budget_scope,
                    generic_cycle_simulation_admission_owner=(
                        generic_cycle_simulation_admission_owner
                    ),
                    generic_cycle_simulation_handoff=root_handoff,
                    generic_cycle_simulation_currentness_resolver=(
                        generic_cycle_simulation_currentness_resolver
                    ),
                    promotion_runtime=promotion_runtime,
                    artifact_store=promotion_runtime.store,
                    eval_safety_verifier=eval_safety_verifier,
                    _producer_budget_reconciler=_producer_budget_reconciler,
                )
                preparation_controller._ensure_selected_candidate_source_profile(problem)
                generic_cycle_simulation_handoff = root_handoff = (
                    preparation_controller._generic_cycle_simulation_handoff
                )
                cycle_substrate_context = root_handoff.context
                if (
                    preparation_controller._generic_cycle_simulation_currentness_resolver()
                    is not True
                ):
                    raise DesignProblemAuthorityError(
                        "generic_cycle_simulation_source_profile_not_current"
                    )
            if local_simulation_pair is not None and (
                root_handoff.profile.content_hash != local_simulation_pair[0]
                or gy_content_hash(problem.model_dump(mode="json")) != producer_problem_ref
            ):
                raise DesignProblemAuthorityError("nl_fixture_simulation_parent_changed")
            root_link_context = _resolve_n4_program_graph_link_context(
                problem=problem,
                handoff=root_handoff,
                owner=generic_cycle_simulation_admission_owner,
                scope=verified_nl_job_scope,
                context_owner=recursive_leaf_context_owner._context_owner,
                repo_root=repo_root,
            )
            if (
                root_handoff.n4_child_profile_family_ref is None
                and root_link_context is not None
                and root_link_context.compiled_singleton
            ):
                generic_root_min_diverse_candidates = 1
            root_source_port = _generic_root_n4_generation_port(
                model_id=model_name,
                llm_client=root_n4_generation_client,
                repo_root=repo_root,
                cycle_substrate_context=root_handoff.context,
                producer_run_id=producer_run_id,
                producer_settlement_store=producer_settlement_store,
                call_observer=_observe_n4_call,
                min_diverse_candidates=generic_root_min_diverse_candidates,
                **(
                    {"first_draft_advisory": n4_advisory_preparer_for_domain(problem.domain)}
                    if n4_advisory_preparer_for_domain is not None
                    and root_n4_generation_port is None
                    else {}
                ),
            )
            root_organ = await root_source_port(
                problem,
                cycle_index=0,
                **(
                    {"selected_program_graph_link_context": root_link_context}
                    if root_link_context is not None
                    else {}
                ),
            )
            if type(root_organ) is not DesignGenerationOrganRun:
                raise DesignProblemAuthorityError(
                    "generic_n4_source_producer_untyped",
                    "The configured N4 source port did not return its canonical organ run.",
                )
            internal_source_run_id = producer_run_id or root_handoff.run_id
            source_ref = generation_source_repository.persist_ref(
                run_id=internal_source_run_id,
                expected_run_id=root_handoff.run_id,
                cycle_index=0,
                problem=problem,
                organ=root_organ,
                execution_scope=(
                    "contract_testing"
                    if enable_contract_testing_credal_source_attempts
                    else "production"
                ),
                job_id=root_handoff.job_id,
                tenant_id=root_handoff.tenant_id,
                cell_id=root_handoff.cell_id,
                context_job_ref=root_handoff.context_job_ref,
                profile_ref=root_handoff.profile_ref,
                n4_child_profile_family_ref=root_handoff.n4_child_profile_family_ref,
            )
            loaded_source = generation_source_repository.load(
                source_ref,
                run_id=internal_source_run_id,
                expected_run_id=root_handoff.run_id,
                expected_job_id=root_handoff.job_id,
                expected_tenant_id=root_handoff.tenant_id,
                expected_cell_id=root_handoff.cell_id,
                context_job_ref=root_handoff.context_job_ref,
                profile_ref=root_handoff.profile_ref,
                n4_child_profile_family_ref=root_handoff.n4_child_profile_family_ref,
            )
            if (
                _canonical_model_content_hash(loaded_source.problem)
                != _canonical_model_content_hash(problem)
                or _canonical_model_content_hash(loaded_source.generation_result)
                != _canonical_model_content_hash(root_organ.result)
                or loaded_source.cycle_substrate_context is None
                or _canonical_model_content_hash(loaded_source.cycle_substrate_context)
                != _canonical_model_content_hash(root_handoff.context)
                or loaded_source.generation_result.design_problem_ref != producer_problem_ref
            ):
                raise DesignProblemAuthorityError(
                    "generic_n4_source_readback_binding_mismatch",
                    "Fresh N4 source readback did not match the producer and generic handoff.",
                )
            n4_recursive_source_ref = source_ref
            n4_recursive_source_job_id = root_handoff.job_id
            n4_recursive_source_run_id = root_handoff.run_id
            n4_recursive_source_tenant_id = root_handoff.tenant_id
            n4_recursive_source_cell_id = root_handoff.cell_id
            n4_recursive_source_context_job_ref = root_handoff.context_job_ref
            n4_recursive_source_profile_ref = root_handoff.profile_ref
            n4_recursive_source_child_profile_family_ref = root_handoff.n4_child_profile_family_ref
            n4_recursive_source_profile_config_ref = root_handoff.profile.profile_id
            n4_recursive_source_profile_selection_ref = root_handoff.profile.profile_selection_ref
            n4_recursive_source_result_status = loaded_source.generation_result.status
            n4_recursive_source = loaded_source.generation_result
            if enable_contract_testing_credal_source_attempts:
                n4_credal_source_attempt_ref = (
                    generation_source_repository.persist_candidate_credal_source_attempt(
                        n4_source_ref=source_ref,
                        source_run_id=internal_source_run_id,
                        job_id=root_handoff.job_id,
                        run_id=root_handoff.run_id,
                        tenant_id=root_handoff.tenant_id,
                        cell_id=root_handoff.cell_id,
                        problem=problem,
                        context=root_handoff.context,
                        context_job_ref=root_handoff.context_job_ref,
                        profile_ref=root_handoff.profile_ref,
                        profile_id=root_handoff.profile.profile_id,
                        profile_selection_ref=root_handoff.profile.profile_selection_ref,
                        n4_child_profile_family_ref=(root_handoff.n4_child_profile_family_ref),
                    )
                )
            if loaded_source.generation_result.status != "generated":
                generic_n4_child_profile_status = "not_established"
                generic_n4_child_profile_limitation_code = (
                    "generic_n4_source_generation_not_complete"
                )
            elif root_handoff.n4_child_profile_family_ref is None:
                prefetched_generic_root_organ = root_organ
                generic_n4_child_profile_status = "not_established"
                generic_n4_child_profile_limitation_code = (
                    "generic_n4_child_profile_family_not_established"
                )
            else:
                try:
                    children, child_handoffs = (
                        recursive_leaf_context_owner.admit_n4_child_profile_family(
                            parent_problem=problem,
                            parent_handoff=root_handoff,
                            source_ref=source_ref,
                            source_run_id=internal_source_run_id,
                            source_repository=generation_source_repository,
                        )
                    )
                except RecursiveGenerationCycleError as exc:
                    if exc.code not in {
                        "recursive_generic_n4_child_family_denominator_mismatch",
                        "recursive_generic_n4_child_profile_not_in_pre_family",
                    }:
                        raise
                    generic_n4_child_profile_status = "not_established"
                    generic_n4_child_profile_limitation_code = exc.code
                else:
                    requested_iterations = (
                        recursive_budget_resolution.requested_max_iterations
                        if recursive_budget_resolution is not None
                        else recursive_budget.max_cycles_per_leaf
                    )
                    _effective_iterations, child_budget_resolution = _resolve_http_recursive_budget(
                        requested_iterations,
                        generic_child_count=len(children),
                    )
                    recursive_budget_resolution = child_budget_resolution
                    recursive_budget = type(recursive_budget).model_validate(
                        child_budget_resolution.recursive_budget.model_dump(mode="python")
                    )
                    n4_child_profile_set_ref = (
                        recursive_leaf_context_owner.persist_n4_child_profile_set(
                            parent_problem=problem,
                            parent_handoff=root_handoff,
                            source_ref=source_ref,
                            child_handoffs=child_handoffs,
                            source_run_id=internal_source_run_id,
                            source_repository=generation_source_repository,
                        )
                    )
                    generic_child_handoffs_by_node = child_handoffs
                    generic_n4_child_profile_status = "resolved"
                    generic_n4_child_profile_limitation_code = None
    if generic_cycle_simulation_handoff is not None:
        from polisyos.runtime.quality.cycle_substrate import (
            cycle_job_design_problem_ref,
        )

        problem_ref = cycle_job_design_problem_ref(problem)
    if cycle_substrate_context is None:
        scope_selection = _classify_target_world_scope_profile(target_world_scope_profile_id)
    else:
        scope_selection = None
    candidate_only_n4_route = (
        cycle_substrate_context is None
        and execution_intent == "candidate_only"
        and root_n4_generation_port is None
    )
    if candidate_only_n4_route or (n4_proposal_only and cycle_substrate_context is None):
        from polisyos.runtime.quality.design_generation import (
            generate_design_candidate_proposal_under_a,
        )

        proposal = await generate_design_candidate_proposal_under_a(
            problem,
            model_id=model_name,
            llm_client=root_n4_generation_client,
            repo_root=repo_root,
            producer_run_id=producer_run_id,
            producer_settlement_store=producer_settlement_store,
            call_observer=_observe_n4_call,
        )
        return N4CandidateProposalExecution(
            design_problem=problem,
            proposal=proposal,
            nl_preflight_cost_events=tuple(nl_preflight_cost_events),
            n4_generation_cost_events=tuple(n4_generation_cost_events),
            target_world_scope_profile_id=target_world_scope_profile_id,
            target_world_scope_status="not_established",
            target_world_scope_profile_status=(
                "profile_refresh_unavailable"
                if context_refresh_limitation_code is not None
                else scope_selection.status
                if scope_selection is not None
                else "profile_not_requested"
            ),
            target_world_scope_profile_limitation_code=context_refresh_limitation_code,
            target_world_model_record_ref=None,
        )
    # Generic simulate_only calls retain the recursive route unless the served
    # owner explicitly selects its N4-only subcomputation after intent replay.
    if cycle_substrate_context is None and root_n4_generation_port is not None:
        raise DesignProblemAuthorityError(
            "cycle_substrate_context_not_established",
            "The HTTP composition rejects an explicit N4 producer without one "
            "owner-bound CycleSubstrateContext.",
        )
    if (
        cycle_substrate_context is not None
        and cycle_substrate_context.design_problem_ref != problem_ref
    ):
        raise DesignProblemAuthorityError(
            "cycle_substrate_design_problem_mismatch",
            "CycleSubstrateContext must be content-bound to the compiled DesignProblem",
        )
    if cycle_substrate_context is not None:
        from polisyos.runtime.quality.cycle_substrate import (
            revalidate_cycle_substrate_context,
        )

        revalidate_cycle_substrate_context(cycle_substrate_context)

    if controller is not None:
        if getattr(controller, "_authority_scope", None) != "production":
            raise DesignProblemAuthorityError(
                "recursive_controller_not_production_scoped",
                "The HTTP composition rejects contract-testing recursive controllers.",
            )
        if getattr(controller, "_promotion_runtime", None) is not promotion_runtime:
            raise DesignProblemAuthorityError(
                "recursive_controller_foreign_promotion_runtime",
                "The HTTP composition requires its container-owned promotion runtime.",
            )
        if getattr(controller, "_eval_safety_verifier", None) is not eval_safety_verifier:
            raise DesignProblemAuthorityError(
                "recursive_controller_eval_safety_verifier_mismatch",
                "The injected recursive controller must retain the exact EvalSafety verifier.",
            )
        if (
            getattr(controller, "_epoch_subject_authority", None)
            is not promotion_runtime.epoch_subject_authority
            or getattr(controller, "_epoch_validity_gate", None)
            is not promotion_runtime.epoch_validity_gate
            or getattr(controller, "_epoch_n9_evidence_resolver", None)
            is not promotion_runtime.epoch_n9_evidence_resolver
        ):
            raise DesignProblemAuthorityError(
                "recursive_controller_epoch_owner_binding_mismatch",
                "The HTTP composition derives every epoch dependency from one runtime.",
            )
        controller_repo_root = getattr(controller, "_repo_root", None)
        caller_repo_root = repo_root.resolve() if repo_root is not None else None
        if controller_repo_root != caller_repo_root:
            raise DesignProblemAuthorityError(
                "recursive_controller_repo_root_mismatch",
                "The injected recursive controller must retain the exact source checkout "
                "identity supplied by the HTTP composition.",
            )
        if getattr(controller, "_catalog_run_profile", None) != catalog_run_profile:
            raise DesignProblemAuthorityError(
                "recursive_controller_catalog_run_profile_mismatch",
                "The recursive controller must retain the selected Catalog run profile.",
            )
        if getattr(controller, "_catalog_serving_source", None) is not catalog_serving_source:
            raise DesignProblemAuthorityError(
                "recursive_controller_catalog_source_mismatch",
                "The recursive controller must retain the exact resolved Catalog source.",
            )
        if getattr(controller, "_capability_resolver", None) is not capability_resolver:
            raise DesignProblemAuthorityError(
                "recursive_controller_capability_resolver_mismatch",
                "The recursive controller must retain the exact composition-owned resolver.",
            )
        if (
            getattr(controller, "_measurement_root_execution_binding", None)
            is not measurement_root_execution_binding
        ):
            raise DesignProblemAuthorityError(
                "recursive_controller_measurement_scope_binding_mismatch",
                "The controller must retain the exact immutable control-job admission binding.",
            )
        resolved_controller = controller
    else:
        resolved_controller = build_default_recursive_generation_cycle_controller(
            repo_root=repo_root,
            model_id=model_name,
            catalog_run_profile=catalog_run_profile,
            catalog_serving_source=catalog_serving_source,
            fastlane_resolution_policy=fastlane_resolution_policy,
            capability_resolver=capability_resolver,
            promotion_runtime=promotion_runtime,
            eval_safety_verifier=eval_safety_verifier,
            measurement_root_execution_binding=measurement_root_execution_binding,
            native_derivation_planning_selector=native_derivation_planning_selector,
        )

    # The internal candidate-child route takes complete immutable actual N4
    # source. HTTP request dictionaries cannot allocate this source or owner.
    problems_by_node = None
    contexts_by_node = None
    handoffs_by_node = None
    generation_ports_by_node = None
    generic_handoffs_by_node: dict[str, GenericCycleSimulationContextHandoffV1] | None = None
    if local_candidate_root_currentness is not None and n4_recursive_source is not None:
        raise DesignProblemAuthorityError("nl_fixture_candidate_root_handoff_not_established")
    if n4_recursive_source is not None and (
        n4_child_profile_status == "resolved"
        or generic_n4_child_profile_status == "resolved"
        or n4_recursive_source_ref is None
    ):
        from polisyos.runtime.quality.design_generation import (
            derive_n4_candidate_child_problems,
        )
        from polisyos.runtime.quality.generation_cycle import N4GenerationPort

        if execution_intent != "simulate_only" or root_evaluation_context is not None:
            raise DesignProblemAuthorityError("n4_recursive_child_intent_not_candidate")
        if type(recursive_leaf_context_owner) is not RecursiveLeafContextOwner:
            raise DesignProblemAuthorityError("n4_recursive_child_context_owner_missing")
        children = derive_n4_candidate_child_problems(
            problem, n4_recursive_source, model_id=model_name
        )
        if not children:
            raise DesignProblemAuthorityError("n4_recursive_child_source_empty")
        if (
            recursive_budget_resolution is None
            or recursive_budget_resolution.child_budget_profile
            != (
                "n4-source-complete-child-set.v1"
                if generic_n4_child_profile_status == "resolved"
                else "candidate-lever-exploration-at-most-2.v1"
            )
            or recursive_budget_resolution.requested_candidate_children != len(children)
            or recursive_budget_resolution.effective_candidate_children != len(children)
            or recursive_budget.max_depth != 1
            or recursive_budget.max_nodes != 1 + len(children)
        ):
            raise DesignProblemAuthorityError("n4_recursive_child_supported_budget_missing")
        if generic_n4_child_profile_status == "resolved":
            if (
                generic_cycle_simulation_handoff is None
                or n4_child_profile_set_ref is None
                or generation_source_repository is None
            ):
                raise DesignProblemAuthorityError("generic_n4_child_profile_set_inputs_missing")
            family = recursive_leaf_context_owner.load_n4_child_profile_set(
                n4_child_profile_set_ref,
                expected_job_id=generic_cycle_simulation_handoff.job_id,
                expected_run_id=generic_cycle_simulation_handoff.run_id,
                expected_tenant_id=generic_cycle_simulation_handoff.tenant_id,
                expected_cell_id=generic_cycle_simulation_handoff.cell_id,
                expected_parent_handoff=generic_cycle_simulation_handoff,
                source_repository=generation_source_repository,
            )
            if len(family.children) != len(children):
                raise DesignProblemAuthorityError(
                    "generic_n4_child_profile_family_source_denominator_mismatch"
                )
            family_rows = {row.node_ref: row for row in family.children}
            from polisyos.runtime.quality.cycle_substrate import (
                cycle_job_design_problem_ref,
            )

            actual_children = {
                "design-problem://"
                + cycle_job_design_problem_ref(child.problem).removeprefix("sha256:"): child
                for child in children
            }
            if set(family_rows) != set(actual_children):
                raise DesignProblemAuthorityError(
                    "generic_n4_child_profile_family_source_denominator_mismatch"
                )
            problems_by_node = {}
            contexts_by_node = {}
            generic_handoffs_by_node = {}
            generation_ports_by_node = {}
            root_scope = (
                generic_cycle_simulation_handoff.job_id,
                generic_cycle_simulation_handoff.run_id,
                generic_cycle_simulation_handoff.tenant_id,
                generic_cycle_simulation_handoff.cell_id,
            )
            child_items = actual_children.items()
            if fixture_simulation and local_simulation_pair is not None:
                child_items = (
                    (row.node_ref, actual_children[row.node_ref]) for row in family.children
                )
            used_simulation_child_hashes: set[str] = set()
            for node_ref, child in child_items:
                row = family_rows[node_ref]
                handoff = generic_child_handoffs_by_node.get(node_ref)
                if (
                    handoff is None
                    or handoff != row.handoff
                    or row.problem != child.problem
                    or (
                        handoff.job_id,
                        handoff.run_id,
                        handoff.tenant_id,
                        handoff.cell_id,
                    )
                    != root_scope
                ):
                    raise DesignProblemAuthorityError(
                        "generic_n4_child_profile_family_current_binding_mismatch"
                    )
                problems_by_node[node_ref] = child.problem
                contexts_by_node[node_ref] = handoff.context
                generic_handoffs_by_node[node_ref] = handoff
                min_diverse_candidates = (
                    1
                    if len(child.problem.candidate_lever_space.candidate_levers) == 1
                    and len(row.source_atom_refs) == 1
                    else 3
                )
                child_client = None
                if fixture_simulation:
                    from polisyos.runtime.quality.cycle_substrate import (
                        cycle_job_design_problem_ref,
                    )

                    from .nl_fixture_bridge import (
                        LocalNLFixtureClient,
                        rebind_local_n4_fixture_child_client,
                    )

                    child_subject = cycle_job_design_problem_ref(child.problem)
                    if (
                        local_simulation_pair is None
                        or len(family.children) != len(local_simulation_pair) - 1
                        or handoff.profile.profile_selection_kind != "n4_candidate_child"
                        or handoff.profile.content_hash not in local_simulation_pair[1:]
                        or handoff.profile.content_hash in used_simulation_child_hashes
                        or type(root_n4_generation_client) is not LocalNLFixtureClient
                        or child_subject == producer_problem_ref
                        or generic_cycle_simulation_currentness_resolver is None
                        or generic_cycle_simulation_currentness_resolver() is not True
                        or physical_n5_budget_scope is None
                    ):
                        raise DesignProblemAuthorityError("nl_fixture_simulation_child_mismatch")
                    physical_n5_budget_scope.require_current_physical_budget_scope()
                    used_simulation_child_hashes.add(handoff.profile.content_hash)
                    child_client = replace(
                        root_n4_generation_client,
                        n4_subject_ref=child_subject,
                        simulation_profile_content_hash=handoff.profile.content_hash,
                        simulation_candidate_intent=joint_interaction_candidate_intent,
                    )
                generation_ports_by_node[node_ref] = N4GenerationPort(
                    model_id=model_name,
                    llm_client=child_client,
                    repo_root=repo_root,
                    cycle_substrate_context=handoff.context,
                    producer_run_id=producer_run_id,
                    producer_settlement_store=producer_settlement_store,
                    call_observer=_observe_n4_call,
                    min_diverse_candidates=min_diverse_candidates,
                    revision_client_rebinder=(
                        rebind_local_n4_fixture_child_client if fixture_simulation else None
                    ),
                )
            if (
                fixture_simulation
                and local_simulation_pair is not None
                and (used_simulation_child_hashes != set(local_simulation_pair[1:]))
            ):
                raise DesignProblemAuthorityError("nl_fixture_simulation_family_mismatch")
        else:
            if cycle_substrate_context_resolver is None:
                raise DesignProblemAuthorityError("n4_recursive_child_context_resolver_missing")
            problems_by_node = {}
            contexts_by_node = {}
            handoffs_by_node = {}
            generation_ports_by_node = {}
            root_scope = (
                (
                    candidate_simulation_handoff.job_id,
                    candidate_simulation_handoff.run_id,
                    candidate_simulation_handoff.tenant_id,
                    candidate_simulation_handoff.cell_id,
                )
                if candidate_simulation_handoff is not None
                else None
            )
            for child in children:
                child_ref = "design-problem://" + gy_content_hash(
                    child.problem.model_dump(mode="json")
                ).removeprefix("sha256:")
                handoff = planned_child_handoffs.get(child_ref)
                if handoff is None:
                    handoff = cycle_substrate_context_resolver(child.problem)
                if type(handoff) is not CandidateSimulationContextHandoff:
                    raise DesignProblemAuthorityError(
                        "n4_recursive_child_configured_context_missing"
                    )
                scope = (
                    handoff.job_id,
                    handoff.run_id,
                    handoff.tenant_id,
                    handoff.cell_id,
                )
                if root_scope is not None and scope != root_scope:
                    raise DesignProblemAuthorityError("n4_recursive_child_job_scope_mismatch")
                problems_by_node[child_ref] = child.problem
                contexts_by_node[child_ref] = handoff.context
                handoffs_by_node[child_ref] = handoff
                generation_ports_by_node[child_ref] = N4GenerationPort(
                    model_id=model_name,
                    repo_root=repo_root,
                    cycle_substrate_context=handoff.context,
                    candidate_simulation_handoff=handoff,
                    producer_run_id=producer_run_id,
                    producer_settlement_store=producer_settlement_store,
                    call_observer=_observe_n4_call,
                )

    root_ref = f"design-problem://{problem_ref.removeprefix('sha256:')}"
    if (
        not generation_ports_by_node
        and root_n4_generation_port is None
        and candidate_simulation_handoff is not None
    ):
        from polisyos.runtime.quality.generation_cycle import N4GenerationPort

        generation_ports_by_node = {
            root_ref: N4GenerationPort(
                model_id=model_name,
                llm_client=(
                    root_n4_generation_client
                    if local_candidate_root_currentness is not None
                    else None
                ),
                repo_root=repo_root,
                cycle_substrate_context=cycle_substrate_context,
                candidate_simulation_handoff=candidate_simulation_handoff,
                producer_run_id=producer_run_id,
                producer_settlement_store=producer_settlement_store,
                call_observer=_observe_n4_call,
            )
        }
    if prefetched_generic_root_organ is not None:
        # The root is a generic leaf when no child family was configured. Reuse
        # its actual N4 organ; fallback among its members never regenerates N4.
        generation_ports_by_node = {
            root_ref: _generic_root_n4_generation_port(
                model_id=model_name,
                llm_client=root_n4_generation_client,
                repo_root=repo_root,
                cycle_substrate_context=cycle_substrate_context,
                producer_run_id=producer_run_id,
                producer_settlement_store=producer_settlement_store,
                call_observer=_observe_n4_call,
                prefetched_organ_run=prefetched_generic_root_organ,
                min_diverse_candidates=generic_root_min_diverse_candidates,
            )
        }
    recursive_graph = _derive_budgeted_recursive_graph(
        root_ref=root_ref,
        child_refs=tuple(problems_by_node or ()),
        recursive_budget=recursive_budget,
        resolution=recursive_budget_resolution,
    )
    parent_joint_requests = _parent_joint_simulation_requests_by_node(root_ref, problem)
    parent_joint_candidate_selections: dict[str, object] = {}
    parent_joint_candidate_currentness: dict[str, object] = {}
    authored_joint_requirement_basis = None
    if joint_interaction_candidate_intent is not None:
        if any(
            key in problem.runtime_hints
            for key in (
                "joint_simulation_request",
                "joint_simulation_horizon",
                "joint_simulation_engine_plan",
                "joint_simulation_variable_map",
                "joint_simulation_baseline_state",
                "joint_simulation_comparator_refs",
                "joint_simulation_seed",
                "joint_simulation_replications",
                "joint_simulation_world_credal_state_before",
            )
        ):
            raise DesignProblemAuthorityError("joint_interaction_candidate_caller_axes_forbidden")
        if (
            generic_cycle_simulation_handoff is None
            or generic_cycle_simulation_admission_owner is None
            or n4_recursive_source is None
            or n4_recursive_source_ref is None
            or generic_n4_child_profile_status != "resolved"
            or n4_child_profile_set_ref is None
            or generation_source_repository is None
            or generic_cycle_simulation_currentness_resolver is None
        ):
            raise DesignProblemAuthorityError(
                "joint_interaction_candidate_parent_source_or_profile_not_established"
            )
        from polisyos.runtime.quality.cycle_substrate import (
            cycle_job_design_problem_ref,
        )
        from polisyos.runtime.quality.design_generation import (
            derive_n4_candidate_child_problems,
        )

        parent_children = derive_n4_candidate_child_problems(
            problem,
            n4_recursive_source,
            model_id=model_name,
        )
        expected_child_node_refs = tuple(
            "design-problem://"
            + cycle_job_design_problem_ref(child.problem).removeprefix("sha256:")
            for child in parent_children
        )
        if (
            tuple(problems_by_node or ()) != expected_child_node_refs
            or len(parent_children) != len(expected_child_node_refs)
            or n4_recursive_source.status != "generated"
        ):
            raise DesignProblemAuthorityError(
                "joint_interaction_candidate_child_denominator_not_established"
            )
        selection, request = _build_parent_joint_candidate_request(
            candidate_intent=joint_interaction_candidate_intent,
            problem=problem,
            source_result=n4_recursive_source,
            source_ref=n4_recursive_source_ref,
            child_problems=parent_children,
            child_node_refs=expected_child_node_refs,
            model_id=model_name,
            handoff=generic_cycle_simulation_handoff,
            admission_owner=generic_cycle_simulation_admission_owner,
            source_repository=generation_source_repository,
            verified_nl_job_scope=verified_nl_job_scope,
            request_payload_ref=joint_interaction_request_payload_ref,
        )
        parent_joint_requests = {root_ref: request}
        parent_joint_candidate_selections = {root_ref: selection}
        selected_parent_currentness = (
            recursive_leaf_context_owner.generic_root_currentness_resolver(
                handoff=generic_cycle_simulation_handoff,
                problem=problem,
                currentness=generic_cycle_simulation_currentness_resolver,
            )
        )
        if joint_interaction_candidate_intent == "authored_joint_components.v1":
            from polisyos.runtime.http.services.control.temporal_scope import (
                read_authored_joint_request_payload,
            )
            from polisyos.runtime.quality.recursive_generation_cycle import (
                ParentJointCandidateSelectionV3,
            )

            if verified_nl_job_scope is None or joint_interaction_request_payload_ref is None:
                raise DesignProblemAuthorityError("recursive_authored_joint_request_owner_missing")
            selected_store = generic_cycle_simulation_admission_owner.store
            selected_handoff = generic_cycle_simulation_handoff
            selected_ref = joint_interaction_request_payload_ref
            selected_digest = verified_nl_job_scope.intent_digest
            source_question = problem.nl_provenance.raw_request
            live_resolver = selected_parent_currentness

            def authored_request_is_current() -> bool:
                if live_resolver() is not True:
                    return False
                try:
                    payload = read_authored_joint_request_payload(
                        store=selected_store,
                        request_payload_ref=selected_ref,
                        expected_job_id=selected_handoff.job_id,
                        expected_run_id=selected_handoff.run_id,
                        expected_tenant_id=selected_handoff.tenant_id,
                        expected_cell_id=selected_handoff.cell_id,
                        expected_intent_digest=selected_digest,
                    )
                except (OSError, TypeError, ValueError):
                    return False
                return payload["request"] == source_question

            parent_joint_candidate_currentness = {root_ref: authored_request_is_current}
            if (
                type(selection) is not ParentJointCandidateSelectionV3
                or not authored_request_is_current()
            ):
                raise DesignProblemAuthorityError("recursive_authored_joint_request_not_current")
            authored_joint_requirement_basis = _persist_authored_joint_candidate_requirements(
                selection=selection,
                request=request,
                handoff=generic_cycle_simulation_handoff,
                admission_owner=generic_cycle_simulation_admission_owner,
                source_repository=generation_source_repository,
                capability_resolver=capability_resolver,
                repo_root=repo_root,
            )
        else:
            parent_joint_candidate_currentness = {root_ref: selected_parent_currentness}
    from polisyos.runtime.quality.generation_cycle import (
        _N4CandidateScenarioProposalOnlyError,
    )

    def keep_candidate_n5_cut(cut: _CandidateN5Cut) -> None:
        if (
            candidate_n5_pause_callback is None
            or len(recursive_graph.node_refs) != 1
            or candidate_simulation_handoff is None
            or cycle_substrate_context is None
            or n4_child_profile_status == "resolved"
            or generic_cycle_simulation_handoff is not None
            or parent_joint_requests
            or problem.candidate_acquisition_intents is not None
        ):
            return
        candidate_n5_pause_callback(
            cut,
            _CandidateN5Composition(
                graph=recursive_graph,
                budget=recursive_budget,
                budget_state=budget_state.model_copy(deep=True),
                budget_resolution=recursive_budget_resolution,
                cycle_substrate_context_ref=cycle_substrate_context.content_hash,
                nl_preflight_cost_events=tuple(nl_preflight_cost_events),
                n4_generation_cost_events=tuple(n4_generation_cost_events),
                planning_n4_source_ref=n4_recursive_source_ref,
                child_profile_limitation_code=n4_child_profile_limitation_code,
            ),
        )

    try:
        recursive_run = await resolved_controller.run(
            recursive_graph,
            problems_by_node={root_ref: problem, **(problems_by_node or {})},
            budget_state=budget_state,
            _producer_budget_reconciler=_producer_budget_reconciler,
            physical_n5_budget_scope=physical_n5_budget_scope,
            recursive_budget=recursive_budget,
            **(
                {"candidate_n5_pause_callback": keep_candidate_n5_cut}
                if candidate_n5_pause_callback is not None
                else {}
            ),
            joint_simulation_requests_by_node=parent_joint_requests,
            joint_candidate_selections_by_node=parent_joint_candidate_selections,
            joint_candidate_currentness_resolvers_by_node=parent_joint_candidate_currentness,
            cycle_substrate_contexts_by_node=contexts_by_node
            or (
                {root_ref: cycle_substrate_context} if cycle_substrate_context is not None else None
            ),
            candidate_simulation_handoffs_by_node=handoffs_by_node
            or (
                {root_ref: candidate_simulation_handoff}
                if candidate_simulation_handoff is not None
                else None
            ),
            candidate_simulation_currentness_resolvers_by_node={}
            if handoffs_by_node
            else (
                {root_ref: candidate_simulation_currentness_resolver}
                if candidate_simulation_handoff is not None
                and candidate_simulation_currentness_resolver is not None
                else None
            ),
            n4_generation_ports_by_node=generation_ports_by_node
            or (
                {root_ref: root_n4_generation_port} if root_n4_generation_port is not None else None
            ),
            evaluation_contexts_by_node=None
            if handoffs_by_node
            else (
                {root_ref: root_evaluation_context} if root_evaluation_context is not None else None
            ),
            execution_intents_by_node=dict.fromkeys(
                problems_by_node or (root_ref,), execution_intent
            ),
            leaf_context_owner=recursive_leaf_context_owner,
            generic_simulation_handoffs_by_node=generic_handoffs_by_node
            or (
                {root_ref: generic_cycle_simulation_handoff}
                if prefetched_generic_root_organ is not None
                else None
            ),
            generic_simulation_currentness_resolvers_by_node=(
                {root_ref: generic_cycle_simulation_currentness_resolver}
                if prefetched_generic_root_organ is not None
                and generic_cycle_simulation_currentness_resolver is not None
                else None
            ),
            generic_n4_child_profile_set_ref=n4_child_profile_set_ref
            if generic_handoffs_by_node
            else None,
            generic_n4_source_repository=generation_source_repository
            if generic_handoffs_by_node
            else None,
            generic_parent_handoff=generic_cycle_simulation_handoff
            if generic_handoffs_by_node
            else None,
        )
    except _N4CandidateScenarioProposalOnlyError as signal:
        return N4CandidateScenarioProposalOnlyExecution(
            design_problem=problem,
            source_ref=signal.source_ref,
            limitation_code=signal.limitation_code,
        )
    if isinstance(recursive_run, RecursiveGenerationCyclePartialRunV4):
        from polisyos.scientist.orchestration.engine import ProducerBudgetObserver

        if type(_producer_budget_reconciler) is not ProducerBudgetObserver:
            raise DesignProblemAuthorityError("recursive_capacity_partial_owner_not_established")
        verify_recursive_standard_n5_capacity_partial_run(
            recursive_run,
            observer=_producer_budget_reconciler,
            store=promotion_runtime.store,
        )
    limitations: list[OpenWorldRiskPublicLimitation] = []
    if isinstance(recursive_run, RecursiveGenerationCycleRun):
        seen_vector_refs: set[str] = set()
        from polisyos.runtime.quality.generation_cycle import (
            GenerationCycleError,
            eligible_n9_source_for_run,
        )

        for leaf in recursive_run.leaf_nodes:
            cycle_run = leaf.cycle_run
            if cycle_run is None:  # pragma: no cover - enforced by RecursiveCycleNode
                continue
            if cycle_run.promotion_port.reason == (
                "epoch_validity_refused:policy_admission_missing"
            ):
                for limitation in project_pre_n9_open_world_limitations(
                    run=cycle_run,
                    design_problem=problem,
                    resolver=promotion_runtime.resolver,
                    repo_root=repo_root,
                ):
                    vector_key = str(limitation.vector_artifact_ref.artifact_id)
                    if vector_key in seen_vector_refs:
                        raise PublicExportRedactionError("open_world_projection_duplicate")
                    seen_vector_refs.add(vector_key)
                    limitations.append(limitation)
            try:
                n9_source = eligible_n9_source_for_run(cycle_run)
            except GenerationCycleError as exc:
                raise PublicExportRedactionError(
                    exc.code,
                    str(exc),
                ) from exc
            if n9_source is None:
                if cycle_run.promotion_port.receipts:
                    raise PublicExportRedactionError(
                        "generation_cycle_blocked_before_n9_cannot_supply_receipt"
                    )
                continue
            for receipt_payload in n9_source.promotion_port.receipts:
                try:
                    receipt = CanonicalPromotionReceipt.model_validate(receipt_payload)
                except ValueError as exc:
                    raise PublicExportRedactionError(
                        "promotion_receipt_invalid",
                        str(exc),
                    ) from exc
                if promotion_runtime is None:
                    raise PublicExportRedactionError("open_world_resolver_not_established")
                limitation = project_promotion_open_world_limitation(
                    run=cycle_run,
                    design_problem=problem,
                    receipt=receipt,
                    resolver=promotion_runtime.resolver,
                    repo_root=repo_root,
                    n9_source=n9_source,
                )
                if limitation is None:
                    continue
                vector_key = str(limitation.vector_artifact_ref.artifact_id)
                if vector_key in seen_vector_refs:
                    raise PublicExportRedactionError("open_world_projection_duplicate")
                seen_vector_refs.add(vector_key)
                limitations.append(limitation)
    recursive_run_payload = recursive_run.model_dump(
        mode="json",
        exclude={"leaf_nodes"},
    )
    payload = {
        "schema_version": (
            COMPILED_RECURSIVE_GENERATION_CYCLE_CREDAL_SOURCE_ATTEMPT_SCHEMA_VERSION
            if n4_credal_source_attempt_ref is not None
            else COMPILED_RECURSIVE_GENERATION_CYCLE_GENERIC_PROFILE_SCHEMA_VERSION
            if (
                generic_cycle_simulation_handoff is not None
                or generic_n4_child_profile_status != "not_attempted"
                or n4_child_profile_set_ref is not None
            )
            else COMPILED_RECURSIVE_GENERATION_CYCLE_COST_SCHEMA_VERSION
            if (
                nl_preflight_cost_events
                or n4_generation_cost_events
                or n4_recursive_source_ref is not None
                or n4_child_profile_status != "not_attempted"
            )
            else COMPILED_RECURSIVE_GENERATION_CYCLE_FAILED_PARTIAL_SCHEMA_VERSION
            if isinstance(recursive_run, RecursiveGenerationCyclePartialRunV3)
            else COMPILED_RECURSIVE_GENERATION_CYCLE_CAPACITY_PARTIAL_SCHEMA_VERSION
            if isinstance(recursive_run, RecursiveGenerationCyclePartialRunV4)
            else COMPILED_RECURSIVE_GENERATION_CYCLE_PARTIAL_SCHEMA_VERSION
            if isinstance(recursive_run, RecursiveGenerationCyclePartialRunV2)
            else COMPILED_RECURSIVE_GENERATION_CYCLE_SCHEMA_VERSION
        ),
        "design_problem_ref": problem_ref,
        "design_problem": problem.model_dump(mode="json"),
        "cycle_substrate_context_ref": (
            cycle_substrate_context.content_hash if cycle_substrate_context is not None else None
        ),
        "recursive_run": recursive_run_payload,
    }
    if nl_preflight_cost_events:
        payload["nl_preflight_cost_events"] = [
            event.model_dump(mode="json") for event in nl_preflight_cost_events
        ]
    if n4_generation_cost_events:
        payload["n4_generation_cost_events"] = [
            event.model_dump(mode="json") for event in n4_generation_cost_events
        ]
    if n4_recursive_source_ref is not None:
        payload.update(
            {
                "n4_recursive_source_ref": n4_recursive_source_ref.model_dump(mode="json"),
                "n4_recursive_source_job_id": n4_recursive_source_job_id,
                "n4_recursive_source_run_id": n4_recursive_source_run_id,
                "n4_recursive_source_tenant_id": n4_recursive_source_tenant_id,
                "n4_recursive_source_cell_id": n4_recursive_source_cell_id,
                "n4_recursive_source_context_job_ref": (
                    n4_recursive_source_context_job_ref.model_dump(mode="json")
                    if n4_recursive_source_context_job_ref is not None
                    else None
                ),
                "n4_recursive_source_profile_config_ref": (n4_recursive_source_profile_config_ref),
                "n4_recursive_source_profile_selection_ref": (
                    n4_recursive_source_profile_selection_ref
                ),
                "n4_recursive_source_result_status": n4_recursive_source_result_status,
            }
        )
    if n4_child_profile_status != "not_attempted":
        payload["n4_child_profile_status"] = n4_child_profile_status
    if n4_child_profile_bindings:
        payload["n4_child_profile_bindings"] = [
            row.model_dump(mode="json") for row in n4_child_profile_bindings
        ]
    if n4_child_profile_limitation_code is not None:
        payload["n4_child_profile_limitation_code"] = n4_child_profile_limitation_code
    if generic_cycle_simulation_handoff is not None:
        payload["generic_cycle_simulation_handoff"] = generic_cycle_simulation_handoff.model_dump(
            mode="json"
        )
    if generic_n4_child_profile_status != "not_attempted":
        payload["generic_n4_child_profile_status"] = generic_n4_child_profile_status
    if n4_child_profile_set_ref is not None:
        payload["n4_child_profile_set_ref"] = n4_child_profile_set_ref.model_dump(mode="json")
    if n4_credal_source_attempt_ref is not None:
        payload["n4_credal_source_attempt_ref"] = n4_credal_source_attempt_ref.model_dump(
            mode="json"
        )
    if generic_n4_child_profile_limitation_code is not None:
        payload["generic_n4_child_profile_limitation_code"] = (
            generic_n4_child_profile_limitation_code
        )
    if recursive_budget_resolution is not None:
        payload["recursive_budget_resolution"] = recursive_budget_resolution.model_dump(mode="json")
    if limitations:
        payload["open_world_risk_limitations"] = tuple(
            row.model_dump(mode="json") for row in limitations
        )
    compiled = CompiledRecursiveGenerationCycleRun.model_validate(
        {
            **payload,
            # Preserve the live recursive object so its leaf simulation keeps
            # the exact owner WMR internal provenance handle.  The JSON
            # projection above remains the content-hash/public-artifact view.
            "recursive_run": recursive_run,
            "recursive_budget_resolution": recursive_budget_resolution,
            "nl_preflight_cost_events": tuple(nl_preflight_cost_events),
            "n4_generation_cost_events": tuple(n4_generation_cost_events),
            "n4_recursive_source_ref": n4_recursive_source_ref,
            "n4_recursive_source_job_id": n4_recursive_source_job_id,
            "n4_recursive_source_run_id": n4_recursive_source_run_id,
            "n4_recursive_source_tenant_id": n4_recursive_source_tenant_id,
            "n4_recursive_source_cell_id": n4_recursive_source_cell_id,
            "n4_recursive_source_context_job_ref": (n4_recursive_source_context_job_ref),
            "n4_recursive_source_profile_config_ref": (n4_recursive_source_profile_config_ref),
            "n4_recursive_source_profile_selection_ref": (
                n4_recursive_source_profile_selection_ref
            ),
            "n4_recursive_source_result_status": n4_recursive_source_result_status,
            "n4_child_profile_status": n4_child_profile_status,
            "n4_child_profile_bindings": n4_child_profile_bindings,
            "n4_child_profile_limitation_code": n4_child_profile_limitation_code,
            "generic_cycle_simulation_handoff": generic_cycle_simulation_handoff,
            "generic_n4_child_profile_status": generic_n4_child_profile_status,
            "n4_child_profile_set_ref": n4_child_profile_set_ref,
            **(
                {"n4_credal_source_attempt_ref": n4_credal_source_attempt_ref}
                if n4_credal_source_attempt_ref is not None
                else {}
            ),
            "generic_n4_child_profile_limitation_code": (generic_n4_child_profile_limitation_code),
            "content_hash": gy_content_hash(payload),
        }
    )
    compiled._authored_joint_requirement_basis = authored_joint_requirement_basis
    if advisory_memory_retention_profile is not None:
        compiled._n4_advisory_memory_publication = _N4AdvisoryMemoryPublication(
            profile=advisory_memory_retention_profile,
            verified_scope=verified_nl_job_scope,
            source_repository=generation_source_repository,
            source_ref=n4_recursive_source_ref,
            source_run_id=n4_recursive_source_run_id,
            context_job_ref=n4_recursive_source_context_job_ref,
            profile_ref=n4_recursive_source_profile_ref,
            child_profile_family_ref=n4_recursive_source_child_profile_family_ref,
            repo_root=repo_root or Path.cwd(),
        )
    if local_simulation_pair is not None or local_candidate_root_currentness is not None:
        from .nl_fixture_bridge import LocalNLFixtureJob

        fixture = context.get(LOCAL_FIXTURE_CONTEXT)
        if type(fixture) is not LocalNLFixtureJob or fixture.issuer.verify_complete is None:
            raise DesignProblemAuthorityError("nl_fixture_simulation_incomplete")
        fixture.issuer.verify_complete(fixture.authenticated)
    return compiled


def _require_n4_advisory_selected_lesson_ref(
    ref: ArtifactRef,
    *,
    error_code: Literal[
        "n4_advisory_memory_preindex_profile_missing",
        "n4_advisory_memory_selected_profile_missing",
    ],
) -> ArtifactRef:
    """Require the owner-selected CAS profile for an advisory lesson read."""
    if type(ref) is not ArtifactRef or ref.manifest_profile_sha256 is None:
        raise ValueError(error_code)
    return ref


def _publish_n4_owner_bound_search_cue(
    *,
    profile: AdvisoryMemoryRetentionProfile,
    delivery: N4AdvisoryMemoryRetentionDeliveryV1,
    source_repository: GenerationSourceRepository | None,
    compiled: CompiledRecursiveGenerationCycleRun,
    repo_root: Path,
) -> ArtifactRef | None:
    """Retain one rederived owner lever as future search guidance only.

    The N4 candidate and grounding decisions are preserved as candidate facts;
    they are never used to select the retained row or upgraded by this writer.
    """
    from polisyos.core.artifacts import (
        artifact_ref_identity_key,
        input_ref_from_artifact_ref,
        read_core_manifest_profile,
    )
    from polisyos.core.security import TenantContext
    from polisyos.runtime.http.services.control_registry_providers import (
        AdvisoryMemoryRetentionProfile,
    )
    from polisyos.runtime.quality.design_generation import derive_lever_space_prompt_slice
    from polisyos.runtime.quality.generation_source import GenerationSourceRepository
    from polisyos.scientist import (
        BalancedMemoryAuthorityBoundary,
        BalancedMemoryKind,
        BalancedMemoryRecord,
        BalancedMemoryScope,
        MemoryInfluenceMode,
        MemorySourceKind,
        MemorySourceStatus,
        MemoryVisibility,
        TransferContext,
        TransferTenantScopeStatus,
        anonymize_tenant_id,
        assert_reusable_memory_clean,
        balanced_memory_to_lesson_card,
        load_lesson_card,
    )

    if (
        type(profile) is not AdvisoryMemoryRetentionProfile
        or profile.purpose != "advisory_run_memory.v1"
        or type(delivery) is not N4AdvisoryMemoryRetentionDeliveryV1
        or source_repository is None
        or type(source_repository) is not GenerationSourceRepository
        or type(compiled) is not CompiledRecursiveGenerationCycleRun
    ):
        return None

    expected_scope = TenantContext(
        tenant_id=delivery.tenant_id,
        cell_id=delivery.cell_id,
    )
    if profile.scope != expected_scope:
        raise ValueError("n4_advisory_memory_profile_scope_mismatch")

    handoff = compiled.generic_cycle_simulation_handoff
    source_ref = compiled.n4_recursive_source_ref
    source_run_id = compiled.n4_recursive_source_run_id
    context_job_ref = compiled.n4_recursive_source_context_job_ref
    if (
        type(handoff) is not GenericCycleSimulationContextHandoffV1
        or source_ref is None
        or source_run_id is None
        or context_job_ref is None
        or compiled.n4_recursive_source_job_id != delivery.job_id
        or compiled.n4_recursive_source_run_id != delivery.run_id
        or compiled.n4_recursive_source_tenant_id != delivery.tenant_id
        or compiled.n4_recursive_source_cell_id != delivery.cell_id
        or compiled.n4_recursive_source_context_job_ref != handoff.context_job_ref
        or compiled.n4_recursive_source_profile_config_ref != handoff.profile.profile_id
        or compiled.n4_recursive_source_profile_selection_ref
        != handoff.profile.profile_selection_ref
        or (handoff.job_id, handoff.run_id, handoff.tenant_id, handoff.cell_id)
        != (delivery.job_id, delivery.run_id, delivery.tenant_id, delivery.cell_id)
    ):
        return None
    profile_ref = handoff.profile_ref
    child_profile_family_ref = handoff.n4_child_profile_family_ref

    source = source_repository.load(
        source_ref,
        run_id=source_run_id,
        expected_run_id=delivery.run_id,
        expected_job_id=delivery.job_id,
        expected_tenant_id=delivery.tenant_id,
        expected_cell_id=delivery.cell_id,
        context_job_ref=context_job_ref,
        profile_ref=profile_ref,
        n4_child_profile_family_ref=child_profile_family_ref,
    )
    context = source.cycle_substrate_context
    result = source.generation_result
    if (
        source.authority_purpose != "candidate_source_custody"
        or source.execution_scope != "production"
        or source.synthetic is not None
        or context is None
        or context.intervention_substrate is None
        or context.candidate_levers
        or context.source_profile is not None
        or result.status != "generated"
        or result.lever_space_prompt_slice.status != "derived"
    ):
        return None

    rederived = derive_lever_space_prompt_slice(
        source.problem,
        repo_root=repo_root,
        cycle_substrate_context=context,
    )
    if (
        rederived.status != "derived"
        or rederived.model_dump(mode="json")
        != result.lever_space_prompt_slice.model_dump(mode="json")
        or not rederived.entries
        or not rederived.non_constraining
    ):
        raise ValueError("n4_advisory_memory_prompt_slice_reread_mismatch")

    eligible_rows = tuple(
        row
        for row in rederived.entries
        if row.binding_status == "world_bound"
        and row.target_world_slots
        and row.context_binding_hash == context.context_binding_hash
        and row.substrate_registry_content_hash == context.substrate_registry_content_hash
        and row.world_model_record_content_hash == context.world_model_record_content_hash
        and any(reference.startswith("sha256:") for reference in row.source_refs)
    )
    if len(eligible_rows) != len(rederived.entries) or not eligible_rows:
        return None

    # The selected row is the first persisted owner row. Model candidate order,
    # free text, score, disposition, or N5 output cannot select or alter it.
    row = eligible_rows[0]
    now = datetime.now(UTC)
    decay_policy = profile.decay_policy
    expires_at = now + timedelta(days=decay_policy.default_ttl_days)
    tenant_hash = anonymize_tenant_id(delivery.tenant_id)
    if tenant_hash is None:
        raise ValueError("n4_advisory_memory_tenant_hash_missing")
    row_hash = gy_content_hash(row.model_dump(mode="json"))
    selected_source_identity = artifact_ref_identity_key(source_ref)
    identity_hash = gy_content_hash(
        {
            "job_id": delivery.job_id,
            "attempt": delivery.attempt,
            "source_ref": selected_source_identity,
            "row_hash": row_hash,
            "retention_rule_id": profile.retention_rule_id,
            "retention_rule_version": profile.retention_rule_version,
        }
    )
    memory_id = "n4-advisory-" + identity_hash.removeprefix("sha256:")
    display_slots = ", ".join(row.target_world_slots)
    record = BalancedMemoryRecord(
        memory_id=memory_id,
        kind=BalancedMemoryKind.OPPORTUNITY,
        summary=(
            f"Consider the owner-bound {row.operator_kind} lever for future search "
            f"over {display_slots}."
        ),
        pattern_type="n4_owner_bound_search_cue",
        stage_name="N4",
        source_run_id=delivery.run_id,
        candidate_hash=f"owner-row:{row_hash}",
        scope=BalancedMemoryScope(
            visibility=MemoryVisibility.TENANT,
            tenant_hash=tenant_hash,
            domain=source.problem.domain,
            task_family="policy",
            expires_at=expires_at,
        ),
        authority_boundary=BalancedMemoryAuthorityBoundary(
            source_kind=MemorySourceKind.DETERMINISTIC_PRODUCER,
            source_status=MemorySourceStatus.VERIFIED,
            producer_verification_ref=source_ref.model_dump_json(),
        ),
        created_at=now,
        confidence=0.5,
        influence_modes=(MemoryInfluenceMode.GUIDE_SEARCH,),
        tags=("advisory_run_memory.v1", "n4-owner-row", memory_id),
        guidance=(
            "Re-resolve this operator and its target slots against the current world, "
            "then independently re-ground any new candidate before use."
        ),
        contamination_checked=True,
        metadata={
            "advisory_memory_purpose": "advisory_run_memory.v1",
            "retention_rule_id": profile.retention_rule_id,
            "retention_rule_version": profile.retention_rule_version,
            "decay_policy": decay_policy.model_dump(mode="json"),
            "control_job_id": delivery.job_id,
            "control_attempt": delivery.attempt,
            "actor_subject_sha256": delivery.actor_subject_sha256,
            "completed_event_id": delivery.completed_event_id,
            "completed_event_payload_sha256": delivery.completed_event_payload_sha256,
            "source_ref": source_ref.model_dump(mode="json"),
            "context_job_ref": context_job_ref.model_dump(mode="json"),
            "profile_ref": profile_ref.model_dump(mode="json"),
            "source_authority_purpose": source.authority_purpose,
            "source_candidates_statuses": sorted(
                {candidate.status for candidate in result.candidates}
            ),
            "source_grounding_statuses": sorted(
                {item.status for item in result.grounding_dispositions}
            ),
            "source_grounding_dispositions": sorted(
                {item.disposition for item in result.grounding_dispositions}
            ),
            "memory_claim_scope": "owner_bound_lever_availability_only",
            "effect_or_efficacy_status": "not_established",
            "owner_row": row.model_dump(mode="json"),
            "owner_row_content_hash": row_hash,
            "prompt_slice_content_hash": rederived.content_hash,
            "world_model_record_content_hash": context.world_model_record_content_hash,
        },
    )
    assert_reusable_memory_clean(record.model_dump(mode="json"))
    card = balanced_memory_to_lesson_card(record)
    registry = profile.lesson_registry
    if registry.root != profile.lesson_registry_root:
        raise ValueError("n4_advisory_memory_registry_root_changed")
    tenant_context = TransferContext(
        task_family="policy",
        domain=source.problem.domain,
        run_id=delivery.run_id,
        tenant_hash=tenant_hash,
        tenant_scope_status=TransferTenantScopeStatus.AUTHENTICATED,
        timestamp=now,
    )
    expected_input = input_ref_from_artifact_ref(source_ref, role="n4_generation_source")
    selected_entries = tuple(
        entry
        for entry in registry.index_snapshot(context=tenant_context).entries
        if entry.lesson_id == memory_id
    )
    if len(selected_entries) > 1:
        raise ValueError("n4_advisory_memory_duplicate_owner_index_entries")
    if selected_entries and selected_entries[0].invalidated:
        return None
    if selected_entries:
        # Re-entry after a lost post-completion response returns the original
        # selected card without incrementing the LessonRegistry occurrence count.
        stored_ref = selected_entries[0].artifact_ref
    else:
        # Validate the exact source-bound card before the registry publishes an
        # index row. A failed write, manifest read, content read, or lineage
        # comparison leaves the target registry untouched.
        preflight_ref = registry.preflight_local_once(
            card,
            context=tenant_context,
            inputs=[expected_input],
        )
        preflight_ref = _require_n4_advisory_selected_lesson_ref(
            preflight_ref,
            error_code="n4_advisory_memory_preindex_profile_missing",
        )
        read_core_manifest_profile(source_repository.store, preflight_ref)
        if not source_repository.store.verify(preflight_ref).ok:
            raise ValueError("n4_advisory_memory_preindex_integrity_failed")
        preflight_card = load_lesson_card(source_repository.store, preflight_ref)
        preflight_manifest = source_repository.store.get_manifest(preflight_ref)
        if (
            preflight_card.lesson_id != memory_id
            or preflight_card.metadata.get("balanced_memory_record")
            != record.model_dump(mode="json")
            or tuple(preflight_manifest.inputs) != (expected_input,)
        ):
            raise ValueError("n4_advisory_memory_preindex_readback_mismatch")
        stored_ref, created = registry.record_local_once(
            card,
            context=tenant_context,
            inputs=[expected_input],
            required_insert_ref=preflight_ref,
        )
        if created:
            # The selected CAS card is checked before its index entry becomes visible.
            return stored_ref
    stored_ref = _require_n4_advisory_selected_lesson_ref(
        stored_ref,
        error_code="n4_advisory_memory_selected_profile_missing",
    )
    read_core_manifest_profile(source_repository.store, stored_ref)
    if not source_repository.store.verify(stored_ref).ok:
        raise ValueError("n4_advisory_memory_fresh_read_integrity_failed")
    fresh_card = load_lesson_card(source_repository.store, stored_ref)
    manifest = source_repository.store.get_manifest(stored_ref)
    expected_input = input_ref_from_artifact_ref(source_ref, role="n4_generation_source")
    indexed_entries = tuple(
        entry
        for entry in registry.index_snapshot(context=tenant_context).entries
        if entry.lesson_id == memory_id
    )
    fresh_record = BalancedMemoryRecord.model_validate(
        fresh_card.metadata.get("balanced_memory_record")
    )
    expected_record_data = record.model_dump(mode="json")
    fresh_record_data = fresh_record.model_dump(mode="json")
    expected_record_data["created_at"] = fresh_record_data.get("created_at")
    if isinstance(expected_record_data.get("scope"), dict) and isinstance(
        fresh_record_data.get("scope"), dict
    ):
        expected_record_data["scope"]["expires_at"] = fresh_record_data["scope"].get("expires_at")
    created_at = fresh_record.created_at
    existing_expiry = fresh_record.scope.expires_at
    checked_at = datetime.now(UTC)
    if (
        fresh_card.lesson_id != memory_id
        or fresh_record_data != expected_record_data
        or created_at > checked_at
        or existing_expiry is None
        or existing_expiry <= checked_at
        or tuple(manifest.inputs) != (expected_input,)
        or len(indexed_entries) != 1
        or indexed_entries[0].invalidated
        or indexed_entries[0].occurrence_count < 1
        or artifact_ref_identity_key(stored_ref)
        != artifact_ref_identity_key(indexed_entries[0].artifact_ref)
    ):
        raise ValueError("n4_advisory_memory_producer_readback_mismatch")
    return stored_ref


@dataclass(frozen=True, slots=True)
class _TargetWorldScopeProfileSelection:
    """Carry selector status separately from an owner-bound cycle context."""

    target_world_scope_profile_id: str | None
    status: Literal[
        "profile_not_requested",
        "profile_admission_missing",
    ]


def _classify_target_world_scope_profile(
    target_world_scope_profile_id: str | None,
) -> _TargetWorldScopeProfileSelection:
    """Classify selector presence without inferring scope or authority.

    No authoritative profile registry/admission exists at this owner boundary.
    Any supplied selector remains unadmitted and cannot select a repo-root WMR.
    """

    status: Literal[
        "profile_not_requested",
        "profile_admission_missing",
    ]
    if target_world_scope_profile_id is None:
        status = "profile_not_requested"
    else:
        status = "profile_admission_missing"
    return _TargetWorldScopeProfileSelection(
        target_world_scope_profile_id=target_world_scope_profile_id,
        status=status,
    )


__all__ = [
    "COMPILED_RECURSIVE_GENERATION_CYCLE_CAPACITY_PARTIAL_SCHEMA_VERSION",
    "COMPILED_RECURSIVE_GENERATION_CYCLE_COST_SCHEMA_VERSION",
    "COMPILED_RECURSIVE_GENERATION_CYCLE_FAILED_PARTIAL_SCHEMA_VERSION",
    "COMPILED_RECURSIVE_GENERATION_CYCLE_PARTIAL_SCHEMA_VERSION",
    "COMPILED_RECURSIVE_GENERATION_CYCLE_SCHEMA_VERSION",
    "CompiledRecursiveGenerationCycleRun",
    "N4AdvisoryMemoryRetentionDeliveryV1",
    "N4AdvisoryMemoryRetentionProfileSelectionV1",
    "N4CandidateProposalExecution",
    "ProgramCompositionReviewExecution",
    "compile_and_run_recursive_generation_cycle",
]
