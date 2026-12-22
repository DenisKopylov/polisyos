from __future__ import annotations

import asyncio
import gc
import json
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pandas as pd
import pytest

from polisyos.core.artifacts.async_store import AsyncArtifactStoreAdapter
from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.canon import from_canonical_bytes
from polisyos.core.contracts.cursor import StreamCheckpoint, StreamLifecycleState, WindowStrategy
from polisyos.fabric.connectors.base import (
    ConnectionConfig,
    ConnectionHandle,
    HealthStatus,
    SourceConnectorValue,
)
from polisyos.fabric.connectors.contracts import (
    ConnectorSchemaContract,
    ContractRegistry,
    DataSchema,
    FieldSpec,
    SchemaType,
    SchemaVersion,
)
from polisyos.fabric.connectors.pool import ConnectionPool, PoolClosedError, PoolConfig
from polisyos.fabric.connectors.registry import ConnectorRegistry
from polisyos.fabric.connectors.sources.event_stream import EventStreamConnector
from polisyos.fabric.data_plane.cursor_store import (
    AsyncCursorStoreAdapter,
    CursorStore,
    CursorStoreError,
)
from polisyos.fabric.data_plane.modes import (
    _sanitize_stream_rows,
    _stream_runtime_options_from_manifest,
)
from polisyos.fabric.data_plane.quarantine import list_quarantine_records
from polisyos.fabric.data_plane.streaming import (
    StreamCapacityError,
    StreamDedupeUnsupported,
    StreamingSourceSession,
    StreamRuntimeOptions,
    StreamSchemaBinding,
    StreamWindowAccumulator,
    iter_record_batches,
    process_stream_dataset,
    resolve_dedupe_key,
)
from polisyos.fabric.data_plane.watermark import WindowPolicy
from polisyos.fabric.quality.processing_guarantees import (
    BackpressurePolicy,
    BackpressureStrategy,
    stream_processing_contract,
)
from polisyos.ir.connectors import FetchRequest
from tests._helpers.source_progress import finite_source_reader

if TYPE_CHECKING:
    from pathlib import Path

    from polisyos.fabric.ingestion.source_progress import FiniteSourceProgressReader


async def _shutdown_singleton_registry_at_test_boundary() -> None:
    """Drain the singleton and fail on any resource the test did not close."""
    registry = ConnectorRegistry._instance
    if registry is None:
        return

    await registry.shutdown_async()
    assert not registry._connection_pools
    assert not registry._pending_startup_cleanup
    assert not registry._stream_owner_leases
    ConnectorRegistry.reset_instance()
    assert ConnectorRegistry._instance is None


@pytest.fixture(autouse=True)
async def _isolate_singleton_registry() -> AsyncIterator[None]:
    """Clean before and after every test without hiding failed pool cleanup."""
    await _shutdown_singleton_registry_at_test_boundary()
    yield
    await _shutdown_singleton_registry_at_test_boundary()


class _Net01StreamingConnector(EventStreamConnector):
    """Controlled stream connector for acquisition and close ownership probes."""

    def __init__(
        self,
        *,
        connector_id: str = EventStreamConnector.connector_id,
        fail_subscribe: bool = False,
        close_failures: int = 0,
        disconnect_failures: int = 0,
    ) -> None:
        self.connector_id = connector_id
        self.fail_subscribe = fail_subscribe
        self.close_failures = close_failures
        self.disconnect_failures = disconnect_failures
        self.disconnect_calls: list[str] = []

    async def connect(self, config: ConnectionConfig) -> ConnectionHandle:
        return ConnectionHandle(connector_id=self.connector_id, config=config)

    async def disconnect(self, handle: ConnectionHandle) -> None:
        self.disconnect_calls.append(handle.session_id)
        if self.disconnect_failures:
            self.disconnect_failures -= 1
            raise RuntimeError("controlled disconnect failure")

    async def health_check(self, handle: ConnectionHandle) -> HealthStatus:
        del handle
        return HealthStatus(healthy=True, message="controlled")

    async def subscribe_stream(self, handle: ConnectionHandle, request: Any) -> object:
        del handle, request
        if self.fail_subscribe:
            raise RuntimeError("controlled subscribe failure")
        return object()

    async def close_stream(self, handle: ConnectionHandle) -> None:
        del handle
        if self.close_failures:
            self.close_failures -= 1
            raise RuntimeError("controlled close failure")


def _versioned_jsonl_owner(
    stream_path: Path,
    *,
    dataset_id: str,
    event_field: str = "message_id",
    partition_key: str = "default",
) -> FiniteSourceProgressReader:
    """Write fixture revision 1, then freeze its independent finite owner view.

    This is explicit test input preparation, before session acquisition. Physical
    redeliveries share one event/version; non-key payload stays candidate. The owner
    file is separate from the actual JSONL transport and remains frozen during
    failure injection/restart. No production identity or completeness is claimed.
    """
    rows = [json.loads(line) for line in stream_path.read_text().splitlines() if line.strip()]
    logical_rows: dict[tuple[object, int], dict[str, Any]] = {}
    for row in rows:
        if event_field == "message_id" and event_field not in row:
            row[event_field] = row["_message_id"]
        assert event_field in row
        assert row.get("source_version", 1) == 1
        row["source_version"] = 1
        key = (row[event_field], row["source_version"])
        # The owner admits identity only; redelivery annotations may differ.
        # Underscored transport annotations are not SourceContract schema fields.
        logical_rows.setdefault(
            key, {name: value for name, value in row.items() if not name.startswith("_")}
        )
    stream_path.write_text(
        "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows), encoding="utf-8"
    )
    return finite_source_reader(
        stream_path.parent / f"owner-{dataset_id}-{partition_key}",
        connector_id="stream.jsonl",
        dataset_id=dataset_id,
        schema_id="fixture.versioned_stream.events",
        snapshots=[("fixture-revision-1", list(logical_rows.values()))],
        event_fields=(event_field,),
        version_fields=("source_version",),
        transport_path=stream_path,
        partition_key=partition_key,
    )


def _source_bound_checkpoint_metadata(
    source_owner: FiniteSourceProgressReader,
    store: FileSystemCAS,
) -> dict[str, Any]:
    """Reach the corruption under test with a real current finite-source witness.

    These malformed-checkpoint controls deliberately omit later fields, while
    the independent source and clock admissions retain their normal inputs.
    """
    frame = source_owner.freeze(tenant_id=None).bind_transport(
        ConnectionConfig(url=source_owner.transport_path.as_uri()),
        partition_key=source_owner.extension.partition_key,
    )
    return {
        "ingestion_clock_profile": "system_utc",
        "source_progress_witness_ref": frame.witness(store).model_dump(mode="json"),
    }


def _valid_rows(batch, **kwargs):
    del kwargs
    return [dict(row) for row in batch if isinstance(row, dict)], [], 0


def _register_optional_stream_contract(
    registry: ConnectorRegistry,
    *,
    dataset_id: str,
) -> tuple[ContractRegistry, ConnectorSchemaContract]:
    schema = DataSchema(
        schema_id="test.stream.events",
        version=SchemaVersion(1, 0, 0),
        fields=(
            FieldSpec(name="message_id", data_type=SchemaType.STRING, nullable=False),
            FieldSpec(name="source_version", data_type=SchemaType.INT64, nullable=False),
            FieldSpec(name="value", data_type=SchemaType.FLOAT64, nullable=False),
            FieldSpec(
                name="note",
                data_type=SchemaType.STRING,
                nullable=False,
                presence="optional",
            ),
        ),
        primary_key=("message_id",),
        required_completeness=0.0,
    )
    contracts = ContractRegistry()
    contract = ConnectorSchemaContract(
        contract_id="test.stream.events.contract",
        connector_id="stream.jsonl",
        dataset_id=dataset_id,
        schema=schema,
        created_by="B86-tests",
    )
    contracts.register(contract)
    registry.configure_contracts(contracts)
    return contracts, contract


def _collect_state_refs(value: Any) -> set[tuple[str, str | None]]:
    refs: set[tuple[str, str | None]] = set()
    if isinstance(value, dict):
        raw_refs = value.get("refs", ())
        if isinstance(raw_refs, list | tuple):
            for ref in raw_refs:
                if isinstance(ref, str):
                    refs.add((ref, None))
                elif ref:
                    selected = ArtifactRef.model_validate(ref)
                    refs.add((str(selected.artifact_id), selected.manifest_profile_sha256))
        for child in value.values():
            refs.update(_collect_state_refs(child))
    elif isinstance(value, list | tuple):
        for child in value:
            refs.update(_collect_state_refs(child))
    return refs


@pytest.mark.asyncio
async def test_net01_subscribe_failure_releases_acquired_handle() -> None:
    """A failed subscription must hand its acquired permit back to the pool."""

    connector = _Net01StreamingConnector(
        connector_id="net01-stream",
        fail_subscribe=True,
    )
    pool = ConnectionPool[SourceConnectorValue[object]](
        connector_factory=lambda: connector,
        config=ConnectionConfig(url="https://stream.example"),
        pool_config=PoolConfig(
            max_size=1,
            validate_on_acquire=False,
            acquire_timeout_seconds=0.02,
        ),
    )
    session = StreamingSourceSession(
        connector_id="net01-stream",
        dataset_id="subscribe-failure",
        pool=pool,
        request=FetchRequest(dataset_id="subscribe-failure"),
    )

    with pytest.raises(RuntimeError, match="controlled subscribe failure"):
        await session.subscribe()

    assert pool.get_stats().in_use_connections == 0
    with pytest.raises(PoolClosedError):
        await pool.acquire()
    assert session._closed is True
    assert session.handle is None


@pytest.mark.asyncio
async def test_net01_close_failure_can_finish_cleanup_on_retry() -> None:
    """A stream close failure must not make a later close a no-op."""

    connector = _Net01StreamingConnector(
        connector_id="net01-stream",
        close_failures=1,
    )
    pool = ConnectionPool[SourceConnectorValue[object]](
        connector_factory=lambda: connector,
        config=ConnectionConfig(url="https://stream.example"),
        pool_config=PoolConfig(max_size=1, validate_on_acquire=False),
    )
    session = StreamingSourceSession(
        connector_id="net01-stream",
        dataset_id="close-retry",
        pool=pool,
        request=FetchRequest(dataset_id="close-retry"),
    )
    await session.subscribe()

    with pytest.raises(RuntimeError, match="controlled close failure"):
        await session.close()
    assert session._closed is False
    assert session.handle is not None
    await session.close()

    assert pool.get_stats().in_use_connections == 0
    await pool.close_all()
    assert len(connector.disconnect_calls) == 1
    assert session._closed is True
    assert session.handle is None


@pytest.mark.asyncio
async def test_net01_subscribe_failure_retains_handle_when_release_cleanup_fails() -> None:
    """A failed release remains retryable without losing the subscription handle."""

    connector = _Net01StreamingConnector(
        connector_id="net01-stream",
        fail_subscribe=True,
        disconnect_failures=2,
    )
    pool = ConnectionPool[SourceConnectorValue[object]](
        connector_factory=lambda: connector,
        config=ConnectionConfig(url="https://stream.example"),
        pool_config=PoolConfig(
            max_size=1,
            max_connection_uses=1,
            validate_on_acquire=False,
            acquire_timeout_seconds=0.02,
        ),
    )
    session = StreamingSourceSession(
        connector_id="net01-stream",
        dataset_id="subscribe-cleanup-retry",
        pool=pool,
        request=FetchRequest(dataset_id="subscribe-cleanup-retry"),
    )

    with pytest.raises(RuntimeError, match="controlled subscribe failure"):
        await session.subscribe()

    assert session._closed is False
    assert session._cleanup_pending is True
    assert session.handle is not None
    failed_handle_id = session.handle.session_id
    assert connector.disconnect_calls == [failed_handle_id, failed_handle_id]
    assert pool._pending_cleanup[failed_handle_id].pending_permit is True

    await session.close()

    assert session._closed is True
    assert session.handle is None
    assert connector.disconnect_calls == [failed_handle_id] * 3


@pytest.mark.asyncio
async def test_net01_create_failure_retries_session_cleanup_before_reraising() -> None:
    """The create entrypoint must not orphan a handle after startup cleanup fails."""

    connector = _Net01StreamingConnector(
        fail_subscribe=True,
        disconnect_failures=1,
    )
    config = ConnectionConfig(
        url="https://stream.example",
        max_connections=1,
    )
    registry = ConnectorRegistry()
    registry.register(EventStreamConnector, config=config, factory=lambda: connector)

    with pytest.raises(RuntimeError, match="controlled subscribe failure"):
        await StreamingSourceSession.create(
            connector_id="stream.jsonl",
            dataset_id="create-cleanup-retry",
            registry=registry,
        )

    assert len(connector.disconnect_calls) == 2
    assert len(set(connector.disconnect_calls)) == 1
    assert registry._stream_owner_leases == {}


@pytest.mark.asyncio
async def test_net01_create_transfers_unresolved_startup_owner_to_registry() -> None:
    """Repeated startup cleanup failure remains reachable after create raises."""

    connector = _Net01StreamingConnector(
        fail_subscribe=True,
        disconnect_failures=4,
    )
    ConnectorRegistry.reset_instance()
    registry = ConnectorRegistry.get_instance(bootstrap=False)
    registry.register(
        EventStreamConnector,
        config=ConnectionConfig(
            url="https://stream.example",
            max_connections=1,
        ),
        factory=lambda: connector,
    )

    with pytest.raises(RuntimeError, match="controlled subscribe failure"):
        await StreamingSourceSession.create(
            connector_id="stream.jsonl",
            dataset_id="registry-owned-startup-cleanup",
            registry=registry,
        )

    assert len(registry._pending_startup_cleanup) == 1
    pending_pool = next(iter(registry._pending_startup_cleanup.values()))[1]
    pending_session_ids = tuple(pending_pool._pending_cleanup)
    assert pending_session_ids
    assert pending_pool._pending_cleanup[pending_session_ids[0]].pending_permit is True
    assert len(set(connector.disconnect_calls)) == 1
    with pytest.raises(PoolClosedError):
        await pending_pool.acquire()

    with pytest.raises(RuntimeError):
        await registry.shutdown_async()
    assert len(registry._pending_startup_cleanup) == 1

    connector.disconnect_failures = 0
    await registry.shutdown_async()
    assert registry._pending_startup_cleanup == {}
    assert tuple(pending_pool._pending_cleanup) == ()
    assert connector.disconnect_calls == [pending_session_ids[0]] * 5
    ConnectorRegistry.reset_instance()


