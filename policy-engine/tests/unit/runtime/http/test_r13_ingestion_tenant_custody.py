from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar

import pytest

from polisyos.core.artifacts.manifest import ArtifactID, ArtifactRef
from polisyos.core.contracts.fabric import IngestionExecutionContext
from polisyos.core.security.identity import PolicyOSRole
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.fabric.connectors.base import (
    BaseConnector,
    ConnectionConfig,
    ConnectionHandle,
    HealthStatus,
)
from polisyos.fabric.connectors.cache import ResultSerializer
from polisyos.fabric.connectors.registry import ConnectorRegistry
from polisyos.fabric.connectors.testing.simulator import (
    APISimulator,
    SimulatorFixture,
    _canonicalize_url,
    _request_hash,
)
from polisyos.fabric.connectors.types import ValidationResult
from polisyos.fabric.data_plane.replay_store import RecordSession, ReplayStore
from polisyos.ir.connectors import (
    ConnectorCapability,
    ConnectorMetadataSpec,
    DataVersion,
    FetchResult,
    QualityTier,
    TrustLevel,
    VersionStrategy,
    capabilities_from_flags,
)
from polisyos.runtime.http.services.control import ControlPlaneService
from tests._helpers.runtime_http import build_runtime_api_env, close_runtime_api_env
from tests.unit.runtime.http.test_control_api import _with_fresh_step_up
from tests.unit.runtime.http.test_runtime_api_authz import (
    _AllowOPA,
    _build_secure_client,
    _claims,
    _fixture_bearer,
)

_CONNECTOR_ID = "test.r13_tenant_custody@1.0.0"
_DATASET_ID = "rows"
_URL = "https://r13-custody.invalid/rows"


@pytest.fixture
def runtime_api_env(tmp_path):
    env = build_runtime_api_env(tmp_path, include_test_client=True)
    try:
        yield env
    finally:
        close_runtime_api_env(env)


class _TenantCustodyReplayConnector(BaseConnector[list[dict[str, Any]]]):
    connector_id: ClassVar[str] = "r13_tenant_custody"
    capabilities: ClassVar[ConnectorCapability] = ConnectorCapability.FULL_FETCH
    metadata: ClassVar[Any] = ConnectorMetadataSpec(
        connector_id="r13_tenant_custody",
        version="1.0.0",
        namespace="test",
        source_name="R13 tenant custody replay fixture",
        source_organization="PolicyOS test fixture",
        trust_level=TrustLevel.MEDIUM,
        quality_tier=QualityTier.SILVER,
        capabilities=capabilities_from_flags(ConnectorCapability.FULL_FETCH),
    )

    async def connect(self, config: ConnectionConfig) -> ConnectionHandle:
        return self._create_handle(config)

    async def disconnect(self, handle: ConnectionHandle) -> None:
        del handle

    async def health_check(self, handle: ConnectionHandle) -> HealthStatus:
        del handle
        return HealthStatus(healthy=True, message="replay fixture")

    async def fetch(self, handle: ConnectionHandle, request: Any) -> Any:
        del request
        import aiohttp

        async with aiohttp.ClientSession() as session, session.get(handle.config.url) as response:
            rows = await response.json()
        payload = json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()
        digest = "sha256:" + hashlib.sha256(payload).hexdigest()
        return FetchResult(
            data=rows,
            row_count=len(rows),
            schema_id="test.r13.tenant-custody",
            schema_version="1.0.0",
            version=DataVersion(
                strategy=VersionStrategy.CONTENT_HASH,
                value=digest,
                timestamp=datetime.now(UTC),
                content_hash=digest,
            ),
            fetched_at=datetime.now(UTC),
            completeness=1.0,
            quality_tier=QualityTier.SILVER,
        )

    @classmethod
    def validate_config(cls, config: ConnectionConfig):
        del config
        return ValidationResult.success()


def _auth_headers(token: str, tenant_id: str, *, client: Any) -> dict[str, str]:
    headers = _with_fresh_step_up(
        client,
        {
            "Authorization": f"Bearer {token}",
            "X-Tenant-ID": tenant_id,
        },
    )
    return headers


@pytest.fixture
def _r13_registered_connector(runtime_api_env: Any) -> ConnectorRegistry:
    del runtime_api_env
    registry = ConnectorRegistry.get_instance(bootstrap=False)
    registry.register(
        _TenantCustodyReplayConnector,
        config=ConnectionConfig(url=_URL),
    )
    yield registry
    ConnectorRegistry.reset_instance()


