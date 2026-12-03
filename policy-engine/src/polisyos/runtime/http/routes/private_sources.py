"""Runtime intake for exact, holder-authorized private Fabric source uses."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast

from fastapi import APIRouter, Depends, Request

from polisyos.core.artifacts import ArtifactRef
from polisyos.core.security import UserIdentityClaims
from polisyos.fabric import (
    PrivateSourceDescription,
    PrivateSourceService,
    SourceAccessRefusal,
    SourceUseRequest,
)
from polisyos.runtime.http.authorization import (
    ResourceBindingSource,
    ResourceBindingSpec,
    require_action_permission,
)
from polisyos.runtime.http.dependencies import (
    RuntimeApiContext,
    get_runtime_api_context,
    require_access_scope,
)
from polisyos.runtime.http.errors import RuntimeHTTPError, not_found
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.services.organization_authority import (
    OrganizationAuthorityDenied,
    OrganizationAuthorityLedger,
    OrganizationAuthorityUnavailable,
    OrganizationMembership,
)
from polisyos.runtime.http.services.source_retirement import (
    SourceDeliveryRefusedError,
    SourceRetirementService,
)
from polisyos.runtime.http.step_up import StepUpClass, require_step_up
from polisyos.runtime.http.temporary_artifact_egress import mark_source_use_delivery

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import ExitStack

    from polisyos.core.artifacts import CoreJSONArtifactStore
    from polisyos.core.security import AccessScope
    from polisyos.fabric import HolderComputeReceiver, SourceEffect


router = APIRouter(prefix="/api/v1/fabric/private-sources", tags=["runtime-fabric"])
_CONTEXT = Depends(get_runtime_api_context)
_SELECTORS = ("grant_id", "source_id", "source_sha256", "purpose", "audience", "window")
_DISCOVER = require_action_permission(
    RuntimePermission.EVIDENCE_DISCOVER,
    ResourceBindingSpec(
        source=ResourceBindingSource.REQUEST_COMPOSITE,
        resource_kind="runtime.fabric.private_source.discover",
        selector_fields=_SELECTORS,
        required_selector_fields=_SELECTORS,
    ),
)
_MATERIALIZE = require_action_permission(
    RuntimePermission.EVIDENCE_ACQUIRE,
    ResourceBindingSpec(
        source=ResourceBindingSource.REQUEST_COMPOSITE,
        resource_kind="runtime.fabric.private_source.materialize",
        selector_fields=_SELECTORS,
        required_selector_fields=_SELECTORS,
    ),
)
_MATERIALIZE_STEP_UP = require_step_up(StepUpClass.ACQUISITION_APPROVAL)


def _configured_private_source(request: Request) -> PrivateSourceService:
    service = getattr(request.app.state, "runtime_private_source_service", None)
    if type(service) is not PrivateSourceService:
        raise not_found("Private sources are unavailable in this runtime profile.")
    return service


def _private_source_refusal() -> RuntimeHTTPError:
    return RuntimeHTTPError(
        status_code=403,
        error="forbidden",
        code="private_source_use_denied",
        detail="The selected private source is unavailable for this use.",
        extensions={"alternative_path": "/api/v1/fabric/private-sources/discover"},
    )


def require_source_profile(request: Request, selection: SourceUseRequest) -> AccessScope:
    """Admit only deployments that fence this scope, purpose, and audience on readback."""
    scope = require_access_scope(request)
    retirement = getattr(request.app.state, "source_retirement", None)
    if (
        type(retirement) is not SourceRetirementService
        or not retirement.covers(scope)
        or (selection.purpose, selection.audience)
        != (retirement.use_purpose, retirement.use_audience)
    ):
        raise _private_source_refusal()
    return scope


def mark_source_grant_response(
    request: Request,
    owner: PrivateSourceService | HolderComputeReceiver,
    selection: SourceUseRequest,
    effects: tuple[SourceEffect, ...],
) -> None:
    """Recheck a configured source grant and recipient at outward response delivery."""
    scope = require_source_profile(request, selection)

    def admit(stack: ExitStack) -> Callable[[], None]:
        check_recipient = hold_source_recipient(request, stack, scope)
        try:
            head = stack.enter_context(owner.rights.admit(scope, selection, effects))
        except SourceAccessRefusal as exc:
            raise SourceDeliveryRefusedError("private_source_use_denied") from exc

        def require_current_time() -> None:
            check_recipient()
            if datetime.now(UTC) >= head.grant.expires_at:
                raise SourceDeliveryRefusedError("private_source_use_expired")

        return require_current_time

    mark_source_use_delivery(request, admit=admit)


def hold_source_recipient(
    request: Request, stack: ExitStack, scope: AccessScope
) -> Callable[[], None]:
    """Hold the authenticated recipient's current membership through source delivery."""
    claims = getattr(request.state, "user_claims", None)
    if type(claims) is not UserIdentityClaims or not scope.user_sub:
        raise SourceDeliveryRefusedError("private_source_recipient_expired")

    def check_recipient() -> None:
        if claims.is_expired:
            raise SourceDeliveryRefusedError("private_source_recipient_expired")

    check_recipient()
    directory = getattr(request.app.state, "runtime_organization_authority", None)
    if (
        type(directory) is OrganizationAuthorityLedger
        and scope.cell_id is not None
        and directory.applies_to(scope.tenant_id, scope.cell_id)
    ):
        admitted_member = getattr(request.state, "organization_membership", None)
        try:
            current_member = stack.enter_context(
                directory.hold_active_subject(scope.tenant_id, scope.cell_id, scope.user_sub)
            )
        except (OrganizationAuthorityDenied, OrganizationAuthorityUnavailable) as exc:
            raise SourceDeliveryRefusedError("private_source_use_denied") from exc
        if type(admitted_member) is not OrganizationMembership or admitted_member != current_member:
            raise SourceDeliveryRefusedError("private_source_recipient_changed")
    return check_recipient


@router.post(
    "/discover",
    response_model=PrivateSourceDescription,
    operation_id="discover_private_fabric_source",
    dependencies=[Depends(_DISCOVER)],
)
async def discover_private_fabric_source(
    body: SourceUseRequest, request: Request
) -> PrivateSourceDescription:
    """Find the approved source and version for the exact authenticated use."""
    service = _configured_private_source(request)
    scope = require_source_profile(request, body)
    try:
        result = await service.inspect(scope, body)
    except SourceAccessRefusal as exc:
        raise _private_source_refusal() from exc
    mark_source_grant_response(request, service, body, ("discover",))
    return result


@router.post(
    "/materialize",
    response_model=ArtifactRef,
    operation_id="materialize_private_fabric_source",
    dependencies=[Depends(_MATERIALIZE), Depends(_MATERIALIZE_STEP_UP)],
)
async def materialize_private_fabric_source(
    body: SourceUseRequest,
    request: Request,
    ctx: RuntimeApiContext = _CONTEXT,
) -> ArtifactRef:
    """Store an authorized selection and return its exact native snapshot profile."""
    service = _configured_private_source(request)
    scope = require_source_profile(request, body)
    try:
        result = await service.materialize(
            scope, body, store=cast("CoreJSONArtifactStore", ctx.store)
        )
    except SourceAccessRefusal as exc:
        raise _private_source_refusal() from exc
    mark_source_grant_response(request, service, body, ("read", "store", "derive", "release"))
    return result
