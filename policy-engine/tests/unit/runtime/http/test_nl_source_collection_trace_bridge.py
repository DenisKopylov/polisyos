from __future__ import annotations

from datetime import UTC, datetime

from polisyos.core.artifacts import ArtifactRef, FileSystemCAS
from polisyos.core.artifacts.manifest import (
    ArtifactTenantContextInfo,
    ProducerInfo,
    SchemaInfo,
    input_ref_from_artifact_ref,
)
from polisyos.core.artifacts.write_contract import ArtifactWriteOptions
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts.fabric import DataSnapshot, EvidenceBundleRef
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.fabric.ingestion.source_collection import (
    SourceCollection,
    SourceCollectionMember,
    source_namespace,
)
from polisyos.ir.connectors import DataVersion, VersionStrategy
from polisyos.runtime.http.services.control.nl_pipeline import (
    _selected_source_collection_ref_from_trace,
)


def _collection_fixture(tmp_path):
    tenant_id = "tenant-source-route"
    cell_id = "cell-source-route"
    owner = ArtifactTenantContextInfo(tenant_id=tenant_id, cell_id=cell_id)
    store = FileSystemCAS(tmp_path / "cas").for_tenant(tenant_id, cell_id)
    evidence_ref = EvidenceBundleRef(
        artifact_id="sha256:" + "1" * 64,
        manifest_profile_sha256="sha256:" + "2" * 64,
    )
    source_ref = ArtifactRef(
        artifact_id="sha256:" + "3" * 64,
        kind="fabric.source_result",
        media_type="application/json",
        manifest_profile_sha256="sha256:" + "4" * 64,
    )
    witness_ref = ArtifactRef(
        artifact_id="sha256:" + "5" * 64,
        kind="fabric.source_progress_witness",
        media_type="application/json",
        manifest_profile_sha256="sha256:" + "6" * 64,
    )
    member = SourceCollectionMember(
        connector_id="connector.fixture",
        dataset_id="dataset.rates",
        version=DataVersion(
            strategy=VersionStrategy.CONTENT_HASH,
            value="fixture-v1",
            timestamp=datetime(2026, 1, 1, tzinfo=UTC),
        ),
        source_ref=source_ref,
        source_progress_witness_ref=witness_ref,
        transport_identity={"kind": "fixture", "path": "selected/rates.json"},
        transport_sha256="a" * 64,
        data=[{"unit": "USD", "value": "данные"}],
    )
    collection = SourceCollection(
        source_evidence_ref=evidence_ref,
        tenant_id=tenant_id,
        sources={source_namespace(member.connector_id, member.dataset_id): member},
    )
    producer = ProducerInfo(component="polisyos.tests.source-selection-bridge", version="1.0")
    collection_options = ArtifactWriteOptions(
        kind="fabric.source_collection",
        media_type="application/json",
        schema=SchemaInfo(name="fabric.SourceCollection", version="1.0"),
        producer=producer,
        tenant_context=owner,
    )

    def snapshot_options(ref: ArtifactRef) -> ArtifactWriteOptions:
        return ArtifactWriteOptions(
            kind="fabric.data_snapshot",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.core.DataSnapshot", version="0.2.0"),
            producer=producer,
            tenant_context=owner,
            inputs=[input_ref_from_artifact_ref(ref, role="data_ref")],
        )

    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        collection_ref = store.put_json(
            collection,
            collection_options,
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
        alternate_collection_ref = store.put_json(
            collection,
            collection_options,
            canon_spec=CanonSpec(forbid_floats=False, ensure_ascii=True),
            return_selected_profile=True,
        )
        snapshot = DataSnapshot(data_ref=collection_ref, notes=["выбранный источник"])
        snapshot_ref = store.put_json(
            snapshot,
            snapshot_options(collection_ref),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
        alternate_snapshot_ref = store.put_json(
            snapshot,
            snapshot_options(collection_ref),
            canon_spec=CanonSpec(forbid_floats=False, ensure_ascii=True),
            return_selected_profile=True,
        )
        bad_edge_snapshot_ref = store.put_json(
            snapshot.model_copy(update={"data_ref": alternate_collection_ref}),
            snapshot_options(collection_ref),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
    return (
        store,
        tenant_id,
        cell_id,
        collection_ref,
        alternate_collection_ref,
        snapshot_ref,
        alternate_snapshot_ref,
        bad_edge_snapshot_ref,
    )


def _trace(snapshot_ref: ArtifactRef, *, full: bool = False) -> dict[str, object]:
    raw = snapshot_ref.model_dump(mode="json") if full else str(snapshot_ref.artifact_id)
    return {"materialization_refs": {"data_snapshot_ref": raw}}


def _selected(*refs: ArtifactRef) -> dict[str, list[ArtifactRef]]:
    return {str(refs[0].artifact_id): list(refs)}


def test_selected_source_collection_flows_from_exact_tenant_snapshot(tmp_path) -> None:
    store, tenant_id, cell_id, collection_ref, _, snapshot_ref, _, _ = _collection_fixture(tmp_path)
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        selected = _selected(snapshot_ref)
        assert store.get_manifest(snapshot_ref).tenant_context is not None
        assert store.get_manifest(collection_ref).tenant_context is not None
        unscoped = FileSystemCAS(tmp_path / "cas")
        assert not unscoped.has_scoped_read_owner(tenant_id=tenant_id, cell_id=cell_id)
        assert (
            _selected_source_collection_ref_from_trace(
                _trace(snapshot_ref),
                store=unscoped,
                selected_materialization_refs=selected,
                tenant_id=tenant_id,
                cell_id=cell_id,
            )
            is None
        )
        assert (
            _selected_source_collection_ref_from_trace(
                _trace(snapshot_ref),
                store=store,
                selected_materialization_refs=selected,
                tenant_id=tenant_id,
                cell_id=cell_id,
            )
            == collection_ref
        )
        assert (
            _selected_source_collection_ref_from_trace(
                _trace(snapshot_ref, full=True),
                store=store,
                selected_materialization_refs=selected,
                tenant_id=tenant_id,
                cell_id=cell_id,
            )
            == collection_ref
        )
        explicit = {
            **_trace(snapshot_ref),
            "source_collection_ref": collection_ref.model_dump(mode="json"),
        }
        assert (
            _selected_source_collection_ref_from_trace(
                explicit,
                store=store,
                selected_materialization_refs=selected,
                tenant_id=tenant_id,
                cell_id=cell_id,
            )
            == collection_ref
        )


def test_selected_source_collection_requires_one_profile_and_current_owner(tmp_path) -> None:
    (
        store,
        tenant_id,
        cell_id,
        _collection_ref,
        _alternate_collection_ref,
        snapshot_ref,
        alternate_snapshot_ref,
        _bad_edge_snapshot_ref,
    ) = _collection_fixture(tmp_path)
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        assert (
            _selected_source_collection_ref_from_trace(
                _trace(snapshot_ref),
                store=store,
                selected_materialization_refs=_selected(snapshot_ref, alternate_snapshot_ref),
                tenant_id=tenant_id,
                cell_id=cell_id,
            )
            is None
        )
        assert (
            _selected_source_collection_ref_from_trace(
                _trace(snapshot_ref, full=True),
                store=store,
                selected_materialization_refs=_selected(snapshot_ref, alternate_snapshot_ref),
                tenant_id=tenant_id,
                cell_id=cell_id,
            )
            is not None
        )
        assert (
            _selected_source_collection_ref_from_trace(
                _trace(snapshot_ref),
                store=store,
                selected_materialization_refs=_selected(snapshot_ref),
                tenant_id=tenant_id,
                cell_id="other-cell",
            )
            is None
        )


def test_selected_source_collection_refuses_conflicting_collection_and_snapshot_edge(
    tmp_path,
) -> None:
    (
        store,
        tenant_id,
        cell_id,
        collection_ref,
        alternate_collection_ref,
        snapshot_ref,
        _alternate_snapshot_ref,
        bad_edge_snapshot_ref,
    ) = _collection_fixture(tmp_path)
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        conflict = {
            **_trace(snapshot_ref),
            "source_collection_ref": alternate_collection_ref.model_dump(mode="json"),
        }
        assert (
            _selected_source_collection_ref_from_trace(
                conflict,
                store=store,
                selected_materialization_refs=_selected(snapshot_ref),
                tenant_id=tenant_id,
                cell_id=cell_id,
            )
            is None
        )
        assert (
            _selected_source_collection_ref_from_trace(
                _trace(bad_edge_snapshot_ref),
                store=store,
                selected_materialization_refs=_selected(bad_edge_snapshot_ref),
                tenant_id=tenant_id,
                cell_id=cell_id,
            )
            is None
        )
        assert (
            _selected_source_collection_ref_from_trace(
                {"source_collection_ref": collection_ref.model_dump(mode="json")},
                store=store,
                selected_materialization_refs={},
                tenant_id=tenant_id,
                cell_id=cell_id,
            )
            == collection_ref
        )
