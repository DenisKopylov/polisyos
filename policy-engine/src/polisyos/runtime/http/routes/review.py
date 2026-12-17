"""Public routes review module API."""

from __future__ import annotations

import asyncio
import hashlib
import json
from contextlib import ExitStack, asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, cast

from anyio import CancelScope, fail_after, to_thread
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from polisyos.core.security import (
    TENANT_HEADER,
    AccessScope,
    AuthzInput,
    MFARequiredError,
    MissingTenantHeaderError,
    PolicyOSRole,
    TenantRoutingError,
    TokenValidationError,
    resolve_routing,
)
from polisyos.runtime.http.access_audit import RuntimeAuthorizationAuditError
from polisyos.runtime.http.authorization import ORGANIZATION_APPOINTMENT_AUTHORIZATION_SOURCE
from polisyos.runtime.http.authz_middleware import RuntimePrincipalAuthzInput
from polisyos.runtime.http.container import (
    resolve_review_collaboration_hub,
    resolve_runtime_access_audit,
    resolve_runtime_api_context,
    resolve_runtime_rate_limiter,
    resolve_runtime_review_opa_guard,
    resolve_runtime_security,
)
from polisyos.runtime.http.deployment_security_attestation import (
    DeploymentSecurityAttestationError,
    require_attested_deployment_component,
    require_installed_deployment_security,
)
from polisyos.runtime.http.errors import (
    RuntimeDependencyTimeoutError,
    RuntimeDependencyUnavailableError,
    RuntimeHTTPError,
)
from polisyos.runtime.http.permissions import RuntimePermission, permissions_for_roles
from polisyos.runtime.http.security import (
    RuntimeSecurityConfig,
    build_fixture_identity_claims,
    is_fixture_identity_claims,
)
from polisyos.runtime.http.services.channel_contracts import validate_review_snapshot_json
from polisyos.runtime.http.services.organization_authority import (
    OrganizationAuthorityDenied,
    OrganizationAuthorityLedger,
    OrganizationAuthorityUnavailable,
    OrganizationPrincipal,
)
from polisyos.runtime.http.services.source_retirement import (
    SourceDeliveryRefusedError,
    prepare_source_delivery,
    share_output_memberships,
)
from polisyos.runtime.http.services.temporary_artifact_grants import (
    ArtifactGrantRecipient,
    LocalArtifactGrantStore,
    ReviewResourceBinding,
    TemporaryArtifactGrant,
    TemporaryArtifactGrantRefusedError,
    TemporaryArtifactGrantUnavailableError,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect
    from starlette.websockets import WebSocketState

    from polisyos.runtime.http.authz_middleware import OPAClient
    from polisyos.runtime.http.cell_router_middleware import CellRegistry
    from polisyos.runtime.http.jwt_auth_middleware import SPIFFEIdentityProvider
    from polisyos.runtime.http.services.review_collaboration import (
        ReviewChannel,
        ReviewCollaborationHub,
    )
else:
    try:  # pragma: no cover - optional runtime dependency
        from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect
        from starlette.websockets import WebSocketState
    except ModuleNotFoundError:  # pragma: no cover
        APIRouter = cast("Any", None)
        Query = cast("Any", None)
        WebSocket = cast("Any", Any)
        WebSocketDisconnect = cast("Any", Exception)


def _build_router() -> APIRouter:
    if APIRouter is None:  # pragma: no cover - runtime dependency guard
        raise RuntimeError("runtime HTTP routes require FastAPI to be installed")
    return APIRouter(prefix="/api/v1/review", tags=["review-collaboration"])


router = _build_router()
_VALID_CHANNELS = {"review.cursor", "review.lock", "review.presence"}


@dataclass(frozen=True, slots=True)
class _ReviewSocketSecurityContext:
    claims: Any
    scope: AccessScope
    tenant_id: str
    cell_id: str | None
    headers: dict[str, str]
    organization_authority: OrganizationAuthorityLedger | None = None
    organization_principal: OrganizationPrincipal | None = None


def _require_review_permission(
    directory: OrganizationAuthorityLedger,
    principal: OrganizationPrincipal,
    roles: frozenset[PolicyOSRole],
    run_id: str | None,
) -> None:
    decision = directory.appointments.decide(
        principal.tenant_id,
        principal.cell_id,
        principal.effective_subject,
        RuntimePermission.RUNS_REVIEW,
        resource_kind="runtime.review.run",
        resource_id=run_id,
    )
    if decision is not None:
        if decision.status != "allowed":
            raise OrganizationAuthorityDenied(decision.reason)
    elif RuntimePermission.RUNS_REVIEW not in permissions_for_roles(roles):
        raise OrganizationAuthorityDenied("organization_review_permission_required")


_REVIEW_REFUSALS = (
    OrganizationAuthorityDenied,
    OrganizationAuthorityUnavailable,
    ValidationError,
    TemporaryArtifactGrantRefusedError,
    TemporaryArtifactGrantUnavailableError,
    SourceDeliveryRefusedError,
    RuntimeHTTPError,
    RuntimeAuthorizationAuditError,
    OSError,
    TimeoutError,
)


class _OrganizationReviewSocket:
    """Give each review transport one verified audience and one immutable view."""

    def __init__(
        self,
        websocket: WebSocket,
        context: _ReviewSocketSecurityContext,
        channel: str,
        logical_review_id: str,
        run_id: str | None,
    ) -> None:
        self._websocket = websocket
        self._context = context
        self._channel = channel
        self._review_id = logical_review_id
        self._run_id = run_id
        self._grant: TemporaryArtifactGrant | None = None
        self._store: LocalArtifactGrantStore | None = None
        self._binding: ReviewResourceBinding | None = None
        self._owner_loop = asyncio.get_running_loop()
        self._send_lock = asyncio.Lock()
        self._closed = False
        websocket.state.user_claims = context.claims
        websocket.state.access_scope = context.scope

    def bind(self) -> None:
        """Match the complete client selection to a grant supplied by its owner."""
        context = self._context
        query = self._websocket.query_params
        selectors = ("review_grant_id", "resource_id", "audience")
        if any(
            len(query.getlist(key)) > 1 for key in (*selectors, "channel", "review_id", "run_id")
        ):
            raise OrganizationAuthorityDenied("review_selector_ambiguous")
        if not any(key in query for key in selectors):
            return
        if not all(query.get(key) for key in selectors):
            raise OrganizationAuthorityDenied("review_selector_incomplete")
        binding = ReviewResourceBinding(
            review_id=self._review_id,
            run_id=self._run_id,
            resource_id=query["resource_id"],
            audience=query["audience"],
        )
        self._binding = binding
        store = getattr(self._websocket.app.state, "local_artifact_grants", None)
        if (
            type(store) is not LocalArtifactGrantStore
            or not context.cell_id
            or is_fixture_identity_claims(context.claims)
            or context.scope.cell_id != context.cell_id
            or context.scope.tenant_id != context.tenant_id
        ):
            raise OrganizationAuthorityDenied("review_identity_unqualified")
        principal = context.organization_principal
        recipient = ArtifactGrantRecipient(
            issuer=context.claims.iss,
            audience=context.claims.aud,
            subject=principal.subject if principal else context.scope.user_sub,
            tenant_id=context.tenant_id,
            cell_id=context.cell_id,
        )
        grant = store.require_current(query["review_grant_id"])
        if grant.review != binding or grant.recipient != recipient:
            raise OrganizationAuthorityDenied("review_grant_not_applicable")
        self._store, self._grant = store, grant

    @property
    def room(self) -> str:
        """Share signals only between readers admitted to the very same edition."""
        grant = self._grant
        view = (
            (
                self._binding.resource_id,
                self._binding.audience,
                grant.purpose,
                str(grant.artifact_ref.artifact_id),
                grant.artifact_ref.manifest_profile_sha256,
            )
            if grant and self._binding
            else None
        )
        key = json.dumps(
            (self._context.tenant_id, self._context.cell_id, self._review_id, self._run_id, view)
        )
        return f"org-review:{hashlib.sha256(key.encode()).hexdigest()}"

    @property
    def artifact_id(self) -> str | None:
        """Return the owner-selected artifact for the existing action decision."""
        return str(self._grant.artifact_ref.artifact_id) if self._grant else None

    def matches(self, payload: dict[str, Any]) -> bool:
        """Refuse rebinding through messages on either kind of connection."""
        if "review_grant_id" in payload or payload.get("run_id", self._run_id) != self._run_id:
            return False
        if self._binding is None:
            return (
                payload.get("review_id", self._review_id) == self._review_id
                and "resource_id" not in payload
                and "audience" not in payload
            )
        return all(
            payload.get(key) == value
            for key, value in self._binding.model_dump(exclude={"run_id"}).items()
        )

    def _audit(self, operation: str, outcome: str) -> None:
        if self._binding is None:
            return
        audit = resolve_runtime_access_audit(self._websocket)
        if audit is None:
            raise OrganizationAuthorityDenied("review_audit_unavailable")
        audit.append(
            {
                "event_type": "runtime.review.resource.v1",
                "ts": datetime.now(UTC).isoformat(),
                "actor": self._context.scope.user_sub,
                "tenant_id": self._context.tenant_id,
                "cell_id": self._context.cell_id,
                **self._binding.model_dump(mode="json"),
                "channel": self._channel,
                "operation": operation,
                "outcome": outcome,
                "artifact_id": self.artifact_id,
                "manifest_profile_sha256": self._grant.artifact_ref.manifest_profile_sha256
                if self._grant
                else None,
                "purpose": self._grant.purpose if self._grant else None,
            }
        )

    def _prepare_delivery(self, stack: ExitStack, operation: str) -> Callable[[], None]:
        context = self._context
        directory = context.organization_authority
        grant = self._grant
        check_source = None
        with share_output_memberships(
            self._websocket, stack, context.scope, required=grant is not None
        ):
            if directory is not None and directory.applies_to(context.tenant_id, context.cell_id):
                who = context.organization_principal
                if who is None:
                    raise OrganizationAuthorityDenied("organization_review_identity_unqualified")
                membership = stack.enter_context(
                    directory.hold_active_subject(who.tenant_id, who.cell_id, who.effective_subject)
                )
                if membership.principal != who or (
                    PolicyOSRole.ADMIN in membership.roles and not context.claims.mfa_verified
                ):
                    raise OrganizationAuthorityDenied("organization_review_identity_changed")
                _require_review_permission(directory, who, membership.roles, self._run_id)
                self._websocket.state.organization_membership = membership
            if grant is not None:
                if self._store is None or self._binding is None:
                    raise OrganizationAuthorityDenied("review_grant_unavailable")
                marker = prepare_source_delivery(
                    self._websocket,
                    grant.artifact_ref,
                    purpose=grant.purpose,
                    recheck_recipient=True,
                    review_audience=self._binding.audience,
                )
                if marker is None:
                    raise OrganizationAuthorityDenied("review_source_unavailable")
                stack.enter_context(self._store.admit_egress(grant))
                check_source = marker.admit_egress(stack)

        def check_time() -> None:
            if context.claims.is_expired or (grant and grant.expires_at <= datetime.now(UTC)):
                raise OrganizationAuthorityDenied("review_identity_or_grant_expired")
            if check_source is not None:
                check_source()

        check_time()
        self._audit(operation, "admitted")
        return check_time

    @asynccontextmanager
    async def admitted(self, operation: str) -> AsyncIterator[None]:
        """Hold approvals through one registration, state change or send."""
        stack = ExitStack()
        try:
            check = await to_thread.run_sync(self._prepare_delivery, stack, operation)
            check()
            with fail_after(2):
                yield
        finally:
            with CancelScope(shield=True):
                await to_thread.run_sync(stack.close)

    async def refuse(self, operation: str) -> None:
        """Keep a denial separate from the message contents and close once."""
        with suppress(*_REVIEW_REFUSALS):
            await to_thread.run_sync(self._audit, operation, "denied")
        await self.close(code=4403, reason="Review access is no longer current")

    async def send_json(self, data: dict[str, Any]) -> None:
        """Deliver on the receiver's loop even if a different participant triggered it."""
        if asyncio.get_running_loop() is self._owner_loop:
            await self._send_on_owner(data)
            return
        if self._owner_loop.is_closed():
            raise OrganizationAuthorityDenied("review_transport_closed")
        sent = asyncio.run_coroutine_threadsafe(self._send_on_owner(data), self._owner_loop)
        await asyncio.wrap_future(sent)

    async def _send_on_owner(self, data: dict[str, Any]) -> None:
        async with self._send_lock:
            await self._send_snapshot(data)

    async def _send_snapshot(self, data: dict[str, Any]) -> None:
        try:
            if (
                self._closed
                or data.get("review_id") != self.room
                or data.get("channel") != self._channel
                or "resource_id" in data
                or "audience" in data
            ):
                raise OrganizationAuthorityDenied("review_room_changed")
            payload = {**data, "review_id": self._review_id}
            if self._binding is not None:
                payload.update(self._binding.model_dump(exclude={"run_id"}))
            payload = validate_review_snapshot_json(json.dumps(payload)).model_dump(mode="json")
            async with self.admitted("websocket.send"):
                await self._websocket.send_json(payload)
        except _REVIEW_REFUSALS as exc:
            await self.refuse("websocket.send")
            raise OrganizationAuthorityDenied("organization_review_delivery_refused") from exc

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        """Close the underlying connection."""
        if not self._closed:
            self._closed = True
            if self._websocket.application_state != WebSocketState.DISCONNECTED:
                await self._websocket.close(code=code, reason=reason)


def _get_review_collaboration_hub(websocket: WebSocket) -> ReviewCollaborationHub:
    hub = resolve_review_collaboration_hub(websocket)
    if hub is not None:
        return hub
    raise RuntimeDependencyUnavailableError("review collaboration hub is not initialized")


def _get_runtime_security_config(websocket: WebSocket) -> RuntimeSecurityConfig:
    config = resolve_runtime_security(websocket)
    if config is None:
        raise RuntimeDependencyUnavailableError("runtime security config is not initialized")
    return config


def _resolve_run_id(review_id: str, explicit_run_id: str | None) -> str | None:
    if explicit_run_id:
        return explicit_run_id
    if review_id.startswith("run:"):
        parts = review_id.split(":")
        if len(parts) >= 2 and parts[1]:
            return parts[1]
    return None


def _get_review_opa_guard(websocket: WebSocket) -> Any:
    return resolve_runtime_review_opa_guard(websocket)


_BROWSER_REVIEW_PROTOCOL = "policyos.review.v1"


class _BrowserReviewLogin(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    type: Literal["review.authenticate"]
    access_token: SecretStr = Field(min_length=1, max_length=16384)


async def _browser_review_token(websocket: WebSocket) -> str | None:
    """Read one private login frame before a browser can register with the hub."""
    if "authorization" in websocket.headers:
        await websocket.close(code=4401, reason="Ambiguous review login")
        return None
    await websocket.accept(subprotocol=_BROWSER_REVIEW_PROTOCOL)
    try:
        with fail_after(5):
            frame = await websocket.receive()
        if frame["type"] == "websocket.disconnect":
            return None
        text = frame.get("text")
        if isinstance(text, str) and len(text) <= 18000:
            login = _BrowserReviewLogin.model_validate_json(text)
            return login.access_token.get_secret_value()
    except (ValidationError, TimeoutError):
        pass
    await websocket.close(code=4401, reason="Review login required")
    return None


async def _authenticate_review_socket(websocket: WebSocket) -> _ReviewSocketSecurityContext | None:
    try:
        require_installed_deployment_security(websocket)
    except DeploymentSecurityAttestationError:
        await websocket.close(code=4503, reason="Deployment security attestation failed")
        return None
    config = _get_runtime_security_config(websocket)
    headers = {str(key).lower(): value for key, value in websocket.headers.items()}
    auth_header = headers.get("authorization", "")
    claims = None

    browser_login = _BROWSER_REVIEW_PROTOCOL in websocket.scope.get("subprotocols", ())
    if browser_login or auth_header.startswith("Bearer "):
        token = await _browser_review_token(websocket) if browser_login else auth_header[7:].strip()
        if token is None:
            return None
        if not token or config.identity_provider is None:
            await websocket.close(code=4401, reason="Missing or unsupported bearer token")
            return None
        try:
            identity_provider = cast(
                "SPIFFEIdentityProvider",
                require_attested_deployment_component(
                    websocket,
                    component_name="identity_provider",
                    candidate=config.identity_provider,
                ),
            )
            claims = identity_provider.extract_user_claims(token)
        except DeploymentSecurityAttestationError:
            await websocket.close(
                code=4503,
                reason="Deployment security attestation failed",
            )
            return None
        except MFARequiredError:
            await websocket.close(code=4403, reason="MFA required")
            return None
        except TokenValidationError:
            await websocket.close(code=4401, reason="Invalid bearer token")
            return None
        except (AttributeError, KeyError, RuntimeError, TypeError, ValueError):
            await websocket.close(code=4401, reason="Invalid bearer token")
            return None
        if is_fixture_identity_claims(claims):
            await websocket.close(
                code=4401,
                reason="Fixture identity is development-only",
            )
            return None
    elif config.allow_fixture_identity:
        claims = build_fixture_identity_claims()
    else:
        await websocket.close(code=4401, reason="Authentication required")
        return None

    tenant_header = headers.get(TENANT_HEADER.lower())
    if tenant_header and tenant_header != claims.tenant_id:
        await websocket.close(code=4403, reason="Tenant binding mismatch")
        return None

    effective_tenant_id = claims.tenant_id or tenant_header
    if not effective_tenant_id:
        await websocket.close(code=4401, reason="Tenant scope is required")
        return None

    if config.cell_registry is None:
        return _ReviewSocketSecurityContext(
            claims=claims,
            scope=AccessScope.from_user_claims(claims),
            tenant_id=effective_tenant_id,
            cell_id=claims.cell_id,
            headers=headers,
        )

    routing_headers = dict(headers)
    routing_headers[TENANT_HEADER] = effective_tenant_id
    try:
        cell_registry = cast(
            "CellRegistry",
            require_attested_deployment_component(
                websocket,
                component_name="cell_registry",
                candidate=config.cell_registry,
            ),
        )
        routing = resolve_routing(
            headers=routing_headers,
            registry=cell_registry,
            tenant_header=TENANT_HEADER,
        )
    except MissingTenantHeaderError:
        await websocket.close(code=4401, reason="Tenant scope is required")
        return None
    except TenantRoutingError:
        await websocket.close(code=4403, reason="Unknown tenant route")
        return None

    if claims.cell_id and claims.cell_id != routing.cell_id:
        await websocket.close(code=4403, reason="Cell binding mismatch")
        return None

    directory = getattr(websocket.app.state, "runtime_organization_authority", None)
    principal = None
    if type(directory) is OrganizationAuthorityLedger:
        try:
            if await to_thread.run_sync(directory.applies_to, routing.tenant_id, None):
                if not routing.cell_id or claims.cell_id != routing.cell_id:
                    raise OrganizationAuthorityDenied("organization_identity_binding_mismatch")
                principal = OrganizationPrincipal.from_claims(claims)
                member = await to_thread.run_sync(
                    directory.require_active_subject,
                    routing.tenant_id,
                    routing.cell_id,
                    principal.effective_subject,
                )
                if member.principal != principal:
                    raise OrganizationAuthorityDenied("organization_identity_binding_mismatch")
                if PolicyOSRole.ADMIN in member.roles and not claims.mfa_verified:
                    raise OrganizationAuthorityDenied("organization_admin_mfa_required")
                claims = claims.model_copy(
                    update={"sub": principal.effective_subject, "roles": member.roles}
                )
        except (OrganizationAuthorityDenied, ValidationError):
            await websocket.close(code=4403, reason="Current organization membership required")
            return None
        except OrganizationAuthorityUnavailable:
            await websocket.close(code=4503, reason="Current organization membership unavailable")
            return None

    return _ReviewSocketSecurityContext(
        claims=claims,
        scope=AccessScope.from_user_claims(claims),
        tenant_id=routing.tenant_id,
        cell_id=routing.cell_id,
        headers=headers,
        organization_authority=directory
        if type(directory) is OrganizationAuthorityLedger
        else None,
        organization_principal=principal,
    )


async def _authorize_review_action(
    websocket: WebSocket,
    *,
    security_ctx: _ReviewSocketSecurityContext,
    channel: str,
    review_id: str,
    run_id: str | None,
    action: str,
    artifact_id: str | None = None,
) -> bool:
    try:
        require_installed_deployment_security(websocket)
    except DeploymentSecurityAttestationError:
        await websocket.close(code=4503, reason="Deployment security attestation failed")
        return False
    principal = security_ctx.organization_principal
    directory = security_ctx.organization_authority
    scope = security_ctx.scope
    resolved_run_id = _resolve_run_id(review_id, run_id)
    if directory is not None:
        try:
            if security_ctx.claims.is_expired:
                raise OrganizationAuthorityDenied("organization_identity_expired")
            if await to_thread.run_sync(
                directory.applies_to, security_ctx.tenant_id, security_ctx.cell_id
            ):
                if principal is None:
                    raise OrganizationAuthorityDenied("organization_review_identity_unqualified")
                member = await to_thread.run_sync(
                    directory.require_active_subject,
                    principal.tenant_id,
                    principal.cell_id,
                    principal.effective_subject,
                )
                if PolicyOSRole.ADMIN in member.roles and not security_ctx.claims.mfa_verified:
                    raise OrganizationAuthorityDenied("organization_admin_mfa_required")
                await to_thread.run_sync(
                    _require_review_permission, directory, principal, member.roles, resolved_run_id
                )
                scope = AccessScope.from_user_claims(
                    security_ctx.claims.model_copy(update={"roles": member.roles})
                )
        except OrganizationAuthorityDenied:
            await websocket.close(
                code=4403, reason="Current organization review permission required"
            )
            return False
        except OrganizationAuthorityUnavailable:
            await websocket.close(
                code=4503, reason="Current organization review permission unavailable"
            )
            return False
    runtime_ctx = resolve_runtime_api_context(websocket)
    resource_tenant_id = security_ctx.tenant_id
    if principal is not None and resolved_run_id:
        implied = _resolve_run_id(review_id, None)
        if runtime_ctx is None or (implied and implied != resolved_run_id):
            await websocket.close(code=4403, reason="Review run binding mismatch")
            return False
    if runtime_ctx is not None and resolved_run_id:
        try:
            run = runtime_ctx.run_index.get_run(resolved_run_id)
        except KeyError:
            await websocket.close(code=4404, reason="Review run not found")
            return False
        if (
            not run.details.tenant_id
            or run.details.tenant_id != security_ctx.scope.tenant_id
            or (principal is not None and run.details.cell_id != security_ctx.cell_id)
        ):
            await websocket.close(code=4403, reason="Cross-tenant review access denied")
            return False
        resource_tenant_id = run.details.tenant_id

    config = _get_runtime_security_config(websocket)
    if config.opa_client is None:
        return True
    try:
        opa_client = cast(
            "OPAClient",
            require_attested_deployment_component(
                websocket,
                component_name="opa_client",
                candidate=config.opa_client,
            ),
        )
    except DeploymentSecurityAttestationError:
        await websocket.close(code=4503, reason="Deployment security attestation failed")
        return False

    authz_input = AuthzInput.for_http_request(
        request_method="WEBSOCKET",
        request_path="/api/v1/review/live",
        request_headers=security_ctx.headers,
        scope=scope,
        resource_tenant_id=resource_tenant_id,
        resource_kind=f"runtime.review.{channel}.{action}",
        resource_artifact_id=artifact_id
        or ((resolved_run_id or "") if principal is not None else ""),
    )
    if principal is not None:
        authz_input = RuntimePrincipalAuthzInput.from_verified_principal(
            base_input=authz_input,
            principal_permissions=(RuntimePermission.RUNS_REVIEW,),
            authorization_source=ORGANIZATION_APPOINTMENT_AUTHORIZATION_SOURCE,
        )
    guard = _get_review_opa_guard(websocket)
    try:
        if guard is not None:
            result = await guard.run(opa_client.check, authz_input)
        else:
            result = await opa_client.check(authz_input)
    except RuntimeDependencyTimeoutError:
        await websocket.close(code=4504, reason="Review authorization dependency timed out")
        return False
    except RuntimeDependencyUnavailableError:
        await websocket.close(code=4503, reason="Review authorization dependency unavailable")
        return False
    if "OPA_UNREACHABLE" in result.reasons:
        if guard is not None:
            guard.record_failure()
        await websocket.close(code=4503, reason="Review authorization dependency unavailable")
        return False
    if result.is_allowed:
        return True
    await websocket.close(code=4403, reason="Review authorization denied")
    return False


if router is not None:

    @router.websocket("/live")
    async def review_live(
        websocket: WebSocket,
        channel: str = Query(...),
        review_id: str = Query(..., min_length=1),
        run_id: str | None = Query(default=None),
        participant_id: str | None = Query(default=None),
        display_name: str | None = Query(default=None),
        accent_color: str | None = Query(default=None),
    ) -> None:
        if channel not in _VALID_CHANNELS:
            await websocket.close(code=4400, reason="Unsupported collaboration channel")
            return

        security_ctx = await _authenticate_review_socket(websocket)
        if security_ctx is None:
            return
        rate_limiter = resolve_runtime_rate_limiter(websocket)
        if rate_limiter is not None:
            allowed, _ = rate_limiter.check_request(
                tenant_id=security_ctx.tenant_id,
                method="GET",
                path="/api/v1/review/live",
            )
            if not allowed:
                await websocket.close(code=4429, reason="Review live stream rate limit exceeded")
                return
            acquired, _ = rate_limiter.acquire_live_stream(
                tenant_id=security_ctx.tenant_id,
                path="/api/v1/review/live",
            )
            if not acquired:
                await websocket.close(code=4429, reason="Too many concurrent review live streams")
                return
        else:
            acquired = False
        transport = _OrganizationReviewSocket(
            websocket, security_ctx, channel, review_id, _resolve_run_id(review_id, run_id)
        )
        session = None
        hub = _get_review_collaboration_hub(websocket)
        operation = "websocket.connect"
        try:
            await to_thread.run_sync(transport.bind)
            for action in ("connect", "subscribe"):
                if not await _authorize_review_action(
                    websocket,
                    security_ctx=security_ctx,
                    channel=channel,
                    review_id=review_id,
                    run_id=run_id,
                    action=action,
                    artifact_id=transport.artifact_id,
                ):
                    await transport.refuse(operation)
                    return
            participant_value = (
                participant_id
                if is_fixture_identity_claims(security_ctx.claims) and participant_id
                else security_ctx.claims.sub
            )
            async with transport.admitted(operation):
                if websocket.application_state == WebSocketState.CONNECTING:
                    await websocket.accept()
                session = hub.build_session(
                    channel=cast("ReviewChannel", channel),
                    display_name=display_name
                    or security_ctx.claims.email
                    or security_ctx.claims.sub,
                    participant_id=participant_value,
                    review_id=transport.room,
                    run_id=_resolve_run_id(review_id, run_id),
                    accent_color=accent_color,
                )
                outgoing = await hub.register(transport, session)
            await hub.dispatch(outgoing)
            operation = "websocket.message"
            while websocket.application_state == WebSocketState.CONNECTED:
                raw_payload = await websocket.receive_text()
                try:
                    payload = json.loads(raw_payload) if raw_payload else {}
                except json.JSONDecodeError:
                    payload = {}
                if not isinstance(payload, dict):
                    payload = {}
                if not transport.matches(payload):
                    raise OrganizationAuthorityDenied("review_message_selector_changed")
                message_type = str(payload.get("type") or "message").strip().lower() or "message"
                if not await _authorize_review_action(
                    websocket,
                    security_ctx=security_ctx,
                    channel=channel,
                    review_id=review_id,
                    run_id=run_id,
                    action=f"message.{message_type}",
                    artifact_id=transport.artifact_id,
                ):
                    await transport.refuse(operation)
                    break
                async with transport.admitted(operation):
                    outgoing = await hub.handle_message(session, payload, websocket=transport)
                await hub.dispatch(outgoing)
        except WebSocketDisconnect:
            pass
        except _REVIEW_REFUSALS:
            await transport.refuse(operation)
        finally:
            if session is not None:
                await hub.dispatch(await hub.unregister(session))
            if acquired and rate_limiter is not None:
                rate_limiter.release_live_stream(
                    tenant_id=security_ctx.tenant_id,
                    path="/api/v1/review/live",
                )
