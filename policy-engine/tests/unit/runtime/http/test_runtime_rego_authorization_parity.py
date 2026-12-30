"""Behavioral parity guards for the runtime action/Rego authorization bridge."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from copy import deepcopy
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
from _helpers.runtime_http import iter_framework_routes
from pydantic import TypeAdapter

from polisyos.core.artifacts import ArtifactID
from polisyos.core.contracts.control import RunLaunchResponse, WorkflowRunRequest
from polisyos.core.contracts.runtime import ApiMeta
from polisyos.core.security.access_scope import AccessScope
from polisyos.core.security.authz import AuthzDecision, AuthzInput, AuthzResult
from polisyos.core.security.identity import PIIAccessLevel
from polisyos.runtime.http.authorization import (
    ActionPermissionVerification,
    BoundActionPermissionVerification,
    ResourceBindingSource,
    ResourceBindingSpec,
    RouteAuthorizationRequirement,
    get_route_action_permission_dependency,
    get_route_authorization_requirement,
    route_action_permission_dependencies,
)
from polisyos.runtime.http.errors import RuntimeHTTPError
from polisyos.runtime.http.opa_input import (
    CANONICAL_ROLE_AUTHORIZATION_SOURCE,
    DEPLOYMENT_SERVICE_AUTHORIZATION_SOURCE,
    RuntimeActionAuthzInput,
    RuntimePrincipalAuthzInput,
)
from polisyos.runtime.http.permissions import RuntimePermission, permissions_for_roles
from polisyos.runtime.http.resource_binding import (
    BindingAuthority,
    BoundAuthorizationResource,
    bind_authorization_resource,
)
from polisyos.runtime.http.security import PolicyOSRole
from tests.unit.runtime.http import test_runtime_api_authz as authz_fixtures
from tests.unit.runtime.http.test_runtime_api_authz import (
    _build_secure_client,
    _CaptureOPA,
    _claims,
    _fixture_bearer,
)

# Seed run ownership and the HTTP client from the very same registered cell.
_runtime_api_authz_catalog_selection = authz_fixtures._runtime_api_authz_catalog_selection
runtime_api_env = authz_fixtures.runtime_api_env

if TYPE_CHECKING:
    from collections.abc import Mapping

    from polisyos.runtime.http.route_contexts import RuntimeAPIRoute


_REPO_ROOT = Path(__file__).resolve().parents[4]
_POLICY_DIR = _REPO_ROOT / "ops" / "policy" / "policies"
_POLICY_CHART = _REPO_ROOT / "ops" / "cloud" / "helm" / "polisyos-cell"
_OPA_REPRODUCTION_COMMAND = (
    "opa check --strict ops/policy/policies && opa test --fail-on-empty -v ops/policy/policies"
)
_UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _opa_eval(query: str, *, input_value: Mapping[str, object] | None = None) -> Any:
    opa = shutil.which("opa")
    if opa is None:
        pytest.fail(
            "OPA is required for runtime authorization parity; run: " + _OPA_REPRODUCTION_COMMAND
        )
    completed = subprocess.run(
        [
            opa,
            "eval",
            "--format=json",
            "--strict-builtin-errors",
            "--data",
            str(_POLICY_DIR),
            "--stdin-input",
            query,
        ],
        input=json.dumps(dict(input_value or {})),
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr
    document = json.loads(completed.stdout)
    results = document.get("result", [])
    assert len(results) == 1, document
    expressions = results[0].get("expressions", [])
    assert len(expressions) == 1, document
    return expressions[0]["value"]


def _authorities_for_binding(spec: ResourceBindingSpec) -> frozenset[BindingAuthority]:
    if spec.source in {
        ResourceBindingSource.OWNED_EXISTING_PATH,
        ResourceBindingSource.OWNED_EXISTING_BATCH,
        ResourceBindingSource.RESOLVED_SELECTOR_BATCH,
    }:
        return frozenset({BindingAuthority.OWNERSHIP_VERIFIED})
    if spec.source is ResourceBindingSource.RESOLVED_SELECTOR:
        return frozenset({BindingAuthority.CONTENT_RESOLVED_UNSCOPED})
    if spec.source is ResourceBindingSource.REQUEST_COMPOSITE:
        return frozenset({BindingAuthority.REQUEST_BOUND})
    if spec.source is ResourceBindingSource.TENANT_COLLECTION:
        return frozenset({BindingAuthority.TENANT_COLLECTION})
    if spec.source is ResourceBindingSource.OWNED_PARENT_OR_REQUEST_COMPOSITE:
        if spec.parent_required:
            return frozenset({BindingAuthority.OWNERSHIP_VERIFIED})
        return frozenset(
            {
                BindingAuthority.OWNERSHIP_VERIFIED,
                BindingAuthority.REQUEST_BOUND,
            }
        )
    if spec.source is ResourceBindingSource.CANDIDATE_TARGET_SLOT:
        authorities = {BindingAuthority.CANDIDATE}
        if spec.path_parameter is not None:
            authorities.add(BindingAuthority.OWNERSHIP_VERIFIED)
        return frozenset(authorities)
    raise AssertionError(f"unsupported binding source: {spec.source.value}")


def _live_action_contracts(app: object) -> dict[str, dict[str, set[str]]]:
    contracts: dict[str, dict[str, set[str]]] = {}
    for candidate in iter_framework_routes(app):
        if not route_action_permission_dependencies(candidate):
            continue
        requirement = get_route_authorization_requirement(candidate)
        resource_class = requirement.resource_binding.resource_kind
        authorities = {
            authority.value for authority in _authorities_for_binding(requirement.resource_binding)
        }
        by_resource = contracts.setdefault(requirement.permission.value, {})
        by_resource.setdefault(resource_class, set()).update(authorities)
    return contracts


def test_rego_permission_vocabulary_matches_canonical_server_enum() -> None:
    rego_permissions = set(_opa_eval("data.polisyos.authz.action_permission.permission_vocabulary"))
    server_permissions = {permission.value for permission in RuntimePermission}

    assert rego_permissions == server_permissions
    service_read_contracts = _opa_eval(
        "data.polisyos.authz.action_permission.service_read_contracts"
    )
    assert set(service_read_contracts) == {
        RuntimePermission.ARTIFACTS_TEMPORARY_READ.value,
        RuntimePermission.RUNS_VIEW.value,
    }
    assert set(service_read_contracts[RuntimePermission.ARTIFACTS_TEMPORARY_READ.value]) == {
        "^/api/v1/auth/me$",
        "^/api/v1/artifacts/sha256:[0-9a-f]{64}/(content|download)$",
    }


def _runtime_policy_bytes(policy_dir: Path) -> dict[str, bytes]:
    return {
        path.name: path.read_bytes()
        for path in policy_dir.glob("*.rego")
        if not path.name.endswith("_test.rego")
    }


def test_shipped_rego_modules_match_the_canonical_bundle() -> None:
    canonical_policies = _runtime_policy_bytes(_POLICY_DIR)
    assert canonical_policies
    assert _runtime_policy_bytes(_POLICY_CHART / "policies") == canonical_policies


@pytest.mark.skipif(shutil.which("helm") is None, reason="requires native Helm chart render")
def test_rendered_opa_configmap_preserves_exact_canonical_policy_bytes() -> None:
    yaml = pytest.importorskip("yaml")
    rendered = subprocess.run(
        [
            "helm",
            "template",
            "runtime-authorization",
            str(_POLICY_CHART),
            "--set",
            "cell.id=cell-opa-parity",
            "--show-only",
            "templates/configmap-opa-policies.yaml",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    configmap = yaml.safe_load(rendered.stdout)

    assert configmap["kind"] == "ConfigMap"
    assert configmap["metadata"]["name"].endswith("-opa-policies")
    actual = {name: value.encode("utf-8") for name, value in configmap["data"].items()}
    assert actual == _runtime_policy_bytes(_POLICY_DIR)


def test_rego_deployment_only_permissions_have_no_canonical_role_grant() -> None:
    role_permission_values = {
        permission.value for role in PolicyOSRole for permission in permissions_for_roles({role})
    }
    deployment_only = set(
        _opa_eval("data.polisyos.authz.action_permission.deployment_only_permissions")
    )

    assert deployment_only == {
        RuntimePermission.ARTIFACTS_TEMPORARY_READ.value,
        RuntimePermission.CONTROL_SUPPORT_STATUS_VIEW.value,
        RuntimePermission.JOBS_CANCEL.value,
        RuntimePermission.PUBLIC_COUNTEREXAMPLES_PARTICIPATE.value,
        RuntimePermission.REGISTERED_SQL_ADMIT.value,
        RuntimePermission.REGISTERED_SQL_REGISTER.value,
        RuntimePermission.REGISTERED_SQL_WITHDRAW.value,
    }
    assert deployment_only.isdisjoint(role_permission_values)


def test_human_decision_permission_and_owned_resource_match_rego(
    runtime_api_env,
) -> None:
    contracts = _live_action_contracts(runtime_api_env["app"])

    assert contracts["runs.human_decisions.create"] == {
        "runtime.run.human_decision": {"ownership_verified"}
    }
    assert _opa_eval("data.polisyos.authz.action_permission.action_contracts")[
        "runs.human_decisions.create"
    ] == {"runtime.run.human_decision": ["ownership_verified"]}


def _expanded_route_patterns(pattern: str) -> set[str]:
    """Expand only finite literal end segments, preserving the exact prefix grammar."""
    optional = re.fullmatch(r"(.+)\((/[a-z-]+)\)\?\$", pattern)
    if optional:
        prefix, suffix = optional.groups()
        return {prefix + "$", prefix + suffix + "$"}
    alternatives = re.fullmatch(r"(.+/)\(([a-z-]+(?:\|[a-z-]+)+)\)\$", pattern)
    if alternatives:
        prefix, choices = alternatives.groups()
        return {prefix + choice + "$" for choice in choices.split("|")}
    return {pattern}


def _route_segment_pattern(route: RuntimeAPIRoute, resource: str, segment: str) -> str:
    """Include canonical artifact spelling and FastAPI's declared Path constraints."""
    if not (segment.startswith("{") and segment.endswith("}")):
        return re.escape(segment).replace(r"\-", "-")
    parameter = segment[1:-1]
    converter = route.param_convertors[parameter].regex
    if resource == "runtime.artifact.policy_view" and parameter == "artifact_id":
        pattern = ArtifactID.model_json_schema(mode="serialization")["pattern"]
    elif resource in {"runtime.policy_revision.read", "runtime.policy_revision.edit"}:
        annotation = route.endpoint.__annotations__[parameter]
        if isinstance(annotation, str):
            from typing import get_type_hints

            annotation = get_type_hints(route.endpoint, include_extras=True)[parameter]
        pattern = TypeAdapter(annotation).json_schema()["pattern"]
    else:
        return converter
    assert converter == "[^/]+" and pattern.startswith("^") and pattern.endswith("$")
    return pattern[1:-1]


