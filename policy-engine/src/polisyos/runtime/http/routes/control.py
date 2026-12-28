"""Control-plane routes — write operations for launching runs and ingesting data."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from typing import TYPE_CHECKING, Any, cast

from polisyos.core.artifacts import ArtifactOwnershipError
from polisyos.core.artifacts.ids import ArtifactID
from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.core.contracts import (
    CapabilityDiscoveryRequest,
    CapabilityDiscoveryResponse,
    ControlPreAdmissionAttemptResponse,
    DataSnapshotRef,
)
from polisyos.core.contracts.control import (
    BindingProfilesListResponse,
    CacheStatusResponse,
    CapabilityManifestResponse,
    CausalFrontierSAERequest,
    CausalFrontierSAEResponse,
    ConnectorsListResponse,
    ControlJobCancellationRequest,
    ControlJobPauseRequest,
    ControlJobResponse,
    ControlJobResumeRequest,
    ControlOutboxEventsResponse,
    ControlWorkersResponse,
    DataDiscoverRequest,
    DataDiscoverResponse,
    DataPreviewRequest,
    DataPreviewResponse,
    DataResolveRequest,
    DataResolveResponse,
    DecisionValidityEventRequest,
    DecisionValidityEventResponse,
    DecisionValiditySummaryResponse,
    EpochValidityBatchRequest,
    EpochValidityBatchResponse,
    IndexStatsResponse,
    IngestRequest,
    IngestResponse,
    LexGraphStatsResponse,
    LexPipelineStatusResponse,
    LexSearchRequest,
    LexTriggerRequest,
    LexTriggerResponse,
    ModelProfilesListResponse,
    NaturalLanguageRunRequest,
    PromotionCandidatesResponse,
    PromotionDecisionRequest,
    PromotionDecisionResponse,
    RunLaunchResponse,
    SourceProfilesListResponse,
    WorkflowRunRequest,
)
from polisyos.core.contracts.runtime import FeedbackActionResponse, ReissueRunRequest
from polisyos.runtime.http.authorization import (
    CANONICAL_ROLE_AUTHORIZATION_SOURCE,
    BoundActionPermissionVerification,
    ResourceBindingSource,
    ResourceBindingSpec,
    require_action_permission,
)
from polisyos.runtime.http.cancellation_admission import cancellation_request_scope
from polisyos.runtime.http.container import resolve_control_service
from polisyos.runtime.http.dependencies import (
    RuntimeAccessScope as AccessScope,
)
from polisyos.runtime.http.dependencies import (
    RuntimeApiContext,
    build_meta,
    enforce_artifact_tenant_access,
    enforce_run_tenant_access,
    ensure_request_id,
    get_runtime_api_context,
    record_data_access_audit,
    require_access_scope,
    set_authz_resource,
)
from polisyos.runtime.http.errors import (
    bad_request,
    conflict,
    forbidden,
    not_found,
    service_unavailable,
    unprocessable_entity,
)
from polisyos.runtime.http.execution_policy import RuntimePrincipal
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.resource_binding import allows_legacy_control_job_status_fixture
from polisyos.runtime.http.routes._export_replay import bind_export_replay_or_conflict
from polisyos.runtime.http.routes.private_sources import hold_source_recipient
from polisyos.runtime.http.security import PolicyOSRole, is_fixture_identity_claims
from polisyos.runtime.http.services.control.framing_proposals import (
    FramingProposalRequest,
    FramingProposals,
)
from polisyos.runtime.http.services.control.generation_cycle import (
    NormativeEvidenceSubmissionRequest,
    NormativeEvidenceSubmissionResponse,
)
from polisyos.runtime.http.services.control.lex_search_profile import LexSearchProfileResponse
from polisyos.runtime.http.services.control.lex_search_projection import LexSearchResponse
from polisyos.runtime.http.services.control_job_support_status import (
    ControlJobSupportStatusResponse,
)
from polisyos.runtime.http.services.control_plane_store import (
    ControlJobCancellationConflictError,
    ControlJobExecutionAdmissionError,
)
from polisyos.runtime.http.services.export_replay import EXPORT_REPLAY_RESPONSE_HEADERS
from polisyos.runtime.http.services.sae_spatial_service import SAESpatialService
from polisyos.runtime.http.step_up import StepUpClass, require_step_up
from polisyos.runtime.http.temporary_artifact_egress import mark_source_use_delivery
from polisyos.runtime.quality.design_problem import DesignProblemAuthorityError
from polisyos.runtime.quality.framing_case import (
    FramingAnswer,  # noqa: TC001 - FastAPI resolves this DTO.
)
from polisyos.runtime.quality.problem_framing import (
    FRAMING_REVISION_KIND,
    ProblemFramingReadback,
    ProblemFramingRepository,
    ProblemFramingSubmission,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from fastapi import APIRouter, Depends, Header, Query, Request, Response

    from polisyos.runtime.http.services.control import ControlPlaneService
else:
    try:  # pragma: no cover - optional runtime dependency
        from fastapi import APIRouter, Depends, Header, Query, Request, Response
    except ModuleNotFoundError:  # pragma: no cover
        APIRouter = cast("Any", None)
        Depends = cast("Any", None)
        Header = cast("Any", None)
        Query = cast("Any", None)
        Request = cast("Any", object)
        Response = cast("Any", object)


def _build_router() -> APIRouter:
    if APIRouter is None:  # pragma: no cover - runtime dependency guard
        raise RuntimeError("runtime HTTP routes require FastAPI to be installed")
    return APIRouter(prefix="/api/v1/control", tags=["control-plane"])


router = _build_router()
_LAUNCH_RUN_AUTHZ = require_action_permission(
    RuntimePermission.RUNS_LAUNCH,
    ResourceBindingSpec(
        source=ResourceBindingSource.TENANT_COLLECTION,
        resource_kind="runtime.run_collection",
    ),
)
_EVALUATE_RUN_FEEDBACK_AUTHZ = require_action_permission(
    RuntimePermission.RUNS_FEEDBACK_EVALUATE,
    ResourceBindingSpec(
        source=ResourceBindingSource.OWNED_EXISTING_PATH,
        resource_kind="runtime.run.feedback_evaluation",
        path_parameter="run_id",
        allow_empty_body=True,
    ),
)
_LAUNCH_NL_RUN_AUTHZ = require_action_permission(
    RuntimePermission.RUNS_LAUNCH,
    ResourceBindingSpec(
        source=ResourceBindingSource.TENANT_COLLECTION,
        resource_kind="runtime.run_collection.nl",
    ),
)
_SUBMIT_NL_FRAMING_AUTHZ = require_action_permission(
    RuntimePermission.RUNS_LAUNCH,
    ResourceBindingSpec(
        source=ResourceBindingSource.TENANT_COLLECTION,
        resource_kind="runtime.run_collection.nl_framing",
    ),
)
_READ_NL_FRAMING_AUTHZ = require_action_permission(
    RuntimePermission.RUNS_VIEW,
    ResourceBindingSpec(
        source=ResourceBindingSource.TENANT_COLLECTION,
        resource_kind="runtime.run_collection.nl_framing.read",
        allow_empty_body=True,
    ),
)
_READ_PRE_ADMISSION_ATTEMPT_AUTHZ = require_action_permission(
    RuntimePermission.RUNS_LAUNCH,
    ResourceBindingSpec(
        source=ResourceBindingSource.TENANT_COLLECTION,
        resource_kind="runtime.control_pre_admission_attempt.recovery",
        allow_empty_body=True,
    ),
)
_READ_CONTROL_CAPABILITIES_AUTHZ = require_action_permission(
    RuntimePermission.RUNS_LAUNCH,
    ResourceBindingSpec(
        source=ResourceBindingSource.TENANT_COLLECTION,
        resource_kind="runtime.control.capabilities",
        allow_empty_body=True,
    ),
)
_READ_LLM_PROFILES_AUTHZ = require_action_permission(
    RuntimePermission.RUNS_LAUNCH,
    ResourceBindingSpec(
        source=ResourceBindingSource.TENANT_COLLECTION,
        resource_kind="runtime.control.llm_profiles",
        allow_empty_body=True,
    ),
)
_REISSUE_RUN_AUTHZ = require_action_permission(
    RuntimePermission.RUNS_REISSUE,
    ResourceBindingSpec(
        source=ResourceBindingSource.OWNED_EXISTING_PATH,
        resource_kind="runtime.run.reissue",
        path_parameter="run_id",
        allow_empty_body=True,
    ),
)
_CANCEL_JOB_AUTHZ = require_action_permission(
    RuntimePermission.JOBS_CANCEL,
    ResourceBindingSpec(
        source=ResourceBindingSource.OWNED_EXISTING_PATH,
        resource_kind="runtime.control_job.cancel",
        path_parameter="job_id",
        allow_empty_body=False,
    ),
)
_READ_JOB_STATUS_AUTHZ = require_action_permission(
    RuntimePermission.RUNS_VIEW,
    ResourceBindingSpec(
        source=ResourceBindingSource.OWNED_EXISTING_PATH,
        resource_kind="runtime.control_job.status",
        path_parameter="job_id",
        allow_empty_body=True,
    ),
)
_SUPPORT_JOB_STATUS_AUTHZ = require_action_permission(
    RuntimePermission.CONTROL_SUPPORT_STATUS_VIEW,
    ResourceBindingSpec(
        source=ResourceBindingSource.TENANT_COLLECTION,
        resource_kind="runtime.control_job.support_status",
        allow_empty_body=True,
    ),
)
_PAUSE_JOB_AUTHZ = require_action_permission(
    RuntimePermission.RUNS_LAUNCH,
    ResourceBindingSpec(
        source=ResourceBindingSource.OWNED_EXISTING_PATH,
        resource_kind="runtime.control_job.pause",
        path_parameter="job_id",
        allow_empty_body=False,
    ),
)
_RESUME_JOB_AUTHZ = require_action_permission(
    RuntimePermission.RUNS_LAUNCH,
    ResourceBindingSpec(
        source=ResourceBindingSource.OWNED_EXISTING_PATH,
        resource_kind="runtime.control_job.resume",
        path_parameter="job_id",
        allow_empty_body=False,
    ),
)
_SUBMIT_NORMATIVE_EVIDENCE_AUTHZ = require_action_permission(
    RuntimePermission.EVIDENCE_RESOLVE,
    ResourceBindingSpec(
        source=ResourceBindingSource.OWNED_EXISTING_PATH,
        resource_kind="runtime.run.normative_evidence",
        path_parameter="run_id",
    ),
)
_PUBLISH_DECISION_VALIDITY_AUTHZ = require_action_permission(
    RuntimePermission.DECISIONS_VALIDITY_PUBLISH,
    ResourceBindingSpec(
        source=ResourceBindingSource.REQUEST_COMPOSITE,
        resource_kind="runtime.decision_validity.event",
        selector_fields=("source_ref", "dependency_keys", "dedupe_key"),
    ),
)
_ADMIT_EPOCH_VALIDITY_BATCH_AUTHZ = require_action_permission(
    RuntimePermission.DECISIONS_VALIDITY_PUBLISH,
    ResourceBindingSpec(
        source=ResourceBindingSource.REQUEST_COMPOSITE,
        resource_kind="runtime.decision_validity.epoch_batch",
        selector_fields=("transition_artifact_ref", "requested_query_context_ref"),
        required_selector_fields=(
            "transition_artifact_ref",
            "requested_query_context_ref",
        ),
    ),
)
_INGEST_DATA_AUTHZ = require_action_permission(
    RuntimePermission.EVIDENCE_ACQUIRE,
    ResourceBindingSpec(
        source=ResourceBindingSource.REQUEST_COMPOSITE,
        resource_kind="runtime.evidence.acquisition",
        selector_fields=(
            "binding_profile_id",
            "connection_profile",
            "datasets",
            "fetch_plans",
        ),
        required_selector_alternatives=(("datasets",), ("fetch_plans",)),
    ),
)
_RESOLVE_DATA_AUTHZ = require_action_permission(
    RuntimePermission.EVIDENCE_RESOLVE,
    ResourceBindingSpec(
        source=ResourceBindingSource.REQUEST_COMPOSITE,
        resource_kind="runtime.evidence.resolve",
        selector_fields=("data_needs",),
        required_selector_fields=("data_needs",),
    ),
)
_DISCOVER_DATA_AUTHZ = require_action_permission(
    RuntimePermission.EVIDENCE_DISCOVER,
    ResourceBindingSpec(
        source=ResourceBindingSource.REQUEST_COMPOSITE,
        resource_kind="runtime.evidence.discover",
        selector_fields=("data_needs",),
        required_selector_fields=("data_needs",),
    ),
)
_SEARCH_CAPABILITIES_AUTHZ = require_action_permission(
    RuntimePermission.EVIDENCE_DISCOVER,
    ResourceBindingSpec(
        source=ResourceBindingSource.TENANT_COLLECTION,
        resource_kind="runtime.capability_discovery.search",
        allow_empty_body=True,
    ),
)
_PREVIEW_DATA_AUTHZ = require_action_permission(
    RuntimePermission.EVIDENCE_PREVIEW,
    ResourceBindingSpec(
        source=ResourceBindingSource.REQUEST_COMPOSITE,
        resource_kind="runtime.evidence.preview",
        selector_fields=("fetch_plan",),
        required_selector_fields=("fetch_plan",),
    ),
)
_ESTIMATE_SAE_AUTHZ = require_action_permission(
    RuntimePermission.EVIDENCE_SAE_ANALYZE,
    ResourceBindingSpec(
        source=ResourceBindingSource.REQUEST_COMPOSITE,
        resource_kind="runtime.evidence.sae_causal_frontier",
        selector_fields=("bundle_dir", "areas", "edges", "exposure", "output_dir"),
        required_selector_alternatives=(("bundle_dir",), ("areas", "edges")),
    ),
)
_APPROVE_PROMOTION_AUTHZ = require_action_permission(
    RuntimePermission.EVIDENCE_PROMOTIONS_APPROVE,
    ResourceBindingSpec(
        source=ResourceBindingSource.RESOLVED_SELECTOR,
        resource_kind="runtime.evidence.promotion.approve",
        path_parameter="promotion_id",
    ),
)
_REJECT_PROMOTION_AUTHZ = require_action_permission(
    RuntimePermission.EVIDENCE_PROMOTIONS_REJECT,
    ResourceBindingSpec(
        source=ResourceBindingSource.RESOLVED_SELECTOR,
        resource_kind="runtime.evidence.promotion.reject",
        path_parameter="promotion_id",
    ),
)
_TRIGGER_LEX_AUTHZ = require_action_permission(
    RuntimePermission.KNOWLEDGE_TRIGGER,
    ResourceBindingSpec(
        source=ResourceBindingSource.TENANT_COLLECTION,
        resource_kind="runtime.lex_workspace.trigger",
    ),
)
_SEARCH_LEX_AUTHZ = require_action_permission(
    RuntimePermission.KNOWLEDGE_SEARCH,
    ResourceBindingSpec(
        source=ResourceBindingSource.TENANT_COLLECTION,
        resource_kind="runtime.lex_workspace.search",
    ),
)
_SEARCH_LEX_PROFILE_AUTHZ = require_action_permission(
    RuntimePermission.KNOWLEDGE_SEARCH,
    ResourceBindingSpec(
        source=ResourceBindingSource.TENANT_COLLECTION,
        resource_kind="runtime.lex_workspace.search",
        allow_empty_body=True,
    ),
)
_REISSUE_RUN_STEP_UP = require_step_up(StepUpClass.REVOCATION)
_PUBLISH_DECISION_VALIDITY_STEP_UP = require_step_up(StepUpClass.PUBLICATION)
_INGEST_DATA_STEP_UP = require_step_up(StepUpClass.ACQUISITION_APPROVAL)
_APPROVE_PROMOTION_STEP_UP = require_step_up(StepUpClass.PROMOTION)
_REJECT_PROMOTION_STEP_UP = require_step_up(StepUpClass.PROMOTION)


def _get_control_service(request: Request) -> ControlPlaneService:
    """Return the startup-initialized control service instance."""
    svc = resolve_control_service(request)
    if svc is None:
        raise RuntimeError("ControlPlaneService was not initialized during application startup")
    return svc


def _get_principal(request: Request) -> RuntimePrincipal:
    claims = getattr(request.state, "user_claims", None)
    effective_scope = getattr(request.state, "authz_effective_scope", None)
    if isinstance(effective_scope, AccessScope):
        return RuntimePrincipal.from_access_scope(
            effective_scope,
            fixture_identity=is_fixture_identity_claims(claims),
            verified_claims=claims,
        )
    return RuntimePrincipal.from_user_claims(claims)


def _pre_admission_recovery_principal(request: Request) -> RuntimePrincipal:
    """Return the verified human launcher projected by the recovery route."""
    proof = getattr(request.state, "action_permission_verification", None)
    scope = require_access_scope(request)
    if (
        type(proof) is not BoundActionPermissionVerification
        or proof.verification.authorization_source != CANONICAL_ROLE_AUTHORIZATION_SOURCE
        or not proof.verification.roles.intersection({PolicyOSRole.ADMIN, PolicyOSRole.ANALYST})
        or scope.principal_type != "user"
    ):
        raise forbidden(
            "Pre-admission recovery requires the initiating user.",
            code="control_pre_admission_scope_not_established",
        )
    return _get_principal(request)


def _framing_principal(request: Request) -> tuple[str, str, str]:
    principal = _get_principal(request)
    if not principal.authenticated or not principal.tenant_id or not principal.cell_id:
        raise forbidden("Policy framing requires a scoped principal.", code="nl_framing_scope")
    set_authz_resource(
        request,
        tenant_id=principal.tenant_id,
        kind="runtime.run_collection.nl_framing",
    )
    return principal.tenant_id, principal.cell_id, principal.subject


def _require_memory_use_user(
    request: Request,
    *,
    principal: RuntimePrincipal,
    bound_permission: BoundActionPermissionVerification,
) -> None:
    """Require the exact authorized user scope for an explicit memory-use request."""
    scope = getattr(request.state, "authz_effective_scope", None)
    verification = bound_permission.verification
    if (
        not isinstance(scope, AccessScope)
        or scope.principal_type != "user"
        or not scope.user_sub
        or not scope.tenant_id
        or not scope.cell_id
        or (scope.tenant_id, scope.cell_id, scope.user_sub)
        != (principal.tenant_id, principal.cell_id, principal.subject)
        or frozenset(role.value for role in scope.roles) != principal.roles
        or getattr(request.state, "action_permission_verification", None) is not bound_permission
        or verification.subject != principal.subject
        or verification.tenant_id != principal.tenant_id
        or frozenset(role.value for role in verification.roles) != principal.roles
        or verification.requirement is not _LAUNCH_NL_RUN_AUTHZ.requirement
        or RuntimePermission.RUNS_LAUNCH not in verification.granted_permissions
    ):
        raise forbidden(
            "Advisory memory use requires an authorized user-scoped natural-language launch.",
            code="action_permission_denied",
        )


def _artifact_ref(artifact_id: str | None, *, kind: str, media_type: str) -> ArtifactRef | None:
    if artifact_id is None:
        return None
    return ArtifactRef(
        artifact_id=ArtifactID.model_validate(artifact_id),
        kind=kind,
        media_type=media_type,
    )


async def _workflow_launch_request_bytes(request: Request) -> tuple[bytes, bytes]:
    """Return the same body and query bytes consumed by the route authorizer."""
    return await request.body(), bytes(request.scope.get("query_string", b""))


@router.post(
    "/runs",
    response_model=RunLaunchResponse,
    operation_id="launch_run",
    summary="Launch a workflow run",
    dependencies=[Depends(_LAUNCH_RUN_AUTHZ)],
)
def launch_run(
    body: WorkflowRunRequest,
    request: Request,
    response: Response,
    request_bytes: tuple[bytes, bytes] = Depends(_workflow_launch_request_bytes),
    idempotency_key: str | None = Header(
        default=None,
        alias="Idempotency-Key",
        min_length=1,
        max_length=128,
        description=(
            "One durable intent key is required for every workflow launch, including stress "
            "and ordinary data-snapshot runs. Prefer Idempotency-Key; the legacy "
            "X-Idempotency-Key remains accepted by the compatibility middleware."
        ),
    ),
) -> RunLaunchResponse:
    standard_key_count = len(request.headers.getlist("Idempotency-Key"))
    legacy_key_count = len(request.headers.getlist("X-Idempotency-Key"))
    if (
        standard_key_count > 1
        or legacy_key_count > 1
        or (standard_key_count and legacy_key_count)
        or (idempotency_key is None and legacy_key_count == 0)
    ):
        raise unprocessable_entity(
            "Provide exactly one durable Idempotency-Key or legacy X-Idempotency-Key.",
            code="workflow_launch_idempotency_key_required_or_ambiguous",
        )
    set_authz_resource(
        request,
        tenant_id=getattr(request.state, "tenant_id", None),
        kind="control.launch_run",
    )
    # Keep the established data-source requirement for ordinary workflows. The
    # direct observational route has its own full-profile ArtifactRef and must
    # not be coerced through this legacy binding DTO.
    if body.observational_input is None:
        ds = body.data_source
        if ds is None or not (
            ds.data_snapshot_ref
            or ds.input_bindings_ref
            or ds.data_view_request_ref
            or ds.registered_sql_admission_ref
        ):
            raise bad_request(
                "At least one data source must be provided",
                code="missing_data_source",
            )
    control = _get_control_service(request)
    request_id = ensure_request_id(request)
    principal = _get_principal(request)
    data_source = body.data_source
    ordinary_intent_supported = (
        body.mode == "workflow"
        and body.observational_input is None
        and body.stress_objective_intent is None
        and body.registered_sql_model_input is None
        and data_source is not None
        and bool(data_source.data_snapshot_ref)
        and data_source.input_bindings_ref is None
        and data_source.data_view_request_ref is None
        and data_source.registered_sql_admission_ref is None
    )
    if body.stress_objective_intent is not None and idempotency_key is not None:
        result, replayed = control.launch_idempotent_stress_workflow_run(
            body,
            idempotency_key=idempotency_key,
            request_id=request_id,
            principal=principal,
            actor_principal_type=getattr(
                getattr(request.state, "authz_effective_scope", None), "principal_type", None
            ),
            authorization_proof=getattr(request.state, "action_permission_verification", None),
            authorization_request_body=request_bytes[0],
            authorization_query_bytes=request_bytes[1],
        )
        if replayed:
            response.headers["X-Idempotent-Replay"] = "true"
        return result
    if idempotency_key is not None and ordinary_intent_supported:
        result, replayed = control.launch_idempotent_workflow_run(
            body,
            idempotency_key=idempotency_key,
            request_id=request_id,
            principal=principal,
            actor_principal_type=getattr(
                getattr(request.state, "authz_effective_scope", None), "principal_type", None
            ),
            authorization_proof=getattr(request.state, "action_permission_verification", None),
            authorization_request_body=request_bytes[0],
            authorization_query_bytes=request_bytes[1],
        )
        if replayed:
            response.headers["X-Idempotent-Replay"] = "true"
        return result
    if body.stress_objective_intent is not None:
        return control.launch_workflow_run(
            body,
            request_id=request_id,
            principal=principal,
            authorization_proof=getattr(request.state, "action_permission_verification", None),
            authorization_request_body=request_bytes[0],
            authorization_query_bytes=request_bytes[1],
        )
    return control.launch_workflow_run(
        body,
        request_id=request_id,
        principal=principal,
        authorization_proof=getattr(request.state, "action_permission_verification", None),
        authorization_request_body=request_bytes[0],
        authorization_query_bytes=request_bytes[1],
    )


@router.post(
    "/runs/{run_id}/feedback/evaluate",
    response_model=FeedbackActionResponse,
    operation_id="evaluate_run_feedback",
    summary="Evaluate post-deployment monitoring for a run",
    dependencies=[Depends(_EVALUATE_RUN_FEEDBACK_AUTHZ)],
)
def evaluate_run_feedback(
    run_id: str,
    request: Request,
    ctx: RuntimeApiContext = Depends(get_runtime_api_context),
) -> FeedbackActionResponse:
    run = ctx.run_index.get_run(run_id)
    enforce_run_tenant_access(request, ctx=ctx, run=run)
    set_authz_resource(
        request,
        tenant_id=run.details.tenant_id,
        kind="control.evaluate_feedback",
    )
    _, monitoring_report_ref, compare_report_ref, reissue_plan_ref = (
        ctx.feedback.evaluate_run_feedback(run)
    )
    return FeedbackActionResponse(
        meta=build_meta(request, source_kinds=[run.source_kind]),
        run_id=run_id,
        action="evaluate_feedback",
        status="completed",
        monitoring_report_ref=_artifact_ref(
            monitoring_report_ref,
            kind="scientist.decision_monitoring_report",
            media_type="application/json",
        ),
        compare_report_ref=_artifact_ref(
            compare_report_ref,
            kind="scientist.decision_compare_report",
            media_type="application/json",
        ),
        reissue_plan_ref=_artifact_ref(
            reissue_plan_ref,
            kind="scientist.decision_reissue_plan",
            media_type="application/json",
        ),
        message=f"Feedback evaluation for run {run_id} completed.",
    )


@router.post(
    "/runs/nl",
    response_model=RunLaunchResponse,
    operation_id="launch_nl_run",
    summary="Launch a natural-language run via agent circuit",
    dependencies=[Depends(_LAUNCH_NL_RUN_AUTHZ)],
    responses={
        "default": {
            "headers": {
                "X-Control-Pre-Admission-Outcome": {
                    "description": (
                        "On a returned 4xx, not_created means no attempt was persisted "
                        "by this request."
                    ),
                    "schema": {"type": "string", "enum": ["not_created"]},
                }
            }
        },
        200: {
            "headers": {
                "X-Control-Admission-Attempt-ID": {
                    "description": (
                        "Opaque durable attempt ID for the launch attempt, including "
                        "a terminal refusal."
                    ),
                    "schema": {"type": "string"},
                }
            }
        },
        409: {
            "headers": {
                "X-Control-Admission-Attempt-ID": {
                    "description": "Existing attempt bound to the supplied idempotency key.",
                    "schema": {"type": "string"},
                }
            }
        },
        422: {
            "headers": {
                "X-Control-Admission-Attempt-ID": {
                    "description": "Durable attempt ID when a started attempt is refused.",
                    "schema": {"type": "string"},
                },
                "X-Control-Pre-Admission-Outcome": {
                    "description": (
                        "not_created only when this request returned 4xx before an "
                        "attempt was persisted."
                    ),
                    "schema": {"type": "string", "enum": ["not_created"]},
                },
            }
        },
    },
)
async def launch_nl_run(
    body: NaturalLanguageRunRequest,
    request: Request,
    response: Response,
    idempotency_key: str = Header(
        ...,
        alias="Idempotency-Key",
        description=(
            "Required for every natural-language launch; reuse only for the exact same "
            "immutable request intent."
        ),
    ),
) -> RunLaunchResponse:
    set_authz_resource(
        request,
        tenant_id=getattr(request.state, "tenant_id", None),
        kind="control.launch_nl_run",
    )
    control = _get_control_service(request)
    request_id = ensure_request_id(request)
    bound_permission = getattr(
        request.state,
        "action_permission_verification",
        None,
    )
    if type(bound_permission) is not BoundActionPermissionVerification:
        raise forbidden(
            "The natural-language launch must consume its exact route authorization proof",
            code="nl_route_authorization_proof_not_established",
        )
    principal = _get_principal(request)
    if body.memory_use_intent is not None:
        _require_memory_use_user(
            request,
            principal=principal,
            bound_permission=bound_permission,
        )

    def _bind_attempt_id(attempt_id: str) -> None:
        request.state.control_pre_admission_attempt_id = attempt_id

    result = await control.launch_nl_run(
        body,
        request_id=request_id,
        principal=principal,
        authorization_proof=bound_permission,
        authorization_request_body=await request.body(),
        authorization_query_bytes=bytes(request.scope.get("query_string", b"")),
        idempotency_key=idempotency_key,
        on_pre_admission_attempt=_bind_attempt_id,
    )
    attempt_id = getattr(request.state, "control_pre_admission_attempt_id", None)
    if attempt_id is not None:
        response.headers["X-Control-Admission-Attempt-ID"] = attempt_id
    return result


def _installed_framing_profiles(request: Request) -> tuple[Any, ...]:
    """Read only the server-installed set, never caller-supplied profile values."""
    installed = getattr(
        _get_control_service(request)._registry_providers, "framing_live_profiles", ()
    )
    return installed if type(installed) is tuple else ()


@contextmanager
def _hold_framing_recipient(request: Request) -> Iterator[Callable[[], None]]:
    """Recheck the authenticated recipient while a source-bound body is sent."""
    scope = require_access_scope(request)
    with ExitStack() as stack:
        check = hold_source_recipient(request, stack, scope)
        check()
        yield check


def _mark_live_framing_delivery(
    request: Request, owner: FramingProposals, result: ProblemFramingReadback
) -> None:
    """Keep the recipient and source current through delivery of a model candidate."""
    case = result.revision.submission.case_context
    if case is None or case.producer_kind != "gateway":
        return
    question = case.compiled_problem.nl_provenance.raw_request
    profile = owner._live_for(question, case.case_id)
    if profile is None:
        raise forbidden("The framing candidate is unavailable in this scope.")
    scope = require_access_scope(request)
    if not profile.matches(
        tenant=scope.tenant_id,
        cell=scope.cell_id or "",
        subject=scope.user_sub,
        case_id=case.case_id,
    ):
        raise forbidden("The framing candidate is unavailable in this scope.")

    def admit(stack: ExitStack) -> Callable[[], None]:
        check_recipient = hold_source_recipient(request, stack, scope)
        check_source = stack.enter_context(profile.hold_delivery(question))

        def check_delivery() -> None:
            check_recipient()
            check_source()

        return check_delivery

    mark_source_use_delivery(request, admit=admit)


async def _update_framing_case(
    body: FramingProposalRequest | FramingAnswer,
    request: Request,
    response: Response,
    ctx: RuntimeApiContext,
    key: str,
) -> ProblemFramingReadback:
    tenant, cell, subject = _framing_principal(request)
    response.headers["Cache-Control"] = "no-store"
    owner = FramingProposals(
        ProblemFramingRepository(ctx.store),
        _get_control_service(request).framing_proposal_store,
        tenant,
        cell,
        subject,
        live_profiles=_installed_framing_profiles(request),
        recipient_guard=lambda: _hold_framing_recipient(request),
    )
    try:
        result = await owner.submit(body, key=key)
        _mark_live_framing_delivery(request, owner, result)
        return result
    except (ArtifactOwnershipError, FileNotFoundError) as exc:
        raise not_found(
            "Policy framing revision is unavailable.", code="nl_framing_unavailable"
        ) from exc
    except DesignProblemAuthorityError as exc:
        raise unprocessable_entity("The framing change was refused.", code=exc.code) from exc
    except ValueError as exc:
        raise unprocessable_entity(
            "The candidate or its stored revision could not be verified.",
            code="nl_framing_candidate_not_established",
        ) from exc


@router.post(
    "/runs/nl/framing/proposal",
    response_model=ProblemFramingReadback,
    operation_id="propose_nl_problem_framing",
    dependencies=[Depends(_SUBMIT_NL_FRAMING_AUTHZ)],
)
async def propose_nl_problem_framing(
    body: FramingProposalRequest,
    request: Request,
    response: Response,
    ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    key: str = Header(..., alias="Idempotency-Key", min_length=1, max_length=256),
) -> ProblemFramingReadback:
    """Compile an unverified candidate through an admitted local or model profile."""
    return await _update_framing_case(body, request, response, ctx, key)


@router.post(
    "/runs/nl/framing/answer",
    response_model=ProblemFramingReadback,
    operation_id="answer_nl_problem_framing",
    dependencies=[Depends(_SUBMIT_NL_FRAMING_AUTHZ)],
)
async def answer_nl_problem_framing(
    body: FramingAnswer,
    request: Request,
    response: Response,
    ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    key: str = Header(..., alias="Idempotency-Key", min_length=1, max_length=256),
) -> ProblemFramingReadback:
    """Bind an answer or refusal to the reviewed question, frame and current revision."""
    return await _update_framing_case(body, request, response, ctx, key)


@router.post(
    "/runs/nl/framing",
    response_model=ProblemFramingReadback,
    operation_id="submit_nl_problem_framing",
    summary="Retain candidate interpretations of a policy question",
    dependencies=[Depends(_SUBMIT_NL_FRAMING_AUTHZ)],
)
def submit_nl_problem_framing(
    body: ProblemFramingSubmission,
    request: Request,
    ctx: RuntimeApiContext = Depends(get_runtime_api_context),
) -> ProblemFramingReadback:
    """Use the authenticated reviewer scope when retaining a candidate revision."""
    tenant_id, cell_id, subject = _framing_principal(request)
    if body.case_context is not None:
        raise forbidden("Compiler provenance must be recorded by the framing case owner.")
    try:
        repository = ProblemFramingRepository(ctx.store)
        if body.previous_revision_ref is not None:
            previous = repository.read_for_actor(
                body.previous_revision_ref,
                tenant_id=tenant_id,
                cell_id=cell_id,
                actor_subject=subject,
            )
            if previous.revision.submission.case_context is not None:
                raise forbidden("Edit a managed case through the proposal route.")
        return repository.submit(body, tenant_id=tenant_id, cell_id=cell_id, actor_subject=subject)
    except (ArtifactOwnershipError, FileNotFoundError) as exc:
        raise not_found(
            "Policy framing revision is unavailable.", code="nl_framing_unavailable"
        ) from exc
    except DesignProblemAuthorityError as exc:
        raise unprocessable_entity(
            "The policy framing revision was refused.", code=exc.code
        ) from exc


@router.get(
    "/runs/nl/framing/{revision_id}",
    response_model=ProblemFramingReadback,
    operation_id="get_nl_problem_framing",
    summary="Read an exact candidate policy framing revision",
    dependencies=[Depends(_READ_NL_FRAMING_AUTHZ)],
)
def get_nl_problem_framing(
    revision_id: str,
    request: Request,
    response: Response,
    manifest_profile_sha256: str = Query(..., pattern=r"^sha256:[0-9a-f]{64}$"),
    ctx: RuntimeApiContext = Depends(get_runtime_api_context),
) -> ProblemFramingReadback:
    """Read a shared draft or the author's exact managed conversation revision."""
    tenant_id, cell_id, subject = _framing_principal(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        revision_ref = ArtifactRef(
            artifact_id=ArtifactID.model_validate(revision_id),
            kind=FRAMING_REVISION_KIND,
            media_type="application/json",
            manifest_profile_sha256=manifest_profile_sha256,
        )
        repository = ProblemFramingRepository(ctx.store)
        result = repository.read_for_actor(
            revision_ref, tenant_id=tenant_id, cell_id=cell_id, actor_subject=subject
        )
        if result.revision.submission.case_context is not None:
            owner = FramingProposals(
                repository,
                _get_control_service(request).framing_proposal_store,
                tenant_id,
                cell_id,
                subject,
                live_profiles=_installed_framing_profiles(request),
            )
            owner._verify_case(result.revision.submission.case_context)
            _mark_live_framing_delivery(request, owner, result)
        return result
    except (ValueError, ArtifactOwnershipError, FileNotFoundError) as exc:
        raise not_found(
            "Policy framing revision is unavailable.", code="nl_framing_unavailable"
        ) from exc


@router.post(
    "/runs/{run_id}/reissue",
    response_model=FeedbackActionResponse,
    operation_id="reissue_run",
    summary="Create a human-gated reissue run",
    dependencies=[Depends(_REISSUE_RUN_AUTHZ), Depends(_REISSUE_RUN_STEP_UP)],
)
def reissue_run(
    run_id: str,
    request: Request,
    body: ReissueRunRequest | None = None,
    ctx: RuntimeApiContext = Depends(get_runtime_api_context),
) -> FeedbackActionResponse:
    run = ctx.run_index.get_run(run_id)
    enforce_run_tenant_access(request, ctx=ctx, run=run)
    set_authz_resource(
        request,
        tenant_id=run.details.tenant_id,
        kind="control.reissue_run",
    )
    control = _get_control_service(request)
    try:
        payload = control.reissue_run(
            run_id,
            request_id=ensure_request_id(request),
            principal=_get_principal(request),
            authorization_proof=getattr(request.state, "action_permission_verification", None),
            data_snapshot_ref=body.data_snapshot_ref if body is not None else None,
        )
    except ValueError as exc:
        code = str(exc)
        if not code.startswith("reissue_"):
            code = "reissue_not_prepared"
        raise unprocessable_entity(
            "The selected reissue basis or source plan could not be verified.",
            code=code,
        ) from exc
    return FeedbackActionResponse(
        meta=build_meta(request, source_kinds=[run.source_kind]),
        run_id=run_id,
        action="reissue",
        status="accepted",
        monitoring_report_ref=_artifact_ref(
            payload.get("monitoring_report_ref"),
            kind="scientist.decision_monitoring_report",
            media_type="application/json",
        ),
        compare_report_ref=_artifact_ref(
            payload.get("compare_report_ref"),
            kind="scientist.decision_compare_report",
            media_type="application/json",
        ),
        reissue_plan_ref=_artifact_ref(
            payload.get("reissue_plan_ref"),
            kind="scientist.decision_reissue_plan",
            media_type="application/json",
        ),
        basis_update_ref=(
            DataSnapshotRef.model_validate(payload["basis_update_ref"])
            if payload.get("basis_update_ref") is not None
            else None
        ),
        reissued_run_id=payload.get("run_id"),
        message=str(payload.get("message") or f"Reissue for run {run_id} accepted."),
    )


@router.post(
    "/runs/{run_id}/normative-evidence",
    response_model=NormativeEvidenceSubmissionResponse,
    operation_id="submit_run_normative_evidence",
    summary="Attach signed value-choice evidence to an exact completed generation job",
    dependencies=[Depends(_SUBMIT_NORMATIVE_EVIDENCE_AUTHZ)],
)
def submit_run_normative_evidence(
    run_id: str,
    body: NormativeEvidenceSubmissionRequest,
    request: Request,
    response: Response,
) -> NormativeEvidenceSubmissionResponse:
    """Receive evidence under the existing run-ownership and evidence-resolve authorization."""
    try:
        result = _get_control_service(request).submit_normative_evidence(
            run_id=run_id, submission=body, request_id=ensure_request_id(request)
        )
    except ValueError as exc:
        raise bad_request(str(exc), code="normative_evidence_binding_invalid") from exc
    response.status_code = {"admitted": 200, "refused": 422, "conflict": 409}[result.status]
    return result


if router is not None:

    @router.get(
        "/jobs/{job_id}/support-status",
        response_model=ControlJobSupportStatusResponse,
        operation_id="get_control_job_support_status",
        summary="Get minimal status for a deployment-authorized support principal",
        dependencies=[Depends(_SUPPORT_JOB_STATUS_AUTHZ)],
    )
    def get_control_job_support_status(
        job_id: str,
        request: Request,
    ) -> ControlJobSupportStatusResponse:
        scope = require_access_scope(request)
        set_authz_resource(
            request,
            tenant_id=scope.tenant_id,
            kind="control.job_support_status",
        )
        try:
            result = _get_control_service(request).get_support_job_status(
                job_id,
                request_id=ensure_request_id(request),
                reader_scope=scope,
            )
        except KeyError as exc:
            raise not_found("Control job not found", code="control_job_not_found") from exc
        record_data_access_audit(
            request,
            resource_id=job_id,
            resource_kind="control.job_support_status",
            tenant_id=scope.tenant_id,
        )
        return result

    @router.get(
        "/jobs/{job_id}",
        response_model=ControlJobResponse,
        operation_id="get_control_job_status",
        summary="Get durable control job status",
        dependencies=[Depends(_READ_JOB_STATUS_AUTHZ)],
    )
    def get_control_job_status(
        job_id: str,
        request: Request,
    ) -> ControlJobResponse:
        from polisyos.runtime.http.services.source_retirement import prepare_job_status_delivery

        scope = require_access_scope(request)
        response = _get_control_service(request).get_job_status(
            job_id,
            request_id=ensure_request_id(request),
            reader_scope=scope,
            allow_legacy_fixture_scope=allows_legacy_control_job_status_fixture(request),
            enroll_output=lambda digest: prepare_job_status_delivery(request, job_id, digest),
        )
        diagnostic = response.progress.get("foundry_method_report_readback")
        if isinstance(diagnostic, dict):
            from polisyos.core.canon import CanonSpec, fingerprint

            # Bind the exact scoped projection without duplicating measurements
            # or the contents of a rejected source in the access log.
            record_data_access_audit(
                request,
                resource_id=job_id,
                resource_kind="control.foundry_method_report",
                tenant_id=scope.tenant_id,
                outcome="foundry_method_report_rechecked",
                metadata={
                    "record_state": diagnostic["record_state"],
                    "report_ref": diagnostic.get("report_ref"),
                    "projection_hash": fingerprint(
                        diagnostic, prefix=True, canon_spec=CanonSpec(forbid_floats=False)
                    ),
                    "publication_authority": False,
                },
            )
        return response

    @router.post(
        "/jobs/{job_id}/cancel",
        response_model=ControlJobResponse,
        operation_id="cancel_control_job",
        summary="Fence publication authority for one control job attempt",
        responses={
            409: {
                "description": (
                    "The cancellation identity conflicts with the current job attempt "
                    "or disposition."
                ),
                "content": {
                    "application/problem+json": {
                        "schema": {"$ref": "#/components/schemas/RuntimeApiProblem"}
                    }
                },
            }
        },
        dependencies=[Depends(_CANCEL_JOB_AUTHZ)],
    )
    def cancel_control_job(
        job_id: str,
        body: ControlJobCancellationRequest,
        request: Request,
    ) -> ControlJobResponse:
        proof = getattr(request.state, "action_permission_verification", None)
        if type(proof) is not BoundActionPermissionVerification:
            raise forbidden(
                "Cancellation requires the route's current job-owned permission proof",
                code="control_job_cancellation_authorization_not_established",
            )
        if (
            getattr(request.app.state, "control_job_cancellation_rollout_enabled", False)
            is not True
        ):
            raise service_unavailable(
                "Control job cancellation is not enabled on this deployment",
                code="control_job_cancellation_rollout_disabled",
            )
        current_proof = _CANCEL_JOB_AUTHZ._authorize(request)
        if current_proof is not proof:
            raise forbidden(
                "Cancellation permission is no longer current",
                code="control_job_cancellation_authorization_not_current",
            )
        with cancellation_request_scope(request, proof):
            try:
                return _get_control_service(request).cancel_job(
                    job_id=job_id,
                    request=body,
                    authorization_proof=proof,
                    request_id=ensure_request_id(request),
                )
            except ControlJobCancellationConflictError as exc:
                raise conflict(str(exc), code="control_job_cancellation_conflict") from exc

    @router.post(
        "/jobs/{job_id}/pause",
        response_model=ControlJobResponse,
        operation_id="request_control_nl_job_pause",
        summary="Request a pause after a verified candidate computation",
        status_code=202,
        dependencies=[Depends(_PAUSE_JOB_AUTHZ)],
    )
    def request_control_nl_job_pause(
        job_id: str,
        body: ControlJobPauseRequest,
        request: Request,
    ) -> ControlJobResponse:
        proof = getattr(request.state, "action_permission_verification", None)
        if (
            type(proof) is not BoundActionPermissionVerification
            or _PAUSE_JOB_AUTHZ._authorize(request) is not proof
        ):
            raise forbidden("A current job-bound pause permission is required")
        try:
            return _get_control_service(request).request_nl_job_pause(
                job_id=job_id,
                request=body,
                authorization_proof=proof,
                request_id=ensure_request_id(request),
            )
        except ControlJobExecutionAdmissionError as exc:
            if str(exc) == "nl_job_continuation_request_not_admitted":
                raise forbidden("The original authorized job actor must request pause") from exc
            raise conflict(str(exc), code="control_job_pause_conflict") from exc

    @router.post(
        "/jobs/{job_id}/resume",
        response_model=ControlJobResponse,
        operation_id="request_control_nl_job_resume",
        summary="Resume a paused candidate job from its selected checkpoint",
        status_code=202,
        dependencies=[Depends(_RESUME_JOB_AUTHZ)],
    )
    def request_control_nl_job_resume(
        job_id: str,
        body: ControlJobResumeRequest,
        request: Request,
    ) -> ControlJobResponse:
        proof = getattr(request.state, "action_permission_verification", None)
        if (
            type(proof) is not BoundActionPermissionVerification
            or _RESUME_JOB_AUTHZ._authorize(request) is not proof
        ):
            raise forbidden("A current job-bound resume permission is required")
        try:
            return _get_control_service(request).request_nl_job_resume(
                job_id=job_id,
                request=body,
                authorization_proof=proof,
                request_id=ensure_request_id(request),
            )
        except ControlJobExecutionAdmissionError as exc:
            if str(exc) == "nl_job_continuation_request_not_admitted":
                raise forbidden("The original authorized job actor must request resume") from exc
            raise conflict(str(exc), code="control_job_resume_conflict") from exc

    @router.get(
        "/admission-attempts/by-idempotency-key",
        response_model=ControlPreAdmissionAttemptResponse,
        operation_id="get_control_pre_admission_attempt_by_idempotency_key",
        summary="Recover a durable attempt using the authenticated actor's idempotency key",
        dependencies=[Depends(_READ_PRE_ADMISSION_ATTEMPT_AUTHZ)],
    )
    def get_control_pre_admission_attempt_by_idempotency_key(
        request: Request,
        response: Response,
        idempotency_key: str = Header(alias="Idempotency-Key"),
    ) -> ControlPreAdmissionAttemptResponse:
        # Declare the static path before /{attempt_id}; never put the opaque key in a URL.
        response.headers["Cache-Control"] = "no-store"
        set_authz_resource(
            request,
            tenant_id=getattr(request.state, "tenant_id", None),
            kind="control.pre_admission_attempt_status",
        )
        control = _get_control_service(request)
        return control.get_pre_admission_attempt_status_by_idempotency_key(
            idempotency_key,
            request_id=ensure_request_id(request),
            principal=_pre_admission_recovery_principal(request),
        )

    @router.get(
        "/admission-attempts/{attempt_id}",
        response_model=ControlPreAdmissionAttemptResponse,
        operation_id="get_control_pre_admission_attempt_status",
        summary="Get actor-scoped durable pre-admission attempt history",
        dependencies=[Depends(_READ_PRE_ADMISSION_ATTEMPT_AUTHZ)],
    )
    def get_control_pre_admission_attempt_status(
        attempt_id: str,
        request: Request,
        response: Response,
    ) -> ControlPreAdmissionAttemptResponse:
        response.headers["Cache-Control"] = "no-store"
        set_authz_resource(
            request,
            tenant_id=getattr(request.state, "tenant_id", None),
            kind="control.pre_admission_attempt_status",
        )
        control = _get_control_service(request)
        return control.get_pre_admission_attempt_status(
            attempt_id,
            request_id=ensure_request_id(request),
            principal=_pre_admission_recovery_principal(request),
        )

    @router.get(
        "/workers",
        response_model=ControlWorkersResponse,
        operation_id="list_control_workers",
        summary="List control-plane worker leases",
    )
    def list_control_workers(
        request: Request,
        active_only: bool = Query(default=True),
    ) -> ControlWorkersResponse:
        set_authz_resource(
            request,
            tenant_id=getattr(request.state, "tenant_id", None),
            kind="control.workers",
        )
        control = _get_control_service(request)
        request_id = ensure_request_id(request)
        return control.list_control_workers(
            active_only=active_only,
            request_id=request_id,
        )

    @router.get(
        "/outbox",
        response_model=ControlOutboxEventsResponse,
        operation_id="list_control_outbox",
        summary="List durable control-plane outbox events",
    )
    def list_control_outbox(
        request: Request,
        state: str | None = Query(default="pending"),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> ControlOutboxEventsResponse:
        set_authz_resource(
            request,
            tenant_id=getattr(request.state, "tenant_id", None),
            kind="control.outbox",
        )
        control = _get_control_service(request)
        request_id = ensure_request_id(request)
        return control.list_control_outbox(
            state=state,
            limit=limit,
            request_id=request_id,
        )

    @router.post(
        "/decision-validity/events",
        response_model=DecisionValidityEventResponse,
        operation_id="publish_decision_validity_event",
        summary="Publish a durable decision invalidation event",
        dependencies=[
            Depends(_PUBLISH_DECISION_VALIDITY_AUTHZ),
            Depends(_PUBLISH_DECISION_VALIDITY_STEP_UP),
        ],
    )
    def publish_decision_validity_event(
        body: DecisionValidityEventRequest,
        request: Request,
    ) -> DecisionValidityEventResponse:
        set_authz_resource(
            request,
            tenant_id=getattr(request.state, "tenant_id", None),
            kind="control.publish_decision_validity_event",
        )
        control = _get_control_service(request)
        request_id = ensure_request_id(request)
        return control.publish_decision_validity_event(body, request_id=request_id)

    @router.post(
        "/decision-validity/epoch-batches",
        response_model=EpochValidityBatchResponse,
        operation_id="admit_epoch_validity_batch",
        summary="Admit one owner-verified semantic-epoch validity batch",
        dependencies=[
            Depends(_ADMIT_EPOCH_VALIDITY_BATCH_AUTHZ),
            Depends(_PUBLISH_DECISION_VALIDITY_STEP_UP),
        ],
    )
    def admit_epoch_validity_batch(
        body: EpochValidityBatchRequest,
        request: Request,
    ) -> EpochValidityBatchResponse:
        set_authz_resource(
            request,
            tenant_id=getattr(request.state, "tenant_id", None),
            kind="control.admit_epoch_validity_batch",
        )
        control = _get_control_service(request)
        return control.admit_epoch_validity_batch(
            body,
            request_id=ensure_request_id(request),
        )

    @router.get(
        "/runs/{run_id}/decision-validity",
        response_model=DecisionValiditySummaryResponse,
        operation_id="get_run_decision_validity",
        summary="Read full decision validity lifecycle for a run",
        responses={200: {"headers": EXPORT_REPLAY_RESPONSE_HEADERS}},
    )
    def get_run_decision_validity(
        run_id: str,
        request: Request,
        response: Response,
        export_projection_hash: str | None = Query(default=None, max_length=128),
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> DecisionValiditySummaryResponse:
        run = ctx.run_index.get_run(run_id)
        enforce_run_tenant_access(request, ctx=ctx, run=run)
        if run.decision_packet_ref is None:
            raise not_found(
                f"Run {run_id} does not have a decision packet.",
                code="decision_packet_missing",
            )
        set_authz_resource(
            request,
            tenant_id=run.details.tenant_id,
            kind="control.read_decision_validity",
        )
        control = _get_control_service(request)
        request_id = ensure_request_id(request)
        summary = control.get_decision_validity_summary(
            str(run.decision_packet_ref.artifact_id),
            run_id=run.run_id,
            request_id=request_id,
        )
        bind_export_replay_or_conflict(
            request=request,
            response=response,
            semantic_projection=summary.model_dump(
                mode="json",
                exclude={"meta", "checked_at"},
            ),
            as_of=summary.checked_at,
            requested_projection_hash=export_projection_hash,
        )
        return summary

    @router.get(
        "/decision-packets/{decision_packet_ref}/decision-validity",
        response_model=DecisionValiditySummaryResponse,
        operation_id="get_packet_decision_validity",
        summary="Read full decision validity lifecycle for a decision packet",
        responses={200: {"headers": EXPORT_REPLAY_RESPONSE_HEADERS}},
    )
    def get_packet_decision_validity(
        decision_packet_ref: str,
        request: Request,
        response: Response,
        export_projection_hash: str | None = Query(default=None, max_length=128),
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> DecisionValiditySummaryResponse:
        artifact_id = ArtifactID.model_validate(decision_packet_ref)
        tenant_id = enforce_artifact_tenant_access(
            request,
            ctx=ctx,
            artifact_id=artifact_id,
        )
        set_authz_resource(
            request,
            tenant_id=tenant_id,
            kind="control.read_decision_validity",
        )
        control = _get_control_service(request)
        request_id = ensure_request_id(request)
        summary = control.get_decision_validity_summary(
            str(artifact_id),
            request_id=request_id,
        )
        bind_export_replay_or_conflict(
            request=request,
            response=response,
            semantic_projection=summary.model_dump(
                mode="json",
                exclude={"meta", "checked_at"},
            ),
            as_of=summary.checked_at,
            requested_projection_hash=export_projection_hash,
        )
        return summary

    @router.post(
        "/data/ingest",
        response_model=IngestResponse,
        operation_id="ingest_data",
        summary="Trigger data collection from connectors",
        dependencies=[Depends(_INGEST_DATA_AUTHZ), Depends(_INGEST_DATA_STEP_UP)],
    )
    def ingest_data(
        body: IngestRequest,
        request: Request,
    ) -> IngestResponse:
        set_authz_resource(
            request,
            tenant_id=getattr(request.state, "tenant_id", None),
            kind="control.ingest_data",
        )
        control = _get_control_service(request)
        request_id = ensure_request_id(request)
        from polisyos.runtime.http.execution_policy import RuntimePrincipal

        effective_scope = getattr(request.state, "authz_effective_scope", None)
        principal = RuntimePrincipal.from_access_scope(
            effective_scope,
            verified_claims=getattr(request.state, "user_claims", None),
        )
        return control.run_data_ingestion(
            body,
            request_id=request_id,
            idempotency_key=request.headers.get("Idempotency-Key"),
            access_scope=effective_scope,
            actor_issuer_sha256=principal.actor_issuer_sha256,
        )

    @router.post(
        "/data/resolve",
        response_model=DataResolveResponse,
        operation_id="resolve_data_needs",
        summary="Resolve DataNeeds into FetchPlans",
        dependencies=[Depends(_RESOLVE_DATA_AUTHZ)],
    )
    def resolve_data_needs(
        body: DataResolveRequest,
        request: Request,
    ) -> DataResolveResponse:
        set_authz_resource(
            request,
            tenant_id=getattr(request.state, "tenant_id", None),
            kind="control.resolve_data",
        )
        control = _get_control_service(request)
        request_id = ensure_request_id(request)
        return control.data_resolve(body, request_id=request_id)

    @router.post(
        "/data/discover",
        response_model=DataDiscoverResponse,
        operation_id="discover_data_sources",
        summary="Run bounded ExploreLane discovery",
        dependencies=[Depends(_DISCOVER_DATA_AUTHZ)],
    )
    def discover_data_sources(
        body: DataDiscoverRequest,
        request: Request,
    ) -> DataDiscoverResponse:
        set_authz_resource(
            request,
            tenant_id=getattr(request.state, "tenant_id", None),
            kind="control.discover_data",
        )
        control = _get_control_service(request)
        request_id = ensure_request_id(request)
        return control.data_discover(body, request_id=request_id)

    @router.post(
        "/data/preview",
        response_model=DataPreviewResponse,
        operation_id="preview_fetch_plan",
        summary="Preview FetchPlan with quality gate",
        dependencies=[Depends(_PREVIEW_DATA_AUTHZ)],
    )
    def preview_fetch_plan(
        body: DataPreviewRequest,
        request: Request,
    ) -> DataPreviewResponse:
        set_authz_resource(
            request,
            tenant_id=getattr(request.state, "tenant_id", None),
            kind="control.preview_data",
        )
        control = _get_control_service(request)
        request_id = ensure_request_id(request)
        return control.data_preview(body, request_id=request_id)

    @router.post(
        "/analytics/sae/causal-frontier",
        response_model=CausalFrontierSAEResponse,
        operation_id="estimate_causal_frontier_sae",
        summary="Run boundary-constrained causal-frontier small-area estimation",
        dependencies=[Depends(_ESTIMATE_SAE_AUTHZ)],
    )
    def estimate_causal_frontier_sae(
        body: CausalFrontierSAERequest,
        request: Request,
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> CausalFrontierSAEResponse:
        set_authz_resource(
            request,
            tenant_id=getattr(request.state, "tenant_id", None),
            kind="control.causal_frontier_sae",
        )
        service = SAESpatialService(store=ctx.store)
        try:
            payload = service.estimate_causal_frontier(body)
        except (FileNotFoundError, OSError, KeyError, TypeError, ValueError) as exc:
            raise bad_request(str(exc), code="causal_frontier_sae_invalid") from exc

        estimates = payload["estimates"].to_dict(orient="records")
        return CausalFrontierSAEResponse(
            meta=build_meta(request),
            method_name=payload["result"].method_name,
            estimates=estimates,
            diagnostics=payload["diagnostics"],
            governance_artifact=payload["governance_artifact"],
            artifact_refs=payload["output_refs"],
            output_bundle=payload["output_bundle"],
        )

    @router.get(
        "/capabilities",
        response_model=CapabilityManifestResponse,
        operation_id="get_control_capabilities",
        summary="Get control-plane capability manifest",
        dependencies=[Depends(_READ_CONTROL_CAPABILITIES_AUTHZ)],
    )
    def get_control_capabilities(request: Request) -> CapabilityManifestResponse:
        control = _get_control_service(request)
        request_id = ensure_request_id(request)
        return control.get_capabilities(request_id=request_id)

    @router.post(
        "/capabilities/search",
        response_model=CapabilityDiscoveryResponse,
        operation_id="search_capabilities",
        summary="Search owner-backed runtime capabilities",
        dependencies=[Depends(_SEARCH_CAPABILITIES_AUTHZ)],
    )
    def search_capabilities(
        body: CapabilityDiscoveryRequest,
        request: Request,
    ) -> CapabilityDiscoveryResponse:
        set_authz_resource(
            request,
            tenant_id=getattr(request.state, "tenant_id", None),
            kind="runtime.capability_discovery.search",
        )
        control = _get_control_service(request)
        request_id = ensure_request_id(request)
        return control.search_capabilities(body, request_id=request_id)

    @router.get(
        "/data/catalog/search",
        response_model=CapabilityDiscoveryResponse,
        operation_id="search_data_catalog",
        summary="Search dataset capabilities through the canonical owner",
        dependencies=[Depends(_SEARCH_CAPABILITIES_AUTHZ)],
    )
    def search_data_catalog(
        request: Request,
        metric: str = Query(..., min_length=1),
        geo: str | None = Query(default=None),
        limit: int = Query(default=25, ge=1, le=200),
    ) -> CapabilityDiscoveryResponse:
        set_authz_resource(
            request,
            tenant_id=getattr(request.state, "tenant_id", None),
            kind="runtime.capability_discovery.search",
        )
        control = _get_control_service(request)
        request_id = ensure_request_id(request)
        return control.search_data_catalog(
            metric_query=metric,
            geography=geo,
            limit=limit,
            request_id=request_id,
        )

    @router.get(
        "/data/index/stats",
        response_model=IndexStatsResponse,
        operation_id="get_data_index_stats",
        summary="Get local retrieval index statistics",
    )
    def get_data_index_stats(request: Request) -> IndexStatsResponse:
        set_authz_resource(
            request,
            tenant_id=getattr(request.state, "tenant_id", None),
            kind="control.data_index_stats",
        )
        control = _get_control_service(request)
        request_id = ensure_request_id(request)
        return control.get_data_index_stats(request_id=request_id)

    @router.get(
        "/data/promotion/candidates",
        response_model=PromotionCandidatesResponse,
        operation_id="list_data_promotion_candidates",
        summary="List PromotionLane candidates",
    )
    def list_data_promotion_candidates(request: Request) -> PromotionCandidatesResponse:
        set_authz_resource(
            request,
            tenant_id=getattr(request.state, "tenant_id", None),
            kind="control.list_promotion_candidates",
        )
        control = _get_control_service(request)
        request_id = ensure_request_id(request)
        return control.list_promotion_candidates(request_id=request_id)

    @router.post(
        "/data/promotion/{promotion_id}/approve",
        response_model=PromotionDecisionResponse,
        operation_id="approve_data_promotion",
        summary="Approve PromotionLane candidate",
        dependencies=[
            Depends(_APPROVE_PROMOTION_AUTHZ),
            Depends(_APPROVE_PROMOTION_STEP_UP),
        ],
    )
    def approve_data_promotion(
        promotion_id: str,
        body: PromotionDecisionRequest,
        request: Request,
    ) -> PromotionDecisionResponse:
        set_authz_resource(
            request,
            tenant_id=getattr(request.state, "tenant_id", None),
            kind="control.approve_promotion_candidate",
        )
        control = _get_control_service(request)
        request_id = ensure_request_id(request)
        return control.approve_promotion_candidate(
            promotion_id,
            body,
            request_id=request_id,
        )

    @router.post(
        "/data/promotion/{promotion_id}/reject",
        response_model=PromotionDecisionResponse,
        operation_id="reject_data_promotion",
        summary="Reject PromotionLane candidate",
        dependencies=[
            Depends(_REJECT_PROMOTION_AUTHZ),
            Depends(_REJECT_PROMOTION_STEP_UP),
        ],
    )
    def reject_data_promotion(
        promotion_id: str,
        body: PromotionDecisionRequest,
        request: Request,
    ) -> PromotionDecisionResponse:
        set_authz_resource(
            request,
            tenant_id=getattr(request.state, "tenant_id", None),
            kind="control.reject_promotion_candidate",
        )
        control = _get_control_service(request)
        request_id = ensure_request_id(request)
        return control.reject_promotion_candidate(
            promotion_id,
            body,
            request_id=request_id,
        )

    @router.get(
        "/data/connectors",
        response_model=ConnectorsListResponse,
        operation_id="list_connectors",
        summary="List available data connectors",
    )
    def list_connectors(
        request: Request,
    ) -> ConnectorsListResponse:
        set_authz_resource(
            request,
            tenant_id=getattr(request.state, "tenant_id", None),
            kind="control.list_connectors",
        )
        control = _get_control_service(request)
        request_id = ensure_request_id(request)
        return control.list_connectors(request_id=request_id)

    @router.get(
        "/data/cache",
        response_model=CacheStatusResponse,
        operation_id="get_cache_status",
        summary="Get data cache status",
    )
    def get_cache_status(
        request: Request,
    ) -> CacheStatusResponse:
        set_authz_resource(
            request,
            tenant_id=getattr(request.state, "tenant_id", None),
            kind="control.cache_status",
        )
        control = _get_control_service(request)
        request_id = ensure_request_id(request)
        return control.get_cache_status(request_id=request_id)

    @router.get(
        "/llm/profiles",
        response_model=ModelProfilesListResponse,
        operation_id="list_llm_profiles",
        summary="List available LLM model profiles",
        dependencies=[Depends(_READ_LLM_PROFILES_AUTHZ)],
    )
    def list_llm_profiles(
        request: Request,
    ) -> ModelProfilesListResponse:
        control = _get_control_service(request)
        request_id = ensure_request_id(request)
        return control.list_model_profiles(request_id=request_id)

    @router.get(
        "/data/profiles",
        response_model=SourceProfilesListResponse,
        operation_id="list_source_profiles",
        summary="List available source profiles",
    )
    def list_source_profiles(
        request: Request,
    ) -> SourceProfilesListResponse:
        set_authz_resource(
            request,
            tenant_id=getattr(request.state, "tenant_id", None),
            kind="control.list_profiles",
        )
        control = _get_control_service(request)
        request_id = ensure_request_id(request)
        return control.list_source_profiles(request_id=request_id)

    @router.get(
        "/data/binding-profiles",
        response_model=BindingProfilesListResponse,
        operation_id="list_binding_profiles",
        summary="List available binding profiles",
    )
    def list_binding_profiles(
        request: Request,
    ) -> BindingProfilesListResponse:
        set_authz_resource(
            request,
            tenant_id=getattr(request.state, "tenant_id", None),
            kind="control.list_binding_profiles",
        )
        control = _get_control_service(request)
        request_id = ensure_request_id(request)
        return control.list_binding_profiles(request_id=request_id)

    # ---- Lex Knowledge Graph -----------------------------------------------

    @router.post(
        "/lex/trigger",
        response_model=LexTriggerResponse,
        operation_id="trigger_lex_pipeline",
        summary="Start Lex batch pipeline in background",
        dependencies=[Depends(_TRIGGER_LEX_AUTHZ)],
    )
    def trigger_lex_pipeline(
        body: LexTriggerRequest,
        request: Request,
        idempotency_key: str | None = Header(
            default=None,
            alias="Idempotency-Key",
            min_length=1,
            max_length=128,
            description=(
                "One durable operation intent key is required for this Lex trigger. "
                "The legacy X-Idempotency-Key remains accepted for compatibility."
            ),
        ),
    ) -> LexTriggerResponse:
        standard_key_count = len(request.headers.getlist("Idempotency-Key"))
        legacy_key_count = len(request.headers.getlist("X-Idempotency-Key"))
        if (
            standard_key_count > 1
            or legacy_key_count > 1
            or (standard_key_count and legacy_key_count)
            or (idempotency_key is None and legacy_key_count == 0)
        ):
            raise unprocessable_entity(
                "Provide exactly one durable Idempotency-Key or legacy X-Idempotency-Key.",
                code="lex_trigger_idempotency_key_required_or_ambiguous",
            )
        set_authz_resource(
            request,
            tenant_id=getattr(request.state, "tenant_id", None),
            kind="control.lex_trigger",
        )
        control = _get_control_service(request)
        request_id = ensure_request_id(request)
        effective_scope = getattr(request.state, "authz_effective_scope", None)
        if idempotency_key is None:
            idempotency_key = request.headers.get("X-Idempotency-Key")
        return control.trigger_lex_pipeline(
            body,
            request_id=request_id,
            principal=_get_principal(request),
            idempotency_key=idempotency_key,
            actor_principal_type=(
                effective_scope.principal_type if isinstance(effective_scope, AccessScope) else None
            ),
        )

    @router.get(
        "/lex/status/{pipeline_id}",
        response_model=LexPipelineStatusResponse,
        operation_id="get_lex_pipeline_status",
        summary="Get Lex pipeline execution status",
    )
    def get_lex_pipeline_status(
        pipeline_id: str,
        request: Request,
    ) -> LexPipelineStatusResponse:
        set_authz_resource(
            request,
            tenant_id=getattr(request.state, "tenant_id", None),
            kind="control.lex_status",
        )
        control = _get_control_service(request)
        request_id = ensure_request_id(request)
        return control.get_lex_pipeline_status(pipeline_id, request_id=request_id)

    @router.get(
        "/lex/graph/stats",
        response_model=LexGraphStatsResponse,
        operation_id="get_lex_graph_stats",
        summary="Get Lex knowledge graph statistics",
    )
    def get_lex_graph_stats(
        request: Request,
        output_dir: str = Query(..., min_length=1),
    ) -> LexGraphStatsResponse:
        set_authz_resource(
            request,
            tenant_id=getattr(request.state, "tenant_id", None),
            kind="control.lex_stats",
        )
        control = _get_control_service(request)
        request_id = ensure_request_id(request)
        return control.get_lex_graph_stats(output_dir, request_id=request_id)

    @router.get(
        "/lex/search-profile",
        response_model=LexSearchProfileResponse,
        operation_id="get_lex_search_profile",
        summary="Read the selected Legal fact-generation request snapshot",
        dependencies=[Depends(_SEARCH_LEX_PROFILE_AUTHZ)],
    )
    def get_lex_search_profile(
        request: Request,
        output_dir: str = Query(..., min_length=1),
    ) -> LexSearchProfileResponse:
        set_authz_resource(
            request,
            tenant_id=getattr(request.state, "tenant_id", None),
            kind="control.lex_search",
        )
        control = _get_control_service(request)
        request_id = ensure_request_id(request)
        return control.get_lex_search_profile(output_dir, request_id=request_id)

    @router.post(
        "/lex/search",
        response_model=LexSearchResponse,
        operation_id="search_lex_graph",
        summary="Search Lex knowledge graph facts",
        dependencies=[Depends(_SEARCH_LEX_AUTHZ)],
    )
    def search_lex_graph(
        body: LexSearchRequest,
        request: Request,
    ) -> LexSearchResponse:
        set_authz_resource(
            request,
            tenant_id=getattr(request.state, "tenant_id", None),
            kind="control.lex_search",
        )
        control = _get_control_service(request)
        request_id = ensure_request_id(request)
        return control.search_lex_graph(body, request_id=request_id)


__all__ = ["router"]
