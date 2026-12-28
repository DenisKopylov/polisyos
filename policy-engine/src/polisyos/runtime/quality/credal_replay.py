"""Bounded CAS paging for complete CredalReference replay inputs."""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.core import contracts as core_contracts
from polisyos.core.artifacts import (
    ArtifactRef,
    ArtifactStore,
    ArtifactWriteOptions,
    CanonInfo,
    InputRef,
    ManifestLifecycle,
    ProducerInfo,
    SchemaInfo,
    VerifiableArtifactReader,
    input_ref_from_artifact_ref,
)
from polisyos.core.canon import CanonSpec, from_canonical_bytes, to_canonical_bytes
from polisyos.runtime.quality.credal_reference import (
    _CREDAL_REFERENCE_INDEX_MEMORY_DEFAULT_BYTES,
    CREDAL_REFERENCE_SCHEMA_VERSION,
    CredalReference,
    CredalReferenceCatalogSourceProfile,
    CredalReferenceEdge,
    CredalReferenceIndexStoragePolicy,
    _component_for_modality,
    _CredalReferenceEdgeIndexBuilder,
    _DiskCredalReferenceEdgeMapping,
    credal_reference_data_forge_catalog_source_profile,
    credal_reference_l2_source_profile,
    resolve_credal_reference_index_storage_policy,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from polisyos.core.artifacts import CoreJsonReadLimits

_REPLAY_SCHEMA_VERSION = "policyos.runtime.credal_replay_pages.v1"
_PAGE_SCHEMA_VERSION = "policyos.runtime.credal_replay_page.v1"
_PAGE_KIND = "policyos.runtime.credal_replay_page"
_PAGE_SCHEMA_NAME = "policyos.runtime.credal_replay_page"
_PAGE_MEDIA_TYPE = "application/json"
_PAGE_PRODUCER = "polisyos.runtime.quality.credal_replay"
_PAGE_PRODUCER_VERSION = "1.0.0"
_PAGE_CANON_SPEC = CanonSpec(forbid_floats=False, exclude_none=False)


class _Digest(Protocol):
    """Hash interface shared by streaming K_ref aggregate helpers."""

    def update(self, data: bytes, /) -> None: ...

    def hexdigest(self) -> str: ...


class _CredalReplayPage(BaseModel):
    """Strict JSON page containing one consecutive canonical edge range."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    replay_schema: Literal["policyos.runtime.credal_replay_page.v1"] = _PAGE_SCHEMA_VERSION
    reference_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    reference_epoch: str = Field(min_length=1)
    schema_version: Literal[
        "policyos.runtime.grounding_credal_reference.v1",
        "policyos.runtime.grounding_credal_reference.v2",
        "policyos.runtime.grounding_credal_reference.v3",
    ]
    page_index: int = Field(ge=0)
    edge_start: int = Field(ge=0)
    edge_count: int = Field(ge=1)
    edges: tuple[dict[str, Any], ...]

    @model_validator(mode="after")
    def _validate_page_count(self) -> _CredalReplayPage:
        if self.edge_count != len(self.edges):
            raise ValueError("credal_replay_page_edge_count_mismatch")
        return self


class CredalReplayPages(BaseModel):
    """Exact K_ref identity and ordered CAS page references for replay."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    replay_schema: Literal["policyos.runtime.credal_replay_pages.v1"] = _REPLAY_SCHEMA_VERSION
    reference_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    reference_epoch: str = Field(min_length=1)
    schema_version: Literal[
        "policyos.runtime.grounding_credal_reference.v1",
        "policyos.runtime.grounding_credal_reference.v2",
        "policyos.runtime.grounding_credal_reference.v3",
    ]
    as_of: str = Field(min_length=1)
    component_versions: dict[str, str]
    data_forge_catalog_source_profile: CredalReferenceCatalogSourceProfile | None = None
    edge_count: int = Field(ge=0)
    page_count: int = Field(ge=0)
    page_target_bytes: int = Field(ge=1)
    page_byte_sizes: tuple[int, ...]
    maximum_page_bytes: int = Field(ge=1)
    oversized_single_edge_page_indices: tuple[int, ...]
    page_refs: tuple[ArtifactRef, ...]
    synthetic: Literal[True] | None = None

    @model_validator(mode="after")
    def _validate_profile_and_pages(self) -> CredalReplayPages:
        profile = self.data_forge_catalog_source_profile
        profile_hash = self.component_versions.get("DATA_FORGE_CATALOG_SOURCE_PROFILE")
        if self.schema_version == CREDAL_REFERENCE_SCHEMA_VERSION:
            if profile is None or profile_hash != profile.content_hash:
                raise ValueError("credal_replay_catalog_source_profile_mismatch")
        elif profile is not None or profile_hash is not None:
            raise ValueError("credal_replay_historical_catalog_profile_not_allowed")
        if self.page_count != len(self.page_refs):
            raise ValueError("credal_replay_page_count_mismatch")
        if self.edge_count == 0 or self.page_count == 0:
            raise ValueError("credal_replay_edge_page_denominator_mismatch")
        if (
            len(self.page_byte_sizes) != self.page_count
            or max(self.page_byte_sizes, default=0) != self.maximum_page_bytes
        ):
            raise ValueError("credal_replay_page_byte_measurement_mismatch")
        expected_oversized = tuple(
            index
            for index, size in enumerate(self.page_byte_sizes)
            if size > self.page_target_bytes
        )
        if self.oversized_single_edge_page_indices != expected_oversized:
            raise ValueError("credal_replay_oversized_page_measurement_mismatch")
        identities: set[tuple[str, str, str, str | None]] = set()
        for ref in self.page_refs:
            if ref.kind != _PAGE_KIND or ref.media_type != _PAGE_MEDIA_TYPE:
                raise ValueError("credal_replay_page_selector_invalid")
            if ref.manifest_profile_sha256 is None:
                raise ValueError("credal_replay_page_selector_missing")
            identity = (str(ref.artifact_id), ref.kind, ref.media_type, ref.manifest_profile_sha256)
            if identity in identities:
                raise ValueError("credal_replay_duplicate_page_ref")
            identities.add(identity)
        return self

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> CredalReplayPages:
        """Decode nested JSON arrays consistently in generation and effect records."""
        return cls.model_validate_json(to_canonical_bytes(payload, _PAGE_CANON_SPEC), strict=True)

    def input_refs(self) -> tuple[InputRef, ...]:
        """Return every exact selected page view as a replay input edge."""

        return tuple(
            input_ref_from_artifact_ref(ref, role="credal_replay_page") for ref in self.page_refs
        )

    def to_reference(self, store: VerifiableArtifactReader) -> CredalReference:
        """Verify every page and rebuild the exact K_ref edge index."""

        return _pages_to_reference(self, store)


def requires_paged_credal_replay(reference: CredalReference) -> bool:
    """Apply the K_ref owner byte policy to a direct-built edge mapping.

    Actual disk-backed references always page. In-memory references use the
    resolved serialized-payload threshold, without an edge-count cap.
    """

    if type(reference.essential_edges) is _DiskCredalReferenceEdgeMapping:
        return True
    threshold = resolve_credal_reference_index_storage_policy().in_memory_payload_bytes
    retained_bytes = 0
    for edge in reference.essential_edges.values():
        retained_bytes += len(
            _CredalReferenceEdgeIndexBuilder._serialize_edge(edge).encode("utf-8")
        )
        if retained_bytes > threshold:
            return True
    return False


def persist_credal_replay_pages(
    reference: CredalReference,
    store: ArtifactStore,
) -> CredalReplayPages:
    """Persist a complete canonical K_ref snapshot as byte-targeted CAS pages."""

    from polisyos.runtime.quality.promotion_sequence import (
        _CredalEdgeReplayRecord,
        _synthetic_evidence_payload,
    )

    credal_reference_l2_source_profile(reference)
    catalog_profile = credal_reference_data_forge_catalog_source_profile(reference)
    resolved = resolve_credal_reference_index_storage_policy()
    target_bytes = resolved.in_memory_payload_bytes or _CREDAL_REFERENCE_INDEX_MEMORY_DEFAULT_BYTES
    working, temporary_edges = _bounded_reference_for_pages(reference)
    try:
        components, edge_count, synthetic = _scan_source(
            working, _CredalEdgeReplayRecord, _synthetic_evidence_payload, catalog_profile
        )
        if components != dict(reference.component_versions):
            raise ValueError("credal_replay_source_component_versions_mismatch")
        if edge_count != len(reference.essential_edges):
            raise ValueError("credal_replay_source_edge_denominator_mismatch")
        if edge_count == 0:
            raise ValueError("credal_replay_empty_reference_not_supported")

        refs: list[ArtifactRef] = []
        digest = _begin_reference_digest(components, reference.as_of)
        seen = 0
        page_index = 0
        page_start = 0
        page_rows: list[dict[str, Any]] = []
        page_row_size_sum = 0
        page_byte_sizes: list[int] = []
        oversized_page_indices: list[int] = []
        previous_hash: str | None = None

        def flush() -> None:
            nonlocal page_index, page_start, page_rows, page_row_size_sum
            if not page_rows:
                return
            page = _CredalReplayPage(
                reference_hash=reference.reference_hash,
                reference_epoch=reference.reference_epoch,
                schema_version=reference.schema_version,
                page_index=page_index,
                edge_start=page_start,
                edge_count=len(page_rows),
                edges=tuple(page_rows),
            )
            payload = page.model_dump(mode="python", exclude_none=False)
            size = _page_payload_size(
                reference,
                page_index,
                page_start,
                len(page_rows),
                page_row_size_sum,
            )
            if size > target_bytes and len(page_rows) != 1:
                raise ValueError("credal_replay_page_target_exceeded")
            ref = store.put_json(
                payload,
                _PAGE_WRITE_OPTIONS,
                canon_spec=_PAGE_CANON_SPEC,
                return_selected_profile=True,
            )
            if ref.kind != _PAGE_KIND or ref.media_type != _PAGE_MEDIA_TYPE:
                raise ValueError("credal_replay_page_write_selector_invalid")
            if ref.manifest_profile_sha256 is None:
                raise ValueError("credal_replay_page_write_profile_missing")
            manifest = store.get_manifest(ref)
            if (
                manifest.artifact_id != ref.artifact_id
                or manifest.integrity.sha256 != ref.artifact_id.hex
                or manifest.integrity.optional is not None
                or manifest.byte_size != size
                or ManifestLifecycle.profile_sha256(manifest) != ref.manifest_profile_sha256
                or ManifestLifecycle.profile_mismatches(
                    manifest,
                    data_size=size,
                    opts=_PAGE_WRITE_OPTIONS,
                )
            ):
                raise ValueError("credal_replay_page_write_profile_mismatch")
            page_byte_sizes.append(manifest.byte_size)
            if manifest.byte_size > target_bytes:
                oversized_page_indices.append(page_index)
            refs.append(ref)
            page_start += len(page_rows)
            page_index += 1
            page_rows = []
            page_row_size_sum = 0

        for edge in working.iter_edges_sorted(order_by="content_hash"):
            record = _validated_record(_CredalEdgeReplayRecord, edge)
            if previous_hash is not None and edge.content_hash < previous_hash:
                raise ValueError("credal_replay_source_edge_order_invalid")
            previous_hash = edge.content_hash
            if seen:
                digest.update(b",")
            digest.update(_json_encoder().encode(edge.content_hash).encode("utf-8"))
            row = record.model_dump(mode="python", exclude_none=False)
            row_size = len(to_canonical_bytes(row, _PAGE_CANON_SPEC))
            candidate_count = len(page_rows) + 1
            if (
                page_rows
                and _page_payload_size(
                    reference,
                    page_index,
                    page_start,
                    candidate_count,
                    page_row_size_sum + row_size,
                )
                > target_bytes
            ):
                flush()
            page_rows.append(row)
            page_row_size_sum += row_size
            seen += 1
        flush()
        actual_hash = _finish_reference_digest(digest, reference.schema_version)
        if (
            seen != edge_count
            or actual_hash != reference.reference_hash
            or reference.reference_epoch != f"kref:{actual_hash.removeprefix('sha256:')[:16]}"
        ):
            raise ValueError("credal_replay_source_reference_identity_mismatch")
        return CredalReplayPages(
            reference_hash=reference.reference_hash,
            reference_epoch=reference.reference_epoch,
            schema_version=reference.schema_version,
            as_of=reference.as_of,
            component_versions=components,
            data_forge_catalog_source_profile=catalog_profile,
            edge_count=edge_count,
            page_count=len(refs),
            page_target_bytes=target_bytes,
            page_byte_sizes=tuple(page_byte_sizes),
            maximum_page_bytes=max(page_byte_sizes),
            oversized_single_edge_page_indices=tuple(oversized_page_indices),
            page_refs=tuple(refs),
            synthetic=synthetic,
        )
    finally:
        if type(temporary_edges) is _DiskCredalReferenceEdgeMapping:
            temporary_edges.close()


def _new_disk_builder() -> _CredalReferenceEdgeIndexBuilder:
    """Create the canonical index owner with an immediate disk spill policy."""

    policy = resolve_credal_reference_index_storage_policy()
    zero_limit = core_contracts.resolve_limit(
        operation=policy.memory_payload_bytes.operation,
        unit=policy.memory_payload_bytes.unit,
        constraints={"deployment": 0},
        profile_version=policy.memory_payload_bytes.profile_version,
    )
    return _CredalReferenceEdgeIndexBuilder(
        CredalReferenceIndexStoragePolicy(memory_payload_bytes=zero_limit)
    )


def _bounded_reference_for_pages(
    reference: CredalReference,
) -> tuple[CredalReference, _DiskCredalReferenceEdgeMapping | None]:
    """Reuse disk-backed input or spill a direct-built mapping before sorting."""

    if type(reference.essential_edges) is _DiskCredalReferenceEdgeMapping:
        return reference, None
    builder = _new_disk_builder()
    sealed: Mapping[tuple[str, str], CredalReferenceEdge] | None = None
    try:
        for edge in reference.essential_edges.values():
            builder.add(edge)
        sealed = builder.seal()
        if type(sealed) is not _DiskCredalReferenceEdgeMapping:
            raise ValueError("credal_replay_disk_spill_not_selected")
        bounded = CredalReference(
            schema_version=reference.schema_version,
            reference_epoch=reference.reference_epoch,
            reference_hash=reference.reference_hash,
            as_of=reference.as_of,
            component_versions=reference.component_versions,
            essential_edges=sealed,
            data_forge_catalog_source_profile=reference.data_forge_catalog_source_profile,
        )
        return bounded, sealed
    except BaseException:
        if type(sealed) is _DiskCredalReferenceEdgeMapping:
            sealed.close()
        raise
    finally:
        builder.close()


def _scan_source(
    reference: CredalReference,
    record_type: type[BaseModel],
    synthetic_scan: Callable[..., Literal[True] | None],
    catalog_profile: CredalReferenceCatalogSourceProfile | None,
) -> tuple[dict[str, str], int, Literal[True] | None]:
    """Stream component digests and synthetic ancestry without retaining edges."""

    digests: dict[str, Any] = {}
    synthetic = synthetic_scan(catalog_profile)
    edge_count = 0
    previous_hash: str | None = None
    for edge in reference.iter_edges_sorted(order_by="content_hash"):
        _validated_record(record_type, edge)
        if previous_hash is not None and edge.content_hash < previous_hash:
            raise ValueError("credal_replay_source_edge_order_invalid")
        previous_hash = edge.content_hash
        component = _component_for_modality(edge.modality)
        digest = digests.get(component)
        if digest is None:
            digest = hashlib.sha256()
            digests[component] = digest
        digest.update(edge.content_hash.encode("utf-8"))
        digest.update(b"\n")
        edge_synthetic = synthetic_scan(edge.to_payload())
        if synthetic is True or edge_synthetic is True:
            synthetic = True
        edge_count += 1
    components = {key: "sha256:" + digest.hexdigest() for key, digest in sorted(digests.items())}
    for key in ("WMR", "L2_SOURCE_PROFILE", "DATA_FORGE_CATALOG_SOURCE_PROFILE"):
        value = reference.component_versions.get(key)
        if value is not None:
            components[key] = value
    return dict(sorted(components.items())), edge_count, synthetic


def _validated_record(record_type: type[BaseModel], edge: CredalReferenceEdge) -> BaseModel:
    """Round-trip one edge through the existing strict promotion replay DTO."""

    record = record_type.from_edge(edge)
    if record.to_edge().to_payload() != edge.to_payload():
        raise ValueError("credal_replay_edge_payload_changed")
    return record


def _pages_to_reference(
    pages: CredalReplayPages,
    store: VerifiableArtifactReader,
) -> CredalReference:
    """Read all pages, rebuild the index, and recompute its full identity."""

    from polisyos.core import artifacts
    from polisyos.runtime.quality.credal_reference import resolve_credal_replay_read_limits
    from polisyos.runtime.quality.promotion_sequence import (
        _CredalEdgeReplayRecord,
        _synthetic_evidence_payload,
    )

    if pages.edge_count == 0 or pages.page_count == 0:
        raise ValueError("credal_replay_empty_reference_not_supported")
    read_limits = resolve_credal_replay_read_limits()
    if read_limits is not None and not isinstance(
        store, artifacts.CoreJSONArtifactBoundedMemberReader
    ):
        raise ValueError("credal_replay_bounded_reader_required")

    builder = _new_disk_builder()
    sealed: Mapping[tuple[str, str], CredalReferenceEdge] | None = None
    seen = 0
    previous_hash: str | None = None
    synthetic = _synthetic_evidence_payload(pages.data_forge_catalog_source_profile)
    actual_page_sizes: list[int] = []
    actual_oversized_page_indices: list[int] = []
    try:
        for index, ref in enumerate(pages.page_refs):
            page, raw = _read_page(store, ref, limits=read_limits)
            actual_page_sizes.append(len(raw))
            if (
                page.page_index != index
                or page.edge_start != seen
                or page.reference_hash != pages.reference_hash
                or page.reference_epoch != pages.reference_epoch
                or page.schema_version != pages.schema_version
                or page.edge_count != len(page.edges)
                or not page.edges
            ):
                raise ValueError("credal_replay_page_binding_or_ordinal_invalid")
            if len(raw) > pages.page_target_bytes and page.edge_count != 1:
                raise ValueError("credal_replay_page_target_exceeded")
            if len(raw) > pages.page_target_bytes:
                actual_oversized_page_indices.append(index)
            for raw_edge in page.edges:
                edge_payload = dict(raw_edge)
                completions = edge_payload.get("admissible_completions")
                if type(completions) is list:
                    edge_payload["admissible_completions"] = tuple(completions)
                record = _CredalEdgeReplayRecord.model_validate(edge_payload, strict=True)
                edge = record.to_edge()
                if previous_hash is not None and edge.content_hash < previous_hash:
                    raise ValueError("credal_replay_edge_order_invalid")
                previous_hash = edge.content_hash
                builder.add(edge)
                edge_synthetic = _synthetic_evidence_payload(edge.to_payload())
                if synthetic is True or edge_synthetic is True:
                    synthetic = True
            seen += page.edge_count

        if seen != pages.edge_count:
            raise ValueError("credal_replay_edge_denominator_mismatch")
        if (
            tuple(actual_page_sizes) != pages.page_byte_sizes
            or max(actual_page_sizes, default=0) != pages.maximum_page_bytes
            or tuple(actual_oversized_page_indices) != pages.oversized_single_edge_page_indices
        ):
            raise ValueError("credal_replay_page_byte_measurement_mismatch")
        component_versions = builder.component_versions(
            world_model_record_hash=pages.component_versions.get("WMR"),
            l2_source_profile_hash=pages.component_versions.get("L2_SOURCE_PROFILE"),
            data_forge_catalog_profile_hash=pages.component_versions.get(
                "DATA_FORGE_CATALOG_SOURCE_PROFILE"
            ),
        )
        if component_versions != pages.component_versions:
            raise ValueError("credal_replay_component_versions_mismatch")
        reference_hash = builder.reference_hash(
            component_versions=component_versions,
            as_of=pages.as_of,
            schema_version=pages.schema_version,
        )
        if (
            reference_hash != pages.reference_hash
            or pages.reference_epoch != f"kref:{reference_hash.removeprefix('sha256:')[:16]}"
        ):
            raise ValueError("credal_replay_reference_identity_mismatch")
        if synthetic != pages.synthetic:
            raise ValueError("credal_replay_synthetic_ancestry_mismatch")
        sealed = builder.seal()
        if len(sealed) != seen:
            raise ValueError("credal_replay_duplicate_edge_key")
        result = CredalReference(
            schema_version=pages.schema_version,
            reference_epoch=pages.reference_epoch,
            reference_hash=pages.reference_hash,
            as_of=pages.as_of,
            component_versions=component_versions,
            essential_edges=sealed,
            data_forge_catalog_source_profile=pages.data_forge_catalog_source_profile,
        )
        credal_reference_l2_source_profile(result)
        credal_reference_data_forge_catalog_source_profile(result)
        sealed = None
        return result
    except BaseException:
        if type(sealed) is _DiskCredalReferenceEdgeMapping:
            sealed.close()
        raise
    finally:
        builder.close()


def _read_page(
    store: VerifiableArtifactReader,
    ref: ArtifactRef,
    *,
    limits: CoreJsonReadLimits | None = None,
) -> tuple[_CredalReplayPage, bytes]:
    """Resolve one selected CAS view and verify its manifest and payload bytes."""

    if ref.manifest_profile_sha256 is None:
        raise ValueError("credal_replay_page_selector_missing")
    if limits is None:
        report = store.verify(ref)
        if (
            type(report.artifact_id) is not str
            or not report.ok
            or report.artifact_id != str(ref.artifact_id)
        ):
            raise ValueError("credal_replay_page_integrity_failed")
        manifest = store.get_manifest(ref)
        raw = store.get_bytes(ref)
    else:
        from polisyos.core import artifacts

        if not isinstance(store, artifacts.CoreJSONArtifactBoundedMemberReader):
            raise ValueError("credal_replay_bounded_reader_required")
        bounded = artifacts.read_core_json_artifact_bounded(store, ref, limits=limits)
        if bounded.effective_ref != ref or not bounded.payload_integrity_verified:
            raise ValueError("credal_replay_page_integrity_failed")
        manifest = bounded.manifest
        raw = bounded.raw_payload_bytes
    if type(raw) is not bytes:
        raise ValueError("credal_replay_page_bytes_invalid")
    if (
        manifest.artifact_id != ref.artifact_id
        or manifest.kind != _PAGE_KIND
        or manifest.media_type != _PAGE_MEDIA_TYPE
        or manifest.artifact_schema != SchemaInfo(name=_PAGE_SCHEMA_NAME, version="1.0.0")
        or manifest.producer is None
        or str(manifest.producer.component) != _PAGE_PRODUCER
        or manifest.producer.version != _PAGE_PRODUCER_VERSION
        or manifest.inputs
        or manifest.authority is not None
        or manifest.warnings
        or manifest.integrity.optional is not None
        or manifest.integrity.sha256 != ref.artifact_id.hex
        or manifest.byte_size != len(raw)
        or manifest.canon != CanonInfo.from_spec(_PAGE_CANON_SPEC)
        or ManifestLifecycle.profile_sha256(manifest) != ref.manifest_profile_sha256
        or ManifestLifecycle.profile_mismatches(
            manifest,
            data_size=len(raw),
            opts=_PAGE_WRITE_OPTIONS,
        )
        or hashlib.sha256(raw).hexdigest() != ref.artifact_id.hex
    ):
        raise ValueError("credal_replay_page_manifest_profile_invalid")
    decoded = from_canonical_bytes(raw)
    if not isinstance(decoded, dict):
        raise ValueError("credal_replay_page_payload_invalid")
    page_payload = dict(decoded)
    page_edges = page_payload.get("edges")
    if type(page_edges) is list:
        page_payload["edges"] = tuple(page_edges)
    page = _CredalReplayPage.model_validate(page_payload, strict=True)
    canonical_payload = to_canonical_bytes(
        page.model_dump(mode="python", exclude_none=False), _PAGE_CANON_SPEC
    )
    if canonical_payload != raw:
        raise ValueError("credal_replay_page_not_canonical")
    return page, raw


def _begin_reference_digest(
    component_versions: Mapping[str, str],
    as_of: str,
) -> _Digest:
    """Initialize the byte-compatible historical and v3 K_ref hash."""

    encoder = _json_encoder()
    digest = hashlib.sha256()
    digest.update(b'{"as_of":')
    digest.update(encoder.encode(as_of).encode("utf-8"))
    digest.update(b',"component_versions":')
    digest.update(encoder.encode(dict(sorted(component_versions.items()))).encode("utf-8"))
    digest.update(b',"edge_content_hashes":[')
    return digest


def _finish_reference_digest(digest: _Digest, schema_version: str) -> str:
    """Finish the K_ref hash after the sorted edge-hash array."""

    digest.update(b'],"schema_version":')
    digest.update(_json_encoder().encode(schema_version).encode("utf-8"))
    digest.update(b"}")
    return "sha256:" + digest.hexdigest()


def _json_encoder() -> json.JSONEncoder:
    """Return the exact encoder profile used by the disk K_ref hash builder."""

    return json.JSONEncoder(sort_keys=True, separators=(",", ":"), default=str)


def _page_payload_size(
    reference: CredalReference,
    page_index: int,
    edge_start: int,
    edge_count: int,
    record_size_sum: int,
) -> int:
    """Compute page bytes without keeping a second full page serialization."""

    empty_payload = {
        "edge_count": edge_count,
        "edge_start": edge_start,
        "edges": [],
        "page_index": page_index,
        "reference_epoch": reference.reference_epoch,
        "reference_hash": reference.reference_hash,
        "replay_schema": _PAGE_SCHEMA_VERSION,
        "schema_version": reference.schema_version,
    }
    return (
        len(to_canonical_bytes(empty_payload, _PAGE_CANON_SPEC))
        + record_size_sum
        + max(0, edge_count - 1)
    )


_PAGE_WRITE_OPTIONS = ArtifactWriteOptions(
    kind=_PAGE_KIND,
    media_type=_PAGE_MEDIA_TYPE,
    schema=SchemaInfo(name=_PAGE_SCHEMA_NAME, version="1.0.0"),
    producer=ProducerInfo(component=_PAGE_PRODUCER, version=_PAGE_PRODUCER_VERSION),
    canon=CanonInfo.from_spec(_PAGE_CANON_SPEC),
    inputs=[],
)


__all__ = [
    "CredalReplayPages",
    "persist_credal_replay_pages",
    "requires_paged_credal_replay",
]
