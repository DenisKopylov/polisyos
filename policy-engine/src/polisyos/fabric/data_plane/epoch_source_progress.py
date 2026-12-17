"""Read a complete selected source-cut chain from the Fabric epoch frontier.

The reader composes the conditional partition owner with its persisted CAP
witnesses. It returns historical, finite-source evidence only; it does not
reconcile the live transport or establish provider currentness.
"""

from __future__ import annotations

import hashlib
import json
import re
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import ArtifactRef, CoreJSONArtifactStore
from polisyos.core.canon import CanonSpec, to_canonical_bytes
from polisyos.fabric.ingestion.partition_capture import (
    read_verified_partition_capture,
    resolve_partition_capture_access_scope,
)
from polisyos.fabric.ingestion.source_progress import load_source_progress_witness
from polisyos.fabric.storage.tenant_cas import TenantSidecarScope

if TYPE_CHECKING:
    from polisyos.fabric.data_plane.cursor_store import CursorStore
    from polisyos.fabric.ingestion.source_progress import ReconciledSourceFrame

_CANON = CanonSpec(forbid_floats=False)
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_RAW_SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")


class SourceCutFrontierError(ValueError):
    """Raised when selected source-cut history cannot be resolved exactly."""


class SourceCutProgressMember(BaseModel):
    """One selected commit and the exact owner rows it advances."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    commit_ref: ArtifactRef
    progress_ref: ArtifactRef
    capture_ref: ArtifactRef
    witness_ref: ArtifactRef
    expected_prior_ref: ArtifactRef | None = None
    plan_id: str = Field(min_length=1)
    partition_id: str = Field(min_length=1)
    connector_id: str = Field(min_length=1)
    dataset_id: str = Field(min_length=1)
    partition_key: str = Field(min_length=1)
    tenant_id: str | None = None
    cell_id: str | None = None
    actor_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None = None
    capture_scope_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    admission_scope: Literal["finite_source_fixture"] = "finite_source_fixture"
    predicate_class: Literal["recomputed"] = "recomputed"
    production_currentness: Literal["not_established"] = "not_established"
    source_versions: tuple[str, ...] = Field(min_length=1)
    source_cursor: str = Field(min_length=1)
    cardinality: int = Field(ge=1)
    source_history_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    source_cut_sha256s: tuple[Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")], ...] = Field(
        min_length=1
    )
    source_contract_id: str = Field(min_length=1)
    source_contract_version: str = Field(min_length=1)
    source_contract_content_hash: Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
    schema_id: str = Field(min_length=1)
    schema_version: str = Field(min_length=1)
    schema_content_hash: Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
    event_fields: tuple[str, ...] = Field(min_length=1)
    version_fields: tuple[str, ...] = Field(min_length=1)
    version_strategy: str = Field(min_length=1)
    recorded_at: AwareDatetime
    raw_jsonl_row_sha256s: tuple[Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")], ...] = Field(
        min_length=1
    )
    raw_representation_sha256s: tuple[
        Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")], ...
    ] = Field(min_length=1)
    committed_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def _one_row_per_source_boundary(self) -> SourceCutProgressMember:
        row_count = len(self.source_versions)
        if not (
            self.cardinality
            == row_count
            == len(self.source_cut_sha256s)
            == len(self.raw_jsonl_row_sha256s)
            == len(self.raw_representation_sha256s)
        ):
            raise ValueError("source cut row/version denominator differs")
        if self.source_cursor != self.source_versions[-1]:
            raise ValueError("source cursor is not the latest owner version")
        return self


def _duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """Reject ambiguous JSON objects before canonical row comparison."""

    result: dict[str, object] = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("JSONL source row contains a duplicate key")
        result[name] = value
    return result


def _canonical_row(row: dict[str, object]) -> bytes:
    return to_canonical_bytes(row, _CANON)


def _source_key(row: dict[str, object], fields: tuple[str, ...]) -> bytes:
    values: list[str | int] = []
    for name in fields:
        value = row.get(name)
        if type(value) not in {str, int} or value == "":
            raise SourceCutFrontierError("source owner event/version key is invalid")
        values.append(value)
    return to_canonical_bytes(values, _CANON)


def _require_row_addressable_history(frame: ReconciledSourceFrame) -> None:
    """Require the selected profile's single ordered record per source cut."""

    extension = frame.extension
    if extension.transport_kind != "jsonl_file":
        raise SourceCutFrontierError("source profile is not row-addressable JSONL")
    if len(extension.version_fields) != 1:
        raise SourceCutFrontierError("source boundary requires one bound version field")
    schema = extension.bind(frame.reader.source_contract)
    if "representation_bytes_sha256" not in schema.field_names():
        raise SourceCutFrontierError("source schema omits document representation digest")

    roles = extension.event_fields + extension.version_fields
    previous_rows: tuple[dict[str, object], ...] = ()
    for index, snapshot in enumerate(frame.snapshots):
        rows = tuple(dict(row) for row in snapshot.rows)
        if len(rows) != index + 1 or rows[:index] != previous_rows:
            raise SourceCutFrontierError(
                "source history is not one ordered row per source boundary"
            )
        for row in rows:
            _source_key(row, roles)
        added = rows[-1]
        if added.get(extension.version_fields[0]) != snapshot.version.value:
            raise SourceCutFrontierError("source row version differs from its owner boundary")
        previous_rows = rows


