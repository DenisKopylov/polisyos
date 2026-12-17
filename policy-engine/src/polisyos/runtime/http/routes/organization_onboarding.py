"""Authenticated operator surface for local organization onboarding and handoff."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal, cast

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from polisyos.core.artifacts import FileSystemCAS, validate_core_model_json_artifact
from polisyos.core.artifacts.backends.config import ArtifactStoreConfig, build_artifact_store
from polisyos.core.contracts import DataSnapshot, SelectedArtifactRef
from polisyos.core.security import PolicyOSRole, UserIdentityClaims
from polisyos.fabric import SourceUseRequest
from polisyos.runtime.http.authorization import (
    ResourceBindingSource,
    ResourceBindingSpec,
    require_action_permission,
)
from polisyos.runtime.http.dependencies import get_runtime_api_context, require_access_scope
from polisyos.runtime.http.errors import conflict, forbidden, not_found, service_unavailable
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.security import is_fixture_identity_claims
from polisyos.runtime.http.services.organization_authority import (
    OrganizationAuthorityDenied,
    OrganizationAuthorityLedger,
    OrganizationAuthorityUnavailable,
    OrganizationPrincipal,
)
from polisyos.runtime.http.services.organization_onboarding import (
    OrganizationOnboardingProfile,
    OrganizationOnboardingRefusalError,
    OrganizationOnboardingService,
)
from polisyos.runtime.http.services.source_retirement import SourceDeliveryRefusedError
from polisyos.runtime.http.temporary_artifact_egress import mark_source_use_delivery
from polisyos.runtime.quality.event_log import RuntimeDiagnosticEventLog
from polisyos.runtime.quality.operator_comprehension import (
    OperatorTrialInvocation,
    OperatorTrialReadback,
    read_local_operator_trial,
    run_local_operator_trial,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import ExitStack

    from polisyos.runtime.http.authorization import ActionPermissionDependency
    from polisyos.runtime.http.services.organization_authority import OrganizationOwnership


organization_onboarding_router = APIRouter(
    prefix="/api/v1/organization", tags=["runtime-organization"]
)


def _tenant_action(
    permission: RuntimePermission, resource: str, *, allow_empty_body: bool = False
) -> ActionPermissionDependency:
    return require_action_permission(
        permission,
        ResourceBindingSpec(
            source=ResourceBindingSource.TENANT_COLLECTION,
            resource_kind=resource,
            allow_empty_body=allow_empty_body,
        ),
    )


_OPEN_WORKSPACE = _tenant_action(
    RuntimePermission.ORGANIZATION_ONBOARD,
    "runtime.organization.onboarding.create",
    allow_empty_body=True,
)
_READ_WORKSPACE = _tenant_action(
    RuntimePermission.ORGANIZATION_ONBOARD,
    "runtime.organization.onboarding.read",
    allow_empty_body=True,
)
_HANDOFF = _tenant_action(
    RuntimePermission.ORGANIZATION_TRANSFER, "runtime.organization.ownership.transfer"
)
_REVOKE = _tenant_action(
    RuntimePermission.ORGANIZATION_EMERGENCY_REVOKE, "runtime.organization.members.emergency_revoke"
)
_CREATE_TRIAL = _tenant_action(
    RuntimePermission.ORGANIZATION_OPERATOR_TRIAL, "runtime.organization.operator_trial.create"
)
_READ_TRIAL = _tenant_action(
    RuntimePermission.ORGANIZATION_OPERATOR_TRIAL,
    "runtime.organization.operator_trial.read",
    allow_empty_body=True,
)

_INITIAL_WORKSPACE_EXAMPLE = {
    "tenant_id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
    "cell_id": "01a23afd-5711-7e75-93f8-ad92f1a4d709",
    "owner_subject": "org-user:" + "1" * 64,
    "ownership_revision": 1,
    "recorded_at": "2026-12-03T08:00:00Z",
}
_TRANSFERRED_WORKSPACE_EXAMPLE = {
    **_INITIAL_WORKSPACE_EXAMPLE,
    "owner_subject": "org-user:" + "2" * 64,
    "ownership_revision": 2,
    "recorded_at": "2026-12-03T08:05:00Z",
}
_OPERATOR_TRIAL_EXAMPLE = {
    "receipt": {
        "event_id": "local-operator-trial:178fa9c912474bbda2624798e2ac648a",
        "payload_ref": "sha256:" + "3" * 64,
    },
    "invocation": {
        "schema_version": "1",
        "tenant_id": _INITIAL_WORKSPACE_EXAMPLE["tenant_id"],
        "cell_id": _INITIAL_WORKSPACE_EXAMPLE["cell_id"],
        "operator_subject": _INITIAL_WORKSPACE_EXAMPLE["owner_subject"],
        "ownership_revision": 1,
        "invocation_id": "178fa9c912474bbda2624798e2ac648a",
        "source_result_ref": {
            "artifact_id": "sha256:" + "4" * 64,
            "manifest_profile_sha256": "sha256:" + "5" * 64,
            "kind": "fabric.data_snapshot",
            "media_type": "application/json",
        },
        "source_grant_id": "training-source-grant",
        "invoked_at": "2026-12-03T08:01:00Z",
        "profile": "local_organization_training",
    },
    "result": "not_established",
    "stop_reason": "no_eligible_opportunities",
    "production_sample_credit": False,
    "human_comprehension_established": False,
}


class OrganizationOnboardingState(BaseModel):
    """Current owner and revision of the enrolled local space."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    tenant_id: str
    cell_id: str
    owner_subject: str
    ownership_revision: int
    recorded_at: datetime

    @classmethod
    def from_ownership(cls, record: OrganizationOwnership) -> OrganizationOnboardingState:
        """Project verified ownership without exposing raw external subject names."""
        return cls(
            tenant_id=record.tenant_id,
            cell_id=record.cell_id,
            owner_subject=record.owner.effective_subject,
            ownership_revision=record.revision,
            recorded_at=record.recorded_at,
        )