@pytest.mark.asyncio
async def test_net01_checkpoint_lookup_failure_closes_owned_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Checkpoint errors finalize an actual admitted JSONL session."""
    dataset_id = "checkpoint-failure"
    stream_path = tmp_path / "net01.jsonl"
    stream_path.write_text('{"message_id":"m1","source_version":1,"value":1}\n')
    source_owner = _versioned_jsonl_owner(stream_path, dataset_id=dataset_id)
    ConnectorRegistry.reset_instance()
    registry = ConnectorRegistry.get_instance()
    registry.set_default_config("stream.jsonl", ConnectionConfig(url=stream_path.as_uri()))
    store = FileSystemCAS(tmp_path / ".polisyos")
    cursor_store = CursorStore(store)
    sessions: list[StreamingSourceSession] = []
    disconnected: list[str] = []
    original_create = StreamingSourceSession.create
    original_disconnect = EventStreamConnector.disconnect

    async def capture_create(cls, **kwargs: Any) -> StreamingSourceSession:
        del cls
        session = await original_create(**kwargs)
        assert session.handle is not None and session.connector is not None
        sessions.append(session)
        return session

    async def track_disconnect(self, handle: ConnectionHandle) -> None:
        disconnected.append(handle.session_id)
        await original_disconnect(self, handle)

    monkeypatch.setattr(StreamingSourceSession, "create", classmethod(capture_create))
    monkeypatch.setattr(EventStreamConnector, "disconnect", track_disconnect)

    async def fail_lookup(self, *args: Any, **kwargs: Any) -> None:
        del self, args, kwargs
        raise RuntimeError("controlled checkpoint lookup failure")

    monkeypatch.setattr(AsyncCursorStoreAdapter, "find_latest_stream_checkpoint", fail_lookup)
    with pytest.raises(RuntimeError, match="controlled checkpoint lookup failure"):
        await process_stream_dataset(
            connector_id="stream.jsonl",
            dataset_id=dataset_id,
            store=store,
            cursor_store=cursor_store,
            sanitize_rows=_valid_rows,
            registry=registry,
            source_progress_readers=(source_owner,),
        )

    assert len(sessions) == 1
    assert sessions[0]._closed is True
    assert sessions[0].handle is None
    assert len(disconnected) == 1


@pytest.mark.asyncio
async def test_net01_rewind_failure_closes_owned_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rewind errors finalize a real session after a qualified checkpoint."""
    dataset_id = "rewind-failure"
    stream_path = tmp_path / "net01.jsonl"
    stream_path.write_text('{"message_id":"m1","source_version":1,"value":1}\n')
    source_owner = _versioned_jsonl_owner(stream_path, dataset_id=dataset_id)
    ConnectorRegistry.reset_instance()
    registry = ConnectorRegistry.get_instance()
    registry.set_default_config("stream.jsonl", ConnectionConfig(url=stream_path.as_uri()))
    store = FileSystemCAS(tmp_path / ".polisyos")
    cursor_store = CursorStore(store)
    # Produce the complete source witness, paired frontier and operator state.
    await process_stream_dataset(
        connector_id="stream.jsonl",
        dataset_id=dataset_id,
        store=store,
        cursor_store=cursor_store,
        sanitize_rows=_valid_rows,
        registry=registry,
        source_progress_readers=(source_owner,),
    )
    sessions: list[StreamingSourceSession] = []
    disconnected: list[str] = []
    original_create = StreamingSourceSession.create
    original_disconnect = EventStreamConnector.disconnect

    async def capture_create(cls, **kwargs: Any) -> StreamingSourceSession:
        del cls
        session = await original_create(**kwargs)
        assert session.handle is not None and session.connector is not None
        sessions.append(session)
        return session

    async def track_disconnect(self, handle: ConnectionHandle) -> None:
        disconnected.append(handle.session_id)
        await original_disconnect(self, handle)

    monkeypatch.setattr(StreamingSourceSession, "create", classmethod(capture_create))
    monkeypatch.setattr(EventStreamConnector, "disconnect", track_disconnect)

    async def fail_rewind(self, checkpoint: StreamCheckpoint) -> None:
        assert self.handle is not None
        assert checkpoint.metadata["source_progress_witness_ref"]
        raise RuntimeError("controlled rewind failure")

    monkeypatch.setattr(StreamingSourceSession, "rewind", fail_rewind)
    with pytest.raises(RuntimeError, match="controlled rewind failure"):
        await process_stream_dataset(
            connector_id="stream.jsonl",
            dataset_id=dataset_id,
            store=store,
            cursor_store=cursor_store,
            sanitize_rows=_valid_rows,
            registry=registry,
            source_progress_readers=(source_owner,),
        )

    assert len(sessions) == 1
    assert sessions[0]._closed is True
    assert sessions[0].handle is None
    assert len(disconnected) == 1


@pytest.mark.asyncio
async def test_net01_stream_cleanup_does_not_mask_primary_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep the primary error and a cleanup note for an actual acquired handle."""
    dataset_id = "primary-and-cleanup-failure"
    stream_path = tmp_path / "net01.jsonl"
    stream_path.write_text('{"message_id":"m1","source_version":1,"value":1}\n')
    source_owner = _versioned_jsonl_owner(stream_path, dataset_id=dataset_id)
    ConnectorRegistry.reset_instance()
    registry = ConnectorRegistry.get_instance()
    registry.set_default_config("stream.jsonl", ConnectionConfig(url=stream_path.as_uri()))
    store = FileSystemCAS(tmp_path / ".polisyos")
    cursor_store = CursorStore(store)
    sessions: list[StreamingSourceSession] = []
    disconnected: list[str] = []
    original_create = StreamingSourceSession.create
    original_disconnect = EventStreamConnector.disconnect

    async def capture_create(cls, **kwargs: Any) -> StreamingSourceSession:
        del cls
        session = await original_create(**kwargs)
        assert session.handle is not None and session.connector is not None
        sessions.append(session)
        return session

    async def track_disconnect(self, handle: ConnectionHandle) -> None:
        disconnected.append(handle.session_id)
        await original_disconnect(self, handle)

    monkeypatch.setattr(StreamingSourceSession, "create", classmethod(capture_create))
    monkeypatch.setattr(EventStreamConnector, "disconnect", track_disconnect)
    original_close = StreamingSourceSession.close

    async def fail_poll(self) -> None:
        assert self.handle is not None
        raise RuntimeError("controlled primary stream failure")

    async def fail_close(self) -> None:
        assert self.handle is not None
        raise RuntimeError("controlled cleanup failure")

    monkeypatch.setattr(StreamingSourceSession, "poll", fail_poll)
    monkeypatch.setattr(StreamingSourceSession, "close", fail_close)
    try:
        with pytest.raises(RuntimeError, match="controlled primary stream failure") as exc_info:
            await process_stream_dataset(
                connector_id="stream.jsonl",
                dataset_id=dataset_id,
                store=store,
                cursor_store=cursor_store,
                sanitize_rows=_valid_rows,
                registry=registry,
                source_progress_readers=(source_owner,),
            )

        assert any("controlled cleanup failure" in note for note in exc_info.value.__notes__)
    finally:
        for session in sessions:
            await original_close(session)
    assert len(sessions) == 1
    assert sessions[0]._closed is True
    assert sessions[0].handle is None
    assert len(disconnected) == 1


@pytest.mark.asyncio
async def test_process_stream_dataset_recovers_from_checkpoint_and_dedupes_replay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    stream_path = tmp_path / "events.jsonl"
    stream_path.write_text(
        "\n".join(
            [
                '{"_message_id":"m1","value":1}',
                '{"_message_id":"m2","value":2}',
                '{"_message_id":"m2","value":2}',
                '{"_message_id":"m3","value":3,"new_field":"x"}',
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    source_owner = _versioned_jsonl_owner(
        stream_path, dataset_id="events", event_field="message_id"
    )
    ConnectorRegistry.reset_instance()
    registry = ConnectorRegistry.get_instance()
    registry.set_default_config(
        "stream.jsonl",
        ConnectionConfig(
            url=stream_path.as_uri(),
            headers={"X-Stream-ChunkSize": "2"},
        ),
    )

    store = FileSystemCAS(tmp_path / ".polisyos")
    cursor_store = CursorStore(store)
    original_poll = StreamingSourceSession.poll
    state = {"calls": 0}

    async def flaky_poll(self):
        if state["calls"] == 1:
            raise RuntimeError("poll boom")
        chunk = await original_poll(self)
        if chunk is not None:
            state["calls"] += 1
        return chunk

    monkeypatch.setattr(StreamingSourceSession, "poll", flaky_poll)
    with pytest.raises(RuntimeError, match="poll boom"):
        await process_stream_dataset(
            source_progress_readers=(source_owner,),
            connector_id="stream.jsonl",
            dataset_id="events",
            store=store,
            cursor_store=cursor_store,
            sanitize_rows=_valid_rows,
            runtime_options=StreamRuntimeOptions(checkpoint_every_chunks=1),
        )

    paused = cursor_store.find_latest_stream_checkpoint("stream.jsonl", "events")
    assert paused is not None
    assert paused.lifecycle_state == StreamLifecycleState.PAUSED
    assert paused.offset == 0
    assert paused.dedupe_keys == tuple(
        resolve_dedupe_key(
            {"message_id": key, "source_version": 1}, fields=("message_id", "source_version")
        )
        for key in ("m1", "m2")
    )

    monkeypatch.setattr(StreamingSourceSession, "poll", original_poll)
    recovered = await process_stream_dataset(
        source_progress_readers=(source_owner,),
        connector_id="stream.jsonl",
        dataset_id="events",
        store=store,
        cursor_store=cursor_store,
        sanitize_rows=_valid_rows,
        runtime_options=StreamRuntimeOptions(checkpoint_every_chunks=1),
    )

    assert recovered.rows_emitted == 1
    assert recovered.dedupe_dropped == 1
    assert len(recovered.cdc_event_refs) == 1
    latest = cursor_store.find_latest_stream_checkpoint("stream.jsonl", "events")
    assert latest is not None
    assert latest.lifecycle_state == StreamLifecycleState.CLOSED
    assert latest.offset == 1


@pytest.mark.asyncio
async def test_stream_partitions_keep_frontiers_isolated_across_restart(
    tmp_path: Path,
) -> None:
    """A restart of one partition must not validate against another partition."""

    left_path = tmp_path / "left.jsonl"
    left_path.write_text('{"value":"left"}\n', encoding="utf-8")
    left_owner = _versioned_jsonl_owner(
        left_path, dataset_id="shared-events", event_field="value", partition_key="left"
    )
    right_path = tmp_path / "right.jsonl"
    right_path.write_text(
        '{"value":"right-1"}\n{"value":"right-2"}\n',
        encoding="utf-8",
    )
    right_owner = _versioned_jsonl_owner(
        right_path, dataset_id="shared-events", event_field="value", partition_key="right"
    )

    ConnectorRegistry.reset_instance()
    registry = ConnectorRegistry.get_instance()
    store = FileSystemCAS(tmp_path / ".polisyos")
    cursor_store = CursorStore(store)
    left_options = StreamRuntimeOptions(
        checkpoint_every_chunks=1,
        partition_key="left",
    )
    right_options = StreamRuntimeOptions(
        checkpoint_every_chunks=1,
        partition_key="right",
    )

    await process_stream_dataset(
        source_progress_readers=(left_owner,),
        connector_id="stream.jsonl",
        dataset_id="shared-events",
        store=store,
        cursor_store=cursor_store,
        sanitize_rows=_valid_rows,
        connection_config=ConnectionConfig(
            url=left_path.as_uri(),
            headers={"X-Stream-ChunkSize": "1"},
        ),
        runtime_options=left_options,
        registry=registry,
    )
    await process_stream_dataset(
        source_progress_readers=(right_owner,),
        connector_id="stream.jsonl",
        dataset_id="shared-events",
        store=store,
        cursor_store=cursor_store,
        sanitize_rows=_valid_rows,
        connection_config=ConnectionConfig(
            url=right_path.as_uri(),
            headers={"X-Stream-ChunkSize": "1"},
        ),
        runtime_options=right_options,
        registry=registry,
    )

    reopened = CursorStore(FileSystemCAS(tmp_path / ".polisyos"))
    left_checkpoint = reopened.find_latest_stream_checkpoint(
        "stream.jsonl", "shared-events", partition_key="left"
    )
    right_checkpoint = reopened.find_latest_stream_checkpoint(
        "stream.jsonl", "shared-events", partition_key="right"
    )
    assert left_checkpoint is not None
    assert right_checkpoint is not None
    assert left_checkpoint.partition_key == "left"
    assert right_checkpoint.partition_key == "right"
    assert left_checkpoint.offset == 0
    assert right_checkpoint.offset == 1

    resumed_left = await process_stream_dataset(
        source_progress_readers=(left_owner,),
        connector_id="stream.jsonl",
        dataset_id="shared-events",
        store=store,
        cursor_store=reopened,
        sanitize_rows=_valid_rows,
        connection_config=ConnectionConfig(
            url=left_path.as_uri(),
            headers={"X-Stream-ChunkSize": "1"},
        ),
        runtime_options=left_options,
        registry=registry,
    )

    assert resumed_left.final_checkpoint is not None
    assert resumed_left.final_checkpoint.partition_key == "left"
    left_cursor = reopened.find_latest_cursor("stream.jsonl", "shared-events", partition_key="left")
    right_cursor = reopened.find_latest_cursor(
        "stream.jsonl", "shared-events", partition_key="right"
    )
    assert left_cursor is not None
    assert right_cursor is not None
    assert left_cursor.metadata["partition_key"] == "left"
    assert right_cursor.metadata["partition_key"] == "right"
    assert left_cursor.watermark_value == "0"
    assert right_cursor.watermark_value == "1"


@pytest.mark.asyncio
async def test_stream_live_dedupe_keys_survive_capacity_refusal_and_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A third live key must not evict the first from the UTC horizon."""
    stream_path = tmp_path / "dedupe-horizon.jsonl"
    stream_path.write_text(
        "\n".join(
            json.dumps({"_message_id": key, "value": index})
            for index, key in enumerate(("a", "b", "c", "a"))
        )
        + "\n",
        encoding="utf-8",
    )
    source_owner = _versioned_jsonl_owner(
        stream_path, dataset_id="events", event_field="message_id"
    )
    now = datetime(2026, 10, 6, tzinfo=UTC)
    monkeypatch.setattr("polisyos.fabric.data_plane.streaming._ingestion_utc", lambda: now)
    ConnectorRegistry.reset_instance()
    registry = ConnectorRegistry.get_instance()
    config = ConnectionConfig(url=stream_path.as_uri(), headers={"X-Stream-ChunkSize": "1"})
    options = StreamRuntimeOptions(
        checkpoint_every_chunks=1,
        max_dedupe_keys=2,
        window_policy=WindowPolicy(strategy=WindowStrategy.COUNT, size=10),
    )
    store = FileSystemCAS(tmp_path / "index")
    cursor_store = CursorStore(store)
    predecessor = None
    for _ in range(2):
        with pytest.raises(StreamDedupeUnsupported, match="before eviction"):
            await process_stream_dataset(
                source_progress_readers=(source_owner,),
                connector_id="stream.jsonl",
                dataset_id="events",
                store=store,
                cursor_store=cursor_store,
                sanitize_rows=_valid_rows,
                runtime_options=options,
                registry=registry,
                connection_config=config,
            )
        saved = cursor_store.find_latest_stream_checkpoint("stream.jsonl", "events")
        assert saved is not None and saved.offset == 1
        keys = tuple(
            resolve_dedupe_key(
                {"message_id": key, "source_version": 1}, fields=("message_id", "source_version")
            )
            for key in ("a", "b")
        )
        assert saved.dedupe_keys == keys
        assert saved.metadata["dedupe_horizon"]["entries"] == {key: now.isoformat() for key in keys}
        current = cursor_store.find_latest_cursor("stream.jsonl", "events")
        assert current is not None and current.watermark_value == "1"
        if _ == 0:
            predecessor = saved.model_dump(mode="json")
        else:
            assert predecessor is not None
            assert saved.model_dump(mode="json") == predecessor
        store = FileSystemCAS(tmp_path / "index")
        cursor_store = CursorStore(store)


