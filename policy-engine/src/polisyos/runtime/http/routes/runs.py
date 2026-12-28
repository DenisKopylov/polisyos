"""Public routes runs module API."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from time import monotonic
from typing import TYPE_CHECKING, Annotated, Any, Literal, Never, Protocol, cast

from pydantic import ValidationError

from polisyos.common.canonical_profile import CanonicalProfileRefusalError
from polisyos.core.artifacts import (
    ArtifactID,
    ArtifactIntegrityError,
    ArtifactOwnershipError,
    ArtifactRef,
    SelectedProfileVerificationReader,
    artifact_ref_for_manifest,
    artifact_ref_identity_key,
    raise_artifact_read_access_error,
    read_core_json_artifact,
    read_core_json_artifact_bounded,
    read_core_manifest_profile,
    read_core_manifest_profile_bounded,
)
from polisyos.core.contracts.control import (
    ProductionApprovalOverrideRequest,
    ProductionApprovalRequest,
    ProductionApprovalResponse,
)
from polisyos.core.contracts.runtime import (
    MODEL_INPUT_INVENTORY_PAGE_SIZE,
    AgentPipelineResponse,
    ArtifactLineageView,
    CompareCandidatesResponse,
    CompareRunResponse,
    CompletedExAnteCandidateComparisonResponse,
    CompletedExAnteCandidateRanking,
    DirectMethodExecutionRunProjection,
    MethodExecutionProducerDiagnostic,
    MethodMetricCandidateScore,
    MethodMetricProjectionResponse,
    RunCandidateBlockedAcquisitionHistoryEntryV1,
    RunCandidateEvaluationAttemptProjection,
    RunCandidateSimulationAcquiredOutcomeRevision,
    RunCandidateSimulationAcquisitionHistoryEntry,
    RunCandidateSimulationAcquisitionHistoryEntryV3,
    RunCandidateSimulationAcquisitionHistoryEntryV4,
    RunCandidateSimulationAcquisitionHistoryEntryV5,
    RunCandidateSimulationChildProfileBinding,
    RunCandidateSimulationModelRevision,
    RunCandidateSimulationN5Observation,
    RunCandidateSimulationN5ResultBody,
    RunCandidateSimulationN8ChildSourceBinding,
    RunCandidateSimulationProjection,
    RunCandidateSimulationRetainedEvaluation,
    RunCandidateSourceCurrentProjection,
    RunCandidateValueMethodProjection,
    RunConditionalTransportCandidateProjection,
    RunDetailsResponse,
    RunEvidenceContextResponse,
    RunEvidenceContextView,
    RunFailedCandidateSimulationProjection,
    RunGenericCycleModelInputPortProjection,
    RunGenericCycleModelInputRoutingProjection,
    RunGenericCycleSimulationChildProfileBinding,
    RunGenericCycleSimulationN5Observation,
    RunGenericCycleSimulationN5ResultBody,
    RunGenericCycleSimulationN6CycleHistoryEntry,
    RunGenericCycleSimulationProjection,
    RunLineageResponse,
    RunModelInputInitialObservation,
    RunModelInputInitialObservationsProjection,
    RunModelInputUseActionSelector,
    RunModelInputUseActionsProjection,
    RunModelInputUseBlockedSourceProjection,
    RunModelInputUseN5SuccessorProjection,
    RunModelInputUseN5SuccessorProjectionV2,
    RunModelInputUseN5SuccessorResponse,
    RunNativeGenericAcquisitionHistoryEntryV1,
    RunNativeGenericBlockedAcquisitionHistoryEntryV1,
    RunNodesResponse,
    RunOperatorDiagnostic,
    RunQuantitiesResponse,
    RunRecursiveCycleBranchFailure,
    RunRecursiveCycleCheckpoint,
    RunsBatchRequest,
    RunsBatchResponse,
    RunsListResponse,
    RunTerminality,
    RunTimelineResponse,
    RunWorkflowResponse,
    SourceKind,
    TemporalScope,
    TemporalSurfaceSupport,
)
from polisyos.core.security import tenant_scope
from polisyos.fabric.evidence.decision_data import (
    FabricDecisionDataResponse,
)
from polisyos.fabric.evidence.decision_data import (
    TemporalRef as FabricTemporalRef,
)
from polisyos.runtime.http.authorization import (
    BoundActionPermissionVerification,
    OptionalActionPermissionResult,
    RelatedRunBindingSource,
    ResourceBindingSource,
    ResourceBindingSpec,
    principal_from_access_scope,
    require_action_permission,
    require_optional_action_permission,
)
from polisyos.runtime.http.container import (
    get_runtime_container,
    resolve_acquisition_action_service,
    resolve_production_approval_resolver,
)
from polisyos.runtime.http.dependencies import (
    RuntimeApiContext,
    build_meta,
    continuation_recipient_fingerprint,
    enforce_artifact_tenant_access,
    enforce_run_tenant_access,
    ensure_request_id,
    get_runtime_api_context,
    record_data_access_audit,
    require_access_cell_id,
    require_access_scope,
    set_authz_resource,
)
from polisyos.runtime.http.errors import (
    CANONICAL_PROFILE_REFUSAL_RESPONSES,
    RuntimeDependencyError,
    RuntimeHTTPError,
    bad_request,
    conflict,
    forbidden,
    not_found,
    service_unavailable,
    unprocessable_entity,
)
from polisyos.runtime.http.permissions import RuntimePermission, permissions_for_roles
from polisyos.runtime.http.resource_binding import (
    BindingAuthority,
    BoundAuthorizationResource,
    _require_bound_comparison_members,
    _resolve_bound_method_metric_indexed_run,
    _resolve_method_execution_indexed_run,
    production_approval_inputs_from_bound_request,
)
from polisyos.runtime.http.response_policies import add_run_link_relations
from polisyos.runtime.http.services.acquisition_n5_projection import (
    CandidateSimulationScopeNotEstablishedError,
    build_candidate_n5_result_body,
    read_selected_n5_result_manifest,
)
from polisyos.runtime.http.services.acquisition_n5_projection import (
    build_candidate_simulation_result_payload as _build_candidate_simulation_result_payload,
)
from polisyos.runtime.http.services.artifact_inspector import (
    INSPECTOR_MANIFEST_MAX_BYTES,
    ArtifactSurfaceAdmissionError,
)
from polisyos.runtime.http.services.authority_values import (
    RunAuthorityProjection,
    RunStressScenarioProjection,
    build_run_authority_projection,
    read_run_sensitivity_diagnostic,
)
from polisyos.runtime.http.services.candidate_hte_packet_projection import (
    DECISION_PACKET_CANDIDATE_READ_LIMITS,
    CandidateDecisionPacketHTEProjection,
    CandidatePacketProjectionRefusalError,
    candidate_packet_source_selector,
    project_candidate_hte_packet,
    require_candidate_projection_scope,
    require_exact_candidate_packet_ref,
    require_same_candidate_source_run,
    validate_bounded_candidate_packet,
)
from polisyos.runtime.http.services.case_inspection import CaseInspectionService
from polisyos.runtime.http.services.case_inspection_contracts import (
    CaseInspectionResponse,
)
from polisyos.runtime.http.services.channel_contracts import (
    RunDetailSnapshot,
    RunsListSnapshot,
    RunsListSnapshotPage,
    RunsListSnapshotRun,
    RunsLiveSnapshot,
    RunsStreamTimeout,
    validate_runs_channel_data_event,
)
from polisyos.runtime.http.services.debug import (
    RETAINED_NL_GENERATION_UNAVAILABLE_WARNING,
    _RetainedEvidenceUnavailableError,
)
from polisyos.runtime.http.services.human_decision_contracts import (
    HumanDecisionWriteContext,
)
from polisyos.runtime.http.services.human_decisions import HumanDecisionPersistenceError
from polisyos.runtime.http.services.lineage import LineageSurfaceAdmissionError
from polisyos.runtime.http.services.migration_inspection import MigrationInspectionRefusedError
from polisyos.runtime.http.services.policy_bundle_view import (
    PolicyBundleAudience,
    PolicyBundleViewRefusedError,
    policy_bundle_audience,
)
from polisyos.runtime.http.services.predictive_calibration import (
    PredictiveCalibrationError,
    PredictiveCalibrationRequest,
    PredictiveCalibrationResponse,
    load_run_predictive_calibration,
    produce_run_predictive_calibration,
)
from polisyos.runtime.http.services.retained_fabric_input_scope import (
    read_retained_fabric_input_scope,
)
from polisyos.runtime.http.services.run_design_workspace import (
    RUN_DESIGN_WORKSPACE_MISSING_EXAMPLE,
    RunDesignWorkspaceExecutorProjection,
    RunDesignWorkspaceProjection,
    read_run_design_workspace,
    read_run_design_workspace_executor,
)
from polisyos.runtime.http.services.run_index import (
    COMPARE_DEFAULT_PAGE_SIZE,
    COMPARE_MAX_PAGE_SIZE,
    RUN_LIST_DEFAULT_PAGE_SIZE,
    RUN_LIST_MAX_PAGE_SIZE,
    RunIndexCursorError,
    RunInventoryWindow,
)
from polisyos.runtime.http.services.run_paper_contracts import (
    AuthorityAbstainingRunPaperCase,
    CapacityCandidateRunPaperCase,
    RunPaperPacket,
    RunPaperReplayConflictError,
    RunPaperReplayQuery,
    RunPaperReplaySyntaxError,
    RunPaperSourceError,
)
from polisyos.runtime.http.services.run_paper_projection import (
    RunPaperProjectionService,
)
from polisyos.runtime.http.services.source_retirement import (
    SourceRetirementService,
    prepare_source_delivery,
)
from polisyos.runtime.http.step_up import (
    StepUpAssertionVerification,
    StepUpClass,
    require_step_up,
)
from polisyos.runtime.quality import (
    ProductionApprovalIssuanceInput,
    ProductionApprovalResolutionError,
    build_resolved_production_approval_packet,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from fastapi import APIRouter, Depends, Query, Request, Response
    from fastapi.responses import StreamingResponse

    from polisyos.core.artifacts import ArtifactStore, CoreJSONArtifactStore
    from polisyos.core.artifacts.manifest import ArtifactManifest
    from polisyos.core.artifacts.manifest import InputRef as CoreInputRef
    from polisyos.core.security import AccessScope
    from polisyos.ir import InputRef as IRInputRef
    from polisyos.runtime.http.services.acquisition_action_service import AcquisitionActionService
    from polisyos.runtime.http.services.control_plane_store import (
        AcquisitionEvaluationFrontierKey,
        AcquisitionEvaluationFrontierRecord,
    )
    from polisyos.runtime.http.services.run_index import IndexedRunRecord
    from polisyos.runtime.quality.acquisition_evaluation import (
        AcquisitionSelectedEvaluation,
        CandidateExperimentTerminalHistory,
    )
    from polisyos.runtime.quality.candidate_simulation import (
        CandidateSimulationExecutionV4,
        CandidateSimulationN5InputV4,
        CandidateSimulationN5InputV5,
    )
    from polisyos.runtime.quality.generation_cycle import (
        CandidateSourceReentryReceipt,
        GenerationCycleContextHistoryProjection,
        GenerationCycleRun,
    )
    from polisyos.runtime.quality.generation_source import (
        GenerationSourceHandoff,
        N4CandidateScenarioSourceRecordV1,
        _CandidateSimulationV5NumericalRead,
    )
    from polisyos.runtime.quality.model_input_requirements import SelectedProgramGraphInputBasis
    from polisyos.runtime.quality.recursive_generation_cycle import (
        RecursiveGenerationCyclePartialRunV2,
        RecursiveGenerationCyclePartialRunV3,
        RecursiveGenerationCycleRun,
    )
    from polisyos.runtime.quality.substrate_registry import CatalogServingSourcePaths
else:
    try:  # pragma: no cover - optional runtime dependency
        from fastapi import APIRouter, Depends, Query, Request, Response
        from fastapi.responses import StreamingResponse
    except ModuleNotFoundError:  # pragma: no cover
        APIRouter = cast("Any", None)
        Depends = cast("Any", None)
        Query = cast("Any", None)
        Request = cast("Any", Any)
        Response = cast("Any", Any)
        StreamingResponse = cast("Any", Any)


def _build_router() -> APIRouter:
    if APIRouter is None:  # pragma: no cover - runtime dependency guard
        raise RuntimeError("runtime HTTP routes require FastAPI to be installed")
    return APIRouter(prefix="/api/v1/runs", tags=["runtime-runs"])


router = _build_router()
_GET_RUN_PAPER_AUTHZ = require_action_permission(
    RuntimePermission.RUNS_REVIEW,
    ResourceBindingSpec(
        source=ResourceBindingSource.TENANT_COLLECTION,
        resource_kind="runtime.run_paper",
        allow_empty_body=True,
    ),
)
_GET_CASE_INSPECTION_AUTHZ = require_action_permission(
    RuntimePermission.RUNS_REVIEW,
    ResourceBindingSpec(
        source=ResourceBindingSource.TENANT_COLLECTION,
        resource_kind="runtime.case_inspection",
        allow_empty_body=True,
    ),
)
_GET_DESIGN_WORKSPACE_EXECUTOR_AUTHZ = require_action_permission(
    RuntimePermission.RUNS_VIEW,
    ResourceBindingSpec(
        source=ResourceBindingSource.OWNED_EXISTING_PATH,
        resource_kind="runtime.run.design_workspace_executor",
        path_parameter="run_id",
        allow_empty_body=True,
    ),
)
_CREATE_RUN_PREDICTIVE_CALIBRATION_AUTHZ = require_action_permission(
    RuntimePermission.RUNS_FEEDBACK_EVALUATE,
    ResourceBindingSpec(
        source=ResourceBindingSource.OWNED_EXISTING_PATH,
        resource_kind="runtime.run.predictive_calibration",
        path_parameter="run_id",
    ),
)
_GET_RUN_PREDICTIVE_CALIBRATION_AUTHZ = require_action_permission(
    RuntimePermission.RUNS_REVIEW,
    ResourceBindingSpec(
        source=ResourceBindingSource.OWNED_EXISTING_PATH,
        resource_kind="runtime.run.predictive_calibration",
        path_parameter="run_id",
        allow_empty_body=True,
    ),
)
_GET_RUN_METHOD_METRICS_AUTHZ = require_action_permission(
    RuntimePermission.RUNS_REVIEW,
    ResourceBindingSpec(
        source=ResourceBindingSource.OWNED_EXISTING_PATH,
        resource_kind="runtime.run.method_metrics",
        path_parameter="run_id",
        allow_empty_body=True,
    ),
)
_GET_RUN_METHOD_COMPARISON_AUTHZ = require_action_permission(
    RuntimePermission.RUNS_REVIEW,
    ResourceBindingSpec(
        source=ResourceBindingSource.OWNED_EXISTING_PATH,
        resource_kind="runtime.run.method_metrics",
        path_parameter="run_id",
        allow_empty_body=True,
        related_run_source=RelatedRunBindingSource.COMPLETED_EX_ANTE_COMPARISON,
    ),
)
_GET_RUN_CANDIDATE_PACKET_AUTHZ = require_action_permission(
    RuntimePermission.RUNS_REVIEW,
    ResourceBindingSpec(
        source=ResourceBindingSource.OWNED_EXISTING_PATH,
        resource_kind="runtime.run.method_execution_selection",
        path_parameter="run_id",
        path_selector_parameters=("packet_id",),
        query_selector_parameters=("manifest_profile_sha256",),
        allow_empty_body=True,
    ),
)
_GET_RUN_METHOD_SELECTION_AUTHZ = require_optional_action_permission(
    RuntimePermission.RUNS_REVIEW,
    ResourceBindingSpec(
        source=ResourceBindingSource.OWNED_EXISTING_PATH,
        resource_kind="runtime.run.method_execution_selection",
        path_parameter="run_id",
        allow_empty_body=True,
    ),
)
_GET_RUN_MODEL_INPUT_USE_RESULT_AUTHZ = require_action_permission(
    RuntimePermission.RUNS_REVIEW,
    ResourceBindingSpec(
        source=ResourceBindingSource.OWNED_EXISTING_PATH,
        resource_kind="runtime.run.model_input_use_result",
        path_parameter="run_id",
        path_selector_parameters=("job_id",),
        allow_empty_body=True,
    ),
)
_GET_RUNS_BATCH_AUTHZ = require_action_permission(
    RuntimePermission.RUNS_BATCH_READ,
    ResourceBindingSpec(
        source=ResourceBindingSource.OWNED_EXISTING_BATCH,
        resource_kind="runtime.run.batch",
        body_field="run_ids",
    ),
)
_CREATE_PRODUCTION_APPROVAL_AUTHZ = require_action_permission(
    RuntimePermission.RUNS_PRODUCTION_APPROVAL_CREATE,
    ResourceBindingSpec(
        source=ResourceBindingSource.OWNED_EXISTING_PATH,
        resource_kind="runtime.run.production_approval",
        path_parameter="run_id",
    ),
)
_CREATE_PRODUCTION_APPROVAL_STEP_UP = require_step_up(
    StepUpClass.PRODUCTION_APPROVAL,
)


def _validated_production_approval_override(
    request: Request,
    body: ProductionApprovalRequest,
) -> ProductionApprovalOverrideRequest | None:
    """Bind override attribution to the verified step-up subject."""
    override = body.override
    if override is None:
        return None
    verification = getattr(request.state, "step_up_verification", None)
    if (
        type(verification) is not StepUpAssertionVerification
        or verification.context.step_up_class is not StepUpClass.PRODUCTION_APPROVAL
    ):
        raise forbidden(
            "Production approval override lacks a bound step-up proof",
            code="production_approval_override_step_up_unbound",
        )
    if override.reviewer_identity != verification.context.subject:
        raise forbidden(
            "Override reviewer identity must equal the verified step-up subject",
            code="production_approval_override_identity_mismatch",
        )
    if override.signature is not None:
        raise forbidden(
            "Client-asserted approval signatures are not authority",
            code="production_approval_client_signature_forbidden",
        )
    return override


def _candidate_simulation_refusal(
    *,
    run_id: str,
    limitation_code: str,
    source_ref: Any = None,
) -> RunCandidateSimulationProjection:
    """Build a strict refusal while keeping the authorized RunDetails readable."""
    return RunCandidateSimulationProjection(
        run_id=run_id,
        artifact_status="not_established",
        source_ref=source_ref,
        limitation_code=limitation_code,
    )


def _candidate_simulation_checkpoint(
    recursive_run: Any,
) -> RunRecursiveCycleCheckpoint | None:
    """Project only persisted recursive traversal state, preserving stop type."""
    from polisyos.runtime.quality.recursive_generation_cycle import (
        RecursiveCycleFailedNode,
        RecursiveCycleNode,
        RecursiveCyclePendingNode,
        RecursiveGenerationCyclePartialRunV2,
        RecursiveGenerationCyclePartialRunV3,
    )

    if isinstance(recursive_run, RecursiveGenerationCyclePartialRunV2):
        completed = tuple(
            node.node_ref for node in recursive_run.nodes if isinstance(node, RecursiveCycleNode)
        )
        terminals = {
            node.node_ref: node.terminal.kind.value
            for node in recursive_run.nodes
            if isinstance(node, RecursiveCycleNode) and not node.child_refs
        }
        return RunRecursiveCycleCheckpoint(
            schema_version="policyos.runtime.recursive_cycle_checkpoint.v1",
            budget_stop_node_ref=recursive_run.budget_stop_node_ref,
            pending_frontier=recursive_run.frontier_node_refs,
            completed_design_refs=completed,
            leaf_terminal_kinds=terminals,
        )
    if isinstance(recursive_run, RecursiveGenerationCyclePartialRunV3):
        failed_nodes = tuple(
            node for node in recursive_run.nodes if isinstance(node, RecursiveCycleFailedNode)
        )
        completed = tuple(
            node.node_ref for node in recursive_run.nodes if isinstance(node, RecursiveCycleNode)
        )
        pending = tuple(
            node.node_ref
            for node in recursive_run.nodes
            if isinstance(node, RecursiveCyclePendingNode)
        )
        failures = tuple(
            RunRecursiveCycleBranchFailure(
                failed_branch_ref=node.node_ref,
                origin_node_ref=node.failure.origin_node_ref,
                stage=node.failure.stage,
                exception_type=node.failure.exception_type,
                error_code=node.failure.error_code,
                error_message=node.failure.error_message,
            )
            for node in failed_nodes
        )
        return RunRecursiveCycleCheckpoint(
            schema_version="policyos.runtime.recursive_cycle_checkpoint.v2",
            pending_frontier=pending,
            completed_design_refs=completed,
            leaf_terminal_kinds={
                node.node_ref: node.terminal.kind.value
                for node in recursive_run.nodes
                if isinstance(node, RecursiveCycleNode) and not node.child_refs
            },
            failed_branches=failures,
        )
    return None


def _selected_target_baseline_hashes(
    before: CandidateSimulationN5InputV5, after: CandidateSimulationN5InputV5
) -> tuple[str, str] | None:
    """Hash the exact selected target baseline before and after N5 re-entry."""

    if before.materialization.target_world_slot != after.materialization.target_world_slot:
        return None
    target_slot = before.materialization.target_world_slot
    before_value = before.profile.n5.baseline_state.get(target_slot)
    after_value = after.profile.n5.baseline_state.get(target_slot)
    if before_value is None or after_value is None:
        return None
    from polisyos.core.canon import CanonSpec, to_canonical_bytes

    def digest(value: float) -> str:
        payload = {"target_world_slot": target_slot, "baseline_value": value}
        return (
            "sha256:"
            + hashlib.sha256(
                to_canonical_bytes(payload, CanonSpec(forbid_floats=False))
            ).hexdigest()
        )

    hashes = digest(before_value), digest(after_value)
    return hashes


def _acquisition_selected_n5_observation(
    *,
    selected: AcquisitionSelectedEvaluation | RunCandidateSimulationRetainedEvaluation,
    store: Any,
    tenant_id: str,
    cell_id: str,
) -> RunCandidateSimulationN5Observation:
    """Read numerical bytes for the exact owner-verified history selection.

    The caller has already joined the selected action terminal and immutable
    evaluation occurrence. Reopen its N5 owner rather than copying the initial
    compiled run's numbers into the new or retained acquisition occurrence.
    """
    from polisyos.runtime.quality.generation_source import GenerationSourceRepository

    resolved = GenerationSourceRepository(store)._read_candidate_simulation_v5_numerical_output(
        ref=selected.n5_execution_ref,
        expected_run_id=selected.evaluation_run_id,
        expected_job_id=selected.evaluation_job_id,
        expected_tenant_id=tenant_id,
        expected_cell_id=cell_id,
    )
    execution, input_record, result = resolved.execution, resolved.input_record, resolved.result
    if (
        execution.original_candidate_id != selected.candidate_id
        or execution.original_candidate_hash != selected.candidate_content_hash
        or execution.problem_ref != selected.design_problem_ref
        or execution.world_model_record_hash != selected.world_model_record_hash
        or any(
            artifact_ref_identity_key(getattr(execution, name))
            != artifact_ref_identity_key(getattr(selected, name))
            for name in ("n4_source_ref", "context_job_ref", "n5_input_ref", "n5_result_ref")
        )
    ):
        raise ValueError("acquisition_selected_n5_occurrence_binding_mismatch")
    body = build_candidate_n5_result_body(
        store=store,
        ref=selected.n5_result_ref,
        result=result,
        source=resolved.source,
        execution=execution,
        tenant_id=tenant_id,
        cell_id=cell_id,
        authority_purpose="candidate_scenario_n5_only",
    )
    return RunCandidateSimulationN5Observation(
        node_ref="acquisition-evaluation://" + selected.generation_run_id,
        cycle_index=selected.cycle_index,
        design_problem_ref=selected.design_problem_ref,
        candidate_id=selected.candidate_id,
        atom_ids=result.atom_ids,
        selected_outcomes=result.selected_outcomes,
        status="joint_simulated",
        simulation_ref=result.receipt.payload_hash,
        authority_blockers=_n5_interaction_projection_blockers(result, resolved.authority_blockers),
        simulation_result_ref=selected.n5_result_ref,
        n5_execution_ref=selected.n5_execution_ref,
        result_body_status="resolved",
        result_body=body,
        n4_source_ref=selected.n4_source_ref,
        context_job_ref=selected.context_job_ref,
        n5_input_ref=selected.n5_input_ref,
        profile_config_ref=execution.profile_config_ref,
        profile_selection_ref=input_record.profile.profile_selection_ref,
        lineage_status="resolved",
        world_model_record_content_hash=execution.world_model_record_hash,
        k_world_ref_before=execution.k_world_ref_before,
        k_world_ref_after=execution.k_world_ref_after,
        n5_interaction_evidence=_n5_interaction_evidence_projection(result),
        **_n5_interaction_scope_fields(result),
    )


def _candidate_source_current_projection(
    *,
    control_service: Any,
    control_store: Any,
    store: Any,
    event_log: Any,
    source_run_id: str,
    source_job_id: str,
    compiled_ref: ArtifactRef,
    compiled_content_hash: str,
    tenant_id: str,
    cell_id: str,
) -> RunCandidateSourceCurrentProjection | None:
    """Join the actual selected route fold to its independently reopened view."""
    from polisyos.core.contracts.runtime import (
        RunCandidateSimulationContinuationFronts,
        RunCandidateSimulationCurrentOccurrence,
    )
    from polisyos.runtime.quality.acquisition_route_loop import (
        AcquisitionRouteLoop,
        VerifiedAcquisitionRouteClosure,
    )
    from polisyos.runtime.quality.generation_cycle import (
        generation_cycle_run_content_hash,
        project_candidate_source_current_occurrences,
    )

    def unavailable(code: str) -> RunCandidateSourceCurrentProjection:
        return RunCandidateSourceCurrentProjection(status="not_established", issues=(code,))

    try:
        owner = AcquisitionRouteLoop(
            control_store=control_store,
            artifact_store=store,
            event_log=event_log,
            core_source_resolver=control_service.resolve_completed_control_job_core_run_source,
            tenant_id=tenant_id,
            cell_id=cell_id,
            action_outcome_reader=control_service.acquisition_route_sink,
        )
        closure = owner.resolve_current_route(run_id=source_run_id)
        if type(closure) is not VerifiedAcquisitionRouteClosure or (
            closure.tenant_id != tenant_id
            or closure.cell_id != cell_id
            or closure.run_id != source_run_id
            or closure.source_job_id != source_job_id
            or closure.compiled_ref != str(compiled_ref.artifact_id)
            or closure.compiled_content_hash != compiled_content_hash
        ):
            return unavailable("candidate_source_current_compiled_source_mismatch")
        transitions = closure.candidate_basis_transitions
        run = closure.generation_run
        if not transitions and not run.basis_transitions:
            # An owner-verified legacy fold has no candidate basis to project.
            return None
        if (
            not transitions
            or tuple(receipt.basis_transition for receipt in transitions) != run.basis_transitions
            or transitions[-1].continued_generation_run != run
        ):
            return unavailable("candidate_source_current_selected_continuation_mismatch")
        selected_hash = generation_cycle_run_content_hash(run)
        selected_transition = transitions[-1].basis_transition
        view = project_candidate_source_current_occurrences(route_owner=owner, run_id=source_run_id)
        if view.status != "resolved":
            return RunCandidateSourceCurrentProjection(
                status="not_established",
                issues=tuple(str(issue["code"]) for issue in view.issues if issue.get("code"))
                or ("candidate_source_current_owner_refused",),
            )
        if (
            view.generation_run_content_hash != selected_hash
            or view.basis_cycle_index != selected_transition.to_cycle_index
            or view.basis_transition_content_hash != selected_transition.content_hash
            or view.fronts is None
        ):
            return unavailable("candidate_source_current_between_read_snapshot_mismatch")
        return RunCandidateSourceCurrentProjection(
            status="resolved",
            generation_run_content_hash=selected_hash,
            basis_cycle_index=view.basis_cycle_index,
            basis_transition_content_hash=view.basis_transition_content_hash,
            occurrences=tuple(
                RunCandidateSimulationCurrentOccurrence(
                    candidate_id=row.recorded.candidate_id,
                    cycle_index=row.recorded.cycle_index,
                    content_hash=row.recorded.content_hash,
                    source_content_hash=row.recorded.source_content_hash,
                    front=row.effective_front,
                    certified_by_n9=row.effective_certified_by_n9,
                    candidate_basis_cycle_index=view.basis_cycle_index,
                    candidate_basis_content_hash=view.basis_transition_content_hash,
                    candidate_basis_status=row.basis_status,
                    candidate_basis_limitation_code=row.limitation_code,
                    historical_front=row.recorded.front,
                    historical_certified_by_n9=row.recorded.certified_by_n9,
                    historical_value_status=row.recorded.value_status,
                    historical_value_decision_grade=row.recorded.value_decision_grade,
                    historical_value_ref=row.recorded.value_ref,
                    historical_value_blockers=row.recorded.value_blockers,
                    value_status=row.effective_value_status,
                    value_decision_grade=row.effective_value_decision_grade,
                    value_ref=row.effective_value_ref,
                    value_blockers=row.effective_value_blockers,
                )
                for row in view.occurrences
            ),
            fronts=RunCandidateSimulationContinuationFronts(
                decision_candidate_ids=view.fronts.decision.candidate_ids,
                research_candidate_ids=view.fronts.research.candidate_ids,
                quarantine_candidate_ids=view.fronts.quarantine.candidate_ids,
                portfolio_candidate_ids=view.fronts.portfolio.candidate_ids,
            ),
            certified_candidate_ids=view.certified_candidate_ids,
        )
    except CanonicalProfileRefusalError:
        raise
    except (OSError, RuntimeError, TypeError, ValueError, AttributeError) as exc:
        _raise_generic_read_access_refusal(exc, code_prefix="candidate_source_current")
        code = getattr(exc, "code", None)
        return unavailable(
            code if isinstance(code, str) and code else "candidate_source_current_owner_refused"
        )


def _candidate_experiment_blocked_reentry_without_frontier(
    verified: CandidateExperimentTerminalHistory,
) -> CandidateSourceReentryReceipt | None:
    """Select an owner-replayed reentry and a recorded evaluation refusal."""
    from polisyos.runtime.quality.acquisition_evaluation import CandidateExperimentTerminalHistory
    from polisyos.runtime.quality.acquisition_route_loop import (
        AcquisitionCandidateExperimentTerminalReceipt,
    )

    if type(verified) is not CandidateExperimentTerminalHistory:
        return None
    terminal = verified.terminal
    decision = verified.decision
    basis = verified.selected_basis
    reentry = verified.reentry
    if (
        type(terminal) is not AcquisitionCandidateExperimentTerminalReceipt
        or terminal.terminal_outcome != "candidate_reentry_completed"
        or terminal.selected_evaluation is not None
        or terminal.candidate_reentry_ref is None
        or terminal.selected_evaluation_witness_ref != terminal.candidate_reentry_ref
        or verified.evaluation is not None
        or verified.continuation is not None
        or verified.frontier_before is not None
        or verified.frontier_after is not None
        or decision is None
        or decision.expected_frontier_revision != 0
        or decision.expected_frontier_ref is not None
        or basis is None
        or basis.basis_role != "blocked"
        or basis.predicate_provenance != "not_established"
        or not basis.reason_codes
        or reentry is None
    ):
        return None
    return reentry


_PARTIAL_CANDIDATE_N5_PROOF_UNAVAILABLE = (
    "candidate_source_current_v5_partial_n5_explanation_not_established"
)


def _verify_historical_partial_candidate_n5(
    *, verified: CandidateExperimentTerminalHistory, store: Any, settlement_store: Any
) -> None:
    """Use the candidate reentry owner's exact blocked-work and quota proof."""
    from polisyos.runtime.quality.candidate_source_reentry_history import (
        read_candidate_experiment_quota_interruption,
    )
    from polisyos.runtime.quality.generation_cycle import GenerationCycleError

    receipt = verified.reentry
    window = verified.budget_window
    if (
        receipt is None
        or window is None
        or verified.reentry_evaluation is not None
        or window.scope.action_job_id != receipt.action_job_id
        or window.scope.action_generation != receipt.action_generation
        or window.scope.route_id != receipt.route_id
        or window.scope.run_binding.control_job_id != receipt.source_job_id
    ):
        raise GenerationCycleError(_PARTIAL_CANDIDATE_N5_PROOF_UNAVAILABLE)
    read_candidate_experiment_quota_interruption(
        store=store,
        settlement_store=settlement_store,
        window=window,
        transition=receipt.basis_transition,
        target_cycle=receipt.new_cycle,
        reentry_ref=verified.terminal.candidate_reentry_ref,
        witness_ref=verified.terminal.quota_interruption_witness_ref,
    )


def _candidate_source_current_projection_from_v5_history(
    *,
    verified: Any,
    frontier_selection: str | None,
    no_frontier_history: RunCandidateSimulationAcquisitionHistoryEntryV4 | None = None,
) -> RunCandidateSourceCurrentProjection:
    """Project the latest owner-verified V5 effective run as candidate-only current data."""
    from polisyos.core.artifacts import artifact_ref_identity_key
    from polisyos.core.contracts.runtime import (
        RunCandidateSimulationContinuationFronts,
        RunCandidateSimulationCurrentOccurrence,
    )
    from polisyos.runtime.quality.acquisition_evaluation import CandidateExperimentTerminalHistory
    from polisyos.runtime.quality.cycle_substrate import cycle_job_design_problem_ref
    from polisyos.runtime.quality.generation_cycle import (
        GenerationCycleRun,
        _declared_candidate_source_current_occurrences,
        _derive_candidate_source_fronts,
        generation_cycle_run_content_hash,
        validate_generation_cycle_run_history,
    )

    def unavailable(code: str) -> RunCandidateSourceCurrentProjection:
        return RunCandidateSourceCurrentProjection(status="not_established", issues=(code,))

    if type(verified) is not CandidateExperimentTerminalHistory:
        return unavailable("candidate_source_current_v5_terminal_not_verified")
    blocked_reentry = (
        verified.reentry
        if frontier_selection is None
        and no_frontier_history is not None
        and no_frontier_history.route_receipt_ref == verified.terminal_ref
        and no_frontier_history.reentry_receipt_ref == verified.terminal.candidate_reentry_ref
        else None
    )
    if frontier_selection != "selected" and blocked_reentry is None:
        return unavailable("candidate_source_current_v5_frontier_not_selected")
    terminal = verified.terminal
    selected = terminal.selected_evaluation
    evaluation = verified.evaluation
    if blocked_reentry is None:
        if (
            terminal.terminal_outcome
            not in {"candidate_reentry_completed", "candidate_evaluation_retained"}
            or verified.selected_basis is None
            or verified.selected_basis.basis_role != "evaluated"
            or selected is None
            or evaluation is None
            or not verified.frontier_after
        ):
            return unavailable("candidate_source_current_v5_evaluation_not_established")
        evaluated = evaluation.selected
        if (
            selected.candidate_id != evaluated.candidate_id
            or selected.cycle_index != evaluated.cycle_index
            or selected.candidate_content_hash != evaluated.candidate_content_hash
            or any(
                getattr(selected, field) is None
                or getattr(evaluated, field) is None
                or artifact_ref_identity_key(getattr(selected, field))
                != artifact_ref_identity_key(getattr(evaluated, field))
                for field in ("n5_input_ref", "n5_execution_ref", "n5_result_ref")
            )
        ):
            return unavailable("candidate_source_current_v5_selected_result_mismatch")

    origin = verified.origin
    prior_run = origin.effective_generation_run
    if type(prior_run) is not GenerationCycleRun:
        return unavailable("candidate_source_current_v5_origin_run_not_established")
    if terminal.terminal_outcome == "candidate_reentry_completed":
        reentry = verified.reentry
        if (
            reentry is None
            or verified.continuation is not None
            or reentry.continued_generation_run is None
            or reentry.run_id != origin.run_id
            or reentry.source_generation_run_id != prior_run.run_id
            or reentry.source_generation_run_content_hash
            != generation_cycle_run_content_hash(prior_run)
            or (
                selected is not None
                and (
                    selected.candidate_id != reentry.new_cycle.selected_candidate_ref
                    or selected.cycle_index != reentry.new_cycle.cycle_index
                    or selected.candidate_content_hash
                    != reentry.new_cycle.selected_candidate_content_hash
                    or any(
                        getattr(reentry, field) is None
                        or artifact_ref_identity_key(getattr(reentry, field))
                        != artifact_ref_identity_key(getattr(selected, field))
                        for field in ("n5_input_ref", "n5_execution_ref", "n5_result_ref")
                    )
                )
            )
        ):
            return unavailable("candidate_source_current_v5_reentry_binding_not_established")
        run = reentry.continued_generation_run
        selected_transition = reentry.basis_transition
    else:
        continuation = verified.continuation
        if (
            verified.reentry is not None
            or continuation is None
            or selected is None
            or continuation.retained_evaluation.candidate_id != selected.candidate_id
            or continuation.retained_evaluation.cycle_index != selected.cycle_index
            or continuation.retained_evaluation.candidate_content_hash
            != selected.candidate_content_hash
            or any(
                getattr(continuation.retained_evaluation, field) is None
                or artifact_ref_identity_key(getattr(continuation.retained_evaluation, field))
                != artifact_ref_identity_key(getattr(selected, field))
                for field in ("n5_input_ref", "n5_execution_ref", "n5_result_ref")
            )
        ):
            return unavailable("candidate_source_current_v5_retained_result_not_established")
        run = prior_run
        selected_transition = None

    if (
        type(run) is not GenerationCycleRun
        or run.run_id != prior_run.run_id
        or run.design_problem_ref != cycle_job_design_problem_ref(origin.design_problem_basis)
        or not run.basis_transitions
        or not run.cycles
    ):
        return unavailable("candidate_source_current_v5_effective_run_not_established")
    transitions = run.basis_transitions
    transition = transitions[-1]
    if (
        selected_transition is not None and transition != selected_transition
    ) or transition.to_cycle_index != run.cycles[-1].cycle_index:
        return unavailable("candidate_source_current_v5_basis_transition_mismatch")
    history_issues = validate_generation_cycle_run_history(run.model_dump(mode="json"))
    if history_issues:
        codes = tuple(
            str(issue["code"])
            for issue in history_issues[:8]
            if isinstance(issue, Mapping) and isinstance(issue.get("code"), str)
        )
        return RunCandidateSourceCurrentProjection(
            status="not_established",
            issues=codes or ("candidate_source_current_v5_generation_history_invalid",),
        )
    occurrences = _declared_candidate_source_current_occurrences(
        run.candidate_summaries, transitions
    )
    fronts = _derive_candidate_source_fronts(run.candidate_summaries, transitions)
    if fronts != run.fronts:
        return unavailable("candidate_source_current_v5_fronts_mismatch")
    return RunCandidateSourceCurrentProjection(
        status="resolved",
        generation_run_content_hash=generation_cycle_run_content_hash(run),
        basis_cycle_index=transition.to_cycle_index,
        basis_transition_content_hash=transition.content_hash,
        occurrences=tuple(
            RunCandidateSimulationCurrentOccurrence(
                candidate_id=row.recorded.candidate_id,
                cycle_index=row.recorded.cycle_index,
                content_hash=row.recorded.content_hash,
                source_content_hash=row.recorded.source_content_hash,
                front=row.effective_front,
                certified_by_n9=row.effective_certified_by_n9,
                candidate_basis_cycle_index=transition.to_cycle_index,
                candidate_basis_content_hash=transition.content_hash,
                candidate_basis_status=row.basis_status,
                candidate_basis_limitation_code=row.limitation_code,
                historical_front=row.recorded.front,
                historical_certified_by_n9=row.recorded.certified_by_n9,
                historical_value_status=row.recorded.value_status,
                historical_value_decision_grade=row.recorded.value_decision_grade,
                historical_value_ref=row.recorded.value_ref,
                historical_value_blockers=row.recorded.value_blockers,
                value_status=row.effective_value_status,
                value_decision_grade=row.effective_value_decision_grade,
                value_ref=row.effective_value_ref,
                value_blockers=row.effective_value_blockers,
            )
            for row in occurrences
        ),
        fronts=RunCandidateSimulationContinuationFronts(
            decision_candidate_ids=fronts.decision.candidate_ids,
            research_candidate_ids=fronts.research.candidate_ids,
            quarantine_candidate_ids=fronts.quarantine.candidate_ids,
            portfolio_candidate_ids=fronts.portfolio.candidate_ids,
        ),
    )


def _candidate_history_reconcile_current_basis(
    current: RunCandidateSourceCurrentProjection | None,
    *,
    generation_run_content_hash: str,
    basis_transition_content_hash: str,
    basis_cycle_index: int,
) -> RunCandidateSourceCurrentProjection | None:
    """Refuse a previously resolved view if the history fold advanced meanwhile."""
    if (
        current is not None
        and current.status == "resolved"
        and (
            current.generation_run_content_hash != generation_run_content_hash
            or current.basis_transition_content_hash != basis_transition_content_hash
            or current.basis_cycle_index != basis_cycle_index
        )
    ):
        return RunCandidateSourceCurrentProjection(
            status="not_established",
            issues=("candidate_source_current_between_read_snapshot_mismatch",),
        )
    return current


def _candidate_reentry_history_v4_projection(
    *,
    terminal_ref: ArtifactRef,
    route_id: str,
    action_generation: int,
    reentry_ref: ArtifactRef,
    reentry: CandidateSourceReentryReceipt,
    limitations: tuple[str, ...],
) -> RunCandidateSimulationAcquisitionHistoryEntryV4:
    """Project the exact reentry lineage independently of numerical selection."""
    return RunCandidateSimulationAcquisitionHistoryEntryV4(
        route_receipt_ref=terminal_ref,
        reentry_receipt_ref=reentry_ref,
        route_id=route_id,
        action_generation=action_generation,
        candidate_action_ref=reentry.candidate_action_ref,
        candidate_source_ref=reentry.candidate_source_ref,
        data_snapshot_ref=reentry.data_snapshot_ref,
        world_model_ref=reentry.world_model_ref,
        context_job_ref=reentry.context_job_ref,
        model_declaration_ref=reentry.model_declaration_ref,
        ncm_ref=reentry.ncm_ref,
        n4_source_ref=reentry.n4_source_ref,
        n5_input_ref=reentry.n5_input_ref,
        n5_execution_ref=reentry.n5_execution_ref,
        n5_result_ref=reentry.n5_result_ref,
        simulation_status=reentry.new_cycle.simulation.status,
        simulation_authority_blockers=reentry.new_cycle.simulation.authority_blockers,
        source_cycle_index=reentry.source_cycle_index,
        continued_cycle_index=reentry.new_cycle.cycle_index,
        source_generation_run_content_hash=reentry.source_generation_run_content_hash,
        continued_generation_run_content_hash=reentry.continued_generation_run_content_hash,
        basis_transition_content_hash=reentry.basis_transition.content_hash,
        limitations=limitations,
    )


def _candidate_experiment_blocked_history_projection(
    *,
    verified: CandidateExperimentTerminalHistory,
    store: Any,
    control_store: Any,
    settlement_store: Any,
) -> (
    tuple[
        RunCandidateSimulationAcquisitionHistoryEntryV4,
        AcquisitionEvaluationFrontierKey,
        AcquisitionEvaluationFrontierRecord | None,
    ]
    | None
):
    """Serve a verified reentry without inventing a selected numerical frontier."""
    from polisyos.runtime.http.services.control_plane_store import AcquisitionEvaluationFrontierKey

    reentry = _candidate_experiment_blocked_reentry_without_frontier(verified)
    decision = verified.decision
    basis = verified.selected_basis
    reentry_ref = verified.terminal.candidate_reentry_ref
    if reentry is None or decision is None or basis is None or reentry_ref is None:
        return None
    if reentry.new_cycle.simulation.status == "simulation_blocked":
        _verify_historical_partial_candidate_n5(
            verified=verified, store=store, settlement_store=settlement_store
        )
    else:
        observed = verified.reentry_evaluation
        if (
            reentry.new_cycle.simulation.status != "joint_simulated"
            or observed is None
            or any(
                getattr(reentry, field) is None
                or getattr(observed.selected, field) is None
                or artifact_ref_identity_key(getattr(reentry, field))
                != artifact_ref_identity_key(getattr(observed.selected, field))
                for field in ("n4_source_ref", "n5_input_ref", "n5_execution_ref", "n5_result_ref")
            )
        ):
            return None
    key = AcquisitionEvaluationFrontierKey(
        tenant_id=decision.tenant_id,
        cell_id=decision.cell_id,
        source_job_id=decision.source_job_id,
        design_problem_ref=decision.design_problem_ref,
        candidate_id=decision.candidate_id,
    )
    return (
        _candidate_reentry_history_v4_projection(
            terminal_ref=verified.terminal_ref,
            route_id=verified.terminal.route_id,
            action_generation=verified.terminal.action_generation,
            reentry_ref=reentry_ref,
            reentry=reentry,
            limitations=tuple(
                dict.fromkeys(
                    (
                        *reentry.limitations,
                        "candidate_experiment_evaluation_blocked",
                        *basis.reason_codes,
                    )
                )
            ),
        ),
        key,
        control_store.read_acquisition_evaluation_frontier(key),
    )


def _candidate_terminal_history_v5_projection(
    *, verified: Any, store: Any, control_store: Any, tenant_id: str, cell_id: str
) -> tuple[RunCandidateSimulationAcquisitionHistoryEntryV5, Any]:
    """Project only owner-replayed candidate terminal facts and a read frontier."""
    from polisyos.runtime.quality.acquisition_evaluation import (
        CandidateEvaluationTerminalHistory,
        CandidateExperimentTerminalHistory,
    )

    if type(verified) is CandidateExperimentTerminalHistory:
        frontier = verified.frontier_after
    elif type(verified) is CandidateEvaluationTerminalHistory:
        frontier = verified.frontier
    else:
        raise ValueError("candidate_history_terminal_verification_missing")
    if (
        frontier is None
        or verified.decision is None
        or verified.current_basis is None
        or verified.selected_basis is None
    ):
        raise ValueError("candidate_history_terminal_projection_unavailable")
    terminal = verified.terminal
    decision = verified.decision
    current_frontier = control_store.read_acquisition_evaluation_frontier(frontier.key)
    if current_frontier is None:
        raise ValueError("candidate_history_current_frontier_unavailable")
    selected = (
        RunCandidateSimulationRetainedEvaluation.model_validate(
            terminal.selected_evaluation.model_dump(mode="python")
        )
        if terminal.selected_evaluation is not None
        else None
    )
    observation = (
        _acquisition_selected_n5_observation(
            selected=selected, store=store, tenant_id=tenant_id, cell_id=cell_id
        )
        if selected is not None
        else None
    )
    reentry = verified.reentry
    reentry_projection = None
    if reentry is not None:
        reentry_ref = terminal.candidate_reentry_ref
        if reentry_ref is None:
            raise ValueError("candidate_history_terminal_reentry_ref_missing")
        reentry_projection = _candidate_reentry_history_v4_projection(
            terminal_ref=verified.terminal_ref,
            route_id=terminal.route_id,
            action_generation=terminal.action_generation,
            reentry_ref=reentry_ref,
            reentry=reentry,
            limitations=reentry.limitations,
        )
    cheap = None
    if verified.continuation is not None:
        from polisyos.runtime.quality.acquisition_evaluation_history import (
            project_retained_cheap_consequences,
        )

        cheap = project_retained_cheap_consequences(verified.continuation.current_projection)
    return RunCandidateSimulationAcquisitionHistoryEntryV5(
        route_receipt_ref=verified.terminal_ref,
        route_id=terminal.route_id,
        action_generation=terminal.action_generation,
        terminal_outcome=terminal.terminal_outcome,
        candidate_action_ref=terminal.candidate_action_ref,
        candidate_source_ref=decision.candidate_source_ref,
        evaluation_decision_ref=terminal.evaluation_decision_ref,
        current_basis_ref=decision.current_basis_ref,
        selected_basis_ref=terminal.selected_basis_ref,
        selected_evaluation_witness_ref=terminal.selected_evaluation_witness_ref,
        comparison_result=decision.comparison_result,
        predicate_provenance=decision.predicate_provenance,
        comparison_reason_codes=decision.reason_codes,
        selected_basis_role=verified.selected_basis.basis_role,
        current_basis_provenance=verified.current_basis.predicate_provenance,
        selected_basis_provenance=verified.selected_basis.predicate_provenance,
        current_basis_limitations=verified.current_basis.limitations,
        selected_basis_limitations=verified.selected_basis.limitations,
        frontier_ref=frontier.frontier_ref,
        frontier_revision=frontier.revision,
        frontier_selection="selected" if current_frontier == frontier else "superseded",
        selected_evaluation=selected,
        selected_n5_observation=observation,
        reentry=reentry_projection,
        current_continuation_ref=terminal.current_continuation_ref,
        current_cheap_consequences=cheap,
        evaluation_provenance=(
            "retained_prior"
            if verified.continuation is not None
            else "new_execution"
            if selected is not None
            else "not_established"
        ),
    ), current_frontier


def _acquisition_reentry_source_family(simulation: Any) -> Literal["candidate", "generic"]:
    """Select one complete stored source family before its canonical verifier."""
    candidate = (
        simulation.candidate_simulation_n4_source_ref,
        simulation.candidate_simulation_context_job_ref,
        simulation.candidate_simulation_n5_input_ref,
        simulation.candidate_simulation_profile_config_ref,
        simulation.candidate_simulation_profile_selection_ref,
    )
    generic = (
        simulation.generic_n4_source_ref,
        simulation.generic_context_job_ref,
        simulation.generic_profile_ref,
        simulation.generic_n5_input_ref,
        simulation.generic_n5_execution_ref,
        simulation.generic_profile_selection_ref,
    )
    generic_present = (
        *generic,
        simulation.generic_n4_child_profile_family_ref,
        simulation.generic_n4_child_profile_set_ref,
        simulation.generic_n5_request_binding,
    )
    if any(item is not None for item in candidate) and any(
        item is not None for item in generic_present
    ):
        raise ValueError("acquisition_reentry_source_family_mixed")
    if all(item is not None for item in candidate):
        typed_refs = zip(
            candidate[:3],
            (
                "runtime.quality.n4_candidate_scenario_source",
                "runtime.quality.cycle_substrate_context_job",
                "runtime.quality.candidate_simulation_n5_input",
            ),
            strict=True,
        )
        family: Literal["candidate", "generic"] = "candidate"
    elif all(item is not None for item in generic):
        if (
            simulation.generic_n4_child_profile_family_ref is not None
            or simulation.generic_n4_child_profile_set_ref is not None
        ):
            raise ValueError("native_acquisition_reentry_policy_child_family_invalid")
        typed_refs = zip(
            generic[:5],
            (
                "runtime.generation_source_handoff",
                "runtime.quality.cycle_substrate_context_job",
                "runtime.quality.generic_cycle_simulation_profile",
                "runtime.quality.generic_cycle_simulation_n5_input",
                "runtime.quality.generic_cycle_simulation_n5_execution",
            ),
            strict=True,
        )
        family = "generic"
    else:
        raise ValueError("acquisition_reentry_source_family_incomplete")
    for ref, kind in typed_refs:
        if ref.kind != kind or ref.media_type != "application/json":
            raise ValueError("acquisition_reentry_source_ref_kind_invalid")
        if ref.manifest_profile_sha256 is None:
            raise ValueError("acquisition_reentry_source_profile_missing")
    return family


def _native_generic_acquisition_history_entry(
    *,
    store: Any,
    control_service: Any,
    event_log: Any,
    head: Any,
    route_receipt_ref: ArtifactRef,
    route_receipt: Any,
    reentry_receipt_ref: ArtifactRef,
    reentry_receipt: Any,
    source_generation_run: Any,
    compiled_ref: ArtifactRef,
    tenant_id: str,
    cell_id: str,
) -> RunNativeGenericAcquisitionHistoryEntryV1:
    """Project an independently replayed historical Native Generic continuation."""
    from polisyos.core.artifacts import load_core_json_artifact
    from polisyos.runtime.quality.generic_simulation_admission import (
        GenericCycleSimulationAdmissionOwner,
    )
    from polisyos.runtime.quality.native_source_reentry_history import (
        read_native_source_reentry_history,
    )

    if (
        route_receipt.schema_version != "AcquisitionRouteLoopReceipt@1.2"
        or route_receipt.terminal_outcome != "reentry_completed"
        or route_receipt.owner_declared_profile_ref is None
        or _acquisition_reentry_source_family(reentry_receipt.new_cycle.simulation) != "generic"
    ):
        raise ValueError("native_acquisition_reentry_terminal_family_invalid")
    verified_head = control_service.acquisition_route_sink.verify_action_head(head)
    if verified_head.head != head or verified_head.latest_receipt != route_receipt:
        raise ValueError("native_acquisition_reentry_terminal_head_mismatch")
    owner = GenericCycleSimulationAdmissionOwner(profiles=(), store=store)
    owner.bind_native_world_history(
        control_store=control_service._control_store, event_log=event_log
    )
    verified = read_native_source_reentry_history(
        store=store,
        events=event_log,
        owner=owner,
        input_ref=reentry_receipt.new_cycle.simulation.generic_n5_input_ref,
        source_generation_run=source_generation_run,
        receipt=reentry_receipt,
        expected_action_job_id=route_receipt.job_id,
        expected_action_generation=route_receipt.action_generation,
        expected_source_job_id=route_receipt.source_job_id,
        expected_route_id=route_receipt.route_id,
        expected_run_id=route_receipt.run_id,
        expected_tenant_id=tenant_id,
        expected_cell_id=cell_id,
    )
    selection, progress = verified.selection, verified.progress
    if (
        selection.pending_action_phase.compiled_ref != str(compiled_ref.artifact_id)
        or selection.pending_action_phase.owner_declared_profile_ref
        != route_receipt.owner_declared_profile_ref
        or selection.pending_action_phase.native_leaf_provider_selection
        != route_receipt.native_leaf_provider_selection
        or sum(
            row.receipt_ref == str(selection.pending_action_phase_ref.artifact_id)
            and row.receipt == selection.pending_action_phase
            for row in verified_head.phase_chain
        )
        != 1
    ):
        raise ValueError("native_acquisition_reentry_terminal_ancestor_mismatch")
    if (
        progress.prepared is None
        or progress.n5_completed is None
        or progress.cycle_completed is None
    ):
        raise ValueError("native_acquisition_reentry_recorded_completion_missing")
    prepared_ref, prepared = progress.prepared
    completed_ref, completed = progress.n5_completed
    record = verified.input_record
    result_manifest = read_selected_n5_result_manifest(
        store, completed.n5_result_ref, tenant_id=tenant_id, cell_id=cell_id
    )
    result_body = RunGenericCycleSimulationN5ResultBody.model_validate(
        _build_candidate_simulation_result_payload(
            ref=completed.n5_result_ref,
            manifest=result_manifest,
            result=verified.result.result,
            authority_purpose="cycle_input_candidate_only",
            store=store,
            request=verified.result.request,
        )
    )
    execution = load_core_json_artifact(store, completed.n5_execution_ref)
    return RunNativeGenericAcquisitionHistoryEntryV1(
        route_receipt_ref=route_receipt_ref,
        reentry_receipt_ref=reentry_receipt_ref,
        source_compiled_ref=compiled_ref,
        source_job_id=route_receipt.source_job_id,
        action_job_id=route_receipt.job_id,
        route_id=route_receipt.route_id,
        action_generation=route_receipt.action_generation,
        pending_action_phase_ref=selection.pending_action_phase_ref,
        native_world_checkpoint_ref=selection.checkpoint_ref,
        native_input_collection_ref=selection.checkpoint.collection_refs[0],
        original_generic_input_ref=selection.original_generic_input_ref,
        original_profile_ref=selection.original_profile_ref,
        original_profile_selection_ref=record.profile.profile_selection_ref,
        current_profile_selection_ref=record.native_current_profile_selection_ref,
        world_model_record_content_hash=selection.world_model_record.content_hash,
        context_job_ref=record.context_job_ref,
        n4_source_ref=prepared.n4_source_ref,
        n5_input_ref=prepared.n5_input_ref,
        n5_execution_ref=completed.n5_execution_ref,
        n5_result_ref=completed.n5_result_ref,
        prepared_checkpoint_ref=prepared_ref,
        n5_completed_checkpoint_ref=completed_ref,
        cycle_completed_checkpoint_ref=progress.cycle_completed[0],
        source_cycle_index=reentry_receipt.source_cycle_index,
        continued_cycle_index=reentry_receipt.new_cycle.cycle_index,
        candidate_id=prepared.candidate_id,
        n5_input_schema_version=record.schema_version,
        request_profile_schema_version=record.n5.schema_version,
        n5_execution_schema_version=execution["schema_version"],
        simulation_authority_blockers=completed.simulation.authority_blockers,
        simulation_result_body=result_body,
        limitations=(
            "simulation_only_k_sim_not_world_evidence",
            "historical_native_reentry_not_current_permission",
        ),
    )


def _native_generic_blocked_acquisition_history_entry(
    *,
    store: Any,
    control_service: Any,
    head: Any,
    route_receipt_ref: ArtifactRef,
    route_receipt: Any,
    reentry_receipt_ref: ArtifactRef,
    reentry_event_id: str | None,
    reentry_receipt: Any,
    compiled_ref: ArtifactRef,
) -> RunNativeGenericBlockedAcquisitionHistoryEntryV1:
    """Reopen the selected pre-N5 deferral and its historical Native activation."""
    from polisyos.core.contracts import (
        ActivatedOverlayAdmissionStatement,
        load_verified_epoch_statement,
    )
    from polisyos.fabric.data_plane import content_sha256
    from polisyos.runtime.quality.acquisition_route_loop import AcquisitionRoutePhaseReceipt
    from polisyos.runtime.quality.acquisition_world_growth import AcquisitionWorldGrowthReceipt

    cycle = reentry_receipt.new_cycle
    simulation = cycle.simulation
    diagnostics = simulation.diagnostics
    blocker = "budget_exhausted_for_next_level"
    if (
        route_receipt.schema_version != "AcquisitionRouteLoopReceipt@1.2"
        or route_receipt.owner_declared_profile_ref is None
        or route_receipt.native_leaf_provider_selection is None
        or route_receipt.terminal_outcome != "reentry_completed"
        or route_receipt.reentry_receipt_ref != str(reentry_receipt_ref.artifact_id)
        or route_receipt.compiled_ref != str(compiled_ref.artifact_id)
        or reentry_receipt.schema_version != "policyos.runtime.acquisition_overlay_reentry.v3"
        or cycle.terminal_kind != "acquisition_required"
        or cycle.selected_candidate_ref != simulation.candidate_id
        or cycle.voi_decision.scheduler_action != "defer"
        or cycle.voi_decision.scheduler_reason != blocker
        or simulation.status != "simulation_blocked"
        or simulation.authority_blockers != (blocker,)
        or diagnostics.get("port") != "N6"
        or diagnostics.get("scheduler_action") != "defer"
        or diagnostics.get("reason") != blocker
        or any(
            getattr(simulation, field) is not None
            for field in type(simulation).model_fields
            if field.startswith(("generic_", "candidate_simulation_"))
            or field
            in {
                "simulation_ref",
                "simulation_result_ref",
                "cycle_substrate_context_job_ref",
                "model_input_obligation_set_ref",
            }
        )
    ):
        raise ValueError("native_acquisition_blocked_reentry_not_established")

    verified = control_service.acquisition_route_sink.verify_action_head(head)
    if (
        verified.head != head
        or verified.latest_receipt != route_receipt
        or str(route_receipt_ref.artifact_id) != head.receipt_ref
        or route_receipt_ref.manifest_profile_sha256 != head.receipt_manifest_profile_sha256
    ):
        raise ValueError("native_acquisition_reentry_terminal_head_mismatch")
    chain = verified.phase_chain
    if len(chain) < 3:
        raise ValueError("native_acquisition_blocked_reentry_phase_missing")
    selection, pending = chain[-3:-1]
    if (
        not isinstance(selection.receipt, AcquisitionRoutePhaseReceipt)
        or selection.receipt.receipt_phase != "outcome_selected"
        or len(selection.receipt.owner_receipt_refs) != 1
        or not isinstance(pending.receipt, AcquisitionRoutePhaseReceipt)
        or pending.receipt.receipt_phase != "world_committed_reentry_pending"
        or pending.receipt_ref != route_receipt.predecessor_receipt_ref
    ):
        raise ValueError("native_acquisition_blocked_reentry_phase_missing")
    pending_head = control_service._control_store.get_acquisition_action_head_by_receipt(
        tenant_id=route_receipt.tenant_id,
        cell_id=route_receipt.cell_id,
        run_id=route_receipt.run_id,
        source_job_id=route_receipt.source_job_id,
        route_id=route_receipt.route_id,
        action_generation=route_receipt.action_generation,
        receipt_ref=pending.receipt_ref,
    )
    if (
        pending_head is None
        or pending_head.durable_event_id != pending.durable_event_id
        or pending_head.head_generation != head.head_generation - 1
        or pending_head.receipt_manifest_profile_sha256 is None
    ):
        raise ValueError("native_acquisition_blocked_reentry_phase_profile_missing")
    pending_ref = ArtifactRef(
        artifact_id=ArtifactID.model_validate(pending.receipt_ref),
        kind="runtime_quality.acquisition_route_phase_receipt",
        media_type="application/json",
        manifest_profile_sha256=pending_head.receipt_manifest_profile_sha256,
    )
    if not store.verify(pending_ref).ok:
        raise ValueError("native_acquisition_blocked_reentry_phase_profile_missing")

    (growth_id,) = selection.receipt.owner_receipt_refs
    if reentry_event_id != "evt_acquisition_reentry_" + growth_id.removeprefix("sha256:"):
        raise ValueError("native_acquisition_blocked_reentry_event_mismatch")
    growth_selector = ArtifactID.model_validate(growth_id)
    growth_manifest = read_core_manifest_profile(store, growth_selector)[0]
    if growth_manifest.kind != "runtime_quality.acquisition_world_growth_receipt":
        raise ValueError("native_acquisition_blocked_reentry_growth_missing")
    growth = AcquisitionWorldGrowthReceipt.model_validate(
        read_core_json_artifact(store, artifact_ref_for_manifest(growth_manifest)).value
    )
    activation = growth.activation
    overlay_ref = activation.overlay_admission_receipt_ref
    if overlay_ref.manifest_profile_sha256 is None or str(overlay_ref.artifact_id) != (
        reentry_receipt.overlay_receipt_ref
    ):
        raise ValueError("native_acquisition_blocked_reentry_overlay_mismatch")
    overlay = ActivatedOverlayAdmissionStatement.model_validate(
        load_verified_epoch_statement(
            store=store,
            ref=overlay_ref,
            expected_kind="epoch.activated_overlay_admission_receipt",
        )
    )
    if (
        growth.selection.design_problem_ref != reentry_receipt.design_problem_ref
        or growth.selection.epoch_id != reentry_receipt.epoch_id
        or growth.passport_id != reentry_receipt.passport_id
        or overlay.epoch_id != reentry_receipt.epoch_id
        or overlay.passport_id != reentry_receipt.passport_id
        or overlay.baseline_before_sha256 != reentry_receipt.baseline_content_hash
        or overlay.admitted_observation_count != reentry_receipt.admitted_observation_count
        or growth.previously_active_observations + growth.admitted_observation_delta
        != reentry_receipt.admitted_observation_count
        or overlay.semantic_epoch_stamp != activation.semantic_epoch_stamp
        or overlay.semantic_epoch_stamp.epoch_ref != reentry_receipt.semantic_epoch_ref
        or overlay.semantic_epoch_production_receipt_ref
        != activation.semantic_epoch_production_receipt_ref
        or str(activation.semantic_epoch_production_receipt_ref.artifact_id)
        != reentry_receipt.semantic_epoch_production_receipt_ref
        or content_sha256(overlay.model_dump(mode="json"))
        != reentry_receipt.overlay_receipt_content_hash
    ):
        raise ValueError("native_acquisition_blocked_reentry_overlay_mismatch")
    return RunNativeGenericBlockedAcquisitionHistoryEntryV1(
        schema_version="policyos.runtime.run_native_generic_blocked_acquisition_history.v1",
        source_job_id=route_receipt.source_job_id,
        action_job_id=route_receipt.job_id,
        candidate_id=cycle.selected_candidate_ref,
        route_id=route_receipt.route_id,
        action_generation=route_receipt.action_generation,
        route_receipt_ref=route_receipt_ref,
        reentry_receipt_ref=reentry_receipt_ref,
        source_compiled_ref=compiled_ref,
        pending_action_phase_ref=pending_ref,
        source_cycle_index=reentry_receipt.source_cycle_index,
        continued_cycle_index=cycle.cycle_index,
        blocker_code=blocker,
    )


def _candidate_acquisition_history_projection(
    *,
    compiled: Any,
    compiled_ref: Any,
    recursive_run: Any,
    store: Any,
    control_service: Any | None,
    core_run_id: str,
    control_job_id: str | None,
    source_status: str | None,
    tenant_id: str | None,
    cell_id: str | None,
) -> tuple[
    tuple[
        RunCandidateSimulationAcquisitionHistoryEntry
        | RunCandidateBlockedAcquisitionHistoryEntryV1
        | RunCandidateSimulationAcquisitionHistoryEntryV3
        | RunCandidateSimulationAcquisitionHistoryEntryV4
        | RunCandidateSimulationAcquisitionHistoryEntryV5
        | RunNativeGenericAcquisitionHistoryEntryV1
        | RunNativeGenericBlockedAcquisitionHistoryEntryV1,
        ...,
    ],
    str | None,
    RunCandidateSourceCurrentProjection | None,
]:
    """Resolve persisted acquisition receipts without asserting route currentness."""
    current_projection: RunCandidateSourceCurrentProjection | None = None
    if not tenant_id or not cell_id or not control_job_id:
        return (), "acquisition_n4_source_not_established", current_projection
    if control_service is None or getattr(control_service, "_artifact_store", None) is not store:
        return (), "acquisition_action_history_not_observed", current_projection

    control_store = getattr(control_service, "_control_store", None)
    event_log = getattr(control_service, "_diagnostic_event_log", None)
    list_heads = getattr(control_store, "list_acquisition_action_heads_for_source", None)
    source_resolver = getattr(
        control_service,
        "resolve_completed_control_job_core_run_source",
        None,
    )
    if not callable(list_heads) or not callable(source_resolver) or event_log is None:
        return (), "acquisition_action_history_not_observed", current_projection

    from polisyos.core.artifacts import artifact_ref_identity_key

    try:
        control_job = control_store.get_job(control_job_id)
        if (
            control_job is None
            or control_job.job_id != control_job_id
            or control_job.kind != "natural_language_run"
            or control_job.state != "completed"
            or not isinstance(control_job.run_id, str)
            or not control_job.run_id.strip()
        ):
            raise ValueError("acquisition_history_source_job_not_completed")
        completed_core_source = source_resolver(
            control_job,
            expected_control_run_id=control_job.run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        if (
            completed_core_source.run_id != core_run_id
            or completed_core_source.manifest.control_job_id != control_job_id
            or not any(
                artifact_ref_identity_key(output_ref) == artifact_ref_identity_key(compiled_ref)
                for output_ref in completed_core_source.manifest.outputs
            )
        ):
            raise ValueError("acquisition_history_compiled_output_not_job_owned")
        source_run_id = control_job.run_id
        source_job_id = control_job.job_id
        if compiled.n4_recursive_source_ref is not None and (
            source_status != "resolved"
            or compiled.n4_recursive_source_job_id != source_job_id
            or compiled.n4_recursive_source_run_id != source_run_id
            or compiled.n4_recursive_source_tenant_id != tenant_id
            or compiled.n4_recursive_source_cell_id != cell_id
        ):
            return (), "acquisition_n4_source_not_established", current_projection
        heads = list_heads(
            tenant_id=tenant_id,
            cell_id=cell_id,
            run_id=source_run_id,
            source_job_id=source_job_id,
        )
    except CanonicalProfileRefusalError:
        raise
    except Exception:
        return (), "acquisition_action_history_integrity_not_established", current_projection
    if not heads:
        return (), "acquisition_action_history_not_observed", current_projection
    current_projection = _candidate_source_current_projection(
        control_service=control_service,
        control_store=control_store,
        store=store,
        event_log=event_log,
        source_run_id=source_run_id,
        source_job_id=source_job_id,
        compiled_ref=compiled_ref,
        compiled_content_hash=compiled.content_hash,
        tenant_id=tenant_id,
        cell_id=cell_id,
    )
    route_current_projection = current_projection

    from polisyos.core.artifacts import (
        ArtifactID,
        ArtifactRef,
        artifact_ref_identity_key,
    )
    from polisyos.runtime.quality.acquisition_route_loop import (
        AcquisitionCandidateExperimentTerminalReceipt,
        AcquisitionCandidateExperimentTerminalReceiptV2,
        AcquisitionCandidateRouteLoopReceipt,
        AcquisitionRouteLoopReceipt,
        AcquisitionRoutePhaseReceipt,
    )
    from polisyos.runtime.quality.authority_reconciliation import (
        AuthorityReconciliationError,
        reconcile_authority_ref,
    )
    from polisyos.runtime.quality.candidate_simulation import (
        CandidateSimulationN5InputV5,
    )
    from polisyos.runtime.quality.generation_cycle import (
        AcquisitionOverlayReentryReceipt,
        GenerationCycleError,
        _candidate_simulation_selected_n4_source_ref,
        _current_candidate_summaries,
        _cycle_basis_ref,
        candidate_source_first_n5_deferred,
        validate_acquisition_overlay_continuation,
    )
    from polisyos.runtime.quality.generation_source import (
        GenerationSourceRepository,
        N4CandidateScenarioSourceRecordV3,
        candidate_scenario_semantic_identity_hash,
    )
    from polisyos.runtime.quality.recursive_generation_cycle import RecursiveCycleNode

    def _selected_ref(ref_id: str, *, kind: str, profile: str | None = None) -> ArtifactRef:
        return ArtifactRef(
            artifact_id=ArtifactID.model_validate(ref_id),
            kind=kind,
            media_type="application/json",
            manifest_profile_sha256=profile,
        )

    def _read_authority_payload(
        ref: ArtifactRef,
        *,
        expected_kind: str,
        expected_schema: str,
        expected_version: str | tuple[str, ...],
        expected_job_id: str,
    ) -> tuple[Any, bytes, Any, ArtifactRef]:
        expected_producer = {
            "runtime_quality.acquisition_route_loop_receipt": (
                "polisyos.runtime.acquisition_route_loop"
            ),
            "runtime_quality.acquisition_route_phase_receipt": (
                "polisyos.runtime.acquisition_route_loop"
            ),
            "runtime_quality.acquisition_overlay_reentry_receipt": (
                "polisyos.runtime.acquisition_world_growth"
            ),
        }.get(expected_kind)
        if expected_producer is None:
            raise ValueError("acquisition_history_artifact_kind_unsupported")
        manifest = read_core_manifest_profile(store, ref)[0]
        ref = artifact_ref_for_manifest(manifest)
        if not store.verify(ref).ok:
            raise ValueError("acquisition_history_artifact_integrity_not_established")
        schema = manifest.artifact_schema
        if (
            manifest.kind != expected_kind
            or manifest.media_type != "application/json"
            or schema is None
            or schema.name != expected_schema
            or schema.version
            not in (
                expected_version if isinstance(expected_version, tuple) else (expected_version,)
            )
            or manifest.producer.component != expected_producer
            or manifest.tenant_context is None
            or manifest.tenant_context.tenant_id != tenant_id
            or manifest.tenant_context.cell_id != cell_id
        ):
            raise ValueError("acquisition_history_artifact_manifest_mismatch")
        payload_bytes = store.get_bytes(ref)
        expected_id = "sha256:" + hashlib.sha256(payload_bytes).hexdigest()
        if (
            str(ref.artifact_id) != expected_id
            or str(manifest.artifact_id) != expected_id
            or manifest.integrity.sha256 != expected_id.removeprefix("sha256:")
            or manifest.byte_size != len(payload_bytes)
        ):
            raise ValueError("acquisition_history_artifact_content_mismatch")
        report = reconcile_authority_ref(
            artifact_store=store,
            event_log=event_log,
            cas_ref=ref,
            expected_tenant_id=tenant_id,
            expected_cell_id=cell_id,
            expected_run_id=source_run_id,
            expected_job_id=expected_job_id,
        )
        if report.cas_ref != expected_id or report.durable_event_id is None:
            raise ValueError("acquisition_history_event_binding_mismatch")
        # Preserve the exact manifest view selected for this GET. The action head
        # remains ID-only; this reader-materialized profile is not producer attestation
        # and does not promote currentness, status, or authority.
        return (
            read_core_json_artifact(store, ref, raw_payload_bytes=payload_bytes).value,
            payload_bytes,
            report,
            ref,
        )

    def _resolve_n5_v5_source(
        input_ref: ArtifactRef,
        *,
        expected_run_id: str,
        expected_job_id: str,
        expected_tenant_id: str,
        expected_cell_id: str,
    ) -> tuple[CandidateSimulationN5InputV5, N4CandidateScenarioSourceRecordV3]:
        if (
            input_ref.kind != "runtime.quality.candidate_simulation_n5_input"
            or input_ref.media_type != "application/json"
        ):
            raise ValueError("acquisition_reentry_n5_input_ref_invalid")
        manifest = read_core_manifest_profile(store, input_ref)[0]
        if not store.verify(input_ref).ok:
            raise ValueError("acquisition_reentry_n5_input_ref_invalid")
        if (
            manifest.artifact_schema is None
            or manifest.artifact_schema.name != "policyos.runtime.candidate_simulation.n5_input.v5"
            or manifest.artifact_schema.version != "5.0"
            or manifest.tenant_context is None
            or manifest.tenant_context.tenant_id != expected_tenant_id
            or manifest.tenant_context.cell_id != expected_cell_id
        ):
            raise ValueError("acquisition_reentry_n5_input_manifest_mismatch")
        repository = GenerationSourceRepository(store)
        input_record = repository.resolve_candidate_simulation_v5(
            ref=input_ref,
            expected_run_id=expected_run_id,
            expected_job_id=expected_job_id,
            expected_tenant_id=expected_tenant_id,
            expected_cell_id=expected_cell_id,
        )
        if type(input_record) is not CandidateSimulationN5InputV5:
            raise ValueError("acquisition_reentry_n5_input_schema_mismatch")
        source = repository.load_candidate_scenario_source_v3(
            input_record.n4_source_ref,
            expected_run_id=expected_run_id,
            expected_job_id=expected_job_id,
            expected_tenant_id=expected_tenant_id,
            expected_cell_id=expected_cell_id,
        )
        if type(source) is not N4CandidateScenarioSourceRecordV3:
            raise ValueError("acquisition_reentry_n4_source_schema_mismatch")
        return input_record, source

    def _verified_same_candidate_origin(
        old_source: N4CandidateScenarioSourceRecordV3,
        old_source_ref: ArtifactRef,
        new_source: N4CandidateScenarioSourceRecordV3,
    ) -> ArtifactRef:
        """Check both occurrence identities and the original root across reentries."""
        old_semantic_identity = candidate_scenario_semantic_identity_hash(
            stable_subject_ref=old_source.stable_subject_ref,
            proposal=old_source.proposal,
            candidate=old_source.candidate,
            profile=old_source.profile,
        )
        new_semantic_identity = candidate_scenario_semantic_identity_hash(
            stable_subject_ref=new_source.stable_subject_ref,
            proposal=new_source.proposal,
            candidate=new_source.candidate,
            profile=new_source.profile,
        )
        expected_origin_ref = old_source.origin_source_ref or old_source_ref
        expected_origin_source_ref = ArtifactRef.model_validate(
            expected_origin_ref.model_dump(mode="json")
        )
        if (
            old_semantic_identity != old_source.semantic_identity_hash
            or new_semantic_identity != new_source.semantic_identity_hash
            or old_source.stable_subject_ref != new_source.stable_subject_ref
            or old_source.semantic_identity_hash != new_source.semantic_identity_hash
            or old_source.profile_selection_ref != new_source.profile_selection_ref
            or old_source.candidate.candidate_id != new_source.candidate.candidate_id
            or old_source.candidate_occurrence_hash == new_source.candidate_occurrence_hash
            or old_source.world_model_record_hash == new_source.world_model_record_hash
            or new_source.origin_source_ref is None
            or artifact_ref_identity_key(new_source.origin_source_ref)
            != artifact_ref_identity_key(expected_origin_ref)
        ):
            raise ValueError("acquisition_reentry_same_candidate_lineage_mismatch")
        return expected_origin_source_ref

    history_entries: list[
        RunCandidateSimulationAcquisitionHistoryEntry
        | RunCandidateBlockedAcquisitionHistoryEntryV1
        | RunCandidateSimulationAcquisitionHistoryEntryV3
        | RunCandidateSimulationAcquisitionHistoryEntryV4
        | RunCandidateSimulationAcquisitionHistoryEntryV5
        | RunNativeGenericAcquisitionHistoryEntryV1
        | RunNativeGenericBlockedAcquisitionHistoryEntryV1
    ] = []
    matching_receipts: list[
        tuple[
            Any,
            ArtifactRef,
            AcquisitionRouteLoopReceipt
            | AcquisitionCandidateRouteLoopReceipt
            | AcquisitionCandidateExperimentTerminalReceipt
            | AcquisitionCandidateExperimentTerminalReceiptV2
            | RunCandidateSimulationAcquisitionHistoryEntryV3,
            Any,
        ]
    ] = []
    matching_incomplete = False
    terminal_projection_unavailable = False
    v5_route_ids: set[str] = set()
    v5_current_by_head: dict[tuple[str, int, int], RunCandidateSourceCurrentProjection] = {}
    v5_refusal_by_head: dict[tuple[str, int, int], str] = {}
    latest_head_key_by_route: dict[str, tuple[str, int, int]] = {}

    def _v5_head_key(head: Any) -> tuple[str, int, int]:
        return (head.route_id, head.action_generation, head.head_generation)

    def _v5_unavailable(code: str) -> RunCandidateSourceCurrentProjection:
        return RunCandidateSourceCurrentProjection(status="not_established", issues=(code,))

    def _retain_latest_v5_unavailability(head: Any, issue: str) -> bool:
        """Keep prior verified rows while refusing only the selected V5 head."""
        nonlocal terminal_projection_unavailable
        key = _v5_head_key(head)
        if head.route_id not in v5_route_ids or latest_head_key_by_route.get(head.route_id) != key:
            return False
        terminal_projection_unavailable = True
        v5_refusal_by_head[key] = issue
        return True

    for head in heads:
        key = _v5_head_key(head)
        previous_key = latest_head_key_by_route.get(head.route_id)
        if previous_key is None or key[1:] > previous_key[1:]:
            latest_head_key_by_route[head.route_id] = key

    selected_profile_refusal_codes = {
        "canon_profile_raw_manifest_invalid",
        "canon_profile_invalid",
        "canon_profile_incomplete",
        "canon_profile_selected_manifest_changed",
        "canon_profile_payload_bytes_invalid",
        "canon_profile_payload_nonconformant",
        "canon_profile_selected_payload_identity_mismatch",
    }

    def _retain_latest_v5_profile_refusal(head: Any, exc: CanonicalProfileRefusalError) -> bool:
        """Preserve older V5 history while refusing a corrupt selected latest profile."""
        key = _v5_head_key(head)
        if (
            head.route_id not in v5_route_ids
            or latest_head_key_by_route.get(head.route_id) != key
            or exc.code not in selected_profile_refusal_codes
        ):
            return False
        return _retain_latest_v5_unavailability(
            head,
            "candidate_source_current_v5_latest_terminal_profile_refused:" + exc.code,
        )

    def _retain_latest_v5_result_absence(head: Any, exc: GenerationCycleError) -> bool:
        """Keep the latest occurrence unavailable when its selected result is absent."""
        if exc.code == _PARTIAL_CANDIDATE_N5_PROOF_UNAVAILABLE:
            return _retain_latest_v5_unavailability(head, exc.code)
        return (
            exc.code == "joint_simulation_result_unavailable"
            and isinstance(exc.__cause__, FileNotFoundError)
            and _retain_latest_v5_unavailability(
                head,
                "candidate_source_current_v5_selected_result_unavailable",
            )
        )

    try:
        for head in heads:
            verified_source = None
            if (
                head.tenant_id != tenant_id
                or head.cell_id != cell_id
                or head.run_id != source_run_id
                or head.source_job_id != source_job_id
            ):
                raise ValueError("acquisition_action_head_scope_mismatch")
            if head.receipt_ref != head.receipt_sha256:
                raise ValueError("acquisition_action_head_ref_mismatch")
            if head.receipt_phase == "terminal":
                route_receipt_ref = _selected_ref(
                    head.receipt_ref,
                    kind="runtime_quality.acquisition_route_loop_receipt",
                    profile=head.receipt_manifest_profile_sha256,
                )
                try:
                    route_manifest = read_core_manifest_profile(store, route_receipt_ref)[0]
                except CanonicalProfileRefusalError as exc:
                    if _retain_latest_v5_profile_refusal(head, exc):
                        continue
                    raise
                except FileNotFoundError:
                    if _retain_latest_v5_unavailability(
                        head,
                        "candidate_source_current_v5_latest_terminal_not_established",
                    ):
                        continue
                    raise
                route_schema = route_manifest.artifact_schema
                terminal_epochs = {
                    "polisyos.runtime.AcquisitionRouteLoopReceipt": (
                        "1.0",
                        "1.1",
                        "1.2",
                        "2.0",
                        "3.0",
                    ),
                    "polisyos.runtime.AcquisitionCandidateExperimentTerminalReceipt": (
                        "1.0",
                        "2.0",
                    ),
                }
                if (
                    route_manifest.kind != "runtime_quality.acquisition_route_loop_receipt"
                    or route_schema is None
                    or route_schema.name not in terminal_epochs
                    or route_schema.version not in terminal_epochs[route_schema.name]
                ):
                    raise ValueError("acquisition_history_terminal_schema_unsupported")
                is_v5_experiment_terminal = (
                    route_schema.name
                    == "polisyos.runtime.AcquisitionCandidateExperimentTerminalReceipt"
                )
                if is_v5_experiment_terminal:
                    v5_route_ids.add(head.route_id)
                try:
                    route_payload, _route_bytes, route_report, route_receipt_ref = (
                        _read_authority_payload(
                            route_receipt_ref,
                            expected_kind="runtime_quality.acquisition_route_loop_receipt",
                            expected_schema=route_schema.name,
                            expected_version=terminal_epochs[route_schema.name],
                            expected_job_id=head.job_id,
                        )
                    )
                except CanonicalProfileRefusalError as exc:
                    if _retain_latest_v5_profile_refusal(head, exc):
                        continue
                    raise
                except FileNotFoundError:
                    if _retain_latest_v5_unavailability(
                        head,
                        "candidate_source_current_v5_latest_terminal_not_established",
                    ):
                        continue
                    raise
                except ArtifactIntegrityError:
                    if _retain_latest_v5_unavailability(
                        head,
                        "candidate_source_current_v5_latest_terminal_integrity_not_established",
                    ):
                        continue
                    raise
                except AuthorityReconciliationError as exc:
                    if (
                        is_v5_experiment_terminal
                        and exc.code in {"authority_payload_mismatch", "authority_orphan_cas"}
                        and _retain_latest_v5_unavailability(
                            head,
                            "candidate_source_current_v5_latest_terminal_authority_refused:"
                            + exc.code,
                        )
                    ):
                        continue
                    raise
                except ValueError as exc:
                    if str(exc) in {
                        "acquisition_history_artifact_integrity_not_established",
                        "acquisition_history_artifact_content_mismatch",
                    } and _retain_latest_v5_unavailability(
                        head,
                        "candidate_source_current_v5_latest_terminal_integrity_not_established",
                    ):
                        continue
                    raise
                if (
                    route_schema.name
                    == "polisyos.runtime.AcquisitionCandidateExperimentTerminalReceipt"
                ):
                    if head.receipt_manifest_profile_sha256 is None:
                        terminal_projection_unavailable = True
                        v5_refusal_by_head[_v5_head_key(head)] = (
                            "candidate_source_current_v5_latest_terminal_profile_missing"
                        )
                        continue
                    if (
                        not isinstance(route_payload, dict)
                        or route_payload.get("schema_version")
                        != f"AcquisitionCandidateExperimentTerminalReceipt@{route_schema.version}"
                    ):
                        if _retain_latest_v5_unavailability(
                            head,
                            "candidate_source_current_v5_latest_terminal_schema_mismatch",
                        ):
                            continue
                        raise ValueError("acquisition_history_terminal_schema_mismatch")
                    from polisyos.runtime.quality.acquisition_evaluation_history import (
                        verify_candidate_experiment_terminal_history,
                    )

                    try:
                        verified = verify_candidate_experiment_terminal_history(
                            control_service=control_service,
                            head=head,
                            terminal_ref=route_receipt_ref,
                        )
                    except CanonicalProfileRefusalError as exc:
                        if _retain_latest_v5_profile_refusal(head, exc):
                            continue
                        raise
                    except GenerationCycleError as exc:
                        if _retain_latest_v5_result_absence(head, exc):
                            continue
                        raise
                    except FileNotFoundError:
                        if _retain_latest_v5_unavailability(
                            head,
                            "candidate_source_current_v5_latest_terminal_not_established",
                        ):
                            continue
                        raise
                    except ArtifactIntegrityError:
                        if _retain_latest_v5_unavailability(
                            head,
                            "candidate_source_current_v5_latest_terminal_integrity_not_established",
                        ):
                            continue
                        raise
                    if artifact_ref_identity_key(
                        verified.terminal.compiled_ref
                    ) != artifact_ref_identity_key(compiled_ref):
                        continue
                    if verified.terminal.terminal_outcome == "candidate_blocked":
                        # V5 has no blocked-terminal variant. Preserve verified
                        # earlier rows and report this surface gap explicitly.
                        terminal_projection_unavailable = True
                        v5_refusal_by_head[_v5_head_key(head)] = (
                            "candidate_source_current_v5_blocked_terminal"
                        )
                        continue
                    matching_receipts.append((head, route_receipt_ref, verified.terminal, verified))
                    continue
                if route_schema.version == "3.0":
                    if head.receipt_manifest_profile_sha256 is None:
                        raise ValueError("candidate_history_terminal_profile_missing")
                    from polisyos.runtime.quality.acquisition_evaluation_history import (
                        verify_candidate_terminal_history,
                    )

                    verified = verify_candidate_terminal_history(
                        control_service=control_service,
                        head=head,
                        terminal_ref=route_receipt_ref,
                    )
                    if verified.terminal.compiled_ref != str(compiled_ref.artifact_id):
                        continue
                    matching_receipts.append((head, route_receipt_ref, verified.terminal, verified))
                    continue
                if route_schema.version == "2.0":
                    # Dispatch by the selected manifest epoch before legacy parsing.
                    # The Runtime owner reopens the actual closure; payload flags
                    # and a readable decision blob cannot establish this join.
                    if not isinstance(route_payload, dict):
                        raise ValueError("acquisition_history_terminal_payload_invalid")
                    if route_payload.get("compiled_ref") != str(compiled_ref.artifact_id):
                        continue
                    from polisyos.runtime.quality.acquisition_evaluation_history import (
                        verify_acquisition_retention_history,
                    )

                    verified = verify_acquisition_retention_history(
                        artifact_store=store,
                        event_log=event_log,
                        control_store=control_store,
                        control_service=control_service,
                        head=head,
                        route_receipt_ref=route_receipt_ref,
                        compiled_ref=compiled_ref,
                        source_run_id=source_run_id,
                        source_job_id=source_job_id,
                        tenant_id=tenant_id,
                        cell_id=cell_id,
                    )
                    verified_source = verified
                    if verified.history_entry is not None:
                        if verified.legacy_receipt is not None:
                            raise ValueError("acquisition_history_v3_projection_ambiguous")
                        retained_entry = (
                            RunCandidateSimulationAcquisitionHistoryEntryV3.model_validate(
                                verified.history_entry
                            )
                        )
                        retained_observation = _acquisition_selected_n5_observation(
                            selected=retained_entry.retained_evaluation,
                            store=store,
                            tenant_id=tenant_id,
                            cell_id=cell_id,
                        )
                        matching_receipts.append(
                            (
                                head,
                                route_receipt_ref,
                                RunCandidateSimulationAcquisitionHistoryEntryV3.model_validate(
                                    {
                                        **retained_entry.model_dump(mode="python"),
                                        "selected_n5_observation": retained_observation,
                                    }
                                ),
                                verified_source,
                            )
                        )
                        continue
                    if verified.legacy_receipt is None:
                        raise ValueError("acquisition_history_v3_projection_missing")
                    route_receipt = verified.legacy_receipt
                else:
                    route_receipt = AcquisitionRouteLoopReceipt.model_validate(route_payload)
                receipt = route_receipt
            else:
                route_receipt_ref = _selected_ref(
                    head.receipt_ref,
                    kind="runtime_quality.acquisition_route_phase_receipt",
                    profile=head.receipt_manifest_profile_sha256,
                )
                route_payload, _route_bytes, route_report, route_receipt_ref = (
                    _read_authority_payload(
                        route_receipt_ref,
                        expected_kind="runtime_quality.acquisition_route_phase_receipt",
                        expected_schema="polisyos.runtime.AcquisitionRoutePhaseReceipt",
                        expected_version=("1.0", "1.1", "1.3"),
                        expected_job_id=head.job_id,
                    )
                )
                receipt = AcquisitionRoutePhaseReceipt.model_validate(route_payload)
            if any(
                getattr(receipt, field) != getattr(head, field)
                for field in (
                    "tenant_id",
                    "cell_id",
                    "run_id",
                    "source_job_id",
                    "route_id",
                    "action_generation",
                    "job_id",
                    "coarse_phase",
                    "receipt_phase",
                    "recovery_state",
                    "predecessor_receipt_ref",
                )
            ):
                raise ValueError("acquisition_action_head_binding_mismatch")
            if route_report.durable_event_id != head.durable_event_id:
                raise ValueError("acquisition_action_head_event_binding_mismatch")
            current_head = control_store.get_acquisition_action_head(
                tenant_id=head.tenant_id,
                cell_id=head.cell_id,
                run_id=head.run_id,
                source_job_id=head.source_job_id,
                route_id=head.route_id,
                action_generation=head.action_generation,
            )
            if current_head != head:
                raise ValueError("acquisition_action_head_readback_mismatch")
            if receipt.compiled_ref != str(compiled_ref.artifact_id):
                continue
            if head.receipt_phase != "terminal":
                matching_incomplete = True
                continue
            if not isinstance(receipt, AcquisitionRouteLoopReceipt):
                raise ValueError("acquisition_action_terminal_receipt_type_mismatch")
            if receipt.run_id != source_run_id or receipt.source_job_id != source_job_id:
                raise ValueError("acquisition_action_head_source_binding_mismatch")
            route_receipt = receipt
            if route_receipt.terminal_outcome == "inputs_pending":
                verified_pending = control_service.acquisition_route_sink.verify_action_head(head)
                if verified_pending.latest_receipt != route_receipt:
                    raise ValueError("native_inputs_pending_history_head_mismatch")
            matching_receipts.append((head, route_receipt_ref, route_receipt, verified_source))

        if not matching_receipts and not history_entries:
            if terminal_projection_unavailable and not v5_route_ids:
                return (
                    (),
                    "acquisition_action_history_terminal_projection_unavailable",
                    current_projection,
                )
            if not terminal_projection_unavailable:
                if v5_route_ids:
                    current_projection = _v5_unavailable(
                        "candidate_source_current_v5_latest_terminal_not_established"
                    )
                return (
                    (),
                    "acquisition_action_history_incomplete"
                    if matching_incomplete
                    else "acquisition_action_history_not_observed",
                    current_projection,
                )

        frontier_snapshots: dict[
            AcquisitionEvaluationFrontierKey, AcquisitionEvaluationFrontierRecord | None
        ] = {}
        for _head, route_receipt_ref, route_receipt, verified_source in matching_receipts:
            from polisyos.runtime.quality.acquisition_evaluation import (
                CandidateEvaluationTerminalHistory,
                CandidateExperimentTerminalHistory,
            )

            if type(verified_source) in {
                CandidateEvaluationTerminalHistory,
                CandidateExperimentTerminalHistory,
            }:
                try:
                    if (
                        type(verified_source) is CandidateExperimentTerminalHistory
                        and verified_source.frontier_after is None
                    ):
                        blocked = _candidate_experiment_blocked_history_projection(
                            verified=verified_source,
                            store=store,
                            control_store=control_store,
                            settlement_store=control_service._llm_producer_settlement_store,
                        )
                        if blocked is None:
                            terminal_projection_unavailable = True
                            _retain_latest_v5_unavailability(
                                _head,
                                "candidate_source_current_v5_blocked_evaluation_not_established",
                            )
                            continue
                        entry, frontier_key, frontier = blocked
                        frontier_selection = None if frontier is None else "superseded"
                    else:
                        entry, frontier = _candidate_terminal_history_v5_projection(
                            verified=verified_source,
                            store=store,
                            control_store=control_store,
                            tenant_id=tenant_id,
                            cell_id=cell_id,
                        )
                        frontier_key = frontier.key
                        frontier_selection = entry.frontier_selection
                except CanonicalProfileRefusalError as exc:
                    if type(
                        verified_source
                    ) is CandidateExperimentTerminalHistory and _retain_latest_v5_profile_refusal(
                        _head, exc
                    ):
                        continue
                    raise
                except GenerationCycleError as exc:
                    if type(verified_source) is CandidateExperimentTerminalHistory:
                        if exc.code == _PARTIAL_CANDIDATE_N5_PROOF_UNAVAILABLE:
                            terminal_projection_unavailable = True
                            _retain_latest_v5_unavailability(_head, exc.code)
                            continue
                        if _retain_latest_v5_result_absence(_head, exc):
                            continue
                    raise
                except FileNotFoundError:
                    if type(
                        verified_source
                    ) is CandidateExperimentTerminalHistory and _retain_latest_v5_unavailability(
                        _head,
                        "candidate_source_current_v5_latest_terminal_not_established",
                    ):
                        continue
                    raise
                except ArtifactIntegrityError:
                    if type(
                        verified_source
                    ) is CandidateExperimentTerminalHistory and _retain_latest_v5_unavailability(
                        _head,
                        "candidate_source_current_v5_latest_terminal_integrity_not_established",
                    ):
                        continue
                    raise
                previous = frontier_snapshots.setdefault(frontier_key, frontier)
                if previous != frontier:
                    raise ValueError("candidate_history_frontier_changed_during_read")
                history_entries.append(entry)
                if type(verified_source) is CandidateExperimentTerminalHistory:
                    v5_route_ids.add(_head.route_id)
                    v5_current_by_head[_v5_head_key(_head)] = (
                        _candidate_source_current_projection_from_v5_history(
                            verified=verified_source,
                            frontier_selection=frontier_selection,
                            no_frontier_history=(
                                entry
                                if type(entry) is RunCandidateSimulationAcquisitionHistoryEntryV4
                                else None
                            ),
                        )
                    )
                continue
            if isinstance(route_receipt, RunCandidateSimulationAcquisitionHistoryEntryV3):
                history_entries.append(route_receipt)
                continue
            if not isinstance(route_receipt, AcquisitionRouteLoopReceipt):
                raise ValueError("candidate_history_terminal_verification_missing")
            if route_receipt.terminal_outcome == "candidate_reentry_completed":
                from polisyos.runtime.quality.acquisition_route_loop import AcquisitionRouteLoop
                from polisyos.runtime.quality.generation_cycle import (
                    generation_cycle_run_content_hash,
                )

                owner = AcquisitionRouteLoop(
                    control_store=control_store,
                    artifact_store=store,
                    event_log=event_log,
                    core_source_resolver=source_resolver,
                    tenant_id=tenant_id,
                    cell_id=cell_id,
                    action_outcome_reader=control_service.acquisition_route_sink,
                )
                closure = owner.resolve_current_route(run_id=source_run_id)
                if (
                    closure.source_job_id != source_job_id
                    or closure.compiled_ref != str(compiled_ref.artifact_id)
                    or closure.compiled_content_hash != compiled.content_hash
                ):
                    raise ValueError("candidate_history_compiled_source_mismatch")
                matches = [
                    item
                    for item in closure.candidate_basis_transitions
                    if item.route_id == route_receipt.route_id
                    and item.action_generation == route_receipt.action_generation
                    and item.action_job_id == route_receipt.job_id
                ]
                if len(matches) != 1 or route_receipt.candidate_reentry_ref is None:
                    raise ValueError("candidate_history_transition_not_selected")
                selected = matches[0]
                if route_receipt.candidate_action_ref is None or artifact_ref_identity_key(
                    selected.candidate_action_ref
                ) != artifact_ref_identity_key(route_receipt.candidate_action_ref):
                    raise ValueError("candidate_history_action_mismatch")
                from polisyos.runtime.quality.candidate_source_reentry_history import (
                    verify_candidate_source_reentry_history,
                )

                verified_selected = verify_candidate_source_reentry_history(
                    artifact_store=store,
                    event_log=event_log,
                    control_store=control_store,
                    receipt_ref=route_receipt.candidate_reentry_ref,
                    expected_tenant_id=tenant_id,
                    expected_cell_id=cell_id,
                    expected_run_id=source_run_id,
                    expected_source_job_id=source_job_id,
                    expected_action_job_id=route_receipt.job_id,
                    expected_route_id=route_receipt.route_id,
                    expected_action_generation=route_receipt.action_generation,
                    expected_selected_action_ref=route_receipt.candidate_action_ref,
                )
                if verified_selected != selected:
                    raise ValueError("candidate_history_receipt_mismatch")
                if current_projection is not None and current_projection.status == "resolved":
                    latest = closure.candidate_basis_transitions[-1]
                    current_projection = _candidate_history_reconcile_current_basis(
                        current_projection,
                        generation_run_content_hash=generation_cycle_run_content_hash(
                            closure.generation_run
                        ),
                        basis_transition_content_hash=latest.basis_transition.content_hash,
                        basis_cycle_index=latest.basis_transition.to_cycle_index,
                    )
                    if current_projection is not None and current_projection.status != "resolved":
                        return (
                            (),
                            "acquisition_action_history_integrity_not_established",
                            current_projection,
                        )

                def core_ref(ref: Any) -> ArtifactRef | None:
                    return ArtifactRef.model_validate(ref.model_dump(mode="json")) if ref else None

                history_entries.append(
                    RunCandidateSimulationAcquisitionHistoryEntryV4(
                        route_receipt_ref=route_receipt_ref,
                        reentry_receipt_ref=route_receipt.candidate_reentry_ref,
                        route_id=selected.route_id,
                        action_generation=selected.action_generation,
                        candidate_action_ref=core_ref(selected.candidate_action_ref),
                        candidate_source_ref=core_ref(selected.candidate_source_ref),
                        data_snapshot_ref=core_ref(selected.data_snapshot_ref),
                        world_model_ref=core_ref(selected.world_model_ref),
                        context_job_ref=core_ref(selected.context_job_ref),
                        model_declaration_ref=core_ref(selected.model_declaration_ref),
                        ncm_ref=core_ref(selected.ncm_ref),
                        n4_source_ref=core_ref(selected.n4_source_ref),
                        n5_input_ref=core_ref(selected.n5_input_ref),
                        n5_execution_ref=core_ref(selected.n5_execution_ref),
                        n5_result_ref=core_ref(selected.n5_result_ref),
                        simulation_status=selected.new_cycle.simulation.status,
                        simulation_authority_blockers=selected.new_cycle.simulation.authority_blockers,
                        source_cycle_index=selected.source_cycle_index,
                        continued_cycle_index=selected.new_cycle.cycle_index,
                        source_generation_run_content_hash=selected.source_generation_run_content_hash,
                        continued_generation_run_content_hash=selected.continued_generation_run_content_hash,
                        basis_transition_content_hash=selected.basis_transition.content_hash,
                        limitations=selected.limitations,
                    )
                )
                continue
            if route_receipt.terminal_outcome == "inputs_pending":
                from polisyos.runtime.quality.acquisition_world_growth import (
                    replay_native_derivation_action_inputs,
                )

                replay_native_derivation_action_inputs(
                    store, event_log=event_log, control_store=control_store, receipt=route_receipt
                )
                history_entries.append(
                    RunCandidateSimulationAcquisitionHistoryEntry(
                        schema_version="policyos.runtime.run_candidate_simulation_acquisition_history.v3",
                        route_receipt_ref=route_receipt_ref,
                        route_id=route_receipt.route_id,
                        action_generation=route_receipt.action_generation,
                        terminal_outcome="inputs_pending",
                        model_goal_status="inputs_pending",
                        native_input_collection_ref=route_receipt.native_input_collection_ref,
                        owner_declared_profile_ref=route_receipt.owner_declared_profile_ref,
                        reentry_receipt_schema_version=None,
                        continuation_join_status="not_applicable",
                        origin_source_binding_status="not_supplied",
                    )
                )
                continue
            if route_receipt.terminal_outcome == "quarantined_no_growth":
                observed_origin_source_ref = None
                if compiled.n4_recursive_source_ref is not None:
                    selected_origin = ArtifactRef.model_validate(
                        compiled.n4_recursive_source_ref.model_dump(mode="json")
                    )
                    if selected_origin.kind == "runtime.quality.n4_candidate_scenario_source":
                        observed_origin_source_ref = selected_origin
                    elif selected_origin.kind != "runtime.generation_source_handoff":
                        raise ValueError("acquisition_history_origin_source_kind_unsupported")
                    elif compiled.generic_cycle_simulation_handoff is None:
                        # The compiled handoff can wrap the ordinary root's
                        # selected V5 candidate. The root leaf owns the ref.
                        root = next(
                            node
                            for node in recursive_run.nodes
                            if isinstance(node, RecursiveCycleNode)
                            and node.node_ref == recursive_run.root_node_ref
                            and node.design_problem_ref == compiled.design_problem_ref
                        )
                        root_cycle = root.cycle_run.cycles[-1] if root.cycle_run else None
                        if root_cycle is not None:
                            origin_ref = root_cycle.simulation.candidate_simulation_n4_source_ref
                            input_ref = root_cycle.simulation.candidate_simulation_n5_input_ref
                            if (origin_ref is None) != (input_ref is None):
                                raise ValueError("acquisition_history_root_origin_incomplete")
                            if origin_ref is not None and input_ref is not None:
                                root_input, root_source = _resolve_n5_v5_source(
                                    input_ref,
                                    expected_run_id=source_run_id,
                                    expected_job_id=source_job_id,
                                    expected_tenant_id=tenant_id,
                                    expected_cell_id=cell_id,
                                )
                                if (
                                    artifact_ref_identity_key(root_input.n4_source_ref)
                                    != artifact_ref_identity_key(origin_ref)
                                    or root_source.candidate.candidate_id
                                    != root_cycle.selected_candidate_ref
                                    or root_source.candidate.atom.content_hash
                                    != root_cycle.selected_candidate_content_hash
                                ):
                                    raise ValueError("acquisition_history_root_origin_mismatch")
                                observed_origin_source_ref = origin_ref
                history_entries.append(
                    RunCandidateSimulationAcquisitionHistoryEntry(
                        route_receipt_ref=route_receipt_ref,
                        route_id=route_receipt.route_id,
                        action_generation=route_receipt.action_generation,
                        terminal_outcome="quarantined_no_growth",
                        origin_source_ref=observed_origin_source_ref,
                        schema_version=(
                            "policyos.runtime.run_candidate_simulation_acquisition_history.v2"
                        ),
                        reentry_receipt_schema_version=None,
                        continuation_join_status="not_applicable",
                        origin_source_binding_status=(
                            "observed_only"
                            if observed_origin_source_ref is not None
                            else "not_supplied"
                        ),
                    )
                )
                continue
            if route_receipt.reentry_receipt_ref is None:
                raise ValueError("acquisition_reentry_ref_missing")
            witness = (
                verified_source.terminal.selected_evaluation_witness_ref
                if verified_source is not None and verified_source.terminal is not None
                else None
            )
            reentry_receipt_ref = _selected_ref(
                route_receipt.reentry_receipt_ref,
                kind="runtime_quality.acquisition_overlay_reentry_receipt",
                profile=(
                    witness.manifest_profile_sha256
                    if witness is not None
                    and witness.kind == "runtime_quality.acquisition_overlay_reentry_receipt"
                    and str(witness.artifact_id) == route_receipt.reentry_receipt_ref
                    else None
                ),
            )
            reentry_payload, _reentry_bytes, reentry_report, reentry_receipt_ref = (
                _read_authority_payload(
                    reentry_receipt_ref,
                    expected_kind="runtime_quality.acquisition_overlay_reentry_receipt",
                    expected_schema="polisyos.runtime.AcquisitionOverlayReentryReceipt",
                    expected_version=("1.0", "2.0"),
                    expected_job_id=route_receipt.source_job_id,
                )
            )
            reentry_receipt = AcquisitionOverlayReentryReceipt.model_validate(reentry_payload)
            if (
                reentry_receipt.design_problem_ref != compiled.design_problem_ref
                or reentry_receipt.new_cycle.design_problem_ref
                != reentry_receipt.design_problem_ref
                or reentry_receipt.new_cycle.cycle_index != reentry_receipt.source_cycle_index + 1
            ):
                raise ValueError("acquisition_reentry_route_binding_mismatch")

            if verified_source is not None:
                source_run = verified_source.source_generation_run
                selected_source_cycle = verified_source.source_cycle
                if source_run is None or selected_source_cycle is None:
                    raise ValueError("acquisition_reentry_verified_source_missing")
                source_runs = (source_run,)
            else:
                selected_source_cycle = None
                source_runs = tuple(
                    node.cycle_run
                    for node in recursive_run.nodes
                    if isinstance(node, RecursiveCycleNode)
                    and node.cycle_run is not None
                    and node.design_problem_ref == reentry_receipt.design_problem_ref
                    and any(
                        cycle.cycle_index == reentry_receipt.source_cycle_index
                        for cycle in node.cycle_run.cycles
                    )
                )
            source_cycles = tuple(
                cycle
                for run in source_runs
                for cycle in run.cycles
                if cycle.cycle_index == reentry_receipt.source_cycle_index
            )
            if (
                len(source_cycles) != 1
                or source_cycles[0].selected_candidate_ref != reentry_receipt.source_candidate_ref
                or source_cycles[0].simulation.candidate_id != reentry_receipt.source_candidate_ref
            ):
                raise ValueError("acquisition_reentry_source_candidate_binding_mismatch")
            source_cycle = source_cycles[0]
            if selected_source_cycle is not None and source_cycle != selected_source_cycle:
                raise ValueError("acquisition_reentry_verified_source_cycle_mismatch")
            if len(source_runs) != 1:
                raise ValueError("acquisition_reentry_source_run_ambiguous")
            source_run = source_runs[0]
            if reentry_receipt.schema_version.endswith(".v3"):
                validate_acquisition_overlay_continuation(source_run, reentry_receipt)
            if (
                route_receipt.schema_version == "AcquisitionRouteLoopReceipt@1.2"
                and reentry_receipt.new_cycle.simulation.status == "simulation_blocked"
                and reentry_receipt.new_cycle.simulation.diagnostics.get("port") == "N6"
            ):
                history_entries.append(
                    _native_generic_blocked_acquisition_history_entry(
                        store=store,
                        control_service=control_service,
                        head=_head,
                        route_receipt_ref=route_receipt_ref,
                        route_receipt=route_receipt,
                        reentry_receipt_ref=reentry_receipt_ref,
                        reentry_event_id=reentry_report.durable_event_id,
                        reentry_receipt=reentry_receipt,
                        compiled_ref=compiled_ref,
                    )
                )
                continue
            deferred = (
                verified_source is not None
                and verified_source.terminal is not None
                and reentry_receipt.schema_version.endswith(".v3")
                and candidate_source_first_n5_deferred(reentry_receipt.new_cycle)
            )
            if not deferred and (
                _acquisition_reentry_source_family(reentry_receipt.new_cycle.simulation)
                == "generic"
            ):
                history_entries.append(
                    _native_generic_acquisition_history_entry(
                        store=store,
                        control_service=control_service,
                        event_log=event_log,
                        head=_head,
                        route_receipt_ref=route_receipt_ref,
                        route_receipt=route_receipt,
                        reentry_receipt_ref=reentry_receipt_ref,
                        reentry_receipt=reentry_receipt,
                        source_generation_run=source_run,
                        compiled_ref=compiled_ref,
                        tenant_id=tenant_id,
                        cell_id=cell_id,
                    )
                )
                continue
            old_source_ref = source_cycle.simulation.candidate_simulation_n4_source_ref
            old_input_ref = source_cycle.simulation.candidate_simulation_n5_input_ref
            old_source = None
            old_input = None
            if (old_source_ref is None) != (old_input_ref is None):
                raise ValueError("acquisition_reentry_old_candidate_source_incomplete")
            if old_source_ref is not None and old_input_ref is not None:
                old_evaluation_job_id = (
                    verified_source.source_evaluation_job_id
                    if verified_source is not None
                    else source_job_id
                )
                if not old_evaluation_job_id:
                    raise ValueError("acquisition_reentry_old_evaluation_job_missing")
                old_input, old_source = _resolve_n5_v5_source(
                    ArtifactRef.model_validate(old_input_ref.model_dump(mode="json")),
                    expected_run_id=source_run_id,
                    expected_job_id=old_evaluation_job_id,
                    expected_tenant_id=tenant_id,
                    expected_cell_id=cell_id,
                )
                old_source_ref = ArtifactRef.model_validate(old_source_ref.model_dump(mode="json"))
                if (
                    artifact_ref_identity_key(old_input.n4_source_ref)
                    != artifact_ref_identity_key(old_source_ref)
                    or old_input.original_candidate_id != reentry_receipt.source_candidate_ref
                    or old_source.candidate.candidate_id != reentry_receipt.source_candidate_ref
                ):
                    raise ValueError("acquisition_reentry_old_candidate_source_mismatch")

            new_simulation = reentry_receipt.new_cycle.simulation
            if deferred:
                # This occurrence has an owned N4 source but no N5 input. Reopen
                # its exact selection and the prior execution independently.
                from polisyos.runtime.quality.acquisition_evaluation_history import (
                    verify_deferred_acquisition_history,
                )

                terminal = verified_source.terminal
                selected_ref = _candidate_simulation_selected_n4_source_ref(new_simulation)
                if (
                    selected_ref is None
                    or old_source is None
                    or old_source_ref is None
                    or terminal.evaluation_decision_ref is None
                    or terminal.selected_basis_ref is None
                    or witness is None
                    or artifact_ref_identity_key(reentry_receipt_ref)
                    != artifact_ref_identity_key(witness)
                ):
                    raise ValueError("acquisition_deferred_source_missing")
                verify_deferred_acquisition_history(
                    artifact_store=store,
                    event_log=event_log,
                    control_store=control_store,
                    head=_head,
                    terminal=terminal,
                    source_cycle=source_cycle,
                    reentry=reentry_receipt,
                    design_problem_ref=compiled.design_problem_ref,
                )
                repository = GenerationSourceRepository(store)
                deferred_source = repository.load_candidate_scenario_source_v3(
                    selected_ref,
                    expected_run_id=terminal.run_id,
                    expected_job_id=terminal.job_id,
                    expected_tenant_id=terminal.tenant_id,
                    expected_cell_id=terminal.cell_id,
                )
                if (
                    old_source.candidate_occurrence_hash
                    != source_cycle.selected_candidate_content_hash
                    or deferred_source.candidate_occurrence_hash
                    != reentry_receipt.new_cycle.selected_candidate_content_hash
                    or deferred_source.cycle_problem_ref
                    != _cycle_basis_ref(reentry_receipt.new_cycle)
                    or deferred_source.candidate.candidate_id != new_simulation.candidate_id
                    or deferred_source.origin_source_ref is None
                ):
                    raise ValueError("acquisition_deferred_occurrence_mismatch")
                expected_root = _verified_same_candidate_origin(
                    old_source, old_source_ref, deferred_source
                )
                history_entries.append(
                    RunCandidateBlockedAcquisitionHistoryEntryV1(
                        schema_version="policyos.runtime.run_candidate_blocked_acquisition_history.v1",
                        source_job_id=terminal.source_job_id,
                        action_job_id=terminal.job_id,
                        candidate_id=new_simulation.candidate_id,
                        route_id=terminal.route_id,
                        action_generation=terminal.action_generation,
                        route_receipt_ref=route_receipt_ref,
                        reentry_receipt_ref=reentry_receipt_ref,
                        evaluation_decision_ref=terminal.evaluation_decision_ref,
                        selected_basis_ref=terminal.selected_basis_ref,
                        previous_n4_source_ref=old_source_ref,
                        new_candidate_source_ref=selected_ref,
                        origin_source_ref=deferred_source.origin_source_ref,
                        expected_origin_source_ref=expected_root,
                        source_cycle_index=source_cycle.cycle_index,
                        continued_cycle_index=reentry_receipt.new_cycle.cycle_index,
                        blocker_code="budget_exhausted_for_next_level",
                    )
                )
                continue
            if (
                new_simulation.candidate_simulation_n4_source_ref is None
                or new_simulation.candidate_simulation_n5_input_ref is None
            ):
                return (), "acquisition_reentry_source_not_established", current_projection
            new_input_ref = ArtifactRef.model_validate(
                new_simulation.candidate_simulation_n5_input_ref.model_dump(mode="json")
            )
            new_input, new_source = _resolve_n5_v5_source(
                new_input_ref,
                expected_run_id=route_receipt.run_id,
                expected_job_id=route_receipt.job_id,
                expected_tenant_id=route_receipt.tenant_id,
                expected_cell_id=route_receipt.cell_id,
            )
            new_source_ref = ArtifactRef.model_validate(
                new_simulation.candidate_simulation_n4_source_ref.model_dump(mode="json")
            )
            if (
                artifact_ref_identity_key(new_input.n4_source_ref)
                != artifact_ref_identity_key(new_source_ref)
                or new_input.original_candidate_id
                != reentry_receipt.new_cycle.selected_candidate_ref
                or new_source.candidate.candidate_id
                != reentry_receipt.new_cycle.selected_candidate_ref
            ):
                raise ValueError("acquisition_reentry_new_candidate_source_mismatch")

            # Candidate IDs are truncated semantic digests. Reconcile the full
            # identity and immutable occurrence lineage when both IDs match.
            same_candidate = (
                reentry_receipt.source_candidate_ref
                == reentry_receipt.new_cycle.selected_candidate_ref
            )
            expected_origin_source_ref = None
            model_revision_projection = None
            acquired_outcome_revision_projection = None
            first_acquired_evaluation = None
            if same_candidate:
                if old_source is None or old_source_ref is None:
                    raise ValueError("acquisition_reentry_same_candidate_source_missing")
                expected_origin_source_ref = _verified_same_candidate_origin(
                    old_source, old_source_ref, new_source
                )
                selected_target_hashes = _selected_target_baseline_hashes(old_input, new_input)
                if (
                    old_input is None
                    or old_input.profile.profile_selection_ref
                    != new_input.profile.profile_selection_ref
                    or old_source.profile_selection_ref != old_input.profile.profile_selection_ref
                    or new_source.profile_selection_ref != new_input.profile.profile_selection_ref
                ):
                    raise ValueError(
                        "acquisition_reentry_same_candidate_profile_selection_mismatch"
                    )
                if (
                    verified_source is not None
                    and selected_target_hashes is not None
                    and selected_target_hashes[0] == selected_target_hashes[1]
                ):
                    from polisyos.runtime.quality.acquisition_evaluation_history import (
                        verify_first_acquired_evaluation_history,
                    )

                    first_acquired_evaluation = verify_first_acquired_evaluation_history(
                        control_service=control_service,
                        head=_head,
                        verified=verified_source,
                        reentry=reentry_receipt,
                    )
                if first_acquired_evaluation is None and (
                    selected_target_hashes is None
                    or selected_target_hashes[0] == selected_target_hashes[1]
                ):
                    terminal = verified_source.terminal if verified_source is not None else None
                    continued = reentry_receipt.continued_generation_run
                    if (
                        selected_target_hashes is None
                        or terminal is None
                        or continued is None
                        or not reentry_receipt.schema_version.endswith(".v3")
                    ):
                        raise ValueError("acquisition_reentry_selected_target_input_not_changed")
                    from polisyos.runtime.quality.acquisition_model_transition import (
                        resolve_acquired_outcome_revision,
                        resolve_candidate_model_revision,
                    )

                    revision_inputs = {
                        "artifact_store": store,
                        "event_log": event_log,
                        "control_store": control_store,
                        "tenant_id": tenant_id,
                        "cell_id": cell_id,
                        "run_id": source_run_id,
                        "design_problem_ref": reentry_receipt.design_problem_ref,
                        "action_job_id": terminal.job_id,
                        "action_generation": terminal.action_generation,
                        "route_id": terminal.route_id,
                        "decision_ref": terminal.evaluation_decision_ref,
                        "selected_basis_ref": terminal.selected_basis_ref,
                        "previous_run": source_run,
                        "previous_cycle": source_cycle,
                        "selected_run": continued,
                        "selected_cycle": reentry_receipt.new_cycle,
                    }
                    try:
                        revision = resolve_candidate_model_revision(**revision_inputs)
                    except ValueError as model_error:
                        try:
                            outcome_revision = resolve_acquired_outcome_revision(**revision_inputs)
                        except ValueError as outcome_error:
                            raise ValueError(
                                "acquisition_reentry_selected_basis_revision_not_established"
                            ) from ExceptionGroup(
                                "selected_basis_revision_refusals", [model_error, outcome_error]
                            )
                        acquired_outcome_revision_projection = (
                            RunCandidateSimulationAcquiredOutcomeRevision(
                                evaluation_decision_ref=terminal.evaluation_decision_ref,
                                **{
                                    name: getattr(outcome_revision, name)
                                    for name in (
                                        "previous_input_ref",
                                        "selected_input_ref",
                                        "previous_declaration_ref",
                                        "selected_declaration_ref",
                                        "previous_ncm_ref",
                                        "selected_ncm_ref",
                                        "previous_basis_ref",
                                        "selected_basis_ref",
                                        "admitted_source_ref",
                                        "outcome_world_slot",
                                    )
                                },
                            )
                        )
                    else:
                        model_revision_projection = RunCandidateSimulationModelRevision(
                            evaluation_decision_ref=terminal.evaluation_decision_ref,
                            previous_input_ref=revision.previous_input_ref,
                            selected_input_ref=revision.selected_input_ref,
                            previous_declaration_ref=revision.previous_declaration_ref,
                            selected_declaration_ref=revision.selected_declaration_ref,
                            previous_ncm_ref=revision.previous_ncm_ref,
                            selected_ncm_ref=revision.selected_ncm_ref,
                            previous_basis_ref=revision.previous_basis_ref,
                            selected_basis_ref=revision.selected_basis_ref,
                        )

            continuation_projection = None
            selected_n5_observation = None
            if reentry_receipt.schema_version.endswith(".v3"):
                continued = reentry_receipt.continued_generation_run
                if continued is None:
                    raise ValueError("acquisition_reentry_continuation_missing")
                if old_input is None:
                    target_hashes = None
                    previous_n4_ref = None
                    previous_n5_ref = None
                    previous_profile_selection_ref = None
                    previous_profile_content_hash = None
                else:
                    target_hashes = _selected_target_baseline_hashes(old_input, new_input)
                    previous_n4_ref = ArtifactRef.model_validate(
                        old_input.n4_source_ref.model_dump(mode="json")
                    )
                    previous_n5_ref = ArtifactRef.model_validate(
                        source_cycle.simulation.candidate_simulation_n5_input_ref.model_dump(
                            mode="json"
                        )
                    )
                    previous_profile_selection_ref = old_input.profile.profile_selection_ref
                    previous_profile_content_hash = old_input.profile.content_hash
                if same_candidate and (
                    target_hashes is None
                    or (
                        target_hashes[0] == target_hashes[1]
                        and model_revision_projection is None
                        and acquired_outcome_revision_projection is None
                        and first_acquired_evaluation is None
                    )
                ):
                    raise ValueError("acquisition_reentry_selected_target_input_not_changed")
                from polisyos.core.contracts.runtime import (
                    RunCandidateSimulationAcquisitionContinuationProjection,
                    RunCandidateSimulationContinuationFronts,
                    RunCandidateSimulationCurrentOccurrence,
                )

                current_occurrences = _current_candidate_summaries(continued.candidate_summaries)
                source_currentness = reentry_receipt.source_run_currentness
                continuation_currentness = reentry_receipt.continuation_currentness
                continuation_projection = RunCandidateSimulationAcquisitionContinuationProjection(
                    source_generation_run_content_hash=(
                        reentry_receipt.source_generation_run_content_hash
                    ),
                    continued_generation_run_content_hash=(
                        reentry_receipt.continued_generation_run_content_hash
                    ),
                    source_cycle_index=reentry_receipt.source_cycle_index,
                    continued_cycle_index=reentry_receipt.new_cycle.cycle_index,
                    previous_n4_source_ref=previous_n4_ref,
                    previous_n5_input_ref=previous_n5_ref,
                    selected_n4_source_ref=new_source_ref,
                    selected_n5_input_ref=new_input_ref,
                    previous_profile_selection_ref=previous_profile_selection_ref,
                    previous_profile_content_hash=previous_profile_content_hash,
                    selected_profile_selection_ref=new_input.profile.profile_selection_ref,
                    selected_profile_content_hash=new_input.profile.content_hash,
                    selected_target_world_slot=new_input.materialization.target_world_slot,
                    previous_selected_target_baseline_hash=(
                        target_hashes[0] if target_hashes is not None else None
                    ),
                    selected_target_baseline_hash=(
                        target_hashes[1] if target_hashes is not None else None
                    ),
                    model_revision=model_revision_projection,
                    acquired_outcome_revision=acquired_outcome_revision_projection,
                    first_acquired_evaluation=first_acquired_evaluation,
                    selected_simulation_status=new_simulation.status,
                    selected_simulation_authority_blockers=new_simulation.authority_blockers,
                    source_currentness_status=(
                        source_currentness.status
                        if source_currentness is not None
                        else "not_established"
                    ),
                    source_currentness_reason=(
                        source_currentness.reason_code
                        if source_currentness is not None
                        else "currentness_observation_unavailable"
                    ),
                    continuation_currentness_status=(
                        continuation_currentness.status
                        if continuation_currentness is not None
                        else "not_established"
                    ),
                    continuation_currentness_reason=(
                        continuation_currentness.reason_code
                        if continuation_currentness is not None
                        else "currentness_observation_unavailable"
                    ),
                    n9_status=continued.promotion_port.status,
                    n9_reason=continued.promotion_port.reason,
                    n9_certified_candidate_ids=continued.promotion_port.certified_candidate_ids,
                    current_candidate_occurrences=tuple(
                        RunCandidateSimulationCurrentOccurrence(
                            candidate_id=row.candidate_id,
                            cycle_index=row.cycle_index,
                            content_hash=row.content_hash,
                            source_content_hash=row.source_content_hash,
                            front=row.front,
                            certified_by_n9=row.certified_by_n9,
                        )
                        for row in current_occurrences
                    ),
                    current_fronts=RunCandidateSimulationContinuationFronts(
                        decision_candidate_ids=continued.fronts.decision.candidate_ids,
                        research_candidate_ids=continued.fronts.research.candidate_ids,
                        quarantine_candidate_ids=continued.fronts.quarantine.candidate_ids,
                        portfolio_candidate_ids=continued.fronts.portfolio.candidate_ids,
                    ),
                )
                from polisyos.runtime.quality.acquisition_evaluation import (
                    resolve_selected_acquisition_evaluation_parts,
                )

                if new_simulation.status == "joint_simulated":
                    selected_parts = resolve_selected_acquisition_evaluation_parts(
                        artifact_store=store,
                        control_store=control_store,
                        tenant_id=tenant_id,
                        cell_id=cell_id,
                        run_id=source_run_id,
                        design_problem_ref=reentry_receipt.design_problem_ref,
                        generation_run=continued,
                        source_cycle=reentry_receipt.new_cycle,
                    )
                    selected_n5_observation = _acquisition_selected_n5_observation(
                        selected=selected_parts.selected,
                        store=store,
                        tenant_id=tenant_id,
                        cell_id=cell_id,
                    )
            history_entries.append(
                RunCandidateSimulationAcquisitionHistoryEntry(
                    route_receipt_ref=route_receipt_ref,
                    reentry_receipt_ref=reentry_receipt_ref,
                    route_id=route_receipt.route_id,
                    action_generation=route_receipt.action_generation,
                    terminal_outcome="reentry_completed",
                    old_candidate_id=reentry_receipt.source_candidate_ref,
                    new_candidate_id=reentry_receipt.new_cycle.selected_candidate_ref,
                    new_candidate_source_ref=new_source_ref,
                    origin_source_ref=new_source.origin_source_ref,
                    expected_origin_source_ref=expected_origin_source_ref,
                    schema_version=(
                        "policyos.runtime.run_candidate_simulation_acquisition_history.v2"
                    ),
                    reentry_receipt_schema_version=reentry_receipt.schema_version,
                    continuation_join_status=(
                        "v3_occurrence_joined"
                        if reentry_receipt.schema_version
                        == "policyos.runtime.acquisition_overlay_reentry.v3"
                        else "legacy_occurrence_unbound"
                    ),
                    origin_source_binding_status=(
                        "verified_same_candidate_root"
                        if same_candidate
                        else (
                            "observed_only"
                            if new_source.origin_source_ref is not None
                            else "not_supplied"
                        )
                    ),
                    continuation=continuation_projection,
                    selected_n5_observation=selected_n5_observation,
                    evaluation_provenance=(
                        "new_execution" if selected_n5_observation is not None else None
                    ),
                )
            )
        if frontier_snapshots:
            reopened_heads = list_heads(
                tenant_id=tenant_id,
                cell_id=cell_id,
                run_id=source_run_id,
                source_job_id=source_job_id,
            )
            if tuple(reopened_heads) != tuple(heads):
                raise ValueError("candidate_history_action_head_set_changed_during_read")
            reopened_current = _candidate_source_current_projection(
                control_service=control_service,
                control_store=control_store,
                store=store,
                event_log=event_log,
                source_run_id=source_run_id,
                source_job_id=source_job_id,
                compiled_ref=compiled_ref,
                compiled_content_hash=compiled.content_hash,
                tenant_id=tenant_id,
                cell_id=cell_id,
            )
            if reopened_current != route_current_projection or any(
                control_store.read_acquisition_evaluation_frontier(key) != frontier
                for key, frontier in frontier_snapshots.items()
            ):
                raise ValueError("candidate_history_frontier_changed_during_read")
        if v5_route_ids:
            if len(v5_route_ids) != 1:
                current_projection = _v5_unavailable("candidate_source_current_v5_route_ambiguous")
            else:
                (route_id,) = tuple(v5_route_ids)
                route_heads = tuple(head for head in heads if head.route_id == route_id)
                if not route_heads:
                    current_projection = _v5_unavailable(
                        "candidate_source_current_v5_latest_head_not_observed"
                    )
                else:
                    latest_head = max(
                        route_heads,
                        key=lambda head: (head.action_generation, head.head_generation),
                    )
                    latest_key = _v5_head_key(latest_head)
                    current_projection = v5_current_by_head.get(latest_key) or _v5_unavailable(
                        v5_refusal_by_head.get(
                            latest_key,
                            "candidate_source_current_v5_latest_terminal_not_established",
                        )
                    )
            if current_projection.status != "resolved":
                terminal_projection_unavailable = True
        return (
            tuple(history_entries),
            "acquisition_action_history_terminal_projection_unavailable"
            if terminal_projection_unavailable
            else None,
            current_projection,
        )
    except CanonicalProfileRefusalError:
        raise
    except Exception:
        if v5_route_ids:
            raise
        if current_projection is not None and current_projection.status == "resolved":
            current_projection = RunCandidateSourceCurrentProjection(
                status="not_established",
                issues=("candidate_source_current_history_reconciliation_failed",),
            )
        return (), "acquisition_action_history_integrity_not_established", current_projection


def _n5_interaction_evidence_projection(result: object | None) -> dict[str, Any] | None:
    """Project exact validated paired-scope samples into the run readback DTO."""

    if result is None:
        return None
    from polisyos.core.contracts.runtime import (
        RunN5InteractionEvidence,
    )
    from polisyos.runtime.quality.joint_simulation_horizon import (
        JOINT_SIMULATION_HORIZON_NUMERIC_TOLERANCE_SCHEMA_VERSION,
        JOINT_SIMULATION_HORIZON_PAIRED_INTERACTION_UNCERTAINTY_SCHEMA_VERSION,
    )

    schema_version = str(result.schema_version)
    current = schema_version in {
        JOINT_SIMULATION_HORIZON_PAIRED_INTERACTION_UNCERTAINTY_SCHEMA_VERSION,
        JOINT_SIMULATION_HORIZON_NUMERIC_TOLERANCE_SCHEMA_VERSION,
    }
    terms: list[dict[str, Any]] = []
    for term in result.interaction_terms:
        summaries: dict[int, dict[str, Any]] = {}
        if current:
            for step, summary in term.replication_sampling_by_step.items():
                values = tuple(
                    {
                        "seed": sample.seed,
                        "value": sample.effects["derived_effect"],
                    }
                    for sample in summary.samples
                )
                summaries[int(step)] = {
                    "status": summary.status,
                    "replicate_count": summary.replicate_count,
                    "seeds": summary.seeds,
                    "samples": values,
                    "mean": term.by_step[step],
                    "standard_error": summary.effects_standard_error["derived_effect"],
                }
        terms.append(
            {
                "atom_ids": term.atom_ids,
                "outcome": term.outcome,
                "by_step": term.by_step,
                "replication_sampling_by_step": summaries,
            }
        )
    residual_sampling: dict[str, dict[int, dict[str, Any]]] = {}
    if current:
        for outcome, by_step in result.higher_order_residual_sampling.items():
            projected_steps: dict[int, dict[str, Any]] = {}
            for step, summary in by_step.items():
                projected_steps[int(step)] = {
                    "status": summary.status,
                    "replicate_count": summary.replicate_count,
                    "seeds": summary.seeds,
                    "samples": tuple(
                        {
                            "seed": sample.seed,
                            "value": sample.effects["derived_effect"],
                        }
                        for sample in summary.samples
                    ),
                    "mean": result.higher_order_residuals[outcome][step],
                    "standard_error": summary.effects_standard_error["derived_effect"],
                }
            residual_sampling[outcome] = projected_steps
    if current:
        feedback = result.feedback_classification
        numeric = (
            "unsupported"
            if schema_version
            == JOINT_SIMULATION_HORIZON_PAIRED_INTERACTION_UNCERTAINTY_SCHEMA_VERSION
            else feedback.numeric_interaction
        )
        basis = feedback.numeric_interaction_basis
        sampling_status = feedback.interaction_sampling_status
    else:
        # A v1-v3 numeric label was not bound to complete paired interaction
        # summaries. Preserve its means for history, but never its old authority.
        numeric = "unsupported"
        basis = "not_established"
        sampling_status = "not_established"
    projection = RunN5InteractionEvidence(
        schema_version=schema_version,
        numeric_interaction=numeric,
        numeric_interaction_basis=basis,
        interaction_sampling_status=sampling_status,
        interaction_terms=tuple(terms),
        higher_order_residuals=result.higher_order_residuals,
        higher_order_residual_sampling=residual_sampling,
        checked_interaction_orders=result.feedback_classification.checked_interaction_orders,
    )
    return projection.model_dump(mode="json")


def _n5_interaction_scope_fields(result: object | None) -> dict[str, tuple[int, ...]]:
    """Project the selected result's horizon and replicate axes into its parent DTO."""

    if result is None:
        return {}
    from polisyos.runtime.quality.joint_simulation_horizon import (
        JOINT_SIMULATION_HORIZON_NUMERIC_TOLERANCE_SCHEMA_VERSION,
        JOINT_SIMULATION_HORIZON_PAIRED_INTERACTION_UNCERTAINTY_SCHEMA_VERSION,
    )

    if str(result.schema_version) not in {
        JOINT_SIMULATION_HORIZON_PAIRED_INTERACTION_UNCERTAINTY_SCHEMA_VERSION,
        JOINT_SIMULATION_HORIZON_NUMERIC_TOLERANCE_SCHEMA_VERSION,
    }:
        return {}
    return {
        "executed_steps": tuple(result.horizon.steps()),
        "replication_seeds": tuple(result.diagnostics.get("replication_seeds", ())),
    }


def _is_n5_interaction_scope_validation_error(error: ValidationError) -> bool:
    """Recognize a failed current-scope binding without conflating it with absence."""

    return any("run_n5_interaction_scope_" in str(item.get("msg", "")) for item in error.errors())


def _n8_interaction_qualification_fields(
    value_port: object | None,
    *,
    include_status: bool = True,
    n5_result: object | None = None,
) -> dict[str, Any]:
    """Expose the interaction qualifier N8 actually consumed."""

    if value_port is None:
        return {}
    projected = {
        "n8_numeric_interaction": getattr(value_port, "numeric_interaction", None),
        "n8_numeric_interaction_basis": getattr(value_port, "numeric_interaction_basis", None),
        "n8_interaction_sampling_status": getattr(value_port, "interaction_sampling_status", None),
    }
    if (
        n5_result is not None
        and str(n5_result.schema_version) == "policyos.runtime.joint_simulation_horizon.v4"
        and projected["n8_numeric_interaction"] is not None
    ):
        # Preserve the signed historical N8 record, but never project its old
        # universal-cutoff classification as newly qualified arithmetic.
        projected["n8_numeric_interaction"] = "unsupported"
    if include_status:
        projected.update(
            {
                "n8_status": getattr(value_port, "status", None),
                "n8_authority_blockers": _n5_interaction_projection_blockers(
                    n5_result, tuple(getattr(value_port, "authority_blockers", ()))
                ),
            }
        )
    return projected


def _n5_interaction_projection_blockers(
    result: object | None, blockers: tuple[str, ...]
) -> tuple[str, ...]:
    """Keep historical means/samples while withholding the retired v4 numeric label."""
    if (
        result is not None
        and str(result.schema_version) == "policyos.runtime.joint_simulation_horizon.v4"
    ):
        return tuple(dict.fromkeys((*blockers, "interaction_numeric_classification_unsupported")))
    return blockers


@dataclass(frozen=True)
class _ConfiguredV4Lineage:
    """Historical proposal binding only. V4 has no declared-model numerical view."""

    execution: CandidateSimulationExecutionV4
    input_record: CandidateSimulationN5InputV4
    source: N4CandidateScenarioSourceRecordV1


def _configured_n5_selected_read(
    *,
    execution_ref: ArtifactRef,
    core_run_id: str,
    core_status: str | None,
    control_job_id: str | None,
    tenant_id: str | None,
    cell_id: str | None,
    root_artifacts: tuple[Any, ...],
    store: Any,
    control_service: Any | None,
    compiled_root: ArtifactRef | None = None,
) -> tuple[
    _CandidateSimulationV5NumericalRead | _ConfiguredV4Lineage,
    RunCandidateSimulationN5ResultBody | None,
]:
    """Reopen exact selected outputs and the immutable job creation scope."""
    from polisyos.runtime.http.services.control_plane_store import (
        _control_job_execution_scope_from_event,
    )
    from polisyos.runtime.quality.generation_source import GenerationSourceRepository

    if not control_job_id or not tenant_id or not cell_id or control_service is None:
        raise ValueError("candidate_n5_public_owner_not_established")
    event = control_service._control_store.get_job_created_event_payload(control_job_id)
    event_scope = _control_job_execution_scope_from_event(event)
    control_run_id = event.get("run_id")
    if (
        event.get("job_id") != control_job_id
        or not isinstance(control_run_id, str)
        or not control_run_id
        or event_scope.status != "established"
        or (event_scope.tenant_id, event_scope.cell_id) != (tenant_id, cell_id)
    ):
        raise ValueError("candidate_n5_public_job_scope_mismatch")
    terminal_state = {"ok": "completed", "error": "failed"}.get(core_status)
    if terminal_state is None:
        raise ValueError("candidate_n5_public_core_terminal_state_missing")
    # Select this immutable attempt, even after a later attempt or basis change.
    control_service._control_store._get_job_terminal_source_event_for_core_run(
        job_id=control_job_id,
        control_run_id=control_run_id,
        core_run_id=core_run_id,
        expected_state=terminal_state,
    )
    expected = {
        "expected_run_id": control_run_id,
        "expected_job_id": control_job_id,
        "expected_tenant_id": tenant_id,
        "expected_cell_id": cell_id,
    }
    repository = GenerationSourceRepository(store)
    schema = read_core_manifest_profile(store, execution_ref)[0].artifact_schema
    resolved: _CandidateSimulationV5NumericalRead | _ConfiguredV4Lineage
    if (
        core_status == "ok"
        and schema is not None
        and schema.name == "policyos.runtime.candidate_simulation.execution.v4"
    ):
        from polisyos.runtime.quality.candidate_simulation import (
            CandidateSimulationExecutionV4,
            CandidateSimulationN5InputV4,
        )

        # Dispatch by the selected manifest, never by falling back from V5.
        legacy = repository.resolve_candidate_simulation_v4(ref=execution_ref, **expected)
        if type(legacy) is not CandidateSimulationExecutionV4:
            raise ValueError("candidate_n5_public_execution_required")
        original = repository.resolve_candidate_simulation_v4(ref=legacy.n5_input_ref, **expected)
        if type(original) is not CandidateSimulationN5InputV4:
            raise ValueError("candidate_n5_public_input_required")
        source = repository.load_candidate_scenario_source_v1(legacy.n4_source_ref, **expected)
        resolved = _ConfiguredV4Lineage(legacy, original, source)
    else:
        resolved = repository._read_candidate_simulation_v5_numerical_output(
            ref=execution_ref, **expected
        )
    execution = resolved.execution
    required_roots = (
        execution_ref,
        execution.n5_input_ref,
        execution.n4_source_ref,
        execution.n5_result_ref,
    )
    if any(ref.manifest_profile_sha256 is None for ref in required_roots):
        raise ValueError("candidate_n5_public_selected_view_missing")
    if isinstance(resolved, _ConfiguredV4Lineage):
        # The V4 writer only promoted the compiled run. Its selected cycle
        # names the execution, whose input/source/result were verified above.
        # This establishes history only, never independent Core membership
        # for those four artifacts or a public numerical body.
        if (
            compiled_root is None
            or compiled_root.kind != "runtime.compiled_recursive_generation_cycle"
            or compiled_root.manifest_profile_sha256 is None
            or compiled_root not in root_artifacts
        ):
            raise ValueError("candidate_n5_public_compiled_output_not_established")
        return resolved, None
    if not all(ref in root_artifacts for ref in required_roots):
        raise ValueError("candidate_n5_public_selected_outputs_not_established")
    body = build_candidate_n5_result_body(
        store=store,
        ref=execution.n5_result_ref,
        result=resolved.result,
        source=resolved.source,
        execution=execution,
        tenant_id=tenant_id,
        cell_id=cell_id,
        authority_purpose="candidate_scenario_n5_only",
    )
    return resolved, body


def _failed_candidate_n5_cycle_index_from_bound_progress(
    *,
    execution: Any,
    execution_ref: ArtifactRef,
    core_run_id: str,
    failed_stage: Literal["value_projection", "revision"] | None,
    control_service: Any | None,
) -> int | None:
    """Read a diagnostic cycle index from the exact failed-attempt outbox only."""
    if control_service is None or failed_stage is None:
        return None
    try:
        from polisyos.runtime.http.services.control_plane_store import (
            _control_job_execution_scope_from_event,
            _control_job_outbox_identity_envelope,
            _job_event_topic,
            _json_values_equal_strict,
        )

        control_store = control_service._control_store
        job = control_store.get_job(execution.job_id)
        if (
            job is None
            or job.job_id != execution.job_id
            or job.run_id != execution.run_id
            or job.state != "failed"
            or type(job.attempt) is not int
            or job.attempt < 1
        ):
            return None
        created_event = control_store.get_job_created_event_payload(job.job_id)
        event_scope = _control_job_execution_scope_from_event(created_event)
        if (
            created_event.get("job_id") != job.job_id
            or created_event.get("run_id") != job.run_id
            or event_scope.status != "established"
            or (event_scope.tenant_id, event_scope.cell_id)
            != (execution.tenant_id, execution.cell_id)
        ):
            return None
        terminal = control_store._get_job_terminal_source_event_for_core_run(
            job_id=job.job_id,
            control_run_id=job.run_id,
            core_run_id=core_run_id,
            expected_state="failed",
        )
        if (
            terminal.job_id != job.job_id
            or terminal.event_type != "job_failed"
            or terminal.payload.get("state") != "failed"
            or type(terminal.payload.get("attempt")) is not int
            or terminal.payload.get("attempt") != job.attempt
        ):
            return None
        failure_outbox = control_store._get_outbox_event_by_key(
            topic=_job_event_topic("job_failed"),
            event_key=f"{job.job_id}:job_failed:attempt:{job.attempt}",
        ) or control_store._get_outbox_event_by_key(
            topic=_job_event_topic("job_failed"),
            event_key=f"{job.job_id}:job_failed",
        )
        expected_outbox_payload = {
            **_control_job_outbox_identity_envelope(job),
            **terminal.payload,
            "progress": job.progress,
        }
        if (
            failure_outbox is None
            or (failure_outbox.job_id, failure_outbox.run_id) != (job.job_id, job.run_id)
            or not _json_values_equal_strict(failure_outbox.payload, expected_outbox_payload)
        ):
            return None

        progress = job.progress
        partial = progress.get("partial_candidate_simulation")
        failure = progress.get("failure")
        cycle_index = partial.get("cycle_index") if isinstance(partial, dict) else None
        if (
            progress.get("state") != "failed"
            or progress.get("runtime_state") != "candidate_only"
            or progress.get("authority_result") != "candidate_only"
            or progress.get("run_id") != job.run_id
            or progress.get("job_id") != job.job_id
            or type(progress.get("attempt")) is not int
            or progress.get("attempt") != job.attempt
            or progress.get("core_run_id") != core_run_id
            or progress.get("core_terminal_status") != "error"
            or progress.get("phase") != f"generation_cycle_{failed_stage}"
            or not isinstance(partial, dict)
            or partial.get("artifact_status") != "resolved"
            or partial.get("authority_purpose") != "candidate_scenario_n5_only"
            or partial.get("candidate_id") != execution.original_candidate_id
            or partial.get("candidate_hash") != execution.original_candidate_hash
            or partial.get("problem_ref") != execution.problem_ref
            or partial.get("world_model_record_hash") != execution.world_model_record_hash
            or partial.get("completed_stage") != "n5_simulation"
            or partial.get("failed_stage") != failed_stage
            or partial.get("cycle_completed") is not False
            or partial.get("publication_authority") is not False
            or type(cycle_index) is not int
            or cycle_index < 0
            or not isinstance(failure, dict)
            or failure.get("layer") != "generation_cycle"
            or failure.get("phase") != failed_stage
            or failure.get("run_id") != job.run_id
            or failure.get("job_id") != job.job_id
            or type(failure.get("attempt")) is not int
            or failure.get("attempt") != job.attempt
        ):
            return None

        selected_refs = {
            "n5_input_ref": execution.n5_input_ref,
            "execution_ref": execution_ref,
            "n4_source_ref": execution.n4_source_ref,
            "context_job_ref": execution.context_job_ref,
            "simulation_result_ref": execution.n5_result_ref,
        }
        for field, expected_ref in selected_refs.items():
            if expected_ref.manifest_profile_sha256 is None:
                return None
            if ArtifactRef.model_validate(partial.get(field)) != expected_ref:
                return None
        return cycle_index
    except Exception:
        # This optional diagnostic cannot suppress independently reopened N5 numbers.
        return None


def _failed_candidate_stage_from_terminal(
    *,
    run_id: str,
    control_job_id: str,
    tenant_id: str | None,
    cell_id: str | None,
    required_roots: tuple[ArtifactRef, ...],
    store: Any,
    control_service: Any,
) -> Literal["value_projection", "revision"] | None:
    """Read the stage only from the selected, scope-bound terminal manifest."""
    from polisyos.runtime.http.services.adapters.core_run import load_terminal_core_run_source

    try:
        terminal = load_terminal_core_run_source(
            store=store, core_runs_root=control_service._core_runs_root, run_id=run_id
        )
        manifest = terminal.manifest
        if (
            not tenant_id
            or not cell_id
            or terminal.run_id != run_id
            or (terminal.tenant_id, terminal.cell_id) != (tenant_id, cell_id)
            or manifest.run_id != run_id
            or manifest.control_job_id != control_job_id
            or (manifest.tenant_id, manifest.cell_id) != (tenant_id, cell_id)
            or manifest.status != "error"
            or any(
                sum(
                    artifact_ref_identity_key(output) == artifact_ref_identity_key(ref)
                    for output in manifest.outputs
                )
                != 1
                for ref in required_roots
            )
            or len(manifest.errors) != 1
        ):
            return None
        stage = manifest.errors[0].get("stage")
        return stage if stage in ("value_projection", "revision") else None
    except CanonicalProfileRefusalError:
        raise
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError) as exc:
        raise_artifact_read_access_error(exc)
        return None


def _failed_candidate_n5_projection(
    *,
    run_id: str,
    control_job_id: str | None,
    tenant_id: str | None,
    cell_id: str | None,
    root_artifacts: tuple[Any, ...],
    store: Any,
    control_service: Any | None,
) -> RunFailedCandidateSimulationProjection | None:
    """Expose N5 numbers without synthesizing an unfinished compiled cycle."""
    execution_refs = tuple(
        ref
        for ref in root_artifacts
        if ref.kind == "runtime.quality.candidate_simulation_execution"
    )
    if not execution_refs:
        return None
    if len(execution_refs) != 1:
        return RunFailedCandidateSimulationProjection(
            run_id=run_id,
            artifact_status="not_established",
            limitation_code="candidate_n5_output_ambiguous",
        )
    execution_ref = execution_refs[0]
    try:
        resolved, body = _configured_n5_selected_read(
            execution_ref=execution_ref,
            core_run_id=run_id,
            core_status="error",
            control_job_id=control_job_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            root_artifacts=root_artifacts,
            store=store,
            control_service=control_service,
        )
        if isinstance(resolved, _ConfiguredV4Lineage) or body is None:
            raise ValueError("candidate_n5_failed_output_requires_v5")
        execution, input_record, result = resolved.execution, resolved.input_record, resolved.result
        failed_stage = _failed_candidate_stage_from_terminal(
            run_id=run_id,
            control_job_id=execution.job_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            required_roots=(
                execution_ref,
                execution.n5_input_ref,
                execution.n4_source_ref,
                execution.n5_result_ref,
            ),
            store=store,
            control_service=control_service,
        )
        cycle_index = _failed_candidate_n5_cycle_index_from_bound_progress(
            execution=execution,
            execution_ref=execution_ref,
            core_run_id=run_id,
            failed_stage=failed_stage,
            control_service=control_service,
        )
        observation = RunCandidateSimulationN5Observation(
            node_ref="control-job://" + execution.job_id,
            design_problem_ref=execution.problem_ref,
            cycle_index=cycle_index,
            candidate_id=execution.original_candidate_id,
            atom_ids=result.atom_ids,
            selected_outcomes=result.selected_outcomes,
            status="joint_simulated",
            simulation_ref=result.receipt.payload_hash,
            authority_blockers=_n5_interaction_projection_blockers(
                result, resolved.authority_blockers
            ),
            simulation_result_ref=execution.n5_result_ref,
            n5_execution_ref=execution_ref,
            result_body_status="resolved",
            result_body=body,
            n4_source_ref=execution.n4_source_ref,
            context_job_ref=execution.context_job_ref,
            n5_input_ref=execution.n5_input_ref,
            profile_config_ref=execution.profile_config_ref,
            profile_selection_ref=input_record.profile.profile_selection_ref,
            lineage_status="resolved",
            world_model_record_content_hash=execution.world_model_record_hash,
            k_world_ref_before=execution.k_world_ref_before,
            k_world_ref_after=execution.k_world_ref_after,
            n5_interaction_evidence=_n5_interaction_evidence_projection(result),
            **_n5_interaction_scope_fields(result),
        )
        return RunFailedCandidateSimulationProjection(
            run_id=run_id,
            artifact_status="resolved",
            source_ref=execution_ref,
            source_content_hash=execution.content_hash,
            failed_stage=failed_stage,
            n5_observations=(observation,),
        )
    except CanonicalProfileRefusalError:
        raise
    except Exception as exc:
        _raise_generic_read_access_refusal(exc, code_prefix="candidate_n5_output")
        return RunFailedCandidateSimulationProjection(
            run_id=run_id,
            artifact_status="not_established",
            limitation_code="candidate_n5_output_not_established",
        )


def _candidate_simulation_projection(
    *,
    run_id: str,
    tenant_id: str | None,
    cell_id: str | None,
    control_job_id: str | None,
    root_artifacts: tuple[Any, ...],
    store: Any,
    control_service: Any | None = None,
    run_status: str | None = None,
) -> RunCandidateSimulationProjection | RunFailedCandidateSimulationProjection | None:
    """Resolve the exact Core-run output and source-bound N5 child artifacts."""
    from polisyos.runtime.http.services.control.generation_cycle import (
        COMPILED_RECURSIVE_GENERATION_CYCLE_COST_SCHEMA_VERSION,
        COMPILED_RECURSIVE_GENERATION_CYCLE_FAILED_PARTIAL_SCHEMA_VERSION,
        COMPILED_RECURSIVE_GENERATION_CYCLE_PARTIAL_SCHEMA_VERSION,
        COMPILED_RECURSIVE_GENERATION_CYCLE_SCHEMA_VERSION,
        CompiledRecursiveGenerationCycleRun,
    )
    from polisyos.runtime.quality.cycle_substrate import cycle_job_design_problem_ref
    from polisyos.runtime.quality.generation_cycle import (
        _joint_simulation_port_outcome,
        load_joint_simulation_result,
        resolve_generation_cycle_run_context_history,
    )
    from polisyos.runtime.quality.generation_source import GenerationSourceRepository
    from polisyos.runtime.quality.recursive_generation_cycle import (
        RecursiveCycleNode,
    )

    compiled_refs = tuple(
        ref
        for ref in root_artifacts
        if getattr(ref, "kind", None) == "runtime.compiled_recursive_generation_cycle"
    )
    if not compiled_refs:
        return (
            _failed_candidate_n5_projection(
                run_id=run_id,
                control_job_id=control_job_id,
                tenant_id=tenant_id,
                cell_id=cell_id,
                root_artifacts=root_artifacts,
                store=store,
                control_service=control_service,
            )
            if run_status == "error"
            else None
        )
    if len(compiled_refs) != 1:
        return _candidate_simulation_refusal(
            run_id=run_id,
            limitation_code="compiled_cycle_artifact_ambiguous",
        )
    ref = compiled_refs[0]
    if getattr(ref, "media_type", None) != "application/json":
        return _candidate_simulation_refusal(
            run_id=run_id,
            source_ref=ref,
            limitation_code="compiled_cycle_artifact_ref_invalid",
        )
    if not tenant_id or not cell_id:
        return _candidate_simulation_refusal(
            run_id=run_id,
            source_ref=ref,
            limitation_code="compiled_cycle_artifact_integrity_not_established",
        )

    owner_store = store
    if type(store) is not SelectedProfileVerificationReader:
        store = SelectedProfileVerificationReader(store)
    try:
        manifest = read_core_manifest_profile(store, ref)[0]
        selected_ref = artifact_ref_for_manifest(manifest)
        tenant_context = manifest.tenant_context
        if tenant_context is not None and (tenant_context.tenant_id, tenant_context.cell_id) != (
            tenant_id,
            cell_id,
        ):
            raise ArtifactOwnershipError("compiled generic run belongs to another tenant or cell")
        if (
            manifest.kind != "runtime.compiled_recursive_generation_cycle"
            or manifest.media_type != "application/json"
            or tenant_context is None
            or tenant_context.tenant_id != tenant_id
            or tenant_context.cell_id != cell_id
        ):
            raise ValueError("compiled_cycle_artifact_manifest_binding_invalid")
        payload_bytes = store.get_bytes(ref)
        expected_artifact_id = f"sha256:{hashlib.sha256(payload_bytes).hexdigest()}"
        if (
            str(ref.artifact_id) != expected_artifact_id
            or str(manifest.artifact_id) != expected_artifact_id
            or manifest.integrity.sha256 != expected_artifact_id.removeprefix("sha256:")
            or manifest.byte_size != len(payload_bytes)
        ):
            raise ValueError("compiled_cycle_artifact_content_hash_mismatch")
    except CanonicalProfileRefusalError as exc:
        _raise_generic_read_access_refusal(exc)
        raise
    except (OSError, RuntimeDependencyError, RuntimeError, TypeError, ValueError) as exc:
        _raise_generic_read_access_refusal(exc)
        return _candidate_simulation_refusal(
            run_id=run_id,
            source_ref=ref,
            limitation_code="compiled_cycle_artifact_integrity_not_established",
        )

    try:
        if (
            manifest.artifact_schema is None
            or manifest.artifact_schema.name
            != "polisyos.runtime.CompiledRecursiveGenerationCycleRun"
        ):
            raise ValueError("compiled_cycle_artifact_schema_binding_invalid")
        compiled_read = read_core_json_artifact(store, ref, raw_payload_bytes=payload_bytes)
        if compiled_read.selected_manifest_profile_sha256 != selected_ref.manifest_profile_sha256:
            raise ValueError("compiled_cycle_artifact_selected_manifest_changed")
        compiled = CompiledRecursiveGenerationCycleRun.model_validate(compiled_read.value)
        if (
            compiled.generic_cycle_simulation_handoff is not None
            or compiled.n4_child_profile_set_ref is not None
            or compiled.generic_n4_child_profile_status != "not_attempted"
        ):
            return None
        expected_manifest_schema_version = {
            COMPILED_RECURSIVE_GENERATION_CYCLE_SCHEMA_VERSION: "1.0",
            COMPILED_RECURSIVE_GENERATION_CYCLE_PARTIAL_SCHEMA_VERSION: "1.0",
            COMPILED_RECURSIVE_GENERATION_CYCLE_FAILED_PARTIAL_SCHEMA_VERSION: "1.0",
            COMPILED_RECURSIVE_GENERATION_CYCLE_COST_SCHEMA_VERSION: "1.0",
        }.get(compiled.schema_version)
        if (
            expected_manifest_schema_version is None
            or manifest.artifact_schema.version != expected_manifest_schema_version
        ):
            raise ValueError("compiled_cycle_artifact_schema_binding_invalid")
    except CanonicalProfileRefusalError as exc:
        _raise_generic_read_access_refusal(exc)
        raise
    except (OSError, RuntimeDependencyError, RuntimeError, TypeError, ValueError) as exc:
        _raise_generic_read_access_refusal(exc)
        return _candidate_simulation_refusal(
            run_id=run_id,
            source_ref=ref,
            limitation_code="compiled_cycle_artifact_content_invalid",
        )

    # The selected facade is scoped to compiled preflight. Later non-generic
    # consumers compare the actual control-service store by identity.
    store = owner_store
    compiled_view_limitation = (
        "compiled_cycle_selected_view_not_established"
        if ref.manifest_profile_sha256 is None
        else None
    )
    recursive_run = compiled.recursive_run
    checkpoint = _candidate_simulation_checkpoint(recursive_run)
    n4_source_status: Literal["resolved", "not_established"] | None = None
    n4_source_content_hash: str | None = None
    n4_source_limitation_code: str | None = None
    n4_source_result_status: str | None = None
    root_n4_source = None
    if compiled.n4_recursive_source_ref is not None:
        try:
            if (
                compiled.n4_recursive_source_job_id is None
                or compiled.n4_recursive_source_run_id is None
                or compiled.n4_recursive_source_tenant_id != tenant_id
                or compiled.n4_recursive_source_cell_id != cell_id
                or compiled.n4_recursive_source_context_job_ref is None
            ):
                raise ValueError("n4_recursive_source_scope_not_established")
            repository = GenerationSourceRepository(store)
            root_n4_source = repository.load(
                compiled.n4_recursive_source_ref,
                run_id=compiled.n4_recursive_source_run_id,
                expected_job_id=compiled.n4_recursive_source_job_id,
                expected_tenant_id=compiled.n4_recursive_source_tenant_id,
                expected_cell_id=compiled.n4_recursive_source_cell_id,
            )
            if (
                root_n4_source.problem != compiled.design_problem
                or root_n4_source.content_hash is None
                or root_n4_source.generation_result.status
                != compiled.n4_recursive_source_result_status
                or root_n4_source.cycle_substrate_context is None
                or root_n4_source.cycle_substrate_context.content_hash
                != compiled.cycle_substrate_context_ref
            ):
                raise ValueError("n4_recursive_source_compiled_binding_mismatch")
            from polisyos.runtime.quality.cycle_substrate import (
                CycleSubstrateContextArtifactOwner,
                cycle_job_profile_selection_ref,
            )

            context_job = CycleSubstrateContextArtifactOwner(
                store=store
            ).resolve_historical_job_artifact(
                compiled.n4_recursive_source_context_job_ref,
                problem=compiled.design_problem,
                expected_job_id=compiled.n4_recursive_source_job_id,
                expected_run_id=compiled.n4_recursive_source_run_id,
                expected_tenant_id=compiled.n4_recursive_source_tenant_id,
                expected_cell_id=compiled.n4_recursive_source_cell_id,
            )
            if (
                context_job.context.content_hash != compiled.cycle_substrate_context_ref
                or compiled.n4_recursive_source_profile_selection_ref
                != cycle_job_profile_selection_ref(compiled.design_problem)
            ):
                raise ValueError("n4_recursive_source_context_profile_mismatch")
            n4_source_status = "resolved"
            n4_source_content_hash = root_n4_source.content_hash
            n4_source_result_status = root_n4_source.generation_result.status
        except CanonicalProfileRefusalError:
            raise
        except Exception:
            n4_source_status = "not_established"
            n4_source_limitation_code = "n4_recursive_source_reference_not_established"
    elif compiled.n4_child_profile_status == "not_established":
        n4_source_status = "not_established"
        n4_source_limitation_code = (
            compiled.n4_child_profile_limitation_code
            or "n4_recursive_source_reference_not_established"
        )

    child_profile_status = (
        compiled.n4_child_profile_status
        if compiled.n4_child_profile_status != "not_attempted"
        else None
    )
    child_profile_limitation_code = compiled.n4_child_profile_limitation_code
    child_profile_bindings: list[RunCandidateSimulationChildProfileBinding] = []
    child_problem_by_node: dict[str, Any] = {}
    if compiled.n4_child_profile_bindings:
        try:
            if n4_source_status != "resolved" or root_n4_source is None:
                raise ValueError("n4_recursive_source_reference_not_established")
            from polisyos.runtime.quality.candidate_simulation import (
                candidate_simulation_profile_ref,
            )
            from polisyos.runtime.quality.cycle_substrate import (
                CycleSubstrateContextArtifactOwner,
                cycle_job_profile_selection_ref,
            )
            from polisyos.runtime.quality.design_generation import (
                derive_n4_candidate_child_problems,
            )

            derived_children = derive_n4_candidate_child_problems(
                compiled.design_problem,
                root_n4_source.generation_result,
                model_id=root_n4_source.generation_result.model_id,
            )
            from polisyos.pdc import gy_content_hash

            child_by_ref = {
                "design-problem://"
                + gy_content_hash(child.problem.model_dump(mode="json")).removeprefix(
                    "sha256:"
                ): child
                for child in derived_children
            }
            child_problem_by_node = {
                node_ref: child.problem for node_ref, child in child_by_ref.items()
            }
            root_node_ref = "design-problem://" + compiled.design_problem_ref.removeprefix(
                "sha256:"
            )
            root_node = next(node for node in recursive_run.nodes if node.node_ref == root_node_ref)
            expected_child_nodes = {row.node_ref for row in compiled.n4_child_profile_bindings}
            if (
                set(root_node.child_refs) != expected_child_nodes
                or set(child_by_ref) != expected_child_nodes
            ):
                raise ValueError("compiled_n4_child_graph_source_mismatch")
            context_owner = CycleSubstrateContextArtifactOwner(store=store)
            for binding in compiled.n4_child_profile_bindings:
                child = child_by_ref[binding.node_ref]
                handoff = binding.handoff
                if (
                    binding.design_problem_ref
                    != gy_content_hash(child.problem.model_dump(mode="json"))
                    or handoff.profile.profile_selection_ref
                    != cycle_job_profile_selection_ref(child.problem)
                    or handoff.profile_config_ref
                    != candidate_simulation_profile_ref(handoff.profile)
                    or handoff.job_id != compiled.n4_recursive_source_job_id
                    or handoff.run_id != compiled.n4_recursive_source_run_id
                    or handoff.tenant_id != tenant_id
                    or handoff.cell_id != cell_id
                ):
                    raise ValueError("compiled_n4_child_profile_content_binding_mismatch")
                current_context_job = context_owner.resolve_historical_job_artifact(
                    handoff.context_job_ref,
                    problem=child.problem,
                    expected_job_id=handoff.job_id,
                    expected_run_id=handoff.run_id,
                    expected_tenant_id=handoff.tenant_id,
                    expected_cell_id=handoff.cell_id,
                )
                if current_context_job.context.content_hash != handoff.context.content_hash:
                    raise ValueError("compiled_n4_child_context_job_replay_mismatch")
                child_profile_bindings.append(
                    RunCandidateSimulationChildProfileBinding(
                        node_ref=binding.node_ref,
                        design_problem_ref=binding.design_problem_ref,
                        root_n4_source_ref=compiled.n4_recursive_source_ref,
                        context_job_ref=handoff.context_job_ref,
                        context_hash=handoff.context.content_hash,
                        profile_id=handoff.profile.profile_id,
                        profile_config_ref=handoff.profile_config_ref,
                        profile_selection_ref=handoff.profile.profile_selection_ref,
                        model_declaration_ref=handoff.model_declaration_ref,
                        ncm_ref=handoff.ncm_ref,
                        job_id=handoff.job_id,
                        run_id=handoff.run_id,
                        tenant_id=handoff.tenant_id,
                        cell_id=handoff.cell_id,
                        historical_binding_status="resolved",
                    )
                )
        except CanonicalProfileRefusalError:
            raise
        except Exception:
            child_profile_status = "not_established"
            child_profile_limitation_code = "n4_child_profile_reference_not_established"
            child_profile_bindings = [
                RunCandidateSimulationChildProfileBinding(
                    node_ref=row.node_ref,
                    design_problem_ref=row.design_problem_ref,
                    root_n4_source_ref=compiled.n4_recursive_source_ref,
                    context_job_ref=row.handoff.context_job_ref,
                    context_hash=row.handoff.context.content_hash,
                    profile_id=row.handoff.profile.profile_id,
                    profile_config_ref=row.handoff.profile_config_ref,
                    profile_selection_ref=row.handoff.profile.profile_selection_ref,
                    model_declaration_ref=row.handoff.model_declaration_ref,
                    ncm_ref=row.handoff.ncm_ref,
                    job_id=row.handoff.job_id,
                    run_id=row.handoff.run_id,
                    tenant_id=row.handoff.tenant_id,
                    cell_id=row.handoff.cell_id,
                    historical_binding_status="not_established",
                    limitation_code="n4_child_profile_reference_not_established",
                )
                for row in compiled.n4_child_profile_bindings
            ]

    observations: list[RunCandidateSimulationN5Observation] = []
    n5_ref_unresolved = False
    n5_ref_unresolved_limitation_code = "n5_result_reference_not_established"
    root_node_ref = "design-problem://" + compiled.design_problem_ref.removeprefix("sha256:")
    compiled_child_handoffs = {
        row.node_ref: row.handoff for row in compiled.n4_child_profile_bindings
    }
    child_projection_by_node = {row.node_ref: row for row in child_profile_bindings}
    context_history_by_node: dict[str, GenerationCycleContextHistoryProjection] = {}
    if (
        compiled.n4_recursive_source_job_id is not None
        and compiled.n4_recursive_source_run_id is not None
        and compiled.n4_recursive_source_tenant_id == tenant_id
        and compiled.n4_recursive_source_cell_id == cell_id
    ):
        from polisyos.runtime.quality.cycle_substrate import (
            CycleSubstrateContextArtifactOwner,
        )

        context_owner = CycleSubstrateContextArtifactOwner(store=store)
        for node in recursive_run.nodes:
            if not isinstance(node, RecursiveCycleNode) or node.cycle_run is None:
                continue
            initial_problem = (
                compiled.design_problem
                if node.node_ref == root_node_ref
                else child_problem_by_node.get(node.node_ref)
            )
            if initial_problem is None:
                continue
            context_history_by_node[node.node_ref] = resolve_generation_cycle_run_context_history(
                node.cycle_run,
                context_owner=context_owner,
                initial_problem=initial_problem,
                expected_job_id=compiled.n4_recursive_source_job_id,
                expected_run_id=compiled.n4_recursive_source_run_id,
                expected_tenant_id=tenant_id,
                expected_cell_id=cell_id,
            )
    n4_projection_fields = {
        "n4_recursive_source_ref": compiled.n4_recursive_source_ref,
        "n4_recursive_source_content_hash": n4_source_content_hash,
        "n4_recursive_source_status": n4_source_status,
        "n4_recursive_source_limitation_code": n4_source_limitation_code,
        "n4_recursive_source_result_status": n4_source_result_status,
        "n4_recursive_source_context_job_ref": compiled.n4_recursive_source_context_job_ref,
        "n4_recursive_source_profile_config_ref": (compiled.n4_recursive_source_profile_config_ref),
        "n4_recursive_source_profile_selection_ref": (
            compiled.n4_recursive_source_profile_selection_ref
        ),
        "n4_child_profile_status": child_profile_status,
        "n4_child_profile_limitation_code": child_profile_limitation_code,
        "n4_child_profile_bindings": tuple(child_profile_bindings),
    }
    acquisition_history, acquisition_history_limitation_code, candidate_current_projection = (
        _candidate_acquisition_history_projection(
            compiled=compiled,
            compiled_ref=ref,
            recursive_run=recursive_run,
            store=owner_store,
            control_service=control_service,
            core_run_id=run_id,
            control_job_id=control_job_id,
            source_status=n4_source_status,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
    )
    resolved_lineage_by_input_ref: dict[str, Any] = {}

    def _lineage_projection(
        simulation: Any,
        *,
        node_ref: str,
        problem_ref: str,
        cycle_index: int,
        direct_read: _CandidateSimulationV5NumericalRead | _ConfiguredV4Lineage | None,
    ) -> dict[str, Any]:
        selected_refs = (
            simulation.candidate_simulation_n4_source_ref,
            simulation.candidate_simulation_context_job_ref,
            simulation.candidate_simulation_n5_input_ref,
        )
        if not any(selected_refs):
            return {}
        common = {
            "n4_source_ref": simulation.candidate_simulation_n4_source_ref,
            "context_job_ref": simulation.candidate_simulation_context_job_ref,
            "n5_input_ref": simulation.candidate_simulation_n5_input_ref,
            "profile_config_ref": simulation.candidate_simulation_profile_config_ref,
            "profile_selection_ref": simulation.candidate_simulation_profile_selection_ref,
            "lineage_status": "not_established",
            "lineage_limitation_code": "candidate_n5_lineage_reference_not_established",
        }
        if not all(selected_refs) or not all(
            (
                simulation.candidate_simulation_profile_config_ref,
                simulation.candidate_simulation_profile_selection_ref,
            )
        ):
            return common
        context_history = context_history_by_node.get(node_ref)
        if direct_read is not None:
            # A configured single root executes its own selected N4 proposal.
            # Only the separately reopened Core outputs and terminal attempt
            # may supply an initial binding when no recursive source exists.
            from polisyos.runtime.quality.cycle_substrate import CycleSubstrateContextArtifactOwner

            execution = direct_read.execution
            if execution.job_id != control_job_id or (execution.tenant_id, execution.cell_id) != (
                tenant_id,
                cell_id,
            ):
                return common
            if context_history is None:
                context_history = resolve_generation_cycle_run_context_history(
                    recursive_run.nodes[0].cycle_run,
                    context_owner=CycleSubstrateContextArtifactOwner(store=store),
                    initial_problem=compiled.design_problem,
                    expected_job_id=execution.job_id,
                    expected_run_id=execution.run_id,
                    expected_tenant_id=execution.tenant_id,
                    expected_cell_id=execution.cell_id,
                )
        if context_history is None or context_history.status != "resolved":
            return {
                **common,
                "lineage_limitation_code": "generation_cycle_context_history_not_established",
            }
        context_binding = next(
            (row for row in context_history.bindings if row.cycle_index == cycle_index),
            None,
        )
        if (
            context_binding is None
            or cycle_job_design_problem_ref(context_binding.problem) != problem_ref
            or artifact_ref_identity_key(context_binding.context_job_ref)
            != artifact_ref_identity_key(simulation.candidate_simulation_context_job_ref)
        ):
            return {
                **common,
                "lineage_limitation_code": "generation_cycle_context_history_join_mismatch",
            }
        if cycle_index == 0:
            initial_handoff = compiled_child_handoffs.get(node_ref)
            initial_context_ref = (
                direct_read.execution.context_job_ref
                if direct_read is not None
                else compiled.n4_recursive_source_context_job_ref
                if node_ref == root_node_ref
                else initial_handoff.context_job_ref
                if initial_handoff is not None
                else None
            )
            if initial_context_ref is None or artifact_ref_identity_key(
                context_binding.context_job_ref
            ) != artifact_ref_identity_key(initial_context_ref):
                return {
                    **common,
                    "lineage_limitation_code": (
                        "generation_cycle_context_history_initial_basis_mismatch"
                    ),
                }
        try:
            from polisyos.runtime.quality.candidate_simulation import (
                candidate_simulation_profile_ref,
            )
            from polisyos.runtime.quality.cycle_substrate import (
                cycle_job_profile_selection_ref,
            )
            from polisyos.runtime.quality.generation_source import (
                GenerationSourceRepository,
            )

            input_ref = simulation.candidate_simulation_n5_input_ref
            input_manifest = read_core_manifest_profile(store, input_ref)[0]
            input_payload = read_core_json_artifact(store, input_ref).value
            if not isinstance(input_payload, dict):
                raise ValueError("candidate_simulation_input_payload_invalid")
            input_schema = input_payload.get("schema_version")
            repository = GenerationSourceRepository(store)
            resolver_by_schema = {
                "policyos.runtime.candidate_simulation.n5_input.v2": (
                    repository.resolve_candidate_simulation_v2
                ),
                "policyos.runtime.candidate_simulation.n5_input.v3": (
                    repository.resolve_candidate_simulation_v3
                ),
                "policyos.runtime.candidate_simulation.n5_input.v4": (
                    repository.resolve_candidate_simulation_v4
                ),
                "policyos.runtime.candidate_simulation.n5_input.v5": (
                    repository.resolve_candidate_simulation_v5
                ),
            }
            resolver = resolver_by_schema.get(input_schema)
            if resolver is None:
                raise ValueError("candidate_simulation_input_schema_unsupported")
            input_job_id = input_payload.get("job_id")
            input_run_id = input_payload.get("run_id")
            input_tenant_id = input_payload.get("tenant_id")
            input_cell_id = input_payload.get("cell_id")
            if (
                not isinstance(input_job_id, str)
                or not isinstance(input_run_id, str)
                or input_tenant_id != tenant_id
                or input_cell_id != cell_id
                or input_manifest.tenant_context is None
                or input_manifest.tenant_context.tenant_id != tenant_id
                or input_manifest.tenant_context.cell_id != cell_id
            ):
                raise ValueError("candidate_simulation_input_scope_mismatch")
            lineage = resolver(
                ref=input_ref,
                expected_run_id=input_run_id,
                expected_job_id=input_job_id,
                expected_tenant_id=tenant_id,
                expected_cell_id=cell_id,
            )
            if (
                lineage.run_id != input_run_id
                or lineage.job_id != input_job_id
                or lineage.tenant_id != tenant_id
                or lineage.cell_id != cell_id
                or lineage.materialization.problem_ref != problem_ref
                or lineage.n4_source_ref != simulation.candidate_simulation_n4_source_ref
                or lineage.context_job_ref != simulation.candidate_simulation_context_job_ref
                or lineage.profile_config_ref != simulation.candidate_simulation_profile_config_ref
                or lineage.profile.profile_selection_ref
                != simulation.candidate_simulation_profile_selection_ref
                or candidate_simulation_profile_ref(lineage.profile) != lineage.profile_config_ref
            ):
                raise ValueError("candidate_simulation_input_compiled_binding_mismatch")
            if direct_read is not None:
                if (
                    lineage != direct_read.input_record
                    or (input_run_id, input_job_id) != (execution.run_id, execution.job_id)
                    or lineage.profile.profile_selection_ref
                    != cycle_job_profile_selection_ref(context_binding.problem)
                    or direct_read.source.problem != context_binding.problem
                ):
                    raise ValueError("candidate_simulation_direct_profile_binding_mismatch")
                context_history_by_node[node_ref] = context_history
            elif node_ref == root_node_ref:
                if (
                    n4_source_status != "resolved"
                    or n4_source_content_hash is None
                    or compiled.n4_recursive_source_profile_config_ref != lineage.profile_config_ref
                    or compiled.n4_recursive_source_profile_selection_ref
                    != cycle_job_profile_selection_ref(compiled.design_problem)
                ):
                    raise ValueError("candidate_simulation_root_profile_binding_mismatch")
            else:
                child_handoff = compiled_child_handoffs.get(node_ref)
                child_projection = child_projection_by_node.get(node_ref)
                if (
                    compiled.n4_child_profile_status != "resolved"
                    or n4_source_status != "resolved"
                    or child_handoff is None
                    or child_projection is None
                    or child_projection.historical_binding_status != "resolved"
                    or child_handoff.profile_config_ref != lineage.profile_config_ref
                    or child_handoff.profile.content_hash != lineage.profile.content_hash
                    or child_handoff.model_declaration_ref != lineage.model_declaration_ref
                    or child_handoff.ncm_ref != lineage.ncm_ref
                    or (input_run_id, input_job_id)
                    != (
                        compiled.n4_recursive_source_run_id,
                        compiled.n4_recursive_source_job_id,
                    )
                ):
                    raise ValueError("candidate_simulation_child_profile_binding_mismatch")
            resolved_lineage_by_input_ref[str(input_ref.artifact_id)] = lineage
            return {
                **common,
                "lineage_status": "resolved",
                "lineage_limitation_code": None,
            }
        except CanonicalProfileRefusalError:
            raise
        except Exception:
            return common

    def _resolved_n5_result(
        *,
        result_ref: Any,
        expected_world_hash: str | None,
        expected_status: str | None = None,
        expected_simulation_ref: str | None = None,
        expected_atom_ids: tuple[str, ...] | None = None,
        expected_outcomes: tuple[str, ...] | None = None,
        embedded_result: Any = None,
    ) -> tuple[Any, tuple[str, ...]]:
        n5_manifest = read_core_manifest_profile(store, result_ref)[0]
        n5_tenant_context = n5_manifest.tenant_context
        if (
            n5_tenant_context is None
            or n5_tenant_context.tenant_id != tenant_id
            or n5_tenant_context.cell_id != cell_id
        ):
            raise ValueError("n5_result_tenant_binding_not_established")
        verification_report = store.verify(result_ref)
        if not verification_report.ok:
            raise ValueError("n5_result_integrity_not_established")
        result = load_joint_simulation_result(
            result_ref,
            store=store,
            expected_world_model_record_content_hash=expected_world_hash,
            expected_atom_ids=expected_atom_ids,
            expected_selected_outcomes=expected_outcomes,
        )
        if embedded_result is not None and (
            result.model_dump(mode="json") != embedded_result.model_dump(mode="json")
        ):
            raise ValueError("n5_result_compiled_binding_mismatch")
        actual_status, actual_blockers = _joint_simulation_port_outcome(result)
        if expected_status is not None and actual_status != expected_status:
            raise ValueError("n5_result_status_binding_mismatch")
        if (
            expected_simulation_ref is not None
            and result.receipt.payload_hash != expected_simulation_ref
        ):
            raise ValueError("n5_result_receipt_binding_mismatch")
        return result, actual_blockers

    try:
        for node in recursive_run.nodes:
            if not isinstance(node, RecursiveCycleNode):
                continue
            if node.cycle_run is not None:
                for cycle in node.cycle_run.cycles:
                    simulation = cycle.simulation
                    result = None
                    blockers = tuple(simulation.authority_blockers)
                    if simulation.simulation_result_ref is not None:
                        result, actual_blockers = _resolved_n5_result(
                            result_ref=simulation.simulation_result_ref,
                            expected_world_hash=simulation.k_world_ref_before,
                            expected_status=simulation.status,
                            expected_simulation_ref=simulation.simulation_ref,
                        )
                        blockers = _n5_interaction_projection_blockers(result, blockers)
                        if not set(actual_blockers).issubset(blockers):
                            raise ValueError("n5_result_blockers_binding_mismatch")
                    elif simulation.status == "joint_simulated":
                        raise ValueError("n5_result_reference_not_established")
                    n8_fields = _n8_interaction_qualification_fields(
                        getattr(cycle, "value_port", None), n5_result=result
                    )
                    if compiled_view_limitation is not None:
                        blockers = tuple(dict.fromkeys((*blockers, compiled_view_limitation)))
                        if n8_fields.get("n8_status") is not None:
                            n8_fields["n8_authority_blockers"] = tuple(
                                dict.fromkeys(
                                    (
                                        *n8_fields.get("n8_authority_blockers", ()),
                                        compiled_view_limitation,
                                    )
                                )
                            )
                            if n8_fields["n8_status"] == "value_ready":
                                n8_fields["n8_status"] = "value_pending_n8"
                    body_fields: dict[str, Any] = {}
                    direct_read = None
                    if (
                        simulation.candidate_simulation_n5_input_ref is not None
                        and result is not None
                    ):
                        body_fields = {
                            "result_body_status": "not_established",
                            "result_body_limitation_code": (
                                "candidate_n5_result_body_content_refused"
                            ),
                        }
                        try:
                            execution_ref = ArtifactRef.model_validate(
                                simulation.diagnostics.get(
                                    "candidate_simulation_execution_selected_ref"
                                )
                            )
                            resolved, body = _configured_n5_selected_read(
                                execution_ref=execution_ref,
                                compiled_root=ref,
                                core_run_id=run_id,
                                core_status=run_status,
                                control_job_id=control_job_id,
                                tenant_id=tenant_id,
                                cell_id=cell_id,
                                root_artifacts=root_artifacts,
                                store=store,
                                control_service=control_service,
                            )
                            execution = resolved.execution
                            if (
                                execution.n5_input_ref
                                != simulation.candidate_simulation_n5_input_ref
                                or execution.n4_source_ref
                                != simulation.candidate_simulation_n4_source_ref
                                or execution.context_job_ref
                                != simulation.candidate_simulation_context_job_ref
                                or execution.n5_result_ref != simulation.simulation_result_ref
                                or execution.problem_ref
                                != (cycle.design_problem_basis_ref or cycle.design_problem_ref)
                                or execution.original_candidate_id != simulation.candidate_id
                                or execution.original_candidate_hash
                                != cycle.selected_candidate_content_hash
                                or execution.world_model_record_hash
                                != simulation.k_world_ref_before
                                or execution.k_world_ref_after != simulation.k_world_ref_after
                                or execution.n5_result_content_hash != simulation.simulation_ref
                                or execution.profile_config_ref
                                != simulation.candidate_simulation_profile_config_ref
                                or resolved.source.profile.profile_selection_ref
                                != simulation.candidate_simulation_profile_selection_ref
                            ):
                                raise ValueError("candidate_n5_public_compiled_cycle_mismatch")
                            if (
                                compiled.n4_recursive_source_ref is None
                                and not compiled_child_handoffs
                                and node.node_ref == root_node_ref
                                and len(recursive_run.nodes) == 1
                                and compiled_view_limitation is None
                                and run_status == "ok"
                            ):
                                direct_read = resolved
                            if body is not None:
                                body_fields = {
                                    "n5_execution_ref": execution_ref,
                                    "result_body_status": "resolved",
                                    "result_body": body,
                                }
                        except CanonicalProfileRefusalError:
                            raise
                        except Exception:
                            # Keep the completed checkpoint readable while
                            # withholding unverified candidate numerical data.
                            body_fields = {
                                "result_body_status": "not_established",
                                "result_body_limitation_code": (
                                    "candidate_n5_result_body_content_refused"
                                ),
                            }
                    lineage_fields = _lineage_projection(
                        simulation,
                        node_ref=node.node_ref,
                        problem_ref=(cycle.design_problem_basis_ref or cycle.design_problem_ref),
                        cycle_index=cycle.cycle_index,
                        direct_read=direct_read,
                    )
                    observations.append(
                        RunCandidateSimulationN5Observation(
                            node_ref=node.node_ref,
                            design_problem_ref=cycle.design_problem_ref,
                            design_problem_basis_ref=cycle.design_problem_basis_ref,
                            cycle_index=cycle.cycle_index,
                            candidate_id=simulation.candidate_id,
                            atom_ids=tuple(result.atom_ids) if result is not None else (),
                            selected_outcomes=(
                                tuple(result.selected_outcomes) if result is not None else ()
                            ),
                            status=simulation.status,
                            simulation_ref=simulation.simulation_ref,
                            simulation_result_ref=(
                                simulation.simulation_result_ref
                                if simulation.simulation_result_ref is not None
                                else None
                            ),
                            world_model_record_content_hash=(
                                result.world_model_record_content_hash
                                if result is not None
                                else simulation.k_world_ref_before
                            ),
                            k_world_ref_before=simulation.k_world_ref_before,
                            k_world_ref_after=simulation.k_world_ref_after,
                            authority_blockers=_n5_interaction_projection_blockers(
                                result, blockers
                            ),
                            n5_interaction_evidence=(_n5_interaction_evidence_projection(result)),
                            **_n5_interaction_scope_fields(result),
                            **n8_fields,
                            **lineage_fields,
                            **body_fields,
                        )
                    )
            if node.joint_simulation is not None:
                if node.joint_simulation_ref is None:
                    raise ValueError("n5_result_reference_not_established")
                parent_result = node.joint_simulation
                status, blockers = _joint_simulation_port_outcome(parent_result)
                result, resolved_blockers = _resolved_n5_result(
                    result_ref=node.joint_simulation_ref,
                    expected_world_hash=parent_result.world_model_record_content_hash,
                    expected_status=status,
                    expected_simulation_ref=parent_result.receipt.payload_hash,
                    expected_atom_ids=tuple(parent_result.atom_ids),
                    expected_outcomes=tuple(parent_result.selected_outcomes),
                    embedded_result=parent_result,
                )
                if tuple(resolved_blockers) != tuple(blockers):
                    raise ValueError("n5_result_blockers_binding_mismatch")
                if compiled_view_limitation is not None:
                    blockers = tuple(dict.fromkeys((*blockers, compiled_view_limitation)))
                observations.append(
                    RunCandidateSimulationN5Observation(
                        node_ref=node.node_ref,
                        design_problem_ref=node.design_problem_ref,
                        atom_ids=tuple(result.atom_ids),
                        selected_outcomes=tuple(result.selected_outcomes),
                        status=status,
                        simulation_ref=parent_result.receipt.payload_hash,
                        simulation_result_ref=node.joint_simulation_ref,
                        world_model_record_content_hash=result.world_model_record_content_hash,
                        k_world_ref_before=result.world_model_record_content_hash,
                        k_world_ref_after=result.world_model_record_content_hash,
                        authority_blockers=_n5_interaction_projection_blockers(result, blockers),
                        n5_interaction_evidence=(_n5_interaction_evidence_projection(result)),
                        **_n5_interaction_scope_fields(result),
                        n8_status="value_pending_n8",
                        n8_authority_blockers=(
                            (compiled_view_limitation,) if compiled_view_limitation else ()
                        ),
                    )
                )
    except CanonicalProfileRefusalError:
        raise
    except ValidationError as exc:
        n5_ref_unresolved = True
        if _is_n5_interaction_scope_validation_error(exc):
            n5_ref_unresolved_limitation_code = "n5_interaction_scope_not_established"
    except Exception:
        n5_ref_unresolved = True

    if not n5_ref_unresolved:
        from polisyos.pdc import gy_content_hash

        for node in recursive_run.nodes:
            if not isinstance(node, RecursiveCycleNode) or node.joint_simulation is None:
                continue
            parent_index = next(
                (
                    index
                    for index, observation in enumerate(observations)
                    if observation.node_ref == node.node_ref
                    and observation.simulation_result_ref == node.joint_simulation_ref
                ),
                None,
            )
            if parent_index is None:
                continue
            parent_observation = observations[parent_index]
            request = node.joint_simulation_request
            scope_failure = None
            child_bindings: list[RunCandidateSimulationN8ChildSourceBinding] = []
            outcome_units: dict[str, str] = {}
            request_hash = node.joint_simulation_request_content_hash
            candidate_selection_fields: dict[str, Any] = {}
            candidate_selection = node.joint_candidate_selection
            if candidate_selection is not None:
                try:
                    candidate_selection_fields = _parent_joint_candidate_selection_projection(
                        store=store,
                        compiled=compiled,
                        node=node,
                        request=request,
                        root_n4_source=root_n4_source,
                    )
                except Exception:
                    candidate_selection_fields = {
                        "n8_candidate_joint_selection_status": "not_established",
                        "n8_candidate_joint_selection_limitation_code": (
                            "parent_joint_candidate_source_selection_not_established"
                        ),
                        "n8_candidate_member_basis": "not_established",
                        "n8_source_candidate_relationship": "not_established",
                        "n8_policy_composition_status": "not_established",
                        "n8_policy_composition_limitation_code": (
                            "parent_joint_candidate_source_selection_not_established"
                        ),
                        "n8_child_to_parent_refinement_status": "not_established",
                        "n8_child_to_parent_refinement_limitation_code": (
                            "parent_joint_candidate_source_selection_not_established"
                        ),
                    }
            if request is None or request_hash is None:
                scope_failure = "parent_joint_request_binding_not_established"
            elif request_hash != gy_content_hash(request.model_dump(mode="json")):
                scope_failure = "parent_joint_request_content_binding_mismatch"
            elif (
                request.world_model_record.content_hash
                != parent_observation.world_model_record_content_hash
                or request.world_model_record_ref != node.joint_simulation.world_model_record_ref
                or tuple(request.selected_outcomes) != parent_observation.selected_outcomes
                or tuple(atom.intervention_id for atom in request.intervention_atoms)
                != parent_observation.atom_ids
                or request.horizon.model_dump(mode="json")
                != node.joint_simulation.horizon.model_dump(mode="json")
            ):
                scope_failure = "parent_joint_request_result_binding_mismatch"
            elif request.coupling_graph is None:
                scope_failure = (
                    "parent_joint_coupling_evidence_not_established"
                    if candidate_selection is not None
                    and candidate_selection_fields.get("n8_candidate_joint_selection_status")
                    == "resolved"
                    else "parent_joint_selected_child_program_not_established"
                )
            elif request.coupling_graph.design_ref != node.node_ref or tuple(
                request.coupling_graph.module_refs
            ) != tuple(node.child_refs):
                scope_failure = "parent_joint_selected_child_program_not_established"
            elif (
                parent_observation.n5_interaction_evidence is None
                or parent_observation.n5_interaction_evidence.schema_version
                not in {
                    "policyos.runtime.joint_simulation_horizon.v4",
                    "policyos.runtime.joint_simulation_horizon.v5",
                }
                or parent_observation.n5_interaction_evidence.interaction_sampling_status
                == "not_established"
                or not parent_observation.executed_steps
                or not parent_observation.replication_seeds
            ):
                scope_failure = "parent_joint_interaction_sampling_not_established"
            else:
                child_observations: dict[str, list[RunCandidateSimulationN5Observation]] = {}
                for row in observations:
                    child_observations.setdefault(row.node_ref, []).append(row)
                if (
                    not node.child_refs
                    or len(node.child_refs) != len(set(node.child_refs))
                    or len(node.child_refs) != len(request.intervention_atoms)
                    or set(node.child_refs) != set(request.coupling_graph.module_refs)
                ):
                    scope_failure = "parent_joint_selected_child_denominator_mismatch"
                else:
                    source_atoms_by_node: dict[str, Any] = {}
                    for child_ref in node.child_refs:
                        rows = child_observations.get(child_ref, [])
                        if len(rows) != 1:
                            scope_failure = "parent_joint_child_n5_selection_ambiguous"
                            break
                        child_row = rows[0]
                        if (
                            child_row.status != "joint_simulated"
                            or child_row.lineage_status != "resolved"
                            or child_row.n5_input_ref is None
                            or child_row.n4_source_ref is None
                            or child_row.context_job_ref is None
                            or child_row.simulation_result_ref is None
                            or child_row.profile_config_ref is None
                            or child_row.profile_selection_ref is None
                        ):
                            scope_failure = "parent_joint_child_input_lineage_not_established"
                            break
                        profile_binding = child_projection_by_node.get(child_ref)
                        if (
                            profile_binding is None
                            or profile_binding.historical_binding_status != "resolved"
                            or compiled.n4_child_profile_status != "resolved"
                            or profile_binding.profile_config_ref != child_row.profile_config_ref
                            or (
                                profile_binding.profile_selection_ref
                                != child_row.profile_selection_ref
                            )
                            or profile_binding.context_job_ref != child_row.context_job_ref
                            or profile_binding.root_n4_source_ref != child_row.n4_source_ref
                        ):
                            scope_failure = "parent_joint_child_profile_aggregate_not_established"
                            break
                        lineage = resolved_lineage_by_input_ref.get(
                            str(child_row.n5_input_ref.artifact_id)
                        )
                        source_atom = getattr(
                            getattr(lineage, "materialization", None),
                            "derived_n5_atom",
                            None,
                        )
                        if source_atom is None or len(child_row.atom_ids) != 1:
                            scope_failure = "parent_joint_child_atom_source_not_established"
                            break
                        if source_atom.intervention_id != child_row.atom_ids[0]:
                            scope_failure = "parent_joint_child_atom_result_binding_mismatch"
                            break
                        if source_atom.problem_frame_ref != node.design_problem_ref:
                            scope_failure = "parent_joint_atom_frame_binding_not_established"
                            break
                        source_atoms_by_node[child_ref] = (child_row, source_atom)
                    if scope_failure is None:
                        unmatched_parent_atoms = list(request.intervention_atoms)
                        matched_by_child: dict[str, Any] = {}
                        for child_ref in node.child_refs:
                            child_row, source_atom = source_atoms_by_node[child_ref]
                            matches = []
                            for parent_atom in unmatched_parent_atoms:
                                if _parent_joint_atom_matches_child_source(
                                    parent_atom,
                                    source_atom,
                                ):
                                    matches.append(parent_atom)
                            if len(matches) != 1:
                                scope_failure = (
                                    "parent_joint_atom_child_source_binding_not_established"
                                )
                                break
                            parent_atom = matches[0]
                            unmatched_parent_atoms.remove(parent_atom)
                            if parent_atom.world_model_record_ref != request.world_model_record_ref:
                                scope_failure = "parent_joint_atom_world_model_binding_mismatch"
                                break
                            matched_by_child[child_ref] = (
                                child_row,
                                source_atom,
                                parent_atom,
                            )
                        if scope_failure is None and unmatched_parent_atoms:
                            scope_failure = "parent_joint_atom_child_denominator_mismatch"
                    if scope_failure is None:
                        for outcome in request.selected_outcomes:
                            unit_ids = {
                                source_atom.intended_downstream_estimand.unit_id
                                for _child, source_atom, _parent in matched_by_child.values()
                                if outcome
                                in source_atom.intended_downstream_estimand.outcome_variables
                            }
                            if len(unit_ids) != 1 or None in unit_ids or "" in unit_ids:
                                scope_failure = "parent_joint_outcome_unit_not_established"
                                break
                            outcome_units[outcome] = next(iter(unit_ids))
                    if scope_failure is None:
                        for child_ref in node.child_refs:
                            child_row, source_atom, parent_atom = matched_by_child[child_ref]
                            child_bindings.append(
                                RunCandidateSimulationN8ChildSourceBinding(
                                    child_node_ref=child_ref,
                                    child_design_problem_ref=child_row.design_problem_ref,
                                    n4_source_ref=child_row.n4_source_ref,
                                    context_job_ref=child_row.context_job_ref,
                                    n5_input_ref=child_row.n5_input_ref,
                                    n5_result_ref=child_row.simulation_result_ref,
                                    profile_config_ref=child_row.profile_config_ref,
                                    profile_selection_ref=child_row.profile_selection_ref,
                                    source_intervention_id=source_atom.intervention_id,
                                    source_atom_id=source_atom.atom_id,
                                    source_atom_content_hash=source_atom.content_hash,
                                    source_problem_frame_ref=source_atom.problem_frame_ref,
                                    parent_atom_id=parent_atom.atom_id,
                                    parent_atom_content_hash=parent_atom.content_hash,
                                )
                            )
            blocker = (
                scope_failure
                if scope_failure is not None
                else "joint_interaction_rule_not_established"
            )
            evidence = parent_observation.n5_interaction_evidence
            n8_fields: dict[str, Any] = {
                "n8_joint_request_content_hash": request_hash,
                "n8_joint_world_model_record_ref": (
                    request.world_model_record_ref if request is not None else None
                ),
                "n8_joint_outcome_units": outcome_units if scope_failure is None else {},
                "n8_joint_parent_atom_ids": (
                    tuple(atom.atom_id for atom in request.intervention_atoms)
                    if scope_failure is None and request is not None
                    else ()
                ),
                "n8_joint_parent_atom_content_hashes": (
                    tuple(atom.content_hash for atom in request.intervention_atoms)
                    if scope_failure is None and request is not None
                    else ()
                ),
                "n8_parent_child_refs": (
                    tuple(row.child_node_ref for row in child_bindings)
                    if scope_failure is None
                    else ()
                ),
                "n8_parent_child_source_bindings": (
                    tuple(child_bindings) if scope_failure is None else ()
                ),
                "n8_joint_scope_status": (
                    "resolved" if scope_failure is None else "not_established"
                ),
                "n8_joint_scope_limitation_code": scope_failure,
                "n8_joint_value_limitation_code": (
                    "joint_interaction_rule_not_established" if scope_failure is None else None
                ),
                "n8_status": "value_pending_n8",
                "n8_authority_blockers": tuple(
                    dict.fromkeys((*parent_observation.n8_authority_blockers, blocker))
                ),
                **candidate_selection_fields,
            }
            if scope_failure is None and evidence is not None:
                n8_fields.update(
                    {
                        "n8_numeric_interaction": evidence.numeric_interaction,
                        "n8_numeric_interaction_basis": evidence.numeric_interaction_basis,
                        "n8_interaction_sampling_status": evidence.interaction_sampling_status,
                    }
                )
            observations[parent_index] = parent_observation.model_copy(update=n8_fields)

    # Direct contexts are known only after selected execution replay. Keep
    # local refusal rows on the same cycle/problem history as observations.
    attempt_rows: list[RunCandidateEvaluationAttemptProjection] = []
    attempt_limitation: str | None = None
    for node in recursive_run.nodes:
        if not isinstance(node, RecursiveCycleNode) or node.cycle_run is None:
            continue
        rows, limitation = _candidate_evaluation_attempt_projection(
            node_ref=node.node_ref,
            cycle_run=node.cycle_run,
            context_history=context_history_by_node.get(node.node_ref),
        )
        attempt_rows.extend(rows)
        attempt_limitation = attempt_limitation or limitation
    acquisition_history_fields = {
        "candidate_source_current_projection": candidate_current_projection,
        "candidate_evaluation_attempts": tuple(attempt_rows),
        "candidate_evaluation_attempts_limitation_code": attempt_limitation,
        "acquisition_history": acquisition_history,
        "acquisition_history_limitation_code": acquisition_history_limitation_code,
    }

    if n5_ref_unresolved:
        return RunCandidateSimulationProjection(
            run_id=run_id,
            artifact_status="resolved",
            source_ref=ref,
            source_content_hash=compiled.content_hash,
            limitation_code=n5_ref_unresolved_limitation_code,
            recursive_cycle_checkpoint=checkpoint,
            **acquisition_history_fields,
            **n4_projection_fields,
        )
    if not observations:
        return RunCandidateSimulationProjection(
            run_id=run_id,
            artifact_status="resolved",
            source_ref=ref,
            source_content_hash=compiled.content_hash,
            limitation_code="n5_observation_not_emitted",
            recursive_cycle_checkpoint=checkpoint,
            **acquisition_history_fields,
            **n4_projection_fields,
        )
    return RunCandidateSimulationProjection(
        run_id=run_id,
        artifact_status="resolved",
        source_ref=ref,
        source_content_hash=compiled.content_hash,
        n5_observations=tuple(observations),
        recursive_cycle_checkpoint=checkpoint,
        **acquisition_history_fields,
        **n4_projection_fields,
    )


def _conditional_transport_candidate_for_indexed_run(
    run: IndexedRunRecord,
    *,
    store: ArtifactStore,
) -> RunConditionalTransportCandidateProjection | None:
    """Project only a fresh, verified conditional result on the refused outer branch."""
    from polisyos.core.canon import CanonSpec, to_canonical_bytes
    from polisyos.core.run.manifest import RunInvocationStarted
    from polisyos.ir import ContextProfile
    from polisyos.ir.analytics import CausalEffectReport
    from polisyos.ir.analytics.causal_graph import (
        graph_content_sha256,
        load_causal_graph_model,
    )
    from polisyos.ir.analytics.transportability import (
        TransportabilityCandidateRequestV1,
        TransportabilityResult,
        TransportabilityStatus,
        TransportMode,
        transportability_candidate_query_sha256,
    )
    from polisyos.scientist import resolve_transport_attempt_selection
    from polisyos.scientist.orchestration.engine import ExperimentState, WorkflowSpec

    details = run.details

    def read_selected(
        ref: ArtifactRef,
        *,
        kind: str,
        schema: str,
        version: str | None = None,
    ) -> tuple[dict[str, Any], ArtifactManifest]:
        if (
            ref.kind != kind
            or ref.media_type != "application/json"
            or ref.manifest_profile_sha256 is None
        ):
            raise ValueError("conditional_transport_selected_ref_invalid")
        manifest, _declaration = read_core_manifest_profile(store, ref)
        raw = store.get_bytes(ref)
        expected_id = f"sha256:{hashlib.sha256(raw).hexdigest()}"
        context = manifest.tenant_context
        if (
            not store.verify(ref).ok
            or manifest.artifact_id != ref.artifact_id
            or manifest.kind != kind
            or manifest.media_type != ref.media_type
            or str(ref.artifact_id) != expected_id
            or str(manifest.artifact_id) != expected_id
            or manifest.integrity.sha256 != expected_id.removeprefix("sha256:")
            or manifest.byte_size != len(raw)
            or manifest.artifact_schema is None
            or manifest.artifact_schema.name != schema
            or (version is not None and manifest.artifact_schema.version != version)
            or (
                context is not None
                and (context.tenant_id != details.tenant_id or context.cell_id != details.cell_id)
            )
        ):
            raise ValueError("conditional_transport_selected_artifact_unverified")
        payload = read_core_json_artifact(
            store,
            ref,
            raw_payload_bytes=raw,
        ).value
        if not isinstance(payload, dict):
            raise ValueError("conditional_transport_selected_payload_not_object")
        return payload, manifest

    def ref_for_edge(edge: CoreInputRef, *, kind: str, role: str) -> ArtifactRef:
        if edge.role != role or edge.manifest_profile_sha256 is None:
            raise ValueError("conditional_transport_input_edge_invalid")
        return ArtifactRef(
            artifact_id=edge.artifact_id,
            kind=kind,
            media_type="application/json",
            manifest_profile_sha256=edge.manifest_profile_sha256,
        )

    def same_reference_identity(
        left_artifact_id: object,
        left_profile: str | None,
        right_artifact_id: object,
        right_profile: str | None,
    ) -> bool:
        return (
            left_profile is not None
            and right_profile is not None
            and str(left_artifact_id) == str(right_artifact_id)
            and left_profile == right_profile
        )

    def same_edge(left: CoreInputRef, right: IRInputRef) -> bool:
        return left.role == right.role and same_reference_identity(
            left.artifact_id,
            left.manifest_profile_sha256,
            right.artifact_id,
            right.manifest_profile_sha256,
        )

    def root_matches_edge(left: ArtifactRef, right: CoreInputRef) -> bool:
        return same_reference_identity(
            left.artifact_id,
            left.manifest_profile_sha256,
            right.artifact_id,
            right.manifest_profile_sha256,
        )

    def one_edge(manifest: ArtifactManifest, role: str) -> CoreInputRef:
        matches = [edge for edge in manifest.inputs if edge.role == role]
        if len(matches) != 1:
            raise ValueError("conditional_transport_manifest_input_not_unique")
        return matches[0]

    try:
        reports = tuple(
            ref
            for ref in details.root_artifacts
            if getattr(ref, "kind", None) == "ir.causal_effect_report"
        )
        if len(reports) != 1:
            return None
        report_ref = reports[0]
        report_payload, report_manifest = read_selected(
            report_ref,
            kind="ir.causal_effect_report",
            schema="ir.causal_effect_report",
            version="1.1",
        )
        report = CausalEffectReport.model_validate(report_payload)
        if report.schema_version != "1.1" or report.transport_result is None:
            return None

        source_report_edge = one_edge(report_manifest, "causal_report_prev")
        if source_report_edge.manifest_profile_sha256 is None:
            return None
        source_report_ref = ref_for_edge(
            source_report_edge,
            kind="ir.causal_effect_report",
            role="causal_report_prev",
        )
        if root_matches_edge(report_ref, source_report_edge):
            return None
        source_report_payload, source_report_manifest = read_selected(
            source_report_ref,
            kind="ir.causal_effect_report",
            schema="ir.causal_effect_report",
        )
        source_report = CausalEffectReport.model_validate(source_report_payload)
        if source_report.schema_version != source_report_manifest.artifact_schema.version:
            return None

        result_edge = one_edge(report_manifest, "transportability_result")
        if result_edge.manifest_profile_sha256 is None:
            return None
        direct_results = tuple(
            ref
            for ref in details.root_artifacts
            if getattr(ref, "kind", None) == "ir.transportability_result"
        )
        if len(direct_results) > 1:
            return None
        if direct_results:
            result_ref = direct_results[0]
            if not root_matches_edge(result_ref, result_edge):
                return None
        else:
            result_ref = ref_for_edge(
                result_edge,
                kind="ir.transportability_result",
                role="transportability_result",
            )
        result_payload, result_manifest = read_selected(
            result_ref,
            kind="ir.transportability_result",
            schema="ir.transportability_result",
            version="2.2",
        )
        result = TransportabilityResult.model_validate(result_payload)
        if (
            result.schema_version != "2.2"
            or report.transport_result.model_dump(mode="json") != result.model_dump(mode="json")
            or result.status is not TransportabilityStatus.UNSUPPORTED
            or result.transport_mode is not TransportMode.NONE
            or result.feasible is not False
        ):
            return None
        diagnostic = result.candidate_diagnostics
        if diagnostic is None:
            return None

        lineage = {edge.role: edge for edge in diagnostic.inputs.lineage_refs}
        if set(lineage) != {
            "transportability_attempt_basis",
            "transportability_workflow_spec",
            "transportability_input_state",
            "selected_causal_graph",
            "causal_effect_report",
        }:
            return None
        expected = {
            "transportability_attempt_basis": (
                diagnostic.attempt.basis_ref,
                "core.run_invocation_attempt",
            ),
            "transportability_workflow_spec": (
                diagnostic.attempt.workflow_spec_ref,
                "scientist.workflow_spec",
            ),
            "transportability_input_state": (
                diagnostic.attempt.input_state_ref,
                "scientist.experiment_state",
            ),
            "selected_causal_graph": (lineage["selected_causal_graph"], "ir.causal_graph_model"),
            "causal_effect_report": (lineage["causal_effect_report"], "ir.causal_effect_report"),
        }
        for role, (expected_edge, kind) in expected.items():
            if expected_edge.role != role or expected_edge.manifest_profile_sha256 is None:
                return None
            actual_edge = one_edge(result_manifest, role)
            if not same_edge(actual_edge, expected_edge):
                return None
            if role == "causal_effect_report":
                if not root_matches_edge(source_report_ref, actual_edge):
                    return None
                continue
            selected_ref = ref_for_edge(actual_edge, kind=kind, role=role)
            if role == "transportability_attempt_basis":
                payload, manifest = read_selected(
                    selected_ref,
                    kind=kind,
                    schema="polisyos.core.RunInvocationAttempt",
                )
                basis = RunInvocationStarted.model_validate(payload)
                if (
                    basis.workflow_spec_ref.kind != "scientist.workflow_spec"
                    or basis.workflow_spec_ref.media_type != "application/json"
                    or basis.input_state_ref.kind != "scientist.experiment_state"
                    or basis.input_state_ref.media_type != "application/json"
                    or basis.schema_version != manifest.artifact_schema.version
                    or basis.run_id != details.run_id
                    or basis.attempt_id != diagnostic.attempt.attempt_id
                    or basis.attempt_number != diagnostic.attempt.attempt_number
                    or basis.node_alias != diagnostic.attempt.node_alias
                    or basis.component_id != diagnostic.attempt.component_id
                    or basis.started_at != diagnostic.attempt.started_at
                    or not same_reference_identity(
                        basis.workflow_spec_ref.artifact_id,
                        basis.workflow_spec_ref.manifest_profile_sha256,
                        diagnostic.attempt.workflow_spec_ref.artifact_id,
                        diagnostic.attempt.workflow_spec_ref.manifest_profile_sha256,
                    )
                    or not same_reference_identity(
                        basis.input_state_ref.artifact_id,
                        basis.input_state_ref.manifest_profile_sha256,
                        diagnostic.attempt.input_state_ref.artifact_id,
                        diagnostic.attempt.input_state_ref.manifest_profile_sha256,
                    )
                ):
                    return None
            elif role == "transportability_workflow_spec":
                payload, manifest = read_selected(
                    selected_ref,
                    kind=kind,
                    schema="polisyos.scientist.orchestration.engine.WorkflowSpec",
                    version="1.0",
                )
                workflow = WorkflowSpec.model_validate(payload)
                nodes = [
                    node for node in workflow.nodes if node.alias == diagnostic.attempt.node_alias
                ]
                if (
                    len(nodes) != 1
                    or str(nodes[0].node_id) != diagnostic.attempt.component_id
                    or workflow.schema_version != manifest.artifact_schema.version
                ):
                    return None
            elif role == "transportability_input_state":
                payload, manifest = read_selected(
                    selected_ref,
                    kind=kind,
                    schema="polisyos.scientist.orchestration.engine.ExperimentState",
                )
                state = ExperimentState.model_validate(payload)
                raw_request = state.params.get("conditional_transport_request")
                if raw_request is None:
                    return None
                request = TransportabilityCandidateRequestV1.model_validate(raw_request)
                if (
                    state.run_id != details.run_id
                    or state.schema_version != manifest.artifact_schema.version
                    or request != diagnostic.candidate_request
                ):
                    return None
                attempt_selection = resolve_transport_attempt_selection(
                    store,
                    state,
                    source_report,
                    source_report_ref,
                )
                if attempt_selection is None:
                    return None
                query_treatment, query_outcome, selected_state_graph_ref, _selected_state_graph = (
                    attempt_selection
                )
                if (
                    diagnostic.inputs.query_treatment != query_treatment
                    or diagnostic.inputs.query_outcome != query_outcome
                    or diagnostic.inputs.query_sha256
                    != transportability_candidate_query_sha256(
                        query_treatment,
                        query_outcome,
                    )
                ):
                    return None
                if selected_state_graph_ref != diagnostic.inputs.graph_ref:
                    return None
                source_context = ContextProfile.model_validate(state.params.get("source_context"))
                target_context = ContextProfile.model_validate(state.params.get("target_context"))
                context_canon = CanonSpec(
                    forbid_floats=False,
                    sort_keys=True,
                    exclude_none=False,
                )

                def context_digest(
                    context: ContextProfile,
                    canon: CanonSpec = context_canon,
                ) -> str:
                    return hashlib.sha256(
                        to_canonical_bytes(
                            context.model_dump(mode="json"),
                            canon,
                        )
                    ).hexdigest()

                if (
                    diagnostic.inputs.source_context_id != source_context.context_id
                    or diagnostic.inputs.source_context_sha256 != context_digest(source_context)
                    or diagnostic.inputs.target_context_id != target_context.context_id
                    or diagnostic.inputs.target_context_sha256 != context_digest(target_context)
                ):
                    return None

        if not same_edge(
            one_edge(result_manifest, "transportability_workflow_spec"),
            lineage["transportability_workflow_spec"],
        ) or not same_edge(
            one_edge(result_manifest, "transportability_input_state"),
            lineage["transportability_input_state"],
        ):
            return None

        evaluations = {row.member_sha256: row for row in diagnostic.evaluations}
        member_prefix = "transportability_candidate_member_graph:"
        member_edges = [
            edge for edge in result_manifest.inputs if edge.role.startswith(member_prefix)
        ]
        expected_roles = {member_prefix + sha256 for sha256 in evaluations}
        if (
            len(member_edges) != len(evaluations)
            or {edge.role for edge in member_edges} != expected_roles
        ):
            return None
        for edge in member_edges:
            member_sha256 = edge.role.removeprefix(member_prefix)
            evaluation = evaluations[member_sha256]
            if not same_reference_identity(
                edge.artifact_id,
                edge.manifest_profile_sha256,
                evaluation.member_graph_ref.artifact_id,
                evaluation.member_graph_ref.manifest_profile_sha256,
            ):
                return None
            graph_ref = evaluation.member_graph_ref
            _member_payload, _member_manifest = read_selected(
                ArtifactRef.model_validate(graph_ref.model_dump(mode="json")),
                kind="ir.causal_graph_model",
                schema="ir.causal_graph_model",
                version="1.0",
            )
            member_graph = load_causal_graph_model(store, graph_ref)
            if graph_content_sha256(member_graph) != member_sha256:
                return None

        selected_source_edge = lineage["selected_causal_graph"]
        if not same_reference_identity(
            selected_source_edge.artifact_id,
            selected_source_edge.manifest_profile_sha256,
            diagnostic.inputs.graph_ref.artifact_id,
            diagnostic.inputs.graph_ref.manifest_profile_sha256,
        ):
            return None
        graph_ref = diagnostic.inputs.graph_ref
        _graph_payload, _graph_manifest = read_selected(
            ArtifactRef.model_validate(graph_ref.model_dump(mode="json")),
            kind="ir.causal_graph_model",
            schema="ir.causal_graph_model",
            version="1.0",
        )
        graph = load_causal_graph_model(store, graph_ref)
        if (
            graph.graph_type != diagnostic.inputs.graph_type
            or graph_content_sha256(graph) != diagnostic.inputs.graph_sha256
        ):
            return None

        completed_valid = tuple(
            row
            for row in diagnostic.evaluations
            if row.disposition == "completed" and row.outcome is not None
        )
        identified = sum(
            row.outcome.status is TransportabilityStatus.IDENTIFIED for row in completed_valid
        )
        denominator = len(completed_valid)
        fraction = identified / denominator if denominator else None
        if diagnostic.identified_member_fraction != fraction:
            return None

        resolution = diagnostic.resource_resolution
        return RunConditionalTransportCandidateProjection(
            candidate_scope="candidate_only",
            candidate_disposition=diagnostic.disposition,
            requested_profile_id=resolution.profile_id,
            requested_profile_revision=resolution.profile_revision,
            selection_identity=resolution.selection_identity,
            reason_code=diagnostic.reason.code if diagnostic.reason is not None else None,
            proposal_count=len(diagnostic.proposals),
            member_evaluation_count=len(diagnostic.evaluations),
            completed_valid_member_count=denominator,
            identified_member_fraction=fraction,
            identified_member_fraction_basis="selected_completed_valid_members",
            source_currentness="unknown",
            interpretation_limit=(
                "selected_family_member_outcomes_do_not_establish_whole_pag_class_probability_calibration_legal_applicability_or_protected_eligibility"
            ),
        )
    except Exception:
        return None


def _candidate_simulation_for_indexed_run(
    run: IndexedRunRecord,
    *,
    store: ArtifactStore,
    control_service: Any | None = None,
) -> RunCandidateSimulationProjection | RunFailedCandidateSimulationProjection | None:
    """Resolve the current root-bound N5 projection used by run consumers."""
    details = run.details
    return _candidate_simulation_projection(
        run_id=details.run_id,
        tenant_id=details.tenant_id,
        cell_id=details.cell_id,
        control_job_id=details.control_job_id,
        run_status=details.status,
        root_artifacts=tuple(details.root_artifacts),
        store=store,
        control_service=control_service,
    )


def _parent_joint_atom_matches_child_source(parent_atom: Any, child_source_atom: Any) -> bool:
    """Require exact producer-owned atom identity across the parent-child seam."""

    if type(parent_atom) is not type(child_source_atom):
        return False
    parent_dump = getattr(parent_atom, "model_dump", None)
    child_dump = getattr(child_source_atom, "model_dump", None)
    if not callable(parent_dump) or not callable(child_dump):
        return False
    return parent_dump(mode="json") == child_dump(mode="json")


def _parent_joint_candidate_selection_projection(
    *,
    store: Any,
    compiled: Any,
    node: Any,
    request: Any,
    root_n4_source: Any,
) -> dict[str, Any]:
    """Reconcile the candidate parent basis against the fresh N4 source readback."""

    from polisyos.pdc import gy_content_hash
    from polisyos.runtime.quality.cycle_substrate import cycle_job_design_problem_ref
    from polisyos.runtime.quality.design_generation import (
        derive_n4_candidate_child_problems,
    )
    from polisyos.runtime.quality.recursive_generation_cycle import (
        ParentJointCandidateSelectionV2,
        ParentJointCandidateSelectionV3,
        ParentJointCandidateSelectionV4,
        load_authored_joint_components,
        replay_parent_joint_candidate_materializations,
    )

    selection = getattr(node, "joint_candidate_selection", None)
    handoff = getattr(compiled, "generic_cycle_simulation_handoff", None)
    if (
        selection is None
        or request is None
        or root_n4_source is None
        or handoff is None
        or root_n4_source.generation_result.status != "generated"
    ):
        raise ValueError("parent_joint_candidate_source_selection_not_established")
    source_result = root_n4_source.generation_result
    source_result_hash = gy_content_hash(source_result.model_dump(mode="json"))
    authored_relation = None
    hypothetical_materializations = None
    if isinstance(selection, ParentJointCandidateSelectionV3):
        from polisyos.runtime.http.services.control.temporal_scope import (
            read_authored_joint_request_payload,
        )
        from polisyos.runtime.quality.generation_source import GenerationSourceRepository
        from polisyos.runtime.quality.generic_simulation_admission import (
            GenericCycleSimulationAdmissionOwner,
        )

        authored_relation = load_authored_joint_components(
            store=store,
            relation_ref=selection.relation_ref,
            source_repository=GenerationSourceRepository(store),
            parent_handoff=handoff,
            admission_owner=GenericCycleSimulationAdmissionOwner(profiles=(), store=store),
            request=request,
            selection=selection,
        )
        read_authored_joint_request_payload(
            store=store,
            request_payload_ref=ArtifactRef.model_validate(
                authored_relation.request_payload_ref.model_dump(mode="json")
            ),
            expected_job_id=authored_relation.job_id,
            expected_run_id=authored_relation.run_id,
            expected_tenant_id=authored_relation.tenant_id,
            expected_cell_id=authored_relation.cell_id,
            expected_intent_digest=authored_relation.intent_digest,
        )
    elif isinstance(selection, ParentJointCandidateSelectionV4):
        from polisyos.runtime.quality.generic_simulation_admission import (
            GenericCycleSimulationAdmissionOwner,
        )

        hypothetical_materializations = replay_parent_joint_candidate_materializations(
            selection=selection,
            request=request,
            parent_handoff=handoff,
            admission_owner=GenericCycleSimulationAdmissionOwner(profiles=(), store=store),
        )
    if isinstance(selection, ParentJointCandidateSelectionV2) and (
        selection.candidate_intent != "n4_unique_parent_source_members.v1"
        or selection.joint_simulation_request_content_hash
        != gy_content_hash(request.model_dump(mode="json"))
        or selection.member_basis != "hypothetical_all_unique_n4_source_members"
        or selection.source_candidate_relationship != "alternatives"
        or selection.composition_status != "not_established"
        or selection.composition_limitation_code
        != "n4_source_candidates_are_alternatives_not_authored_compound_design"
        or selection.child_to_parent_refinement_status != "not_established"
        or selection.child_to_parent_refinement_limitation_code
        != "child_to_parent_refinement_rule_not_established"
        or request.candidate_intent != selection.candidate_intent
        or request.member_basis != selection.member_basis
        or request.source_candidate_relationship != selection.source_candidate_relationship
        or request.composition_status != selection.composition_status
        or request.composition_limitation_code != selection.composition_limitation_code
        or request.child_to_parent_refinement_status != selection.child_to_parent_refinement_status
        or request.child_to_parent_refinement_limitation_code
        != selection.child_to_parent_refinement_limitation_code
    ):
        raise ValueError("parent_joint_candidate_diagnostic_binding_mismatch")
    world_record = handoff.profile.context_inputs.world_model_record
    if (
        artifact_ref_identity_key(selection.n4_source_ref)
        != artifact_ref_identity_key(compiled.n4_recursive_source_ref)
        or selection.n4_source_result_content_hash != source_result_hash
        or artifact_ref_identity_key(selection.context_job_ref)
        != artifact_ref_identity_key(compiled.n4_recursive_source_context_job_ref)
        or artifact_ref_identity_key(selection.context_job_ref)
        != artifact_ref_identity_key(handoff.context_job_ref)
        or artifact_ref_identity_key(selection.profile_ref)
        != artifact_ref_identity_key(handoff.profile_ref)
        or selection.profile_selection_ref != handoff.profile.profile_selection_ref
        or selection.profile_selection_ref != compiled.n4_recursive_source_profile_selection_ref
        or selection.parent_design_problem_ref != node.design_problem_ref
        or handoff.context.design_problem_ref != node.design_problem_ref
        or selection.world_model_record_ref != world_record.world_model_record_id
        or selection.world_model_record_content_hash != world_record.content_hash
        or request.world_model_record != world_record
        or request.world_model_record_ref != world_record.world_model_record_id
        or selection.outcome_variable not in request.selected_outcomes
        or tuple(request.selected_outcomes) != (selection.outcome_variable,)
        or selection.child_node_refs != node.child_refs
        or tuple(member.child_node_ref for member in selection.members) != node.child_refs
    ):
        raise ValueError("parent_joint_candidate_source_selection_binding_mismatch")

    children = derive_n4_candidate_child_problems(
        compiled.design_problem,
        source_result,
        model_id=source_result.model_id,
    )
    expected_child_refs = tuple(
        "design-problem://" + cycle_job_design_problem_ref(child.problem).removeprefix("sha256:")
        for child in children
    )
    candidates_by_atom_hash: dict[str, list[Any]] = {}
    for candidate in source_result.candidates:
        candidates_by_atom_hash.setdefault(candidate.atom.content_hash, []).append(candidate)
    if (
        expected_child_refs != node.child_refs
        or len(children) != len(selection.members)
        or len(candidates_by_atom_hash) != len(children)
        or any(len(rows) != 1 for rows in candidates_by_atom_hash.values())
        or len(request.intervention_atoms) != len(children)
    ):
        raise ValueError("parent_joint_candidate_source_denominator_mismatch")

    selected_atoms = []
    for child, member, parent_atom in zip(
        children,
        selection.members,
        request.intervention_atoms,
        strict=True,
    ):
        child_ref = "design-problem://" + cycle_job_design_problem_ref(child.problem).removeprefix(
            "sha256:"
        )
        source_candidates = candidates_by_atom_hash.get(child.source_atom_refs[0], ())
        if len(source_candidates) != 1:
            raise ValueError("parent_joint_candidate_source_member_not_established")
        candidate = source_candidates[0]
        source_atom = candidate.atom
        if (
            child.source_result_ref != source_result_hash
            or tuple(child.source_atom_refs) != (source_atom.content_hash,)
            or member.child_node_ref != child_ref
            or member.child_design_problem_ref != cycle_job_design_problem_ref(child.problem)
            or member.semantic_ref != child.semantic_ref
            or member.source_candidate_id != candidate.candidate_id
            or member.source_candidate_content_hash
            != gy_content_hash(candidate.model_dump(mode="json"))
            or member.source_atom_id != source_atom.atom_id
            or member.source_atom_content_hash != source_atom.content_hash
            or member.parent_problem_frame_ref != node.design_problem_ref
            or source_atom.problem_frame_ref != node.design_problem_ref
            or source_atom.world_model_record_ref != request.world_model_record_ref
            or (
                authored_relation is None
                and hypothetical_materializations is None
                and parent_atom != source_atom
            )
        ):
            raise ValueError("parent_joint_candidate_source_member_binding_mismatch")
        selected_atoms.append(parent_atom)
    if (
        authored_relation is None
        and hypothetical_materializations is None
        and {atom.content_hash for atom in selected_atoms} != set(candidates_by_atom_hash)
    ):
        raise ValueError("parent_joint_candidate_source_member_denominator_mismatch")
    if tuple(atom.atom_id for atom in selected_atoms) != tuple(
        atom.atom_id for atom in request.intervention_atoms
    ):
        raise ValueError("parent_joint_candidate_request_order_mismatch")

    candidate_selection_fields: dict[str, Any] = {
        "n8_candidate_joint_selection_status": "resolved",
        "n8_candidate_joint_selection_content_hash": selection.content_hash,
        "n8_candidate_parent_atom_ids": tuple(
            member.source_atom_id for member in selection.members
        ),
        "n8_candidate_parent_atom_content_hashes": tuple(
            member.source_atom_content_hash for member in selection.members
        ),
        "n8_candidate_parent_intervention_ids": tuple(
            atom.intervention_id for atom in request.intervention_atoms
        ),
        "n8_candidate_parent_child_refs": tuple(selection.child_node_refs),
    }
    if isinstance(selection, ParentJointCandidateSelectionV3):
        if authored_relation is None or (
            tuple(atom.atom_id for atom in selected_atoms) != selection.derived_atom_ids
            or tuple(atom.content_hash for atom in selected_atoms)
            != selection.derived_atom_content_hashes
        ):
            raise ValueError("parent_joint_authored_materialization_binding_mismatch")
        candidate_selection_fields.update(
            {
                "n8_candidate_member_basis": "authored_materialized_n4_source_members",
                "n8_source_candidate_relationship": "alternatives",
                "n8_selected_member_relationship": "joint_components",
                "n8_policy_composition_status": "authored_candidate",
                "n8_policy_composition_limitation_code": (
                    "authored_candidate_coupling_not_established"
                ),
                "n8_child_to_parent_refinement_status": "not_established",
                "n8_child_to_parent_refinement_limitation_code": (
                    "child_to_parent_refinement_rule_not_established"
                ),
                "n8_candidate_derived_atom_ids": selection.derived_atom_ids,
                "n8_candidate_derived_atom_content_hashes": selection.derived_atom_content_hashes,
                "n8_authored_joint_relation_ref": selection.relation_ref,
                "n8_authored_joint_request_payload_ref": selection.request_payload_ref,
                "n8_authored_joint_intent_digest": authored_relation.intent_digest,
            }
        )
    elif isinstance(selection, ParentJointCandidateSelectionV2):
        candidate_selection_fields.update(
            {
                "n8_candidate_member_basis": "hypothetical_all_unique_n4_source_members",
                "n8_source_candidate_relationship": "alternatives",
                "n8_policy_composition_status": "not_established",
                "n8_policy_composition_limitation_code": (
                    "n4_source_candidates_are_alternatives_not_authored_compound_design"
                ),
                "n8_child_to_parent_refinement_status": "not_established",
                "n8_child_to_parent_refinement_limitation_code": (
                    "child_to_parent_refinement_rule_not_established"
                ),
            }
        )
        if hypothetical_materializations is not None:
            candidate_selection_fields.update(
                {
                    "n8_candidate_derived_atom_ids": tuple(
                        item.derived_n5_atom.atom_id for item in hypothetical_materializations
                    ),
                    "n8_candidate_derived_atom_content_hashes": tuple(
                        item.derived_n5_atom.content_hash for item in hypothetical_materializations
                    ),
                }
            )
    else:
        # Historical v1 binds source identities only; it has no typed statement
        # that the members are a hypothetical diagnostic or an authored design.
        candidate_selection_fields.update(
            {
                "n8_candidate_member_basis": "not_established",
                "n8_source_candidate_relationship": "not_established",
                "n8_policy_composition_status": "not_established",
                "n8_policy_composition_limitation_code": (
                    "legacy_selection_receipt_has_no_composition_basis"
                ),
                "n8_child_to_parent_refinement_status": "not_established",
                "n8_child_to_parent_refinement_limitation_code": (
                    "legacy_selection_receipt_has_no_refinement_basis"
                ),
            }
        )
    return candidate_selection_fields


class _RecursiveCycleTopologyNode(Protocol):
    """Expose graph topology independently from node execution state."""

    node_ref: str
    child_refs: tuple[str, ...]


def _require_generic_recursive_root_child_denominator(
    *,
    nodes: Sequence[_RecursiveCycleTopologyNode],
    root_node_ref: str,
    expected_child_nodes: set[str],
) -> None:
    """Bind the compiled root topology to the source-derived N4 child set."""
    root_node = next(
        (node for node in nodes if node.node_ref == root_node_ref),
        None,
    )
    if root_node is None:
        raise ValueError("generic_recursive_graph_root_not_found")
    if set(root_node.child_refs) != expected_child_nodes:
        raise ValueError("generic_recursive_graph_source_denominator_mismatch")


def _generic_cycle_simulation_refusal(
    *,
    run_id: str,
    limitation_code: str,
    source_ref: Any = None,
) -> RunGenericCycleSimulationProjection:
    """Keep an unverifiable generic chain visible without promoting it."""
    return RunGenericCycleSimulationProjection(
        run_id=run_id,
        artifact_status="not_established",
        source_ref=source_ref,
        child_profile_status="not_established",
        limitation_code=limitation_code,
    )


def _generic_n6_cycle_history_fields(
    recursive_run: (
        RecursiveGenerationCycleRun
        | RecursiveGenerationCyclePartialRunV2
        | RecursiveGenerationCyclePartialRunV3
    ),
) -> dict[str, Any]:
    """Copy persisted N6 cycle outcomes without mapping or promoting their meaning."""
    from polisyos.runtime.quality.recursive_generation_cycle import RecursiveCycleNode

    history = tuple(
        RunGenericCycleSimulationN6CycleHistoryEntry(
            node_ref=node.node_ref,
            cycle_index=cycle.cycle_index,
            design_problem_ref=cycle.design_problem_ref,
            design_problem_basis_ref=cycle.design_problem_basis_ref,
            selected_candidate_ref=cycle.selected_candidate_ref,
            selected_candidate_content_hash=cycle.selected_candidate_content_hash,
            generation_cycle_run_terminal_status=node.cycle_run.terminal_status,
            terminal_kind=cycle.terminal_kind,
            refinement_decision=cycle.refinement_decision.decision,
            search_iteration_status=cycle.search_iteration.status,
            grounding_status=cycle.grounding.status,
            grounding_current_valid=cycle.grounding.current_valid,
            value_status=cycle.value_port.status,
            value_decision_grade=cycle.value_port.decision_grade,
            value_authority_blockers=cycle.value_port.authority_blockers,
            value_ref=cycle.value_port.value_ref,
            voi_next_action=cycle.voi_decision.next_action,
        )
        for node in recursive_run.nodes
        if isinstance(node, RecursiveCycleNode) and node.cycle_run is not None
        for cycle in node.cycle_run.cycles
    )
    return {
        "n6_cycle_history_status": "resolved" if history else "not_established",
        "n6_cycle_history_limitation_code": (None if history else "n6_cycle_history_not_emitted"),
        "n6_cycle_history": history,
    }


class _GenericSelectedScopeNotEstablishedError(ValueError):
    """The selected result has no declared tenant/cell binding."""


class _GenericParentNotEstablishedError(ValueError):
    """A required parent selection or candidate observation is unavailable."""


def _generic_selected_result_manifest(
    store: Any, ref: ArtifactRef, *, tenant_id: str, cell_id: str
) -> Any:
    """Reopen the exact result view and refuse a known foreign tenant or cell."""
    try:
        return read_selected_n5_result_manifest(
            store,
            ref,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
    except CandidateSimulationScopeNotEstablishedError as exc:
        raise _GenericSelectedScopeNotEstablishedError(str(exc)) from exc


def _raise_generic_read_access_refusal(
    exc: BaseException, *, code_prefix: str = "generic_cycle_artifact"
) -> None:
    """Do not return sibling data after an owner or filesystem permission refusal."""
    try:
        raise_artifact_read_access_error(exc)
    except ArtifactOwnershipError as denied:
        raise forbidden(
            "The selected artifact is not accessible to this run scope.",
            code=f"{code_prefix}_scope_refused",
        ) from denied
    except PermissionError as unavailable:
        raise service_unavailable(
            "The selected artifact reader could not access its backing storage.",
            code=f"{code_prefix}_reader_permission_unavailable",
        ) from unavailable


def _generic_model_input_routing_projection(
    *,
    store: CoreJSONArtifactStore,
    obligation_set_ref: ArtifactRef,
    report_ref: ArtifactRef,
    selected_basis: SelectedProgramGraphInputBasis | None,
    catalog_serving_source: CatalogServingSourcePaths | None,
    tenant_id: str,
    cell_id: str,
) -> RunGenericCycleModelInputRoutingProjection:
    """Recompute candidate routes from the verified N5 basis and selected Catalog."""
    from polisyos.data_forge.read_api.catalog import CanonicalAcquisitionAuthority
    from polisyos.runtime.quality.model_input_routing import verify_model_input_routing_report
    from polisyos.runtime.quality.substrate_registry import (
        CatalogServingSourcePaths,
        require_catalog_serving_source_unchanged,
        run_catalog_source_call,
    )

    if selected_basis is None:
        return RunGenericCycleModelInputRoutingProjection(
            status="not_established",
            limitation_code="generic_n5_model_input_routing_owner_join_not_established",
        )
    if type(catalog_serving_source) is not CatalogServingSourcePaths:
        return RunGenericCycleModelInputRoutingProjection(
            status="not_established",
            limitation_code="generic_n5_model_input_routing_catalog_source_not_established",
        )
    try:
        for selected_ref in (obligation_set_ref, report_ref):
            manifest, _ = read_core_manifest_profile(store, selected_ref)
            scope = manifest.tenant_context
            if scope is not None and (scope.tenant_id, scope.cell_id) != (tenant_id, cell_id):
                raise ArtifactOwnershipError("model input routing belongs to another run scope")
        require_catalog_serving_source_unchanged(catalog_serving_source)
        paths = catalog_serving_source.substrate_paths
        authority = CanonicalAcquisitionAuthority.from_provision(
            repo_root=catalog_serving_source.repo_root,
            baseline_path=paths.l1_dcat_path,
            l5_measurement_registry_path=paths.measurement_registry_path,
        )
        report = run_catalog_source_call(
            catalog_serving_source,
            verify_model_input_routing_report,
            store,
            report_ref,
            expected_obligation_set_ref=obligation_set_ref,
            selected_basis=selected_basis,
            catalog_authority=authority,
        )
    except (OSError, RuntimeDependencyError, RuntimeError, TypeError, ValueError) as exc:
        _raise_generic_read_access_refusal(exc, code_prefix="generic_n5_model_input_routing")
        return RunGenericCycleModelInputRoutingProjection(
            status="not_established",
            limitation_code="generic_n5_model_input_routing_replay_not_established",
        )
    return RunGenericCycleModelInputRoutingProjection(
        status=report.status,
        obligation_set_ref=report.obligation_set_ref,
        report_ref=report_ref,
        ports=tuple(
            RunGenericCycleModelInputPortProjection(
                port_id=route.port_id,
                disposition=route.disposition,
                reason_code=route.reason_code,
            )
            for route in report.routes
        ),
    )


def _candidate_evaluation_attempt_projection(
    *,
    node_ref: str,
    cycle_run: GenerationCycleRun,
    context_history: GenerationCycleContextHistoryProjection | None,
) -> tuple[tuple[RunCandidateEvaluationAttemptProjection, ...], str | None]:
    """Display recorded local refusals only after the canonical history join."""
    from polisyos.runtime.quality.cycle_substrate import cycle_job_design_problem_ref
    from polisyos.runtime.quality.generation_cycle import CandidateEvaluationAttempt

    attempts = tuple(
        summary.evaluation_attempt
        for summary in cycle_run.candidate_summaries
        if summary.evaluation_attempt is not None
    )
    if not attempts:
        return (), None
    limitation = "candidate_attempt_context_history_not_established"
    if context_history is None or context_history.status != "resolved":
        return (), limitation
    contexts = {row.cycle_index: row for row in context_history.bindings}
    rows: list[RunCandidateEvaluationAttemptProjection] = []
    for recorded in attempts:
        # Reuse the intrinsic owner, including its recomputed observation hash.
        attempt = CandidateEvaluationAttempt.model_validate(recorded.model_dump(mode="json"))
        context = contexts.get(attempt.cycle_index)
        if context is None or cycle_job_design_problem_ref(context.problem) != attempt.problem_ref:
            return (), limitation
        simulation, value = attempt.simulation, attempt.value
        rows.append(
            RunCandidateEvaluationAttemptProjection(
                node_ref=node_ref,
                candidate_id=attempt.candidate_id,
                candidate_content_hash=attempt.candidate_content_hash,
                cycle_index=attempt.cycle_index,
                problem_ref=attempt.problem_ref,
                attempt_ref=attempt.attempt_ref,
                failure_stage=attempt.failure_stage,
                simulation_status=simulation.status,
                simulation_authority_blockers=simulation.authority_blockers,
                simulation_ref=simulation.simulation_ref,
                n4_source_ref=simulation.candidate_simulation_n4_source_ref
                or simulation.generic_n4_source_ref,
                context_job_ref=simulation.candidate_simulation_context_job_ref
                or simulation.generic_context_job_ref,
                n5_input_ref=simulation.candidate_simulation_n5_input_ref
                or simulation.generic_n5_input_ref,
                n5_execution_ref=simulation.generic_n5_execution_ref,
                simulation_result_ref=simulation.simulation_result_ref,
                profile_selection_ref=simulation.candidate_simulation_profile_selection_ref
                or simulation.generic_profile_selection_ref,
                value_status=value.status,
                value_decision_grade=value.decision_grade,
                value_ref=value.value_ref,
                value_authority_blockers=value.authority_blockers,
                selected_method_fqn=value.selected_method_fqn,
                candidate_value_method_ref=value.candidate_value_method_ref,
                candidate_value_method_local_refusal=(value.candidate_value_method_local_refusal),
            )
        )
    return tuple(rows), None


def _generic_n5_limitation(limitations: set[str]) -> str | None:
    """Prefer a concrete result conflict over missing evidence on another branch."""
    # Checkpoint and per-cycle rows retain the independent sibling details.
    # The summary must not change when a node identifier sorts differently.
    precedence = (
        "n5_execution_request_provenance_conflict",
        "generic_n5_persisted_lineage_invalid",
        "generic_n5_persisted_lineage_not_established",
        "n5_execution_request_provenance_not_established",
        "generic_n5_interaction_scope_not_established",
        "generation_cycle_context_history_not_established",
        "generic_n5_observation_not_emitted",
        "generic_n5_sibling_checkpoint_not_established",
    )
    return min(limitations, key=precedence.index, default=None)


def _generic_cycle_simulation_projection(
    *,
    run_id: str,
    tenant_id: str | None,
    cell_id: str | None,
    root_artifacts: tuple[Any, ...],
    store: Any,
    control_service: Any | None = None,
    _n4_source_replays: dict[tuple[str, str, str, str | None], GenerationSourceHandoff | None]
    | None = None,
) -> RunGenericCycleSimulationProjection | None:
    """Replay persisted generic N4-family, N5, and conditional N8 lineage."""
    from polisyos.runtime.http.services.control.generation_cycle import (
        CompiledRecursiveGenerationCycleRun,
    )
    from polisyos.runtime.quality.cycle_substrate import (
        CycleSubstrateContextArtifactOwner,
        cycle_job_design_problem_ref,
    )
    from polisyos.runtime.quality.design_generation import (
        derive_n4_candidate_child_problems,
    )
    from polisyos.runtime.quality.generation_cycle import (
        GenerationCycleError,
        PolicyGroundingPort,
        _consume_parent_joint_candidate_n8,
        _generation_source_run_id,
        _joint_simulation_port_outcome,
        _load_candidate_interrupted_joint_simulation_result,
        _load_unsupported_coupling_result,
        _value_outcome_variable,
        load_joint_simulation_result,
        resolve_generation_cycle_run_context_history,
    )
    from polisyos.runtime.quality.generation_source import GenerationSourceRepository
    from polisyos.runtime.quality.generic_simulation_admission import (
        GenericCycleSimulationAdmissionOwner,
        GenericCycleSimulationN5ExecutionV3,
        GenericCycleSimulationN5ExecutionV4,
        GenericCycleSimulationN5RequestBindingV2,
        GenericN5ExecutionJoinExpectation,
    )
    from polisyos.runtime.quality.recursive_generation_cycle import (
        ParentJointCandidateSelectionV3,
        RecursiveCycleNode,
        RecursiveGenerationCyclePartialRunV4,
        RecursiveLeafContextOwner,
    )

    compiled_refs = tuple(
        ref
        for ref in root_artifacts
        if getattr(ref, "kind", None) == "runtime.compiled_recursive_generation_cycle"
    )
    if not compiled_refs:
        return None
    if len(compiled_refs) != 1:
        return _generic_cycle_simulation_refusal(
            run_id=run_id,
            limitation_code="compiled_cycle_artifact_ambiguous",
        )
    ref = compiled_refs[0]
    if getattr(ref, "media_type", None) != "application/json" or not tenant_id or not cell_id:
        return _generic_cycle_simulation_refusal(
            run_id=run_id,
            source_ref=ref,
            limitation_code="compiled_cycle_artifact_binding_not_established",
        )
    if type(store) is not SelectedProfileVerificationReader:
        store = SelectedProfileVerificationReader(store)
    try:
        manifest = read_core_manifest_profile(store, ref)[0]
        selected_ref = artifact_ref_for_manifest(manifest)
        verification = store.verify(selected_ref)
        context = manifest.tenant_context
        if context is not None and (context.tenant_id, context.cell_id) != (tenant_id, cell_id):
            raise ArtifactOwnershipError("compiled generic run belongs to another tenant or cell")
        payload_bytes = store.get_bytes(selected_ref)
        expected_id = f"sha256:{hashlib.sha256(payload_bytes).hexdigest()}"
        if (
            not verification.ok
            or manifest.kind != "runtime.compiled_recursive_generation_cycle"
            or manifest.media_type != "application/json"
            or context is None
            or context.tenant_id != tenant_id
            or context.cell_id != cell_id
            or str(ref.artifact_id) != expected_id
            or str(manifest.artifact_id) != expected_id
            or manifest.integrity.sha256 != expected_id.removeprefix("sha256:")
            or manifest.byte_size != len(payload_bytes)
            or manifest.artifact_schema is None
            or manifest.artifact_schema.name
            != "polisyos.runtime.CompiledRecursiveGenerationCycleRun"
        ):
            raise ValueError("compiled_generic_cycle_manifest_or_content_mismatch")
        compiled = CompiledRecursiveGenerationCycleRun.model_validate(
            read_core_json_artifact(store, selected_ref, raw_payload_bytes=payload_bytes).value
        )
        if manifest.artifact_schema.version != "1.0":
            raise ValueError("compiled_generic_cycle_schema_version_mismatch")
    except CanonicalProfileRefusalError:
        raise
    except (OSError, RuntimeDependencyError, RuntimeError, TypeError, ValueError) as exc:
        _raise_generic_read_access_refusal(exc)
        return _generic_cycle_simulation_refusal(
            run_id=run_id,
            source_ref=ref,
            limitation_code="compiled_cycle_artifact_integrity_not_established",
        )

    has_generic_projection = (
        compiled.generic_cycle_simulation_handoff is not None
        or compiled.n4_child_profile_set_ref is not None
        or compiled.n4_credal_source_attempt_ref is not None
        or compiled.generic_n4_child_profile_status != "not_attempted"
        or compiled.generic_n4_child_profile_limitation_code is not None
    )
    if not has_generic_projection:
        return None
    checkpoint = _candidate_simulation_checkpoint(compiled.recursive_run)
    if isinstance(compiled.recursive_run, RecursiveGenerationCyclePartialRunV4):
        try:
            source_job_id = compiled.n4_recursive_source_job_id
            control_run_id = compiled.n4_recursive_source_run_id
            if (
                control_service is None
                or ref.manifest_profile_sha256 is None
                or not source_job_id
                or not control_run_id
                or compiled.n4_recursive_source_tenant_id != tenant_id
                or compiled.n4_recursive_source_cell_id != cell_id
            ):
                raise ValueError("recursive_capacity_historical_owner_unavailable")
            control_store = getattr(control_service, "_control_store", None)
            verifier = getattr(control_service, "verify_completed_recursive_capacity_partial", None)
            if control_store is None or not callable(verifier):
                raise ValueError("recursive_capacity_historical_owner_unavailable")
            job = control_store.get_job(source_job_id)
            if job is None:
                raise ValueError("recursive_capacity_historical_job_unavailable")
            source_resolver = getattr(
                control_service, "resolve_completed_control_job_core_run_source", None
            )
            if not callable(source_resolver):
                raise ValueError("recursive_capacity_historical_source_unavailable")
            completed_source = source_resolver(
                job,
                expected_control_run_id=control_run_id,
                tenant_id=tenant_id,
                cell_id=cell_id,
            )
            if (
                completed_source.run_id != run_id
                or completed_source.manifest.control_job_id != source_job_id
            ):
                raise ValueError("recursive_capacity_historical_core_run_mismatch")
            selected_job_ref = ArtifactRef.model_validate(
                job.progress.get("compiled_recursive_generation_cycle_artifact_ref")
            )
            if artifact_ref_identity_key(selected_job_ref) != artifact_ref_identity_key(
                selected_ref
            ):
                raise ValueError("recursive_capacity_historical_selected_view_mismatch")
            if (
                verifier(
                    source_job_id=source_job_id,
                    run_id=control_run_id,
                    tenant_id=tenant_id,
                    cell_id=cell_id,
                    partial=compiled.recursive_run,
                )
                is not True
            ):
                raise ValueError("recursive_capacity_historical_verification_unavailable")
            partial = compiled.recursive_run
            checkpoint = RunRecursiveCycleCheckpoint(
                schema_version="policyos.runtime.recursive_cycle_checkpoint.v3",
                pending_frontier=partial.frontier_node_refs,
                completed_design_refs=tuple(
                    node.node_ref for node in partial.nodes if isinstance(node, RecursiveCycleNode)
                ),
                leaf_terminal_kinds={
                    node.node_ref: node.terminal.kind.value
                    for node in partial.nodes
                    if isinstance(node, RecursiveCycleNode) and not node.child_refs
                },
                capacity_stop_parent_node_ref=partial.stop_parent_node_ref,
                capacity_pending_child_node_ref=partial.pending_child_node_ref,
                capacity_pending_child_index=partial.pending_child_index,
                capacity_source_content_hash=partial.content_hash,
                capacity_limitation_code=partial.limitation_code,
            )
        except CanonicalProfileRefusalError:
            raise
        except (
            AttributeError,
            OSError,
            RuntimeDependencyError,
            RuntimeError,
            TypeError,
            ValueError,
        ) as exc:
            _raise_generic_read_access_refusal(exc)
            return _generic_cycle_simulation_refusal(
                run_id=run_id,
                source_ref=ref,
                limitation_code="recursive_capacity_historical_verification_not_established",
            )
    pending_limited_history = {
        (node.node_ref, cycle.cycle_index)
        for node in compiled.recursive_run.nodes
        if isinstance(node, RecursiveCycleNode) and node.cycle_run is not None
        for cycle in node.cycle_run.cycles
        if cycle.terminal_kind == "grounded_partial_admissible"
    }
    limited_history_refusal = (
        _generic_cycle_simulation_refusal(
            run_id=run_id,
            source_ref=selected_ref,
            limitation_code="limited_research_outcome_replay_not_established",
        )
        if pending_limited_history
        else None
    )
    n6_history_fields = _generic_n6_cycle_history_fields(compiled.recursive_run)
    root_only = (
        compiled.generic_cycle_simulation_handoff is not None
        and compiled.generic_cycle_simulation_handoff.n4_child_profile_family_ref is None
        and compiled.n4_child_profile_set_ref is None
        and compiled.generic_n4_child_profile_status == "not_established"
        and compiled.n4_recursive_source_result_status == "generated"
    )
    if limited_history_refusal is not None and not root_only:
        return limited_history_refusal
    if compiled.generic_n4_child_profile_status != "resolved" and not root_only:
        if compiled.n4_credal_source_attempt_ref is not None:
            attempt_ref = compiled.n4_credal_source_attempt_ref
            source_ref = compiled.n4_recursive_source_ref
            handoff = compiled.generic_cycle_simulation_handoff
            if (
                source_ref is not None
                and handoff is not None
                and compiled.n4_recursive_source_run_id is not None
                and handoff.tenant_id == tenant_id
                and handoff.cell_id == cell_id
                and handoff.job_id == compiled.n4_recursive_source_job_id
                and handoff.run_id == compiled.n4_recursive_source_run_id
                and handoff.context_job_ref == compiled.n4_recursive_source_context_job_ref
                and handoff.profile.profile_id == compiled.n4_recursive_source_profile_config_ref
                and handoff.profile.profile_selection_ref
                == compiled.n4_recursive_source_profile_selection_ref
                and handoff.profile.profile_selection_kind == "problem"
            ):
                try:
                    from polisyos.runtime.quality.generation_source import (
                        CandidateCredalSourceAttemptV1,
                    )

                    generic_owner = GenericCycleSimulationAdmissionOwner(profiles=(), store=store)
                    source_repository = GenerationSourceRepository(store)
                    if handoff.n4_child_profile_family_ref is not None:
                        generic_owner.resolve_child_profile_family_historical(
                            handoff.n4_child_profile_family_ref,
                            expected_parent_handoff=handoff,
                            expected_parent_problem=compiled.design_problem,
                        )
                    else:
                        context_owner = CycleSubstrateContextArtifactOwner(store=store)
                        parent_context = context_owner.resolve_historical_job_artifact(
                            handoff.context_job_ref,
                            problem=compiled.design_problem,
                            expected_job_id=handoff.job_id,
                            expected_run_id=handoff.run_id,
                            expected_tenant_id=tenant_id or "",
                            expected_cell_id=cell_id or "",
                        )
                        if parent_context.context != handoff.context:
                            raise ValueError("candidate_source_attempt_parent_context_mismatch")
                        generic_owner.resolve_profile_historical(
                            handoff.profile_ref,
                            expected_profile=handoff.profile,
                            job_id=handoff.job_id,
                            run_id=handoff.run_id,
                            tenant_id=tenant_id or "",
                            cell_id=cell_id or "",
                        )
                    attempt = source_repository.load_candidate_credal_source_attempt(
                        attempt_ref,
                        n4_source_ref=source_ref,
                        source_run_id=compiled.n4_recursive_source_run_id or "",
                        job_id=handoff.job_id,
                        run_id=handoff.run_id,
                        tenant_id=tenant_id or "",
                        cell_id=cell_id or "",
                        problem=compiled.design_problem,
                        context=handoff.context,
                        context_job_ref=handoff.context_job_ref,
                        profile_ref=handoff.profile_ref,
                        profile_id=handoff.profile.profile_id,
                        profile_selection_ref=handoff.profile.profile_selection_ref,
                        n4_child_profile_family_ref=(handoff.n4_child_profile_family_ref),
                    )
                    if (
                        type(attempt) is not CandidateCredalSourceAttemptV1
                        or attempt.n4_status != compiled.n4_recursive_source_result_status
                        or attempt.source_run_id != compiled.n4_recursive_source_run_id
                        or attempt.design_problem_ref != compiled.design_problem_ref
                    ):
                        raise ValueError(
                            "candidate_credal_source_attempt_compiled_binding_mismatch"
                        )
                    return RunGenericCycleSimulationProjection(
                        schema_version="policyos.runtime.run_generic_cycle_simulation_projection.v4",
                        run_id=run_id,
                        artifact_status="resolved",
                        source_ref=ref,
                        source_content_hash=compiled.content_hash,
                        n4_source_ref=source_ref,
                        n4_source_status="resolved",
                        parent_context_job_ref=handoff.context_job_ref,
                        parent_profile_ref=handoff.profile_ref,
                        parent_profile_id=handoff.profile.profile_id,
                        child_profile_family_ref=handoff.n4_child_profile_family_ref,
                        credal_source_attempt_ref=attempt_ref,
                        credal_source_status="not_established",
                        credal_source_limitation_code=attempt.limitation_code,
                        child_profile_status="not_established",
                        child_profile_limitation_code=(
                            compiled.generic_n4_child_profile_limitation_code
                            or "generic_n4_source_generation_not_complete"
                        ),
                        n5_limitation_code="generic_n4_source_generation_not_complete",
                        recursive_cycle_checkpoint=checkpoint,
                        limitation_code=attempt.limitation_code,
                        **n6_history_fields,
                    )
                except CanonicalProfileRefusalError:
                    raise
                except (
                    OSError,
                    RuntimeDependencyError,
                    RuntimeError,
                    TypeError,
                    ValueError,
                ) as exc:
                    _raise_generic_read_access_refusal(exc)
                    return RunGenericCycleSimulationProjection(
                        schema_version="policyos.runtime.run_generic_cycle_simulation_projection.v4",
                        run_id=run_id,
                        artifact_status="resolved",
                        source_ref=ref,
                        source_content_hash=compiled.content_hash,
                        n4_source_ref=source_ref,
                        n4_source_status="not_established",
                        n4_source_limitation_code=(
                            "candidate_source_attempt_replay_not_established"
                        ),
                        credal_source_attempt_ref=attempt_ref,
                        credal_source_status="not_established",
                        credal_source_limitation_code=(
                            "candidate_source_attempt_replay_not_established"
                        ),
                        child_profile_status="not_established",
                        child_profile_limitation_code=(
                            "candidate_source_attempt_replay_not_established"
                        ),
                        n5_limitation_code="candidate_source_attempt_replay_not_established",
                        recursive_cycle_checkpoint=checkpoint,
                        limitation_code="candidate_source_attempt_replay_not_established",
                        **n6_history_fields,
                    )
        limitation = (
            compiled.generic_n4_child_profile_limitation_code
            or "generic_n4_child_profile_set_not_established"
        )
        return RunGenericCycleSimulationProjection(
            schema_version="policyos.runtime.run_generic_cycle_simulation_projection.v3",
            run_id=run_id,
            artifact_status="resolved",
            source_ref=ref,
            source_content_hash=compiled.content_hash,
            n4_source_ref=compiled.n4_recursive_source_ref,
            n4_source_status="not_established",
            n4_source_limitation_code="generic_n4_source_not_replayed",
            parent_context_job_ref=(
                compiled.generic_cycle_simulation_handoff.context_job_ref
                if compiled.generic_cycle_simulation_handoff is not None
                else None
            ),
            parent_profile_ref=(
                compiled.generic_cycle_simulation_handoff.profile_ref
                if compiled.generic_cycle_simulation_handoff is not None
                else None
            ),
            parent_profile_id=(
                compiled.generic_cycle_simulation_handoff.profile.profile_id
                if compiled.generic_cycle_simulation_handoff is not None
                else None
            ),
            child_profile_family_ref=(
                compiled.generic_cycle_simulation_handoff.n4_child_profile_family_ref
                if compiled.generic_cycle_simulation_handoff is not None
                else None
            ),
            child_profile_set_ref=compiled.n4_child_profile_set_ref,
            child_profile_status="not_established",
            child_profile_limitation_code=limitation,
            n5_limitation_code="generic_n4_child_profile_set_not_established",
            recursive_cycle_checkpoint=checkpoint,
            limitation_code=limitation,
            **n6_history_fields,
        )

    parent_handoff = compiled.generic_cycle_simulation_handoff
    set_ref = compiled.n4_child_profile_set_ref
    source_ref = compiled.n4_recursive_source_ref
    if (
        parent_handoff is None
        or (set_ref is None and not root_only)
        or source_ref is None
        or compiled.n4_recursive_source_job_id is None
        or compiled.n4_recursive_source_run_id is None
        or compiled.n4_recursive_source_tenant_id != tenant_id
        or compiled.n4_recursive_source_cell_id != cell_id
        or parent_handoff.job_id != compiled.n4_recursive_source_job_id
        or parent_handoff.run_id != compiled.n4_recursive_source_run_id
        or parent_handoff.tenant_id != tenant_id
        or parent_handoff.cell_id != cell_id
        or parent_handoff.profile.profile_id != compiled.n4_recursive_source_profile_config_ref
        or parent_handoff.context_job_ref != compiled.n4_recursive_source_context_job_ref
        or parent_handoff.profile.profile_selection_kind != "problem"
        or parent_handoff.profile.profile_selection_ref
        != compiled.n4_recursive_source_profile_selection_ref
        or compiled.n4_child_profile_status != "not_attempted"
    ):
        if limited_history_refusal is not None:
            return limited_history_refusal
        return RunGenericCycleSimulationProjection(
            schema_version="policyos.runtime.run_generic_cycle_simulation_projection.v3",
            run_id=run_id,
            artifact_status="resolved",
            source_ref=ref,
            source_content_hash=compiled.content_hash,
            n4_source_ref=source_ref,
            n4_source_status="not_established",
            n4_source_limitation_code="generic_n4_source_compiled_binding_mismatch",
            parent_context_job_ref=parent_handoff.context_job_ref if parent_handoff else None,
            parent_profile_ref=parent_handoff.profile_ref if parent_handoff else None,
            parent_profile_id=parent_handoff.profile.profile_id if parent_handoff else None,
            child_profile_family_ref=(
                parent_handoff.n4_child_profile_family_ref if parent_handoff else None
            ),
            child_profile_set_ref=set_ref,
            child_profile_status="not_established",
            child_profile_limitation_code="generic_n4_source_compiled_binding_mismatch",
            n5_limitation_code="generic_n4_source_compiled_binding_mismatch",
            recursive_cycle_checkpoint=checkpoint,
            limitation_code="generic_n4_source_compiled_binding_mismatch",
            **n6_history_fields,
        )

    generic_owner = GenericCycleSimulationAdmissionOwner(profiles=(), store=store)
    context_owner = CycleSubstrateContextArtifactOwner(store=store)
    source_repository = GenerationSourceRepository(store)
    history_owner = RecursiveLeafContextOwner(
        store=store,
        context_owner=context_owner,
        admission_owner=None,
        generic_admission_owner=generic_owner,
    )
    try:
        parent_context = context_owner.resolve_historical_job_artifact(
            parent_handoff.context_job_ref,
            problem=compiled.design_problem,
            expected_job_id=parent_handoff.job_id,
            expected_run_id=parent_handoff.run_id,
            expected_tenant_id=tenant_id,
            expected_cell_id=cell_id,
        )
        if parent_context.context != parent_handoff.context:
            raise ValueError("generic_parent_context_history_mismatch")
        generic_owner.resolve_profile_historical(
            parent_handoff.profile_ref,
            expected_profile=parent_handoff.profile,
            job_id=parent_handoff.job_id,
            run_id=parent_handoff.run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        if root_only:
            root_node_ref = "design-problem://" + cycle_job_design_problem_ref(
                compiled.design_problem
            ).removeprefix("sha256:")
            nodes = tuple(compiled.recursive_run.nodes)
            if (
                len(nodes) != 1
                or not isinstance(nodes[0], RecursiveCycleNode)
                or nodes[0].node_ref != root_node_ref
                or nodes[0].parent_ref is not None
                or nodes[0].child_refs
                or nodes[0].leaf_context_ref is not None
            ):
                raise ValueError("generic_root_leaf_denominator_mismatch")
            source = source_repository.load(
                source_ref,
                run_id=compiled.n4_recursive_source_run_id,
                expected_run_id=parent_handoff.run_id,
                expected_job_id=parent_handoff.job_id,
                expected_tenant_id=tenant_id,
                expected_cell_id=cell_id,
                context_job_ref=parent_handoff.context_job_ref,
                profile_ref=parent_handoff.profile_ref,
                n4_child_profile_family_ref=None,
            )
            if (
                source.problem != compiled.design_problem
                or source.cycle_index != 0
                or source.cycle_substrate_context != parent_handoff.context
                or source.generation_result.status != "generated"
            ):
                raise ValueError("generic_root_source_binding_mismatch")
            child_rows = {}
            expected_child_nodes = {root_node_ref}
            resolved_child_bindings = ()
        else:
            family = history_owner.load_n4_child_profile_set(
                set_ref,
                expected_job_id=parent_handoff.job_id,
                expected_run_id=parent_handoff.run_id,
                expected_tenant_id=tenant_id,
                expected_cell_id=cell_id,
                expected_parent_handoff=parent_handoff,
                source_repository=source_repository,
            )
            if (
                family.source_ref != source_ref
                or family.parent_problem != compiled.design_problem
                or family.parent_problem_ref != compiled.design_problem_ref
                or family.n4_child_profile_family_ref != parent_handoff.n4_child_profile_family_ref
                or family.authority_purpose != "cycle_input_candidate_only"
            ):
                raise ValueError("generic_n4_child_profile_set_compiled_binding_mismatch")
            child_rows = {row.node_ref: row for row in family.children}
            if len(child_rows) != len(family.children):
                raise ValueError("generic_child_profile_set_duplicate_node")
            source = source_repository.load(
                family.source_ref,
                run_id=family.source_run_id,
                expected_run_id=parent_handoff.run_id,
                expected_job_id=parent_handoff.job_id,
                expected_tenant_id=parent_handoff.tenant_id,
                expected_cell_id=parent_handoff.cell_id,
                context_job_ref=family.parent_handoff.context_job_ref,
                profile_ref=family.parent_handoff.profile_ref,
                n4_child_profile_family_ref=parent_handoff.n4_child_profile_family_ref,
            )
            derived = derive_n4_candidate_child_problems(
                family.parent_problem,
                source.generation_result,
                model_id=source.generation_result.model_id,
            )
            # ``load_n4_child_profile_set`` already derives and replays the exact source
            # children. This second set comparison prevents compiled graph rows from
            # becoming the source of their own denominator.
            expected_child_nodes = {
                "design-problem://"
                + cycle_job_design_problem_ref(child.problem).removeprefix("sha256:")
                for child in derived
            }
            root_node_ref = "design-problem://" + cycle_job_design_problem_ref(
                compiled.design_problem
            ).removeprefix("sha256:")
            if set(child_rows) != expected_child_nodes:
                raise ValueError("generic_child_profile_set_source_denominator_mismatch")
            nodes = tuple(compiled.recursive_run.nodes)
            if len({node.node_ref for node in nodes}) != len(nodes):
                raise ValueError("generic_recursive_graph_duplicate_node")
            _require_generic_recursive_root_child_denominator(
                nodes=nodes,
                root_node_ref=root_node_ref,
                expected_child_nodes=expected_child_nodes,
            )
            resolved_child_bindings = tuple(
                RunGenericCycleSimulationChildProfileBinding(
                    node_ref=row.node_ref,
                    design_problem_ref=cycle_job_design_problem_ref(row.problem),
                    source_ref=row.source_ref,
                    source_result_ref=row.source_result_ref,
                    source_atom_refs=row.source_atom_refs,
                    semantic_ref=row.semantic_ref,
                    context_job_ref=row.handoff.context_job_ref,
                    profile_ref=row.handoff.profile_ref,
                    profile_id=row.handoff.profile.profile_id,
                    profile_selection_ref=row.handoff.profile.profile_selection_ref,
                    historical_binding_status="resolved",
                )
                for row in family.children
            )
    except (
        CanonicalProfileRefusalError,
        OSError,
        RuntimeDependencyError,
        RuntimeError,
        TypeError,
        ValueError,
    ) as exc:
        if isinstance(exc, CanonicalProfileRefusalError) and exc.code not in {
            "canon_profile_raw_manifest_unavailable",
            "canon_profile_typed_manifest_unavailable",
            "canon_profile_payload_unavailable",
        }:
            raise
        _raise_generic_read_access_refusal(exc)
        if _n4_source_replays is not None and not (
            type(exc) is ValueError
            and str(exc) == "generation_source_native_history_owner_unavailable"
        ):
            _n4_source_replays[artifact_ref_identity_key(source_ref)] = None
        if limited_history_refusal is not None:
            return limited_history_refusal
        return RunGenericCycleSimulationProjection(
            schema_version="policyos.runtime.run_generic_cycle_simulation_projection.v3",
            run_id=run_id,
            artifact_status="resolved",
            source_ref=ref,
            source_content_hash=compiled.content_hash,
            n4_source_ref=source_ref,
            n4_source_status="not_established",
            n4_source_limitation_code="generic_n4_source_reference_not_established",
            parent_context_job_ref=parent_handoff.context_job_ref,
            parent_profile_ref=parent_handoff.profile_ref,
            parent_profile_id=parent_handoff.profile.profile_id,
            child_profile_family_ref=parent_handoff.n4_child_profile_family_ref,
            child_profile_set_ref=set_ref,
            child_profile_status="not_established",
            child_profile_limitation_code="generic_n4_child_profile_set_reference_not_established",
            n5_limitation_code="generic_n4_child_profile_set_reference_not_established",
            recursive_cycle_checkpoint=checkpoint,
            limitation_code="generic_n4_child_profile_set_reference_not_established",
            **n6_history_fields,
        )

    if _n4_source_replays is not None:
        _n4_source_replays[artifact_ref_identity_key(source_ref)] = source

    observations: list[RunGenericCycleSimulationN5Observation] = []
    n5_limitations: set[str] = set()
    nodes_by_ref = {node.node_ref: node for node in nodes}
    attempt_rows: list[RunCandidateEvaluationAttemptProjection] = []
    attempt_limitation: str | None = None
    context_history_by_node: dict[str, Any] = {}
    for node in nodes:
        if (
            not isinstance(node, RecursiveCycleNode)
            or node.cycle_run is None
            or not any(
                summary.evaluation_attempt is not None
                for summary in node.cycle_run.candidate_summaries
            )
        ):
            continue
        initial_problem = (
            compiled.design_problem
            if node.node_ref == root_node_ref
            else child_rows[node.node_ref].problem
            if node.node_ref in child_rows
            else None
        )
        history = None
        if initial_problem is not None:
            history = resolve_generation_cycle_run_context_history(
                node.cycle_run,
                context_owner=context_owner,
                initial_problem=initial_problem,
                expected_job_id=parent_handoff.job_id,
                expected_run_id=parent_handoff.run_id,
                expected_tenant_id=parent_handoff.tenant_id,
                expected_cell_id=parent_handoff.cell_id,
            )
            context_history_by_node[node.node_ref] = history
        rows, limitation = _candidate_evaluation_attempt_projection(
            node_ref=node.node_ref,
            cycle_run=node.cycle_run,
            context_history=history,
        )
        attempt_rows.extend(rows)
        attempt_limitation = attempt_limitation or limitation
    for node_ref in sorted(expected_child_nodes):
        try:
            node = nodes_by_ref.get(node_ref)
            if not isinstance(node, RecursiveCycleNode) or node.cycle_run is None:
                # Keep a typed limitation for failed, pending, or missing
                # siblings while preserving observations already replayed.
                n5_limitations.add("generic_n5_sibling_checkpoint_not_established")
                continue
            binding = child_rows.get(node_ref)
            binding_problem = compiled.design_problem if root_only else binding.problem
            binding_handoff = parent_handoff if root_only else binding.handoff
            binding_selection = None if root_only else binding.selection
            child_source_run_id = _generation_source_run_id(binding_problem)
            if node.cycle_run.run_id != child_source_run_id:
                raise ValueError("generic_n5_child_source_run_identity_mismatch")
            history_projection = context_history_by_node.get(node_ref)
            if history_projection is None:
                history_projection = resolve_generation_cycle_run_context_history(
                    node.cycle_run,
                    context_owner=context_owner,
                    initial_problem=binding_problem,
                    expected_job_id=parent_handoff.job_id,
                    expected_run_id=parent_handoff.run_id,
                    expected_tenant_id=parent_handoff.tenant_id,
                    expected_cell_id=parent_handoff.cell_id,
                )
            if history_projection.status != "resolved":
                n5_limitations.add("generation_cycle_context_history_not_established")
                continue
            history_by_index = {row.cycle_index: row for row in history_projection.bindings}
            for cycle in node.cycle_run.cycles:
                simulation = cycle.simulation
                generic_refs = (
                    simulation.generic_n4_source_ref,
                    simulation.generic_context_job_ref,
                    simulation.generic_profile_ref,
                    simulation.generic_n4_child_profile_family_ref,
                    simulation.generic_n4_child_profile_set_ref,
                    simulation.generic_n5_input_ref,
                    simulation.generic_n5_execution_ref,
                    simulation.generic_profile_selection_ref,
                )
                if not any(value is not None for value in generic_refs):
                    n5_limitations.add("generic_n5_observation_not_emitted")
                    continue
                optional_ref_indices = {6, 3, 4} if root_only else {6}
                if any(
                    value is None
                    for index, value in enumerate(generic_refs)
                    if index not in optional_ref_indices
                ):
                    raise ValueError("generic_n5_compiled_lineage_incomplete")
                (
                    cycle_source_ref,
                    cycle_context_ref,
                    cycle_profile_ref,
                    cycle_family_ref,
                    cycle_set_ref,
                    input_ref,
                    execution_ref,
                    selection_ref,
                ) = generic_refs
                history_binding = history_by_index.get(cycle.cycle_index)
                if history_binding is None:
                    raise ValueError("generic_n5_cycle_context_history_binding_missing")
                if cycle.cycle_index == 0 and (
                    artifact_ref_identity_key(history_binding.context_job_ref)
                    != artifact_ref_identity_key(binding_handoff.context_job_ref)
                    or history_binding.context.content_hash != binding_handoff.context.content_hash
                ):
                    raise ValueError("generic_n5_cycle_initial_context_binding_mismatch")
                if (
                    cycle.design_problem_ref != cycle_job_design_problem_ref(binding_problem)
                    or cycle_context_ref is None
                    or artifact_ref_identity_key(cycle_context_ref)
                    != artifact_ref_identity_key(history_binding.context_job_ref)
                    or cycle_profile_ref != binding_handoff.profile_ref
                    or cycle_family_ref != parent_handoff.n4_child_profile_family_ref
                    or cycle_set_ref != set_ref
                    or selection_ref
                    != (
                        binding_handoff.profile.profile_selection_ref
                        if root_only
                        else binding_selection.profile_selection_ref
                    )
                ):
                    raise ValueError("generic_n5_compiled_child_binding_mismatch")
                if cycle.design_problem_basis_ref != cycle_job_design_problem_ref(
                    history_binding.problem
                ):
                    raise ValueError("generic_n5_cycle_problem_basis_mismatch")
                expected_child_selection = (
                    None
                    if root_only
                    else generic_owner._rebind_child_selection_for_problem(
                        child_selection=binding_selection,
                        problem=history_binding.problem,
                        profile=binding_handoff.profile,
                    )
                )
                cycle_source = source_repository.load(
                    cycle_source_ref,
                    run_id=child_source_run_id,
                    expected_run_id=parent_handoff.run_id,
                    expected_job_id=parent_handoff.job_id,
                    expected_tenant_id=parent_handoff.tenant_id,
                    expected_cell_id=parent_handoff.cell_id,
                    context_job_ref=history_binding.context_job_ref,
                    profile_ref=cycle_profile_ref,
                    n4_child_profile_family_ref=parent_handoff.n4_child_profile_family_ref,
                )
                if (
                    cycle_source.problem != history_binding.problem
                    or cycle_source.cycle_index != cycle.cycle_index
                    or cycle_source.cycle_substrate_context is None
                    or cycle_source.cycle_substrate_context.content_hash
                    != history_binding.context.content_hash
                    or not generic_owner.context_matches_profile(
                        history_binding.context,
                        binding_handoff.profile,
                        history_binding.problem,
                    )
                ):
                    raise ValueError("generic_n5_cycle_source_context_history_mismatch")
                if (
                    root_only
                    and cycle.cycle_index == 0
                    and (
                        cycle_source.generation_result != source.generation_result
                        or cycle_source.trinity_bundle != source.trinity_bundle
                    )
                ):
                    raise ValueError("generic_root_prefetched_source_mismatch")
                source_candidates = tuple(
                    candidate
                    for candidate in cycle_source.generation_result.candidates
                    if candidate.candidate_id == simulation.candidate_id
                )
                if len(source_candidates) != 1:
                    raise ValueError("generic_n5_cycle_candidate_source_mismatch")
                outcome_variable = _value_outcome_variable(
                    source_candidates[0], history_binding.problem
                )
                if outcome_variable is None or simulation.status not in {
                    "joint_simulated",
                    "simulation_blocked",
                }:
                    raise ValueError("generic_n5_cycle_candidate_outcome_not_established")
                n5_expectation = GenericN5ExecutionJoinExpectation(
                    input_ref=input_ref,
                    result_ref=simulation.simulation_result_ref,
                    model_input_obligation_set_ref=simulation.model_input_obligation_set_ref,
                    status=simulation.status,
                    n4_source_ref=cycle_source_ref,
                    context_job_ref=history_binding.context_job_ref,
                    profile_ref=binding_handoff.profile_ref,
                    child_family_ref=parent_handoff.n4_child_profile_family_ref,
                    child_set_ref=set_ref,
                    profile_selection_ref=selection_ref,
                    profile=binding_handoff.profile,
                    child_selection=expected_child_selection,
                    design_problem_ref=cycle.design_problem_basis_ref,
                    outcome_variable=outcome_variable,
                    cycle_index=cycle.cycle_index,
                    candidate_id=simulation.candidate_id,
                    candidate_atom_hash=source_candidates[0].atom.content_hash,
                    world_model_record_content_hash=(
                        history_binding.context.world_model_record.content_hash
                    ),
                    job_id=parent_handoff.job_id,
                    run_id=parent_handoff.run_id,
                    source_run_id=child_source_run_id,
                    tenant_id=parent_handoff.tenant_id,
                    cell_id=parent_handoff.cell_id,
                )
                selected_catalog_source = getattr(control_service, "catalog_serving_source", None)
                obligation_ref = simulation.model_input_obligation_set_ref
                routing_ref = cycle.model_input_routing_report_ref
                model_input_routing = None
                if (
                    simulation.status == "simulation_blocked"
                    and obligation_ref is not None
                    and routing_ref is not None
                ):
                    join, input_basis = (
                        generic_owner.resolve_n5_execution_join_with_program_graph_input_basis(
                            execution_ref, expected=n5_expectation
                        )
                    )
                    n5_replay = None
                    model_input_routing = _generic_model_input_routing_projection(
                        store=store,
                        obligation_set_ref=obligation_ref,
                        report_ref=routing_ref,
                        selected_basis=input_basis if join.status == "resolved" else None,
                        catalog_serving_source=selected_catalog_source,
                        tenant_id=tenant_id,
                        cell_id=cell_id,
                    )
                else:
                    join, n5_replay = generic_owner.resolve_n5_execution_join_with_result(
                        execution_ref, expected=n5_expectation
                    )
                if join.code in {
                    "generic_n5_input_scope_refused",
                    "generic_n5_execution_scope_refused",
                }:
                    raise ArtifactOwnershipError("generic selected N5 scope mismatch")
                if join.status != "resolved":
                    # Preserve only the independently checked candidate result;
                    # a known invalid or mismatching join refuses that row alone.
                    conflict = join.status in {"invalid", "mismatch"}
                    result_ref = simulation.simulation_result_ref
                    candidate_result = None
                    candidate_blockers: tuple[str, ...] = ()
                    if not conflict and result_ref is not None:
                        candidate_manifest = _generic_selected_result_manifest(
                            store, result_ref, tenant_id=tenant_id, cell_id=cell_id
                        )
                        candidate_selected_ref = artifact_ref_for_manifest(candidate_manifest)
                        source_candidate = source_candidates[0]
                        atoms = tuple(getattr(source_candidate, "intervention_atoms", ()) or ())
                        if not atoms:
                            atoms = (source_candidate.atom,)
                        candidate_result = load_joint_simulation_result(
                            candidate_selected_ref,
                            store=store,
                            expected_world_model_record_content_hash=(
                                history_binding.context.world_model_record.content_hash
                            ),
                            expected_atom_ids=tuple(atom.intervention_id for atom in atoms),
                            expected_selected_outcomes=(outcome_variable,),
                        )
                        if candidate_result.receipt.payload_hash != simulation.simulation_ref:
                            raise ValueError("generic_n5_candidate_receipt_binding_mismatch")
                        candidate_status, candidate_blockers = _joint_simulation_port_outcome(
                            candidate_result
                        )
                        if candidate_status != simulation.status:
                            raise ValueError("generic_n5_candidate_status_binding_mismatch")
                    if (
                        not conflict
                        and simulation.status == "joint_simulated"
                        and candidate_result is None
                    ):
                        raise ValueError("generic_n5_candidate_result_unavailable")
                    limitation = (
                        "n5_execution_request_provenance_conflict"
                        if conflict
                        else "n5_execution_request_provenance_not_established"
                    )
                    row_status = "simulation_blocked" if conflict else simulation.status
                    value_port = cycle.value_port
                    n8_status = (
                        "value_blocked"
                        if conflict
                        else value_port.status
                        if value_port.status == "value_conditional"
                        else "value_pending_n8"
                    )
                    n8_fields = (
                        _n8_interaction_qualification_fields(
                            value_port, include_status=False, n5_result=candidate_result
                        )
                        if n8_status == "value_conditional"
                        else {}
                    )
                    result_body_status = (
                        "not_established" if result_ref is not None else "not_applicable"
                    )
                    observations.append(
                        RunGenericCycleSimulationN5Observation(
                            node_ref=node_ref,
                            design_problem_ref=cycle.design_problem_ref,
                            cycle_index=cycle.cycle_index,
                            candidate_id=simulation.candidate_id,
                            status=row_status,
                            simulation_result_ref=result_ref,
                            simulation_result_body_status=result_body_status,
                            simulation_result_body_limitation_code=(
                                "generic_n5_result_body_request_binding_not_established"
                                if result_ref is not None
                                else None
                            ),
                            n4_source_ref=cycle_source_ref,
                            context_job_ref=history_binding.context_job_ref,
                            profile_ref=binding_handoff.profile_ref,
                            child_profile_family_ref=parent_handoff.n4_child_profile_family_ref,
                            child_profile_set_ref=set_ref,
                            n5_input_ref=input_ref,
                            n5_execution_ref=execution_ref,
                            model_input_routing=model_input_routing,
                            n5_owner_join_status=join.status,
                            n5_owner_join_limitation_code=join.code,
                            n5_request_binding_status="not_established",
                            profile_selection_ref=selection_ref,
                            atom_ids=tuple(candidate_result.atom_ids) if candidate_result else (),
                            selected_outcomes=(
                                tuple(candidate_result.selected_outcomes)
                                if candidate_result
                                else ()
                            ),
                            world_model_record_content_hash=(
                                history_binding.context.world_model_record.content_hash
                            ),
                            authority_blockers=_n5_interaction_projection_blockers(
                                candidate_result,
                                tuple(
                                    dict.fromkeys(
                                        (
                                            *simulation.authority_blockers,
                                            *candidate_blockers,
                                            limitation,
                                        )
                                    )
                                ),
                            ),
                            n8_status=n8_status,
                            candidate_value_method=(
                                RunCandidateValueMethodProjection(
                                    status="not_established",
                                    limitation_codes=(
                                        "candidate_value_method_n5_execution_not_established",
                                    ),
                                )
                                if n8_status == "value_conditional"
                                and (
                                    value_port.candidate_value_method_ref is not None
                                    or value_port.candidate_value_method_limitation_code is not None
                                )
                                else None
                            ),
                            n8_lineage_status="not_established",
                            n8_authority_blockers=_n5_interaction_projection_blockers(
                                candidate_result,
                                tuple(
                                    dict.fromkeys(
                                        (
                                            *value_port.authority_blockers,
                                            *candidate_blockers,
                                            limitation,
                                        )
                                    )
                                ),
                            ),
                            n8_limitation_code=limitation,
                            n5_interaction_evidence=(
                                _n5_interaction_evidence_projection(candidate_result)
                            ),
                            **_n5_interaction_scope_fields(candidate_result),
                            **n8_fields,
                        )
                    )
                    n5_limitations.add(limitation)
                    continue
                execution = join.execution
                input_record = join.input_record
                if execution is None or input_record is None:
                    raise ValueError("generic_n5_execution_join_resolved_without_record")
                if input_record.child_selection != expected_child_selection:
                    raise ValueError("generic_n5_cycle_child_selection_rebind_mismatch")
                request_binding_status = (
                    "resolved"
                    if type(execution)
                    in {
                        GenericCycleSimulationN5ExecutionV3,
                        GenericCycleSimulationN5ExecutionV4,
                    }
                    and type(execution.request_binding) is GenericCycleSimulationN5RequestBindingV2
                    else "not_established"
                )
                request_content_hash = (
                    execution.request_binding.request_content_hash
                    if type(execution)
                    in {
                        GenericCycleSimulationN5ExecutionV3,
                        GenericCycleSimulationN5ExecutionV4,
                    }
                    and type(execution.request_binding) is GenericCycleSimulationN5RequestBindingV2
                    else None
                )
                resolved_result = None
                result_manifest = None
                result_body = None
                result_body_status: Literal["not_applicable", "resolved", "not_established"] = (
                    "not_applicable"
                )
                result_body_limitation_code: (
                    Literal[
                        "generic_n5_result_body_request_binding_not_established",
                        "generic_n5_result_body_selected_manifest_view_not_established",
                        "generic_n5_result_body_execution_not_successful",
                        "generic_n5_result_body_content_refused",
                    ]
                    | None
                ) = None
                blockers = tuple(simulation.authority_blockers)
                if execution.result_ref is not None:
                    result_body_status = "not_established"
                    result_manifest = _generic_selected_result_manifest(
                        store, execution.result_ref, tenant_id=tenant_id, cell_id=cell_id
                    )
                    expected_atom_ids = (
                        tuple(
                            atom.intervention_id
                            for atom in execution.request_binding.request.intervention_atoms
                        )
                        if request_binding_status == "resolved"
                        and type(execution) is GenericCycleSimulationN5ExecutionV3
                        else None
                    )
                    if n5_replay is not None:
                        resolved_result = n5_replay.result
                        result_request = n5_replay.request
                        if resolved_result.receipt.payload_hash != (
                            simulation.simulation_ref or ""
                        ):
                            raise ValueError("generic_n5_result_receipt_binding_mismatch")
                    else:
                        if execution.status == "joint_simulated":
                            raise ValueError("generic_n5_result_replay_not_established")
                        result_request = execution.request_binding.request
                        try:
                            resolved_result = load_joint_simulation_result(
                                artifact_ref_for_manifest(result_manifest),
                                store=store,
                                expected_world_model_record_content_hash=(
                                    input_record.profile.context_inputs.world_model_record.content_hash
                                ),
                                expected_atom_ids=expected_atom_ids,
                                expected_selected_outcomes=(input_record.outcome_variable,),
                                expected_request=result_request,
                                expected_receipt_payload_hash=simulation.simulation_ref or "",
                            )
                        except GenerationCycleError as exc:
                            if (
                                exc.code != "joint_simulation_result_trajectory_missing"
                                or execution.status != "simulation_blocked"
                                or simulation.status != "simulation_blocked"
                                or request_binding_status != "resolved"
                                or request_content_hash is None
                            ):
                                raise
                            try:
                                resolved_result = _load_unsupported_coupling_result(
                                    artifact_ref_for_manifest(result_manifest),
                                    store=store,
                                    expected_request=result_request,
                                    expected_receipt_payload_hash=simulation.simulation_ref or "",
                                )
                            except GenerationCycleError as unsupported_exc:
                                if unsupported_exc.code != (
                                    "joint_simulation_result_integrity_invalid"
                                ):
                                    raise
                                resolved_result = (
                                    _load_candidate_interrupted_joint_simulation_result(
                                        artifact_ref_for_manifest(result_manifest),
                                        store=store,
                                        expected_request=result_request,
                                        expected_receipt_payload_hash=simulation.simulation_ref
                                        or "",
                                        interruption="n5_physical_work_failed",
                                    )
                                )
                    if execution.status != "joint_simulated":
                        result_body_limitation_code = (
                            "generic_n5_result_body_execution_not_successful"
                        )
                    elif request_binding_status != "resolved":
                        result_body_limitation_code = (
                            "generic_n5_result_body_request_binding_not_established"
                        )
                    elif (
                        execution.result_ref.manifest_profile_sha256 is None
                        or result_manifest.artifact_schema is None
                    ):
                        result_body_limitation_code = (
                            "generic_n5_result_body_selected_manifest_view_not_established"
                        )
                    else:
                        try:
                            result_body = RunGenericCycleSimulationN5ResultBody.model_validate(
                                _build_candidate_simulation_result_payload(
                                    ref=execution.result_ref,
                                    manifest=result_manifest,
                                    result=resolved_result,
                                    authority_purpose="cycle_input_candidate_only",
                                    store=store,
                                    request=result_request,
                                )
                            )
                        except ValidationError:
                            # A malformed supplied projection is refused explicitly.
                            result_body_limitation_code = "generic_n5_result_body_content_refused"
                        else:
                            result_body_status = "resolved"
                    result_status, result_blockers = _joint_simulation_port_outcome(
                        resolved_result, request=result_request
                    )
                    blockers = _n5_interaction_projection_blockers(resolved_result, blockers)
                    if (
                        execution.status == "joint_simulated" and result_status != "joint_simulated"
                    ) or not set(result_blockers).issubset(blockers):
                        raise ValueError("generic_n5_result_execution_status_mismatch")
                elif simulation.status == "joint_simulated":
                    raise ValueError("generic_n5_result_reference_not_established")
                value_port = cycle.value_port
                numerical_result = resolved_result
                if resolved_result is not None and not resolved_result.trajectories:
                    if value_port.status != "value_blocked":
                        raise ValueError("generic_n8_value_without_numerical_result")
                    # Requested axes of a failed first call are not executed work.
                    numerical_result = None
                n8_resolved = False
                n8_value_ref = None
                n8_limitation = "generic_n8_conditional_projection_not_established"
                if value_port.status == "value_conditional":
                    if (
                        resolved_result is None
                        or value_port.candidate_id != simulation.candidate_id
                        or value_port.value_ref != str(execution.result_ref.artifact_id)
                        or value_port.evaluation_mode != "simulate_only"
                        or value_port.decision_grade != "low"
                        or value_port.world_model_record_content_hash
                        != input_record.profile.context_inputs.world_model_record.content_hash
                        or value_port.value_receipt is not None
                        or value_port.method_selection_receipt is not None
                        or "simulation_only_k_sim_not_world_evidence" not in blockers
                    ):
                        raise ValueError("generic_n8_conditional_consumer_binding_mismatch")
                    if request_binding_status == "resolved":
                        n8_resolved = True
                        n8_value_ref = value_port.value_ref
                        n8_limitation = None
                    else:
                        n8_limitation = "generic_n5_request_binding_not_established"
                elif value_port.authority_blockers:
                    n8_limitation = value_port.authority_blockers[0]
                history_key = (node_ref, cycle.cycle_index)
                limited = value_port.limited_research_outcome
                if (
                    history_key in pending_limited_history
                    and n8_resolved
                    and limited is not None
                    and limited.execution_ref == execution_ref
                    and limited.matches_reopened(
                        problem=history_binding.problem, join=join, replay=n5_replay
                    )
                    and PolicyGroundingPort()(
                        candidate=source_candidates[0],
                        problem=history_binding.problem,
                        cycle_index=cycle.cycle_index,
                        generation_result=cycle_source.generation_result,
                    )
                    == cycle.grounding
                ):
                    pending_limited_history.remove(history_key)
                from polisyos.runtime.quality.candidate_value_method import (
                    project_candidate_value_method,
                )
                from polisyos.runtime.quality.substrate_registry import run_catalog_source_call

                candidate_value_method = run_catalog_source_call(
                    selected_catalog_source,
                    project_candidate_value_method,
                    store=store,
                    record_ref=value_port.candidate_value_method_ref,
                    candidate=source_candidates[0],
                    problem=history_binding.problem,
                    simulation=simulation,
                    cycle_substrate_context=history_binding.context,
                    catalog_serving_source=selected_catalog_source,
                    limitation_code=value_port.candidate_value_method_limitation_code,
                    n5_expectation=n5_expectation,
                )
                observations.append(
                    RunGenericCycleSimulationN5Observation(
                        node_ref=node_ref,
                        design_problem_ref=cycle.design_problem_ref,
                        cycle_index=cycle.cycle_index,
                        candidate_id=simulation.candidate_id,
                        status=simulation.status,
                        candidate_value_method=candidate_value_method,
                        simulation_result_ref=execution.result_ref,
                        simulation_result_body=result_body,
                        simulation_result_body_status=result_body_status,
                        simulation_result_body_limitation_code=result_body_limitation_code,
                        n4_source_ref=cycle_source_ref,
                        context_job_ref=history_binding.context_job_ref,
                        profile_ref=binding_handoff.profile_ref,
                        child_profile_family_ref=parent_handoff.n4_child_profile_family_ref,
                        child_profile_set_ref=set_ref,
                        n5_input_ref=input_ref,
                        n5_execution_ref=execution_ref,
                        model_input_routing=model_input_routing,
                        n5_owner_join_status="resolved",
                        n5_request_binding_status=request_binding_status,
                        n5_request_content_hash=request_content_hash,
                        profile_selection_ref=selection_ref,
                        atom_ids=(
                            tuple(resolved_result.atom_ids) if resolved_result is not None else ()
                        ),
                        selected_outcomes=(
                            tuple(resolved_result.selected_outcomes)
                            if resolved_result is not None
                            else ()
                        ),
                        world_model_record_content_hash=(execution.world_model_record_content_hash),
                        authority_blockers=_n5_interaction_projection_blockers(
                            resolved_result, blockers
                        ),
                        n8_status=value_port.status,
                        n8_lineage_status="resolved" if n8_resolved else "not_established",
                        n8_value_ref=n8_value_ref,
                        n8_authority_blockers=_n5_interaction_projection_blockers(
                            resolved_result, tuple(value_port.authority_blockers)
                        ),
                        n8_limitation_code=n8_limitation,
                        n5_interaction_evidence=(
                            _n5_interaction_evidence_projection(numerical_result)
                        ),
                        **_n5_interaction_scope_fields(numerical_result),
                        **_n8_interaction_qualification_fields(
                            value_port,
                            include_status=False,
                            n5_result=numerical_result,
                        ),
                    )
                )
        except CanonicalProfileRefusalError as exc:
            _raise_generic_read_access_refusal(exc)
            n5_limitations.add(
                "generic_n5_persisted_lineage_not_established"
                if exc.code
                in {
                    "canon_profile_raw_manifest_unavailable",
                    "canon_profile_typed_manifest_unavailable",
                    "canon_profile_payload_unavailable",
                }
                else "generic_n5_persisted_lineage_invalid"
            )
            continue
        except ValidationError as exc:
            # Keep a source-resolved but structurally incoherent current scope
            # distinct from an absent/unreadable N5 lineage.
            n5_limitations.add(
                "generic_n5_interaction_scope_not_established"
                if _is_n5_interaction_scope_validation_error(exc)
                else "generic_n5_persisted_lineage_not_established"
            )
            continue
        except (OSError, RuntimeDependencyError, RuntimeError, TypeError, ValueError) as exc:
            _raise_generic_read_access_refusal(exc)
            # Preserve each sibling that independently replayed. The recursive
            # checkpoint carries the failed sibling's exact terminal state.
            n5_limitations.add("generic_n5_persisted_lineage_not_established")
            continue

    n5_limitation = _generic_n5_limitation(n5_limitations)
    parent_fields: dict[str, Any] = {}
    parent_node = nodes_by_ref.get(root_node_ref)
    if isinstance(parent_node, RecursiveCycleNode) and parent_node.joint_simulation is not None:
        parent_fields = {
            "joint_parent_status": "not_established",
            "joint_parent_limitation_code": "generic_joint_parent_result_not_established",
        }
        try:
            parent_result_ref = parent_node.joint_simulation_ref
            if parent_result_ref is None:
                raise FileNotFoundError("generic_joint_parent_result_missing")
            parent_manifest = _generic_selected_result_manifest(
                store, parent_result_ref, tenant_id=tenant_id, cell_id=cell_id
            )
            parent_selected_ref = artifact_ref_for_manifest(parent_manifest)
            parent_result = load_joint_simulation_result(
                parent_selected_ref,
                store=store,
                expected_world_model_record_content_hash=(
                    parent_handoff.profile.context_inputs.world_model_record.content_hash
                ),
                expected_atom_ids=tuple(parent_node.joint_simulation.atom_ids),
                expected_selected_outcomes=tuple(parent_node.joint_simulation.selected_outcomes),
            )
            if parent_result.model_dump(mode="json") != parent_node.joint_simulation.model_dump(
                mode="json"
            ):
                raise ValueError("generic_joint_parent_compiled_result_mismatch")
            parent_status, parent_blockers = _joint_simulation_port_outcome(parent_result)
            selection_fields = _parent_joint_candidate_selection_projection(
                store=store,
                compiled=compiled,
                node=parent_node,
                request=parent_node.joint_simulation_request,
                root_n4_source=source,
            )
            # This scoped selection is a numerical candidate; the serialized
            # parent request is not independent execution-producer provenance.
            scope_limitation = (
                "parent_joint_coupling_evidence_not_established"
                if parent_node.joint_simulation_request is not None
                and parent_node.joint_simulation_request.coupling_graph is None
                else "parent_joint_request_binding_not_established"
            )
            if parent_node.joint_simulation_request is None:
                raise _GenericParentNotEstablishedError("generic_joint_parent_request_missing")
            candidate_value = _consume_parent_joint_candidate_n8(
                candidate_id="joint-candidate:"
                + parent_node.joint_candidate_selection.content_hash,
                request=parent_node.joint_simulation_request,
                result_ref=parent_selected_ref,
                result=parent_result,
                problem=compiled.design_problem,
                artifact_store=store,
                **(
                    {
                        "authored_selection": parent_node.joint_candidate_selection,
                        "authored_parent_handoff": parent_handoff,
                        "authored_admission_owner": generic_owner,
                    }
                    if isinstance(
                        parent_node.joint_candidate_selection, ParentJointCandidateSelectionV3
                    )
                    else {}
                ),
            )
            if candidate_value.status != "value_conditional":
                raise _GenericParentNotEstablishedError(
                    "generic_joint_parent_n8_candidate_not_established"
                )
            parent_row = RunCandidateSimulationN5Observation(
                node_ref=parent_node.node_ref,
                design_problem_ref=parent_node.design_problem_ref,
                candidate_id=candidate_value.candidate_id,
                atom_ids=tuple(parent_result.atom_ids),
                selected_outcomes=tuple(parent_result.selected_outcomes),
                status=parent_status,
                simulation_ref=parent_result.receipt.payload_hash,
                simulation_result_ref=parent_selected_ref,
                world_model_record_content_hash=parent_result.world_model_record_content_hash,
                k_world_ref_before=parent_result.world_model_record_content_hash,
                k_world_ref_after=parent_result.world_model_record_content_hash,
                authority_blockers=parent_blockers,
                n5_interaction_evidence=_n5_interaction_evidence_projection(parent_result),
                n8_status=candidate_value.status,
                n8_candidate_value_ref=candidate_value.value_ref,
                n8_candidate_decision_grade=candidate_value.decision_grade,
                n8_numeric_interaction=candidate_value.numeric_interaction,
                n8_numeric_interaction_basis=candidate_value.numeric_interaction_basis,
                n8_interaction_sampling_status=candidate_value.interaction_sampling_status,
                n8_joint_scope_status="not_established",
                n8_joint_scope_limitation_code=scope_limitation,
                n8_authority_blockers=tuple(
                    dict.fromkeys((*candidate_value.authority_blockers, scope_limitation))
                ),
                **_n5_interaction_scope_fields(parent_result),
                **selection_fields,
            )
        except CanonicalProfileRefusalError as exc:
            _raise_generic_read_access_refusal(exc)
            parent_fields["joint_parent_limitation_code"] = (
                "generic_joint_parent_result_unavailable"
                if exc.code
                in {
                    "canon_profile_raw_manifest_unavailable",
                    "canon_profile_typed_manifest_unavailable",
                    "canon_profile_payload_unavailable",
                }
                else "generic_joint_parent_result_invalid"
            )
        except _GenericSelectedScopeNotEstablishedError:
            parent_fields["joint_parent_limitation_code"] = (
                "generic_joint_parent_scope_not_established"
            )
        except _GenericParentNotEstablishedError:
            pass
        except (OSError, RuntimeDependencyError, RuntimeError, TypeError, ValueError) as exc:
            _raise_generic_read_access_refusal(exc)
            code = getattr(exc, "code", None)
            if isinstance(exc, (OSError, RuntimeDependencyError)) or (
                code == "joint_simulation_result_unavailable"
            ):
                parent_fields["joint_parent_limitation_code"] = (
                    "generic_joint_parent_result_unavailable"
                )
            elif (code is None and isinstance(exc, (TypeError, ValueError))) or code in {
                "joint_simulation_result_integrity_invalid",
                "joint_simulation_result_execution_binding_invalid",
            }:
                parent_fields["joint_parent_limitation_code"] = (
                    "generic_joint_parent_result_invalid"
                )
        else:
            parent_fields = {
                "joint_parent_status": "resolved",
                "joint_parent_observations": (parent_row,),
            }

    if pending_limited_history and limited_history_refusal is not None:
        return limited_history_refusal
    return RunGenericCycleSimulationProjection(
        schema_version=(
            "policyos.runtime.run_generic_cycle_simulation_projection.v5"
            if parent_fields or any(row.n5_owner_join_status is not None for row in observations)
            else "policyos.runtime.run_generic_cycle_simulation_projection.v3"
        ),
        run_id=run_id,
        artifact_status="resolved",
        source_ref=ref,
        source_content_hash=compiled.content_hash,
        n4_source_ref=source_ref,
        n4_source_status="resolved",
        parent_context_job_ref=parent_handoff.context_job_ref,
        parent_profile_ref=parent_handoff.profile_ref,
        parent_profile_id=parent_handoff.profile.profile_id,
        child_profile_family_ref=parent_handoff.n4_child_profile_family_ref,
        child_profile_set_ref=set_ref,
        child_profile_status="not_established" if root_only else "resolved",
        child_profile_limitation_code=(
            compiled.generic_n4_child_profile_limitation_code if root_only else None
        ),
        child_profile_bindings=resolved_child_bindings,
        n5_observations=tuple(observations),
        candidate_evaluation_attempts=tuple(attempt_rows),
        candidate_evaluation_attempts_limitation_code=attempt_limitation,
        **parent_fields,
        n5_limitation_code=(
            n5_limitation or (None if observations else "generic_n5_observation_not_emitted")
        ),
        recursive_cycle_checkpoint=checkpoint,
        limitation_code=n5_limitation,
        **n6_history_fields,
    )


def _generic_acquisition_history_projection(
    projection: RunGenericCycleSimulationProjection,
    *,
    run_id: str,
    tenant_id: str | None,
    cell_id: str | None,
    store: Any,
    control_service: Any | None,
    _n4_source_replays: Mapping[tuple[str, str, str, str | None], GenerationSourceHandoff | None]
    | None = None,
) -> RunGenericCycleSimulationProjection:
    """Reuse canonical source facts for action history and public N4 status.

    Run-detail authorization and tenant access precede this read-only bridge.
    The per-call source readout comes only from the existing projection owner;
    an earlier path that never replayed N4 must ask that same source owner here.
    An unavailable source/history never removes verified numerical fields.
    """
    from polisyos.runtime.http.services.control.generation_cycle import (
        CompiledRecursiveGenerationCycleRun,
    )
    from polisyos.runtime.quality.generation_source import (
        GenerationSourceHandoff,
        GenerationSourceRepository,
    )
    from polisyos.runtime.quality.generic_simulation_admission import (
        GenericCycleNativeWorldContextHandoffV1,
        GenericCycleSimulationAdmissionOwner,
        GenericCycleSimulationContextHandoffV1,
    )

    values = {name: getattr(projection, name) for name in type(projection).model_fields}
    history = None
    limitation = "acquisition_n4_source_not_established"
    if projection.artifact_status == "resolved":
        values.update(
            n4_source_status="not_established",
            n4_source_limitation_code="generic_n4_source_reference_not_established",
        )
        try:
            selected_ref = projection.source_ref
            if (
                projection.run_id != run_id
                or selected_ref is None
                or selected_ref.kind != "runtime.compiled_recursive_generation_cycle"
                or selected_ref.media_type != "application/json"
                or selected_ref.manifest_profile_sha256 is None
            ):
                raise ValueError("generic_acquisition_history_compiled_selection_missing")
            compiled = CompiledRecursiveGenerationCycleRun.model_validate(
                read_core_json_artifact(
                    SelectedProfileVerificationReader(store), selected_ref
                ).value
            )
            if compiled.content_hash != projection.source_content_hash:
                raise ValueError("generic_acquisition_history_compiled_content_mismatch")
            handoff = compiled.generic_cycle_simulation_handoff
            source_ref = compiled.n4_recursive_source_ref
            if (
                type(handoff)
                not in {
                    GenericCycleSimulationContextHandoffV1,
                    GenericCycleNativeWorldContextHandoffV1,
                }
                or source_ref is None
                or source_ref.manifest_profile_sha256 is None
                or source_ref.kind != "runtime.generation_source_handoff"
                or projection.n4_source_ref is None
                or artifact_ref_identity_key(source_ref)
                != artifact_ref_identity_key(projection.n4_source_ref)
                or compiled.n4_recursive_source_job_id != handoff.job_id
                or compiled.n4_recursive_source_run_id != handoff.run_id
                or (compiled.n4_recursive_source_tenant_id, compiled.n4_recursive_source_cell_id)
                != (tenant_id, cell_id)
                or (handoff.tenant_id, handoff.cell_id) != (tenant_id, cell_id)
                or compiled.n4_recursive_source_context_job_ref != handoff.context_job_ref
                or compiled.n4_recursive_source_profile_config_ref != handoff.profile.profile_id
                or compiled.n4_recursive_source_profile_selection_ref
                != (
                    handoff.current_profile_selection_ref
                    if type(handoff) is GenericCycleNativeWorldContextHandoffV1
                    else handoff.profile.profile_selection_ref
                )
                or projection.parent_context_job_ref is None
                or artifact_ref_identity_key(projection.parent_context_job_ref)
                != artifact_ref_identity_key(handoff.context_job_ref)
                or projection.parent_profile_ref is None
                or artifact_ref_identity_key(projection.parent_profile_ref)
                != artifact_ref_identity_key(handoff.profile_ref)
                or projection.parent_profile_id != handoff.profile.profile_id
            ):
                raise ValueError("generic_acquisition_history_n4_scope_mismatch")
            source_key = artifact_ref_identity_key(source_ref)
            already_replayed = _n4_source_replays is not None and source_key in _n4_source_replays
            source = _n4_source_replays[source_key] if already_replayed else None
            if not already_replayed:
                native_owner = getattr(
                    control_service, "_generic_cycle_simulation_admission_owner", None
                )
                if not (
                    type(native_owner) is GenericCycleSimulationAdmissionOwner
                    and native_owner.store is store
                    and native_owner._native_action_control_store is not None
                    and native_owner._native_action_event_log is not None
                ):
                    native_owner = None
                source = GenerationSourceRepository(store, native_world_owner=native_owner).load(
                    source_ref,
                    run_id=handoff.run_id,
                    expected_run_id=handoff.run_id,
                    expected_job_id=handoff.job_id,
                    expected_tenant_id=tenant_id,
                    expected_cell_id=cell_id,
                    context_job_ref=handoff.context_job_ref,
                    profile_ref=handoff.profile_ref,
                    n4_child_profile_family_ref=(
                        None
                        if type(handoff) is GenericCycleNativeWorldContextHandoffV1
                        else handoff.n4_child_profile_family_ref
                    ),
                )
            if source is not None:
                if (
                    type(source) is not GenerationSourceHandoff
                    or source.problem != compiled.design_problem
                    or source.cycle_index != 0
                    or source.cycle_substrate_context != handoff.context
                ):
                    raise ValueError("generic_acquisition_history_n4_source_mismatch")
                values.update(n4_source_status="resolved", n4_source_limitation_code=None)
                rows, limitation, _current = _candidate_acquisition_history_projection(
                    compiled=compiled,
                    compiled_ref=selected_ref,
                    recursive_run=compiled.recursive_run,
                    store=store,
                    control_service=control_service,
                    core_run_id=run_id,
                    control_job_id=compiled.n4_recursive_source_job_id,
                    source_status="resolved",
                    tenant_id=tenant_id,
                    cell_id=cell_id,
                )
                if rows or limitation is None:
                    history = rows
        except CanonicalProfileRefusalError as exc:
            _raise_generic_read_access_refusal(exc)
            limitation = "acquisition_action_history_integrity_not_established"
        except (OSError, RuntimeDependencyError, RuntimeError, TypeError, ValueError) as exc:
            _raise_generic_read_access_refusal(exc)
            limitation = "acquisition_action_history_integrity_not_established"
    return RunGenericCycleSimulationProjection.model_validate(
        {
            **values,
            "acquisition_history": history,
            "acquisition_history_limitation_code": limitation,
        }
    )


def _model_input_use_actions_for_indexed_run(
    run: Any,
    *,
    store: Any,
    control_service: Any | None,
    window: RunInventoryWindow = RunInventoryWindow(),
) -> RunModelInputUseActionsProjection | None:
    """Discover exact action jobs without selecting a current use or exposing results.

    The completed NL source resolves the displayed Core run to the Control alias
    used by the existing result endpoint. Each locator additionally reconciles
    the action's immutable creation envelope, payload and persisted owner phase.
    Uncheckpointed or corrupt actions are omitted with a bounded scan limitation.
    Result reads still independently establish their ownership and authority.
    """
    from polisyos.runtime.http.services.control.run_lifecycle import ControlPlaneService
    from polisyos.runtime.http.services.control_plane_store import ControlJobRecord
    from polisyos.runtime.http.services.model_input_successor_action import (
        ModelInputSuccessorActionRequest,
        ModelInputUseActionCheckpoint,
    )
    from polisyos.runtime.quality.agent_action_authority import MODEL_INPUT_USE_ACTION_KIND
    from polisyos.runtime.quality.model_input_successor_selection import (
        read_model_input_use_action_phase,
    )

    details = run.details
    tenant_id, cell_id, source_job_id = (
        details.tenant_id,
        details.cell_id,
        details.control_job_id,
    )
    if (
        not tenant_id
        or not cell_id
        or not source_job_id
        or type(control_service) is not ControlPlaneService
        or control_service._artifact_store is not store
    ):
        return None
    database = control_service._control_store
    try:
        source_job = database.get_job(source_job_id)
        if (
            type(source_job) is not ControlJobRecord
            or source_job.job_id != source_job_id
            or source_job.kind != "natural_language_run"
            or source_job.state != "completed"
            or not source_job.run_id
        ):
            return None
        source_scope, _ = database._reconcile_control_job_creation_envelope(source_job)
        if (
            source_scope.status != "established"
            or source_scope.actor_authenticated is not True
            or (source_scope.tenant_id, source_scope.cell_id) != (tenant_id, cell_id)
        ):
            return None
        source = control_service.resolve_completed_control_job_core_run_source(
            source_job,
            expected_control_run_id=source_job.run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        if (
            source.run_id != details.run_id
            or (source.tenant_id, source.cell_id) != (tenant_id, cell_id)
            or source.manifest.run_id != details.run_id
            or source.manifest.control_job_id != source_job_id
            or details.manifest_ref is None
            or artifact_ref_identity_key(source.manifest_ref)
            != artifact_ref_identity_key(details.manifest_ref)
        ):
            return None
        jobs, page = window.select(
            inventory="actions",
            manifest=details.manifest_ref,
            source_job_id=source_job_id,
            run_id=source_job.run_id,
            load=partial(
                database.page_jobs_by_run_and_kind, run_id=source_job.run_id, kind="acquisition"
            ),
        )
        truncated = page is not None
    except RunIndexCursorError:
        raise
    except (KeyError, OSError, RuntimeError, TypeError, ValidationError, ValueError):
        return None

    binding_not_established = False
    selectors: list[RunModelInputUseActionSelector] = []
    for job in jobs:
        try:
            if (
                type(job) is not ControlJobRecord
                or job.kind != "acquisition"
                or job.run_id != source_job.run_id
                or not job.payload_ref
            ):
                raise ValueError("model_input_use_action_job_binding_not_established")
            scope, _ = database._reconcile_control_job_creation_envelope(job)
            if (
                scope.status != "established"
                or scope.actor_authenticated is not True
                or (scope.tenant_id, scope.cell_id) != (tenant_id, cell_id)
            ):
                raise ValueError("model_input_use_action_scope_not_established")
            raw_payload = control_service._load_payload_ref(
                job.payload_ref, kind="runtime.control_job_payload.acquisition"
            )
            payload = ControlPlaneService._job_payload_without_telemetry(raw_payload)
            action_kind = payload.get("action_kind")
            if isinstance(action_kind, str) and action_kind != MODEL_INPUT_USE_ACTION_KIND:
                continue
            if (
                action_kind != MODEL_INPUT_USE_ACTION_KIND
                or (payload.get("tenant_id"), payload.get("cell_id")) != (tenant_id, cell_id)
                or payload.get("run_id") != source_job.run_id
            ):
                raise ValueError("model_input_use_action_payload_not_established")
            action_request = ModelInputSuccessorActionRequest.model_validate(payload.get("request"))
            if not any(
                artifact_ref_identity_key(ref)
                == artifact_ref_identity_key(action_request.compiled_ref)
                for ref in source.manifest.outputs
            ):
                raise ValueError("model_input_use_action_compiled_source_mismatch")
            checkpoint = ModelInputUseActionCheckpoint.model_validate(
                job.progress.get("model_input_use")
            )
            phase = read_model_input_use_action_phase(store, checkpoint.phase_ref)
            if (
                (phase.tenant_id, phase.cell_id, phase.run_id, phase.source_job_id)
                != (tenant_id, cell_id, source_job.run_id, source_job_id)
                or phase.action_job_id != job.job_id
                or phase.route_id != payload.get("route_id")
                or str(phase.action_payload_ref.artifact_id) != job.payload_ref
                or str(phase.authority_decision_ref.artifact_id) != payload.get("decision_ref")
            ):
                raise ValueError("model_input_use_action_phase_binding_not_established")
            selectors.append(
                RunModelInputUseActionSelector(action_job_id=job.job_id, job_state=job.state)
            )
        except (KeyError, OSError, RuntimeError, TypeError, ValidationError, ValueError):
            binding_not_established = True
    limitations: list[Literal["action_inventory_truncated", "action_binding_not_established"]] = []
    if truncated:
        limitations.append("action_inventory_truncated")
    if binding_not_established:
        limitations.append("action_binding_not_established")
    if not selectors and not limitations:
        return None
    return RunModelInputUseActionsProjection(
        run_id=source_job.run_id,
        source_job_id=source_job_id,
        actions=tuple(sorted(selectors, key=lambda item: item.action_job_id)),
        page=page,
        inventory_status="limited" if limitations else "complete",
        inventory_truncated=truncated,
        limitation_codes=tuple(limitations),
    )


def _model_input_initial_observations_for_indexed_run(
    run: Any,
    *,
    store: Any,
    control_service: Any | None,
    window: RunInventoryWindow = RunInventoryWindow(),
) -> RunModelInputInitialObservationsProjection | None:
    """Read completed initial observations from exact immutable source frontiers.

    The bounded frontier table is only a locator. Each selected row is replayed
    by the canonical History reader against its immutable completion, producer,
    binding, and result evidence before entering RunDetails. Mutable progress is
    never the selection source and the projection grants no current-use authority.
    """
    from polisyos.runtime.http.services.control.run_lifecycle import ControlPlaneService
    from polisyos.runtime.http.services.control_plane_store import (
        ControlJobRecord,
        GenericModelInputEvaluationFrontierRecord,
    )
    from polisyos.runtime.quality.acquisition_evaluation import (
        GenericModelInputInitialEvaluation,
        _read_generic_model_input_initial_evaluation_history_with_origin,
    )

    details = run.details
    tenant_id, cell_id, source_job_id = (
        details.tenant_id,
        details.cell_id,
        details.control_job_id,
    )
    if (
        not tenant_id
        or not cell_id
        or not source_job_id
        or type(control_service) is not ControlPlaneService
        or control_service._artifact_store is not store
    ):
        return None

    def unavailable() -> RunModelInputInitialObservationsProjection:
        return RunModelInputInitialObservationsProjection(
            source_job_id=source_job_id,
            core_run_id=details.run_id,
            actual_run_id=None,
            observations=(),
            inventory_status="limited",
            inventory_truncated=False,
            limitation_codes=("initial_observation_history_unavailable",),
        )

    database = control_service._control_store
    try:
        source_job = database.get_job(source_job_id)
        if (
            type(source_job) is not ControlJobRecord
            or source_job.job_id != source_job_id
            or source_job.kind != "natural_language_run"
            or source_job.state != "completed"
            or not source_job.run_id
        ):
            return None
        source_scope, _ = database._reconcile_control_job_creation_envelope(source_job)
        if (
            source_scope.status != "established"
            or source_scope.actor_authenticated is not True
            or (source_scope.tenant_id, source_scope.cell_id) != (tenant_id, cell_id)
        ):
            return unavailable()
        source = control_service.resolve_completed_control_job_core_run_source(
            source_job,
            expected_control_run_id=source_job.run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        if (
            source.run_id != details.run_id
            or (source.tenant_id, source.cell_id) != (tenant_id, cell_id)
            or source.manifest.run_id != details.run_id
            or source.manifest.control_job_id != source_job_id
            or details.manifest_ref is None
            or artifact_ref_identity_key(source.manifest_ref)
            != artifact_ref_identity_key(details.manifest_ref)
        ):
            return unavailable()
        records, page = window.select(
            inventory="observations",
            manifest=details.manifest_ref,
            source_job_id=source_job_id,
            run_id=source_job.run_id,
            load=partial(
                database.page_generic_model_input_initial_frontiers_by_source,
                tenant_id=tenant_id,
                cell_id=cell_id,
                source_job_id=source_job_id,
            ),
        )
        truncated = page is not None
    except RunIndexCursorError:
        raise
    except (KeyError, OSError, RuntimeError, TypeError, ValueError):
        return unavailable()

    rows: list[RunModelInputInitialObservation] = []
    history_unavailable = False
    for record in records:
        try:
            if (
                type(record) is not GenericModelInputEvaluationFrontierRecord
                or record.revision != 1
                or record.key.source_job_id != source_job_id
                or (record.key.tenant_id, record.key.cell_id) != (tenant_id, cell_id)
                or type(record.selected_evaluation) is not GenericModelInputInitialEvaluation
            ):
                raise ValueError("initial_observation_frontier_subject_invalid")
            basis, decision, reconciliation_ref, verified_limitations = (
                _read_generic_model_input_initial_evaluation_history_with_origin(
                    store=store,
                    event_log=control_service._diagnostic_event_log,
                    control_store=database,
                    frontier_ref=record.frontier_ref,
                    expected_tenant_id=tenant_id,
                    expected_cell_id=cell_id,
                    expected_run_id=source_job.run_id,
                    expected_source_job_id=source_job_id,
                    settlement_store=control_service.llm_producer_settlement_store,
                    core_runs_root=control_service._core_runs_root,
                )
            )
            selected = basis.initial_observation
            if (
                decision.initial_observation != selected
                or selected != record.selected_evaluation
                or basis.run_id != source_job.run_id
                or basis.source_job_id != source_job_id
                or basis.authority_purpose != "candidate_evaluation_retention_only"
                or basis.observed_admission is not False
                or basis.publication_authority is not False
                or decision.observed_admission is not False
                or decision.publication_authority is not False
            ):
                raise ValueError("initial_observation_history_subject_mismatch")
            rows.append(
                RunModelInputInitialObservation(
                    execution_job_id=selected.execution_job_id,
                    actual_run_id=selected.run_id,
                    source_run_id=selected.source_run_id,
                    frontier_ref=record.frontier_ref,
                    frontier_revision=record.revision,
                    observation_origin="ordinary_completion"
                    if reconciliation_ref is None
                    else "historical_reconciliation",
                    reconciliation_ref=reconciliation_ref,
                    basis_ref=record.basis_ref,
                    decision_ref=record.selection_decision_ref,
                    candidate_content_hash=selected.candidate_content_hash,
                    observation_content_hash=selected.observation_content_hash,
                    input_ref=selected.input_ref,
                    execution_ref=selected.execution_ref,
                    result_ref=selected.result_ref,
                    current_method_input_bindings_ref=selected.current_method_input_bindings_ref,
                    model_input_obligation_set_ref=selected.model_input_obligation_set_ref,
                    context_job_ref=selected.context_job_ref,
                    n4_source_ref=selected.n4_source_ref,
                    profile_ref=selected.profile_ref,
                    authority_purpose=basis.authority_purpose,
                    recorded_predicate_provenance=basis.predicate_provenance,
                    historical_replay_status="reconciled",
                    currentness_status="not_established",
                    observed_admission=basis.observed_admission,
                    publication_authority=basis.publication_authority,
                    limitations=verified_limitations,
                    closure_residuals=basis.closure_residuals,
                )
            )
        except (KeyError, OSError, RuntimeError, TypeError, ValidationError, ValueError):
            history_unavailable = True

    if not rows and not truncated and not history_unavailable:
        return None
    limitations: list[
        Literal[
            "initial_observation_frontier_inventory_truncated",
            "initial_observation_history_unavailable",
        ]
    ] = []
    if truncated:
        limitations.append("initial_observation_frontier_inventory_truncated")
    if history_unavailable:
        limitations.append("initial_observation_history_unavailable")
    return RunModelInputInitialObservationsProjection(
        source_job_id=source_job_id,
        core_run_id=details.run_id,
        actual_run_id=source_job.run_id,
        observations=tuple(sorted(rows, key=lambda item: item.frontier_ref)),
        page=page,
        inventory_status="limited" if limitations else "complete",
        inventory_truncated=truncated,
        limitation_codes=tuple(sorted(limitations)),
    )


def _model_input_use_n5_successor_projection(
    *,
    run_id: str,
    action_job_id: str,
    tenant_id: str,
    cell_id: str,
    store: Any,
    control_service: Any,
    action_service: AcquisitionActionService | None = None,
) -> RunModelInputUseN5SuccessorProjection | RunModelInputUseN5SuccessorProjectionV2:
    """Read one completed model-input use and its original selected N5 result.

    The immutable completion outbox supplies the terminal progress snapshot. A
    mutable job progress row alone is never sufficient to expose result bytes.
    """
    from polisyos.common.canonical_profile import CanonicalProfileRefusalError
    from polisyos.core.artifacts import (
        ArtifactOwnershipError,
        artifact_ref_for_manifest,
        artifact_ref_identity_key,
    )
    from polisyos.runtime.http.services.acquisition_action_service import AcquisitionActionService
    from polisyos.runtime.http.services.acquisition_n5_projection import (
        build_candidate_simulation_result_payload,
        read_selected_n5_result_manifest,
    )
    from polisyos.runtime.http.services.control.run_lifecycle import ControlPlaneService
    from polisyos.runtime.http.services.control_plane_store import ControlJobRecord
    from polisyos.runtime.http.services.model_input_successor_action import (
        GenericModelInputUseHistory,
        ModelInputSuccessorActionRequest,
        ModelInputUseActionCheckpoint,
        NativeModelInputSuccessorActionRequest,
        resolve_model_input_successor_history,
        resolve_model_input_use_evaluation_history,
        verify_model_input_use_result,
    )
    from polisyos.runtime.quality.agent_action_authority import MODEL_INPUT_USE_ACTION_KIND
    from polisyos.runtime.quality.generic_simulation_admission import (
        GenericCycleSimulationN5ExecutionV5,
        GenericN5ResolvedResult,
    )

    is_current_use_v2 = False
    native_mode = False

    def limited(
        code: str,
        *,
        action_status: Literal["pending", "running", "completed", "failed", "not_established"],
        blocked_source: RunModelInputUseBlockedSourceProjection | None = None,
    ) -> RunModelInputUseN5SuccessorProjection | RunModelInputUseN5SuccessorProjectionV2:
        projection_type = (
            RunModelInputUseN5SuccessorProjectionV2
            if is_current_use_v2
            else RunModelInputUseN5SuccessorProjection
        )
        return projection_type(
            run_id=run_id,
            action_job_id=action_job_id,
            action_status=action_status,
            result_status="not_established",
            blocked_source=blocked_source,
            limitation_code=code,
        )

    if type(control_service) is not ControlPlaneService:
        return limited(
            "model_input_use_control_service_not_established",
            action_status="not_established",
        )
    control_store = control_service._control_store
    try:
        job = control_store.get_job(action_job_id)
        if (
            type(job) is not ControlJobRecord
            or job.job_id != action_job_id
            or job.kind != "acquisition"
            or job.run_id != run_id
            or job.payload_ref is None
        ):
            raise KeyError(action_job_id)
        execution_scope, _ = control_store._reconcile_control_job_creation_envelope(job)
        if (
            execution_scope.status != "established"
            or execution_scope.tenant_id != tenant_id
            or execution_scope.cell_id != cell_id
        ):
            raise KeyError(action_job_id)
        created = control_store.get_job_created_event_payload(action_job_id)
        if (
            created.get("job_id") != action_job_id
            or created.get("run_id") != run_id
            or created.get("job_kind") != "acquisition"
            or created.get("payload_ref") != job.payload_ref
        ):
            return limited(
                "model_input_use_action_creation_binding_not_established",
                action_status="not_established",
            )
        raw_payload = control_service._load_payload_ref(
            job.payload_ref, kind="runtime.control_job_payload.acquisition"
        )
        payload = ControlPlaneService._job_payload_without_telemetry(raw_payload)
        if (
            not isinstance(payload, dict)
            or payload.get("action_kind") != MODEL_INPUT_USE_ACTION_KIND
            or payload.get("tenant_id") != tenant_id
            or payload.get("cell_id") != cell_id
            or payload.get("run_id") != run_id
            or not isinstance(payload.get("route_id"), str)
            or not isinstance(payload.get("decision_ref"), str)
        ):
            return limited(
                "model_input_use_action_payload_not_established",
                action_status="not_established",
            )
        raw_request = payload.get("request")
        native_mode = type(raw_request) is dict and "native_use" in raw_request
        request_type = (
            NativeModelInputSuccessorActionRequest
            if native_mode
            else ModelInputSuccessorActionRequest
        )
        request = request_type.model_validate(raw_request)
        if (native_mode and type(request) is not NativeModelInputSuccessorActionRequest) or (
            not native_mode and type(request) is not ModelInputSuccessorActionRequest
        ):
            raise TypeError("model_input_use_action_request_mode_untyped")
    except KeyError:
        raise
    except ArtifactOwnershipError:
        raise
    except (CanonicalProfileRefusalError, OSError, RuntimeError, TypeError, ValueError) as exc:
        code = getattr(exc, "code", None)
        return limited(
            code
            if isinstance(code, str)
            else (
                "native_model_input_use_action_source_not_established"
                if native_mode
                else "model_input_use_action_source_not_established"
            ),
            action_status="not_established",
        )

    if job.state != "completed":
        action_status: Literal["pending", "running", "completed", "failed", "not_established"] = (
            job.state if job.state in {"pending", "running", "failed"} else "not_established"
        )
        return limited(
            "model_input_use_action_terminal_not_completed",
            action_status=action_status,
        )

    if native_mode:
        try:
            from polisyos.runtime.http.services.control.job_diagnostics import (
                read_completed_native_model_input_use_n5_result,
            )

            native_projection = read_completed_native_model_input_use_n5_result(
                control_service,
                action_service=action_service,
                tenant_id=tenant_id,
                cell_id=cell_id,
                run_id=run_id,
                action_job_id=action_job_id,
            )
        except KeyError:
            raise
        except ArtifactOwnershipError:
            raise
        except PermissionError:
            raise
        except (CanonicalProfileRefusalError, OSError, RuntimeError, TypeError, ValueError) as exc:
            code = getattr(exc, "code", None)
            return limited(
                code if isinstance(code, str) else "native_model_input_use_result_not_established",
                action_status="completed",
            )
        if (
            type(native_projection) is not RunModelInputUseN5SuccessorProjection
            or native_projection.run_id != run_id
            or native_projection.action_job_id != action_job_id
        ):
            return limited(
                "native_model_input_use_result_projection_binding_not_established",
                action_status="completed",
            )
        return native_projection

    try:
        terminal = control_store.get_job_terminal_source_event_record(action_job_id)
        outbox = control_store.get_job_completed_outbox_event(action_job_id)
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        code = getattr(exc, "code", None)
        return limited(
            code if isinstance(code, str) else "model_input_use_action_terminal_not_established",
            action_status="completed",
        )
    terminal_payload = terminal.payload
    if (
        terminal.event_type != "job_completed"
        or terminal.job_id != action_job_id
        or terminal_payload.get("state") != "completed"
        or type(terminal_payload.get("attempt")) is not int
        or terminal_payload.get("attempt") != job.attempt
        or not isinstance(terminal_payload.get("lease_owner"), str)
        or not terminal_payload.get("lease_owner")
        or job.lease_owner is not None
        or job.lease_expires_at is not None
        or outbox.topic != "control.job.completed"
        or outbox.event_key != f"{action_job_id}:job_completed"
        or outbox.job_id != action_job_id
        or outbox.run_id != run_id
        or outbox.payload.get("state") != "completed"
        or outbox.payload.get("attempt") != job.attempt
        or outbox.payload.get("lease_owner") != terminal_payload.get("lease_owner")
    ):
        return limited(
            "model_input_use_action_terminal_binding_not_established",
            action_status="completed",
        )
    progress = outbox.payload.get("progress")
    if not isinstance(progress, dict) or progress.get("receipt_phase") != "terminal":
        return limited(
            "model_input_use_action_terminal_checkpoint_not_established",
            action_status="completed",
        )
    try:
        checkpoint = ModelInputUseActionCheckpoint.model_validate(progress.get("model_input_use"))
    except (TypeError, ValueError):
        return limited(
            "model_input_use_action_terminal_checkpoint_not_established",
            action_status="completed",
        )
    is_current_use_v2 = checkpoint.schema_version is not None
    terminal_selector = (
        checkpoint.execution_ref
        if checkpoint.execution_ref is not None
        else checkpoint.evaluation_decision_ref
        if is_current_use_v2
        else None
    )
    if terminal_selector is None or progress.get("terminal_receipt_ref") != str(
        terminal_selector.artifact_id
    ):
        return limited(
            "model_input_use_n5_result_not_selected_by_terminal",
            action_status="completed",
        )
    try:
        selection = resolve_model_input_successor_history(
            control_service,
            tenant_id=tenant_id,
            cell_id=cell_id,
            run_id=run_id,
            request=request,
            checkpoint=checkpoint,
        )
        if selection.job_id != action_job_id or selection.route_id != payload["route_id"]:
            raise KeyError(action_job_id)
    except KeyError:
        raise
    except ArtifactOwnershipError:
        raise
    except (CanonicalProfileRefusalError, OSError, RuntimeError, TypeError, ValueError) as exc:
        code = getattr(exc, "code", None)
        return limited(
            code if isinstance(code, str) else "model_input_use_action_source_not_established",
            action_status="completed",
        )
    origin = selection.origin
    blocked_source = RunModelInputUseBlockedSourceProjection(
        run_id=origin.run_id,
        source_job_id=origin.source_job_id,
        design_problem_ref=origin.source_cycle.design_problem_ref,
        cycle_index=origin.source_cycle.cycle_index,
        candidate_id=origin.source_cycle.selected_candidate_ref,
        candidate_content_hash=origin.source_cycle.selected_candidate_content_hash,
        blocked_execution_ref=origin.n5_execution_ref,
        model_input_obligation_set_ref=origin.routing_report.obligation_set_ref,
        routing_report_ref=origin.routing_report_ref,
    )
    try:
        if (
            type(action_service) is not AcquisitionActionService
            or action_service.control_service is not control_service
        ):
            return limited(
                "model_input_use_history_authority_owner_unavailable",
                action_status="completed",
                blocked_source=blocked_source,
            )
        action_service.require_model_input_use_decision_history(
            identity=selection,
            decision_ref=payload["decision_ref"],
            execution_scope=execution_scope,
        )
        use_history = None
        if is_current_use_v2:
            use_history = resolve_model_input_use_evaluation_history(
                control_service,
                selection=selection,
                checkpoint=checkpoint,
                action_payload_ref=job.payload_ref,
                authority_decision_ref=payload["decision_ref"],
            )
            if (
                type(use_history) is not GenericModelInputUseHistory
                or use_history.selected_frontier is None
                or type(use_history.selected_frontier_execution)
                is not GenericCycleSimulationN5ExecutionV5
                or type(use_history.selected_frontier_result) is not GenericN5ResolvedResult
                or use_history.selected_basis is None
            ):
                return limited(
                    "model_input_use_original_evaluation_not_established",
                    action_status="completed",
                    blocked_source=blocked_source,
                )
            original = use_history.selected_frontier.selected_evaluation
            original_execution = use_history.selected_frontier_execution
            if (
                original_execution.action_job_id != original.action_job_id
                or artifact_ref_identity_key(original_execution.input_ref)
                != artifact_ref_identity_key(original.input_ref)
                or artifact_ref_identity_key(original_execution.semantic_successor_ref)
                != artifact_ref_identity_key(original.semantic_successor_ref)
                or original_execution.result_ref is None
                or artifact_ref_identity_key(original_execution.result_ref)
                != artifact_ref_identity_key(original.result_ref)
                or (
                    checkpoint.execution_ref is not None
                    and (
                        original.action_job_id != action_job_id
                        or artifact_ref_identity_key(checkpoint.execution_ref)
                        != artifact_ref_identity_key(original.execution_ref)
                        or checkpoint.result_ref is None
                        or artifact_ref_identity_key(checkpoint.result_ref)
                        != artifact_ref_identity_key(original.result_ref)
                    )
                )
                or (
                    checkpoint.execution_ref is None
                    and (
                        original.action_job_id == action_job_id
                        or use_history.use.comparison_result != "equivalent"
                    )
                )
            ):
                raise ValueError("model_input_use_original_evaluation_binding_mismatch")
            result_ref = original.result_ref
            resolved = use_history.selected_frontier_result
        else:
            resolved = verify_model_input_use_result(
                store,
                selection=selection,
                checkpoint=checkpoint,
                action_payload_ref=job.payload_ref,
                authority_decision_ref=payload["decision_ref"],
            )
            result_ref = checkpoint.result_ref
        if type(resolved) is not GenericN5ResolvedResult:
            raise ValueError("model_input_use_result_owner_returned_untyped_value")
        result_manifest = read_selected_n5_result_manifest(
            store,
            result_ref,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        selected_result_ref = artifact_ref_for_manifest(result_manifest)
        if artifact_ref_identity_key(selected_result_ref) != artifact_ref_identity_key(result_ref):
            raise ValueError("model_input_use_result_selected_view_changed")
        semantic_input_limitation_codes = resolved.result.verified_semantic_input_limitation_codes
        if semantic_input_limitation_codes is None:
            return limited(
                "model_input_use_semantic_input_limitations_not_established",
                action_status="completed",
                blocked_source=blocked_source,
            )
        body = RunGenericCycleSimulationN5ResultBody.model_validate(
            build_candidate_simulation_result_payload(
                ref=selected_result_ref,
                manifest=result_manifest,
                result=resolved.result,
                authority_purpose="cycle_input_candidate_only",
                store=store,
                request=resolved.request,
            )
        )
    except ArtifactOwnershipError:
        raise
    except (CanonicalProfileRefusalError, OSError, RuntimeError, TypeError, ValueError) as exc:
        code = getattr(exc, "code", None)
        return limited(
            code if isinstance(code, str) else "model_input_use_n5_result_not_established",
            action_status="completed",
            blocked_source=blocked_source,
        )
    if use_history is not None:
        frontier = use_history.selected_frontier
        if frontier is None or use_history.selected_basis is None:
            return limited(
                "model_input_use_original_evaluation_not_established",
                action_status="completed",
                blocked_source=blocked_source,
            )
        original = frontier.selected_evaluation
        return RunModelInputUseN5SuccessorProjectionV2(
            run_id=run_id,
            action_job_id=action_job_id,
            action_status="completed",
            result_status="resolved",
            blocked_source=blocked_source,
            current_action_phase_ref=checkpoint.phase_ref,
            current_semantic_successor_ref=checkpoint.semantic_successor_ref,
            current_authority_decision_ref=use_history.decision.authority_decision_ref,
            current_use_decision_ref=use_history.use.decision_ref,
            current_basis_ref=use_history.use.current_basis_ref,
            selected_basis_ref=frontier.basis_ref,
            frontier_ref=frontier.frontier_ref,
            frontier_revision=frontier.revision,
            frontier_selection=use_history.frontier_relation,
            basis_comparison_result=use_history.use.comparison_result,
            predicate_provenance=use_history.decision.predicate_provenance,
            evaluation_provenance=(
                "new_execution" if checkpoint.execution_ref is not None else "retained_prior"
            ),
            original_action_job_id=original.action_job_id,
            original_input_ref=original.input_ref,
            original_semantic_successor_ref=original.semantic_successor_ref,
            original_execution_ref=original.execution_ref,
            original_result_ref=selected_result_ref,
            result_body=body,
            semantic_input_limitation_codes=semantic_input_limitation_codes,
            current_basis_limitations=tuple(
                dict.fromkeys(
                    (*use_history.current_basis.limitations, *use_history.history_limitation_codes)
                )
            ),
            selected_basis_limitations=use_history.selected_basis.limitations,
        )
    return RunModelInputUseN5SuccessorProjection(
        run_id=run_id,
        action_job_id=action_job_id,
        action_status="completed",
        result_status="resolved",
        blocked_source=blocked_source,
        semantic_successor_ref=checkpoint.semantic_successor_ref,
        n5_execution_ref=checkpoint.execution_ref,
        simulation_result_ref=checkpoint.result_ref,
        result_body=body,
        semantic_input_limitation_codes=semantic_input_limitation_codes,
    )


@dataclass(frozen=True)
class LiveStreamPolicy:
    min_interval_seconds: float
    max_interval_seconds: float
    keepalive_seconds: float
    max_duration_seconds: float

    @classmethod
    def from_env(cls) -> LiveStreamPolicy:
        min_interval = max(
            float(os.getenv("POLISYOS_RUNTIME_LIVE_MIN_INTERVAL_SECONDS", "1.0")),
            0.1,
        )
        max_interval = max(
            float(os.getenv("POLISYOS_RUNTIME_LIVE_MAX_INTERVAL_SECONDS", "5.0")),
            min_interval,
        )
        keepalive = max(
            float(os.getenv("POLISYOS_RUNTIME_LIVE_KEEPALIVE_SECONDS", "15.0")),
            min_interval,
        )
        max_duration = max(
            float(os.getenv("POLISYOS_RUNTIME_LIVE_MAX_DURATION_SECONDS", "120")),
            5.0,
        )
        return cls(
            min_interval_seconds=min_interval,
            max_interval_seconds=max_interval,
            keepalive_seconds=keepalive,
            max_duration_seconds=max_duration,
        )


def _json_default(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    return value


def _encode_sse(
    payload: dict[str, Any], event: str = "message", event_id: str | None = None
) -> str:
    lines = []
    if event_id:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event}")
    lines.append(f"data: {json.dumps(payload, default=_json_default, sort_keys=True)}")
    return "\n".join(lines) + "\n\n"


def _encode_validated_runs_sse(
    payload: object,
    *,
    event: str,
    event_id: str | None = None,
) -> str:
    """Validate and encode one data-bearing runs SSE event."""

    validated = validate_runs_channel_data_event(payload, event=event)
    return _encode_sse(
        validated.payload.model_dump(mode="json"),
        event=validated.event,
        event_id=event_id,
    )


def _payload_signature(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, default=_json_default, sort_keys=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _as_source_kind(value: str) -> SourceKind:
    return cast("SourceKind", value)


def _control_service_from_request(request: Request) -> Any | None:
    state = getattr(getattr(request, "app", None), "state", None)
    if state is None:
        return None
    service = getattr(state, "_control_service", None)
    if service is not None:
        return service
    container = getattr(state, "runtime_container", None)
    return getattr(container, "control_service", None)


def _run_predictive_calibration_with_service_source(
    control_service: Any,
    operation: Callable[..., Any],
    /,
    **kwargs: Any,
) -> Any:
    """Run a calibration producer or reader under its app-selected catalog source."""
    from polisyos.runtime.quality.substrate_registry import (
        CatalogServingSourcePaths,
        run_catalog_source_call,
    )

    source = getattr(control_service, "catalog_serving_source", None)
    if source is not None and type(source) is not CatalogServingSourcePaths:
        raise service_unavailable(
            "The configured catalog serving source is unavailable",
            code="predictive_calibration_catalog_source_invalid",
        )
    return run_catalog_source_call(source, operation, **kwargs)


def _artifact_ownership_evidence(
    store: Any,
    *,
    tenant_id: str | None,
    cell_id: str | None,
) -> dict[str, Any] | None:
    evidence = getattr(store, "ownership_evidence", None)
    if not callable(evidence):
        return None
    try:
        payload = evidence(tenant_id=tenant_id, cell_id=cell_id)
    except Exception:
        return None
    if not isinstance(payload, Mapping):
        return None
    return dict(payload)


def _latest_control_operator_diagnostic(
    control_service: Any | None,
    run_id: str,
) -> RunOperatorDiagnostic | None:
    if control_service is None:
        return None
    get_latest = getattr(control_service, "get_latest_job_for_run", None)
    if not callable(get_latest):
        return None
    try:
        record = get_latest(run_id)
    except Exception:
        return None
    if record is None:
        return None
    try:
        response = record.to_response(request_id="run-details-operator-diagnostic")
    except Exception:
        return None
    diagnostic = getattr(response, "operator_diagnostic", None)
    if diagnostic is None:
        failure = getattr(response, "failure", None)
        diagnostic = getattr(failure, "operator_diagnostic", None)
    if diagnostic is None:
        return None
    try:
        return RunOperatorDiagnostic.model_validate(
            diagnostic.model_dump(mode="json", exclude_none=True)
        )
    except Exception:
        return None


def _latest_control_policy_projection(
    control_service: Any | None,
    run_id: str,
) -> dict[str, Any] | None:
    if control_service is None:
        return None
    get_latest = getattr(control_service, "get_latest_job_for_run", None)
    if not callable(get_latest):
        return None
    try:
        record = get_latest(run_id)
    except Exception:
        return None
    if record is None:
        return None
    try:
        response = record.to_response(request_id="run-details-policy-design-projection")
    except Exception:
        return None
    projection = getattr(response, "policy_design_case_projection", None)
    return dict(projection) if isinstance(projection, Mapping) else None


def _live_promotion_decisions(control_service: Any | None) -> dict[str, dict[str, Any]]:
    if control_service is None:
        return {}
    list_candidates = getattr(control_service, "list_promotion_candidates", None)
    if not callable(list_candidates):
        return {}
    try:
        response = list_candidates()
    except Exception:
        return {}

    candidates = getattr(response, "candidates", None)
    if candidates is None and isinstance(response, dict):
        candidates = response.get("candidates")
    if not isinstance(candidates, list):
        return {}

    decisions: dict[str, dict[str, Any]] = {}
    for candidate in candidates:
        promotion_id = getattr(candidate, "promotion_id", None)
        status = getattr(candidate, "status", None)
        if not promotion_id or not status:
            continue
        metadata = getattr(candidate, "metadata", None)
        decisions[str(promotion_id)] = {
            "status": str(status),
            "metadata": metadata if isinstance(metadata, dict) else {},
        }
    return decisions


def _overlay_live_promotion_decisions(
    evidence_context: RunEvidenceContextView,
    control_service: Any | None,
) -> RunEvidenceContextView:
    decisions = _live_promotion_decisions(control_service)
    if not decisions or not evidence_context.promotion_candidates:
        return evidence_context

    changed = False
    promotions = []
    for promotion in evidence_context.promotion_candidates:
        decision = decisions.get(promotion.promotion_id)
        if decision is None:
            promotions.append(promotion)
            continue
        live_status = decision["status"]
        live_metadata = decision["metadata"]
        if promotion.status == live_status and not live_metadata:
            promotions.append(promotion)
            continue
        changed = True
        promotions.append(
            promotion.model_copy(
                update={
                    "status": live_status,
                    "metadata": {**promotion.metadata, **live_metadata},
                }
            )
        )

    if not changed:
        return evidence_context
    return evidence_context.model_copy(update={"promotion_candidates": promotions})


def _resolve_temporal_scope(
    ctx: RuntimeApiContext,
    run: Any,
    response: Response,
    *,
    surface: TemporalSurfaceSupport,
    valid_at: datetime | None,
    tx_at: datetime | None,
    t: datetime | None,
    branch: str | None,
    snapshot_id: str | None,
    scenario_id: str | None,
) -> TemporalScope | None:
    scope = ctx.temporal.resolve_scope(
        valid_at=valid_at,
        tx_at=tx_at,
        t=t,
        branch=branch,
        snapshot_id=snapshot_id,
        scenario_id=scenario_id,
    )
    scope = ctx.temporal.materialize_run_scope(run, scope)
    ctx.temporal.validate_run_scope(run, scope, surface=surface)
    response.headers["X-Temporal-Scope"] = ctx.temporal.response_header_value(scope)
    response.headers["ETag"] = ctx.temporal.response_etag(
        run_id=run.run_id,
        surface=surface,
        scope=scope,
    )
    response.headers.setdefault("Vary", "Accept, Authorization")
    return scope


def _read_compare_candidate_causal_unit(
    request: Request,
    ctx: RuntimeApiContext,
    run: IndexedRunRecord,
) -> str | None:
    """Reopen the exact report through candidate inspection for this scoped reader."""
    scope = require_access_scope(request)
    packet = run.decision_packet_ref
    if (
        scope.cell_id is None
        or run.details.tenant_id != scope.tenant_id
        or run.details.cell_id != scope.cell_id
        or RuntimePermission.EVIDENCE_VIEW not in permissions_for_roles(scope.roles)
        or run.source_kind != "core_run"
        or run.details.status != "completed"
        or packet is None
        or packet.kind != "scientist.decision_packet"
        or packet.manifest_profile_sha256 is None
    ):
        return None

    def can_read(artifact_id: ArtifactID) -> bool:
        try:
            tenant = enforce_artifact_tenant_access(request, ctx=ctx, artifact_id=artifact_id)
        except RuntimeHTTPError as exc:
            if exc.status_code != 403:
                raise
            return False
        return tenant is not None

    if not can_read(packet.artifact_id):
        return None
    try:
        manifest = read_core_manifest_profile_bounded(
            ctx.store, packet, max_manifest_bytes=INSPECTOR_MANIFEST_MAX_BYTES
        )
        view = ctx.artifacts.get_content_preview(
            packet.artifact_id,
            manifest_read=manifest,
            can_read_causal_report=can_read,
            candidate_causal_preview=True,
        )
    except (
        ArtifactIntegrityError,
        ArtifactOwnershipError,
        ArtifactSurfaceAdmissionError,
        CanonicalProfileRefusalError,
        OSError,
    ):
        return None

    sidecar = view.decision_packet_preview
    if (
        view.manifest_profile_sha256 != packet.manifest_profile_sha256
        or sidecar is None
        or sidecar.causal_projection_status != "reconciled"
        or sidecar.causal is None
        or sidecar.causal.get("status") != "success"
        or sidecar.causal.get("point_estimate") is None
        or sidecar.causal.get("measurement_status") != "source_declared"
    ):
        return None
    representation = sidecar.causal.get("outcome_representation")
    unit = representation.get("unit_id") if isinstance(representation, Mapping) else None
    return unit if isinstance(unit, str) else None


def _resolve_compare_temporal_scope(
    ctx: RuntimeApiContext,
    run_a: Any,
    run_b: Any,
    response: Response,
    *,
    valid_at: datetime | None,
    tx_at: datetime | None,
    t: datetime | None,
    branch: str | None,
    snapshot_id: str | None,
    scenario_id: str | None,
) -> TemporalScope | None:
    scope = ctx.temporal.resolve_scope(
        valid_at=valid_at,
        tx_at=tx_at,
        t=t,
        branch=branch,
        snapshot_id=snapshot_id,
        scenario_id=scenario_id,
    )
    scope = ctx.temporal.materialize_run_scope(run_a, scope)
    ctx.temporal.validate_run_scope(run_a, scope, surface="run_compare")
    ctx.temporal.validate_run_scope(run_b, scope, surface="run_compare")
    response.headers["X-Temporal-Scope"] = ctx.temporal.response_header_value(scope)
    response.headers["ETag"] = ctx.temporal.response_etag(
        run_id=f"{run_a.run_id}:{run_b.run_id}",
        surface="run_compare",
        scope=scope,
    )
    response.headers.setdefault("Vary", "Accept, Authorization")
    return scope


def _raise_run_cursor_error(exc: RunIndexCursorError) -> Never:
    if exc.code == "snapshot_store_unavailable":
        raise service_unavailable(
            "The run-list continuation store is unavailable.",
            code="run_list_cursor_store_unavailable",
        ) from exc
    if exc.code in {"snapshot_expired", "snapshot_stale"}:
        raise conflict(
            "The run-list snapshot is no longer available. Restart from the first page.",
            code="run_list_cursor_expired",
        ) from exc
    raise bad_request(
        "The run-list cursor is invalid or belongs to different filters.",
        code="run_list_cursor_invalid",
    ) from exc


def _build_runs_live_payload(request: Request, ctx: RuntimeApiContext) -> RunsListSnapshot:
    scope = require_access_scope(request)
    runs, page = ctx.run_index.list_runs(
        limit=RUN_LIST_DEFAULT_PAGE_SIZE,
        cursor=None,
        recipient_ref=continuation_recipient_fingerprint(scope),
        status=None,
        from_ts=None,
        to_ts=None,
        tenant_id=scope.tenant_id,
        cell_id=require_access_cell_id(request, scope=scope),
    )
    status_counts = Counter((run.status or "unknown") for run in runs)
    now = datetime.now(UTC).replace(microsecond=0)
    return RunsListSnapshot(
        cursor=now,
        generated_at=now,
        page=RunsListSnapshotPage(
            count=page.count,
            total=page.total,
            next_cursor=page.next_cursor,
        ),
        status_counts=dict(sorted(status_counts.items())),
        runs=[
            RunsListSnapshotRun(
                run_id=run.run_id,
                status=run.status,
                run_terminality=run.run_terminality,
                started_at=run.started_at,
                finished_at=run.finished_at,
                duration_ms=run.duration_ms,
                root_artifact_count=run.root_artifact_count,
                decision_validity_status=run.decision_validity_status,
                decision_review_required=run.decision_review_required,
            )
            for run in runs
        ],
    )


def _build_run_live_payload(run_id: str, ctx: RuntimeApiContext) -> RunDetailSnapshot:
    run = ctx.run_index.get_run(run_id)
    timeline = ctx.timeline.build_for_run(run).timeline
    agents = ctx.debug.get_run_agents(run)
    governance = ctx.debug.get_governance_debug(run)
    step_count = sum(len(attempt.steps or []) for attempt in agents.attempts or [])
    now = datetime.now(UTC).replace(microsecond=0)
    return RunDetailSnapshot(
        run_id=run_id,
        cursor=now,
        status=run.details.status,
        run_terminality=run.summary.run_terminality,
        started_at=run.details.started_at,
        finished_at=run.details.finished_at,
        duration_ms=run.details.duration_ms,
        timeline_events=timeline.summary.total_events,
        timeline_duration_ms=timeline.summary.duration_ms,
        agent_attempts=len(agents.attempts or []),
        agent_steps=step_count,
        governance_issues=len(governance.issues or []),
        transport_status=(
            governance.transport_summary.get("status")
            if isinstance(governance.transport_summary, dict)
            else None
        ),
        decision_validity_status=run.details.decision_validity_status,
        decision_review_required=run.details.decision_review_required,
        decision_superseded_by_ref=run.details.decision_superseded_by_ref,
        generated_at=now,
    )


async def _stream_payloads(
    builder: Callable[[], RunsLiveSnapshot],
    request: Request,
    *,
    policy: LiveStreamPolicy,
) -> AsyncIterator[str]:
    previous_signature = None
    started_at = monotonic()
    last_emit_at = monotonic()
    sleep_seconds = policy.min_interval_seconds
    while True:
        if await request.is_disconnected():
            break
        if monotonic() - started_at >= policy.max_duration_seconds:
            now = datetime.now(UTC).replace(microsecond=0)
            yield _encode_validated_runs_sse(
                RunsStreamTimeout(cursor=now, generated_at=now),
                event="stream.timeout",
            )
            break
        snapshot = builder()
        payload = (
            snapshot.model_dump(mode="json")
            if hasattr(snapshot, "model_dump")
            else cast("dict[str, Any]", snapshot)
        )
        signature = _payload_signature(payload)
        should_emit = signature != previous_signature
        if should_emit:
            previous_signature = signature
            last_emit_at = monotonic()
            sleep_seconds = policy.min_interval_seconds
            event_id = str(payload.get("cursor") or payload.get("generated_at") or "")
            yield _encode_validated_runs_sse(
                snapshot,
                event="snapshot",
                event_id=event_id or None,
            )
            if payload.get("run_terminality") == RunTerminality.TERMINAL:
                break
        elif monotonic() - last_emit_at >= policy.keepalive_seconds:
            last_emit_at = monotonic()
            yield ": keep-alive\n\n"
            sleep_seconds = policy.min_interval_seconds
        else:
            sleep_seconds = min(policy.max_interval_seconds, sleep_seconds * 2)
        await asyncio.sleep(sleep_seconds)


def _resolve_replay_bound_paper_packet(
    request: Request,
    *,
    run_id: str,
    service: RunPaperProjectionService | CaseInspectionService,
    replay_syntax_code: str,
    replay_conflict_code: str,
    source_invalid_code: str,
    missing_run_code: str | None = None,
    missing_run_message: str = "Run was not found",
) -> RunPaperPacket:
    """Apply the one replay verifier to either authorized paper surface."""

    try:
        replay_query = RunPaperReplayQuery.from_query_items(request.query_params.multi_items())
        return service.get(run_id, replay_query=replay_query)
    except KeyError as exc:
        if missing_run_code is None:
            raise
        raise not_found(
            missing_run_message,
            code=missing_run_code,
        ) from exc
    except RunPaperReplaySyntaxError as exc:
        raise unprocessable_entity(
            str(exc),
            code=replay_syntax_code,
        ) from exc
    except RunPaperReplayConflictError as exc:
        raise conflict(
            str(exc),
            code=replay_conflict_code,
        ) from exc
    except CanonicalProfileRefusalError as exc:
        raise conflict(
            "The selected run artifact has a malformed or byte-inconsistent canon profile",
            code=exc.code,
        ) from exc
    except RunPaperSourceError as exc:
        raise conflict(
            str(exc),
            code=source_invalid_code,
        ) from exc


_RUN_PAPER_AUDIENCES = frozenset({PolicyBundleAudience.REVIEWER, PolicyBundleAudience.EXPERT})


def _require_run_paper_audience(
    request: Request, *, changed_during_delivery: bool = False
) -> PolicyBundleAudience:
    """Require a current human role already intended for the shared paper view."""
    try:
        audience = policy_bundle_audience(require_access_scope(request))
    except PolicyBundleViewRefusedError as exc:
        raise forbidden(
            "The current recipient has no run-paper view",
            code=(
                "run_paper_audience_changed"
                if changed_during_delivery
                else "run_paper_audience_unavailable"
            ),
        ) from exc
    if audience not in _RUN_PAPER_AUDIENCES:
        raise forbidden(
            "The current recipient has no run-paper view",
            code=(
                "run_paper_audience_changed"
                if changed_during_delivery
                else "run_paper_audience_forbidden"
            ),
        )
    return audience


def _enroll_run_paper_delivery(
    request: Request,
    *,
    ctx: RuntimeApiContext,
    run_id: str,
    service: RunPaperProjectionService | CaseInspectionService,
    packet: RunPaperPacket,
) -> None:
    """Hold exact packet sources and recheck the shared view at HTTP egress."""
    scope = require_access_scope(request)
    projection_service = (
        service.run_paper if isinstance(service, CaseInspectionService) else service
    )
    s2_source_refs: tuple[ArtifactRef, ...] = ()
    if isinstance(packet.case_record, AuthorityAbstainingRunPaperCase):
        binding_refs = tuple(
            link.artifact_ref
            for link in packet.artifact_links
            if link.artifact_ref.kind == "policyos.pdc.run_bound_design_record_binding"
        )
        if len(binding_refs) != 1:
            raise conflict(
                "The selected S2 binding could not be held for run-paper delivery",
                code="run_paper_basis_changed_during_delivery",
            )
        try:
            with tenant_scope(None, tenant_id=scope.tenant_id, cell_id=scope.cell_id):
                s2_source_refs = projection_service.read_current_s2_source_refs(run_id)
        except (KeyError, CanonicalProfileRefusalError, RunPaperSourceError) as exc:
            raise conflict(
                "The current S2 case sources could not be re-established for delivery",
                code="run_paper_basis_changed_during_delivery",
            ) from exc
        expected_s2_source_ids = {
            artifact_ref_identity_key(binding_refs[0]),
            artifact_ref_identity_key(packet.case_record.design_record_binding.design_record_ref),
            artifact_ref_identity_key(packet.case_record.design_record_binding.search_ledger_ref),
        }
        if not expected_s2_source_ids.issubset(
            {artifact_ref_identity_key(ref) for ref in s2_source_refs}
        ):
            raise conflict(
                "The selected S2 case sources do not match the run-paper response",
                code="run_paper_basis_changed_during_delivery",
            )

    def check_current_projection() -> None:
        _require_run_paper_audience(request, changed_during_delivery=True)
        current_scope = require_access_scope(request)
        try:
            with tenant_scope(
                None,
                tenant_id=current_scope.tenant_id,
                cell_id=current_scope.cell_id,
            ):
                current_run = ctx.run_index.get_run(run_id)
        except (KeyError, ValueError) as exc:
            raise conflict(
                "The selected run changed before run-paper delivery",
                code="run_paper_basis_changed_during_delivery",
            ) from exc
        enforce_run_tenant_access(request, ctx=ctx, run=current_run)
        if (
            packet.run.run_id != run_id
            or packet.run.tenant_id != current_run.details.tenant_id
            or packet.run.cell_id != current_run.details.cell_id
            or current_run.details.manifest_ref is None
            or artifact_ref_identity_key(current_run.details.manifest_ref)
            != artifact_ref_identity_key(packet.source.manifest_ref)
        ):
            raise conflict(
                "The selected run or manifest changed before run-paper delivery",
                code="run_paper_basis_changed_during_delivery",
            )
        try:
            with tenant_scope(
                None,
                tenant_id=current_scope.tenant_id,
                cell_id=current_scope.cell_id,
            ):
                current_basis = projection_service.read_current_basis_binding(run_id)
        except (KeyError, CanonicalProfileRefusalError, RunPaperSourceError) as exc:
            raise conflict(
                "The current run-paper basis could not be re-established before delivery",
                code="run_paper_basis_changed_during_delivery",
            ) from exc
        if s2_source_refs:
            try:
                with tenant_scope(
                    None,
                    tenant_id=current_scope.tenant_id,
                    cell_id=current_scope.cell_id,
                ):
                    current_s2_source_refs = projection_service.read_current_s2_source_refs(run_id)
            except (KeyError, CanonicalProfileRefusalError, RunPaperSourceError) as exc:
                raise conflict(
                    "The current S2 case sources could not be re-established before delivery",
                    code="run_paper_basis_changed_during_delivery",
                ) from exc
            if tuple(map(artifact_ref_identity_key, current_s2_source_refs)) != tuple(
                map(artifact_ref_identity_key, s2_source_refs)
            ):
                raise conflict(
                    "The selected S2 case sources changed before run-paper delivery",
                    code="run_paper_basis_changed_during_delivery",
                )
        if (
            current_basis != packet.basis_binding
            or packet.replay_pins.manifest_artifact_id
            != str(packet.source.manifest_ref.artifact_id)
            or packet.replay_pins.paper_projection_hash != packet.projection_hash
        ):
            raise conflict(
                "The run-paper basis changed before delivery",
                code="run_paper_basis_changed_during_delivery",
            )

    refs = [packet.source.manifest_ref]
    if isinstance(packet.case_record, CapacityCandidateRunPaperCase):
        refs.append(packet.case_record.capacity_handoff_ref)
    elif isinstance(packet.case_record, AuthorityAbstainingRunPaperCase):
        refs.extend(s2_source_refs)
    if packet.basis_binding is not None:
        refs.extend(
            ref
            for ref in (
                packet.basis_binding.decision_packet_ref,
                packet.basis_binding.claim_head_ref,
                packet.basis_binding.claim_ledger_ref,
            )
            if ref is not None
        )
    seen: set[tuple[str, str, str, str | None]] = set()
    for ref in refs:
        identity = artifact_ref_identity_key(ref)
        if identity in seen:
            continue
        seen.add(identity)
        prepare_source_delivery(
            request,
            ref,
            recheck_recipient=True,
            currentness_check=check_current_projection,
        )


def _admit_proposal_only_paper(
    request: Request,
    ctx: RuntimeApiContext,
    proposal_ref: ArtifactRef,
    core_run_id: str,
    manifest_ref: ArtifactRef,
) -> None:
    """Bind a proposal-only diagnostic to exactly one owner through delivery."""
    control = _control_service_from_request(request)
    if control is None:
        raise RunPaperSourceError("proposal-only job owner unavailable")

    def recheck() -> None:
        scope = require_access_scope(request)
        if not scope.cell_id:
            raise conflict("Proposal owner cell unavailable", code="run_paper_proposal_changed")
        try:
            with tenant_scope(None, tenant_id=scope.tenant_id, cell_id=scope.cell_id):
                owners = ctx.run_index.output_job_ids(
                    proposal_ref, tenant_id=scope.tenant_id, cell_id=scope.cell_id
                )
                if len(owners) != 1:
                    raise ValueError("proposal_terminal_owner_not_unique")
                control.require_proposal_only_terminal(
                    job_id=owners[0],
                    reader_scope=scope,
                    core_run_id=core_run_id,
                    proposal_ref=proposal_ref,
                    manifest_ref=manifest_ref,
                )
        except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
            raise conflict(
                "The selected proposal no longer matches its completed job",
                code="run_paper_proposal_changed",
            ) from exc

    prepare_source_delivery(
        request, proposal_ref, recheck_recipient=True, currentness_check=recheck
    )
    recheck()


def _admit_run_paper_capacity_source(
    request: Request, handoff_ref: ArtifactRef, cell_id: str | None
) -> None:
    scope = require_access_scope(request)
    if scope.cell_id is None or scope.cell_id != cell_id:
        raise forbidden(
            "The current recipient cannot read this source in the selected cell",
            code="artifact_source_delivery_refused",
        )
    prepare_source_delivery(request, handoff_ref, recheck_recipient=True)


def _filter_temporal_lineage_roots(
    root_refs: list[ArtifactID | ArtifactRef], events: list[Any]
) -> tuple[list[ArtifactID | ArtifactRef], bool]:
    """Keep only root refs present in the scoped trace with full identity."""
    visible: set[tuple[str, str, str, str | None]] = {
        artifact_ref_identity_key(ref) for event in events for ref in event.output_artifact_refs
    }
    selected: list[ArtifactID | ArtifactRef] = []
    limitation = False
    for ref in root_refs:
        if not isinstance(ref, ArtifactRef):
            limitation = True
            continue
        key = artifact_ref_identity_key(ref)
        if key not in visible:
            limitation = True
            continue
        selected.append(ref)
        if ref.manifest_profile_sha256 is None:
            limitation = True
    return selected, limitation


def _recover_authorized_run_details(
    request: Request,
    *,
    ctx: RuntimeApiContext,
    run_id: str,
    run: IndexedRunRecord,
    scope: AccessScope,
) -> IndexedRunRecord:
    """Finish the selected run owner's durable finalize intent for a current read."""
    if (
        run.source_kind != "core_run"
        or run.run_id != run_id
        or run.details.tenant_id != scope.tenant_id
        or not scope.cell_id
        or run.details.cell_id != scope.cell_id
        or not (run.run_dir / ".finalize-journal.json").exists()
    ):
        return run

    from polisyos.core import recover_pending_run_finalize
    from polisyos.runtime.http.services.adapters.core_run import derive_core_run_dir

    try:
        run_dir = derive_core_run_dir(ctx.core_runs_root, run_id)
        if run_dir != run.run_dir.resolve(strict=True):
            raise ValueError("run_finalize_selected_directory_mismatch")
        recovered = recover_pending_run_finalize(
            ctx.store, run_dir, authorized_run_id=run_id, access_scope=scope
        )
        # A concurrent scoped replay can clear the journal before this caller
        # gets the lease. Rebind either result to the new indexed source.
        ctx.run_index.refresh(force=True)
        current = ctx.run_index.get_run(run_id)
        if (
            current.run_dir.resolve(strict=True) != run_dir
            or current.details.tenant_id != scope.tenant_id
            or current.details.cell_id != scope.cell_id
            or current.summary.run_terminality is not RunTerminality.TERMINAL
            or (recovered is not None and current.details.manifest_ref != recovered)
        ):
            raise ValueError("run_finalize_selected_readback_mismatch")
    except (KeyError, OSError, TypeError, ValueError) as exc:
        raise conflict(
            "The selected run's pending finalization could not be verified",
            code="run_finalize_recovery_unavailable",
        ) from exc

    if recovered is not None:
        record_data_access_audit(
            request,
            resource_id=run_id,
            resource_kind="runtime.run",
            tenant_id=scope.tenant_id,
            outcome="finalize_replayed",
            metadata={"manifest_ref": str(recovered.artifact_id)},
        )
    return current


if router is not None:

    @router.get("", response_model=RunsListResponse, operation_id="list_runs")
    def list_runs(
        request: Request,
        limit: int = Query(default=RUN_LIST_DEFAULT_PAGE_SIZE, ge=1, le=RUN_LIST_MAX_PAGE_SIZE),
        cursor: str | None = Query(default=None),
        q: str | None = Query(default=None),
        status: str | None = Query(default=None),
        from_ts: datetime | None = Query(default=None),
        to_ts: datetime | None = Query(default=None),
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> RunsListResponse:
        set_authz_resource(
            request,
            tenant_id=getattr(request.state, "tenant_id", None),
            kind="runtime.run_list",
        )
        scope = require_access_scope(request)
        try:
            runs, page = ctx.run_index.list_runs(
                limit=limit,
                cursor=cursor,
                recipient_ref=continuation_recipient_fingerprint(scope),
                q=q,
                status=status,
                from_ts=from_ts,
                to_ts=to_ts,
                tenant_id=scope.tenant_id,
                cell_id=require_access_cell_id(request, scope=scope),
            )
        except RunIndexCursorError as exc:
            _raise_run_cursor_error(exc)
        source_kinds: list[SourceKind] = [_as_source_kind(run.source_kind) for run in runs]
        record_data_access_audit(
            request,
            resource_id=scope.tenant_id,
            tenant_id=scope.tenant_id,
            metadata={
                "count": len(runs),
                "cursor": page.cursor,
                "next_cursor": page.next_cursor,
            },
        )
        return RunsListResponse(
            meta=build_meta(request, source_kinds=source_kinds),
            page=page,
            runs=runs,
        )

    @router.post(
        "/batch",
        response_model=RunsBatchResponse,
        operation_id="get_runs_batch",
        dependencies=[Depends(_GET_RUNS_BATCH_AUTHZ)],
    )
    def get_runs_batch(
        body: RunsBatchRequest,
        request: Request,
        response: Response,
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> RunsBatchResponse:
        set_authz_resource(
            request,
            tenant_id=getattr(request.state, "tenant_id", None),
            kind="runtime.run_batch",
        )
        runs = []
        source_kinds: list[SourceKind] = []
        for run_id in body.run_ids:
            run = ctx.run_index.get_run_metadata(run_id)
            enforce_run_tenant_access(request, ctx=ctx, run=run)
            run = ctx.run_index.with_current_validity(run)
            runs.append(run.details)
            source_kinds.append(_as_source_kind(run.source_kind))
        record_data_access_audit(
            request,
            resource_id="run.batch",
            tenant_id=getattr(request.state, "tenant_id", None),
            metadata={"count": len(runs)},
        )
        response.headers["Link"] = '</api/v1/runs>; rel="collection"'
        return RunsBatchResponse(
            meta=build_meta(request, source_kinds=source_kinds),
            runs=runs,
        )

    @router.get("/compare", response_model=CompareRunResponse, operation_id="compare_runs")
    def compare_runs(
        request: Request,
        response: Response,
        run_a_id: str = Query(alias="a", min_length=1),
        run_b_id: str = Query(alias="b", min_length=1),
        valid_at: datetime | None = Query(default=None),
        tx_at: datetime | None = Query(default=None),
        t: datetime | None = Query(default=None, alias="t"),
        branch: str | None = Query(default=None),
        snapshot_id: str | None = Query(default=None),
        scenario_id: str | None = Query(default=None),
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> CompareRunResponse:
        run_a = ctx.run_index.get_run(run_a_id)
        run_b = ctx.run_index.get_run(run_b_id)
        enforce_run_tenant_access(request, ctx=ctx, run=run_a)
        enforce_run_tenant_access(request, ctx=ctx, run=run_b)
        temporal_scope = _resolve_compare_temporal_scope(
            ctx,
            run_a,
            run_b,
            response,
            valid_at=valid_at,
            tx_at=tx_at,
            t=t,
            branch=branch,
            snapshot_id=snapshot_id,
            scenario_id=scenario_id,
        )
        set_authz_resource(
            request,
            tenant_id=run_a.details.tenant_id,
            kind="runtime.run_compare",
        )
        frame, comparability, deltas = ctx.compare.build_compare(
            run_a=run_a,
            run_b=run_b,
            temporal_scope=temporal_scope,
            read_candidate_causal_unit=lambda run: _read_compare_candidate_causal_unit(
                request, ctx, run
            ),
        )
        if comparability.blocked_reasons == [
            "no_overlapping_decision_metrics",
            "no_compatible_metric_units",
        ]:
            response.headers["Cache-Control"] = "no-store"
        record_data_access_audit(
            request,
            resource_id=f"{run_a_id}:{run_b_id}",
            tenant_id=run_a.details.tenant_id,
            metadata={
                "comparability": comparability.status,
                "delta_count": len(deltas),
            },
        )
        response.headers["Link"] = (
            f'</api/v1/runs/{run_a_id}>; rel="run-a", </api/v1/runs/{run_b_id}>; rel="run-b"'
        )
        return CompareRunResponse(
            meta=build_meta(request, source_kinds=[run_a.source_kind, run_b.source_kind]),
            temporal_scope=temporal_scope,
            comparison_frame=frame,
            comparability=comparability,
            deltas=deltas,
        )

    @router.get("/live", include_in_schema=False)
    async def stream_runs_live(
        request: Request,
        cursor: str | None = Query(default=None),
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> StreamingResponse:
        set_authz_resource(
            request,
            tenant_id=getattr(request.state, "tenant_id", None),
            kind="runtime.run_list",
        )
        scope = require_access_scope(request)
        record_data_access_audit(
            request,
            resource_id=scope.tenant_id,
            tenant_id=scope.tenant_id,
            outcome="stream_opened",
        )
        policy = LiveStreamPolicy.from_env()
        return StreamingResponse(
            _stream_payloads(
                lambda: _build_runs_live_payload(request, ctx),
                request,
                policy=policy,
            ),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
                "X-SSE-Flow-Control": (
                    f"adaptive; min={policy.min_interval_seconds}; "
                    f"max={policy.max_interval_seconds}; "
                    f"heartbeat={policy.keepalive_seconds}; "
                    f"budget={policy.max_duration_seconds}"
                ),
            },
        )

    @router.post(
        "/{run_id}/production-approval",
        response_model=ProductionApprovalResponse,
        operation_id="create_run_production_approval",
        dependencies=[
            Depends(_CREATE_PRODUCTION_APPROVAL_AUTHZ),
            Depends(_CREATE_PRODUCTION_APPROVAL_STEP_UP),
        ],
    )
    def create_run_production_approval(
        run_id: str,
        body: ProductionApprovalRequest,
        request: Request,
        response: Response,
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> ProductionApprovalResponse:
        run = ctx.run_index.get_run(run_id)
        enforce_run_tenant_access(request, ctx=ctx, run=run)
        tenant_id = run.details.tenant_id
        if tenant_id is None:
            raise service_unavailable(
                "The production approval run has no tenant authority binding",
                code="DS9-RAW-APPROVAL-NOT-AUTHORITY",
            )
        set_authz_resource(
            request,
            tenant_id=tenant_id,
            kind="runtime.production_approval",
        )

        control_service = _control_service_from_request(request)
        scorecard, scorecard_digest = production_approval_inputs_from_bound_request(
            request,
            run_id=run_id,
        )
        artifact_ownership = _artifact_ownership_evidence(
            ctx.store,
            tenant_id=tenant_id,
            cell_id=run.details.cell_id,
        )
        resolver = resolve_production_approval_resolver(request)
        if resolver is None:
            raise service_unavailable(
                "The production approval resolver is not installed",
                code="DS9-DECISION-PRODUCER-MISSING",
            )
        if (
            body.production_basis_ref is None
            or body.production_basis_digest is None
            or body.human_decision_record_ref is None
            or body.human_decision_record_digest is None
        ):
            raise service_unavailable(
                "Signed production basis and human decision record are required",
                code="DS9-DECISION-PRODUCER-MISSING",
            )
        try:
            authority = resolver.authorize_issuance(
                ProductionApprovalIssuanceInput(
                    tenant_id=tenant_id,
                    run_id=run_id,
                    scorecard_ref=cast("str", scorecard.get("quality_scorecard_ref")),
                    scorecard_digest=scorecard_digest,
                    production_basis_ref=body.production_basis_ref,
                    production_basis_digest=body.production_basis_digest,
                    human_decision_record_ref=body.human_decision_record_ref,
                    human_decision_record_digest=body.human_decision_record_digest,
                    expected_consumer="polisyos.runtime.production_approval",
                    expected_audience="polisyos-runtime",
                )
            )
        except (ProductionApprovalResolutionError, ValueError) as exc:
            raise service_unavailable(
                "The production approval inputs are not independently verified",
                code=getattr(exc, "code", "DS9-RAW-APPROVAL-NOT-AUTHORITY"),
            ) from exc
        packet = build_resolved_production_approval_packet(
            authority,
            override=_validated_production_approval_override(request, body),
            artifact_ownership=artifact_ownership,
        )
        scope = require_access_scope(request)
        request_id = ensure_request_id(request)
        try:
            persisted = resolver.persist_authorized_packet(
                authority,
                packet,
                write_context=HumanDecisionWriteContext(
                    tenant_id=tenant_id,
                    cell_id=run.details.cell_id,
                    run_id=run_id,
                    job_id=f"production-approval-http-{request_id}",
                    trace_id=str(getattr(request.state, "trace_id", None) or f"trace-{request_id}"),
                    span_id=str(getattr(request.state, "span_id", None) or f"span-{request_id}"),
                    parent_span_id=None,
                    owner=scope.user_sub or scope.spiffe_id,
                    requested_execution_profile="governed",
                    effective_execution_profile="governed",
                    effective_mode_ref="runtime://production-approval/http",
                ),
            )
        except HumanDecisionPersistenceError as exc:
            raise service_unavailable(
                "The production approval owner format cannot accept a V2 authority packet",
                code=exc.code,
            ) from exc
        approval_packet_ref = {
            "artifact_id": persisted.packet_ref,
            "kind": "runtime.production_approval_packet",
            "media_type": "application/json",
        }
        record_approval_packet = getattr(
            control_service,
            "record_production_approval_packet",
            None,
        )
        if callable(record_approval_packet):
            record_approval_packet(
                run_id=run_id,
                approval_packet_ref=persisted.packet_ref,
                decision=packet.decision,
                request_access_scope=scope,
                scorecard=scorecard,
                approval_packet=packet.model_dump(mode="json", exclude_none=True),
            )
        record_data_access_audit(
            request,
            resource_id=run_id,
            tenant_id=tenant_id,
            outcome="approval_packet_created",
        )
        add_run_link_relations(response, run_id=run_id)
        return ProductionApprovalResponse.model_validate(
            {
                "meta": build_meta(request, source_kinds=[run.source_kind]),
                "run_id": run_id,
                "decision": packet.decision,
                "packet": packet,
                "approval_packet_ref": approval_packet_ref,
                "evidence_bundle_packet_path": None,
            }
        )

    @router.get(
        "/{run_id}/paper",
        response_model=RunPaperPacket,
        dependencies=[Depends(_GET_RUN_PAPER_AUTHZ)],
        operation_id="get_run_paper",
        summary="Get the replay-bound paper projection for one verified run",
        responses=CANONICAL_PROFILE_REFUSAL_RESPONSES,
    )
    def get_run_paper(
        run_id: str,
        request: Request,
        response: Response,
        replay_query: Annotated[RunPaperReplayQuery, Depends()],
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> RunPaperPacket:
        run = ctx.run_index.get_run(run_id)
        enforce_run_tenant_access(request, ctx=ctx, run=run)
        scope = require_access_scope(request)
        audience = _require_run_paper_audience(request)
        set_authz_resource(
            request,
            tenant_id=run.details.tenant_id,
            kind="runtime.run_paper",
            artifact_id=(
                str(run.details.manifest_ref.artifact_id)
                if run.details.manifest_ref is not None
                else None
            ),
        )
        container = get_runtime_container(request)
        service = RunPaperProjectionService(
            store=ctx.store,
            core_runs_root=ctx.core_runs_root,
            tenant_id=scope.tenant_id,
            admit_capacity_source=partial(_admit_run_paper_capacity_source, request),
            admit_proposal_only=partial(_admit_proposal_only_paper, request, ctx),
            decision_validity_reader=container.decision_validity_service if container else None,
            claim_ledger_owner=container.claim_ledger_owner if container else None,
        )
        packet = _resolve_replay_bound_paper_packet(
            request,
            run_id=run_id,
            service=service,
            replay_syntax_code="run_paper_replay_syntax_invalid",
            replay_conflict_code="run_paper_replay_conflict",
            source_invalid_code="run_paper_source_invalid",
        )
        _enroll_run_paper_delivery(
            request,
            ctx=ctx,
            run_id=run_id,
            service=service,
            packet=packet,
        )
        record_data_access_audit(
            request,
            resource_id=run_id,
            tenant_id=run.details.tenant_id,
            outcome="run_paper_projected",
            metadata={
                "paper_projection_hash": packet.projection_hash,
                "audience": audience.value,
                "basis_binding_status": (
                    packet.basis_binding.binding_status
                    if packet.basis_binding is not None
                    else "not_established"
                ),
                "basis_binding": (
                    packet.basis_binding.model_dump(mode="json")
                    if packet.basis_binding is not None
                    else None
                ),
            },
        )
        add_run_link_relations(response, run_id=run_id)
        response.headers["Cache-Control"] = "no-store"
        return packet

    @router.get(
        "/{run_id}/case-inspection",
        response_model=CaseInspectionResponse,
        dependencies=[Depends(_GET_CASE_INSPECTION_AUTHZ)],
        operation_id="get_case_inspection",
        summary="Inspect the frozen case slot for one verified run",
        responses=CANONICAL_PROFILE_REFUSAL_RESPONSES,
    )
    def get_case_inspection(
        run_id: str,
        request: Request,
        response: Response,
        replay_query: Annotated[RunPaperReplayQuery, Depends()],
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> CaseInspectionResponse:
        try:
            run = ctx.run_index.get_run(run_id)
        except KeyError as exc:
            raise not_found(
                "Case inspection run was not found",
                code="case_inspection_run_not_found",
            ) from exc
        enforce_run_tenant_access(request, ctx=ctx, run=run)
        scope = require_access_scope(request)
        audience = _require_run_paper_audience(request)
        set_authz_resource(
            request,
            tenant_id=run.details.tenant_id,
            kind="runtime.case_inspection",
            artifact_id=(
                str(run.details.manifest_ref.artifact_id)
                if run.details.manifest_ref is not None
                else None
            ),
        )
        container = get_runtime_container(request)
        service = CaseInspectionService(
            RunPaperProjectionService(
                store=ctx.store,
                core_runs_root=ctx.core_runs_root,
                tenant_id=scope.tenant_id,
                admit_capacity_source=partial(_admit_run_paper_capacity_source, request),
                admit_proposal_only=partial(_admit_proposal_only_paper, request, ctx),
                decision_validity_reader=(
                    container.decision_validity_service if container else None
                ),
                claim_ledger_owner=container.claim_ledger_owner if container else None,
            )
        )
        packet = _resolve_replay_bound_paper_packet(
            request,
            run_id=run_id,
            service=service,
            replay_syntax_code="case_inspection_replay_syntax_invalid",
            replay_conflict_code="case_inspection_replay_pin_mismatch",
            source_invalid_code="case_inspection_source_invalid",
            missing_run_code="case_inspection_run_not_found",
            missing_run_message="Case inspection run was not found",
        )
        _enroll_run_paper_delivery(
            request,
            ctx=ctx,
            run_id=run_id,
            service=service,
            packet=packet,
        )
        record_data_access_audit(
            request,
            resource_id=run_id,
            tenant_id=run.details.tenant_id,
            outcome="case_inspection_projected",
            metadata={"audience": audience.value},
        )
        add_run_link_relations(response, run_id=run_id)
        response.headers["Cache-Control"] = "no-store"
        return packet

    @router.get(
        "/{run_id}/design-workspace",
        response_model=RunDesignWorkspaceProjection,
        dependencies=[Depends(_GET_CASE_INSPECTION_AUTHZ)],
        operation_id="get_run_design_workspace",
        summary="Read the selected local design workspace for a verified case",
        responses={
            200: {
                "headers": {"Cache-Control": {"schema": {"type": "string", "const": "no-store"}}},
                "content": {
                    "application/json": {
                        "example": RUN_DESIGN_WORKSPACE_MISSING_EXAMPLE.model_dump(mode="json"),
                    },
                },
            },
        },
    )
    def get_run_design_workspace(
        run_id: str,
        request: Request,
        response: Response,
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> RunDesignWorkspaceProjection:
        try:
            run = ctx.run_index.get_run(run_id)
        except KeyError as exc:
            raise not_found(
                "The selected design workspace was not found", code="design_workspace_not_found"
            ) from exc
        enforce_run_tenant_access(request, ctx=ctx, run=run)
        container = get_runtime_container(request)
        projection = (
            read_run_design_workspace(
                run,
                store=ctx.store,
                core_runs_root=ctx.core_runs_root,
                profiles=container.config.overrides.run_design_workspace_profiles,
            )
            if container is not None and container.deployment_policy.default_profile == "dev"
            else None
        )
        if projection is None:
            raise not_found(
                "The selected design workspace was not found", code="design_workspace_not_found"
            )
        set_authz_resource(request, tenant_id=run.details.tenant_id, kind="runtime.case_inspection")
        record_data_access_audit(
            request,
            resource_id=run_id,
            tenant_id=run.details.tenant_id,
            outcome="design_workspace_projected",
            metadata={"bundle_status": projection.status, "rule_version": projection.rule_version},
        )
        response.headers["Cache-Control"] = "no-store"
        add_run_link_relations(response, run_id=run_id)
        return projection

    @router.get(
        "/{run_id}/design-workspace-executor",
        response_model=RunDesignWorkspaceExecutorProjection,
        dependencies=[Depends(_GET_DESIGN_WORKSPACE_EXECUTOR_AUTHZ)],
        operation_id="get_run_design_workspace_executor",
        summary="Read an appointed executor's local candidate and preparation step",
        responses={
            200: {
                "headers": {"Cache-Control": {"schema": {"type": "string", "const": "no-store"}}},
            },
        },
    )
    def get_run_design_workspace_executor(
        run_id: str,
        request: Request,
        response: Response,
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> RunDesignWorkspaceExecutorProjection:
        try:
            run = ctx.run_index.get_run(run_id)
        except KeyError as exc:
            raise not_found(
                "The appointed executor workspace was not found",
                code="design_workspace_executor_not_found",
            ) from exc
        enforce_run_tenant_access(request, ctx=ctx, run=run)
        container = get_runtime_container(request)
        projection = (
            read_run_design_workspace_executor(
                run,
                store=ctx.store,
                core_runs_root=ctx.core_runs_root,
                profiles=container.config.overrides.run_design_workspace_profiles,
            )
            if container is not None and container.deployment_policy.default_profile == "dev"
            else None
        )
        if projection is None:
            raise not_found(
                "The appointed executor workspace was not found",
                code="design_workspace_executor_not_found",
            )
        set_authz_resource(
            request, tenant_id=run.details.tenant_id, kind="runtime.run.design_workspace_executor"
        )
        record_data_access_audit(
            request,
            resource_id=run_id,
            tenant_id=run.details.tenant_id,
            outcome="design_workspace_executor_projected",
            metadata={"bundle_status": projection.status, "rule_version": projection.rule_version},
        )
        response.headers["Cache-Control"] = "no-store"
        add_run_link_relations(response, run_id=run_id)
        return projection

    @router.get(
        "/{run_id}/decision-packets/{packet_id}/candidate-hte",
        response_model=CandidateDecisionPacketHTEProjection,
        operation_id="get_run_candidate_hte_packet",
    )
    def get_run_candidate_hte_packet(
        run_id: str,
        packet_id: str,
        request: Request,
        manifest_profile_sha256: str = Query(..., min_length=1, max_length=128),
        _authorization: Any = Depends(_GET_RUN_CANDIDATE_PACKET_AUTHZ),
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> CandidateDecisionPacketHTEProjection:
        """Expose one exact packet's candidate HTE after required run authorization."""
        del _authorization
        scope = require_access_scope(request)
        try:
            packet_run = ctx.run_index.get_run(run_id)
        except (KeyError, TypeError, ValueError) as exc:
            raise not_found("Run was not found", code="run_not_found") from exc
        if (
            packet_run.run_id != run_id
            or packet_run.details.run_id != run_id
            or packet_run.source_kind != "core_run"
        ):
            raise conflict(
                "The decision-packet owner run is not a resolved Core run",
                code="candidate_packet_run_identity_not_established",
            )
        if (
            not packet_run.details.tenant_id
            or not packet_run.details.cell_id
            or scope.tenant_id != packet_run.details.tenant_id
            or scope.cell_id != packet_run.details.cell_id
        ):
            raise conflict(
                "The decision-packet owner run is outside the verified tenant/cell scope",
                code="candidate_packet_run_scope_not_established",
            )
        try:
            packet_ref = require_exact_candidate_packet_ref(
                indexed_packet_ref=packet_run.decision_packet_ref,
                requested_packet_id=packet_id,
                requested_manifest_profile_sha256=manifest_profile_sha256,
            )
            bounded_read = read_core_json_artifact_bounded(
                ctx.store,
                packet_ref,
                limits=DECISION_PACKET_CANDIDATE_READ_LIMITS,
            )
            packet_payload = validate_bounded_candidate_packet(
                bounded_read=bounded_read,
                selected_ref=packet_ref,
            )
            candidate_status, source_run_id = candidate_packet_source_selector(packet_payload)
            require_same_candidate_source_run(
                packet_run_id=packet_run.run_id,
                source_run_id=source_run_id,
            )
            require_candidate_projection_scope(
                scope_tenant_id=scope.tenant_id,
                scope_cell_id=scope.cell_id,
                packet_tenant_id=packet_run.details.tenant_id,
                packet_cell_id=packet_run.details.cell_id,
                source_tenant_id=packet_run.details.tenant_id,
                source_cell_id=packet_run.details.cell_id,
            )
        except CandidatePacketProjectionRefusalError as exc:
            raise conflict(
                "The packet-bound HTE candidate is not established",
                code=exc.code,
            ) from exc
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise conflict(
                "The exact bounded DecisionPacket profile could not be established",
                code="candidate_packet_bounded_read_refused",
            ) from exc

        record_data_access_audit(
            request,
            resource_id=packet_run.run_id,
            resource_kind="runtime.run.decision_packet_candidate",
            tenant_id=packet_run.details.tenant_id,
            metadata={
                "decision_packet_id": str(packet_ref.artifact_id),
                "manifest_profile_sha256": packet_ref.manifest_profile_sha256,
                "source_run_id": source_run_id,
            },
        )
        record_data_access_audit(
            request,
            resource_id=source_run_id,
            resource_kind="runtime.run.method_execution_selection",
            tenant_id=packet_run.details.tenant_id,
            metadata={
                "decision_packet_id": str(packet_ref.artifact_id),
                "packet_owner_run_id": packet_run.run_id,
            },
        )

        fresh_source = None
        if candidate_status == "selected":
            control_service = _control_service_from_request(request)
            resolve_source = getattr(
                control_service,
                "resolve_completed_method_hte_selection",
                None,
            )
            if not callable(resolve_source):
                raise service_unavailable(
                    "The completed HTE source owner is unavailable",
                    code="completed_hte_source_owner_unavailable",
                )
            fresh_source = resolve_source(
                source_run_id=source_run_id,
                tenant_id=scope.tenant_id,
                cell_id=scope.cell_id,
            )
        try:
            return project_candidate_hte_packet(
                packet_payload=packet_payload,
                packet_run_id=packet_run.run_id,
                packet_ref=packet_ref,
                source_run_id_selector=source_run_id,
                fresh_source=fresh_source,
                reader_at=datetime.now(UTC),
            )
        except CandidatePacketProjectionRefusalError as exc:
            raise conflict(
                "The packet-bound HTE candidate does not reconcile to its owner",
                code=exc.code,
            ) from exc

    @router.get(
        "/{run_id}/model-input-use/{job_id}/n5-result",
        response_model=RunModelInputUseN5SuccessorResponse,
        operation_id="get_run_model_input_use_n5_result",
        responses=CANONICAL_PROFILE_REFUSAL_RESPONSES,
    )
    def get_run_model_input_use_n5_result(
        run_id: str,
        job_id: str,
        request: Request,
        authz_proof: BoundActionPermissionVerification = Depends(
            _GET_RUN_MODEL_INPUT_USE_RESULT_AUTHZ
        ),
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> RunModelInputUseN5SuccessorResponse:
        """Read one exact accepted action's candidate-only N5 result."""
        review_scope = require_access_scope(request)
        if type(authz_proof) is not BoundActionPermissionVerification:
            raise forbidden(
                "The model-input result request lacks its exact owned run and job binding",
                code="authorization_binding_context_missing",
            )
        bound_resource = authz_proof.bound_resource
        if (
            authz_proof.verification.requirement
            is not _GET_RUN_MODEL_INPUT_USE_RESULT_AUTHZ.requirement
            or type(bound_resource) is not BoundAuthorizationResource
            or bound_resource.requirement is not _GET_RUN_MODEL_INPUT_USE_RESULT_AUTHZ.requirement
            or bound_resource.authority is not BindingAuthority.OWNERSHIP_VERIFIED
            or bound_resource.resource_kind
            != "runtime.run.model_input_use_result.ownership_verified"
            or bound_resource.tenant_id != review_scope.tenant_id
            or not review_scope.cell_id
        ):
            raise forbidden(
                "The model-input result request lacks its exact owned run and job binding",
                code="authorization_binding_context_missing",
            )
        selectors = dict(bound_resource.canonical_selectors)
        try:
            selector_binding_matches = (
                json.loads(selectors["run_id"]) == run_id
                and json.loads(selectors["job_id"]) == job_id
                and json.loads(selectors["cell_id"]) == review_scope.cell_id
                and isinstance(json.loads(selectors["core_run_id"]), str)
            )
        except (KeyError, TypeError, ValueError):
            selector_binding_matches = False
        if not selector_binding_matches:
            raise forbidden(
                "The model-input result selectors differ from the owned binding",
                code="authorization_binding_context_mismatch",
            )
        set_authz_resource(
            request,
            tenant_id=review_scope.tenant_id,
            kind="runtime.run.model_input_use_result",
            artifact_id=job_id,
        )
        control_service = _control_service_from_request(request)
        if control_service is None:
            raise service_unavailable(
                "The model-input action result reader is unavailable",
                code="model_input_use_result_reader_unavailable",
            )
        try:
            projection = _model_input_use_n5_successor_projection(
                run_id=run_id,
                action_job_id=job_id,
                tenant_id=review_scope.tenant_id,
                cell_id=review_scope.cell_id,
                store=ctx.store,
                control_service=control_service,
                action_service=resolve_acquisition_action_service(request),
            )
        except KeyError as exc:
            raise not_found(
                "The requested model-input action was not found for this run",
                code="model_input_use_action_not_found",
            ) from exc
        except ArtifactOwnershipError as exc:
            raise forbidden(
                "The requested model-input result is outside this run scope",
                code="model_input_use_result_scope_refused",
            ) from exc
        except PermissionError as exc:
            raise service_unavailable(
                "The model-input action result reader could not access its backing storage",
                code="model_input_use_result_reader_permission_unavailable",
            ) from exc
        record_data_access_audit(
            request,
            resource_id=job_id,
            resource_kind="runtime.run.model_input_use_result",
            tenant_id=review_scope.tenant_id,
            metadata={
                "view": "model_input_use_n5_successor",
                "result_status": projection.result_status,
            },
        )
        return RunModelInputUseN5SuccessorResponse(
            meta=build_meta(request, source_kinds=["core_run"]),
            result=projection,
        )

    @router.get(
        "/{run_id}",
        response_model=RunDetailsResponse,
        operation_id="get_run_details",
        responses=CANONICAL_PROFILE_REFUSAL_RESPONSES,
    )
    def get_run_details(
        run_id: str,
        request: Request,
        response: Response,
        valid_at: datetime | None = Query(default=None),
        tx_at: datetime | None = Query(default=None),
        t: datetime | None = Query(default=None, alias="t"),
        branch: str | None = Query(default=None),
        snapshot_id: str | None = Query(default=None),
        scenario_id: str | None = Query(default=None),
        include_retained_fabric_input_scope: bool = Query(default=False),
        model_input_actions_cursor: str | None = Query(default=None),
        model_input_observations_cursor: str | None = Query(default=None),
        model_input_page_size: int = Query(
            default=MODEL_INPUT_INVENTORY_PAGE_SIZE, ge=1, le=MODEL_INPUT_INVENTORY_PAGE_SIZE
        ),
        method_selection_authorization: OptionalActionPermissionResult = Depends(
            _GET_RUN_METHOD_SELECTION_AUTHZ
        ),
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> RunDetailsResponse:
        model_input_use_actions = None
        model_input_initial_observations = None
        if (
            include_retained_fabric_input_scope
            or model_input_actions_cursor is not None
            or model_input_observations_cursor is not None
        ):
            response.headers["Cache-Control"] = "no-store"
        review_scope = require_access_scope(request)
        run = _resolve_method_execution_indexed_run(
            ctx,
            request,
            review_scope,
            run_id,
            allow_completed_nl_alias=True,
        )
        enforce_run_tenant_access(request, ctx=ctx, run=run)
        run = ctx.run_index.with_current_validity(run)
        temporal_scope = _resolve_temporal_scope(
            ctx,
            run,
            response,
            surface="run_details",
            valid_at=valid_at,
            tx_at=tx_at,
            t=t,
            branch=branch,
            snapshot_id=snapshot_id,
            scenario_id=scenario_id,
        )
        if temporal_scope is None and method_selection_authorization.allowed:
            run = _recover_authorized_run_details(
                request, ctx=ctx, run_id=run_id, run=run, scope=review_scope
            )
        set_authz_resource(
            request,
            tenant_id=run.details.tenant_id,
            kind="runtime.run",
            artifact_id=(
                str(run.details.manifest_ref.artifact_id) if run.details.manifest_ref else None
            ),
        )
        record_data_access_audit(
            request,
            resource_id=run_id,
            tenant_id=run.details.tenant_id,
        )
        add_run_link_relations(response, run_id=run.run_id)
        run_details = ctx.temporal.project_run_details(run.details, temporal_scope)

        # These enrichments are current views with no independently bound record-time.
        # A scoped historical read therefore returns only the temporally projected run.
        if temporal_scope is None:
            if not method_selection_authorization.allowed:
                method_execution_projection = DirectMethodExecutionRunProjection(
                    status="withheld",
                    limitations=("selected_view_permission_required",),
                )
                record_data_access_audit(
                    request,
                    resource_id=run_id,
                    resource_kind="runtime.run.method_execution_selection",
                    tenant_id=run.details.tenant_id,
                    outcome="denied",
                    metadata={"view": "selected_method_execution"},
                )
            elif (
                not run.details.tenant_id
                or review_scope.tenant_id != run.details.tenant_id
                or not run.details.cell_id
                or review_scope.cell_id != run.details.cell_id
            ):
                method_execution_projection = DirectMethodExecutionRunProjection(
                    status="withheld",
                    limitations=("owned_run_cell_scope_required",),
                )
                record_data_access_audit(
                    request,
                    resource_id=run_id,
                    resource_kind="runtime.run.method_execution_selection",
                    tenant_id=run.details.tenant_id,
                    outcome="denied",
                    metadata={"view": "selected_method_execution"},
                )
            else:
                record_data_access_audit(
                    request,
                    resource_id=run_id,
                    resource_kind="runtime.run.method_execution_selection",
                    tenant_id=run.details.tenant_id,
                    metadata={"view": "selected_method_execution"},
                )
                control_service = _control_service_from_request(request)
                read_method_execution_projection = getattr(
                    control_service,
                    "get_observational_method_run_projection",
                    None,
                )
                if callable(read_method_execution_projection):
                    method_execution_projection = read_method_execution_projection(
                        run_id=run_id,
                        expected_job_id=run.details.control_job_id,
                        tenant_id=run.details.tenant_id,
                        cell_id=run.details.cell_id,
                    )
                    if not isinstance(
                        method_execution_projection,
                        DirectMethodExecutionRunProjection,
                    ):
                        raise service_unavailable(
                            "The selected method execution projection is unavailable",
                            code="method_execution_projection_contract_invalid",
                        )
                else:
                    method_execution_projection = DirectMethodExecutionRunProjection(
                        status="unavailable",
                        limitations=("execution_outcome_not_established",),
                    )
            updates: dict[str, Any] = {
                "method_execution_selection": method_execution_projection,
            }

            if (
                not method_selection_authorization.allowed
                or not run.details.tenant_id
                or review_scope.tenant_id != run.details.tenant_id
                or not run.details.cell_id
                or review_scope.cell_id != run.details.cell_id
            ):
                record_data_access_audit(
                    request,
                    resource_id=run_id,
                    resource_kind="runtime.run.conditional_transport_candidate",
                    tenant_id=run.details.tenant_id,
                    outcome="denied",
                    metadata={"view": "conditional_transport_candidate"},
                )
            else:
                conditional_transport_candidate = _conditional_transport_candidate_for_indexed_run(
                    run, store=ctx.store
                )
                if conditional_transport_candidate is not None:
                    updates["conditional_transport_candidate"] = conditional_transport_candidate
                    record_data_access_audit(
                        request,
                        resource_id=run_id,
                        resource_kind="runtime.run.conditional_transport_candidate",
                        tenant_id=run.details.tenant_id,
                        outcome="conditional_transport_candidate_projected",
                        metadata={"view": "conditional_transport_candidate"},
                    )

            if include_retained_fabric_input_scope:
                retained_scope = (
                    read_retained_fabric_input_scope(run, store=ctx.store, scope=review_scope)
                    if method_selection_authorization.allowed
                    else None
                )
                if retained_scope is not None:
                    updates["retained_fabric_input_scope"] = retained_scope
                    record_data_access_audit(
                        request,
                        resource_id=run_id,
                        resource_kind="runtime.run.retained_fabric_input_scope",
                        tenant_id=run.details.tenant_id,
                        metadata={"view": "retained_fabric_input_scope"},
                    )

            control_service = _control_service_from_request(request)
            operator_diagnostic = _latest_control_operator_diagnostic(control_service, run_id)
            policy_design_case_projection = _latest_control_policy_projection(
                control_service,
                run_id,
            )
            get_method_execution_producer_diagnostic = getattr(
                control_service,
                "get_method_execution_producer_diagnostic",
                None,
            )
            if callable(get_method_execution_producer_diagnostic):
                producer_diagnostic = get_method_execution_producer_diagnostic(
                    run_id=run_id,
                    tenant_id=run.details.tenant_id,
                    cell_id=run.details.cell_id,
                )
                if isinstance(producer_diagnostic, MethodExecutionProducerDiagnostic):
                    updates["method_execution_producer_diagnostic"] = producer_diagnostic

            candidate_simulation = _candidate_simulation_for_indexed_run(
                run,
                store=ctx.store,
                control_service=control_service,
            )
            if candidate_simulation is not None:
                updates["candidate_simulation"] = candidate_simulation
            n4_source_replays: dict[
                tuple[str, str, str, str | None], GenerationSourceHandoff | None
            ] = {}
            generic_cycle_simulation = _generic_cycle_simulation_projection(
                run_id=run.details.run_id,
                tenant_id=run.details.tenant_id,
                cell_id=run.details.cell_id,
                root_artifacts=tuple(run.details.root_artifacts),
                store=ctx.store,
                control_service=control_service,
                _n4_source_replays=n4_source_replays,
            )
            if generic_cycle_simulation is not None:
                updates["generic_cycle_simulation"] = _generic_acquisition_history_projection(
                    generic_cycle_simulation,
                    run_id=run.details.run_id,
                    tenant_id=run.details.tenant_id,
                    cell_id=run.details.cell_id,
                    store=ctx.store,
                    control_service=control_service,
                    _n4_source_replays=n4_source_replays,
                )
            if (
                review_scope.tenant_id == run.details.tenant_id
                and review_scope.cell_id == run.details.cell_id
            ):
                recipient_ref = continuation_recipient_fingerprint(review_scope)
                try:
                    model_input_use_actions = _model_input_use_actions_for_indexed_run(
                        run,
                        store=ctx.store,
                        control_service=control_service,
                        window=RunInventoryWindow(
                            limit=model_input_page_size,
                            cursor=model_input_actions_cursor,
                            recipient_ref=recipient_ref,
                        ),
                    )
                    model_input_initial_observations = (
                        _model_input_initial_observations_for_indexed_run(
                            run,
                            store=ctx.store,
                            control_service=control_service,
                            window=RunInventoryWindow(
                                limit=model_input_page_size,
                                cursor=model_input_observations_cursor,
                                recipient_ref=recipient_ref,
                            ),
                        )
                    )
                except RunIndexCursorError as exc:
                    _raise_run_cursor_error(exc)
                if model_input_use_actions is not None:
                    updates["model_input_use_actions"] = model_input_use_actions
                if model_input_initial_observations is not None:
                    updates["model_input_initial_observations"] = model_input_initial_observations
                if (
                    model_input_use_actions is not None and model_input_use_actions.page is not None
                ) or (
                    model_input_initial_observations is not None
                    and model_input_initial_observations.page is not None
                ):
                    response.headers["Cache-Control"] = "no-store"
            if operator_diagnostic is not None:
                updates["operator_diagnostic"] = operator_diagnostic
            if policy_design_case_projection is not None:
                updates["policy_design_case_projection"] = policy_design_case_projection
            run_details = run_details.model_copy(update=updates)

        for requested_cursor, inventory in (
            (model_input_actions_cursor, model_input_use_actions),
            (model_input_observations_cursor, model_input_initial_observations),
        ):
            if requested_cursor is not None and (
                inventory is None
                or inventory.page is None
                or inventory.page.cursor != requested_cursor
            ):
                _raise_run_cursor_error(RunIndexCursorError("snapshot_stale"))
        return RunDetailsResponse(
            meta=build_meta(request, source_kinds=[run.source_kind]),
            temporal_scope=temporal_scope,
            run=run_details,
        )

    @router.get(
        "/{run_id}/method-metrics",
        response_model=MethodMetricProjectionResponse,
        operation_id="get_run_method_metrics",
        dependencies=[Depends(_GET_RUN_METHOD_METRICS_AUTHZ)],
    )
    def get_run_method_metrics(
        run_id: str,
        request: Request,
        ctx: Annotated[RuntimeApiContext, Depends(get_runtime_api_context)],
    ) -> MethodMetricProjectionResponse:
        """Return only the bounded current AD01 metric projection for an owned run."""
        scope = require_access_scope(request)
        run = _resolve_bound_method_metric_indexed_run(ctx, request, scope, run_id)
        enforce_run_tenant_access(request, ctx=ctx, run=run)
        if (
            not run.details.tenant_id
            or scope.tenant_id != run.details.tenant_id
            or not run.details.cell_id
            or scope.cell_id != run.details.cell_id
        ):
            raise forbidden(
                "Method metric projections require the verified run tenant and cell scope",
                code="method_metric_projection_scope_mismatch",
            )
        set_authz_resource(
            request,
            tenant_id=run.details.tenant_id,
            kind="runtime.run.method_metrics",
            artifact_id=(
                str(run.details.manifest_ref.artifact_id)
                if run.details.manifest_ref is not None
                else None
            ),
        )
        control_service = _control_service_from_request(request)
        read_projection = getattr(
            control_service,
            "read_current_admitted_method_metric_projection",
            None,
        )

        def read_selected_projection() -> tuple[
            Literal["selected", "verification_missing", "invalid"],
            ArtifactRef | None,
            tuple[Any, ...],
            tuple[str, ...],
        ]:
            if not callable(read_projection):
                return (
                    "verification_missing",
                    None,
                    (),
                    ("current_method_metric_owner_unavailable",),
                )
            projection = read_projection(
                run_id=run_id,
                tenant_id=run.details.tenant_id,
                cell_id=run.details.cell_id,
            )
            status = getattr(projection, "status", None)
            vector_ref = getattr(projection, "vector_ref", None)
            observations = tuple(getattr(projection, "observations", ()))
            limitations = tuple(getattr(projection, "limitations", ()))
            if status not in {"selected", "verification_missing", "invalid"}:
                raise service_unavailable(
                    "The current method metric projection is unavailable",
                    code="method_metric_projection_read_unavailable",
                )
            if vector_ref is not None and type(vector_ref) is not ArtifactRef:
                dump = getattr(vector_ref, "model_dump", None)
                if not callable(dump):
                    raise service_unavailable(
                        "The current method metric projection has an invalid selected ref",
                        code="method_metric_projection_read_invalid",
                    )
                try:
                    vector_ref = ArtifactRef.model_validate(dump(mode="json"))
                except (TypeError, ValueError) as exc:
                    raise service_unavailable(
                        "The current method metric projection has an invalid selected ref",
                        code="method_metric_projection_read_invalid",
                    ) from exc
            return status, vector_ref, observations, limitations

        (
            projection_status,
            projection_vector_ref,
            projection_observations,
            projection_limitations,
        ) = read_selected_projection()
        candidate_score = None
        read_candidate_score = getattr(
            control_service, "read_current_completed_ex_ante_candidate_score", None
        )
        if projection_status == "selected" and callable(read_candidate_score):
            candidate_score = read_candidate_score(
                run_id=run_id, tenant_id=run.details.tenant_id, cell_id=run.details.cell_id
            )
            if not isinstance(candidate_score, MethodMetricCandidateScore):
                raise service_unavailable(
                    "The current candidate score projection is unavailable",
                    code="method_metric_candidate_score_invalid",
                )
            # Score replay can be long. Re-read the current projection after it,
            # and never join a score to a different selected vector profile.
            (
                projection_status,
                projection_vector_ref,
                projection_observations,
                projection_limitations,
            ) = read_selected_projection()
            if candidate_score.status == "selected" and (
                projection_status != "selected"
                or candidate_score.source_vector_ref != projection_vector_ref
            ):
                candidate_score = MethodMetricCandidateScore(
                    status="verification_missing",
                    limitations=("candidate_score_selection_changed_during_read",),
                )
        _resolve_bound_method_metric_indexed_run(ctx, request, scope, run_id)
        record_data_access_audit(
            request,
            resource_id=run_id,
            resource_kind="runtime.run.method_metrics",
            tenant_id=run.details.tenant_id,
            outcome=f"method_metric_projection_{projection_status}",
        )
        observations = tuple(
            item.model_dump(mode="json") if hasattr(item, "model_dump") else item
            for item in projection_observations
        )
        return MethodMetricProjectionResponse(
            meta=build_meta(request, source_kinds=[_as_source_kind(run.source_kind)]),
            run_id=run_id,
            status=projection_status,
            vector_ref=projection_vector_ref,
            observations=observations,
            limitations=projection_limitations,
            candidate_score=candidate_score,
        )

    @router.get(
        "/{run_id}/method-metric-comparison",
        response_model=CompletedExAnteCandidateComparisonResponse,
        operation_id="get_run_method_metric_comparison",
        dependencies=[Depends(_GET_RUN_METHOD_COMPARISON_AUTHZ)],
    )
    def get_run_method_metric_comparison(
        run_id: str,
        request: Request,
        ctx: Annotated[RuntimeApiContext, Depends(get_runtime_api_context)],
    ) -> CompletedExAnteCandidateComparisonResponse:
        """Recompute a completed run's candidate-only comparison under current scope."""
        scope = require_access_scope(request)
        run = _resolve_bound_method_metric_indexed_run(ctx, request, scope, run_id)
        enforce_run_tenant_access(request, ctx=ctx, run=run)
        if (
            not run.details.tenant_id
            or scope.tenant_id != run.details.tenant_id
            or not run.details.cell_id
            or scope.cell_id != run.details.cell_id
        ):
            raise forbidden(
                "Method metric comparisons require the verified run tenant and cell scope",
                code="method_metric_projection_scope_mismatch",
            )
        set_authz_resource(
            request,
            tenant_id=run.details.tenant_id,
            kind="runtime.run.method_metrics",
            artifact_id=(
                str(run.details.manifest_ref.artifact_id)
                if run.details.manifest_ref is not None
                else None
            ),
        )
        control_service = _control_service_from_request(request)
        read_comparison = getattr(
            control_service, "read_current_completed_ex_ante_comparison", None
        )
        if callable(read_comparison):
            comparison = read_comparison(
                run_id=run_id, tenant_id=run.details.tenant_id, cell_id=run.details.cell_id
            )
            if comparison is not None and not isinstance(
                comparison, CompletedExAnteCandidateRanking
            ):
                raise service_unavailable(
                    "The current candidate comparison is unavailable",
                    code="method_metric_candidate_comparison_invalid",
                )
        else:
            comparison = CompletedExAnteCandidateRanking(
                status="verification_missing",
                limitations=("current_candidate_comparison_owner_unavailable",),
            )
        _resolve_bound_method_metric_indexed_run(ctx, request, scope, run_id)
        _require_bound_comparison_members(request, comparison)
        record_data_access_audit(
            request,
            resource_id=run_id,
            resource_kind="runtime.run.method_metrics",
            tenant_id=run.details.tenant_id,
            outcome=(
                f"method_metric_comparison_{comparison.status}"
                if comparison
                else "method_metric_comparison_not_requested"
            ),
        )
        return CompletedExAnteCandidateComparisonResponse(
            meta=build_meta(request, source_kinds=[_as_source_kind(run.source_kind)]),
            run_id=run_id,
            candidate_comparison=comparison,
        )

    @router.post(
        "/{run_id}/predictive-calibration",
        response_model=PredictiveCalibrationResponse,
        operation_id="create_run_predictive_calibration",
        status_code=201,
        dependencies=[Depends(_CREATE_RUN_PREDICTIVE_CALIBRATION_AUTHZ)],
    )
    def create_run_predictive_calibration(
        run_id: str,
        body: PredictiveCalibrationRequest,
        request: Request,
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> PredictiveCalibrationResponse:
        if not ctx.allow_candidate_run_predictive_calibration_surface:
            raise service_unavailable(
                "Candidate predictive diagnostics are not enabled on this runtime",
                code="candidate_predictive_diagnostic_surface_disabled",
            )
        run = ctx.run_index.get_run(run_id)
        enforce_run_tenant_access(request, ctx=ctx, run=run)
        scope = require_access_scope(request)
        actor_subject, actor_tenant_id, _actor_identity_id, _actor_roles = (
            principal_from_access_scope(scope)
        )
        if (
            actor_tenant_id != run.details.tenant_id
            or not scope.cell_id
            or scope.cell_id != run.details.cell_id
        ):
            raise forbidden(
                "Predictive diagnostics require the verified run tenant and cell scope",
                code="predictive_calibration_scope_mismatch",
            )
        set_authz_resource(
            request,
            tenant_id=run.details.tenant_id,
            kind="runtime.run.predictive_calibration",
            artifact_id=(
                str(run.details.manifest_ref.artifact_id) if run.details.manifest_ref else None
            ),
        )
        control_service = _control_service_from_request(request)
        event_log = getattr(control_service, "_diagnostic_event_log", None)
        if event_log is None:
            raise service_unavailable(
                "Run diagnostic event log is unavailable",
                code="predictive_calibration_event_log_unavailable",
            )
        candidate_simulation = _candidate_simulation_for_indexed_run(
            run,
            store=ctx.store,
            control_service=control_service,
        )
        if candidate_simulation is not None:
            run = replace(
                run,
                details=run.details.model_copy(
                    update={"candidate_simulation": candidate_simulation}
                ),
            )
        try:
            resolved = _run_predictive_calibration_with_service_source(
                control_service,
                produce_run_predictive_calibration,
                store=ctx.store,
                run=run,
                request=body,
                event_log=event_log,
                event_scope={
                    "run_id": run.details.run_id,
                    "job_id": run.details.control_job_id or "",
                    "tenant_id": scope.tenant_id,
                    "cell_id": scope.cell_id or "",
                },
                actor_subject=actor_subject,
            )
        except PredictiveCalibrationError as exc:
            if exc.code in {
                "predictive_calibration_intent_conflict",
                "predictive_calibration_legacy_intent_scope_unverifiable",
                "predictive_calibration_intent_in_progress",
                "predictive_calibration_intent_recovery_required",
                "predictive_calibration_completed_intent_result_unresolved",
            }:
                raise conflict(str(exc), code=exc.code) from exc
            raise unprocessable_entity(str(exc), code=exc.code) from exc
        return PredictiveCalibrationResponse(
            meta=build_meta(request, source_kinds=[_as_source_kind(run.source_kind)]),
            association_ref=resolved.association_ref,
            association=resolved.association,
            observed_outcome_level=resolved.observed_outcome_level,
        )

    @router.get(
        "/{run_id}/predictive-calibration",
        response_model=PredictiveCalibrationResponse,
        operation_id="get_run_predictive_calibration",
        dependencies=[Depends(_GET_RUN_PREDICTIVE_CALIBRATION_AUTHZ)],
    )
    def get_run_predictive_calibration(
        run_id: str,
        request: Request,
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> PredictiveCalibrationResponse:
        if not ctx.allow_candidate_run_predictive_calibration_surface:
            raise service_unavailable(
                "Candidate predictive diagnostics are not enabled on this runtime",
                code="candidate_predictive_diagnostic_surface_disabled",
            )
        run = ctx.run_index.get_run(run_id)
        enforce_run_tenant_access(request, ctx=ctx, run=run)
        scope = require_access_scope(request)
        set_authz_resource(
            request,
            tenant_id=run.details.tenant_id,
            kind="runtime.run.predictive_calibration",
            artifact_id=(
                str(run.details.manifest_ref.artifact_id) if run.details.manifest_ref else None
            ),
        )
        control_service = _control_service_from_request(request)
        event_log = getattr(control_service, "_diagnostic_event_log", None)
        if event_log is None:
            raise service_unavailable(
                "Run diagnostic event log is unavailable",
                code="predictive_calibration_event_log_unavailable",
            )
        candidate_simulation = _candidate_simulation_for_indexed_run(
            run,
            store=ctx.store,
            control_service=control_service,
        )
        if candidate_simulation is not None:
            run = replace(
                run,
                details=run.details.model_copy(
                    update={"candidate_simulation": candidate_simulation}
                ),
            )
        try:
            resolved = _run_predictive_calibration_with_service_source(
                control_service,
                load_run_predictive_calibration,
                store=ctx.store,
                run=run,
                event_log=event_log,
                event_scope={
                    "run_id": run.details.run_id,
                    "job_id": run.details.control_job_id or "",
                    "tenant_id": scope.tenant_id,
                    "cell_id": scope.cell_id or "",
                },
            )
        except FileNotFoundError as exc:
            raise not_found(
                "Run predictive-calibration diagnostic was not found",
                code="run_predictive_calibration_not_found",
            ) from exc
        except PredictiveCalibrationError as exc:
            raise conflict(str(exc), code=exc.code) from exc
        record_data_access_audit(
            request,
            resource_id=str(resolved.association_ref.artifact_id),
            resource_kind="runtime.run.predictive_calibration",
            tenant_id=run.details.tenant_id,
            outcome="predictive_diagnostic_read",
        )
        return PredictiveCalibrationResponse(
            meta=build_meta(request, source_kinds=[_as_source_kind(run.source_kind)]),
            association_ref=resolved.association_ref,
            association=resolved.association,
            observed_outcome_level=resolved.observed_outcome_level,
        )

    @router.get("/{run_id}/live", include_in_schema=False)
    async def stream_run_live(
        run_id: str,
        request: Request,
        cursor: str | None = Query(default=None),
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> StreamingResponse:
        run = ctx.run_index.get_run(run_id)
        enforce_run_tenant_access(request, ctx=ctx, run=run)
        set_authz_resource(
            request,
            tenant_id=run.details.tenant_id,
            kind="runtime.run",
            artifact_id=(
                str(run.details.manifest_ref.artifact_id) if run.details.manifest_ref else None
            ),
        )
        record_data_access_audit(
            request,
            resource_id=run_id,
            tenant_id=run.details.tenant_id,
            outcome="stream_opened",
        )
        policy = LiveStreamPolicy.from_env()
        return StreamingResponse(
            _stream_payloads(
                lambda: _build_run_live_payload(run_id, ctx),
                request,
                policy=policy,
            ),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
                "X-SSE-Flow-Control": (
                    f"adaptive; min={policy.min_interval_seconds}; "
                    f"max={policy.max_interval_seconds}; "
                    f"heartbeat={policy.keepalive_seconds}; "
                    f"budget={policy.max_duration_seconds}"
                ),
            },
        )

    @router.get(
        "/{run_id}/timeline",
        response_model=RunTimelineResponse,
        operation_id="get_run_timeline",
    )
    def get_run_timeline(
        run_id: str,
        request: Request,
        response: Response,
        valid_at: datetime | None = Query(default=None),
        tx_at: datetime | None = Query(default=None),
        t: datetime | None = Query(default=None, alias="t"),
        branch: str | None = Query(default=None),
        snapshot_id: str | None = Query(default=None),
        scenario_id: str | None = Query(default=None),
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> RunTimelineResponse:
        run = ctx.run_index.get_run(run_id)
        enforce_run_tenant_access(request, ctx=ctx, run=run)
        temporal_scope = _resolve_temporal_scope(
            ctx,
            run,
            response,
            surface="run_timeline",
            valid_at=valid_at,
            tx_at=tx_at,
            t=t,
            branch=branch,
            snapshot_id=snapshot_id,
            scenario_id=scenario_id,
        )
        set_authz_resource(
            request,
            tenant_id=run.details.tenant_id,
            kind="runtime.run_timeline",
        )
        timeline = ctx.temporal.project_timeline(
            ctx.timeline.build_for_run(run).timeline,
            temporal_scope,
        )
        record_data_access_audit(
            request,
            resource_id=run_id,
            tenant_id=run.details.tenant_id,
        )
        add_run_link_relations(response, run_id=run_id)
        return RunTimelineResponse(
            meta=build_meta(request, source_kinds=[run.source_kind]),
            temporal_scope=temporal_scope,
            timeline=timeline,
        )

    @router.get(
        "/{run_id}/authority-values",
        response_model=RunAuthorityProjection,
        operation_id="get_run_authority_values",
        summary="Disposition of every retired readiness/scientific-depth value",
    )
    def get_run_authority_values(
        run_id: str,
        request: Request,
        response: Response,
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> RunAuthorityProjection:
        run = ctx.run_index.get_run(run_id)
        enforce_run_tenant_access(request, ctx=ctx, run=run)
        set_authz_resource(
            request,
            tenant_id=run.details.tenant_id,
            kind="runtime.run_authority_values",
        )
        scope = require_access_scope(request)
        stress_scenarios = None
        if (
            run.source_kind == "core_run"
            and run.summary.run_terminality == RunTerminality.TERMINAL
            and run.details.control_job_id
            and scope.cell_id
            and (scope.tenant_id, scope.cell_id) == (run.details.tenant_id, run.details.cell_id)
            and any(
                ref.kind == "scientist.stress_test_report" and ref.manifest_profile_sha256
                for ref in run.details.root_artifacts
            )
        ):
            control = _control_service_from_request(request)
            if control is not None:
                try:
                    job = control.get_job_status(
                        run.details.control_job_id,
                        include_stress_scenarios=True,
                        reader_scope=scope,
                    )
                    if (
                        job.job_id == run.details.control_job_id
                        and job.run_id == run_id
                        and job.kind == "workflow_run"
                        and job.state == "completed"
                    ):
                        selected = RunStressScenarioProjection.model_validate(
                            job.progress.get("workflow_stress_refutation")
                        )
                        selected_report = artifact_ref_identity_key(selected.report_ref)
                        matches = sum(
                            artifact_ref_identity_key(ref) == selected_report
                            for ref in run.details.root_artifacts
                        )
                        if matches == 1:
                            stress_scenarios = selected
                except (KeyError, OSError, RuntimeError, TypeError, ValueError):
                    pass
        projection = build_run_authority_projection(
            run_id,
            stress_scenarios=stress_scenarios,
            sensitivity_diagnostic=read_run_sensitivity_diagnostic(run, store=ctx.store),
        )
        record_data_access_audit(
            request,
            resource_id=run_id,
            tenant_id=run.details.tenant_id,
            metadata={"value_count": len(projection.values)},
        )
        add_run_link_relations(response, run_id=run_id)
        return projection

    @router.get(
        "/{run_id}/nodes",
        response_model=RunNodesResponse,
        operation_id="get_run_nodes",
        responses=CANONICAL_PROFILE_REFUSAL_RESPONSES,
    )
    def get_run_nodes(
        run_id: str,
        request: Request,
        response: Response,
        valid_at: datetime | None = Query(default=None),
        tx_at: datetime | None = Query(default=None),
        t: datetime | None = Query(default=None, alias="t"),
        branch: str | None = Query(default=None),
        snapshot_id: str | None = Query(default=None),
        scenario_id: str | None = Query(default=None),
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> RunNodesResponse:
        run = ctx.run_index.get_run(run_id)
        enforce_run_tenant_access(request, ctx=ctx, run=run)
        _resolve_temporal_scope(
            ctx,
            run,
            response,
            surface="run_nodes",
            valid_at=valid_at,
            tx_at=tx_at,
            t=t,
            branch=branch,
            snapshot_id=snapshot_id,
            scenario_id=scenario_id,
        )
        set_authz_resource(
            request,
            tenant_id=run.details.tenant_id,
            kind="runtime.run_nodes",
        )
        nodes, notes = ctx.debug.list_run_nodes_with_notes(run)
        record_data_access_audit(
            request,
            resource_id=run_id,
            tenant_id=run.details.tenant_id,
            metadata={"node_count": len(nodes)},
        )
        add_run_link_relations(response, run_id=run_id)
        return RunNodesResponse(
            meta=build_meta(request, source_kinds=[run.source_kind]),
            run_id=run_id,
            source_kind=run.source_kind,
            nodes=nodes,
            notes=notes,
        )

    @router.get(
        "/{run_id}/lineage",
        response_model=RunLineageResponse,
        operation_id="get_run_lineage",
        responses=CANONICAL_PROFILE_REFUSAL_RESPONSES,
    )
    def get_run_lineage(
        run_id: str,
        request: Request,
        response: Response,
        root_artifact_id: list[str] | None = Query(default=None),
        max_depth: int | None = Query(default=None, ge=1, le=256),
        max_nodes: int | None = Query(default=None, ge=1, le=20000),
        valid_at: datetime | None = Query(default=None),
        tx_at: datetime | None = Query(default=None),
        t: datetime | None = Query(default=None, alias="t"),
        branch: str | None = Query(default=None),
        snapshot_id: str | None = Query(default=None),
        scenario_id: str | None = Query(default=None),
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> RunLineageResponse:
        run = ctx.run_index.get_run(run_id)
        enforce_run_tenant_access(request, ctx=ctx, run=run)
        temporal_scope = _resolve_temporal_scope(
            ctx,
            run,
            response,
            surface="run_lineage",
            valid_at=valid_at,
            tx_at=tx_at,
            t=t,
            branch=branch,
            snapshot_id=snapshot_id,
            scenario_id=scenario_id,
        )
        set_authz_resource(
            request,
            tenant_id=run.details.tenant_id,
            kind="runtime.run_lineage",
        )

        root_refs = ctx.run_index.resolve_root_artifact_refs(
            run,
            requested_root_ids=root_artifact_id or None,
        )
        root_profile_not_established = False
        root_ids = [ref.artifact_id if isinstance(ref, ArtifactRef) else ref for ref in root_refs]
        if (
            temporal_scope is not None
            and ctx.temporal.project_run_details(run.details, temporal_scope).finished_at is None
        ):
            visible_timeline = ctx.temporal.project_timeline(
                ctx.timeline.build_for_run(run).timeline,
                temporal_scope,
            )
            root_refs, root_profile_not_established = _filter_temporal_lineage_roots(
                root_refs, visible_timeline.events
            )
            root_ids = [
                ref.artifact_id if isinstance(ref, ArtifactRef) else ref for ref in root_refs
            ]

        if not root_ids and temporal_scope is None:
            raise bad_request(
                "No root artifacts available for lineage resolution",
                code="lineage_roots_missing",
            )

        try:
            lineage = (
                ctx.lineage.build_for_artifact_ids(
                    root_refs,
                    max_depth=max_depth,
                    max_nodes=max_nodes,
                )
                if root_refs
                else ArtifactLineageView(root_artifact_ids=[])
            )
            if root_profile_not_established:
                lineage = lineage.model_copy(
                    update={
                        "is_complete": False,
                        "notes": sorted(
                            set(lineage.notes).union({"root_manifest_profile_not_established"})
                        ),
                    }
                )
        except MigrationInspectionRefusedError as exc:
            raise conflict(
                "Use the selected migration audit lineage",
                code="migration_selected_metadata_required",
            ) from exc
        except LineageSurfaceAdmissionError as exc:
            raise conflict(
                "Run lineage blocked or downgraded by composed authority surface admission",
                code="authority_surface_admission_blocked",
                extensions={
                    "run_id": run_id,
                    "authority_surface_decision": exc.decision.model_dump(mode="json"),
                },
            ) from exc
        record_data_access_audit(
            request,
            resource_id=run_id,
            tenant_id=run.details.tenant_id,
            metadata={"root_artifact_count": len(root_refs)},
        )
        add_run_link_relations(response, run_id=run_id)
        return RunLineageResponse(
            meta=build_meta(request, source_kinds=[run.source_kind]),
            run_id=run_id,
            temporal_scope=temporal_scope,
            lineage=lineage,
        )

    @router.get(
        "/{run_id}/quantities",
        response_model=RunQuantitiesResponse,
        operation_id="get_run_quantities",
        responses=CANONICAL_PROFILE_REFUSAL_RESPONSES,
    )
    def get_run_quantities(
        run_id: str,
        request: Request,
        response: Response,
        valid_at: datetime | None = Query(default=None),
        tx_at: datetime | None = Query(default=None),
        t: datetime | None = Query(default=None, alias="t"),
        branch: str | None = Query(default=None),
        snapshot_id: str | None = Query(default=None),
        scenario_id: str | None = Query(default=None),
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> RunQuantitiesResponse:
        run = ctx.run_index.get_run(run_id)
        enforce_run_tenant_access(request, ctx=ctx, run=run)
        temporal_scope = _resolve_temporal_scope(
            ctx,
            run,
            response,
            surface="run_quantities",
            valid_at=valid_at,
            tx_at=tx_at,
            t=t,
            branch=branch,
            snapshot_id=snapshot_id,
            scenario_id=scenario_id,
        )
        set_authz_resource(
            request,
            tenant_id=run.details.tenant_id,
            kind="runtime.run_quantities",
        )
        try:
            ctx.lineage.assert_run_decision_surface_allowed(run, surface="run_quantities")
            quantities, coverage, entries = ctx.lineage.build_quantity_inventory_for_run(run)
        except CanonicalProfileRefusalError as exc:
            raise conflict(
                "The run decision packet has a malformed or byte-inconsistent canon profile",
                code=exc.code,
                extensions={"run_id": run_id, "surface": "run_quantities"},
            ) from exc
        except LineageSurfaceAdmissionError as exc:
            raise conflict(
                "Run quantities blocked or downgraded by composed authority surface admission",
                code="authority_surface_admission_blocked",
                extensions={
                    "run_id": run_id,
                    "authority_surface_decision": exc.decision.model_dump(mode="json"),
                },
            ) from exc
        quantities, coverage, entries = ctx.temporal.project_quantities(
            quantities,
            entries,
            temporal_scope,
        )
        record_data_access_audit(
            request,
            resource_id=run_id,
            tenant_id=run.details.tenant_id,
            metadata={
                "quantity_count": len(quantities),
                "untraced": coverage.untraced,
            },
        )
        add_run_link_relations(response, run_id=run_id)
        return RunQuantitiesResponse(
            meta=build_meta(request, source_kinds=[run.source_kind]),
            run_id=run_id,
            source_kind=run.source_kind,
            temporal_scope=temporal_scope,
            quantities=quantities,
            coverage=coverage,
            entries=entries,
        )

    @router.get(
        "/{run_id}/fabric-decision-data",
        response_model=FabricDecisionDataResponse,
        operation_id="get_run_fabric_decision_data",
        responses=CANONICAL_PROFILE_REFUSAL_RESPONSES,
    )
    def get_run_fabric_decision_data(
        run_id: str,
        request: Request,
        response: Response,
        valid_at: datetime | None = Query(default=None),
        tx_at: datetime | None = Query(default=None),
        t: datetime | None = Query(default=None, alias="t"),
        branch: str | None = Query(default=None),
        snapshot_id: str | None = Query(default=None),
        scenario_id: str | None = Query(default=None),
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> FabricDecisionDataResponse:
        run = ctx.run_index.get_run(run_id)
        enforce_run_tenant_access(request, ctx=ctx, run=run)
        temporal_scope = _resolve_temporal_scope(
            ctx,
            run,
            response,
            surface="run_fabric_decision_data",
            valid_at=valid_at,
            tx_at=tx_at,
            t=t,
            branch=branch,
            snapshot_id=snapshot_id,
            scenario_id=scenario_id,
        )
        set_authz_resource(
            request,
            tenant_id=run.details.tenant_id,
            kind="runtime.run_fabric_decision_data",
        )
        try:
            ctx.lineage.assert_run_decision_surface_allowed(run, surface="run_fabric_decision_data")
            quantities, runtime_coverage, entries = ctx.lineage.build_quantity_inventory_for_run(
                run
            )
        except CanonicalProfileRefusalError as exc:
            raise conflict(
                "The run decision packet has a malformed or byte-inconsistent canon profile",
                code=exc.code,
                extensions={"run_id": run_id, "surface": "run_fabric_decision_data"},
            ) from exc
        except LineageSurfaceAdmissionError as exc:
            raise conflict(
                "Run fabric decision data blocked or downgraded by composed authority "
                "surface admission",
                code="authority_surface_admission_blocked",
                extensions={
                    "run_id": run_id,
                    "authority_surface_decision": exc.decision.model_dump(mode="json"),
                },
            ) from exc
        quantities, runtime_coverage, _entries = ctx.temporal.project_quantities(
            quantities,
            entries,
            temporal_scope,
        )
        decision_data, coverage = ctx.lineage.build_fabric_decision_data_for_quantities(
            quantities,
            runtime_coverage,
            temporal_scope=temporal_scope,
            source_contract=ctx.lineage.source_contract_ref_for_run(run),
        )
        record_data_access_audit(
            request,
            resource_id=run_id,
            tenant_id=run.details.tenant_id,
            metadata={
                "decision_data_count": len(decision_data),
                "untraced": coverage.untraced,
            },
        )
        add_run_link_relations(response, run_id=run_id)
        return FabricDecisionDataResponse(
            meta=build_meta(request, source_kinds=[run.source_kind]).model_dump(mode="json"),
            run_id=run_id,
            source_kind=run.source_kind,
            temporal_scope=FabricTemporalRef.from_runtime_scope(temporal_scope),
            decision_data=decision_data,
            coverage=coverage,
        )

    @router.get(
        "/{run_id}/compare-candidates",
        response_model=CompareCandidatesResponse,
        operation_id="get_run_compare_candidates",
    )
    def get_run_compare_candidates(
        run_id: str,
        request: Request,
        response: Response,
        limit: int = Query(default=COMPARE_DEFAULT_PAGE_SIZE, ge=1, le=COMPARE_MAX_PAGE_SIZE),
        cursor: str | None = Query(default=None),
        valid_at: datetime | None = Query(default=None),
        tx_at: datetime | None = Query(default=None),
        t: datetime | None = Query(default=None, alias="t"),
        branch: str | None = Query(default=None),
        snapshot_id: str | None = Query(default=None),
        scenario_id: str | None = Query(default=None),
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> CompareCandidatesResponse:
        run = ctx.run_index.get_run(run_id)
        enforce_run_tenant_access(request, ctx=ctx, run=run)
        temporal_scope = _resolve_temporal_scope(
            ctx,
            run,
            response,
            surface="run_compare",
            valid_at=valid_at,
            tx_at=tx_at,
            t=t,
            branch=branch,
            snapshot_id=snapshot_id,
            scenario_id=scenario_id,
        )
        set_authz_resource(
            request,
            tenant_id=run.details.tenant_id,
            kind="runtime.run_compare_candidates",
        )
        try:
            records, page = ctx.run_index.comparison_page(
                base=run,
                recipient_ref=continuation_recipient_fingerprint(require_access_scope(request)),
                temporal_ref=temporal_scope.model_dump_json()
                if temporal_scope is not None
                else None,
                limit=limit,
                cursor=cursor,
            )
        except RunIndexCursorError as exc:
            _raise_run_cursor_error(exc)
        candidates = [
            ctx.compare.candidate_for(
                run=run,
                candidate=candidate,
                temporal_scope=temporal_scope,
            )
            for candidate in records
        ]
        candidates.sort(
            key=lambda item: (
                {"compatible": 0, "warning": 1, "blocked": 2}[item.comparability.status],
                {"baseline": 0, "previous": 1, "recommended": 2, "selected": 3}[item.relation],
                item.run_id,
            )
        )
        record_data_access_audit(
            request,
            resource_id=run_id,
            tenant_id=run.details.tenant_id,
            metadata={
                "candidate_count": len(candidates),
                "total": page.total,
                "ranking_scope": "page",
            },
        )
        add_run_link_relations(response, run_id=run_id)
        return CompareCandidatesResponse(
            meta=build_meta(request, source_kinds=[run.source_kind]),
            run_id=run_id,
            candidates=candidates,
            page=page,
            ranking_scope="page",
        )

    @router.get(
        "/{run_id}/agents",
        response_model=AgentPipelineResponse,
        operation_id="get_run_agents",
        responses=CANONICAL_PROFILE_REFUSAL_RESPONSES,
    )
    def get_run_agents(
        run_id: str,
        request: Request,
        response: Response,
        valid_at: datetime | None = Query(default=None),
        tx_at: datetime | None = Query(default=None),
        t: datetime | None = Query(default=None, alias="t"),
        branch: str | None = Query(default=None),
        snapshot_id: str | None = Query(default=None),
        scenario_id: str | None = Query(default=None),
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> AgentPipelineResponse:
        run = ctx.run_index.get_run(run_id)
        enforce_run_tenant_access(request, ctx=ctx, run=run)
        _resolve_temporal_scope(
            ctx,
            run,
            response,
            surface="run_agents",
            valid_at=valid_at,
            tx_at=tx_at,
            t=t,
            branch=branch,
            snapshot_id=snapshot_id,
            scenario_id=scenario_id,
        )
        set_authz_resource(
            request,
            tenant_id=run.details.tenant_id,
            kind="runtime.run_agents",
        )
        pipeline = ctx.debug.get_run_agents(run)
        record_data_access_audit(
            request,
            resource_id=run_id,
            tenant_id=run.details.tenant_id,
        )
        add_run_link_relations(response, run_id=run_id)
        return AgentPipelineResponse(
            meta=build_meta(request, source_kinds=[run.source_kind]),
            pipeline=pipeline,
        )

    @router.get(
        "/{run_id}/evidence-context",
        response_model=RunEvidenceContextResponse,
        operation_id="get_run_evidence_context",
        responses=CANONICAL_PROFILE_REFUSAL_RESPONSES,
    )
    def get_run_evidence_context(
        run_id: str,
        request: Request,
        response: Response,
        valid_at: datetime | None = Query(default=None),
        tx_at: datetime | None = Query(default=None),
        t: datetime | None = Query(default=None, alias="t"),
        branch: str | None = Query(default=None),
        snapshot_id: str | None = Query(default=None),
        scenario_id: str | None = Query(default=None),
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> RunEvidenceContextResponse:
        run = ctx.run_index.get_run(run_id)
        enforce_run_tenant_access(request, ctx=ctx, run=run)
        _resolve_temporal_scope(
            ctx,
            run,
            response,
            surface="run_evidence_context",
            valid_at=valid_at,
            tx_at=tx_at,
            t=t,
            branch=branch,
            snapshot_id=snapshot_id,
            scenario_id=scenario_id,
        )
        set_authz_resource(
            request,
            tenant_id=run.details.tenant_id,
            kind="runtime.run_evidence_context",
        )
        try:
            retained_failure = ctx.debug.retained_nl_generation_failure(run)
        except _RetainedEvidenceUnavailableError as exc:
            raise not_found(
                "The retained input cannot be bound to this failed run",
                code="run_retained_evidence_not_established",
            ) from exc

        source_ref = None if retained_failure is None else retained_failure.source_ref
        if retained_failure is not None:
            scope = require_access_scope(request)
            if (
                not retained_failure.actor_subject
                or scope.user_sub != retained_failure.actor_subject
            ):
                raise not_found(
                    "The retained input is not available to this run recipient",
                    code="run_retained_evidence_not_established",
                )
            if source_ref is None:
                raise not_found(
                    "This failed run has no single retained source input",
                    code="run_retained_input_unavailable",
                )
            source_retirement = getattr(request.app.state, "source_retirement", None)
            if type(
                source_retirement
            ) is not SourceRetirementService or not source_retirement.covers(scope):
                raise forbidden(
                    "The retained source policy is unavailable for this recipient",
                    code="artifact_source_delivery_refused",
                )
            response.headers["Cache-Control"] = "no-store"
            prepare_source_delivery(
                request,
                source_ref,
                purpose=source_retirement.use_purpose,
                recheck_recipient=True,
            )
            full_context = ctx.debug.get_run_evidence_context(run)
            if (
                full_context.data_snapshot_ref is None
                or artifact_ref_identity_key(full_context.data_snapshot_ref)
                != artifact_ref_identity_key(source_ref)
                or source_ref not in full_context.related_artifacts
            ):
                raise not_found(
                    "The retained input is not selected by this run",
                    code="run_retained_input_unavailable",
                )
            evidence_context = RunEvidenceContextView(
                run_id=run.run_id,
                source_kind=run.source_kind,
                data_snapshot_ref=source_ref,
                related_artifacts=[source_ref],
                warnings=[RETAINED_NL_GENERATION_UNAVAILABLE_WARNING],
            )
        else:
            evidence_context = _overlay_live_promotion_decisions(
                ctx.debug.get_run_evidence_context(run),
                _control_service_from_request(request),
            )
        record_data_access_audit(
            request,
            resource_id=run_id,
            tenant_id=run.details.tenant_id,
            outcome=(
                "retained_input_only_after_n4_generation_unavailable"
                if retained_failure is not None
                else "success"
            ),
            metadata=(
                {"source_artifact_id": str(source_ref.artifact_id)}
                if retained_failure is not None and source_ref is not None
                else None
            ),
        )
        add_run_link_relations(response, run_id=run_id)
        return RunEvidenceContextResponse(
            meta=build_meta(request, source_kinds=[run.source_kind]),
            context=evidence_context,
        )

    @router.get(
        "/{run_id}/workflow",
        response_model=RunWorkflowResponse,
        operation_id="get_run_workflow",
        responses=CANONICAL_PROFILE_REFUSAL_RESPONSES,
    )
    def get_run_workflow(
        run_id: str,
        request: Request,
        response: Response,
        valid_at: datetime | None = Query(default=None),
        tx_at: datetime | None = Query(default=None),
        t: datetime | None = Query(default=None, alias="t"),
        branch: str | None = Query(default=None),
        snapshot_id: str | None = Query(default=None),
        scenario_id: str | None = Query(default=None),
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> RunWorkflowResponse:
        run = ctx.run_index.get_run(run_id)
        enforce_run_tenant_access(request, ctx=ctx, run=run)
        _resolve_temporal_scope(
            ctx,
            run,
            response,
            surface="run_workflow",
            valid_at=valid_at,
            tx_at=tx_at,
            t=t,
            branch=branch,
            snapshot_id=snapshot_id,
            scenario_id=scenario_id,
        )
        set_authz_resource(
            request,
            tenant_id=run.details.tenant_id,
            kind="runtime.run_workflow",
        )
        try:
            workflow = ctx.debug.get_run_workflow(run)
        except CanonicalProfileRefusalError as exc:
            raise conflict(
                "The selected workflow JSON has a malformed or byte-inconsistent canon profile",
                code=exc.code,
                extensions={"run_id": run_id, "surface": "run_workflow"},
            ) from exc
        record_data_access_audit(
            request,
            resource_id=run_id,
            tenant_id=run.details.tenant_id,
        )
        add_run_link_relations(response, run_id=run_id)
        return RunWorkflowResponse(
            meta=build_meta(request, source_kinds=[run.source_kind]),
            workflow=workflow,
        )
