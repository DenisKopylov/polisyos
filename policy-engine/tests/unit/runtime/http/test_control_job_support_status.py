"""End-to-end checks for the deployment-scoped support status read."""

from __future__ import annotations

from typing import Any

import pytest

from polisyos.core.artifacts import FileSystemCAS, PutOptions, SchemaInfo
from polisyos.core.run.context import RunContext
from polisyos.core.security.authz import AuthzDecision, AuthzResult
from polisyos.core.security.identity import PolicyOSRole
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.runtime.http.authorization import DeploymentPrincipalGrantResolver
from polisyos.runtime.http.deployment_security import ServicePrincipalGrant
from polisyos.runtime.http.permissions import RuntimePermission
from tests.unit.runtime.http.test_runtime_api_authz import (
    _build_secure_client,
    _claims,
    _fixture_bearer,
)


def _create_support_job(
    *,
    service: Any,
    runtime_api_env: Any,
    tenant_id: str,
    cell_id: str,
    job_id: str,
    run_id: str,
    submitted_by: str,
    include_artifact: bool,
) -> tuple[str, str] | None:
    """Create a job whose durable creation event binds its tenant and cell."""
    from tests.unit.runtime.http.test_control_plane_store import (
        _job_creation_event,
        _job_execution_scope,
    )

    artifact_profile = None
    artifact_id = None
    if include_artifact:
        from tests.unit.runtime.http.test_artifact_surface_safety import _authority_payload
        from tests._helpers.runtime_http import _finalize_fixture_run

        writer = FileSystemCAS(
            runtime_api_env["cas_root"], tenant_id=tenant_id, cell_id=cell_id
        )
        artifact_ref = writer.put_json(
            {**_authority_payload(), "support_status_fixture": job_id},
            PutOptions(
                kind="surface.l02_support_status_fixture",
                media_type="application/json",
                schema=SchemaInfo(name="surface.l02_support_status_fixture", version="1.0"),
            ),
            return_selected_profile=True,
        )
        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
            run = RunContext.start(
                store=writer,
                registry_bundle=runtime_api_env["registry_bundle_ref"],
                run_id=run_id,
                tenant_id=tenant_id,
                cell_id=cell_id,
            )
            run.add_output(artifact_ref)
            _finalize_fixture_run(
                run,
                tenant_id=tenant_id,
                cell_id=cell_id,
                status="completed",
            )
        artifact_profile = artifact_ref.manifest_profile_sha256
        artifact_id = str(artifact_ref.artifact_id)

    scope = _job_execution_scope() | {
        "tenant_id": tenant_id,
        "cell_id": cell_id,
        "actor_subject": submitted_by,
        "actor_roles": [],
    }
    values = {
        "job_id": job_id,
        "run_id": run_id,
        "pipeline_id": None,
        "requested_execution_profile": None,
        "effective_execution_profile": "dev",
        "policy_flags": {"candidate": True},
        "capability_manifest_ref": None,
        "payload_ref": None,
        "submitted_by": submitted_by,
    }
    creation_event = _job_creation_event(execution_scope=scope) | values | {
        "job_kind": "workflow_run",
    }
    job = service._control_store.create_job(
        kind="workflow_run",
        creation_event_payload=creation_event,
        **values,
    )
    assert job.state == "pending"
    if artifact_id is None or artifact_profile is None:
        return None
    return artifact_id, artifact_profile