def test_rego_action_resource_contracts_match_live_guarded_router() -> None:
    from polisyos.runtime.http.app import create_runtime_api_app
    from polisyos.runtime.http.routes.public_decisions import local_counterexamples_router

    raw_contracts = _opa_eval("data.polisyos.authz.action_permission.action_contracts")
    rego_contracts = {
        permission: {
            resource_class: set(authorities) for resource_class, authorities in resources.items()
        }
        for permission, resources in raw_contracts.items()
    }

    app = create_runtime_api_app()
    # The default app has no locally appointed counterexample owner. Check the
    # shipped optional router separately, without installing it into the app.
    live = _live_action_contracts(app)
    optional = _live_action_contracts(local_counterexamples_router)
    assert set(optional) == {RuntimePermission.PUBLIC_COUNTEREXAMPLES_PARTICIPATE.value}
    assert live.keys().isdisjoint(optional)
    assert rego_contracts == live | optional
    assert set(_opa_eval("data.polisyos.authz.action_permission.binding_authority_vocabulary")) == {
        authority.value for authority in BindingAuthority
    }

    protected_paths = _opa_eval("data.polisyos.authz.action_permission.protected_resource_paths")
    actual_paths: dict[str, set[tuple[str, str]]] = {}
    for route in (
        *iter_framework_routes(app),
        *iter_framework_routes(local_counterexamples_router),
    ):
        if not route_action_permission_dependencies(route):
            continue
        requirement = get_route_authorization_requirement(route)
        resource = requirement.resource_binding.resource_kind
        if resource not in protected_paths:
            continue
        segments = (
            _route_segment_pattern(route, resource, segment)
            for segment in route.path_format.split("/")
        )
        path_pattern = f"^{'/'.join(segments)}$"
        actual_paths.setdefault(resource, set()).update(
            (method, path_pattern) for method in route.methods
        )
    assert actual_paths == {
        resource: {
            (contract["method"], expanded)
            for pattern in contract["patterns"]
            for expanded in _expanded_route_patterns(pattern)
        }
        for resource, contract in protected_paths.items()
    }


