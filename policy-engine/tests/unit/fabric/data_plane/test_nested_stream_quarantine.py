"""Exercise schema-bound stream selection through persisted chunks and quarantined rows."""

from __future__ import annotations

import json
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest

from polisyos.core.artifacts import FileSystemCAS
from polisyos.core.canon import from_canonical_bytes
from polisyos.fabric.connectors.contracts import (
    ConnectorSchemaContract,
    DataSchema,
    FieldSpec,
    SchemaType,
    SchemaVersion,
)
from polisyos.fabric.data_plane.modes import _run_legacy_stream_dataset
from polisyos.fabric.data_plane.quarantine import (
    list_quarantine_records,
    load_quarantine_payload,
    reprocess_quarantine_records,
)
from polisyos.fabric.data_plane.streaming import StreamSchemaBinding

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit


def _binding() -> StreamSchemaBinding:
    amount = FieldSpec(
        name="amount", data_type=SchemaType.DECIMAL, precision=36, scale=30, nullable=False
    )
    item = FieldSpec(
        name="item",
        data_type=SchemaType.JSON,
        nullable=False,
        object_fields=(
            FieldSpec(
                name="values",
                data_type=SchemaType.ARRAY,
                element_type=SchemaType.DECIMAL,
                element_spec=amount,
                nullable=False,
                max_length=2,
            ),
        ),
    )
    schema = DataSchema(
        schema_id="test.stream.amounts",
        version=SchemaVersion(1, 1, 0),
        fields=(
            FieldSpec(name="id", data_type=SchemaType.STRING, nullable=False),
            amount,
            FieldSpec(
                name="items",
                data_type=SchemaType.ARRAY,
                element_type=SchemaType.JSON,
                element_spec=item,
                nullable=False,
            ),
        ),
        primary_key=("id",),
        required_completeness=0.0,
    )
    return StreamSchemaBinding.from_contract(
        ConnectorSchemaContract(
            contract_id="test.stream.amounts.contract",
            connector_id="test.stream",
            dataset_id="amounts",
            schema=schema,
            created_by="synthetic-fixture",
        ),
        registry_revision=1,
    )


@pytest.mark.parametrize("batch_size", [1, 2, 8])
def test_nested_decimal_survives_chunk_reopen_and_poison_never_replays(
    tmp_path: Path, batch_size: int
) -> None:
    """Batch boundaries can change row locations but never clean membership or precision."""
    binding = _binding()
    value = Decimal("123456.123456789012345678901234567890")
    rows = [
        {"id": "first", "amount": value, "items": [{"values": [value]}]},
        {"id": "scalar", "amount": Decimal("NaN"), "items": []},
        {"id": "nested", "amount": value, "items": [{"values": [value, Decimal("NaN")]}]},
        {"id": "infinite", "amount": value, "items": [{"values": [value, Decimal("-Infinity")]}]},
        {"id": "length", "amount": value, "items": [{"values": [value, value, value]}]},
        {"id": "missing", "amount": value, "items": [{}]},
        {"id": "null", "amount": value, "items": [{"values": [None]}]},
        {"id": "last", "amount": value, "items": [{"values": [value, value]}]},
    ]
    root = tmp_path / "cas"
    result = _run_legacy_stream_dataset(
        store=FileSystemCAS(root),
        connector_id="test.stream",
        dataset_id="amounts",
        schema_binding=binding,
        chunks=[
            {
                "chunk_index": offset // batch_size,
                "row_count": len(rows[offset : offset + batch_size]),
                "is_first": offset == 0,
                "is_last": offset + batch_size >= len(rows),
                "data": list(rows[offset : offset + batch_size]),
            }
            for offset in range(0, len(rows), batch_size)
        ],
    )
    assert result.rows_emitted == 2 and result.quarantined_rows == 6
    store = FileSystemCAS(root)
    accepted = []
    for ref in result.chunk_refs:
        assert ref.manifest_profile_sha256 and store.verify(ref).ok
        chunk = from_canonical_bytes(store.get_bytes(ref))
        assert chunk["schema_binding"] == binding.snapshot()
        accepted.extend(chunk["data"])
    assert [row["id"] for row in accepted] == ["first", "last"]
    for row in accepted:
        assert row["amount"].as_tuple() == value.as_tuple()
        assert row["items"][0]["values"][0].as_tuple() == value.as_tuple()

    records = list_quarantine_records(store)
    assert len(records) == 6
    errors = {}
    for _, record in records:
        assert record.schema_version == "1.1.0"
        assert (
            record.context["schema_validation"]["schema_content_hash"]
            == binding.schema.content_hash
        )
        assert record.raw_payload_ref
        payload = load_quarantine_payload(store, record.raw_payload_ref)
        offset = record.context["chunk_index"] * batch_size + record.context["row_index"]
        assert payload["id"] == rows[offset]["id"]
        errors[payload["id"]] = record.context["field_violations"]
        if payload["id"] == "nested":
            assert payload["items"][0]["values"][1].is_nan()
            assert payload["amount"].as_tuple() == value.as_tuple()
    assert errors == {
        "scalar": {"/amount": "schema_non_finite"},
        "nested": {"/items/0/values/1": "schema_non_finite"},
        "infinite": {"/items/0/values/1": "schema_non_finite"},
        "length": {"/items/0/values": "schema_length_violation"},
        "missing": {"/items/0/values": "schema_missing_required"},
        "null": {"/items/0/values/0": "schema_null_not_allowed"},
    }
    called: list[object] = []
    replay = reprocess_quarantine_records(
        store,
        handler=lambda payload, _record: called.append(payload),
    )
    assert (replay.attempted, replay.succeeded, replay.failed) == (6, 0, 6)
    assert set(replay.failed_record_ids) == {record.record_id for _, record in records}
    assert not called and not replay.result_refs


