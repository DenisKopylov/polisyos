"""CAS-backed persistence for entity-resolution candidates and overrides."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from polisyos.core.artifacts import ensure_ir_artifact_store as _ensure_ir_artifact_store
from polisyos.core.artifacts.manifest import ArtifactRef, SchemaInfo
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.canon import CanonSpec
from polisyos.fabric.io.atomic import append_text_locked, file_lock
from polisyos.ir.artifacts.io import get_json_artifact

if TYPE_CHECKING:
    from polisyos.ir import ArtifactSelector

from .models import (
    EntityMatchBatch,
    EntityMatchCandidate,
    EntityOverrideAuditRecord,
    EntityOverrideEnvelope,
)

_MATCH_BATCH_KIND = "fabric.entity_resolution.candidate_batch"
_MATCH_OVERRIDE_KIND = "fabric.entity_resolution.override"
_MATCH_BATCH_SCHEMA = SchemaInfo(name="polisyos.fabric.EntityMatchBatch", version="1.0")
_MATCH_OVERRIDE_SCHEMA = SchemaInfo(name="polisyos.fabric.EntityMatchOverride", version="1.0")
_SCOPED_BATCH_SCHEMA = SchemaInfo(name=_MATCH_BATCH_SCHEMA.name, version="1.1")
_SCOPED_OVERRIDE_SCHEMA = SchemaInfo(name=_MATCH_OVERRIDE_SCHEMA.name, version="1.1")
_EXTENDED_BATCH_SCHEMA = SchemaInfo(name=_MATCH_BATCH_SCHEMA.name, version="1.2")
_EXTENDED_OVERRIDE_SCHEMA = SchemaInfo(name=_MATCH_OVERRIDE_SCHEMA.name, version="1.2")
_OVERRIDE_INDEX_NAME = "entity_resolution_overrides.jsonl"
_OVERRIDE_LOCK_NAME = "entity_resolution_overrides.lock"


def _require_entity_resolution_manifest(
    store: FileSystemCAS,
    selector: ArtifactSelector,
    *,
    kind: str,
    schema: SchemaInfo,
    scoped_schema: SchemaInfo | None = None,
    extended_schema: SchemaInfo | None = None,
) -> SchemaInfo:
    """Require a selected CAS view to match the entity-resolution producer ABI."""
    ir_store = _ensure_ir_artifact_store(store)
    manifest = ir_store.get_manifest(selector)
    actual_schema = getattr(manifest, "artifact_schema", None)
    accepted_versions = {schema.version}
    if scoped_schema is not None:
        accepted_versions.add(scoped_schema.version)
    if extended_schema is not None:
        accepted_versions.add(extended_schema.version)
    if (
        getattr(manifest, "kind", None) != kind
        or getattr(manifest, "media_type", None) != "application/json"
        or actual_schema is None
        or getattr(actual_schema, "name", None) != schema.name
        or actual_schema.version not in accepted_versions
    ):
        raise ValueError("Entity resolution artifact manifest is incompatible")
    return actual_schema


def _scoped(candidate: EntityMatchCandidate) -> bool:
    """Require both originals on every v2 result, including rejected overrides."""
    from .resolver import WeightedEntityMatchResolver

    left, right = candidate.left_record, candidate.right_record
    if left is None and right is None and candidate.method != WeightedEntityMatchResolver().method:
        return False
    if left is None or right is None:
        raise ValueError("Scoped entity match requires both source records")
    if (
        candidate.left_source != left.source
        or candidate.right_source != right.source
        or candidate.left_entity_id != left.entity_id
        or candidate.right_entity_id != right.entity_id
        or left.scope_id == right.scope_id
        or candidate.match_id
        != EntityMatchCandidate.build_scoped_match_id(
            left.scope_id, right.scope_id, method=candidate.method
        )
    ):
        raise ValueError("Entity match is not bound to its source records")
    return True


def _extended(candidate: EntityMatchCandidate) -> bool:
    """Return whether a candidate uses typed name or conflict evidence."""
    return (
        candidate.resolution_status == "conflict"
        or bool(candidate.left_name_normalizations)
        or bool(candidate.right_name_normalizations)
    )


def _override_schema(candidate: EntityMatchCandidate) -> SchemaInfo:
    if not _scoped(candidate):
        return _MATCH_OVERRIDE_SCHEMA
    return _EXTENDED_OVERRIDE_SCHEMA if _extended(candidate) else _SCOPED_OVERRIDE_SCHEMA


def _batch_schema(batch: EntityMatchBatch) -> SchemaInfo:
    if any(c.method != batch.method for c in batch.candidates):
        raise ValueError("Entity match method differs from batch method")
    kinds = {_scoped(c) for c in batch.candidates}
    if len(kinds) > 1 or len({c.match_id for c in batch.candidates}) != len(batch.candidates):
        raise ValueError("Mixed or duplicate entity matches")
    if True not in kinds:
        return _MATCH_BATCH_SCHEMA
    if any(_extended(item) for item in batch.candidates):
        return _EXTENDED_BATCH_SCHEMA
    return _SCOPED_BATCH_SCHEMA


def _selected_ref_fields(ref: ArtifactRef) -> dict[str, str]:
    """Project the exact selected artifact view into the append-only audit index."""
    kind = ref.kind
    media_type = ref.media_type
    profile = ref.manifest_profile_sha256
    if not kind or not media_type or not profile:
        raise ValueError("Entity resolution write did not return a complete selected artifact view")
    return {
        "artifact_id": str(ref.artifact_id),
        "kind": kind,
        "media_type": media_type,
        "manifest_profile_sha256": profile,
    }


class EntityMatchStore:
    """Persist candidate matches and operator overrides through CAS."""

    def __init__(self, store: FileSystemCAS) -> None:
        self._store = store

    def persist_candidates(
        self,
        candidates: list[EntityMatchCandidate],
        *,
        method: str,
        metadata: dict[str, str] | None = None,
    ) -> ArtifactRef:
        batch = EntityMatchBatch(
            candidates=candidates,
            method=method,
            metadata=metadata or {},
        )
        return self._store.put_json(
            batch.model_dump(mode="json"),
            opts=PutOptions(
                kind=_MATCH_BATCH_KIND,
                media_type="application/json",
                schema=_batch_schema(batch),
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )

    def load_candidates(self, artifact_id: ArtifactSelector) -> EntityMatchBatch:
        schema = _require_entity_resolution_manifest(
            self._store,
            artifact_id,
            kind=_MATCH_BATCH_KIND,
            schema=_MATCH_BATCH_SCHEMA,
            scoped_schema=_SCOPED_BATCH_SCHEMA,
            extended_schema=_EXTENDED_BATCH_SCHEMA,
        )
        payload = get_json_artifact(_ensure_ir_artifact_store(self._store), artifact_id)
        batch = EntityMatchBatch.model_validate(payload)
        if schema.version != _batch_schema(batch).version:
            raise ValueError("Entity batch and selected schema disagree")
        return batch

    def persist_override(
        self,
        candidate: EntityMatchCandidate,
        *,
        status: Literal["accepted", "rejected"],
        actor: str = "",
        reason: str = "",
        provenance_ref: str | None = None,
        merge_governance_ref: str | None = None,
        canonical_write: bool = False,
    ) -> ArtifactRef:
        """Persist an override without mutating canonical facts.

        Accepted overrides require merge-governance evidence before they can be
        used by any later canonical-write workflow. Rejections remain reversible
        but still require actor and reason for auditability.
        """

        if not actor.strip():
            raise ValueError("entity override requires actor")
        if not reason.strip():
            raise ValueError("entity override requires reason")
        if status == "accepted" or canonical_write:
            if not provenance_ref:
                raise ValueError("accepted entity override requires provenance_ref")
            if not merge_governance_ref:
                raise ValueError("accepted entity override requires merge_governance_ref")
        updated = candidate.model_copy(
            update={
                "override_status": status,
                "override_provenance_ref": provenance_ref,
                "merge_governance_ref": merge_governance_ref,
            }
        )
        audit = EntityOverrideAuditRecord(
            override_id=f"entity_override_{uuid.uuid4().hex}",
            match_id=candidate.match_id,
            status=status,
            actor=actor,
            reason=reason,
            provenance_ref=provenance_ref,
            merge_governance_ref=merge_governance_ref,
            canonical_write=canonical_write,
            previous_status=candidate.override_status,
        )
        envelope = EntityOverrideEnvelope(candidate=updated, audit=audit)
        ref = self._store.put_json(
            envelope.model_dump(mode="json"),
            opts=PutOptions(
                kind=_MATCH_OVERRIDE_KIND,
                media_type="application/json",
                schema=_override_schema(candidate),
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
        append_text_locked(
            _override_index_path(self._store),
            json.dumps(
                {
                    **_selected_ref_fields(ref),
                    "override_id": audit.override_id,
                    "match_id": audit.match_id,
                    "status": audit.status,
                    "actor": audit.actor,
                    "created_at": audit.created_at.isoformat(),
                },
                sort_keys=True,
            )
            + "\n",
            lock_path=_override_lock_path(self._store),
        )
        return ref

    def load_override(self, artifact_id: ArtifactSelector) -> EntityOverrideEnvelope:
        schema = _require_entity_resolution_manifest(
            self._store,
            artifact_id,
            kind=_MATCH_OVERRIDE_KIND,
            schema=_MATCH_OVERRIDE_SCHEMA,
            scoped_schema=_SCOPED_OVERRIDE_SCHEMA,
            extended_schema=_EXTENDED_OVERRIDE_SCHEMA,
        )
        payload = get_json_artifact(_ensure_ir_artifact_store(self._store), artifact_id)
        envelope = EntityOverrideEnvelope.model_validate(payload)
        if _override_schema(envelope.candidate).version != schema.version:
            raise ValueError("Entity override and selected schema disagree")
        return envelope

    def list_override_audit(self) -> list[tuple[str, EntityOverrideAuditRecord]]:
        """Return the history sorted by observation time for existing audit displays."""
        return sorted(self._audit_in_append_order(), key=lambda item: (item[1].created_at, item[0]))

    def latest_override(self, match_id: str) -> tuple[str, EntityOverrideAuditRecord] | None:
        """Read the last appended review for a match, independent of client timestamps."""
        return next(
            (
                item
                for item in reversed(self._audit_in_append_order())
                if item[1].match_id == match_id
            ),
            None,
        )

    def _audit_in_append_order(self) -> list[tuple[str, EntityOverrideAuditRecord]]:
        index_path = _override_index_path(self._store)
        if not index_path.exists():
            return []
        rows: list[tuple[str, EntityOverrideAuditRecord]] = []
        with (
            file_lock(_override_lock_path(self._store)),
            index_path.open(
                "r",
                encoding="utf-8",
            ) as handle,
        ):
            for line in handle:
                raw = line.strip()
                if not raw:
                    continue
                record = json.loads(raw)
                artifact_id = str(record["artifact_id"])
                view_fields = {"kind", "media_type", "manifest_profile_sha256"}
                present_view_fields = view_fields & set(record)
                if present_view_fields and present_view_fields != view_fields:
                    raise ValueError("Entity override history contains an incomplete artifact view")
                selector = (
                    {
                        "artifact_id": artifact_id,
                        "kind": record["kind"],
                        "media_type": record["media_type"],
                        "manifest_profile_sha256": record["manifest_profile_sha256"],
                    }
                    if present_view_fields
                    else artifact_id
                )
                rows.append((artifact_id, self.load_override(selector).audit))
        return rows


def _override_index_path(store: FileSystemCAS) -> Path:
    return Path(store.root) / "entity_resolution" / _OVERRIDE_INDEX_NAME


def _override_lock_path(store: FileSystemCAS) -> Path:
    return Path(store.root) / "entity_resolution" / _OVERRIDE_LOCK_NAME


__all__ = ["EntityMatchStore"]