def test_support_principal_reads_only_minimal_status_in_its_tenant(
    runtime_api_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.unit.runtime.http.test_runtime_rego_authorization_parity import _opa_eval

    class _PolicyOPA:
        def __init__(self) -> None:
            self.inputs = []

        async def check(self, authz_input):
            self.inputs.append(authz_input)
            allowed = _opa_eval(
                "data.polisyos.authz.decision.allow",
                input_value=authz_input.to_opa_input(),
            )
            return AuthzResult(
                decision=AuthzDecision.ALLOW if allowed else AuthzDecision.DENY,
                policy="polisyos/authz/decision",
                reasons=() if allowed else ("LOCAL_REGO_DENY",),
            )

    tenant_a = runtime_api_env["tenant_a"]
    tenant_b = runtime_api_env["tenant_b"]
    token_a = _fixture_bearer("support-status-tenant-a")
    token_b = _fixture_bearer("support-status-tenant-b")
    token_admin = _fixture_bearer("support-status-ordinary-admin")
    opa = _PolicyOPA()
    client, cell, provider = _build_secure_client(
        runtime_api_env,
        opa_client=opa,
        claims_by_token={},
        raise_server_exceptions=False,
    )
    claims_a = _claims(
        tenant_id=tenant_a,
        cell_id=cell.cell_id,
        jti="support-status-a",
        roles=frozenset(),
    )
    claims_b = _claims(
        tenant_id=tenant_b,
        cell_id=cell.cell_id,
        jti="support-status-b",
        roles=frozenset(),
    )
    claims_admin = _claims(
        tenant_id=tenant_a,
        cell_id=cell.cell_id,
        jti="support-status-admin",
        roles=frozenset({PolicyOSRole.ADMIN}),
    ).model_copy(update={"sub": "ordinary-admin-subject"})
    assert claims_a.iss == claims_b.iss
    assert claims_a.aud == claims_b.aud
    assert claims_a.sub == claims_b.sub
    assert claims_a.tenant_id != claims_b.tenant_id
    provider.put_claim(token_a, claims_a)
    provider.put_claim(token_b, claims_b)
    provider.put_claim(token_admin, claims_admin)

    job_a = "job_support_status_tenant_a"
    job_b = "job_support_status_tenant_b"
    job_other_cell = "job_support_status_other_cell"
    run_a = "R_support_status_tenant_a"
    run_b = "R_support_status_tenant_b"
    headers_a = {
        "Authorization": f"Bearer {token_a}",
        "X-Tenant-ID": tenant_a,
    }
    headers_b = {
        "Authorization": f"Bearer {token_b}",
        "X-Tenant-ID": tenant_b,
    }
    headers_admin = {
        "Authorization": f"Bearer {token_admin}",
        "X-Tenant-ID": tenant_a,
    }

    with client:
        service = client.app.state.runtime_container.control_service
        worker = service._worker
        assert worker is None or worker.stop()
        for reader_name in (
            "_current_candidate_continuation",
            "_current_candidate_normative_applicability_job_record",
            "_current_normative_job_record",
            "_current_workflow_stress_job_record",
            "_current_producer_cost_job_record",
        ):
            monkeypatch.setattr(
                service,
                reader_name,
                lambda *_args, **_kwargs: pytest.fail(
                    "minimal support status loaded a full status reader"
                ),
            )
        artifact_ref = _create_support_job(
            service=service,
            runtime_api_env=runtime_api_env,
            tenant_id=tenant_a,
            cell_id=cell.cell_id,
            job_id=job_a,
            run_id=run_a,
            submitted_by=claims_a.sub,
            include_artifact=True,
        )
        assert artifact_ref is not None
        artifact_id, artifact_profile = artifact_ref
        _create_support_job(
            service=service,
            runtime_api_env=runtime_api_env,
            tenant_id=tenant_b,
            cell_id=cell.cell_id,
            job_id=job_b,
            run_id=run_b,
            submitted_by=claims_b.sub,
            include_artifact=False,
        )
        _create_support_job(
            service=service,
            runtime_api_env=runtime_api_env,
            tenant_id=tenant_a,
            cell_id="cell-ungranted",
            job_id=job_other_cell,
            run_id="R_support_status_other_cell",
            submitted_by=claims_a.sub,
            include_artifact=False,
        )
        support_grant = ServicePrincipalGrant(
            issuer=claims_a.iss,
            audience=claims_a.aud,
            subject=claims_a.sub,
            tenant_id=claims_a.tenant_id,
            cell_id=cell.cell_id,
            permissions=frozenset({RuntimePermission.CONTROL_SUPPORT_STATUS_VIEW}),
        )
        client.app.state.runtime_deployment_principal_grants = DeploymentPrincipalGrantResolver(
            ((support_grant.identity_key, support_grant.permissions),)
        )

        support_status = client.get(
            f"/api/v1/control/jobs/{job_a}/support-status",
            headers=headers_a,
        )
        assert support_status.status_code == 200, support_status.text
        assert set(support_status.json()) == {
            "meta",
            "job_id",
            "state",
            "attempt",
            "submitted_at",
            "started_at",
            "finished_at",
        }
        assert support_status.json()["job_id"] == job_a
        assert support_status.json()["state"] == "pending"
        assert support_status.json()["attempt"] == 0
        assert support_status.json()["finished_at"] is None

        full_status = client.get(f"/api/v1/control/jobs/{job_a}", headers=headers_a)
        run_read = client.get(f"/api/v1/runs/{run_a}", headers=headers_a)
        artifact_read = client.get(
            f"/api/v1/artifacts/{artifact_id}/content",
            headers=headers_a,
            params={"manifest_profile_sha256": artifact_profile},
        )
        artifact_download = client.get(
            f"/api/v1/artifacts/{artifact_id}/download",
            headers=headers_a,
            params={"manifest_profile_sha256": artifact_profile},
        )
        cross_tenant_status = client.get(
            f"/api/v1/control/jobs/{job_a}/support-status",
            headers=headers_b,
        )
        cross_job_status = client.get(
            f"/api/v1/control/jobs/{job_b}/support-status",
            headers=headers_a,
        )
        cross_cell_status = client.get(
            f"/api/v1/control/jobs/{job_other_cell}/support-status",
            headers=headers_a,
        )
        ordinary_admin_status = client.get(
            f"/api/v1/control/jobs/{job_a}/support-status",
            headers=headers_admin,
        )

    assert full_status.status_code == 403, full_status.text
    assert run_read.status_code == 403, run_read.text
    assert artifact_read.status_code == 403, artifact_read.text
    assert artifact_download.status_code == 403, artifact_download.text
    assert cross_tenant_status.status_code == 403, cross_tenant_status.text
    assert cross_job_status.status_code == 404, cross_job_status.text
    assert cross_cell_status.status_code == 404, cross_cell_status.text
    assert ordinary_admin_status.status_code == 403, ordinary_admin_status.text
    first_input = opa.inputs[0].to_opa_input()
    assert first_input["identity"]["authorization_source"] == "deployment_service_principal"
    assert first_input["identity"]["permissions"] == ["control.support_status.view"]

    def fail_if_job_lookup_occurs(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("invalid support reader scope reached the control store")

    monkeypatch.setattr(service._control_store, "get_job", fail_if_job_lookup_occurs)
    with pytest.raises(KeyError):
        service.get_support_job_status(job_a, reader_scope=None)  # type: ignore[arg-type]
    with pytest.raises(KeyError):
        service.get_support_job_status(job_a, reader_scope=object())  # type: ignore[arg-type]
