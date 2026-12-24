"""Persist a candidate NormPack report bound to a replayed legal-corpus review."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path
from typing import Any

from polisyos.core.artifacts import (
    ArtifactID,
    ArtifactRef,
    FileSystemCAS,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    artifact_manifest_profile_sha256,
    artifact_ref_identity_key,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
)
from polisyos.core.canon import CanonSpec
from polisyos.ir.loading.norm_pack import NormPack
from polisyos.lex.api import assemble_norm_pack
from polisyos.lex.normpack.applicability_report import build_normative_applicability_report
from polisyos.lex.normpack.corpus_review import (
    LegalCorpusRead,
    LegalCorpusTrust,
    read_legal_corpus_review,
)
from polisyos.lex.normpack.policies import NORM_PACK_KIND
from polisyos.lex.normpack.types import NormPackBuildRequest, NormPackBuildResult

_REPORT_KIND = "lex.normative_applicability_report"
_REPORT_SCHEMA = SchemaInfo(name="polisyos.lex.NormativeApplicabilityReport", version="1.0")
_PRODUCER = ProducerInfo(component="polisyos.lex.normpack.reviewed_report", version="1.0")


@dataclass(frozen=True)
class ReviewedNormativeApplicabilityResult:
    """Return the bound assembly, exact corpus read, and saved candidate report."""

    norm_pack_result: NormPackBuildResult
    legal_corpus_read: LegalCorpusRead
    norm_pack_ref: ArtifactRef
    report: dict[str, Any]
    report_ref: ArtifactRef


def _selected_segment(read: LegalCorpusRead, as_of: str) -> Any:
    day = date.fromisoformat(as_of)
    matches = [segment for segment in read.segments if segment.start <= day < segment.end]
    if len(matches) != 1:
        raise ValueError("reviewed_normpack_report_segment_not_unique")
    return matches[0]


def _assert_review_binding(
    *,
    request: NormPackBuildRequest,
    read: LegalCorpusRead,
    result: NormPackBuildResult,
) -> None:
    """Check that the persisted NormPack binding names this exact review/action slice."""
    review_ref = request.legal_corpus_review_ref
    if review_ref is None:
        raise ValueError("reviewed_normpack_report_review_ref_required")
    action_ids = tuple(sorted(request.legal_corpus_action_ids))
    if not action_ids:
        raise ValueError("reviewed_normpack_report_action_ids_required")

    binding = result.selection_coverage.legal_corpus_review
    if binding is None:
        raise ValueError("reviewed_normpack_report_assembly_binding_missing")
    if binding.review_ref_identity != artifact_ref_identity_key(review_ref):
        raise ValueError("reviewed_normpack_report_review_ref_mismatch")
    if binding.profile_ref_identity != artifact_ref_identity_key(read.request.profile_ref):
        raise ValueError("reviewed_normpack_report_profile_ref_mismatch")
    if binding.action_ids != action_ids:
        raise ValueError("reviewed_normpack_report_action_scope_mismatch")
    if (binding.jurisdiction, binding.domain) != (read.scope.jurisdiction, read.scope.domain):
        raise ValueError("reviewed_normpack_report_profile_scope_mismatch")

    segment = _selected_segment(read, request.as_of)
    if (binding.segment_start, binding.segment_end) != (
        segment.start.isoformat(),
        segment.end.isoformat(),
    ):
        raise ValueError("reviewed_normpack_report_segment_mismatch")
    expected_ids = tuple(
        sorted(
            {
                requirement_id
                for action_id in action_ids
                for requirement_id in segment.required_by_action.get(action_id, ())
            }
        )
    )
    if binding.expected_requirement_ids != expected_ids:
        raise ValueError("reviewed_normpack_report_denominator_mismatch")
    expected_coverage = tuple(
        sorted(
            (action_id, segment.action_coverage[action_id])
            for action_id in action_ids
            if action_id in segment.action_coverage
        )
    )
    if binding.action_coverage != expected_coverage or len(expected_coverage) != len(action_ids):
        raise ValueError("reviewed_normpack_report_action_coverage_mismatch")

    selected_pairs = {
        (row.doc_source_id, row.doc_version_id) for row in result.selected_doc_versions
    }
    by_requirement = {row.requirement_id: row for row in binding.verified_relation_versions}
    if not set(binding.selected_requirement_ids).issubset(by_requirement):
        raise ValueError("reviewed_normpack_report_selected_requirement_missing")
    if any(
        (
            by_requirement[requirement_id].doc_source_id,
            by_requirement[requirement_id].doc_version_id,
        )
        not in selected_pairs
        for requirement_id in binding.selected_requirement_ids
    ):
        raise ValueError("reviewed_normpack_report_selected_version_mismatch")


def _exact_norm_pack_ref(cas: FileSystemCAS, artifact_id: str) -> ArtifactRef:
    ref = ArtifactRef(
        artifact_id=ArtifactID.model_validate(artifact_id),
        kind=NORM_PACK_KIND,
        media_type="application/json",
    )
    manifest = cas.get_manifest(ref)
    return ref.model_copy(
        update={"manifest_profile_sha256": artifact_manifest_profile_sha256(manifest)}
    )


def build_reviewed_normative_applicability_report(
    *,
    cas: FileSystemCAS,
    fact_log_root: Path,
    request: NormPackBuildRequest,
    legal_corpus_trust: LegalCorpusTrust,
) -> ReviewedNormativeApplicabilityResult:
    """Replay a bounded review, assemble matching source versions, and persist one report.

    The report keeps source coverage separate from candidate norms and publication authority.
    """
    review_ref = request.legal_corpus_review_ref
    if review_ref is None or review_ref.manifest_profile_sha256 is None:
        raise ValueError("reviewed_normpack_report_exact_review_ref_required")
    if not request.legal_corpus_action_ids:
        raise ValueError("reviewed_normpack_report_action_ids_required")
    if request.domain is None or not request.domain.strip():
        raise ValueError("reviewed_normpack_report_domain_required")

    read_before = read_legal_corpus_review(cas, review_ref, trust=legal_corpus_trust)
    result = assemble_norm_pack(
        cas=cas,
        fact_log_root=fact_log_root,
        request=request,
        legal_corpus_trust=legal_corpus_trust,
    )
    read_after = read_legal_corpus_review(cas, review_ref, trust=legal_corpus_trust)
    if read_before != read_after:
        raise ValueError("legal_corpus_review_changed_during_normpack_assembly")
    _assert_review_binding(request=request, read=read_after, result=result)

    norm_pack_id = ArtifactID.model_validate(result.norm_pack_artifact_id)
    payload = load_core_json_artifact(cas, norm_pack_id)
    norm_pack = NormPack.model_validate(payload)
    norm_pack_ref = _exact_norm_pack_ref(cas, result.norm_pack_artifact_id)
    selected_versions = [
        {**asdict(row), "norm_pack_id": norm_pack.pack_id} for row in result.selected_doc_versions
    ]
    candidate_norms = [rule.model_dump(mode="json") for rule in norm_pack.norms]
    report = build_normative_applicability_report(
        target_context={
            "jurisdiction": request.jurisdiction,
            "policy_domain": request.domain,
            "as_of": request.as_of,
        },
        candidate_norms=candidate_norms,
        selected_doc_versions=selected_versions,
        legal_corpus_read=read_after,
        retrieval_status="completed" if candidate_norms else "retrieval_failed",
    )
    report["candidate_norm_pack_ref"] = norm_pack_ref.model_dump(mode="json")
    report["norm_pack_selection_coverage"] = asdict(result.selection_coverage)

    inputs = [
        input_ref_from_artifact_ref(review_ref, role="legal_corpus_review"),
        input_ref_from_artifact_ref(norm_pack_ref, role="norm_pack"),
    ]
    report_ref = cas.put_json(
        report,
        PutOptions(
            kind=_REPORT_KIND,
            media_type="application/json",
            schema=_REPORT_SCHEMA,
            producer=_PRODUCER,
            inputs=inputs,
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    if report_ref.manifest_profile_sha256 is None:
        raise ValueError("reviewed_normpack_report_selected_profile_missing")
    actual_inputs = {
        (
            str(item.artifact_id),
            item.role,
            item.manifest_profile_sha256,
        )
        for item in cas.get_manifest(report_ref).inputs
    }
    expected_inputs = {
        (str(item.artifact_id), item.role, item.manifest_profile_sha256) for item in inputs
    }
    if actual_inputs != expected_inputs:
        raise ValueError("reviewed_normpack_report_manifest_inputs_mismatch")

    return ReviewedNormativeApplicabilityResult(
        norm_pack_result=result,
        legal_corpus_read=read_after,
        norm_pack_ref=norm_pack_ref,
        report=report,
        report_ref=report_ref,
    )


__all__ = [
    "ReviewedNormativeApplicabilityResult",
    "build_reviewed_normative_applicability_report",
]
