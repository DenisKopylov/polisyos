"""Check persisted keyed selections and reject ambiguous lineage."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from polisyos.core.artifacts import ArtifactID, FileSystemCAS, PutOptions, SchemaInfo
from polisyos.core.contracts.foundry import FoundryInputBindingRule
from polisyos.core.contracts.semantic_input_binding import (
    ResolvedInputBindingManifest,
    ResolvedInputBindingManifestRef,
    ResolvedSQLStateVectorInput,
    load_resolved_input_binding_manifest,
    persist_resolved_input_binding_manifest,
)
from polisyos.core.contracts.variable_binding import SelectedVariableBindingRef


def _ref(index: int, kind: str) -> SelectedVariableBindingRef:
    return SelectedVariableBindingRef(
        artifact_id=ArtifactID.from_sha256_hex(f"{index:064x}"),
        kind=kind,
        media_type="application/json",
        manifest_profile_sha256="sha256:" + f"{index + 100:064x}",
    )


def _selected() -> ResolvedInputBindingManifest:
    return ResolvedInputBindingManifest(
        schema_version="5.0",
        data_snapshot_ref=_ref(1, "fabric.data_snapshot"),
        model_input_obligation_set_ref=_ref(2, "runtime.quality.model_input_obligation_set"),
        sql_state_vectors=tuple(
            ResolvedSQLStateVectorInput(
                binding_id=f"r{i}",
                port_id=f"p{i}",
                model_input_obligation_ref=_ref(i, "runtime.quality.model_input_obligation"),
                source_path=column,
                entity_id_source_path="person",
            )
            for i, column in enumerate(("wages", "assets"), start=3)
        ),
    )


def test_keyed_selection_reopens_and_detects_swapped_obligation_edges(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path)
    value = _selected()
    ref = persist_resolved_input_binding_manifest(store, value)
    assert load_resolved_input_binding_manifest(FileSystemCAS(tmp_path), ref) == value
    inputs = value.lineage_inputs()
    assert [edge.role for edge in inputs[-2:]] == ["binding.r3.obligation", "binding.r4.obligation"]
    inputs[-2], inputs[-1] = inputs[-1], inputs[-2]
    changed = store.put_json(
        value,
        PutOptions(
            kind=value.ARTIFACT_KIND,
            media_type=value.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(name=value.ARTIFACT_SCHEMA_NAME, version="5.0"),
            inputs=inputs,
        ),
        return_selected_profile=True,
    )
    with pytest.raises(ValueError, match="resolved_input_binding_manifest_lineage_mismatch"):
        load_resolved_input_binding_manifest(
            FileSystemCAS(tmp_path),
            ResolvedInputBindingManifestRef.model_validate(changed.model_dump(mode="python")),
        )


@pytest.mark.parametrize(
    "field",
    ["binding_id", "source_path", "port_id", "model_input_obligation_ref", "entity_id_source_path"],
)
def test_keyed_selection_rejects_alias_and_mixed_member_columns(field: str) -> None:
    payload = _selected().model_dump(mode="python")
    first, second = payload["sql_state_vectors"]
    second[field] = first[field] if field != "entity_id_source_path" else "other_person"
    with pytest.raises(ValidationError, match="resolved_sql_state_vector_inventory_invalid"):
        ResolvedInputBindingManifest.model_validate(payload)


def test_keyed_selection_cannot_mix_legacy_bindings_or_relabel_an_older_version() -> None:
    payload = _selected().model_dump(mode="python")
    for version in ("1.0", "2.0", "3.0", "4.0"):
        with pytest.raises(
            ValidationError, match="resolved_input_binding_sql_vectors_version_mismatch"
        ):
            ResolvedInputBindingManifest.model_validate(payload | {"schema_version": version})
    for change in (
        {"retained_binding_ids": ("extra",)},
        {"sql_state_vectors": ()},
        {"measurements": ()},
    ):
        with pytest.raises(
            ValidationError, match="resolved_input_binding_v5_requires_sql_vectors_only"
        ):
            ResolvedInputBindingManifest.model_validate(payload | change)
    simple = FoundryInputBindingRule(
        binding_id="r", source_path="assets", target_slot_id="agents.balance"
    )
    assert "entity_id_source_path" not in simple.model_dump(mode="json")
