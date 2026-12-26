from __future__ import annotations

import duckdb

from polisyos.lex.normpack.applicability_report import (
    _recommendation_claims_from_runtime_payload,
    build_normative_applicability_report,
    build_runtime_normative_applicability_report,
    normalize_normative_applicability_report,
)
from polisyos.lex.normpack.conflict_check import build_policy_conflict_check_report


def _norm(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "norm_id": "norm.ua.credit_eligibility",
        "artifact_id": "sha256:" + "1" * 64,
        "fact_class": "credit_eligibility_rule",
        "jurisdiction": "UA",
        "policy_domain": "wartime_msme_support",
        "effective_from": "2024-01-01",
        "effective_to": "",
        "source_authority": "Verkhovna Rada",
        "authority_level": "statute",
        "relevance_rationale": "Defines wartime MSME credit eligibility.",
    }
    payload.update(overrides)
    return payload


def test_normative_applicability_keeps_candidate_but_refuses_unverified_authority() -> None:
    report = build_normative_applicability_report(
        target_context={
            "jurisdiction": "UA",
            "policy_domain": "wartime_msme_support",
            "as_of": "2026-05-12",
        },
        candidate_norms=[_norm()],
        recommendation_claims=[
            {
                "claim_id": "rec_1",
                "major": True,
                "text": "Target wartime credit support to eligible MSMEs.",
                "norm_refs": ["norm.ua.credit_eligibility"],
            }
        ],
    )

    assert report["status"] == "fail"
    assert report["candidate_norms"][0]["norm_id"] == "norm.ua.credit_eligibility"
    assert report["applied_norms"] == []
    assert report["selected_norm_refs"] == []
    assert report["rejected_norms"] == []
    assert report["recommendation_coverage"][0]["status"] == "fail"
    assert report["blocking_issue_count"] > 0
    assert "legal_source_relation_verification_not_established" in report["issue_codes"]


def test_normative_applicability_rejects_invalid_nonempty_effective_end() -> None:
    report = build_normative_applicability_report(
        target_context={
            "jurisdiction": "UA",
            "policy_domain": "wartime_msme_support",
            "as_of": "2026-05-12",
        },
        candidate_norms=[_norm(effective_to="not-a-date")],
    )

    rejected = {row["norm_id"]: row for row in report["rejected_norms"]}
    assert rejected["norm.ua.credit_eligibility"]["reason_code"] == "invalid_effective_to"
    assert "invalid_effective_to" in report["issue_codes"]
    assert report["applied_norms"] == []
    assert report["selected_norm_refs"] == []


def test_runtime_report_preserves_selected_version_limits_as_candidate_only() -> None:
    report = build_runtime_normative_applicability_report(
        context={
            "target_context": {
                "jurisdiction": "UA",
                "policy_domain": "wartime_msme_support",
                "as_of": "2026-05-12",
            },
            "norm_pack": {
                "pack_id": "normpack-selected-version-audit",
                "jurisdiction": "UA",
                "effective_date": "2024-01-01",
                "norms": [_norm()],
                "metadata": {
                    "selected_doc_versions": [
                        {
                            "doc_source_id": "doc-source-open",
                            "doc_version_id": "doc-version-open",
                            "doc_meta_artifact_id": "sha256:" + "a" * 64,
                            "selection_policy_id": "effective_range_v1",
                            "used_version_index_artifact_id": "sha256:" + "b" * 64,
                            "effective_from": "2024-01-01",
                            "effective_to": None,
                            "effective_to_status": "open",
                        },
                        {
                            "doc_source_id": "doc-source-bounded",
                            "doc_version_id": "doc-version-bounded",
                            "doc_meta_artifact_id": "sha256:" + "c" * 64,
                            "selection_policy_id": "effective_range_v1",
                            "used_version_index_artifact_id": "sha256:" + "b" * 64,
                            "effective_from": "2024-01-01",
                            "effective_to": "2027-12-31",
                            "effective_to_status": "bounded",
                        },
                        {
                            "doc_source_id": "doc-source-unknown",
                            "doc_version_id": "doc-version-unknown",
                            "doc_meta_artifact_id": "sha256:" + "d" * 64,
                            "selection_policy_id": "effective_range_v1",
                            "used_version_index_artifact_id": "sha256:" + "b" * 64,
                            "effective_from": "2024-01-01",
                            "effective_to": None,
                            "effective_to_status": "unknown",
                        },
                    ]
                },
            },
        },
        domain_hint="Ukraine wartime MSME support policy",
        selected_variant={},
    )

    assessment = report["selected_doc_version_assessment"]
    rows = {row["doc_version_id"]: row for row in assessment["selected_doc_versions"]}
    assert assessment["status"] == "limited"
    assert assessment["selection_denominator_status"] == "not_established"
    assert rows["doc-version-open"]["row_status"] == "candidate_only"
    assert rows["doc-version-bounded"]["row_status"] == "candidate_only"
    assert rows["doc-version-unknown"]["row_status"] == "limited"
    assert "selected_doc_version_end_unknown" in rows["doc-version-unknown"]["limitation_codes"]
    assert report["candidate_norms"]
    assert report["applied_norms"] == []
    assert report["selected_norm_refs"] == []

    forged = {
        **report,
        "selected_doc_version_assessment": {**assessment, "status": "candidate_only"},
    }
    normalized = normalize_normative_applicability_report(forged)
    assert normalized["selected_doc_version_assessment"]["status"] == "limited"


