"""Run-bound acquisition route projection and deferred action composition."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, Protocol

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
    model_validator,
)

from polisyos.common.canonical_profile import require_declared_profile
from polisyos.core import artifacts
from polisyos.core.artifacts import read_core_json_artifact
from polisyos.core.contracts import RunCandidateSimulationN5ResultBody
from polisyos.pdc import OperationClass, OperationContract, OperationInvocationRecord
from polisyos.runtime.quality.acquisition_measurement_handoff import (
    MeasurementAcquisitionOutcome,
    MeasurementAcquisitionRequestProjection,
    project_measurement_acquisition_request,
    reopen_measurement_acquisition_handoff,
)
from polisyos.runtime.quality.acquisition_planner import OrdinaryAcquisitionOffer
from polisyos.runtime.quality.acquisition_route_loop import (
    AcquisitionCandidateExperimentPhaseReceipt,
    AcquisitionCandidateExperimentTerminalReceipt,
    AcquisitionCandidateExperimentTerminalReceiptV2,
    AcquisitionRouteClosureError,
    AcquisitionRouteLoop,
    AcquisitionRouteLoopReceipt,
    AcquisitionRoutePhaseReceipt,
    AcquisitionRouteRecoveryRequired,
    AcquisitionSelectedEvaluation,
    CandidateExperimentTerminalHistory,
    NativeDerivationInputsPending,
    NativeDerivationLeafRouteAvailability,
    NativeModelInputTargetAvailability,
    NativePaidInputAdmissionSelection,
    VerifiedAcquisitionRouteClosure,
    VerifiedCandidateExperimentOrigin,
    persist_world_commit_and_reenter,
    resume_world_committed_reentry,
)
from polisyos.runtime.quality.acquisition_timing import (
    CANDIDATE_ACQUISITION_TIME_LIMITS_KEY,
    AcquisitionDeadlineExceededError,
    CandidateAcquisitionAttemptTime,
    CandidateAcquisitionTimeLimits,
    candidate_acquisition_attempt_time,
    require_candidate_acquisition_time,
)
from polisyos.runtime.quality.agent_action_authority import (
    ACQUISITION_ACTION_KIND,
    AGENT_ACTION_AUTHORITY_SCHEMA_VERSION,
    AGENT_ACTION_DECISION_ARTIFACT_KIND,
    CANDIDATE_EXPERIMENT_ACTION_KIND,
    CANDIDATE_EXPERIMENT_REUSE_ACTION_KIND,
    MODEL_INPUT_USE_ACTION_KIND,
    AgentActionAuthorityGateway,
    AgentActionAuthorityRecordingError,
    AgentActionAuthorityRefused,
    AgentActionIntent,
    AuthenticatedAgentActionDecisionHistory,
    PersistedAgentActionDecision,
    agent_action_authority_scope,
    agent_action_content_hash,
    agent_action_permission_hash,
    produce_agent_action_authority_decision,
    reserve_agent_external_action,
)
from polisyos.runtime.quality.candidate_experiment_reuse import (
    CandidateExperimentReuseActionRequest,
    CandidateExperimentReuseActionSelection,
)
from polisyos.runtime.quality.joint_simulation_horizon import (
    _receipt_verification_scoped,
    _receipt_verification_worker_scoped,
)
from polisyos.runtime.quality.model_input_successor_selection import (
    MODEL_INPUT_SUCCESSOR_SELECTION_KIND,
    MODEL_INPUT_USE_ACTION_PHASE_KIND,
)
from polisyos.runtime.quality.native_settled_draft import (
    NativeSettledDraftRecovery,
    NativeSettledN4Recovery,
)

from .control.job_diagnostics import _ModelInputUseJobCompletion
from .control.run_lifecycle import ControlPlaneService
from .control_plane_store import (
    _NativeModelInputUseStepUpExpiredError,
    _require_candidate_experiment_step_up_fresh,
)
from .human_decisions import HumanDecisionService
from .model_input_successor_action import (
    ModelInputSuccessorActionRequest,
    ModelInputSuccessorDecisionResponse,
    ModelInputSuccessorExecutionRequest,
    ModelInputUseActionCheckpoint,
    NativeModelInputSuccessorActionRequest,
    NativeModelInputUseJobCompletion,
    SelectedModelInputSuccessorAction,
    SelectedNativeModelInputSuccessorAction,
    model_input_successor_action_tuple,
    model_input_use_terminal_progress,
    require_native_model_input_use_standard_profile,
    resolve_model_input_successor_action,
    resolve_native_model_input_successor_action,
    run_model_input_use_action,
    run_native_model_input_use_action,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from polisyos.runtime.http.authorization import BoundActionPermissionVerification
    from polisyos.runtime.http.execution_policy import RuntimePrincipal
    from polisyos.runtime.http.services.acquisition_authority_provider import (
        ProductionAcquisitionAuthorityProvider,
    )
    from polisyos.runtime.http.services.acquisition_surface_execution import (
        WorldBankWDIAcquisitionExecutionPort,
    )
    from polisyos.runtime.http.services.model_input_successor_action import (
        ModelInputSuccessorIdentity,
    )
    from polisyos.runtime.http.step_up import StepUpAssertionVerification
    from polisyos.runtime.quality.acquisition_evaluation_history import (
        _CandidateExperimentHistoryPrefix,
    )
    from polisyos.runtime.quality.acquisition_movement import AcquisitionMovementService
    from polisyos.runtime.quality.acquisition_world_growth import (
        AcquisitionWorldGrowthBridge,
        AcquisitionWorldGrowthConfig,
        AcquisitionWorldGrowthReceipt,
    )
    from polisyos.runtime.quality.epoch_deployment import EpochDeployment

    from .control.run_lifecycle import VerifiedAcquisitionActionOutcome
    from .control_plane_store import (
        AcquisitionActionHeadRecord,
        ControlJobExecutionAdmission,
        ControlJobExecutionScope,
        ControlJobRecord,
        ControlOutboxRecord,
    )

_SHA256_PATTERN = r"^sha256:[0-9a-f]{64}$"
_IMPLEMENTATION_REF = "polisyos.runtime.acquisition_route_loop.owner_port.v1"
CANDIDATE_EXPERIMENT_TERMINAL_CUSTODY_RESOURCE_KIND = (
    "runtime.evidence.acquisition.candidate_experiment.terminal_custody"
)
CANDIDATE_MODEL_REVISION_TERMINAL_CUSTODY_RESOURCE_KIND = (
    "runtime.evidence.acquisition.model_revision_terminal_custody"
)


class AcquisitionActionServiceError(ValueError):
    """Typed fail-closed error from the acquisition service boundary."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _candidate_experiment_n5_result_read_error_code(exc: Exception) -> str | None:
    """Classify a selected result read without inferring from exception text."""
    try:
        artifacts.raise_artifact_read_access_error(exc)
    except artifacts.ArtifactOwnershipError:
        return "candidate_experiment_n5_result_scope_refused"
    except PermissionError:
        return "candidate_experiment_n5_result_storage_unavailable"

    pending: list[BaseException] = [exc]
    seen: set[int] = set()
    validation_refusal = False
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, artifacts.ArtifactUnavailableError):
            return "candidate_experiment_n5_result_storage_unavailable"
        if isinstance(current, artifacts.ArtifactOwnershipError):
            return "candidate_experiment_n5_result_scope_refused"
        if isinstance(current, OSError):
            return "candidate_experiment_n5_result_storage_unavailable"
        if isinstance(current, (TypeError, ValueError)):
            validation_refusal = True
        if current.__cause__ is not None:
            pending.append(current.__cause__)
        if current.__context__ is not None:
            pending.append(current.__context__)
    if validation_refusal:
        return "candidate_experiment_n5_result_selected_view_not_established"
    return None


class AcquisitionRouteReplayPins(BaseModel):
    """Server-projected pins callers may only echo for optimistic concurrency."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_job_id: str = Field(min_length=1)
    compiled_ref: str = Field(pattern=_SHA256_PATTERN)
    compiled_content_hash: str = Field(pattern=_SHA256_PATTERN)
    terminal_event_id: str = Field(min_length=1)
    design_problem_ref: str = Field(pattern=_SHA256_PATTERN)
    cost_basis_hash: str = Field(pattern=_SHA256_PATTERN)


_CUSTODY_HEAD_SCHEMA = {
    "required": ["artifact_id", "kind", "media_type", "manifest_profile_sha256"],
    "properties": {
        "kind": {"const": "runtime_quality.acquisition_route_phase_receipt"},
        "media_type": {"const": "application/json"},
        "manifest_profile_sha256": {"type": "string", "pattern": _SHA256_PATTERN},
    },
}


def _require_custody_head_profile(ref: artifacts.ArtifactRef) -> None:
    if (
        ref.kind != "runtime_quality.acquisition_route_phase_receipt"
        or ref.media_type != "application/json"
        or ref.manifest_profile_sha256 is None
        or set(type(ref).model_fields) != set(artifacts.ArtifactRef.model_fields)
    ):
        raise ValueError("acquisition_custody_recovery_profile_required")


class AcquisitionCustodyRecoveryProjection(BaseModel):
    """Public locator for the selected failed attempt and phase."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    failed_attempt: int = Field(ge=1, strict=True)
    head_ref: artifacts.ArtifactRef = Field(json_schema_extra=_CUSTODY_HEAD_SCHEMA)

    @model_validator(mode="after")
    def _selected_phase_profile(self) -> AcquisitionCustodyRecoveryProjection:
        _require_custody_head_profile(self.head_ref)
        return self


class AcquisitionCustodyRecoveryRequest(AcquisitionCustodyRecoveryProjection):
    """Select the recovery purpose bound to the authenticated mutation."""

    settled_draft: NativeSettledDraftRecovery | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @property
    def requires_live_approval(self) -> bool:
        """Return whether this recovery may execute protected work."""
        return self.settled_draft is not None


class AcquisitionInterruptedCustodyRecoveryRequest(BaseModel):
    """Select an expired Native attempt and its exact earlier N4 occurrences."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    interrupted_attempt: int = Field(ge=1, strict=True)
    head_ref: artifacts.ArtifactRef = Field(json_schema_extra=_CUSTODY_HEAD_SCHEMA)
    n4_recovery: NativeSettledN4Recovery

    @model_validator(mode="after")
    def _selected_phase_profile(self) -> AcquisitionInterruptedCustodyRecoveryRequest:
        _require_custody_head_profile(self.head_ref)
        return self

    @property
    def requires_live_approval(self) -> bool:
        """Require fresh user approval for the resumed protected operation."""
        return True


class AcquisitionRouteMutationRequest(BaseModel):
    """Strict caller fields; route facts, status, authority, and epochs are forbidden."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    route_projection_hash: str = Field(pattern=_SHA256_PATTERN)
    planner_report_hash: str = Field(pattern=_SHA256_PATTERN)
    replay_pins: AcquisitionRouteReplayPins
    idempotency_key: str = Field(min_length=1, max_length=200)
    human_decision_record_ref: str | None = Field(default=None, pattern=_SHA256_PATTERN)
    custody_recovery: (
        AcquisitionCustodyRecoveryRequest | AcquisitionInterruptedCustodyRecoveryRequest | None
    ) = Field(default=None, exclude_if=lambda value: value is None)


class CandidateExperimentRouteReplayPins(BaseModel):
    """Exact selected source and policy views for an unknown-cost experiment."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_job_id: str = Field(min_length=1)
    source_payload_ref: str = Field(pattern=_SHA256_PATTERN)
    request_content_hash: str = Field(pattern=_SHA256_PATTERN)
    compiled_ref: artifacts.ArtifactRef
    planner_report_ref: artifacts.ArtifactRef
    compiler_report_ref: artifacts.ArtifactRef
    configured_port_source_ref: artifacts.ArtifactRef
    policy_ref: artifacts.ArtifactRef
    candidate_digest: str = Field(pattern=_SHA256_PATTERN)
    predecessor_terminal_ref: artifacts.ArtifactRef | None = None

    @model_serializer(mode="wrap")
    def _preserve_predecessor_presence(  # type: ignore[no-untyped-def]  # noqa: ANN202
        self, handler: SerializerFunctionWrapHandler
    ):
        """Keep legacy absence and explicit null distinct in request-bound selectors.

        The private hook intentionally leaves its return unannotated so
        Pydantic retains this model's typed serialization schema.
        """
        payload = handler(self)
        if "predecessor_terminal_ref" not in self.model_fields_set:
            payload.pop("predecessor_terminal_ref", None)
        return payload

    @model_validator(mode="after")
    def _selected_views_required(self) -> CandidateExperimentRouteReplayPins:
        selected = (
            (self.compiled_ref, "runtime.compiled_recursive_generation_cycle"),
            (self.planner_report_ref, "runtime.acquisition_planner_report"),
            (self.compiler_report_ref, "runtime.data_requirement_compilation_report"),
            (
                self.configured_port_source_ref,
                "runtime.quality.n7_configured_candidate_port_source",
            ),
            (self.policy_ref, "runtime_quality.candidate_unpriced_acquisition_policy"),
        )
        if self.predecessor_terminal_ref is not None:
            selected += (
                (self.predecessor_terminal_ref, "runtime_quality.acquisition_route_loop_receipt"),
            )
        for ref, kind in selected:
            if (
                set(type(ref).model_fields) != set(artifacts.ArtifactRef.model_fields)
                or ref.kind != kind
                or ref.media_type != "application/json"
                or ref.manifest_profile_sha256 is None
            ):
                raise ValueError("candidate_experiment_selected_profile_required")
        return self


class CandidateExperimentRouteMutationRequest(BaseModel):
    """Optimistic pins only; permission and live action owners remain separate."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    route_id: str = Field(pattern=_SHA256_PATTERN)
    replay_pins: CandidateExperimentRouteReplayPins
    idempotency_key: str = Field(min_length=1, max_length=200)
    human_decision_record_ref: str | None = Field(default=None, pattern=_SHA256_PATTERN)


class CandidateExperimentRouteExecutionRequest(BaseModel):
    """Exact persisted decision selected for one candidate-experiment execution."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    request: CandidateExperimentRouteMutationRequest
    decision_ref: str = Field(pattern=_SHA256_PATTERN)


def _selected_custody_ref_schema(kind: str) -> dict[str, object]:
    return {
        "required": ["artifact_id", "kind", "media_type", "manifest_profile_sha256"],
        "properties": {
            "kind": {"const": kind},
            "media_type": {"const": "application/json"},
            "manifest_profile_sha256": {"type": "string", "pattern": _SHA256_PATTERN},
        },
    }


class _CandidateExperimentTerminalCustodyScope(BaseModel):
    """Bind either custody route to the exact failed job and pending phase."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str = Field(min_length=1)
    route_id: str = Field(pattern=_SHA256_PATTERN)
    job_id: str = Field(min_length=1)
    failed_attempt: int = Field(ge=1, strict=True)
    pending_head_ref: artifacts.ArtifactRef = Field(
        json_schema_extra=_selected_custody_ref_schema(
            "runtime_quality.acquisition_candidate_experiment_phase_receipt"
        )
    )

    @field_validator("pending_head_ref")
    @classmethod
    def _require_pending_profile(cls, ref: artifacts.ArtifactRef) -> artifacts.ArtifactRef:
        if (
            type(ref) is not artifacts.ArtifactRef
            or ref.kind != "runtime_quality.acquisition_candidate_experiment_phase_receipt"
            or ref.media_type != "application/json"
            or ref.manifest_profile_sha256 is None
        ):
            raise ValueError("candidate_experiment_terminal_custody_profile_required")
        return ref


class CandidateExperimentTerminalCustodyRequest(_CandidateExperimentTerminalCustodyScope):
    """Identify one failed candidate attempt and its already published terminal."""

    terminal_ref: artifacts.ArtifactRef = Field(
        json_schema_extra=_selected_custody_ref_schema(
            "runtime_quality.acquisition_route_loop_receipt"
        )
    )

    @field_validator("terminal_ref")
    @classmethod
    def _require_terminal_profile(cls, ref: artifacts.ArtifactRef) -> artifacts.ArtifactRef:
        if (
            type(ref) is not artifacts.ArtifactRef
            or ref.kind != "runtime_quality.acquisition_route_loop_receipt"
            or ref.media_type != "application/json"
            or ref.manifest_profile_sha256 is None
        ):
            raise ValueError("candidate_experiment_terminal_custody_profile_required")
        return ref


class CandidateExperimentReentryCustodyRequest(_CandidateExperimentTerminalCustodyScope):
    """Select a saved quota-interrupted reentry for candidate-only custody."""

    reentry_ref: artifacts.ArtifactRef = Field(
        json_schema_extra=_selected_custody_ref_schema(
            "runtime_quality.candidate_source_reentry_receipt"
        )
    )

    @field_validator("reentry_ref")
    @classmethod
    def _require_reentry_profile(cls, ref: artifacts.ArtifactRef) -> artifacts.ArtifactRef:
        if (
            type(ref) is not artifacts.ArtifactRef
            or ref.kind != "runtime_quality.candidate_source_reentry_receipt"
            or ref.media_type != "application/json"
            or ref.manifest_profile_sha256 is None
        ):
            raise ValueError("candidate_experiment_terminal_custody_profile_required")
        return ref


CANDIDATE_EXPERIMENT_TERMINAL_CUSTODY_SCOPE_FIELDS = tuple(
    _CandidateExperimentTerminalCustodyScope.model_fields
)
CANDIDATE_EXPERIMENT_TERMINAL_CUSTODY_TARGET_FIELDS = ("terminal_ref", "reentry_ref")


class CandidateExperimentTerminalCustodyResponse(BaseModel):
    """The candidate terminal and frontier revision selected by this request."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str
    route_id: str
    job_id: str
    terminal_ref: artifacts.ArtifactRef
    frontier_revision: int = Field(ge=0)


class CandidateModelRevisionTerminalCustodyRequest(BaseModel):
    """Select exact evidence already written for one failed ordinary model revision."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str = Field(min_length=1)
    route_id: str = Field(pattern=_SHA256_PATTERN)
    job_id: str = Field(min_length=1)
    failed_attempt: int = Field(ge=1, strict=True)
    pending_receipt_ref: str = Field(pattern=_SHA256_PATTERN)
    reentry_ref: artifacts.ArtifactRef = Field(
        json_schema_extra=_selected_custody_ref_schema(
            "runtime_quality.acquisition_overlay_reentry_receipt"
        )
    )
    decision_ref: artifacts.ArtifactRef = Field(
        json_schema_extra=_selected_custody_ref_schema(
            "runtime_quality.acquisition_evaluation_decision"
        )
    )
    selected_basis_ref: artifacts.ArtifactRef = Field(
        json_schema_extra=_selected_custody_ref_schema(
            "runtime_quality.acquisition_evaluation_basis"
        )
    )
    expected_frontier_revision: int = Field(ge=1, strict=True)
    expected_frontier_ref: str = Field(pattern=_SHA256_PATTERN)

    @model_validator(mode="after")
    def _require_selected_profiles(self) -> CandidateModelRevisionTerminalCustodyRequest:
        for ref, kind in (
            (self.reentry_ref, "runtime_quality.acquisition_overlay_reentry_receipt"),
            (self.decision_ref, "runtime_quality.acquisition_evaluation_decision"),
            (self.selected_basis_ref, "runtime_quality.acquisition_evaluation_basis"),
        ):
            if (
                type(ref) is not artifacts.ArtifactRef
                or ref.kind != kind
                or ref.media_type != "application/json"
                or ref.manifest_profile_sha256 is None
            ):
                raise ValueError("candidate_model_revision_terminal_custody_profile_required")
        return self


class CandidateModelRevisionTerminalCustodyResponse(CandidateExperimentTerminalCustodyResponse):
    """The ordinary model revision terminal selected by this request."""

    frontier_revision: int = Field(ge=1)


class NativeModelInputUseTerminalCustodyRequest(BaseModel):
    """Bind the exact failed Native attempt and its retained execution."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str = Field(min_length=1)
    job_id: str = Field(min_length=1)
    failed_attempt: int = Field(ge=1, strict=True)
    phase_ref: artifacts.ArtifactRef = Field(
        json_schema_extra=_selected_custody_ref_schema(MODEL_INPUT_USE_ACTION_PHASE_KIND)
    )
    semantic_successor_ref: artifacts.ArtifactRef = Field(
        json_schema_extra=_selected_custody_ref_schema(MODEL_INPUT_SUCCESSOR_SELECTION_KIND)
    )
    execution_ref: artifacts.ArtifactRef = Field(
        json_schema_extra=_selected_custody_ref_schema(
            "runtime.quality.generic_cycle_simulation_n5_execution"
        )
    )

    @model_validator(mode="after")
    def _require_selected_profiles(self) -> NativeModelInputUseTerminalCustodyRequest:
        for ref, kind in (
            (self.phase_ref, MODEL_INPUT_USE_ACTION_PHASE_KIND),
            (self.semantic_successor_ref, MODEL_INPUT_SUCCESSOR_SELECTION_KIND),
            (self.execution_ref, "runtime.quality.generic_cycle_simulation_n5_execution"),
        ):
            if (
                type(ref) is not artifacts.ArtifactRef
                or ref.kind != kind
                or ref.media_type != "application/json"
                or ref.manifest_profile_sha256 is None
            ):
                raise ValueError("native_model_input_use_terminal_custody_profile_required")
        return self


class NativeModelInputUseTerminalCustodyResponse(BaseModel):
    """The execution and candidate result selected for the original attempt."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str
    job_id: str
    attempt: int = Field(ge=1)
    execution_ref: artifacts.ArtifactRef
    result_ref: artifacts.ArtifactRef


class CandidateExperimentReuseActionExecutionRequest(BaseModel):
    """Exact signed no-fetch reuse request selected for one deferred worker job."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    request: CandidateExperimentReuseActionRequest
    decision_ref: str = Field(pattern=_SHA256_PATTERN)

    @model_validator(mode="after")
    def _require_exact_reuse_request(self) -> CandidateExperimentReuseActionExecutionRequest:
        if type(self.request) is not CandidateExperimentReuseActionRequest:
            raise ValueError("candidate_experiment_reuse_execution_request_untyped")
        return self


class CandidateExperimentN5ResultProjection(BaseModel):
    """Fresh candidate-only result bound to its selected reentry terminal."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    terminal_receipt_ref: artifacts.ArtifactRef
    reentry_receipt_ref: artifacts.ArtifactRef
    result_body: RunCandidateSimulationN5ResultBody
    reason_codes: tuple[str, ...] = Field(min_length=1)
    limitations: tuple[str, ...] = Field(min_length=1)
    configuration_use: Literal["not_established"] = "not_established"
    implementation_currentness: Literal["not_established"] = "not_established"
    authority_purpose: Literal["candidate_observation_only"] = "candidate_observation_only"
    publication_authority: Literal[False] = False
    authoritative_for: tuple[Literal["api_display"], ...] = ("api_display",)
    may_not_use_for: tuple[
        Literal[
            "n5_evaluation_retention",
            "claim_authority",
            "publication_authority",
        ],
        ...,
    ] = (
        "n5_evaluation_retention",
        "claim_authority",
        "publication_authority",
    )

    @model_validator(mode="after")
    def _selected_candidate_result(self) -> CandidateExperimentN5ResultProjection:
        if any(
            ref.kind != kind
            or ref.media_type != "application/json"
            or ref.manifest_profile_sha256 is None
            for ref, kind in (
                (
                    self.terminal_receipt_ref,
                    "runtime_quality.acquisition_route_loop_receipt",
                ),
                (
                    self.reentry_receipt_ref,
                    "runtime_quality.candidate_source_reentry_receipt",
                ),
            )
        ):
            raise ValueError("candidate_experiment_n5_result_selected_ref_invalid")
        if (
            self.result_body.authority_purpose != "candidate_scenario_n5_only"
            or self.result_body.candidate_status != "candidate_unverified"
            or self.result_body.currentness_status != "not_established"
            or self.result_body.publication_authority
            or self.configuration_use != "not_established"
            or self.implementation_currentness != "not_established"
            or self.authoritative_for != ("api_display",)
            or self.may_not_use_for
            != (
                "n5_evaluation_retention",
                "claim_authority",
                "publication_authority",
            )
            or not all(code.strip() for code in (*self.reason_codes, *self.limitations))
            or len(self.reason_codes) != len(set(self.reason_codes))
            or len(self.limitations) != len(set(self.limitations))
        ):
            raise ValueError("candidate_experiment_n5_result_scope_invalid")
        return self


class CandidateExperimentPriorN5ResultProjection(BaseModel):
    """Keep a verified earlier candidate result distinct from the current action."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    prior_action_ref: artifacts.ArtifactRef
    prior_action_generation: int = Field(ge=1)
    n5_result: CandidateExperimentN5ResultProjection

    @model_validator(mode="after")
    def _selected_prior_action(self) -> CandidateExperimentPriorN5ResultProjection:
        if (
            self.prior_action_ref.kind != "runtime_quality.acquisition_candidate_action_receipt"
            or self.prior_action_ref.media_type != "application/json"
            or self.prior_action_ref.manifest_profile_sha256 is None
        ):
            raise ValueError("candidate_experiment_prior_n5_result_action_ref_invalid")
        if (
            self.n5_result.result_body.artifact_ref.kind
            != "polisyos.runtime.joint_simulation_result"
            or self.n5_result.result_body.artifact_ref.manifest_profile_sha256 is None
            or self.n5_result.result_body.selected_manifest_profile_sha256
            != self.n5_result.result_body.artifact_ref.manifest_profile_sha256
        ):
            raise ValueError("candidate_experiment_prior_n5_result_selected_view_invalid")
        return self


class CandidateExperimentCurrentActionProjection(BaseModel):
    """Read-only status of the current verified candidate-experiment action."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["unknown", "in_progress", "completed", "blocked"] = "unknown"
    action_generation: int | None = Field(default=None, ge=1)
    job_id: str | None = Field(default=None, min_length=1)
    job_state: Literal["pending", "running", "completed", "failed", "cancelled"] | None = None
    coarse_phase: (
        Literal["requested", "executing", "candidate_input_prepared", "terminal"] | None
    ) = None
    receipt_phase: (
        Literal[
            "requested",
            "authorization_refreshed",
            "executing",
            "outcome_selected",
            "candidate_input_reentry_pending",
            "terminal",
        ]
        | None
    ) = None
    recovery_state: Literal["none", "reentry_recovery_required", "complete"] | None = None
    selected_receipt_ref: artifacts.ArtifactRef | None = None
    terminal_outcome: (
        Literal["candidate_reentry_completed", "candidate_evaluation_retained", "candidate_blocked"]
        | None
    ) = None
    evaluation_disposition: Literal["unknown", "new", "retained", "blocked"] = "unknown"
    selected_evaluation: AcquisitionSelectedEvaluation | None = None
    candidate_n5_result: CandidateExperimentN5ResultProjection | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    prior_candidate_n5_result: CandidateExperimentPriorN5ResultProjection | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    blocker_reason: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _projection_matches_verified_terminal(self) -> CandidateExperimentCurrentActionProjection:
        if self.action_generation is None:
            if (
                any(
                    value is not None
                    for value in (
                        self.job_id,
                        self.job_state,
                        self.coarse_phase,
                        self.receipt_phase,
                        self.recovery_state,
                        self.selected_receipt_ref,
                        self.terminal_outcome,
                        self.selected_evaluation,
                        self.candidate_n5_result,
                        self.prior_candidate_n5_result,
                        self.blocker_reason,
                    )
                )
                or self.status != "unknown"
                or self.evaluation_disposition != "unknown"
            ):
                raise ValueError("candidate_experiment_unknown_projection_has_action_fields")
            return self
        if (
            self.job_id is None
            or self.coarse_phase is None
            or self.receipt_phase is None
            or self.recovery_state is None
            or self.selected_receipt_ref is None
            or self.selected_receipt_ref.manifest_profile_sha256 is None
        ):
            raise ValueError("candidate_experiment_current_projection_identity_missing")
        if self.status in {"unknown", "in_progress"}:
            if (
                self.terminal_outcome is not None
                or self.evaluation_disposition != "unknown"
                or self.selected_evaluation is not None
                or self.candidate_n5_result is not None
                or self.prior_candidate_n5_result is not None
                or self.blocker_reason is not None
            ):
                raise ValueError("candidate_experiment_nonterminal_projection_has_outcome")
            return self
        if self.status == "blocked":
            if (
                self.terminal_outcome != "candidate_blocked"
                or self.evaluation_disposition != "blocked"
                or self.selected_evaluation is not None
                or self.candidate_n5_result is not None
                or self.blocker_reason is None
                or self.receipt_phase != "terminal"
            ):
                raise ValueError("candidate_experiment_blocked_projection_mismatch")
            if self.prior_candidate_n5_result is not None and (
                self.blocker_reason != "candidate_experiment_input_change_not_established"
                or self.prior_candidate_n5_result.prior_action_generation >= self.action_generation
                or self.prior_candidate_n5_result.n5_result.terminal_receipt_ref
                == self.selected_receipt_ref
            ):
                raise ValueError("candidate_experiment_prior_n5_result_current_projection_mismatch")
            return self
        if (
            self.terminal_outcome
            not in {
                "candidate_reentry_completed",
                "candidate_evaluation_retained",
            }
            or self.receipt_phase != "terminal"
        ):
            raise ValueError("candidate_experiment_completed_projection_missing_terminal")
        if self.evaluation_disposition == "blocked":
            if (
                self.terminal_outcome != "candidate_reentry_completed"
                or self.selected_evaluation is not None
                or self.blocker_reason is None
            ):
                raise ValueError("candidate_experiment_completed_blocked_projection_mismatch")
            if self.candidate_n5_result is not None and (
                self.receipt_phase != "terminal"
                or self.candidate_n5_result.terminal_receipt_ref != self.selected_receipt_ref
            ):
                raise ValueError("candidate_experiment_completed_n5_result_mismatch")
            if self.prior_candidate_n5_result is not None:
                raise ValueError(
                    "candidate_experiment_prior_n5_result_completed_projection_mismatch"
                )
            return self
        if self.evaluation_disposition not in {"new", "retained"}:
            raise ValueError("candidate_experiment_completed_projection_missing_evaluation")
        if self.evaluation_disposition == "new" and (
            self.terminal_outcome != "candidate_reentry_completed"
            or self.selected_evaluation is None
        ):
            raise ValueError("candidate_experiment_new_evaluation_projection_mismatch")
        if self.evaluation_disposition == "retained" and (
            self.terminal_outcome != "candidate_evaluation_retained"
            or self.selected_evaluation is None
        ):
            raise ValueError("candidate_experiment_retained_evaluation_projection_mismatch")
        if self.candidate_n5_result is not None:
            raise ValueError("candidate_experiment_evaluated_projection_has_fresh_result")
        if self.prior_candidate_n5_result is not None:
            raise ValueError("candidate_experiment_prior_n5_result_completed_projection_mismatch")
        if self.blocker_reason is not None:
            raise ValueError("candidate_experiment_completed_projection_has_blocker")
        return self


