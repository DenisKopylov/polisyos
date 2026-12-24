"""Exercise a review-bound NormPack-to-report route without authority promotion."""

from __future__ import annotations

from dataclasses import replace
from datetime import date

import pytest

from polisyos.core.artifacts import (
    artifact_ref_identity_key,
    load_core_json_artifact,
    read_core_json_artifact_bytes,
)
from polisyos.data_forge.domains.legal.contracts import LexStructureOptions
from polisyos.data_forge.domains.legal.corpus import build_legal_structure, build_version_index
from polisyos.fabric.docs import DocumentRepresentation
from polisyos.lex.exception_taxonomy import LexValidationError
from polisyos.lex.normpack.applicability_report import normalize_normative_applicability_report
from polisyos.lex.normpack.corpus_review import (
    execute_legal_corpus_review,
    read_legal_corpus_review,
)
from polisyos.lex.normpack.reviewed_report import build_reviewed_normative_applicability_report
from polisyos.lex.normpack.types import NormPackBuildRequest
from tests._helpers.legal_corpus_review import make_legal_corpus_fixture


@pytest.mark.integration
def test_reviewed_normpack_report_keeps_mutated_source_limited(tmp_path) -> None:
    """A changed source relation must flow to the persisted report as limited coverage."""
    case = make_legal_corpus_fixture(tmp_path / "archive")
    action_request = case.request.model_copy(update={"action_ids": ("publish_notice",)})
    baseline = read_legal_corpus_review(case.store, case.review_ref, trust=case.trust)
    baseline_segment = next(
        segment for segment in baseline.segments if segment.start <= date(2026, 7, 15) < segment.end
    )
    assert baseline_segment.action_coverage["publish_notice"] == "verified_source_basis"

    prior = case.versions["notice_v1"]
    changed = case.source.version(
        "notice-v1-content-changed",
        target=prior.target,
        level="statute",
        quote="Give notice thirty days in advance.",
        starts=date(2026, 7, 1),
        known=date(2026, 6, 20),
        dependencies=prior.dependencies,
    )
    changed_refs = tuple(
        changed.relation_ref
        if artifact_ref_identity_key(ref) == artifact_ref_identity_key(prior.relation_ref)
        else ref
        for ref in action_request.relation_refs
    )
    changed_request = action_request.model_copy(update={"relation_refs": changed_refs})
    review_ref = execute_legal_corpus_review(case.store, changed_request, trust=case.trust)
    changed_read = read_legal_corpus_review(case.store, review_ref, trust=case.trust)
    segment = next(row for row in changed_read.segments if row.start <= date(2026, 7, 15) < row.end)
    assert segment.action_coverage["publish_notice"] == "limited"
    assert changed_read.unexpected_relations

    indexed_sources: set[str] = set()
    for reviewed_segment in changed_read.segments:
        for reviewed_row in reviewed_segment.rows:
            relation = reviewed_row.relation
            if relation is None:
                continue
            representation = DocumentRepresentation.model_validate_json(
                read_core_json_artifact_bytes(case.store, relation.source_ref)
            )
            if representation.doc_source_id in indexed_sources:
                continue
            build_legal_structure(
                cas=case.store,
                fact_log_root=case.source.path / "facts",
                doc_meta_artifact_id=str(representation.doc_meta_ref.artifact_id),
                options=LexStructureOptions(jurisdiction="EN", enable_paragraphs=True),
            )
            build_version_index(
                cas=case.store,
                fact_log_root=case.source.path / "facts",
                doc_source_id=representation.doc_source_id,
            )
            indexed_sources.add(representation.doc_source_id)

    request = NormPackBuildRequest(
        jurisdiction=case.profile.scope.jurisdiction,
        as_of="2026-07-15",
        domain=case.profile.scope.domain,
        legal_corpus_review_ref=review_ref,
        legal_corpus_action_ids=("publish_notice",),
    )
    output = build_reviewed_normative_applicability_report(
        cas=case.store,
        fact_log_root=case.source.path / "facts",
        request=request,
        legal_corpus_trust=case.trust,
    )

    binding = output.norm_pack_result.selection_coverage.legal_corpus_review
    assert binding is not None
    assert binding.review_ref_identity == artifact_ref_identity_key(review_ref)
    assert binding.action_ids == ("publish_notice",)
    assert "notice_rule" in dict(binding.unverified_requirements)
    assert output.report["legal_source_coverage"]["status"] == "limited"
    assert output.report["legal_source_coverage"]["authoritative_for"] == (
        "selected_legal_source_coverage"
    )
    assert "legal_effect" in output.report["legal_source_coverage"]["may_not_use_for"]
    assert output.report["norm_pack_selection_coverage"]["full_applicable_legal_corpus"] == (
        "not_established"
    )
    assert output.report["norm_pack_selection_coverage"]["documents"]["status"] == "limited"
    assert output.report["candidate_norm_pack_ref"]["artifact_id"] == str(
        output.norm_pack_ref.artifact_id
    )
    normalized_report = normalize_normative_applicability_report(output.report)
    assert (
        normalized_report["norm_pack_selection_coverage"]
        == output.report["norm_pack_selection_coverage"]
    )
    assert output.report["candidate_norms"] == []
    assert output.report["applied_norms"] == []

    manifest = case.store.get_manifest(output.report_ref)
    inputs_by_role = {item.role: item for item in manifest.inputs}
    assert set(inputs_by_role) == {"legal_corpus_review", "norm_pack"}
    assert inputs_by_role["legal_corpus_review"].artifact_id == review_ref.artifact_id
    assert (
        inputs_by_role["legal_corpus_review"].manifest_profile_sha256
        == review_ref.manifest_profile_sha256
    )
    assert inputs_by_role["norm_pack"].artifact_id == output.norm_pack_ref.artifact_id
    assert output.report_ref.manifest_profile_sha256 is not None
    persisted = load_core_json_artifact(case.store, output.report_ref.artifact_id)
    assert persisted["legal_source_coverage"]["review_ref"]["artifact_id"] == str(
        review_ref.artifact_id
    )

    mismatched_request = replace(request, domain="unreviewed_domain")
    with pytest.raises(LexValidationError, match="legal_corpus_review_domain_mismatch"):
        build_reviewed_normative_applicability_report(
            cas=case.store,
            fact_log_root=case.source.path / "facts",
            request=mismatched_request,
            legal_corpus_trust=case.trust,
        )
