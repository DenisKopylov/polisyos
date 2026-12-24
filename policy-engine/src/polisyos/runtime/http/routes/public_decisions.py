"""Public verification and tenant-bound report or governed-record issuance."""

from __future__ import annotations

import json
from contextlib import suppress
from datetime import UTC, datetime
from ipaddress import ip_address
from sqlite3 import Error as SQLiteError
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict

from polisyos.common.canonical_profile import (
    CanonicalProfileRefusalError,
    require_declared_profile,
)
from polisyos.core import artifacts, canon  # Pydantic resolves the public DTO at runtime.
from polisyos.core.artifacts import ArtifactIntegrityError, read_core_json_artifact
from polisyos.core.security import UserIdentityClaims
from polisyos.runtime.http.authorization import (
    DEPLOYMENT_SERVICE_AUTHORIZATION_SOURCE,
    BoundActionPermissionVerification,
    ResourceBindingSource,
    ResourceBindingSpec,
    require_action_permission,
)
from polisyos.runtime.http.dependencies import (
    RuntimeApiContext,
    enforce_run_tenant_access,
    get_runtime_api_context,
)
from polisyos.runtime.http.errors import (
    CANONICAL_PROFILE_REFUSAL_RESPONSES,
    conflict,
    problem_response,
)
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.resource_binding import BoundAuthorizationResource
from polisyos.runtime.http.security import PUBLIC_DECISION_INDEX_PATH
from polisyos.runtime.http.services.public_decision_verification import (
    PublicDecisionVerificationError,
    PublicDecisionVerificationService,
)
from polisyos.runtime.http.services.public_decision_verification_contracts import (
    PublicDecisionJsonValue,
    PublicDecisionVerificationResponse,
)
from polisyos.runtime.quality import (
    PublicExportRedactionError,
    assert_public_export_official_use_limits,
    build_public_export_bundle,
)
from polisyos.runtime.quality.public_counterexample import (
    CounterexampleParticipant,
    PublicCounterexampleCommand,
    PublicCounterexampleInput,
    PublicCounterexampleReceipt,
    PublicCounterexampleStatus,
    PublicCounterexampleView,
)
from polisyos.scientist.governance.continuous import (
    GovernedPublicIssuanceRefusal,
    GovernedPublicRecordError,
    GovernedPublicRecordProjection,
    GovernedPublicRecordVerificationResponse,
)

router = APIRouter(tags=["public-decisions"])
local_counterexamples_router = APIRouter(tags=["public-decisions"])
_DOCUMENT_MEDIA_TYPE = "application/vnd.polisyos.public-decision+json"
_PUBLIC_READ_HEADERS = {"Cache-Control": "no-store", "Vary": "Accept"}
_COUNTEREXAMPLES = "/api/v1/public-decisions/counterexamples"
_RECEIPT_HEADER = "X-PolicyOS-Counterexample-Receipt"
_COUNTEREXAMPLE_HEADERS = {"Cache-Control": "no-store", "Vary": _RECEIPT_HEADER}
_GPR_QUERY = Annotated[str, Query(pattern=r"^gpr_[A-Za-z0-9_-]{32}$")]
_SUBMIT_COUNTEREXAMPLE = require_action_permission(
    RuntimePermission.PUBLIC_COUNTEREXAMPLES_PARTICIPATE,
    ResourceBindingSpec(
        source=ResourceBindingSource.REQUEST_COMPOSITE,
        resource_kind="runtime.public_counterexample.submit",
        selector_fields=("record_id", "public_document_digest", "candidate"),
        required_selector_fields=("record_id", "public_document_digest", "candidate"),
    ),
)
_READ_COUNTEREXAMPLE = require_action_permission(
    RuntimePermission.PUBLIC_COUNTEREXAMPLES_PARTICIPATE,
    ResourceBindingSpec(
        source=ResourceBindingSource.TENANT_COLLECTION,
        resource_kind="runtime.public_counterexample.read",
        allow_empty_body=True,
    ),
)
_ISSUE_AUTHZ = require_action_permission(
    RuntimePermission.PLATFORM_ADMIN,
    ResourceBindingSpec(
        source=ResourceBindingSource.OWNED_EXISTING_PATH,
        resource_kind="runtime.run.public_verification_record",
        path_parameter="run_id",
        allow_empty_body=True,
    ),
)


