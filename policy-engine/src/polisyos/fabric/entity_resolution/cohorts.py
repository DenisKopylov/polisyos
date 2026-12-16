"""Reconcile dated source notices for synthetic cohorts without changing canonical facts."""

from __future__ import annotations

import hashlib
import json
from datetime import date
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field

from polisyos.core.artifacts import ensure_ir_artifact_store
from polisyos.core.artifacts.manifest import ArtifactRef, SchemaInfo
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.ir.artifacts.io import get_json_artifact

from .models import EntityMatchCandidate, EntityRecord
from .resolver import ProbabilisticEntityResolver
from .store import EntityMatchStore, _require_entity_resolution_manifest, _selected_ref_fields

if TYPE_CHECKING:
    from collections.abc import Sequence

_KIND = "fabric.entity_resolution.simulation_source"
_SCHEMA = SchemaInfo(name="polisyos.fabric.SimulationSource", version="1.0")


class AdministrativeChange(BaseModel):
    """One side of a directed synthetic consolidation, effective on the stated day."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    role: Literal["predecessor", "successor"]
    counterpart_scope_id: str = Field(min_length=1)
    effective_from: date
    counterpart_territory: str | None = Field(default=None, min_length=1)


class SimulationSource(BaseModel):
    """The source observation and its own optional transition notice."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    record: EntityRecord
    change: AdministrativeChange | None = None


class SimulationCohorts(BaseModel):
    """Auditable grouping for this calculation only, with the unchanged source keys."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    groups: dict[str, str]
    as_of: date
    match_id: str
    source_refs: tuple[ArtifactRef, ...]
    batch_ref: ArtifactRef
    override_ref: ArtifactRef | None
    reason: str
    rule_version: Literal["reciprocal_simulation_v1"] = "reciprocal_simulation_v1"
    authoritative_for: tuple[()] = ()
    may_not_use_for: tuple[
        Literal["canonical_merge"], Literal["beneficiary_selection"], Literal["publication"]
    ] = ("canonical_merge", "beneficiary_selection", "publication")


def persist_simulation_source(store: FileSystemCAS, source: SimulationSource) -> ArtifactRef:
    """Persist the complete source independently of scoring and operator review."""
    return store.put_json(
        source.model_dump(mode="json"),
        opts=PutOptions(kind=_KIND, media_type="application/json", schema=_SCHEMA),
        return_selected_profile=True,
    )


def simulation_basis_ref(batch_ref: ArtifactRef, first: ArtifactRef, second: ArtifactRef) -> str:
    """Bind the operator's review to the selected batch and the two selected inputs."""
    views = sorted(
        (_selected_ref_fields(first), _selected_ref_fields(second)), key=lambda v: v["artifact_id"]
    )
    message = json.dumps(
        ["reciprocal_simulation_v1", _selected_ref_fields(batch_ref), views],
        sort_keys=True,
        separators=(",", ":"),
    )
    return "sha256:" + hashlib.sha256(message.encode()).hexdigest()


def _read_sources(
    store: FileSystemCAS, refs: Sequence[ArtifactRef]
) -> dict[str, tuple[SimulationSource, ArtifactRef]]:
    sources: dict[str, tuple[SimulationSource, ArtifactRef]] = {}
    for ref in refs:
        _selected_ref_fields(ref)
        _require_entity_resolution_manifest(store, ref, kind=_KIND, schema=_SCHEMA)
        payload = get_json_artifact(ensure_ir_artifact_store(store), ref)
        source = SimulationSource.model_validate(payload)
        key = source.record.scope_id
        if key in sources:
            raise ValueError("Ambiguous simulation source scope")
        sources[key] = (source, ref)
    if not sources:
        raise ValueError("Missing simulation sources")
    return sources


