"""Bind authenticated artifact reads to current local grants at the ASGI boundary."""

from __future__ import annotations

import hashlib
import logging
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from anyio import CancelScope, to_thread
from pydantic import TypeAdapter, ValidationError

from polisyos.core.artifacts import artifact_ref_identity_key
from polisyos.runtime.http.authorization import DeploymentPrincipalGrantResolver
from polisyos.runtime.http.dependencies import record_data_access_audit, require_access_scope
from polisyos.runtime.http.deployment_security_attestation import (
    require_attested_deployment_component,
)
from polisyos.runtime.http.errors import (
    RuntimeHTTPError,
    forbidden,
    problem_response,
    service_unavailable,
)
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.security import UserIdentityClaims, is_fixture_identity_claims
from polisyos.runtime.http.services.organization_authority import (
    OrganizationAuthorityDenied,
    OrganizationAuthorityLedger,
    OrganizationAuthorityUnavailable,
    OrganizationMembership,
    OrganizationPrincipal,
)
from polisyos.runtime.http.services.source_retirement import (
    SourceDeliveryMarker,
    SourceDeliveryRefusedError,
    share_output_memberships,
)
from polisyos.runtime.http.services.temporary_artifact_grants import (
    ArtifactDeliveryBinding,
    ArtifactGrantRecipient,
    GrantSelector,
    LocalArtifactGrantStore,
    TemporaryArtifactGrant,
    TemporaryArtifactGrantRefusedError,
    TemporaryArtifactGrantUnavailableError,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from starlette.requests import Request
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

    from polisyos.core.artifacts import ArtifactID, ArtifactRef


_GRANT_HEADER = "X-PolicyOS-Artifact-Grant"
_PURPOSE_HEADER = "X-PolicyOS-Artifact-Purpose"
_DELIVERY_HEADER = b"x-policyos-delivery-id"
_EGRESS_STATE = "temporary_artifact_egress"
_SOURCE_EGRESS_STATE = "source_delivery"
_SELECTOR = TypeAdapter(GrantSelector)
_LOGGER = logging.getLogger(__name__)


def _denied() -> RuntimeHTTPError:
    return forbidden(
        "A current exact temporary grant is required for this artifact read",
        code="temporary_artifact_grant_denied",
    )


def _unavailable() -> RuntimeHTTPError:
    return service_unavailable(
        "The current temporary artifact grant could not be verified",
        code="temporary_artifact_grant_unavailable",
    )


@dataclass(frozen=True, slots=True)
class TemporaryArtifactRead:
    """Bind request identity and the selected appointment through response emission."""

    store: LocalArtifactGrantStore
    grant: TemporaryArtifactGrant
    claims: UserIdentityClaims
    request: Request
    organization: OrganizationAuthorityLedger | None = None
    membership_revision: int | None = None

    def require_ref(self, selected_ref: ArtifactRef) -> None:
        """Check the fully qualified CAS selection before reading bytes."""
        if artifact_ref_identity_key(selected_ref) != artifact_ref_identity_key(
            self.grant.artifact_ref
        ):
            raise _denied()

    def mark_delivery(self, payload: bytes) -> None:
        """Bind the prepared response to the outer application egress check."""
        surface = self.request.url.path.rsplit("/", 1)[-1]
        if surface != "content" and surface != "download":
            raise _denied()
        try:
            binding = self.store.prepare_delivery(
                self.grant,
                surface=surface,
                payload_sha256=hashlib.sha256(payload).hexdigest(),
                membership_revision=self.membership_revision,
            )
        except TemporaryArtifactGrantUnavailableError as exc:
            raise _unavailable() from exc
        setattr(
            self.request.state, _EGRESS_STATE, _PreparedTemporaryDelivery(self, binding, payload)
        )

    def require_current_time(self) -> None:
        """Check grant and JWT time against the current output boundary."""
        now = datetime.now(UTC)
        if now.timestamp() >= self.claims.exp or not (
            self.grant.issued_at <= now < self.grant.expires_at
        ):
            raise _denied()

    def admit_egress(self, stack: ExitStack) -> None:
        """Recheck the sealed appointment and current JWT before release."""
        try:
            if self.organization is not None:
                membership = stack.enter_context(
                    self.organization.hold_active_subject(
                        self.grant.recipient.tenant_id,
                        self.grant.recipient.cell_id,
                        self.claims.sub,
                    )
                )
                if membership.revision != self.membership_revision:
                    raise _denied()
            stack.enter_context(self.store.admit_egress(self.grant))
            self.require_current_time()
        except (TemporaryArtifactGrantRefusedError, OrganizationAuthorityDenied) as exc:
            raise _denied() from exc
        except (TemporaryArtifactGrantUnavailableError, OrganizationAuthorityUnavailable) as exc:
            raise _unavailable() from exc

    def audit_delivery(self, binding: ArtifactDeliveryBinding) -> None:
        """Record local transport acceptance and the authority bound to the attempt."""
        grant = self.grant
        record_data_access_audit(
            self.request,
            resource_id=str(grant.artifact_ref.artifact_id),
            tenant_id=grant.recipient.tenant_id,
            metadata={
                "representation": "temporary_artifact_bytes",
                "manifest_profile_sha256": grant.artifact_ref.manifest_profile_sha256,
                "temporary_grant_id": grant.grant_id,
                "delivery_id": binding.delivery_id,
                "delivery_state": "possibly_started",
                "appointment_ref": grant.appointment_ref,
                "issued_by": grant.issued_by,
                "purpose": grant.purpose,
                "expires_at": grant.expires_at.isoformat(),
                "membership_revision": binding.membership_revision,
            },
        )


@dataclass(frozen=True, slots=True)
class _PreparedTemporaryDelivery:
    authorization: TemporaryArtifactRead
    binding: ArtifactDeliveryBinding
    payload: bytes

    def mark_send_boundary(self, *, may_have_started: bool) -> None:
        try:
            self.authorization.store.mark_send_boundary(
                self.binding, may_have_started=may_have_started
            )
        except TemporaryArtifactGrantRefusedError as exc:
            raise _denied() from exc
        except TemporaryArtifactGrantUnavailableError as exc:
            raise _unavailable() from exc


@dataclass(frozen=True, slots=True)
class _PreparedSourceUse:
    admit_egress: Callable[[ExitStack], Callable[[], None]]


def mark_source_use_delivery(
    request: Request, *, admit: Callable[[ExitStack], Callable[[], None]]
) -> None:
    """Attach a direct source-use fence and its held-deadline check to the response."""
    if getattr(request.state, _SOURCE_EGRESS_STATE, None) is not None:
        raise _unavailable()
    setattr(request.state, _SOURCE_EGRESS_STATE, _PreparedSourceUse(admit))


def prepare_temporary_artifact_read(
    request: Request, *, artifact_id: ArtifactID, manifest_profile_sha256: str | None
) -> TemporaryArtifactRead | None:
    """Require an exact current grant for the deployment's limited read permission."""
    scope = require_access_scope(request)
    claims = getattr(request.state, "user_claims", None)
    raw_resolver = getattr(request.app.state, "runtime_deployment_principal_grants", None)
    resolver = require_attested_deployment_component(
        request, component_name="principal_grants", candidate=raw_resolver
    )
    permissions = (
        resolver.resolve_claim_permissions(
            claims,
            effective_subject=scope.user_sub,
            effective_tenant_id=scope.tenant_id,
            effective_cell_id=scope.cell_id,
        )
        if type(resolver) is DeploymentPrincipalGrantResolver
        and isinstance(claims, UserIdentityClaims)
        else None
    )
    has_route_permission = RuntimePermission.ARTIFACTS_TEMPORARY_READ in (permissions or ())
    grant_values = request.headers.getlist(_GRANT_HEADER)
    purposes = request.headers.getlist(_PURPOSE_HEADER)
    if not has_route_permission and not grant_values and not purposes:
        return None
    if (
        not has_route_permission
        or not isinstance(claims, UserIdentityClaims)
        or is_fixture_identity_claims(claims)
        or claims.is_expired
        or scope.principal_type != "user"
        or scope.delegation_jti
        or not scope.cell_id
        or len(grant_values) != 1
        or len(purposes) != 1
        or manifest_profile_sha256 is None
    ):
        raise _denied()
    store = getattr(request.app.state, "local_artifact_grants", None)
    if type(store) is not LocalArtifactGrantStore:
        raise _unavailable()
    organization = getattr(request.app.state, "runtime_organization_authority", None)
    principal = getattr(request.state, "organization_principal", None)
    prepared_membership = getattr(request.state, "organization_membership", None)
    revision: int | None = None
    try:
        if type(organization) is OrganizationAuthorityLedger and organization.applies_to(
            scope.tenant_id, scope.cell_id
        ):
            if (
                type(principal) is not OrganizationPrincipal
                or principal.effective_subject != scope.user_sub
                or principal.tenant_id != scope.tenant_id
                or principal.cell_id != scope.cell_id
                or principal.issuer != claims.iss
                or principal.audience != claims.aud
            ):
                raise _denied()
            membership = organization.require_active_subject(
                scope.tenant_id, scope.cell_id, scope.user_sub
            )
            if (
                type(prepared_membership) is not OrganizationMembership
                or membership != prepared_membership
                or membership.principal != principal
            ):
                raise _denied()
            revision = membership.revision
        else:
            if principal is not None:
                raise _unavailable()
            organization = None
        grant_id = _SELECTOR.validate_python(grant_values[0])
        purpose = _SELECTOR.validate_python(purposes[0])
        recipient = ArtifactGrantRecipient(
            issuer=claims.iss,
            audience=claims.aud,
            subject=principal.subject if principal is not None else scope.user_sub,
            tenant_id=scope.tenant_id,
            cell_id=scope.cell_id,
        )
        grant = store.require_current(grant_id)
    except (
        ValidationError,
        TemporaryArtifactGrantRefusedError,
        OrganizationAuthorityDenied,
    ) as exc:
        raise _denied() from exc
    except (TemporaryArtifactGrantUnavailableError, OrganizationAuthorityUnavailable) as exc:
        raise _unavailable() from exc
    if (
        grant.recipient != recipient
        or grant.purpose != purpose
        or grant.artifact_ref.artifact_id != artifact_id
        or grant.artifact_ref.manifest_profile_sha256 != manifest_profile_sha256
    ):
        raise _denied()
    return TemporaryArtifactRead(
        store=store,
        grant=grant,
        claims=claims,
        request=request,
        organization=organization,
        membership_revision=revision,
    )


class TemporaryArtifactEgressMiddleware:
    """Send selected protected artifact bytes through one live release boundary."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        start: Message | None = None
        delivery: _PreparedTemporaryDelivery | None = None
        source: SourceDeliveryMarker | _PreparedSourceUse | None = None
        body_parts: list[bytes] = []
        source_gzip = False
        finished = False
        fence = ExitStack()

        async def mark_not_sent() -> None:
            if delivery is not None:
                try:
                    await to_thread.run_sync(
                        lambda: delivery.mark_send_boundary(may_have_started=False)
                    )
                except RuntimeHTTPError:
                    _LOGGER.exception("Failed to record withheld artifact attempt")

        async def refuse_before_start(exc: RuntimeHTTPError) -> None:
            nonlocal finished
            finished = True
            await mark_not_sent()
            response = problem_response(
                status_code=exc.status_code,
                code=exc.code,
                detail=exc.detail,
                request_id=scope.get("state", {}).get("request_id"),
                instance=scope["path"],
            )
            response.headers["Cache-Control"] = "no-store"
            await response(scope, receive, send)

        async def refuse_response_shape() -> None:
            if delivery is not None:
                await refuse_before_start(_denied())
            else:
                await refuse_before_start(
                    forbidden(
                        "The protected response could not be admitted",
                        code="protected_response_shape_not_admitted",
                    )
                )

        def admit() -> Callable[[], None] | None:
            try:
                with ExitStack() as checks:
                    if (
                        isinstance(source, SourceDeliveryMarker)
                        and source.recipient_request is not None
                    ):
                        checks.enter_context(
                            share_output_memberships(
                                source.recipient_request,
                                fence,
                                source.scope,
                                required=bool(source.output_receipts) or delivery is not None,
                            )
                        )
                    if delivery is not None:
                        delivery.authorization.admit_egress(fence)
                    if source is not None:
                        return source.admit_egress(fence)
            except SourceDeliveryRefusedError as exc:
                raise forbidden(
                    "A current source-use right is required",
                    code="source_delivery_right_not_current",
                ) from exc
            return None

        async def guarded_send(message: Message) -> None:
            nonlocal start, delivery, source, source_gzip, finished
            if finished:
                return
            if message["type"] == "http.response.start":
                state = scope.get("state", {})
                prepared = state.get(_EGRESS_STATE)
                source_marker = state.get(_SOURCE_EGRESS_STATE)
                status = message["status"]
                if 200 <= status < 400 and (prepared is not None or source_marker is not None):
                    if type(prepared) is _PreparedTemporaryDelivery:
                        delivery = prepared
                    if type(source_marker) in (SourceDeliveryMarker, _PreparedSourceUse):
                        source = source_marker
                    status_admitted = (
                        status == 200
                        if prepared is not None
                        else 200 <= status < 300 and status not in (206, 226)
                    )
                    if (
                        not status_admitted
                        or (prepared is not None and delivery is None)
                        or (source_marker is not None and source is None)
                    ):
                        await refuse_response_shape()
                        return
                    source_gzip = delivery is None and any(
                        key == b"content-encoding" and value == b"gzip"
                        for key, value in message.get("headers", [])
                    )
                    start = message
                    return
            if delivery is None and source is None:
                await send(message)
                return
            if start is None or message["type"] != "http.response.body":
                await refuse_response_shape()
                return
            body = message.get("body", b"")
            more_body = bool(message.get("more_body", False))
            if more_body and not body:
                # Nested BaseHTTP adapters can insert empty continuations. They
                # carry no payload and do not change the protected body boundary.
                return
            if (
                (body_parts and body and not source_gzip)
                or (not body_parts and delivery is not None and body != delivery.payload)
                or (start["status"] in (204, 205) and body)
            ):
                await refuse_response_shape()
                return
            if body:
                body_parts.append(body)
            if more_body:
                # For generic source projections the native gzip encoder may
                # send its footer in a separate final fragment.
                return
            payload = body_parts[0] if len(body_parts) == 1 else b"".join(body_parts)
            try:
                source_clock = await to_thread.run_sync(admit)
            except RuntimeHTTPError as exc:
                await refuse_before_start(exc)
                return
            # An expiry during response-header backpressure must allow an empty close.
            start["headers"] = [
                (key, value)
                for key, value in start.get("headers", [])
                if key not in (b"content-length", b"cache-control", b"etag", b"last-modified")
            ]
            start["headers"].append((b"cache-control", b"no-store"))
            if delivery is not None:
                start["headers"].append((_DELIVERY_HEADER, delivery.binding.delivery_id.encode()))
            await send(start)
            finished = True
            try:
                if source_clock is not None:
                    source_clock()
            except SourceDeliveryRefusedError:
                await mark_not_sent()
                await send({"type": "http.response.body", "body": b"", "more_body": False})
                return
            if delivery is not None:
                bound_delivery = delivery
                try:
                    bound_delivery.authorization.require_current_time()
                except RuntimeHTTPError:
                    await mark_not_sent()
                    await send({"type": "http.response.body", "body": b"", "more_body": False})
                    return
                try:
                    await to_thread.run_sync(
                        lambda: bound_delivery.mark_send_boundary(may_have_started=True)
                    )
                    bound_delivery.authorization.require_current_time()
                    if source_clock is not None:
                        source_clock()
                except (RuntimeHTTPError, SourceDeliveryRefusedError):
                    await send({"type": "http.response.body", "body": b"", "more_body": False})
                    return
            await send(
                {
                    "type": "http.response.body",
                    "body": payload,
                    "more_body": False,
                }
            )
            with CancelScope(shield=True):
                await to_thread.run_sync(fence.close)
            if delivery is not None:
                try:
                    await to_thread.run_sync(
                        delivery.authorization.audit_delivery, delivery.binding
                    )
                except (OSError, RuntimeError):
                    _LOGGER.exception("Failed to record delivered temporary artifact")

        try:
            await self._app(scope, receive, guarded_send)
        finally:
            with CancelScope(shield=True):
                await to_thread.run_sync(fence.close)