class PublicDecisionVerificationIssued(BaseModel):
    """Opaque locator returned only after durable issuance and verifier readback."""

    model_config = ConfigDict(extra="forbid", strict=True)

    record_id: str
    public_path: str
    publication_class: Literal["verification_report_only"] = "verification_report_only"
    promoted_record: Literal[None] = None


class GovernedPublicRecordIssued(BaseModel):
    """Public locator for an independently admitted, retained owner snapshot."""

    model_config = ConfigDict(extra="forbid", strict=True)

    record_id: str
    public_path: str
    publication_class: Literal["governed_public_record"] = "governed_public_record"
    promoted_record: GovernedPublicRecordProjection


class GovernedPublicRecordPrepared(BaseModel):
    """Private review material for a future external institutional signature."""

    model_config = ConfigDict(extra="forbid", strict=True)

    publication_class: Literal["governed_public_record_candidate"] = (
        "governed_public_record_candidate"
    )
    candidate_ref: artifacts.ArtifactRef
    public_document: dict[str, PublicDecisionJsonValue]
    public_document_digest: str


def _service(request: Request) -> PublicDecisionVerificationService:
    return request.app.state.runtime_container.public_decision_verification_service


def _bind_publication_request(
    *,
    request: Request,
    idempotency_key: str,
    authenticated_subject: str,
    authenticated_tenant_id: str,
    decision_id: str,
    publication_class: Literal[
        "verification_report_only",
        "governed_public_record",
        "governed_public_record_candidate",
    ],
    decision_packet_ref: artifacts.ArtifactRef,
    public_document_digest: str,
    candidate_ref: artifacts.ArtifactRef | None = None,
) -> None:
    """Persist the exact authorized HTTP intent before returning or signing."""
    try:
        _service(request).bind_publication_request(
            idempotency_key=idempotency_key,
            authenticated_subject=authenticated_subject,
            authenticated_tenant_id=authenticated_tenant_id,
            decision_id=decision_id,
            publication_class=publication_class,
            decision_packet_ref=decision_packet_ref,
            public_document_digest=public_document_digest,
            candidate_ref=candidate_ref,
        )
    except PublicDecisionVerificationError as exc:
        status_code = 409 if exc.code == "publication_idempotency_conflict" else 422
        if exc.code == "publication_idempotency_storage_unavailable":
            status_code = 503
        raise HTTPException(status_code=status_code, detail=exc.code) from exc


def _local_publication_is_remote(request: Request) -> bool:
    owner = _service(request).governed_owner
    if owner is None or not owner.local_data_only:
        return False
    try:
        return request.client is None or not ip_address(request.client.host).is_loopback
    except ValueError:
        return True


def _public_decision_unavailable(request: Request) -> Response:
    refusal = problem_response(
        status_code=404,
        code="public_decision_unavailable",
        detail="The selected public decision is unavailable.",
        request_id=getattr(request.state, "request_id", None),
        instance=request.url.path,
    )
    refusal.headers.update(_PUBLIC_READ_HEADERS)
    return refusal


def _appointed_participant(
    request: Request,
    proof: BoundActionPermissionVerification,
) -> CounterexampleParticipant:
    claims = getattr(request.state, "user_claims", None)
    if (
        type(proof) is not BoundActionPermissionVerification
        or proof.verification.authorization_source != DEPLOYMENT_SERVICE_AUTHORIZATION_SOURCE
        or not isinstance(claims, UserIdentityClaims)
        or not claims.cell_id
        or claims.is_expired
        or (claims.sub, claims.tenant_id)
        != (proof.verification.subject, proof.verification.tenant_id)
    ):
        raise ValueError("public_counterexample_appointment_unavailable")
    return CounterexampleParticipant(
        issuer=claims.iss.rstrip("/"),
        audience=claims.aud,
        subject=claims.sub,
        tenant_id=claims.tenant_id,
        cell_id=claims.cell_id,
    )


