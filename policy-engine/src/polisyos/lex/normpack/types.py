"""Lex runtime contracts for read-side legal workflows and NormPack assembly."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict

from polisyos.core.artifacts import ArtifactRef
from polisyos.fabric.docs import (
    DocChunkOptions,
    DocIngestOptions,
    DocNormalizeOptions,
    DocStructureOptions,
)

if TYPE_CHECKING:
    from polisyos.ir.loading import FactSegmentManifest


@dataclass(frozen=True)
class ActiveVersionStrategy:
    """How Lex resolves the active document revision for an ``as_of`` date."""

    mode: Literal["by_version_index_v1"] = "by_version_index_v1"
    version_index_artifact_id: str | None = None
    fact_log_root: Path | None = None
    as_of_semantics: Literal["date_inclusive"] = "date_inclusive"
    tie_breaker: Literal["effective_from_then_published_then_doc_version_id"] = (
        "effective_from_then_published_then_doc_version_id"
    )
    include_candidates: bool = False


@dataclass(frozen=True)
class ActiveVersionResult:
    """Lex-owned outcome of active-version resolution."""

    doc_source_id: str
    as_of_iso: str
    selected_doc_version_id: str | None
    selected_doc_meta_artifact_id: str | None
    selection_policy_id: str
    used_version_index_artifact_id: str
    explanation: list[str]
    candidates: list[dict[str, str | None]] = field(default_factory=list)
    resolution_status: Literal["selected", "not_effective", "unresolved"] = "unresolved"
    effective_from: str | None = None
    effective_to: str | None = None
    effective_to_status: Literal["open", "bounded", "unknown"] | None = None


class ResolveCandidate(BaseModel):
    """Candidate row exposed when ``ActiveVersionStrategy.include_candidates`` is enabled.

    Attributes:
        doc_version_id: Candidate legal revision id.
        doc_meta_artifact_id: Artifact id of the candidate ``DocMeta`` payload.
        published_at: Publication date carried from the document metadata.
        effective_from: Inclusive effectivity start date.
        effective_to: Inclusive effectivity end date, or ``None`` for open-ended versions.
        effective_to_status: Whether the end is open, bounded, or not established.
    """

    model_config = ConfigDict(extra="forbid")

    doc_version_id: str
    doc_meta_artifact_id: str
    published_at: str | None = None
    effective_from: str | None = None
    effective_to: str | None = None
    effective_to_status: Literal["open", "bounded", "unknown"] = "unknown"


@dataclass(frozen=True)
class NormPackBudgets:
    """Soft assembly limits applied while building a `NormPack`."""

    max_docs: int | None = None
    max_provisions: int | None = None
    max_claims: int | None = None


@dataclass(frozen=True)
class NormPackBuildRequest:
    """Inputs that define which legal materials should form a `NormPack`."""

    jurisdiction: str
    as_of: str
    domain: str | None = None
    doc_source_ids: list[str] | None = None
    claim_set_artifact_ids: list[str] | None = None
    legal_corpus_review_ref: ArtifactRef | None = None

    selection_policy_id: str = "lex.versioning_v1.effective_range_then_published_at"
    conflict_policy_id: str = "policy.conflicts.default_v1"
    trust_policy_id: str = "policy.trust.default_v1"

    budgets: NormPackBudgets = field(default_factory=NormPackBudgets)
    legal_corpus_action_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class SelectedDocVersion:
    """One selected document revision included in a ``NormPack`` assembly.

    The row records both the winning ``doc_version_id`` and the selection policy/index that
    justified it, which lets downstream audit tooling distinguish explicit claim-set selection
    from temporal source resolution.

    The selected interval is copied from the same resolver read. An unknown end is preserved as
    ``unknown`` rather than treated as an open-ended legal version.
    """

    doc_source_id: str
    doc_version_id: str
    doc_meta_artifact_id: str
    selection_policy_id: str
    used_version_index_artifact_id: str | None
    explanation: list[str] = field(default_factory=list)
    effective_from: str | None = None
    effective_to: str | None = None
    effective_to_status: Literal["open", "bounded", "unknown"] = "unknown"


@dataclass(frozen=True)
class NormPackCoverageSlice:
    """Describe a bounded selection against its declared candidate set."""

    candidate_ids: tuple[str, ...] | None = None
    candidate_count: int | None = None
    selected_ids: tuple[str, ...] = ()
    omitted_ids: tuple[str, ...] | None = None
    status: Literal["complete", "limited", "not_established"] = "not_established"
    reason_codes: tuple[str, ...] = ()
    rejection_reasons: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        """Reject coverage fields that cannot describe their candidate set."""
        for label, values in (
            ("candidate_ids", self.candidate_ids),
            ("selected_ids", self.selected_ids),
            ("omitted_ids", self.omitted_ids),
            ("reason_codes", self.reason_codes),
        ):
            if values is not None and (
                any(type(value) is not str or not value for value in values)
                or tuple(sorted(set(values))) != values
            ):
                raise ValueError(f"normpack_coverage_{label}_invalid")
        if tuple(sorted(set(self.rejection_reasons))) != self.rejection_reasons or any(
            len(reason) != 2 or any(type(value) is not str or not value for value in reason)
            for reason in self.rejection_reasons
        ):
            raise ValueError("normpack_coverage_rejection_reasons_invalid")
        if self.candidate_count is not None and (
            type(self.candidate_count) is not int or self.candidate_count < 0
        ):
            raise ValueError("normpack_coverage_candidate_count_invalid")
        if self.candidate_ids is not None:
            if self.candidate_count != len(self.candidate_ids):
                raise ValueError("normpack_coverage_candidate_denominator_mismatch")
            if self.omitted_ids is None or set(self.selected_ids).intersection(self.omitted_ids):
                raise ValueError("normpack_coverage_partition_invalid")
            if set(self.selected_ids).union(self.omitted_ids) != set(self.candidate_ids):
                raise ValueError("normpack_coverage_partition_incomplete")
        if self.status == "complete" and (
            self.candidate_ids is None
            or self.omitted_ids != ()
            or self.reason_codes
            or self.rejection_reasons
        ):
            raise ValueError("normpack_coverage_complete_without_exact_census")
        if self.status == "limited" and not (
            self.reason_codes
            or self.rejection_reasons
            or (self.omitted_ids is not None and bool(self.omitted_ids))
            or (self.candidate_count is not None and self.candidate_count > len(self.selected_ids))
        ):
            raise ValueError("normpack_coverage_limited_without_limitation")


@dataclass(frozen=True)
class NormPackReviewedRelationVersion:
    """Bind one verified corpus requirement to its exact source version reference."""

    requirement_id: str
    doc_source_id: str
    doc_version_id: str
    relation_ref_identity: tuple[str, str, str, str | None]


@dataclass(frozen=True)
class NormPackReviewedProvision:
    """Bind one reviewed legal requirement to its exact indexed text fragments."""

    requirement_id: str
    doc_source_id: str | None
    doc_version_id: str | None
    target_provision_id: str | None
    relation_ref_identity: tuple[str, str, str, str | None] | None
    span_offset_start: int | None
    span_offset_end: int | None
    candidate_fragment_ids: tuple[str, ...]
    selected_fragment_ids: tuple[str, ...]
    status: Literal["verified", "limited"]
    reason_code: str | None = None


@dataclass(frozen=True)
class NormPackLegalCorpusReview:
    """Carry the exact declared legal-corpus scope and its same-pass reconciliation."""

    review_ref_identity: tuple[str, str, str, str | None]
    profile_ref_identity: tuple[str, str, str, str | None]
    jurisdiction: str
    domain: str
    territory: str
    population: str
    purpose: str
    audience: str
    review_start: str
    review_end: str
    knowledge_cutoff: str
    segment_start: str
    segment_end: str
    action_ids: tuple[str, ...]
    action_coverage: tuple[tuple[str, str], ...]
    expected_requirement_ids: tuple[str, ...]
    verified_requirement_ids: tuple[str, ...]
    selected_requirement_ids: tuple[str, ...]
    verified_relation_versions: tuple[NormPackReviewedRelationVersion, ...]
    reviewed_provisions: tuple[NormPackReviewedProvision, ...]
    unverified_requirements: tuple[tuple[str, str], ...]
    unexpected_relation_identities: tuple[tuple[str, str, str, str | None], ...]
    refused_relation_reasons: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class NormPackSelectionCoverage:
    """Typed denominator and limitation record carried by a NormPack artifact."""

    documents: NormPackCoverageSlice = field(default_factory=NormPackCoverageSlice)
    provisions: NormPackCoverageSlice = field(default_factory=NormPackCoverageSlice)
    claims: NormPackCoverageSlice = field(default_factory=NormPackCoverageSlice)
    selection_policy_id: str | None = None
    source_snapshot_refs: tuple[str, ...] = ()
    rule_ids: tuple[str, ...] = ()
    source_census_status: Literal["complete", "limited", "not_established"] = "not_established"
    source_census_basis: (
        Literal["explicit_request", "world_fact_log", "legal_corpus_review"] | None
    ) = None
    legal_corpus_review: NormPackLegalCorpusReview | None = None
    full_applicable_legal_corpus: Literal["not_established"] = "not_established"

    @property
    def status(self) -> Literal["limited", "not_established"]:
        """Return the strongest coverage status supported by the three scoped slices."""
        if any(part.status == "limited" for part in (self.documents, self.provisions, self.claims)):
            return "limited"
        return "not_established"


@dataclass(frozen=True)
class NormPackBuildResult:
    """Materialized `NormPack` selection, provenance, and world-event outputs."""

    request: NormPackBuildRequest
    jurisdiction_norm: str
    as_of_norm: str
    domain_norm: str | None

    selected_doc_versions: list[SelectedDocVersion]
    selected_fragment_ids: list[str]

    claim_set_artifact_ids: list[str]
    norm_claim_ids: list[str]

    conflict_set_ids: list[str]
    conflict_resolution_artifact_ids: list[str]
    trust_assessment_ids: list[str]

    norm_pack_artifact_id: str
    norm_pack_world_id: str

    world_event_id: str
    world_event_artifact_id: str
    world_segment_manifest: FactSegmentManifest

    built_by: str = "pipeline:lex.normpack.assembly_v1"
    warnings: list[str] = field(default_factory=list)
    selection_coverage: NormPackSelectionCoverage = field(default_factory=NormPackSelectionCoverage)


__all__ = [
    "ActiveVersionResult",
    "ActiveVersionStrategy",
    "DocChunkOptions",
    "DocIngestOptions",
    "DocNormalizeOptions",
    "DocStructureOptions",
    "NormPackBudgets",
    "NormPackBuildRequest",
    "NormPackBuildResult",
    "NormPackCoverageSlice",
    "NormPackLegalCorpusReview",
    "NormPackReviewedProvision",
    "NormPackReviewedRelationVersion",
    "NormPackSelectionCoverage",
    "ResolveCandidate",
    "SelectedDocVersion",
]
