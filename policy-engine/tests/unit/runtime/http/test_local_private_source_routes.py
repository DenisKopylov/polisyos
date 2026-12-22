"""Exercise the protected Fabric connector through the normal Runtime API."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    PutOptions,
    read_core_json_artifact,
    validate_core_model_json_artifact,
)
from polisyos.core.contracts import DataSnapshot
from polisyos.core.run.context import RunContext
from polisyos.core.security import (
    AccessScope,
    CellRegistry,
    CellSpec,
    CellTier,
    DelegationTokenManager,
    PIIAccessLevel,
    PolicyOSRole,
    SPIFFEIdentityProvider,
    TenantSpec,
    tenant_scope,
)
from polisyos.core.security.authz import AuthzDecision, AuthzResult
from polisyos.fabric import PrivateSourceService
from polisyos.fabric.docs import DocSourceSpec
from polisyos.fabric.docs.library import (
    DocumentTransport,
    begin_document_capture,
    current_document_ref,
    persist_http_document,
)
from polisyos.fabric.ingestion.private_source import PrivateSourceLocation
from polisyos.fabric.ingestion.source_rights import (
    SignedSourceUseGrant,
    SignedSourceUseRevocation,
    SourceDateWindow,
    SourceHolder,
    SourceRecipient,
    SourceRightsJournal,
    SourceUseGrant,
    SourceUseRequest,
    SourceUseRevocation,
)
from polisyos.runtime.http.app import create_runtime_api_app
from polisyos.runtime.http.resource_binding import authorization_resource_digest_inputs
from polisyos.runtime.http.routes import private_sources
from polisyos.runtime.http.routes.source_search import SourceSearchProfile
from polisyos.runtime.http.services.control_worker import ControlWorker
from polisyos.runtime.http.services.open_source_search import OpenSourceCandidate
from polisyos.runtime.http.services.source_retirement import (
    SourceDeliveryRefusedError,
    SourceRetirementService,
)
from polisyos.runtime.http.step_up import StepUpClass, StepUpVerificationContext
from tests._helpers.candidate_cycle_source_profile import build_isolated_candidate_catalog
from tests._helpers.runtime_http import _finalize_fixture_run
from tests._helpers.service_identity import client_certificate, with_client_certificate
from tests.unit.runtime.http.test_runtime_rego_authorization_parity import _opa_eval
from tests.unit.runtime.http.test_runtime_step_up_authz import (
    _jwt_step_up_verifier,
    _signed_step_up_token,
)

if TYPE_CHECKING:
    from polisyos.core.security.authz import AuthzInput

_OPEN_BUDGET_SOURCE = "training-open-budget-summary"


class _LocalPolicy:
    def __init__(self) -> None:
        self.inputs: list[AuthzInput] = []

    async def check(self, value: AuthzInput) -> AuthzResult:
        self.inputs.append(value)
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
) -> tuple[bytes, str, str]:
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
    return payload, assertion, context.resource_id


def _open_budget_profile(
    path: Path, *, tenant_id: str, cell_id: str, now: datetime
) -> tuple[SourceSearchProfile, ArtifactRef]:
    """Register an independent open training document with the native library owner."""
    library = FileSystemCAS(path / "open-document-library")
    url = "https://training.example/open-budget/2026-10"
    content = b"Synthetic teaching dataset. Municipal aggregate for October 2026: 90 units."
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        captured = persist_http_document(
            cas=library,
            fact_log_root=path / "open-document-events",
            source=DocSourceSpec(canonical_url=url, license="CC0-1.0", retrieved_at=now),
            mime="text/plain",
            raw_bytes=content,
            transport=DocumentTransport(
                requested_url=url,
                final_url=url,
                redirect_chain=(),
                status_code=200,
                content_type="text/plain",
                retrieved_at=now,
                byte_size=len(content),
                max_bytes=4096,
            ),
            attempt=begin_document_capture(library, url),
        )

    def source_lookup(scope: AccessScope, source_id: str) -> OpenSourceCandidate | None:
        if (scope.tenant_id, scope.cell_id) != (
            tenant_id,
            cell_id,
        ) or source_id != _OPEN_BUDGET_SOURCE:
            return None
        current_ref = current_document_ref(library, url)
        if current_ref is None:
            return None
        return OpenSourceCandidate(
            source_id=source_id,
            title="Open municipal budget training summary",
            reason="exact_open_document_library_binding",
            url=url,
            source_ref=current_ref,
        )

    profile = SourceSearchProfile(
        scopes=frozenset({(tenant_id, cell_id)}),
        public_grants=(),
        source_lookup=source_lookup,
        enabled_external_families=(),
    )
    return profile, captured.representation_ref


def test_private_source_runtime_admits_only_current_effects_and_fences_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pytestconfig: pytest.Config
) -> None:
    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    monkeypatch.setenv("POLISYOS_ENABLE_DEV_FIXTURE_IDENTITY", "0")
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    monkeypatch.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("POLISYOS_CONTROL_SQLITE_PATH", str(tmp_path / "source-jobs.sqlite3"))
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    tenant = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    second_tenant = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    cell = CellSpec(tier=CellTier.SHARED, region="us-gov-west-1", max_tenants=50)
    service_spiffe_id = f"spiffe://polisyos.io/cell/{cell.cell_id}/svc/runtime"
    peer_spiffe_id = f"spiffe://polisyos.io/cell/{cell.cell_id}/svc/analysis"
    unknown_peer_spiffe_id = f"spiffe://polisyos.io/cell/{cell.cell_id}/svc/unrecognized"
    peer_certificate = client_certificate(peer_spiffe_id)
    unknown_peer_certificate = client_certificate(unknown_peer_spiffe_id)
    monkeypatch.setenv("POLISYOS_SERVICE_SPIFFE_ID", service_spiffe_id)
    registry = CellRegistry()
    registry.register_cell(cell)
    registry.register_tenant(
        TenantSpec(tenant_id=tenant, name="authorized-recipient", region=cell.region), cell.cell_id
    )
    registry.register_tenant(
        TenantSpec(tenant_id=second_tenant, name="second-recipient", region=cell.region),
        cell.cell_id,
    )

    issuer, audience, kid = "https://recipient.test/oidc", "polisyos-web", "recipient-key"
    login_key = Ed25519PrivateKey.generate()
    provider = SPIFFEIdentityProvider(
        keycloak_issuer_url=issuer,
        keycloak_jwks_uri=f"{issuer}/jwks",
        expected_audience=audience,
        allowed_jwt_kids=frozenset({kid}),
        trusted_peer_certificates={peer_spiffe_id: peer_certificate},
    )
    monkeypatch.setattr(
        provider,
        "_get_jwks_client",
        lambda _: SimpleNamespace(
            get_signing_key_from_jwt=lambda _: SimpleNamespace(key=login_key.public_key())
        ),
    )
    now = datetime.now(UTC)

    def headers(
        subject: str, suffix: str, *, tenant_id: str = tenant, role: str = "polisyos_analyst"
    ) -> dict[str, str]:
        bearer = jwt.encode(
            {
                "iss": issuer,
                "aud": audience,
                "sub": subject,
                "tenant_id": tenant_id,
                "cell_id": cell.cell_id,
                "realm_access": {"roles": [role]},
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
    second_file = folder / "follow-up.jsonl"
    second_file.write_text(
        '{"day":"2026-10-03","amount":31,"note":"follow-up-private"}\n'
        '{"day":"2026-10-04","amount":41,"note":"outside-approved-window"}\n'
    )
    second_location = replace(
        location, relative_file=Path(second_file.name), source_id="closed-budget-followup"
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
    second_grant = grant.model_copy(
        update={
            "grant_id": "follow-up-release",
            "source_id": second_location.source_id,
            "source_sha256": "sha256:" + hashlib.sha256(second_file.read_bytes()).hexdigest(),
            "window": SourceDateWindow(start=date(2026, 10, 3), end=date(2026, 10, 3)),
            "recipient": SourceRecipient(
                tenant_id=second_tenant, cell_id=cell.cell_id, subject="second-recipient"
            ),
        }
    )
    issue(second_grant)
    follow_up_discovery = second_grant.model_copy(
        update={
            "grant_id": "follow-up-discovery",
            "recipient": grant.recipient,
            "effects": ("discover",),
        }
    )
    issue(follow_up_discovery)
    cas_root = tmp_path / "runtime-cas"
    catalog_source_selection = build_isolated_candidate_catalog(tmp_path)
    open_search_profile, open_ref = _open_budget_profile(
        tmp_path, tenant_id=tenant, cell_id=cell.cell_id, now=now
    )
    retirement = SourceRetirementService(
        cas=FileSystemCAS(cas_root),
        rights=rights,
        served_scopes=frozenset({(tenant, cell.cell_id), (second_tenant, cell.cell_id)}),
        use_purpose=grant.purpose,
        use_audience=grant.audience,
    )
    source = PrivateSourceService(rights, (location, second_location))
    opa_policy = _LocalPolicy()
    delegation_manager = DelegationTokenManager(
        signing_key="local-private-source-service-delegation-test-key"
    )
    app = create_runtime_api_app(
        cas_root=cas_root,
        core_runs_root=cas_root / "runs",
        enable_security_middlewares=True,
        identity_provider=provider,
        cell_registry=registry,
        opa_client=opa_policy,
        delegation_manager=delegation_manager,
        trusted_delegators=frozenset({peer_spiffe_id}),
        service_spiffe_id=service_spiffe_id,
        step_up_verifier=_jwt_step_up_verifier(now=int(now.timestamp())),
        private_source_service=source,
        source_retirement=retirement,
        source_search=open_search_profile,
        repo_root=pytestconfig.rootpath,
        catalog_source_selection=catalog_source_selection,
    )

    def request_for(grant: SourceUseGrant) -> dict[str, Any]:
        return grant.model_dump(
            mode="json",
            include={"grant_id", "source_id", "source_sha256", "window", "purpose", "audience"},
        )

    body = request_for(grant)
    prefix = "/api/v1/fabric/private-sources"
    with TestClient(app) as client:

        def materialize(
            selection: dict[str, Any],
            suffix: str,
            *,
            subject: str = "recipient",
            tenant_id: str = tenant,
            delegated: bool = False,
        ):
            content, assertion, materialize_resource = _signed_materialization(
                selection, subject=subject, tenant_id=tenant_id, now=now, assertion_id=suffix
            )
            request_headers = {
                **headers(subject, suffix, tenant_id=tenant_id),
                "X-PolicyOS-Step-Up": assertion,
                "Content-Type": "application/json",
            }
            if not delegated:
                return client.post(
                    f"{prefix}/materialize", content=content, headers=request_headers
                )
            request_headers["l5d-client-id"] = peer_spiffe_id
            request_headers["X-PolicyOS-Context"] = issue_service_context(
                service_scope,
                operation=f"POST {prefix}/materialize",
                bound_resource_id=materialize_resource,
                bound_grant=selection["grant_id"],
            )
            transport = TestClient(
                with_client_certificate(app, peer_certificate), base_url="https://testserver"
            )
            try:
                return transport.post(
                    f"{prefix}/materialize", content=content, headers=request_headers
                )
            finally:
                transport.close()

        ordinary_headers = {**headers("recipient", "find"), "X-Request-ID": "source-read-success"}
        assert "X-PolicyOS-Context" not in ordinary_headers
        assert "l5d-client-id" not in {name.lower() for name in ordinary_headers}
        found = client.post(f"{prefix}/discover", json=body, headers=ordinary_headers)
        assert found.status_code == 200, found.text
        assert found.json()["request"]["source_sha256"] == digest
        assert "holder-only" not in found.text and str(folder) not in found.text

        ordinary_opa_input = opa_policy.inputs[-1]
        assert ordinary_opa_input.request_method == "POST"
        assert ordinary_opa_input.request_path == f"{prefix}/discover"
        resource_id = ordinary_opa_input.resource_artifact_id
        assert resource_id
        assert ordinary_opa_input.identity_tenant_id == tenant
        assert ordinary_opa_input.identity_cell_id == cell.cell_id
        assert ordinary_opa_input.identity_sub == grant.recipient.subject

        service_scope = AccessScope(
            tenant_id=ordinary_opa_input.identity_tenant_id,
            cell_id=ordinary_opa_input.identity_cell_id,
            principal_type=ordinary_opa_input.identity_principal_type,
            user_sub=ordinary_opa_input.identity_sub,
            roles=frozenset(PolicyOSRole(role) for role in ordinary_opa_input.identity_roles),
            max_pii_tier=PIIAccessLevel.HIGH,
            mfa_verified=ordinary_opa_input.identity_mfa_verified,
            spiffe_id=ordinary_opa_input.identity_spiffe_id,
        )
        assert service_scope.roles == frozenset({PolicyOSRole.ANALYST})

        def issue_service_context(
            scope: AccessScope,
            *,
            bound_resource_id: str = resource_id,
            bound_purpose: str = grant.purpose,
            bound_grant: str = grant.grant_id,
            operation: str = f"POST {prefix}/discover",
        ) -> str:
            return delegation_manager.issue_token(
                scope=scope,
                issuer=peer_spiffe_id,
                audience=service_spiffe_id,
                operation=operation,
                resource_id=bound_resource_id,
                purpose=bound_purpose,
                grant_id=bound_grant,
            )

        owner_calls: list[tuple[AccessScope, SourceUseRequest]] = []
        original_inspect = source.inspect

        async def record_owner_call(scope: AccessScope, selection: SourceUseRequest) -> Any:
            owner_calls.append((scope, selection))
            return await original_inspect(scope, selection)

        monkeypatch.setattr(source, "inspect", record_owner_call)

        def service_discover(
            token: str | None,
            *,
            certificate_pem: str = peer_certificate,
            tenant_header: str = tenant,
        ):
            transport = TestClient(
                with_client_certificate(app, certificate_pem),
                base_url="https://testserver",
            )
            service_headers = {
                **headers("recipient", "delegated-discovery"),
                "X-Tenant-ID": tenant_header,
                "l5d-client-id": peer_spiffe_id,
            }
            if token is not None:
                service_headers["X-PolicyOS-Context"] = token
            try:
                return transport.post(f"{prefix}/discover", json=body, headers=service_headers)
            finally:
                transport.close()

        approved_token = issue_service_context(service_scope)
        approved = service_discover(approved_token)
        assert approved.status_code == 200, approved.text
        assert approved.json()["request"] == body
        assert approved.json()["grant_event_sha256"] == event_sha256
        assert len(owner_calls) == 1
        assert owner_calls[0][1].grant_id == grant.grant_id

        approved_opa_input = opa_policy.inputs[-1]
        assert approved_opa_input.peer_spiffe_id == peer_spiffe_id
        assert approved_opa_input.identity_tenant_id == tenant
        assert approved_opa_input.identity_cell_id == cell.cell_id
        assert approved_opa_input.identity_sub == grant.recipient.subject
        assert approved_opa_input.identity_roles == ordinary_opa_input.identity_roles
        assert approved_opa_input.resource_artifact_id == resource_id

        unknown_certificate = service_discover(
            approved_token, certificate_pem=unknown_peer_certificate
        )
        missing_delegation = service_discover(None)
        wrong_tenant_scope = replace(service_scope, tenant_id=second_tenant)
        wrong_tenant = service_discover(issue_service_context(wrong_tenant_scope))
        changed_resource = service_discover(
            issue_service_context(service_scope, bound_resource_id=f"{resource_id}:changed")
        )
        wrong_purpose = service_discover(
            issue_service_context(service_scope, bound_purpose="different-purpose")
        )
        wrong_grant = service_discover(
            issue_service_context(service_scope, bound_grant="not-this-grant")
        )
        wrong_operation = service_discover(
            issue_service_context(service_scope, operation=f"POST {prefix}/materialize")
        )
        denied_service_cases = {
            "wrong_grant": (wrong_grant, "delegation_scope_mismatch"),
            "wrong_operation": (wrong_operation, "delegation_scope_mismatch"),
            "unrecognized_certificate": (unknown_certificate, "service_identity_unverified"),
            "missing_delegation": (missing_delegation, "missing_delegation"),
            "wrong_tenant": (wrong_tenant, "delegation_tenant_mismatch"),
            "changed_resource": (changed_resource, "delegation_scope_mismatch"),
            "wrong_purpose": (wrong_purpose, "delegation_scope_mismatch"),
        }
        for response, expected_reason in denied_service_cases.values():
            assert response.status_code in {401, 403}, response.text
            assert response.json()["code"] == expected_reason, response.text
            assert digest not in response.text and "holder-only" not in response.text
        assert len(owner_calls) == 1, owner_calls
        monkeypatch.setattr(source, "inspect", original_inspect)

        service_observations = {
            "approved": {
                "status_code": approved.status_code,
                "resource_id": resource_id,
                "identity_tenant_id": approved_opa_input.identity_tenant_id,
                "identity_cell_id": approved_opa_input.identity_cell_id,
                "identity_subject": approved_opa_input.identity_sub,
                "identity_roles": sorted(approved_opa_input.identity_roles),
                "peer_spiffe_id": approved_opa_input.peer_spiffe_id,
                "owner_calls": len(owner_calls),
            },
            **{
                name: {"status_code": response.status_code, "reason": reason}
                for name, (response, reason) in denied_service_cases.items()
            },
        }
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
            f"{prefix}/discover",
            json=body,
            headers={
                **headers("sibling", "wrong-recipient"),
                "X-Request-ID": "source-read-refused",
            },
        )
        assert wrong_actor.status_code == 403, wrong_actor.text
        source_outcomes = [
            row
            for row in app.state.runtime_container.runtime_access_audit.scan_read_only().entries
            if row.get("resource_kind") == "runtime.fabric.source_delivery"
            and row.get("request_id") in {"source-read-success", "source-read-refused"}
        ]
        assert [(row["request_id"], row["outcome"]) for row in source_outcomes] == [
            ("source-read-success", "success"),
            ("source-read-refused", "source_grant_denied"),
        ]
        assert {row["tenant_id"] for row in source_outcomes} == {tenant}
        assert {row["metadata"]["cell_id"] for row in source_outcomes} == {cell.cell_id}
        assert {row["metadata"]["requested_source_sha256"] for row in source_outcomes} == {
            grant.source_sha256
        }
        assert source_outcomes[0]["metadata"]["source_sha256"] == grant.source_sha256
        assert source_outcomes[1]["metadata"]["source_sha256"] is None
        assert source_outcomes[1]["resource_id"] == "unverified"
        assert source_outcomes[1]["metadata"]["reason"] == "source_grant_recipient_mismatch"
        accepted_use = source_outcomes[0]["metadata"]
        assert accepted_use["rights_revision"] == grant.rights_revision
        assert (
            accepted_use["grant_event_sha256"]
            == rights.current_head(grant.grant_id).grant_event_sha256
        )
        assert (
            accepted_use["purpose"] == grant.purpose and accepted_use["audience"] == grant.audience
        )
        assert accepted_use["issuer"] == grant.holder.issuer_id
        assert source_outcomes[1]["metadata"]["grant_event_sha256"] is None
        assert "follow-up-private" not in json.dumps(source_outcomes)

        trail = app.state.runtime_container.runtime_access_audit
        save = trail.append

        def fail_release(entry: dict[str, Any]) -> None:
            if entry["resource_kind"] == "runtime.fabric.source_release":
                raise OSError("release log unavailable")
            save(entry)

        with monkeypatch.context() as broken:
            broken.setattr(trail, "append", fail_release)
            withheld = client.post(
                f"{prefix}/discover",
                json=body,
                headers={
                    **headers("recipient", "no-release-log"),
                    "X-Request-ID": "source-audit-down",
                },
            )
        assert withheld.status_code == 503 and digest not in withheld.text
        mismatched = client.post(
            f"{prefix}/discover",
            json={**body, "purpose": "outside-profile"},
            headers={
                **headers("recipient", "wrong-profile"),
                "X-Request-ID": "source-profile-refusal",
            },
        )
        assert mismatched.status_code == 403

        # Only the final time check sees the expiry, after the response headers.
        class AtEndOfGrant:
            @staticmethod
            def now(zone: object) -> datetime:
                assert zone is UTC
                return grant.expires_at

        with monkeypatch.context() as delayed:
            delayed.setattr(private_sources, "datetime", AtEndOfGrant)
            expired_body = client.post(
                f"{prefix}/discover",
                json=body,
                headers={
                    **headers("recipient", "late-expiry"),
                    "X-Request-ID": "source-grant-expired",
                },
            )
        assert expired_body.status_code == 200 and expired_body.content == b""
        results = [
            (row["request_id"], row["outcome"], row["metadata"]["reason"])
            for row in trail.scan_read_only().entries
            if row.get("resource_kind") == "runtime.fabric.source_delivery"
            and row.get("request_id")
            in {"source-audit-down", "source-profile-refusal", "source-grant-expired"}
        ]
        assert results == [
            ("source-audit-down", "delivery_withheld", "source_release_audit_unavailable"),
            ("source-profile-refusal", "profile_denied", "source_use_profile_mismatch"),
            ("source-grant-expired", "source_grant_denied", "source_grant_expired"),
        ]

        delegated_denied = materialize(
            {**body, "grant_id": "discovery-only"}, "delegated-denied", delegated=True
        )
        assert delegated_denied.status_code == 403, delegated_denied.text
        assert delegated_denied.json()["extensions"]["alternative_path"] == f"{prefix}/discover"
        materialized = materialize(body, "materialize", delegated=True)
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

        second_body = request_for(second_grant)
        discovered_second = client.post(
            f"{prefix}/discover",
            json=request_for(follow_up_discovery),
            headers=headers("recipient", "discover-follow-up"),
        )
        assert discovered_second.status_code == 200, discovered_second.text
        description = discovered_second.json()
        assert description["dataset_id"] == second_location.dataset_id
        assert description["request"] == request_for(follow_up_discovery)
        assert description["legal_profile"] == grant.legal_profile
        assert "follow-up-private" not in discovered_second.text
        only_discovery = materialize(request_for(follow_up_discovery), "no-follow-up-materialize")
        assert only_discovery.status_code == 403, only_discovery.text
        assert only_discovery.json()["code"] == "private_source_use_denied"
        rediscovered = client.post(
            only_discovery.json()["extensions"]["alternative_path"],
            json=request_for(follow_up_discovery),
            headers=headers("recipient", "find-after-hold"),
        )
        assert rediscovered.status_code == 200 and rediscovered.json() == description
        narrowed = materialize(
            {**second_body, "window": {"start": "2026-10-03", "end": "2026-10-04"}},
            "wider-follow-up",
            subject=second_grant.recipient.subject,
            tenant_id=second_tenant,
        )
        assert narrowed.status_code == 403, narrowed.text
        assert narrowed.json()["code"] == "private_source_use_denied"
        wrong_tenant = materialize(second_body, "wrong-follow-up-recipient")
        assert wrong_tenant.status_code == 403, wrong_tenant.text
        assert wrong_tenant.json()["code"] == "private_source_use_denied"
        wrong_audience = materialize(
            {**second_body, "audience": "general-public"},
            "wrong-follow-up-audience",
            subject=second_grant.recipient.subject,
            tenant_id=second_tenant,
        )
        assert wrong_audience.status_code == 403, wrong_audience.text
        assert wrong_audience.json()["code"] == "private_source_use_denied"

        missing_effect_refusals = {}
        for withheld_effect in ("read", "store", "derive", "release"):
            reduced = second_grant.model_copy(
                update={
                    "grant_id": f"follow-up-without-{withheld_effect}",
                    "effects": tuple(
                        effect for effect in second_grant.effects if effect != withheld_effect
                    ),
                }
            )
            issue(reduced)
            held_effect = materialize(
                request_for(reduced),
                f"without-{withheld_effect}",
                subject=second_grant.recipient.subject,
                tenant_id=second_tenant,
            )
            assert held_effect.status_code == 403, held_effect.text
            assert held_effect.json()["code"] == "private_source_use_denied"
            missing_effect_refusals[withheld_effect] = held_effect.status_code

        second_release = materialize(
            second_body,
            "follow-up-release",
            subject=second_grant.recipient.subject,
            tenant_id=second_tenant,
        )
        assert second_release.status_code == 200, second_release.text
        second_ref = ArtifactRef.model_validate(second_release.json())
        assert second_ref != ref and second_ref.manifest_profile_sha256 is not None
        second_reader = FileSystemCAS(
            cas_root, tenant_id=second_tenant, cell_id=cell.cell_id, ownership_enforced=True
        )
        second_scope = AccessScope(
            tenant_id=second_tenant,
            cell_id=cell.cell_id,
            principal_type="user",
            user_sub=second_grant.recipient.subject,
            roles=frozenset({PolicyOSRole.ANALYST}),
            max_pii_tier=PIIAccessLevel.HIGH,
            mfa_verified=True,
        )
        second_snapshot = source.read_snapshot(
            second_scope,
            SourceUseRequest.model_validate(second_body),
            second_ref,
            store=second_reader,
        )
        assert read_core_json_artifact(second_reader, second_snapshot.data_ref).value["rows"] == [
            {"observation_date": date(2026, 10, 3), "value": 31}
        ]
        with tenant_scope(None, tenant_id=second_tenant, cell_id=cell.cell_id):
            registry_ref = second_reader.put_json(
                {"registry": {}, "purpose": second_grant.purpose},
                PutOptions(kind="core.registry_bundle", media_type="application/json"),
            )
            reception = RunContext.start(
                second_reader,
                registry_ref,
                run_id="R_private_source_receive_follow_up",
                tenant_id=second_tenant,
                cell_id=cell.cell_id,
            )
            reception.add_input(second_ref)
            reception.add_output(second_ref)
            reception_ref = _finalize_fixture_run(
                reception, tenant_id=second_tenant, cell_id=cell.cell_id, status="completed"
            )
        run_index = app.state.runtime_api_ctx.run_index
        run_index.refresh(force=True)
        assert run_index.get_artifact_tenants(str(second_ref.artifact_id)) == {second_tenant}
        with (
            pytest.raises(SourceDeliveryRefusedError, match="source_grant_effect_forbidden"),
            retirement.hold_current_delivery(second_ref, scope=second_scope, effect="model"),
        ):
            pytest.fail("Reading was authorized, but model use has its own grant effect.")
        queued = client.post(
            "/api/v1/control/runs/nl",
            json={
                "request": "Compare two public budget scenarios in the training period.",
                "llm_model": "simulated-qwen",
                "max_iterations": 1,
                "data_source": {"data_snapshot_ref": second_ref.model_dump(mode="json")},
            },
            headers=headers(
                second_grant.recipient.subject, "model-attempt", tenant_id=second_tenant
            ),
        )
        assert queued.status_code == 200, queued.text
        job_id = queued.json()["job_id"]
        control = app.state._control_service
        worker = ControlWorker(
            store=control._control_store,
            handler=control._process_control_job,
            worker_id="private-source-effect-witness",
        )
        try:
            assert worker.dispatch_once()
        finally:
            assert worker.stop()
        model_status = control.get_job_status(job_id, reader_scope=second_scope)
        assert model_status.state == "failed", model_status
        assert model_status.error_message == "nl_source_use_refused:source_grant_effect_forbidden"
        assert "follow-up-private" not in model_status.model_dump_json()
        # Legacy GET surfaces have an additional operator-role gate. The signed
        # subject, tenant, and source grants remain the same for metadata readback.
        schema = client.get(
            f"/api/v1/artifacts/{second_ref.artifact_id}/schema",
            params={"manifest_profile_sha256": second_ref.manifest_profile_sha256},
            headers=headers(
                second_grant.recipient.subject,
                "scope-read",
                tenant_id=second_tenant,
                role="polisyos_admin",
            ),
        )
        assert schema.status_code == 409, schema.text
        assert schema.json()["code"] == "authority_surface_admission_blocked"
        schema_decision = schema.json()["extensions"]["authority_surface_decision"]
        assert schema_decision["reason"] == "authority_surface_signal_missing"
        assert schema_decision["purpose"] == "runtime_closeout_authority"
        output_hold = client.get(
            f"/api/v1/artifacts/{second_ref.artifact_id}/content",
            params={"manifest_profile_sha256": second_ref.manifest_profile_sha256},
            headers=headers("recipient", "cross-organization-output", role="polisyos_admin"),
        )
        assert output_hold.status_code == 403, output_hold.text
        assert str(second_snapshot.data_ref.artifact_id) not in output_hold.text
        assert "follow-up-private" not in output_hold.text and "rows" not in output_hold.json()
        open_catalog = client.post(
            "/api/v1/evidence/source-search",
            json={
                "question": "Find the open municipal budget teaching summary.",
                "families": ["catalog"],
                "added_source_ids": [_OPEN_BUDGET_SOURCE],
            },
            headers=headers("recipient", "open-catalog-after-hold"),
        )
        assert open_catalog.status_code == 200, open_catalog.text
        open_payload = open_catalog.json()
        open_observation = next(
            item for item in open_payload["report"]["attempts"] if item["family"] == "user_source"
        )
        assert open_observation["state"] == "hits"
        assert open_observation["route"] == "fabric.document_library"
        assert open_observation["candidates"][0]["source_ref"] == open_ref.model_dump(mode="json")
        open_report_ref = ArtifactRef.model_validate(open_payload["artifact_ref"])
        assert json.loads(reader.get_bytes(open_report_ref)) == open_payload["report"]
        assert "follow-up-private" not in open_catalog.text
        audit = (tmp_path / "source-rights.access.jsonl").read_text()
        audit_rows = [json.loads(line) for line in audit.splitlines()]
        denied_reasons = {row["denied_reason"] for row in audit_rows if row["denied_reason"]}
        assert {
            "source_grant_effect_forbidden",
            "source_grant_request_mismatch",
            "source_grant_recipient_mismatch",
        } <= denied_reasons
        assert "follow-up-private" not in audit
        original_scope = replace(second_scope, tenant_id=tenant, user_sub=grant.recipient.subject)
        reread = source.read_snapshot(
            original_scope, SourceUseRequest.model_validate(body), ref, store=reader
        )
        assert reread == snapshot
        (tmp_path / "private-source-two-scopes.json").write_text(
            json.dumps(
                {
                    "original": ref.model_dump(mode="json"),
                    "follow_up": second_ref.model_dump(mode="json"),
                    "follow_up_discovery": description,
                    "follow_up_rights": second_body,
                    "audit_refusal_reasons": sorted(denied_reasons),
                    "consumer": {
                        "source_snapshot": second_ref.model_dump(mode="json"),
                        "rows_ref": second_snapshot.data_ref.model_dump(mode="json"),
                        "receiving_run": reception_ref.model_dump(mode="json"),
                        "selected_schema_status": schema.status_code,
                        "selected_schema_role": "admin",
                        "selected_schema_purpose": schema_decision["purpose"],
                        "selected_schema_reason": schema_decision["reason"],
                        "worker_job": job_id,
                        "worker_status": model_status.state,
                        "worker_error": model_status.error_message,
                        "open_alternative_ref": open_ref.model_dump(mode="json"),
                        "open_search_report": open_report_ref.model_dump(mode="json"),
                    },
                    "service_observations": service_observations,
                    "denials": {
                        "discovery_only": only_discovery.status_code,
                        "changed_window": narrowed.status_code,
                        "changed_recipient": wrong_tenant.status_code,
                        "changed_audience": wrong_audience.status_code,
                        "missing_single_effect": missing_effect_refusals,
                        "model": "source_grant_effect_forbidden",
                        "cross_organization_output": output_hold.status_code,
                        "cross_organization_code": output_hold.json()["code"],
                    },
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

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
        held = client.post(
            f"{prefix}/discover",
            json=body,
            headers={**headers("recipient", "revoked"), "X-Request-ID": "withdrawn-before-send"},
        )
        assert held.status_code == 403, held.text
        assert "files.tabular" not in held.text and digest not in held.text
        withdrawn_delivery = [
            row
            for row in app.state.runtime_container.runtime_access_audit.scan_read_only().entries
            if row.get("resource_kind") == "runtime.fabric.source_delivery"
            and row.get("request_id") == "withdrawn-before-send"
        ]
        assert len(withdrawn_delivery) == 1
        assert withdrawn_delivery[0]["outcome"] == "source_grant_denied"
        assert withdrawn_delivery[0]["metadata"]["grant_event_sha256"] is None
        assert withdrawn_delivery[0]["metadata"]["reason"] == "source_grant_revoked"
        assert withdrawn_delivery[0]["metadata"]["purpose"] == grant.purpose
        assert withdrawn_delivery[0]["metadata"]["audience"] == grant.audience
