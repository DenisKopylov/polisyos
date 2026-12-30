from __future__ import annotations

import pytest

from polisyos.core.contracts.runtime import AuthMeResponse as CoreAuthMeResponse
from polisyos.core.security.identity import PolicyOSRole
from polisyos.runtime.http.app import create_runtime_api_app
from polisyos.runtime.http.permissions import (
    ROLE_PERMISSION_GRANTS,
    RuntimePermission,
    permissions_for_roles,
)
from polisyos.runtime.http.routes.auth import AuthMeResponse as HttpAuthMeResponse
from polisyos.runtime.http.routes.auth import AuthOrganizationAuthority

_EXPECTED_RUNTIME_PERMISSION_VALUES = (
    "analysis.execute",
    "artifacts.batch.read",
    "artifacts.render",
    "artifacts.temporary_read",
    "control.support_status.view",
    "dashboard.view",
    "decisions.validity.publish",
    "evidence.acquire",
    "evidence.discover",
    "evidence.preview",
    "evidence.promotions.approve",
    "evidence.promotions.reject",
    "evidence.resolve",
    "evidence.review",
    "evidence.sae.analyze",
    "evidence.view",
    "fabric.impact.analyze",
    "fabric.quality.read",
    "fabric.trust.read",
    "knowledge.search",
    "knowledge.trigger",
    "knowledge.view",
    "lineage.batch.read",
    "mobility.analyze",
    "mode.analyst",
    "organization.emergency_revoke",
    "organization.onboard",
    "organization.operator_trial",
    "organization.transfer",
    "platform.admin",
    "platform.view",
    "public_counterexamples.participate",
    "runs.batch.read",
    "runs.feedback.evaluate",
    "runs.human_decisions.create",
    "jobs.cancel",
    "runs.launch",
    "runs.production_approval.create",
    "runs.reissue",
    "runs.review",
    "runs.view",
    "scenarios.create",
    "sources.registered_sql.admit",
    "sources.registered_sql.register",
    "sources.registered_sql.withdraw",
)

_ALL_RUNTIME_PERMISSION_VALUES: frozenset[str] = frozenset(_EXPECTED_RUNTIME_PERMISSION_VALUES)
_DEPLOYMENT_ONLY_PERMISSION_VALUES = frozenset(
    {
        "artifacts.temporary_read",
        "control.support_status.view",
        "jobs.cancel",
        "public_counterexamples.participate",
        "sources.registered_sql.admit",
        "sources.registered_sql.register",
        "sources.registered_sql.withdraw",
    }
)
_ROLE_GRANTABLE_PERMISSION_VALUES = (
    _ALL_RUNTIME_PERMISSION_VALUES - _DEPLOYMENT_ONLY_PERMISSION_VALUES
)
_ADMIN_ONLY_PERMISSION_VALUES: frozenset[str] = frozenset(
    {
        "decisions.validity.publish",
        "organization.emergency_revoke",
        "organization.onboard",
        "organization.operator_trial",
        "runs.production_approval.create",
        "runs.reissue",
    }
)
_HUMAN_DECISION_PERMISSION_VALUE = "runs.human_decisions.create"
_ORGANIZATION_TRANSFER_PERMISSION_VALUE = "organization.transfer"
_EXPECTED_ROLE_PERMISSION_VALUES: dict[PolicyOSRole, frozenset[str]] = {
    PolicyOSRole.ADMIN: _ROLE_GRANTABLE_PERMISSION_VALUES,
    PolicyOSRole.ANALYST: _ROLE_GRANTABLE_PERMISSION_VALUES
    - _ADMIN_ONLY_PERMISSION_VALUES
    - {"platform.admin", _ORGANIZATION_TRANSFER_PERMISSION_VALUE},
    PolicyOSRole.VIEWER: frozenset(
        {
            "artifacts.batch.read",
            "dashboard.view",
            "evidence.view",
            "fabric.quality.read",
            "fabric.trust.read",
            "knowledge.search",
            "knowledge.view",
            "lineage.batch.read",
            # The transport role admits the request. The handler still requires
            # the exact appointed successor and the current ownership revision.
            _ORGANIZATION_TRANSFER_PERMISSION_VALUE,
            "platform.view",
            "runs.batch.read",
            "runs.view",
        }
    ),
    PolicyOSRole.SERVICE: _ROLE_GRANTABLE_PERMISSION_VALUES
    - _ADMIN_ONLY_PERMISSION_VALUES
    - {
        "evidence.acquire",
        "scenarios.create",
        _HUMAN_DECISION_PERMISSION_VALUE,
        _ORGANIZATION_TRANSFER_PERMISSION_VALUE,
    },
    PolicyOSRole.SYSTEM: _ROLE_GRANTABLE_PERMISSION_VALUES
    - _ADMIN_ONLY_PERMISSION_VALUES
    - {
        "evidence.acquire",
        "scenarios.create",
        _HUMAN_DECISION_PERMISSION_VALUE,
        _ORGANIZATION_TRANSFER_PERMISSION_VALUE,
    },
}