@pytest.mark.asyncio
async def test_stream_failure_before_chunk_persistence_replays_dedupe_rows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Observed poll/dedupe state must not become a resumable frontier."""

    stream_path = tmp_path / "pre-chunk-failure.jsonl"
    stream_path.write_text(
        '{"_message_id":"m1","value":1}\n{"_message_id":"m2","value":2}\n',
        encoding="utf-8",
    )
    source_owner = _versioned_jsonl_owner(
        stream_path, dataset_id="pre-chunk-failure", event_field="message_id"
    )
    ConnectorRegistry.reset_instance()
    registry = ConnectorRegistry.get_instance()
    registry.set_default_config(
        "stream.jsonl",
        ConnectionConfig(url=stream_path.as_uri(), headers={"X-Stream-ChunkSize": "1"}),
    )
    store = FileSystemCAS(tmp_path / ".polisyos")
    cursor_store = CursorStore(store)
    original_persist = __import__(
        "polisyos.fabric.data_plane.streaming",
        fromlist=["_persist_stream_chunk_async"],
    )._persist_stream_chunk_async

    async def fail_before_persist(*args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        raise RuntimeError("pre-chunk persistence failure")

    monkeypatch.setattr(
        "polisyos.fabric.data_plane.streaming._persist_stream_chunk_async",
        fail_before_persist,
    )
    with pytest.raises(RuntimeError, match="pre-chunk persistence failure"):
        await process_stream_dataset(
            source_progress_readers=(source_owner,),
            connector_id="stream.jsonl",
            dataset_id="pre-chunk-failure",
            store=store,
            cursor_store=cursor_store,
            sanitize_rows=_valid_rows,
            runtime_options=StreamRuntimeOptions(checkpoint_every_chunks=1),
            registry=registry,
        )

    paused = cursor_store.find_latest_stream_checkpoint(
        "stream.jsonl",
        "pre-chunk-failure",
    )
    assert paused is not None
    assert paused.offset == 0
    assert paused.dedupe_keys == ()

    monkeypatch.setattr(
        "polisyos.fabric.data_plane.streaming._persist_stream_chunk_async",
        original_persist,
    )
    recovered = await process_stream_dataset(
        source_progress_readers=(source_owner,),
        connector_id="stream.jsonl",
        dataset_id="pre-chunk-failure",
        store=store,
        cursor_store=cursor_store,
        sanitize_rows=_valid_rows,
        runtime_options=StreamRuntimeOptions(checkpoint_every_chunks=1),
        registry=registry,
    )
    assert recovered.rows_emitted == 2
    assert recovered.dedupe_dropped == 0


@pytest.mark.asyncio
async def test_stream_failure_after_raw_chunk_before_checkpoint_replays_pending_window(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An uncheckpointed raw chunk cannot advance dedupe or window frontier."""

    stream_path = tmp_path / "post-raw-failure.jsonl"
    stream_path.write_text(
        '{"_message_id":"m1","value":1}\n'
        '{"_message_id":"m2","value":2}\n'
        '{"_message_id":"m3","value":3}\n',
        encoding="utf-8",
    )
    source_owner = _versioned_jsonl_owner(
        stream_path, dataset_id="post-raw-failure", event_field="message_id"
    )
    ConnectorRegistry.reset_instance()
    registry = ConnectorRegistry.get_instance()
    registry.set_default_config(
        "stream.jsonl",
        ConnectionConfig(url=stream_path.as_uri(), headers={"X-Stream-ChunkSize": "2"}),
    )
    store = FileSystemCAS(tmp_path / ".polisyos")
    cursor_store = CursorStore(store)
    original_poll = StreamingSourceSession.poll
    state = {"calls": 0}

    async def fail_on_second_poll(self):
        if state["calls"] == 1:
            raise RuntimeError("post-raw checkpoint failure")
        state["calls"] += 1
        return await original_poll(self)

    monkeypatch.setattr(StreamingSourceSession, "poll", fail_on_second_poll)
    with pytest.raises(RuntimeError, match="post-raw checkpoint failure"):
        await process_stream_dataset(
            source_progress_readers=(source_owner,),
            connector_id="stream.jsonl",
            dataset_id="post-raw-failure",
            store=store,
            cursor_store=cursor_store,
            sanitize_rows=_valid_rows,
            runtime_options=StreamRuntimeOptions(
                checkpoint_every_chunks=2,
                window_policy=WindowPolicy(strategy=WindowStrategy.COUNT, size=3),
            ),
            registry=registry,
        )

    paused = cursor_store.find_latest_stream_checkpoint(
        "stream.jsonl",
        "post-raw-failure",
    )
    assert paused is not None
    assert paused.offset == 0
    assert paused.dedupe_keys == ()

    monkeypatch.setattr(StreamingSourceSession, "poll", original_poll)
    recovered = await process_stream_dataset(
        source_progress_readers=(source_owner,),
        connector_id="stream.jsonl",
        dataset_id="post-raw-failure",
        store=store,
        cursor_store=cursor_store,
        sanitize_rows=_valid_rows,
        runtime_options=StreamRuntimeOptions(
            checkpoint_every_chunks=1,
            window_policy=WindowPolicy(strategy=WindowStrategy.COUNT, size=3),
        ),
        registry=registry,
    )
    assert recovered.rows_emitted == 3
    assert len(recovered.window_refs) == 1
    assert list(store.get_bytes(recovered.window_refs[0].artifact_id))


@pytest.mark.parametrize(
    ("policy", "rows"),
    [
        (WindowPolicy(strategy=WindowStrategy.COUNT, size=3), [{"value": 1}, {"value": 2}]),
        (
            WindowPolicy(
                strategy=WindowStrategy.SESSION,
                size=60,
                session_gap_seconds=60,
                timestamp_field="event_time",
            ),
            [
                {"value": 1, "event_time": "2024-01-01T00:00:00+00:00"},
                {"value": 2, "event_time": "2024-01-01T00:00:10+00:00"},
            ],
        ),
        (
            WindowPolicy(strategy=WindowStrategy.SLIDING, size=3, slide=1),
            [{"value": 1}, {"value": 2}],
        ),
    ],
)
def test_stream_window_operator_state_round_trips_pending_rows(
    policy: WindowPolicy,
    rows: list[dict[str, Any]],
) -> None:
    """COUNT, SESSION, and SLIDING keep pending rows and ordinal on restart."""

    first = StreamWindowAccumulator(policy)
    first.add_rows(rows)
    state = first.snapshot()

    resumed = StreamWindowAccumulator(policy)
    resumed.restore(state)
    assert resumed.snapshot() == state
    assert resumed.buffered_rows() == len(rows)


@pytest.mark.parametrize(
    ("policy", "rows"),
    [
        (
            WindowPolicy(strategy=WindowStrategy.COUNT, size=3),
            [
                {"_message_id": "count-1", "value": 1},
                {"_message_id": "count-2", "value": 2},
                {"_message_id": "count-3", "value": 3},
            ],
        ),
        (
            WindowPolicy(
                strategy=WindowStrategy.SESSION,
                size=60,
                session_gap_seconds=60,
                timestamp_field="event_time",
            ),
            [
                {
                    "_message_id": "session-1",
                    "event_time": "2024-01-01T00:00:00+00:00",
                    "value": 1,
                },
                {
                    "_message_id": "session-2",
                    "event_time": "2024-01-01T00:00:10+00:00",
                    "value": 2,
                },
                {
                    "_message_id": "session-3",
                    "event_time": "2024-01-01T00:00:20+00:00",
                    "value": 3,
                },
            ],
        ),
        (
            WindowPolicy(strategy=WindowStrategy.SLIDING, size=3, slide=1),
            [
                {"_message_id": "sliding-1", "value": 1},
                {"_message_id": "sliding-2", "value": 2},
                {"_message_id": "sliding-3", "value": 3},
            ],
        ),
    ],
)
@pytest.mark.asyncio
async def test_stream_interrupted_pending_window_resumes_with_lineage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    policy: WindowPolicy,
    rows: list[dict[str, Any]],
) -> None:
    """Committed COUNT/SESSION/SLIDING state resumes and retains source refs."""

    stream_path = tmp_path / f"resume-{policy.strategy.value}.jsonl"
    stream_path.write_text(
        "".join(f"{json.dumps(row)}\n" for row in rows),
        encoding="utf-8",
    )
    source_owner = _versioned_jsonl_owner(
        stream_path, dataset_id=f"resume-{policy.strategy.value}", event_field="message_id"
    )
    ConnectorRegistry.reset_instance()
    registry = ConnectorRegistry.get_instance()
    registry.set_default_config(
        "stream.jsonl",
        ConnectionConfig(url=stream_path.as_uri(), headers={"X-Stream-ChunkSize": "1"}),
    )
    store = FileSystemCAS(tmp_path / ".polisyos")
    cursor_store = CursorStore(store)
    original_poll = StreamingSourceSession.poll
    state = {"calls": 0}

    async def fail_after_first_checkpoint(self: StreamingSourceSession):
        if state["calls"] == 1:
            raise RuntimeError("interrupted pending window")
        state["calls"] += 1
        return await original_poll(self)

    monkeypatch.setattr(StreamingSourceSession, "poll", fail_after_first_checkpoint)
    with pytest.raises(RuntimeError, match="interrupted pending window"):
        await process_stream_dataset(
            source_progress_readers=(source_owner,),
            connector_id="stream.jsonl",
            dataset_id=f"resume-{policy.strategy.value}",
            store=store,
            cursor_store=cursor_store,
            sanitize_rows=_valid_rows,
            runtime_options=StreamRuntimeOptions(
                checkpoint_every_chunks=1,
                window_policy=policy,
            ),
            registry=registry,
        )

    paused = cursor_store.find_latest_stream_checkpoint(
        "stream.jsonl",
        f"resume-{policy.strategy.value}",
    )
    assert paused is not None
    paused_refs = _collect_state_refs(paused.metadata["operator_state"])
    assert len(paused_refs) == 1
    assert all(profile is not None for _artifact_id, profile in paused_refs)

    monkeypatch.setattr(StreamingSourceSession, "poll", original_poll)
    recovered = await process_stream_dataset(
        source_progress_readers=(source_owner,),
        connector_id="stream.jsonl",
        dataset_id=f"resume-{policy.strategy.value}",
        store=store,
        cursor_store=cursor_store,
        sanitize_rows=_valid_rows,
        runtime_options=StreamRuntimeOptions(
            checkpoint_every_chunks=1,
            window_policy=policy,
        ),
        registry=registry,
    )

    assert recovered.rows_emitted == 2
    assert len(recovered.window_refs) == 1
    manifest = store.get_manifest(recovered.window_refs[0])
    manifest_refs = {
        (str(item.artifact_id), item.manifest_profile_sha256) for item in manifest.inputs
    }
    witness = ArtifactRef.model_validate(recovered.source_progress_scope["source_witness_ref"])
    assert witness.manifest_profile_sha256 is not None
    expected_refs = (
        paused_refs
        | {(str(ref.artifact_id), ref.manifest_profile_sha256) for ref in recovered.chunk_refs}
        | {(str(witness.artifact_id), witness.manifest_profile_sha256)}
    )
    assert all(profile is not None for _artifact_id, profile in expected_refs)
    assert manifest_refs == expected_refs
    latest = cursor_store.find_latest_stream_checkpoint(
        "stream.jsonl",
        f"resume-{policy.strategy.value}",
    )
    assert latest is not None
    assert latest.lifecycle_state == StreamLifecycleState.CLOSED


@pytest.mark.asyncio
async def test_stream_window_manifest_contains_all_contributor_chunks(tmp_path: Path) -> None:
    """A window spanning chunks carries both raw chunk refs in its manifest."""

    stream_path = tmp_path / "lineage.jsonl"
    stream_path.write_text(
        '{"_message_id":"m1","value":1}\n'
        '{"_message_id":"m2","value":2}\n'
        '{"_message_id":"m3","value":3}\n',
        encoding="utf-8",
    )
    source_owner = _versioned_jsonl_owner(
        stream_path, dataset_id="lineage", event_field="message_id"
    )
    ConnectorRegistry.reset_instance()
    registry = ConnectorRegistry.get_instance()
    registry.set_default_config(
        "stream.jsonl",
        ConnectionConfig(url=stream_path.as_uri(), headers={"X-Stream-ChunkSize": "2"}),
    )
    store = FileSystemCAS(tmp_path / ".polisyos")
    result = await process_stream_dataset(
        source_progress_readers=(source_owner,),
        connector_id="stream.jsonl",
        dataset_id="lineage",
        store=store,
        cursor_store=CursorStore(store),
        sanitize_rows=_valid_rows,
        runtime_options=StreamRuntimeOptions(
            window_policy=WindowPolicy(strategy=WindowStrategy.COUNT, size=3),
        ),
        registry=registry,
    )

    assert len(result.chunk_refs) == 2
    assert len(result.window_refs) == 1
    manifest = store.get_manifest(result.window_refs[0].artifact_id)
    witness_id = result.source_progress_scope["source_witness_ref"]["artifact_id"]
    assert {str(item.artifact_id) for item in manifest.inputs} == {
        str(ref.artifact_id) for ref in result.chunk_refs
    } | {witness_id}
    window_payload = from_canonical_bytes(store.get_bytes(result.window_refs[0].artifact_id))
    assert window_payload["window_policy"] == {
        "version": 1,
        "strategy": WindowStrategy.COUNT.value,
        "size": 3,
        "slide": None,
        "session_gap_seconds": None,
        "timestamp_field": "event_time",
    }


@pytest.mark.asyncio
async def test_stream_window_lineage_covers_trigger_and_final_flush(tmp_path: Path) -> None:
    """Trigger and closing flushes retain only their actual contributor chunks."""

    stream_path = tmp_path / "trigger-final-lineage.jsonl"
    stream_path.write_text(
        "".join(
            json.dumps({"_message_id": f"m{index}", "value": index}) + "\n" for index in range(1, 4)
        ),
        encoding="utf-8",
    )
    source_owner = _versioned_jsonl_owner(
        stream_path, dataset_id="trigger-final-lineage", event_field="message_id"
    )
    ConnectorRegistry.reset_instance()
    registry = ConnectorRegistry.get_instance()
    registry.set_default_config(
        "stream.jsonl",
        ConnectionConfig(url=stream_path.as_uri(), headers={"X-Stream-ChunkSize": "1"}),
    )
    store = FileSystemCAS(tmp_path / ".polisyos")
    result = await process_stream_dataset(
        source_progress_readers=(source_owner,),
        connector_id="stream.jsonl",
        dataset_id="trigger-final-lineage",
        store=store,
        cursor_store=CursorStore(store),
        sanitize_rows=_valid_rows,
        runtime_options=StreamRuntimeOptions(
            checkpoint_every_chunks=1,
            window_policy=WindowPolicy(strategy=WindowStrategy.COUNT, size=2),
        ),
        registry=registry,
    )

    assert len(result.chunk_refs) == 3
    assert len(result.window_refs) == 2
    trigger_manifest = store.get_manifest(result.window_refs[0].artifact_id)
    final_manifest = store.get_manifest(result.window_refs[1].artifact_id)
    witness_id = result.source_progress_scope["source_witness_ref"]["artifact_id"]
    assert {str(item.artifact_id) for item in trigger_manifest.inputs} == {
        str(result.chunk_refs[0].artifact_id),
        str(result.chunk_refs[1].artifact_id),
        witness_id,
    }
    assert {str(item.artifact_id) for item in final_manifest.inputs} == {
        str(result.chunk_refs[2].artifact_id),
        witness_id,
    }


