"""Exercise source continuity for the ordinary candidate paper surfaces."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from polisyos.core.artifacts import ArtifactRef, FileSystemCAS, validate_core_model_json_artifact
from polisyos.core.contracts import DataSnapshot
from polisyos.core.security import (
    AccessScope,
    CellRegistry,
    CellSpec,
    CellTier,
    SPIFFEIdentityProvider,
    TenantSpec,
)
from polisyos.fabric.ingestion.source_rights import (
    SignedSourceUseGrant,
    SignedSourceUseRevocation,
    SourceDateWindow,
    SourceHolder,
    SourceRecipient,
    SourceRightsJournal,
    SourceUseGrant,
    SourceUseRevocation,
)
from polisyos.runtime.http.app import create_runtime_api_app
from polisyos.runtime.http.services.run_paper_contracts import RunPaperSourceError
from polisyos.runtime.http.services.run_paper_projection import RunPaperProjectionService
from polisyos.runtime.http.services.source_retirement import SourceRetirementService
from tests.unit.runtime.http.test_runtime_api_authz import _AllowOPA

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from polisyos.core.security.identity import UserIdentityClaims


def assert_capacity_paper_checks_current_source_rights(
    fixture_env: Mapping[str, Any],
    *,
    reader_claims: UserIdentityClaims,
    ledger_path: Path,
    snapshot_ref: ArtifactRef,
    paper: Mapping[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Read the same candidate under current and revoked grants, retaining its bytes."""
    scope = AccessScope.from_user_claims(reader_claims)
    assert scope.cell_id is not None and scope.user_sub is not None
    store = FileSystemCAS(fixture_env["cas_root"])
    holder = SourceHolder(issuer_id="qa-ledger-owner", tenant_id="holder", cell_id="holder-cell")
    signer = Ed25519PrivateKey.generate()
    rights = SourceRightsJournal(
        ledger_path.parent / "candidate-paper-rights.sqlite3",
        holder_keys={holder: signer.public_key().public_bytes_raw()},
    )
    now = datetime.now(UTC)
    grant = SourceUseGrant(
        grant_id="weekly-qa-paper-reader",
        source_id="weekly-qa-ledger",
        source_sha256="sha256:" + sha256(ledger_path.read_bytes()).hexdigest(),
        purpose="capacity-review",
        audience="authorized-reviewers",
        window=SourceDateWindow(start=date(2026, 11, 20), end=date(2026, 11, 22)),
        holder=holder,
        recipient=SourceRecipient(
            tenant_id=scope.tenant_id, cell_id=scope.cell_id, subject=scope.user_sub
        ),
        effects=("store", "release"),
        rights_revision=1,
        legal_profile="local-synthetic-grant",
        storage_profile="local-candidate-store",
        issued_at=now - timedelta(seconds=2),
        effective_at=now - timedelta(seconds=1),
        expires_at=now + timedelta(minutes=15),
    )
    event = rights.issue(
        SignedSourceUseGrant(grant=grant, signature=signer.sign(grant.signature_payload()).hex())
    )
    rights.bind_artifacts(scope, grant, (snapshot_ref,))
    policy = SourceRetirementService(
        cas=store,
        rights=rights,
        served_scopes=frozenset({(scope.tenant_id, scope.cell_id)}),
        use_purpose=grant.purpose,
        use_audience=grant.audience,
    )
    handoff_ref = ArtifactRef.model_validate(paper["case_record"]["capacity_handoff_ref"])
    assert policy.dependencies_for(handoff_ref, scope=scope) == (grant.grant_id,)
    run_id = paper["run"]["run_id"]
    native_paper = RunPaperProjectionService(
        store=store.for_tenant(scope.tenant_id, scope.cell_id),
        core_runs_root=store.root / "runs",
        tenant_id=scope.tenant_id,
    )
    with pytest.raises(RunPaperSourceError, match="requires current source delivery admission"):
        native_paper.get(run_id)
    assert native_paper.resolve(run_id) is None

    cell = CellSpec(cell_id=scope.cell_id, tier=CellTier.SHARED, region="us-gov-west-1")
    cells = CellRegistry()
    cells.register_cell(cell)
    cells.register_tenant(
        TenantSpec(tenant_id=scope.tenant_id, name="capacity reviewer", region=cell.region),
        cell.cell_id,
    )
    issuer, audience, key_id = "https://capacity-reader.test/oidc", "polisyos-web", "capacity-login"
    login_key = Ed25519PrivateKey.generate()
    provider = SPIFFEIdentityProvider(
        keycloak_issuer_url=issuer,
        keycloak_jwks_uri=f"{issuer}/jwks",
        expected_audience=audience,
        allowed_jwt_kids=frozenset({key_id}),
    )
    monkeypatch.setattr(
        provider,
        "_get_jwks_client",
        lambda _: SimpleNamespace(
            get_signing_key_from_jwt=lambda _: SimpleNamespace(key=login_key.public_key())
        ),
    )
    bearer = jwt.encode(
        {
            "iss": issuer,
            "aud": audience,
            "sub": scope.user_sub,
            "tenant_id": scope.tenant_id,
            "cell_id": scope.cell_id,
            "realm_access": {"roles": ["polisyos_analyst"]},
            "amr": ["webauthn"],
            "jti": "capacity-paper-source-rights",
            "iat": now - timedelta(seconds=2),
            "exp": now + timedelta(minutes=15),
        },
        login_key,
        algorithm="EdDSA",
        headers={"kid": key_id},
    )
    author_config = fixture_env["app"].state.runtime_container.config
    app = create_runtime_api_app(
        cas_root=store.root,
        core_runs_root=store.root / "runs",
        allow_fixture_identity=False,
        enable_security_middlewares=True,
        authz_enforce=True,
        identity_provider=provider,
        cell_registry=cells,
        opa_client=_AllowOPA(),
        catalog_source_selection=author_config.catalog_source_selection,
        repo_root=author_config.repo_root,
        source_retirement=policy,
    )
    with TestClient(app, headers={"Authorization": f"Bearer {bearer}"}) as client:
        endpoints = tuple(
            f"/api/v1/runs/{run_id}/{surface}" for surface in ("paper", "case-inspection")
        )
        for endpoint in endpoints:
            served = client.get(endpoint, params=paper["replay_pins"])
            assert served.status_code == 200, served.text
            assert served.headers["Cache-Control"] == "no-store"
            assert served.json() == paper

        scoped_cas = store.for_tenant(scope.tenant_id, scope.cell_id)
        snapshot = validate_core_model_json_artifact(DataSnapshot, scoped_cas, snapshot_ref)
        refs = (handoff_ref, snapshot_ref, snapshot.data_ref)
        original_bytes = tuple(scoped_cas.get_bytes(ref) for ref in refs)
        revocation = SourceUseRevocation(
            grant_id=grant.grant_id,
            grant_event_sha256=event,
            holder=holder,
            rights_revision=2,
            reason="synthetic-holder-withdrew-delivery",
            issued_at=datetime.now(UTC),
        )
        rights.revoke(
            SignedSourceUseRevocation(
                revocation=revocation, signature=signer.sign(revocation.signature_payload()).hex()
            )
        )
        assert rights.current_head(grant.grant_id).status == "revoked"
        assert tuple(scoped_cas.get_bytes(ref) for ref in refs) == original_bytes
        for endpoint in endpoints:
            denied = client.get(endpoint, params=paper["replay_pins"])
            assert denied.status_code == 403, denied.text
            assert denied.json()["code"] == "artifact_source_delivery_refused"
            assert "case_record" not in denied.json()
