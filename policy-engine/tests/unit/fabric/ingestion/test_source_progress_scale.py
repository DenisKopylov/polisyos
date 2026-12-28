"""Semantic controls for bounded source-progress profiles and row joins."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from polisyos.core.artifacts import ArtifactWriteOptions, FileSystemCAS, load_core_json_artifact
from polisyos.core.artifacts.manifest import SchemaInfo
from polisyos.core.canon import CanonSpec, content_hash, to_canonical_bytes
from polisyos.fabric.connectors.base import ConnectionConfig
from polisyos.fabric.ingestion.source_progress import (
    FiniteSourceProgressReader,
    SourceProgressResourceProfile,
    load_source_progress_witness,
)
from polisyos.ir.connectors import DataVersion, FetchRequest, VersionStrategy
from tests._helpers.source_progress import SOURCE_TIME, finite_source_reader


def _reader(
    root: Path,
    *,
    rows: list[dict[str, object]],
    transport_path: Path | None = None,
) -> FiniteSourceProgressReader:
    return finite_source_reader(
        root,
        connector_id="owner.finite_jsonl",
        dataset_id="events",
        schema_id="owner.finite_jsonl.events",
        snapshots=[("1", rows)],
        event_fields=("event_id",),
        version_fields=("source_version",),
        transport_path=transport_path,
        version_strategy=VersionStrategy.REVISION,
    )


def test_profile_can_admit_a_source_above_the_previous_fixture_ceiling(
    tmp_path: Path,
) -> None:
    row = {
        "event_id": "large",
        "source_version": "1",
        "material": "x" * (9 * 1024 * 1024),
    }
    reader = _reader(tmp_path / "source", rows=[row])
    assert reader.fixture_path.stat().st_size > 8 * 1024 * 1024
    with pytest.raises(ValueError, match="selected resource profile"):
        reader.freeze(tenant_id="tenant-a")

    profile = SourceProgressResourceProfile(
        profile_id="finite_source_large_test",
        version="test-1",
        max_fixture_bytes=12 * 1024 * 1024,
        max_working_memory_bytes=256 * 1024 * 1024,
    )
    spill = tmp_path / "spill"
    spill.mkdir()
    large_reader = replace(reader, resource_profile=profile, spill_directory=spill)
    frame = large_reader.freeze(tenant_id="tenant-a")
    assert frame.current.rows == (row,)
    assert frame.resource_profile == profile
    assert list(spill.iterdir()) == []


def test_profile_spill_ceiling_refuses_and_cleans_temporary_join(tmp_path: Path) -> None:
    row = {"event_id": "one", "source_version": "1", "material": "x" * 40_000}
    reader = _reader(tmp_path / "source", rows=[row])
    spill = tmp_path / "spill"
    spill.mkdir()
    profile = SourceProgressResourceProfile(
        profile_id="finite_source_small_spill_test",
        version="test-1",
        max_spill_bytes=16 * 1024,
    )
    bounded_reader = replace(reader, resource_profile=profile, spill_directory=spill)

    with pytest.raises(ValueError, match="external_spill_budget_exhausted"):
        bounded_reader.freeze(tenant_id="tenant-a")
    assert list(spill.iterdir()) == []


def test_external_owner_join_reconciles_17_rows_and_materializes_full_view(tmp_path: Path) -> None:
    earlier = [
        {"event_id": f"event-{index:02d}", "source_version": str(index), "material": f"m-{index}"}
        for index in range(10)
    ]
    complete = [
        {"event_id": f"event-{index:02d}", "source_version": str(index), "material": f"m-{index}"}
        for index in range(17)
    ]
    reader = finite_source_reader(
        tmp_path / "owner",
        connector_id="owner.finite_history",
        dataset_id="events",
        schema_id="owner.finite_history.events",
        snapshots=[("1", earlier), ("2", complete)],
        event_fields=("event_id",),
        version_fields=("source_version",),
        version_strategy=VersionStrategy.REVISION,
    )
    config = ConnectionConfig(url=reader.fixture_path.as_uri())
    frame = reader.freeze(tenant_id="tenant-a").bind_transport(config)
    request = FetchRequest(
        dataset_id="events",
        incremental_since=DataVersion(
            strategy=VersionStrategy.REVISION,
            value="1",
            timestamp=SOURCE_TIME,
        ),
    )

    delta = frame.replay_fetch(config, request)
    assert delta.row_count == 7
    assert delta.data == complete[10:]
    admitted = frame.reconcile_fetch(request, delta)
    assert admitted.row_count == 17
    assert admitted.data == complete


def test_stream_owner_reconciles_content_and_only_ignores_declared_transport_fields(
    tmp_path: Path,
) -> None:
    transport = tmp_path / "events.jsonl"
    owner_row: dict[str, object] = {
        "event_id": "one",
        "source_version": "1",
        "material": 10,
    }
    reader = _reader(tmp_path / "source", rows=[owner_row], transport_path=transport)
    transport.write_text(
        '{"_message_id":"delivery-1","event_id":"one","material":10,"source_version":"1"}\n',
        encoding="utf-8",
    )
    frame = reader.freeze(tenant_id="tenant-a").bind_transport(
        ConnectionConfig(url=transport.as_uri())
    )

    with pytest.raises(TypeError):
        frame.current.rows[0]["material"] = "caller mutation"
    frame.admit_stream_rows(
        [{**owner_row, "_message_id": "delivery-2"}, {**owner_row, "_message_id": "delivery-3"}]
    )
    with pytest.raises(ValueError, match="payload differs"):
        frame.admit_stream_rows(
            [
                {**owner_row, "material": 999, "_message_id": "delivery-4"},
                {**owner_row, "_message_id": "delivery-5"},
            ]
        )
    with pytest.raises(ValueError, match="undeclared fields"):
        frame.admit_stream_rows([{**owner_row, "unknown_transport_field": "silently dropped?"}])

    transport.write_text(
        '{"_message_id":"delivery-4","event_id":"one","material":999,"source_version":"1"}\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="differs from owner content"):
        reader.freeze(tenant_id="tenant-a").bind_transport(ConnectionConfig(url=transport.as_uri()))


def test_stream_contract_does_not_allow_a_source_field_to_be_marked_transport_only(
    tmp_path: Path,
) -> None:
    reader = _reader(
        tmp_path / "source",
        rows=[{"event_id": "one", "source_version": "1", "material": "value"}],
        transport_path=tmp_path / "events.jsonl",
    )
    invalid = replace(
        reader,
        extension=reader.extension.model_copy(update={"transport_fields": ("material",)}),
    )
    with pytest.raises(ValueError, match="transport-only fields cannot be source data"):
        invalid.extension.bind(invalid.source_contract)


def test_legacy_stream_witness_preserves_identity_only_status(tmp_path: Path) -> None:
    transport = tmp_path / "events.jsonl"
    row: dict[str, object] = {
        "event_id": "one",
        "source_version": "1",
        "material": 10,
    }
    reader = _reader(tmp_path / "source", rows=[row], transport_path=transport)
    transport.write_text(
        '{"_message_id":"delivery-1","event_id":"one","material":10,"source_version":"1"}\n',
        encoding="utf-8",
    )
    store = FileSystemCAS(tmp_path / "cas")
    frame = reader.freeze(tenant_id="tenant-a").bind_transport(
        ConnectionConfig(url=transport.as_uri())
    )
    current_ref = frame.witness(store)
    legacy_payload = load_core_json_artifact(store, current_ref)
    extension_payload = legacy_payload["extension"]
    extension_payload.pop("transport_fields")
    legacy_payload["extension_content_hash"] = content_hash(
        to_canonical_bytes(extension_payload, spec=CanonSpec(forbid_floats=False))
    )
    legacy_payload.pop("resource_profile")
    legacy_payload.pop("transport_payload_status")
    legacy_ref = store.put_json(
        legacy_payload,
        ArtifactWriteOptions(
            kind="fabric.source_progress_witness",
            media_type="application/json",
            schema=SchemaInfo(name="fabric.FiniteSourceProgressWitness", version="1.0"),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )

    old = replace(load_source_progress_witness(store, legacy_ref), reader=reader)
    assert not old.transport_payload_verified
    assert old.scope_payload(legacy_ref)["transport_payload_status"] == (
        "identity_only_not_source_content"
    )
    with pytest.raises(ValueError, match="establishes identity only"):
        old.admit_stream_rows([row])