def test_runtime_opa_input_projects_exact_sealed_action_contract() -> None:
    requirement = RouteAuthorizationRequirement(
        permission=RuntimePermission.RUNS_LAUNCH,
        resource_binding=ResourceBindingSpec(
            source=ResourceBindingSource.TENANT_COLLECTION,
            resource_kind="runtime.run_collection",
        ),
    )
    verification = ActionPermissionVerification(
        requirement=requirement,
        subject="service:canary",
        tenant_id="tenant-a",
        jwt_id="service-token-1",
        roles=frozenset({PolicyOSRole.SERVICE}),
        authorization_source=DEPLOYMENT_SERVICE_AUTHORIZATION_SOURCE,
        granted_permissions=(RuntimePermission.RUNS_LAUNCH,),
    )
    digest = "sha256:" + "0" * 64
    bound_resource = BoundAuthorizationResource(
        requirement=requirement,
        tenant_id="tenant-a",
        resource_kind="runtime.run_collection.tenant_collection",
        resource_id=f"urn:polisyos:runtime-authorization-resource:v1:{digest}",
        resource_digest=digest,
        authority=BindingAuthority.TENANT_COLLECTION,
        body_sha256="sha256:" + "1" * 64,
        query_sha256="sha256:" + "2" * 64,
        canonical_selectors=(("tenant_id", '"tenant-a"'),),
    )
    scope = AccessScope(
        tenant_id="tenant-a",
        cell_id="cell-a",
        principal_type="service",
        user_sub="",
        roles=frozenset({PolicyOSRole.SERVICE}),
        max_pii_tier=PIIAccessLevel.HIGH,
        mfa_verified=False,
        spiffe_id="spiffe://polisyos.test/canary",
    )
    base_input = AuthzInput.for_http_request(
        request_method="POST",
        request_path="/api/v1/control/runs",
        request_headers={},
        scope=scope,
        resource_tenant_id="tenant-a",
        resource_kind=bound_resource.resource_kind,
        resource_artifact_id=bound_resource.resource_id,
    )

    runtime_input = RuntimeActionAuthzInput.from_bound_action(
        base_input=base_input,
        verification=verification,
        bound_resource=bound_resource,
        principal_permissions=(RuntimePermission.RUNS_LAUNCH,),
        authorization_source=DEPLOYMENT_SERVICE_AUTHORIZATION_SOURCE,
    )

    payload = runtime_input.to_opa_input()
    assert payload["action"] == {"permission": "runs.launch"}
    assert payload["identity"]["permissions"] == ["runs.launch"]
    assert payload["identity"]["authorization_source"] == "deployment_service_principal"
    assert payload["resource"]["class"] == "runtime.run_collection"
    assert payload["resource"]["binding_authority"] == "tenant_collection"

    with pytest.raises(ValueError, match="sealed action verification"):
        RuntimeActionAuthzInput.from_bound_action(
            base_input=base_input,
            verification=verification,
            bound_resource=bound_resource,
            principal_permissions=(RuntimePermission.EVIDENCE_ACQUIRE,),
            authorization_source=DEPLOYMENT_SERVICE_AUTHORIZATION_SOURCE,
        )
    with pytest.raises(ValueError, match="sealed action verification"):
        RuntimeActionAuthzInput.from_bound_action(
            base_input=base_input,
            verification=verification,
            bound_resource=bound_resource,
            principal_permissions=(RuntimePermission.RUNS_LAUNCH,),
            authorization_source=CANONICAL_ROLE_AUTHORIZATION_SOURCE,
        )


def test_runtime_middleware_sends_sealed_action_contract_to_opa(
    runtime_api_env,
) -> None:
    opa = _CaptureOPA()
    bearer = _fixture_bearer("rego-action-input")
    client, cell, provider = _build_secure_client(
        runtime_api_env,
        opa_client=opa,
        claims_by_token={},
        raise_server_exceptions=False,
    )
    provider.put_claim(
        bearer,
        _claims(
            tenant_id=runtime_api_env["tenant_a"],
            cell_id=cell.cell_id,
            jti="jwt-rego-action-input",
            roles=frozenset({PolicyOSRole.ADMIN}),
        ),
    )

    with client:
        response = client.post(
            "/api/v1/control/runs",
            headers={
                "Authorization": f"Bearer {bearer}",
                "X-Tenant-ID": runtime_api_env["tenant_a"],
            },
            json={},
        )

    assert response.status_code == 422
    assert len(opa.inputs) == 1
    runtime_input = opa.inputs[0]
    assert type(runtime_input) is RuntimeActionAuthzInput
    payload = runtime_input.to_opa_input()
    assert payload["action"] == {"permission": "runs.launch"}
    assert payload["resource"]["class"] == "runtime.run_collection"
    assert payload["resource"]["binding_authority"] == "tenant_collection"
    assert payload["identity"]["authorization_source"] == (CANONICAL_ROLE_AUTHORIZATION_SOURCE)
    assert set(payload["identity"]["permissions"]) == {
        permission.value for permission in permissions_for_roles(frozenset({PolicyOSRole.ADMIN}))
    }