class OrganizationHandoffRequest(BaseModel):
    """Accept the exact independently selected ownership revision."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    expected_revision: int = Field(strict=True, ge=1)


class EmergencyMemberRevokeRequest(BaseModel):
    """Apply a revision-fenced emergency stop in the operator's organization."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    target: OrganizationPrincipal
    expected_revision: int = Field(strict=True, ge=1)


class OperatorTrialObservation(BaseModel):
    """Report the operator's action while the server binds its authenticated identity."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    item_id: str = Field(min_length=1, max_length=128)
    sequence: int = Field(strict=True, ge=0)
    kind: Literal[
        "selected_blocker",
        "retrospective_blocker",
        "confidence",
        "action_attempt",
        "action_commit",
        "timeout",
        "environment_failure",
        "feedback",
    ]
    value: str = Field(max_length=256)
    elapsed_seconds: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class OrganizationTrialSnapshotRef(SelectedArtifactRef):
    """Accept a selected source snapshot while preserving the existing output schema."""


class OrganizationOperatorTrialRequest(BaseModel):
    """Bind trial observations to the operator's first admitted source result."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    source_request: SourceUseRequest
    snapshot_ref: OrganizationTrialSnapshotRef
    events: tuple[OperatorTrialObservation, ...] = Field(min_length=1, max_length=128)