@pytest.mark.asyncio
async def test_stream_checkpoint_missing_operator_state_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A current-format checkpoint without operator state cannot resume silently."""

    stream_path = tmp_path / "missing-state.jsonl"
    stream_path.write_text('{"_message_id":"m1","value":1}\n', encoding="utf-8")
    source_owner = _versioned_jsonl_owner(stream_path, dataset_id="missing-state")
    ConnectorRegistry.reset_instance()
    registry = ConnectorRegistry.get_instance()
    registry.set_default_config(
        "stream.jsonl",
        ConnectionConfig(url=stream_path.as_uri()),
    )
    store = FileSystemCAS(tmp_path / ".polisyos")
    source_metadata = _source_bound_checkpoint_metadata(source_owner, store)
    cursor_store = CursorStore(store)
    original_lookup = AsyncCursorStoreAdapter.find_latest_stream_checkpoint

    async def corrupt_lookup(self, *args: Any, **kwargs: Any) -> StreamCheckpoint | None:
        checkpoint = await original_lookup(self, *args, **kwargs)
        if checkpoint is None:
            checkpoint = StreamCheckpoint(
                checkpoint_id="stream.jsonl:missing-state:default:0",
                stream_id="stream.jsonl:missing-state:default",
                connector_id="stream.jsonl",
                dataset_id="missing-state",
                metadata={
                    **source_metadata,
                    "operator_state_required": True,
                    "rows_emitted": 1,
                },
                created_at=datetime.now(UTC),
            )
        else:
            checkpoint = checkpoint.model_copy(
                update={
                    "metadata": {
                        **checkpoint.metadata,
                        "operator_state_required": True,
                    },
                }
            )
        return checkpoint

    monkeypatch.setattr(
        AsyncCursorStoreAdapter,
        "find_latest_stream_checkpoint",
        corrupt_lookup,
    )
    with pytest.raises(CursorStoreError, match="operator state"):
        await process_stream_dataset(
            source_progress_readers=(source_owner,),
            connector_id="stream.jsonl",
            dataset_id="missing-state",
            store=store,
            cursor_store=cursor_store,
            sanitize_rows=_valid_rows,
            registry=registry,
        )


@pytest.mark.asyncio
async def test_stream_source_commit_failure_does_not_promote_local_frontier(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A source commit failure must not leave a local cursor ahead of source state."""

    stream_path = tmp_path / "source-commit-failure.jsonl"
    stream_path.write_text('{"event_id":"m1","source_version":1,"value":1}\n', encoding="utf-8")
    # The actual bounded source file, not a caller key declaration, admits progress.
    source_owner = finite_source_reader(
        tmp_path / "source-owner",
        connector_id="stream.jsonl",
        dataset_id="source-commit-failure",
        schema_id="fixture.frontier.events",
        snapshots=[
            ("source-current", [json.loads(row) for row in stream_path.read_text().splitlines()])
        ],
        transport_path=stream_path,
    )
    ConnectorRegistry.reset_instance()
    registry = ConnectorRegistry.get_instance()
    registry.set_default_config(
        "stream.jsonl",
        ConnectionConfig(url=stream_path.as_uri(), headers={"X-Stream-ChunkSize": "1"}),
    )
    store = FileSystemCAS(tmp_path / ".polisyos")
    cursor_store = CursorStore(store)
    source_commits: list[StreamCheckpoint] = []

    async def fail_source_commit(
        self: StreamingSourceSession,
        checkpoint: StreamCheckpoint,
    ) -> None:
        del self
        source_commits.append(checkpoint)
        raise RuntimeError("source commit failed")

    monkeypatch.setattr(StreamingSourceSession, "commit", fail_source_commit)
    with pytest.raises(RuntimeError, match="source commit failed"):
        await process_stream_dataset(
            connector_id="stream.jsonl",
            dataset_id="source-commit-failure",
            store=store,
            cursor_store=cursor_store,
            sanitize_rows=_valid_rows,
            runtime_options=StreamRuntimeOptions(checkpoint_every_chunks=1),
            registry=registry,
            source_progress_readers=(source_owner,),
        )

    assert len(source_commits) == 1
    assert source_commits[0].metadata["frontier_committed"] is False
    assert source_commits[0].metadata["frontier_intent"]["state"] == "prepared"
    assert cursor_store.find_latest_cursor("stream.jsonl", "source-commit-failure") is None
    paused = cursor_store.find_latest_stream_checkpoint(
        "stream.jsonl",
        "source-commit-failure",
    )
    assert paused is not None
    assert paused.lifecycle_state == StreamLifecycleState.PAUSED
    assert paused.metadata["frontier_committed"] is False
    assert paused.metadata["frontier_intent"]["state"] == "unresolved"
    assert paused.dedupe_keys == ()


@pytest.mark.asyncio
async def test_stream_local_pair_failure_compensates_source_commit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A local pair failure after source commit must invoke bounded compensation."""

    stream_path = tmp_path / "local-pair-failure.jsonl"
    stream_path.write_text('{"event_id":"m1","source_version":1,"value":1}\n', encoding="utf-8")
    # The actual bounded source file, not a caller key declaration, admits progress.
    source_owner = finite_source_reader(
        tmp_path / "source-owner",
        connector_id="stream.jsonl",
        dataset_id="local-pair-failure",
        schema_id="fixture.frontier.events",
        snapshots=[
            ("source-current", [json.loads(row) for row in stream_path.read_text().splitlines()])
        ],
        transport_path=stream_path,
    )
    ConnectorRegistry.reset_instance()
    registry = ConnectorRegistry.get_instance()
    registry.set_default_config(
        "stream.jsonl",
        ConnectionConfig(url=stream_path.as_uri(), headers={"X-Stream-ChunkSize": "1"}),
    )
    store = FileSystemCAS(tmp_path / ".polisyos")
    cursor_store = CursorStore(store)
    source_commits: list[StreamCheckpoint] = []
    compensating_rewinds: list[StreamCheckpoint] = []

    async def record_source_commit(
        self: StreamingSourceSession,
        checkpoint: StreamCheckpoint,
    ) -> None:
        del self
        source_commits.append(checkpoint)

    async def compensate_source_commit(
        self: StreamingSourceSession,
        checkpoint: StreamCheckpoint,
    ) -> None:
        del self
        compensating_rewinds.append(checkpoint)

    async def fail_local_pair(
        self: AsyncCursorStoreAdapter,
        *,
        cursor: Any,
        checkpoint: StreamCheckpoint | None = None,
    ) -> Any:
        del self, cursor, checkpoint
        raise RuntimeError("local pair failed")

    monkeypatch.setattr(StreamingSourceSession, "commit", record_source_commit)
    monkeypatch.setattr(StreamingSourceSession, "rewind", compensate_source_commit)
    monkeypatch.setattr(AsyncCursorStoreAdapter, "commit_stream_progress", fail_local_pair)

    with pytest.raises(RuntimeError, match="local pair failed"):
        await process_stream_dataset(
            connector_id="stream.jsonl",
            dataset_id="local-pair-failure",
            store=store,
            cursor_store=cursor_store,
            sanitize_rows=_valid_rows,
            runtime_options=StreamRuntimeOptions(checkpoint_every_chunks=1),
            registry=registry,
            source_progress_readers=(source_owner,),
        )

    assert len(source_commits) == 1
    assert len(compensating_rewinds) == 1
    assert compensating_rewinds[0].offset == 0
    assert compensating_rewinds[0].metadata["frontier_committed"] is False
    assert cursor_store.find_latest_cursor("stream.jsonl", "local-pair-failure") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("fixture_clock", [False, True], ids=["system-clock", "fixture-clock"])
async def test_stream_empty_compensated_frontier_replays_with_bound_source_and_schema(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fixture_clock: bool,
) -> None:
    """A real first-pair rollback remains resumable without promoting its rows."""
    dataset_id = "empty-compensation"
    stream_path = tmp_path / "empty-compensation.jsonl"
    stream_path.write_text('{"message_id":"m1","value":1}\n', encoding="utf-8")
    source_owner = _versioned_jsonl_owner(stream_path, dataset_id=dataset_id)
    ConnectorRegistry.reset_instance()
    registry = ConnectorRegistry.get_instance()
    registry.set_default_config("stream.jsonl", ConnectionConfig(url=stream_path.as_uri()))
    contracts, contract = _register_optional_stream_contract(registry, dataset_id=dataset_id)
    binding = StreamSchemaBinding.from_contract(contract, registry_revision=contracts.revision)
    root = tmp_path / ".polisyos"
    store = FileSystemCAS(root)
    cursor_store = CursorStore(store)
    now = datetime(2026, 10, 31, tzinfo=UTC)
    options = StreamRuntimeOptions(ingestion_clock=(lambda: now) if fixture_clock else None)

    async def fail_local_pair(self, **kwargs: Any) -> None:
        del self, kwargs
        raise RuntimeError("controlled first pair failure")

    with monkeypatch.context() as injection:
        injection.setattr(AsyncCursorStoreAdapter, "commit_stream_progress", fail_local_pair)
        with pytest.raises(RuntimeError, match="controlled first pair failure"):
            await process_stream_dataset(
                connector_id="stream.jsonl",
                dataset_id=dataset_id,
                store=store,
                cursor_store=cursor_store,
                sanitize_rows=_valid_rows,
                registry=registry,
                source_progress_readers=(source_owner,),
                schema_binding=binding,
                runtime_options=options,
            )

    paused = cursor_store.find_latest_stream_checkpoint("stream.jsonl", dataset_id)
    assert paused is not None and paused.metadata["frontier_committed"] is False
    assert paused.dedupe_keys == ()
    assert cursor_store.find_latest_cursor("stream.jsonl", dataset_id) is None
    before_artifacts = {str(artifact_id) for artifact_id in store.iter_artifact_ids()}
    wrong_clock = StreamRuntimeOptions(ingestion_clock=None if fixture_clock else lambda: now)
    with pytest.raises(StreamDedupeUnsupported, match="ingestion clock profile changed"):
        await process_stream_dataset(
            connector_id="stream.jsonl",
            dataset_id=dataset_id,
            store=store,
            cursor_store=cursor_store,
            sanitize_rows=_valid_rows,
            registry=registry,
            source_progress_readers=(source_owner,),
            schema_binding=binding,
            runtime_options=wrong_clock,
        )
    assert {str(artifact_id) for artifact_id in store.iter_artifact_ids()} == before_artifacts
    assert cursor_store.find_latest_stream_checkpoint("stream.jsonl", dataset_id) == paused

    # Fresh durable readers, actual source rewind and ordinary local pair commit.
    reopened_store = FileSystemCAS(root)
    reopened_cursor = CursorStore(reopened_store)
    recovered = await process_stream_dataset(
        connector_id="stream.jsonl",
        dataset_id=dataset_id,
        store=reopened_store,
        cursor_store=reopened_cursor,
        sanitize_rows=_valid_rows,
        registry=registry,
        source_progress_readers=(source_owner,),
        schema_binding=binding,
        runtime_options=options,
    )
    assert recovered.rows_emitted == 1 and recovered.dedupe_dropped == 0
    assert recovered.processing_guarantee == "replay_only"
    assert recovered.final_checkpoint is not None
    assert recovered.final_checkpoint.lifecycle_state == StreamLifecycleState.CLOSED
    assert recovered.final_checkpoint.metadata["schema_binding"] == binding.snapshot()
    assert (
        recovered.final_checkpoint.metadata["source_progress_witness_ref"]
        == (paused.metadata["source_progress_witness_ref"])
    )
    assert reopened_cursor.find_latest_cursor("stream.jsonl", dataset_id) is not None


@pytest.mark.asyncio
async def test_stream_first_frontier_partial_cursor_and_failed_restore_is_unresolved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A first-pair cursor orphan cannot be hidden by a failed empty rollback."""

    stream_path = tmp_path / "partial-first-frontier.jsonl"
    stream_path.write_text('{"event_id":"m1","source_version":1,"value":1}\n', encoding="utf-8")
    # The actual bounded source file, not a caller key declaration, admits progress.
    source_owner = finite_source_reader(
        tmp_path / "source-owner",
        connector_id="stream.jsonl",
        dataset_id="partial-first-frontier",
        schema_id="fixture.frontier.events",
        snapshots=[
            ("source-current", [json.loads(row) for row in stream_path.read_text().splitlines()])
        ],
        transport_path=stream_path,
    )
    ConnectorRegistry.reset_instance()
    registry = ConnectorRegistry.get_instance()
    registry.set_default_config(
        "stream.jsonl",
        ConnectionConfig(url=stream_path.as_uri(), headers={"X-Stream-ChunkSize": "1"}),
    )
    store = FileSystemCAS(tmp_path / ".polisyos")
    cursor_store = CursorStore(store)
    source_commits: list[StreamCheckpoint] = []
    compensating_rewinds: list[StreamCheckpoint] = []
    original_restore_stream_frontier = AsyncCursorStoreAdapter.restore_stream_frontier

    async def record_source_commit(
        self: StreamingSourceSession,
        checkpoint: StreamCheckpoint,
    ) -> None:
        del self
        source_commits.append(checkpoint)

    async def compensate_source_commit(
        self: StreamingSourceSession,
        checkpoint: StreamCheckpoint,
    ) -> None:
        del self
        compensating_rewinds.append(checkpoint)

    async def partially_advance_cursor(
        self: AsyncCursorStoreAdapter,
        *,
        cursor: Any,
        checkpoint: StreamCheckpoint | None = None,
    ) -> Any:
        del checkpoint
        # Simulate a local pair that wrote its cursor index before failing to
        # publish the paired checkpoint.  There is no prior cursor to restore.
        self.store.save_cursor(cursor)
        raise RuntimeError("local pair failed after cursor index advance")

    async def fail_frontier_restore(
        self: AsyncCursorStoreAdapter,
        **kwargs: Any,
    ) -> Any:
        await original_restore_stream_frontier(self, **kwargs)
        raise RuntimeError("frontier restore failed")

    monkeypatch.setattr(StreamingSourceSession, "commit", record_source_commit)
    monkeypatch.setattr(StreamingSourceSession, "rewind", compensate_source_commit)
    monkeypatch.setattr(
        AsyncCursorStoreAdapter,
        "commit_stream_progress",
        partially_advance_cursor,
    )
    monkeypatch.setattr(
        AsyncCursorStoreAdapter,
        "restore_stream_frontier",
        fail_frontier_restore,
    )

    with pytest.raises(RuntimeError, match="local pair failed after cursor index advance"):
        await process_stream_dataset(
            connector_id="stream.jsonl",
            dataset_id="partial-first-frontier",
            store=store,
            cursor_store=cursor_store,
            sanitize_rows=_valid_rows,
            runtime_options=StreamRuntimeOptions(checkpoint_every_chunks=1),
            registry=registry,
            source_progress_readers=(source_owner,),
        )

    assert len(source_commits) == 1
    assert len(compensating_rewinds) == 1
    assert compensating_rewinds[0].offset == 0
    unresolved = cursor_store.find_latest_stream_checkpoint(
        "stream.jsonl",
        "partial-first-frontier",
    )
    assert unresolved is not None
    assert unresolved.metadata["frontier_intent"]["state"] == "unresolved"
    assert unresolved.metadata["frontier_committed"] is False
    # The pair was cleared before the post-restore failure; the unresolved
    # marker remains the fail-closed guard for recovery.
    assert (
        cursor_store.find_latest_cursor(
            "stream.jsonl",
            "partial-first-frontier",
        )
        is None
    )