def _counterexample_refusal(request: Request) -> Response:
    result = problem_response(
        status_code=404,
        code="public_counterexample_unavailable",
        detail="The selected public counterexample is unavailable.",
        request_id=getattr(request.state, "request_id", None),
        instance=request.url.path,
    )
    result.headers.update(_COUNTEREXAMPLE_HEADERS)
    return result


def _counterexample_status(receipt: PublicCounterexampleReceipt) -> PublicCounterexampleStatus:
    return PublicCounterexampleStatus.model_validate(receipt.model_dump(exclude={"receipt"}))


@local_counterexamples_router.get(
    _COUNTEREXAMPLES,
    response_model=PublicCounterexampleView | PublicCounterexampleStatus,
    operation_id="read_local_public_counterexample",
    responses={404: {"description": "The selected counterexample is unavailable."}},
)
def read_local_public_counterexample(
    request: Request,
    response: Response,
    record_id: _GPR_QUERY,
    proof: Annotated[BoundActionPermissionVerification, Depends(_READ_COUNTEREXAMPLE)],
    receipt: Annotated[str | None, Header(alias=_RECEIPT_HEADER)] = None,
) -> PublicCounterexampleView | PublicCounterexampleStatus | Response:
    """Read the locally appointed scope or a receipt's current assessment."""
    response.headers.update(_COUNTEREXAMPLE_HEADERS)
    owner = request.app.state.runtime_container.public_counterexample_owner
    if owner is None or _local_publication_is_remote(request):
        return _counterexample_refusal(request)
    try:
        party = _appointed_participant(request, proof)
        result = owner.read_appointed(record_id, party, receipt)
    except (KeyError, OSError, SQLiteError, ValueError):
        return _counterexample_refusal(request)
    if isinstance(result, PublicCounterexampleReceipt):
        return _counterexample_status(result)
    return result


@local_counterexamples_router.post(
    _COUNTEREXAMPLES,
    response_model=PublicCounterexampleStatus,
    status_code=201,
    operation_id="submit_local_public_counterexample",
    responses={
        201: {
            "headers": {
                _RECEIPT_HEADER: {
                    "description": "Secret required to reopen the submitted counterexample.",
                    "schema": {"type": "string"},
                }
            },
        },
        404: {"description": "The selected counterexample or input is unavailable."},
    },
)
def submit_local_public_counterexample(
    request: Request,
    response: Response,
    command: PublicCounterexampleCommand,
    proof: Annotated[BoundActionPermissionVerification, Depends(_SUBMIT_COUNTEREXAMPLE)],
) -> PublicCounterexampleStatus | Response:
    """Retain one bounded candidate from the exact appointed participant."""
    response.headers.update(_COUNTEREXAMPLE_HEADERS)
    owner = request.app.state.runtime_container.public_counterexample_owner
    if owner is None or _local_publication_is_remote(request):
        return _counterexample_refusal(request)
    try:
        party = _appointed_participant(request, proof)
        resource = proof.bound_resource
        if type(resource) is not BoundAuthorizationResource:
            return _counterexample_refusal(request)
        selectors = dict(resource.canonical_selectors)
        if (
            json.loads(selectors["record_id"]) != command.record_id
            or json.loads(selectors["public_document_digest"]) != command.public_document_digest
            or PublicCounterexampleInput.model_validate_json(selectors["candidate"])
            != command.candidate
        ):
            return _counterexample_refusal(request)
        receipt = owner.submit_appointed(command, party)
    except (KeyError, OSError, SQLiteError, ValueError):
        return _counterexample_refusal(request)
    response.headers[_RECEIPT_HEADER] = receipt.receipt
    return _counterexample_status(receipt)


