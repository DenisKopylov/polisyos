"""Tests for streaming_windowed execution mode."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.fabric.data_plane.orchestrator import IngestionResult


def _stream_row(event_id: str, value: int | str) -> dict[str, str | int]:
    """Build one source-owned JSONL event with stable identity and payload."""
    return {"event_id": event_id, "source_version": "v1", "x": value}


def _run_registered_stream_fixture(
    tmp_path: Path,
    *,
    rows: list[dict[str, str | int]],
    dataset_ids: tuple[str, ...] = ("ds1",),
    chunk_size: int,
    window_size: int,
    produce_snapshot: bool = True,
) -> tuple[IngestionResult, Path]:
    """Run the public mode over the stock connector and its actual source file."""
    from polisyos.fabric.connectors.base import ConnectionConfig
    from polisyos.fabric.connectors.contracts import (
        ConnectorSchemaContract,
        ContractRegistry,
        DataSchema,
        FieldSpec,
        SchemaType,
        SchemaVersion,
    )
    from polisyos.fabric.connectors.registry import ConnectorRegistry
    from polisyos.fabric.connectors.sources.event_stream import EventStreamConnector
    from polisyos.fabric.data_plane.modes import run_streaming_windowed
    from polisyos.fabric.ingestion import resolve_ingestion_dependencies
    from tests._helpers.source_progress import finite_source_reader

    connector_id = "stream.jsonl"
    stream_path = tmp_path / "stream.jsonl"
    stream_path.write_text(
        "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows),
        encoding="utf-8",
    )
    config = ConnectionConfig(
        url=stream_path.as_uri(),
        headers={"X-Stream-ChunkSize": str(chunk_size)},
    )
    registry = ConnectorRegistry()
    registry.register(EventStreamConnector, config=config)

    contracts = ContractRegistry()
    readers = []
    for dataset_id in dataset_ids:
        schema_id = f"test.streaming_windowed.{dataset_id}"
        schema = DataSchema(
            schema_id=schema_id,
            version=SchemaVersion(1, 0, 0),
            fields=(
                FieldSpec(name="event_id", data_type=SchemaType.STRING, nullable=False),
                FieldSpec(name="source_version", data_type=SchemaType.STRING, nullable=False),
                FieldSpec(name="x", data_type=SchemaType.INT64, nullable=False),
            ),
            primary_key=("event_id", "source_version"),
            required_completeness=0.0,
        )
        contracts.register(
            ConnectorSchemaContract(
                contract_id=f"{schema_id}.contract",
                connector_id=connector_id,
                dataset_id=dataset_id,
                schema=schema,
                created_by="test_streaming_windowed",
            )
        )
        readers.append(
            finite_source_reader(
                tmp_path / "source-owner",
                connector_id=connector_id,
                dataset_id=dataset_id,
                schema_id=f"{schema_id}.owner",
                snapshots=[("source-v1", rows)],
                event_fields=("event_id",),
                version_fields=("source_version",),
                transport_path=stream_path,
                partition_key="default",
            )
        )
    registry.configure_contracts(contracts)
    dependencies = resolve_ingestion_dependencies(
        registry=registry,
        source_progress_readers=tuple(readers),
    )
    manifest = {
        "datasets": [
            {"connector_id": connector_id, "dataset_id": dataset_id}
            for dataset_id in dataset_ids
        ],
        "streaming": {
            "partition_key": "default",
            "batch_size": max(1, chunk_size),
            "window": {"strategy": "count", "size": window_size},
        },
    }
    cas_root = tmp_path / ".polisyos"
    result = run_streaming_windowed(
        connector_manifest=manifest,
        source="test",
        license_name="fixture-only",
        cas_root=cas_root,
        produce_snapshot=produce_snapshot,
        ingestion_dependencies=dependencies,
    )
    return result, cas_root


def _artifact_payloads(cas_root: Path, *, kind: str) -> list[dict[str, Any]]:
    """Read persisted artifacts of one kind from this fixture's CAS."""
    from polisyos.core.canon import from_canonical_bytes

    store = FileSystemCAS(cas_root)
    payloads = []
    for artifact_id in store.iter_artifact_ids():
        if store.get_manifest(artifact_id).kind == kind:
            payload = from_canonical_bytes(store.get_bytes(artifact_id))
            assert isinstance(payload, dict)
            payloads.append(payload)
    return payloads


