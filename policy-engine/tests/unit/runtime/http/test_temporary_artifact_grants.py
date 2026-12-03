"""Exercise exact temporary grants through the protected runtime and actual ASGI egress."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Event
from types import SimpleNamespace
from typing import TYPE_CHECKING

import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from httpx import Response

from polisyos.core.artifacts import FileSystemCAS, PutOptions, SchemaInfo
from polisyos.core.artifacts.manifest import ProducerInfo
from polisyos.core.run.context import RunContext
from polisyos.core.security.authz import AuthzDecision, AuthzResult
from polisyos.core.security.cell import CellSpec, CellTier, TenantSpec
from polisyos.core.security.identity import SPIFFEIdentityProvider
from polisyos.core.security.registry import CellRegistry
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.runtime.http import temporary_artifact_egress
from polisyos.runtime.http.app import create_runtime_api_app
from polisyos.runtime.http.authorization import DeploymentPrincipalGrantResolver
from polisyos.runtime.http.deployment_security import ServicePrincipalGrant
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.services.temporary_artifact_grants import (
    ArtifactGrantRecipient,
    LocalArtifactGrantStore,
    TemporaryArtifactGrant,
)
from polisyos.runtime.http.temporary_artifact_egress import TemporaryArtifactRead
from tests._helpers.runtime_http import _finalize_fixture_run
from tests.unit.runtime.http.test_artifact_surface_safety import _authority_payload
from tests.unit.runtime.http.test_runtime_rego_authorization_parity import _opa_eval

if TYPE_CHECKING:
    from pathlib import Path

    import pytest
    from starlette.types import Message, Receive, Scope, Send

    from polisyos.core.security.authz import AuthzInput


class _LocalPolicy:
    async def check(self, authz_input: AuthzInput) -> AuthzResult:
        allowed = _opa_eval(
            "data.polisyos.authz.decision.allow",
            input_value=authz_input.to_opa_input(),
        )
        return AuthzResult(
            decision=AuthzDecision.ALLOW if allowed else AuthzDecision.DENY,
            policy="polisyos/authz/decision",
            reasons=() if allowed else ("LOCAL_REGO_DENY",),
        )


def test_exact_grant_and_revocation_fence_on_both_artifact_reads(
    runtime_api_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    journal = LocalArtifactGrantStore(tmp_path / "artifact-grants.sqlite")
    journal.initialize()
    monkeypatch.setenv("POLISYOS_LOCAL_ARTIFACT_GRANTS_DB", str(journal.path))
    monkeypatch.setenv("POLISYOS_ENABLE_DEV_FIXTURE_IDENTITY", "0")
    issuer = "https://local-identity.test/issuer"
    audience = "polisyos-web"
    key_id = "local-artifact-verifier"
    key = Ed25519PrivateKey.generate()
    provider = SPIFFEIdentityProvider(
        keycloak_issuer_url=issuer,
        keycloak_jwks_uri=f"{issuer}/jwks",
        expected_audience=audience,
        allowed_jwt_kids=frozenset({key_id}),
    )
    # Supply the local IdP's public key without I/O; stock JWT verification consumes it.
    local_keys = SimpleNamespace(
        get_signing_key_from_jwt=lambda _: SimpleNamespace(key=key.public_key())
    )
    monkeypatch.setattr(provider, "_get_jwks_client", lambda _: local_keys)

    tenant_a = runtime_api_env["tenant_a"]
    tenant_b = runtime_api_env["tenant_b"]
    cell = CellSpec(tier=CellTier.SHARED, region="us-gov-west-1", max_tenants=50)
    registry = CellRegistry()
    registry.register_cell(cell)
    for tenant in (tenant_a, tenant_b):
        registry.register_tenant(
            TenantSpec(tenant_id=tenant, name=f"tenant-{tenant[:8]}", region=cell.region),
            cell.cell_id,
        )
    config = runtime_api_env["app"].state.runtime_container.config
    app = create_runtime_api_app(
        cas_root=runtime_api_env["cas_root"],
        core_runs_root=runtime_api_env["cas_root"] / "runs",
        enable_security_middlewares=True,
        identity_provider=provider,
        cell_registry=registry,
        opa_client=_LocalPolicy(),
        repo_root=config.repo_root,
        catalog_source_selection=config.catalog_source_selection,
    )
    subjects = (
        (tenant_a, "artifact-recipient"),
        (tenant_a, "other-recipient"),
        (tenant_b, "artifact-recipient"),
    )
    now = datetime.now(UTC)
    tokens = [
        jwt.encode(
            {
                "iss": issuer,
                "aud": audience,
                "sub": subject,
                "tenant_id": tenant,
                "cell_id": cell.cell_id,
                "jti": f"temp-artifact-{i}",
                "iat": now - timedelta(seconds=1),
                "exp": now + timedelta(hours=1),
            },
            key,
            algorithm="EdDSA",
            headers={"kid": key_id},
        )
        for i, (tenant, subject) in enumerate(subjects)
    ]
    role_grants = [
        ServicePrincipalGrant(
            issuer=issuer,
            audience=audience,
            subject=subject,
            tenant_id=tenant,
            cell_id=cell.cell_id,
            permissions=frozenset({RuntimePermission.ARTIFACTS_TEMPORARY_READ}),
        )
        for tenant, subject in subjects
    ]
    app.state.runtime_deployment_principal_grants = DeploymentPrincipalGrantResolver(
        (grant.identity_key, grant.permissions) for grant in role_grants
    )
    recipient = ArtifactGrantRecipient(
        issuer=issuer,
        audience=audience,
        subject=subjects[0][1],
        tenant_id=tenant_a,
        cell_id=cell.cell_id,
    )

    writer = FileSystemCAS(runtime_api_env["cas_root"], tenant_id=tenant_a, cell_id=cell.cell_id)
    marker = "synthetic-evidence-visible-under-exact-temporary-grant"
    payload = {**_authority_payload(), "fixture": marker}
    kind = "surface.local_temporary_grant_fixture"
    views = [
        writer.put_json(
            payload,
            PutOptions(
                kind=kind,
                media_type="application/json",
                schema=SchemaInfo(name=kind, version="1.0"),
                producer=ProducerInfo(component=component, version="1.0"),
            ),
            return_selected_profile=True,
        )
        for component in ("approved-view", "alien-view")
    ]
    ref, alternate = views
    assert ref.artifact_id == alternate.artifact_id
    assert ref.manifest_profile_sha256 != alternate.manifest_profile_sha256
    expected_bytes = writer.get_bytes(ref)
    with tenant_scope(None, tenant_id=tenant_a, cell_id=cell.cell_id):
        run = RunContext.start(
            store=writer,
            registry_bundle=runtime_api_env["registry_bundle_ref"],
            run_id="R_temporary_artifact_grant",
            tenant_id=tenant_a,
            cell_id=cell.cell_id,
        )
        for view in views:
            run.add_output(view)
        _finalize_fixture_run(run, tenant_id=tenant_a, cell_id=cell.cell_id, status="completed")

    def issue(
        grant_id: str, *, purpose: str = "review", expires_at: datetime = now + timedelta(minutes=5)
    ) -> None:
        journal.issue(
            TemporaryArtifactGrant(
                grant_id=grant_id,
                recipient=recipient,
                artifact_ref=ref,
                purpose=purpose,
                issued_at=now - timedelta(minutes=5),
                expires_at=expires_at,
                issued_by="local-appointment-operator",
                appointment_ref=f"local-appointment:{grant_id}",
            )
        )

    def read(
        surface: str,
        grant_id: str | None,
        *,
        actor: int = 0,
        purpose: str = "review",
        profile: str | None = ref.manifest_profile_sha256,
    ) -> Response:
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {tokens[actor]}",
            "X-Tenant-ID": subjects[actor][0],
        }
        if grant_id is not None:
            headers["X-PolicyOS-Artifact-Grant"] = grant_id
            headers["X-PolicyOS-Artifact-Purpose"] = purpose
        return client.get(
            f"/api/v1/artifacts/{ref.artifact_id}/{surface}",
            params={"manifest_profile_sha256": profile} if profile is not None else {},
            headers=headers,
        )

    issue("active")
    issue("independent-purpose", purpose="publish")
    issue("expired", expires_at=now - timedelta(minutes=1))
    issue("revoked")
    journal.revoke("revoked", revoked_by="local-appointment-operator")
    expire_after_headers = Event()
    headers_sent = Event()

    class _EgressClock(datetime):
        @classmethod
        def now(cls, tz=None) -> datetime:
            actual = datetime.now(tz)
            return actual + timedelta(minutes=10) if headers_sent.is_set() else actual

    async def observe_egress(scope: Scope, receive: Receive, send: Send) -> None:
        async def observe_send(message: Message) -> None:
            await send(message)
            if message["type"] == "http.response.start" and expire_after_headers.is_set():
                headers_sent.set()

        await app(scope, receive, observe_send)

    with TestClient(observe_egress) as client:
        manifest = client.get(
            f"/api/v1/artifacts/{ref.artifact_id}",
            headers={"Authorization": f"Bearer {tokens[0]}", "X-Tenant-ID": tenant_a},
        )
        assert manifest.status_code == 403
        for surface in ("content", "download"):
            response = read(surface, "active")
            assert response.status_code == 200, response.text
            assert response.content == expected_bytes
            assert response.headers["Cache-Control"] == "no-store"
            assert "etag" not in response.headers

            for refusal in (
                read(surface, None),
                read(surface, "active", actor=1),
                read(surface, "active", actor=2),
                read(surface, "active", purpose="publish"),
                read(surface, "active", profile=alternate.manifest_profile_sha256),
                read(surface, "active", profile=None),
                read(surface, "expired"),
                read(surface, "revoked"),
            ):
                assert refusal.status_code == 403, refusal.text
                assert marker not in refusal.text
            independent = read(surface, "independent-purpose", purpose="publish")
            assert independent.status_code == 200, independent.text
            assert independent.content == expected_bytes

        prepared = Event()
        continue_to_egress = Event()
        prepared_grants: list[str] = []
        original_mark_delivery = TemporaryArtifactRead.mark_delivery

        def pause_prepared(delivery: TemporaryArtifactRead, body: bytes) -> None:
            original_mark_delivery(delivery, body)
            prepared_grants.append(delivery.grant.grant_id)
            prepared.set()
            assert continue_to_egress.wait(20)

        monkeypatch.setattr(TemporaryArtifactRead, "mark_delivery", pause_prepared)
        with ThreadPoolExecutor(max_workers=1) as pool:
            for surface in ("content", "download"):
                grant_id = f"prepared-{surface}"
                issue(grant_id)
                prepared.clear()
                continue_to_egress.clear()
                received = pool.submit(read, surface, grant_id)
                try:
                    assert prepared.wait(20), "the route did not prepare its exact response"
                    assert not received.done()
                    # An independent operator opens the same durable journal and commits
                    # revocation while the successful response is still unobservable.
                    LocalArtifactGrantStore(journal.path).revoke(
                        grant_id, revoked_by="local-appointment-operator"
                    )
                finally:
                    continue_to_egress.set()
                denied = received.result(timeout=20)
                assert denied.status_code == 403, denied.content
                assert denied.json()["code"] == "temporary_artifact_grant_denied"
                assert marker.encode() not in denied.content
        assert prepared_grants == ["prepared-content", "prepared-download"]
        monkeypatch.setattr(TemporaryArtifactRead, "mark_delivery", original_mark_delivery)
        monkeypatch.setattr(temporary_artifact_egress, "datetime", _EgressClock)
        expire_after_headers.set()
        expired_during_send = read("download", "active")
        assert headers_sent.is_set()
        assert expired_during_send.status_code == 200
        assert expired_during_send.content == b""

    assert journal.require_current("active").artifact_ref == ref
    audit = app.state.runtime_access_audit.scan_read_only()
    deliveries = [
        metadata
        for entry in audit.entries
        if isinstance(metadata := entry.get("metadata"), dict)
        and metadata.get("representation") == "temporary_artifact_bytes"
    ]
    assert [row["temporary_grant_id"] for row in deliveries] == [
        "active",
        "independent-purpose",
        "active",
        "independent-purpose",
    ]
    assert all(
        row["appointment_ref"] == f"local-appointment:{row['temporary_grant_id']}"
        and row["issued_by"] == "local-appointment-operator"
        and row["manifest_profile_sha256"] == ref.manifest_profile_sha256
        for row in deliveries
    )