def test_runtime_permission_values_are_unique_and_stable() -> None:
    values = tuple(permission.value for permission in RuntimePermission)

    assert values == _EXPECTED_RUNTIME_PERMISSION_VALUES
    assert len(values) == len(set(values))
    assert len(RuntimePermission.__members__) == len(values)


def test_role_grants_only_contain_runtime_permission_members() -> None:
    assert set(ROLE_PERMISSION_GRANTS) == set(PolicyOSRole)
    assert all(
        isinstance(permission, RuntimePermission)
        for grants in ROLE_PERMISSION_GRANTS.values()
        for permission in grants
    )
    assert ROLE_PERMISSION_GRANTS[PolicyOSRole.ADMIN] == frozenset(
        RuntimePermission(value) for value in _ROLE_GRANTABLE_PERMISSION_VALUES
    )


def test_deployment_only_permissions_have_no_role_grant() -> None:
    assert all(
        _DEPLOYMENT_ONLY_PERMISSION_VALUES.isdisjoint(
            permission.value for permission in ROLE_PERMISSION_GRANTS[role]
        )
        for role in PolicyOSRole
    )


@pytest.mark.parametrize("role", list(PolicyOSRole))
def test_role_grants_match_exact_normative_matrix(role: PolicyOSRole) -> None:
    actual_values = frozenset(permission.value for permission in ROLE_PERMISSION_GRANTS[role])

    assert actual_values == _EXPECTED_ROLE_PERMISSION_VALUES[role]
    assert permissions_for_roles([role]) == sorted(
        ROLE_PERMISSION_GRANTS[role],
        key=lambda permission: permission.value,
    )


def test_role_permission_union_is_stable_and_empty_roles_deny_all() -> None:
    assert permissions_for_roles([]) == []

    roles = [PolicyOSRole.VIEWER, PolicyOSRole.ANALYST]
    expected = sorted(
        ROLE_PERMISSION_GRANTS[PolicyOSRole.VIEWER] | ROLE_PERMISSION_GRANTS[PolicyOSRole.ANALYST],
        key=lambda permission: permission.value,
    )
    assert permissions_for_roles(roles) == expected


def test_non_admin_roles_never_gain_admin_only_authority() -> None:
    admin_only_permissions = {RuntimePermission(value) for value in _ADMIN_ONLY_PERMISSION_VALUES}

    for role in PolicyOSRole:
        if role is not PolicyOSRole.ADMIN:
            assert ROLE_PERMISSION_GRANTS[role].isdisjoint(admin_only_permissions)


def test_human_decision_create_is_only_granted_to_accountable_human_roles() -> None:
    permission = RuntimePermission.RUNS_HUMAN_DECISIONS_CREATE

    assert permission in ROLE_PERMISSION_GRANTS[PolicyOSRole.ADMIN]
    assert permission in ROLE_PERMISSION_GRANTS[PolicyOSRole.ANALYST]
    assert all(
        permission not in ROLE_PERMISSION_GRANTS[role]
        for role in (PolicyOSRole.VIEWER, PolicyOSRole.SERVICE, PolicyOSRole.SYSTEM)
    )


def test_http_auth_me_preserves_core_fields_and_adds_only_optional_projections() -> None:
    core_fields = CoreAuthMeResponse.model_fields
    http_fields = HttpAuthMeResponse.model_fields
    optional_projections = {
        "auth_session_revision": str | None,
        "control_actor_ref": str | None,
        "organization_authority": AuthOrganizationAuthority | None,
    }

    assert http_fields.keys() == core_fields.keys() | optional_projections.keys()
    for name, annotation in optional_projections.items():
        assert http_fields[name].annotation == annotation
        assert not http_fields[name].is_required()
        assert http_fields[name].default is None
    for field_name, core_field in core_fields.items():
        if field_name == "permissions":
            continue
        http_field = http_fields[field_name]
        assert http_field.annotation == core_field.annotation
        assert http_field.is_required() == core_field.is_required()
        assert http_field.default == core_field.default
        assert http_field.default_factory == core_field.default_factory


def test_openapi_projects_runtime_permission_enum() -> None:
    openapi = create_runtime_api_app().openapi()
    auth_me_response = openapi["paths"]["/api/v1/auth/me"]["get"]["responses"]["200"]
    response_schema = auth_me_response["content"]["application/json"]["schema"]
    schemas = openapi["components"]["schemas"]

    assert response_schema == {"$ref": "#/components/schemas/AuthMeResponse"}
    assert schemas["AuthMeResponse"]["properties"]["permissions"]["items"] == {
        "$ref": "#/components/schemas/RuntimePermission"
    }
    assert tuple(schemas["RuntimePermission"]["enum"]) == _EXPECTED_RUNTIME_PERMISSION_VALUES
