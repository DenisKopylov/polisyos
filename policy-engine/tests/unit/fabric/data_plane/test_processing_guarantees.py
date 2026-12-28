from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.contracts.cursor import WindowStrategy
from polisyos.fabric.connectors.base import ConnectionConfig
from polisyos.fabric.connectors.registry import ConnectorRegistry
from polisyos.fabric.data_plane.cursor_store import CursorStore
from polisyos.fabric.data_plane.quarantine import (
    load_quarantine_payload,
    load_quarantine_record,
)
from polisyos.fabric.data_plane.streaming import (
    StreamDedupeUnsupported,
    StreamRuntimeOptions,
    process_stream_dataset,
    resolve_dedupe_key,
)
from polisyos.fabric.data_plane.watermark import WindowPolicy
from polisyos.fabric.quality.processing_guarantees import (
    AtomicityProof,
    CDCSchemaCompatibility,
    OutOfOrderPolicy,
    ProcessingGuarantee,
    ProcessingGuaranteeContract,
    classify_cdc_schema_change,
    stream_processing_contract,
)
from tests._helpers.source_progress import finite_source_reader


def _valid_rows(batch, **kwargs):
    del kwargs
    return [dict(row) for row in batch if isinstance(row, dict)], [], 0


def test_exactly_once_narrow_requires_atomic_proof() -> None:
    with pytest.raises(ValueError, match="exactly_once_narrow"):
        ProcessingGuaranteeContract(guarantee=ProcessingGuarantee.EXACTLY_ONCE_NARROW)

    contract = ProcessingGuaranteeContract(
        guarantee=ProcessingGuarantee.EXACTLY_ONCE_NARROW,
        atomicity_proof=AtomicityProof(
            input_offsets_committed_atomically=True,
            state_updates_committed_atomically=True,
            output_writes_committed_atomically=True,
            proof_refs=("docs/adr/0133-fabric-streaming-scale-semantics.md",),
        ),
    )

    assert contract.atomicity_proof is not None
    assert contract.atomicity_proof.complete


def test_cdc_schema_change_compatibility_classification() -> None:
    assert (
        classify_cdc_schema_change(("id", "value"), ("id", "value", "label"))
        == CDCSchemaCompatibility.COMPATIBLE_ADDITIVE
    )
    assert (
        classify_cdc_schema_change(("id", "value"), ("id",))
        == CDCSchemaCompatibility.INCOMPATIBLE_BREAKING
    )
    assert (
        classify_cdc_schema_change(("id", "value"), ("value", "id"))
        == CDCSchemaCompatibility.METADATA_ONLY
    )


@pytest.mark.parametrize("action", ["hash_payload", "quarantine", "reject"])
def test_missing_source_event_key_is_typed_unsupported(action: str) -> None:
    with pytest.raises(StreamDedupeUnsupported, match="missing or unsupported"):
        resolve_dedupe_key({"value": 1}, fields=("event_id",), missing_key_action=action)


@pytest.mark.asyncio
async def test_stream_processing_rejects_mixed_event_time_roles(tmp_path: Path) -> None:
    processing = stream_processing_contract().model_copy(
        update={
            "out_of_order": OutOfOrderPolicy(
                handling="watermark",
                timestamp_field="event_time",
                max_lateness_seconds=5,
            )
        }
    )
    store = FileSystemCAS(tmp_path / "cas")

    with pytest.raises(StreamDedupeUnsupported, match="must name the same source role"):
        await process_stream_dataset(
            connector_id="unused",
            dataset_id="events",
            store=store,
            cursor_store=CursorStore(store),
            sanitize_rows=_valid_rows,
            runtime_options=StreamRuntimeOptions(
                processing_contract=processing,
                window_policy=WindowPolicy(
                    WindowStrategy.TUMBLING,
                    size=10,
                    timestamp_field="observed_at",
                ),
            ),
        )