def test_guarded_safe_route_emits_runtime_action_opa_input(runtime_api_env) -> None:
    opa = _CaptureOPA()
    bearer = _fixture_bearer("rego-guarded-safe-input")
    client, cell, provider = _build_secure_client(
        runtime_api_env,
        opa_client=opa,
        claims_by_token={},
        raise_server_exceptions=False,
    )
    provider.put_claim(
        bearer,
        _claims(
            tenant_id=runtime_api_env["tenant_a"],
            cell_id=cell.cell_id,
            jti="jwt-rego-guarded-safe-input",
            roles=frozenset({PolicyOSRole.ADMIN}),
        ),
    )

    with client:
        response = client.get(
            f"/api/v1/runs/{runtime_api_env['core_run_id']}/human-decision-gate",
            params={"source_kind": "production_approval"},
            headers={
                "Authorization": f"Bearer {bearer}",
                "X-Tenant-ID": runtime_api_env["tenant_a"],
            },
        )

    assert response.status_code == 200, response.text
    assert len(opa.inputs) == 1
    runtime_input = opa.inputs[0]
    assert type(runtime_input) is RuntimeActionAuthzInput
    assert runtime_input.to_opa_input()["action"] == {"permission": "runs.review"}


def test_rego_allows_exact_guarded_human_decision_read() -> None:
    scope = AccessScope(
        tenant_id="tenant-a",
        cell_id="cell-a",
        principal_type="user",
        user_sub="reviewer-a",
        roles=frozenset({PolicyOSRole.ADMIN}),
        max_pii_tier=PIIAccessLevel.CRITICAL,
        mfa_verified=True,
        spiffe_id="",
    )
    requirement = RouteAuthorizationRequirement(
        permission=RuntimePermission.RUNS_REVIEW,
        resource_binding=ResourceBindingSpec(
            source=ResourceBindingSource.OWNED_EXISTING_PATH,
            resource_kind="runtime.run.human_decision_gate",
            path_parameter="run_id",
            query_selector_parameters=("source_kind",),
            allow_empty_body=True,
        ),
    )
    verification = ActionPermissionVerification(
        requirement=requirement,
        subject="reviewer-a",
        tenant_id="tenant-a",
        jwt_id="jwt-guarded-safe-rego",
        roles=frozenset({PolicyOSRole.ADMIN}),
        authorization_source=CANONICAL_ROLE_AUTHORIZATION_SOURCE,
        granted_permissions=(RuntimePermission.RUNS_REVIEW,),
    )
    digest = "sha256:" + "1" * 64
    bound = BoundAuthorizationResource(
        requirement=requirement,
        tenant_id="tenant-a",
        resource_kind="runtime.run.human_decision_gate.ownership_verified",
        resource_id=f"urn:polisyos:runtime-authorization-resource:v1:{digest}",
        resource_digest=digest,
        authority=BindingAuthority.OWNERSHIP_VERIFIED,
        body_sha256="sha256:" + "2" * 64,
        query_sha256="sha256:" + "3" * 64,
        canonical_selectors=(("run_id", '"run-a"'),),
    )
    base = AuthzInput.for_http_request(
        request_method="GET",
        request_path="/api/v1/runs/run-a/human-decision-gate",
        request_headers={},
        scope=scope,
        resource_tenant_id="tenant-a",
        resource_kind=bound.resource_kind,
        resource_artifact_id=bound.resource_id,
    )
    projected = RuntimeActionAuthzInput.from_bound_action(
        base_input=base,
        verification=verification,
        bound_resource=bound,
    )

    assert (
        _opa_eval(
            "data.polisyos.authz.decision.allow",
            input_value=projected.to_opa_input(),
        )
        is True
    )


@pytest.mark.parametrize(
    ("path", "grants", "expected"),
    [
        ("/api/v1/control/jobs/job-1", (RuntimePermission.RUNS_VIEW,), False),
        ("/api/v1/runs/run-1", (RuntimePermission.RUNS_VIEW,), True),
        (
            "/api/v1/control/jobs/job-1/support-status",
            (RuntimePermission.CONTROL_SUPPORT_STATUS_VIEW,),
            False,
        ),
        (
            "/api/v1/control/jobs/job-1/support-status",
            (RuntimePermission.RUNS_VIEW,),
            False,
        ),
        (
            "/api/v1/control/jobs/job-1",
            (RuntimePermission.CONTROL_SUPPORT_STATUS_VIEW,),
            False,
        ),
        (
            "/api/v1/runs/run-1",
            (RuntimePermission.CONTROL_SUPPORT_STATUS_VIEW,),
            False,
        ),
        (
            "/api/v1/artifacts/sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/content",
            (RuntimePermission.CONTROL_SUPPORT_STATUS_VIEW,),
            False,
        ),
        (
            "/api/v1/artifacts/sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/download",
            (RuntimePermission.CONTROL_SUPPORT_STATUS_VIEW,),
            False,
        ),
        (
            "/api/v1/runs/run-1/timeline",
            (RuntimePermission.RUNS_LAUNCH, RuntimePermission.RUNS_VIEW),
            True,
        ),
        ("/api/v1/control/jobs/job-1", (RuntimePermission.RUNS_LAUNCH,), False),
        ("/api/v1/control/data/secret", (RuntimePermission.RUNS_VIEW,), False),
    ],
)
def test_server_service_read_expectation_matches_rego(
    path: str,
    grants: tuple[RuntimePermission, ...],
    expected: bool,
) -> None:
    scope = AccessScope(
        tenant_id="tenant-a",
        cell_id="cell-a",
        principal_type="user",
        user_sub="runtime-canary",
        roles=frozenset({PolicyOSRole.ADMIN}),
        max_pii_tier=PIIAccessLevel.CRITICAL,
        mfa_verified=False,
        spiffe_id="",
    )
    base_input = AuthzInput.for_http_request(
        request_method="GET",
        request_path=path,
        request_headers={},
        scope=scope,
        resource_tenant_id="tenant-a",
        resource_kind="http_resource",
    )
    projected = RuntimePrincipalAuthzInput.from_verified_principal(
        base_input=base_input,
        principal_permissions=grants,
        authorization_source=DEPLOYMENT_SERVICE_AUTHORIZATION_SOURCE,
    )

    rego_allowed = _opa_eval(
        "data.polisyos.authz.decision.allow",
        input_value=projected.to_opa_input(),
    )
    allowed_service_reads = {
        RuntimePermission.RUNS_VIEW: {
            "/api/v1/runs/run-1",
            "/api/v1/runs/run-1/timeline",
        },
    }
    server_expected = any(path in allowed_service_reads.get(grant, set()) for grant in grants)
    assert server_expected is expected
    assert rego_allowed is server_expected


