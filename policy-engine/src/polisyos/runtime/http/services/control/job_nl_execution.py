"""Natural-language control-job execution facet."""

from __future__ import annotations

import hashlib
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Literal, TypedDict

from pydantic import BaseModel, ConfigDict, Field

from polisyos.core.artifacts import ArtifactRef, ArtifactTenantContextInfo
from polisyos.runtime.http.services.control.generation_cycle import (
    N4CandidateProposalExecution,
    N4CandidateScenarioProposalOnlyExecution,
    ProgramCompositionReviewExecution,
    _CandidateN5Composition,
    _NLCandidateN5Resume,
)
from polisyos.runtime.quality.evaluation_modes import ExecutionIntentBand
from polisyos.runtime.quality.generation_cycle import (
    CandidateGroundingObservation,
    CandidateSummary,
    SimulationPortObservation,
)
from polisyos.runtime.quality.recursive_generation_cycle import _ConfiguredCandidateN5Replay
from polisyos.scientist import SchedulingDecision

from .job_nl_publication import _n4_proposal_progress_with_budget

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from polisyos.core.contracts.control import (
        ControlJobCandidateContinuation,
        ControlJobPauseRequest,
        ControlJobResponse,
        ControlJobResumeRequest,
        DataSourceBinding,
    )
    from polisyos.core.llm import LLMProducerIntent
    from polisyos.core.security import AccessScope
    from polisyos.runtime.http.routes.source_claims import SourceClaimReadProfile
    from polisyos.runtime.http.services.adapters.core_run import TerminalCoreRunSource
    from polisyos.runtime.http.services.control.generation_cycle import (
        CompiledRecursiveGenerationCycleRun,
    )
    from polisyos.runtime.http.services.control_plane_store import (
        ControlJobExecutionScope,
        ControlJobRecord,
        GenericModelInputInitialFrontierCAS,
        NLCandidatePauseSelection,
    )
    from polisyos.runtime.http.services.reviewed_source_claims import (
        ReviewedFactualMeasureRunSelection,
    )
    from polisyos.runtime.http.services.source_retirement import SourceRetirementService
    from polisyos.runtime.quality.acquisition_evaluation import (
        GenericModelInputInitialReconciliationOutcome,
    )
    from polisyos.runtime.quality.candidate_simulation import CandidateSimulationExecutionV5
    from polisyos.runtime.quality.capacity_candidate_handoff import (
        CapacityCandidateReopen,
        CapacityCandidateSelection,
    )
    from polisyos.runtime.quality.design_generation import _N4FirstDraftAdvisory
    from polisyos.runtime.quality.generation_cycle import (
        _CandidateN5Cut,
        _GenerationCycleN5Completion,
    )
    from polisyos.runtime.quality.generation_source import (
        GenerationSourceHandoff,
        _CandidateSimulationV5NumericalRead,
    )
    from polisyos.runtime.quality.joint_simulation_horizon import JointSimulationRequest
    from polisyos.runtime.quality.problem_framing import ProblemFramingSelectionRequest
    from polisyos.runtime.quality.program_composition import CandidateProgramReview
    from polisyos.runtime.quality.program_review_source import (
        ProgramReviewChoice,
        ProgramReviewSource,
    )

    from .job_nl_context import _ControlNLJobContext


@dataclass(frozen=True, slots=True)
class _GenericInitialCompletion:
    """Carry one owner-replayed request only through this completion attempt."""

    frontier: GenericModelInputInitialFrontierCAS
    request: JointSimulationRequest


@dataclass(frozen=True, slots=True)
class _CapacityCandidateInput:
    """Hold the worker's verified candidate selection across model execution."""

    selection: CapacityCandidateSelection
    framing: ProblemFramingSelectionRequest
    snapshot_ref: ArtifactRef
    predecessor: ArtifactRef | None = None

    @property
    def dependency_refs(self) -> tuple[ArtifactRef, ...]:
        """Keep the exact reused source under the delivery fence through publication."""
        refs = (self.selection.search_ref,)
        return refs if self.predecessor is None else (*refs, self.predecessor)


