from __future__ import annotations

import json
from typing import Any

import pytest

from polisyos.core.artifacts import ArtifactID
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.observability import get_metrics
from polisyos.fabric.data_plane.cli import main as quarantine_cli_main
from polisyos.fabric.data_plane.quarantine import (
    QuarantineRecord,
    build_quarantine_report,
    list_quarantine_records,
    load_quarantine_record,
    persist_quarantine_record,
    reprocess_quarantine_records,
)


def test_replay_rejected_rows_retain_context_and_exact_session_edges(tmp_path):
    from datetime import UTC, datetime

    from polisyos.core.artifacts import ArtifactRef, PutOptions, SchemaInfo
    from polisyos.core.canon import CanonSpec
    from polisyos.core.contracts.fabric import IngestionExecutionContext
    from polisyos.fabric.data_plane.replay_store import RecordSession, ReplayStore
    from polisyos.fabric.ingestion.ingestion import _sanitize_fetch_result
    from polisyos.ir.connectors import DataVersion, FetchResult, VersionStrategy

    store = FileSystemCAS(tmp_path / "cas")
    selected_session = ReplayStore(store).save_record_session(RecordSession(session_id="rejected"))
    context = IngestionExecutionContext(
        mode="replay",
        capture_session_id="rejected",
        selected_record_session_ref=selected_session,
    )
    old_raw = store.put_json(
        "poison",
        PutOptions(
            kind="fabric.quarantine_payload",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.fabric.QuarantinePayload", version="1.0"),
        ),
        canon_spec=CanonSpec(forbid_floats=False, forbid_nan_inf=False),
        return_selected_profile=True,
    )
    sanitized, _warnings, rejected_count = _sanitize_fetch_result(
        FetchResult(
            data=[{"value": 1}, "poison"],
            row_count=2,
            schema_id="test.rejected_replay",
            schema_version="1.0",
            version=DataVersion(
                strategy=VersionStrategy.CONTENT_HASH,
                value="owned-fixture",
                timestamp=datetime.now(UTC),
            ),
            fetched_at=datetime.now(UTC),
            completeness=1.0,
        ),
        connector_id="source",
        dataset_id="rows",
        cas_store=store,
        execution_context=context,
    )
    assert sanitized.data == [{"value": 1}] and rejected_count == 1
    fresh = FileSystemCAS(store.root)
    [(record_ref, record)] = list_quarantine_records(fresh)
    assert record.context["execution_context"] == context.model_dump(mode="json")
    record_inputs = fresh.get_manifest(record_ref).inputs
    [raw_edge] = [edge for edge in record_inputs if edge.role == "raw_payload"]
    assert raw_edge.artifact_id == old_raw.artifact_id
    assert raw_edge.manifest_profile_sha256 != old_raw.manifest_profile_sha256
    selected_raw = ArtifactRef(
        artifact_id=raw_edge.artifact_id,
        kind="fabric.quarantine_payload",
        media_type="application/json",
        manifest_profile_sha256=raw_edge.manifest_profile_sha256,
    )
    for inputs in (record_inputs, fresh.get_manifest(selected_raw).inputs):
        [session_edge] = [edge for edge in inputs if edge.role == "fabric.ingestion.record_session"]
        assert session_edge.artifact_id == selected_session.artifact_id
        assert session_edge.manifest_profile_sha256 == selected_session.manifest_profile_sha256


def test_quarantine_roundtrip_report_and_reprocess(tmp_path):
    store = FileSystemCAS(tmp_path / "cas")
    first = persist_quarantine_record(
        store,
        record=QuarantineRecord.new(
            reason="transform_error",
            severity="error",
            source="connector.transform:test.conn:demo",
            schema_version="1.0.0",
            downstream_impacts=("connector_cache", "evidence_bundle"),
        ),
        raw_payload={"row": 1},
    )
    persist_quarantine_record(
        store,
        record=QuarantineRecord.new(
            reason="non_finite_metric",
            severity="warning",
            source="connector.fetch:test.conn:demo",
            schema_version="1.0.0",
            downstream_impacts=("data_snapshot",),
        ),
        raw_payload={"value": "inf"},
    )

    records = list_quarantine_records(store)
    report = build_quarantine_report(records)

    assert len(records) == 2
    assert report.total_records == 2
    assert report.by_reason["transform_error"] == 1
    assert report.by_reason["non_finite_metric"] == 1
    assert report.downstream_impacts["connector_cache"] == 1
    assert report.downstream_impacts["data_snapshot"] == 1

    result = reprocess_quarantine_records(
        store,
        artifact_ids=[str(first.artifact_id)],
        handler=lambda payload, record: {
            "row": payload["row"] + 1,
            "reason": record.reason,
        },
    )

    assert result.attempted == 1
    assert result.succeeded == 1
    assert result.failed == 0
    assert len(result.result_refs) == 1