def test_batch_owner_contract_blocks_bad_nested_values_before_cache(tmp_path: Path) -> None:
    """An optional key or majority cannot override the registered row schema."""
    from polisyos.fabric.connectors.base import ConnectionConfig
    from polisyos.fabric.connectors.cache.store import ResultSerializer
    from polisyos.fabric.connectors.contracts import ContractRegistry
    from polisyos.fabric.connectors.registry import ConnectorRegistry
    from polisyos.fabric.connectors.sources.event_stream import EventStreamConnector
    from polisyos.fabric.data_plane.orchestrator import run_orchestrated_ingestion
    from polisyos.fabric.ingestion.ingestion_providers import resolve_ingestion_dependencies

    source = tmp_path / "events.jsonl"
    root = tmp_path / "cas"
    rows = [
        {"id": "a", "values": [1, 2]},
        {"id": "b", "values": [1, True]},
        {"id": "c", "values": [1, 2, 3]},
        {"id": "d", "values": [2], "note": "yes"},
    ]
    source.write_text("".join(json.dumps(row) + "\n" for row in rows))
    config = ConnectionConfig(url=source.as_uri())
    registry = ConnectorRegistry()
    registry.register(EventStreamConnector, config=config)
    contracts = ContractRegistry()
    schema = DataSchema(
        schema_id="test.stream.rows",
        version=SchemaVersion(1, 2, 0),
        fields=(
            FieldSpec(name="id", data_type=SchemaType.STRING, nullable=False),
            FieldSpec(
                name="values",
                data_type=SchemaType.ARRAY,
                element_type=SchemaType.INT64,
                nullable=False,
                max_length=2,
            ),
            FieldSpec(name="note", data_type=SchemaType.STRING, presence="optional"),
        ),
        primary_key=("id",),
        required_completeness=0.0,
    )
    contracts.register(
        ConnectorSchemaContract(
            contract_id="test.stream.rows.contract",
            connector_id=EventStreamConnector.connector_id,
            dataset_id="rows",
            schema=schema,
            created_by="synthetic-fixture",
        )
    )
    registry.configure_contracts(contracts, validation_mode="warn")
    saved: list[Any] = []

    def observe(*values: Any) -> None:
        saved.append(values)

    result = run_orchestrated_ingestion(
        connector_manifest={
            "datasets": [{"connector_id": EventStreamConnector.connector_id, "dataset_id": "rows"}]
        },
        source="synthetic",
        license_name="synthetic",
        cas_root=root,
        connection_config=config,
        ingestion_dependencies=resolve_ingestion_dependencies(registry=registry),
        persisted_result_sink=observe,
    )
    assert result.status == "completed"
    [(_, _, _, original, clean, ref, _)] = saved
    assert original.data == rows
    assert clean.data == [rows[0], rows[3]]
    store = FileSystemCAS(root)
    assert store.verify(ref).ok
    assert ResultSerializer.deserialize(store.get_bytes(ref)).data == clean.data
    records = list_quarantine_records(store)
    assert len(records) == 2
    assert all(record.schema_version == "1.2.0" for _, record in records)
    failures = {
        record.context["row_index"]: record.context["field_violations"] for _, record in records
    }
    assert failures == {
        1: {"/values/1": "schema_element_type_mismatch"},
        2: {"/values": "schema_length_violation"},
    }
    called: list[object] = []
    replay = reprocess_quarantine_records(
        store, handler=lambda payload, _record: called.append(payload)
    )
    assert replay.failed == 2 and not called
