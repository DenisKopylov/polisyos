"""Fail-closed action-permission contracts for runtime HTTP mutations.

Route modules declare one :class:`ActionPermissionDependency` for every unsafe
operation.  The declaration is both executable admission logic and the typed
handshake consumed by the pre-policy resource binder.
"""

from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast

from polisyos.core.security import AuthorizationDeniedError
from polisyos.runtime.http.access_audit import (
    RuntimeAuthorizationAuditError,
    RuntimeAuthorizationOutcome,
    emit_runtime_authorization_audit,
    organization_decision_evidence,
)
from polisyos.runtime.http.dependencies import RuntimeAccessScope as AccessScope
from polisyos.runtime.http.errors import (
    RuntimeHTTPError,
    forbidden,
    service_unavailable,
    unauthorized,
)
from polisyos.runtime.http.permissions import RuntimePermission, permissions_for_roles
from polisyos.runtime.http.route_contexts import iter_runtime_api_routes
from polisyos.runtime.http.security import PolicyOSRole, UserIdentityClaims

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
    from threading import Event

    from fastapi import Request

    from polisyos.core.artifacts import (
        ArtifactID,
        BulkVerificationReport,
        Ed25519Verifier,
        FileSystemCAS,
    )
    from polisyos.runtime.http.route_contexts import RouteDependencyNode, RuntimeAPIRoute
    from polisyos.runtime.http.services.organization_authority import (
        OrganizationAuthorityLedger,
        OrganizationPrincipal,
    )

    class _Application(Protocol):
        """Minimal FastAPI application shape used by the structural gate."""

        @property
        def routes(self) -> Sequence[object]: ...

else:
    try:  # pragma: no cover - optional runtime dependency
        from fastapi import Request
    except ModuleNotFoundError:  # pragma: no cover
        Request = cast("Any", object)

    _Application = Any


_UNSAFE_HTTP_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_VERIFICATION_STATE_FIELD = "action_permission_verification"
_OPTIONAL_ACTION_RESULT_STATE_FIELD = "optional_action_permission_result"
_BOUND_ACTION_PERMISSION_SEAL = object()
CANONICAL_ROLE_AUTHORIZATION_SOURCE = "canonical_role_permissions"
DEPLOYMENT_SERVICE_AUTHORIZATION_SOURCE = "deployment_service_principal"
ORGANIZATION_APPOINTMENT_AUTHORIZATION_SOURCE = "organization_appointment"

_DeploymentPrincipalKey = tuple[str, str, str, str, str]


class DeploymentPrincipalGrantResolver:
    """Resolve exact deployment-managed grants without importing bootstrap code.

    The deployment composition root projects its validated Pydantic document
    into this immutable authorization-owned value. Keeping the resolver here
    prevents the action dependency from importing the step-up composition root
    and therefore makes the authorization/step-up module graph acyclic.
    """

    __slots__ = ("_managed_subjects", "_permissions_by_identity")

    def __init__(
        self,
        bindings: Iterable[tuple[_DeploymentPrincipalKey, Iterable[RuntimePermission]]],
    ) -> None:
        permissions_by_identity: dict[
            _DeploymentPrincipalKey,
            frozenset[RuntimePermission],
        ] = {}
        for identity_key, raw_permissions in bindings:
            if (
                not isinstance(identity_key, tuple)
                or len(identity_key) != 5
                or any(
                    not isinstance(value, str) or not value or value != value.strip()
                    for value in identity_key
                )
                or identity_key[0] != identity_key[0].rstrip("/")
            ):
                raise TypeError(
                    "deployment principal identity keys must be canonical "
                    "issuer/audience/subject/tenant/cell tuples"
                )
            permissions = frozenset(raw_permissions)
            if not permissions or any(
                not isinstance(permission, RuntimePermission) for permission in permissions
            ):
                raise TypeError("deployment principal grants must contain RuntimePermission values")
            if identity_key in permissions_by_identity:
                raise ValueError("duplicate exact deployment principal binding")
            permissions_by_identity[identity_key] = permissions
        self._permissions_by_identity: Mapping[
            _DeploymentPrincipalKey,
            frozenset[RuntimePermission],
        ] = MappingProxyType(permissions_by_identity)
        self._managed_subjects = frozenset(
            identity_key[2] for identity_key in permissions_by_identity
        )

    def permissions_for_principal(
        self,
        *,
        issuer: str,
        audience: str,
        subject: str,
        tenant_id: str,
        cell_id: str | None,
    ) -> frozenset[RuntimePermission]:
        """Return exact grants only when every verified dimension matches."""
        return self._permissions_by_identity.get(
            (
                issuer.rstrip("/"),
                audience,
                subject,
                tenant_id,
                cell_id or "",
            ),
            frozenset(),
        )

    def resolve_claim_permissions(
        self,
        claims: UserIdentityClaims,
        *,
        effective_subject: str,
        effective_tenant_id: str,
        effective_cell_id: str | None,
    ) -> frozenset[RuntimePermission] | None:
        """Resolve a managed subject or deny partial bindings with an empty set."""
        if not isinstance(claims, UserIdentityClaims):
            raise TypeError("claims must be verified UserIdentityClaims")
        if (
            claims.sub not in self._managed_subjects
            and effective_subject not in self._managed_subjects
        ):
            return None
        if (
            claims.sub != effective_subject
            or claims.tenant_id != effective_tenant_id
            or claims.cell_id != effective_cell_id
        ):
            return frozenset()
        return self.permissions_for_principal(
            issuer=claims.iss,
            audience=claims.aud,
            subject=claims.sub,
            tenant_id=claims.tenant_id,
            cell_id=effective_cell_id,
        )


@dataclass(frozen=True, slots=True)
class CASBatchRequestAuthorizer:
    """Recheck a configured principal grant against the actual CAS request scope.

    The caller supplies already authenticated claims and a live configuration
    supplier. This adapter does not authenticate JWTs, create grants, or install
    an HTTP route. Supplier failures remain unavailable/error, not a denial.
    """

    claims: UserIdentityClaims
    current_resolver: Callable[[], DeploymentPrincipalGrantResolver]

    def __call__(self, tenant_id: str | None, cell_id: str | None) -> None:
        """Allow the exact configured batch-read grant or raise typed denial."""
        if not isinstance(self.claims, UserIdentityClaims):
            raise TypeError("claims must be authenticated UserIdentityClaims")
        resolver = self.current_resolver()
        if type(resolver) is not DeploymentPrincipalGrantResolver:
            raise TypeError("current resolver must be DeploymentPrincipalGrantResolver")
        permissions = resolver.resolve_claim_permissions(
            self.claims,
            effective_subject=self.claims.sub,
            effective_tenant_id=tenant_id or "",
            effective_cell_id=cell_id,
        )
        if self.claims.is_expired or RuntimePermission.ARTIFACTS_BATCH_READ not in (
            permissions or ()
        ):
            raise AuthorizationDeniedError("configured CAS batch request grant denied")