def _onboarding(request: Request) -> tuple[OrganizationOnboardingService, OrganizationPrincipal]:
    state = request.app.state
    directory = getattr(state, "runtime_organization_authority", None)
    scope = require_access_scope(request)
    installed = getattr(state, "installed_organization_profiles", None)
    profile = getattr(state, "local_organization_onboarding", None)
    if installed is not None:
        package = installed.get((scope.tenant_id, scope.cell_id))
        profile = package.profile if package is not None else None
    if (
        type(directory) is not OrganizationAuthorityLedger
        or type(profile) is not OrganizationOnboardingProfile
    ):
        raise not_found(
            "Organization onboarding is unavailable", code="organization_onboarding_unavailable"
        )

    claims = getattr(request.state, "user_claims", None)
    if (
        type(claims) is not UserIdentityClaims
        or is_fixture_identity_claims(claims)
        or claims.is_expired
        or scope.principal_type != "user"
        or not scope.cell_id
        or scope.delegation_jti
    ):
        raise forbidden("A verified operator is required", code="organization_operator_required")
    actor = getattr(request.state, "organization_principal", None)
    if type(actor) is not OrganizationPrincipal:
        actor = OrganizationPrincipal.from_claims(claims)
    if (actor.tenant_id, actor.cell_id) != (
        scope.tenant_id,
        scope.cell_id,
    ) or scope.user_sub not in (actor.subject, actor.effective_subject):
        raise forbidden("The operator scope conflicts", code="organization_operator_scope_mismatch")
    return OrganizationOnboardingService(profile, directory), actor


def _event_log(request: Request) -> RuntimeDiagnosticEventLog:
    log = getattr(request.app.state, "runtime_organization_trial_event_log", None)
    if type(log) is not RuntimeDiagnosticEventLog:
        raise service_unavailable(
            "The operator trial store is unavailable", code="operator_trial_store_unavailable"
        )
    return log


def _fence_owner_delivery(
    request: Request, service: OrganizationOnboardingService, actor: OrganizationPrincipal
) -> None:
    claims = request.state.user_claims

    def require_current_time() -> None:
        if claims.is_expired:
            raise SourceDeliveryRefusedError("organization_operator_token_expired")

    def admit(stack: ExitStack) -> Callable[[], None]:
        require_current_time()
        try:
            membership = stack.enter_context(
                service.authority.hold_active_subject(
                    actor.tenant_id, actor.cell_id, actor.effective_subject
                )
            )
            if PolicyOSRole.ADMIN not in membership.roles:
                raise OrganizationAuthorityDenied("organization_operator_role_no_longer_current")
            service.require_owner(actor)
        except (
            OrganizationAuthorityDenied,
            OrganizationAuthorityUnavailable,
            OrganizationOnboardingRefusalError,
        ) as exc:
            raise SourceDeliveryRefusedError("organization_operator_no_longer_current") from exc
        return require_current_time

    mark_source_use_delivery(request, admit=admit)


def _scoped_store(request: Request, actor: OrganizationPrincipal) -> FileSystemCAS:
    return cast(
        "FileSystemCAS",
        build_artifact_store(
            ArtifactStoreConfig(
                backend="filesystem", root=str(get_runtime_api_context(request).cas_root)
            ),
            tenant_id=actor.tenant_id,
            cell_id=actor.cell_id,
        ),
    )


def _read_trial(
    log: RuntimeDiagnosticEventLog,
    event_id: str,
    actor: OrganizationPrincipal,
    store: FileSystemCAS,
) -> OperatorTrialReadback:
    def verify_snapshot(ref: SelectedArtifactRef) -> None:
        validate_core_model_json_artifact(DataSnapshot, store, ref)

    return read_local_operator_trial(
        log,
        event_id,
        tenant_id=actor.tenant_id,
        cell_id=actor.cell_id,
        verify_source=verify_snapshot,
    )


@organization_onboarding_router.post(
    "/onboarding",
    response_model=OrganizationOnboardingState,
    operation_id="open_organization_workspace",
    dependencies=[Depends(_OPEN_WORKSPACE)],
    responses={200: {"content": {"application/json": {"example": _INITIAL_WORKSPACE_EXAMPLE}}}},
)
def open_organization_workspace(request: Request) -> OrganizationOnboardingState:
    """Activate the workspace for the independently enrolled administrator."""
    service, actor = _onboarding(request)
    try:
        ownership = service.open_workspace(actor)
    except OrganizationAuthorityDenied as exc:
        raise conflict("Workspace activation conflicts with enrollment", code=str(exc)) from exc
    except OrganizationAuthorityUnavailable as exc:
        raise service_unavailable(
            "The organization directory is unavailable", code=str(exc)
        ) from exc
    except OrganizationOnboardingRefusalError as exc:
        raise forbidden("The enrollment cannot be used by this operator", code=str(exc)) from exc
    _fence_owner_delivery(request, service, actor)
    return OrganizationOnboardingState.from_ownership(ownership)