def test_support_status_requires_typed_action_guard() -> None:
    scope = AccessScope(
        tenant_id="tenant-a",
        cell_id="cell-a",
        principal_type="user",
        user_sub="shared-external-subject",
        roles=frozenset(),
        max_pii_tier=PIIAccessLevel.NONE,
        mfa_verified=False,
        spiffe_id="",
    )
    base_input = AuthzInput.for_http_request(
        request_method="GET",
        request_path="/api/v1/control/jobs/job-1/support-status",
        request_headers={},
        scope=scope,
        resource_tenant_id="tenant-a",
        resource_kind="http_resource",
    )
    projected = RuntimePrincipalAuthzInput.from_verified_principal(
        base_input=base_input,
        principal_permissions=(RuntimePermission.CONTROL_SUPPORT_STATUS_VIEW,),
        authorization_source=DEPLOYMENT_SERVICE_AUTHORIZATION_SOURCE,
    )

    assert not _opa_eval(
        "data.polisyos.authz.decision.allow",
        input_value=projected.to_opa_input(),
    )


class _DecisionInputMutation(StrEnum):
    NONE = "none"
    UNKNOWN_ACTION = "unknown_action"
    MALFORMED_ACTION = "malformed_action"
    KNOWN_ACTION_WRONG_RESOURCE = "known_action_wrong_resource"
    UNKNOWN_RESOURCE = "unknown_resource"
    UNKNOWN_AUTHORITY = "unknown_authority"
    UNKNOWN_SOURCE = "unknown_source"
    UNKNOWN_GRANT = "unknown_grant"
    MISSING_GRANT = "missing_grant"
    CROSS_TENANT = "cross_tenant"
    FABRICATED_TENANT = "fabricated_tenant"


@dataclass(frozen=True, slots=True)
class _DecisionParityCase:
    name: str
    route_path: str
    role: PolicyOSRole
    body: bytes
    mutation: _DecisionInputMutation = _DecisionInputMutation.NONE


_DECISION_PARITY_CASES = (
    _DecisionParityCase(
        "analyst_launch",
        "/api/v1/control/runs",
        PolicyOSRole.ANALYST,
        b"{}",
    ),
    _DecisionParityCase(
        "viewer_launch",
        "/api/v1/control/runs",
        PolicyOSRole.VIEWER,
        b"{}",
    ),
    _DecisionParityCase(
        "admin_ingestion",
        "/api/v1/control/data/ingest",
        PolicyOSRole.ADMIN,
        b'{"datasets":[{"dataset_id":"dataset-a"}]}',
    ),
    _DecisionParityCase(
        "admin_unscoped_resolution",
        "/api/v1/control/data/resolve",
        PolicyOSRole.ADMIN,
        b'{"data_needs":[{"need_id":"need-a"}]}',
    ),
    _DecisionParityCase(
        "request_bound_resource_with_fabricated_tenant",
        "/api/v1/control/data/resolve",
        PolicyOSRole.ADMIN,
        b'{"data_needs":[{"need_id":"need-a"}]}',
        _DecisionInputMutation.FABRICATED_TENANT,
    ),
    _DecisionParityCase(
        "cross_tenant_launch",
        "/api/v1/control/runs",
        PolicyOSRole.ADMIN,
        b"{}",
        _DecisionInputMutation.CROSS_TENANT,
    ),
    _DecisionParityCase(
        "unknown_action",
        "/api/v1/control/runs",
        PolicyOSRole.ADMIN,
        b"{}",
        _DecisionInputMutation.UNKNOWN_ACTION,
    ),
    _DecisionParityCase(
        "malformed_action",
        "/api/v1/control/runs",
        PolicyOSRole.ADMIN,
        b"{}",
        _DecisionInputMutation.MALFORMED_ACTION,
    ),
    _DecisionParityCase(
        "known_action_wrong_resource",
        "/api/v1/control/runs",
        PolicyOSRole.ADMIN,
        b"{}",
        _DecisionInputMutation.KNOWN_ACTION_WRONG_RESOURCE,
    ),
    _DecisionParityCase(
        "unknown_resource",
        "/api/v1/control/runs",
        PolicyOSRole.ADMIN,
        b"{}",
        _DecisionInputMutation.UNKNOWN_RESOURCE,
    ),
    _DecisionParityCase(
        "unknown_authority",
        "/api/v1/control/runs",
        PolicyOSRole.ADMIN,
        b"{}",
        _DecisionInputMutation.UNKNOWN_AUTHORITY,
    ),
)


def _live_route(app: object, *, method: str, path: str) -> RuntimeAPIRoute:
    matches = [
        candidate
        for candidate in iter_framework_routes(app)
        if candidate.path == path and method in candidate.methods
    ]
    assert len(matches) == 1, (method, path, matches)
    return matches[0]