def verify_cas_batch_for_request(
    store: FileSystemCAS,
    verifier: Ed25519Verifier,
    *,
    claims: UserIdentityClaims,
    current_resolver: Callable[[], DeploymentPrincipalGrantResolver],
    artifact_ids: Iterable[ArtifactID] | None = None,
    max_workers: int = 8,
    pending_window: int | None = None,
    cancel_event: Event | None = None,
) -> BulkVerificationReport:
    """Verify a native request's CAS batch under its current exact configured grant.

    This explicit native caller composes an authenticated request context, live
    deployment grants and the CAS owner's actual scope. It does not authenticate
    the claims, install an HTTP endpoint, or imply a configured deployment.
    Running callbacks drain normally after cooperative authorization loss.
    """
    return store.verify_all_signatures(
        verifier,
        artifact_ids=artifact_ids,
        max_workers=max_workers,
        pending_window=pending_window,
        cancel_event=cancel_event,
        request_authorizer=CASBatchRequestAuthorizer(
            claims=claims, current_resolver=current_resolver
        ),
    )


@dataclass(frozen=True, slots=True)
class MatchedAuthorizationRoute:
    """Frozen route identity shared by action, binding, step-up, and audit."""

    method: str
    path_template: str
    name: str
    path_parameters: tuple[tuple[str, str], ...]


def principal_from_access_scope(
    scope: AccessScope,
) -> tuple[str, str, str, frozenset[PolicyOSRole]]:
    """Return one canonical principal tuple from a verified access scope.

    User, delegated-user, and service scopes deliberately share this path so
    resource binding cannot drift from action-permission identity semantics.
    """
    if not isinstance(scope, AccessScope):
        raise TypeError("scope must be an AccessScope")
    subject = scope.user_sub or scope.spiffe_id
    tenant_id = scope.tenant_id
    identity_id = scope.delegation_jti or scope.jwt_jti or scope.spiffe_id
    if not subject or not tenant_id or not identity_id:
        raise unauthorized(
            "The verified access scope lacks bound principal identity",
            code="action_identity_unbound",
        )
    return subject, tenant_id, identity_id, scope.roles


class ResourceBindingSource(StrEnum):
    """Closed strategies by which a route's policy resource must be bound."""

    OWNED_EXISTING_PATH = "owned_existing_path"
    OWNED_EXISTING_BATCH = "owned_existing_batch"
    RESOLVED_SELECTOR = "resolved_selector"
    RESOLVED_SELECTOR_BATCH = "resolved_selector_batch"
    CANDIDATE_TARGET_SLOT = "candidate_target_slot"
    OWNED_PARENT_OR_REQUEST_COMPOSITE = "owned_parent_or_request_composite"
    REQUEST_COMPOSITE = "request_composite"
    TENANT_COLLECTION = "tenant_collection"


def _validate_binding_token(value: str | None, *, field_name: str) -> None:
    if value is None:
        return
    if not isinstance(value, str) or not value or value != value.strip():
        raise TypeError(f"{field_name} must be a non-empty, trimmed string")


class RelatedRunBindingSource(StrEnum):
    """Server-owned immutable basis from which related review targets are derived."""

    COMPLETED_EX_ANTE_COMPARISON = "completed_ex_ante_comparison"


