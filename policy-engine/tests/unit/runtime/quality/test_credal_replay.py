from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

import pytest

from polisyos.core.artifacts import (
    ArtifactRef,
    ArtifactTenantContextInfo,
    ArtifactWriteOptions,
    CoreJSONArtifactBoundedMemberAttempt,
    FileSystemCAS,
    ProducerInfo,
    SchemaInfo,
    VerificationReport,
)
from polisyos.runtime.quality import credal_reference as kref
from polisyos.runtime.quality.credal_replay import (
    CredalReplayPages,
    persist_credal_replay_pages,
    requires_paged_credal_replay,
)


def _make_reference(
    root: Path,
    *,
    schema_version: str = kref.CREDAL_REFERENCE_SCHEMA_VERSION,
    edge_count: int = 9,
    synthetic_first: bool = False,
    include_catalog_edge: bool = False,
    suffix: str = "fixture",
    disk_backed: bool = False,
) -> kref.CredalReference:
    """Build a small, exact K_ref snapshot with optional historical schema."""

    profile = None
    if schema_version == kref.CREDAL_REFERENCE_SCHEMA_VERSION:
        profile_body: dict[str, Any] = {
            "schema_version": (
                "runtime.quality.credal_reference_data_forge_catalog_source_profile.v1"
            ),
            "selection_owner": "legacy.default_l1_catalog",
            "source_repo_root": root.resolve().as_posix(),
            "source_snapshot_root": (root / "snapshot").resolve().as_posix(),
            "source_database_path": (root / "catalog.duckdb").resolve().as_posix(),
            "catalog_run_profile": None,
            "selection_basis": "legacy_default_candidate_only",
            "source_version": "fixture-v1",
            "alignment_table": "ds_variable_alignments",
            "alignment_query_version": "full_primary_key_order_v1",
            "alignment_row_count": 1 if include_catalog_edge else 0,
            "alignment_rows_sha256": "sha256:" + "c" * 64,
            "source_read_prepared_at_utc": "2026-10-11T19:00:00Z",
            "authority_band": "candidate",
            "source_snapshot_authenticity": "not_established",
            "currentness_status": "not_established",
            "time_semantics": "read_transaction_opened_at",
        }
        profile = kref.CredalReferenceCatalogSourceProfile.model_validate(
            {
                **profile_body,
                "content_hash": kref._data_forge_catalog_source_profile_content_hash(profile_body),
            }
        )

    edges: list[kref.CredalReferenceEdge] = []
    for index in range(edge_count):
        nested: dict[str, Any] = {
            "ordinal": index,
            "nullable": None,
            "payload": "x" * 340,
        }
        if synthetic_first and index == 0:
            nested["source_ancestry"] = {"candidate": {"synthetic": True}}
        edge = kref.CredalReferenceEdge(
            modality="L2_CAUSAL_EDGE",
            edge_id=f"{suffix}-{index:03d}",
            status="confirmed",
            admissible_completions=(
                kref.AdmissibleCompletion(
                    "fixed",
                    {"effect": index / 10, "nullable": None},
                    "source_supported",
                ),
            ),
            provenance={"owner": "L2", "source": "fixture", "nested": nested},
        ).with_content_hash()
        edges.append(edge)
    if include_catalog_edge:
        if profile is None:
            raise ValueError("catalog edge fixture requires v3 profile")
        edges.append(
            kref.CredalReferenceEdge(
                modality="L2_DATA_FORGE_VARIABLE_ALIGNMENT",
                edge_id=f"{suffix}-catalog-edge",
                status="contested",
                admissible_completions=(
                    kref.AdmissibleCompletion(
                        "alternative", {"canonical_var": "income"}, "fixture_candidate"
                    ),
                ),
                provenance={
                    "owner": "L2/DataForge",
                    "version": profile.source_version,
                    "selected_catalog_source_profile_hash": profile.content_hash,
                },
            ).with_content_hash()
        )

    edge_index = {edge.key: edge for edge in edges}
    component_versions = kref._component_versions(
        edge_index,
        world_model_record_hash="sha256:" + "a" * 64,
        data_forge_catalog_profile_hash=None if profile is None else profile.content_hash,
    )
    reference_hash = kref._reference_hash(
        component_versions=component_versions,
        edge_index=edge_index,
        as_of="2026-10-11",
        schema_version=schema_version,
    )
    if disk_backed:
        builder = kref._CredalReferenceEdgeIndexBuilder(
            kref.CredalReferenceIndexStoragePolicy(
                memory_payload_bytes=kref.core_contracts.resolve_limit(
                    operation="credal_reference.edge_index",
                    unit="serialized_payload_bytes",
                    constraints={"deployment": 0},
                    profile_version=kref._CREDAL_REFERENCE_INDEX_MEMORY_PROFILE_VERSION,
                )
            )
        )
        try:
            for edge in edges:
                builder.add(edge)
            retained_edges = builder.seal()
        finally:
            builder.close()
    else:
        retained_edges = edge_index
    return kref.CredalReference(
        schema_version=schema_version,
        reference_epoch=f"kref:{reference_hash.removeprefix('sha256:')[:16]}",
        reference_hash=reference_hash,
        as_of="2026-10-11",
        component_versions=component_versions,
        essential_edges=retained_edges,
        data_forge_catalog_source_profile=profile,
    )


