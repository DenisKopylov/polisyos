"""Source collection owner/schema and namespaced semantics checks."""

from __future__ import annotations

import json
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from polisyos.core.artifacts.ids import ArtifactID
from polisyos.core.artifacts.manifest import ArtifactRef, InputRef
from polisyos.core.contracts.fabric import EvidenceBundleRef, ProvenanceCoreRefModel
from polisyos.core.contracts.provenance import RelationType
from polisyos.fabric.ingestion.source_collection import (
    SourceCollection,
    SourceCollectionMember,
    source_namespace,
)
from polisyos.ir.connectors import DataVersion, FetchResult, VersionStrategy


def test_source_collection_schema_matches_actual_owner_and_rejects_drift() -> None:
    product_root = Path(__file__).resolve().parents[4]
    actual = json.loads((product_root / "schemas/fabric/source_collection.schema.json").read_text())
    expected = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://polisyos.local/schemas/fabric/source_collection.schema.json",
        **SourceCollection.model_json_schema(),
    }
    assert actual == expected
    corrupted = deepcopy(actual)
    corrupted["properties"]["production_currentness"] = {"const": "established"}
    with pytest.raises(AssertionError):
        assert corrupted == expected


def test_source_namespaces_are_unambiguous_and_safe_for_real_binding_paths() -> None:
    first = source_namespace("fixture.A", "B.C")
    second = source_namespace("fixture.A.B", "C")
    assert first != second
    assert "." not in first and "." not in second
    assert len(first) == 64 and len(second) == 64