class _CandidateSimulationCheckpoint(BaseModel):
    """Exact configured candidate proof pending its value projection."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["polisyos.runtime.nl_candidate_n5_checkpoint.v1"] = (
        "polisyos.runtime.nl_candidate_n5_checkpoint.v1"
    )
    authority_purpose: Literal["candidate_scenario_n5_only"] = "candidate_scenario_n5_only"
    publication_authority: Literal[False] = False
    pending_stage: Literal["value_projection"] = "value_projection"
    cycle_index: Literal[0] = 0
    job_id: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    tenant_id: str = Field(min_length=1)
    cell_id: str = Field(min_length=1)
    actor_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    originating_attempt: int = Field(gt=0, strict=True)
    lease_owner: str = Field(min_length=1)
    pause_operation_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    payload_ref: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    capability_manifest_ref: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    intent_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    originating_core_run_id: str = Field(min_length=1)
    candidate_id: str = Field(min_length=1)
    candidate_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    problem_ref: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    world_model_record_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    n4_source_ref: ArtifactRef
    context_job_ref: ArtifactRef
    n5_input_ref: ArtifactRef
    n5_execution_ref: ArtifactRef
    n5_result_ref: ArtifactRef
    schedule: SchedulingDecision
    selected_grounding: CandidateGroundingObservation
    candidate_summary: CandidateSummary
    simulation: SimulationPortObservation
    composition: _CandidateN5Composition


class _PauseAfterCandidateN5(BaseException):
    """Carry a prepared candidate checkpoint through normal executor unwinding."""

    def __init__(self, *, ref: ArtifactRef, operation_sha256: str) -> None:
        super().__init__("nl_candidate_paused_after_n5")
        self.ref = ref
        self.operation_sha256 = operation_sha256


class _ProgramReviewOwner(TypedDict):
    job_id: str
    run_id: str
    core_run_id: str
    attempt: int
    tenant_id: str
    cell_id: str
    raw_request: str


class ControlNLJobExecutionMixin:
    """Run admitted NL compilation and terminate handled candidate outcomes."""

    def _current_candidate_continuation(
        self, job: ControlJobRecord
    ) -> ControlJobCandidateContinuation | None:
        """Expose only the original actor's current request or verified checkpoint."""
        from polisyos.core.contracts.control import (
            ControlJobPausedCheckpointProjection,
            ControlJobRunningPauseProjection,
        )
        from polisyos.core.security import get_current_access_scope_or_none
        from polisyos.runtime.http.permissions import RuntimePermission, permissions_for_roles
        from polisyos.runtime.http.services.control_plane_store import (
            ControlJobExecutionAdmissionError,
            ControlJobLeaseLostError,
        )

        if job.kind != "natural_language_run" or job.state not in {"running", "paused"}:
            return None
        access = get_current_access_scope_or_none()
        if access is None:
            return None
        permissions = permissions_for_roles(access.roles)
        if RuntimePermission.RUNS_VIEW not in permissions:
            return None
        store = self._control_store
        try:
            scope = store._require_nl_continuation_scope(job, access)
            if job.state == "running":
                status = store.read_running_nl_job_pause(job, scope)
                if status is None or (
                    status == "pause_available" and RuntimePermission.RUNS_LAUNCH not in permissions
                ):
                    return None
                return ControlJobRunningPauseProjection(
                    status=status, originating_attempt=job.attempt
                )
            selection = store.read_paused_nl_job_selection(job)
            checkpoint, _, _ = self._open_candidate_n5_checkpoint(job, scope, selection)
            if store.read_paused_nl_job_selection(job) != selection:
                return None
            return ControlJobPausedCheckpointProjection(
                status="paused",
                originating_attempt=selection.originating_attempt,
                checkpoint_ref=selection.checkpoint_ref,
                simulation_result_ref=checkpoint.n5_result_ref,
                authority_purpose=checkpoint.authority_purpose,
            )
        except (
            ControlJobExecutionAdmissionError,
            ControlJobLeaseLostError,
            OSError,
            TypeError,
            ValueError,
        ):
            return None

    def request_nl_job_pause(
        self,
        *,
        job_id: str,
        request: ControlJobPauseRequest,
        authorization_proof: object,
        request_id: str | None = None,
    ) -> ControlJobResponse:
        """Record a cooperative pause for the exact admitted attempt."""
        job = self._control_store.request_nl_job_pause(
            job_id=job_id,
            request=request,
            authorization_proof=authorization_proof,
        )
        return job.to_response(request_id=request_id)

    def request_nl_job_resume(
        self,
        *,
        job_id: str,
        request: ControlJobResumeRequest,
        authorization_proof: object,
        request_id: str | None = None,
    ) -> ControlJobResponse:
        """Verify the selected paused bytes before authorizing the same job to run."""
        from polisyos.runtime.http.services.control_plane_store import (
            ControlJobExecutionAdmissionError,
        )

        store = self._control_store
        access = store._nl_continuation_actor(
            job_id=job_id, request=request, authorization_proof=authorization_proof, action="resume"
        )
        job = store.get_job(job_id)
        if job is None:
            raise ControlJobExecutionAdmissionError("nl_job_continuation_request_not_admitted")
        scope = store._require_nl_continuation_scope(job, access)
        verified_ref = None
        if job.state == "paused" and job.attempt == request.expected_attempt:
            selection = store.read_paused_nl_job_selection(job)
            if selection.checkpoint_ref != request.checkpoint_ref:
                raise ControlJobExecutionAdmissionError("nl_resume_checkpoint_not_current")
            try:
                self._open_candidate_n5_checkpoint(job, scope, selection)
            except (OSError, TypeError, ValueError) as error:
                raise ControlJobExecutionAdmissionError(
                    "nl_resume_checkpoint_unavailable"
                ) from error
            verified_ref = selection.checkpoint_ref
        queued = store.request_nl_job_resume(
            job_id=job_id,
            request=request,
            authorization_proof=authorization_proof,
            verified_checkpoint=verified_ref,
        )
        return queued.to_response(request_id=request_id)

    def reconcile_completed_generic_initial_observation(
        self,
        *,
        source_job_id: str,
        execution_ref: ArtifactRef,
    ) -> GenericModelInputInitialReconciliationOutcome:
        """Perform explicit trusted internal candidate-history custody only.

        No HTTP mutation or GET side effect invokes this entry. The actual
        configured service and current tenant/cell scope must reconcile old
        completion, source and settlement facts; no producer/worker/current-use
        permission is created. Existing RunDetails exposes the distinct origin.
        """
        from polisyos.runtime.quality.acquisition_evaluation import (
            _reconcile_completed_generic_initial_observation,
        )

        return _reconcile_completed_generic_initial_observation(
            self,
            source_job_id=source_job_id,
            execution_ref=execution_ref,
        )

    def _persist_current_nl_owner_projection(self, context: _ControlNLJobContext) -> None:
        """Persist the current NL worker owner before any branch can terminate."""
        from polisyos.runtime.http.services.control_plane_store import (
            ControlJobExecutionAdmissionError,
            ControlJobLeaseLostError,
        )
        from polisyos.runtime.quality.phase_barriers import (
            _execution_owner_binding_from_admission,
            _validated_execution_owner_binding,
        )

        try:
            admission = self._control_store.current_execution_job_admission()
        except (ControlJobExecutionAdmissionError, ControlJobLeaseLostError) as exc:
            raise ControlJobLeaseLostError("control_job_terminal_admission_not_current") from exc

        original = context.admission
        if (
            admission.job.job_id != original.job.job_id
            or admission.job.job_id != context.job.job_id
            or admission.job.run_id != original.job.run_id
            or admission.job.run_id != context.job.run_id
            or admission.job.requested_execution_profile != original.job.requested_execution_profile
            or admission.job.requested_execution_profile != context.job.requested_execution_profile
            or admission.job.effective_execution_profile != original.job.effective_execution_profile
            or admission.job.effective_execution_profile != context.job.effective_execution_profile
            or admission.attempt != original.attempt
            or admission.attempt != context.job.attempt
            or admission.job.lease_owner != original.job.lease_owner
            or admission.job.lease_owner != context.job.lease_owner
            or admission.scope != original.scope
            or admission.scope != context.execution_scope
        ):
            raise ControlJobLeaseLostError("control_job_terminal_owner_binding_not_current")

        owner_binding = _execution_owner_binding_from_admission(
            admission,
            expected_job_id=context.job.job_id,
            expected_run_id=str(context.job.run_id or ""),
            expected_effective_profile=context.job.effective_execution_profile,
            expected_scope={
                "tenant_id": context.execution_scope.tenant_id,
                "cell_id": context.execution_scope.cell_id,
            },
        )
        if owner_binding is None:
            # Unknown scope can remain candidate-grade. Carry no invented owner.
            return

        progress = admission.job.progress
        persisted_owner = _validated_execution_owner_binding(
            progress.get("execution_owner_binding"),
            expected=owner_binding,
        )
        if persisted_owner is not None:
            return
        if "execution_owner_binding" in progress:
            raise ControlJobLeaseLostError("control_job_terminal_owner_binding_not_current")

        owner_progress = dict(progress)
        owner_progress["state"] = "running"
        owner_progress["execution_owner_binding"] = owner_binding
        self._control_store.update_progress_state(
            job_id=context.job.job_id,
            state="running",
            progress=owner_progress,
            expected_lease_owner=admission.job.lease_owner,
            expected_attempt=admission.attempt,
        )

        try:
            current = self._control_store.current_execution_job_admission()
        except (ControlJobExecutionAdmissionError, ControlJobLeaseLostError) as exc:
            raise ControlJobLeaseLostError("control_job_terminal_admission_not_current") from exc
        current_owner = _execution_owner_binding_from_admission(
            current,
            expected_job_id=context.job.job_id,
            expected_run_id=str(context.job.run_id or ""),
            expected_effective_profile=context.job.effective_execution_profile,
            expected_scope={
                "tenant_id": context.execution_scope.tenant_id,
                "cell_id": context.execution_scope.cell_id,
            },
        )
        persisted_owner = _validated_execution_owner_binding(
            current.job.progress.get("execution_owner_binding"),
            expected=owner_binding,
        )
        if (
            current_owner != owner_binding
            or current.attempt != admission.attempt
            or current.job.lease_owner != admission.job.lease_owner
            or persisted_owner != owner_binding
        ):
            raise ControlJobLeaseLostError("control_job_terminal_owner_binding_not_current")

    def _run_local_paid_methodjob_before_generation(self, context: _ControlNLJobContext) -> None:
        """Recover candidate paid work before publishing an NL generation owner."""
        from polisyos.core.contracts import DataSourceBinding
        from polisyos.runtime.http.resilience import run_guarded_dependency_operation
        from polisyos.runtime.http.services.control_plane_store import ControlJobLeaseLostError

        profile = getattr(self, "_local_paid_methodjob_profile", None)
        binding = context.producer_run_binding
        if (
            profile is None
            or binding is None
            or "execution_owner_binding" in context.admission.job.progress
        ):
            return
        owner = self._llm_producer_settlement_store
        if owner is None:
            raise ValueError("methodjob_provider_settlement_store_unavailable")

        def verify_admission() -> None:
            current = run_guarded_dependency_operation(
                self._control_store,
                lambda: self._control_store.verify_llm_producer_admission(
                    expected=context.admission
                ),
            )
            if "execution_owner_binding" in current.job.progress:
                raise ControlJobLeaseLostError("methodjob_provider_generation_owner_already_bound")
            selected = self._selected_nl_reviewed_factual_measure(context)
            if selected is not None:
                self._verify_nl_reviewed_factual_measure(context, selected, dispatch_only=True)

        raw_source = context.payload.get("data_source")
        data_source = (
            DataSourceBinding.model_validate(raw_source) if raw_source is not None else None
        )
        with owner.producer_run_binding_scope(
            binding, control_job_attempt=context.admission.attempt
        ):
            profile.run_for_admitted_source(
                run_binding=binding,
                data_source=data_source,
                owner=owner,
                cas_root=self._cas_root,
                verify_admission=verify_admission,
                request_limit_usd=(
                    context.budget_usd
                    if context.payload.get("run_budget_usd") is not None
                    else None
                ),
            )

    def _source_context_for_execution(
        self, execution: ControlJobExecutionScope
    ) -> tuple[SourceRetirementService, AccessScope] | None:
        """Bind configured source policy to the job's verified creation identity."""
        from polisyos.core.security import AccessScope, PIIAccessLevel

        service = getattr(self, "_source_retirement", None)
        if (
            service is None
            or execution.status != "established"
            or not execution.actor_authenticated
            or not execution.tenant_id
            or not execution.cell_id
            or not execution.actor_subject
        ):
            return None
        scope = AccessScope(
            tenant_id=execution.tenant_id,
            cell_id=execution.cell_id,
            user_sub=execution.actor_subject,
            principal_type="user",
            roles=frozenset(),
            max_pii_tier=PIIAccessLevel.NONE,
            mfa_verified=False,
        )
        return (service, scope) if service.covers(scope) else None

    def _job_source_binding_for(
        self, execution: ControlJobExecutionScope, raw_source: object
    ) -> dict[str, object] | None:
        """Capture only enrolled source dependencies of the exact selected input."""
        from polisyos.core.contracts import DataSourceBinding

        configured = self._source_context_for_execution(execution)
        if configured is None or raw_source is None:
            return None
        service, scope = configured
        requested = DataSourceBinding.model_validate(raw_source).data_snapshot_ref
        if requested is None:
            return None
        selected = service.worker_selected_ref(requested, scope=scope)
        return service.job_source_binding(selected, scope=scope) if selected else None

    def _require_job_source_binding(
        self,
        execution: ControlJobExecutionScope,
        expected: object,
        *,
        reader_scope: AccessScope | None = None,
    ) -> None:
        """Resolve the recorded selection against the actual reader and current holder."""
        from polisyos.core.canon import to_canonical_bytes
        from polisyos.runtime.http.services.control_plane_store import (
            ControlJobExecutionAdmissionError,
        )
        from polisyos.runtime.http.services.source_retirement import SourceDeliveryRefusedError

        if expected is None:
            return
        configured = self._source_context_for_execution(execution)
        if configured is None or not isinstance(expected, dict):
            raise ControlJobExecutionAdmissionError("control_job_source_binding_unavailable")
        service, actor = configured
        try:
            selected = ArtifactRef.model_validate(expected.get("selected_ref"))
            current = service.job_source_binding(selected, scope=reader_scope or actor)
            if not current or to_canonical_bytes(expected) != to_canonical_bytes(current):
                raise ControlJobExecutionAdmissionError("control_job_source_binding_changed")
        except SourceDeliveryRefusedError as exc:
            raise ControlJobExecutionAdmissionError(str(exc)) from exc
        except (ValueError, TypeError) as exc:
            raise ControlJobExecutionAdmissionError("control_job_source_binding_invalid") from exc

    @contextmanager
    def _guard_nl_source_use(
        self,
        context: _ControlNLJobContext,
        *,
        for_model: bool,
        selected_dependency_refs: tuple[ArtifactRef, ...] = (),
        require_derived_snapshot: bool = False,
    ) -> Iterator[ArtifactRef | None]:
        """Fence one native producer effect using its admitted source selection."""
        from polisyos.core.canon import to_canonical_bytes
        from polisyos.core.contracts import DataSourceBinding
        from polisyos.runtime.http.services.source_retirement import SourceDeliveryRefusedError

        from .nl_pipeline import NaturalLanguagePipelineRefusalError

        raw_source = context.payload.get("data_source")
        configured = self._source_context_for_execution(context.execution_scope)
        owner, _, created = self._control_store._read_control_job_creation_envelope(context.job)
        if owner != context.execution_scope:
            raise NaturalLanguagePipelineRefusalError(
                "nl_source_use_refused", "control_job_source_scope_changed"
            )
        try:
            current = self._job_source_binding_for(owner, raw_source)
            if to_canonical_bytes(current) != to_canonical_bytes(created.get("source_use_binding")):
                raise SourceDeliveryRefusedError("control_job_source_binding_changed")
        except SourceDeliveryRefusedError as exc:
            raise NaturalLanguagePipelineRefusalError("nl_source_use_refused", str(exc)) from exc
        if configured is None or raw_source is None:
            yield None
            return

        service, scope = configured
        requested = DataSourceBinding.model_validate(raw_source).data_snapshot_ref
        if requested is None:
            yield None
            return
        with ExitStack() as stack:
            try:
                selected = service.worker_selected_ref(requested, scope=scope)
                if selected is not None:
                    stack.enter_context(
                        service.hold_current_deliveries(
                            (selected, *selected_dependency_refs),
                            scope=scope,
                            effect="model" if for_model else "derive",
                        )
                    )
                    # Measured search consumes derived Fabric data. A directly
                    # bound original must go through its private snapshot reader.
                    if (
                        require_derived_snapshot
                        and service.original_source_use(selected, scope=scope) is not None
                    ):
                        raise SourceDeliveryRefusedError(
                            "nl_measured_snapshot_original_not_supported"
                        )
            except SourceDeliveryRefusedError as exc:
                raise NaturalLanguagePipelineRefusalError(
                    "nl_source_use_refused", str(exc)
                ) from exc
            yield selected

    def _selected_nl_reviewed_factual_measure(
        self, context: _ControlNLJobContext
    ) -> tuple[SourceClaimReadProfile, ReviewedFactualMeasureRunSelection] | None:
        """Fence the configured frame selection before any candidate producer call."""
        from polisyos.runtime.quality.problem_framing import (
            FRAMING_CONTEXT_KEY,
            ProblemFramingSelectionRequest,
        )

        profile = getattr(self, "_reviewed_source_claims", None)
        if profile is None or FRAMING_CONTEXT_KEY not in context.compiler_context:
            return None
        try:
            framing = ProblemFramingSelectionRequest.model_validate(
                context.compiler_context[FRAMING_CONTEXT_KEY]
            )
        except ValueError:
            # Let the framing owner classify an unreadable request on its normal path.
            return None
        slot = (str(framing.revision_ref.artifact_id), framing.frame_id)
        selection = next(
            (item for item in profile.run_selections if item.framing_slot == slot), None
        )
        if selection is None:
            return None
        from polisyos.core.contracts import DataSourceBinding
        from polisyos.runtime.http.authorization import CANONICAL_ROLE_AUTHORIZATION_SOURCE
        from polisyos.runtime.http.permissions import RuntimePermission
        from polisyos.runtime.http.services.control_plane_store import (
            ControlJobExecutionAdmissionError,
        )

        from .job_attempt_publication import _validate_nl_authorization_receipt
        from .nl_pipeline import NaturalLanguagePipelineRefusalError

        try:
            scope, _, _ = self._control_store._read_control_job_creation_envelope(
                context.job, expected_actor_issuer_sha256=selection.actor_issuer_sha256
            )
            permission = _validate_nl_authorization_receipt(
                context.payload.get("nl_authorization_receipt")
            )["permission_snapshot"]
            raw_source = context.payload.get("data_source")
            requested = DataSourceBinding.model_validate(raw_source).data_snapshot_ref
            claim = selection.claim
            if (
                (scope.tenant_id, scope.cell_id, scope.actor_subject)
                != (claim.tenant_id, claim.cell_id, claim.subject)
                or scope != context.execution_scope
                or scope.status != "established"
                or not scope.actor_authenticated
                or permission["subject"] != scope.actor_subject
                or permission["tenant_id"] != scope.tenant_id
                or set(permission["roles"]) != set(scope.actor_roles)
                or permission["authorization_source"] != CANONICAL_ROLE_AUTHORIZATION_SOURCE
                or RuntimePermission.RUNS_REVIEW.value not in permission["granted_permissions"]
                or context.job.effective_execution_profile != "dev"
                or context.intent_band is not ExecutionIntentBand.CANDIDATE_ONLY
                or framing != selection.framing
                or requested != selection.data_snapshot_ref
            ):
                raise ValueError("reviewed_factual_measure_selection_changed")
        except (ControlJobExecutionAdmissionError, ValueError) as exc:
            raise NaturalLanguagePipelineRefusalError(
                "nl_source_use_refused", "The reviewed factual input selection is unavailable."
            ) from exc
        return profile, selection

    def _verify_nl_reviewed_factual_measure(
        self,
        context: _ControlNLJobContext,
        selected: tuple[SourceClaimReadProfile, ReviewedFactualMeasureRunSelection],
        proposal: N4CandidateProposalExecution | None = None,
        *,
        dispatch_only: bool = False,
    ) -> ArtifactRef | None:
        """Verify reviewed evidence for admission, dispatch or candidate attachment."""
        from polisyos.core.artifacts import ArtifactOwnershipError
        from polisyos.fabric import SourceAccessRefusal
        from polisyos.runtime.http.services.adapters.core_run import derive_control_job_core_run_id
        from polisyos.runtime.http.services.reviewed_source_claims import (
            attach_reviewed_factual_measure,
            require_current_reviewed_source_rights,
            require_reviewed_factual_measure,
        )

        from .nl_pipeline import NaturalLanguagePipelineRefusalError

        configured = self._source_context_for_execution(context.execution_scope)
        core = context.core_run_context
        job = context.job
        if (
            configured is None
            or core is None
            or job.run_id is None
            or core.run_manifest.run_id
            != derive_control_job_core_run_id(
                job_id=job.job_id, control_run_id=job.run_id, attempt=context.admission.attempt
            )
        ):
            raise NaturalLanguagePipelineRefusalError(
                "nl_source_use_refused", "The reviewed factual input has no owned Core run."
            )
        owner, scope = configured
        profile, selection = selected
        try:
            if dispatch_only:
                require_current_reviewed_source_rights(profile, selection, owner=owner, scope=scope)
            elif proposal is None:
                require_reviewed_factual_measure(
                    profile,
                    selection,
                    owner=owner,
                    scope=scope,
                    question=str(context.payload.get("request") or ""),
                )
            else:
                self._control_store.verify_llm_producer_admission(expected=context.admission)
                if self._selected_nl_reviewed_factual_measure(context) != selected:
                    raise SourceAccessRefusal("reviewed_factual_measure_selection_changed")
                return attach_reviewed_factual_measure(
                    profile,
                    selection,
                    owner=owner,
                    scope=scope,
                    problem=proposal.design_problem,
                    control_run_id=job.run_id,
                    job_id=job.job_id,
                    core=core,
                )
        except ArtifactOwnershipError as exc:
            raise NaturalLanguagePipelineRefusalError(
                "nl_source_use_refused", "The reviewed factual input owner is unavailable."
            ) from exc
        except SourceAccessRefusal as exc:
            raise NaturalLanguagePipelineRefusalError(
                "nl_source_use_refused",
                f"The reviewed factual input is unavailable ({exc.reason}).",
            ) from exc
        except (OSError, ValueError) as exc:
            raise NaturalLanguagePipelineRefusalError(
                "nl_source_use_refused", "The reviewed factual input is unavailable."
            ) from exc
        return None

    def _reopen_capacity_source(
        self,
        context: _ControlNLJobContext,
        reopen: CapacityCandidateReopen,
        framing: ProblemFramingSelectionRequest,
        snapshot_ref: ArtifactRef,
    ) -> TerminalCoreRunSource:
        """Join an exact measured handoff to its authenticated completed attempt."""
        from polisyos.core.artifacts import artifact_ref_identity_key
        from polisyos.core.contracts.control import DataSourceBinding
        from polisyos.runtime.http.services.adapters.core_run import (
            load_completed_control_job_core_run_source,
            load_terminal_core_run_source,
        )
        from polisyos.runtime.quality.capacity_candidate_handoff import (
            CAPACITY_CANDIDATE_HANDOFF_KIND,
        )
        from polisyos.runtime.quality.problem_framing import (
            FRAMING_CONTEXT_KEY,
            ProblemFramingSelectionRequest,
        )

        from .job_attempt_publication import _validate_nl_request_snapshot

        scope = context.execution_scope
        ref = reopen.handoff_ref
        if (
            not scope.tenant_id
            or not scope.cell_id
            or not scope.actor_subject
            or ref.kind != CAPACITY_CANDIDATE_HANDOFF_KIND
            or ref.media_type != "application/json"
            or not ref.manifest_profile_sha256
        ):
            raise ValueError("capacity_candidate_reopen_identity_missing")
        selected = load_terminal_core_run_source(
            store=self._artifact_store,
            core_runs_root=self._core_runs_root,
            run_id=reopen.run_id,
        )
        job_id = selected.manifest.control_job_id
        if (
            not job_id
            or (selected.tenant_id, selected.cell_id) != (scope.tenant_id, scope.cell_id)
            or ref not in selected.manifest.outputs
            or artifact_ref_identity_key(snapshot_ref)
            not in {artifact_ref_identity_key(item) for item in selected.manifest.inputs}
        ):
            raise ValueError("capacity_candidate_reopen_terminal_changed")
        parent = self._control_store.get_job(job_id)
        if (
            parent is None
            or not parent.run_id
            or parent.submitted_by != scope.actor_subject
            or parent.effective_execution_profile != "dev"
            or parent.progress.get("capacity_candidate_handoff_ref") != ref.model_dump(mode="json")
            or parent.progress.get("execution_intent_band") != "candidate_only"
        ):
            raise ValueError("capacity_candidate_reopen_owner_missing")
        owner = self._control_store.historical_completed_job_execution_scope(
            job_id=job_id, expected_run_id=parent.run_id
        )
        if (
            owner.status != "established"
            or not owner.actor_authenticated
            or (owner.tenant_id, owner.cell_id, owner.actor_subject)
            != (scope.tenant_id, scope.cell_id, scope.actor_subject)
        ):
            raise ValueError("capacity_candidate_reopen_scope_changed")
        terminal = load_completed_control_job_core_run_source(
            store=self._artifact_store,
            core_runs_root=self._core_runs_root,
            job=parent,
            expected_control_run_id=parent.run_id,
            tenant_id=scope.tenant_id,
            cell_id=scope.cell_id,
        )
        if terminal.run_id != reopen.run_id or terminal.manifest_ref != selected.manifest_ref:
            raise ValueError("capacity_candidate_reopen_attempt_changed")
        payload = self._load_control_nl_job_payload(parent)
        receipt = payload.get("nl_authorization_receipt")
        if not isinstance(receipt, dict):
            raise ValueError("capacity_candidate_reopen_receipt_missing")
        _validate_nl_request_snapshot(payload, receipt)
        prior_context = payload.get("context")
        if (
            not isinstance(prior_context, dict)
            or payload.get("request") != context.payload.get("request")
            or ProblemFramingSelectionRequest.model_validate(prior_context[FRAMING_CONTEXT_KEY])
            != framing
            or DataSourceBinding.model_validate(payload.get("data_source")).data_snapshot_ref
            != snapshot_ref
        ):
            raise ValueError("capacity_candidate_reopen_request_changed")
        created = self._control_store.get_job_created_event_payload(parent.job_id)
        if not isinstance(created, dict):
            raise ValueError("capacity_candidate_reopen_creation_missing")
        self._require_job_source_binding(owner, created.get("source_use_binding"))
        return terminal

    def _select_nl_capacity_candidate(
        self, context: _ControlNLJobContext
    ) -> _CapacityCandidateInput | None:
        from polisyos.core.contracts.control import DataSourceBinding
        from polisyos.runtime.quality.problem_framing import (
            CAPACITY_CANDIDATE_CONTEXT_KEY,
            FRAMING_CONTEXT_KEY,
            ProblemFramingRepository,
            ProblemFramingSelectionRequest,
        )

        from .nl_pipeline import NaturalLanguagePipelineRefusalError

        raw_context = context.payload.get("context")
        if not isinstance(raw_context, dict) or CAPACITY_CANDIDATE_CONTEXT_KEY not in raw_context:
            return None
        from polisyos.runtime.quality.capacity_candidate_handoff import (
            CapacityCandidatePreparation,
            CapacityCandidateReopen,
            CapacityCandidateSelection,
            prepare_measured_capacity_candidate,
            read_capacity_candidate_projection,
            resolve_capacity_candidate_comparison,
        )

        scope = context.execution_scope
        try:
            if (
                context.intent_band is not ExecutionIntentBand.CANDIDATE_ONLY
                or context.job.effective_execution_profile != "dev"
                or scope.status != "established"
                or not scope.actor_authenticated
                or not scope.tenant_id
                or not scope.cell_id
            ):
                raise ValueError("capacity_candidate_scope_not_established")
            raw_candidate = raw_context[CAPACITY_CANDIDATE_CONTEXT_KEY]
            preparation = (
                CapacityCandidatePreparation.model_validate(raw_candidate)
                if isinstance(raw_candidate, dict)
                and raw_candidate.get("mode") == "prepare_measured_v1"
                else None
            )
            reopen = (
                CapacityCandidateReopen.model_validate(raw_candidate)
                if isinstance(raw_candidate, dict)
                and raw_candidate.get("mode") == "reopen_measured_v1"
                else None
            )
            selection = (
                None
                if preparation is not None or reopen is not None
                else CapacityCandidateSelection.model_validate(raw_candidate)
            )
            framing = ProblemFramingSelectionRequest.model_validate(
                raw_context[FRAMING_CONTEXT_KEY]
            )
            snapshot_ref = DataSourceBinding.model_validate(
                context.payload.get("data_source")
            ).data_snapshot_ref
            if not isinstance(snapshot_ref, ArtifactRef):
                raise ValueError("capacity_candidate_snapshot_required")
            prior = None
            if reopen is not None:
                prior = self._reopen_capacity_source(context, reopen, framing, snapshot_ref)
                selected_dependency_refs = (reopen.handoff_ref,)
            elif preparation is not None:
                revision = (
                    ProblemFramingRepository(self._artifact_store)
                    .read(
                        framing.revision_ref,
                        tenant_id=scope.tenant_id,
                        cell_id=scope.cell_id,
                    )
                    .revision
                )
                if (
                    revision.actor_subject != scope.actor_subject
                    or revision.submission.question != context.payload.get("request")
                ):
                    raise ValueError("capacity_candidate_framing_actor_or_question_changed")
                frame = next(
                    (row for row in revision.submission.frames if row.frame_id == framing.frame_id),
                    None,
                )
                if frame is None or frame.capacity_profile is None:
                    raise ValueError("capacity_candidate_frame_parameters_missing")
                selected_dependency_refs = (
                    preparation.model_ref,
                    *frame.capacity_profile.observed_inputs.values(),
                )
            else:
                if selection is None:
                    raise ValueError("capacity_candidate_selection_missing")
                selected_dependency_refs = (selection.search_ref,)
            with self._guard_nl_source_use(
                context,
                for_model=preparation is not None or reopen is not None,
                require_derived_snapshot=preparation is not None or reopen is not None,
                selected_dependency_refs=selected_dependency_refs,
            ) as guarded_snapshot_ref:
                if preparation is not None or reopen is not None:
                    from polisyos.core.artifacts import artifact_ref_identity_key

                    if guarded_snapshot_ref is None or artifact_ref_identity_key(
                        guarded_snapshot_ref
                    ) != artifact_ref_identity_key(snapshot_ref):
                        raise ValueError("capacity_candidate_snapshot_changed")
                revision = (
                    ProblemFramingRepository(self._artifact_store)
                    .read(
                        framing.revision_ref,
                        tenant_id=scope.tenant_id,
                        cell_id=scope.cell_id,
                    )
                    .revision
                )
                if (
                    revision.actor_subject != scope.actor_subject
                    or revision.submission.question != context.payload.get("request")
                ):
                    raise ValueError("capacity_candidate_framing_actor_or_question_changed")
                if reopen is not None:
                    if prior is None:
                        raise ValueError("capacity_candidate_reopen_source_missing")
                    record, basis = read_capacity_candidate_projection(
                        self._artifact_store, prior, reopen.handoff_ref
                    )
                    if (
                        basis.mode != "declared_inputs_matched"
                        or not basis.measured_input_count
                        or record.framing_revision_ref != framing.revision_ref
                        or record.frame_id != framing.frame_id
                        or record.frame_scope_ref != framing.frame_scope_ref
                        or artifact_ref_identity_key(record.data_snapshot_ref)
                        != artifact_ref_identity_key(snapshot_ref)
                    ):
                        raise ValueError("capacity_candidate_reopen_basis_changed")
                    selection = CapacityCandidateSelection(
                        search_ref=record.search_ref, selected_program_id=record.selected_program_id
                    )
                elif preparation is not None:
                    selection = prepare_measured_capacity_candidate(
                        self._artifact_store,
                        preparation=preparation,
                        framing=framing,
                        snapshot_ref=snapshot_ref,
                        tenant_id=scope.tenant_id,
                        cell_id=scope.cell_id,
                    )
                else:
                    if selection is None:
                        raise ValueError("capacity_candidate_selection_missing")
                    resolve_capacity_candidate_comparison(
                        self._artifact_store,
                        selection=selection,
                        framing=framing,
                        snapshot_ref=snapshot_ref,
                        tenant_id=scope.tenant_id,
                        cell_id=scope.cell_id,
                    )
        except (KeyError, OSError, TypeError, ValueError) as exc:
            raise NaturalLanguagePipelineRefusalError(
                "nl_capacity_candidate_not_admitted",
                "The selected capacity search does not reconcile with this question and source.",
            ) from exc
        context.compiler_context.pop(CAPACITY_CANDIDATE_CONTEXT_KEY, None)
        candidate_context = context.compiler_context.get("candidate_context")
        if isinstance(candidate_context, dict):
            candidate_context.pop(CAPACITY_CANDIDATE_CONTEXT_KEY, None)
        return _CapacityCandidateInput(
            selection, framing, snapshot_ref, reopen.handoff_ref if reopen is not None else None
        )

    def _resolve_program_review_choice(
        self,
        *,
        choice: ProgramReviewChoice,
        request_snapshot: object,
        tenant_id: str,
        cell_id: str,
        actor_subject: str,
    ) -> ProgramReviewSource:
        """Reopen a completed, actor-owned review for the identical planning request."""
        from polisyos.core.canon import to_canonical_bytes
        from polisyos.runtime.http.services.adapters.core_run import (
            load_completed_control_job_core_run_source,
        )
        from polisyos.runtime.quality.program_review_source import (
            PROGRAM_CHOICE_KEY,
            read_program_review_source,
        )

        from .job_attempt_publication import _validate_nl_request_snapshot

        if not all((tenant_id, cell_id, actor_subject)) or not isinstance(request_snapshot, dict):
            raise ValueError("program_choice_owner_missing")
        request = request_snapshot.get("request")
        if not isinstance(request, dict) or not isinstance(request.get("context"), dict):
            raise ValueError("program_choice_request_missing")
        original_context = dict(request["context"])
        declared = original_context.pop(PROGRAM_CHOICE_KEY, None)
        if to_canonical_bytes(declared) != to_canonical_bytes(choice.model_dump(mode="json")):
            raise ValueError("program_choice_request_mismatch")
        original_snapshot = {
            **request_snapshot,
            "request": {**request, "context": original_context},
        }
        parent = self._control_store.get_job(choice.parent_job_id)
        if (
            parent is None
            or parent.job_id != choice.parent_job_id
            or parent.kind != "natural_language_run"
            or parent.state != "completed"
            or not parent.run_id
            or parent.submitted_by != actor_subject
            or parent.effective_execution_profile != "dev"
            or parent.progress.get("stage") != "program_composition_review"
            or parent.progress.get("execution_intent_band") != "candidate_only"
            or parent.progress.get("program_review_ref")
            != choice.review_ref.model_dump(mode="json")
        ):
            raise ValueError("program_choice_parent_unavailable")
        scope = self._control_store.historical_completed_job_execution_scope(
            job_id=parent.job_id, expected_run_id=parent.run_id
        )
        if (
            scope.status != "established"
            or not scope.actor_authenticated
            or (scope.tenant_id, scope.cell_id, scope.actor_subject)
            != (tenant_id, cell_id, actor_subject)
        ):
            raise ValueError("program_choice_parent_scope_changed")
        payload = self._load_control_nl_job_payload(parent)
        receipt = payload.get("nl_authorization_receipt")
        if not isinstance(receipt, dict):
            raise ValueError("program_choice_parent_authorization_missing")
        _validate_nl_request_snapshot(payload, receipt)
        if to_canonical_bytes(payload.get("nl_request_snapshot")) != to_canonical_bytes(
            original_snapshot
        ):
            raise ValueError("program_choice_request_changed")
        created = self._control_store.get_job_created_event_payload(parent.job_id)
        if not isinstance(created, dict):
            raise ValueError("program_choice_parent_creation_missing")
        self._require_job_source_binding(scope, created.get("source_use_binding"))
        terminal = load_completed_control_job_core_run_source(
            store=self._artifact_store,
            core_runs_root=self._core_runs_root,
            job=parent,
            expected_control_run_id=parent.run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        if terminal.manifest.outputs != [choice.review_ref] or (
            terminal.manifest.execution_profile != parent.effective_execution_profile
        ):
            raise ValueError("program_choice_terminal_mismatch")
        source = read_program_review_source(
            self._artifact_store,
            choice.review_ref,
            job_id=parent.job_id,
            run_id=parent.run_id,
            core_run_id=terminal.run_id,
            attempt=parent.attempt,
            tenant_id=tenant_id,
            cell_id=cell_id,
            raw_request=request["request"],
        )
        choice.require_complete(source)
        return source

    def _read_program_selection_progress(
        self,
        record: ControlJobRecord,
        scope: ControlJobExecutionScope,
        payload: dict[str, object],
        *,
        selected: ArtifactRef,
        core_run_id: str,
    ) -> dict[str, object]:
        """Recompute a whole-option view from both runs, never from cached progress."""
        from polisyos.runtime.quality.program_review_source import (
            PROGRAM_CHOICE_KEY,
            ProgramReviewChoice,
            read_program_selection_source,
        )

        from .job_attempt_publication import _validate_nl_request_snapshot

        raw_context = payload.get("context")
        receipt = payload.get("nl_authorization_receipt")
        question = payload.get("request")
        if (
            not isinstance(raw_context, dict)
            or not isinstance(receipt, dict)
            or not isinstance(question, str)
            or record.effective_execution_profile != "dev"
            or not record.run_id
            or not scope.actor_authenticated
            or not scope.actor_subject
            or not scope.tenant_id
            or not scope.cell_id
            or scope.actor_subject != record.submitted_by
        ):
            raise ValueError("program_selection_scope_invalid")
        _validate_nl_request_snapshot(payload, receipt)
        choice = ProgramReviewChoice.model_validate(raw_context.get(PROGRAM_CHOICE_KEY))
        parent = self._resolve_program_review_choice(
            choice=choice,
            request_snapshot=payload.get("nl_request_snapshot"),
            actor_subject=scope.actor_subject,
            tenant_id=scope.tenant_id,
            cell_id=scope.cell_id,
        )
        source = read_program_selection_source(
            self._artifact_store,
            selected,
            choice=choice,
            parent=parent,
            actor_subject=scope.actor_subject,
            job_id=record.job_id,
            run_id=record.run_id,
            core_run_id=core_run_id,
            attempt=record.attempt,
            tenant_id=scope.tenant_id,
            cell_id=scope.cell_id,
            raw_request=question,
        )
        return {
            "program_selection_status": "selected_for_planning",
            "program_selection_authority_purpose": source.authority_purpose,
            "program_selection_ref": selected.model_dump(mode="json"),
            "program_selection_choice": source.choice.model_dump(mode="json"),
            "program_selection_relation": parent.review.relation,
            "program_selection_levers": [
                lever.model_dump(mode="json") for lever in source.selected_levers
            ],
        }

    def _complete_nl_program_choice(
        self,
        context: _ControlNLJobContext,
        choice: ProgramReviewChoice,
    ) -> None:
        """Keep an explicit whole option in a distinct planning run, with no model call."""
        from polisyos.runtime.quality.program_review_source import write_program_selection_source

        scope, job = context.execution_scope, context.job
        request = context.payload.get("request")
        if (
            context.intent_band is not ExecutionIntentBand.CANDIDATE_ONLY
            or job.effective_execution_profile != "dev"
            or scope.status != "established"
            or not scope.actor_authenticated
            or not scope.tenant_id
            or not scope.cell_id
            or not scope.actor_subject
            or not job.run_id
            or not context.core_run_id
            or not isinstance(request, str)
        ):
            raise ValueError("program_choice_candidate_scope_required")
        self._require_current_generation_job_attempt(job)
        with self._nl_producer_scope(context, data_source=None, planning_only=True):
            parent = self._resolve_program_review_choice(
                choice=choice,
                request_snapshot=context.payload.get("nl_request_snapshot"),
                tenant_id=scope.tenant_id,
                cell_id=scope.cell_id,
                actor_subject=scope.actor_subject,
            )
            ref = write_program_selection_source(
                self._artifact_store,
                choice=choice,
                parent=parent,
                actor_subject=scope.actor_subject,
                job_id=job.job_id,
                run_id=job.run_id,
                core_run_id=context.core_run_id,
                attempt=job.attempt,
                tenant_id=scope.tenant_id,
                cell_id=scope.cell_id,
                raw_request=request,
            )
        self._publish_program_planning_result(context, ref, selection=True)

    def _execute_control_nl_job(
        self, context: _ControlNLJobContext
    ) -> CompiledRecursiveGenerationCycleRun | None:
        """Compile one admitted NL job and persist any terminal candidate lane."""
        from polisyos.runtime.quality.program_review_source import (
            PROGRAM_CHOICE_KEY,
            ProgramReviewChoice,
        )

        raw_context = context.payload.get("context")
        if isinstance(raw_context, dict) and PROGRAM_CHOICE_KEY in raw_context:
            choice = ProgramReviewChoice.model_validate(raw_context[PROGRAM_CHOICE_KEY])
            self._persist_current_nl_owner_projection(context)
            with self._guard_nl_source_use(
                context, for_model=False, selected_dependency_refs=(choice.review_ref,)
            ):
                self._complete_nl_program_choice(context, choice)
            return None
        capacity_candidate = self._select_nl_capacity_candidate(context)
        reviewed_factual_measure = self._selected_nl_reviewed_factual_measure(context)
        resume = None
        if context.job.attempt > 1:
            selection = self._control_store.current_nl_job_resume_selection()
            if selection is not None:
                if context.intent_band is not ExecutionIntentBand.SIMULATE_ONLY_ATTEMPT:
                    raise ValueError("candidate_n5_resume_intent_changed")
                checkpoint, selected, planning_source = self._open_candidate_n5_checkpoint(
                    context.job, context.execution_scope, selection
                )
                resume = _NLCandidateN5Resume(
                    composition=checkpoint.composition,
                    replay=_ConfiguredCandidateN5Replay(
                        n4_source_ref=checkpoint.n4_source_ref,
                        source=selected.source,
                        simulation=checkpoint.simulation,
                        schedule=checkpoint.schedule,
                        grounding=checkpoint.selected_grounding,
                        summary=checkpoint.candidate_summary,
                    ),
                    planning_source=planning_source,
                )
                del selected
                self._control_store.claim_nl_job_resume(selection)
        try:
            with self._guard_nl_source_use(context, for_model=True):
                pass
            if reviewed_factual_measure is not None:
                self._verify_nl_reviewed_factual_measure(context, reviewed_factual_measure)
            if resume is None:
                self._run_local_paid_methodjob_before_generation(context)
        finally:
            self._persist_current_nl_owner_projection(context)
        try:
            compiled = (
                self._compile_control_nl_job(context, candidate_n5_resume=resume)
                if resume is not None
                else self._compile_control_nl_job(context)
            )
        except _PauseAfterCandidateN5 as pause:
            # Producer scopes close before releasing the worker lease. The
            # candidate's original Core trace still has no terminal output.
            if context.core_run_context is None:
                raise ValueError("nl_pause_originating_core_run_unavailable") from pause
            with self._guard_nl_source_use(context, for_model=False):
                context.core_run_context.suspend_for_resume()
                parked = self._control_store.pause_nl_job_at_n5_checkpoint(
                    operation_sha256=pause.operation_sha256, checkpoint_ref=pause.ref
                )
                self._read_paused_candidate_n5_checkpoint(parked)
            return None
        except Exception as error:
            from .job_attempt_publication import _clear_original_error_candidate_progress

            _clear_original_error_candidate_progress(error)
            if getattr(error, "code", None) == "nl_source_use_refused":
                raise
            try:
                self._preserve_failed_nl_candidate_n5(context, error=error)
            except Exception as preservation_error:
                # Preservation cannot replace the real execution failure.
                import logging

                logging.getLogger(__name__).debug(
                    "Failed N5 output preservation was not established: %s", preservation_error
                )
                from polisyos.runtime.quality.generation_cycle import (
                    _completed_n5_failure_from_exception,
                )

                from .job_attempt_publication import _attach_original_error_candidate_progress

                try:
                    if _completed_n5_failure_from_exception(error) is not None:
                        # Expose the failed preservation without leaking foreign
                        # artifact diagnostics or substituting it for the primary.
                        _attach_original_error_candidate_progress(
                            error,
                            job=context.job,
                            execution_scope=context.execution_scope,
                            progress={
                                "state": "failed",
                                "phase": "generation_cycle_partial_preservation",
                                "runtime_state": "candidate_only",
                                "run_id": context.job.run_id,
                                "job_id": context.job.job_id,
                                "attempt": context.job.attempt,
                                "partial_candidate_simulation": {
                                    "artifact_status": "not_established",
                                    "limitation_code": "partial_n5_preservation_not_established",
                                    "publication_authority": False,
                                },
                                "failure": {
                                    "code": str(
                                        getattr(error, "code", None)
                                        or "generation_cycle_late_stage_failed"
                                    ),
                                    "exception_type": type(error).__name__,
                                    "message": str(error),
                                },
                            },
                        )
                except Exception as diagnostic_error:
                    logging.getLogger(__name__).debug(
                        "Could not attach candidate failure diagnostic: %s", diagnostic_error
                    )
            raise
        reviewed_input_ref = None
        if reviewed_factual_measure is not None:
            from polisyos.runtime.quality.design_generation import DesignGenerationOrganRun

            from .nl_pipeline import NaturalLanguagePipelineRefusalError

            if not isinstance(compiled, N4CandidateProposalExecution):
                raise NaturalLanguagePipelineRefusalError(
                    "nl_source_use_refused",
                    "The reviewed factual input requires an owned framed candidate.",
                )
            # A terminal N4 refusal keeps its error manifest and has no proposal
            # output to which a verified input can be attached.
            if not isinstance(compiled.proposal, DesignGenerationOrganRun):
                # Finish the reviewed input effect before the ordinary source
                # fence below acquires the same journal for publication.
                reviewed_input_ref = self._verify_nl_reviewed_factual_measure(
                    context, reviewed_factual_measure, compiled
                )
        dependency_refs = (
            capacity_candidate.dependency_refs if capacity_candidate is not None else ()
        )
        if reviewed_input_ref is not None:
            dependency_refs = (*dependency_refs, reviewed_input_ref)
        with self._guard_nl_source_use(
            context,
            for_model=False,
            selected_dependency_refs=dependency_refs,
        ):
            if isinstance(compiled, ProgramCompositionReviewExecution):
                self._complete_nl_program_review(context, compiled)
                return None
            if isinstance(compiled, N4CandidateScenarioProposalOnlyExecution):
                self._complete_nl_scenario_proposal_only(context, compiled)
                return None
            if isinstance(compiled, N4CandidateProposalExecution):
                self._complete_nl_candidate_proposal(
                    context, compiled, capacity_candidate=capacity_candidate
                )
                return None
            if context.intent_band in {
                ExecutionIntentBand.CANDIDATE_ONLY,
                ExecutionIntentBand.DATA_TRUST_REQUIRED,
            }:
                self._complete_nl_candidate_only_result(context)
                return None
            if context.intent_band is ExecutionIntentBand.SIMULATE_ONLY_ATTEMPT:
                self._complete_nl_simulation_result(context, compiled)
                return None
        return compiled

    def _reopen_owned_candidate_n5_completion(
        self,
        context: _ControlNLJobContext,
        *,
        completion: _GenerationCycleN5Completion,
        require_completed_work: bool = False,
    ) -> tuple[CandidateSimulationExecutionV5, tuple[ArtifactRef, ...]]:
        """Reconcile enclosing facts with the canonical scoped V5 artifact owner."""
        from polisyos.runtime.quality.candidate_simulation import (
            CandidateSimulationExecutionV5,
            CandidateSimulationN5InputV5,
        )
        from polisyos.runtime.quality.cycle_substrate import (
            VerifiedNLJobScope,
            cycle_job_design_problem_ref,
        )
        from polisyos.runtime.quality.generation_source import (
            GenerationSourceRepository,
            N4CandidateScenarioSourceRecordV2,
            N4CandidateScenarioSourceRecordV3,
        )

        job, scope = context.job, context.execution_scope
        verified = completion.verified_scope
        if (
            type(verified) is not VerifiedNLJobScope
            or not verified._was_issued_by_verified_nl_execution_owner
            or context.verified_nl_job_scope is None
            or verified != context.verified_nl_job_scope
            or (verified.job_id, verified.run_id, verified.tenant_id, verified.cell_id)
            != (job.job_id, job.run_id, scope.tenant_id, scope.cell_id)
            or verified.attempt != job.attempt
            or verified.worker_id != job.lease_owner
            or completion.problem.nl_provenance.raw_request
            != str(context.payload.get("request") or "")
            or context.core_run_context is None
            or context.core_run_id is None
        ):
            raise ValueError("generation_cycle_partial_n5_scope_not_established")
        self._persist_current_nl_owner_projection(context)
        repository = GenerationSourceRepository(self._artifact_store)
        expected_scope = {
            "expected_run_id": str(job.run_id),
            "expected_job_id": job.job_id,
            "expected_tenant_id": scope.tenant_id,
            "expected_cell_id": scope.cell_id,
        }
        resolved = repository._read_candidate_simulation_v5_numerical_output(
            ref=completion.execution_ref, **expected_scope
        )
        execution, input_record = resolved.execution, resolved.input_record
        if (
            type(execution) is not CandidateSimulationExecutionV5
            or type(input_record) is not CandidateSimulationN5InputV5
            or execution.n5_input_ref != completion.input_ref
            or execution.n4_source_ref != completion.n4_source_ref
            or execution.context_job_ref != completion.context_job_ref
            or execution.n5_result_ref != completion.result_ref
            or execution.original_candidate_id != completion.candidate_id
            or execution.original_candidate_hash != completion.candidate_hash
            or execution.world_model_record_hash != completion.world_model_record_hash
            or execution.problem_ref != cycle_job_design_problem_ref(completion.problem)
            or input_record.materialization.problem_ref != execution.problem_ref
        ):
            raise ValueError("generation_cycle_partial_n5_execution_join_mismatch")
        source = resolved.source
        if (
            type(source)
            not in {N4CandidateScenarioSourceRecordV2, N4CandidateScenarioSourceRecordV3}
            or source.problem != completion.problem
            or source.candidate is None
            or source.candidate.candidate_id != completion.candidate_id
            or source.candidate.atom.content_hash != completion.candidate_hash
            or source.profile != input_record.profile
        ):
            raise ValueError("generation_cycle_partial_n5_source_join_mismatch")
        retained_refs = (
            completion.execution_ref,
            completion.input_ref,
            completion.n4_source_ref,
            completion.result_ref,
        )
        if any(ref.manifest_profile_sha256 is None for ref in retained_refs):
            raise ValueError("generation_cycle_partial_n5_selected_view_missing")
        if require_completed_work:
            work = resolved.result.physical_work_observations
            if not work or any(item.status != "completed" for item in work):
                raise ValueError("nl_pause_n5_physical_completion_not_established")
        return execution, retained_refs

    def _pause_after_candidate_n5(
        self,
        context: _ControlNLJobContext,
        cut: _CandidateN5Cut,
        composition: _CandidateN5Composition,
        /,
    ) -> None:
        """Prepare exact persisted candidate evidence while the producing attempt is live."""
        from polisyos.core.artifacts import read_core_json_artifact
        from polisyos.runtime.http.services.control_plane_store import _NL_N5_CHECKPOINT_KIND
        from polisyos.runtime.quality.generation_cycle import _scheduler_allows_candidate_n5

        completion, schedule = cut.completion, cut.schedule
        selected_grounding, candidate_summaries = cut.selected_grounding, cut.candidate_summaries
        if (
            context.intent_band is not ExecutionIntentBand.SIMULATE_ONLY_ATTEMPT
            or completion.cycle_index != 0
            or len(candidate_summaries) != 1
        ):
            return
        operation = self._control_store.current_nl_job_pause_request()
        if operation is None:
            return
        (summary,) = candidate_summaries
        job, scope = context.job, context.execution_scope
        if (
            context.core_run_id is None
            or not job.payload_ref
            or not context.capability_manifest_ref
            or not scope.actor_subject
            or not job.lease_owner
            or type(schedule) is not SchedulingDecision
            or schedule.candidate_id != completion.candidate_id
            or not _scheduler_allows_candidate_n5(schedule, configured=True)
            or selected_grounding.candidate_id != completion.candidate_id
            or (summary.candidate_id, summary.content_hash, summary.cycle_index)
            != (completion.candidate_id, completion.candidate_hash, completion.cycle_index)
        ):
            raise ValueError("nl_pause_n5_checkpoint_basis_not_established")
        execution, refs = self._reopen_owned_candidate_n5_completion(
            context, completion=completion, require_completed_work=True
        )
        verified = completion.verified_scope
        checkpoint = _CandidateSimulationCheckpoint(
            job_id=job.job_id,
            run_id=verified.run_id,
            tenant_id=verified.tenant_id,
            cell_id=verified.cell_id,
            actor_sha256=hashlib.sha256(scope.actor_subject.encode("utf-8")).hexdigest(),
            originating_attempt=job.attempt,
            lease_owner=job.lease_owner,
            pause_operation_sha256=operation,
            payload_ref=job.payload_ref,
            capability_manifest_ref=context.capability_manifest_ref,
            intent_digest=verified.intent_digest,
            originating_core_run_id=context.core_run_id,
            candidate_id=completion.candidate_id,
            candidate_hash=completion.candidate_hash,
            problem_ref=execution.problem_ref,
            world_model_record_hash=completion.world_model_record_hash,
            n4_source_ref=completion.n4_source_ref,
            context_job_ref=completion.context_job_ref,
            n5_input_ref=completion.input_ref,
            n5_execution_ref=completion.execution_ref,
            n5_result_ref=completion.result_ref,
            schedule=schedule,
            selected_grounding=selected_grounding,
            candidate_summary=summary,
            simulation=cut.simulation,
            composition=composition,
        )
        inputs = list(refs)
        roles = ("n5_execution", "n5_input", "n4_source", "n5_result")
        if composition.planning_n4_source_ref is not None:
            inputs.append(composition.planning_n4_source_ref)
            roles += ("n4_planning_source",)
        checkpoint_ref = self._put_json_artifact_ref(
            checkpoint.model_dump(mode="json"),
            kind=_NL_N5_CHECKPOINT_KIND,
            schema_name="polisyos.runtime.NLCandidateN5Checkpoint",
            tenant_context=ArtifactTenantContextInfo(
                tenant_id=verified.tenant_id, cell_id=verified.cell_id
            ),
            inputs=inputs,
            input_roles=roles,
        )
        readback = read_core_json_artifact(self._artifact_store, checkpoint_ref)
        if _CandidateSimulationCheckpoint.model_validate(readback.value).model_dump(
            mode="json"
        ) != checkpoint.model_dump(mode="json"):
            raise ValueError("nl_pause_n5_checkpoint_content_mismatch")
        raise _PauseAfterCandidateN5(ref=checkpoint_ref, operation_sha256=operation)

    def _read_paused_candidate_n5_checkpoint(
        self, job: ControlJobRecord
    ) -> _CandidateSimulationCheckpoint:
        """Reopen the SQL-selected checkpoint and its independently owned numerical output."""
        store = self._control_store
        selection = store.read_paused_nl_job_selection(job)
        scope, _ = store._reconcile_control_job_creation_envelope(job)
        checkpoint, _, _ = self._open_candidate_n5_checkpoint(job, scope, selection)
        return checkpoint

    def _open_candidate_n5_checkpoint(
        self,
        job: ControlJobRecord,
        scope: ControlJobExecutionScope,
        selection: NLCandidatePauseSelection,
    ) -> tuple[
        _CandidateSimulationCheckpoint,
        _CandidateSimulationV5NumericalRead,
        GenerationSourceHandoff | None,
    ]:
        """Verify historical candidate evidence without invoking the original producer."""
        from polisyos.core.artifacts import read_core_json_artifact
        from polisyos.runtime.http.services.adapters.core_run import derive_control_job_core_run_id
        from polisyos.runtime.quality.generation_cycle import _scheduler_allows_candidate_n5
        from polisyos.runtime.quality.generation_source import GenerationSourceRepository

        store = self._control_store
        created = store.get_job_created_event_payload(job.job_id)
        checkpoint = _CandidateSimulationCheckpoint.model_validate(
            read_core_json_artifact(self._artifact_store, selection.checkpoint_ref).value
        )
        if (
            not scope.actor_subject
            or not job.run_id
            or (checkpoint.job_id, checkpoint.run_id, checkpoint.tenant_id, checkpoint.cell_id)
            != (job.job_id, job.run_id, scope.tenant_id, scope.cell_id)
            or checkpoint.actor_sha256
            != hashlib.sha256(scope.actor_subject.encode("utf-8")).hexdigest()
            or checkpoint.intent_digest != created.get("intent_digest")
            or checkpoint.payload_ref != job.payload_ref
            or checkpoint.capability_manifest_ref != job.capability_manifest_ref
            or checkpoint.originating_attempt != selection.originating_attempt
            or checkpoint.lease_owner != selection.lease_owner
            or checkpoint.pause_operation_sha256 != selection.pause_operation_sha256
            or checkpoint.originating_core_run_id
            != derive_control_job_core_run_id(
                job_id=job.job_id, control_run_id=job.run_id, attempt=selection.originating_attempt
            )
        ):
            raise ValueError("nl_pause_n5_checkpoint_source_mismatch")
        repository = GenerationSourceRepository(self._artifact_store)
        selected = repository._read_candidate_simulation_v5_numerical_output(
            ref=checkpoint.n5_execution_ref,
            expected_run_id=checkpoint.run_id,
            expected_job_id=checkpoint.job_id,
            expected_tenant_id=checkpoint.tenant_id,
            expected_cell_id=checkpoint.cell_id,
        )
        execution = selected.execution
        physical_work = selected.result.physical_work_observations
        simulation = checkpoint.simulation
        if (
            execution.n4_source_ref != checkpoint.n4_source_ref
            or execution.n5_input_ref != checkpoint.n5_input_ref
            or execution.context_job_ref != checkpoint.context_job_ref
            or execution.n5_result_ref != checkpoint.n5_result_ref
            or execution.original_candidate_id != checkpoint.candidate_id
            or execution.original_candidate_hash != checkpoint.candidate_hash
            or execution.problem_ref != checkpoint.problem_ref
            or execution.world_model_record_hash != checkpoint.world_model_record_hash
            or simulation.status != "joint_simulated"
            or simulation.candidate_id != checkpoint.candidate_id
            or simulation.simulation_ref != execution.n5_result_content_hash
            or simulation.simulation_result_ref != checkpoint.n5_result_ref
            or simulation.candidate_simulation_n4_source_ref != checkpoint.n4_source_ref
            or simulation.candidate_simulation_context_job_ref != checkpoint.context_job_ref
            or simulation.candidate_simulation_n5_input_ref != checkpoint.n5_input_ref
            or ArtifactRef.model_validate(
                simulation.diagnostics.get("candidate_simulation_execution_selected_ref")
            )
            != checkpoint.n5_execution_ref
            or simulation.k_world_ref_before != checkpoint.world_model_record_hash
            or simulation.k_world_ref_after != checkpoint.world_model_record_hash
            or simulation.candidate_simulation_profile_config_ref != execution.profile_config_ref
            or checkpoint.schedule.candidate_id != checkpoint.candidate_id
            or not _scheduler_allows_candidate_n5(checkpoint.schedule, configured=True)
            or checkpoint.selected_grounding.candidate_id != checkpoint.candidate_id
            or (
                checkpoint.candidate_summary.candidate_id,
                checkpoint.candidate_summary.content_hash,
                checkpoint.candidate_summary.cycle_index,
            )
            != (checkpoint.candidate_id, checkpoint.candidate_hash, checkpoint.cycle_index)
            or not physical_work
            or any(item.status != "completed" for item in physical_work)
        ):
            raise ValueError("nl_pause_n5_checkpoint_execution_mismatch")
        planning_source = None
        planning_ref = checkpoint.composition.planning_n4_source_ref
        if planning_ref is not None:
            planning_source = repository.load(
                planning_ref,
                run_id=checkpoint.run_id,
                expected_job_id=checkpoint.job_id,
                expected_tenant_id=checkpoint.tenant_id,
                expected_cell_id=checkpoint.cell_id,
            )
            if (
                planning_source.problem != selected.source.problem
                or planning_source.cycle_index != checkpoint.cycle_index
                or planning_source.generation_result.design_problem_ref != checkpoint.problem_ref
                or planning_source.cycle_substrate_context is None
                or planning_source.cycle_substrate_context.content_hash
                != checkpoint.composition.cycle_substrate_context_ref
            ):
                raise ValueError("nl_pause_n4_planning_source_scope_mismatch")
        return checkpoint, selected, planning_source

    def _preserve_failed_nl_candidate_n5(
        self, context: _ControlNLJobContext, *, error: Exception
    ) -> None:
        """Reopen owned N5 bytes before linking them to the same failed attempt."""
        from polisyos.runtime.quality.generation_cycle import (
            _completed_n5_failure_from_exception,
        )

        from .job_attempt_publication import _attach_original_error_candidate_progress

        packet = _completed_n5_failure_from_exception(error)
        if packet is None:
            return
        completion = packet.completion
        job, scope = context.job, context.execution_scope
        execution, retained_refs = self._reopen_owned_candidate_n5_completion(
            context, completion=completion
        )
        outputs = list(context.core_run_context.run_manifest.outputs)
        for ref in retained_refs:
            if ref not in outputs:
                outputs.append(ref)
        original_failure: dict[str, object] = {
            "code": str(getattr(error, "code", None) or "generation_cycle_late_stage_failed"),
            "exception_type": type(error).__name__,
            "message": str(error),
            "stage": packet.failed_stage,
        }
        if error.__cause__ is not None:
            original_failure["cause"] = {
                "exception_type": type(error.__cause__).__name__,
                "message": str(error.__cause__),
            }
        manifest_ref = self._finish_generation_run_context(
            job=job,
            execution_scope=scope,
            core_run_id=context.core_run_id,
            context=context.core_run_context,
            outputs=outputs,
            status="error",
            errors=[original_failure],
        )
        progress = {
            "state": "failed",
            "phase": "generation_cycle_" + packet.failed_stage,
            "runtime_state": "candidate_only",
            "authority_result": "candidate_only",
            "run_id": job.run_id,
            "job_id": job.job_id,
            "attempt": job.attempt,
            "core_terminal_status": "error",
            **self._core_run_progress_fields(
                job=job, core_run_id=context.core_run_id, manifest_ref=manifest_ref
            ),
            "partial_candidate_simulation": {
                "artifact_status": "resolved",
                "authority_purpose": "candidate_scenario_n5_only",
                "cycle_index": completion.cycle_index,
                "candidate_id": completion.candidate_id,
                "candidate_hash": completion.candidate_hash,
                "problem_ref": execution.problem_ref,
                "world_model_record_hash": completion.world_model_record_hash,
                "completed_stage": "n5_simulation",
                "failed_stage": packet.failed_stage,
                "cycle_completed": False,
                "publication_authority": False,
                "n5_input_ref": completion.input_ref.model_dump(mode="json"),
                "execution_ref": completion.execution_ref.model_dump(mode="json"),
                "n4_source_ref": completion.n4_source_ref.model_dump(mode="json"),
                "context_job_ref": completion.context_job_ref.model_dump(mode="json"),
                "simulation_result_ref": completion.result_ref.model_dump(mode="json"),
            },
            "failure": {
                "code": str(getattr(error, "code", None) or "generation_cycle_late_stage_failed"),
                "exception_type": type(error).__name__,
                "message": str(error),
                "layer": "generation_cycle",
                "phase": packet.failed_stage,
                "run_id": job.run_id,
                "job_id": job.job_id,
                "attempt": job.attempt,
            },
        }
        _attach_original_error_candidate_progress(
            error, progress=progress, job=job, execution_scope=scope
        )

    def _completed_candidate_n5_output_refs(
        self,
        context: _ControlNLJobContext,
        compiled: CompiledRecursiveGenerationCycleRun,
    ) -> tuple[ArtifactRef, ...]:
        """Reopen completed configured V5 leaves before explicit Core publication.

        Historical unbound simulations retain their existing compiled surface;
        they do not acquire selected, same-owner output membership from an ID.
        """
        from polisyos.core.artifacts import ArtifactRef, read_core_manifest_profile
        from polisyos.runtime.quality.cycle_substrate import cycle_job_design_problem_ref
        from polisyos.runtime.quality.generation_cycle import _GenerationCycleN5Completion
        from polisyos.runtime.quality.generation_source import GenerationSourceRepository
        from polisyos.runtime.quality.recursive_generation_cycle import RecursiveCycleNode

        refs: list[ArtifactRef] = []
        repository = GenerationSourceRepository(self._artifact_store)
        scope = context.execution_scope
        for node in compiled.recursive_run.nodes:
            if type(node) is not RecursiveCycleNode or node.cycle_run is None:
                continue
            for cycle in node.cycle_run.cycles:
                simulation = cycle.simulation
                input_ref = simulation.candidate_simulation_n5_input_ref
                if simulation.status != "joint_simulated" or input_ref is None:
                    continue
                manifest = read_core_manifest_profile(self._artifact_store, input_ref)[0]
                schema = manifest.artifact_schema
                if schema is None or (schema.name, schema.version) != (
                    "policyos.runtime.candidate_simulation.n5_input.v5",
                    "5.0",
                ):
                    continue
                source_ref = simulation.candidate_simulation_n4_source_ref
                context_ref = simulation.candidate_simulation_context_job_ref
                if (
                    source_ref is None
                    or context_ref is None
                    or simulation.simulation_result_ref is None
                    or simulation.world_model_record is None
                    or context.verified_nl_job_scope is None
                    or scope.tenant_id is None
                    or scope.cell_id is None
                ):
                    raise ValueError("compiled_candidate_n5_output_binding_missing")
                source = repository.load_candidate_scenario_source_for_n5(
                    source_ref,
                    expected_run_id=str(context.job.run_id),
                    expected_job_id=context.job.job_id,
                    expected_tenant_id=scope.tenant_id,
                    expected_cell_id=scope.cell_id,
                )
                if cycle_job_design_problem_ref(source.problem) != (
                    cycle.design_problem_basis_ref or cycle.design_problem_ref
                ):
                    raise ValueError("compiled_candidate_n5_problem_basis_mismatch")
                completion = _GenerationCycleN5Completion(
                    verified_scope=context.verified_nl_job_scope,
                    problem=source.problem,
                    cycle_index=cycle.cycle_index,
                    candidate_id=cycle.selected_candidate_ref,
                    candidate_hash=cycle.selected_candidate_content_hash,
                    world_model_record_hash=simulation.world_model_record.content_hash,
                    n4_source_ref=source_ref,
                    context_job_ref=context_ref,
                    input_ref=input_ref,
                    execution_ref=ArtifactRef.model_validate(
                        simulation.diagnostics.get("candidate_simulation_execution_selected_ref")
                    ),
                    result_ref=simulation.simulation_result_ref,
                )
                execution, selected = self._reopen_owned_candidate_n5_completion(
                    context, completion=completion
                )
                if (
                    execution.n5_result_content_hash != simulation.simulation_ref
                    or execution.world_model_record_hash != simulation.k_world_ref_before
                    or execution.world_model_record_hash != simulation.k_world_ref_after
                    or execution.profile_config_ref
                    != simulation.candidate_simulation_profile_config_ref
                    or source.profile.profile_selection_ref
                    != simulation.candidate_simulation_profile_selection_ref
                ):
                    raise ValueError("compiled_candidate_n5_enclosing_simulation_mismatch")
                for ref in selected:
                    if ref not in refs:
                        refs.append(ref)
        return tuple(refs)

    def _completed_generic_initial_observations(
        self,
        context: _ControlNLJobContext,
        compiled: CompiledRecursiveGenerationCycleRun,
    ) -> tuple[tuple[ArtifactRef, ...], tuple[_GenericInitialCompletion, ...]]:
        """Seed only actual ordinary method observations selected by this job.

        Old Generic outputs retain their existing completion behavior. Every
        completed current-method occurrence is reopened with its source owner;
        a missing or corrupt qualified occurrence refuses completion.
        """
        from polisyos.runtime.quality.recursive_generation_cycle import RecursiveCycleNode

        if not any(
            cycle.simulation.status == "joint_simulated"
            and cycle.simulation.generic_n5_input_ref is not None
            for node in compiled.recursive_run.nodes
            if type(node) is RecursiveCycleNode and node.cycle_run is not None
            for cycle in node.cycle_run.cycles
        ):
            return (), ()

        from datetime import UTC, datetime

        from polisyos.core.artifacts import artifact_ref_identity_key, load_core_json_artifact
        from polisyos.runtime.http.services.control_plane_store import (
            GenericModelInputEvaluationFrontierKey,
            GenericModelInputInitialFrontierCAS,
        )
        from polisyos.runtime.quality.acquisition_evaluation import (
            _issue_generic_model_input_initial_evaluation_basis_with_result,
            issue_generic_model_input_initial_evaluation_decision,
            persist_acquisition_evaluation_artifact,
        )
        from polisyos.runtime.quality.generic_simulation_admission import (
            GenericCycleSimulationAdmissionOwner,
            GenericCycleSimulationN5ExecutionV3,
            GenericCycleSimulationN5InputV1,
            GenericN5ExecutionJoinExpectation,
            parse_generic_cycle_simulation_n5_execution,
        )

        owner = self._generic_cycle_simulation_admission_owner
        refs: dict[tuple[str, str, str, str | None], ArtifactRef] = {}
        seeds = []
        keys = set()
        for node in compiled.recursive_run.nodes:
            if type(node) is not RecursiveCycleNode or node.cycle_run is None:
                continue
            for cycle in node.cycle_run.cycles:
                simulation = cycle.simulation
                if (
                    simulation.status != "joint_simulated"
                    or simulation.generic_n5_input_ref is None
                ):
                    continue
                execution_ref = simulation.generic_n5_execution_ref
                if execution_ref is None:
                    raise ValueError("compiled_generic_initial_execution_missing")
                execution = parse_generic_cycle_simulation_n5_execution(
                    load_core_json_artifact(self._artifact_store, execution_ref)
                )
                if type(execution) is not GenericCycleSimulationN5ExecutionV3 or (
                    execution.initial_method_input_purpose is None
                ):
                    continue
                scope = context.execution_scope
                if (
                    type(owner) is not GenericCycleSimulationAdmissionOwner
                    or context.producer_run_binding is None
                    or context.verified_nl_job_scope is None
                    or not context.verified_nl_job_scope._was_issued_by_verified_nl_execution_owner
                    or scope.status != "established"
                    or scope.tenant_id is None
                    or scope.cell_id is None
                    or self._llm_producer_settlement_store is None
                ):
                    raise ValueError("compiled_generic_initial_owner_missing")
                source = GenericCycleSimulationN5InputV1.model_validate(
                    load_core_json_artifact(self._artifact_store, simulation.generic_n5_input_ref)
                )
                expected_refs = (
                    (source.n4_source_ref, simulation.generic_n4_source_ref),
                    (source.context_job_ref, simulation.generic_context_job_ref),
                    (source.profile_ref, simulation.generic_profile_ref),
                    (execution.input_ref, simulation.generic_n5_input_ref),
                    (execution.result_ref, simulation.simulation_result_ref),
                )
                world_hash = source.profile.context_inputs.world_model_record.content_hash
                if (
                    (source.job_id, source.run_id, source.tenant_id, source.cell_id)
                    != (context.job.job_id, context.job.run_id, scope.tenant_id, scope.cell_id)
                    or source.cycle_index != cycle.cycle_index
                    or source.candidate_id != cycle.selected_candidate_ref
                    or source.candidate_id != simulation.candidate_id
                    or source.candidate_atom_hash != cycle.selected_candidate_content_hash
                    or source.design_problem_ref
                    != (cycle.design_problem_basis_ref or cycle.design_problem_ref)
                    or source.profile.profile_selection_ref
                    != simulation.generic_profile_selection_ref
                    or source.n4_child_profile_family_ref
                    != simulation.generic_n4_child_profile_family_ref
                    or source.n4_child_profile_set_ref
                    != simulation.generic_n4_child_profile_set_ref
                    or simulation.k_world_ref_before != world_hash
                    or simulation.k_world_ref_after != world_hash
                    or any(
                        actual is None
                        or selected is None
                        or artifact_ref_identity_key(actual) != artifact_ref_identity_key(selected)
                        for actual, selected in expected_refs
                    )
                ):
                    raise ValueError("compiled_generic_initial_subject_mismatch")
                expected = GenericN5ExecutionJoinExpectation(
                    input_ref=simulation.generic_n5_input_ref,
                    result_ref=simulation.simulation_result_ref,
                    status="joint_simulated",
                    model_input_obligation_set_ref=None,
                    n4_source_ref=source.n4_source_ref,
                    context_job_ref=source.context_job_ref,
                    profile_ref=source.profile_ref,
                    child_family_ref=source.n4_child_profile_family_ref,
                    child_set_ref=source.n4_child_profile_set_ref,
                    profile_selection_ref=source.profile.profile_selection_ref,
                    profile=source.profile,
                    child_selection=source.child_selection,
                    design_problem_ref=source.design_problem_ref,
                    outcome_variable=source.outcome_variable,
                    cycle_index=cycle.cycle_index,
                    candidate_id=cycle.selected_candidate_ref,
                    candidate_atom_hash=cycle.selected_candidate_content_hash,
                    world_model_record_content_hash=world_hash,
                    job_id=context.job.job_id,
                    run_id=str(context.job.run_id),
                    source_run_id=source.source_run_id,
                    tenant_id=scope.tenant_id,
                    cell_id=scope.cell_id,
                )
                basis, resolved = _issue_generic_model_input_initial_evaluation_basis_with_result(
                    owner=owner,
                    execution_ref=execution_ref,
                    expected=expected,
                    design_problem_ref=cycle.design_problem_ref,
                    settlement_store=self._llm_producer_settlement_store,
                    expected_run_binding=context.producer_run_binding,
                )
                key = GenericModelInputEvaluationFrontierKey(
                    tenant_id=basis.tenant_id,
                    cell_id=basis.cell_id,
                    source_job_id=basis.source_job_id,
                    design_problem_ref=basis.design_problem_ref,
                    candidate_id=basis.candidate_id,
                )
                if key in keys:
                    raise ValueError("compiled_generic_initial_subject_ambiguous")
                keys.add(key)
                basis_ref = persist_acquisition_evaluation_artifact(
                    store=self._artifact_store,
                    event_log=self._diagnostic_event_log,
                    record=basis,
                )
                decision = issue_generic_model_input_initial_evaluation_decision(
                    basis=basis,
                    basis_ref=basis_ref,
                    generated_at=datetime.now(UTC).isoformat(),
                )
                decision_ref = persist_acquisition_evaluation_artifact(
                    store=self._artifact_store,
                    event_log=self._diagnostic_event_log,
                    record=decision,
                )
                seeds.append(
                    _GenericInitialCompletion(
                        frontier=GenericModelInputInitialFrontierCAS(
                            key=key,
                            decision_ref=decision_ref,
                            decision=decision,
                            basis=basis,
                        ),
                        request=resolved.request,
                    )
                )
                for ref in (
                    basis.initial_observation.input_ref,
                    execution_ref,
                    basis.initial_observation.result_ref,
                    basis_ref,
                    decision_ref,
                ):
                    refs[artifact_ref_identity_key(ref)] = ref
        return tuple(refs.values()), tuple(seeds)

    def _revalidate_generic_initial_completion(
        self,
        context: _ControlNLJobContext,
        seeds: tuple[_GenericInitialCompletion, ...],
    ) -> None:
        """Reopen current profile, selected outputs and durable units at completion."""
        from polisyos.core.artifacts import artifact_ref_identity_key, load_core_json_artifact
        from polisyos.runtime.quality.acquisition_evaluation import (
            verify_generic_initial_physical_work,
        )
        from polisyos.runtime.quality.generation_cycle import load_joint_simulation_result
        from polisyos.runtime.quality.generic_simulation_admission import (
            GenericCycleSimulationN5ExecutionV3,
            GenericCycleSimulationN5InputV1,
            _same_typed_public_value,
            parse_generic_cycle_simulation_n5_execution,
        )

        for seed in seeds:
            selected = seed.frontier.basis.initial_observation
            source = GenericCycleSimulationN5InputV1.model_validate(
                load_core_json_artifact(self._artifact_store, selected.input_ref)
            )
            self._generic_cycle_simulation_admission_owner.resolve_profile(
                source.profile_ref,
                expected_profile=source.profile,
                job_id=source.job_id,
                run_id=source.run_id,
                tenant_id=source.tenant_id,
                cell_id=source.cell_id,
            )
            execution = parse_generic_cycle_simulation_n5_execution(
                load_core_json_artifact(self._artifact_store, selected.execution_ref)
            )
            if (
                type(execution) is not GenericCycleSimulationN5ExecutionV3
                or execution.initial_method_input_purpose != "current_use_method_input_revalidation"
                or execution.result_ref is None
                or execution.current_method_input_bindings_ref is None
                or artifact_ref_identity_key(execution.input_ref)
                != artifact_ref_identity_key(selected.input_ref)
                or artifact_ref_identity_key(execution.result_ref)
                != artifact_ref_identity_key(selected.result_ref)
                or artifact_ref_identity_key(execution.current_method_input_bindings_ref)
                != artifact_ref_identity_key(selected.current_method_input_bindings_ref)
                or not _same_typed_public_value(execution.request_binding.request, seed.request)
            ):
                raise ValueError("generic_initial_completion_request_binding_mismatch")
            result = load_joint_simulation_result(
                selected.result_ref,
                store=self._artifact_store,
                expected_world_model_record_content_hash=source.profile.context_inputs.world_model_record.content_hash,
                expected_selected_outcomes=(source.outcome_variable,),
                expected_request=seed.request,
            )
            verify_generic_initial_physical_work(
                result=result,
                input_record=source,
                settlement_store=self._llm_producer_settlement_store,
                expected_run_binding=context.producer_run_binding,
            )

    @contextmanager
    def _nl_producer_scope(
        self,
        context: _ControlNLJobContext,
        *,
        data_source: DataSourceBinding | None,
        planning_only: bool = False,
    ) -> Iterator[None]:
        """Record a closed admission interval even for a planning-only, zero-call job."""
        from polisyos.runtime.http.resilience import run_guarded_dependency_operation
        from polisyos.runtime.http.services.control.nl_pipeline import (
            _nl_snapshot_cache_reuse_binding,
        )
        from polisyos.runtime.http.services.control.producer_basis import (
            _ControlJobProducerIntent,
            control_job_producer_basis_scope,
        )
        from polisyos.scientist.orchestration.llm.factory import _gateway_cache_reuse_scope

        if context.core_run_context is None or context.producer_run_binding is None:
            raise ValueError("nl_producer_ownership_not_established")
        job = context.job
        cache_authorizer = (
            None if planning_only else getattr(self, "_llm_cache_reuse_authorizer", None)
        )
        cache_principal, cache_context = _nl_snapshot_cache_reuse_binding(
            data_source=data_source,
            execution_scope=context.execution_scope,
            artifact_store=self._artifact_store,
            authorizer=cache_authorizer,
        )

        def bounded_operation[T](operation: Callable[[], T]) -> T:
            return run_guarded_dependency_operation(self._control_store, operation)

        def validate_current_admission() -> None:
            if planning_only:
                raise ValueError("program_choice_model_call_forbidden")
            bounded_operation(
                lambda: self._control_store.verify_llm_producer_admission(
                    expected=context.admission
                )
            )
            with self._guard_nl_source_use(context, for_model=True):
                pass
            selected = self._selected_nl_reviewed_factual_measure(context)
            if selected is not None:
                self._verify_nl_reviewed_factual_measure(context, selected, dispatch_only=True)

        def persist_producer_intent(source: _ControlJobProducerIntent) -> ArtifactRef:
            actual_binding = source.begin_receipt.run_binding
            if actual_binding is None or actual_binding != context.producer_run_binding:
                raise ValueError("producer_basis_actual_binding_mismatch")
            return self._put_json_artifact_ref(
                source.model_dump(mode="json"),
                kind=source.ARTIFACT_KIND,
                schema_name=source.ARTIFACT_SCHEMA_NAME,
                schema_version=source.ARTIFACT_SCHEMA_VERSION,
                tenant_context=ArtifactTenantContextInfo(
                    tenant_id=actual_binding.tenant_id,
                    cell_id=actual_binding.cell_id,
                ),
            )

        def readback_producer_intent(intent: LLMProducerIntent) -> object:
            return bounded_operation(
                lambda: self._llm_producer_settlement_store.resolve_producer_event_safe(
                    intent.event_id, expected_binding_digest=intent.binding_digest
                )
            )

        producer_basis_scope = control_job_producer_basis_scope(
            context=context.core_run_context,
            run_binding=context.producer_run_binding,
            attempt=context.admission.attempt,
            persist=persist_producer_intent,
            readback=readback_producer_intent,
        )
        with (
            context.producer_run_binding_scope,
            producer_basis_scope as producer_basis,
            _gateway_cache_reuse_scope(
                authorizer=cache_authorizer,
                principal=cache_principal,
                context=cache_context,
                cache=None if planning_only else getattr(self, "_llm_prompt_cache", None),
                run_id=str(job.run_id),
                settlement_store=self._llm_producer_settlement_store,
                reuse_guard=bounded_operation,
                validate_admission=validate_current_admission,
                intent_observer=producer_basis.observe,
                on_close=producer_basis.close_admission,
            ),
        ):
            yield

    def _compile_control_nl_job(
        self,
        context: _ControlNLJobContext,
        *,
        candidate_n5_resume: _NLCandidateN5Resume | None = None,
    ) -> (
        CompiledRecursiveGenerationCycleRun
        | N4CandidateProposalExecution
        | N4CandidateScenarioProposalOnlyExecution
        | ProgramCompositionReviewExecution
    ):
        """Run the already-admitted compiler inside its producer binding scope."""
        from polisyos.common import async_tools
        from polisyos.core.artifacts import validate_core_model_json_artifact
        from polisyos.core.contracts import (
            DataSnapshot,
            DataSnapshotRef,
            MeasurementRootDataSnapshotLineage,
        )
        from polisyos.core.contracts.control import DataSourceBinding
        from polisyos.runtime.http.services.control.nl_pipeline import (
            NaturalLanguagePipelineRefusalError,
            _nl_pipeline_timeout_seconds,
        )
        from polisyos.runtime.quality.recursive_generation_cycle import (
            RecursiveCycleBudget,
        )
        from polisyos.scientist import BudgetState

        if (
            context.execution_scope.status != "established"
            or context.execution_scope.actor_authenticated is not True
            or context.producer_run_binding is None
            or context.core_run_context is None
        ):
            raise NaturalLanguagePipelineRefusalError(
                "nl_producer_ownership_not_established",
                "LLM work requires an admitted tenant/cell producer owner. "
                "Resubmit through an authenticated scoped route.",
            )

        job = context.job
        payload = context.payload
        execution_intent = context.execution_intent
        intent_band = context.intent_band
        model_name = context.model_name
        compiler_context = context.compiler_context
        profile_id = context.profile_id
        recursive_budget_resolution = context.recursive_budget_resolution
        max_cycles = context.max_cycles
        budget_usd = context.budget_usd
        cycle_substrate_context_resolver = context.cycle_substrate_context_resolver
        generic_cycle_simulation_handoff_resolver = (
            context.generic_cycle_simulation_handoff_resolver
        )
        generic_cycle_simulation_currentness_resolver = (
            context.generic_cycle_simulation_currentness_resolver
        )
        verified_nl_job_scope = context.verified_nl_job_scope
        candidate_simulation_currentness_resolver = (
            context.candidate_simulation_currentness_resolver
        )
        recursive_leaf_context_owner = context.recursive_leaf_context_owner
        evaluation_safety = context.evaluation_safety
        trusted_source_context = context.trusted_source_context
        producer_run_binding = context.producer_run_binding

        from polisyos.runtime.quality.data_forge_binding import (
            bind_measurement_root_execution_scope,
        )

        raw_data_source = payload.get("data_source")
        data_source = (
            DataSourceBinding.model_validate(raw_data_source)
            if raw_data_source is not None
            else None
        )
        selected_data_snapshot_ref = None
        if data_source is not None and type(data_source.data_snapshot_ref) is DataSnapshotRef:
            snapshot_ref = data_source.data_snapshot_ref
            configured = self._source_context_for_execution(context.execution_scope)
            private_source = getattr(self, "_private_source_service", None)
            snapshot = None
            if configured is not None:
                from polisyos.fabric import SourceAccessRefusal
                from polisyos.runtime.http.services.source_retirement import (
                    SourceDeliveryRefusedError,
                )

                source_owner, actor = configured
                try:
                    original_use = source_owner.original_source_use(snapshot_ref, scope=actor)
                    if original_use is not None:
                        if private_source is None:
                            raise SourceDeliveryRefusedError(
                                "nl_private_source_reader_not_configured"
                            )
                        snapshot = private_source.read_snapshot(
                            actor,
                            original_use,
                            snapshot_ref,
                            store=source_owner.cas.for_tenant(actor.tenant_id, actor.cell_id),
                            for_model=True,
                        )
                except (SourceAccessRefusal, SourceDeliveryRefusedError) as exc:
                    raise NaturalLanguagePipelineRefusalError(
                        "nl_source_use_refused", str(exc)
                    ) from exc
            if snapshot is None:
                snapshot = validate_core_model_json_artifact(
                    DataSnapshot, self._artifact_store, snapshot_ref
                )
            if type(snapshot.source_lineage) is MeasurementRootDataSnapshotLineage:
                selected_data_snapshot_ref = snapshot_ref
        measurement_root_execution_binding = bind_measurement_root_execution_scope(
            admission=context.admission,
            job=context.job,
            execution_scope=context.execution_scope,
            selected_data_snapshot_ref=selected_data_snapshot_ref,
        )

        def advisory_preparer_for_domain(
            domain: str,
        ) -> Callable[[], _N4FirstDraftAdvisory | None] | None:
            from polisyos.runtime.http.services.control.advisory_memory_use import (
                _n4_advisory_preparer,
            )

            return _n4_advisory_preparer(
                context,
                domain=domain,
                control_store=self._control_store,
                registry_providers=self._registry_providers,
            )

        joint_request_payload_ref = None
        if payload.get("joint_interaction_candidate_intent") == "authored_joint_components.v1":
            created = self._control_store.get_job_created_event_payload(job.job_id)
            raw_ref = created.get("nl_request_payload_artifact_ref")
            if not isinstance(raw_ref, dict):
                raise ValueError("authored_joint_request_selected_queue_missing")
            joint_request_payload_ref = ArtifactRef.model_validate(raw_ref)
            if str(joint_request_payload_ref.artifact_id) != job.payload_ref:
                raise ValueError("authored_joint_request_selected_queue_mismatch")
        with self._nl_producer_scope(context, data_source=data_source):
            continuation = (
                {"candidate_n5_resume": candidate_n5_resume}
                if candidate_n5_resume is not None
                else {
                    "candidate_n5_pause_callback": partial(self._pause_after_candidate_n5, context)
                }
                if intent_band is ExecutionIntentBand.SIMULATE_ONLY_ATTEMPT
                else {}
            )
            # Cycle count bounds search, not wall time. Use the deployment's
            # pipeline timeout before creating the coroutine on this path too.
            pipeline_timeout = _nl_pipeline_timeout_seconds()
            compiled = async_tools.run_coro_sync(
                self.compile_and_run_recursive_generation_cycle(
                    raw_request=str(payload.get("request") or ""),
                    context=compiler_context,
                    model_name=model_name,
                    execution_intent=execution_intent,
                    joint_interaction_candidate_intent=payload.get(
                        "joint_interaction_candidate_intent"
                    ),
                    joint_interaction_request_payload_ref=joint_request_payload_ref,
                    # A configured generic handoff owner selects the N4/N5 route;
                    # without one, simulate_only stays on the N4 proposal-only lane.
                    n4_proposal_only=(
                        intent_band is ExecutionIntentBand.SIMULATE_ONLY_ATTEMPT
                        and generic_cycle_simulation_handoff_resolver is None
                    ),
                    n4_proposal_only_origin="derived_legacy_default",
                    producer_run_id=(str(job.run_id) if job.run_id is not None else None),
                    producer_run_binding=producer_run_binding,
                    **continuation,
                    compiler_gateway=None,
                    budget_state=BudgetState.model_validate(
                        {
                            "limits": {
                                "run": {"key": "run", "max_usd": budget_usd},
                            }
                        }
                    ),
                    recursive_budget=RecursiveCycleBudget(
                        max_depth=0,
                        max_nodes=1,
                        min_cycles_per_leaf=1,
                        max_cycles_per_leaf=max_cycles,
                    ),
                    recursive_budget_resolution=recursive_budget_resolution,
                    target_world_scope_profile_id=(
                        profile_id if isinstance(profile_id, str) else None
                    ),
                    cycle_substrate_context_resolver=cycle_substrate_context_resolver,
                    generic_cycle_simulation_handoff_resolver=(
                        generic_cycle_simulation_handoff_resolver
                    ),
                    generic_cycle_simulation_currentness_resolver=(
                        generic_cycle_simulation_currentness_resolver
                    ),
                    verified_nl_job_scope=verified_nl_job_scope,
                    candidate_simulation_currentness_resolver=(
                        candidate_simulation_currentness_resolver
                    ),
                    recursive_leaf_context_owner=recursive_leaf_context_owner,
                    root_evaluation_context=(
                        evaluation_safety.execution_context
                        if evaluation_safety is not None
                        else None
                    ),
                    trusted_source_context=trusted_source_context,
                    measurement_root_execution_binding=measurement_root_execution_binding,
                    **(
                        {"n4_advisory_preparer_for_domain": advisory_preparer_for_domain}
                        if context.advisory_memory_request is not None
                        and context.admission.attempt == 1
                        and generic_cycle_simulation_handoff_resolver is not None
                        else {}
                    ),
                ),
                timeout_seconds=pipeline_timeout,
            )
        return compiled

    def _complete_nl_program_review(
        self,
        context: _ControlNLJobContext,
        compiled: ProgramCompositionReviewExecution,
    ) -> None:
        """Publish a request-bound review without executing any component in isolation."""
        from polisyos.runtime.quality.program_review_source import (
            read_program_review_source,
            write_program_review_source,
        )

        job = context.job
        scope = context.execution_scope
        raw_request = context.payload.get("request")
        if (
            not job.run_id
            or not context.core_run_id
            or context.recursive_budget_resolution is None
            or not scope.tenant_id
            or not scope.cell_id
            or not isinstance(raw_request, str)
            or not raw_request.strip()
        ):
            raise ValueError("program_review_job_binding_unavailable")
        self._require_current_generation_job_attempt(job)
        owner: _ProgramReviewOwner = {
            "job_id": job.job_id,
            "run_id": job.run_id,
            "core_run_id": context.core_run_id,
            "attempt": job.attempt,
            "tenant_id": scope.tenant_id,
            "cell_id": scope.cell_id,
            "raw_request": raw_request,
        }
        ref = write_program_review_source(
            self._artifact_store,
            problem=compiled.design_problem,
            nl_preflight_cost_events=compiled.nl_preflight_cost_events,
            **owner,
        )
        source = read_program_review_source(self._artifact_store, ref, **owner)
        if (
            source.problem != compiled.design_problem
            or source.nl_preflight_cost_events != compiled.nl_preflight_cost_events
        ):
            raise ValueError("program_review_source_selection_changed")
        self._publish_program_planning_result(context, ref, review=source.review)

    def _publish_program_planning_result(
        self,
        context: _ControlNLJobContext,
        ref: ArtifactRef,
        *,
        review: CandidateProgramReview | None = None,
        selection: bool = False,
    ) -> None:
        """Publish only a review or an explicit planning choice through the same run owner."""
        job = context.job
        scope = context.execution_scope
        if (
            selection != (review is None)
            or not job.run_id
            or not context.core_run_id
            or context.recursive_budget_resolution is None
        ):
            raise ValueError("program_planning_owner_missing")
        self._require_current_generation_job_attempt(job)
        manifest = self._publish_generation_run(
            job=job,
            payload=context.payload,
            execution_scope=scope,
            core_run_id=context.core_run_id,
            run_context=context.core_run_context,
            proposal_ref=ref,
        )
        planning = (
            {
                "stage": "program_composition_selection",
                "limitation_code": "program_selection_planning_only",
                "program_selection_ref": ref.model_dump(mode="json"),
            }
            if review is None
            else {
                "stage": "program_composition_review",
                "limitation_code": "program_composition_review_required",
                "program_review_ref": ref.model_dump(mode="json"),
                "program_review_status": review.status,
                "program_review_relation": review.relation,
                "program_review_option_count": len(review.complete_options()),
            }
        )
        progress = {
            "state": "completed",
            "phase": "natural_language_run",
            "status": "not_established",
            "execution_band": "candidate",
            "execution_intent_band": context.intent_band.value,
            "execution_intent_limitation_code": context.execution_intent_limitation,
            "candidate_computation_status": "not_established",
            "run_id": job.run_id,
            **planning,
            "candidate_proposal_ref": None,
            "n4_status": "not_run",
            "n5_status": "not_run",
            "n8_status": "not_run",
            "n9_status": "not_run",
            "s8_status": "not_run",
            "simulation_status": "not_run",
            "publication_status": "not_run",
            **self._core_run_progress_fields(
                job=job, core_run_id=context.core_run_id, manifest_ref=manifest
            ),
        }
        self._control_store.complete_job(
            job_id=job.job_id,
            run_id=job.run_id,
            capability_manifest_ref=str(context.capability_manifest_ref),
            progress={
                **progress,
                "recursive_budget_resolution": context.recursive_budget_resolution.model_dump(
                    mode="json"
                ),
                "recursive_budget_application_status": "not_applied_program_review",
            },
        )

    def _complete_nl_scenario_proposal_only(
        self,
        context: _ControlNLJobContext,
        compiled: N4CandidateScenarioProposalOnlyExecution,
    ) -> None:
        """Persist and complete a scenario proposal-only outcome."""
        job = context.job
        payload = context.payload
        execution_scope = context.execution_scope
        capability_manifest_ref = context.capability_manifest_ref
        intent_band = context.intent_band
        execution_intent_limitation = context.execution_intent_limitation
        recursive_budget_resolution = context.recursive_budget_resolution
        candidate_simulation_currentness_resolver = (
            context.candidate_simulation_currentness_resolver
        )
        core_run_id = context.core_run_id
        core_run_context = context.core_run_context
        from polisyos.runtime.quality.generation_source import (
            GenerationSourceRepository,
            N4CandidateScenarioSourceLocator,
            N4CandidateScenarioSourceRecordV1,
            N4CandidateScenarioSourceRecordV2,
            N4CandidateScenarioSourceRecordV3,
            _generation_source_read_result,
        )

        run_id = str(job.run_id or "")
        source = None
        locator = None
        generation_source_read_provenance: dict[str, object] = {}
        source_ref = compiled.source_ref
        currentness_status = "not_established"
        limitation_code = compiled.limitation_code
        if source_ref is not None:
            if (
                execution_scope.tenant_id is None
                or execution_scope.cell_id is None
                or candidate_simulation_currentness_resolver is None
            ):
                currentness_status = "not_established"
                limitation_code = "candidate_scenario_worker_lease_not_current"
            else:
                locator = N4CandidateScenarioSourceLocator(artifact_ref=source_ref)
                repository = GenerationSourceRepository(self._artifact_store)
                with repository.capture_read_provenance() as read_trace:
                    loaded = repository.load_candidate_proposal_projection_for_served_job(
                        locator,
                        job_id=job.job_id,
                        run_id=run_id,
                        tenant_id=execution_scope.tenant_id,
                        cell_id=execution_scope.cell_id,
                        raw_request=str(payload.get("request") or ""),
                        expected_design_problem=compiled.design_problem,
                    )
                if type(loaded) not in (
                    N4CandidateScenarioSourceRecordV1,
                    N4CandidateScenarioSourceRecordV2,
                    N4CandidateScenarioSourceRecordV3,
                ):
                    raise RuntimeError("n4_candidate_scenario_projection_owner_mismatch")
                source = loaded
                read_result = _generation_source_read_result(source, read_trace)
                if read_result is None:
                    raise RuntimeError("generation_source_read_provenance_missing")
                generation_source_read_provenance = read_result.progress_projection()
                if (
                    generation_source_read_provenance["selected_artifact_id"]
                    != str(source_ref.artifact_id)
                    or generation_source_read_provenance["selected_manifest_profile_sha256"]
                    != source_ref.manifest_profile_sha256
                ):
                    raise RuntimeError("generation_source_read_selection_mismatch")
                current = candidate_simulation_currentness_resolver() is True
                currentness_status = "current" if current else "not_current"
                if current:
                    limitation_code = source.candidate_limitation_code or compiled.limitation_code
                else:
                    limitation_code = "candidate_scenario_worker_lease_not_current"
        else:
            currentness_status = "not_established"
            limitation_code = "candidate_scenario_source_persistence_not_established"

        proposal_limiter = (
            source.candidate_limitation_code if source is not None else compiled.limitation_code
        )
        core_progress: dict[str, object] = {}
        if core_run_context is not None:
            if core_run_id is None:
                raise RuntimeError("n4_candidate_scenario_core_identity_not_established")
            if source_ref is None:
                core_manifest_ref = self._finish_generation_run_context(
                    job=job,
                    execution_scope=execution_scope,
                    core_run_id=core_run_id,
                    context=core_run_context,
                    outputs=[],
                    status="error",
                    errors=[{"code": ("candidate_scenario_source_persistence_not_established")}],
                )
                core_progress = {
                    "core_terminal_status": "error",
                    **self._core_run_progress_fields(
                        job=job,
                        core_run_id=core_run_id,
                        manifest_ref=core_manifest_ref,
                    ),
                }
            else:
                core_manifest_ref = self._publish_generation_run(
                    job=job,
                    payload=payload,
                    execution_scope=execution_scope,
                    core_run_id=core_run_id,
                    run_context=core_run_context,
                    proposal_ref=source_ref,
                )
                core_progress = self._core_run_progress_fields(
                    job=job,
                    core_run_id=core_run_id,
                    manifest_ref=core_manifest_ref,
                )
        progress = {
            "state": "completed",
            "phase": "natural_language_run",
            "status": (
                "candidate_limited"
                if source is not None and currentness_status == "current"
                else "not_established"
            ),
            "execution_band": "candidate",
            "candidate_computation_status": (
                "completed"
                if source is not None and currentness_status == "current"
                else "not_established"
            ),
            "execution_intent_band": intent_band.value,
            "execution_intent_limitation_code": (execution_intent_limitation),
            "limitation_code": limitation_code,
            "candidate_proposal_limitation_code": proposal_limiter,
            "candidate_context_currentness_status": currentness_status,
            "proposal_persistence_status": (
                "persisted" if source_ref is not None else "not_established"
            ),
            "stage": "n4_proposal_only",
            "n4_status": ("candidate_limited" if source is not None else "not_established"),
            "run_id": run_id,
            "candidate_proposal_ref": (
                locator.model_dump(mode="json") if locator is not None else None
            ),
            **(
                {"generation_source_read_provenance": generation_source_read_provenance}
                if generation_source_read_provenance
                else {}
            ),
            "simulation_status": "not_run",
            "simulation_limitation_code": proposal_limiter,
            "n5_status": "not_run",
            "n8_status": "not_run",
            "n9_status": "not_admitted",
            "s8_status": "blocked",
            **core_progress,
        }
        artifact_refs = [str(capability_manifest_ref)]
        if source_ref is not None:
            artifact_refs.append(str(source_ref.artifact_id))
        core_manifest_ref_id = core_progress.get("manifest_ref")
        if isinstance(core_manifest_ref_id, str):
            artifact_refs.append(core_manifest_ref_id)
        diagnostic_emission = self._emit_runtime_diagnostic_event(
            execution_scope=execution_scope,
            job_id=job.job_id,
            run_id=run_id,
            execution_profile=job.effective_execution_profile,
            phase="job_execution",
            event_type="polisyos.runtime.diagnostic.phase_transition.v1",
            state_before="running",
            state_after="completed",
            payload=payload,
            event_payload={
                "job_kind": job.kind,
                "capability_manifest_ref": str(capability_manifest_ref),
                "candidate_proposal_ref": progress["candidate_proposal_ref"],
                **(
                    {"generation_source_read_provenance": generation_source_read_provenance}
                    if generation_source_read_provenance
                    else {}
                ),
                "execution_band": "candidate",
                "execution_intent_band": intent_band.value,
                "execution_intent_limitation_code": (execution_intent_limitation),
                "limitation_code": limitation_code,
                "downstream_stages": {
                    "n5": "not_run",
                    "n8": "not_run",
                    "n9": "not_admitted",
                    "s8": "blocked",
                },
            },
            artifact_refs=artifact_refs,
        )
        progress["runtime_diagnostic_event_status"] = diagnostic_emission.status
        progress["diagnostic_event_scope_status"] = diagnostic_emission.scope_status
        if diagnostic_emission.event_id is not None:
            progress["diagnostic_event_ids"] = [diagnostic_emission.event_id]
        if diagnostic_emission.limitation_code is not None:
            progress["runtime_diagnostic_event_limitation_code"] = (
                diagnostic_emission.limitation_code
            )
        progress = _n4_proposal_progress_with_budget(
            progress,
            recursive_budget_resolution.model_dump(mode="json"),
        )
        self._control_store.complete_job(
            job_id=job.job_id,
            run_id=run_id,
            capability_manifest_ref=str(capability_manifest_ref),
            progress=progress,
        )
        return

    def _complete_nl_candidate_proposal(
        self,
        context: _ControlNLJobContext,
        compiled: N4CandidateProposalExecution,
        *,
        capacity_candidate: _CapacityCandidateInput | None = None,
    ) -> None:
        """Persist and complete an N4 candidate proposal outcome."""
        job = context.job
        payload = context.payload
        execution_scope = context.execution_scope
        capability_manifest_ref = context.capability_manifest_ref
        intent_band = context.intent_band
        execution_intent_limitation = context.execution_intent_limitation
        recursive_budget_resolution = context.recursive_budget_resolution
        core_run_id = context.core_run_id
        core_run_context = context.core_run_context
        from polisyos.runtime.quality.design_generation import (
            DesignGenerationOrganRun,
        )

        target_scope_progress = {
            "target_world_scope_profile_id": (compiled.target_world_scope_profile_id),
            "target_world_scope_status": compiled.target_world_scope_status,
            "target_world_scope_profile_status": (compiled.target_world_scope_profile_status),
            "target_world_scope_authority": "not_established",
            "target_world_scope_currentness": "not_established",
            "target_world_model_record_ref": (compiled.target_world_model_record_ref),
        }
        if compiled.target_world_scope_profile_limitation_code is not None:
            target_scope_progress["target_world_scope_profile_limitation_code"] = (
                compiled.target_world_scope_profile_limitation_code
            )

        proposal_result = compiled.proposal
        if isinstance(proposal_result, DesignGenerationOrganRun):
            generation_status = proposal_result.result.status
            limitation_code_by_status = {
                "generation_unavailable": "n4_generation_unavailable",
                "preflight_rejected": "n4_model_preflight_rejected",
            }
            limitation_code = limitation_code_by_status.get(generation_status)
            if limitation_code is None:
                raise RuntimeError("n4_candidate_proposal_terminal_status_invalid")

            core_progress: dict[str, object] = {}
            if core_run_context is not None and core_run_id is not None:
                core_manifest_ref = self._finish_generation_run_context(
                    job=job,
                    execution_scope=execution_scope,
                    core_run_id=core_run_id,
                    context=core_run_context,
                    outputs=[],
                    status="error",
                    errors=[{"code": limitation_code}],
                )
                core_progress = self._core_run_progress_fields(
                    job=job,
                    core_run_id=core_run_id,
                    manifest_ref=core_manifest_ref,
                )

            run_id = str(job.run_id or "")
            diagnostic_emission = self._emit_runtime_diagnostic_event(
                execution_scope=execution_scope,
                job_id=job.job_id,
                run_id=run_id,
                execution_profile=job.effective_execution_profile,
                phase="job_execution",
                event_type=("polisyos.runtime.diagnostic.phase_transition.v1"),
                state_before="running",
                state_after="completed",
                payload=payload,
                event_payload={
                    "job_kind": job.kind,
                    "capability_manifest_ref": str(capability_manifest_ref),
                    "execution_band": "candidate",
                    "candidate_computation_status": ("not_established"),
                    "execution_intent_band": intent_band.value,
                    "execution_intent_limitation_code": (execution_intent_limitation),
                    "limitation_code": limitation_code,
                    "n4_status": generation_status,
                    "downstream_stages": {
                        "n5": "not_run",
                        "n8": "not_run",
                        "n9": "not_run",
                        "s8": "not_run",
                    },
                },
                artifact_refs=[str(capability_manifest_ref)],
            )
            simulation_failure = (
                {
                    "simulation_status": "not_run",
                    "simulation_limitation_code": limitation_code,
                }
                if intent_band is ExecutionIntentBand.SIMULATE_ONLY_ATTEMPT
                else {}
            )
            progress = {
                "state": "completed",
                "phase": "natural_language_run",
                "status": "not_established",
                "execution_band": "candidate",
                "candidate_computation_status": "not_established",
                "execution_intent_band": intent_band.value,
                "execution_intent_limitation_code": execution_intent_limitation,
                "proposal_persistence_status": "not_run",
                "limitation_code": limitation_code,
                "stage": "n4_proposal_only",
                "n4_status": generation_status,
                "run_id": run_id,
                "candidate_proposal_ref": None,
                "runtime_diagnostic_event_status": diagnostic_emission.status,
                "diagnostic_event_scope_status": diagnostic_emission.scope_status,
                "n5_status": "not_run",
                "n8_status": "not_run",
                "n9_status": "not_run",
                "s8_status": "not_run",
                **core_progress,
                **simulation_failure,
                **target_scope_progress,
            }
            if diagnostic_emission.event_id is not None:
                progress["diagnostic_event_ids"] = [diagnostic_emission.event_id]
            if diagnostic_emission.limitation_code is not None:
                progress["runtime_diagnostic_event_limitation_code"] = (
                    diagnostic_emission.limitation_code
                )
            progress = _n4_proposal_progress_with_budget(
                progress,
                recursive_budget_resolution.model_dump(mode="json"),
            )
            self._control_store.complete_job(
                job_id=job.job_id,
                run_id=run_id,
                capability_manifest_ref=str(capability_manifest_ref),
                progress=progress,
            )
            return

        from polisyos.runtime.quality.generation_source import (
            GenerationSourceRepository,
            N4CandidateProposalLocator,
            N4CandidateProposalRecordV3,
            N4CandidateProposalSimulationDisposition,
            _generation_source_read_result,
        )

        run_id = str(job.run_id or "")
        raw_request = str(payload.get("request") or "")
        tenant_id = execution_scope.tenant_id
        cell_id = execution_scope.cell_id
        if tenant_id is None or cell_id is None:
            scope_limiter = "candidate_proposal_owner_scope_not_established"
            progress = {
                "state": "completed",
                "phase": "natural_language_run",
                "status": "not_established",
                "execution_band": "candidate",
                "candidate_computation_status": "completed",
                "proposal_persistence_status": "not_established",
                "limitation_code": scope_limiter,
                "runtime_diagnostic_event_status": "not_established",
                "runtime_diagnostic_event_limitation_code": (
                    "diagnostic_event_owner_scope_not_established"
                ),
                "execution_intent_band": intent_band.value,
                "execution_intent_limitation_code": execution_intent_limitation,
                "run_id": run_id,
                "candidate_proposal_ref": None,
                "n5_status": "not_run",
                "n8_status": "not_run",
                "n9_status": "not_run",
                "s8_status": "not_run",
                **target_scope_progress,
            }
            progress = _n4_proposal_progress_with_budget(
                progress,
                recursive_budget_resolution.model_dump(mode="json"),
            )
            self._control_store.complete_job(
                job_id=job.job_id,
                run_id=run_id,
                capability_manifest_ref=str(capability_manifest_ref),
                progress=progress,
            )
            return
        from polisyos.runtime.http.resilience import run_guarded_dependency_operation

        proposal_store = self._artifact_store_for_writer_scope(
            ArtifactTenantContextInfo(tenant_id=tenant_id, cell_id=cell_id)
        )
        repository = GenerationSourceRepository(proposal_store)
        simulation_disposition = (
            N4CandidateProposalSimulationDisposition()
            if intent_band is ExecutionIntentBand.SIMULATE_ONLY_ATTEMPT
            else None
        )
        proposal_ref = run_guarded_dependency_operation(
            self._artifact_store,
            lambda: repository.persist_candidate_proposal(
                job_id=job.job_id,
                run_id=run_id,
                tenant_id=tenant_id,
                cell_id=cell_id,
                raw_request=raw_request,
                problem=compiled.design_problem,
                proposal=proposal_result,
                simulation_disposition=simulation_disposition,
                nl_preflight_cost_events=compiled.nl_preflight_cost_events,
                n4_generation_cost_events=compiled.n4_generation_cost_events,
                core_run_id=core_run_id,
                control_job_attempt=(job.attempt if core_run_id is not None else None),
            ),
        )
        proposal_locator = N4CandidateProposalLocator(artifact_ref=proposal_ref)
        with repository.capture_read_provenance() as read_trace:
            proposal_record = run_guarded_dependency_operation(
                self._artifact_store,
                lambda: repository.load_candidate_proposal_for_served_job(
                    proposal_locator,
                    job_id=job.job_id,
                    run_id=run_id,
                    tenant_id=tenant_id,
                    cell_id=cell_id,
                    raw_request=raw_request,
                ),
            )
        if type(proposal_record) is not N4CandidateProposalRecordV3:
            raise RuntimeError("n4_candidate_proposal_current_cost_source_missing")
        read_result = _generation_source_read_result(proposal_record, read_trace)
        if read_result is None:
            raise RuntimeError("generation_source_read_provenance_missing")
        generation_source_read_provenance = read_result.progress_projection()
        if (
            generation_source_read_provenance["selected_artifact_id"]
            != str(proposal_ref.artifact_id)
            or generation_source_read_provenance["selected_manifest_profile_sha256"]
            != proposal_ref.manifest_profile_sha256
        ):
            raise RuntimeError("generation_source_read_selection_mismatch")
        simulation_disposition_record = getattr(proposal_record, "simulation_disposition", None)
        if (
            intent_band is ExecutionIntentBand.SIMULATE_ONLY_ATTEMPT
            and simulation_disposition_record is None
        ):
            raise RuntimeError("simulate_only_n4_proposal_disposition_missing")
        if (
            intent_band is not ExecutionIntentBand.SIMULATE_ONLY_ATTEMPT
            and simulation_disposition_record is not None
        ):
            raise RuntimeError("non_simulation_job_received_simulation_disposition")
        core_progress = {}
        capacity_handoff_ref = None
        if core_run_context is not None and core_run_id is not None:
            if capacity_candidate is not None:
                from polisyos.runtime.quality.capacity_candidate_handoff import (
                    CapacityCandidateHandoffScope,
                    persist_capacity_candidate_handoff,
                )

                self._require_current_generation_job_attempt(job)
                capacity_handoff_ref = persist_capacity_candidate_handoff(
                    self._artifact_store,
                    selection=capacity_candidate.selection,
                    framing=capacity_candidate.framing,
                    snapshot_ref=capacity_candidate.snapshot_ref,
                    owner=CapacityCandidateHandoffScope(
                        run_id=core_run_id,
                        control_run_id=run_id,
                        control_job_id=job.job_id,
                        control_job_attempt=job.attempt,
                        tenant_id=tenant_id,
                        cell_id=cell_id,
                    ),
                    proposal_ref=proposal_ref,
                )
                for dependency in capacity_candidate.dependency_refs:
                    core_run_context.add_input(dependency)
            core_manifest_ref = self._publish_generation_run(
                job=job,
                payload=payload,
                execution_scope=execution_scope,
                core_run_id=core_run_id,
                run_context=core_run_context,
                proposal_ref=proposal_ref,
                capacity_handoff_ref=capacity_handoff_ref,
            )
            core_progress = self._core_run_progress_fields(
                job=job,
                core_run_id=core_run_id,
                manifest_ref=core_manifest_ref,
            )
        progress = {
            "state": "completed",
            "phase": "natural_language_run",
            "status": (
                "not_established"
                if execution_intent_limitation is not None
                else proposal_record.status
            ),
            "execution_band": proposal_record.execution_band,
            "limitation_code": (execution_intent_limitation or proposal_record.limitation_code),
            "candidate_proposal_limitation_code": proposal_record.limitation_code,
            "candidate_computation_status": "completed",
            "stage": proposal_record.stage,
            "run_id": run_id,
            "candidate_proposal_ref": proposal_locator.model_dump(mode="json"),
            "generation_source_read_provenance": generation_source_read_provenance,
            "execution_intent_band": intent_band.value,
            "execution_intent_limitation_code": execution_intent_limitation,
            "n5_status": proposal_record.n5_status,
            "n8_status": proposal_record.n8_status,
            "n9_status": proposal_record.n9_status,
            "s8_status": proposal_record.s8_status,
            **core_progress,
            **target_scope_progress,
        }
        from polisyos.runtime.quality.program_composition import candidate_program_review

        if candidate_program_review(proposal_record.problem) is not None:
            progress.update(
                program_review_status="not_established",
                program_review_option_count=0,
                program_review_limitation_code="program_membership_not_established",
            )
        if simulation_disposition_record is not None:
            progress["simulation_status"] = simulation_disposition_record.status
            progress["simulation_limitation_code"] = simulation_disposition_record.reason_code
        if capacity_handoff_ref is not None:
            progress["capacity_candidate_handoff_ref"] = capacity_handoff_ref.model_dump(
                mode="json"
            )
        progress = _n4_proposal_progress_with_budget(
            progress,
            recursive_budget_resolution.model_dump(mode="json"),
        )
        self._control_store.complete_job(
            job_id=job.job_id,
            run_id=run_id,
            capability_manifest_ref=str(capability_manifest_ref),
            progress=progress,
        )
        self._emit_runtime_diagnostic_event(
            execution_scope=execution_scope,
            job_id=job.job_id,
            run_id=run_id,
            execution_profile=job.effective_execution_profile,
            phase="job_execution",
            event_type="polisyos.runtime.diagnostic.phase_transition.v1",
            state_before="running",
            state_after="completed",
            payload=payload,
            event_payload={
                "job_kind": job.kind,
                "capability_manifest_ref": str(capability_manifest_ref),
                "candidate_proposal_ref": proposal_locator.model_dump(mode="json"),
                "generation_source_read_provenance": generation_source_read_provenance,
                "execution_band": proposal_record.execution_band,
                "execution_intent_band": intent_band.value,
                "execution_intent_limitation_code": execution_intent_limitation,
                "limitation_code": proposal_record.limitation_code,
                "downstream_stages": {
                    "n5": proposal_record.n5_status,
                    "n8": proposal_record.n8_status,
                    "n9": proposal_record.n9_status,
                    "s8": proposal_record.s8_status,
                },
            },
            artifact_refs=[
                str(capability_manifest_ref),
                str(proposal_ref.artifact_id),
            ],
        )
        return

    def _prepare_candidate_experiment_policies_after_completion(self, source_job_id: str) -> None:
        """Prepare optional candidate experiment policies for a completed NL job."""
        if not self._registry_providers.candidate_unpriced_policy_templates:
            return

        try:
            from polisyos.runtime.quality.candidate_experiment_policy_issuer import (
                prepare_candidate_experiment_policies_for_completed_job,
            )

            prepare_candidate_experiment_policies_for_completed_job(
                control_service=self,
                source_job_id=source_job_id,
            )
        except Exception as exc:
            import logging

            logging.getLogger(__name__).warning(
                "Candidate experiment policy preparation failed for completed job "
                "job_id=%s error_type=%s",
                source_job_id,
                type(exc).__name__[:80],
            )

    def _complete_nl_candidate_only_result(self, context: _ControlNLJobContext) -> None:
        """Reject an unexpected recursive result for candidate-only intent."""
        job = context.job
        payload = context.payload
        execution_scope = context.execution_scope
        capability_manifest_ref = context.capability_manifest_ref
        intent_band = context.intent_band
        limitation = "candidate_only_compiled_result_not_admitted"
        run_id = str(job.run_id or "")
        diagnostic_emission = self._emit_runtime_diagnostic_event(
            execution_scope=execution_scope,
            job_id=job.job_id,
            run_id=run_id,
            execution_profile=job.effective_execution_profile,
            phase="job_execution",
            event_type="polisyos.runtime.diagnostic.phase_transition.v1",
            state_before="running",
            state_after="completed",
            payload=payload,
            event_payload={
                "job_kind": job.kind,
                "capability_manifest_ref": str(capability_manifest_ref),
                "execution_band": "candidate",
                "candidate_computation_status": "not_established",
                "execution_intent_band": intent_band.value,
                "execution_intent_limitation_code": limitation,
                "limitation_code": limitation,
                "n4_status": "not_established",
                "downstream_stages": {
                    "n5": "not_run",
                    "n8": "not_run",
                    "n9": "not_run",
                    "s8": "not_run",
                    "publication": "not_run",
                },
            },
            artifact_refs=[str(capability_manifest_ref)],
        )
        progress = {
            "state": "completed",
            "phase": "natural_language_run",
            "status": "not_established",
            "execution_band": "candidate",
            "candidate_computation_status": "not_established",
            "execution_intent_band": intent_band.value,
            "execution_intent_limitation_code": limitation,
            "limitation_code": limitation,
            "stage": "candidate_only_result_rejected",
            "n4_status": "not_established",
            "run_id": run_id,
            "candidate_proposal_ref": None,
            "runtime_diagnostic_event_status": diagnostic_emission.status,
            "diagnostic_event_scope_status": diagnostic_emission.scope_status,
            "n5_status": "not_run",
            "n8_status": "not_run",
            "n9_status": "not_run",
            "s8_status": "not_run",
            "publication_status": "not_run",
        }
        if diagnostic_emission.event_id is not None:
            progress["diagnostic_event_ids"] = [diagnostic_emission.event_id]
        if diagnostic_emission.limitation_code is not None:
            progress["runtime_diagnostic_event_limitation_code"] = (
                diagnostic_emission.limitation_code
            )
        self._control_store.complete_job(
            job_id=job.job_id,
            run_id=run_id,
            capability_manifest_ref=str(capability_manifest_ref),
            progress=progress,
        )
        return

    def _complete_nl_simulation_result(
        self,
        context: _ControlNLJobContext,
        compiled: CompiledRecursiveGenerationCycleRun,
    ) -> None:
        """Persist the simulate-only compiled result without normative publication."""
        job = context.job
        payload = context.payload
        execution_scope = context.execution_scope
        capability_manifest_ref = context.capability_manifest_ref
        intent_band = context.intent_band
        core_run_id = context.core_run_id
        core_run_context = context.core_run_context
        cycle_substrate_context_job_ref = context.cycle_substrate_context_job_ref
        cycle_substrate_context_job_selected_ref = context.cycle_substrate_context_job_selected_ref
        candidate_outputs = self._completed_candidate_n5_output_refs(context, compiled)
        generic_outputs, generic_initial_seeds = self._completed_generic_initial_observations(
            context, compiled
        )
        completed_outputs = (*candidate_outputs, *generic_outputs)
        authored_inputs: tuple[ArtifactRef, ...] = ()
        authored_roles: tuple[str, ...] = ()
        authored_basis = compiled._authored_joint_requirement_basis
        if authored_basis is not None:
            from polisyos.runtime.quality.acquisition_planner import (
                validate_persisted_data_requirement_compilation_report,
            )

            binding, source = authored_basis.binding, authored_basis.source
            if (
                source.job_id != job.job_id
                or source.run_id != job.run_id
                or source.tenant_id != execution_scope.tenant_id
                or source.cell_id != execution_scope.cell_id
                or source.n4_source_ref != compiled.n4_recursive_source_ref
                or validate_persisted_data_requirement_compilation_report(
                    self._artifact_store, binding, authored_source=source
                )
            ):
                raise ValueError("authored_joint_requirement_report_completion_source_mismatch")
            authored_inputs = (binding.compiler_report_ref,)
            authored_roles = ("authored_joint_candidate_requirements",)
        compiled_artifact_ref = self._put_json_artifact_ref(
            compiled.model_dump(mode="json"),
            kind="runtime.compiled_recursive_generation_cycle",
            schema_name=("polisyos.runtime.CompiledRecursiveGenerationCycleRun"),
            inputs=[*completed_outputs, *authored_inputs],
            input_roles=(
                *("completed_candidate_simulation" for _ in candidate_outputs),
                *("completed_generic_initial_observation" for _ in generic_outputs),
                *authored_roles,
            ),
            tenant_context=(
                ArtifactTenantContextInfo(
                    tenant_id=execution_scope.tenant_id,
                    cell_id=execution_scope.cell_id,
                )
                if execution_scope.status == "established" and execution_scope.tenant_id is not None
                else None
            ),
        )
        run_id = str(job.run_id or "")
        core_progress: dict[str, object] = {}
        if core_run_context is not None and core_run_id is not None:
            core_manifest_ref = self._publish_generation_run(
                job=job,
                payload=payload,
                execution_scope=execution_scope,
                core_run_id=core_run_id,
                run_context=core_run_context,
                compiled_run_ref=compiled_artifact_ref,
                candidate_output_refs=completed_outputs,
            )
            core_progress = self._core_run_progress_fields(
                job=job,
                core_run_id=core_run_id,
                manifest_ref=core_manifest_ref,
            )
        compiled_ref = str(compiled_artifact_ref.artifact_id)
        progress = {
            "state": "completed",
            "phase": "natural_language_run",
            "status": "simulation_only",
            "execution_band": "candidate",
            "candidate_computation_status": "completed",
            "execution_intent_band": intent_band.value,
            "execution_intent_limitation_code": None,
            "compiled_recursive_generation_cycle_ref": compiled_ref,
            "normative_disposition_status": "not_run",
            "s8_status": "not_run",
            "publication_status": "not_run",
            "run_id": run_id,
            **core_progress,
            "compiled_recursive_generation_cycle_artifact_ref": (
                compiled_artifact_ref.model_dump(mode="json")
            ),
            **(
                {
                    "cycle_substrate_context_job_ref": (cycle_substrate_context_job_ref),
                    "cycle_substrate_context_job_selected_ref": (
                        cycle_substrate_context_job_selected_ref.model_dump(mode="json")
                    ),
                }
                if (
                    cycle_substrate_context_job_ref is not None
                    and cycle_substrate_context_job_selected_ref is not None
                )
                else {}
            ),
        }
        if compiled.recursive_budget_resolution is not None:
            progress["recursive_budget_resolution"] = (
                compiled.recursive_budget_resolution.model_dump(mode="json")
            )
        self._revalidate_generic_initial_completion(context, generic_initial_seeds)
        from polisyos.core.security import TenantContext
        from polisyos.runtime.http.services.control.generation_cycle import (
            _N4AdvisoryMemoryPublication,
        )

        publication = compiled._n4_advisory_memory_publication
        retention_profile = None
        if (
            type(publication) is _N4AdvisoryMemoryPublication
            and publication.verified_scope is not None
            and publication.verified_scope is context.verified_nl_job_scope
        ):
            try:
                selected_profile = self._registry_providers.advisory_memory_profile_for(
                    TenantContext(
                        tenant_id=publication.verified_scope.tenant_id,
                        cell_id=publication.verified_scope.cell_id,
                    )
                )
                if selected_profile is publication.profile:
                    retention_profile = selected_profile
            except Exception as exc:
                import logging

                logging.getLogger(__name__).warning(
                    "N4 advisory profile revalidation withheld job_id=%s error_type=%s",
                    job.job_id,
                    type(exc).__name__[:80],
                )
        candidate_publication = self._persist_candidate_normative_applicability_projection(
            job=job,
            compiled=compiled,
            compiled_ref=compiled_artifact_ref,
            execution_scope=execution_scope,
        )
        progress.update(
            self._candidate_normative_applicability_publication_fields(
                publication=candidate_publication
            )
        )
        self._control_store.complete_job(
            job_id=job.job_id,
            run_id=run_id,
            capability_manifest_ref=str(capability_manifest_ref),
            progress=progress,
            generic_model_input_initial_frontiers=tuple(
                seed.frontier for seed in generic_initial_seeds
            ),
            n4_advisory_memory_retention_profile=retention_profile,
        )
        self._emit_runtime_diagnostic_event(
            execution_scope=execution_scope,
            job_id=job.job_id,
            run_id=run_id,
            execution_profile=job.effective_execution_profile,
            phase="job_execution",
            event_type=("polisyos.runtime.diagnostic.phase_transition.v1"),
            state_before="running",
            state_after="completed",
            payload=payload,
            event_payload={
                "job_kind": job.kind,
                "execution_band": "candidate",
                "execution_intent_band": intent_band.value,
                "candidate_computation_status": "completed",
                "normative_disposition_status": "not_run",
                "s8_status": "not_run",
                "publication_status": "not_run",
                "projection_authority": "runtime_event_only",
            },
            artifact_refs=[
                str(capability_manifest_ref),
                *([str(core_progress["manifest_ref"])] if core_progress else []),
                compiled_ref,
                *(
                    [cycle_substrate_context_job_ref]
                    if cycle_substrate_context_job_ref is not None
                    else []
                ),
            ],
        )
        self._prepare_candidate_experiment_policies_after_completion(job.job_id)
        return
