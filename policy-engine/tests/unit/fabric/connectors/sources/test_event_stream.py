from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from polisyos.core.canon import content_hash
from polisyos.fabric.connectors._event_stream_rows import EventStreamRows
from polisyos.fabric.connectors.base import ConnectionConfig, FetchRequest
from polisyos.fabric.connectors.sources import event_stream as event_stream_module
from polisyos.fabric.connectors.sources.event_stream import EventStreamConnector
from polisyos.ir.connectors import DataVersion, VersionStrategy


def _version(payload: bytes, *, etag: str | None = None) -> DataVersion:
    digest = "sha256:" + content_hash(payload)
    if etag is not None:
        return DataVersion(
            strategy=VersionStrategy.ETAG,
            value=etag,
            timestamp=datetime.now(UTC),
            content_hash=digest,
        )
    return DataVersion(
        strategy=VersionStrategy.CONTENT_HASH,
        value=digest,
        timestamp=datetime.now(UTC),
        content_hash=digest,
    )


def test_event_stream_rows_reparse_only_matching_payload_and_version() -> None:
    payload = b'{"id":"a","value":1}\n7\n'
    version = _version(payload, etag="etag-v1")

    rows = EventStreamRows.from_payload(payload, version)

    assert rows == [{"id": "a", "value": 1}, {"value": 7}]
    assert rows.raw_payload == payload
    assert rows.version == version
    assert rows.verified_payload(version) == payload
    with pytest.raises(AttributeError, match="metadata is immutable"):
        rows.raw_payload = b"changed"
    with pytest.raises(ValueError, match="version_mismatch"):
        rows.verified_payload(_version(payload, etag="etag-v2"))


def test_event_stream_rows_reject_digest_and_typed_value_drift() -> None:
    payload = b'{"value":1}\n'
    version = _version(payload)
    with pytest.raises(ValueError, match="digest_mismatch"):
        EventStreamRows.from_payload(payload, _version(b'{"value":2}\n'))

    rows = EventStreamRows.from_payload(payload, version)
    rows[0]["value"] = True
    with pytest.raises(ValueError, match="rows_payload_mismatch"):
        rows.verified_payload(version)


def test_event_stream_rows_handle_nan_and_signed_zero_exactly() -> None:
    payload = b'{"not_finite":NaN,"negative_zero":-0.0}\n'
    version = _version(payload)
    rows = EventStreamRows.from_payload(payload, version)
    assert rows.verified_payload(version) == payload

    rows[0]["negative_zero"] = 0.0
    with pytest.raises(ValueError, match="rows_payload_mismatch"):
        rows.verified_payload(version)


@pytest.mark.asyncio
async def test_event_stream_fetch_binds_rows_and_version_to_one_payload_read(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    payload = b'{"_message_id":"m1","kind":"created","value":1}\n'
    calls = 0

    async def read_once(
        _config: ConnectionConfig,
        *,
        prefixes: tuple[str, ...],
    ) -> tuple[bytes, dict[str, str]]:
        nonlocal calls
        calls += 1
        assert prefixes == ("X-Stream-",)
        return payload, {"ETag": "etag-v1"}

    monkeypatch.setattr(event_stream_module, "read_location_bytes", read_once)
    connector = EventStreamConnector()
    handle = await connector.connect(ConnectionConfig(url=str(tmp_path / "events.jsonl")))
    result = await connector.fetch(handle, FetchRequest(dataset_id="events"))
    await connector.disconnect(handle)

    assert calls == 1
    assert type(result.data) is EventStreamRows
    assert result.data == [{"_message_id": "m1", "kind": "created", "value": 1}]
    assert result.version.strategy is VersionStrategy.ETAG
    assert result.version.value == "etag-v1"
    assert result.version.content_hash == "sha256:" + content_hash(payload)
    assert result.data.verified_payload(result.version) == payload
    assert result.bytes_transferred == len(payload)


@pytest.mark.asyncio
async def test_event_stream_fetch_stream_parses_the_single_read(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    payload = b'{"id":"a"}\n{"id":"b"}\n'
    calls = 0

    async def read_once(
        _config: ConnectionConfig,
        *,
        prefixes: tuple[str, ...],
    ) -> tuple[bytes, dict[str, str]]:
        nonlocal calls
        calls += 1
        assert prefixes == ("X-Stream-",)
        return payload, {}

    monkeypatch.setattr(event_stream_module, "read_location_bytes", read_once)
    connector = EventStreamConnector()
    handle = await connector.connect(
        ConnectionConfig(
            url=str(tmp_path / "events.jsonl"),
            headers={"X-Stream-ChunkSize": "1"},
        )
    )
    chunks = [
        chunk async for chunk in connector.fetch_stream(handle, FetchRequest(dataset_id="events"))
    ]
    await connector.disconnect(handle)

    assert calls == 1
    assert [chunk.data for chunk in chunks] == [[{"id": "a"}], [{"id": "b"}]]
    assert [chunk.chunk_index for chunk in chunks] == [0, 1]
    assert chunks[0].is_first and not chunks[0].is_last
    assert chunks[1].is_last


def test_duplicate_members_cannot_hide_a_different_payload() -> None:
    payload = b'{"nested":{"item":"first","item":0}}\n'
    with pytest.raises(ValueError, match="duplicate_object_key"):
        EventStreamRows.from_payload(payload, _version(payload))

    payload = '{"value":"one\u2028two"}\n'.encode()
    assert EventStreamRows.from_payload(payload, _version(payload)) == [{"value": "one\u2028two"}]
