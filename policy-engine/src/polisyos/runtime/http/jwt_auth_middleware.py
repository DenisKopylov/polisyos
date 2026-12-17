"""JWT authentication middleware for PolicyOS runtime HTTP services."""

from __future__ import annotations

import contextvars
import os
from typing import TYPE_CHECKING, Any, cast

from anyio import to_thread
from pydantic import ValidationError

from polisyos.common.logger import get_logger
from polisyos.core.canon import content_hash, fingerprint
from polisyos.core.observability import get_metrics
from polisyos.core.security import (
    AccessScope,
    MFARequiredError,
    PolicyOSRole,
    SPIFFEIdentityProvider,
    TokenValidationError,
    UserIdentityClaims,
    reset_current_access_scope,
    set_current_access_scope,
)
from polisyos.runtime.http.access_audit import (
    RuntimeAuthorizationOutcome,
    emit_runtime_authorization_audit_async,
)
from polisyos.runtime.http.errors import problem_response
from polisyos.runtime.http.security import (
    PUBLIC_DECISION_INDEX_PATH,
    clear_request_auth_context,
    is_fixture_identity_claims,
)
from polisyos.runtime.http.services.organization_authority import (
    OrganizationAuthorityDenied,
    OrganizationAuthorityLedger,
    OrganizationAuthorityUnavailable,
    OrganizationPrincipal,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from starlette.requests import Request as _Request
    from starlette.responses import JSONResponse as _JSONResponse
    from starlette.responses import Response as _Response
    from starlette.types import ASGIApp as _ASGIApp

    from polisyos.core.observability import MetricsRegistry

    class _BaseHTTPMiddleware:
        def __init__(self, app: _ASGIApp) -> None: ...
else:
    try:  # pragma: no cover - optional runtime dependency
        from starlette.middleware.base import BaseHTTPMiddleware as _BaseHTTPMiddleware
        from starlette.requests import Request as _Request
        from starlette.responses import JSONResponse as _JSONResponse
        from starlette.responses import Response as _Response
        from starlette.types import ASGIApp as _ASGIApp
    except ModuleNotFoundError:  # pragma: no cover
        _BaseHTTPMiddleware = object
        _Request = Any
        _Response = Any
        _JSONResponse = None
        _ASGIApp = Any

logger = get_logger("polisyos.security.jwt")


_current_user: contextvars.ContextVar[UserIdentityClaims | None] = contextvars.ContextVar(
    "current_user",
    default=None,
)

_PUBLIC_PATHS = frozenset(
    {
        "/health",
        "/ready",
        "/metrics",
        "/auth/callback",
        "/api/v1/public-decisions/verification",
        PUBLIC_DECISION_INDEX_PATH,
    }
)
_UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


async def _audit_identity_denial(request: _Request, *, reason: str) -> None:
    if request.method.upper() not in _UNSAFE_METHODS:
        return
    await emit_runtime_authorization_audit_async(
        request,
        outcome=RuntimeAuthorizationOutcome.DENY,
        denial_reason=reason,
        raise_on_failure=False,
    )


def _default_metrics() -> MetricsRegistry:
    return get_metrics()


def get_current_user() -> UserIdentityClaims | None:
    """Return current user."""
    return _current_user.get()


class JWTAuthMiddleware(_BaseHTTPMiddleware):
    """Validate Bearer JWT and project claims into request/context."""

    def __init__(
        self,
        app: _ASGIApp,
        *,
        identity_provider: SPIFFEIdentityProvider,
        tenant_header: str = "X-Tenant-ID",
        public_paths: frozenset[str] = _PUBLIC_PATHS,
        expected_cell_id: str | None = None,
        metrics: MetricsRegistry | None = None,
        organization_authority: OrganizationAuthorityLedger | None = None,
    ) -> None:
        if _JSONResponse is None:
            raise RuntimeError("JWTAuthMiddleware requires starlette/fastapi dependencies")
        super().__init__(app)
        self._identity_provider = identity_provider
        self._tenant_header = tenant_header
        self._public_paths = public_paths
        self._metrics = metrics if metrics is not None else _default_metrics()
        if (
            organization_authority is not None
            and type(organization_authority) is not OrganizationAuthorityLedger
        ):
            raise TypeError("organization authority must be the exact local ledger")
        self._organization_authority = organization_authority
        configured_cell_id = os.getenv("POLISYOS_CELL_ID", "").strip()
        self._expected_cell_id = expected_cell_id or configured_cell_id or None

    async def dispatch(
        self,
        request: _Request,
        call_next: Callable[[_Request], Awaitable[_Response]],
    ) -> _Response:
        from polisyos.runtime.http.deployment_security_attestation import (
            require_attested_deployment_component,
            require_attested_deployment_setting,
        )

        path = str(getattr(request.url, "path", ""))
        require_attested_deployment_setting(
            request,
            setting_name="identity_public_paths",
            candidate=self._public_paths,
            expected=_PUBLIC_PATHS,
        )
        if path in self._public_paths:
            return await call_next(request)
        request_id = getattr(getattr(request, "state", object()), "request_id", None)

        auth_header = request.headers.get("authorization", "")
        if not auth_header.startswith("Bearer "):
            await _audit_identity_denial(request, reason="missing_bearer_token")
            clear_request_auth_context(request.state)
            return problem_response(
                status_code=401,
                code="missing_bearer_token",
                detail="Authorization header must contain a Bearer token",
                request_id=request_id,
                instance=path,
                error="missing_bearer_token",
            )

        token = auth_header[7:].strip()
        if not token:
            await _audit_identity_denial(request, reason="missing_bearer_token")
            clear_request_auth_context(request.state)
            return problem_response(
                status_code=401,
                code="missing_bearer_token",
                detail="Authorization header must contain a non-empty Bearer token",
                request_id=request_id,
                instance=path,
                error="missing_bearer_token",
            )

        identity_provider = cast(
            "SPIFFEIdentityProvider",
            require_attested_deployment_component(
                request,
                component_name="identity_provider",
                candidate=self._identity_provider,
            ),
        )
        try:
            claims = identity_provider.extract_user_claims(
                token,
                expected_cell_id=self._expected_cell_id,
            )
        except MFARequiredError as exc:
            self._metrics.record_identity_failure(reason="mfa_required", provider="keycloak")
            logger.warning("JWT rejected due to missing MFA: %s", exc)
            await _audit_identity_denial(request, reason="mfa_required")
            clear_request_auth_context(request.state)
            return problem_response(
                status_code=403,
                code="mfa_required",
                detail=str(exc),
                request_id=request_id,
                instance=path,
                error="mfa_required",
            )
        except TokenValidationError as exc:
            self._metrics.record_identity_failure(reason="invalid_token", provider="keycloak")
            logger.warning("JWT authentication failed: %s", exc)
            await _audit_identity_denial(request, reason="invalid_token")
            clear_request_auth_context(request.state)
            return problem_response(
                status_code=401,
                code="invalid_token",
                detail=str(exc),
                request_id=request_id,
                instance=path,
                error="invalid_token",
            )
        except (AttributeError, KeyError, RuntimeError, TypeError, ValueError) as exc:
            self._metrics.record_identity_failure(reason="identity_error", provider="keycloak")
            logger.exception("Unexpected JWT authentication error")
            await _audit_identity_denial(request, reason="invalid_token")
            clear_request_auth_context(request.state)
            return problem_response(
                status_code=401,
                code="invalid_token",
                detail=str(exc),
                request_id=request_id,
                instance=path,
                error="invalid_token",
            )

        if is_fixture_identity_claims(claims):
            self._metrics.record_identity_failure(
                reason="fixture_identity_forbidden",
                provider="keycloak",
            )
            await _audit_identity_denial(request, reason="fixture_identity_forbidden")
            clear_request_auth_context(request.state)
            return problem_response(
                status_code=401,
                code="fixture_identity_forbidden",
                detail="Identity providers may not return development fixture claims",
                request_id=request_id,
                instance=path,
                error="fixture_identity_forbidden",
            )

        header_tenant = request.headers.get(self._tenant_header)
        if header_tenant and header_tenant != claims.tenant_id:
            await _audit_identity_denial(request, reason="tenant_binding_mismatch")
            clear_request_auth_context(request.state)
            return problem_response(
                status_code=403,
                code="tenant_binding_mismatch",
                detail=(
                    f"Header {self._tenant_header}={header_tenant!r} does not match token tenant"
                ),
                request_id=request_id,
                instance=path,
                error="tenant_binding_mismatch",
            )

        directory = self._organization_authority
        if directory is not None:
            try:
                # A tenant using the directory cannot regain bearer-only roles by
                # selecting a cell without a feed. Resolve membership in the exact cell below.
                managed = await to_thread.run_sync(directory.applies_to, claims.tenant_id, None)
                if managed:
                    principal = OrganizationPrincipal.from_claims(claims)
                    membership = await to_thread.run_sync(
                        directory.require_active_subject,
                        principal.tenant_id,
                        principal.cell_id,
                        principal.effective_subject,
                    )
                    if membership.principal != principal:
                        raise OrganizationAuthorityDenied("organization_identity_binding_mismatch")
                    if PolicyOSRole.ADMIN in membership.roles and not claims.mfa_verified:
                        raise OrganizationAuthorityDenied("organization_admin_mfa_required")
                    request.state.organization_principal = principal
                    request.state.organization_membership = membership
                    claims = claims.model_copy(
                        update={"sub": principal.effective_subject, "roles": membership.roles}
                    )
            except (OrganizationAuthorityDenied, ValidationError) as exc:
                reason = (
                    str(exc)
                    if isinstance(exc, OrganizationAuthorityDenied)
                    else "organization_identity_incomplete"
                )
                await _audit_identity_denial(request, reason=reason)
                clear_request_auth_context(request.state)
                return problem_response(
                    status_code=403,
                    code=reason,
                    detail="Current membership is required for this organization",
                    request_id=request_id,
                    instance=path,
                )
            except OrganizationAuthorityUnavailable:
                return problem_response(
                    status_code=503,
                    code="organization_directory_unavailable",
                    detail="Current membership could not be read",
                    request_id=request_id,
                    instance=path,
                )
        request.state.user_claims = claims
        path_parts = path.strip("/").split("/")
        is_private_governance_reader = (
            len(path_parts) == 6
            and path_parts[:4] == ["api", "v1", "debug", "runs"]
            and bool(path_parts[4])
            and path_parts[5] == "governance"
        )
        if request.method == "GET" and (path == "/api/v1/auth/me" or is_private_governance_reader):
            credential_id = (
                ("jwt_id", claims.jti)
                if claims.jti
                else ("verified_token_digest", content_hash(token))
            )
            request.state.auth_me_verified_credential = fingerprint(
                [
                    "polisyos.runtime.auth-me.credential.v1",
                    claims.iss,
                    claims.aud,
                    claims.iat,
                    claims.exp,
                    credential_id,
                ],
                prefix=True,
            )
        request.state.authenticated_tenant_id = claims.tenant_id
        request.state.access_scope = AccessScope.from_user_claims(claims)

        user_token = _current_user.set(claims)
        scope_token = set_current_access_scope(request.state.access_scope)
        try:
            return await call_next(request)
        finally:
            _current_user.reset(user_token)
            reset_current_access_scope(scope_token)


__all__ = [
    "JWTAuthMiddleware",
    "SPIFFEIdentityProvider",
    "TokenValidationError",
    "UserIdentityClaims",
    "get_current_user",
]