def _ordered_payloads(reference: kref.CredalReference) -> tuple[dict[str, Any], ...]:
    return tuple(edge.to_payload() for edge in reference.iter_edges_sorted(order_by="content_hash"))


@pytest.fixture(autouse=True)
def _no_page_read_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("POLISYOS_RUNTIME_KREF_PAGE_READ_BYTES", raising=False)


def test_paged_replay_round_trip_preserves_exact_identity_and_profiles(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for index, schema_version in enumerate(
        (
            kref.CREDAL_REFERENCE_SCHEMA_VERSION,
            kref.CREDAL_REFERENCE_LEGACY_SCHEMA_VERSION,
            "policyos.runtime.grounding_credal_reference.v1",
        )
    ):
        case_root = tmp_path / f"schema-{index}"
        case_root.mkdir()
        _assert_paged_replay_round_trip(case_root, monkeypatch, schema_version)


def _assert_paged_replay_round_trip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    schema_version: str,
) -> None:
    monkeypatch.setenv("POLISYOS_RUNTIME_KREF_INDEX_MEMORY_BYTES", "1800")
    reference = _make_reference(
        tmp_path,
        schema_version=schema_version,
        synthetic_first=True,
        include_catalog_edge=schema_version == kref.CREDAL_REFERENCE_SCHEMA_VERSION,
        disk_backed=schema_version == kref.CREDAL_REFERENCE_SCHEMA_VERSION,
    )
    store = FileSystemCAS(tmp_path / "cas")

    assert requires_paged_credal_replay(reference)
    pages = persist_credal_replay_pages(reference, store)
    assert pages.page_count > 1
    assert pages.edge_count == len(reference.essential_edges)
    assert pages.synthetic is True
    assert len(pages.input_refs()) == pages.page_count
    assert all(item.role == "credal_replay_page" for item in pages.input_refs())
    assert tuple(item.manifest_profile_sha256 for item in pages.input_refs()) == tuple(
        ref.manifest_profile_sha256 for ref in pages.page_refs
    )

    restored_envelope = CredalReplayPages.model_validate_json(pages.model_dump_json())
    restored = restored_envelope.to_reference(store)
    assert restored.schema_version == reference.schema_version
    assert restored.reference_hash == reference.reference_hash
    assert restored.reference_epoch == reference.reference_epoch
    assert restored.as_of == reference.as_of
    assert dict(restored.component_versions) == dict(reference.component_versions)
    assert restored.data_forge_catalog_source_profile == reference.data_forge_catalog_source_profile
    assert _ordered_payloads(restored) == _ordered_payloads(reference)
    if type(restored.essential_edges) is kref._DiskCredalReferenceEdgeMapping:
        restored.essential_edges.close()
    if type(reference.essential_edges) is kref._DiskCredalReferenceEdgeMapping:
        reference.essential_edges.close()
    for page_ref in pages.page_refs:
        page_bytes = store.get_bytes(page_ref)
        page_manifest = store.get_manifest(page_ref)
        assert page_manifest.byte_size == len(page_bytes)
        assert len(page_bytes) == pages.page_byte_sizes[pages.page_refs.index(page_ref)]
        assert (
            len(page_bytes) <= pages.page_target_bytes or json.loads(page_bytes)["edge_count"] == 1
        )