def test_normative_report_rejects_untyped_legal_corpus_read() -> None:
    report = build_normative_applicability_report(
        target_context={"jurisdiction": "UA", "as_of": "2026-05-12"},
        candidate_norms=[],
        legal_corpus_read={
            "authoritative_for": "selected_legal_source_coverage",
            "segments": [{"action_coverage": {"benefit": "verified_source_basis"}}],
        },
    )  # type: ignore[arg-type]

    assert report["legal_source_coverage"]["status"] == "not_established"
    assert report["legal_source_coverage"]["limitations"] == ["legal_corpus_read_not_typed"]
    assert report["legal_source_coverage"]["full_legal_corpus_status"] == "not_established"
    assert report["legal_source_coverage"]["legal_effect_status"] == "not_established"


def test_unverified_candidate_remains_visible_without_becoming_selected_authority() -> None:
    report = build_normative_applicability_report(
        target_context={
            "jurisdiction": "UA",
            "policy_domain": "wartime_msme_support",
            "as_of": "2026-05-12",
        },
        candidate_norms=[_norm()],
        recommendation_claims=[
            {
                "claim_id": "rec_1",
                "major": True,
                "text": "Target wartime credit support to eligible MSMEs.",
                "norm_refs": ["norm.ua.credit_eligibility"],
            }
        ],
    )

    assert [norm["norm_id"] for norm in report["candidate_norms"]] == ["norm.ua.credit_eligibility"]
    assert report["applied_norms"] == []
    assert report["selected_norms"] == []
    assert report["selected_norm_refs"] == []
    assert report["status"] == "fail"
    assert "legal_source_relation_verification_not_established" in report["issue_codes"]


def test_normative_report_emits_legal_retrieval_authority_trace() -> None:
    report = build_normative_applicability_report(
        target_context={
            "jurisdiction": "UA",
            "policy_domain": "wartime_msme_support",
            "as_of": "2026-05-12",
        },
        candidate_norms=[
            _norm(),
            _norm(
                norm_id="norm.ua.procurement_fixture",
                policy_domain="procurement",
            ),
        ],
        recommendation_claims=[
            {
                "claim_id": "rec_1",
                "major": True,
                "text": "Target wartime credit support to eligible MSMEs.",
                "norm_refs": ["norm.ua.credit_eligibility"],
            }
        ],
        query_terms=["credit support", "wartime MSME eligibility"],
        concept_refs=["concept.msme_survival_rate"],
        legal_corpus_snapshot={
            "snapshot_ref": "sha256:" + "d" * 64,
            "store_kind": "lex_knowledge_graph",
        },
        conflicts=[{"conflict_id": "conflict:resolved-credit-eligibility"}],
    )

    assert report["retrieval_status"] == "completed"
    assert report["legal_corpus_snapshot"]["snapshot_ref"] == "sha256:" + "d" * 64
    assert report["query_terms"] == ["credit support", "wartime MSME eligibility"]
    assert report["concept_refs"] == ["concept.msme_survival_rate"]
    assert report["jurisdiction_filters"] == ["UA"]
    assert report["time_filters"] == ["2026-05-12"]
    assert [norm["norm_id"] for norm in report["candidate_norms"]] == [
        "norm.ua.credit_eligibility",
        "norm.ua.procurement_fixture",
    ]
    assert report["selected_norms"] == []
    assert report["selected_norm_refs"] == []
    assert report["rejected_norms"][0]["reason_code"] == "wrong_policy_domain"
    assert report["conflicts"][0]["conflict_id"] == "conflict:resolved-credit-eligibility"
    assert report["competence"] == []
    assert any(
        blocker["code"] == "legal_source_relation_verification_not_established"
        for blocker in report["authority_blockers"]
    )
    assert report["recommendation_coverage"][0]["candidate_norm_refs"] == [
        "norm.ua.credit_eligibility",
        "norm.ua.procurement_fixture",
    ]
    assert report["recommendation_coverage"][0]["selected_norm_refs"] == []
    assert report["recommendation_coverage"][0]["rejected_norm_refs"] == []