def _resolve_jsonl_rows(
    frame: ReconciledSourceFrame,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Compare the whole physical JSONL in order and retain both row digests."""

    _require_row_addressable_history(frame)
    raw = frame.transport_bytes
    if raw is None:
        raise SourceCutFrontierError("selected source witness lacks JSONL transport bytes")
    physical: list[tuple[bytes, dict[str, object]]] = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line, object_pairs_hook=_duplicate_keys)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            raise SourceCutFrontierError("selected JSONL source row is invalid") from exc
        if not isinstance(row, dict):
            raise SourceCutFrontierError("selected JSONL source row is not an object")
        physical.append((line, row))

    owner_rows = tuple(dict(row) for row in frame.current.rows)
    if len(physical) != len(owner_rows):
        raise SourceCutFrontierError("JSONL row denominator differs from source owner rows")
    row_digests: list[str] = []
    representation_digests: list[str] = []
    for (raw_line, actual), owner in zip(physical, owner_rows, strict=True):
        if _canonical_row(actual) != _canonical_row(owner):
            raise SourceCutFrontierError("JSONL rows differ from exact source owner rows")
        representation_digest = owner.get("representation_bytes_sha256")
        if not isinstance(representation_digest, str) or not _RAW_SHA256.fullmatch(
            representation_digest
        ):
            raise SourceCutFrontierError("source owner document representation digest is invalid")
        row_digests.append(hashlib.sha256(raw_line).hexdigest())
        representation_digests.append(representation_digest)
    return tuple(row_digests), tuple(representation_digests)


def _same_cas_root(
    cursors: CursorStore, store: CoreJSONArtifactStore, scope: tuple[str | None, str | None]
) -> bool:
    """Bind the artifact reader and the exact active cell's index to one tenant root."""

    cursor_store_backend = getattr(cursors, "_store", None)
    cursor_index_root = getattr(cursors, "_index_root", None)
    store_root = getattr(store, "root", None)
    backend_root = getattr(cursor_store_backend, "root", None)
    if cursor_store_backend is None:
        return False
    if cursor_store_backend is not store:
        if backend_root is None or store_root is None:
            return False
        if Path(backend_root).resolve() != Path(store_root).resolve():
            return False
    tenant_id, cell_id = scope
    if tenant_id is not None:
        if store_root is None or cursor_index_root is None:
            return False
        try:
            expected = TenantSidecarScope.for_pre_scoped_store_root(
                Path(store_root), tenant_id, cell_id=cell_id
            ).cursor_index_root
        except ValueError:
            return False
        if Path(cursor_index_root).absolute() != expected.absolute():
            return False
    elif cell_id is not None or (
        store_root is not None
        and cursor_index_root is not None
        and Path(store_root).resolve() != Path(cursor_index_root).resolve()
    ):
        return False
    return cursor_store_backend is store or backend_root is not None


def _member_for_ref(
    cursors: CursorStore,
    store: CoreJSONArtifactStore,
    commit_ref: ArtifactRef,
    *,
    plan_id: str,
    partition_id: str,
    expected_scope_sha256: str,
    active_scope: tuple[str | None, str | None],
) -> SourceCutProgressMember:
    """Resolve every artifact edge for one exact published commit."""

    receipt, progress = cursors._read_partition_commit(commit_ref)
    attempt = receipt.attempt
    if (attempt.plan_id, attempt.partition_id) != (plan_id, partition_id):
        raise SourceCutFrontierError("partition commit identity differs from requested frontier")
    if (attempt.tenant_id, attempt.cell_id) != active_scope:
        raise SourceCutFrontierError("partition commit access scope differs from current scope")
    if attempt.capture_scope_sha256 != expected_scope_sha256:
        raise SourceCutFrontierError("partition commit capture scope differs from expected scope")

    capture = read_verified_partition_capture(store, receipt.capture_ref)
    if (
        capture.attempt_id != attempt.attempt_id
        or capture.actor_sha256 != attempt.actor_sha256
        or capture.scope_sha256 != expected_scope_sha256
        or (capture.tenant_id, capture.cell_id) != active_scope
        or (capture.connector_id, capture.dataset_id, capture.partition_key)
        != (progress.connector_id, progress.dataset_id, progress.partition_key)
        or capture.source_versions[-1] != progress.source_cursor
        or capture.cardinality != progress.cardinality
    ):
        raise SourceCutFrontierError("CAP capture does not match its selected source progress")

    frame = load_source_progress_witness(store, capture.witness_ref)
    row_sha256s, representation_sha256s = _resolve_jsonl_rows(frame)
    if tuple(
        snapshot.version.value for snapshot in frame.snapshots
    ) != capture.source_versions or tuple(capture.source_cut_hashes) != tuple(
        hashlib.sha256(_canonical_row(dict(snapshot))).hexdigest()
        for snapshot in frame.fixture_payload["snapshots"]
    ):
        raise SourceCutFrontierError("source witness history differs from the selected capture")

    extension = frame.extension
    contract = frame.reader.source_contract
    member = SourceCutProgressMember(
        commit_ref=commit_ref,
        progress_ref=receipt.progress_ref,
        capture_ref=receipt.capture_ref,
        witness_ref=capture.witness_ref,
        expected_prior_ref=attempt.expected_prior_ref,
        plan_id=progress.plan_id,
        partition_id=progress.partition_id,
        connector_id=progress.connector_id,
        dataset_id=progress.dataset_id,
        partition_key=progress.partition_key,
        tenant_id=attempt.tenant_id,
        cell_id=attempt.cell_id,
        actor_sha256=attempt.actor_sha256,
        capture_scope_sha256=attempt.capture_scope_sha256,
        source_versions=capture.source_versions,
        source_cursor=progress.source_cursor,
        cardinality=progress.cardinality,
        source_history_sha256=capture.source_history_sha256,
        source_cut_sha256s=capture.source_cut_hashes,
        source_contract_id=contract.id,
        source_contract_version=contract.version,
        source_contract_content_hash=extension.source_contract_content_hash,
        schema_id=extension.schema_id,
        schema_version=extension.schema_version_bound,
        schema_content_hash=extension.schema_content_hash,
        event_fields=extension.event_fields,
        version_fields=extension.version_fields,
        version_strategy=extension.version_strategy,
        recorded_at=progress.recorded_at,
        raw_jsonl_row_sha256s=row_sha256s,
        raw_representation_sha256s=representation_sha256s,
        committed_at=receipt.committed_at,
    )
    return member


def read_source_cut_frontier(
    cursors: CursorStore,
    store: CoreJSONArtifactStore,
    *,
    plan_id: str,
    partition_id: str,
    expected_scope_sha256: str,
) -> tuple[SourceCutProgressMember, ...]:
    """Read the complete currently published source-cut chain, oldest first.

    Each selected commit is resolved through CursorStore, and every retained
    CAP witness is independently loaded and compared to its complete JSONL
    source-owner rows. The current transport is never reopened.

    Args:
        cursors: Authoritative partition frontier owner.
        store: Core CAS used by that same frontier.
        plan_id: Exact plan identity in the selected partition chain.
        partition_id: Exact source partition identity.
        expected_scope_sha256: Pinned source contract/transport scope digest.

    Returns:
        The published chain in oldest-to-current order, or an empty tuple when
        no committed source frontier exists.

    Raises:
        SourceCutFrontierError: Selected history, scope, root or row content is
            incomplete or differs from its bound source-owner evidence.
    """

    if not plan_id or not partition_id:
        raise SourceCutFrontierError("partition frontier identity must be nonempty")
    if not _SHA256.fullmatch(expected_scope_sha256):
        raise SourceCutFrontierError("expected source scope digest is invalid")
    try:
        active_scope = resolve_partition_capture_access_scope()
        if not _same_cas_root(cursors, store, active_scope):
            raise SourceCutFrontierError(
                "cursor frontier and source evidence must use the same CAS root and cell"
            )
        head_ref = cursors.find_partition_frontier(plan_id, partition_id)
        if head_ref is None:
            return ()
        # Establish that the exact indexed head is still a published selected
        # commit before following its predecessor chain.
        cursors.load_partition_commit(head_ref)

        descending: list[SourceCutProgressMember] = []
        seen: set[tuple[str, str | None]] = set()
        current_ref: ArtifactRef | None = head_ref
        while current_ref is not None:
            identity = (str(current_ref.artifact_id), current_ref.manifest_profile_sha256)
            if identity in seen:
                raise SourceCutFrontierError("partition predecessor chain contains a cycle")
            seen.add(identity)
            member = _member_for_ref(
                cursors,
                store,
                current_ref,
                plan_id=plan_id,
                partition_id=partition_id,
                expected_scope_sha256=expected_scope_sha256,
                active_scope=active_scope,
            )
            descending.append(member)
            current_ref = member.expected_prior_ref

        members = tuple(reversed(descending))
        for index, member in enumerate(members):
            expected_predecessor = members[index - 1].commit_ref if index else None
            if member.expected_prior_ref != expected_predecessor:
                raise SourceCutFrontierError(
                    "published source-cut predecessor/child link is missing"
                )
        for prior, current in pairwise(members):
            if (
                current.source_versions[: len(prior.source_versions)] != prior.source_versions
                or len(current.source_versions) <= len(prior.source_versions)
                or current.source_cut_sha256s[: len(prior.source_cut_sha256s)]
                != prior.source_cut_sha256s
                or current.raw_jsonl_row_sha256s[: len(prior.raw_jsonl_row_sha256s)]
                != prior.raw_jsonl_row_sha256s
                or current.raw_representation_sha256s[: len(prior.raw_representation_sha256s)]
                != prior.raw_representation_sha256s
                or current.capture_scope_sha256 != prior.capture_scope_sha256
                or (
                    current.tenant_id,
                    current.cell_id,
                    current.connector_id,
                    current.dataset_id,
                    current.partition_key,
                    current.source_contract_id,
                    current.source_contract_version,
                    current.source_contract_content_hash,
                    current.schema_id,
                    current.schema_version,
                    current.schema_content_hash,
                    current.event_fields,
                    current.version_fields,
                    current.version_strategy,
                )
                != (
                    prior.tenant_id,
                    prior.cell_id,
                    prior.connector_id,
                    prior.dataset_id,
                    prior.partition_key,
                    prior.source_contract_id,
                    prior.source_contract_version,
                    prior.source_contract_content_hash,
                    prior.schema_id,
                    prior.schema_version,
                    prior.schema_content_hash,
                    prior.event_fields,
                    prior.version_fields,
                    prior.version_strategy,
                )
            ):
                raise SourceCutFrontierError("selected source cuts are not strict owner prefixes")
        if cursors.find_partition_frontier(plan_id, partition_id) != head_ref:
            raise SourceCutFrontierError("source frontier advanced during historical read")
        return members
    except SourceCutFrontierError:
        raise
    except (LookupError, OSError, TypeError, ValueError) as exc:
        raise SourceCutFrontierError(
            "selected source-cut frontier evidence is unavailable"
        ) from exc


__all__ = [
    "SourceCutFrontierError",
    "SourceCutProgressMember",
    "read_source_cut_frontier",
]