@dataclass(frozen=True, slots=True)
class ResourceBindingSpec:
    """Describe the only admissible pre-policy binding strategy for a route.

    ``path_selector_parameters`` names additional path values that must be
    content-bound after the primary owned path is resolved. ``body_field``
    names a top-level array/identifier field for batch sources.
    ``parent_field`` names an optional owned parent carried in a request body.
    ``selector_fields`` identifies the request fields that form a canonical
    composite or candidate target. ``required_selector_fields`` is the closed
    subset that must be present and non-null before policy evaluation;
    ``required_selector_alternatives`` expresses disjunctive normal form where
    at least one complete selector group must be present.
    ``parent_required`` distinguishes routes whose owned parent is mandatory
    from routes that honestly support an unscoped request composite. The binder
    additionally content-binds the exact request bytes; these names never
    establish ownership by themselves.
    """

    source: ResourceBindingSource
    resource_kind: str
    path_parameter: str | None = None
    path_selector_parameters: tuple[str, ...] = ()
    query_selector_parameters: tuple[str, ...] = ()
    body_field: str | None = None
    parent_field: str | None = None
    selector_fields: tuple[str, ...] = ()
    required_selector_fields: tuple[str, ...] = ()
    required_selector_alternatives: tuple[tuple[str, ...], ...] = ()
    parent_required: bool = False
    allow_empty_body: bool = False
    related_run_source: RelatedRunBindingSource | None = None
    omit_absent_selector_fields: tuple[str, ...] = ()
    policy_digest_selector_fields: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.related_run_source is not None and (
            type(self.related_run_source) is not RelatedRunBindingSource
            or self.source is not ResourceBindingSource.OWNED_EXISTING_PATH
            or self.resource_kind != "runtime.run.method_metrics"
        ):
            raise ValueError("related run basis requires the exact owned method-metric contract")
        if not isinstance(self.source, ResourceBindingSource):
            raise TypeError("resource binding source must be a ResourceBindingSource")
        _validate_binding_token(self.resource_kind, field_name="resource_kind")
        _validate_binding_token(self.path_parameter, field_name="path_parameter")
        if not isinstance(self.path_selector_parameters, tuple):
            raise TypeError("path_selector_parameters must be an immutable tuple")
        for parameter in self.path_selector_parameters:
            _validate_binding_token(
                parameter,
                field_name="path_selector_parameters entry",
            )
        if len(set(self.path_selector_parameters)) != len(self.path_selector_parameters):
            raise ValueError("path_selector_parameters must not contain duplicates")
        if self.path_parameter in self.path_selector_parameters:
            raise ValueError("path_selector_parameters must not repeat path_parameter")
        if not isinstance(self.query_selector_parameters, tuple):
            raise TypeError("query_selector_parameters must be an immutable tuple")
        for parameter in self.query_selector_parameters:
            _validate_binding_token(
                parameter,
                field_name="query_selector_parameters entry",
            )
        if len(set(self.query_selector_parameters)) != len(self.query_selector_parameters):
            raise ValueError("query_selector_parameters must not contain duplicates")
        _validate_binding_token(self.body_field, field_name="body_field")
        _validate_binding_token(self.parent_field, field_name="parent_field")
        if not isinstance(self.selector_fields, tuple):
            raise TypeError("selector_fields must be an immutable tuple")
        if (
            not isinstance(self.policy_digest_selector_fields, tuple)
            or len(set(self.policy_digest_selector_fields))
            != len(self.policy_digest_selector_fields)
            or not set(self.policy_digest_selector_fields).issubset(self.selector_fields)
            or (
                self.policy_digest_selector_fields
                and self.source is not ResourceBindingSource.REQUEST_COMPOSITE
            )
        ):
            raise ValueError("policy digest selectors require request-composite fields")
        if (
            not isinstance(self.omit_absent_selector_fields, tuple)
            or len(set(self.omit_absent_selector_fields)) != len(self.omit_absent_selector_fields)
            or not set(self.omit_absent_selector_fields).issubset(self.selector_fields)
            or set(self.omit_absent_selector_fields).intersection(self.required_selector_fields)
            or (
                self.omit_absent_selector_fields
                and self.source is not ResourceBindingSource.REQUEST_COMPOSITE
            )
        ):
            raise ValueError("omitted absent selectors require optional request-composite fields")
        if not isinstance(self.required_selector_fields, tuple):
            raise TypeError("required_selector_fields must be an immutable tuple")
        if not isinstance(self.required_selector_alternatives, tuple):
            raise TypeError("required_selector_alternatives must be an immutable tuple")
        if not isinstance(self.parent_required, bool):
            raise TypeError("parent_required must be a bool")
        if not isinstance(self.allow_empty_body, bool):
            raise TypeError("allow_empty_body must be a bool")
        for selector in self.selector_fields:
            _validate_binding_token(selector, field_name="selector_fields entry")
        for selector in self.required_selector_fields:
            _validate_binding_token(
                selector,
                field_name="required_selector_fields entry",
            )
        for alternative in self.required_selector_alternatives:
            if not isinstance(alternative, tuple) or not alternative:
                raise TypeError("required_selector_alternatives entries must be non-empty tuples")
            for selector in alternative:
                _validate_binding_token(
                    selector,
                    field_name="required_selector_alternatives entry",
                )
            if len(set(alternative)) != len(alternative):
                raise ValueError(
                    "required_selector_alternatives groups must not contain duplicates"
                )
        if len(set(self.selector_fields)) != len(self.selector_fields):
            raise ValueError("selector_fields must not contain duplicates")
        if len(set(self.required_selector_fields)) != len(self.required_selector_fields):
            raise ValueError("required_selector_fields must not contain duplicates")
        if not set(self.required_selector_fields).issubset(self.selector_fields):
            raise ValueError("required_selector_fields must be a subset of selector_fields")
        if len(set(self.required_selector_alternatives)) != len(
            self.required_selector_alternatives
        ):
            raise ValueError("required_selector_alternatives must not contain duplicates")
        if any(
            not set(alternative).issubset(self.selector_fields)
            for alternative in self.required_selector_alternatives
        ):
            raise ValueError("required_selector_alternatives must be subsets of selector_fields")

        if any(
            set(self.omit_absent_selector_fields).intersection(alternative)
            for alternative in self.required_selector_alternatives
        ):
            raise ValueError("omitted absent selectors cannot be required alternatives")

        self._validate_source_fields()

    def _validate_source_fields(self) -> None:
        source = self.source
        if source in {
            ResourceBindingSource.OWNED_EXISTING_PATH,
            ResourceBindingSource.RESOLVED_SELECTOR,
        }:
            if self.path_parameter is None:
                raise ValueError(f"{source.value} requires path_parameter")
            self._reject_fields(
                "body_field",
                "parent_field",
                "selector_fields",
                "required_selector_fields",
                "required_selector_alternatives",
                "parent_required",
            )
            if source is ResourceBindingSource.RESOLVED_SELECTOR and (
                self.path_selector_parameters or self.query_selector_parameters
            ):
                raise ValueError("resolved_selector cannot use owned-path selector parameters")
            return

        if source in {
            ResourceBindingSource.OWNED_EXISTING_BATCH,
            ResourceBindingSource.RESOLVED_SELECTOR_BATCH,
        }:
            if self.body_field is None:
                raise ValueError(f"{source.value} requires body_field")
            self._reject_fields(
                "path_parameter",
                "path_selector_parameters",
                "query_selector_parameters",
                "parent_field",
                "selector_fields",
                "required_selector_fields",
                "required_selector_alternatives",
                "parent_required",
            )
            return

        if source is ResourceBindingSource.CANDIDATE_TARGET_SLOT:
            if self.body_field is not None or self.parent_field is not None:
                raise ValueError("candidate_target_slot cannot use body_field or parent_field")
            if self.path_selector_parameters:
                raise ValueError("candidate_target_slot cannot use path_selector_parameters")
            if self.query_selector_parameters:
                raise ValueError("candidate_target_slot cannot use query_selector_parameters")
            if self.parent_required:
                raise ValueError("candidate_target_slot cannot require a body parent")
            if self.path_parameter is None and not self.selector_fields:
                raise ValueError("candidate_target_slot requires path_parameter or selector_fields")
            return

        if source is ResourceBindingSource.OWNED_PARENT_OR_REQUEST_COMPOSITE:
            if self.parent_field is None:
                raise ValueError("owned_parent_or_request_composite requires parent_field")
            self._reject_fields(
                "path_parameter",
                "path_selector_parameters",
                "query_selector_parameters",
                "body_field",
            )
            return

        if source is ResourceBindingSource.REQUEST_COMPOSITE:
            if not self.selector_fields:
                raise ValueError("request_composite requires selector_fields")
            self._reject_fields(
                "path_parameter",
                "path_selector_parameters",
                "query_selector_parameters",
                "body_field",
                "parent_field",
                "parent_required",
            )
            return

        if source is ResourceBindingSource.TENANT_COLLECTION:
            self._reject_fields(
                "path_parameter",
                "path_selector_parameters",
                "query_selector_parameters",
                "body_field",
                "parent_field",
                "selector_fields",
                "required_selector_fields",
                "required_selector_alternatives",
                "parent_required",
            )
            return

        raise TypeError(f"unsupported resource binding source: {source!r}")

    def _reject_fields(self, *field_names: str) -> None:
        populated = [name for name in field_names if bool(getattr(self, name))]
        if populated:
            joined = ", ".join(populated)
            raise ValueError(f"{self.source.value} does not accept {joined}")