def test_normative_report_distinguishes_no_norm_failure_and_missing_store() -> None:
    base = {
        "target_context": {
            "jurisdiction": "UA",
            "policy_domain": "wartime_msme_support",
            "as_of": "2026-05-12",
        },
        "candidate_norms": [],
        "recommendation_claims": [
            {
                "claim_id": "rec_1",
                "major": True,
                "text": "Target wartime credit support to eligible MSMEs.",
                "norm_refs": [],
            }
        ],
        "query_terms": ["credit eligibility"],
        "legal_corpus_snapshot": {"snapshot_ref": "sha256:" + "d" * 64},
    }

    no_relevant = build_normative_applicability_report(
        **base,
        retrieval_status="no_relevant_norm_found",
    )
    retrieval_failed = build_normative_applicability_report(
        **base,
        retrieval_status="retrieval_failed",
    )
    missing_store_base = {**base, "legal_corpus_snapshot": None}
    missing_store = build_normative_applicability_report(
        **missing_store_base,
        retrieval_status="missing_store",
    )

    assert no_relevant["retrieval_status"] == "no_relevant_norm_found"
    assert no_relevant["authority_blockers"][0]["code"] == "no_relevant_norm_found"
    assert retrieval_failed["retrieval_status"] == "retrieval_failed"
    assert retrieval_failed["authority_blockers"][0]["code"] == "lex_retrieval_failed"
    assert missing_store["retrieval_status"] == "missing_store"
    assert missing_store["authority_blockers"][0]["code"] == "lex_legal_store_missing"


def test_no_candidate_norm_requires_query_normalization_report() -> None:
    incomplete = normalize_normative_applicability_report(
        {
            "schema_version": "policyos.lex.normative_applicability_report.v1",
            "status": "fail",
            "target_context": {
                "jurisdiction": "UA",
                "policy_domain": "wartime_msme_support",
                "as_of": "2026-05-20",
            },
            "retrieval_status": "no_relevant_norm_found",
            "legal_corpus_snapshot": {
                "kg_path": "/data/legal/finalize/lex_knowledge_graph.duckdb",
                "store_kind": "lex_knowledge_graph",
            },
            "query_terms": ["credit eligibility"],
            "candidate_norms": [],
            "authority_blockers": [{"code": "no_relevant_norm_found"}],
            "recommendation_coverage": [
                {
                    "claim_id": "rec_1",
                    "major": True,
                    "norm_refs": [],
                }
            ],
        }
    )

    assert "lex_query_normalization_report_missing" in incomplete["issue_codes"]

    complete = build_normative_applicability_report(
        target_context={
            "jurisdiction": "UA",
            "policy_domain": "wartime_msme_support",
            "as_of": "2026-05-20",
        },
        candidate_norms=[],
        recommendation_claims=[
            {
                "claim_id": "rec_1",
                "major": True,
                "text": "Target wartime credit support to eligible MSMEs.",
                "norm_refs": [],
            }
        ],
        query_terms=["credit eligibility"],
        legal_corpus_snapshot={
            "kg_path": "/data/legal/finalize/lex_knowledge_graph.duckdb",
            "store_kind": "lex_knowledge_graph",
        },
    )

    normalization = complete["query_normalization_report"]
    assert normalization["blocker_code"] == "no_relevant_norm_found"
    assert normalization["kg_paths"] == ["/data/legal/finalize/lex_knowledge_graph.duckdb"]
    assert normalization["language_coverage"]["status"] == "pass"
    assert normalization["normalized_terms"]
    assert "lex_query_normalization_report_missing" not in complete["issue_codes"]
    assert "lex_zero_candidate_query_trace_incomplete" not in complete["issue_codes"]