def test_source_collection_reader_recomputes_alias_group_for_downstream_consumer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Foundry binding reader receives recomputed source lineage."""
    import polisyos.fabric.ingestion as ingestion_package
    from polisyos.core.artifacts.manifest import SchemaInfo
    from polisyos.fabric.connectors.cache._store_serialization import ResultSerializer
    from polisyos.fabric.ingestion import ingestion as ingestion_module
    from polisyos.fabric.ingestion import source_collection as source_collection_module
    from polisyos.fabric.ingestion import source_progress as source_progress_module
    from polisyos.foundry.data_plane import bindings as foundry_bindings

    source_ref_a = ArtifactRef(
        artifact_id=ArtifactID.from_sha256_hex("5" * 64),
        kind="fabric.source_result",
        media_type="application/json",
        manifest_profile_sha256="sha256:" + "a" * 64,
    )
    source_ref_b = source_ref_a.model_copy(update={"manifest_profile_sha256": "sha256:" + "b" * 64})
    witness_ref_a = ArtifactRef(
        artifact_id=ArtifactID.from_sha256_hex("7" * 64),
        kind="fabric.source_progress_witness",
        media_type="application/json",
        manifest_profile_sha256="sha256:" + "c" * 64,
    )
    witness_ref_b = ArtifactRef(
        artifact_id=ArtifactID.from_sha256_hex("8" * 64),
        kind="fabric.source_progress_witness",
        media_type="application/json",
        manifest_profile_sha256="sha256:" + "d" * 64,
    )
    raw_sha256 = "e" * 64
    version = DataVersion(
        strategy=VersionStrategy.CONTENT_HASH,
        value="fixture-v1",
        timestamp=datetime(2025, 1, 1, tzinfo=UTC),
    )
    sources = [
        SourceCollectionMember(
            connector_id=connector_id,
            dataset_id="dataset.events",
            version=version,
            source_ref=source_ref,
            source_progress_witness_ref=witness_ref,
            transport_identity={
                "kind": "finite_history_file",
                "device": "42",
                "inode": "9001",
                "path": path,
                "connection_scope": connector_id,
                "partition_key": "default",
            },
            transport_sha256=raw_sha256,
            data=[{"event_id": "event-1"}],
        )
        for connector_id, source_ref, witness_ref, path in (
            ("connector.a", source_ref_a, witness_ref_a, "/fixtures/old-url.jsonl"),
            ("connector.renamed", source_ref_b, witness_ref_b, "/fixtures/new-url.jsonl"),
        )
    ]
    evidence_ref = EvidenceBundleRef(
        artifact_id=ArtifactID.from_sha256_hex("9" * 64),
        manifest_profile_sha256="sha256:" + "f" * 64,
    )
    collection_ref = ArtifactRef(
        artifact_id=ArtifactID.from_sha256_hex("a" * 64),
        kind="fabric.source_collection",
        media_type="application/json",
        manifest_profile_sha256="sha256:" + "0" * 64,
    )
    collection = SourceCollection(
        source_evidence_ref=evidence_ref,
        sources={
            source_namespace(member.connector_id, member.dataset_id): member for member in sources
        },
    )
    graph_ref = ProvenanceCoreRefModel(
        graph_id="graph-1",
        stable_id="graph-stable",
        artifact_id="sha256:" + "0" * 64,
        manifest_profile_sha256="sha256:" + "0" * 64,
    )
    evidence = SimpleNamespace(sources=[source_ref_a, source_ref_b], provenance_ref=graph_ref)
    graph_entities = {
        f"dataset.{member.connector_id}.{member.dataset_id}": SimpleNamespace(
            attributes={
                "fetch_status": "complete",
                "data_artifact_id": member.source_ref.artifact_id.hex,
                "version_value": version.value,
            }
        )
        for member in sources
    }
    graph_edges = [
        SimpleNamespace(
            source_id=entity_id,
            target_id="connector_ingestion_run",
            relation=RelationType.WAS_GENERATED_BY,
        )
        for entity_id in graph_entities
    ]
    graph = SimpleNamespace(
        graph_id=graph_ref.graph_id,
        entities=graph_entities,
        edges=graph_edges,
        compute_stable_id=lambda: graph_ref.stable_id,
    )
    parent_ref = InputRef(artifact_id=ArtifactID.from_sha256_hex("1" * 64), role="raw_source")

    class _Store:
        def get_bytes(self, ref: ArtifactRef) -> bytes:
            return ref.artifact_id.root.encode("ascii")

        def get_manifest(self, _ref: ArtifactRef) -> SimpleNamespace:
            return SimpleNamespace(inputs=[parent_ref])

    result_by_ref = {
        source_ref_a.artifact_id.root: FetchResult(
            data=[{"event_id": "event-1"}],
            row_count=1,
            schema_id="events",
            schema_version="1.0",
            version=version,
            fetched_at=version.timestamp,
            completeness=1.0,
        ),
        source_ref_b.artifact_id.root: FetchResult(
            data=[{"event_id": "event-1"}],
            row_count=1,
            schema_id="events",
            schema_version="1.0",
            version=version,
            fetched_at=version.timestamp,
            completeness=1.0,
        ),
    }

    class _Frame:
        tenant_id = None

        def __init__(self, member: SourceCollectionMember) -> None:
            self.extension = SimpleNamespace(
                connector_id=member.connector_id,
                dataset_id=member.dataset_id,
                transport_kind="finite_history_file",
            )
            self.transport_identity = member.transport_identity
            self.transport_bytes_hash = member.transport_sha256

        def verify_materialization(self, _result: FetchResult[object]) -> None:
            return None

    frame_by_ref = {
        member.source_progress_witness_ref.artifact_id.root: _Frame(member) for member in sources
    }
    monkeypatch.setattr(
        source_collection_module,
        "load_core_json_artifact",
        lambda _store, _ref: collection,
    )
    monkeypatch.setattr(
        source_collection_module,
        "load_source_evidence_bundle",
        lambda *_args, **_kwargs: (evidence, SimpleNamespace()),
    )
    monkeypatch.setattr(
        source_collection_module,
        "require_source_evidence_schema",
        lambda _manifest: SchemaInfo(name="fabric.evidence_bundle", version="2.0"),
    )
    monkeypatch.setattr(
        source_collection_module,
        "load_provenance_graph",
        lambda *_args, **_kwargs: graph,
    )
    monkeypatch.setattr(
        ResultSerializer,
        "deserialize",
        staticmethod(lambda raw: result_by_ref[raw.decode("ascii")]),
    )
    monkeypatch.setattr(ingestion_module, "_cache_payload_ref_matches_result", lambda *_args: True)
    monkeypatch.setattr(
        source_progress_module,
        "load_source_progress_witness",
        lambda _store, ref: frame_by_ref[ref.artifact_id.root],
    )
    monkeypatch.setattr(
        ingestion_package,
        "load_source_collection",
        source_collection_module.load_source_collection,
    )
    monkeypatch.setattr(
        foundry_bindings,
        "_reconcile_artifact_ref",
        lambda *_args, **_kwargs: SimpleNamespace(
            kind="fabric.source_collection",
            media_type="application/json",
        ),
    )

    payload = foundry_bindings._load_binding_payload(
        _Store(), SimpleNamespace(data_ref=collection_ref)
    )

    [binding] = payload["source_origin_bindings"]
    assert binding["status"] == "recomputed"
    assert binding["reason_code"] == "same_selected_source_lineage"
    assert len(binding["members"]) == 2
    assert {member["connector_id"] for member in binding["members"]} == {
        "connector.a",
        "connector.renamed",
    }
    assert (
        payload["source_origin_bindings"][0]["shared_origin_digest"]
        == (binding["shared_origin_digest"])
    )
    assert all(member["source_parent_refs"] for member in binding["members"])
    assert all(member["witness_parent_refs"] for member in binding["members"])

    from polisyos.scholar.search.models import SourceMetadata
    from polisyos.scientist.evidence.source_quality import build_source_quality_report

    quality = build_source_quality_report(
        sources=[
            SourceMetadata(
                source_id="report-source-a",
                url="https://old.example/data.csv",
                domain="old.example",
                raw_artifact_ref=source_ref_a,
            ),
            SourceMetadata(
                source_id="report-source-b",
                url="https://renamed.example/data.csv",
                domain="renamed.example",
                raw_artifact_ref=source_ref_b,
            ),
        ],
        source_collection_ref=collection_ref,
        source_collection_store=_Store(),
    )
    origin = quality["source_origin_reconciliation"]
    assert origin["read_status"] == "recomputed"
    assert origin["mapping_status"] == "complete"
    assert origin["collection_admission_scope"] == "finite_source_fixture"
    assert origin["external_source_rights"] == "not_established"
    assert origin["production_currentness"] == "not_established"
    assert origin["source_collection_ref"]["artifact_id"] == str(collection_ref.artifact_id)
    [origin_group] = origin["groups"]
    assert origin_group["status"] == "recomputed"
    assert origin_group["reason_code"] == "same_selected_source_lineage"
    assert origin_group["source_ids_by_member"] == [
        ["report-source-a"],
        ["report-source-b"],
    ]
    assert quality["assessments"][0]["independence_status"] == "not_established"
    assert quality["assessments"][1]["independence_status"] == "dependent"
    assert quality["assessments"][1]["duplicate_of_source_id"] == "report-source-a"
    assert quality["summary"]["independent_source_count"] == 0
    assert quality["summary"]["dependent_source_count"] == 1

    changed_ref = source_ref_b.model_copy(
        update={"artifact_id": ArtifactID.from_sha256_hex("6" * 64)}
    )
    changed_quality = build_source_quality_report(
        sources=[
            SourceMetadata(
                source_id="report-source-a",
                url="https://old.example/data.csv",
                domain="old.example",
                raw_artifact_ref=source_ref_a,
            ),
            SourceMetadata(
                source_id="report-source-b-changed",
                url="https://renamed.example/data.csv",
                domain="renamed.example",
                raw_artifact_ref=changed_ref,
            ),
        ],
        source_collection_ref=collection_ref,
        source_collection_store=_Store(),
    )
    changed_origin = changed_quality["source_origin_reconciliation"]
    assert changed_origin["read_status"] == "recomputed"
    assert changed_origin["mapping_status"] == "partial"
    assert changed_origin["unmatched_source_ids"] == ["report-source-b-changed"]
    assert changed_origin["groups"][0]["source_ids_by_member"] == [
        ["report-source-a"],
        [],
    ]
    assert changed_quality["assessments"][1]["independence_status"] == "not_established"
    assert changed_quality["summary"]["dependent_source_count"] == 0