@organization_onboarding_router.get(
    "/onboarding",
    response_model=OrganizationOnboardingState,
    operation_id="read_organization_workspace",
    dependencies=[Depends(_READ_WORKSPACE)],
    responses={200: {"content": {"application/json": {"example": _TRANSFERRED_WORKSPACE_EXAMPLE}}}},
)
def read_organization_workspace(request: Request) -> OrganizationOnboardingState:
    """Read the current organization revision for the current owner."""
    service, actor = _onboarding(request)
    try:
        ownership = service.require_owner(actor)
    except OrganizationOnboardingRefusalError as exc:
        raise forbidden("The organization owner is required", code=str(exc)) from exc
    except OrganizationAuthorityUnavailable as exc:
        raise service_unavailable(
            "The organization directory is unavailable", code=str(exc)
        ) from exc
    _fence_owner_delivery(request, service, actor)
    return OrganizationOnboardingState.from_ownership(ownership)


@organization_onboarding_router.post(
    "/ownership/transfer",
    response_model=OrganizationOnboardingState,
    operation_id="accept_organization_handoff",
    dependencies=[Depends(_HANDOFF)],
    responses={200: {"content": {"application/json": {"example": _TRANSFERRED_WORKSPACE_EXAMPLE}}}},
)
def accept_organization_handoff(
    request: Request, body: OrganizationHandoffRequest
) -> OrganizationOnboardingState:
    """Replace the prior owner after the exact preappointed successor accepts."""
    service, actor = _onboarding(request)
    try:
        state = service.accept_handoff(actor, body.expected_revision)
    except OrganizationOnboardingRefusalError as exc:
        if str(exc) == "organization_standby_subject_mismatch":
            raise forbidden("The appointed standby is required", code=str(exc)) from exc
        raise conflict("The selected handoff is no longer current", code=str(exc)) from exc
    except OrganizationAuthorityDenied as exc:
        raise conflict("The selected handoff is no longer current", code=str(exc)) from exc
    except OrganizationAuthorityUnavailable as exc:
        raise service_unavailable(
            "The organization directory is unavailable", code=str(exc)
        ) from exc
    _fence_owner_delivery(request, service, actor)
    return OrganizationOnboardingState.from_ownership(state)


@organization_onboarding_router.post(
    "/members/emergency-revoke",
    status_code=204,
    operation_id="revoke_organization_member",
    dependencies=[Depends(_REVOKE)],
)
def revoke_organization_member(request: Request, body: EmergencyMemberRevokeRequest) -> Response:
    """Immediately withdraw the selected membership from this organization."""
    service, actor = _onboarding(request)
    try:
        service.revoke_member(actor, body.target, body.expected_revision)
    except OrganizationOnboardingRefusalError as exc:
        raise forbidden(
            "The current owner and exact member scope are required", code=str(exc)
        ) from exc
    except OrganizationAuthorityDenied as exc:
        raise conflict("The selected membership cannot be revoked", code=str(exc)) from exc
    except OrganizationAuthorityUnavailable as exc:
        raise service_unavailable(
            "The organization directory is unavailable", code=str(exc)
        ) from exc
    return Response(status_code=204)


