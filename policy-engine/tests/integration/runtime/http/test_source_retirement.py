"""Replay a revoked source through native HTTP, worker, and local CAS recovery."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from polisyos.core.artifacts import (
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
    SourceRightsJournal,
    SourceUseGrant,
    SourceUseRevocation,
)
from polisyos.fabric.security import DataClassification, RetentionPlanner, RetentionScope
from polisyos.runtime.http.app import create_runtime_api_app
from polisyos.runtime.http.services.control_worker import ControlWorker
from polisyos.runtime.http.services.source_recovery import LocalSourceRecovery
from polisyos.runtime.http.services.source_retirement import (
    SourceDeliveryRefusedError,
    SourceRetirementService,
)
from tests._helpers.runtime_http import _finalize_fixture_run
from tests.unit.runtime.http.test_artifact_surface_safety import _authority_payload
from tests.unit.runtime.http.test_temporary_artifact_grants import _LocalPolicy

if TYPE_CHECKING:
    from collections.abc import Iterator

    from fastapi import FastAPI
    from httpx import Response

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


def _revoke(
    journal: SourceRightsJournal,
    signer: Ed25519PrivateKey,
    grant: SourceUseGrant,
    previous: str,
) -> str:
    revoked = SourceUseRevocation(
        grant_id=grant.grant_id,
        grant_event_sha256=previous,
        holder=grant.holder,
        rights_revision=2,
        reason="local_holder_stopped_source",
        issued_at=datetime.now(UTC),
    )
    return journal.revoke(
        SignedSourceUseRevocation(
            revocation=revoked, signature=signer.sign(revoked.signature_payload()).hex()
        )
    )


def _layer(
    store: FileSystemCAS,
    scope: AccessScope,
    label: str,
    *,
    parent: ArtifactRef | None = None,
    historical_origin: ArtifactRef | None = None,
) -> ArtifactRef:
    document = {**_authority_payload(), "fixture": f"{label}: synthetic liquidity evidence"}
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
    provider: SPIFFEIdentityProvider,
    registry: CellRegistry,
    source: PrivateSourceService,
) -> FastAPI:
    return create_runtime_api_app(
        cas_root=store.root,
        core_runs_root=store.root / "runs",
        enable_security_middlewares=True,
        identity_provider=provider,
        cell_registry=registry,
        opa_client=_LocalPolicy(),
        repo_root=_REPO,
        source_retirement=service,
        private_source_service=source,
    )


def _read(client: TestClient, ref: ArtifactRef, *, path: str = "content") -> Response:
    return client.get(
        f"/api/v1/artifacts/{ref.artifact_id}/{path}",
        params={"manifest_profile_sha256": ref.manifest_profile_sha256},
        headers={"Accept": "application/json"},
    )


@pytest.mark.asyncio
async def test_revoked_source_stale_dependents_worker_and_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in {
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
    user = _local_actor(tenant_id, cell.cell_id, subject="source-reviewer")
    original_operator = _local_actor(tenant_id, cell.cell_id, subject="original-retention-owner")
    successor = _local_actor(tenant_id, cell.cell_id, subject="new-retention-owner")
    expires = datetime.now(UTC) + timedelta(hours=1)
    token = jwt.encode(
        {
            "iss": issuer,
            "aud": audience,
            "sub": user.user_sub,
            "tenant_id": user.tenant_id,
            "cell_id": user.cell_id,
            "jti": "source-retirement-reader",
            "iat": datetime.now(UTC) - timedelta(seconds=2),
            "exp": expires,
            "realm_access": {"roles": ["polisyos_admin"]},
            "amr": ["webauthn"],
        },
        user_signer,
        algorithm="EdDSA",
        headers={"kid": kid},
    )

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
    source = PrivateSourceService(
        journal,
        (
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
        ),
    )
    store = FileSystemCAS(tmp_path / "original-cas")
    assert user.cell_id is not None
    tenant_store = store.for_tenant(user.tenant_id, user.cell_id)
    protected = await source.materialize(user, grant, store=tenant_store)
    second_source = await source.materialize(user, second_grant, store=tenant_store)
    snapshot = source.read_snapshot(user, grant, protected, store=tenant_store)
    independent = _layer(tenant_store, user, "public-statistics")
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

    configured_sandbox = store.root / "runs"
    configured_sandbox.mkdir(exist_ok=True)
    _publish_roots(
        store,
        user,
        (*refs.values(), independent, kept, archived_material),
        run_id="R_source_original",
    )
    before_jobs = _runtime(store, access, provider=provider, registry=registry, source=source)
    headers = {"Authorization": f"Bearer {token}"}
    target_profile = refs["search-index"]
    with TestClient(before_jobs, headers=headers) as client:
        for ref in (*refs.values(), independent, kept, archived_material):
            opened = _read(client, ref)
            assert opened.status_code == 200, opened.text
            assert "no-store" in opened.headers.get("Cache-Control", "")
        queued = client.post(
            "/api/v1/control/runs/nl",
            json={
                "request": "Analyze a regional small business liquidity policy.",
                "llm_model": "simulated-qwen",
                "max_iterations": 1,
                "data_source": {"data_snapshot_ref": protected.model_dump(mode="json")},
            },
            headers={"Idempotency-Key": "revoked-before-dispatch"},
        )
        assert queued.status_code == 200, queued.text
        job_id = queued.json()["job_id"]
    # The ordinary client has observed the index/cache before revoke. Archive the
    # exact same bytes and current selected profiles, then leave both untouched.
    backup = work / "pre-revocation"
    tenant_store.export_subgraph(
        (
            protected,
            snapshot.data_ref,
            snapshot.data_schema_ref,
            *refs.values(),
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
    revocation = _revoke(journal, holder, grant, grant_event)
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

    fresh = _runtime(store, access, provider=provider, registry=registry, source=source)
    with TestClient(fresh, headers=headers) as reader:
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
                json={
                    "request": "Recalculate a regional liquidity policy with remaining evidence.",
                    "llm_model": "simulated-qwen",
                    "max_iterations": 1,
                    "data_source": {"data_snapshot_ref": second_source.model_dump(mode="json")},
                },
                headers={"Idempotency-Key": "continue-with-second-source"},
            )
            assert continued.status_code == 200, continued.text
            assert worker.dispatch_once()
            waiting = reader.post(
                "/api/v1/control/runs/nl",
                json={
                    "request": "Run a fresh policy sensitivity calculation.",
                    "llm_model": "simulated-qwen",
                    "max_iterations": 1,
                    "data_source": {"data_snapshot_ref": second_source.model_dump(mode="json")},
                },
                headers={"Idempotency-Key": "revoke-at-native-job-publication"},
            )
            assert waiting.status_code == 200, waiting.text
            late_job_id = waiting.json()["job_id"]
            late_revocations: list[str] = []
            original_guard = control._guard_nl_source_use

            @contextmanager
            def revoke_before_commit(
                context: _ControlNLJobContext, *, for_model: bool
            ) -> Iterator[ArtifactRef | None]:
                if not for_model and context.job.job_id == late_job_id and not late_revocations:
                    current = control._control_store.get_job(late_job_id)
                    assert current is not None and current.state == "running"
                    late_revocations.append(_revoke(journal, holder, second_grant, second_event))
                with original_guard(context, for_model=for_model) as selected:
                    yield selected

            with monkeypatch.context() as patch:
                patch.setattr(control, "_guard_nl_source_use", revoke_before_commit)
                assert worker.dispatch_once()
        finally:
            assert worker.stop()
        status = reader.get(f"/api/v1/control/jobs/{job_id}")
        assert status.status_code == 200, status.text
        assert status.json()["state"] == "failed", status.text
        assert "source_grant_revoked" in status.text, status.text
        second_job_id = continued.json()["job_id"]
        second_result = reader.get(f"/api/v1/control/jobs/{second_job_id}")
        assert second_result.status_code == 200, second_result.text
        assert second_result.json()["state"] == "completed", second_result.text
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
        for ref in (independent, kept, archived_material):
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
    assert archived_material in restored.withheld
    assert kept in restored.admitted and independent in restored.admitted
    _publish_roots(restored.cas, user, (independent, kept), run_id="R_source_restored")
    restored_service = replace(access, cas=restored.cas)
    restored_app = _runtime(
        restored.cas,
        restored_service,
        provider=provider,
        registry=registry,
        source=source,
    )
    with TestClient(restored_app, headers=headers) as restored_reader:
        response = _read(restored_reader, target_profile)
        assert response.status_code in (403, 404), response.text
        assert b"synthetic liquidity evidence" not in response.content
        assert _read(restored_reader, kept, path="download").content == tenant_store.get_bytes(kept)
    cache.close()
    (tmp_path / "source-lifecycle-witness.json").write_text(
        json.dumps(
            {
                "retirement": receipt.model_dump(mode="json"),
                "first_grant_event": grant_event,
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
                },
                "stale_index_sha256": sha256(previous_index).hexdigest(),
                "retained_archive": kept.model_dump(mode="json"),
                "admitted": [ref.model_dump(mode="json") for ref in restored.admitted],
                "withheld": [ref.model_dump(mode="json") for ref in restored.withheld],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
