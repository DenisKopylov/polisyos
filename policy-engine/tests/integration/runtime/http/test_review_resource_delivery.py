"""Exercise exact review rooms, revocation, and attachment delivery end to end."""

from __future__ import annotations

import json
from contextlib import ExitStack
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
)
from polisyos.core.security import (
    AccessScope,
    CellRegistry,
    CellSpec,
    CellTier,
    PIIAccessLevel,
    PolicyOSRole,
    SPIFFEIdentityProvider,
    TenantSpec,
)
from polisyos.fabric.ingestion.source_rights import (
    SignedSourceUseGrant,
    SourceDateWindow,
    SourceHolder,
    SourceRecipient,
    SourceRightsJournal,
    SourceUseGrant,
)
from polisyos.runtime.http.app import create_runtime_api_app
from polisyos.runtime.http.authorization import DeploymentPrincipalGrantResolver
from polisyos.runtime.http.deployment_security import ServicePrincipalGrant
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.services.organization_authority import (
    MembershipGroupBinding,
    OrganizationAuthorityLedger,
    OrganizationMembershipSource,
    OrganizationPrincipal,
)
from polisyos.runtime.http.services.source_retirement import SourceRetirementService
from polisyos.runtime.http.services.temporary_artifact_grants import (
    ArtifactGrantRecipient,
    LocalArtifactGrantStore,
    ReviewResourceBinding,
    TemporaryArtifactGrant,
)
from tests.integration.runtime.http.test_source_retirement import _layer, _publish_roots
from tests.unit.runtime.http.test_organization_authority import _member
from tests.unit.runtime.http.test_temporary_artifact_grants import _LocalPolicy

_REPO = Path(__file__).resolve().parents[4]
_REVIEW_ID = "training-case"
_RESOURCE_ID = "case-17"
_REVIEWERS = "case-reviewers"
_PRIVATE_PURPOSE = "research_review"
_WORKSPACE_PURPOSE = "review_workspace"
_IDP_ISSUER = "https://review-idp.test/issuer"
_IDP_AUDIENCE = "polisyos-web"
_IDP_KID = "review-test-key"


def _scope(tenant_id: str, cell_id: str, subject: str) -> AccessScope:
    return AccessScope(
        tenant_id=tenant_id,
        cell_id=cell_id,
        principal_type="user",
        user_sub=subject,
        roles=frozenset({PolicyOSRole.ANALYST}),
        max_pii_tier=PIIAccessLevel.CRITICAL,
        mfa_verified=True,
    )


def _make_token(
    signer: Ed25519PrivateKey,
    *,
    subject: str,
    tenant_id: str,
    cell_id: str,
    now: datetime,
) -> str:
    return jwt.encode(
        {
            "iss": _IDP_ISSUER,
            "aud": _IDP_AUDIENCE,
            "sub": subject,
            "tenant_id": tenant_id,
            "cell_id": cell_id,
            "jti": f"review-{tenant_id[:8]}-{subject}",
            "iat": now - timedelta(seconds=1),
            "exp": now + timedelta(hours=2),
            "realm_access": {"roles": ["polisyos_analyst"]},
            "amr": ["webauthn"],
        },
        signer,
        algorithm="EdDSA",
        headers={"kid": _IDP_KID},
    )


def _review_path(grant_id: str, audience: str) -> str:
    return "/api/v1/review/live?" + urlencode(
        {
            "channel": "review.lock",
            "review_id": _REVIEW_ID,
            "review_grant_id": grant_id,
            "resource_id": _RESOURCE_ID,
            "audience": audience,
        }
    )


def _headers(token: str, tenant_id: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "X-Tenant-ID": tenant_id}


def _lock_message(audience: str, *, resource_id: str = _RESOURCE_ID) -> dict[str, str]:
    return {
        "type": "lock.acquire",
        "review_id": _REVIEW_ID,
        "resource_id": resource_id,
        "audience": audience,
    }


def _assert_room_snapshot(
    snapshot: dict[str, object],
    *,
    audience: str,
) -> None:
    assert snapshot["type"] == "lock.snapshot"
    assert snapshot["review_id"] == _REVIEW_ID
    assert snapshot["resource_id"] == _RESOURCE_ID
    assert snapshot["audience"] == audience


