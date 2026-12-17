"""Exercise bounded offline membership freshness through a local runtime restart."""

from __future__ import annotations

import hashlib
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

import polisyos.runtime.http.services.organization_authority as organization_authority
from polisyos.core.security import (
    CellRegistry,
    CellSpec,
    CellTier,
    SPIFFEIdentityProvider,
    TenantSpec,
    TokenValidationError,
)
from polisyos.runtime.http.app import create_runtime_api_app
from polisyos.runtime.http.services.organization_authority import (
    OrganizationAuthorityDenied,
    OrganizationMembershipEvent,
    OrganizationPrincipal,
    SignedOrganizationMembership,
)
from polisyos.runtime.http.services.organization_installation import (
    OrganizationInstallation,
    OrganizationLocalIdentityKey,
)
from tests.unit.runtime.http.test_organization_installation import (
    _AUDIENCE,
    _ISSUER,
    _headers,
    _LocalPolicy,
    _signed_package,
)
from tests.unit.runtime.http.test_runtime_step_up_authz import _jwt_step_up_verifier

_REPO = Path(__file__).resolve().parents[4]
_AUTH_ME = "/api/v1/auth/me"
_ONBOARDING = "/api/v1/organization/onboarding"


def _base_identity_provider() -> SPIFFEIdentityProvider:
    """Create a fresh issuer-scoped provider with the one approved login key ID."""
    return SPIFFEIdentityProvider(
        keycloak_issuer_url=_ISSUER,
        keycloak_jwks_uri=f"{_ISSUER}/jwks",
        expected_audience=_AUDIENCE,
        allowed_jwt_kids=frozenset({"installation-login"}),
    )


def _local_app(
    *,
    root: Path,
    installation: Any,
    identity: SPIFFEIdentityProvider,
    registry: CellRegistry,
    now: datetime,
) -> Any:
    """Build a new local runtime instance against the same pinned profile and ledger."""
    return create_runtime_api_app(
        cas_root=root / "cas",
        core_runs_root=root / "runs",
        enable_security_middlewares=True,
        identity_provider=identity,
        cell_registry=registry,
        opa_client=_LocalPolicy(),
        allow_fixture_identity=False,
        organization_installation=installation,
        step_up_verifier=_jwt_step_up_verifier(now=int(now.timestamp())),
        repo_root=_REPO,
    )


