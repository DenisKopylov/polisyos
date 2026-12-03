"""Control Plane service — bridges HTTP layer to scientist/fabric."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import math
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol, TypeVar, cast, overload

from pydantic import BaseModel, JsonValue, TypeAdapter

from polisyos.common.canonical_profile import CanonicalProfileRefusalError
from polisyos.common.logger import get_logger
from polisyos.core import artifacts, run
from polisyos.core.artifacts import (
    artifact_ref_for_manifest,
    input_ref_from_artifact_ref,
    read_core_json_artifact,
    read_core_manifest_profile,
)
from polisyos.core.artifacts.async_store import ensure_async_artifact_store
from polisyos.core.artifacts.backends.config import (
    ArtifactStoreConfig,
    build_artifact_store,
    with_ambient_ownership_enforcement_if_supported,
)
from polisyos.core.artifacts.manifest import (
    ArtifactGovernanceInfo,
    ArtifactManifest,
    ArtifactRef,
    ArtifactTenantContextInfo,
    InputRef,
    ProducerInfo,
    SchemaInfo,
    artifact_ref_identity_key,
)
from polisyos.core.artifacts.protocol import (
    ArtifactStore,
    CoreJSONArtifactBoundedInputManifestReceiptReader,
    CoreJSONArtifactBoundedMemberReader,
    CoreJSONArtifactProfileReader,
    CoreJSONArtifactStore,
    SignatureVerifyingArtifactStore,
)
from polisyos.core.artifacts.write_contract import ArtifactWriteOptions
from polisyos.core.canon import (
    CanonSpec,
    to_canonical_bytes,
)
from polisyos.core.contracts import (
    CONTROL_PRE_ADMISSION_SETTLEMENT_REQUIRED_PROFILES,
    CapabilityDiscoveryRequest,
    CapabilityDiscoveryResponse,
    ControlPreAdmissionAttemptEventInfo,
    ControlPreAdmissionAttemptResponse,
    ControlPreAdmissionOwnerBinding,
    DataSnapshot,
    SearchRequest,
    WorkflowStressObjectiveAdmission,
)
from polisyos.core.contracts.control import (
    BindingProfileInfo,
    BindingProfilesListResponse,
    CacheStatusResponse,
    ConnectorInfo,
    ConnectorsListResponse,
    ControlJobCancellationRequest,
    ControlJobResponse,
    ControlOutboxEventInfo,
    ControlOutboxEventsResponse,
    ControlWorkerLeaseInfo,
    ControlWorkersResponse,
    DataDiscoverRequest,
    DataDiscoverResponse,
    DataPreviewRequest,
    DataPreviewResponse,
    DataResolveRequest,
    DataResolveResponse,
    DataSourceBinding,
    DecisionValidityEventRequest,
    DecisionValidityEventResponse,
    DecisionValidityLifecycleSummary,
    DecisionValidityPendingReview,
    DecisionValiditySummaryResponse,
    EpochValidityBatchRequest,
    EpochValidityBatchResponse,
    ExecutionProfile,
    IndexStatsResponse,
    IngestRequest,
    IngestResponse,
    ModelProfileInfo,
    ModelProfilesListResponse,
    NaturalLanguageRunRequest,
    PolicyFlags,
    PromotionCandidatesResponse,
    PromotionDecisionRequest,
    PromotionDecisionResponse,
    RegisteredSQLGraphInputSelection,
    RunLaunchResponse,
    SourceProfileInfo,
    SourceProfilesListResponse,
    WorkflowRunRequest,
)
from polisyos.core.contracts.decision_validity import (
    DecisionDependencyEvent,
    DecisionTriggerRecord,
    DecisionTriggerType,
    DecisionValidityStatus,
)
from polisyos.core.contracts.fabric import DataSnapshotRef
from polisyos.core.contracts.runtime import CompletedMethodHTESource
from polisyos.core.observability import get_metrics, get_tracer
from polisyos.core.security import AccessScope, clear_tenant_context
from polisyos.runtime.http.errors import (
    RuntimeDependencyTimeoutError,
    RuntimeHTTPError,
    conflict,
    forbidden,
    unprocessable_entity,
)
from polisyos.runtime.http.execution_policy import (
    ExecutionProfileError,
    PolicyFlagForbiddenError,
    ResolvedExecutionPolicy,
    RuntimeExecutionPolicyResolver,
    RuntimePrincipal,
)
from polisyos.runtime.http.resilience import (
    _GuardedStoreSignatureVerifier,
    _read_guarded_selected_core_json_snapshot,
    build_guarded_signature_verifier,
    guard_runtime_cas,
    guard_runtime_control_store,
    run_guarded_dependency_operation,
)
from polisyos.runtime.http.services.adapters.core_run import (
    load_completed_control_job_core_run_source,
)
from polisyos.runtime.http.services.control.artifacts import (
    DIAGNOSTIC_EVENT_ARTIFACT_KIND,
    AuthorityArtifactWriteResult,
    _artifact_ref_from_summary_payload,
    _AuthorityArtifactWriteFields,
    _make_artifact_ref,
    _resolve_curated_dir,
    write_runtime_authority_artifact,
)
from polisyos.runtime.http.services.control.bounded_wait import (
    ControlProducerExecutionError,
    ControlProducerWaitTimeoutError,
    require_shared_execution_value,
    wait_for_shared_execution,
    wrap_shared_execution_exception,
)
from polisyos.runtime.http.services.control.capabilities import CapabilityManifestMixin
from polisyos.runtime.http.services.control.evaluation_safety import (
    EvaluationSafetyAdmissionVerifier,
    EvaluationSafetyAuthoritiesSource,
    EvaluationSafetyDecisionEvidence,
    EvaluationSafetyPersistenceService,
    EvaluationSafetyPromotionSourceContext,
    EvaluationSafetyPromotionSourceSlot,
    EvaluationSafetyReplayMaterial,
    _bind_evaluation_safety_authorities_source_result,
)
from polisyos.runtime.http.services.control.job_attempt_publication import (
    _EVALUATION_SAFETY_EXECUTION_CONTEXT_KEY,
    ControlJobAttemptPublicationMixin,
    _build_nl_authorization_receipt,
    _nl_request_snapshot_request_values,
    _nl_request_snapshot_schema,
    _validate_nl_request_json_values,
)
from polisyos.runtime.http.services.control.job_attempt_publication import (
    _nl_request_body_bytes as _nl_request_body_bytes,
)
from polisyos.runtime.http.services.control.job_attempt_publication import (
    _nl_request_snapshot_content_hash as _nl_request_snapshot_content_hash,
)
from polisyos.runtime.http.services.control.job_diagnostics import (
    _OBSERVATIONAL_METHOD_INTENT_PAYLOAD_KEY,
    ControlJobDiagnosticsMixin,
)
from polisyos.runtime.http.services.control.job_nl_admission import (
    ControlNLJobAdmissionMixin,
)
from polisyos.runtime.http.services.control.job_nl_execution import (
    ControlNLJobExecutionMixin,
)
from polisyos.runtime.http.services.control.job_nl_publication import (
    ControlNLJobPublicationMixin,
)
from polisyos.runtime.http.services.control.job_nl_publication import (
    _n4_proposal_progress_with_budget as _n4_proposal_progress_with_budget,
)
from polisyos.runtime.http.services.control.job_scope_admission import (
    ControlJobScopeAdmissionMixin,
)
from polisyos.runtime.http.services.control.job_scope_admission import (
    _ControlJobExecutionScopeLimitation as _ControlJobExecutionScopeLimitation,
)
from polisyos.runtime.http.services.control.lex_pipeline import LexPipelineMixin
from polisyos.runtime.http.services.control.nl_pipeline import NaturalLanguageRunMixin
from polisyos.runtime.http.services.control.observational_source_access import (
    _current_source_read_scope,
    _job_source_read_scope,
    _ObservationalSourceReadScope,
    _reader_source_read_scope,
    _request_source_read_scope,
    _require_derived_tenant_context,
    _require_source_read_owner,
    _require_supported_candidate_source,
)
from polisyos.runtime.http.services.control.workspace_loop_transition import (
    ControlPlaneWorkspaceLoopTransitionMixin,
)
from polisyos.runtime.quality.acquisition_route_loop import (
    AcquisitionCandidateExperimentPhaseReceipt,
    AcquisitionCandidateExperimentTerminalReceipt,
    AcquisitionCandidateExperimentTerminalReceiptV2,
    AcquisitionCandidateRouteLoopReceipt,
    AcquisitionRouteLoopReceipt,
    AcquisitionRouteLoopReceiptV2,
    AcquisitionRoutePhaseReceipt,
    NativePaidInputAdmissionSelection,
    VerifiedCandidateExperimentOrigin,
    _NativeRouteHistoryRead,
    parse_acquisition_route_loop_receipt,
)
from polisyos.runtime.quality.authority import GovernanceMetadata
from polisyos.runtime.quality.authority_reconciliation import (
    AuthorityReconciliationError,
    AuthorityReconciliationReport,
    reconcile_authority_ref,
    resolve_authority_diagnostic_event_ref,
)
from polisyos.runtime.quality.design_axes.value_choice_provenance import (
    NormativeAuthorityTrust,
    P20NormativeChoiceError,
)
from polisyos.runtime.quality.diagnostic_events import (
    DIAGNOSTIC_EVENT_SCHEMA_NAME,
    DIAGNOSTIC_EVENT_SCHEMA_VERSION,
    DiagnosticEvent,
)
from polisyos.runtime.quality.epoch_validity_cascade import (
    persist_advisory_perturbation_event,
)
from polisyos.runtime.quality.evaluation_safety import (
    EvalSafetyAppointmentResolution,
    EvalSafetyAuthorityResolution,
    EvalSafetyAuthorityResolver,
    EvalSafetyCertificate,
    EvalSafetyVerifierAppointmentResolver,
    EvalSafetyVerifierRegistry,
    EvaluationAttemptIntake,
    EvaluationAttemptRequest,
    EvaluationExecutionContext,
    EvaluationSafetyDecisionEvent,
    evaluation_execution_context_hash,
)
from polisyos.runtime.quality.event_log import (
    DiagnosticEventPayloadPolicy,
    RuntimeDiagnosticEventLog,
    _PreparedDiagnosticEvent,
    _PreparedDiagnosticEventLookup,
)
from polisyos.runtime.quality.joint_simulation_horizon import _receipt_verification_scoped
from polisyos.runtime.quality.open_world_risk import PromotionRuntime
from polisyos.runtime.quality.source_truth import (
    SourceTruthContractError,
    detect_source_truth_conflict,
)
from polisyos.scientist import (
    ClaimLifecycleBridgeAdvanced,
    EpochClaimLifecycleBridgeService,
    build_default_claim_ledger_owner,
    build_epoch_claim_lifecycle_bridge,
)
from polisyos.scientist.governance.continuous import (
    PublicSignaturePopulationProvider,
    PublishedSignatureCustodyResult,
)
from polisyos.scientist.orchestration.engine import BudgetMiddleware
from polisyos.scientist.orchestration.engine.producer_budget import (
    ProducerBudgetObserver,
)
from polisyos.scientist.orchestration.llm.provider_verification import (
    ProviderPreflightReport,
    run_provider_preflight,
)
from polisyos.scientist.validation.decision_validity import DecisionValidityService

from .._control_contracts import (
    _OPTIONAL_INPUT_KEYS,
    _WORKFLOW_DATA_VIEW_REQUEST_INTENT_KEY,
    _build_api_meta,
    _coerce_optional_execution_profile,
    _coerce_retrieval_mode,
    _dedupe_models,
    _is_multimodel_enabled,
    _resolve_workflow_data_source,
)
from ..control_plane_store import (
    _COMPLETED_HTE_VALIDITY_OUTBOX_TOPIC,
    _N4_ADVISORY_MEMORY_RETENTION_OUTBOX_TOPIC,
    _WORKFLOW_LAUNCH_PURPOSE,
    _WORKFLOW_LAUNCH_SCOPE,
    AcquisitionActionHeadRecord,
    ControlJobExecutionAdmission,
    ControlJobExecutionAdmissionError,
    ControlJobExecutionScope,
    ControlJobLeaseLostError,
    ControlJobRecord,
    ControlOutboxRecord,
    ControlPlaneStore,
    ControlPreAdmissionIdempotencyConflictError,
    HumanDecisionRecoveryFence,
    HumanDecisionReservationRecord,
    HumanDecisionReservationResult,
    HumanDecisionWriteFence,
    PendingAcquisitionActionAuthorizationCAS,
    _PreparedAcquisitionActionHeadPublication,
    _PreparedWorkflowLaunchPublication,
    _require_native_model_input_use_step_up_fresh,
)
from ..control_plane_store import (
    _completed_hte_source_invalidation_dedupe_key as _control_hte_invalidation_dedupe_key,
)
from ..control_worker import ControlWorker
from ..run_operation_idempotency import RuntimeOperationIntentKey
from .workflow_stress_intent import (
    _STRESS_INTENT_LIVE_STATE_KEY,
    _STRESS_INTENT_PAYLOAD_KEY,
    _STRESS_INTENT_SELECTED_PAYLOAD_REF_KEY,
    _prepare_workflow_stress_selection,
    _read_workflow_stress_admission,
    _verify_workflow_launch_request,
    _verify_workflow_stress_intent_sources,
)

logger = get_logger(__name__)


class _AcquisitionSourceBudgetIdentity(Protocol):
    """The exact completed-NL identity shared by costed and candidate routes."""

    tenant_id: str
    cell_id: str
    run_id: str
    source_job_id: str
    source_payload_ref: str
    capability_manifest_ref: str


def _same_selected_artifact_ref(left: object, right: object) -> bool:
    """Compare full selected ArtifactRef identity across typed subclasses."""
    if not isinstance(left, ArtifactRef) or not isinstance(right, ArtifactRef):
        return False
    if left.manifest_profile_sha256 is None or right.manifest_profile_sha256 is None:
        return False
    return artifact_ref_identity_key(left) == artifact_ref_identity_key(right)


def _search_binding_admission_input_edges(
    snapshot: SearchUncertaintyTaskAdmissionSnapshot | None,
) -> tuple[tuple[ArtifactRef, str], ...]:
    """Return the selected CAS closure retained by a POST Search admission."""
    if snapshot is None:
        return ()
    return (
        (snapshot.binding_ref, "search_uncertainty_task_binding"),
        (snapshot.projection_ref, "search_uncertainty_task_projection"),
        (snapshot.task_admission_ref, "search_uncertainty_task_admission"),
        (snapshot.task_epoch_ref, "search_uncertainty_task_epoch"),
        (snapshot.owner_context_ref, "search_uncertainty_owner_context"),
        (snapshot.basis_ref, "search_uncertainty_task_basis"),
        (snapshot.dependency_inventory_ref, "search_uncertainty_dependency_inventory"),
        (snapshot.source_projection_ref, "search_uncertainty_source_projection"),
    )


def _observational_run_intent_input_edges(
    intent: _ObservationalRunIntent,
) -> tuple[tuple[ArtifactRef, str], ...]:
    """Return the complete producer lineage recipe for a requested intent."""
    policy_ref = intent.resource_policy_ref
    if policy_ref is None:
        raise ValueError("observational_method_resource_policy_ref_missing")
    return (
        (intent.requested_source_ref, "requested_source"),
        (policy_ref, "resource_policy"),
        *_search_binding_admission_input_edges(intent.search_binding_admission),
    )


def _content_admitted_intent_input_edges(
    intent: _ContentAdmittedObservationalRunIntent,
) -> tuple[tuple[ArtifactRef, str], ...]:
    """Return the complete producer lineage recipe for an admitted intent."""
    edges = (
        (intent.requested_intent_ref, "observational_run_intent"),
        (intent.requested_source_ref, "requested_source"),
        (intent.resource_policy_ref, "resource_policy"),
        (intent.submitted_input_ref, "submitted_input"),
        (intent.effective_input_ref, "effective_input"),
    )
    return (
        *edges,
        *_search_binding_admission_input_edges(intent.search_binding_admission),
    )


def _has_exact_selected_input_edges(
    inputs: tuple[InputRef, ...] | list[InputRef],
    expected_edges: tuple[tuple[ArtifactRef, str], ...],
) -> bool:
    """Match the selected ref, profile and semantic role as an exact multiset."""
    if len(inputs) != len(expected_edges):
        return False
    unmatched: list[tuple[object, str, str]] = []
    for ref, role in expected_edges:
        profile = ref.manifest_profile_sha256
        if profile is None:
            return False
        unmatched.append((ref.artifact_id, profile, role))
    for edge in inputs:
        profile = edge.manifest_profile_sha256
        if profile is None:
            return False
        edge_key = (edge.artifact_id, profile, edge.role)
        try:
            unmatched.remove(edge_key)
        except ValueError:
            return False
    return not unmatched


def _same_selected_reference_or_value(left: object, right: object) -> bool:
    """Compare Search snapshot scalars normally and CAS refs by full selected identity."""
    if isinstance(left, ArtifactRef) or isinstance(right, ArtifactRef):
        return (
            isinstance(left, ArtifactRef)
            and isinstance(right, ArtifactRef)
            and _same_selected_artifact_ref(left, right)
        )
    return left == right


def _same_optional_selected_artifact_ref(left: object, right: object) -> bool:
    """Compare optional selected refs without weakening non-null identity checks."""
    if left is None or right is None:
        return left is None and right is None
    return _same_selected_artifact_ref(left, right)


def _same_optional_selected_artifact_ref_for_kind(
    left: object,
    right: object,
    *,
    absence_is_valid_for_selected_kind: bool,
) -> bool:
    """Allow matching absence only when the typed HTE outcome permits it."""
    if left is None or right is None:
        return absence_is_valid_for_selected_kind and left is None and right is None
    return _same_selected_artifact_ref(left, right)


def _same_optional_artifact_ref_payload(
    left: ArtifactRef | None,
    right: ArtifactRef | None,
) -> bool:
    """Compare the complete persisted representation of two optional artifact refs."""
    if left is None or right is None:
        return left is None and right is None
    return left.model_dump(mode="json") == right.model_dump(mode="json")


def _typed_execution_profile(value: str) -> ExecutionProfile:
    """Narrow a runtime-resolved profile to the public response contract."""
    return TypeAdapter(ExecutionProfile).validate_python(value, strict=True)


def _pre_admission_producer_event_refs(
    settlement_store: BudgetMiddleware | None,
    producer_run_binding: BudgetLedgerProducerRunBinding | None,
) -> tuple[tuple[str, ...], Literal["not_applicable", "complete", "unavailable"]]:
    """Read exact durable event IDs for one typed run binding without copying cost claims."""
    if settlement_store is None or producer_run_binding is None:
        return (), "not_applicable"
    try:
        records = settlement_store.list_producer_events_for_run_safe(producer_run_binding)
    except Exception:
        logger.exception("Pre-admission provider event references could not be read")
        return (), "unavailable"
    event_ids = tuple(sorted({str(record.event_id) for record in records}))
    return event_ids, "complete" if event_ids else "unavailable"


def _build_control_nl_producer_budget_reconciler(
    *,
    settlement_store: BudgetMiddleware,
    producer_run_binding: BudgetLedgerProducerRunBinding,
    budget_state: BudgetState,
    reentry_budget_scope: BudgetLedgerReentryBudgetScope | None = None,
    invocation_guard_binding: object | None = None,
) -> ProducerBudgetObserver:
    """Bind the canonical current producer-budget owner for N5 and N6 consumers."""
    return ProducerBudgetObserver(
        settlement_store=settlement_store,
        producer_run_binding=producer_run_binding,
        budget_state=budget_state,
        invocation_selection_pending=True,
        reentry_budget_scope=reentry_budget_scope,
        invocation_guard_binding=invocation_guard_binding,
    )


# These request keys can assert owner scope; the worker supplies them from its
# replay-validated actor/job binding or omits them when that binding is unknown.


_SCIENTIST_RUNTIME_ONLY_STATE_KEYS = frozenset({"job_id", "tenant_id", "cell_id"})
_REGISTERED_SQL_GRAPH_INPUT_STATE_KEY = "_registered_sql_model_input_selection"
_EXECUTION_INTENT_BINDING_SCHEMA = "polisyos.runtime.control_execution_intent.v2"
_NL_AUTHORIZATION_RECEIPT_KEY = "nl_authorization_receipt"
_NL_REQUEST_SNAPSHOT_KEY = "nl_request_snapshot"
_NL_REQUEST_SNAPSHOT_DIGEST_PROFILE = (
    "polisyos.runtime.authorization.nl_request_snapshot.canonical_json.v1"
)
_OBSERVATIONAL_METHOD_BASE_FQNS = frozenset(
    {
        "causal.hte.causal_forest",
        "causal.hte.double_ml",
        "causal.hte.meta_learner",
        "causal.hte.forest_dr",
    }
)
_OBSERVATIONAL_METHOD_FQN_V1_0 = "causal.hte.forest_dr@1.0.0"
_OBSERVATIONAL_METHOD_FQN_V1_1 = "causal.hte.forest_dr@1.1.0"
_OBSERVATIONAL_METHOD_FQN_V2 = frozenset(
    {
        "causal.hte.causal_forest@2.0.0",
        "causal.hte.double_ml@2.0.0",
        "causal.hte.meta_learner@2.0.0",
        "causal.hte.forest_dr@2.0.0",
    }
)
_OBSERVATIONAL_METHOD_V2_RESOURCE_PROFILE = {
    "causal.hte.causal_forest@2.0.0": (
        "econml.causal_forest_dml.native_mean@2.0",
        "producer_scoped_joblib_parallelism_one",
        1,
    ),
    "causal.hte.double_ml@2.0.0": (
        "econml.dml.point_only@2.0",
        "producer_scoped_joblib_parallelism_one",
        None,
    ),
    "causal.hte.meta_learner@2.0.0": (
        "econml.meta_learner.point_only@2.0",
        "producer_scoped_joblib_parallelism_one",
        None,
    ),
    "causal.hte.forest_dr@2.0.0": (
        "econml.forest_dr.native_mean@2.0",
        "producer_scoped_joblib_parallelism_one",
        1,
    ),
}
_OBSERVATIONAL_METHOD_CONTRACT_TARGET_ID = "foundry.causal.hte_observational_data.v1"
_OBSERVATIONAL_METHOD_CONTRACT_TARGET = (
    "polisyos.foundry.methods.catalog.causal.protocols.HTEObservationalData"
)
_OBSERVATIONAL_SOURCE_ACCESS_STATUS = "not_established"
_OBSERVATIONAL_METHOD_N_JOBS_PARAMETER = "n_jobs"
_OBSERVATIONAL_METHOD_SERVER_SEED = 0
_GRAPH_METHOD_EXECUTION_BUNDLE_ROLE = "method_execution_bundle"
_GRAPH_METHOD_BINDING_SET_ROLE = "method_metric_binding_set"
_MAX_GRAPH_PRODUCER_EMISSIONS = 16
_MAX_GRAPH_ROLE_REFS_PER_EMISSION = 8
_MAX_GRAPH_DERIVED_REF_SCAN = 256
_GRAPH_PRODUCER_RECEIPT_SEAL = object()
_RUN_LIFECYCLE_OWNER_SCOPE_UNSET = object()
_BoundedArtifactModelT = TypeVar("_BoundedArtifactModelT", bound=BaseModel)


def _read_observational_resource_policy_artifact(
    *,
    store: CoreJSONArtifactBoundedMemberReader,
    policy_ref: ArtifactRef,
    source_ref: ArtifactRef,
    source_governance: ArtifactGovernanceInfo,
    source_tenant_context: ArtifactTenantContextInfo | None,
    limits: CoreJsonReadLimits,
    source_scope: _ObservationalSourceReadScope | None = None,
) -> _ObservationalInputResourcePolicy:
    """Resolve the exact Runtime policy artifact and its selected source lineage."""
    from polisyos.core.artifacts import (
        read_core_json_artifact_bounded,
        validate_core_model_bounded_read,
    )
    from polisyos.core.contracts.runtime import ObservationalInputResourcePolicy
    from polisyos.runtime.http.services.control.owned_attempt_anchor import (
        _require_full_profile_ref,
    )

    policy_ref = _require_full_profile_ref(
        policy_ref,
        code="observational_resource_policy_manifest_binding_mismatch",
    )
    source_ref = _require_full_profile_ref(
        source_ref,
        code="observational_resource_policy_manifest_binding_mismatch",
    )
    source_scope = source_scope or _current_source_read_scope()
    _require_source_read_owner(store, source_scope)
    bounded = read_core_json_artifact_bounded(store, policy_ref, limits=limits)
    manifest = bounded.manifest
    policy_governance, policy_tenant_context, _ = _explicit_source_manifest_metadata(
        raw_manifest_bytes=bounded.raw_manifest_bytes,
        typed_governance=manifest.governance,
        tenant_context=manifest.tenant_context,
    )
    if (
        not _same_selected_artifact_ref(bounded.effective_ref, policy_ref)
        or policy_ref.kind != "runtime.observational_input_resource_policy"
        or policy_ref.media_type != "application/json"
        or policy_ref.manifest_profile_sha256 is None
        or manifest.kind != "runtime.observational_input_resource_policy"
        or manifest.media_type != "application/json"
        or manifest.artifact_schema
        != SchemaInfo(name="polisyos.runtime.ObservationalInputResourcePolicy", version="1.0")
        or policy_governance != source_governance
        or len(manifest.inputs) != 1
        or manifest.inputs[0].artifact_id != source_ref.artifact_id
        or manifest.inputs[0].manifest_profile_sha256 != source_ref.manifest_profile_sha256
    ):
        raise ValueError("observational_resource_policy_manifest_binding_mismatch")
    _require_derived_tenant_context(policy_tenant_context, source_scope, source_tenant_context)
    policy = validate_core_model_bounded_read(ObservationalInputResourcePolicy, bounded)
    if type(policy) is not ObservationalInputResourcePolicy:
        raise ValueError("observational_resource_policy_payload_invalid")
    return policy


def _validate_direct_method_execution_selection_artifacts(
    *,
    store: CoreJSONArtifactBoundedMemberReader,
    selection: _DirectMethodExecutionSelection,
    limits: CoreJsonReadLimits,
    source_scope: _ObservationalSourceReadScope | None = None,
) -> None:
    """Bind persisted direct-method refs to exact producer manifests and lineage edges."""
    from polisyos.core.artifacts import (
        read_core_json_artifact_bounded,
        read_core_manifest_profile_bounded,
        validate_core_model_bounded_read,
    )
    from polisyos.core.contracts.runtime import (
        ContentAdmittedObservationalRunIntent,
        MethodExecutionCandidateOutcome,
        ObservationalRunIntent,
        _expected_content_admitted_limitations,
        _observational_intent_manifest_identity,
    )
    from polisyos.runtime.http.services.control.owned_attempt_anchor import (
        _require_full_profile_ref,
    )

    source_scope = source_scope or _current_source_read_scope()
    _require_source_read_owner(store, source_scope)

    def read_manifest(
        ref: ArtifactRef,
        *,
        kind: str,
        schema: SchemaInfo | None,
    ) -> CoreJsonManifestBoundedRead:
        ref = _require_full_profile_ref(
            ref,
            code="direct_method_execution_manifest_profile_required",
        )
        bounded = read_core_manifest_profile_bounded(
            store,
            ref,
            max_manifest_bytes=limits.max_manifest_bytes,
        )
        manifest = bounded.manifest
        if (
            not _same_selected_artifact_ref(bounded.effective_ref, ref)
            or manifest.kind != kind
            or manifest.media_type != "application/json"
            or manifest.artifact_schema != schema
        ):
            raise ValueError("direct_method_execution_manifest_contract_mismatch")
        return bounded

    def read_intent(
        ref: ArtifactRef,
        *,
        model: type[_BoundedArtifactModelT],
        kind: str,
        schema_name: str,
    ) -> _BoundedArtifactModelT:
        ref = _require_full_profile_ref(
            ref,
            code="direct_method_execution_intent_profile_required",
        )
        bounded = read_core_json_artifact_bounded(store, ref, limits=limits)
        manifest = bounded.manifest
        payload = bounded.value
        if not isinstance(payload, Mapping):
            raise ValueError("direct_method_execution_intent_payload_invalid")
        payload_version = payload.get("schema_version")
        if type(payload_version) is not str:
            raise ValueError("direct_method_execution_intent_schema_version_invalid")
        try:
            expected_kind, expected_name, expected_version = (
                _observational_intent_manifest_identity(payload_version)
            )
        except ValueError:
            expected_kind = expected_name = expected_version = None
        if (
            not _same_selected_artifact_ref(bounded.effective_ref, ref)
            or manifest.kind != kind
            or manifest.kind != expected_kind
            or manifest.media_type != "application/json"
            or expected_name != schema_name
            or expected_version is None
            or manifest.artifact_schema != SchemaInfo(name=schema_name, version=expected_version)
        ):
            raise ValueError("direct_method_execution_intent_manifest_mismatch")
        return validate_core_model_bounded_read(model, bounded)

    requested_intent = cast(
        "ObservationalRunIntent",
        read_intent(
            selection.observational_run_intent_ref,
            model=ObservationalRunIntent,
            kind="runtime.observational_run_intent",
            schema_name="polisyos.runtime.ObservationalRunIntent",
        ),
    )
    admitted_intent = cast(
        "ContentAdmittedObservationalRunIntent",
        read_intent(
            selection.content_admitted_intent_ref,
            model=ContentAdmittedObservationalRunIntent,
            kind="runtime.content_admitted_observational_run_intent",
            schema_name="polisyos.runtime.ContentAdmittedObservationalRunIntent",
        ),
    )
    if (
        requested_intent.job_id != selection.job_id
        or requested_intent.run_id != selection.run_id
        or requested_intent.requested_source_ref != selection.requested_source_ref
        or requested_intent.protocol != selection.source_protocol
        or requested_intent.method_fqn != selection.method_fqn
        or requested_intent.method_version != selection.method_version
        or requested_intent.method_abi_digest != selection.method_abi_digest
        or requested_intent.method_build_digest != selection.method_build_digest
        or requested_intent.method_build_digest_scope != selection.method_build_digest_scope
        or requested_intent.resource_policy_ref != selection.resource_policy_ref
        or admitted_intent.resource_policy_ref != selection.resource_policy_ref
        or requested_intent.resource_policy_digest != selection.resource_policy_digest
        or selection.selection_digest is None
        or requested_intent.selection_digest() != selection.selection_digest
        or admitted_intent.selection_digest != selection.selection_digest
        or requested_intent.source_access_revalidation_status
        != selection.source_access_revalidation_status
        or admitted_intent.source_access_revalidation_status
        != selection.source_access_revalidation_status
        or selection.source_access_revalidation_status != _OBSERVATIONAL_SOURCE_ACCESS_STATUS
        or admitted_intent.job_id != selection.job_id
        or admitted_intent.run_id != selection.run_id
        or admitted_intent.attempt != selection.attempt
        or admitted_intent.requested_intent_ref != selection.observational_run_intent_ref
        or admitted_intent.requested_source_ref != selection.requested_source_ref
        or admitted_intent.submitted_input_ref != selection.submitted_input_ref
        or admitted_intent.effective_input_ref != selection.effective_input_ref
        or admitted_intent.contract_target_id != selection.contract_target_id
        or admitted_intent.contract_target_id != _OBSERVATIONAL_METHOD_CONTRACT_TARGET_ID
        or admitted_intent.contract_target != selection.contract_target
        or admitted_intent.method_fqn != selection.method_fqn
        or requested_intent.owned_hte_request_context != selection.owned_hte_request_context
        or admitted_intent.owned_hte_request_context != selection.owned_hte_request_context
        or (
            requested_intent.schema_version == "polisyos.runtime.observational_run_intent.v3"
            and (
                admitted_intent.schema_version
                != "polisyos.runtime.content_admitted_observational_run_intent.v3"
                or admitted_intent.search_binding_admission
                != requested_intent.search_binding_admission
            )
        )
        or admitted_intent.source_protocol != selection.source_protocol
        or admitted_intent.normalization != selection.normalization
        or admitted_intent.limitations != selection.limitations
        or admitted_intent.resource_policy_digest != selection.resource_policy_digest
        or requested_intent.contract_target_id != selection.contract_target_id
        or requested_intent.contract_target_fqn != selection.contract_target
        or admitted_intent.source_manifest_sha256 != requested_intent.source_manifest_sha256
        or admitted_intent.limitations
        != _expected_content_admitted_limitations(
            selection.source_protocol,
            source_access_revalidation_status=selection.source_access_revalidation_status,
        )
        or admitted_intent.observed_manifest_bytes
        != admitted_intent.observed_manifest_selection_bytes
        or admitted_intent.observed_manifest_selection_bytes
        > requested_intent.resource_policy.max_manifest_bytes
        or admitted_intent.observed_manifest_verification_bytes
        > requested_intent.resource_policy.max_manifest_bytes
        or admitted_intent.observed_payload_bytes > requested_intent.resource_policy.max_bytes
        or admitted_intent.observed_depth > requested_intent.resource_policy.max_depth
        or admitted_intent.observed_elements > requested_intent.resource_policy.max_elements
        or admitted_intent.observed_source_bytes
        > (
            2 * requested_intent.resource_policy.max_manifest_bytes
            + requested_intent.resource_policy.max_bytes
        )
    ):
        raise ValueError("direct_method_execution_intent_lineage_mismatch")

    input_policy = requested_intent.resource_policy
    if (
        admitted_intent.observed_manifest_selection_bytes > input_policy.max_manifest_bytes
        or admitted_intent.observed_manifest_verification_bytes > input_policy.max_manifest_bytes
        or admitted_intent.observed_payload_bytes > input_policy.max_bytes
        or admitted_intent.observed_depth > input_policy.max_depth
        or admitted_intent.observed_elements > input_policy.max_elements
        or admitted_intent.observed_source_bytes
        > (2 * input_policy.max_manifest_bytes + input_policy.max_bytes)
    ):
        raise ValueError("direct_method_execution_read_usage_exceeds_requested_policy")

    expected_source_schema = (
        SchemaInfo(name="polisyos.ir.ObservationMethodInputEnvelope", version="1.0")
        if selection.source_protocol == "method_input_envelope_v1"
        else None
    )
    source_read = read_manifest(
        selection.requested_source_ref,
        kind=selection.requested_source_ref.kind,
        schema=expected_source_schema,
    )
    source_manifest = source_read.manifest
    source_governance, source_tenant_context, source_manifest_sha256 = (
        _explicit_source_manifest_metadata(
            raw_manifest_bytes=source_read.raw_manifest_bytes,
            typed_governance=source_manifest.governance,
            tenant_context=source_manifest.tenant_context,
            expected_sha256=requested_intent.source_manifest_sha256,
        )
    )
    expected_source_kind = (
        "ir.observation_method_input"
        if selection.source_protocol == "method_input_envelope_v1"
        else "ir.observational_data"
    )
    _require_supported_candidate_source(
        store, source_scope, source_governance, source_tenant_context
    )
    requested_intent_manifest = read_manifest(
        selection.observational_run_intent_ref,
        kind="runtime.observational_run_intent",
        schema=SchemaInfo(
            name="polisyos.runtime.ObservationalRunIntent",
            version=_observational_intent_manifest_identity(requested_intent.schema_version)[2],
        ),
    ).manifest
    admitted_intent_manifest = read_manifest(
        selection.content_admitted_intent_ref,
        kind="runtime.content_admitted_observational_run_intent",
        schema=SchemaInfo(
            name="polisyos.runtime.ContentAdmittedObservationalRunIntent",
            version=_observational_intent_manifest_identity(admitted_intent.schema_version)[2],
        ),
    ).manifest

    if (
        source_manifest.kind != expected_source_kind
        or requested_intent.source_manifest_sha256 != source_manifest_sha256
        or requested_intent.source_governance != source_governance
        or requested_intent.source_tenant_context != source_tenant_context
        or admitted_intent.source_governance != source_governance
        or admitted_intent.source_tenant_context != source_tenant_context
        or requested_intent.source_access_revalidation_status != _OBSERVATIONAL_SOURCE_ACCESS_STATUS
        or not _has_exact_selected_input_edges(
            tuple(requested_intent_manifest.inputs),
            _observational_run_intent_input_edges(requested_intent),
        )
        or not _has_exact_selected_input_edges(
            tuple(admitted_intent_manifest.inputs),
            _content_admitted_intent_input_edges(admitted_intent),
        )
    ):
        raise ValueError("direct_method_execution_source_manifest_lineage_mismatch")

    for derived_manifest in (requested_intent_manifest, admitted_intent_manifest):
        _require_derived_tenant_context(
            derived_manifest.tenant_context, source_scope, source_tenant_context
        )

    selected_policy = _read_observational_resource_policy_artifact(
        store=store,
        policy_ref=selection.resource_policy_ref,
        source_ref=selection.requested_source_ref,
        source_governance=source_governance,
        source_tenant_context=source_tenant_context,
        limits=limits,
        source_scope=source_scope,
    )
    if (
        selected_policy != requested_intent.resource_policy
        or selected_policy.digest() != selection.resource_policy_digest
        or admitted_intent.resource_policy_digest != selection.resource_policy_digest
    ):
        raise ValueError("direct_method_execution_resource_policy_lineage_mismatch")

    effective_read = read_manifest(
        selection.effective_input_ref,
        kind="ir.observation_method_input",
        schema=SchemaInfo(name="polisyos.ir.ObservationMethodInputEnvelope", version="1.0"),
    )
    effective_governance, effective_tenant_context, _ = _explicit_source_manifest_metadata(
        raw_manifest_bytes=effective_read.raw_manifest_bytes,
        typed_governance=effective_read.manifest.governance,
        tenant_context=effective_read.manifest.tenant_context,
    )
    if effective_governance != source_governance:
        raise ValueError("direct_method_execution_effective_input_metadata_mismatch")
    if selection.source_protocol == "method_input_envelope_v1":
        if effective_tenant_context != source_tenant_context:
            raise ValueError("direct_method_execution_effective_input_metadata_mismatch")
    else:
        _require_derived_tenant_context(
            effective_tenant_context, source_scope, source_tenant_context
        )
    if selection.source_protocol == "method_input_envelope_v1":
        if selection.effective_input_ref != selection.submitted_input_ref:
            raise ValueError("direct_method_execution_effective_input_passthrough_mismatch")
    else:
        effective_source_edges = [
            edge
            for edge in effective_read.manifest.inputs
            if edge.role == "legacy_hte_json_v1_source"
        ]
        if (
            len(effective_read.manifest.inputs) != 1
            or len(effective_source_edges) != 1
            or effective_source_edges[0].artifact_id != selection.submitted_input_ref.artifact_id
            or effective_source_edges[0].manifest_profile_sha256
            != selection.submitted_input_ref.manifest_profile_sha256
        ):
            raise ValueError("direct_method_execution_effective_input_lineage_mismatch")
    result_read = read_manifest(
        selection.method_result_ref,
        kind="scientist.method_result.causal.hte",
        schema=SchemaInfo(name="polisyos.scientist.MethodResult", version="0.1.0"),
    )
    evidence_manifest_read = read_manifest(
        selection.method_evidence_ref,
        kind="scientist.method_evidence",
        schema=SchemaInfo(
            name="polisyos.scientist.MethodExecutionEvidence",
            version="0.1.0",
        ),
    )
    for output_read in (result_read, evidence_manifest_read):
        output_governance, output_tenant_context, _ = _explicit_source_manifest_metadata(
            raw_manifest_bytes=output_read.raw_manifest_bytes,
            typed_governance=output_read.manifest.governance,
            tenant_context=output_read.manifest.tenant_context,
        )
        _require_derived_tenant_context(output_tenant_context, source_scope, source_tenant_context)
        if output_governance != source_governance:
            raise ValueError("direct_method_execution_output_metadata_mismatch")

    if selection.hte is not None:
        hte_manifest_specs = [
            (
                selection.hte_outcome_ref,
                "ir.hte_outcome",
                "polisyos.ir.HTEOutcome",
                "1.0",
            )
        ]
        if selection.hte.kind == "point_estimate":
            hte_manifest_specs.append(
                (
                    selection.point_result_ref,
                    "ir.hte_point_result",
                    "polisyos.ir.HTEPointResult",
                    "1.0",
                )
            )
        if selection.hte.kind == "interval_estimate":
            hte_manifest_specs.extend(
                (
                    (
                        selection.hte_result_ref,
                        "ir.hte_result",
                        "ir.hte_result",
                        "1.0",
                    ),
                    (
                        selection.inference_basis_ref,
                        "ir.ate_inference_basis",
                        "polisyos.ir.ATEInferenceBasis",
                        "1.0",
                    ),
                )
            )
        if selection.inference_basis_ref is not None and selection.hte.kind == "point_estimate":
            hte_manifest_specs.append(
                (
                    selection.inference_basis_ref,
                    "ir.ate_inference_basis",
                    "polisyos.ir.ATEInferenceBasis",
                    "1.0",
                )
            )
        if selection.hte.kind == "refusal":
            hte_manifest_specs.append(
                (
                    selection.refusal_diagnostic_ref,
                    "ir.hte_refusal_diagnostic",
                    "polisyos.ir.HTERefusalDiagnostic",
                    "1.0",
                )
            )
        for ref, kind, schema_name, schema_version in hte_manifest_specs:
            if ref is None:
                raise ValueError("direct_method_execution_hte_manifest_ref_missing")
            read_manifest(
                ref,
                kind=kind,
                schema=SchemaInfo(name=schema_name, version=schema_version),
            )
    result_manifest = result_read.manifest
    evidence_manifest = evidence_manifest_read.manifest

    evidence_ref = _require_full_profile_ref(
        selection.method_evidence_ref,
        code="direct_method_execution_evidence_profile_required",
    )
    evidence_read = read_core_json_artifact_bounded(
        store,
        evidence_ref,
        limits=limits,
    )
    evidence_payload = evidence_read.value
    if not isinstance(evidence_payload, Mapping):
        raise ValueError("direct_method_execution_evidence_content_invalid")
    evidence_candidate_outcome = evidence_payload.get("candidate_outcome")
    if selection.candidate_outcome is None:
        if evidence_candidate_outcome is not None:
            raise ValueError("direct_method_execution_candidate_outcome_unbound")
    else:
        try:
            checked_candidate_outcome = MethodExecutionCandidateOutcome.from_json_payload(
                evidence_candidate_outcome
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("direct_method_execution_candidate_outcome_invalid") from exc
        if checked_candidate_outcome != selection.candidate_outcome:
            raise ValueError("direct_method_execution_candidate_outcome_mismatch")
    try:
        evidence_result_ref = ArtifactRef.model_validate(evidence_payload.get("method_result_ref"))
    except (TypeError, ValueError) as exc:
        raise ValueError("direct_method_execution_evidence_content_invalid") from exc
    owned_attempt_anchor_ref = selection.owned_attempt_anchor_ref
    if selection.method_fqn in _OBSERVATIONAL_METHOD_FQN_V2:
        if owned_attempt_anchor_ref is None:
            raise ValueError("direct_method_execution_owned_anchor_missing")
        selected_owned_attempt_anchor_ref = owned_attempt_anchor_ref
    else:
        selected_owned_attempt_anchor_ref = None
    effective_input_ref = selection.effective_input_ref
    if effective_input_ref is None:
        raise ValueError("direct_method_execution_effective_input_missing")
    expected_producer_limitations = _expected_content_admitted_limitations(
        selection.source_protocol,
        source_access_revalidation_status=None,
    )

    if (
        evidence_payload.get("authority_purpose") != "method_execution"
        or evidence_payload.get("method_fqn") != selection.method_fqn
        or evidence_payload.get("method_version") != selection.method_version
        or evidence_payload.get("method_abi_digest") != selection.method_abi_digest
        or evidence_payload.get("method_build_digest") != selection.method_build_digest
        or evidence_payload.get("resource_policy_digest") != selection.resource_policy_digest
        or evidence_payload.get("resource_policy_ref")
        != selection.resource_policy_ref.model_dump(mode="json")
        or evidence_payload.get("source_protocol") != selection.source_protocol
        or evidence_payload.get("normalization") != selection.normalization
        or evidence_payload.get("limitations") != list(expected_producer_limitations)
        or evidence_payload.get("requested_source_ref")
        != selection.requested_source_ref.model_dump(mode="json")
        or evidence_payload.get("observational_run_intent_ref")
        != selection.observational_run_intent_ref.model_dump(mode="json")
        or evidence_payload.get("content_admitted_intent_ref")
        != selection.content_admitted_intent_ref.model_dump(mode="json")
        or evidence_payload.get("submitted_input_ref")
        != selection.submitted_input_ref.model_dump(mode="json")
        or evidence_payload.get("effective_input_ref")
        != effective_input_ref.model_dump(mode="json")
        or evidence_payload.get("method_result_ref")
        != selection.method_result_ref.model_dump(mode="json")
        or evidence_result_ref != selection.method_result_ref
        or (
            selected_owned_attempt_anchor_ref is not None
            and evidence_payload.get("owned_attempt_anchor_ref")
            != selected_owned_attempt_anchor_ref.model_dump(mode="json")
        )
        or (
            selection.method_fqn in _OBSERVATIONAL_METHOD_FQN_V2
            and selection.hte is not None
            and evidence_payload.get("materialization_binding_ref")
            != (
                selection.hte.materialization_binding_ref.model_dump(mode="json")
                if selection.hte.materialization_binding_ref is not None
                else None
            )
        )
        or (
            selection.method_fqn not in _OBSERVATIONAL_METHOD_FQN_V2
            and (
                "owned_attempt_anchor_ref" in evidence_payload
                or "materialization_binding_ref" in evidence_payload
            )
        )
    ):
        raise ValueError("direct_method_execution_evidence_content_mismatch")

    expected_lineage = (
        ("requested_source", selection.requested_source_ref),
        ("observational_run_intent", selection.observational_run_intent_ref),
        ("content_admitted_intent", selection.content_admitted_intent_ref),
        ("submitted_method_input", selection.submitted_input_ref),
        ("effective_method_input", selection.effective_input_ref),
        ("method_resource_policy", selection.resource_policy_ref),
    )
    if selection.method_fqn in _OBSERVATIONAL_METHOD_FQN_V2:
        if selection.owned_attempt_anchor_ref is None or selection.hte is None:
            raise ValueError("direct_method_execution_owned_anchor_missing")
        if selection.hte.materialization_binding_ref is not None:
            expected_lineage += (
                (
                    "physical_source_materialization_binding",
                    selection.hte.materialization_binding_ref,
                ),
            )
        expected_lineage += (("owned_attempt_anchor", selection.owned_attempt_anchor_ref),)

    def has_exact_inputs(
        inputs: tuple[object, ...] | list[object],
        expected: tuple[tuple[str, ArtifactRef], ...],
    ) -> bool:
        if len(inputs) != len(expected):
            return False
        remaining = list(expected)
        for edge in inputs:
            edge_role = getattr(edge, "role", None)
            edge_id = getattr(edge, "artifact_id", None)
            edge_profile = getattr(edge, "manifest_profile_sha256", None)
            match = next(
                (
                    index
                    for index, (role, ref) in enumerate(remaining)
                    if edge_role == role
                    and edge_id == ref.artifact_id
                    and edge_profile == ref.manifest_profile_sha256
                ),
                None,
            )
            if match is None:
                return False
            remaining.pop(match)
        return not remaining

    evidence_lineage = (
        ("method_result", selection.method_result_ref),
        *expected_lineage,
    )
    if not has_exact_inputs(
        tuple(result_manifest.inputs), expected_lineage
    ) or not has_exact_inputs(tuple(evidence_manifest.inputs), evidence_lineage):
        raise ValueError("direct_method_execution_output_lineage_mismatch")


def _reject_duplicate_json_object_members(
    pairs: list[tuple[str, Any]],
) -> dict[str, Any]:
    """Decode one raw metadata object without ambiguous duplicate keys."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("observational_manifest_duplicate_member")
        result[key] = value
    return result


def _explicit_source_manifest_metadata(
    *,
    raw_manifest_bytes: bytes,
    typed_governance: ArtifactGovernanceInfo | None,
    tenant_context: ArtifactTenantContextInfo | None,
    expected_sha256: str | None = None,
) -> tuple[ArtifactGovernanceInfo, ArtifactTenantContextInfo | None, str]:
    """Bind raw explicit classification, selected typed metadata, and its digest."""
    if type(raw_manifest_bytes) is not bytes:
        raise ValueError("observational_source_manifest_raw_invalid")
    try:
        raw_manifest = json.loads(
            raw_manifest_bytes.decode("utf-8"),
            object_pairs_hook=_reject_duplicate_json_object_members,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
        raise ValueError("observational_source_manifest_raw_invalid") from exc
    raw_governance = raw_manifest.get("governance") if isinstance(raw_manifest, Mapping) else None
    raw_classification = (
        raw_governance.get("classification") if isinstance(raw_governance, Mapping) else None
    )
    if (
        not isinstance(typed_governance, ArtifactGovernanceInfo)
        or type(raw_classification) is not str
        or not raw_classification.strip()
        or raw_classification != typed_governance.classification
    ):
        raise ValueError("observational_source_governance_not_explicit")
    if tenant_context is not None and not isinstance(tenant_context, ArtifactTenantContextInfo):
        raise ValueError("observational_source_tenant_context_invalid")
    manifest_sha256 = hashlib.sha256(raw_manifest_bytes).hexdigest()
    if expected_sha256 is not None and manifest_sha256 != expected_sha256:
        raise ValueError("observational_source_manifest_pin_drift")
    return typed_governance, tenant_context, manifest_sha256


@dataclass(frozen=True, slots=True)
class _RuntimeGraphProducerEmission:
    """Bounded refs-only facts from one actual Foundry ExecuteResult."""

    emission_index: int
    execute_result_status: Literal["ok", "failed", "not_established"]
    output_ref_status: Literal["complete", "partial", "none"]
    simulation_result_ref: ArtifactRef | None
    method_execution_bundle_refs: tuple[ArtifactRef, ...]
    method_metric_binding_set_refs: tuple[ArtifactRef, ...]


@dataclass(frozen=True, slots=True)
class _RuntimeGraphProducerReceipt:
    """Private ref-only evidence captured at the actual Foundry execute boundary."""

    job_id: str
    run_id: str
    attempt: int
    lease_owner: str
    emissions: tuple[tuple[ArtifactRef, ArtifactRef, ArtifactRef], ...]
    diagnostics: tuple[_RuntimeGraphProducerEmission, ...]
    inventory_truncated: bool
    seal: object

    def is_runtime_minted(self) -> bool:
        """Return whether this receipt was minted by the scoped server wrapper."""
        return self.seal is _GRAPH_PRODUCER_RECEIPT_SEAL

    def diagnostic_model(self) -> MethodExecutionProducerDiagnostic:
        """Build a strict candidate-only projection of the bounded output inventory."""
        from polisyos.core.contracts.runtime import (
            MethodExecutionProducerDiagnostic,
            MethodExecutionProducerEmissionDiagnostic,
        )

        return MethodExecutionProducerDiagnostic(
            job_id=self.job_id,
            run_id=self.run_id,
            attempt=self.attempt,
            emissions=tuple(
                MethodExecutionProducerEmissionDiagnostic(
                    emission_index=item.emission_index,
                    execute_result_status=item.execute_result_status,
                    output_ref_status=item.output_ref_status,
                    simulation_result_ref=item.simulation_result_ref,
                    method_execution_bundle_refs=item.method_execution_bundle_refs,
                    method_metric_binding_set_refs=item.method_metric_binding_set_refs,
                )
                for item in self.diagnostics
            ),
            inventory_truncated=self.inventory_truncated,
        )


@dataclass(frozen=True, slots=True)
class _ScientistGraphOutputRefs:
    """Retain only selected graph refs after the Scientist state is released."""

    simulation_result_ref: ArtifactRef | None
    method_execution_bundle_ref: ArtifactRef | None
    method_metric_binding_set_ref: ArtifactRef | None


@dataclass(frozen=True, slots=True)
class _LegacyScientistWorkflowRun:
    """Internal output from one selected Scientist invocation and Foundry capture."""

    graph_output_refs: _ScientistGraphOutputRefs
    source_experiment_state_ref: ArtifactRef | None
    graph_producer_receipt: _RuntimeGraphProducerReceipt | None


@dataclass(frozen=True, slots=True)
class CompletedMethodMetricSource:
    """Owner-resolved graph source for a later candidate evaluation request.

    The request candidate is compared against the source candidate captured by the
    sealed AD01 admission. The Core state ref is retained as run provenance; it is
    not interpreted as scientific evidence.
    """

    source_run_id: str
    source_candidate_ref: ArtifactRef
    source_experiment_state_ref: ArtifactRef
    selection: _GraphMethodExecutionSelection


class _CurrentMethodMetricProjectionReadResult(Protocol):
    """Small read-only result from the bounded current AD01 projection reader."""

    @property
    def status(self) -> Literal["selected", "verification_missing", "invalid"]: ...

    @property
    def vector_ref(self) -> object | None: ...

    @property
    def observations(self) -> tuple[object, ...]: ...

    @property
    def limitations(self) -> tuple[str, ...]: ...


class _MethodParameterSpecProtocol(Protocol):
    """One already-registered method parameter contract."""

    name: str
    default: object
    bounds: tuple[int | float | None, int | float | None]


class _MethodSignatureProtocol(Protocol):
    """The small exact registration view needed by Runtime admission."""

    fqn: str
    version: str
    parameters: tuple[_MethodParameterSpecProtocol, ...]

    def abi_digest(self) -> str: ...


@dataclass(frozen=True, slots=True)
class _RuntimeObservationalMethodRegistration:
    """One startup-pinned registration and its bounded input-family profile."""

    method_class: type[Any]
    signature: _MethodSignatureProtocol
    build_digest: str
    contract_target: str
    n_jobs_parameter: str | None
    method_profile_id: str | None = None
    execution_scope: str | None = None


class _MethodMetricSourceTupleProtocol(Protocol):
    """The fixed selected graph refs admitted by the AD01 worker."""

    job_id: str
    run_id: str
    attempt: int
    method_result_ref: ArtifactRef | None
    simulation_result_ref: ArtifactRef
    method_execution_bundle_ref: ArtifactRef
    method_metric_binding_set_ref: ArtifactRef


class _RuntimeMethodMetricProjectionArtifactStore(
    CoreJSONArtifactStore,
    CoreJSONArtifactBoundedInputManifestReceiptReader,
    CoreJSONArtifactBoundedMemberReader,
    Protocol,
):
    """Runtime-checkable composite surface required for AD01 metric projection."""


class _VerifiedMethodMetricProjectionAdmissionProtocol(Protocol):
    """The sealed AD01 receipt fields that Runtime must reconcile before commit."""

    source_tuple: _MethodMetricSourceTupleProtocol
    source_candidate_ref: ArtifactRef
    vector_ref: ArtifactRef
    verifier_revision: str
    verifier_implementation_sha256: str


class _RuntimeOriginCapturingFoundryPort:
    """Delegate Foundry calls while retaining a bounded receipt of actual graph outputs."""

    def __init__(
        self,
        *,
        delegate: _FoundryPortProtocol,
        job_id: str,
        run_id: str,
        attempt: int,
        lease_owner: str,
        registered_sql_input: RegisteredSQLGraphInput | None = None,
    ) -> None:
        if not job_id or not run_id or type(attempt) is not int or attempt < 1 or not lease_owner:
            raise ValueError("runtime_graph_producer_scope_not_established")
        self._delegate = delegate
        self._job_id = job_id
        self._run_id = run_id
        self._attempt = attempt
        self._lease_owner = lease_owner
        self._registered_sql_input = registered_sql_input
        self.registered_sql_result_captured = False
        self._emissions: list[tuple[ArtifactRef, ArtifactRef, ArtifactRef]] = []
        self._diagnostics: list[_RuntimeGraphProducerEmission] = []
        self._inventory_truncated = False

    def compile(self, store: ArtifactStore, request: CompileRequest) -> CompileResult:
        """Forward compilation to the server-selected Foundry port."""
        result = self._delegate.compile(store, request)
        if self._registered_sql_input is not None:
            self._registered_sql_input.capture_compiled(request, result)
        return result

    def execute(
        self,
        store: ArtifactStore,
        request: ExecuteRequest,
        *,
        derived_tenant_context: ArtifactTenantContextInfo | None = None,
    ) -> ExecuteResult:
        """Capture actual ExecuteResult refs without retaining payloads or arrays."""
        if self._registered_sql_input is not None:
            from polisyos.core.artifacts.protocol import matches_runtime_protocol

            selected_store = _configured_core_read_owner(store)
            if not matches_runtime_protocol(selected_store, CoreJSONArtifactStore):
                raise ValueError("registered_sql_graph_input_store_not_established")
            request = self._registered_sql_input.prepare_execution(
                selected_store, request, derived_tenant_context=derived_tenant_context
            )
        if derived_tenant_context is None:
            result = self._delegate.execute(store, request)
        else:
            result = self._delegate.execute(
                store, request, derived_tenant_context=derived_tenant_context
            )
        self._capture_execute_result(result)
        if self._registered_sql_input is not None:
            self.registered_sql_result_captured = (
                result.ok
                and result.simulation_result_ref is not None
                and result.method_execution_bundle_ref is not None
            )
        return result

    def producer_receipt(self) -> _RuntimeGraphProducerReceipt | None:
        """Freeze the bounded collector after the scoped Scientist invocation."""
        return _RuntimeGraphProducerReceipt(
            job_id=self._job_id,
            run_id=self._run_id,
            attempt=self._attempt,
            lease_owner=self._lease_owner,
            emissions=tuple(self._emissions),
            diagnostics=tuple(self._diagnostics),
            inventory_truncated=self._inventory_truncated,
            seal=_GRAPH_PRODUCER_RECEIPT_SEAL,
        )

    def _capture_execute_result(self, result: object) -> None:
        simulation_observed = getattr(result, "simulation_result_ref", None)
        derived_refs = getattr(result, "derived_refs", None)
        if not isinstance(derived_refs, (list, tuple)):
            derived_refs = ()
        bundle_refs: list[ArtifactRef] = []
        binding_refs: list[ArtifactRef] = []
        bundle_observed = False
        binding_observed = False
        invalid_output_ref = False
        derived_scan_truncated = False
        for index, item in enumerate(derived_refs):
            if index >= _MAX_GRAPH_DERIVED_REF_SCAN:
                derived_scan_truncated = True
                break
            role = getattr(item, "role", None)
            if role not in {
                _GRAPH_METHOD_EXECUTION_BUNDLE_ROLE,
                _GRAPH_METHOD_BINDING_SET_ROLE,
            }:
                continue
            target = bundle_refs if role == _GRAPH_METHOD_EXECUTION_BUNDLE_ROLE else binding_refs
            if role == _GRAPH_METHOD_EXECUTION_BUNDLE_ROLE:
                bundle_observed = True
                expected_kind = "foundry.method_execution_bundle"
            else:
                binding_observed = True
                expected_kind = "foundry.method_metric_binding_set"
            ref = getattr(item, "ref", None)
            if (
                not isinstance(ref, ArtifactRef)
                or ref.kind != expected_kind
                or ref.media_type != "application/json"
                or ref.manifest_profile_sha256 is None
            ):
                invalid_output_ref = True
                continue
            if len(target) >= _MAX_GRAPH_ROLE_REFS_PER_EMISSION:
                derived_scan_truncated = True
                continue
            target.append(ref)

        simulation_ref: ArtifactRef | None = None
        if simulation_observed is not None:
            if (
                isinstance(simulation_observed, ArtifactRef)
                and simulation_observed.kind == "foundry.simulation_result"
                and simulation_observed.media_type == "application/json"
                and simulation_observed.manifest_profile_sha256 is not None
            ):
                simulation_ref = simulation_observed
            else:
                invalid_output_ref = True

        if not (simulation_observed is not None or bundle_observed or binding_observed):
            if derived_scan_truncated:
                self._inventory_truncated = True
            return

        if len(self._diagnostics) >= _MAX_GRAPH_PRODUCER_EMISSIONS:
            self._inventory_truncated = True
            return

        direct_bundle_ref = getattr(result, "method_execution_bundle_ref", None)
        direct_bundle_mismatch = direct_bundle_ref is not None and (
            not isinstance(direct_bundle_ref, ArtifactRef)
            or len(bundle_refs) != 1
            or artifact_ref_identity_key(direct_bundle_ref)
            != artifact_ref_identity_key(bundle_refs[0])
        )
        complete_ref_set = (
            simulation_ref is not None and len(bundle_refs) == 1 and len(binding_refs) == 1
        )
        complete_inventory = (
            complete_ref_set
            and not invalid_output_ref
            and not direct_bundle_mismatch
            and not derived_scan_truncated
        )
        complete = getattr(result, "ok", None) is True and complete_inventory
        output_ref_count = int(simulation_ref is not None) + len(bundle_refs) + len(binding_refs)
        output_status: Literal["complete", "partial", "none"] = (
            "complete" if complete_inventory else "partial" if output_ref_count else "none"
        )
        result_ok = getattr(result, "ok", None)
        result_status: Literal["ok", "failed", "not_established"] = (
            "ok" if result_ok is True else "failed" if result_ok is False else "not_established"
        )
        self._diagnostics.append(
            _RuntimeGraphProducerEmission(
                emission_index=len(self._diagnostics),
                execute_result_status=result_status,
                output_ref_status=output_status,
                simulation_result_ref=simulation_ref,
                method_execution_bundle_refs=tuple(bundle_refs),
                method_metric_binding_set_refs=tuple(binding_refs),
            )
        )
        if derived_scan_truncated:
            self._inventory_truncated = True
        if complete and simulation_ref is not None and bundle_refs and binding_refs:
            selected_refs = (simulation_ref, bundle_refs[0], binding_refs[0])
            selected_identity = _graph_source_ref_tuple_identity(selected_refs)
            if not any(
                _graph_source_ref_tuple_identity(emitted_refs) == selected_identity
                for emitted_refs in self._emissions
            ):
                self._emissions.append(selected_refs)


def _graph_source_ref_tuple_identity(
    refs: tuple[ArtifactRef, ArtifactRef, ArtifactRef],
) -> tuple[tuple[str, str, str, str | None], ...]:
    """Return full artifact identities for one simulation/bundle/binding tuple."""
    return tuple(artifact_ref_identity_key(ref) for ref in refs)


def _selected_graph_source_refs_from_receipt(
    *,
    graph_output_refs: _ScientistGraphOutputRefs,
    receipt: _RuntimeGraphProducerReceipt | None,
    job_id: str,
    run_id: str,
    attempt: int,
    lease_owner: str | None,
) -> tuple[ArtifactRef, ArtifactRef, ArtifactRef] | None:
    """Accept only final-state refs that equal a scoped actual ExecuteResult emission."""
    if (
        type(receipt) is not _RuntimeGraphProducerReceipt
        or not receipt.is_runtime_minted()
        or receipt.job_id != job_id
        or receipt.run_id != run_id
        or receipt.attempt != attempt
        or receipt.inventory_truncated
        or not lease_owner
        or receipt.lease_owner != lease_owner
    ):
        return None
    if type(graph_output_refs) is not _ScientistGraphOutputRefs:
        return None
    refs = (
        graph_output_refs.simulation_result_ref,
        graph_output_refs.method_execution_bundle_ref,
        graph_output_refs.method_metric_binding_set_ref,
    )
    if any(not isinstance(ref, ArtifactRef) for ref in refs):
        return None
    selected_refs = cast(
        "tuple[ArtifactRef, ArtifactRef, ArtifactRef]",
        refs,
    )
    expected_kinds = (
        "foundry.simulation_result",
        "foundry.method_execution_bundle",
        "foundry.method_metric_binding_set",
    )
    if any(
        ref.kind != kind
        or ref.media_type != "application/json"
        or ref.manifest_profile_sha256 is None
        for ref, kind in zip(selected_refs, expected_kinds, strict=True)
    ):
        return None
    selected_identity = _graph_source_ref_tuple_identity(selected_refs)
    if not any(
        _graph_source_ref_tuple_identity(emitted_refs) == selected_identity
        for emitted_refs in receipt.emissions
    ):
        return None
    return selected_refs


def _scientist_graph_output_refs(state: Mapping[str, Any]) -> _ScientistGraphOutputRefs:
    """Keep only three full-profile producer refs from the mutable workflow result."""
    artifacts_index = state.get("artifacts_index")
    if not isinstance(artifacts_index, Mapping):
        return _ScientistGraphOutputRefs(None, None, None)
    selected: list[ArtifactRef | None] = []
    for key, expected_kind in (
        ("simulation_result_ref", "foundry.simulation_result"),
        ("method_execution_bundle_ref", "foundry.method_execution_bundle"),
        ("method_metric_binding_set_ref", "foundry.method_metric_binding_set"),
    ):
        try:
            ref = ArtifactRef.model_validate(artifacts_index[key])
        except KeyError, TypeError, ValueError:
            selected.append(None)
            continue
        if (
            ref.kind != expected_kind
            or ref.media_type != "application/json"
            or ref.manifest_profile_sha256 is None
        ):
            selected.append(None)
            continue
        selected.append(ref)
    return _ScientistGraphOutputRefs(
        simulation_result_ref=selected[0],
        method_execution_bundle_ref=selected[1],
        method_metric_binding_set_ref=selected[2],
    )


def _configured_core_read_owner(store: object) -> object:
    """Resolve only the known Core-to-IR writer adapter to its configured CAS owner.

    The exact repository adapter forwards bounded Core reads to ``store``. Its
    configured owner can be a ``GuardedDependencyProxy``; retain that owner so its
    existing guarded-operation policy remains active. Arbitrary wrappers and
    subclasses must implement their own bounded-reader surface.
    """
    from polisyos.core.artifacts.ir_adapter import CoreToIRArtifactStoreAdapter

    if type(store) is CoreToIRArtifactStoreAdapter:
        return store.store
    return store


def _require_bounded_store_protocol[BoundedStoreProtocolT](
    store: object,
    protocol: type[BoundedStoreProtocolT],
    *,
    limits: CoreJsonReadLimits,
    refusal_code: str,
    failure_stage: str,
) -> BoundedStoreProtocolT:
    """Narrow the configured CAS owner only at a bounded-read use boundary."""
    from polisyos.core.artifacts.canonical_profile import CoreJsonReadBoundsRefusalError
    from polisyos.core.artifacts.protocol import matches_runtime_protocol

    protocol_owner = _configured_core_read_owner(store)
    if matches_runtime_protocol(protocol_owner, protocol):
        return protocol_owner
    raise CoreJsonReadBoundsRefusalError(
        refusal_code,
        limits=limits,
        max_manifest_bytes=limits.max_manifest_bytes,
        observed_manifest_bytes=0,
        observed_manifest_selection_bytes=0,
        observed_manifest_verification_bytes=0,
        observed_bytes=0,
        observed_depth=0,
        observed_elements=0,
        source_usage_complete=True,
        failure_stage=failure_stage,
    )


@dataclass(frozen=True, slots=True)
class _RuntimeMethodExecutionAdmission:
    """Server-resolved request pins supplied to the selected worker slot."""

    store: _MethodExecutionArtifactStore
    requested_source_ref: ArtifactRef
    observational_run_intent_ref: ArtifactRef
    source_manifest_sha256: str
    lease_owner: str
    protocol: Literal["method_input_envelope_v1", "legacy_hte_json_v1"]
    method_fqn: str
    method_version: str
    method_abi_digest: str
    method_build_digest: str
    resource_policy: _ObservationalInputResourcePolicy
    owned_hte_request_context: _OwnedHTERequestContextV1 | None
    search_binding_tenant_id: str | None
    search_binding_cell_id: str | None
    search_binding_admission: SearchUncertaintyTaskAdmissionSnapshot | None
    effective_params: dict[str, Any]
    submitted_params: dict[str, Any]
    submitted_params_present: bool
    seed: int
    resource_policy_ref: ArtifactRef
    resource_policy_digest: str
    selection_digest: str
    source_access_revalidation_status: Literal["not_established"]
    requested_limitations: tuple[str, ...]
    source_governance: ArtifactGovernanceInfo
    source_tenant_context: ArtifactTenantContextInfo | None
    limits: CoreJsonReadLimits
    derived_tenant_context: ArtifactTenantContextInfo | None = None


@dataclass(frozen=True, slots=True)
class _RuntimeGraphMetricSource:
    """Bind a fixed metric task to producer refs returned by the current workflow call."""

    job_id: str
    run_id: str
    attempt: int
    lease_owner: str
    simulation_result_ref: ArtifactRef
    method_execution_bundle_ref: ArtifactRef
    method_metric_binding_set_ref: ArtifactRef


_RUNTIME_GRAPH_METRIC_SOURCE: ContextVar[_RuntimeGraphMetricSource | None] = ContextVar(
    "runtime_graph_metric_source", default=None
)


_EPOCH_VALIDITY_INTAKE_FAILURE_CODES = frozenset(
    {
        "verifier_not_configured",
        "ref_unresolved",
        "content_hash_mismatch",
        "signature_unverified",
        "authority_purpose_mismatch",
        "query_context_mismatch",
        "dependency_denominator_unresolved",
        "target_denominator_mismatch",
        "verifier_provenance_untrusted",
        "epoch_pending_verification_binding_mismatch",
        "epoch_completed_verification_binding_mismatch",
        "decision_validity_epoch_receipt_unresolved",
        "epoch_transition_signer_not_established",
        "epoch_transition_exact_evidence_unavailable",
        "epoch_transition_disposition_unresolved",
        "epoch_denominator_reconciliation_unavailable",
        "epoch_denominator_reconciliation_unresolved",
        "epoch_denominator_reconciliation_ambiguous",
        "epoch_denominator_reconciliation_admission_conflict",
        "epoch_denominator_membership_mismatch",
    }
)
_MONITOR_TRIGGER_BY_SOURCE_CLASS: dict[str, DecisionTriggerType] = {
    "incident": DecisionTriggerType.POST_DEPLOYMENT_REFUTATION,
    "appeal": DecisionTriggerType.EXPERT_REVIEW,
    "correction": DecisionTriggerType.DATA_INVALIDATION,
    "retraction": DecisionTriggerType.SOURCE_INVALIDATION,
    "legal_change": DecisionTriggerType.LAW_CHANGE,
    "discovered_bias": DecisionTriggerType.CONTEXT_PROFILE_DRIFT,
}


def _default_runtime_metrics() -> MetricsRegistry:
    return get_metrics()


def _default_runtime_tracer() -> PolicyOSTracer:
    return get_tracer()


def _clean_runtime_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


class _ControlEvaluationSafetyAuthorityResolver:
    """Fail-closed authority resolver; it appoints and verifies nothing."""

    def resolve(self, artifact_ref: EvalSafetyArtifactRef) -> EvalSafetyAuthorityResolution:
        return EvalSafetyAuthorityResolution(
            status="blocked",
            artifact_ref=artifact_ref,
            blocker_codes=("polisyos.eval_safety.authority_unresolved@1.0.0",),
            predicate_provenance=("not_established",),
            resolved_at=datetime.now(UTC),
        )


class _ControlEvaluationSafetyAppointmentResolver:
    """Fail-closed appointment resolver; institutional absence stays explicit."""

    def resolve(self, appointment_ref: EvalSafetyArtifactRef) -> EvalSafetyAppointmentResolution:
        return EvalSafetyAppointmentResolution(
            status="blocked",
            appointment_ref=appointment_ref,
            appointment=None,
            blocker_codes=("polisyos.eval_safety.verifier_unappointed@1.0.0",),
            predicate_provenance=("not_established",),
            verified_at=datetime.now(UTC),
        )


class _ControlEvaluationSafetyVerifierRegistry:
    """Empty open registry; unknown contract IDs fail closed without branching."""

    def resolve(self, evidence_contract_id: str) -> None:
        del evidence_contract_id
        return None


@dataclass(frozen=True, slots=True)
class _ControlEvaluationSafetyReplayPointers:
    """Only durable C01 refs retained between attempt and immediate replay."""

    intake_ref: ArtifactRef
    request_ref: ArtifactRef
    decision_ref: ArtifactRef
    certificate_ref: ArtifactRef
    revision_head_ref: ArtifactRef | None


class _ControlEvaluationSafetyCurrentStateResolver:
    """Reload C01 CAS and selected source material for the exact immediate context."""

    def __init__(
        self,
        *,
        persistence_service: EvaluationSafetyPersistenceService,
        authorities_source: EvaluationSafetyAuthoritiesSource | None,
        authority_resolver: EvalSafetyAuthorityResolver,
        appointment_resolver: EvalSafetyVerifierAppointmentResolver,
        verifier_registry: EvalSafetyVerifierRegistry,
    ) -> None:
        self._persistence_service = persistence_service
        self._authorities_source = authorities_source
        self._authority_resolver = authority_resolver
        self._appointment_resolver = appointment_resolver
        self._verifier_registry = verifier_registry
        self._material_by_context: dict[
            tuple[str, str, str | None],
            EvaluationSafetyReplayMaterial | _ControlEvaluationSafetyReplayPointers,
        ] = {}

    @staticmethod
    def _key(context: EvaluationExecutionContext) -> tuple[str, str, str | None]:
        certificate_id = (
            context.eval_safety_certificate_ref.artifact_id
            if context.eval_safety_certificate_ref is not None
            else None
        )
        return (
            str(evaluation_execution_context_hash(context)),
            context.intake_ref.artifact_id,
            certificate_id,
        )

    def register(
        self,
        *,
        context: EvaluationExecutionContext,
        material: EvaluationSafetyReplayMaterial,
    ) -> None:
        if (
            material.intake_ref != context.intake_ref
            or material.certificate_ref != context.eval_safety_certificate_ref
        ):
            raise ValueError("evaluation_safety_current_state_binding_mismatch")
        if (
            self._authorities_source is not None
            and material.request_ref is not None
            and material.certificate_ref is not None
        ):
            revision_head = (
                material.revision_nodes[-1].revision_ref if material.revision_nodes else None
            )
            entry: EvaluationSafetyReplayMaterial | _ControlEvaluationSafetyReplayPointers = (
                _ControlEvaluationSafetyReplayPointers(
                    intake_ref=material.intake_ref,
                    request_ref=material.request_ref,
                    decision_ref=material.decision_ref,
                    certificate_ref=material.certificate_ref,
                    revision_head_ref=revision_head,
                )
            )
        else:
            entry = material
        self._material_by_context[self._key(context)] = entry

    def resolve(self, context: EvaluationExecutionContext) -> EvaluationSafetyReplayMaterial | None:
        entry = self._material_by_context.get(self._key(context))
        if isinstance(entry, EvaluationSafetyReplayMaterial):
            expected_head = entry.revision_nodes[-1].revision_ref if entry.revision_nodes else None
            if expected_head != context.eval_safety_revision_head_ref:
                return None
            return entry
        source = self._authorities_source
        if source is None or entry is None:
            return None
        if (
            entry.intake_ref != context.intake_ref
            or entry.certificate_ref != context.eval_safety_certificate_ref
            or entry.revision_head_ref != context.eval_safety_revision_head_ref
        ):
            return None
        persistence = self._persistence_service
        try:
            certificate = persistence._read_model(
                entry.certificate_ref,
                key="certificate",
                model_type=EvalSafetyCertificate,
            )
            intake = persistence._read_model(
                entry.intake_ref,
                key="intake",
                model_type=EvaluationAttemptIntake,
            )
            request = persistence._read_model(
                entry.request_ref,
                key="request",
                model_type=EvaluationAttemptRequest,
            )
            decision = persistence._read_model(
                entry.decision_ref,
                key="decision",
                model_type=EvaluationSafetyDecisionEvent,
            )
            if (
                certificate.request_ref != entry.request_ref
                or certificate.decision_ref != entry.decision_ref
                or certificate.domain_pack_ref != request.domain_pack_ref
                or request.intake_ref != entry.intake_ref
                or request.domain_pack_ref != intake.domain_pack_ref
            ):
                raise ValueError("evaluation_safety_current_state_binding_mismatch")
            revision_nodes = persistence._complete_revision_nodes(certificate)
            current_head = revision_nodes[-1].revision_ref if revision_nodes else None
            if current_head != context.eval_safety_revision_head_ref:
                return None
            authorities = source.resolve_for_replay(
                artifact_store=persistence._artifact_store,
                intake_ref=entry.intake_ref,
                intake=intake,
                request_ref=entry.request_ref,
                request=request,
            )
            authorities = _bind_evaluation_safety_authorities_source_result(
                authorities=authorities,
                intake=intake,
                authority_resolver=self._authority_resolver,
                appointment_resolver=self._appointment_resolver,
                verifier_registry=self._verifier_registry,
            )
            return EvaluationSafetyReplayMaterial(
                intake_ref=entry.intake_ref,
                request_ref=entry.request_ref,
                mode_basis_ref=authorities.mode_basis_ref,
                mode_basis=authorities.mode_basis,
                pack_ref=authorities.pack_ref,
                pack=authorities.pack,
                facet_registry=authorities.facet_registry,
                facet_denominator=authorities.facet_denominator,
                authority_resolver=self._authority_resolver,
                appointment_resolver=self._appointment_resolver,
                verifier_registry=self._verifier_registry,
                evidence=authorities.evidence,
                classification=authorities.classification,
                decision_ref=entry.decision_ref,
                certificate_ref=entry.certificate_ref,
                revision_nodes=revision_nodes,
                decision_evaluated_at=decision.safety.evaluated_at,
                revalidated_at=datetime.now(UTC),
            )
        except AuthorityReconciliationError:
            raise
        except (OSError, TypeError, ValueError) as exc:
            raise AuthorityReconciliationError(
                "evaluation_safety_authority_source_replay_not_established",
                "The selected C01 source could not be freshly reloaded for replay.",
            ) from exc


@dataclass(frozen=True, slots=True)
class PublishedSignatureCustodyLifecyclePublication:
    """Narrow internal publication result for advisory signature-custody maintenance.

    This deliberately does not reuse the HTTP monitor response because custody
    staleness is not an epoch perturbation and therefore has no epoch-advisory
    receipt to expose.
    """

    event_id: str
    dedupe_key: str
    affected_packets: list[str]
    affected_statuses: dict[str, int]
    monitor_event_ref: ArtifactRef
    lifecycle_bridge_result_ref: ArtifactRef


if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager

    from polisyos.core import contracts as core_contracts
    from polisyos.core.artifacts.canonical_profile import (
        CoreJsonArtifactBoundedRead,
        CoreJsonManifestBoundedRead,
        CoreJsonReadLimits,
    )
    from polisyos.core.artifacts.protocol import (
        AsyncArtifactStore,
        CoreJSONArtifactBoundedManifestReceiptReader,
        RootedArtifactStore,
    )
    from polisyos.core.contracts import ProtectedPromotionPurpose
    from polisyos.core.contracts.foundry import (
        CompileRequest,
        CompileResult,
        ExecuteRequest,
        ExecuteResult,
    )
    from polisyos.core.contracts.owned_attempt_anchor import (
        OwnedAttemptAnchorAssociation,
        OwnedAttemptAnchorDispatchContext,
        OwnedAttemptAnchorRef,
        OwnedAttemptAnchorRefusalAssociation,
    )
    from polisyos.core.contracts.owned_attempt_anchor import (
        OwnedAttemptAnchorProjectionAssociation as _OwnedAttemptAnchorProjectionAssociation,
    )
    from polisyos.core.contracts.owned_attempt_anchor import (
        OwnedHTERequestContextV1 as _OwnedHTERequestContextV1,
    )
    from polisyos.core.contracts.runtime import (
        CompletedExAnteCandidateRanking,
        CompletedExAnteComparisonRequest,
        MethodExecutionProducerDiagnostic,
        MethodExecutionSelection,
        MethodMetricCandidateScore,
        SearchUncertaintyTaskAdmissionSnapshot,
    )
    from polisyos.core.contracts.runtime import (
        ContentAdmittedObservationalRunIntent as _ContentAdmittedObservationalRunIntent,
    )
    from polisyos.core.contracts.runtime import (
        DirectMethodExecutionRunProjection as _DirectMethodExecutionRunProjection,
    )
    from polisyos.core.contracts.runtime import (
        DirectMethodExecutionSelection as _DirectMethodExecutionSelection,
    )
    from polisyos.core.contracts.runtime import (
        GraphMethodExecutionSelection as _GraphMethodExecutionSelection,
    )
    from polisyos.core.contracts.runtime import (
        ObservationalInputResourcePolicy as _ObservationalInputResourcePolicy,
    )
    from polisyos.core.contracts.runtime import (
        ObservationalRunIntent as _ObservationalRunIntent,
    )
    from polisyos.core.llm import LLMProducerIntent, LLMProducerSettlement, LLMSettledResponse
    from polisyos.core.observability import MetricsRegistry, PolicyOSTracer
    from polisyos.fabric import FastLaneResolutionPolicy, PrivateSourceService
    from polisyos.fabric.connectors.profiles.registry import SourceProfileRegistry
    from polisyos.fabric.connectors.registry import ConnectorRegistry
    from polisyos.fabric.retrieval import RetrievalProviders, RetrievalService
    from polisyos.foundry.data_plane import (
        HTEInputPreparationRefusal,
        PreparedHTEObservationalInput,
    )
    from polisyos.foundry.methods import MethodSignature
    from polisyos.ir.observation import (
        ContractCompatibilityTarget as _ContractCompatibilityTarget,
    )
    from polisyos.pdc import ArtifactRef as EvalSafetyArtifactRef
    from polisyos.runtime.http.services.acquisition_action_service import (
        AcquisitionActionService,
        CandidateExperimentRouteMutationRequest,
    )
    from polisyos.runtime.http.services.acquisition_surface_execution import (
        WorldBankWDIAcquisitionExecutionPort,
    )
    from polisyos.runtime.http.services.adapters.core_run import (
        TerminalCoreRunSource,
        _TerminalReadBudget,
    )
    from polisyos.runtime.http.services.control.generation_cycle import (
        CompiledRecursiveGenerationCycleRun,
        N4CandidateProposalExecution,
        N4CandidateScenarioProposalOnlyExecution,
        NormativeEvidenceSubmissionRequest,
        NormativeEvidenceSubmissionResponse,
        NormativeRunDisposition,
        NormativeRunEvidenceRefs,
        RecursiveBudgetResolution,
        _NLCandidateN5PauseCallback,
        _NLCandidateN5Resume,
    )
    from polisyos.runtime.http.services.control.local_paid_methodjob import (
        LocalPaidMethodJobProfile,
    )
    from polisyos.runtime.http.services.control.nl_pipeline import (
        _DesignProblemGatewayClient,
    )
    from polisyos.runtime.http.services.control.owned_attempt_anchor import (
        _OwnedAttemptAnchorArtifactStore,
    )
    from polisyos.runtime.http.services.control_job_support_status import (
        ControlJobSupportStatusResponse,
    )
    from polisyos.runtime.http.services.control_plane_store import AcquisitionEvaluationFrontierCAS
    from polisyos.runtime.http.services.organization_authority import OrganizationAuthorityLedger
    from polisyos.runtime.http.services.source_retirement import SourceRetirementService
    from polisyos.runtime.quality.acquisition_evaluation import (
        CandidateEvaluationTerminalHistory,
        CandidateExperimentTerminalHistory,
    )
    from polisyos.runtime.quality.acquisition_evaluation_history import (
        _CandidateExperimentHistoryPrefix,
    )
    from polisyos.runtime.quality.acquisition_planner import N7DerivationBundle
    from polisyos.runtime.quality.acquisition_route_loop import (
        NativeDerivationLeafProviderSelection,
        VerifiedAcquisitionRouteClosure,
    )
    from polisyos.runtime.quality.acquisition_unpriced_candidate_policy import (
        CandidateUnpricedAcquisitionPolicy,
    )
    from polisyos.runtime.quality.acquisition_world_growth import (
        AcquisitionCandidateSourceRoute,
        AcquisitionWorldGrowthBridge,
        AcquisitionWorldGrowthConfig,
        NativeDerivationPlanningSelection,
        NativeDerivationPortSelection,
    )
    from polisyos.runtime.quality.candidate_acquisition_action import (
        CandidateAcquisitionActionReceipt,
        _VerifiedCurrentCandidateExperimentReentryAction,
    )
    from polisyos.runtime.quality.candidate_experiment_reuse import (
        CandidateExperimentReuseActionSelection,
    )
    from polisyos.runtime.quality.cycle_substrate import (
        VerifiedNLJobBudgetScope,
        VerifiedNLJobScope,
    )
    from polisyos.runtime.quality.data_forge_binding import (
        MeasurementRootExecutionBinding,
    )
    from polisyos.runtime.quality.design_generation import (
        GenerationUnderAResult,
        _N4FirstDraftAdvisory,
    )
    from polisyos.runtime.quality.design_problem import DesignProblem
    from polisyos.runtime.quality.epoch_certificate_issuance import (
        DecisionPacketEpochIssuanceOwner,
    )
    from polisyos.runtime.quality.generic_simulation_admission import (
        GenericCycleSimulationAdmissionOwner,
        GenericCycleSimulationContextHandoffV1,
    )
    from polisyos.runtime.quality.native_settled_draft import NativeSettledDraftRecovery
    from polisyos.runtime.quality.promotion_permit import RuntimeProtectedPromotion
    from polisyos.runtime.quality.recursive_generation_cycle import (
        ExecutionIntent,
        RecursiveCycleBudget,
        RecursiveGenerationCyclePartialRunV4,
        RecursiveLeafContextOwner,
    )
    from polisyos.runtime.quality.substrate_registry import CatalogServingSourcePaths
    from polisyos.scientist import BlueprintHTEProfile, BudgetState
    from polisyos.scientist.compute import MethodMetricSourceReadBudget as _ProjectionReadBudget
    from polisyos.scientist.compute.runner import (
        MethodExecutionAdmission,
        MethodExecutionWork,
        _MethodExecutionArtifactStore,
    )
    from polisyos.scientist.governance.continuous import (
        PublicSignaturePopulationProvider,
        PublishedSignatureCustodyResult,
    )
    from polisyos.scientist.methods.search.uncertainty import (
        SearchHTESourceProjectionBasis,
        SearchHTESourceProjectionJoin,
        SearchOwnedAttemptAssociation,
        SearchUncertaintyHTERequestProjection,
        SearchUncertaintyOwnerTaskContext,
        SearchUncertaintyStore,
        SearchUncertaintyTaskBindingResolution,
    )
    from polisyos.scientist.nodes.builtins.decide.policy_runtime_method_metrics import (
        MethodMetricProjectionWorkLike,
        _MethodMetricProjectionArtifactStore,
    )
    from polisyos.scientist.orchestration.engine import (
        BudgetLedger,
        BudgetLedgerProducerRunBinding,
        BudgetLedgerReentryBudgetScope,
        NodeRegistry,
    )
    from polisyos.scientist.orchestration.engine.context import (
        FoundryPort as _FoundryPortProtocol,
    )
    from polisyos.scientist.orchestration.llm.prompt_cache import (
        CacheReuseAuthorizer,
        PromptCacheProtocol,
    )

    from ...step_up import StepUpReplayStore
    from ..control_registry_providers import ControlRegistryProviders
    from ..scenario_heads import ScenarioHeadStore
    from .capability_discovery import CapabilityDiscoveryService
    from .registered_sql_graph_input import RegisteredSQLGraphInput

    class _HumanDecisionSignedArtifactStore(Protocol):
        def get_manifest_bytes(
            self,
            artifact_id: artifacts.ArtifactID | artifacts.ArtifactRef | str,
        ) -> bytes: ...

        def get_signature(
            self, artifact_id: artifacts.ArtifactID | str
        ) -> artifacts.DetachedSignature | None: ...

        def sign_artifact(
            self,
            artifact_id: artifacts.ArtifactID,
            signer: artifacts.Ed25519Signer,
            *,
            signer_identity: str | None = None,
        ) -> artifacts.DetachedSignature: ...

        def verify_signature(
            self,
            artifact_id: artifacts.ArtifactID | artifacts.ArtifactRef | str,
            verifier: artifacts.Ed25519Verifier,
            *,
            strict_identity: bool | None = None,
        ) -> artifacts.SignatureVerificationResult: ...

    class _CycleSubstrateContextAdmissionOwner(Protocol):
        def admit_context(
            self,
            *,
            problem: DesignProblem,
            job_id: str,
            run_id: str,
            tenant_id: str,
            cell_id: str,
            target_world_scope_profile_id: str | None = None,
        ) -> object | None: ...


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VerifiedAcquisitionActionPhase:
    """One CAS-bound receipt and its exact durable producer event."""

    receipt_ref: str
    receipt: (
        AcquisitionRoutePhaseReceipt
        | AcquisitionCandidateExperimentPhaseReceipt
        | AcquisitionCandidateExperimentTerminalReceipt
        | AcquisitionRouteLoopReceipt
        | AcquisitionRouteLoopReceiptV2
    )
    durable_event_id: str
    event: DiagnosticEvent


@dataclass(frozen=True)
class OriginalRunBudgetScopeEvidence:
    """Owner-replayed original NL budget scope, not an execution permit."""

    tenant_id: str
    cell_id: str
    run_id: str
    source_job_id: str
    source_payload_ref: str
    run_budget_usd: Decimal | None
    scope_explicit: bool
    run_budget_scope: (
        Literal["hard_total_usd", "metered_paid_producers_and_bounded_candidate"] | None
    )
    request_snapshot_schema: str | None
    request_content_hash: str | None
    candidate_acquisition_intent_present: bool = False
    candidate_acquisition_intent: Literal["bounded_experiment_voi_unknown"] | None = None
    memory_use_intent: Literal["advisory_run_memory.v1"] | None = None


@dataclass(frozen=True)
class VerifiedAcquisitionActionOutcome:
    """Snapshot a latest action head and its complete verified phase chain."""

    head: AcquisitionActionHeadRecord
    latest_receipt: (
        AcquisitionRoutePhaseReceipt
        | AcquisitionCandidateExperimentPhaseReceipt
        | AcquisitionCandidateExperimentTerminalReceipt
        | AcquisitionRouteLoopReceipt
        | AcquisitionRouteLoopReceiptV2
    )
    executing_phase_ref: str | None
    executing_phase: (
        AcquisitionRoutePhaseReceipt | AcquisitionCandidateExperimentPhaseReceipt | None
    )
    selection_phase_ref: str | None
    selection_phase: (
        AcquisitionRoutePhaseReceipt | AcquisitionCandidateExperimentPhaseReceipt | None
    )
    phase_chain: tuple[VerifiedAcquisitionActionPhase, ...]
    candidate_terminal_history: CandidateEvaluationTerminalHistory | None = None
    candidate_experiment_terminal_history: CandidateExperimentTerminalHistory | None = None


@dataclass(slots=True)
class _CandidateExperimentActionOutcomeRead:
    """Hold read facts only; the owner replaces them after the closing fresh sweep.

    This private carrier is never accepted as a source proof or effect permit.
    A caller may consume its final value only after the read operation closes.
    """

    outcomes: tuple[VerifiedAcquisitionActionOutcome, ...]


@dataclass(frozen=True, slots=True)
class _HistoricalCandidateExperimentTerminalSelection:
    head: AcquisitionActionHeadRecord
    terminal_ref: ArtifactRef


@dataclass(frozen=True, slots=True)
class HistoricalCandidateExperimentActionHistory:
    """Recorded selected history, explicitly unavailable as current permission."""

    terminal_ref: ArtifactRef
    policy_ref: ArtifactRef
    policy: CandidateUnpricedAcquisitionPolicy
    outcomes: tuple[VerifiedAcquisitionActionOutcome, ...]
    purpose: Literal["historical_terminal_evidence_only"] = "historical_terminal_evidence_only"
    current_authority: Literal["not_revalidated"] = "not_revalidated"
    current_lease: Literal["not_revalidated"] = "not_revalidated"
    limitations: tuple[str, ...] = (
        "historical_policy_does_not_admit_current_use",
        "current_policy_selection_not_revalidated",
        "recorded_expiry_not_renewed",
    )


def _require_action_phase_receipt(
    receipt: AcquisitionRoutePhaseReceipt
    | AcquisitionCandidateExperimentPhaseReceipt
    | AcquisitionRouteLoopReceipt
    | AcquisitionRouteLoopReceiptV2,
) -> AcquisitionRoutePhaseReceipt | AcquisitionCandidateExperimentPhaseReceipt:
    """Refuse any durable replay whose receipt is not a phase record."""
    if not isinstance(
        receipt, (AcquisitionRoutePhaseReceipt, AcquisitionCandidateExperimentPhaseReceipt)
    ):
        raise ValueError("acquisition_action_phase_replay_conflict")
    return receipt


def _require_action_selection_phase_receipt(
    receipt: AcquisitionRoutePhaseReceipt
    | AcquisitionCandidateExperimentPhaseReceipt
    | AcquisitionRouteLoopReceipt
    | AcquisitionRouteLoopReceiptV2,
) -> AcquisitionRoutePhaseReceipt | AcquisitionCandidateExperimentPhaseReceipt:
    """Refuse a durable replay unless it resolved to the expected phase type."""
    if not isinstance(
        receipt, (AcquisitionRoutePhaseReceipt, AcquisitionCandidateExperimentPhaseReceipt)
    ):
        raise ValueError("acquisition_action_selection_replay_conflict")
    return receipt


class _AcquisitionRouteLoopArtifactStore(ArtifactStore, CoreJSONArtifactProfileReader, Protocol):
    """Exact configured CAS capabilities used by the acquisition receipt owner."""

    def put_json(
        self,
        obj: object,
        opts: ArtifactWriteOptions,
        canon_spec: CanonSpec | None = None,
        *,
        return_selected_profile: bool = False,
    ) -> ArtifactRef: ...


def _acquisition_route_event_id(
    receipt: object, event_suffix: str, *, scoped_ordinary: bool = False
) -> str:
    """Name an acquisition event in its legacy, Native, or scoped ordinary namespace."""
    native = (
        type(receipt) in {AcquisitionRoutePhaseReceipt, AcquisitionRouteLoopReceipt}
        and receipt.owner_declared_profile_ref is not None
    )
    if not native and not scoped_ordinary:
        return f"evt_acquisition_{receipt.action_generation}_{event_suffix}"
    identity = (
        receipt.tenant_id,
        receipt.cell_id,
        receipt.run_id,
        receipt.source_job_id,
        receipt.route_id,
        receipt.job_id,
    )
    if native:
        digest = hashlib.sha256("\0".join(identity).encode()).hexdigest()[:24]
        namespace = f"native_{digest}"
    else:
        digest = hashlib.sha256(to_canonical_bytes(identity)).hexdigest()
        namespace = f"ordinary_{digest}"
    return f"evt_acquisition_{receipt.action_generation}_{namespace}_{event_suffix}"


def _scoped_ordinary_acquisition_event_suffix(receipt: object) -> str | None:
    """Select event kinds whose existing suffix carries no action identity."""
    if (
        type(receipt) is AcquisitionRoutePhaseReceipt
        and receipt.receipt_phase != "outcome_selected"
    ):
        return receipt.receipt_phase
    if type(receipt) is AcquisitionRouteLoopReceipt:
        return "loop_terminal"
    return None


def _uses_scoped_ordinary_acquisition_events(root: VerifiedAcquisitionActionPhase) -> bool:
    """Recover the namespace from the verified requested event of this action."""
    requested = root.receipt
    event_id = root.durable_event_id
    if (
        type(requested) is not AcquisitionRoutePhaseReceipt
        or not event_id.startswith("evt_acquisition_")
        or "_ordinary_" not in event_id
    ):
        return False
    if (
        requested.owner_declared_profile_ref is not None
        or requested.receipt_phase != "requested"
        or event_id != _acquisition_route_event_id(requested, "requested", scoped_ordinary=True)
    ):
        raise ValueError("ordinary_acquisition_requested_event_scope_mismatch")
    return True


def _native_acquisition_receipt_selected_inputs(
    receipt: object,
) -> list[artifacts.InputRef]:
    """Return exact selected native waiting lineage, preserving old receipt bytes."""
    if type(receipt) not in {AcquisitionRoutePhaseReceipt, AcquisitionRouteLoopReceipt}:
        return []
    refs: list[artifacts.InputRef] = []
    if receipt.owner_declared_profile_ref is not None:
        refs.append(
            input_ref_from_artifact_ref(
                receipt.owner_declared_profile_ref, role="native_leaf_cost_profile"
            )
        )
    if (
        type(receipt) is AcquisitionRouteLoopReceipt
        and receipt.native_input_collection_ref is not None
    ):
        refs.append(
            input_ref_from_artifact_ref(
                receipt.native_input_collection_ref, role="native_input_collection"
            )
        )
    if receipt.native_leaf_provider_selection is not None:
        refs.append(
            input_ref_from_artifact_ref(
                receipt.native_leaf_provider_selection.supplier_ref, role="native_leaf_supplier"
            )
        )
    if (
        type(receipt) is AcquisitionRoutePhaseReceipt
        and receipt.prior_paid_input_admission is not None
    ):
        refs.extend(
            input_ref_from_artifact_ref(ref, role=role)
            for role, ref in receipt.prior_paid_input_admission.lineage_inputs()
        )
    return refs


def _acquisition_route_receipt_selected_inputs(receipt: object) -> list[artifacts.InputRef]:
    """Bind profile-selected terminal proof without changing legacy Native classification."""
    if (
        type(receipt) is AcquisitionCandidateExperimentTerminalReceipt
        and receipt.quota_interruption_witness_ref is not None
    ):
        return [
            input_ref_from_artifact_ref(
                receipt.quota_interruption_witness_ref, role="candidate_experiment_quota_witness"
            )
        ]
    return _native_acquisition_receipt_selected_inputs(receipt)


def _replay_native_acquisition_receipt_profile(
    *,
    artifact_store: ArtifactStore,
    event_log: RuntimeDiagnosticEventLog,
    receipt: object,
    control_store: ControlPlaneStore | None = None,
) -> None:
    """Reconcile native receipt identity without manufacturing current authority."""
    if type(receipt) not in {AcquisitionRoutePhaseReceipt, AcquisitionRouteLoopReceipt}:
        return
    profile_ref = receipt.owner_declared_profile_ref
    if profile_ref is None:
        return
    from polisyos.runtime.quality.acquisition_planner import (
        load_native_derivation_leaf_cost_profile,
        produce_acquisition_cost_basis_record,
    )

    profile = load_native_derivation_leaf_cost_profile(artifact_store, profile_ref)
    scope = profile.scope
    provider = receipt.native_leaf_provider_selection
    if (
        provider is None
        or provider.source_node_id != scope.source_node_id
        or artifacts.artifact_ref_identity_key(provider.supplier_ref)
        != artifacts.artifact_ref_identity_key(scope.selected_supplier_ref)
    ):
        raise ValueError("native_leaf_action_provider_scope_mismatch")
    if (scope.tenant_id, scope.cell_id, scope.run_id, scope.source_job_id) != (
        receipt.tenant_id,
        receipt.cell_id,
        receipt.run_id,
        receipt.source_job_id,
    ):
        raise ValueError("native_leaf_action_profile_scope_mismatch")
    cost = produce_acquisition_cost_basis_record(
        missing_distribution=scope.missing_distribution,
        strategy=scope.strategy,
        owner_declared_profile_ref=profile_ref,
        store=artifact_store,
        expected_scope=scope,
        now=profile.effective_at,
    )
    if cost is None or cost.record_content_hash != receipt.cost_basis_hash:
        raise ValueError("native_leaf_action_profile_cost_mismatch")
    paid = (
        receipt.prior_paid_input_admission
        if type(receipt) is AcquisitionRoutePhaseReceipt
        else None
    )
    if paid is not None:
        from polisyos.runtime.quality.acquisition_world_growth import (
            verify_native_paid_input_admission_selection,
        )

        if control_store is None:
            raise ValueError("native_paid_input_admission_history_owner_missing")
        verify_native_paid_input_admission_selection(
            artifact_store,
            event_log,
            control_store=control_store,
            selection=paid,
            scope=scope,
            provider=provider,
            route_id=receipt.route_id,
            compiled_ref=receipt.compiled_ref,
            planner_report_hash=receipt.planner_report_hash,
            cost_basis_hash=receipt.cost_basis_hash,
        )
    if (
        type(receipt) is AcquisitionRoutePhaseReceipt
        and receipt.receipt_phase in {"requested", "executing"}
        and paid is None
        and not profile.effective_at <= receipt.generated_at < profile.expires_at
    ):
        raise ValueError("native_leaf_action_profile_not_effective_at_admission")
    if (
        type(receipt) is AcquisitionRouteLoopReceipt
        and receipt.terminal_outcome == "inputs_pending"
    ):
        from polisyos.runtime.quality.acquisition_world_growth import (
            replay_native_derivation_action_inputs,
        )

        replay_native_derivation_action_inputs(
            artifact_store, event_log=event_log, control_store=control_store, receipt=receipt
        )


def _acquisition_route_receipt_inputs(
    receipt: AcquisitionRoutePhaseReceipt
    | AcquisitionCandidateExperimentPhaseReceipt
    | AcquisitionCandidateExperimentTerminalReceipt
    | AcquisitionRouteLoopReceipt
    | AcquisitionRouteLoopReceiptV2,
) -> tuple[str, ...]:
    """Derive complete event lineage for the actual typed receipt family."""
    refs = set(receipt.owner_receipt_refs)
    refs.update(
        str(item.artifact_id) for item in _acquisition_route_receipt_selected_inputs(receipt)
    )
    if receipt.predecessor_receipt_ref is not None:
        refs.add(receipt.predecessor_receipt_ref)
    if isinstance(receipt, AcquisitionCandidateExperimentPhaseReceipt):
        from polisyos.runtime.quality.acquisition_evaluation import _typed_record_input_refs

        refs.update(
            str(ref.artifact_id) for _, ref in _typed_record_input_refs(receipt.policy_scope)
        )
    if type(receipt) in {
        AcquisitionCandidateExperimentTerminalReceipt,
        AcquisitionCandidateExperimentTerminalReceiptV2,
    }:
        from polisyos.runtime.quality.acquisition_evaluation import _typed_record_input_refs

        refs.update(
            str(ref.artifact_id) for _, ref in _typed_record_input_refs(receipt.policy_scope)
        )
        refs.update(
            {
                str(receipt.policy_ref.artifact_id),
                str(receipt.authority_decision_ref.artifact_id),
                receipt.source_payload_ref,
                receipt.capability_manifest_ref,
                str(receipt.candidate_action_ref.artifact_id),
            }
        )
        if type(receipt) is AcquisitionCandidateExperimentTerminalReceiptV2:
            refs.add(str(receipt.reuse_occurrence_ref.artifact_id))
        for ref in (
            receipt.candidate_reentry_ref,
            receipt.evaluation_decision_ref,
            receipt.selected_basis_ref,
            receipt.selected_evaluation_witness_ref,
            receipt.current_continuation_ref,
            receipt.blocker_ref,
        ):
            if ref is not None:
                refs.add(str(ref.artifact_id))
        refs.update(
            {
                str(receipt.policy_ref.artifact_id),
                str(receipt.authority_decision_ref.artifact_id),
                receipt.source_payload_ref,
                receipt.capability_manifest_ref,
            }
        )
    if (
        isinstance(receipt, AcquisitionRouteLoopReceipt)
        and receipt.terminal_outcome == "candidate_reentry_completed"
    ):
        if receipt.candidate_action_ref is not None:
            refs.add(str(receipt.candidate_action_ref.artifact_id))
        if receipt.reentry_receipt_ref is not None:
            refs.add(receipt.reentry_receipt_ref)
    if isinstance(receipt, (AcquisitionRouteLoopReceiptV2, AcquisitionCandidateRouteLoopReceipt)):
        from polisyos.runtime.quality.acquisition_evaluation import _typed_record_input_refs

        refs.update(str(ref.artifact_id) for _, ref in _typed_record_input_refs(receipt))
        if receipt.reentry_receipt_ref is not None:
            refs.add(receipt.reentry_receipt_ref)
    return tuple(sorted(refs))


def _read_verified_acquisition_action_phase(
    *,
    artifact_store: artifacts.VerifiableArtifactReader,
    event_log: RuntimeDiagnosticEventLog,
    receipt_ref: str,
    selected_ref: ArtifactRef | None = None,
    control_store: ControlPlaneStore | None = None,
    prepared_event: _PreparedDiagnosticEvent | None = None,
) -> VerifiedAcquisitionActionPhase:
    """Read exact receipt bytes and verify their complete producer-event binding.

    This is the sink's historical read proof, separated from its writer and
    control-job capabilities. It grants no current head, lease or permission.
    """
    if (
        not receipt_ref.startswith("sha256:")
        or len(receipt_ref) != 71
        or any(character not in "0123456789abcdef" for character in receipt_ref[7:])
    ):
        raise ValueError("acquisition_action_head_receipt_ref_invalid")
    artifact_id = artifacts.ArtifactID.model_validate(receipt_ref)
    if selected_ref is not None and (
        selected_ref.artifact_id != artifact_id
        or selected_ref.kind
        not in {
            "runtime_quality.acquisition_route_loop_receipt",
            "runtime_quality.acquisition_route_phase_receipt",
            "runtime_quality.acquisition_candidate_experiment_phase_receipt",
        }
        or selected_ref.media_type != "application/json"
        or selected_ref.manifest_profile_sha256 is None
        or set(type(selected_ref).model_fields) - set(ArtifactRef.model_fields)
    ):
        raise ValueError("acquisition_action_receipt_profile_invalid")
    selector = selected_ref if selected_ref is not None else artifact_id
    snapshot = (
        _read_guarded_selected_core_json_snapshot(artifact_store, selected_ref)
        if selected_ref is not None
        else None
    )
    payload = (
        artifact_store.get_bytes(selector) if snapshot is None else snapshot[0].raw_payload_bytes
    )
    if "sha256:" + hashlib.sha256(payload).hexdigest() != receipt_ref:
        raise ValueError("acquisition_action_head_receipt_hash_mismatch")
    manifest = (
        read_core_manifest_profile(artifact_store, selector)[0] if snapshot is None else snapshot[1]
    )
    if selected_ref is not None and artifacts.artifact_ref_identity_key(
        artifact_ref_for_manifest(manifest)
    ) != artifacts.artifact_ref_identity_key(selected_ref):
        raise ValueError("acquisition_candidate_terminal_profile_mismatch")
    if manifest.kind == "runtime_quality.acquisition_route_loop_receipt":
        version = manifest.artifact_schema.version if manifest.artifact_schema else None
        schema = manifest.artifact_schema
        if (
            schema is not None
            and schema.name == "polisyos.runtime.AcquisitionCandidateExperimentTerminalReceipt"
        ):
            if version == "1.0":
                receipt_type = AcquisitionCandidateExperimentTerminalReceipt
            elif version == "2.0":
                receipt_type = AcquisitionCandidateExperimentTerminalReceiptV2
            else:
                raise ValueError("acquisition_action_head_receipt_schema_or_scope_invalid")
            schema_name = "polisyos.runtime.AcquisitionCandidateExperimentTerminalReceipt"
        else:
            receipt_type = {
                "2.0": AcquisitionRouteLoopReceiptV2,
                "3.0": AcquisitionCandidateRouteLoopReceipt,
            }.get(version, AcquisitionRouteLoopReceipt)
            schema_name = "polisyos.runtime.AcquisitionRouteLoopReceipt"
    elif manifest.kind == "runtime_quality.acquisition_route_phase_receipt":
        receipt_type = AcquisitionRoutePhaseReceipt
        schema_name = "polisyos.runtime.AcquisitionRoutePhaseReceipt"
    elif manifest.kind == "runtime_quality.acquisition_candidate_experiment_phase_receipt":
        receipt_type = AcquisitionCandidateExperimentPhaseReceipt
        schema_name = "polisyos.runtime.AcquisitionCandidateExperimentPhaseReceipt"
    else:
        raise ValueError("acquisition_action_head_receipt_kind_invalid")
    profile_read = (
        read_core_json_artifact(
            artifact_store,
            artifact_ref_for_manifest(manifest),
            raw_payload_bytes=payload,
        )
        if snapshot is None
        else snapshot[0]
    )
    receipt = receipt_type.model_validate(profile_read.value)
    schema = manifest.artifact_schema
    tenant = manifest.tenant_context
    closure = manifest.same_input_closure
    producer = manifest.producer
    if (
        schema is None
        or schema.name != schema_name
        or schema.version != receipt.schema_version.rsplit("@", 1)[-1]
        or manifest.media_type != "application/json"
        or producer is None
        or producer.component != "polisyos.runtime.acquisition_route_loop"
        or producer.version != "2026.08.28+ds15-c02"
        or tenant is None
        or tenant.tenant_id != receipt.tenant_id
        or tenant.cell_id != receipt.cell_id
        or closure is None
        or closure.closure_id != f"acquisition-route:{receipt.receipt_id}"
        or closure.status != "closed"
        or closure.run_id != receipt.run_id
        or closure.job_id != receipt.job_id
        or closure.tenant_id != receipt.tenant_id
        or closure.cell_id != receipt.cell_id
        or closure.closure_sha256 != receipt.route_id
    ):
        raise ValueError("acquisition_action_head_receipt_schema_or_scope_invalid")
    for expected_input in _acquisition_route_receipt_selected_inputs(receipt):
        if [item for item in manifest.inputs if item.role == expected_input.role] != [
            expected_input
        ]:
            if type(receipt) is AcquisitionCandidateExperimentTerminalReceipt:
                raise ValueError("candidate_experiment_quota_witness_selected_input_mismatch")
            raise ValueError("native_acquisition_receipt_selected_input_mismatch")
    _replay_native_acquisition_receipt_profile(
        artifact_store=artifact_store,
        event_log=event_log,
        control_store=control_store,
        receipt=receipt,
    )
    if type(receipt) is AcquisitionCandidateExperimentTerminalReceiptV2:
        if selected_ref is None:
            raise ValueError("candidate_experiment_reuse_terminal_profile_required")
        occurrence_role = "candidate_experiment_reuse_occurrence"
        expected_occurrence = artifacts.input_ref_from_artifact_ref(
            receipt.reuse_occurrence_ref, role=occurrence_role
        )
        if [item for item in manifest.inputs if item.role == occurrence_role] != [
            expected_occurrence
        ]:
            raise ValueError("candidate_experiment_reuse_terminal_occurrence_manifest_mismatch")
    authority_events: RuntimeDiagnosticEventLog | _PreparedDiagnosticEventLookup = event_log
    if prepared_event is not None:
        if (
            selected_ref is None
            or type(receipt) is not AcquisitionCandidateExperimentTerminalReceipt
            or receipt.terminal_outcome != "candidate_reentry_completed"
            or receipt.selected_evaluation is not None
            or receipt.quota_interruption_witness_ref is None
        ):
            raise ValueError("candidate_experiment_prepared_terminal_scope_invalid")
        authority_events = _PreparedDiagnosticEventLookup(event_log, prepared_event, selected_ref)
    report = reconcile_authority_ref(
        artifact_store=artifact_store,
        event_log=authority_events,
        cas_ref=selected_ref if selected_ref is not None else receipt_ref,
        expected_tenant_id=receipt.tenant_id,
        expected_cell_id=receipt.cell_id,
        expected_run_id=receipt.run_id,
        expected_job_id=receipt.job_id,
    )
    if report.durable_event_id is None or manifest.authority is None:
        raise ValueError("acquisition_action_head_receipt_event_missing")
    event_ref = resolve_authority_diagnostic_event_ref(artifact_store, manifest.authority)
    event_manifest = read_core_manifest_profile(artifact_store, event_ref)[0]
    selected_event_ref = artifact_ref_for_manifest(event_manifest)
    event_schema = event_manifest.artifact_schema
    if (
        event_manifest.kind != DIAGNOSTIC_EVENT_ARTIFACT_KIND
        or event_schema is None
        or event_schema.name != DIAGNOSTIC_EVENT_SCHEMA_NAME
        or event_schema.version != DIAGNOSTIC_EVENT_SCHEMA_VERSION
    ):
        raise ValueError("acquisition_action_phase_event_schema_invalid")
    event_payload = artifact_store.get_bytes(selected_event_ref)
    event_ref_text = str(event_ref.artifact_id)
    if "sha256:" + hashlib.sha256(event_payload).hexdigest() != event_ref_text:
        raise ValueError("acquisition_action_phase_event_hash_mismatch")
    event = DiagnosticEvent.model_validate(
        read_core_json_artifact(
            artifact_store,
            selected_event_ref,
            raw_payload_bytes=event_payload,
        ).value
    )
    expected_inputs = _acquisition_route_receipt_inputs(receipt)
    expected_event_type = (
        "polisyos.runtime.acquisition.candidate_experiment_terminal.v1"
        if type(receipt)
        in {
            AcquisitionCandidateExperimentTerminalReceipt,
            AcquisitionCandidateExperimentTerminalReceiptV2,
        }
        else (
            "polisyos.runtime.acquisition.route_loop.v3"
            if isinstance(receipt, AcquisitionCandidateRouteLoopReceipt)
            else (
                "polisyos.runtime.acquisition.candidate_experiment_phase.v1"
                if isinstance(receipt, AcquisitionCandidateExperimentPhaseReceipt)
                else (
                    "polisyos.runtime.acquisition.route_loop.v2"
                    if isinstance(receipt, AcquisitionRouteLoopReceiptV2)
                    else (
                        "polisyos.runtime.acquisition.route_loop.v1"
                        if isinstance(receipt, AcquisitionRouteLoopReceipt)
                        else "polisyos.runtime.acquisition.route_phase.v1"
                    )
                )
            )
        )
    )
    expected_blocking = (
        "blocking"
        if receipt.recovery_state == "reentry_recovery_required"
        or (
            type(receipt)
            in {
                AcquisitionCandidateExperimentTerminalReceipt,
                AcquisitionCandidateExperimentTerminalReceiptV2,
            }
            and receipt.terminal_outcome == "candidate_blocked"
        )
        else "non_blocking"
    )
    records = authority_events.list_events(
        event_id=event.event_id,
        run_id=receipt.run_id,
        job_id=receipt.job_id,
        limit=100,
    )
    if (
        report.durable_event_id != event.event_id
        or len(records) != 1
        or records[0].event != event
        or event.event_source != "polisyos.runtime.quality.acquisition_route_loop"
        or event.event_type != expected_event_type
        or event.event_subject
        != f"run/{receipt.run_id}/job/{receipt.job_id}/acquisition/{receipt.receipt_phase}"
        or event.event_time != receipt.generated_at
        or event.trace_id != f"trace-{receipt.job_id}"
        or event.span_id != f"span-{receipt.receipt_phase}"
        or event.parent_span_id is not None
        or event.run_id != receipt.run_id
        or event.job_id != receipt.job_id
        or event.tenant_id != receipt.tenant_id
        or event.cell_id != receipt.cell_id
        or event.producer_component != "polisyos.runtime.acquisition_route_loop"
        or event.producer_version != "2026.08.28+ds15-c02"
        or event.execution_profile != "governed"
        or event.phase != "acquisition_route_loop"
        or event.state_after != receipt.receipt_phase
        or (
            type(receipt) is AcquisitionCandidateExperimentTerminalReceiptV2
            and event.state_before != "executing"
        )
        or event.payload_ref != receipt_ref
        or event.artifact_refs != (receipt_ref,)
        or event.input_refs != expected_inputs
        or closure.evidence_input_refs != expected_inputs
        or event.blocking_status != expected_blocking
    ):
        raise ValueError("acquisition_action_phase_event_binding_mismatch")
    return VerifiedAcquisitionActionPhase(
        receipt_ref=receipt_ref,
        receipt=receipt,
        durable_event_id=event.event_id,
        event=event,
    )


def _read_candidate_experiment_phase_chain_historical(
    *,
    artifact_store: artifacts.VerifiableArtifactReader,
    event_log: RuntimeDiagnosticEventLog,
    get_head_by_receipt: Callable[..., AcquisitionActionHeadRecord | None],
    head: AcquisitionActionHeadRecord,
) -> tuple[VerifiedAcquisitionActionPhase, ...]:
    """Replay exact SQL/receipt/event phase lineage without current authority.

    The sink separately verifies its current service/source owner and signed
    PA2 history after this structural read. This helper is not a live head or
    permission decision.
    """
    newest_first: list[VerifiedAcquisitionActionPhase] = []
    seen_refs: set[str] = set()
    current_ref: str | None = head.receipt_ref
    expected_head_generation = head.head_generation
    while current_ref is not None:
        if current_ref in seen_refs:
            raise ValueError("candidate_experiment_phase_chain_cycle")
        seen_refs.add(current_ref)
        row = get_head_by_receipt(
            tenant_id=head.tenant_id,
            cell_id=head.cell_id,
            run_id=head.run_id,
            source_job_id=head.source_job_id,
            route_id=head.route_id,
            action_generation=head.action_generation,
            receipt_ref=current_ref,
        )
        if row is None or row.head_generation != expected_head_generation:
            raise ValueError("candidate_experiment_phase_chain_sql_head_missing")
        selected_ref = (
            None
            if row.receipt_manifest_profile_sha256 is None
            else artifacts.ArtifactRef(
                artifact_id=artifacts.ArtifactID.model_validate(current_ref),
                kind="runtime_quality.acquisition_candidate_experiment_phase_receipt",
                media_type="application/json",
                manifest_profile_sha256=row.receipt_manifest_profile_sha256,
            )
        )
        current = _read_verified_acquisition_action_phase(
            artifact_store=artifact_store,
            event_log=event_log,
            receipt_ref=current_ref,
            selected_ref=selected_ref,
        )
        if type(current.receipt) is not AcquisitionCandidateExperimentPhaseReceipt:
            raise ValueError("candidate_experiment_phase_chain_untyped")
        receipt = current.receipt
        if (
            receipt.schema_version == "AcquisitionCandidateExperimentPhaseReceipt@2.0"
            and row.receipt_manifest_profile_sha256 is None
        ):
            raise ValueError("candidate_experiment_v2_phase_profile_required")
        if (
            row.receipt_ref != current.receipt_ref
            or row.receipt_sha256 != current.receipt_ref
            or row.durable_event_id != current.durable_event_id
            or row.tenant_id != receipt.tenant_id
            or row.cell_id != receipt.cell_id
            or row.run_id != receipt.run_id
            or row.source_job_id != receipt.source_job_id
            or row.route_id != receipt.route_id
            or row.action_generation != receipt.action_generation
            or row.job_id != receipt.job_id
            or row.coarse_phase != receipt.coarse_phase
            or row.receipt_phase != receipt.receipt_phase
            or row.recovery_state != receipt.recovery_state
            or row.predecessor_receipt_ref != receipt.predecessor_receipt_ref
        ):
            raise ValueError("candidate_experiment_phase_chain_sql_head_conflict")
        newest_first.append(current)
        current_ref = current.receipt.predecessor_receipt_ref
        expected_head_generation -= 1
    chain = tuple(reversed(newest_first))
    if not chain or expected_head_generation != 0 or len(chain) != head.head_generation:
        raise ValueError("candidate_experiment_phase_chain_generation_mismatch")
    first = chain[0]
    if (
        first.receipt.receipt_phase != "requested"
        or first.receipt.predecessor_receipt_ref is not None
        or first.event.state_before is not None
    ):
        raise ValueError("candidate_experiment_phase_requested_root_invalid")
    previous: VerifiedAcquisitionActionPhase | None = None
    seen_phases: set[str] = set()
    for current in chain:
        receipt = current.receipt
        if type(receipt) is not AcquisitionCandidateExperimentPhaseReceipt:
            raise ValueError("candidate_experiment_phase_chain_untyped")
        if (
            receipt.receipt_phase in seen_phases
            and receipt.receipt_phase != "authorization_refreshed"
        ):
            raise ValueError("candidate_experiment_phase_duplicate")
        seen_phases.add(receipt.receipt_phase)
        if not AcquisitionRouteLoopAuthoritySink._same_candidate_experiment_base_identity(
            first.receipt, receipt
        ):
            raise ValueError("candidate_experiment_phase_identity_mismatch")
        if previous is not None:
            predecessor = previous.receipt
            allowed_predecessors = AcquisitionRouteLoopAuthoritySink._allowed_predecessor_phases(
                receipt
            )
            if (
                type(predecessor) is not AcquisitionCandidateExperimentPhaseReceipt
                or receipt.predecessor_receipt_ref != previous.receipt_ref
                or current.event.state_before != predecessor.receipt_phase
                or allowed_predecessors is None
                or predecessor.receipt_phase not in allowed_predecessors
                or receipt.generated_at < predecessor.generated_at
                or not AcquisitionRouteLoopAuthoritySink._candidate_experiment_transition_identity(
                    predecessor, receipt
                )
            ):
                raise ValueError("candidate_experiment_phase_transition_invalid")
        if current.event.state_after != receipt.receipt_phase:
            raise ValueError("candidate_experiment_phase_event_state_mismatch")
        previous = current
    latest = chain[-1]
    receipt = latest.receipt
    if (
        type(receipt) is not AcquisitionCandidateExperimentPhaseReceipt
        or head.receipt_ref != head.receipt_sha256
        or latest.receipt_ref != head.receipt_ref
        or latest.durable_event_id != head.durable_event_id
        or any(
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
        )
    ):
        raise ValueError("candidate_experiment_action_head_binding_mismatch")
    return chain


def _require_candidate_experiment_phase_history_historical(
    *, history: object, decision_ref: str
) -> None:
    """Check the canonical authenticated PA2 history result, never a live permit."""
    from polisyos.runtime.quality.agent_action_authority import (
        CANDIDATE_EXPERIMENT_ACTION_KIND,
        AuthenticatedAgentActionDecisionHistory,
    )

    if (
        type(history) is not AuthenticatedAgentActionDecisionHistory
        or history.current_authority != "not_revalidated"
        or history.decision_ref != decision_ref
        or decision_ref != f"sha256:{history.payload_sha256}"
        or not history.durable_event_id
        or not history.signer_identity
        or history.decision.outcome != "allowed"
        or history.decision.action_kind != CANDIDATE_EXPERIMENT_ACTION_KIND
    ):
        raise ValueError("candidate_experiment_pa2_decision_not_authorized")


def _read_candidate_experiment_phase_job_historical(
    *,
    artifact_store: artifacts.VerifiableArtifactReader,
    get_job: Callable[[str], ControlJobRecord | None],
    reconcile_created_envelope: Callable[..., tuple[ControlJobExecutionScope, str | None]],
    phase: AcquisitionCandidateExperimentPhaseReceipt,
) -> tuple[ControlJobRecord, ArtifactRef, dict[str, Any]]:
    """Reopen immutable phase-job and selected decision bytes without a service grant."""
    job = get_job(phase.job_id)
    if (
        job is None
        or job.kind != "acquisition"
        or job.run_id != phase.run_id
        or job.payload_ref is None
    ):
        raise ValueError("candidate_experiment_action_job_not_established")
    payload_id = artifacts.ArtifactID.model_validate(job.payload_ref)
    manifest = read_core_manifest_profile(artifact_store, payload_id)[0]
    if (
        manifest.kind != "runtime.control_job_payload.acquisition"
        or manifest.media_type != "application/json"
        or manifest.artifact_schema is None
        or manifest.artifact_schema.name != "polisyos.runtime.ControlJobPayload"
    ):
        raise ValueError("candidate_experiment_action_job_payload_invalid")
    payload_ref = artifact_ref_for_manifest(manifest)
    if str(payload_ref.artifact_id) != job.payload_ref:
        raise ValueError("candidate_experiment_action_job_payload_invalid")
    payload = read_core_json_artifact(artifact_store, payload_ref).value
    if not isinstance(payload, dict):
        raise ValueError("candidate_experiment_action_job_payload_invalid")
    decision_ref = payload.get("decision_ref")
    if (
        not isinstance(decision_ref, str)
        or (
            (
                phase.schema_version == "AcquisitionCandidateExperimentPhaseReceipt@1.0"
                or phase.receipt_phase == "requested"
            )
            and decision_ref != str(phase.authority_decision_ref.artifact_id)
        )
        or payload.get("route_id") != phase.route_id
        or payload.get("run_id") != phase.run_id
        or payload.get("tenant_id") != phase.tenant_id
        or payload.get("cell_id") != phase.cell_id
    ):
        raise ValueError("candidate_experiment_action_job_binding_mismatch")
    if phase.schema_version == "AcquisitionCandidateExperimentPhaseReceipt@2.0":
        reconcile_created_envelope(job)
    decision_manifest = read_core_manifest_profile(artifact_store, phase.authority_decision_ref)[0]
    if (
        decision_manifest.kind != "runtime_quality.agent_action_authority_decision"
        or decision_manifest.media_type != "application/json"
        or decision_manifest.artifact_schema is None
        or decision_manifest.artifact_schema.name != "polisyos.runtime.AgentActionAuthorityDecision"
        or artifacts.artifact_ref_identity_key(artifact_ref_for_manifest(decision_manifest))
        != artifacts.artifact_ref_identity_key(phase.authority_decision_ref)
    ):
        raise ValueError("candidate_experiment_pa2_decision_profile_mismatch")
    return job, payload_ref, payload


def _require_candidate_experiment_phase_origin_historical(
    *,
    phase: AcquisitionCandidateExperimentPhaseReceipt,
    origin: VerifiedCandidateExperimentOrigin,
) -> None:
    """Check the existing exact phase/source identity join without current selection."""
    from polisyos.runtime.quality.acquisition_evaluation import (
        _candidate_model_values_same,
        _candidate_ref_same,
    )

    if (
        (phase.tenant_id, phase.cell_id, phase.run_id, phase.source_job_id)
        != (origin.tenant_id, origin.cell_id, origin.run_id, origin.source_job_id)
        or phase.route_id != origin.route_id
        or phase.source_payload_ref != origin.source_payload_ref
        or phase.capability_manifest_ref != origin.capability_manifest_ref
        or phase.request_content_hash != origin.request_content_hash
        or not _candidate_model_values_same(phase.policy_scope, origin.policy_scope)
        or not _candidate_ref_same(phase.policy_ref, origin.policy_ref)
        or not _candidate_model_values_same(phase.voi_decision, origin.source_cycle.voi_decision)
    ):
        raise ValueError("candidate_experiment_phase_source_identity_mismatch")


def _read_candidate_experiment_request_historical(
    *, phase: AcquisitionCandidateExperimentPhaseReceipt, payload: Mapping[str, Any]
) -> tuple[CandidateExperimentRouteMutationRequest, str]:
    """Parse the exact immutable acquisition request, without current permission."""
    from polisyos.runtime.http.services.acquisition_action_service import (
        CandidateExperimentRouteMutationRequest,
    )

    request = CandidateExperimentRouteMutationRequest.model_validate(payload.get("request"))
    decision_ref = str(phase.authority_decision_ref.artifact_id)
    if payload.get("action_kind") != "runtime.evidence.acquisition.candidate_experiment.execute":
        raise ValueError("candidate_experiment_action_job_binding_mismatch")
    return request, decision_ref


class AcquisitionRouteLoopAuthoritySink:
    """Persist and advance verified acquisition route phase heads."""

    __slots__ = ("_artifact_store", "_control_store", "_core_source_resolver", "_event_log")
    _artifact_store: _AcquisitionRouteLoopArtifactStore

    def __init__(
        self,
        *,
        artifact_store: object,
        event_log: RuntimeDiagnosticEventLog,
        control_store: ControlPlaneStore,
        core_source_resolver: Callable[..., TerminalCoreRunSource] | None = None,
    ) -> None:
        from polisyos.core.artifacts.protocol import matches_runtime_protocol

        if not matches_runtime_protocol(artifact_store, _AcquisitionRouteLoopArtifactStore):
            raise TypeError("acquisition sink requires guarded CAS capabilities")
        self._artifact_store = artifact_store
        self._event_log = event_log
        self._control_store = control_store
        self._core_source_resolver = core_source_resolver

    def get_head(
        self,
        receipt: AcquisitionRoutePhaseReceipt
        | AcquisitionCandidateExperimentPhaseReceipt
        | AcquisitionCandidateExperimentTerminalReceipt
        | AcquisitionRouteLoopReceipt
        | AcquisitionRouteLoopReceiptV2,
    ) -> AcquisitionActionHeadRecord | None:
        """Read the latest exact durable action head for a phase identity."""

        return self._control_store.get_acquisition_action_head(
            tenant_id=receipt.tenant_id,
            cell_id=receipt.cell_id,
            run_id=receipt.run_id,
            source_job_id=receipt.source_job_id,
            route_id=receipt.route_id,
            action_generation=receipt.action_generation,
        )

    def resolve_action_generation(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        source_job_id: str,
        route_id: str,
        job_id: str,
    ) -> int:
        """Reuse one job's generation or select a successor to a verified terminal."""

        outcomes = self.action_outcomes(
            tenant_id=tenant_id,
            cell_id=cell_id,
            run_id=run_id,
            source_job_id=source_job_id,
            route_id=route_id,
        )
        same_job = tuple(outcome for outcome in outcomes if outcome.head.job_id == job_id)
        if len(same_job) > 1:
            raise ValueError("acquisition_action_job_generation_ambiguous")
        if same_job:
            return same_job[0].head.action_generation
        if not outcomes:
            return 1
        latest = outcomes[-1]
        receipt = latest.latest_receipt
        if not isinstance(
            receipt,
            (
                AcquisitionRouteLoopReceipt,
                AcquisitionRouteLoopReceiptV2,
                AcquisitionCandidateRouteLoopReceipt,
            ),
        ) or receipt.terminal_outcome not in {
            "quarantined_no_growth",
            "reentry_completed",
            "source_admitted_evaluation_retained",
            "candidate_reentry_completed",
            "inputs_pending",
        }:
            raise ValueError("acquisition_action_generation_not_reopenable")
        return latest.head.action_generation + 1

    @_receipt_verification_scoped
    def action_outcomes(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        source_job_id: str,
        route_id: str,
    ) -> tuple[VerifiedAcquisitionActionOutcome, ...]:
        """Resolve the contiguous, current owner-verified action history for one route."""

        scope = {
            "tenant_id": tenant_id,
            "cell_id": cell_id,
            "run_id": run_id,
            "source_job_id": source_job_id,
            "route_id": route_id,
        }
        heads = tuple(
            sorted(
                self._control_store.list_acquisition_action_heads(**scope),
                key=lambda head: head.action_generation,
            )
        )
        if not heads:
            return ()
        generations = tuple(head.action_generation for head in heads)
        if generations != tuple(range(1, len(heads) + 1)):
            raise ValueError("acquisition_action_generation_history_not_contiguous")
        if any(
            (
                head.tenant_id,
                head.cell_id,
                head.run_id,
                head.source_job_id,
                head.route_id,
            )
            != (tenant_id, cell_id, run_id, source_job_id, route_id)
            for head in heads
        ):
            raise ValueError("acquisition_action_scope_mismatch")
        outcomes = tuple(self.verify_action_head(head) for head in heads)
        if any(
            type(outcome.latest_receipt)
            in {
                AcquisitionCandidateExperimentPhaseReceipt,
                AcquisitionCandidateExperimentTerminalReceipt,
            }
            for outcome in outcomes
        ):
            raise ValueError("acquisition_action_scope_mixed_receipt_family")
        for outcome in outcomes[:-1]:
            if not isinstance(
                outcome.latest_receipt,
                (
                    AcquisitionRouteLoopReceipt,
                    AcquisitionRouteLoopReceiptV2,
                    AcquisitionCandidateRouteLoopReceipt,
                    AcquisitionCandidateExperimentTerminalReceipt,
                ),
            ):
                raise ValueError("acquisition_action_generation_predecessor_not_terminal")
        current_heads = tuple(
            sorted(
                self._control_store.list_acquisition_action_heads(**scope),
                key=lambda head: head.action_generation,
            )
        )
        if current_heads != heads:
            raise ValueError("acquisition_action_current_history_changed")
        return outcomes

    def current_action_outcome(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        source_job_id: str,
        route_id: str,
    ) -> VerifiedAcquisitionActionOutcome | None:
        """Read the newest action only while its complete durable history remains current."""

        outcomes = self.action_outcomes(
            tenant_id=tenant_id,
            cell_id=cell_id,
            run_id=run_id,
            source_job_id=source_job_id,
            route_id=route_id,
        )
        return outcomes[-1] if outcomes else None

    @staticmethod
    def _allowed_predecessor_phases(
        receipt: AcquisitionRoutePhaseReceipt
        | AcquisitionCandidateExperimentPhaseReceipt
        | AcquisitionCandidateExperimentTerminalReceipt
        | AcquisitionRouteLoopReceipt
        | AcquisitionRouteLoopReceiptV2,
    ) -> frozenset[str] | None:
        """Return the finite ActionHead predecessor relation for one receipt."""
        if type(receipt) is AcquisitionCandidateExperimentPhaseReceipt:
            return {
                "requested": frozenset(),
                "authorization_refreshed": frozenset({"requested", "authorization_refreshed"}),
                "executing": frozenset({"requested", "authorization_refreshed"}),
                "outcome_selected": frozenset({"executing"}),
                "candidate_input_reentry_pending": frozenset({"outcome_selected"}),
            }.get(receipt.receipt_phase)
        if type(receipt) is AcquisitionCandidateExperimentTerminalReceipt:
            return frozenset({"candidate_input_reentry_pending"})
        if type(receipt) is AcquisitionCandidateExperimentTerminalReceiptV2:
            return frozenset({"executing"})
        if isinstance(
            receipt,
            (
                AcquisitionRouteLoopReceipt,
                AcquisitionRouteLoopReceiptV2,
                AcquisitionCandidateRouteLoopReceipt,
            ),
        ):
            if receipt.terminal_outcome in {"reentry_completed", "inputs_pending"}:
                return frozenset({"world_committed_reentry_pending"})
            if receipt.terminal_outcome == "candidate_reentry_completed":
                return frozenset({"candidate_input_reentry_pending"})
            if receipt.terminal_outcome == "candidate_evaluation_retained":
                return frozenset({"candidate_input_reentry_pending"})
            if receipt.terminal_outcome == "source_admitted_evaluation_retained":
                return frozenset({"outcome_selected"})
            return frozenset({"executing", "outcome_selected"})
        return {
            "requested": frozenset(),
            "executing": frozenset({"requested"}),
            "outcome_selected": frozenset({"executing"}),
            "world_committed_reentry_pending": frozenset({"executing", "outcome_selected"}),
            "candidate_input_reentry_pending": frozenset({"outcome_selected"}),
        }.get(receipt.receipt_phase)

    def _verified_action_phase_chain(
        self,
        head: AcquisitionActionHeadRecord,
        *,
        selected_terminal_ref: ArtifactRef | None = None,
    ) -> tuple[VerifiedAcquisitionActionPhase, ...]:
        """Resolve every CAS/event predecessor to the unique requested root."""
        newest_first: list[VerifiedAcquisitionActionPhase] = []
        seen_refs: set[str] = set()
        current_ref: str | None = head.receipt_ref
        while current_ref is not None:
            if current_ref in seen_refs:
                raise ValueError("acquisition_action_phase_chain_cycle")
            seen_refs.add(current_ref)
            row = self._control_store.get_acquisition_action_head_by_receipt(
                tenant_id=head.tenant_id,
                cell_id=head.cell_id,
                run_id=head.run_id,
                source_job_id=head.source_job_id,
                route_id=head.route_id,
                action_generation=head.action_generation,
                receipt_ref=current_ref,
            )
            if row is None or row.head_generation != head.head_generation - len(newest_first):
                raise ValueError("acquisition_action_phase_chain_sql_head_missing")
            sql_selected_ref = (
                artifact_ref_for_manifest(
                    artifacts.resolve_manifest_by_profile(
                        self._artifact_store, current_ref, row.receipt_manifest_profile_sha256
                    )
                )
                if row.receipt_manifest_profile_sha256 is not None
                else None
            )
            if (
                not newest_first
                and selected_terminal_ref is not None
                and (
                    sql_selected_ref is None
                    or artifacts.artifact_ref_identity_key(sql_selected_ref)
                    != artifacts.artifact_ref_identity_key(selected_terminal_ref)
                )
            ):
                raise ValueError("acquisition_action_phase_chain_selected_head_mismatch")
            current = self._read_verified_action_phase(current_ref, selected_ref=sql_selected_ref)
            if (
                _native_acquisition_receipt_selected_inputs(current.receipt)
                and sql_selected_ref is None
            ):
                raise ValueError("native_acquisition_phase_selected_profile_missing")
            newest_first.append(current)
            current_ref = current.receipt.predecessor_receipt_ref
        chain = tuple(reversed(newest_first))
        if not chain or len(chain) != head.head_generation:
            raise ValueError("acquisition_action_phase_chain_generation_mismatch")

        identity = chain[0].receipt
        scoped_ordinary = _uses_scoped_ordinary_acquisition_events(chain[0])
        seen_phases: set[str] = set()
        previous: VerifiedAcquisitionActionPhase | None = None
        for current in chain:
            receipt = current.receipt
            suffix = _scoped_ordinary_acquisition_event_suffix(receipt)
            event_id = current.durable_event_id
            if suffix is not None and (
                scoped_ordinary != ("_ordinary_" in event_id)
                or (
                    scoped_ordinary
                    and event_id
                    != _acquisition_route_event_id(receipt, suffix, scoped_ordinary=True)
                )
            ):
                raise ValueError("ordinary_acquisition_phase_event_scope_mismatch")
            phase_name = (
                "terminal"
                if isinstance(
                    receipt,
                    (
                        AcquisitionRouteLoopReceipt,
                        AcquisitionRouteLoopReceiptV2,
                        AcquisitionCandidateRouteLoopReceipt,
                    ),
                )
                else receipt.receipt_phase
            )
            if phase_name in seen_phases:
                raise ValueError("acquisition_action_phase_chain_duplicate_phase")
            seen_phases.add(phase_name)
            if not self._same_action_identity(identity, receipt):
                raise ValueError("acquisition_action_phase_chain_identity_mismatch")
            if previous is None:
                if (
                    not isinstance(receipt, AcquisitionRoutePhaseReceipt)
                    or receipt.receipt_phase != "requested"
                    or receipt.predecessor_receipt_ref is not None
                    or current.event.state_before is not None
                ):
                    raise ValueError("acquisition_action_phase_chain_requested_root_invalid")
            else:
                previous_receipt = previous.receipt
                previous_name = (
                    "terminal"
                    if isinstance(
                        previous_receipt,
                        (
                            AcquisitionRouteLoopReceipt,
                            AcquisitionRouteLoopReceiptV2,
                            AcquisitionCandidateRouteLoopReceipt,
                        ),
                    )
                    else previous_receipt.receipt_phase
                )
                allowed = self._allowed_predecessor_phases(receipt)
                if (
                    allowed is None
                    or previous_name not in allowed
                    or receipt.predecessor_receipt_ref != previous.receipt_ref
                    or current.event.state_before != previous_name
                    or receipt.generated_at < previous_receipt.generated_at
                ):
                    raise ValueError("acquisition_action_phase_chain_transition_invalid")
                if (
                    isinstance(receipt, AcquisitionRoutePhaseReceipt)
                    and receipt.receipt_phase == "outcome_selected"
                    and (
                        not isinstance(previous_receipt, AcquisitionRoutePhaseReceipt)
                        or previous_receipt.receipt_phase != "executing"
                    )
                ):
                    raise ValueError("acquisition_action_selection_predecessor_invalid")
            if current.event.state_after != phase_name:
                raise ValueError("acquisition_action_phase_chain_event_state_mismatch")
            previous = current

        latest = chain[-1]
        latest_receipt = latest.receipt
        if isinstance(latest_receipt, AcquisitionCandidateRouteLoopReceipt) and (
            selected_terminal_ref is None
        ):
            raise ValueError("acquisition_candidate_terminal_history_not_established")
        if selected_terminal_ref is not None and not (
            isinstance(latest_receipt, AcquisitionCandidateRouteLoopReceipt)
            or _native_acquisition_receipt_selected_inputs(latest_receipt)
            or (
                type(latest_receipt) is AcquisitionRouteLoopReceiptV2
                and latest_receipt.terminal_outcome == "reentry_completed"
                and not _native_acquisition_receipt_selected_inputs(identity)
            )
        ):
            raise ValueError("acquisition_candidate_terminal_profile_invalid")
        if isinstance(latest_receipt, AcquisitionRouteLoopReceiptV2) and (
            head.evaluation_frontier_ref is None
        ):
            raise ValueError("acquisition_evaluation_terminal_transaction_relation_missing")
        if (
            head.receipt_ref != head.receipt_sha256
            or latest.receipt_ref != head.receipt_ref
            or latest.durable_event_id != head.durable_event_id
            or any(
                getattr(latest_receipt, field) != getattr(head, field)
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
            )
        ):
            raise ValueError("acquisition_action_head_binding_mismatch")

        executing = next(
            (
                item
                for item in chain
                if isinstance(item.receipt, AcquisitionRoutePhaseReceipt)
                and item.receipt.receipt_phase == "executing"
            ),
            None,
        )
        selection = next(
            (
                item
                for item in chain
                if isinstance(item.receipt, AcquisitionRoutePhaseReceipt)
                and item.receipt.receipt_phase == "outcome_selected"
            ),
            None,
        )
        if selection is not None:
            later_phases = chain[chain.index(selection) + 1 :]
            if executing is None or any(
                not set(selection.receipt.owner_receipt_refs).issubset(
                    set(item.receipt.owner_receipt_refs)
                )
                for item in later_phases
            ):
                raise ValueError("acquisition_action_selection_owner_chain_mismatch")
            executing_phase = _require_action_phase_receipt(executing.receipt)
            self._verified_current_action_outcome_ref(
                executing_phase,
                executing.receipt_ref,
                selection.receipt.owner_receipt_refs,
                candidate_receipt_ref=selection.receipt.candidate_receipt_ref,
            )
            selected_candidate = selection.receipt.candidate_receipt_ref
            if selected_candidate is not None:
                for item in later_phases:
                    if not isinstance(item.receipt, AcquisitionRoutePhaseReceipt):
                        continue
                    candidate_ref = item.receipt.candidate_receipt_ref
                    if isinstance(latest_receipt, AcquisitionCandidateRouteLoopReceipt):
                        if (
                            candidate_ref is None
                            or set(type(candidate_ref).model_fields) - set(ArtifactRef.model_fields)
                            or set(type(selected_candidate).model_fields)
                            - set(ArtifactRef.model_fields)
                            or artifacts.artifact_ref_identity_key(candidate_ref)
                            != artifacts.artifact_ref_identity_key(selected_candidate)
                        ):
                            raise ValueError("acquisition_candidate_phase_profile_changed")
                    elif candidate_ref != selected_candidate:
                        raise ValueError("acquisition_candidate_phase_profile_changed")
        if isinstance(
            latest_receipt,
            (
                AcquisitionRouteLoopReceipt,
                AcquisitionRouteLoopReceiptV2,
                AcquisitionCandidateRouteLoopReceipt,
            ),
        ):
            if latest_receipt.terminal_outcome in {
                "reentry_completed",
                "candidate_reentry_completed",
                "candidate_evaluation_retained",
                "inputs_pending",
            }:
                pending_phase = (
                    "candidate_input_reentry_pending"
                    if latest_receipt.terminal_outcome
                    in {"candidate_reentry_completed", "candidate_evaluation_retained"}
                    else "world_committed_reentry_pending"
                )
                if (
                    len(chain) < 2
                    or not isinstance(chain[-2].receipt, AcquisitionRoutePhaseReceipt)
                    or chain[-2].receipt.receipt_phase != pending_phase
                    or (
                        not set(chain[-2].receipt.owner_receipt_refs).issubset(
                            set(latest_receipt.owner_receipt_refs)
                        )
                        if isinstance(latest_receipt, AcquisitionCandidateRouteLoopReceipt)
                        or latest_receipt.terminal_outcome == "inputs_pending"
                        else chain[-2].receipt.owner_receipt_refs
                        != latest_receipt.owner_receipt_refs
                    )
                ):
                    raise ValueError("acquisition_action_terminal_owner_chain_mismatch")
                if latest_receipt.terminal_outcome in {
                    "candidate_reentry_completed",
                    "candidate_evaluation_retained",
                } and (
                    not isinstance(
                        latest_receipt,
                        (AcquisitionRouteLoopReceipt, AcquisitionCandidateRouteLoopReceipt),
                    )
                    or selection is None
                    or latest_receipt.candidate_action_ref is None
                    or selection.receipt.owner_receipt_refs
                    != (str(latest_receipt.candidate_action_ref.artifact_id),)
                    or selection.receipt.candidate_receipt_ref is None
                    or (
                        isinstance(latest_receipt, AcquisitionCandidateRouteLoopReceipt)
                        and set(type(selection.receipt.candidate_receipt_ref).model_fields)
                        - set(ArtifactRef.model_fields)
                    )
                    or (
                        artifacts.artifact_ref_identity_key(latest_receipt.candidate_action_ref)
                        != artifacts.artifact_ref_identity_key(
                            selection.receipt.candidate_receipt_ref
                        )
                        if isinstance(latest_receipt, AcquisitionCandidateRouteLoopReceipt)
                        else latest_receipt.candidate_action_ref
                        != selection.receipt.candidate_receipt_ref
                    )
                ):
                    raise ValueError("acquisition_candidate_terminal_selection_mismatch")
                if (
                    latest_receipt.terminal_outcome == "candidate_reentry_completed"
                    and selected_terminal_ref is None
                ):
                    self._verify_candidate_reentry_terminal(latest_receipt)
            elif selection is not None and not set(selection.receipt.owner_receipt_refs).issubset(
                set(latest_receipt.owner_receipt_refs)
            ):
                raise ValueError("acquisition_action_terminal_owner_chain_mismatch")
        return chain

    @staticmethod
    def _same_action_identity(
        left: AcquisitionRoutePhaseReceipt
        | AcquisitionCandidateExperimentPhaseReceipt
        | AcquisitionCandidateExperimentTerminalReceipt
        | AcquisitionRouteLoopReceipt
        | AcquisitionRouteLoopReceiptV2,
        right: AcquisitionRoutePhaseReceipt
        | AcquisitionCandidateExperimentPhaseReceipt
        | AcquisitionCandidateExperimentTerminalReceipt
        | AcquisitionRouteLoopReceipt
        | AcquisitionRouteLoopReceiptV2,
    ) -> bool:
        experiment_receipt_types = (
            AcquisitionCandidateExperimentPhaseReceipt,
            AcquisitionCandidateExperimentTerminalReceipt,
            AcquisitionCandidateExperimentTerminalReceiptV2,
        )
        if isinstance(left, experiment_receipt_types) or isinstance(
            right, experiment_receipt_types
        ):
            if (
                type(left) not in experiment_receipt_types
                or type(right) not in experiment_receipt_types
            ):
                return False
            from polisyos.runtime.quality.acquisition_evaluation import (
                _candidate_model_values_same,
                _candidate_ref_same,
            )

            return (
                all(
                    getattr(left, field) == getattr(right, field)
                    for field in (
                        "tenant_id",
                        "cell_id",
                        "run_id",
                        "source_job_id",
                        "route_id",
                        "action_generation",
                        "job_id",
                        "source_payload_ref",
                        "capability_manifest_ref",
                        "request_content_hash",
                        "monetary_cost",
                        "information_value",
                        "observed_data_authority",
                        "publication_authority",
                    )
                )
                and _candidate_model_values_same(left.policy_scope, right.policy_scope)
                and _candidate_ref_same(left.policy_ref, right.policy_ref)
                and _candidate_ref_same(left.authority_decision_ref, right.authority_decision_ref)
                and _candidate_model_values_same(left.voi_decision, right.voi_decision)
            )
        if type(left) in {AcquisitionRoutePhaseReceipt, AcquisitionRouteLoopReceipt} and type(
            right
        ) in {AcquisitionRoutePhaseReceipt, AcquisitionRouteLoopReceipt}:
            if (
                type(left) is AcquisitionRoutePhaseReceipt
                and type(right) is AcquisitionRoutePhaseReceipt
                and left.prior_paid_input_admission != right.prior_paid_input_admission
            ):
                return False
            lp = left.owner_declared_profile_ref
            rp = right.owner_declared_profile_ref
            lv = left.native_leaf_provider_selection
            rv = right.native_leaf_provider_selection
            if lv is not None and rv is not None and lv != rv:
                return False

            if (
                lp is not None
                and rp is not None
                and artifacts.artifact_ref_identity_key(lp)
                != artifacts.artifact_ref_identity_key(rp)
            ):
                return False
            if (lp is None) != (rp is None) or (lv is None) != (rv is None):
                return False
        return all(
            getattr(left, field) == getattr(right, field)
            for field in (
                "tenant_id",
                "cell_id",
                "run_id",
                "source_job_id",
                "route_id",
                "action_generation",
                "job_id",
                "compiled_ref",
                "planner_report_hash",
                "cost_basis_hash",
                "decision_ref",
            )
        )

    @classmethod
    def _same_candidate_experiment_base_identity(cls, left: object, right: object) -> bool:
        """Compare immutable action identity while keeping authority transitions separate."""
        receipt_types = (
            AcquisitionCandidateExperimentPhaseReceipt,
            AcquisitionCandidateExperimentTerminalReceipt,
            AcquisitionCandidateExperimentTerminalReceiptV2,
        )
        if type(left) not in receipt_types or type(right) not in receipt_types:
            return False
        normalized = right.model_copy(
            update={"authority_decision_ref": left.authority_decision_ref}
        )
        return cls._same_action_identity(left, normalized)

    @classmethod
    def _candidate_experiment_transition_identity(cls, previous: object, current: object) -> bool:
        """Allow a changed selected decision only at an explicit v2 pre-effect refresh."""
        if not cls._same_candidate_experiment_base_identity(previous, current):
            return False
        if (
            type(current) is AcquisitionCandidateExperimentPhaseReceipt
            and current.receipt_phase == "authorization_refreshed"
        ):
            return (
                current.schema_version == "AcquisitionCandidateExperimentPhaseReceipt@2.0"
                and type(previous) is AcquisitionCandidateExperimentPhaseReceipt
                and previous.receipt_phase in {"requested", "authorization_refreshed"}
                and previous.authority_decision_ref.artifact_id
                != current.authority_decision_ref.artifact_id
            )
        return cls._same_action_identity(previous, current) and not (
            type(previous) is AcquisitionCandidateExperimentPhaseReceipt
            and previous.schema_version == "AcquisitionCandidateExperimentPhaseReceipt@2.0"
            and type(current) is AcquisitionCandidateExperimentPhaseReceipt
            and current.schema_version != "AcquisitionCandidateExperimentPhaseReceipt@2.0"
        )

    def _read_verified_action_phase(
        self,
        receipt_ref: str,
        *,
        selected_ref: ArtifactRef | None = None,
        prepared_event: _PreparedDiagnosticEvent | None = None,
    ) -> VerifiedAcquisitionActionPhase:
        """Resolve exact receipt bytes and verify its complete producer-event binding."""
        return _read_verified_acquisition_action_phase(
            artifact_store=self._artifact_store,
            event_log=self._event_log,
            receipt_ref=receipt_ref,
            selected_ref=selected_ref,
            control_store=self._control_store,
            prepared_event=prepared_event,
        )

    def _verified_receipt_ref(
        self, receipt_ref: str
    ) -> tuple[
        AcquisitionRoutePhaseReceipt | AcquisitionRouteLoopReceipt | AcquisitionRouteLoopReceiptV2,
        str,
    ]:
        """Retain the receipt reader API while enforcing the full event binding."""
        verified = self._read_verified_action_phase(receipt_ref)
        return verified.receipt, verified.durable_event_id

    def _verified_generation_head(
        self,
        head: AcquisitionActionHeadRecord,
    ) -> AcquisitionRoutePhaseReceipt | AcquisitionRouteLoopReceipt | AcquisitionRouteLoopReceiptV2:
        """Verify the whole generation before using its terminal or current receipt."""
        return self.verify_action_head(head).latest_receipt

    def _verified_current_action_outcome_ref(
        self,
        executing: AcquisitionRoutePhaseReceipt,
        executing_ref: str,
        owner_receipt_refs: tuple[str, ...],
        *,
        candidate_receipt_ref: artifacts.ArtifactRef | None = None,
    ) -> str:
        """Resolve exactly one current action outcome CAS from the full owner receipt set."""
        from polisyos.runtime.quality.acquisition_world_growth import (
            AcquisitionWorldGrowthDeferral,
            AcquisitionWorldGrowthNoGrowthReceipt,
            AcquisitionWorldGrowthReceipt,
            resolve_acquisition_admission_deferral_outcome,
            resolve_native_admission_deferral_outcome,
        )

        kinds = {
            "runtime_quality.acquisition_world_growth_receipt": (
                AcquisitionWorldGrowthReceipt,
                AcquisitionWorldGrowthReceipt.ARTIFACT_SCHEMA_NAME,
            ),
            "runtime_quality.acquisition_world_growth_no_growth_receipt": (
                AcquisitionWorldGrowthNoGrowthReceipt,
                "polisyos.runtime.AcquisitionWorldGrowthNoGrowthReceipt",
            ),
        }
        candidate_kind = "runtime_quality.acquisition_candidate_action_receipt"
        if candidate_receipt_ref is not None and (
            not isinstance(candidate_receipt_ref, artifacts.ArtifactRef)
            or candidate_receipt_ref.kind != candidate_kind
            or candidate_receipt_ref.media_type != "application/json"
            or candidate_receipt_ref.manifest_profile_sha256 is None
            or str(candidate_receipt_ref.artifact_id) not in owner_receipt_refs
        ):
            raise ValueError("acquisition_candidate_owner_profile_invalid")
        matches: list[str] = []
        negative_outcome = None
        ordinary_deferrals: list[str] = []
        if executing.owner_declared_profile_ref is not None:
            negative_outcome = resolve_native_admission_deferral_outcome(
                self._artifact_store,
                self._event_log,
                owner_receipt_refs=owner_receipt_refs,
                executing=executing,
                executing_ref=executing_ref,
            )
            if negative_outcome is not None:
                matches.append(str(negative_outcome.artifact_id))
        for ref in owner_receipt_refs:
            if (
                not ref.startswith("sha256:")
                or len(ref) != 71
                or any(character not in "0123456789abcdef" for character in ref[7:])
            ):
                raise ValueError("acquisition_action_owner_receipt_ref_invalid")
            if negative_outcome is not None and str(negative_outcome.artifact_id) == ref:
                # The historical native owner selected this exact profile from
                # a complete inventory; the CAS default is not its selector.
                continue
            artifact_id = artifacts.ArtifactID.model_validate(ref)
            selector = (
                candidate_receipt_ref
                if candidate_receipt_ref is not None
                and str(candidate_receipt_ref.artifact_id) == ref
                else artifact_id
            )
            inspected = read_core_manifest_profile(
                self._artifact_store, selector, allow_profile_absent=True
            )[0]
            if (
                executing.owner_declared_profile_ref is None
                and inspected.kind == AcquisitionWorldGrowthDeferral.ARTIFACT_KIND
            ):
                ordinary_deferrals.append(ref)
                continue
            if inspected.kind not in kinds and inspected.kind != candidate_kind:
                continue
            manifest = read_core_manifest_profile(self._artifact_store, selector)[0]
            if manifest != inspected:
                raise ValueError("acquisition_action_owner_manifest_changed")
            if manifest.kind == candidate_kind:
                from polisyos.runtime.quality.candidate_acquisition_action import (
                    read_candidate_acquisition_action_historical,
                )

                if candidate_receipt_ref is None:
                    raise ValueError("acquisition_candidate_owner_profile_missing")
                read_candidate_acquisition_action_historical(
                    artifact_store=self._artifact_store,
                    event_log=self._event_log,
                    receipt_ref=candidate_receipt_ref,
                    executing_phase=executing,
                    executing_phase_ref=executing_ref,
                )
                matches.append(ref)
                continue
            expected = kinds[manifest.kind]
            receipt_type, schema_name = expected
            payload = self._artifact_store.get_bytes(artifact_id)
            if "sha256:" + hashlib.sha256(payload).hexdigest() != ref:
                raise ValueError("acquisition_action_owner_receipt_hash_mismatch")
            receipt = receipt_type.model_validate(
                read_core_json_artifact(
                    self._artifact_store,
                    artifact_ref_for_manifest(manifest),
                    raw_payload_bytes=payload,
                ).value
            )
            if receipt.action_phase_ref != executing_ref:
                continue
            schema = manifest.artifact_schema
            if (
                schema is None
                or schema.name != schema_name
                or schema.version != "1.1"
                or receipt.schema_version != f"{schema_name.rsplit('.', 1)[-1]}@1.1"
                or manifest.producer is None
                or manifest.producer.component != "polisyos.runtime.acquisition_world_growth"
                or manifest.media_type != "application/json"
                or manifest.tenant_context is None
                or manifest.tenant_context.tenant_id != executing.tenant_id
                or manifest.tenant_context.cell_id != executing.cell_id
                or receipt.selection.tenant_id != executing.tenant_id
                or receipt.selection.cell_id != executing.cell_id
                or receipt.selection.run_id != executing.run_id
                or receipt.selection.route_id != executing.route_id
            ):
                raise ValueError("acquisition_action_owner_receipt_binding_mismatch")
            report = reconcile_authority_ref(
                artifact_store=self._artifact_store,
                event_log=self._event_log,
                cas_ref=ref,
                expected_tenant_id=executing.tenant_id,
                expected_cell_id=executing.cell_id,
                expected_run_id=executing.run_id,
                expected_job_id=executing.source_job_id,
            )
            if report.durable_event_id is None:
                raise ValueError("acquisition_action_owner_receipt_event_missing")
            matches.append(ref)
        if ordinary_deferrals:
            deferred = resolve_acquisition_admission_deferral_outcome(
                self._artifact_store,
                self._event_log,
                owner_receipt_refs=tuple(ordinary_deferrals),
                executing=executing,
                executing_ref=executing_ref,
            )
            if deferred is not None:
                matches.append(str(deferred.artifact_id))
        if len(matches) != 1:
            raise ValueError("acquisition_action_owner_outcome_missing_or_ambiguous")
        return matches[0]

    def _existing_action_selection_event(
        self, expected: AcquisitionRoutePhaseReceipt, event_id: str
    ) -> tuple[str, str] | None:
        records = self._event_log.list_events(
            event_id=event_id,
            run_id=expected.run_id,
            job_id=expected.job_id,
            limit=100,
        )
        if not records:
            return None
        if len(records) != 1 or records[0].event.event_id != event_id:
            raise ValueError("acquisition_action_selection_event_ambiguous")
        ref = records[0].event.payload_ref
        if not ref:
            raise ValueError("acquisition_action_selection_event_ambiguous")
        receipt, durable_id = self._verified_receipt_ref(ref)
        expected_receipt = expected.model_copy(update={"generated_at": receipt.generated_at})
        if (
            not isinstance(receipt, AcquisitionRoutePhaseReceipt)
            or receipt != expected_receipt
            or durable_id != event_id
        ):
            raise ValueError("acquisition_action_selection_replay_conflict")
        return ref, durable_id

    def _advance_existing_action_selection(
        self,
        receipt: AcquisitionRoutePhaseReceipt,
        receipt_ref: str,
        durable_event_id: str,
    ) -> AcquisitionActionHeadRecord:
        current = self.get_head(receipt)
        if current is not None and current.receipt_ref == receipt_ref:
            if self._verified_generation_head(current) != receipt:
                raise ValueError("acquisition_action_selection_head_binding_mismatch")
            return current
        if (
            current is None
            or current.receipt_ref != receipt.predecessor_receipt_ref
            or current.receipt_phase != "executing"
        ):
            raise ValueError("acquisition_action_selection_predecessor_conflict")
        head = self._control_store.advance_acquisition_action_head(
            tenant_id=receipt.tenant_id,
            cell_id=receipt.cell_id,
            run_id=receipt.run_id,
            source_job_id=receipt.source_job_id,
            route_id=receipt.route_id,
            action_generation=receipt.action_generation,
            expected_head_generation=current.head_generation,
            receipt_ref=receipt_ref,
            receipt_sha256=receipt_ref,
            durable_event_id=durable_event_id,
            coarse_phase=receipt.coarse_phase,
            receipt_phase=receipt.receipt_phase,
            recovery_state=receipt.recovery_state,
            job_id=receipt.job_id,
            predecessor_receipt_ref=receipt.predecessor_receipt_ref,
            receipt_manifest_profile_sha256=(
                artifact_ref_for_manifest(
                    self._artifact_store.get_manifest(receipt_ref)
                ).manifest_profile_sha256
                if receipt.owner_declared_profile_ref is not None
                else None
            ),
        )
        if self.get_head(receipt) != head:
            raise RuntimeError("acquisition_action_selection_head_readback_failed")
        verified = self.verify_action_head(head)
        if (
            verified.selection_phase_ref != head.receipt_ref
            or verified.selection_phase is None
            or verified.selection_phase.predecessor_receipt_ref != receipt.predecessor_receipt_ref
        ):
            raise RuntimeError("acquisition_action_selection_chain_readback_failed")
        return head

    def persist_action_outcome_selection(
        self,
        action_phase_ref: str,
        owner_receipt_refs: tuple[str, ...],
        *,
        candidate_receipt_ref: artifacts.ArtifactRef | None = None,
    ) -> AcquisitionActionHeadRecord:
        """Persist selection of one verified owner CAS as a durable action-head transition."""
        executing, _ = self._verified_receipt_ref(action_phase_ref)
        if (
            not isinstance(executing, AcquisitionRoutePhaseReceipt)
            or executing.receipt_phase != "executing"
        ):
            raise ValueError("acquisition_action_selection_executing_phase_invalid")
        scope = {
            "tenant_id": executing.tenant_id,
            "cell_id": executing.cell_id,
            "run_id": executing.run_id,
            "source_job_id": executing.source_job_id,
            "route_id": executing.route_id,
        }
        snapshot = self.current_action_outcome(**scope)
        if (
            snapshot is None
            or snapshot.executing_phase_ref != action_phase_ref
            or snapshot.executing_phase != executing
        ):
            raise ValueError("acquisition_action_selection_executing_head_changed")
        outcome_ref = self._verified_current_action_outcome_ref(
            executing,
            action_phase_ref,
            owner_receipt_refs,
            candidate_receipt_ref=candidate_receipt_ref,
        )
        if snapshot.selection_phase is not None:
            selection = snapshot.selection_phase
            if (
                selection.predecessor_receipt_ref != action_phase_ref
                or selection.owner_receipt_refs != (outcome_ref,)
                or selection.candidate_receipt_ref != candidate_receipt_ref
                or snapshot.selection_phase_ref is None
            ):
                raise ValueError("acquisition_action_selection_replay_conflict")
            return snapshot.head
        if (
            snapshot.head.receipt_ref != action_phase_ref
            or snapshot.head.receipt_phase != "executing"
        ):
            raise ValueError("acquisition_action_selection_executing_head_changed")
        identity = "\0".join(
            (
                executing.tenant_id,
                executing.cell_id,
                executing.run_id,
                executing.source_job_id,
                executing.route_id,
                str(executing.action_generation),
                executing.job_id,
                action_phase_ref,
                outcome_ref,
                *(
                    (candidate_receipt_ref.manifest_profile_sha256,)
                    if candidate_receipt_ref
                    else ()
                ),
            )
        )
        digest = hashlib.sha256(identity.encode()).hexdigest()
        suffix = f"outcome_selected_{digest[:24]}"
        selection = AcquisitionRoutePhaseReceipt(
            schema_version=(
                "AcquisitionRoutePhaseReceipt@1.4"
                if executing.prior_paid_input_admission is not None
                else (
                    "AcquisitionRoutePhaseReceipt@1.3"
                    if executing.owner_declared_profile_ref is not None
                    else (
                        "AcquisitionRoutePhaseReceipt@1.2"
                        if candidate_receipt_ref
                        else "AcquisitionRoutePhaseReceipt@1.1"
                    )
                )
            ),
            receipt_id=f"{executing.job_id}.outcome-selected.{digest[:24]}",
            tenant_id=executing.tenant_id,
            cell_id=executing.cell_id,
            run_id=executing.run_id,
            source_job_id=executing.source_job_id,
            route_id=executing.route_id,
            action_generation=executing.action_generation,
            job_id=executing.job_id,
            compiled_ref=executing.compiled_ref,
            planner_report_hash=executing.planner_report_hash,
            cost_basis_hash=executing.cost_basis_hash,
            decision_ref=executing.decision_ref,
            coarse_phase="executing",
            receipt_phase="outcome_selected",
            recovery_state="none",
            predecessor_receipt_ref=action_phase_ref,
            owner_receipt_refs=(outcome_ref,),
            candidate_receipt_ref=candidate_receipt_ref,
            owner_declared_profile_ref=executing.owner_declared_profile_ref,
            native_leaf_provider_selection=executing.native_leaf_provider_selection,
            prior_paid_input_admission=executing.prior_paid_input_admission,
            generated_at=datetime.now(UTC),
        )
        event_id = _acquisition_route_event_id(executing, suffix)
        existing = self._existing_action_selection_event(selection, event_id)
        if existing is None:
            try:
                head = self._persist_receipt(
                    selection,
                    artifact_kind="runtime_quality.acquisition_route_phase_receipt",
                    schema_name="polisyos.runtime.AcquisitionRoutePhaseReceipt",
                    event_type="polisyos.runtime.acquisition.route_phase.v1",
                    event_suffix=suffix,
                    receipt_type=AcquisitionRoutePhaseReceipt,
                    receipt_label="phase",
                )
            except Exception:
                existing = self._existing_action_selection_event(selection, event_id)
                if existing is None:
                    raise
                existing_receipt, _ = self._verified_receipt_ref(existing[0])
                phase_receipt = _require_action_selection_phase_receipt(existing_receipt)
                head = self._advance_existing_action_selection(phase_receipt, *existing)
        else:
            existing_receipt, _ = self._verified_receipt_ref(existing[0])
            phase_receipt = _require_action_selection_phase_receipt(existing_receipt)
            head = self._advance_existing_action_selection(phase_receipt, *existing)
        after = self.current_action_outcome(**scope)
        if (
            after is None
            or after.selection_phase is None
            or after.selection_phase_ref != head.receipt_ref
            or after.selection_phase.predecessor_receipt_ref != action_phase_ref
            or after.selection_phase.owner_receipt_refs != (outcome_ref,)
            or after.selection_phase.candidate_receipt_ref != candidate_receipt_ref
        ):
            raise RuntimeError("acquisition_action_selection_readback_failed")
        return head

    def _candidate_selected_terminal_chain(
        self, head: AcquisitionActionHeadRecord, terminal_ref: ArtifactRef
    ) -> tuple[VerifiedAcquisitionActionPhase, ...]:
        """Read an @3 chain using the exact profile committed in the head transaction."""
        if (
            str(terminal_ref.artifact_id) != head.receipt_ref
            or terminal_ref.manifest_profile_sha256 is None
            or terminal_ref.manifest_profile_sha256
            != getattr(head, "receipt_manifest_profile_sha256", None)
        ):
            raise ValueError("acquisition_candidate_terminal_profile_not_selected")
        scope = {
            "tenant_id": head.tenant_id,
            "cell_id": head.cell_id,
            "run_id": head.run_id,
            "source_job_id": head.source_job_id,
            "route_id": head.route_id,
            "action_generation": head.action_generation,
        }
        if self._control_store.get_acquisition_action_head(**scope) != head:
            raise ValueError("acquisition_action_generation_head_changed")
        chain = self._verified_action_phase_chain(head, selected_terminal_ref=terminal_ref)
        if self._control_store.get_acquisition_action_head(**scope) != head:
            raise ValueError("acquisition_action_generation_head_changed")
        return chain

    def _verify_candidate_experiment_phase_owner(
        self,
        phase: AcquisitionCandidateExperimentPhaseReceipt,
        *,
        verified_origin: VerifiedCandidateExperimentOrigin | None = None,
        reuse_verified_origin: bool = False,
    ) -> None:
        """Verify the current source and the original signed PA2 decision history."""
        job_context = self._candidate_experiment_phase_job_context(phase)
        reuse_context = self._candidate_experiment_reuse_context_from_job(
            phase,
            verified_origin=verified_origin if reuse_verified_origin else None,
            job_context=job_context,
        )
        if reuse_context is not None:
            return
        source_inputs = None
        if verified_origin is None:
            source_job = self._control_store.get_job(phase.source_job_id)
            source_event = self._control_store.get_job_created_event_payload(phase.source_job_id)
            source_outbox = self._control_store.get_job_created_outbox_event(phase.source_job_id)
            if source_job is None or source_outbox is None:
                raise ValueError("candidate_experiment_source_not_current")
            source_inputs = source_job, source_event, source_outbox
        action_service, request, decision_ref, _origin = (
            self._candidate_experiment_phase_action_context(
                phase,
                verified_origin=verified_origin if reuse_verified_origin else None,
                job_context=job_context,
            )
        )
        try:
            if verified_origin is None:
                from polisyos.runtime.quality.acquisition_unpriced_candidate_policy import (
                    verify_candidate_unpriced_experiment_policy_intent,
                )

                # Reuse only the immutable graph calculation. The same original
                # intent, current source-budget owner and selected policy gates
                # still execute at this history consumer.
                verify_candidate_unpriced_experiment_policy_intent(
                    control_service=action_service.control_service,
                    closure=_origin,
                    scope=_origin.policy_scope,
                    policy_ref=_origin.policy_ref,
                    require_current=False,
                )
                history = action_service.load_candidate_experiment_decision_history(
                    tenant_id=phase.tenant_id,
                    cell_id=phase.cell_id,
                    run_id=phase.run_id,
                    route_id=phase.route_id,
                    request=request,
                    job_id=phase.job_id,
                    decision_ref=decision_ref,
                    verified_origin=_origin,
                    verified_source_inputs=source_inputs,
                )
            else:
                # The caller already verified this exact source prefix. Reuse
                # its historical PA2 inputs, never a live permit.
                if (
                    phase.action_generation
                    != len(verified_origin.candidate_terminal_history_chain) + 1
                ):
                    raise ValueError("candidate_experiment_phase_prefix_mismatch")
                provider = action_service._authority_provider
                history = provider.load_candidate_experiment_decision_history(
                    origin=verified_origin,
                    request=request,
                    job_id=phase.job_id,
                    decision_ref=decision_ref,
                )
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise ValueError("candidate_experiment_pa2_decision_not_verified") from exc
        _require_candidate_experiment_phase_history_historical(
            history=history, decision_ref=decision_ref
        )

    def _verify_candidate_experiment_live_authority(
        self, phase: AcquisitionCandidateExperimentPhaseReceipt
    ) -> None:
        """Reopen current PA2/DS9 permission before a phase head may advance."""
        from polisyos.runtime.quality.agent_action_authority import (
            CANDIDATE_EXPERIMENT_ACTION_KIND,
        )

        job_context = self._candidate_experiment_phase_job_context(phase)
        reuse_context = self._candidate_experiment_reuse_context_from_job(
            phase, job_context=job_context
        )
        if reuse_context is not None:
            action_service, selection, decision_ref, _origin, _payload_ref = reuse_context
            from polisyos.runtime.quality.acquisition_evaluation import (
                _candidate_model_values_same,
            )
            from polisyos.runtime.quality.candidate_experiment_reuse import (
                CANDIDATE_EXPERIMENT_REUSE_ACTION_KIND,
                candidate_experiment_reuse_action_tuple,
            )

            admission = self._require_candidate_experiment_running_admission(phase)
            operation, invocation, intent = candidate_experiment_reuse_action_tuple(selection)
            proof = object()

            def _verify_only(supplied: object) -> object:
                if not _candidate_model_values_same(supplied, invocation):
                    raise ValueError("candidate_experiment_reuse_invocation_mismatch")
                return proof

            try:
                gateway = action_service._authority_provider.for_candidate_experiment_reuse_job(
                    selection=selection, decision_ref=decision_ref, effect_handler=_verify_only
                )
                persisted = gateway.load_persisted_decision(decision_ref)
                permitted = gateway.execute_bound_effect(
                    operation=operation, invocation=invocation, intent=intent, persisted=persisted
                )
                fresh_admission = self._require_candidate_experiment_running_admission(phase)
            except (OSError, RuntimeError, TypeError, ValueError) as exc:
                raise ValueError(
                    "candidate_experiment_reuse_live_authority_not_established"
                ) from exc
            permission = persisted.decision.permission_snapshot
            if (
                str(persisted.write_result.cas_ref.artifact_id) != decision_ref
                or persisted.decision.outcome != "allowed"
                or persisted.decision.action_kind != CANDIDATE_EXPERIMENT_REUSE_ACTION_KIND
                or permission is None
                or permission.subject != admission.scope.actor_subject
                or permission.subject != admission.job.submitted_by
                or not fresh_admission.same_execution_identity(admission)
                or permitted is not proof
            ):
                raise ValueError("candidate_experiment_reuse_live_authority_not_established")
            return

        action_service, request, decision_ref, _origin = (
            self._candidate_experiment_phase_action_context(phase, job_context=job_context)
        )

        def _no_effect(_invocation: object) -> object:
            raise RuntimeError("candidate experiment phase persistence cannot execute an effect")

        try:
            gateway = action_service.replay_candidate_experiment_authority(
                tenant_id=phase.tenant_id,
                cell_id=phase.cell_id,
                run_id=phase.run_id,
                route_id=phase.route_id,
                request=request,
                job_id=phase.job_id,
                decision_ref=decision_ref,
                effect_handler=_no_effect,
            )
            persisted = gateway.load_persisted_decision(decision_ref)
            operation, invocation, intent = action_service._candidate_experiment_action_tuple(
                _origin, request
            )
            gateway.verify_bound_authorization(
                operation=operation, invocation=invocation, intent=intent, persisted=persisted
            )
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise ValueError("candidate_experiment_live_authority_not_established") from exc
        if (
            str(persisted.write_result.cas_ref.artifact_id) != decision_ref
            or persisted.decision.outcome != "allowed"
            or persisted.decision.action_kind != CANDIDATE_EXPERIMENT_ACTION_KIND
        ):
            raise ValueError("candidate_experiment_live_authority_not_established")

    def _verify_candidate_experiment_prejob_live_authority(
        self,
        phase: AcquisitionCandidateExperimentPhaseReceipt,
        request: object,
    ) -> tuple[VerifiedCandidateExperimentOrigin, AcquisitionActionService] | None:
        """Verify prejob PA2/DS9 and return the checked origin and its owner."""
        from polisyos.runtime.quality.candidate_experiment_reuse import (
            CandidateExperimentReuseActionSelection,
        )

        if type(request) is CandidateExperimentReuseActionSelection:
            self._verify_candidate_experiment_reuse_prejob_live_authority(phase, request)
            return None
        from polisyos.runtime.http.services.acquisition_action_service import (
            AcquisitionActionService,
            CandidateExperimentRouteMutationRequest,
        )
        from polisyos.runtime.http.services.acquisition_authority_provider import (
            ProductionAcquisitionAuthorityProvider,
        )
        from polisyos.runtime.quality.acquisition_evaluation import (
            _candidate_model_values_same,
            _candidate_ref_same,
        )
        from polisyos.runtime.quality.agent_action_authority import (
            CANDIDATE_EXPERIMENT_ACTION_KIND,
        )

        if type(request) is not CandidateExperimentRouteMutationRequest:
            raise ValueError("candidate_experiment_request_untyped")
        try:
            source_job = self._control_store.get_job(phase.source_job_id)
            source_event = self._control_store.get_job_created_event_payload(phase.source_job_id)
            source_outbox = self._control_store.get_job_created_outbox_event(phase.source_job_id)
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise ValueError("candidate_experiment_source_not_current") from exc
        if source_job is None or source_event is None or source_outbox is None:
            raise ValueError("candidate_experiment_source_not_current")
        source_inputs = source_job, source_event, source_outbox
        try:
            origin = self._resolve_candidate_experiment_source(
                tenant_id=phase.tenant_id,
                cell_id=phase.cell_id,
                run_id=phase.run_id,
            )
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise ValueError("candidate_experiment_source_not_current") from exc
        if (
            (phase.tenant_id, phase.cell_id, phase.run_id, phase.source_job_id)
            != (origin.tenant_id, origin.cell_id, origin.run_id, origin.source_job_id)
            or phase.route_id != origin.route_id
            or phase.source_payload_ref != origin.source_payload_ref
            or phase.capability_manifest_ref != origin.capability_manifest_ref
            or phase.request_content_hash != origin.request_content_hash
            or not _candidate_model_values_same(phase.policy_scope, origin.policy_scope)
            or not _candidate_ref_same(phase.policy_ref, origin.policy_ref)
            or not _candidate_model_values_same(
                phase.voi_decision, origin.source_cycle.voi_decision
            )
        ):
            raise ValueError("candidate_experiment_phase_source_identity_mismatch")
        control_service = getattr(self._core_source_resolver, "__self__", None)
        handler = getattr(control_service, "_acquisition_job_handler", None)
        action_service = getattr(handler, "__self__", None)
        if (
            type(control_service) is not ControlPlaneService
            or type(action_service) is not AcquisitionActionService
        ):
            raise ValueError("candidate_experiment_authority_owner_not_composed")
        provider = action_service._authority_provider
        if (
            action_service.control_service is not control_service
            or type(provider) is not ProductionAcquisitionAuthorityProvider
        ):
            raise ValueError("candidate_experiment_authority_owner_not_composed")
        decision_ref = str(phase.authority_decision_ref.artifact_id)
        origin = action_service._candidate_experiment_origin_for_request(
            tenant_id=phase.tenant_id,
            cell_id=phase.cell_id,
            run_id=phase.run_id,
            request=request,
            require_current=True,
        )
        expected_job_id = action_service._candidate_experiment_job_id(origin, request)
        if (
            request.route_id != phase.route_id
            or phase.job_id != expected_job_id
            or phase.action_generation != len(origin.candidate_terminal_history_chain) + 1
            or phase.authority_decision_ref.kind
            != "runtime_quality.agent_action_authority_decision"
        ):
            raise ValueError("candidate_experiment_phase_action_binding_mismatch")
        try:
            history = action_service.load_candidate_experiment_decision_history(
                tenant_id=phase.tenant_id,
                cell_id=phase.cell_id,
                run_id=phase.run_id,
                route_id=phase.route_id,
                request=request,
                job_id=phase.job_id,
                decision_ref=decision_ref,
                verified_origin=origin,
                verified_source_inputs=source_inputs,
            )
            current_origin = action_service._revalidate_candidate_experiment_execute_origin(
                origin=origin,
                request=request,
                expected_head=origin.current_action_head,
            )
            if action_service._authority_provider is not provider:
                raise ValueError("candidate_experiment_authority_owner_not_composed")
            gateway = provider.for_candidate_experiment_job(
                origin=current_origin,
                request=request,
                job_id=phase.job_id,
                decision_ref=decision_ref,
                effect_handler=lambda _invocation: (_ for _ in ()).throw(
                    RuntimeError("candidate_experiment_phase_preparation_has_no_effect")
                ),
            )
            persisted = gateway.load_persisted_decision(decision_ref)
            operation, invocation, intent = action_service._candidate_experiment_action_tuple(
                current_origin, request
            )
            gateway.verify_bound_authorization(
                operation=operation, invocation=invocation, intent=intent, persisted=persisted
            )
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise ValueError("candidate_experiment_live_authority_not_established") from exc
        if (
            history.current_authority != "not_revalidated"
            or history.decision_ref != decision_ref
            or decision_ref != "sha256:" + history.payload_sha256
            or history.decision.outcome != "allowed"
            or history.decision.action_kind != CANDIDATE_EXPERIMENT_ACTION_KIND
            or persisted.decision != history.decision
            or str(persisted.write_result.cas_ref.artifact_id) != decision_ref
        ):
            raise ValueError("candidate_experiment_live_authority_not_established")
        return current_origin, action_service

    def _verify_candidate_experiment_reuse_prejob_live_authority(
        self,
        phase: AcquisitionCandidateExperimentPhaseReceipt,
        selection: CandidateExperimentReuseActionSelection,
    ) -> None:
        """Reopen predecessor and live PA2 before preparing a reuse job."""
        from polisyos.runtime.http.services.acquisition_action_service import (
            AcquisitionActionService,
        )
        from polisyos.runtime.http.services.acquisition_authority_provider import (
            ProductionAcquisitionAuthorityProvider,
        )
        from polisyos.runtime.quality.acquisition_evaluation import (
            _candidate_model_values_same,
            _candidate_ref_same,
        )
        from polisyos.runtime.quality.acquisition_route_loop import AcquisitionRouteLoop
        from polisyos.runtime.quality.agent_action_authority import (
            AuthenticatedAgentActionDecisionHistory,
        )
        from polisyos.runtime.quality.candidate_experiment_reuse import (
            CANDIDATE_EXPERIMENT_REUSE_ACTION_KIND,
            CandidateExperimentReuseActionSelection,
            candidate_experiment_reuse_action_tuple,
            resolve_candidate_experiment_reuse_action_selection,
        )

        if type(selection) is not CandidateExperimentReuseActionSelection:
            raise ValueError("candidate_experiment_reuse_selection_untyped")
        service = getattr(self._core_source_resolver, "__self__", None)
        handler = getattr(service, "_acquisition_job_handler", None)
        action_service = getattr(handler, "__self__", None)
        if (
            type(service) is not ControlPlaneService
            or type(action_service) is not AcquisitionActionService
            or action_service.control_service is not service
            or service._control_store is not self._control_store
            or service._artifact_store is not self._artifact_store
            or service._diagnostic_event_log is not self._event_log
            or service.acquisition_route_sink is not self
            or type(action_service._authority_provider)
            is not ProductionAcquisitionAuthorityProvider
        ):
            raise ValueError("candidate_experiment_authority_owner_not_composed")
        try:
            selected = resolve_candidate_experiment_reuse_action_selection(
                control_service=service,
                tenant_id=phase.tenant_id,
                cell_id=phase.cell_id,
                run_id=phase.run_id,
                request=selection.request,
            )
            origin = AcquisitionRouteLoop(
                control_store=self._control_store,
                artifact_store=self._artifact_store,
                event_log=self._event_log,
                core_source_resolver=self._core_source_resolver,
                tenant_id=phase.tenant_id,
                cell_id=phase.cell_id,
                action_outcome_reader=self,
            ).resolve_candidate_experiment_predecessor_origin(
                run_id=phase.run_id,
                predecessor_terminal_ref=selection.predecessor_terminal_ref,
                expected_action_generation=selection.action_generation,
            )
            self._candidate_experiment_phase_origin(phase, verified_origin=origin)
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise ValueError("candidate_experiment_reuse_predecessor_not_established") from exc
        if (
            not _candidate_model_values_same(selected, selection)
            or phase.receipt_phase != "requested"
            or phase.predecessor_receipt_ref is not None
            or phase.action_generation != selection.action_generation
            or phase.job_id != selection.action_job_id
            or phase.route_id != selection.route_id
            or not _candidate_model_values_same(phase.policy_scope, selection.policy_scope)
            or not _candidate_ref_same(phase.policy_ref, selection.policy_ref)
        ):
            raise ValueError("candidate_experiment_reuse_prejob_selection_mismatch")
        decision_ref = str(phase.authority_decision_ref.artifact_id)
        decision_manifest = read_core_manifest_profile(
            self._artifact_store, phase.authority_decision_ref
        )[0]
        if (
            decision_manifest.kind != "runtime_quality.agent_action_authority_decision"
            or decision_manifest.media_type != "application/json"
            or decision_manifest.artifact_schema is None
            or decision_manifest.artifact_schema.name
            != "polisyos.runtime.AgentActionAuthorityDecision"
            or not _same_selected_artifact_ref(
                artifact_ref_for_manifest(decision_manifest), phase.authority_decision_ref
            )
        ):
            raise ValueError("candidate_experiment_pa2_decision_profile_mismatch")
        operation, invocation, intent = candidate_experiment_reuse_action_tuple(selection)
        proof = object()

        def _verify_only(supplied: object) -> object:
            if not _candidate_model_values_same(supplied, invocation):
                raise ValueError("candidate_experiment_reuse_invocation_mismatch")
            return proof

        provider = action_service._authority_provider
        try:
            history = provider.load_candidate_experiment_reuse_decision_history(
                selection=selection, decision_ref=decision_ref
            )
            gateway = provider.for_candidate_experiment_reuse_job(
                selection=selection, decision_ref=decision_ref, effect_handler=_verify_only
            )
            persisted = gateway.load_persisted_decision(decision_ref)
            permitted = gateway.execute_bound_effect(
                operation=operation, invocation=invocation, intent=intent, persisted=persisted
            )
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise ValueError("candidate_experiment_reuse_live_authority_not_established") from exc
        if (
            type(history) is not AuthenticatedAgentActionDecisionHistory
            or history.current_authority != "not_revalidated"
            or history.decision_ref != decision_ref
            or decision_ref != f"sha256:{history.payload_sha256}"
            or not history.durable_event_id
            or not history.signer_identity
            or history.decision.outcome != "allowed"
            or history.decision.action_kind != CANDIDATE_EXPERIMENT_REUSE_ACTION_KIND
            or persisted.decision != history.decision
            or str(persisted.write_result.cas_ref.artifact_id) != decision_ref
            or permitted is not proof
        ):
            raise ValueError("candidate_experiment_reuse_live_authority_not_established")

    @staticmethod
    def _prepared_experiment_phase_publication(
        phase: AcquisitionCandidateExperimentPhaseReceipt,
        request: object,
        *,
        receipt_ref: str,
        receipt_manifest_profile_sha256: str,
        durable_event_id: str,
    ) -> _PreparedAcquisitionActionHeadPublication:
        """Create the typed SQL-only continuation of a fully read-back phase."""
        from polisyos.runtime.http.services.acquisition_action_service import (
            CandidateExperimentRouteMutationRequest,
        )
        from polisyos.runtime.quality.candidate_experiment_reuse import (
            CANDIDATE_EXPERIMENT_REUSE_ACTION_KIND,
            CandidateExperimentReuseActionSelection,
        )

        if type(request) is CandidateExperimentReuseActionSelection:
            action_kind = CANDIDATE_EXPERIMENT_REUSE_ACTION_KIND
            request_value = request.request
            previous = request.predecessor_terminal_ref
        elif type(request) is CandidateExperimentRouteMutationRequest:
            action_kind = "runtime.evidence.acquisition.candidate_experiment.execute"
            request_value = request
            previous = request.replay_pins.predecessor_terminal_ref
        else:
            raise ValueError("candidate_experiment_request_untyped")
        return _PreparedAcquisitionActionHeadPublication(
            tenant_id=phase.tenant_id,
            cell_id=phase.cell_id,
            run_id=phase.run_id,
            source_job_id=phase.source_job_id,
            route_id=phase.route_id,
            action_generation=phase.action_generation,
            job_id=phase.job_id,
            action_kind=action_kind,
            request_json=json.dumps(
                request_value.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
            ),
            decision_ref=str(phase.authority_decision_ref.artifact_id),
            payload_ref=None,
            receipt_ref=receipt_ref,
            receipt_sha256=receipt_ref,
            receipt_manifest_profile_sha256=receipt_manifest_profile_sha256,
            durable_event_id=durable_event_id,
            coarse_phase=phase.coarse_phase,
            receipt_phase="requested",
            recovery_state=phase.recovery_state,
            predecessor_receipt_ref=phase.predecessor_receipt_ref,
            expected_head_generation=0,
            expected_previous_terminal_ref=(
                str(previous.artifact_id) if previous is not None else None
            ),
            expected_previous_terminal_manifest_profile_sha256=(
                previous.manifest_profile_sha256 if previous is not None else None
            ),
        )

    def _candidate_experiment_phase_origin(
        self,
        phase: AcquisitionCandidateExperimentPhaseReceipt,
        *,
        verified_origin: VerifiedCandidateExperimentOrigin | None = None,
    ) -> VerifiedCandidateExperimentOrigin:
        """Join a phase to the exact source origin without asserting action authority."""
        if verified_origin is None:
            try:
                origin = self._resolve_candidate_experiment_source(
                    tenant_id=phase.tenant_id,
                    cell_id=phase.cell_id,
                    run_id=phase.run_id,
                )
            except (OSError, RuntimeError, TypeError, ValueError) as exc:
                raise ValueError("candidate_experiment_source_not_current") from exc
        elif (
            type(verified_origin) is VerifiedCandidateExperimentOrigin
            and verified_origin.schema_version == "polisyos.runtime.candidate_experiment_origin.v1"
        ):
            origin = verified_origin
        else:
            raise ValueError("candidate_experiment_source_not_current")
        _require_candidate_experiment_phase_origin_historical(phase=phase, origin=origin)
        return origin

    def _candidate_experiment_phase_job_context(
        self,
        phase: AcquisitionCandidateExperimentPhaseReceipt,
    ) -> tuple[ControlJobRecord, ArtifactRef, dict[str, Any], AcquisitionActionService]:
        """Reopen the immutable action job and canonical selected payload view."""
        from polisyos.runtime.http.services.acquisition_action_service import (
            AcquisitionActionService,
        )
        from polisyos.runtime.http.services.acquisition_authority_provider import (
            ProductionAcquisitionAuthorityProvider,
        )

        control_service = getattr(self._core_source_resolver, "__self__", None)
        if type(control_service) is not ControlPlaneService:
            raise ValueError("candidate_experiment_control_service_owner_missing")
        job, payload_ref, payload = _read_candidate_experiment_phase_job_historical(
            artifact_store=self._artifact_store,
            get_job=self._control_store.get_job,
            reconcile_created_envelope=self._control_store._reconcile_control_job_creation_envelope,
            phase=phase,
        )
        handler = getattr(control_service, "_acquisition_job_handler", None)
        action_service = getattr(handler, "__self__", None)
        if (
            type(action_service) is not AcquisitionActionService
            or action_service.control_service is not control_service
            or type(action_service._authority_provider)
            is not ProductionAcquisitionAuthorityProvider
        ):
            raise ValueError("candidate_experiment_authority_owner_not_composed")
        return job, payload_ref, payload, action_service

    def _candidate_experiment_phase_action_context(
        self,
        phase: AcquisitionCandidateExperimentPhaseReceipt,
        *,
        verified_origin: VerifiedCandidateExperimentOrigin | None = None,
        history_prefix: _CandidateExperimentHistoryPrefix | None = None,
        job_context: tuple[ControlJobRecord, ArtifactRef, dict[str, Any], AcquisitionActionService]
        | None = None,
    ) -> tuple[
        AcquisitionActionService,
        CandidateExperimentRouteMutationRequest,
        str,
        VerifiedCandidateExperimentOrigin,
    ]:
        """Resolve the exact source and typed acquisition request from its action job."""
        _job, _payload_ref, payload, action_service = (
            job_context or self._candidate_experiment_phase_job_context(phase)
        )
        request, decision_ref = _read_candidate_experiment_request_historical(
            phase=phase, payload=payload
        )
        if history_prefix is not None and verified_origin is not None:
            raise ValueError("candidate_experiment_history_prefix_origin_conflict")
        if verified_origin is None:
            # The immutable job and the selected phase identify this historic
            # request. Reopen its exact earlier prefix before checking the
            # original signed decision; no current permit is inferred here.
            verified_origin = action_service._candidate_experiment_origin_for_request(
                tenant_id=phase.tenant_id,
                cell_id=phase.cell_id,
                run_id=phase.run_id,
                request=request,
                require_current=False,
                **({} if history_prefix is None else {"history_prefix": history_prefix}),
            )
        else:
            verified_origin = action_service._reconcile_candidate_experiment_request_origin(
                tenant_id=phase.tenant_id,
                cell_id=phase.cell_id,
                run_id=phase.run_id,
                request=request,
                origin=verified_origin,
                require_current=False,
            )
        origin = self._candidate_experiment_phase_origin(phase, verified_origin=verified_origin)
        if not callable(
            getattr(action_service, "load_candidate_experiment_decision_history", None)
        ) or not callable(getattr(action_service, "replay_candidate_experiment_authority", None)):
            raise ValueError("candidate_experiment_authority_owner_not_composed")
        return action_service, request, decision_ref, origin

    def _candidate_experiment_reuse_phase_action_context(
        self,
        phase: AcquisitionCandidateExperimentPhaseReceipt,
        *,
        candidate_selection: CandidateExperimentReuseActionSelection,
        verified_origin: VerifiedCandidateExperimentOrigin,
        expected_control_payload_ref: ArtifactRef | None = None,
        job_context: tuple[ControlJobRecord, ArtifactRef, dict[str, Any], AcquisitionActionService]
        | None = None,
    ) -> tuple[AcquisitionActionService, CandidateExperimentReuseActionSelection, str]:
        """Authenticate one historical reuse request without granting live authority.

        The candidate selection may originate in an occurrence; it is accepted
        only after the immutable job, selected predecessor and signed PA2/DS9
        decision are independently joined. The caller supplies an already
        replayed predecessor origin, avoiding a fold of this terminal itself.
        """
        from polisyos.runtime.quality.acquisition_evaluation import (
            AcquisitionSelectedEvaluation,
            CandidateExperimentTerminalHistory,
            ResolvedAcquisitionEvaluation,
            _candidate_model_values_same,
            _candidate_ref_same,
        )
        from polisyos.runtime.quality.agent_action_authority import (
            AuthenticatedAgentActionDecisionHistory,
        )
        from polisyos.runtime.quality.candidate_experiment_reuse import (
            CANDIDATE_EXPERIMENT_REUSE_ACTION_KIND,
            CandidateExperimentReuseActionRequest,
            CandidateExperimentReuseActionSelection,
        )

        if (
            type(phase) is not AcquisitionCandidateExperimentPhaseReceipt
            or phase.receipt_phase not in {"requested", "executing"}
            or type(candidate_selection) is not CandidateExperimentReuseActionSelection
            or type(verified_origin) is not VerifiedCandidateExperimentOrigin
        ):
            raise ValueError("candidate_experiment_reuse_phase_context_untyped")
        selection = CandidateExperimentReuseActionSelection.model_validate(
            candidate_selection.model_dump(mode="python")
        )
        origin = self._candidate_experiment_phase_origin(phase, verified_origin=verified_origin)
        job, payload_ref, payload, action_service = (
            job_context or self._candidate_experiment_phase_job_context(phase)
        )
        service = action_service.control_service
        if (
            service._control_store is not self._control_store
            or service._artifact_store is not self._artifact_store
            or service._diagnostic_event_log is not self._event_log
            or service.acquisition_route_sink is not self
        ):
            raise ValueError("candidate_experiment_reuse_control_owner_not_composed")
        if expected_control_payload_ref is not None and not _same_selected_artifact_ref(
            payload_ref, expected_control_payload_ref
        ):
            raise ValueError("candidate_experiment_reuse_job_payload_profile_mismatch")
        manifest = read_core_manifest_profile(self._artifact_store, payload_ref)[0]
        if manifest.artifact_schema is None or manifest.artifact_schema.version != "1.0":
            raise ValueError("candidate_experiment_reuse_job_payload_schema_mismatch")
        try:
            scope, _manifest_ref = self._control_store._reconcile_control_job_creation_envelope(job)
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise ValueError("candidate_experiment_reuse_job_scope_not_established") from exc
        if (
            scope.status != "established"
            or scope.actor_authenticated is not True
            or not scope.actor_subject
            or scope.tenant_id != phase.tenant_id
            or scope.cell_id != phase.cell_id
        ):
            raise ValueError("candidate_experiment_reuse_job_scope_not_established")
        request = CandidateExperimentReuseActionRequest.model_validate(payload.get("request"))
        stored_selection = CandidateExperimentReuseActionSelection.model_validate(
            payload.get("reuse_selection")
        )
        if (
            payload.get("action_kind") != CANDIDATE_EXPERIMENT_REUSE_ACTION_KIND
            or request != selection.request
            or not _candidate_model_values_same(stored_selection, selection)
            or (selection.tenant_id, selection.cell_id, selection.run_id, selection.source_job_id)
            != (phase.tenant_id, phase.cell_id, phase.run_id, phase.source_job_id)
            or selection.route_id != phase.route_id
            or selection.source_payload_ref != phase.source_payload_ref
            or selection.request_content_hash != phase.request_content_hash
            or selection.action_generation != phase.action_generation
            or selection.action_job_id != phase.job_id
            or not _candidate_model_values_same(selection.policy_scope, phase.policy_scope)
            or not _candidate_ref_same(selection.policy_ref, phase.policy_ref)
        ):
            raise ValueError("candidate_experiment_reuse_job_selection_mismatch")
        prior_chain = origin.candidate_terminal_history_chain
        if (
            not prior_chain
            or len(prior_chain) + 1 != phase.action_generation
            or type(prior_chain[-1]) is not CandidateExperimentTerminalHistory
        ):
            raise ValueError("candidate_experiment_reuse_prior_history_not_established")
        prior = prior_chain[-1]
        if (
            type(prior.terminal)
            not in {
                AcquisitionCandidateExperimentTerminalReceipt,
                AcquisitionCandidateExperimentTerminalReceiptV2,
            }
            or prior.head.action_generation != selection.predecessor_action_generation
            or prior.head.receipt_phase != "terminal"
            or prior.head.receipt_ref != str(prior.terminal_ref.artifact_id)
            or prior.head.receipt_manifest_profile_sha256
            != prior.terminal_ref.manifest_profile_sha256
            or prior.terminal.action_generation != prior.head.action_generation
            or prior.terminal.terminal_outcome == "candidate_blocked"
            or not _candidate_ref_same(prior.terminal_ref, selection.predecessor_terminal_ref)
            or not _candidate_ref_same(
                prior.terminal.candidate_action_ref, selection.predecessor_action_ref
            )
            or not _candidate_ref_same(prior.action.candidate_source_ref, selection.source_ref)
        ):
            raise ValueError("candidate_experiment_reuse_prior_selection_mismatch")
        prior_evaluation = (
            prior.reentry_evaluation
            if prior.terminal.terminal_outcome == "candidate_reentry_completed"
            else prior.evaluation
        )
        if (
            type(prior_evaluation) is not ResolvedAcquisitionEvaluation
            or type(prior_evaluation.selected) is not AcquisitionSelectedEvaluation
            or prior.terminal.selected_evaluation is None
            or prior.terminal.selected_basis_ref is None
            or not _candidate_model_values_same(
                prior.terminal.selected_evaluation,
                prior_evaluation.selected.model_copy(
                    update={"basis_ref": prior.terminal.selected_basis_ref}
                ),
            )
            or not _candidate_ref_same(
                prior.terminal.selected_evaluation_witness_ref,
                prior_evaluation.selected.n5_execution_ref,
            )
            or not _candidate_ref_same(
                prior_evaluation.selected.n5_input_ref, selection.n5_input_ref
            )
            or not _candidate_ref_same(
                prior_evaluation.selected.n5_execution_ref, selection.n5_execution_ref
            )
            or not _candidate_ref_same(
                prior_evaluation.selected.n5_result_ref, selection.n5_result_ref
            )
        ):
            raise ValueError("candidate_experiment_reuse_prior_evaluation_mismatch")
        decision_ref = cast("str", payload["decision_ref"])
        try:
            history = (
                action_service._authority_provider.load_candidate_experiment_reuse_decision_history(
                    selection=selection, decision_ref=decision_ref
                )
            )
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise ValueError("candidate_experiment_reuse_pa2_decision_not_verified") from exc
        if (
            type(history) is not AuthenticatedAgentActionDecisionHistory
            or history.current_authority != "not_revalidated"
            or history.decision_ref != decision_ref
            or decision_ref != f"sha256:{history.payload_sha256}"
            or not history.durable_event_id
            or not history.signer_identity
            or history.decision.outcome != "allowed"
            or history.decision.action_kind != CANDIDATE_EXPERIMENT_REUSE_ACTION_KIND
        ):
            raise ValueError("candidate_experiment_reuse_pa2_decision_not_authorized")
        return action_service, selection, decision_ref

    def _candidate_experiment_reuse_context_from_job(
        self,
        phase: AcquisitionCandidateExperimentPhaseReceipt,
        *,
        verified_origin: VerifiedCandidateExperimentOrigin | None = None,
        job_context: tuple[ControlJobRecord, ArtifactRef, dict[str, Any], AcquisitionActionService]
        | None = None,
    ) -> (
        tuple[
            AcquisitionActionService,
            CandidateExperimentReuseActionSelection,
            str,
            VerifiedCandidateExperimentOrigin,
            ArtifactRef,
        ]
        | None
    ):
        """Select the distinct reuse history using only the immutable job and prior prefix."""
        from polisyos.runtime.quality.acquisition_route_loop import AcquisitionRouteLoop
        from polisyos.runtime.quality.candidate_experiment_reuse import (
            CANDIDATE_EXPERIMENT_REUSE_ACTION_KIND,
            CandidateExperimentReuseActionSelection,
        )

        context = job_context or self._candidate_experiment_phase_job_context(phase)
        _job, payload_ref, payload, _action_service = context
        if payload.get("action_kind") != CANDIDATE_EXPERIMENT_REUSE_ACTION_KIND:
            return None
        selection = CandidateExperimentReuseActionSelection.model_validate(
            payload.get("reuse_selection")
        )
        origin = verified_origin
        if origin is None:
            origin = AcquisitionRouteLoop(
                control_store=self._control_store,
                artifact_store=self._artifact_store,
                event_log=self._event_log,
                core_source_resolver=self._core_source_resolver,
                tenant_id=phase.tenant_id,
                cell_id=phase.cell_id,
                action_outcome_reader=self,
            ).resolve_candidate_experiment_predecessor_origin(
                run_id=phase.run_id,
                predecessor_terminal_ref=selection.predecessor_terminal_ref,
                expected_action_generation=selection.action_generation,
            )
        action_service, selection, decision_ref = (
            self._candidate_experiment_reuse_phase_action_context(
                phase,
                candidate_selection=selection,
                verified_origin=origin,
                expected_control_payload_ref=payload_ref,
                job_context=context,
            )
        )
        return action_service, selection, decision_ref, origin, payload_ref

    def _resolve_candidate_experiment_source(
        self, *, tenant_id: str, cell_id: str, run_id: str
    ) -> VerifiedCandidateExperimentOrigin:
        """Resolve source and policy through the exact ControlPlaneService owner."""
        from polisyos.runtime.quality.acquisition_route_loop import AcquisitionRouteLoop

        control_service = getattr(self._core_source_resolver, "__self__", None)
        if type(control_service) is not ControlPlaneService:
            raise ValueError("candidate_experiment_control_service_owner_missing")
        return AcquisitionRouteLoop(
            control_store=self._control_store,
            artifact_store=self._artifact_store,
            event_log=self._event_log,
            core_source_resolver=self._core_source_resolver,
            tenant_id=tenant_id,
            cell_id=cell_id,
            action_outcome_reader=self,
        )._resolve_candidate_experiment_source(run_id=run_id)

    def _candidate_experiment_fold_source(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        source_job_id: str,
        route_id: str,
        historical_source: _HistoricalCandidateExperimentTerminalSelection | None,
    ) -> VerifiedCandidateExperimentOrigin:
        """Resolve current use or exact terminal-anchored immutable evidence."""
        from polisyos.runtime.quality.acquisition_evaluation import (
            _candidate_ref_same,
        )
        from polisyos.runtime.quality.acquisition_route_loop import AcquisitionRouteLoop

        if historical_source is None:
            return self._resolve_candidate_experiment_source(
                tenant_id=tenant_id, cell_id=cell_id, run_id=run_id
            )
        if type(historical_source) is not _HistoricalCandidateExperimentTerminalSelection:
            raise ValueError("candidate_experiment_historical_source_untyped")
        head, ref = historical_source.head, historical_source.terminal_ref
        if type(head) is not AcquisitionActionHeadRecord:
            raise ValueError("candidate_experiment_historical_terminal_not_selected")
        expected = ArtifactRef(
            artifact_id=artifacts.ArtifactID.model_validate(head.receipt_ref),
            kind="runtime_quality.acquisition_route_loop_receipt",
            media_type="application/json",
            manifest_profile_sha256=head.receipt_manifest_profile_sha256,
        )
        scope = {
            "tenant_id": tenant_id,
            "cell_id": cell_id,
            "run_id": run_id,
            "source_job_id": source_job_id,
            "route_id": route_id,
        }
        if (
            head.receipt_phase != "terminal"
            or ref.manifest_profile_sha256 is None
            or not _candidate_ref_same(ref, expected)
            or (head.tenant_id, head.cell_id, head.run_id, head.source_job_id, head.route_id)
            != (tenant_id, cell_id, run_id, source_job_id, route_id)
            or self._control_store.get_acquisition_action_head(
                **scope, action_generation=head.action_generation
            )
            != head
        ):
            raise ValueError("candidate_experiment_historical_terminal_not_selected")
        loop = AcquisitionRouteLoop(
            control_store=self._control_store,
            artifact_store=self._artifact_store,
            event_log=self._event_log,
            core_source_resolver=self._core_source_resolver,
            tenant_id=tenant_id,
            cell_id=cell_id,
            action_outcome_reader=self,
        )
        # This existing owner reopens the selected profile and durable event,
        # verifies exact owner composition, and never infers a current grant.
        receipt = loop._selected_candidate_experiment_receipt(head)
        if type(receipt) not in {
            AcquisitionCandidateExperimentTerminalReceipt,
            AcquisitionCandidateExperimentTerminalReceiptV2,
        }:
            raise ValueError("candidate_experiment_historical_terminal_untyped")
        origin = loop._resolve_candidate_experiment_source(
            run_id=run_id, historical_policy_ref=receipt.policy_ref
        )
        if (
            origin.tenant_id,
            origin.cell_id,
            origin.run_id,
            origin.source_job_id,
            origin.route_id,
        ) != (tenant_id, cell_id, run_id, source_job_id, route_id) or not _candidate_ref_same(
            origin.policy_ref, receipt.policy_ref
        ):
            raise ValueError("candidate_experiment_historical_source_mismatch")
        return origin

    def _verified_candidate_experiment_phase_chain(
        self,
        head: AcquisitionActionHeadRecord,
        *,
        verified_origin: VerifiedCandidateExperimentOrigin | None = None,
        reuse_verified_origin: bool = False,
        candidate_reuse_selection: CandidateExperimentReuseActionSelection | None = None,
        expected_control_payload_ref: ArtifactRef | None = None,
    ) -> tuple[VerifiedAcquisitionActionPhase, ...]:
        """Replay one exact in-flight experiment phase chain from its current head."""
        chain = _read_candidate_experiment_phase_chain_historical(
            artifact_store=self._artifact_store,
            event_log=self._event_log,
            get_head_by_receipt=self._control_store.get_acquisition_action_head_by_receipt,
            head=head,
        )
        first = chain[0]
        receipt = chain[-1].receipt
        if candidate_reuse_selection is None:
            for binding in chain:
                if binding is first or binding.receipt.receipt_phase == "authorization_refreshed":
                    self._verify_candidate_experiment_phase_owner(
                        binding.receipt,
                        verified_origin=verified_origin,
                        reuse_verified_origin=reuse_verified_origin,
                    )
            if expected_control_payload_ref is not None:
                raise ValueError("candidate_experiment_reuse_selection_missing")
            self._verify_candidate_experiment_phase_owner(
                receipt,
                verified_origin=verified_origin,
                reuse_verified_origin=reuse_verified_origin,
            )
        else:
            if verified_origin is None or not reuse_verified_origin:
                raise ValueError("candidate_experiment_reuse_prior_origin_missing")
            self._candidate_experiment_reuse_phase_action_context(
                receipt,
                candidate_selection=candidate_reuse_selection,
                verified_origin=verified_origin,
                expected_control_payload_ref=expected_control_payload_ref,
            )
        return chain

    @_receipt_verification_scoped
    def verify_action_head(
        self, head: AcquisitionActionHeadRecord
    ) -> VerifiedAcquisitionActionOutcome:
        """Verify a head with an independently reopened source and a fresh head read."""
        return self._verify_action_head_with_origin(head)

    def _verify_action_head_with_origin(
        self,
        head: AcquisitionActionHeadRecord,
        *,
        verified_origin: VerifiedCandidateExperimentOrigin | None = None,
        history_prefix: _CandidateExperimentHistoryPrefix | None = None,
    ) -> VerifiedAcquisitionActionOutcome:
        """Verify one head, optionally reusing the caller's source inside a fenced fold."""
        if verified_origin is not None and (
            type(verified_origin) is not VerifiedCandidateExperimentOrigin
            or verified_origin.schema_version != "polisyos.runtime.candidate_experiment_origin.v1"
            or (
                verified_origin.tenant_id,
                verified_origin.cell_id,
                verified_origin.run_id,
                verified_origin.source_job_id,
                verified_origin.route_id,
            )
            != (
                head.tenant_id,
                head.cell_id,
                head.run_id,
                head.source_job_id,
                head.route_id,
            )
        ):
            raise ValueError("candidate_experiment_action_source_scope_mismatch")
        if history_prefix is not None:
            from polisyos.runtime.quality.acquisition_evaluation_history import (
                _candidate_experiment_history_prefix_origin,
            )

            if (
                _candidate_experiment_history_prefix_origin(
                    history_prefix,
                    control_service=getattr(self._core_source_resolver, "__self__", None),
                    head=head,
                )
                is not verified_origin
            ):
                raise ValueError("candidate_experiment_history_prefix_origin_mismatch")
        current = self._control_store.get_acquisition_action_head(
            tenant_id=head.tenant_id,
            cell_id=head.cell_id,
            run_id=head.run_id,
            source_job_id=head.source_job_id,
            route_id=head.route_id,
            action_generation=head.action_generation,
        )
        if current != head:
            raise ValueError("acquisition_action_generation_head_changed")
        candidate_history = None
        candidate_experiment_history = None
        if head.receipt_manifest_profile_sha256 is not None:
            manifest = artifacts.resolve_manifest_by_profile(
                self._artifact_store, head.receipt_ref, head.receipt_manifest_profile_sha256
            )
            selected_ref = artifact_ref_for_manifest(manifest)
            schema = manifest.artifact_schema
            # This manifest discriminator selects a reader only. The chain
            # still checks the actual Native body, selected profile, and events.
            native_route = (
                schema is not None
                and (
                    (
                        manifest.kind == "runtime_quality.acquisition_route_phase_receipt"
                        and schema.name == "polisyos.runtime.AcquisitionRoutePhaseReceipt"
                        and schema.version in {"1.3", "1.4"}
                    )
                    or (
                        manifest.kind == "runtime_quality.acquisition_route_loop_receipt"
                        and schema.name == "polisyos.runtime.AcquisitionRouteLoopReceipt"
                        and schema.version == "1.2"
                    )
                )
                and any(item.role == "native_leaf_cost_profile" for item in manifest.inputs)
            )
            owner = getattr(self._core_source_resolver, "__self__", None)
            selected = (
                None
                if native_route
                else self._read_verified_action_phase(head.receipt_ref, selected_ref=selected_ref)
            )
            if selected is None:
                phase_chain = self._verified_action_phase_chain(
                    head, selected_terminal_ref=selected_ref
                )
            elif type(selected.receipt) is AcquisitionCandidateExperimentPhaseReceipt:
                phase_chain = self._verified_candidate_experiment_phase_chain(
                    head,
                    verified_origin=verified_origin,
                    reuse_verified_origin=verified_origin is not None,
                )
            elif type(selected.receipt) in {
                AcquisitionCandidateExperimentTerminalReceipt,
                AcquisitionCandidateExperimentTerminalReceiptV2,
            }:
                from polisyos.runtime.quality.acquisition_evaluation_history import (
                    _verify_candidate_experiment_terminal_history_generation,
                    verify_candidate_experiment_terminal_history,
                )

                if history_prefix is None:
                    candidate_experiment_history = verify_candidate_experiment_terminal_history(
                        control_service=owner, head=head, terminal_ref=selected_ref
                    )
                else:
                    candidate_experiment_history = (
                        _verify_candidate_experiment_terminal_history_generation(
                            control_service=owner,
                            head=head,
                            terminal_ref=selected_ref,
                            history_prefix=history_prefix,
                        )
                    )
                phase_chain = candidate_experiment_history.phase_chain
            elif type(
                selected.receipt
            ) is AcquisitionRouteLoopReceiptV2 or _native_acquisition_receipt_selected_inputs(
                selected.receipt
            ):
                phase_chain = self._verified_action_phase_chain(
                    head, selected_terminal_ref=selected_ref
                )
            else:
                from polisyos.runtime.quality.acquisition_evaluation_history import (
                    verify_candidate_terminal_history,
                )

                candidate_history = verify_candidate_terminal_history(
                    control_service=owner, head=head, terminal_ref=selected_ref
                )
                phase_chain = self._candidate_selected_terminal_chain(head, selected_ref)
        else:
            latest = self._read_verified_action_phase(head.receipt_ref)
            if type(latest.receipt) is AcquisitionCandidateExperimentPhaseReceipt:
                phase_chain = self._verified_candidate_experiment_phase_chain(head)
            else:
                phase_chain = self._verified_action_phase_chain(head)
        latest = phase_chain[-1]
        executing = next(
            (
                item
                for item in phase_chain
                if isinstance(
                    item.receipt,
                    (AcquisitionRoutePhaseReceipt, AcquisitionCandidateExperimentPhaseReceipt),
                )
                and item.receipt.receipt_phase == "executing"
            ),
            None,
        )
        selection = next(
            (
                item
                for item in phase_chain
                if isinstance(
                    item.receipt,
                    (AcquisitionRoutePhaseReceipt, AcquisitionCandidateExperimentPhaseReceipt),
                )
                and item.receipt.receipt_phase == "outcome_selected"
            ),
            None,
        )
        current = self._control_store.get_acquisition_action_head(
            tenant_id=head.tenant_id,
            cell_id=head.cell_id,
            run_id=head.run_id,
            source_job_id=head.source_job_id,
            route_id=head.route_id,
            action_generation=head.action_generation,
        )
        if current != head:
            raise ValueError("acquisition_action_generation_head_changed")
        executing_phase = (
            None if executing is None else _require_action_phase_receipt(executing.receipt)
        )
        selection_phase = (
            None
            if selection is None
            else _require_action_selection_phase_receipt(selection.receipt)
        )
        return VerifiedAcquisitionActionOutcome(
            head=head,
            latest_receipt=latest.receipt,
            executing_phase_ref=None if executing is None else executing.receipt_ref,
            executing_phase=executing_phase,
            selection_phase_ref=None if selection is None else selection.receipt_ref,
            selection_phase=selection_phase,
            phase_chain=phase_chain,
            candidate_terminal_history=candidate_history,
            candidate_experiment_terminal_history=candidate_experiment_history,
        )

    @_receipt_verification_scoped
    def experiment_action_outcomes(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        source_job_id: str,
        route_id: str,
        verified_origin: VerifiedCandidateExperimentOrigin | None = None,
    ) -> tuple[VerifiedAcquisitionActionOutcome, ...]:
        """Reconcile a complete ordered history at two independently observed cuts.

        Each sweep owns its earlier verified prefix and reopens every generation.
        The second sweep has a fresh receipt memo and repeats actual source, SQL,
        event and artifact reads. These are two observations, not an atomic read
        or a guarantee against an unobserved intervening A-to-B-to-A change.
        """
        return self._reconcile_experiment_action_outcomes(
            tenant_id=tenant_id,
            cell_id=cell_id,
            run_id=run_id,
            source_job_id=source_job_id,
            route_id=route_id,
            verified_origin=verified_origin,
        )

    @_receipt_verification_scoped
    def experiment_action_history_for_terminal(
        self,
        *,
        head: AcquisitionActionHeadRecord,
        terminal_ref: ArtifactRef,
    ) -> HistoricalCandidateExperimentActionHistory:
        """Replay the complete prefix through one selected terminal as evidence.

        Args:
            head: Exact committed terminal selector, independently read from SQL.
            terminal_ref: Exact selected terminal view, including manifest profile.

        Returns:
            Recorded policy and original owner outcomes, with current authority
            and lease explicitly not revalidated. Recorded expiry is not renewed.

        Raises:
            ValueError: If any terminal, source, profile or complete prefix differs.
        """
        from polisyos.runtime.quality.acquisition_unpriced_candidate_policy import (
            read_candidate_unpriced_policy,
        )

        if type(head) is not AcquisitionActionHeadRecord or not isinstance(
            terminal_ref, ArtifactRef
        ):
            raise ValueError("candidate_experiment_historical_terminal_not_selected")
        selected = _HistoricalCandidateExperimentTerminalSelection(head, terminal_ref)
        outcomes = self._reconcile_experiment_action_outcomes(
            tenant_id=head.tenant_id,
            cell_id=head.cell_id,
            run_id=head.run_id,
            source_job_id=head.source_job_id,
            route_id=head.route_id,
            historical_source=selected,
        )
        if not outcomes or outcomes[-1].head != head:
            raise ValueError("candidate_experiment_historical_prefix_not_complete")
        terminal = outcomes[-1].latest_receipt
        if type(terminal) not in {
            AcquisitionCandidateExperimentTerminalReceipt,
            AcquisitionCandidateExperimentTerminalReceiptV2,
        }:
            raise ValueError("candidate_experiment_historical_prefix_not_complete")
        policy_ref = terminal.policy_ref
        policy = read_candidate_unpriced_policy(
            store=self._artifact_store, event_log=self._event_log, ref=policy_ref
        )
        return HistoricalCandidateExperimentActionHistory(
            terminal_ref=terminal_ref, policy_ref=policy_ref, policy=policy, outcomes=outcomes
        )

    def _reconcile_experiment_action_outcomes(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        source_job_id: str,
        route_id: str,
        verified_origin: VerifiedCandidateExperimentOrigin | None = None,
        historical_source: _HistoricalCandidateExperimentTerminalSelection | None = None,
    ) -> tuple[VerifiedAcquisitionActionOutcome, ...]:
        """Repeat one operation-owned complete prefix at two observed cuts."""
        with self._experiment_action_outcomes_read_operation(
            tenant_id=tenant_id,
            cell_id=cell_id,
            run_id=run_id,
            source_job_id=source_job_id,
            route_id=route_id,
            verified_origin=verified_origin,
            historical_source=historical_source,
        ) as read:
            pass
        return read.outcomes

    @contextmanager
    def _experiment_action_outcomes_read_operation(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        source_job_id: str,
        route_id: str,
        verified_origin: VerifiedCandidateExperimentOrigin | None = None,
        historical_source: _HistoricalCandidateExperimentTerminalSelection | None = None,
    ) -> Iterator[_CandidateExperimentActionOutcomeRead]:
        """Bracket internal context validation with two independently fresh sweeps.

        Every sweep retains its full source/head boundary reopens. Only trusted
        read-only context validation belongs between these cuts, never a physical
        effect. Exceptions from that validation propagate without authorizing a
        result; no carrier from a prior operation is accepted here.
        """
        from polisyos.runtime.quality.acquisition_evaluation import _candidate_model_values_same
        from polisyos.runtime.quality.joint_simulation_horizon import (
            _receipt_verification_operation,
        )

        scope = {
            "tenant_id": tenant_id,
            "cell_id": cell_id,
            "run_id": run_id,
            "source_job_id": source_job_id,
            "route_id": route_id,
            "verified_origin": verified_origin,
            "historical_source": historical_source,
        }
        with _receipt_verification_operation(fresh=True):
            first = self._experiment_action_outcomes_once(**scope)
        read = _CandidateExperimentActionOutcomeRead(first)
        yield read
        with _receipt_verification_operation(fresh=True):
            second = self._experiment_action_outcomes_once(**scope)
        if len(first) != len(second) or any(
            not _candidate_model_values_same(before, after)
            for before, after in zip(first, second, strict=True)
        ):
            raise ValueError("candidate_experiment_action_history_changed")
        read.outcomes = second

    def _experiment_action_outcomes_once(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        source_job_id: str,
        route_id: str,
        verified_origin: VerifiedCandidateExperimentOrigin | None = None,
        historical_source: _HistoricalCandidateExperimentTerminalSelection | None = None,
    ) -> tuple[VerifiedAcquisitionActionOutcome, ...]:
        """Resolve only owner-replayed in-flight experiment phases for one source."""
        from dataclasses import replace

        from polisyos.runtime.quality.acquisition_evaluation import (
            CandidateExperimentTerminalHistory,
            _candidate_model_values_same,
        )
        from polisyos.runtime.quality.acquisition_evaluation_history import (
            _CandidateExperimentHistoryPrefix,
        )

        if verified_origin is not None and (
            type(verified_origin) is not VerifiedCandidateExperimentOrigin
            or verified_origin.schema_version != "polisyos.runtime.candidate_experiment_origin.v1"
            or (
                verified_origin.tenant_id,
                verified_origin.cell_id,
                verified_origin.run_id,
                verified_origin.source_job_id,
                verified_origin.route_id,
            )
            != (tenant_id, cell_id, run_id, source_job_id, route_id)
        ):
            raise ValueError("candidate_experiment_action_source_scope_mismatch")

        scope = {
            "tenant_id": tenant_id,
            "cell_id": cell_id,
            "run_id": run_id,
            "source_job_id": source_job_id,
            "route_id": route_id,
        }
        heads = tuple(
            sorted(
                self._control_store.list_acquisition_action_heads(**scope),
                key=lambda head: head.action_generation,
            )
        )
        if not heads:
            if verified_origin is not None and verified_origin.candidate_terminal_history_chain:
                raise ValueError("candidate_experiment_action_prefix_mismatch")
            return ()
        all_heads = heads
        if historical_source is not None:
            if type(historical_source) is not _HistoricalCandidateExperimentTerminalSelection:
                raise ValueError("candidate_experiment_historical_source_untyped")
            heads = tuple(
                head
                for head in all_heads
                if head.action_generation <= historical_source.head.action_generation
            )
            if not heads or heads[-1] != historical_source.head:
                raise ValueError("candidate_experiment_historical_terminal_not_selected")
        # Reopen the source independently. A caller's origin may constrain this
        # sweep, but none of its histories supplies the proof prefix.
        source_origin = self._candidate_experiment_fold_source(
            **scope, historical_source=historical_source
        )
        if verified_origin is not None and not _candidate_model_values_same(
            source_origin,
            replace(
                verified_origin,
                current_action_head=None,
                current_terminal_history=None,
                candidate_terminal_history_chain=(),
            ),
        ):
            raise ValueError("candidate_experiment_source_changed")
        phase_origin = source_origin
        matched_supplied_prefix = verified_origin is None

        if tuple(head.action_generation for head in heads) != tuple(range(1, len(heads) + 1)):
            raise ValueError("candidate_experiment_action_generations_not_contiguous")
        outcomes: list[VerifiedAcquisitionActionOutcome] = []
        for index, head in enumerate(heads):
            if (
                head.tenant_id,
                head.cell_id,
                head.run_id,
                head.source_job_id,
                head.route_id,
            ) != (tenant_id, cell_id, run_id, source_job_id, route_id):
                raise ValueError("candidate_experiment_action_scope_mismatch")
            if verified_origin is not None and (
                head.action_generation == len(verified_origin.candidate_terminal_history_chain) + 1
            ):
                expected_origin = replace(verified_origin, current_action_head=None)
                if not _candidate_model_values_same(phase_origin, expected_origin):
                    raise ValueError("candidate_experiment_action_prefix_mismatch")
                matched_supplied_prefix = True
            owner = getattr(self._core_source_resolver, "__self__", None)
            prefix = _CandidateExperimentHistoryPrefix(
                control_service=owner,
                sink=self,
                artifact_store=self._artifact_store,
                control_store=self._control_store,
                event_log=self._event_log,
                heads=heads,
                origin=phase_origin,
            )
            outcome = self._verify_action_head_with_origin(
                head, verified_origin=phase_origin, history_prefix=prefix
            )
            latest = outcome.latest_receipt
            if type(latest) in {
                AcquisitionCandidateExperimentTerminalReceipt,
                AcquisitionCandidateExperimentTerminalReceiptV2,
            }:
                history = outcome.candidate_experiment_terminal_history
                if type(history) is not CandidateExperimentTerminalHistory:
                    raise ValueError("candidate_experiment_terminal_history_not_established")
                if not _candidate_model_values_same(history.origin, phase_origin):
                    raise ValueError("candidate_experiment_action_prefix_mismatch")
                phase_origin = replace(
                    history.origin,
                    current_action_head=None,
                    current_terminal_history=history,
                    candidate_terminal_history_chain=(
                        *history.origin.candidate_terminal_history_chain,
                        history,
                    ),
                )
            elif type(latest) is not AcquisitionCandidateExperimentPhaseReceipt:
                raise ValueError("candidate_experiment_action_receipt_untyped")
            if index < len(heads) - 1 and type(latest) not in {
                AcquisitionCandidateExperimentTerminalReceipt,
                AcquisitionCandidateExperimentTerminalReceiptV2,
            }:
                raise ValueError("candidate_experiment_action_generation_predecessor_not_terminal")
            outcomes.append(outcome)
        if verified_origin is not None and not matched_supplied_prefix:
            expected_origin = replace(verified_origin, current_action_head=None)
            if not _candidate_model_values_same(phase_origin, expected_origin):
                raise ValueError("candidate_experiment_action_prefix_mismatch")
            matched_supplied_prefix = True
        if verified_origin is not None and not matched_supplied_prefix:
            raise ValueError("candidate_experiment_action_prefix_mismatch")
        outcome = outcomes[-1]
        latest = outcome.latest_receipt
        if self._control_store.list_acquisition_action_heads(**scope) != all_heads:
            raise ValueError("candidate_experiment_action_history_changed")
        refreshed_origin = self._candidate_experiment_fold_source(
            **scope, historical_source=historical_source
        )
        from polisyos.runtime.quality.acquisition_evaluation import _candidate_ref_same

        if (
            (
                source_origin is not None
                and not _candidate_model_values_same(source_origin, refreshed_origin)
            )
            or latest.source_payload_ref != refreshed_origin.source_payload_ref
            or latest.capability_manifest_ref != refreshed_origin.capability_manifest_ref
            or latest.request_content_hash != refreshed_origin.request_content_hash
            or latest.route_id != refreshed_origin.route_id
            or not _candidate_model_values_same(latest.policy_scope, refreshed_origin.policy_scope)
            or not _candidate_ref_same(latest.policy_ref, refreshed_origin.policy_ref)
            or not _candidate_model_values_same(
                latest.voi_decision, refreshed_origin.source_cycle.voi_decision
            )
        ):
            raise ValueError("candidate_experiment_source_changed")
        return tuple(outcomes)

    def verify_prepared_experiment_requested_phase(
        self,
        publication: _PreparedAcquisitionActionHeadPublication,
        *,
        allow_terminal: bool = False,
    ) -> AcquisitionActionHeadRecord:
        """Read back a requested phase from current verified history after an ambiguous ack."""
        if type(publication) is not _PreparedAcquisitionActionHeadPublication:
            raise TypeError("candidate_experiment_prepared_publication_untyped")
        head = self._control_store.get_acquisition_action_head(
            tenant_id=publication.tenant_id,
            cell_id=publication.cell_id,
            run_id=publication.run_id,
            source_job_id=publication.source_job_id,
            route_id=publication.route_id,
            action_generation=publication.action_generation,
        )
        if head is None:
            raise ValueError("candidate_experiment_requested_head_not_established")
        verified = self.verify_action_head(head)
        if not verified.phase_chain:
            raise ValueError("candidate_experiment_requested_phase_history_missing")
        first = verified.phase_chain[0]
        requested = first.receipt
        requested_head = self._control_store.get_acquisition_action_head_by_receipt(
            tenant_id=publication.tenant_id,
            cell_id=publication.cell_id,
            run_id=publication.run_id,
            source_job_id=publication.source_job_id,
            route_id=publication.route_id,
            action_generation=publication.action_generation,
            receipt_ref=publication.receipt_ref,
        )
        if (
            type(requested) is not AcquisitionCandidateExperimentPhaseReceipt
            or requested_head is None
            or requested_head.head_generation != 1
            or requested_head.receipt_manifest_profile_sha256
            != publication.receipt_manifest_profile_sha256
            or first.receipt_ref != publication.receipt_ref
            or requested.receipt_phase != "requested"
            or requested.job_id != publication.job_id
            or requested.route_id != publication.route_id
            or requested.tenant_id != publication.tenant_id
            or requested.cell_id != publication.cell_id
            or requested.run_id != publication.run_id
            or requested.source_job_id != publication.source_job_id
            or requested.action_generation != publication.action_generation
            or str(requested.authority_decision_ref.artifact_id) != publication.decision_ref
            or first.durable_event_id != publication.durable_event_id
            or head.job_id != publication.job_id
            or (head.receipt_phase == "terminal" and not allow_terminal)
        ):
            raise ValueError("candidate_experiment_requested_phase_history_conflict")
        if allow_terminal and head.receipt_phase == "terminal":
            from polisyos.runtime.quality.acquisition_evaluation import (
                CandidateExperimentTerminalHistory,
            )

            terminal_history = verified.candidate_experiment_terminal_history
            if (
                type(verified.latest_receipt)
                not in {
                    AcquisitionCandidateExperimentTerminalReceipt,
                    AcquisitionCandidateExperimentTerminalReceiptV2,
                }
                or type(terminal_history) is not CandidateExperimentTerminalHistory
                or terminal_history.head != head
                or terminal_history.terminal != verified.latest_receipt
                or str(terminal_history.terminal_ref.artifact_id) != head.receipt_ref
            ):
                raise ValueError("candidate_experiment_terminal_history_not_established")
        return head

    def persist_phase(
        self,
        receipt: AcquisitionRoutePhaseReceipt,
        *,
        scoped_ordinary_request: bool = False,
    ) -> AcquisitionActionHeadRecord:
        """Write and reconcile an exact phase, optionally starting a scoped offered action.

        An ordinary offer owner opts in only on the requested phase. Subsequent
        phases inherit the namespace from the verified original requested event.
        """
        typed = AcquisitionRoutePhaseReceipt.model_validate(receipt)
        if scoped_ordinary_request and (
            typed.receipt_phase != "requested" or typed.owner_declared_profile_ref is not None
        ):
            raise ValueError("ordinary_acquisition_event_scope_requires_requested_phase")
        return self._persist_receipt(
            typed,
            artifact_kind="runtime_quality.acquisition_route_phase_receipt",
            schema_name="polisyos.runtime.AcquisitionRoutePhaseReceipt",
            event_type="polisyos.runtime.acquisition.route_phase.v1",
            event_suffix=typed.receipt_phase,
            receipt_type=AcquisitionRoutePhaseReceipt,
            receipt_label="phase",
            scoped_ordinary_request=scoped_ordinary_request,
        )

    def persist_experiment_phase(
        self,
        receipt: AcquisitionCandidateExperimentPhaseReceipt,
    ) -> AcquisitionActionHeadRecord:
        """Persist one source-bound candidate-experiment phase through the shared head."""
        typed = AcquisitionCandidateExperimentPhaseReceipt.model_validate(receipt)
        if typed.receipt_phase == "requested":
            raise ValueError("candidate_experiment_requested_phase_requires_atomic_job_publish")
        self._require_candidate_experiment_running_admission(typed)
        recovered = self._recover_orphan_experiment_phase(typed)
        if recovered is not None:
            return recovered
        return self._persist_receipt(
            typed,
            artifact_kind="runtime_quality.acquisition_candidate_experiment_phase_receipt",
            schema_name="polisyos.runtime.AcquisitionCandidateExperimentPhaseReceipt",
            event_type="polisyos.runtime.acquisition.candidate_experiment_phase.v1",
            event_suffix=(
                "experiment_phase_"
                + typed.receipt_phase
                + "_"
                + hashlib.sha256(typed.receipt_id.encode()).hexdigest()[:16]
            ),
            receipt_type=AcquisitionCandidateExperimentPhaseReceipt,
            receipt_label="candidate_experiment_phase",
        )

    def refresh_experiment_authorization(
        self,
        receipt: AcquisitionCandidateExperimentPhaseReceipt,
        request: object,
        *,
        expected_job: ControlJobRecord,
        step_up_expires_at: int | None = None,
    ) -> AcquisitionActionHeadRecord:
        """Append fresh authority for the same pending pre-effect action atomically.

        The immutable job payload and initial requested receipt remain the original
        admission. The v2 successor names the new current permission; the store
        fences publication against a racing worker claim or changed attempt.
        """
        typed = AcquisitionCandidateExperimentPhaseReceipt.model_validate(receipt)
        if (
            typed.receipt_phase != "authorization_refreshed"
            or typed.schema_version != "AcquisitionCandidateExperimentPhaseReceipt@2.0"
            or expected_job.job_id != typed.job_id
            or expected_job.kind != "acquisition"
            or expected_job.run_id != typed.run_id
            or expected_job.state != "pending"
            or expected_job.payload_ref is None
            or not expected_job.submitted_by
        ):
            raise ValueError("candidate_experiment_refresh_pending_job_not_established")
        pending_cas = PendingAcquisitionActionAuthorizationCAS(
            expected_job_attempt=expected_job.attempt,
            expected_payload_ref=expected_job.payload_ref,
            expected_submitted_by=expected_job.submitted_by,
            step_up_expires_at=step_up_expires_at,
        )
        self._verify_candidate_experiment_prejob_live_authority(typed, request)
        recovered = self._recover_orphan_experiment_phase(
            typed, pending_authorization_cas=pending_cas
        )
        if recovered is not None:
            return recovered
        return self._persist_receipt(
            typed,
            artifact_kind="runtime_quality.acquisition_candidate_experiment_phase_receipt",
            schema_name="polisyos.runtime.AcquisitionCandidateExperimentPhaseReceipt",
            event_type="polisyos.runtime.acquisition.candidate_experiment_phase.v1",
            event_suffix=(
                "experiment_phase_"
                + typed.receipt_phase
                + "_"
                + hashlib.sha256(typed.receipt_id.encode()).hexdigest()[:16]
            ),
            receipt_type=AcquisitionCandidateExperimentPhaseReceipt,
            receipt_label="candidate_experiment_phase",
            candidate_experiment_request=request,
            pending_authorization_cas=pending_cas,
        )

    def _require_candidate_experiment_running_admission(
        self,
        phase: AcquisitionCandidateExperimentPhaseReceipt,
    ) -> ControlJobExecutionAdmission:
        """Bind in-flight phase writes to the authenticated running job lease."""
        admission = self._control_store.current_execution_job_admission()
        if (
            type(admission) is not ControlJobExecutionAdmission
            or admission.job.kind != "acquisition"
            or admission.job.state != "running"
            or admission.job.job_id != phase.job_id
            or admission.job.run_id != phase.run_id
            or admission.scope.status != "established"
            or admission.scope.actor_authenticated is not True
            or admission.scope.tenant_id != phase.tenant_id
            or admission.scope.cell_id != phase.cell_id
        ):
            raise ValueError("candidate_experiment_running_lease_not_established")
        return admission

    def _recover_orphan_experiment_phase(
        self,
        expected: AcquisitionCandidateExperimentPhaseReceipt,
        *,
        pending_authorization_cas: PendingAcquisitionActionAuthorizationCAS | None = None,
    ) -> AcquisitionActionHeadRecord | None:
        """Adopt the exact original CAS/event after a phase-write acknowledgement loss."""
        from polisyos.core.artifacts import artifact_ref_for_manifest, read_core_manifest_profile
        from polisyos.runtime.quality.agent_action_authority import reconcile_authority_ref

        if pending_authorization_cas is None:
            self._require_candidate_experiment_running_admission(expected)
        elif (
            type(pending_authorization_cas) is not PendingAcquisitionActionAuthorizationCAS
            or expected.receipt_phase != "authorization_refreshed"
        ):
            raise ValueError("candidate_experiment_refresh_pending_cas_invalid")
        current = self.get_head(expected)
        if current is not None and current.receipt_phase == expected.receipt_phase:
            verified = self.verify_action_head(current)
            latest = verified.latest_receipt
            same_publication = (
                expected.receipt_phase != "authorization_refreshed"
                or latest.receipt_id == expected.receipt_id
            )
            if same_publication:
                recovered = expected.model_copy(update={"generated_at": latest.generated_at})
                if (
                    type(latest) is AcquisitionCandidateExperimentPhaseReceipt
                    and latest == recovered
                ):
                    return current
                raise ValueError("candidate_experiment_phase_recovery_head_conflict")
        expected_event_id = (
            "evt_acquisition_"
            + str(expected.action_generation)
            + "_experiment_phase_"
            + expected.receipt_phase
            + "_"
            + hashlib.sha256(expected.receipt_id.encode()).hexdigest()[:16]
        )
        events = self._event_log.list_events(
            event_id=expected_event_id,
            run_id=expected.run_id,
            job_id=expected.job_id,
            limit=10,
        )
        if len(events) > 1:
            raise ValueError("candidate_experiment_phase_recovery_event_not_unique")
        expected_payload_ref = events[0].event.payload_ref if events else None
        if events and not expected_payload_ref:
            raise ValueError("candidate_experiment_phase_recovery_payload_missing")
        inventory = getattr(self._artifact_store, "manifest_inventory_snapshot", None)
        if not callable(inventory):
            raise ValueError("candidate_experiment_phase_recovery_inventory_unavailable")
        snapshot = inventory(kind="runtime_quality.acquisition_candidate_experiment_phase_receipt")
        if snapshot.verdict != "pass":
            raise ValueError("candidate_experiment_phase_recovery_inventory_unverified")
        candidates: list[tuple[ArtifactRef, AcquisitionCandidateExperimentPhaseReceipt]] = []
        for entry in snapshot.entries:
            manifest = entry.manifest
            closure = manifest.same_input_closure
            if (
                closure is None
                or closure.closure_id != f"acquisition-route:{expected.receipt_id}"
                or closure.job_id != expected.job_id
                or manifest.artifact_schema is None
                or manifest.artifact_schema.name
                != "polisyos.runtime.AcquisitionCandidateExperimentPhaseReceipt"
                or manifest.artifact_schema.version != expected.schema_version.rsplit("@", 1)[-1]
                or manifest.tenant_context is None
                or (manifest.tenant_context.tenant_id, manifest.tenant_context.cell_id)
                != (expected.tenant_id, expected.cell_id)
                or manifest.producer is None
                or manifest.producer.component != "polisyos.runtime.acquisition_route_loop"
                or manifest.producer.version != "2026.08.28+ds15-c02"
            ):
                continue
            candidate_ref = artifact_ref_for_manifest(manifest)
            if expected_payload_ref is not None and str(candidate_ref.artifact_id) != (
                expected_payload_ref
            ):
                continue
            try:
                candidate = AcquisitionCandidateExperimentPhaseReceipt.model_validate(
                    read_core_json_artifact(self._artifact_store, candidate_ref).value
                )
            except (OSError, RuntimeError, TypeError, ValueError):
                continue
            if candidate.receipt_id == expected.receipt_id:
                candidates.append((candidate_ref, candidate))
        if not candidates:
            if events:
                raise ValueError("candidate_experiment_phase_recovery_cas_missing")
            return None
        if len(candidates) != 1:
            raise ValueError("candidate_experiment_phase_recovery_cas_not_unique")
        selected_ref, recovered = candidates[0]
        if selected_ref is None or recovered is None:
            raise ValueError("candidate_experiment_phase_recovery_selection_missing")
        selected_profile = selected_ref.manifest_profile_sha256
        expected_with_time = expected.model_copy(update={"generated_at": recovered.generated_at})
        if (
            recovered != expected_with_time
            or str(selected_ref.artifact_id)
            != "sha256:" + hashlib.sha256(self._artifact_store.get_bytes(selected_ref)).hexdigest()
            or selected_profile is None
        ):
            raise ValueError("candidate_experiment_phase_recovery_content_conflict")
        manifest = read_core_manifest_profile(self._artifact_store, selected_ref)[0]
        if manifest.authority is None:
            raise ValueError("candidate_experiment_phase_recovery_authority_missing")
        event_ref = resolve_authority_diagnostic_event_ref(self._artifact_store, manifest.authority)
        event_manifest = read_core_manifest_profile(self._artifact_store, event_ref)[0]
        event = DiagnosticEvent.model_validate(
            read_core_json_artifact(
                self._artifact_store, artifact_ref_for_manifest(event_manifest)
            ).value
        )
        if (
            event.event_id != expected_event_id
            or event.event_source != "polisyos.runtime.quality.acquisition_route_loop"
            or event.event_type != "polisyos.runtime.acquisition.candidate_experiment_phase.v1"
            or event.event_subject
            != (
                f"run/{recovered.run_id}/job/{recovered.job_id}/acquisition/"
                f"{recovered.receipt_phase}"
            )
            or event.event_time != recovered.generated_at
            or event.state_before != (current.receipt_phase if current is not None else None)
            or event.state_after != recovered.receipt_phase
            or event.payload_ref != str(selected_ref.artifact_id)
            or event.artifact_refs != (str(selected_ref.artifact_id),)
            or event.tenant_id != recovered.tenant_id
            or event.cell_id != recovered.cell_id
            or event.run_id != recovered.run_id
            or event.job_id != recovered.job_id
        ):
            raise ValueError("candidate_experiment_phase_recovery_event_conflict")
        if not events:
            self._event_log.append(
                event,
                payload_policy=DiagnosticEventPayloadPolicy(authority_bearing=True),
            )
        report = reconcile_authority_ref(
            artifact_store=self._artifact_store,
            event_log=self._event_log,
            cas_ref=selected_ref,
            expected_tenant_id=recovered.tenant_id,
            expected_cell_id=recovered.cell_id,
            expected_run_id=recovered.run_id,
            expected_job_id=recovered.job_id,
        )
        if report.durable_event_id != expected_event_id:
            raise ValueError("candidate_experiment_phase_recovery_reconciliation_failed")
        verified = self._read_verified_action_phase(
            str(selected_ref.artifact_id), selected_ref=selected_ref
        )
        if verified.receipt != recovered:
            raise ValueError("candidate_experiment_phase_recovery_readback_failed")
        self._verify_candidate_experiment_live_authority(recovered)
        current = self.get_head(recovered)
        if (current.receipt_ref if current is not None else None) != (
            recovered.predecessor_receipt_ref
        ):
            raise ValueError("candidate_experiment_phase_recovery_predecessor_changed")
        head = self._control_store.advance_acquisition_action_head(
            tenant_id=recovered.tenant_id,
            cell_id=recovered.cell_id,
            run_id=recovered.run_id,
            source_job_id=recovered.source_job_id,
            route_id=recovered.route_id,
            action_generation=recovered.action_generation,
            expected_head_generation=current.head_generation if current is not None else 0,
            receipt_ref=str(selected_ref.artifact_id),
            receipt_sha256=str(selected_ref.artifact_id),
            durable_event_id=report.durable_event_id,
            coarse_phase=recovered.coarse_phase,
            receipt_phase=recovered.receipt_phase,
            recovery_state=recovered.recovery_state,
            job_id=recovered.job_id,
            predecessor_receipt_ref=recovered.predecessor_receipt_ref,
            receipt_manifest_profile_sha256=selected_profile,
            pending_authorization_cas=pending_authorization_cas,
        )
        if self.get_head(recovered) != head:
            raise ValueError("candidate_experiment_phase_recovery_head_readback_failed")
        verified_head = self.verify_action_head(head)
        if verified_head.latest_receipt != recovered:
            raise ValueError("candidate_experiment_phase_recovery_chain_readback_failed")
        return head

    @_receipt_verification_scoped
    def prepare_experiment_phase_publication(
        self,
        receipt: AcquisitionCandidateExperimentPhaseReceipt,
        request: object,
    ) -> _PreparedAcquisitionActionHeadPublication:
        """Prepare an authenticated requested phase without exposing a job or head."""
        from polisyos.runtime.http.services.acquisition_action_service import (
            CandidateExperimentRouteMutationRequest,
        )
        from polisyos.runtime.quality.candidate_experiment_reuse import (
            CandidateExperimentReuseActionSelection,
        )

        typed = AcquisitionCandidateExperimentPhaseReceipt.model_validate(receipt)
        if (
            type(request)
            not in {
                CandidateExperimentRouteMutationRequest,
                CandidateExperimentReuseActionSelection,
            }
            or typed.receipt_phase != "requested"
            or typed.predecessor_receipt_ref is not None
            or typed.action_generation < 1
        ):
            raise ValueError("candidate_experiment_requested_phase_publication_invalid")
        self._verify_candidate_experiment_prejob_live_authority(typed, request)
        event_suffix = (
            "experiment_phase_"
            + typed.receipt_phase
            + "_"
            + hashlib.sha256(typed.receipt_id.encode()).hexdigest()[:16]
        )
        expected_event_id = _acquisition_route_event_id(typed, event_suffix)
        events = self._event_log.list_events(
            event_id=expected_event_id,
            run_id=typed.run_id,
            job_id=typed.job_id,
            limit=10,
        )
        if len(events) > 1:
            raise ValueError("candidate_experiment_requested_event_not_unique")
        recovered = self._recover_orphan_experiment_requested_phase(
            typed, request, expected_event_id=expected_event_id
        )
        if recovered is not None:
            head = self.get_head(typed)
            if head is not None and (
                head.job_id != typed.job_id
                or head.receipt_ref != recovered.receipt_ref
                or head.durable_event_id != recovered.durable_event_id
                or head.receipt_manifest_profile_sha256 != recovered.receipt_manifest_profile_sha256
                or head.receipt_phase != "requested"
                or head.head_generation != 1
            ):
                raise ValueError("candidate_experiment_requested_phase_already_published")
            return recovered
        if events:
            raise ValueError("candidate_experiment_requested_phase_recovery_cas_missing")
        result = self._persist_receipt(
            typed,
            artifact_kind="runtime_quality.acquisition_candidate_experiment_phase_receipt",
            schema_name="polisyos.runtime.AcquisitionCandidateExperimentPhaseReceipt",
            event_type="polisyos.runtime.acquisition.candidate_experiment_phase.v1",
            event_suffix=event_suffix,
            receipt_type=AcquisitionCandidateExperimentPhaseReceipt,
            receipt_label="candidate_experiment_phase",
            candidate_experiment_request=request,
        )
        if type(result) is not _PreparedAcquisitionActionHeadPublication:
            raise RuntimeError("candidate_experiment_requested_phase_not_prepared")
        return result

    def prepare_experiment_reuse_phase_publication(
        self,
        receipt: AcquisitionCandidateExperimentPhaseReceipt,
        selection: CandidateExperimentReuseActionSelection,
    ) -> _PreparedAcquisitionActionHeadPublication:
        """Prepare the exact signed no-fetch requested phase through the shared writer."""
        from polisyos.runtime.quality.candidate_experiment_reuse import (
            CandidateExperimentReuseActionSelection,
        )

        if type(selection) is not CandidateExperimentReuseActionSelection:
            raise ValueError("candidate_experiment_reuse_selection_untyped")
        return self.prepare_experiment_phase_publication(receipt, selection)

    def _recover_orphan_experiment_requested_phase(
        self,
        expected: AcquisitionCandidateExperimentPhaseReceipt,
        request: object,
        *,
        expected_event_id: str,
    ) -> _PreparedAcquisitionActionHeadPublication | None:
        """Resume one CAS-first phase write whose durable event append was interrupted."""
        inventory = getattr(self._artifact_store, "manifest_inventory_snapshot", None)
        if not callable(inventory):
            raise ValueError("candidate_experiment_phase_recovery_inventory_unavailable")
        existing_events = self._event_log.list_events(
            event_id=expected_event_id,
            run_id=expected.run_id,
            job_id=expected.job_id,
            limit=10,
        )
        if len(existing_events) > 1:
            raise ValueError("candidate_experiment_requested_event_not_unique")
        expected_payload_ref = existing_events[0].event.payload_ref if existing_events else None
        if existing_events and not expected_payload_ref:
            raise ValueError("candidate_experiment_requested_event_payload_missing")
        snapshot = inventory(kind="runtime_quality.acquisition_candidate_experiment_phase_receipt")
        if snapshot.verdict != "pass":
            raise ValueError("candidate_experiment_phase_recovery_inventory_unverified")
        candidates: list[tuple[ArtifactRef, AcquisitionCandidateExperimentPhaseReceipt]] = []
        for entry in snapshot.entries:
            manifest = entry.manifest
            closure = manifest.same_input_closure
            tenant = manifest.tenant_context
            schema = manifest.artifact_schema
            producer = manifest.producer
            if (
                closure is None
                or closure.closure_id != f"acquisition-route:{expected.receipt_id}"
                or closure.job_id != expected.job_id
                or tenant is None
                or (tenant.tenant_id, tenant.cell_id) != (expected.tenant_id, expected.cell_id)
                or schema is None
                or schema.name != "polisyos.runtime.AcquisitionCandidateExperimentPhaseReceipt"
                or schema.version != "1.0"
                or producer is None
                or producer.component != "polisyos.runtime.acquisition_route_loop"
                or producer.version != "2026.08.28+ds15-c02"
            ):
                continue
            selected_ref = artifact_ref_for_manifest(manifest)
            if expected_payload_ref is not None and str(selected_ref.artifact_id) != (
                expected_payload_ref
            ):
                continue
            try:
                receipt = AcquisitionCandidateExperimentPhaseReceipt.model_validate(
                    read_core_json_artifact(self._artifact_store, selected_ref).value
                )
            except (OSError, RuntimeError, TypeError, ValueError):
                continue
            if receipt.receipt_id == expected.receipt_id:
                candidates.append((selected_ref, receipt))
        if not candidates:
            if existing_events:
                raise ValueError("candidate_experiment_requested_phase_recovery_cas_missing")
            return None
        if len(candidates) != 1:
            raise ValueError("candidate_experiment_phase_recovery_cas_not_unique")
        selected_ref, receipt = candidates[0]
        expected_with_time = expected.model_copy(update={"generated_at": receipt.generated_at})
        if (
            receipt != expected_with_time
            or str(selected_ref.artifact_id)
            != "sha256:" + hashlib.sha256(self._artifact_store.get_bytes(selected_ref)).hexdigest()
            or selected_ref.manifest_profile_sha256 is None
        ):
            raise ValueError("candidate_experiment_phase_recovery_cas_conflict")
        manifest = read_core_manifest_profile(self._artifact_store, selected_ref)[0]
        if manifest.authority is None:
            raise ValueError("candidate_experiment_phase_recovery_authority_missing")
        event_ref = resolve_authority_diagnostic_event_ref(self._artifact_store, manifest.authority)
        event_manifest = read_core_manifest_profile(self._artifact_store, event_ref)[0]
        event = DiagnosticEvent.model_validate(
            read_core_json_artifact(
                self._artifact_store, artifact_ref_for_manifest(event_manifest)
            ).value
        )
        if (
            event.event_id != expected_event_id
            or event.event_source != "polisyos.runtime.quality.acquisition_route_loop"
            or event.event_type != "polisyos.runtime.acquisition.candidate_experiment_phase.v1"
            or event.event_subject
            != f"run/{receipt.run_id}/job/{receipt.job_id}/acquisition/requested"
            or event.event_time != receipt.generated_at
            or event.state_before is not None
            or event.state_after != "requested"
            or event.payload_ref != str(selected_ref.artifact_id)
            or event.artifact_refs != (str(selected_ref.artifact_id),)
            or event.tenant_id != receipt.tenant_id
            or event.cell_id != receipt.cell_id
            or event.run_id != receipt.run_id
            or event.job_id != receipt.job_id
        ):
            raise ValueError("candidate_experiment_phase_recovery_event_conflict")
        existing_events = self._event_log.list_events(
            event_id=expected_event_id,
            run_id=receipt.run_id,
            job_id=receipt.job_id,
            limit=10,
        )
        if not existing_events:
            self._event_log.append(
                event,
                payload_policy=DiagnosticEventPayloadPolicy(authority_bearing=True),
            )
        elif len(existing_events) != 1 or existing_events[0].event != event:
            raise ValueError("candidate_experiment_phase_recovery_event_not_unique")
        report = reconcile_authority_ref(
            artifact_store=self._artifact_store,
            event_log=self._event_log,
            cas_ref=selected_ref,
            expected_tenant_id=receipt.tenant_id,
            expected_cell_id=receipt.cell_id,
            expected_run_id=receipt.run_id,
            expected_job_id=receipt.job_id,
        )
        if report.durable_event_id != expected_event_id:
            raise ValueError("candidate_experiment_phase_recovery_reconciliation_failed")
        verified = self._read_verified_action_phase(
            str(selected_ref.artifact_id), selected_ref=selected_ref
        )
        if verified.receipt != receipt:
            raise ValueError("candidate_experiment_phase_recovery_readback_failed")
        self._verify_candidate_experiment_prejob_live_authority(receipt, request)
        selected_profile = selected_ref.manifest_profile_sha256
        if selected_profile is None:
            raise ValueError("candidate_experiment_phase_recovery_profile_missing")
        return self._prepared_experiment_phase_publication(
            receipt,
            request,
            receipt_ref=str(selected_ref.artifact_id),
            receipt_manifest_profile_sha256=selected_profile,
            durable_event_id=report.durable_event_id,
        )

    @staticmethod
    def _require_candidate_terminal_history_owner() -> None:
        """Refuse @3 publication until its historical frontier owner is composed."""
        raise ValueError("acquisition_candidate_terminal_history_not_established")

    def persist_terminal(
        self,
        receipt: AcquisitionRouteLoopReceipt
        | AcquisitionRouteLoopReceiptV2
        | AcquisitionCandidateRouteLoopReceipt
        | AcquisitionCandidateExperimentTerminalReceipt,
    ) -> AcquisitionActionHeadRecord:
        """Write and expose a terminal head only after exact loop-receipt readback."""

        typed = parse_acquisition_route_loop_receipt(receipt)
        if type(typed) is AcquisitionCandidateExperimentTerminalReceiptV2:
            current = self.get_head(typed)
            if current is None or current.receipt_phase != "executing":
                raise ValueError("candidate_experiment_reuse_terminal_owner_not_established")
            from polisyos.runtime.quality.acquisition_evaluation_dispatch import (
                require_candidate_experiment_reuse_terminal_fence,
            )

            require_candidate_experiment_reuse_terminal_fence(typed, predecessor_head=current)
            return self._persist_terminal_receipt(typed)
        candidate_frontier = None
        if isinstance(typed, AcquisitionCandidateRouteLoopReceipt):
            self._require_candidate_terminal_history_owner()
            from polisyos.runtime.quality.acquisition_evaluation_dispatch import (
                candidate_terminal_frontier_cas,
            )

            candidate_frontier = candidate_terminal_frontier_cas(
                typed, artifact_store=self._artifact_store, control_store=self._control_store
            )
        if (
            type(typed)
            in {
                AcquisitionRouteLoopReceipt,
                AcquisitionRouteLoopReceiptV2,
                AcquisitionCandidateRouteLoopReceipt,
            }
            and typed.terminal_outcome == "candidate_reentry_completed"
        ):
            self._verify_candidate_reentry_terminal(typed)
        if type(typed) is AcquisitionCandidateExperimentTerminalReceipt:
            current = self.get_head(typed)
            if current is None or current.receipt_phase != "candidate_input_reentry_pending":
                raise ValueError("candidate_experiment_terminal_predecessor_not_current")
            from polisyos.runtime.quality.acquisition_evaluation_dispatch import (
                CandidateExperimentReentryOwner,
                require_candidate_experiment_reentry_fence,
            )

            require_candidate_experiment_reentry_fence(typed, predecessor_head=current)
            from polisyos.runtime.quality.acquisition_evaluation_dispatch import (
                _CANDIDATE_EXPERIMENT_REENTRY_SCOPE,
            )

            scope = _CANDIDATE_EXPERIMENT_REENTRY_SCOPE.get()
            if (
                scope is not None
                and type(getattr(scope, "owner", None)) is CandidateExperimentReentryOwner
            ):
                orphan = self.recover_candidate_experiment_terminal(
                    typed,
                    predecessor_head=current,
                    owner=scope.owner,
                )
                if orphan is not None:
                    recovered, orphan_ref = orphan
                    if recovered != typed:
                        raise ValueError("candidate_experiment_terminal_orphan_time_not_adopted")
                    return self._persist_terminal_receipt(
                        typed,
                        candidate_experiment_orphan_ref=orphan_ref,
                    )
            else:
                raise ValueError("candidate_experiment_terminal_owner_not_established")
        return self._persist_terminal_receipt(typed, candidate_frontier_cas=candidate_frontier)

    def _persist_terminal_receipt(
        self,
        typed: AcquisitionRouteLoopReceipt
        | AcquisitionRouteLoopReceiptV2
        | AcquisitionCandidateRouteLoopReceipt
        | AcquisitionCandidateExperimentTerminalReceipt,
        *,
        candidate_frontier_cas: AcquisitionEvaluationFrontierCAS | None = None,
        candidate_experiment_orphan_ref: ArtifactRef | None = None,
    ) -> AcquisitionActionHeadRecord:
        """Persist one already-fenced terminal and require orphan identity reuse."""
        return self._persist_receipt(
            typed,
            artifact_kind="runtime_quality.acquisition_route_loop_receipt",
            schema_name=(
                "polisyos.runtime.AcquisitionCandidateExperimentTerminalReceipt"
                if type(typed)
                in {
                    AcquisitionCandidateExperimentTerminalReceipt,
                    AcquisitionCandidateExperimentTerminalReceiptV2,
                }
                else "polisyos.runtime.AcquisitionRouteLoopReceipt"
            ),
            event_type=(
                "polisyos.runtime.acquisition.candidate_experiment_terminal.v1"
                if type(typed)
                in {
                    AcquisitionCandidateExperimentTerminalReceipt,
                    AcquisitionCandidateExperimentTerminalReceiptV2,
                }
                else (
                    "polisyos.runtime.acquisition.route_loop.v3"
                    if isinstance(typed, AcquisitionCandidateRouteLoopReceipt)
                    else (
                        "polisyos.runtime.acquisition.route_loop.v2"
                        if isinstance(typed, AcquisitionRouteLoopReceiptV2)
                        else "polisyos.runtime.acquisition.route_loop.v1"
                    )
                )
            ),
            event_suffix=(
                "experiment_terminal_" + hashlib.sha256(typed.receipt_id.encode()).hexdigest()[:16]
                if type(typed)
                in {
                    AcquisitionCandidateExperimentTerminalReceipt,
                    AcquisitionCandidateExperimentTerminalReceiptV2,
                }
                else (
                    "loop_terminal_"
                    + hashlib.sha256(
                        to_canonical_bytes(
                            typed.model_dump(mode="json"), CanonSpec(forbid_floats=False)
                        )
                    ).hexdigest()
                    if isinstance(
                        typed,
                        (AcquisitionRouteLoopReceiptV2, AcquisitionCandidateRouteLoopReceipt),
                    )
                    else "loop_terminal"
                )
            ),
            receipt_type=type(typed),
            receipt_label="loop",
            candidate_frontier_cas=candidate_frontier_cas,
            candidate_experiment_orphan_ref=candidate_experiment_orphan_ref,
        )

    @_receipt_verification_scoped
    def recover_candidate_experiment_terminal(
        self,
        expected: AcquisitionCandidateExperimentTerminalReceipt,
        *,
        predecessor_head: AcquisitionActionHeadRecord,
        owner: object,
    ) -> tuple[AcquisitionCandidateExperimentTerminalReceipt, ArtifactRef] | None:
        """Recover one exact experiment terminal CAS/event orphan under its live owner.

        The only field adopted from the saved CAS is ``generated_at``. The caller
        must bind the returned receipt into a freshly prepared reentry owner before
        the terminal head can be selected.
        """
        from polisyos.runtime.quality.acquisition_evaluation import (
            CandidateExperimentTerminalHistory,
        )
        from polisyos.runtime.quality.acquisition_evaluation_dispatch import (
            CandidateExperimentReentryOwner,
            _revalidate_candidate_experiment_reentry_owner,
        )
        from polisyos.runtime.quality.acquisition_evaluation_history import (
            verify_candidate_experiment_terminal_history,
        )

        if (
            type(expected) is not AcquisitionCandidateExperimentTerminalReceipt
            or type(predecessor_head) is not AcquisitionActionHeadRecord
            or type(owner) is not CandidateExperimentReentryOwner
            or owner.terminal != expected
            or owner.predecessor_head != predecessor_head
            or expected.predecessor_receipt_ref != predecessor_head.receipt_ref
        ):
            raise ValueError("candidate_experiment_terminal_recovery_owner_mismatch")
        if (
            self.get_head(expected) != predecessor_head
            or predecessor_head.receipt_phase != "candidate_input_reentry_pending"
            or predecessor_head.job_id != expected.job_id
            or predecessor_head.action_generation != expected.action_generation
        ):
            raise ValueError("candidate_experiment_terminal_recovery_predecessor_changed")
        _revalidate_candidate_experiment_reentry_owner(owner)

        event_suffix = hashlib.sha256(expected.receipt_id.encode()).hexdigest()[:16]
        expected_event_id = (
            f"evt_acquisition_{expected.action_generation}_experiment_terminal_{event_suffix}"
        )
        event_rows = self._event_log.list_events(
            event_id=expected_event_id,
            run_id=expected.run_id,
            job_id=expected.job_id,
            limit=10,
        )
        if len(event_rows) > 1:
            raise ValueError("candidate_experiment_terminal_recovery_event_not_unique")

        selected_ref: ArtifactRef | None = None
        if event_rows:
            event = event_rows[0].event
            if not event.payload_ref:
                raise ValueError("candidate_experiment_terminal_recovery_event_payload_missing")
            receipt_id = artifacts.ArtifactID.model_validate(event.payload_ref)
            snapshotter = getattr(self._artifact_store, "inventory_snapshot", None)
            if not callable(snapshotter):
                raise ValueError("candidate_experiment_terminal_recovery_inventory_unavailable")
            inventory = snapshotter(artifact_id=receipt_id)
        else:
            inventory = None

        if inventory is None:
            manifest_inventory = getattr(self._artifact_store, "manifest_inventory_snapshot", None)
            if not callable(manifest_inventory):
                raise ValueError("candidate_experiment_terminal_recovery_inventory_unavailable")
            inventory = manifest_inventory(kind="runtime_quality.acquisition_route_loop_receipt")
        if inventory.verdict != "pass":
            raise ValueError("candidate_experiment_terminal_recovery_inventory_unverified")
        recovered_candidates: dict[
            tuple[str, str, str, str | None],
            tuple[AcquisitionCandidateExperimentTerminalReceipt, ArtifactRef],
        ] = {}
        for entry in inventory.entries:
            manifest = entry.manifest
            schema = manifest.artifact_schema
            producer = manifest.producer
            tenant = manifest.tenant_context
            closure = manifest.same_input_closure
            if (
                manifest.kind != "runtime_quality.acquisition_route_loop_receipt"
                or manifest.media_type != "application/json"
                or schema is None
                or schema.name != "polisyos.runtime.AcquisitionCandidateExperimentTerminalReceipt"
                or schema.version != "1.0"
                or producer is None
                or producer.component != "polisyos.runtime.acquisition_route_loop"
                or producer.version != "2026.08.28+ds15-c02"
                or tenant is None
                or (tenant.tenant_id, tenant.cell_id) != (expected.tenant_id, expected.cell_id)
                or closure is None
                or closure.closure_id != f"acquisition-route:{expected.receipt_id}"
                or closure.run_id != expected.run_id
                or closure.job_id != expected.job_id
            ):
                continue
            selected = artifact_ref_for_manifest(manifest)
            if event_rows and selected.artifact_id != receipt_id:
                continue
            try:
                recovered = AcquisitionCandidateExperimentTerminalReceipt.model_validate(
                    read_core_json_artifact(self._artifact_store, selected).value
                )
            except (OSError, RuntimeError, TypeError, ValueError):
                continue
            if recovered.receipt_id == expected.receipt_id:
                # The default manifest and its selected view can name the same profile.
                recovered_candidates[artifact_ref_identity_key(selected)] = (recovered, selected)
        if not recovered_candidates:
            if event_rows:
                raise ValueError("candidate_experiment_terminal_recovery_cas_missing")
            return None
        if len(recovered_candidates) != 1:
            raise ValueError("candidate_experiment_terminal_recovery_cas_not_unique")
        ((recovered, selected_ref),) = recovered_candidates.values()
        recovered_expected = expected.model_copy(update={"generated_at": recovered.generated_at})
        if (
            recovered != recovered_expected
            or selected_ref.manifest_profile_sha256 is None
            or str(selected_ref.artifact_id)
            != "sha256:" + hashlib.sha256(self._artifact_store.get_bytes(selected_ref)).hexdigest()
        ):
            raise ValueError("candidate_experiment_terminal_recovery_content_conflict")
        manifest = read_core_manifest_profile(self._artifact_store, selected_ref)[0]
        if manifest.authority is None:
            raise ValueError("candidate_experiment_terminal_recovery_authority_missing")
        event_ref = resolve_authority_diagnostic_event_ref(self._artifact_store, manifest.authority)
        event_manifest = read_core_manifest_profile(self._artifact_store, event_ref)[0]
        event = DiagnosticEvent.model_validate(
            read_core_json_artifact(
                self._artifact_store, artifact_ref_for_manifest(event_manifest)
            ).value
        )
        input_refs = _acquisition_route_receipt_inputs(recovered)
        if (
            event.event_id != expected_event_id
            or event.event_source != "polisyos.runtime.quality.acquisition_route_loop"
            or event.event_type != "polisyos.runtime.acquisition.candidate_experiment_terminal.v1"
            or event.event_subject
            != f"run/{recovered.run_id}/job/{recovered.job_id}/acquisition/terminal"
            or event.event_time != recovered.generated_at
            or event.state_before != "candidate_input_reentry_pending"
            or event.state_after != "terminal"
            or event.payload_ref != str(selected_ref.artifact_id)
            or event.artifact_refs != (str(selected_ref.artifact_id),)
            or event.input_refs != input_refs
            or event.tenant_id != recovered.tenant_id
            or event.cell_id != recovered.cell_id
            or event.run_id != recovered.run_id
            or event.job_id != recovered.job_id
        ):
            raise ValueError("candidate_experiment_terminal_recovery_event_conflict")
        if event_rows and event_rows[0].event != event:
            raise ValueError("candidate_experiment_terminal_recovery_event_changed")
        if not event_rows:
            self._event_log.append(
                event,
                payload_policy=DiagnosticEventPayloadPolicy(authority_bearing=True),
            )
        report = reconcile_authority_ref(
            artifact_store=self._artifact_store,
            event_log=self._event_log,
            cas_ref=selected_ref,
            expected_tenant_id=recovered.tenant_id,
            expected_cell_id=recovered.cell_id,
            expected_run_id=recovered.run_id,
            expected_job_id=recovered.job_id,
        )
        if report.durable_event_id != expected_event_id:
            raise ValueError("candidate_experiment_terminal_recovery_reconciliation_failed")
        verified = self._read_verified_action_phase(
            str(selected_ref.artifact_id), selected_ref=selected_ref
        )
        if verified.receipt != recovered:
            raise ValueError("candidate_experiment_terminal_recovery_readback_failed")
        owner_service = getattr(self._core_source_resolver, "__self__", None)
        if type(owner_service) is not ControlPlaneService:
            raise ValueError("candidate_experiment_terminal_recovery_history_owner_missing")
        history = verify_candidate_experiment_terminal_history(
            control_service=owner_service,
            head=predecessor_head,
            terminal_ref=selected_ref,
        )
        if (
            type(history) is not CandidateExperimentTerminalHistory
            or history.head != predecessor_head
            or history.terminal_ref != selected_ref
            or history.terminal != recovered
            or history.frontier_after is not None
        ):
            raise ValueError("candidate_experiment_terminal_recovery_history_not_established")
        _revalidate_candidate_experiment_reentry_owner(owner)
        if self.get_head(expected) != predecessor_head:
            raise ValueError("candidate_experiment_terminal_recovery_predecessor_changed")
        return recovered, selected_ref

    def recover_candidate_terminal(
        self, expected: AcquisitionCandidateRouteLoopReceipt
    ) -> tuple[AcquisitionCandidateRouteLoopReceipt, ArtifactRef]:
        """Recover the exact saved terminal for the current pending action."""
        return self._recover_candidate_terminal(expected, recover_generated_at=False)

    def recover_candidate_terminal_from_event(
        self, expected: AcquisitionCandidateRouteLoopReceipt
    ) -> tuple[AcquisitionCandidateRouteLoopReceipt, ArtifactRef]:
        """Recover the unique original terminal timestamp from its owner event.

        Every other field must match the freshly reconciled expected terminal.
        The caller must revalidate the live action and frontier before committing.
        """
        return self._recover_candidate_terminal(expected, recover_generated_at=True)

    def _recover_candidate_terminal(
        self, expected: AcquisitionCandidateRouteLoopReceipt, *, recover_generated_at: bool
    ) -> tuple[AcquisitionCandidateRouteLoopReceipt, ArtifactRef]:
        """Read a unique selected event; missing evidence remains unresolved."""
        from polisyos.runtime.quality.acquisition_evaluation import _candidate_model_values_same

        if type(expected) is not AcquisitionCandidateRouteLoopReceipt:
            raise ValueError("candidate_terminal_recovery_untyped")
        current = self.get_head(expected)
        if (
            current is None
            or current.receipt_ref != expected.predecessor_receipt_ref
            or current.receipt_phase != "candidate_input_reentry_pending"
        ):
            raise ValueError("candidate_terminal_recovery_predecessor_changed")
        prior = self.verify_action_head(current)
        if not self._same_action_identity(expected, prior.latest_receipt):
            raise ValueError("candidate_terminal_recovery_identity_mismatch")

        limit = 500
        events = self._event_log.list_events(
            run_id=expected.run_id, job_id=expected.job_id, limit=limit
        )
        if len(events) >= limit:
            raise ValueError("candidate_terminal_recovery_event_inventory_incomplete")
        prefix = f"evt_acquisition_{expected.action_generation}_loop_terminal_"
        matching = tuple(
            row.event
            for row in events
            if row.event.event_type == "polisyos.runtime.acquisition.route_loop.v3"
            and row.event.event_id.startswith(prefix)
            and row.event.event_subject
            == f"run/{expected.run_id}/job/{expected.job_id}/acquisition/{expected.receipt_phase}"
        )
        if len(matching) != 1 or not matching[0].payload_ref:
            raise ValueError("candidate_terminal_recovery_event_not_unique")
        event = matching[0]
        receipt_id = artifacts.ArtifactID.model_validate(event.payload_ref)
        inventory = getattr(self._artifact_store, "inventory_snapshot", None)
        if not callable(inventory):
            raise ValueError("candidate_terminal_recovery_inventory_unavailable")
        snapshot = inventory(artifact_id=receipt_id)
        if snapshot.verdict != "pass":
            raise ValueError("candidate_terminal_recovery_inventory_unverified")
        selected: dict[str, tuple[AcquisitionCandidateRouteLoopReceipt, ArtifactRef]] = {}
        for entry in snapshot.entries:
            manifest = entry.manifest
            producer = manifest.producer
            if (
                manifest.kind != "runtime_quality.acquisition_route_loop_receipt"
                or manifest.media_type != "application/json"
                or producer is None
                or producer.component != "polisyos.runtime.acquisition_route_loop"
                or producer.version != "2026.08.28+ds15-c02"
            ):
                continue
            ref = artifact_ref_for_manifest(manifest)
            phase = self._read_verified_action_phase(str(receipt_id), selected_ref=ref)
            receipt = phase.receipt
            if type(receipt) is not AcquisitionCandidateRouteLoopReceipt:
                raise ValueError("candidate_terminal_recovery_event_conflict")
            expected_receipt = (
                expected.model_copy(update={"generated_at": receipt.generated_at})
                if recover_generated_at
                else expected
            )
            expected_suffix = hashlib.sha256(
                to_canonical_bytes(receipt.model_dump(mode="json"), CanonSpec(forbid_floats=False))
            ).hexdigest()
            if (
                not _candidate_model_values_same(receipt, expected_receipt)
                or phase.event != event
                or event.event_id != prefix + expected_suffix
            ):
                raise ValueError("candidate_terminal_recovery_event_conflict")
            profile = ref.manifest_profile_sha256
            if profile is None:
                raise ValueError("candidate_terminal_recovery_profile_missing")
            selected[profile] = (receipt, ref)
        if len(selected) != 1:
            raise ValueError("candidate_terminal_recovery_profile_not_unique")
        after = self._event_log.list_events(
            run_id=expected.run_id, job_id=expected.job_id, limit=limit
        )
        if len(after) >= limit or after != events:
            raise ValueError("candidate_terminal_recovery_event_inventory_changed")
        if self.get_head(expected) != current:
            raise ValueError("candidate_terminal_recovery_predecessor_changed")
        return next(iter(selected.values()))

    def _candidate_prior_closure(
        self, terminal: AcquisitionRouteLoopReceipt | AcquisitionCandidateRouteLoopReceipt
    ) -> VerifiedAcquisitionRouteClosure:
        """Resolve only the independently verified action generations before this terminal."""
        if self._core_source_resolver is None:
            raise ValueError("acquisition_candidate_source_owner_unavailable")
        from polisyos.runtime.quality.acquisition_route_loop import AcquisitionRouteLoop
        from polisyos.runtime.quality.agent_action_authority import agent_action_content_hash

        sink = self
        cutoff = terminal.action_generation

        class _PriorOutcomeReader:
            def action_outcomes(self, **scope: str) -> tuple[VerifiedAcquisitionActionOutcome, ...]:
                heads = tuple(
                    sorted(
                        sink._control_store.list_acquisition_action_heads(**scope),
                        key=lambda head: head.action_generation,
                    )
                )
                prior = tuple(head for head in heads if head.action_generation < cutoff)
                if tuple(head.action_generation for head in prior) != tuple(range(1, cutoff)):
                    raise ValueError("acquisition_candidate_prior_history_incomplete")
                outcomes = tuple(sink.verify_action_head(head) for head in prior)
                if any(
                    not isinstance(
                        outcome.latest_receipt,
                        (
                            AcquisitionRouteLoopReceipt,
                            AcquisitionRouteLoopReceiptV2,
                            AcquisitionCandidateRouteLoopReceipt,
                        ),
                    )
                    for outcome in outcomes
                ):
                    raise ValueError("acquisition_candidate_prior_history_nonterminal")
                after = tuple(
                    sorted(
                        sink._control_store.list_acquisition_action_heads(**scope),
                        key=lambda head: head.action_generation,
                    )
                )
                if after != heads:
                    raise ValueError("acquisition_candidate_prior_history_changed")
                return outcomes

        prior = AcquisitionRouteLoop(
            control_store=self._control_store,
            artifact_store=self._artifact_store,
            event_log=self._event_log,
            core_source_resolver=self._core_source_resolver,
            tenant_id=terminal.tenant_id,
            cell_id=terminal.cell_id,
            action_outcome_reader=_PriorOutcomeReader(),
        ).resolve_current_route(
            run_id=terminal.run_id, route_id=terminal.route_id, before_action_generation=cutoff
        )
        if (
            prior.source_job_id != terminal.source_job_id
            or prior.route_id != terminal.route_id
            or prior.compiled_ref != terminal.compiled_ref
            or agent_action_content_hash(prior.planner_report) != terminal.planner_report_hash
            or prior.cost_basis_hash != terminal.cost_basis_hash
        ):
            raise ValueError("acquisition_candidate_prior_source_mismatch")
        return prior

    def _verify_candidate_reentry_terminal(
        self,
        terminal: AcquisitionRouteLoopReceipt
        | AcquisitionRouteLoopReceiptV2
        | AcquisitionCandidateRouteLoopReceipt,
    ) -> None:
        """Replay the selected candidate lineage before exposing a terminal head."""
        from polisyos.runtime.quality.candidate_source_reentry_history import (
            verify_candidate_source_reentry_history,
        )

        if (
            not isinstance(
                terminal, (AcquisitionRouteLoopReceipt, AcquisitionCandidateRouteLoopReceipt)
            )
            or terminal.candidate_action_ref is None
            or terminal.candidate_reentry_ref is None
        ):
            raise ValueError("acquisition_candidate_terminal_profile_missing")
        reentry = verify_candidate_source_reentry_history(
            artifact_store=self._artifact_store,
            event_log=self._event_log,
            control_store=self._control_store,
            receipt_ref=terminal.candidate_reentry_ref,
            expected_tenant_id=terminal.tenant_id,
            expected_cell_id=terminal.cell_id,
            expected_run_id=terminal.run_id,
            expected_source_job_id=terminal.source_job_id,
            expected_action_job_id=terminal.job_id,
            expected_route_id=terminal.route_id,
            expected_action_generation=terminal.action_generation,
            expected_selected_action_ref=terminal.candidate_action_ref,
        )
        prior = self._candidate_prior_closure(terminal)
        if prior.source_cycle.cycle_index != reentry.source_cycle_index:
            raise ValueError("acquisition_candidate_prior_source_mismatch")
        from polisyos.runtime.quality.generation_cycle import validate_candidate_source_continuation

        validate_candidate_source_continuation(prior.generation_run, reentry)
        owner = getattr(self._core_source_resolver, "__self__", None)
        if type(owner) is not ControlPlaneService:
            raise ValueError("acquisition_candidate_budget_owner_unavailable")
        from polisyos.core.artifacts import load_core_json_artifact
        from polisyos.runtime.quality.candidate_acquisition_action import (
            CandidateAcquisitionActionReceipt,
        )

        action = CandidateAcquisitionActionReceipt.model_validate(
            load_core_json_artifact(self._artifact_store, terminal.candidate_action_ref)
        )
        owner.verify_candidate_source_budget_window_historical(closure=prior, action=action)

    def _persist_receipt(
        self,
        typed: AcquisitionRoutePhaseReceipt
        | AcquisitionCandidateExperimentPhaseReceipt
        | AcquisitionCandidateExperimentTerminalReceipt
        | AcquisitionRouteLoopReceipt
        | AcquisitionRouteLoopReceiptV2,
        *,
        artifact_kind: str,
        schema_name: str,
        event_type: str,
        event_suffix: str,
        receipt_type: type[AcquisitionRoutePhaseReceipt]
        | type[AcquisitionCandidateExperimentPhaseReceipt]
        | type[AcquisitionRouteLoopReceipt]
        | type[AcquisitionRouteLoopReceiptV2]
        | type[AcquisitionCandidateExperimentTerminalReceipt],
        receipt_label: str,
        candidate_frontier_cas: AcquisitionEvaluationFrontierCAS | None = None,
        candidate_experiment_request: object | None = None,
        candidate_experiment_orphan_ref: ArtifactRef | None = None,
        pending_authorization_cas: PendingAcquisitionActionAuthorizationCAS | None = None,
        scoped_ordinary_request: bool = False,
    ) -> AcquisitionActionHeadRecord | _PreparedAcquisitionActionHeadPublication:
        """Persist one strict receipt family before advancing its shared action head."""

        if pending_authorization_cas is not None and (
            type(pending_authorization_cas) is not PendingAcquisitionActionAuthorizationCAS
            or type(typed) is not AcquisitionCandidateExperimentPhaseReceipt
            or typed.receipt_phase != "authorization_refreshed"
            or candidate_experiment_request is None
        ):
            raise ValueError("candidate_experiment_refresh_pending_cas_invalid")
        if (
            isinstance(typed, AcquisitionCandidateExperimentTerminalReceiptV2)
            and type(typed) is not AcquisitionCandidateExperimentTerminalReceiptV2
        ):
            raise ValueError("candidate_experiment_reuse_terminal_owner_not_established")
        if (
            isinstance(typed, AcquisitionCandidateRouteLoopReceipt)
            and candidate_frontier_cas is None
        ):
            raise ValueError("acquisition_candidate_frontier_not_established")
        if (
            type(typed) is AcquisitionCandidateExperimentTerminalReceipt
            and candidate_frontier_cas is not None
        ):
            raise ValueError("candidate_experiment_terminal_frontier_is_owner_derived")
        verified_pending_origin = None
        pending_origin_owner = None
        if (
            type(typed) is AcquisitionCandidateExperimentPhaseReceipt
            and candidate_experiment_request is None
        ):
            self._verify_candidate_experiment_live_authority(typed)
        elif type(typed) is AcquisitionCandidateExperimentPhaseReceipt:
            checked = self._verify_candidate_experiment_prejob_live_authority(
                typed, candidate_experiment_request
            )
            if pending_authorization_cas is not None and checked is not None:
                verified_pending_origin, pending_origin_owner = checked
        current = self.get_head(typed)
        if (
            verified_pending_origin is not None
            and current != verified_pending_origin.current_action_head
        ):
            raise ValueError("candidate_experiment_refresh_pending_head_changed")
        reuse_owner = None
        if type(typed) is AcquisitionCandidateExperimentTerminalReceiptV2:
            if current is None or current.receipt_phase != "executing":
                raise ValueError("candidate_experiment_reuse_terminal_owner_not_established")
            from polisyos.runtime.quality.acquisition_evaluation_dispatch import (
                require_candidate_experiment_reuse_terminal_fence,
            )

            reuse_owner = require_candidate_experiment_reuse_terminal_fence(
                typed, predecessor_head=current
            )
            reuse_owner._require_live_pa2()
        if (current is None and typed.predecessor_receipt_ref is not None) or (
            current is not None and typed.predecessor_receipt_ref != current.receipt_ref
        ):
            raise ValueError("acquisition_action_predecessor_conflict")
        scoped_ordinary = scoped_ordinary_request
        if current is not None:
            if reuse_owner is not None:
                prior_origin, _prior, _basis = reuse_owner.replay()
                previous_chain = self._verified_candidate_experiment_phase_chain(
                    current,
                    verified_origin=prior_origin,
                    reuse_verified_origin=True,
                    candidate_reuse_selection=reuse_owner.selection,
                    expected_control_payload_ref=reuse_owner.control_payload_ref,
                )
                previous_receipt = previous_chain[-1].receipt
            else:
                previous = (
                    self._verify_action_head_with_origin(
                        current, verified_origin=verified_pending_origin
                    )
                    if verified_pending_origin is not None
                    else self.verify_action_head(current)
                )
                previous_chain = previous.phase_chain
                previous_receipt = previous.latest_receipt
            scoped_ordinary = _uses_scoped_ordinary_acquisition_events(previous_chain[0])
            if type(typed) in {
                AcquisitionCandidateExperimentPhaseReceipt,
                AcquisitionCandidateExperimentTerminalReceipt,
                AcquisitionCandidateExperimentTerminalReceiptV2,
            }:
                identity_matches = self._candidate_experiment_transition_identity(
                    previous_receipt, typed
                )
            else:
                identity_matches = self._same_action_identity(typed, previous_receipt)
            if not identity_matches:
                raise ValueError("acquisition_action_predecessor_identity_mismatch")
            allowed = self._allowed_predecessor_phases(typed)
            if allowed is None or current.receipt_phase not in allowed:
                raise ValueError("acquisition_action_phase_transition_invalid")
            if typed.receipt_phase != "authorization_refreshed" and any(
                item.receipt.receipt_phase == typed.receipt_phase for item in previous_chain
            ):
                raise ValueError("acquisition_action_phase_duplicate")
        elif self._allowed_predecessor_phases(typed) != frozenset():
            raise ValueError("acquisition_action_phase_root_invalid")
        _replay_native_acquisition_receipt_profile(
            artifact_store=self._artifact_store,
            event_log=self._event_log,
            control_store=self._control_store,
            receipt=typed,
        )
        payload = typed.model_dump(mode="json")
        canon_spec = CanonSpec(forbid_floats=False)
        generated_at = typed.generated_at.isoformat()
        input_refs = _acquisition_route_receipt_inputs(typed)
        writer = write_runtime_authority_artifact
        writer_payload: object = payload
        if isinstance(typed, AcquisitionCandidateRouteLoopReceipt):
            from polisyos.runtime.http.services.control.artifacts import (
                _recover_candidate_terminal_authority_artifact,
            )
            from polisyos.runtime.quality.acquisition_evaluation_dispatch import (
                _require_candidate_terminal_recovery_intent,
            )

            _require_candidate_terminal_recovery_intent(typed)
            writer = _recover_candidate_terminal_authority_artifact
            writer_payload = typed
        result = writer(
            self._artifact_store,
            self._event_log,
            writer_payload,
            ArtifactWriteOptions(
                kind=artifact_kind,
                media_type="application/json",
                schema=SchemaInfo(
                    name=schema_name,
                    version=typed.schema_version.rsplit("@", 1)[-1],
                ),
                producer=ProducerInfo(
                    component="polisyos.runtime.acquisition_route_loop",
                    version="2026.08.28+ds15-c02",
                ),
                governance=ArtifactGovernanceInfo(classification="internal"),
                inputs=(
                    [
                        input_ref_from_artifact_ref(
                            typed.reuse_occurrence_ref,
                            role="candidate_experiment_reuse_occurrence",
                        )
                    ]
                    if type(typed) is AcquisitionCandidateExperimentTerminalReceiptV2
                    else _acquisition_route_receipt_selected_inputs(typed)
                ),
            ),
            evidence_id=typed.receipt_id,
            evidence_class="authority_bearing",
            authority_role="producer_authority",
            provenance_kind="runtime_emitted",
            owner="team-runtime-quality",
            reader_contract="runtime.acquisition_route_loop.reader",
            reader_contract_version="1.0",
            tenant_id=typed.tenant_id,
            cell_id=typed.cell_id,
            run_id=typed.run_id,
            job_id=typed.job_id,
            trace_id=f"trace-{typed.job_id}",
            span_id=f"span-{typed.receipt_phase}",
            parent_span_id=None,
            requested_execution_profile="governed",
            effective_execution_profile="governed",
            phase="acquisition_route_loop",
            generated_at=generated_at,
            as_of_time=generated_at,
            same_input_closure={
                "closure_id": f"acquisition-route:{typed.receipt_id}",
                "status": "closed",
                "run_id": typed.run_id,
                "job_id": typed.job_id,
                "tenant_id": typed.tenant_id,
                "cell_id": typed.cell_id,
                "evidence_input_refs": input_refs,
                "closure_sha256": typed.route_id,
            },
            input_refs=input_refs,
            effective_mode_ref=typed.route_id,
            degradation_ledger_ref=None,
            semantic_binding_ref=(
                str(typed.authority_decision_ref.artifact_id)
                if type(typed)
                in {
                    AcquisitionCandidateExperimentPhaseReceipt,
                    AcquisitionCandidateExperimentTerminalReceipt,
                    AcquisitionCandidateExperimentTerminalReceiptV2,
                }
                else typed.cost_basis_hash
            ),
            validation_status="pass",
            blocking_status=(
                "blocking"
                if typed.recovery_state == "reentry_recovery_required"
                or (
                    type(typed)
                    in {
                        AcquisitionCandidateExperimentTerminalReceipt,
                        AcquisitionCandidateExperimentTerminalReceiptV2,
                    }
                    and typed.terminal_outcome == "candidate_blocked"
                )
                else "non_blocking"
            ),
            governance=GovernanceMetadata(
                classification="internal",
                authority_boundary="runtime.acquisition_route_loop",
                pii="none",
                retention_policy="runtime-quality-90d",
                review_status="runtime_verified",
                override_policy="no_override",
                approval_policy="pa2_ds9_decision_required",
            ),
            event_id=_acquisition_route_event_id(
                typed,
                event_suffix,
                scoped_ordinary=(
                    scoped_ordinary
                    and _scoped_ordinary_acquisition_event_suffix(typed) == event_suffix
                ),
            ),
            event_source="polisyos.runtime.quality.acquisition_route_loop",
            event_type=event_type,
            event_subject=(
                f"run/{typed.run_id}/job/{typed.job_id}/acquisition/{typed.receipt_phase}"
            ),
            state_before=(current.receipt_phase if current is not None else None),
            state_after=typed.receipt_phase,
            canon_spec=canon_spec,
        )
        receipt_ref = str(result.cas_ref.artifact_id)
        selected_receipt = (
            result.cas_ref
            if isinstance(typed, AcquisitionCandidateRouteLoopReceipt)
            or type(typed)
            in {
                AcquisitionCandidateExperimentTerminalReceipt,
                AcquisitionCandidateExperimentTerminalReceiptV2,
            }
            else None
        )
        selected_experiment_phase = (
            result.cas_ref if type(typed) is AcquisitionCandidateExperimentPhaseReceipt else None
        )
        selected_native_ref = (
            result.cas_ref if _native_acquisition_receipt_selected_inputs(typed) else None
        )
        selected_action_ref = selected_receipt or selected_experiment_phase or selected_native_ref
        if selected_receipt is not None and (
            selected_receipt.manifest_profile_sha256 is None
            or set(type(selected_receipt).model_fields) - set(ArtifactRef.model_fields)
        ):
            raise ValueError("acquisition_candidate_terminal_profile_not_selected")
        if selected_experiment_phase is not None and (
            selected_experiment_phase.manifest_profile_sha256 is None
            or set(type(selected_experiment_phase).model_fields) - set(ArtifactRef.model_fields)
        ):
            raise ValueError("candidate_experiment_phase_profile_not_selected")
        if candidate_experiment_orphan_ref is not None and (
            type(typed) is not AcquisitionCandidateExperimentTerminalReceipt
            or selected_receipt is None
            or artifacts.artifact_ref_identity_key(selected_receipt)
            != artifacts.artifact_ref_identity_key(candidate_experiment_orphan_ref)
        ):
            raise ValueError("candidate_experiment_terminal_orphan_profile_changed")
        if result.payload_sha256 != receipt_ref.removeprefix("sha256:"):
            raise RuntimeError(f"acquisition_{receipt_label}_payload_hash_mismatch")
        report = reconcile_authority_ref(
            artifact_store=self._artifact_store,
            event_log=self._event_log,
            cas_ref=selected_action_ref if selected_action_ref is not None else receipt_ref,
            expected_tenant_id=typed.tenant_id,
            expected_cell_id=typed.cell_id,
            expected_run_id=typed.run_id,
            expected_job_id=typed.job_id,
        )
        loaded = receipt_type.model_validate(
            read_core_json_artifact(
                self._artifact_store,
                selected_action_ref if selected_action_ref is not None else receipt_ref,
            ).value
        )
        manifest = read_core_manifest_profile(
            self._artifact_store,
            selected_action_ref if selected_action_ref is not None else receipt_ref,
        )[0]
        schema = manifest.artifact_schema
        if isinstance(typed, AcquisitionCandidateRouteLoopReceipt):
            from polisyos.runtime.quality.acquisition_evaluation import _candidate_model_values_same

            receipt_matches = _candidate_model_values_same(loaded, typed)
        else:
            receipt_matches = loaded == typed
        if (
            not receipt_matches
            or report.durable_event_id is None
            or manifest.kind != artifact_kind
            or schema is None
            or schema.name != schema_name
            or schema.version != typed.schema_version.rsplit("@", 1)[-1]
            or (
                selected_action_ref is not None
                and artifacts.artifact_ref_identity_key(artifact_ref_for_manifest(manifest))
                != artifacts.artifact_ref_identity_key(selected_action_ref)
            )
        ):
            raise RuntimeError(f"acquisition_{receipt_label}_readback_failed")
        frontier_cas = None
        if isinstance(typed, AcquisitionRouteLoopReceiptV2):
            from polisyos.runtime.quality.acquisition_evaluation_dispatch import (
                acquisition_terminal_frontier_cas,
            )

            frontier_cas = acquisition_terminal_frontier_cas(
                typed,
                artifact_store=self._artifact_store,
                control_store=self._control_store,
            )
        elif isinstance(typed, AcquisitionCandidateRouteLoopReceipt):
            from polisyos.runtime.quality.acquisition_evaluation_dispatch import (
                _require_candidate_terminal_recovery_intent,
                candidate_terminal_frontier_cas,
            )

            _require_candidate_terminal_recovery_intent(typed)
            frontier_cas = candidate_terminal_frontier_cas(
                typed, artifact_store=self._artifact_store, control_store=self._control_store
            )
            if frontier_cas != candidate_frontier_cas or self.get_head(typed) != current:
                raise ValueError("candidate_terminal_recovery_frontier_changed")
        elif type(typed) is AcquisitionCandidateExperimentTerminalReceiptV2:
            if current is None or selected_receipt is None:
                raise ValueError("candidate_experiment_reuse_terminal_owner_not_established")
            from polisyos.runtime.quality.acquisition_evaluation_dispatch import (
                candidate_experiment_reuse_terminal_frontier_cas,
            )

            frontier_cas = candidate_experiment_reuse_terminal_frontier_cas(
                typed,
                terminal_ref=selected_receipt,
                artifact_store=self._artifact_store,
                control_store=self._control_store,
            )
            if self.get_head(typed) != current:
                raise ValueError("candidate_experiment_reuse_terminal_predecessor_changed")
        elif type(typed) is AcquisitionCandidateExperimentTerminalReceipt:
            if current is None or current.receipt_phase != "candidate_input_reentry_pending":
                raise ValueError("candidate_experiment_terminal_predecessor_not_current")
            if selected_receipt is None:
                raise ValueError("candidate_experiment_terminal_profile_not_selected")
            from polisyos.runtime.quality.acquisition_evaluation_dispatch import (
                candidate_experiment_terminal_frontier_cas,
            )

            frontier_cas = candidate_experiment_terminal_frontier_cas(
                typed,
                terminal_ref=selected_receipt,
                artifact_store=self._artifact_store,
                control_store=self._control_store,
            )
            if self.get_head(typed) != current:
                raise ValueError("candidate_experiment_terminal_predecessor_changed")
        elif type(typed) is AcquisitionCandidateExperimentPhaseReceipt:
            if self.get_head(typed) != current:
                raise ValueError("candidate_experiment_action_head_changed")
            if candidate_experiment_request is not None and pending_authorization_cas is None:
                self._verify_candidate_experiment_prejob_live_authority(
                    typed, candidate_experiment_request
                )
                if (
                    selected_experiment_phase is None
                    or selected_experiment_phase.manifest_profile_sha256 is None
                ):
                    raise ValueError("candidate_experiment_phase_profile_not_selected")
                return self._prepared_experiment_phase_publication(
                    typed,
                    candidate_experiment_request,
                    receipt_ref=receipt_ref,
                    receipt_manifest_profile_sha256=(
                        selected_experiment_phase.manifest_profile_sha256
                    ),
                    durable_event_id=report.durable_event_id,
                )
            self._verify_candidate_experiment_live_authority(typed)
        head = self._control_store.advance_acquisition_action_head(
            tenant_id=typed.tenant_id,
            cell_id=typed.cell_id,
            run_id=typed.run_id,
            source_job_id=typed.source_job_id,
            route_id=typed.route_id,
            action_generation=typed.action_generation,
            expected_head_generation=(current.head_generation if current is not None else 0),
            receipt_ref=receipt_ref,
            receipt_sha256=receipt_ref,
            durable_event_id=report.durable_event_id,
            coarse_phase=typed.coarse_phase,
            receipt_phase=typed.receipt_phase,
            recovery_state=typed.recovery_state,
            job_id=typed.job_id,
            predecessor_receipt_ref=typed.predecessor_receipt_ref,
            frontier_cas=frontier_cas,
            receipt_manifest_profile_sha256=(
                selected_action_ref.manifest_profile_sha256
                if selected_action_ref is not None
                else None
            ),
            pending_authorization_cas=pending_authorization_cas,
        )
        if self.get_head(typed) != head:
            raise RuntimeError("acquisition_action_head_readback_failed")
        if selected_action_ref is not None and (
            getattr(head, "receipt_manifest_profile_sha256", None)
            != selected_action_ref.manifest_profile_sha256
        ):
            raise RuntimeError("acquisition_action_receipt_profile_readback_failed")
        if verified_pending_origin is not None and pending_origin_owner is not None:
            # This transaction changed the pending head. Reopen the configured
            # source and exact head set without unfolding verified terminal history.
            readback_origin = pending_origin_owner._revalidate_candidate_experiment_execute_origin(
                origin=replace(verified_pending_origin, current_action_head=None),
                request=cast(
                    "CandidateExperimentRouteMutationRequest", candidate_experiment_request
                ),
                expected_head=head,
            )
            verified = self._verify_action_head_with_origin(head, verified_origin=readback_origin)
        else:
            verified = self.verify_action_head(head)
        if isinstance(typed, AcquisitionCandidateRouteLoopReceipt):
            readback_matches = _candidate_model_values_same(verified.latest_receipt, typed)
        else:
            readback_matches = verified.latest_receipt == typed
        if not readback_matches:
            raise RuntimeError("acquisition_action_chain_readback_failed")
        return head


_CustodyResult = TypeVar("_CustodyResult")


class HumanDecisionAuthoritySink:
    """Narrow persistence boundary for custodied human-decision records."""

    __slots__ = ("_artifact_store", "_event_log", "_reservation_store")

    def __init__(
        self,
        *,
        artifact_store: ArtifactStore,
        event_log: RuntimeDiagnosticEventLog,
        reservation_store: ControlPlaneStore,
    ) -> None:
        self._artifact_store = artifact_store
        self._event_log = event_log
        self._reservation_store = reservation_store

    def run_custody_operation(self, operation: Callable[[], _CustodyResult]) -> _CustodyResult:
        """Keep a whole fenced operation on the guarded transaction owner."""

        return run_guarded_dependency_operation(self._reservation_store, operation)

    def reserve_action(
        self,
        *,
        tenant_id: str,
        governed_action_key: str,
        reservation_id: str,
        binding_sha256: str,
        now: datetime,
        lease_seconds: int,
        record_valid_until: datetime,
    ) -> HumanDecisionReservationResult:
        """Reserve the sole live generation for an exact governed action."""

        return self._reservation_store.reserve_human_decision_action(
            tenant_id=tenant_id,
            governed_action_key=governed_action_key,
            reservation_id=reservation_id,
            binding_sha256=binding_sha256,
            now=now,
            lease_seconds=lease_seconds,
            record_valid_until=record_valid_until,
        )

    def get_reservation(
        self,
        *,
        tenant_id: str,
        governed_action_key: str,
    ) -> HumanDecisionReservationRecord | None:
        """Derive the newest immutable reservation generation."""

        return self._reservation_store.get_human_decision_reservation(
            tenant_id=tenant_id,
            governed_action_key=governed_action_key,
        )

    def get_reservation_generation(
        self,
        *,
        tenant_id: str,
        governed_action_key: str,
        reservation_version: int,
    ) -> HumanDecisionReservationRecord | None:
        """Read one exact reservation generation."""

        return self._reservation_store.get_human_decision_reservation_generation(
            tenant_id=tenant_id,
            governed_action_key=governed_action_key,
            reservation_version=reservation_version,
        )

    def _human_decision_record_manifest_views(
        self,
    ) -> tuple[tuple[ArtifactRef, ArtifactManifest], ...]:
        """Select complete, stable human-decision CAS manifest views before Core reads."""
        from polisyos.core.artifacts.store import (
            CASManifestInventoryEntry,
            CASManifestInventorySnapshot,
        )

        kind = "runtime_quality.agent_action_human_decision"
        inventory = getattr(self._artifact_store, "manifest_inventory_snapshot", None)
        if not callable(inventory):
            raise RuntimeError("human-decision reconciliation CAS manifest inventory unavailable")
        snapshot = inventory(kind=kind)
        if type(snapshot) is not CASManifestInventorySnapshot:
            raise RuntimeError("human-decision reconciliation CAS manifest inventory untyped")
        if snapshot.verdict != "pass":
            raise RuntimeError(
                "human-decision reconciliation CAS manifest scan failed"
                + (f": {snapshot.reason}" if snapshot.reason else "")
            )

        selected: dict[
            tuple[str, str, str, str | None],
            tuple[ArtifactRef, ArtifactManifest, str, int],
        ] = {}
        for entry in snapshot.entries:
            if type(entry) is not CASManifestInventoryEntry:
                raise RuntimeError("human-decision reconciliation CAS manifest entry untyped")
            manifest = entry.manifest
            if manifest.kind != kind:
                raise RuntimeError("human-decision reconciliation CAS manifest kind changed")
            selected_ref = artifact_ref_for_manifest(manifest)
            selected_identity = artifact_ref_identity_key(selected_ref)
            if (
                selected_ref.manifest_profile_sha256 != entry.manifest_profile_sha256
                or (
                    entry.artifact_ref.artifact_id
                    if isinstance(entry.artifact_ref, ArtifactRef)
                    else entry.artifact_ref
                )
                != selected_ref.artifact_id
                or (
                    isinstance(entry.artifact_ref, ArtifactRef)
                    and artifact_ref_identity_key(entry.artifact_ref) != selected_identity
                )
            ):
                raise RuntimeError("human-decision reconciliation CAS manifest identity changed")
            observed = (
                selected_ref,
                manifest,
                entry.manifest_sha256,
                entry.manifest_byte_size,
            )
            existing = selected.get(selected_identity)
            if existing is not None:
                if existing != observed:
                    raise RuntimeError(
                        "human-decision reconciliation CAS manifest identity conflict"
                    )
                continue
            selected[selected_identity] = observed

        views: list[tuple[ArtifactRef, ArtifactManifest]] = []
        for identity, (selected_ref, expected_manifest, _sha256, _size) in selected.items():
            try:
                actual_manifest, _declaration = read_core_manifest_profile(
                    self._artifact_store,
                    selected_ref,
                    manifest_profile_sha256=selected_ref.manifest_profile_sha256,
                )
            except CanonicalProfileRefusalError:
                raise
            except Exception as exc:
                raise RuntimeError(
                    "human-decision reconciliation selected manifest read failed"
                ) from exc
            if (
                artifact_ref_identity_key(artifact_ref_for_manifest(actual_manifest)) != identity
                or actual_manifest != expected_manifest
            ):
                raise RuntimeError("human-decision reconciliation selected manifest changed")
            views.append((selected_ref, actual_manifest))
        return tuple(views)

    def human_decision_record_views(self) -> tuple[tuple[ArtifactRef, ArtifactManifest], ...]:
        """Return the complete selected-record denominator without changing custody."""
        return self._human_decision_record_manifest_views()

    def hold_write_fence(
        self,
        *,
        tenant_id: str,
        governed_action_key: str,
        reservation_id: str,
        reservation_version: int,
        binding_sha256: str,
        acquired_at: datetime,
        expected_record_valid_until: datetime,
    ) -> AbstractContextManager[HumanDecisionWriteFence]:
        """Hold the exact reservation through record/event finalization."""

        return self._reservation_store.hold_human_decision_write_fence(
            tenant_id=tenant_id,
            governed_action_key=governed_action_key,
            reservation_id=reservation_id,
            reservation_version=reservation_version,
            binding_sha256=binding_sha256,
            acquired_at=acquired_at,
            expected_record_valid_until=expected_record_valid_until,
        )

    def hold_recovery_fence(
        self,
        *,
        tenant_id: str,
        governed_action_key: str,
        reservation_id: str,
        reservation_version: int,
    ) -> AbstractContextManager[HumanDecisionRecoveryFence]:
        """Hold one exact null-ref generation through CAS/event restoration."""

        return self._reservation_store.hold_human_decision_recovery_fence(
            tenant_id=tenant_id,
            governed_action_key=governed_action_key,
            reservation_id=reservation_id,
            reservation_version=reservation_version,
        )

    def mark_recovery_required(
        self,
        *,
        tenant_id: str,
        governed_action_key: str,
        reservation_id: str,
        reservation_version: int,
        record_ref: str | None = None,
        record_sha256: str | None = None,
        durable_event_id: str | None = None,
    ) -> HumanDecisionReservationRecord:
        """Freeze a partial generation pending independent reconciliation."""

        return self._reservation_store.mark_human_decision_recovery_required(
            tenant_id=tenant_id,
            governed_action_key=governed_action_key,
            reservation_id=reservation_id,
            reservation_version=reservation_version,
            record_ref=record_ref,
            record_sha256=record_sha256,
            durable_event_id=durable_event_id,
        )

    def reconcile_orphan_reservation(
        self,
        *,
        tenant_id: str,
        governed_action_key: str,
        reservation_id: str,
        reservation_version: int,
        verifier: artifacts.Ed25519Verifier,
        expected_signer_identity: str,
        expected_key_id: str,
        expected_cell_id: str | None,
        expected_run_id: str,
        expected_job_id: str,
        reconciled_at: datetime,
    ) -> HumanDecisionReservationRecord:
        """Make a signed/event-reconciled orphan historical without deleting it."""

        from polisyos.runtime.quality.design_axes.mandate_bounded_delegation import (
            HUMAN_DECISION_RECORD_V2,
            HumanDecisionRecord,
        )

        reservation = self.get_reservation_generation(
            tenant_id=tenant_id,
            governed_action_key=governed_action_key,
            reservation_version=reservation_version,
        )
        if (
            reservation is None
            or reservation.reservation_id != reservation_id
            or reservation.state != "recovery_required"
            or reservation.record_ref is None
            or reservation.record_ref != reservation.record_sha256
            or reservation.durable_event_id is None
        ):
            raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
        manifest = self.get_artifact_manifest(reservation.record_ref)
        schema = manifest.artifact_schema
        if (
            manifest.kind != "runtime_quality.agent_action_human_decision"
            or schema is None
            or schema.name != "polisyos.runtime.HumanDecisionRecord"
            or schema.version != "2.0"
        ):
            raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
        signature = self.verify_artifact_signature(
            reservation.record_ref,
            verifier,
            strict_identity=True,
        )
        if (
            not signature.ok
            or signature.signer_identity != expected_signer_identity
            or signature.key_id != expected_key_id
        ):
            raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
        report = self.reconcile_authority_artifact(
            reservation.record_ref,
            expected_tenant_id=tenant_id,
            expected_cell_id=expected_cell_id,
            expected_run_id=expected_run_id,
            expected_job_id=expected_job_id,
        )
        if report.durable_event_id != reservation.durable_event_id:
            raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
        record = HumanDecisionRecord.model_validate(
            read_core_json_artifact(self._artifact_store, reservation.record_ref).value
        )
        if (
            record.schema_version != HUMAN_DECISION_RECORD_V2
            or record.tenant_id != tenant_id
            or record.run_id != expected_run_id
            or record.governed_action_key != governed_action_key
            or record.reservation_id != reservation_id
            or record.reservation_version != reservation_version
            or record.binding_sha256 != reservation.binding_sha256
            or record.custody_signer_identity != expected_signer_identity
            or record.custody_key_id != expected_key_id
            or record.valid_until != reservation.record_valid_until
        ):
            raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
        return self._reservation_store._reconcile_orphan_human_decision_reservation(
            tenant_id=tenant_id,
            governed_action_key=governed_action_key,
            reservation_id=reservation_id,
            reservation_version=reservation_version,
            reconciled_at=reconciled_at,
        )

    def reconcile_null_ref_reservation(
        self,
        *,
        tenant_id: str,
        governed_action_key: str,
        reservation_id: str,
        reservation_version: int,
        verifier: artifacts.Ed25519Verifier,
        expected_signer_identity: str,
        expected_key_id: str,
        expected_cell_id: str | None,
        expected_run_id: str,
        expected_job_id: str,
        reconciled_at: datetime,
    ) -> HumanDecisionReservationRecord:
        """Discover and reconcile one signed orphan whose SQL refs rolled back."""

        def _restore() -> HumanDecisionReservationRecord:
            from polisyos.runtime.quality.design_axes.mandate_bounded_delegation import (
                HUMAN_DECISION_RECORD_V2,
                HumanDecisionRecord,
            )

            if getattr(self._event_log, "_store", None) is not self._reservation_store:
                raise RuntimeError("human-decision recovery requires the shared control store")
            with self.hold_recovery_fence(
                tenant_id=tenant_id,
                governed_action_key=governed_action_key,
                reservation_id=reservation_id,
                reservation_version=reservation_version,
            ) as fence:
                matches: list[tuple[ArtifactRef, ArtifactManifest, Mapping[str, Any]]] = []
                for selected_ref, manifest in self._human_decision_record_manifest_views():
                    try:
                        payload = read_core_json_artifact(self._artifact_store, selected_ref).value
                    except CanonicalProfileRefusalError:
                        raise
                    except Exception as exc:
                        raise RuntimeError("human-decision recovery CAS readback failed") from exc
                    if not isinstance(payload, Mapping):
                        raise RuntimeError("human-decision record payload is not an object")
                    if (
                        payload.get("reservation_id") == reservation_id
                        and payload.get("reservation_version") == reservation_version
                    ):
                        matches.append((selected_ref, manifest, payload))
                if len(matches) != 1:
                    raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
                selected_ref, manifest, payload = matches[0]
                record_ref = str(selected_ref.artifact_id)
                schema = manifest.artifact_schema
                if (
                    schema is None
                    or schema.name != "polisyos.runtime.HumanDecisionRecord"
                    or schema.version != "2.0"
                ):
                    raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
                try:
                    record = HumanDecisionRecord.model_validate(payload)
                except (TypeError, ValueError) as exc:
                    raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED") from exc
                reservation = fence.reservation
                if (
                    record.schema_version != HUMAN_DECISION_RECORD_V2
                    or record.tenant_id != tenant_id
                    or record.run_id != expected_run_id
                    or record.governed_action_key != governed_action_key
                    or record.reservation_id != reservation_id
                    or record.reservation_version != reservation_version
                    or record.binding_sha256 != reservation.binding_sha256
                    or record.valid_until != reservation.record_valid_until
                    or record.custody_signer_identity != expected_signer_identity
                    or record.custody_key_id != expected_key_id
                ):
                    raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
                signature = self.verify_artifact_signature(
                    selected_ref,
                    verifier,
                    strict_identity=True,
                )
                if (
                    not signature.ok
                    or signature.signer_identity != expected_signer_identity
                    or signature.key_id != expected_key_id
                ):
                    raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
                authority = manifest.authority
                if authority is None:
                    raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
                event_ref = resolve_authority_diagnostic_event_ref(
                    self._artifact_store,
                    authority,
                )
                event_manifest = read_core_manifest_profile(self._artifact_store, event_ref)[0]
                event_schema = event_manifest.artifact_schema
                if (
                    event_manifest.kind != DIAGNOSTIC_EVENT_ARTIFACT_KIND
                    or event_schema is None
                    or event_schema.name != DIAGNOSTIC_EVENT_SCHEMA_NAME
                    or event_schema.version != DIAGNOSTIC_EVENT_SCHEMA_VERSION
                ):
                    raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
                try:
                    event = DiagnosticEvent.model_validate(
                        read_core_json_artifact(self._artifact_store, event_ref).value
                    )
                except (TypeError, ValueError) as exc:
                    raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED") from exc
                if (
                    event.payload_ref != record_ref
                    or event.tenant_id != tenant_id
                    or event.run_id != expected_run_id
                    or event.job_id != expected_job_id
                    or (expected_cell_id is not None and event.cell_id != expected_cell_id)
                ):
                    raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
                self._event_log.append(
                    event,
                    payload_policy=DiagnosticEventPayloadPolicy(authority_bearing=True),
                )
                report = self.reconcile_authority_artifact(
                    selected_ref,
                    expected_tenant_id=tenant_id,
                    expected_cell_id=expected_cell_id,
                    expected_run_id=expected_run_id,
                    expected_job_id=expected_job_id,
                )
                if report.durable_event_id != event.event_id:
                    raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
                return fence.reconcile_orphan(
                    record_ref=record_ref,
                    record_sha256=record_ref,
                    durable_event_id=event.event_id,
                    reconciled_at=reconciled_at,
                )

        return self.run_custody_operation(_restore)

    def reconcile_empty_reservation(
        self,
        *,
        tenant_id: str,
        governed_action_key: str,
        reservation_id: str,
        reservation_version: int,
        reconciled_at: datetime,
    ) -> HumanDecisionReservationRecord:
        """Reconcile only after independently proving no record artifact exists."""

        reservation = self.get_reservation_generation(
            tenant_id=tenant_id,
            governed_action_key=governed_action_key,
            reservation_version=reservation_version,
        )
        if (
            reservation is None
            or reservation.reservation_id != reservation_id
            or reservation.state != "recovery_required"
            or reservation.record_ref is not None
            or reservation.record_sha256 is not None
            or reservation.durable_event_id is not None
        ):
            raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
        for selected_ref, _manifest in self._human_decision_record_manifest_views():
            try:
                payload = read_core_json_artifact(self._artifact_store, selected_ref).value
            except CanonicalProfileRefusalError:
                raise
            except Exception as exc:
                raise RuntimeError("human-decision reconciliation readback failed") from exc
            if not isinstance(payload, Mapping):
                raise RuntimeError("human-decision record payload is not an object")
            if (
                payload.get("reservation_id") == reservation_id
                and payload.get("reservation_version") == reservation_version
            ):
                raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
        return self._reservation_store._reconcile_empty_human_decision_reservation(
            tenant_id=tenant_id,
            governed_action_key=governed_action_key,
            reservation_id=reservation_id,
            reservation_version=reservation_version,
            reconciled_at=reconciled_at,
        )

    def ownership_evidence(
        self,
        *,
        tenant_id: str | None,
        cell_id: str | None,
    ) -> Mapping[str, object]:
        """Read active ownership-format evidence from the supplied runtime store."""

        read_evidence = getattr(self._artifact_store, "ownership_evidence", None)
        if not callable(read_evidence):
            raise RuntimeError("artifact_ownership_evidence_unavailable")
        evidence = read_evidence(tenant_id=tenant_id, cell_id=cell_id)
        if not isinstance(evidence, Mapping):
            raise RuntimeError("artifact_ownership_evidence_invalid")
        return dict(evidence)

    def ownership_scope_evidence(
        self,
        *,
        tenant_id: str | None,
        cell_id: str | None,
    ) -> Mapping[str, object]:
        """Read only the selected owner scope through the guarded artifact store.

        Args:
            tenant_id: Optional tenant override for the selected store scope.
            cell_id: Optional cell override for the selected store scope.

        Returns:
            The normalized tenant and optional cell for the selected scope.
        """

        read_scope = getattr(self._artifact_store, "ownership_scope_evidence", None)
        if callable(read_scope):
            evidence = read_scope(tenant_id=tenant_id, cell_id=cell_id)
        else:
            evidence = self.ownership_evidence(tenant_id=tenant_id, cell_id=cell_id)
        if not isinstance(evidence, Mapping):
            raise RuntimeError("artifact_ownership_evidence_invalid")
        return {key: evidence[key] for key in ("tenant_id", "cell_id") if key in evidence}

    def write_authority_artifact(
        self,
        payload: object,
        options: ArtifactWriteOptions,
        *,
        authority_fields: _AuthorityArtifactWriteFields,
    ) -> AuthorityArtifactWriteResult:
        """Persist through the existing CAS plus durable diagnostic event chain."""

        typed_authority_fields = TypeAdapter(_AuthorityArtifactWriteFields).validate_python(
            authority_fields,
            strict=True,
        )
        return write_runtime_authority_artifact(
            self._artifact_store,
            self._event_log,
            payload,
            options,
            **typed_authority_fields,
        )

    def reconcile_authority_artifact(
        self,
        artifact_ref: str | ArtifactRef,
        *,
        expected_tenant_id: str | None,
        expected_cell_id: str | None,
        expected_run_id: str | None,
        expected_job_id: str | None,
    ) -> AuthorityReconciliationReport:
        """Prove one CAS authority record has its durable diagnostic event."""

        report = reconcile_authority_ref(
            artifact_store=self._artifact_store,
            event_log=self._event_log,
            cas_ref=artifact_ref,
            expected_tenant_id=expected_tenant_id,
            expected_cell_id=expected_cell_id,
            expected_run_id=expected_run_id,
            expected_job_id=expected_job_id,
        )
        record_ref = (
            str(artifact_ref.artifact_id)
            if isinstance(artifact_ref, ArtifactRef)
            else str(artifacts.ArtifactID.model_validate(artifact_ref))
        )
        manifest = read_core_manifest_profile(self._artifact_store, artifact_ref)[0]
        authority = manifest.authority
        if authority is None:
            raise ValueError("human-decision authority manifest linkage is absent")
        event_id = resolve_authority_diagnostic_event_ref(self._artifact_store, authority)
        event_manifest = read_core_manifest_profile(self._artifact_store, event_id)[0]
        event_schema = event_manifest.artifact_schema
        if (
            event_manifest.kind != DIAGNOSTIC_EVENT_ARTIFACT_KIND
            or event_schema is None
            or event_schema.name != DIAGNOSTIC_EVENT_SCHEMA_NAME
            or event_schema.version != DIAGNOSTIC_EVENT_SCHEMA_VERSION
        ):
            raise ValueError("human-decision diagnostic event artifact changed")
        event = DiagnosticEvent.model_validate(
            read_core_json_artifact(self._artifact_store, event_id).value
        )
        durable_records = self._event_log.list_events(
            event_id=event.event_id,
            run_id=expected_run_id,
            job_id=expected_job_id,
            limit=100,
        )
        if (
            report.durable_event_id != event.event_id
            or event.payload_ref != record_ref
            or not any(getattr(record, "event", None) == event for record in durable_records)
        ):
            raise ValueError("human-decision diagnostic event binding changed")
        return report

    def has_artifact(self, artifact_ref: str | ArtifactRef) -> bool:
        """Return whether an exact content ref is present."""

        return bool(
            self._artifact_store.has(
                artifact_ref
                if isinstance(artifact_ref, ArtifactRef)
                else artifacts.ArtifactID.model_validate(artifact_ref)
            )
        )

    def get_artifact_bytes(self, artifact_ref: str | ArtifactRef) -> bytes:
        """Return exact CAS bytes for verification and model readback."""

        return self._artifact_store.get_bytes(
            artifact_ref
            if isinstance(artifact_ref, ArtifactRef)
            else artifacts.ArtifactID.model_validate(artifact_ref)
        )

    def get_artifact_json(self, artifact_ref: str | ArtifactRef) -> Any:  # noqa: ANN401
        """Decode one exact Core JSON view through the shared profile guard."""
        artifact_id = (
            artifact_ref
            if isinstance(artifact_ref, ArtifactRef)
            else artifacts.ArtifactID.model_validate(artifact_ref)
        )
        return read_core_json_artifact(self._artifact_store, artifact_id).value

    def get_artifact_manifest(self, artifact_ref: str | ArtifactRef) -> ArtifactManifest:
        """Return the exact CAS manifest for schema admission."""

        return self._artifact_store.get_manifest(
            artifact_ref
            if isinstance(artifact_ref, ArtifactRef)
            else artifacts.ArtifactID.model_validate(artifact_ref)
        )

    def get_artifact_manifest_bytes(self, artifact_ref: str | ArtifactRef) -> bytes:
        """Return manifest bytes bound by detached signatures."""

        return self._signed_artifact_store().get_manifest_bytes(
            artifact_ref
            if isinstance(artifact_ref, ArtifactRef)
            else artifacts.ArtifactID.model_validate(artifact_ref)
        )

    def get_artifact_signature(
        self, artifact_ref: str | ArtifactRef
    ) -> artifacts.DetachedSignature | None:
        """Return an existing detached signature without synthesizing one."""

        return self._signed_artifact_store().get_signature(
            artifact_ref
            if isinstance(artifact_ref, ArtifactRef)
            else artifacts.ArtifactID.model_validate(artifact_ref)
        )

    def sign_artifact(
        self,
        artifact_ref: str,
        signer: artifacts.Ed25519Signer,
        *,
        signer_identity: str,
    ) -> artifacts.DetachedSignature:
        """Sign one exact artifact only when no sidecar exists."""

        store = self._signed_artifact_store()
        artifact_id = artifacts.ArtifactID.model_validate(artifact_ref)
        if store.get_signature(artifact_id) is not None:
            raise ValueError("human-decision artifact already has a signature")
        return store.sign_artifact(
            artifact_id,
            signer,
            signer_identity=signer_identity,
        )

    def verify_artifact_signature(
        self,
        artifact_ref: str | ArtifactRef,
        verifier: artifacts.Ed25519Verifier,
        *,
        strict_identity: bool = True,
    ) -> artifacts.SignatureVerificationResult:
        """Delegate exact-view verification to the canonical Core signature owner."""
        return self._signed_artifact_store().verify_signature(
            artifact_ref, verifier, strict_identity=strict_identity
        )

    def _signed_artifact_store(self) -> _HumanDecisionSignedArtifactStore:
        required_methods = (
            "get_manifest_bytes",
            "get_signature",
            "sign_artifact",
            "verify_signature",
        )
        if any(
            not callable(getattr(self._artifact_store, method_name, None))
            for method_name in required_methods
        ):
            raise RuntimeError("human-decision signed artifact store is unavailable")
        return cast(
            "_HumanDecisionSignedArtifactStore",
            cast("object", self._artifact_store),
        )


def _injected_artifact_store_backend(
    *,
    artifact_store: ArtifactStore,
    signature_verifier: SignatureVerifyingArtifactStore | None,
) -> tuple[str | None, SignatureVerifyingArtifactStore | None]:
    """Select a filesystem backend only from a concrete store or bound verifier."""
    from polisyos.core.artifacts.store import _is_exact_filesystem_cas

    if signature_verifier is not None and (
        not callable(getattr(signature_verifier, "verify_signature", None))
        or getattr(signature_verifier, "guarded_store", None) is not artifact_store
    ):
        raise ValueError("control_signature_verifier_store_mismatch")
    if _is_exact_filesystem_cas(artifact_store):
        selected_verifier = signature_verifier or build_guarded_signature_verifier(
            backend="filesystem",
            guarded_store=artifact_store,
        )
        return "filesystem", selected_verifier
    if type(signature_verifier) is _GuardedStoreSignatureVerifier:
        return "filesystem", signature_verifier
    return None, signature_verifier


def _read_original_run_budget_scope_historical(
    *,
    artifact_store: artifacts.VerifiableArtifactReader,
    get_job: Callable[[str], ControlJobRecord | None],
    historical_execution_scope: Callable[..., ControlJobExecutionScope],
    get_created_event: Callable[[str], dict[str, Any]],
    closure: _AcquisitionSourceBudgetIdentity,
) -> OriginalRunBudgetScopeEvidence:
    """Replay original request bytes through historical job/event read methods.

    This calculation establishes original intent only. Its normal service
    caller separately retains the source-budget/Core/settlement custody gate;
    no returned evidence is a current budget owner, lease or permission.
    """
    from polisyos.core.artifacts import load_core_json_artifact
    from polisyos.runtime.http.services.control.job_attempt_publication import (
        _build_control_execution_intent_binding,
    )

    job = get_job(closure.source_job_id)
    if job is None or job.payload_ref != closure.source_payload_ref:
        raise ValueError("candidate_unpriced_budget_source_changed")
    scope = historical_execution_scope(job_id=job.job_id, expected_run_id=closure.run_id)
    payload = load_core_json_artifact(artifact_store, job.payload_ref)
    if not isinstance(payload, dict):
        raise ValueError("candidate_unpriced_budget_source_not_established")
    raw_cap = payload.get("run_budget_usd")
    try:
        cap = None if raw_cap is None else Decimal(str(raw_cap))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError("candidate_unpriced_budget_scope_not_established") from exc
    if cap is not None and (not cap.is_finite() or cap < 0):
        raise ValueError("candidate_unpriced_budget_scope_not_established")
    if "run_budget_scope" not in payload and "candidate_acquisition_intent" not in payload:
        original_snapshot = payload.get("nl_request_snapshot")
        if isinstance(original_snapshot, Mapping):
            original_request = original_snapshot.get("request")
            if original_snapshot.get("schema_version") in {
                "polisyos.runtime.control_nl_request_snapshot.v4",
                "polisyos.runtime.control_nl_request_snapshot.v5",
            } or (
                isinstance(original_request, Mapping)
                and (
                    "run_budget_scope" in original_request
                    or "candidate_acquisition_intent" in original_request
                )
            ):
                raise ValueError("candidate_unpriced_budget_scope_not_established")
        if get_job(job.job_id) != job:
            raise ValueError("candidate_unpriced_budget_source_changed")
        return OriginalRunBudgetScopeEvidence(
            tenant_id=closure.tenant_id,
            cell_id=closure.cell_id,
            run_id=closure.run_id,
            source_job_id=job.job_id,
            source_payload_ref=job.payload_ref,
            run_budget_usd=cap,
            scope_explicit=False,
            run_budget_scope=None,
            request_snapshot_schema=None,
            request_content_hash=None,
        )
    event = get_created_event(job.job_id)
    selected_request_raw = event.get("nl_request_payload_artifact_ref")
    snapshot = payload.get("nl_request_snapshot")
    snapshot_schema = snapshot.get("schema_version") if isinstance(snapshot, Mapping) else None
    selected_request_ref: ArtifactRef | None = None
    if selected_request_raw is not None:
        try:
            selected_request_ref = ArtifactRef.model_validate(selected_request_raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                "candidate_unpriced_budget_selected_request_not_established"
            ) from exc
        if (
            selected_request_ref.kind != "runtime.control_job_payload.natural_language_run"
            or selected_request_ref.media_type != "application/json"
            or selected_request_ref.manifest_profile_sha256 is None
            or str(selected_request_ref.artifact_id) != job.payload_ref
        ):
            raise ValueError("candidate_unpriced_budget_selected_request_not_established")
        selected_payload = load_core_json_artifact(artifact_store, selected_request_ref)
        if not isinstance(selected_payload, dict) or selected_payload != payload:
            raise ValueError("candidate_unpriced_budget_selected_request_not_established")
        payload = selected_payload
    elif snapshot_schema == "polisyos.runtime.control_nl_request_snapshot.v6":
        raise ValueError("candidate_unpriced_budget_selected_request_not_established")
    manifest_ref = event.get("capability_manifest_ref")
    if not isinstance(manifest_ref, str):
        raise ValueError("candidate_unpriced_budget_source_not_established")
    manifest = load_core_json_artifact(artifact_store, manifest_ref)
    actor = manifest.get("actor") if isinstance(manifest, dict) else None
    roles = actor.get("roles") if isinstance(actor, Mapping) else None
    if (
        not isinstance(actor, Mapping)
        or not isinstance(roles, (list, tuple))
        or any(not isinstance(role, str) for role in roles)
        or actor.get("authenticated") is not True
        or actor.get("subject") != scope.actor_subject
        or actor.get("tenant_id") != closure.tenant_id
        or actor.get("cell_id") != closure.cell_id
        or tuple(sorted(roles)) != scope.actor_roles
        or manifest.get("job_id") != job.job_id
        or manifest.get("run_id") != closure.run_id
        or manifest.get("payload_ref") != job.payload_ref
        or event.get("payload_ref") != job.payload_ref
        or any(
            payload.get(name) != getattr(closure, name)
            for name in ("tenant_id", "cell_id", "run_id")
        )
        or payload.get("run_budget_scope")
        not in {None, "hard_total_usd", "metered_paid_producers_and_bounded_candidate"}
        or payload.get("candidate_acquisition_intent")
        not in {None, "bounded_experiment_voi_unknown"}
    ):
        raise ValueError("candidate_unpriced_budget_scope_not_established")
    binding = _build_control_execution_intent_binding(
        payload, job_id=job.job_id, run_id=closure.run_id, actor=actor
    )
    receipt = binding.get("authorization_receipt")
    snapshot = payload.get("nl_request_snapshot")
    snapshot_schema = snapshot.get("schema_version") if isinstance(snapshot, Mapping) else None
    memory_use_intent = payload.get("memory_use_intent")
    expected_scope_schema = (
        "polisyos.runtime.control_nl_request_snapshot.v5"
        if "candidate_acquisition_intent" in payload
        else "polisyos.runtime.control_nl_request_snapshot.v4"
    )
    snapshot_schema_matches = snapshot_schema == expected_scope_schema or (
        snapshot_schema == "polisyos.runtime.control_nl_request_snapshot.v6"
        and memory_use_intent == "advisory_run_memory.v1"
    )
    if (
        binding.get("admission_status") != "established"
        or binding.get("actor_authenticated") is not True
        or binding.get("tenant_id") != closure.tenant_id
        or binding.get("cell_id") != closure.cell_id
        or payload.get("execution_intent_binding") != binding
        or event.get("execution_intent_binding") != binding
        or event.get("intent_digest") != binding.get("intent_digest")
        or not isinstance(receipt, Mapping)
        or not isinstance(snapshot, Mapping)
        or not snapshot_schema_matches
        or not isinstance(receipt.get("request_content_hash"), str)
    ):
        raise ValueError("candidate_unpriced_budget_scope_not_established")
    if get_job(job.job_id) != job:
        raise ValueError("candidate_unpriced_budget_source_changed")
    return OriginalRunBudgetScopeEvidence(
        tenant_id=closure.tenant_id,
        cell_id=closure.cell_id,
        run_id=closure.run_id,
        source_job_id=job.job_id,
        source_payload_ref=job.payload_ref,
        run_budget_usd=cap,
        scope_explicit="run_budget_scope" in payload,
        run_budget_scope=payload.get("run_budget_scope"),
        request_snapshot_schema=snapshot["schema_version"],
        request_content_hash=receipt["request_content_hash"],
        candidate_acquisition_intent_present="candidate_acquisition_intent" in payload,
        candidate_acquisition_intent=payload.get("candidate_acquisition_intent"),
        memory_use_intent=memory_use_intent,
    )


def _require_candidate_unpriced_budget_scope_historical(
    evidence: OriginalRunBudgetScopeEvidence,
) -> OriginalRunBudgetScopeEvidence:
    """Validate the existing historical candidate-intent declaration."""
    if (
        not evidence.scope_explicit
        or evidence.run_budget_scope != "metered_paid_producers_and_bounded_candidate"
        or evidence.run_budget_usd is None
    ):
        raise ValueError("candidate_unpriced_budget_scope_not_established")
    return evidence


def _require_candidate_experiment_intent_historical(
    evidence: OriginalRunBudgetScopeEvidence,
) -> OriginalRunBudgetScopeEvidence:
    """Validate the existing historical candidate-intent declaration."""
    snapshot_schema_matches = (
        evidence.request_snapshot_schema == "polisyos.runtime.control_nl_request_snapshot.v5"
        and evidence.memory_use_intent is None
    ) or (
        evidence.request_snapshot_schema == "polisyos.runtime.control_nl_request_snapshot.v6"
        and evidence.memory_use_intent == "advisory_run_memory.v1"
    )
    if (
        not evidence.candidate_acquisition_intent_present
        or evidence.candidate_acquisition_intent != "bounded_experiment_voi_unknown"
        or not snapshot_schema_matches
    ):
        raise ValueError("candidate_experiment_intent_not_established")
    return evidence


class ControlPlaneService(
    ControlJobAttemptPublicationMixin,
    ControlJobScopeAdmissionMixin,
    ControlJobDiagnosticsMixin,
    ControlNLJobAdmissionMixin,
    ControlNLJobExecutionMixin,
    ControlNLJobPublicationMixin,
    ControlPlaneWorkspaceLoopTransitionMixin,
    CapabilityManifestMixin,
    LexPipelineMixin,
    NaturalLanguageRunMixin,
):
    """Bridge HTTP control requests to durable jobs and domain pipelines."""

    @staticmethod
    def build_decision_validity_owner(store: ArtifactStore) -> DecisionValidityService:
        """Build the canonical Decision Validity owner over ``store``."""
        from polisyos.runtime.quality.epoch_transition_verification import (
            build_epoch_decision_validity_owner,
        )

        return build_epoch_decision_validity_owner(store=store)

    @staticmethod
    def is_decision_validity_owner(candidate: object) -> bool:
        """Return whether ``candidate`` is the canonical owner service type."""
        return isinstance(candidate, DecisionValidityService)

    def __init__(
        self,
        *,
        cas_root: Path,
        core_runs_root: Path,
        repo_root: Path | None = None,
        metrics: MetricsRegistry | None = None,
        tracer: PolicyOSTracer | None = None,
        artifact_store: ArtifactStore | None = None,
        signature_verifier: SignatureVerifyingArtifactStore | None = None,
        async_artifact_store: AsyncArtifactStore | None = None,
        control_store: ControlPlaneStore | None = None,
        retrieval_service: RetrievalService | None = None,
        policy_resolver: RuntimeExecutionPolicyResolver | None = None,
        registry_providers: ControlRegistryProviders | None = None,
        decision_validity_service: DecisionValidityService | None = None,
        epoch_certificate_issuance_owner: DecisionPacketEpochIssuanceOwner | None = None,
        promotion_runtime: PromotionRuntime | None = None,
        protected_promotion_runtime: RuntimeProtectedPromotion | None = None,
        protected_promotion_purpose: ProtectedPromotionPurpose = "internal_policy_status_promotion",
        blueprint_hte_profile: BlueprintHTEProfile | None = None,
        epoch_claim_lifecycle_bridge: EpochClaimLifecycleBridgeService | None = None,
        evaluation_safety_persistence_service: EvaluationSafetyPersistenceService | None = None,
        evaluation_safety_authorities_source: EvaluationSafetyAuthoritiesSource | None = None,
        evaluation_safety_promotion_source_slot: EvaluationSafetyPromotionSourceSlot | None = None,
        published_signature_population_provider: PublicSignaturePopulationProvider | None = None,
        normative_authority_trust: NormativeAuthorityTrust | None = None,
        llm_producer_settlement_store: BudgetMiddleware | None = None,
        workflow_continuation_registry: NodeRegistry | None = None,
        workflow_continuation_ledger: BudgetLedger | None = None,
        workflow_continuation_access_scope: AccessScope | None = None,
        workflow_continuation_profile: Literal["reconciled_local_v1", "single_owner_local_v1"]
        | None = None,
        llm_cache_reuse_authorizer: CacheReuseAuthorizer | None = None,
        llm_prompt_cache: PromptCacheProtocol | None = None,
        local_paid_methodjob_profile: LocalPaidMethodJobProfile | None = None,
        organization_authority: OrganizationAuthorityLedger | None = None,
        source_retirement: SourceRetirementService | None = None,
        private_source_service: PrivateSourceService | None = None,
        cycle_substrate_context_admission_owner: _CycleSubstrateContextAdmissionOwner | None = None,
        generic_cycle_simulation_admission_owner: GenericCycleSimulationAdmissionOwner
        | None = None,
        generic_cycle_simulation_root_profile_id: str | None = None,
        fastlane_resolution_policy: FastLaneResolutionPolicy | None = None,
        enable_contract_testing_credal_source_attempts: bool = False,
    ) -> None:
        from polisyos.fabric import FastLaneResolutionPolicy
        from polisyos.fabric.retrieval import RetrievalService

        if fastlane_resolution_policy is None:
            fastlane_resolution_policy = FastLaneResolutionPolicy()
        if type(fastlane_resolution_policy) is not FastLaneResolutionPolicy:
            raise TypeError("fastlane_resolution_policy_must_be_typed")

        self._cas_root = cas_root
        self._core_runs_root = core_runs_root
        self._fastlane_resolution_policy = fastlane_resolution_policy
        from polisyos.scientist.orchestration.engine import (
            FileBudgetLedger as _WorkflowFileBudgetLedger,
        )
        from polisyos.scientist.orchestration.engine import (
            NodeRegistry as _WorkflowNodeRegistry,
        )

        if workflow_continuation_registry is not None and not isinstance(
            workflow_continuation_registry, _WorkflowNodeRegistry
        ):
            raise TypeError("workflow_continuation_registry_must_be_node_registry")
        if (
            workflow_continuation_ledger is not None
            and type(workflow_continuation_ledger) is not _WorkflowFileBudgetLedger
        ):
            raise TypeError("workflow_continuation_ledger_requires_file_backend")
        if workflow_continuation_access_scope is not None and not isinstance(
            workflow_continuation_access_scope, AccessScope
        ):
            raise TypeError("workflow_continuation_access_scope_must_be_access_scope")
        if workflow_continuation_profile not in (
            None,
            "reconciled_local_v1",
            "single_owner_local_v1",
        ):
            raise ValueError("workflow_continuation_profile_invalid")
        if workflow_continuation_profile is not None and workflow_continuation_access_scope is None:
            raise ValueError("workflow_continuation_profile_requires_scope")
        if (
            workflow_continuation_profile == "single_owner_local_v1"
            and workflow_continuation_ledger is None
        ):
            raise ValueError("workflow_continuation_profile_requires_ledger_and_scope")
        if (
            workflow_continuation_profile == "reconciled_local_v1"
            and workflow_continuation_ledger is not None
        ):
            raise ValueError("workflow_unbudgeted_continuation_received_ledger")
        self._workflow_continuation_registry = workflow_continuation_registry
        self._workflow_continuation_ledger = workflow_continuation_ledger
        self._workflow_continuation_access_scope = workflow_continuation_access_scope
        self._workflow_continuation_profile = workflow_continuation_profile
        if (
            llm_producer_settlement_store is not None
            and type(llm_producer_settlement_store) is not BudgetMiddleware
        ):
            raise TypeError("llm_producer_settlement_store_must_be_budget_middleware")
        self._llm_producer_settlement_store = llm_producer_settlement_store
        self._llm_cache_reuse_authorizer: CacheReuseAuthorizer | None = None
        self._llm_prompt_cache: PromptCacheProtocol | None = None
        self.bind_llm_cache_reuse(
            authorizer=llm_cache_reuse_authorizer,
            prompt_cache=llm_prompt_cache,
        )
        # The source-data root is a separate input from CAS/output roots and package
        # resources. The default preserves module-derived behavior; an explicit root
        # is accepted only when it is an existing absolute directory.
        if repo_root is None:
            self._repo_root = Path(__file__).resolve().parents[6]
        else:
            if not isinstance(repo_root, Path):
                raise TypeError("runtime_source_repo_root_must_be_path")
            if not repo_root.is_absolute():
                raise ValueError("runtime_source_repo_root_must_be_absolute")
            try:
                resolved_source_root = repo_root.resolve(strict=True)
            except (OSError, RuntimeError) as exc:
                raise ValueError("runtime_source_repo_root_invalid") from exc
            if not resolved_source_root.is_dir():
                raise ValueError("runtime_source_repo_root_invalid")
            self._repo_root = resolved_source_root
        self._normative_authority_trust = normative_authority_trust or NormativeAuthorityTrust()
        if type(self._normative_authority_trust) is not NormativeAuthorityTrust:
            raise TypeError("normative_deployment_trust_must_be_typed")
        if cycle_substrate_context_admission_owner is not None and not callable(
            getattr(cycle_substrate_context_admission_owner, "admit_context", None)
        ):
            raise ValueError("cycle_substrate_context_admission_owner_invalid")
        self._cycle_substrate_context_admission_owner = cycle_substrate_context_admission_owner
        from polisyos.runtime.quality.generic_simulation_admission import (
            GenericCycleSimulationAdmissionOwner as _GenericCycleSimulationAdmissionOwner,
        )

        if (
            generic_cycle_simulation_admission_owner is not None
            and type(generic_cycle_simulation_admission_owner)
            is not _GenericCycleSimulationAdmissionOwner
        ):
            raise ValueError("generic_cycle_simulation_context_owner_invalid")
        if (generic_cycle_simulation_admission_owner is None) != (
            generic_cycle_simulation_root_profile_id is None
        ):
            raise ValueError("generic_cycle_simulation_root_profile_configuration_incomplete")
        if generic_cycle_simulation_root_profile_id is not None and (
            not isinstance(generic_cycle_simulation_root_profile_id, str)
            or not generic_cycle_simulation_root_profile_id.strip()
        ):
            raise ValueError("generic_cycle_simulation_root_profile_id_invalid")
        if type(enable_contract_testing_credal_source_attempts) is not bool:
            raise TypeError("contract_testing_credal_source_attempts_flag_must_be_bool")
        resolved_policy_resolver = policy_resolver or RuntimeExecutionPolicyResolver.from_env()
        if local_paid_methodjob_profile is not None:
            from .local_paid_methodjob import LocalPaidMethodJobProfile

            if (
                type(local_paid_methodjob_profile) is not LocalPaidMethodJobProfile
                or resolved_policy_resolver.default_profile != "dev"
            ):
                raise ValueError("local_paid_methodjob_requires_typed_dev_profile")
        self._local_paid_methodjob_profile = local_paid_methodjob_profile
        if organization_authority is not None:
            from polisyos.runtime.http.services.organization_authority import (
                OrganizationAuthorityLedger,
            )

            if (
                type(organization_authority) is not OrganizationAuthorityLedger
                or resolved_policy_resolver.default_profile != "dev"
            ):
                raise ValueError("organization_authority_requires_typed_dev_profile")
        self._organization_authority = organization_authority
        self._source_retirement = source_retirement
        if private_source_service is not None:
            from polisyos.fabric import PrivateSourceService

            if (
                type(private_source_service) is not PrivateSourceService
                or resolved_policy_resolver.default_profile != "dev"
                or source_retirement is None
                or source_retirement.rights is not private_source_service.rights
            ):
                raise ValueError("private_source_worker_requires_shared_local_rights")
        self._private_source_service = private_source_service
        if (
            enable_contract_testing_credal_source_attempts
            and resolved_policy_resolver.default_profile != "dev"
        ):
            raise ValueError("contract_testing_credal_source_attempts_dev_profile_required")
        if enable_contract_testing_credal_source_attempts and (
            generic_cycle_simulation_admission_owner is None
        ):
            raise ValueError("contract_testing_credal_source_attempts_require_generic_owner")
        self._generic_cycle_simulation_admission_owner = generic_cycle_simulation_admission_owner
        self._generic_cycle_simulation_root_profile_id = generic_cycle_simulation_root_profile_id
        self._enable_contract_testing_credal_source_attempts = (
            enable_contract_testing_credal_source_attempts
        )
        self._metrics = metrics if metrics is not None else _default_runtime_metrics()
        self._tracer = tracer if tracer is not None else _default_runtime_tracer()
        self._policy_resolver = resolved_policy_resolver
        self._capability_discovery_service: CapabilityDiscoveryService | None = None
        if registry_providers is None:
            raise ValueError(
                "ControlPlaneService requires typed registry_providers from the "
                "runtime composition root"
            )
        self._registry_providers = registry_providers
        self._catalog_run_profile = registry_providers.catalog_run_profile
        self._catalog_source_selection = registry_providers.catalog_source_selection
        from polisyos.runtime.quality.substrate_registry import (
            resolve_catalog_serving_source,
        )

        self._catalog_serving_source = resolve_catalog_serving_source(
            self._repo_root,
            selection=self._catalog_source_selection,
            requested_profile=self._catalog_run_profile,
        )
        self._catalog_run_profile = self._catalog_serving_source.catalog_run_profile
        self._owns_artifact_store = artifact_store is None
        supplied_signature_verifier = signature_verifier
        signature_verifier = None
        if artifact_store is None:
            if supplied_signature_verifier is not None:
                raise ValueError("control_signature_verifier_requires_injected_store")
            store_config = ArtifactStoreConfig.from_env().model_copy(update={"root": str(cas_root)})
            self._artifact_store_backend: str | None = store_config.backend
            self._artifact_store = cast(
                "ArtifactStore",
                guard_runtime_cas(
                    with_ambient_ownership_enforcement_if_supported(
                        build_artifact_store(
                            store_config,
                            metrics=self._metrics,
                            tracer=self._tracer,
                        )
                    )
                ),
            )
            signature_verifier = build_guarded_signature_verifier(
                backend=store_config.backend, guarded_store=self._artifact_store
            )
        else:
            self._artifact_store = artifact_store
            (
                self._artifact_store_backend,
                signature_verifier,
            ) = _injected_artifact_store_backend(
                artifact_store=artifact_store,
                signature_verifier=supplied_signature_verifier,
            )
        if generic_cycle_simulation_admission_owner is not None:
            if generic_cycle_simulation_admission_owner.store is not self._artifact_store:
                raise ValueError("generic_cycle_simulation_context_owner_store_mismatch")
            root_profiles = tuple(
                profile
                for profile in generic_cycle_simulation_admission_owner.profiles
                if profile.profile_id == generic_cycle_simulation_root_profile_id
            )
            if len(root_profiles) != 1 or root_profiles[0].profile_selection_kind != "problem":
                raise ValueError("generic_cycle_simulation_root_profile_not_configured")
        self._async_artifact_store = async_artifact_store or ensure_async_artifact_store(
            self._artifact_store
        )

        self._owns_control_store = control_store is None
        if control_store is None:
            self._control_store = cast(
                "ControlPlaneStore",
                guard_runtime_control_store(
                    ControlPlaneStore(
                        backend=self._policy_resolver.state_store_backend,
                        sqlite_path=self._resolve_control_sqlite_path(),
                        postgres_dsn=self._policy_resolver.postgres_dsn,
                    )
                ),
            )
        else:
            self._control_store = control_store
        if protected_promotion_runtime is not None:
            from polisyos.runtime.quality.promotion_permit import RuntimeProtectedPromotion

            if type(protected_promotion_runtime) is not RuntimeProtectedPromotion:
                raise ValueError("protected_promotion_runtime_owner_invalid")
            if not protected_promotion_runtime.uses_control_store(self._control_store):
                raise ValueError("protected_promotion_runtime_control_store_mismatch")
            if not protected_promotion_runtime.uses_artifact_store(self._artifact_store):
                raise ValueError("protected_promotion_runtime_artifact_store_mismatch")
        self._protected_promotion_runtime = protected_promotion_runtime
        self._protected_promotion_purpose = protected_promotion_purpose
        self._blueprint_hte_profile = blueprint_hte_profile
        (
            self._method_registry,
            self._observational_method_registrations,
        ) = self._bootstrap_observational_method_registration()
        from polisyos.core.contracts.bounded_liveness import BoundedLivenessConfig
        from polisyos.core.contracts.runtime import ObservationalInputResourcePolicy
        from polisyos.scientist.compute.runner import MethodBackend

        self._bounded_liveness_config = BoundedLivenessConfig()
        method_wait_policy = self._bounded_liveness_config.resolve(
            "runtime.observational_method_execution",
            requested_retries=0,
        )
        self._method_metric_projection_wait_policy = self._bounded_liveness_config.resolve(
            "runtime.method_metric_projection",
            requested_retries=0,
        )
        self._observational_resource_policy = ObservationalInputResourcePolicy(
            schema_version="polisyos.runtime.observational_input_resource_policy.v3",
            revision="r3",
            method_contract_target=_OBSERVATIONAL_METHOD_CONTRACT_TARGET,
            required_estimator_n_jobs=1,
            method_execution_wait_policy=method_wait_policy,
        )
        self._method_backend = MethodBackend(
            admission_service=self,
            registry_provider=lambda: self._method_registry,
            metric_projection_service=self,
        )
        if evaluation_safety_persistence_service is not None and not isinstance(
            evaluation_safety_persistence_service,
            EvaluationSafetyPersistenceService,
        ):
            raise ValueError("evaluation_safety_persistence_owner_invalid")
        if evaluation_safety_persistence_service is None:
            self._diagnostic_event_log = RuntimeDiagnosticEventLog(
                store=self._control_store,
                artifact_store=self._artifact_store,
            )
            self._evaluation_safety_persistence_service = EvaluationSafetyPersistenceService(
                artifact_store=self._artifact_store,
                event_log=self._diagnostic_event_log,
            )
        else:
            supplied_event_log = evaluation_safety_persistence_service._event_log
            if (
                evaluation_safety_persistence_service._artifact_store is not self._artifact_store
                or supplied_event_log._store is not self._control_store
                or supplied_event_log._artifact_store is not self._artifact_store
            ):
                raise ValueError("evaluation_safety_persistence_owner_mismatch")
            self._diagnostic_event_log = supplied_event_log
            self._evaluation_safety_persistence_service = evaluation_safety_persistence_service
        if evaluation_safety_authorities_source is not None and not isinstance(
            evaluation_safety_authorities_source,
            EvaluationSafetyAuthoritiesSource,
        ):
            raise ValueError("evaluation_safety_authorities_source_invalid")
        self._evaluation_safety_authorities_source = evaluation_safety_authorities_source
        if evaluation_safety_authorities_source is None:
            self._evaluation_safety_authority_resolver = _ControlEvaluationSafetyAuthorityResolver()
            self._evaluation_safety_appointment_resolver = (
                _ControlEvaluationSafetyAppointmentResolver()
            )
            self._evaluation_safety_verifier_registry = _ControlEvaluationSafetyVerifierRegistry()
        else:
            self._evaluation_safety_authority_resolver = (
                evaluation_safety_authorities_source.authority_resolver
            )
            self._evaluation_safety_appointment_resolver = (
                evaluation_safety_authorities_source.appointment_resolver
            )
            self._evaluation_safety_verifier_registry = (
                evaluation_safety_authorities_source.verifier_registry
            )
        self._evaluation_safety_state_resolver = _ControlEvaluationSafetyCurrentStateResolver(
            persistence_service=self._evaluation_safety_persistence_service,
            authorities_source=evaluation_safety_authorities_source,
            authority_resolver=self._evaluation_safety_authority_resolver,
            appointment_resolver=self._evaluation_safety_appointment_resolver,
            verifier_registry=self._evaluation_safety_verifier_registry,
        )
        self._evaluation_safety_admission_verifier = EvaluationSafetyAdmissionVerifier(
            persistence_service=self._evaluation_safety_persistence_service,
            current_state_resolver=self._evaluation_safety_state_resolver,
            authority_resolver=self._evaluation_safety_authority_resolver,
            appointment_resolver=self._evaluation_safety_appointment_resolver,
            verifier_registry=self._evaluation_safety_verifier_registry,
        )
        self._evaluation_safety_decision_evidence: dict[
            tuple[str, str], EvaluationSafetyDecisionEvidence
        ] = {}
        self._human_decision_sink = HumanDecisionAuthoritySink(
            artifact_store=self._artifact_store,
            event_log=self._diagnostic_event_log,
            reservation_store=self._control_store,
        )
        self._acquisition_route_sink = AcquisitionRouteLoopAuthoritySink(
            artifact_store=self._artifact_store,
            event_log=self._diagnostic_event_log,
            control_store=self._control_store,
            core_source_resolver=self.resolve_completed_control_job_core_run_source,
        )
        self._acquisition_job_handler: (
            Callable[
                [ControlJobRecord, dict[str, Any], ControlJobExecutionScope],
                dict[str, Any],
            ]
            | None
        ) = None
        if decision_validity_service is not None and not isinstance(
            decision_validity_service, DecisionValidityService
        ):
            raise ValueError("decision_validity_owner_invalid")
        self._decision_validity_service = (
            decision_validity_service or self.build_decision_validity_owner(self._artifact_store)
        )
        if epoch_certificate_issuance_owner is not None:
            from polisyos.runtime.quality.epoch_certificate_issuance import (
                DecisionPacketEpochIssuanceOwner,
            )

            if (
                type(epoch_certificate_issuance_owner) is not DecisionPacketEpochIssuanceOwner
                or epoch_certificate_issuance_owner.store is not self._artifact_store
            ):
                raise ValueError("epoch_certificate_issuance_owner_mismatch")
        self._epoch_certificate_issuance_owner = epoch_certificate_issuance_owner
        if promotion_runtime is not None and not isinstance(promotion_runtime, PromotionRuntime):
            raise ValueError("promotion_runtime_owner_invalid")
        self._promotion_runtime = promotion_runtime or PromotionRuntime(
            store=self._artifact_store,
            completed_epoch_batches=self._decision_validity_service,
            signature_verifier=signature_verifier,
        )
        if (
            self._promotion_runtime.store is not self._artifact_store
            or self._promotion_runtime.epoch_n9_evidence_resolver._completed_batches
            is not self._decision_validity_service
        ):
            raise ValueError("promotion_runtime_decision_validity_owner_mismatch")
        source_slot = (
            evaluation_safety_promotion_source_slot or EvaluationSafetyPromotionSourceSlot()
        )
        if type(source_slot) is not EvaluationSafetyPromotionSourceSlot:
            raise TypeError("evaluation_safety_promotion_source_slot_must_be_typed")
        if epoch_claim_lifecycle_bridge is None:
            claim_owner = build_default_claim_ledger_owner(store=self._artifact_store)
            self._epoch_claim_lifecycle_bridge = build_epoch_claim_lifecycle_bridge(
                completed_batches=self._decision_validity_service,
                claim_owner=claim_owner,
                artifacts=self._artifact_store,
            )
        else:
            if not isinstance(epoch_claim_lifecycle_bridge, EpochClaimLifecycleBridgeService):
                raise ValueError("epoch_claim_lifecycle_bridge_owner_invalid")
            if (
                epoch_claim_lifecycle_bridge.artifacts is not self._artifact_store
                or epoch_claim_lifecycle_bridge.completed_batches
                is not self._decision_validity_service
                or getattr(epoch_claim_lifecycle_bridge.claim_owner, "store", None)
                is not self._artifact_store
            ):
                raise ValueError("epoch_claim_lifecycle_bridge_owner_store_mismatch")
            self._epoch_claim_lifecycle_bridge = epoch_claim_lifecycle_bridge

        from polisyos.scientist.governance.continuous import (
            PublishedSignatureCustodyWatcher,
        )

        self._published_signature_custody_watcher = PublishedSignatureCustodyWatcher(
            store=self._artifact_store,
            population_provider=published_signature_population_provider,
            lifecycle_publisher=self.publish_published_signature_custody_event,
        )

        self._retrieval_catalog = None
        if retrieval_service is None:
            from polisyos.data_forge.read_api import catalog as catalog_read_api

            curated_dir = _resolve_curated_dir()
            source = self._catalog_serving_source
            self._retrieval_catalog = catalog_read_api.DatasetCatalogGraph(
                source.database_path,
                source.index_dir,
                overlay_path=source.overlay_path,
            )
            self._retrieval = RetrievalService(
                curated_dir=curated_dir,
                artifact_store=self._artifact_store,
                dataset_catalog=self._retrieval_catalog,
                providers=self._build_retrieval_providers(),
            )
        else:
            if self._catalog_source_selection is not None:
                from polisyos.runtime.quality.substrate_registry import (
                    require_catalog_serving_graph_binding,
                )

                graph = getattr(retrieval_service, "_dataset_catalog", None)
                require_catalog_serving_graph_binding(graph, self._catalog_serving_source)
            self._retrieval = retrieval_service
        from polisyos.runtime.quality.promotion_sequence import (
            N9PromotionEvidenceBridgeRepository,
        )

        self._evaluation_safety_promotion_sources = EvaluationSafetyPromotionSourceContext(
            slot=source_slot,
            control_store=self._control_store,
            core_runs_root=self._core_runs_root,
            promotion_runtime=self._promotion_runtime,
            promotion_evidence_resolver=N9PromotionEvidenceBridgeRepository(
                store=self._artifact_store,
                measurement_catalog=self._promotion_runtime.promotion_evidence_source.measurement_catalog,
                measurement_providers=(
                    self._promotion_runtime.promotion_evidence_source.measurement_providers
                ),
                promotion_safety_source_trust=self._promotion_runtime.promotion_safety_source_trust,
                signature_verifier=self._promotion_runtime.signature_verifier,
            ),
        )
        self._worker: ControlWorker | None = None
        self._search_hte_outbox_cursor: int | None = None
        self._search_hte_outbox_watermark: int | None = None
        self._completed_hte_validity_outbox_cursor: int | None = None
        self._completed_hte_validity_outbox_watermark: int | None = None
        self._n4_advisory_memory_retention_outbox_cursor: int | None = None
        self._n4_advisory_memory_retention_outbox_watermark: int | None = None
        if self._policy_resolver.worker_backend == "embedded":
            self._worker = ControlWorker(
                store=self._control_store,
                handler=self._process_control_job,
                maintenance_callback=self._run_control_worker_maintenance,
            )
            self._worker.start()

    def _start_external_advisory_memory_maintenance(self) -> None:
        """Start the configured outbox consumer after successful Runtime startup."""
        if (
            self._policy_resolver.worker_backend != "external"
            or not self._registry_providers.advisory_memory_profiles
            or self._worker is not None
        ):
            return
        self._worker = ControlWorker(
            store=self._control_store,
            handler=None,
            maintenance_callback=self.reconcile_pending_n4_advisory_memory_retention_events,
        )
        self._worker.start()

    @property
    def scenario_head_store(self) -> ScenarioHeadStore:
        """Expose the narrow durable scenario-head authority to the runtime container."""
        return cast("ScenarioHeadStore", self._control_store)

    @property
    def catalog_serving_source(self) -> CatalogServingSourcePaths:
        """Return the immutable catalog source selected by this app's composition root.

        The selected paths are candidate source inputs only. Exposing the exact
        object lets HTTP consumers bind their readback to the same source used by
        the running control service; it does not confer provenance or currentness.
        """
        return self._catalog_serving_source

    @property
    def llm_producer_settlement_store(self) -> BudgetMiddleware | None:
        """Expose the app-scoped producer settlement owner to pipeline composition."""
        return self._llm_producer_settlement_store

    def bind_llm_producer_settlement_store(self, store: BudgetMiddleware) -> None:
        """Bind one durable app-scoped producer settlement owner exactly once.

        The binding supports an injected control service supplied through the
        runtime container. Its identity is local accounting provenance only; it
        does not establish external billing authority or admission policy.
        """
        if type(store) is not BudgetMiddleware:
            raise TypeError("llm_producer_settlement_store_must_be_budget_middleware")
        try:
            identity = store.settlement_owner_identity
        except (FileNotFoundError, OSError, RuntimeError, ValueError) as exc:
            raise ValueError("llm_producer_settlement_store_must_be_durable") from exc
        if (
            not isinstance(identity, tuple)
            or len(identity) != 3
            or any(not isinstance(value, str) or not value.strip() for value in identity)
        ):
            raise ValueError("llm_producer_settlement_store_identity_invalid")
        current = self._llm_producer_settlement_store
        if current is not None and current is not store:
            raise ValueError("llm_producer_settlement_store_already_bound")
        self._llm_producer_settlement_store = store

    def bind_llm_cache_reuse(
        self,
        *,
        authorizer: CacheReuseAuthorizer | None,
        prompt_cache: PromptCacheProtocol | None,
    ) -> None:
        """Bind the optional app-scoped cache owner without creating authority."""
        if authorizer is None and prompt_cache is None:
            return
        if authorizer is not None and not callable(getattr(authorizer, "authorize_reuse", None)):
            raise TypeError("llm_cache_reuse_authorizer_invalid")
        if prompt_cache is not None and not all(
            callable(getattr(prompt_cache, name, None)) for name in ("get", "put")
        ):
            raise TypeError("llm_prompt_cache_invalid")
        current_authorizer = self._llm_cache_reuse_authorizer
        current_cache = self._llm_prompt_cache
        if current_authorizer is not None and authorizer is not current_authorizer:
            raise ValueError("llm_cache_reuse_authorizer_already_bound")
        if current_cache is not None and prompt_cache is not current_cache:
            raise ValueError("llm_prompt_cache_already_bound")
        if authorizer is not None:
            self._llm_cache_reuse_authorizer = authorizer
        if prompt_cache is not None:
            self._llm_prompt_cache = prompt_cache

    def reconcile_epoch_validity_for_subject(
        self,
        *,
        subject_ref: core_contracts.ArtifactRef,
    ) -> (
        core_contracts.PersistedEpochValidityGateEvidence
        | core_contracts.EpochValidityGateNonReceipt
    ):
        """Delegate one pre-N9 gate to the exact container-owned runtime."""

        return self._promotion_runtime.epoch_validity_gate.reconcile_before_n9(
            subject_ref=subject_ref
        )

    def run_published_signature_custody_maintenance(
        self,
    ) -> PublishedSignatureCustodyResult:
        """Run the container-composed published-signature watcher without an HTTP request."""

        return self._published_signature_custody_watcher.scan_once()

    def _run_control_worker_maintenance(self) -> PublishedSignatureCustodyResult:
        """Run custody maintenance and retry durable completion effects."""
        result = self.run_published_signature_custody_maintenance()
        self.reconcile_pending_completed_hte_source_validity_events()
        self.reconcile_pending_search_hte_completion_events()
        self.reconcile_pending_n4_advisory_memory_retention_events()
        return result

    def _dispatch_search_hte_completion_for_job(self, *, job_id: str) -> None:
        """Best-effort delivery after a durable HTE completion has committed."""
        try:
            event = self._control_store.get_job_terminal_source_event_record(job_id)
            if event.event_type != "job_completed":
                return
            delivery = self._control_store.get_search_hte_completion_outbox_event(
                job_id=job_id,
                completed_event_id=event.event_id,
            )
            if delivery is not None and delivery.state == "pending":
                self._deliver_search_hte_completion_outbox(delivery)
        except Exception:
            logger.exception("Search HTE completion dispatch read failed for %s", job_id)

    def reconcile_pending_search_hte_completion_events(self) -> int:
        """Retry one page bounded by a frozen delivery watermark.

        A retry cycle never chases arrivals created while it is running. Failed
        rows remain pending and are revisited when the next cycle starts at the
        beginning of the durable Search-only sequence.
        """
        page_size = 25
        cursor = self._search_hte_outbox_cursor
        watermark = self._search_hte_outbox_watermark
        try:
            if watermark is None:
                watermark = self._control_store.get_search_hte_completion_delivery_watermark()
                cursor = 0
            page = self._control_store.list_pending_search_hte_completion_delivery_page(
                limit=page_size,
                after_sequence_id=cursor if cursor is not None else 0,
                through_sequence_id=watermark,
            )
        except Exception:
            logger.exception("Search HTE completion outbox page read failed")
            self._search_hte_outbox_cursor = None
            self._search_hte_outbox_watermark = None
            return 0
        if not page:
            self._search_hte_outbox_cursor = None
            self._search_hte_outbox_watermark = None
            return 0
        acknowledged = 0
        for _, delivery in page:
            if self._deliver_search_hte_completion_outbox(delivery):
                acknowledged += 1
        if len(page) == page_size:
            self._search_hte_outbox_cursor = page[-1][0]
            self._search_hte_outbox_watermark = watermark
        else:
            self._search_hte_outbox_cursor = None
            self._search_hte_outbox_watermark = None
        return acknowledged

    def _deliver_search_hte_completion_outbox(self, delivery_record: ControlOutboxRecord) -> bool:
        """Content-reconcile and acknowledge only the Search-specific outbox row."""
        from pydantic import TypeAdapter

        from polisyos.core.contracts.runtime import (
            RuntimeSearchHTECompletionDeliveryV1,
            _validate_strict_json_wire_payload,
        )

        def leave_pending(reason_code: str) -> bool:
            try:
                self._control_store.record_outbox_delivery_failure(
                    event_id=delivery_record.event_id,
                    reason_code=reason_code,
                )
            except Exception:
                logger.exception(
                    "Search HTE outbox failure receipt could not be retained for %s",
                    delivery_record.event_id,
                )
            return False

        if (
            delivery_record.topic != "control.search.hte_completed"
            or delivery_record.state != "pending"
            or not delivery_record.job_id
        ):
            return leave_pending("search_hte_outbox_identity_not_established")
        try:
            payload = _validate_strict_json_wire_payload(
                delivery_record.payload,
                TypeAdapter(RuntimeSearchHTECompletionDeliveryV1),
                invalid_code="search_hte_outbox_payload_invalid",
            )
        except Exception:
            return leave_pending("search_hte_outbox_payload_invalid")
        if (
            payload.job_id != delivery_record.job_id
            or payload.run_id != delivery_record.run_id
            or delivery_record.event_key
            != f"{payload.job_id}:job_completed:{payload.completed_event_id}"
        ):
            return leave_pending("search_hte_outbox_payload_owner_mismatch")
        if self._artifact_store_backend != "filesystem":
            return leave_pending("search_hte_backend_not_established")

        try:
            scope = self._control_store.historical_completed_job_execution_scope(
                job_id=payload.job_id,
                expected_run_id=payload.run_id,
            )
            if scope.status != "established" or not scope.tenant_id:
                return leave_pending("search_hte_execution_scope_not_established")
            from polisyos.core.artifacts.manifest import artifact_ref_identity_key
            from polisyos.core.contracts.owned_attempt_anchor import (
                OwnedAttemptAnchorAssociation,
            )
            from polisyos.core.security import tenant_scope
            from polisyos.scientist.methods.search.uncertainty import (
                SearchUncertaintyCompletionReceipt,
                consume_owned_hte_completion,
            )

            owner_failure_reason: str | None = None
            receipt: SearchUncertaintyCompletionReceipt | None = None
            with tenant_scope(
                None,
                tenant_id=scope.tenant_id,
                cell_id=scope.cell_id,
            ):
                owner_association = self.resolve_historical_completed_method_execution(
                    job_id=payload.job_id,
                    completed_event_id=payload.completed_event_id,
                    tenant_id=scope.tenant_id,
                    cell_id=scope.cell_id,
                )
                if (
                    type(owner_association) is not OwnedAttemptAnchorAssociation
                    or owner_association.status != "owner_selection_reconciled"
                    or owner_association.job_id != payload.job_id
                    or owner_association.run_id != payload.run_id
                    or owner_association.attempt != payload.attempt
                    or owner_association.job_completed_event.event_id != payload.completed_event_id
                    or owner_association.job_completed_event.event_type != "job_completed"
                    or owner_association.job_completed_event.payload_sha256
                    != payload.completed_event_payload_sha256
                ):
                    owner_failure_reason = "search_hte_owner_completion_not_established"
                else:
                    binding_ref = owner_association.search_uncertainty_task_binding_ref
                    if binding_ref is None or artifact_ref_identity_key(
                        binding_ref
                    ) != artifact_ref_identity_key(payload.search_uncertainty_task_binding_ref):
                        owner_failure_reason = "search_hte_owner_binding_not_established"
                    else:
                        receipt = consume_owned_hte_completion(
                            store=self._require_search_uncertainty_store(),
                            owner=self,
                            binding_ref=binding_ref,
                            owner_association=owner_association,
                            source_projection_verifier=self.verify_search_hte_source_projection_join,
                        )
            if owner_failure_reason is not None:
                return leave_pending(owner_failure_reason)
        except Exception:
            logger.exception(
                "Search HTE completion receiver failed for job %s event %s",
                payload.job_id,
                payload.completed_event_id,
            )
            return leave_pending("search_hte_receiver_not_established")
        if (
            type(receipt) is not SearchUncertaintyCompletionReceipt
            or receipt.schema_version != "1.0"
            or receipt.job_id != payload.job_id
            or receipt.completed_event_id != payload.completed_event_id
        ):
            return leave_pending("search_hte_receiver_receipt_invalid")
        if receipt.status not in {"admitted", "already_admitted"}:
            reason_code = receipt.reason_code or "search_hte_receiver_not_established"
            return leave_pending(reason_code)
        try:
            self._control_store.mark_outbox_published(event_id=delivery_record.event_id)
            published = self._control_store.get_outbox_event(delivery_record.event_id)
        except Exception:
            logger.exception(
                "Search HTE delivery acknowledgement failed for %s",
                delivery_record.event_id,
            )
            return False
        return published is not None and published.state == "published"

    async def compile_and_run_recursive_generation_cycle(
        self,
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
        producer_run_binding: BudgetLedgerProducerRunBinding | None = None,
        compiler_gateway: _DesignProblemGatewayClient | None,
        budget_state: BudgetState,
        recursive_budget: RecursiveCycleBudget,
        recursive_budget_resolution: RecursiveBudgetResolution | None = None,
        candidate_n5_pause_callback: _NLCandidateN5PauseCallback | None = None,
        candidate_n5_resume: _NLCandidateN5Resume | None = None,
        target_world_scope_profile_id: str | None = None,
        cycle_substrate_context_resolver: Callable[[DesignProblem], object | None] | None = None,
        candidate_simulation_currentness_resolver: Callable[[], bool] | None = None,
        generic_cycle_simulation_handoff_resolver: (
            Callable[[DesignProblem], GenericCycleSimulationContextHandoffV1 | None] | None
        ) = None,
        generic_cycle_simulation_currentness_resolver: Callable[[], bool] | None = None,
        n4_advisory_preparer_for_domain: Callable[
            [str], Callable[[], _N4FirstDraftAdvisory | None] | None
        ]
        | None = None,
        verified_nl_job_scope: VerifiedNLJobScope | None = None,
        n4_recursive_source: GenerationUnderAResult | None = None,
        recursive_leaf_context_owner: RecursiveLeafContextOwner | None = None,
        root_evaluation_context: EvaluationExecutionContext | None = None,
        measurement_root_execution_binding: MeasurementRootExecutionBinding | None = None,
    ) -> (
        CompiledRecursiveGenerationCycleRun
        | N4CandidateProposalExecution
        | N4CandidateScenarioProposalOnlyExecution
    ):
        """Run the HTTP composition through its container-owned epoch strangle."""

        from polisyos.runtime.http.services.control.generation_cycle import (
            compile_and_run_recursive_generation_cycle,
        )
        from polisyos.runtime.quality.generation_source import (
            GenerationSourceRepository,
        )
        from polisyos.runtime.quality.problem_framing import FRAMING_CONTEXT_KEY
        from polisyos.runtime.quality.substrate_registry import (
            run_catalog_source_awaitable,
        )

        producer_budget_reconciler = None
        physical_n5_budget_scope = None
        if producer_run_binding is not None:
            physical_n5_budget_scope = self._current_verified_nl_budget_scope()
            if (
                physical_n5_budget_scope.run_id != producer_run_binding.run_id
                or physical_n5_budget_scope.tenant_id != producer_run_binding.tenant_id
                or physical_n5_budget_scope.cell_id != producer_run_binding.cell_id
                or physical_n5_budget_scope.job_id != producer_run_binding.control_job_id
                or physical_n5_budget_scope.effective_execution_profile
                != producer_run_binding.profile_id
            ):
                raise ValueError("nl_physical_budget_scope_run_binding_mismatch")
            if producer_run_id != producer_run_binding.run_id:
                from polisyos.runtime.quality.generation_cycle import (
                    GenerationCycleError,
                )

                raise GenerationCycleError("control_nl_budget_run_id_binding_mismatch")
            settlement_store = self._llm_producer_settlement_store
            if settlement_store is None:
                from polisyos.runtime.quality.generation_cycle import (
                    GenerationCycleError,
                )

                raise GenerationCycleError("control_nl_budget_settlement_store_not_established")
            producer_budget_reconciler = _build_control_nl_producer_budget_reconciler(
                settlement_store=settlement_store,
                producer_run_binding=producer_run_binding,
                budget_state=budget_state,
                invocation_guard_binding=physical_n5_budget_scope,
            )

        advisory_memory_retention_profile = None
        if verified_nl_job_scope is not None:
            try:
                from polisyos.core.artifacts import ArtifactRef
                from polisyos.core.security import TenantContext
                from polisyos.runtime.http.services.control.generation_cycle import (
                    N4AdvisoryMemoryRetentionProfileSelectionV1,
                )
                from polisyos.runtime.quality.cycle_substrate import VerifiedNLJobScope

                if (
                    type(verified_nl_job_scope) is VerifiedNLJobScope
                    and verified_nl_job_scope._was_issued_by_verified_nl_execution_owner
                ):
                    admission = self._control_store.current_execution_job_admission()
                    created = self._control_store.get_job_created_event_payload(
                        admission.job.job_id
                    )
                    tenant_context = TenantContext(
                        tenant_id=verified_nl_job_scope.tenant_id,
                        cell_id=verified_nl_job_scope.cell_id,
                    )
                    resolved_profile = self._registry_providers.advisory_memory_profile_for(
                        tenant_context
                    )
                    if "n4_advisory_memory_retention_selection" not in created:
                        if resolved_profile is not None:
                            logger.warning(
                                "N4 advisory retention profile selection withheld "
                                "reason_code=n4_advisory_memory_retention_selection_missing"
                            )
                    else:
                        try:
                            selected_retention = (
                                N4AdvisoryMemoryRetentionProfileSelectionV1.model_validate(
                                    created["n4_advisory_memory_retention_selection"],
                                    strict=True,
                                )
                            )
                        except (TypeError, ValueError):
                            logger.warning(
                                "N4 advisory retention profile selection withheld "
                                "reason_code=n4_advisory_memory_retention_selection_invalid"
                            )
                        else:
                            if resolved_profile is None:
                                logger.warning(
                                    "N4 advisory retention profile selection withheld "
                                    "reason_code=n4_advisory_memory_retention_profile_not_current"
                                )
                            else:
                                selected_request_ref = ArtifactRef.model_validate(
                                    created["nl_request_payload_artifact_ref"], strict=True
                                )
                                registry_root = resolved_profile.lesson_registry_root.resolve(
                                    strict=True
                                )
                                root_hash = (
                                    "sha256:"
                                    + hashlib.sha256(str(registry_root).encode("utf-8")).hexdigest()
                                )
                                if (
                                    admission.job.kind == "natural_language_run"
                                    and admission.job.state == "running"
                                    and admission.scope.status == "established"
                                    and admission.scope.actor_authenticated
                                    and admission.scope.tenant_id == tenant_context.tenant_id
                                    and admission.scope.cell_id == tenant_context.cell_id
                                    and admission.job.payload_ref
                                    == str(selected_request_ref.artifact_id)
                                    and selected_retention.tenant_id == tenant_context.tenant_id
                                    and selected_retention.cell_id == tenant_context.cell_id
                                    and selected_retention.purpose == resolved_profile.purpose
                                    and selected_retention.retention_rule_id
                                    == resolved_profile.retention_rule_id
                                    and selected_retention.retention_rule_version
                                    == resolved_profile.retention_rule_version
                                    and selected_retention.lesson_registry_root_sha256 == root_hash
                                ):
                                    advisory_memory_retention_profile = resolved_profile
                                else:
                                    logger.warning(
                                        "N4 advisory retention profile selection withheld "
                                        "reason_code=n4_advisory_memory_retention_selection_binding_mismatch"
                                    )
            except Exception as exc:
                # Retention is optional. A stale or malformed server profile
                # must withhold this side effect without blocking N4 itself.
                logger.warning(
                    "N4 advisory retention profile selection withheld "
                    "reason_code=n4_advisory_memory_retention_profile_revalidation_failed "
                    "error_type=%s",
                    type(exc).__name__[:80],
                )

        return await run_catalog_source_awaitable(
            self._catalog_serving_source,
            compile_and_run_recursive_generation_cycle(
                raw_request=raw_request,
                context=context,
                trusted_source_context=trusted_source_context,
                model_name=model_name,
                execution_intent=execution_intent,
                joint_interaction_candidate_intent=joint_interaction_candidate_intent,
                joint_interaction_request_payload_ref=joint_interaction_request_payload_ref,
                n4_proposal_only=n4_proposal_only,
                n4_proposal_only_origin=n4_proposal_only_origin,
                **(
                    {"n4_advisory_preparer_for_domain": n4_advisory_preparer_for_domain}
                    if n4_advisory_preparer_for_domain is not None
                    else {}
                ),
                producer_run_id=producer_run_id,
                producer_settlement_store=self._llm_producer_settlement_store,
                _producer_budget_reconciler=producer_budget_reconciler,
                compiler_gateway=compiler_gateway,
                **(
                    {"problem_framing_store": self._artifact_store}
                    if FRAMING_CONTEXT_KEY in context
                    else {}
                ),
                budget_state=budget_state,
                recursive_budget=recursive_budget,
                recursive_budget_resolution=recursive_budget_resolution,
                **(
                    {"candidate_n5_pause_callback": candidate_n5_pause_callback}
                    if candidate_n5_pause_callback is not None
                    else {}
                ),
                **(
                    {"candidate_n5_resume": candidate_n5_resume}
                    if candidate_n5_resume is not None
                    else {}
                ),
                target_world_scope_profile_id=target_world_scope_profile_id,
                capability_resolver=self._registry_providers.capability_resolver,
                catalog_run_profile=self._catalog_run_profile,
                catalog_serving_source=self._catalog_serving_source,
                fastlane_resolution_policy=self._fastlane_resolution_policy,
                cycle_substrate_context_resolver=cycle_substrate_context_resolver,
                candidate_simulation_currentness_resolver=(
                    candidate_simulation_currentness_resolver
                ),
                generic_cycle_simulation_admission_owner=(
                    self._generic_cycle_simulation_admission_owner
                    if generic_cycle_simulation_handoff_resolver is not None
                    else None
                ),
                generic_cycle_simulation_handoff_resolver=(
                    generic_cycle_simulation_handoff_resolver
                ),
                enable_contract_testing_credal_source_attempts=(
                    self._enable_contract_testing_credal_source_attempts
                ),
                generic_cycle_simulation_currentness_resolver=(
                    generic_cycle_simulation_currentness_resolver
                ),
                native_derivation_planning_selector=self.native_derivation_planning_selections,
                verified_nl_job_scope=verified_nl_job_scope,
                advisory_memory_retention_profile=advisory_memory_retention_profile,
                physical_n5_budget_scope=physical_n5_budget_scope,
                n4_recursive_source=n4_recursive_source,
                generation_source_repository=GenerationSourceRepository(self._artifact_store),
                recursive_leaf_context_owner=recursive_leaf_context_owner,
                root_evaluation_context=root_evaluation_context,
                measurement_root_execution_binding=measurement_root_execution_binding,
                eval_safety_verifier=self._evaluation_safety_admission_verifier,
                promotion_runtime=self._promotion_runtime,
                repo_root=self._repo_root,
            ),
        )

    @property
    def step_up_replay_store(self) -> StepUpReplayStore:
        """Expose the narrow durable one-use assertion store."""
        return cast("StepUpReplayStore", self._control_store)

    def resolve_generation_value_choices(
        self,
        *,
        compiled_run_ref: str,
        evidence: NormativeRunEvidenceRefs | None = None,
        evaluated_at: datetime,
        compiled_artifact_ref: ArtifactRef | None = None,
    ) -> NormativeRunDisposition:
        """Persist and replay current source-bound S8 choices through the deployment owner."""
        from polisyos.runtime.http.services.control.generation_cycle import (
            normative_owner_for_runtime_store,
            produce_normative_run_disposition,
        )

        owner = normative_owner_for_runtime_store(
            self._artifact_store,
            self._normative_authority_trust,
            signature_verifier=self._promotion_runtime.signature_verifier,
            repo_root=self._repo_root,
        )
        return produce_normative_run_disposition(
            store=self._artifact_store,
            owner=owner,
            compiled_run_ref=compiled_run_ref,
            evidence=evidence,
            evaluated_at=evaluated_at,
            compiled_artifact_ref=compiled_artifact_ref,
        )

    def _normative_owned_job_source(
        self, record: ControlJobRecord
    ) -> tuple[ArtifactRef, ArtifactRef]:
        """Bind outputs to the completed job's exact lease-attempt Core trace."""
        from polisyos.core.artifacts.manifest import artifact_ref_identity_key

        if record.run_id is None or record.payload_ref is None:
            raise ValueError("normative_evidence_job_run_missing")
        payload = self._load_payload_ref(
            record.payload_ref,
            kind=f"runtime.control_job_payload.{record.kind}",
        )
        tenant_id = payload.get("tenant_id") if isinstance(payload, Mapping) else None
        cell_id = payload.get("cell_id") if isinstance(payload, Mapping) else None
        if (
            not isinstance(tenant_id, str)
            or not tenant_id.strip()
            or not isinstance(cell_id, str)
            or not cell_id.strip()
            or payload.get("run_id") != record.run_id
        ):
            raise ValueError("normative_evidence_job_scope_not_established")
        terminal = load_completed_control_job_core_run_source(
            store=self._artifact_store,
            core_runs_root=self._core_runs_root,
            job=record,
            expected_control_run_id=record.run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        outputs = terminal.manifest.outputs
        compiled = [
            ref for ref in outputs if ref.kind == "runtime.compiled_recursive_generation_cycle"
        ]
        normative = [
            ref for ref in outputs if ref.kind == "runtime.normative_generation_composition"
        ]
        if (
            terminal.manifest.status != "ok"
            or len(outputs) != 2
            or len(compiled) != 1
            or len(normative) != 1
        ):
            raise ValueError("normative_evidence_owned_run_source_mismatch")
        progress = record.progress
        try:
            selected_compiled = ArtifactRef.model_validate(
                progress.get("compiled_recursive_generation_cycle_artifact_ref")
            )
            selected_normative = ArtifactRef.model_validate(
                progress.get("normative_disposition_artifact_ref")
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("normative_evidence_owned_output_ref_not_established") from exc
        if (
            artifact_ref_identity_key(selected_compiled) != artifact_ref_identity_key(compiled[0])
            or artifact_ref_identity_key(selected_normative)
            != artifact_ref_identity_key(normative[0])
            or progress.get("compiled_recursive_generation_cycle_ref")
            != str(compiled[0].artifact_id)
            or progress.get("normative_disposition_ref") != str(normative[0].artifact_id)
        ):
            raise ValueError("normative_evidence_owned_output_selection_mismatch")
        return selected_compiled, selected_normative

    def resolve_completed_control_job_core_run_source(
        self,
        job: ControlJobRecord,
        *,
        expected_control_run_id: str,
        tenant_id: str,
        cell_id: str,
    ) -> TerminalCoreRunSource:
        """Resolve a completed job through its exact lease-attempt Core owner."""
        return load_completed_control_job_core_run_source(
            store=self._artifact_store,
            core_runs_root=self._core_runs_root,
            job=job,
            expected_control_run_id=expected_control_run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )

    def verify_acquisition_source_budget_owner(
        self,
        *,
        closure: _AcquisitionSourceBudgetIdentity,
    ) -> BudgetLedgerProducerRunBinding:
        """Read the completed NL producer and its existing settlement owner."""
        from polisyos.scientist.orchestration.engine import BudgetLedgerProducerRunBinding

        source_job_id, run_id = closure.source_job_id, closure.run_id
        tenant_id, cell_id = closure.tenant_id, closure.cell_id
        job = self._control_store.get_job(source_job_id)
        if (
            job is None
            or job.kind != "natural_language_run"
            or job.state != "completed"
            or job.run_id != run_id
            or job.capability_manifest_ref != closure.capability_manifest_ref
        ):
            raise ValueError("acquisition_source_budget_job_not_established")
        scope = self._control_store.historical_completed_job_execution_scope(
            job_id=source_job_id, expected_run_id=run_id
        )
        if (
            scope.status != "established"
            or scope.actor_authenticated is not True
            or scope.tenant_id != tenant_id
            or scope.cell_id != cell_id
        ):
            raise ValueError("acquisition_source_budget_scope_not_established")
        self.resolve_completed_control_job_core_run_source(
            job, expected_control_run_id=run_id, tenant_id=tenant_id, cell_id=cell_id
        )
        if self._llm_producer_settlement_store is None:
            raise ValueError("acquisition_source_budget_settlement_not_established")
        return BudgetLedgerProducerRunBinding(
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            profile_id=job.effective_execution_profile,
            control_job_id=source_job_id,
        )

    def _current_verified_nl_budget_scope(self) -> VerifiedNLJobBudgetScope:
        """Reissue financial scope from the exact current NL owner and lease."""
        from polisyos.runtime.quality.cycle_substrate import VerifiedNLJobBudgetScope

        if type(self) is not ControlPlaneService:
            raise ValueError("nl_physical_budget_scope_owner_not_established")
        admission = self._control_store.current_execution_job_admission()
        job, scope = admission.job, admission.scope
        if (
            job.kind != "natural_language_run"
            or job.state != "running"
            or not job.payload_ref
            or not job.capability_manifest_ref
            or scope.status != "established"
            or scope.actor_authenticated is not True
        ):
            raise ValueError("nl_physical_budget_scope_owner_not_established")
        payload = self._payload_for_execution_scope(
            self._load_control_nl_job_payload(job), job=job, execution_scope=scope
        )
        manifest_ref, manifest = self._resolve_capability_manifest_for_execution(
            job=job, admission=admission, execution_scope=scope
        )
        binding = self._require_nl_job_execution_intent_binding(
            job=job,
            admission=admission,
            execution_scope=scope,
            payload=payload,
            capability_manifest_ref=manifest_ref,
            capability_manifest=manifest,
        )
        issued = binding.get("_verified_nl_job_budget_scope")
        if (
            type(issued) is not VerifiedNLJobBudgetScope
            or not issued._was_issued_by_verified_nl_budget_owner
            or issued._budget_scope_owner is not self
        ):
            raise ValueError("nl_physical_budget_scope_owner_not_established")
        after = self._control_store.current_execution_job_admission()
        if (
            after.job.job_id != job.job_id
            or after.job.run_id != job.run_id
            or after.job.lease_owner != job.lease_owner
            or after.job.attempt != job.attempt
            or after.job.payload_ref != job.payload_ref
            or after.job.capability_manifest_ref != job.capability_manifest_ref
            or after.scope != scope
        ):
            raise ValueError("nl_physical_budget_scope_owner_changed")
        return issued

    def revalidate_verified_nl_budget_scope(
        self, verified_scope: VerifiedNLJobBudgetScope
    ) -> Literal[
        "legacy_omitted",
        "hard_total_usd",
        "explicit_null",
        "metered_paid_producers_and_bounded_candidate",
    ]:
        """Reopen the current NL worker's original signed budget scope for N5."""
        from polisyos.runtime.quality.cycle_substrate import VerifiedNLJobBudgetScope

        if (
            type(verified_scope) is not VerifiedNLJobBudgetScope
            or not verified_scope._was_issued_by_verified_nl_budget_owner
            or verified_scope._budget_scope_owner is not self
        ):
            raise ValueError("nl_physical_budget_scope_owner_not_established")
        replayed = self._current_verified_nl_budget_scope()
        if replayed._budget_scope_identity() != verified_scope._budget_scope_identity():
            raise ValueError("nl_physical_budget_scope_replay_mismatch")
        if not verified_scope.run_budget_scope_present:
            return "legacy_omitted"
        if verified_scope.run_budget_scope is None:
            return "explicit_null"
        if (
            verified_scope.run_budget_scope == "metered_paid_producers_and_bounded_candidate"
            and verified_scope.run_budget_usd is None
        ):
            raise ValueError("nl_physical_budget_cap_not_established")
        return verified_scope.run_budget_scope

    def acquisition_source_global_budget_usd(
        self, *, closure: _AcquisitionSourceBudgetIdentity
    ) -> Decimal:
        """Resolve the original admitted NL run cap from its owned payload."""
        from decimal import Decimal, InvalidOperation

        from polisyos.core.artifacts import ArtifactID, load_core_json_artifact

        self.verify_acquisition_source_budget_owner(closure=closure)
        job = self._control_store.get_job(closure.source_job_id)
        if job is None or job.payload_ref != closure.source_payload_ref:
            raise ValueError("acquisition_source_budget_payload_changed")
        selector = ArtifactID.model_validate(closure.source_payload_ref)
        manifest = self._artifact_store.get_manifest(selector)
        if (
            manifest.kind != "runtime.control_job_payload.natural_language_run"
            or manifest.artifact_schema is None
            or manifest.artifact_schema.name != "polisyos.runtime.ControlJobPayload"
        ):
            raise ValueError("acquisition_source_budget_payload_unverified")
        payload = load_core_json_artifact(self._artifact_store, selector)
        if not isinstance(payload, dict) or any(
            payload.get(name) != getattr(closure, name)
            for name in ("tenant_id", "cell_id", "run_id")
        ):
            raise ValueError("acquisition_source_budget_payload_scope_mismatch")
        try:
            value = payload.get("run_budget_usd")
            budget = Decimal("5" if value is None else str(value))
        except (InvalidOperation, ValueError) as exc:
            raise ValueError("acquisition_source_budget_cap_invalid") from exc
        if not budget.is_finite() or budget < 0:
            raise ValueError("acquisition_source_budget_cap_invalid")
        return budget

    def read_original_run_budget_scope(
        self, *, closure: _AcquisitionSourceBudgetIdentity
    ) -> OriginalRunBudgetScopeEvidence:
        """Replay the original NL budget choice without inventing a live lease.

        Legacy omission remains distinct; explicit choices require the admitted
        request snapshot. No returned scope is an execution permit.
        """
        self.acquisition_source_global_budget_usd(closure=closure)
        return _read_original_run_budget_scope_historical(
            artifact_store=self._artifact_store,
            get_job=self._control_store.get_job,
            historical_execution_scope=self._control_store.historical_completed_job_execution_scope,
            get_created_event=self._control_store.get_job_created_event_payload,
            closure=closure,
        )

    def verify_candidate_experiment_intent(
        self, *, closure: _AcquisitionSourceBudgetIdentity
    ) -> OriginalRunBudgetScopeEvidence:
        """Replay the explicit experiment and original limited budget; not a permit."""
        evidence = self.verify_candidate_unpriced_budget_scope(closure=closure)
        return _require_candidate_experiment_intent_historical(evidence)

    def verify_candidate_unpriced_budget_scope(
        self, *, closure: _AcquisitionSourceBudgetIdentity
    ) -> OriginalRunBudgetScopeEvidence:
        """Require the explicitly authorized limited-candidate budget scope."""
        evidence = self.read_original_run_budget_scope(closure=closure)
        return _require_candidate_unpriced_budget_scope_historical(evidence)

    def verify_candidate_source_budget_window_historical(
        self,
        *,
        closure: VerifiedAcquisitionRouteClosure,
        action: CandidateAcquisitionActionReceipt,
    ) -> None:
        """Reopen the source-ledger window without renewing its baseline or lease."""
        from polisyos.scientist.orchestration.engine import (
            BudgetLedgerReentryBudgetScope,
        )

        if (
            action.tenant_id != closure.tenant_id
            or action.cell_id != closure.cell_id
            or action.run_id != closure.run_id
            or action.source_job_id != closure.source_job_id
            or action.route_id != closure.route_id
            or action.selection.design_problem_ref != closure.design_problem_ref
        ):
            raise ValueError("acquisition_source_budget_history_scope_mismatch")
        binding = self.verify_acquisition_source_budget_owner(closure=closure)
        scope = BudgetLedgerReentryBudgetScope(
            run_binding=binding,
            action_job_id=action.action_job_id,
            route_id=action.route_id,
            action_generation=action.action_generation,
            action_phase_ref=action.action_phase_ref,
            source_payload_ref=closure.source_payload_ref,
            profile_selection_ref=action.profile_selection_ref,
        )
        store = self._llm_producer_settlement_store
        if type(store) is not BudgetMiddleware:
            raise ValueError("acquisition_source_budget_settlement_not_established")
        window = store.resolve_reentry_budget_window_safe(scope)
        if (
            window is None
            or window.scope != scope
            or window.window_id != action.candidate_budget_window_id
            or window.record_digest != action.candidate_budget_window_digest
            or window.fresh_limit_usd != action.selection.reentry_budget_usd
            or window.global_limit_usd != self.acquisition_source_global_budget_usd(closure=closure)
        ):
            raise ValueError("acquisition_source_budget_history_window_mismatch")

    def verify_completed_recursive_capacity_partial(
        self,
        *,
        source_job_id: str,
        run_id: str,
        tenant_id: str,
        cell_id: str,
        partial: RecursiveGenerationCyclePartialRunV4,
    ) -> bool:
        """Verify a completed NL job's capacity stop without creating a budget observer."""
        from polisyos.core.artifacts import artifact_ref_identity_key, load_core_json_artifact
        from polisyos.runtime.http.services.control.generation_cycle import (
            CompiledRecursiveGenerationCycleRun,
        )
        from polisyos.runtime.quality.generation_cycle import (
            resolve_generic_n5_historical_cycle_join,
        )
        from polisyos.runtime.quality.generic_simulation_admission import (
            GenericCycleN5RequestProfileV3,
        )
        from polisyos.runtime.quality.recursive_generation_cycle import (
            RecursiveCycleNode,
            RecursiveGenerationCyclePartialRunV4,
            verify_recursive_standard_n5_capacity_partial_run_historical,
        )
        from polisyos.scientist.orchestration.engine import (
            BudgetLedgerProducerRunBinding,
        )

        if type(partial) is not RecursiveGenerationCyclePartialRunV4:
            raise ValueError("recursive_capacity_historical_partial_untyped")
        job = self._control_store.get_job(source_job_id)
        if (
            job is None
            or job.kind != "natural_language_run"
            or job.state != "completed"
            or job.run_id != run_id
        ):
            raise ValueError("recursive_capacity_historical_job_not_completed")
        scope = self._control_store.historical_completed_job_execution_scope(
            job_id=source_job_id, expected_run_id=run_id
        )
        if (
            scope.status != "established"
            or scope.actor_authenticated is not True
            or scope.tenant_id != tenant_id
            or scope.cell_id != cell_id
        ):
            raise ValueError("recursive_capacity_historical_scope_mismatch")
        terminal = self.resolve_completed_control_job_core_run_source(
            job, expected_control_run_id=run_id, tenant_id=tenant_id, cell_id=cell_id
        )
        selected = artifacts.ArtifactRef.model_validate(
            job.progress.get("compiled_recursive_generation_cycle_artifact_ref")
        )
        outputs = tuple(
            ref
            for ref in terminal.manifest.outputs
            if ref.kind == "runtime.compiled_recursive_generation_cycle"
        )
        if (
            terminal.manifest.status != "ok"
            or len(outputs) != 1
            or selected.manifest_profile_sha256 is None
            or artifact_ref_identity_key(selected) != artifact_ref_identity_key(outputs[0])
            or job.progress.get("compiled_recursive_generation_cycle_ref")
            != str(selected.artifact_id)
        ):
            raise ValueError("recursive_capacity_historical_output_not_selected")
        compiled = CompiledRecursiveGenerationCycleRun.model_validate(
            load_core_json_artifact(self._artifact_store, selected)
        )
        if (
            compiled.recursive_run != partial
            or compiled.generic_cycle_simulation_handoff is None
            or compiled.n4_child_profile_set_ref is None
            or compiled.n4_recursive_source_ref is None
            or compiled.n4_recursive_source_job_id != source_job_id
            or compiled.n4_recursive_source_run_id != run_id
            or compiled.n4_recursive_source_tenant_id != tenant_id
            or compiled.n4_recursive_source_cell_id != cell_id
        ):
            raise ValueError("recursive_capacity_historical_compiled_binding_mismatch")
        policies = []
        for node in partial.nodes:
            if not isinstance(node, RecursiveCycleNode) or node.cycle_run is None:
                continue
            for cycle in node.cycle_run.cycles:
                if cycle.simulation.simulation_result_ref is None:
                    continue
                if node.leaf_context_ref is None:
                    raise ValueError("recursive_capacity_historical_leaf_context_missing")
                join = resolve_generic_n5_historical_cycle_join(
                    artifact_store=self._artifact_store,
                    cycle_run=node.cycle_run,
                    cycle_index=cycle.cycle_index,
                    node_ref=node.node_ref,
                    leaf_context_ref=node.leaf_context_ref,
                    child_profile_set_ref=compiled.n4_child_profile_set_ref,
                    expected_parent_handoff=compiled.generic_cycle_simulation_handoff,
                    expected_parent_problem=compiled.design_problem,
                    expected_parent_n4_source_ref=compiled.n4_recursive_source_ref,
                    expected_job_id=source_job_id,
                    expected_run_id=run_id,
                    expected_tenant_id=tenant_id,
                    expected_cell_id=cell_id,
                )
                if join.status != "resolved" or join.input_record is None:
                    raise ValueError("recursive_capacity_historical_n5_join_unavailable")
                n5 = join.input_record.profile.n5
                if (
                    type(n5) is not GenericCycleN5RequestProfileV3
                    or n5.invocation_quota_policy is None
                    or n5.invocation_purpose != "standard"
                ):
                    raise ValueError("recursive_capacity_historical_policy_unavailable")
                policies.append(n5.invocation_quota_policy)
        if not policies or any(policy != policies[0] for policy in policies[1:]):
            raise ValueError("recursive_capacity_historical_policy_ambiguous")
        store = self._llm_producer_settlement_store
        if type(store) is not BudgetMiddleware:
            raise ValueError("recursive_capacity_historical_ledger_unavailable")
        binding = BudgetLedgerProducerRunBinding(
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            profile_id=job.effective_execution_profile,
            control_job_id=source_job_id,
        )
        return verify_recursive_standard_n5_capacity_partial_run_historical(
            partial,
            settlement_store=store,
            expected_run_binding=binding,
            expected_policy=policies[0],
            store=self._artifact_store,
        )

    def build_acquisition_source_budget_observer(
        self,
        *,
        closure: VerifiedAcquisitionRouteClosure,
        budget_state: BudgetState,
        reentry_budget_scope: BudgetLedgerReentryBudgetScope,
    ) -> ProducerBudgetObserver:
        """Bind the verified NL producer to the current acquisition worker."""
        from polisyos.runtime.quality.acquisition_route_loop import AcquisitionRouteLoop

        binding = self.verify_acquisition_source_budget_owner(closure=closure)
        if reentry_budget_scope.run_binding != binding:
            raise ValueError("acquisition_source_budget_window_binding_mismatch")
        run_id, tenant_id, cell_id = closure.run_id, closure.tenant_id, closure.cell_id
        admission = self._control_store.current_execution_job_admission()
        if (
            admission.job.kind != "acquisition"
            or admission.job.state != "running"
            or admission.job.run_id != run_id
            or admission.scope.status != "established"
            or admission.scope.actor_authenticated is not True
            or admission.scope.tenant_id != tenant_id
            or admission.scope.cell_id != cell_id
        ):
            raise ValueError("acquisition_source_budget_action_not_established")
        current = AcquisitionRouteLoop(
            control_store=self._control_store,
            artifact_store=self._artifact_store,
            event_log=self._diagnostic_event_log,
            core_source_resolver=self.resolve_completed_control_job_core_run_source,
            tenant_id=tenant_id,
            cell_id=cell_id,
            action_outcome_reader=self.acquisition_route_sink,
        ).resolve_current_route(
            run_id=run_id, route_id=closure.route_id, action_job_id=admission.job.job_id
        )
        if current != closure:
            raise ValueError("acquisition_source_budget_route_changed")
        settlement_store = self._llm_producer_settlement_store
        if settlement_store is None:
            raise ValueError("acquisition_source_budget_settlement_not_established")
        return _build_control_nl_producer_budget_reconciler(
            settlement_store=settlement_store,
            producer_run_binding=binding,
            budget_state=budget_state,
            reentry_budget_scope=reentry_budget_scope,
        )

    @contextmanager
    def native_derivation_producer_scope(
        self,
        *,
        bridge: object,
        closure: VerifiedAcquisitionRouteClosure,
        observer: ProducerBudgetObserver,
        reentry_budget_scope: BudgetLedgerReentryBudgetScope,
    ) -> Iterator[None]:
        """Bind current Native N4 admission to its original durable producer ledger.

        The ledger keeps the original producer's run and attempt attribution;
        the reentry window separately selects the current acquisition action.
        Neither that historical binding nor this scope issues an action grant.
        """
        from polisyos.runtime.http.services.control.producer_basis import (
            _ControlJobProducerIntent,
        )
        from polisyos.runtime.quality.acquisition_world_growth import (
            _ATTEMPT_KIND,
            AcquisitionWorldGrowthAttempt,
            AcquisitionWorldGrowthBridge,
        )
        from polisyos.runtime.quality.native_settled_draft import (
            _native_settled_draft_scope,
            _verify_settled_draft,
        )
        from polisyos.scientist import gateway_cache_reuse_scope
        from polisyos.scientist.orchestration.engine import (
            BudgetLedgerProducerRecord,
            BudgetMiddleware,
            ProducerBudgetObserver,
        )

        if (
            type(self) is not ControlPlaneService
            or type(bridge) is not (AcquisitionWorldGrowthBridge)
            or bridge._source_control_service is not self
        ):
            raise ValueError("native_reentry_producer_owner_not_established")
        binding = self.verify_acquisition_source_budget_owner(closure=closure)
        store = self._llm_producer_settlement_store
        if (
            type(store) is not BudgetMiddleware
            or type(observer) is not ProducerBudgetObserver
            or observer._store is not store
            or observer._binding != binding
            or observer.reentry_budget_window is None
            or observer.reentry_budget_window.scope != reentry_budget_scope
            or reentry_budget_scope.run_binding != binding
            or reentry_budget_scope.source_payload_ref != closure.source_payload_ref
        ):
            raise ValueError("native_reentry_producer_budget_mismatch")
        source_job = self._control_store.get_job(closure.source_job_id)
        if source_job is None or source_job.state != "completed":
            raise ValueError("native_reentry_producer_source_missing")
        selected, phase, admission = bridge._current_native_reentry_action(
            closure=closure, action_phase_ref=reentry_budget_scope.action_phase_ref
        )
        recovery = self._control_store.current_native_acquisition_custody_recovery()
        if (
            reentry_budget_scope.action_job_id != phase.job_id
            or reentry_budget_scope.action_generation != phase.action_generation
            or reentry_budget_scope.route_id != phase.route_id
        ):
            raise ValueError("native_reentry_producer_action_mismatch")

        def validate_current_admission() -> None:
            fresh_selected, fresh_phase, fresh = bridge._current_native_reentry_action(
                closure=closure, action_phase_ref=reentry_budget_scope.action_phase_ref
            )
            if (
                fresh_selected != selected
                or fresh_phase != phase
                or fresh.job.job_id != admission.job.job_id
                or fresh.job.lease_owner != admission.job.lease_owner
                or fresh.attempt != admission.attempt
                or fresh.scope != admission.scope
                or store.resolve_reentry_budget_window_safe(reentry_budget_scope)
                != observer.reentry_budget_window
            ):
                raise ValueError("native_reentry_producer_action_changed")

        def bounded_operation[T](operation: Callable[[], T]) -> T:
            # Observe before the actual begin, never reinterpret that newly
            # pending begin as settled spend in the post-begin lease check.
            validate_current_admission()
            ProducerBudgetObserver.admit(observer)
            return run_guarded_dependency_operation(self._control_store, operation)

        def observe_intent(intent: LLMProducerIntent, receipt: object) -> None:
            actual = run_guarded_dependency_operation(
                self._control_store, lambda: store.resolve_producer_event_safe(intent.event_id)
            )
            if type(actual) is not BudgetLedgerProducerRecord or actual != receipt:
                raise ValueError("native_reentry_producer_begin_readback_mismatch")
            source = _ControlJobProducerIntent(intent=intent, begin_receipt=actual)
            if source.begin_receipt.run_binding != binding or (
                source.begin_receipt.control_job_attempt != source_job.attempt
            ):
                raise ValueError("native_reentry_producer_begin_owner_mismatch")
            validate_current_admission()

        validate_current_admission()
        draft_scope = nullcontext()
        direct_dispatch = None
        window = observer.reentry_budget_window
        if recovery is not None and recovery.settled_draft is not None:
            draft = recovery.settled_draft
            started_at = recovery.failed_lease_started_at
            if started_at is None:
                raise ValueError("native_settled_draft_failed_lease_missing")
            failed_at = datetime.fromisoformat(recovery.event.payload["failed_event"]["created_at"])

            def reopen_settled_draft() -> LLMProducerSettlement:
                validate_current_admission()
                if self._control_store.current_native_acquisition_custody_recovery() != recovery:
                    raise ValueError("native_settled_draft_recovery_changed")
                snapshot = run_guarded_dependency_operation(
                    self._control_store, store.snapshot_safe
                )
                result = _verify_settled_draft(
                    draft,
                    snapshot=snapshot,
                    window=window,
                    source_attempt=source_job.attempt,
                    failed_lease_started_at=started_at,
                    failed_at=failed_at,
                )
                validate_current_admission()
                return result

            reopen_settled_draft()
            draft_scope = _native_settled_draft_scope(draft, reopen_settled_draft)
        elif recovery is not None and recovery.n4_recovery is not None:
            from polisyos.runtime.quality.native_settled_draft import (
                VerifiedNativeSettledN4Recovery,
                _native_settled_n4_scope,
                _verify_baseline_n4_response,
                _verify_settled_n4_recovery,
            )

            selected_recovery = recovery.n4_recovery
            if closure.prior_paid_input_admission is None:
                raise ValueError("native_settled_n4_paid_input_missing")
            prior_records = self._control_store._native_acquisition_custody_recovery_records(
                phase.job_id
            )
            prior = next(
                (
                    record
                    for record in prior_records
                    if record.event.event_id == selected_recovery.prior_recovery_event_id
                ),
                None,
            )
            if (
                prior is None
                or prior.event.payload_sha256 != selected_recovery.prior_recovery_event_sha256
                or prior.failed_lease_started_at is None
                or prior.settled_draft != selected_recovery.draft
                or prior.head != recovery.head
                or prior.recovery_attempt != recovery.interrupted_attempt
            ):
                raise ValueError("native_settled_n4_prior_recovery_changed")
            failed_lease_started_at = prior.failed_lease_started_at
            failed_at = datetime.fromisoformat(prior.event.payload["failed_event"]["created_at"])
            interrupted = recovery.event.payload["interrupted_running_event"]
            action_started_at = datetime.fromisoformat(interrupted["created_at"])
            action_expires_at = datetime.fromisoformat(
                recovery.event.payload["interrupted_job"]["lease_expires_at"]
            )

            def reopen_settled_n4() -> VerifiedNativeSettledN4Recovery:
                validate_current_admission()
                if self._control_store.current_native_acquisition_custody_recovery() != recovery:
                    raise ValueError("native_settled_n4_recovery_changed")
                snapshot = run_guarded_dependency_operation(
                    self._control_store, store.snapshot_safe
                )
                proof = _verify_settled_n4_recovery(
                    selected_recovery,
                    snapshot=snapshot,
                    window=window,
                    source_attempt=source_job.attempt,
                    source_lease_started_at=failed_lease_started_at,
                    source_failed_at=failed_at,
                    action_lease_started_at=action_started_at,
                    action_lease_expires_at=action_expires_at,
                )
                validate_current_admission()
                return proof

            def reopen_baseline_n4(
                record: BudgetLedgerProducerRecord, stage: str
            ) -> LLMSettledResponse:
                from polisyos.runtime.http.services.control.producer_basis import (
                    read_control_job_producer_basis,
                )
                from polisyos.runtime.quality.generation_source import GenerationSourceRepository

                if self._control_store.current_native_acquisition_custody_recovery() != recovery:
                    raise ValueError("native_settled_n4_recovery_changed")
                terminal = self.resolve_completed_control_job_core_run_source(
                    source_job,
                    expected_control_run_id=binding.run_id,
                    tenant_id=binding.tenant_id,
                    cell_id=binding.cell_id,
                )
                begins = read_control_job_producer_basis(
                    store=self._artifact_store,
                    terminal=terminal,
                    run_binding=binding,
                    attempt=source_job.attempt,
                )
                source, context_ref, n4_ref = bridge._native_derivation_reentry_source_refs(closure)
                simulation = closure.source_cycle.simulation
                if (
                    source.schema_version
                    != "policyos.runtime.n7_configured_candidate_port_source.v3"
                    or simulation.generic_profile_ref is None
                ):
                    raise ValueError("native_settled_n4_baseline_response_not_established")
                original = GenerationSourceRepository(self._artifact_store).load(
                    n4_ref,
                    run_id=source.source_generation_run_id,
                    expected_job_id=binding.control_job_id,
                    expected_run_id=binding.run_id,
                    expected_tenant_id=binding.tenant_id,
                    expected_cell_id=binding.cell_id,
                    context_job_ref=context_ref,
                    profile_ref=simulation.generic_profile_ref,
                    n4_child_profile_family_ref=simulation.generic_n4_child_profile_family_ref,
                )
                if original.cycle_index != source.cycle_index:
                    raise ValueError("native_settled_n4_baseline_response_not_established")
                snapshot = run_guarded_dependency_operation(
                    self._control_store, store.snapshot_safe
                )
                response = _verify_baseline_n4_response(
                    record,
                    stage=stage,
                    snapshot=snapshot,
                    window=window,
                    begin=begins.get(record.event_id),
                    calls=original.generation_result.llm_calls,
                )
                validate_current_admission()
                if self._control_store.current_native_acquisition_custody_recovery() != recovery:
                    raise ValueError("native_settled_n4_recovery_changed")
                return response

            reopen_settled_n4()
            draft_scope = _native_settled_n4_scope(
                selected_recovery, reopen_settled_n4, reopen_baseline=reopen_baseline_n4
            )
        if recovery is not None and (
            recovery.settled_draft is not None or recovery.n4_recovery is not None
        ):
            paid = closure.prior_paid_input_admission
            if paid is not None:
                subject = {
                    "tenant_id": closure.tenant_id,
                    "cell_id": closure.cell_id,
                    "run_id": closure.run_id,
                    "source_job_id": closure.source_job_id,
                }
                heads = self._control_store.list_acquisition_action_heads_for_source(**subject)
                selected_heads = tuple(head for head in heads if head.route_id == closure.route_id)
                if not selected_heads or selected_heads[-1] != recovery.head:
                    raise ValueError("native_reentry_producer_action_changed")
                attempt_pointer = bridge._growth_pointer(selected, create=False).with_suffix(
                    ".attempt.json"
                )

                def validate_direct_dispatch(point: Literal["scope", "transport"]) -> None:
                    if point == "transport":
                        attempt = AcquisitionWorldGrowthAttempt.model_validate(
                            bridge._read(paid.attempt_ref, _ATTEMPT_KIND)
                        )
                        if (
                            bridge._attempt_pointer_ref(attempt_pointer, require_selected=True)
                            != paid.attempt_ref
                            or attempt.selection != selected
                            or any(
                                ref != paid.attempt_ref and not self._artifact_store.verify(ref).ok
                                for _role, ref in paid.lineage_inputs()
                            )
                        ):
                            raise ValueError("native_reentry_producer_paid_input_changed")
                        bridge._verify_paid_native_attempt_current_source(closure, attempt)
                    if (
                        store.resolve_reentry_budget_window_safe(reentry_budget_scope) != window
                        or self._control_store.list_acquisition_action_heads_for_source(**subject)
                        != heads
                        or self._control_store.current_native_acquisition_custody_recovery()
                        != recovery
                    ):
                        raise ValueError("native_reentry_producer_action_changed")
                    fresh = self._control_store.current_execution_job_admission()
                    live = self._control_store.current_execution_job_record()
                    if (
                        fresh.job.job_id != admission.job.job_id
                        or fresh.job.lease_owner != admission.job.lease_owner
                        or fresh.attempt != admission.attempt
                        or fresh.scope != admission.scope
                        or live.job_id != admission.job.job_id
                        or live.lease_owner != admission.job.lease_owner
                        or live.attempt != admission.attempt
                    ):
                        raise ValueError("native_reentry_producer_action_changed")

                direct_dispatch = validate_direct_dispatch
        with (
            store.producer_run_binding_scope(binding, control_job_attempt=source_job.attempt),
            gateway_cache_reuse_scope(
                authorizer=None,
                principal=None,
                context=None,
                cache=None,
                run_id=binding.run_id,
                settlement_store=store,
                reuse_guard=bounded_operation,
                validate_admission=validate_current_admission,
                intent_observer=observe_intent,
                validate_direct_dispatch=direct_dispatch,
            ),
            draft_scope,
        ):
            yield

    def build_candidate_experiment_source_budget_observer(
        self,
        *,
        origin: VerifiedCandidateExperimentOrigin,
        budget_state: BudgetState,
        reentry_budget_scope: BudgetLedgerReentryBudgetScope,
    ) -> ProducerBudgetObserver:
        """Bind the completed NL ledger to the current candidate phase and lease."""
        from polisyos.runtime.http.services.acquisition_action_service import (
            AcquisitionActionService,
        )
        from polisyos.runtime.http.services.acquisition_surface_execution import (
            WorldBankWDIAcquisitionExecutionPort,
        )
        from polisyos.runtime.quality.acquisition_route_loop import (
            VerifiedCandidateExperimentOrigin,
        )
        from polisyos.runtime.quality.candidate_acquisition_action import (
            _current_candidate_experiment_action,
        )
        from polisyos.scientist.orchestration.engine import (
            BudgetLedgerReentryBudgetScope,
        )

        if type(origin) is not VerifiedCandidateExperimentOrigin:
            raise TypeError("candidate_experiment_budget_origin_untyped")
        if type(reentry_budget_scope) is not BudgetLedgerReentryBudgetScope:
            raise TypeError("candidate_experiment_budget_scope_untyped")
        binding = self.verify_acquisition_source_budget_owner(closure=origin)
        if (
            reentry_budget_scope.run_binding != binding
            or reentry_budget_scope.source_payload_ref != origin.source_payload_ref
            or reentry_budget_scope.route_id != origin.route_id
        ):
            raise ValueError("candidate_experiment_budget_window_binding_mismatch")
        handler = getattr(self, "_acquisition_job_handler", None)
        action_service = getattr(handler, "__self__", None)
        port = getattr(action_service, "_production_execution_port", None)
        if (
            type(action_service) is not AcquisitionActionService
            or action_service.control_service is not self
            or type(port) is not WorldBankWDIAcquisitionExecutionPort
            or action_service._execution_port is not port
        ):
            raise ValueError("candidate_experiment_budget_execution_owner_not_current")
        bridge = port._world_growth_bridge
        selection, phase, admission = _current_candidate_experiment_action(
            bridge, origin, reentry_budget_scope.action_phase_ref
        )
        if (
            reentry_budget_scope.action_job_id != phase.job_id
            or reentry_budget_scope.action_generation != phase.action_generation
            or reentry_budget_scope.route_id != phase.route_id
            or reentry_budget_scope.profile_selection_ref != selection.profile_selection_ref
            or admission.job.job_id != phase.job_id
            or admission.job.state != "running"
        ):
            raise ValueError("candidate_experiment_budget_action_binding_mismatch")
        settlement_store = self._llm_producer_settlement_store
        if type(settlement_store) is not BudgetMiddleware:
            raise ValueError("candidate_experiment_budget_settlement_not_established")
        observer = _build_control_nl_producer_budget_reconciler(
            settlement_store=settlement_store,
            producer_run_binding=binding,
            budget_state=budget_state,
            reentry_budget_scope=reentry_budget_scope,
        )
        ProducerBudgetObserver.require_bound_state(observer, budget_state)
        return observer

    def build_candidate_experiment_reentry_budget_observer(
        self,
        *,
        origin: VerifiedCandidateExperimentOrigin,
        candidate_action_ref: ArtifactRef,
        budget_state: BudgetState,
        reentry_budget_scope: BudgetLedgerReentryBudgetScope,
    ) -> ProducerBudgetObserver:
        """Bind the completed NL ledger to the selected pending action and live lease."""
        from polisyos.runtime.http.services.acquisition_action_service import (
            AcquisitionActionService,
        )
        from polisyos.runtime.http.services.acquisition_surface_execution import (
            WorldBankWDIAcquisitionExecutionPort,
        )
        from polisyos.runtime.quality.acquisition_route_loop import (
            VerifiedCandidateExperimentOrigin,
        )
        from polisyos.runtime.quality.candidate_acquisition_action import (
            _current_candidate_experiment_reentry_action,
        )
        from polisyos.scientist.orchestration.engine import (
            BudgetLedgerReentryBudgetScope,
        )

        if (
            type(origin) is not VerifiedCandidateExperimentOrigin
            or not isinstance(candidate_action_ref, ArtifactRef)
            or candidate_action_ref.kind != "runtime_quality.acquisition_candidate_action_receipt"
            or candidate_action_ref.manifest_profile_sha256 is None
            or type(reentry_budget_scope) is not BudgetLedgerReentryBudgetScope
        ):
            raise TypeError("candidate_experiment_reentry_budget_identity_untyped")
        binding = self.verify_acquisition_source_budget_owner(closure=origin)
        if (
            reentry_budget_scope.run_binding != binding
            or reentry_budget_scope.source_payload_ref != origin.source_payload_ref
            or reentry_budget_scope.route_id != origin.route_id
        ):
            raise ValueError("candidate_experiment_reentry_budget_scope_mismatch")
        handler = getattr(self, "_acquisition_job_handler", None)
        action_service = getattr(handler, "__self__", None)
        port = getattr(action_service, "_production_execution_port", None)
        if (
            type(action_service) is not AcquisitionActionService
            or action_service.control_service is not self
            or type(port) is not WorldBankWDIAcquisitionExecutionPort
            or action_service._execution_port is not port
        ):
            raise ValueError("candidate_experiment_reentry_execution_owner_not_current")
        current_head = self._control_store.get_acquisition_action_head(
            tenant_id=origin.tenant_id,
            cell_id=origin.cell_id,
            run_id=origin.run_id,
            source_job_id=origin.source_job_id,
            route_id=origin.route_id,
            action_generation=reentry_budget_scope.action_generation,
        )
        if current_head is None or current_head.receipt_phase != "candidate_input_reentry_pending":
            raise ValueError("candidate_experiment_reentry_pending_head_not_current")
        selection, phase, admission, action_receipt = _current_candidate_experiment_reentry_action(
            port._world_growth_bridge,
            origin,
            current_head.receipt_ref,
            candidate_action_ref=candidate_action_ref,
        )
        return self._finish_candidate_experiment_reentry_budget_observer(
            origin=origin,
            budget_state=budget_state,
            reentry_budget_scope=reentry_budget_scope,
            binding=binding,
            selection=selection,
            phase=phase,
            admission=admission,
            action_receipt=action_receipt,
        )

    def _build_candidate_experiment_reentry_budget_observer_from_context(
        self,
        *,
        origin: VerifiedCandidateExperimentOrigin,
        world_growth_bridge: AcquisitionWorldGrowthBridge,
        candidate_action_ref: ArtifactRef,
        budget_state: BudgetState,
        reentry_budget_scope: BudgetLedgerReentryBudgetScope,
        pending_phase_ref: str,
        context: _VerifiedCurrentCandidateExperimentReentryAction,
    ) -> ProducerBudgetObserver:
        """Reuse one verified action context after rereading all live owner fences."""
        from polisyos.runtime.http.services.acquisition_action_service import (
            AcquisitionActionService,
        )
        from polisyos.runtime.http.services.acquisition_surface_execution import (
            WorldBankWDIAcquisitionExecutionPort,
        )
        from polisyos.runtime.quality.acquisition_route_loop import (
            VerifiedCandidateExperimentOrigin,
        )
        from polisyos.runtime.quality.acquisition_world_growth import (
            AcquisitionCandidateSourceRoute,
            AcquisitionWorldGrowthBridge,
        )
        from polisyos.runtime.quality.candidate_acquisition_action import (
            CandidateAcquisitionActionReceipt,
            _VerifiedCurrentCandidateExperimentReentryAction,
        )
        from polisyos.scientist.orchestration.engine import (
            BudgetLedgerProducerRunBinding,
            BudgetLedgerReentryBudgetScope,
            BudgetLedgerReentryBudgetWindow,
        )

        if (
            type(origin) is not VerifiedCandidateExperimentOrigin
            or type(world_growth_bridge) is not AcquisitionWorldGrowthBridge
            or type(context) is not _VerifiedCurrentCandidateExperimentReentryAction
            or type(context.selection) is not AcquisitionCandidateSourceRoute
            or type(context.phase) is not AcquisitionCandidateExperimentPhaseReceipt
            or type(context.admission) is not ControlJobExecutionAdmission
            or type(context.action) is not CandidateAcquisitionActionReceipt
            or type(context.head) is not AcquisitionActionHeadRecord
            or type(context.budget_window) is not BudgetLedgerReentryBudgetWindow
            or context.selection.tenant_id != origin.tenant_id
            or context.selection.cell_id != origin.cell_id
            or context.selection.run_id != origin.run_id
            or context.selection.route_id != origin.route_id
            or context.phase.tenant_id != origin.tenant_id
            or context.phase.cell_id != origin.cell_id
            or context.phase.run_id != origin.run_id
            or context.phase.source_job_id != origin.source_job_id
            or context.phase.route_id != origin.route_id
            or context.phase.candidate_receipt_ref != candidate_action_ref
            or context.action.selection != context.selection
            or not isinstance(candidate_action_ref, ArtifactRef)
            or candidate_action_ref.kind != "runtime_quality.acquisition_candidate_action_receipt"
            or candidate_action_ref.manifest_profile_sha256 is None
            or type(reentry_budget_scope) is not BudgetLedgerReentryBudgetScope
            or not isinstance(pending_phase_ref, str)
            or not pending_phase_ref
        ):
            raise TypeError("candidate_experiment_reentry_action_context_untyped")
        binding = self.verify_acquisition_source_budget_owner(closure=origin)
        if type(binding) is not BudgetLedgerProducerRunBinding or (
            reentry_budget_scope.run_binding != binding
            or reentry_budget_scope.source_payload_ref != origin.source_payload_ref
            or reentry_budget_scope.route_id != origin.route_id
        ):
            raise ValueError("candidate_experiment_reentry_budget_scope_mismatch")
        handler = getattr(self, "_acquisition_job_handler", None)
        action_service = getattr(handler, "__self__", None)
        port = getattr(action_service, "_production_execution_port", None)
        if (
            type(action_service) is not AcquisitionActionService
            or action_service.control_service is not self
            or type(port) is not WorldBankWDIAcquisitionExecutionPort
            or action_service._execution_port is not port
            or port._world_growth_bridge is not world_growth_bridge
        ):
            raise ValueError("candidate_experiment_reentry_execution_owner_not_current")
        live_admission = self._control_store.current_execution_job_admission()
        current_head = self._control_store.get_acquisition_action_head(
            tenant_id=origin.tenant_id,
            cell_id=origin.cell_id,
            run_id=origin.run_id,
            source_job_id=origin.source_job_id,
            route_id=origin.route_id,
            action_generation=reentry_budget_scope.action_generation,
        )
        if (
            type(live_admission) is not ControlJobExecutionAdmission
            or not context.admission.same_execution_identity(live_admission)
            or live_admission.job.kind != "acquisition"
            or live_admission.job.state != "running"
            or live_admission.job.run_id != origin.run_id
            or live_admission.scope.status != "established"
            or live_admission.scope.actor_authenticated is not True
            or live_admission.scope.tenant_id != origin.tenant_id
            or live_admission.scope.cell_id != origin.cell_id
            or current_head is None
            or type(current_head) is not AcquisitionActionHeadRecord
            or current_head != context.head
            or current_head.tenant_id != origin.tenant_id
            or current_head.cell_id != origin.cell_id
            or current_head.run_id != origin.run_id
            or current_head.source_job_id != origin.source_job_id
            or current_head.receipt_ref != pending_phase_ref
            or current_head.receipt_phase != "candidate_input_reentry_pending"
            or current_head.job_id != reentry_budget_scope.action_job_id
            or current_head.action_generation != reentry_budget_scope.action_generation
            or current_head.route_id != reentry_budget_scope.route_id
        ):
            raise ValueError("candidate_experiment_reentry_live_owner_not_current")
        settlement_store = self._llm_producer_settlement_store
        if type(settlement_store) is not BudgetMiddleware:
            raise ValueError("candidate_experiment_reentry_budget_settlement_not_established")
        if settlement_store.resolve_reentry_budget_window_safe(reentry_budget_scope) != (
            context.budget_window
        ):
            raise ValueError("candidate_experiment_reentry_budget_window_not_current")
        return self._finish_candidate_experiment_reentry_budget_observer(
            origin=origin,
            budget_state=budget_state,
            reentry_budget_scope=reentry_budget_scope,
            binding=binding,
            selection=context.selection,
            phase=context.phase,
            admission=context.admission,
            action_receipt=context.action,
        )

    def _finish_candidate_experiment_reentry_budget_observer(
        self,
        *,
        origin: VerifiedCandidateExperimentOrigin,
        budget_state: BudgetState,
        reentry_budget_scope: BudgetLedgerReentryBudgetScope,
        binding: BudgetLedgerProducerRunBinding,
        selection: AcquisitionCandidateSourceRoute,
        phase: AcquisitionCandidateExperimentPhaseReceipt,
        admission: ControlJobExecutionAdmission,
        action_receipt: CandidateAcquisitionActionReceipt,
    ) -> ProducerBudgetObserver:
        """Validate one action basis and construct its pending ledger observer."""
        if (
            phase.receipt_phase != "candidate_input_reentry_pending"
            or action_receipt.action_phase_ref != reentry_budget_scope.action_phase_ref
            or action_receipt.action_job_id != phase.job_id
            or action_receipt.action_generation != phase.action_generation
            or action_receipt.route_id != phase.route_id
            or reentry_budget_scope.action_job_id != phase.job_id
            or reentry_budget_scope.action_generation != phase.action_generation
            or reentry_budget_scope.route_id != phase.route_id
            or reentry_budget_scope.profile_selection_ref != selection.profile_selection_ref
            or admission.job.job_id != phase.job_id
            or admission.job.state != "running"
        ):
            raise ValueError("candidate_experiment_reentry_budget_action_mismatch")
        settlement_store = self._llm_producer_settlement_store
        if type(settlement_store) is not BudgetMiddleware:
            raise ValueError("candidate_experiment_reentry_budget_settlement_not_established")
        observer = _build_control_nl_producer_budget_reconciler(
            settlement_store=settlement_store,
            producer_run_binding=binding,
            budget_state=budget_state,
            reentry_budget_scope=reentry_budget_scope,
        )
        ProducerBudgetObserver.require_bound_state(observer, budget_state)
        return observer

    def submit_normative_evidence(
        self,
        *,
        run_id: str,
        submission: NormativeEvidenceSubmissionRequest,
        request_id: str | None = None,
    ) -> NormativeEvidenceSubmissionResponse:
        """Admit post-source evidence for the exact owned job and atomically attach its head."""
        from polisyos.runtime.http.services.control.generation_cycle import (
            NORMATIVE_GENERATION_HEAD_KIND,
            NORMATIVE_GENERATION_HEAD_SCHEMA,
            NormativeEvidenceHeadStrangleReceipt,
            NormativeEvidenceSubmissionResponse,
            NormativeGenerationHead,
            NormativeRunEvidenceRefs,
        )

        record = self._control_store.get_job(submission.job_id)
        if record is None or record.run_id != run_id:
            raise ValueError("normative_evidence_job_run_mismatch")
        if record.kind != "natural_language_run" or record.state != "completed":
            raise ValueError("normative_evidence_job_not_completed")
        compiled_artifact_ref, original_artifact_ref = self._normative_owned_job_source(record)
        compiled_ref = str(compiled_artifact_ref.artifact_id)
        original_ref = str(original_artifact_ref.artifact_id)
        now = datetime.now(UTC)
        evidence = submission.evidence
        if compiled_ref != record.progress.get("compiled_recursive_generation_cycle_ref"):
            evidence = NormativeRunEvidenceRefs(
                input_limitation="p20_normative_sidecar_replay_failed"
            )
        disposition = self.resolve_generation_value_choices(
            compiled_run_ref=compiled_ref,
            evidence=evidence,
            evaluated_at=now,
            compiled_artifact_ref=compiled_artifact_ref,
        )
        if disposition.disposition_ref is None:
            raise RuntimeError("normative_evidence_disposition_not_persisted")
        status: Literal["admitted", "refused", "conflict"] = "refused"
        if disposition.authorization_status == "authorized":
            head = NormativeGenerationHead(
                job_id=record.job_id,
                run_id=run_id,
                compiled_run_ref=compiled_ref,
                previous_head_ref=submission.expected_prior_head_ref,
                disposition_ref=disposition.disposition_ref,
                evidence=submission.evidence,
                evaluated_at=now,
                strangle_receipt=NormativeEvidenceHeadStrangleReceipt(
                    original_disposition_ref=original_ref,
                    current_disposition_ref=disposition.disposition_ref,
                ),
            )
            persisted_head = self._artifact_store.put_json(
                head.model_dump(mode="json"),
                ArtifactWriteOptions(
                    kind=NORMATIVE_GENERATION_HEAD_KIND,
                    media_type="application/json",
                    schema=SchemaInfo(
                        name=NORMATIVE_GENERATION_HEAD_KIND,
                        version=NORMATIVE_GENERATION_HEAD_SCHEMA,
                    ),
                ),
            )
            head_ref = str(persisted_head.artifact_id)
            status = (
                "admitted"
                if self._control_store.append_normative_evidence_head(
                    job_id=record.job_id,
                    run_id=run_id,
                    compiled_run_ref=compiled_ref,
                    expected_prior_head_ref=submission.expected_prior_head_ref,
                    head_ref=head_ref,
                )
                else "conflict"
            )
        if status != "admitted":
            self._control_store.append_event(
                job_id=record.job_id,
                event_type="normative_evidence_" + status,
                payload={
                    "job_id": record.job_id,
                    "run_id": run_id,
                    "compiled_run_ref": compiled_ref,
                    "expected_prior_head_ref": submission.expected_prior_head_ref,
                    "attempted_disposition_ref": disposition.disposition_ref,
                    "evidence": submission.evidence.model_dump(mode="json"),
                    "evaluated_at": now.isoformat(),
                },
            )
        current = self._current_normative_job_record(record)
        return NormativeEvidenceSubmissionResponse(
            status=status,
            head_ref=current.progress.get("normative_head_ref"),
            attempted_disposition_ref=disposition.disposition_ref,
            job=current.to_response(request_id=request_id),
        )

    def _current_normative_generation_projection(
        self,
        *,
        disposition_ref: str | None,
        compiled_run_ref: str | None,
        disposition_artifact_ref: ArtifactRef | None = None,
        compiled_artifact_ref: ArtifactRef | None = None,
        evaluated_at: datetime,
        refusal_reason: str | None = None,
    ) -> dict[str, object]:
        from polisyos.runtime.http.services.control.generation_cycle import (
            NormativeRunEvidenceRefs,
            normative_owner_for_runtime_store,
            project_normative_run_disposition,
        )

        try:
            if refusal_reason is not None:
                raise P20NormativeChoiceError(refusal_reason)
            if disposition_ref is None or compiled_run_ref is None:
                raise P20NormativeChoiceError("p20_normative_generation_disposition_missing")
            owner = normative_owner_for_runtime_store(
                self._artifact_store,
                self._normative_authority_trust,
                signature_verifier=self._promotion_runtime.signature_verifier,
                repo_root=self._repo_root,
            )
            return project_normative_run_disposition(
                store=self._artifact_store,
                owner=owner,
                disposition_ref=disposition_ref,
                compiled_run_ref=compiled_run_ref,
                evaluated_at=evaluated_at,
                disposition_artifact_ref=disposition_artifact_ref,
                compiled_artifact_ref=compiled_artifact_ref,
            ).model_dump(mode="json")
        except (ValueError, TypeError, OSError, KeyError) as exc:
            reason = (
                str(exc)
                if isinstance(exc, P20NormativeChoiceError)
                else "p20_normative_current_replay_unavailable"
            )
            if compiled_run_ref is not None:
                try:
                    refusal = self.resolve_generation_value_choices(
                        compiled_run_ref=compiled_run_ref,
                        evidence=NormativeRunEvidenceRefs(
                            input_limitation=(
                                "p20_normative_generation_disposition_missing"
                                if disposition_ref is None and refusal_reason is None
                                else "p20_normative_sidecar_replay_failed"
                            )
                        ),
                        evaluated_at=evaluated_at,
                        compiled_artifact_ref=compiled_artifact_ref,
                    )
                    return {
                        **refusal.model_dump(mode="json"),
                        "refusal_disposition_ref": refusal.disposition_ref,
                        "reason_codes": [reason],
                    }
                except ValueError, TypeError, OSError, KeyError:
                    pass
            return {
                "authorization_status": "blocked",
                "ranked_recommendations": [],
                "reason_codes": [reason],
                "source_status": "not_established",
                "candidate_fronts": None,
            }

    @property
    def human_decision_sink(self) -> HumanDecisionAuthoritySink:
        """Expose only the custodied human-decision persistence boundary."""

        return self._human_decision_sink

    @property
    def acquisition_route_sink(self) -> AcquisitionRouteLoopAuthoritySink:
        """Expose the sole durable acquisition action-head authority."""

        return self._acquisition_route_sink

    def bind_acquisition_job_handler(
        self,
        handler: Callable[
            [ControlJobRecord, dict[str, Any], ControlJobExecutionScope],
            dict[str, Any],
        ],
    ) -> None:
        """Bind one container-composed acquisition worker bridge."""

        if not callable(handler):
            raise TypeError("acquisition job handler must be callable")
        if self._acquisition_job_handler is not None:
            raise RuntimeError("acquisition job handler is already bound")
        self._acquisition_job_handler = handler

    def bind_native_derivation_route_configuration(
        self, configuration: AcquisitionWorldGrowthConfig
    ) -> None:
        """Adopt deployment quote/profile selections without issuing an action grant.

        The native bridge and this service already share the actual CAS, action
        sink and control-store owner. Replacing the deployment selection affects
        new route admission; historical receipt/profile bytes remain unchanged.
        """
        from polisyos.runtime.quality.acquisition_world_growth import (
            AcquisitionWorldGrowthConfig,
        )

        if type(configuration) is not AcquisitionWorldGrowthConfig:
            raise TypeError("native_derivation_route_configuration_untyped")
        generic_owner = self._generic_cycle_simulation_admission_owner
        if generic_owner is not None:
            generic_owner.bind_native_world_action_owner(self)
        self._native_derivation_route_configuration = configuration

    def native_derivation_planning_selections(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        profile_selection_ref: str,
    ) -> tuple[NativeDerivationPlanningSelection, ...]:
        """Read adopted candidate registrations for the current configured profile."""
        configuration = getattr(self, "_native_derivation_route_configuration", None)
        if configuration is None:
            return ()
        return tuple(
            row
            for row in configuration.native_derivation_planning_selections
            if (row.tenant_id, row.cell_id, row.profile_selection_ref)
            == (tenant_id, cell_id, profile_selection_ref)
        )

    def native_derivation_paid_action_attempt(
        self, *, closure: VerifiedAcquisitionRouteClosure, action_job_id: str
    ) -> ArtifactRef | None:
        """Ask the actual installed native owner for already-spent exact evidence."""
        port = self._native_world_bank_execution_owner()
        if port is None:
            return None
        return port.read_paid_native_action_attempt(closure, action_job_id=action_job_id)

    def native_derivation_prior_paid_input_admission(
        self,
        *,
        closure: VerifiedAcquisitionRouteClosure,
        selected_history: _NativeRouteHistoryRead | None = None,
    ) -> NativePaidInputAdmissionSelection | None:
        """Select historical paid facts only through the actual installed owner."""
        port = self._native_world_bank_execution_owner()
        if port is None:
            if selected_history is not None:
                raise ValueError("native_paid_input_admission_history_owner_missing")
            return None
        return port.select_prior_paid_native_input_admission(
            closure, selected_history=selected_history
        )

    def _native_world_bank_execution_owner(self) -> WorldBankWDIAcquisitionExecutionPort | None:
        from polisyos.runtime.http.services.acquisition_action_service import (
            AcquisitionActionService,
        )
        from polisyos.runtime.http.services.acquisition_surface_execution import (
            WorldBankWDIAcquisitionExecutionPort,
        )

        owner = getattr(self._acquisition_job_handler, "__self__", None)
        if type(owner) is not AcquisitionActionService or owner.control_service is not self:
            return None
        port = owner._production_execution_port
        if (
            type(port) is not WorldBankWDIAcquisitionExecutionPort
            or owner._execution_port is not port
        ):
            return None
        return port

    def _native_derivation_selected_planning_sources(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        source_job_id: str,
        configured_port_source_ref: ArtifactRef,
    ) -> tuple[tuple[NativeDerivationPlanningSelection, N7DerivationBundle], ...]:
        """Project adopted role providers onto an actual selected source bundle.

        This does not discover an authority or make a source current. The
        current origin already replays the canonical Generic/source owner;
        this helper reopens its exact input/profile and declared role facts.
        """
        from polisyos.core.contracts import (
            RegisteredDerivedInputProfileRef,
            load_registered_derived_input_profile,
        )
        from polisyos.data_forge import read_api
        from polisyos.runtime.quality.acquisition_planner import (
            _n7_load_configured_candidate_port_source,
            load_n7_derivation_bundle,
        )
        from polisyos.runtime.quality.generic_simulation_admission import (
            GenericCycleSimulationN5InputV1,
        )

        source = _n7_load_configured_candidate_port_source(
            self._artifact_store, configured_port_source_ref
        )
        if (source.tenant_id, source.cell_id, source.run_id, source.source_job_id) != (
            tenant_id,
            cell_id,
            run_id,
            source_job_id,
        ):
            raise ValueError("native_derivation_planning_source_scope_mismatch")
        if (
            source.schema_version != "policyos.runtime.n7_configured_candidate_port_source.v3"
            or source.derivation_bundle_ref is None
        ):
            return ()
        record = GenericCycleSimulationN5InputV1.model_validate(
            read_core_json_artifact(self._artifact_store, source.n5_input_ref).value
        )
        owner = self._generic_cycle_simulation_admission_owner
        if owner is None or owner.resolve_n5_input(source.n5_input_ref, expected=record) != record:
            raise ValueError("native_derivation_planning_profile_source_unverified")
        bundle = load_n7_derivation_bundle(self._artifact_store, source.derivation_bundle_ref)
        # Planning adoption must reopen the exact selected provenance retained
        # by the post-preflight producer, not rediscover an equivalent profile.
        if bundle.schema_version not in {
            "policyos.runtime.n7_derivation_bundle.v2",
            "policyos.runtime.n7_derivation_bundle.v3",
        }:
            return ()
        if artifacts.artifact_ref_identity_key(
            bundle.model_input_routing_report_ref
        ) != artifacts.artifact_ref_identity_key(source.model_input_routing_report_ref):
            raise ValueError("native_derivation_planning_routing_report_mismatch")
        selected = []
        for planning in self.native_derivation_planning_selections(
            tenant_id=tenant_id,
            cell_id=cell_id,
            profile_selection_ref=record.profile.profile_selection_ref,
        ):
            if artifacts.artifact_ref_identity_key(
                planning.registered_profile_ref
            ) != artifacts.artifact_ref_identity_key(bundle.registered_profile_ref):
                continue
            if bundle.schema_version == "policyos.runtime.n7_derivation_bundle.v3":
                from polisyos.runtime.quality.n7_native_derivation_resolver import (
                    validate_registered_n7_v3_planning_selection,
                )

                validate_registered_n7_v3_planning_selection(
                    self._artifact_store,
                    planning,
                    bundle,
                )
                selected.append((planning, bundle))
                continue

            roots = tuple(
                row for row in bundle.operation_nodes if row.node_id == bundle.root_node_id
            )
            if len(roots) != 1 or len(bundle.operation_nodes) != 1:
                return ()
            root = roots[0]
            profile = load_registered_derived_input_profile(
                self._artifact_store,
                RegisteredDerivedInputProfileRef.model_validate(
                    planning.registered_profile_ref.model_dump(mode="python")
                ),
            )

            def basis_keys(value: object) -> tuple[tuple[str, str, str, str | None], ...]:
                return tuple(
                    artifacts.artifact_ref_identity_key(getattr(value, name))
                    for name in (
                        "semantic_definition_ref",
                        "representation_ref",
                        "binding_profile_ref",
                    )
                )

            if (
                root.family_id != profile.family_id
                or root.method_version != profile.method_version
                or artifacts.artifact_ref_identity_key(root.operator_ref)
                != artifacts.artifact_ref_identity_key(profile.registry_ref)
                or basis_keys(bundle.target_basis) != basis_keys(profile.output)
            ):
                continue
            roles = {row.role: row.basis for row in profile.inputs}
            if set(roles) != {row.role for row in root.role_inputs} or any(
                basis_keys(row.source_basis) != basis_keys(roles[row.role])
                for row in root.role_inputs
            ):
                continue
            for row in planning.role_suppliers:
                declaration = read_api.catalog.load_acquisition_supplier_declaration(
                    self._artifact_store, row.source_declaration_ref
                )
                entry = declaration.entry
                if (
                    row.role not in roles
                    or row.provider.authority_entry_id != entry.entry_id
                    or row.provider.connector_id != declaration.connector_id
                    or entry.source_semantic_definition_ref is None
                    or entry.source_representation_ref is None
                    or artifacts.artifact_ref_identity_key(entry.source_semantic_definition_ref)
                    != artifacts.artifact_ref_identity_key(roles[row.role].semantic_definition_ref)
                    or artifacts.artifact_ref_identity_key(entry.source_representation_ref)
                    != artifacts.artifact_ref_identity_key(roles[row.role].representation_ref)
                ):
                    raise ValueError("native_derivation_planning_supplier_basis_mismatch")
            selected.append((planning, bundle))
        if len(selected) > 1:
            raise ValueError("native_derivation_planning_profile_ambiguous")
        return tuple(selected)

    def native_derivation_source_port_selections(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        source_job_id: str,
        configured_port_source_ref: ArtifactRef,
    ) -> tuple[NativeDerivationPortSelection, ...]:
        """Reuse selected planning profiles after the real bundle is persisted."""
        from polisyos.runtime.quality.acquisition_planner import (
            _n7_load_configured_candidate_port_source,
        )
        from polisyos.runtime.quality.acquisition_world_growth import NativeDerivationPortSelection

        selected = self._native_derivation_selected_planning_sources(
            tenant_id=tenant_id,
            cell_id=cell_id,
            run_id=run_id,
            source_job_id=source_job_id,
            configured_port_source_ref=configured_port_source_ref,
        )
        source = _n7_load_configured_candidate_port_source(
            self._artifact_store, configured_port_source_ref
        )
        return tuple(
            NativeDerivationPortSelection(
                derivation_bundle_ref=source.derivation_bundle_ref,
                registered_profile_ref=planning.registered_profile_ref,
                binding_id=planning.binding_id,
            )
            for planning, _bundle in selected
        )

    def native_derivation_leaf_provider_selections(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        source_job_id: str,
        configured_port_source_ref: ArtifactRef,
    ) -> tuple[NativeDerivationLeafProviderSelection, ...]:
        """Return explicit deployment routing inputs, never a source permission."""
        configuration = getattr(self, "_native_derivation_route_configuration", None)
        if configuration is None:
            return ()
        rows = tuple(
            row
            for row in configuration.native_derivation_routes
            if row.key == (tenant_id, cell_id, run_id, source_job_id)
        )
        if len(rows) > 1:
            raise ValueError("native_derivation_route_configuration_ambiguous")
        if rows and artifacts.artifact_ref_identity_key(
            rows[0].configured_port_source_ref
        ) != artifacts.artifact_ref_identity_key(configured_port_source_ref):
            raise ValueError("native_derivation_route_configuration_source_mismatch")
        configured_v3_bundle = None
        if rows and rows[0].supplier_selections:
            from polisyos.runtime.quality.acquisition_planner import (
                _n7_load_configured_candidate_port_source,
                load_n7_derivation_bundle,
            )

            configured_source = _n7_load_configured_candidate_port_source(
                self._artifact_store, configured_port_source_ref
            )
            if (
                configured_source.tenant_id,
                configured_source.cell_id,
                configured_source.run_id,
                configured_source.source_job_id,
            ) != (tenant_id, cell_id, run_id, source_job_id):
                raise ValueError("native_derivation_planning_source_scope_mismatch")
            if configured_source.derivation_bundle_ref is None:
                return ()
            configured_bundle = load_n7_derivation_bundle(
                self._artifact_store, configured_source.derivation_bundle_ref
            )
            if configured_bundle.schema_version == "policyos.runtime.n7_derivation_bundle.v2":
                if configured_source.schema_version not in {
                    "policyos.runtime.n7_configured_candidate_port_source.v2",
                    "policyos.runtime.n7_configured_candidate_port_source.v3",
                }:
                    return ()
                # Preserve the established V2 explicit selection path after
                # reopening its exact, manifest-bound source and bundle. V2
                # derivation bundles may use either historical N7 carrier.
                return rows[0].supplier_selections
            if (
                configured_source.schema_version
                != "policyos.runtime.n7_configured_candidate_port_source.v3"
                or configured_bundle.schema_version != "policyos.runtime.n7_derivation_bundle.v3"
            ):
                return ()
            configured_v3_bundle = configured_bundle
        selected = self._native_derivation_selected_planning_sources(
            tenant_id=tenant_id,
            cell_id=cell_id,
            run_id=run_id,
            source_job_id=source_job_id,
            configured_port_source_ref=configured_port_source_ref,
        )
        v3_selected = tuple(
            (planning, bundle)
            for planning, bundle in selected
            if bundle.schema_version == "policyos.runtime.n7_derivation_bundle.v3"
        )
        if configured_v3_bundle is not None and (
            len(v3_selected) != 1 or v3_selected[0][1] != configured_v3_bundle
        ):
            return ()
        if v3_selected:
            from polisyos.runtime.quality.n7_native_derivation_resolver import (
                validate_registered_n7_v3_planning_selection,
            )

            def _provider_identity(
                source_node_id: str,
                supplier_ref: ArtifactRef,
                authority_entry_id: str,
                connector_id: str,
            ) -> tuple[str, tuple[str, str, str, str | None], str, str]:
                return (
                    source_node_id,
                    artifacts.artifact_ref_identity_key(supplier_ref),
                    authority_entry_id,
                    connector_id,
                )

            eligible_providers = {}
            for planning, bundle in v3_selected:
                eligible_rows = validate_registered_n7_v3_planning_selection(
                    self._artifact_store,
                    planning,
                    bundle,
                )
                for row in eligible_rows:
                    key = (
                        row.provider.source_node_id,
                        artifacts.artifact_ref_identity_key(row.provider.supplier_ref),
                    )
                    previous = eligible_providers.setdefault(key, row.provider)
                    if _provider_identity(
                        previous.source_node_id,
                        previous.supplier_ref,
                        previous.authority_entry_id,
                        previous.connector_id,
                    ) != _provider_identity(
                        row.provider.source_node_id,
                        row.provider.supplier_ref,
                        row.provider.authority_entry_id,
                        row.provider.connector_id,
                    ):
                        raise ValueError("native_derivation_planning_provider_identity_mismatch")

            if rows and rows[0].supplier_selections:
                configured = rows[0].supplier_selections
                configured_keys = tuple(
                    (
                        provider.source_node_id,
                        artifacts.artifact_ref_identity_key(provider.supplier_ref),
                    )
                    for provider in configured
                )
                if len(configured_keys) != len(set(configured_keys)):
                    raise ValueError("native_derivation_provider_configuration_duplicate")
                for provider, key in zip(configured, configured_keys, strict=True):
                    eligible_provider = eligible_providers.get(key)
                    if eligible_provider is None or _provider_identity(
                        eligible_provider.source_node_id,
                        eligible_provider.supplier_ref,
                        eligible_provider.authority_entry_id,
                        eligible_provider.connector_id,
                    ) != _provider_identity(
                        provider.source_node_id,
                        provider.supplier_ref,
                        provider.authority_entry_id,
                        provider.connector_id,
                    ):
                        raise ValueError("native_derivation_provider_configuration_not_eligible")
                return configured
            return tuple(eligible_providers[key] for key in sorted(eligible_providers))

        if configured_v3_bundle is not None:
            return ()
        if rows and rows[0].supplier_selections:
            return rows[0].supplier_selections
        providers = {}
        for planning, bundle in selected:
            by_node = {node.node_id: node for node in bundle.source_nodes}
            if bundle.schema_version == "policyos.runtime.n7_derivation_bundle.v3":
                for row in planning.role_suppliers:
                    node_id = row.provider.source_node_id
                    node = by_node.get(node_id)
                    if node is None:
                        raise ValueError("native_derivation_planning_provider_node_mismatch")
                    alternatives = {
                        artifacts.artifact_ref_identity_key(item.supplier_ref)
                        for item in node.supplier_alternatives
                    }
                    key = artifacts.artifact_ref_identity_key(row.provider.supplier_ref)
                    if key not in alternatives:
                        raise ValueError("native_derivation_planning_provider_supplier_mismatch")
                    providers[(node_id, key)] = row.provider
                continue
            roots = tuple(
                node for node in bundle.operation_nodes if node.node_id == bundle.root_node_id
            )
            role_nodes = {row.role: row.input_node_id for row in roots[0].role_inputs}
            for row in planning.role_suppliers:
                node_id = role_nodes.get(row.role)
                node = by_node.get(node_id)
                if node is None or row.provider.source_node_id != node_id:
                    raise ValueError("native_derivation_planning_provider_node_mismatch")
                alternatives = {
                    artifacts.artifact_ref_identity_key(item.supplier_ref)
                    for item in node.supplier_alternatives
                }
                key = artifacts.artifact_ref_identity_key(row.provider.supplier_ref)
                if key not in alternatives:
                    raise ValueError("native_derivation_planning_provider_supplier_mismatch")
                providers[(node_id, key)] = row.provider
        return tuple(providers[key] for key in sorted(providers))

    def native_derivation_leaf_cost_profile_refs(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        source_job_id: str,
        configured_port_source_ref: ArtifactRef,
    ) -> tuple[ArtifactRef, ...]:
        """Return only actor/source-scoped deployment adoptions, never permissions."""
        configuration = getattr(self, "_native_derivation_route_configuration", None)
        if configuration is None:
            return ()
        matches = tuple(
            item
            for item in configuration.native_derivation_routes
            if item.key == (tenant_id, cell_id, run_id, source_job_id)
        )
        if len(matches) > 1:
            raise ValueError("native_derivation_source_configuration_ambiguous")
        if not matches or artifacts.artifact_ref_identity_key(
            matches[0].configured_port_source_ref
        ) != artifacts.artifact_ref_identity_key(configured_port_source_ref):
            return ()
        return matches[0].owner_declared_cost_profile_refs

    def recover_native_acquisition_custody_job(
        self,
        *,
        expected_job: ControlJobRecord,
        failed_attempt: int,
        head: AcquisitionActionHeadRecord,
        execution_scope: ControlJobExecutionScope,
        request_sha256: str,
        permission_sha256: str,
        resource_digest: str,
        settled_draft: NativeSettledDraftRecovery | None = None,
        approval_expires_at: int | None = None,
    ) -> ControlJobRecord:
        """Queue custody of an existing acquisition, retaining its original admission.

        The action owner has reopened the exact request, signed decision and
        selected Native phase. The store performs the atomic failed-attempt,
        route-head and creation-scope comparison; no payload is re-created.
        """
        return self._control_store.request_native_acquisition_custody_recovery(
            expected_job=expected_job,
            failed_attempt=failed_attempt,
            head=head,
            execution_scope=execution_scope,
            request_sha256=request_sha256,
            permission_sha256=permission_sha256,
            resource_digest=resource_digest,
            settled_draft=settled_draft,
            approval_expires_at=approval_expires_at,
        )

    def enqueue_acquisition_job(
        self,
        *,
        job_id: str,
        run_id: str,
        payload: dict[str, Any],
        request_id: str | None = None,
        principal: RuntimePrincipal | None = None,
        prepared_acquisition_action_head: _PreparedAcquisitionActionHeadPublication | None = None,
        native_step_up_expires_at: int | None = None,
    ) -> ControlJobRecord:
        """Persist one deterministic acquisition payload and queue it for the generic worker."""
        from polisyos.runtime.quality.agent_action_authority import MODEL_INPUT_USE_ACTION_KIND

        request_value = payload.get("request")
        if (
            payload.get("action_kind") == MODEL_INPUT_USE_ACTION_KIND
            and type(request_value) is dict
            and "native_use" in request_value
        ):
            _require_native_model_input_use_step_up_fresh(native_step_up_expires_at)
        elif native_step_up_expires_at is not None:
            raise ValueError("native_model_input_use_admission_scope_mismatch")
        existing = self._control_store.get_job(job_id)
        if existing is not None:
            if existing.kind != "acquisition" or existing.run_id != run_id:
                raise RuntimeError("acquisition_job_identity_conflict")
            if prepared_acquisition_action_head is not None:
                if (
                    type(prepared_acquisition_action_head)
                    is not _PreparedAcquisitionActionHeadPublication
                    or prepared_acquisition_action_head.job_id != job_id
                    or prepared_acquisition_action_head.run_id != run_id
                    or existing.payload_ref is None
                    or existing.state not in {"pending", "running"}
                    or (
                        prepared_acquisition_action_head.payload_ref is not None
                        and existing.payload_ref != prepared_acquisition_action_head.payload_ref
                    )
                ):
                    raise RuntimeError("candidate_experiment_job_retry_identity_conflict")
                self._control_store._reconcile_control_job_creation_envelope(existing)
                stored_payload = read_core_json_artifact(
                    self._artifact_store, existing.payload_ref
                ).value
                expected_request = prepared_acquisition_action_head.request_json
                if (
                    not isinstance(stored_payload, dict)
                    or stored_payload.get("action_kind")
                    != prepared_acquisition_action_head.action_kind
                    or stored_payload.get("tenant_id") != prepared_acquisition_action_head.tenant_id
                    or stored_payload.get("cell_id") != prepared_acquisition_action_head.cell_id
                    or stored_payload.get("run_id") != prepared_acquisition_action_head.run_id
                    or stored_payload.get("route_id") != prepared_acquisition_action_head.route_id
                    or stored_payload.get("decision_ref")
                    != prepared_acquisition_action_head.decision_ref
                    or json.dumps(
                        stored_payload.get("request"), sort_keys=True, separators=(",", ":")
                    )
                    != expected_request
                ):
                    raise RuntimeError("candidate_experiment_job_retry_payload_conflict")
                try:
                    self.acquisition_route_sink.verify_prepared_experiment_requested_phase(
                        prepared_acquisition_action_head
                    )
                except (OSError, RuntimeError, TypeError, ValueError) as exc:
                    raise RuntimeError("candidate_experiment_job_retry_head_conflict") from exc
            return existing
        policy = self._resolve_execution_policy(
            requested_profile=None,
            policy_flags=PolicyFlags(),
            principal=principal,
        )
        return self._enqueue_job(
            job_id=job_id,
            job_kind="acquisition",
            run_id=run_id,
            pipeline_id=None,
            payload=payload,
            policy=policy,
            request_id=request_id,
            prepared_acquisition_action_head=prepared_acquisition_action_head,
            native_step_up_expires_at=native_step_up_expires_at,
        )

    @property
    def execution_policy_resolver(self) -> RuntimeExecutionPolicyResolver:
        """Expose the policy owner needed by container-only capability composition."""
        return self._policy_resolver

    def bind_capability_discovery_service(self, service: CapabilityDiscoveryService) -> None:
        """Bind the sole container-composed discovery owner once."""
        if self._capability_discovery_service is not None:
            raise RuntimeError("capability discovery service is already bound")
        for provider in self._registry_providers.capability_discovery_providers:
            bind_artifact_store = getattr(provider, "bind_artifact_store", None)
            if callable(bind_artifact_store):
                bind_artifact_store(self._artifact_store)
        self._capability_discovery_service = service

    def close(self) -> None:
        """Release control-plane resources once the embedded worker has drained."""
        if self._worker is not None and not self._worker.stop():
            raise RuntimeDependencyTimeoutError(
                "embedded_control_worker",
                detail="Embedded control worker is still draining",
            )
        retrieval_catalog_close = cast(
            "Callable[[], None] | None", getattr(self._retrieval_catalog, "close", None)
        )
        if callable(retrieval_catalog_close):
            retrieval_catalog_close()
        control_store_close = cast(
            "Callable[[], None] | None", getattr(self._control_store, "close", None)
        )
        artifact_store_close = cast(
            "Callable[[], None] | None", getattr(self._artifact_store, "close", None)
        )
        if self._owns_control_store and callable(control_store_close):
            control_store_close()
        if self._owns_artifact_store and callable(artifact_store_close):
            artifact_store_close()

    def _resolve_control_sqlite_path(self) -> Path:
        path = Path(self._policy_resolver.sqlite_path)
        if path.is_absolute():
            return path
        return self._cas_root.parent / path

    def _build_retrieval_providers(self) -> RetrievalProviders:
        from polisyos.fabric.retrieval import RetrievalProviders

        return RetrievalProviders(
            registry=cast("ConnectorRegistry", self._registry_providers.connectors),
            profiles=cast("SourceProfileRegistry", self._registry_providers.source_profiles),
            tracer=self._tracer,
            metrics=self._metrics,
        )

    def _resolve_execution_policy(
        self,
        *,
        requested_profile: ExecutionProfile | None,
        policy_flags: PolicyFlags,
        principal: RuntimePrincipal | None,
    ) -> ResolvedExecutionPolicy:
        try:
            policy = self._policy_resolver.resolve(
                requested_profile=requested_profile,
                policy_flags=policy_flags,
                principal=principal,
            )
            self._validate_policy_runtime_compatibility(policy)
            return policy
        except ExecutionProfileError as exc:
            raise unprocessable_entity(str(exc), code=exc.code) from exc
        except PolicyFlagForbiddenError as exc:
            raise forbidden(str(exc), code=exc.code) from exc

    def _validate_policy_runtime_compatibility(
        self,
        policy: ResolvedExecutionPolicy,
    ) -> None:
        if policy.external_worker_required and self._policy_resolver.worker_backend != "external":
            raise ExecutionProfileError(
                "durable_worker_required",
                (
                    f"Execution profile {policy.effective_profile!r} requires "
                    "POLISYOS_CONTROL_WORKER_BACKEND=external."
                ),
            )
        if policy.postgres_required and self._policy_resolver.state_store_backend != "postgres":
            raise ExecutionProfileError(
                "durable_state_store_required",
                (
                    f"Execution profile {policy.effective_profile!r} requires a "
                    "PostgreSQL-backed control-plane state store."
                ),
            )
        if policy.postgres_required and not self._policy_resolver.postgres_dsn:
            raise ExecutionProfileError(
                "durable_state_store_required",
                (
                    f"Execution profile {policy.effective_profile!r} requires "
                    "POLISYOS_CONTROL_POSTGRES_DSN."
                ),
            )

    def _put_json_artifact(
        self,
        payload: object,
        *,
        kind: str,
        schema_name: str,
        schema_version: str = "1.0",
    ) -> str:
        return str(
            self._put_json_artifact_ref(
                payload,
                kind=kind,
                schema_name=schema_name,
                schema_version=schema_version,
            ).artifact_id
        )

    def _put_json_artifact_ref(
        self,
        payload: object,
        *,
        kind: str,
        schema_name: str,
        schema_version: str = "1.0",
        tenant_context: ArtifactTenantContextInfo | None = None,
        governance: ArtifactGovernanceInfo | None = None,
        inputs: list[ArtifactRef] | None = None,
        input_roles: tuple[str, ...] | None = None,
    ) -> ArtifactRef:
        """Persist JSON and retain the exact store-selected manifest view."""
        if inputs:
            if input_roles is None or len(input_roles) != len(inputs):
                raise ValueError("runtime_artifact_input_roles_mismatch")
            manifest_inputs = [
                input_ref_from_artifact_ref(reference, role=role)
                for reference, role in zip(inputs, input_roles, strict=True)
            ]
        else:
            if input_roles not in (None, ()):
                raise ValueError("runtime_artifact_input_roles_mismatch")
            manifest_inputs = None
        artifact_ref = self._artifact_store.put_json(
            payload,
            ArtifactWriteOptions(
                kind=kind,
                media_type="application/json",
                schema=SchemaInfo(name=schema_name, version=schema_version),
                inputs=manifest_inputs,
                governance=governance,
                tenant_context=tenant_context,
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
        if tenant_context is not None:
            record_owner = getattr(self._artifact_store, "record_artifact_owner", None)
            if not callable(record_owner):
                raise RuntimeError("tenant_scoped_artifact_owner_record_unavailable")
            record_owner(
                artifact_ref.artifact_id,
                tenant_id=tenant_context.tenant_id,
                cell_id=tenant_context.cell_id,
                writer="runtime.control.run_lifecycle",
            )
        return artifact_ref

    def _persist_job_payload(
        self,
        *,
        job_kind: str,
        payload: dict[str, Any],
    ) -> str:
        schema_version = (
            "1.1"
            if job_kind == "natural_language_run" and "target_world_scope_profile_id" in payload
            else "1.0"
        )
        return self._put_json_artifact(
            payload,
            kind=f"runtime.control_job_payload.{job_kind}",
            schema_name="polisyos.runtime.ControlJobPayload",
            schema_version=schema_version,
        )

    def _build_job_telemetry(self, *, request_id: str | None) -> dict[str, Any] | None:
        telemetry: dict[str, Any] = {}
        if request_id:
            telemetry["request_id"] = request_id
        telemetry["runtime_trace"] = {
            "trace_id": f"trace_{uuid.uuid4().hex}",
            "span_id": f"span_{uuid.uuid4().hex[:16]}",
            "parent_span_id": None,
        }
        carrier: dict[str, str] = {}
        inject_context = getattr(self._tracer, "inject_context", None)
        if callable(inject_context):
            inject_context(carrier)
        if carrier:
            telemetry["trace_context"] = carrier
        return telemetry or None

    def _enrich_job_payload(
        self,
        payload: dict[str, Any],
        *,
        request_id: str | None,
    ) -> dict[str, Any]:
        enriched_payload = dict(payload)
        telemetry = self._build_job_telemetry(request_id=request_id)
        if telemetry is not None:
            enriched_payload["_telemetry"] = telemetry
        return enriched_payload

    @staticmethod
    def _job_payload_without_telemetry(payload: dict[str, Any]) -> dict[str, Any]:
        """Separate the canonical diagnostic envelope from a strict action payload.

        Diagnostic fields cannot add action parameters or authority. Reject
        malformed or unrecognized telemetry instead of accepting arbitrary
        underscore-prefixed payload fields.
        """
        if "_telemetry" not in payload:
            return dict(payload)
        telemetry = payload["_telemetry"]
        if not isinstance(telemetry, dict) or set(telemetry) - {
            "request_id",
            "runtime_trace",
            "trace_context",
        }:
            raise ValueError("control_job_telemetry_invalid")
        if "request_id" in telemetry and not isinstance(telemetry["request_id"], str):
            raise ValueError("control_job_telemetry_invalid")
        if "runtime_trace" in telemetry:
            trace = telemetry["runtime_trace"]
            if (
                not isinstance(trace, dict)
                or set(trace) != {"trace_id", "span_id", "parent_span_id"}
                or not isinstance(trace["trace_id"], str)
                or not trace["trace_id"]
                or not isinstance(trace["span_id"], str)
                or not trace["span_id"]
                or (
                    trace["parent_span_id"] is not None
                    and not isinstance(trace["parent_span_id"], str)
                )
            ):
                raise ValueError("control_job_telemetry_invalid")
        if "trace_context" in telemetry:
            carrier = telemetry["trace_context"]
            if not isinstance(carrier, dict) or any(
                not isinstance(key, str) or not isinstance(value, str)
                for key, value in carrier.items()
            ):
                raise ValueError("control_job_telemetry_invalid")
        return {key: value for key, value in payload.items() if key != "_telemetry"}

    def _job_trace_context(
        self,
        *,
        job_id: str,
        payload: Mapping[str, Any] | None = None,
        parent_span_id: str | None = None,
    ) -> dict[str, str | None]:
        telemetry = payload.get("_telemetry") if isinstance(payload, Mapping) else None
        runtime_trace = telemetry.get("runtime_trace") if isinstance(telemetry, Mapping) else None
        trace_id = None
        span_id = None
        stored_parent_span_id = None
        if isinstance(runtime_trace, Mapping):
            trace_id = runtime_trace.get("trace_id")
            span_id = runtime_trace.get("span_id")
            stored_parent_span_id = runtime_trace.get("parent_span_id")
        return {
            "trace_id": str(trace_id or f"trace_{job_id}"),
            "span_id": f"span_{uuid.uuid4().hex[:16]}",
            "parent_span_id": str(parent_span_id or span_id or stored_parent_span_id or "") or None,
        }

    @staticmethod
    def _execution_scope_payload(scope: ControlJobExecutionScope) -> dict[str, Any]:
        """Serialize the typed route identity for the existing job-created owner event."""
        return {
            "schema_version": "polisyos.runtime.control_execution_scope.v1",
            "status": scope.status,
            "tenant_id": scope.tenant_id,
            "cell_id": scope.cell_id,
            "actor_subject": scope.actor_subject,
            "actor_authenticated": scope.actor_authenticated,
            "actor_roles": list(scope.actor_roles),
        }

    @staticmethod
    def _job_created_event_payload(
        *,
        job_id: str,
        job_kind: str,
        run_id: str | None,
        pipeline_id: str | None,
        payload_ref: str | None,
        submitted_by: str | None,
        requested_execution_profile: str | None,
        effective_execution_profile: str,
        policy_flags: Mapping[str, Any],
        capability_manifest_ref: str | None,
        execution_scope: ControlJobExecutionScope,
    ) -> dict[str, Any]:
        """Build the complete immutable stable envelope stored with the creation event."""
        return {
            "job_id": job_id,
            "run_id": run_id,
            "job_kind": job_kind,
            "pipeline_id": pipeline_id,
            "payload_ref": payload_ref,
            "submitted_by": submitted_by,
            "requested_execution_profile": requested_execution_profile,
            "effective_execution_profile": effective_execution_profile,
            "policy_flags": dict(policy_flags),
            "capability_manifest_ref": capability_manifest_ref,
            "execution_scope": ControlPlaneService._execution_scope_payload(execution_scope),
        }

    def _bootstrap_observational_method_registration(
        self,
    ) -> tuple[Any, dict[str, _RuntimeObservationalMethodRegistration]]:
        """Register and pin only the supported versions of one HTE method family.

        Registry metadata is resolved during Runtime composition. This does not
        scan entry points or import estimator dependencies; each worker later
        resolves the exact FQN/version frozen into the durable intent.
        """
        from polisyos.foundry.methods.catalog.causal.forest_dr import (
            ForestDRLearnerEstimator,
            ForestDRLearnerEstimatorV11,
        )
        from polisyos.foundry.methods.catalog.causal.hte_v2 import (
            CausalForestEstimatorV2,
            DoubleMachineLearningV2,
            ForestDRLearnerEstimatorV2,
            MetaLearnerEstimatorV2,
        )
        from polisyos.foundry.methods.selection.registry import MethodRegistry

        registry = MethodRegistry.get_instance()
        registrations: dict[str, _RuntimeObservationalMethodRegistration] = {}
        method_classes = (
            ForestDRLearnerEstimator,
            ForestDRLearnerEstimatorV11,
            CausalForestEstimatorV2,
            DoubleMachineLearningV2,
            MetaLearnerEstimatorV2,
            ForestDRLearnerEstimatorV2,
        )
        for method_class in method_classes:
            signature = method_class.signature
            if (
                signature.fqn.rpartition("@")[0] not in _OBSERVATIONAL_METHOD_BASE_FQNS
                or signature.fqn != f"{signature.fqn.rpartition('@')[0]}@{signature.version}"
            ):
                raise RuntimeError("observational_method_startup_fqn_mismatch")
            successor_profile = _OBSERVATIONAL_METHOD_V2_RESOURCE_PROFILE.get(signature.fqn)
            if successor_profile is not None and (
                getattr(method_class, "owned_hte_method_fqn", None) != signature.fqn
                or getattr(method_class, "owned_hte_method_abi", None) != signature.version
                or getattr(method_class, "owned_hte_profile_id", None) != successor_profile[0]
                or not callable(getattr(method_class, "pure_step_with_runtime_context", None))
            ):
                raise RuntimeError("observational_method_startup_hte_runtime_context_invalid")
            existing_signature = registry.get_signature(signature.fqn)
            if existing_signature is None:
                registry.register(method_class)
            elif (
                existing_signature.fqn != signature.fqn
                or existing_signature.version != signature.version
                or existing_signature.abi_digest() != signature.abi_digest()
            ):
                raise RuntimeError("observational_method_startup_registry_conflict")
            try:
                registered_class = registry.get(signature.fqn, version=signature.version)
            except Exception as exc:
                raise RuntimeError("observational_method_startup_registration_unavailable") from exc
            if registered_class is not method_class:
                raise RuntimeError("observational_method_startup_class_conflict")
            try:
                source = inspect.getsource(registered_class).encode("utf-8")
            except (OSError, TypeError) as exc:
                raise RuntimeError("observational_method_startup_build_not_established") from exc
            registrations[signature.fqn] = _RuntimeObservationalMethodRegistration(
                method_class=registered_class,
                signature=signature,
                build_digest=hashlib.sha256(source).hexdigest(),
                contract_target=_OBSERVATIONAL_METHOD_CONTRACT_TARGET,
                n_jobs_parameter=(
                    _OBSERVATIONAL_METHOD_N_JOBS_PARAMETER
                    if successor_profile is None or successor_profile[2] == 1
                    else None
                ),
                method_profile_id=successor_profile[0] if successor_profile else None,
                execution_scope=successor_profile[1] if successor_profile else None,
            )
        if set(registrations) != {
            _OBSERVATIONAL_METHOD_FQN_V1_0,
            _OBSERVATIONAL_METHOD_FQN_V1_1,
            *_OBSERVATIONAL_METHOD_FQN_V2,
        }:
            raise RuntimeError("observational_method_supported_registration_set_invalid")
        return registry, registrations

    def _resolve_observational_method_registration(
        self,
        *,
        fqn: str,
        version: str | None,
    ) -> _RuntimeObservationalMethodRegistration:
        """Resolve exact or latest registry metadata once, before durable acceptance."""
        from polisyos.foundry.methods.selection.resolution import (
            ResolutionError,
            ResolutionPolicy,
            resolve_version,
        )

        if "@" in fqn:
            requested_base, separator, embedded_version = fqn.rpartition("@")
            if not separator or not embedded_version:
                raise ValueError("observational_method_fqn_invalid")
            if version is not None and version != embedded_version:
                raise ValueError("observational_method_version_conflict")
            requested_version = embedded_version
        else:
            requested_base = fqn
            requested_version = version
        if requested_base not in _OBSERVATIONAL_METHOD_BASE_FQNS:
            raise ValueError("observational_method_registration_not_supported")
        available_versions = self._method_registry.list_versions(requested_base)
        policy = (
            ResolutionPolicy.EXACT if requested_version is not None else ResolutionPolicy.LATEST
        )
        try:
            resolved_version = resolve_version(
                available_versions,
                requested_version,
                policy,
            )
        except (ResolutionError, TypeError, ValueError) as exc:
            raise ValueError("observational_method_registration_not_available") from exc
        resolved_fqn = f"{requested_base}@{resolved_version}"
        registration = self._observational_method_registrations.get(resolved_fqn)
        live_signature = self._method_registry.get_signature(resolved_fqn)
        if (
            registration is None
            or live_signature is None
            or live_signature.fqn != registration.signature.fqn
            or live_signature.version != registration.signature.version
            or live_signature.abi_digest() != registration.signature.abi_digest()
        ):
            raise ValueError("observational_method_registration_not_supported")
        return registration

    def _require_observational_method_resource_profile(
        self,
        registration: _RuntimeObservationalMethodRegistration,
        resolved_params: Mapping[str, object],
        *,
        resource_policy: _ObservationalInputResourcePolicy | None = None,
    ) -> None:
        """Require the exact method identity to meet its selected Runtime profile."""
        policy = resource_policy or self._resource_policy_for_registration(registration)
        if registration.signature.fqn in _OBSERVATIONAL_METHOD_FQN_V2:
            profile = _OBSERVATIONAL_METHOD_V2_RESOURCE_PROFILE.get(registration.signature.fqn)
            if (
                policy.revision != "r5"
                or policy.schema_version
                != "polisyos.runtime.observational_input_resource_policy.v5"
                or policy.method_contract_target != registration.contract_target
                or policy.method_fqn != registration.signature.fqn
                or profile is None
                or registration.method_profile_id != profile[0]
                or registration.execution_scope != profile[1]
                or policy.method_profile_id != profile[0]
                or policy.execution_scope != profile[1]
                or policy.required_estimator_n_jobs != profile[2]
                or policy.max_jobs != 1
                or registration.n_jobs_parameter != ("n_jobs" if profile[2] == 1 else None)
            ):
                raise ValueError("observational_method_resource_profile_not_supported")
            parameters = {item.name: item for item in registration.signature.parameters}
            if profile[2] == 1:
                parameter = parameters.get("n_jobs")
                if (
                    parameter is None
                    or type(parameter.default) is not int
                    or parameter.default != 1
                    or parameter.bounds != (1, 1)
                    or type(resolved_params.get("n_jobs")) is not int
                    or resolved_params.get("n_jobs") != 1
                ):
                    raise ValueError("observational_method_resource_profile_not_supported")
            return
        if (
            policy.revision not in {"r2", "r3"}
            or policy.method_contract_target != registration.contract_target
            or policy.required_estimator_n_jobs != 1
            or registration.n_jobs_parameter != _OBSERVATIONAL_METHOD_N_JOBS_PARAMETER
        ):
            raise ValueError("observational_method_resource_profile_not_supported")
        parameter_specs = [
            parameter
            for parameter in registration.signature.parameters
            if parameter.name == registration.n_jobs_parameter
        ]
        if len(parameter_specs) != 1:
            raise ValueError("observational_method_resource_profile_not_supported")
        parameter = parameter_specs[0]
        lower, upper = parameter.bounds
        selected_value = resolved_params.get(registration.n_jobs_parameter)
        if (
            type(parameter.default) is not int
            or parameter.default != policy.required_estimator_n_jobs
            or type(lower) is not int
            or lower != policy.required_estimator_n_jobs
            or type(upper) is not int
            or upper != policy.required_estimator_n_jobs
            or type(selected_value) is not int
            or selected_value != policy.required_estimator_n_jobs
        ):
            raise ValueError("observational_method_resource_profile_not_supported")

    def _resource_policy_for_registration(
        self,
        registration: _RuntimeObservationalMethodRegistration,
    ) -> _ObservationalInputResourcePolicy:
        """Build the selected versioned resource policy for one registered method."""
        from polisyos.core.contracts.runtime import ObservationalInputResourcePolicy

        profile = _OBSERVATIONAL_METHOD_V2_RESOURCE_PROFILE.get(registration.signature.fqn)
        if profile is None:
            return self._observational_resource_policy
        wait_policy = self._observational_resource_policy.method_execution_wait_policy
        if wait_policy is None:
            raise ValueError("observational_method_wait_policy_not_established")
        return ObservationalInputResourcePolicy.model_validate(
            {
                "schema_version": "polisyos.runtime.observational_input_resource_policy.v5",
                "revision": "r5",
                "method_contract_target": registration.contract_target,
                "required_estimator_n_jobs": profile[2],
                "method_execution_wait_policy": wait_policy,
                "method_fqn": registration.signature.fqn,
                "method_profile_id": profile[0],
                "execution_scope": profile[1],
                "max_jobs": 1,
            },
            strict=True,
        )

    def _observational_read_limits(self) -> CoreJsonReadLimits:
        """Build the exact Core reader limits from the immutable Runtime policy."""
        from polisyos.core.artifacts.canonical_profile import CoreJsonReadLimits

        policy = self._observational_resource_policy
        return CoreJsonReadLimits(
            max_bytes=policy.max_bytes,
            max_depth=policy.max_depth,
            max_elements=policy.max_elements,
            max_manifest_bytes=policy.max_manifest_bytes,
        )

    def _require_core_bounded_member_reader(
        self, *, limits: CoreJsonReadLimits
    ) -> CoreJSONArtifactBoundedMemberReader:
        """Require the configured handle's exact bounded selected-member read port."""
        from polisyos.core.artifacts.protocol import CoreJSONArtifactBoundedMemberReader

        return _require_bounded_store_protocol(
            self._artifact_store,
            CoreJSONArtifactBoundedMemberReader,
            limits=limits,
            refusal_code="canon_profile_bounded_stream_unavailable",
            failure_stage="bounded_member_open_preflight",
        )

    def _require_core_bounded_manifest_reader(
        self, *, limits: CoreJsonReadLimits
    ) -> CoreJSONArtifactBoundedManifestReceiptReader:
        """Require the configured handle's exact bounded manifest-receipt port."""
        from polisyos.core.artifacts.protocol import (
            CoreJSONArtifactBoundedManifestReceiptReader,
        )

        return _require_bounded_store_protocol(
            self._artifact_store,
            CoreJSONArtifactBoundedManifestReceiptReader,
            limits=limits,
            refusal_code="canon_profile_bounded_manifest_unavailable",
            failure_stage="selected_manifest_reader_preflight",
        )

    def _require_search_uncertainty_store(self) -> SearchUncertaintyStore:
        """Narrow the actual configured CAS owner for Search's live ticket reads."""
        from polisyos.core.artifacts.protocol import matches_runtime_protocol
        from polisyos.scientist.methods.search.uncertainty import SearchUncertaintyStore

        store = _configured_core_read_owner(self._artifact_store)
        if matches_runtime_protocol(store, SearchUncertaintyStore):
            return store
        raise TypeError("search_uncertainty_store_contract_unavailable")

    def _require_owned_attempt_anchor_bounded_store(
        self, *, limits: CoreJsonReadLimits
    ) -> _OwnedAttemptAnchorArtifactStore:
        """Require the configured owner implementing the bounded Core read ports.

        The constructor remains open to the supported ArtifactStore family. This
        accessor narrows only the owned-attempt Core read path after the caller has
        validated its selected reference. Only the exact known Core-to-IR forwarding
        adapter is resolved to its configured owner; a guarded owner inside it stays
        intact, and arbitrary facades or subclasses must provide the read ports.
        """
        from polisyos.core.artifacts.canonical_profile import (
            CoreJsonReadBoundsRefusalError,
        )
        from polisyos.core.artifacts.protocol import (
            CoreJSONArtifactBoundedManifestReader,
            CoreJSONArtifactBoundedManifestReceiptReader,
            CoreJSONArtifactBoundedMemberReader,
            CoreJSONArtifactStreamingReader,
            matches_runtime_protocol,
            runtime_protocol_requirements,
        )
        from polisyos.runtime.http.services.control.owned_attempt_anchor import (
            _OwnedAttemptAnchorArtifactStore,
        )

        def refuse(code: str, *, stage: str) -> CoreJsonReadBoundsRefusalError:
            return CoreJsonReadBoundsRefusalError(
                code,
                limits=limits,
                max_manifest_bytes=limits.max_manifest_bytes,
                observed_manifest_bytes=0,
                observed_manifest_selection_bytes=0,
                observed_manifest_verification_bytes=0,
                observed_bytes=0,
                observed_depth=0,
                observed_elements=0,
                source_usage_complete=True,
                failure_stage=stage,
            )

        protocol_owner = _configured_core_read_owner(self._artifact_store)
        if matches_runtime_protocol(protocol_owner, _OwnedAttemptAnchorArtifactStore):
            return protocol_owner

        def missing_protocol_members(protocol: type[Any]) -> list[str]:
            missing: list[str] = []
            for name, callable_required in runtime_protocol_requirements(protocol).items():
                try:
                    member = getattr(protocol_owner, name)
                except AttributeError:
                    missing.append(name)
                    continue
                if callable_required and not callable(member):
                    missing.append(name)
            return sorted(missing)

        missing_manifest_members = sorted(
            set(missing_protocol_members(CoreJSONArtifactBoundedManifestReceiptReader))
            | set(missing_protocol_members(CoreJSONArtifactBoundedManifestReader))
        )
        if missing_manifest_members:
            raise refuse(
                "canon_profile_bounded_manifest_unavailable",
                stage="selected_manifest_reader_preflight",
            )

        bounded_member_protocol = CoreJSONArtifactBoundedMemberReader
        bounded_member_members = set(runtime_protocol_requirements(bounded_member_protocol))
        streaming_members = set(runtime_protocol_requirements(CoreJSONArtifactStreamingReader))
        receipt_members = set(
            runtime_protocol_requirements(CoreJSONArtifactBoundedManifestReceiptReader)
        )
        bounded_member_open_members = bounded_member_members - streaming_members - receipt_members
        missing_member_members = set(missing_protocol_members(bounded_member_protocol))
        if bounded_member_open_members & missing_member_members:
            raise refuse(
                "canon_profile_bounded_stream_unavailable",
                stage="bounded_member_open_preflight",
            )

        missing_members = missing_protocol_members(_OwnedAttemptAnchorArtifactStore)
        mismatch_detail = ",".join(missing_members) or "composite_protocol_unmatched"
        mismatch = TypeError("owned_attempt_store_protocol_missing_members:" + mismatch_detail)
        raise refuse(
            "owned_attempt_store_contract_unavailable",
            stage="bounded_store_protocol_preflight",
        ) from mismatch

    def _read_observational_source_manifest(
        self,
        source_ref: ArtifactRef,
        *,
        expected_sha256: str | None = None,
        source_scope: _ObservationalSourceReadScope | None = None,
    ) -> tuple[
        CoreJsonManifestBoundedRead,
        ArtifactGovernanceInfo,
        ArtifactTenantContextInfo | None,
        str,
    ]:
        """Bound-read one selected source manifest and require raw explicit governance."""
        from polisyos.core.artifacts import read_core_manifest_profile_bounded
        from polisyos.runtime.http.services.control.owned_attempt_anchor import (
            _require_full_profile_ref,
        )

        source_ref = _require_full_profile_ref(
            source_ref,
            code="observational_source_selected_profile_required",
        )
        _require_source_read_owner(
            self._artifact_store, source_scope or _current_source_read_scope()
        )
        limits = self._observational_read_limits()
        bounded = read_core_manifest_profile_bounded(
            self._require_core_bounded_manifest_reader(limits=limits),
            source_ref,
            max_manifest_bytes=limits.max_manifest_bytes,
        )
        if not _same_selected_artifact_ref(bounded.effective_ref, source_ref):
            raise ValueError("observational_source_selected_profile_drift")
        manifest = bounded.manifest
        if (
            manifest.kind != source_ref.kind
            or manifest.media_type != "application/json"
            or artifact_ref_for_manifest(manifest).manifest_profile_sha256
            != source_ref.manifest_profile_sha256
        ):
            raise ValueError("observational_source_manifest_identity_mismatch")
        typed_governance, tenant_context, manifest_sha256 = _explicit_source_manifest_metadata(
            raw_manifest_bytes=bounded.raw_manifest_bytes,
            typed_governance=manifest.governance,
            tenant_context=manifest.tenant_context,
            expected_sha256=expected_sha256,
        )
        return bounded, typed_governance, tenant_context, manifest_sha256

    def resolve_blueprint_hte_profile(
        self,
        draft: SearchUncertaintyOwnerTaskContext,
        *,
        store: SearchUncertaintyStore,
    ) -> SearchUncertaintyOwnerTaskContext | None:
        """Prepare the configured candidate HTE profile against live Runtime owners.

        Args:
            draft: The actual Blueprint's selected input references.
            store: The Blueprint's configured artifact handle.

        Returns:
            A ready Search task context when the configured profile matches.
        """
        profile = self._blueprint_hte_profile
        if profile is None:
            return None

        from polisyos.core.contracts.control import ObservationalHTERequestV2
        from polisyos.scientist import (
            BlueprintHTEProfile,
            match_blueprint_hte_profile,
            prepare_blueprint_hte_context,
        )

        if type(profile) is not BlueprintHTEProfile or not match_blueprint_hte_profile(
            profile, draft, now=datetime.now(UTC)
        ):
            return None
        selection = profile.observational_input
        request = selection.hte_request
        if type(request) is not ObservationalHTERequestV2:
            return None
        try:
            source_scope = _current_source_read_scope()
            if not source_scope.tenant_source_supported:
                admission = self._control_store.current_execution_job_admission()
                if admission.job.kind != "workflow_run" or admission.job.run_id != draft.run_id:
                    return None
                source_scope = _job_source_read_scope(admission)
            if (source_scope.tenant_id, source_scope.cell_id) != (
                profile.tenant_id,
                profile.cell_id,
            ):
                return None
            configured_store = self._require_search_uncertainty_store()
            if Path(store.root).resolve() != Path(configured_store.root).resolve():
                return None
            _, governance, source_tenant, _ = self._read_observational_source_manifest(
                selection.source_ref, source_scope=source_scope
            )
            _require_supported_candidate_source(
                self._artifact_store, source_scope, governance, source_tenant
            )
            registration = self._resolve_observational_method_registration(
                fqn=selection.method.fqn, version=selection.method.version
            )
            runtime_policy = self._resource_policy_for_registration(registration)
            limits = self._observational_read_limits()
            selected_policy = _read_observational_resource_policy_artifact(
                store=self._require_core_bounded_member_reader(limits=limits),
                policy_ref=profile.method_profile_ref,
                source_ref=selection.source_ref,
                source_governance=governance,
                source_tenant_context=source_tenant,
                limits=limits,
                source_scope=source_scope,
            )
            if selected_policy != runtime_policy or runtime_policy.method_profile_id is None:
                return None
            submitted = dict(selection.method.params or {})
            submitted.setdefault("alpha", request.alpha)
            signature = registration.signature
            params = self._resolve_observational_method_params(signature, submitted)
            if params.get("alpha") != request.alpha:
                return None
            self._require_observational_method_resource_profile(
                registration, params, resource_policy=runtime_policy
            )
            return prepare_blueprint_hte_context(
                configured_store,
                profile,
                draft,
                now=datetime.now(UTC),
                method_abi_version=signature.version,
                method_abi_digest=signature.abi_digest(),
                inference_profile_id=runtime_policy.method_profile_id,
                resolved_params=params,
                seed=_OBSERVATIONAL_METHOD_SERVER_SEED,
                limits=limits,
                source_verifier=self.verify_search_hte_source_projection_join,
            )
        except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
            logger.info("Candidate Blueprint HTE profile withheld: %s", type(exc).__name__)
            return None

    def verify_search_hte_source_projection_join(
        self,
        *,
        store: SearchUncertaintyStore,
        selected_method_input_ref: ArtifactRef,
        basis: SearchHTESourceProjectionBasis,
        request_projection: SearchUncertaintyHTERequestProjection,
        limits: CoreJsonReadLimits,
    ) -> SearchHTESourceProjectionJoin:
        """Re-enter the configured Core owner before its real source-content join.

        The caller store selects no permission or issuer. The actual configured
        Runtime store supplies every byte read, under the active owner scope.
        """
        from polisyos.runtime.quality.hte_source_projection import (
            verify_hte_source_projection_join,
        )
        from polisyos.scientist.methods.search.uncertainty import (
            SearchHTESourceProjectionError,
        )

        _require_source_read_owner(self._artifact_store, _current_source_read_scope())
        configured = self._require_search_uncertainty_store()
        if Path(store.root).resolve() != Path(configured.root).resolve():
            raise SearchHTESourceProjectionError("source_projection_store_owner_mismatch")
        return verify_hte_source_projection_join(
            store=configured,
            selected_method_input_ref=selected_method_input_ref,
            basis=basis,
            request_projection=request_projection,
            limits=limits,
        )

    def _resolve_search_uncertainty_binding(
        self,
        *,
        binding_ref: ArtifactRef,
        tenant_id: str,
        cell_id: str | None,
        request_context: _OwnedHTERequestContextV1,
        method_fqn: str,
        method_version: str,
        method_abi_digest: str,
        resolved_params: Mapping[str, object],
        seed: int,
        inference_profile_id: str,
        selected_method_input_ref: ArtifactRef,
        selected_method_input_content_sha256: str,
        admitted_snapshot: SearchUncertaintyTaskAdmissionSnapshot | None = None,
    ) -> SearchUncertaintyTaskAdmissionSnapshot:
        """Reconcile the POST snapshot with Runtime request and worker pins."""
        from polisyos.core.contracts.runtime import (
            SearchUncertaintyTaskAdmissionSnapshot,
        )
        from polisyos.runtime.http.services.control.owned_attempt_anchor import (
            _require_full_profile_ref,
        )
        from polisyos.scientist.methods.search.uncertainty import (
            SearchUncertaintyHTERequestProjection,
            SearchUncertaintyTaskBindingResolution,
            resolve_admitted_search_uncertainty_task_binding,
            resolve_current_search_uncertainty_task_binding,
        )

        binding_ref = _require_full_profile_ref(
            binding_ref,
            code="search_task_binding_runtime_selection_invalid",
        )
        selected_method_input_ref = _require_full_profile_ref(
            selected_method_input_ref,
            code="search_task_binding_runtime_selection_invalid",
        )
        request_binding_ref = request_context.search_uncertainty_task_binding_ref
        if (
            binding_ref.kind != "scientist.search.uncertainty_task_binding"
            or binding_ref.media_type != "application/json"
            or binding_ref.manifest_profile_sha256 is None
            or request_binding_ref is None
            or not _same_selected_artifact_ref(binding_ref, request_binding_ref)
            or not tenant_id
            or type(method_fqn) is not str
            or not method_fqn.endswith("@" + method_version)
            or type(method_abi_digest) is not str
            or len(method_abi_digest) != 64
            or any(character not in "0123456789abcdef" for character in method_abi_digest)
            or type(seed) is not int
            or seed < 0
            or selected_method_input_ref.manifest_profile_sha256 is None
            or selected_method_input_ref.artifact_id.hex != selected_method_input_content_sha256
        ):
            raise ValueError("search_task_binding_runtime_selection_invalid")
        if (
            request_context.request_estimand_status != "declared"
            or request_context.request_target_scope_status != "declared"
            or request_context.outcome_variable_status != "declared"
            or request_context.treatment_variable_status != "declared"
            or request_context.contrast_status != "declared"
            or request_context.request_alpha_status != "declared"
        ):
            raise ValueError("search_task_binding_request_context_not_established")
        request_payload: dict[str, object] = {
            "estimand": request_context.request_estimand,
            "target_scope": request_context.request_target_scope,
            "outcome_variable_id": request_context.outcome_variable_id,
            "treatment_variable_id": request_context.treatment_variable_id,
            "control_value": request_context.control_value,
            "treated_value": request_context.treated_value,
            "alpha": request_context.requested_alpha,
        }
        if request_context.requested_guarantee_status == "declared":
            request_payload["requested_guarantee"] = request_context.requested_guarantee
        request_projection = SearchUncertaintyHTERequestProjection.model_validate(request_payload)
        params_bytes = json.dumps(
            dict(resolved_params),
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        params_sha256 = hashlib.sha256(params_bytes).hexdigest()
        selected_method_fqn = TypeAdapter(
            Literal[
                "causal.hte.causal_forest@2.0.0",
                "causal.hte.double_ml@2.0.0",
                "causal.hte.meta_learner@2.0.0",
                "causal.hte.forest_dr@2.0.0",
            ]
        ).validate_python(method_fqn, strict=True)
        selected_method_abi_version = TypeAdapter(Literal["2.0.0"]).validate_python(
            method_version,
            strict=True,
        )
        selected_inference_profile_id = TypeAdapter(
            Literal[
                "econml.causal_forest_dml.native_mean@2.0",
                "econml.dml.point_only@2.0",
                "econml.meta_learner.point_only@2.0",
                "econml.forest_dr.native_mean@2.0",
            ]
        ).validate_python(inference_profile_id, strict=True)
        selected_method_params = TypeAdapter(dict[str, JsonValue]).validate_python(
            dict(resolved_params),
            strict=True,
        )
        search_store = self._require_search_uncertainty_store()
        if admitted_snapshot is None:
            resolution = resolve_current_search_uncertainty_task_binding(
                store=search_store,
                binding_ref=binding_ref,
                tenant_id=tenant_id,
                cell_id=cell_id,
                request_projection=request_projection,
                selected_method_fqn=selected_method_fqn,
                selected_method_abi_version=selected_method_abi_version,
                selected_method_abi_digest=method_abi_digest,
                selected_method_params=selected_method_params,
                selected_method_params_sha256=params_sha256,
                selected_method_seed=seed,
                selected_inference_profile_id=selected_inference_profile_id,
                selected_input_ref=selected_method_input_ref,
                selected_input_sha256=selected_method_input_content_sha256,
            )
        else:
            if type(
                admitted_snapshot
            ) is not SearchUncertaintyTaskAdmissionSnapshot or not _same_selected_artifact_ref(
                admitted_snapshot.binding_ref, binding_ref
            ):
                raise ValueError("search_task_binding_admitted_snapshot_ref_mismatch")

            resolution = resolve_admitted_search_uncertainty_task_binding(
                store=search_store,
                binding_ref=binding_ref,
                expected_ticket_id=admitted_snapshot.ticket_id,
                expected_ticket_generation=admitted_snapshot.ticket_generation,
                expected_owner_revision=admitted_snapshot.owner_revision,
                expected_projection_revision=admitted_snapshot.projection_revision,
                expected_projection_ref=admitted_snapshot.source_projection_ref,
                expected_task_admission_ref=admitted_snapshot.task_admission_ref,
                expected_task_epoch_ref=admitted_snapshot.task_epoch_ref,
                expected_owner_context_ref=admitted_snapshot.owner_context_ref,
                expected_tenant_id=tenant_id,
                expected_cell_id=cell_id,
                owned_historical_attempt_association_resolver=(
                    self.resolve_owned_attempt_anchor_association
                ),
                source_projection_verifier=self.verify_search_hte_source_projection_join,
            )
        if type(resolution) is not SearchUncertaintyTaskBindingResolution:
            raise TypeError("search_task_binding_resolution_type_invalid")
        binding = resolution.binding
        allowed_resolution_statuses = (
            {"current"} if admitted_snapshot is None else {"current", "historical"}
        )
        if (
            resolution.schema_version != "1.0"
            or resolution.resolution_status not in allowed_resolution_statuses
            or resolution.closure_status != "recomputed"
            or not _same_selected_artifact_ref(resolution.binding_ref, binding_ref)
            or resolution.tenant_id != tenant_id
            or resolution.cell_id != cell_id
            or binding.request_projection != request_projection
            or binding.selected_method_fqn != method_fqn
            or binding.selected_method_abi_version != method_version
            or binding.selected_method_abi_digest != method_abi_digest
            or binding.selected_method_params != dict(resolved_params)
            or binding.selected_method_params_sha256 != params_sha256
            or binding.selected_method_seed != seed
            or binding.selected_inference_profile_id != inference_profile_id
            or not _same_selected_artifact_ref(
                binding.selected_method_input_ref,
                selected_method_input_ref,
            )
            or binding.selected_method_input_content_sha256 != selected_method_input_content_sha256
        ):
            raise ValueError("search_task_binding_runtime_reconciliation_mismatch")
        resolved_snapshot = SearchUncertaintyTaskAdmissionSnapshot(
            binding_ref=ArtifactRef.model_validate(binding_ref.model_dump(mode="json")),
            binding_content_sha256=resolution.binding_content_sha256,
            ticket_id=resolution.ticket_id,
            ticket_generation=resolution.ticket_generation,
            owner_revision=resolution.owner_revision,
            projection_revision=resolution.projection_revision,
            projection_ref=ArtifactRef.model_validate(
                resolution.projection_ref.model_dump(mode="json")
            ),
            task_admission_ref=ArtifactRef.model_validate(
                resolution.task_admission_ref.model_dump(mode="json")
            ),
            task_epoch_ref=ArtifactRef.model_validate(
                resolution.task_epoch_ref.model_dump(mode="json")
            ),
            owner_context_ref=ArtifactRef.model_validate(
                resolution.owner_context_ref.model_dump(mode="json")
            ),
            basis_ref=ArtifactRef.model_validate(resolution.basis_ref.model_dump(mode="json")),
            dependency_inventory_ref=ArtifactRef.model_validate(
                resolution.dependency_inventory_ref.model_dump(mode="json")
            ),
            dependency_inventory_sha256=resolution.dependency_inventory_sha256,
            source_projection_ref=ArtifactRef.model_validate(
                resolution.source_projection_ref.model_dump(mode="json")
            ),
            selected_method_fqn=selected_method_fqn,
            selected_method_abi_version=selected_method_abi_version,
            selected_method_abi_digest=method_abi_digest,
            selected_method_params=selected_method_params,
            selected_method_params_sha256=params_sha256,
            selected_method_seed=seed,
            selected_inference_profile_id=selected_inference_profile_id,
            selected_method_input_ref=ArtifactRef.model_validate(
                selected_method_input_ref.model_dump(mode="json")
            ),
            selected_method_input_content_sha256=selected_method_input_content_sha256,
            tenant_id=tenant_id,
            cell_id=cell_id,
            resolved_at=resolution.resolved_at,
            resolution_status="current",
            closure_status="recomputed",
        )
        if admitted_snapshot is None:
            return resolved_snapshot
        if resolved_snapshot.model_dump(mode="python", exclude={"resolved_at"}) != (
            admitted_snapshot.model_dump(mode="python", exclude={"resolved_at"})
        ):
            raise ValueError("search_task_binding_admitted_snapshot_drift")
        return admitted_snapshot

    @staticmethod
    def _resolve_observational_method_params(
        signature: _MethodSignatureProtocol,
        submitted: Mapping[str, object],
    ) -> dict[str, JsonValue]:
        """Resolve only declared parameter names and defaults from the pinned signature."""
        specs = {spec.name: spec for spec in signature.parameters}
        if len(specs) != len(signature.parameters) or any(
            type(name) is not str or not name for name in specs
        ):
            raise ValueError("observational_method_parameter_contract_invalid")
        if any(type(name) is not str or name not in specs for name in submitted):
            raise ValueError("observational_method_parameter_unknown")
        resolved = {name: spec.default for name, spec in specs.items()}
        for name, value in submitted.items():
            spec = specs[name]
            default = spec.default
            if value is None:
                if default is not None:
                    raise ValueError(f"observational_method_parameter_type_invalid:{name}")
            elif type(default) is bool:
                if type(value) is not bool:
                    raise ValueError(f"observational_method_parameter_type_invalid:{name}")
            elif type(default) is int:
                if type(value) is not int:
                    raise ValueError(f"observational_method_parameter_type_invalid:{name}")
            elif type(default) is float:
                if type(value) is int:
                    numeric_value: int | float = value
                elif type(value) is float:
                    numeric_value = value
                else:
                    raise ValueError(f"observational_method_parameter_type_invalid:{name}")
                if not math.isfinite(float(numeric_value)):
                    raise ValueError(f"observational_method_parameter_type_invalid:{name}")
            elif type(default) is str:
                if type(value) is not str:
                    raise ValueError(f"observational_method_parameter_type_invalid:{name}")
            elif default is None:
                raise ValueError(f"observational_method_parameter_type_not_established:{name}")
            else:
                raise ValueError(f"observational_method_parameter_type_not_established:{name}")
            lower, upper = spec.bounds
            if lower is not None or upper is not None:
                if type(value) is int:
                    bounded_value: int | float = value
                elif type(value) is float:
                    bounded_value = value
                else:
                    raise ValueError(f"observational_method_parameter_bounds_invalid:{name}")
                if not math.isfinite(float(bounded_value)):
                    raise ValueError(f"observational_method_parameter_bounds_invalid:{name}")
                if (lower is not None and bounded_value < lower) or (
                    upper is not None and bounded_value > upper
                ):
                    raise ValueError(f"observational_method_parameter_bounds_invalid:{name}")
            resolved[name] = value
        try:
            resolved_json = json.dumps(
                resolved, ensure_ascii=False, allow_nan=False, sort_keys=True
            )
            normalized = json.loads(resolved_json)
        except (TypeError, ValueError) as exc:
            raise ValueError("observational_method_parameters_not_json") from exc
        if not isinstance(normalized, dict):
            raise ValueError("observational_method_parameters_not_json")
        return TypeAdapter(dict[str, JsonValue]).validate_python(normalized, strict=True)

    def _launch_observational_workflow_run(
        self,
        request: WorkflowRunRequest,
        *,
        run_id: str,
        job_id: str,
        policy: ResolvedExecutionPolicy,
        request_id: str | None,
        principal: RuntimePrincipal | None,
    ) -> RunLaunchResponse:
        """Persist selected source/method pins, then enqueue a refs-only direct job."""
        from polisyos.core.contracts.runtime import (
            ObservationalRunIntent,
            _observational_intent_manifest_identity,
        )
        from polisyos.ir.observation import ContractCompatibilityTarget

        selection = request.observational_input
        if selection is None or request.mode != "workflow":
            raise unprocessable_entity(
                "observational_input_requires_workflow_mode",
                code="observational_input_mode_invalid",
            )
        if request.params:
            raise unprocessable_entity(
                "Top-level workflow parameters cannot accompany observational_input.",
                code="observational_input_top_level_params_conflict",
            )
        from polisyos.core.artifacts.canonical_profile import (
            CoreJsonReadBoundsRefusalError,
        )

        try:
            source_read_scope = _request_source_read_scope(
                principal, self._execution_scope_for_policy(policy)
            )
            _require_source_read_owner(self._artifact_store, source_read_scope)
        except ValueError as exc:
            raise forbidden(
                "The selected source owner does not match the admitted request scope.",
                code="observational_source_current_access_not_established",
            ) from exc

        try:
            (
                bounded_manifest,
                source_governance,
                source_tenant,
                source_manifest_sha256,
            ) = self._read_observational_source_manifest(
                selection.source_ref, source_scope=source_read_scope
            )
        except CoreJsonReadBoundsRefusalError as exc:
            # Core wraps an exact owner-access denial in its bounded-read refusal. Preserve
            # that typed access boundary; other bounded, integrity, and profile refusals
            # keep the established 422 admission response.
            bounded_read_error = exc.__cause__
            owner_error = (
                bounded_read_error.original_exception
                if isinstance(bounded_read_error, artifacts.ArtifactBoundedManifestReadError)
                else bounded_read_error
            )
            if type(owner_error) is artifacts.ArtifactOwnershipError:
                raise forbidden(
                    "Current tenant access to the selected observation manifest "
                    "is not established.",
                    code="observational_source_current_access_not_established",
                ) from exc
            raise unprocessable_entity(
                "Selected observation manifest is not admissible for bounded method input.",
                code="observational_source_manifest_not_admitted",
            ) from exc
        except Exception as exc:
            raise unprocessable_entity(
                "Selected observation manifest is not admissible for bounded method input.",
                code="observational_source_manifest_not_admitted",
            ) from exc
        manifest = bounded_manifest.manifest
        expected_kind = (
            "ir.observation_method_input"
            if selection.protocol == "method_input_envelope_v1"
            else "ir.observational_data"
        )
        if manifest.kind != expected_kind:
            raise unprocessable_entity(
                "Selected observation kind does not match the declared protocol.",
                code="observational_source_kind_mismatch",
            )
        if selection.protocol == "method_input_envelope_v1":
            if manifest.artifact_schema != SchemaInfo(
                name="polisyos.ir.ObservationMethodInputEnvelope",
                version="1.0",
            ):
                raise unprocessable_entity(
                    "Selected method-input envelope schema does not match the declared protocol.",
                    code="observational_source_schema_mismatch",
                )
        elif manifest.artifact_schema is not None:
            raise unprocessable_entity(
                "Legacy observational JSON must not assert an artifact schema.",
                code="observational_source_schema_mismatch",
            )

        try:
            registration = self._resolve_observational_method_registration(
                fqn=selection.method.fqn,
                version=selection.method.version,
            )
        except (TypeError, ValueError) as exc:
            code = str(exc) or "observational_method_registration_not_available"
            raise unprocessable_entity(
                "The requested method does not resolve to a supported exact registration.",
                code=code,
            ) from exc
        signature = registration.signature
        submitted_present = "params" in selection.method.model_fields_set
        submitted_params = dict(selection.method.params or {})
        try:
            resolved_params = self._resolve_observational_method_params(
                signature,
                submitted_params,
            )
        except (TypeError, ValueError) as exc:
            raise unprocessable_entity(
                "Submitted method parameters do not resolve against the selected method contract.",
                code="observational_method_parameters_invalid",
            ) from exc
        is_successor = registration.signature.fqn in _OBSERVATIONAL_METHOD_FQN_V2
        if is_successor:
            from polisyos.core.contracts.control import ObservationalHTERequestV2

            hte_request = selection.hte_request
            if type(hte_request) is not ObservationalHTERequestV2:
                raise unprocessable_entity(
                    "Version-two HTE methods require an immutable version-two estimand request.",
                    code="observational_hte_request_v2_required",
                )
            if "alpha" in submitted_params:
                if resolved_params.get("alpha") != hte_request.alpha:
                    raise unprocessable_entity(
                        "Submitted method alpha conflicts with immutable HTE request alpha.",
                        code="observational_hte_method_alpha_conflict",
                    )
            else:
                try:
                    request_params = self._resolve_observational_method_params(
                        signature,
                        {"alpha": hte_request.alpha},
                    )
                except (TypeError, ValueError) as exc:
                    raise unprocessable_entity(
                        "The selected HTE method does not admit the immutable request alpha.",
                        code="observational_hte_request_alpha_not_admitted",
                    ) from exc
                resolved_params["alpha"] = request_params["alpha"]
        resource_policy = self._resource_policy_for_registration(registration)
        try:
            self._require_observational_method_resource_profile(
                registration,
                resolved_params,
                resource_policy=resource_policy,
            )
        except ValueError as exc:
            raise unprocessable_entity(
                "The exact selected method does not meet Runtime's declared resource profile.",
                code="observational_method_resource_profile_not_supported",
            ) from exc

        try:
            _require_supported_candidate_source(
                self._artifact_store,
                source_read_scope,
                source_governance,
                source_tenant,
            )
        except ValueError as exc:
            raise forbidden(
                "Asynchronous candidate execution requires an admitted public observation "
                "under the current owner scope.",
                code="observational_source_current_access_not_established",
            ) from exc
        resource_policy_digest = resource_policy.digest()
        resource_policy_ref = self._put_json_artifact_ref(
            resource_policy.model_dump(mode="json"),
            kind="runtime.observational_input_resource_policy",
            schema_name="polisyos.runtime.ObservationalInputResourcePolicy",
            schema_version="1.0",
            governance=source_governance,
            tenant_context=source_read_scope.writer_tenant_context,
            inputs=[selection.source_ref],
            input_roles=("requested_source",),
        )
        if resource_policy_ref.manifest_profile_sha256 is None:
            raise RuntimeError("observational_resource_policy_profile_not_established")
        selected_resource_policy = _read_observational_resource_policy_artifact(
            store=self._require_core_bounded_member_reader(
                limits=self._observational_read_limits()
            ),
            policy_ref=resource_policy_ref,
            source_ref=selection.source_ref,
            source_governance=source_governance,
            source_tenant_context=source_tenant,
            limits=self._observational_read_limits(),
        )
        if (
            selected_resource_policy != resource_policy
            or selected_resource_policy.digest() != resource_policy_digest
        ):
            raise RuntimeError("observational_resource_policy_readback_mismatch")
        contract_target = ContractCompatibilityTarget(
            contract_id=_OBSERVATIONAL_METHOD_CONTRACT_TARGET_ID,
            contract_fqn=_OBSERVATIONAL_METHOD_CONTRACT_TARGET,
        )
        contract_target_id = TypeAdapter(
            Literal["foundry.causal.hte_observational_data.v1"]
        ).validate_python(contract_target.contract_id, strict=True)
        contract_target_fqn = TypeAdapter(
            Literal["polisyos.foundry.methods.catalog.causal.protocols.HTEObservationalData"]
        ).validate_python(contract_target.contract_fqn, strict=True)
        owned_hte_request_context = None
        search_binding_tenant_id = None
        search_binding_cell_id = None
        search_binding_admission = None
        if is_successor:
            from polisyos.core.contracts.control import ObservationalHTERequestV2
            from polisyos.core.contracts.owned_attempt_anchor import (
                OwnedHTERequestContextV1,
            )

            hte_request = selection.hte_request
            if type(hte_request) is not ObservationalHTERequestV2:
                raise unprocessable_entity(
                    "Version-two HTE methods require an immutable version-two estimand request.",
                    code="observational_hte_request_v2_required",
                )
            binding_ref = hte_request.search_uncertainty_task_binding_ref
            selected_binding_ref = None
            if binding_ref is not None:
                from polisyos.core.contracts.owned_attempt_anchor import (
                    SelectedArtifactRef,
                )

                if binding_ref.manifest_profile_sha256 is None:
                    raise unprocessable_entity(
                        "The Search-owned HTE binding must select its manifest profile.",
                        code="search_task_binding_profile_not_established",
                    )
                selected_binding_ref = SelectedArtifactRef.model_validate(
                    binding_ref.model_dump(mode="json"),
                    strict=True,
                )
            owned_hte_request_context = OwnedHTERequestContextV1(
                request_estimand_status="declared",
                request_estimand=hte_request.estimand,
                request_target_scope_status="declared",
                request_target_scope=hte_request.target_scope,
                outcome_variable_status="declared",
                outcome_variable_id=hte_request.outcome_variable_id,
                treatment_variable_status="declared",
                treatment_variable_id=hte_request.treatment_variable_id,
                contrast_status="declared",
                control_value=float(hte_request.control_value),
                treated_value=float(hte_request.treated_value),
                request_alpha_status="declared",
                requested_alpha=hte_request.alpha,
                requested_guarantee_status=(
                    "declared" if hte_request.requested_guarantee is not None else "not_established"
                ),
                requested_guarantee=hte_request.requested_guarantee,
                search_uncertainty_task_binding_ref=selected_binding_ref,
            )
            if hte_request.search_uncertainty_task_binding_ref is not None:
                if (
                    principal is None
                    or principal.authenticated is not True
                    or principal.fixture_identity is True
                    or type(principal.tenant_id) is not str
                    or not principal.tenant_id
                    or type(principal.cell_id) is not str
                    or not principal.cell_id
                ):
                    raise forbidden(
                        "Search-bound method execution requires an authenticated tenant and cell.",
                        code="search_task_binding_runtime_scope_not_established",
                    )
                search_binding_tenant_id = principal.tenant_id
                search_binding_cell_id = principal.cell_id
                inference_profile_id = resource_policy.method_profile_id
                if inference_profile_id is None:
                    raise unprocessable_entity(
                        "The exact selected method has no admitted inference profile.",
                        code="search_task_binding_inference_profile_not_established",
                    )
                try:
                    search_binding_admission = self._resolve_search_uncertainty_binding(
                        binding_ref=hte_request.search_uncertainty_task_binding_ref,
                        tenant_id=search_binding_tenant_id,
                        cell_id=search_binding_cell_id,
                        request_context=owned_hte_request_context,
                        method_fqn=registration.signature.fqn,
                        method_version=registration.signature.version,
                        method_abi_digest=registration.signature.abi_digest(),
                        resolved_params=resolved_params,
                        seed=0,
                        inference_profile_id=inference_profile_id,
                        selected_method_input_ref=selection.source_ref,
                        selected_method_input_content_sha256=selection.source_ref.artifact_id.hex,
                    )
                except (TypeError, ValueError) as exc:
                    raise unprocessable_entity(
                        "The Search-owned HTE binding is not current for this exact request "
                        "and input.",
                        code="search_task_binding_request_not_current",
                    ) from exc
        intent = ObservationalRunIntent(
            schema_version=(
                "polisyos.runtime.observational_run_intent.v3"
                if search_binding_admission is not None
                else (
                    "polisyos.runtime.observational_run_intent.v2"
                    if is_successor
                    else "polisyos.runtime.observational_run_intent.v1"
                )
            ),
            job_id=job_id,
            run_id=run_id,
            requested_source_ref=selection.source_ref,
            source_manifest_sha256=source_manifest_sha256,
            protocol=selection.protocol,
            method_fqn=registration.signature.fqn,
            method_version=registration.signature.version,
            owned_hte_request_context=owned_hte_request_context,
            search_binding_admission=search_binding_admission,
            search_binding_tenant_id=search_binding_tenant_id,
            search_binding_cell_id=search_binding_cell_id,
            method_abi_digest=registration.signature.abi_digest(),
            method_build_digest=registration.build_digest,
            method_build_digest_scope="class_source_only",
            submitted_params_present=submitted_present,
            submitted_params=submitted_params,
            resolved_params=resolved_params,
            seed=_OBSERVATIONAL_METHOD_SERVER_SEED,
            seed_policy_revision="server_seed_zero_v1",
            resource_policy=resource_policy,
            resource_policy_ref=resource_policy_ref,
            contract_target_id=contract_target_id,
            contract_target_fqn=contract_target_fqn,
            resource_policy_digest=resource_policy_digest,
            source_governance=source_governance,
            source_tenant_context=source_tenant,
            source_access_revalidation_status=_OBSERVATIONAL_SOURCE_ACCESS_STATUS,
            limitations=(
                "candidate_input_not_external_truth",
                "scientific_validity_not_established",
                "units_and_context_not_established",
                "source_access_revalidation_not_established",
            ),
        )
        intent_input_edges = _observational_run_intent_input_edges(intent)
        intent_ref = self._put_json_artifact_ref(
            intent.artifact_payload(),
            kind="runtime.observational_run_intent",
            schema_name="polisyos.runtime.ObservationalRunIntent",
            schema_version=_observational_intent_manifest_identity(intent.schema_version)[2],
            governance=source_governance,
            tenant_context=source_read_scope.writer_tenant_context,
            inputs=[ref for ref, _role in intent_input_edges],
            input_roles=tuple(role for _ref, role in intent_input_edges),
        )
        if intent_ref.manifest_profile_sha256 is None:
            raise RuntimeError("observational_run_intent_profile_not_established")
        selection_digest = intent.selection_digest()
        state_payload: dict[str, Any] = {
            "run_id": run_id,
            "inputs": {},
            "params": {},
        }
        payload = {
            "run_id": run_id,
            "state_payload": state_payload,
            _OBSERVATIONAL_METHOD_INTENT_PAYLOAD_KEY: {
                "requested_source_ref": selection.source_ref.model_dump(mode="json"),
                "observational_run_intent_ref": intent_ref.model_dump(mode="json"),
                "observational_selection_digest": selection_digest,
            },
        }
        self._enqueue_job(
            job_id=job_id,
            job_kind="workflow_run",
            run_id=run_id,
            pipeline_id=None,
            payload=payload,
            policy=policy,
            request_id=request_id,
        )
        return RunLaunchResponse(
            meta=_build_api_meta(request_id),
            status="accepted",
            run_id=run_id,
            job_id=job_id,
            effective_execution_profile=_typed_execution_profile(policy.effective_profile),
            message=f"Workflow run {run_id} accepted and queued for durable execution.",
            observational_run_intent_ref=intent_ref,
            observational_selection_digest=selection_digest,
            observational_method_fqn=TypeAdapter(
                Literal[
                    "causal.hte.forest_dr@1.0.0",
                    "causal.hte.forest_dr@1.1.0",
                    "causal.hte.causal_forest@2.0.0",
                    "causal.hte.double_ml@2.0.0",
                    "causal.hte.meta_learner@2.0.0",
                    "causal.hte.forest_dr@2.0.0",
                ]
            ).validate_python(registration.signature.fqn, strict=True),
            observational_contract_target_id=contract_target_id,
            observational_contract_target_fqn=contract_target_fqn,
        )

    def _read_bounded_intent_artifact_read(
        self, intent_ref: ArtifactRef
    ) -> CoreJsonArtifactBoundedRead:
        """Resolve and retain one full-profile bounded Core intent read."""
        from polisyos.core.artifacts import read_core_json_artifact_bounded
        from polisyos.core.contracts.runtime import (
            _observational_intent_manifest_identity,
        )
        from polisyos.runtime.http.services.control.owned_attempt_anchor import (
            _require_full_profile_ref,
        )

        _require_source_read_owner(self._artifact_store, _current_source_read_scope())
        intent_ref = _require_full_profile_ref(
            intent_ref,
            code="observational_run_intent_selected_profile_required",
        )
        limits = self._observational_read_limits()
        result = read_core_json_artifact_bounded(
            self._require_core_bounded_member_reader(limits=limits),
            intent_ref,
            limits=limits,
        )
        if not _same_selected_artifact_ref(result.effective_ref, intent_ref):
            raise ValueError("observational_run_intent_selected_profile_drift")
        value = result.value
        if not isinstance(value, Mapping):
            raise ValueError("observational_run_intent_payload_not_object")
        try:
            payload = TypeAdapter(dict[str, JsonValue]).validate_python(value, strict=True)
        except (TypeError, ValueError) as exc:
            raise ValueError("observational_run_intent_payload_not_json_object") from exc
        manifest = result.manifest
        payload_schema_version = payload.get("schema_version")
        if type(payload_schema_version) is not str:
            raise ValueError("observational_run_intent_schema_version_invalid")
        try:
            expected_kind, expected_name, expected_version = (
                _observational_intent_manifest_identity(payload_schema_version)
            )
        except ValueError:
            expected_kind = expected_name = expected_version = None
        if (
            expected_kind != intent_ref.kind
            or manifest.kind != intent_ref.kind
            or manifest.media_type != "application/json"
            or expected_name is None
            or expected_version is None
            or manifest.artifact_schema != SchemaInfo(name=expected_name, version=expected_version)
        ):
            raise ValueError("observational_intent_payload_manifest_version_mismatch")
        origin = result.value.get("source_tenant_context")
        source_origin = (
            ArtifactTenantContextInfo.model_validate(origin, strict=True)
            if origin is not None
            else None
        )
        _require_derived_tenant_context(
            result.manifest.tenant_context, _current_source_read_scope(), source_origin
        )
        return result

    def _read_bounded_intent_artifact(self, intent_ref: ArtifactRef) -> dict[str, JsonValue]:
        """Return the JSON mapping view for callers that inspect generic intent fields."""
        bounded = self._read_bounded_intent_artifact_read(intent_ref)
        try:
            return TypeAdapter(dict[str, JsonValue]).validate_python(bounded.value, strict=True)
        except (TypeError, ValueError) as exc:
            raise ValueError("observational_run_intent_payload_not_json_object") from exc

    def _read_bounded_intent_model(
        self,
        intent_ref: ArtifactRef,
        *,
        model: type[_BoundedArtifactModelT],
    ) -> _BoundedArtifactModelT:
        """Hydrate one persisted intent through Core's typed bounded JSON reader."""
        from polisyos.core.artifacts import validate_core_model_bounded_read

        return validate_core_model_bounded_read(
            model,
            self._read_bounded_intent_artifact_read(intent_ref),
        )

    def resolve_method_execution_admission(
        self, *, work: MethodExecutionWork
    ) -> MethodExecutionAdmission:
        """Resolve immutable intent and lease identity before input materialization."""
        from polisyos.core.contracts.runtime import (
            ObservationalInputResourcePolicy,
            ObservationalRunIntent,
            SearchUncertaintyTaskAdmissionSnapshot,
        )

        current = self._control_store.current_execution_job_admission()
        job = current.job
        source_read_scope = _job_source_read_scope(current)
        _require_source_read_owner(self._artifact_store, source_read_scope)
        if (
            job.kind != "workflow_run"
            or job.state != "running"
            or job.job_id != work.job_id
            or job.run_id != work.run_id
            or job.attempt != work.attempt
            or not job.lease_owner
        ):
            raise ControlJobLeaseLostError("observational_method_live_lease_mismatch")
        payload = self._load_payload_ref(
            self._require_control_job_payload_ref(job),
            kind="runtime.control_job_payload.workflow_run",
        )
        marker = payload.get(_OBSERVATIONAL_METHOD_INTENT_PAYLOAD_KEY)
        if not isinstance(marker, Mapping):
            raise ValueError("observational_method_job_intent_missing")
        try:
            persisted_source_ref = ArtifactRef.model_validate(marker["requested_source_ref"])
            persisted_intent_ref = ArtifactRef.model_validate(
                marker["observational_run_intent_ref"]
            )
            persisted_selection_digest = marker["observational_selection_digest"]
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("observational_method_job_intent_malformed") from exc
        if not _same_selected_artifact_ref(
            persisted_source_ref,
            work.requested_source_ref,
        ) or not _same_selected_artifact_ref(
            persisted_intent_ref,
            work.observational_run_intent_ref,
        ):
            raise ValueError("observational_method_work_refs_not_job_bound")
        intent = self._read_bounded_intent_model(
            persisted_intent_ref,
            model=ObservationalRunIntent,
        )
        if (
            type(persisted_selection_digest) is not str
            or persisted_selection_digest != intent.selection_digest()
        ):
            raise ValueError("observational_method_job_selection_digest_mismatch")
        (
            bounded_source,
            source_governance,
            source_tenant_context,
            source_manifest_sha256,
        ) = self._read_observational_source_manifest(
            persisted_source_ref,
            expected_sha256=intent.source_manifest_sha256,
            source_scope=source_read_scope,
        )
        if intent.resource_policy_ref is None:
            raise ValueError("observational_method_resource_policy_ref_missing")
        registration = self._observational_method_registrations.get(intent.method_fqn)
        if registration is None:
            raise ValueError("observational_method_registration_not_supported")
        expected_resource_policy = self._resource_policy_for_registration(registration)
        selected_resource_policy = _read_observational_resource_policy_artifact(
            store=self._require_core_bounded_member_reader(
                limits=self._observational_read_limits()
            ),
            policy_ref=intent.resource_policy_ref,
            source_ref=persisted_source_ref,
            source_governance=source_governance,
            source_tenant_context=source_tenant_context,
            limits=self._observational_read_limits(),
        )
        if (
            type(selected_resource_policy) is not ObservationalInputResourcePolicy
            or selected_resource_policy != intent.resource_policy
            or selected_resource_policy != expected_resource_policy
            or selected_resource_policy.digest() != intent.resource_policy_digest
        ):
            raise ValueError("observational_method_resource_policy_pin_drift")
        expected_kind = (
            "ir.observation_method_input"
            if intent.protocol == "method_input_envelope_v1"
            else "ir.observational_data"
        )
        try:
            _require_supported_candidate_source(
                self._artifact_store,
                source_read_scope,
                source_governance,
                source_tenant_context,
            )
        except ValueError as exc:
            raise ValueError("observational_method_source_current_access_not_established") from exc
        if bounded_source.manifest.kind != expected_kind:
            raise ValueError("observational_method_source_kind_pin_drift")
        if intent.protocol == "method_input_envelope_v1":
            if bounded_source.manifest.artifact_schema != SchemaInfo(
                name="polisyos.ir.ObservationMethodInputEnvelope",
                version="1.0",
            ):
                raise ValueError("observational_method_source_schema_pin_drift")
        elif bounded_source.manifest.artifact_schema is not None:
            raise ValueError("observational_method_source_schema_pin_drift")
        if (
            registration is None
            or source_governance != intent.source_governance
            or source_tenant_context != intent.source_tenant_context
            or source_manifest_sha256 != intent.source_manifest_sha256
            or intent.job_id != job.job_id
            or intent.run_id != str(job.run_id or "")
            or not _same_selected_artifact_ref(
                intent.requested_source_ref,
                persisted_source_ref,
            )
            or intent.resource_policy_ref is None
            or intent.resource_policy_digest != expected_resource_policy.digest()
            or intent.resource_policy != expected_resource_policy
            or intent.contract_target_id != _OBSERVATIONAL_METHOD_CONTRACT_TARGET_ID
            or intent.contract_target_fqn != _OBSERVATIONAL_METHOD_CONTRACT_TARGET
            or intent.selection_digest() != persisted_selection_digest
            or intent.source_access_revalidation_status != _OBSERVATIONAL_SOURCE_ACCESS_STATUS
            or (
                intent.search_binding_tenant_id is not None
                and intent.search_binding_tenant_id != current.scope.tenant_id
            )
            or (
                intent.search_binding_cell_id is not None
                and intent.search_binding_cell_id != current.scope.cell_id
            )
            or intent.method_fqn != registration.signature.fqn
            or intent.method_version != registration.signature.version
            or intent.method_abi_digest != registration.signature.abi_digest()
            or intent.method_build_digest != registration.build_digest
            or intent.resource_policy.method_contract_target != registration.contract_target
        ):
            raise ValueError("observational_method_intent_pin_drift")
        try:
            self._require_observational_method_resource_profile(
                registration,
                intent.resolved_params,
                resource_policy=expected_resource_policy,
            )
        except ValueError as exc:
            raise ValueError("observational_method_intent_resource_profile_drift") from exc
        search_binding_admission = None
        if intent.schema_version == "polisyos.runtime.observational_run_intent.v3":
            snapshot = intent.search_binding_admission
            request_context = intent.owned_hte_request_context
            if (
                type(snapshot) is not SearchUncertaintyTaskAdmissionSnapshot
                or request_context is None
                or request_context.search_uncertainty_task_binding_ref is None
                or intent.search_binding_tenant_id is None
                or intent.search_binding_cell_id is None
                or current.scope.status != "established"
                or current.scope.actor_authenticated is not True
                or current.scope.tenant_id != intent.search_binding_tenant_id
                or current.scope.cell_id != intent.search_binding_cell_id
                or type(expected_resource_policy.method_profile_id) is not str
                or expected_resource_policy.method_profile_id
                != snapshot.selected_inference_profile_id
            ):
                raise ValueError("observational_method_search_admission_scope_not_established")
            try:
                search_binding_admission = self._resolve_search_uncertainty_binding(
                    binding_ref=request_context.search_uncertainty_task_binding_ref,
                    tenant_id=intent.search_binding_tenant_id,
                    cell_id=intent.search_binding_cell_id,
                    request_context=request_context,
                    method_fqn=intent.method_fqn,
                    method_version=intent.method_version,
                    method_abi_digest=intent.method_abi_digest,
                    resolved_params=intent.resolved_params,
                    seed=intent.seed,
                    inference_profile_id=expected_resource_policy.method_profile_id,
                    selected_method_input_ref=persisted_source_ref,
                    selected_method_input_content_sha256=persisted_source_ref.artifact_id.hex,
                    admitted_snapshot=snapshot,
                )
            except (TypeError, ValueError) as exc:
                raise ValueError("observational_method_search_admission_not_reconciled") from exc
        return _RuntimeMethodExecutionAdmission(
            store=cast("_MethodExecutionArtifactStore", self._artifact_store),
            requested_source_ref=persisted_source_ref,
            observational_run_intent_ref=persisted_intent_ref,
            source_manifest_sha256=source_manifest_sha256,
            lease_owner=str(job.lease_owner),
            protocol=intent.protocol,
            method_fqn=intent.method_fqn,
            method_version=intent.method_version,
            method_abi_digest=intent.method_abi_digest,
            method_build_digest=intent.method_build_digest,
            resource_policy=expected_resource_policy,
            owned_hte_request_context=intent.owned_hte_request_context,
            search_binding_tenant_id=intent.search_binding_tenant_id,
            search_binding_cell_id=intent.search_binding_cell_id,
            search_binding_admission=search_binding_admission,
            effective_params=dict(intent.resolved_params),
            submitted_params=dict(intent.submitted_params),
            submitted_params_present=intent.submitted_params_present,
            seed=intent.seed,
            resource_policy_ref=intent.resource_policy_ref,
            resource_policy_digest=intent.resource_policy_digest,
            selection_digest=intent.selection_digest(),
            source_access_revalidation_status=_OBSERVATIONAL_SOURCE_ACCESS_STATUS,
            requested_limitations=intent.limitations,
            source_governance=intent.source_governance,
            source_tenant_context=intent.source_tenant_context,
            limits=self._observational_read_limits(),
            derived_tenant_context=source_read_scope.writer_tenant_context,
        )

    def verify_method_registration(
        self,
        admission: MethodExecutionAdmission,
        signature: MethodSignature,
        method_class: type,
    ) -> None:
        """Refuse exact method ABI or class-source drift before input decoding."""
        registration = self._observational_method_registrations.get(admission.method_fqn)
        if (
            type(admission) is not _RuntimeMethodExecutionAdmission
            or registration is None
            or signature.fqn != admission.method_fqn
            or signature.version != admission.method_version
            or signature.abi_digest() != admission.method_abi_digest
            or method_class is not registration.method_class
        ):
            raise ValueError("observational_method_registration_pin_mismatch")
        try:
            self._require_observational_method_resource_profile(
                registration,
                admission.effective_params,
                resource_policy=admission.resource_policy,
            )
        except ValueError as exc:
            raise ValueError("observational_method_resource_profile_pin_mismatch") from exc
        try:
            build_digest = hashlib.sha256(
                inspect.getsource(method_class).encode("utf-8")
            ).hexdigest()
        except (OSError, TypeError) as exc:
            raise ValueError("observational_method_build_not_established") from exc
        if (
            build_digest != admission.method_build_digest
            or build_digest != registration.build_digest
        ):
            raise ValueError("observational_method_build_pin_mismatch")

    def persist_content_admitted_intent(
        self,
        *,
        work: MethodExecutionWork,
        admission: MethodExecutionAdmission,
        submitted_ref: ArtifactRef,
        effective_ref: ArtifactRef,
        contract_target: _ContractCompatibilityTarget,
        method_fqn: str,
        source_protocol: str,
        normalization: str,
        limitations: tuple[str, ...],
        source_governance: ArtifactGovernanceInfo | None,
        source_tenant_context: ArtifactTenantContextInfo | None,
        observed_bytes: int,
        observed_depth: int,
        observed_elements: int,
        observed_manifest_bytes: int,
        observed_manifest_selection_bytes: int,
        observed_manifest_verification_bytes: int,
        observed_payload_bytes: int,
        observed_source_bytes: int,
        payload_integrity_verified: Literal[True],
    ) -> ArtifactRef:
        """Persist only worker-admitted refs and counters before the method dispatches."""
        from polisyos.core.contracts.runtime import (
            ContentAdmittedObservationalRunIntent,
            ObservationalRunIntent,
            _expected_content_admitted_limitations,
            _expected_observational_limitations,
            _expected_observational_normalization,
            _observational_intent_manifest_identity,
        )
        from polisyos.ir.observation import ContractCompatibilityTarget

        if (
            type(admission) is not _RuntimeMethodExecutionAdmission
            or type(contract_target) is not ContractCompatibilityTarget
        ):
            raise ValueError("content_admitted_intent_admission_owner_invalid")
        admission = cast("_RuntimeMethodExecutionAdmission", admission)
        contract_target_id = contract_target.contract_id
        contract_target_fqn = contract_target.contract_fqn
        current = self._control_store.current_execution_job_admission()
        job = current.job
        source_read_scope = _job_source_read_scope(current)
        _require_source_read_owner(self._artifact_store, source_read_scope)
        if admission.derived_tenant_context != source_read_scope.writer_tenant_context:
            raise ValueError("observational_admitted_derived_writer_scope_mismatch")
        if (
            job.job_id != work.job_id
            or job.run_id != work.run_id
            or job.attempt != work.attempt
            or job.state != "running"
            or job.lease_owner != admission.lease_owner
            or not _same_selected_artifact_ref(
                admission.requested_source_ref,
                work.requested_source_ref,
            )
            or not _same_selected_artifact_ref(
                admission.observational_run_intent_ref,
                work.observational_run_intent_ref,
            )
        ):
            raise ControlJobLeaseLostError("content_admitted_intent_live_lease_mismatch")
        _, current_governance, current_tenant_context, current_manifest_sha256 = (
            self._read_observational_source_manifest(
                admission.requested_source_ref,
                expected_sha256=admission.source_manifest_sha256,
                source_scope=source_read_scope,
            )
        )
        if (
            current_governance != admission.source_governance
            or current_tenant_context != admission.source_tenant_context
            or current_manifest_sha256 != admission.source_manifest_sha256
        ):
            raise ValueError("content_admitted_intent_source_manifest_pin_drift")
        _require_supported_candidate_source(
            self._artifact_store,
            source_read_scope,
            current_governance,
            current_tenant_context,
        )
        requested_intent = self._read_bounded_intent_model(
            admission.observational_run_intent_ref,
            model=ObservationalRunIntent,
        )
        expected_normalization = _expected_observational_normalization(source_protocol)
        expected_request_limitations = _expected_observational_limitations(
            source_protocol,
            source_access_revalidation_status=admission.source_access_revalidation_status,
        )
        required_producer_limitations = _expected_content_admitted_limitations(
            source_protocol,
            source_access_revalidation_status=None,
        )
        producer_limitations = tuple(limitations)
        expected_admitted_limitations = _expected_content_admitted_limitations(
            source_protocol,
            source_access_revalidation_status=admission.source_access_revalidation_status,
        )
        if (
            requested_intent.job_id != work.job_id
            or requested_intent.run_id != work.run_id
            or not _same_selected_artifact_ref(
                requested_intent.requested_source_ref,
                admission.requested_source_ref,
            )
            or requested_intent.protocol != admission.protocol
            or requested_intent.source_manifest_sha256 != admission.source_manifest_sha256
            or requested_intent.method_fqn != admission.method_fqn
            or requested_intent.method_version != admission.method_version
            or requested_intent.method_abi_digest != admission.method_abi_digest
            or requested_intent.method_build_digest != admission.method_build_digest
            or not _same_selected_artifact_ref(
                requested_intent.resource_policy_ref,
                admission.resource_policy_ref,
            )
            or requested_intent.resource_policy_digest != admission.resource_policy_digest
            or requested_intent.resource_policy != admission.resource_policy
            or requested_intent.owned_hte_request_context != admission.owned_hte_request_context
            or requested_intent.search_binding_admission != admission.search_binding_admission
            or requested_intent.search_binding_tenant_id != admission.search_binding_tenant_id
            or requested_intent.search_binding_cell_id != admission.search_binding_cell_id
            or requested_intent.contract_target_id != contract_target_id
            or requested_intent.contract_target_fqn != contract_target_fqn
            or requested_intent.selection_digest() != admission.selection_digest
            or requested_intent.limitations != admission.requested_limitations
            or requested_intent.limitations != expected_request_limitations
            or requested_intent.source_access_revalidation_status
            != admission.source_access_revalidation_status
            or admission.source_access_revalidation_status != _OBSERVATIONAL_SOURCE_ACCESS_STATUS
            or not _same_selected_artifact_ref(
                submitted_ref,
                admission.requested_source_ref,
            )
            or method_fqn != admission.method_fqn
            or source_protocol != admission.protocol
            or normalization != expected_normalization
            or len(set(producer_limitations)) != len(producer_limitations)
            or set(producer_limitations) != set(required_producer_limitations)
            or source_governance != admission.source_governance
            or source_tenant_context != admission.source_tenant_context
            or contract_target_id != _OBSERVATIONAL_METHOD_CONTRACT_TARGET_ID
            or contract_target_fqn != _OBSERVATIONAL_METHOD_CONTRACT_TARGET
            or type(observed_manifest_bytes) is not int
            or observed_manifest_bytes < 1
            or observed_manifest_bytes > admission.limits.max_manifest_bytes
            or type(observed_manifest_selection_bytes) is not int
            or observed_manifest_selection_bytes < 0
            or observed_manifest_selection_bytes > admission.limits.max_manifest_bytes
            or observed_manifest_bytes != observed_manifest_selection_bytes
            or type(observed_manifest_verification_bytes) is not int
            or observed_manifest_verification_bytes < 0
            or observed_manifest_verification_bytes > admission.limits.max_manifest_bytes
            or type(observed_payload_bytes) is not int
            or observed_payload_bytes < 0
            or observed_payload_bytes > admission.limits.max_bytes
            or type(observed_source_bytes) is not int
            or observed_source_bytes
            != (
                observed_manifest_selection_bytes
                + observed_manifest_verification_bytes
                + observed_payload_bytes
            )
            or observed_source_bytes
            > (2 * admission.limits.max_manifest_bytes + admission.limits.max_bytes)
            or payload_integrity_verified is not True
            or type(observed_bytes) is not int
            or observed_bytes != observed_payload_bytes
            or observed_bytes > admission.limits.max_bytes
            or type(observed_depth) is not int
            or observed_depth < 0
            or observed_depth > admission.limits.max_depth
            or type(observed_elements) is not int
            or observed_elements < 0
            or observed_elements > admission.limits.max_elements
        ):
            raise ValueError("content_admitted_intent_source_binding_mismatch")
        search_binding_admission = None
        request_context = admission.owned_hte_request_context
        search_binding_ref = (
            request_context.search_uncertainty_task_binding_ref
            if request_context is not None
            else None
        )
        if search_binding_ref is not None:
            execution_scope = current.scope
            if (
                admission.method_fqn not in _OBSERVATIONAL_METHOD_FQN_V2
                or request_context is None
                or admission.search_binding_tenant_id is None
                or admission.search_binding_cell_id is None
                or execution_scope.status != "established"
                or execution_scope.actor_authenticated is not True
                or execution_scope.tenant_id != admission.search_binding_tenant_id
                or execution_scope.cell_id != admission.search_binding_cell_id
                or payload_integrity_verified is not True
                or effective_ref.manifest_profile_sha256 is None
            ):
                raise ValueError("content_admitted_search_scope_or_input_not_established")
            selected_profile_id = admission.resource_policy.method_profile_id
            if type(selected_profile_id) is not str:
                raise ValueError("content_admitted_search_method_profile_not_established")
            search_binding_admission = self._resolve_search_uncertainty_binding(
                binding_ref=search_binding_ref,
                tenant_id=admission.search_binding_tenant_id,
                cell_id=admission.search_binding_cell_id,
                request_context=request_context,
                method_fqn=admission.method_fqn,
                method_version=admission.method_version,
                method_abi_digest=admission.method_abi_digest,
                resolved_params=admission.effective_params,
                seed=admission.seed,
                inference_profile_id=selected_profile_id,
                selected_method_input_ref=effective_ref,
                selected_method_input_content_sha256=effective_ref.artifact_id.hex,
                admitted_snapshot=admission.search_binding_admission,
            )
        intent = ContentAdmittedObservationalRunIntent(
            schema_version=(
                "polisyos.runtime.content_admitted_observational_run_intent.v3"
                if admission.search_binding_admission is not None
                else (
                    "polisyos.runtime.content_admitted_observational_run_intent.v2"
                    if admission.method_fqn in _OBSERVATIONAL_METHOD_FQN_V2
                    else "polisyos.runtime.content_admitted_observational_run_intent.v1"
                )
            ),
            job_id=job.job_id,
            run_id=str(job.run_id or ""),
            attempt=job.attempt,
            requested_intent_ref=admission.observational_run_intent_ref,
            requested_source_ref=admission.requested_source_ref,
            source_manifest_sha256=admission.source_manifest_sha256,
            resource_policy_ref=admission.resource_policy_ref,
            submitted_input_ref=submitted_ref,
            effective_input_ref=effective_ref,
            contract_target_id=contract_target_id,
            contract_target=contract_target_fqn,
            selection_digest=admission.selection_digest,
            source_access_revalidation_status=admission.source_access_revalidation_status,
            method_fqn=method_fqn,
            owned_hte_request_context=admission.owned_hte_request_context,
            search_binding_admission=search_binding_admission,
            search_binding_tenant_id=admission.search_binding_tenant_id,
            search_binding_cell_id=admission.search_binding_cell_id,
            source_protocol=source_protocol,
            normalization=expected_normalization,
            limitations=expected_admitted_limitations,
            source_governance=source_governance,
            source_tenant_context=source_tenant_context,
            observed_manifest_bytes=observed_manifest_bytes,
            observed_manifest_selection_bytes=observed_manifest_selection_bytes,
            observed_manifest_verification_bytes=observed_manifest_verification_bytes,
            observed_payload_bytes=observed_payload_bytes,
            observed_source_bytes=observed_source_bytes,
            payload_integrity_verified=payload_integrity_verified,
            observed_bytes=observed_bytes,
            observed_depth=observed_depth,
            observed_elements=observed_elements,
            resource_policy_digest=admission.resource_policy_digest,
        )
        intent_input_edges = _content_admitted_intent_input_edges(intent)
        ref = self._put_json_artifact_ref(
            intent.artifact_payload(),
            kind="runtime.content_admitted_observational_run_intent",
            schema_name="polisyos.runtime.ContentAdmittedObservationalRunIntent",
            schema_version=_observational_intent_manifest_identity(intent.schema_version)[2],
            governance=source_governance,
            tenant_context=source_read_scope.writer_tenant_context,
            inputs=[ref for ref, _role in intent_input_edges],
            input_roles=tuple(role for _ref, role in intent_input_edges),
        )
        if ref.manifest_profile_sha256 is None:
            raise RuntimeError("content_admitted_intent_profile_not_established")
        return ref

    def resolve_method_metric_projection_store(
        self, *, work: MethodMetricProjectionWorkLike
    ) -> _MethodMetricProjectionArtifactStore | None:
        """Resolve AD01 CAS only for the exact raw graph refs returned by this workflow."""
        source = _RUNTIME_GRAPH_METRIC_SOURCE.get()
        if source is None or (
            source.job_id != work.job_id
            or source.run_id != work.run_id
            or source.attempt != work.attempt
            or not source.lease_owner
            or source.simulation_result_ref != work.simulation_result_ref
            or source.method_execution_bundle_ref != work.method_execution_bundle_ref
            or source.method_metric_binding_set_ref != work.method_metric_binding_set_ref
            or work.method_result_ref is not None
        ):
            raise ValueError("method_metric_projection_source_not_workflow_bound")
        current = self._control_store.current_execution_job_admission()
        job = current.job
        if (
            job.job_id != source.job_id
            or job.run_id != source.run_id
            or job.attempt != source.attempt
            or job.lease_owner != source.lease_owner
            or job.state != "running"
        ):
            raise ControlJobLeaseLostError("method_metric_projection_live_lease_mismatch")
        from polisyos.core.artifacts.protocol import matches_runtime_protocol

        protocol_owner = _configured_core_read_owner(self._artifact_store)
        if not matches_runtime_protocol(
            protocol_owner, _RuntimeMethodMetricProjectionArtifactStore
        ):
            return None
        return protocol_owner

    def persist_pre_output_owned_attempt_anchor(
        self,
        *,
        work: MethodExecutionWork,
        admission: MethodExecutionAdmission,
        prepared: PreparedHTEObservationalInput,
        content_admitted_intent_ref: ArtifactRef,
        method_class: type,
    ) -> OwnedAttemptAnchorDispatchContext:
        """Persist the current fenced worker's pre-output anchor through Core ownership."""
        from polisyos.runtime.http.services.control.owned_attempt_anchor import (
            persist_pre_output_owned_attempt_anchor,
        )

        return persist_pre_output_owned_attempt_anchor(
            service=self,
            work=work,
            admission=admission,
            prepared=prepared,
            content_admitted_intent_ref=content_admitted_intent_ref,
            method_class=method_class,
        )

    def persist_pre_output_hte_input_refusal_anchor(
        self,
        *,
        work: MethodExecutionWork,
        admission: MethodExecutionAdmission,
        refusal: HTEInputPreparationRefusal,
        method_class: type,
    ) -> OwnedAttemptAnchorRef:
        """Persist typed selected-input refusal without inventing admitted inputs."""
        from polisyos.foundry.data_plane import HTEInputPreparationRefusal
        from polisyos.runtime.http.services.control.owned_attempt_anchor import (
            persist_pre_output_hte_input_refusal_anchor,
        )

        if type(refusal) is not HTEInputPreparationRefusal:
            raise TypeError("method_execution_input_refusal_must_be_typed")
        return persist_pre_output_hte_input_refusal_anchor(
            service=self,
            work=work,
            admission=admission,
            refusal=refusal,
            method_class=method_class,
        )

    def resolve_owned_attempt_anchor_association(
        self,
        *,
        anchor_ref: ArtifactRef,
        expected_completed_event_id: int | None = None,
        expected_job_id: str | None = None,
        expected_tenant_id: str | None = None,
        expected_cell_id: str | None | object = _RUN_LIFECYCLE_OWNER_SCOPE_UNSET,
    ) -> OwnedAttemptAnchorAssociation:
        """Resolve an anchor to a current or exact historical completed selection."""
        from polisyos.core.contracts.owned_attempt_anchor import OwnedAttemptAnchorRef
        from polisyos.runtime.http.services.control.owned_attempt_anchor import (
            resolve_owned_attempt_anchor_association,
        )

        if type(anchor_ref) is OwnedAttemptAnchorRef:
            typed_anchor_ref = anchor_ref
        elif type(anchor_ref) is ArtifactRef:
            try:
                typed_anchor_ref = OwnedAttemptAnchorRef.model_validate(
                    anchor_ref.model_dump(mode="python"), strict=True
                )
            except (TypeError, ValueError) as exc:
                raise TypeError("method_execution_owned_anchor_ref_invalid") from exc
        else:
            raise TypeError("method_execution_owned_anchor_ref_invalid")
        if (
            expected_cell_id is not _RUN_LIFECYCLE_OWNER_SCOPE_UNSET
            and expected_cell_id is not None
            and type(expected_cell_id) is not str
        ):
            raise TypeError("method_execution_expected_cell_id_invalid")
        if (
            expected_completed_event_id is None
            and expected_job_id is None
            and expected_tenant_id is None
            and expected_cell_id is _RUN_LIFECYCLE_OWNER_SCOPE_UNSET
        ):
            return resolve_owned_attempt_anchor_association(
                service=self,
                anchor_ref=typed_anchor_ref,
            )
        if expected_cell_id is _RUN_LIFECYCLE_OWNER_SCOPE_UNSET:
            return resolve_owned_attempt_anchor_association(
                service=self,
                anchor_ref=typed_anchor_ref,
                expected_completed_event_id=expected_completed_event_id,
                expected_job_id=expected_job_id,
                expected_tenant_id=expected_tenant_id,
            )
        return resolve_owned_attempt_anchor_association(
            service=self,
            anchor_ref=typed_anchor_ref,
            expected_completed_event_id=expected_completed_event_id,
            expected_job_id=expected_job_id,
            expected_tenant_id=expected_tenant_id,
            expected_cell_id=expected_cell_id,
        )

    def resolve_historical_search_uncertainty_task_binding(
        self,
        *,
        binding_ref: ArtifactRef,
        owner_association: SearchOwnedAttemptAssociation,
    ) -> SearchUncertaintyTaskBindingResolution:
        """Reconcile an admitted Search binding to its immutable Runtime attempt.

        The Search owner proves the binding's own ticket history and dependency
        closure. Runtime independently binds that historical result to the
        selected anchor, content-admitted intent, exact method/source request,
        and the Search admission snapshot written before dispatch.
        """
        from polisyos.core.artifacts import (
            read_core_json_artifact_bounded,
            validate_core_model_bounded_read,
        )
        from polisyos.core.contracts.owned_attempt_anchor import (
            OwnedAttemptAnchor,
            OwnedAttemptAnchorAssociation,
        )
        from polisyos.core.contracts.runtime import (
            ContentAdmittedObservationalRunIntent,
            ObservationalRunIntent,
            SearchUncertaintyTaskAdmissionSnapshot,
        )
        from polisyos.runtime.http.services.control.owned_attempt_anchor import (
            _require_full_profile_ref,
            _same_request_context,
        )
        from polisyos.scientist.methods.search.uncertainty import (
            SearchUncertaintyHTERequestProjection,
            SearchUncertaintyTaskBinding,
            SearchUncertaintyTaskBindingResolution,
            resolve_historical_search_uncertainty_task_binding,
        )

        binding_ref = _require_full_profile_ref(
            binding_ref,
            code="runtime_historical_search_binding_owner_selection_invalid",
        )
        if (
            binding_ref.kind != "scientist.search.uncertainty_task_binding"
            or binding_ref.media_type != "application/json"
            or binding_ref.manifest_profile_sha256 is None
            or type(owner_association) is not OwnedAttemptAnchorAssociation
            or not _same_selected_artifact_ref(
                owner_association.search_uncertainty_task_binding_ref,
                binding_ref,
            )
            or owner_association.anchor_ref.manifest_profile_sha256 is None
        ):
            raise ValueError("runtime_historical_search_binding_owner_selection_invalid")

        resolution = resolve_historical_search_uncertainty_task_binding(
            store=self._require_search_uncertainty_store(),
            binding_ref=binding_ref,
            owner_association=owner_association,
        )
        if (
            type(resolution) is not SearchUncertaintyTaskBindingResolution
            or resolution.schema_version != "1.0"
            or resolution.resolution_status != "historical"
            or resolution.closure_status != "recomputed"
            or not _same_selected_artifact_ref(resolution.binding_ref, binding_ref)
            or type(resolution.binding) is not SearchUncertaintyTaskBinding
            or resolution.binding_content_sha256 != binding_ref.artifact_id.hex
            or not resolution.tenant_id
            or not resolution.cell_id
        ):
            raise ValueError("runtime_historical_search_binding_resolution_invalid")

        limits = self._observational_read_limits()
        selected_anchor_ref = _require_full_profile_ref(
            owner_association.anchor_ref,
            code="runtime_historical_search_anchor_profile_invalid",
        )
        bounded_anchor = read_core_json_artifact_bounded(
            self._require_core_bounded_member_reader(limits=limits),
            selected_anchor_ref,
            limits=limits,
        )
        if (
            not _same_selected_artifact_ref(
                bounded_anchor.effective_ref,
                selected_anchor_ref,
            )
            or bounded_anchor.manifest.kind != "runtime.owned_attempt_anchor"
            or bounded_anchor.manifest.media_type != "application/json"
            or bounded_anchor.manifest.artifact_schema
            != SchemaInfo(name="polisyos.runtime.OwnedAttemptAnchor", version="1.0")
        ):
            raise ValueError("runtime_historical_search_anchor_profile_invalid")
        try:
            anchor = validate_core_model_bounded_read(
                OwnedAttemptAnchor,
                bounded_anchor,
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("runtime_historical_search_anchor_payload_invalid") from exc
        if (
            not _same_selected_artifact_ref(
                anchor.request_context.search_uncertainty_task_binding_ref,
                binding_ref,
            )
            or anchor.job_id != owner_association.job_id
            or anchor.run_id != owner_association.run_id
            or anchor.attempt != owner_association.attempt
            or not anchor.cell_id
            or anchor.tenant_id != resolution.tenant_id
            or anchor.cell_id != resolution.cell_id
            or anchor.input_admission.admission_status != "input_admitted"
            or not _same_selected_artifact_ref(
                anchor.effective_input_ref,
                owner_association.source_data_ref,
            )
        ):
            raise ValueError("runtime_historical_search_anchor_binding_mismatch")

        content_intent_ref = anchor.content_admitted_intent_ref
        try:
            content_intent = self._read_bounded_intent_model(
                content_intent_ref,
                model=ContentAdmittedObservationalRunIntent,
            )
            requested_intent = self._read_bounded_intent_model(
                content_intent.requested_intent_ref,
                model=ObservationalRunIntent,
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("runtime_historical_search_intents_invalid") from exc
        snapshot = content_intent.search_binding_admission
        binding = resolution.binding
        if type(snapshot) is not SearchUncertaintyTaskAdmissionSnapshot:
            raise ValueError("runtime_historical_search_admission_snapshot_missing")

        request_context = anchor.request_context
        request_projection_payload: dict[str, object] = {
            "estimand": request_context.request_estimand,
            "target_scope": request_context.request_target_scope,
            "outcome_variable_id": request_context.outcome_variable_id,
            "treatment_variable_id": request_context.treatment_variable_id,
            "control_value": request_context.control_value,
            "treated_value": request_context.treated_value,
            "alpha": request_context.requested_alpha,
        }
        if request_context.requested_guarantee_status == "declared":
            request_projection_payload["requested_guarantee"] = request_context.requested_guarantee
        request_projection = SearchUncertaintyHTERequestProjection.model_validate(
            request_projection_payload
        )
        params_bytes = json.dumps(
            dict(requested_intent.resolved_params),
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        params_sha256 = hashlib.sha256(params_bytes).hexdigest()
        if (
            resolution.owner_revision != binding.owner_revision
            or resolution.projection_revision != binding.projection_revision
            or not _same_selected_artifact_ref(
                resolution.projection_ref,
                binding.source_projection_ref,
            )
        ):
            raise ValueError("runtime_historical_search_binding_revision_mismatch")
        expected_snapshot_values = (
            (snapshot.binding_ref, binding_ref),
            (snapshot.binding_content_sha256, resolution.binding_content_sha256),
            (snapshot.ticket_id, resolution.ticket_id),
            (snapshot.ticket_generation, resolution.ticket_generation),
            (snapshot.owner_revision, resolution.owner_revision),
            (snapshot.projection_revision, resolution.projection_revision),
            (snapshot.projection_ref, resolution.projection_ref),
            (snapshot.task_admission_ref, resolution.task_admission_ref),
            (snapshot.task_epoch_ref, resolution.task_epoch_ref),
            (snapshot.owner_context_ref, resolution.owner_context_ref),
            (snapshot.basis_ref, resolution.basis_ref),
            (snapshot.dependency_inventory_ref, resolution.dependency_inventory_ref),
            (
                snapshot.dependency_inventory_sha256,
                resolution.dependency_inventory_sha256,
            ),
            (snapshot.source_projection_ref, resolution.source_projection_ref),
            (snapshot.tenant_id, resolution.tenant_id),
            (snapshot.cell_id, resolution.cell_id),
            (snapshot.selected_method_fqn, anchor.method_fqn),
            (snapshot.selected_method_abi_version, anchor.method_version),
            (snapshot.selected_method_abi_digest, anchor.method_abi_digest),
            (snapshot.selected_method_params, requested_intent.resolved_params),
            (snapshot.selected_method_params_sha256, params_sha256),
            (snapshot.selected_method_seed, requested_intent.seed),
            (
                snapshot.selected_inference_profile_id,
                anchor.resource_policy_method_profile_id,
            ),
            (snapshot.selected_method_input_ref, anchor.effective_input_ref),
            (
                snapshot.selected_method_input_content_sha256,
                anchor.effective_input_ref.artifact_id.hex,
            ),
        )
        if (
            content_intent.job_id != anchor.job_id
            or content_intent.run_id != anchor.run_id
            or content_intent.attempt != anchor.attempt
            or content_intent.method_fqn != anchor.method_fqn
            or not _same_selected_artifact_ref(
                content_intent.resource_policy_ref,
                anchor.resource_policy_ref,
            )
            or not _same_request_context(
                content_intent.owned_hte_request_context,
                requested_intent.owned_hte_request_context,
            )
            or not _same_selected_artifact_ref(
                content_intent.requested_intent_ref,
                anchor.observational_run_intent_ref,
            )
            or not _same_selected_artifact_ref(
                content_intent.effective_input_ref,
                anchor.effective_input_ref,
            )
            or content_intent.search_binding_tenant_id != anchor.tenant_id
            or content_intent.search_binding_cell_id != anchor.cell_id
            or not _same_request_context(
                requested_intent.owned_hte_request_context,
                request_context,
            )
            or binding.request_projection != request_projection
            or binding.selected_method_fqn != anchor.method_fqn
            or binding.selected_method_abi_version != anchor.method_version
            or binding.selected_method_abi_digest != anchor.method_abi_digest
            or binding.selected_method_params != requested_intent.resolved_params
            or binding.selected_method_params_sha256 != params_sha256
            or binding.selected_method_seed != requested_intent.seed
            or binding.selected_inference_profile_id != anchor.resource_policy_method_profile_id
            or not _same_selected_artifact_ref(
                binding.selected_method_input_ref,
                anchor.effective_input_ref,
            )
            or binding.selected_method_input_content_sha256
            != anchor.effective_input_ref.artifact_id.hex
            or resolution.selected_method_fqn != anchor.method_fqn
            or resolution.selected_method_abi_version != anchor.method_version
            or resolution.selected_method_abi_digest != anchor.method_abi_digest
            or resolution.selected_method_params != requested_intent.resolved_params
            or resolution.selected_method_params_sha256 != params_sha256
            or resolution.selected_method_seed != requested_intent.seed
            or resolution.selected_inference_profile_id != anchor.resource_policy_method_profile_id
            or not _same_selected_artifact_ref(
                resolution.selected_method_input_ref,
                anchor.effective_input_ref,
            )
            or resolution.selected_method_input_content_sha256
            != anchor.effective_input_ref.artifact_id.hex
            or any(
                not _same_selected_reference_or_value(left, right)
                for left, right in expected_snapshot_values
            )
        ):
            raise ValueError("runtime_historical_search_snapshot_binding_mismatch")
        return resolution

    def resolve_historical_completed_method_execution(
        self,
        *,
        job_id: str,
        completed_event_id: int,
        tenant_id: str,
        cell_id: str | None,
    ) -> OwnedAttemptAnchorAssociation | None:
        """Resolve one exact owner-selected @2 HTE completion for Search receipt.

        This history reader is keyed by the immutable event and matching Search
        outbox row. It deliberately does not require that the attempt still be
        the current run winner, so a delayed durable delivery remains provable
        after a newer attempt supersedes it.
        """
        from pydantic import TypeAdapter

        from polisyos.core.contracts.owned_attempt_anchor import (
            OwnedAttemptAnchorAssociation,
            OwnedAttemptAnchorRef,
        )
        from polisyos.core.contracts.runtime import (
            DirectMethodExecutionSelection,
            RuntimeSearchHTECompletionDeliveryV1,
            _validate_method_execution_selection_wire_payload,
            _validate_strict_json_wire_payload,
        )
        from polisyos.runtime.http.services.control.owned_attempt_anchor import (
            resolve_owned_attempt_anchor_association,
        )
        from polisyos.runtime.http.services.control_plane_store import (
            _control_job_execution_scope_from_event,
        )

        if (
            not isinstance(job_id, str)
            or not job_id
            or type(completed_event_id) is not int
            or completed_event_id < 1
            or not isinstance(tenant_id, str)
            or not tenant_id
        ):
            return None
        try:
            event = self._control_store.get_job_lifecycle_event_record(
                job_id=job_id,
                event_id=completed_event_id,
                expected_event_type="job_completed",
            )
            record = self._control_store.get_job(job_id)
            created_event = self._control_store._get_job_created_source_event_record(job_id)
            delivery_record = self._control_store.get_search_hte_completion_outbox_event(
                job_id=job_id,
                completed_event_id=completed_event_id,
            )
        except OSError, RuntimeError, TypeError, ValueError:
            return None
        if (
            record is None
            or record.job_id != job_id
            or record.kind != "workflow_run"
            or record.run_id is None
            or delivery_record is None
            or delivery_record.topic != "control.search.hte_completed"
            or delivery_record.job_id != job_id
            or delivery_record.run_id != record.run_id
            or created_event.job_id != job_id
            or created_event.event_type != "job_created"
            or event.job_id != job_id
            or event.event_type != "job_completed"
            or event.payload.get("state") != "completed"
        ):
            return None
        try:
            delivery = _validate_strict_json_wire_payload(
                delivery_record.payload,
                TypeAdapter(RuntimeSearchHTECompletionDeliveryV1),
                invalid_code="search_hte_outbox_payload_invalid",
            )
            selection_payload = event.payload.get("method_execution_selection")
            selection = _validate_method_execution_selection_wire_payload(selection_payload)
        except TypeError, ValueError:
            return None

        def same_selected_ref(left: object, right: object) -> bool:
            """Compare complete selected ArtifactRef identity across DTO subclasses."""
            return _same_selected_artifact_ref(left, right)

        def same_optional_selected_ref(
            left: object,
            right: object,
            *,
            absence_is_valid_for_selected_kind: bool,
        ) -> bool:
            """Compare a typed optional ref, permitting only valid selected-kind absence."""
            return _same_optional_selected_artifact_ref_for_kind(
                left,
                right,
                absence_is_valid_for_selected_kind=absence_is_valid_for_selected_kind,
            )

        if (
            type(selection) is not DirectMethodExecutionSelection
            or selection.method_version != "2.0.0"
            or selection.hte is None
            or selection.owned_attempt_anchor_ref is None
            or not same_selected_ref(
                selection.hte.search_uncertainty_task_binding_ref,
                delivery.search_uncertainty_task_binding_ref,
            )
            or delivery.job_id != job_id
            or delivery.run_id != selection.run_id
            or delivery.attempt != selection.attempt
            or delivery.completed_event_id != event.event_id
            or delivery.completed_event_payload_sha256 != event.payload_sha256
            or event.payload.get("attempt") != selection.attempt
            or type(event.payload.get("attempt")) is not int
            or record.run_id != selection.run_id
            or type(record.attempt) is not int
            or record.attempt < selection.attempt
        ):
            return None
        expected_event_key = f"{job_id}:job_completed:{event.event_id}"
        if delivery_record.event_key != expected_event_key:
            return None
        scope = _control_job_execution_scope_from_event(created_event.payload)
        if (
            scope.status != "established"
            or scope.tenant_id != tenant_id
            or scope.cell_id != cell_id
            or created_event.payload.get("run_id") != selection.run_id
            or created_event.payload.get("job_kind") != "workflow_run"
        ):
            return None
        try:
            anchor_ref = OwnedAttemptAnchorRef.model_validate(
                selection.owned_attempt_anchor_ref,
                strict=True,
            )
            association = resolve_owned_attempt_anchor_association(
                service=self,
                anchor_ref=anchor_ref,
                expected_completed_event_id=event.event_id,
                expected_job_id=job_id,
                expected_tenant_id=tenant_id,
                expected_cell_id=cell_id,
            )
        except OSError, RuntimeError, TypeError, ValueError:
            return None
        if (
            type(association) is not OwnedAttemptAnchorAssociation
            or association.job_id != selection.job_id
            or association.run_id != selection.run_id
            or association.attempt != selection.attempt
            or association.job_completed_event.event_id != event.event_id
            or association.job_completed_event.payload_sha256 != event.payload_sha256
            or not same_selected_ref(association.anchor_ref, anchor_ref)
            or association.outcome_kind != selection.hte.kind
            or not same_selected_ref(association.outcome_ref, selection.hte.hte_outcome_ref)
            or not same_selected_ref(association.source_data_ref, selection.hte.source_data_ref)
            or not same_selected_ref(association.method_result_ref, selection.method_result_ref)
            or not same_selected_ref(association.method_evidence_ref, selection.method_evidence_ref)
            or not same_optional_selected_ref(
                association.point_result_ref,
                selection.hte.point_result_ref,
                absence_is_valid_for_selected_kind=selection.hte.kind != "point_estimate",
            )
            or not same_optional_selected_ref(
                association.hte_result_ref,
                selection.hte.hte_result_ref,
                absence_is_valid_for_selected_kind=selection.hte.kind != "interval_estimate",
            )
            or not same_optional_selected_ref(
                association.inference_basis_ref,
                selection.hte.inference_basis_ref,
                absence_is_valid_for_selected_kind=selection.hte.kind != "interval_estimate",
            )
            or not same_optional_selected_ref(
                association.refusal_diagnostic_ref,
                selection.hte.refusal_diagnostic_ref,
                absence_is_valid_for_selected_kind=selection.hte.kind != "refusal",
            )
            or not same_optional_selected_ref(
                association.invocation_basis_ref,
                selection.invocation_basis_ref,
                absence_is_valid_for_selected_kind=selection.invocation_basis_ref is None,
            )
            or not same_selected_ref(
                association.search_uncertainty_task_binding_ref,
                selection.hte.search_uncertainty_task_binding_ref,
            )
            or not same_optional_selected_ref(
                association.materialization_binding_ref,
                selection.hte.materialization_binding_ref,
                absence_is_valid_for_selected_kind=(
                    selection.hte.resource_evidence.owner_policy_revision != "r5"
                ),
            )
        ):
            return None
        return association

    def resolve_owned_attempt_anchor_refusal_association(
        self,
        *,
        anchor_ref: OwnedAttemptAnchorRef,
    ) -> OwnedAttemptAnchorRefusalAssociation:
        """Resolve only a typed refusal anchor selected by the current failed owner event."""
        from polisyos.core.contracts.owned_attempt_anchor import OwnedAttemptAnchorRef
        from polisyos.runtime.http.services.control.owned_attempt_anchor import (
            resolve_owned_attempt_anchor_refusal_association,
        )

        if type(anchor_ref) is not OwnedAttemptAnchorRef:
            raise TypeError("method_execution_owned_anchor_ref_invalid")
        return resolve_owned_attempt_anchor_refusal_association(
            service=self,
            anchor_ref=anchor_ref,
        )

    def resolve_owned_attempt_anchor_projection_association(
        self,
        *,
        run_id: str,
        expected_job_id: str,
        tenant_id: str,
        cell_id: str | None,
    ) -> _OwnedAttemptAnchorProjectionAssociation:
        """Reconcile the bounded, worker-admitted summary to the current owner row.

        Unlike the assessment-command association, this path does not load method
        outputs or numerical arrays. The helper re-reads the selected owner row,
        completion event, intent lineage, and profiled manifests only.
        """
        from polisyos.runtime.http.services.control.owned_attempt_anchor import (
            resolve_owned_attempt_anchor_projection_association,
        )

        return resolve_owned_attempt_anchor_projection_association(
            service=self,
            run_id=run_id,
            expected_job_id=expected_job_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )

    def _validate_direct_method_execution_selection_artifacts(
        self,
        selection: _DirectMethodExecutionSelection,
        *,
        source_scope: _ObservationalSourceReadScope | None = None,
    ) -> None:
        """Bind the selected refs to their exact bounded producer manifests."""
        _validate_direct_method_execution_selection_artifacts(
            store=self._require_core_bounded_member_reader(
                limits=self._observational_read_limits()
            ),
            selection=selection,
            limits=self._observational_read_limits(),
            source_scope=source_scope,
        )

    def _is_observational_method_job(self, payload: Mapping[str, Any]) -> bool:
        """Return whether this persisted job payload selected the direct method path."""
        return _OBSERVATIONAL_METHOD_INTENT_PAYLOAD_KEY in payload

    def _has_observational_method_job_selection(
        self,
        *,
        job: ControlJobRecord,
        payload: Mapping[str, Any],
    ) -> bool:
        """Check both immutable creation selection and the current payload marker."""
        if job.kind != "workflow_run":
            return False
        created_event = self._control_store.get_job_created_event_payload(job.job_id)
        return (
            isinstance(created_event, Mapping)
            and _OBSERVATIONAL_METHOD_INTENT_PAYLOAD_KEY in created_event
        ) or self._is_observational_method_job(payload)

    def _read_validated_observational_method_job_intent(
        self,
        *,
        job: ControlJobRecord,
        payload: Mapping[str, Any],
    ) -> tuple[ArtifactRef, ArtifactRef, str, _ObservationalRunIntent]:
        """Resolve the immutable creation-time selection before selecting work refs."""
        from polisyos.core.contracts.runtime import ObservationalRunIntent

        marker = payload.get(_OBSERVATIONAL_METHOD_INTENT_PAYLOAD_KEY)
        if not isinstance(marker, Mapping):
            raise ValueError("observational_method_job_marker_invalid")
        try:
            created_event = self._control_store.get_job_created_event_payload(job.job_id)
        except (RuntimeError, TypeError, ValueError) as exc:
            raise ValueError("observational_method_job_creation_event_unavailable") from exc
        if (
            created_event.get("job_id") != job.job_id
            or created_event.get("run_id") != job.run_id
            or created_event.get("job_kind") != "workflow_run"
            or created_event.get("payload_ref") != job.payload_ref
        ):
            raise ValueError("observational_method_job_creation_event_binding_mismatch")
        created_marker = created_event.get(_OBSERVATIONAL_METHOD_INTENT_PAYLOAD_KEY)
        if not isinstance(created_marker, Mapping):
            raise ValueError("observational_method_job_creation_marker_missing")
        try:
            payload_projection = json.dumps(
                dict(marker),
                ensure_ascii=False,
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            created_projection = json.dumps(
                dict(created_marker),
                ensure_ascii=False,
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("observational_method_job_marker_malformed") from exc
        if payload_projection != created_projection:
            raise ValueError("observational_method_job_payload_selection_not_creation_bound")
        try:
            requested_source_ref = ArtifactRef.model_validate(
                created_marker["requested_source_ref"], strict=True
            )
            intent_ref = ArtifactRef.model_validate(
                created_marker["observational_run_intent_ref"], strict=True
            )
            selection_digest = created_marker["observational_selection_digest"]
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("observational_method_job_marker_invalid") from exc
        if (
            requested_source_ref.manifest_profile_sha256 is None
            or intent_ref.manifest_profile_sha256 is None
        ):
            raise ValueError("observational_method_job_marker_profile_missing")

        requested_intent = self._read_bounded_intent_model(
            intent_ref,
            model=ObservationalRunIntent,
        )
        if (
            requested_intent.job_id != job.job_id
            or requested_intent.run_id != str(job.run_id or "")
            or not _same_selected_artifact_ref(
                requested_source_ref,
                requested_intent.requested_source_ref,
            )
            or type(selection_digest) is not str
            or selection_digest != requested_intent.selection_digest()
        ):
            raise ValueError("observational_method_job_selection_or_intent_binding_mismatch")
        return (
            requested_intent.requested_source_ref,
            intent_ref,
            selection_digest,
            requested_intent,
        )

    def _complete_observational_method_control_job(
        self,
        *,
        job: ControlJobRecord,
        payload: Mapping[str, Any],
        capability_manifest_ref: str,
        execution_scope: ControlJobExecutionScope,
        core_run_id: str,
        core_run_context: run.RunContext,
    ) -> None:
        """Dispatch one refs-only method work item and atomically publish its selection."""
        from polisyos.core.contracts.runtime import (
            ContentAdmittedObservationalRunIntent,
            DirectMethodExecutionSelection,
            MethodExecutionCandidateOutcome,
            MethodExecutionPosteriorSummaryRef,
            _expected_content_admitted_limitations,
        )
        from polisyos.scientist.compute.runner import (
            MethodExecutionInputRefusalOutcome,
            MethodExecutionWork,
        )

        source_read_scope = _job_source_read_scope(
            self._control_store.current_execution_job_admission()
        )
        _require_source_read_owner(self._artifact_store, source_read_scope)
        (
            requested_source_ref,
            intent_ref,
            selection_digest,
            requested_intent,
        ) = self._read_validated_observational_method_job_intent(job=job, payload=payload)
        wait_policy = requested_intent.resource_policy.method_execution_wait_policy
        if (
            wait_policy is None
            or wait_policy.producer_key != "runtime.observational_method_execution"
            or wait_policy.retry_ceiling != 0
        ):
            raise ValueError("observational_method_job_selection_or_wait_policy_invalid")
        work = MethodExecutionWork(
            job_id=job.job_id,
            run_id=str(job.run_id or ""),
            attempt=job.attempt,
            requested_source_ref=requested_source_ref,
            observational_run_intent_ref=intent_ref,
        )
        try:
            handle = self._method_backend.submit_method_execution_work(work)
        except Exception as exc:
            raise wrap_shared_execution_exception(exc, wait_policy) from None
        completion = cast("Any", wait_for_shared_execution(handle, wait_policy))
        outcome = cast("Any", require_shared_execution_value(completion, wait_policy))
        if type(outcome) is MethodExecutionInputRefusalOutcome:
            raise ControlProducerExecutionError(
                resolution=wait_policy,
                exception_type=("polisyos.foundry.data_plane.bindings.HTEInputPreparationRefusal"),
                code="observational_input_refused",
                retryable=False,
                input_refusal_anchor_ref=outcome.anchor_ref,
            ) from None
        admitted_intent = self._read_bounded_intent_model(
            outcome.content_admitted_intent_ref,
            model=ContentAdmittedObservationalRunIntent,
        )
        producer_limitations = _expected_content_admitted_limitations(
            outcome.source_protocol,
            source_access_revalidation_status=None,
        )
        registration = self._observational_method_registrations.get(outcome.method_fqn)
        if (
            registration is None
            or outcome.job_id != job.job_id
            or outcome.run_id != str(job.run_id or "")
            or outcome.attempt != job.attempt
            or not _same_selected_artifact_ref(
                outcome.requested_source_ref,
                requested_source_ref,
            )
            or not _same_selected_artifact_ref(
                outcome.observational_run_intent_ref,
                intent_ref,
            )
            or outcome.method_fqn != registration.signature.fqn
            or outcome.method_version != registration.signature.version
            or outcome.method_abi_digest != registration.signature.abi_digest()
            or outcome.method_build_digest != registration.build_digest
            or not _same_selected_artifact_ref(
                outcome.resource_policy_ref,
                requested_intent.resource_policy_ref,
            )
            or not _same_selected_artifact_ref(
                outcome.resource_policy_ref,
                admitted_intent.resource_policy_ref,
            )
            or outcome.resource_policy_digest != admitted_intent.resource_policy_digest
            or (
                outcome.method_version == "2.0.0"
                and (
                    outcome.candidate_outcome is not None
                    or outcome.owned_attempt_anchor_ref is None
                    or outcome.hte_outcome_ref is None
                    or outcome.hte_summary is None
                )
            )
            or (
                outcome.method_version != "2.0.0"
                and type(outcome.candidate_outcome) is not MethodExecutionCandidateOutcome
            )
            or admitted_intent.job_id != outcome.job_id
            or admitted_intent.run_id != outcome.run_id
            or admitted_intent.attempt != outcome.attempt
            or not _same_selected_artifact_ref(
                admitted_intent.requested_intent_ref,
                outcome.observational_run_intent_ref,
            )
            or not _same_selected_artifact_ref(
                admitted_intent.requested_source_ref,
                outcome.requested_source_ref,
            )
            or not _same_optional_selected_artifact_ref(
                admitted_intent.submitted_input_ref,
                outcome.submitted_input_ref,
            )
            or not _same_optional_selected_artifact_ref(
                admitted_intent.effective_input_ref,
                outcome.effective_input_ref,
            )
            or admitted_intent.selection_digest != selection_digest
            or admitted_intent.contract_target_id != _OBSERVATIONAL_METHOD_CONTRACT_TARGET_ID
            or admitted_intent.contract_target != _OBSERVATIONAL_METHOD_CONTRACT_TARGET
            or admitted_intent.method_fqn != outcome.method_fqn
            or admitted_intent.owned_hte_request_context
            != requested_intent.owned_hte_request_context
            or admitted_intent.source_protocol != outcome.source_protocol
            or admitted_intent.normalization != outcome.normalization
            or outcome.limitations != producer_limitations
            or admitted_intent.limitations
            != _expected_content_admitted_limitations(
                outcome.source_protocol,
                source_access_revalidation_status=_OBSERVATIONAL_SOURCE_ACCESS_STATUS,
            )
            or admitted_intent.source_access_revalidation_status
            != _OBSERVATIONAL_SOURCE_ACCESS_STATUS
        ):
            raise ValueError("observational_method_execution_outcome_binding_mismatch")
        posterior_refs = tuple(
            MethodExecutionPosteriorSummaryRef(
                point_role=summary.point_role,
                ref=summary.ref,
            )
            for summary in outcome.posterior_summary_refs
        )
        selection = DirectMethodExecutionSelection(
            job_id=job.job_id,
            run_id=str(job.run_id or ""),
            attempt=job.attempt,
            requested_source_ref=outcome.requested_source_ref,
            observational_run_intent_ref=outcome.observational_run_intent_ref,
            content_admitted_intent_ref=outcome.content_admitted_intent_ref,
            resource_policy_ref=outcome.resource_policy_ref,
            submitted_input_ref=outcome.submitted_input_ref,
            effective_input_ref=outcome.effective_input_ref,
            method_result_ref=outcome.method_result_ref,
            method_evidence_ref=outcome.method_evidence_ref,
            contract_target_id=admitted_intent.contract_target_id,
            contract_target=admitted_intent.contract_target,
            selection_digest=admitted_intent.selection_digest,
            source_access_revalidation_status=admitted_intent.source_access_revalidation_status,
            method_fqn=outcome.method_fqn,
            method_version=outcome.method_version,
            method_abi_digest=outcome.method_abi_digest,
            method_build_digest=outcome.method_build_digest,
            method_build_digest_scope=outcome.method_build_digest_scope,
            resource_policy_digest=outcome.resource_policy_digest,
            source_protocol=outcome.source_protocol,
            normalization=admitted_intent.normalization,
            limitations=admitted_intent.limitations,
            method_dispatch_binding_status=(
                outcome.method_dispatch_binding_status
                if outcome.method_dispatch_binding_status in {"recomputed", "not_established"}
                else "not_established"
            ),
            candidate_outcome=outcome.candidate_outcome,
            posterior_summary_refs=posterior_refs,
            owned_attempt_anchor_ref=outcome.owned_attempt_anchor_ref,
            hte_outcome_ref=outcome.hte_outcome_ref,
            point_result_ref=outcome.point_result_ref,
            hte_result_ref=outcome.hte_result_ref,
            inference_basis_ref=outcome.inference_basis_ref,
            refusal_diagnostic_ref=outcome.refusal_diagnostic_ref,
            invocation_basis_ref=outcome.invocation_basis_ref,
            owned_hte_request_context=admitted_intent.owned_hte_request_context,
            hte=outcome.hte_summary,
        )
        self._validate_direct_method_execution_selection_artifacts(
            selection,
            source_scope=_job_source_read_scope(
                self._control_store.current_execution_job_admission()
            ),
        )
        core_output_candidates = [
            selection.method_result_ref,
            selection.method_evidence_ref,
            selection.hte_outcome_ref,
            selection.point_result_ref,
            selection.hte_result_ref,
            selection.inference_basis_ref,
            selection.refusal_diagnostic_ref,
            selection.invocation_basis_ref,
            *(summary.ref for summary in selection.posterior_summary_refs),
        ]
        core_outputs: list[ArtifactRef] = []
        seen_output_keys: set[tuple[str, str, str, str | None]] = set()
        for reference in core_output_candidates:
            if reference is None:
                continue
            if not isinstance(reference, ArtifactRef):
                raise ValueError("observational_method_core_output_ref_invalid")
            identity_key = artifact_ref_identity_key(reference)
            if identity_key not in seen_output_keys:
                seen_output_keys.add(identity_key)
                core_outputs.append(reference)
        if not core_outputs:
            raise ValueError("observational_method_core_outputs_not_established")
        core_manifest_ref = self._finish_generation_run_context(
            job=job,
            execution_scope=execution_scope,
            core_run_id=core_run_id,
            context=core_run_context,
            outputs=core_outputs,
            status="ok",
        )
        progress = {
            "state": "completed",
            "phase": "direct_method_execution",
            "runtime_state": "candidate_only",
            "authority_path": "direct_method_candidate",
            "authority_result": "candidate_only",
            "run_id": job.run_id,
            "job_id": job.job_id,
            "attempt": job.attempt,
            "method_fqn": outcome.method_fqn,
            "method_version": outcome.method_version,
            "observational_selection_digest": selection.selection_digest,
            "method_execution_wait_policy": wait_policy.model_dump(mode="json"),
            "limitations": list(selection.limitations),
            "core_terminal_status": "ok",
            **self._core_run_progress_fields(
                job=job,
                core_run_id=core_run_id,
                manifest_ref=core_manifest_ref,
            ),
        }
        self._control_store.complete_job(
            job_id=job.job_id,
            run_id=job.run_id,
            capability_manifest_ref=capability_manifest_ref,
            progress=progress,
            method_execution_selection=selection,
            expected_lease_owner=job.lease_owner,
            expected_attempt=job.attempt,
        )
        terminal_record = self._control_store.get_job(job.job_id)
        terminal_state = terminal_record.state if terminal_record is not None else "completed"
        self._emit_runtime_diagnostic_event(
            execution_scope=execution_scope,
            job_id=job.job_id,
            run_id=job.run_id,
            execution_profile=job.effective_execution_profile,
            phase="job_execution",
            event_type="polisyos.runtime.diagnostic.phase_transition.v1",
            state_before="running",
            state_after=terminal_state,
            payload=dict(payload),
            event_payload={
                "job_kind": job.kind,
                "method_execution": "direct_candidate",
            },
            blocking_status="blocking" if terminal_state == "failed" else None,
        )

    @staticmethod
    def _selected_graph_source_refs(
        graph_output_refs: _ScientistGraphOutputRefs,
        *,
        job: ControlJobRecord,
        producer_receipt: _RuntimeGraphProducerReceipt | None,
    ) -> tuple[ArtifactRef, ArtifactRef, ArtifactRef] | None:
        """Require the final state tuple to equal an actual scoped ExecuteResult."""
        return _selected_graph_source_refs_from_receipt(
            graph_output_refs=graph_output_refs,
            receipt=producer_receipt,
            job_id=job.job_id,
            run_id=str(job.run_id or ""),
            attempt=job.attempt,
            lease_owner=job.lease_owner,
        )

    def _submit_graph_metric_projection(
        self,
        *,
        job: ControlJobRecord,
        source_refs: tuple[ArtifactRef, ArtifactRef, ArtifactRef],
    ) -> tuple[
        _VerifiedMethodMetricProjectionAdmissionProtocol | None,
        dict[str, object] | None,
    ]:
        """Run the AD01 fixed refs-only task bound to the exact final-state tuple."""
        from polisyos.scientist.compute.runner import (
            MethodMetricProjectionWork,
        )

        simulation_ref, bundle_ref, binding_ref = source_refs
        source = _RuntimeGraphMetricSource(
            job_id=job.job_id,
            run_id=str(job.run_id or ""),
            attempt=job.attempt,
            lease_owner=str(job.lease_owner or ""),
            simulation_result_ref=simulation_ref,
            method_execution_bundle_ref=bundle_ref,
            method_metric_binding_set_ref=binding_ref,
        )
        token = _RUNTIME_GRAPH_METRIC_SOURCE.set(source)
        try:
            work = MethodMetricProjectionWork(
                job_id=source.job_id,
                run_id=source.run_id,
                attempt=source.attempt,
                simulation_result_ref=simulation_ref,
                method_execution_bundle_ref=bundle_ref,
                method_metric_binding_set_ref=binding_ref,
                method_result_ref=None,
            )
            handle = self._method_backend.submit_method_metric_projection_work(work)
            completion = cast(
                "Any",
                wait_for_shared_execution(handle, self._method_metric_projection_wait_policy),
            )
        except ControlProducerWaitTimeoutError as exc:
            return None, exc.diagnostic()
        except Exception as exc:
            failure = wrap_shared_execution_exception(
                exc,
                self._method_metric_projection_wait_policy,
            )
            logger.warning(
                "Method metric projection unavailable for candidate run %s (%s: %s)",
                source.run_id,
                failure.exception_type,
                failure.code,
            )
            return None, {**failure.diagnostic(), "status": "failed"}
        finally:
            _RUNTIME_GRAPH_METRIC_SOURCE.reset(token)
        if completion.status != "completed" or completion.value is None:
            failure = getattr(completion, "failure", None)
            exception_type = getattr(failure, "exception_type", "not_established")
            code = getattr(failure, "code", "method_metric_projection_not_established")
            retryable = getattr(failure, "retryable", False)
            failure_diagnostic = ControlProducerExecutionError(
                resolution=self._method_metric_projection_wait_policy,
                exception_type=(
                    exception_type if isinstance(exception_type, str) else "not_established"
                ),
                code=code if isinstance(code, str) else "method_metric_projection_not_established",
                retryable=retryable if type(retryable) is bool else False,
            ).diagnostic()
            return None, {**failure_diagnostic, "status": "failed"}
        admission = completion.value.admission
        try:
            from polisyos.scientist.nodes.builtins.decide.policy_runtime_method_metrics import (
                is_verified_method_metric_projection_admission,
            )

            if not is_verified_method_metric_projection_admission(admission):
                return None, {"code": "method_metric_projection_receipt_invalid"}
        except ImportError, AttributeError:
            return None, {"code": "method_metric_projection_verifier_unavailable"}
        source_tuple = admission.source_tuple
        source_candidate_ref = getattr(admission, "source_candidate_ref", None)
        if (
            source_tuple.job_id != source.job_id
            or source_tuple.run_id != source.run_id
            or source_tuple.attempt != source.attempt
            or source_tuple.method_result_ref is not None
            or source_tuple.simulation_result_ref != simulation_ref
            or source_tuple.method_execution_bundle_ref != bundle_ref
            or source_tuple.method_metric_binding_set_ref != binding_ref
            or not isinstance(source_candidate_ref, ArtifactRef)
            or source_candidate_ref.kind != "scientist.policy_design.candidate"
            or source_candidate_ref.media_type != "application/json"
            or source_candidate_ref.manifest_profile_sha256 is None
        ):
            return None, {"code": "method_metric_projection_source_tuple_mismatch"}
        return admission, None

    def _graph_method_execution_selection(
        self,
        *,
        job: ControlJobRecord,
        graph_output_refs: _ScientistGraphOutputRefs,
        source_experiment_state_ref: ArtifactRef | None,
        producer_receipt: _RuntimeGraphProducerReceipt | None,
    ) -> tuple[Any, Any | None, dict[str, object] | None] | None:
        """Prepare an exact graph source selection and optional verified vector receipt."""
        from polisyos.core.contracts.runtime import GraphMethodExecutionSelection

        source_refs = self._selected_graph_source_refs(
            graph_output_refs,
            job=job,
            producer_receipt=producer_receipt,
        )
        if (
            source_refs is None
            or not isinstance(source_experiment_state_ref, ArtifactRef)
            or source_experiment_state_ref.kind != "scientist.experiment_state"
            or source_experiment_state_ref.media_type != "application/json"
            or source_experiment_state_ref.manifest_profile_sha256 is None
        ):
            return None
        admission, wait_diagnostic = self._submit_graph_metric_projection(
            job=job,
            source_refs=source_refs,
        )
        projection = None
        source_candidate_ref = None
        status: Literal["verified", "verification_missing"] = "verification_missing"
        if admission is not None:
            from polisyos.core.contracts.runtime import MethodMetricProjectionSelection

            projection = MethodMetricProjectionSelection(
                vector_ref=admission.vector_ref,
                verifier_revision=admission.verifier_revision,
                verifier_implementation_sha256=admission.verifier_implementation_sha256,
            )
            source_candidate_ref = admission.source_candidate_ref
            status = "verified"
        selection = GraphMethodExecutionSelection(
            job_id=job.job_id,
            run_id=str(job.run_id or ""),
            attempt=job.attempt,
            method_result_ref=None,
            source_experiment_state_ref=source_experiment_state_ref,
            simulation_result_ref=source_refs[0],
            method_execution_bundle_ref=source_refs[1],
            method_metric_binding_set_ref=source_refs[2],
            source_candidate_ref=source_candidate_ref,
            metric_verification_status=status,
            method_metric_projection=projection,
            metric_projection_wait_policy=self._method_metric_projection_wait_policy,
        )
        return selection, admission, wait_diagnostic

    def _control_job_record_for_reader(
        self,
        job_id: str,
        *,
        reader_scope: AccessScope | None,
        allow_legacy_fixture_scope: bool,
    ) -> ControlJobRecord:
        """Return one durable job row after checking its creation-time owner scope."""
        record = self._control_store.get_job(job_id)
        if record is None or record.job_id != job_id:
            raise KeyError(job_id)
        if reader_scope is not None:
            try:
                owner, _ = self._control_store._reconcile_control_job_creation_envelope(record)
            except ControlJobExecutionAdmissionError:
                raise KeyError(job_id) from None
            if owner.status == "established":
                if (owner.tenant_id, owner.cell_id) != (
                    reader_scope.tenant_id,
                    reader_scope.cell_id,
                ):
                    raise KeyError(job_id)
            elif not allow_legacy_fixture_scope:
                raise KeyError(job_id)
        return record

    def get_support_job_status(
        self,
        job_id: str,
        *,
        request_id: str | None = None,
        reader_scope: AccessScope,
    ) -> ControlJobSupportStatusResponse:
        """Return a minimal status projection after the durable owner check."""
        from polisyos.runtime.http.services.control_job_support_status import (
            project_control_job_support_status,
        )

        if (
            not isinstance(reader_scope, AccessScope)
            or not isinstance(reader_scope.tenant_id, str)
            or not reader_scope.tenant_id.strip()
            or not isinstance(reader_scope.cell_id, str)
            or not reader_scope.cell_id.strip()
        ):
            raise KeyError(job_id)
        record = self._control_job_record_for_reader(
            job_id,
            reader_scope=reader_scope,
            allow_legacy_fixture_scope=False,
        )
        if record.state == "cancelled":
            record = self._control_store.get_cancelled_job_verified_record(job_id)
        return project_control_job_support_status(record, request_id=request_id)

    def get_job_status(
        self,
        job_id: str,
        *,
        request_id: str | None = None,
        include_stress_scenarios: bool = False,
        reader_scope: AccessScope | None = None,
        allow_legacy_fixture_scope: bool = False,
    ) -> ControlJobResponse:
        """Return durable status, checking creation ownership for a scoped reader."""
        record = self._control_job_record_for_reader(
            job_id,
            reader_scope=reader_scope,
            allow_legacy_fixture_scope=allow_legacy_fixture_scope,
        )
        if record.state == "cancelled":
            record = self._control_store.get_cancelled_job_verified_record(job_id)
        candidate_continuation = self._current_candidate_continuation(record)
        record = self._current_candidate_normative_applicability_job_record(record)
        record = self._current_normative_job_record(record)
        record = self._current_workflow_stress_job_record(
            record, include_scenario_evidence=include_stress_scenarios
        )
        response = self._current_producer_cost_job_record(record).to_response(
            request_id=request_id
        )
        if candidate_continuation is not None:
            response = response.model_copy(
                update={"candidate_continuation": candidate_continuation}
            )
        return response

    @staticmethod
    def _strip_candidate_normative_applicability_private_fields(value: object) -> object:
        """Remove private candidate publication keys from recursively serialized views."""
        if isinstance(value, Mapping):
            return {
                key: ControlPlaneService._strip_candidate_normative_applicability_private_fields(
                    item
                )
                for key, item in value.items()
                if not (
                    isinstance(key, str) and key.startswith("candidate_normative_applicability_")
                )
            }
        if isinstance(value, list):
            return [
                ControlPlaneService._strip_candidate_normative_applicability_private_fields(item)
                for item in value
            ]
        return value

    def _current_candidate_normative_applicability_job_record(
        self, record: ControlJobRecord
    ) -> ControlJobRecord:
        """Reopen a selected candidate projection only for its current scoped reader."""
        from polisyos.core.artifacts import ArtifactIntegrityError, ArtifactOwnershipError
        from polisyos.core.security import get_current_access_scope_or_none
        from polisyos.runtime.http.permissions import RuntimePermission, permissions_for_roles
        from polisyos.runtime.http.services.control.job_nl_publication import (
            CandidateNormativeApplicabilityProjectionV1,
            CandidateNormativeApplicabilityPublicationV1,
        )
        from polisyos.runtime.http.services.control_plane_store import (
            ControlJobExecutionScope,
            ControlOutboxRecord,
        )

        field = "candidate_normative_applicability_publication"
        private_progress = record.progress
        progress = self._strip_candidate_normative_applicability_private_fields(private_progress)
        if not isinstance(progress, dict):
            progress = {}
        safe_record = replace(record, progress=progress)
        if (
            record.kind != "natural_language_run"
            or record.state != "completed"
            or not record.run_id
            or field not in private_progress
        ):
            return safe_record

        access = get_current_access_scope_or_none()
        if (
            access is None
            or not access.user_sub
            or not access.tenant_id
            or not access.cell_id
            or RuntimePermission.RUNS_VIEW not in permissions_for_roles(access.roles)
        ):
            return safe_record

        def unavailable(reason_code: str) -> ControlJobRecord:
            outcome = CandidateNormativeApplicabilityPublicationV1(
                status="unavailable", reason_code=reason_code
            )
            return replace(
                safe_record,
                progress={**safe_record.progress, field: outcome.model_dump(mode="json")},
            )

        try:
            scope = self._control_store.historical_completed_job_execution_scope(
                job_id=record.job_id, expected_run_id=record.run_id
            )
            created = self._control_store.get_job_created_outbox_event(record.job_id)
            if (
                created is None
                or not isinstance(scope, ControlJobExecutionScope)
                or not isinstance(created, ControlOutboxRecord)
                or not isinstance(created.payload, Mapping)
                or created.topic != "control.job.created"
                or created.event_key != f"{record.job_id}:job_created"
                or (created.job_id, created.run_id) != (record.job_id, record.run_id)
                or created.payload.get("job_id") != record.job_id
                or created.payload.get("run_id") != record.run_id
                or created.payload.get("submitted_by") != record.submitted_by
                or scope.status != "established"
                or scope.actor_authenticated is not True
                or not scope.actor_subject
                or scope.actor_subject != record.submitted_by
                or (scope.tenant_id, scope.cell_id) != (access.tenant_id, access.cell_id)
            ):
                return safe_record
        except (OSError, RuntimeError, TypeError, ValueError):
            # An unknown or malformed historical owner must be indistinguishable
            # from a job with no private candidate publication.
            return safe_record

        try:
            outcome = CandidateNormativeApplicabilityPublicationV1.model_validate(
                private_progress[field], strict=True
            )
        except (TypeError, ValueError):
            return unavailable("candidate_projection_publication_pointer_invalid")

        try:
            completed = self._control_store.get_job_completed_outbox_event(record.job_id)
            if (
                completed is None
                or not isinstance(completed.payload, Mapping)
                or completed.topic != "control.job.completed"
                or completed.event_key != f"{record.job_id}:job_completed"
                or (completed.job_id, completed.run_id) != (record.job_id, record.run_id)
                or type(completed.payload.get("attempt")) is not int
                or completed.payload.get("attempt") != record.attempt
                or completed.payload.get("state") != "completed"
            ):
                return unavailable("completion_outbox_binding_not_established")

            completed_progress = completed.payload.get("progress")
            if not isinstance(completed_progress, Mapping):
                return unavailable("completion_outbox_binding_not_established")

            def completed_text_binding_matches(key: str, expected: str) -> bool:
                current_value = private_progress.get(key)
                completed_value = completed_progress.get(key)
                return (
                    bool(expected)
                    and type(current_value) is str
                    and type(completed_value) is str
                    and current_value == expected
                    and completed_value == expected
                )

            def completed_artifact_binding_matches(key: str) -> bool:
                try:
                    current_ref = ArtifactRef.model_validate(
                        private_progress.get(key), strict=True
                    )
                    completed_ref = ArtifactRef.model_validate(
                        completed_progress.get(key), strict=True
                    )
                except (TypeError, ValueError):
                    return False
                current_wire = private_progress.get(key)
                completed_wire = completed_progress.get(key)
                return (
                    type(current_wire) is type(completed_wire)
                    and current_wire == completed_wire
                    and artifact_ref_identity_key(current_ref)
                    == artifact_ref_identity_key(completed_ref)
                )

            try:
                completed_outcome = CandidateNormativeApplicabilityPublicationV1.model_validate(
                    completed_progress.get(field), strict=True
                )
            except (TypeError, ValueError):
                return unavailable("completion_outbox_binding_not_established")

            if (
                outcome != completed_outcome
                or type(private_progress[field]) is not type(completed_progress.get(field))
                or private_progress[field] != completed_progress.get(field)
                or not completed_text_binding_matches("state", "completed")
                or not completed_text_binding_matches("phase", "natural_language_run")
                or not completed_text_binding_matches("run_id", record.run_id)
                or not completed_text_binding_matches(
                    "compiled_recursive_generation_cycle_ref",
                    str(private_progress.get("compiled_recursive_generation_cycle_ref") or ""),
                )
                or not completed_text_binding_matches(
                    "core_run_id", str(private_progress.get("core_run_id") or "")
                )
                or not completed_text_binding_matches(
                    "manifest_ref", str(private_progress.get("manifest_ref") or "")
                )
                or type(private_progress.get("core_run_attempt")) is not int
                or type(completed_progress.get("core_run_attempt")) is not int
                or private_progress.get("core_run_attempt") != record.attempt
                or completed_progress.get("core_run_attempt") != record.attempt
                or not completed_artifact_binding_matches(
                    "compiled_recursive_generation_cycle_artifact_ref"
                )
                or not completed_artifact_binding_matches("core_manifest_artifact_ref")
            ):
                return unavailable("completion_outbox_binding_not_established")

            try:
                selected_compiled_ref = ArtifactRef.model_validate(
                    private_progress.get("compiled_recursive_generation_cycle_artifact_ref"),
                    strict=True,
                )
                selected_core_manifest_ref = ArtifactRef.model_validate(
                    private_progress.get("core_manifest_artifact_ref"), strict=True
                )
            except (TypeError, ValueError):
                return unavailable("completion_outbox_binding_not_established")
            if (
                private_progress.get("compiled_recursive_generation_cycle_ref")
                != str(selected_compiled_ref.artifact_id)
                or private_progress.get("manifest_ref")
                != str(selected_core_manifest_ref.artifact_id)
            ):
                return unavailable("completion_outbox_binding_not_established")

            if outcome.status == "unavailable":
                return replace(
                    safe_record,
                    progress={**safe_record.progress, field: outcome.model_dump(mode="json")},
                )

            projection_ref = outcome.projection_ref
            if (
                projection_ref is None
                or projection_ref.kind != "runtime.candidate_normative_applicability_projection"
                or projection_ref.media_type != "application/json"
                or projection_ref.manifest_profile_sha256 is None
            ):
                return unavailable("candidate_projection_ref_not_selected")

            tenant_id = scope.tenant_id
            cell_id = scope.cell_id
            if not tenant_id or not cell_id:
                return unavailable("candidate_projection_execution_scope_not_established")
            with self._install_execution_scope(scope):
                terminal = self.resolve_completed_control_job_core_run_source(
                    record,
                    expected_control_run_id=record.run_id,
                    tenant_id=tenant_id,
                    cell_id=cell_id,
                )
            compiled_output_refs = [
                reference
                for reference in terminal.manifest.outputs
                if reference.kind == "runtime.compiled_recursive_generation_cycle"
            ]
            try:
                selected_compiled_ref = ArtifactRef.model_validate(
                    private_progress.get("compiled_recursive_generation_cycle_artifact_ref"),
                    strict=True,
                )
            except (TypeError, ValueError):
                return unavailable("candidate_projection_compiled_ref_not_selected")
            if (
                len(compiled_output_refs) != 1
                or artifact_ref_identity_key(selected_compiled_ref)
                != artifact_ref_identity_key(compiled_output_refs[0])
                or private_progress.get("compiled_recursive_generation_cycle_ref")
                != str(compiled_output_refs[0].artifact_id)
            ):
                return unavailable("candidate_projection_compiled_terminal_not_selected")

            if any(
                key in private_progress
                for key in (
                    "normative_disposition_ref",
                    "normative_disposition_artifact_ref",
                )
            ):
                with self._install_execution_scope(scope):
                    normative_compiled_ref, _normative_ref = self._normative_owned_job_source(
                        record
                    )
                if artifact_ref_identity_key(normative_compiled_ref) != artifact_ref_identity_key(
                    selected_compiled_ref
                ):
                    return unavailable("candidate_projection_normative_source_mismatch")

            from polisyos.runtime.http.services.control.generation_cycle import (
                CompiledRecursiveGenerationCycleRun,
            )

            with self._install_execution_scope(scope):
                compiled_ref = selected_compiled_ref
                compiled_read = read_core_json_artifact(self._artifact_store, compiled_ref)
                compiled_manifest, _compiled_profile = read_core_manifest_profile(
                    self._artifact_store, compiled_ref
                )
                compiled = CompiledRecursiveGenerationCycleRun.model_validate(compiled_read.value)
                if not self._artifact_store.verify(projection_ref).ok:
                    return unavailable("candidate_projection_integrity_not_established")
                projection_read = read_core_json_artifact(self._artifact_store, projection_ref)
                projection_manifest, _projection_profile = read_core_manifest_profile(
                    self._artifact_store, projection_ref
                )
                projection = CandidateNormativeApplicabilityProjectionV1.model_validate(
                    projection_read.value, strict=True
                )
                rebuilt, input_refs = self._build_candidate_normative_applicability_projection(
                    job=record,
                    compiled=compiled,
                    compiled_ref=compiled_ref,
                    tenant_id=tenant_id,
                    cell_id=cell_id,
                )

            expected_inputs = tuple(
                (
                    reference.artifact_id,
                    "compiled_recursive_generation_cycle"
                    if reference == compiled_ref
                    else "verified_n4_generation_source",
                    reference.manifest_profile_sha256,
                )
                for reference in input_refs
            )
            actual_inputs = tuple(
                (item.artifact_id, item.role, item.manifest_profile_sha256)
                for item in projection_manifest.inputs
            )
            projection_schema = projection_manifest.artifact_schema
            projection_matches_rebuilt = (
                projection.model_dump(mode="json", exclude={"report"})
                == rebuilt.model_dump(mode="json", exclude={"report"})
                and to_canonical_bytes(
                    projection.report, CanonSpec(forbid_floats=False)
                )
                == to_canonical_bytes(rebuilt.report, CanonSpec(forbid_floats=False))
            )
            if (
                compiled_ref.manifest_profile_sha256 is None
                or compiled_manifest.kind != "runtime.compiled_recursive_generation_cycle"
                or compiled_manifest.media_type != "application/json"
                or projection_manifest.kind
                != "runtime.candidate_normative_applicability_projection"
                or projection_manifest.media_type != "application/json"
                or projection_schema is None
                or projection_schema.name
                != "polisyos.runtime.CandidateNormativeApplicabilityProjection"
                or projection_schema.version != "1.0"
                or projection_manifest.tenant_context is None
                or projection_manifest.tenant_context.tenant_id != scope.tenant_id
                or projection_manifest.tenant_context.cell_id != scope.cell_id
                or actual_inputs != expected_inputs
                or not projection_matches_rebuilt
                or projection.compiled_ref != compiled_ref
                or (projection.job_id, projection.run_id) != (record.job_id, record.run_id)
                or (projection.tenant_id, projection.cell_id) != (scope.tenant_id, scope.cell_id)
                or projection.effective_execution_profile != record.effective_execution_profile
            ):
                return unavailable("candidate_projection_current_binding_not_established")

            return replace(
                safe_record,
                progress={
                    **safe_record.progress,
                    field: outcome.model_dump(mode="json"),
                    "candidate_normative_applicability_projection_artifact_ref": (
                        projection_ref.model_dump(mode="json")
                    ),
                    "candidate_normative_applicability_projection": projection.model_dump(
                        mode="json"
                    ),
                },
            )
        except ArtifactOwnershipError:
            return unavailable("candidate_projection_owner_read_refused")
        except FileNotFoundError:
            return unavailable("candidate_projection_artifact_missing")
        except ArtifactIntegrityError:
            return unavailable("candidate_projection_integrity_not_established")
        except OSError:
            return unavailable("candidate_projection_store_unavailable")
        except ControlJobExecutionAdmissionError:
            return unavailable("candidate_projection_execution_scope_not_established")
        except RuntimeError:
            return unavailable("candidate_projection_durable_owner_unavailable")
        except (KeyError, TypeError, ValueError):
            return unavailable("candidate_projection_current_binding_not_established")

    def _current_workflow_stress_job_record(
        self, record: ControlJobRecord, *, include_scenario_evidence: bool = False
    ) -> ControlJobRecord:
        """Project a protected stress result from the owning terminal state on each read."""
        from polisyos.core.artifacts import validate_core_model_json_artifact
        from polisyos.core.security import get_current_access_scope_or_none
        from polisyos.runtime.http.permissions import RuntimePermission, permissions_for_roles
        from polisyos.scientist.orchestration.engine import ExperimentState

        key = "workflow_stress_refutation"
        if record.kind != "workflow_run":
            return record
        if key in record.progress:
            progress = {k: v for k, v in record.progress.items() if k != key}
            record = replace(record, progress=progress)
        access = get_current_access_scope_or_none()
        if (
            record.state != "completed"
            or not record.run_id
            or access is None
            or not access.user_sub
            or not access.tenant_id
            or not access.cell_id
            or RuntimePermission.RUNS_VIEW not in permissions_for_roles(access.roles)
        ):
            return record
        try:
            created = self._control_store.get_job_created_outbox_event(record.job_id)
            if created is None or _STRESS_INTENT_SELECTED_PAYLOAD_REF_KEY not in created.payload:
                return record
            scope = self._control_store.historical_completed_job_execution_scope(
                job_id=record.job_id, expected_run_id=record.run_id
            )
            if (scope.tenant_id, scope.cell_id) != (access.tenant_id, access.cell_id):
                return record
        except (OSError, RuntimeError, TypeError, ValueError):
            return record
        projection: dict[str, Any] = {
            "schema_version": "polisyos.runtime.workflow_stress_refutation_projection.v1",
            "predicate_status": "not_established",
        }
        try:
            admission = self.resolve_stress_objective_intent(
                run_id=record.run_id, tenant_id=access.tenant_id, cell_id=access.cell_id
            )
            if admission is None or admission.job_id != record.job_id:
                raise ValueError("workflow_stress_admission_not_reestablished")
            terminal_ref = self._terminal_experiment_state_ref_for_control_job(
                job_id=record.job_id,
                run_id=record.run_id,
                tenant_id=access.tenant_id,
                cell_id=access.cell_id,
            )
            if terminal_ref is None:
                raise ValueError("workflow_stress_terminal_state_not_established")
            terminal = validate_core_model_json_artifact(
                ExperimentState, self._artifact_store, terminal_ref
            )
            candidate_ref = ArtifactRef.model_validate(terminal.params.get("policy_candidate_ref"))
            report_ref = terminal.artifacts_index.get("stress_test_report_ref")
            if (
                terminal.run_id != record.run_id
                or terminal.control_job_id != record.job_id
                or candidate_ref != admission.intent.candidate_ref
                or report_ref is None
            ):
                raise ValueError("workflow_stress_terminal_selection_mismatch")
            from polisyos.scientist.policy_design import evaluate_runtime_stress_refutation

            result = evaluate_runtime_stress_refutation(
                store=self._artifact_store,
                run_id=record.run_id,
                tenant_id=access.tenant_id,
                cell_id=access.cell_id,
                candidate_ref=candidate_ref,
                report_ref=report_ref,
                intent_owner=self,
                include_scenario_evidence=include_scenario_evidence,
            )
            projection.update(
                **result,
                intent_ref=admission.intent_ref.model_dump(mode="json"),
                report_ref=report_ref.model_dump(mode="json"),
            )
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            logger.debug("Workflow stress readback unavailable for %s: %s", record.job_id, exc)
        return replace(record, progress={**record.progress, key: projection})

    def _current_producer_cost_job_record(self, record: ControlJobRecord) -> ControlJobRecord:
        """Read current proposal costs through the canonical durable event join."""
        if record.kind != "natural_language_run":
            return record
        if not record.progress.get("candidate_proposal_ref"):
            if self._local_paid_methodjob_profile is not None and record.progress.get(
                "compiled_recursive_generation_cycle_artifact_ref"
            ):
                return self._current_recursive_methodjob_cost_job_record(record)
            return record
        from polisyos.runtime.http.services.debug import (
            _producer_record_cost_event,
            _reconcile_producer_cost_event,
        )
        from polisyos.runtime.quality.generation_source import (
            GenerationSourceRepository,
            N4CandidateProposalLocator,
            N4CandidateProposalRecordV3,
        )
        from polisyos.scientist.orchestration.engine import (
            BudgetLedgerProducerRunBinding,
        )

        progress = dict(record.progress)
        for field in (
            "cost_events",
            "nl_preflight_cost_events",
            "n4_generation_cost_events",
            "producer_cost_projection_status",
            "producer_cost_projection_limitation_code",
            "producer_cost_basis",
            "methodjob_compute_cost_events",
            "methodjob_compute_cost_projection_status",
            "methodjob_compute_cost_projection_limitation_code",
            "methodjob_compute_cost_authority_purpose",
            "methodjob_compute_cost_may_not_use_for",
            "methodjob_compute_cost_basis",
            "methodjob_compute_cost_ledger_id",
            "methodjob_compute_cost_ledger_revision",
            "methodjob_compute_cost_as_of",
            "methodjob_compute_cost_total_usd",
        ):
            progress.pop(field, None)
        binding: BudgetLedgerProducerRunBinding | None = None
        try:
            scope = self._control_store.historical_completed_job_execution_scope(
                job_id=record.job_id, expected_run_id=str(record.run_id or "")
            )
            if scope.tenant_id is None or scope.cell_id is None:
                raise ValueError("producer_cost_job_scope_not_established")
            terminal = load_completed_control_job_core_run_source(
                store=self._artifact_store,
                core_runs_root=self._core_runs_root,
                job=record,
                expected_control_run_id=str(record.run_id or ""),
                tenant_id=scope.tenant_id,
                cell_id=scope.cell_id,
            )
            binding = BudgetLedgerProducerRunBinding(
                run_id=str(record.run_id),
                tenant_id=scope.tenant_id,
                cell_id=scope.cell_id,
                profile_id=record.effective_execution_profile,
                control_job_id=record.job_id,
            )
            payload = self._load_control_nl_job_payload(record)
            if terminal.manifest.execution_profile != record.effective_execution_profile:
                raise ValueError("producer_cost_core_execution_profile_mismatch")
            locator = N4CandidateProposalLocator.model_validate(progress["candidate_proposal_ref"])
            if terminal.manifest.outputs != [locator.artifact_ref]:
                raise ValueError("producer_cost_proposal_not_terminal_output")
            proposal = GenerationSourceRepository(
                self._artifact_store
            ).load_candidate_proposal_for_served_job(
                locator,
                job_id=record.job_id,
                run_id=str(record.run_id),
                tenant_id=scope.tenant_id,
                cell_id=scope.cell_id,
                raw_request=str(payload.get("request") or ""),
            )
            if (
                type(proposal) is not N4CandidateProposalRecordV3
                or proposal.core_run_id != terminal.run_id
                or type(proposal.control_job_attempt) is not int
                or proposal.control_job_attempt != record.attempt
            ):
                raise ValueError("producer_cost_current_source_not_established")
            if self._llm_producer_settlement_store is None:
                raise ValueError("producer_cost_ledger_unavailable")
            records = self._llm_producer_settlement_store.list_producer_events_for_run_safe(binding)
            from polisyos.runtime.http.services.control.producer_basis import (
                read_control_job_producer_basis,
            )

            basis = read_control_job_producer_basis(
                store=self._artifact_store,
                terminal=terminal,
                run_binding=binding,
                attempt=record.attempt,
            )
            current_records = {
                row.event_id: row
                for row in records
                if row.control_job_attempt == record.attempt
                and row.pre_admission_attempt_id is None
            }
            if set(basis) != set(current_records):
                raise ValueError("producer_cost_dispatch_basis_incomplete")
            for event_id, intent in basis.items():
                actual = current_records[event_id]
                if (
                    intent.request_digest,
                    intent.key,
                    intent.model,
                    intent.provider,
                ) != (
                    actual.request_digest,
                    actual.key,
                    actual.model,
                    actual.provider,
                ):
                    raise ValueError("producer_cost_dispatch_basis_identity_mismatch")
            canonical = {row.event_id: _producer_record_cost_event(row) for row in records}
            for event in proposal.producer_cost_events:
                reconciled, excluded = _reconcile_producer_cost_event(
                    event, canonical.get(event.event_id), owner_attempt=record.attempt
                )
                if reconciled is None or excluded or reconciled.durability != "ledger":
                    raise ValueError("producer_cost_source_attempt_not_established")
            events = [
                event.model_dump(mode="json")
                for event in canonical.values()
                if event.control_job_attempt == record.attempt
                and event.pre_admission_attempt_id is None
            ]
        except (OSError, RuntimeError, TypeError, ValueError):
            progress["producer_cost_projection_status"] = "not_established"
            progress["producer_cost_projection_limitation_code"] = (
                "producer_ledger_reconciliation_failed"
            )
        else:
            progress["cost_events"] = events
            progress["producer_cost_projection_status"] = "reconciled"
            progress["producer_cost_basis"] = "core_trace_producer_intents"
        if binding is None:
            progress.update(
                self._unestablished_methodjob_compute_cost_projection(
                    "control_job_run_binding_not_established"
                )
            )
        else:
            progress.update(
                self._current_methodjob_compute_cost_projection(
                    record=record,
                    run_binding=binding,
                )
            )
        return replace(record, progress=progress)

    def _current_recursive_methodjob_cost_job_record(
        self, record: ControlJobRecord
    ) -> ControlJobRecord:
        """Read a paid receipt alongside the exact recursive candidate output."""
        from polisyos.core.contracts import DataSnapshotRef, DataSourceBinding
        from polisyos.runtime.http.services.control.generation_cycle import (
            CompiledRecursiveGenerationCycleRun,
        )
        from polisyos.scientist.orchestration.engine import BudgetLedgerProducerRunBinding

        progress = {
            key: value
            for key, value in record.progress.items()
            if not key.startswith("methodjob_compute_cost_")
        }
        profile = self._local_paid_methodjob_profile
        try:
            if profile is None or not record.run_id:
                raise ValueError("recursive_compute_owner_not_established")
            scope = self._control_store.historical_completed_job_execution_scope(
                job_id=record.job_id, expected_run_id=record.run_id
            )
            if (scope.tenant_id, scope.cell_id) != (profile.tenant_id, profile.cell_id):
                raise ValueError("recursive_compute_scope_mismatch")
            terminal = self.resolve_completed_control_job_core_run_source(
                record,
                expected_control_run_id=record.run_id,
                tenant_id=profile.tenant_id,
                cell_id=profile.cell_id,
            )
            compiled_ref = ArtifactRef.model_validate(
                progress["compiled_recursive_generation_cycle_artifact_ref"], strict=True
            )
            selected_outputs = tuple(
                ref
                for ref in terminal.manifest.outputs
                if ref.kind == "runtime.compiled_recursive_generation_cycle"
            )
            if (
                terminal.manifest.execution_profile != record.effective_execution_profile
                or compiled_ref.manifest_profile_sha256 is None
                or len(selected_outputs) != 1
                or artifact_ref_identity_key(compiled_ref)
                != artifact_ref_identity_key(selected_outputs[0])
                or progress.get("compiled_recursive_generation_cycle_ref")
                != str(compiled_ref.artifact_id)
            ):
                raise ValueError("recursive_compute_terminal_not_selected")
            with self._install_execution_scope(scope):
                payload = self._load_control_nl_job_payload(record)
                snapshot = DataSourceBinding.model_validate(
                    payload.get("data_source")
                ).data_snapshot_ref
                compiled = CompiledRecursiveGenerationCycleRun.model_validate(
                    read_core_json_artifact(self._artifact_store, compiled_ref).value
                )
            if (
                type(snapshot) is not DataSnapshotRef
                or artifact_ref_identity_key(snapshot)
                != artifact_ref_identity_key(profile.data_snapshot_ref)
                or (
                    compiled.n4_recursive_source_job_id,
                    compiled.n4_recursive_source_run_id,
                    compiled.n4_recursive_source_tenant_id,
                    compiled.n4_recursive_source_cell_id,
                )
                != (record.job_id, record.run_id, profile.tenant_id, profile.cell_id)
            ):
                raise ValueError("recursive_compute_origin_not_established")
            binding = BudgetLedgerProducerRunBinding(
                run_id=record.run_id,
                tenant_id=profile.tenant_id,
                cell_id=profile.cell_id,
                profile_id=record.effective_execution_profile,
                control_job_id=record.job_id,
            )
            projection = self._current_methodjob_compute_cost_projection(
                record=record, run_binding=binding
            )
        except (OSError, RuntimeError, TypeError, ValueError):
            projection = self._unestablished_methodjob_compute_cost_projection(
                "recursive_compute_source_not_established"
            )
        return replace(record, progress={**progress, **projection})

    def _unestablished_methodjob_compute_cost_projection(self, limitation: str) -> dict[str, Any]:
        """Return an explicit incomplete candidate compute-cost projection."""
        return {
            "methodjob_compute_cost_projection_status": "not_established",
            "methodjob_compute_cost_projection_limitation_code": limitation,
            "methodjob_compute_cost_authority_purpose": "candidate_only_compute_accounting",
            "methodjob_compute_cost_may_not_use_for": [
                "provider_invoice",
                "method_selection",
                "policy_decision",
            ],
        }

    def _current_methodjob_compute_cost_projection(
        self,
        *,
        record: ControlJobRecord,
        run_binding: BudgetLedgerProducerRunBinding,
    ) -> dict[str, Any]:
        """Reconcile compute accounting under the exact completed Control job."""
        from polisyos.core.artifacts import FileSystemCAS
        from polisyos.scientist import (
            PaidMethodJobExecutor,
            PaidMethodJobUnresolvedError,
        )

        owner = self._llm_producer_settlement_store
        if owner is None:
            return self._unestablished_methodjob_compute_cost_projection(
                "compute_ledger_unavailable"
            )
        if record.state != "completed" or type(record.attempt) is not int or record.attempt < 1:
            return self._unestablished_methodjob_compute_cost_projection(
                "control_job_attempt_not_current"
            )
        try:
            before = owner.snapshot_safe()
            matching = tuple(
                sorted(
                    (
                        item
                        for item in before.compute_reservations.values()
                        if item.key == f"nl-run:{run_binding.run_id}"
                    ),
                    key=lambda item: item.event_id,
                )
            )
        except (OSError, RuntimeError, TypeError, ValueError):
            return self._unestablished_methodjob_compute_cost_projection(
                "compute_ledger_snapshot_unavailable"
            )
        if before.ledger_id is None:
            return self._unestablished_methodjob_compute_cost_projection(
                "compute_ledger_identity_not_established"
            )
        if not matching:
            return self._unestablished_methodjob_compute_cost_projection(
                "compute_reservations_missing"
            )
        if any(item.revision > before.revision for item in matching):
            return self._unestablished_methodjob_compute_cost_projection(
                "compute_reservation_revision_invalid"
            )
        # The ledger key is run-scoped and can contain other attempts. Keep every
        # reservation in the posture: unresolved, legacy-unbound, or other-attempt
        # rows remain not_established until an exact attempt can be independently read.
        # Do not infer the CAS location from core-runs layout; deployments may separate them.
        cas_root = self._cas_root

        def fresh_store_factory() -> FileSystemCAS:
            return FileSystemCAS(
                cas_root,
                tenant_id=run_binding.tenant_id,
                cell_id=run_binding.cell_id,
                ownership_enforced=True,
            )

        events: list[dict[str, Any]] = []
        total = Decimal(0)
        local_profile = self._local_paid_methodjob_profile
        try:
            for item in matching:
                if item.status != "settled" or item.actual_amount is None:
                    raise PaidMethodJobUnresolvedError("methodjob_compute_outcome_unresolved")
                receipt = PaidMethodJobExecutor.read_receipt_for_control_attempt(
                    item,
                    store=fresh_store_factory(),
                    fresh_store_factory=fresh_store_factory,
                    producer_settlement_store=owner,
                    run_binding=run_binding,
                    control_job_attempt=record.attempt,
                    provider_profile=(
                        local_profile.provider.profile if local_profile is not None else None
                    ),
                )
                if item.selected_receipt_ref is None:
                    raise PaidMethodJobUnresolvedError(
                        "methodjob_compute_selected_receipt_missing"
                    )
                amount = item.actual_amount
                total += amount
                events.append(
                    {
                        "event_id": item.event_id,
                        "request_digest": item.request_digest,
                        "settlement_digest": item.settlement_digest,
                        "control_job_attempt": receipt.control_job_attempt,
                        **(
                            {
                                "reconciled_control_job_attempt": (
                                    item.reconciled_control_job_attempt
                                ),
                            }
                            if item.reconciled_control_job_attempt is not None
                            else {}
                        ),
                        "run_id": run_binding.run_id,
                        "control_job_id": run_binding.control_job_id,
                        "reservation_revision": item.revision,
                        "status": item.status,
                        "amount_usd": str(amount),
                        "method_fqn": receipt.method_fqn,
                        "method_version": receipt.method_version,
                        "tariff_id": receipt.tariff_id,
                        "authority_purpose": "candidate_only_compute_accounting",
                        "receipt_ref": item.selected_receipt_ref.model_dump(mode="json"),
                    }
                )
            after = owner.snapshot_safe()
        except PaidMethodJobUnresolvedError as exc:
            code = str(exc) or "compute_receipt_not_established"
            if code.endswith("control_attempt_binding_unavailable"):
                limitation = "compute_attempt_binding_unavailable"
            elif code.endswith("control_attempt_binding_mismatch"):
                limitation = "compute_scope_or_attempt_mismatch"
            elif code.endswith("outcome_unresolved"):
                limitation = "compute_outcome_unresolved"
            else:
                limitation = "compute_receipt_not_established"
            return self._unestablished_methodjob_compute_cost_projection(limitation)
        except (OSError, RuntimeError, TypeError, ValueError):
            return self._unestablished_methodjob_compute_cost_projection(
                "compute_receipt_read_failed"
            )
        if before.ledger_id != after.ledger_id or before.revision != after.revision:
            return self._unestablished_methodjob_compute_cost_projection(
                "compute_ledger_changed_during_read"
            )
        return {
            "methodjob_compute_cost_projection_status": "reconciled",
            "methodjob_compute_cost_events": events,
            "methodjob_compute_cost_basis": "selected_settled_methodjob_receipts",
            "methodjob_compute_cost_authority_purpose": "candidate_only_compute_accounting",
            "methodjob_compute_cost_may_not_use_for": [
                "provider_invoice",
                "method_selection",
                "policy_decision",
            ],
            "methodjob_compute_cost_ledger_id": before.ledger_id,
            "methodjob_compute_cost_ledger_revision": before.revision,
            "methodjob_compute_cost_as_of": before.updated_at.isoformat(),
            "methodjob_compute_cost_total_usd": str(total),
        }

    def cancel_job(
        self,
        *,
        job_id: str,
        request: ControlJobCancellationRequest,
        authorization_proof: object,
        request_id: str | None = None,
    ) -> ControlJobResponse:
        """Consume one current sealed job-owned permission and fence its exact attempt."""
        from polisyos.runtime.http.authorization import (
            BoundActionPermissionVerification,
        )
        from polisyos.runtime.http.permissions import RuntimePermission
        from polisyos.runtime.http.resource_binding import (
            BindingAuthority,
            BoundAuthorizationResource,
        )

        if type(authorization_proof) is not BoundActionPermissionVerification:
            raise forbidden("Cancellation authorization proof is invalid")
        verification = authorization_proof.verification
        bound = authorization_proof.bound_resource
        if (
            verification.requirement.permission is not RuntimePermission.JOBS_CANCEL
            or type(bound) is not BoundAuthorizationResource
            or bound.authority is not BindingAuthority.OWNERSHIP_VERIFIED
            or bound.requirement is not verification.requirement
            or bound.tenant_id != verification.tenant_id
            or dict(bound.canonical_selectors).get("job_id") != json.dumps(job_id)
            or not isinstance(dict(bound.canonical_selectors).get("cell_id"), str)
        ):
            raise forbidden("Cancellation proof is not bound to this exact job")
        record = self._control_store.cancel_job(
            job_id=job_id,
            authorization_proof=authorization_proof,
            operation_id=request.operation_id,
            expected_lease_owner=request.expected_lease_owner,
            expected_attempt=request.expected_attempt,
        )
        verified_record = self._control_store.get_cancelled_job_verified_record(record.job_id)
        return verified_record.to_response(request_id=request_id)

    def get_method_execution_selection(
        self,
        *,
        run_id: str,
        tenant_id: str,
        cell_id: str | None,
        aggregate_read_budget: _TerminalReadBudget | None = None,
    ) -> MethodExecutionSelection | None:
        """Read the sole completed workflow selection after the route has authorized scope.

        The route supplies its already-verified run tenant and cell. This lookup reads
        only the fenced control-job row and immutable creation event; it never reads
        method payloads, vectors, simulation arrays, or compute state.
        """
        from polisyos.core.contracts.runtime import (
            DirectMethodExecutionSelection,
            GraphMethodExecutionSelection,
            _validate_method_execution_selection_wire_payload,
        )

        if not run_id or not tenant_id:
            return None
        try:
            record = self._control_store.get_unique_completed_job_by_run_and_kind(
                run_id=run_id,
                kind="workflow_run",
            )
            if record is None or record.method_execution_selection is None:
                return None
            created = self._control_store.get_job_created_event_payload(record.job_id)
        except RuntimeError, ValueError:
            return None
        if (
            created.get("job_id") != record.job_id
            or created.get("run_id") != run_id
            or created.get("job_kind") != "workflow_run"
        ):
            return None
        execution_scope = created.get("execution_scope")
        if not isinstance(execution_scope, Mapping):
            return None
        if (
            execution_scope.get("tenant_id") != tenant_id
            or execution_scope.get("cell_id") != cell_id
        ):
            return None
        try:
            selection = _validate_method_execution_selection_wire_payload(
                record.method_execution_selection
            )
        except TypeError, ValueError:
            return None
        if (
            selection.job_id != record.job_id
            or selection.run_id != run_id
            or selection.attempt != record.attempt
        ):
            return None
        if isinstance(selection, DirectMethodExecutionSelection):
            try:
                source_read_scope = _reader_source_read_scope(tenant_id, cell_id)
                _require_source_read_owner(self._artifact_store, source_read_scope)
                self._validate_direct_method_execution_selection_artifacts(
                    selection, source_scope=source_read_scope
                )
            except OSError, RuntimeError, TypeError, ValueError:
                return None
        if isinstance(selection, GraphMethodExecutionSelection):
            terminal_state_ref = self._terminal_experiment_state_ref_for_control_job(
                job_id=record.job_id,
                run_id=run_id,
                tenant_id=tenant_id,
                cell_id=cell_id,
                aggregate_read_budget=aggregate_read_budget,
            )
            if terminal_state_ref != selection.source_experiment_state_ref:
                return None
        return selection

    def _resolve_observational_method_core_run_binding(
        self,
        *,
        control_run_id: str,
        tenant_id: str,
        cell_id: str,
    ) -> tuple[str, str] | None:
        """Resolve only a current scoped direct-method job to its actual Core attempt.

        Pending requests stay on the control-jobs surface. Active attempts bind the
        current lease row to the running event's owner and attempt; the event expiry
        is the initial lease and may differ after a renewal. Terminal attempts require
        the released owner row, exact terminal event, selected Core manifest, and
        persisted attempt pointer to agree. The returned identity is the Core run ID,
        never a relabelled stable control-run ID.
        """
        from polisyos.runtime.http.services.adapters.core_run import (
            derive_control_job_core_run_id,
            load_terminal_core_run_source,
        )
        from polisyos.runtime.http.services.control_plane_store import (
            _control_job_execution_scope_from_event,
            _iso,
            _parse_dt,
        )

        if (
            type(control_run_id) is not str
            or not control_run_id.strip()
            or type(tenant_id) is not str
            or not tenant_id.strip()
            or type(cell_id) is not str
            or not cell_id.strip()
        ):
            return None
        control_store = self._control_store
        try:
            record = control_store.get_latest_job_by_run(control_run_id)
        except (RuntimeError, TypeError, ValueError) as exc:
            raise ValueError("observational_method_core_owner_read_failed") from exc
        if record is None or record.run_id != control_run_id or record.kind != "workflow_run":
            return None
        if record.state not in {"running", "completed", "failed"}:
            return None
        try:
            created_event = control_store._get_job_created_source_event_record(record.job_id)
            scope = _control_job_execution_scope_from_event(created_event.payload)
        except (RuntimeError, TypeError, ValueError) as exc:
            raise ValueError("observational_method_core_creation_owner_invalid") from exc
        creation = created_event.payload
        if (
            created_event.event_type != "job_created"
            or created_event.job_id != record.job_id
            or creation.get("job_id") != record.job_id
            or creation.get("run_id") != control_run_id
            or creation.get("job_kind") != "workflow_run"
        ):
            raise ValueError("observational_method_core_creation_identity_mismatch")
        marker = creation.get(_OBSERVATIONAL_METHOD_INTENT_PAYLOAD_KEY)
        if not isinstance(marker, Mapping):
            return None
        try:
            requested_source_ref = ArtifactRef.model_validate(
                marker["requested_source_ref"], strict=True
            )
            intent_ref = ArtifactRef.model_validate(
                marker["observational_run_intent_ref"], strict=True
            )
            selection_digest = marker["observational_selection_digest"]
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("observational_method_core_creation_marker_invalid") from exc
        if (
            requested_source_ref.manifest_profile_sha256 is None
            or intent_ref.manifest_profile_sha256 is None
            or type(selection_digest) is not str
            or len(selection_digest) != 64
            or any(character not in "0123456789abcdef" for character in selection_digest)
            or scope.status != "established"
            or scope.tenant_id != tenant_id
            or scope.cell_id != cell_id
        ):
            raise ValueError("observational_method_core_creation_scope_or_marker_invalid")
        if type(record.attempt) is not int or record.attempt < 1:
            raise ValueError("observational_method_core_attempt_invalid")
        core_run_id = derive_control_job_core_run_id(
            job_id=record.job_id,
            control_run_id=control_run_id,
            attempt=record.attempt,
        )
        try:
            running_event = control_store._latest_control_job_lifecycle_event_record(
                job_id=record.job_id,
                event_type="job_running",
            )
        except (RuntimeError, TypeError, ValueError) as exc:
            raise ValueError("observational_method_core_running_event_unavailable") from exc
        running_payload = running_event.payload
        running_owner = running_payload.get("lease_owner")
        running_lease_expires_at_raw = running_payload.get("lease_expires_at")
        try:
            running_lease_expires_at = _parse_dt(running_lease_expires_at_raw)
        except (OverflowError, TypeError, ValueError) as exc:
            raise ValueError("observational_method_core_running_fence_mismatch") from exc
        if (
            running_event.event_type != "job_running"
            or running_event.job_id != record.job_id
            or running_payload.get("state") != "running"
            or type(running_payload.get("attempt")) is not int
            or running_payload.get("attempt") != record.attempt
            or type(running_lease_expires_at_raw) is not str
            or running_lease_expires_at is None
            or running_lease_expires_at.tzinfo is None
            or running_lease_expires_at_raw != _iso(running_lease_expires_at)
            or running_event.created_at >= running_lease_expires_at
            or type(running_owner) is not str
            or not running_owner.strip()
            or record.started_at is None
            or running_event.event_id <= created_event.event_id
            or running_event.created_at < created_event.created_at
            or running_event.created_at < record.started_at
        ):
            raise ValueError("observational_method_core_running_fence_mismatch")

        terminal_event = None
        if record.state == "running":
            if (
                record.lease_owner != running_owner
                or record.lease_expires_at is None
                or record.lease_expires_at.tzinfo is None
                or record.lease_expires_at <= datetime.now(UTC)
                or record.finished_at is not None
            ):
                raise ValueError("observational_method_core_live_lease_unavailable")
        else:
            expected_event_type = "job_completed" if record.state == "completed" else "job_failed"
            try:
                terminal_event = control_store.get_job_terminal_source_event_record(record.job_id)
            except (RuntimeError, TypeError, ValueError) as exc:
                raise ValueError("observational_method_core_terminal_event_unavailable") from exc
            terminal_payload = terminal_event.payload
            if (
                record.lease_owner is not None
                or record.lease_expires_at is not None
                or record.finished_at is None
                or terminal_event.event_type != expected_event_type
                or terminal_event.job_id != record.job_id
                or terminal_payload.get("state") != record.state
                or terminal_payload.get("lease_owner") != running_owner
                or type(terminal_payload.get("attempt")) is not int
                or terminal_payload.get("attempt") != record.attempt
                or terminal_event.event_id <= running_event.event_id
                or terminal_event.created_at < running_event.created_at
                or terminal_event.created_at < record.finished_at
            ):
                raise ValueError("observational_method_core_terminal_fence_mismatch")
            progress = record.progress
            if (
                not isinstance(progress, Mapping)
                or progress.get("state") != record.state
                or progress.get("job_id") != record.job_id
                or progress.get("run_id") != control_run_id
                or type(progress.get("attempt")) is not int
                or progress.get("attempt") != record.attempt
                or progress.get("phase") != "direct_method_execution"
                or progress.get("core_run_id") != core_run_id
                or type(progress.get("core_run_attempt")) is not int
                or progress.get("core_run_attempt") != record.attempt
                or progress.get("core_terminal_status")
                != ("ok" if record.state == "completed" else "error")
            ):
                raise ValueError("observational_method_core_terminal_pointer_mismatch")
            try:
                manifest_ref = ArtifactRef.model_validate(
                    progress.get("core_manifest_artifact_ref"), strict=True
                )
                terminal = load_terminal_core_run_source(
                    store=self._artifact_store,
                    core_runs_root=self._core_runs_root,
                    run_id=core_run_id,
                )
            except (OSError, RuntimeError, TypeError, ValueError) as exc:
                raise ValueError("observational_method_core_terminal_source_unavailable") from exc
            expected_status = "ok" if record.state == "completed" else "error"
            if (
                manifest_ref.manifest_profile_sha256 is None
                or not _same_selected_artifact_ref(terminal.manifest_ref, manifest_ref)
                or progress.get("manifest_ref") != str(manifest_ref.artifact_id)
                or terminal.run_id != core_run_id
                or terminal.manifest.run_id != core_run_id
                or terminal.manifest.control_job_id != record.job_id
                or terminal.manifest.status != expected_status
                or terminal.manifest.tenant_id != tenant_id
                or terminal.manifest.cell_id != cell_id
                or terminal.manifest.execution_profile != record.effective_execution_profile
            ):
                raise ValueError("observational_method_core_terminal_source_mismatch")

        # Re-read the owner row and the decisive event after any Core read. A retry,
        # lease turnover, or new terminal event invalidates this alias.
        try:
            latest = control_store.get_latest_job_by_run(control_run_id)
            latest_created = control_store._get_job_created_source_event_record(record.job_id)
            latest_running = control_store._latest_control_job_lifecycle_event_record(
                job_id=record.job_id,
                event_type="job_running",
            )
            latest_terminal = (
                control_store.get_job_terminal_source_event_record(record.job_id)
                if terminal_event is not None
                else None
            )
        except (RuntimeError, TypeError, ValueError) as exc:
            raise ValueError("observational_method_core_owner_readback_failed") from exc
        if (
            latest is None
            or latest.job_id != record.job_id
            or latest.run_id != control_run_id
            or latest.kind != "workflow_run"
            or latest.state != record.state
            or latest.attempt != record.attempt
            or latest.lease_owner != record.lease_owner
            or latest.lease_expires_at != record.lease_expires_at
            or latest.started_at != record.started_at
            or latest.finished_at != record.finished_at
            or latest.progress != record.progress
            or latest.effective_execution_profile != record.effective_execution_profile
            or latest.capability_manifest_ref != record.capability_manifest_ref
            or latest_created.event_type != "job_created"
            or latest_created.job_id != created_event.job_id
            or latest_created.event_id != created_event.event_id
            or latest_created.created_at != created_event.created_at
            or latest_created.payload_sha256 != created_event.payload_sha256
            or latest_running.event_id != running_event.event_id
            or latest_running.event_type != running_event.event_type
            or latest_running.job_id != running_event.job_id
            or latest_running.created_at != running_event.created_at
            or latest_running.payload_sha256 != running_event.payload_sha256
            or (
                record.state == "running"
                and (
                    latest.lease_expires_at is None
                    or latest.lease_expires_at.tzinfo is None
                    or latest.lease_expires_at <= datetime.now(UTC)
                )
            )
            or (
                terminal_event is not None
                and (
                    latest_terminal is None
                    or latest_terminal.event_id != terminal_event.event_id
                    or latest_terminal.event_type != terminal_event.event_type
                    or latest_terminal.job_id != terminal_event.job_id
                    or latest_terminal.created_at != terminal_event.created_at
                    or latest_terminal.payload_sha256 != terminal_event.payload_sha256
                )
            )
        ):
            raise ValueError("observational_method_core_owner_changed_during_resolution")
        return core_run_id, record.job_id

    def get_observational_method_run_projection(
        self,
        *,
        run_id: str,
        expected_job_id: str | None,
        tenant_id: str,
        cell_id: str | None,
    ) -> _DirectMethodExecutionRunProjection:
        """Read a current direct-method request and selection from fenced owner state.

        The route authorizes the selected review view before this lookup. It reads the
        durable job row, the small direct-run payload marker, and bounded intent and
        evidence artifacts. It never materializes method result arrays.
        """

        from polisyos.core.contracts.owned_attempt_anchor import OwnedAttemptAnchorRef
        from polisyos.core.contracts.runtime import (
            ContentAdmittedObservationalRunIntent,
            DirectMethodExecutionRequestSummary,
            DirectMethodExecutionRunProjection,
            DirectMethodExecutionSelection,
            DirectMethodExecutionTimeRoles,
            MethodExecutionCandidateOutcome,
            ObservationalRunIntent,
            _validate_method_execution_selection_wire_payload,
        )

        reader_at = datetime.now(UTC)

        def unavailable(
            limitation: Literal[
                "execution_outcome_not_established",
                "selection_persistence_not_established",
            ],
            *,
            request: DirectMethodExecutionRequestSummary | None = None,
            record: ControlJobRecord | None = None,
        ) -> DirectMethodExecutionRunProjection:
            roles = None
            if request is not None:
                roles = DirectMethodExecutionTimeRoles(
                    execution_started_at=record.started_at if record is not None else None,
                    execution_finished_at=record.finished_at if record is not None else None,
                    owner_verified_at=datetime.now(UTC),
                    reader_at=reader_at,
                )
            return DirectMethodExecutionRunProjection(
                status="unavailable",
                request=request,
                time_roles=roles,
                limitations=(limitation,),
            )

        try:
            source_read_scope = _reader_source_read_scope(tenant_id, cell_id)
            _require_source_read_owner(self._artifact_store, source_read_scope)
        except ValueError:
            return unavailable("execution_outcome_not_established")

        if not run_id or not tenant_id:
            return unavailable("execution_outcome_not_established")
        if not expected_job_id:
            return DirectMethodExecutionRunProjection(
                status="absent",
                limitations=("no_direct_method_request",),
            )
        try:
            record = self._control_store.get_job(expected_job_id)
            if record is None:
                return unavailable("execution_outcome_not_established")
            created = self._control_store.get_job_created_event_payload(record.job_id)
        except OSError, RuntimeError, TypeError, ValueError:
            return unavailable("execution_outcome_not_established")
        if (
            record.job_id != expected_job_id
            or record.run_id != run_id
            or created.get("job_id") != record.job_id
            or created.get("run_id") != run_id
            or created.get("job_kind") != record.kind
        ):
            return unavailable("execution_outcome_not_established", record=record)
        if record.kind != "workflow_run":
            return DirectMethodExecutionRunProjection(
                status="absent",
                limitations=("no_direct_method_request",),
            )
        execution_scope = created.get("execution_scope")
        if not isinstance(execution_scope, Mapping) or (
            execution_scope.get("tenant_id") != tenant_id
            or execution_scope.get("cell_id") != cell_id
        ):
            return unavailable("execution_outcome_not_established", record=record)
        marker = created.get(_OBSERVATIONAL_METHOD_INTENT_PAYLOAD_KEY)
        if not isinstance(marker, Mapping):
            raw_selection = record.method_execution_selection
            if isinstance(raw_selection, Mapping) and raw_selection.get("selection_kind") == (
                "direct_method"
            ):
                return DirectMethodExecutionRunProjection(
                    status="legacy_unbound",
                    limitations=("legacy_selection_unbound",),
                )
            return DirectMethodExecutionRunProjection(
                status="absent",
                limitations=("no_direct_method_request",),
            )
        try:
            requested_source_ref = ArtifactRef.model_validate(marker["requested_source_ref"])
            intent_ref = ArtifactRef.model_validate(marker["observational_run_intent_ref"])
            selection_digest = marker["observational_selection_digest"]
            if (
                requested_source_ref.manifest_profile_sha256 is None
                or intent_ref.manifest_profile_sha256 is None
                or type(selection_digest) is not str
            ):
                return unavailable("execution_outcome_not_established", record=record)
            intent = self._read_bounded_intent_model(
                intent_ref,
                model=ObservationalRunIntent,
            )
            if (
                intent.job_id != record.job_id
                or intent.run_id != run_id
                or intent.requested_source_ref != requested_source_ref
                or intent.resource_policy_ref is None
                or intent.resource_policy_ref.manifest_profile_sha256 is None
                or intent.selection_digest() != selection_digest
                or (
                    intent.method_version == "2.0.0"
                    and intent.method_fqn not in _OBSERVATIONAL_METHOD_FQN_V2
                )
                or (
                    intent.method_version != "2.0.0"
                    and intent.method_fqn != f"causal.hte.forest_dr@{intent.method_version}"
                )
            ):
                return unavailable("execution_outcome_not_established", record=record)
            resolved_params_bytes = json.dumps(
                intent.resolved_params,
                ensure_ascii=False,
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
            request_summary = DirectMethodExecutionRequestSummary(
                requested_source_ref=requested_source_ref,
                requested_intent_ref=intent_ref,
                resource_policy_ref=intent.resource_policy_ref,
                source_protocol=intent.protocol,
                method_fqn=intent.method_fqn,
                method_version=intent.method_version,
                owned_hte_request_context=intent.owned_hte_request_context,
                method_abi_digest=intent.method_abi_digest,
                method_build_digest=intent.method_build_digest,
                method_build_digest_scope=intent.method_build_digest_scope,
                resource_policy_digest=intent.resource_policy_digest,
                resolved_params_sha256=hashlib.sha256(resolved_params_bytes).hexdigest(),
                seed=intent.seed,
                seed_policy_revision=intent.seed_policy_revision,
                required_estimator_n_jobs=intent.resource_policy.required_estimator_n_jobs,
                max_manifest_bytes=intent.resource_policy.max_manifest_bytes,
                max_bytes=intent.resource_policy.max_bytes,
                max_depth=intent.resource_policy.max_depth,
                max_elements=intent.resource_policy.max_elements,
                requested_at=intent.created_at,
            )
        except OSError, RuntimeError, TypeError, ValueError:
            return unavailable("execution_outcome_not_established", record=record)

        def time_roles(
            *,
            admitted_at: datetime | None = None,
            owner_verified_at: datetime | None = None,
        ) -> DirectMethodExecutionTimeRoles:
            return DirectMethodExecutionTimeRoles(
                admitted_at=admitted_at,
                execution_started_at=record.started_at,
                execution_finished_at=record.finished_at,
                owner_verified_at=owner_verified_at or datetime.now(UTC),
                reader_at=reader_at,
            )

        if record.state in {"pending", "queued", "running"}:
            return DirectMethodExecutionRunProjection(
                status="accepted_pending",
                request=request_summary,
                time_roles=time_roles(),
                limitations=("candidate_execution_pending",),
            )
        if record.state == "failed":
            try:
                terminal_event = self._control_store.get_job_terminal_source_event_record(
                    record.job_id
                )
                terminal_payload = getattr(terminal_event, "payload", None)
                if (
                    getattr(terminal_event, "event_type", None) == "job_failed"
                    and isinstance(terminal_payload, Mapping)
                    and terminal_payload.get("owned_attempt_failure_disposition") == "input_refused"
                ):
                    anchor_ref = OwnedAttemptAnchorRef.model_validate(
                        terminal_payload.get("owned_attempt_anchor_ref"), strict=True
                    )
                    refusal_association = self.resolve_owned_attempt_anchor_refusal_association(
                        anchor_ref=anchor_ref
                    )
                    if (
                        refusal_association.job_id != record.job_id
                        or refusal_association.run_id != run_id
                        or refusal_association.attempt != record.attempt
                        or not _same_selected_artifact_ref(
                            refusal_association.requested_source_ref,
                            requested_source_ref,
                        )
                        or not _same_selected_artifact_ref(
                            refusal_association.observational_run_intent_ref,
                            intent_ref,
                        )
                        or not _same_selected_artifact_ref(
                            refusal_association.resource_policy_ref,
                            intent.resource_policy_ref,
                        )
                        or refusal_association.job_failed_event.event_id != terminal_event.event_id
                        or refusal_association.job_failed_event.payload_sha256
                        != terminal_event.payload_sha256
                    ):
                        return unavailable(
                            "execution_outcome_not_established",
                            request=request_summary,
                            record=record,
                        )
                    return DirectMethodExecutionRunProjection(
                        status="input_refused",
                        request=request_summary,
                        input_refusal=refusal_association,
                        time_roles=time_roles(owner_verified_at=refusal_association.verified_at),
                        refusal_code="observational_input_refused",
                        limitations=("input_refused_before_dispatch",),
                    )
            except OSError, RuntimeError, TypeError, ValueError:
                return unavailable(
                    "execution_outcome_not_established",
                    request=request_summary,
                    record=record,
                )
            return DirectMethodExecutionRunProjection(
                status="execution_failed",
                request=request_summary,
                time_roles=time_roles(),
                limitations=("execution_outcome_not_established",),
            )
        if record.state != "completed" or record.method_execution_selection is None:
            return unavailable(
                "selection_persistence_not_established",
                request=request_summary,
                record=record,
            )
        try:
            selection = _validate_method_execution_selection_wire_payload(
                record.method_execution_selection
            )
            if type(selection) is not DirectMethodExecutionSelection:
                return unavailable(
                    "selection_persistence_not_established",
                    request=request_summary,
                    record=record,
                )
            if (
                selection.job_id != record.job_id
                or selection.run_id != run_id
                or selection.attempt != record.attempt
                or selection.observational_run_intent_ref != intent_ref
                or selection.requested_source_ref != requested_source_ref
                or selection.selection_digest != selection_digest
                or selection.method_fqn != request_summary.method_fqn
                or selection.method_version != request_summary.method_version
            ):
                return unavailable(
                    "selection_persistence_not_established",
                    request=request_summary,
                    record=record,
                )
            self._validate_direct_method_execution_selection_artifacts(
                selection, source_scope=source_read_scope
            )
            is_successor_selection = selection.method_fqn in _OBSERVATIONAL_METHOD_FQN_V2
            if is_successor_selection:
                if (
                    selection.candidate_outcome is not None
                    or selection.owned_attempt_anchor_ref is None
                    or selection.hte is None
                ):
                    return unavailable(
                        "selection_persistence_not_established",
                        request=request_summary,
                        record=record,
                    )
            elif type(selection.candidate_outcome) is not MethodExecutionCandidateOutcome:
                return unavailable(
                    "selection_persistence_not_established",
                    request=request_summary,
                    record=record,
                )
            admitted_intent = self._read_bounded_intent_model(
                selection.content_admitted_intent_ref,
                model=ContentAdmittedObservationalRunIntent,
            )
            if (
                admitted_intent.job_id != record.job_id
                or admitted_intent.run_id != run_id
                or admitted_intent.attempt != record.attempt
                or admitted_intent.requested_intent_ref != intent_ref
                or admitted_intent.selection_digest != selection_digest
            ):
                return unavailable(
                    "selection_persistence_not_established",
                    request=request_summary,
                    record=record,
                )
            if is_successor_selection:
                if selection.hte is None:
                    return unavailable(
                        "selection_persistence_not_established",
                        request=request_summary,
                        record=record,
                    )
                projection_association = self.resolve_owned_attempt_anchor_projection_association(
                    run_id=run_id,
                    expected_job_id=record.job_id,
                    tenant_id=tenant_id,
                    cell_id=cell_id,
                )
                summary_bytes = json.dumps(
                    selection.hte.model_dump(mode="json"),
                    ensure_ascii=False,
                    allow_nan=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
                expected_summary_sha256 = hashlib.sha256(summary_bytes).hexdigest()
                summary_ref_pairs = (
                    (
                        projection_association.anchor_ref,
                        selection.hte.owned_attempt_anchor_ref,
                    ),
                    (projection_association.outcome_ref, selection.hte.hte_outcome_ref),
                    (
                        projection_association.source_data_ref,
                        selection.hte.source_data_ref,
                    ),
                    (
                        projection_association.resource_policy_ref,
                        selection.hte.resource_evidence.owner_policy_ref,
                    ),
                    (
                        projection_association.method_result_ref,
                        selection.hte.method_result_ref,
                    ),
                    (
                        projection_association.method_evidence_ref,
                        selection.hte.method_evidence_ref,
                    ),
                    (
                        projection_association.point_result_ref,
                        selection.hte.point_result_ref,
                    ),
                    (
                        projection_association.hte_result_ref,
                        selection.hte.hte_result_ref,
                    ),
                    (
                        projection_association.inference_basis_ref,
                        selection.hte.inference_basis_ref,
                    ),
                    (
                        projection_association.refusal_diagnostic_ref,
                        selection.hte.refusal_diagnostic_ref,
                    ),
                )
                if (
                    projection_association.status != "owner_projection_reconciled"
                    or projection_association.content_validation_status
                    != "worker_admitted_not_recomputed"
                    or projection_association.manifest_identity_status != "independently_reconciled"
                    or projection_association.job_id != record.job_id
                    or projection_association.run_id != run_id
                    or projection_association.attempt != record.attempt
                    or projection_association.tenant_id != tenant_id
                    or projection_association.cell_id != cell_id
                    or projection_association.outcome_kind != selection.hte.kind
                    or projection_association.selected_summary_sha256 != expected_summary_sha256
                    or projection_association.job_completed_event.event_type != "job_completed"
                    or projection_association.job_completed_event.job_id != record.job_id
                    or projection_association.invocation_basis_ref is not None
                    or any(
                        not _same_optional_artifact_ref_payload(proof_ref, summary_ref)
                        for proof_ref, summary_ref in summary_ref_pairs
                    )
                ):
                    return unavailable(
                        "selection_persistence_not_established",
                        request=request_summary,
                        record=record,
                    )
        except OSError, RuntimeError, TypeError, ValueError:
            return unavailable(
                "selection_persistence_not_established",
                request=request_summary,
                record=record,
            )
        return DirectMethodExecutionRunProjection(
            status="selected",
            request=request_summary,
            selection=selection,
            time_roles=time_roles(admitted_at=admitted_intent.admitted_at),
            limitations=selection.limitations,
        )

    def read_current_admitted_method_metric_projection(
        self,
        *,
        run_id: str,
        tenant_id: str,
        cell_id: str,
    ) -> _CurrentMethodMetricProjectionReadResult:
        """Read the current owner-selected AD01 projection with bounded CAS reads."""
        from polisyos.scientist.nodes.builtins.decide.policy_runtime_method_metrics import (
            _MethodMetricProjectionArtifactReader,
            read_current_admitted_method_metric_projection,
        )

        store = _require_bounded_store_protocol(
            self._artifact_store,
            _MethodMetricProjectionArtifactReader,
            limits=self._observational_read_limits(),
            refusal_code="canon_profile_bounded_stream_unavailable",
            failure_stage="method_metric_projection_reader_preflight",
        )
        return read_current_admitted_method_metric_projection(
            store,
            owner=self,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )

    def read_current_completed_ex_ante_candidate_score(
        self,
        *,
        run_id: str,
        tenant_id: str,
        cell_id: str,
        require_restricted_exante_call_witness: bool = False,
        restricted_exante_call_collector: list[Any] | None = None,
        aggregate_read_budget: _ProjectionReadBudget | None = None,
    ) -> MethodMetricCandidateScore:
        """Reopen one authorized completed source and recompute a candidate score."""
        from polisyos.core.contracts.runtime import MethodMetricCandidateScore
        from polisyos.scientist.nodes.builtins.decide.policy_runtime_method_metrics import (
            _MethodMetricProjectionArtifactStore,
            read_completed_admitted_method_metric_projection,
            recompute_completed_ex_ante_rank_projection,
        )

        def limited(reason: str) -> MethodMetricCandidateScore:
            return MethodMetricCandidateScore(status="verification_missing", limitations=(reason,))

        try:
            selection = self.get_method_execution_selection(
                run_id=run_id,
                tenant_id=tenant_id,
                cell_id=cell_id,
                aggregate_read_budget=aggregate_read_budget,
            )
            candidate_ref = getattr(selection, "source_candidate_ref", None)
            if not isinstance(candidate_ref, ArtifactRef):
                return limited("completed_candidate_selection_not_established")
            store = _require_bounded_store_protocol(
                self._artifact_store,
                _MethodMetricProjectionArtifactStore,
                limits=self._observational_read_limits(),
                refusal_code="canon_profile_bounded_stream_unavailable",
                failure_stage="completed_ex_ante_rank_reader_preflight",
            )
            read = read_completed_admitted_method_metric_projection(
                store,
                owner=self,
                source_run_id=run_id,
                candidate_ref=candidate_ref,
                tenant_id=tenant_id,
                cell_id=cell_id,
                aggregate_read_budget=aggregate_read_budget,
            )
            if read.status != "selected" or read.basis is None:
                return limited("completed_candidate_selection_not_established")
            basis = read.basis
            identity = (
                basis.cache_source_identity(),
                basis.candidate_ref,
                basis.source_state_ref,
                basis.vector_ref,
                basis.verifier_revision,
                basis.verifier_implementation_sha256,
            )
            score = recompute_completed_ex_ante_rank_projection(
                store,
                basis=basis,
                candidate_ref=candidate_ref,
                require_restricted_exante_call_witness=require_restricted_exante_call_witness,
                restricted_exante_call_collector=restricted_exante_call_collector,
                aggregate_read_budget=aggregate_read_budget,
            )
            if score.status != "selected":
                return limited("completed_ex_ante_profile_not_established")
            # The source may have been revoked or replaced while the bounded
            # replay was running. Reselect through Runtime before emission.
            current = read_completed_admitted_method_metric_projection(
                store,
                owner=self,
                source_run_id=run_id,
                candidate_ref=candidate_ref,
                tenant_id=tenant_id,
                cell_id=cell_id,
                aggregate_read_budget=aggregate_read_budget,
            )
            if current.status != "selected" or current.basis is None:
                return limited("completed_candidate_selection_no_longer_current")
            basis = current.basis
            if (
                basis.cache_source_identity(),
                basis.candidate_ref,
                basis.source_state_ref,
                basis.vector_ref,
                basis.verifier_revision,
                basis.verifier_implementation_sha256,
            ) != identity:
                return limited("completed_candidate_selection_changed_during_replay")
            return MethodMetricCandidateScore(
                status="selected",
                candidate_ref=candidate_ref,
                source_vector_ref=basis.vector_ref,
                minimized_score=score.minimized_score,
                maximizing_coordinate=score.maximizing_coordinate,
                comparison_contract_sha256=score.comparison_contract_sha256,
            )
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
            return limited("completed_candidate_source_replay_unavailable")

    def _read_current_completed_ex_ante_comparison_basis(
        self,
        *,
        run_id: str,
        tenant_id: str,
        cell_id: str,
    ) -> tuple[str, int, ArtifactRef | None, CompletedExAnteComparisonRequest | None]:
        """Read the exact immutable owner basis; never infer targets from a consumer declaration."""
        from polisyos.core.artifacts import read_core_json_artifact_bounded
        from polisyos.core.artifacts.canonical_profile import validate_core_model_bounded_read
        from polisyos.core.contracts.runtime import (
            CompletedExAnteComparisonRequest,
            DirectMethodExecutionSelection,
        )
        from polisyos.scientist.nodes.builtins.decide.policy_runtime_method_metrics import (
            _MethodMetricProjectionArtifactStore,
        )
        from polisyos.scientist.orchestration.engine.state import ExperimentState

        record = self._control_store.get_unique_completed_job_by_run_and_kind(
            run_id=run_id, kind="workflow_run"
        )
        if record is None:
            raise ValueError("completed_comparison_run_not_established")
        created = self._control_store.get_job_created_event_payload(record.job_id)
        scope = created.get("execution_scope")
        if (
            created.get("job_id") != record.job_id
            or created.get("run_id") != run_id
            or created.get("job_kind") != "workflow_run"
            or not isinstance(scope, Mapping)
            or scope.get("tenant_id") != tenant_id
            or scope.get("cell_id") != cell_id
        ):
            raise ValueError("completed_comparison_run_scope_not_established")
        selection = self.get_method_execution_selection(
            run_id=run_id, tenant_id=tenant_id, cell_id=cell_id
        )
        if isinstance(selection, DirectMethodExecutionSelection):
            return record.job_id, record.attempt, None, None
        state_ref = self._terminal_experiment_state_ref_for_control_job(
            job_id=record.job_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        if state_ref is None:
            raise ValueError("completed_comparison_run_state_not_established")
        store = _require_bounded_store_protocol(
            self._artifact_store,
            _MethodMetricProjectionArtifactStore,
            limits=self._observational_read_limits(),
            refusal_code="canon_profile_bounded_stream_unavailable",
            failure_stage="completed_ex_ante_comparison_reader_preflight",
        )
        read = read_core_json_artifact_bounded(
            store, state_ref, limits=self._observational_read_limits()
        )
        schema = read.manifest.artifact_schema
        if (
            read.manifest.kind != "scientist.experiment_state"
            or read.manifest.media_type != "application/json"
            or schema is None
            or schema.name != "polisyos.scientist.orchestration.engine.ExperimentState"
        ):
            raise ValueError("completed_comparison_run_state_contract_invalid")
        state = validate_core_model_bounded_read(ExperimentState, read)
        if state.run_id != run_id or state.schema_version != schema.version:
            raise ValueError("completed_comparison_run_state_binding_invalid")
        if "policy_search_completed_ex_ante_comparison" not in state.params:
            return record.job_id, record.attempt, state_ref, None
        try:
            request = CompletedExAnteComparisonRequest.model_validate(
                state.params["policy_search_completed_ex_ante_comparison"]
            )
        except (TypeError, ValueError):
            raise ValueError("completed_comparison_run_comparison_request_invalid") from None
        return record.job_id, record.attempt, state_ref, request

    def read_current_completed_ex_ante_comparison(
        self,
        *,
        run_id: str,
        tenant_id: str,
        cell_id: str,
    ) -> CompletedExAnteCandidateRanking | None:
        """Replay the same immutable comparison basis used by HTTP target admission."""
        from types import SimpleNamespace

        from polisyos.core.contracts.runtime import CompletedExAnteCandidateRanking
        from polisyos.scientist.methods.search.pareto_registry import ParetoRegistry
        from polisyos.scientist.nodes.builtins.decide.policy_runtime_method_metrics import (
            _MethodMetricProjectionArtifactStore,
        )

        def limited(reason: str) -> CompletedExAnteCandidateRanking:
            return CompletedExAnteCandidateRanking(
                status="verification_missing", limitations=(reason,)
            )

        try:
            basis = self._read_current_completed_ex_ante_comparison_basis(
                run_id=run_id, tenant_id=tenant_id, cell_id=cell_id
            )
            _job_id, _attempt, _state_ref, request = basis
            if request is None:
                return None
            store = _require_bounded_store_protocol(
                self._artifact_store,
                _MethodMetricProjectionArtifactStore,
                limits=self._observational_read_limits(),
                refusal_code="canon_profile_bounded_stream_unavailable",
                failure_stage="completed_ex_ante_comparison_reader_preflight",
            )
            context = SimpleNamespace(
                store=store,
                method_metric_selection_owner=self,
                run=SimpleNamespace(tenant_id=tenant_id, cell_id=cell_id),
            )
            result = ParetoRegistry.rank_completed_ex_ante_candidates(
                ctx=context, sources=request.sources
            )
            if (
                self._read_current_completed_ex_ante_comparison_basis(
                    run_id=run_id, tenant_id=tenant_id, cell_id=cell_id
                )
                != basis
            ):
                return limited("completed_comparison_run_changed_during_comparison")
            return result
        except ValueError as exc:
            if exc.args == ("completed_comparison_run_comparison_request_invalid",):
                return CompletedExAnteCandidateRanking(
                    status="invalid",
                    limitations=("completed_comparison_run_comparison_request_invalid",),
                )
            return limited("completed_comparison_run_comparison_read_unavailable")
        except (AttributeError, OSError, RuntimeError, TypeError):
            return limited("completed_comparison_run_comparison_read_unavailable")

    def resolve_completed_method_metric_selection(
        self,
        *,
        source_run_id: str,
        candidate_ref: ArtifactRef,
        tenant_id: str,
        cell_id: str | None,
        aggregate_read_budget: _TerminalReadBudget | None = None,
    ) -> CompletedMethodMetricSource | None:
        """Resolve an exact completed graph source for an authorized follow-up.

        ``source_run_id`` and ``candidate_ref`` are lookup keys only. The method
        returns a selection only after the completed Runtime owner, creation scope,
        terminal Core source-state output, verified AD01 association, and full
        candidate reference all agree.
        """
        from polisyos.core.contracts.runtime import GraphMethodExecutionSelection

        if (
            not source_run_id
            or not tenant_id
            or not isinstance(candidate_ref, ArtifactRef)
            or candidate_ref.kind != "scientist.policy_design.candidate"
            or candidate_ref.media_type != "application/json"
            or candidate_ref.manifest_profile_sha256 is None
        ):
            return None
        selection = self.get_method_execution_selection(
            run_id=source_run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            aggregate_read_budget=aggregate_read_budget,
        )
        if (
            not isinstance(selection, GraphMethodExecutionSelection)
            or selection.metric_verification_status != "verified"
            or selection.method_metric_projection is None
            or selection.source_candidate_ref is None
            or selection.source_experiment_state_ref is None
            or selection.source_candidate_ref != candidate_ref
        ):
            return None
        return CompletedMethodMetricSource(
            source_run_id=source_run_id,
            source_candidate_ref=selection.source_candidate_ref,
            source_experiment_state_ref=selection.source_experiment_state_ref,
            selection=selection,
        )

    @staticmethod
    def _completed_hte_source_invalidation_dedupe_key(
        *,
        source_run_id: str,
        source_job_id: str,
        source_attempt: int,
        completed_event_id: int,
        completed_event_payload_sha256: str,
    ) -> str:
        """Bind idempotency to the exact owner-selected completion event."""
        return _control_hte_invalidation_dedupe_key(
            source_run_id=source_run_id,
            source_job_id=source_job_id,
            source_attempt=source_attempt,
            completed_event_id=completed_event_id,
            completed_event_payload_sha256=completed_event_payload_sha256,
        )

    def _completed_hte_source_validity_request(
        self,
        *,
        job_id: str,
    ) -> DecisionValidityEventRequest | None:
        """Recompute the sole admitted invalidation from persisted owner state."""
        from polisyos.core.contracts.runtime import (
            DirectMethodExecutionHTESummary,
            DirectMethodExecutionSelection,
            _validate_method_execution_selection_wire_payload,
        )

        record = self._control_store.get_job(job_id)
        if (
            record is None
            or record.kind != "workflow_run"
            or record.state != "completed"
            or type(record.job_id) is not str
            or record.job_id != job_id
            or type(record.run_id) is not str
            or not record.run_id
            or type(record.attempt) is not int
            or record.attempt < 1
            or not isinstance(record.method_execution_selection, Mapping)
        ):
            return None
        event = self._control_store.get_job_terminal_source_event_record(job_id)
        if (
            event is None
            or event.job_id != record.job_id
            or event.event_type != "job_completed"
            or type(event.event_id) is not int
            or event.event_id < 1
            or event.payload.get("state") != "completed"
            or type(event.payload.get("attempt")) is not int
            or event.payload.get("attempt") != record.attempt
            or event.payload.get("method_execution_selection") != record.method_execution_selection
        ):
            return None
        try:
            selected = _validate_method_execution_selection_wire_payload(
                record.method_execution_selection
            )
        except TypeError, ValueError:
            return None
        if (
            type(selected) is not DirectMethodExecutionSelection
            or selected.method_version != "2.0.0"
            or type(selected.hte) is not DirectMethodExecutionHTESummary
            or selected.job_id != record.job_id
            or selected.run_id != record.run_id
            or selected.attempt != record.attempt
        ):
            return None

        dependency_key = f"hte_completed_source_run:{record.run_id}"
        try:
            dedupe_key = self._completed_hte_source_invalidation_dedupe_key(
                source_run_id=record.run_id,
                source_job_id=record.job_id,
                source_attempt=record.attempt,
                completed_event_id=event.event_id,
                completed_event_payload_sha256=event.payload_sha256,
            )
        except ValueError:
            return None
        return DecisionValidityEventRequest(
            trigger_type=DecisionTriggerType.METRIC_INVALIDATION,
            status=DecisionValidityStatus.STALE,
            reason="completed_hte_source_owner_selection_updated",
            dependency_keys=[dependency_key],
            source_ref=(
                f"control-job-event:{record.job_id}:{event.event_id}:{event.payload_sha256}"
            ),
            dedupe_key=dedupe_key,
            occurred_at=event.created_at,
            payload={
                "source_run_id": record.run_id,
                "source_job_id": record.job_id,
                "source_attempt": record.attempt,
                "completed_event_id": event.event_id,
                "completed_event_payload_sha256": event.payload_sha256,
            },
        )

    @staticmethod
    def _completed_hte_source_validity_event_id(*, dedupe_key: str) -> str:
        """Derive one stable event ID so a retry can finish its notification row."""
        if type(dedupe_key) is not str or not dedupe_key:
            raise ValueError("completed_hte_source_dedupe_key_invalid")
        digest = hashlib.sha256(dedupe_key.encode("utf-8")).hexdigest()
        return f"decision_evt_{digest}"

    def _dispatch_completed_hte_source_validity_for_job(self, *, job_id: str) -> None:
        """Try the exact durable completion intent once after its transaction commits."""
        try:
            event = self._control_store.get_job_terminal_source_event_record(job_id)
            if event is None or event.event_type != "job_completed":
                return
            delivery = self._control_store.get_outbox_topic_event(
                topic=_COMPLETED_HTE_VALIDITY_OUTBOX_TOPIC,
                event_key=f"{job_id}:job_completed:{event.event_id}",
                job_id=job_id,
            )
            if delivery is not None and delivery.state == "pending":
                self._deliver_completed_hte_source_validity_outbox(delivery)
        except Exception:
            logger.exception("Completed HTE DecisionValidity dispatch read failed for %s", job_id)

    def reconcile_pending_completed_hte_source_validity_events(self) -> int:
        """Retry a bounded page of durable completion intents from one frozen watermark."""
        page_size = 25
        cursor = self._completed_hte_validity_outbox_cursor
        watermark = self._completed_hte_validity_outbox_watermark
        try:
            if watermark is None:
                watermark = self._control_store.get_outbox_topic_delivery_watermark(
                    topic=_COMPLETED_HTE_VALIDITY_OUTBOX_TOPIC
                )
                cursor = 0
            if watermark == 0:
                self._completed_hte_validity_outbox_cursor = None
                self._completed_hte_validity_outbox_watermark = None
                return 0
            page = self._control_store.list_pending_outbox_topic_delivery_page(
                topic=_COMPLETED_HTE_VALIDITY_OUTBOX_TOPIC,
                limit=page_size,
                after_sequence_id=cursor if cursor is not None else 0,
                through_sequence_id=watermark,
            )
        except Exception:
            logger.exception("Completed HTE DecisionValidity outbox page read failed")
            self._completed_hte_validity_outbox_cursor = None
            self._completed_hte_validity_outbox_watermark = None
            return 0
        if not page:
            self._completed_hte_validity_outbox_cursor = None
            self._completed_hte_validity_outbox_watermark = None
            return 0
        acknowledged = 0
        for _, delivery in page:
            if self._deliver_completed_hte_source_validity_outbox(delivery):
                acknowledged += 1
        if len(page) == page_size:
            self._completed_hte_validity_outbox_cursor = page[-1][0]
            self._completed_hte_validity_outbox_watermark = watermark
        else:
            self._completed_hte_validity_outbox_cursor = None
            self._completed_hte_validity_outbox_watermark = None
        return acknowledged

    def _deliver_completed_hte_source_validity_outbox(
        self,
        delivery: ControlOutboxRecord,
    ) -> bool:
        """Publish only a request that exactly matches current persisted source custody."""

        from pydantic import TypeAdapter

        from polisyos.core.contracts.runtime import _validate_strict_json_wire_payload
        from polisyos.core.security import tenant_scope

        def leave_pending(reason_code: str) -> bool:
            try:
                self._control_store.record_outbox_delivery_failure(
                    event_id=delivery.event_id,
                    reason_code=reason_code,
                )
            except Exception:
                logger.exception(
                    "Completed HTE DecisionValidity failure receipt was not retained for %s",
                    delivery.event_id,
                )
            return False

        if (
            delivery.topic != _COMPLETED_HTE_VALIDITY_OUTBOX_TOPIC
            or delivery.state != "pending"
            or not delivery.job_id
            or not delivery.run_id
        ):
            return leave_pending("completed_hte_validity_outbox_identity_not_established")
        expected = self._completed_hte_source_validity_request(job_id=delivery.job_id)
        if expected is None or expected.payload.get("source_run_id") != delivery.run_id:
            return leave_pending("completed_hte_validity_source_not_established")
        try:
            queued = _validate_strict_json_wire_payload(
                delivery.payload,
                TypeAdapter(DecisionValidityEventRequest),
                invalid_code="completed_hte_validity_outbox_payload_invalid",
            )
        except Exception:
            return leave_pending("completed_hte_validity_outbox_payload_invalid")
        if (
            queued != expected
            or delivery.event_key
            != f"{delivery.job_id}:job_completed:{expected.payload.get('completed_event_id')}"
        ):
            return leave_pending("completed_hte_validity_outbox_payload_owner_mismatch")
        try:
            scope = self._control_store.historical_completed_job_execution_scope(
                job_id=delivery.job_id,
                expected_run_id=delivery.run_id,
            )
            if scope.status != "established" or not scope.tenant_id:
                return leave_pending("completed_hte_validity_execution_scope_not_established")
            with (
                clear_tenant_context(),
                tenant_scope(None, tenant_id=scope.tenant_id, cell_id=scope.cell_id),
            ):
                self.publish_decision_validity_event(
                    expected,
                    event_id=self._completed_hte_source_validity_event_id(
                        dedupe_key=expected.dedupe_key or ""
                    ),
                    completed_hte_delivery=True,
                )
            self._control_store.mark_outbox_published(event_id=delivery.event_id)
        except ControlJobExecutionAdmissionError:
            return leave_pending("completed_hte_validity_execution_scope_not_established")
        except Exception:
            logger.exception(
                "Completed HTE DecisionValidity delivery failed for %s",
                delivery.event_id,
            )
            return leave_pending("completed_hte_validity_delivery_failed")
        return True

    def _dispatch_n4_advisory_memory_retention_for_job(self, *, job_id: str) -> None:
        """Try the exact effect row after its job-completion transaction commits."""
        try:
            terminal = self._control_store.get_job_terminal_source_event_record(job_id)
            if terminal.event_type != "job_completed":
                return
            delivery = self._control_store.get_outbox_topic_event(
                topic=_N4_ADVISORY_MEMORY_RETENTION_OUTBOX_TOPIC,
                event_key=f"{job_id}:job_completed:{terminal.event_id}",
                job_id=job_id,
            )
            if delivery is not None and delivery.state == "pending":
                self._deliver_n4_advisory_memory_retention_outbox(delivery)
        except Exception:
            logger.exception("N4 advisory memory completion dispatch read failed for %s", job_id)

    def reconcile_pending_n4_advisory_memory_retention_events(self) -> int:
        """Retry one bounded topic page through Runtime's shared outbox order."""
        page_size = 25
        cursor = self._n4_advisory_memory_retention_outbox_cursor
        watermark = self._n4_advisory_memory_retention_outbox_watermark
        try:
            if watermark is None:
                watermark = self._control_store.get_outbox_topic_delivery_watermark(
                    topic=_N4_ADVISORY_MEMORY_RETENTION_OUTBOX_TOPIC
                )
                cursor = 0
            if watermark == 0:
                self._n4_advisory_memory_retention_outbox_cursor = None
                self._n4_advisory_memory_retention_outbox_watermark = None
                return 0
            page = self._control_store.list_pending_outbox_topic_delivery_page(
                topic=_N4_ADVISORY_MEMORY_RETENTION_OUTBOX_TOPIC,
                limit=page_size,
                after_sequence_id=cursor if cursor is not None else 0,
                through_sequence_id=watermark,
            )
        except Exception:
            logger.exception("N4 advisory memory outbox page read failed")
            self._n4_advisory_memory_retention_outbox_cursor = None
            self._n4_advisory_memory_retention_outbox_watermark = None
            return 0
        if not page:
            self._n4_advisory_memory_retention_outbox_cursor = None
            self._n4_advisory_memory_retention_outbox_watermark = None
            return 0
        acknowledged = 0
        for _, delivery in page:
            if self._deliver_n4_advisory_memory_retention_outbox(delivery):
                acknowledged += 1
        if len(page) == page_size:
            self._n4_advisory_memory_retention_outbox_cursor = page[-1][0]
            self._n4_advisory_memory_retention_outbox_watermark = watermark
        else:
            self._n4_advisory_memory_retention_outbox_cursor = None
            self._n4_advisory_memory_retention_outbox_watermark = None
        return acknowledged

    def _deliver_n4_advisory_memory_retention_outbox(
        self,
        delivery_record: ControlOutboxRecord,
    ) -> bool:
        """Reconcile a pending N4 request and apply its advisory registry effect."""
        from pydantic import TypeAdapter

        from polisyos.core.artifacts import read_core_json_artifact, read_core_manifest_profile
        from polisyos.core.contracts.runtime import _validate_strict_json_wire_payload
        from polisyos.core.security import TenantContext
        from polisyos.runtime.http.services.control.generation_cycle import (
            CompiledRecursiveGenerationCycleRun,
            N4AdvisoryMemoryRetentionDeliveryV1,
            N4AdvisoryMemoryRetentionProfileSelectionV1,
            _publish_n4_owner_bound_search_cue,
        )
        from polisyos.runtime.quality.generation_source import GenerationSourceRepository

        def leave_pending(reason_code: str) -> bool:
            try:
                self._control_store.record_outbox_delivery_failure(
                    event_id=delivery_record.event_id,
                    reason_code=reason_code,
                )
            except Exception:
                logger.exception(
                    "N4 advisory memory failure receipt was not retained for %s",
                    delivery_record.event_id,
                )
            return False

        if (
            delivery_record.topic != _N4_ADVISORY_MEMORY_RETENTION_OUTBOX_TOPIC
            or delivery_record.state != "pending"
            or not delivery_record.job_id
            or not delivery_record.run_id
        ):
            return leave_pending("n4_advisory_memory_outbox_identity_not_established")
        try:
            selected = _validate_strict_json_wire_payload(
                delivery_record.payload,
                TypeAdapter(N4AdvisoryMemoryRetentionDeliveryV1),
                invalid_code="n4_advisory_memory_outbox_payload_invalid",
            )
        except Exception:
            return leave_pending("n4_advisory_memory_outbox_payload_invalid")
        if (
            selected.job_id != delivery_record.job_id
            or selected.run_id != delivery_record.run_id
            or delivery_record.event_key
            != f"{selected.job_id}:job_completed:{selected.completed_event_id}"
        ):
            return leave_pending("n4_advisory_memory_outbox_payload_owner_mismatch")

        try:
            job = self._control_store.get_job(selected.job_id)
            if (
                job is None
                or job.kind != "natural_language_run"
                or job.state != "completed"
                or job.job_id != selected.job_id
                or job.run_id != selected.run_id
                or job.attempt != selected.attempt
                or job.finished_at is None
                or job.lease_owner is not None
                or job.lease_expires_at is not None
            ):
                return leave_pending("n4_advisory_memory_current_job_not_selected")
            if job.payload_ref != str(selected.selected_request_ref.artifact_id):
                return leave_pending("n4_advisory_memory_current_job_payload_ref_mismatch")
            scope = self._control_store.historical_completed_job_execution_scope(
                job_id=job.job_id,
                expected_run_id=selected.run_id,
            )
            terminal = self._control_store.get_job_terminal_source_event_record(job.job_id)
            created = self._control_store.get_job_created_event_payload(job.job_id)
            completed_outbox = self._control_store.get_job_completed_outbox_event(job.job_id)
        except Exception:
            logger.exception(
                "N4 advisory memory durable owner re-read failed for %s",
                delivery_record.event_id,
            )
            return leave_pending("n4_advisory_memory_durable_owner_read_failed")

        from polisyos.core.artifacts import artifact_ref_identity_key

        try:
            selected_request_ref = ArtifactRef.model_validate(
                created.get("nl_request_payload_artifact_ref"), strict=True
            )
            selected_retention = N4AdvisoryMemoryRetentionProfileSelectionV1.model_validate(
                created.get("n4_advisory_memory_retention_selection"),
                strict=True,
            )
        except (TypeError, ValueError):
            return leave_pending("n4_advisory_memory_creation_selection_invalid")
        if completed_outbox is None:
            return leave_pending("n4_advisory_memory_current_owner_mismatch")
        actor_subject_sha256 = (
            "sha256:" + hashlib.sha256(scope.actor_subject.encode("utf-8")).hexdigest()
            if scope.actor_subject
            else None
        )
        completed_progress = completed_outbox.payload.get("progress")
        compiled_ref_data = (
            completed_progress.get("compiled_recursive_generation_cycle_artifact_ref")
            if isinstance(completed_progress, Mapping)
            else None
        )
        try:
            completed_compiled_ref = ArtifactRef.model_validate(compiled_ref_data, strict=True)
        except (TypeError, ValueError):
            return leave_pending("n4_advisory_memory_compiled_artifact_not_selected")
        if (
            scope.status != "established"
            or scope.actor_authenticated is not True
            or scope.tenant_id != selected.tenant_id
            or scope.cell_id != selected.cell_id
            or actor_subject_sha256 != selected.actor_subject_sha256
            or terminal.event_type != "job_completed"
            or terminal.event_id != selected.completed_event_id
            or terminal.payload_sha256 != selected.completed_event_payload_sha256
            or terminal.payload.get("attempt") != selected.attempt
            or terminal.payload.get("lease_owner") != selected.worker_id
            or selected_request_ref != selected.selected_request_ref
            or job.payload_ref != str(selected_request_ref.artifact_id)
            or selected_retention.tenant_id != selected.tenant_id
            or selected_retention.cell_id != selected.cell_id
            or selected_retention.purpose != selected.purpose
            or selected_retention.retention_rule_id != selected.retention_rule_id
            or selected_retention.retention_rule_version != selected.retention_rule_version
            or selected_retention.lesson_registry_root_sha256
            != selected.lesson_registry_root_sha256
            or created.get("payload_ref") != job.payload_ref
            or created.get("run_id") != job.run_id
            or created.get("submitted_by") != scope.actor_subject
            or completed_outbox.topic != "control.job.completed"
            or completed_outbox.event_key != f"{job.job_id}:job_completed"
            or (completed_outbox.job_id, completed_outbox.run_id) != (job.job_id, job.run_id)
            or completed_outbox.payload.get("attempt") != selected.attempt
            or completed_outbox.payload.get("lease_owner") != selected.worker_id
            or completed_progress != job.progress
            or artifact_ref_identity_key(completed_compiled_ref)
            != artifact_ref_identity_key(selected.compiled_artifact_ref)
        ):
            return leave_pending("n4_advisory_memory_current_owner_mismatch")

        try:
            with self._install_execution_scope(scope):
                request_payload = self._load_control_nl_job_payload(job)
        except Exception:
            logger.exception(
                "N4 advisory memory durable owner request read failed for %s",
                delivery_record.event_id,
            )
            return leave_pending("n4_advisory_memory_durable_owner_read_failed")
        if (
            request_payload.get("execution_intent_binding")
            != created.get("execution_intent_binding")
            or request_payload.get("run_id") != job.run_id
            or request_payload.get("tenant_id") != scope.tenant_id
            or request_payload.get("cell_id") != scope.cell_id
        ):
            return leave_pending("n4_advisory_memory_current_owner_mismatch")

        try:
            profile = self._registry_providers.advisory_memory_profile_for(
                TenantContext(tenant_id=scope.tenant_id, cell_id=scope.cell_id)
            )
            if profile is None:
                return leave_pending("n4_advisory_memory_retention_profile_not_current")
            registry_root = profile.lesson_registry_root.resolve(strict=True)
            root_hash = "sha256:" + hashlib.sha256(str(registry_root).encode("utf-8")).hexdigest()
            if (
                profile.purpose != selected.purpose
                or profile.retention_rule_id != selected.retention_rule_id
                or profile.retention_rule_version != selected.retention_rule_version
                or root_hash != selected.lesson_registry_root_sha256
            ):
                return leave_pending("n4_advisory_memory_retention_profile_not_current")
            configured_registry = profile.lesson_registry
            if configured_registry.root != registry_root:
                return leave_pending("n4_advisory_memory_retention_profile_not_current")
            with self._install_execution_scope(scope):
                read_core_manifest_profile(self._artifact_store, selected.compiled_artifact_ref)
                if not self._artifact_store.verify(selected.compiled_artifact_ref).ok:
                    return leave_pending("n4_advisory_memory_compiled_artifact_integrity_failed")
                compiled = CompiledRecursiveGenerationCycleRun.model_validate(
                    read_core_json_artifact(
                        self._artifact_store,
                        selected.compiled_artifact_ref,
                    ).value
                )
                published_ref = _publish_n4_owner_bound_search_cue(
                    profile=profile,
                    delivery=selected,
                    source_repository=GenerationSourceRepository(self._artifact_store),
                    compiled=compiled,
                    repo_root=self._repo_root,
                )
            if published_ref is not None and published_ref.manifest_profile_sha256 is None:
                return leave_pending("n4_advisory_memory_published_ref_unprofiled")
            self._control_store.mark_outbox_published(event_id=delivery_record.event_id)
        except Exception:
            logger.exception(
                "N4 advisory memory effect delivery failed for %s",
                delivery_record.event_id,
            )
            return leave_pending("n4_advisory_memory_effect_delivery_failed")
        return True

    def resolve_completed_method_hte_selection(
        self,
        *,
        source_run_id: str,
        tenant_id: str,
        cell_id: str | None,
    ) -> CompletedMethodHTESource | None:
        """Resolve the exact completed owner-selected HTE summary for a follow-up.

        The run ID is only a lookup key. Runtime admits the source only when a
        unique completed workflow row, its immutable completion event, the
        direct-method selection, the bounded owner projection, and every
        selected HTE ref agree under the requested tenant/cell scope. This
        route reads no HTE result vectors and does not refit a method.

        Args:
            source_run_id: Completed source run requested by the caller.
            tenant_id: Already authorized tenant scope for the current workflow.
            cell_id: Already authorized cell scope for the current workflow.

        Returns:
            A frozen scalar HTE summary with exact owner-event provenance, or
            ``None`` when the requested source cannot be established.
        """

        from polisyos.core.contracts.owned_attempt_anchor import (
            OwnedAttemptAnchorProjectionAssociation,
        )
        from polisyos.core.contracts.runtime import (
            DirectMethodExecutionHTESummary,
            DirectMethodExecutionSelection,
            _validate_method_execution_selection_wire_payload,
        )

        if (
            not isinstance(source_run_id, str)
            or not source_run_id
            or not isinstance(tenant_id, str)
            or not tenant_id
            or (cell_id is not None and (not isinstance(cell_id, str) or not cell_id))
        ):
            return None
        try:
            record = self._control_store.get_unique_completed_job_by_run_and_kind(
                run_id=source_run_id,
                kind="workflow_run",
            )
            if (
                record is None
                or record.state != "completed"
                or record.kind != "workflow_run"
                or record.run_id != source_run_id
                or record.method_execution_selection is None
            ):
                return None
            projection = self.get_observational_method_run_projection(
                run_id=source_run_id,
                expected_job_id=record.job_id,
                tenant_id=tenant_id,
                cell_id=cell_id,
            )
            selection = projection.selection
            if (
                projection.status != "selected"
                or type(selection) is not DirectMethodExecutionSelection
                or selection.method_version != "2.0.0"
                or selection.hte is None
                or type(selection.hte) is not DirectMethodExecutionHTESummary
                or selection.job_id != record.job_id
                or selection.run_id != source_run_id
                or selection.attempt != record.attempt
                or selection.owned_attempt_anchor_ref is None
            ):
                return None
            association = self.resolve_owned_attempt_anchor_projection_association(
                run_id=source_run_id,
                expected_job_id=record.job_id,
                tenant_id=tenant_id,
                cell_id=cell_id,
            )
            if (
                type(association) is not OwnedAttemptAnchorProjectionAssociation
                or association.job_id != record.job_id
                or association.run_id != source_run_id
                or association.attempt != record.attempt
                or association.tenant_id != tenant_id
                or association.cell_id != cell_id
                or association.job_completed_event.event_type != "job_completed"
                or association.job_completed_event.job_id != record.job_id
                or association.outcome_kind != selection.hte.kind
                or not _same_selected_artifact_ref(
                    association.anchor_ref,
                    selection.owned_attempt_anchor_ref,
                )
                or not _same_selected_artifact_ref(
                    association.outcome_ref,
                    selection.hte.hte_outcome_ref,
                )
                or not _same_selected_artifact_ref(
                    association.source_data_ref,
                    selection.hte.source_data_ref,
                )
                or not _same_selected_artifact_ref(
                    association.method_result_ref,
                    selection.method_result_ref,
                )
                or not _same_selected_artifact_ref(
                    association.method_evidence_ref,
                    selection.method_evidence_ref,
                )
                or not _same_optional_selected_artifact_ref(
                    association.point_result_ref,
                    selection.hte.point_result_ref,
                )
                or not _same_optional_selected_artifact_ref(
                    association.hte_result_ref,
                    selection.hte.hte_result_ref,
                )
                or not _same_optional_selected_artifact_ref(
                    association.inference_basis_ref,
                    selection.hte.inference_basis_ref,
                )
                or not _same_optional_selected_artifact_ref(
                    association.refusal_diagnostic_ref,
                    selection.hte.refusal_diagnostic_ref,
                )
                or not _same_optional_selected_artifact_ref(
                    association.materialization_binding_ref,
                    selection.hte.materialization_binding_ref,
                )
                or not _same_optional_selected_artifact_ref(
                    association.search_uncertainty_task_binding_ref,
                    selection.hte.search_uncertainty_task_binding_ref,
                )
            ):
                return None

            # Re-read the exact immutable completion event and its selection.
            # A run lookup or current-pointer equality alone is not historical
            # completion proof, and event IDs are never inferred from the ref.
            event_ref = association.job_completed_event
            event = self._control_store.get_job_lifecycle_event_record(
                job_id=record.job_id,
                event_id=event_ref.event_id,
                expected_event_type="job_completed",
            )
            event_selection = _validate_method_execution_selection_wire_payload(
                event.payload.get("method_execution_selection")
            )
            if (
                event.event_id != event_ref.event_id
                or event.job_id != record.job_id
                or event.payload_sha256 != event_ref.payload_sha256
                or event.payload.get("state") != "completed"
                or event.payload.get("attempt") != record.attempt
                or type(event.payload.get("attempt")) is not int
                or type(event_selection) is not DirectMethodExecutionSelection
                or event_selection.job_id != record.job_id
                or event_selection.run_id != source_run_id
                or event_selection.attempt != record.attempt
                or event_selection.hte is None
                or event_selection.hte.model_dump(mode="json")
                != selection.hte.model_dump(mode="json")
            ):
                return None

            # Close the read window against a newer/replaced completed row.
            current = self._control_store.get_unique_completed_job_by_run_and_kind(
                run_id=source_run_id,
                kind="workflow_run",
            )
            if (
                current is None
                or current.job_id != record.job_id
                or current.attempt != record.attempt
                or current.method_execution_selection != record.method_execution_selection
            ):
                return None
            return CompletedMethodHTESource(
                source_run_id=source_run_id,
                source_job_id=record.job_id,
                source_attempt=record.attempt,
                completed_event_id=event.event_id,
                completed_event_payload_sha256=event.payload_sha256,
                summary=selection.hte,
                association=association,
            )
        except OSError, RuntimeError, TypeError, ValueError:
            return None

    def _terminal_experiment_state_ref_for_control_job(
        self,
        *,
        job_id: str,
        run_id: str,
        tenant_id: str,
        cell_id: str | None,
        aggregate_read_budget: _TerminalReadBudget | None = None,
    ) -> ArtifactRef | None:
        """Resolve the exact final state named by the terminal workflow receipt."""
        from polisyos.core.artifacts import read_core_json_artifact_bounded
        from polisyos.core.artifacts.canonical_profile import (
            CoreJsonReadLimits,
            validate_core_model_bounded_read,
        )
        from polisyos.core.contracts.runtime import ObservationalInputResourcePolicy
        from polisyos.runtime.http.services.adapters.core_run import (
            _bounded_terminal_json_read,
            load_terminal_core_run_source,
        )
        from polisyos.scientist.orchestration.engine.finalization import (
            FINALIZATION_KIND,
            FINALIZATION_SCHEMA_NAME,
            FINALIZATION_SCHEMA_VERSION,
            WorkflowStateFinalization,
        )

        if not job_id or not run_id or not tenant_id:
            return None
        try:
            terminal = load_terminal_core_run_source(
                store=self._artifact_store,
                core_runs_root=self._core_runs_root,
                run_id=run_id,
                aggregate_read_budget=aggregate_read_budget,
            )
            manifest = terminal.manifest
            finalization_ref = terminal.workflow_finalization_ref
        except OSError, RuntimeError, TypeError, ValueError:
            return None
        if (
            terminal.run_id != run_id
            or manifest.run_id != run_id
            or manifest.control_job_id != job_id
            or manifest.tenant_id != tenant_id
            or manifest.cell_id != cell_id
            or terminal.tenant_id != tenant_id
            or terminal.cell_id != cell_id
            or not isinstance(finalization_ref, ArtifactRef)
            or finalization_ref not in manifest.outputs
            or sum(ref == finalization_ref for ref in manifest.outputs) != 1
        ):
            return None
        policy = ObservationalInputResourcePolicy()
        limits = CoreJsonReadLimits(
            max_bytes=policy.max_bytes,
            max_depth=policy.max_depth,
            max_elements=policy.max_elements,
            max_manifest_bytes=policy.max_manifest_bytes,
        )
        try:
            reader = self._require_core_bounded_member_reader(limits=limits)
            if aggregate_read_budget is None:
                bounded = read_core_json_artifact_bounded(reader, finalization_ref, limits=limits)
            else:
                bounded = _bounded_terminal_json_read(
                    reader, finalization_ref, aggregate_read_budget, limits=limits
                )
            if (
                not _same_selected_artifact_ref(bounded.effective_ref, finalization_ref)
                or bounded.manifest.kind != FINALIZATION_KIND
                or bounded.manifest.media_type != "application/json"
                or bounded.manifest.artifact_schema
                != SchemaInfo(
                    name=FINALIZATION_SCHEMA_NAME,
                    version=FINALIZATION_SCHEMA_VERSION,
                )
            ):
                return None
            finalization = validate_core_model_bounded_read(
                WorkflowStateFinalization,
                bounded,
            )
        except OSError, RuntimeError, TypeError, ValueError:
            return None
        selected_state = finalization.final_state_ref
        if (
            finalization.run_id != run_id
            or selected_state.kind != "scientist.experiment_state"
            or selected_state.media_type != "application/json"
            or selected_state.manifest_profile_sha256 is None
            or selected_state not in manifest.outputs
            or sum(ref == selected_state for ref in manifest.outputs) != 1
        ):
            return None
        return selected_state

    def get_method_execution_producer_diagnostic(
        self,
        *,
        run_id: str,
        tenant_id: str,
        cell_id: str | None,
    ) -> MethodExecutionProducerDiagnostic | None:
        """Read bounded candidate producer refs after the route authorizes this run."""
        from polisyos.core.contracts.runtime import MethodExecutionProducerDiagnostic

        if not run_id or not tenant_id:
            return None
        try:
            record = self.get_latest_job_for_run(run_id)
            if (
                record is None
                or record.kind != "workflow_run"
                or record.run_id != run_id
                or record.state not in {"completed", "failed"}
                or record.progress.get("authority_path") != "legacy_shadow"
            ):
                return None
            created = self._control_store.get_job_created_event_payload(record.job_id)
        except RuntimeError, ValueError:
            return None
        if (
            created.get("job_id") != record.job_id
            or created.get("run_id") != run_id
            or created.get("job_kind") != "workflow_run"
        ):
            return None
        execution_scope = created.get("execution_scope")
        if not isinstance(execution_scope, Mapping) or (
            execution_scope.get("tenant_id") != tenant_id
            or execution_scope.get("cell_id") != cell_id
        ):
            return None
        raw_diagnostic = record.progress.get("method_execution_producer_diagnostic")
        if not isinstance(raw_diagnostic, Mapping):
            return None
        try:
            diagnostic = MethodExecutionProducerDiagnostic.model_validate(raw_diagnostic)
        except TypeError, ValueError:
            return None
        if (
            diagnostic.job_id != record.job_id
            or diagnostic.run_id != run_id
            or diagnostic.attempt != record.attempt
            or diagnostic.authority_status != "candidate_only"
        ):
            return None
        return diagnostic

    def get_pre_admission_attempt_status_by_idempotency_key(
        self,
        idempotency_key: str,
        *,
        request_id: str | None,
        principal: RuntimePrincipal,
    ) -> ControlPreAdmissionAttemptResponse:
        """Resolve recovery using the authenticated principal and header key only."""
        if (
            not isinstance(idempotency_key, str)
            or not idempotency_key
            or idempotency_key != idempotency_key.strip()
            or len(idempotency_key) > 128
            or any(ord(character) < 33 or ord(character) > 126 for character in idempotency_key)
        ):
            raise unprocessable_entity(
                (
                    "Idempotency-Key must be a non-empty printable ASCII value of at most "
                    "128 characters."
                ),
                code="control_pre_admission_idempotency_key_invalid",
            )
        scope_values = (
            (principal.subject, principal.tenant_id, principal.cell_id) if principal else ()
        )
        scope_sentinels = {
            "unknown",
            "tenant-unknown",
            "cell-unknown",
            "anonymous",
            "none",
            "null",
        }
        if (
            principal is None
            or not principal.authenticated
            or any(
                not isinstance(value, str)
                or not value
                or value != value.strip()
                or value.casefold() in scope_sentinels
                for value in scope_values
            )
        ):
            raise forbidden(
                "Pre-admission recovery requires an authenticated actor, tenant, and cell scope.",
                code="control_pre_admission_scope_not_established",
            )
        tenant_id = principal.tenant_id
        cell_id = principal.cell_id
        if (
            not isinstance(tenant_id, str)
            or not tenant_id
            or not isinstance(cell_id, str)
            or not cell_id
        ):
            raise forbidden(
                "Pre-admission recovery requires an authenticated actor, tenant, and cell scope.",
                code="control_pre_admission_scope_not_established",
            )
        digest = hashlib.sha256(idempotency_key.encode("ascii")).hexdigest()
        record = self._control_store.get_pre_admission_attempt_by_idempotency_key(
            tenant_id=tenant_id,
            cell_id=cell_id,
            actor_subject=principal.subject,
            idempotency_key_sha256=digest,
        )
        if record is None:
            raise KeyError("control_pre_admission_attempt_not_found")
        return self.get_pre_admission_attempt_status(
            record.attempt_id,
            request_id=request_id,
            principal=principal,
        )

    def get_pre_admission_attempt_status(
        self,
        attempt_id: str,
        *,
        request_id: str | None,
        principal: RuntimePrincipal,
    ) -> ControlPreAdmissionAttemptResponse:
        """Return one attempt history only to its authenticated initiating actor."""
        record = self._control_store.get_pre_admission_attempt(attempt_id)
        if record is None:
            raise KeyError(attempt_id)
        if (
            principal is None
            or not principal.authenticated
            or record.actor_subject is None
            or record.tenant_id is None
            or record.cell_id is None
            or principal.subject != record.actor_subject
            or principal.tenant_id != record.tenant_id
            or principal.cell_id != record.cell_id
        ):
            raise forbidden(
                "Pre-admission attempt is outside the caller's verified scope.",
                code="control_pre_admission_attempt_scope_mismatch",
            )
        intent_content_sha256 = record.intent_binding.get("request_content_sha256")
        if not isinstance(intent_content_sha256, str):
            raise RuntimeError("pre-admission request content binding is not established")
        owner = record.shared_owner
        purpose = TypeAdapter(Literal["control.nl_pre_admission.v1"]).validate_python(
            owner.purpose,
            strict=True,
        )
        scope_kind = TypeAdapter(Literal["route"]).validate_python(owner.scope_kind, strict=True)
        scope_id = TypeAdapter(Literal["control.runs.nl"]).validate_python(
            owner.scope_id,
            strict=True,
        )
        effective_execution_profile = TypeAdapter(ExecutionProfile).validate_python(
            record.effective_execution_profile,
            strict=True,
        )
        owner_binding = ControlPreAdmissionOwnerBinding(
            purpose=purpose,
            scope_kind=scope_kind,
            scope_id=scope_id,
            tenant_id=owner.tenant_id,
            cell_id=owner.cell_id,
            actor_subject_sha256=owner.actor_subject_sha256,
            run_id=owner.run_id,
            intent_id=owner.intent_id,
            body_sha256=owner.body_sha256,
            request_content_sha256=intent_content_sha256,
            effective_execution_profile=effective_execution_profile,
        )
        return ControlPreAdmissionAttemptResponse(
            meta=_build_api_meta(request_id),
            owner_binding=owner_binding,
            attempt_id=record.attempt_id,
            intent_sha256=record.intent_sha256,
            status=record.status,
            run_id=record.run_id,
            job_id=record.job_id,
            effective_execution_profile=effective_execution_profile,
            producer_event_ids=list(record.producer_event_ids),
            producer_event_observation=record.producer_event_observation,
            producer_no_call_reason=record.producer_no_call_reason,
            failure_code=record.failure_code,
            created_at=record.created_at,
            updated_at=record.updated_at,
            history=[
                ControlPreAdmissionAttemptEventInfo(
                    event_id=event.event_id,
                    sequence=event.sequence,
                    event_type=event.event_type,
                    observed_at=event.observed_at,
                    producer_event_ids=list(event.producer_event_ids),
                    producer_event_observation=event.producer_event_observation,
                    producer_no_call_reason=event.producer_no_call_reason,
                    failure_code=event.failure_code,
                    job_id=event.job_id,
                )
                for event in record.history
            ],
        )

    def _current_normative_job_record(self, record: ControlJobRecord) -> ControlJobRecord:
        """Replay normative authority once for every outward job-record reader."""
        if record.kind == "natural_language_run" and record.state == "completed":
            progress = dict(record.progress)
            stored_disposition_ref = progress.get("normative_disposition_ref")
            stored_compiled_ref = progress.get("compiled_recursive_generation_cycle_ref")
            copied_head_ref = progress.pop("normative_head_ref", None)
            progress.pop("normative_head_strangle_receipt", None)
            progress.pop("normative_head_limitation", None)
            disposition_ref: str | None = None
            compiled_ref: str | None = None
            disposition_artifact_ref: ArtifactRef | None = None
            compiled_artifact_ref: ArtifactRef | None = None
            refusal_reason: str | None = None
            from polisyos.runtime.http.services.control.generation_cycle import (
                NormativeEvidenceHeadStrangleReceipt,
                load_normative_generation_head,
                normative_owner_for_runtime_store,
                replay_normative_run_disposition,
            )

            try:
                compiled_artifact_ref, original_disposition_artifact_ref = (
                    self._normative_owned_job_source(record)
                )
                compiled_ref = str(compiled_artifact_ref.artifact_id)
                original_disposition_ref = str(original_disposition_artifact_ref.artifact_id)
                progress["compiled_recursive_generation_cycle_ref"] = compiled_ref
                if stored_compiled_ref != compiled_ref:
                    raise ValueError("normative_head_owned_source_mismatch")
                event = self._control_store.get_normative_evidence_head(record.job_id)
                if event is None:
                    if (
                        copied_head_ref is not None
                        or stored_disposition_ref != original_disposition_ref
                    ):
                        raise ValueError("normative_admitted_head_missing")
                    disposition_ref = original_disposition_ref
                    disposition_artifact_ref = original_disposition_artifact_ref
                else:
                    head = load_normative_generation_head(self._artifact_store, event["head_ref"])
                    expected = {
                        "head_ref": event["head_ref"],
                        "previous_head_ref": head.previous_head_ref,
                        "job_id": record.job_id,
                        "run_id": record.run_id,
                        "compiled_run_ref": compiled_ref,
                    }
                    if event != expected or (
                        head.job_id,
                        head.run_id,
                        head.compiled_run_ref,
                    ) != (
                        record.job_id,
                        record.run_id,
                        compiled_ref,
                    ):
                        raise ValueError("normative_head_source_binding_mismatch")
                    owner = normative_owner_for_runtime_store(
                        self._artifact_store,
                        self._normative_authority_trust,
                        signature_verifier=self._promotion_runtime.signature_verifier,
                        repo_root=self._repo_root,
                    )
                    historical_replay = replay_normative_run_disposition(
                        store=self._artifact_store,
                        owner=owner,
                        disposition_ref=head.disposition_ref,
                        compiled_run_ref=head.compiled_run_ref,
                        compiled_artifact_ref=compiled_artifact_ref,
                    )
                    historical = historical_replay.disposition
                    actual_evidence = {
                        node: leaf.evidence
                        for node, leaf in historical.leaf_dispositions.items()
                        if leaf.evidence is not None
                    }
                    if (
                        not historical_replay.admission_authority_established
                        or historical.authorization_status != "authorized"
                        or head.evidence.input_limitation is not None
                        or head.evidence.by_node != actual_evidence
                        or any(
                            leaf.admitted_at != head.evaluated_at
                            for leaf in historical.leaf_dispositions.values()
                        )
                        or head.strangle_receipt
                        != NormativeEvidenceHeadStrangleReceipt(
                            original_disposition_ref=original_disposition_ref,
                            current_disposition_ref=head.disposition_ref,
                        )
                    ):
                        raise ValueError("normative_head_evidence_binding_mismatch")
                    disposition_ref = head.disposition_ref
                    progress["normative_head_ref"] = event["head_ref"]
                    progress["normative_disposition_ref"] = disposition_ref
                    progress["normative_head_strangle_receipt"] = head.strangle_receipt.model_dump(
                        mode="json"
                    )
            except (ValueError, TypeError, OSError, KeyError) as exc:
                # The canonical source survives projection/head failure. Mutable progress
                # never supplies authority when the immutable owner cannot resolve it.
                refusal_reason = str(exc)
                progress["normative_head_limitation"] = refusal_reason
            projection = self._current_normative_generation_projection(
                disposition_ref=disposition_ref,
                compiled_run_ref=compiled_ref,
                disposition_artifact_ref=disposition_artifact_ref,
                compiled_artifact_ref=compiled_artifact_ref,
                evaluated_at=datetime.now(UTC),
                refusal_reason=refusal_reason,
            )
            progress["normative_disposition"] = projection
            progress["normative_disposition_ref"] = projection.get(
                "refusal_disposition_ref", disposition_ref
            )
            return replace(record, progress=progress)
        return record

    def get_latest_job_for_run(self, run_id: str) -> ControlJobRecord | None:
        """Return the newest durable control job attached to one runtime run."""
        record = self._control_store.get_latest_job_by_run(run_id)
        return self._current_normative_job_record(record) if record is not None else None

    def record_production_approval_packet(
        self,
        *,
        run_id: str,
        approval_packet_ref: str,
        decision: str,
        request_access_scope: AccessScope,
        scorecard: Mapping[str, Any] | None = None,
        approval_packet: Mapping[str, Any] | None = None,
    ) -> None:
        """Attach a persisted approval packet ref to the latest run control progress."""
        record = self.get_latest_job_for_run(run_id)
        if record is None:
            return

        progress = dict(record.progress)
        existing_scorecard = progress.get("quality_scorecard")
        if scorecard is not None:
            progress_scorecard: dict[str, Any] = dict(scorecard)
        elif isinstance(existing_scorecard, Mapping):
            progress_scorecard = dict(existing_scorecard)
        else:
            progress_scorecard = {}
        if isinstance(existing_scorecard, Mapping):
            progress_scorecard.update(dict(existing_scorecard))

        evidence_refs = progress_scorecard.get("evidence_refs")
        if not isinstance(evidence_refs, Mapping):
            evidence_refs = {}
        evidence_refs = dict(evidence_refs)
        evidence_refs["approval_packet_ref"] = approval_packet_ref
        evidence_refs.setdefault("approval_packet", approval_packet_ref)

        existing_projection = dict(progress_scorecard)
        existing_decision = existing_projection.get("approval_decision") or existing_projection.get(
            "decision"
        )
        conflict = None
        if (
            existing_projection.get("approval_packet_ref") is not None
            or existing_decision is not None
        ):
            try:
                conflict = detect_source_truth_conflict(
                    field_family="approval_readiness_public_status",
                    authoritative_source="runtime.approval_packet",
                    authoritative_surface="runtime.approval",
                    authoritative_values={
                        "approval_packet_ref": approval_packet_ref,
                        "decision": decision,
                    },
                    conflicting_source="runtime.dashboard",
                    conflicting_surface="runtime.dashboard",
                    conflicting_values={
                        "approval_packet_ref": existing_projection.get("approval_packet_ref"),
                        "decision": existing_decision,
                    },
                    fields=("approval_packet_ref", "decision"),
                    downstream_impact=(
                        "Dashboard progress projection would disagree with the persisted packet."
                    ),
                )
            except SourceTruthContractError:
                conflict = None
        if conflict is not None:
            existing_conflicts = progress_scorecard.get("source_truth_conflicts")
            progress_scorecard["source_truth_conflicts"] = [
                *(existing_conflicts if isinstance(existing_conflicts, list) else []),
                conflict,
            ]

        progress_scorecard["approval_packet_ref"] = approval_packet_ref
        progress_scorecard["approval_decision"] = decision
        # A stored packet is a historical projection. Every operational consumer
        # must re-run the concrete resolver against the signed packet and inputs.
        progress_scorecard["approval_ready"] = False
        progress_scorecard["approval_state"] = (
            "approval_projection_only"
            if decision in {"approved", "approved_with_override"}
            else "approval_blocked"
        )
        progress_scorecard["approval_currentness"] = "resolver_required"
        progress_scorecard["approval_projection_only"] = True
        progress_scorecard["evidence_refs"] = evidence_refs
        if approval_packet is not None:
            packet_payload = dict(approval_packet)
            progress_scorecard["approval_packet"] = packet_payload
            eligibility = packet_payload.get("eligibility")
            if isinstance(eligibility, Mapping):
                progress_scorecard["approval_eligibility"] = dict(eligibility)
                reasons = eligibility.get("reasons")
                if isinstance(reasons, list):
                    progress_scorecard["approval_reasons"] = list(reasons)

        progress["quality_scorecard"] = progress_scorecard
        progress["approval_packet_ref"] = approval_packet_ref
        progress["approval_decision"] = decision
        progress_evidence_refs = progress.get("evidence_refs")
        progress_evidence_refs = (
            dict(progress_evidence_refs) if isinstance(progress_evidence_refs, Mapping) else {}
        )
        progress_evidence_refs["approval_packet_ref"] = approval_packet_ref
        progress["evidence_refs"] = {
            **progress_evidence_refs,
        }
        approval_event = self._emit_runtime_diagnostic_event(
            job_id=record.job_id,
            run_id=run_id,
            execution_profile=record.effective_execution_profile,
            phase="approval_packet",
            event_type="polisyos.runtime.diagnostic.approval_decision.v1",
            state_after=decision,
            payload=record.progress,
            event_payload={
                "approval_packet_ref": approval_packet_ref,
                "decision": decision,
                "projection_authority": "progress_reference_only",
            },
            artifact_refs=[approval_packet_ref],
            authority_bearing_payload=True,
            execution_scope=request_access_scope,
        )
        if approval_event.event_id is not None:
            progress.setdefault("diagnostic_event_ids", [])
            if isinstance(progress["diagnostic_event_ids"], list):
                progress["diagnostic_event_ids"].append(approval_event.event_id)
            progress["diagnostic_event_authority"] = (
                "progress_reference_only"
                if approval_event.status == "persisted"
                else (
                    "scope_limited"
                    if approval_event.status == "authority_withheld"
                    else "candidate_diagnostic"
                )
            )
            progress["diagnostic_event_scope_status"] = approval_event.scope_status
            if approval_event.limitation_code is not None:
                progress["diagnostic_event_limitation_code"] = approval_event.limitation_code
        self._control_store.upsert_progress(job_id=record.job_id, progress=progress)

    def list_control_workers(
        self,
        *,
        active_only: bool = True,
        request_id: str | None = None,
    ) -> ControlWorkersResponse:
        """Return active/all worker leases from the control-plane store."""
        workers = self._control_store.list_worker_leases(active_only=active_only)
        return ControlWorkersResponse(
            meta=_build_api_meta(request_id),
            active_only=active_only,
            workers=[
                ControlWorkerLeaseInfo(
                    worker_id=item.worker_id,
                    state=item.state,
                    backend=item.backend,
                    active_job_id=item.active_job_id,
                    metadata=dict(item.metadata),
                    heartbeat_at=item.heartbeat_at,
                    lease_expires_at=item.lease_expires_at,
                    created_at=item.created_at,
                    updated_at=item.updated_at,
                )
                for item in workers
            ],
        )

    def list_control_outbox(
        self,
        *,
        state: str | None = "pending",
        limit: int = 100,
        request_id: str | None = None,
    ) -> ControlOutboxEventsResponse:
        """Return durable outbox events filtered by state and capped to 500 rows."""
        events = self._control_store.list_outbox_events(state=state, limit=limit)
        return ControlOutboxEventsResponse(
            meta=_build_api_meta(request_id),
            state=state,
            limit=max(1, min(int(limit), 500)),
            events=[
                ControlOutboxEventInfo(
                    event_id=item.event_id,
                    topic=item.topic,
                    event_key=item.event_key,
                    state=item.state,
                    job_id=item.job_id,
                    run_id=item.run_id,
                    payload=self._strip_candidate_normative_applicability_private_fields(
                        item.payload
                    ),
                    created_at=item.created_at,
                    published_at=item.published_at,
                    attempt=item.attempt,
                    error_message=item.error_message,
                )
                for item in events
            ],
        )

    def _process_control_job(self, job: ControlJobRecord) -> None:
        """Enter only the persisted, live-lease scope before any job artifact read."""
        del job  # The lease-fenced row, not the dispatch snapshot, owns stable fields.
        with clear_tenant_context():
            try:
                admission = self._control_store.current_execution_job_admission()
                self._verify_organization_job_actor(admission)
            except ControlJobLeaseLostError:
                raise
            except ControlJobExecutionAdmissionError as exc:
                current = self._control_store.current_execution_job_record()
                self._control_store.fail_job(
                    job_id=current.job_id,
                    capability_manifest_ref=current.capability_manifest_ref,
                    error_message=exc.code,
                    progress={
                        "state": "failed",
                        "phase": "job_admission",
                        "status": "not_established",
                        "failure_code": exc.code,
                        "execution_scope": "not_established",
                    },
                )
                return
            with self._install_execution_scope(admission.scope):
                self._process_control_job_admitted(
                    job=admission.job,
                    admission=admission,
                    execution_scope=admission.scope,
                )

    def _verify_organization_job_actor(self, admission: ControlJobExecutionAdmission) -> None:
        """Recheck the durable creator's current membership before opening job inputs."""
        from polisyos.runtime.http.permissions import RuntimePermission
        from polisyos.runtime.http.services.organization_authority import (
            OrganizationAuthorityDenied,
            OrganizationAuthorityUnavailable,
        )

        actor = admission.scope.actor_subject
        directory = self._organization_authority
        tenant_id, cell_id = admission.scope.tenant_id, admission.scope.cell_id
        try:
            managed = bool(directory and tenant_id and directory.applies_to(tenant_id, cell_id))
            if not managed and not (actor and actor.startswith("org-user:")):
                return
            if directory is None or not tenant_id or not cell_id:
                raise ControlJobExecutionAdmissionError("organization_job_directory_unavailable")
            if not actor or not actor.startswith("org-user:"):
                raise ControlJobExecutionAdmissionError("organization_job_creator_unqualified")
            membership = directory.require_active_subject(tenant_id, cell_id, actor)
            current_roles = {role.value for role in membership.roles}
            if not current_roles.issuperset(admission.scope.actor_roles):
                raise ControlJobExecutionAdmissionError("organization_job_membership_roles_changed")
            if admission.job.kind in {"natural_language_run", "workflow_run"}:
                current = directory.appointments.decide(
                    tenant_id, cell_id, actor, RuntimePermission.RUNS_LAUNCH
                )
                if current is not None and current.status != "allowed":
                    raise ControlJobExecutionAdmissionError(current.reason)
        except (OrganizationAuthorityDenied, OrganizationAuthorityUnavailable) as exc:
            raise ControlJobExecutionAdmissionError(str(exc)) from exc

    def _process_control_job_admitted(
        self,
        *,
        job: ControlJobRecord,
        admission: ControlJobExecutionAdmission,
        execution_scope: ControlJobExecutionScope,
    ) -> None:
        payload: dict[str, Any] = {}
        capability_manifest_ref: str | None = job.capability_manifest_ref
        capability_manifest: dict[str, Any] | None = None
        execution_intent_binding: dict[str, Any] | None = None
        core_run_id: str | None = None
        core_run_context: run.RunContext | None = None

        def start_core_attempt() -> tuple[str, run.RunContext]:
            """Start the admitted attempt once, before its protected computation."""
            nonlocal core_run_id, core_run_context
            if core_run_id is not None and core_run_context is not None:
                return core_run_id, core_run_context
            if core_run_id is not None or core_run_context is not None:
                raise RuntimeError("control_job_core_run_attempt_identity_incomplete")
            profile_ref: ArtifactRef | None = None
            snapshot_ref: DataSnapshotRef | None = None
            predictive_refs: list[ArtifactRef] = []
            observational_refs: list[ArtifactRef] = []
            if job.kind == "workflow_run" and (_OBSERVATIONAL_METHOD_INTENT_PAYLOAD_KEY in payload):
                marker = payload.get(_OBSERVATIONAL_METHOD_INTENT_PAYLOAD_KEY)
                if not isinstance(marker, Mapping):
                    raise ValueError("observational_method_job_marker_invalid")
                try:
                    source_ref = ArtifactRef.model_validate(
                        marker["requested_source_ref"], strict=True
                    )
                    intent_ref = ArtifactRef.model_validate(
                        marker["observational_run_intent_ref"], strict=True
                    )
                    selection_digest = marker["observational_selection_digest"]
                except (KeyError, TypeError, ValueError) as exc:
                    raise ValueError("observational_method_job_marker_invalid") from exc
                if (
                    source_ref.manifest_profile_sha256 is None
                    or intent_ref.manifest_profile_sha256 is None
                    or type(selection_digest) is not str
                    or len(selection_digest) != 64
                    or any(character not in "0123456789abcdef" for character in selection_digest)
                ):
                    raise ValueError("observational_method_job_marker_invalid")
                observational_refs.extend((source_ref, intent_ref))
            if job.kind == "natural_language_run" and "data_source" in payload:
                raw_data_source = payload["data_source"]
                if isinstance(raw_data_source, Mapping):
                    source_binding = DataSourceBinding.model_validate(dict(raw_data_source))
                    selected_snapshot = source_binding.data_snapshot_ref
                    if isinstance(selected_snapshot, DataSnapshotRef):
                        self._validate_control_nl_data_snapshot(selected_snapshot)
                        snapshot_ref = selected_snapshot
            if job.kind == "natural_language_run" and "value_data_profile_ref" in payload:
                raw_profile_ref = payload["value_data_profile_ref"]
                if not isinstance(raw_profile_ref, Mapping):
                    raise ValueError("control_nl_value_data_profile_payload_invalid")
                try:
                    profile_ref = ArtifactRef.model_validate(dict(raw_profile_ref))
                    resolved_profile = self._validate_control_nl_value_data_profile(profile_ref)
                    profile = getattr(resolved_profile, "profile", None)
                    unit_id = payload.get("value_data_unit_id")
                    if not any(
                        getattr(row, "unit_id", None) == unit_id
                        for row in getattr(profile, "rows", ())
                    ):
                        raise ValueError("selected_value_data_unit_not_in_profile")
                    if snapshot_ref is None:
                        raise ValueError("selected_predictive_snapshot_missing")
                    self._validate_control_nl_predictive_basis(
                        snapshot_ref,
                        profile_ref,
                        unit_id=str(unit_id),
                        resolved_profile=resolved_profile,
                    )
                except Exception as exc:
                    raise ValueError("control_nl_value_data_profile_not_admitted") from exc
                for field_name, expected_kind in (
                    ("model_spec_ref", "ir.model_spec"),
                    ("policy_spec_ref", "ir.policy_spec"),
                    ("calibration_rule_ref", "ir.forecast_calibration_rule"),
                ):
                    raw_reference = payload.get(field_name)
                    if not isinstance(raw_reference, Mapping):
                        raise ValueError("control_nl_predictive_input_payload_invalid")
                    reference = ArtifactRef.model_validate(dict(raw_reference))
                    self._validate_control_nl_exact_ref(reference, expected_kind=expected_kind)
                    predictive_refs.append(reference)
            core_run_id, core_run_context = self._start_generation_run_context(
                job=job,
                execution_scope=execution_scope,
            )
            if snapshot_ref is not None:
                core_run_context.add_input(snapshot_ref)
            if profile_ref is not None:
                core_run_context.add_input(profile_ref)
            for reference in predictive_refs:
                core_run_context.add_input(reference)
            for reference in observational_refs:
                core_run_context.add_input(reference)
            return core_run_id, core_run_context

        try:
            payload_ref = self._require_control_job_payload_ref(job)
            payload = (
                self._load_control_nl_job_payload(job)
                if job.kind == "natural_language_run"
                else self._load_payload_ref(
                    payload_ref,
                    kind=f"runtime.control_job_payload.{job.kind}",
                )
            )
            if self._has_observational_method_job_selection(job=job, payload=payload):
                self._read_validated_observational_method_job_intent(
                    job=job,
                    payload=payload,
                )
            payload = self._payload_for_execution_scope(
                payload,
                job=job,
                execution_scope=execution_scope,
            )
            if job.kind == "workflow_run" and _STRESS_INTENT_PAYLOAD_KEY in payload:
                # The checkpoint resumer cannot yet install this owner. A reclaimed
                # attempt must fail before it can evaluate a protected objective.
                if job.attempt != 1 or not job.run_id:
                    raise ValueError("workflow_stress_checkpoint_resume_not_supported")
                selected = self.resolve_stress_objective_intent(
                    run_id=job.run_id,
                    tenant_id=execution_scope.tenant_id or "",
                    cell_id=execution_scope.cell_id or "",
                )
                state = payload.get("state_payload")
                params = state.get("params") if isinstance(state, dict) else None
                if (
                    selected is None
                    or selected.job_id != job.job_id
                    or not isinstance(state, dict)
                    or not isinstance(params, Mapping)
                    or params.get("control_plane_transition") != "legacy_shadow"
                ):
                    raise ValueError("workflow_stress_job_admission_not_established")
                state[_STRESS_INTENT_LIVE_STATE_KEY] = selected
            if self._has_observational_method_job_selection(job=job, payload=payload):
                self._read_validated_observational_method_job_intent(job=job, payload=payload)
            capability_manifest_ref, capability_manifest = (
                self._resolve_capability_manifest_for_execution(
                    job=job,
                    admission=admission,
                    execution_scope=execution_scope,
                )
            )
            if capability_manifest_ref is None:
                raise RuntimeError("control_job_capability_manifest_not_established")
            execution_intent_binding = self._bind_control_job_execution_intent(
                job=job,
                admission=admission,
                execution_scope=execution_scope,
                payload=payload,
                capability_manifest_ref=capability_manifest_ref,
                capability_manifest=capability_manifest,
            )
            with self._control_job_span(job=job, payload=payload):
                self._emit_control_job_start_event(
                    job=job,
                    payload=payload,
                    execution_scope=execution_scope,
                    execution_intent_binding=execution_intent_binding,
                )
                if job.kind == "workflow_run":
                    self._process_workflow_control_job(
                        job=job,
                        payload=payload,
                        execution_scope=execution_scope,
                        capability_manifest_ref=capability_manifest_ref,
                        admission=admission,
                        start_core_attempt_callback=start_core_attempt,
                    )
                    return
                if job.kind == "natural_language_run":
                    nl_context = self._prepare_control_nl_job_context(
                        job=job,
                        admission=admission,
                        execution_scope=execution_scope,
                        payload=payload,
                        capability_manifest_ref=capability_manifest_ref,
                        execution_intent_binding=cast("dict[str, Any]", execution_intent_binding),
                        core_run_id=core_run_id,
                        core_run_context=core_run_context,
                        start_core_attempt_callback=start_core_attempt,
                    )
                    if nl_context is None:
                        return
                    compiled = self._execute_control_nl_job(nl_context)
                    if compiled is not None:
                        self._publish_control_nl_job(nl_context, compiled)
                    return
                if job.kind == "lex_pipeline":
                    self._run_lex_pipeline_job(
                        job=job,
                        payload=payload,
                        capability_manifest_ref=capability_manifest_ref,
                        execution_scope=execution_scope,
                    )
                    return
                if job.kind == "acquisition":
                    self._complete_acquisition_control_job(
                        job=job,
                        payload=payload,
                        execution_scope=execution_scope,
                        capability_manifest_ref=capability_manifest_ref,
                    )
                    return
                raise RuntimeError(f"Unsupported control job kind: {job.kind}")
        except Exception as exc:
            self._fail_control_job_attempt(
                job=job,
                execution_scope=execution_scope,
                payload=payload,
                capability_manifest_ref=capability_manifest_ref,
                core_run_id=core_run_id,
                core_run_context=core_run_context,
                exc=exc,
                logger=logger,
            )

    def _collect_lex_progress(
        self,
        *,
        output_dir: Path | None,
        state: str,
        existing: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        progress = dict(existing or {})
        if output_dir is not None:
            progress["output_dir"] = str(output_dir)
        progress["state"] = state
        progress_summary: dict[str, int] = dict(progress.get("progress_summary") or {})
        if output_dir is not None and str(output_dir):
            try:
                from polisyos.data_forge.read_api.legal import ProgressTracker

                progress_path = output_dir / "progress.jsonl"
                if progress_path.exists():
                    tracker = ProgressTracker(progress_path)
                    progress_summary = tracker.summary()
            except (AttributeError, OSError, TypeError, ValueError) as exc:
                logger.debug("Failed to read lex pipeline progress from %s: %s", output_dir, exc)
        progress["progress_summary"] = progress_summary
        return progress

    # ---- Workflow launch ---------------------------------------------------

    def _resolve_registered_sql_workflow_source(
        self, ref: ArtifactRef, *, principal: RuntimePrincipal | None
    ) -> DataSnapshotRef:
        """Resolve one candidate transport against the existing current-use owner.

        This admits the source at this read point only. The completed result
        must independently query the actual execution basis on every fresh read.
        """
        if (
            principal is None
            or not principal.authenticated
            or not principal.tenant_id
            or not principal.cell_id
        ):
            raise ValueError("registered_sql_workflow_source_not_established")
        return self._resolve_registered_sql_workflow_source_for_scope(
            ref, tenant_id=principal.tenant_id, cell_id=principal.cell_id
        )

    def _resolve_registered_sql_workflow_source_for_scope(
        self, ref: ArtifactRef, *, tenant_id: str, cell_id: str
    ) -> DataSnapshotRef:
        """Reconcile the selected original source and its live C105 fence."""
        from collections import Counter

        from polisyos.core.contracts.decision_validity import (
            RegisteredSQLAdmissionBinding,
            RegisteredSQLUseContract,
            source_admission_basis_digest,
        )
        from polisyos.core.contracts.fabric import (
            DataSnapshotOwnerBound,
            data_snapshot_owner_input_requirements,
        )
        from polisyos.core.security import tenant_scope
        from polisyos.runtime.http.resilience import _require_runtime_ambient_ownership
        from polisyos.scientist.nodes.builtins.decide.policy_runtime_method_metrics import (
            _BoundedExecutionSourceReader,
            _ProjectionReadBudget,
        )

        if (
            ref.manifest_profile_sha256 is None
            or ref.kind != RegisteredSQLAdmissionBinding.ARTIFACT_KIND
            or ref.media_type != RegisteredSQLAdmissionBinding.ARTIFACT_MEDIA_TYPE
        ):
            raise ValueError("registered_sql_workflow_source_not_established")
        _require_runtime_ambient_ownership(self._artifact_store)
        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
            reader = _BoundedExecutionSourceReader(
                cast("Any", self._artifact_store), _ProjectionReadBudget()
            )
            manifest, binding, _, _ = reader.read_typed_model(RegisteredSQLAdmissionBinding, ref)
            materialization = binding.materialization
            carrier = binding.receipt.carrier
            if carrier is None or (carrier.tenant_id, carrier.cell_id) != (tenant_id, cell_id):
                raise ValueError("registered_sql_workflow_source_not_established")
            _, snapshot, _, _ = reader.read_typed_model(
                DataSnapshotOwnerBound, materialization.snapshot_ref
            )
            _, use, _, _ = reader.read_typed_model(
                RegisteredSQLUseContract, materialization.registration.use_contract_ref
            )
            if (
                use.use_key != RegisteredSQLUseContract.FOUNDRY_SELECTED_BASIS_USE_KEY
                or use.selection_mode != "any_active"
            ):
                raise ValueError("registered_sql_workflow_use_not_supported")
            expected = [
                input_ref_from_artifact_ref(materialization.snapshot_ref, role="source.snapshot"),
                input_ref_from_artifact_ref(
                    materialization.registration.effective_view_contract_ref,
                    role="source.view",
                ),
                input_ref_from_artifact_ref(
                    materialization.registration.use_contract_ref, role="source.use"
                ),
                *(
                    input_ref_from_artifact_ref(item, role="snapshot." + role)
                    for item, role in data_snapshot_owner_input_requirements(snapshot)
                ),
                input_ref_from_artifact_ref(
                    materialization.producer_capture_ref, role="source.capture"
                ),
            ]

            def edge_key(edge: InputRef) -> tuple[str, str, str | None]:
                return edge.role, str(edge.artifact_id), edge.manifest_profile_sha256

            if any(item.manifest_profile_sha256 is None for item in expected) or Counter(
                map(edge_key, manifest.inputs)
            ) != Counter(map(edge_key, expected)):
                raise ValueError("registered_sql_workflow_source_edges_not_established")
            original = self._decision_validity_service.resolve_source_materialization_history(
                carrier, event_id=binding.receipt.event_id
            )
            if original != (
                binding.receipt,
                materialization,
                binding.expected_predecessor,
            ):
                raise ValueError("registered_sql_workflow_original_event_mismatch")
            projection = self._decision_validity_service.read_source_current_use(
                (carrier,), require_selected=False
            )
            if (
                projection.status != "current"
                or projection.predicate_provenance != "recomputed"
                or projection.basis_digest
                != source_admission_basis_digest((carrier,), require_selected=False)
            ):
                raise ValueError("registered_sql_workflow_source_not_current")
            return DataSnapshotRef.model_validate(
                materialization.snapshot_ref.model_dump(mode="python")
            )

    def launch_idempotent_workflow_run(
        self,
        request: WorkflowRunRequest,
        *,
        idempotency_key: str,
        request_id: str,
        principal: RuntimePrincipal,
        authorization_proof: object,
        authorization_request_body: bytes,
        authorization_query_bytes: bytes,
    ) -> tuple[RunLaunchResponse, bool]:
        """Claim or replay an authorized ordinary data-snapshot workflow launch."""
        from polisyos.core.run.context import new_run_id

        if (
            not idempotency_key
            or len(idempotency_key) > 128
            or any(ord(character) < 33 or ord(character) > 126 for character in idempotency_key)
        ):
            raise unprocessable_entity(
                "Idempotency-Key must be non-empty printable ASCII with at most 128 characters.",
                code="workflow_launch_idempotency_key_invalid",
            )
        data_source = request.data_source
        if (
            request.mode != "workflow"
            or request.observational_input is not None
            or request.stress_objective_intent is not None
            or request.registered_sql_model_input is not None
            or data_source is None
            or not data_source.data_snapshot_ref
            or data_source.input_bindings_ref is not None
            or data_source.data_view_request_ref is not None
            or data_source.registered_sql_admission_ref is not None
        ):
            raise unprocessable_entity(
                "This intent profile requires an ordinary workflow with one data snapshot.",
                code="workflow_launch_intent_profile_unsupported",
            )
        policy = self._resolve_execution_policy(
            requested_profile=request.execution_profile,
            policy_flags=request.policy_flags,
            principal=principal,
        )
        try:
            binding = _verify_workflow_launch_request(
                request=request,
                scope=self._execution_scope_for_policy(policy),
                authorization_proof=authorization_proof,
                request_body=authorization_request_body,
                request_query=authorization_query_bytes,
            )
        except ValueError as exc:
            raise forbidden(
                "The current authorization must bind this exact workflow request.",
                code="workflow_launch_authorization_not_established",
            ) from exc

        key = RuntimeOperationIntentKey(
            purpose=_WORKFLOW_LAUNCH_PURPOSE,
            tenant_id=binding.tenant_id,
            cell_id=binding.cell_id,
            actor_subject_sha256=hashlib.sha256(binding.actor_subject.encode("utf-8")).hexdigest(),
            run_id=new_run_id(),
            intent_id=hashlib.sha256(idempotency_key.encode("ascii")).hexdigest(),
            body_sha256=binding.resource_digest.removeprefix("sha256:"),
            scope_kind="route",
            scope_id=_WORKFLOW_LAUNCH_SCOPE,
        )
        claim = self._control_store.begin_runtime_operation_intent(key)
        if claim.disposition == "body_conflict":
            raise conflict(
                "Idempotency-Key already belongs to a different workflow request.",
                code="workflow_launch_intent_body_conflict",
            )
        if claim.disposition == "completed":
            try:
                return self._control_store.resolve_completed_workflow_launch(key), True
            except (ControlJobExecutionAdmissionError, ControlJobLeaseLostError, ValueError) as exc:
                raise conflict(
                    "The original workflow admission cannot be verified.",
                    code="workflow_launch_intent_unresolved",
                ) from exc
        if claim.disposition != "owner" or claim.owner_token is None:
            raise conflict(
                "The original workflow admission remains unresolved.",
                code="workflow_launch_intent_unresolved",
            )

        result = RunLaunchResponse(
            meta=_build_api_meta(request_id),
            status="accepted",
            run_id=key.run_id,
            job_id=uuid.uuid4().hex,
            effective_execution_profile=_typed_execution_profile(policy.effective_profile),
            message=f"Workflow run {key.run_id} accepted and queued for durable execution.",
        )
        response = self.launch_workflow_run(
            request,
            request_id=request_id,
            principal=principal,
            prepared_workflow_launch=_PreparedWorkflowLaunchPublication(
                key=key,
                owner_token=claim.owner_token,
                result_json=result.model_dump_json(round_trip=True),
            ),
        )
        return response, False

    def launch_workflow_run(
        self,
        request: WorkflowRunRequest,
        *,
        request_id: str | None = None,
        principal: RuntimePrincipal | None = None,
        authorization_proof: object = None,
        authorization_request_body: bytes = b"",
        authorization_query_bytes: bytes = b"",
        prepared_workflow_launch: _PreparedWorkflowLaunchPublication | None = None,
    ) -> RunLaunchResponse:
        """Persist a workflow payload/capability manifest and queue a durable `workflow_run` job.

        Raises:
            RuntimeHTTPError: If profile resolution fails or no data source ref is
                present in `request.data_source`.
        """
        from polisyos.core.run.context import new_run_id

        prepared_response = (
            prepared_workflow_launch.response() if prepared_workflow_launch is not None else None
        )
        if prepared_response is None:
            run_id = new_run_id()
            job_id = uuid.uuid4().hex
        else:
            run_id = prepared_response.run_id
            job_id = prepared_response.job_id
        policy = self._resolve_execution_policy(
            requested_profile=request.execution_profile,
            policy_flags=request.policy_flags,
            principal=principal,
        )
        stress_selection = None
        if request.stress_objective_intent is not None:
            if (
                request.mode != "workflow"
                or request.observational_input is not None
                or policy.effective_profile not in {"dev", "research"}
                or not isinstance(request.trinity_bundle_ref, ArtifactRef)
                or request.params.get("control_plane_transition") != "legacy_shadow"
                or request.params.get("policy_mode") is not True
            ):
                raise unprocessable_entity(
                    "The selected stress objective requires a candidate policy-design workflow.",
                    code="workflow_stress_profile_not_supported",
                )
            try:
                stress_selection = _prepare_workflow_stress_selection(
                    request=request,
                    job_id=job_id,
                    run_id=run_id,
                    scope=self._execution_scope_for_policy(policy),
                    authorization_proof=authorization_proof,
                    request_body=authorization_request_body,
                    request_query=authorization_query_bytes,
                )
            except (TypeError, ValueError) as exc:
                raise forbidden(
                    "An exact authorized workflow request is required for this objective.",
                    code="workflow_stress_authorization_not_established",
                ) from exc
        if request.observational_input is not None:
            return self._launch_observational_workflow_run(
                request,
                run_id=run_id,
                job_id=job_id,
                policy=policy,
                request_id=request_id,
                principal=principal,
            )

        # Build inputs dict
        inputs: dict[str, Any] = {}

        # Data source (required)
        workflow_data_source = request.data_source
        if workflow_data_source is None:
            raise ValueError("workflow_data_source_required_without_observational_input")
        ds_key, ds_ref, data_view_request_intent = _resolve_workflow_data_source(
            workflow_data_source
        )
        selected_sql_input = request.registered_sql_model_input
        if selected_sql_input is not None and (
            ds_key != "registered_sql_admission_ref"
            or request.mode != "workflow"
            or policy.effective_profile not in {"dev", "research"}
            or request.params.get("control_plane_transition") != "legacy_shadow"
            or request.params.get("backtest_native_forecast_request_ref") is not None
            or request.production_case_intake_ref is not None
            or request.params.get("production_case_intake_ref") is not None
            or not isinstance(request.trinity_bundle_ref, ArtifactRef)
            or request.registry_bundle_ref is None
        ):
            raise unprocessable_entity(
                "This input requires a registered SQL source and a selected candidate workflow",
                code="registered_sql_graph_input_workflow_profile_not_supported",
            )
        inputs[ds_key] = ds_ref
        if ds_key == "registered_sql_admission_ref":
            try:
                inputs["data_snapshot_ref"] = self._resolve_registered_sql_workflow_source(
                    ds_ref, principal=principal
                )
            except (FileNotFoundError, OSError, TypeError, ValueError) as exc:
                raise unprocessable_entity(
                    "The selected registered SQL source cannot be admitted for this workflow",
                    code="registered_sql_workflow_source_not_established",
                ) from exc

        # Optional refs
        for field_name, kind in _OPTIONAL_INPUT_KEYS.items():
            value = getattr(request, field_name, None)
            if value:
                if isinstance(value, ArtifactRef):
                    if value.kind != kind or value.media_type != "application/json":
                        raise ValueError(
                            f"workflow_input_ref_kind_or_media_type_invalid:{field_name}"
                        )
                    inputs[field_name] = value
                else:
                    inputs[field_name] = _make_artifact_ref(value, kind=kind)

        state_payload: dict[str, Any] = {
            "run_id": run_id,
            "inputs": inputs,
            "params": dict(request.params),
        }
        if selected_sql_input is not None:
            state_payload[_REGISTERED_SQL_GRAPH_INPUT_STATE_KEY] = selected_sql_input.model_dump(
                mode="json"
            )
        payload = {
            "run_id": run_id,
            "state_payload": state_payload,
            "checkpoint_policy": request.checkpoint_policy,
        }
        if stress_selection is not None:
            from polisyos.scientist import resolve_workflow_id
            from polisyos.scientist.orchestration.engine import ExperimentState

            try:
                _verify_workflow_stress_intent_sources(
                    self._artifact_store,
                    stress_selection.intent,
                    inputs,
                    tenant_id=stress_selection.tenant_id,
                    cell_id=stress_selection.cell_id,
                )
            except (OSError, RuntimeError, TypeError, ValueError) as exc:
                raise unprocessable_entity(
                    "The selected candidate, world and finite objective cannot be established.",
                    code="workflow_stress_selection_not_established",
                ) from exc
            candidate = stress_selection.intent.candidate_ref.model_dump(mode="json")
            params = state_payload["params"]
            if "policy_candidate_ref" in params and params["policy_candidate_ref"] != candidate:
                raise unprocessable_entity(
                    "The workflow candidate must match the candidate selected for stress.",
                    code="workflow_stress_candidate_selection_conflict",
                )
            params["policy_candidate_ref"] = candidate
            if (
                resolve_workflow_id(
                    ExperimentState(
                        run_id=run_id,
                        inputs=inputs,
                        params=params,
                        execution_profile=policy.effective_profile,
                    )
                )
                != "scientist_policy_design"
            ):
                raise unprocessable_entity(
                    "The workflow inputs select a different Scientist program.",
                    code="workflow_stress_profile_not_supported",
                )
            payload[_STRESS_INTENT_PAYLOAD_KEY] = stress_selection.model_dump(mode="json")
        if data_view_request_intent is not None:
            payload[_WORKFLOW_DATA_VIEW_REQUEST_INTENT_KEY] = data_view_request_intent.model_dump(
                mode="json"
            )
        self._enqueue_job(
            job_id=job_id,
            job_kind="workflow_run",
            run_id=run_id,
            pipeline_id=None,
            payload=payload,
            policy=policy,
            request_id=request_id,
            prepared_workflow_launch=prepared_workflow_launch,
        )

        if prepared_response is not None:
            return prepared_response
        return RunLaunchResponse(
            meta=_build_api_meta(request_id),
            status="accepted",
            run_id=run_id,
            job_id=job_id,
            effective_execution_profile=_typed_execution_profile(policy.effective_profile),
            message=f"Workflow run {run_id} accepted and queued for durable execution.",
        )

    def resolve_stress_objective_intent(
        self,
        *,
        run_id: str,
        tenant_id: str,
        cell_id: str,
    ) -> WorkflowStressObjectiveAdmission | None:
        """Reconcile the scoped live lease or historical job with its selected input."""
        try:
            read_scope = _reader_source_read_scope(tenant_id, cell_id)
            _require_source_read_owner(self._artifact_store, read_scope)
            jobs = self._control_store.list_jobs_by_run_and_kind(
                run_id=run_id, kind="workflow_run", limit=2
            )
            if len(jobs) != 1:
                return None
            job = jobs[0]
            if job.state == "completed":
                scope = self._control_store.historical_completed_job_execution_scope(
                    job_id=job.job_id, expected_run_id=run_id
                )
                live = None
            else:
                live = self._control_store.current_execution_job_admission()
                if not live.job.same_execution_inputs(job):
                    return None
                scope = live.scope
            if (scope.tenant_id, scope.cell_id) != (tenant_id, cell_id):
                return None
            created = self._control_store.get_job_created_outbox_event(job.job_id)
            if created is None or _STRESS_INTENT_SELECTED_PAYLOAD_REF_KEY not in created.payload:
                return None
            result = _read_workflow_stress_admission(
                self._artifact_store, job=job, scope=scope, created=created
            )
            if live is not None and not live.same_execution_identity(
                self._control_store.current_execution_job_admission()
            ):
                return None
        except (OSError, RuntimeError, TypeError, ValueError):
            return None
        return result

    def publish_decision_validity_event(
        self,
        request: DecisionValidityEventRequest,
        *,
        request_id: str | None = None,
        event_id: str | None = None,
        completed_hte_delivery: bool = False,
    ) -> DecisionValidityEventResponse:
        """Record a decision-dependency event and enqueue one deduplicated outbox notification."""
        if completed_hte_delivery and event_id is None:
            raise ValueError("completed_hte_validity_event_id_not_established")
        if request.monitor_event_ref is not None:
            if event_id is not None:
                raise ValueError("monitor_event_decision_validity_event_id_not_supported")
            return self._publish_monitor_decision_validity_event(
                request.monitor_event_ref,
                request_id=request_id,
            )
        world_correction = request.world_model_correction
        world_basis = None
        if world_correction is None and "world_model_correction" in request.payload:
            raise unprocessable_entity(
                "Verified world correction evidence requires the exact correction intake.",
                code="world_model_correction_intake_required",
            )
        if world_correction is not None:
            from polisyos.core.derivations import DerivationRefusalError
            from polisyos.fabric import WorldQueryError
            from polisyos.runtime.quality.world_model_record import (
                WorldModelRecordError,
                verify_observed_world_model_correction,
            )

            if event_id is not None or completed_hte_delivery:
                raise ValueError("world_model_correction_event_id_not_supported")
            try:
                world_basis = verify_observed_world_model_correction(
                    self._artifact_store,
                    previous_world_ref=world_correction.previous_world_ref,
                    corrected_world_ref=world_correction.corrected_world_ref,
                )
            except (
                artifacts.ArtifactIntegrityError,
                DerivationRefusalError,
                OSError,
                WorldModelRecordError,
                WorldQueryError,
            ) as exc:
                raise unprocessable_entity(
                    "The selected world correction could not be verified.",
                    code="world_model_correction_unverified",
                ) from exc
            request = DecisionValidityEventRequest(
                trigger_type=DecisionTriggerType.DATA_INVALIDATION,
                status=DecisionValidityStatus.STALE,
                reason="An exact observed world correction changes the decision basis.",
                dependency_keys=[f"data_snapshot:{world_basis.previous_snapshot_ref.artifact_id}"],
                source_ref=str(world_correction.corrected_world_ref.artifact_id),
                occurred_at=world_basis.valid_at,
                payload={
                    "world_model_correction": world_correction.model_dump(mode="json"),
                    "previous_snapshot_ref": world_basis.previous_snapshot_ref.model_dump(
                        mode="json"
                    ),
                    "corrected_snapshot_ref": world_basis.corrected_snapshot_ref.model_dump(
                        mode="json"
                    ),
                    "previous_certificate_ref": world_basis.previous_certificate_ref.model_dump(
                        mode="json"
                    ),
                    "corrected_certificate_ref": world_basis.corrected_certificate_ref.model_dump(
                        mode="json"
                    ),
                    "slot_id": world_basis.slot_id,
                    "previous_value": str(world_basis.previous_value),
                    "corrected_value": str(world_basis.corrected_value),
                    "source_known_at": world_basis.source_known_at.isoformat(),
                    "world_retained_at": world_basis.retained_at.isoformat(),
                },
            )
        dependency_keys = [item.strip() for item in request.dependency_keys if str(item).strip()]
        dedupe_key = request.dedupe_key or self._derive_decision_validity_dedupe_key(
            request,
            dependency_keys=dependency_keys,
        )
        if world_correction is not None:
            event_id = f"decision_world_correction_{dedupe_key}"
        trigger_type = request.trigger_type
        status = request.status
        reason = request.reason
        if trigger_type is None or status is None or reason is None:
            raise ValueError("decision_validity_legacy_event_fields_not_established")
        event = DecisionDependencyEvent(
            event_id=event_id or f"decision_evt_{uuid.uuid4().hex[:16]}",
            dedupe_key=dedupe_key,
            occurred_at=request.occurred_at or datetime.now(UTC).replace(microsecond=0),
            trigger_type=trigger_type,
            status=status,
            reason=reason,
            dependency_keys=dependency_keys,
            source_ref=request.source_ref,
            payload=dict(request.payload),
        )
        decision_validity = self._decision_validity_service
        try:
            if world_correction is not None and world_basis is not None:
                evaluations = decision_validity.record_world_model_correction_event(
                    event=event,
                    predecessor_packet_ref=world_correction.predecessor_packet_ref,
                    previous_snapshot_ref=world_basis.previous_snapshot_ref,
                )
            elif completed_hte_delivery:
                evaluations = decision_validity.apply_completed_hte_source_validity_event(
                    event=event
                )
            else:
                evaluations = decision_validity.record_dependency_event(event=event)
        except ValueError as exc:
            if world_correction is not None:
                if str(exc) == "world_model_correction_predecessor_changed":
                    raise conflict(
                        "The exact predecessor is no longer the current decision.",
                        code="world_model_correction_predecessor_changed",
                    ) from exc
                if not str(exc).startswith("world_model_correction_"):
                    raise
                raise unprocessable_entity(
                    "The selected world basis is not bound to this decision.",
                    code="world_model_correction_decision_basis_unverified",
                ) from exc
            if str(exc) != "semantic_epoch_dependency_requires_owner_batch":
                raise
            raise unprocessable_entity(
                "Semantic-epoch dependencies require the owner-verified batch intake.",
                code="semantic_epoch_dependency_requires_owner_batch",
            ) from exc
        affected_statuses: dict[str, int] = {}
        affected_packets: list[str] = []
        for evaluation in evaluations:
            status = evaluation.status.value
            affected_statuses[status] = affected_statuses.get(status, 0) + 1
            if (
                evaluation.decision_packet_ref
                and evaluation.decision_packet_ref not in affected_packets
            ):
                affected_packets.append(evaluation.decision_packet_ref)
        self._control_store.enqueue_outbox_event(
            topic="control.decision_validity.event_published",
            event_key=dedupe_key,
            payload={
                "event_id": event.event_id,
                "dedupe_key": dedupe_key,
                "trigger_type": event.trigger_type.value,
                "status": event.status.value,
                "reason": event.reason,
                "dependency_keys": list(event.dependency_keys),
                "source_ref": event.source_ref,
                "affected_packets": affected_packets,
                "affected_statuses": affected_statuses,
            },
            **({"require_matching_payload": True} if completed_hte_delivery else {}),
        )
        return DecisionValidityEventResponse(
            meta=_build_api_meta(request_id),
            event_id=event.event_id,
            dedupe_key=dedupe_key,
            affected_packets=affected_packets,
            affected_statuses=affected_statuses,
            message=(
                f"Decision validity event {event.event_id} accepted for "
                f"{len(affected_packets)} packet(s)."
            ),
        )

    @overload
    def _publish_monitor_decision_validity_event(
        self,
        monitor_event_ref: ArtifactRef,
        *,
        request_id: str | None,
        published_signature_custody: Literal[False] = False,
    ) -> DecisionValidityEventResponse: ...

    @overload
    def _publish_monitor_decision_validity_event(
        self,
        monitor_event_ref: ArtifactRef,
        *,
        request_id: str | None,
        published_signature_custody: Literal[True],
    ) -> PublishedSignatureCustodyLifecyclePublication: ...

    def _publish_monitor_decision_validity_event(
        self,
        monitor_event_ref: ArtifactRef,
        *,
        request_id: str | None,
        published_signature_custody: bool = False,
    ) -> DecisionValidityEventResponse | PublishedSignatureCustodyLifecyclePublication:
        """Content-bind the monitor arm before deriving any lifecycle consequence."""

        try:
            from polisyos.scientist.governance.continuous import (
                resolve_governance_monitor_event,
            )

            persisted = resolve_governance_monitor_event(
                self._artifact_store,
                monitor_event_ref,
            )
        except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
            raise unprocessable_entity(
                "The governance monitor event could not be resolved exactly.",
                code="monitor_event_unresolvable",
            ) from exc
        event = persisted.event
        perturbation = event.perturbation
        if perturbation is None and not published_signature_custody:
            raise unprocessable_entity(
                "The monitor event does not carry a typed epoch perturbation.",
                code="monitor_event_perturbation_missing",
            )
        if event.observed_epoch_ref is None and not published_signature_custody:
            raise unprocessable_entity(
                "The monitor event does not bind the epoch in which it was observed.",
                code="monitor_event_epoch_binding_missing",
            )
        if published_signature_custody and (
            perturbation is not None
            or event.scope.get("custody_subject") != "published_signature"
            or event.metadata.get("published_signature_custody") != "advisory"
        ):
            raise unprocessable_entity(
                "The custody watcher event is not an advisory published-signature signal.",
                code="published_signature_custody_event_invalid",
            )

        try:
            bridge = self._epoch_claim_lifecycle_bridge.bridge_monitor_event(
                monitor_event_ref=monitor_event_ref,
                actor_id="runtime.control.decision_validity.monitor_event",
            )
        except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
            raise unprocessable_entity(
                "The monitor event could not be bound to the packet claim lifecycle.",
                code="monitor_event_lifecycle_bridge_rejected",
            ) from exc
        if bridge.monitor_event != persisted:
            raise unprocessable_entity(
                "The lifecycle bridge resolved different monitor bytes.",
                code="monitor_event_lifecycle_bridge_rejected",
            )
        advisory_event_ref: ArtifactRef | None = None
        if not published_signature_custody:
            try:
                advisory_event_ref = persist_advisory_perturbation_event(
                    store=self._artifact_store,
                    persisted_monitor_event=persisted,
                )
            except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
                raise unprocessable_entity(
                    "The monitor event could not be bound to the epoch advisory stream.",
                    code="monitor_event_epoch_advisory_rejected",
                ) from exc

        if published_signature_custody:
            source_class = "published_signature_custody"
        else:
            if perturbation is None:
                raise unprocessable_entity(
                    "The monitor event does not carry a typed epoch perturbation.",
                    code="monitor_event_perturbation_missing",
                )
            source_class = perturbation.source_class
        trigger = DecisionTriggerRecord(
            trigger_type=(
                DecisionTriggerType.POST_DEPLOYMENT_REFUTATION
                if published_signature_custody
                else _MONITOR_TRIGGER_BY_SOURCE_CLASS[source_class]
            ),
            status=(
                DecisionValidityStatus.WARNING
                if event.advisory_posture == "annotation_only"
                else DecisionValidityStatus.REVIEW_REQUIRED
            ),
            reason=event.reason,
            source_ref=str(monitor_event_ref.artifact_id),
            details={
                "monitor_event_ref": monitor_event_ref.model_dump(mode="json"),
                "source_class": source_class,
                "observed_epoch_ref": event.observed_epoch_ref,
                "advisory_event_ref": (
                    advisory_event_ref.model_dump(mode="json")
                    if advisory_event_ref is not None
                    else None
                ),
            },
        )
        evaluation = self._decision_validity_service.mark_packet_trigger(
            packet_ref=str(event.decision_packet_ref.artifact_id),
            trigger=trigger,
        )
        dedupe_key = f"monitor:{monitor_event_ref.artifact_id}"
        affected_packets = [str(event.decision_packet_ref.artifact_id)]
        affected_statuses = {evaluation.status.value: 1}
        self._control_store.enqueue_outbox_event(
            topic=(
                "control.decision_validity.published_signature_custody"
                if published_signature_custody
                else "control.decision_validity.monitor_event_published"
            ),
            event_key=dedupe_key,
            payload={
                "event_id": event.event_id,
                "dedupe_key": dedupe_key,
                "monitor_event_ref": monitor_event_ref.model_dump(mode="json"),
                "lifecycle_bridge_result_ref": bridge.result_ref.model_dump(mode="json"),
                "advisory_event_ref": (
                    advisory_event_ref.model_dump(mode="json")
                    if advisory_event_ref is not None
                    else None
                ),
                "source_class": source_class,
                "affected_packets": affected_packets,
                "affected_statuses": affected_statuses,
            },
        )
        if published_signature_custody:
            return PublishedSignatureCustodyLifecyclePublication(
                event_id=event.event_id,
                dedupe_key=dedupe_key,
                affected_packets=affected_packets,
                affected_statuses=affected_statuses,
                monitor_event_ref=monitor_event_ref,
                lifecycle_bridge_result_ref=bridge.result_ref,
            )
        return DecisionValidityEventResponse(
            meta=_build_api_meta(request_id),
            event_id=event.event_id,
            dedupe_key=dedupe_key,
            affected_packets=affected_packets,
            affected_statuses=affected_statuses,
            monitor_event_ref=monitor_event_ref,
            lifecycle_bridge_result_ref=bridge.result_ref,
            advisory_event_ref=advisory_event_ref,
            message=(
                f"Governance monitor event {event.event_id} was content-bound to "
                "the claim lifecycle and epoch advisory stream."
            ),
        )

    def publish_published_signature_custody_event(
        self,
        monitor_event_ref: ArtifactRef,
    ) -> PublishedSignatureCustodyLifecyclePublication:
        """Bridge one persisted advisory signature-custody event into lifecycle and outbox state."""

        result = self._publish_monitor_decision_validity_event(
            monitor_event_ref,
            request_id=None,
            published_signature_custody=True,
        )
        if not isinstance(result, PublishedSignatureCustodyLifecyclePublication):
            raise RuntimeError("published_signature_custody_publication_type_mismatch")
        return result

    def admit_epoch_validity_batch(
        self,
        request: EpochValidityBatchRequest,
        *,
        request_id: str | None = None,
    ) -> EpochValidityBatchResponse:
        """Delegate the two-field request to the container-owned owner intake."""

        try:
            receipt = self._decision_validity_service.admit_epoch_validity_batch(
                transition_artifact_ref=request.transition_artifact_ref,
                requested_query_context_ref=request.requested_query_context_ref,
            )
        except ValueError as exc:
            code = str(exc)
            if code == "batch_pending":
                raise conflict("An epoch validity batch is already pending.", code=code) from exc
            if code not in _EPOCH_VALIDITY_INTAKE_FAILURE_CODES:
                raise
            raise unprocessable_entity(
                "The epoch validity batch failed owner verification.",
                code=code,
            ) from exc
        except RuntimeError as exc:
            if str(exc) not in {
                "decision_validity_owner_state_corrupt",
                "decision_validity_epoch_receipt_unresolved",
            }:
                raise
            raise unprocessable_entity(
                "The Decision Validity owner state could not be verified.",
                code="decision_validity_owner_state_corrupt",
            ) from exc
        completed_evidence = (
            self._decision_validity_service.resolve_completed_epoch_batch_evidence_by_id(
                batch_id=receipt.batch_id
            )
        )
        claim_bridge_result_refs: list[ArtifactRef] = []
        for packet_id in receipt.affected_packet_refs:
            packet_artifact_id = artifacts.ArtifactID.model_validate(packet_id)
            packet_manifest = self._artifact_store.get_manifest(packet_artifact_id)
            bridge_result = self._epoch_claim_lifecycle_bridge.bridge_completed_batch(
                batch_receipt_ref=completed_evidence.batch_receipt_ref,
                decision_packet_ref=ArtifactRef(
                    artifact_id=packet_manifest.artifact_id,
                    kind=packet_manifest.kind,
                    media_type=packet_manifest.media_type,
                ),
                requested_query_context_ref=receipt.requested_query_context_ref,
            )
            if isinstance(bridge_result, ClaimLifecycleBridgeAdvanced):
                claim_bridge_result_refs.append(bridge_result.bridge_result.bridge_result_ref)
        return EpochValidityBatchResponse(
            meta=_build_api_meta(request_id),
            batch_id=receipt.batch_id,
            state=receipt.state,
            transition=receipt.transition_artifact_ref,
            completion_receipt=receipt,
            affected_packet_refs=receipt.affected_packet_refs,
            claim_bridge_result_refs=tuple(claim_bridge_result_refs),
        )

    def get_decision_validity_summary(
        self,
        packet_ref: str,
        *,
        run_id: str | None = None,
        request_id: str | None = None,
    ) -> DecisionValiditySummaryResponse:
        """Read the latest decision-validity lifecycle summary for a decision packet ref."""
        summary = self._decision_validity_service.get_summary(packet_ref)
        lifecycle_payload = dict(summary.get("lifecycle") or {})
        return DecisionValiditySummaryResponse(
            meta=_build_api_meta(request_id),
            run_id=run_id,
            decision_packet_ref=_make_artifact_ref(
                packet_ref,
                kind="scientist.decision_packet",
            ),
            status=summary["status"],
            lifecycle_status=summary["status"],
            checked_at=summary["checked_at"],
            reasons=list(summary.get("reasons") or []),
            triggers=list(summary.get("triggers") or []),
            review_required=bool(summary.get("review_required")),
            supersedes_decision_ref=_artifact_ref_from_summary_payload(
                summary.get("supersedes_decision_ref"),
                kind="scientist.decision_packet",
            ),
            superseded_by_ref=_artifact_ref_from_summary_payload(
                summary.get("superseded_by_ref"),
                kind="scientist.decision_packet",
            ),
            evaluation_ref=_artifact_ref_from_summary_payload(
                summary.get("evaluation_ref"),
                kind="scientist.decision_validity_evaluation",
            ),
            decision_lineage_key=str(summary.get("decision_lineage_key") or packet_ref),
            recommended_action=str(summary.get("recommended_action") or "none"),
            lifecycle=DecisionValidityLifecycleSummary(
                status=summary["status"],
                events=list(lifecycle_payload.get("events") or []),
                transitions=list(lifecycle_payload.get("transitions") or []),
                pending_reviews=[
                    DecisionValidityPendingReview.model_validate(item)
                    for item in (lifecycle_payload.get("pending_reviews") or [])
                ],
                scheduled_jobs=list(lifecycle_payload.get("scheduled_jobs") or []),
                reissue_candidates=[
                    _make_artifact_ref(
                        candidate["artifact_id"],
                        kind="scientist.decision_reissue_plan",
                    )
                    for candidate in (lifecycle_payload.get("reissue_candidates") or [])
                    if isinstance(candidate, dict) and isinstance(candidate.get("artifact_id"), str)
                ],
                latest_transition_at=lifecycle_payload.get("latest_transition_at"),
            ),
        )

    def reissue_run(
        self,
        run_id: str,
        *,
        request_id: str | None = None,
        principal: RuntimePrincipal | None = None,
    ) -> dict[str, str | None]:
        """Prepare a human-gated reissue payload and enqueue the replacement workflow run."""
        from ..feedback import FeedbackService
        from ..run_index import RunIndexService

        run_index = RunIndexService(
            store=self._artifact_store,
            core_runs_root=self._core_runs_root,
        )
        run = run_index.get_run(run_id)
        policy = self._resolve_execution_policy(
            requested_profile=_coerce_optional_execution_profile(run.details.execution_profile),
            policy_flags=PolicyFlags(),
            principal=principal,
        )
        feedback = FeedbackService(store=self._artifact_store, run_index=run_index)
        prepared = feedback.prepare_reissue(run)
        job_id = uuid.uuid4().hex
        payload = {
            "run_id": prepared.reissued_run_id,
            "state_payload": prepared.state_payload,
            "checkpoint_policy": "strict",
        }
        self._enqueue_job(
            job_id=job_id,
            job_kind="workflow_run",
            run_id=prepared.reissued_run_id,
            pipeline_id=None,
            payload=payload,
            policy=policy,
            request_id=request_id,
        )
        return {
            "job_id": job_id,
            "run_id": prepared.reissued_run_id,
            "effective_execution_profile": policy.effective_profile,
            "monitoring_report_ref": prepared.monitoring_report_ref,
            "compare_report_ref": prepared.compare_report_ref,
            "reissue_plan_ref": prepared.reissue_plan_ref,
            "message": (
                f"Reissue for run {run_id} accepted as {prepared.reissued_run_id} "
                "and queued for durable execution."
            ),
        }

    def _bind_registered_sql_graph_input(
        self,
        *,
        job: ControlJobRecord,
        inputs: Mapping[str, Any],
        raw_selection: object,
    ) -> RegisteredSQLGraphInput:
        """Bind the candidate input to the authenticated creation scope and live lease."""
        from .registered_sql_graph_input import RegisteredSQLGraphInput

        original = self._control_store.current_execution_job_admission()
        scope = original.scope
        tenant_id, cell_id = scope.tenant_id, scope.cell_id
        if (
            not original.matches_job_record(job)
            or job.effective_execution_profile not in {"dev", "research"}
            or scope.status != "established"
            or not scope.actor_authenticated
            or not scope.actor_subject
            or not tenant_id
            or not cell_id
        ):
            raise ValueError("registered_sql_graph_input_worker_scope_not_established")
        admission_ref = ArtifactRef.model_validate(inputs["registered_sql_admission_ref"])

        def current_snapshot() -> DataSnapshotRef:
            active = self._control_store.current_execution_job_admission()
            if not original.same_execution_identity(active):
                raise ControlJobLeaseLostError("registered_sql_graph_input_worker_scope_changed")
            return self._resolve_registered_sql_workflow_source_for_scope(
                admission_ref, tenant_id=tenant_id, cell_id=cell_id
            )

        return RegisteredSQLGraphInput(
            selection=RegisteredSQLGraphInputSelection.model_validate(raw_selection),
            registered_sql_admission_ref=admission_ref,
            current_snapshot=current_snapshot,
            tenant_context=ArtifactTenantContextInfo(tenant_id=tenant_id, cell_id=cell_id),
            run_id=str(job.run_id),
        )

    def _run_legacy_scientist_workflow(
        self,
        state_payload: dict[str, Any],
        *,
        job: ControlJobRecord | None = None,
    ) -> _LegacyScientistWorkflowRun:
        from polisyos.scientist.api import run_experiment

        execution_payload = dict(state_payload)
        stress_selection = execution_payload.pop(_STRESS_INTENT_LIVE_STATE_KEY, None)
        if stress_selection is not None and (
            type(stress_selection) is not WorkflowStressObjectiveAdmission
            or job is None
            or (stress_selection.job_id, stress_selection.run_id) != (job.job_id, job.run_id)
        ):
            raise ValueError("workflow_stress_live_selection_not_established")
        # These values are already bound to the admitted job and installed
        # execution context. They are runtime custody, not Scientist inputs.
        # The strict ExperimentState boundary accepts the canonical run/job
        # identifiers and receives tenant/cell scope from the installed context.
        for key in _SCIENTIST_RUNTIME_ONLY_STATE_KEYS:
            execution_payload.pop(key, None)
        registered_sql_input = None
        if _REGISTERED_SQL_GRAPH_INPUT_STATE_KEY in execution_payload:
            raw_selection = execution_payload.pop(_REGISTERED_SQL_GRAPH_INPUT_STATE_KEY)
            raw_inputs = execution_payload.get("inputs")
            if job is None or not isinstance(raw_inputs, Mapping):
                raise ValueError("registered_sql_graph_input_worker_scope_not_established")
            registered_sql_input = self._bind_registered_sql_graph_input(
                job=job, inputs=raw_inputs, raw_selection=raw_selection
            )
        raw_context = execution_payload.pop(
            _EVALUATION_SAFETY_EXECUTION_CONTEXT_KEY,
            None,
        )
        execution_context = (
            EvaluationExecutionContext.model_validate(raw_context)
            if raw_context is not None
            else None
        )
        foundry_capture: _RuntimeOriginCapturingFoundryPort | None = None
        source_experiment_state_ref: ArtifactRef | None = None
        if job is not None:
            if job.kind != "workflow_run" or not job.run_id or not job.lease_owner:
                raise ValueError("runtime_graph_producer_scope_not_established")
            from polisyos.scientist.adapters.foundry_bridge import DefaultFoundryPort

            foundry_capture = _RuntimeOriginCapturingFoundryPort(
                delegate=DefaultFoundryPort(),
                job_id=job.job_id,
                run_id=str(job.run_id),
                attempt=job.attempt,
                lease_owner=job.lease_owner,
                registered_sql_input=registered_sql_input,
            )
        protected_promotion = None
        if (
            job is not None
            and registered_sql_input is None
            and stress_selection is None
            and self._protected_promotion_runtime is not None
        ):
            from polisyos.runtime.http.services.control.workflow_protected_promotion import (
                bind_workflow_protected_promotion,
            )

            protected_promotion = bind_workflow_protected_promotion(
                control_store=self._control_store,
                artifact_store=self._artifact_store,
                runtime=self._protected_promotion_runtime,
                job=job,
                purpose=self._protected_promotion_purpose,
            )
        try:
            with self._workflow_checkpoint_execution_scope():
                budget_middleware = self._configured_workflow_budget_middleware()
                execution_kwargs: dict[str, Any] = (
                    {"budget_middleware": budget_middleware}
                    if budget_middleware is not None
                    else {}
                )
                if self._workflow_continuation_profile == "single_owner_local_v1":
                    execution_kwargs["strict_budget_attempts"] = True
                if self._workflow_continuation_profile is not None:
                    execution_kwargs["capture_workflow_execution_admission"] = True
                if protected_promotion is not None:
                    execution_kwargs["protected_promotion"] = protected_promotion
                if stress_selection is not None:
                    execution_kwargs["stress_intent_owner"] = self
                final_state = run_experiment(
                    execution_payload,
                    store=self._artifact_store,
                    foundry=foundry_capture,
                    epoch_certificate_issuance_owner=self._epoch_certificate_issuance_owner,
                    eval_safety_execution_context=execution_context,
                    eval_safety_verifier=(
                        self._evaluation_safety_admission_verifier
                        if execution_context is not None
                        else None
                    ),
                    method_metric_selection_owner=self if job is not None else None,
                    completed_method_hte_selection_owner=self if job is not None else None,
                    **execution_kwargs,
                )
            if not isinstance(final_state, dict):
                raise TypeError("legacy_scientist_workflow_final_state_not_mapping")
            graph_output_refs = _scientist_graph_output_refs(final_state)
            if registered_sql_input is not None and (
                job is None
                or foundry_capture is None
                or not foundry_capture.registered_sql_result_captured
                or self._selected_graph_source_refs(
                    graph_output_refs,
                    job=job,
                    producer_receipt=foundry_capture.producer_receipt(),
                )
                is None
            ):
                raise ValueError("registered_sql_graph_input_numerical_result_not_established")
        except Exception as exc:
            if foundry_capture is None:
                raise
            from polisyos.runtime.http.services.control.workspace_loop_transition import (
                _LegacyScientistWorkflowError,
            )

            raise _LegacyScientistWorkflowError(
                str(exc),
                graph_producer_receipt=foundry_capture.producer_receipt(),
            ) from exc
        if job is not None:
            source_experiment_state_ref = self._legacy_scientist_final_state_ref(job=job)
        del final_state
        return _LegacyScientistWorkflowRun(
            graph_output_refs=graph_output_refs,
            source_experiment_state_ref=source_experiment_state_ref,
            graph_producer_receipt=(
                foundry_capture.producer_receipt() if foundry_capture is not None else None
            ),
        )

    def _legacy_scientist_final_state_ref(
        self,
        *,
        job: ControlJobRecord,
    ) -> ArtifactRef | None:
        """Resolve the final-state output from this job's actual terminal Core run."""
        if job.kind != "workflow_run" or not isinstance(job.run_id, str) or not job.run_id:
            return None
        try:
            created = self._control_store.get_job_created_event_payload(job.job_id)
        except RuntimeError, ValueError:
            return None
        if (
            created.get("job_id") != job.job_id
            or created.get("run_id") != job.run_id
            or created.get("job_kind") != "workflow_run"
        ):
            return None
        execution_scope = created.get("execution_scope")
        if not isinstance(execution_scope, Mapping):
            return None
        tenant_id = execution_scope.get("tenant_id")
        cell_id = execution_scope.get("cell_id")
        if not isinstance(tenant_id, str) or not tenant_id:
            return None
        return self._terminal_experiment_state_ref_for_control_job(
            job_id=job.job_id,
            run_id=job.run_id,
            tenant_id=tenant_id,
            cell_id=cell_id if isinstance(cell_id, str) else None,
        )

    # ---- NL launch (agent circuit) ----------------------------------------

    def _validate_control_nl_data_snapshot(self, reference: DataSnapshotRef) -> DataSnapshot:
        """Resolve and type-check one exact DataSnapshot profile view."""
        from polisyos.core.artifacts import validate_core_model_json_artifact
        from polisyos.runtime.http.services.predictive_calibration import (
            _require_selected_ref,
        )

        if type(reference) is not DataSnapshotRef:
            raise ValueError("control_nl_data_snapshot_ref_untyped")
        if reference.manifest_profile_sha256 is None:
            raise ValueError("control_nl_data_snapshot_profile_missing")
        _require_selected_ref(
            self._artifact_store,
            reference,
            expected_kind="fabric.data_snapshot",
        )
        manifest = self._artifact_store.get_manifest(reference)
        schema = getattr(manifest, "artifact_schema", None)
        if (
            schema is None
            or schema.name != DataSnapshot.ARTIFACT_SCHEMA_NAME
            or schema.version not in DataSnapshot.ARTIFACT_SCHEMA_VERSIONS
        ):
            raise ValueError("control_nl_data_snapshot_schema_mismatch")
        snapshot = validate_core_model_json_artifact(
            DataSnapshot,
            self._artifact_store,
            reference,
        )
        if snapshot.data_ref.manifest_profile_sha256 is None:
            raise ValueError("control_nl_data_snapshot_data_profile_missing")
        _require_selected_ref(self._artifact_store, snapshot.data_ref, expected_kind=None)
        from polisyos.runtime.quality.data_snapshot_lineage import (
            validate_data_snapshot_owner_lineage,
        )

        validate_data_snapshot_owner_lineage(
            self._artifact_store,
            reference,
            snapshot,
        )
        return snapshot

    def _validate_control_nl_predictive_basis(
        self,
        snapshot_ref: DataSnapshotRef,
        profile_ref: ArtifactRef,
        *,
        unit_id: str,
        resolved_profile: object | None = None,
    ) -> None:
        """Recompute the selected profile-to-snapshot join before N4 execution."""
        from collections.abc import Mapping

        from polisyos.core.artifacts import ensure_ir_artifact_store
        from polisyos.ir import get_json_artifact
        from polisyos.runtime.quality.forecast_profile_binding import (
            join_profile_member_to_observed_series,
        )

        if type(snapshot_ref) is not DataSnapshotRef or type(profile_ref) is not ArtifactRef:
            raise ValueError("control_nl_predictive_basis_ref_untyped")
        snapshot = self._validate_control_nl_data_snapshot(snapshot_ref)
        binding = resolved_profile or self._validate_control_nl_value_data_profile(profile_ref)
        profile = getattr(binding, "profile", None)
        source_projection_ref = getattr(binding, "source_projection_ref", None)
        projection = getattr(binding, "projection", None)
        source_passport = getattr(binding, "source_passport", None)
        if (
            profile is None
            or source_projection_ref is None
            or projection is None
            or getattr(profile, "outcome", None) is None
        ):
            raise ValueError("control_nl_predictive_basis_profile_incomplete")
        observed_data_ref = ArtifactRef.model_validate(snapshot.data_ref.model_dump(mode="python"))
        observed_payload = get_json_artifact(
            ensure_ir_artifact_store(self._artifact_store),
            observed_data_ref,
        )
        if not isinstance(observed_payload, Mapping):
            raise ValueError("control_nl_predictive_basis_observed_data_invalid")
        join_profile_member_to_observed_series(
            profile=profile,
            profile_ref=profile_ref,
            source_projection_ref=source_projection_ref,
            projection=projection,
            observed_source_ref=ArtifactRef.model_validate(snapshot_ref.model_dump(mode="python")),
            observed_data_ref=observed_data_ref,
            target_metric=profile.outcome,
            unit_id=unit_id,
            observed_values=observed_payload.get(profile.outcome),
            source_passport=source_passport,
        )

    def _validate_control_nl_exact_ref(self, reference: ArtifactRef, *, expected_kind: str) -> None:
        """Require an exact, selected JSON CAS view of one declared forecast input."""
        from polisyos.runtime.http.services.predictive_calibration import (
            _require_selected_ref,
        )

        if (
            type(reference) is not ArtifactRef
            or reference.kind != expected_kind
            or reference.media_type != "application/json"
            or reference.manifest_profile_sha256 is None
        ):
            raise ValueError("control_nl_predictive_input_ref_invalid")
        _require_selected_ref(self._artifact_store, reference, expected_kind=expected_kind)

    def _validate_control_nl_value_data_profile(self, reference: ArtifactRef) -> object:
        """Resolve an exact selected value profile through this app's bound source."""
        from polisyos.runtime.http.services.predictive_calibration import (
            _validate_selected_value_data_profile,
        )
        from polisyos.runtime.quality.substrate_registry import run_catalog_source_call

        if type(reference) is not ArtifactRef:
            raise ValueError("control_nl_value_data_profile_ref_untyped")
        return run_catalog_source_call(
            self._catalog_serving_source,
            _validate_selected_value_data_profile,
            self._artifact_store,
            reference,
        )

    async def launch_nl_run(
        self,
        request: NaturalLanguageRunRequest,
        *,
        request_id: str | None = None,
        principal: RuntimePrincipal | None = None,
        authorization_proof: object | None = None,
        authorization_request_body: bytes | None = None,
        authorization_query_bytes: bytes = b"",
        idempotency_key: str | None = None,
        on_pre_admission_attempt: Callable[[str], None] | None = None,
    ) -> RunLaunchResponse:
        """Queue a natural-language agent run and apply execution-policy fallback constraints."""
        from polisyos.core.run.context import new_run_id

        if authorization_proof is None:
            raise ValueError("nl_route_authorization_proof_not_established")
        _validate_nl_request_json_values(request)
        if request.data_source is not None and isinstance(
            request.data_source.data_snapshot_ref, DataSnapshotRef
        ):
            try:
                self._validate_control_nl_data_snapshot(request.data_source.data_snapshot_ref)
            except Exception as exc:
                reason = getattr(exc, "code", None)
                raise RuntimeHTTPError(
                    status_code=422,
                    error="request_validation_failed",
                    detail=(
                        "Selected data snapshot is not an exact typed profile in this run scope."
                    ),
                    code="nl_data_snapshot_not_admitted",
                    extensions={"reason": reason or type(exc).__name__},
                ) from exc
        if request.value_data_profile_ref is not None:
            try:
                resolved_profile = self._validate_control_nl_value_data_profile(
                    request.value_data_profile_ref
                )
                profile = getattr(resolved_profile, "profile", None)
                rows = getattr(profile, "rows", ())
                if not any(
                    getattr(row, "unit_id", None) == request.value_data_unit_id for row in rows
                ):
                    raise ValueError("selected_value_data_unit_not_in_profile")
                for reference, expected_kind in (
                    (request.model_spec_ref, "ir.model_spec"),
                    (request.policy_spec_ref, "ir.policy_spec"),
                    (request.calibration_rule_ref, "ir.forecast_calibration_rule"),
                ):
                    if reference is None:
                        raise ValueError("selected_predictive_input_missing")
                    self._validate_control_nl_exact_ref(
                        reference,
                        expected_kind=expected_kind,
                    )
                data_source = request.data_source
                if data_source is None:
                    raise ValueError("nl_predictive_input_data_source_not_established")
                snapshot_ref = data_source.data_snapshot_ref
                if type(snapshot_ref) is not DataSnapshotRef:
                    raise ValueError("selected_predictive_snapshot_not_typed")
                self._validate_control_nl_predictive_basis(
                    snapshot_ref,
                    request.value_data_profile_ref,
                    unit_id=request.value_data_unit_id or "",
                    resolved_profile=resolved_profile,
                )
            except Exception as exc:
                reason = getattr(exc, "code", None)
                raise RuntimeHTTPError(
                    status_code=422,
                    error="request_validation_failed",
                    detail=(
                        "The selected predictive input set does not join to this run's exact "
                        "source."
                    ),
                    code="nl_predictive_input_basis_not_admitted",
                    extensions={"reason": reason or type(exc).__name__},
                ) from exc
        run_id = new_run_id()
        job_id = uuid.uuid4().hex
        request_id = request_id or f"control-job:{job_id}"
        policy = self._resolve_execution_policy(
            requested_profile=request.execution_profile,
            policy_flags=request.policy_flags,
            principal=principal,
        )
        requested_models = _dedupe_models(list(request.llm_models or []))
        if request.llm_model and request.llm_model not in requested_models:
            requested_models.insert(0, request.llm_model)
        if not _is_multimodel_enabled() and len(requested_models) > 1:
            requested_models = requested_models[:1]
        if not requested_models:
            raise unprocessable_entity(
                "Natural-language production runs require a configured LLM model.",
                code="llm_model_unconfigured",
            )
        request_snapshot = {
            "schema_version": _nl_request_snapshot_schema(request),
            "digest_profile": _NL_REQUEST_SNAPSHOT_DIGEST_PROFILE,
            "request": _nl_request_snapshot_request_values(request),
            "normalized_llm_models": list(requested_models),
        }
        request_body_bytes = (
            authorization_request_body
            if authorization_request_body is not None
            else _nl_request_body_bytes(request)
        )
        authorization_receipt = (
            _build_nl_authorization_receipt(
                authorization_proof,
                request_id=request_id,
                request=request,
                request_body_bytes=request_body_bytes,
                request_query_bytes=authorization_query_bytes,
                normalized_llm_models=requested_models,
            )
            if authorization_proof is not None
            else None
        )
        if authorization_receipt is not None:
            permission_snapshot = authorization_receipt.get("permission_snapshot")
            if not isinstance(permission_snapshot, Mapping) or (
                permission_snapshot.get("subject") != policy.actor.get("subject")
                or permission_snapshot.get("tenant_id") != policy.actor.get("tenant_id")
                or tuple(permission_snapshot.get("roles", ()))
                != tuple(sorted(policy.actor.get("roles", ())))
            ):
                raise ValueError("nl_route_authorization_actor_binding_mismatch")
        provider_preflight_payload: dict[str, Any] | None = None
        pre_admission_attempt_id: str | None = None
        pre_admission_preflight_no_call = False
        provider_preflight_required = (
            policy.effective_profile in CONTROL_PRE_ADMISSION_SETTLEMENT_REQUIRED_PROFILES
        )
        if requested_models and (
            on_pre_admission_attempt is not None or provider_preflight_required
        ):
            from polisyos.scientist.orchestration.engine import (
                BudgetLedgerProducerRunBinding,
            )

            preflight_execution_scope = self._execution_scope_for_policy(policy)
            producer_settlement_store = self._llm_producer_settlement_store
            producer_run_binding = None
            if (
                producer_settlement_store is not None
                and preflight_execution_scope.status == "established"
                and preflight_execution_scope.tenant_id is not None
                and preflight_execution_scope.cell_id is not None
            ):
                producer_run_binding = BudgetLedgerProducerRunBinding(
                    run_id=run_id,
                    tenant_id=preflight_execution_scope.tenant_id,
                    cell_id=preflight_execution_scope.cell_id,
                    profile_id=policy.effective_profile,
                    control_job_id=job_id,
                )
            if idempotency_key is not None and (
                not idempotency_key
                or idempotency_key != idempotency_key.strip()
                or len(idempotency_key) > 128
                or any(ord(character) < 33 or ord(character) > 126 for character in idempotency_key)
            ):
                raise unprocessable_entity(
                    (
                        "Idempotency-Key must be a non-empty printable ASCII value of at most "
                        "128 characters."
                    ),
                    code="control_pre_admission_idempotency_key_invalid",
                )
            if principal is None or not principal.authenticated:
                raise forbidden(
                    (
                        "Natural-language launch ownership requires an authenticated actor, "
                        "tenant, and cell scope."
                    ),
                    code="control_pre_admission_scope_not_established",
                )
            if idempotency_key is None:
                raise unprocessable_entity(
                    (
                        "Every HTTP natural-language launch requires an Idempotency-Key for "
                        "safe recovery."
                    ),
                    code="control_pre_admission_idempotency_key_required",
                )
            scope_values = (principal.subject, principal.tenant_id, principal.cell_id)
            scope_sentinels = {
                "unknown",
                "tenant-unknown",
                "cell-unknown",
                "anonymous",
                "none",
                "null",
            }
            if any(
                not isinstance(value, str)
                or not value
                or value != value.strip()
                or value.casefold() in scope_sentinels
                for value in scope_values
            ):
                raise forbidden(
                    (
                        "Natural-language launch ownership requires an authenticated actor, "
                        "tenant, and cell scope."
                    ),
                    code="control_pre_admission_scope_not_established",
                )
            if (
                preflight_execution_scope.status != "established"
                or preflight_execution_scope.actor_subject != principal.subject
                or preflight_execution_scope.tenant_id != principal.tenant_id
                or preflight_execution_scope.cell_id != principal.cell_id
            ):
                raise forbidden(
                    "Natural-language launch scope does not match the authenticated principal.",
                    code="control_pre_admission_scope_mismatch",
                )
            authorization_snapshot = (
                authorization_receipt.get("permission_snapshot")
                if isinstance(authorization_receipt, Mapping)
                else None
            )
            if not isinstance(authorization_snapshot, Mapping):
                raise ValueError("nl_route_authorization_snapshot_not_established")
            intent_binding = {
                "schema_version": "polisyos.runtime.control_pre_admission_intent.v1",
                "request_content_sha256": _nl_request_snapshot_content_hash(request_snapshot),
                "actor_subject": principal.subject,
                "tenant_id": principal.tenant_id,
                "cell_id": principal.cell_id,
                "effective_execution_profile": policy.effective_profile,
                "authorization_permission": authorization_snapshot.get("required_permission"),
                "authorization_resource_sha256": authorization_snapshot.get("resource_digest"),
            }
            idempotency_digest = (
                hashlib.sha256(idempotency_key.encode("ascii")).hexdigest()
                if idempotency_key is not None
                else None
            )
            if idempotency_digest is None:
                raise RuntimeError("billable pre-admission intent key was not established")
            pre_admission_attempt_id = hashlib.sha256(
                f"control.nl_pre_admission.v1\0control.runs.nl\0{principal.tenant_id}\0{principal.cell_id}\0{principal.subject}\0{idempotency_digest}".encode()
            ).hexdigest()[:32]
            try:
                attempt_record, attempt_created = self._control_store.start_pre_admission_attempt(
                    attempt_id=pre_admission_attempt_id,
                    request_id=request_id,
                    run_id=run_id,
                    candidate_job_id=job_id,
                    effective_execution_profile=policy.effective_profile,
                    intent_binding=intent_binding,
                    producer_run_binding=(
                        producer_run_binding.model_dump(mode="json")
                        if producer_run_binding is not None
                        else None
                    ),
                    idempotency_key_sha256=idempotency_digest,
                )
            except ControlPreAdmissionIdempotencyConflictError as exc:
                if on_pre_admission_attempt is not None:
                    on_pre_admission_attempt(exc.attempt_id)
                raise conflict(
                    (
                        "Idempotency-Key is already bound to a different natural-language "
                        "launch intent."
                    ),
                    code="control_pre_admission_idempotency_conflict",
                    extensions={"pre_admission_attempt_id": exc.attempt_id},
                ) from exc
            pre_admission_attempt_id = attempt_record.attempt_id
            if on_pre_admission_attempt is not None:
                on_pre_admission_attempt(pre_admission_attempt_id)
            if not attempt_created:
                if attempt_record.status == "admitted" and attempt_record.job_id is not None:
                    return RunLaunchResponse(
                        meta=_build_api_meta(request_id),
                        status="accepted",
                        run_id=attempt_record.run_id,
                        job_id=attempt_record.job_id,
                        effective_execution_profile=_typed_execution_profile(
                            attempt_record.effective_execution_profile
                        ),
                        message=(
                            "This idempotent launch was already admitted; "
                            "no duplicate job was created."
                        ),
                    )
                if attempt_record.status == "refused" and attempt_record.job_id is not None:
                    return RunLaunchResponse(
                        meta=_build_api_meta(request_id),
                        status="rejected",
                        run_id=attempt_record.run_id,
                        job_id=attempt_record.job_id,
                        effective_execution_profile=_typed_execution_profile(
                            attempt_record.effective_execution_profile
                        ),
                        message=(
                            "This idempotent launch was already refused; "
                            "no duplicate job was created."
                        ),
                    )
                raise conflict(
                    (
                        "This idempotent launch already has an unresolved pre-admission "
                        "attempt; inspect its history before retrying."
                    ),
                    code="control_pre_admission_attempt_unresolved",
                    extensions={
                        "pre_admission_attempt_id": attempt_record.attempt_id,
                        "pre_admission_attempt_status": attempt_record.status,
                    },
                )
            if provider_preflight_required and (
                producer_settlement_store is None or producer_run_binding is None
            ):
                self._control_store.observe_pre_admission_attempt(
                    attempt_id=pre_admission_attempt_id,
                    event_type="refused",
                    failure_code="producer_run_binding_not_established",
                    producer_event_observation="no_call",
                    producer_no_call_reason="producer_run_binding_not_established",
                )
                raise unprocessable_entity(
                    (
                        "Natural-language launch was refused because its durable producer "
                        "binding is unavailable."
                    ),
                    code="producer_run_binding_not_established",
                )
            if provider_preflight_required:
                try:
                    preflight_report = await run_provider_preflight(
                        models=requested_models,
                        producer_settlement_store=producer_settlement_store,
                        producer_run_binding=producer_run_binding,
                        pre_admission_attempt_id=pre_admission_attempt_id,
                        producer_budget_key=f"nl-run:{run_id}",
                        require_producer_settlement=True,
                    )
                    if type(preflight_report) is not ProviderPreflightReport:
                        raise RuntimeError(
                            "control_pre_admission_provider_preflight_report_invalid"
                        )
                    producer_event_ids, producer_event_observation = (
                        _pre_admission_producer_event_refs(
                            producer_settlement_store, producer_run_binding
                        )
                    )
                    provider_preflight_payload = preflight_report.model_dump(mode="json")
                    completion_observation = preflight_report.producer_completion_observation
                    if completion_observation == "not_started":
                        if preflight_report.status not in {"failed", "skipped"}:
                            raise RuntimeError(
                                "control_pre_admission_provider_preflight_no_call_status_invalid"
                            )
                        if producer_event_observation == "complete" or producer_event_ids:
                            raise RuntimeError(
                                "control_pre_admission_provider_preflight_no_call_has_producer_events"
                            )
                        pre_admission_preflight_no_call = True
                    elif (
                        completion_observation == "complete"
                        and preflight_report.status != "unknown"
                        and producer_event_observation == "complete"
                        and producer_event_ids
                    ):
                        self._control_store.observe_pre_admission_attempt(
                            attempt_id=pre_admission_attempt_id,
                            event_type="settled",
                            producer_event_ids=producer_event_ids,
                            producer_event_observation="complete",
                        )
                    else:
                        self._control_store.observe_pre_admission_attempt(
                            attempt_id=pre_admission_attempt_id,
                            event_type="failed",
                            producer_event_ids=producer_event_ids,
                            producer_event_observation="unavailable",
                            failure_code="provider_preflight_settlement_unavailable",
                        )
                        raise conflict(
                            (
                                "Provider preflight completion or producer settlement is "
                                "unresolved; "
                                "inspect the attempt and reconcile its history before retrying."
                            ),
                            code="control_pre_admission_attempt_unresolved",
                            extensions={
                                "pre_admission_attempt_id": pre_admission_attempt_id,
                                "pre_admission_attempt_status": "failed",
                            },
                        )
                except BaseException as exc:
                    current_attempt = self._control_store.get_pre_admission_attempt(
                        pre_admission_attempt_id
                    )
                    if current_attempt is not None and current_attempt.status in {
                        "started",
                        "settled",
                    }:
                        event_refs, event_observation = _pre_admission_producer_event_refs(
                            producer_settlement_store, producer_run_binding
                        )
                        terminal_status = (
                            "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed"
                        )
                        try:
                            if (
                                current_attempt.status == "started"
                                and event_refs
                                and event_observation == "complete"
                            ):
                                current_attempt = self._control_store.observe_pre_admission_attempt(
                                    attempt_id=pre_admission_attempt_id,
                                    event_type="settled",
                                    producer_event_ids=event_refs,
                                    producer_event_observation=event_observation,
                                )
                            self._control_store.observe_pre_admission_attempt(
                                attempt_id=pre_admission_attempt_id,
                                event_type=terminal_status,
                                producer_event_ids=event_refs,
                                producer_event_observation=event_observation,
                                failure_code=(
                                    "provider_preflight_cancelled"
                                    if terminal_status == "cancelled"
                                    else "provider_preflight_exception"
                                ),
                            )
                        except BaseException:
                            logger.exception("Pre-admission attempt terminal observation failed")
                    raise
                if preflight_report.status != "ok":
                    preflight_ref = self._put_json_artifact(
                        provider_preflight_payload,
                        kind="runtime.provider_preflight_report",
                        schema_name="polisyos.runtime.ProviderPreflightReport",
                    )
                    execution_scope = preflight_execution_scope
                    policy = self._policy_with_execution_scope(policy, execution_scope)
                    submitted_by = execution_scope.actor_subject or "anonymous"
                    capability_manifest_ref = self._persist_capability_manifest(
                        policy=policy,
                        job_id=job_id,
                        run_id=run_id,
                        pipeline_id=None,
                        payload_ref=None,
                    )
                    failure = dict(preflight_report.failure or {})
                    failure.setdefault("code", "llm_provider_preflight_failed")
                    failure.setdefault("layer", "llm_gateway")
                    failure.setdefault("phase", "provider_preflight")
                    failure.setdefault("message", "LLM provider preflight failed.")
                    failure.setdefault("retryable", bool(preflight_report.retryable))
                    failure.setdefault("run_id", run_id)
                    failure.setdefault("job_id", job_id)
                    artifact_refs = failure.get("artifact_refs")
                    if not isinstance(artifact_refs, dict):
                        artifact_refs = {}
                    artifact_refs["provider_preflight_ref"] = preflight_ref
                    failure["artifact_refs"] = artifact_refs
                    self._control_store.create_job(
                        job_id=job_id,
                        kind="natural_language_run",
                        run_id=run_id,
                        pipeline_id=None,
                        requested_execution_profile=policy.requested_profile,
                        effective_execution_profile=_typed_execution_profile(
                            policy.effective_profile
                        ),
                        policy_flags=policy.policy_flags.model_dump(mode="json"),
                        capability_manifest_ref=capability_manifest_ref,
                        payload_ref=None,
                        submitted_by=submitted_by,
                        creation_event_payload=self._job_created_event_payload(
                            job_id=job_id,
                            job_kind="natural_language_run",
                            run_id=run_id,
                            pipeline_id=None,
                            payload_ref=None,
                            submitted_by=submitted_by,
                            requested_execution_profile=policy.requested_profile,
                            effective_execution_profile=_typed_execution_profile(
                                policy.effective_profile
                            ),
                            policy_flags=policy.policy_flags.model_dump(mode="json"),
                            capability_manifest_ref=capability_manifest_ref,
                            execution_scope=execution_scope,
                        ),
                        initial_state="failed",
                        initial_error_message=str(
                            failure.get("message") or "LLM provider preflight failed."
                        ),
                        initial_progress={
                            "state": "failed",
                            "phase": "provider_preflight",
                            "run_id": run_id,
                            "provider_preflight_ref": preflight_ref,
                            "provider_preflight": provider_preflight_payload,
                            "failure": failure,
                        },
                        pre_admission_attempt_id=pre_admission_attempt_id,
                        pre_admission_outcome="refused",
                        pre_admission_producer_event_observation=(
                            "no_call" if pre_admission_preflight_no_call else None
                        ),
                        pre_admission_no_call_reason=(
                            "provider_preflight_not_started"
                            if pre_admission_preflight_no_call
                            else None
                        ),
                        pre_admission_failure_code=(
                            "provider_preflight_not_started"
                            if pre_admission_preflight_no_call
                            else None
                        ),
                    )
                    return RunLaunchResponse(
                        meta=_build_api_meta(request_id),
                        status="rejected",
                        run_id=run_id,
                        job_id=job_id,
                        effective_execution_profile=_typed_execution_profile(
                            policy.effective_profile
                        ),
                        message=(
                            f"Natural-language run {run_id} was rejected by LLM provider "
                            "preflight. Inspect the control job failure envelope."
                        ),
                    )
        nl_payload = {
            "run_id": run_id,
            "request": request.request,
            "joint_interaction_candidate_intent": request.joint_interaction_candidate_intent,
            "context": dict(request.context),
            "domain_hint": request.domain_hint,
            "data_source": request.data_source.model_dump(mode="json")
            if request.data_source
            else None,
            **(
                {"target_world_scope_profile_id": request.target_world_scope_profile_id}
                if request.target_world_scope_profile_id is not None
                else {}
            ),
            "max_iterations": request.max_iterations,
            "llm_models": requested_models,
            "max_parallel_models": request.max_parallel_models,
            "run_budget_usd": request.run_budget_usd,
            **(
                {"run_budget_scope": request.run_budget_scope}
                if "run_budget_scope" in request.model_fields_set
                else {}
            ),
            **(
                {"candidate_acquisition_intent": request.candidate_acquisition_intent}
                if "candidate_acquisition_intent" in request.model_fields_set
                else {}
            ),
            **(
                {"memory_use_intent": request.memory_use_intent}
                if request.memory_use_intent is not None
                else {}
            ),
            "per_model_budget_usd": request.per_model_budget_usd,
            "checkpoint_policy": request.checkpoint_policy,
            "execution_plan_ref": request.execution_plan_ref,
            "execution_plan": request.execution_plan,
            "stop_criteria": request.stop_criteria,
            "governance_constraints": request.governance_constraints,
            "expected_outputs": request.expected_outputs,
            "provider_preflight": provider_preflight_payload,
        }
        if request.temporal_scope is not None:
            nl_payload["temporal_scope"] = request.model_dump(mode="json")["temporal_scope"]
        if request.value_data_profile_ref is not None:
            for field_name in (
                "value_data_profile_ref",
                "value_data_unit_id",
                "model_spec_ref",
                "policy_spec_ref",
                "calibration_rule_ref",
            ):
                selected = getattr(request, field_name)
                nl_payload[field_name] = (
                    selected.model_dump(mode="json")
                    if isinstance(selected, ArtifactRef)
                    else selected
                )
        nl_payload[_NL_REQUEST_SNAPSHOT_KEY] = request_snapshot
        if authorization_receipt is not None:
            nl_payload[_NL_AUTHORIZATION_RECEIPT_KEY] = authorization_receipt
        try:
            queued_job = self._enqueue_job(
                job_id=job_id,
                job_kind="natural_language_run",
                run_id=run_id,
                pipeline_id=None,
                payload=nl_payload,
                policy=policy,
                request_id=request_id,
                pre_admission_attempt_id=pre_admission_attempt_id,
            )
        except BaseException as exc:
            current_attempt = (
                self._control_store.get_pre_admission_attempt(pre_admission_attempt_id)
                if pre_admission_attempt_id is not None
                else None
            )
            if current_attempt is not None and current_attempt.status in {
                "started",
                "settled",
            }:
                refs: tuple[str, ...] = ()
                observation: Literal["not_applicable", "complete", "unavailable"] = "unavailable"
                if current_attempt.producer_run_binding is not None:
                    from polisyos.scientist.orchestration.engine import (
                        BudgetLedgerProducerRunBinding,
                    )

                    try:
                        bound = BudgetLedgerProducerRunBinding.model_validate(
                            current_attempt.producer_run_binding
                        )
                    except TypeError, ValueError:
                        observation = "unavailable"
                    else:
                        refs, observation = _pre_admission_producer_event_refs(
                            self._llm_producer_settlement_store, bound
                        )
                existing_job = self._control_store.get_job(job_id)
                linked = existing_job is not None and (
                    existing_job.state != "failed"
                    or existing_job.progress.get("phase") != "job_admission"
                )
                try:
                    self._control_store.observe_pre_admission_attempt(
                        attempt_id=current_attempt.attempt_id,
                        event_type=(
                            "admitted"
                            if linked
                            else "cancelled"
                            if isinstance(exc, asyncio.CancelledError)
                            else "failed"
                        ),
                        producer_event_ids=refs,
                        producer_event_observation=observation,
                        failure_code=(
                            None
                            if linked
                            else "provider_preflight_cancelled"
                            if isinstance(exc, asyncio.CancelledError)
                            else "launch_admission_exception"
                        ),
                        job_id=existing_job.job_id if linked and existing_job is not None else None,
                    )
                except BaseException:
                    logger.exception("Pre-admission attempt admission observation failed")
            raise
        if queued_job.state == "failed":
            return RunLaunchResponse(
                meta=_build_api_meta(request_id),
                status="rejected",
                run_id=run_id,
                job_id=job_id,
                effective_execution_profile=_typed_execution_profile(policy.effective_profile),
                message=(
                    "Natural-language run was refused because its execution intent "
                    "or route authorization could not be established."
                ),
            )

        models_label = ", ".join(requested_models)
        if len(requested_models) > 1:
            mode_label = (
                f"{len(requested_models)} model variants "
                f"(parallel={max(1, min(request.max_parallel_models, len(requested_models)))})"
            )
        elif requested_models:
            mode_label = "single model"
        else:  # pragma: no cover - guarded by llm_model_unconfigured above.
            raise AssertionError("llm_model_unconfigured")

        return RunLaunchResponse(
            meta=_build_api_meta(request_id),
            status="accepted",
            run_id=run_id,
            job_id=job_id,
            effective_execution_profile=_typed_execution_profile(policy.effective_profile),
            message=(
                f"Natural-language run {run_id} accepted. "
                f"Agent circuit was queued in {mode_label}: {models_label}."
            ),
        )

    # ---- Data ingestion ---------------------------------------------------

    def run_data_ingestion(
        self,
        request: IngestRequest,
        *,
        request_id: str | None = None,
    ) -> IngestResponse:
        """Execute connector ingestion and return refs/status for produced artifacts."""
        from polisyos.core.artifacts import ArtifactOwnershipError, legacy_default_artifact_id
        from polisyos.fabric.ingestion import (
            ConnectorManifestSpec,
            DatasetFetchSpec,
            IngestionDependencies,
        )
        from polisyos.fabric.ingestion.ingestion_providers import (
            IngestionStoreBindingError,
        )
        from polisyos.fabric.storage.tenant_cas import TenantSidecarScope
        from polisyos.runtime.http.errors import forbidden

        datasets = [
            DatasetFetchSpec(
                connector_id=ds.connector_id,
                dataset_id=ds.dataset_id,
                filters=ds.filters,
                date_start=ds.date_start,
                date_end=ds.date_end,
            )
            for ds in request.datasets
        ]
        if request.fetch_plans:
            datasets.extend(
                DatasetFetchSpec(
                    connector_id=plan.connector_id,
                    dataset_id=plan.dataset_id,
                    filters=plan.filters,
                    date_start=plan.date_start,
                    date_end=plan.date_end,
                )
                for plan in request.fetch_plans
            )

        manifest = ConnectorManifestSpec(
            datasets=datasets,
            cache_policy=request.cache_policy if request.cache_policy != "default" else None,
        )

        # Resolve connection profile → ConnectionConfig
        connection_config = None
        connection_profile_id = request.connection_profile
        if not connection_profile_id:
            profile_ids = {plan.profile_id for plan in request.fetch_plans if plan.profile_id}
            if len(profile_ids) == 1:
                connection_profile_id = next(iter(profile_ids))
            elif len(profile_ids) > 1:
                logger.warning(
                    "Multiple profile_ids in fetch_plans; using connector defaults. "
                    "Provide connection_profile for deterministic credentials."
                )

        if connection_profile_id:
            from polisyos.fabric.connectors.profiles.resolver import (
                resolve_connection_config,
            )

            profile_reg = self._registry_providers.source_profiles
            profile = profile_reg.get(connection_profile_id)
            if profile:
                connection_config = resolve_connection_config(profile)

        def _served_ingestion_store(root: Path) -> RootedArtifactStore:
            requested_root = Path(root).resolve()
            service_root = Path(self._cas_root).resolve()
            store_root = getattr(self._artifact_store, "root", None)
            if (
                requested_root != service_root
                or not isinstance(store_root, (str, Path))
                or Path(store_root).resolve() != service_root
            ):
                raise IngestionStoreBindingError("served_ingestion_store_root_mismatch")
            return cast("RootedArtifactStore", self._artifact_store)

        def _legacy_default_ref(ref: ArtifactRef | None, legacy_value: str | None) -> str | None:
            if ref is None:
                return legacy_value
            return (
                legacy_value
                if legacy_default_artifact_id(self._artifact_store, ref) is not None
                else None
            )

        sidecar_scope = TenantSidecarScope.from_current_context(self._cas_root)
        ingestion_dependencies = IngestionDependencies(
            registry=cast("Any", self._registry_providers.connectors),
            tracer=self._tracer,
            metrics=self._metrics,
            store_factory=_served_ingestion_store,
            source_progress_readers=self._registry_providers.source_progress_readers,
        )

        mode = request.execution_mode
        replay_selector = (
            request.replay_selected_ref
            if request.replay_selected_ref is not None
            else request.replay_ref
        )
        if replay_selector is not None:
            mode = "replay"
        elif request.record_mode:
            mode = "record"
        record_ref: str | None = None
        try:
            # Record/replay takes priority over execution mode dispatch
            if replay_selector is not None:
                from polisyos.fabric.data_plane.modes import run_replay_mode

                result = run_replay_mode(
                    connector_manifest=manifest,
                    source=request.source,
                    license_name=request.license_name,
                    cas_root=self._cas_root,
                    replay_ref=replay_selector,
                    connection_config=connection_config,
                    produce_snapshot=request.produce_data_snapshot,
                    ingestion_dependencies=ingestion_dependencies,
                    sidecar_scope=sidecar_scope,
                )
            elif request.record_mode:
                from polisyos.fabric.data_plane.modes import run_record_mode

                result, record_ref = run_record_mode(
                    connector_manifest=manifest,
                    source=request.source,
                    license_name=request.license_name,
                    cas_root=self._cas_root,
                    connection_config=connection_config,
                    produce_snapshot=request.produce_data_snapshot,
                    ingestion_dependencies=ingestion_dependencies,
                    sidecar_scope=sidecar_scope,
                )
            elif mode == "streaming_windowed":
                from polisyos.fabric.data_plane.modes import run_streaming_windowed

                result = run_streaming_windowed(
                    connector_manifest=manifest,
                    source=request.source,
                    license_name=request.license_name,
                    cas_root=self._cas_root,
                    connection_config=connection_config,
                    produce_snapshot=request.produce_data_snapshot,
                    ingestion_dependencies=ingestion_dependencies,
                    sidecar_scope=sidecar_scope,
                )
            elif mode == "batch_incremental":
                from polisyos.fabric.data_plane.modes import run_batch_incremental

                result = run_batch_incremental(
                    connector_manifest=manifest,
                    source=request.source,
                    license_name=request.license_name,
                    cas_root=self._cas_root,
                    connection_config=connection_config,
                    produce_snapshot=request.produce_data_snapshot,
                    ingestion_dependencies=ingestion_dependencies,
                    sidecar_scope=sidecar_scope,
                )
            else:
                from polisyos.fabric.data_plane.orchestrator import (
                    run_orchestrated_ingestion,
                )

                result = run_orchestrated_ingestion(
                    connector_manifest=manifest,
                    source=request.source,
                    license_name=request.license_name,
                    cas_root=self._cas_root,
                    connection_config=connection_config,
                    produce_snapshot=request.produce_data_snapshot,
                    ingestion_dependencies=ingestion_dependencies,
                    sidecar_scope=sidecar_scope,
                )

            from polisyos.fabric.data_plane import ingestion_is_complete

            # Post-ingestion: produce input bindings if requested
            input_bindings_ref: str | None = None
            if (
                ingestion_is_complete(result)
                and request.produce_input_bindings
                and request.binding_profile_id
            ):
                input_bindings_ref = self._produce_input_bindings(
                    binding_profile_id=request.binding_profile_id,
                    data_snapshot_ref=(
                        str(result.data_snapshot_ref.artifact_id.hex)
                        if result.data_snapshot_ref
                        else None
                    ),
                )

            return IngestResponse(
                meta=_build_api_meta(request_id),
                status=result.status,
                evidence_bundle_ref=(
                    _legacy_default_ref(
                        result.evidence_bundle_ref,
                        str(result.evidence_bundle_ref.artifact_id.hex),
                    )
                    if result.evidence_bundle_ref
                    else None
                ),
                data_snapshot_ref=(
                    _legacy_default_ref(
                        result.data_snapshot_ref,
                        str(result.data_snapshot_ref.artifact_id.hex),
                    )
                    if ingestion_is_complete(result) and result.data_snapshot_ref
                    else None
                ),
                evidence_bundle_selected_ref=(
                    result.evidence_bundle_ref
                    if result.evidence_bundle_ref is not None
                    and result.evidence_bundle_ref.manifest_profile_sha256 is not None
                    else None
                ),
                data_snapshot_selected_ref=(
                    result.data_snapshot_ref
                    if ingestion_is_complete(result)
                    and result.data_snapshot_ref is not None
                    and result.data_snapshot_ref.manifest_profile_sha256 is not None
                    else None
                ),
                datasets_fetched=result.datasets_fetched,
                message=(
                    f"Successfully ingested {result.datasets_fetched} dataset(s)."
                    if ingestion_is_complete(result)
                    else f"Ingestion {result.status}: {result.datasets_fetched} source(s) retained."
                ),
                warnings=result.warnings,
                cursor_ref=result.cursor_ref,
                mode_effective=result.mode_effective or mode,
                record_ref=_legacy_default_ref(result.record_session_selected_ref, record_ref),
                record_session_selected_ref=result.record_session_selected_ref,
                input_bindings_ref=input_bindings_ref,
            )
        except ArtifactOwnershipError as exc:
            raise forbidden(
                "Ingestion artifact is not accessible in the current tenant scope",
                code="ingestion_artifact_ownership_denied",
            ) from exc
        except (LookupError, OSError, RuntimeError, TypeError, ValueError) as exc:
            logger.exception("Data ingestion failed: %s", exc)
            return IngestResponse(
                meta=_build_api_meta(request_id),
                status="failed",
                datasets_fetched=0,
                message=f"Ingestion failed: {exc}",
                mode_effective=mode,
            )

    def data_resolve(
        self,
        request: DataResolveRequest,
        *,
        request_id: str | None = None,
    ) -> DataResolveResponse:
        """Resolve `DataNeed[]` into concrete fetch plans via the retrieval service."""
        from polisyos.data_forge.read_api.catalog import (
            CatalogSelectionError,
            validate_catalog_run_profile,
        )

        configured_profile = self._catalog_run_profile
        requested_profile = request.catalog_run_profile
        try:
            if requested_profile is not None:
                if not isinstance(requested_profile, str):
                    raise CatalogSelectionError("unsupported_run_profile", repr(requested_profile))
                requested_profile = validate_catalog_run_profile(requested_profile)
            if configured_profile is not None:
                configured_profile = validate_catalog_run_profile(configured_profile)
        except CatalogSelectionError as exc:
            raise unprocessable_entity(exc.detail, code=exc.code) from exc
        if (
            configured_profile is not None
            and requested_profile is not None
            and configured_profile != requested_profile
        ):
            raise unprocessable_entity(
                "The requested catalog run profile conflicts with the runtime selection.",
                code="catalog_run_profile_conflict",
            )
        selected_profile = configured_profile or requested_profile
        try:
            result = self._retrieval.resolve(request, run_profile=selected_profile)
        except CatalogSelectionError as exc:
            raise unprocessable_entity(exc.detail, code=exc.code) from exc
        return DataResolveResponse(
            meta=_build_api_meta(request_id),
            mode=_coerce_retrieval_mode(result.mode),
            fetch_plans=result.fetch_plans,
            candidates=result.candidates,
            warnings=result.warnings,
        )

    def data_discover(
        self,
        request: DataDiscoverRequest,
        *,
        request_id: str | None = None,
    ) -> DataDiscoverResponse:
        """Run bounded discovery over connector metadata and return ranked candidates."""
        result = self._retrieval.discover(
            data_needs=request.data_needs,
            max_sources_per_query=request.max_sources_per_query,
            max_discovery_calls_per_source=request.max_discovery_calls_per_source,
            max_candidates_total=request.max_candidates_total,
            time_budget_ms=request.time_budget_ms,
            cost_budget_usd=request.cost_budget_usd,
        )
        return DataDiscoverResponse(
            meta=_build_api_meta(request_id),
            candidates=result.candidates,
            docs_fetched_total=result.docs_fetched_total,
            index_stats=self._retrieval.get_index_stats(),
            warnings=result.warnings,
        )

    def data_preview(
        self,
        request: DataPreviewRequest,
        *,
        request_id: str | None = None,
    ) -> DataPreviewResponse:
        """Preview one fetch plan through quality/retrieval fallback semantics."""
        result = self._retrieval.preview(
            request.fetch_plan,
            allow_fallback=request.allow_fallback,
        )
        return DataPreviewResponse(
            meta=_build_api_meta(request_id),
            preview=result.preview,
        )

    def search_data_catalog(
        self,
        *,
        metric_query: str,
        geography: str | None = None,
        limit: int = 25,
        request_id: str | None = None,
    ) -> CapabilityDiscoveryResponse:
        """Delegate the legacy dataset address to canonical capability discovery."""
        budget: dict[str, object] = {"top_k": limit}
        if geography is not None:
            budget["geography"] = geography
        return self.search_capabilities(
            CapabilityDiscoveryRequest(
                search=SearchRequest(
                    request_id=request_id or f"catalog:{uuid.uuid4().hex}",
                    query_text=metric_query,
                    construct_refs=(metric_query,),
                    intent="capability_discovery",
                    required_layers=("L1",),
                    authority_purpose="review_capability_candidates",
                    allowed_modes=("exact", "alias", "lexical", "semantic"),
                    budget=budget,
                    rule_version="policyos.runtime.http.capability_discovery.v1",
                ),
                resource_kinds=("dataset",),
                audience="REVIEWER",
            ),
            request_id=request_id,
        )

    def search_capabilities(
        self,
        request: CapabilityDiscoveryRequest,
        *,
        request_id: str | None = None,
    ) -> CapabilityDiscoveryResponse:
        """Search through the sole injected owner and persist the exact response packet."""
        service = self._capability_discovery_service
        if service is None:
            raise RuntimeError("capability discovery service is not bound")
        response = service.search(request, meta=_build_api_meta(request_id))
        self._put_json_artifact(
            response.model_dump(mode="json"),
            kind="runtime.capability_discovery_response",
            schema_name="polisyos.core.contracts.CapabilityDiscoveryResponse",
        )
        return response

    def get_data_index_stats(self, *, request_id: str | None = None) -> IndexStatsResponse:
        """Return retrieval index statistics for `/control/data/index/stats`."""
        return IndexStatsResponse(
            meta=_build_api_meta(request_id),
            stats=self._retrieval.get_index_stats(),
        )

    def list_promotion_candidates(
        self,
        *,
        request_id: str | None = None,
    ) -> PromotionCandidatesResponse:
        """Return current PromotionLane candidates from the retrieval service."""
        return PromotionCandidatesResponse(
            meta=_build_api_meta(request_id),
            candidates=self._retrieval.list_promotion_candidates(),
        )

    def approve_promotion_candidate(
        self,
        promotion_id: str,
        request: PromotionDecisionRequest,
        *,
        request_id: str | None = None,
    ) -> PromotionDecisionResponse:
        """Approve one promotion candidate and report whether source bindings changed."""
        updated = self._retrieval.approve_promotion(promotion_id, reason=request.reason)
        status = "approved" if updated else "rejected"
        return PromotionDecisionResponse(
            meta=_build_api_meta(request_id),
            promotion_id=promotion_id,
            status=status,
            message=(
                "Promotion candidate approved and source bindings updated."
                if updated
                else "Promotion candidate not found."
            ),
            binding_updated=updated,
        )

    def reject_promotion_candidate(
        self,
        promotion_id: str,
        request: PromotionDecisionRequest,
        *,
        request_id: str | None = None,
    ) -> PromotionDecisionResponse:
        """Reject one promotion candidate and preserve an audit-friendly response shape."""
        updated = self._retrieval.reject_promotion(promotion_id, reason=request.reason)
        return PromotionDecisionResponse(
            meta=_build_api_meta(request_id),
            promotion_id=promotion_id,
            status="rejected",
            message=(
                "Promotion candidate rejected." if updated else "Promotion candidate not found."
            ),
            binding_updated=False,
        )

    def _produce_input_bindings(
        self,
        *,
        binding_profile_id: str,
        data_snapshot_ref: str | None,
    ) -> str | None:
        """Resolve binding profile and persist rules as a CAS artifact."""
        from polisyos.fabric.connectors.bindings.resolver import (
            persist_binding_rules_artifact,
        )

        registry = self._registry_providers.binding_profiles
        profile = registry.get(binding_profile_id)
        if profile is None:
            logger.warning("Binding profile '%s' not found", binding_profile_id)
            return None

        store = self._artifact_store
        ref = persist_binding_rules_artifact(
            store,
            profile,
            data_snapshot_ref=data_snapshot_ref,
        )
        return str(ref.artifact_id.hex)

    # ---- Connectors listing -----------------------------------------------

    def list_connectors(self, *, request_id: str | None = None) -> ConnectorsListResponse:
        """List discovered Fabric connectors and available source profiles per family."""
        registry = self._registry_providers.connectors
        profile_reg = self._registry_providers.source_profiles
        infos: list[ConnectorInfo] = []

        for entry in registry.query_entries():
            meta = entry.metadata
            family_profiles = profile_reg.list_by_family(meta.namespace)
            infos.append(
                ConnectorInfo(
                    connector_id=meta.fully_qualified_id,
                    namespace=meta.namespace,
                    version=meta.version,
                    known_datasets=sorted(entry.known_datasets),
                    loaded=entry.loaded,
                    last_health_check=entry.last_health_check,
                    available_profiles=[p.profile_id for p in family_profiles],
                )
            )

        return ConnectorsListResponse(
            meta=_build_api_meta(request_id),
            connectors=infos,
        )

    # ---- Source profiles --------------------------------------------------

    def list_source_profiles(self, *, request_id: str | None = None) -> SourceProfilesListResponse:
        """List source profiles and mark whether each connector family is currently available."""
        profile_reg = self._registry_providers.source_profiles
        connector_reg = self._registry_providers.connectors

        # Determine which connector families are registered
        registered_families: set[str] = set()
        for entry in connector_reg.query_entries():
            registered_families.add(entry.metadata.namespace)

        profiles = profile_reg.list_all()
        infos = [
            SourceProfileInfo(
                profile_id=p.profile_id,
                display_name=p.display_name,
                description=p.description,
                connector_family=p.connector_family,
                base_url=p.base_url,
                auth_policy=p.auth_policy,
                tags=p.tags,
                source_organization=p.source_organization,
                estimated_datasets=p.estimated_datasets,
                connector_available=(p.connector_family in registered_families),
            )
            for p in profiles
        ]

        return SourceProfilesListResponse(
            meta=_build_api_meta(request_id),
            profiles=infos,
        )

    # ---- LLM model profiles -----------------------------------------------

    def list_model_profiles(self, *, request_id: str | None = None) -> ModelProfilesListResponse:
        """List registered LLM model profiles and pricing/capability metadata."""
        profile_reg = self._registry_providers.model_profiles
        profiles = profile_reg.list_all()
        infos = [
            ModelProfileInfo(
                profile_id=p.profile_id,
                display_name=p.display_name,
                description=p.description,
                provider=p.provider,
                model_id=p.model_id,
                base_url=p.base_url,
                tags=p.tags,
                capabilities=p.capabilities,
                input_cost_per_mtoken_usd=p.input_cost_per_mtoken_usd,
                output_cost_per_mtoken_usd=p.output_cost_per_mtoken_usd,
                enabled=p.enabled,
            )
            for p in profiles
        ]
        return ModelProfilesListResponse(
            meta=_build_api_meta(request_id),
            profiles=infos,
        )

    # ---- Binding profiles -------------------------------------------------

    def list_binding_profiles(
        self, *, request_id: str | None = None
    ) -> BindingProfilesListResponse:
        """List input-binding profiles exposed to control-plane ingestion requests."""
        registry = self._registry_providers.binding_profiles
        profiles = registry.list_all()
        infos = [
            BindingProfileInfo(
                profile_id=p.profile_id,
                display_name=p.display_name,
                description=p.description,
                schema_family=p.schema_family,
                strategy=p.strategy,
                rule_count=len(p.rules),
                expected_columns=p.expected_columns,
                tags=p.tags,
            )
            for p in profiles
        ]
        return BindingProfilesListResponse(
            meta=_build_api_meta(request_id),
            profiles=infos,
        )

    # ---- Cache status -----------------------------------------------------

    def get_cache_status(self, *, request_id: str | None = None) -> CacheStatusResponse:
        """Return a cache status placeholder until ConnectorCacheStore-backed stats are wired."""
        # CacheStore uses SQLite; for now return a basic response
        # Production version should query ConnectorCacheStore
        return CacheStatusResponse(
            meta=_build_api_meta(request_id),
            total_entries=0,
            total_size_bytes=0,
            entries=[],
        )


__all__ = ["ControlPlaneService"]
