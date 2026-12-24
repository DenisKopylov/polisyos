"""Curated metric -> source bindings used by FastLane resolution."""

from __future__ import annotations

import json
import threading
from collections import defaultdict
from fnmatch import fnmatchcase
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from polisyos.common.logger import get_logger
from polisyos.core.artifacts.manifest import ArtifactRef, InputRef
from polisyos.core.canon import content_hash, to_canonical_bytes
from polisyos.fabric.io.atomic import atomic_write_text

logger = get_logger(__name__)

SourceOriginReasonCode = Literal[
    "same_selected_source_lineage",
    "same_acquisition_receipt",
    "same_selected_source_lineage_and_acquisition_receipt",
    "no_shared_provenance",
    "same_bytes_without_shared_provenance",
    "same_artifact_with_different_manifest_parents",
    "same_transport_identity_without_shared_storage_origin",
    "selected_source_profile_unavailable",
    "selected_witness_profile_unavailable",
]

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path


class MetricSourceMapping(BaseModel):
    """Single curated binding for one metric/source pair."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    metric_id: str = Field(..., min_length=1)
    connector_id: str = Field(..., min_length=1)
    dataset_id: str = Field(..., min_length=1)
    profile_id: str | None = None
    geography_patterns: list[str] = Field(default_factory=lambda: ["*"])
    granularity: list[str] = Field(default_factory=list)
    priority: int = Field(default=100, ge=0)
    trust: float = Field(default=0.5, ge=0.0, le=1.0)
    filters_template: dict[str, list[str]] = Field(default_factory=dict)
    tags: list[str] = Field(default_factory=list)
    aliases: list[str] = Field(default_factory=list)
    metadata: dict[str, str] = Field(default_factory=dict)

    @field_validator("geography_patterns", mode="before")
    @classmethod
    def _normalize_geo_patterns(cls, value: object) -> list[str]:
        if not isinstance(value, list):
            return ["*"]
        normalized = [str(item).strip().upper() for item in value if str(item).strip()]
        return normalized or ["*"]

    @field_validator("granularity", "tags", "aliases", mode="before")
    @classmethod
    def _normalize_string_list(cls, value: object) -> list[str]:
        if not isinstance(value, list):
            return []
        result: list[str] = []
        for item in value:
            normalized = str(item).strip().lower()
            if normalized:
                result.append(normalized)
        return result

    def matches_geography(self, geography: str | None) -> bool:
        if geography is None:
            return True
        normalized_geo = geography.strip().upper()
        if not normalized_geo:
            return True
        return any(fnmatchcase(normalized_geo, pattern) for pattern in self.geography_patterns)


class ReopenedSourceOriginCandidate(BaseModel):
    """One selected source and its already reopened, exact transport witness."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    connector_id: str = Field(min_length=1)
    dataset_id: str = Field(min_length=1)
    source_ref: ArtifactRef
    transport_witness_ref: ArtifactRef
    transport_identity: dict[str, str]
    raw_material_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_epoch_context_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    source_parent_refs: tuple[InputRef, ...] = ()
    witness_parent_refs: tuple[InputRef, ...] = ()


