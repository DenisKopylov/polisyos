from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar, Literal

import pytest

from polisyos.core.artifacts.manifest import ArtifactID, ArtifactRef
from polisyos.core.artifacts.ownership import ArtifactOwnershipError
from polisyos.core.artifacts.protocol import ArtifactStore
from polisyos.core.canon import from_canonical_bytes
from polisyos.core.contracts.fabric import EvidenceBundle, EvidenceBundleRef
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
    FetchRequest,
    FetchResult,
    QualityTier,
    TrustLevel,
    VersionStrategy,
    capabilities_from_flags,
)
from tests.unit.runtime.http.test_control_api import (
    _secure_control_client,
    _with_fresh_step_up,
)

_CONNECTOR_ID = "test.b88_served_replay@1.0.0"
_DATASET_ID = "rows"
_URL = "https://b88-replay.invalid/rows"


@pytest.fixture(scope="module")
def _b88_catalog_selection(tmp_path_factory: pytest.TempPathFactory, pytestconfig: pytest.Config):
    """Keep one published fixture owner alive for the served-replay cases."""
    from polisyos.runtime.quality.substrate_registry import (
        CatalogServingSourceSelection,
        default_substrate_catalog_paths,
    )
    from tests._helpers.catalog_source_admission import _write_substrate_catalog_fixture
    from tests._helpers.published_catalog_fixture import _build_complete_published_fixture

    owner_patch = pytest.MonkeyPatch()
    published_fixture: Any | None = None
    try:
        owner_root = tmp_path_factory.mktemp("b88-catalog-owner")
        _write_substrate_catalog_fixture(owner_root)
        owner_paths = default_substrate_catalog_paths(
            Path(pytestconfig.rootpath).resolve(strict=True),
            source_owner_root=owner_root,
        )
        # Keep the synthetic dynamic L5 registry clear of duplicate epoch regimes.
        owner_paths.schema_regime_registry_path.write_text('{"regimes": {}}\n', encoding="utf-8")
        published_fixture = _build_complete_published_fixture(owner_root / "published", owner_patch)
        selection = CatalogServingSourceSelection(
            snapshot_root=published_fixture.snapshot_root,
            source_owner_root=owner_root,
            catalog_run_profile="prod_full",
        )

        # Only the published owner is shared; the function fixtures below create
        # each case's Runtime app, SQL state, and CAS after cache isolation is active.
        yield selection
    finally:
        try:
            if published_fixture is not None:
                try:
                    published_fixture.producer_graph.close()
                finally:
                    published_fixture.close()
        finally:
            owner_patch.undo()


def _build_b88_runtime_env(
    tmp_path: Path,
    pytestconfig: pytest.Config,
    monkeypatch: pytest.MonkeyPatch,
    catalog_selection: object,
) -> dict[str, object]:
    from tests._helpers import runtime_http

    if runtime_http.TestClient is None:  # pragma: no cover
        pytest.skip("fastapi is not installed")
    env = runtime_http.build_runtime_api_env_with_fixture_catalog(
        tmp_path,
        include_test_client=True,
        app_kwargs={
            "repo_root": Path(pytestconfig.rootpath).resolve(strict=True),
            "catalog_source_selection": catalog_selection,
        },
        monkeypatch=monkeypatch,
    )
    if "_runtime_http_catalog_fixture" in env:
        runtime_http.close_runtime_api_env(env)
        raise AssertionError("b88_case_rebuilt_published_catalog")
    selected = env["app"].state.runtime_container.config.catalog_source_selection
    if selected is not catalog_selection:
        runtime_http.close_runtime_api_env(env)
        raise AssertionError("b88_case_changed_catalog_selection")
    return env


@pytest.fixture
def runtime_api_env(
    tmp_path: Path,
    pytestconfig: pytest.Config,
    monkeypatch: pytest.MonkeyPatch,
    _b88_catalog_selection: object,
):
    """Open an isolated app against the module-owned immutable Catalog."""
    from tests._helpers.runtime_http import close_runtime_api_env

    env = _build_b88_runtime_env(tmp_path, pytestconfig, monkeypatch, _b88_catalog_selection)
    try:
        yield env
    finally:
        close_runtime_api_env(env)


