"""Read a real queued job through its authorized Runtime audience."""

from __future__ import annotations

from hashlib import sha256
from typing import TYPE_CHECKING

import pytest

from polisyos.core.security.authz import AuthzDecision, AuthzResult
from polisyos.runtime.http.authorization import DeploymentPrincipalGrantResolver
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.security import PolicyOSRole
from tests._helpers.candidate_cycle_source_profile import (
    build_candidate_cycle_catalog_serving_source,
)
from tests.unit.runtime.http.test_runtime_api_authz import _build_secure_client, _claims
from tests.unit.runtime.http.test_runtime_rego_authorization_parity import _opa_eval

if TYPE_CHECKING:
    from pathlib import Path

    from polisyos.core.security.authz import AuthzInput


class _CanonicalPolicy:
    """Evaluate the actual Runtime projection through the repository's Rego policy."""

    async def check(self, authz_input: AuthzInput) -> AuthzResult:
        payload = authz_input.to_opa_input()
        allowed = _opa_eval("data.polisyos.authz.decision.allow", input_value=payload)
        assert isinstance(allowed, bool)
        return AuthzResult(
            decision=AuthzDecision.ALLOW if allowed else AuthzDecision.DENY,
            policy="polisyos/authz/decision",
        )


def _headers(bearer: str, tenant: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {bearer}", "X-Tenant-ID": tenant}


@pytest.mark.integration
def test_control_job_status_uses_exact_verified_author_and_audience(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise a launcher, sibling readers, and a genuine deployment grant."""
    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    monkeypatch.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("POLISYOS_CONTROL_SQLITE_PATH", str(tmp_path / "jobs.sqlite3"))
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    monkeypatch.setenv("POLISYOS_CACHE_HOME", str(tmp_path / "cache"))
    catalog, _ = build_candidate_cycle_catalog_serving_source(tmp_path)
    tenant = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    other_tenant = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    app_inputs = {"cas_root": tmp_path / "cas", "tenant_a": tenant, "tenant_b": other_tenant}
    client, cell, identities = _build_secure_client(
        app_inputs,
        opa_client=_CanonicalPolicy(),
        claims_by_token={},
        catalog_source_selection=catalog,
        repo_root=tmp_path,
    )
    author = _claims(tenant_id=tenant, cell_id=cell.cell_id, jti="original-job-author")
    identities.put_claim("author", author)
    identities.put_claim("fresh-author", author.model_copy(update={"jti": "fresh-job-reader"}))
    identities.put_claim(
        "same-subject-foreign-issuer",
        author.model_copy(update={"iss": "https://secondary-idp.example", "jti": "foreign-issuer"}),
    )
    identities.put_claim("sibling", author.model_copy(update={"sub": "other-analyst"}))
    identities.put_claim(
        "same-subject-viewer",
        author.model_copy(update={"roles": frozenset({PolicyOSRole.VIEWER})}),
    )
    identities.put_claim(
        "tenant-admin",
        author.model_copy(update={"sub": "admin", "roles": frozenset({PolicyOSRole.ADMIN})}),
    )
    identities.put_claim(
        "other-tenant-analyst",
        _claims(tenant_id=other_tenant, cell_id=cell.cell_id, jti="other-tenant-analyst"),
    )
    service = author.model_copy(update={"sub": "deployment-status-operator", "roles": frozenset()})
    identities.put_claim("deployment-service", service)
    support_service = service.model_copy(update={"sub": "deployment-support-operator"})
    identities.put_claim("support-service", support_service)
    client.app.state.runtime_deployment_principal_grants = DeploymentPrincipalGrantResolver(
        (
            (
                (service.iss, service.aud, service.sub, tenant, cell.cell_id),
                (RuntimePermission.RUNS_VIEW,),
            ),
            (
                (
                    support_service.iss,
                    support_service.aud,
                    support_service.sub,
                    tenant,
                    cell.cell_id,
                ),
                (RuntimePermission.CONTROL_SUPPORT_STATUS_VIEW,),
            ),
        )
    )

    with client:
        launch_body = {
            "request": "Compare a local library booking pilot and the status quo.",
            "llm_model": "gpt-5-mini",
            "execution_profile": "dev",
            "max_iterations": 1,
        }
        launch_headers = {
            **_headers("author", tenant),
            "Idempotency-Key": "owned-job-status-test",
        }
        accepted = client.post("/api/v1/control/runs/nl", headers=launch_headers, json=launch_body)
        assert accepted.status_code == 200, accepted.text
        job_id = accepted.json()["job_id"]
        run_id = accepted.json()["run_id"]
        store = client.app.state._control_service._control_store
        accepted_replay = client.post(
            "/api/v1/control/runs/nl", headers=launch_headers, json=launch_body
        )
        assert accepted_replay.status_code == 200, accepted_replay.text
        assert accepted_replay.json()["job_id"] == job_id
        assert accepted_replay.json()["run_id"] == run_id
        assert (
            len(
                store.list_jobs_by_run_and_kind(run_id=run_id, kind="natural_language_run", limit=2)
            )
            == 1
        )
        conflicting_replay = client.post(
            "/api/v1/control/runs/nl",
            headers=launch_headers,
            json={
                **launch_body,
                "request": "Use a different policy question under the same intent key.",
            },
        )
        assert conflicting_replay.status_code == 409, conflicting_replay.text
        assert conflicting_replay.json()["code"] == "control_pre_admission_idempotency_conflict"
        assert (
            len(
                store.list_jobs_by_run_and_kind(run_id=run_id, kind="natural_language_run", limit=2)
            )
            == 1
        )
        issuer_digest = "sha256:" + sha256(author.iss.encode()).hexdigest()
        assert store.get_job_created_event_payload(job_id)["actor_issuer_sha256"] == issuer_digest
        outbox = store.get_job_created_outbox_event(job_id)
        assert outbox is not None and outbox.payload["actor_issuer_sha256"] == issuer_digest
        exact_path = f"/api/v1/control/jobs/{job_id}"
        # The existing operational audience retains its read through the same route.
        for bearer in ("deployment-service", "tenant-admin", "fresh-author"):
            reopen = client.get(exact_path, headers=_headers(bearer, tenant))
            assert reopen.status_code == 200, (bearer, reopen.text)
            assert reopen.json()["job_id"] == job_id
            assert reopen.json()["run_id"] == run_id

        for bearer, actor_tenant in (
            ("sibling", tenant),
            ("same-subject-foreign-issuer", tenant),
            ("same-subject-viewer", tenant),
            ("other-tenant-analyst", other_tenant),
        ):
            denied = client.get(exact_path, headers=_headers(bearer, actor_tenant))
            assert denied.status_code == 404, (bearer, denied.text)
            assert denied.json()["code"] == "not_found"
            assert "progress" not in denied.json()
        for bearer in ("author", "deployment-service"):
            aliased = client.get(f"/api/v1/control/jobs/{run_id}", headers=_headers(bearer, tenant))
            assert aliased.status_code == 404, aliased.text
            assert aliased.json()["code"] == "not_found"
            support = client.get(f"{exact_path}/support-status", headers=_headers(bearer, tenant))
            assert support.status_code == 403, support.text
        support_headers = _headers("support-service", tenant)
        minimal = client.get(f"{exact_path}/support-status", headers=support_headers)
        assert minimal.status_code == 200 and "progress" not in minimal.json(), minimal.text
        blocked = client.get(exact_path, headers=support_headers)
        assert blocked.status_code == 403, blocked.text

    # A genuine identity in another configured cell cannot open the same row.
    other_client, other_cell, other_identities = _build_secure_client(
        app_inputs,
        opa_client=_CanonicalPolicy(),
        claims_by_token={},
        catalog_source_selection=catalog,
        repo_root=tmp_path,
    )
    assert other_cell.cell_id != cell.cell_id
    other_identities.put_claim(
        "foreign-cell-author",
        _claims(tenant_id=tenant, cell_id=other_cell.cell_id, jti="foreign-cell-author"),
    )
    with other_client:
        denied = other_client.get(exact_path, headers=_headers("foreign-cell-author", tenant))
        assert denied.status_code == 404, denied.text
        assert denied.json()["code"] == "not_found"
        assert "progress" not in denied.json()