def _reviewed(
    store: EntityMatchStore,
    candidate: EntityMatchCandidate,
    batch_ref: ArtifactRef,
    first: ArtifactRef,
    second: ArtifactRef,
    override_ref: ArtifactRef,
) -> bool:
    _selected_ref_fields(override_ref)
    override = store.load_override(override_ref)
    audit = override.audit
    basis = simulation_basis_ref(batch_ref, first, second)
    return (
        store.latest_override(candidate.match_id) == (str(override_ref.artifact_id), audit)
        and audit.match_id == candidate.match_id
        and audit.status == "accepted"
        and audit.previous_status == "candidate"
        and not audit.canonical_write
        and bool(audit.actor.strip() and audit.reason.strip())
        and audit.provenance_ref == str(batch_ref.artifact_id)
        and audit.merge_governance_ref == basis
        and override.candidate
        == candidate.model_copy(
            update={
                "override_status": "accepted",
                "override_provenance_ref": audit.provenance_ref,
                "merge_governance_ref": basis,
            }
        )
    )


def resolve_simulation_cohorts(
    *,
    store: FileSystemCAS,
    source_refs: Sequence[ArtifactRef],
    batch_ref: ArtifactRef,
    match_id: str,
    override_ref: ArtifactRef | None,
    as_of: date,
) -> SimulationCohorts:
    """Reopen one proposed change and group only the reciprocally identified pair.

    The two source notices are scenario inputs. Reconciliation establishes agreement
    inside the synthetic world, never the authenticity of an institutional act.
    """
    if type(as_of) is not date:
        raise ValueError("Expected a calendar day for simulation cohort resolution")
    sources = _read_sources(store, source_refs)
    groups = {key: key for key in sources}

    def result(reason: str) -> SimulationCohorts:
        return SimulationCohorts(
            groups=groups,
            as_of=as_of,
            match_id=match_id,
            source_refs=tuple(source_refs),
            batch_ref=batch_ref,
            override_ref=override_ref,
            reason=reason,
        )

    _selected_ref_fields(batch_ref)
    matches = EntityMatchStore(store)
    batch = matches.load_candidates(batch_ref)
    candidate = next((c for c in batch.candidates if c.match_id == match_id), None)
    resolver = ProbabilisticEntityResolver()
    if (
        candidate is None
        or batch.method != resolver.method
        or candidate.override_status != "candidate"
    ):
        return result("scoped_candidate_missing")
    left, right = candidate.left_record, candidate.right_record
    if (
        left is None
        or right is None
        or left.scope_id not in sources
        or right.scope_id not in sources
    ):
        return result("source_scope_changed")
    a, first = sources[left.scope_id]
    b, second = sources[right.scope_id]
    if a.record != left or b.record != right:
        return result("source_record_changed")
    replay = resolver.resolve([left, right], min_confidence=0)
    if (
        len(replay) != 1
        or replay[0].model_copy(update={"created_at": candidate.created_at}) != candidate
    ):
        return result("candidate_replay_failed")
    if (
        left.source.strip() == right.source.strip()
        or (left.provenance_ref or "").strip() == (right.provenance_ref or "").strip()
        or any(
            not (
                all(
                    value and value.strip() == value
                    for value in (
                        r.source,
                        r.entity_id,
                        r.namespace,
                        r.territory,
                        r.provenance_ref,
                    )
                )
                and r.valid_from
                and r.valid_until
            )
            for r in (left, right)
        )
    ):
        return result("source_scope_unconfirmed")
    ca, cb = a.change, b.change
    if (
        ca is None
        or cb is None
        or ca.role == cb.role
        or ca.counterpart_scope_id != right.scope_id
        or cb.counterpart_scope_id != left.scope_id
        or ca.effective_from != cb.effective_from
    ):
        return result("reciprocal_change_missing")
    # A boundary crossing must be declared by both sides, even when the codes match.
    if (
        left.territory != right.territory
        or ca.counterpart_territory is not None
        or cb.counterpart_territory is not None
    ) and (
        ca.counterpart_territory != right.territory or cb.counterpart_territory != left.territory
    ):
        return result("territory_transition_unconfirmed")
    if any(
        r.valid_from is None
        or r.valid_until is None
        or not (r.valid_from <= ca.effective_from <= as_of <= r.valid_until)
        for r in (left, right)
    ):
        return result("outside_change_window")
    if override_ref is None or not _reviewed(
        matches, candidate, batch_ref, first, second, override_ref
    ):
        return result("current_review_missing")
    successor = left if ca.role == "successor" else right
    groups[left.scope_id] = groups[right.scope_id] = successor.scope_id
    return result("reciprocal_change_in_simulation")