class SourceOriginMemberRef(BaseModel):
    """Exact selected and witness refs explaining one source origin member."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    connector_id: str = Field(min_length=1)
    dataset_id: str = Field(min_length=1)
    source_ref: ArtifactRef
    transport_witness_ref: ArtifactRef
    raw_material_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_epoch_context_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    source_parent_refs: tuple[InputRef, ...] = ()
    witness_parent_refs: tuple[InputRef, ...] = ()


class ReopenedSourceOriginBinding(BaseModel):
    """Replayable reader result for shared source lineage, never an independence claim."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["recomputed", "not_established"]
    reason_code: SourceOriginReasonCode
    shared_origin_digest: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    raw_material_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_epoch_context_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    members: tuple[SourceOriginMemberRef, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_recomputed_group(self) -> ReopenedSourceOriginBinding:
        """Require a shared digest only when exact provenance identity has a peer."""
        if self.status == "recomputed":
            if self.shared_origin_digest is None or len(self.members) < 2:
                raise ValueError("recomputed source origin requires a digest and multiple members")
            if any(
                member.raw_material_sha256 != self.raw_material_sha256 for member in self.members
            ):
                raise ValueError("shared source origin members must bind the same raw material")
            if any(
                member.source_epoch_context_sha256 != self.source_epoch_context_sha256
                for member in self.members
            ):
                raise ValueError("shared source origin members must bind the same source epoch")
        elif self.shared_origin_digest is not None or len(self.members) != 1:
            raise ValueError("unestablished source origin cannot claim a shared digest")
        return self


def bind_reopened_source_origins(
    candidates: Iterable[ReopenedSourceOriginCandidate],
) -> tuple[ReopenedSourceOriginBinding, ...]:
    """Group aliases only through exact selected artifact lineage or receipt identity.

    Connector IDs, path strings, connection scope, device/inode, and normalized
    text are not origin identity. Device/inode values have no host or storage
    namespace in the witness contract, so they cannot establish a physical
    relationship. A group requires the same exact selected source artifact and
    selected manifest parents, or the same exact acquisition receipt and its
    parents, in one source-version epoch. No independent-source count is
    inferred.
    """
    rows = list(candidates)
    identities = [(row.connector_id, row.dataset_id) for row in rows]
    if len(identities) != len(set(identities)):
        raise ValueError("source origin candidates require unique connector/dataset identities")

    parent_keys: dict[tuple[str, ...], list[int]] = defaultdict(list)
    candidate_keys: dict[int, set[tuple[str, ...]]] = defaultdict(set)
    unresolved: list[tuple[ReopenedSourceOriginCandidate, SourceOriginReasonCode]] = []
    transport_members: dict[str, dict[tuple[str, str, str], set[int]]] = defaultdict(
        lambda: defaultdict(set)
    )
    for index, row in enumerate(rows):
        device = row.transport_identity.get("device", "").strip()
        inode = row.transport_identity.get("inode", "").strip()
        transport_kind = row.transport_identity.get("kind", "").strip()
        if row.source_ref.manifest_profile_sha256 is None:
            unresolved.append((row, "selected_source_profile_unavailable"))
            continue
        if row.transport_witness_ref.manifest_profile_sha256 is None:
            unresolved.append((row, "selected_witness_profile_unavailable"))
            continue
        if device and inode and transport_kind:
            transport_members[row.raw_material_sha256][(transport_kind, device, inode)].add(index)
        source_ref_identity = "sha256:" + content_hash(
            to_canonical_bytes(
                {
                    "artifact_id": str(row.source_ref.artifact_id),
                    "kind": row.source_ref.kind,
                    "media_type": row.source_ref.media_type,
                }
            )
        )
        source_parents_identity = "sha256:" + content_hash(
            to_canonical_bytes([ref.model_dump(mode="json") for ref in row.source_parent_refs])
        )
        receipt_ref_identity = "sha256:" + content_hash(
            to_canonical_bytes(row.transport_witness_ref.model_dump(mode="json"))
        )
        receipt_parents_identity = "sha256:" + content_hash(
            to_canonical_bytes([ref.model_dump(mode="json") for ref in row.witness_parent_refs])
        )
        source_key = (
            "source_artifact_lineage",
            source_ref_identity,
            source_parents_identity,
            row.raw_material_sha256,
            row.source_epoch_context_sha256,
        )
        receipt_key = (
            "acquisition_receipt",
            receipt_ref_identity,
            receipt_parents_identity,
            row.raw_material_sha256,
            row.source_epoch_context_sha256,
        )
        for key in (source_key, receipt_key):
            candidate_keys[index].add(key)
            parent_keys[key].append(index)

    # Connect exact lineage and receipt identities transitively while preserving
    # the reason keys that actually joined each component.
    leaders = list(range(len(rows)))

    def find(index: int) -> int:
        while leaders[index] != index:
            leaders[index] = leaders[leaders[index]]
            index = leaders[index]
        return index

    def union(left: int, right: int) -> None:
        left_root = find(left)
        right_root = find(right)
        if left_root != right_root:
            leaders[max(left_root, right_root)] = min(left_root, right_root)

    for _key, indexes in parent_keys.items():
        unique_indexes = sorted(set(indexes))
        if len(unique_indexes) < 2:
            continue
        for index in unique_indexes[1:]:
            union(unique_indexes[0], index)

    components: dict[int, list[int]] = defaultdict(list)
    for index in range(len(rows)):
        if candidate_keys.get(index):
            components[find(index)].append(index)

    bindings: list[ReopenedSourceOriginBinding] = []
    for member_indexes in components.values():
        members = [rows[index] for index in member_indexes]
        matched_keys = [
            key
            for key, indexes in parent_keys.items()
            if len(set(indexes)) > 1 and set(indexes).issubset(member_indexes)
        ]
        typed_members = tuple(_origin_member_ref(row) for row in _sort_origin_candidates(members))
        if len(members) == 1:
            row = members[0]
            transport_key = (
                row.transport_identity.get("kind", "").strip(),
                row.transport_identity.get("device", "").strip(),
                row.transport_identity.get("inode", "").strip(),
            )
            matching_transport = (
                all(transport_key)
                and len(transport_members[row.raw_material_sha256].get(transport_key, set())) > 1
            )
            same_raw = [
                candidate
                for candidate in rows
                if candidate.raw_material_sha256 == row.raw_material_sha256 and candidate is not row
            ]
            reason_code: SourceOriginReasonCode = "no_shared_provenance"
            if same_raw:
                same_artifact_parent_conflict = any(
                    candidate.source_ref.artifact_id == row.source_ref.artifact_id
                    and candidate.source_ref.kind == row.source_ref.kind
                    and candidate.source_ref.media_type == row.source_ref.media_type
                    and candidate.source_parent_refs != row.source_parent_refs
                    for candidate in same_raw
                )
                if same_artifact_parent_conflict:
                    reason_code = "same_artifact_with_different_manifest_parents"
                elif matching_transport:
                    reason_code = "same_transport_identity_without_shared_storage_origin"
                else:
                    reason_code = "same_bytes_without_shared_provenance"
            bindings.append(
                ReopenedSourceOriginBinding(
                    status="not_established",
                    reason_code=reason_code,
                    raw_material_sha256=row.raw_material_sha256,
                    source_epoch_context_sha256=row.source_epoch_context_sha256,
                    members=typed_members,
                )
            )
            continue

        reasons = {key[0] for key in matched_keys}
        if reasons == {"source_artifact_lineage"}:
            reason_code = "same_selected_source_lineage"
        elif reasons == {"acquisition_receipt"}:
            reason_code = "same_acquisition_receipt"
        else:
            reason_code = "same_selected_source_lineage_and_acquisition_receipt"
        shared_origin_digest = "sha256:" + content_hash(
            to_canonical_bytes({"shared_provenance_keys": sorted(matched_keys)})
        )
        bindings.append(
            ReopenedSourceOriginBinding(
                status="recomputed",
                reason_code=reason_code,
                shared_origin_digest=shared_origin_digest,
                raw_material_sha256=members[0].raw_material_sha256,
                source_epoch_context_sha256=members[0].source_epoch_context_sha256,
                members=typed_members,
            )
        )

    for row, reason_code in unresolved:
        bindings.append(
            ReopenedSourceOriginBinding(
                status="not_established",
                reason_code=reason_code,
                raw_material_sha256=row.raw_material_sha256,
                source_epoch_context_sha256=row.source_epoch_context_sha256,
                members=(_origin_member_ref(row),),
            )
        )

    return tuple(
        sorted(
            bindings,
            key=lambda binding: (
                binding.status,
                binding.shared_origin_digest or "",
                binding.members[0].connector_id,
                binding.members[0].dataset_id,
            ),
        )
    )


def _origin_member_ref(candidate: ReopenedSourceOriginCandidate) -> SourceOriginMemberRef:
    """Project exact refs and direct manifest parents for one verified member."""
    return SourceOriginMemberRef(
        connector_id=candidate.connector_id,
        dataset_id=candidate.dataset_id,
        source_ref=candidate.source_ref,
        transport_witness_ref=candidate.transport_witness_ref,
        raw_material_sha256=candidate.raw_material_sha256,
        source_epoch_context_sha256=candidate.source_epoch_context_sha256,
        source_parent_refs=candidate.source_parent_refs,
        witness_parent_refs=candidate.witness_parent_refs,
    )


def _sort_origin_candidates(
    candidates: Iterable[ReopenedSourceOriginCandidate],
) -> list[ReopenedSourceOriginCandidate]:
    """Keep aliases in stable source-identity order without changing their refs."""
    return sorted(candidates, key=lambda row: (row.connector_id, row.dataset_id))


class SourceBindingCollection(BaseModel):
    """Source binding collection public type."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = "1.0"
    generated_at: str | None = None
    generated_by: str | None = None
    bindings: list[MetricSourceMapping] = Field(default_factory=list)


class SourceBindingRegistry:
    """In-memory registry loaded from curated JSON bindings."""

    DEFAULT_FILENAME = "source_bindings.json"

    def __init__(
        self,
        curated_dir: Path,
        filename: str = DEFAULT_FILENAME,
        *,
        strict: bool = True,
    ) -> None:
        self.curated_dir = curated_dir
        self.bindings_path = curated_dir / filename
        self._strict = strict
        self._bindings: list[MetricSourceMapping] = []
        self._by_metric: dict[str, list[MetricSourceMapping]] = {}
        self._raw_size_bytes = 0
        self._lock = threading.RLock()
        self._load()

    def _load(self) -> None:
        if not self.bindings_path.exists():
            logger.warning("No source bindings file found at %s", self.bindings_path)
            return
        raw = self.bindings_path.read_text(encoding="utf-8")
        self._raw_size_bytes = len(raw.encode("utf-8"))
        try:
            collection = SourceBindingCollection.model_validate_json(raw)
        except Exception as exc:
            if self._strict:
                raise ValueError(
                    f"Invalid source bindings file '{self.bindings_path}': {exc}"
                ) from exc
            logger.warning("Invalid source bindings file '%s': %s", self.bindings_path, exc)
            return

        bindings = sorted(
            collection.bindings,
            key=lambda item: (
                item.metric_id,
                item.priority,
                -item.trust,
                item.connector_id,
                item.dataset_id,
            ),
        )
        by_metric: dict[str, list[MetricSourceMapping]] = {}
        for binding in bindings:
            by_metric.setdefault(binding.metric_id, []).append(binding)
        with self._lock:
            self._bindings = bindings
            self._by_metric = by_metric
        logger.info(
            "Loaded %s source bindings from %s",
            len(bindings),
            self.bindings_path,
        )

    def all_bindings(self) -> list[MetricSourceMapping]:
        with self._lock:
            return list(self._bindings)

    def list_metric_ids(self) -> list[str]:
        with self._lock:
            return sorted(self._by_metric)

    def bindings_for_metric(
        self, metric_id: str, *, geography: str | None = None
    ) -> list[MetricSourceMapping]:
        with self._lock:
            bindings = list(self._by_metric.get(metric_id, []))
        if geography is None:
            return bindings
        return [binding for binding in bindings if binding.matches_geography(geography)]

    def search(
        self,
        metric_query: str,
        *,
        geography: str | None = None,
        limit: int = 50,
    ) -> list[MetricSourceMapping]:
        query = metric_query.strip().lower()
        if not query:
            return []

        result: list[MetricSourceMapping] = []
        seen: set[tuple[str, str, str]] = set()

        def _append(bindings: Iterable[MetricSourceMapping]) -> None:
            for binding in bindings:
                key = (binding.metric_id, binding.connector_id, binding.dataset_id)
                if key in seen:
                    continue
                if geography is not None and not binding.matches_geography(geography):
                    continue
                seen.add(key)
                result.append(binding)
                if len(result) >= limit:
                    return

        # Exact metric ID.
        _append(self.bindings_for_metric(query, geography=geography))
        if len(result) >= limit:
            return result[:limit]

        # Wildcard metric matches.
        for metric_id in self.list_metric_ids():
            if fnmatchcase(metric_id.lower(), query):
                _append(self.bindings_for_metric(metric_id, geography=geography))
            if len(result) >= limit:
                return result[:limit]

        # Alias/tag substring fallback.
        for binding in self.all_bindings():
            if query in binding.metric_id.lower():
                _append([binding])
                if len(result) >= limit:
                    return result[:limit]
                continue
            searchable = " ".join([*binding.aliases, *binding.tags]).lower()
            if query in searchable:
                _append([binding])
            if len(result) >= limit:
                return result[:limit]

        return result[:limit]

    def upsert(self, binding: MetricSourceMapping) -> None:
        """Insert or replace a binding in memory."""
        key = (binding.metric_id, binding.connector_id, binding.dataset_id)
        with self._lock:
            retained = [
                item
                for item in self._bindings
                if (item.metric_id, item.connector_id, item.dataset_id) != key
            ]
            retained.append(binding)
            self._bindings = sorted(
                retained,
                key=lambda item: (
                    item.metric_id,
                    item.priority,
                    -item.trust,
                    item.connector_id,
                    item.dataset_id,
                ),
            )
            by_metric: dict[str, list[MetricSourceMapping]] = {}
            for item in self._bindings:
                by_metric.setdefault(item.metric_id, []).append(item)
            self._by_metric = by_metric

    def persist(self) -> None:
        """Persist in-memory registry to JSON file."""
        with self._lock:
            payload = SourceBindingCollection(bindings=list(self._bindings)).model_dump(mode="json")
        encoded = json.dumps(payload, ensure_ascii=True, indent=2, sort_keys=True) + "\n"
        self.bindings_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(self.bindings_path, encoded)
        with self._lock:
            self._raw_size_bytes = len(encoded.encode("utf-8"))

    def stats(self) -> dict[str, int]:
        with self._lock:
            sources = {item.connector_id for item in self._bindings}
            return {
                "docs_total": len(self._bindings),
                "size_bytes": self._raw_size_bytes,
                "indexed_sources": len(sources),
            }