def test_query_normalization_legal_requirements_survive_without_top_level() -> None:
    nested_requirements = [
        {
            "requirement_id": f"legal_requirement_{index}",
            "domain": "legal",
            "expected_family": "credit_eligibility_rule",
            "required_facets": ["competence_refs"],
            "jurisdiction": "UA",
        }
        for index in range(1, 5)
    ]

    report = build_normative_applicability_report(
        target_context={
            "jurisdiction": "UA",
            "policy_domain": "wartime_msme_support",
            "as_of": "2026-05-20",
        },
        candidate_norms=[],
        recommendation_claims=[],
        query_terms=["credit eligibility"],
        query_normalization_report={
            "original_terms": ["credit eligibility"],
            "normalized_terms": ["кредит", "підприєм"],
            "kg_paths": ["/data/legal/finalize/lex_knowledge_graph.duckdb"],
            "language_coverage": {"status": "pass", "required": ["uk"], "covered": ["uk"]},
            "blocker_code": "no_relevant_norm_found",
            "legal_requirements": nested_requirements,
        },
        legal_corpus_snapshot={
            "kg_path": "/data/legal/finalize/lex_knowledge_graph.duckdb",
            "store_kind": "lex_knowledge_graph",
        },
    )

    assert len(report["legal_requirements"]) == 4
    assert report["summary"]["legal_requirement_count"] == 4


def test_global_candidate_pool_is_scored_into_per_claim_legal_anchors() -> None:
    candidate_norms = [
        _norm(
            norm_id=f"norm.ua.credit.{index:02d}",
            fact_class="credit_eligibility_rule",
            policy_instrument="wartime_credit_support",
            beneficiary_class="msme",
            fiscal_authority="ministry_of_finance",
            implementation_agency="ministry_of_economy",
            competent_authority="cabinet_of_ministers",
            legal_terms=["credit", "eligibility", "msme"],
        )
        for index in range(1, 12)
    ]
    candidate_norms.extend(
        _norm(
            norm_id=f"norm.ua.grant.{index:02d}",
            fact_class="grant_support_rule",
            policy_instrument="grant_support",
            beneficiary_class="msme",
            fiscal_authority="ministry_of_finance",
            implementation_agency="ministry_of_economy",
            competent_authority="cabinet_of_ministers",
            legal_terms=["grant", "non-repayable", "msme"],
        )
        for index in range(1, 12)
    )
    candidate_norms.extend(
        _norm(
            norm_id=f"norm.ua.monitoring.{index:02d}",
            fact_class="implementation_monitoring_rule",
            policy_instrument="monitoring",
            beneficiary_class="public_program",
            fiscal_authority="state_audit_service",
            implementation_agency="ministry_of_economy",
            competent_authority="cabinet_of_ministers",
            legal_terms=["monitoring", "reporting"],
        )
        for index in range(1, 12)
    )

    report = build_normative_applicability_report(
        target_context={
            "jurisdiction": "UA",
            "policy_domain": "wartime_msme_support",
            "as_of": "2026-05-20",
        },
        candidate_norms=candidate_norms,
        recommendation_claims=[
            {
                "claim_id": "rec_credit",
                "major": True,
                "text": "Expand wartime credit eligibility for MSMEs.",
                "policy_instrument": "wartime_credit_support",
                "beneficiary_class": "msme",
                "fiscal_authority": "ministry_of_finance",
                "implementation_agency": "ministry_of_economy",
            },
            {
                "claim_id": "rec_grant",
                "major": True,
                "text": "Provide non-repayable grants for eligible MSMEs.",
                "policy_instrument": "grant_support",
                "beneficiary_class": "msme",
                "fiscal_authority": "ministry_of_finance",
                "implementation_agency": "ministry_of_economy",
            },
            {
                "claim_id": "rec_operational_dashboard",
                "major": True,
                "text": "Publish an operational monitoring dashboard.",
                "no_normative_anchor_rationale": (
                    "Operational transparency recommendation; no new legal authority asserted."
                ),
            },
        ],
    )

    anchors = {item["claim_id"]: item for item in report["claim_legal_anchors"]}
    assert report["summary"]["global_candidate_norm_count"] == 33
    assert report["global_candidate_norm_refs"] == report["candidate_norm_refs"]
    assert anchors["rec_credit"]["status"] == "fail"
    assert anchors["rec_credit"]["selected_norm_refs"] == []
    assert anchors["rec_grant"]["status"] == "fail"
    assert anchors["rec_grant"]["selected_norm_refs"] == []
    assert anchors["rec_credit"]["candidate_norm_refs"]
    assert anchors["rec_grant"]["candidate_norm_refs"]
    assert anchors["rec_operational_dashboard"]["status"] == "pass"
    assert anchors["rec_operational_dashboard"]["reason_code"] == ("explicit_no_anchor_rationale")
    assert anchors["rec_operational_dashboard"]["selected_norm_refs"] == []
    assert report["recommendation_coverage"][0]["selected_norm_refs"] == []
    assert "legal_source_relation_verification_not_established" in report["issue_codes"]