def test_load_quarantine_record_rejects_text_proxy_before_string_or_cas_access(
    tmp_path, monkeypatch
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    record = QuarantineRecord.new(
        reason="proxy_guard",
        severity="warning",
        source="connector.fetch:test.conn:proxy",
        schema_version="1.0.0",
    )
    ref = persist_quarantine_record(
        store,
        record=record,
        raw_payload={"value": 1},
    )
    assert load_quarantine_record(store, str(ref.artifact_id)).record_id == record.record_id
    callbacks: list[str] = []
    store_calls: list[str] = []

    class TextualArtifactID(str):
        def __str__(self) -> str:
            callbacks.append("text.__str__")
            return "not-an-artifact-id"

    class ForeignArtifactProxy:
        @property
        def __class__(self) -> type[ArtifactID]:
            callbacks.append("__class__")
            return ArtifactID

        def __str__(self) -> str:
            callbacks.append("__str__")
            return str(ref.artifact_id)

    def deny_cas_read(*_args: object, **_kwargs: object) -> object:
        store_calls.append("load")
        raise AssertionError("foreign artifact proxy reached CAS")

    assert load_quarantine_record(store, TextualArtifactID(str(ref.artifact_id))).record_id == (
        record.record_id
    )
    assert callbacks == []
    monkeypatch.setattr("polisyos.core.artifacts.load_core_json_artifact", deny_cas_read)
    with pytest.raises(TypeError, match="must be a Core ArtifactID or string"):
        load_quarantine_record(store, ForeignArtifactProxy())  # type: ignore[arg-type]

    assert callbacks == []
    assert store_calls == []


def test_quarantine_cli_report_and_reprocess(tmp_path, monkeypatch, capsys):
    store = FileSystemCAS(tmp_path / "cas")
    persist_quarantine_record(
        store,
        record=QuarantineRecord.new(
            reason="poison_stream_message",
            severity="error",
            source="connector.stream:test.conn:demo",
            schema_version="1.0.0",
            downstream_impacts=("streaming_windowed", "data_snapshot"),
        ),
        raw_payload={"message": "bad"},
    )

    handler_module = tmp_path / "dlq_handler.py"
    handler_module.write_text(
        "def replay(payload, record):\n"
        "    return {'record_id': record.record_id, 'message': payload['message']}\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))

    exit_code = quarantine_cli_main(["--cas-root", str(store.root), "report"])
    report_payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert report_payload["total_records"] == 1
    assert report_payload["by_reason"]["poison_stream_message"] == 1

    exit_code = quarantine_cli_main(
        [
            "--cas-root",
            str(store.root),
            "reprocess",
            "--handler",
            "dlq_handler:replay",
        ]
    )
    replay_payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert replay_payload["attempted"] == 1
    assert replay_payload["succeeded"] == 1


def test_quarantine_cli_uses_artifact_store_factory(tmp_path, monkeypatch, capsys):
    backing_store = FileSystemCAS(tmp_path / "cas")
    persist_quarantine_record(
        backing_store,
        record=QuarantineRecord.new(
            reason="factory_path",
            severity="warning",
            source="connector.fetch:test.conn:factory",
            schema_version="1.0.0",
        ),
        raw_payload={"value": 1},
    )

    seen: dict[str, Any] = {}

    def _fake_build_artifact_store(config):
        seen["config"] = config
        return backing_store

    monkeypatch.setattr(
        "polisyos.fabric.data_plane.cli.build_artifact_store",
        _fake_build_artifact_store,
    )

    exit_code = quarantine_cli_main(["--cas-root", str(backing_store.root), "report"])
    report_payload = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert report_payload["total_records"] == 1
    assert seen["config"].backend == "filesystem"
    assert seen["config"].root == str(backing_store.root)


def test_persist_quarantine_record_uses_injected_metrics(tmp_path, monkeypatch):
    store = FileSystemCAS(tmp_path / "cas")
    metrics = get_metrics()
    monkeypatch.setattr(
        "polisyos.fabric.data_plane.quarantine.get_metrics",
        lambda: (_ for _ in ()).throw(AssertionError("global metrics fallback should not be used")),
    )

    ref = persist_quarantine_record(
        store,
        record=QuarantineRecord.new(
            reason="typed_guard",
            severity="warning",
            source="connector.fetch:test.conn:typed",
            schema_version="1.0.0",
        ),
        raw_payload={"value": "nan"},
        metrics=metrics,
    )

    assert str(ref.artifact_id)
    records = list_quarantine_records(store)
    assert len(records) == 1
