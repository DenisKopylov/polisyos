"""Exercise exact temporary grants through the protected runtime and actual ASGI egress."""

from __future__ import annotations

import hashlib
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from shutil import copyfile
from threading import Event
from types import SimpleNamespace
from typing import TYPE_CHECKING

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from httpx import Response
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import Request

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
from polisyos.runtime.http.security import PolicyOSRole
from polisyos.runtime.http.services.organization_authority import (
    MembershipGroupBinding,
    OrganizationAuthorityLedger,
    OrganizationMembershipEvent,
    OrganizationMembershipSource,
    OrganizationPrincipal,
    SignedOrganizationMembership,
)
from polisyos.runtime.http.services.temporary_artifact_grants import (
    ArtifactDeliveryReceipt,
    ArtifactGrantRecipient,
    LocalArtifactGrantStore,
    TemporaryArtifactGrant,
    TemporaryArtifactGrantRefusedError,
)
from polisyos.runtime.http.temporary_artifact_egress import (
    TemporaryArtifactEgressMiddleware,
    TemporaryArtifactRead,
    mark_source_use_delivery,
)
from tests._helpers.runtime_http import _finalize_fixture_run
from tests.unit.runtime.http.test_artifact_surface_safety import _authority_payload
from tests.unit.runtime.http.test_runtime_rego_authorization_parity import _opa_eval

if TYPE_CHECKING:
    from pathlib import Path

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


@pytest.mark.parametrize(
    ("status", "payload", "extra_payload", "admitted"),
    [
        (200, b'{"selected":"exact"}', b"", True),
        (201, b'{"selected":"exact"}', b"", True),
        (204, b"", b"", True),
        (204, b'{"unexpected":"body"}', b"", False),
        (303, b"", b"", False),
        (200, b'{"selected":"exact"}', b"second payload", False),
    ],
)
def test_source_delivery_validates_native_status_and_body_framing(
    status: int,
    payload: bytes,
    extra_payload: bytes,
    *,
    admitted: bool,
) -> None:
    activity: list[str] = []

    async def emit(scope: Scope, receive: Receive, send: Send) -> None:
        del receive

        def admit(_stack):
            activity.append("admitted")
            return lambda: activity.append("current")

        mark_source_use_delivery(Request(scope), admit=admit)
        await send({"type": "http.response.start", "status": status, "headers": []})
        for frame in (b"", payload, b"", extra_payload):
            await send({"type": "http.response.body", "body": frame, "more_body": True})
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    client = TestClient(TemporaryArtifactEgressMiddleware(emit))
    try:
        response = client.get("/selected")
    finally:
        client.close()
    if not admitted:
        assert response.status_code == 403
        assert not payload or payload not in response.content
        assert not extra_payload or extra_payload not in response.content
        assert activity == []
    else:
        assert response.status_code == status
        assert response.content == payload
        assert response.headers["cache-control"] == "no-store"
        assert activity == ["admitted", "current"]