def test_normative_applicability_report_rejects_unusable_norms() -> None:
    report = build_normative_applicability_report(
        target_context={
            "jurisdiction": "UA",
            "policy_domain": "wartime_msme_support",
            "as_of": "2026-05-12",
        },
        candidate_norms=[
            _norm(norm_id="norm.de.wrong_jurisdiction", jurisdiction="DE"),
            _norm(norm_id="norm.ua.expired", effective_to="2024-12-31"),
            _norm(
                norm_id="norm.ua.missing_authority",
                source_authority="",
                authority_level="",
            ),
        ],
        recommendation_claims=[
            {
                "claim_id": "rec_1",
                "major": True,
                "text": "Ground the recommendation in expired law.",
                "norm_refs": ["norm.ua.expired"],
            }
        ],
    )

    rejected = {norm["norm_id"]: norm for norm in report["rejected_norms"]}
    issue_codes = {issue["code"] for issue in report["issues"]}
    assert report["status"] == "fail"
    assert rejected["norm.de.wrong_jurisdiction"]["reason_code"] == "wrong_jurisdiction"
    assert rejected["norm.ua.expired"]["reason_code"] == "expired_norm"
    assert rejected["norm.ua.missing_authority"]["reason_code"] == ("missing_authority_metadata")
    assert "recommendation_references_rejected_norm" in issue_codes
    assert "legal_source_relation_verification_not_established" in issue_codes


def test_normative_applicability_report_requires_major_claim_anchor_or_rationale() -> None:
    report = build_normative_applicability_report(
        target_context={
            "jurisdiction": "UA",
            "policy_domain": "wartime_msme_support",
            "as_of": "2026-05-12",
        },
        candidate_norms=[_norm()],
        recommendation_claims=[
            {
                "claim_id": "rec_1",
                "major": True,
                "text": "Spend public funds without a legal anchor.",
                "norm_refs": [],
            },
            {
                "claim_id": "rec_2",
                "major": True,
                "text": "Use non-normative operational telemetry only.",
                "norm_refs": [],
                "no_normative_anchor_rationale": (
                    "Operational monitoring claim; no new legal authority asserted."
                ),
            },
        ],
    )

    coverage = {item["claim_id"]: item for item in report["recommendation_coverage"]}
    assert report["status"] == "fail"
    assert coverage["rec_1"]["status"] == "fail"
    assert coverage["rec_1"]["reason_code"] == "missing_normative_anchor"
    assert coverage["rec_2"]["status"] == "pass"
    assert coverage["rec_2"]["reason_code"] == "explicit_no_anchor_rationale"


def test_normalize_report_refuses_pass_status_with_inapplicable_norm() -> None:
    normalized = normalize_normative_applicability_report(
        {
            "status": "pass",
            "target_context": {
                "jurisdiction": "UA",
                "policy_domain": "wartime_msme_support",
                "as_of": "2026-05-12",
            },
            "applied_norms": [_norm(jurisdiction="DE")],
            "recommendation_coverage": [
                {
                    "claim_id": "rec_1",
                    "major": True,
                    "norm_refs": ["norm.ua.credit_eligibility"],
                }
            ],
        }
    )

    assert normalized["status"] == "fail"
    assert normalized["issues"][0]["code"] == "wrong_jurisdiction"


