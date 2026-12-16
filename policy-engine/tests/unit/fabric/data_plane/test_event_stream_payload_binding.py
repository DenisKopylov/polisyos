"""Check source byte identity through real JSONL ingestion, persistence and reopen."""

from __future__ import annotations

import asyncio
import hashlib
import json
from contextlib import suppress
from typing import TYPE_CHECKING, Any

import aiohttp
import pytest

from polisyos.core.artifacts import ArtifactRef, FileSystemCAS
from polisyos.fabric.connectors.base import ConnectionConfig, FetchRequest, FetchResult
from polisyos.fabric.connectors.cache.store import ResultSerializer
from polisyos.fabric.connectors.registry import ConnectorRegistry
from polisyos.fabric.connectors.sources.event_stream import EventStreamConnector
from polisyos.fabric.data_plane.cursor_store import CursorStore
from polisyos.fabric.data_plane.orchestrator import (
    advance_bounded_source_partition,
    build_partitioned_ingestion_plan,
    run_orchestrated_ingestion,
)
from polisyos.fabric.ingestion.ingestion_providers import resolve_ingestion_dependencies
from tests._helpers.source_progress import finite_source_reader, write_source_history

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit

PAYLOAD = b' {"value": 1, "id": "a"}\r\n\n{"id":"b", "value":2}\n'
DATASET = "events"


def test_selected_cache_payload_uses_the_exact_event_source(tmp_path: Path) -> None:
    """A reopened payload proves the raw byte digest even after the file changes."""
    source = tmp_path / "events.jsonl"
    source.write_bytes(PAYLOAD)
    root = tmp_path / "cas"
    config = ConnectionConfig(url=source.as_uri())
    registry = ConnectorRegistry()
    registry.register(EventStreamConnector, config=config)
    captured: list[tuple[FetchResult[Any], ArtifactRef]] = []

    def observe(
        connector_id: str,
        dataset_id: str,
        request: FetchRequest,
        original: FetchResult[Any],
        persisted: FetchResult[Any],
        ref: ArtifactRef,
        evidence: object,
    ) -> None:
        assert connector_id == EventStreamConnector.connector_id
        assert dataset_id == request.dataset_id == DATASET
        assert persisted.data == original.data
        assert evidence is not None
        captured.append((original, ref))

    result = run_orchestrated_ingestion(
        connector_manifest={
            "datasets": [{"connector_id": EventStreamConnector.connector_id, "dataset_id": DATASET}]
        },
        source="event-fixture",
        license_name="synthetic",
        cas_root=root,
        connection_config=config,
        ingestion_dependencies=resolve_ingestion_dependencies(registry=registry),
        persisted_result_sink=observe,
    )
    assert result.status == "completed" and result.datasets_fetched == 1
    assert result.data_snapshot_ref is not None and result.evidence_bundle_ref is not None
    [(original, ref)] = captured
    assert ref.manifest_profile_sha256 is not None
    source.write_bytes(b'{"value":7, "id":"c"}\n')
    reopened = FileSystemCAS(root)
    assert reopened.verify(ref).ok
    wire = reopened.get_bytes(ref)
    restored = ResultSerializer.deserialize(wire)
    stored = wire[4 + int.from_bytes(wire[:4], "big") :]
    digest = "sha256:" + hashlib.sha256(stored).hexdigest()
    assert original.version.content_hash == restored.version.content_hash == digest
    assert stored == PAYLOAD
    assert restored.data == [{"id": "a", "value": 1}, {"id": "b", "value": 2}]
    assert ResultSerializer.serialize(restored) == (wire, ref.media_type)
    changed = wire.removesuffix(stored) + stored.replace(b":2}", b":3}")
    assert len(wire) == len(changed) and changed != wire
    with pytest.raises(ValueError):
        ResultSerializer.deserialize(changed)
    derived = restored.model_copy(update={"data": [restored.data[1]], "row_count": 1})
    transformed, media = ResultSerializer.serialize(derived)
    assert media.endswith("+application/json")
    assert PAYLOAD not in transformed and b'"id":"a"' not in transformed
    assert ResultSerializer.deserialize(transformed).data == derived.data
    with pytest.raises(ValueError, match="derived_payload_unverified"):
        ResultSerializer.deserialize(
            transformed.replace(b"derived_payload_sha256", b"unknown_payload_sha256")
        )

    restored.data[0]["value"] = True
    with pytest.raises(ValueError):
        ResultSerializer.serialize(restored)


