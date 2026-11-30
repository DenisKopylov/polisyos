"""Focused behavioral tests for runtime deployment security."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from aiohttp import web

from polisyos.core.security.authz import AuthzDecision, AuthzInput, OPAClient


def test_deployment_security_config_is_strict_and_typed(tmp_path: Path) -> None:
    from tests.unit.runtime.http.test_runtime_deployment_security import (
        _config_mapping,
        _deployment_security_module,
    )

    security = _deployment_security_module()
    config = security.DeploymentSecurityConfig.from_mapping(_config_mapping(tmp_path))

    assert len(config.service_principals) == 1
    grant = config.service_principals[0]
    assert type(grant) is security.ServicePrincipalGrant
    assert {permission.value for permission in grant.permissions} == {
        "runs.launch",
        "runs.view",
    }
    assert type(config.identity_verifier.provenance) is security.VerifierProvenance
    assert type(config.step_up_verifier.provenance) is security.VerifierProvenance
    runtime = security.build_deployment_security(config)
    assert type(runtime.identity_provider) is security.DeploymentIdentityProvider
    assert runtime.identity_provider.deployment_provenance.reference == (
        "POLISYOS_RUNTIME_IDENTITY_VERIFIER"
    )
    assert runtime.step_up_verifier.deployment_provenance.reference == (
        "POLISYOS_RUNTIME_STEP_UP_VERIFIER"
    )

    malformed = _config_mapping(tmp_path)
    malformed["unexpected"] = True
    with pytest.raises((TypeError, ValueError)):
        security.DeploymentSecurityConfig.from_mapping(malformed)


@pytest.mark.asyncio
@pytest.mark.parametrize("client_kind", ["default", "deployment"])
@pytest.mark.parametrize(
    ("response_payload", "decision", "reasons"),
    [
        pytest.param({"result": {"allow": True}}, AuthzDecision.ALLOW, (), id="true"),
        pytest.param(
            {"result": {"allow": False, "deny_reasons": ["POLICY_DENIED"]}},
            AuthzDecision.DENY,
            ("POLICY_DENIED",),
            id="false",
        ),
        pytest.param({"result": {"allow": "false"}}, AuthzDecision.DENY, (), id="false-string"),
        pytest.param({"result": {"allow": "deny"}}, AuthzDecision.DENY, (), id="deny-string"),
        pytest.param({"result": {"allow": [False]}}, AuthzDecision.DENY, (), id="array"),
        pytest.param({"result": {"allow": 1}}, AuthzDecision.DENY, (), id="number"),
        pytest.param({"result": {"allow": None}}, AuthzDecision.DENY, (), id="null"),
        pytest.param({"result": {}}, AuthzDecision.DENY, (), id="missing-decision"),
        pytest.param({}, AuthzDecision.DENY, ("OPA_UNREACHABLE",), id="missing-result"),
        pytest.param(None, AuthzDecision.DENY, ("OPA_UNREACHABLE",), id="timeout"),
    ],
)
async def test_opa_transport_requires_json_boolean_true(
    client_kind: str,
    response_payload: dict[str, object] | None,
    decision: AuthzDecision,
    reasons: tuple[str, ...],
) -> None:
    """Reconcile the decision from both clients with an actual loopback response."""
    received: list[dict[str, object]] = []
    finish = asyncio.Event()

    async def reply(request: web.Request) -> web.Response:
        received.append(await request.json())
        if response_payload is None:
            await finish.wait()
            return web.json_response({"result": {"allow": False}})
        return web.json_response(response_payload)

    app = web.Application()
    app.router.add_post("/v1/data/polisyos/authz/decision", reply)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        _, port = runner.addresses[0]
        url = f"http://127.0.0.1:{port}"
        if client_kind == "deployment":
            from polisyos.runtime.http.deployment_security import (
                DeploymentOPAClient,
                OPADeploymentConfig,
            )

            client = DeploymentOPAClient(OPADeploymentConfig(url=url, timeout_seconds=0.5))
        else:
            client = OPAClient(opa_url=url, timeout_seconds=0.5)
        authz = AuthzInput(
            request_method="GET",
            request_path="/test/decision",
            request_headers={},
            identity_tenant_id="test-tenant",
            identity_cell_id="test-cell",
            identity_principal_type="service",
            identity_roles=frozenset(),
            identity_mfa_verified=False,
        )
        try:
            result = await client.check(authz)
        finally:
            await client.close()
        assert received == [{"input": authz.to_opa_input()}]
        assert result.decision == decision
        assert result.is_allowed is (decision is AuthzDecision.ALLOW)
        assert result.reasons == reasons
    finally:
        finish.set()
        await runner.cleanup()