def test_offline_profile_expires_without_removing_workspace_and_sync_advances_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Persist the exact stale membership head while retaining the local workspace."""
    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    monkeypatch.setenv("POLISYOS_ENABLE_DEV_FIXTURE_IDENTITY", "0")
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    monkeypatch.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("POLISYOS_CONTROL_SQLITE_PATH", str(tmp_path / "control.sqlite3"))
    monkeypatch.setenv("POLISYOS_RESEARCH_ALLOW_LOCAL_CONTROL_PLANE", "1")

    now = datetime.now(UTC)
    login_key = Ed25519PrivateKey.generate()
    membership_key = Ed25519PrivateKey.generate()
    appointment_key = Ed25519PrivateKey.generate()
    verifier_key = Ed25519PrivateKey.generate()

    tenant_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    region = "us-gov-west-1"
    registry = CellRegistry()
    cell = CellSpec(tier=CellTier.SHARED, region=region)
    registry.register_cell(cell)
    registry.register_tenant(
        TenantSpec(tenant_id=tenant_id, name="offline-local-organization", region=region),
        cell.cell_id,
    )
    other_tenant_id = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    registry.register_tenant(
        TenantSpec(tenant_id=other_tenant_id, name="another-local-organization", region=region),
        cell.cell_id,
    )

    approved = _signed_package(
        tenant_id,
        cell.cell_id,
        "offline",
        now,
        membership_key=membership_key,
        appointment_key=appointment_key,
        verifier_key=verifier_key,
    )
    package = approved.read()
    source = package.membership_source
    assert source.max_event_age_seconds == 3_600
    owner = package.profile.initial_owner
    other_tenant_actor = OrganizationPrincipal(
        issuer=_ISSUER,
        audience=_AUDIENCE,
        subject=owner.subject,
        tenant_id=other_tenant_id,
        cell_id=cell.cell_id,
    )
    wrong_cell_actor = OrganizationPrincipal(
        issuer=_ISSUER,
        audience=_AUDIENCE,
        subject=owner.subject,
        tenant_id=tenant_id,
        cell_id="another-cell",
    )
    initial_event = next(
        member.event for member in package.members if member.event.principal == owner
    )
    ledger_path = tmp_path / "offline-organization.sqlite3"
    local_identity_key = OrganizationLocalIdentityKey(
        approved_package_sha256=approved.sha256,
        tenant_id=tenant_id,
        cell_id=cell.cell_id,
        issuer=_ISSUER,
        audience=_AUDIENCE,
        key_id="installation-login",
        public_key_pem=(
            login_key.public_key()
            .public_bytes(
                serialization.Encoding.PEM,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            .decode("ascii")
        ),
    )
    installation = OrganizationInstallation(
        ledger_path=ledger_path,
        packages=(approved,),
        local_identity_key=local_identity_key,
    )
    identity = installation.bind_identity_provider(_base_identity_provider())
    runtime_root = tmp_path / "clean-local-runtime"
    owner_headers = _headers(owner, login_key=login_key, now=now)
    wrong_cell_token = _headers(
        wrong_cell_actor,
        login_key=login_key,
        now=now,
    )["Authorization"].removeprefix("Bearer ")
    with pytest.raises(TokenValidationError, match="local organization profile"):
        identity.extract_user_claims(wrong_cell_token)

    first_app = _local_app(
        root=runtime_root,
        installation=installation,
        identity=identity,
        registry=registry,
        now=now,
    )
    with TestClient(first_app) as client:
        before_sync = client.get(_AUTH_ME, headers=owner_headers)
        assert before_sync.status_code == 200
        assert before_sync.json()["organization_authority"]["source_revision"] == 1
        other_tenant = client.get(
            _AUTH_ME,
            headers=_headers(other_tenant_actor, login_key=login_key, now=now),
        )
        assert other_tenant.status_code == 401
        opened = client.post(_ONBOARDING, headers=owner_headers)
        assert opened.status_code == 200
        assert (opened.json()["tenant_id"], opened.json()["cell_id"]) == (
            tenant_id,
            cell.cell_id,
        )

        synced_at = max(
            initial_event.event_at + timedelta(microseconds=1),
            datetime.now(UTC) - timedelta(seconds=1),
        )
        synchronized_event = OrganizationMembershipEvent(
            principal=owner,
            revision=2,
            state="active",
            group_ids=frozenset({"group/owners"}),
            event_at=synced_at,
        )
        first_app.state.runtime_organization_authority.apply_membership(
            SignedOrganizationMembership(
                event=synchronized_event,
                signature=membership_key.sign(synchronized_event.signature_payload()).hex(),
            )
        )

    wrong_login_key = Ed25519PrivateKey.generate()
    wrong_local_identity_key = OrganizationLocalIdentityKey(
        approved_package_sha256=approved.sha256,
        tenant_id=tenant_id,
        cell_id=cell.cell_id,
        issuer=_ISSUER,
        audience=_AUDIENCE,
        key_id="installation-login",
        public_key_pem=(
            wrong_login_key.public_key()
            .public_bytes(
                serialization.Encoding.PEM,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            .decode("ascii")
        ),
    )
    changed_profile = OrganizationInstallation(
        ledger_path=ledger_path,
        packages=(approved,),
        local_identity_key=wrong_local_identity_key,
    )
    changed_identity = changed_profile.bind_identity_provider(_base_identity_provider())
    with pytest.raises(
        OrganizationAuthorityDenied,
        match="organization_package_revision_conflict",
    ):
        changed_profile.install(registry, changed_identity)

    wrong_key_installation = OrganizationInstallation(
        ledger_path=tmp_path / "wrong-key-profile.sqlite3",
        packages=(approved,),
        local_identity_key=wrong_local_identity_key,
    )
    wrong_key_identity = wrong_key_installation.bind_identity_provider(_base_identity_provider())
    wrong_key_app = _local_app(
        root=tmp_path / "wrong-key-runtime",
        installation=wrong_key_installation,
        identity=wrong_key_identity,
        registry=registry,
        now=now,
    )
    with TestClient(wrong_key_app) as client:
        substituted_key = client.get(_AUTH_ME, headers=owner_headers)
        assert substituted_key.status_code == 401

    reopened_installation = OrganizationInstallation.model_validate_json(
        installation.model_dump_json()
    )
    reopened_identity = reopened_installation.bind_identity_provider(_base_identity_provider())
    second_app = _local_app(
        root=runtime_root,
        installation=reopened_installation,
        identity=reopened_identity,
        registry=registry,
        now=now,
    )
    with TestClient(second_app) as client:
        synchronized = client.get(_AUTH_ME, headers=owner_headers)
        assert synchronized.status_code == 200
        assert synchronized.json()["organization_authority"]["source_revision"] == 2
        existing_workspace = client.get(_ONBOARDING, headers=owner_headers)
        assert existing_workspace.status_code == 200

        real_membership_clock = organization_authority._membership_now
        expired_at = synced_at + timedelta(seconds=source.max_event_age_seconds + 1)
        monkeypatch.setattr(organization_authority, "_membership_now", lambda: expired_at)
        expired = client.post(_ONBOARDING, headers=owner_headers)
        assert expired.status_code == 403
        assert expired.json()["code"] == "organization_membership_snapshot_stale"

        authority = second_app.state.runtime_organization_authority
        ownership = authority.get_ownership(tenant_id, cell.cell_id)
        assert ownership is not None
        assert (ownership.tenant_id, ownership.cell_id, ownership.owner) == (
            tenant_id,
            cell.cell_id,
            owner,
        )

        with sqlite3.connect(ledger_path) as connection:
            expired_head = connection.execute(
                "SELECT revision,payload_sha256 FROM organization_expired_snapshots "
                "WHERE tenant=? AND cell=? AND subject=?",
                (tenant_id, cell.cell_id, owner.effective_subject),
            ).fetchone()
        assert expired_head == (
            2,
            hashlib.sha256(synchronized_event.signature_payload()).hexdigest(),
        )

    latest_installation = OrganizationInstallation.model_validate_json(
        installation.model_dump_json()
    )
    latest_identity = latest_installation.bind_identity_provider(_base_identity_provider())
    third_app = _local_app(
        root=runtime_root,
        installation=latest_installation,
        identity=latest_identity,
        registry=registry,
        now=now,
    )
    with TestClient(third_app) as client:
        stale_after_restart = client.post(_ONBOARDING, headers=owner_headers)
        assert stale_after_restart.status_code == 403
        assert stale_after_restart.json()["code"] == "organization_membership_snapshot_stale"

        authority = third_app.state.runtime_organization_authority
        persisted_workspace = authority.get_ownership(tenant_id, cell.cell_id)
        assert persisted_workspace is not None
        assert persisted_workspace.owner == owner
        with sqlite3.connect(ledger_path) as connection:
            persisted_stale_head = connection.execute(
                "SELECT revision,payload_sha256 FROM organization_expired_snapshots "
                "WHERE tenant=? AND cell=? AND subject=?",
                (tenant_id, cell.cell_id, owner.effective_subject),
            ).fetchone()
        assert persisted_stale_head == (
            2,
            hashlib.sha256(synchronized_event.signature_payload()).hexdigest(),
        )

        # Clock correction cannot revive the exact head already recorded stale.
        monkeypatch.setattr(organization_authority, "_membership_now", real_membership_clock)
        corrected_clock = client.post(_ONBOARDING, headers=owner_headers)
        assert corrected_clock.status_code == 403
        assert corrected_clock.json()["code"] == "organization_membership_snapshot_stale"

        resync_event = OrganizationMembershipEvent(
            principal=owner,
            revision=3,
            state="active",
            group_ids=frozenset({"group/owners"}),
            event_at=datetime.now(UTC) - timedelta(seconds=1),
        )
        authority.apply_membership(
            SignedOrganizationMembership(
                event=resync_event,
                signature=membership_key.sign(resync_event.signature_payload()).hex(),
            )
        )
        resumed = client.post(_ONBOARDING, headers=owner_headers)
        assert resumed.status_code == 200
        current = client.get(_AUTH_ME, headers=owner_headers)
        assert current.status_code == 200
        assert current.json()["organization_authority"]["source_revision"] == 3