@pytest.mark.usefixtures("_r13_registered_connector")
def test_served_replay_reads_owner_session_and_denies_foreign_tenant(
    runtime_api_env: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, cell, provider = _build_secure_client(
        runtime_api_env,
        opa_client=_AllowOPA(),
        claims_by_token={},
        raise_server_exceptions=False,
    )
    token_a = _fixture_bearer("r13-custody-tenant-a")
    token_b = _fixture_bearer("r13-custody-tenant-b")
    tenant_a = runtime_api_env["tenant_a"]
    tenant_b = runtime_api_env["tenant_b"]
    provider.put_claim(
        token_a,
        _claims(
            tenant_id=tenant_a,
            cell_id=cell.cell_id,
            jti="jwt-r13-custody-a",
            roles=frozenset({PolicyOSRole.ANALYST}),
        ),
    )
    provider.put_claim(
        token_b,
        _claims(
            tenant_id=tenant_b,
            cell_id=cell.cell_id,
            jti="jwt-r13-custody-b",
            roles=frozenset({PolicyOSRole.ANALYST}),
        ),
    )

    import polisyos.fabric.connectors.testing.simulator as simulator_module

    simulator_instances: list[APISimulator] = []
    original_simulator = simulator_module.APISimulator

    def capture_simulator(**kwargs: Any) -> APISimulator:
        simulator = original_simulator(**kwargs)
        simulator_instances.append(simulator)
        return simulator

    monkeypatch.setattr(simulator_module, "APISimulator", capture_simulator)
    request_url = _canonicalize_url(_URL, None)
    request_hash = _request_hash("GET", request_url, "none", b"")
    response_body = b'[{"value": 1, "marker": "r13-tenant-a-replay"}]'
    session = RecordSession(
        session_id="r13-tenant-a-owner-session",
        fixtures=[
            SimulatorFixture(
                status_code=200,
                headers={"Content-Type": "application/json"},
                body=base64.b64encode(response_body).decode("ascii"),
                captured_at="2026-09-28T00:00:00+00:00",
                request_url=request_url,
                request_method="GET",
                request_hash=request_hash,
                request_body_kind="none",
                request_body="",
                connector_id=_CONNECTOR_ID,
                dataset_id=_DATASET_ID,
            ).to_dict()
        ],
        connector_datasets=[{"connector_id": _CONNECTOR_ID, "dataset_id": _DATASET_ID}],
        recorded_at="2026-09-28T00:00:00+00:00",
    )

    with client:
        container = client.app.state.runtime_container
        assert isinstance(container.control_service, ControlPlaneService)
        store = container.runtime_api_context.store
        assert container.control_service._artifact_store is store
        with tenant_scope(None, tenant_id=tenant_a, cell_id=cell.cell_id):
            session_ref = ReplayStore(store).save_record_session(session)
        assert session_ref.manifest_profile_sha256 is not None

        def post(token: str, tenant_id: str):
            headers = _auth_headers(token, tenant_id, client=client)
            return client.post(
                "/api/v1/control/data/ingest",
                headers=headers,
                json={
                    "datasets": [{"connector_id": _CONNECTOR_ID, "dataset_id": _DATASET_ID}],
                    "source": "r13-tenant-custody",
                    "license_name": "MIT",
                    "execution_mode": "batch_full",
                    "produce_data_snapshot": False,
                    "replay_selected_ref": session_ref.model_dump(mode="json"),
                },
            )

        response_a = post(token_a, tenant_a)
        assert response_a.status_code == 200
        body_a = response_a.json()
        assert body_a["status"] == "completed"
        assert body_a["mode_effective"] == "replay"
        assert body_a["datasets_fetched"] == 1
        assert body_a["evidence_bundle_ref"] is not None
        assert len(simulator_instances) == 1
        assert simulator_instances[0].call_count == 1
        assert simulator_instances[0].call_log[0]["url"] == request_url
        assert simulator_instances[0].call_log[0]["hash"] == request_hash

        response_b = post(token_b, tenant_b)
        assert response_b.status_code == 403
        assert response_b.headers.get("content-type", "").startswith("application/problem+json")
        assert response_b.json()["code"] == "ingestion_artifact_ownership_denied"
        assert len(simulator_instances) == 1
        assert simulator_instances[0].call_count == 1


def _read_connector_cache_row(index_path: Path) -> tuple[str, str, str]:
    assert index_path.is_file(), f"served ingestion did not create {index_path}"
    with closing(sqlite3.connect(index_path.as_uri() + "?mode=ro", uri=True)) as connection:
        rows = connection.execute(
            "SELECT cache_key, payload_artifact_id, dataset_id FROM cache_entries"
        ).fetchall()
    assert len(rows) == 1
    return tuple(str(value) for value in rows[0])


def _replay_execution_context_from_response(
    store: Any,
    body: dict[str, Any],
    *,
    tenant_id: str,
    cell_id: str,
    selected_session: RecordSession,
) -> IngestionExecutionContext:
    from polisyos.core.artifacts import load_core_json_artifact
    from polisyos.core.contracts.fabric import EvidenceBundle

    selected_ref = ArtifactRef.model_validate(body["record_session_selected_ref"])
    assert body["record_session_selected_ref"] == selected_ref.model_dump(mode="json")
    evidence_ref = ArtifactRef.model_validate(body["evidence_bundle_selected_ref"])
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        evidence = EvidenceBundle.model_validate(load_core_json_artifact(store, evidence_ref))
    context = evidence.execution_context
    assert context is not None and context.mode == "replay"
    expected_context = IngestionExecutionContext(
        mode="replay",
        capture_session_id=selected_session.session_id,
        selected_record_session_ref=selected_ref,
    )
    assert context == expected_context
    return context


def _replay_cache_index_path(
    store_root: Path, tenant_id: str, execution_context: IngestionExecutionContext
) -> Path:
    from polisyos.core.canon import fingerprint

    context_fingerprint = fingerprint(execution_context.model_dump(mode="json"))
    namespace = f"connector_cache.execution.replay.{context_fingerprint}"
    return store_root / "tenants" / tenant_id / namespace / "cache_index.sqlite3"


def _read_connector_cache_marker(
    store: Any,
    row: tuple[str, str, str],
    *,
    tenant_id: str,
    cell_id: str,
) -> str:
    _cache_key, payload_artifact_id, _dataset_id = row
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        result = ResultSerializer.deserialize(
            store.get_bytes(ArtifactID.model_validate(payload_artifact_id))
        )
    assert isinstance(result.data, list) and len(result.data) == 1
    return str(result.data[0]["marker"])


@pytest.mark.usefixtures("_r13_registered_connector")
def test_served_replay_keeps_connector_cache_sidecars_tenant_local(
    runtime_api_env: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Recompute tenant-local cache writes from fixture-supplied auth claims.

    P37: tenant identity and authorization are fixture-supplied inputs from the
    test auth provider, not evidence of production identity issuance. The served
    responses, sidecar paths/index entries, and payload bytes are recomputed
    from runtime behavior. Production identity issuance and independent cache
    reader isolation remain not_established.
    """
    client, cell, provider = _build_secure_client(
        runtime_api_env,
        opa_client=_AllowOPA(),
        claims_by_token={},
        raise_server_exceptions=False,
    )
    token_a = _fixture_bearer("r13-cache-sidecar-tenant-a")
    token_b = _fixture_bearer("r13-cache-sidecar-tenant-b")
    tenant_a = str(runtime_api_env["tenant_a"])
    tenant_b = str(runtime_api_env["tenant_b"])
    provider.put_claim(
        token_a,
        _claims(
            tenant_id=tenant_a,
            cell_id=cell.cell_id,
            jti="jwt-r13-cache-sidecar-a",
            roles=frozenset({PolicyOSRole.ANALYST}),
        ),
    )
    provider.put_claim(
        token_b,
        _claims(
            tenant_id=tenant_b,
            cell_id=cell.cell_id,
            jti="jwt-r13-cache-sidecar-b",
            roles=frozenset({PolicyOSRole.ANALYST}),
        ),
    )

    import polisyos.fabric.connectors.testing.simulator as simulator_module

    simulators: list[APISimulator] = []
    original_simulator = simulator_module.APISimulator

    def capture_simulator(**kwargs: Any) -> APISimulator:
        simulator = original_simulator(**kwargs)
        simulators.append(simulator)
        return simulator

    monkeypatch.setattr(simulator_module, "APISimulator", capture_simulator)
    request_url = _canonicalize_url(_URL, None)
    request_hash = _request_hash("GET", request_url, "none", b"")

    def persist_session(
        store: Any, *, tenant_id: str, marker: str
    ) -> tuple[ArtifactRef, RecordSession]:
        response_body = json.dumps([{"value": 1, "marker": marker}], separators=(",", ":")).encode(
            "utf-8"
        )
        session = RecordSession(
            session_id=f"r13-{tenant_id}-cache-session",
            fixtures=[
                SimulatorFixture(
                    status_code=200,
                    headers={"Content-Type": "application/json"},
                    body=base64.b64encode(response_body).decode("ascii"),
                    captured_at="2026-09-28T00:00:00+00:00",
                    request_url=request_url,
                    request_method="GET",
                    request_hash=request_hash,
                    request_body_kind="none",
                    request_body="",
                    connector_id=_CONNECTOR_ID,
                    dataset_id=_DATASET_ID,
                ).to_dict()
            ],
            connector_datasets=[{"connector_id": _CONNECTOR_ID, "dataset_id": _DATASET_ID}],
            recorded_at="2026-09-28T00:00:00+00:00",
        )
        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell.cell_id):
            ref = ReplayStore(store).save_record_session(session)
        assert ref.manifest_profile_sha256 is not None
        return ref, session

    def post(client: Any, token: str, tenant_id: str, selected_ref: ArtifactRef):
        return client.post(
            "/api/v1/control/data/ingest",
            headers=_auth_headers(token, tenant_id, client=client),
            json={
                "datasets": [{"connector_id": _CONNECTOR_ID, "dataset_id": _DATASET_ID}],
                "source": "r13-cache-sidecar",
                "license_name": "MIT",
                "execution_mode": "batch_full",
                "produce_data_snapshot": False,
                "replay_selected_ref": selected_ref.model_dump(mode="json"),
            },
        )

    with client:
        container = client.app.state.runtime_container
        assert isinstance(container.control_service, ControlPlaneService)
        store = container.runtime_api_context.store
        assert container.control_service._artifact_store is store
        store_root = Path(store.root).resolve()
        assert store_root == Path(runtime_api_env["cas_root"]).resolve()
        session_a_ref, session_a = persist_session(
            store, tenant_id=tenant_a, marker="tenant-a-cache-payload"
        )
        session_b_ref, session_b = persist_session(
            store, tenant_id=tenant_b, marker="tenant-b-cache-payload"
        )

        response_a_first = post(client, token_a, tenant_a, session_a_ref)
        assert response_a_first.status_code == 200, response_a_first.text
        body_a_first = response_a_first.json()
        assert body_a_first["status"] == "completed"
        context_a = _replay_execution_context_from_response(
            store,
            body_a_first,
            tenant_id=tenant_a,
            cell_id=cell.cell_id,
            selected_session=session_a,
        )
        assert context_a.capture_session_id == session_a.session_id
        assert context_a.selected_record_session_ref == session_a_ref
        index_a = _replay_cache_index_path(store_root, tenant_a, context_a)
        assert index_a.is_relative_to(store_root / "tenants" / tenant_a)
        assert index_a.parent.name.startswith("connector_cache.execution.replay.")
        row_a_first = _read_connector_cache_row(index_a)
        assert row_a_first[2] == _DATASET_ID
        assert (
            _read_connector_cache_marker(
                store, row_a_first, tenant_id=tenant_a, cell_id=cell.cell_id
            )
            == "tenant-a-cache-payload"
        )

        # Same-tenant control: a repeated served request remains usable and the
        # one logical cache key still resolves to tenant A's own result.
        response_a_again = post(client, token_a, tenant_a, session_a_ref)
        assert response_a_again.status_code == 200, response_a_again.text
        body_a_again = response_a_again.json()
        assert body_a_again["status"] == "completed"
        context_a_again = _replay_execution_context_from_response(
            store,
            body_a_again,
            tenant_id=tenant_a,
            cell_id=cell.cell_id,
            selected_session=session_a,
        )
        assert context_a_again == context_a
        assert _replay_cache_index_path(store_root, tenant_a, context_a_again) == index_a
        row_a_control = _read_connector_cache_row(index_a)
        assert row_a_control[0] == row_a_first[0]
        assert (
            _read_connector_cache_marker(
                store, row_a_control, tenant_id=tenant_a, cell_id=cell.cell_id
            )
            == "tenant-a-cache-payload"
        )

        # Tenant B's response is bound to its own session and execution cache.
        # Both tenant-qualified cache paths are asserted below; the companion
        # custody test denies replay of tenant A's selected reference by tenant B.
        response_b = post(client, token_b, tenant_b, session_b_ref)
        assert response_b.status_code == 200, response_b.text
        body_b = response_b.json()
        assert body_b["status"] == "completed"
        context_b = _replay_execution_context_from_response(
            store,
            body_b,
            tenant_id=tenant_b,
            cell_id=cell.cell_id,
            selected_session=session_b,
        )
        assert context_b.capture_session_id == session_b.session_id
        assert context_b.selected_record_session_ref == session_b_ref
        index_b = _replay_cache_index_path(store_root, tenant_b, context_b)
        assert index_b.is_relative_to(store_root / "tenants" / tenant_b)
        assert index_b.parent.name.startswith("connector_cache.execution.replay.")
        assert index_a != index_b
        row_a_after_b = _read_connector_cache_row(index_a)
        row_b = _read_connector_cache_row(index_b)
        assert row_a_after_b == row_a_control
        assert row_b[0] == row_a_control[0]
        assert row_b[1] != row_a_control[1]
        assert (
            _read_connector_cache_marker(
                store, row_a_after_b, tenant_id=tenant_a, cell_id=cell.cell_id
            )
            == "tenant-a-cache-payload"
        )
        assert (
            _read_connector_cache_marker(store, row_b, tenant_id=tenant_b, cell_id=cell.cell_id)
            == "tenant-b-cache-payload"
        )
        assert len(simulators) == 3
        assert all(simulator.call_count == 1 for simulator in simulators)
