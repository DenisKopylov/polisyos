"""Exercise the protected Fabric connector through the normal Runtime API."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    read_core_json_artifact,
    validate_core_model_json_artifact,
)
from polisyos.core.contracts import DataSnapshot
from polisyos.core.security import (
    CellRegistry,
    CellSpec,
    CellTier,
    SPIFFEIdentityProvider,
    TenantSpec,
)
from polisyos.core.security.authz import AuthzDecision, AuthzResult
from polisyos.fabric import PrivateSourceService
from polisyos.fabric.ingestion.private_source import PrivateSourceLocation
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
from polisyos.runtime.http.resource_binding import authorization_resource_digest_inputs
from polisyos.runtime.http.routes import private_sources
from polisyos.runtime.http.services.source_retirement import SourceRetirementService
from polisyos.runtime.http.step_up import StepUpClass, StepUpVerificationContext
from tests.unit.runtime.http.test_runtime_rego_authorization_parity import _opa_eval
from tests.unit.runtime.http.test_runtime_step_up_authz import (
    _jwt_step_up_verifier,
    _signed_step_up_token,
)

if TYPE_CHECKING:
    import pytest

    from polisyos.core.security.authz import AuthzInput


class _LocalPolicy:
    async def check(self, value: AuthzInput) -> AuthzResult:
        allowed = _opa_eval("data.polisyos.authz.decision.allow", input_value=value.to_opa_input())
        return AuthzResult(
            decision=AuthzDecision.ALLOW if allowed else AuthzDecision.DENY,
            policy="polisyos/authz/decision",
            reasons=() if allowed else ("LOCAL_REGO_DENY",),
        )


def _signed_materialization(
    body: dict[str, Any],
    *,
    subject: str,
    tenant_id: str,
    now: datetime,
    assertion_id: str,
) -> tuple[bytes, str]:
    def canonical(value: object) -> bytes:
        return json.dumps(value, separators=(",", ":"), sort_keys=True).encode()

    def digest(value: bytes) -> str:
        return "sha256:" + hashlib.sha256(value).hexdigest()

    payload = canonical(body)
    resource = "runtime.fabric.private_source.materialize"
    authority = "request_bound"
    permission = "evidence.acquire"
    body_sha256 = digest(payload)
    resource_sha256 = digest(
        canonical(
            authorization_resource_digest_inputs(
                permission=permission,
                resource_kind=resource,
                authority=authority,
                tenant_id=None,
                body_sha256=body_sha256,
                query_sha256=digest(b""),
                selectors=tuple((name, canonical(value).decode()) for name, value in body.items()),
                resolved_context=None,
            )
        )
    )
    context = StepUpVerificationContext(
        subject=subject,
        tenant_id=tenant_id,
        method="POST",
        route_path="/api/v1/fabric/private-sources/materialize",
        permission=permission,
        resource_id=f"urn:polisyos:runtime-authorization-resource:v1:{resource_sha256}",
        resource_digest=resource_sha256,
        resource_kind=f"{resource}.{authority}",
        binding_authority=authority,
        body_sha256=body_sha256,
        step_up_class=StepUpClass.ACQUISITION_APPROVAL,
        scorecard_ref=None,
        scorecard_sha256=None,
    )
    assertion = _signed_step_up_token(
        context,
        issued_at=int(now.timestamp()) - 1,
        expires_at=int(now.timestamp()) + 120,
        assertion_id=assertion_id,
    )
    return payload, assertion


def test_private_source_runtime_admits_only_current_effects_and_fences_discovery(
    runtime_api_env: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    monkeypatch.setenv("POLISYOS_ENABLE_DEV_FIXTURE_IDENTITY", "0")
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    tenant = runtime_api_env["tenant_a"]
    cell = CellSpec(tier=CellTier.SHARED, region="us-gov-west-1", max_tenants=50)
    registry = CellRegistry()
    registry.register_cell(cell)
    registry.register_tenant(
        TenantSpec(tenant_id=tenant, name="authorized-recipient", region=cell.region), cell.cell_id
    )

    issuer, audience, kid = "https://recipient.test/oidc", "polisyos-web", "recipient-key"
    login_key = Ed25519PrivateKey.generate()
    provider = SPIFFEIdentityProvider(
        keycloak_issuer_url=issuer,
        keycloak_jwks_uri=f"{issuer}/jwks",
        expected_audience=audience,
        allowed_jwt_kids=frozenset({kid}),
    )
    monkeypatch.setattr(
        provider,
        "_get_jwks_client",
        lambda _: SimpleNamespace(
            get_signing_key_from_jwt=lambda _: SimpleNamespace(key=login_key.public_key())
        ),
    )
    now = datetime.now(UTC)

    def headers(subject: str, suffix: str) -> dict[str, str]:
        bearer = jwt.encode(
            {
                "iss": issuer,
                "aud": audience,
                "sub": subject,
                "tenant_id": tenant,
                "cell_id": cell.cell_id,
                "realm_access": {"roles": ["polisyos_analyst"]},
                "amr": ["webauthn"],
                "jti": f"training-recipient-{suffix}",
                "iat": now - timedelta(seconds=1),
                "exp": now + timedelta(minutes=20),
            },
            login_key,
            algorithm="EdDSA",
            headers={"kid": kid},
        )
        return {"Authorization": f"Bearer {bearer}", "Idempotency-Key": f"local-source-{suffix}"}

    folder = tmp_path / "approved-holder-folder"
    folder.mkdir()
    file = folder / "approved.csv"
    file.write_text("day,amount,note\n2026-09-01,17,holder-only\n2026-09-02,19,holder-only\n")
    digest = "sha256:" + hashlib.sha256(file.read_bytes()).hexdigest()
    holder = SourceHolder(
        issuer_id="holding-institution", tenant_id="holder", cell_id="holder-cell"
    )
    holder_key = Ed25519PrivateKey.generate()
    rights = SourceRightsJournal(
        tmp_path / "source-rights.sqlite",
        holder_keys={holder: holder_key.public_key().public_bytes_raw()},
    )
    location = PrivateSourceLocation(
        approved_folder=folder,
        relative_file=Path(file.name),
        holder=holder,
        source_id="closed-budget",
        storage_profile="recipient-projection",
        date_column="day",
        value_column="amount",
    )
    grant = SourceUseGrant(
        grant_id="approved",
        source_id=location.source_id,
        source_sha256=digest,
        purpose="local-review",
        audience="research-desk",
        window=SourceDateWindow(start=date(2026, 9, 1), end=date(2026, 9, 1)),
        holder=holder,
        recipient=SourceRecipient(tenant_id=tenant, cell_id=cell.cell_id, subject="recipient"),
        effects=("discover", "read", "store", "derive", "release"),
        rights_revision=1,
        legal_profile="training-permission",
        storage_profile=location.storage_profile,
        issued_at=now - timedelta(minutes=1),
        effective_at=now - timedelta(seconds=1),
        expires_at=now + timedelta(minutes=20),
    )

    def issue(selected: SourceUseGrant) -> str:
        signature = holder_key.sign(selected.signature_payload()).hex()
        return rights.issue(SignedSourceUseGrant(grant=selected, signature=signature))

    event_sha256 = issue(grant)
    issue(grant.model_copy(update={"grant_id": "discovery-only", "effects": ("discover",)}))
    cas_root = Path(runtime_api_env["cas_root"])
    config = runtime_api_env["app"].state.runtime_container.config
    app = create_runtime_api_app(
        cas_root=cas_root,
        core_runs_root=cas_root / "runs",
        enable_security_middlewares=True,
        identity_provider=provider,
        cell_registry=registry,
        opa_client=_LocalPolicy(),
        step_up_verifier=_jwt_step_up_verifier(now=int(now.timestamp())),
        private_source_service=PrivateSourceService(rights, (location,)),
        source_retirement=SourceRetirementService(
            cas=FileSystemCAS(cas_root),
            rights=rights,
            served_scopes=frozenset({(tenant, cell.cell_id)}),
            use_purpose=grant.purpose,
            use_audience=grant.audience,
        ),
        repo_root=config.repo_root,
        catalog_source_selection=config.catalog_source_selection,
    )

    body = grant.model_dump(
        mode="json",
        include={"grant_id", "source_id", "source_sha256", "window", "purpose", "audience"},
    )
    prefix = "/api/v1/fabric/private-sources"
    with TestClient(app) as client:

        def materialize(selection: dict[str, Any], suffix: str):
            content, assertion = _signed_materialization(
                selection, subject="recipient", tenant_id=tenant, now=now, assertion_id=suffix
            )
            request_headers = {
                **headers("recipient", suffix),
                "X-PolicyOS-Step-Up": assertion,
                "Content-Type": "application/json",
            }
            return client.post(f"{prefix}/materialize", content=content, headers=request_headers)

        found = client.post(f"{prefix}/discover", json=body, headers=headers("recipient", "find"))
        assert found.status_code == 200, found.text
        assert found.json()["request"]["source_sha256"] == digest
        assert "holder-only" not in found.text and str(folder) not in found.text
        unconfirmed = client.post(
            f"{prefix}/materialize", json=body, headers=headers("recipient", "no-step-up")
        )
        assert unconfirmed.status_code == 403 and unconfirmed.json()["code"] == "step_up_required"
        denied = materialize({**body, "grant_id": "discovery-only"}, "no-materialize")
        assert denied.status_code == 403, denied.text
        alternative_path = denied.json()["extensions"]["alternative_path"]
        assert alternative_path == f"{prefix}/discover"
        alternative = client.post(
            alternative_path,
            json={**body, "grant_id": "discovery-only"},
            headers=headers("recipient", "partial-access"),
        )
        assert alternative.status_code == 200, alternative.text
        wrong_actor = client.post(
            f"{prefix}/discover", json=body, headers=headers("sibling", "wrong-recipient")
        )
        assert wrong_actor.status_code == 403, wrong_actor.text

        materialized = materialize(body, "materialize")
        assert materialized.status_code == 200, materialized.text
        ref = ArtifactRef.model_validate(materialized.json())
        assert ref.manifest_profile_sha256 is not None
        reader = FileSystemCAS(
            cas_root, tenant_id=tenant, cell_id=cell.cell_id, ownership_enforced=True
        )
        snapshot = validate_core_model_json_artifact(DataSnapshot, reader, ref)
        assert snapshot.stats["row_count"] == 1
        assert snapshot.data_ref is not None
        assert read_core_json_artifact(reader, snapshot.data_ref).value["rows"] == [
            {"observation_date": date(2026, 9, 1), "value": 17}
        ]

        original_mark = private_sources.mark_source_use_delivery

        def revoke_after_preparing(request, *, admit) -> None:
            original_mark(request, admit=admit)
            revocation = SourceUseRevocation(
                grant_id=grant.grant_id,
                grant_event_sha256=event_sha256,
                holder=holder,
                rights_revision=2,
                reason="training-revocation",
                issued_at=datetime.now(UTC),
            )
            signature = holder_key.sign(revocation.signature_payload()).hex()
            rights.revoke(SignedSourceUseRevocation(revocation=revocation, signature=signature))

        monkeypatch.setattr(private_sources, "mark_source_use_delivery", revoke_after_preparing)
        held = client.post(f"{prefix}/discover", json=body, headers=headers("recipient", "revoked"))
        assert held.status_code == 403, held.text
        assert "files.tabular" not in held.text and digest not in held.text
