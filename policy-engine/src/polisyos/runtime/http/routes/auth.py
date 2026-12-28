"""Public routes auth module API."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field

from polisyos.core.canon import fingerprint
from polisyos.core.contracts.runtime import ApiMeta  # Pydantic resolves at runtime
from polisyos.core.security import AccessScope, PolicyOSRole, UserIdentityClaims
from polisyos.runtime.http.authorization import (
    DeploymentPrincipalGrantResolver,
    mutating_route_permissions,
    organization_action_summary,
)
from polisyos.runtime.http.dependencies import build_meta
from polisyos.runtime.http.deployment_security_attestation import (
    require_attested_deployment_component,
)
from polisyos.runtime.http.errors import forbidden, service_unavailable, unauthorized
from polisyos.runtime.http.execution_policy import verified_runtime_user_issuer_sha256
from polisyos.runtime.http.permissions import RuntimePermission, permissions_for_roles
from polisyos.runtime.http.services.organization_authority import (
    OrganizationAuthorityDenied,
    OrganizationAuthorityLedger,
    OrganizationAuthorityUnavailable,
    OrganizationMembership,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from fastapi import APIRouter, Request, Response

    from polisyos.runtime.http.services.organization_appointments import (
        OrganizationActionDecision,
        OrganizationAppointmentRecord,
    )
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


class AuthOrganizationAction(BaseModel):
    """Explain an exact order effect and the current outcome for this resource."""

    model_config = ConfigDict(extra="forbid")

    permission: RuntimePermission
    resource_kind: str | None
    resource_id: str | None
    effect: Literal["allow", "deny"]
    status: Literal["allowed", "denied", "review_required", "contested", "revoked"]
    reason: str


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
    source_id: str | None
    selected_fragment: str | None = Field(default=None, exclude_if=lambda value: value is None)
    actions: list[AuthOrganizationAction]
    effective_at: datetime
    expires_at: datetime
    recorded_at: datetime
    reason: str
    verifier: str | None
    status: Literal["verified", "review_required", "revoked"]


class AuthOrganizationAuthority(BaseModel):
    """Project the currently verified membership and reasons for exact action decisions."""

    model_config = ConfigDict(extra="forbid")

    membership_revision: int
    membership_source: str | None
    group_ids: list[str]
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
    control_actor_ref: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        pattern=r"^sha256:[0-9a-f]{64}$",
        description="Opaque stable reference to this verified control-plane actor.",
    )
    cell_id: str | None = None
    roles: list[str] = Field(default_factory=list)
    permissions: list[RuntimePermission] = Field(default_factory=list)
    mfa_verified: bool = False
    feature_overrides: dict[str, bool] = Field(default_factory=dict)
    organization_authority: AuthOrganizationAuthority | None = None


def _control_actor_ref(
    request: Request,
    *,
    principal_type: str,
    user_id: str,
    tenant_id: str,
    cell_id: str | None,
) -> str | None:
    """Return a stable opaque actor key only when the request scope is verified."""
    scope = getattr(request.state, "access_scope", None)
    claims = getattr(request.state, "user_claims", None)
    if not isinstance(scope, AccessScope):
        return None
    if (scope.principal_type, scope.user_sub, scope.tenant_id, scope.cell_id) != (
        principal_type,
        user_id,
        tenant_id,
        cell_id,
    ):
        return None
    issuer_ref = verified_runtime_user_issuer_sha256(scope, claims)
    if issuer_ref is None:
        return None
    return fingerprint(
        [
            "polisyos.runtime.control-actor.v1",
            principal_type,
            tenant_id,
            cell_id,
            user_id,
            issuer_ref,
        ],
        prefix=True,
    )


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


def _appointment_projection(
    row: OrganizationAppointmentRecord,
    *,
    at: datetime,
    subject: str,
    decisions: dict[tuple[RuntimePermission, str | None, str | None], OrganizationActionDecision],
    include_fragment: bool,
) -> AuthOrganizationAppointment:
    order = row.appointment
    status: Literal["verified", "review_required", "revoked"] = row.outcome
    reason = row.reason
    if order.cancelled and row.outcome == "verified":
        status, reason = "revoked", "organization_appointment_revoked"
    elif order.expires_at <= at:
        status, reason = "review_required", "organization_appointment_expired"
    elif order.effective_at > at:
        status, reason = "review_required", "organization_appointment_not_current"
    actions: list[AuthOrganizationAction] = []
    if order.principal.effective_subject == subject:
        for action in order.actions:
            decision = decisions.get((action.permission, action.resource_kind, action.resource_id))
            if status != "verified":
                outcome, why = status, reason
            elif decision is None:
                outcome, why = "review_required", "organization_appointment_not_current"
            else:
                outcome, why = decision.status, decision.reason
            actions.append(
                AuthOrganizationAction(
                    permission=action.permission,
                    resource_kind=action.resource_kind,
                    resource_id=action.resource_id,
                    effect=action.effect,
                    status=outcome,
                    reason=why,
                )
            )
    return AuthOrganizationAppointment(
        appointment_id=order.appointment_id,
        revision=order.revision,
        subject=order.principal.effective_subject,
        issuer=order.institutional_issuer,
        tenant_id=order.principal.tenant_id,
        cell_id=order.principal.cell_id,
        source_id=order.source_id,
        document_sha256=order.source_document_sha256,
        selected_fragment=order.selected_fragment if include_fragment else None,
        effective_at=order.effective_at,
        expires_at=order.expires_at,
        recorded_at=row.recorded_at,
        reason=reason,
        verifier=row.independent_verifier,
        status=status,
        actions=actions,
    )


def _organization_authority_projection(
    request: Request, permissions: list[RuntimePermission], *, include_fragments: bool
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
    try:
        with directory.hold_membership_projection(membership) as groups:
            actions = directory.appointments.governed_actions(*scope)
            at, visible, exact = directory.appointments.project_current_actions(
                *scope, who.effective_subject
            )
            # Preserve the administrator's existing document inspection on explicit
            # request only. Another subject's orders are never inputs to our commands.
            if include_fragments and PolicyOSRole.ADMIN in membership.roles:
                visible = directory.appointments.current_records(*scope, subject=None)
    except OrganizationAuthorityDenied as exc:
        raise forbidden("Organization membership or orders changed", code=str(exc)) from exc
    except OrganizationAuthorityUnavailable as exc:
        raise service_unavailable(
            "Organization appointment authority is unavailable", code=str(exc)
        ) from exc
    decisions = {p: organization_action_summary(exact, p) for p in actions}
    roles_allow = set(permissions) - actions - mutating_route_permissions(request.app)
    roles_allow.update(
        p for p, reason in decisions.items() if reason == "organization_appointment_verified"
    )
    permissions[:] = sorted(roles_allow, key=lambda item: item.value)
    by_scope = {(d.permission, d.resource_kind, d.resource_id): d for d in exact}
    return AuthOrganizationAuthority(
        membership_revision=membership.revision,
        membership_source=who.issuer if membership.source_revision else None,
        group_ids=sorted(groups),
        source_revision=membership.source_revision,
        appointments=[
            _appointment_projection(
                row,
                at=at,
                subject=who.effective_subject,
                decisions=by_scope,
                include_fragment=include_fragments,
            )
            for row in visible
        ],
        action_status=decisions,
    )


def _project_auth_me_identity(
    request: Request, *, include_fragments: bool = False
) -> AuthMeResponse:
    """Build the current identity projection shared by /auth/me and private readers."""
    claims = getattr(request.state, "user_claims", None)
    if not isinstance(claims, UserIdentityClaims):
        raise unauthorized(
            "Authenticated user claims are required for /auth/me",
            code="missing_user_claims",
        )

    roles = claims.roles
    permissions = permissions_for_roles(roles)
    organization_authority = _organization_authority_projection(
        request, permissions, include_fragments=include_fragments
    )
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
        control_actor_ref=_control_actor_ref(
            request,
            principal_type="user",
            user_id=claims.sub,
            tenant_id=claims.tenant_id,
            cell_id=claims.cell_id,
        ),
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
    def get_auth_me(
        request: Request, response: Response, include_appointment_fragments: bool = False
    ) -> AuthMeResponse:
        """Show current rights. Only an explicit document view includes scoped source excerpts."""
        identity = _project_auth_me_identity(
            request, include_fragments=include_appointment_fragments
        )
        response.headers["Cache-Control"] = "no-store"
        return identity