@organization_onboarding_router.post(
    "/operator-trials",
    response_model=OperatorTrialReadback,
    operation_id="run_organization_operator_trial",
    dependencies=[Depends(_CREATE_TRIAL)],
    responses={200: {"content": {"application/json": {"example": _OPERATOR_TRIAL_EXAMPLE}}}},
)
def run_organization_operator_trial(
    request: Request, body: OrganizationOperatorTrialRequest
) -> OperatorTrialReadback:
    """Run the authenticated local operator trial over a real authorized snapshot."""
    from polisyos.fabric import PrivateSourceService

    service, actor = _onboarding(request)
    source = getattr(request.app.state, "runtime_private_source_service", None)
    if type(source) is not PrivateSourceService:
        raise service_unavailable(
            "The closed source reader is unavailable", code="operator_trial_source_unavailable"
        )
    scope = require_access_scope(request)
    scoped_store = _scoped_store(request, actor)
    log = _event_log(request)
    snapshot_ref = SelectedArtifactRef.model_validate(body.snapshot_ref.model_dump(mode="python"))
    try:
        with service.authority.hold_active_subject(
            actor.tenant_id, actor.cell_id, actor.effective_subject
        ):
            current = service.require_owner(actor)
            source.read_snapshot(scope, body.source_request, snapshot_ref, store=scoped_store)
            invocation = OperatorTrialInvocation(
                tenant_id=actor.tenant_id,
                cell_id=actor.cell_id,
                operator_subject=actor.effective_subject,
                ownership_revision=current.revision,
                invocation_id=uuid.uuid4().hex,
                source_result_ref=snapshot_ref,
                source_grant_id=body.source_request.grant_id,
                invoked_at=datetime.now(UTC),
            )
            rows = [
                {
                    **obs.model_dump(mode="json"),
                    "event_id": f"{invocation.invocation_id}:{ordinal}",
                    "participant_pseudonym": actor.effective_subject,
                }
                for ordinal, obs in enumerate(body.events)
            ]
            receipt = run_local_operator_trial(
                service.profile.corpus,
                rows,
                design=service.profile.trial_design.model_dump(mode="json"),
                event_log=log,
                invocation=invocation,
            )
            result = _read_trial(log, receipt.event_id, actor, scoped_store)
    except (OrganizationAuthorityDenied, OrganizationOnboardingRefusalError) as exc:
        raise forbidden("The organization owner is required", code=str(exc)) from exc
    except OrganizationAuthorityUnavailable as exc:
        raise service_unavailable(
            "The organization directory is unavailable", code=str(exc)
        ) from exc
    except (FileNotFoundError, ValueError) as exc:
        raise forbidden(
            "The operator trial source or events could not be established",
            code="operator_trial_input_refused",
        ) from exc
    _fence_owner_delivery(request, service, actor)
    return result


@organization_onboarding_router.get(
    "/operator-trials/{event_id}",
    response_model=OperatorTrialReadback,
    operation_id="read_organization_operator_trial",
    dependencies=[Depends(_READ_TRIAL)],
    responses={200: {"content": {"application/json": {"example": _OPERATOR_TRIAL_EXAMPLE}}}},
)
def read_organization_operator_trial(request: Request, event_id: str) -> OperatorTrialReadback:
    """Recompute a persisted operator trial for the current owner after restart."""
    service, actor = _onboarding(request)
    event_log = _event_log(request)
    try:
        with service.authority.hold_active_subject(
            actor.tenant_id, actor.cell_id, actor.effective_subject
        ):
            service.require_owner(actor)
            result = _read_trial(event_log, event_id, actor, _scoped_store(request, actor))
    except (OrganizationAuthorityDenied, OrganizationOnboardingRefusalError) as exc:
        raise forbidden("The organization owner is required", code=str(exc)) from exc
    except OrganizationAuthorityUnavailable as exc:
        raise service_unavailable(
            "The organization directory is unavailable", code=str(exc)
        ) from exc
    except (FileNotFoundError, ValueError) as exc:
        raise not_found(
            "The selected operator trial could not be established", code="operator_trial_unresolved"
        ) from exc
    _fence_owner_delivery(request, service, actor)
    return result