def test_paged_replay_uses_direct_built_threshold_and_disk_sorted_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("POLISYOS_RUNTIME_KREF_INDEX_MEMORY_BYTES", "1800")
    reference = _make_reference(tmp_path, disk_backed=True)
    assert type(reference.essential_edges) is kref._DiskCredalReferenceEdgeMapping
    assert requires_paged_credal_replay(reference)

    store = FileSystemCAS(tmp_path / "cas")
    replay = persist_credal_replay_pages(reference, store)
    assert replay.page_count > 1
    restored = replay.to_reference(store)
    assert _ordered_payloads(restored) == _ordered_payloads(reference)
    if type(restored.essential_edges) is kref._DiskCredalReferenceEdgeMapping:
        restored.essential_edges.close()
    reference.essential_edges.close()


def test_page_removal_reordering_and_duplicate_refs_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("POLISYOS_RUNTIME_KREF_INDEX_MEMORY_BYTES", "1800")
    store = FileSystemCAS(tmp_path / "cas")
    first = persist_credal_replay_pages(_make_reference(tmp_path, suffix="first"), store)
    second = persist_credal_replay_pages(_make_reference(tmp_path, suffix="other"), store)
    assert first.page_count > 1 and second.page_count == first.page_count

    payload = first.model_dump(mode="python")
    payload["page_refs"] = first.page_refs[:-1]
    with pytest.raises(ValueError, match="page_count_mismatch"):
        CredalReplayPages.model_validate(payload)

    payload["page_refs"] = (first.page_refs[0], *first.page_refs[1:-1], first.page_refs[0])
    with pytest.raises(ValueError, match="duplicate_page_ref"):
        CredalReplayPages.model_validate(payload)

    dropped = first.model_copy(
        update={"page_refs": first.page_refs[:-1], "page_count": first.page_count - 1}
    )
    with pytest.raises(ValueError, match="edge_denominator_mismatch"):
        dropped.to_reference(store)

    reordered = first.model_copy(update={"page_refs": tuple(reversed(first.page_refs))})
    with pytest.raises(ValueError, match="page_binding_or_ordinal_invalid"):
        reordered.to_reference(store)

    changed = first.model_copy(update={"page_refs": (second.page_refs[0], *first.page_refs[1:])})
    with pytest.raises(ValueError, match="page_binding_or_ordinal_invalid"):
        changed.to_reference(store)


def test_changed_page_bytes_fail_even_when_reader_verification_was_prechecked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("POLISYOS_RUNTIME_KREF_INDEX_MEMORY_BYTES", "1800")
    store = FileSystemCAS(tmp_path / "cas")
    pages = persist_credal_replay_pages(_make_reference(tmp_path), store)
    changed_ref = pages.page_refs[0]

    class ChangedBytesReader:
        def verify(self, ref: object) -> object:
            return store.verify(ref)  # type: ignore[arg-type]

        def get_manifest(self, ref: object) -> object:
            return store.get_manifest(ref)  # type: ignore[arg-type]

        def get_bytes(self, ref: object) -> bytes:
            data = store.get_bytes(ref)  # type: ignore[arg-type]
            return data + b" " if ref == changed_ref else data

    with pytest.raises(ValueError, match="page_manifest_profile_invalid"):
        pages.to_reference(ChangedBytesReader())  # type: ignore[arg-type]


def test_empty_reference_cannot_become_an_admissible_replay(tmp_path: Path) -> None:
    empty = _make_reference(tmp_path, edge_count=0)
    with pytest.raises(ValueError, match="empty_reference_not_supported"):
        persist_credal_replay_pages(empty, FileSystemCAS(tmp_path / "cas"))

    with pytest.raises(ValueError, match="edge_page_denominator_mismatch"):
        CredalReplayPages(
            reference_hash=empty.reference_hash,
            reference_epoch=empty.reference_epoch,
            schema_version=empty.schema_version,
            as_of=empty.as_of,
            component_versions=dict(empty.component_versions),
            data_forge_catalog_source_profile=empty.data_forge_catalog_source_profile,
            edge_count=0,
            page_count=0,
            page_target_bytes=4096,
            page_byte_sizes=(),
            maximum_page_bytes=1,
            oversized_single_edge_page_indices=(),
            page_refs=(),
        )


