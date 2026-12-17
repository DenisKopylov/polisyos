"""Verify the owner checks source rows before a lossy projection."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from polisyos.core.artifacts.store import FileSystemCAS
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
from polisyos.fabric.connectors.transform.pipeline import TransformPipeline
from polisyos.fabric.data_plane.orchestrator import run_orchestrated_ingestion
from polisyos.fabric.data_plane.quarantine import list_quarantine_records, load_quarantine_payload
from polisyos.fabric.ingestion.ingestion import _TRANSFORM_PIPELINE_REGISTRY
from polisyos.fabric.ingestion.ingestion_providers import resolve_ingestion_dependencies

if TYPE_CHECKING:
    from pathlib import Path

    import pandas as pd
    import pytest

    from polisyos.fabric.connectors.transform.pipeline import TransformContext, TransformResult


def test_transform_cannot_hide_a_malformed_source_array(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inputs: list[list[str]] = []

    class ProjectIds(TransformPipeline):
        def apply(
            self, data: pd.DataFrame, context: TransformContext | None = None
        ) -> TransformResult:
            inputs.append(list(data["id"]))
            return super().apply(data.drop(columns=["samples"]), context)

    monkeypatch.setitem(_TRANSFORM_PIPELINE_REGISTRY, "keep_ids", ProjectIds)
    source = tmp_path / "rows.jsonl"
    invalid = {"id": "unsafe", "samples": [1, False]}
    rows = [invalid, {"id": "good", "samples": [1, 0]}]
    source.write_text("".join(json.dumps(row) + "\n" for row in rows))
    config = ConnectionConfig(url=source.as_uri())
    registry = ConnectorRegistry()
    registry.register(EventStreamConnector, config=config)
    contracts = ContractRegistry()
    connector = EventStreamConnector.connector_id
    contracts.register(
        ConnectorSchemaContract(
            contract_id="test.samples.contract",
            connector_id=connector,
            dataset_id="rows",
            schema=DataSchema(
                schema_id="test.samples.rows",
                version=SchemaVersion(1, 0, 0),
                fields=(
                    FieldSpec(name="id", data_type=SchemaType.STRING, nullable=False),
                    FieldSpec(
                        name="samples",
                        data_type=SchemaType.ARRAY,
                        element_type=SchemaType.INT64,
                        nullable=False,
                    ),
                ),
                primary_key=("id",),
                required_completeness=0.0,
            ),
            created_by="synthetic-fixture",
        )
    )
    registry.configure_contracts(contracts, validation_mode="warn")
    root = tmp_path / "cas"
    saved = []
    run = run_orchestrated_ingestion(
        connector_manifest={
            "datasets": [{"connector_id": connector, "dataset_id": "rows"}],
            "transform_dag": "keep_ids",
        },
        source="synthetic",
        license_name="synthetic",
        cas_root=root,
        connection_config=config,
        ingestion_dependencies=resolve_ingestion_dependencies(registry=registry),
        persisted_result_sink=lambda *args: saved.append(args),
    )
    assert run.status == "completed"
    assert inputs == [["good"]]
    [(_, _, _, original, projected, ref, _)] = saved
    assert original.data == rows
    assert projected.data.to_dict(orient="records") == [{"id": "good"}]
    store = FileSystemCAS(root)
    assert store.verify(ref).ok
    [(_, record)] = list_quarantine_records(store)
    assert record.context["field_violations"] == {"/samples/1": "schema_element_type_mismatch"}
    assert load_quarantine_payload(store, record.raw_payload_ref) == invalid
