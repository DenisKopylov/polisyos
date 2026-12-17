"""Replay a revoked source through native HTTP, worker, and local CAS recovery."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from threading import Barrier, Event, Thread
from types import SimpleNamespace
from typing import TYPE_CHECKING

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from polisyos.core.artifacts import (
    ArtifactOwnershipError,
    ArtifactRef,
    ArtifactTenantContextInfo,
    FileSystemCAS,
    PutOptions,
    SchemaInfo,
    input_ref_from_artifact_ref,
)
from polisyos.core.run.context import RunContext
from polisyos.core.security import (
    AccessScope,
    CellRegistry,
    CellSpec,
    CellTier,
    PIIAccessLevel,
    PolicyOSRole,
    SPIFFEIdentityProvider,
    TenantSpec,
    tenant_scope,
)
from polisyos.fabric.connectors import (
    ConnectionConfig,
    ConnectorCacheStore,
    FetchRequest,
    PrefetchScheduler,
    TTLPolicy,
    get_registry,
)
from polisyos.fabric.connectors.sources.file_tabular import FileTabularConnector
from polisyos.fabric.ingestion.private_source import (
    PrivateSourceLocation,
    PrivateSourceService,
)
from polisyos.fabric.ingestion.source_rights import (
    SignedSourceUseGrant,
    SignedSourceUseRevocation,
    SourceAccessRefusal,
    SourceDateWindow,
    SourceHolder,
    SourceRecipient,
    SourceRightsHead,
    SourceRightsJournal,
    SourceUseGrant,
    SourceUseRevocation,
)
from polisyos.fabric.security import DataClassification, RetentionPlanner, RetentionScope
from polisyos.runtime.http.app import create_runtime_api_app
from polisyos.runtime.http.authorization import DeploymentPrincipalGrantResolver
from polisyos.runtime.http.deployment_security import ServicePrincipalGrant
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.services import source_retirement
from polisyos.runtime.http.services.control_worker import ControlWorker
from polisyos.runtime.http.services.organization_authority import (
    OrganizationAuthorityLedger,
    OrganizationPrincipal,
)
from polisyos.runtime.http.services.source_recovery import LocalSourceRecovery
from polisyos.runtime.http.services.source_retirement import (
    SourceDeliveryRefusedError,
    SourceRetirementService,
)
from polisyos.runtime.http.services.temporary_artifact_grants import (
    ArtifactDeliveryReceipt,
    ArtifactGrantRecipient,
    LocalArtifactGrantStore,
    ReviewResourceBinding,
    TemporaryArtifactGrant,
)
from polisyos.runtime.quality.substrate_registry import CatalogServingSourceSelection
from tests._helpers.candidate_cycle_source_profile import build_isolated_candidate_catalog
from tests._helpers.candidate_holdout_resource import (
    EXPECTED_2023_TO_2024_CHANGE_USD,
    SOURCE_ENDPOINT,
    SOURCE_QUERY,
    SOURCE_RESPONSE_BYTES,
    observed_annual_change_usd,
)
from tests._helpers.organization_source_replay import (
    SOURCE_REPLAY_SECOND_TENANT_ID,
    source_replay_directory,
)
from tests._helpers.runtime_http import _finalize_fixture_run, iter_framework_routes
from tests.unit.runtime.http.test_artifact_surface_safety import _authority_payload
from tests.unit.runtime.http.test_temporary_artifact_grants import _LocalPolicy

if TYPE_CHECKING:
    from collections.abc import Iterator

    from fastapi import FastAPI
    from httpx import Response
    from starlette.types import Message, Receive, Scope, Send

    from polisyos.runtime.http.services.control.job_nl_context import _ControlNLJobContext

_REPO = Path(__file__).resolve().parents[4]


def _local_actor(tenant: str, cell: str, *, subject: str) -> AccessScope:
    return AccessScope(
        tenant_id=tenant,
        cell_id=cell,
        principal_type="user",
        user_sub=subject,
        roles=frozenset({PolicyOSRole.ADMIN}),
        max_pii_tier=PIIAccessLevel.CRITICAL,
        mfa_verified=True,
    )


def _issue(
    journal: SourceRightsJournal,
    *,
    signer: Ed25519PrivateKey,
    holder: SourceHolder,
    user: AccessScope,
    grant_id: str,
    source_id: str,
    original: bytes,
    with_model: bool = True,
) -> tuple[SourceUseGrant, str]:
    assert user.cell_id is not None
    now = datetime.now(UTC)
    grant = SourceUseGrant(
        grant_id=grant_id,
        source_id=source_id,
        source_sha256=f"sha256:{sha256(original).hexdigest()}",
        purpose="research_review",
        audience="local_organization",
        window=SourceDateWindow(start=date(2026, 1, 1), end=date(2026, 12, 31)),
        holder=holder,
        recipient=SourceRecipient(
            tenant_id=user.tenant_id, cell_id=user.cell_id, subject=user.user_sub
        ),
        effects=("discover", "read", "store", "derive", "release", "model")
        if with_model
        else ("discover", "read", "store", "derive", "release"),
        rights_revision=1,
        legal_profile="institution-test-signed",
        storage_profile="dedicated-tenant-storage",
        issued_at=now - timedelta(seconds=2),
        effective_at=now - timedelta(seconds=1),
        expires_at=now + timedelta(hours=2),
    )
    return grant, journal.issue(
        SignedSourceUseGrant(grant=grant, signature=signer.sign(grant.signature_payload()).hex())
    )


def _signed_revocation(
    signer: Ed25519PrivateKey,
    grant: SourceUseGrant,
    previous: str,
) -> SignedSourceUseRevocation:
    revoked = SourceUseRevocation(
        grant_id=grant.grant_id,
        grant_event_sha256=previous,
        holder=grant.holder,
        rights_revision=2,
        reason="local_holder_stopped_source",
        issued_at=datetime.now(UTC),
    )
    return SignedSourceUseRevocation(
        revocation=revoked, signature=signer.sign(revoked.signature_payload()).hex()
    )


def _layer(
    store: FileSystemCAS,
    scope: AccessScope,
    label: str,
    *,
    parent: ArtifactRef | None = None,
    historical_origin: ArtifactRef | None = None,
    fields: dict[str, object] | None = None,
) -> ArtifactRef:
    document = {
        **_authority_payload(),
        "fixture": f"{label}: synthetic liquidity evidence",
        **(fields or {}),
    }
    if historical_origin is not None:
        document["archived_source_identity"] = historical_origin.model_dump(mode="json")
    return store.put_json(
        document,
        PutOptions(
            kind=f"l03.{label}",
            media_type="application/json",
            schema=SchemaInfo(name=f"l03.{label}", version="1.0"),
            inputs=[input_ref_from_artifact_ref(parent, role="source")] if parent else None,
            tenant_context=ArtifactTenantContextInfo(
                tenant_id=scope.tenant_id, cell_id=scope.cell_id
            ),
        ),
        return_selected_profile=True,
    )


def _publish_roots(
    store: FileSystemCAS, scope: AccessScope, refs: tuple[ArtifactRef, ...], *, run_id: str
) -> None:
    assert scope.cell_id is not None
    writer = store.for_tenant(scope.tenant_id, scope.cell_id)
    registry = writer.put_json(
        {"registry": {}},
        PutOptions(kind="core.registry_bundle", media_type="application/json"),
        return_selected_profile=True,
    )
    with tenant_scope(None, tenant_id=scope.tenant_id, cell_id=scope.cell_id):
        run = RunContext.start(
            writer, registry, run_id=run_id, tenant_id=scope.tenant_id, cell_id=scope.cell_id
        )
        for ref in refs:
            run.add_output(ref)
        _finalize_fixture_run(
            run, tenant_id=scope.tenant_id, cell_id=scope.cell_id, status="completed"
        )


def _runtime(
    store: FileSystemCAS,
    service: SourceRetirementService,
    *,
    catalog: CatalogServingSourceSelection,
    provider: SPIFFEIdentityProvider,
    registry: CellRegistry,
    source: PrivateSourceService,
    directory: OrganizationAuthorityLedger | None,
) -> FastAPI:
    return create_runtime_api_app(
        cas_root=store.root,
        core_runs_root=store.root / "runs",
        enable_security_middlewares=True,
        identity_provider=provider,
        cell_registry=registry,
        organization_authority=directory,
        opa_client=_LocalPolicy(),
        repo_root=_REPO,
        catalog_source_selection=catalog,
        source_retirement=service,
        private_source_service=source,
    )


def _read(
    client: TestClient, ref: ArtifactRef, *, path: str = "content", raw: bool = False
) -> Response:
    return client.get(
        f"/api/v1/artifacts/{ref.artifact_id}/{path}",
        params={"manifest_profile_sha256": ref.manifest_profile_sha256},
        headers={"Accept": "application/octet-stream" if raw else "application/json"},
    )


def _write_egress_profile_before(
    path: Path, app: FastAPI, *, admission: SourceRightsHead
) -> dict[str, str]:
    selected = {
        "content": "get_artifact_content",
        "download": "download_artifact_content",
        "schema": "get_artifact_schema",
    }
    mounted = {route.operation_id: route.path for route in iter_framework_routes(app)}
    routes = {surface: mounted[operation] for surface, operation in selected.items()}
    for surface, endpoint in routes.items():
        assert endpoint == f"/api/v1/artifacts/{{artifact_id}}/{surface}"
    with path.open("x", encoding="utf-8") as stream:
        json.dump(
            {
                "scope": "source-retirement-registered-artifact-http",
                "routes": routes,
                "representations": {
                    "content": "application/octet-stream",
                    "download": "application/octet-stream",
                    "schema": "application/json",
                },
                "recipient": admission.grant.recipient.model_dump(mode="json"),
                "source_authority": {
                    "holder": admission.grant.holder.model_dump(mode="json"),
                    "source_sha256": admission.grant.source_sha256,
                    "event_sha256": admission.current_event_sha256,
                    "rights_revision": admission.rights_revision,
                    "purpose": admission.grant.purpose,
                    "audience": admission.grant.audience,
                    "expires_at": admission.grant.expires_at.isoformat(),
                },
                "observer": "isolated HTTP client records exact delivered bytes and their SHA-256",
                "related_consumers": {
                    "lineage": {
                        "endpoint": mounted["get_artifact_lineage"],
                        "mode": "separate authority surface admission",
                    },
                    "local_worker": {
                        "schedule_endpoint": mounted["launch_nl_run"],
                        "status_endpoint": mounted["get_control_job_status"],
                        "observer": "persisted SQLite job state and authorized HTTP status",
                        "mode": "local ControlWorker with model transport simulated",
                    },
                },
            },
            stream,
            indent=2,
        )
    return routes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("managed", "remove_member"),
    [(False, False), (True, False), (True, True)],
    ids=["source-only", "organization", "membership"],
)
async def test_revoked_source_stale_dependents_worker_and_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, managed: bool, remove_member: bool
) -> None:
    temporary = LocalArtifactGrantStore(tmp_path / "temporary.sqlite")
    temporary.initialize()
    for name, value in {
        "POLISYOS_LOCAL_ARTIFACT_GRANTS_DB": str(temporary.path),
        "POLISYOS_EXECUTION_PROFILE": "dev",
        "POLISYOS_CONTROL_WORKER_BACKEND": "external",
        "POLISYOS_CONTROL_STATE_STORE_BACKEND": "sqlite",
        "POLISYOS_CONTROL_SQLITE_PATH": str(tmp_path / "source-jobs.sqlite"),
        "POLISYOS_RESEARCH_ALLOW_LOCAL_CONTROL_PLANE": "1",
        "POLISYOS_ENABLE_DEV_FIXTURE_IDENTITY": "0",
        "POLISYOS_LLM_SIMULATION_MODE": "1",
        "POLISYOS_LLM_GATEWAY_BASE_URL": "http://127.0.0.1:1/v1",
        "POLISYOS_LLM_GATEWAY_API_KEY": "local-simulated-only",
    }.items():
        monkeypatch.setenv(name, value)
    tenant_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    cell = CellSpec(tier=CellTier.SHARED, region="us-gov-west-1", max_tenants=20)
    issuer, audience, kid = "https://source-idp.test/issuer", "polisyos-web", "source-user"
    user_signer = Ed25519PrivateKey.generate()
    provider = SPIFFEIdentityProvider(
        keycloak_issuer_url=issuer,
        keycloak_jwks_uri=f"{issuer}/jwks",
        expected_audience=audience,
        allowed_jwt_kids=frozenset({kid}),
    )
    public_keys = SimpleNamespace(
        get_signing_key_from_jwt=lambda _: SimpleNamespace(key=user_signer.public_key())
    )
    monkeypatch.setattr(provider, "_get_jwks_client", lambda _: public_keys)
    registry = CellRegistry()
    registry.register_cell(cell)
    registry.register_tenant(
        TenantSpec(tenant_id=tenant_id, name="source-test", region=cell.region), cell.cell_id
    )
    principal = OrganizationPrincipal(
        issuer=issuer,
        audience=audience,
        subject="source-reviewer",
        tenant_id=tenant_id,
        cell_id=cell.cell_id,
    )
    other_tenant = SOURCE_REPLAY_SECOND_TENANT_ID
    if managed:
        registry.register_tenant(
            TenantSpec(tenant_id=other_tenant, name="second-office", region=cell.region),
            cell.cell_id,
        )
    user = _local_actor(
        tenant_id,
        cell.cell_id,
        subject=principal.effective_subject if managed else principal.subject,
    )

    original_operator = _local_actor(tenant_id, cell.cell_id, subject="original-retention-owner")
    successor = _local_actor(tenant_id, cell.cell_id, subject="new-retention-owner")
    expires = datetime.now(UTC) + timedelta(hours=1)

    def office_headers(office: str, subject: str = principal.subject) -> dict[str, str]:
        token = jwt.encode(
            {
                "iss": issuer,
                "aud": audience,
                "sub": subject,
                "tenant_id": office,
                "cell_id": user.cell_id,
                "jti": f"source-retirement-reader-{office}-{subject}",
                "iat": datetime.now(UTC) - timedelta(seconds=2),
                "exp": expires,
                "realm_access": {"roles": ["polisyos_admin"]},
                "amr": ["webauthn"],
            },
            user_signer,
            algorithm="EdDSA",
            headers={"kid": kid},
        )

        return {"Authorization": f"Bearer {token}"}

    holder_scope = SourceHolder(issuer_id="source-holder", tenant_id="holder", cell_id="archive")
    holder = Ed25519PrivateKey.generate()
    journal_path = tmp_path / "source-rights.sqlite"
    keys = {holder_scope: holder.public_key().public_bytes_raw()}
    journal = SourceRightsJournal(journal_path, holder_keys=keys)
    work = tmp_path.resolve() / "disposable-workspace"
    work.mkdir()
    original = b"observed,value\n2026-02-03,42\n2026-03-02,44\n"
    second = b"observed,value\n2026-02-03,14\n2026-03-02,19\n"
    (work / "closed.csv").write_bytes(original)
    (work / "second.csv").write_bytes(second)
    grant, grant_event = _issue(
        journal,
        signer=holder,
        holder=holder_scope,
        user=user,
        grant_id="closed-research",
        source_id="closed",
        original=original,
    )
    second_grant, second_event = _issue(
        journal,
        signer=holder,
        holder=holder_scope,
        user=user,
        grant_id="independent-input",
        source_id="second",
        original=second,
    )
    archive_grant, _ = _issue(
        journal,
        signer=holder,
        holder=holder_scope,
        user=user,
        grant_id="archival-release",
        source_id="closed",
        original=original,
    )
    release_only, _ = _issue(
        journal,
        signer=holder,
        holder=holder_scope,
        user=user,
        grant_id="release-only",
        source_id="second",
        original=second,
        with_model=False,
    )
    locations = tuple(
        PrivateSourceLocation(
            approved_folder=work,
            relative_file=Path(f"{source_id}.csv"),
            holder=holder_scope,
            source_id=source_id,
            storage_profile=grant.storage_profile,
            date_column="observed",
            value_column="value",
        )
        for source_id in ("closed", "second")
    )
    source = PrivateSourceService(journal, locations)
    store = FileSystemCAS(tmp_path / "original-cas")
    assert user.cell_id is not None
    tenant_store = store.for_tenant(user.tenant_id, user.cell_id)
    protected = await source.materialize(user, grant, store=tenant_store)
    second_source = await source.materialize(user, second_grant, store=tenant_store)
    snapshot = source.read_snapshot(user, grant, protected, store=tenant_store)
    public_capture = tenant_store.put_bytes(
        SOURCE_RESPONSE_BYTES,
        PutOptions(
            kind="l03.public-observation-capture",
            media_type="application/octet-stream",
            tenant_context=ArtifactTenantContextInfo(
                tenant_id=user.tenant_id, cell_id=user.cell_id
            ),
        ),
        return_selected_profile=True,
    )
    public_delta = observed_annual_change_usd()
    assert public_delta == EXPECTED_2023_TO_2024_CHANGE_USD
    independent = _layer(
        tenant_store,
        user,
        "public-statistics",
        parent=public_capture,
        fields={
            "fixture": "public World Bank capture, annual nominal GDP, USA 2023–2024",
            "annual_change_usd": public_delta,
            "capture_sha256": str(public_capture.artifact_id),
        },
    )
    kept = _layer(tenant_store, user, "lawful-historical-summary", historical_origin=protected)
    archived_material = _layer(tenant_store, user, "archive-material-transfer", parent=protected)
    journal.bind_artifacts(user, archive_grant, (kept, archived_material))
    model_refused = _layer(tenant_store, user, "model-refused", parent=second_source)
    journal.bind_artifacts(user, release_only, (model_refused,))
    refs: dict[str, ArtifactRef] = {}
    parent = protected
    for name in ("snippet", "embedding", "claim", "cache-entry", "export-copy", "search-index"):
        parent = refs[name] = _layer(tenant_store, user, name, parent=parent)
    access = SourceRetirementService(
        store,
        journal,
        frozenset({(user.tenant_id, user.cell_id)}),
        "research_review",
        "local_organization",
    )
    assert access.dependencies_for(independent, scope=user) == ()
    assert access.job_source_binding(independent, scope=user) is None
    paired_sources = tenant_store.put_json(
        {"fixture": "two exact source inputs for one queued operation"},
        PutOptions(
            kind="l03.paired-source-job-input",
            media_type="application/json",
            schema=SchemaInfo(name="l03.paired-source-job-input", version="1.0"),
            inputs=[
                input_ref_from_artifact_ref(protected, role="primary"),
                input_ref_from_artifact_ref(second_source, role="comparison"),
            ],
            tenant_context=ArtifactTenantContextInfo(
                tenant_id=user.tenant_id, cell_id=user.cell_id
            ),
        ),
        return_selected_profile=True,
    )
    job_binding = access.job_source_binding(paired_sources, scope=user)
    ordered_grants = tuple(
        sorted(
            ((grant, grant_event), (second_grant, second_event)),
            key=lambda row: row[0].grant_id,
        )
    )
    assert job_binding == {
        "selected_ref": paired_sources.model_dump(mode="json"),
        "grants": [
            {
                "grant_id": selected_grant.grant_id,
                "grant_event_sha256": selected_event,
                "rights_revision": selected_grant.rights_revision,
                "source_id": selected_grant.source_id,
                "source_sha256": selected_grant.source_sha256,
                "holder": selected_grant.holder.model_dump(mode="json"),
                "purpose": selected_grant.purpose,
                "audience": selected_grant.audience,
                "expires_at": selected_grant.model_dump(mode="json")["expires_at"],
                "recipient": selected_grant.recipient.model_dump(mode="json"),
                "model_recipients": [],
            }
            for selected_grant, selected_event in ordered_grants
        ],
    }
    other_reader = _local_actor(user.tenant_id, user.cell_id, subject="different-source-recipient")
    with pytest.raises(SourceDeliveryRefusedError, match="source_grant_recipient_mismatch"):
        access.job_source_binding(paired_sources, scope=other_reader)
    with access.hold_current_delivery(model_refused, scope=user):
        pass
    with (
        pytest.raises(SourceDeliveryRefusedError, match="source_grant_effect_forbidden"),
        access.hold_current_delivery(model_refused, scope=user, effect="model"),
    ):
        pytest.fail("permission to release conferred model-use authority")

    # Remove the actual selected enrollment from a disposable copy. The original
    # CAS profile, parent edges, raw bytes and holder signature stay intact.
    lost_binding_file = work / "missing-enrollment.sqlite"
    with sqlite3.connect(journal_path) as live, sqlite3.connect(lost_binding_file) as copy:
        live.backup(copy)
        identities = copy.execute("SELECT identity FROM source_bindings").fetchall()
        (selected_identity,) = (
            value
            for (value,) in identities
            if json.loads(value) == protected.model_dump(mode="json")
        )
        copy.execute("DELETE FROM source_bindings WHERE identity = ?", (selected_identity,))
    damaged = SourceRightsJournal(lost_binding_file, holder_keys=keys)
    missing = replace(access, rights=damaged)
    assert tenant_store.get_bytes(protected)
    with pytest.raises(SourceDeliveryRefusedError, match="expected_binding_missing"):
        missing.dependencies_for(protected, scope=user)
    with pytest.raises(SourceDeliveryRefusedError, match="expected_binding_missing"):
        missing.job_source_binding(protected, scope=user)

    configured_sandbox = store.root / "runs"
    configured_sandbox.mkdir(exist_ok=True)
    _publish_roots(
        store,
        user,
        (*refs.values(), independent, kept, archived_material),
        run_id="R_source_original",
    )
    bodies = tuple(
        json.dumps(
            {
                "request": question,
                "llm_model": "simulated-qwen",
                "max_iterations": 1,
                "data_source": {"data_snapshot_ref": snapshot.model_dump(mode="json")},
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        for question, snapshot in (
            ("Analyze a regional small business liquidity policy.", protected),
            ("Recalculate a regional liquidity policy with remaining evidence.", second_source),
            ("Run a fresh policy sensitivity calculation.", second_source),
        )
    )
    directory = change_membership = None
    if managed:
        directory, change_membership = source_replay_directory(
            tmp_path / "directory.sqlite", principal, bodies
        )
    catalog = build_isolated_candidate_catalog(tmp_path)
    before_jobs = _runtime(
        store,
        access,
        catalog=catalog,
        provider=provider,
        registry=registry,
        directory=directory,
        source=source,
    )
    headers = office_headers(tenant_id)
    target_profile = refs["search-index"]
    routes = _write_egress_profile_before(
        tmp_path / "egress-profile-before.json",
        before_jobs,
        admission=journal.current_head(grant.grant_id),
    )
    headers_sent = Event()
    expire_during_delivery = Event()

    # Move only the final egress clock after the normal route has emitted its headers.
    # Grant verification, selected lineage, and the prepared body stay on the real path.
    class DeliveryClock(datetime):
        @classmethod
        def now(cls, tz=None) -> datetime:
            actual = datetime.now(tz)
            return actual + timedelta(hours=3) if headers_sent.is_set() else actual

    async def observe_egress(scope: Scope, receive: Receive, send: Send) -> None:
        async def observe_send(message: Message) -> None:
            await send(message)
            if message["type"] == "http.response.start" and expire_during_delivery.is_set():
                headers_sent.set()

        await before_jobs(scope, receive, observe_send)

    with TestClient(observe_egress, headers=headers) as client:
        for ref in (*refs.values(), independent, kept, archived_material):
            opened = _read(client, ref)
            assert opened.status_code == 200, opened.text
            assert "no-store" in opened.headers.get("Cache-Control", "")

        # This consumer was not in the first indexed run. Register a new real output
        # from the existing producer and let the native index discover its ownership.
        new_derived = _layer(tenant_store, user, "reindexed-brief", parent=target_profile)
        unavailable = protected.model_copy(update={"manifest_profile_sha256": "sha256:" + "f" * 64})
        with pytest.raises(ArtifactOwnershipError, match="not owned") as unresolved_write:
            _layer(tenant_store, user, "unresolved-brief", parent=unavailable)
        _publish_roots(store, user, (new_derived,), run_id="R_source_reindexed_brief")
        before_jobs.state.runtime_container.runtime_api_context.run_index.refresh(force=True)
        assert access.dependencies_for(new_derived, scope=user) == (grant.grant_id,)
        with pytest.raises(SourceDeliveryRefusedError, match="expected_binding_missing"):
            missing.dependencies_for(new_derived, scope=user)
        projections = {
            surface: _read(client, new_derived, path=surface, raw=surface != "schema")
            for surface in routes
        }
        for response in projections.values():
            assert response.status_code == 200, response.text
            assert response.headers["Cache-Control"] == "no-store"
            assert response.content
        assert projections["content"].content == tenant_store.get_bytes(new_derived)
        assert projections["download"].content == projections["content"].content
        schema = projections["schema"].json()["schema"]
        assert schema["artifact_id"] == str(new_derived.artifact_id)
        assert schema["manifest_profile_sha256"] == new_derived.manifest_profile_sha256
        # Full lineage has its own admission decision. This scoped projection may
        # reveal selected schema metadata while authority-bearing lineage is held.
        full_lineage = _read(client, new_derived, path="lineage")
        assert full_lineage.status_code == 409, full_lineage.text
        assert full_lineage.json()["code"] == "authority_surface_admission_blocked"
        with monkeypatch.context() as patch:
            patch.setattr(source_retirement, "datetime", DeliveryClock)
            expire_during_delivery.set()
            expired = _read(client, new_derived, path="schema")
        assert headers_sent.is_set()
        assert expired.status_code == 200
        assert expired.content == b""
        expire_during_delivery.clear()
        headers_sent.clear()

        if managed:
            initial_store = before_jobs.state._control_service._control_store

            def job_counts() -> tuple[int, int, int]:
                return (
                    initial_store._fetchone("SELECT count(*) FROM control_jobs", ())[0],
                    initial_store._fetchone("SELECT count(*) FROM control_job_events", ())[0],
                    initial_store._fetchone("SELECT count(*) FROM control_outbox_events", ())[0],
                )

            before_denials = job_counts()
            assert before_denials == (0, 0, 0)
            other_headers = office_headers(other_tenant)
            other_me = client.get("/api/v1/auth/me", headers=other_headers)
            assert other_me.status_code == 200, other_me.text[:250]
            assert other_me.json()["tenant_id"] == other_tenant
            denied_launch = client.post(
                "/api/v1/control/runs/nl",
                content=bodies[0],
                headers={
                    **other_headers,
                    "Content-Type": "application/json",
                    "Idempotency-Key": "unassigned-organization",
                },
            )
            assert denied_launch.status_code == 403, denied_launch.text[:250]
            assert "job_id" not in denied_launch.json()
            assert job_counts() == before_denials
            # Keep the signed source, author and permissions. Only change one byte
            # of the question while using the original operation key.
            unassigned = bodies[0].replace(b"Analyze ", b"analyze ", 1)
            assert len(unassigned) == len(bodies[0]) and unassigned != bodies[0]
            outside_order = client.post(
                "/api/v1/control/runs/nl",
                content=unassigned,
                headers={
                    "Content-Type": "application/json",
                    "Idempotency-Key": "revoked-before-dispatch",
                    "X-Request-ID": "outside-launch-order",
                },
            )
            assert outside_order.status_code == 403, outside_order.text[:240]
            (declined_event,) = [
                e
                for e in before_jobs.state.runtime_container.runtime_access_audit.scan_read_only().authorization_decisions
                if e.request_id == "outside-launch-order"
            ]
            assert (
                declined_event.outcome.value == "deny" and declined_event.organization is not None
            )
            assert declined_event.organization.reason == "organization_appointment_not_current"
            after_denials = job_counts()
            assert after_denials == before_denials
        queued = client.post(
            "/api/v1/control/runs/nl",
            content=bodies[0],
            headers={
                "Content-Type": "application/json",
                "Idempotency-Key": "revoked-before-dispatch",
            },
        )
        assert queued.status_code == 200, queued.text
        job_id = queued.json()["job_id"]

    damaged_app = _runtime(
        store,
        missing,
        catalog=catalog,
        provider=provider,
        registry=registry,
        directory=directory,
        source=PrivateSourceService(damaged, locations),
    )
    with TestClient(damaged_app, headers=headers) as damaged_reader:
        held = _read(damaged_reader, new_derived, path="schema")
        assert held.status_code == 403, held.text
        assert held.json()["code"] == "artifact_source_delivery_refused"
        assert _read(damaged_reader, independent).status_code == 200

    # The ordinary client has observed the index/cache before revoke. Archive the
    # exact same bytes and current selected profiles, then leave both untouched.
    backup = work / "pre-revocation"
    tenant_store.export_subgraph(
        (
            protected,
            snapshot.data_ref,
            snapshot.data_schema_ref,
            *refs.values(),
            new_derived,
            public_capture,
            independent,
            kept,
            archived_material,
        ),
        backup,
        compress=False,
    )
    previous_index = tenant_store.get_bytes(target_profile)
    journal_cut = work / "pre-revocation-authority.sqlite"
    with sqlite3.connect(journal_path) as live, sqlite3.connect(journal_cut) as old:
        live.backup(old)
    cache = ConnectorCacheStore(
        tenant_store, TTLPolicy(timedelta(minutes=2)), namespace="l03_dedicated_cache"
    )
    connector = FileTabularConnector()
    request = FetchRequest(dataset_id="closed")
    with journal.admit(user, grant, ("read", "store")):
        handle = await connector.connect(ConnectionConfig(url=str(work / "closed.csv")))
        try:
            fetched = await connector.fetch(handle, request)
        finally:
            await connector.disconnect(handle)
        cache.put(request, fetched, connector_id="files.tabular")
    assert cache.get(request, connector_id="files.tabular") is not None
    scheduler = PrefetchScheduler(cache, get_registry())
    await scheduler.start()
    signed_revocation = _signed_revocation(holder, grant, grant_event)
    revocation = journal.revoke(signed_revocation)
    signed_grant = SignedSourceUseGrant(
        grant=grant, signature=holder.sign(grant.signature_payload()).hex()
    )
    # Idempotent replay of the exact prior event and current revocation cannot
    # reactivate rights. A receiver that sees the revocation first refuses it
    # until the matching grant becomes available, then converges to the same head.
    assert journal.issue(signed_grant) == grant_event
    assert journal.revoke(signed_revocation) == revocation
    reordered = SourceRightsJournal(work / "reordered-rights.sqlite", holder_keys=keys)
    with pytest.raises(SourceAccessRefusal, match="source_grant_unknown"):
        reordered.revoke(signed_revocation)
    assert reordered.issue(signed_grant) == grant_event
    assert reordered.revoke(signed_revocation) == revocation
    assert reordered.current_head(grant.grant_id) == journal.current_head(grant.grant_id)
    assert journal.current_head(grant.grant_id).rights_revision == 2
    assert journal.current_head(grant.grant_id).status == "revoked"
    with pytest.raises(SourceDeliveryRefusedError, match="source_grant_revoked"):
        access.job_source_binding(target_profile, scope=user)
    assert tenant_store.get_bytes(target_profile) == previous_index
    with (
        pytest.raises(SourceDeliveryRefusedError, match="source_grant_revoked"),
        access.hold_current_delivery(refs["cache-entry"], scope=user),
    ):
        pytest.fail("frozen cache served revoked bytes")
    policy = RetentionPlanner().resolve(
        scope=RetentionScope.CAS, classification=DataClassification.INTERNAL
    )
    retirement = LocalSourceRecovery(
        journal=journal,
        delivery=access,
        operator_subjects=frozenset({original_operator.user_sub, successor.user_sub}),
        workspace=work,
        connector_id="files.tabular",
        managed_filename="closed.csv",
        shared_cas_retain_until=datetime.now(UTC) + timedelta(days=policy.retention_days),
        scheduler=scheduler,
        cache=cache,
    )
    receipt = await retirement.decommission(
        scope=original_operator, grant_id=grant.grant_id, revocation_sha256=revocation
    )
    assert receipt.managed_file == "deleted"
    assert receipt.cache_entries_removed == 1
    assert cache.get(request, connector_id="files.tabular") is None
    assert not (work / "closed.csv").exists() and (work / "second.csv").is_file()
    assert not scheduler._running
    with pytest.raises(SourceAccessRefusal, match="source_grant_revoked"):
        await source.inspect(user, grant)

    reopened_journal = SourceRightsJournal(journal_path, holder_keys=keys)
    assert reopened_journal.current_head(grant.grant_id) == journal.current_head(grant.grant_id)
    reopened_source = PrivateSourceService(reopened_journal, locations)
    fresh = _runtime(
        store,
        replace(access, rights=reopened_journal),
        catalog=catalog,
        provider=provider,
        registry=registry,
        directory=directory,
        source=reopened_source,
    )
    fresh.state.runtime_container.runtime_api_context.run_index.refresh(force=True)
    delivery_app = _runtime(
        store,
        replace(access, rights=reopened_journal),
        catalog=catalog,
        provider=provider,
        registry=registry,
        directory=directory,
        source=reopened_source,
    )
    limited_reader = ServicePrincipalGrant(
        issuer=issuer,
        audience=audience,
        subject=user.user_sub,
        tenant_id=tenant_id,
        cell_id=cell.cell_id,
        permissions=frozenset({RuntimePermission.ARTIFACTS_TEMPORARY_READ}),
    )
    delivery_app.state.runtime_deployment_principal_grants = DeploymentPrincipalGrantResolver(
        [(limited_reader.identity_key, limited_reader.permissions)]
    )
    with (
        TestClient(fresh, headers=headers) as reader,
        TestClient(delivery_app, headers=headers) as delivery_reader,
    ):
        control = fresh.state._control_service
        worker = ControlWorker(
            store=control._control_store,
            handler=control._process_control_job,
            worker_id="source-retirement-worker",
            lease_seconds=10,
        )
        try:
            assert worker.dispatch_once()
            continued = reader.post(
                "/api/v1/control/runs/nl",
                content=bodies[1],
                headers={
                    "Content-Type": "application/json",
                    "X-Request-ID": "assigned-second-source",
                    "Idempotency-Key": "continue-with-second-source",
                },
            )
            assert continued.status_code == 200, continued.text
            assert worker.dispatch_once()
            second_job_id = continued.json()["job_id"]
            if managed:
                audit = fresh.state.runtime_container.runtime_access_audit.scan_read_only()
                (launch_event,) = [
                    event
                    for event in audit.authorization_decisions
                    if event.request_id == "assigned-second-source"
                ]
                assert launch_event.outcome.value == "allow"
                decision = launch_event.organization
                assert decision is not None
                assert decision.subject == user.user_sub
                assert decision.tenant_id == user.tenant_id
                assert decision.membership_revision == 1
                assert decision.status == "allowed"
                assert decision.records and all(r.exact_resource for r in decision.records)
            queue = control._control_store
            source_event = queue.get_job_created_event_payload(second_job_id)
            assert source_event["submitted_by"] == user.user_sub
            assert source_event["execution_scope"]["tenant_id"] == tenant_id
            assert source_event["execution_scope"]["actor_subject"] == user.user_sub
            if managed:
                assert source_event["creator_evidence"]["membership_revision"] == 1
            source_receipt = source_event["source_use_binding"]
            assert source_receipt["selected_ref"] == second_source.model_dump(mode="json")
            assert source_receipt["grants"] == [
                journal.current_head(second_grant.grant_id).job_binding()
            ]
            assert source_receipt["grants"][0]["grant_event_sha256"] == second_event
            assert source_receipt["grants"][0]["recipient"]["subject"] == user.user_sub
            transitions = queue.list_job_state_transitions(second_job_id)
            assert transitions == ["pending", "running", "completed"]
            resumed = _runtime(
                store,
                replace(access, rights=reopened_journal),
                catalog=catalog,
                provider=provider,
                registry=registry,
                directory=directory,
                source=reopened_source,
            )
            with TestClient(resumed, headers=headers) as reopened_reader:
                job_url = f"/api/v1/control/jobs/{second_job_id}"
                visible = reopened_reader.get(job_url)
                assert visible.status_code == 200, visible.text
                active_job = visible.json()
                assert active_job["state"] == "completed" and active_job["run_id"]
                outcome_index = resumed.state.runtime_container.runtime_api_context.run_index
                outcome_index.refresh(force=True)
                core_run_id = active_job["progress"]["core_run_id"]
                output_run = outcome_index.get_run(core_run_id)
                assert output_run.summary.control_job_id == second_job_id
                output_refs = output_run.details.root_artifacts
                assert output_refs
                internal_result = next(item for item in output_refs if item.manifest_profile_sha256)
                producers = outcome_index.output_job_ids(
                    internal_result, tenant_id=tenant_id, cell_id=cell.cell_id
                )
                assert second_job_id in producers
                # The internal calculation has no publication authority. Only a
                # separately admitted status projection is offered for download.
                internal_download = _read(
                    reopened_reader, internal_result, path="download", raw=True
                )
                assert internal_download.status_code == 409, internal_download.text[:360]
                assert internal_download.json()["code"] == "authority_surface_admission_blocked"
                output = _layer(
                    tenant_store,
                    user,
                    "review_status",
                    parent=internal_result,
                    fields={"calculation_state": active_job["state"]},
                )
                _publish_roots(store, user, (output,), run_id="R_selected_status_projection")
                temp_grant = TemporaryArtifactGrant(
                    grant_id="current-job-result",
                    recipient=ArtifactGrantRecipient(
                        issuer=issuer,
                        audience=audience,
                        subject=principal.subject,
                        tenant_id=tenant_id,
                        cell_id=cell.cell_id,
                    ),
                    artifact_ref=output,
                    purpose=second_grant.purpose,
                    issued_at=datetime.now(UTC) - timedelta(seconds=1),
                    expires_at=expires,
                    issued_by="local-research-office",
                    appointment_ref="result-review",
                    review=ReviewResourceBinding(
                        run_id="R_selected_status_projection",
                        review_id="run:R_selected_status_projection:governance",
                        resource_id="calculation-state",
                        audience=second_grant.audience,
                    ),
                    recipient_receipt_key_hex=user_signer.public_key().public_bytes_raw().hex(),
                )
                temporary.issue(temp_grant)

                assert temp_grant.review is not None
                different_readers = temp_grant.model_copy(
                    update={
                        "grant_id": "same-result-different-readers",
                        "review": temp_grant.review.model_copy(update={"audience": "public"}),
                    }
                )
                temporary.issue(different_readers)

                def result_download(selection: TemporaryArtifactGrant = temp_grant) -> Response:
                    delivery_app.state.runtime_container.runtime_api_context.run_index.refresh(
                        force=True
                    )
                    return delivery_reader.get(
                        f"/api/v1/artifacts/{output.artifact_id}/download",
                        params={"manifest_profile_sha256": output.manifest_profile_sha256},
                        headers={
                            "Accept": "application/octet-stream",
                            "X-PolicyOS-Artifact-Grant": selection.grant_id,
                            "X-PolicyOS-Artifact-Purpose": selection.purpose,
                        },
                    )

                withheld_audience = result_download(different_readers)
                assert withheld_audience.status_code == 403
                assert withheld_audience.json()["code"] == "artifact_source_delivery_refused"
                assert "X-PolicyOS-Delivery-Id" not in withheld_audience.headers
                delivered = result_download()
                assert delivered.status_code == 200, delivered.text[:400]
                delivered_sha = sha256(delivered.content).hexdigest()
                assert f"sha256:{delivered_sha}" == str(output.artifact_id)
                projection_delivery_id = delivered.headers["X-PolicyOS-Delivery-Id"]
                projection_delivery_binding, projection_delivery_events = (
                    temporary.read_delivery_history(projection_delivery_id)
                )
                assert projection_delivery_binding.grant == temp_grant
                assert projection_delivery_binding.surface == "download"
                assert projection_delivery_binding.payload_sha256 == delivered_sha
                assert [event.phase for event in projection_delivery_events] == [
                    "prepared",
                    "possibly_started",
                ]
                delivery_receipt = ArtifactDeliveryReceipt(
                    delivery_id=projection_delivery_id,
                    payload_sha256=delivered_sha,
                    observed_at=datetime.now(UTC),
                    signature_hex="0" * 128,
                )
                signed_delivery_receipt = delivery_receipt.model_copy(
                    update={
                        "signature_hex": user_signer.sign(delivery_receipt.signable_bytes()).hex()
                    }
                )
                temporary.reconcile_receipt(signed_delivery_receipt)
                (
                    projection_delivery_binding,
                    projection_delivery_events,
                ) = temporary.read_delivery_history(projection_delivery_id)
                assert [event.phase for event in projection_delivery_events] == [
                    "prepared",
                    "possibly_started",
                    "confirmed",
                ]
                assert projection_delivery_events[-1].receipt == signed_delivery_receipt
                restored_control = resumed.state._control_service
                for sibling in (
                    replace(user, tenant_id="other-organization"),
                    replace(user, cell_id="other-cell"),
                ):
                    with pytest.raises(KeyError):
                        restored_control.get_job_status(second_job_id, reader_scope=sibling)
                wrong_recipient = restored_control.get_job_status(
                    second_job_id, reader_scope=other_reader
                )
                assert wrong_recipient.run_id is None and not wrong_recipient.progress
                assert wrong_recipient.error_message == "source_grant_recipient_mismatch"

                # Change one persisted fact while retaining the completed row and its ID.
                altered = json.loads(json.dumps(source_event))
                altered["execution_scope"]["cell_id"] = "other-cell"

                def replace_creation(event: dict[str, object]) -> None:
                    assert (
                        queue._execute(
                            "UPDATE control_job_events SET payload_json = ? WHERE job_id = ? AND event_type = ?",
                            (json.dumps(event), second_job_id, "job_created"),
                        )
                        == 1
                    )

                try:
                    replace_creation(altered)
                    with pytest.raises(KeyError):
                        restored_control.get_job_status(second_job_id, reader_scope=user)
                    assert result_download().status_code == 403
                finally:
                    replace_creation(source_event)
                assert reopened_reader.get(job_url).json()["run_id"] == active_job["run_id"]
                # Alter both copies of the recipient, preserving the real holder receipt.
                outbox = queue.get_job_created_outbox_event(second_job_id)
                assert outbox is not None
                wrong_binding = json.loads(json.dumps(source_receipt))
                wrong_binding["grants"][0]["recipient"]["subject"] = other_reader.user_sub

                def replace_both(binding: dict[str, object]) -> None:
                    replace_creation({**source_event, "source_use_binding": binding})
                    assert (
                        queue._execute(
                            "UPDATE control_outbox_events SET payload_json = ? WHERE job_id = ? AND topic = ?",
                            (
                                json.dumps({**outbox.payload, "source_use_binding": binding}),
                                second_job_id,
                                "control.job.created",
                            ),
                        )
                        == 1
                    )

                try:
                    replace_both(wrong_binding)
                    masked = reopened_reader.get(job_url)
                    assert masked.status_code == 200
                    assert masked.json()["error_message"] == "control_job_source_binding_changed"
                    assert active_job["run_id"] not in masked.text
                    changed_output = result_download()
                    assert changed_output.status_code == 403, changed_output.text[:250]
                    assert changed_output.content != delivered.content
                finally:
                    replace_both(source_receipt)
                recovered = result_download()
                assert recovered.status_code == 200 and recovered.content == delivered.content
                if managed:
                    assert change_membership is not None
                    other_job = reopened_reader.get(job_url, headers=other_headers)
                    assert other_job.status_code in (403, 404)
                    assert active_job["run_id"] not in other_job.text
                    peer_job = reopened_reader.get(
                        job_url, headers=office_headers(tenant_id, other_reader.user_sub)
                    )
                    assert peer_job.status_code == 200, peer_job.text[:240]
                    peer_reason = peer_job.json()["error_message"]
                    assert peer_reason == "source_grant_recipient_mismatch"
                    assert not peer_job.json().get("run_id") and not peer_job.json().get("progress")
                    assert active_job["run_id"] not in peer_job.text
                    resumed.state.runtime_container.runtime_api_context.run_index.refresh(
                        force=True
                    )
                    granted_cas = _read(reopened_reader, output, raw=True)
                    assert granted_cas.status_code == 200, granted_cas.text[:240]
                    assert granted_cas.content == delivered.content
                if remove_member:
                    # Change one source of authority at a time. The other case keeps
                    # the original creator revision through the source withdrawal.
                    assert change_membership is not None
                    change_membership(2, False)
                    suspended_job = reopened_reader.get(job_url)
                    suspended_cas = _read(reopened_reader, output, raw=True)
                    suspended_delivery = result_download()
                    for refused in (suspended_job, suspended_cas, suspended_delivery):
                        assert refused.status_code == 403, refused.text[:240]
                        assert active_job["run_id"] not in refused.text
                        assert "X-PolicyOS-Delivery-Id" not in refused.headers
                        assert delivered.content not in refused.content
                    assert temporary.read_delivery_history(projection_delivery_id) == (
                        projection_delivery_binding,
                        projection_delivery_events,
                    )
                    change_membership(3, True)
                    renewed_member = reopened_reader.get("/api/v1/auth/me")
                    assert renewed_member.status_code == 200
                    assert (
                        renewed_member.json()["organization_authority"]["membership_revision"] == 3
                    )
                    # A fresh membership cannot ratify the creator receipt of an older job.
                    reinstated = reopened_reader.get(job_url)
                    assert reinstated.status_code == 200
                    withheld_reason = reinstated.json()["error_message"]
                    assert withheld_reason == "organization_job_creator_changed", reinstated.text[
                        :360
                    ]
                    assert not reinstated.json().get("run_id") and not reinstated.json().get(
                        "progress"
                    )
                    reissued = result_download()
                    assert reissued.status_code == 403, reissued.text[:240]
                    assert "X-PolicyOS-Delivery-Id" not in reissued.headers
                    assert delivered.content not in reissued.content
                    return
            waiting = reader.post(
                "/api/v1/control/runs/nl",
                content=bodies[2],
                headers={
                    "Content-Type": "application/json",
                    "Idempotency-Key": "revoke-at-native-job-publication",
                },
            )
            assert waiting.status_code == 200, waiting.text
            late_job_id = waiting.json()["job_id"]
            late_revocations: list[str] = []
            late_preflight_witness: list[dict[str, object]] = []
            late_guard_attempts: list[dict[str, object]] = []
            late_revocation_witness: dict[str, object] = {}
            revocation_barrier = Barrier(2)
            revocation_committed = Event()
            revocation_thread_errors: list[BaseException] = []
            revocation_thread: Thread | None = None
            original_guard = control._guard_nl_source_use

            def compact_source_head(head: SourceRightsHead) -> dict[str, object]:
                return {
                    "status": head.status,
                    "rights_revision": head.rights_revision,
                    "grant_event_sha256": head.grant_event_sha256,
                    "current_event_sha256": head.current_event_sha256,
                }

            def commit_revocation_after_preflight() -> None:
                try:
                    revocation_barrier.wait(timeout=30)
                    before = journal.current_head(second_grant.grant_id)
                    assert before.status == "current" and before.rights_revision == 1
                    assert before.current_event_sha256 == second_event
                    late_revocation_witness["before"] = compact_source_head(before)
                    current = control._control_store.get_job(late_job_id)
                    assert current is not None and current.state == "running"
                    revocation_digest = journal.revoke(
                        _signed_revocation(holder, second_grant, second_event)
                    )
                    late_revocations.append(revocation_digest)
                    after = journal.current_head(second_grant.grant_id)
                    assert after.status == "revoked" and after.rights_revision == 2
                    assert after.current_event_sha256 == revocation_digest
                    late_revocation_witness["committed"] = compact_source_head(after)
                except BaseException as exc:
                    revocation_thread_errors.append(exc)
                finally:
                    revocation_committed.set()

            @contextmanager
            def revoke_between_preflight_and_publication(
                context: _ControlNLJobContext,
                *,
                for_model: bool,
                selected_dependency_refs: tuple[ArtifactRef, ...] = (),
            ) -> Iterator[ArtifactRef | None]:
                nonlocal revocation_thread
                is_late_job = context.job.job_id == late_job_id
                is_first_model_preflight = is_late_job and for_model and not late_preflight_witness
                if is_first_model_preflight:
                    with original_guard(
                        context,
                        for_model=for_model,
                        selected_dependency_refs=selected_dependency_refs,
                    ) as selected:
                        yield selected
                    late_preflight_witness.append(
                        {"for_model": True, "result": "passed", "before_revocation": True}
                    )
                    return

                if is_late_job and not for_model and revocation_thread is None:
                    assert late_preflight_witness
                    revocation_thread = Thread(
                        target=commit_revocation_after_preflight,
                        name="source-grant-revocation",
                    )
                    revocation_thread.start()
                    revocation_barrier.wait(timeout=30)
                    if not revocation_committed.wait(timeout=30):
                        raise TimeoutError("source grant revocation did not commit")
                    if revocation_thread_errors:
                        raise AssertionError("source grant revocation failed") from (
                            revocation_thread_errors[0]
                        )
                    reopened_head = SourceRightsJournal(
                        journal_path, holder_keys=keys
                    ).current_head(second_grant.grant_id)
                    assert reopened_head.status == "revoked" and reopened_head.rights_revision == 2
                    late_revocation_witness["reopened"] = compact_source_head(reopened_head)

                try:
                    with original_guard(
                        context,
                        for_model=for_model,
                        selected_dependency_refs=selected_dependency_refs,
                    ) as selected:
                        yield selected
                except Exception as exc:
                    if is_late_job:
                        late_guard_attempts.append(
                            {
                                "for_model": for_model,
                                "revocation_visible": revocation_committed.is_set(),
                                "result": "refused",
                                "reason": (
                                    "source_grant_revoked"
                                    if "source_grant_revoked" in str(exc)
                                    else getattr(exc, "code", type(exc).__name__)
                                ),
                            }
                        )
                    raise
                else:
                    if is_late_job:
                        late_guard_attempts.append(
                            {
                                "for_model": for_model,
                                "revocation_visible": revocation_committed.is_set(),
                                "result": "passed",
                            }
                        )

            with monkeypatch.context() as patch:
                patch.setattr(
                    control,
                    "_guard_nl_source_use",
                    revoke_between_preflight_and_publication,
                )
                try:
                    assert worker.dispatch_once()
                finally:
                    if revocation_thread is not None:
                        revocation_thread.join(timeout=30)
                        assert not revocation_thread.is_alive()
            assert revocation_thread is not None
            assert revocation_committed.is_set()
            assert not revocation_thread_errors, revocation_thread_errors
            late_transitions = queue.list_job_state_transitions(late_job_id)
            assert late_transitions == ["pending", "running", "failed"]
            assert not queue._fetchall(
                "SELECT job_id FROM control_outbox_events WHERE topic=? AND job_id=?",
                ("control.job.completed", late_job_id),
            )
            assert len(late_revocations) == 1
            assert late_preflight_witness == [
                {"for_model": True, "result": "passed", "before_revocation": True}
            ]
            reopened_trace = late_revocation_witness["reopened"]
            assert isinstance(reopened_trace, dict)
            assert reopened_trace["status"] == "revoked"
            assert any(
                not attempt["for_model"]
                and attempt["revocation_visible"]
                and attempt["result"] == "refused"
                and attempt["reason"] == "source_grant_revoked"
                for attempt in late_guard_attempts
            ), late_guard_attempts
        finally:
            assert worker.stop()
        status = reader.get(f"/api/v1/control/jobs/{job_id}")
        assert status.status_code == 200, status.text
        assert status.json()["state"] == "failed", status.text
        assert "source_grant_revoked" in status.text, status.text
        second_result = reader.get(f"/api/v1/control/jobs/{second_job_id}")
        assert second_result.status_code == 200, second_result.text
        limited_job = second_result.json()
        assert limited_job["state"] == "completed", second_result.text
        assert limited_job["error_message"] == "source_grant_revoked"
        assert not limited_job.get("run_id") and not limited_job.get("progress")
        assert active_job["run_id"] not in second_result.text
        assert temporary.require_current(temp_grant.grant_id) == temp_grant
        withheld_output = result_download()
        assert withheld_output.status_code == 403, withheld_output.text[:240]
        assert delivered.content != withheld_output.content
        if managed:
            fresh.state.runtime_container.runtime_api_context.run_index.refresh(force=True)
            revoked_cas = _read(reader, output, raw=True)
            assert revoked_cas.status_code == 403, revoked_cas.text[:240]
            assert delivered.content not in revoked_cas.content
        assert "X-PolicyOS-Delivery-Id" not in withheld_output.headers
        (
            delivery_binding_after_revocation,
            delivery_events_after_revocation,
        ) = temporary.read_delivery_history(projection_delivery_id)
        assert delivery_binding_after_revocation == projection_delivery_binding
        assert delivery_events_after_revocation == projection_delivery_events
        assert delivery_events_after_revocation[-1].receipt == signed_delivery_receipt
        late_result = reader.get(f"/api/v1/control/jobs/{late_job_id}")
        assert len(late_revocations) == 1
        assert late_result.status_code == 200, late_result.text
        assert late_result.json()["state"] == "failed", late_result.text
        assert "source_grant_revoked" in late_result.text, late_result.text
        for ref in refs.values():
            for path in ("content", "download"):
                response = _read(reader, ref, path=path)
                assert response.status_code == 403, response.text
                assert b"synthetic liquidity evidence" not in response.content
        withheld = {
            surface: _read(reader, new_derived, path=surface, raw=surface != "schema")
            for surface in routes
        }
        for response in withheld.values():
            assert response.status_code == 403, response.text
            assert response.json()["code"] == "artifact_source_delivery_refused"
            assert b"reindexed-brief" not in response.content
        public_after = _read(reader, independent, raw=True)
        assert public_after.status_code == 200, public_after.text
        assert public_after.content == tenant_store.get_bytes(independent)
        assert public_after.json()["annual_change_usd"] == public_delta
        for ref in (kept, archived_material):
            assert _read(reader, ref).status_code == 200

    stale = SourceRightsJournal(journal_cut, holder_keys=keys)
    stale_retirement = replace(retirement, journal=stale, delivery=replace(access, rights=stale))
    with pytest.raises(PermissionError, match="retirement_replay_refused"):
        stale_retirement.restore(
            operator=successor,
            reader=user,
            retirement=receipt,
            backup=backup,
            target=work / "stale-restore",
        )
    assert not (work / "stale-restore").exists()
    restored = retirement.restore(
        operator=successor,
        reader=user,
        retirement=receipt,
        backup=backup,
        target=work / "recovered",
    )
    assert target_profile in restored.withheld
    assert new_derived in restored.withheld
    assert archived_material in restored.withheld
    assert kept in restored.admitted and independent in restored.admitted
    assert public_capture in restored.admitted
    assert restored.cas.get_bytes(public_capture) == SOURCE_RESPONSE_BYTES
    _publish_roots(restored.cas, user, (independent, kept), run_id="R_source_restored")
    restored_service = replace(access, cas=restored.cas)
    restored_app = _runtime(
        restored.cas,
        restored_service,
        catalog=catalog,
        provider=provider,
        registry=registry,
        directory=directory,
        source=source,
    )
    with TestClient(restored_app, headers=headers) as restored_reader:
        response = _read(restored_reader, target_profile)
        assert response.status_code in (403, 404), response.text
        assert b"synthetic liquidity evidence" not in response.content
        assert _read(restored_reader, independent, raw=True).content == public_after.content
        assert _read(restored_reader, kept, path="download").content == tenant_store.get_bytes(kept)
    cache.close()
    (tmp_path / "source-lifecycle-witness.json").write_text(
        json.dumps(
            {
                "retirement": receipt.model_dump(mode="json"),
                "first_grant_event": grant_event,
                "holder_public_key": keys[holder_scope].hex(),
                "revoked_job": {
                    "job_id": job_id,
                    "state": status.json()["state"],
                    "reason": "source_grant_revoked",
                },
                "continuation": {
                    "job_id": second_job_id,
                    "state": second_result.json()["state"],
                },
                "late_revoked_job": {
                    "job_id": late_job_id,
                    "state": late_result.json()["state"],
                    "revocation": late_revocations[0],
                    "preflight": late_preflight_witness[0],
                    "guard_attempts": late_guard_attempts,
                    "authority_trace": late_revocation_witness,
                },
                "temporary_projection_delivery": {
                    "delivery_id": projection_delivery_id,
                    "phases_before_revocation": [
                        event.phase for event in projection_delivery_events
                    ],
                    "phases_after_revocation": [
                        event.phase for event in delivery_events_after_revocation
                    ],
                    "recipient_receipt_preserved": (
                        delivery_events_after_revocation[-1].receipt == signed_delivery_receipt
                    ),
                    "new_download_status": withheld_output.status_code,
                    "new_delivery_started": ("X-PolicyOS-Delivery-Id" in withheld_output.headers),
                },
                "stale_index_sha256": sha256(previous_index).hexdigest(),
                "stale_index_ref": target_profile.model_dump(mode="json"),
                "new_derived_consumer": {
                    "artifact_ref": new_derived.model_dump(mode="json"),
                    "selected_dependencies": list(access.dependencies_for(new_derived, scope=user)),
                    "routes": {
                        surface: {
                            "before_status": projections[surface].status_code,
                            "protected_bytes": len(projections[surface].content),
                            "sha256": sha256(projections[surface].content).hexdigest(),
                            "after_status": withheld[surface].status_code,
                            "after_refusal": withheld[surface].json()["code"],
                        }
                        for surface in routes
                    },
                    "expiry_after_schema_headers": {
                        "status": expired.status_code,
                        "bytes": len(expired.content),
                    },
                    "full_lineage_scope_refusal": full_lineage.json()["code"],
                    "unresolved_dependency_write": type(unresolved_write.value).__name__,
                    "missing_source_enrollment_read": held.status_code,
                    "replayed_source_revision": reopened_journal.current_head(
                        grant.grant_id
                    ).model_dump(mode="json"),
                },
                "retained_archive": kept.model_dump(mode="json"),
                "independent_public_calculation": {
                    "source": f"{SOURCE_ENDPOINT}?{SOURCE_QUERY}",
                    "capture_ref": public_capture.model_dump(mode="json"),
                    "calculation_ref": independent.model_dump(mode="json"),
                    "annual_change_usd": public_delta,
                    "fresh_read_sha256": sha256(public_after.content).hexdigest(),
                },
                "admitted": [ref.model_dump(mode="json") for ref in restored.admitted],
                "withheld": [ref.model_dump(mode="json") for ref in restored.withheld],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