def test_source_delivery_fences_native_gzip_before_outward_bytes() -> None:
    decoded_body = b'{"selected":"' + b"abc" * 1024 + b'"}'
    activity: list[str] = []

    async def emit(scope: Scope, receive: Receive, send: Send) -> None:
        del receive

        def admit(_stack):
            activity.append("admitted")
            return lambda: activity.append("current")

        mark_source_use_delivery(Request(scope), admit=admit)
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": decoded_body, "more_body": True})
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    client = TestClient(TemporaryArtifactEgressMiddleware(GZipMiddleware(emit)))
    try:
        response = client.get("/selected", headers={"Accept-Encoding": "gzip"})
    finally:
        client.close()
    assert response.status_code == 200
    assert response.headers["content-encoding"] == "gzip"
    assert response.content == decoded_body
    assert len(activity) >= 2 and len(activity) % 2 == 0
    assert activity == ["admitted", "current"] * (len(activity) // 2)


@pytest.mark.parametrize("managed", [False, True], ids=["l02-grant", "l03-organization"])
def test_exact_grant_and_revocation_fence_on_both_artifact_reads(
    runtime_api_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, managed: bool
) -> None:
    journal = LocalArtifactGrantStore(tmp_path / "artifact-grants.sqlite")
    journal.initialize()
    monkeypatch.setenv("POLISYOS_LOCAL_ARTIFACT_GRANTS_DB", str(journal.path))
    monkeypatch.setenv("POLISYOS_ENABLE_DEV_FIXTURE_IDENTITY", "0")
    issuer = "https://local-identity.test/issuer"
    audience = "polisyos-web"
    key_id = "local-artifact-verifier"
    key = Ed25519PrivateKey.generate()
    receipt_key = Ed25519PrivateKey.generate()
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
    subjects = (
        (tenant_a, "artifact-recipient"),
        (tenant_a, "other-recipient"),
        (tenant_b, "artifact-recipient"),
    )
    now = datetime.now(UTC)
    principals = [
        OrganizationPrincipal(
            issuer=issuer,
            audience=audience,
            subject=subject,
            tenant_id=tenant,
            cell_id=cell.cell_id,
        )
        for tenant, subject in subjects
    ]
    org_operator = principals[0].model_copy(update={"subject": "local-organization-owner"})
    organization = None
    if managed:
        directory_key = Ed25519PrivateKey.generate()
        organization = OrganizationAuthorityLedger(
            tmp_path / "members.sqlite",
            membership_sources=tuple(
                OrganizationMembershipSource(
                    tenant_id=tenant,
                    cell_id=cell.cell_id,
                    issuer=issuer,
                    audience=audience,
                    verification_key=directory_key.public_key().public_bytes_raw().hex(),
                    group_bindings=(
                        MembershipGroupBinding(group_id="observers", role=PolicyOSRole.VIEWER),
                        MembershipGroupBinding(group_id="owners", role=PolicyOSRole.ADMIN),
                    ),
                )
                for tenant in (tenant_a, tenant_b)
            ),
        )
        for principal in (org_operator, *principals):
            event = OrganizationMembershipEvent(
                principal=principal,
                revision=1,
                state="active",
                group_ids=frozenset({"owners" if principal == org_operator else "observers"}),
                event_at=now,
            )
            organization.apply_membership(
                SignedOrganizationMembership(
                    event=event, signature=directory_key.sign(event.signature_payload()).hex()
                )
            )
        organization.create_organization(org_operator)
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
        organization_authority=organization,
    )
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
    original_claims = jwt.decode(
        tokens[0], key.public_key(), algorithms=["EdDSA"], audience=audience, issuer=issuer
    )
    expired_recipient_token = jwt.encode(
        {
            **original_claims,
            "iat": now - timedelta(hours=2),
            "exp": now - timedelta(hours=1),
        },
        key,
        algorithm="EdDSA",
        headers={"kid": key_id},
    )
    role_grants = [
        ServicePrincipalGrant(
            issuer=issuer,
            audience=audience,
            subject=principal.effective_subject if managed else principal.subject,
            tenant_id=principal.tenant_id,
            cell_id=cell.cell_id,
            permissions=frozenset({RuntimePermission.ARTIFACTS_TEMPORARY_READ}),
        )
        for principal in principals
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
        grant_id: str,
        *,
        purpose: str = "review",
        expires_at: datetime = now + timedelta(minutes=5),
        actor: int = 0,
    ) -> None:
        journal.issue(
            TemporaryArtifactGrant(
                grant_id=grant_id,
                recipient=recipient.model_copy(update={"subject": subjects[actor][1]}),
                artifact_ref=ref,
                purpose=purpose,
                issued_at=now - timedelta(minutes=5),
                expires_at=expires_at,
                issued_by="local-appointment-operator",
                appointment_ref=f"local-appointment:{grant_id}",
                recipient_receipt_key_hex=receipt_key.public_key().public_bytes_raw().hex(),
            )
        )

    def read(
        surface: str,
        grant_id: str | None,
        *,
        actor: int = 0,
        purpose: str = "review",
        profile: str | None = ref.manifest_profile_sha256,
        token: str | None = None,
    ) -> Response:
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {token or tokens[actor]}",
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
    observe_chunks = Event()
    first_chunk_sent = Event()
    transmitted_chunks: list[bytes] = []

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
            if observe_chunks.is_set() and message["type"] == "http.response.body":
                if chunk := message.get("body", b""):
                    transmitted_chunks.append(chunk)
                    first_chunk_sent.set()

        await app(scope, receive, observe_send)

    confirmed_deliveries: list[str] = []

    def reconcile_visible_bytes(response: Response, surface: str) -> None:
        delivery_id = response.headers["X-PolicyOS-Delivery-Id"]
        binding, events = journal.read_delivery_history(delivery_id)
        assert binding.surface == surface
        assert binding.grant.recipient == recipient
        assert binding.grant.appointment_ref == "local-appointment:active"
        assert binding.membership_revision == (1 if managed else None)
        assert [event.phase for event in events] == ["prepared", "possibly_started"]
        receipt = ArtifactDeliveryReceipt(
            delivery_id=delivery_id,
            payload_sha256=hashlib.sha256(response.content).hexdigest(),
            observed_at=datetime.now(UTC),
            signature_hex="0" * 128,
        )
        wrong_bytes = receipt.model_copy(update={"payload_sha256": "f" * 64})
        for refused in (
            receipt.model_copy(update={"signature_hex": key.sign(receipt.signable_bytes()).hex()}),
            wrong_bytes.model_copy(
                update={"signature_hex": receipt_key.sign(wrong_bytes.signable_bytes()).hex()}
            ),
        ):
            with pytest.raises(TemporaryArtifactGrantRefusedError):
                journal.reconcile_receipt(refused)
            assert journal.read_delivery_history(delivery_id)[1] == events
        signed = receipt.model_copy(
            update={"signature_hex": receipt_key.sign(receipt.signable_bytes()).hex()}
        )
        journal.reconcile_receipt(signed)
        journal.reconcile_receipt(signed)
        assert journal.read_delivery_history(delivery_id)[1][-1].receipt == signed
        confirmed_deliveries.append(delivery_id)

    with TestClient(observe_egress) as client:
        if managed:
            me = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {tokens[0]}"})
            assert me.status_code == 200, me.content
            assert me.json()["user_id"] == principals[0].effective_subject
            assert me.json()["permissions"] == ["artifacts.temporary_read"]
        manifest = client.get(
            f"/api/v1/artifacts/{ref.artifact_id}",
            headers={"Authorization": f"Bearer {tokens[0]}", "X-Tenant-ID": tenant_a},
        )
        assert manifest.status_code == 403
        for surface in ("content", "download"):
            assert journal.require_current("active").artifact_ref == ref
            stale_session = read(surface, "active", token=expired_recipient_token)
            assert stale_session.status_code in {401, 403}, stale_session.text
            assert marker.encode() not in stale_session.content
            assert "X-PolicyOS-Delivery-Id" not in stale_session.headers
            response = read(surface, "active")
            assert response.status_code == 200, response.text
            assert response.content == expected_bytes
            assert int(response.headers["X-PolicyOS-Bounded-Payload-Bytes-Read"]) >= len(
                expected_bytes
            )
            assert response.headers["Cache-Control"] == "no-store"
            assert "etag" not in response.headers
            reconcile_visible_bytes(response, surface)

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
            _, unreconciled = journal.read_delivery_history(
                independent.headers["X-PolicyOS-Delivery-Id"]
            )
            assert unreconciled[-1].phase == "possibly_started"

        # A revocation between admitted chunks stops the exact raw download.
        # A complete recipient receipt cannot be created from its visible prefix.
        issue("revoked-between-chunks")
        middleware = app.middleware_stack
        while middleware is not None and not isinstance(
            middleware, TemporaryArtifactEgressMiddleware
        ):
            middleware = getattr(middleware, "app", None)
        assert middleware is not None
        previous_chunk_bytes = middleware._chunk_bytes
        assert len(expected_bytes) > 64
        previous_admit = TemporaryArtifactRead.admit_egress
        admissions_after_first_chunk = 0

        def revoke_before_second_chunk(delivery: TemporaryArtifactRead, stack) -> None:
            nonlocal admissions_after_first_chunk
            # Admission also guards headers. Revoke only after the downstream ASGI
            # receiver has actually accepted the first non-empty body fragment.
            if delivery.grant.grant_id == "revoked-between-chunks" and first_chunk_sent.is_set():
                admissions_after_first_chunk += 1
                LocalArtifactGrantStore(journal.path).revoke(
                    "revoked-between-chunks", revoked_by="local-appointment-operator"
                )
            previous_admit(delivery, stack)

        middleware._chunk_bytes = 64
        monkeypatch.setattr(TemporaryArtifactRead, "admit_egress", revoke_before_second_chunk)
        try:
            observe_chunks.set()
            partial_response = read("download", "revoked-between-chunks")
        finally:
            observe_chunks.clear()
            middleware._chunk_bytes = previous_chunk_bytes
            monkeypatch.setattr(TemporaryArtifactRead, "admit_egress", previous_admit)
        assert admissions_after_first_chunk == 1
        assert transmitted_chunks == [expected_bytes[:64]]
        assert partial_response.status_code == 200
        assert partial_response.content == expected_bytes[:64]
        assert partial_response.headers["X-PolicyOS-Transport-Bytes"] == str(len(expected_bytes))
        partial_id = partial_response.headers["X-PolicyOS-Delivery-Id"]
        binding, partial_events = journal.read_delivery_history(partial_id)
        assert [event.phase for event in partial_events] == ["prepared", "possibly_started"]
        assert binding.payload_sha256 == hashlib.sha256(expected_bytes).hexdigest()
        partial_receipt = ArtifactDeliveryReceipt(
            delivery_id=partial_id,
            payload_sha256=hashlib.sha256(partial_response.content).hexdigest(),
            observed_at=datetime.now(UTC),
            signature_hex="0" * 128,
        )
        partial_receipt = partial_receipt.model_copy(
            update={"signature_hex": receipt_key.sign(partial_receipt.signable_bytes()).hex()}
        )
        with pytest.raises(TemporaryArtifactGrantRefusedError):
            journal.reconcile_receipt(partial_receipt)
        assert journal.read_delivery_history(partial_id)[1] == partial_events

        # Same bytes and purpose. Revoking one recipient must leave the other intact.
        issue("second-recipient", actor=1)
        second = read("content", "second-recipient", actor=1)
        assert second.status_code == 200 and second.content == expected_bytes
        journal.revoke("second-recipient", revoked_by="local-appointment-operator")
        for surface in ("content", "download"):
            withheld = read(surface, "second-recipient", actor=1)
            assert withheld.status_code == 403
            assert marker.encode() not in withheld.content
            assert "X-PolicyOS-Delivery-Id" not in withheld.headers
            kept = read(surface, "active")
            assert kept.status_code == 200 and kept.content == expected_bytes
            reconcile_visible_bytes(kept, surface)

        prepared = Event()
        continue_to_egress = Event()
        prepared_grants: dict[str, str] = {}
        original_mark_delivery = TemporaryArtifactRead.mark_delivery

        def pause_prepared(delivery: TemporaryArtifactRead, body: bytes) -> None:
            original_mark_delivery(delivery, body)
            prepared_grants[delivery.grant.grant_id] = getattr(
                delivery.request.state, temporary_artifact_egress._EGRESS_STATE
            ).binding.delivery_id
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
                    _, before = journal.read_delivery_history(prepared_grants[grant_id])
                    assert [event.phase for event in before] == ["prepared"]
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
                _, after = journal.read_delivery_history(prepared_grants[grant_id])
                assert [event.phase for event in after] == ["prepared", "not_sent"]
        assert list(prepared_grants) == ["prepared-content", "prepared-download"]
        monkeypatch.setattr(TemporaryArtifactRead, "mark_delivery", original_mark_delivery)
        monkeypatch.setattr(temporary_artifact_egress, "datetime", _EgressClock)
        expire_after_headers.set()
        expired_during_send = read("download", "active")
        assert headers_sent.is_set()
        assert expired_during_send.status_code == 200
        assert expired_during_send.content == b""
        _, after_expiry = journal.read_delivery_history(
            expired_during_send.headers["X-PolicyOS-Delivery-Id"]
        )
        assert after_expiry[-1].phase == "not_sent"
        expire_after_headers.clear()
        headers_sent.clear()
        if organization is not None:
            issue("membership-pause")
            prepared.clear()
            continue_to_egress.clear()
            monkeypatch.setattr(TemporaryArtifactRead, "mark_delivery", pause_prepared)
            with ThreadPoolExecutor(max_workers=1) as pool:
                received = pool.submit(read, "download", "membership-pause")
                try:
                    assert prepared.wait(20)
                    assert (
                        organization.revoke_member(
                            org_operator, principals[0], expected_revision=1
                        ).revision
                        == 2
                    )
                finally:
                    continue_to_egress.set()
                denied = received.result(timeout=20)
            assert denied.status_code == 403
            assert marker.encode() not in denied.content
            _, membership_denial = journal.read_delivery_history(
                prepared_grants["membership-pause"]
            )
            assert membership_denial[-1].phase == "not_sent"
            assert read("content", "membership-pause").status_code == 403

    assert journal.require_current("active").artifact_ref == ref
    journal.revoke("active", revoked_by="local-appointment-operator")
    restored = LocalArtifactGrantStore(tmp_path / "retrospective.sqlite")
    copyfile(journal.path, restored.path)
    copyfile(
        journal.path.with_name(f"{journal.path.name}.delivery"),
        restored.path.with_name(f"{restored.path.name}.delivery"),
    )
    with pytest.raises(TemporaryArtifactGrantRefusedError):
        restored.require_current("active")
    for delivery_id in confirmed_deliveries:
        binding, events = restored.read_delivery_history(delivery_id)
        assert binding.grant.recipient == recipient
        assert [event.phase for event in events] == ["prepared", "possibly_started", "confirmed"]
        assert events[-1].receipt is not None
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
        "revoked-between-chunks",
        "second-recipient",
        "active",
        "active",
    ]
    assert all(
        row["appointment_ref"] == f"local-appointment:{row['temporary_grant_id']}"
        and row["issued_by"] == "local-appointment-operator"
        and row["manifest_profile_sha256"] == ref.manifest_profile_sha256
        for row in deliveries
    )
    partial_log = next(
        row for row in deliveries if row["temporary_grant_id"] == "revoked-between-chunks"
    )
    assert partial_log["transport_bytes_handed_off"] == 64
    assert partial_log["transport_result"] == "partial_or_unknown"
    assert partial_log["delivery_state"] == "possibly_started"
    assert (
        next(entry["outcome"] for entry in audit.entries if entry.get("metadata") == partial_log)
        == "partial"
    )