@pytest.mark.asyncio
async def test_stream_processing_quarantines_late_events_by_watermark(
    tmp_path: Path,
) -> None:
    stream_path = tmp_path / "events.jsonl"
    stream_path.write_text(
        "\n".join(
            [
                '{"event_id":"m1","source_version":"1","event_time":"2024-06-15T12:00:30+00:00","value":1}',
                '{"event_id":"m2","source_version":"1","event_time":"2024-06-15T12:00:00+00:00","value":2}',
                '{"event_id":"m3","source_version":"1","event_time":"2024-06-15T12:00:40+00:00","value":3}',
            ]
        )
        + "\n",
        encoding="utf-8",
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
    rows = [json.loads(line) for line in stream_path.read_text().splitlines()]
    reader = finite_source_reader(
        tmp_path / "source-owner",
        connector_id="stream.jsonl",
        dataset_id="events",
        schema_id="fixture.events",
        snapshots=[("source-current", rows)],
        transport_path=stream_path,
    )
    processing = stream_processing_contract(
        dedupe_key_fields=("event_id", "source_version")
    ).model_copy(
        update={
            "out_of_order": OutOfOrderPolicy(
                handling="watermark",
                max_lateness_seconds=5,
                late_event_action="quarantine",
            )
        }
    )

    store = FileSystemCAS(tmp_path / ".polisyos")
    cursor_store = CursorStore(store)
    result = await process_stream_dataset(
        connector_id="stream.jsonl",
        dataset_id="events",
        store=store,
        cursor_store=cursor_store,
        sanitize_rows=_valid_rows,
        runtime_options=StreamRuntimeOptions(
            processing_contract=processing, dedupe_key_fields=("event_id", "source_version")
        ),
        registry=registry,
        source_progress_readers=(reader,),
    )

    assert result.processing_guarantee == "replay_only"
    assert result.rows_emitted == 2
    assert result.out_of_order_rows == 1
    assert result.late_rows_quarantined == 1
    assert result.final_cursor is not None
    assert result.final_cursor.metadata["processing"]["out_of_order"]["handling"] == "watermark"
    assert len(result.late_quarantine_refs) == 1
    quarantine_ref = result.late_quarantine_refs[0]
    assert result.final_cursor.metadata["late_quarantine_refs"] == [
        quarantine_ref.model_dump(mode="json")
    ]
    record = load_quarantine_record(store, quarantine_ref)
    assert record.reason == "stream_out_of_order_late_event"
    assert record.context["source_position"]["chunk_index"] == 0
    assert record.context["source_position"]["is_first"] is True
    assert record.context["source_position"]["is_last"] is True
    assert load_quarantine_payload(store, record.raw_payload_ref) == [rows[1]]
    resumed = await process_stream_dataset(
        connector_id="stream.jsonl",
        dataset_id="events",
        store=store,
        cursor_store=cursor_store,
        sanitize_rows=_valid_rows,
        runtime_options=StreamRuntimeOptions(
            processing_contract=processing, dedupe_key_fields=("event_id", "source_version")
        ),
        registry=registry,
        source_progress_readers=(reader,),
    )
    assert resumed.final_checkpoint is not None
    assert resumed.final_cursor is not None
    assert resumed.late_quarantine_refs == [quarantine_ref]
    assert resumed.late_rows_quarantined == result.late_rows_quarantined == 1
    assert resumed.out_of_order_rows == result.out_of_order_rows == 1
    assert resumed.quarantined_rows == result.quarantined_rows == 1
    assert resumed.final_checkpoint.metadata["late_quarantine_refs"] == [
        quarantine_ref.model_dump(mode="json")
    ]
    assert resumed.final_cursor.metadata["late_quarantine_refs"] == [
        quarantine_ref.model_dump(mode="json")
    ]


@pytest.mark.asyncio
async def test_stream_window_keeps_repeat_after_dedupe_expiry_and_boundary_event(
    tmp_path: Path,
) -> None:
    base = datetime(2024, 6, 15, 12, 0, tzinfo=UTC)
    rows = [
        {
            "event_id": "a",
            "source_version": "1",
            "event_time": (base + timedelta(seconds=5)).isoformat(),
            "value": "first",
        },
        {
            "event_id": "b",
            "source_version": "1",
            "event_time": (base + timedelta(seconds=8)).isoformat(),
            "value": "b1",
        },
        {
            "event_id": "a",
            "source_version": "2",
            "event_time": (base + timedelta(seconds=7)).isoformat(),
            "value": "correction",
        },
        {
            "event_id": "b",
            "source_version": "2",
            "event_time": (base + timedelta(seconds=10)).isoformat(),
            "value": "boundary",
        },
        {
            "event_id": "a",
            "source_version": "1",
            "event_time": (base + timedelta(seconds=5)).isoformat(),
            "value": "first",
        },
    ]
    stream_path = tmp_path / "dedupe-expiry.jsonl"
    stream_path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    ConnectorRegistry.reset_instance()
    registry = ConnectorRegistry.get_instance()
    registry.set_default_config(
        "stream.jsonl",
        ConnectionConfig(url=stream_path.as_uri(), headers={"X-Stream-ChunkSize": "5"}),
    )
    reader = finite_source_reader(
        tmp_path / "source-owner",
        connector_id="stream.jsonl",
        dataset_id="dedupe-expiry",
        schema_id="fixture.events",
        snapshots=[("source-current", rows[:-1])],
        transport_path=stream_path,
    )
    contract = stream_processing_contract(
        dedupe_key_fields=("event_id", "source_version"),
        max_dedupe_keys=2,
    )
    contract = contract.model_copy(
        update={
            "out_of_order": OutOfOrderPolicy(
                handling="watermark",
                max_lateness_seconds=5,
                late_event_action="quarantine",
            ),
        }
    )
    clock_start = datetime(2024, 6, 15, 12, 0, tzinfo=UTC)
    clock_values = iter((0, 1, 86_401, 86_402, 172_802))
    store = FileSystemCAS(tmp_path / ".polisyos")

    result = await process_stream_dataset(
        connector_id="stream.jsonl",
        dataset_id="dedupe-expiry",
        store=store,
        cursor_store=CursorStore(store),
        sanitize_rows=_valid_rows,
        runtime_options=StreamRuntimeOptions(
            processing_contract=contract,
            dedupe_key_fields=("event_id", "source_version"),
            max_dedupe_keys=2,
            window_policy=WindowPolicy(
                WindowStrategy.TUMBLING,
                size=10,
                timestamp_field="event_time",
            ),
            ingestion_clock=lambda: clock_start + timedelta(seconds=next(clock_values)),
        ),
        registry=registry,
        source_progress_readers=(reader,),
    )

    assert result.rows_emitted == 5
    assert result.dedupe_dropped == 0
    assert result.out_of_order_rows == 2
    assert result.late_rows_quarantined == 0
    assert result.final_checkpoint is not None
    assert result.final_cursor is not None
    accumulator_state = result.final_checkpoint.metadata["operator_state"]["accumulator"]
    first_bucket = int(base.timestamp() // 10)
    assert [bucket["key"] for bucket in accumulator_state["time_buckets"]] == [
        first_bucket,
        first_bucket + 1,
    ]
    assert [len(bucket["rows"]) for bucket in accumulator_state["time_buckets"]] == [4, 1]
    assert result.final_cursor.metadata["pending_event_time_rows"] == 5
    assert (
        result.final_cursor.metadata["event_time_completeness"]
        == "bounded_lateness_only; source_finality_and_revision_semantics_not_established"
    )