@dataclass(frozen=True, slots=True)
class RouteAuthorizationRequirement:
    """Bind one canonical action permission to one resource-binding contract."""

    permission: RuntimePermission
    resource_binding: ResourceBindingSpec

    def __post_init__(self) -> None:
        if not isinstance(self.permission, RuntimePermission):
            raise TypeError("permission must be a RuntimePermission")
        if type(self.resource_binding) is not ResourceBindingSpec:
            raise TypeError("resource_binding must be a ResourceBindingSpec")


@dataclass(frozen=True, slots=True)
class ActionPermissionVerification:
    """Frozen proof that the exact route requirement admitted this principal."""

    requirement: RouteAuthorizationRequirement
    subject: str
    tenant_id: str
    jwt_id: str
    roles: frozenset[PolicyOSRole]
    authorization_source: str
    granted_permissions: tuple[RuntimePermission, ...]


@dataclass(frozen=True, slots=True)
class BoundActionPermissionVerification:
    """Proof that the route dependency consumed one exact frozen resource."""

    verification: ActionPermissionVerification
    bound_resource: object
    _seal: object = field(repr=False, compare=False)

    def __post_init__(self) -> None:
        if type(self.verification) is not ActionPermissionVerification:
            raise TypeError("verification must be an ActionPermissionVerification")
        if self.bound_resource is None:
            raise TypeError("bound_resource must be the exact frozen resource object")
        if self._seal is not _BOUND_ACTION_PERMISSION_SEAL:
            raise TypeError("bound action-permission proof must originate in the route dependency")


def organization_action_summary(
    directory: OrganizationAuthorityLedger,
    who: OrganizationPrincipal,
    permission: RuntimePermission,
) -> str:
    """Summarize visible scopes for display and preliminary lookup only."""
    key = who.tenant_id, who.cell_id, who.effective_subject
    scopes = directory.appointments.project_current_scopes(*key, permission=permission)
    pairs = {(item.resource_kind, item.resource_id) for item in scopes}
    reasons: set[str] = set()
    for kind, identifier in pairs:
        if kind is None or identifier is None:
            reasons.add("organization_appointment_review_required")
            continue
        decision = directory.appointments.decide(
            *key, permission, resource_kind=kind, resource_id=identifier
        )
        if decision is not None:
            reasons.add(decision.reason)
    for reason in (
        "organization_appointment_verified",
        "organization_appointment_conflict",
        "organization_appointment_review_required",
        "organization_appointment_denied",
    ):
        if reason in reasons:
            return reason
    return "organization_appointment_not_current"


@contextmanager
def bind_organization_action(request: Request) -> Iterator[None]:
    """Carry the sealed action to local commits without locking during computation."""
    from polisyos.core.security import bind_action_commit
    from polisyos.runtime.http.services.organization_authority import (
        OrganizationAuthorityDenied,
        OrganizationAuthorityLedger,
        OrganizationAuthorityUnavailable,
        OrganizationPrincipal,
    )

    who = getattr(request.state, "organization_principal", None)
    if who is None or request.method not in _UNSAFE_HTTP_METHODS:
        yield
        return
    directory = getattr(request.app.state, "runtime_organization_authority", None)
    dependency = getattr(request.state, "authz_action_dependency", None)
    refs = getattr(request.state, "organization_appointments", None)
    active = True

    @contextmanager
    def check() -> Iterator[None]:
        if (
            not active
            or type(who) is not OrganizationPrincipal
            or type(directory) is not OrganizationAuthorityLedger
            or type(dependency) is not ActionPermissionDependency
            or not refs
        ):
            raise forbidden(
                "Current action evidence is required", code="organization_appointment_not_current"
            )
        try:
            with directory.hold_active_subject(who.tenant_id, who.cell_id, who.effective_subject):
                verification = dependency._authorize(request, before_policy=True)
                if (
                    type(verification) is not BoundActionPermissionVerification
                    or verification.verification.authorization_source
                    != ORGANIZATION_APPOINTMENT_AUTHORIZATION_SOURCE
                    or request.state.organization_appointments != refs
                ):
                    raise forbidden(
                        "The exact appointment has changed", code="organization_appointment_changed"
                    )
                yield
        except OrganizationAuthorityDenied as exc:
            raise forbidden("Current organization membership is required", code=str(exc)) from exc
        except OrganizationAuthorityUnavailable as exc:
            raise service_unavailable(
                "Organization authority is unavailable", code=str(exc)
            ) from exc

    with bind_action_commit(check):
        try:
            yield
        finally:
            active = False


def _needs_organization_appointment(
    request: Request,
    directory: OrganizationAuthorityLedger,
    who: OrganizationPrincipal,
    permission: RuntimePermission,
) -> bool:
    """Require an exact mandate for every mutation by a managed principal."""
    from polisyos.runtime.http.services.organization_authority import OrganizationAuthorityDenied

    if permission in directory.appointments.governed_actions(who.tenant_id, who.cell_id):
        return True
    if request.method in _UNSAFE_HTTP_METHODS:
        raise OrganizationAuthorityDenied("organization_appointment_not_current")
    return False