class CandidateExperimentRouteProjection(BaseModel):
    """Read-only experiment proposal with unknown cost and no action authority."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["CandidateExperimentRouteProjection@1.0"] = (
        "CandidateExperimentRouteProjection@1.0"
    )
    tenant_id: str = Field(min_length=1)
    cell_id: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    route_id: str = Field(pattern=_SHA256_PATTERN)
    replay_pins: CandidateExperimentRouteReplayPins
    scheduler_action: str = Field(min_length=1)
    scheduler_reason: str = Field(min_length=1)
    current_action: CandidateExperimentCurrentActionProjection = Field(
        default_factory=CandidateExperimentCurrentActionProjection
    )
    monetary_cost: Literal["not_established"] = "not_established"
    information_value: Literal["not_established"] = "not_established"
    action_authority: Literal["not_established"] = "not_established"
    publication_authority: Literal[False] = False


class AcquisitionRouteProjection(BaseModel):
    """Read-only current route with independent execution and authority postures."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        json_schema_extra={
            "oneOf": [
                {
                    "properties": {
                        "schema_version": {"const": "AcquisitionRouteProjection@1.1"},
                        "route_status": {"enum": [None, "costed_actionable"]},
                        "prior_paid_input_admission": {"type": "null"},
                    }
                },
                {
                    "required": [
                        "schema_version",
                        "route_status",
                        "prior_paid_input_admission",
                    ],
                    "properties": {
                        "schema_version": {"const": "AcquisitionRouteProjection@1.2"},
                        "route_status": {"const": "paid_input_admission_only"},
                        "prior_paid_input_admission": {"type": "object"},
                    },
                },
                {
                    "required": [
                        "schema_version",
                        "measurement_request_status",
                        "measurement_request_reason",
                        "measurement_action_readiness",
                        "prior_paid_input_admission",
                    ],
                    "properties": {
                        "schema_version": {"const": "AcquisitionRouteProjection@1.3"},
                        "route_status": {"enum": [None, "costed_actionable"]},
                        "measurement_request_status": {
                            "enum": [
                                "not_applicable",
                                "candidate",
                                "current",
                                "stale",
                                "blocked",
                                "review_required",
                            ]
                        },
                        "prior_paid_input_admission": {"type": "null"},
                    },
                },
            ]
        },
    )

    schema_version: Literal[
        "AcquisitionRouteProjection@1.1",
        "AcquisitionRouteProjection@1.2",
        "AcquisitionRouteProjection@1.3",
    ] = "AcquisitionRouteProjection@1.1"
    tenant_id: str
    cell_id: str
    run_id: str
    route_id: str = Field(pattern=_SHA256_PATTERN)
    route_projection_hash: str = Field(pattern=_SHA256_PATTERN)
    planner_report_hash: str = Field(pattern=_SHA256_PATTERN)
    planner_record_id: str
    recommended_strategy: str
    cost_basis: dict[str, object]
    replay_pins: AcquisitionRouteReplayPins
    route_status: Literal["costed_actionable", "paid_input_admission_only"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    prior_paid_input_admission: NativePaidInputAdmissionSelection | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    custody_recovery: AcquisitionCustodyRecoveryProjection | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    measurement_request: MeasurementAcquisitionRequestProjection | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    measurement_decision: MeasurementAcquisitionOutcome | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    measurement_decision_reason: (
        Literal[
            "awaiting_admitted_observation", "awaiting_world_reentry", "world_readback_unverified"
        ]
        | None
    ) = Field(default=None, exclude_if=lambda value: value is None)
    measurement_request_status: (
        Literal["not_applicable", "candidate", "current", "stale", "blocked", "review_required"]
        | None
    ) = Field(default=None, exclude_if=lambda value: value is None)
    measurement_request_reason: (
        Literal[
            "no_measurement_handoff",
            "current_recommendation",
            "current_world_readback",
            "measurement_deadline_elapsed",
            "measurement_scope_or_supplier_mismatch",
            "measurement_cost_cap_exceeded",
            "measurement_recommendation_not_positive",
            "measurement_evidence_unverified",
        ]
        | None
    ) = Field(default=None, exclude_if=lambda value: value is None)
    measurement_action_readiness: Literal["not_applicable", "review_required", "blocked"] | None = (
        Field(default=None, exclude_if=lambda value: value is None)
    )
    authority_capability: Literal["ready", "producer_missing"]
    execution_capability: Literal["ready", "producer_missing"]
    qualification_status: Literal["pending_epoch_activation", "activated"] = (
        "pending_epoch_activation"
    )
    qualification_predicate: Literal["not_established", "independently_reconciled"] = (
        "not_established"
    )
    qualification_reason: Literal["policy_admission_missing", "native_owner_readback"] = (
        "policy_admission_missing"
    )
    world_growth: Literal["not_established", "no_growth", "admitted_delta"] = "not_established"
    admitted_observation_delta: int | None = Field(default=None, ge=0)
    authority_badge: Literal["behavioral_fixture_not_production", "native_owner_verified"] = (
        "behavioral_fixture_not_production"
    )
    external_nonclosures: tuple[str, ...] = (
        "fresh_positive_production_route:absent/unallocated",
        "current_mandate_owner:producer_missing",
        "deterministic_admission_bundle:producer_missing",
        "non_fixture_n13b_owner_port:bridge_missing",
    )

    @model_validator(mode="after")
    def _growth_outcome_matches_evidence(self) -> AcquisitionRouteProjection:
        if self.measurement_decision is not None and (
            self.measurement_request is None
            or self.measurement_decision_reason is not None
            or self.world_growth == "not_established"
            or self.measurement_decision.model_dump(
                include=set(MeasurementAcquisitionRequestProjection.model_fields)
            )
            != self.measurement_request.model_dump()
        ):
            raise ValueError("measurement_acquisition_projection_binding_mismatch")
        if self.measurement_decision_reason is not None and self.measurement_request is None:
            raise ValueError("measurement_acquisition_projection_binding_mismatch")
        if self.schema_version == "AcquisitionRouteProjection@1.3":
            if self.prior_paid_input_admission is not None or any(
                value is None
                for value in (
                    self.measurement_request_status,
                    self.measurement_request_reason,
                    self.measurement_action_readiness,
                )
            ):
                raise ValueError("measurement_acquisition_status_projection_incomplete")
            if self.measurement_request_status == "not_applicable":
                if (
                    self.measurement_request is not None
                    or self.measurement_decision is not None
                    or self.measurement_request_reason != "no_measurement_handoff"
                    or self.measurement_action_readiness != "not_applicable"
                ):
                    raise ValueError("measurement_acquisition_status_projection_mismatch")
            elif self.measurement_request_status == "candidate":
                if (
                    self.measurement_request is None
                    or self.measurement_decision is not None
                    or self.measurement_request_reason != "current_recommendation"
                    or self.measurement_action_readiness != "review_required"
                ):
                    raise ValueError("measurement_acquisition_status_projection_mismatch")
            elif self.measurement_request_status == "current":
                if (
                    self.measurement_request is None
                    or self.measurement_decision is None
                    or self.measurement_request_reason != "current_world_readback"
                    or self.measurement_action_readiness != "not_applicable"
                ):
                    raise ValueError("measurement_acquisition_status_projection_mismatch")
            elif self.measurement_request_status == "stale":
                if (
                    self.measurement_request is not None
                    or self.measurement_decision is not None
                    or self.measurement_request_reason != "measurement_deadline_elapsed"
                    or self.measurement_action_readiness != "blocked"
                ):
                    raise ValueError("measurement_acquisition_status_projection_mismatch")
            elif self.measurement_request_status == "blocked":
                if (
                    self.measurement_request is not None
                    or self.measurement_decision is not None
                    or self.measurement_request_reason
                    not in {
                        "measurement_scope_or_supplier_mismatch",
                        "measurement_cost_cap_exceeded",
                        "measurement_recommendation_not_positive",
                    }
                    or self.measurement_action_readiness != "blocked"
                ):
                    raise ValueError("measurement_acquisition_status_projection_mismatch")
            elif (
                self.measurement_request is not None
                or self.measurement_decision is not None
                or self.measurement_request_reason != "measurement_evidence_unverified"
                or self.measurement_action_readiness != "review_required"
            ):
                raise ValueError("measurement_acquisition_status_projection_mismatch")
        elif any(
            value is not None
            for value in (
                self.measurement_request_status,
                self.measurement_request_reason,
                self.measurement_action_readiness,
            )
        ):
            raise ValueError("measurement_acquisition_status_legacy_projection_mismatch")
        paid = self.prior_paid_input_admission
        if (self.schema_version == "AcquisitionRouteProjection@1.2") != (paid is not None) or (
            self.route_status == "paid_input_admission_only"
        ) != (paid is not None):
            raise ValueError("native_paid_input_admission_projection_version_mismatch")
        pending = (
            self.qualification_status == "pending_epoch_activation"
            and self.qualification_predicate == "not_established"
            and self.qualification_reason == "policy_admission_missing"
        )
        admitted = (
            self.qualification_status == "activated"
            and self.qualification_predicate == "independently_reconciled"
            and self.qualification_reason == "native_owner_readback"
            and self.authority_badge == "native_owner_verified"
        )
        if self.world_growth == "not_established":
            if not pending or self.admitted_observation_delta is not None:
                raise ValueError("acquisition_world_growth_status_delta_mismatch")
        elif self.world_growth == "no_growth":
            if not admitted or self.admitted_observation_delta != 0:
                raise ValueError("acquisition_world_growth_status_delta_mismatch")
        elif (
            not admitted
            or self.admitted_observation_delta is None
            or self.admitted_observation_delta <= 0
        ):
            raise ValueError("acquisition_world_growth_status_delta_mismatch")
        return self


def _measurement_request_failure_state(
    exc: ValueError | OSError,
) -> tuple[
    Literal["stale", "blocked", "review_required"],
    Literal[
        "measurement_deadline_elapsed",
        "measurement_scope_or_supplier_mismatch",
        "measurement_cost_cap_exceeded",
        "measurement_recommendation_not_positive",
        "measurement_evidence_unverified",
    ],
    Literal["review_required", "blocked"],
]:
    """Map private revalidation failures into safe user-facing route states."""
    code = str(exc) if isinstance(exc, ValueError) else ""
    if code == "measurement_acquisition_request_not_current":
        return "stale", "measurement_deadline_elapsed", "blocked"
    if code == "measurement_acquisition_monetary_cap_exceeded":
        return "blocked", "measurement_cost_cap_exceeded", "blocked"
    if code in {
        "measurement_acquisition_scope_mismatch",
        "measurement_acquisition_supplier_mismatch",
        "measurement_acquisition_case_revision_mismatch",
    }:
        return "blocked", "measurement_scope_or_supplier_mismatch", "blocked"
    if code in {
        "measurement_acquisition_recommendation_not_positive",
        "measurement_acquisition_request_unavailable",
    }:
        return "blocked", "measurement_recommendation_not_positive", "blocked"
    return "review_required", "measurement_evidence_unverified", "review_required"


def _bind_measurement_outcome_to_request(
    measurement: MeasurementAcquisitionOutcome,
    request: MeasurementAcquisitionRequestProjection | None,
) -> MeasurementAcquisitionOutcome:
    """Copy the exact current request basis into its measured route outcome."""
    if request is None:
        raise ValueError("measurement_acquisition_projection_binding_mismatch")
    values = measurement.model_dump(mode="python")
    for name in MeasurementAcquisitionRequestProjection.model_fields:
        values[name] = getattr(request, name)
    return MeasurementAcquisitionOutcome.model_validate(values)


class NativeDerivationLeafRouteProjection(BaseModel):
    """Read-only native leaf route whose supplier or owner quote is missing."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["NativeDerivationLeafRouteProjection@1.0"] = (
        "NativeDerivationLeafRouteProjection@1.0"
    )
    tenant_id: str
    cell_id: str
    run_id: str
    route_id: str = Field(pattern=_SHA256_PATTERN)
    route_status: Literal["inputs_pending"] = "inputs_pending"
    source_node_id: str
    derivation_bundle_ref: artifacts.ArtifactRef
    requirement_gap_id: str
    planner_record_id: str
    selected_supplier_ref: artifacts.ArtifactRef | None = None
    reason_codes: tuple[str, ...]

    @model_validator(mode="after")
    def _selected_bundle(self) -> NativeDerivationLeafRouteProjection:
        if (
            self.derivation_bundle_ref.kind != "runtime.quality.n7_derivation_bundle"
            or self.derivation_bundle_ref.manifest_profile_sha256 is None
        ):
            raise ValueError("native_leaf_projection_bundle_unselected")
        return self


class NativeModelInputTargetProjection(BaseModel):
    """Read-only target for a native model-input goal awaiting an N7 plan."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["NativeModelInputTargetProjection@1.0"] = (
        "NativeModelInputTargetProjection@1.0"
    )
    tenant_id: str
    cell_id: str
    run_id: str
    route_id: str = Field(pattern=_SHA256_PATTERN)
    obligation_set_ref: artifacts.ArtifactRef
    model_input_obligation_ref: artifacts.ArtifactRef
    configured_port_source_ref: artifacts.ArtifactRef
    planner_report_ref: artifacts.ArtifactRef
    requirement_gap_id: str
    planner_record_id: str
    reason_codes: tuple[Literal["native_derivation_plan_not_selected"], ...]
    model_goal_status: Literal["inputs_pending"] = "inputs_pending"
    action_authority: Literal["not_established"] = "not_established"
    publication_authority: Literal[False] = False
    source_currentness: Literal["not_established"] = "not_established"

    @model_validator(mode="after")
    def _selected_target_refs(self) -> NativeModelInputTargetProjection:
        expected = (
            (self.obligation_set_ref, "runtime.quality.model_input_obligation_set"),
            (self.model_input_obligation_ref, "runtime.quality.model_input_obligation"),
            (
                self.configured_port_source_ref,
                "runtime.quality.n7_configured_candidate_port_source",
            ),
            (self.planner_report_ref, "runtime.acquisition_planner_report"),
        )
        if any(
            ref.kind != kind
            or ref.media_type != "application/json"
            or ref.manifest_profile_sha256 is None
            for ref, kind in expected
        ):
            raise ValueError("native_model_input_target_ref_unselected")
        if self.reason_codes != ("native_derivation_plan_not_selected",):
            raise ValueError("native_model_input_target_reason_mismatch")
        return self


class AcquisitionRouteListResponse(BaseModel):
    """Run-bound list response; the current closure admits at most one route."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str
    routes: tuple[
        AcquisitionRouteProjection
        | NativeDerivationLeafRouteProjection
        | NativeModelInputTargetProjection,
        ...,
    ]


class AcquisitionDecisionRequestResponse(BaseModel):
    """Persisted authority result without an external effect."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str
    route_id: str = Field(pattern=_SHA256_PATTERN)
    authority_decision_ref: str = Field(pattern=_SHA256_PATTERN)
    outcome: Literal["decision_required", "decision_available"]
    human_decision_request: dict[str, object] | None = None
    world_growth: Literal["not_established"] = "not_established"


class AcquisitionExecutionResponse(BaseModel):
    """Durable deferred-job admission or historical retry response.

    The decision ref attributes the selected recorded permission. A completed
    retry reports historical execution and grants no current effect authority.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str
    route_id: str = Field(pattern=_SHA256_PATTERN)
    job_id: str
    authority_decision_ref: str = Field(pattern=_SHA256_PATTERN)
    status: Literal["accepted", "completed"] = "accepted"
    receipt_phase: Literal[
        "requested",
        "authorization_refreshed",
        "executing",
        "outcome_selected",
        "world_committed_reentry_pending",
        "candidate_input_reentry_pending",
        "terminal",
    ] = "requested"
    selected_receipt_ref: artifacts.ArtifactRef | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    world_growth: Literal["not_established"] = "not_established"

    @model_validator(mode="after")
    def _status_matches_receipt_phase(self) -> AcquisitionExecutionResponse:
        if (self.status == "completed") != (self.receipt_phase == "terminal"):
            raise ValueError("acquisition_execution_status_phase_mismatch")
        if self.selected_receipt_ref is not None and (
            self.selected_receipt_ref.manifest_profile_sha256 is None
            or self.selected_receipt_ref.kind
            != (
                "runtime_quality.acquisition_route_loop_receipt"
                if self.receipt_phase == "terminal"
                else (
                    "runtime_quality.acquisition_route_phase_receipt"
                    if self.receipt_phase == "world_committed_reentry_pending"
                    or (
                        self.receipt_phase == "outcome_selected"
                        and self.selected_receipt_ref.kind
                        == "runtime_quality.acquisition_route_phase_receipt"
                    )
                    else "runtime_quality.acquisition_candidate_experiment_phase_receipt"
                )
            )
        ):
            raise ValueError("acquisition_execution_selected_receipt_invalid")
        return self


@dataclass(frozen=True, slots=True)
class _ValidatedAcquisitionMutation:
    """One route closure bound to the server-derived action identity."""

    closure: VerifiedAcquisitionRouteClosure
    job_id: str


class AcquisitionOwnerExecutionResult(BaseModel):
    """Strict owner-port result; refs denote artifacts the external owner already persisted."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[
        "AcquisitionOwnerExecutionResult@1.0", "AcquisitionOwnerExecutionResult@1.1"
    ] = "AcquisitionOwnerExecutionResult@1.0"
    disposition: Literal["quarantined_no_growth", "world_committed", "candidate_input_prepared"]
    owner_receipt_refs: tuple[str, ...] = Field(min_length=1)
    admitted_observation_delta: int = Field(ge=0)
    overlay_admission_receipt_ref: str | None = Field(
        default=None,
        pattern=_SHA256_PATTERN,
    )
    post_epoch_event_ref: str | None = Field(default=None, pattern=_SHA256_PATTERN)
    authority_badge: Literal[
        "behavioral_fixture_not_production", "native_owner_verified", "candidate_input_only"
    ] = "behavioral_fixture_not_production"
    action_phase_ref: str | None = Field(default=None, pattern=_SHA256_PATTERN)
    candidate_action_ref: artifacts.ArtifactRef | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _world_commit_requires_active_owner_evidence(
        self,
    ) -> AcquisitionOwnerExecutionResult:
        if self.disposition == "candidate_input_prepared":
            if (
                self.schema_version != "AcquisitionOwnerExecutionResult@1.1"
                or self.authority_badge != "candidate_input_only"
                or self.candidate_action_ref is None
                or self.candidate_action_ref.kind
                != "runtime_quality.acquisition_candidate_action_receipt"
                or self.candidate_action_ref.media_type != "application/json"
                or self.candidate_action_ref.manifest_profile_sha256 is None
                or str(self.candidate_action_ref.artifact_id) not in self.owner_receipt_refs
                or self.action_phase_ref is None
                or self.admitted_observation_delta != 0
                or self.overlay_admission_receipt_ref is not None
                or self.post_epoch_event_ref is not None
            ):
                raise ValueError("candidate_input_owner_evidence_incomplete")
        elif self.schema_version != "AcquisitionOwnerExecutionResult@1.0" or (
            self.candidate_action_ref is not None or self.authority_badge == "candidate_input_only"
        ):
            raise ValueError("candidate_input_owner_schema_mismatch")
        elif self.disposition == "world_committed":
            if (
                self.admitted_observation_delta <= 0
                or self.overlay_admission_receipt_ref is None
                or self.post_epoch_event_ref is None
            ):
                raise ValueError("world_commit_owner_evidence_incomplete")
        elif (
            self.admitted_observation_delta != 0
            or self.overlay_admission_receipt_ref is not None
            or self.post_epoch_event_ref is not None
        ):
            raise ValueError("quarantine_cannot_claim_world_growth")
        if any(not ref.startswith("sha256:") for ref in self.owner_receipt_refs):
            raise ValueError("owner_receipt_ref_invalid")
        if (
            self.action_phase_ref is not None
            and self.action_phase_ref not in self.owner_receipt_refs
        ):
            raise ValueError("owner_action_phase_ref_missing")
        return self


class AcquisitionExecutionPort(Protocol):
    """External owner port; no raw path, CAS, journal, passport, or epoch inputs."""

    def execute(
        self,
        closure: VerifiedAcquisitionRouteClosure,
        *,
        action_phase_ref: str | None = None,
    ) -> AcquisitionOwnerExecutionResult: ...

    def recover_owned_result(
        self,
        closure: VerifiedAcquisitionRouteClosure,
        *,
        action_phase_ref: str | None = None,
    ) -> AcquisitionOwnerExecutionResult: ...

    def project_world_growth_outcome(
        self, closure: VerifiedAcquisitionRouteClosure
    ) -> tuple[
        Literal["not_established", "no_growth", "admitted_delta"],
        AcquisitionWorldGrowthReceipt | None,
    ]: ...

    def project_measurement_outcome(
        self,
        closure: VerifiedAcquisitionRouteClosure,
        growth: AcquisitionWorldGrowthReceipt,
    ) -> MeasurementAcquisitionOutcome | None: ...

    def reenter(
        self,
        closure: VerifiedAcquisitionRouteClosure,
        result: AcquisitionOwnerExecutionResult,
    ) -> str | NativeDerivationInputsPending: ...

    def resume_reentry(
        self,
        closure: VerifiedAcquisitionRouteClosure,
        owner_receipt_refs: tuple[str, ...],
    ) -> str | NativeDerivationInputsPending: ...


class AcquisitionAuthorityGatewayProvider(Protocol):
    """External signed authority inputs resolved by the deployment composition root."""

    def for_request(
        self,
        *,
        closure: VerifiedAcquisitionRouteClosure,
        request: AcquisitionRouteMutationRequest,
        job_id: str,
        bound_permission: BoundActionPermissionVerification,
        effect_handler: Callable[[OperationInvocationRecord], object],
    ) -> AgentActionAuthorityGateway: ...

    def for_candidate_experiment_request(
        self,
        *,
        origin: VerifiedCandidateExperimentOrigin,
        request: CandidateExperimentRouteMutationRequest,
        job_id: str,
        bound_permission: BoundActionPermissionVerification,
        effect_handler: Callable[[OperationInvocationRecord], object],
    ) -> AgentActionAuthorityGateway: ...

    def for_candidate_experiment_reuse_request(
        self,
        *,
        selection: CandidateExperimentReuseActionSelection,
        bound_permission: BoundActionPermissionVerification,
        effect_handler: Callable[[OperationInvocationRecord], object],
    ) -> AgentActionAuthorityGateway: ...

    def for_candidate_experiment_reuse_job(
        self,
        *,
        selection: CandidateExperimentReuseActionSelection,
        decision_ref: str,
        effect_handler: Callable[[OperationInvocationRecord], object],
    ) -> AgentActionAuthorityGateway: ...

    def load_candidate_experiment_reuse_decision_history(
        self,
        *,
        selection: CandidateExperimentReuseActionSelection,
        decision_ref: str,
    ) -> AuthenticatedAgentActionDecisionHistory: ...

    def load_candidate_experiment_decision_history(
        self,
        *,
        origin: VerifiedCandidateExperimentOrigin,
        request: CandidateExperimentRouteMutationRequest,
        job_id: str,
        decision_ref: str,
    ) -> AuthenticatedAgentActionDecisionHistory: ...

    def load_acquisition_decision_history(
        self,
        *,
        closure: VerifiedAcquisitionRouteClosure,
        request: AcquisitionRouteMutationRequest,
        job_id: str,
        decision_ref: str,
    ) -> AuthenticatedAgentActionDecisionHistory: ...

    def for_job(
        self,
        *,
        closure: VerifiedAcquisitionRouteClosure,
        request: AcquisitionRouteMutationRequest,
        job_id: str,
        decision_ref: str,
        effect_handler: Callable[[OperationInvocationRecord], object],
    ) -> AgentActionAuthorityGateway: ...


@dataclass(frozen=True, slots=True)
class VerifiedModelInputUseWorker:
    """Exact active source, running lease and current signed effect gateway."""

    selection: SelectedModelInputSuccessorAction
    admission: ControlJobExecutionAdmission
    gateway: AgentActionAuthorityGateway
    decision: PersistedAgentActionDecision