def test_review_live_partitions_grants_and_rechecks_open_delivery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    grants_path = tmp_path / "review-grants.sqlite"
    grant_store = LocalArtifactGrantStore(grants_path)
    grant_store.initialize()
    rights_path = tmp_path / "source-rights.sqlite"
    cas_root = tmp_path / "cas"
    for name, value in {
        "POLISYOS_EXECUTION_PROFILE": "dev",
        "POLISYOS_ENABLE_DEV_FIXTURE_IDENTITY": "0",
        "POLISYOS_LOCAL_ARTIFACT_GRANTS_DB": str(grants_path),
    }.items():
        monkeypatch.setenv(name, value)

    tenant_a = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    tenant_b = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    cell_a = CellSpec(tier=CellTier.SHARED, region="us-gov-west-1", max_tenants=20)
    cell_b = CellSpec(tier=CellTier.SHARED, region="us-gov-west-1", max_tenants=20)
    registry = CellRegistry()
    registry.register_cell(cell_a)
    registry.register_cell(cell_b)
    registry.register_tenant(
        TenantSpec(tenant_id=tenant_a, name="review-tenant-a", region=cell_a.region),
        cell_a.cell_id,
    )
    registry.register_tenant(
        TenantSpec(tenant_id=tenant_b, name="review-tenant-b", region=cell_b.region),
        cell_b.cell_id,
    )

    directory_keys = {
        tenant_a: Ed25519PrivateKey.generate(),
        tenant_b: Ed25519PrivateKey.generate(),
    }
    membership_sources = tuple(
        OrganizationMembershipSource(
            tenant_id=tenant,
            cell_id=cell.cell_id,
            issuer=_IDP_ISSUER,
            audience=_IDP_AUDIENCE,
            verification_key=directory_keys[tenant].public_key().public_bytes_raw().hex(),
            group_bindings=(
                MembershipGroupBinding(group_id="reviewers", role=PolicyOSRole.ANALYST),
            ),
        )
        for tenant, cell in ((tenant_a, cell_a), (tenant_b, cell_b))
    )
    ledger_path = tmp_path / "review-members.sqlite"
    directory = OrganizationAuthorityLedger(ledger_path, membership_sources=membership_sources)
    principals: dict[str, OrganizationPrincipal] = {}

    def enroll(tenant: str, cell_id: str, actor: str) -> AccessScope:
        principal = OrganizationPrincipal(
            subject=actor,
            issuer=_IDP_ISSUER,
            audience=_IDP_AUDIENCE,
            tenant_id=tenant,
            cell_id=cell_id,
        )
        principals[principal.effective_subject] = principal
        directory.apply_membership(
            _member(principal, directory_keys[tenant], revision=1, groups=frozenset({"reviewers"}))
        )
        return _scope(tenant, cell_id, principal.effective_subject)

    public_scope = enroll(tenant_a, cell_a.cell_id, "public-reviewer")
    audience_scope = enroll(tenant_a, cell_a.cell_id, "audience-reviewer")
    source_scope = enroll(tenant_a, cell_a.cell_id, "source-reviewer")
    tenant_b_scope = enroll(tenant_b, cell_b.cell_id, "tenant-b-reviewer")
    cas = FileSystemCAS(cas_root)
    first_store = cas.for_tenant(tenant_a, cell_a.cell_id)
    public_ref = _layer(first_store, public_scope, "review-public-result")
    tenant_b_public_ref = _layer(
        cas.for_tenant(tenant_b, cell_b.cell_id), tenant_b_scope, "review-public-result"
    )
    private_ref = _layer(first_store, source_scope, "review-private-application")
    public_bytes = first_store.get_bytes(public_ref)
    private_bytes = first_store.get_bytes(private_ref)
    assert public_ref.artifact_id == tenant_b_public_ref.artifact_id
    assert public_bytes != private_bytes
    _publish_roots(
        cas, public_scope, (public_ref, private_ref), run_id="R_review_first_organization"
    )
    _publish_roots(
        cas, tenant_b_scope, (tenant_b_public_ref,), run_id="R_review_second_organization"
    )
    holder = SourceHolder(
        issuer_id="local-review-holder",
        tenant_id="source-holder",
        cell_id="archive",
    )
    holder_key = Ed25519PrivateKey.generate()
    holder_keys = {holder: holder_key.public_key().public_bytes_raw()}
    rights = SourceRightsJournal(rights_path, holder_keys=holder_keys)
    now = datetime.now(UTC)
    source_grant = SourceUseGrant(
        grant_id="review-source-right",
        source_id="training-application",
        source_sha256=f"sha256:{sha256(private_bytes).hexdigest()}",
        purpose=_PRIVATE_PURPOSE,
        audience=_REVIEWERS,
        window=SourceDateWindow(start=date(2026, 1, 1), end=date(2027, 12, 31)),
        holder=holder,
        recipient=SourceRecipient(
            tenant_id=tenant_a,
            cell_id=cell_a.cell_id,
            subject=source_scope.user_sub,
        ),
        effects=("discover", "read", "store", "derive", "release"),
        rights_revision=1,
        legal_profile="synthetic-holder-signed",
        storage_profile="dedicated-local-cas",
        issued_at=now - timedelta(seconds=2),
        effective_at=now - timedelta(seconds=1),
        expires_at=now + timedelta(hours=2),
    )
    rights.issue(
        SignedSourceUseGrant(
            grant=source_grant,
            signature=holder_key.sign(source_grant.signature_payload()).hex(),
        )
    )
    rights.bind_artifacts(source_scope, source_grant, (private_ref,))

    idp_key = Ed25519PrivateKey.generate()
    provider = SPIFFEIdentityProvider(
        keycloak_issuer_url=_IDP_ISSUER,
        keycloak_jwks_uri=f"{_IDP_ISSUER}/jwks",
        expected_audience=_IDP_AUDIENCE,
        allowed_jwt_kids=frozenset({_IDP_KID}),
    )
    local_keys = SimpleNamespace(
        get_signing_key_from_jwt=lambda _: SimpleNamespace(key=idp_key.public_key())
    )
    monkeypatch.setattr(provider, "_get_jwks_client", lambda _: local_keys)

    tokens = {
        "public": _make_token(
            idp_key,
            subject=principals[public_scope.user_sub].subject,
            tenant_id=tenant_a,
            cell_id=cell_a.cell_id,
            now=now,
        ),
        "audience": _make_token(
            idp_key,
            subject=principals[audience_scope.user_sub].subject,
            tenant_id=tenant_a,
            cell_id=cell_a.cell_id,
            now=now,
        ),
        "source": _make_token(
            idp_key,
            subject=principals[source_scope.user_sub].subject,
            tenant_id=tenant_a,
            cell_id=cell_a.cell_id,
            now=now,
        ),
        "tenant_b": _make_token(
            idp_key,
            subject=principals[tenant_b_scope.user_sub].subject,
            tenant_id=tenant_b,
            cell_id=cell_b.cell_id,
            now=now,
        ),
    }
    recipients = (
        (tenant_a, cell_a.cell_id, public_scope.user_sub),
        (tenant_a, cell_a.cell_id, audience_scope.user_sub),
        (tenant_a, cell_a.cell_id, source_scope.user_sub),
        (tenant_b, cell_b.cell_id, tenant_b_scope.user_sub),
    )
    principal_grants = tuple(
        ServicePrincipalGrant(
            issuer=_IDP_ISSUER,
            audience=_IDP_AUDIENCE,
            subject=subject,
            tenant_id=tenant_id,
            cell_id=cell_id,
            permissions=frozenset({RuntimePermission.ARTIFACTS_TEMPORARY_READ}),
        )
        for tenant_id, cell_id, subject in recipients
    )

    def make_app():
        current_rights = SourceRightsJournal(rights_path, holder_keys=holder_keys)
        current_source = SourceRetirementService(
            cas=FileSystemCAS(cas_root),
            rights=current_rights,
            served_scopes=frozenset({(tenant_a, cell_a.cell_id), (tenant_b, cell_b.cell_id)}),
            use_purpose=_PRIVATE_PURPOSE,
            use_audience=_REVIEWERS,
        )
        app = create_runtime_api_app(
            cas_root=cas_root,
            core_runs_root=cas_root / "runs",
            enable_security_middlewares=True,
            identity_provider=provider,
            cell_registry=registry,
            opa_client=_LocalPolicy(),
            repo_root=_REPO,
            source_retirement=current_source,
            organization_authority=OrganizationAuthorityLedger(
                ledger_path, membership_sources=membership_sources
            ),
        )
        app.state.runtime_deployment_principal_grants = DeploymentPrincipalGrantResolver(
            (grant.identity_key, grant.permissions) for grant in principal_grants
        )
        return app

    def issue_review_grant(
        grant_id: str,
        *,
        scope: AccessScope,
        artifact_ref: ArtifactRef,
        purpose: str,
        audience: str,
    ) -> TemporaryArtifactGrant:
        assert scope.cell_id is not None
        grant = TemporaryArtifactGrant(
            grant_id=grant_id,
            recipient=ArtifactGrantRecipient(
                issuer=_IDP_ISSUER,
                audience=_IDP_AUDIENCE,
                subject=principals[scope.user_sub].subject,
                tenant_id=scope.tenant_id,
                cell_id=scope.cell_id,
            ),
            artifact_ref=artifact_ref,
            purpose=purpose,
            issued_at=now - timedelta(seconds=1),
            expires_at=now + timedelta(hours=1),
            issued_by="local-review-operator",
            appointment_ref=f"local-review-appointment:{grant_id}",
            review=ReviewResourceBinding(
                review_id=_REVIEW_ID,
                resource_id=_RESOURCE_ID,
                audience=audience,
            ),
        )
        grant_store.issue(grant)
        return grant

    public_grant = issue_review_grant(
        "final-public",
        scope=public_scope,
        artifact_ref=public_ref,
        purpose=_WORKSPACE_PURPOSE,
        audience="public",
    )
    audience_grant = issue_review_grant(
        "final-reviewers",
        scope=audience_scope,
        artifact_ref=public_ref,
        purpose=_WORKSPACE_PURPOSE,
        audience=_REVIEWERS,
    )
    tenant_b_grant = issue_review_grant(
        "tenant-b-public",
        scope=tenant_b_scope,
        artifact_ref=tenant_b_public_ref,
        purpose=_WORKSPACE_PURPOSE,
        audience="public",
    )
    private_receiver_grant = issue_review_grant(
        "private-receiver",
        scope=source_scope,
        artifact_ref=private_ref,
        purpose=_PRIVATE_PURPOSE,
        audience=_REVIEWERS,
    )
    private_sender_grant = issue_review_grant(
        "private-sender",
        scope=source_scope,
        artifact_ref=private_ref,
        purpose=_PRIVATE_PURPOSE,
        audience=_REVIEWERS,
    )

    app = make_app()
    with TestClient(app) as client, ExitStack() as sockets:
        public_path = _review_path(public_grant.grant_id, "public")
        for invalid_path in (
            public_path + "&resource_id=case-18",
            public_path.replace("&audience=public", ""),
            public_path.replace("resource_id=case-17", "resource_id=case-18"),
            public_path.replace("audience=public", "audience=case-reviewers"),
        ):
            assert invalid_path != public_path
            with (
                pytest.raises(WebSocketDisconnect) as mismatched,
                client.websocket_connect(
                    invalid_path, headers=_headers(tokens["public"], tenant_a)
                ),
            ):
                pytest.fail("a different or incomplete room must not be admitted")
            assert mismatched.value.code == 4403
        with client.websocket_connect(public_path, subprotocols=["policyos.review.v1"]) as missing:
            missing.send_json(_lock_message("public"))
            with pytest.raises(WebSocketDisconnect) as missing_login:
                missing.receive_json()
            assert missing_login.value.code == 4401
        public_socket = sockets.enter_context(
            client.websocket_connect(public_path, subprotocols=["policyos.review.v1"])
        )
        assert public_socket.accepted_subprotocol == "policyos.review.v1"
        public_socket.send_json({"type": "review.authenticate", "access_token": tokens["public"]})
        audience_socket = sockets.enter_context(
            client.websocket_connect(
                _review_path(audience_grant.grant_id, _REVIEWERS),
                headers=_headers(tokens["audience"], tenant_a),
            )
        )
        tenant_b_socket = sockets.enter_context(
            client.websocket_connect(
                _review_path(tenant_b_grant.grant_id, "public"),
                headers=_headers(tokens["tenant_b"], tenant_b),
            )
        )
        receiver_socket = sockets.enter_context(
            client.websocket_connect(
                _review_path(private_receiver_grant.grant_id, _REVIEWERS),
                headers=_headers(tokens["source"], tenant_a),
            )
        )
        sender_socket = sockets.enter_context(
            client.websocket_connect(
                _review_path(private_sender_grant.grant_id, _REVIEWERS),
                headers=_headers(tokens["source"], tenant_a),
            )
        )

        for websocket, audience in (
            (public_socket, "public"),
            (audience_socket, _REVIEWERS),
            (tenant_b_socket, "public"),
            (receiver_socket, _REVIEWERS),
            (sender_socket, _REVIEWERS),
        ):
            _assert_room_snapshot(websocket.receive_json(), audience=audience)

        # These two grants differ only by audience and carry the same exact CAS view.
        public_socket.send_json(_lock_message("public"))
        public_lock = public_socket.receive_json()
        _assert_room_snapshot(public_lock, audience="public")
        assert public_lock["lock"]["participant_id"] == public_scope.user_sub

        audience_socket.send_json(_lock_message(_REVIEWERS))
        audience_lock = audience_socket.receive_json()
        _assert_room_snapshot(audience_lock, audience=_REVIEWERS)
        assert audience_lock["lock"]["participant_id"] == audience_scope.user_sub

        # A second organization reuses both local selectors but receives its own room.
        tenant_b_socket.send_json(_lock_message("public"))
        tenant_b_lock = tenant_b_socket.receive_json()
        _assert_room_snapshot(tenant_b_lock, audience="public")
        assert tenant_b_lock["lock"]["participant_id"] == tenant_b_scope.user_sub

        # A client cannot relabel an already-bound event to a neighboring resource.
        audience_socket.send_json(_lock_message(_REVIEWERS, resource_id="case-18"))
        with pytest.raises(WebSocketDisconnect) as forged:
            audience_socket.receive_json()
        assert forged.value.code == 4403

        # An identity cannot borrow another tenant's grant even with matching local IDs.
        with (
            pytest.raises(WebSocketDisconnect) as foreign,
            client.websocket_connect(
                _review_path(public_grant.grant_id, "public"),
                headers=_headers(tokens["tenant_b"], tenant_b),
            ),
        ):
            pass
        assert foreign.value.code == 4403

        # Revoke one open receiver while an independently current session emits into
        # the same exact room. The already-connected recipient must not get the event.
        grant_store.revoke(private_receiver_grant.grant_id, revoked_by="local-test-operator")
        sender_socket.send_json(_lock_message(_REVIEWERS))
        sender_lock = sender_socket.receive_json()
        _assert_room_snapshot(sender_lock, audience=_REVIEWERS)
        assert sender_lock["lock"]["participant_id"] == source_scope.user_sub
        with pytest.raises(WebSocketDisconnect) as revoked:
            receiver_socket.receive_json()
        assert revoked.value.code == 4403

    audit_path = app.state.runtime_container.runtime_access_audit._path
    review_events = [
        json.loads(line)
        for line in audit_path.read_text(encoding="utf-8").splitlines()
        if json.loads(line).get("event_type") == "runtime.review.resource.v1"
    ]
    serialized_review = json.dumps(review_events)
    assert "review-private-application: synthetic liquidity evidence" not in serialized_review
    assert not any(token in serialized_review for token in tokens.values())
    assert all(
        "review_grant_id" not in event and "grant_id" not in event for event in review_events
    )
    assert any(
        event["actor"] == source_scope.user_sub
        and event["tenant_id"] == tenant_a
        and event["cell_id"] == cell_a.cell_id
        and event["review_id"] == _REVIEW_ID
        and event["resource_id"] == _RESOURCE_ID
        and event["audience"] == _REVIEWERS
        and event["operation"] == "websocket.send"
        and event["outcome"] == "denied"
        and "grant_id" not in event
        and "review_grant_id" not in event
        for event in review_events
    )
    assert any(
        event["tenant_id"] == tenant_b
        and event["cell_id"] == cell_b.cell_id
        and event["review_id"] == _REVIEW_ID
        and event["resource_id"] == _RESOURCE_ID
        and event["audience"] == "public"
        and event["outcome"] == "admitted"
        for event in review_events
    )

    # Recreate the runtime over the same local journals and CAS to prove that
    # artifact delivery depends on the exact surviving appointment, not a socket cache.
    restarted_app = make_app()
    with TestClient(restarted_app) as restarted:
        public_download = restarted.get(
            f"/api/v1/artifacts/{public_ref.artifact_id}/download",
            params={"manifest_profile_sha256": public_ref.manifest_profile_sha256},
            headers={
                **_headers(tokens["public"], tenant_a),
                "Accept": "application/octet-stream",
                "X-PolicyOS-Artifact-Grant": public_grant.grant_id,
                "X-PolicyOS-Artifact-Purpose": public_grant.purpose,
            },
        )
        assert public_download.status_code == 200, public_download.text[:300]
        assert public_download.content == public_bytes

        public_cannot_read_private = restarted.get(
            f"/api/v1/artifacts/{private_ref.artifact_id}/download",
            params={"manifest_profile_sha256": private_ref.manifest_profile_sha256},
            headers={
                **_headers(tokens["public"], tenant_a),
                "Accept": "application/octet-stream",
                "X-PolicyOS-Artifact-Grant": public_grant.grant_id,
                "X-PolicyOS-Artifact-Purpose": public_grant.purpose,
            },
        )
        assert public_cannot_read_private.status_code == 403

        reviewer_download = restarted.get(
            f"/api/v1/artifacts/{private_ref.artifact_id}/download",
            params={"manifest_profile_sha256": private_ref.manifest_profile_sha256},
            headers={
                **_headers(tokens["source"], tenant_a),
                "Accept": "application/octet-stream",
                "X-PolicyOS-Artifact-Grant": private_sender_grant.grant_id,
                "X-PolicyOS-Artifact-Purpose": private_sender_grant.purpose,
            },
        )
        assert reviewer_download.status_code == 200, reviewer_download.text[:300]
        assert reviewer_download.content == private_bytes

        revoked_download = restarted.get(
            f"/api/v1/artifacts/{private_ref.artifact_id}/download",
            params={"manifest_profile_sha256": private_ref.manifest_profile_sha256},
            headers={
                **_headers(tokens["source"], tenant_a),
                "Accept": "application/octet-stream",
                "X-PolicyOS-Artifact-Grant": private_receiver_grant.grant_id,
                "X-PolicyOS-Artifact-Purpose": private_receiver_grant.purpose,
            },
        )
        assert revoked_download.status_code == 403

        with (
            pytest.raises(WebSocketDisconnect) as reopened,
            restarted.websocket_connect(
                _review_path(private_receiver_grant.grant_id, _REVIEWERS),
                headers=_headers(tokens["source"], tenant_a),
            ),
        ):
            pass
        assert reopened.value.code == 4403

        # Keep the attachment grant current and change only directory membership.
        with restarted.websocket_connect(
            public_path, headers=_headers(tokens["public"], tenant_a)
        ) as removed_reader:
            _assert_room_snapshot(removed_reader.receive_json(), audience="public")
            directory.apply_membership(
                _member(
                    principals[public_scope.user_sub],
                    directory_keys[tenant_a],
                    revision=2,
                    state="removed",
                    groups=frozenset(),
                )
            )
            assert grant_store.require_current(public_grant.grant_id) == public_grant
            removed_reader.send_json(_lock_message("public"))
            with pytest.raises(WebSocketDisconnect) as removed:
                removed_reader.receive_json()
            assert removed.value.code == 4403
        removed_events = [
            row
            for row in restarted_app.state.runtime_container.runtime_access_audit.scan_read_only().entries
            if row.get("event_type") == "runtime.review.resource.v1"
            and row.get("operation") == "websocket.message"
            and row.get("actor") == public_scope.user_sub
            and row.get("outcome") == "denied"
        ]
        assert len(removed_events) == 1
        assert removed_events[0]["resource_id"] == _RESOURCE_ID
        assert removed_events[0]["audience"] == "public"