def test_normalize_report_refuses_wrong_jurisdiction_selected_norm_false_pass() -> None:
    normalized = normalize_normative_applicability_report(
        {
            "schema_version": "policyos.lex.normative_applicability_report.v1",
            "status": "pass",
            "target_context": {
                "jurisdiction": "UA",
                "policy_domain": "wartime_msme_support",
                "as_of": "2026-05-12",
            },
            "retrieval_status": "completed",
            "legal_corpus_snapshot": {"snapshot_ref": "sha256:" + "d" * 64},
            "query_terms": ["credit support"],
            "selected_norms": [_norm(norm_id="norm.de.credit_eligibility", jurisdiction="DE")],
            "recommendation_coverage": [
                {
                    "claim_id": "rec_1",
                    "major": True,
                    "norm_refs": ["norm.de.credit_eligibility"],
                }
            ],
        }
    )

    assert normalized["status"] == "fail"
    assert normalized["issues"][0]["code"] == "wrong_jurisdiction"


def test_normalize_report_rejects_legal_shaped_payload_without_retrieval_trace() -> None:
    normalized = normalize_normative_applicability_report(
        {
            "schema_version": "policyos.lex.normative_applicability_report.v1",
            "status": "pass",
            "target_context": {
                "jurisdiction": "UA",
                "policy_domain": "wartime_msme_support",
                "as_of": "2026-05-12",
            },
            "applied_norms": [_norm()],
            "recommendation_coverage": [
                {
                    "claim_id": "rec_1",
                    "major": True,
                    "norm_refs": ["norm.ua.credit_eligibility"],
                }
            ],
        }
    )

    assert normalized["status"] == "fail"
    assert "legal_retrieval_trace_missing" in normalized["issue_codes"]


def test_runtime_report_collects_context_norms_and_recommendation_claims() -> None:
    report = build_runtime_normative_applicability_report(
        context={
            "target_context": {
                "context_id": "UA_WARTIME_MSME_2026",
                "countries": ["UA"],
                "publication_year": 2026,
            },
            "policy_domain": "wartime_msme_support",
            "lex_candidate_norms": [_norm()],
            "policy_recommendations": [
                {
                    "claim_id": "rec_1",
                    "text": "Target wartime credit support to eligible MSMEs.",
                    "major": True,
                    "norm_refs": ["norm.ua.credit_eligibility"],
                }
            ],
        },
        domain_hint="Ukraine wartime MSME support policy",
        selected_variant={},
        as_of="2026-05-12",
    )

    assert report["status"] == "fail"
    assert report["target_context"]["jurisdiction"] == "UA"
    assert report["target_context"]["policy_domain"] == "wartime_msme_support"
    assert report["candidate_norms"][0]["source_authority"] == "Verkhovna Rada"
    assert report["candidate_norms"][0]["effective_from"] == "2024-01-01"
    assert report["applied_norms"] == []
    assert report["selected_norm_refs"] == []
    assert "legal_source_relation_verification_not_established" in report["issue_codes"]
    assert report["recommendation_coverage"][0]["claim_id"] == "rec_1"


def test_same_label_does_not_hide_an_independent_recommendation() -> None:
    from polisyos.lex.normpack.applicability_report import (
        _recommendation_claims_from_runtime_payload,
    )

    claim = {"claim_id": "item", "text": "Support", "intervention_id": "review"}
    other = {**claim, "intervention_id": "grant", "norm_refs": ["cap"]}
    claims = _recommendation_claims_from_runtime_payload(
        {"policy_recommendations": [claim, other, dict(reversed(claim.items()))]},
        selected_variant=None,
    )
    assert [c["intervention_id"] for c in claims] == ["review", "grant"]
    assert "norm_refs" not in claims[0] and claims[1]["norm_refs"] == ["cap"]