class TestRunStreamingWindowed:
    """Tests for run_streaming_windowed() mode function."""

    def test_single_chunk_produces_snapshot(self, tmp_path: Path):
        """A single chunk with data should produce evidence + snapshot."""
        rows = [_stream_row("evt-1", 1), _stream_row("evt-2", 2)]
        result, cas_root = _run_registered_stream_fixture(
            tmp_path,
            rows=rows,
            chunk_size=2,
            window_size=2,
        )

        assert isinstance(result, IngestionResult)
        assert result.datasets_fetched == 1
        assert result.mode_effective == "streaming_windowed"
        assert result.evidence_bundle_ref is not None
        assert result.data_snapshot_ref is not None
        from polisyos.fabric.data_plane.cursor_store import CursorStore

        checkpoint = CursorStore(FileSystemCAS(cas_root)).find_latest_stream_checkpoint(
            "stream.jsonl", "ds1"
        )
        assert checkpoint is not None
        assert checkpoint.metadata["processing"]["guarantee"] == "replay_only"
        assert checkpoint.metadata["source_progress_witness_ref"] is not None
        chunks = _artifact_payloads(cas_root, kind="fabric.stream_chunk")
        assert len(chunks) == 1
        assert chunks[0]["data"] == rows
        assert chunks[0]["source_progress"]["predicate_class"] == "recomputed"
        assert chunks[0]["source_progress"]["transport"]["kind"] == "jsonl_file"

    def test_multi_chunk_aggregation(self, tmp_path: Path):
        """Multiple chunks should be aggregated into a single snapshot."""
        rows = [_stream_row("evt-1", 1), _stream_row("evt-2", 2)]
        result, cas_root = _run_registered_stream_fixture(
            tmp_path,
            rows=rows,
            chunk_size=1,
            window_size=2,
        )

        assert result.datasets_fetched == 1
        assert result.evidence_bundle_ref is not None
        chunks = sorted(
            _artifact_payloads(cas_root, kind="fabric.stream_chunk"),
            key=lambda payload: payload["chunk_index"],
        )
        assert [chunk["data"] for chunk in chunks] == [[rows[0]], [rows[1]]]
        windows = _artifact_payloads(cas_root, kind="fabric.stream_window")
        assert len(windows) == 1
        assert windows[0]["data"] == rows

    def test_empty_authorized_source_returns_warning_without_data_outputs(self, tmp_path: Path):
        """An owner-bound empty JSONL source yields no batch or data snapshot."""
        result, cas_root = _run_registered_stream_fixture(
            tmp_path,
            rows=[],
            chunk_size=1,
            window_size=1,
        )

        assert result.datasets_fetched == 1
        assert result.mode_effective == "streaming_windowed"
        assert "No data chunks received" in result.warnings
        assert result.evidence_bundle_ref is None
        assert result.data_snapshot_ref is None
        assert _artifact_payloads(cas_root, kind="fabric.stream_chunk") == []
        assert _artifact_payloads(cas_root, kind="fabric.stream_window") == []

    def test_unregistered_connector_is_refused_before_work(self, tmp_path: Path):
        """Unregistered streams fail closed before producing any CAS artifacts."""
        import pytest

        from polisyos.fabric.data_plane.modes import run_streaming_windowed
        from polisyos.fabric.data_plane.streaming import StreamDedupeUnsupported

        cas_root = tmp_path / ".polisyos"
        manifest = {"datasets": [{"connector_id": "test.conn", "dataset_id": "ds1"}]}
        with pytest.raises(
            StreamDedupeUnsupported,
            match="legacy streaming has no source-owned event/version admission bridge",
        ):
            run_streaming_windowed(
                connector_manifest=manifest,
                source="test",
                license_name="open",
                cas_root=cas_root,
            )
        assert FileSystemCAS(cas_root).iter_artifact_ids() == []

    def test_produce_snapshot_false(self, tmp_path: Path):
        """When produce_snapshot=False, only chunks are persisted, no snapshot."""
        rows = [_stream_row("evt-1", 1)]
        result, cas_root = _run_registered_stream_fixture(
            tmp_path,
            rows=rows,
            chunk_size=1,
            window_size=1,
            produce_snapshot=False,
        )

        assert result.datasets_fetched == 1
        assert result.evidence_bundle_ref is not None
        assert result.data_snapshot_ref is None
        assert result.cursor_ref is not None
        chunks = _artifact_payloads(cas_root, kind="fabric.stream_chunk")
        assert len(chunks) == 1
        assert chunks[0]["data"] == rows

    def test_multi_dataset_streaming(self, tmp_path: Path):
        """Multiple datasets should all be streamed and counted."""
        rows = [_stream_row("evt-1", 1)]
        result, cas_root = _run_registered_stream_fixture(
            tmp_path,
            rows=rows,
            dataset_ids=("d1", "d2"),
            chunk_size=1,
            window_size=1,
        )

        assert result.datasets_fetched == 2
        assert result.evidence_bundle_ref is not None
        chunks = _artifact_payloads(cas_root, kind="fabric.stream_chunk")
        assert len(chunks) == 2
        assert {chunk["dataset_id"] for chunk in chunks} == {"d1", "d2"}

    def test_chunk_artifacts_persisted_to_cas(self, tmp_path: Path):
        """Each chunk should be persisted as a fabric.stream_chunk artifact."""
        rows = [_stream_row("evt-1", 1), _stream_row("evt-2", 2)]
        result, cas_root = _run_registered_stream_fixture(
            tmp_path,
            rows=rows,
            chunk_size=2,
            window_size=2,
        )

        store = FileSystemCAS(cas_root)
        assert result.evidence_bundle_ref is not None
        chunks = _artifact_payloads(cas_root, kind="fabric.stream_chunk")
        assert len(chunks) == 1
        chunk_ref = next(
            artifact_id
            for artifact_id in store.iter_artifact_ids()
            if store.get_manifest(artifact_id).kind == "fabric.stream_chunk"
        )
        assert store.get_bytes(chunk_ref)
        assert chunks[0]["data"] == rows
        assert chunks[0]["processing"]["guarantee"] == "replay_only"

    def test_poison_stream_messages_are_quarantined_without_losing_batch(self, tmp_path: Path):
        from polisyos.fabric.data_plane.quarantine import list_quarantine_records

        rows = [
            _stream_row("evt-1", 1),
            _stream_row("evt-poison", "not-an-integer"),
            _stream_row("evt-2", 2),
        ]
        result, cas_root = _run_registered_stream_fixture(
            tmp_path,
            rows=rows,
            chunk_size=3,
            window_size=2,
        )

        assert result.datasets_fetched == 1
        assert any("quarantined stream row" in warning for warning in result.warnings)
        records = list_quarantine_records(FileSystemCAS(cas_root))
        assert len(records) == 1
        assert records[0][1].reason == "poison_stream_message"
        assert records[0][1].context["schema_binding"]["schema_id"] == (
            "test.streaming_windowed.ds1"
        )
        assert records[0][1].context["field_violations"] == {"x": "schema_type_mismatch"}
        chunks = _artifact_payloads(cas_root, kind="fabric.stream_chunk")
        assert len(chunks) == 1
        assert chunks[0]["data"] == [rows[0], rows[2]]
        windows = _artifact_payloads(cas_root, kind="fabric.stream_window")
        assert len(windows) == 1
        assert windows[0]["data"] == [rows[0], rows[2]]


class TestExtractDatasets:
    """Tests for the _extract_datasets helper."""

    def test_dict_manifest(self):
        from polisyos.fabric.data_plane.modes import _extract_datasets

        manifest = {
            "datasets": [
                {"connector_id": "a", "dataset_id": "d1"},
                {"connector_id": "b", "dataset_id": "d2"},
            ]
        }
        result = _extract_datasets(manifest)
        assert result == [("a", "d1"), ("b", "d2")]

    def test_empty_manifest(self):
        from polisyos.fabric.data_plane.modes import _extract_datasets

        result = _extract_datasets({"datasets": []})
        assert result == []

    def test_object_manifest(self):
        from polisyos.fabric.data_plane.modes import _extract_datasets

        mock_ds = MagicMock()
        mock_ds.connector_id = "x.y"
        mock_ds.dataset_id = "z"
        mock_manifest = MagicMock()
        mock_manifest.datasets = [mock_ds]

        result = _extract_datasets(mock_manifest)
        assert result == [("x.y", "z")]