@pytest.mark.asyncio
async def test_stream_first_frontier_restore_does_not_delete_intervening_cursor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rollback must not remove a newer same-ID cursor published concurrently."""

    stream_path = tmp_path / "intervening-frontier.jsonl"
    stream_path.write_text('{"event_id":"m1","source_version":1,"value":1}\n', encoding="utf-8")
    # The actual bounded source file, not a caller key declaration, admits progress.
    source_owner = finite_source_reader(
        tmp_path / "source-owner",
        connector_id="stream.jsonl",
        dataset_id="intervening-frontier",
        schema_id="fixture.frontier.events",
        snapshots=[
            ("source-current", [json.loads(row) for row in stream_path.read_text().splitlines()])
        ],
        transport_path=stream_path,
    )
    ConnectorRegistry.reset_instance()
    registry = ConnectorRegistry.get_instance()
    registry.set_default_config(
        "stream.jsonl",
        ConnectionConfig(url=stream_path.as_uri(), headers={"X-Stream-ChunkSize": "1"}),
    )
    store = FileSystemCAS(tmp_path / ".polisyos")
    cursor_store = CursorStore(store)
    original_restore_stream_frontier = AsyncCursorStoreAdapter.restore_stream_frontier
    target_cursors: list[Any] = []
    newer_cursors: list[Any] = []

    async def source_commit_succeeds(
        self: StreamingSourceSession,
        checkpoint: StreamCheckpoint,
    ) -> None:
        del self, checkpoint

    async def partially_advance_cursor(
        self: AsyncCursorStoreAdapter,
        *,
        cursor: Any,
        checkpoint: StreamCheckpoint | None = None,
    ) -> Any:
        del checkpoint
        target_cursors.append(cursor)
        self.store.save_cursor(cursor)
        raise RuntimeError("local pair failed before checkpoint index")

    async def publish_newer_then_restore(
        self: AsyncCursorStoreAdapter,
        **kwargs: Any,
    ) -> Any:
        assert target_cursors
        target = target_cursors[0]
        newer = target.model_copy(
            update={
                "watermark_value": str(int(target.watermark_value) + 1),
                "created_at": datetime.now(UTC),
            }
        )
        newer_cursors.append(newer)
        self.store.save_cursor(newer)
        return await original_restore_stream_frontier(self, **kwargs)

    monkeypatch.setattr(StreamingSourceSession, "commit", source_commit_succeeds)
    monkeypatch.setattr(
        AsyncCursorStoreAdapter,
        "commit_stream_progress",
        partially_advance_cursor,
    )
    monkeypatch.setattr(
        AsyncCursorStoreAdapter,
        "restore_stream_frontier",
        publish_newer_then_restore,
    )

    with pytest.raises(RuntimeError, match="local pair failed before checkpoint index"):
        await process_stream_dataset(
            connector_id="stream.jsonl",
            dataset_id="intervening-frontier",
            store=store,
            cursor_store=cursor_store,
            sanitize_rows=_valid_rows,
            runtime_options=StreamRuntimeOptions(checkpoint_every_chunks=1),
            registry=registry,
            source_progress_readers=(source_owner,),
        )

    assert newer_cursors
    latest_cursor = cursor_store.find_latest_cursor(
        "stream.jsonl",
        "intervening-frontier",
    )
    assert latest_cursor is not None
    assert latest_cursor.watermark_value == newer_cursors[0].watermark_value
    prepared = cursor_store.find_latest_stream_checkpoint(
        "stream.jsonl",
        "intervening-frontier",
    )
    assert prepared is not None
    assert prepared.metadata["frontier_intent"]["state"] == "prepared"
    assert prepared.metadata["frontier_committed"] is False


@pytest.mark.asyncio
async def test_stream_first_frontier_restore_preserves_aba_pair_after_compensation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pair compensation must not overwrite a same-model cursor's newer checkpoint."""

    stream_path = tmp_path / "aba-frontier.jsonl"
    stream_path.write_text('{"event_id":"m1","source_version":1,"value":1}\n', encoding="utf-8")
    # The actual bounded source file, not a caller key declaration, admits progress.
    source_owner = finite_source_reader(
        tmp_path / "source-owner",
        connector_id="stream.jsonl",
        dataset_id="aba-frontier",
        schema_id="fixture.frontier.events",
        snapshots=[
            ("source-current", [json.loads(row) for row in stream_path.read_text().splitlines()])
        ],
        transport_path=stream_path,
    )
    ConnectorRegistry.reset_instance()
    registry = ConnectorRegistry.get_instance()
    registry.set_default_config(
        "stream.jsonl",
        ConnectionConfig(url=stream_path.as_uri(), headers={"X-Stream-ChunkSize": "1"}),
    )
    store = FileSystemCAS(tmp_path / ".polisyos")
    cursor_store = CursorStore(store)
    original_restore_stream_frontier = AsyncCursorStoreAdapter.restore_stream_frontier
    source_commits: list[StreamCheckpoint] = []
    target_cursors: list[Any] = []
    published_pairs: list[tuple[Any, StreamCheckpoint]] = []

    async def source_commit_succeeds(
        self: StreamingSourceSession,
        checkpoint: StreamCheckpoint,
    ) -> None:
        del self
        source_commits.append(checkpoint)

    async def compensate_source_commit(
        self: StreamingSourceSession,
        checkpoint: StreamCheckpoint,
    ) -> None:
        del self, checkpoint

    async def partially_advance_cursor(
        self: AsyncCursorStoreAdapter,
        *,
        cursor: Any,
        checkpoint: StreamCheckpoint | None = None,
    ) -> Any:
        del checkpoint
        target_cursors.append(cursor)
        self.store.save_cursor(cursor)
        raise RuntimeError("local pair failed before checkpoint index")

    async def publish_aba_pair_after_restore(
        self: AsyncCursorStoreAdapter,
        **kwargs: Any,
    ) -> Any:
        result = await original_restore_stream_frontier(self, **kwargs)
        assert target_cursors
        assert source_commits
        target_cursor = target_cursors[0]
        prepared_checkpoint = source_commits[0]
        # The cursor bytes are identical to the failed target.  Only the
        # checkpoint changes, so a cursor-only compare cannot detect the ABA.
        newer_cursor = target_cursor.model_copy(deep=True)
        newer_checkpoint = prepared_checkpoint.model_copy(
            update={
                "checkpoint_id": f"{prepared_checkpoint.checkpoint_id}:aba",
                "offset": prepared_checkpoint.offset + 1,
                "resume_token": "aba-newer",
            }
        )
        self.store.save_cursor(newer_cursor)
        self.store.save_stream_checkpoint(newer_checkpoint)
        published_pairs.append((newer_cursor, newer_checkpoint))
        return result

    monkeypatch.setattr(StreamingSourceSession, "commit", source_commit_succeeds)
    monkeypatch.setattr(StreamingSourceSession, "rewind", compensate_source_commit)
    monkeypatch.setattr(
        AsyncCursorStoreAdapter,
        "commit_stream_progress",
        partially_advance_cursor,
    )
    monkeypatch.setattr(
        AsyncCursorStoreAdapter,
        "restore_stream_frontier",
        publish_aba_pair_after_restore,
    )

    with pytest.raises(RuntimeError, match="local pair failed before checkpoint index"):
        await process_stream_dataset(
            connector_id="stream.jsonl",
            dataset_id="aba-frontier",
            store=store,
            cursor_store=cursor_store,
            sanitize_rows=_valid_rows,
            runtime_options=StreamRuntimeOptions(checkpoint_every_chunks=1),
            registry=registry,
            source_progress_readers=(source_owner,),
        )

    assert published_pairs
    expected_cursor, expected_checkpoint = published_pairs[0]
    latest_cursor = cursor_store.find_latest_cursor("stream.jsonl", "aba-frontier")
    latest_checkpoint = cursor_store.find_latest_stream_checkpoint(
        "stream.jsonl",
        "aba-frontier",
    )
    assert latest_cursor is not None
    assert latest_cursor.model_dump(mode="json") == expected_cursor.model_dump(mode="json")
    assert latest_checkpoint is not None
    assert latest_checkpoint.checkpoint_id == expected_checkpoint.checkpoint_id
    assert latest_checkpoint.offset == expected_checkpoint.offset