@pytest.mark.asyncio
async def test_interrupted_http_read_never_yields_a_chunk_or_reuses_old_headers() -> None:
    """Interrupt a real body after a valid row, cancel the next read, then replace it."""
    requests: list[bytes] = []
    blocked = asyncio.Event()
    closed = asyncio.Event()
    replacement = b'{"id":"fresh","value":4}\n'

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            requests.append(await reader.readuntil(b"\r\n\r\n"))
            attempt = len(requests)
            status = b"206 Partial Content" if attempt == 3 else b"200 OK"
            body = PAYLOAD if attempt <= 2 else replacement
            etag = b'"old"' if attempt <= 2 else b'"new"'
            if attempt == 4:
                etag += b'\r\nETag: "other"'
            writer.write(
                b"HTTP/1.1 "
                + status
                + b"\r\nConnection: close\r\netag: "
                + etag
                + b"\r\nContent-Length: "
                + str(len(body)).encode()
                + b"\r\n\r\n"
                + (body.splitlines(keepends=True)[0] if attempt <= 2 else body)
            )
            await writer.drain()
            if attempt == 2:
                blocked.set()
                with suppress(ConnectionResetError):
                    assert await reader.read() == b""
                closed.set()
        finally:
            writer.close()
            with suppress(ConnectionResetError):
                await writer.wait_closed()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    async with server, asyncio.timeout(10):
        port = server.sockets[0].getsockname()[1]
        connector = EventStreamConnector()
        request = FetchRequest(dataset_id=DATASET)
        handle = await connector.connect(
            ConnectionConfig(
                url=f"http://127.0.0.1:{port}/events.jsonl",
                headers={"X-Stream-ChunkSize": "1"},
            )
        )
        with pytest.raises(aiohttp.ClientPayloadError):
            await anext(connector.fetch_stream(handle, request))
        pending = asyncio.create_task(connector.fetch(handle, request))
        await blocked.wait()
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        await closed.wait()
        with pytest.raises(ValueError, match="partial_location_response"):
            await connector.fetch(handle, request)
        with pytest.raises(ValueError, match="ambiguous_location_validator"):
            await connector.fetch(handle, request)
        result = await connector.fetch(handle, request)
        await connector.disconnect(handle)
    assert len(requests) == 5
    assert all(b"range:" not in req.lower() for req in requests)
    assert result.version.value == '"new"'
    assert result.version.content_hash == "sha256:" + hashlib.sha256(replacement).hexdigest()
    assert result.data == [{"id": "fresh", "value": 4}]
    wire, _ = ResultSerializer.serialize(result)
    assert wire.endswith(replacement)


def test_interrupted_whole_source_keeps_predecessor_until_full_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A valid prefix of the next owner cut must not move the selected partition."""
    source = tmp_path / "events.jsonl"
    root = tmp_path / "cas"
    old = [{"event_id": "a", "source_version": "original"}]
    new = [*old, {"event_id": "a", "source_version": "updated"}]
    source.write_text(json.dumps(old[0]) + "\n")
    owner = finite_source_reader(
        tmp_path / "source",
        connector_id=EventStreamConnector.connector_id,
        dataset_id=DATASET,
        schema_id="test.events",
        snapshots=[("3", old)],
        transport_path=source,
    )
    plan = build_partitioned_ingestion_plan(
        plan_id="events-retry",
        connector_id=EventStreamConnector.connector_id,
        dataset_id=DATASET,
        partition_key="default",
        partitions=[{"partition_id": "whole"}],
    )

    def advance(previous: ArtifactRef | None) -> ArtifactRef:
        return advance_bounded_source_partition(
            plan=plan,
            source_reader=owner,
            connection_config=ConnectionConfig(url=source.as_uri()),
            cas_root=root,
            expected_prior_ref=previous,
        )

    first = advance(None)
    write_source_history(owner, [("3", old), ("9", new)])
    with pytest.raises(ValueError, match="whole JSONL source differs"):
        advance(first)
    cursors = CursorStore(FileSystemCAS(root))
    prior = cursors.find_partition_frontier_state(plan.plan_id, "whole")
    assert prior is not None and prior.source_cursor == "3"
    assert cursors.find_partition_frontier(plan.plan_id, "whole") == first
    source.write_text("".join(json.dumps(row) + "\n" for row in new))
    from polisyos.fabric.ingestion import partition_capture

    def interrupt(*_args: object, **_kwargs: object) -> None:
        raise asyncio.CancelledError

    with monkeypatch.context() as patch:
        patch.setattr(partition_capture, "capture_verified_partition_source", interrupt)
        with pytest.raises(asyncio.CancelledError):
            advance(first)
    assert cursors.find_partition_frontier(plan.plan_id, "whole") == first
    assert cursors.find_partition_frontier_state(plan.plan_id, "whole") == prior
    second = advance(first)
    current = cursors.find_partition_frontier_state(plan.plan_id, "whole")
    assert current is not None and (current.source_cursor, current.cardinality) == ("9", 2)
    assert cursors.find_partition_frontier(plan.plan_id, "whole") == second
    assert cursors.load_partition_commit(second).attempt.expected_prior_ref == first