def require_organization_action(
    request: Request,
    directory: OrganizationAuthorityLedger,
    who: OrganizationPrincipal,
    permission: RuntimePermission,
) -> bool:
    """Recheck the exact governed resource before policy, handler and protected effect."""
    from polisyos.runtime.http.resource_binding import BoundAuthorizationResource
    from polisyos.runtime.http.services.organization_authority import OrganizationAuthorityDenied

    book = directory.appointments
    if not _needs_organization_appointment(request, directory, who, permission):
        return False
    state = request.state
    resource = getattr(state, "authz_bound_resource", None)
    if (
        type(resource) is not BoundAuthorizationResource
        or getattr(state, "authz_resource_frozen", False) is not True
        or getattr(state, "authz_action_bound_resource", None) is not resource
        or resource.requirement is not getattr(state, "authz_route_requirement", None)
        or resource.requirement.permission != permission
        or resource.tenant_id not in (None, who.tenant_id)
    ):
        raise OrganizationAuthorityDenied("organization_appointment_exact_resource_required")
    decision = book.decide(
        who.tenant_id,
        who.cell_id,
        who.effective_subject,
        permission,
        resource_kind=resource.resource_kind,
        resource_id=resource.resource_id,
    )
    from polisyos.runtime.http.services.organization_appointments import OrganizationActionDecision

    if type(decision) is not OrganizationActionDecision or (
        decision.permission,
        decision.resource_kind,
        decision.resource_id,
    ) != (
        permission,
        resource.resource_kind,
        resource.resource_id,
    ):
        raise OrganizationAuthorityDenied("organization_appointment_exact_resource_required")
    member = getattr(state, "organization_membership", None)
    if member is not None:
        if member.principal != who or any(
            row.appointment.principal != who for row in decision.records
        ):
            raise OrganizationAuthorityDenied("organization_membership_changed")
        evidence = organization_decision_evidence(member, decision)
        previous_evidence = getattr(state, "organization_action_evidence", None)
        if previous_evidence is None:
            state.organization_action_evidence = evidence
        elif previous_evidence != evidence:
            raise OrganizationAuthorityDenied(
                decision.reason
                if decision.status != "allowed"
                else "organization_appointment_changed"
            )
    if decision.status != "allowed":
        raise OrganizationAuthorityDenied(decision.reason)
    refs = book.confirmed_action_refs(
        who.tenant_id,
        who.cell_id,
        who.effective_subject,
        permission,
        resource_kind=resource.resource_kind,
        resource_id=resource.resource_id,
        decision=decision,
    )
    previous = getattr(state, "organization_appointments", None)
    if not refs or (previous is not None and previous != refs):
        raise OrganizationAuthorityDenied("organization_appointment_changed")
    if previous is None:
        state.organization_appointments = refs
    return True