def test_single_oversized_edge_is_persisted_and_reported(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("POLISYOS_RUNTIME_KREF_INDEX_MEMORY_BYTES", "64")
    reference = _make_reference(tmp_path, edge_count=1)
    store = FileSystemCAS(tmp_path / "cas")

    pages = persist_credal_replay_pages(reference, store)

    assert pages.page_count == 1
    assert pages.page_byte_sizes[0] > pages.page_target_bytes
    assert pages.maximum_page_bytes == pages.page_byte_sizes[0]
    assert pages.oversized_single_edge_page_indices == (0,)
    restored = pages.to_reference(store)
    assert restored.reference_hash == reference.reference_hash
    if type(restored.essential_edges) is kref._DiskCredalReferenceEdgeMapping:
        restored.essential_edges.close()


def test_same_page_bytes_under_foreign_selected_scope_are_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("POLISYOS_RUNTIME_KREF_INDEX_MEMORY_BYTES", "1800")
    store = FileSystemCAS(tmp_path / "cas")
    pages = persist_credal_replay_pages(_make_reference(tmp_path), store)
    original_ref = pages.page_refs[0]
    original_bytes = store.get_bytes(original_ref)
    foreign_ref = store.put_bytes(
        original_bytes,
        ArtifactWriteOptions(
            kind=original_ref.kind,
            media_type=original_ref.media_type,
            schema=SchemaInfo(name="policyos.runtime.credal_replay_page", version="1.0.0"),
            producer=ProducerInfo(
                component="polisyos.runtime.quality.credal_replay", version="1.0.0"
            ),
            tenant_context=ArtifactTenantContextInfo(
                tenant_id="foreign-tenant", cell_id="foreign-cell"
            ),
        ),
        return_selected_profile=True,
    )
    assert foreign_ref.artifact_id == original_ref.artifact_id
    assert foreign_ref.manifest_profile_sha256 != original_ref.manifest_profile_sha256
    foreign = pages.model_copy(update={"page_refs": (foreign_ref, *pages.page_refs[1:])})

    with pytest.raises(ValueError, match="page_manifest_profile_invalid"):
        foreign.to_reference(store)


def test_explicit_page_read_budget_uses_only_bounded_cas_reads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("POLISYOS_RUNTIME_KREF_INDEX_MEMORY_BYTES", "1800")
    store = FileSystemCAS(tmp_path / "cas")
    pages = persist_credal_replay_pages(_make_reference(tmp_path), store)
    calls = {"verify": 0, "get_bytes": 0, "bounded_open": 0}
    original_verify = store.verify
    original_get_bytes = store.get_bytes
    original_open = store.open_member_bounded

    def counted_verify(ref: ArtifactRef) -> VerificationReport:
        calls["verify"] += 1
        return original_verify(ref)

    def counted_get_bytes(ref: ArtifactRef) -> bytes:
        calls["get_bytes"] += 1
        return original_get_bytes(ref)

    def counted_open(
        ref: ArtifactRef,
        member: Literal["blob"],
        *,
        max_manifest_bytes: int,
        expected_manifest_sha256: str,
        max_member_bytes: int,
    ) -> CoreJSONArtifactBoundedMemberAttempt:
        calls["bounded_open"] += 1
        return original_open(
            ref,
            member,
            max_manifest_bytes=max_manifest_bytes,
            expected_manifest_sha256=expected_manifest_sha256,
            max_member_bytes=max_member_bytes,
        )

    monkeypatch.setattr(store, "verify", counted_verify)
    monkeypatch.setattr(store, "get_bytes", counted_get_bytes)
    monkeypatch.setattr(store, "open_member_bounded", counted_open)

    monkeypatch.setenv("POLISYOS_RUNTIME_KREF_PAGE_READ_BYTES", "1")
    with pytest.raises(ValueError):
        pages.to_reference(store)
    assert calls == {"verify": 0, "get_bytes": 0, "bounded_open": 0}

    monkeypatch.setenv("POLISYOS_RUNTIME_KREF_PAGE_READ_BYTES", "1000000")
    restored = pages.to_reference(store)
    assert restored.reference_hash == pages.reference_hash
    assert calls["verify"] == 0
    assert calls["get_bytes"] == 0
    assert calls["bounded_open"] == pages.page_count
    if type(restored.essential_edges) is kref._DiskCredalReferenceEdgeMapping:
        restored.essential_edges.close()
