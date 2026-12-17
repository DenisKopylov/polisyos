"""Public routes auth module API."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field

from polisyos.core.canon import fingerprint
from polisyos.core.contracts.runtime import ApiMeta  # Pydantic resolves at runtime
from polisyos.core.security import PolicyOSRole, UserIdentityClaims
from polisyos.runtime.http.authorization import (
    DeploymentPrincipalGrantResolver,
    mutating_route_permissions,
    organization_action_summary,
)
from polisyos.runtime.http.dependencies import build_meta
from polisyos.runtime.http.deployment_security_attestation import (
    require_attested_deployment_component,
)
from polisyos.runtime.http.errors import service_unavailable, unauthorized
from polisyos.runtime.http.permissions import RuntimePermission, permissions_for_roles
from polisyos.runtime.http.services.organization_authority import (
    OrganizationAuthorityLedger,
    OrganizationAuthorityUnavailable,
    OrganizationMembership,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from fastapi import APIRouter, Request, Response
else:
    try:  # pragma: no cover - optional runtime dependency
        from fastapi import APIRouter, Request, Response
    except ModuleNotFoundError:  # pragma: no cover
        APIRouter = cast("Any", None)
        Request = cast("Any", object)
        Response = cast("Any", object)


def _build_router() -> APIRouter:
    if APIRouter is None:  # pragma: no cover - runtime dependency guard
        raise RuntimeError("runtime HTTP routes require FastAPI to be installed")
    return APIRouter(prefix="/api/v1/auth", tags=["runtime-auth"])


router = _build_router()


class AuthOrganizationAppointment(BaseModel):
    """Expose a scope-limited appointment source to its subject or cell administrator."""

    model_config = ConfigDict(extra="forbid")

    appointment_id: str
    revision: int
    subject: str
    issuer: str
    tenant_id: str
    cell_id: str
    document_sha256: str
    selected_fragment: str
    effective_at: datetime
    expires_at: datetime
    recorded_at: datetime
    reason: str
    verifier: str | None
    status: Literal["verified", "review_required"]


class AuthOrganizationAuthority(BaseModel):
    """Project the currently verified membership and reasons for exact action decisions."""

    model_config = ConfigDict(extra="forbid")

    membership_revision: int
    source_revision: int
    appointments: list[AuthOrganizationAppointment]
    action_status: dict[RuntimePermission, str]


class AuthMeResponse(BaseModel):
    """Runtime principal payload with permissions bound to the server vocabulary."""

    model_config = ConfigDict(extra="forbid")

    meta: ApiMeta
    user_id: str
    display_name: str
    tenant_id: str
    principal_type: Literal["anonymous", "service", "user"] = "user"
    auth_session_revision: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        pattern=r"^sha256:[0-9a-f]{64}$",
        description="Opaque cache revision of the verified credential and projected authority.",
    )
    cell_id: str | None = None
    roles: list[str] = Field(default_factory=list)
    permissions: list[RuntimePermission] = Field(default_factory=list)
    mfa_verified: bool = False
    feature_overrides: dict[str, bool] = Field(default_factory=dict)
    organization_authority: AuthOrganizationAuthority | None = None


def _sorted_roles(roles: Iterable[PolicyOSRole]) -> list[str]:
    return sorted((role.value for role in roles), key=str)


def _temporary_read_permissions(
    request: Request, claims: UserIdentityClaims
) -> frozenset[RuntimePermission] | None:
    candidate = getattr(request.app.state, "runtime_deployment_principal_grants", None)
    resolver = require_attested_deployment_component(
        request, component_name="principal_grants", candidate=candidate
    )
    if type(resolver) is not DeploymentPrincipalGrantResolver or claims.is_expired:
        return None
    permissions = resolver.permissions_for_principal(
        issuer=claims.iss,
        audience=claims.aud,
        subject=claims.sub,
        tenant_id=claims.tenant_id,
        cell_id=claims.cell_id,
    )
    return permissions if RuntimePermission.ARTIFACTS_TEMPORARY_READ in permissions else None


def _organization_authority_projection(
    request: Request, permissions: list[RuntimePermission]
) -> AuthOrganizationAuthority | None:
    membership = getattr(request.state, "organization_membership", None)
    if type(membership) is not OrganizationMembership:
        return None
    directory = getattr(request.app.state, "runtime_organization_authority", None)
    if type(directory) is not OrganizationAuthorityLedger:
        raise service_unavailable(
            "Organization appointment authority is unavailable",
            code="organization_directory_unavailable",
        )
    who = membership.principal
    scope = (who.tenant_id, who.cell_id)
    actions = directory.appointments.governed_actions(*scope)
    roles_allow = set(permissions) - actions - mutating_route_permissions(request.app)
    decisions = {}
    try:
        for permission in actions:
            reason = organization_action_summary(directory, who, permission)
            decisions[permission] = reason
            if reason == "organization_appointment_verified":
                roles_allow.add(permission)
        visible_subject = None if PolicyOSRole.ADMIN in membership.roles else who.effective_subject
        visible = directory.appointments.current_records(*scope, visible_subject)
    except OrganizationAuthorityUnavailable as exc:
        raise service_unavailable(
            "Organization appointment authority is unavailable", code=str(exc)
        ) from exc
    permissions[:] = sorted(roles_allow, key=lambda item: item.value)
    return AuthOrganizationAuthority(
        membership_revision=membership.revision,
        source_revision=membership.source_revision,
        appointments=[
            AuthOrganizationAppointment(
                appointment_id=row.appointment.appointment_id,
                revision=row.appointment.revision,
                subject=row.appointment.principal.effective_subject,
                issuer=row.appointment.institutional_issuer,
                tenant_id=row.appointment.principal.tenant_id,
                cell_id=row.appointment.principal.cell_id,
                document_sha256=row.appointment.source_document_sha256,
                selected_fragment=row.appointment.selected_fragment,
                effective_at=row.appointment.effective_at,
                expires_at=row.appointment.expires_at,
                recorded_at=row.recorded_at,
                reason=row.reason,
                verifier=row.independent_verifier,
                status=row.outcome,
            )
            for row in visible
        ],
        action_status=decisions,
    )


def _project_auth_me_identity(request: Request) -> AuthMeResponse:
    """Build the current identity projection shared by /auth/me and private readers."""
    claims = getattr(request.state, "user_claims", None)
    if not isinstance(claims, UserIdentityClaims):
        raise unauthorized(
            "Authenticated user claims are required for /auth/me",
            code="missing_user_claims",
        )

    roles = claims.roles
    permissions = permissions_for_roles(roles)
    organization_authority = _organization_authority_projection(request, permissions)
    temporary_permissions = _temporary_read_permissions(request, claims)
    if temporary_permissions is not None:
        permissions = sorted(temporary_permissions, key=lambda item: item.value)
    identity = AuthMeResponse(
        meta=build_meta(request),
        user_id=claims.sub,
        display_name=claims.email or claims.sub,
        tenant_id=claims.tenant_id,
        principal_type="user",
        cell_id=claims.cell_id,
        roles=_sorted_roles(roles),
        permissions=permissions,
        mfa_verified=claims.mfa_verified,
        organization_authority=organization_authority,
        feature_overrides={
            "enableReviewCollaboration": RuntimePermission.RUNS_REVIEW in permissions
        },
    )
    credential = getattr(request.state, "auth_me_verified_credential", None)
    if isinstance(credential, str) and credential:
        identity.auth_session_revision = fingerprint(
            [
                "polisyos.runtime.auth-me.authority.v1",
                credential,
                identity.model_dump(
                    mode="json", exclude={"meta", "display_name", "auth_session_revision"}
                ),
            ],
            prefix=True,
        )
    return identity


if router is not None:

    @router.get("/me", response_model=AuthMeResponse, operation_id="get_auth_me")
    def get_auth_me(request: Request, response: Response) -> AuthMeResponse:
        identity = _project_auth_me_identity(request)
        response.headers["Cache-Control"] = "no-store"
        return identity
