"""Assemble NormPack snapshots from active legal provisions, claims, and conflict resolution.

This module is the semantic boundary between corpus/versioning outputs and runtime legal
evaluation. It selects applicable provisions, extracts/normalizes norm claims, resolves
claim conflicts, converts canonical claims into ``NormRule`` objects, and persists a
``NormPack`` plus world provenance.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from polisyos.common import text as _common_text_facade
from polisyos.common import timestamps as _common_timestamps_facade
from polisyos.core import errors as core_errors
from polisyos.core.artifacts.ids import ArtifactID
from polisyos.core.artifacts.manifest import (
    ArtifactRef,
    InputRef,
    SchemaInfo,
    artifact_ref_identity_key,
    input_ref_from_artifact_ref,
)
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.components import (
    ENTRY_POINT_GROUP_LEX_EXTRACTORS,
    ENTRY_POINT_GROUP_LEX_NORMPACKS,
    ENTRY_POINT_GROUP_NORM_PACK_PROVIDERS,
    ENTRY_POINT_GROUP_SCHOLAR_EXTRACTORS,
)
from polisyos.core.components.bootstrap import build_components_index
from polisyos.data_forge.read_api import legal as legal_read_api
from polisyos.fabric.claims import resolve_conflicts
from polisyos.fabric.claims.extractor_registry import discover_and_bootstrap_extractors
from polisyos.fabric.claims.persist import (
    claim_artifact_ids_by_claim_id,
    load_claim,
    load_doc_meta,
    load_json_artifact,
)
from polisyos.fabric.world import (
    append_world_segment_index,
    emit_world_node_facts,
    stable_world_provenance_v1,
    write_world_fact_segment,
)
from polisyos.fabric.world.events import (
    build_deterministic_world_event,
    persist_world_event_with_facts,
)
from polisyos.ir.kernel.base import ARTIFACT_ID_PATTERN, ID_PATTERN
from polisyos.ir.loading import AnchorKind, FragmentLocator
from polisyos.ir.loading.norm_pack import NormPack, NormRef, NormRule, RuleType
from polisyos.ir.world.abi import NodeKind
from polisyos.ir.world.conflict import ConflictSet
from polisyos.ir.world.event import (
    EventKind,
    ProvActivityType,
    ProvAgentType,
    WorldObjectRef,
)
from polisyos.ir.world.ids import (
    artifact_id_to_world_id,
    doc_fragment_id,
    stable_world_id_from_canon,
)
from polisyos.ir.world.trust import TrustAssessment
from polisyos.lex.exception_taxonomy import (
    LexNotReadyError,
    LexValidationError,
    translate_policy_error,
)
from polisyos.lex.normpack.applicability import applicability_key, build_norm_applicability
from polisyos.lex.normpack.extract_norm_claims import ProvisionSelection, extract_norm_claims
from polisyos.lex.normpack.policies import (
    ASSEMBLY_PIPELINE_ID,
    CLAIMS_NORMALIZE_VERSION,
    CONFLICT_RESOLUTION_ALGORITHM_VERSION,
    CONFLICT_TRUST_ALGORITHM_VERSION,
    DEFAULT_EXTRACTOR_ID,
    DEFAULT_INCLUDED_PROVISION_KINDS,
    DEFAULT_PREVIEW_LIMIT,
    DEFAULT_SELECTION_POLICY_ID,
    DOMAIN_KEYWORDS,
    NORM_PACK_KIND,
)
from polisyos.lex.normpack.provider_registry import (
    discover_and_bootstrap_providers,
    get_norm_pack_provider_registry,
)
from polisyos.lex.normpack.select_sources import (
    DocSourceSelection,
    normalize_as_of,
    select_active_doc_versions,
    select_doc_sources,
)
from polisyos.lex.normpack.types import (
    NormPackBudgets,
    NormPackBuildRequest,
    NormPackBuildResult,
    NormPackCoverageSlice,
    NormPackLegalCorpusReview,
    NormPackReviewedProvision,
    NormPackReviewedRelationVersion,
    NormPackSelectionCoverage,
    SelectedDocVersion,
)

if TYPE_CHECKING:
    from pathlib import Path

    from polisyos.fabric.io.db import SimulationDB
    from polisyos.ir.world.claim import Claim
    from polisyos.lex.normpack.corpus_review import LegalCorpusRead, LegalCorpusTrust


@dataclass(frozen=True)
class _LegalCorpusReviewContext:
    """Verified read and exact active segment used by one NormPack request."""

    read: LegalCorpusRead
    segment: Any
    action_ids: tuple[str, ...]
    expected_requirement_ids: tuple[str, ...]


@dataclass(frozen=True)
class _ReviewedRelationSpan:
    """One same-pass reviewed source span used to select structural provisions."""

    requirement_id: str
    doc_source_id: str
    doc_version_id: str
    target_provision_id: str
    source_ref: ArtifactRef
    relation_ref_identity: tuple[str, str, str, str | None]
    offset_start: int | None
    offset_end: int | None
    quote: str


@dataclass(frozen=True)
class _ReviewedProvisionMapping:
    """Exact index match for one reviewed source span."""

    candidate_fragment_ids: tuple[str, ...]
    selected_fragment_ids: tuple[str, ...]
    reason_code: str | None = None


collapse_ws = _common_text_facade.collapse_ws
del _common_text_facade
parse_iso_date = _common_timestamps_facade.parse_iso_date
del _common_timestamps_facade


_ID_RE = re.compile(ID_PATTERN)
_PROVISION_ANCHOR_KIND = {
    "article": AnchorKind.ARTICLE,
    "part": AnchorKind.SECTION,
    "point": AnchorKind.CLAUSE,
    "subpoint": AnchorKind.CLAUSE,
    "paragraph": AnchorKind.PARAGRAPH,
}


def _normalize_request(
    request: NormPackBuildRequest,
) -> tuple[NormPackBuildRequest, str, str, str | None]:
    jurisdiction_norm = request.jurisdiction.strip().casefold()
    if _ID_RE.fullmatch(jurisdiction_norm) is None:
        raise LexValidationError(f"jurisdiction must match {ID_PATTERN}: {request.jurisdiction!r}")

    as_of_norm = normalize_as_of(request.as_of)

    domain_norm: str | None = None
    if request.domain is not None:
        domain_norm = request.domain.strip().casefold()
        if _ID_RE.fullmatch(domain_norm) is None:
            raise LexValidationError(f"domain must match {ID_PATTERN}: {request.domain!r}")

    if request.selection_policy_id != DEFAULT_SELECTION_POLICY_ID:
        raise LexValidationError(f"unsupported selection_policy_id: {request.selection_policy_id}")
    for field_name, value in (
        ("selection_policy_id", request.selection_policy_id),
        ("conflict_policy_id", request.conflict_policy_id),
        ("trust_policy_id", request.trust_policy_id),
    ):
        if _ID_RE.fullmatch(value) is None:
            raise LexValidationError(f"{field_name} must match {ID_PATTERN}: {value!r}")

    doc_source_ids: list[str] | None = None
    if request.doc_source_ids is not None:
        doc_source_ids = sorted(set(request.doc_source_ids))
        for doc_source_id in doc_source_ids:
            if _ID_RE.fullmatch(doc_source_id) is None:
                raise LexValidationError(
                    f"doc_source_id must match {ID_PATTERN}: {doc_source_id!r}"
                )

    claim_set_artifact_ids: list[str] | None = None
    if request.claim_set_artifact_ids is not None:
        claim_set_artifact_ids = sorted(set(request.claim_set_artifact_ids))
        for artifact_id in claim_set_artifact_ids:
            if re.fullmatch(ARTIFACT_ID_PATTERN, artifact_id) is None:
                raise LexValidationError(
                    f"claim_set_artifact_id must match {ARTIFACT_ID_PATTERN}: {artifact_id!r}"
                )

    corpus_review_ref = request.legal_corpus_review_ref
    if corpus_review_ref is not None and (
        not isinstance(corpus_review_ref, ArtifactRef)
        or corpus_review_ref.manifest_profile_sha256 is None
    ):
        raise LexValidationError("legal_corpus_review_exact_ref_required")

    raw_action_ids = request.legal_corpus_action_ids
    if isinstance(raw_action_ids, str) or not isinstance(raw_action_ids, (list, tuple)):
        raise LexValidationError("legal_corpus_action_ids_invalid")
    if any(
        not isinstance(action_id, str) or not action_id or action_id != action_id.strip()
        for action_id in raw_action_ids
    ):
        raise LexValidationError("legal_corpus_action_ids_invalid")
    action_ids = tuple(sorted(raw_action_ids))
    if len(set(action_ids)) != len(action_ids):
        raise LexValidationError("legal_corpus_action_ids_duplicate")
    if corpus_review_ref is not None and not action_ids:
        raise LexValidationError("legal_corpus_action_ids_required")
    if corpus_review_ref is None and action_ids:
        raise LexValidationError("legal_corpus_action_ids_without_review_ref")

    budgets = request.budgets
    for field_name, value in (
        ("max_docs", budgets.max_docs),
        ("max_provisions", budgets.max_provisions),
        ("max_claims", budgets.max_claims),
    ):
        if value is not None and value < 0:
            raise LexValidationError(f"{field_name} must be >= 0")

    normalized = NormPackBuildRequest(
        jurisdiction=jurisdiction_norm,
        as_of=as_of_norm,
        domain=domain_norm,
        doc_source_ids=doc_source_ids,
        claim_set_artifact_ids=claim_set_artifact_ids,
        legal_corpus_review_ref=corpus_review_ref,
        selection_policy_id=request.selection_policy_id,
        conflict_policy_id=request.conflict_policy_id,
        trust_policy_id=request.trust_policy_id,
        budgets=NormPackBudgets(
            max_docs=budgets.max_docs,
            max_provisions=budgets.max_provisions,
            max_claims=budgets.max_claims,
        ),
        legal_corpus_action_ids=action_ids,
    )
    return normalized, jurisdiction_norm, as_of_norm, domain_norm


def _read_legal_corpus_context(
    *,
    cas: FileSystemCAS,
    request: NormPackBuildRequest,
    legal_corpus_trust: LegalCorpusTrust | None,
    jurisdiction_norm: str,
    as_of_norm: str,
    domain_norm: str | None,
) -> _LegalCorpusReviewContext | None:
    """Replay a supplied corpus review and select its exact segment for this request."""
    review_ref = request.legal_corpus_review_ref
    if review_ref is None:
        if legal_corpus_trust is not None:
            raise LexValidationError("legal_corpus_trust_without_review_ref")
        return None
    if legal_corpus_trust is None:
        raise LexValidationError("legal_corpus_review_trust_required")

    from polisyos.lex.normpack.corpus_review import read_legal_corpus_review

    try:
        read = read_legal_corpus_review(cas, review_ref, trust=legal_corpus_trust)
    except (OSError, TypeError, ValueError) as exc:
        raise LexValidationError("legal_corpus_review_replay_mismatch") from exc

    if read.scope.jurisdiction.strip().casefold() != jurisdiction_norm:
        raise LexValidationError("legal_corpus_review_jurisdiction_mismatch")
    if domain_norm is None:
        raise LexValidationError("legal_corpus_review_domain_required")
    if read.scope.domain.strip().casefold() != domain_norm:
        raise LexValidationError("legal_corpus_review_domain_mismatch")

    as_of_date = parse_iso_date(as_of_norm)
    if as_of_date is None:
        raise LexValidationError("legal_corpus_review_as_of_invalid")
    matching_segments = [
        segment for segment in read.segments if segment.start <= as_of_date < segment.end
    ]
    if len(matching_segments) != 1:
        raise LexValidationError("legal_corpus_review_as_of_not_uniquely_covered")
    (segment,) = matching_segments

    action_ids = request.legal_corpus_action_ids
    segment_action_ids = set(segment.required_by_action).intersection(segment.action_coverage)
    if not action_ids or not set(action_ids).issubset(segment_action_ids):
        raise LexValidationError("legal_corpus_review_action_scope_mismatch")
    expected_requirement_ids = tuple(
        sorted(
            {
                requirement_id
                for action_id in action_ids
                for requirement_id in segment.required_by_action[action_id]
            }
        )
    )
    if not expected_requirement_ids:
        raise LexValidationError("legal_corpus_review_has_no_selected_requirements")
    return _LegalCorpusReviewContext(
        read=read,
        segment=segment,
        action_ids=action_ids,
        expected_requirement_ids=expected_requirement_ids,
    )


def _reviewed_relation_spans(
    context: _LegalCorpusReviewContext,
) -> tuple[_ReviewedRelationSpan, ...]:
    """Return exact verified relation spans for only the requested action requirements."""
    rows_by_id = {row.requirement_id: row for row in context.segment.rows}
    spans: list[_ReviewedRelationSpan] = []
    for requirement_id in context.expected_requirement_ids:
        row = rows_by_id.get(requirement_id)
        if row is None or row.status != "verified" or row.relation is None:
            continue
        relation = row.relation
        locator = relation.span.locator
        spans.append(
            _ReviewedRelationSpan(
                requirement_id=requirement_id,
                doc_source_id=relation.source_use.source_id,
                doc_version_id=relation.doc_version_id,
                target_provision_id=relation.target.provision_id,
                source_ref=relation.source_ref,
                relation_ref_identity=artifact_ref_identity_key(relation.relation_ref),
                offset_start=locator.offset_start,
                offset_end=locator.offset_end,
                quote=relation.span.quote,
            )
        )
    return tuple(sorted(spans, key=lambda item: item.requirement_id))


def _build_provision_preview(*, normalized_text: str, start: int, end: int) -> str:
    preview = normalized_text[start:end]
    return collapse_ws(preview).casefold()[:DEFAULT_PREVIEW_LIMIT]


def _domain_match(
    *,
    domain_norm: str | None,
    keywords: list[str],
    citation_label: str,
    preview: str,
) -> bool:
    if domain_norm is None:
        return True
    citation_norm = citation_label.casefold()
    return any(keyword in citation_norm or keyword in preview for keyword in keywords)


def _reviewed_source_ref_mismatch(
    *,
    cas: FileSystemCAS,
    span: _ReviewedRelationSpan,
    doc: SelectedDocVersion,
    meta: Any,
) -> str | None:
    """Bind a reviewed source span to the exact selected DocMeta and normalized text."""
    from polisyos.core.artifacts import artifact_ref_for_manifest
    from polisyos.fabric.docs import DocumentRepresentation, LocalDocumentRepresentation

    try:
        manifest = cas.get_manifest(span.source_ref)
        if artifact_ref_for_manifest(manifest) != span.source_ref:
            return "reviewed_source_representation_profile_mismatch"
        payload = load_json_artifact(cas, str(span.source_ref.artifact_id))
        if span.source_ref.kind == "fabric.doc.http_representation":
            representation = DocumentRepresentation.model_validate(payload)
        elif span.source_ref.kind == "fabric.doc.local_representation":
            representation = LocalDocumentRepresentation.model_validate(payload)
        else:
            return "reviewed_source_representation_kind_unsupported"
        expected_inputs = sorted(
            (
                str(member.artifact_id),
                role,
                member.manifest_profile_sha256,
            )
            for role, member in representation.input_refs().items()
        )
        actual_inputs = sorted(
            (str(member.artifact_id), member.role, member.manifest_profile_sha256)
            for member in manifest.inputs
        )
        represented_meta = load_doc_meta(cas, str(representation.doc_meta_ref.artifact_id))
    except (KeyError, OSError, TypeError, ValueError, core_errors.PolicyOSError):
        return "reviewed_source_representation_unreadable"

    if expected_inputs != actual_inputs:
        return "reviewed_source_representation_lineage_mismatch"
    if (
        representation.doc_source_id != doc.doc_source_id
        or representation.doc_version_id != doc.doc_version_id
        or representation.normalized_ref is None
        or str(representation.normalized_ref.artifact_id) != meta.normalized_ref
        or represented_meta.doc_source_id != doc.doc_source_id
        or represented_meta.doc_version_id != doc.doc_version_id
        or represented_meta.normalized_ref != meta.normalized_ref
    ):
        return "reviewed_source_document_identity_mismatch"
    return None


def _select_provisions(
    *,
    cas: FileSystemCAS,
    selected_doc_versions: list[SelectedDocVersion],
    domain_norm: str | None,
    max_provisions: int | None,
    reviewed_relation_spans: tuple[_ReviewedRelationSpan, ...] | None = None,
) -> tuple[
    list[ProvisionSelection],
    list[str],
    list[str],
    list[str],
    dict[str, _ReviewedProvisionMapping],
]:
    warnings: list[str] = []
    selected: list[ProvisionSelection] = []
    reviewed_mapping: dict[str, _ReviewedProvisionMapping] = {}

    keywords = DOMAIN_KEYWORDS.get(domain_norm or "", []) if domain_norm is not None else []
    if domain_norm is not None and not keywords:
        warnings.append(f"warning:unknown_domain:{domain_norm}")

    for doc in sorted(
        selected_doc_versions, key=lambda row: (row.doc_source_id, row.doc_version_id)
    ):
        meta = load_doc_meta(cas, doc.doc_meta_artifact_id)
        if meta.normalized_ref is None:
            raise LexNotReadyError(
                "run polisyos.lex.api.build_legal_structure for this doc_version",
                doc_source_id=meta.doc_source_id,
                doc_version_id=meta.doc_version_id,
            )

        lex_props = meta.props.get("lex") if isinstance(meta.props, dict) else None
        if not isinstance(lex_props, dict):
            lex_props = {}
        provision_index_ref = lex_props.get("provision_index_ref")
        if not isinstance(provision_index_ref, str) or not provision_index_ref:
            raise LexNotReadyError(
                "run polisyos.lex.api.build_legal_structure for this doc_version",
                doc_source_id=meta.doc_source_id,
                doc_version_id=meta.doc_version_id,
            )

        try:
            index = legal_read_api.load_provision_index(cas, provision_index_ref)
        except core_errors.PolicyOSError as exc:
            raise translate_policy_error(exc) from exc
        if index.doc_version_id != meta.doc_version_id or index.doc_source_id != meta.doc_source_id:
            raise LexValidationError(
                "provision index doc identity mismatch",
                doc_source_id=meta.doc_source_id,
                doc_version_id=meta.doc_version_id,
            )
        index_meta = load_doc_meta(cas, index.doc_meta_artifact_id)
        if (
            index_meta.doc_source_id != meta.doc_source_id
            or index_meta.doc_version_id != meta.doc_version_id
            or index_meta.normalized_ref != meta.normalized_ref
        ):
            raise LexValidationError(
                "provision index text identity mismatch",
                doc_source_id=meta.doc_source_id,
                doc_version_id=meta.doc_version_id,
            )

        normalized_payload = load_json_artifact(cas, meta.normalized_ref)
        normalized_text = normalized_payload.get("text")
        if not isinstance(normalized_text, str):
            raise LexValidationError("normalized artifact missing text")

        doc_review_spans = (
            tuple(
                span
                for span in reviewed_relation_spans
                if (span.doc_source_id, span.doc_version_id)
                == (index.doc_source_id, index.doc_version_id)
            )
            if reviewed_relation_spans is not None
            else ()
        )
        reviewed_provisions_by_id: dict[str, Any] | None = None
        if reviewed_relation_spans is not None:
            reviewed_provisions_by_id = {}
            for span in doc_review_spans:
                source_ref_mismatch = _reviewed_source_ref_mismatch(
                    cas=cas,
                    span=span,
                    doc=doc,
                    meta=meta,
                )
                if source_ref_mismatch is not None:
                    reviewed_mapping[span.requirement_id] = _ReviewedProvisionMapping(
                        candidate_fragment_ids=(),
                        selected_fragment_ids=(),
                        reason_code=source_ref_mismatch,
                    )
                    continue
                start = span.offset_start
                end = span.offset_end
                if (
                    start is None
                    or end is None
                    or start < 0
                    or end <= start
                    or end > len(normalized_text)
                    or normalized_text[start:end] != span.quote
                ):
                    reviewed_mapping[span.requirement_id] = _ReviewedProvisionMapping(
                        candidate_fragment_ids=(),
                        selected_fragment_ids=(),
                        reason_code="reviewed_span_text_mismatch",
                    )
                    continue
                matching = [
                    provision
                    for provision in index.provisions
                    if provision.offset_start <= start
                    and end <= provision.offset_end
                    and provision.offset_start >= 0
                    and provision.offset_end <= len(normalized_text)
                ]
                if not matching:
                    reviewed_mapping[span.requirement_id] = _ReviewedProvisionMapping(
                        candidate_fragment_ids=(),
                        selected_fragment_ids=(),
                        reason_code="reviewed_span_not_in_provision_index",
                    )
                    continue
                narrowest_width = min(
                    provision.offset_end - provision.offset_start for provision in matching
                )
                narrowest = [
                    provision
                    for provision in matching
                    if provision.offset_end - provision.offset_start == narrowest_width
                ]
                if len(narrowest) != 1:
                    reviewed_mapping[span.requirement_id] = _ReviewedProvisionMapping(
                        candidate_fragment_ids=(),
                        selected_fragment_ids=(),
                        reason_code="reviewed_span_maps_to_ambiguous_provisions",
                    )
                    continue
                provision = narrowest[0]
                anchor_kind = _PROVISION_ANCHOR_KIND.get(provision.kind)
                if anchor_kind is None:
                    reviewed_mapping[span.requirement_id] = _ReviewedProvisionMapping(
                        candidate_fragment_ids=(),
                        selected_fragment_ids=(),
                        reason_code="reviewed_provision_kind_unrecognized",
                    )
                    continue
                expected_fragment_id = doc_fragment_id(
                    doc_version_id=index.doc_version_id,
                    locator=FragmentLocator(
                        anchor_kind=anchor_kind,
                        anchor_path=provision.anchor_path,
                        offset_start=provision.offset_start,
                        offset_end=provision.offset_end,
                    ),
                    text_artifact_id=meta.normalized_ref,
                )
                if provision.fragment_id != expected_fragment_id:
                    reviewed_mapping[span.requirement_id] = _ReviewedProvisionMapping(
                        candidate_fragment_ids=(),
                        selected_fragment_ids=(),
                        reason_code="reviewed_provision_fragment_identity_mismatch",
                    )
                    continue
                reviewed_provisions_by_id[provision.fragment_id] = provision
                reviewed_mapping[span.requirement_id] = _ReviewedProvisionMapping(
                    candidate_fragment_ids=(provision.fragment_id,),
                    selected_fragment_ids=(),
                )

        for provision in index.provisions:
            if reviewed_provisions_by_id is not None:
                if provision.fragment_id not in reviewed_provisions_by_id:
                    continue
            elif provision.kind not in DEFAULT_INCLUDED_PROVISION_KINDS:
                continue
            preview = _build_provision_preview(
                normalized_text=normalized_text,
                start=provision.offset_start,
                end=provision.offset_end,
            )
            if reviewed_provisions_by_id is None and not _domain_match(
                domain_norm=domain_norm,
                keywords=keywords,
                citation_label=provision.citation_label,
                preview=preview,
            ):
                continue

            selected.append(
                ProvisionSelection(
                    fragment_id=provision.fragment_id,
                    doc_source_id=index.doc_source_id,
                    doc_version_id=index.doc_version_id,
                    doc_meta_artifact_id=doc.doc_meta_artifact_id,
                    provision_index_artifact_id=provision_index_ref,
                    provision_key=provision.provision_key,
                    anchor_path=provision.anchor_path,
                    citation_label=provision.citation_label,
                    kind=provision.kind,
                    offset_start=provision.offset_start,
                    offset_end=provision.offset_end,
                )
            )

    selected.sort(
        key=lambda row: (
            row.doc_version_id,
            row.anchor_path,
            row.fragment_id,
        )
    )

    deduped: list[ProvisionSelection] = []
    seen_fragment_ids: set[str] = set()
    for row in selected:
        if row.fragment_id in seen_fragment_ids:
            continue
        seen_fragment_ids.add(row.fragment_id)
        deduped.append(row)
    selected = deduped

    candidate_fragment_ids = sorted({row.fragment_id for row in selected})
    if max_provisions is not None and len(selected) > max_provisions:
        warnings.append(f"warning:max_provisions_truncated:{max_provisions}/{len(selected)}")
        selected = selected[:max_provisions]

    selected_fragment_ids = sorted({row.fragment_id for row in selected})
    omitted_fragment_ids = sorted(set(candidate_fragment_ids) - set(selected_fragment_ids))
    selected_set = set(selected_fragment_ids)
    reviewed_mapping = {
        requirement_id: _ReviewedProvisionMapping(
            candidate_fragment_ids=mapping.candidate_fragment_ids,
            selected_fragment_ids=tuple(
                fragment_id
                for fragment_id in mapping.candidate_fragment_ids
                if fragment_id in selected_set
            ),
            reason_code=mapping.reason_code,
        )
        for requirement_id, mapping in reviewed_mapping.items()
    }
    return (
        selected,
        selected_fragment_ids,
        sorted(set(warnings)),
        omitted_fragment_ids,
        reviewed_mapping,
    )


def _warning_reason_codes(warnings: list[str]) -> tuple[str, ...]:
    """Return stable warning codes without embedding free-form detail."""
    return tuple(
        sorted(
            {
                warning.split(":", 2)[1]
                for warning in warnings
                if warning.startswith("warning:") and len(warning.split(":", 2)) > 1
            }
        )
    )


def _coverage_slice(
    *,
    candidate_ids: list[str] | None,
    selected_ids: list[str],
    reason_codes: tuple[str, ...] = (),
    candidate_count: int | None = None,
    status: str | None = None,
    rejection_reasons: tuple[tuple[str, str], ...] = (),
) -> NormPackCoverageSlice:
    """Build one exact or explicitly limited coverage record."""
    candidates = sorted(set(candidate_ids)) if candidate_ids is not None else None
    selected = sorted(set(selected_ids))
    if candidates is None:
        inferred_status = status or ("limited" if reason_codes else "not_established")
        return NormPackCoverageSlice(
            candidate_ids=None,
            candidate_count=candidate_count,
            selected_ids=tuple(selected),
            omitted_ids=None,
            status=inferred_status,  # type: ignore[arg-type]
            reason_codes=reason_codes,
            rejection_reasons=rejection_reasons,
        )

    # A selected version may originate from a source that was absent from a
    # stale caller census. Add the witnessed selected ID while degrading the
    # status so the output never claims that the supplied denominator was exact.
    census_mismatch = not set(selected).issubset(candidates)
    if census_mismatch:
        candidates = sorted(set(candidates).union(selected))
    omitted = sorted(set(candidates) - set(selected))
    reasons = tuple(
        sorted(set(reason_codes) | ({"candidate_census_mismatch"} if census_mismatch else set()))
    )
    inferred_status = status or ("limited" if omitted or reasons else "complete")
    return NormPackCoverageSlice(
        candidate_ids=tuple(candidates),
        candidate_count=len(candidates),
        selected_ids=tuple(selected),
        omitted_ids=tuple(omitted),
        status=inferred_status,  # type: ignore[arg-type]
        reason_codes=reasons,
        rejection_reasons=rejection_reasons,
    )


def _legal_corpus_review_coverage(
    *,
    context: _LegalCorpusReviewContext,
    selected_doc_versions: list[SelectedDocVersion],
    doc_source_selection: DocSourceSelection | None,
    reviewed_provision_mapping: dict[str, _ReviewedProvisionMapping],
) -> tuple[NormPackCoverageSlice, NormPackLegalCorpusReview]:
    """Reconcile selected NormPack versions against the verified profile denominator."""
    rows_by_id = {row.requirement_id: row for row in context.segment.rows}
    selected_pairs = {(row.doc_source_id, row.doc_version_id) for row in selected_doc_versions}
    verified_relation_versions: list[NormPackReviewedRelationVersion] = []
    verified_requirement_ids: list[str] = []
    selected_requirement_ids: list[str] = []
    unverified_requirements: dict[str, str] = {}
    reviewed_provisions: list[NormPackReviewedProvision] = []
    relation_pairs: set[tuple[str, str]] = set()

    for requirement_id in context.expected_requirement_ids:
        row = rows_by_id.get(requirement_id)
        if row is None:
            unverified_requirements[requirement_id] = "segment_row_missing"
            reviewed_provisions.append(
                NormPackReviewedProvision(
                    requirement_id=requirement_id,
                    doc_source_id=None,
                    doc_version_id=None,
                    target_provision_id=None,
                    relation_ref_identity=None,
                    span_offset_start=None,
                    span_offset_end=None,
                    candidate_fragment_ids=(),
                    selected_fragment_ids=(),
                    status="limited",
                    reason_code="segment_row_missing",
                )
            )
            continue
        if row.status != "verified" or row.relation is None:
            reason_code = row.reason or row.status
            unverified_requirements[requirement_id] = reason_code
            reviewed_provisions.append(
                NormPackReviewedProvision(
                    requirement_id=requirement_id,
                    doc_source_id=None,
                    doc_version_id=None,
                    target_provision_id=None,
                    relation_ref_identity=None,
                    span_offset_start=None,
                    span_offset_end=None,
                    candidate_fragment_ids=(),
                    selected_fragment_ids=(),
                    status="limited",
                    reason_code=reason_code,
                )
            )
            continue

        relation = row.relation
        doc_source_id = relation.source_use.source_id
        doc_version_id = relation.doc_version_id
        relation_identity = artifact_ref_identity_key(relation.relation_ref)
        verified_relation_versions.append(
            NormPackReviewedRelationVersion(
                requirement_id=requirement_id,
                doc_source_id=doc_source_id,
                doc_version_id=doc_version_id,
                relation_ref_identity=relation_identity,
            )
        )
        verified_requirement_ids.append(requirement_id)
        relation_pairs.add((doc_source_id, doc_version_id))
        mapping = reviewed_provision_mapping.get(requirement_id)
        reason_code: str | None = None
        if (doc_source_id, doc_version_id) not in selected_pairs:
            reason_code = "verified_version_not_selected_by_normpack"
        elif mapping is None:
            reason_code = "reviewed_span_not_mapped_to_provision_index"
        elif mapping.reason_code is not None:
            reason_code = mapping.reason_code
        elif not mapping.candidate_fragment_ids:
            reason_code = "reviewed_span_not_mapped_to_provision_index"
        elif mapping.selected_fragment_ids != mapping.candidate_fragment_ids:
            reason_code = "reviewed_provision_truncated"
        if reason_code is None:
            selected_requirement_ids.append(requirement_id)
        else:
            unverified_requirements[requirement_id] = reason_code

        locator = relation.span.locator
        reviewed_provisions.append(
            NormPackReviewedProvision(
                requirement_id=requirement_id,
                doc_source_id=doc_source_id,
                doc_version_id=doc_version_id,
                target_provision_id=relation.target.provision_id,
                relation_ref_identity=relation_identity,
                span_offset_start=locator.offset_start,
                span_offset_end=locator.offset_end,
                candidate_fragment_ids=(
                    mapping.candidate_fragment_ids if mapping is not None else ()
                ),
                selected_fragment_ids=(
                    mapping.selected_fragment_ids if mapping is not None else ()
                ),
                status="verified" if reason_code is None else "limited",
                reason_code=reason_code,
            )
        )

    extra_selected_pairs = selected_pairs - relation_pairs
    for doc_source_id, doc_version_id in sorted(extra_selected_pairs):
        unverified_requirements[f"source:{doc_source_id}:{doc_version_id}"] = (
            "selected_version_not_in_reviewed_profile"
        )

    reason_codes: set[str] = set()
    action_coverage = tuple(
        sorted(
            (action_id, context.segment.action_coverage[action_id])
            for action_id in context.action_ids
        )
    )
    if any(status != "verified_source_basis" for _, status in action_coverage):
        reason_codes.add("legal_corpus_action_limited")
    if extra_selected_pairs:
        reason_codes.add("selected_source_outside_profile")
    if context.read.unexpected_relations:
        reason_codes.add("legal_corpus_unexpected_relations")
    if context.read.refused_relations:
        reason_codes.add("legal_corpus_refused_relations")
    if any(row.status == "limited" for row in reviewed_provisions):
        reason_codes.add("reviewed_provision_selection_limited")
    if any(row.reason_code == "reviewed_provision_truncated" for row in reviewed_provisions):
        reason_codes.add("max_provisions_truncated")
    if doc_source_selection is not None and doc_source_selection.omitted_ids:
        reviewed_sources = {
            rows_by_id[requirement_id].relation.source_use.source_id
            for requirement_id in context.expected_requirement_ids
            if requirement_id in rows_by_id
            and rows_by_id[requirement_id].status == "verified"
            and rows_by_id[requirement_id].relation is not None
        }
        if reviewed_sources.intersection(doc_source_selection.omitted_ids):
            reason_codes.add("max_docs_truncated")

    all_selected = not unverified_requirements and not reason_codes
    documents = _coverage_slice(
        candidate_ids=list(context.expected_requirement_ids),
        selected_ids=selected_requirement_ids,
        reason_codes=tuple(sorted(reason_codes)),
        status="complete" if all_selected else "limited",
        rejection_reasons=tuple(sorted(unverified_requirements.items())),
    )
    review_binding = NormPackLegalCorpusReview(
        review_ref_identity=artifact_ref_identity_key(context.read.review_ref),
        profile_ref_identity=artifact_ref_identity_key(context.read.request.profile_ref),
        jurisdiction=context.read.scope.jurisdiction,
        domain=context.read.scope.domain,
        territory=context.read.scope.territory,
        population=context.read.scope.population,
        purpose=context.read.scope.purpose,
        audience=context.read.scope.audience,
        review_start=context.read.request.start.isoformat(),
        review_end=context.read.request.end.isoformat(),
        knowledge_cutoff=context.read.request.knowledge_cutoff.isoformat(),
        segment_start=context.segment.start.isoformat(),
        segment_end=context.segment.end.isoformat(),
        action_ids=context.action_ids,
        action_coverage=action_coverage,
        expected_requirement_ids=context.expected_requirement_ids,
        verified_requirement_ids=tuple(sorted(verified_requirement_ids)),
        selected_requirement_ids=tuple(sorted(selected_requirement_ids)),
        verified_relation_versions=tuple(
            sorted(
                verified_relation_versions,
                key=lambda item: (
                    item.requirement_id,
                    item.doc_source_id,
                    item.doc_version_id,
                    item.relation_ref_identity,
                ),
            )
        ),
        reviewed_provisions=tuple(
            sorted(reviewed_provisions, key=lambda item: item.requirement_id)
        ),
        unverified_requirements=tuple(sorted(unverified_requirements.items())),
        unexpected_relation_identities=tuple(
            sorted(artifact_ref_identity_key(ref) for ref in context.read.unexpected_relations)
        ),
        refused_relation_reasons=tuple(sorted(context.read.refused_relations.items())),
    )
    return documents, review_binding


def _doc_meta_temporal_fields(
    meta: Any,
) -> tuple[str | None, str | None, Literal["open", "bounded", "unknown"]]:
    """Read the temporal interval and preserve unknown end semantics from DocMeta."""
    lex_props = meta.props.get("lex") if isinstance(meta.props, dict) else None
    if not isinstance(lex_props, dict):
        lex_props = {}
    temporal_props = (
        lex_props.get("temporal") if isinstance(lex_props.get("temporal"), dict) else {}
    )

    def _raw_date(key: str) -> str | None:
        value = temporal_props.get(key) or lex_props.get(key)
        return value if isinstance(value, str) else None

    effective_from_date = parse_iso_date(_raw_date("effective_from"))
    effective_to_raw = _raw_date("effective_to")
    effective_to_date = parse_iso_date(effective_to_raw)
    effective_from = effective_from_date.isoformat() if effective_from_date is not None else None
    effective_to = effective_to_date.isoformat() if effective_to_date is not None else None

    raw_status = temporal_props.get("effective_to_status") or lex_props.get("effective_to_status")
    is_open = temporal_props.get("effective_to_is_open")
    if not isinstance(is_open, bool):
        is_open = lex_props.get("effective_to_is_open")
    if raw_status == "open":
        effective_to_status: Literal["open", "bounded", "unknown"] = (
            "unknown" if is_open is False else "open"
        )
    elif raw_status == "bounded":
        effective_to_status = "unknown" if is_open is True else "bounded"
    elif raw_status == "unknown":
        effective_to_status = "unknown"
    elif is_open is True and effective_to_raw is None:
        effective_to_status = "open"
    elif effective_to is not None and is_open is not True:
        effective_to_status = "bounded"
    else:
        effective_to_status = "unknown"

    if (effective_to_status == "bounded" and effective_to is None) or (
        effective_to_status == "open" and effective_to is not None
    ):
        effective_to_status = "unknown"
    return effective_from, effective_to, effective_to_status


def _claim_set_matches_request(
    *,
    claim_set_payload: dict[str, Any],
    meta: Any,
    jurisdiction_norm: str,
    domain_norm: str | None,
    as_of_norm: str,
) -> bool:
    meta_jurisdiction = (
        (meta.jurisdiction or "").strip().casefold() if getattr(meta, "jurisdiction", None) else ""
    )
    if meta_jurisdiction and meta_jurisdiction != jurisdiction_norm:
        return False

    payload_domain = claim_set_payload.get("domain")
    payload_domain_norm = (
        payload_domain.strip().casefold() if isinstance(payload_domain, str) else ""
    )
    if domain_norm is not None and payload_domain_norm and payload_domain_norm != domain_norm:
        return False

    effective_from_raw, effective_to_raw, effective_to_status = _doc_meta_temporal_fields(meta)
    effective_from = parse_iso_date(effective_from_raw)
    effective_to = parse_iso_date(effective_to_raw)
    as_of_date = parse_iso_date(as_of_norm)
    if as_of_date is None:
        return True
    if effective_from is not None and effective_from > as_of_date:
        return False
    if effective_to_status == "unknown":
        return False
    if effective_to_status == "open":
        return True
    if effective_to is None:
        return False
    return not (effective_to is not None and effective_to < as_of_date)


def _select_claim_sets(
    *,
    cas: FileSystemCAS,
    claim_set_artifact_ids: list[str],
    jurisdiction_norm: str,
    domain_norm: str | None,
    as_of_norm: str,
) -> tuple[list[SelectedDocVersion], list[str], list[str], list[str], list[str], list[str]]:
    selected_doc_versions: list[SelectedDocVersion] = []
    selected_fragment_ids: set[str] = set()
    selected_claim_set_artifact_ids: list[str] = []
    provision_index_artifact_ids: set[str] = set()
    warnings: list[str] = []

    for artifact_id in sorted(set(claim_set_artifact_ids)):
        payload = load_json_artifact(cas, artifact_id)
        doc_meta_artifact_id = payload.get("doc_meta_artifact_id")
        doc_source_id = payload.get("doc_source_id")
        doc_version_id = payload.get("doc_version_id")
        if (
            not isinstance(doc_meta_artifact_id, str)
            or not isinstance(doc_source_id, str)
            or not isinstance(doc_version_id, str)
        ):
            warnings.append(f"warning:invalid_claim_set_payload:{artifact_id}")
            continue
        meta = load_doc_meta(cas, doc_meta_artifact_id)
        if not _claim_set_matches_request(
            claim_set_payload=payload,
            meta=meta,
            jurisdiction_norm=jurisdiction_norm,
            domain_norm=domain_norm,
            as_of_norm=as_of_norm,
        ):
            warnings.append(f"warning:claim_set_filtered:{artifact_id}")
            continue

        effective_from, effective_to, effective_to_status = _doc_meta_temporal_fields(meta)

        selected_doc_versions.append(
            SelectedDocVersion(
                doc_source_id=doc_source_id,
                doc_version_id=doc_version_id,
                doc_meta_artifact_id=doc_meta_artifact_id,
                selection_policy_id="lex.batch.claim_set_v1",
                used_version_index_artifact_id=None,
                explanation=["selected_via=claim_set_artifact_ids"],
                effective_from=effective_from,
                effective_to=effective_to,
                effective_to_status=effective_to_status,
            )
        )
        selected_claim_set_artifact_ids.append(artifact_id)

        parent_payload: dict[str, Any] | None = None
        input_claim_set_artifact_id = payload.get("input_claim_set_artifact_id")
        if isinstance(input_claim_set_artifact_id, str) and input_claim_set_artifact_id:
            try:
                parent_payload = load_json_artifact(cas, input_claim_set_artifact_id)
            except Exception:
                parent_payload = None

        for fragment_id in payload.get("selected_fragment_ids", []) or []:
            if isinstance(fragment_id, str):
                selected_fragment_ids.add(fragment_id)
        if parent_payload is not None:
            for fragment_id in parent_payload.get("selected_fragment_ids", []) or []:
                if isinstance(fragment_id, str):
                    selected_fragment_ids.add(fragment_id)

        claim_rows = payload.get("claims")
        if isinstance(claim_rows, list):
            for row in claim_rows:
                if not isinstance(row, dict):
                    continue
                source_fragment_id = row.get("source_fragment_id")
                if isinstance(source_fragment_id, str) and source_fragment_id:
                    selected_fragment_ids.add(source_fragment_id)
                claim_artifact_id = row.get("claim_artifact_id")
                if not isinstance(claim_artifact_id, str) or not claim_artifact_id:
                    continue
                claim = load_claim(cas, claim_artifact_id)
                for citation in claim.citations:
                    if citation.fragment_id:
                        selected_fragment_ids.add(citation.fragment_id)

        maybe_provision_index_artifact_id = payload.get("provision_index_artifact_id")
        if (
            not isinstance(maybe_provision_index_artifact_id, str)
            or not maybe_provision_index_artifact_id
        ) and parent_payload is not None:
            maybe_provision_index_artifact_id = parent_payload.get("provision_index_artifact_id")
        if isinstance(maybe_provision_index_artifact_id, str) and maybe_provision_index_artifact_id:
            provision_index_artifact_ids.add(maybe_provision_index_artifact_id)

    norm_claim_ids = sorted(
        claim_artifact_ids_by_claim_id(
            cas=cas,
            claim_set_artifact_ids=selected_claim_set_artifact_ids,
        )
    )
    selected_doc_versions.sort(key=lambda row: row.doc_source_id)
    return (
        selected_doc_versions,
        sorted(selected_fragment_ids),
        sorted(set(selected_claim_set_artifact_ids)),
        norm_claim_ids,
        sorted(provision_index_artifact_ids),
        sorted(set(warnings)),
    )


def _load_claims_by_id(
    *,
    cas: FileSystemCAS,
    claim_ids: list[str],
    claim_artifact_ids_by_id: dict[str, str],
) -> dict[str, Claim]:
    out: dict[str, Claim] = {}
    for claim_id in sorted(set(claim_ids)):
        artifact_id = claim_artifact_ids_by_id.get(claim_id)
        if artifact_id is None:
            raise LexValidationError(f"missing claim artifact for claim_id={claim_id}")
        claim = load_claim(cas, artifact_id)
        if claim.claim_id != claim_id:
            raise LexValidationError(
                f"claim artifact mismatch: expected {claim_id}, got {claim.claim_id}"
            )
        out[claim_id] = claim
    return out


def _load_conflict_sets(
    *,
    cas: FileSystemCAS,
    conflict_set_artifact_ids: list[str],
) -> dict[str, ConflictSet]:
    out: dict[str, ConflictSet] = {}
    for artifact_id in sorted(set(conflict_set_artifact_ids)):
        payload = load_json_artifact(cas, artifact_id)
        conflict_set = ConflictSet.model_validate(payload)
        out[conflict_set.conflict_set_id] = conflict_set
    return out


def _build_canonical_claim_ids(
    *,
    claim_ids: list[str],
    conflict_sets_by_id: dict[str, ConflictSet],
    winner_by_conflict_set: dict[str, str],
) -> tuple[list[str], dict[str, str]]:
    member_claim_ids = {
        claim_id
        for conflict_set in conflict_sets_by_id.values()
        for claim_id in conflict_set.member_claim_ids
    }

    winners = set(winner_by_conflict_set.values())
    canonical = winners.union(set(claim_ids) - member_claim_ids)
    canonical_claim_ids = sorted(canonical)

    conflict_set_by_winner: dict[str, str] = {}
    for conflict_set_id, winner in sorted(winner_by_conflict_set.items()):
        existing = conflict_set_by_winner.get(winner)
        if existing is None or conflict_set_id < existing:
            conflict_set_by_winner[winner] = conflict_set_id

    return canonical_claim_ids, conflict_set_by_winner


def _extractor_ids_by_claim(
    *,
    cas: FileSystemCAS,
    claim_set_artifact_ids: list[str],
) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for artifact_id in sorted(set(claim_set_artifact_ids)):
        payload = load_json_artifact(cas, artifact_id)
        extractor_id = payload.get("extractor_id")
        if not isinstance(extractor_id, str):
            continue
        claim_rows = payload.get("claims")
        if not isinstance(claim_rows, list):
            continue
        for row in claim_rows:
            if not isinstance(row, dict):
                continue
            claim_id = row.get("claim_id")
            if isinstance(claim_id, str):
                mapping.setdefault(claim_id, extractor_id)
    return mapping


def _trust_by_target(
    *,
    cas: FileSystemCAS,
    trust_assessment_artifact_ids_by_id: dict[str, str],
) -> dict[str, TrustAssessment]:
    mapping: dict[str, TrustAssessment] = {}
    for trust_assessment_id in sorted(trust_assessment_artifact_ids_by_id):
        artifact_id = trust_assessment_artifact_ids_by_id[trust_assessment_id]
        payload = load_json_artifact(cas, artifact_id)
        assessment = TrustAssessment.model_validate(payload)
        target_id = assessment.target_world_id
        current = mapping.get(target_id)
        if current is None or assessment.trust_assessment_id < current.trust_assessment_id:
            mapping[target_id] = assessment
    return mapping


def claims_to_norm_rules(
    *,
    claims_by_id: dict[str, Claim],
    canonical_claim_ids: list[str],
    jurisdiction_norm: str,
    conflict_set_by_winner: dict[str, str],
    trust_by_target: dict[str, TrustAssessment],
    extractor_id_by_claim: dict[str, str],
) -> list[NormRule]:
    """Convert canonical claim winners into deterministic ``NormRule`` records.

    Args:
        claims_by_id: Loaded claim payloads keyed by claim id.
        canonical_claim_ids: Winning claim ids after conflict resolution plus non-conflicting claims.
        jurisdiction_norm: Normalized jurisdiction used when deriving applicability metadata.
        conflict_set_by_winner: Mapping from winning claim id to originating conflict-set id.
        trust_by_target: Trust assessments keyed by target world id.
        extractor_id_by_claim: Extractor provenance keyed by claim id.

    Returns:
        Sorted ``NormRule`` records with citations, applicability, and backend metadata linking
        each rule back to source claims, conflict sets, trust scores, and extractors.

    Raises:
        KeyError: If ``canonical_claim_ids`` references a claim missing from ``claims_by_id``.
    """
    sortable: list[tuple[str, str, str, NormRule]] = []

    for claim_id in sorted(set(canonical_claim_ids)):
        claim = claims_by_id[claim_id]

        rule_type = RuleType.OBLIGATION
        if isinstance(claim.props.get("lex"), dict) and bool(claim.props["lex"].get("must_not")):
            rule_type = RuleType.PROHIBITION

        operator: str | None = None
        lex_props = claim.props.get("lex")
        if isinstance(lex_props, dict):
            lex_operator = lex_props.get("operator")
            if isinstance(lex_operator, str) and lex_operator.strip():
                operator = lex_operator.strip()
        if operator is None:
            qualifier_operator = claim.qualifiers.get("op")
            if isinstance(qualifier_operator, str) and qualifier_operator.strip():
                operator = qualifier_operator.strip()

        description = claim.predicate_id
        if claim.unit_id:
            description = f"{description} {claim.value_text} [{claim.unit_id}]"
        else:
            description = f"{description} {claim.value_text}"

        provision_refs: list[NormRef] = []
        for citation in claim.citations:
            if citation.fragment_id is None:
                continue
            provision_refs.append(
                NormRef(
                    provision_id=citation.fragment_id,
                    citations=[citation],
                )
            )
        provision_refs.sort(key=lambda row: row.provision_id)

        applicability = build_norm_applicability(
            claim=claim,
            jurisdiction_norm=jurisdiction_norm,
        )
        trust_assessment = trust_by_target.get(claim.claim_id)

        backend_metadata: dict[str, Any] = {
            "predicate_id": claim.predicate_id,
            "operator": operator,
            "value_text": claim.value_text,
            "value_decimal": (
                str(claim.value_decimal) if claim.value_decimal is not None else None
            ),
            "unit_id": claim.unit_id,
            "source_claim_id": claim.claim_id,
            "conflict_set_id": conflict_set_by_winner.get(claim.claim_id),
            "trust_score": (str(trust_assessment.score) if trust_assessment is not None else None),
            "trust_tier": (trust_assessment.tier.value if trust_assessment is not None else None),
            "extractor_id": extractor_id_by_claim.get(claim.claim_id),
        }

        rule = NormRule(
            norm_id=claim.claim_id,
            provision_refs=provision_refs,
            rule_type=rule_type,
            description=description,
            applicability=applicability,
            backend_metadata=backend_metadata,
        )
        sortable.append(
            (
                claim.predicate_id,
                applicability_key(applicability),
                rule.norm_id,
                rule,
            )
        )

    sortable.sort(key=lambda row: (row[0], row[1], row[2]))
    return [row[3] for row in sortable]


def project_claim_norm_rule(*, claim: Claim, jurisdiction_norm: str) -> NormRule:
    """Project one Claim into its deterministic NormPack rule representation.

    The projection uses the same conversion as NormPack assembly, with no
    conflict, trust, or extractor metadata. It does not verify source evidence
    or establish legal authority.

    Args:
        claim: Claim record to project.
        jurisdiction_norm: Normalized jurisdiction for applicability metadata.

    Returns:
        The NormRule derived from this claim alone without provenance maps.
    """
    (rule,) = claims_to_norm_rules(
        claims_by_id={claim.claim_id: claim},
        canonical_claim_ids=[claim.claim_id],
        jurisdiction_norm=jurisdiction_norm,
        conflict_set_by_winner={},
        trust_by_target={},
        extractor_id_by_claim={},
    )
    return rule


def persist_norm_pack(
    *,
    cas: FileSystemCAS,
    norm_pack: NormPack,
    provision_index_artifact_ids: list[str],
    claim_set_artifact_ids: list[str],
    conflict_resolution_artifact_ids: list[str],
    trust_assessment_artifact_ids: list[str],
    selected_doc_meta_artifact_ids: tuple[str, ...] = (),
    legal_corpus_review_ref: ArtifactRef | None = None,
) -> str:
    """Persist a ``NormPack`` artifact with complete artifact-level lineage.

    Args:
        cas: Artifact store that receives the serialized NormPack.
        norm_pack: Materialized snapshot to persist.
        provision_index_artifact_ids: Provision-index inputs used for rule extraction.
        claim_set_artifact_ids: Claim-set inputs that contributed canonical claims.
        conflict_resolution_artifact_ids: Conflict-resolution artifacts attached as provenance.
        trust_assessment_artifact_ids: Trust-assessment artifacts attached as provenance.

    Returns:
        Artifact id of the persisted ``polisyos.ir.NormPack`` payload.
    """
    return str(
        persist_norm_pack_ref(
            cas=cas,
            norm_pack=norm_pack,
            provision_index_artifact_ids=provision_index_artifact_ids,
            claim_set_artifact_ids=claim_set_artifact_ids,
            conflict_resolution_artifact_ids=conflict_resolution_artifact_ids,
            trust_assessment_artifact_ids=trust_assessment_artifact_ids,
            selected_doc_meta_artifact_ids=selected_doc_meta_artifact_ids,
            legal_corpus_review_ref=legal_corpus_review_ref,
        ).artifact_id
    )


def persist_norm_pack_ref(
    *,
    cas: FileSystemCAS,
    norm_pack: NormPack,
    provision_index_artifact_ids: list[str],
    claim_set_artifact_ids: list[str],
    conflict_resolution_artifact_ids: list[str],
    trust_assessment_artifact_ids: list[str],
    selected_doc_meta_artifact_ids: tuple[str, ...] = (),
    legal_corpus_review_ref: ArtifactRef | None = None,
) -> ArtifactRef:
    """Persist a NormPack and return its exact selected CAS manifest reference."""
    inputs: list[InputRef] = []
    seen: set[tuple[str, str]] = set()

    def _append(role: str, artifact_id: str) -> None:
        key = (role, artifact_id)
        if key in seen:
            return
        seen.add(key)
        inputs.append(
            InputRef(
                artifact_id=ArtifactID.model_validate(artifact_id),
                role=role,
            )
        )

    for artifact_id in sorted(set(provision_index_artifact_ids)):
        _append("provision_index", artifact_id)
    for artifact_id in sorted(set(claim_set_artifact_ids)):
        _append("claim_set", artifact_id)
    for artifact_id in sorted(set(conflict_resolution_artifact_ids)):
        _append("conflict_resolution", artifact_id)
    for artifact_id in sorted(set(trust_assessment_artifact_ids)):
        _append("trust_assessment", artifact_id)
    for artifact_id in selected_doc_meta_artifact_ids:
        _append("selected_doc_meta", artifact_id)
    if legal_corpus_review_ref is not None:
        key = ("legal_corpus_review", str(legal_corpus_review_ref.artifact_id))
        if key not in seen:
            seen.add(key)
            inputs.append(
                input_ref_from_artifact_ref(legal_corpus_review_ref, role="legal_corpus_review")
            )

    return cas.put_json(
        norm_pack.model_dump(mode="python"),
        opts=PutOptions(
            kind=NORM_PACK_KIND,
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.ir.NormPack", version="1.0"),
            inputs=inputs or None,
        ),
        return_selected_profile=True,
    )


def emit_norm_pack_world_facts(
    *,
    norm_pack_artifact_id: str,
) -> tuple[str, list[Any]]:
    """Create world-node facts that expose a persisted NormPack artifact in materialized stores."""
    norm_pack_world_id = artifact_id_to_world_id(
        prefix="artifact",
        artifact_id=norm_pack_artifact_id,
    )
    facts = emit_world_node_facts(
        node_id=norm_pack_world_id,
        kind=NodeKind.ARTIFACT,
        label=None,
        artifact_id=norm_pack_artifact_id,
        props_ref=None,
        provenance=stable_world_provenance_v1(),
    )
    return norm_pack_world_id, facts


def emit_norm_pack_assemble_event(
    *,
    cas: FileSystemCAS,
    fact_log_root: Path,
    request: NormPackBuildRequest,
    jurisdiction_norm: str,
    as_of_norm: str,
    domain_norm: str | None,
    selected_doc_versions: list[SelectedDocVersion],
    selected_fragment_ids: list[str],
    norm_claim_ids: list[str],
    conflict_set_ids: list[str],
    trust_assessment_ids: list[str],
    claim_set_artifact_ids: list[str],
    provision_index_artifact_ids: list[str],
    conflict_resolution_artifact_ids: list[str],
    norm_pack_world_id: str,
    norm_pack_artifact_id: str,
    norm_rules: list[NormRule],
    semantic_facts: list[Any],
    segment_name: str | None,
    counts: dict[str, int],
    norm_pack_manifest_profile_sha256: str | None = None,
    selection_coverage: NormPackSelectionCoverage | None = None,
    legal_corpus_review_ref: ArtifactRef | None = None,
) -> tuple[str, str, Any]:
    """Persist an ``ASSEMBLE_NORM_PACK`` world event and the corresponding fact segment.

    Returns:
        Tuple of ``(world_event_id, world_event_artifact_id, world_segment_manifest)``.
    """
    inputs: list[WorldObjectRef] = []
    ordered_selected_doc_versions = sorted(
        selected_doc_versions, key=lambda row: (row.doc_source_id, row.doc_version_id)
    )
    for doc in ordered_selected_doc_versions:
        inputs.append(WorldObjectRef(world_id=doc.doc_version_id))
        inputs.append(WorldObjectRef(artifact_id=doc.doc_meta_artifact_id))
    for fragment_id in sorted(set(selected_fragment_ids)):
        inputs.append(WorldObjectRef(world_id=fragment_id))
    for claim_id in sorted(set(norm_claim_ids)):
        inputs.append(WorldObjectRef(world_id=claim_id))
    for conflict_set_id in sorted(set(conflict_set_ids)):
        inputs.append(WorldObjectRef(world_id=conflict_set_id))
    for trust_assessment_id in sorted(set(trust_assessment_ids)):
        inputs.append(WorldObjectRef(world_id=trust_assessment_id))
    for artifact_id in sorted(set(claim_set_artifact_ids)):
        inputs.append(WorldObjectRef(artifact_id=artifact_id))
    for artifact_id in sorted(set(provision_index_artifact_ids)):
        inputs.append(WorldObjectRef(artifact_id=artifact_id))
    for artifact_id in sorted(set(conflict_resolution_artifact_ids)):
        inputs.append(WorldObjectRef(artifact_id=artifact_id))
    if legal_corpus_review_ref is not None:
        inputs.append(WorldObjectRef(artifact_id=str(legal_corpus_review_ref.artifact_id)))

    outputs = [WorldObjectRef(world_id=norm_pack_world_id, artifact_id=norm_pack_artifact_id)]
    unresolved_norms_by_fragment: dict[str, set[str]] = {}
    rule_lineage_by_fragment_version: dict[tuple[str, str], set[tuple[str, str]]] = {}
    norm_rule_lineage: list[dict[str, Any]] = []
    for rule in norm_rules:
        rule_content_ref = stable_world_id_from_canon(
            prefix="normrule", payload=rule.model_dump(mode="json")
        )
        citations: list[dict[str, Any]] = []
        for provision in rule.provision_refs:
            citations_for_provision = provision.citations or [None]
            for citation in citations_for_provision:
                if citation is None:
                    citation_row = {
                        "provision_id": provision.provision_id,
                        "doc_id": provision.source_document,
                        "doc_version_id": provision.version,
                        "doc_version_ref": None,
                        "fragment_id": provision.provision_id,
                        "text_hash": None,
                        "evidence_ref": None,
                        "provenance_ref": None,
                    }
                else:
                    citation_row = {
                        "provision_id": provision.provision_id,
                        "doc_id": citation.doc.doc_id,
                        "doc_version_id": citation.doc.doc_version_id,
                        "doc_version_ref": citation.doc.doc_version_ref,
                        "fragment_id": citation.fragment_id,
                        "text_hash": citation.text_hash,
                        "evidence_ref": citation.evidence_ref,
                        "provenance_ref": citation.provenance_ref,
                    }
                citations.append(citation_row)
                fragment_id = citation_row["fragment_id"]
                source_version = citation_row["doc_version_id"]
                if fragment_id and source_version:
                    rule_lineage_by_fragment_version.setdefault(
                        (fragment_id, source_version), set()
                    ).add((rule.norm_id, rule_content_ref))
                elif fragment_id:
                    unresolved_norms_by_fragment.setdefault(fragment_id, set()).add(rule.norm_id)
        citations.sort(
            key=lambda row: (
                str(row["doc_version_id"] or row["doc_version_ref"] or ""),
                str(row["fragment_id"] or ""),
                str(row["text_hash"] or ""),
                str(row["evidence_ref"] or ""),
                str(row["provenance_ref"] or ""),
                str(row["provision_id"]),
            )
        )
        norm_rule_lineage.append(
            {
                "norm_id": rule.norm_id,
                "rule_type": rule.rule_type.value,
                "rule_content_ref": rule_content_ref,
                "source_citations": citations,
                "source_citation_count": len(citations),
            }
        )
    norm_rule_lineage.sort(key=lambda row: str(row["norm_id"]))
    coverage = selection_coverage
    review = coverage.legal_corpus_review if coverage is not None else None
    complete_review = bool(
        coverage is not None
        and coverage.documents.status == "complete"
        and coverage.provisions.status == "complete"
        and coverage.source_census_status == "complete"
        and review is not None
        and isinstance(norm_pack_manifest_profile_sha256, str)
        and re.fullmatch(r"sha256:[0-9a-f]{64}", norm_pack_manifest_profile_sha256) is not None
        and review.expected_requirement_ids
        and len(review.expected_requirement_ids) == len(set(review.expected_requirement_ids))
        and review.action_ids
        and tuple(action for action, _ in review.action_coverage) == review.action_ids
        and all(status == "verified_source_basis" for _, status in review.action_coverage)
        and set(review.expected_requirement_ids) == set(review.verified_requirement_ids)
        and set(review.expected_requirement_ids) == set(review.selected_requirement_ids)
        and not review.unverified_requirements
        and {row.requirement_id for row in review.reviewed_provisions}
        == set(review.expected_requirement_ids)
        and all(row.status == "verified" for row in review.reviewed_provisions)
    )
    requirement_lineage = []
    if review is not None:
        for row in sorted(review.reviewed_provisions, key=lambda item: item.requirement_id):
            applied_norm_lineage = sorted(
                (
                    {"norm_id": norm_id, "rule_content_ref": rule_content_ref}
                    for fragment_id in row.selected_fragment_ids
                    for source_version in (row.doc_version_id,)
                    if source_version is not None
                    for norm_id, rule_content_ref in rule_lineage_by_fragment_version.get(
                        (fragment_id, source_version), set()
                    )
                ),
                key=lambda item: (item["norm_id"], item["rule_content_ref"]),
            )
            applied_norm_ids = sorted({item["norm_id"] for item in applied_norm_lineage})
            unresolved_norm_ids = sorted(
                {
                    norm_id
                    for fragment_id in row.selected_fragment_ids
                    for norm_id in unresolved_norms_by_fragment.get(fragment_id, set())
                }
            )
            if complete_review and applied_norm_ids:
                disposition = "applied"
                negative_basis = None
            elif complete_review and unresolved_norm_ids:
                disposition = "not_established"
                negative_basis = None
            elif complete_review:
                disposition = "reviewed_no_norm_rule_emitted"
                negative_basis = {
                    "status": "scoped_complete_review",
                    "reason": "No emitted NormRule cites this reviewed provision's selected fragments.",
                    "review_ref_identity": list(review.review_ref_identity),
                    "profile_ref_identity": list(review.profile_ref_identity),
                    "expected_requirement_ids": list(review.expected_requirement_ids),
                    "selected_fragment_ids": list(row.selected_fragment_ids),
                    "reviewed_provision_status": row.status,
                }
            else:
                disposition = "not_established"
                negative_basis = None
            requirement_lineage.append(
                {
                    "requirement_id": row.requirement_id,
                    "doc_source_id": row.doc_source_id,
                    "doc_version_id": row.doc_version_id,
                    "target_provision_id": row.target_provision_id,
                    "relation_ref_identity": (
                        list(row.relation_ref_identity)
                        if row.relation_ref_identity is not None
                        else None
                    ),
                    "span_offset_start": row.span_offset_start,
                    "span_offset_end": row.span_offset_end,
                    "candidate_fragment_ids": list(row.candidate_fragment_ids),
                    "selected_fragment_ids": list(row.selected_fragment_ids),
                    "reviewed_status": row.status,
                    "reason_code": row.reason_code,
                    "applied_norm_ids": applied_norm_ids,
                    "applied_norm_lineage": applied_norm_lineage,
                    "unresolved_norm_ids": unresolved_norm_ids,
                    "disposition": disposition,
                    "negative_basis": negative_basis,
                }
            )
    props = {
        "pipeline": ASSEMBLY_PIPELINE_ID,
        "norm_pack_replay_lineage_version": "norm_pack_requirement_lineage.v1",
        "norm_pack_artifact_ref": str(norm_pack_artifact_id),
        "norm_pack_manifest_profile_sha256": norm_pack_manifest_profile_sha256,
        "norm_rule_lineage": norm_rule_lineage,
        "norm_pack_requirement_lineage": requirement_lineage,
        "norm_pack_review_completeness": "complete" if complete_review else "not_established",
        "jurisdiction": jurisdiction_norm,
        "as_of": as_of_norm,
        "domain": domain_norm,
        "selection_policy_id": request.selection_policy_id,
        "conflict_policy_id": request.conflict_policy_id,
        "trust_policy_id": request.trust_policy_id,
        "counts": counts,
        "selected_doc_versions": [asdict(row) for row in ordered_selected_doc_versions],
        "selection_coverage": (
            asdict(selection_coverage)
            if selection_coverage is not None
            else {"status": "not_established"}
        ),
    }
    event = build_deterministic_world_event(
        event_kind=EventKind.ASSEMBLE_NORM_PACK,
        agent_id="prov.agent.lex_normpack",
        agent_type=ProvAgentType.SYSTEM,
        agent_label="Lex NormPack",
        activity_id="prov.activity.lex_normpack.assemble",
        activity_type=ProvActivityType.ASSEMBLE_NORM_PACK,
        activity_label="Assemble norm pack",
        inputs=inputs,
        outputs=outputs,
        props=props,
    )
    event_id = event.event_id
    facts = list(semantic_facts)
    event_artifact_id = persist_world_event_with_facts(cas=cas, event=event, facts=facts)

    manifest = write_world_fact_segment(
        facts,
        fact_log_root=fact_log_root,
        segment_name=segment_name or "lex_normpack_assemble",
    )
    append_world_segment_index(manifest, fact_log_root=fact_log_root)

    return event_id, event_artifact_id, manifest


def assemble_norm_pack(
    *,
    cas: FileSystemCAS,
    fact_log_root: Path,
    request: NormPackBuildRequest,
    db: SimulationDB | None = None,
    segment_name: str | None = None,
    legal_corpus_trust: LegalCorpusTrust | None = None,
) -> NormPackBuildResult:
    """Build and persist a NormPack snapshot for one jurisdiction/date/domain slice.

    The assembler prefers explicit ``claim_set_artifact_ids`` when provided, otherwise it resolves
    active document versions from the corpus and extracts claims from selected provisions. Static
    provider outputs are used only when no local documents or claim sets are available.
    """
    normalized_request, jurisdiction_norm, as_of_norm, domain_norm = _normalize_request(request)
    legal_corpus_context = _read_legal_corpus_context(
        cas=cas,
        request=normalized_request,
        legal_corpus_trust=legal_corpus_trust,
        jurisdiction_norm=jurisdiction_norm,
        as_of_norm=as_of_norm,
        domain_norm=domain_norm,
    )
    if (
        legal_corpus_context is not None
        and normalized_request.doc_source_ids is None
        and normalized_request.claim_set_artifact_ids is None
    ):
        reviewed_rows = {row.requirement_id: row for row in legal_corpus_context.segment.rows}
        reviewed_doc_source_ids = sorted(
            {
                reviewed_rows[requirement_id].relation.source_use.source_id
                for requirement_id in legal_corpus_context.expected_requirement_ids
                if requirement_id in reviewed_rows
                and reviewed_rows[requirement_id].status == "verified"
                and reviewed_rows[requirement_id].relation is not None
            }
        )
        normalized_request = replace(normalized_request, doc_source_ids=reviewed_doc_source_ids)
    run_suffix = datetime.now(UTC).strftime("%Y%m%d%H%M%S%f")

    warnings: list[str] = []
    if normalized_request.budgets.max_docs == 0:
        warnings.append("warning:max_docs_zero")
    if normalized_request.budgets.max_provisions == 0:
        warnings.append("warning:max_provisions_zero")
    if normalized_request.budgets.max_claims == 0:
        warnings.append("warning:max_claims_zero")

    components_index, _ = build_components_index(
        groups=[
            ENTRY_POINT_GROUP_LEX_NORMPACKS,
            ENTRY_POINT_GROUP_NORM_PACK_PROVIDERS,
            ENTRY_POINT_GROUP_SCHOLAR_EXTRACTORS,
            ENTRY_POINT_GROUP_LEX_EXTRACTORS,
        ],
        include_dev_scan=True,
    )

    provider_bootstrap = discover_and_bootstrap_providers(components_index=components_index)
    if provider_bootstrap.errors:
        warnings.extend(
            [
                f"warning:normpack_provider_bootstrap_error:{msg}"
                for msg in provider_bootstrap.errors
            ]
        )

    direct_claim_set_artifact_ids = sorted(set(normalized_request.claim_set_artifact_ids or []))
    doc_source_ids: list[str] = []
    doc_source_selection: DocSourceSelection | None = None
    if not direct_claim_set_artifact_ids:
        doc_source_selection = select_doc_sources(
            cas=cas,
            fact_log_root=fact_log_root,
            request=normalized_request,
            selection_ledger=True,
        )
        doc_source_ids = list(doc_source_selection.selected)

    provider_record = get_norm_pack_provider_registry().resolve(
        jurisdiction=jurisdiction_norm,
        domain=domain_norm,
    )
    if (
        provider_record is not None
        and not doc_source_ids
        and not direct_claim_set_artifact_ids
        and legal_corpus_context is None
    ):
        try:
            provided = provider_record.provider.get_static_norm_pack(
                cas,
                jurisdiction=jurisdiction_norm,
                domain=domain_norm,
                as_of=as_of_norm,
            )
            norm_pack_artifact_id: str
            norm_pack: NormPack
            if isinstance(provided, ArtifactRef):
                norm_pack_artifact_id = str(provided.artifact_id)
                payload = load_json_artifact(cas, norm_pack_artifact_id)
                norm_pack = NormPack.model_validate(payload)
            elif isinstance(provided, str):
                norm_pack_artifact_id = provided
                payload = load_json_artifact(cas, norm_pack_artifact_id)
                norm_pack = NormPack.model_validate(payload)
            else:
                norm_pack = (
                    provided
                    if isinstance(provided, NormPack)
                    else NormPack.model_validate(provided)
                )
                norm_pack_artifact_id = persist_norm_pack(
                    cas=cas,
                    norm_pack=norm_pack,
                    provision_index_artifact_ids=[],
                    claim_set_artifact_ids=[],
                    conflict_resolution_artifact_ids=[],
                    trust_assessment_artifact_ids=[],
                )

            norm_pack_world_id, semantic_facts = emit_norm_pack_world_facts(
                norm_pack_artifact_id=norm_pack_artifact_id,
            )
            counts = {
                "docs": 0,
                "provisions": 0,
                "claims": 0,
                "conflicts": 0,
                "rules": len(norm_pack.norms),
            }
            world_event_id, world_event_artifact_id, world_segment_manifest = (
                emit_norm_pack_assemble_event(
                    cas=cas,
                    fact_log_root=fact_log_root,
                    request=normalized_request,
                    jurisdiction_norm=jurisdiction_norm,
                    as_of_norm=as_of_norm,
                    domain_norm=domain_norm,
                    selected_doc_versions=[],
                    selected_fragment_ids=[],
                    norm_claim_ids=[],
                    conflict_set_ids=[],
                    trust_assessment_ids=[],
                    claim_set_artifact_ids=[],
                    provision_index_artifact_ids=[],
                    conflict_resolution_artifact_ids=[],
                    norm_pack_world_id=norm_pack_world_id,
                    semantic_facts=semantic_facts,
                    segment_name=segment_name or f"lex_normpack_provider_{run_suffix}",
                    counts=counts,
                )
            )
            provider_warnings = sorted(set(warnings))
            return NormPackBuildResult(
                request=normalized_request,
                jurisdiction_norm=jurisdiction_norm,
                as_of_norm=as_of_norm,
                domain_norm=domain_norm,
                selected_doc_versions=[],
                selected_fragment_ids=[],
                claim_set_artifact_ids=[],
                norm_claim_ids=[],
                conflict_set_ids=[],
                conflict_resolution_artifact_ids=[],
                trust_assessment_ids=[],
                norm_pack_artifact_id=norm_pack_artifact_id,
                norm_pack_world_id=norm_pack_world_id,
                world_event_id=world_event_id,
                world_event_artifact_id=world_event_artifact_id,
                world_segment_manifest=world_segment_manifest,
                built_by=f"provider:{provider_record.component_id}",
                warnings=provider_warnings,
            )
        except Exception as exc:
            warnings.append(
                f"warning:normpack_provider_failed:{provider_record.component_id}:{exc}"
            )
    elif provider_record is not None and legal_corpus_context is not None:
        warnings.append(
            "warning:normpack_provider_skipped_legal_corpus_review_present:"
            f"{provider_record.component_id}"
        )
    elif provider_record is not None and (doc_source_ids or direct_claim_set_artifact_ids):
        warnings.append(
            f"warning:normpack_provider_skipped_local_docs_present:{provider_record.component_id}"
        )

    extractor_bootstrap = discover_and_bootstrap_extractors(components_index=components_index)
    if extractor_bootstrap.errors:
        warnings.extend(
            [f"warning:extractor_bootstrap_error:{msg}" for msg in extractor_bootstrap.errors]
        )

    selected_provisions: list[ProvisionSelection] = []
    provision_candidate_ids: list[str] | None = None
    provision_omitted_ids: list[str] | None = None
    reviewed_provision_mapping: dict[str, _ReviewedProvisionMapping] = {}
    reviewed_relation_spans = (
        _reviewed_relation_spans(legal_corpus_context) if legal_corpus_context is not None else None
    )
    provision_warnings: list[str] = []
    source_warnings: list[str] = []
    claim_extraction_warnings: list[str] | None = None
    if direct_claim_set_artifact_ids:
        (
            selected_doc_versions,
            selected_fragment_ids,
            claim_set_artifact_ids,
            norm_claim_ids,
            provision_index_artifact_ids,
            claim_set_warnings,
        ) = _select_claim_sets(
            cas=cas,
            claim_set_artifact_ids=direct_claim_set_artifact_ids,
            jurisdiction_norm=jurisdiction_norm,
            domain_norm=domain_norm,
            as_of_norm=as_of_norm,
        )
        warnings.extend(claim_set_warnings)
        if normalized_request.doc_source_ids:
            warnings.append("warning:doc_source_ids_ignored_in_claim_set_mode")
    else:
        selected_doc_versions, source_warnings = select_active_doc_versions(
            cas=cas,
            fact_log_root=fact_log_root,
            request=normalized_request,
            jurisdiction_norm=jurisdiction_norm,
            as_of_norm=as_of_norm,
            doc_source_ids=doc_source_ids,
        )
        warnings.extend(source_warnings)

        if not selected_doc_versions:
            warnings.append("warning:no_doc_versions_selected")

        (
            selected_provisions,
            selected_fragment_ids,
            provision_warnings,
            provision_omitted_ids,
            reviewed_provision_mapping,
        ) = _select_provisions(
            cas=cas,
            selected_doc_versions=selected_doc_versions,
            domain_norm=domain_norm,
            max_provisions=normalized_request.budgets.max_provisions,
            reviewed_relation_spans=reviewed_relation_spans,
        )
        warnings.extend(provision_warnings)
        provision_candidate_ids = sorted(set(selected_fragment_ids).union(provision_omitted_ids))

        if not selected_fragment_ids:
            warnings.append("warning:no_provisions_selected")

        provision_index_artifact_ids = sorted(
            {row.provision_index_artifact_id for row in selected_provisions}
        )

        extract_result = extract_norm_claims(
            cas=cas,
            fact_log_root=fact_log_root,
            jurisdiction_norm=jurisdiction_norm,
            domain_norm=domain_norm,
            extractor_id=DEFAULT_EXTRACTOR_ID,
            provisions=selected_provisions,
            max_claims=normalized_request.budgets.max_claims,
            normalize_claim_sets=True,
            segment_name=f"lex_normpack_extract_claims_{run_suffix}",
        )
        claim_extraction_warnings = list(extract_result.warnings)
        warnings.extend(extract_result.warnings)

        claim_set_artifact_ids = sorted(set(extract_result.claim_set_artifact_ids))
        norm_claim_ids = sorted(set(extract_result.claim_ids))
    if not selected_doc_versions:
        warnings.append("warning:no_doc_versions_selected")
    if not selected_fragment_ids:
        warnings.append("warning:no_provisions_selected")
    if not norm_claim_ids:
        warnings.append("warning:no_norm_claims_selected")

    conflict_set_ids: list[str] = []
    conflict_set_artifact_ids: list[str] = []
    conflict_resolution_artifact_ids: list[str] = []
    trust_assessment_ids: list[str] = []
    trust_assessment_artifact_ids_by_id: dict[str, str] = {}
    winner_by_conflict_set: dict[str, str] = {}

    if norm_claim_ids:
        resolve_result = resolve_conflicts(
            cas=cas,
            fact_log_root=fact_log_root,
            db=db,
            conflict_set_ids=None,
            claim_ids=norm_claim_ids,
            claim_set_artifact_ids=claim_set_artifact_ids,
            policy_id=normalized_request.conflict_policy_id,
            segment_name=f"lex_normpack_resolve_conflicts_{run_suffix}",
        )
        conflict_set_ids = sorted(set(resolve_result.conflict_set_ids))
        conflict_set_artifact_ids = sorted(set(resolve_result.conflict_set_artifact_ids))
        winner_by_conflict_set = dict(resolve_result.winner_by_conflict_set)
        conflict_resolution_artifact_ids = sorted(
            set(resolve_result.conflict_resolution_artifact_ids)
        )
        trust_assessment_ids = sorted(set(resolve_result.trust_assessment_ids))
        trust_assessment_artifact_ids_by_id = dict(
            resolve_result.trust_assessment_artifact_ids_by_id
        )

    conflict_sets_by_id = _load_conflict_sets(
        cas=cas,
        conflict_set_artifact_ids=conflict_set_artifact_ids,
    )

    canonical_claim_ids, conflict_set_by_winner = _build_canonical_claim_ids(
        claim_ids=norm_claim_ids,
        conflict_sets_by_id=conflict_sets_by_id,
        winner_by_conflict_set=winner_by_conflict_set,
    )

    claim_artifact_ids_by_id = claim_artifact_ids_by_claim_id(
        cas=cas,
        claim_set_artifact_ids=claim_set_artifact_ids,
    )
    claims_by_id = _load_claims_by_id(
        cas=cas,
        claim_ids=canonical_claim_ids,
        claim_artifact_ids_by_id=claim_artifact_ids_by_id,
    )

    trust_by_target = _trust_by_target(
        cas=cas,
        trust_assessment_artifact_ids_by_id=trust_assessment_artifact_ids_by_id,
    )
    extractor_id_by_claim = _extractor_ids_by_claim(
        cas=cas,
        claim_set_artifact_ids=claim_set_artifact_ids,
    )

    norm_rules = claims_to_norm_rules(
        claims_by_id=claims_by_id,
        canonical_claim_ids=canonical_claim_ids,
        jurisdiction_norm=jurisdiction_norm,
        conflict_set_by_winner=conflict_set_by_winner,
        trust_by_target=trust_by_target,
        extractor_id_by_claim=extractor_id_by_claim,
    )

    selected_doc_source_ids = sorted({row.doc_source_id for row in selected_doc_versions})
    selected_doc_version_ids = sorted({row.doc_version_id for row in selected_doc_versions})
    selected_doc_version_rows = [
        asdict(row)
        for row in sorted(
            selected_doc_versions,
            key=lambda item: (item.doc_source_id, item.doc_version_id),
        )
    ]
    document_selection_reasons = set(_warning_reason_codes(source_warnings))
    document_selection_status: str | None = None
    if doc_source_selection is None or doc_source_selection.census_status == "not_established":
        document_selection_status = "not_established"
        document_selection_reasons.add("source_census_not_established")
    else:
        selection_incomplete = (
            doc_source_selection.census_status == "limited"
            or bool(doc_source_selection.omitted_ids)
            or set(selected_doc_source_ids) != set(doc_source_selection.selected)
        )
        document_selection_status = "limited" if selection_incomplete else "complete"
        if doc_source_selection.census_status == "limited":
            document_selection_reasons.add("source_census_limited")
        if doc_source_selection.omitted_ids:
            document_selection_reasons.add("max_docs_truncated")
        if set(selected_doc_source_ids) != set(doc_source_selection.selected):
            document_selection_reasons.add("source_selection_incomplete")
    algorithm_versions = {
        "norm_claim_extractor_id": DEFAULT_EXTRACTOR_ID,
        "claims_normalize_version": (
            CLAIMS_NORMALIZE_VERSION if claim_set_artifact_ids else "none"
        ),
        "conflict_trust_algorithm_version": CONFLICT_TRUST_ALGORITHM_VERSION,
        "conflict_resolution_algorithm_version": CONFLICT_RESOLUTION_ALGORITHM_VERSION,
    }
    legal_corpus_review_binding: NormPackLegalCorpusReview | None = None
    if legal_corpus_context is not None:
        document_coverage, legal_corpus_review_binding = _legal_corpus_review_coverage(
            context=legal_corpus_context,
            selected_doc_versions=selected_doc_versions,
            doc_source_selection=doc_source_selection,
            reviewed_provision_mapping=reviewed_provision_mapping,
        )
        if document_coverage.status == "limited":
            warnings.append("warning:legal_corpus_review_selection_limited")
    else:
        document_coverage = _coverage_slice(
            candidate_ids=(
                list(doc_source_selection.candidate_ids)
                if doc_source_selection is not None
                and doc_source_selection.census_status != "not_established"
                else None
            ),
            selected_ids=selected_doc_source_ids,
            reason_codes=tuple(sorted(document_selection_reasons)),
            candidate_count=(
                doc_source_selection.candidate_total
                if doc_source_selection is not None
                and doc_source_selection.census_status != "not_established"
                else None
            ),
            status=document_selection_status,
            rejection_reasons=tuple(
                sorted(
                    {
                        (item.doc_source_id, item.reason_code)
                        for item in (
                            doc_source_selection.rejection_reasons
                            if doc_source_selection is not None
                            else ()
                        )
                    }
                )
            ),
        )
    provision_reasons = set(_warning_reason_codes(provision_warnings))
    if document_coverage.status == "limited":
        provision_reasons.add("document_selection_limited")
    provision_rejection_reasons: tuple[tuple[str, str], ...] = ()
    if legal_corpus_review_binding is not None:
        provision_candidate_ids = sorted(
            {
                fragment_id
                for row in legal_corpus_review_binding.reviewed_provisions
                for fragment_id in row.candidate_fragment_ids
            }
        )
        provision_rejection_reasons = tuple(
            sorted(
                (row.requirement_id, row.reason_code)
                for row in legal_corpus_review_binding.reviewed_provisions
                if row.status == "limited" and row.reason_code is not None
            )
        )
        if provision_rejection_reasons:
            provision_reasons.add("reviewed_provision_selection_limited")
        if provision_omitted_ids:
            provision_reasons.add("max_provisions_truncated")
    provision_coverage = _coverage_slice(
        candidate_ids=provision_candidate_ids,
        selected_ids=selected_fragment_ids,
        reason_codes=tuple(sorted(provision_reasons)),
        rejection_reasons=provision_rejection_reasons,
        candidate_count=(
            len(provision_candidate_ids) if provision_candidate_ids is not None else None
        ),
    )
    claim_reasons = set(_warning_reason_codes(claim_extraction_warnings or []))
    claim_candidate_ids: list[str] | None = None
    claim_selected_ids = norm_claim_ids
    claim_candidate_count: int | None = None
    if claim_extraction_warnings is not None:
        claim_candidate_ids = extract_result.candidate_claim_ids
        claim_selected_ids = extract_result.raw_claim_ids
        claim_candidate_count = len(claim_candidate_ids)
        if extract_result.omitted_claim_ids:
            claim_reasons.add("max_claims_truncated")
    if provision_coverage.status == "limited":
        claim_reasons.add("provision_selection_limited")
    claim_coverage = _coverage_slice(
        candidate_ids=claim_candidate_ids,
        selected_ids=claim_selected_ids,
        candidate_count=claim_candidate_count,
        reason_codes=tuple(sorted(claim_reasons)),
        status=(
            "limited"
            if claim_extraction_warnings is not None and extract_result.omitted_claim_ids
            else None
        ),
    )
    selection_coverage = NormPackSelectionCoverage(
        documents=document_coverage,
        provisions=provision_coverage,
        claims=claim_coverage,
        selection_policy_id=normalized_request.selection_policy_id,
        source_snapshot_refs=tuple(
            sorted(
                {
                    *[
                        row.doc_meta_artifact_id
                        for row in selected_doc_versions
                        if row.doc_meta_artifact_id
                    ],
                    *[
                        row.used_version_index_artifact_id
                        for row in selected_doc_versions
                        if row.used_version_index_artifact_id
                    ],
                    *(
                        [
                            legal_corpus_review_binding.review_ref_identity[0],
                            legal_corpus_review_binding.profile_ref_identity[0],
                            *[
                                row.relation_ref_identity[0]
                                for row in legal_corpus_review_binding.verified_relation_versions
                            ],
                        ]
                        if legal_corpus_review_binding is not None
                        else []
                    ),
                    *provision_index_artifact_ids,
                    *claim_set_artifact_ids,
                }
            )
        ),
        rule_ids=tuple(
            sorted(
                {
                    normalized_request.selection_policy_id,
                    normalized_request.conflict_policy_id,
                    normalized_request.trust_policy_id,
                    *algorithm_versions.values(),
                    *(
                        {"legal_corpus_review_bridge_v1"}
                        if legal_corpus_review_binding is not None
                        else set()
                    ),
                }
            )
        ),
        source_census_status=(
            ("complete" if document_coverage.status == "complete" else "limited")
            if legal_corpus_review_binding is not None
            else (
                doc_source_selection.census_status
                if doc_source_selection is not None
                else "not_established"
            )
        ),
        source_census_basis=(
            "legal_corpus_review"
            if legal_corpus_review_binding is not None
            else (doc_source_selection.census_basis if doc_source_selection is not None else None)
        ),
        legal_corpus_review=legal_corpus_review_binding,
    )

    pack_id_payload = {
        "request": {
            "jurisdiction": jurisdiction_norm,
            "as_of": as_of_norm,
            "domain": domain_norm,
        },
        "selection_policy_id": normalized_request.selection_policy_id,
        "conflict_policy_id": normalized_request.conflict_policy_id,
        "trust_policy_id": normalized_request.trust_policy_id,
        "selected_doc_version_ids": selected_doc_version_ids,
        "selected_doc_versions": selected_doc_version_rows,
        "canonical_claim_ids": canonical_claim_ids,
        "algorithm_versions": algorithm_versions,
        "selection_coverage": asdict(selection_coverage),
    }
    pack_id = stable_world_id_from_canon(prefix="normpack", payload=pack_id_payload)

    metadata_warnings = sorted(set(warnings))
    norm_pack = NormPack(
        pack_id=pack_id,
        jurisdiction=jurisdiction_norm,
        effective_date=as_of_norm,
        norms=norm_rules,
        metadata={
            "selection_policy_id": normalized_request.selection_policy_id,
            "conflict_policy_id": normalized_request.conflict_policy_id,
            "trust_policy_id": normalized_request.trust_policy_id,
            "domain": domain_norm,
            "source_doc_version_ids": selected_doc_version_ids,
            "source_doc_source_ids": selected_doc_source_ids,
            "selected_doc_versions": selected_doc_version_rows,
            "source_fragment_ids": selected_fragment_ids,
            "algorithm_versions": algorithm_versions,
            "budgets": asdict(normalized_request.budgets),
            "selection_coverage": asdict(selection_coverage),
            "selection_coverage_status": selection_coverage.status,
            "actual_counts": {
                "docs": len(selected_doc_versions),
                "provisions": len(selected_fragment_ids),
                "claims": len(norm_claim_ids),
                "canonical_claims": len(canonical_claim_ids),
                "conflicts": len(conflict_set_ids),
                "rules": len(norm_rules),
            },
            "warnings": metadata_warnings,
        },
    )

    trust_assessment_artifact_ids = [
        trust_assessment_artifact_ids_by_id[trust_id]
        for trust_id in sorted(trust_assessment_artifact_ids_by_id)
    ]
    norm_pack_ref = persist_norm_pack_ref(
        cas=cas,
        norm_pack=norm_pack,
        provision_index_artifact_ids=provision_index_artifact_ids,
        claim_set_artifact_ids=claim_set_artifact_ids,
        conflict_resolution_artifact_ids=conflict_resolution_artifact_ids,
        trust_assessment_artifact_ids=trust_assessment_artifact_ids,
        selected_doc_meta_artifact_ids=tuple(
            sorted({row.doc_meta_artifact_id for row in selected_doc_versions})
        ),
        legal_corpus_review_ref=normalized_request.legal_corpus_review_ref,
    )
    norm_pack_artifact_id = str(norm_pack_ref.artifact_id)

    norm_pack_world_id, semantic_facts = emit_norm_pack_world_facts(
        norm_pack_artifact_id=norm_pack_artifact_id,
    )

    counts = {
        "docs": len(selected_doc_versions),
        "provisions": len(selected_fragment_ids),
        "claims": len(norm_claim_ids),
        "conflicts": len(conflict_set_ids),
        "rules": len(norm_rules),
    }
    world_event_id, world_event_artifact_id, world_segment_manifest = emit_norm_pack_assemble_event(
        cas=cas,
        fact_log_root=fact_log_root,
        request=normalized_request,
        jurisdiction_norm=jurisdiction_norm,
        as_of_norm=as_of_norm,
        domain_norm=domain_norm,
        selected_doc_versions=selected_doc_versions,
        selected_fragment_ids=selected_fragment_ids,
        norm_claim_ids=norm_claim_ids,
        conflict_set_ids=conflict_set_ids,
        trust_assessment_ids=trust_assessment_ids,
        claim_set_artifact_ids=claim_set_artifact_ids,
        provision_index_artifact_ids=provision_index_artifact_ids,
        conflict_resolution_artifact_ids=conflict_resolution_artifact_ids,
        norm_pack_world_id=norm_pack_world_id,
        norm_pack_artifact_id=norm_pack_artifact_id,
        norm_pack_manifest_profile_sha256=norm_pack_ref.manifest_profile_sha256,
        norm_rules=norm_pack.norms,
        semantic_facts=semantic_facts,
        segment_name=segment_name or f"lex_normpack_assemble_{run_suffix}",
        counts=counts,
        selection_coverage=selection_coverage,
        legal_corpus_review_ref=normalized_request.legal_corpus_review_ref,
    )

    return NormPackBuildResult(
        request=normalized_request,
        jurisdiction_norm=jurisdiction_norm,
        as_of_norm=as_of_norm,
        domain_norm=domain_norm,
        selected_doc_versions=selected_doc_versions,
        selected_fragment_ids=selected_fragment_ids,
        claim_set_artifact_ids=claim_set_artifact_ids,
        norm_claim_ids=norm_claim_ids,
        conflict_set_ids=conflict_set_ids,
        conflict_resolution_artifact_ids=conflict_resolution_artifact_ids,
        trust_assessment_ids=trust_assessment_ids,
        norm_pack_artifact_id=norm_pack_artifact_id,
        norm_pack_world_id=norm_pack_world_id,
        world_event_id=world_event_id,
        world_event_artifact_id=world_event_artifact_id,
        world_segment_manifest=world_segment_manifest,
        built_by=f"pipeline:{ASSEMBLY_PIPELINE_ID}",
        warnings=metadata_warnings,
        selection_coverage=selection_coverage,
    )


__all__ = [
    "assemble_norm_pack",
    "claims_to_norm_rules",
    "emit_norm_pack_assemble_event",
    "emit_norm_pack_world_facts",
    "persist_norm_pack",
    "project_claim_norm_rule",
]
