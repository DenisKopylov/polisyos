"""Runtime intake for exact, holder-authorized private Fabric source uses."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast

from fastapi import APIRouter, Depends, Request

from polisyos.core.artifacts import ArtifactRef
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
from polisyos.runtime.http.services.source_retirement import (
    SourceDeliveryRefusedError,
    SourceRetirementService,
    hold_source_recipient,
)
from polisyos.runtime.http.step_up import StepUpClass, require_step_up
from polisyos.runtime.http.temporary_artifact_egress import (
    SourceReadAudit,
    mark_source_use_delivery,
)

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
    # Keep arbitrary request labels out of the log. The installed profile supplies
    # the expected use and only a verified grant can supply its issuer and revision.
    if getattr(request.state, "source_read_audit", None) is None:
        request.state.source_read_audit = SourceReadAudit(
            request, scope.tenant_id, scope.cell_id or "", selection.source_sha256
        )
    installed = getattr(request.app.state, "installed_organization_profiles", None)
    if installed is not None:
        package = installed.get((scope.tenant_id, scope.cell_id))
        if package is None or selection.source_id not in package.permitted_source_ids:
            request.state.source_read_audit.refuse("source_organization_profile_excludes_source")
            raise _private_source_refusal()
    retirement = getattr(request.app.state, "source_retirement", None)
    if (
        type(retirement) is not SourceRetirementService
        or not retirement.covers(scope)
        or (selection.purpose, selection.audience)
        != (retirement.use_purpose, retirement.use_audience)
    ):
        request.state.source_read_audit.refuse("source_use_profile_mismatch")
        raise _private_source_refusal()
    request.state.source_read_audit.purpose = retirement.use_purpose
    request.state.source_read_audit.audience = retirement.use_audience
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
        audit: SourceReadAudit = request.state.source_read_audit
        try:
            check_recipient = hold_source_recipient(request, stack, scope)
        except SourceDeliveryRefusedError:
            audit.reason = "source_recipient_not_current"
            raise
        try:
            head = stack.enter_context(owner.rights.admit(scope, selection, effects))
            audit.source_sha256 = head.grant.source_sha256
            audit.purpose = head.grant.purpose
            audit.audience = head.grant.audience
            audit.issuer = head.grant.holder.issuer_id
            audit.grant_event_sha256 = head.grant_event_sha256
            audit.rights_revision = head.rights_revision
        except SourceAccessRefusal as exc:
            request.state.source_read_audit.refuse(exc.reason)
            raise SourceDeliveryRefusedError("private_source_use_denied") from exc

        def require_current_time() -> None:
            try:
                check_recipient()
            except SourceDeliveryRefusedError:
                audit.reason = "source_recipient_not_current"
                raise
            if datetime.now(UTC) >= head.grant.expires_at:
                audit.refuse("source_grant_expired")
                raise SourceDeliveryRefusedError("private_source_use_expired")

        return require_current_time

    mark_source_use_delivery(request, admit=admit)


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
        request.state.source_read_audit.refuse(exc.reason)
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
        request.state.source_read_audit.refuse(exc.reason)
        raise _private_source_refusal() from exc
    mark_source_grant_response(request, service, body, ("read", "store", "derive", "release"))
    return result