def _project_live_server_action(
    app: object,
    *,
    route_path: str,
    role: PolicyOSRole,
    body: bytes,
) -> tuple[bool, dict[str, Any]]:
    route = _live_route(app, method="POST", path=route_path)
    dependency = get_route_action_permission_dependency(cast("Any", route))
    claims = _claims(
        tenant_id="tenant-a",
        cell_id="cell-a",
        jti=f"parity-{role.value}",
        roles=frozenset({role}),
    )
    scope = AccessScope.from_user_claims(claims)
    request = SimpleNamespace(
        method="POST",
        path_params={},
        scope={"query_string": b""},
        state=SimpleNamespace(
            user_claims=claims,
            access_scope=scope,
            authz_effective_scope=scope,
        ),
        app=app,
    )
    try:
        verification = dependency._authorize(cast("Any", request))
    except RuntimeHTTPError:
        fallback_allowed, fallback_payload = _project_live_server_action(
            app,
            route_path=route_path,
            role=PolicyOSRole.ADMIN,
            body=body,
        )
        assert fallback_allowed
        fallback_payload["identity"]["roles"] = [role.value]
        fallback_payload["identity"]["permissions"] = [
            permission.value
            for permission in sorted(
                permissions_for_roles(frozenset({role})),
                key=lambda permission: permission.value,
            )
        ]
        return False, fallback_payload

    assert type(verification) is ActionPermissionVerification
    bound_resource = bind_authorization_resource(
        cast("Any", request),
        dependency.requirement,
        body,
    )
    base_input = AuthzInput.for_http_request(
        request_method="POST",
        request_path=route_path,
        request_headers={},
        scope=scope,
        resource_tenant_id=bound_resource.tenant_id or "",
        resource_kind=bound_resource.resource_kind,
        resource_artifact_id=bound_resource.resource_id,
    )
    projected = RuntimeActionAuthzInput.from_bound_action(
        base_input=base_input,
        verification=verification,
        bound_resource=bound_resource,
    )
    return True, projected.to_opa_input()


def _mutate_live_server_input(
    payload: dict[str, Any],
    mutation: _DecisionInputMutation,
) -> dict[str, Any]:
    candidate = deepcopy(payload)
    if mutation is _DecisionInputMutation.NONE:
        return candidate
    if mutation is _DecisionInputMutation.UNKNOWN_ACTION:
        permission = str(candidate["action"]["permission"])
        candidate["action"]["permission"] = f"{permission}.synonym"
    elif mutation is _DecisionInputMutation.MALFORMED_ACTION:
        candidate["action"] = "runs.launch"
    elif mutation is _DecisionInputMutation.KNOWN_ACTION_WRONG_RESOURCE:
        candidate["action"]["permission"] = "evidence.acquire"
    elif mutation is _DecisionInputMutation.UNKNOWN_RESOURCE:
        candidate["resource"]["class"] = "runtime.run_collection.synonym"
        candidate["resource"]["kind"] = "runtime.run_collection.synonym.tenant_collection"
    elif mutation is _DecisionInputMutation.UNKNOWN_AUTHORITY:
        candidate["resource"]["binding_authority"] = "self_asserted"
        candidate["resource"]["kind"] = "runtime.run_collection.self_asserted"
    elif mutation is _DecisionInputMutation.UNKNOWN_SOURCE:
        candidate["identity"]["authorization_source"] = "self_asserted"
    elif mutation is _DecisionInputMutation.UNKNOWN_GRANT:
        permission = str(candidate["action"]["permission"])
        candidate["identity"]["permissions"].append(f"{permission}.synonym")
    elif mutation is _DecisionInputMutation.MISSING_GRANT:
        candidate["identity"]["permissions"].remove(candidate["action"]["permission"])
    elif mutation is _DecisionInputMutation.CROSS_TENANT:
        candidate["resource"]["tenant_id"] = "tenant-b"
    elif mutation is _DecisionInputMutation.FABRICATED_TENANT:
        candidate["resource"]["tenant_id"] = "tenant-a"
    else:  # pragma: no cover - closed enum exhaustiveness guard
        raise AssertionError(f"unsupported mutation: {mutation.value}")
    return candidate


class _CanonicalRegoBoundaryOPA:
    def __init__(self, mutation: _DecisionInputMutation) -> None:
        self.mutation: _DecisionInputMutation = mutation
        self.inputs: list[RuntimeActionAuthzInput] = []
        self.evaluated_payloads: list[dict[str, Any]] = []

    async def check(self, authz_input: AuthzInput) -> AuthzResult:
        assert type(authz_input) is RuntimeActionAuthzInput
        self.inputs.append(authz_input)
        payload = _mutate_live_server_input(authz_input.to_opa_input(), self.mutation)
        self.evaluated_payloads.append(payload)
        allowed = bool(
            _opa_eval(
                "data.polisyos.authz.decision.allow",
                input_value=payload,
            )
        )
        reasons = tuple(
            sorted(
                cast(
                    "list[str]",
                    _opa_eval(
                        "data.polisyos.authz.decision.deny_reasons",
                        input_value=payload,
                    ),
                )
            )
        )
        return AuthzResult(
            decision=AuthzDecision.ALLOW if allowed else AuthzDecision.DENY,
            policy="polisyos/authz/decision",
            reasons=reasons,
        )


class _HandlerProbeControlService:
    def __init__(self) -> None:
        self.effects: list[str] = []

    def launch_idempotent_workflow_run(
        self,
        body: WorkflowRunRequest,
        *,
        idempotency_key: str,
        request_id: str,
        principal: object,
        actor_principal_type: str | None,
        authorization_proof: object,
        authorization_request_body: bytes,
        authorization_query_bytes: bytes,
    ) -> tuple[RunLaunchResponse, bool]:
        del principal
        assert idempotency_key == "rego-live-handler-none"
        assert actor_principal_type == "user"
        assert type(authorization_proof) is BoundActionPermissionVerification
        assert json.loads(authorization_request_body)["mode"] == body.mode
        assert authorization_query_bytes == b""
        self.effects.append(request_id)
        result = RunLaunchResponse(
            meta=ApiMeta(request_id=request_id),
            status="accepted",
            run_id="R_rego_live_parity",
            job_id="job-rego-live-parity",
            effective_execution_profile="dev",
            message="Canonical Rego allowed the live handler invocation.",
        )
        return result, False


def _live_route_for_permission(app: object, permission: RuntimePermission) -> RuntimeAPIRoute:
    matches: list[RuntimeAPIRoute] = []
    for candidate in iter_framework_routes(app):
        if "POST" not in candidate.methods or "{" in candidate.path:
            continue
        requirement = get_route_authorization_requirement(candidate)
        if requirement.permission is permission:
            matches.append(candidate)
    assert matches, permission.value
    return min(matches, key=lambda candidate: len(candidate.path))


