from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

import pytest

from polisyos.core.artifacts import ArtifactID
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.observability import get_metrics
from polisyos.fabric.connectors.contracts import DataSchema, FieldSpec, SchemaType, SchemaVersion
from polisyos.fabric.data_plane.cli import main as quarantine_cli_main
from polisyos.fabric.data_plane.quarantine import (
    QuarantineRecord,
    build_quarantine_report,
    list_quarantine_records,
    load_quarantine_payload,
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
    selected_session = ReplayStore(store).save_record_session(
        RecordSession(session_id="rejected", recorded_at="2026-10-01T00:00:00+00:00")
    )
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


def _decimal_array_schema(*, precision: int = 36, scale: int = 30) -> DataSchema:
    return DataSchema(
        schema_id="test.quarantine.decimal_rows",
        version=SchemaVersion(1, 0, 0),
        fields=(
            FieldSpec(
                name="values",
                data_type=SchemaType.ARRAY,
                element_type=SchemaType.DECIMAL,
                element_spec=FieldSpec(
                    name="value",
                    data_type=SchemaType.DECIMAL,
                    precision=precision,
                    scale=scale,
                ),
                max_length=2,
                nullable=False,
            ),
        ),
        required_completeness=0.0,
    )


def test_quarantine_replay_uses_exact_schema_and_fails_closed_before_handler(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    schema = _decimal_array_schema()
    alternate_schema = _decimal_array_schema(scale=29)
    calls: list[tuple[object, str]] = []

    def handler(payload: object, record: QuarantineRecord) -> object:
        calls.append((payload, record.record_id))
        return {"accepted": True}

    invalid_ref = persist_quarantine_record(
        store,
        record=QuarantineRecord.new(
            reason="non_finite_metric",
            severity="error",
            source="connector.stream:test:decimal_rows",
            schema_version=str(schema.version),
            trace_id="stream:chunk:2:row:7",
            context={"row_index": 7, "field_violations": {"/values/0": "schema_non_finite"}},
        ),
        raw_payload={"values": [Decimal("NaN")]},
        validation_schema=schema,
    )
    assert invalid_ref.manifest_profile_sha256 is not None
    invalid_record = load_quarantine_record(store, invalid_ref)
    invalid_manifest = store.get_manifest(invalid_ref)
    [invalid_schema_edge] = [
        edge for edge in invalid_manifest.inputs if edge.role == "validation_schema"
    ]
    [invalid_raw_edge] = [edge for edge in invalid_manifest.inputs if edge.role == "raw_payload"]
    assert invalid_schema_edge.manifest_profile_sha256 is not None
    assert invalid_raw_edge.manifest_profile_sha256 is not None
    assert invalid_record.schema_version == str(schema.version)
    assert invalid_record.context["schema_validation"]["schema_content_hash"] == schema.content_hash
    persisted_original = load_quarantine_payload(
        store,
        invalid_record.raw_payload_ref,
        manifest_profile_sha256=invalid_raw_edge.manifest_profile_sha256,
    )
    assert isinstance(persisted_original, dict)
    assert isinstance(persisted_original["values"], list)
    invalid_decimal = persisted_original["values"][0]
    assert isinstance(invalid_decimal, Decimal)
    assert invalid_decimal.is_nan()

    alternate_ref = persist_quarantine_record(
        store,
        record=QuarantineRecord.new(
            reason="schema_snapshot",
            severity="warning",
            source="connector.stream:test:decimal_rows",
            schema_version=str(alternate_schema.version),
        ),
        raw_payload={"values": [Decimal("1.25")]},
        validation_schema=alternate_schema,
    )
    alternate_manifest = store.get_manifest(alternate_ref)
    [alternate_schema_edge] = [
        edge for edge in alternate_manifest.inputs if edge.role == "validation_schema"
    ]
    missing_context_ref = persist_quarantine_record(
        store,
        record=QuarantineRecord.new(
            reason="missing_schema_context",
            severity="error",
            source="connector.stream:test:decimal_rows",
            schema_version=str(schema.version),
            raw_payload_ref=invalid_record.raw_payload_ref,
        ),
        selected_inputs=[invalid_schema_edge],
    )
    ambiguous_schema_ref = persist_quarantine_record(
        store,
        record=QuarantineRecord.new(
            reason="ambiguous_schema_context",
            severity="error",
            source="connector.stream:test:decimal_rows",
            schema_version=str(schema.version),
            raw_payload_ref=invalid_record.raw_payload_ref,
            context={"schema_validation": invalid_record.context["schema_validation"]},
        ),
        selected_inputs=[invalid_schema_edge, alternate_schema_edge],
    )
    non_object_ref = persist_quarantine_record(
        store,
        record=QuarantineRecord.new(
            reason="wrong_row_shape",
            severity="error",
            source="connector.stream:test:decimal_rows",
            schema_version=str(schema.version),
        ),
        raw_payload=[Decimal("1.25")],
        validation_schema=schema,
    )
    null_row_ref = persist_quarantine_record(
        store,
        record=QuarantineRecord.new(
            reason="wrong_row_shape",
            severity="error",
            source="connector.stream:test:decimal_rows",
            schema_version=str(schema.version),
        ),
        raw_payload=None,
        validation_schema=schema,
    )
    null_row_record = load_quarantine_record(store, null_row_ref)
    assert null_row_record.raw_payload_ref is not None
    [null_raw_edge] = [
        edge for edge in store.get_manifest(null_row_ref).inputs if edge.role == "raw_payload"
    ]
    assert null_raw_edge.manifest_profile_sha256 is not None
    assert (
        load_quarantine_payload(
            store,
            null_row_record.raw_payload_ref,
            manifest_profile_sha256=null_raw_edge.manifest_profile_sha256,
        )
        is None
    )
    unbound_non_finite_ref = persist_quarantine_record(
        store,
        record=QuarantineRecord.new(
            reason="non_finite_metric",
            severity="error",
            source="connector.stream:test:decimal_rows",
        ),
        raw_payload={"nested": [{"value": Decimal("Infinity")}]},
    )
    valid_ref = persist_quarantine_record(
        store,
        record=QuarantineRecord.new(
            reason="recoverable_row",
            severity="warning",
            source="connector.stream:test:decimal_rows",
            schema_version=str(schema.version),
        ),
        raw_payload={"values": [Decimal("1.25")]},
        validation_schema=schema,
    )
    valid_record = load_quarantine_record(store, valid_ref)

    fresh = FileSystemCAS(store.root)
    result = reprocess_quarantine_records(
        fresh,
        artifact_ids=[
            str(invalid_ref.artifact_id),
            str(missing_context_ref.artifact_id),
            str(ambiguous_schema_ref.artifact_id),
            str(non_object_ref.artifact_id),
            str(null_row_ref.artifact_id),
            str(unbound_non_finite_ref.artifact_id),
            str(valid_ref.artifact_id),
        ],
        handler=handler,
    )

    assert result.attempted == 7
    assert result.succeeded == 1
    assert result.failed == 6
    assert set(result.failed_record_ids) == {
        invalid_record.record_id,
        load_quarantine_record(fresh, missing_context_ref.artifact_id).record_id,
        load_quarantine_record(fresh, ambiguous_schema_ref.artifact_id).record_id,
        load_quarantine_record(fresh, non_object_ref.artifact_id).record_id,
        load_quarantine_record(fresh, null_row_ref).record_id,
        load_quarantine_record(fresh, unbound_non_finite_ref.artifact_id).record_id,
    }
    assert calls == [({"values": [Decimal("1.25")]}, valid_record.record_id)]


def test_legacy_and_mismatched_stream_bindings_cannot_replay_finite_rows(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    schema = _decimal_array_schema()
    old = _decimal_array_schema(scale=29)
    assert old.version == schema.version
    calls = []
    for declared, snapshot, value in (
        (old, None, "not-a-decimal"),
        (old, schema, Decimal("0.123456789012345678901234567891")),
        (schema, schema, Decimal("0.123456789012345678901234567891")),
    ):
        record = QuarantineRecord.new(
            reason="schema_violation",
            severity="error",
            source="connector.stream:test:decimal_rows",
            schema_version=str(declared.version),
            context={
                "row_index": 7,
                "schema_binding": {
                    "status": "bound",
                    "contract_id": "test:decimal_rows",
                    "contract_version": str(declared.version),
                    "contract_content_hash": "8" * 64,
                    "schema_id": declared.schema_id,
                    "schema_version": str(declared.version),
                    "schema_content_hash": declared.content_hash,
                    "registry_revision": 1,
                },
            },
        )
        ref = persist_quarantine_record(
            store, record=record, raw_payload={"values": [value]}, validation_schema=snapshot
        )
        result = reprocess_quarantine_records(
            store,
            artifact_ids=[str(ref.artifact_id)],
            handler=lambda payload, _: calls.append(payload) or {"accepted": True},
        )
        if declared is schema:
            assert (result.attempted, result.failed, result.succeeded) == (1, 0, 1)
            assert calls == [{"values": [value]}]
        else:
            assert result.failed_record_ids == (record.record_id,)
            assert not calls
