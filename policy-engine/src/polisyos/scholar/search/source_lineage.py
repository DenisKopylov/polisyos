"""Typed, content-bound projection of candidate source relationships."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.core.canon import CanonSpec, content_hash, to_canonical_bytes
from polisyos.scholar.search.models import WebEvidenceBundle

if TYPE_CHECKING:
    from collections.abc import Mapping

    from polisyos.core.artifacts import ArtifactStore


class ScholarCandidateSourceLineageRecord(BaseModel):
    """One selected candidate relationship with its exact claim bindings."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    relation_id: str = Field(min_length=1)
    source_id: str = Field(min_length=1)
    target_source_id: str = Field(min_length=1)
    relation_type: Literal[
        "official_record_of",
        "author_statement_about",
        "quotes",
        "summarizes",
        "reposts",
        "preprint_version_of",
        "correction_of",
        "supersedes",
    ]
    basis_snippet_id: str = Field(min_length=1)
    claim_ids: tuple[str, ...] = ()
    assertion_status: Literal["candidate_unverified"] = "candidate_unverified"
    source_binding_status: Literal["recomputed", "not_established"] = "not_established"
    dependency_status: Literal["overlap_unknown", "not_established"] = "not_established"
    independent_evidence_credit: Literal[0] = 0


class ScholarSourceLineageProjection(BaseModel):
    """Candidate source lineage projected from one immutable selected bundle."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["polisyos.scholar.source_lineage_projection.v1"] = (
        "polisyos.scholar.source_lineage_projection.v1"
    )
    bundle_id: str = Field(min_length=1)
    bundle_content_sha256: str = Field(min_length=1)
    source_ids: tuple[str, ...]
    records: tuple[ScholarCandidateSourceLineageRecord, ...] = ()
    interpretation_limit: Literal["candidate_relationships_do_not_establish_dependence"] = (
        "candidate_relationships_do_not_establish_dependence"
    )

    @model_validator(mode="after")
    def _references_are_selected(self) -> ScholarSourceLineageProjection:
        if len(self.source_ids) != len(set(self.source_ids)):
            raise ValueError("scholar_source_lineage_duplicate_source_id")
        relation_ids = [record.relation_id for record in self.records]
        if len(relation_ids) != len(set(relation_ids)):
            raise ValueError("scholar_source_lineage_duplicate_relation_id")
        selected = set(self.source_ids)
        if any(
            record.source_id not in selected or record.target_source_id not in selected
            for record in self.records
        ):
            raise ValueError("scholar_source_lineage_unselected_source")
        return self


def build_scholar_source_lineage_projection(
    bundle: WebEvidenceBundle | Mapping[str, object],
    *,
    source_bytes_store: ArtifactStore | None = None,
) -> ScholarSourceLineageProjection:
    """Build a candidate-only relationship projection from a selected bundle."""
    payload = bundle.model_dump(mode="python") if isinstance(bundle, WebEvidenceBundle) else bundle
    selected = WebEvidenceBundle.model_validate(payload)
    claim_ids_by_relation: dict[str, set[str]] = {}
    for support in selected.claim_supports:
        for relation_id in support.source_relationship_ids:
            claim_ids_by_relation.setdefault(relation_id, set()).add(support.claim_id)

    bound_ids: set[str] = set()
    if source_bytes_store is not None:
        from polisyos.scholar.search.source_binding import validate_web_evidence_source_binding

        binding = validate_web_evidence_source_binding(
            selected,
            cas=source_bytes_store,
            require_all_sources=True,
        )
        if binding.passed:
            bound_ids.update(binding.source_relationship_basis_bound_ids)

    records = tuple(
        ScholarCandidateSourceLineageRecord(
            relation_id=relation.relation_id,
            source_id=source.source_id,
            target_source_id=relation.target_source_id,
            relation_type=relation.relation_type,
            basis_snippet_id=relation.basis_snippet_id,
            claim_ids=tuple(sorted(claim_ids_by_relation.get(relation.relation_id, ()))),
            source_binding_status=(
                "recomputed" if relation.relation_id in bound_ids else "not_established"
            ),
            dependency_status=(
                "overlap_unknown" if relation.relation_id in bound_ids else "not_established"
            ),
        )
        for source in sorted(selected.sources, key=lambda item: item.source_id)
        for relation in sorted(source.source_relationships, key=lambda item: item.relation_id)
    )
    canonical_bundle = to_canonical_bytes(
        selected.model_dump(mode="json"), CanonSpec(forbid_floats=False)
    )
    return ScholarSourceLineageProjection(
        bundle_id=selected.bundle_id,
        bundle_content_sha256=content_hash(canonical_bundle),
        source_ids=tuple(sorted(source.source_id for source in selected.sources)),
        records=records,
    )
