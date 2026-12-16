"""Check metric mappings at the curated JSON and in-memory registry boundary."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from polisyos.fabric.catalog.source_bindings import (
    MetricSourceMapping,
    SourceBindingCollection,
    SourceBindingRegistry,
)


def test_curated_mapping_keeps_its_wire_keys_and_geography(tmp_path: Path) -> None:
    """A Python type name must neither identify the metric nor widen its scope."""
    path = tmp_path / "source_bindings.json"
    record = {
        "metric_id": "employment",
        "connector_id": "survey",
        "dataset_id": "annual",
        "geography_patterns": ["UA"],
    }
    path.write_text(json.dumps({"schema_version": "1.0", "bindings": [record]}), encoding="utf-8")
    registry = SourceBindingRegistry(tmp_path)
    [mapping] = registry.bindings_for_metric("employment", geography="UA")
    assert isinstance(mapping, MetricSourceMapping)
    assert registry.bindings_for_metric("employment", geography="PL") == []

    registry.persist()
    persisted = json.loads(path.read_bytes())
    assert persisted["schema_version"] == "1.0"
    assert persisted["bindings"] == [mapping.model_dump(mode="json")]
    assert {key: persisted["bindings"][0][key] for key in record} == record
    assert SourceBindingRegistry(tmp_path).all_bindings() == [mapping]

    schema = SourceBindingCollection.model_json_schema()
    assert schema["properties"]["bindings"]["items"]["$ref"] == "#/$defs/MetricSourceMapping"
    assert "SourceBinding" not in schema["$defs"]
    persisted["bindings"][0]["MetricSourceMapping"] = "employment"
    path.write_text(json.dumps(persisted), encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid source bindings file"):
        SourceBindingRegistry(tmp_path)