@dataclass(frozen=True, slots=True)
class ActionPermissionDependency:
    """Executable, inspectable FastAPI dependency for exact action permission."""

    requirement: RouteAuthorizationRequirement
    __polisyos_action_permission__: RouteAuthorizationRequirement = field(
        init=False,
        repr=False,
    )

    def __post_init__(self) -> None:
        if type(self.requirement) is not RouteAuthorizationRequirement:
            raise TypeError("requirement must be a RouteAuthorizationRequirement")
        object.__setattr__(
            self,
            "__polisyos_action_permission__",
            self.requirement,
        )

    def __call__(
        self,
        request: Request,
    ) -> ActionPermissionVerification | BoundActionPermissionVerification:
        """Authorize and append the terminal decision before handler execution."""
        try:
            verification = self._authorize(request)
        except RuntimeHTTPError as exc:
            emit_runtime_authorization_audit(
                request,
                outcome=RuntimeAuthorizationOutcome.DENY,
                denial_reason=exc.code or exc.error,
                raise_on_failure=False,
            )
            raise
        if (
            type(verification) is BoundActionPermissionVerification
            and getattr(request.state, "authz_step_up_requirement", None) is None
        ):
            try:
                emit_runtime_authorization_audit(
                    request,
                    outcome=RuntimeAuthorizationOutcome.ALLOW,
                    raise_on_failure=True,
                )
            except RuntimeAuthorizationAuditError as exc:
                raise service_unavailable(
                    "Authorization audit is unavailable; mutation denied",
                    code="authorization_audit_unavailable",
                ) from exc
        return verification

    def check_bound_organization(self, request: Request) -> None:
        """Validate the frozen request before sending an organization grant to OPA."""
        if getattr(request.state, "organization_principal", None) is not None:
            self._authorize(request, before_policy=True)

    def _authorize(
        self,
        request: Request,
        *,
        before_policy: bool = False,
    ) -> ActionPermissionVerification | BoundActionPermissionVerification:
        """Return the exact route proof or raise a typed fail-closed error."""
        state = getattr(request, "state", object())
        scope = getattr(state, "authz_effective_scope", None)
        if not isinstance(scope, AccessScope):
            scope = getattr(state, "access_scope", None)
        claims_value = getattr(state, "user_claims", None)
        claims = claims_value if isinstance(claims_value, UserIdentityClaims) else None
        if not isinstance(scope, AccessScope) and claims is None:
            raise unauthorized(
                "A verified identity or delegated access scope is required for this action",
                code="action_identity_required",
            )
        if not isinstance(scope, AccessScope) and claims is not None and claims.is_expired:
            raise unauthorized(
                "The verified user identity has expired",
                code="action_identity_expired",
            )

        if isinstance(scope, AccessScope):
            subject, tenant_id, identity_id, roles = principal_from_access_scope(scope)
            effective_cell_id = scope.cell_id
        else:
            if claims is None:  # pragma: no cover - narrowed by the fail-closed guard above
                raise unauthorized(
                    "A verified identity is required for this action",
                    code="action_identity_required",
                )
            roles = claims.roles
            subject = claims.sub
            tenant_id = claims.tenant_id
            identity_id = claims.jti
            effective_cell_id = claims.cell_id

        authorization_source = CANONICAL_ROLE_AUTHORIZATION_SOURCE
        granted_permissions = permissions_for_roles(roles)
        app_state = getattr(getattr(request, "app", object()), "state", object())
        deployment_grants = getattr(
            app_state,
            "runtime_deployment_principal_grants",
            None,
        )
        if deployment_grants is not None:
            from polisyos.runtime.http.deployment_security_attestation import (
                require_attested_deployment_component,
            )

            deployment_grants = cast(
                "DeploymentPrincipalGrantResolver",
                require_attested_deployment_component(
                    request,
                    component_name="principal_grants",
                    candidate=deployment_grants,
                ),
            )
            if type(deployment_grants) is not DeploymentPrincipalGrantResolver:
                raise forbidden(
                    "Deployment principal grant state is invalid",
                    code="service_principal_contract_invalid",
                )
            if claims is not None:
                deployment_permissions = deployment_grants.resolve_claim_permissions(
                    claims,
                    effective_subject=subject,
                    effective_tenant_id=tenant_id,
                    effective_cell_id=effective_cell_id,
                )
                if deployment_permissions is not None:
                    granted_permissions = sorted(
                        deployment_permissions,
                        key=lambda permission: permission.value,
                    )
                    authorization_source = DEPLOYMENT_SERVICE_AUTHORIZATION_SOURCE
        org_principal = getattr(state, "organization_principal", None)
        if org_principal is not None:
            from polisyos.runtime.http.services.organization_authority import (
                OrganizationAuthorityDenied,
                OrganizationAuthorityLedger,
                OrganizationAuthorityUnavailable,
                OrganizationPrincipal,
            )

            directory = getattr(app_state, "runtime_organization_authority", None)
            if (
                type(directory) is not OrganizationAuthorityLedger
                or type(org_principal) is not OrganizationPrincipal
                or claims is None
                or claims.is_expired
                or (subject, tenant_id, effective_cell_id)
                != (org_principal.effective_subject, org_principal.tenant_id, org_principal.cell_id)
            ):
                raise forbidden(
                    "Organization identity scope changed", code="organization_identity_changed"
                )
            try:
                membership = directory.require_active_subject(tenant_id, effective_cell_id, subject)
                if (
                    membership.principal != org_principal
                    or membership.roles != roles
                    or membership != getattr(state, "organization_membership", membership)
                ):
                    raise OrganizationAuthorityDenied("organization_membership_changed")
                permission = self.requirement.permission
                if getattr(state, "authz_resource_frozen", False):
                    governed = require_organization_action(
                        request, directory, org_principal, permission
                    )
                    if request.method in _UNSAFE_HTTP_METHODS and (
                        not governed or not getattr(state, "organization_appointments", None)
                    ):
                        raise OrganizationAuthorityDenied("organization_appointment_not_current")
                else:
                    governed = _needs_organization_appointment(
                        request, directory, org_principal, permission
                    )
                    if governed:
                        if (
                            before_policy
                            or getattr(state, "authz_action_dependency", None) is not self
                        ):
                            raise OrganizationAuthorityDenied(
                                "organization_appointment_exact_resource_required"
                            )
                        # A scope for this action admits resource lookup only. The exact
                        # decision is mandatory after binding, before OPA and at use.
                        if not directory.appointments.project_current_scopes(
                            tenant_id, effective_cell_id, subject, permission=permission
                        ):
                            raise OrganizationAuthorityDenied(
                                "organization_appointment_not_current"
                            )
            except OrganizationAuthorityDenied as exc:
                raise forbidden(
                    "Current organization membership is required", code=str(exc)
                ) from exc
            except OrganizationAuthorityUnavailable as exc:
                raise service_unavailable(
                    "Organization authority is unavailable", code=str(exc)
                ) from exc
            if governed:
                granted_permissions = [self.requirement.permission]
                authorization_source = ORGANIZATION_APPOINTMENT_AUTHORIZATION_SOURCE
        if self.requirement.permission not in granted_permissions:
            raise forbidden(
                f"Permission {self.requirement.permission.value!r} is required",
                code="action_permission_denied",
            )

        verification = ActionPermissionVerification(
            requirement=self.requirement,
            subject=subject,
            tenant_id=tenant_id,
            jwt_id=identity_id,
            roles=roles,
            authorization_source=authorization_source,
            granted_permissions=tuple(granted_permissions),
        )
        state = request.state
        existing = getattr(state, _VERIFICATION_STATE_FIELD, None)
        if existing is not None:
            if type(existing) is BoundActionPermissionVerification:
                if existing.verification != verification:
                    raise forbidden(
                        "A different action-permission requirement was already verified",
                        code="action_permission_context_mismatch",
                    )
                frozen_resource = getattr(state, "authz_bound_resource", None)
                if (
                    frozen_resource is not existing.bound_resource
                    or not getattr(state, "authz_resource_frozen", False)
                    or getattr(frozen_resource, "requirement", None) is not self.requirement
                ):
                    raise forbidden(
                        "The action-permission proof is not bound to the frozen resource",
                        code="action_permission_resource_mismatch",
                    )
                return existing
            if type(existing) is not ActionPermissionVerification:
                raise forbidden(
                    "Action-permission verification state is invalid",
                    code="action_permission_context_invalid",
                )
            if existing != verification:
                raise forbidden(
                    "A different action-permission requirement was already verified",
                    code="action_permission_context_mismatch",
                )
            if getattr(state, "authz_resource_frozen", False):
                frozen_resource = getattr(state, "authz_bound_resource", None)
                sealed_resource = getattr(state, "authz_action_bound_resource", None)
                if (
                    frozen_resource is None
                    or frozen_resource is not sealed_resource
                    or getattr(frozen_resource, "requirement", None) is not self.requirement
                ):
                    raise forbidden(
                        "The action-permission proof cannot consume the frozen resource",
                        code="action_permission_resource_mismatch",
                    )
                if before_policy:
                    return existing
                consumed = BoundActionPermissionVerification(
                    verification=existing,
                    bound_resource=frozen_resource,
                    _seal=_BOUND_ACTION_PERMISSION_SEAL,
                )
                setattr(state, _VERIFICATION_STATE_FIELD, consumed)
                return consumed
            return existing

        setattr(state, _VERIFICATION_STATE_FIELD, verification)
        return verification


@dataclass(frozen=True, slots=True)
class OptionalActionPermissionResult:
    """Carry a fail-closed decision for one optional protected projection."""

    requirement: RouteAuthorizationRequirement
    allowed: bool
    denial_class: Literal["permission_denied", "policy_denied"] | None = None

    def __post_init__(self) -> None:
        if type(self.requirement) is not RouteAuthorizationRequirement:
            raise TypeError("requirement must be a RouteAuthorizationRequirement")
        if not isinstance(self.allowed, bool):
            raise TypeError("allowed must be a boolean")
        if self.allowed and self.denial_class is not None:
            raise ValueError("an allowed optional action cannot carry a denial class")
        if not self.allowed and self.denial_class not in {"permission_denied", "policy_denied"}:
            raise ValueError("a denied optional action requires a typed denial class")


@dataclass(frozen=True, slots=True)
class OptionalActionPermissionDependency:
    """Declare a separate action gate whose denial withholds one response projection."""

    requirement: RouteAuthorizationRequirement
    __polisyos_optional_action_permission__: RouteAuthorizationRequirement = field(
        init=False,
        repr=False,
    )

    def __post_init__(self) -> None:
        if type(self.requirement) is not RouteAuthorizationRequirement:
            raise TypeError("requirement must be a RouteAuthorizationRequirement")
        object.__setattr__(
            self,
            "__polisyos_optional_action_permission__",
            self.requirement,
        )

    def __call__(self, request: Request) -> OptionalActionPermissionResult:
        """Return the exact middleware decision or fail closed if it was skipped."""
        result = getattr(request.state, _OPTIONAL_ACTION_RESULT_STATE_FIELD, None)
        if (
            type(result) is not OptionalActionPermissionResult
            or result.requirement is not self.requirement
        ):
            raise service_unavailable(
                "Optional action authorization was not evaluated",
                code="optional_action_preflight_missing",
            )
        return result


