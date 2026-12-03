"""Bind authenticated artifact reads to current local grants at the ASGI boundary."""

from __future__ import annotations

import logging
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from anyio import CancelScope, to_thread
from pydantic import TypeAdapter, ValidationError

from polisyos.core.artifacts.manifest import artifact_ref_identity_key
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
from polisyos.runtime.http.services.temporary_artifact_grants import (
    ArtifactGrantRecipient,
    GrantSelector,
    LocalArtifactGrantStore,
    TemporaryArtifactGrant,
    TemporaryArtifactGrantRefusedError,
    TemporaryArtifactGrantUnavailableError,
)

if TYPE_CHECKING:
    from starlette.requests import Request
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

    from polisyos.core.artifacts.ids import ArtifactID
    from polisyos.core.artifacts.manifest import ArtifactRef


_GRANT_HEADER = "X-PolicyOS-Artifact-Grant"
_PURPOSE_HEADER = "X-PolicyOS-Artifact-Purpose"
_EGRESS_STATE = "temporary_artifact_egress"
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

    def require_ref(self, selected_ref: ArtifactRef) -> None:
        """Check the fully qualified CAS selection before reading bytes."""
        if artifact_ref_identity_key(selected_ref) != artifact_ref_identity_key(
            self.grant.artifact_ref
        ):
            raise _denied()

    def mark_delivery(self, payload: bytes) -> None:
        """Bind the prepared response to the outer application egress check."""
        setattr(self.request.state, _EGRESS_STATE, _PreparedTemporaryDelivery(self, payload))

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
            stack.enter_context(self.store.admit_egress(self.grant))
            self.require_current_time()
        except TemporaryArtifactGrantRefusedError as exc:
            raise _denied() from exc
        except TemporaryArtifactGrantUnavailableError as exc:
            raise _unavailable() from exc

    def audit_delivery(self) -> None:
        """Record the source and effective expiry after the body is delivered."""
        grant = self.grant
        record_data_access_audit(
            self.request,
            resource_id=str(grant.artifact_ref.artifact_id),
            tenant_id=grant.recipient.tenant_id,
            metadata={
                "representation": "temporary_artifact_bytes",
                "manifest_profile_sha256": grant.artifact_ref.manifest_profile_sha256,
                "temporary_grant_id": grant.grant_id,
                "appointment_ref": grant.appointment_ref,
                "issued_by": grant.issued_by,
                "purpose": grant.purpose,
                "expires_at": grant.expires_at.isoformat(),
            },
        )


@dataclass(frozen=True, slots=True)
class _PreparedTemporaryDelivery:
    authorization: TemporaryArtifactRead
    payload: bytes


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
    try:
        grant_id = _SELECTOR.validate_python(grant_values[0])
        purpose = _SELECTOR.validate_python(purposes[0])
        recipient = ArtifactGrantRecipient(
            issuer=claims.iss,
            audience=claims.aud,
            subject=scope.user_sub,
            tenant_id=scope.tenant_id,
            cell_id=scope.cell_id,
        )
        grant = store.require_current(grant_id)
    except (ValidationError, TemporaryArtifactGrantRefusedError) as exc:
        raise _denied() from exc
    except TemporaryArtifactGrantUnavailableError as exc:
        raise _unavailable() from exc
    if (
        grant.recipient != recipient
        or grant.purpose != purpose
        or grant.artifact_ref.artifact_id != artifact_id
        or grant.artifact_ref.manifest_profile_sha256 != manifest_profile_sha256
    ):
        raise _denied()
    return TemporaryArtifactRead(store=store, grant=grant, claims=claims, request=request)


class TemporaryArtifactEgressMiddleware:
    """Check the live grant before outward response headers or artifact bytes."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        start: Message | None = None
        delivery: _PreparedTemporaryDelivery | None = None
        payload_received = False
        finished = False
        fence = ExitStack()

        async def refuse_before_start(
            authorization: TemporaryArtifactRead, exc: RuntimeHTTPError
        ) -> None:
            nonlocal finished
            finished = True
            response = problem_response(
                status_code=exc.status_code,
                code=exc.code,
                detail=exc.detail,
                request_id=getattr(authorization.request.state, "request_id", None),
                instance=scope["path"],
            )
            response.headers["Cache-Control"] = "no-store"
            await response(scope, receive, send)

        async def guarded_send(message: Message) -> None:
            nonlocal start, delivery, finished, payload_received
            if finished:
                return
            if message["type"] == "http.response.start":
                prepared = scope.get("state", {}).get(_EGRESS_STATE)
                status = message["status"]
                if type(prepared) is _PreparedTemporaryDelivery and 200 <= status < 400:
                    if status != 200:
                        await refuse_before_start(prepared.authorization, _denied())
                        return
                    delivery = prepared
                    start = message
                    return
            if delivery is None:
                await send(message)
                return
            authorization = delivery.authorization
            if start is None or message["type"] != "http.response.body":
                await refuse_before_start(authorization, _denied())
                return
            body = message.get("body", b"")
            more_body = bool(message.get("more_body", False))
            if (payload_received and (body or more_body)) or (
                not payload_received and body != delivery.payload
            ):
                await refuse_before_start(authorization, _denied())
                return
            if more_body:
                # Stock BaseHTTPMiddleware wraps a whole payload with a terminal empty frame.
                payload_received = True
                return
            try:
                await to_thread.run_sync(authorization.admit_egress, fence)
            except RuntimeHTTPError as exc:
                await refuse_before_start(authorization, exc)
                return
            # An expiry during response-header backpressure must allow an empty close.
            start["headers"] = [
                (key, value) for key, value in start.get("headers", []) if key != b"content-length"
            ]
            await send(start)
            finished = True
            try:
                authorization.require_current_time()
            except RuntimeHTTPError:
                await send({"type": "http.response.body", "body": b"", "more_body": False})
                return
            await send({"type": "http.response.body", "body": delivery.payload, "more_body": False})
            with CancelScope(shield=True):
                await to_thread.run_sync(fence.close)
            try:
                await to_thread.run_sync(authorization.audit_delivery)
            except (OSError, RuntimeError):
                _LOGGER.exception("Failed to record delivered temporary artifact")

        try:
            await self._app(scope, receive, guarded_send)
        finally:
            with CancelScope(shield=True):
                await to_thread.run_sync(fence.close)