@router.get(
    "/api/v1/public-decisions/verification",
    response_model=PublicDecisionVerificationResponse | GovernedPublicRecordVerificationResponse,
    operation_id="verify_public_decision_record",
    responses={
        200: {
            "description": (
                "Verification metadata by default. Set Accept explicitly to "
                f"{_DOCUMENT_MEDIA_TYPE} for the exact verified attachment."
            ),
            "content": {
                "application/json": {
                    "example": PublicDecisionVerificationResponse(
                        record_id="pvr_" + "a" * 32,
                        report_authentication="not_established",
                        reason_codes=(
                            "record_not_issued",
                            "promoted_public_record_not_established",
                        ),
                    ).model_dump(mode="json")
                },
                _DOCUMENT_MEDIA_TYPE: {
                    "schema": {"type": "string", "format": "binary"},
                },
            },
        },
        409: {"description": "The exact verified public document is unavailable."},
    },
)
def verify_public_decision_record(
    request: Request,
    response: Response,
    record_id: Annotated[str, Query(min_length=1, max_length=16384)],
) -> PublicDecisionVerificationResponse | GovernedPublicRecordVerificationResponse | Response:
    """Verify an issued locator without admitting any browser-provided document."""
    response.headers.update(_PUBLIC_READ_HEADERS)
    if record_id.startswith("gpr_") and _local_publication_is_remote(request):
        return _public_decision_unavailable(request)
    service = _service(request)
    if request.headers.get("Accept", "").strip().casefold() != _DOCUMENT_MEDIA_TYPE:
        return service.verify(record_id)
    body = service.verified_public_document(record_id)
    if body is None:
        problem = problem_response(
            status_code=409,
            code="verified_public_document_not_established",
            detail="The exact verified public document is unavailable.",
            request_id=getattr(request.state, "request_id", None),
            instance=request.url.path,
        )
        problem.headers.update(_PUBLIC_READ_HEADERS)
        return problem
    return Response(
        body,
        media_type=_DOCUMENT_MEDIA_TYPE,
        headers={
            **_PUBLIC_READ_HEADERS,
            "Content-Disposition": 'attachment; filename="public-decision.json"',
            "Content-Encoding": "identity",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get(
    PUBLIC_DECISION_INDEX_PATH,
    response_model=GovernedPublicRecordIssued,
    operation_id="resolve_public_decision_alias",
    responses={404: {"description": "No uniquely authorized public record matches the alias."}},
)
def resolve_public_decision_alias(
    request: Request,
    response: Response,
    alias: Annotated[str, Query(min_length=3, max_length=64)],
) -> GovernedPublicRecordIssued | Response:
    """Discover a record through an exact alias approved by its current disclosure mandate."""
    response.headers.update(_PUBLIC_READ_HEADERS)
    if _local_publication_is_remote(request):
        return _public_decision_unavailable(request)
    owner = _service(request).governed_owner
    record = None
    if owner is not None:
        with suppress(GovernedPublicRecordError, KeyError, OSError, TypeError, ValueError):
            record = owner.resolve_public_alias(alias, observed_at=datetime.now(UTC))
    if record is None:
        return _public_decision_unavailable(request)
    return GovernedPublicRecordIssued(
        record_id=record.record_id,
        public_path=f"/public/decisions/{record.record_id}",
        promoted_record=record,
    )


def _owned_decision_packet(
    run_id: str, request: Request, ctx: RuntimeApiContext
) -> artifacts.ArtifactRef:
    try:
        run = ctx.run_index.get_run(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="run_not_found") from exc
    enforce_run_tenant_access(request, ctx=ctx, run=run)
    if run.decision_packet_ref is None:
        raise HTTPException(status_code=409, detail="decision_packet_not_established")
    return run.decision_packet_ref


@router.get(
    "/api/v1/runs/{run_id}/public-verification-record",
    response_model=tuple[GovernedPublicIssuanceRefusal, ...],
    operation_id="read_public_decision_issuance_refusals",
    dependencies=[Depends(_ISSUE_AUTHZ)],
)
def read_public_decision_issuance_refusals(
    run_id: str,
    request: Request,
    response: Response,
    ctx: Annotated[RuntimeApiContext, Depends(get_runtime_api_context)],
) -> tuple[GovernedPublicIssuanceRefusal, ...] | Response:
    """Read operator-only issuance refusals for this run's current exact packet."""
    response.headers["Cache-Control"] = "no-store"
    if _local_publication_is_remote(request):
        return _public_decision_unavailable(request)
    packet_ref = _owned_decision_packet(run_id, request, ctx)
    owner = _service(request).governed_owner
    if owner is None:
        raise HTTPException(status_code=503, detail="governed_public_record_owner_unconfigured")
    try:
        return owner.read_issuance_refusals(decision_id=run_id, decision_packet_ref=packet_ref)
    except GovernedPublicRecordError as exc:
        return _refusal_history_unavailable(request, exc.code)


def _refusal_history_unavailable(
    request: Request, code: str, *, refusal_code: str | None = None
) -> Response:
    problem = problem_response(
        status_code=503,
        code=code,
        detail="The scoped issuance refusal history is unavailable.",
        request_id=getattr(request.state, "request_id", None),
        instance=request.url.path,
        extensions={"refusal_code": refusal_code} if refusal_code is not None else None,
    )
    problem.headers["Cache-Control"] = "no-store"
    return problem


@router.post(
    "/api/v1/runs/{run_id}/public-verification-record",
    response_model=(
        PublicDecisionVerificationIssued | GovernedPublicRecordIssued | GovernedPublicRecordPrepared
    ),
    status_code=201,
    operation_id="issue_public_decision_record",
    responses={
        **(
            {
                201: {
                    "content": {
                        "application/json": {
                            "example": PublicDecisionVerificationIssued(
                                record_id="pvr_" + "a" * 32,
                                public_path="/public/decisions/pvr_" + "a" * 32,
                            ).model_dump(mode="json")
                        }
                    }
                }
            }
        ),
        **CANONICAL_PROFILE_REFUSAL_RESPONSES,
    },
)
def issue_public_decision_record(
    run_id: str,
    request: Request,
    response: Response,
    ctx: Annotated[RuntimeApiContext, Depends(get_runtime_api_context)],
    action_permission: Annotated[BoundActionPermissionVerification, Depends(_ISSUE_AUTHZ)],
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=16, max_length=128)],
    publication_class: Literal[
        "verification_report_only",
        "governed_public_record",
        "governed_public_record_candidate",
    ] = "verification_report_only",
) -> (
    PublicDecisionVerificationIssued
    | GovernedPublicRecordIssued
    | GovernedPublicRecordPrepared
    | Response
):
    """Resolve an owned run and invoke its explicitly selected publication owner.

    The caller selects an owned run, never supplies a document, key or authority
    verdict. The selected report or governed-record producer owns disclosure and
    admission limits; its refusal precedes every public link.
    """
    response.headers["Cache-Control"] = "no-store"
    if (
        type(action_permission) is not BoundActionPermissionVerification
        or action_permission.bound_resource.requirement is not _ISSUE_AUTHZ.requirement
        or action_permission.verification.tenant_id != action_permission.bound_resource.tenant_id
        or not action_permission.verification.subject
    ):
        raise HTTPException(status_code=503, detail="publication_action_permission_unavailable")
    authenticated_subject = action_permission.verification.subject
    authenticated_tenant_id = action_permission.verification.tenant_id
    if publication_class != "verification_report_only" and _local_publication_is_remote(request):
        return _public_decision_unavailable(request)
    if request.headers.get("content-length", "0") != "0":
        raise HTTPException(status_code=422, detail="verification_issuance_body_not_allowed")
    packet_ref = _owned_decision_packet(run_id, request, ctx)
    try:
        packet_read = read_core_json_artifact(ctx.store, packet_ref)
        packet = require_declared_profile(packet_read)
    except ArtifactIntegrityError as exc:
        raise conflict(
            "public_document_source_unavailable", code="public_document_source_unavailable"
        ) from exc
    except CanonicalProfileRefusalError as exc:
        raise conflict(exc.code, code=exc.code) from exc
    selected_profile = packet_read.selected_manifest_profile_sha256
    if selected_profile is None:
        raise conflict("canon_profile_absent", code="canon_profile_absent")
    packet_ref = packet_ref.model_copy(update={"manifest_profile_sha256": selected_profile})
    if publication_class != "verification_report_only":
        owner = _service(request).governed_owner
        if owner is None:
            raise HTTPException(status_code=503, detail="governed_public_record_owner_unconfigured")
        try:
            issued_at = datetime.now(UTC)
            draft = owner.prepare(
                decision_id=run_id,
                decision_packet_ref=packet_ref,
                issued_at=issued_at,
            )
            _bind_publication_request(
                request=request,
                idempotency_key=idempotency_key,
                authenticated_subject=authenticated_subject,
                authenticated_tenant_id=authenticated_tenant_id,
                decision_id=run_id,
                publication_class=publication_class,
                decision_packet_ref=packet_ref,
                public_document_digest=draft.public_document_digest,
                candidate_ref=draft.candidate_ref,
            )
            if publication_class == "governed_public_record_candidate":
                return GovernedPublicRecordPrepared(
                    candidate_ref=draft.candidate_ref,
                    public_document=draft.public_document,
                    public_document_digest=draft.public_document_digest,
                )
            try:
                record_id = owner.issue(
                    decision_id=run_id,
                    decision_packet_ref=packet_ref,
                    issued_at=issued_at,
                    idempotency_key=idempotency_key,
                    authenticated_subject=authenticated_subject,
                    authenticated_tenant_id=authenticated_tenant_id,
                    publication_class="governed_public_record",
                    observed_at=datetime.now(UTC),
                )
            except GovernedPublicRecordError as refusal:
                try:
                    owner.record_issuance_refusal(
                        decision_id=run_id,
                        decision_packet_ref=packet_ref.model_copy(
                            update={
                                "manifest_profile_sha256": (
                                    packet_read.selected_manifest_profile_sha256
                                )
                            }
                        ),
                        observed_at=datetime.now(UTC),
                        reason_code=refusal.code,
                    )
                except GovernedPublicRecordError as storage_error:
                    return _refusal_history_unavailable(
                        request, storage_error.code, refusal_code=refusal.code
                    )
                raise
            readback = owner.verify(record_id)
            if readback.promoted_record is None:
                raise HTTPException(
                    status_code=503, detail="governed_public_record_readback_failed"
                )
            return GovernedPublicRecordIssued(
                record_id=record_id,
                public_path=f"/public/decisions/{record_id}",
                promoted_record=readback.promoted_record,
            )
        except GovernedPublicRecordError as exc:
            raise HTTPException(status_code=409, detail=exc.code) from exc
    try:
        if not isinstance(packet, dict):
            raise ValueError("decision packet must be an object")
        issued_at = datetime.now(UTC)
        document = build_public_export_bundle(
            run_id=run_id,
            artifacts={"decision_packet": packet},
            generated_at=issued_at,
        )
        assert_public_export_official_use_limits(document)
    except PublicExportRedactionError as exc:
        raise HTTPException(status_code=409, detail=exc.code) from exc
    except (OSError, ValueError, KeyError) as exc:
        raise HTTPException(status_code=409, detail="public_document_source_unavailable") from exc
    service = _service(request)
    document_digest = "sha256:" + canon.content_hash(
        canon.to_canonical_bytes(
            document,
            canon.CanonSpec(
                forbid_floats=False,
                exclude_none=False,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ),
        )
    )
    _bind_publication_request(
        request=request,
        idempotency_key=idempotency_key,
        authenticated_subject=authenticated_subject,
        authenticated_tenant_id=authenticated_tenant_id,
        decision_id=run_id,
        publication_class="verification_report_only",
        decision_packet_ref=packet_ref,
        public_document_digest=document_digest,
    )
    try:
        record_id = service.issue(
            decision_id=run_id,
            public_document=document,
            issued_at=issued_at,
            idempotency_key=idempotency_key,
            authenticated_subject=authenticated_subject,
            authenticated_tenant_id=authenticated_tenant_id,
        )
    except PublicDecisionVerificationError as exc:
        status_code = 409 if exc.code == "publication_idempotency_conflict" else 503
        if exc.code == "publication_idempotency_key_invalid":
            status_code = 422
        raise HTTPException(status_code=status_code, detail=exc.code) from exc
    return PublicDecisionVerificationIssued(
        record_id=record_id, public_path=f"/public/decisions/{record_id}"
    )