def require_action_permission(
    permission: RuntimePermission,
    resource_binding: ResourceBindingSpec,
) -> ActionPermissionDependency:
    """Build one executable route dependency from typed authorization inputs.

    Raw permission strings and raw resource-source strings are intentionally
    rejected even when their values happen to match enum members.
    """
    if not isinstance(permission, RuntimePermission):
        raise TypeError("permission must be a RuntimePermission")
    if type(resource_binding) is not ResourceBindingSpec:
        raise TypeError("resource_binding must be a ResourceBindingSpec")
    return ActionPermissionDependency(
        RouteAuthorizationRequirement(
            permission=permission,
            resource_binding=resource_binding,
        )
    )


def require_optional_action_permission(
    permission: RuntimePermission,
    resource_binding: ResourceBindingSpec,
) -> OptionalActionPermissionDependency:
    """Build one optional projection gate using the shared action contract."""
    if not isinstance(permission, RuntimePermission):
        raise TypeError("permission must be a RuntimePermission")
    if type(resource_binding) is not ResourceBindingSpec:
        raise TypeError("resource_binding must be a ResourceBindingSpec")
    return OptionalActionPermissionDependency(
        RouteAuthorizationRequirement(
            permission=permission,
            resource_binding=resource_binding,
        )
    )


def iter_route_dependency_calls(route: RuntimeAPIRoute) -> Iterator[object]:
    """Yield every dependency call in ``route`` recursively and in tree order."""

    def _walk(node: RouteDependencyNode, active_nodes: frozenset[int]) -> Iterator[object]:
        node_id = id(node)
        if node_id in active_nodes:
            raise RuntimeError("FastAPI dependency graph contains a cycle")
        next_active = active_nodes | {node_id}
        for child in node.dependencies:
            yield child.call
            yield from _walk(child, next_active)

    yield from _walk(route.dependant, frozenset())


def route_action_permission_dependencies(
    route: RuntimeAPIRoute,
) -> tuple[ActionPermissionDependency, ...]:
    """Return only genuine executable action dependencies declared by ``route``."""
    return tuple(
        dependency
        for dependency in iter_route_dependency_calls(route)
        if type(dependency) is ActionPermissionDependency
    )


def route_optional_action_permission_dependencies(
    route: RuntimeAPIRoute,
) -> tuple[OptionalActionPermissionDependency, ...]:
    """Return exact optional projection gates declared by one route."""
    return tuple(
        dependency
        for dependency in iter_route_dependency_calls(route)
        if type(dependency) is OptionalActionPermissionDependency
    )


def get_route_optional_action_permission_dependency(
    route: RuntimeAPIRoute,
) -> OptionalActionPermissionDependency:
    """Return one direct optional gate or reject an ambiguous route declaration."""
    label = _route_label(route)
    dependency_calls = tuple(iter_route_dependency_calls(route))
    impostors = [
        dependency
        for dependency in dependency_calls
        if getattr(dependency, "__polisyos_optional_action_permission__", None) is not None
        and type(dependency) is not OptionalActionPermissionDependency
    ]
    dependencies = tuple(
        dependency
        for dependency in dependency_calls
        if type(dependency) is OptionalActionPermissionDependency
    )
    direct_dependencies = tuple(
        child.call
        for child in route.dependant.dependencies
        if type(child.call) is OptionalActionPermissionDependency
    )
    if impostors:
        raise RuntimeError(f"{label} has a marker-only optional action-permission dependency")
    if len(dependencies) != 1 or len(direct_dependencies) != 1:
        raise RuntimeError(
            f"{label} requires one direct OptionalActionPermissionDependency; "
            f"found={len(dependencies)} direct={len(direct_dependencies)}"
        )
    if route_action_permission_dependencies(route):
        raise RuntimeError(f"{label} cannot combine required and optional action dependencies")
    dependency = dependencies[0]
    marker = dependency.__polisyos_optional_action_permission__
    if marker is not dependency.requirement or not isinstance(
        marker.permission,
        RuntimePermission,
    ):
        raise RuntimeError(f"{label} has an invalid optional action-permission marker")
    return dependency


def _route_label(route: RuntimeAPIRoute) -> str:
    unsafe_methods = sorted(set(route.methods) & _UNSAFE_HTTP_METHODS)
    method_label = ",".join(unsafe_methods) if unsafe_methods else "<safe>"
    return f"{method_label} {route.path}"


def get_route_action_permission_dependency(route: RuntimeAPIRoute) -> ActionPermissionDependency:
    """Return the route's sole genuine dependency or reject an unsafe declaration."""
    label = _route_label(route)
    try:
        dependency_calls = tuple(iter_route_dependency_calls(route))
    except RuntimeError as exc:
        raise RuntimeError(f"{label} has an invalid dependency graph: {exc}") from exc
    impostors = [
        dependency
        for dependency in dependency_calls
        if getattr(dependency, "__polisyos_action_permission__", None) is not None
        and type(dependency) is not ActionPermissionDependency
    ]
    dependencies = tuple(
        dependency
        for dependency in dependency_calls
        if type(dependency) is ActionPermissionDependency
    )
    direct_dependencies = tuple(
        child.call
        for child in route.dependant.dependencies
        if type(child.call) is ActionPermissionDependency
    )
    if impostors:
        raise RuntimeError(f"{label} has a marker-only action-permission dependency")
    if len(dependencies) != 1 or len(direct_dependencies) != 1:
        raise RuntimeError(
            f"{label} requires one direct ActionPermissionDependency; "
            f"found={len(dependencies)} direct={len(direct_dependencies)}"
        )

    dependency = dependencies[0]
    marker = dependency.__polisyos_action_permission__
    if marker is not dependency.requirement or not isinstance(
        marker.permission,
        RuntimePermission,
    ):
        raise RuntimeError(f"{label} has an invalid action-permission marker")
    return dependency


def get_route_authorization_requirement(route: RuntimeAPIRoute) -> RouteAuthorizationRequirement:
    """Return the route's exact, structurally validated authorization requirement."""
    return get_route_action_permission_dependency(route).requirement