def test_trinity_intervention_id_reaches_normative_claim_and_conflict_check() -> None:
    selected_variant = {
        "_bundle": {
            "policy_spec": {
                "interventions": [
                    {
                        "intervention_id": "uncapped_credit_subsidy",
                        "description": "The proposed action has an explicit intervention ID.",
                    },
                    {"description": "uncapped_credit_subsidy"},
                    {"intervention_id": "   ", "description": "grant"},
                    {"intervention_id": 7, "description": "grant"},
                ]
            }
        }
    }
    context = {
        "target_context": {
            "jurisdiction": "UA",
            "policy_domain": "wartime_msme_support",
            "as_of": "2026-05-12",
        }
    }
    claims = _recommendation_claims_from_runtime_payload(
        context,
        selected_variant=selected_variant,
    )

    assert claims[0]["intervention_id"] == "uncapped_credit_subsidy"
    assert ["intervention_id" in claim for claim in claims] == [True, False, False, False]
    report = build_runtime_normative_applicability_report(
        context=context,
        domain_hint="Ukraine wartime MSME support policy",
        selected_variant=selected_variant,
    )
    assert [row["claim_id"] for row in report["recommendation_coverage"]] == [
        "intervention:uncapped_credit_subsidy",
        "intervention:intervention_2",
        "intervention:intervention_3",
        "intervention:intervention_4",
    ]
    assert report["applied_norms"] == []

    conflict_report = build_policy_conflict_check_report(
        policy_claims=claims,
        corpus_constraints=[
            {
                "constraint_id": "no_uncapped_subsidy",
                "constraint_type": "direct_prohibition",
                "prohibited_actions": [
                    "uncapped_credit_subsidy",
                    "intervention_2",
                    "intervention_3",
                    "intervention_4",
                    "7",
                ],
            }
        ],
    )
    assert conflict_report["status"] == "fail"
    assert [row["claim_id"] for row in conflict_report["conflicts"]] == [
        "intervention:uncapped_credit_subsidy"
    ]
    assert conflict_report["conflicts"][0]["matched_actions"] == ["uncapped_credit_subsidy"]


def test_runtime_report_reads_lex_kg_as_candidates_and_keeps_relation_refusal(
    tmp_path,
) -> None:
    db_path = tmp_path / "lex_knowledge_graph.duckdb"
    with duckdb.connect(str(db_path)) as connection:
        connection.execute(
            """
            CREATE TABLE lex_fact_candidates (
                fact_id VARCHAR,
                subject_en VARCHAR,
                object_en VARCHAR,
                fact_text VARCHAR,
                confidence DOUBLE,
                norm_type VARCHAR,
                norm_type_canon VARCHAR,
                action_canon VARCHAR,
                source_quote_uk VARCHAR,
                trust_tier VARCHAR,
                jurisdiction VARCHAR,
                top_domain VARCHAR,
                effective_from VARCHAR,
                effective_to VARCHAR,
                doc_name VARCHAR,
                doc_reestr_code VARCHAR,
                provision_citation VARCHAR
            )
            """
        )
        connection.execute(
            """
            INSERT INTO lex_fact_candidates VALUES (
                'candidate-annual-report', 'Ministry', 'annual report',
                'The Ministry must publish the annual report by March.', 0.99,
                    'obligation', 'obligation', 'requires',
                'Міністерство публікує річний звіт до березня.',
                'search_candidate', 'UA', 'public_administration',
                    '2024-01-01', NULL,
                'controlled source', 'TEST-1', 'article 1'
            )
            """
        )

    report = build_runtime_normative_applicability_report(
        context={
            "target_context": {
                "jurisdiction": "UA",
                "policy_domain": "public_administration",
                "as_of": "2026-05-12",
            },
            "lex_kg_db_path": str(db_path),
            "query_terms": ["annual report"],
            "recommendation_claims": [
                {
                    "claim_id": "claim-annual-report",
                    "major": True,
                    "text": "The Ministry must publish the annual report by March.",
                }
            ],
        },
        domain_hint="public administration",
        selected_variant={},
    )

    refusal = "legal_source_relation_verification_not_established"
    assert [row["norm_id"] for row in report["candidate_norms"]] == ["candidate-annual-report"]
    assert report["candidate_norms"][0]["trust_tier"] == "search_candidate"
    assert report["candidate_norms"][0]["legal_relation_refusal"] == {
        "code": refusal,
        "status": "verification_missing",
    }
    assert report["applied_norms"] == []
    assert report["selected_norm_refs"] == []
    assert report["status"] == "fail"
    coverage = report["recommendation_coverage"][0]
    assert coverage["status"] == "fail"
    assert coverage["selected_norm_refs"] == []