def test_live_request_and_canonical_rego_agree_before_handler_side_effect(
    runtime_api_env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.runtime.http.routes import control as control_routes

    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    opa = _CanonicalRegoBoundaryOPA(_DecisionInputMutation.NONE)
    bearer = _fixture_bearer("rego-live-handler-parity")
    client, cell, provider = _build_secure_client(
        runtime_api_env,
        opa_client=opa,
        claims_by_token={},
    )
    provider.put_claim(
        bearer,
        _claims(
            tenant_id=runtime_api_env["tenant_a"],
            cell_id=cell.cell_id,
            jti="jwt-rego-live-handler-parity",
            roles=frozenset({PolicyOSRole.ADMIN}),
        ),
    )
    viewer_bearer = _fixture_bearer("rego-live-handler-viewer")
    provider.put_claim(
        viewer_bearer,
        _claims(
            tenant_id=runtime_api_env["tenant_a"],
            cell_id=cell.cell_id,
            jti="jwt-rego-live-handler-viewer",
            roles=frozenset({PolicyOSRole.VIEWER}),
        ),
    )
    route = _live_route_for_permission(client.app, RuntimePermission.RUNS_LAUNCH)
    probe_service = _HandlerProbeControlService()

    def _probe_control_service(_request: object) -> _HandlerProbeControlService:
        return probe_service

    monkeypatch.setattr(control_routes, "_get_control_service", _probe_control_service)
    cases = (
        (_DecisionInputMutation.NONE, 200, True),
        (_DecisionInputMutation.UNKNOWN_ACTION, 403, False),
        (_DecisionInputMutation.UNKNOWN_RESOURCE, 403, False),
        (_DecisionInputMutation.UNKNOWN_AUTHORITY, 403, False),
        (_DecisionInputMutation.UNKNOWN_SOURCE, 403, False),
        (_DecisionInputMutation.UNKNOWN_GRANT, 403, False),
        (_DecisionInputMutation.MISSING_GRANT, 403, False),
        (_DecisionInputMutation.CROSS_TENANT, 403, False),
    )
    body = {
        "mode": "workflow",
        "data_source": {"data_snapshot_ref": runtime_api_env["root_artifact_id"]},
        "checkpoint_policy": "strict",
        "params": {"seed": 42},
    }

    with client:
        viewer = client.post(
            route.path,
            headers={
                "Authorization": f"Bearer {viewer_bearer}",
                "X-Tenant-ID": runtime_api_env["tenant_a"],
                "Idempotency-Key": "rego-live-handler-viewer",
            },
            json=body,
        )
        assert viewer.status_code == 403, viewer.text
        assert viewer.json()["code"] == "action_permission_denied"
        assert not opa.inputs
        assert not probe_service.effects

        for mutation, expected_status, reaches_handler in cases:
            opa.mutation = mutation
            effects_before = len(probe_service.effects)
            response = client.post(
                route.path,
                headers={
                    "Authorization": f"Bearer {bearer}",
                    "X-Tenant-ID": runtime_api_env["tenant_a"],
                    "Idempotency-Key": f"rego-live-handler-{mutation.value}",
                },
                json=body,
            )

            assert response.status_code == expected_status, (mutation, response.text)
            assert (len(probe_service.effects) == effects_before + 1) is reaches_handler
            if not reaches_handler:
                assert response.json()["code"] == "authorization_denied"

    assert len(opa.inputs) == len(cases)
    assert len(probe_service.effects) == 1
    assert all(type(authz_input) is RuntimeActionAuthzInput for authz_input in opa.inputs)
    assert all(payload["request"]["path"] == route.path for payload in opa.evaluated_payloads)
    assert all(
        authz_input.to_opa_input()["action"] == {"permission": "runs.launch"}
        for authz_input in opa.inputs
    )


def test_composer_bootstrap_and_framing_use_scoped_rego_permissions(tmp_path: Path) -> None:
    from polisyos.runtime.http.openapi_contract import _nl_problem_framing_documentation_payload
    from tests._helpers.candidate_cycle_source_profile import (
        build_candidate_cycle_catalog_serving_source,
    )

    tenant = "018f47a0-0000-7000-8000-000000000001"
    other_tenant = "018f47a0-0000-7000-8000-000000000002"
    catalog_selection, _ = build_candidate_cycle_catalog_serving_source(tmp_path)
    opa = _CanonicalRegoBoundaryOPA(_DecisionInputMutation.NONE)
    client, cell, provider = _build_secure_client(
        {"cas_root": tmp_path / "cas", "tenant_a": tenant, "tenant_b": other_tenant},
        opa_client=opa,
        claims_by_token={},
        raise_server_exceptions=False,
        repo_root=tmp_path,
        catalog_source_selection=catalog_selection,
    )
    analyst = _claims(tenant_id=tenant, cell_id=cell.cell_id, jti="composer-analyst")
    viewer = analyst.model_copy(update={"roles": frozenset({PolicyOSRole.VIEWER}), "sub": "reader"})
    wrong_cell = analyst.model_copy(update={"cell_id": "018f47a0-0000-7000-8000-000000000099"})
    foreign = _claims(tenant_id=other_tenant, cell_id=cell.cell_id, jti="composer-foreign")
    contexts = (
        ("composer-analyst", analyst),
        ("composer-viewer", viewer),
        ("composer-wrong-cell", wrong_cell),
        ("composer-foreign", foreign),
    )
    headers = {}
    for token, claims in contexts:
        provider.put_claim(token, claims)
        headers[token] = {"Authorization": f"Bearer {token}", "X-Tenant-ID": claims.tenant_id}

    author = headers["composer-analyst"]
    reader = headers["composer-viewer"]
    framing_path = "/api/v1/control/runs/nl/framing"
    submission = _nl_problem_framing_documentation_payload()["revision"]["submission"]
    with client:
        for path in ("/api/v1/control/capabilities", "/api/v1/control/llm/profiles"):
            allowed = client.get(path, headers=author)
            assert allowed.status_code == 200, allowed.text
            assert client.get(path).status_code == 401
            assert client.get(path, headers=reader).status_code == 403
        assert client.post(framing_path, json=submission).status_code == 401
        assert client.post(framing_path, headers=reader, json=submission).status_code == 403

        created = client.post(framing_path, headers=author, json=submission)
        assert created.status_code == 200, created.text
        original = created.json()
        ref = original["revision_ref"]
        revision_path = f"{framing_path}/{ref['artifact_id']}"
        selected = {"manifest_profile_sha256": ref["manifest_profile_sha256"]}
        assert client.get(revision_path, headers=reader, params=selected).json() == original
        assert client.get(revision_path, params=selected).status_code == 401
        assert (
            client.get(
                revision_path, headers=headers["composer-foreign"], params=selected
            ).status_code
            == 404
        )
        mismatched = client.get(
            revision_path, headers=headers["composer-wrong-cell"], params=selected
        )
        assert mismatched.status_code in {401, 403}, mismatched.text
        refused = client.get(
            revision_path, headers=reader, params={"manifest_profile_sha256": "sha256:" + "0" * 64}
        )
        assert refused.status_code == 404, refused.text
        assert refused.json()["code"] == "nl_framing_unavailable"

        revised = deepcopy(submission)
        revised["previous_revision_ref"] = ref
        revised["frames"][0]["target_population"][0]["eligibility"] += " Adults only."
        followup = client.post(framing_path, headers=author, json=revised)
        assert followup.status_code == 200, followup.text
        assert followup.json()["revision"]["change"] == "changed_scope"
        assert followup.json()["revision"]["revision_number"] == 2
        assert client.get(revision_path, headers=reader, params=selected).json() == original

    assert {item.action_resource_class for item in opa.inputs} == {
        "runtime.control.capabilities",
        "runtime.control.llm_profiles",
        "runtime.run_collection.nl_framing",
        "runtime.run_collection.nl_framing.read",
    }


def test_live_positions_reader_reopens_the_owned_framing_under_canonical_rego(
    tmp_path: Path, runtime_api_env
) -> None:
    from polisyos.runtime.http.dependencies import get_human_decision_service
    from tests.unit.runtime.http.test_human_decision_positions import _framing_readback
    from tests.unit.runtime.http.test_human_decision_service import _signed_current_gate_fixture

    run_id = runtime_api_env["core_run_id"]
    tenant_id = runtime_api_env["tenant_a"]
    fixture = _signed_current_gate_fixture(
        tmp_path / "positions",
        run_id=run_id,
        tenant_id=tenant_id,
        cell_id=runtime_api_env["cell_a"],
        cas_root=runtime_api_env["cas_root"],
    )
    framing = _framing_readback(fixture)
    request = fixture.source_decision.human_decision_request
    assert request is not None
    frame_id = framing.revision.submission.frames[0].frame_id
    params = {
        "case_id": request.case_id,
        "framing_revision_id": str(framing.revision_ref.artifact_id),
        "manifest_profile_sha256": framing.revision_ref.manifest_profile_sha256,
        "framing_frame_id": frame_id,
        "framing_scope_ref": framing.frame_scope_refs[frame_id],
    }
    opa = _CanonicalRegoBoundaryOPA(_DecisionInputMutation.NONE)
    client, cell, provider = _build_secure_client(
        runtime_api_env, opa_client=opa, claims_by_token={}
    )
    client.app.dependency_overrides[get_human_decision_service] = lambda: fixture.service

    def headers(label: str, tenant: str, role: PolicyOSRole) -> dict[str, str]:
        bearer = _fixture_bearer(label)
        claims = _claims(
            tenant_id=tenant, cell_id=cell.cell_id, jti=label, roles=frozenset({role})
        ).model_copy(update={"sub": "human-reviewer-1"})
        provider.put_claim(bearer, claims)
        return {"Authorization": f"Bearer {bearer}", "X-Tenant-ID": tenant}

    owner = headers("positions-owner", tenant_id, PolicyOSRole.ANALYST)
    downgraded = headers("positions-viewer", tenant_id, PolicyOSRole.VIEWER)
    foreign = headers("positions-foreign", runtime_api_env["tenant_b"], PolicyOSRole.ANALYST)
    path = f"/api/v1/runs/{run_id}/human-decision-positions"
    with client:
        response = client.get(path, headers=owner, params=params)
        assert response.status_code == 200, response.text
        readback = response.json()
        assert readback["run_id"] == run_id
        assert readback["framing_scope_ref"] == params["framing_scope_ref"]
        assert readback["artifact_inventory_status"] == "complete"
        assert readback["options"]
        assert readback["operational_authority"] is False

        refused = client.get(path, headers=downgraded, params=params)
        assert refused.status_code == 403, refused.text
        assert refused.json()["code"] == "action_permission_denied"

        refused = client.get(path, headers=foreign, params=params)
        assert refused.status_code == 403, refused.text
        assert refused.json()["code"] == "authorization_binding_run_tenant_mismatch"

        opa.mutation = _DecisionInputMutation.MISSING_GRANT
        refused = client.get(path, headers=owner, params=params)
        assert refused.status_code == 403, refused.text
        assert refused.json()["code"] == "authorization_denied"

    authorized, removal = opa.evaluated_payloads
    assert authorized["request"]["path"] == path
    assert authorized["action"] == {"permission": "runs.review"}
    assert authorized["resource"]["class"] == "runtime.run.human_decision_positions"
    assert authorized["resource"]["binding_authority"] == "ownership_verified"
    assert "runs.review" in authorized["identity"]["permissions"]
    assert "runs.review" not in removal["identity"]["permissions"]


@pytest.mark.parametrize("case", _DECISION_PARITY_CASES, ids=lambda case: case.name)
def test_server_and_rego_decisions_match_for_principal_operation_resource_matrix(
    case: _DecisionParityCase,
    runtime_api_env,
) -> None:
    server_route_allowed, server_input = _project_live_server_action(
        runtime_api_env["app"],
        route_path=case.route_path,
        role=case.role,
        body=case.body,
    )
    input_value = _mutate_live_server_input(server_input, case.mutation)
    server_allowed = server_route_allowed and input_value == server_input

    rego_allowed = _opa_eval(
        "data.polisyos.authz.decision.allow",
        input_value=input_value,
    )
    assert rego_allowed is server_allowed