def mutating_route_permissions(app: _Application) -> frozenset[RuntimePermission]:
    """Resolve write permissions from executable dependencies on mounted routes."""
    return frozenset(
        get_route_authorization_requirement(route).permission
        for route in iter_runtime_api_routes(app.routes)
        if set(route.methods) & _UNSAFE_HTTP_METHODS
    )


def assert_mutating_route_authorization_contract(app: _Application) -> None:
    """Reject an app containing any unsafe route without one real dependency."""
    violations: list[str] = []
    for route in iter_runtime_api_routes(app.routes):
        if not (set(route.methods) & _UNSAFE_HTTP_METHODS):
            continue
        try:
            _ = get_route_action_permission_dependency(route)
        except RuntimeError as exc:
            violations.append(str(exc))

    if violations:
        details = "\n".join(f"- {violation}" for violation in violations)
        raise RuntimeError("mutating route authorization contract failed:\n" + details)


def install_route_authorization_openapi_contract(app: object) -> None:
    """Project every guarded route's typed requirement into OpenAPI."""
    application = cast("Any", app)
    safe_body_violations: list[str] = []
    for route in iter_runtime_api_routes(application.routes):
        candidate_methods = set(route.methods)
        guarded_safe_methods = candidate_methods - _UNSAFE_HTTP_METHODS
        optional_dependencies = route_optional_action_permission_dependencies(route)
        if not guarded_safe_methods or not (
            route_action_permission_dependencies(route) or optional_dependencies
        ):
            continue
        requirements = [
            dependency.requirement for dependency in route_action_permission_dependencies(route)
        ]
        requirements.extend(dependency.requirement for dependency in optional_dependencies)
        for requirement in requirements:
            if not requirement.resource_binding.allow_empty_body:
                safe_body_violations.extend(
                    f"{method} {route.path} ({requirement.permission.value})"
                    for method in sorted(guarded_safe_methods)
                )
    if safe_body_violations:
        details = "\n".join(f"- {violation}" for violation in safe_body_violations)
        raise RuntimeError("guarded safe route must declare allow_empty_body=True:\n" + details)

    original_openapi = application.openapi
    cached: dict[str, Any] | None = None

    def _custom_openapi() -> dict[str, Any]:
        nonlocal cached
        if cached is not None:
            return cached
        schema = deepcopy(original_openapi())
        for route in iter_runtime_api_routes(application.routes):
            if not route.include_in_schema:
                continue
            candidate_methods = set(route.methods)
            unsafe_methods = candidate_methods & _UNSAFE_HTTP_METHODS
            optional_dependencies = route_optional_action_permission_dependencies(route)
            guarded_safe_methods = (
                candidate_methods - _UNSAFE_HTTP_METHODS
                if route_action_permission_dependencies(route) or optional_dependencies
                else set()
            )
            protected_methods = unsafe_methods | guarded_safe_methods
            if not protected_methods:
                continue
            requirements = [
                dependency.requirement for dependency in route_action_permission_dependencies(route)
            ]
            optional_dependencies = route_optional_action_permission_dependencies(route)
            if unsafe_methods:
                requirements = [get_route_authorization_requirement(route)]

            def _binding_payload(requirement: RouteAuthorizationRequirement) -> dict[str, Any]:
                binding = requirement.resource_binding
                return {
                    "source": binding.source.value,
                    "resource_kind": binding.resource_kind,
                    **(
                        {"related_run_source": binding.related_run_source.value}
                        if binding.related_run_source is not None
                        else {}
                    ),
                    **(
                        {"path_parameter": binding.path_parameter}
                        if binding.path_parameter is not None
                        else {}
                    ),
                    **(
                        {"path_selector_parameters": list(binding.path_selector_parameters)}
                        if binding.path_selector_parameters
                        else {}
                    ),
                    **(
                        {"query_selector_parameters": list(binding.query_selector_parameters)}
                        if binding.query_selector_parameters
                        else {}
                    ),
                    **(
                        {"body_field": binding.body_field} if binding.body_field is not None else {}
                    ),
                    **(
                        {"parent_field": binding.parent_field}
                        if binding.parent_field is not None
                        else {}
                    ),
                    **(
                        {"selector_fields": list(binding.selector_fields)}
                        if binding.selector_fields
                        else {}
                    ),
                    **(
                        {"required_selector_fields": list(binding.required_selector_fields)}
                        if binding.required_selector_fields
                        else {}
                    ),
                    **(
                        {
                            "required_selector_alternatives": [
                                list(alternative)
                                for alternative in binding.required_selector_alternatives
                            ]
                        }
                        if binding.required_selector_alternatives
                        else {}
                    ),
                    **({"parent_required": True} if binding.parent_required else {}),
                    **({"allow_empty_body": True} if binding.allow_empty_body else {}),
                }

            for method in protected_methods:
                operation = schema["paths"][route.path_format][method.lower()]
                if requirements:
                    requirement = requirements[0]
                    operation["x-polisyos-action-permission"] = requirement.permission.value
                    operation["x-polisyos-resource-binding"] = _binding_payload(requirement)
                if optional_dependencies:
                    operation["x-polisyos-optional-action-permissions"] = [
                        {
                            "permission": dependency.requirement.permission.value,
                            "resource_binding": _binding_payload(dependency.requirement),
                        }
                        for dependency in optional_dependencies
                    ]
        cached = schema
        return schema

    application.openapi = _custom_openapi


__all__ = [
    "CANONICAL_ROLE_AUTHORIZATION_SOURCE",
    "DEPLOYMENT_SERVICE_AUTHORIZATION_SOURCE",
    "ORGANIZATION_APPOINTMENT_AUTHORIZATION_SOURCE",
    "ActionPermissionDependency",
    "ActionPermissionVerification",
    "BoundActionPermissionVerification",
    "CASBatchRequestAuthorizer",
    "DeploymentPrincipalGrantResolver",
    "MatchedAuthorizationRoute",
    "RelatedRunBindingSource",
    "ResourceBindingSource",
    "ResourceBindingSpec",
    "RouteAuthorizationRequirement",
    "assert_mutating_route_authorization_contract",
    "bind_organization_action",
    "get_route_action_permission_dependency",
    "get_route_authorization_requirement",
    "install_route_authorization_openapi_contract",
    "iter_route_dependency_calls",
    "mutating_route_permissions",
    "principal_from_access_scope",
    "require_action_permission",
    "route_action_permission_dependencies",
    "verify_cas_batch_for_request",
]
