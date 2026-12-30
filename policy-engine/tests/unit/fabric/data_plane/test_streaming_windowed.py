"""Tests for streaming_windowed execution mode."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from opentelemetry import metrics as otel_metrics
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.observability import _metrics_registry_base as registry_base
from polisyos.core.observability._metrics_registry_base import MetricsRegistryBase
from polisyos.core.observability.config import MetricsExporterType, OTelConfig, ResourceConfig
from polisyos.core.observability.metrics_parts import MetricsRegistry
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
    window: dict[str, Any] | None = None,
    produce_snapshot: bool = True,
    metrics: MetricsRegistry | None = None,
    max_input_rows: int | None = None,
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
                *(
                    (FieldSpec(name="event_time", data_type=SchemaType.STRING, nullable=False),)
                    if any("event_time" in row for row in rows)
                    else ()
                ),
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
        metrics=metrics,
    )
    manifest = {
        "datasets": [
            {"connector_id": connector_id, "dataset_id": dataset_id} for dataset_id in dataset_ids
        ],
        "streaming": {
            "partition_key": "default",
            "batch_size": max(1, chunk_size),
            "window": window or {"strategy": "count", "size": window_size},
            **({"max_input_rows": max_input_rows} if max_input_rows is not None else {}),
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


def _make_metrics_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[MetricsRegistry, InMemoryMetricReader, MeterProvider]:
    """Build the real metrics sink over a bounded in-memory reader."""
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    config = OTelConfig(enabled=True, metrics_exporter=MetricsExporterType.NONE)
    monkeypatch.setattr(registry_base, "get_default_config", lambda: config)
    monkeypatch.setattr(
        registry_base,
        "get_resource_config",
        lambda _: ResourceConfig(service_name="polisyos-test", service_version="test"),
    )
    monkeypatch.setattr(otel_metrics, "get_meter", provider.get_meter)
    monkeypatch.setattr(otel_metrics, "set_meter_provider", lambda _: None)
    monkeypatch.setattr(MetricsRegistryBase, "_instance", None)
    monkeypatch.setattr(MetricsRegistry, "_instance", None)
    monkeypatch.setattr(MetricsRegistryBase, "_initialized", False)
    return MetricsRegistry(), reader, provider


def _metric_points(
    reader: InMemoryMetricReader,
    metric_name: str,
) -> list[tuple[dict[str, Any], Any]]:
    data = reader.get_metrics_data()
    if data is None:
        return []
    return [
        (dict(point.attributes), point)
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
        if metric.name == metric_name
        for point in metric.data.data_points
    ]


def _raise_metrics_failure(**_values: object) -> None:
    """Represent an unavailable telemetry sink without changing stream input."""
    raise RuntimeError("fixture metrics recorder unavailable")


class _FailingLogHandler(logging.Handler):
    """Represent a broken diagnostic sink after telemetry itself fails."""

    def emit(self, record: logging.LogRecord) -> None:
        del record
        raise OSError("fixture logging handler failure")


def _install_failing_observability_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make a warning handler fail without mutating process logging after the test."""
    from polisyos.core.observability import _observability_logger

    monkeypatch.setattr(_observability_logger, "handlers", [_FailingLogHandler()])
    monkeypatch.setattr(_observability_logger, "propagate", False)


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
        snapshots = _artifact_payloads(cas_root, kind="fabric.data_snapshot")
        assert len(snapshots) == 1
        from polisyos.core.contracts.fabric import DataSnapshot

        snapshot = DataSnapshot.model_validate(snapshots[0])
        assert snapshot.stats["pending_event_time_rows"] == 0
        assert "event_time_statuses" not in snapshot.stats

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

    def test_event_time_statuses_remain_per_source_in_manifest(
        self,
        tmp_path: Path,
    ) -> None:
        """Fresh artifact reads keep typed source detail out of scalar snapshot stats."""
        from polisyos.core.contracts.fabric import DataSnapshot
        from polisyos.fabric.ingestion.source_collection import source_namespace

        dataset_ids = ("events_a", "events_b")
        rows = [
            {**_stream_row("evt-early", 1), "event_time": "2026-01-01T00:00:05Z"},
            {**_stream_row("evt-late", 2), "event_time": "2026-01-01T00:05:10Z"},
        ]
        result, cas_root = _run_registered_stream_fixture(
            tmp_path,
            rows=rows,
            dataset_ids=dataset_ids,
            chunk_size=1,
            window_size=1,
            window={"strategy": "tumbling", "size": 10, "timestamp_field": "event_time"},
        )
        _run_registered_stream_fixture(
            tmp_path,
            rows=rows,
            dataset_ids=("events_complete",),
            chunk_size=1,
            window_size=1,
            window={"strategy": "count", "size": 1},
        )

        assert result.data_snapshot_ref is not None
        snapshots = _artifact_payloads(cas_root, kind="fabric.data_snapshot")
        manifests = _artifact_payloads(cas_root, kind="fabric.streaming_run_manifest")
        assert len(snapshots) == len(manifests) == 2
        assert sorted(
            DataSnapshot.model_validate(snapshot).stats["pending_event_time_rows"]
            for snapshot in snapshots
        ) == [0, 2]
        expected_status = {
            "completeness": (
                "bounded_lateness_only; source_finality_and_revision_semantics_not_established"
            ),
            "pending_rows": 1,
        }
        pending_manifest = next(
            manifest
            for manifest in manifests
            if {item["dataset_id"] for item in manifest["datasets"]} == set(dataset_ids)
        )
        assert pending_manifest["event_time_statuses"] == {
            source_namespace("stream.jsonl", dataset_id): expected_status
            for dataset_id in dataset_ids
        }
        assert pending_manifest["pending_event_time_rows"] == 2
        assert pending_manifest["total_windows"] == 2
        complete_manifest = next(
            manifest
            for manifest in manifests
            if {item["dataset_id"] for item in manifest["datasets"]} == {"events_complete"}
        )
        assert complete_manifest["event_time_statuses"] == {
            source_namespace("stream.jsonl", "events_complete"): {
                **expected_status,
                "pending_rows": 0,
            }
        }
        assert complete_manifest["pending_event_time_rows"] == 0

        fresh_reader = """
import sys
from pathlib import Path

from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.canon import from_canonical_bytes
from polisyos.core.contracts.fabric import DataSnapshot
from polisyos.fabric.ingestion.source_collection import source_namespace

store = FileSystemCAS(Path(sys.argv[1]))
records = {}
for artifact_id in store.iter_artifact_ids():
    manifest = store.get_manifest(artifact_id)
    if manifest.kind in {"fabric.data_snapshot", "fabric.streaming_run_manifest"}:
        records.setdefault(manifest.kind, []).append(
            (artifact_id, from_canonical_bytes(store.get_bytes(artifact_id)))
        )
assert len(records["fabric.data_snapshot"]) == len(records["fabric.streaming_run_manifest"]) == 2
expected_pending_rows = {
    dataset_id: int(pending_rows)
    for dataset_id, pending_rows in (argument.split("=", 1) for argument in sys.argv[2:])
}
snapshots_by_manifest = {}
for snapshot_id, snapshot_payload in records["fabric.data_snapshot"]:
    snapshot_manifest = store.get_manifest(snapshot_id)
    snapshot_schema = snapshot_manifest.artifact_schema
    assert (snapshot_schema.name, snapshot_schema.version) == (
        "polisyos.core.DataSnapshot",
        "0.2.0",
    )
    snapshot = DataSnapshot.model_validate(snapshot_payload)
    assert "event_time_statuses" not in snapshot.stats
    data_ref = next(item.artifact_id for item in snapshot_manifest.inputs if item.role == "data_ref")
    snapshots_by_manifest[str(data_ref)] = snapshot
assert set(snapshots_by_manifest) == {
    str(manifest_id) for manifest_id, _payload in records["fabric.streaming_run_manifest"]
}
for manifest_id, manifest_payload in records["fabric.streaming_run_manifest"]:
    stream_manifest_schema = store.get_manifest(manifest_id).artifact_schema
    assert (stream_manifest_schema.name, stream_manifest_schema.version) == (
        "fabric.StreamingRunManifest",
        "1.0",
    )
    expected = {
        source_namespace("stream.jsonl", dataset_id): {
            "completeness": (
                "bounded_lateness_only; source_finality_and_revision_semantics_not_established"
            ),
            "pending_rows": expected_pending_rows[dataset_id],
        }
        for dataset_id in (item["dataset_id"] for item in manifest_payload["datasets"])
    }
    assert manifest_payload["event_time_statuses"] == expected
    snapshot = snapshots_by_manifest[str(manifest_id)]
    assert snapshot.stats["pending_event_time_rows"] == sum(
        status["pending_rows"] for status in expected.values()
    )
"""
        product_root = Path(__file__).resolve().parents[4]
        environment = os.environ.copy()
        environment["PYTHONPATH"] = os.pathsep.join(
            (str(product_root / "src"), str(product_root), environment.get("PYTHONPATH", ""))
        )
        fresh_read = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                fresh_reader,
                str(cas_root),
                "events_a=1",
                "events_b=1",
                "events_complete=0",
            ],
            cwd=product_root,
            env=environment,
            capture_output=True,
            check=False,
            text=True,
            timeout=60,
        )
        assert fresh_read.returncode == 0, f"fresh read failed: {fresh_read.stderr}"

    def test_registered_stream_records_normalized_pull_and_verified_window_metrics(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The stock JSONL owner path records actual rows and normalized bytes."""
        metrics, reader, provider = _make_metrics_registry(monkeypatch)
        rows = [_stream_row("evt-1", 1), _stream_row("evt-2", 2)]
        try:
            result, _cas_root = _run_registered_stream_fixture(
                tmp_path,
                rows=rows,
                chunk_size=2,
                window_size=2,
                metrics=metrics,
            )

            assert result.evidence_bundle_ref is not None
            pull_duration = [
                (attrs, point)
                for attrs, point in _metric_points(
                    reader,
                    "polisyos_fabric_connector_fetch_duration_seconds",
                )
                if attrs.get("operation") == "stream_processing_pull"
                and attrs.get("status") == "success"
            ]
            assert len(pull_duration) == 1
            assert pull_duration[0][0] == {
                "connector_id": "stream.jsonl",
                "status": "success",
                "operation": "stream_processing_pull",
            }
            assert pull_duration[0][1].count == 1
            assert pull_duration[0][1].sum >= 0

            row_points = [
                (attrs, point)
                for attrs, point in _metric_points(
                    reader,
                    "polisyos_fabric_connector_rows_total",
                )
                if attrs.get("operation") == "stream_processing_pull"
            ]
            assert len(row_points) == 1
            assert row_points[0][0] == pull_duration[0][0]
            assert row_points[0][1].value == len(rows)

            byte_points = [
                (attrs, point)
                for attrs, point in _metric_points(
                    reader,
                    "polisyos_fabric_connector_bytes_total",
                )
                if attrs.get("operation") == "stream_processing_pull"
            ]
            expected_normalized_bytes = sum(
                len(json.dumps(row, sort_keys=True, default=str).encode("utf-8")) for row in rows
            )
            assert len(byte_points) == 1
            assert byte_points[0][0] == pull_duration[0][0]
            assert byte_points[0][1].value == expected_normalized_bytes

            read_duration = [
                point
                for attrs, point in _metric_points(
                    reader,
                    "polisyos_fabric_query_duration_seconds",
                )
                if attrs.get("operation") == "stream_window.read"
                and attrs.get("status") == "success"
            ]
            read_rows = [
                point
                for attrs, point in _metric_points(
                    reader,
                    "polisyos_fabric_query_rows_total",
                )
                if attrs.get("operation") == "stream_window.read"
                and attrs.get("status") == "success"
            ]
            assert len(read_duration) == 1
            assert read_duration[0].count == 1
            assert len(read_rows) == 1
            assert read_rows[0].value == len(rows)
        finally:
            provider.shutdown()

    def test_failed_stream_pull_records_latency_without_invented_rows_or_bytes(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A later pull failure records measured latency and unavailable volumes."""
        from polisyos.fabric.connectors.sources.event_stream import EventStreamConnector

        metrics, reader, provider = _make_metrics_registry(monkeypatch)
        original_fetch_stream = EventStreamConnector.fetch_stream

        async def _fail_after_actual_jsonl_chunk(
            connector: Any,
            handle: Any,
            request: Any,
        ) -> AsyncIterator[Any]:
            async for chunk in original_fetch_stream(connector, handle, request):
                yield chunk
            raise OSError("fixture stream pull failed after the admitted chunk")

        monkeypatch.setattr(EventStreamConnector, "fetch_stream", _fail_after_actual_jsonl_chunk)
        try:
            with pytest.raises(OSError, match="failed after the admitted chunk"):
                _run_registered_stream_fixture(
                    tmp_path,
                    rows=[_stream_row("evt-1", 1)],
                    chunk_size=1,
                    window_size=1,
                    metrics=metrics,
                )

            duration_points = [
                (attrs, point)
                for attrs, point in _metric_points(
                    reader,
                    "polisyos_fabric_connector_fetch_duration_seconds",
                )
                if attrs.get("operation") == "stream_processing_pull"
            ]
            assert {attrs["status"] for attrs, _point in duration_points} == {
                "success",
                "error",
            }
            assert all(point.count == 1 for _attrs, point in duration_points)

            row_points = [
                (attrs, point)
                for attrs, point in _metric_points(
                    reader,
                    "polisyos_fabric_connector_rows_total",
                )
                if attrs.get("operation") == "stream_processing_pull"
            ]
            assert len(row_points) == 1
            assert row_points[0][0]["status"] == "success"
            assert row_points[0][1].value == 1

            byte_points = [
                (attrs, point)
                for attrs, point in _metric_points(
                    reader,
                    "polisyos_fabric_connector_bytes_total",
                )
                if attrs.get("operation") == "stream_processing_pull"
            ]
            assert len(byte_points) == 1
            assert byte_points[0][0]["status"] == "success"
            assert byte_points[0][1].value == len(
                json.dumps(_stream_row("evt-1", 1), sort_keys=True, default=str).encode("utf-8")
            )
        finally:
            provider.shutdown()

    def test_rejected_returned_chunk_records_latency_without_volume(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An owned chunk refused by input capacity is counted once without volume."""
        from polisyos.fabric.data_plane.streaming import StreamCapacityError

        metrics, reader, provider = _make_metrics_registry(monkeypatch)
        try:
            with pytest.raises(StreamCapacityError, match="stream capacity unsupported at input"):
                _run_registered_stream_fixture(
                    tmp_path,
                    rows=[_stream_row("evt-1", 1), _stream_row("evt-2", 2)],
                    chunk_size=2,
                    window_size=2,
                    metrics=metrics,
                    max_input_rows=1,
                )

            duration_points = _metric_points(
                reader,
                "polisyos_fabric_connector_fetch_duration_seconds",
            )
            assert len(duration_points) == 1
            assert duration_points[0][0] == {
                "connector_id": "stream.jsonl",
                "status": "capacity_rejected",
                "operation": "stream_processing_pull",
            }
            assert duration_points[0][1].count == 1
            assert duration_points[0][1].sum >= 0
            assert _metric_points(reader, "polisyos_fabric_connector_rows_total") == []
            assert _metric_points(reader, "polisyos_fabric_connector_bytes_total") == []
        finally:
            provider.shutdown()

    def test_metrics_and_logging_failures_do_not_abort_stream_or_window_read(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Telemetry and its diagnostic handler can fail without interrupting IO."""
        metrics, _reader, provider = _make_metrics_registry(monkeypatch)
        monkeypatch.setattr(metrics, "record_fabric_connector_fetch", _raise_metrics_failure)
        monkeypatch.setattr(metrics, "record_fabric_query", _raise_metrics_failure)
        _install_failing_observability_handler(monkeypatch)
        try:
            result, cas_root = _run_registered_stream_fixture(
                tmp_path,
                rows=[_stream_row("evt-1", 1)],
                chunk_size=1,
                window_size=1,
                metrics=metrics,
            )

            assert result.evidence_bundle_ref is not None
            assert result.data_snapshot_ref is not None
            assert len(_artifact_payloads(cas_root, kind="fabric.stream_chunk")) == 1
            assert len(_artifact_payloads(cas_root, kind="fabric.stream_window")) == 1
        finally:
            provider.shutdown()

    def test_metrics_and_logging_failures_preserve_original_stream_error(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A failing recorder and warning handler do not mask the source error."""
        from polisyos.fabric.connectors.sources.event_stream import EventStreamConnector

        metrics, _reader, provider = _make_metrics_registry(monkeypatch)
        monkeypatch.setattr(metrics, "record_fabric_connector_fetch", _raise_metrics_failure)
        _install_failing_observability_handler(monkeypatch)
        original_fetch_stream = EventStreamConnector.fetch_stream

        async def _fail_after_actual_jsonl_chunk(
            connector: Any,
            handle: Any,
            request: Any,
        ) -> AsyncIterator[Any]:
            async for chunk in original_fetch_stream(connector, handle, request):
                yield chunk
            raise OSError("original fixture connector failure")

        monkeypatch.setattr(EventStreamConnector, "fetch_stream", _fail_after_actual_jsonl_chunk)
        try:
            with pytest.raises(OSError, match="original fixture connector failure"):
                _run_registered_stream_fixture(
                    tmp_path,
                    rows=[_stream_row("evt-1", 1)],
                    chunk_size=1,
                    window_size=1,
                    metrics=metrics,
                )
        finally:
            provider.shutdown()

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

    def test_empty_authorized_source_returns_warning_without_data_outputs(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An owner-bound empty JSONL source yields no batch or data snapshot."""
        metrics, reader, provider = _make_metrics_registry(monkeypatch)
        try:
            result, cas_root = _run_registered_stream_fixture(
                tmp_path,
                rows=[],
                chunk_size=1,
                window_size=1,
                metrics=metrics,
            )

            assert result.datasets_fetched == 1
            assert result.mode_effective == "streaming_windowed"
            assert "No data chunks received" in result.warnings
            assert result.evidence_bundle_ref is None
            assert result.data_snapshot_ref is None
            assert _artifact_payloads(cas_root, kind="fabric.stream_chunk") == []
            assert _artifact_payloads(cas_root, kind="fabric.stream_window") == []
            pull_duration = _metric_points(
                reader,
                "polisyos_fabric_connector_fetch_duration_seconds",
            )
            assert len(pull_duration) == 1
            assert pull_duration[0][0] == {
                "connector_id": "stream.jsonl",
                "status": "eof",
                "operation": "stream_processing_pull",
            }
            assert pull_duration[0][1].count == 1
            assert pull_duration[0][1].sum >= 0
            assert _metric_points(reader, "polisyos_fabric_connector_rows_total") == []
            assert _metric_points(reader, "polisyos_fabric_connector_bytes_total") == []
        finally:
            provider.shutdown()

    def test_empty_typed_stream_chunk_records_measured_zero_volume(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A returned empty chunk is a successful zero-volume pull, unlike EOF."""
        from polisyos.fabric.connectors.sources.event_stream import EventStreamConnector
        from polisyos.fabric.connectors.types import DataChunk

        metrics, reader, provider = _make_metrics_registry(monkeypatch)

        async def _yield_empty_chunk(
            connector: Any,
            handle: Any,
            request: Any,
        ) -> AsyncIterator[Any]:
            del connector, handle, request
            yield DataChunk(data=[], chunk_index=0, row_count=0, bytes_size=0, is_first=True)

        monkeypatch.setattr(EventStreamConnector, "fetch_stream", _yield_empty_chunk)
        try:
            _result, _cas_root = _run_registered_stream_fixture(
                tmp_path,
                rows=[],
                chunk_size=1,
                window_size=1,
                metrics=metrics,
            )

            duration_points = _metric_points(
                reader,
                "polisyos_fabric_connector_fetch_duration_seconds",
            )
            assert len(duration_points) == 2
            assert {attrs["status"] for attrs, _point in duration_points} == {"success", "eof"}
            assert all(
                attrs["operation"] == "stream_processing_pull" for attrs, _point in duration_points
            )
            success = next(
                point for attrs, point in duration_points if attrs["status"] == "success"
            )
            assert success.count == 1
            assert success.sum >= 0
            row_points = _metric_points(reader, "polisyos_fabric_connector_rows_total")
            byte_points = _metric_points(reader, "polisyos_fabric_connector_bytes_total")
            assert len(row_points) == 1
            assert row_points[0][0]["status"] == "success"
            assert row_points[0][1].value == 0
            assert len(byte_points) == 1
            assert byte_points[0][0]["status"] == "success"
            assert byte_points[0][1].value == 0
        finally:
            provider.shutdown()

    def test_unregistered_connector_is_refused_before_work(self, tmp_path: Path):
        """Unregistered streams fail closed before producing any CAS artifacts."""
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
        assert records[0][1].context["field_violations"] == {"/x": "schema_type_mismatch"}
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