class AcquisitionActionService:
    """Compose current route, PA2/DS9 authority, worker, owner port, and recovery."""

    _authority_provider: AcquisitionAuthorityGatewayProvider | None = None

    def __init__(
        self,
        *,
        control_service: ControlPlaneService,
        human_decision_service: HumanDecisionService,
        authority_provider: AcquisitionAuthorityGatewayProvider | None = None,
        execution_port: AcquisitionExecutionPort | None = None,
        world_growth_config: AcquisitionWorldGrowthConfig | None = None,
        epoch_deployment: EpochDeployment | None = None,
        movement_service: AcquisitionMovementService | None = None,
    ) -> None:
        if type(control_service) is not ControlPlaneService:
            raise TypeError("acquisition service requires the exact control service")
        if type(human_decision_service) is not HumanDecisionService:
            raise TypeError("acquisition service requires the exact DS9 service")
        production_execution_port: AcquisitionExecutionPort | None = None
        if execution_port is None:
            from .acquisition_surface_execution import (
                build_production_world_bank_wdi_execution_port,
            )

            execution_port = build_production_world_bank_wdi_execution_port(
                control_service=control_service,
                world_growth_config=world_growth_config,
                epoch_deployment=epoch_deployment,
            )
            production_execution_port = execution_port
        if authority_provider is not None and any(
            not callable(getattr(authority_provider, name, None))
            for name in ("for_request", "for_job")
        ):
            raise TypeError("acquisition authority provider contract invalid")
        if execution_port is not None and any(
            not callable(getattr(execution_port, name, None))
            for name in ("execute", "reenter", "resume_reentry")
        ):
            raise TypeError("acquisition execution port contract invalid")
        self._movement_service = movement_service
        self.control_service = control_service
        self.human_decision_service = human_decision_service
        self._authority_provider = authority_provider
        self._execution_port = execution_port
        self._production_execution_port = production_execution_port
        if movement_service is not None:
            movement_service.bind_completed_control_job_core_source_resolver(
                control_service.resolve_completed_control_job_core_run_source
            )
        control_service.bind_acquisition_job_handler(self.handle_job)

    def list_routes(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
    ) -> AcquisitionRouteListResponse:
        """Return costed routes and read-only native leaves awaiting owner inputs."""

        loop = self._route_loop(tenant_id=tenant_id, cell_id=cell_id)
        try:
            native_routes = loop.resolve_native_derivation_leaf_routes(run_id=run_id)
        except AcquisitionRouteClosureError as exc:
            raise AcquisitionActionServiceError(exc.code) from exc
        if native_routes:
            routes = tuple(
                self._native_model_input_target_projection(
                    item, tenant_id=tenant_id, cell_id=cell_id, run_id=run_id
                )
                if type(item) is NativeModelInputTargetAvailability
                else self._native_leaf_projection(
                    item, tenant_id=tenant_id, cell_id=cell_id, run_id=run_id
                )
                if type(item) is NativeDerivationLeafRouteAvailability
                else self._projection(item)
                for item in native_routes
            )
            return AcquisitionRouteListResponse(run_id=run_id, routes=routes)
        try:
            closures = loop.resolve_current_ordinary_routes(run_id=run_id)
        except AcquisitionRouteClosureError as exc:
            raise AcquisitionActionServiceError(exc.code) from exc
        return AcquisitionRouteListResponse(
            run_id=run_id,
            routes=tuple(self._projection(closure) for closure in closures),
        )

    def get_route(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        route_id: str,
    ) -> (
        AcquisitionRouteProjection
        | NativeDerivationLeafRouteProjection
        | NativeModelInputTargetProjection
    ):
        """Return one exact costed route or a read-only native leaf projection."""

        loop = self._route_loop(tenant_id=tenant_id, cell_id=cell_id)
        try:
            native_routes = loop.resolve_native_derivation_leaf_routes(run_id=run_id)
        except AcquisitionRouteClosureError as exc:
            raise AcquisitionActionServiceError(exc.code) from exc
        matches = tuple(item for item in native_routes if item.route_id == route_id)
        if len(matches) > 1:
            raise AcquisitionActionServiceError("native_leaf_route_ambiguous")
        if matches:
            selected = matches[0]
            if type(selected) is NativeModelInputTargetAvailability:
                return self._native_model_input_target_projection(
                    selected, tenant_id=tenant_id, cell_id=cell_id, run_id=run_id
                )
            if type(selected) is NativeDerivationLeafRouteAvailability:
                return self._native_leaf_projection(
                    selected, tenant_id=tenant_id, cell_id=cell_id, run_id=run_id
                )
            return self._projection(selected)
        if native_routes:
            raise AcquisitionActionServiceError("native_leaf_route_not_current")
        closure = self._resolve(
            tenant_id=tenant_id, cell_id=cell_id, run_id=run_id, route_id=route_id
        )
        return self._projection(closure)

    @staticmethod
    def _native_model_input_target_projection(
        target: NativeModelInputTargetAvailability,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
    ) -> NativeModelInputTargetProjection:
        return NativeModelInputTargetProjection(
            tenant_id=tenant_id,
            cell_id=cell_id,
            run_id=run_id,
            route_id=target.route_id,
            obligation_set_ref=target.obligation_set_ref,
            model_input_obligation_ref=target.model_input_obligation_ref,
            configured_port_source_ref=target.configured_port_source_ref,
            planner_report_ref=target.planner_report_ref,
            requirement_gap_id=target.requirement_gap_id,
            planner_record_id=target.planner_record_id,
            reason_codes=target.reason_codes,
        )

    @staticmethod
    def _native_leaf_projection(
        route: NativeDerivationLeafRouteAvailability,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
    ) -> NativeDerivationLeafRouteProjection:
        return NativeDerivationLeafRouteProjection(
            tenant_id=tenant_id,
            cell_id=cell_id,
            run_id=run_id,
            route_id=route.route_id,
            source_node_id=route.source_node_id,
            derivation_bundle_ref=route.derivation_bundle_ref,
            requirement_gap_id=route.requirement_gap_id,
            planner_record_id=route.planner_record_id,
            selected_supplier_ref=route.selected_supplier_ref,
            reason_codes=route.reason_codes,
        )

    def request_decision(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        route_id: str,
        request: AcquisitionRouteMutationRequest,
        bound_permission: BoundActionPermissionVerification,
    ) -> AcquisitionDecisionRequestResponse:
        """Persist the PA2 decision/request without consuming or invoking the effect."""

        if request.custody_recovery is not None:
            raise AcquisitionActionServiceError("acquisition_custody_recovery_execute_only")
        admission = self._validated_mutation(
            tenant_id=tenant_id,
            cell_id=cell_id,
            run_id=run_id,
            route_id=route_id,
            request=request,
        )
        closure = admission.closure
        provider = self._require_authority_provider()
        operation, invocation, intent = self._action_tuple(closure, request)
        job_id = admission.job_id

        def _no_effect(_invocation: OperationInvocationRecord) -> object:
            raise RuntimeError("decision request cannot invoke an acquisition effect")

        gateway = provider.for_request(
            closure=closure,
            request=request,
            job_id=job_id,
            bound_permission=bound_permission,
            effect_handler=_no_effect,
        )
        with agent_action_authority_scope(gateway):
            decision = produce_agent_action_authority_decision(
                bound_permission=bound_permission,
                operation=operation,
                invocation=invocation,
                intent=intent,
            )
            persisted = gateway.persist_decision(decision)
        return AcquisitionDecisionRequestResponse(
            run_id=run_id,
            route_id=route_id,
            authority_decision_ref=str(persisted.write_result.cas_ref.artifact_id),
            outcome=(
                "decision_required" if decision.outcome == "refused" else "decision_available"
            ),
            human_decision_request=(
                decision.human_decision_request.model_dump(mode="json")
                if decision.human_decision_request is not None
                else None
            ),
        )

    def execute(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        route_id: str,
        request: AcquisitionRouteMutationRequest,
        bound_permission: BoundActionPermissionVerification,
        request_id: str | None,
        principal: RuntimePrincipal | None,
        recovery_approval_expires_at: int | None = None,
    ) -> AcquisitionExecutionResponse:
        """Reserve a durable allow, persist requested phase, and enqueue without effect."""

        if request.custody_recovery is not None:
            return self._request_native_custody_recovery(
                tenant_id=tenant_id,
                cell_id=cell_id,
                run_id=run_id,
                route_id=route_id,
                request=request,
                bound_permission=bound_permission,
                principal=principal,
                approval_expires_at=recovery_approval_expires_at,
            )
        admission = self._validated_mutation(
            tenant_id=tenant_id,
            cell_id=cell_id,
            run_id=run_id,
            route_id=route_id,
            request=request,
        )
        closure = admission.closure
        provider = self._require_authority_provider()
        self._require_production_execution_bridge(closure)
        self._require_execution_port()
        operation, invocation, intent = self._action_tuple(closure, request)
        job_id = admission.job_id
        action_generation = self._action_generation(closure, job_id)

        def _no_http_effect(_invocation: OperationInvocationRecord) -> object:
            raise RuntimeError("HTTP acquisition reservation cannot invoke an effect")

        gateway = provider.for_request(
            closure=closure,
            request=request,
            job_id=job_id,
            bound_permission=bound_permission,
            effect_handler=_no_http_effect,
        )
        try:
            with agent_action_authority_scope(gateway):
                persisted = reserve_agent_external_action(
                    bound_permission=bound_permission,
                    operation=operation,
                    invocation=invocation,
                    intent=intent,
                )
        except AgentActionAuthorityRefused as exc:
            raise AcquisitionActionServiceError("human_decision_required") from exc
        decision_ref = str(persisted.write_result.cas_ref.artifact_id)
        if closure.ordinary_offer is not None and not (
            closure.ordinary_offer.effective_at
            <= persisted.decision.decided_at
            < closure.ordinary_offer.expires_at
        ):
            raise AcquisitionActionServiceError("ordinary_acquisition_offer_expired_at_acceptance")
        requested = self._phase_receipt(
            action_generation=action_generation,
            closure=closure,
            job_id=job_id,
            decision_ref=decision_ref,
            receipt_phase="requested",
            predecessor_receipt_ref=None,
            owner_receipt_refs=(),
        )
        sink = self.control_service.acquisition_route_sink
        head = sink.get_head(requested)
        if head is None:
            if closure.ordinary_offer is None:
                sink.persist_phase(requested)
            else:
                sink.persist_phase(requested, scoped_ordinary_request=True)
        elif head.job_id != job_id or head.receipt_phase not in {
            "requested",
            "executing",
            "outcome_selected",
            "world_committed_reentry_pending",
            "terminal",
        }:
            raise AcquisitionActionServiceError("acquisition_action_head_conflict")
        self.control_service.enqueue_acquisition_job(
            job_id=job_id,
            run_id=run_id,
            payload={
                "tenant_id": tenant_id,
                "cell_id": cell_id,
                "run_id": run_id,
                "route_id": route_id,
                "decision_ref": decision_ref,
                "request": request.model_dump(mode="json"),
                "operation": operation.model_dump(mode="json"),
                "invocation": invocation.model_dump(mode="json"),
                "intent": intent.model_dump(mode="json"),
                **self._costed_candidate_time_limits_payload(closure),
                **(
                    {"ordinary_acquisition_offer": closure.ordinary_offer.model_dump(mode="json")}
                    if closure.ordinary_offer is not None
                    else {}
                ),
            },
            request_id=request_id,
            principal=principal,
        )
        return AcquisitionExecutionResponse(
            run_id=run_id,
            route_id=route_id,
            job_id=job_id,
            authority_decision_ref=decision_ref,
        )

    def _native_custody_recovery_descriptor(
        self,
        closure: VerifiedAcquisitionRouteClosure,
    ) -> AcquisitionCustodyRecoveryProjection | None:
        """Expose a failed-attempt/head locator; it supplies no permission."""
        if closure.native_derivation_leaf_scope is None:
            return None
        heads = self.control_service._control_store.list_acquisition_action_heads(
            tenant_id=closure.tenant_id,
            cell_id=closure.cell_id,
            run_id=closure.run_id,
            source_job_id=closure.source_job_id,
            route_id=closure.route_id,
        )
        if not heads:
            return None
        head = heads[-1]
        job = self.control_service._control_store.get_job(head.job_id)
        if (
            job is None
            or job.state != "failed"
            or job.attempt < 1
            or head.receipt_phase not in {"outcome_selected", "world_committed_reentry_pending"}
            or head.receipt_manifest_profile_sha256 is None
        ):
            return None
        selected = artifacts.ArtifactRef(
            artifact_id=artifacts.ArtifactID(head.receipt_ref),
            kind="runtime_quality.acquisition_route_phase_receipt",
            media_type="application/json",
            manifest_profile_sha256=head.receipt_manifest_profile_sha256,
        )
        if (
            self._native_custody_selected_head(
                closure=closure,
                job_id=job.job_id,
                selected=selected,
            )
            != head
        ):
            raise AcquisitionActionServiceError("acquisition_custody_recovery_head_changed")
        return AcquisitionCustodyRecoveryProjection(failed_attempt=job.attempt, head_ref=selected)

    def _native_custody_selected_head(
        self,
        *,
        closure: VerifiedAcquisitionRouteClosure,
        job_id: str,
        selected: artifacts.ArtifactRef,
    ) -> AcquisitionActionHeadRecord:
        """Reopen an exact Native phase in the canonical route-current chain."""
        from .control_plane_store import AcquisitionActionHeadRecord

        sink = self.control_service.acquisition_route_sink
        outcome = sink.current_action_outcome(
            tenant_id=closure.tenant_id,
            cell_id=closure.cell_id,
            run_id=closure.run_id,
            source_job_id=closure.source_job_id,
            route_id=closure.route_id,
        )
        if (
            closure.native_derivation_leaf_scope is None
            or outcome is None
            or outcome.head.job_id != job_id
        ):
            raise AcquisitionActionServiceError("acquisition_custody_recovery_head_not_current")
        matches = tuple(
            p for p in outcome.phase_chain if p.receipt_ref == str(selected.artifact_id)
        )
        if len(matches) != 1:
            raise AcquisitionActionServiceError("acquisition_custody_recovery_ancestor_missing")
        phase = matches[0].receipt
        if (
            type(phase) is not AcquisitionRoutePhaseReceipt
            or phase.receipt_phase not in {"outcome_selected", "world_committed_reentry_pending"}
            or phase.owner_declared_profile_ref != closure.owner_declared_profile_ref
            or phase.native_leaf_provider_selection != closure.native_derivation_leaf_provider
            or phase.compiled_ref != closure.compiled_ref
            or phase.planner_report_hash != agent_action_content_hash(closure.planner_report)
            or phase.cost_basis_hash != closure.cost_basis_hash
            or phase.job_id != job_id
            or not phase.owner_receipt_refs
            or selected.kind != "runtime_quality.acquisition_route_phase_receipt"
            or selected.media_type != "application/json"
            or selected.manifest_profile_sha256 is None
        ):
            raise AcquisitionActionServiceError(
                "acquisition_custody_recovery_native_phase_required"
            )
        head = self.control_service._control_store.get_acquisition_action_head_by_receipt(
            tenant_id=closure.tenant_id,
            cell_id=closure.cell_id,
            run_id=closure.run_id,
            source_job_id=closure.source_job_id,
            route_id=closure.route_id,
            action_generation=outcome.head.action_generation,
            receipt_ref=str(selected.artifact_id),
        )
        if (
            type(head) is not AcquisitionActionHeadRecord
            or head.job_id != job_id
            or head.receipt_manifest_profile_sha256 != selected.manifest_profile_sha256
            or AcquisitionRoutePhaseReceipt.model_validate(
                require_declared_profile(
                    read_core_json_artifact(self.control_service._artifact_store, selected)
                )
            )
            != phase
        ):
            raise AcquisitionActionServiceError("acquisition_custody_recovery_profile_mismatch")
        return head

    def _request_native_custody_recovery(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        route_id: str,
        request: AcquisitionRouteMutationRequest,
        bound_permission: BoundActionPermissionVerification,
        principal: RuntimePrincipal | None,
        approval_expires_at: int | None = None,
    ) -> AcquisitionExecutionResponse:
        """Select recovery of the existing action under exactly bound approval."""
        from .acquisition_admission_bundle import require_acquisition_bound_permission

        selected = request.custody_recovery
        if (
            selected is None
            or principal is None
            or principal.authenticated is not True
            or (principal.tenant_id, principal.cell_id) != (tenant_id, cell_id)
        ):
            raise AcquisitionActionServiceError("acquisition_custody_recovery_actor_refused")
        if selected.requires_live_approval and (
            type(approval_expires_at) is not int
            or approval_expires_at <= datetime.now(UTC).timestamp()
        ):
            raise AcquisitionActionServiceError("acquisition_custody_recovery_step_up_expired")
        resource_digest = require_acquisition_bound_permission(bound_permission, request)
        permission_sha256 = agent_action_permission_hash(bound_permission)
        proof = bound_permission.verification
        if (
            proof.subject != principal.subject
            or proof.tenant_id != tenant_id
            or frozenset(proof.roles) != principal.roles
        ):
            raise AcquisitionActionServiceError("acquisition_custody_recovery_actor_refused")
        original_request = request.model_copy(update={"custody_recovery": None})
        job_id = self._job_id_for_request(
            tenant_id=tenant_id,
            cell_id=cell_id,
            run_id=run_id,
            route_id=route_id,
            request=original_request,
        )
        control = self.control_service
        store = control._control_store
        job = store.get_job(job_id)
        if (
            job is None
            or job.kind != "acquisition"
            or job.run_id != run_id
            or job.payload_ref is None
        ):
            raise AcquisitionActionServiceError(
                "acquisition_custody_recovery_existing_job_required"
            )
        scope, _ = store._reconcile_control_job_creation_envelope(job)
        if (
            scope.status != "established"
            or not scope.actor_authenticated
            or scope.actor_subject != principal.subject
            or job.submitted_by != principal.subject
            or (scope.tenant_id, scope.cell_id) != (tenant_id, cell_id)
            or frozenset(scope.actor_roles) != principal.roles
        ):
            raise AcquisitionActionServiceError("acquisition_custody_recovery_actor_refused")
        stored = control._load_payload_ref(
            job.payload_ref, kind="runtime.control_job_payload.acquisition"
        )
        payload = ControlPlaneService._job_payload_without_telemetry(stored)
        if (
            AcquisitionRouteMutationRequest.model_validate(payload.get("request"))
            != original_request
        ):
            raise AcquisitionActionServiceError("acquisition_custody_recovery_request_changed")
        admission = self._validated_mutation(
            tenant_id=tenant_id,
            cell_id=cell_id,
            run_id=run_id,
            route_id=route_id,
            request=original_request,
        )
        closure = admission.closure
        decision_ref = str(payload.get("decision_ref") or "")
        operation, invocation, intent = self._action_tuple(closure, original_request)
        expected_payload = {
            "tenant_id": tenant_id,
            "cell_id": cell_id,
            "run_id": run_id,
            "route_id": route_id,
            "decision_ref": decision_ref,
            "request": original_request.model_dump(mode="json"),
            "operation": operation.model_dump(mode="json"),
            "invocation": invocation.model_dump(mode="json"),
            "intent": intent.model_dump(mode="json"),
        }
        if CANDIDATE_ACQUISITION_TIME_LIMITS_KEY in payload:
            limits = CandidateAcquisitionTimeLimits.model_validate(
                payload[CANDIDATE_ACQUISITION_TIME_LIMITS_KEY]
            )
            expected_payload[CANDIDATE_ACQUISITION_TIME_LIMITS_KEY] = limits.model_dump(mode="json")
        if payload != expected_payload:
            raise AcquisitionActionServiceError("acquisition_custody_recovery_payload_changed")
        provider = self._require_authority_provider()
        read_history = getattr(provider, "load_acquisition_decision_history", None)
        if not callable(read_history):
            raise AcquisitionActionServiceError(
                "acquisition_custody_recovery_history_owner_missing"
            )
        history = read_history(
            closure=closure,
            request=original_request,
            job_id=job_id,
            decision_ref=decision_ref,
        )
        if type(history) is not AuthenticatedAgentActionDecisionHistory:
            raise AcquisitionActionServiceError("acquisition_custody_recovery_history_unverified")
        permission = history.decision.permission_snapshot
        if (
            history.current_authority != "not_revalidated"
            or history.decision_ref != decision_ref
            or decision_ref != f"sha256:{history.payload_sha256}"
            or not history.durable_event_id
            or not history.signer_identity
            or history.decision.outcome != "allowed"
            or permission is None
            or permission.subject != principal.subject
            or permission.tenant_id != tenant_id
            or frozenset(permission.roles) != principal.roles
        ):
            raise AcquisitionActionServiceError("acquisition_custody_recovery_history_unverified")
        head = self._native_custody_selected_head(
            closure=closure,
            job_id=job_id,
            selected=selected.head_ref,
        )
        request_sha256 = agent_action_content_hash(request)
        try:
            if isinstance(selected, AcquisitionInterruptedCustodyRecoveryRequest):
                recovered = store.request_expired_native_acquisition_custody_recovery(
                    expected_job=job,
                    interrupted_attempt=selected.interrupted_attempt,
                    head=head,
                    execution_scope=scope,
                    request_sha256=request_sha256,
                    permission_sha256=permission_sha256,
                    resource_digest=resource_digest,
                    n4_recovery=selected.n4_recovery,
                    approval_expires_at=approval_expires_at,
                )
            else:
                draft_args = (
                    {
                        "settled_draft": selected.settled_draft,
                        "approval_expires_at": approval_expires_at,
                    }
                    if selected.settled_draft is not None
                    else {}
                )
                recovered = control.recover_native_acquisition_custody_job(
                    expected_job=job,
                    failed_attempt=selected.failed_attempt,
                    head=head,
                    execution_scope=scope,
                    request_sha256=request_sha256,
                    permission_sha256=permission_sha256,
                    resource_digest=resource_digest,
                    **draft_args,
                )
        except (RuntimeError, ValueError) as exc:
            raise AcquisitionActionServiceError("acquisition_custody_recovery_conflict") from exc
        current = control.acquisition_route_sink.current_action_outcome(
            tenant_id=tenant_id,
            cell_id=cell_id,
            run_id=run_id,
            source_job_id=closure.source_job_id,
            route_id=route_id,
        )
        if current is None or current.head.job_id != job_id:
            raise AcquisitionActionServiceError("acquisition_custody_recovery_head_changed")
        completed = recovered.state == "completed" and current.head.receipt_phase == "terminal"
        phase = "terminal" if completed else head.receipt_phase
        return AcquisitionExecutionResponse(
            run_id=run_id,
            route_id=route_id,
            job_id=job_id,
            authority_decision_ref=decision_ref,
            status="completed" if completed else "accepted",
            receipt_phase=phase,
            selected_receipt_ref=(
                artifacts.ArtifactRef(
                    artifact_id=artifacts.ArtifactID(current.head.receipt_ref),
                    kind="runtime_quality.acquisition_route_loop_receipt",
                    media_type="application/json",
                    manifest_profile_sha256=current.head.receipt_manifest_profile_sha256,
                )
                if completed
                else selected.head_ref
            ),
        )

    def handle_job(
        self,
        job: ControlJobRecord,
        payload: dict[str, Any],
        execution_scope: ControlJobExecutionScope,
    ) -> dict[str, Any]:
        """Run only with the tenant/cell admission attached to the live job lease."""
        from .acquisition_authority_provider import ProductionAcquisitionAuthorityProvider

        provider = self._authority_provider
        if (
            type(provider) is ProductionAcquisitionAuthorityProvider
            and provider.history_reader_only
        ):
            raise AcquisitionActionServiceError("acquisition_history_reader_read_only")

        if payload.get("action_kind") == MODEL_INPUT_USE_ACTION_KIND:
            raw_request = payload.get("request")
            if type(raw_request) is dict and "native_use" in raw_request:
                return self._handle_native_model_input_use_job(job, payload, execution_scope)
            return self._handle_model_input_use_job(job, payload, execution_scope)
        if payload.get("action_kind") == CANDIDATE_EXPERIMENT_ACTION_KIND:
            return self._handle_candidate_experiment_job(job, payload, execution_scope)
        if payload.get("action_kind") == CANDIDATE_EXPERIMENT_REUSE_ACTION_KIND:
            return self._handle_candidate_experiment_reuse_job(job, payload, execution_scope)
        return self._handle_costed_acquisition_job(job, payload, execution_scope)

    def _legacy_costed_candidate_route(
        self,
        job: ControlJobRecord,
        payload: dict[str, Any],
        execution_scope: ControlJobExecutionScope,
    ) -> bool:
        """Apply defaults to an old job only when its exact candidate route is configured."""
        bridge = self._configured_candidate_bridge()
        if bridge is None:
            return False
        key = (
            execution_scope.tenant_id,
            execution_scope.cell_id,
            job.run_id,
            payload.get("route_id"),
        )
        return any(route.key == key for route in bridge.config.candidate_source_routes)

    @staticmethod
    def _candidate_acquisition_time(
        job: ControlJobRecord, payload: dict[str, Any]
    ) -> CandidateAcquisitionAttemptTime:
        """Use the authenticated job's first running timestamp and creation limits."""
        if job.started_at is None:
            raise AcquisitionActionServiceError("candidate_acquisition_time_owner_not_established")
        return CandidateAcquisitionAttemptTime(
            limits=CandidateAcquisitionTimeLimits.model_validate(
                payload.get(CANDIDATE_ACQUISITION_TIME_LIMITS_KEY, {})
            ),
            job_id=job.job_id,
            attempt=job.attempt,
            created_at=job.created_at,
            started_at=job.started_at,
        )

    def _handle_costed_acquisition_job(
        self,
        job: ControlJobRecord,
        payload: dict[str, Any],
        execution_scope: ControlJobExecutionScope,
    ) -> dict[str, Any]:
        """Run a costed acquisition or recover its current owner-selected phase."""
        if job.kind != "acquisition" or job.run_id is None:
            raise AcquisitionActionServiceError("acquisition_job_kind_mismatch")
        if (
            execution_scope.status != "established"
            or not execution_scope.tenant_id
            or not execution_scope.cell_id
        ):
            raise AcquisitionActionServiceError("acquisition_job_owner_scope_not_established")
        if (
            payload.get("tenant_id") != execution_scope.tenant_id
            or payload.get("cell_id") != execution_scope.cell_id
        ):
            raise AcquisitionActionServiceError("acquisition_job_payload_owner_scope_mismatch")
        request = AcquisitionRouteMutationRequest.model_validate(payload.get("request"))
        if request.custody_recovery is not None:
            raise AcquisitionActionServiceError(
                "acquisition_custody_recovery_creation_payload_invalid"
            )
        if CANDIDATE_ACQUISITION_TIME_LIMITS_KEY not in payload and not (
            self._legacy_costed_candidate_route(job, payload, execution_scope)
        ):
            return self._execute_costed_acquisition_job(job, payload, execution_scope, request)
        admission = self.control_service._control_store.current_execution_job_admission()
        if admission.job.job_id != job.job_id:
            raise AcquisitionActionServiceError("acquisition_job_identity_mismatch")
        if not admission.matches_job_record(job) or admission.scope != execution_scope:
            raise AcquisitionActionServiceError("candidate_acquisition_time_owner_not_established")
        attempt_time = self._candidate_acquisition_time(job, payload)
        with candidate_acquisition_attempt_time(attempt_time):
            progress = self._execute_costed_acquisition_job(job, payload, execution_scope, request)
        return {**progress, "candidate_acquisition_timing": attempt_time.diagnostic()}

    def _execute_costed_acquisition_job(
        self,
        job: ControlJobRecord,
        payload: dict[str, Any],
        execution_scope: ControlJobExecutionScope,
        request: AcquisitionRouteMutationRequest,
    ) -> dict[str, Any]:
        if job.run_id is None or not execution_scope.tenant_id or not execution_scope.cell_id:
            raise AcquisitionActionServiceError("acquisition_job_owner_scope_not_established")
        custody = self.control_service._control_store.current_native_acquisition_custody_recovery()
        if custody is not None:
            head_ref = artifacts.ArtifactRef.model_validate(custody.event.payload["head_ref"])
            recorded_custody: (
                AcquisitionCustodyRecoveryRequest | AcquisitionInterruptedCustodyRecoveryRequest
            )
            if custody.n4_recovery is not None:
                recorded_custody = AcquisitionInterruptedCustodyRecoveryRequest(
                    interrupted_attempt=custody.interrupted_attempt,
                    head_ref=head_ref,
                    n4_recovery=custody.n4_recovery,
                )
            else:
                recorded_custody = AcquisitionCustodyRecoveryRequest(
                    failed_attempt=custody.failed_attempt,
                    head_ref=head_ref,
                    settled_draft=custody.settled_draft,
                )
            recorded_request = request.model_copy(update={"custody_recovery": recorded_custody})
            if (
                agent_action_content_hash(recorded_request)
                != custody.event.payload["request_sha256"]
            ):
                raise AcquisitionActionServiceError("acquisition_custody_recovery_request_changed")
        admission = self._validated_mutation(
            tenant_id=execution_scope.tenant_id,
            cell_id=execution_scope.cell_id,
            run_id=job.run_id,
            route_id=str(payload.get("route_id") or ""),
            request=request,
        )
        if job.job_id != admission.job_id:
            raise AcquisitionActionServiceError("acquisition_job_identity_mismatch")
        closure = admission.closure
        operation = OperationContract.model_validate(payload.get("operation"))
        invocation = OperationInvocationRecord.model_validate(payload.get("invocation"))
        intent = AgentActionIntent.model_validate(payload.get("intent"))
        expected_tuple = self._action_tuple(closure, request)
        if (operation, invocation, intent) != expected_tuple:
            raise AcquisitionActionServiceError("acquisition_job_action_binding_mismatch")
        # The exact expected invocation already binds the current offer's digest.
        self._read_job_ordinary_offer(payload, invocation)
        decision_ref = str(payload.get("decision_ref") or "")
        action_generation = self._action_generation(closure, job.job_id)
        seed = self._phase_receipt(
            action_generation=action_generation,
            closure=closure,
            job_id=job.job_id,
            decision_ref=decision_ref,
            receipt_phase="requested",
            predecessor_receipt_ref=None,
            owner_receipt_refs=(),
        )
        sink = self.control_service.acquisition_route_sink
        head = sink.get_head(seed)
        if head is None:
            raise AcquisitionActionServiceError("acquisition_requested_head_missing")
        if custody is not None:
            self._native_custody_selected_head(
                closure=closure,
                job_id=job.job_id,
                selected=artifacts.ArtifactRef.model_validate(custody.event.payload["head_ref"]),
            )
            if head.receipt_phase not in {
                "outcome_selected",
                "world_committed_reentry_pending",
                "terminal",
            }:
                raise AcquisitionActionServiceError("acquisition_custody_recovery_effect_refused")
            if recorded_custody.requires_live_approval and head != custody.head:
                raise AcquisitionActionServiceError("acquisition_custody_recovery_head_changed")
        port = self._require_execution_port()
        if head.receipt_phase == "terminal":
            self._consume_movement(head.receipt_ref)
            return self._terminal_progress(head)
        require_candidate_acquisition_time()
        if head.receipt_phase == "candidate_input_reentry_pending":
            completed = self._complete_production_candidate_input(closure)
            if completed is None:
                raise AcquisitionRouteRecoveryRequired("candidate_reentry_recovery_required")
            self._consume_movement(completed.receipt_ref)
            return self._terminal_progress(completed)
        if head.receipt_phase == "world_committed_reentry_pending":
            if self._production_execution_bridge_installed():
                completed = self._complete_production_positive_admission(closure)
                if completed is not None:
                    self._consume_movement(completed.receipt_ref)
                    return self._terminal_progress(completed)
            if custody is not None and head.receipt_manifest_profile_sha256 is None:
                raise AcquisitionActionServiceError("acquisition_custody_recovery_profile_required")
            pending_ref = (
                artifacts.ArtifactRef(
                    artifact_id=artifacts.ArtifactID(head.receipt_ref),
                    kind="runtime_quality.acquisition_route_phase_receipt",
                    media_type="application/json",
                    manifest_profile_sha256=head.receipt_manifest_profile_sha256,
                )
                if custody is not None
                else head.receipt_ref
            )
            pending = self._read_phase_receipt(pending_ref)
            terminal = resume_world_committed_reentry(
                sink=sink,
                pending_receipt=pending,
                reentry=lambda: port.resume_reentry(closure, pending.owner_receipt_refs),
            )
            self._consume_movement(terminal.receipt_ref)
            return self._terminal_progress(terminal)
        if (
            head.receipt_phase in {"executing", "outcome_selected"}
            and self._production_execution_bridge_installed()
        ):
            require_candidate_acquisition_time("source_recovery")
            # Recovery reads the already-owned outcome. It never replays the provider effect.
            action_phase_ref = (
                head.receipt_ref
                if head.receipt_phase == "executing"
                else head.predecessor_receipt_ref
            )
            if action_phase_ref is None:
                raise AcquisitionActionServiceError("acquisition_executing_head_missing")
            current = sink.current_action_outcome(
                tenant_id=closure.tenant_id,
                cell_id=closure.cell_id,
                run_id=closure.run_id,
                source_job_id=closure.source_job_id,
                route_id=closure.route_id,
            )
            if (
                current is None
                or current.head != head
                or current.executing_phase_ref != action_phase_ref
                or current.executing_phase is None
            ):
                raise AcquisitionActionServiceError("acquisition_executing_head_changed")
            current_phase = current.executing_phase
            if (
                current_phase.receipt_phase != "executing"
                or current_phase.action_generation != action_generation
                or current_phase.job_id != job.job_id
                or current_phase.tenant_id != closure.tenant_id
                or current_phase.cell_id != closure.cell_id
                or current_phase.run_id != closure.run_id
                or current_phase.source_job_id != closure.source_job_id
                or current_phase.route_id != closure.route_id
                or current_phase.compiled_ref != closure.compiled_ref
                or current_phase.planner_report_hash
                != agent_action_content_hash(closure.planner_report)
                or current_phase.cost_basis_hash != closure.cost_basis_hash
            ):
                raise AcquisitionActionServiceError("acquisition_executing_head_unverified")
            if custody is not None and current.selection_phase_ref is None:
                raise AcquisitionActionServiceError(
                    "acquisition_custody_recovery_owned_outcome_missing"
                )
            result = self._production_execution_port.recover_owned_result(
                closure, action_phase_ref=action_phase_ref
            )
            if (
                result.action_phase_ref != action_phase_ref
                or action_phase_ref not in result.owner_receipt_refs
            ):
                raise AcquisitionActionServiceError("acquisition_owner_recovery_scope_mismatch")
            still_current = sink.current_action_outcome(
                tenant_id=closure.tenant_id,
                cell_id=closure.cell_id,
                run_id=closure.run_id,
                source_job_id=closure.source_job_id,
                route_id=closure.route_id,
            )
            if still_current is None or still_current.head != current.head:
                raise AcquisitionActionServiceError("acquisition_executing_head_changed")
            selected_head = sink.persist_action_outcome_selection(
                action_phase_ref,
                result.owner_receipt_refs,
                **(
                    {"candidate_receipt_ref": result.candidate_action_ref}
                    if result.candidate_action_ref
                    else {}
                ),
            )
            if (
                selected_head.receipt_phase != "outcome_selected"
                or selected_head.predecessor_receipt_ref != action_phase_ref
            ):
                raise AcquisitionActionServiceError("acquisition_action_selection_missing")
            if result.disposition == "candidate_input_prepared":
                return self._persist_candidate_pending_and_reenter(
                    closure=closure,
                    job_id=job.job_id,
                    decision_ref=decision_ref,
                    action_generation=action_generation,
                    predecessor_receipt_ref=selected_head.receipt_ref,
                    owner_receipt_refs=result.owner_receipt_refs,
                    candidate_receipt_ref=result.candidate_action_ref,
                )
            if result.disposition == "quarantined_no_growth":
                terminal = self._terminal_receipt(
                    action_generation=action_generation,
                    closure=closure,
                    job_id=job.job_id,
                    decision_ref=decision_ref,
                    predecessor_receipt_ref=selected_head.receipt_ref,
                    owner_receipt_refs=result.owner_receipt_refs,
                )
                terminal_head = sink.persist_terminal(terminal)
                self._consume_movement(terminal_head.receipt_ref)
                return self._terminal_progress(terminal_head)
            if self._production_execution_bridge_installed():
                completed = self._complete_production_positive_admission(closure)
                if completed is not None:
                    self._consume_movement(completed.receipt_ref)
                    return self._terminal_progress(completed)
            pending = self._phase_receipt(
                action_generation=action_generation,
                closure=closure,
                job_id=job.job_id,
                decision_ref=decision_ref,
                receipt_phase="world_committed_reentry_pending",
                predecessor_receipt_ref=selected_head.receipt_ref,
                owner_receipt_refs=result.owner_receipt_refs,
            )
            terminal = persist_world_commit_and_reenter(
                sink=sink,
                pending_receipt=pending,
                reentry=lambda: port.reenter(closure, result),
            )
            self._consume_movement(terminal.receipt_ref)
            return self._terminal_progress(terminal)
        if head.receipt_phase != "requested":
            raise AcquisitionActionServiceError("acquisition_action_head_not_recoverable")
        require_candidate_acquisition_time("source_acquisition")
        executing = self._phase_receipt(
            action_generation=action_generation,
            closure=closure,
            job_id=job.job_id,
            decision_ref=decision_ref,
            receipt_phase="executing",
            predecessor_receipt_ref=head.receipt_ref,
            owner_receipt_refs=(),
        )
        executing_head = sink.persist_phase(executing)
        result_holder: list[AcquisitionOwnerExecutionResult] = []

        def _effect(_invocation: OperationInvocationRecord) -> object:
            require_candidate_acquisition_time()
            if self._production_execution_bridge_installed():
                result = AcquisitionOwnerExecutionResult.model_validate(
                    port.execute(closure, action_phase_ref=executing_head.receipt_ref)
                )
                if (
                    result.action_phase_ref != executing_head.receipt_ref
                    or executing_head.receipt_ref not in result.owner_receipt_refs
                ):
                    raise AcquisitionActionServiceError(
                        "acquisition_owner_execution_scope_mismatch"
                    )
            else:
                result = AcquisitionOwnerExecutionResult.model_validate(port.execute(closure))
            result_holder.append(result)
            return result

        gateway = self._require_authority_provider().for_job(
            closure=closure,
            request=request,
            job_id=job.job_id,
            effect_handler=_effect,
            decision_ref=decision_ref,
        )
        persisted = gateway.load_persisted_decision(decision_ref)
        gateway.execute_bound_effect(
            operation=operation,
            invocation=invocation,
            intent=intent,
            persisted=persisted,
        )
        if len(result_holder) != 1:
            raise AcquisitionActionServiceError("acquisition_owner_result_missing")
        result = result_holder[0]
        outcome_predecessor_ref = executing_head.receipt_ref
        if self._production_execution_bridge_installed():
            if (
                result.action_phase_ref != executing_head.receipt_ref
                or executing_head.receipt_ref not in result.owner_receipt_refs
            ):
                raise AcquisitionActionServiceError("acquisition_owner_execution_scope_mismatch")
            selected_head = sink.persist_action_outcome_selection(
                executing_head.receipt_ref,
                result.owner_receipt_refs,
                **(
                    {"candidate_receipt_ref": result.candidate_action_ref}
                    if result.candidate_action_ref
                    else {}
                ),
            )
            if (
                selected_head.receipt_phase != "outcome_selected"
                or selected_head.predecessor_receipt_ref != executing_head.receipt_ref
            ):
                raise AcquisitionActionServiceError("acquisition_action_selection_missing")
            outcome_predecessor_ref = selected_head.receipt_ref
        if result.disposition == "candidate_input_prepared":
            return self._persist_candidate_pending_and_reenter(
                closure=closure,
                job_id=job.job_id,
                decision_ref=decision_ref,
                action_generation=action_generation,
                predecessor_receipt_ref=outcome_predecessor_ref,
                owner_receipt_refs=result.owner_receipt_refs,
                candidate_receipt_ref=result.candidate_action_ref,
            )
        if result.disposition == "quarantined_no_growth":
            terminal = self._terminal_receipt(
                action_generation=action_generation,
                closure=closure,
                job_id=job.job_id,
                decision_ref=decision_ref,
                predecessor_receipt_ref=outcome_predecessor_ref,
                owner_receipt_refs=result.owner_receipt_refs,
            )
            terminal_head = sink.persist_terminal(terminal)
            self._consume_movement(terminal_head.receipt_ref)
            return self._terminal_progress(terminal_head)
        if self._production_execution_bridge_installed():
            completed = self._complete_production_positive_admission(closure)
            if completed is not None:
                self._consume_movement(completed.receipt_ref)
                return self._terminal_progress(completed)
        pending = self._phase_receipt(
            action_generation=action_generation,
            closure=closure,
            job_id=job.job_id,
            decision_ref=decision_ref,
            receipt_phase="world_committed_reentry_pending",
            predecessor_receipt_ref=outcome_predecessor_ref,
            owner_receipt_refs=result.owner_receipt_refs,
        )
        terminal = persist_world_commit_and_reenter(
            sink=sink,
            pending_receipt=pending,
            reentry=lambda: port.reenter(closure, result),
        )
        self._consume_movement(terminal.receipt_ref)
        return self._terminal_progress(terminal)

    def _persist_candidate_pending_and_reenter(
        self,
        *,
        closure: VerifiedAcquisitionRouteClosure,
        job_id: str,
        decision_ref: str,
        action_generation: int,
        predecessor_receipt_ref: str,
        owner_receipt_refs: tuple[str, ...],
        candidate_receipt_ref: artifacts.ArtifactRef | None,
    ) -> dict[str, Any]:
        """Record candidate input before re-entry, without asserting observation admission."""
        if not self._production_execution_bridge_installed():
            raise AcquisitionActionServiceError("candidate_input_owner_not_installed")
        pending = self._phase_receipt(
            action_generation=action_generation,
            closure=closure,
            job_id=job_id,
            decision_ref=decision_ref,
            receipt_phase="candidate_input_reentry_pending",
            predecessor_receipt_ref=predecessor_receipt_ref,
            owner_receipt_refs=owner_receipt_refs,
            candidate_receipt_ref=candidate_receipt_ref,
        )
        head = self.control_service.acquisition_route_sink.persist_phase(pending)
        if head.receipt_phase != "candidate_input_reentry_pending":
            raise AcquisitionActionServiceError("candidate_input_pending_head_missing")
        completed = self._complete_production_candidate_input(closure)
        if completed is None:
            raise AcquisitionRouteRecoveryRequired("candidate_reentry_recovery_required")
        self._consume_movement(completed.receipt_ref)
        return self._terminal_progress(completed)

    def _complete_production_candidate_input(
        self,
        closure: VerifiedAcquisitionRouteClosure,
    ) -> AcquisitionActionHeadRecord | None:
        """Re-enter only through the installed candidate-aware production owner."""
        from .acquisition_surface_execution import WorldBankWDIAcquisitionExecutionPort

        port = self._production_execution_port
        if (
            type(port) is not WorldBankWDIAcquisitionExecutionPort
            or self._execution_port is not port
        ):
            return None
        return port.complete_candidate_reentry(closure)

    def _complete_production_positive_admission(
        self,
        closure: VerifiedAcquisitionRouteClosure,
    ) -> AcquisitionActionHeadRecord | None:
        """Use only the actual installed production source/evaluation owner."""
        from .acquisition_surface_execution import WorldBankWDIAcquisitionExecutionPort

        port = self._production_execution_port
        if (
            type(port) is not WorldBankWDIAcquisitionExecutionPort
            or self._execution_port is not port
        ):
            return None
        return port.complete_positive_admission(closure)

    def _consume_movement(self, receipt_ref: str) -> None:
        movement_service = getattr(self, "_movement_service", None)
        if movement_service is None:
            return
        try:
            verified = self.control_service.acquisition_route_sink._read_verified_action_phase(
                receipt_ref
            )
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise AcquisitionActionServiceError("acquisition_terminal_readback_failed") from exc
        terminal = verified.receipt
        if (
            type(terminal) is AcquisitionRouteLoopReceipt
            and terminal.terminal_outcome == "inputs_pending"
        ):
            return
        movement_service.consume_terminal(supplier_receipt_ref=receipt_ref)

    @_receipt_verification_scoped
    def get_candidate_experiment_route(
        self, *, tenant_id: str, cell_id: str, run_id: str
    ) -> CandidateExperimentRouteProjection:
        """Reopen the candidate source and verified current action without granting authority."""
        if not tenant_id or not cell_id or not run_id:
            raise AcquisitionActionServiceError("acquisition_actor_scope_missing")
        loop = self._candidate_experiment_loop(
            tenant_id=tenant_id,
            cell_id=cell_id,
            run_id=run_id,
        )
        try:
            origin = loop.resolve_current_candidate_experiment(run_id=run_id)
        except AcquisitionRouteClosureError as exc:
            raise AcquisitionActionServiceError(exc.code) from exc
        projection = self._candidate_experiment_projection(origin)
        current_action = self._candidate_experiment_current_action_projection(origin)
        return projection.model_copy(update={"current_action": current_action})

    @staticmethod
    def _candidate_experiment_projection(
        origin: VerifiedCandidateExperimentOrigin,
    ) -> CandidateExperimentRouteProjection:
        """Project only the currently reopened source and policy identity."""
        scope = origin.policy_scope
        return CandidateExperimentRouteProjection(
            tenant_id=origin.tenant_id,
            cell_id=origin.cell_id,
            run_id=origin.run_id,
            route_id=origin.route_id,
            replay_pins=CandidateExperimentRouteReplayPins(
                source_job_id=origin.source_job_id,
                source_payload_ref=origin.source_payload_ref,
                request_content_hash=origin.request_content_hash,
                compiled_ref=scope.compiled_ref,
                planner_report_ref=scope.planner_report_ref,
                compiler_report_ref=scope.compiler_report_ref,
                configured_port_source_ref=scope.configured_port_source_ref,
                policy_ref=origin.policy_ref,
                candidate_digest=scope.candidate_digest,
                **(
                    {
                        "predecessor_terminal_ref": (
                            origin.candidate_terminal_history_chain[-1].terminal_ref
                        )
                    }
                    if origin.candidate_terminal_history_chain
                    else {}
                ),
            ),
            scheduler_action=origin.source_cycle.voi_decision.scheduler_action,
            scheduler_reason=origin.source_cycle.voi_decision.scheduler_reason,
        )

    def _candidate_experiment_current_action_projection(
        self, origin: VerifiedCandidateExperimentOrigin
    ) -> CandidateExperimentCurrentActionProjection:
        """Project the exact current head; a prior terminal never fills a newer phase."""
        from polisyos.runtime.http.services.control_plane_store import (
            AcquisitionActionHeadRecord,
            ControlJobRecord,
        )

        head = origin.current_action_head
        if head is None:
            return CandidateExperimentCurrentActionProjection()
        if (
            type(head) is not AcquisitionActionHeadRecord
            or (head.tenant_id, head.cell_id, head.run_id, head.source_job_id, head.route_id)
            != (
                origin.tenant_id,
                origin.cell_id,
                origin.run_id,
                origin.source_job_id,
                origin.route_id,
            )
            or head.receipt_ref != head.receipt_sha256
        ):
            raise AcquisitionActionServiceError(
                "candidate_experiment_current_action_identity_not_established"
            )

        job = self.control_service._control_store.get_job(head.job_id)
        job_state: Literal["pending", "running", "completed", "failed", "cancelled"] | None = None
        if job is not None:
            if (
                type(job) is not ControlJobRecord
                or job.job_id != head.job_id
                or job.kind != "acquisition"
                or job.run_id != origin.run_id
            ):
                raise AcquisitionActionServiceError(
                    "candidate_experiment_current_job_identity_not_established"
                )
            job_state = job.state

        terminal_history = origin.current_terminal_history
        if (
            terminal_history is not None
            and type(terminal_history) is not CandidateExperimentTerminalHistory
        ):
            raise AcquisitionActionServiceError("candidate_experiment_terminal_history_not_typed")
        current_terminal = (
            terminal_history
            if terminal_history is not None and terminal_history.head == head
            else None
        )

        receipt_kind = (
            "runtime_quality.acquisition_route_loop_receipt"
            if head.receipt_phase == "terminal"
            else "runtime_quality.acquisition_candidate_experiment_phase_receipt"
        )
        if head.receipt_manifest_profile_sha256 is None:
            raise AcquisitionActionServiceError(
                "candidate_experiment_current_receipt_profile_not_established"
            )
        try:
            selected_receipt_ref = artifacts.profile_bound_ref(
                self.control_service._artifact_store,
                artifacts.ArtifactRef(
                    artifact_id=artifacts.ArtifactID.model_validate(head.receipt_ref),
                    kind=receipt_kind,
                    media_type="application/json",
                    manifest_profile_sha256=head.receipt_manifest_profile_sha256,
                ),
            )
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise AcquisitionActionServiceError(
                "candidate_experiment_current_receipt_profile_not_established"
            ) from exc

        if current_terminal is not None and (
            type(current_terminal.terminal)
            not in {
                AcquisitionCandidateExperimentTerminalReceipt,
                AcquisitionCandidateExperimentTerminalReceiptV2,
            }
            or current_terminal.terminal_ref != selected_receipt_ref
        ):
            raise AcquisitionActionServiceError(
                "candidate_experiment_terminal_receipt_profile_mismatch"
            )
        terminal = current_terminal.terminal if current_terminal is not None else None
        blocker_reason = None if terminal is None else terminal.blocker_reason
        selected_evaluation = None if terminal is None else terminal.selected_evaluation
        if (
            current_terminal is not None
            and type(terminal) is AcquisitionCandidateExperimentTerminalReceiptV2
            and terminal.terminal_outcome == "candidate_evaluation_retained"
        ):
            selected_evaluation = self._candidate_experiment_v2_selected_evaluation_projection(
                current_terminal
            )
        if (
            current_terminal is not None
            and terminal is not None
            and type(terminal) is AcquisitionCandidateExperimentTerminalReceipt
            and terminal.terminal_outcome == "candidate_reentry_completed"
            and terminal.selected_evaluation is None
        ):
            # Physical reentry may finish without establishing an evaluation.
            # Preserve that outcome and expose the exact verified basis reasons.
            basis = current_terminal.selected_basis
            if (
                basis is None
                or basis.basis_role != "blocked"
                or basis.predicate_provenance != "not_established"
                or not basis.reason_codes
            ):
                raise AcquisitionActionServiceError(
                    "candidate_experiment_blocked_evaluation_basis_not_established"
                )
            blocker_reason = "; ".join(basis.reason_codes)
        candidate_n5_result = (
            self._candidate_experiment_n5_result_projection(current_terminal)
            if current_terminal is not None
            and terminal is not None
            and type(terminal) is AcquisitionCandidateExperimentTerminalReceipt
            and terminal.terminal_outcome == "candidate_reentry_completed"
            and terminal.selected_evaluation is None
            else None
        )
        prior_candidate_n5_result = (
            self._candidate_experiment_prior_n5_result_projection(current_terminal)
            if current_terminal is not None
            and terminal is not None
            and type(terminal) is AcquisitionCandidateExperimentTerminalReceipt
            and terminal.terminal_outcome == "candidate_blocked"
            and terminal.blocker_reason == "candidate_experiment_input_change_not_established"
            else None
        )
        return self._format_candidate_experiment_current_action(
            head=head,
            job_state=job_state,
            selected_receipt_ref=selected_receipt_ref,
            current_terminal_head=None if current_terminal is None else current_terminal.head,
            terminal_outcome=None if terminal is None else terminal.terminal_outcome,
            selected_evaluation=selected_evaluation,
            candidate_n5_result=candidate_n5_result,
            prior_candidate_n5_result=prior_candidate_n5_result,
            blocker_reason=blocker_reason,
        )

    @staticmethod
    def _candidate_experiment_v2_selected_evaluation_projection(
        history: CandidateExperimentTerminalHistory,
    ) -> AcquisitionSelectedEvaluation:
        """Project only the prior N5 selected by an owner-verified V2 reuse history."""
        from polisyos.runtime.quality.acquisition_route_loop import (
            AcquisitionCandidateExperimentTerminalReceiptV2,
        )
        from polisyos.runtime.quality.candidate_experiment_reuse import (
            _selected_predecessor_evaluation,
        )
        from polisyos.runtime.quality.candidate_experiment_reuse_occurrence import (
            CandidateExperimentReuseOccurrence,
        )

        if (
            type(history) is not CandidateExperimentTerminalHistory
            or type(history.terminal) is not AcquisitionCandidateExperimentTerminalReceiptV2
            or history.terminal.terminal_outcome != "candidate_evaluation_retained"
            or type(history.reuse_occurrence_ref) is not artifacts.ArtifactRef
            or history.terminal.reuse_occurrence_ref != history.reuse_occurrence_ref
            or history.reuse_occurrence_ref.manifest_profile_sha256 is None
            or type(history.reuse_occurrence) is not CandidateExperimentReuseOccurrence
            or history.reuse_occurrence.selection.n5_result_ref.manifest_profile_sha256 is None
        ):
            raise AcquisitionActionServiceError(
                "candidate_experiment_reuse_selected_n5_not_established"
            )
        try:
            selected = _selected_predecessor_evaluation(history).selected
        except (TypeError, ValueError) as exc:
            raise AcquisitionActionServiceError(
                "candidate_experiment_reuse_selected_n5_not_established"
            ) from exc
        if (
            type(selected) is not AcquisitionSelectedEvaluation
            or (
                selected.basis_ref is not None
                and selected.basis_ref != history.terminal.selected_basis_ref
            )
            or selected.n5_input_ref != history.reuse_occurrence.selection.n5_input_ref
            or selected.n5_execution_ref != history.reuse_occurrence.selection.n5_execution_ref
            or selected.n5_result_ref != history.reuse_occurrence.selection.n5_result_ref
        ):
            raise AcquisitionActionServiceError(
                "candidate_experiment_reuse_selected_n5_not_established"
            )
        return selected.model_copy(update={"basis_ref": history.terminal.selected_basis_ref})

    def _candidate_experiment_prior_n5_result_projection(
        self,
        current_history: CandidateExperimentTerminalHistory,
    ) -> CandidateExperimentPriorN5ResultProjection:
        """Expose the last verified N5 body only as a prior candidate observation."""
        terminal = current_history.terminal
        decision = current_history.decision
        if (
            terminal.terminal_outcome != "candidate_blocked"
            or terminal.blocker_reason != "candidate_experiment_input_change_not_established"
            or decision is None
            or decision.comparison_result != "not_established"
            or decision.predicate_provenance != "not_established"
            or "candidate_experiment_input_change_not_established" not in decision.reason_codes
        ):
            raise AcquisitionActionServiceError(
                "candidate_experiment_prior_n5_result_current_blocker_not_established"
            )

        from polisyos.runtime.quality.acquisition_evaluation_dispatch import (
            _candidate_experiment_unselected_prior,
        )

        try:
            prior_history = _candidate_experiment_unselected_prior(current_history.origin)
        except ValueError as exc:
            raise AcquisitionActionServiceError(
                "candidate_experiment_prior_n5_result_history_not_established"
            ) from exc

        history_chain = current_history.origin.candidate_terminal_history_chain
        current_scope = (
            current_history.head.tenant_id,
            current_history.head.cell_id,
            current_history.head.run_id,
            current_history.head.source_job_id,
            current_history.head.route_id,
        )
        if (
            prior_history is None
            or not any(item is prior_history for item in history_chain)
            or any(
                type(item) is not CandidateExperimentTerminalHistory
                or item.head.action_generation != generation
                or item.terminal.action_generation != generation
                or (
                    item.head.tenant_id,
                    item.head.cell_id,
                    item.head.run_id,
                    item.head.source_job_id,
                    item.head.route_id,
                )
                != current_scope
                for generation, item in enumerate(history_chain, start=1)
            )
            or tuple(item.head.action_generation for item in history_chain)
            != tuple(range(1, current_history.head.action_generation))
            or prior_history.head.action_generation >= current_history.head.action_generation
            or prior_history.terminal.candidate_action_ref is None
            or prior_history.terminal.action_generation != prior_history.head.action_generation
        ):
            raise AcquisitionActionServiceError(
                "candidate_experiment_prior_n5_result_history_not_established"
            )

        n5_result = self._candidate_experiment_n5_result_projection(
            prior_history,
            expected_latest_head=current_history.head,
        )
        if n5_result is None:
            raise AcquisitionActionServiceError(
                "candidate_experiment_prior_n5_result_not_established"
            )
        return CandidateExperimentPriorN5ResultProjection(
            prior_action_ref=prior_history.terminal.candidate_action_ref,
            prior_action_generation=prior_history.head.action_generation,
            n5_result=n5_result,
        )

    def _candidate_experiment_n5_result_projection(
        self,
        history: CandidateExperimentTerminalHistory,
        *,
        expected_latest_head: AcquisitionActionHeadRecord | None = None,
    ) -> CandidateExperimentN5ResultProjection | None:
        """Project candidate N5 numbers without establishing full configuration use."""
        latest_head = expected_latest_head or history.head
        if (
            (
                latest_head.tenant_id,
                latest_head.cell_id,
                latest_head.run_id,
                latest_head.source_job_id,
                latest_head.route_id,
            )
            != (
                history.head.tenant_id,
                history.head.cell_id,
                history.head.run_id,
                history.head.source_job_id,
                history.head.route_id,
            )
            or latest_head.action_generation < history.head.action_generation
            or latest_head.receipt_phase != "terminal"
        ):
            raise AcquisitionActionServiceError(
                "candidate_experiment_n5_result_expected_head_mismatch"
            )
        terminal = history.terminal
        reentry = history.reentry
        evaluation = history.reentry_evaluation
        basis = history.selected_basis
        if (
            terminal.terminal_outcome != "candidate_reentry_completed"
            or terminal.selected_evaluation is not None
            or terminal.candidate_reentry_ref is None
            or reentry is None
            or basis is None
            or basis.basis_role != "blocked"
            or not basis.reason_codes
            or reentry.new_cycle.simulation.status != "joint_simulated"
        ):
            return None
        if evaluation is None:
            raise AcquisitionActionServiceError(
                "candidate_experiment_n5_result_history_not_established"
            )

        selected = evaluation.selected
        execution = evaluation.execution
        if (
            selected.design_problem_ref != reentry.design_problem_basis_ref
            or reentry.design_problem_basis_ref
            != (reentry.new_cycle.design_problem_basis_ref or reentry.new_cycle.design_problem_ref)
            or selected.evaluation_job_id != reentry.action_job_id
            or selected.evaluation_run_id != reentry.run_id
            or selected.generation_run_id != reentry.continued_generation_run.run_id
            or selected.cycle_index != reentry.new_cycle.cycle_index
            or execution.job_id != reentry.action_job_id
            or execution.run_id != reentry.run_id
            or reentry.n5_result_ref is None
            or any(
                artifacts.artifact_ref_identity_key(ref)
                != artifacts.artifact_ref_identity_key(reentry.n5_result_ref)
                for ref in (selected.n5_result_ref, execution.n5_result_ref)
            )
        ):
            raise AcquisitionActionServiceError(
                "candidate_experiment_n5_result_reentry_binding_mismatch"
            )

        prepared = basis.prepared_n5_configuration
        if prepared is None:
            return None
        from polisyos.runtime.quality.n5_candidate_content import (
            CONTENT_OBSERVATION_KEY,
            read_candidate_n5_content_observation,
        )
        from polisyos.runtime.quality.n5_execution_basis import (
            _candidate_n5_experiment_observation_supported,
            read_n5_execution_implementation_witness,
        )

        try:
            if CONTENT_OBSERVATION_KEY in evaluation.result.diagnostics:
                observation = read_candidate_n5_content_observation(
                    evaluation.result, input_ref=selected.n5_input_ref
                )
                supported = observation.consumed_configuration == prepared.model_dump(mode="json")
            else:
                witness = read_n5_execution_implementation_witness(
                    evaluation.result,
                    input_ref=selected.n5_input_ref,
                )
                supported = _candidate_n5_experiment_observation_supported(witness, prepared)
        except (AttributeError, TypeError, ValueError):
            return None
        if not supported:
            return None

        try:
            physical_work = evaluation.result.physical_work_observations
        except ValueError:
            return None
        if (
            evaluation.result.diagnostics.get("physical_work_capture_status") != "observed"
            or not physical_work
        ):
            return None

        from polisyos.runtime.http.services.acquisition_n5_projection import (
            build_candidate_n5_result_body,
        )

        try:
            result_body = build_candidate_n5_result_body(
                store=self.control_service._artifact_store,
                ref=selected.n5_result_ref,
                result=evaluation.result,
                source=evaluation.source,
                execution=execution,
                tenant_id=history.origin.tenant_id,
                cell_id=history.origin.cell_id,
                authority_purpose="candidate_scenario_n5_only",
            )
        except Exception as exc:
            code = _candidate_experiment_n5_result_read_error_code(exc)
            if code is None:
                raise
            raise AcquisitionActionServiceError(code) from exc
        if artifacts.artifact_ref_identity_key(
            result_body.artifact_ref
        ) != artifacts.artifact_ref_identity_key(selected.n5_result_ref):
            raise AcquisitionActionServiceError(
                "candidate_experiment_n5_result_reentry_binding_mismatch"
            )

        try:
            source_heads = (
                self.control_service._control_store.list_acquisition_action_heads_for_source(
                    tenant_id=history.head.tenant_id,
                    cell_id=history.head.cell_id,
                    run_id=history.head.run_id,
                    source_job_id=history.head.source_job_id,
                )
            )
        except (OSError, RuntimeError) as exc:
            raise AcquisitionActionServiceError(
                "candidate_experiment_current_action_head_not_established"
            ) from exc
        if any(head.route_id != history.head.route_id for head in source_heads) or tuple(
            head.action_generation for head in source_heads
        ) != tuple(range(1, len(source_heads) + 1)):
            raise AcquisitionActionServiceError("candidate_experiment_action_history_conflict")
        latest_source_head = source_heads[-1] if source_heads else None
        if latest_source_head != latest_head:
            raise AcquisitionActionServiceError("candidate_experiment_current_action_head_changed")
        return CandidateExperimentN5ResultProjection(
            terminal_receipt_ref=history.terminal_ref,
            reentry_receipt_ref=terminal.candidate_reentry_ref,
            result_body=result_body,
            reason_codes=basis.reason_codes,
            limitations=tuple(
                dict.fromkeys(
                    (
                        *basis.limitations,
                        *reentry.limitations,
                        "controller_wide_configuration_use_not_established",
                    )
                )
            ),
        )

    @staticmethod
    def _format_candidate_experiment_current_action(
        *,
        head: AcquisitionActionHeadRecord | None,
        job_state: Literal["pending", "running", "completed", "failed", "cancelled"] | None,
        selected_receipt_ref: artifacts.ArtifactRef | None,
        current_terminal_head: AcquisitionActionHeadRecord | None,
        terminal_outcome: Literal[
            "candidate_reentry_completed", "candidate_evaluation_retained", "candidate_blocked"
        ]
        | None = None,
        selected_evaluation: AcquisitionSelectedEvaluation | None = None,
        candidate_n5_result: CandidateExperimentN5ResultProjection | None = None,
        prior_candidate_n5_result: CandidateExperimentPriorN5ResultProjection | None = None,
        blocker_reason: str | None = None,
    ) -> CandidateExperimentCurrentActionProjection:
        """Format an owner-adapted snapshot; this helper does not verify its inputs."""
        if head is None:
            return CandidateExperimentCurrentActionProjection()

        terminal_is_current = current_terminal_head == head
        status: Literal["unknown", "in_progress", "completed", "blocked"] = "unknown"
        evaluation_disposition: Literal["unknown", "new", "retained", "blocked"] = "unknown"
        if terminal_is_current:
            if terminal_outcome == "candidate_blocked":
                status = "blocked"
                evaluation_disposition = "blocked"
                selected_evaluation = None
            elif terminal_outcome in {
                "candidate_reentry_completed",
                "candidate_evaluation_retained",
            }:
                status = "completed"
                if terminal_outcome == "candidate_evaluation_retained":
                    evaluation_disposition = "retained"
                elif selected_evaluation is not None:
                    evaluation_disposition = "new"
                elif blocker_reason is not None:
                    evaluation_disposition = "blocked"
            else:
                raise AcquisitionActionServiceError(
                    "candidate_experiment_current_terminal_outcome_not_established"
                )
        elif job_state in {"pending", "running"} and head.receipt_phase != "terminal":
            status = "in_progress"

        if not terminal_is_current:
            terminal_outcome = None
            selected_evaluation = None
            candidate_n5_result = None
            prior_candidate_n5_result = None
            blocker_reason = None
        return CandidateExperimentCurrentActionProjection(
            status=status,
            action_generation=head.action_generation,
            job_id=head.job_id,
            job_state=job_state,
            coarse_phase=head.coarse_phase,
            receipt_phase=head.receipt_phase,
            recovery_state=head.recovery_state,
            selected_receipt_ref=selected_receipt_ref,
            terminal_outcome=terminal_outcome,
            evaluation_disposition=evaluation_disposition,
            selected_evaluation=selected_evaluation,
            candidate_n5_result=candidate_n5_result,
            prior_candidate_n5_result=prior_candidate_n5_result,
            blocker_reason=blocker_reason,
        )

    def _resolve_candidate_experiment_origin(
        self, *, tenant_id: str, cell_id: str, run_id: str
    ) -> VerifiedCandidateExperimentOrigin:
        """Reopen the candidate source and policy through the canonical route owner."""
        loop = self._candidate_experiment_loop(
            tenant_id=tenant_id,
            cell_id=cell_id,
            run_id=run_id,
        )
        try:
            return loop.resolve_current_candidate_experiment(run_id=run_id)
        except AcquisitionRouteClosureError as exc:
            raise AcquisitionActionServiceError(exc.code) from exc

    def _candidate_experiment_origin_for_request(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        request: CandidateExperimentRouteMutationRequest,
        require_current: bool,
        history_prefix: _CandidateExperimentHistoryPrefix | None = None,
    ) -> VerifiedCandidateExperimentOrigin:
        """Bind immutable request pins to their verified prefix and optional live head."""
        from polisyos.runtime.quality.acquisition_evaluation import _candidate_model_values_same

        if history_prefix is not None and require_current:
            raise AcquisitionActionServiceError("candidate_experiment_historical_prefix_not_permit")
        loop = self._candidate_experiment_loop(tenant_id=tenant_id, cell_id=cell_id, run_id=run_id)
        store = self.control_service._control_store
        pins = request.replay_pins
        try:
            historical_head = None
            if not require_current and pins.predecessor_terminal_ref is None:
                historical_head = store.get_acquisition_action_head(
                    tenant_id=tenant_id,
                    cell_id=cell_id,
                    run_id=run_id,
                    source_job_id=pins.source_job_id,
                    route_id=request.route_id,
                    action_generation=1,
                )
            historical_policy_ref = (
                pins.policy_ref
                if not require_current
                and (pins.predecessor_terminal_ref is not None or historical_head is not None)
                else None
            )
            predecessor_args = {
                "run_id": run_id,
                "predecessor_terminal_ref": pins.predecessor_terminal_ref,
                "historical_policy_ref": historical_policy_ref,
                "historical_action_job_id": (
                    None if historical_head is None else historical_head.job_id
                ),
            }
            if history_prefix is None:
                origin = loop.resolve_candidate_experiment_predecessor_origin(**predecessor_args)
            else:
                origin = loop._resolve_candidate_experiment_predecessor_origin(
                    **predecessor_args, history_prefix=history_prefix
                )
            if require_current and pins.predecessor_terminal_ref is not None:
                live_root = loop._resolve_candidate_experiment_source(run_id=run_id)
                historical_root = replace(
                    origin,
                    current_action_head=None,
                    current_terminal_history=None,
                    candidate_terminal_history_chain=(),
                )
                if not _candidate_model_values_same(live_root, historical_root):
                    raise AcquisitionActionServiceError(
                        "candidate_experiment_predecessor_not_current"
                    )
        except AcquisitionRouteClosureError as exc:
            raise AcquisitionActionServiceError(exc.code) from exc
        return self._reconcile_candidate_experiment_request_origin(
            tenant_id=tenant_id,
            cell_id=cell_id,
            run_id=run_id,
            request=request,
            origin=origin,
            require_current=require_current,
        )

    def _reconcile_candidate_experiment_request_origin(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        request: CandidateExperimentRouteMutationRequest,
        origin: VerifiedCandidateExperimentOrigin,
        require_current: bool,
    ) -> VerifiedCandidateExperimentOrigin:
        """Reconcile route pins and the complete source-head set for every consumer.

        An ordered historical fold may supply its own earlier owner results;
        it still performs these same request and SQL joins, never a live grant.
        """
        from polisyos.runtime.quality.acquisition_evaluation import _candidate_model_values_same

        if request.route_id != origin.route_id or not _candidate_model_values_same(
            request.replay_pins, self._candidate_experiment_projection(origin).replay_pins
        ):
            raise AcquisitionActionServiceError("candidate_experiment_route_revalidation_required")
        heads = self._candidate_experiment_source_heads(
            tenant_id=tenant_id,
            cell_id=cell_id,
            run_id=run_id,
            origin=origin,
            request=request,
        )
        generation = len(origin.candidate_terminal_history_chain) + 1
        job_id = self._candidate_experiment_job_id(origin, request)
        if require_current:
            latest = heads[-1] if heads else None
            previous = (
                origin.candidate_terminal_history_chain[-1].head
                if origin.candidate_terminal_history_chain
                else None
            )
            new_action = latest == previous
            pending_retry = (
                latest is not None
                and latest.action_generation == generation
                and latest.job_id == job_id
                and latest.receipt_phase != "terminal"
            )
            if not (new_action or pending_retry):
                raise AcquisitionActionServiceError("candidate_experiment_predecessor_not_current")
            if pending_retry:
                origin = replace(origin, current_action_head=latest)
        return origin

    def _revalidate_candidate_experiment_execute_origin(
        self,
        *,
        origin: VerifiedCandidateExperimentOrigin,
        request: CandidateExperimentRouteMutationRequest,
        expected_head: AcquisitionActionHeadRecord | None,
    ) -> VerifiedCandidateExperimentOrigin:
        """Reopen current source, selected predecessor and full heads for execute.

        The caller may carry one predecessor origin already replayed in this
        operation. This method supplies no current authority: it rechecks the
        configured root, immutable selected predecessor and exact SQL frontier.
        """
        from polisyos.runtime.quality.acquisition_evaluation import (
            _candidate_model_values_same,
        )

        from .control_plane_store import AcquisitionActionHeadRecord

        if (
            type(origin) is not VerifiedCandidateExperimentOrigin
            or origin.schema_version != "polisyos.runtime.candidate_experiment_origin.v1"
        ):
            raise AcquisitionActionServiceError("candidate_experiment_history_origin_unbound")
        if type(request) is not CandidateExperimentRouteMutationRequest:
            raise AcquisitionActionServiceError("candidate_experiment_request_untyped")
        chain = origin.candidate_terminal_history_chain
        if any(type(history) is not CandidateExperimentTerminalHistory for history in chain):
            raise AcquisitionActionServiceError("candidate_experiment_history_origin_unbound")
        if request.route_id != origin.route_id or not _candidate_model_values_same(
            request.replay_pins, self._candidate_experiment_projection(origin).replay_pins
        ):
            raise AcquisitionActionServiceError("candidate_experiment_route_revalidation_required")

        loop = self._candidate_experiment_loop(
            tenant_id=origin.tenant_id, cell_id=origin.cell_id, run_id=origin.run_id
        )
        try:
            live_root = loop._resolve_candidate_experiment_source(run_id=origin.run_id)
        except AcquisitionRouteClosureError as exc:
            raise AcquisitionActionServiceError(exc.code) from exc
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise AcquisitionActionServiceError(
                "candidate_experiment_predecessor_not_current"
            ) from exc
        historical_root = replace(
            origin,
            current_action_head=None,
            current_terminal_history=None,
            candidate_terminal_history_chain=(),
        )
        if not _candidate_model_values_same(live_root, historical_root):
            raise AcquisitionActionServiceError("candidate_experiment_predecessor_not_current")

        heads = self._candidate_experiment_source_heads(
            tenant_id=origin.tenant_id,
            cell_id=origin.cell_id,
            run_id=origin.run_id,
            origin=origin,
            request=request,
        )
        expected_prefix = tuple(history.head for history in origin.candidate_terminal_history_chain)
        if origin.current_action_head is not None and origin.current_action_head != expected_head:
            raise AcquisitionActionServiceError("candidate_experiment_predecessor_not_current")
        if expected_head is not None:
            generation = len(expected_prefix) + 1
            job_id = self._candidate_experiment_job_id(origin, request)
            if (
                type(expected_head) is not AcquisitionActionHeadRecord
                or (
                    expected_head.tenant_id,
                    expected_head.cell_id,
                    expected_head.run_id,
                    expected_head.source_job_id,
                    expected_head.route_id,
                    expected_head.action_generation,
                    expected_head.job_id,
                )
                != (
                    origin.tenant_id,
                    origin.cell_id,
                    origin.run_id,
                    origin.source_job_id,
                    origin.route_id,
                    generation,
                    job_id,
                )
                or expected_head.receipt_phase == "terminal"
            ):
                raise AcquisitionActionServiceError("candidate_experiment_predecessor_not_current")
        expected_heads = (
            (*expected_prefix, expected_head) if expected_head is not None else expected_prefix
        )
        if heads != expected_heads:
            raise AcquisitionActionServiceError("candidate_experiment_predecessor_not_current")

        store = self.control_service._control_store
        for history in chain:
            if (
                history.head.receipt_phase != "terminal"
                or history.head.receipt_ref != str(history.terminal_ref.artifact_id)
                or history.head.receipt_manifest_profile_sha256
                != history.terminal_ref.manifest_profile_sha256
            ):
                raise AcquisitionActionServiceError("candidate_experiment_predecessor_not_current")
            current_head = store.get_acquisition_action_head(
                tenant_id=origin.tenant_id,
                cell_id=origin.cell_id,
                run_id=origin.run_id,
                source_job_id=origin.source_job_id,
                route_id=origin.route_id,
                action_generation=history.head.action_generation,
            )
            if current_head != history.head:
                raise AcquisitionActionServiceError("candidate_experiment_predecessor_not_current")
            try:
                selected_receipt = loop._selected_candidate_experiment_receipt(current_head)
            except AcquisitionRouteClosureError as exc:
                raise AcquisitionActionServiceError(exc.code) from exc
            except (OSError, RuntimeError, TypeError, ValueError) as exc:
                raise AcquisitionActionServiceError(
                    "candidate_experiment_predecessor_not_current"
                ) from exc
            if not _candidate_model_values_same(selected_receipt, history.terminal):
                raise AcquisitionActionServiceError("candidate_experiment_predecessor_not_current")
        return replace(origin, current_action_head=expected_head)

    def _candidate_experiment_source_heads(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        origin: VerifiedCandidateExperimentOrigin,
        request: CandidateExperimentRouteMutationRequest,
    ) -> tuple[AcquisitionActionHeadRecord, ...]:
        """Read the complete current source-head set and reject conflicting actions.

        Historical origin reuse carries no current head-set permission. Every
        consumer queries all routes and generations for this source afresh.
        """
        heads = self.control_service._control_store.list_acquisition_action_heads_for_source(
            tenant_id=tenant_id,
            cell_id=cell_id,
            run_id=run_id,
            source_job_id=origin.source_job_id,
        )
        if any(head.route_id != origin.route_id for head in heads) or tuple(
            head.action_generation for head in heads
        ) != tuple(range(1, len(heads) + 1)):
            raise AcquisitionActionServiceError("candidate_experiment_action_history_conflict")
        generation = len(origin.candidate_terminal_history_chain) + 1
        job_id = self._candidate_experiment_job_id(origin, request)
        same_job = tuple(head for head in heads if head.job_id == job_id)
        if len(same_job) > 1 or (same_job and same_job[0].action_generation != generation):
            raise AcquisitionActionServiceError("candidate_experiment_job_identity_mismatch")
        return heads

    def _candidate_experiment_loop(
        self, *, tenant_id: str, cell_id: str, run_id: str
    ) -> AcquisitionRouteLoop:
        """Compose the candidate source reader from the existing run-bound owners."""
        if not tenant_id or not cell_id or not run_id:
            raise AcquisitionActionServiceError("acquisition_actor_scope_missing")
        return AcquisitionRouteLoop(
            control_store=self.control_service._control_store,
            artifact_store=self.control_service._artifact_store,
            event_log=self.control_service._diagnostic_event_log,
            core_source_resolver=self.control_service.resolve_completed_control_job_core_run_source,
            tenant_id=tenant_id,
            cell_id=cell_id,
            action_outcome_reader=self.control_service.acquisition_route_sink,
        )

    def _validate_candidate_experiment_request(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        request: CandidateExperimentRouteMutationRequest,
    ) -> CandidateExperimentRouteProjection:
        """Reopen optimistic pins only; this does not reserve or authorize work."""
        from polisyos.runtime.quality.acquisition_evaluation import _candidate_model_values_same

        if type(request) is not CandidateExperimentRouteMutationRequest:
            raise AcquisitionActionServiceError("candidate_experiment_request_untyped")
        projection = self.get_candidate_experiment_route(
            tenant_id=tenant_id, cell_id=cell_id, run_id=run_id
        )
        if request.route_id != projection.route_id or not _candidate_model_values_same(
            request.replay_pins, projection.replay_pins
        ):
            raise AcquisitionActionServiceError("candidate_experiment_route_revalidation_required")
        return projection

    @_receipt_verification_scoped
    def replay_candidate_experiment_authority(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        route_id: str,
        request: CandidateExperimentRouteMutationRequest,
        job_id: str,
        decision_ref: str,
        effect_handler: Callable[[OperationInvocationRecord], object],
    ) -> AgentActionAuthorityGateway:
        """Reopen candidate source and persisted PA2/DS9 evidence for a checked worker."""
        if type(request) is not CandidateExperimentRouteMutationRequest:
            raise AcquisitionActionServiceError("candidate_experiment_request_untyped")
        origin = self._candidate_experiment_origin_for_request(
            tenant_id=tenant_id,
            cell_id=cell_id,
            run_id=run_id,
            request=request,
            require_current=True,
        )
        if route_id != origin.route_id:
            raise AcquisitionActionServiceError("candidate_experiment_route_revalidation_required")
        expected_job_id = self._candidate_experiment_job_id(origin, request)
        if job_id != expected_job_id:
            raise AcquisitionActionServiceError("candidate_experiment_job_identity_mismatch")
        from polisyos.runtime.quality.acquisition_evaluation import _candidate_model_values_same

        projection = self._candidate_experiment_projection(origin)
        if not _candidate_model_values_same(request.replay_pins, projection.replay_pins):
            raise AcquisitionActionServiceError("candidate_experiment_route_revalidation_required")
        provider = self._require_candidate_experiment_authority_provider()
        return provider.for_candidate_experiment_job(
            origin=origin,
            request=request,
            job_id=job_id,
            decision_ref=decision_ref,
            effect_handler=effect_handler,
        )

    @_receipt_verification_scoped
    def load_candidate_experiment_decision_history(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        route_id: str,
        request: CandidateExperimentRouteMutationRequest,
        job_id: str,
        decision_ref: str,
        verified_origin: VerifiedCandidateExperimentOrigin | None = None,
        verified_source_inputs: tuple[ControlJobRecord, dict[str, Any], ControlOutboxRecord]
        | None = None,
    ) -> AuthenticatedAgentActionDecisionHistory:
        """Load immutable candidate PA2 history after rebuilding the exact tuple.

        The returned record proves what PA2 recorded at the original write context;
        it deliberately does not authorize current execution. A caller may carry
        the origin it just replayed together with the actual pre-read source job
        and creation rows. This call freshly reopens those selectors and selected
        parent bytes; current budget/permission/lease gates stay with the caller.
        """
        if type(request) is not CandidateExperimentRouteMutationRequest:
            raise AcquisitionActionServiceError("candidate_experiment_request_untyped")
        if verified_origin is None:
            if verified_source_inputs is not None:
                raise AcquisitionActionServiceError("candidate_experiment_history_origin_unbound")
            origin = self._candidate_experiment_origin_for_request(
                tenant_id=tenant_id,
                cell_id=cell_id,
                run_id=run_id,
                request=request,
                require_current=False,
            )
        else:
            from polisyos.runtime.http.services.control_plane_store import (
                ControlJobRecord,
                ControlOutboxRecord,
            )
            from polisyos.runtime.quality.acquisition_evaluation import (
                _candidate_model_values_same,
                _candidate_ref_same,
            )
            from polisyos.runtime.quality.acquisition_route_loop import (
                _resolve_source_cycle_problem_basis,
            )
            from polisyos.runtime.quality.acquisition_unpriced_candidate_policy import (
                _require_selected_candidate_experiment_policy_historical,
                read_candidate_unpriced_policy,
            )

            if (
                type(verified_origin) is not VerifiedCandidateExperimentOrigin
                or verified_origin.schema_version
                != "polisyos.runtime.candidate_experiment_origin.v1"
                or (verified_origin.tenant_id, verified_origin.cell_id, verified_origin.run_id)
                != (tenant_id, cell_id, run_id)
                or type(verified_source_inputs) is not tuple
                or len(verified_source_inputs) != 3
                or type(verified_source_inputs[0]) is not ControlJobRecord
                or type(verified_source_inputs[1]) is not dict
                or type(verified_source_inputs[2]) is not ControlOutboxRecord
            ):
                raise AcquisitionActionServiceError("candidate_experiment_history_origin_unbound")
            source_job, created_event, created_outbox = verified_source_inputs
            origin = verified_origin
            store = self.control_service._control_store
            current_job = store.get_job(origin.source_job_id)
            current_event = store.get_job_created_event_payload(origin.source_job_id)
            current_outbox = store.get_job_created_outbox_event(origin.source_job_id)
            if (
                current_job != source_job
                or source_job.job_id != origin.source_job_id
                or source_job.run_id != run_id
                or source_job.payload_ref != origin.source_payload_ref
                or source_job.capability_manifest_ref != origin.capability_manifest_ref
                or agent_action_content_hash(current_event)
                != agent_action_content_hash(created_event)
                or current_outbox != created_outbox
                or current_outbox is None
                or agent_action_content_hash(current_outbox.payload)
                != agent_action_content_hash(created_outbox.payload)
            ):
                raise AcquisitionActionServiceError("candidate_experiment_history_source_changed")
            self._candidate_experiment_source_heads(
                tenant_id=tenant_id,
                cell_id=cell_id,
                run_id=run_id,
                origin=origin,
                request=request,
            )
            store.historical_completed_job_execution_scope(
                job_id=source_job.job_id, expected_run_id=run_id
            )
            loop = self._candidate_experiment_loop(
                tenant_id=tenant_id, cell_id=cell_id, run_id=run_id
            )
            completed = loop._resolve_completed_nl_origin(run_id=run_id)
            if (
                completed.job != source_job
                or not _candidate_ref_same(
                    completed.selected_compiled_ref, origin.policy_scope.compiled_ref
                )
                or not any(
                    leaf.cycle_run is not None
                    and _candidate_model_values_same(leaf.cycle_run, origin.generation_run)
                    and any(
                        _candidate_model_values_same(cycle, origin.source_cycle)
                        for cycle in leaf.cycle_run.cycles
                    )
                    for leaf in completed.compiled.recursive_run.leaf_nodes
                )
                or not _candidate_model_values_same(
                    _resolve_source_cycle_problem_basis(
                        generation_run=origin.generation_run,
                        source_cycle=origin.source_cycle,
                        design_problem=completed.compiled.design_problem,
                        design_problem_ref=completed.compiled.design_problem_ref,
                    ),
                    origin.design_problem_basis,
                )
                or not _candidate_model_values_same(
                    origin.source_cycle.acquisition_routing_report, origin.planner_report
                )
                or not any(
                    _candidate_model_values_same(record, origin.planner_record)
                    for record in origin.planner_report.acquisition_records
                )
            ):
                raise AcquisitionActionServiceError("candidate_experiment_history_source_changed")
            # Reopen every selected immutable parent. Only the already-replayed
            # graph calculation is carried; profile/content corruption stays visible.
            for selected_ref in (
                origin.policy_scope.planner_report_ref,
                origin.policy_scope.compiler_report_ref,
                origin.policy_scope.configured_port_source_ref,
                origin.policy_ref,
            ):
                read_core_json_artifact(self.control_service._artifact_store, selected_ref)
            policy = read_candidate_unpriced_policy(
                store=self.control_service._artifact_store,
                event_log=self.control_service._diagnostic_event_log,
                ref=origin.policy_ref,
            )
            _require_selected_candidate_experiment_policy_historical(
                selected=origin.policy_ref,
                policy_ref=origin.policy_ref,
                policy=policy,
                closure=origin,
                scope=origin.policy_scope,
            )
            for history in origin.candidate_terminal_history_chain:
                current_head = store.get_acquisition_action_head(
                    tenant_id=tenant_id,
                    cell_id=cell_id,
                    run_id=run_id,
                    source_job_id=origin.source_job_id,
                    route_id=origin.route_id,
                    action_generation=history.head.action_generation,
                )
                if current_head != history.head or not _candidate_model_values_same(
                    loop._selected_candidate_experiment_receipt(history.head), history.terminal
                ):
                    raise AcquisitionActionServiceError(
                        "candidate_experiment_history_source_changed"
                    )
            if store.get_job(origin.source_job_id) != source_job:
                raise AcquisitionActionServiceError("candidate_experiment_history_source_changed")
        if origin.route_id != route_id:
            raise AcquisitionActionServiceError("candidate_experiment_route_revalidation_required")
        from polisyos.runtime.quality.acquisition_evaluation import _candidate_model_values_same

        if not _candidate_model_values_same(
            request.replay_pins, self._candidate_experiment_projection(origin).replay_pins
        ):
            raise AcquisitionActionServiceError("candidate_experiment_route_revalidation_required")
        expected_job_id = self._candidate_experiment_job_id(origin, request)
        if job_id != expected_job_id:
            raise AcquisitionActionServiceError("candidate_experiment_job_identity_mismatch")
        provider = self._require_candidate_experiment_authority_provider()
        return provider.load_candidate_experiment_decision_history(
            origin=origin,
            request=request,
            job_id=job_id,
            decision_ref=decision_ref,
        )

    @_receipt_verification_scoped
    def request_candidate_experiment_decision(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        route_id: str,
        request: CandidateExperimentRouteMutationRequest,
        bound_permission: BoundActionPermissionVerification,
    ) -> AcquisitionDecisionRequestResponse:
        """Persist the exact candidate-experiment PA2 decision without executing it."""
        projection = self._validate_candidate_experiment_request(
            tenant_id=tenant_id,
            cell_id=cell_id,
            run_id=run_id,
            request=request,
        )
        if route_id != projection.route_id:
            raise AcquisitionActionServiceError("candidate_experiment_route_revalidation_required")
        origin = self._candidate_experiment_origin_for_request(
            tenant_id=tenant_id,
            cell_id=cell_id,
            run_id=run_id,
            request=request,
            require_current=True,
        )
        from polisyos.runtime.quality.acquisition_evaluation import _candidate_model_values_same

        if origin.route_id != projection.route_id or not _candidate_model_values_same(
            self._candidate_experiment_projection(origin).replay_pins,
            projection.replay_pins,
        ):
            raise AcquisitionActionServiceError("candidate_experiment_source_changed")
        job_id = self._candidate_experiment_job_id(origin, request)
        operation, invocation, intent = self._candidate_experiment_action_tuple(origin, request)
        provider = self._require_candidate_experiment_authority_provider()

        def _no_effect(_invocation: OperationInvocationRecord) -> object:
            raise RuntimeError("candidate-experiment decision request cannot invoke an effect")

        gateway = provider.for_candidate_experiment_request(
            origin=origin,
            request=request,
            job_id=job_id,
            bound_permission=bound_permission,
            effect_handler=_no_effect,
        )
        with agent_action_authority_scope(gateway):
            decision = produce_agent_action_authority_decision(
                bound_permission=bound_permission,
                operation=operation,
                invocation=invocation,
                intent=intent,
            )
            persisted = gateway.persist_decision(decision)
        return AcquisitionDecisionRequestResponse(
            run_id=run_id,
            route_id=route_id,
            authority_decision_ref=str(persisted.write_result.cas_ref.artifact_id),
            outcome=(
                "decision_required" if decision.outcome == "refused" else "decision_available"
            ),
            human_decision_request=(
                decision.human_decision_request.model_dump(mode="json")
                if decision.human_decision_request is not None
                else None
            ),
        )

    @_receipt_verification_scoped
    def request_candidate_experiment_reuse_decision(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        route_id: str,
        request: CandidateExperimentReuseActionRequest,
        bound_permission: BoundActionPermissionVerification,
    ) -> AcquisitionDecisionRequestResponse:
        """Persist PA2 for one exact no-fetch reuse of a prior candidate result."""
        from polisyos.runtime.quality.candidate_experiment_reuse import (
            candidate_experiment_reuse_action_tuple,
        )

        if type(request) is not CandidateExperimentReuseActionRequest:
            raise AcquisitionActionServiceError("candidate_experiment_reuse_request_untyped")
        if request.route_id != route_id:
            raise AcquisitionActionServiceError("candidate_experiment_reuse_route_mismatch")
        selection = self._resolve_candidate_experiment_reuse_selection(
            tenant_id=tenant_id,
            cell_id=cell_id,
            run_id=run_id,
            route_id=route_id,
            request=request,
        )

        try:
            operation, invocation, intent = candidate_experiment_reuse_action_tuple(selection)
        except (TypeError, ValueError) as exc:
            code = str(exc)
            raise AcquisitionActionServiceError(
                code
                if code.startswith("candidate_experiment_reuse_")
                else "candidate_experiment_reuse_action_tuple_not_established"
            ) from exc
        provider = self._require_candidate_experiment_reuse_authority_provider()

        def _no_effect(_invocation: OperationInvocationRecord) -> object:
            raise AcquisitionActionServiceError(
                "candidate_experiment_reuse_execution_requires_worker"
            )

        try:
            gateway = provider.for_candidate_experiment_reuse_request(
                selection=selection,
                bound_permission=bound_permission,
                effect_handler=_no_effect,
            )
            with agent_action_authority_scope(gateway):
                decision = produce_agent_action_authority_decision(
                    bound_permission=bound_permission,
                    operation=operation,
                    invocation=invocation,
                    intent=intent,
                )
                persisted = gateway.persist_decision(decision)
        except AcquisitionActionServiceError:
            raise
        except AgentActionAuthorityRecordingError as exc:
            raise AcquisitionActionServiceError(exc.code) from exc
        except artifacts.ArtifactOwnershipError as exc:
            raise AcquisitionActionServiceError(
                "candidate_experiment_reuse_source_scope_refused"
            ) from exc
        except PermissionError as exc:
            raise AcquisitionActionServiceError(
                "candidate_experiment_reuse_source_scope_refused"
            ) from exc
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            code = getattr(exc, "code", None)
            raise AcquisitionActionServiceError(
                code
                if isinstance(code, str) and code.startswith("candidate_experiment_reuse_")
                else "candidate_experiment_reuse_decision_not_established"
            ) from exc

        return AcquisitionDecisionRequestResponse(
            run_id=run_id,
            route_id=route_id,
            authority_decision_ref=str(persisted.write_result.cas_ref.artifact_id),
            outcome=(
                "decision_required" if decision.outcome == "refused" else "decision_available"
            ),
            human_decision_request=(
                decision.human_decision_request.model_dump(mode="json")
                if decision.human_decision_request is not None
                else None
            ),
        )

    def _resolve_candidate_experiment_reuse_selection(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        route_id: str,
        request: CandidateExperimentReuseActionRequest,
    ) -> CandidateExperimentReuseActionSelection:
        """Resolve one current predecessor under the composed Catalog owner."""
        from polisyos.runtime.quality.candidate_experiment_reuse import (
            resolve_candidate_experiment_reuse_action_selection,
        )
        from polisyos.runtime.quality.substrate_registry import run_catalog_source_call

        try:
            selection = run_catalog_source_call(
                self.control_service.catalog_serving_source,
                lambda: resolve_candidate_experiment_reuse_action_selection(
                    control_service=self.control_service,
                    tenant_id=tenant_id,
                    cell_id=cell_id,
                    run_id=run_id,
                    request=request,
                ),
            )
        except artifacts.ArtifactOwnershipError as exc:
            raise AcquisitionActionServiceError(
                "candidate_experiment_reuse_source_scope_refused"
            ) from exc
        except PermissionError as exc:
            raise AcquisitionActionServiceError(
                "candidate_experiment_reuse_source_scope_refused"
            ) from exc
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            if isinstance(exc, AcquisitionActionServiceError):
                raise
            code = str(exc)
            raise AcquisitionActionServiceError(
                code
                if code.startswith("candidate_experiment_reuse_")
                else "candidate_experiment_reuse_selection_not_established"
            ) from exc
        if (
            type(selection) is not CandidateExperimentReuseActionSelection
            or selection.route_id != route_id
            or selection.request != request
            or (selection.tenant_id, selection.cell_id, selection.run_id)
            != (tenant_id, cell_id, run_id)
        ):
            raise AcquisitionActionServiceError(
                "candidate_experiment_reuse_selection_identity_mismatch"
            )
        return selection

    @_receipt_verification_scoped
    def execute_candidate_experiment_reuse(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        route_id: str,
        request: CandidateExperimentReuseActionExecutionRequest,
        request_id: str | None,
        principal: RuntimePrincipal | None,
    ) -> AcquisitionExecutionResponse:
        """Queue one signed, candidate-only reuse or replay its exact accepted job."""
        if (
            type(request) is not CandidateExperimentReuseActionExecutionRequest
            or type(request.request) is not CandidateExperimentReuseActionRequest
            or principal is None
            or principal.authenticated is not True
            or principal.tenant_id != tenant_id
            or principal.cell_id != cell_id
            or request.request.route_id != route_id
        ):
            raise AcquisitionActionServiceError("candidate_experiment_reuse_source_scope_refused")

        control = self.control_service
        try:
            manifest, _ = artifacts.read_core_manifest_profile(
                control._artifact_store, artifacts.ArtifactID.model_validate(request.decision_ref)
            )
            scope = manifest.same_input_closure
            if (
                manifest.kind != AGENT_ACTION_DECISION_ARTIFACT_KIND
                or manifest.media_type != "application/json"
                or manifest.artifact_schema is None
                or manifest.artifact_schema.name != "polisyos.runtime.AgentActionAuthorityDecision"
                or manifest.artifact_schema.version != AGENT_ACTION_AUTHORITY_SCHEMA_VERSION
                or scope is None
                or not scope.job_id
            ):
                raise ValueError("candidate_experiment_reuse_decision_locator_invalid")
            if (scope.tenant_id, scope.cell_id, scope.run_id) != (tenant_id, cell_id, run_id):
                raise AcquisitionActionServiceError(
                    "candidate_experiment_reuse_source_scope_refused"
                )
            decision_artifact_ref = artifacts.artifact_ref_for_manifest(manifest)
            # The decision manifest is only a job locator. The new-action path
            # checks live PA2, and the retry path authenticates the same receipt.
            job = control._control_store.get_job(scope.job_id)
            if job is None:
                try:
                    return self._enqueue_candidate_experiment_reuse(
                        tenant_id=tenant_id,
                        cell_id=cell_id,
                        run_id=run_id,
                        route_id=route_id,
                        request=request,
                        request_id=request_id,
                        principal=principal,
                        job_id=scope.job_id,
                        decision_artifact_ref=decision_artifact_ref,
                    )
                except (OSError, RuntimeError, TypeError, ValueError):
                    # Another request can win the atomic enqueue after our
                    # first read. Only an exact replay may recover that race.
                    job = control._control_store.get_job(scope.job_id)
                    if job is None:
                        raise
            return self._replay_enqueued_candidate_experiment_reuse(
                job,
                tenant_id=tenant_id,
                cell_id=cell_id,
                run_id=run_id,
                route_id=route_id,
                request=request,
                principal=principal,
                decision_artifact_ref=decision_artifact_ref,
            )
        except AcquisitionActionServiceError:
            raise
        except (artifacts.ArtifactOwnershipError, PermissionError) as exc:
            raise AcquisitionActionServiceError(
                "candidate_experiment_reuse_source_scope_refused"
            ) from exc
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            code = getattr(exc, "code", None)
            raw_code = str(code if isinstance(code, str) else exc)
            raise AcquisitionActionServiceError(
                raw_code
                if raw_code.startswith("candidate_experiment_reuse_")
                else "candidate_experiment_reuse_enqueue_not_established"
            ) from exc

    def _enqueue_candidate_experiment_reuse(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        route_id: str,
        request: CandidateExperimentReuseActionExecutionRequest,
        request_id: str | None,
        principal: RuntimePrincipal,
        job_id: str,
        decision_artifact_ref: artifacts.ArtifactRef,
    ) -> AcquisitionExecutionResponse:
        from polisyos.runtime.quality.substrate_registry import run_catalog_source_call

        selection = self._resolve_candidate_experiment_reuse_selection(
            tenant_id=tenant_id,
            cell_id=cell_id,
            run_id=run_id,
            route_id=route_id,
            request=request.request,
        )
        if selection.action_job_id != job_id:
            raise ValueError("candidate_experiment_reuse_decision_job_mismatch")
        control = self.control_service
        sink = control.acquisition_route_sink
        if not callable(getattr(sink, "prepare_experiment_reuse_phase_publication", None)):
            raise AcquisitionActionServiceError(
                "candidate_experiment_reuse_lifecycle_owner_unavailable"
            )
        loop = self._candidate_experiment_loop(tenant_id=tenant_id, cell_id=cell_id, run_id=run_id)
        origin = run_catalog_source_call(
            control.catalog_serving_source,
            lambda: loop.resolve_candidate_experiment_predecessor_origin(
                run_id=run_id,
                predecessor_terminal_ref=selection.predecessor_terminal_ref,
                expected_action_generation=selection.action_generation,
            ),
        )
        if (
            type(origin) is not VerifiedCandidateExperimentOrigin
            or len(origin.candidate_terminal_history_chain)
            != selection.predecessor_action_generation
            or origin.current_terminal_history is not origin.candidate_terminal_history_chain[-1]
            or (origin.tenant_id, origin.cell_id, origin.run_id, origin.route_id)
            != (tenant_id, cell_id, run_id, route_id)
            or origin.source_job_id != selection.source_job_id
            or origin.source_payload_ref != selection.source_payload_ref
            or origin.request_content_hash != selection.request_content_hash
            or origin.policy_scope != selection.policy_scope
            or origin.policy_ref != selection.policy_ref
            or origin.current_terminal_history.terminal_ref != selection.predecessor_terminal_ref
        ):
            raise ValueError("candidate_experiment_reuse_predecessor_changed")
        provider = self._require_candidate_experiment_reuse_execution_authority_provider()
        history = self._require_candidate_experiment_reuse_decision_subject(
            selection=selection, decision_ref=request.decision_ref, principal=principal
        )

        def _no_effect(_invocation: OperationInvocationRecord) -> object:
            raise AcquisitionActionServiceError(
                "candidate_experiment_reuse_execution_requires_worker"
            )

        gateway = provider.for_candidate_experiment_reuse_job(
            selection=selection,
            decision_ref=request.decision_ref,
            effect_handler=_no_effect,
        )
        persisted = gateway.load_persisted_decision(request.decision_ref)
        if (
            persisted.decision != history.decision
            or str(persisted.write_result.cas_ref.artifact_id) != request.decision_ref
        ):
            raise ValueError("candidate_experiment_reuse_live_authority_not_established")

        phase = AcquisitionCandidateExperimentPhaseReceipt(
            receipt_id=f"{selection.action_job_id}.candidate-experiment.requested",
            tenant_id=origin.tenant_id,
            cell_id=origin.cell_id,
            run_id=origin.run_id,
            source_job_id=origin.source_job_id,
            route_id=origin.route_id,
            action_generation=selection.action_generation,
            job_id=selection.action_job_id,
            source_payload_ref=origin.source_payload_ref,
            capability_manifest_ref=origin.capability_manifest_ref,
            request_content_hash=origin.request_content_hash,
            policy_scope=origin.policy_scope,
            policy_ref=origin.policy_ref,
            authority_decision_ref=decision_artifact_ref,
            voi_decision=origin.source_cycle.voi_decision,
            coarse_phase="requested",
            receipt_phase="requested",
            recovery_state="none",
            predecessor_receipt_ref=None,
            owner_receipt_refs=(),
            generated_at=datetime.now(UTC),
        )
        prepared = run_catalog_source_call(
            control.catalog_serving_source,
            lambda: sink.prepare_experiment_reuse_phase_publication(phase, selection),
        )
        job = control.enqueue_acquisition_job(
            job_id=selection.action_job_id,
            run_id=run_id,
            payload=self._candidate_experiment_reuse_payload(selection, request.decision_ref),
            request_id=request_id,
            principal=principal,
            prepared_acquisition_action_head=prepared,
        )
        stored_selection = self._read_enqueued_candidate_experiment_reuse_selection(
            job,
            tenant_id=tenant_id,
            cell_id=cell_id,
            run_id=run_id,
            route_id=route_id,
            request=request,
            principal=principal,
        )
        if stored_selection != selection:
            raise ValueError("candidate_experiment_reuse_job_readback_mismatch")
        return AcquisitionExecutionResponse(
            run_id=run_id,
            route_id=route_id,
            job_id=selection.action_job_id,
            authority_decision_ref=request.decision_ref,
        )

    @staticmethod
    def _candidate_experiment_reuse_payload(
        selection: CandidateExperimentReuseActionSelection, decision_ref: str
    ) -> dict[str, Any]:
        return {
            "action_kind": CANDIDATE_EXPERIMENT_REUSE_ACTION_KIND,
            "tenant_id": selection.tenant_id,
            "cell_id": selection.cell_id,
            "run_id": selection.run_id,
            "route_id": selection.route_id,
            "request": selection.request.model_dump(mode="json"),
            "decision_ref": decision_ref,
            "reuse_selection": selection.model_dump(mode="json"),
        }

    def _read_enqueued_candidate_experiment_reuse_selection(
        self,
        job: ControlJobRecord,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        route_id: str,
        request: CandidateExperimentReuseActionExecutionRequest,
        principal: RuntimePrincipal,
    ) -> CandidateExperimentReuseActionSelection:
        """Bind the immutable queue payload and admitted submitter to this request."""
        if job.kind != "acquisition" or job.run_id != run_id or job.payload_ref is None:
            raise ValueError("candidate_experiment_reuse_retry_job_mismatch")
        control = self.control_service
        scope, _ = control._control_store._reconcile_control_job_creation_envelope(job)
        if (
            scope.status != "established"
            or scope.actor_authenticated is not True
            or scope.actor_subject != principal.subject
            or job.submitted_by != principal.subject
            or (scope.tenant_id, scope.cell_id) != (tenant_id, cell_id)
            or frozenset(scope.actor_roles) != principal.roles
        ):
            raise AcquisitionActionServiceError("candidate_experiment_reuse_source_scope_refused")
        stored = control._load_payload_ref(
            job.payload_ref, kind="runtime.control_job_payload.acquisition"
        )
        payload = ControlPlaneService._job_payload_without_telemetry(stored)
        selection = CandidateExperimentReuseActionSelection.model_validate(
            payload.get("reuse_selection")
        )
        if (
            selection.action_job_id != job.job_id
            or (selection.tenant_id, selection.cell_id, selection.run_id, selection.route_id)
            != (tenant_id, cell_id, run_id, route_id)
            or selection.request != request.request
            or payload != self._candidate_experiment_reuse_payload(selection, request.decision_ref)
        ):
            raise ValueError("candidate_experiment_reuse_retry_payload_mismatch")
        return selection

    def _require_candidate_experiment_reuse_decision_subject(
        self,
        *,
        selection: CandidateExperimentReuseActionSelection,
        decision_ref: str,
        principal: RuntimePrincipal,
    ) -> AuthenticatedAgentActionDecisionHistory:
        """Verify the original PA2/DS9 decision and the actual approved subject."""
        provider = self._require_candidate_experiment_reuse_execution_authority_provider()
        history = provider.load_candidate_experiment_reuse_decision_history(
            selection=selection, decision_ref=decision_ref
        )
        if type(history) is not AuthenticatedAgentActionDecisionHistory:
            raise ValueError("candidate_experiment_reuse_decision_subject_not_established")
        permission = history.decision.permission_snapshot
        if (
            history.current_authority != "not_revalidated"
            or history.decision_ref != decision_ref
            or decision_ref != f"sha256:{history.payload_sha256}"
            or not history.durable_event_id
            or not history.signer_identity
            or history.decision.outcome != "allowed"
            or history.decision.action_kind != CANDIDATE_EXPERIMENT_REUSE_ACTION_KIND
            or permission is None
            or permission.subject != principal.subject
            or permission.tenant_id != selection.tenant_id
            or frozenset(permission.roles) != principal.roles
        ):
            raise ValueError("candidate_experiment_reuse_decision_subject_not_established")
        return history

    def _replay_enqueued_candidate_experiment_reuse(
        self,
        job: ControlJobRecord,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        route_id: str,
        request: CandidateExperimentReuseActionExecutionRequest,
        principal: RuntimePrincipal,
        decision_artifact_ref: artifacts.ArtifactRef,
    ) -> AcquisitionExecutionResponse:
        """Read an accepted request from its selected Control head without work."""
        from polisyos.runtime.quality.acquisition_evaluation import _candidate_ref_same
        from polisyos.runtime.quality.substrate_registry import run_catalog_source_call

        selection = self._read_enqueued_candidate_experiment_reuse_selection(
            job,
            tenant_id=tenant_id,
            cell_id=cell_id,
            run_id=run_id,
            route_id=route_id,
            request=request,
            principal=principal,
        )
        control = self.control_service
        store = control._control_store
        scope = {
            "tenant_id": tenant_id,
            "cell_id": cell_id,
            "run_id": run_id,
            "source_job_id": selection.source_job_id,
            "route_id": route_id,
        }
        head = store.get_acquisition_action_head(
            **scope, action_generation=selection.action_generation
        )
        if (
            head is None
            or head.job_id != job.job_id
            or head.receipt_manifest_profile_sha256 is None
            or head.receipt_phase not in {"requested", "executing", "terminal"}
        ):
            raise ValueError("candidate_experiment_reuse_retry_head_not_established")

        sink = control.acquisition_route_sink

        def verify_outcome() -> VerifiedAcquisitionActionOutcome:
            if head.receipt_phase == "terminal":
                return sink.verify_action_head(head)
            loop = self._candidate_experiment_loop(
                tenant_id=tenant_id, cell_id=cell_id, run_id=run_id
            )
            prior = loop.resolve_candidate_experiment_predecessor_origin(
                run_id=run_id,
                predecessor_terminal_ref=selection.predecessor_terminal_ref,
                expected_action_generation=selection.action_generation,
                historical_policy_ref=selection.policy_ref,
            )
            return sink._verify_action_head_with_origin(head, verified_origin=prior)

        outcome = run_catalog_source_call(control.catalog_serving_source, verify_outcome)
        if outcome.head != head or not outcome.phase_chain:
            raise ValueError("candidate_experiment_reuse_retry_head_mismatch")
        initial = outcome.phase_chain[0].receipt
        if (
            type(initial) is not AcquisitionCandidateExperimentPhaseReceipt
            or initial.receipt_phase != "requested"
            or initial.job_id != job.job_id
            or not _candidate_ref_same(initial.authority_decision_ref, decision_artifact_ref)
        ):
            raise ValueError("candidate_experiment_reuse_retry_decision_profile_mismatch")
        self._require_candidate_experiment_reuse_decision_subject(
            selection=selection, decision_ref=request.decision_ref, principal=principal
        )
        if head.receipt_phase == "terminal":
            self._candidate_experiment_reuse_terminal_progress(outcome)
        current_job = store.get_job(job.job_id)
        if (
            current_job is None
            or current_job.kind != job.kind
            or current_job.run_id != job.run_id
            or current_job.payload_ref != job.payload_ref
            or current_job.submitted_by != job.submitted_by
            or store.get_acquisition_action_head(
                **scope, action_generation=selection.action_generation
            )
            != head
        ):
            raise ValueError("candidate_experiment_reuse_retry_head_changed")
        completed = current_job.state == "completed" and head.receipt_phase == "terminal"
        if not completed and current_job.state not in {"pending", "running"}:
            raise ValueError("candidate_experiment_reuse_retry_job_state_conflict")
        return AcquisitionExecutionResponse(
            run_id=run_id,
            route_id=route_id,
            job_id=job.job_id,
            authority_decision_ref=request.decision_ref,
            status="completed" if completed else "accepted",
            receipt_phase="terminal" if completed else "requested",
        )

    @_receipt_verification_scoped
    def request_model_input_use_decision(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        request: ModelInputSuccessorActionRequest,
        bound_permission: BoundActionPermissionVerification,
    ) -> ModelInputSuccessorDecisionResponse:
        """Persist the PA2 decision for one exact, already-active model input."""
        provider = self._require_model_input_use_authority_provider()
        selection = self._resolve_model_input_use(
            tenant_id=tenant_id, cell_id=cell_id, run_id=run_id, request=request
        )
        operation, invocation, intent = model_input_successor_action_tuple(selection)
        try:
            gateway = provider.for_model_input_use_request(
                selection=selection,
                bound_permission=bound_permission,
                effect_handler=self._model_input_use_effect_requires_worker,
            )
            with agent_action_authority_scope(gateway):
                decision = produce_agent_action_authority_decision(
                    bound_permission=bound_permission,
                    operation=operation,
                    invocation=invocation,
                    intent=intent,
                )
                persisted = gateway.persist_decision(decision)
        except (AgentActionAuthorityRecordingError, ValueError) as exc:
            raise AcquisitionActionServiceError("model_input_use_decision_not_established") from exc
        return ModelInputSuccessorDecisionResponse(
            run_id=run_id,
            route_id=selection.route_id,
            job_id=selection.job_id,
            authority_decision_ref=str(persisted.write_result.cas_ref.artifact_id),
            outcome="decision_required" if decision.outcome == "refused" else "decision_available",
            human_decision_request=(
                decision.human_decision_request.model_dump(mode="json")
                if decision.human_decision_request is not None
                else None
            ),
        )

    @staticmethod
    def _model_input_use_effect_requires_worker(_invocation: OperationInvocationRecord) -> object:
        raise AcquisitionActionServiceError("model_input_use_running_lease_not_established")

    @_receipt_verification_scoped
    def execute_model_input_use(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        request: ModelInputSuccessorExecutionRequest,
        request_id: str | None,
        principal: RuntimePrincipal,
        native_step_up_expires_at: int | None = None,
    ) -> AcquisitionExecutionResponse:
        """Queue one exact PA2-approved use through the normal Control worker."""
        from polisyos.runtime.quality.generation_cycle import JointSimulationPort

        if (
            type(request) is not ModelInputSuccessorExecutionRequest
            or principal.authenticated is not True
            or principal.tenant_id != tenant_id
            or principal.cell_id != cell_id
        ):
            raise AcquisitionActionServiceError("model_input_use_source_scope_refused")
        if type(request.request) is not NativeModelInputSuccessorActionRequest and not callable(
            getattr(JointSimulationPort, "run_semantic_successor", None)
        ):
            raise AcquisitionActionServiceError("model_input_use_successor_owner_unavailable")
        selection = self._resolve_model_input_use(
            tenant_id=tenant_id, cell_id=cell_id, run_id=run_id, request=request.request
        )
        control = self.control_service
        try:
            _, decision = self._load_model_input_use_decision(
                selection,
                request.decision_ref,
                effect_handler=self._model_input_use_effect_requires_worker,
            )
            permission = decision.decision.permission_snapshot
            if (
                decision.decision.outcome != "allowed"
                or permission is None
                or permission.subject != principal.subject
                or permission.tenant_id != tenant_id
                or set(permission.roles) != principal.roles
            ):
                raise AcquisitionActionServiceError(
                    "model_input_use_live_authority_not_established"
                )
            control.verify_candidate_unpriced_budget_scope(closure=selection.origin)
            payload = {
                "action_kind": MODEL_INPUT_USE_ACTION_KIND,
                "tenant_id": tenant_id,
                "cell_id": cell_id,
                "run_id": run_id,
                "route_id": selection.route_id,
                "request": request.request.model_dump(mode="json"),
                "decision_ref": request.decision_ref,
            }
            job = control.enqueue_acquisition_job(
                job_id=selection.job_id,
                run_id=run_id,
                payload=payload,
                request_id=request_id,
                principal=principal,
                native_step_up_expires_at=native_step_up_expires_at,
            )
            self._require_model_input_use_enqueued_payload(job, payload)
        except _NativeModelInputUseStepUpExpiredError as exc:
            raise AcquisitionActionServiceError(
                "native_model_input_use_step_up_expired_before_admission"
            ) from exc
        except AcquisitionActionServiceError:
            raise
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise AcquisitionActionServiceError("model_input_use_queue_not_established") from exc
        return AcquisitionExecutionResponse(
            run_id=run_id,
            route_id=selection.route_id,
            job_id=selection.job_id,
            authority_decision_ref=request.decision_ref,
        )

    def _require_model_input_use_enqueued_payload(
        self, job: ControlJobRecord, expected_payload: dict[str, Any]
    ) -> None:
        """Reconcile a repeated enqueue with the immutable exact request."""
        from .control.job_attempt_publication import _EXECUTION_INTENT_BINDING_KEY

        if job.payload_ref is None:
            raise AcquisitionActionServiceError("model_input_use_job_payload_missing")
        persisted = self.control_service._load_payload_ref(
            job.payload_ref, kind="runtime.control_job_payload.acquisition"
        )
        actual = ControlPlaneService._job_payload_without_telemetry(persisted)
        actual.pop(_EXECUTION_INTENT_BINDING_KEY, None)
        if actual != expected_payload:
            raise AcquisitionActionServiceError("model_input_use_job_payload_conflict")

    def _handle_model_input_use_job(
        self,
        job: ControlJobRecord,
        payload: dict[str, Any],
        execution_scope: ControlJobExecutionScope,
    ) -> dict[str, Any]:
        def require_current_action() -> bool:
            replayed = self._require_model_input_use_worker(
                job, payload, execution_scope, effect_handler=effect
            )
            original = worker.selection
            current = replayed.selection
            return (
                replayed.admission.same_execution_identity(worker.admission)
                and replayed.decision.durable_event_id == worker.decision.durable_event_id
                and replayed.decision.decision == worker.decision.decision
                and current.request == original.request
                and current.catalog_source == original.catalog_source
                and current.passport_ref == original.passport_ref
                and current.observation_content_sha256 == original.observation_content_sha256
            )

        def effect(_invocation: OperationInvocationRecord) -> ModelInputUseActionCheckpoint:
            return run_model_input_use_action(
                self.control_service,
                selection=worker.selection,
                admission=worker.admission,
                decision_ref=str(worker.decision.write_result.cas_ref.artifact_id),
                currentness_resolver=require_current_action,
            )

        worker = self._require_model_input_use_worker(
            job, payload, execution_scope, effect_handler=effect
        )
        operation, invocation, intent = model_input_successor_action_tuple(worker.selection)
        completed = worker.gateway.execute_bound_effect(
            operation=operation, invocation=invocation, intent=intent, persisted=worker.decision
        )
        if type(completed) is not ModelInputUseActionCheckpoint:
            raise AcquisitionActionServiceError("model_input_use_result_not_established")
        progress = {
            **self.control_service._control_store.current_execution_job_record().progress,
            **model_input_use_terminal_progress(completed),
        }
        if completed.schema_version is None:
            return progress
        payload_ref = worker.admission.job.payload_ref
        if not isinstance(payload_ref, str) or not payload_ref:
            raise AcquisitionActionServiceError("model_input_use_job_payload_missing")
        return _ModelInputUseJobCompletion(
            progress=progress,
            selection=worker.selection,
            checkpoint=completed,
            action_payload_ref=payload_ref,
            authority_decision_ref=str(worker.decision.write_result.cas_ref.artifact_id),
            currentness_resolver=require_current_action,
        )

    @_receipt_verification_worker_scoped
    def _handle_native_model_input_use_job(
        self,
        job: ControlJobRecord,
        payload: dict[str, Any],
        execution_scope: ControlJobExecutionScope,
    ) -> NativeModelInputUseJobCompletion:
        """Run an admitted Native use under the same protected BIND operation."""

        def require_current_action() -> bool:
            replayed = self._require_model_input_use_worker(
                job, payload, execution_scope, effect_handler=effect, native_use=True
            )
            if (
                not replayed.admission.same_execution_identity(worker.admission)
                or replayed.selection != worker.selection
                or replayed.decision.durable_event_id != worker.decision.durable_event_id
                or replayed.decision.decision != worker.decision.decision
            ):
                return False
            replayed.gateway._verify_bound_effect_authorization(
                operation=operation,
                invocation=invocation,
                intent=intent,
                persisted=replayed.decision,
            )
            return True

        def effect(_invocation: OperationInvocationRecord) -> NativeModelInputUseJobCompletion:
            return run_native_model_input_use_action(
                self.control_service,
                worker=worker,
                currentness_resolver=require_current_action,
            )

        worker = self._require_model_input_use_worker(
            job, payload, execution_scope, effect_handler=effect, native_use=True
        )
        operation, invocation, intent = model_input_successor_action_tuple(worker.selection)
        completed = worker.gateway.execute_bound_effect(
            operation=operation, invocation=invocation, intent=intent, persisted=worker.decision
        )
        if type(completed) is not NativeModelInputUseJobCompletion:
            raise AcquisitionActionServiceError("native_model_input_use_result_not_established")
        return completed

    @_receipt_verification_worker_scoped
    def _handle_candidate_experiment_reuse_job(
        self,
        job: ControlJobRecord,
        payload: dict[str, Any],
        execution_scope: ControlJobExecutionScope,
    ) -> dict[str, Any]:
        """Execute one admitted no-fetch reuse or recover its exact terminal."""
        from polisyos.runtime.quality.acquisition_evaluation import _candidate_model_values_same
        from polisyos.runtime.quality.acquisition_evaluation_dispatch import (
            dispatch_candidate_experiment_reuse,
        )
        from polisyos.runtime.quality.acquisition_route_loop import (
            AcquisitionCandidateExperimentPhaseReceipt,
            AcquisitionCandidateExperimentTerminalReceiptV2,
            AcquisitionRouteLoop,
            VerifiedCandidateExperimentOrigin,
        )
        from polisyos.runtime.quality.acquisition_world_growth import (
            AcquisitionWorldGrowthBridge,
        )
        from polisyos.runtime.quality.candidate_experiment_reuse import (
            CandidateExperimentReuseActionSelection,
            candidate_experiment_reuse_action_tuple,
        )
        from polisyos.runtime.quality.substrate_registry import run_catalog_source_call

        if (
            job.kind != "acquisition"
            or job.state != "running"
            or job.run_id is None
            or execution_scope.status != "established"
            or execution_scope.actor_authenticated is not True
            or not execution_scope.actor_subject
            or not execution_scope.tenant_id
            or not execution_scope.cell_id
        ):
            raise AcquisitionActionServiceError(
                "candidate_experiment_reuse_running_lease_not_established"
            )
        control = self.control_service
        tenant_id, cell_id, run_id = (
            execution_scope.tenant_id,
            execution_scope.cell_id,
            job.run_id,
        )
        from .control.job_attempt_publication import _EXECUTION_INTENT_BINDING_KEY

        try:
            payload = ControlPlaneService._job_payload_without_telemetry(payload)
            request = CandidateExperimentReuseActionRequest.model_validate(payload.get("request"))
            selection = CandidateExperimentReuseActionSelection.model_validate(
                payload.get("reuse_selection")
            )
        except (TypeError, ValueError) as exc:
            raise AcquisitionActionServiceError(
                "candidate_experiment_reuse_job_payload_invalid"
            ) from exc
        allowed_payload_keys = {
            "action_kind",
            "job_id",
            "tenant_id",
            "cell_id",
            "run_id",
            "route_id",
            "request",
            "decision_ref",
            "reuse_selection",
            _EXECUTION_INTENT_BINDING_KEY,
        }
        decision_ref = payload.get("decision_ref")
        if (
            set(payload) - allowed_payload_keys
            or payload.get("action_kind") != CANDIDATE_EXPERIMENT_REUSE_ACTION_KIND
            or payload.get("job_id") != job.job_id
            or payload.get("tenant_id") != tenant_id
            or payload.get("cell_id") != cell_id
            or payload.get("run_id") != run_id
            or job.submitted_by != execution_scope.actor_subject
            or payload.get("route_id") != request.route_id
            or not isinstance(decision_ref, str)
            or not decision_ref.startswith("sha256:")
            or request != selection.request
            or selection.action_job_id != job.job_id
            or selection.route_id != payload.get("route_id")
            or (selection.tenant_id, selection.cell_id, selection.run_id)
            != (tenant_id, cell_id, run_id)
        ):
            raise AcquisitionActionServiceError(
                "candidate_experiment_reuse_job_payload_scope_mismatch"
            )
        store = control._control_store
        admission = store.current_execution_job_admission()
        if (
            not admission.matches_job_record(job)
            or admission.job.state != "running"
            or admission.scope != execution_scope
        ):
            raise AcquisitionActionServiceError("candidate_experiment_reuse_running_lease_changed")
        loop = AcquisitionRouteLoop(
            control_store=store,
            artifact_store=control._artifact_store,
            event_log=control._diagnostic_event_log,
            core_source_resolver=control.resolve_completed_control_job_core_run_source,
            tenant_id=tenant_id,
            cell_id=cell_id,
            action_outcome_reader=control.acquisition_route_sink,
        )
        sink = control.acquisition_route_sink
        try:
            origin = run_catalog_source_call(
                control.catalog_serving_source,
                lambda: loop.resolve_candidate_experiment_predecessor_origin(
                    run_id=run_id,
                    predecessor_terminal_ref=selection.predecessor_terminal_ref,
                    expected_action_generation=selection.action_generation,
                ),
            )
            if (
                type(origin) is not VerifiedCandidateExperimentOrigin
                or len(origin.candidate_terminal_history_chain)
                != selection.predecessor_action_generation
                or origin.current_terminal_history
                is not origin.candidate_terminal_history_chain[-1]
                or origin.current_terminal_history.terminal_ref
                != selection.predecessor_terminal_ref
                or origin.route_id != selection.route_id
                or origin.source_job_id != selection.source_job_id
                or origin.source_payload_ref != selection.source_payload_ref
                or origin.request_content_hash != selection.request_content_hash
                or origin.policy_scope != selection.policy_scope
                or origin.policy_ref != selection.policy_ref
            ):
                raise ValueError("candidate_experiment_reuse_predecessor_changed")
            decision_artifact_ref = artifacts.profile_bound_ref(
                control._artifact_store,
                artifacts.ArtifactRef(
                    artifact_id=artifacts.ArtifactID.model_validate(decision_ref),
                    kind="runtime_quality.agent_action_authority_decision",
                    media_type="application/json",
                ),
            )
            seed = AcquisitionCandidateExperimentPhaseReceipt(
                receipt_id=f"{job.job_id}.candidate-experiment.requested",
                tenant_id=origin.tenant_id,
                cell_id=origin.cell_id,
                run_id=origin.run_id,
                source_job_id=origin.source_job_id,
                route_id=origin.route_id,
                action_generation=selection.action_generation,
                job_id=job.job_id,
                source_payload_ref=origin.source_payload_ref,
                capability_manifest_ref=origin.capability_manifest_ref,
                request_content_hash=origin.request_content_hash,
                policy_scope=origin.policy_scope,
                policy_ref=origin.policy_ref,
                authority_decision_ref=decision_artifact_ref,
                voi_decision=origin.source_cycle.voi_decision,
                coarse_phase="requested",
                receipt_phase="requested",
                recovery_state="none",
                predecessor_receipt_ref=None,
                owner_receipt_refs=(),
                generated_at=datetime.now(UTC),
            )
            current_head = sink.get_head(seed)
            if (
                current_head is None
                or current_head.job_id != job.job_id
                or current_head.action_generation != selection.action_generation
            ):
                raise AcquisitionRouteRecoveryRequired(
                    "candidate_experiment_reuse_action_head_missing"
                )
            outcome = run_catalog_source_call(
                control.catalog_serving_source,
                lambda: sink.verify_action_head(current_head),
            )
        except AcquisitionRouteRecoveryRequired:
            raise
        except (artifacts.ArtifactOwnershipError, PermissionError) as exc:
            raise AcquisitionActionServiceError(
                "candidate_experiment_reuse_source_scope_refused"
            ) from exc
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise AcquisitionRouteRecoveryRequired(
                "candidate_experiment_reuse_action_history_not_current"
            ) from exc

        if type(outcome.latest_receipt) is AcquisitionCandidateExperimentTerminalReceiptV2:
            return self._candidate_experiment_reuse_terminal_progress(outcome)
        if (
            outcome.head != current_head
            or outcome.head.job_id != job.job_id
            or outcome.head.action_generation != selection.action_generation
            or not outcome.phase_chain
        ):
            raise AcquisitionRouteRecoveryRequired("candidate_experiment_reuse_action_head_changed")
        latest = outcome.phase_chain[-1]
        phase = latest.receipt
        if (
            type(phase) is not AcquisitionCandidateExperimentPhaseReceipt
            or phase.receipt_phase not in {"requested", "executing"}
            or phase.job_id != job.job_id
            or phase.action_generation != selection.action_generation
        ):
            raise AcquisitionRouteRecoveryRequired(
                "candidate_experiment_reuse_phase_not_recoverable"
            )
        try:
            context = sink._candidate_experiment_reuse_context_from_job(
                phase, verified_origin=origin
            )
            if context is None:
                raise ValueError("candidate_experiment_reuse_job_context_missing")
            action_service, selected, selected_decision_ref, selected_origin, payload_ref = context
            if (
                action_service is not self
                or not _candidate_model_values_same(selected, selection)
                or selected_decision_ref != decision_ref
                or not _candidate_model_values_same(selected_origin, origin)
            ):
                raise ValueError("candidate_experiment_reuse_job_context_changed")
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise AcquisitionRouteRecoveryRequired(
                "candidate_experiment_reuse_job_context_not_established"
            ) from exc

        provider = self._require_candidate_experiment_reuse_execution_authority_provider()
        port = self._require_candidate_experiment_execution_port()
        bridge = getattr(port, "_world_growth_bridge", None)
        if type(bridge) is not AcquisitionWorldGrowthBridge:
            raise AcquisitionActionServiceError(
                "candidate_experiment_reuse_execution_owner_missing"
            )
        try:
            history = provider.load_candidate_experiment_reuse_decision_history(
                selection=selection, decision_ref=decision_ref
            )
            operation, invocation, intent = candidate_experiment_reuse_action_tuple(selection)

            def _no_effect(_invocation: OperationInvocationRecord) -> object:
                raise RuntimeError("candidate-experiment reuse readiness cannot invoke an effect")

            readiness_gateway = provider.for_candidate_experiment_reuse_job(
                selection=selection,
                decision_ref=decision_ref,
                effect_handler=_no_effect,
            )
            readiness = readiness_gateway.load_persisted_decision(decision_ref)
            permission = history.decision.permission_snapshot
            if (
                history.current_authority != "not_revalidated"
                or history.decision_ref != decision_ref
                or decision_ref != f"sha256:{history.payload_sha256}"
                or not history.durable_event_id
                or not history.signer_identity
                or history.decision.outcome != "allowed"
                or permission is None
                or permission.subject != execution_scope.actor_subject
                or permission.subject != job.submitted_by
                or permission.tenant_id != tenant_id
                or tuple(sorted(permission.roles)) != execution_scope.actor_roles
                or readiness.decision != history.decision
                or str(readiness.write_result.cas_ref.artifact_id) != decision_ref
                or not store.current_execution_job_admission().same_execution_identity(admission)
            ):
                raise ValueError("candidate_experiment_reuse_live_authority_not_established")

            if phase.receipt_phase == "requested":
                executing = phase.model_copy(
                    update={
                        "receipt_id": f"{job.job_id}.candidate-experiment.executing",
                        "coarse_phase": "executing",
                        "receipt_phase": "executing",
                        "recovery_state": "none",
                        "predecessor_receipt_ref": latest.receipt_ref,
                        "generated_at": datetime.now(UTC),
                    }
                )
                executing_head = sink.persist_experiment_phase(executing)
                if executing_head.receipt_phase != "executing":
                    raise AcquisitionRouteRecoveryRequired(
                        "candidate_experiment_reuse_executing_head_not_established"
                    )
            else:
                executing = phase
                executing_head = outcome.head
            if (
                executing_head.receipt_phase != "executing"
                or executing_head.job_id != job.job_id
                or executing_head.action_generation != selection.action_generation
                or executing_head.receipt_manifest_profile_sha256 is None
            ):
                raise AcquisitionRouteRecoveryRequired(
                    "candidate_experiment_reuse_executing_head_not_established"
                )
            executing_phase_ref = artifacts.ArtifactRef(
                artifact_id=artifacts.ArtifactID.model_validate(executing_head.receipt_ref),
                kind="runtime_quality.acquisition_candidate_experiment_phase_receipt",
                media_type="application/json",
                manifest_profile_sha256=executing_head.receipt_manifest_profile_sha256,
            )

            def _effect(supplied: OperationInvocationRecord) -> object:
                if not _candidate_model_values_same(supplied, invocation):
                    raise ValueError("candidate_experiment_reuse_invocation_changed")
                return dispatch_candidate_experiment_reuse(
                    bridge=bridge,
                    selection=selection,
                    executing_phase=executing,
                    executing_phase_ref=executing_phase_ref,
                    control_payload_ref=payload_ref,
                    pa2_decision_ref=executing.authority_decision_ref,
                )

            gateway = provider.for_candidate_experiment_reuse_job(
                selection=selection,
                decision_ref=decision_ref,
                effect_handler=_effect,
            )
            persisted = gateway.load_persisted_decision(decision_ref)
            if (
                persisted.decision != readiness.decision
                or str(persisted.write_result.cas_ref.artifact_id) != decision_ref
                or not store.current_execution_job_admission().same_execution_identity(admission)
            ):
                raise ValueError("candidate_experiment_reuse_live_authority_changed")
            terminal = gateway.execute_bound_effect(
                operation=operation,
                invocation=invocation,
                intent=intent,
                persisted=persisted,
            )
            if (
                type(terminal) is not AcquisitionCandidateExperimentTerminalReceiptV2
                or terminal.job_id != job.job_id
                or terminal.action_generation != selection.action_generation
                or terminal.predecessor_receipt_ref != str(executing_phase_ref.artifact_id)
            ):
                raise AcquisitionRouteRecoveryRequired(
                    "candidate_experiment_reuse_terminal_not_established"
                )
            terminal_head = sink.get_head(terminal)
            if terminal_head is None or terminal_head.receipt_phase != "terminal":
                raise AcquisitionRouteRecoveryRequired(
                    "candidate_experiment_reuse_terminal_readback_missing"
                )
            final = run_catalog_source_call(
                control.catalog_serving_source,
                lambda: sink.verify_action_head(terminal_head),
            )
        except AcquisitionActionServiceError:
            raise
        except AcquisitionRouteRecoveryRequired:
            raise
        except artifacts.ArtifactOwnershipError as exc:
            raise AcquisitionActionServiceError(
                "candidate_experiment_reuse_source_scope_refused"
            ) from exc
        except (ImportError, OSError, RuntimeError, TypeError, ValueError) as exc:
            raise AcquisitionRouteRecoveryRequired(
                "candidate_experiment_reuse_recovery_required"
            ) from exc
        return self._candidate_experiment_reuse_terminal_progress(final)

    @staticmethod
    def _candidate_experiment_reuse_terminal_progress(outcome: object) -> dict[str, Any]:
        """Project only a fully replayed reuse V2 terminal to generic job completion."""
        from polisyos.runtime.http.services.control.run_lifecycle import (
            VerifiedAcquisitionActionOutcome,
        )
        from polisyos.runtime.quality.acquisition_evaluation import (
            CandidateExperimentTerminalHistory,
        )
        from polisyos.runtime.quality.acquisition_route_loop import (
            AcquisitionCandidateExperimentTerminalReceiptV2,
        )

        if (
            type(outcome) is not VerifiedAcquisitionActionOutcome
            or type(outcome.latest_receipt) is not AcquisitionCandidateExperimentTerminalReceiptV2
            or type(outcome.candidate_experiment_terminal_history)
            is not CandidateExperimentTerminalHistory
            or outcome.candidate_experiment_terminal_history.head != outcome.head
            or outcome.candidate_experiment_terminal_history.terminal != outcome.latest_receipt
            or str(outcome.candidate_experiment_terminal_history.terminal_ref.artifact_id)
            != outcome.head.receipt_ref
            or outcome.head.job_id != outcome.latest_receipt.job_id
            or outcome.head.receipt_phase != "terminal"
        ):
            raise AcquisitionRouteRecoveryRequired(
                "candidate_experiment_reuse_terminal_not_verified"
            )
        return {
            "state": "completed",
            "phase": "candidate_experiment_reuse",
            "receipt_phase": "terminal",
            "terminal_outcome": outcome.latest_receipt.terminal_outcome,
            "terminal_receipt_ref": outcome.head.receipt_ref,
        }

    def _resolve_model_input_use(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        request: ModelInputSuccessorActionRequest,
    ) -> SelectedModelInputSuccessorAction:
        try:
            if type(request) is NativeModelInputSuccessorActionRequest:
                return self._preflight_native_model_input_use(
                    tenant_id=tenant_id, cell_id=cell_id, run_id=run_id, request=request
                )
            return resolve_model_input_successor_action(
                self.control_service,
                tenant_id=tenant_id,
                cell_id=cell_id,
                run_id=run_id,
                request=request,
            )
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            try:
                artifacts.raise_artifact_read_access_error(exc)
            except artifacts.ArtifactOwnershipError as denied:
                raise AcquisitionActionServiceError(
                    "model_input_use_source_scope_refused"
                ) from denied
            code = getattr(exc, "code", None)
            raise AcquisitionActionServiceError(
                code if isinstance(code, str) else "model_input_use_source_not_established"
            ) from exc

    def _preflight_native_model_input_use(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        request: NativeModelInputSuccessorActionRequest,
    ) -> SelectedNativeModelInputSuccessorAction:
        from polisyos.runtime.quality.generation_cycle import GenerationCycleController
        from polisyos.runtime.quality.generic_simulation_admission import (
            GenericCycleSimulationAdmissionOwner,
        )
        from polisyos.runtime.quality.native_generic_context import (
            preflight_native_model_input_use_source_selection,
        )
        from polisyos.runtime.quality.substrate_registry import run_catalog_source_call
        from polisyos.scientist.orchestration.engine import BudgetMiddleware

        control = self.control_service
        owner = control._generic_cycle_simulation_admission_owner
        if (
            type(owner) is not GenericCycleSimulationAdmissionOwner
            or owner._native_world_action_owner is not control
            or type(control._llm_producer_settlement_store) is not BudgetMiddleware
            or not callable(
                getattr(GenerationCycleController, "_run_retained_native_model_input_use_n5", None)
            )
        ):
            raise AcquisitionActionServiceError("native_model_input_use_execution_owner_missing")
        catalog_source = control.catalog_serving_source
        selection, source = run_catalog_source_call(
            catalog_source,
            preflight_native_model_input_use_source_selection,
            owner,
            tenant_id=tenant_id,
            cell_id=cell_id,
            run_id=run_id,
            request=request,
        )
        if selection.catalog_source is not catalog_source:
            raise AcquisitionActionServiceError("generic_native_model_input_use_current_b_changed")
        require_native_model_input_use_standard_profile(source, selection=selection)
        return selection

    def _require_model_input_use_authority_provider(self) -> ProductionAcquisitionAuthorityProvider:
        from .acquisition_authority_provider import ProductionAcquisitionAuthorityProvider

        provider = self._require_authority_provider()
        if type(provider) is not ProductionAcquisitionAuthorityProvider:
            raise AcquisitionActionServiceError("model_input_use_authority_producer_missing")
        return provider

    def _resolve_native_model_input_use(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        request: NativeModelInputSuccessorActionRequest,
    ) -> SelectedNativeModelInputSuccessorAction:
        from polisyos.runtime.quality.substrate_registry import run_catalog_source_call

        from .acquisition_surface_execution import WorldBankWDIAcquisitionExecutionPort

        port = self._production_execution_port
        if (
            type(port) is not WorldBankWDIAcquisitionExecutionPort
            or self._execution_port is not port
        ):
            raise AcquisitionActionServiceError("native_model_input_use_execution_owner_missing")
        control = self.control_service
        try:
            return run_catalog_source_call(
                control.catalog_serving_source,
                lambda: resolve_native_model_input_successor_action(
                    control,
                    bridge=port._world_growth_bridge,
                    tenant_id=tenant_id,
                    cell_id=cell_id,
                    run_id=run_id,
                    request=request,
                ),
            )
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            try:
                artifacts.raise_artifact_read_access_error(exc)
            except artifacts.ArtifactOwnershipError as denied:
                raise AcquisitionActionServiceError(
                    "model_input_use_source_scope_refused"
                ) from denied
            code = getattr(exc, "code", None)
            raise AcquisitionActionServiceError(
                code if isinstance(code, str) else "native_model_input_use_source_not_established"
            ) from exc

    def require_model_input_use_decision_history(
        self,
        *,
        identity: ModelInputSuccessorIdentity,
        decision_ref: str,
        execution_scope: ControlJobExecutionScope,
    ) -> None:
        """Bind an original signed approval to the completed job's creation actor."""
        provider = self._require_model_input_use_authority_provider()
        try:
            history = provider.load_model_input_use_decision_history(
                identity=identity, decision_ref=decision_ref
            )
        except AgentActionAuthorityRecordingError as exc:
            raise AcquisitionActionServiceError(
                "model_input_use_history_approval_not_established"
            ) from exc
        permission = history.decision.permission_snapshot
        if (
            execution_scope.status != "established"
            or execution_scope.actor_authenticated is not True
            or not execution_scope.actor_subject
            or (execution_scope.tenant_id, execution_scope.cell_id)
            != (identity.tenant_id, identity.cell_id)
            or permission is None
            or permission.tenant_id != identity.tenant_id
            or permission.subject != execution_scope.actor_subject
            or tuple(sorted(permission.roles)) != execution_scope.actor_roles
        ):
            raise AcquisitionActionServiceError("model_input_use_history_actor_mismatch")

    def _load_model_input_use_decision(
        self,
        selection: SelectedModelInputSuccessorAction,
        decision_ref: str,
        *,
        effect_handler: Callable[[OperationInvocationRecord], object],
    ) -> tuple[AgentActionAuthorityGateway, PersistedAgentActionDecision]:
        provider = self._require_model_input_use_authority_provider()
        try:
            gateway = provider.for_model_input_use_job(
                selection=selection, decision_ref=decision_ref, effect_handler=effect_handler
            )
            return gateway, gateway.load_persisted_decision(decision_ref)
        except (AgentActionAuthorityRecordingError, ValueError) as exc:
            raise AcquisitionActionServiceError(
                "model_input_use_live_authority_not_established"
            ) from exc

    def _require_model_input_use_worker(
        self,
        job: ControlJobRecord,
        payload: dict[str, Any],
        execution_scope: ControlJobExecutionScope,
        *,
        effect_handler: Callable[[OperationInvocationRecord], object],
        native_use: bool = False,
    ) -> VerifiedModelInputUseWorker:
        """Reopen the current exact job envelope, activation, and PA2 allow."""
        from .control.job_attempt_publication import _EXECUTION_INTENT_BINDING_KEY

        store = self.control_service._control_store
        admission = store.current_execution_job_admission()
        if (
            job.kind != "acquisition"
            or job.state != "running"
            or job.run_id is None
            or not admission.matches_job_record(job)
            or execution_scope != admission.scope
            or execution_scope.status != "established"
            or execution_scope.actor_authenticated is not True
            or not execution_scope.actor_subject
            or not execution_scope.tenant_id
            or not execution_scope.cell_id
        ):
            raise AcquisitionActionServiceError("model_input_use_running_lease_not_established")
        try:
            if native_use:
                if job.payload_ref is None:
                    raise ValueError("native model input use requires its exact leased payload")
                persisted_payload = self.control_service._load_payload_ref(
                    job.payload_ref, kind="runtime.control_job_payload.acquisition"
                )
                if (
                    persisted_payload.get("job_id", job.job_id) != job.job_id
                    or {**persisted_payload, "job_id": job.job_id} != payload
                ):
                    raise ValueError("native model input use requires its exact leased payload")
            payload = ControlPlaneService._job_payload_without_telemetry(payload)
            request_model = (
                NativeModelInputSuccessorActionRequest
                if native_use
                else ModelInputSuccessorActionRequest
            )
            request = request_model.model_validate(payload.get("request"))
            if type(request) is not request_model:
                raise ValueError("model input use request type differs from worker mode")
        except (TypeError, ValueError) as exc:
            raise AcquisitionActionServiceError(
                "native_model_input_use_job_payload_invalid"
                if native_use
                else "model_input_use_job_payload_invalid"
            ) from exc
        decision_ref = payload.get("decision_ref")
        if (
            set(payload)
            - {
                "action_kind",
                "job_id",
                "tenant_id",
                "cell_id",
                "run_id",
                "route_id",
                "request",
                "decision_ref",
                _EXECUTION_INTENT_BINDING_KEY,
            }
            or payload.get("action_kind") != MODEL_INPUT_USE_ACTION_KIND
            or payload.get("job_id") != job.job_id
            or payload.get("tenant_id") != execution_scope.tenant_id
            or payload.get("cell_id") != execution_scope.cell_id
            or payload.get("run_id") != job.run_id
            or not isinstance(decision_ref, str)
        ):
            raise AcquisitionActionServiceError("model_input_use_job_payload_scope_mismatch")
        selection: SelectedModelInputSuccessorAction
        if type(request) is NativeModelInputSuccessorActionRequest:
            selection = self._resolve_native_model_input_use(
                tenant_id=execution_scope.tenant_id,
                cell_id=execution_scope.cell_id,
                run_id=job.run_id,
                request=request,
            )
        else:
            selection = self._resolve_model_input_use(
                tenant_id=execution_scope.tenant_id,
                cell_id=execution_scope.cell_id,
                run_id=job.run_id,
                request=request,
            )
        if selection.job_id != job.job_id or selection.route_id != payload.get("route_id"):
            raise AcquisitionActionServiceError("model_input_use_job_identity_mismatch")
        gateway, decision = self._load_model_input_use_decision(
            selection, decision_ref, effect_handler=effect_handler
        )
        permission = decision.decision.permission_snapshot
        if (
            decision.decision.outcome != "allowed"
            or permission is None
            or permission.subject != execution_scope.actor_subject
            or permission.tenant_id != execution_scope.tenant_id
            or tuple(sorted(permission.roles)) != execution_scope.actor_roles
            or not store.current_execution_job_admission().same_execution_identity(admission)
        ):
            raise AcquisitionActionServiceError("model_input_use_worker_authority_scope_mismatch")
        return VerifiedModelInputUseWorker(
            selection=selection, admission=admission, gateway=gateway, decision=decision
        )

    @_receipt_verification_scoped
    def settle_candidate_experiment_terminal_custody(
        self,
        *,
        request: CandidateExperimentTerminalCustodyRequest
        | CandidateExperimentReentryCustodyRequest,
        principal: RuntimePrincipal,
        bound_permission: BoundActionPermissionVerification,
        step_up: StepUpAssertionVerification,
        authorize_effect: Callable[[], int],
    ) -> CandidateExperimentTerminalCustodyResponse:
        """Select an already verified candidate terminal under one live request."""
        from polisyos.runtime.http.authorization import BoundActionPermissionVerification
        from polisyos.runtime.http.services.acquisition_admission_bundle import (
            require_candidate_experiment_terminal_custody_bound_permission,
        )
        from polisyos.runtime.http.step_up import StepUpAssertionVerification, StepUpClass
        from polisyos.runtime.quality.acquisition_evaluation_dispatch import (
            prepare_candidate_experiment_terminal_custody,
        )
        from polisyos.runtime.quality.substrate_registry import run_catalog_source_call

        refused = "candidate_experiment_terminal_custody_scope_refused"
        if (
            principal.authenticated is not True
            or not principal.cell_id
            or type(bound_permission) is not BoundActionPermissionVerification
            or type(step_up) is not StepUpAssertionVerification
        ):
            raise AcquisitionActionServiceError(refused)
        try:
            resource_digest = require_candidate_experiment_terminal_custody_bound_permission(
                bound_permission, request
            )
        except (TypeError, ValueError) as exc:
            raise AcquisitionActionServiceError(refused) from exc
        proof = bound_permission.verification
        if (
            proof.subject != principal.subject
            or proof.tenant_id != principal.tenant_id
            or frozenset(proof.roles) != principal.roles
            or step_up.context.subject != principal.subject
            or step_up.context.tenant_id != principal.tenant_id
            or step_up.context.resource_digest != resource_digest
            or step_up.context.step_up_class is not StepUpClass.ACQUISITION_APPROVAL
        ):
            raise AcquisitionActionServiceError(refused)

        control = self.control_service
        store = control._control_store
        job = store.get_job(request.job_id)
        if (
            job is None
            or job.job_id != request.job_id
            or job.kind != "acquisition"
            or job.run_id != request.run_id
            or not job.payload_ref
            or job.submitted_by != principal.subject
        ):
            raise AcquisitionActionServiceError(refused)
        try:
            scope, _ = store._reconcile_control_job_creation_envelope(job)
        except (RuntimeError, TypeError, ValueError) as exc:
            raise AcquisitionActionServiceError(refused) from exc
        if (
            scope.status != "established"
            or not scope.actor_authenticated
            or (scope.actor_subject, scope.tenant_id, scope.cell_id)
            != (principal.subject, principal.tenant_id, principal.cell_id)
        ):
            raise AcquisitionActionServiceError(refused)
        if job.state != "failed" or job.attempt != request.failed_attempt:
            raise AcquisitionActionServiceError(
                "candidate_experiment_terminal_custody_failed_attempt_changed"
            )
        try:
            payload = control._load_payload_ref(
                job.payload_ref, kind="runtime.control_job_payload.acquisition"
            )
            payload = ControlPlaneService._job_payload_without_telemetry(payload)
            original = CandidateExperimentRouteMutationRequest.model_validate(
                payload.get("request")
            )
            if (
                payload.get("action_kind") != CANDIDATE_EXPERIMENT_ACTION_KIND
                or payload.get("tenant_id") != principal.tenant_id
                or payload.get("cell_id") != principal.cell_id
                or payload.get("run_id") != request.run_id
                or payload.get("route_id") != request.route_id
                or original.route_id != request.route_id
            ):
                raise ValueError(refused)
            heads = store.list_acquisition_action_heads(
                tenant_id=principal.tenant_id,
                cell_id=principal.cell_id,
                run_id=request.run_id,
                source_job_id=original.replay_pins.source_job_id,
                route_id=request.route_id,
            )
            head = heads[-1] if heads else None
            if (
                head is None
                or head.job_id != job.job_id
                or head.receipt_phase != "candidate_input_reentry_pending"
                or self._candidate_experiment_phase_head_ref(head) != request.pending_head_ref
            ):
                raise ValueError("candidate_experiment_terminal_custody_predecessor_changed")
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise AcquisitionActionServiceError(
                "candidate_experiment_terminal_custody_predecessor_not_established"
            ) from exc
        if isinstance(request, CandidateExperimentReentryCustodyRequest):
            return self._settle_candidate_experiment_reentry_custody(
                request=request,
                job=job,
                head=head,
                principal=principal,
                resource_digest=resource_digest,
                step_up=step_up,
                authorize_effect=authorize_effect,
            )
        try:
            frontier_cas, event_id, terminal = run_catalog_source_call(
                control.catalog_serving_source,
                prepare_candidate_experiment_terminal_custody,
                control_service=control,
                head=head,
                terminal_ref=request.terminal_ref,
            )
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise AcquisitionActionServiceError(
                "candidate_experiment_terminal_custody_history_not_established"
            ) from exc

        # The historical verifier supplies evidence only. The request must
        # still own the exact permission and consumed Step-Up at the effect.
        authority_expires_at = min(authorize_effect(), step_up.expires_at)
        assertion_sha256 = hashlib.sha256(step_up.assertion_id.encode("utf-8")).hexdigest()
        try:
            store.settle_candidate_experiment_terminal_custody(
                expected_job=job,
                expected_head=head,
                terminal=terminal,
                terminal_ref=request.terminal_ref,
                terminal_event_id=event_id,
                frontier_cas=frontier_cas,
                actor_subject=principal.subject,
                resource_digest=resource_digest,
                authority_expires_at=authority_expires_at,
                step_up_sha256=f"sha256:{assertion_sha256}",
            )
        except (RuntimeError, TypeError, ValueError) as exc:
            if str(exc) == "candidate_experiment_step_up_expired_before_admission":
                raise AcquisitionActionServiceError(str(exc)) from exc
            raise AcquisitionActionServiceError(
                "candidate_experiment_terminal_custody_commit_refused"
            ) from exc
        return CandidateExperimentTerminalCustodyResponse(
            run_id=request.run_id,
            route_id=request.route_id,
            job_id=request.job_id,
            terminal_ref=request.terminal_ref,
            frontier_revision=frontier_cas.expected_revision + 1,
        )

    def _settle_candidate_experiment_reentry_custody(
        self,
        *,
        request: CandidateExperimentReentryCustodyRequest,
        job: ControlJobRecord,
        head: AcquisitionActionHeadRecord,
        principal: RuntimePrincipal,
        resource_digest: str,
        step_up: StepUpAssertionVerification,
        authorize_effect: Callable[[], int],
    ) -> CandidateExperimentTerminalCustodyResponse:
        """Select the original blocked occurrence under the current request grant."""
        from polisyos.runtime.http.services.acquisition_surface_execution import (
            WorldBankWDIAcquisitionExecutionPort,
        )
        from polisyos.runtime.quality.acquisition_evaluation_dispatch import (
            prepare_candidate_experiment_reentry_custody,
        )
        from polisyos.runtime.quality.acquisition_evaluation_history import (
            _verify_candidate_experiment_reentry_custody_preparation,
        )
        from polisyos.runtime.quality.acquisition_world_growth import AcquisitionWorldGrowthBridge
        from polisyos.runtime.quality.substrate_registry import run_catalog_source_call

        control = self.control_service
        port = self._require_candidate_experiment_execution_port()
        if (
            type(port) is not WorldBankWDIAcquisitionExecutionPort
            or type(port._world_growth_bridge) is not AcquisitionWorldGrowthBridge
            or port._world_growth_bridge._source_control_service is not control
            or job.error_message != "candidate_experiment_evaluation_recovery_required"
        ):
            raise AcquisitionActionServiceError(
                "candidate_experiment_terminal_custody_history_not_established"
            )
        authorize_effect()
        try:
            prepared = run_catalog_source_call(
                control.catalog_serving_source,
                prepare_candidate_experiment_reentry_custody,
                bridge=port._world_growth_bridge,
                head=head,
                reentry_ref=request.reentry_ref,
            )
            if prepared.terminal.candidate_reentry_ref != request.reentry_ref:
                raise ValueError("candidate_experiment_reentry_custody_history_changed")
            verify_precommit = run_catalog_source_call(
                control.catalog_serving_source,
                _verify_candidate_experiment_reentry_custody_preparation,
                control_service=control,
                head=head,
                prepared=prepared,
            )
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise AcquisitionActionServiceError(
                "candidate_experiment_terminal_custody_history_not_established"
            ) from exc

        try:
            assertion_sha256 = hashlib.sha256(step_up.assertion_id.encode("utf-8")).hexdigest()
            control._control_store.settle_candidate_experiment_reentry_custody(
                expected_job=job,
                expected_head=head,
                prepared=prepared,
                actor_subject=principal.subject,
                resource_digest=resource_digest,
                authority_expires_at=min(authorize_effect(), step_up.expires_at),
                step_up_sha256=f"sha256:{assertion_sha256}",
                verify_precommit=verify_precommit,
            )
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            if str(exc) == "candidate_experiment_step_up_expired_before_admission":
                raise AcquisitionActionServiceError(str(exc)) from exc
            raise AcquisitionActionServiceError(
                "candidate_experiment_terminal_custody_commit_refused"
            ) from exc
        return CandidateExperimentTerminalCustodyResponse(
            run_id=request.run_id,
            route_id=request.route_id,
            job_id=request.job_id,
            terminal_ref=prepared.terminal_ref,
            frontier_revision=0,
        )

    @_receipt_verification_scoped
    def settle_candidate_model_revision_terminal_custody(
        self,
        *,
        request: CandidateModelRevisionTerminalCustodyRequest,
        principal: RuntimePrincipal,
        bound_permission: BoundActionPermissionVerification,
        step_up: StepUpAssertionVerification,
        authorize_effect: Callable[[], int],
    ) -> CandidateModelRevisionTerminalCustodyResponse:
        """Select the verified checkpoint under one new same-actor approval."""
        from polisyos.runtime.http.authorization import BoundActionPermissionVerification
        from polisyos.runtime.http.services.acquisition_admission_bundle import (
            require_candidate_model_revision_terminal_custody_bound_permission,
        )
        from polisyos.runtime.http.step_up import StepUpAssertionVerification, StepUpClass
        from polisyos.runtime.quality.acquisition_evaluation_dispatch import (
            prepare_ordinary_acquisition_terminal,
        )
        from polisyos.runtime.quality.acquisition_evaluation_history import (
            verify_ordinary_acquisition_terminal_checkpoint,
        )
        from polisyos.runtime.quality.substrate_registry import run_catalog_source_call

        refused = "candidate_model_revision_terminal_custody_scope_refused"
        if (
            principal.authenticated is not True
            or not principal.cell_id
            or type(bound_permission) is not BoundActionPermissionVerification
            or type(step_up) is not StepUpAssertionVerification
        ):
            raise AcquisitionActionServiceError(refused)
        try:
            resource_digest = require_candidate_model_revision_terminal_custody_bound_permission(
                bound_permission, request
            )
        except (TypeError, ValueError) as exc:
            raise AcquisitionActionServiceError(refused) from exc
        proof = bound_permission.verification
        if (
            proof.subject != principal.subject
            or proof.tenant_id != principal.tenant_id
            or frozenset(proof.roles) != principal.roles
            or step_up.context.subject != principal.subject
            or step_up.context.tenant_id != principal.tenant_id
            or step_up.context.resource_digest != resource_digest
            or step_up.context.step_up_class is not StepUpClass.ACQUISITION_APPROVAL
        ):
            raise AcquisitionActionServiceError(refused)

        control = self.control_service
        store = control._control_store
        job = store.get_job(request.job_id)
        if (
            job is None
            or job.kind != "acquisition"
            or job.run_id != request.run_id
            or job.submitted_by != principal.subject
            or job.payload_ref is None
        ):
            raise AcquisitionActionServiceError(refused)
        try:
            scope, _ = store._reconcile_control_job_creation_envelope(job)
        except (RuntimeError, TypeError, ValueError) as exc:
            raise AcquisitionActionServiceError(refused) from exc
        if (
            scope.status != "established"
            or not scope.actor_authenticated
            or (scope.actor_subject, scope.tenant_id, scope.cell_id)
            != (principal.subject, principal.tenant_id, principal.cell_id)
        ):
            raise AcquisitionActionServiceError(refused)
        if job.state != "failed" or job.attempt != request.failed_attempt:
            raise AcquisitionActionServiceError(
                "candidate_model_revision_terminal_custody_failed_attempt_changed"
            )

        try:
            payload = ControlPlaneService._job_payload_without_telemetry(
                control._load_payload_ref(
                    job.payload_ref, kind="runtime.control_job_payload.acquisition"
                )
            )
            original = AcquisitionRouteMutationRequest.model_validate(payload.get("request"))
            if (
                "action_kind" in payload
                or original.custody_recovery is not None
                or payload.get("tenant_id") != principal.tenant_id
                or payload.get("cell_id") != principal.cell_id
                or payload.get("run_id") != request.run_id
                or payload.get("route_id") != request.route_id
            ):
                raise ValueError(refused)
            heads = store.list_acquisition_action_heads(
                tenant_id=principal.tenant_id,
                cell_id=principal.cell_id,
                run_id=request.run_id,
                source_job_id=original.replay_pins.source_job_id,
                route_id=request.route_id,
            )
            head = heads[-1] if heads else None
            if (
                head is None
                or head.job_id != job.job_id
                or head.receipt_ref != request.pending_receipt_ref
                or head.receipt_phase != "world_committed_reentry_pending"
            ):
                raise ValueError("candidate_model_revision_terminal_custody_predecessor_changed")
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise AcquisitionActionServiceError(
                "candidate_model_revision_terminal_custody_predecessor_not_established"
            ) from exc

        try:
            checkpoint = run_catalog_source_call(
                control.catalog_serving_source,
                verify_ordinary_acquisition_terminal_checkpoint,
                control_service=control,
                head=head,
                failed_attempt=request.failed_attempt,
                actor_subject=principal.subject,
                reentry_ref=request.reentry_ref,
                decision_ref=request.decision_ref,
                selected_basis_ref=request.selected_basis_ref,
                expected_frontier_revision=request.expected_frontier_revision,
                expected_frontier_ref=request.expected_frontier_ref,
            )
            if checkpoint.job != job:
                raise ValueError("candidate_model_revision_terminal_custody_job_changed")
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise AcquisitionActionServiceError(
                "candidate_model_revision_terminal_custody_history_not_established"
            ) from exc

        authority_expires_at = min(authorize_effect(), step_up.expires_at)
        assertion_sha256 = hashlib.sha256(step_up.assertion_id.encode("utf-8")).hexdigest()
        try:
            prepared = prepare_ordinary_acquisition_terminal(
                control_service=control, checkpoint=checkpoint
            )
            store.settle_candidate_model_revision_terminal_custody(
                expected_job=job,
                expected_head=head,
                terminal=prepared.terminal,
                terminal_ref=prepared.terminal_ref,
                frontier_cas=prepared.frontier_cas,
                prepared_event=prepared.prepared_event,
                reentry_ref=prepared.reentry_ref,
                selected_n5_execution_ref=checkpoint.evaluation.selected.n5_execution_ref,
                actor_subject=principal.subject,
                resource_digest=resource_digest,
                authority_expires_at=authority_expires_at,
                step_up_sha256=f"sha256:{assertion_sha256}",
            )
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise AcquisitionActionServiceError(
                "candidate_model_revision_terminal_custody_commit_refused"
            ) from exc
        return CandidateModelRevisionTerminalCustodyResponse(
            run_id=request.run_id,
            route_id=request.route_id,
            job_id=request.job_id,
            terminal_ref=prepared.terminal_ref,
            frontier_revision=prepared.frontier_cas.expected_revision + 1,
        )

    @_receipt_verification_scoped
    def settle_native_model_input_use_terminal_custody(
        self,
        *,
        request: NativeModelInputUseTerminalCustodyRequest,
        principal: RuntimePrincipal,
        bound_permission: BoundActionPermissionVerification,
        step_up: StepUpAssertionVerification,
        authorize_effect: Callable[[], int],
    ) -> NativeModelInputUseTerminalCustodyResponse:
        """Select a verified prior Native result under fresh same-actor approval."""
        from polisyos.runtime.http.authorization import BoundActionPermissionVerification
        from polisyos.runtime.http.services.acquisition_admission_bundle import (
            require_native_model_input_use_terminal_custody_bound_permission,
        )
        from polisyos.runtime.http.services.control.job_diagnostics import (
            prepare_native_model_input_use_terminal_custody,
        )
        from polisyos.runtime.http.step_up import StepUpAssertionVerification, StepUpClass
        from polisyos.runtime.quality.substrate_registry import run_catalog_source_call

        refused = "native_model_input_use_terminal_custody_scope_refused"
        if (
            principal.authenticated is not True
            or not principal.cell_id
            or type(bound_permission) is not BoundActionPermissionVerification
            or type(step_up) is not StepUpAssertionVerification
        ):
            raise AcquisitionActionServiceError(refused)
        try:
            resource_digest = require_native_model_input_use_terminal_custody_bound_permission(
                bound_permission, request
            )
        except (TypeError, ValueError) as exc:
            raise AcquisitionActionServiceError(refused) from exc
        proof = bound_permission.verification
        request_body_sha256 = bound_permission.bound_resource.body_sha256
        if (
            proof.subject != principal.subject
            or proof.tenant_id != principal.tenant_id
            or frozenset(proof.roles) != principal.roles
            or step_up.context.subject != principal.subject
            or step_up.context.tenant_id != principal.tenant_id
            or step_up.context.resource_digest != resource_digest
            or step_up.context.body_sha256 != request_body_sha256
            or step_up.context.step_up_class is not StepUpClass.ACQUISITION_APPROVAL
        ):
            raise AcquisitionActionServiceError(refused)

        control = self.control_service
        store = control._control_store
        job = store.get_job(request.job_id)
        if (
            job is None
            or job.kind != "acquisition"
            or job.run_id != request.run_id
            or job.submitted_by != principal.subject
        ):
            raise AcquisitionActionServiceError(refused)
        try:
            scope, _ = store._reconcile_control_job_creation_envelope(job)
        except (RuntimeError, TypeError, ValueError) as exc:
            raise AcquisitionActionServiceError(refused) from exc
        if (
            scope.status != "established"
            or not scope.actor_authenticated
            or (scope.actor_subject, scope.tenant_id, scope.cell_id)
            != (principal.subject, principal.tenant_id, principal.cell_id)
        ):
            raise AcquisitionActionServiceError(refused)
        if job.state != "failed" or job.attempt != request.failed_attempt:
            raise AcquisitionActionServiceError(
                "native_model_input_use_terminal_custody_failed_attempt_changed"
            )

        try:
            prepared = run_catalog_source_call(
                control.catalog_serving_source,
                prepare_native_model_input_use_terminal_custody,
                control,
                action_service=self,
                tenant_id=principal.tenant_id,
                cell_id=principal.cell_id,
                run_id=request.run_id,
                action_job_id=request.job_id,
                failed_attempt=request.failed_attempt,
                phase_ref=request.phase_ref,
                semantic_successor_ref=request.semantic_successor_ref,
                execution_ref=request.execution_ref,
            )
            result_ref = prepared.checkpoint.result_ref
            if (
                prepared.job != job
                or prepared.scope != scope
                or prepared.checkpoint.execution_ref != request.execution_ref
                or result_ref is None
            ):
                raise ValueError("native_model_input_use_terminal_custody_selection_changed")
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise AcquisitionActionServiceError(
                "native_model_input_use_terminal_custody_history_not_established"
            ) from exc

        expires_at = min(authorize_effect(), step_up.expires_at)
        assertion_sha256 = hashlib.sha256(step_up.assertion_id.encode("utf-8")).hexdigest()
        try:
            store.settle_native_model_input_use_result_custody(
                expected_job=job,
                checkpoint=prepared.checkpoint,
                original_running_event_id=prepared.running.event_id,
                original_failed_event_id=prepared.failure.event_id,
                actor_subject=principal.subject,
                resource_digest=resource_digest,
                request_body_sha256=request_body_sha256,
                authority_expires_at=expires_at,
                step_up_sha256=f"sha256:{assertion_sha256}",
                verify_precommit=prepared.verify_precommit,
            )
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise AcquisitionActionServiceError(
                "native_model_input_use_terminal_custody_commit_refused"
            ) from exc
        return NativeModelInputUseTerminalCustodyResponse(
            run_id=request.run_id,
            job_id=request.job_id,
            attempt=request.failed_attempt,
            execution_ref=request.execution_ref,
            result_ref=result_ref,
        )

    @_receipt_verification_scoped
    def execute_candidate_experiment(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        route_id: str,
        request: CandidateExperimentRouteMutationRequest,
        decision_ref: str,
        request_id: str | None,
        principal: RuntimePrincipal | None,
        step_up_expires_at: int | None = None,
    ) -> AcquisitionExecutionResponse:
        """Queue one candidate experiment without exposing an effect at the HTTP layer."""
        if type(request) is not CandidateExperimentRouteMutationRequest:
            raise AcquisitionActionServiceError("candidate_experiment_request_untyped")
        # Bind the historical replay to source rows observed before it runs.
        source_store = self.control_service._control_store
        source_job_id = request.replay_pins.source_job_id
        source_job = source_store.get_job(source_job_id)
        source_event = source_store.get_job_created_event_payload(source_job_id)
        source_outbox = source_store.get_job_created_outbox_event(source_job_id)
        source_inputs = (
            (source_job, source_event, source_outbox)
            if source_job is not None and source_outbox is not None
            else None
        )
        origin = self._candidate_experiment_origin_for_request(
            tenant_id=tenant_id,
            cell_id=cell_id,
            run_id=run_id,
            request=request,
            require_current=False,
        )
        projection = self._candidate_experiment_projection(origin)
        from polisyos.runtime.quality.acquisition_evaluation import _candidate_model_values_same

        if (
            route_id != projection.route_id
            or request.route_id != projection.route_id
            or not _candidate_model_values_same(request.replay_pins, projection.replay_pins)
        ):
            raise AcquisitionActionServiceError("candidate_experiment_route_revalidation_required")
        job_id = self._candidate_experiment_job_id(origin, request)

        phase_owner = self.control_service.acquisition_route_sink
        existing_heads = (
            self.control_service._control_store.list_acquisition_action_heads_for_source(
                tenant_id=tenant_id,
                cell_id=cell_id,
                run_id=run_id,
                source_job_id=origin.source_job_id,
            )
        )
        existing_requested = None
        pending_authorization_outcome = None
        pending_authorization_job = None
        inflight_retry_outcome = None
        has_authorization_refresh = False
        verified_current_head = None
        same_job_heads = tuple(head for head in existing_heads if head.job_id == job_id)
        if len(same_job_heads) > 1:
            raise AcquisitionActionServiceError("candidate_experiment_action_history_conflict")
        if same_job_heads:
            selected_head = same_job_heads[0]
            pending_job = self.control_service._control_store.get_job(job_id)
            reuse_historical_origin = (
                pending_job is not None
                and pending_job.state == "pending"
                and selected_head.receipt_phase in {"requested", "authorization_refreshed"}
            )
            try:
                outcome = (
                    phase_owner._verify_action_head_with_origin(
                        selected_head, verified_origin=origin
                    )
                    if reuse_historical_origin
                    else phase_owner.verify_action_head(selected_head)
                )
            except (OSError, RuntimeError, TypeError, ValueError) as exc:
                raise AcquisitionActionServiceError(
                    "candidate_experiment_requested_phase_recovery_not_established"
                ) from exc
            if (
                outcome.head.job_id != job_id
                or outcome.head.action_generation
                != len(origin.candidate_terminal_history_chain) + 1
                or not outcome.phase_chain
                or type(outcome.phase_chain[0].receipt)
                is not AcquisitionCandidateExperimentPhaseReceipt
            ):
                raise AcquisitionActionServiceError("candidate_experiment_action_history_conflict")
            verified_current_head = outcome.head
            existing_requested = outcome.phase_chain[0]
            requested_phase = existing_requested.receipt
            if requested_phase.receipt_phase != "requested" or requested_phase.job_id != job_id:
                raise AcquisitionActionServiceError("candidate_experiment_action_history_conflict")
            initial_decision_ref = str(requested_phase.authority_decision_ref.artifact_id)
            effective_decision_ref = str(outcome.latest_receipt.authority_decision_ref.artifact_id)
            recorded_decision_refs = {
                str(row.receipt.authority_decision_ref.artifact_id) for row in outcome.phase_chain
            }
            has_authorization_refresh = any(
                row.receipt.receipt_phase == "authorization_refreshed"
                for row in outcome.phase_chain
            )
            existing_job = self.control_service._control_store.get_job(job_id)
            if (
                existing_job is not None
                and existing_job.state == "pending"
                and type(outcome.latest_receipt) is AcquisitionCandidateExperimentPhaseReceipt
                and outcome.latest_receipt.receipt_phase in {"requested", "authorization_refreshed"}
            ):
                if (
                    principal is None
                    or not principal.authenticated
                    or principal.subject != existing_job.submitted_by
                    or principal.tenant_id != tenant_id
                    or principal.cell_id != cell_id
                ):
                    raise AcquisitionActionServiceError(
                        "candidate_experiment_refresh_subject_mismatch"
                    )
                pending_authorization_outcome = outcome
                pending_authorization_job = existing_job
                if decision_ref in recorded_decision_refs:
                    decision_ref = effective_decision_ref
            elif decision_ref not in recorded_decision_refs:
                raise AcquisitionActionServiceError("candidate_experiment_action_history_conflict")
            elif existing_job is not None and existing_job.state in {"pending", "running"}:
                inflight_retry_outcome = outcome
                decision_ref = effective_decision_ref
            if existing_job is not None and existing_job.state == "completed":
                decision_ref = effective_decision_ref
                expected_payload = {
                    "action_kind": CANDIDATE_EXPERIMENT_ACTION_KIND,
                    "tenant_id": tenant_id,
                    "cell_id": cell_id,
                    "run_id": run_id,
                    "route_id": route_id,
                    "request": request.model_dump(mode="json"),
                    "decision_ref": initial_decision_ref,
                }
                if (
                    existing_job.kind != "acquisition"
                    or existing_job.run_id != run_id
                    or existing_job.submitted_by is None
                    or principal is None
                    or not principal.authenticated
                    or principal.subject != existing_job.submitted_by
                    or principal.tenant_id != tenant_id
                    or principal.cell_id != cell_id
                    or existing_job.payload_ref is None
                ):
                    raise AcquisitionActionServiceError(
                        "candidate_experiment_completed_retry_scope_conflict"
                    )
                stored_payload = read_core_json_artifact(
                    self.control_service._artifact_store, existing_job.payload_ref
                ).value
                if not isinstance(stored_payload, dict) or any(
                    stored_payload.get(name) != value for name, value in expected_payload.items()
                ):
                    raise AcquisitionActionServiceError(
                        "candidate_experiment_completed_retry_payload_conflict"
                    )
                from polisyos.runtime.quality.acquisition_evaluation import (
                    CandidateExperimentTerminalHistory,
                )
                from polisyos.runtime.quality.acquisition_route_loop import (
                    AcquisitionCandidateExperimentTerminalReceipt,
                )

                terminal_history = outcome.candidate_experiment_terminal_history
                if (
                    outcome.head.receipt_phase != "terminal"
                    or outcome.head.job_id != job_id
                    or type(outcome.latest_receipt)
                    is not AcquisitionCandidateExperimentTerminalReceipt
                    or type(terminal_history) is not CandidateExperimentTerminalHistory
                    or terminal_history.head != outcome.head
                    or terminal_history.terminal != outcome.latest_receipt
                    or str(terminal_history.terminal_ref.artifact_id) != outcome.head.receipt_ref
                ):
                    raise AcquisitionActionServiceError(
                        "candidate_experiment_completed_terminal_history_not_established"
                    )
                try:
                    history = self.load_candidate_experiment_decision_history(
                        tenant_id=tenant_id,
                        cell_id=cell_id,
                        run_id=run_id,
                        route_id=route_id,
                        request=request,
                        job_id=job_id,
                        decision_ref=decision_ref,
                    )
                except (OSError, RuntimeError, TypeError, ValueError) as exc:
                    raise AcquisitionActionServiceError(
                        "candidate_experiment_completed_decision_history_not_established"
                    ) from exc
                permission = history.decision.permission_snapshot
                if (
                    history.current_authority != "not_revalidated"
                    or history.decision_ref != decision_ref
                    or decision_ref != f"sha256:{history.payload_sha256}"
                    or history.decision.outcome != "allowed"
                    or permission is None
                    or permission.subject != principal.subject
                    or permission.tenant_id != tenant_id
                ):
                    raise AcquisitionActionServiceError(
                        "candidate_experiment_completed_retry_authority_conflict"
                    )
                return AcquisitionExecutionResponse(
                    run_id=run_id,
                    route_id=route_id,
                    job_id=job_id,
                    authority_decision_ref=decision_ref,
                    status="completed",
                    receipt_phase="terminal",
                    selected_receipt_ref=(
                        terminal_history.terminal_ref if has_authorization_refresh else None
                    ),
                )
        current_origin = self._revalidate_candidate_experiment_execute_origin(
            origin=origin, request=request, expected_head=verified_current_head
        )
        port = self._require_candidate_experiment_execution_port()
        bridge = getattr(port, "_world_growth_bridge", None)
        preflight = getattr(port, "preflight_candidate_experiment", None)
        continuation_preflight = getattr(bridge, "preflight_candidate_experiment_evaluation", None)
        if bridge is None or not callable(preflight) or not callable(continuation_preflight):
            raise AcquisitionActionServiceError(
                "candidate_experiment_full_continuation_preflight_not_established"
            )
        try:
            selection = preflight(origin=current_origin)
            continuation = continuation_preflight(origin=current_origin, selection=selection)
            from polisyos.runtime.quality.acquisition_evaluation_dispatch import (
                CandidateExperimentEvaluationPreflight,
            )

            if (
                type(continuation) is not CandidateExperimentEvaluationPreflight
                or continuation.origin != current_origin
                or continuation.selection != selection
                or continuation.policy_ref != current_origin.policy_ref
                or continuation.continuation_kind != "candidate_source_reentry_n5"
            ):
                raise ValueError("candidate_experiment_full_continuation_preflight_mismatch")
            history = self.load_candidate_experiment_decision_history(
                tenant_id=tenant_id,
                cell_id=cell_id,
                run_id=run_id,
                route_id=route_id,
                request=request,
                job_id=job_id,
                decision_ref=decision_ref,
                verified_origin=origin,
                verified_source_inputs=source_inputs,
            )
            if (
                type(history) is not AuthenticatedAgentActionDecisionHistory
                or history.current_authority != "not_revalidated"
                or history.decision_ref != decision_ref
                or decision_ref != f"sha256:{history.payload_sha256}"
                or history.decision.outcome != "allowed"
            ):
                raise ValueError("candidate_experiment_pa2_decision_not_allowed")
            permission = history.decision.permission_snapshot
            if (
                principal is None
                or not principal.authenticated
                or permission is None
                or principal.subject != permission.subject
                or principal.tenant_id != tenant_id
                or principal.cell_id != cell_id
                or permission.subject != principal.subject
                or permission.tenant_id != tenant_id
                or origin.tenant_id != tenant_id
                or origin.cell_id != cell_id
            ):
                raise ValueError("candidate_experiment_decision_subject_scope_mismatch")

            def _no_effect(_invocation: OperationInvocationRecord) -> object:
                raise RuntimeError("candidate experiment enqueue cannot execute an effect")

            gateway_origin = self._revalidate_candidate_experiment_execute_origin(
                origin=current_origin,
                request=request,
                expected_head=current_origin.current_action_head,
            )
            provider = self._require_authority_provider()
            for_candidate_experiment_job = getattr(provider, "for_candidate_experiment_job", None)
            if not callable(for_candidate_experiment_job):
                raise AcquisitionActionServiceError(
                    "candidate_experiment_authority_producer_missing"
                )
            gateway = for_candidate_experiment_job(
                origin=gateway_origin,
                request=request,
                job_id=job_id,
                decision_ref=decision_ref,
                effect_handler=_no_effect,
            )
            persisted = gateway.load_persisted_decision(decision_ref)
            if persisted.decision != history.decision:
                raise ValueError("candidate_experiment_current_pa2_changed")
            operation, invocation, intent = self._candidate_experiment_action_tuple(
                gateway_origin, request
            )
            gateway.verify_bound_authorization(
                operation=operation, invocation=invocation, intent=intent, persisted=persisted
            )
            _require_candidate_experiment_step_up_fresh(step_up_expires_at)
            if inflight_retry_outcome is not None:
                current_phase = inflight_retry_outcome.latest_receipt
                current_head = inflight_retry_outcome.head
                if phase_owner.get_head(current_phase) != current_head:
                    raise ValueError("candidate_experiment_retry_head_changed")
                return AcquisitionExecutionResponse(
                    run_id=run_id,
                    route_id=route_id,
                    job_id=job_id,
                    authority_decision_ref=decision_ref,
                    receipt_phase=current_phase.receipt_phase
                    if has_authorization_refresh
                    else "requested",
                    selected_receipt_ref=(
                        self._candidate_experiment_phase_head_ref(current_head)
                        if has_authorization_refresh
                        else None
                    ),
                )
            if pending_authorization_outcome is not None:
                current_phase = pending_authorization_outcome.latest_receipt
                current_head = pending_authorization_outcome.head
                if (
                    pending_authorization_job is None
                    or phase_owner.get_head(current_phase) != current_head
                    or self.control_service._control_store.get_job(job_id)
                    != pending_authorization_job
                ):
                    raise ValueError("candidate_experiment_refresh_pending_job_changed")
                if str(current_phase.authority_decision_ref.artifact_id) == decision_ref:
                    return AcquisitionExecutionResponse(
                        run_id=run_id,
                        route_id=route_id,
                        job_id=job_id,
                        authority_decision_ref=decision_ref,
                        receipt_phase=current_phase.receipt_phase
                        if has_authorization_refresh
                        else "requested",
                        selected_receipt_ref=self._candidate_experiment_phase_head_ref(current_head)
                        if has_authorization_refresh
                        else None,
                    )
                refreshed = AcquisitionCandidateExperimentPhaseReceipt.model_validate(
                    current_phase.model_copy(
                        update={
                            "schema_version": "AcquisitionCandidateExperimentPhaseReceipt@2.0",
                            "receipt_id": (
                                f"{job_id}.candidate-experiment.authorization-refreshed."
                                + decision_ref.removeprefix("sha256:")
                            ),
                            "coarse_phase": "requested",
                            "receipt_phase": "authorization_refreshed",
                            "recovery_state": "none",
                            "predecessor_receipt_ref": current_head.receipt_ref,
                            "authority_decision_ref": artifacts.profile_bound_ref(
                                self.control_service._artifact_store,
                                artifacts.ArtifactRef(
                                    artifact_id=artifacts.ArtifactID.model_validate(decision_ref),
                                    kind="runtime_quality.agent_action_authority_decision",
                                    media_type="application/json",
                                ),
                            ),
                            "generated_at": datetime.now(UTC),
                        }
                    ).model_dump(mode="python")
                )
                if step_up_expires_at is None:
                    refreshed_head = phase_owner.refresh_experiment_authorization(
                        refreshed, request, expected_job=pending_authorization_job
                    )
                else:
                    refreshed_head = phase_owner.refresh_experiment_authorization(
                        refreshed,
                        request,
                        expected_job=pending_authorization_job,
                        step_up_expires_at=step_up_expires_at,
                    )
                if refreshed_head.receipt_phase != "authorization_refreshed":
                    raise ValueError("candidate_experiment_refresh_head_not_established")
                return AcquisitionExecutionResponse(
                    run_id=run_id,
                    route_id=route_id,
                    job_id=job_id,
                    authority_decision_ref=decision_ref,
                    receipt_phase="authorization_refreshed",
                    selected_receipt_ref=self._candidate_experiment_phase_head_ref(refreshed_head),
                )
            if existing_requested is not None:
                phase = existing_requested.receipt
                requested_head = (
                    self.control_service._control_store.get_acquisition_action_head_by_receipt(
                        tenant_id=tenant_id,
                        cell_id=cell_id,
                        run_id=run_id,
                        source_job_id=origin.source_job_id,
                        route_id=origin.route_id,
                        action_generation=phase.action_generation,
                        receipt_ref=existing_requested.receipt_ref,
                    )
                )
                if requested_head is None or requested_head.receipt_manifest_profile_sha256 is None:
                    raise ValueError("candidate_experiment_requested_profile_not_established")
                prepared = phase_owner._prepared_experiment_phase_publication(
                    phase,
                    request,
                    receipt_ref=existing_requested.receipt_ref,
                    receipt_manifest_profile_sha256=(
                        requested_head.receipt_manifest_profile_sha256
                    ),
                    durable_event_id=existing_requested.durable_event_id,
                )
            else:
                phase = AcquisitionCandidateExperimentPhaseReceipt(
                    receipt_id=f"{job_id}.candidate-experiment.requested",
                    tenant_id=origin.tenant_id,
                    cell_id=origin.cell_id,
                    run_id=origin.run_id,
                    source_job_id=origin.source_job_id,
                    route_id=origin.route_id,
                    action_generation=len(origin.candidate_terminal_history_chain) + 1,
                    job_id=job_id,
                    source_payload_ref=origin.source_payload_ref,
                    capability_manifest_ref=origin.capability_manifest_ref,
                    request_content_hash=origin.request_content_hash,
                    policy_scope=origin.policy_scope,
                    policy_ref=origin.policy_ref,
                    authority_decision_ref=artifacts.profile_bound_ref(
                        self.control_service._artifact_store,
                        artifacts.ArtifactRef(
                            artifact_id=artifacts.ArtifactID.model_validate(decision_ref),
                            kind="runtime_quality.agent_action_authority_decision",
                            media_type="application/json",
                        ),
                    ),
                    voi_decision=origin.source_cycle.voi_decision,
                    coarse_phase="requested",
                    receipt_phase="requested",
                    recovery_state="none",
                    predecessor_receipt_ref=None,
                    owner_receipt_refs=(),
                    generated_at=datetime.now(UTC),
                )
                prepared = phase_owner.prepare_experiment_phase_publication(phase, request)
            payload = {
                "action_kind": CANDIDATE_EXPERIMENT_ACTION_KIND,
                "tenant_id": tenant_id,
                "cell_id": cell_id,
                "run_id": run_id,
                "route_id": route_id,
                "request": request.model_dump(mode="json"),
                "decision_ref": decision_ref,
                **self._candidate_time_limits_payload(bridge),
            }
            if step_up_expires_at is not None:
                prepared = replace(prepared, step_up_expires_at=step_up_expires_at)
            self.control_service.enqueue_acquisition_job(
                job_id=job_id,
                run_id=run_id,
                payload=payload,
                request_id=request_id,
                principal=principal,
                prepared_acquisition_action_head=prepared,
            )
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            code = str(getattr(exc, "code", "") or exc)
            raise AcquisitionActionServiceError(
                code
                if code.startswith("candidate_experiment_")
                else "candidate_experiment_enqueue_not_established"
            ) from exc
        return AcquisitionExecutionResponse(
            run_id=run_id,
            route_id=route_id,
            job_id=job_id,
            authority_decision_ref=decision_ref,
        )

    @staticmethod
    def _candidate_experiment_phase_head_ref(
        head: AcquisitionActionHeadRecord,
    ) -> artifacts.ArtifactRef | None:
        """Project the verified head's exact profile without inferring legacy selectors."""
        if head.receipt_manifest_profile_sha256 is None:
            return None
        return artifacts.ArtifactRef(
            artifact_id=artifacts.ArtifactID.model_validate(head.receipt_ref),
            kind="runtime_quality.acquisition_candidate_experiment_phase_receipt",
            media_type="application/json",
            manifest_profile_sha256=head.receipt_manifest_profile_sha256,
        )

    @_receipt_verification_worker_scoped
    def _handle_candidate_experiment_job(
        self,
        job: ControlJobRecord,
        payload: dict[str, Any],
        execution_scope: ControlJobExecutionScope,
    ) -> dict[str, Any]:
        """Execute or recover one candidate source under the exact running job lease."""
        if (
            job.kind != "acquisition"
            or job.run_id is None
            or job.state != "running"
            or execution_scope.status != "established"
            or not execution_scope.actor_authenticated
            or not execution_scope.tenant_id
            or not execution_scope.cell_id
        ):
            raise AcquisitionActionServiceError(
                "candidate_experiment_running_lease_not_established"
            )
        tenant_id = execution_scope.tenant_id
        cell_id = execution_scope.cell_id
        run_id = job.run_id
        from polisyos.runtime.http.services.control.job_attempt_publication import (
            _EXECUTION_INTENT_BINDING_KEY,
        )

        try:
            payload = ControlPlaneService._job_payload_without_telemetry(payload)
        except (TypeError, ValueError) as exc:
            raise AcquisitionActionServiceError(
                "candidate_experiment_job_payload_telemetry_invalid"
            ) from exc
        allowed_payload_keys = {
            "action_kind",
            "job_id",
            "tenant_id",
            "cell_id",
            "run_id",
            "route_id",
            "request",
            "decision_ref",
            _EXECUTION_INTENT_BINDING_KEY,
            CANDIDATE_ACQUISITION_TIME_LIMITS_KEY,
        }
        if set(payload) - allowed_payload_keys:
            raise AcquisitionActionServiceError("candidate_experiment_job_payload_fields_invalid")
        request = CandidateExperimentRouteMutationRequest.model_validate(payload.get("request"))
        route_id = str(payload.get("route_id") or "")
        decision_ref = str(payload.get("decision_ref") or "")
        if (
            payload.get("tenant_id") != tenant_id
            or payload.get("cell_id") != cell_id
            or payload.get("run_id") != run_id
            or payload.get("job_id") != job.job_id
            or payload.get("action_kind") != CANDIDATE_EXPERIMENT_ACTION_KIND
            or not decision_ref.startswith("sha256:")
            or route_id != request.route_id
        ):
            raise AcquisitionActionServiceError("candidate_experiment_job_payload_scope_mismatch")
        admission = self.control_service._control_store.current_execution_job_admission()
        if (
            not admission.matches_job_record(job)
            or admission.job.state != "running"
            or admission.scope != execution_scope
        ):
            raise AcquisitionActionServiceError("candidate_experiment_running_lease_changed")
        attempt_time = self._candidate_acquisition_time(job, payload)
        with candidate_acquisition_attempt_time(attempt_time):
            progress = self._execute_candidate_experiment_job(
                job, execution_scope, request, decision_ref
            )
        return {**progress, "candidate_acquisition_timing": attempt_time.diagnostic()}

    def _execute_candidate_experiment_job(
        self,
        job: ControlJobRecord,
        execution_scope: ControlJobExecutionScope,
        request: CandidateExperimentRouteMutationRequest,
        decision_ref: str,
    ) -> dict[str, Any]:
        from polisyos.runtime.http.services.acquisition_surface_execution import (
            WorldBankWDIAcquisitionExecutionPort,
        )
        from polisyos.runtime.quality.acquisition_world_growth import AcquisitionWorldGrowthBridge

        tenant_id = execution_scope.tenant_id
        cell_id = execution_scope.cell_id
        run_id = job.run_id
        if not tenant_id or not cell_id or run_id is None:
            raise AcquisitionActionServiceError(
                "candidate_experiment_running_lease_not_established"
            )
        route_id = request.route_id
        loop = self._candidate_experiment_loop(
            tenant_id=tenant_id,
            cell_id=cell_id,
            run_id=run_id,
        )
        try:
            resolution = loop._resolve_current_candidate_experiment_resolution(
                run_id=run_id,
                action_job_id=job.job_id,
            )
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise AcquisitionRouteRecoveryRequired(
                "candidate_experiment_action_history_not_current"
            ) from exc
        origin = resolution.origin
        if route_id != origin.route_id or job.job_id != self._candidate_experiment_job_id(
            origin, request
        ):
            raise AcquisitionActionServiceError("candidate_experiment_job_identity_mismatch")
        sink = self.control_service.acquisition_route_sink
        outcomes = resolution.outcomes
        if not outcomes or outcomes[-1].head.job_id != job.job_id:
            raise AcquisitionRouteRecoveryRequired("candidate_experiment_action_head_missing")
        outcome = outcomes[-1]
        head = outcome.head
        if head.job_id != job.job_id:
            raise AcquisitionActionServiceError("candidate_experiment_action_head_job_mismatch")
        if type(outcome.latest_receipt) is AcquisitionCandidateExperimentTerminalReceipt:
            return self._candidate_experiment_terminal_progress(outcome)
        phase_chain = outcome.phase_chain
        if not phase_chain:
            raise AcquisitionRouteRecoveryRequired("candidate_experiment_phase_history_missing")
        latest = phase_chain[-1]
        phase = latest.receipt
        initial_phase = phase_chain[0].receipt
        if (
            type(initial_phase) is not AcquisitionCandidateExperimentPhaseReceipt
            or initial_phase.receipt_phase != "requested"
            or str(initial_phase.authority_decision_ref.artifact_id) != decision_ref
        ):
            raise AcquisitionActionServiceError(
                "candidate_experiment_worker_initial_decision_mismatch"
            )
        if type(phase) is not AcquisitionCandidateExperimentPhaseReceipt:
            raise AcquisitionRouteRecoveryRequired("candidate_experiment_phase_history_untyped")
        port = self._require_candidate_experiment_execution_port()
        if (
            type(port) is not WorldBankWDIAcquisitionExecutionPort
            or type(port._world_growth_bridge) is not AcquisitionWorldGrowthBridge
        ):
            raise AcquisitionActionServiceError("candidate_experiment_execution_owner_missing")
        require_candidate_acquisition_time()
        # The payload is immutable original admission; only the verified current
        # phase chain can select a later execution permission.
        decision_ref = str(phase.authority_decision_ref.artifact_id)
        if phase.receipt_phase in {"requested", "authorization_refreshed"}:
            try:
                decision_history = self.load_candidate_experiment_decision_history(
                    tenant_id=tenant_id,
                    cell_id=cell_id,
                    run_id=run_id,
                    route_id=route_id,
                    request=request,
                    job_id=job.job_id,
                    decision_ref=decision_ref,
                )
            except (OSError, RuntimeError, TypeError, ValueError) as exc:
                raise AcquisitionActionServiceError(
                    "candidate_experiment_worker_decision_history_not_established"
                ) from exc
            permission = decision_history.decision.permission_snapshot
            if (
                decision_history.current_authority != "not_revalidated"
                or decision_history.decision_ref != decision_ref
                or decision_ref != f"sha256:{decision_history.payload_sha256}"
                or decision_history.decision.outcome != "allowed"
                or permission is None
                or permission.subject != job.submitted_by
                or permission.subject != execution_scope.actor_subject
                or permission.tenant_id != tenant_id
                or phase.authority_decision_ref.artifact_id
                != artifacts.ArtifactID.model_validate(decision_ref)
            ):
                raise AcquisitionActionServiceError(
                    "candidate_experiment_worker_decision_scope_mismatch"
                )
            operation, invocation, intent = self._candidate_experiment_action_tuple(origin, request)

            def _no_effect(_invocation: OperationInvocationRecord) -> object:
                raise RuntimeError("candidate-experiment readiness replay cannot invoke an effect")

            readiness_gateway = self.replay_candidate_experiment_authority(
                tenant_id=tenant_id,
                cell_id=cell_id,
                run_id=run_id,
                route_id=route_id,
                request=request,
                job_id=job.job_id,
                decision_ref=decision_ref,
                effect_handler=_no_effect,
            )
            readiness_decision = readiness_gateway.load_persisted_decision(decision_ref)
            if readiness_decision.decision != decision_history.decision:
                raise AcquisitionActionServiceError("candidate_experiment_current_pa2_changed")
            require_candidate_acquisition_time("source_acquisition")
            executing = phase.model_copy(
                update={
                    "receipt_id": f"{job.job_id}.candidate-experiment.executing",
                    "coarse_phase": "executing",
                    "receipt_phase": "executing",
                    "recovery_state": "none",
                    "predecessor_receipt_ref": latest.receipt_ref,
                    "generated_at": datetime.now(UTC),
                }
            )
            executing_head = sink.persist_experiment_phase(executing)
            if executing_head.receipt_phase != "executing":
                raise AcquisitionRouteRecoveryRequired(
                    "candidate_experiment_executing_head_not_established"
                )
            action_phase_ref = executing_head.receipt_ref

            def _effect(_invocation: OperationInvocationRecord) -> object:
                require_candidate_acquisition_time()
                return port.execute_candidate_experiment(
                    origin=origin,
                    action_phase_ref=action_phase_ref,
                )

            gateway = self.replay_candidate_experiment_authority(
                tenant_id=tenant_id,
                cell_id=cell_id,
                run_id=run_id,
                route_id=route_id,
                request=request,
                job_id=job.job_id,
                decision_ref=decision_ref,
                effect_handler=_effect,
            )
            persisted = gateway.load_persisted_decision(decision_ref)
            if persisted.decision.outcome != "allowed":
                raise AcquisitionActionServiceError("candidate_experiment_pa2_decision_not_allowed")
            result = gateway.execute_bound_effect(
                operation=operation,
                invocation=invocation,
                intent=intent,
                persisted=persisted,
            )
            selected_ref = getattr(result, "candidate_action_ref", None)
            if (
                type(result) is not AcquisitionOwnerExecutionResult
                or result.disposition != "candidate_input_prepared"
                or result.action_phase_ref != action_phase_ref
                or selected_ref is None
            ):
                raise AcquisitionRouteRecoveryRequired(
                    "candidate_experiment_source_action_not_selected"
                )
            phase = executing
            phase_ref = action_phase_ref
        elif phase.receipt_phase == "executing":
            require_candidate_acquisition_time("source_recovery")
            bridge = port._world_growth_bridge
            recovered = bridge.recover_candidate_experiment_action(
                origin=origin,
                action_phase_ref=latest.receipt_ref,
            )
            if recovered is None:
                raise AcquisitionRouteRecoveryRequired(
                    "candidate_experiment_effect_outcome_unresolved"
                )
            selected_ref, _action = recovered
            phase = phase_chain[-1].receipt
            phase_ref = latest.receipt_ref
        elif phase.receipt_phase in {"outcome_selected", "candidate_input_reentry_pending"}:
            phase_ref = latest.receipt_ref
            selected_ref = phase.candidate_receipt_ref
        else:
            raise AcquisitionRouteRecoveryRequired("candidate_experiment_phase_not_recoverable")
        if phase.receipt_phase in {"executing", "outcome_selected"}:
            predecessor_ref = (
                phase_ref if phase.receipt_phase == "executing" else latest.receipt_ref
            )
            selected = phase.model_copy(
                update={
                    "receipt_id": (
                        f"{job.job_id}.candidate-experiment.outcome-selected"
                        if phase.receipt_phase == "executing"
                        else phase.receipt_id
                    ),
                    "receipt_phase": "outcome_selected",
                    "candidate_receipt_ref": selected_ref,
                    "owner_receipt_refs": (str(selected_ref.artifact_id),),
                    "predecessor_receipt_ref": predecessor_ref,
                    "generated_at": (
                        datetime.now(UTC)
                        if phase.receipt_phase == "executing"
                        else phase.generated_at
                    ),
                }
            )
            selected_head = (
                sink.persist_experiment_phase(selected)
                if phase.receipt_phase == "executing"
                else head
            )
            if selected_head.receipt_phase != "outcome_selected":
                raise AcquisitionRouteRecoveryRequired(
                    "candidate_experiment_outcome_head_not_established"
                )
            pending = selected.model_copy(
                update={
                    "receipt_id": f"{job.job_id}.candidate-experiment.reentry-pending",
                    "coarse_phase": "candidate_input_prepared",
                    "receipt_phase": "candidate_input_reentry_pending",
                    "recovery_state": "reentry_recovery_required",
                    "predecessor_receipt_ref": selected_head.receipt_ref,
                    "generated_at": datetime.now(UTC),
                }
            )
            pending_head = sink.persist_experiment_phase(pending)
            if pending_head.receipt_phase != "candidate_input_reentry_pending":
                raise AcquisitionRouteRecoveryRequired(
                    "candidate_experiment_reentry_head_not_established"
                )
            phase = pending
        if phase.receipt_phase != "candidate_input_reentry_pending" or selected_ref is None:
            raise AcquisitionRouteRecoveryRequired("candidate_experiment_reentry_pending_missing")
        admission = self.control_service._control_store.current_execution_job_admission()
        if not admission.matches_job_record(job) or admission.scope != execution_scope:
            raise AcquisitionActionServiceError("candidate_experiment_running_lease_changed")
        try:
            from polisyos.runtime.quality.acquisition_evaluation_dispatch import (
                dispatch_candidate_experiment_evaluation,
            )
            from polisyos.runtime.quality.substrate_registry import (
                run_catalog_source_call,
            )

            catalog_source = self.control_service.catalog_serving_source

            def _dispatch_and_verify() -> object:
                terminal_head = dispatch_candidate_experiment_evaluation(
                    bridge=port._world_growth_bridge,
                    origin=origin,
                )
                return sink.verify_action_head(terminal_head)

            final = run_catalog_source_call(catalog_source, _dispatch_and_verify)
        except (AcquisitionDeadlineExceededError, AcquisitionRouteRecoveryRequired):
            raise
        except (ImportError, OSError, RuntimeError, TypeError, ValueError) as exc:
            raise AcquisitionRouteRecoveryRequired(
                "candidate_experiment_evaluation_recovery_required"
            ) from exc
        return self._candidate_experiment_terminal_progress(final)

    @staticmethod
    def _candidate_experiment_terminal_progress(
        outcome: object,
    ) -> dict[str, Any]:
        """Project only a verified experiment terminal to generic job completion."""
        from polisyos.runtime.http.services.control.run_lifecycle import (
            VerifiedAcquisitionActionOutcome,
        )
        from polisyos.runtime.quality.acquisition_evaluation import (
            CandidateExperimentTerminalHistory,
        )
        from polisyos.runtime.quality.acquisition_route_loop import (
            AcquisitionCandidateExperimentTerminalReceipt,
        )

        if (
            type(outcome) is not VerifiedAcquisitionActionOutcome
            or type(outcome.latest_receipt) is not AcquisitionCandidateExperimentTerminalReceipt
            or type(outcome.candidate_experiment_terminal_history)
            is not CandidateExperimentTerminalHistory
            or outcome.candidate_experiment_terminal_history.head != outcome.head
        ):
            raise AcquisitionRouteRecoveryRequired("candidate_experiment_terminal_not_verified")
        return {
            "state": "completed",
            "phase": "candidate_experiment",
            "receipt_phase": "terminal",
            "terminal_outcome": outcome.latest_receipt.terminal_outcome,
            "terminal_receipt_ref": outcome.head.receipt_ref,
        }

    @staticmethod
    def _candidate_experiment_action_tuple(
        origin: VerifiedCandidateExperimentOrigin,
        request: CandidateExperimentRouteMutationRequest,
    ) -> tuple[OperationContract, OperationInvocationRecord, AgentActionIntent]:
        """Bind the candidate policy, source, replay pins, and request into PA2."""
        binding = agent_action_content_hash(
            {
                "tenant_id": origin.tenant_id,
                "cell_id": origin.cell_id,
                "run_id": origin.run_id,
                "source_job_id": origin.source_job_id,
                "source_payload_ref": origin.source_payload_ref,
                "request_content_hash": origin.request_content_hash,
                "route_id": origin.route_id,
                "policy_ref": origin.policy_ref.model_dump(mode="json"),
                "policy_scope": origin.policy_scope.model_dump(mode="json"),
                "replay_pins": request.replay_pins.model_dump(mode="json"),
                "idempotency_key": request.idempotency_key,
                "human_decision_record_ref": request.human_decision_record_ref,
                "action_job_id": AcquisitionActionService._candidate_experiment_job_id(
                    origin, request
                ),
            }
        )
        operation = OperationContract(
            operation_id=CANDIDATE_EXPERIMENT_ACTION_KIND,
            operation_version="v1",
            operation_class=OperationClass.ACQUIRE,
            consumes=[],
            produces=[],
            formal_preconditions=[],
            allowed_internal_execution=["tool_call"],
            implementation_refs=[
                {
                    "module": "polisyos.runtime.http.services.acquisition_action_service",
                    "symbol": "AcquisitionActionService.request_candidate_experiment_decision",
                }
            ],
            cost_model={"monetary_cost": "not_established"},
            authority_transform={"kind": "preserves"},
            failure_modes=["authority_refused", "candidate_source_changed"],
            repair_options=[OperationClass.ESCALATE],
        )
        invocation = OperationInvocationRecord(
            invocation_id=f"candidate-experiment.execute.{binding.removeprefix('sha256:')}",
            operation_id=operation.operation_id,
            operation_version=operation.operation_version,
            workspace_id=origin.run_id,
            cycle_index=origin.effective_source_cycle.cycle_index,
            selected_by={"producer": "runtime.acquisition_route_loop"},
            selection_rationale_ref=origin.route_id,
            input_artifacts=[],
            parameters={
                "route_id": origin.route_id,
                "source_job_id": origin.source_job_id,
                "source_payload_ref": origin.source_payload_ref,
                "request_content_hash": origin.request_content_hash,
                "policy_ref": request.replay_pins.policy_ref.model_dump(mode="json"),
                "candidate_digest": request.replay_pins.candidate_digest,
                "replay_pins": request.replay_pins.model_dump(mode="json"),
                "idempotency_key": request.idempotency_key,
                "human_decision_record_ref": request.human_decision_record_ref,
                "action_job_id": AcquisitionActionService._candidate_experiment_job_id(
                    origin, request
                ),
            },
            internal_trace={"phase": "candidate_experiment_decision_only"},
            tool_calls=[],
            human_requests=[],
            output_artifacts=[],
            applicability_result="applicable",
            budget_delta={"candidate_experiment_actions": 1},
            status="started",
        )
        return (
            operation,
            invocation,
            AgentActionIntent(action_kind=CANDIDATE_EXPERIMENT_ACTION_KIND),
        )

    @staticmethod
    def _candidate_experiment_job_id(
        origin: VerifiedCandidateExperimentOrigin,
        request: CandidateExperimentRouteMutationRequest,
    ) -> str:
        """Derive one stable decision identity without introducing a phase receipt."""
        binding = agent_action_content_hash(
            {
                "tenant_id": origin.tenant_id,
                "cell_id": origin.cell_id,
                "run_id": origin.run_id,
                "source_job_id": origin.source_job_id,
                "route_id": origin.route_id,
                "request_content_hash": origin.request_content_hash,
                "replay_pins": request.replay_pins.model_dump(mode="json"),
                "idempotency_key": request.idempotency_key,
                "human_decision_record_ref": request.human_decision_record_ref,
            }
        )
        return f"candidate-experiment-{binding.removeprefix('sha256:')}"

    def _require_candidate_experiment_authority_provider(
        self,
    ) -> AcquisitionAuthorityGatewayProvider:
        provider = self._require_authority_provider()
        if not callable(getattr(provider, "for_candidate_experiment_request", None)):
            raise AcquisitionActionServiceError("candidate_experiment_authority_producer_missing")
        return provider

    def _require_candidate_experiment_reuse_authority_provider(
        self,
    ) -> AcquisitionAuthorityGatewayProvider:
        provider = self._require_authority_provider()
        if not callable(getattr(provider, "for_candidate_experiment_reuse_request", None)):
            raise AcquisitionActionServiceError(
                "candidate_experiment_reuse_authority_producer_missing"
            )
        return provider

    def _require_candidate_experiment_reuse_execution_authority_provider(
        self,
    ) -> AcquisitionAuthorityGatewayProvider:
        provider = self._require_candidate_experiment_reuse_authority_provider()
        if any(
            not callable(getattr(provider, name, None))
            for name in (
                "for_candidate_experiment_reuse_job",
                "load_candidate_experiment_reuse_decision_history",
            )
        ):
            raise AcquisitionActionServiceError(
                "candidate_experiment_reuse_authority_producer_missing"
            )
        return provider

    def _resolve(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        route_id: str | None = None,
        action_job_id: str | None = None,
    ) -> VerifiedAcquisitionRouteClosure:
        if not tenant_id or not cell_id or not run_id:
            raise AcquisitionActionServiceError("acquisition_actor_scope_missing")
        loop = self._route_loop(tenant_id=tenant_id, cell_id=cell_id)
        try:
            return loop.resolve_current_route(
                run_id=run_id,
                route_id=route_id,
                action_job_id=action_job_id,
            )
        except AcquisitionRouteClosureError as exc:
            raise AcquisitionActionServiceError(exc.code) from exc

    def _route_loop(self, *, tenant_id: str, cell_id: str) -> AcquisitionRouteLoop:
        if not tenant_id or not cell_id:
            raise AcquisitionActionServiceError("acquisition_actor_scope_missing")
        return AcquisitionRouteLoop(
            control_store=self.control_service._control_store,
            artifact_store=self.control_service._artifact_store,
            event_log=self.control_service._diagnostic_event_log,
            core_source_resolver=(
                self.control_service.resolve_completed_control_job_core_run_source
            ),
            tenant_id=tenant_id,
            cell_id=cell_id,
            action_outcome_reader=self.control_service.acquisition_route_sink,
        )

    def _projection(self, closure: VerifiedAcquisitionRouteClosure) -> AcquisitionRouteProjection:
        from polisyos.data_forge.read_api import catalog
        from polisyos.runtime.quality.acquisition_executor import (
            SemanticEpochAdmissionResolutionError,
        )

        from .acquisition_surface_execution import _AdmissionBasisUnverifiedError

        execution_bridge_installed = self._production_execution_bridge_installed()
        growth_status: Literal["not_established", "no_growth", "admitted_delta"] = "not_established"
        growth = None
        basis_unverified = False
        try:
            try:
                execution_ready = self._production_execution_bridge_ready(closure)
            except _AdmissionBasisUnverifiedError:
                # A future measurement needs the route-local baseline. An already
                # selected result is verified from the current ActionHead instead.
                execution_ready = False
                basis_unverified = True
            if execution_bridge_installed:
                growth_status, growth = (
                    self._production_execution_port.project_world_growth_outcome(closure)
                )
        except (SemanticEpochAdmissionResolutionError, ValueError, OSError) as exc:
            raise AcquisitionActionServiceError("acquisition_native_admission_unverified") from exc
        if basis_unverified and (growth is None or growth_status == "not_established"):
            raise AcquisitionActionServiceError("acquisition_native_admission_unverified")
        measurement = None
        measurement_request = None
        measurement_reason: (
            Literal[
                "awaiting_admitted_observation",
                "awaiting_world_reentry",
                "world_readback_unverified",
            ]
            | None
        ) = None
        measurement_status: Literal[
            "not_applicable", "candidate", "current", "stale", "blocked", "review_required"
        ] = "not_applicable"
        measurement_status_reason: Literal[
            "no_measurement_handoff",
            "current_recommendation",
            "current_world_readback",
            "measurement_deadline_elapsed",
            "measurement_scope_or_supplier_mismatch",
            "measurement_cost_cap_exceeded",
            "measurement_recommendation_not_positive",
            "measurement_evidence_unverified",
        ] = "no_measurement_handoff"
        measurement_action_readiness: Literal["not_applicable", "review_required", "blocked"] = (
            "not_applicable"
        )
        offer = closure.ordinary_offer
        handoff = offer.measurement_handoff if offer is not None else None
        if offer is not None and handoff is not None:
            store = self.control_service._artifact_store
            if handoff.observation_rule is None:
                measurement_status = "review_required"
                measurement_status_reason = "measurement_evidence_unverified"
                measurement_action_readiness = "review_required"
            else:
                try:
                    supplier = catalog.load_acquisition_supplier_declaration(
                        store, offer.supplier_ref
                    )
                    comparison = reopen_measurement_acquisition_handoff(
                        store,
                        handoff=handoff,
                        scope=offer.scope,
                        supplier_ref=offer.supplier_ref,
                        supplier=supplier,
                        cost_basis=closure.cost_basis_record,
                        at=datetime.now(UTC),
                    )
                    measurement_request = project_measurement_acquisition_request(
                        offer=offer, comparison=comparison, cost_basis=closure.cost_basis_record
                    )
                except (ValueError, OSError) as exc:
                    (
                        measurement_status,
                        measurement_status_reason,
                        measurement_action_readiness,
                    ) = _measurement_request_failure_state(exc)
                else:
                    if growth is None or self._production_execution_port is None:
                        measurement_reason = "awaiting_admitted_observation"
                    else:
                        try:
                            measurement = (
                                self._production_execution_port.project_measurement_outcome(
                                    closure, growth
                                )
                            )
                        except (SemanticEpochAdmissionResolutionError, ValueError, OSError):
                            measurement_reason = "world_readback_unverified"
                        else:
                            if measurement is None:
                                measurement_reason = "awaiting_world_reentry"
                            else:
                                measurement = _bind_measurement_outcome_to_request(
                                    measurement, measurement_request
                                )
                    if measurement is None:
                        measurement_status = "candidate"
                        measurement_status_reason = "current_recommendation"
                        measurement_action_readiness = "review_required"
                    else:
                        measurement_status = "current"
                        measurement_status_reason = "current_world_readback"
                        measurement_action_readiness = "not_applicable"
        authority_nonclosures = getattr(
            self._authority_provider,
            "external_nonclosures",
            (
                "current_mandate_owner:producer_missing",
                "deterministic_admission_bundle:producer_missing",
            ),
        )
        authority_ready = execution_ready and getattr(
            self._authority_provider, "authority_available", False
        )
        return AcquisitionRouteProjection(
            schema_version=(
                "AcquisitionRouteProjection@1.2"
                if closure.prior_paid_input_admission is not None
                else "AcquisitionRouteProjection@1.3"
            ),
            tenant_id=closure.tenant_id,
            cell_id=closure.cell_id,
            run_id=closure.run_id,
            route_id=closure.route_id,
            route_projection_hash=closure.current_projection_hash,
            planner_report_hash=agent_action_content_hash(closure.planner_report),
            planner_record_id=closure.planner_record.acquisition_id,
            recommended_strategy=closure.planner_record.recommended_strategy.value,
            cost_basis=closure.cost_basis_record.model_dump(mode="json"),
            replay_pins=self._pins(closure),
            # Only a current, costed offer can enter ordinary review.
            # Measurement handoffs retain their separate decision path.
            route_status=(
                "paid_input_admission_only"
                if closure.prior_paid_input_admission is not None
                else (
                    "costed_actionable"
                    if offer is not None and handoff is None and authority_ready and growth is None
                    else None
                )
            ),
            prior_paid_input_admission=closure.prior_paid_input_admission,
            custody_recovery=self._native_custody_recovery_descriptor(closure),
            measurement_request=measurement_request,
            measurement_decision=measurement,
            measurement_decision_reason=measurement_reason,
            measurement_request_status=(
                None if closure.prior_paid_input_admission is not None else measurement_status
            ),
            measurement_request_reason=(
                None
                if closure.prior_paid_input_admission is not None
                else measurement_status_reason
            ),
            measurement_action_readiness=(
                None
                if closure.prior_paid_input_admission is not None
                else measurement_action_readiness
            ),
            authority_capability="ready" if authority_ready else "producer_missing",
            execution_capability=("ready" if execution_ready else "producer_missing"),
            qualification_status="activated" if growth is not None else "pending_epoch_activation",
            qualification_predicate="independently_reconciled"
            if growth is not None
            else "not_established",
            qualification_reason="native_owner_readback"
            if growth is not None
            else "policy_admission_missing",
            world_growth=growth_status,
            admitted_observation_delta=(
                None
                if growth_status == "not_established"
                else (0 if growth_status == "no_growth" else growth.admitted_observation_delta)
            ),
            authority_badge="native_owner_verified"
            if growth is not None
            else "behavioral_fixture_not_production",
            external_nonclosures=(
                *(("fresh_positive_production_route:artifact_missing",) if growth is None else ()),
                *authority_nonclosures,
                *(
                    ("worldbank.wdi_admission_basis:verification_missing",)
                    if basis_unverified
                    else ()
                ),
                "connector_families_except_worldbank.wdi:surface_out_of_scope",
                *(
                    ("non_fixture_n13b_owner_port:bridge_missing",)
                    if not execution_bridge_installed
                    else (
                        ("worldbank.wdi_route_binding:producer_missing",)
                        if not execution_ready and not basis_unverified
                        else ()
                    )
                ),
            ),
        )

    def _validated_mutation(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        route_id: str,
        request: AcquisitionRouteMutationRequest,
    ) -> _ValidatedAcquisitionMutation:
        """Bind the deterministic action identity before folding route history."""
        job_id = self._job_id_for_request(
            tenant_id=tenant_id,
            cell_id=cell_id,
            run_id=run_id,
            route_id=route_id,
            request=request,
        )
        closure = self._resolve(
            tenant_id=tenant_id,
            cell_id=cell_id,
            run_id=run_id,
            route_id=route_id,
            action_job_id=job_id,
        )
        if (
            closure.route_id != route_id
            or request.route_projection_hash != closure.current_projection_hash
            or request.planner_report_hash != agent_action_content_hash(closure.planner_report)
            or request.replay_pins != self._pins(closure)
        ):
            raise AcquisitionActionServiceError("acquisition_route_revalidation_required")
        return _ValidatedAcquisitionMutation(closure=closure, job_id=job_id)

    @staticmethod
    def _pins(closure: VerifiedAcquisitionRouteClosure) -> AcquisitionRouteReplayPins:
        return AcquisitionRouteReplayPins(
            source_job_id=closure.source_job_id,
            compiled_ref=closure.compiled_ref,
            compiled_content_hash=closure.compiled_content_hash,
            terminal_event_id=closure.terminal_event_id,
            design_problem_ref=closure.design_problem_ref,
            cost_basis_hash=closure.cost_basis_hash,
        )

    @staticmethod
    def _read_job_ordinary_offer(
        payload: dict[str, Any], invocation: OperationInvocationRecord
    ) -> OrdinaryAcquisitionOffer | None:
        """Reopen the job's exact offer bound by the invocation's signed digest."""
        offer_key = "ordinary_acquisition_offer"
        hash_key = "ordinary_acquisition_offer_hash"
        if offer_key not in payload and hash_key not in invocation.parameters:
            return None
        wire = payload.get(offer_key)
        try:
            offer = OrdinaryAcquisitionOffer.model_validate(wire)
        except ValueError as exc:
            raise AcquisitionActionServiceError(
                "acquisition_job_ordinary_offer_binding_mismatch"
            ) from exc
        if wire != offer.model_dump(mode="json") or invocation.parameters.get(hash_key) != (
            offer.content_hash
        ):
            raise AcquisitionActionServiceError("acquisition_job_ordinary_offer_binding_mismatch")
        return offer

    @staticmethod
    def _action_tuple(
        closure: VerifiedAcquisitionRouteClosure,
        request: AcquisitionRouteMutationRequest,
    ) -> tuple[OperationContract, OperationInvocationRecord, AgentActionIntent]:
        operation = OperationContract(
            operation_id=ACQUISITION_ACTION_KIND,
            operation_version="v1",
            operation_class=OperationClass.ACQUIRE,
            consumes=[],
            produces=[],
            formal_preconditions=[],
            allowed_internal_execution=["tool_call"],
            implementation_refs=[
                {
                    "module": "polisyos.runtime.http.services.acquisition_action_service",
                    "symbol": "AcquisitionExecutionPort.execute",
                }
            ],
            cost_model={
                "cost_basis_hash": closure.cost_basis_hash,
                **(
                    {
                        "action_mode": "paid_input_admission_only",
                        "provider_spend_usd": 0,
                        "other_costs": "not_established",
                    }
                    if closure.prior_paid_input_admission is not None
                    else {}
                ),
            },
            authority_transform={"kind": "preserves"},
            failure_modes=[
                "authority_refused",
                "owner_port_failed",
                "reentry_recovery_required",
            ],
            repair_options=[OperationClass.ESCALATE],
        )
        binding = agent_action_content_hash(
            {
                "tenant_id": closure.tenant_id,
                "cell_id": closure.cell_id,
                "run_id": closure.run_id,
                "route_id": closure.route_id,
                "planner_report_hash": request.planner_report_hash,
                "replay_pins": request.replay_pins.model_dump(mode="json"),
                "idempotency_key": request.idempotency_key,
                **(
                    {"route_projection_hash": closure.current_projection_hash}
                    if closure.prior_paid_input_admission is not None
                    else {}
                ),
            }
        )
        invocation = OperationInvocationRecord(
            invocation_id=f"acquisition.execute.{binding.removeprefix('sha256:')}",
            operation_id=operation.operation_id,
            operation_version=operation.operation_version,
            workspace_id=closure.run_id,
            cycle_index=closure.source_cycle.cycle_index,
            selected_by={"producer": "runtime.acquisition_route_loop"},
            selection_rationale_ref=closure.route_id,
            input_artifacts=[],
            parameters={
                "route_id": closure.route_id,
                "planner_report_hash": request.planner_report_hash,
                "cost_basis_hash": closure.cost_basis_hash,
                "compiled_ref": closure.compiled_ref,
                **(
                    {"ordinary_acquisition_offer_hash": closure.ordinary_offer.content_hash}
                    if closure.ordinary_offer is not None
                    else {}
                ),
                **(
                    {
                        "action_mode": "paid_input_admission_only",
                        "current_projection_hash": closure.current_projection_hash,
                        "prior_paid_input_admission": (
                            closure.prior_paid_input_admission.model_dump(mode="json")
                        ),
                    }
                    if closure.prior_paid_input_admission is not None
                    else {}
                ),
            },
            internal_trace={"phase": "deferred_acquisition_reservation"},
            tool_calls=[],
            human_requests=[],
            output_artifacts=[],
            applicability_result="applicable",
            budget_delta={"acquisition_actions": 1},
            status="started",
        )
        return (
            operation,
            invocation,
            AgentActionIntent(action_kind=ACQUISITION_ACTION_KIND),
        )

    @staticmethod
    def _job_id(
        closure: VerifiedAcquisitionRouteClosure,
        request: AcquisitionRouteMutationRequest,
    ) -> str:
        return AcquisitionActionService._job_id_for_request(
            tenant_id=closure.tenant_id,
            cell_id=closure.cell_id,
            run_id=closure.run_id,
            route_id=closure.route_id,
            request=request,
        )

    @staticmethod
    def _job_id_for_request(
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        route_id: str,
        request: AcquisitionRouteMutationRequest,
    ) -> str:
        payload = (
            f"{tenant_id}\0{cell_id}\0{run_id}\0{route_id}\0"
            f"{request.planner_report_hash}\0{request.idempotency_key}\0"
            f"{request.human_decision_record_ref or ''}"
        ).encode()
        if request.route_projection_hash != route_id:
            payload += b"\0current-projection\0" + request.route_projection_hash.encode()
        return f"acquisition-{hashlib.sha256(payload).hexdigest()}"

    def _action_generation(self, closure: VerifiedAcquisitionRouteClosure, job_id: str) -> int:
        try:
            return self.control_service.acquisition_route_sink.resolve_action_generation(
                tenant_id=closure.tenant_id,
                cell_id=closure.cell_id,
                run_id=closure.run_id,
                source_job_id=closure.source_job_id,
                route_id=closure.route_id,
                job_id=job_id,
            )
        except (ValueError, RuntimeError, OSError) as exc:
            raise AcquisitionActionServiceError("acquisition_action_generation_unverified") from exc

    @staticmethod
    def _phase_receipt(
        *,
        closure: VerifiedAcquisitionRouteClosure,
        job_id: str,
        decision_ref: str,
        receipt_phase: Literal[
            "requested",
            "executing",
            "world_committed_reentry_pending",
            "candidate_input_reentry_pending",
        ],
        predecessor_receipt_ref: str | None,
        owner_receipt_refs: tuple[str, ...],
        action_generation: int = 1,
        candidate_receipt_ref: artifacts.ArtifactRef | None = None,
    ) -> AcquisitionRoutePhaseReceipt:
        coarse, recovery = {
            "requested": ("requested", "none"),
            "executing": ("executing", "none"),
            "world_committed_reentry_pending": (
                "world_committed",
                "reentry_recovery_required",
            ),
            "candidate_input_reentry_pending": (
                "candidate_input_prepared",
                "reentry_recovery_required",
            ),
        }[receipt_phase]
        return AcquisitionRoutePhaseReceipt(
            schema_version=(
                "AcquisitionRoutePhaseReceipt@1.4"
                if closure.prior_paid_input_admission is not None
                else (
                    "AcquisitionRoutePhaseReceipt@1.3"
                    if closure.owner_declared_profile_ref is not None
                    else (
                        "AcquisitionRoutePhaseReceipt@1.2"
                        if receipt_phase == "candidate_input_reentry_pending"
                        else "AcquisitionRoutePhaseReceipt@1.0"
                    )
                )
            ),
            receipt_id=f"{job_id}.{receipt_phase}",
            tenant_id=closure.tenant_id,
            cell_id=closure.cell_id,
            run_id=closure.run_id,
            source_job_id=closure.source_job_id,
            route_id=closure.route_id,
            action_generation=action_generation,
            job_id=job_id,
            compiled_ref=closure.compiled_ref,
            planner_report_hash=agent_action_content_hash(closure.planner_report),
            cost_basis_hash=closure.cost_basis_hash,
            decision_ref=decision_ref,
            coarse_phase=coarse,
            receipt_phase=receipt_phase,
            recovery_state=recovery,
            predecessor_receipt_ref=predecessor_receipt_ref,
            owner_receipt_refs=owner_receipt_refs,
            candidate_receipt_ref=candidate_receipt_ref,
            owner_declared_profile_ref=closure.owner_declared_profile_ref,
            native_leaf_provider_selection=closure.native_derivation_leaf_provider,
            prior_paid_input_admission=closure.prior_paid_input_admission,
            generated_at=datetime.now(UTC),
        )

    @staticmethod
    def _terminal_receipt(
        *,
        closure: VerifiedAcquisitionRouteClosure,
        job_id: str,
        decision_ref: str,
        predecessor_receipt_ref: str,
        owner_receipt_refs: tuple[str, ...],
        action_generation: int = 1,
    ) -> AcquisitionRouteLoopReceipt:
        is_native_leaf = closure.owner_declared_profile_ref is not None
        return AcquisitionRouteLoopReceipt(
            schema_version=(
                "AcquisitionRouteLoopReceipt@1.2"
                if is_native_leaf
                else "AcquisitionRouteLoopReceipt@1.0"
            ),
            receipt_id=f"{job_id}.terminal",
            tenant_id=closure.tenant_id,
            cell_id=closure.cell_id,
            run_id=closure.run_id,
            source_job_id=closure.source_job_id,
            route_id=closure.route_id,
            action_generation=action_generation,
            job_id=job_id,
            compiled_ref=closure.compiled_ref,
            planner_report_hash=agent_action_content_hash(closure.planner_report),
            cost_basis_hash=closure.cost_basis_hash,
            decision_ref=decision_ref,
            terminal_outcome="quarantined_no_growth",
            predecessor_receipt_ref=predecessor_receipt_ref,
            owner_receipt_refs=owner_receipt_refs,
            reentry_receipt_ref=None,
            owner_declared_profile_ref=(
                closure.owner_declared_profile_ref if is_native_leaf else None
            ),
            native_leaf_provider_selection=(
                closure.native_derivation_leaf_provider if is_native_leaf else None
            ),
            generated_at=datetime.now(UTC),
        )

    def _read_phase_receipt(
        self,
        ref: str | artifacts.ArtifactRef,
    ) -> AcquisitionRoutePhaseReceipt:
        if isinstance(ref, artifacts.ArtifactRef) and (
            ref.manifest_profile_sha256 is None
            or ref.kind != "runtime_quality.acquisition_route_phase_receipt"
            or ref.media_type != "application/json"
        ):
            raise AcquisitionActionServiceError("acquisition_phase_profile_required")
        try:
            return AcquisitionRoutePhaseReceipt.model_validate(
                require_declared_profile(
                    read_core_json_artifact(self.control_service._artifact_store, ref)
                )
            )
        except Exception as exc:
            raise AcquisitionActionServiceError("acquisition_phase_readback_failed") from exc

    def _terminal_progress(self, head: AcquisitionActionHeadRecord) -> dict[str, Any]:
        if head.receipt_phase != "terminal":
            raise AcquisitionActionServiceError("acquisition_terminal_head_missing")
        try:
            verified = self.control_service.acquisition_route_sink.verify_action_head(head)
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise AcquisitionActionServiceError("acquisition_terminal_readback_failed") from exc
        terminal = verified.latest_receipt
        if (
            verified.head != head
            or terminal.tenant_id != head.tenant_id
            or terminal.cell_id != head.cell_id
            or terminal.run_id != head.run_id
            or terminal.source_job_id != head.source_job_id
            or terminal.route_id != head.route_id
            or terminal.job_id != head.job_id
            or terminal.action_generation != head.action_generation
        ):
            raise AcquisitionActionServiceError("acquisition_terminal_head_mismatch")
        if (
            type(terminal) is AcquisitionRouteLoopReceipt
            and terminal.terminal_outcome == "inputs_pending"
        ):
            collection = terminal.native_input_collection_ref
            profile = terminal.owner_declared_profile_ref
            if collection is None or profile is None:
                raise AcquisitionActionServiceError("native_inputs_pending_binding_missing")
            return {
                "state": "completed",
                "phase": "acquisition",
                "receipt_phase": "terminal",
                "terminal_receipt_ref": head.receipt_ref,
                "model_goal_status": "inputs_pending",
                "native_input_collection_ref": collection.model_dump(mode="json"),
                "owner_declared_profile_ref": profile.model_dump(mode="json"),
            }
        return {
            "state": "completed",
            "phase": "acquisition",
            "receipt_phase": "terminal",
            "terminal_receipt_ref": head.receipt_ref,
        }

    def _require_authority_provider(self) -> AcquisitionAuthorityGatewayProvider:
        if self._authority_provider is None:
            raise AcquisitionActionServiceError("acquisition_authority_producer_missing")
        return self._authority_provider

    def _production_execution_bridge_installed(self) -> bool:
        from .acquisition_surface_execution import WorldBankWDIAcquisitionExecutionPort

        production_port = getattr(self, "_production_execution_port", None)
        return (
            type(production_port) is WorldBankWDIAcquisitionExecutionPort
            and self._execution_port is production_port
        )

    def _production_execution_bridge_ready(
        self,
        closure: VerifiedAcquisitionRouteClosure,
    ) -> bool:
        from polisyos.runtime.quality.acquisition_executor import (
            LiveAcquisitionExecutionError,
        )

        production_port = getattr(self, "_production_execution_port", None)
        if not self._production_execution_bridge_installed():
            return False
        try:
            production_port.require_route_ready(closure)
        except (LiveAcquisitionExecutionError, AcquisitionActionServiceError):
            return False
        return True

    def _require_production_execution_bridge(
        self,
        closure: VerifiedAcquisitionRouteClosure,
    ) -> None:
        """Refuse public reservation unless the exact route binding is executable."""

        from polisyos.runtime.quality.acquisition_executor import (
            LiveAcquisitionExecutionError,
            SemanticEpochAdmissionResolutionError,
        )

        production_port = getattr(self, "_production_execution_port", None)
        if not self._production_execution_bridge_installed():
            raise AcquisitionActionServiceError("acquisition_execution_bridge_missing")
        try:
            production_port.prepare_route_execution(closure)
        except AcquisitionActionServiceError:
            raise
        except LiveAcquisitionExecutionError as exc:
            raise AcquisitionActionServiceError(exc.code) from exc
        except (SemanticEpochAdmissionResolutionError, ValueError, OSError) as exc:
            raise AcquisitionActionServiceError("acquisition_native_admission_unverified") from exc

    def _require_execution_port(self) -> AcquisitionExecutionPort:
        if self._execution_port is None:
            raise AcquisitionActionServiceError("acquisition_execution_bridge_missing")
        return self._execution_port

    @staticmethod
    def _candidate_time_limits_payload(bridge: object) -> dict[str, object]:
        """Select deployment limits once, before enqueueing the live action."""
        from polisyos.runtime.quality.acquisition_world_growth import AcquisitionWorldGrowthBridge

        configured = (
            bridge.config.candidate_time_limits
            if type(bridge) is AcquisitionWorldGrowthBridge
            else None
        )
        return {
            CANDIDATE_ACQUISITION_TIME_LIMITS_KEY: (
                configured or CandidateAcquisitionTimeLimits()
            ).model_dump(mode="json")
        }

    def _configured_candidate_bridge(self) -> AcquisitionWorldGrowthBridge | None:
        from polisyos.runtime.quality.acquisition_world_growth import AcquisitionWorldGrowthBridge

        if not self._production_execution_bridge_installed():
            return None
        port = getattr(self, "_production_execution_port", None)
        bridge = getattr(port, "_world_growth_bridge", None)
        return bridge if type(bridge) is AcquisitionWorldGrowthBridge else None

    def _costed_candidate_time_limits_payload(
        self, closure: VerifiedAcquisitionRouteClosure
    ) -> dict[str, object]:
        """Apply candidate timing only to costed routes with a modeled source."""
        bridge = self._configured_candidate_bridge()
        if bridge is None or bridge.candidate_source_selection(closure) is None:
            return {}
        return self._candidate_time_limits_payload(bridge)

    def _require_candidate_experiment_execution_port(
        self,
    ) -> WorldBankWDIAcquisitionExecutionPort:
        """Return the installed production owner for candidate-experiment effects."""
        from .acquisition_surface_execution import WorldBankWDIAcquisitionExecutionPort

        port = getattr(self, "_production_execution_port", None)
        if (
            type(port) is not WorldBankWDIAcquisitionExecutionPort
            or self._execution_port is not port
        ):
            raise AcquisitionActionServiceError("candidate_experiment_execution_owner_missing")
        if not callable(getattr(port, "execute_candidate_experiment", None)):
            raise AcquisitionActionServiceError("candidate_experiment_execution_owner_missing")
        return port


__all__ = [
    "AcquisitionActionService",
    "AcquisitionActionServiceError",
    "AcquisitionAuthorityGatewayProvider",
    "AcquisitionDecisionRequestResponse",
    "AcquisitionExecutionPort",
    "AcquisitionExecutionResponse",
    "AcquisitionOwnerExecutionResult",
    "AcquisitionRouteListResponse",
    "AcquisitionRouteMutationRequest",
    "AcquisitionRouteProjection",
    "AcquisitionRouteReplayPins",
    "CandidateExperimentCurrentActionProjection",
    "CandidateExperimentReuseActionExecutionRequest",
    "CandidateExperimentRouteExecutionRequest",
    "CandidateExperimentRouteMutationRequest",
    "CandidateExperimentRouteProjection",
    "CandidateExperimentRouteReplayPins",
    "CandidateExperimentTerminalCustodyRequest",
    "CandidateExperimentTerminalCustodyResponse",
    "NativeDerivationLeafRouteProjection",
    "NativeModelInputTargetProjection",
]
