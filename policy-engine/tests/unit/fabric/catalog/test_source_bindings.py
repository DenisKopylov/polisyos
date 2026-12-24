"""Check metric mappings at the curated JSON and in-memory registry boundary."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from polisyos.core.artifacts.ids import ArtifactID
from polisyos.core.artifacts.manifest import ArtifactRef, InputRef
from polisyos.fabric.catalog.source_bindings import (
    MetricSourceMapping,
    ReopenedSourceOriginCandidate,
    SourceBindingCollection,
    SourceBindingRegistry,
    bind_reopened_source_origins,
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


def _artifact_ref(digest: str, *, kind: str = "fabric.source_result") -> ArtifactRef:
    return ArtifactRef(
        artifact_id=ArtifactID.from_sha256_hex(digest * 64),
        kind=kind,
        media_type="application/json",
        manifest_profile_sha256="sha256:" + "a" * 64,
    )


def _origin_candidate(
    *,
    connector_id: str,
    dataset_id: str,
    device: str,
    inode: str,
    raw_sha256: str,
    path: str,
    source_ref: ArtifactRef | None = None,
    witness_ref: ArtifactRef | None = None,
    connection_scope: str = "default",
    epoch_context_sha256: str = "sha256:" + "f" * 64,
    source_parent_digest: str = "3",
) -> ReopenedSourceOriginCandidate:
    selected_source_ref = source_ref or _artifact_ref("1")
    selected_witness_ref = witness_ref or _artifact_ref("2", kind="fabric.source_progress_witness")
    return ReopenedSourceOriginCandidate(
        connector_id=connector_id,
        dataset_id=dataset_id,
        source_ref=selected_source_ref,
        transport_witness_ref=selected_witness_ref,
        transport_identity={
            "kind": "finite_history_file",
            "path": path,
            "device": device,
            "inode": inode,
            "connection_scope": connection_scope,
            "partition_key": "default",
        },
        raw_material_sha256=raw_sha256,
        source_epoch_context_sha256=epoch_context_sha256,
        source_parent_refs=(
            InputRef(
                artifact_id=ArtifactID.from_sha256_hex(source_parent_digest * 64),
                role="source_parent",
            ),
        ),
        witness_parent_refs=(
            InputRef(artifact_id=ArtifactID.from_sha256_hex("4" * 64), role="fixture_parent"),
        ),
    )


def test_reopened_aliases_share_origin_without_binding_connector_or_url() -> None:
    """Exact source lineage and receipt identity survive connector or URL aliases."""
    raw_sha256 = "b" * 64
    left_ref = _artifact_ref("5")
    left = _origin_candidate(
        connector_id="connector.old",
        dataset_id="dataset.old",
        device="42",
        inode="9001",
        raw_sha256=raw_sha256,
        path="/fixtures/original.jsonl",
        source_ref=left_ref,
        witness_ref=_artifact_ref("2", kind="fabric.source_progress_witness"),
    )
    right = _origin_candidate(
        connector_id="connector.alias",
        dataset_id="dataset.alias",
        device="71",
        inode="9002",
        raw_sha256=raw_sha256,
        path="/fixtures/renamed.jsonl",
        source_ref=left_ref,
        witness_ref=_artifact_ref("3", kind="fabric.source_progress_witness"),
        connection_scope="another-url-profile",
    )

    [binding] = bind_reopened_source_origins([left, right])

    assert binding.status == "recomputed"
    assert binding.reason_code == "same_selected_source_lineage"
    assert binding.shared_origin_digest is not None
    assert {member.connector_id for member in binding.members} == {
        "connector.old",
        "connector.alias",
    }
    assert {member.source_ref.artifact_id.root for member in binding.members} == {
        left_ref.artifact_id.root,
    }
    assert all(member.source_parent_refs for member in binding.members)
    assert all(member.witness_parent_refs for member in binding.members)

    renamed = _origin_candidate(
        connector_id="connector.renamed",
        dataset_id="dataset.renamed",
        device="42",
        inode="9001",
        raw_sha256=raw_sha256,
        path="/fixtures/new-url-name.jsonl",
        source_ref=left_ref,
        witness_ref=_artifact_ref("4", kind="fabric.source_progress_witness"),
        connection_scope="renamed-connector-profile",
    )
    [renamed_binding] = bind_reopened_source_origins([left, renamed])
    assert renamed_binding.shared_origin_digest == binding.shared_origin_digest
    assert renamed_binding.reason_code == binding.reason_code

    receipt_ref = _artifact_ref("6", kind="fabric.source_progress_witness")
    first_receipt_alias = _origin_candidate(
        connector_id="connector.receipt-a",
        dataset_id="dataset.receipt-a",
        device="42",
        inode="9002",
        raw_sha256=raw_sha256,
        path="/fixtures/receipt-a.jsonl",
        source_ref=_artifact_ref("7"),
        witness_ref=receipt_ref,
    )
    second_receipt_alias = _origin_candidate(
        connector_id="connector.receipt-b",
        dataset_id="dataset.receipt-b",
        device="71",
        inode="8002",
        raw_sha256=raw_sha256,
        path="/fixtures/receipt-b.jsonl",
        source_ref=_artifact_ref("8"),
        witness_ref=receipt_ref,
    )
    [receipt_binding] = bind_reopened_source_origins([first_receipt_alias, second_receipt_alias])
    assert receipt_binding.status == "recomputed"
    assert receipt_binding.reason_code == "same_acquisition_receipt"
    assert len(receipt_binding.members) == 2


def test_identical_raw_bytes_on_different_objects_do_not_establish_shared_origin() -> None:
    """Text/hash coincidence alone neither collapses sources nor proves independence."""
    raw_sha256 = "c" * 64
    left = _origin_candidate(
        connector_id="connector.a",
        dataset_id="dataset.a",
        device="42",
        inode="9001",
        raw_sha256=raw_sha256,
        path="/fixtures/a.jsonl",
        witness_ref=_artifact_ref("5", kind="fabric.source_progress_witness"),
    )
    right = _origin_candidate(
        connector_id="connector.b",
        dataset_id="dataset.b",
        device="42",
        inode="9002",
        raw_sha256=raw_sha256,
        path="/fixtures/b.jsonl",
        source_ref=_artifact_ref("4"),
        witness_ref=_artifact_ref("6", kind="fabric.source_progress_witness"),
    )

    bindings = bind_reopened_source_origins([left, right])

    assert len(bindings) == 2
    assert all(binding.status == "not_established" for binding in bindings)
    assert all(
        binding.reason_code == "same_bytes_without_shared_provenance" for binding in bindings
    )
    assert all(binding.shared_origin_digest is None for binding in bindings)
    assert all(len(binding.members) == 1 for binding in bindings)

    same_artifact_different_parents = [
        _origin_candidate(
            connector_id="connector.parent-a",
            dataset_id="dataset.parent-a",
            device="42",
            inode="9100",
            raw_sha256=raw_sha256,
            path="/fixtures/parent-a.jsonl",
            source_ref=_artifact_ref("a"),
            witness_ref=_artifact_ref("7", kind="fabric.source_progress_witness"),
            source_parent_digest="8",
        ),
        _origin_candidate(
            connector_id="connector.parent-b",
            dataset_id="dataset.parent-b",
            device="42",
            inode="9101",
            raw_sha256=raw_sha256,
            path="/fixtures/parent-b.jsonl",
            source_ref=_artifact_ref("a"),
            witness_ref=_artifact_ref("9", kind="fabric.source_progress_witness"),
            source_parent_digest="b",
        ),
    ]
    parent_bindings = bind_reopened_source_origins(same_artifact_different_parents)
    assert len(parent_bindings) == 2
    assert all(binding.status == "not_established" for binding in parent_bindings)
    assert all(
        binding.reason_code == "same_artifact_with_different_manifest_parents"
        for binding in parent_bindings
    )


def test_reused_device_inode_across_host_or_epoch_does_not_link() -> None:
    """A local inode tuple has no host namespace and cannot prove source lineage."""
    raw_sha256 = "d" * 64
    selected_ref = _artifact_ref("7")
    left = _origin_candidate(
        connector_id="connector.local",
        dataset_id="dataset.events",
        device="42",
        inode="9001",
        raw_sha256=raw_sha256,
        path="/host-a/source.jsonl",
        source_ref=selected_ref,
    )
    other_epoch = _origin_candidate(
        connector_id="connector.remote-copy",
        dataset_id="dataset.events",
        device="42",
        inode="9001",
        raw_sha256=raw_sha256,
        path="/host-b/source.jsonl",
        source_ref=selected_ref,
        witness_ref=_artifact_ref("a", kind="fabric.source_progress_witness"),
        epoch_context_sha256="sha256:" + "e" * 64,
    )
    other_host = _origin_candidate(
        connector_id="connector.host-b",
        dataset_id="dataset.events",
        device="42",
        inode="9001",
        raw_sha256=raw_sha256,
        path="/host-b/source.jsonl",
        source_ref=_artifact_ref("9"),
        witness_ref=_artifact_ref("b", kind="fabric.source_progress_witness"),
    )

    bindings = bind_reopened_source_origins([left, other_epoch, other_host])

    assert len(bindings) == 3
    assert all(binding.status == "not_established" for binding in bindings)
    assert all(
        binding.reason_code == "same_transport_identity_without_shared_storage_origin"
        for binding in bindings
    )
    assert all(binding.shared_origin_digest is None for binding in bindings)
