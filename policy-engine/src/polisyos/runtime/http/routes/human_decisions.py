"""Run-bound accountable human-decision routes."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Annotated, Any, NoReturn, cast

from anyio import to_thread
from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import ArtifactID, ArtifactOwnershipError, ArtifactRef
from polisyos.runtime.http.authorization import (
    ActionPermissionVerification,
    BoundActionPermissionVerification,
    ResourceBindingSource,
    ResourceBindingSpec,
    require_action_permission,
)
from polisyos.runtime.http.container import resolve_runtime_access_audit
from polisyos.runtime.http.dependencies import (
    RuntimeApiContext,
    enforce_run_tenant_access,
    ensure_request_id,
    get_human_decision_service,
    get_optional_human_decision_service,
    get_runtime_api_context,
    record_data_access_audit,
    require_access_scope,
    set_authz_resource,
)
from polisyos.runtime.http.errors import conflict, forbidden, not_found, service_unavailable
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.resource_binding import (
    human_decision_create_owner_from_bound_request,
    human_decision_read_owner_from_bound_request,
    human_decision_record_owner_from_bound_request,
    human_decision_recovery_owner_from_bound_request,
)
from polisyos.runtime.http.services.human_decision_contracts import (
    HumanDecisionCreateCommand,
    HumanDecisionCreateResponse,
    HumanDecisionExposureSurface,
    HumanDecisionGateReason,
    HumanDecisionGateResponse,
    HumanDecisionMode,
    HumanDecisionPA2GateInput,
    HumanDecisionPositionEntry,
    HumanDecisionPositionReceipt,
    HumanDecisionPositionSetReadback,
    HumanDecisionProductionGateInput,
    HumanDecisionRecoveryNotEstablished,
    HumanDecisionRecoveryResponse,
    HumanDecisionReviewEffectivenessResponse,
    HumanDecisionSourceKind,
    HumanDecisionWriteContext,
)
from polisyos.runtime.http.services.human_decisions import (
    HumanDecisionExposureDelivery,
    HumanDecisionOperationalResolutionError,
    HumanDecisionPersistenceError,
    HumanDecisionService,
    HumanDecisionUnavailableError,
)
from polisyos.runtime.http.services.review_effectiveness import ReviewEffectivenessService
from polisyos.runtime.http.step_up import StepUpClass, require_step_up
from polisyos.runtime.quality import DecisionAction, HumanDecisionRecord
from polisyos.runtime.quality.problem_framing import (
    FRAMING_REVISION_KIND,
    ProblemFramingRepository,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from fastapi import APIRouter, Depends, Header, Query, Request, Response
    from starlette.types import Message, Receive, Scope, Send

    from polisyos.runtime.http.services.run_index import IndexedRunRecord
else:
    try:  # pragma: no cover - optional runtime dependency
        from fastapi import APIRouter, Depends, Header, Query, Request, Response
    except ModuleNotFoundError:  # pragma: no cover
        APIRouter = cast("Any", None)
        Depends = cast("Any", None)
        Header = cast("Any", None)
        Query = cast("Any", None)
        Request = cast("Any", Any)
        Response = cast("Any", Any)


_SHA256_PATTERN = r"^sha256:[0-9a-f]{64}$"


class HumanDecisionMutationRequest(BaseModel):
    """Strict caller-authored fields; authority and custody fields are forbidden."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_kind: HumanDecisionSourceKind
    source_ref: str | None = Field(default=None, pattern=_SHA256_PATTERN)
    production_packet_ref: str | None = Field(default=None, pattern=_SHA256_PATTERN)
    decision_request_ref: str | None = Field(default=None, min_length=1, max_length=300)
    decision_request_digest: str | None = Field(default=None, pattern=_SHA256_PATTERN)
    basis_ref: str | None = Field(default=None, min_length=1, max_length=300)
    basis_digest: str | None = Field(default=None, pattern=_SHA256_PATTERN)
    principal_binding_ref: str | None = Field(default=None, pattern=_SHA256_PATTERN)
    reviewer_separation_ref: str | None = Field(default=None, pattern=_SHA256_PATTERN)
    presentation_contract_ref: str | None = Field(default=None, pattern=_SHA256_PATTERN)
    action_kind: str | None = Field(
        default=None,
        pattern=r"^[a-z][a-z0-9_.:-]*$",
        max_length=120,
    )
    action: DecisionAction
    decision_mode: HumanDecisionMode
    accountability_statement: str = Field(min_length=1, max_length=500)
    dissent_statement: str = Field(min_length=1, max_length=1_000)
    override_reason: str | None = Field(default=None, min_length=1, max_length=1_000)
    blocking_reason: str | None = Field(default=None, min_length=1, max_length=1_000)

    @model_validator(mode="after")
    def _source_arm(self) -> HumanDecisionMutationRequest:
        if self.source_kind == "agent_action_authority":
            if self.source_ref is None or self.action_kind is None:
                raise ValueError("PA2 decisions require source_ref and action_kind")
            if self.production_packet_ref is not None:
                raise ValueError("PA2 decisions cannot carry a production packet")
        elif self.action_kind is not None:
            raise ValueError("production decisions cannot carry PA2 action_kind")
        return self