@pytest.fixture
def ingestion_runtime_env(
    tmp_path: Path,
    pytestconfig: pytest.Config,
    monkeypatch: pytest.MonkeyPatch,
    _b88_catalog_selection: object,
):
    """Use the served-ingestion API with an explicitly owned Catalog source."""
    from tests._helpers.runtime_http import close_runtime_api_env

    env = _build_b88_runtime_env(
        tmp_path / "direct-ingestion",
        pytestconfig,
        monkeypatch,
        _b88_catalog_selection,
    )
    try:
        yield env
    finally:
        close_runtime_api_env(env)


class _HTTPReplayConnector(BaseConnector[list[dict[str, Any]]]):
    connector_id: ClassVar[str] = "b88_served_replay"
    capabilities: ClassVar[ConnectorCapability] = ConnectorCapability.FULL_FETCH
    metadata: ClassVar[ConnectorMetadataSpec] = ConnectorMetadataSpec(
        connector_id="b88_served_replay",
        version="1.0.0",
        namespace="test",
        source_name="B88 served replay fixture",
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
        return HealthStatus(healthy=True, message="fixture connector")

    async def fetch(
        self,
        handle: ConnectionHandle,
        request: FetchRequest,
    ) -> FetchResult[list[dict[str, Any]]]:
        del request
        import aiohttp

        async with aiohttp.ClientSession() as session, session.get(handle.config.url) as response:
            rows = await response.json()
        now = datetime.now(UTC)
        payload = json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()
        digest = "sha256:" + hashlib.sha256(payload).hexdigest()
        return FetchResult(
            data=rows,
            row_count=len(rows),
            schema_id="test.b88.served-replay",
            schema_version="1.0.0",
            version=DataVersion(
                strategy=VersionStrategy.CONTENT_HASH,
                value=digest,
                timestamp=now,
                content_hash=digest,
            ),
            fetched_at=now,
            completeness=1.0,
            quality_tier=QualityTier.BRONZE,
        )

    @classmethod
    def validate_config(cls, config: ConnectionConfig) -> ValidationResult:
        del config
        return ValidationResult.success()


@pytest.fixture(autouse=True)
def _fresh_connector_registry():
    ConnectorRegistry.reset_instance()
    ConnectorRegistry.get_instance(bootstrap=False)
    yield
    ConnectorRegistry.reset_instance()


def _register_connector() -> ConnectorRegistry:
    registry = ConnectorRegistry.get_instance(bootstrap=False)
    registry.register(_HTTPReplayConnector, config=ConnectionConfig(url=_URL))
    return registry


def _persist_session(
    store: ArtifactStore, *, response_body: bytes | None
) -> tuple[ArtifactRef, str]:
    request_url = _canonicalize_url(_URL, None)
    request_hash = _request_hash("GET", request_url, "none", b"")
    fixtures: list[dict[str, Any]] = []
    if response_body is not None:
        fixture = SimulatorFixture(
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
        )
        fixtures.append(fixture.to_dict())
    ref = ReplayStore(store).save_record_session(
        RecordSession(
            session_id="b88-served-replay-session",
            fixtures=fixtures,
            connector_datasets=[{"connector_id": _CONNECTOR_ID, "dataset_id": _DATASET_ID}],
            recorded_at="2026-09-28T00:00:00+00:00",
        )
    )
    return ref, request_hash


def _persist_v1_session(store: ArtifactStore) -> ArtifactRef:
    from polisyos.core.artifacts import ArtifactWriteOptions, SchemaInfo
    from polisyos.core.canon import CanonSpec

    return store.put_json(
        RecordSession(session_id="b88-served-replay-v1").to_dict(),
        ArtifactWriteOptions(
            kind="fabric.record_session",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.fabric.RecordSession", version="1.0"),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )


def _capture_replay(monkeypatch: pytest.MonkeyPatch):
    import aiohttp

    from polisyos.fabric.connectors.testing import simulator as simulator_module

    simulators: list[APISimulator] = []
    native_requests: list[tuple[str, str]] = []
    original_simulator = simulator_module.APISimulator

    def capture_simulator(**kwargs: Any) -> APISimulator:
        simulator = original_simulator(**kwargs)
        simulators.append(simulator)
        return simulator

    async def forbid_native_request(self, method: str, url: str, **kwargs: Any):
        del self, kwargs
        native_requests.append((method, str(url)))
        raise AssertionError("replay must not reach the native network transport")

    monkeypatch.setattr(aiohttp.ClientSession, "_request", forbid_native_request)
    monkeypatch.setattr(simulator_module, "APISimulator", capture_simulator)
    return simulators, native_requests


def _post_ingest(
    client,
    headers,
    *,
    intent_key: str,
    source: str = "test",
    record_mode: bool = False,
    replay_selected_ref: dict[str, Any] | None = None,
):
    return client.post(
        "/api/v1/control/data/ingest",
        headers=_with_fresh_step_up(
            client,
            {**headers, "Idempotency-Key": intent_key},
        ),
        json={
            "datasets": [{"connector_id": _CONNECTOR_ID, "dataset_id": _DATASET_ID}],
            "source": source,
            "license_name": "MIT",
            "execution_mode": "batch_full",
            "produce_data_snapshot": False,
            "record_mode": record_mode,
            **(
                {"replay_selected_ref": replay_selected_ref}
                if replay_selected_ref is not None
                else {}
            ),
        },
    )


def _assert_evidence_contains_source_bytes(
    store: ArtifactStore, evidence_bundle_ref: str, marker: bytes
) -> None:
    bundle_ref = evidence_bundle_ref
    if not bundle_ref.startswith("sha256:"):
        bundle_ref = f"sha256:{bundle_ref}"
    bundle_id = ArtifactID.model_validate(bundle_ref)
    bundle = EvidenceBundle.model_validate(from_canonical_bytes(store.get_bytes(bundle_id)))
    assert bundle.sources
    assert bundle.provenance_ref is not None

    matching_sources = []
    for source_ref in bundle.sources:
        source_id = ArtifactID.model_validate(source_ref.artifact_id)
        payload = store.get_bytes(source_id)
        if marker in payload:
            matching_sources.append(source_id)
    assert len(matching_sources) == 1
    assert store.get_bytes(matching_sources[0])


def test_served_replay_loads_the_cas_session_and_binds_fixture_output_to_evidence(
    runtime_api_env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = _register_connector()
    del registry
    fixture_body = b'[{"value":714,"marker":"b88-served-replay-positive"}]'
    client, cell_id, headers = _secure_control_client(
        runtime_api_env,
        role=PolicyOSRole.ANALYST,
        case_id="b88-served-replay-positive",
    )
    simulators, native_requests = _capture_replay(monkeypatch)
    ordinary_calls: list[bool] = []
    import polisyos.fabric.data_plane.orchestrator as orchestrator_module

    real_ordinary = orchestrator_module.run_orchestrated_ingestion

    def observe_ordinary(**kwargs: Any):
        ordinary_calls.append(True)
        return real_ordinary(**kwargs)

    monkeypatch.setattr(
        orchestrator_module,
        "run_orchestrated_ingestion",
        observe_ordinary,
    )
    with client:
        store = client.app.state.runtime_container.runtime_api_context.store
        with tenant_scope(None, tenant_id=runtime_api_env["tenant_a"], cell_id=cell_id):
            selected_ref, request_hash = _persist_session(store, response_body=fixture_body)
        response = _post_ingest(
            client,
            headers,
            intent_key="b88-positive-selected-replay",
            replay_selected_ref=selected_ref.model_dump(mode="json"),
        )

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "completed"
        assert body["mode_effective"] == "replay"
        assert body["datasets_fetched"] == 1
        assert body["evidence_bundle_ref"] is not None
        assert len(simulators) == 1
        assert simulators[0].call_count == 1
        assert simulators[0].call_log[0]["method"] == "GET"
        assert simulators[0].call_log[0]["url"] == _canonicalize_url(_URL, None)
        assert simulators[0].call_log[0]["hash"] == request_hash
        assert native_requests == []
        assert ordinary_calls == []

        with tenant_scope(None, tenant_id=runtime_api_env["tenant_a"], cell_id=cell_id):
            replayed = ReplayStore(store).load_record_session(selected_ref)
            assert len(replayed.fixtures) == 1
            assert replayed.fixtures[0]["request_hash"] == request_hash
            assert base64.b64decode(replayed.fixtures[0]["body"]) == fixture_body
            _assert_evidence_contains_source_bytes(
                store,
                body["evidence_bundle_ref"],
                b"b88-served-replay-positive",
            )


@pytest.mark.parametrize(
    ("fixture_body", "expected_error"),
    [(None, "missing"), (b"not-json", "corrupt")],
    ids=["missing-request-fixture", "corrupt-response-bytes"],
)
def test_served_replay_fixture_failures_do_not_fall_back_to_ordinary_ingestion(
    runtime_api_env,
    monkeypatch: pytest.MonkeyPatch,
    fixture_body: bytes | None,
    expected_error: str,
) -> None:
    _register_connector()
    client, cell_id, headers = _secure_control_client(
        runtime_api_env,
        role=PolicyOSRole.ANALYST,
        case_id=f"b88-served-replay-{expected_error}",
    )
    simulators, native_requests = _capture_replay(monkeypatch)
    ordinary_calls: list[bool] = []
    import polisyos.fabric.data_plane.orchestrator as orchestrator_module

    def forbidden_ordinary(**kwargs: Any):
        del kwargs
        ordinary_calls.append(True)
        raise RuntimeError("ordinary ingestion is forbidden after replay failure")

    monkeypatch.setattr(
        orchestrator_module,
        "run_orchestrated_ingestion",
        forbidden_ordinary,
    )
    with client:
        store = client.app.state.runtime_container.runtime_api_context.store
        with tenant_scope(None, tenant_id=runtime_api_env["tenant_a"], cell_id=cell_id):
            selected_ref, _request_hash = _persist_session(store, response_body=fixture_body)
        response = _post_ingest(
            client,
            headers,
            intent_key=f"b88-{expected_error}-selected-replay",
            replay_selected_ref=selected_ref.model_dump(mode="json"),
        )

    assert len(simulators) == 1
    assert simulators[0].call_count == 1
    assert simulators[0].call_log[0]["url"] == _canonicalize_url(_URL, None)
    assert native_requests == []
    assert ordinary_calls == []
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "failed"
    assert body["mode_effective"] == "replay"
    assert body["datasets_fetched"] == 0
    assert body["evidence_bundle_ref"] is None


class _FakeResponse:
    def __init__(self, url: str, payload: bytes) -> None:
        self.url = url
        self.status = 200
        self.headers = {"Content-Type": "application/json"}
        self._payload = payload

    async def json(self) -> Any:
        return json.loads(self._payload)

    async def text(self) -> str:
        return self._payload.decode("utf-8")

    async def read(self) -> bytes:
        return self._payload

    def raise_for_status(self) -> None:
        return None

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        del exc_type, exc, tb
        return False


@pytest.mark.parametrize("collision_scope", ["none", "same_tenant", "foreign_tenant"])
def test_served_record_selected_ref_replays_its_exact_response_and_evidence(
    ingestion_runtime_env,
    monkeypatch: pytest.MonkeyPatch,
    collision_scope: Literal["none", "same_tenant", "foreign_tenant"],
) -> None:
    """The served record issuer and reader use the same tenant-bound store."""

    runtime_api_env = ingestion_runtime_env
    legacy_collision = collision_scope != "none"
    _register_connector()
    client, cell_id, headers = _secure_control_client(
        runtime_api_env,
        role=PolicyOSRole.ANALYST,
        case_id="b88-served-record-to-replay",
    )
    import aiohttp

    from polisyos.fabric.connectors.testing import simulator as simulator_module

    raw_body = b'[{"value":716,"marker":"b88-issued-session"}]'
    expected_rows = json.loads(raw_body)
    expected_bytes = json.dumps(expected_rows, sort_keys=True, separators=(",", ":")).encode()
    expected_hash = "sha256:" + hashlib.sha256(expected_bytes).hexdigest()
    canonical_url = _canonicalize_url(_URL, None)
    request_hash = _request_hash("GET", canonical_url, "none", b"")
    native_requests: list[tuple[str, str]] = []
    simulators: list[APISimulator] = []
    original_simulator = simulator_module.APISimulator

    def capture_simulator(**kwargs: Any) -> APISimulator:
        simulator = original_simulator(**kwargs)
        simulators.append(simulator)
        return simulator

    async def exact_record_request(self, method: str, url: str, **kwargs: Any):
        del self, kwargs
        normalized = _canonicalize_url(str(url), None)
        native_requests.append((method, normalized))
        assert (method, normalized) == ("GET", canonical_url)
        return _FakeResponse(normalized, raw_body)

    def forbid_replay_network(self, method: str, url: str, **kwargs: Any):
        del self, kwargs
        native_requests.append((method, str(url)))
        raise AssertionError("replay attempted an unrecorded network request")

    monkeypatch.setattr(simulator_module, "APISimulator", capture_simulator)
    monkeypatch.setattr(aiohttp.ClientSession, "_request", exact_record_request)
    if legacy_collision:
        from polisyos.fabric.ingestion import ingestion as ingestion_module

        original_save = ReplayStore.save_record_session
        original_evidence_write = ingestion_module.persist_evidence_bundle

        def default_writer(store):
            return (
                store.for_tenant(runtime_api_env["tenant_b"], cell_id=cell_id)
                if collision_scope == "foreign_tenant"
                else store
            )

        def save_after_legacy(self, session, **kwargs):
            from polisyos.core.artifacts import PutOptions, SchemaInfo
            from polisyos.core.canon import CanonSpec

            default_writer(self._store).put_json(
                session.to_dict(),
                PutOptions(
                    kind="fabric.record_session",
                    media_type="application/json",
                    schema=SchemaInfo(name="polisyos.fabric.RecordSession", version="1.0"),
                ),
                canon_spec=CanonSpec(forbid_floats=False),
            )
            return original_save(self, session, **kwargs)

        monkeypatch.setattr(ReplayStore, "save_record_session", save_after_legacy)

        def persist_after_unbound_evidence(store, bundle, **kwargs):
            from polisyos.core.artifacts import PutOptions, SchemaInfo

            default_writer(store).put_json(
                bundle.model_dump(),
                PutOptions(
                    kind="fabric.evidence_bundle",
                    media_type="application/json",
                    schema=SchemaInfo(name="fabric.evidence_bundle", version="2.0"),
                ),
            )
            return original_evidence_write(store, bundle, **kwargs)

        monkeypatch.setattr(
            ingestion_module, "persist_evidence_bundle", persist_after_unbound_evidence
        )

    with client:
        container = client.app.state.runtime_container
        store = container.runtime_api_context.store
        assert container.control_service._artifact_store is store

        recorded_response = _post_ingest(
            client,
            headers,
            intent_key="b88-record-issued-session",
            record_mode=True,
        )
        assert recorded_response.status_code == 200
        recorded = recorded_response.json()
        assert recorded["status"] == "completed"
        assert recorded["mode_effective"] == "record"
        assert recorded["datasets_fetched"] == 1
        selected_wire = recorded["record_session_selected_ref"]
        selected_ref = ArtifactRef.model_validate(selected_wire)
        assert "record_ref" not in recorded
        assert selected_ref.manifest_profile_sha256 is not None
        assert selected_ref.kind == "fabric.record_session"
        assert selected_ref.media_type == "application/json"
        assert selected_wire == selected_ref.model_dump(mode="json")
        recorded_evidence = EvidenceBundleRef.model_validate(
            recorded["evidence_bundle_selected_ref"]
        )
        assert recorded_evidence.manifest_profile_sha256 is not None
        assert (recorded["evidence_bundle_ref"] is None) is legacy_collision
        assert native_requests == [("GET", canonical_url)]

        with tenant_scope(None, tenant_id=runtime_api_env["tenant_a"], cell_id=cell_id):
            issued_session = ReplayStore(store).load_record_session(selected_ref)
            assert len(issued_session.fixtures) == 1
            fixture = issued_session.fixtures[0]
            assert fixture["request_method"] == "GET"
            assert fixture["request_url"] == canonical_url
            assert fixture["request_hash"] == request_hash
            assert base64.b64decode(fixture["body"]) == raw_body

        monkeypatch.setattr(aiohttp.ClientSession, "_request", forbid_replay_network)
        wrong_profile = "sha256:" + "0" * 64
        if wrong_profile == selected_ref.manifest_profile_sha256:
            wrong_profile = "sha256:" + "1" * 64
        wrong_wire = selected_ref.model_copy(
            update={"manifest_profile_sha256": wrong_profile}
        ).model_dump(mode="json")
        wrong_profile_response = _post_ingest(
            client,
            headers,
            intent_key="b88-reject-unowned-manifest-profile",
            replay_selected_ref=wrong_wire,
        )
        # No tenant owns the invented profile. Deny that selection before
        # exposing whether the same bytes have a different accessible profile.
        assert wrong_profile_response.status_code == 403, wrong_profile_response.text
        assert wrong_profile_response.json()["code"] == "ingestion_artifact_ownership_denied"
        assert selected_ref.manifest_profile_sha256 not in wrong_profile_response.text
        assert native_requests == [("GET", canonical_url)]
        replay_key = "b88-replay-issued-session"
        replay_response = _post_ingest(
            client,
            headers,
            intent_key=replay_key,
            replay_selected_ref=selected_wire,
        )
        assert replay_response.status_code == 200
        replayed = replay_response.json()
        assert replayed["status"] == "completed"
        assert replayed["mode_effective"] == "replay"
        assert replayed["datasets_fetched"] == 1
        replayed_evidence = EvidenceBundleRef.model_validate(
            replayed["evidence_bundle_selected_ref"]
        )
        assert replayed_evidence.manifest_profile_sha256 is not None
        assert (replayed["evidence_bundle_ref"] is None) is legacy_collision
        assert replayed["record_session_selected_ref"] == selected_wire
        assert "record_ref" not in replayed
        assert native_requests == [("GET", canonical_url)]
        assert len(simulators) == 2
        assert simulators[1].call_count == 1
        assert simulators[1].call_log[0]["hash"] == request_hash

        exact_replay = _post_ingest(
            client,
            headers,
            intent_key=replay_key,
            replay_selected_ref=selected_wire,
        )
        assert exact_replay.status_code == 200
        exact_payload = exact_replay.json()
        original_payload = dict(replayed)
        exact_payload.pop("meta", None)
        original_payload.pop("meta", None)
        assert exact_payload == original_payload
        changed_replay = _post_ingest(
            client,
            headers,
            intent_key=replay_key,
            source="changed-source-for-same-intent",
            replay_selected_ref=selected_wire,
        )
        assert changed_replay.status_code == 409
        assert changed_replay.json()["code"] == "ingestion_intent_body_conflict"
        assert len(simulators) == 2
        assert native_requests == [("GET", canonical_url)]

        corrupt_key = "b88-corrupt-completed-ingestion-intent"
        corrupt_source = _post_ingest(
            client,
            headers,
            intent_key=corrupt_key,
            replay_selected_ref=selected_wire,
        )
        assert corrupt_source.status_code == 200, corrupt_source.text
        intent_id = hashlib.sha256(corrupt_key.encode("ascii")).hexdigest()
        assert (
            container.control_service._control_store._execute(
                "UPDATE runtime_operation_intents SET result_ref_json = ? WHERE intent_id = ?",
                ("not-json", intent_id),
            )
            == 1
        )
        corrupt_replay = _post_ingest(
            client,
            headers,
            intent_key=corrupt_key,
            replay_selected_ref=selected_wire,
        )
        assert corrupt_replay.status_code == 409
        assert corrupt_replay.json()["code"] == "ingestion_intent_unresolved"
        assert len(simulators) == 3
        assert simulators[2].call_count == 1
        assert native_requests == [("GET", canonical_url)]

        with tenant_scope(None, tenant_id=runtime_api_env["tenant_a"], cell_id=cell_id):
            from polisyos.core.artifacts import load_core_json_artifact

            for mode, selected_bundle in (
                ("record", recorded_evidence),
                ("replay", replayed_evidence),
            ):
                bundle = EvidenceBundle.model_validate(
                    load_core_json_artifact(store, selected_bundle)
                )
                manifest = store.get_manifest(selected_bundle)
                assert manifest.inputs
                if collision_scope == "foreign_tenant":
                    with pytest.raises(ArtifactOwnershipError):
                        store.get_manifest(selected_bundle.artifact_id)
                elif legacy_collision:
                    assert store.get_manifest(selected_bundle.artifact_id).inputs == []
                assert len(bundle.sources) == 1
                assert bundle.provenance_ref is not None
                assert bundle.execution_context is not None
                assert bundle.execution_context.mode == mode
                assert bundle.execution_context.capture_session_id == issued_session.session_id
                if mode == "replay":
                    assert bundle.execution_context.selected_record_session_ref == selected_ref
                    assert any(
                        edge.role == "fabric.ingestion.record_session"
                        and edge.artifact_id == selected_ref.artifact_id
                        and edge.manifest_profile_sha256 == selected_ref.manifest_profile_sha256
                        for edge in manifest.inputs
                    )
                source_id = ArtifactID.model_validate(bundle.sources[0].artifact_id)
                result = ResultSerializer.deserialize(store.get_bytes(source_id))
                assert result.data == expected_rows
                assert result.row_count == 1
                assert result.version.content_hash == expected_hash

        with (
            tenant_scope(None, tenant_id=runtime_api_env["tenant_b"], cell_id=cell_id),
            pytest.raises(ArtifactOwnershipError),
        ):
            ReplayStore(store).load_record_session(selected_ref)


def test_served_replay_rejects_id_only_and_v1_selection_without_fallback(
    ingestion_runtime_env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _register_connector()
    client, cell_id, headers = _secure_control_client(
        ingestion_runtime_env,
        role=PolicyOSRole.ANALYST,
        case_id="b88-served-replay-rejects-legacy-selector",
    )
    simulators, native_requests = _capture_replay(monkeypatch)
    ordinary_calls: list[bool] = []
    import polisyos.fabric.data_plane.orchestrator as orchestrator_module

    def forbidden_ordinary(**kwargs: Any):
        del kwargs
        ordinary_calls.append(True)
        raise AssertionError("ordinary ingestion is forbidden for a replay selection")

    monkeypatch.setattr(
        orchestrator_module,
        "run_orchestrated_ingestion",
        forbidden_ordinary,
    )
    with client:
        store = client.app.state.runtime_container.runtime_api_context.store
        with tenant_scope(
            None,
            tenant_id=ingestion_runtime_env["tenant_a"],
            cell_id=cell_id,
        ):
            legacy_ref = _persist_v1_session(store)

        id_only = client.post(
            "/api/v1/control/data/ingest",
            headers=_with_fresh_step_up(
                client,
                {**headers, "Idempotency-Key": "b88-reject-id-only-selector"},
            ),
            json={
                "datasets": [{"connector_id": _CONNECTOR_ID, "dataset_id": _DATASET_ID}],
                "source": "test",
                "license_name": "MIT",
                "execution_mode": "batch_full",
                "produce_data_snapshot": False,
                "replay_ref": str(legacy_ref.artifact_id),
                "record_mode": False,
            },
        )
        assert id_only.status_code == 422

        response = _post_ingest(
            client,
            headers,
            intent_key="b88-reject-unsupported-v1-selector",
            replay_selected_ref=legacy_ref.model_dump(mode="json"),
        )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "failed"
    assert body["mode_effective"] == "replay"
    assert "record_session_schema_unsupported" in body["message"]
    assert native_requests == []
    assert ordinary_calls == []
    assert simulators == []


def test_served_ordinary_ingestion_remains_available_without_replay_reference(
    runtime_api_env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _register_connector()
    client, cell_id, headers = _secure_control_client(
        runtime_api_env,
        role=PolicyOSRole.ANALYST,
        case_id="b88-served-replay-ordinary-control",
    )
    import aiohttp

    import polisyos.fabric.data_plane.orchestrator as orchestrator_module
    from polisyos.fabric.connectors.testing import simulator as simulator_module

    allowed_body = b'[{"value":715,"marker":"b88-ordinary-control"}]'
    observed_requests: list[tuple[str, str]] = []
    ordinary_calls: list[bool] = []
    simulators: list[APISimulator] = []
    original_simulator = simulator_module.APISimulator
    original_ordinary = orchestrator_module.run_orchestrated_ingestion

    def capture_simulator(**kwargs: Any) -> APISimulator:
        simulator = original_simulator(**kwargs)
        simulators.append(simulator)
        return simulator

    async def allow_exact_request(self, method: str, url: str, **kwargs: Any):
        del self, kwargs
        normalized = _canonicalize_url(str(url), None)
        observed_requests.append((method, normalized))
        if method != "GET" or normalized != _canonicalize_url(_URL, None):
            raise AssertionError(f"unexpected ordinary request: {method} {normalized}")
        return _FakeResponse(normalized, allowed_body)

    def observe_ordinary(**kwargs: Any):
        ordinary_calls.append(True)
        return original_ordinary(**kwargs)

    monkeypatch.setattr(aiohttp.ClientSession, "_request", allow_exact_request)
    monkeypatch.setattr(simulator_module, "APISimulator", capture_simulator)
    monkeypatch.setattr(
        orchestrator_module,
        "run_orchestrated_ingestion",
        observe_ordinary,
    )
    with client:
        missing_key = client.post(
            "/api/v1/control/data/ingest",
            headers=_with_fresh_step_up(client, headers),
            json={
                "datasets": [{"connector_id": _CONNECTOR_ID, "dataset_id": _DATASET_ID}],
                "source": "test",
                "license_name": "MIT",
                "execution_mode": "batch_full",
                "produce_data_snapshot": False,
            },
        )
        assert missing_key.status_code == 422
        assert missing_key.json()["code"] == "ingestion_intent_key_required"
        assert ordinary_calls == []

        response = _post_ingest(
            client,
            headers,
            intent_key="b88-ordinary-ingestion-control",
        )
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "completed"
        assert body["mode_effective"] == "batch_full"

        assert body["datasets_fetched"] == 1
        assert body["evidence_bundle_ref"] is not None
        assert ordinary_calls == [True]
        assert simulators == []
        assert observed_requests == [("GET", _canonicalize_url(_URL, None))]
        store = client.app.state.runtime_container.runtime_api_context.store
        with tenant_scope(None, tenant_id=runtime_api_env["tenant_a"], cell_id=cell_id):
            _assert_evidence_contains_source_bytes(
                store,
                body["evidence_bundle_ref"],
                b"b88-ordinary-control",
            )


@pytest.mark.parametrize("case", ["completed", "partial", "foreign_selected"])
def test_served_snapshot_projection_preserves_selected_view_and_partial_withholding(
    ingestion_runtime_env,
    monkeypatch: pytest.MonkeyPatch,
    case: Literal["completed", "partial", "foreign_selected"],
) -> None:
    """Exercise HTTP projection with a doubled producer and actual colliding CAS views."""
    from polisyos.core.artifacts import PutOptions, SchemaInfo, input_ref_from_artifact_ref
    from polisyos.core.contracts.fabric import DataSnapshotRef
    from polisyos.fabric.data_plane.orchestrator import IngestionResult

    env = ingestion_runtime_env
    status = "completed" if case == "foreign_selected" else case
    _register_connector()
    client, cell_id, headers = _secure_control_client(
        env, role=PolicyOSRole.ANALYST, case_id=f"selected-snapshot-{status}"
    )
    with client:
        store = client.app.state.runtime_container.runtime_api_context.store
        with tenant_scope(None, tenant_id=env["tenant_a"], cell_id=cell_id):
            basis = store.put_json(
                {"owned": "basis"},
                PutOptions(kind="test.snapshot_basis", media_type="application/json"),
                return_selected_profile=True,
            )
            payload = {"owned": "snapshot-projection"}
            old = store.put_json(
                payload,
                PutOptions(kind="fabric.data_snapshot", media_type="application/json"),
                return_selected_profile=True,
            )
            selected_writer = (
                store.for_tenant(env["tenant_b"], cell_id=cell_id)
                if case == "foreign_selected"
                else store
            )
            if case == "foreign_selected":
                basis = selected_writer.put_json(
                    {"owned": "foreign-basis"},
                    PutOptions(kind="test.snapshot_basis", media_type="application/json"),
                    return_selected_profile=True,
                )
            selected = DataSnapshotRef.model_validate(
                selected_writer.put_json(
                    payload,
                    PutOptions(
                        kind="fabric.data_snapshot",
                        media_type="application/json",
                        schema=SchemaInfo(name="test.snapshot_projection", version="1.0"),
                        inputs=[input_ref_from_artifact_ref(basis, role="test.basis")],
                    ),
                    return_selected_profile=True,
                ).model_dump()
            )
            assert selected.artifact_id == old.artifact_id
            assert selected.manifest_profile_sha256 != old.manifest_profile_sha256
        result = IngestionResult(datasets_fetched=1, data_snapshot_ref=selected, status=status)
        monkeypatch.setattr(
            "polisyos.fabric.data_plane.orchestrator.run_orchestrated_ingestion",
            lambda **kwargs: result,
        )
        response = _post_ingest(
            client,
            headers,
            intent_key=f"b88-snapshot-projection-{case}",
        )
        if case == "foreign_selected":
            assert response.status_code == 403
            return
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == status
        assert body["data_snapshot_ref"] is None
        if status == "completed":
            returned = DataSnapshotRef.model_validate(body["data_snapshot_selected_ref"])
            assert returned == selected
            with tenant_scope(None, tenant_id=env["tenant_a"], cell_id=cell_id):
                assert store.get_manifest(returned).inputs == [
                    input_ref_from_artifact_ref(basis, role="test.basis")
                ]
        else:
            assert "data_snapshot_selected_ref" not in body