@pytest.mark.asyncio
async def test_stream_frontier_compensation_rejects_prewrite_aba_pair(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A same-model cursor cannot mask a newer checkpoint before pair validation."""

    stream_path = tmp_path / "prewrite-aba-frontier.jsonl"
    stream_path.write_text('{"event_id":"m1","source_version":1,"value":1}\n', encoding="utf-8")
    # The actual bounded source file, not a caller key declaration, admits progress.
    source_owner = finite_source_reader(
        tmp_path / "source-owner",
        connector_id="stream.jsonl",
        dataset_id="prewrite-aba-frontier",
        schema_id="fixture.frontier.events",
        snapshots=[
            ("source-current", [json.loads(row) for row in stream_path.read_text().splitlines()])
        ],
        transport_path=stream_path,
    )
    ConnectorRegistry.reset_instance()
    registry = ConnectorRegistry.get_instance()
    registry.set_default_config(
        "stream.jsonl",
        ConnectionConfig(url=stream_path.as_uri(), headers={"X-Stream-ChunkSize": "1"}),
    )
    store = FileSystemCAS(tmp_path / ".polisyos")
    cursor_store = CursorStore(store)
    original_restore_stream_frontier = AsyncCursorStoreAdapter.restore_stream_frontier
    source_commits: list[StreamCheckpoint] = []
    target_cursors: list[Any] = []
    published_pairs: list[tuple[Any, StreamCheckpoint]] = []

    async def source_commit_succeeds(
        self: StreamingSourceSession,
        checkpoint: StreamCheckpoint,
    ) -> None:
        del self
        source_commits.append(checkpoint)

    async def compensate_source_commit(
        self: StreamingSourceSession,
        checkpoint: StreamCheckpoint,
    ) -> None:
        del self, checkpoint

    async def partially_advance_cursor(
        self: AsyncCursorStoreAdapter,
        *,
        cursor: Any,
        checkpoint: StreamCheckpoint | None = None,
    ) -> Any:
        del checkpoint
        target_cursors.append(cursor)
        self.store.save_cursor(cursor)
        raise RuntimeError("local pair failed before checkpoint index")

    async def publish_prewrite_aba_pair(
        self: AsyncCursorStoreAdapter,
        **kwargs: Any,
    ) -> Any:
        assert target_cursors
        assert source_commits
        target_cursor = target_cursors[0]
        prepared_checkpoint = source_commits[0]
        # Publish before entering the guarded operation.  Cursor bytes are
        # identical, so only the checkpoint comparison can reject the ABA.
        newer_cursor = target_cursor.model_copy(deep=True)
        newer_checkpoint = prepared_checkpoint.model_copy(
            update={
                "checkpoint_id": f"{prepared_checkpoint.checkpoint_id}:prewrite-aba",
                "offset": prepared_checkpoint.offset + 1,
                "resume_token": "prewrite-aba-newer",
            }
        )
        self.store.save_cursor(newer_cursor)
        self.store.save_stream_checkpoint(newer_checkpoint)
        published_pairs.append((newer_cursor, newer_checkpoint))
        return await original_restore_stream_frontier(self, **kwargs)

    monkeypatch.setattr(StreamingSourceSession, "commit", source_commit_succeeds)
    monkeypatch.setattr(StreamingSourceSession, "rewind", compensate_source_commit)
    monkeypatch.setattr(
        AsyncCursorStoreAdapter,
        "commit_stream_progress",
        partially_advance_cursor,
    )
    monkeypatch.setattr(
        AsyncCursorStoreAdapter,
        "restore_stream_frontier",
        publish_prewrite_aba_pair,
    )

    with pytest.raises(RuntimeError, match="local pair failed before checkpoint index"):
        await process_stream_dataset(
            connector_id="stream.jsonl",
            dataset_id="prewrite-aba-frontier",
            store=store,
            cursor_store=cursor_store,
            sanitize_rows=_valid_rows,
            runtime_options=StreamRuntimeOptions(checkpoint_every_chunks=1),
            registry=registry,
            source_progress_readers=(source_owner,),
        )

    assert published_pairs
    expected_cursor, expected_checkpoint = published_pairs[0]
    latest_cursor = cursor_store.find_latest_cursor(
        "stream.jsonl",
        "prewrite-aba-frontier",
    )
    latest_checkpoint = cursor_store.find_latest_stream_checkpoint(
        "stream.jsonl",
        "prewrite-aba-frontier",
    )
    assert latest_cursor is not None
    assert latest_cursor.model_dump(mode="json") == expected_cursor.model_dump(mode="json")
    assert latest_checkpoint is not None
    assert latest_checkpoint.checkpoint_id == expected_checkpoint.checkpoint_id
    assert latest_checkpoint.offset == expected_checkpoint.offset


@pytest.mark.asyncio
async def test_stream_cancelled_source_commit_leaves_prepared_frontier(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancellation after intent persistence must block the next recovery."""

    stream_path = tmp_path / "cancelled-frontier.jsonl"
    stream_path.write_text('{"event_id":"m1","source_version":1,"value":1}\n', encoding="utf-8")
    # The actual bounded source file, not a caller key declaration, admits progress.
    source_owner = finite_source_reader(
        tmp_path / "source-owner",
        connector_id="stream.jsonl",
        dataset_id="cancelled-frontier",
        schema_id="fixture.frontier.events",
        snapshots=[
            ("source-current", [json.loads(row) for row in stream_path.read_text().splitlines()])
        ],
        transport_path=stream_path,
    )
    ConnectorRegistry.reset_instance()
    registry = ConnectorRegistry.get_instance()
    registry.set_default_config(
        "stream.jsonl",
        ConnectionConfig(url=stream_path.as_uri(), headers={"X-Stream-ChunkSize": "1"}),
    )
    store = FileSystemCAS(tmp_path / ".polisyos")
    cursor_store = CursorStore(store)

    async def cancel_source_commit(
        self: StreamingSourceSession,
        checkpoint: StreamCheckpoint,
    ) -> None:
        del self, checkpoint
        raise asyncio.CancelledError()

    monkeypatch.setattr(StreamingSourceSession, "commit", cancel_source_commit)
    with pytest.raises(asyncio.CancelledError):
        await process_stream_dataset(
            connector_id="stream.jsonl",
            dataset_id="cancelled-frontier",
            store=store,
            cursor_store=cursor_store,
            sanitize_rows=_valid_rows,
            runtime_options=StreamRuntimeOptions(checkpoint_every_chunks=1),
            registry=registry,
            source_progress_readers=(source_owner,),
        )

    prepared = cursor_store.find_latest_stream_checkpoint(
        "stream.jsonl",
        "cancelled-frontier",
    )
    assert prepared is not None
    intent = prepared.metadata["frontier_intent"]
    assert intent["version"] == 1
    assert intent["state"] == "prepared"
    assert intent["intent_id"]
    assert intent["target_checkpoint_id"] == prepared.checkpoint_id
    assert intent["target_cursor_id"] == "stream.jsonl:cancelled-frontier"
    assert intent["target_digest"]
    assert "prior_checkpoint_id" in intent
    assert prepared.metadata["frontier_committed"] is False
    assert cursor_store.find_latest_cursor("stream.jsonl", "cancelled-frontier") is None

    with pytest.raises(CursorStoreError, match="frontier intent"):
        await process_stream_dataset(
            connector_id="stream.jsonl",
            dataset_id="cancelled-frontier",
            store=store,
            cursor_store=cursor_store,
            sanitize_rows=_valid_rows,
            runtime_options=StreamRuntimeOptions(checkpoint_every_chunks=1),
            registry=registry,
            source_progress_readers=(source_owner,),
        )


@pytest.mark.asyncio
async def test_stream_rewind_failure_leaves_unresolved_frontier(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed source compensation keeps an unresolved marker for retry review."""

    stream_path = tmp_path / "rewind-failure.jsonl"
    stream_path.write_text('{"event_id":"m1","source_version":1,"value":1}\n', encoding="utf-8")
    # The actual bounded source file, not a caller key declaration, admits progress.
    source_owner = finite_source_reader(
        tmp_path / "source-owner",
        connector_id="stream.jsonl",
        dataset_id="rewind-failure",
        schema_id="fixture.frontier.events",
        snapshots=[
            ("source-current", [json.loads(row) for row in stream_path.read_text().splitlines()])
        ],
        transport_path=stream_path,
    )
    ConnectorRegistry.reset_instance()
    registry = ConnectorRegistry.get_instance()
    registry.set_default_config(
        "stream.jsonl",
        ConnectionConfig(url=stream_path.as_uri(), headers={"X-Stream-ChunkSize": "1"}),
    )
    store = FileSystemCAS(tmp_path / ".polisyos")
    cursor_store = CursorStore(store)

    async def source_commit_succeeds(
        self: StreamingSourceSession,
        checkpoint: StreamCheckpoint,
    ) -> None:
        del self, checkpoint

    async def fail_local_pair(
        self: AsyncCursorStoreAdapter,
        *,
        cursor: Any,
        checkpoint: StreamCheckpoint | None = None,
    ) -> Any:
        del self, cursor, checkpoint
        raise RuntimeError("local pair failed")

    async def fail_rewind(
        self: StreamingSourceSession,
        checkpoint: StreamCheckpoint,
    ) -> None:
        del self, checkpoint
        raise RuntimeError("source rewind failed")

    monkeypatch.setattr(StreamingSourceSession, "commit", source_commit_succeeds)
    monkeypatch.setattr(StreamingSourceSession, "rewind", fail_rewind)
    monkeypatch.setattr(AsyncCursorStoreAdapter, "commit_stream_progress", fail_local_pair)

    with pytest.raises(RuntimeError, match="local pair failed"):
        await process_stream_dataset(
            connector_id="stream.jsonl",
            dataset_id="rewind-failure",
            store=store,
            cursor_store=cursor_store,
            sanitize_rows=_valid_rows,
            runtime_options=StreamRuntimeOptions(checkpoint_every_chunks=1),
            registry=registry,
            source_progress_readers=(source_owner,),
        )

    unresolved = cursor_store.find_latest_stream_checkpoint(
        "stream.jsonl",
        "rewind-failure",
    )
    assert unresolved is not None
    assert unresolved.metadata["frontier_intent"]["state"] == "unresolved"
    assert unresolved.metadata["frontier_committed"] is False
    assert cursor_store.find_latest_cursor("stream.jsonl", "rewind-failure") is None

    with pytest.raises(CursorStoreError, match="frontier intent"):
        await process_stream_dataset(
            connector_id="stream.jsonl",
            dataset_id="rewind-failure",
            store=store,
            cursor_store=cursor_store,
            sanitize_rows=_valid_rows,
            runtime_options=StreamRuntimeOptions(checkpoint_every_chunks=1),
            registry=registry,
            source_progress_readers=(source_owner,),
        )


@pytest.mark.asyncio
async def test_stream_legacy_paused_nonzero_checkpoint_without_state_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Legacy paused progress with offset/dedupe evidence cannot resume empty."""

    stream_path = tmp_path / "legacy-paused.jsonl"
    stream_path.write_text('{"_message_id":"m1","value":1}\n', encoding="utf-8")
    source_owner = _versioned_jsonl_owner(stream_path, dataset_id="legacy-paused")
    ConnectorRegistry.reset_instance()
    registry = ConnectorRegistry.get_instance()
    registry.set_default_config("stream.jsonl", ConnectionConfig(url=stream_path.as_uri()))
    store = FileSystemCAS(tmp_path / ".polisyos")
    source_metadata = _source_bound_checkpoint_metadata(source_owner, store)
    cursor_store = CursorStore(store)

    async def legacy_lookup(
        self: AsyncCursorStoreAdapter,
        *args: Any,
        **kwargs: Any,
    ) -> StreamCheckpoint:
        del self, args, kwargs
        return StreamCheckpoint(
            checkpoint_id="stream.jsonl:legacy-paused:default:2",
            stream_id="stream.jsonl:legacy-paused:default",
            connector_id="stream.jsonl",
            dataset_id="legacy-paused",
            offset=2,
            lifecycle_state=StreamLifecycleState.PAUSED,
            dedupe_keys=(),
            metadata={**source_metadata, "observed_offset": 2},
            created_at=datetime.now(UTC),
        )

    monkeypatch.setattr(
        AsyncCursorStoreAdapter,
        "find_latest_stream_checkpoint",
        legacy_lookup,
    )
    with pytest.raises(CursorStoreError, match="operator state"):
        await process_stream_dataset(
            source_progress_readers=(source_owner,),
            connector_id="stream.jsonl",
            dataset_id="legacy-paused",
            store=store,
            cursor_store=cursor_store,
            sanitize_rows=_valid_rows,
            registry=registry,
        )


@pytest.mark.asyncio
async def test_stream_operator_state_without_max_event_time_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A state blob missing its ordering watermark is not a complete snapshot."""

    stream_path = tmp_path / "missing-watermark.jsonl"
    stream_path.write_text('{"_message_id":"m1","value":1}\n', encoding="utf-8")
    source_owner = _versioned_jsonl_owner(stream_path, dataset_id="missing-watermark")
    ConnectorRegistry.reset_instance()
    registry = ConnectorRegistry.get_instance()
    registry.set_default_config("stream.jsonl", ConnectionConfig(url=stream_path.as_uri()))
    store = FileSystemCAS(tmp_path / ".polisyos")
    source_metadata = _source_bound_checkpoint_metadata(source_owner, store)
    cursor_store = CursorStore(store)
    policy = WindowPolicy(strategy=WindowStrategy.COUNT, size=2)
    operator_state = {
        "version": 1,
        "accumulator": StreamWindowAccumulator(policy).snapshot(),
    }

    async def incomplete_lookup(
        self: AsyncCursorStoreAdapter,
        *args: Any,
        **kwargs: Any,
    ) -> StreamCheckpoint:
        del self, args, kwargs
        return StreamCheckpoint(
            checkpoint_id="stream.jsonl:missing-watermark:default:0",
            stream_id="stream.jsonl:missing-watermark:default",
            connector_id="stream.jsonl",
            dataset_id="missing-watermark",
            metadata={
                **source_metadata,
                "operator_state_required": True,
                "operator_state": operator_state,
                "frontier_committed": True,
            },
            created_at=datetime.now(UTC),
        )

    monkeypatch.setattr(
        AsyncCursorStoreAdapter,
        "find_latest_stream_checkpoint",
        incomplete_lookup,
    )
    with pytest.raises(CursorStoreError, match="operator state"):
        await process_stream_dataset(
            source_progress_readers=(source_owner,),
            connector_id="stream.jsonl",
            dataset_id="missing-watermark",
            store=store,
            cursor_store=cursor_store,
            sanitize_rows=_valid_rows,
            registry=registry,
        )


def test_stream_window_refs_do_not_inherit_reused_dict_id() -> None:
    """A recycled dict id must not inherit provenance from its prior object."""

    accumulator = StreamWindowAccumulator(
        WindowPolicy(strategy=WindowStrategy.COUNT, size=2),
    )
    old_row = {"value": "old"}
    old_id = id(old_row)
    accumulator.add_rows_with_refs([old_row], ("chunk-old",))
    accumulator.flush()
    del old_row
    gc.collect()

    replacement: dict[str, Any] | None = None
    for _ in range(10_000):
        candidate = {"value": "replacement"}
        if id(candidate) == old_id:
            replacement = candidate
            break
        del candidate

    if replacement is None:
        # The probe is still meaningful on allocators that do not immediately
        # recycle this dict slot: the flushed object must have no stale entry.
        assert old_id not in accumulator._row_refs
        return

    assignments = accumulator.add_rows(
        [replacement, {"value": "second"}],
    )
    assert len(assignments) == 1
    assert accumulator._refs_for_assignment(assignments[0]) == ()


def test_stream_window_refs_bind_distinct_row_objects() -> None:
    """Contributor refs remain attached to each concrete dict object."""

    accumulator = StreamWindowAccumulator(
        WindowPolicy(strategy=WindowStrategy.COUNT, size=3),
    )
    first = {"value": "same"}
    second = {"value": "same"}
    assert first is not second
    accumulator.add_rows_with_refs([first], ("chunk-first",))
    accumulator.add_rows_with_refs([second], ("chunk-second",))

    first_owned, second_owned = accumulator._count_buffer
    assert first_owned == first and first_owned is not first
    assert second_owned == second and second_owned is not second
    assert first_owned is not second_owned
    first_entry = accumulator._row_refs[id(first_owned)]
    second_entry = accumulator._row_refs[id(second_owned)]
    assert first_entry.row is first_owned
    assert second_entry.row is second_owned
    assert first_entry.refs == ("chunk-first",)
    assert second_entry.refs == ("chunk-second",)


def test_stream_window_restore_rejects_empty_contributor_ref() -> None:
    """An empty lineage ref is corruption, not a value to silently discard."""

    accumulator = StreamWindowAccumulator(
        WindowPolicy(strategy=WindowStrategy.COUNT, size=2),
    )
    state = accumulator.snapshot()
    state["count_buffer"] = [
        {"row": {"value": 1}, "refs": ["chunk-valid", ""]},
    ]

    with pytest.raises(ValueError, match="corrupt stream operator state") as exc_info:
        accumulator.restore(state)
    assert exc_info.value.__cause__ is not None
    assert "row contributor refs cannot be empty" in str(exc_info.value.__cause__)


def test_stream_window_add_rows_with_refs_rejects_empty_contributor_ref() -> None:
    """Lineage intake rejects an empty ref instead of filtering it out."""

    accumulator = StreamWindowAccumulator(
        WindowPolicy(strategy=WindowStrategy.COUNT, size=2),
    )

    with pytest.raises(ValueError, match="row contributor refs cannot be empty"):
        accumulator.add_rows_with_refs(
            [{"value": 1}],
            ("chunk-valid", ""),
        )


@pytest.mark.asyncio
async def test_iter_record_batches_keeps_event_loop_responsive():
    frame = pd.DataFrame([{"value": index} for index in range(5_000)])
    ticks = {"count": 0, "done": False}

    async def heartbeat():
        while not ticks["done"]:
            ticks["count"] += 1
            await asyncio.sleep(0)

    import asyncio

    task = asyncio.create_task(heartbeat())
    total_rows = 0
    async for batch in iter_record_batches(frame, batch_size=200):
        total_rows += len(batch)
    ticks["done"] = True
    await task

    assert total_rows == 5_000
    assert ticks["count"] > 0


@pytest.mark.asyncio
async def test_iter_record_batches_uses_shared_blocking_bridge(monkeypatch: pytest.MonkeyPatch):
    frame = pd.DataFrame([{"value": index} for index in range(512)])
    calls = {"count": 0}

    async def _fake_run_blocking_async(
        func: Any,
        /,
        *args: Any,
        timeout_seconds: float | None = None,
        **kwargs: Any,
    ) -> Any:
        del timeout_seconds
        calls["count"] += 1
        return func(*args, **kwargs)

    monkeypatch.setattr(
        "polisyos.fabric.data_plane.streaming.run_blocking_async",
        _fake_run_blocking_async,
    )

    total_rows = 0
    async for batch in iter_record_batches(frame, batch_size=128):
        total_rows += len(batch)

    assert total_rows == 512
    assert calls["count"] == 4


@pytest.mark.asyncio
async def test_process_stream_dataset_propagates_backpressure(tmp_path: Path):
    stream_path = tmp_path / "backpressure.jsonl"
    stream_path.write_text(
        "\n".join(
            [
                '{"_message_id":"m1","event_time":"2024-06-15T12:00:00+00:00","value":1}',
                '{"_message_id":"m2","event_time":"2024-06-15T12:00:10+00:00","value":2}',
                '{"_message_id":"m3","event_time":"2024-06-15T12:00:20+00:00","value":3}',
                '{"_message_id":"m4","event_time":"2024-06-15T12:00:30+00:00","value":4}',
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    source_owner = _versioned_jsonl_owner(
        stream_path, dataset_id="backpressure", event_field="message_id"
    )
    ConnectorRegistry.reset_instance()
    registry = ConnectorRegistry.get_instance()
    registry.set_default_config(
        "stream.jsonl",
        ConnectionConfig(
            url=stream_path.as_uri(),
            headers={"X-Stream-ChunkSize": "1"},
        ),
    )

    store = FileSystemCAS(tmp_path / ".polisyos")
    cursor_store = CursorStore(store)
    result = await process_stream_dataset(
        source_progress_readers=(source_owner,),
        connector_id="stream.jsonl",
        dataset_id="backpressure",
        store=store,
        cursor_store=cursor_store,
        sanitize_rows=_valid_rows,
        runtime_options=StreamRuntimeOptions(
            max_buffered_rows=1,
            pause_seconds=0.0,
            window_policy=WindowPolicy(
                strategy=WindowStrategy.SESSION,
                size=300,
                session_gap_seconds=5,
                timestamp_field="event_time",
            ),
        ),
    )

    assert result.rows_emitted == 4
    assert result.backpressure_events >= 1
    assert len(result.window_refs) == 4


@pytest.mark.asyncio
async def test_stream_refuses_input_above_byte_capacity(tmp_path: Path):
    stream_path = tmp_path / "byte-backpressure.jsonl"
    stream_path.write_text(
        "\n".join(
            [
                '{"_message_id":"m1","event_time":"2024-06-15T12:00:00+00:00","value":"long"}',
                '{"_message_id":"m2","event_time":"2024-06-15T12:00:10+00:00","value":"long"}',
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    source_owner = _versioned_jsonl_owner(
        stream_path, dataset_id="byte-backpressure", event_field="message_id"
    )
    ConnectorRegistry.reset_instance()
    registry = ConnectorRegistry.get_instance()
    registry.set_default_config(
        "stream.jsonl",
        ConnectionConfig(
            url=stream_path.as_uri(),
            headers={"X-Stream-ChunkSize": "1"},
        ),
    )

    store = FileSystemCAS(tmp_path / ".polisyos")
    cursor_store = CursorStore(store)
    with pytest.raises(StreamCapacityError) as refusal:
        await process_stream_dataset(
            source_progress_readers=(source_owner,),
            connector_id="stream.jsonl",
            dataset_id="byte-backpressure",
            store=store,
            cursor_store=cursor_store,
            sanitize_rows=_valid_rows,
            runtime_options=StreamRuntimeOptions(
                max_buffered_bytes=1,
                pause_seconds=0.0,
                window_policy=WindowPolicy(strategy=WindowStrategy.SESSION, size=300),
            ),
            registry=registry,
        )
    assert refusal.value.stage == "input"
    assert refusal.value.bytes_size > refusal.value.max_bytes == 1
    assert cursor_store.find_latest_cursor("stream.jsonl", "byte-backpressure") is None
    assert cursor_store.find_latest_stream_checkpoint("stream.jsonl", "byte-backpressure") is None
    assert not list((tmp_path / ".polisyos").rglob("*.manifest.json"))


@pytest.mark.asyncio
async def test_stream_refuses_oversized_input_before_materialization(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B84: admission precedes sanitization, operator state, and CAS writes."""

    rows = [
        {
            "_message_id": f"m{index}",
            "event_time": f"2024-06-15T12:00:{index:02d}+00:00",
            "value": "x" * 128,
        }
        for index in range(3)
    ]
    stream_path = tmp_path / "oversized-chunk.jsonl"
    stream_path.write_text(
        "\n".join(json.dumps(row, sort_keys=True) for row in rows) + "\n",
        encoding="utf-8",
    )
    source_owner = _versioned_jsonl_owner(
        stream_path, dataset_id="oversized-chunk", event_field="message_id"
    )
    ConnectorRegistry.reset_instance()
    registry = ConnectorRegistry.get_instance()
    registry.set_default_config(
        "stream.jsonl",
        ConnectionConfig(
            url=stream_path.as_uri(),
            headers={"X-Stream-ChunkSize": "3"},
        ),
    )

    def forbidden_sanitize(*args: Any, **kwargs: Any):
        del args, kwargs
        pytest.fail("over-cap source input reached materialization/sanitization")

    store = FileSystemCAS(tmp_path / ".polisyos")
    cursor_store = CursorStore(store)
    with pytest.raises(StreamCapacityError) as refusal:
        await process_stream_dataset(
            source_progress_readers=(source_owner,),
            connector_id="stream.jsonl",
            dataset_id="oversized-chunk",
            store=store,
            cursor_store=cursor_store,
            sanitize_rows=forbidden_sanitize,
            runtime_options=StreamRuntimeOptions(
                batch_size=1,
                max_buffered_rows=1,
                max_buffered_bytes=1,
                pause_seconds=0.0,
                window_policy=WindowPolicy(strategy=WindowStrategy.SESSION, size=300),
            ),
            registry=registry,
        )
    assert refusal.value.stage == "input"
    assert refusal.value.rows == 3 and refusal.value.max_rows == 1
    assert cursor_store.find_latest_cursor("stream.jsonl", "oversized-chunk") is None
    assert cursor_store.find_latest_stream_checkpoint("stream.jsonl", "oversized-chunk") is None
    assert not list((tmp_path / ".polisyos").rglob("*.manifest.json"))


@pytest.mark.parametrize("strategy", list(BackpressureStrategy))
@pytest.mark.asyncio
async def test_stream_capacity_uses_exact_nested_escaped_json_utf8_bytes(
    tmp_path: Path,
    strategy: BackpressureStrategy,
) -> None:
    """Admit exact escaped JSON bytes, then refuse the next retained event row."""
    from tests._helpers.source_progress import finite_source_reader

    rows = [
        {
            "event_id": "m0",
            "source_version": 1,
            "event_time": "2024-06-15T12:00:00+00:00",
            "value": 'quote " slash \\ newline\n snowman ☃',
        },
        {
            "event_id": "m1",
            "source_version": 1,
            "event_time": "2024-06-15T12:00:01+00:00",
            "value": {"z": [1, True, None], "a": "café"},
        },
        {
            "event_id": "m2",
            "source_version": 1,
            "event_time": "2024-06-15T12:00:02+00:00",
            "value": ["overshoot", "🧭"],
        },
        {
            "event_id": "m3",
            "source_version": 1,
            "event_time": "2024-06-15T12:00:03+00:00",
            "value": "unreached",
        },
    ]
    encoded_rows = [
        json.dumps(row, sort_keys=True, ensure_ascii=True).encode("utf-8") for row in rows
    ]
    row_sizes = [len(row) for row in encoded_rows]
    assert row_sizes == [137, 133, 122, 104]
    exact_cap = sum(row_sizes[:2])

    dataset_id = f"capacity-exact-json-{strategy.value}"
    stream_path = tmp_path / f"{dataset_id}.jsonl"
    source_bytes = b"\n".join(encoded_rows) + b"\n"
    assert b"\\u2603" in source_bytes
    assert b"\\u00e9" in source_bytes
    assert b"\\ud83e\\udded" in source_bytes
    stream_path.write_bytes(source_bytes)
    source_reader = finite_source_reader(
        tmp_path / "source-owner",
        connector_id="stream.jsonl",
        dataset_id=dataset_id,
        schema_id=f"test.stream.capacity.{strategy.value}",
        snapshots=[("fixture-current", rows)],
        event_fields=("event_id",),
        version_fields=("source_version",),
        transport_path=stream_path,
    )

    ConnectorRegistry.reset_instance()
    registry = ConnectorRegistry.get_instance()
    registry.set_default_config(
        "stream.jsonl",
        ConnectionConfig(
            url=stream_path.as_uri(),
            headers={"X-Stream-ChunkSize": "1"},
        ),
    )
    contract = stream_processing_contract(
        dedupe_key_fields=("event_id", "source_version"),
        max_dedupe_keys=16,
        max_buffered_rows=100,
        max_buffered_bytes=exact_cap,
    )
    contract = contract.model_copy(
        update={"backpressure": contract.backpressure.model_copy(update={"strategy": strategy})}
    )
    options = StreamRuntimeOptions(
        batch_size=1,
        checkpoint_every_chunks=1,
        dedupe_key_fields=("event_id", "source_version"),
        max_dedupe_keys=16,
        max_buffered_rows=100,
        max_buffered_bytes=exact_cap,
        max_input_rows=100,
        max_input_bytes=exact_cap,
        pause_seconds=0.0,
        window_policy=WindowPolicy(
            strategy=WindowStrategy.SESSION,
            size=300,
            session_gap_seconds=10,
            timestamp_field="event_time",
        ),
        processing_contract=contract,
    )
    store = FileSystemCAS(tmp_path / ".polisyos")
    cursor_store = CursorStore(store)
    try:
        with pytest.raises(StreamCapacityError) as refusal:
            await process_stream_dataset(
                connector_id="stream.jsonl",
                dataset_id=dataset_id,
                store=store,
                cursor_store=cursor_store,
                sanitize_rows=_valid_rows,
                runtime_options=options,
                registry=registry,
                source_progress_readers=(source_reader,),
            )
    finally:
        await registry.shutdown_async()

    assert refusal.value.stage == "operator"
    assert refusal.value.rows == 3
    assert refusal.value.bytes_size == sum(row_sizes[:3])
    assert refusal.value.max_bytes == exact_cap
    checkpoint = cursor_store.find_latest_stream_checkpoint("stream.jsonl", dataset_id)
    assert checkpoint is not None
    assert checkpoint.offset == 1
    retained_entries = checkpoint.metadata["operator_state"]["accumulator"]["session_rows"]
    retained_rows = [entry["row"] for entry in retained_entries]
    assert [(row["event_id"], row["source_version"]) for row in retained_rows] == [
        ("m0", 1),
        ("m1", 1),
    ]
    assert (
        sum(
            len(json.dumps(row, sort_keys=True, ensure_ascii=True).encode("utf-8"))
            for row in retained_rows
        )
        == exact_cap
    )

    persisted_event_versions: list[tuple[str, int]] = []
    for artifact_id in store.iter_artifact_ids():
        manifest = store.get_manifest(artifact_id)
        if manifest.kind != "fabric.stream_chunk":
            continue
        payload = from_canonical_bytes(store.get_bytes(str(artifact_id)))
        if payload.get("dataset_id") == dataset_id:
            persisted_event_versions.extend(
                (str(row["event_id"]), int(row["source_version"])) for row in payload["data"]
            )
    # CAS enumeration is ordered by content identity, not transport sequence.
    assert sorted(persisted_event_versions) == [("m0", 1), ("m1", 1)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cap_name", "cap_value", "expected_stage"),
    [
        ("max_input_rows", 1, "input"),
        ("max_input_bytes", 1, "input"),
        ("max_output_refs", 1, "output"),
    ],
)
async def test_stream_manifest_caps_reach_real_admission(
    tmp_path: Path,
    cap_name: str,
    cap_value: int,
    expected_stage: str,
) -> None:
    """Configured manifest caps reach source admission and output retention."""
    stream_path = tmp_path / "manifest-capped.jsonl"
    rows = [
        {"_message_id": "m1", "value": 1},
        {"_message_id": "m2", "value": 2},
    ]
    stream_path.write_text(
        "\n".join(json.dumps(row, sort_keys=True) for row in rows) + "\n",
        encoding="utf-8",
    )
    source_owner = _versioned_jsonl_owner(
        stream_path, dataset_id="manifest-capped", event_field="message_id"
    )
    ConnectorRegistry.reset_instance()
    registry = ConnectorRegistry.get_instance()
    registry.set_default_config(
        "stream.jsonl",
        ConnectionConfig(
            url=stream_path.as_uri(),
            headers={"X-Stream-ChunkSize": "2" if expected_stage == "input" else "1"},
        ),
    )

    streaming = {
        "batch_size": 1,
        "checkpoint_every_chunks": 1,
        "max_input_rows": 100,
        "max_input_bytes": 100_000,
        "max_output_refs": 100,
        "window": {"strategy": "count", "size": 1},
    }
    streaming[cap_name] = cap_value
    options = _stream_runtime_options_from_manifest({"streaming": streaming})
    assert getattr(options, cap_name) == cap_value

    def forbidden_sanitize(*args: Any, **kwargs: Any):
        del args, kwargs
        pytest.fail("over-cap manifest input reached row materialization")

    store = FileSystemCAS(tmp_path / ".polisyos")
    cursor_store = CursorStore(store)
    try:
        with pytest.raises(StreamCapacityError) as refusal:
            await process_stream_dataset(
                source_progress_readers=(source_owner,),
                connector_id="stream.jsonl",
                dataset_id="manifest-capped",
                store=store,
                cursor_store=cursor_store,
                sanitize_rows=forbidden_sanitize if expected_stage == "input" else _valid_rows,
                runtime_options=options,
                registry=registry,
            )
        assert refusal.value.stage == expected_stage
        if cap_name == "max_input_rows":
            assert refusal.value.max_rows == cap_value
        elif cap_name == "max_input_bytes":
            assert refusal.value.max_bytes == cap_value
        else:
            assert refusal.value.max_rows == cap_value
        if expected_stage == "input":
            assert cursor_store.find_latest_cursor("stream.jsonl", "manifest-capped") is None
            assert (
                cursor_store.find_latest_stream_checkpoint("stream.jsonl", "manifest-capped")
                is None
            )
            assert not list((tmp_path / ".polisyos").rglob("*.manifest.json"))
    finally:
        await registry.shutdown_async()


def test_stream_manifest_rejects_malformed_capacity_instead_of_ignoring_it() -> None:
    with pytest.raises(ValueError, match="max_input_rows must be a positive integer"):
        _stream_runtime_options_from_manifest({"streaming": {"max_input_rows": "2"}})


@pytest.mark.asyncio
async def test_stream_spill_to_disk_does_not_silently_buffer_oversized_chunk(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B84 negative witness: declared spill must bound memory or fail explicitly."""

    rows = [
        {
            "_message_id": f"spill-{index}",
            "event_time": f"2024-06-15T13:00:{index:02d}+00:00",
            "value": "y" * 128,
        }
        for index in range(3)
    ]
    stream_path = tmp_path / "spill-contract.jsonl"
    stream_path.write_text(
        "\n".join(json.dumps(row, sort_keys=True) for row in rows) + "\n",
        encoding="utf-8",
    )
    source_owner = _versioned_jsonl_owner(
        stream_path, dataset_id="spill-control", event_field="message_id"
    )
    source_owner_2 = _versioned_jsonl_owner(
        stream_path, dataset_id="spill-pressure", event_field="message_id"
    )

    def registry_for_stream() -> ConnectorRegistry:
        ConnectorRegistry.reset_instance()
        registry = ConnectorRegistry.get_instance()
        registry.set_default_config(
            "stream.jsonl",
            ConnectionConfig(
                url=stream_path.as_uri(),
                headers={"X-Stream-ChunkSize": "3"},
            ),
        )
        return registry

    window_policy = WindowPolicy(
        strategy=WindowStrategy.SESSION,
        size=300,
        session_gap_seconds=300,
        timestamp_field="event_time",
    )
    control_store = FileSystemCAS(tmp_path / "control")
    control = await process_stream_dataset(
        source_progress_readers=(source_owner,),
        connector_id="stream.jsonl",
        dataset_id="spill-control",
        store=control_store,
        cursor_store=CursorStore(control_store),
        sanitize_rows=_valid_rows,
        runtime_options=StreamRuntimeOptions(
            batch_size=1,
            max_dedupe_keys=8,
            max_buffered_rows=10,
            max_buffered_bytes=100_000,
            window_policy=window_policy,
        ),
        registry=registry_for_stream(),
    )
    assert control.chunk_refs
    control_chunk = from_canonical_bytes(control_store.get_bytes(control.chunk_refs[0].artifact_id))
    expected_ids = tuple(row["_message_id"] for row in control_chunk["data"])

    observed_buffer: list[tuple[int, int, int]] = []
    original_add_rows_with_refs = StreamWindowAccumulator.add_rows_with_refs

    def observe_buffer_after_add(
        accumulator: StreamWindowAccumulator,
        clean_rows: list[dict[str, Any]],
        contributor_refs: tuple[str, ...],
    ) -> list[Any]:
        emissions = original_add_rows_with_refs(
            accumulator,
            clean_rows,
            contributor_refs,
        )
        observed_buffer.append(
            (
                accumulator.buffered_rows(),
                accumulator.buffered_bytes(),
                len(clean_rows),
            )
        )
        return emissions

    monkeypatch.setattr(
        StreamWindowAccumulator,
        "add_rows_with_refs",
        observe_buffer_after_add,
    )
    pressure_store = FileSystemCAS(tmp_path / "pressure")
    spill_contract = stream_processing_contract().model_copy(
        update={
            "backpressure": BackpressurePolicy(
                strategy=BackpressureStrategy.SPILL_TO_DISK,
                max_buffered_rows=1,
                max_buffered_bytes=1,
                pause_seconds=0.0,
            )
        }
    )
    try:
        pressured = await process_stream_dataset(
            source_progress_readers=(source_owner_2,),
            connector_id="stream.jsonl",
            dataset_id="spill-pressure",
            store=pressure_store,
            cursor_store=CursorStore(pressure_store),
            sanitize_rows=_valid_rows,
            runtime_options=StreamRuntimeOptions(
                batch_size=1,
                max_dedupe_keys=8,
                max_buffered_rows=1,
                max_buffered_bytes=1,
                pause_seconds=0.0,
                window_policy=window_policy,
                processing_contract=spill_contract,
            ),
            registry=registry_for_stream(),
        )
    except RuntimeError as exc:
        # A bounded implementation may explicitly defer/disable spill.  The
        # current pause path is not such an explicit outcome.
        message = str(exc).casefold()
        assert "spill" in message or "unsupported" in message
        return

    assert observed_buffer
    assert observed_buffer[0][2] == len(expected_ids)
    assert max(rows for rows, _bytes, _batch in observed_buffer) <= 1
    assert max(bytes_size for _rows, bytes_size, _batch in observed_buffer) <= 1
    assert pressured.rows_emitted == control.rows_emitted
    assert pressured.chunk_refs
    pressured_chunk = from_canonical_bytes(
        pressure_store.get_bytes(pressured.chunk_refs[0].artifact_id)
    )
    assert tuple(row["_message_id"] for row in pressured_chunk["data"]) == expected_ids


@pytest.mark.asyncio
async def test_process_stream_dataset_enforces_backpressure_event_budget(tmp_path: Path):
    stream_path = tmp_path / "backpressure-budget.jsonl"
    stream_path.write_text(
        "\n".join(
            [
                '{"_message_id":"m1","event_time":"2024-06-15T12:00:00+00:00","value":1}',
                '{"_message_id":"m2","event_time":"2024-06-15T12:00:10+00:00","value":2}',
                '{"_message_id":"m3","event_time":"2024-06-15T12:00:20+00:00","value":3}',
                '{"_message_id":"m4","event_time":"2024-06-15T12:00:30+00:00","value":4}',
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    source_owner = _versioned_jsonl_owner(
        stream_path, dataset_id="backpressure-budget", event_field="message_id"
    )
    ConnectorRegistry.reset_instance()
    registry = ConnectorRegistry.get_instance()
    registry.set_default_config(
        "stream.jsonl",
        ConnectionConfig(
            url=stream_path.as_uri(),
            headers={"X-Stream-ChunkSize": "1"},
        ),
    )
    processing = stream_processing_contract().model_copy(
        update={
            "backpressure": BackpressurePolicy(max_backpressure_events=1),
        }
    )

    with pytest.raises(RuntimeError, match="backpressure event budget"):
        await process_stream_dataset(
            source_progress_readers=(source_owner,),
            connector_id="stream.jsonl",
            dataset_id="backpressure-budget",
            store=FileSystemCAS(tmp_path / ".polisyos"),
            cursor_store=CursorStore(FileSystemCAS(tmp_path / ".polisyos")),
            sanitize_rows=_valid_rows,
            runtime_options=StreamRuntimeOptions(
                max_buffered_rows=1,
                pause_seconds=0.0,
                processing_contract=processing,
                window_policy=WindowPolicy(
                    strategy=WindowStrategy.SESSION,
                    size=300,
                    session_gap_seconds=5,
                    timestamp_field="event_time",
                ),
            ),
            registry=registry,
        )


@pytest.mark.asyncio
async def test_process_stream_dataset_uses_async_adapters_and_injected_registry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stream_path = tmp_path / "async-stream.jsonl"
    stream_path.write_text(
        "\n".join(
            [
                '{"_message_id":"m1","value":1}',
                '{"_message_id":"m2","value":2}',
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    source_owner = _versioned_jsonl_owner(
        stream_path, dataset_id="async-events", event_field="message_id"
    )
    ConnectorRegistry.reset_instance()
    registry = ConnectorRegistry.get_instance()
    registry.set_default_config(
        "stream.jsonl",
        ConnectionConfig(
            url=stream_path.as_uri(),
            headers={"X-Stream-ChunkSize": "1"},
        ),
    )

    sync_store = FileSystemCAS(tmp_path / ".polisyos")
    async_store = AsyncArtifactStoreAdapter(sync_store, timeout_seconds=2.0)
    async_cursor_store = AsyncCursorStoreAdapter(
        CursorStore(sync_store),
        timeout_seconds=2.0,
    )
    monkeypatch.setattr(
        "polisyos.fabric.data_plane.streaming._default_connector_registry",
        lambda: (_ for _ in ()).throw(AssertionError("global registry should not be used")),
    )

    result = await process_stream_dataset(
        source_progress_readers=(source_owner,),
        connector_id="stream.jsonl",
        dataset_id="async-events",
        store=async_store,
        cursor_store=async_cursor_store,
        sanitize_rows=_valid_rows,
        runtime_options=StreamRuntimeOptions(checkpoint_every_chunks=1),
        registry=registry,
    )

    assert result.rows_emitted == 2
    latest = await async_cursor_store.find_latest_stream_checkpoint(
        "stream.jsonl",
        "async-events",
    )
    assert latest is not None
    assert latest.lifecycle_state == StreamLifecycleState.CLOSED


@pytest.mark.asyncio
async def test_streaming_source_session_create_uses_registry_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stream_path = tmp_path / "provider-stream.jsonl"
    stream_path.write_text('{"_message_id":"m1","value":1}\n', encoding="utf-8")
    ConnectorRegistry.reset_instance()
    registry = ConnectorRegistry.get_instance()
    registry.set_default_config(
        "stream.jsonl",
        ConnectionConfig(
            url=stream_path.as_uri(),
            headers={"X-Stream-ChunkSize": "1"},
        ),
    )

    monkeypatch.setattr(
        "polisyos.fabric.data_plane.streaming._default_connector_registry",
        lambda: (_ for _ in ()).throw(AssertionError("global registry should not be used")),
    )

    session = await StreamingSourceSession.create(
        connector_id="stream.jsonl",
        dataset_id="provider-events",
        registry_provider=lambda: registry,
    )
    try:
        chunk = await session.poll()
        assert chunk is not None
        assert chunk.row_count == 1
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_bound_optional_presence_does_not_emit_removal_cdc(
    tmp_path: Path,
) -> None:
    """Declared optional absence is not a breaking field removal."""
    stream_path = tmp_path / "optional-cdc-stream.jsonl"
    stream_path.write_text(
        "\n".join(
            [
                '{"_message_id":"m1","message_id":"m1","value":1,"note":"first"}',
                '{"_message_id":"m2","message_id":"m2","value":2}',
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    source_owner = _versioned_jsonl_owner(
        stream_path, dataset_id="optional-cdc-events", event_field="message_id"
    )
    ConnectorRegistry.reset_instance()
    registry = ConnectorRegistry.get_instance()
    registry.set_default_config(
        "stream.jsonl",
        ConnectionConfig(
            url=stream_path.as_uri(),
            headers={"X-Stream-ChunkSize": "1"},
        ),
    )
    contracts, contract = _register_optional_stream_contract(
        registry,
        dataset_id="optional-cdc-events",
    )
    binding = StreamSchemaBinding.from_contract(
        contract,
        registry_revision=contracts.revision,
    )

    store = FileSystemCAS(tmp_path / ".polisyos")

    def _bound_sanitizer(batch: Any, **kwargs: Any):
        return _sanitize_stream_rows(
            batch,
            schema=binding.schema,
            schema_binding=binding,
            **kwargs,
        )

    result = await process_stream_dataset(
        source_progress_readers=(source_owner,),
        connector_id="stream.jsonl",
        dataset_id="optional-cdc-events",
        store=store,
        cursor_store=CursorStore(store),
        sanitize_rows=_bound_sanitizer,
        runtime_options=StreamRuntimeOptions(checkpoint_every_chunks=1),
        registry=registry,
        schema_binding=binding,
    )

    assert result.rows_emitted == 2
    cdc_payloads = [
        from_canonical_bytes(store.get_bytes(ref.artifact_id)) for ref in result.cdc_event_refs
    ]
    assert len(cdc_payloads) == 1
    cdc_payload = cdc_payloads[0]
    assert cdc_payload["compatibility"] == "compatible_additive"
    assert cdc_payload["added_fields"] == ["_message_id"]
    assert "note" not in cdc_payload["removed_fields"]
    assert cdc_payload["schema_binding"] == binding.snapshot()
    assert result.final_checkpoint is not None
    assert result.final_checkpoint.schema_fingerprint == binding.fingerprint
    assert result.final_checkpoint.metadata["schema_binding"] == binding.snapshot()
    assert result.final_checkpoint.metadata["visible_fields"] == [
        "_message_id",
        "message_id",
        "source_version",
        "value",
    ]


def test_stream_schema_binding_rejects_registry_revision_change() -> None:
    """A changed contract revision cannot be reused for a frozen stream run."""
    from polisyos.fabric.data_plane.streaming import _assert_stream_schema_binding_current

    ConnectorRegistry.reset_instance()
    registry = ConnectorRegistry.get_instance()
    contracts, contract = _register_optional_stream_contract(
        registry,
        dataset_id="binding_revision_events",
    )
    binding = StreamSchemaBinding.from_contract(
        contract,
        registry_revision=contracts.revision,
    )

    updated_schema = DataSchema(
        schema_id=contract.schema.schema_id,
        version=SchemaVersion(1, 1, 0),
        fields=(
            *contract.schema.fields,
            FieldSpec(name="extra", data_type=SchemaType.STRING, presence="optional"),
        ),
        primary_key=contract.schema.primary_key,
        required_completeness=0.0,
    )
    contracts.register(
        ConnectorSchemaContract(
            contract_id=contract.contract_id,
            connector_id=contract.connector_id,
            dataset_id=contract.dataset_id,
            schema=updated_schema,
            created_by="B86-tests",
        )
    )

    with pytest.raises(CursorStoreError, match="binding changed"):
        _assert_stream_schema_binding_current(
            registry,
            binding,
            connector_id="stream.jsonl",
            dataset_id="binding_revision_events",
        )


@pytest.mark.asyncio
async def test_stream_resume_rejects_legacy_checkpoint_without_schema_binding(
    tmp_path: Path,
) -> None:
    """A declared schema cannot silently reinterpret a legacy checkpoint."""
    stream_path = tmp_path / "legacy-binding-stream.jsonl"
    stream_path.write_text('{"message_id":"m1","value":1}\n', encoding="utf-8")
    source_owner = _versioned_jsonl_owner(stream_path, dataset_id="legacy-binding-events")
    ConnectorRegistry.reset_instance()
    registry = ConnectorRegistry.get_instance()
    registry.set_default_config(
        "stream.jsonl",
        ConnectionConfig(url=stream_path.as_uri()),
    )
    _register_optional_stream_contract(
        registry,
        dataset_id="legacy-binding-events",
    )

    store = FileSystemCAS(tmp_path / ".polisyos")
    source_metadata = _source_bound_checkpoint_metadata(source_owner, store)
    CursorStore(store).save_stream_checkpoint(
        StreamCheckpoint(
            checkpoint_id="stream.jsonl:legacy-binding-events:default:1",
            stream_id="stream.jsonl:legacy-binding-events:default",
            connector_id="stream.jsonl",
            dataset_id="legacy-binding-events",
            offset=1,
            metadata={**source_metadata, "schema_fields": ["message_id", "value", "note"]},
            created_at=datetime.now(UTC),
        )
    )

    with pytest.raises(CursorStoreError, match="schema binding is missing"):
        await process_stream_dataset(
            source_progress_readers=(source_owner,),
            connector_id="stream.jsonl",
            dataset_id="legacy-binding-events",
            store=store,
            cursor_store=CursorStore(store),
            sanitize_rows=_valid_rows,
            registry=registry,
        )


@pytest.mark.asyncio
async def test_process_stream_dataset_persists_cdc_events_via_async_store_adapter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stream_path = tmp_path / "cdc-stream.jsonl"
    stream_path.write_text(
        "\n".join(
            [
                '{"_message_id":"m1","value":1}',
                '{"_message_id":"m2","value":2,"new_field":"x"}',
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    source_owner = _versioned_jsonl_owner(
        stream_path, dataset_id="cdc-events", event_field="message_id"
    )
    ConnectorRegistry.reset_instance()
    registry = ConnectorRegistry.get_instance()
    registry.set_default_config(
        "stream.jsonl",
        ConnectionConfig(
            url=stream_path.as_uri(),
            headers={"X-Stream-ChunkSize": "1"},
        ),
    )

    sync_store = FileSystemCAS(tmp_path / ".polisyos")
    async_store = AsyncArtifactStoreAdapter(sync_store, timeout_seconds=2.0)
    async_cursor_store = AsyncCursorStoreAdapter(
        CursorStore(sync_store),
        timeout_seconds=2.0,
    )
    seen_kinds: list[str] = []
    original_put_json = AsyncArtifactStoreAdapter.put_json

    async def _tracked_put_json(
        self,
        obj: object,
        opts: Any,
        canon_spec: Any = None,
        *,
        return_selected_profile: bool = False,
    ):
        seen_kinds.append(str(opts.kind))
        return await original_put_json(
            self, obj, opts, canon_spec=canon_spec, return_selected_profile=return_selected_profile
        )

    monkeypatch.setattr(AsyncArtifactStoreAdapter, "put_json", _tracked_put_json)
    monkeypatch.setattr(
        "polisyos.fabric.data_plane.streaming.persist_cdc_schema_change_event",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("sync CDC persistence should not run on async path")
        ),
    )

    result = await process_stream_dataset(
        source_progress_readers=(source_owner,),
        connector_id="stream.jsonl",
        dataset_id="cdc-events",
        store=async_store,
        cursor_store=async_cursor_store,
        sanitize_rows=_valid_rows,
        runtime_options=StreamRuntimeOptions(checkpoint_every_chunks=1),
        registry=registry,
    )

    assert result.rows_emitted == 2
    assert len(result.cdc_event_refs) == 1
    assert "fabric.cdc_schema_change" in seen_kinds
    cdc_payload = from_canonical_bytes(sync_store.get_bytes(result.cdc_event_refs[0].artifact_id))
    assert cdc_payload["compatibility"] == "compatible_additive"
    assert cdc_payload["handling_action"] == "accept"
    assert cdc_payload["processing"]["guarantee"] == "replay_only"


@pytest.mark.asyncio
async def test_process_stream_dataset_quarantines_incompatible_cdc_breaking_change(
    tmp_path: Path,
) -> None:
    stream_path = tmp_path / "breaking-cdc-stream.jsonl"
    stream_path.write_text(
        "\n".join(
            [
                '{"_message_id":"m1","value":1}',
                '{"_message_id":"m2"}',
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    source_owner = _versioned_jsonl_owner(
        stream_path, dataset_id="breaking-cdc-events", event_field="message_id"
    )
    ConnectorRegistry.reset_instance()
    registry = ConnectorRegistry.get_instance()
    registry.set_default_config(
        "stream.jsonl",
        ConnectionConfig(
            url=stream_path.as_uri(),
            headers={"X-Stream-ChunkSize": "1"},
        ),
    )

    store = FileSystemCAS(tmp_path / ".polisyos")
    result = await process_stream_dataset(
        source_progress_readers=(source_owner,),
        connector_id="stream.jsonl",
        dataset_id="breaking-cdc-events",
        store=store,
        cursor_store=CursorStore(store),
        sanitize_rows=_valid_rows,
        runtime_options=StreamRuntimeOptions(checkpoint_every_chunks=1),
        registry=registry,
    )

    assert result.rows_emitted == 1
    assert len(result.chunk_refs) == 1
    assert len(result.cdc_event_refs) == 1
    assert result.quarantined_rows == 1
    cdc_payload = from_canonical_bytes(store.get_bytes(result.cdc_event_refs[0].artifact_id))
    assert cdc_payload["compatibility"] == "incompatible_breaking"
    assert cdc_payload["handling_action"] == "quarantine"
    assert cdc_payload["processing"]["cdc_schema_changes"]["breaking_change_action"] == "quarantine"
    records = list_quarantine_records(
        store,
        source="stream:stream.jsonl:breaking-cdc-events",
        reason="cdc_schema_change_incompatible_breaking",
    )
    assert len(records) == 1
    assert records[0][1].context["cdc_event_ref"] == str(result.cdc_event_refs[0].artifact_id)


def test_stream_input_frame_guard_counts_dataframe_rows_and_keeps_other_payloads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a complete tabular admission surface is counted as a frame."""
    from polisyos.fabric.data_plane import streaming as streaming_mod

    observations: list[tuple[str, int]] = []

    def _capture_capacity(**kwargs: object) -> None:
        observations.append((str(kwargs["stage"]), int(kwargs["rows"])))

    monkeypatch.setattr(streaming_mod, "_admit_stream_capacity", _capture_capacity)
    options = StreamRuntimeOptions()

    frame = pd.DataFrame([{"id": "first"}, {"id": "second"}])
    streaming_mod._admit_stream_input(frame, options)
    frame_observations = observations.copy()
    assert frame_observations[0] == ("input", 2)
    assert frame_observations[-1] == ("input", 2)
    assert all(stage == "input" for stage, _rows in frame_observations)

    observations.clear()

    class PartialFrame:
        columns = ("id",)

        def itertuples(
            self, *, index: bool = True, name: str | None = "Pandas"
        ) -> Iterator[tuple[object, ...]]:
            return iter((("one",),))

    streaming_mod._admit_stream_input(PartialFrame(), options)
    assert observations == [("input", 1)]