class HumanDecisionPositionMutationRequest(BaseModel):
    """Participant position fields, isolated from protected-action selection."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_kind: HumanDecisionSourceKind
    source_ref: str | None = Field(default=None, pattern=_SHA256_PATTERN)
    production_packet_ref: str | None = Field(default=None, pattern=_SHA256_PATTERN)
    decision_request_ref: str = Field(min_length=1, max_length=300)
    decision_request_digest: str = Field(pattern=_SHA256_PATTERN)
    basis_ref: str | None = Field(default=None, min_length=1, max_length=300)
    basis_digest: str | None = Field(default=None, pattern=_SHA256_PATTERN)
    principal_binding_ref: str = Field(pattern=_SHA256_PATTERN)
    reviewer_separation_ref: str = Field(pattern=_SHA256_PATTERN)
    presentation_contract_ref: str = Field(pattern=_SHA256_PATTERN)
    action_kind: str | None = Field(
        default=None,
        pattern=r"^[a-z][a-z0-9_.:-]*$",
        max_length=120,
    )
    framing_revision_ref: ArtifactRef
    framing_frame_id: str = Field(min_length=1, max_length=120)
    framing_scope_ref: str = Field(pattern=_SHA256_PATTERN)
    idempotency_key: str = Field(min_length=1, max_length=256)
    ordered_positions: tuple[HumanDecisionPositionEntry, ...] = Field(min_length=1, max_length=40)

    @model_validator(mode="after")
    def _source_arm(self) -> HumanDecisionPositionMutationRequest:
        if self.source_kind == "agent_action_authority":
            if self.source_ref is None or self.action_kind is None:
                raise ValueError("PA2 positions require source_ref and action_kind")
            if self.production_packet_ref is not None:
                raise ValueError("PA2 positions cannot carry a production packet")
        elif self.action_kind is not None:
            raise ValueError("production positions cannot carry PA2 action_kind")
        if self.idempotency_key != self.idempotency_key.strip():
            raise ValueError("human-decision position idempotency key must be canonical")
        return self


_GATE_AUTHZ = require_action_permission(
    RuntimePermission.RUNS_REVIEW,
    ResourceBindingSpec(
        source=ResourceBindingSource.OWNED_EXISTING_PATH,
        resource_kind="runtime.run.human_decision_gate",
        path_parameter="run_id",
        query_selector_parameters=("source_kind",),
        allow_empty_body=True,
    ),
)
_RECOVERY_AUTHZ = require_action_permission(
    RuntimePermission.RUNS_REVIEW,
    ResourceBindingSpec(
        source=ResourceBindingSource.OWNED_EXISTING_PATH,
        resource_kind="runtime.run.human_decision_recovery",
        path_parameter="run_id",
        allow_empty_body=False,
    ),
)

_RECORD_AUTHZ = require_action_permission(
    RuntimePermission.RUNS_REVIEW,
    ResourceBindingSpec(
        source=ResourceBindingSource.OWNED_EXISTING_PATH,
        resource_kind="runtime.run.human_decision_record",
        path_parameter="run_id",
        query_selector_parameters=("record_ref",),
        allow_empty_body=True,
    ),
)
_REVIEW_EFFECTIVENESS_AUTHZ = require_action_permission(
    RuntimePermission.RUNS_REVIEW,
    ResourceBindingSpec(
        source=ResourceBindingSource.OWNED_EXISTING_PATH,
        resource_kind="runtime.run.human_decision_review_effectiveness",
        path_parameter="run_id",
        allow_empty_body=True,
    ),
)
_EVIDENCE_AUTHZ = require_action_permission(
    RuntimePermission.RUNS_REVIEW,
    ResourceBindingSpec(
        source=ResourceBindingSource.OWNED_EXISTING_PATH,
        resource_kind="runtime.run.human_decision_evidence",
        path_parameter="run_id",
        path_selector_parameters=("artifact_id",),
        allow_empty_body=True,
    ),
)
_CREATE_AUTHZ = require_action_permission(
    RuntimePermission.RUNS_HUMAN_DECISIONS_CREATE,
    ResourceBindingSpec(
        source=ResourceBindingSource.OWNED_EXISTING_PATH,
        resource_kind="runtime.run.human_decision",
        path_parameter="run_id",
    ),
)
_CREATE_STEP_UP = require_step_up(StepUpClass.HUMAN_DECISION)
_POSITION_READ_AUTHZ = require_action_permission(
    RuntimePermission.RUNS_REVIEW,
    ResourceBindingSpec(
        source=ResourceBindingSource.OWNED_EXISTING_PATH,
        resource_kind="runtime.run.human_decision_positions",
        path_parameter="run_id",
        query_selector_parameters=(
            "case_id",
            "framing_revision_id",
            "manifest_profile_sha256",
            "framing_frame_id",
            "framing_scope_ref",
        ),
        allow_empty_body=True,
    ),
)
_RuntimeContextDependency = Annotated[
    RuntimeApiContext,
    Depends(get_runtime_api_context),
]
_HumanDecisionServiceDependency = Annotated[
    HumanDecisionService,
    Depends(get_human_decision_service),
]
_OptionalHumanDecisionServiceDependency = Annotated[
    HumanDecisionService | None,
    Depends(get_optional_human_decision_service),
]


class _ExactExposureResponse(Response):
    """Complete the audit receipt only after the exact final body was accepted."""

    def __init__(
        self,
        delivery: HumanDecisionExposureDelivery,
        *,
        service: HumanDecisionService,
    ) -> None:
        prepared = service.prepare_exposure_audit_event(delivery)
        super().__init__(
            content=delivery.content,
            status_code=200,
            media_type=delivery.media_type,
            headers={
                "Cache-Control": "no-store",
                "Content-Encoding": "identity",
                "ETag": f'"{delivery.artifact_ref}"',
                "X-Content-Type-Options": "nosniff",
                "X-PolicyOS-Exposure-Session": delivery.session_ref,
            },
        )
        self._service = service
        self._reserved = prepared
        self._expected_content = delivery.content

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        completed = False
        body_frames = 0

        async def _send(message: Message) -> None:
            nonlocal body_frames, completed
            if message.get("type") == "http.response.body":
                body_frames += 1
                body = message.get("body", b"")
                if (
                    body_frames != 1
                    or bool(message.get("more_body", False))
                    or type(body) is not bytes
                    or body != self._expected_content
                ):
                    raise RuntimeError("exposure response must emit one exact terminal body frame")
            await send(message)
            if message.get("type") == "http.response.body" and not bool(
                message.get("more_body", False)
            ):
                if completed:
                    raise RuntimeError("exposure response completed more than once")
                completed = True
                await to_thread.run_sync(
                    partial(self._service.complete_exposure_audit_event, self._reserved)
                )

        await super().__call__(scope, receive, _send)


def _action_proof(
    request: Request,
    dependency: Callable[
        [Request],
        ActionPermissionVerification | BoundActionPermissionVerification,
    ],
) -> ActionPermissionVerification | BoundActionPermissionVerification:
    proof = dependency(request)
    if type(proof) not in {
        ActionPermissionVerification,
        BoundActionPermissionVerification,
    }:
        raise forbidden(
            "Human-decision route lacks a verified principal proof",
            code="human_decision_permission_unverified",
        )
    return proof


def _require_run(
    request: Request,
    *,
    ctx: RuntimeApiContext,
    run_id: str,
) -> IndexedRunRecord:
    run = ctx.run_index.get_run(run_id)
    enforce_run_tenant_access(request, ctx=ctx, run=run)
    return run


def _require_human_decision_read_run(
    request: Request,
    *,
    ctx: RuntimeApiContext,
    run_id: str,
    resource_kind: str,
    selector_name: str,
    selector_value: str,
) -> IndexedRunRecord:
    """Reopen the exact post-authorization run owner for a gate or evidence read."""
    run = human_decision_read_owner_from_bound_request(
        request,
        ctx=ctx,
        run_id=run_id,
        resource_kind=resource_kind,
        selector_name=selector_name,
        selector_value=selector_value,
    )
    if run is None:
        return _require_run(request, ctx=ctx, run_id=run_id)
    enforce_run_tenant_access(request, ctx=ctx, run=run)
    return run


def _run_tenant_id(run: IndexedRunRecord) -> str:
    """Return the tenant already admitted by `_require_run`, or fail closed."""
    tenant_id = run.details.tenant_id
    if not isinstance(tenant_id, str) or not tenant_id:
        raise service_unavailable(
            "The run lacks a tenant binding",
            code="human_decision_run_tenant_unbound",
        )
    return tenant_id


def _gate_input(
    *,
    source_kind: HumanDecisionSourceKind,
    tenant_id: str,
    run_id: str,
    source_ref: str | None,
    production_packet_ref: str | None,
    decision_request_ref: str | None,
    decision_request_digest: str | None,
    basis_ref: str | None,
    principal_binding_ref: str | None,
    reviewer_separation_ref: str | None,
    presentation_contract_ref: str | None,
    exposure_session_ref: str | None,
    basis_digest: str | None,
    action_kind: str | None,
) -> HumanDecisionPA2GateInput | HumanDecisionProductionGateInput:
    if source_kind == "agent_action_authority":
        if source_ref is None or action_kind is None:
            raise conflict(
                "PA2 gate requires exact source_ref and action_kind",
                code="DS9-DECISION-SOURCE-INVALID",
            )
        return HumanDecisionPA2GateInput(
            source_kind=source_kind,
            source_ref=source_ref,
            action_kind=action_kind,
            tenant_id=tenant_id,
            run_id=run_id,
            decision_request_ref=decision_request_ref,
            decision_request_digest=decision_request_digest,
            basis_ref=basis_ref,
            principal_binding_ref=principal_binding_ref,
            reviewer_separation_ref=reviewer_separation_ref,
            presentation_contract_ref=presentation_contract_ref,
            exposure_session_ref=exposure_session_ref,
            basis_digest=basis_digest,
        )
    return HumanDecisionProductionGateInput(
        source_kind=source_kind,
        source_ref=source_ref,
        production_packet_ref=production_packet_ref,
        tenant_id=tenant_id,
        run_id=run_id,
        decision_request_ref=decision_request_ref,
        decision_request_digest=decision_request_digest,
        basis_ref=basis_ref,
        principal_binding_ref=principal_binding_ref,
        reviewer_separation_ref=reviewer_separation_ref,
        presentation_contract_ref=presentation_contract_ref,
        exposure_session_ref=exposure_session_ref,
        basis_digest=basis_digest,
    )


def _submission_command(
    body: HumanDecisionMutationRequest,
    *,
    tenant_id: str,
    run_id: str,
    exposure_session_ref: str,
) -> HumanDecisionCreateCommand:
    """Derive both operation commands from the same strict consumed DTO."""
    gate_input = _gate_input(
        source_kind=body.source_kind,
        tenant_id=tenant_id,
        run_id=run_id,
        source_ref=body.source_ref,
        production_packet_ref=body.production_packet_ref,
        decision_request_ref=body.decision_request_ref,
        decision_request_digest=body.decision_request_digest,
        basis_ref=body.basis_ref,
        principal_binding_ref=body.principal_binding_ref,
        reviewer_separation_ref=body.reviewer_separation_ref,
        presentation_contract_ref=body.presentation_contract_ref,
        exposure_session_ref=exposure_session_ref,
        basis_digest=body.basis_digest,
        action_kind=body.action_kind,
    )
    return HumanDecisionCreateCommand(
        gate_input=gate_input,
        decision_action=body.action,
        decision_mode=body.decision_mode,
        accountability_statement=body.accountability_statement,
        dissent_statement=body.dissent_statement,
        override_reason=body.override_reason,
        blocking_reason=body.blocking_reason,
    )


def _raise_unavailable(exc: HumanDecisionUnavailableError) -> NoReturn:
    reason = exc.gate.reasons[0] if exc.gate.reasons else None
    raise conflict(
        reason.message if reason is not None else "Human-decision gate is unavailable",
        code=reason.code if reason is not None else f"human_decision_{exc.gate.status}",
    ) from exc


def _build_router() -> APIRouter:
    if APIRouter is None:  # pragma: no cover - runtime dependency guard
        raise RuntimeError("runtime HTTP routes require FastAPI to be installed")
    return APIRouter(prefix="/api/v1/runs", tags=["human-decisions"])


router = _build_router()

if router is not None:

    @router.get(
        "/{run_id}/human-decision-gate",
        response_model=HumanDecisionGateResponse,
        operation_id="get_run_human_decision_gate",
        dependencies=[Depends(_GATE_AUTHZ)],
    )
    def get_run_human_decision_gate(
        run_id: str,
        request: Request,
        ctx: _RuntimeContextDependency,
        service: _OptionalHumanDecisionServiceDependency,
        source_kind: Annotated[HumanDecisionSourceKind, Query()],
        source_ref: Annotated[str | None, Query(pattern=_SHA256_PATTERN)] = None,
        production_packet_ref: Annotated[
            str | None,
            Query(pattern=_SHA256_PATTERN),
        ] = None,
        decision_request_ref: Annotated[str | None, Query()] = None,
        principal_binding_ref: Annotated[
            str | None,
            Query(pattern=_SHA256_PATTERN),
        ] = None,
        reviewer_separation_ref: Annotated[
            str | None,
            Query(pattern=_SHA256_PATTERN),
        ] = None,
        presentation_contract_ref: Annotated[
            str | None,
            Query(pattern=_SHA256_PATTERN),
        ] = None,
        exposure_session_ref: Annotated[
            str | None,
            Query(pattern=_SHA256_PATTERN),
        ] = None,
        basis_digest: Annotated[str | None, Query(pattern=_SHA256_PATTERN)] = None,
        action_kind: Annotated[
            str | None,
            Query(pattern=r"^[a-z][a-z0-9_.:-]*$"),
        ] = None,
    ) -> HumanDecisionGateResponse:
        run = _require_human_decision_read_run(
            request,
            ctx=ctx,
            run_id=run_id,
            resource_kind="runtime.run.human_decision_gate",
            selector_name="source_kind",
            selector_value=source_kind,
        )
        tenant_id = _run_tenant_id(run)
        set_authz_resource(
            request,
            tenant_id=tenant_id,
            kind="runtime.run.human_decision_gate",
            artifact_id=run_id,
        )
        proof = _action_proof(request, _GATE_AUTHZ)
        gate_input = _gate_input(
            source_kind=source_kind,
            tenant_id=tenant_id,
            run_id=run_id,
            source_ref=source_ref,
            production_packet_ref=production_packet_ref,
            decision_request_ref=decision_request_ref,
            decision_request_digest=None,
            basis_ref=source_ref if source_kind == "production_approval" else None,
            principal_binding_ref=principal_binding_ref,
            reviewer_separation_ref=reviewer_separation_ref,
            presentation_contract_ref=presentation_contract_ref,
            exposure_session_ref=exposure_session_ref,
            basis_digest=basis_digest,
            action_kind=action_kind,
        )
        if service is None:
            reason = HumanDecisionGateReason(
                code="DS9-DECISION-PRODUCER-MISSING",
                message="The deployment human-decision producer is unavailable.",
                status="producer_missing",
            )
            record_data_access_audit(
                request,
                resource_id=run_id,
                resource_kind="runtime.run.human_decision_gate",
                tenant_id=tenant_id,
                outcome="human_decision_gate_producer_missing",
            )
            return HumanDecisionGateResponse(
                operational_authority=False,
                status="producer_missing",
                reasons=(reason,),
                reason_codes=(reason.code,),
                source_kind=source_kind,
                source_ref=source_ref,
                tenant_id=tenant_id,
                run_id=run_id,
                decision_request_ref=decision_request_ref,
                decision_request_digest=None,
                governed_action_key=None,
                decision_request=None,
                mandate=None,
                exposure=HumanDecisionExposureSurface(
                    exposure_session_ref=None,
                    required_artifact_digests=(),
                    completed_artifact_digests=(),
                ),
                contestability=None,
                resolved_at=datetime.now(UTC),
                verifier_epoch="producer-missing",
            )
        initial = service.resolve_gate(gate_input, bound_permission=proof)
        if {reason.code for reason in initial.reasons} == {"DS9-EXPOSURE-SESSION-PRODUCER-MISSING"}:
            try:
                issued = service.issue_exposure_session(
                    gate_input,
                    bound_permission=proof,
                )
            except HumanDecisionUnavailableError as exc:
                _raise_unavailable(exc)
            except HumanDecisionPersistenceError as exc:
                raise service_unavailable(
                    "Human-decision exposure session could not be custodied",
                    code="human_decision_exposure_session_nonreceipt",
                ) from exc
            gate_input = gate_input.model_copy(update={"exposure_session_ref": issued.session_ref})
        surface = service.resolve_gate_response(
            gate_input,
            bound_permission=proof,
        )
        record_data_access_audit(
            request,
            resource_id=run_id,
            resource_kind="runtime.run.human_decision_gate",
            tenant_id=tenant_id,
            outcome="human_decision_gate_resolved",
        )
        return surface

    @router.post(
        "/{run_id}/human-decisions",
        response_model=HumanDecisionCreateResponse,
        status_code=201,
        operation_id="create_run_human_decision",
        dependencies=[Depends(_CREATE_AUTHZ), Depends(_CREATE_STEP_UP)],
    )
    def create_run_human_decision(
        run_id: str,
        body: HumanDecisionMutationRequest,
        exposure_session_ref: Annotated[
            str,
            Header(
                alias="X-PolicyOS-Human-Decision-Exposure",
                pattern=_SHA256_PATTERN,
            ),
        ],
        request: Request,
        ctx: _RuntimeContextDependency,
        service: _HumanDecisionServiceDependency,
    ) -> HumanDecisionCreateResponse:
        bound_context, run = human_decision_create_owner_from_bound_request(
            request,
            ctx=ctx,
            run_id=run_id,
        )
        if run is None:
            run = _require_run(request, ctx=ctx, run_id=run_id)
        else:
            enforce_run_tenant_access(request, ctx=ctx, run=run)
        tenant_id = _run_tenant_id(run)
        set_authz_resource(
            request,
            tenant_id=tenant_id,
            kind="runtime.run.human_decision",
            artifact_id=run_id,
        )
        proof = _action_proof(request, _CREATE_AUTHZ)
        if type(proof) is not BoundActionPermissionVerification:
            raise forbidden(
                "Human-decision mutation lacks its frozen pre-OPA resource",
                code="authorization_binding_context_missing",
            )
        bound_body = bound_context.get("body")
        bound_exposure_session_ref = bound_context.get("exposure_session_ref")
        if (
            not isinstance(bound_body, dict)
            or HumanDecisionMutationRequest.model_validate(bound_body) != body
            or bound_exposure_session_ref != exposure_session_ref
        ):
            raise forbidden(
                "Human-decision body changed after authorization",
                code="authorization_binding_context_mismatch",
            )
        command = _submission_command(
            body,
            tenant_id=tenant_id,
            run_id=run_id,
            exposure_session_ref=bound_exposure_session_ref,
        )
        scope = require_access_scope(request)
        request_id = ensure_request_id(request)
        owner = scope.user_sub or scope.spiffe_id
        try:
            receipt = service.create_record(
                command,
                bound_permission=proof,
                write_context=HumanDecisionWriteContext(
                    tenant_id=tenant_id,
                    cell_id=run.details.cell_id,
                    run_id=run_id,
                    job_id=f"human-decision-http-{request_id}",
                    trace_id=str(getattr(request.state, "trace_id", None) or f"trace-{request_id}"),
                    span_id=str(getattr(request.state, "span_id", None) or f"span-{request_id}"),
                    parent_span_id=None,
                    owner=owner,
                    requested_execution_profile="governed",
                    effective_execution_profile="governed",
                    effective_mode_ref="runtime://human-decision/http",
                ),
            )
        except HumanDecisionUnavailableError as exc:
            _raise_unavailable(exc)
        except HumanDecisionOperationalResolutionError as exc:
            raise conflict(
                "Human-decision operational authority is not current",
                code=exc.code,
            ) from exc
        except HumanDecisionPersistenceError as exc:
            raise service_unavailable(
                "Human-decision custody did not complete",
                code="human_decision_custody_nonreceipt",
            ) from exc
        record_data_access_audit(
            request,
            resource_id=receipt.record_ref,
            tenant_id=tenant_id,
            outcome="human_decision_record_created",
            metadata={"run_id": run_id},
        )
        return HumanDecisionCreateResponse(
            run_id=run_id,
            record_ref=receipt.record_ref,
            record_digest=receipt.record_digest,
            record=receipt.record,
            durable_event_id=receipt.durable_event_id,
            reservation_id=receipt.reservation_id,
            reservation_version=receipt.reservation_version,
        )

    @router.post(
        "/{run_id}/human-decision-positions",
        response_model=HumanDecisionPositionReceipt,
        status_code=201,
        operation_id="create_run_human_decision_position",
        dependencies=[Depends(_CREATE_AUTHZ), Depends(_CREATE_STEP_UP)],
    )
    def create_run_human_decision_position(
        run_id: str,
        body: HumanDecisionPositionMutationRequest,
        exposure_session_ref: Annotated[
            str,
            Header(
                alias="X-PolicyOS-Human-Decision-Exposure",
                pattern=_SHA256_PATTERN,
            ),
        ],
        request: Request,
        ctx: _RuntimeContextDependency,
        service: _HumanDecisionServiceDependency,
    ) -> HumanDecisionPositionReceipt:
        """Record a participant position without selecting a protected action."""

        bound_context, run = human_decision_create_owner_from_bound_request(
            request,
            ctx=ctx,
            run_id=run_id,
        )
        if run is None:
            run = _require_run(request, ctx=ctx, run_id=run_id)
        else:
            enforce_run_tenant_access(request, ctx=ctx, run=run)
        tenant_id = _run_tenant_id(run)
        cell_id = run.details.cell_id
        if not isinstance(cell_id, str) or not cell_id:
            raise service_unavailable(
                "The run lacks a framing scope binding",
                code="human_decision_position_scope_unbound",
            )
        set_authz_resource(
            request,
            tenant_id=tenant_id,
            kind="runtime.run.human_decision_position",
            artifact_id=run_id,
        )
        proof = _action_proof(request, _CREATE_AUTHZ)
        if type(proof) is not BoundActionPermissionVerification:
            raise forbidden(
                "Human-decision position lacks its frozen pre-policy resource",
                code="authorization_binding_context_missing",
            )
        bound_body = bound_context.get("body")
        bound_exposure_session_ref = bound_context.get("exposure_session_ref")
        if (
            not isinstance(bound_body, dict)
            or HumanDecisionPositionMutationRequest.model_validate(bound_body) != body
            or bound_exposure_session_ref != exposure_session_ref
        ):
            raise forbidden(
                "Human-decision position changed after authorization",
                code="authorization_binding_context_mismatch",
            )
        scope = require_access_scope(request)
        actor_subject = scope.user_sub or scope.spiffe_id
        if not isinstance(actor_subject, str) or not actor_subject:
            raise forbidden(
                "Human-decision position lacks an authenticated subject",
                code="human_decision_permission_unverified",
            )
        try:
            framing_readback = ProblemFramingRepository(ctx.store).read_for_actor(
                body.framing_revision_ref,
                tenant_id=tenant_id,
                cell_id=cell_id,
                actor_subject=actor_subject,
            )
        except (ArtifactOwnershipError, FileNotFoundError) as exc:
            raise not_found(
                "The selected framing revision is unavailable.",
                code="human_decision_position_framing_unavailable",
            ) from exc
        except ValueError as exc:
            raise conflict(
                "The selected framing revision could not be verified.",
                code="human_decision_position_framing_invalid",
            ) from exc
        if framing_readback.frame_scope_refs.get(body.framing_frame_id) != body.framing_scope_ref:
            raise conflict(
                "The selected framing scope changed after submission.",
                code="human_decision_position_scope_mismatch",
            )
        gate_input = _gate_input(
            source_kind=body.source_kind,
            tenant_id=tenant_id,
            run_id=run_id,
            source_ref=body.source_ref,
            production_packet_ref=body.production_packet_ref,
            decision_request_ref=body.decision_request_ref,
            decision_request_digest=body.decision_request_digest,
            basis_ref=body.basis_ref,
            principal_binding_ref=body.principal_binding_ref,
            reviewer_separation_ref=body.reviewer_separation_ref,
            presentation_contract_ref=body.presentation_contract_ref,
            exposure_session_ref=exposure_session_ref,
            basis_digest=body.basis_digest,
            action_kind=body.action_kind,
        )
        request_id = ensure_request_id(request)
        owner = scope.user_sub or scope.spiffe_id
        try:
            receipt = service.create_position(
                gate_input,
                framing_readback=framing_readback,
                ordered_positions=body.ordered_positions,
                idempotency_key=body.idempotency_key,
                bound_permission=proof,
                write_context=HumanDecisionWriteContext(
                    tenant_id=tenant_id,
                    cell_id=cell_id,
                    run_id=run_id,
                    job_id=f"human-position-http-{request_id}",
                    trace_id=str(getattr(request.state, "trace_id", None) or f"trace-{request_id}"),
                    span_id=str(getattr(request.state, "span_id", None) or f"span-{request_id}"),
                    parent_span_id=None,
                    owner=owner,
                    requested_execution_profile="governed",
                    effective_execution_profile="governed",
                    effective_mode_ref="runtime://human-decision/position",
                ),
            )
        except HumanDecisionUnavailableError as exc:
            _raise_unavailable(exc)
        except HumanDecisionOperationalResolutionError as exc:
            raise conflict(
                "The participant position could not be bound to current case scope.",
                code=exc.code,
            ) from exc
        except HumanDecisionPersistenceError as exc:
            raise service_unavailable(
                "Participant position custody did not complete",
                code="human_decision_position_nonreceipt",
            ) from exc
        record_data_access_audit(
            request,
            resource_id=receipt.record_ref,
            tenant_id=tenant_id,
            outcome="human_decision_position_recorded",
            metadata={"run_id": run_id, "case_id": receipt.record.case_id},
        )
        return receipt

    @router.get(
        "/{run_id}/human-decision-positions",
        response_model=HumanDecisionPositionSetReadback,
        operation_id="get_run_human_decision_positions",
        dependencies=[Depends(_POSITION_READ_AUTHZ)],
    )
    def get_run_human_decision_positions(
        run_id: str,
        request: Request,
        ctx: _RuntimeContextDependency,
        service: _HumanDecisionServiceDependency,
        case_id: Annotated[str, Query(min_length=1, max_length=200)],
        framing_revision_id: Annotated[str, Query(pattern=_SHA256_PATTERN)],
        manifest_profile_sha256: Annotated[str, Query(pattern=_SHA256_PATTERN)],
        framing_frame_id: Annotated[str, Query(min_length=1, max_length=120)],
        framing_scope_ref: Annotated[str, Query(pattern=_SHA256_PATTERN)],
    ) -> HumanDecisionPositionSetReadback:
        """Read every verified position summary while withholding participant text."""

        run = _require_run(request, ctx=ctx, run_id=run_id)
        tenant_id = _run_tenant_id(run)
        cell_id = run.details.cell_id
        if not isinstance(cell_id, str) or not cell_id:
            raise service_unavailable(
                "The run lacks a framing scope binding",
                code="human_decision_position_scope_unbound",
            )
        set_authz_resource(
            request,
            tenant_id=tenant_id,
            kind="runtime.run.human_decision_positions",
            artifact_id=run_id,
        )
        proof = _action_proof(request, _POSITION_READ_AUTHZ)
        expected_selectors = tuple(
            sorted(
                (
                    ("run_id", json.dumps(run_id, ensure_ascii=False, separators=(",", ":"))),
                    ("case_id", json.dumps(case_id, ensure_ascii=False, separators=(",", ":"))),
                    (
                        "framing_revision_id",
                        json.dumps(
                            framing_revision_id,
                            ensure_ascii=False,
                            separators=(",", ":"),
                        ),
                    ),
                    (
                        "manifest_profile_sha256",
                        json.dumps(
                            manifest_profile_sha256,
                            ensure_ascii=False,
                            separators=(",", ":"),
                        ),
                    ),
                    (
                        "framing_frame_id",
                        json.dumps(framing_frame_id, ensure_ascii=False, separators=(",", ":")),
                    ),
                    (
                        "framing_scope_ref",
                        json.dumps(framing_scope_ref, ensure_ascii=False, separators=(",", ":")),
                    ),
                )
            )
        )
        if type(proof) is not BoundActionPermissionVerification:
            raise forbidden(
                "Human-decision position read lacks a bound principal proof",
                code="authorization_binding_context_missing",
            )
        if proof.bound_resource.canonical_selectors != expected_selectors:
            raise forbidden(
                "Human-decision position read selectors changed after authorization",
                code="authorization_binding_context_mismatch",
            )
        revision_ref = ArtifactRef(
            artifact_id=ArtifactID.model_validate(framing_revision_id),
            kind=FRAMING_REVISION_KIND,
            media_type="application/json",
            manifest_profile_sha256=manifest_profile_sha256,
        )
        scope = require_access_scope(request)
        actor_subject = scope.user_sub or scope.spiffe_id
        if not isinstance(actor_subject, str) or not actor_subject:
            raise forbidden(
                "Human-decision position read lacks an authenticated subject",
                code="human_decision_permission_unverified",
            )
        try:
            framing_readback = ProblemFramingRepository(ctx.store).read_for_actor(
                revision_ref,
                tenant_id=tenant_id,
                cell_id=cell_id,
                actor_subject=actor_subject,
            )
        except (ArtifactOwnershipError, FileNotFoundError) as exc:
            raise not_found(
                "The selected framing revision is unavailable.",
                code="human_decision_position_framing_unavailable",
            ) from exc
        except ValueError as exc:
            raise conflict(
                "The selected framing revision could not be verified.",
                code="human_decision_position_framing_invalid",
            ) from exc
        try:
            result = service.read_position_set(
                tenant_id=tenant_id,
                cell_id=cell_id,
                run_id=run_id,
                case_id=case_id,
                framing_frame_id=framing_frame_id,
                framing_scope_ref=framing_scope_ref,
                framing_readback=framing_readback,
            )
        except HumanDecisionOperationalResolutionError as exc:
            raise conflict(
                "The participant-position readback is not established for this scope.",
                code=exc.code,
            ) from exc
        record_data_access_audit(
            request,
            resource_id=framing_revision_id,
            tenant_id=tenant_id,
            outcome="human_decision_position_set_read",
            metadata={"run_id": run_id, "case_id": case_id},
        )
        return result

    @router.post(
        "/{run_id}/human-decisions/recovery",
        response_model=HumanDecisionRecoveryResponse,
        operation_id="recover_run_human_decision_receipt",
        dependencies=[Depends(_RECOVERY_AUTHZ)],
        responses={
            200: {
                "content": {
                    "application/json": {
                        "example": HumanDecisionRecoveryNotEstablished(
                            tenant_id="tenant-example",
                            run_id="run-example",
                            reason_code="DS9-RECOVERY-RECEIPT-NOT-ESTABLISHED",
                        ).model_dump(mode="json")
                    }
                }
            }
        },
    )
    def recover_run_human_decision_receipt(
        run_id: str,
        body: HumanDecisionMutationRequest,
        exposure_session_ref: Annotated[
            str, Header(alias="X-PolicyOS-Human-Decision-Exposure", pattern=_SHA256_PATTERN)
        ],
        request: Request,
        ctx: _RuntimeContextDependency,
        service: _HumanDecisionServiceDependency,
    ) -> HumanDecisionRecoveryResponse:
        """Poll historical custody using the original submission, without issuing again."""
        bound_context, run = human_decision_recovery_owner_from_bound_request(
            request, ctx=ctx, run_id=run_id
        )
        if run is None:
            run = _require_run(request, ctx=ctx, run_id=run_id)
        else:
            enforce_run_tenant_access(request, ctx=ctx, run=run)
        tenant_id = _run_tenant_id(run)
        set_authz_resource(
            request,
            tenant_id=tenant_id,
            kind="runtime.run.human_decision_recovery",
            artifact_id=run_id,
        )
        proof = _action_proof(request, _RECOVERY_AUTHZ)
        frozen_body = bound_context.get("body")
        if (
            type(proof) is not BoundActionPermissionVerification
            or not isinstance(frozen_body, dict)
            or HumanDecisionMutationRequest.model_validate(frozen_body) != body
            or bound_context.get("exposure_session_ref") != exposure_session_ref
        ):
            raise forbidden(
                "Recovery submission changed after authorization",
                code="authorization_binding_context_mismatch",
            )
        try:
            result = service.recover_record(
                _submission_command(
                    body,
                    tenant_id=tenant_id,
                    run_id=run_id,
                    exposure_session_ref=exposure_session_ref,
                ),
                bound_permission=proof,
                cell_id=run.details.cell_id,
            )
        except HumanDecisionOperationalResolutionError as exc:
            if exc.code in {"DS9-RECOVERY-SUBJECT-MISMATCH", "DS9-DECISION-PERMISSION-UNVERIFIED"}:
                raise forbidden(
                    "Recovery is not bound to this authenticated principal", code=exc.code
                ) from exc
            raise conflict(
                "Human-decision recovery could not be established", code=exc.code
            ) from exc
        record_data_access_audit(
            request,
            resource_id=run_id,
            tenant_id=tenant_id,
            outcome=f"human_decision_recovery_{result.status}",
        )
        return result

    @router.get(
        "/{run_id}/human-decisions",
        response_model=HumanDecisionRecord,
        operation_id="get_run_human_decision_record",
        dependencies=[Depends(_RECORD_AUTHZ)],
    )
    def get_run_human_decision_record(
        run_id: str,
        request: Request,
        record_ref: Annotated[str, Query(pattern=_SHA256_PATTERN)],
        ctx: _RuntimeContextDependency,
        service: _HumanDecisionServiceDependency,
        manifest_profile_sha256: Annotated[str | None, Query(pattern=_SHA256_PATTERN)] = None,
    ) -> HumanDecisionRecord:
        run, selected_ref = human_decision_record_owner_from_bound_request(
            request,
            ctx=ctx,
            run_id=run_id,
            record_ref=record_ref,
            manifest_profile_sha256=manifest_profile_sha256,
        )
        if run is None:
            run = _require_run(request, ctx=ctx, run_id=run_id)
        else:
            enforce_run_tenant_access(request, ctx=ctx, run=run)
        tenant_id = _run_tenant_id(run)
        set_authz_resource(
            request,
            tenant_id=tenant_id,
            kind="runtime.run.human_decision_record",
            artifact_id=record_ref,
        )
        _ = _action_proof(request, _RECORD_AUTHZ)
        try:
            record = service.read_record(
                selected_ref,
                tenant_id=tenant_id,
                run_id=run_id,
            )
        except HumanDecisionOperationalResolutionError as exc:
            raise conflict(
                "Human-decision record is not a current custodied v2 record",
                code=exc.code,
            ) from exc
        record_data_access_audit(
            request,
            resource_id=record_ref,
            tenant_id=tenant_id,
            outcome="human_decision_record_read",
        )
        return record

    @router.get(
        "/{run_id}/human-decisions/review-effectiveness",
        response_model=HumanDecisionReviewEffectivenessResponse,
        operation_id="get_run_human_decision_review_effectiveness",
        dependencies=[Depends(_REVIEW_EFFECTIVENESS_AUTHZ)],
    )
    def get_run_human_decision_review_effectiveness(
        run_id: str,
        request: Request,
        ctx: _RuntimeContextDependency,
        service: _OptionalHumanDecisionServiceDependency,
    ) -> HumanDecisionReviewEffectivenessResponse:
        run = _require_run(request, ctx=ctx, run_id=run_id)
        tenant_id = _run_tenant_id(run)
        set_authz_resource(
            request,
            tenant_id=tenant_id,
            kind="runtime.run.human_decision_review_effectiveness",
            artifact_id=run_id,
        )
        _ = _action_proof(request, _REVIEW_EFFECTIVENESS_AUTHZ)
        trail = resolve_runtime_access_audit(request)
        if trail is None:
            raise service_unavailable(
                "Review-effectiveness projection lacks the existing access trail",
                code="review_effectiveness_producer_missing",
            )
        projection = ReviewEffectivenessService(
            trail=trail,
            human_decisions=service,
        ).for_run(
            tenant_id=tenant_id,
            run_id=run_id,
        )
        record_data_access_audit(
            request,
            resource_id=run_id,
            tenant_id=tenant_id,
            outcome="human_decision_review_effectiveness_read",
            metadata={"run_id": run_id},
        )
        return projection

    @router.get(
        "/{run_id}/human-decision-evidence/{artifact_id}/content",
        response_class=Response,
        operation_id="get_run_human_decision_evidence_content",
        dependencies=[Depends(_EVIDENCE_AUTHZ)],
        responses={
            200: {
                "description": (
                    "Exact verified artifact bytes in their manifest-selected media type."
                ),
                "headers": {
                    "Cache-Control": {
                        "description": "Forbid storage of human-decision evidence bytes.",
                        "schema": {"type": "string", "enum": ["no-store"]},
                    },
                    "Content-Encoding": {
                        "description": "Preserve exact artifact bytes without transformation.",
                        "schema": {"type": "string", "enum": ["identity"]},
                    },
                    "ETag": {
                        "description": "Quoted exact CAS ref of the delivered artifact.",
                        "schema": {
                            "type": "string",
                            "pattern": '^"sha256:[0-9a-f]{64}"$',
                        },
                    },
                    "X-Content-Type-Options": {
                        "description": "Prevent media-type sniffing.",
                        "schema": {"type": "string", "enum": ["nosniff"]},
                    },
                    "X-PolicyOS-Exposure-Session": {
                        "description": "Exact custody-signed exposure-session CAS ref.",
                        "schema": {"type": "string", "pattern": _SHA256_PATTERN},
                    },
                },
                "content": {
                    "*/*": {
                        "schema": {"type": "string", "format": "binary"},
                    }
                },
            }
        },
    )
    def get_run_human_decision_evidence_content(
        run_id: str,
        artifact_id: str,
        exposure_session_ref: Annotated[
            str,
            Header(
                alias="X-PolicyOS-Human-Decision-Exposure",
                pattern=_SHA256_PATTERN,
            ),
        ],
        request: Request,
        ctx: _RuntimeContextDependency,
        service: _HumanDecisionServiceDependency,
    ) -> Response:
        run = _require_human_decision_read_run(
            request,
            ctx=ctx,
            run_id=run_id,
            resource_kind="runtime.run.human_decision_evidence",
            selector_name="artifact_id",
            selector_value=artifact_id,
        )
        tenant_id = _run_tenant_id(run)
        set_authz_resource(
            request,
            tenant_id=tenant_id,
            kind="runtime.run.human_decision_evidence",
            artifact_id=artifact_id,
        )
        proof = _action_proof(request, _EVIDENCE_AUTHZ)
        try:
            delivery = service.resolve_exposure_delivery(
                tenant_id=tenant_id,
                run_id=run_id,
                session_ref=exposure_session_ref,
                artifact_ref=artifact_id,
                bound_permission=proof,
            )
            response = _ExactExposureResponse(delivery, service=service)
        except HumanDecisionOperationalResolutionError as exc:
            raise conflict(
                "Human-decision evidence delivery is not admitted",
                code=exc.code,
            ) from exc
        except HumanDecisionPersistenceError as exc:
            raise service_unavailable(
                "Human-decision exposure receipt could not be prepared",
                code="human_decision_exposure_nonreceipt",
            ) from exc
        record_data_access_audit(
            request,
            resource_id=artifact_id,
            tenant_id=tenant_id,
            outcome="human_decision_evidence_delivery_prepared",
        )
        return cast("Response", response)


__all__ = ["router"]
