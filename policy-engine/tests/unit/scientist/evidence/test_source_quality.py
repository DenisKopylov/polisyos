from __future__ import annotations

from datetime import UTC, datetime

import pytest

from polisyos.scholar.search.models import (
    ClaimSupportLink,
    QueryGraph,
    ResearchBrief,
    SourceMetadata,
    SourceRelationship,
    SourceSnippet,
    WebEvidenceBundle,
)
from polisyos.scientist.evidence import source_quality
from polisyos.scientist.evidence.source_quality import (
    build_source_quality_evidence_report,
    build_source_quality_report,
    score_source_quality,
    score_web_evidence_bundle_sources,
)


def test_source_quality_scores_primary_authoritative_sources() -> None:
    source = SourceMetadata(
        source_id="src.gov",
        url="https://agency.gov/report",
        domain="agency.gov",
        source_type="government",
        page_age_days=15,
        anti_seo_score=0.0,
    )

    signal = score_source_quality(source, now=datetime(2026, 4, 26, tzinfo=UTC))

    assert signal.authority_score >= 0.9
    assert signal.freshness_score == 1.0
    assert signal.primary_source_score >= 0.9
    assert signal.anti_seo_score == 1.0
    assert "primary_or_official_source_type" in signal.reasons


def test_bundle_source_quality_returns_one_signal_per_source() -> None:
    brief = ResearchBrief(question="evidence")
    bundle = WebEvidenceBundle(
        bundle_id="bundle",
        brief=brief,
        query_graph=QueryGraph(brief=brief),
        sources=[
            SourceMetadata(
                source_id="src.1",
                url="https://example.org/report",
                domain="example.org",
            )
        ],
    )

    assert len(score_web_evidence_bundle_sources(bundle)) == 1


def test_source_quality_assessment_declares_scores_advisory() -> None:
    source = SourceMetadata(
        source_id="src.gov",
        url="https://agency.gov/rule",
        domain="agency.gov",
        source_type="government",
        page_age_days=120,
        anti_seo_score=0.0,
    )

    assessment = source_quality.evaluate_source_quality(
        source,
        claim_family="normative",
        now=datetime(2026, 4, 26, tzinfo=UTC),
    )

    assert assessment.score_calibration == "advisory"
    assert assessment.overall_quality_score >= 0.8
    assert assessment.publishable is True
    assert assessment.independent_evidence is False
    assert assessment.independence_status == "not_established"
    assert "independence_not_established" in assessment.reasons
    assert "score_calibration:advisory_v1" in assessment.reasons


def test_each_quality_component_changes_its_own_advisory_assessment() -> None:
    now = datetime(2026, 4, 26, tzinfo=UTC)

    def assess(
        *,
        domain: str = "publisher.example",
        source_type: str = "web",
        age: int = 1,
        anti_seo: float = 0.0,
        duplicate_of: str | None = None,
        conflict: str = "none",
    ):
        return source_quality.evaluate_source_quality(
            SourceMetadata(
                source_id="source.component-check",
                url=f"https://{domain}/report",
                domain=domain,
                source_type=source_type,
                page_age_days=age,
                anti_seo_score=anti_seo,
                duplicate_of_source_id=duplicate_of,
            ),
            claim_family="numerical",
            conflict_level=conflict,
            now=now,
        )

    baseline = assess()
    stronger_domain = assess(domain="who.int")
    primary_source = assess(source_type="government")
    seo_risk = assess(anti_seo=1.0)
    stale = assess(age=91)
    duplicate = assess(duplicate_of="source.original")
    blocking_conflict = assess(conflict="blocking")

    assert stronger_domain.quality_signal.authority_score > baseline.quality_signal.authority_score
    assert stronger_domain.overall_quality_score > baseline.overall_quality_score
    assert (
        primary_source.quality_signal.primary_source_score
        > baseline.quality_signal.primary_source_score
    )
    assert primary_source.overall_quality_score > baseline.overall_quality_score
    assert seo_risk.quality_signal.anti_seo_score < baseline.quality_signal.anti_seo_score
    assert seo_risk.overall_quality_score < baseline.overall_quality_score
    assert seo_risk.publishable is True
    assert stale.quality_signal.freshness_score < baseline.quality_signal.freshness_score
    assert stale.overall_quality_score < baseline.overall_quality_score
    assert stale.publishable is False
    assert duplicate.independence_status == "dependent"
    assert duplicate.independent_evidence is False
    assert duplicate.overall_quality_score == baseline.overall_quality_score
    assert blocking_conflict.overall_quality_score == baseline.overall_quality_score
    assert blocking_conflict.publishable is False
    assert baseline.publishable is True


def test_mixed_claim_families_keep_legacy_view_and_assess_every_family() -> None:
    report = build_source_quality_report(
        sources=[
            SourceMetadata(
                source_id="source.family-specific-freshness",
                url="https://publisher.example/report",
                domain="publisher.example",
                source_type="web",
                page_age_days=60,
            )
        ],
        claim_families=["empirical", "forecast"],
        now=datetime(2026, 4, 26, tzinfo=UTC),
    )

    [legacy_assessment] = report["assessments"]
    [empirical] = report["claim_family_assessments"]["empirical"]
    [forecast] = report["claim_family_assessments"]["forecast"]
    assert legacy_assessment == empirical
    assert legacy_assessment["claim_family"] == "empirical"
    assert empirical["freshness_state"] == "fresh"
    assert forecast["freshness_state"] == "stale"
    assert forecast["publishable"] is False
    assert report["claim_families"] == ["empirical", "forecast"]
    assert report["legacy_assessments_claim_family"] == "empirical"
    assert report["summary"]["source_count"] == 1
    assert report["summary"]["source_claim_family_assessment_count"] == 2
    assert report["summary"]["publishable_source_count"] == 1
    assert report["summary"]["all_claim_families_publishable_source_count"] == 0
    assert report["summary"]["target_population_fit_status"] == "not_established"
    assert (
        report["summary"]["target_population_fit_reason"] == "target_population_basis_not_supplied"
    )
    assert any(
        issue["source_id"] == "source.family-specific-freshness"
        and issue.get("claim_family") == "forecast"
        and issue["code"] == "source_quality_not_publishable"
        for issue in report["issues"]
    )


def test_withdrawn_primary_source_cannot_remain_publishable() -> None:
    source = SourceMetadata(
        source_id="src.withdrawn-law",
        url="https://agency.gov/withdrawn-rule",
        domain="agency.gov",
        source_type="regulation",
        page_age_days=3,
        anti_seo_score=0.0,
    )

    assessment = source_quality.evaluate_source_quality(
        source,
        claim_family="normative",
        invalidation_type="withdrawn",
        now=datetime(2026, 4, 26, tzinfo=UTC),
    )

    assert assessment.source_class == "primary"
    assert assessment.invalidation_state == "withdraw"
    assert assessment.publishable is False
    assert "withdrawn_primary_source_blocks_publication" in assessment.reasons


def test_source_quality_report_blocks_withdrawn_primary_sources() -> None:
    report = build_source_quality_report(
        sources=[
            {
                "source_id": "norm.withdrawn",
                "url": "https://agency.gov/withdrawn",
                "domain": "agency.gov",
                "source_type": "regulation",
                "page_age_days": 1,
                "invalidation_type": "withdrawn",
            }
        ],
        claim_families=["legal"],
        now=datetime(2026, 4, 26, tzinfo=UTC),
    )

    assert report["schema_version"] == "policyos.scientist.source_quality_report.v3"
    assert report["score_calibration"] == "advisory"
    assert report["status"] == "fail"
    assert report["issues"][0]["code"] == "source_quality_not_publishable"


def test_freshness_ttl_differs_by_claim_family_and_source_class() -> None:
    now = datetime(2026, 4, 26, tzinfo=UTC)
    policy_source = SourceMetadata(
        source_id="src.official",
        url="https://agency.gov/rule",
        domain="agency.gov",
        source_type="government",
        published_at=datetime(2024, 4, 26, tzinfo=UTC),
    )
    news_source = SourceMetadata(
        source_id="src.news",
        url="https://news.example.com/forecast",
        domain="news.example.com",
        source_type="news",
        published_at=datetime(2026, 2, 1, tzinfo=UTC),
    )

    policy_assessment = source_quality.evaluate_source_quality(
        policy_source,
        claim_family="normative",
        now=now,
    )
    forecast_assessment = source_quality.evaluate_source_quality(
        news_source,
        claim_family="forecast",
        now=now,
    )

    assert source_quality.source_freshness_ttl_days(
        "normative",
        "primary",
    ) > source_quality.source_freshness_ttl_days(
        "forecast",
        "news",
    )
    assert policy_assessment.freshness_state == "fresh"
    assert forecast_assessment.freshness_state == "stale"
    assert forecast_assessment.invalidation_state == "stale"


def test_source_quality_claim_family_aliases_match_claim_support_semantics() -> None:
    assert source_quality.source_freshness_ttl_days(
        "factual",
        "primary",
    ) == source_quality.source_freshness_ttl_days(
        "empirical",
        "primary",
    )
    assert source_quality.source_freshness_ttl_days(
        "legal",
        "primary",
    ) == source_quality.source_freshness_ttl_days(
        "normative",
        "primary",
    )
    assert source_quality.source_freshness_ttl_days(
        "welfare",
        "academic",
    ) == source_quality.source_freshness_ttl_days(
        "causal",
        "academic",
    )


def test_duplicates_and_material_conflicts_require_review_without_independent_credit() -> None:
    source = SourceMetadata(
        source_id="src.duplicate",
        url="https://example.org/brief",
        domain="example.org",
        source_type="web",
        page_age_days=10,
        duplicate_of_source_id="src.original",
    )

    assessment = source_quality.evaluate_source_quality(
        source,
        claim_family="empirical",
        conflict_level="material",
        now=datetime(2026, 4, 26, tzinfo=UTC),
    )

    assert assessment.duplicate_of_source_id == "src.original"
    assert assessment.independent_evidence is False
    assert assessment.independence_status == "dependent"
    assert assessment.invalidation_state == "review"
    assert assessment.publishable is False
    assert "duplicate_not_independent_evidence" in assessment.reasons
    assert "material_source_conflict_requires_review" in assessment.reasons


def test_unverified_independence_is_not_promoted_by_report_input_or_quality_score() -> None:
    report = build_source_quality_report(
        sources=[
            {
                "source_id": "src.candidate",
                "url": "https://agency.gov/report",
                "domain": "agency.gov",
                "source_type": "government",
                "page_age_days": 10,
                "quality_score": 1.0,
                "independent_evidence": True,
            }
        ],
        claim_families=["empirical"],
        now=datetime(2026, 4, 26, tzinfo=UTC),
    )

    assessment = report["assessments"][0]
    assert assessment["independent_evidence"] is False
    assert assessment["independence_status"] == "not_established"
    assert report["summary"]["independent_source_count"] == 0
    assert report["summary"]["independence_not_established_count"] == 1
    assert report["issues"][0]["code"] == "source_quality_independence_not_established"


def test_source_quality_report_without_selected_collection_keeps_lineage_unknown() -> None:
    report = build_source_quality_report(
        sources=[
            SourceMetadata(
                source_id="source.same-name-a",
                url="https://example.org/data.csv",
                domain="example.org",
            ),
            SourceMetadata(
                source_id="source.same-name-b",
                url="https://example.org/data.csv",
                domain="example.org",
            ),
        ],
        now=datetime(2026, 12, 24, tzinfo=UTC),
    )

    origin = report["source_origin_reconciliation"]
    assert origin["read_status"] == "not_established"
    assert origin["mapping_status"] == "not_established"
    assert origin["reason_code"] == "source_collection_ref_not_supplied"
    assert origin["collection_admission_scope"] == "not_established"
    assert origin["external_source_rights"] == "not_established"
    assert origin["production_currentness"] == "not_established"
    assert origin["unmatched_source_ids"] == ["source.same-name-a", "source.same-name-b"]
    assert origin["interpretation_limit"] == "lineage_only_not_independence"
    assert report["summary"]["independent_source_count"] == 0
    assert all(row["independence_status"] == "not_established" for row in report["assessments"])


def test_source_quality_evidence_report_carries_search_lineage_without_independence_credit() -> (
    None
):
    brief = ResearchBrief(question="the claim")
    source = SourceMetadata(
        source_id="src.repost",
        url="https://repost.example/report",
        domain="repost.example",
        source_relationships=[
            SourceRelationship(
                relation_id="relationship.repost.original",
                relation_type="reposts",
                target_source_id="src.original",
                basis_snippet_id="snippet.repost.relationship",
                asserted_by="source_text_candidate",
            )
        ],
    )
    original = SourceMetadata(
        source_id="src.original",
        url="https://original.example/report",
        domain="original.example",
    )
    snippet = SourceSnippet(
        snippet_id="snippet.repost.relationship",
        source_id="src.repost",
        url="https://repost.example/report",
        query_node_id="query.1",
        perspective="primary",
        text="Reposted from the original report.",
        start_char=80,
        end_char=112,
    )
    bundle = WebEvidenceBundle(
        bundle_id="bundle.lineage",
        brief=brief,
        query_graph=QueryGraph(brief=brief),
        sources=[source, original],
        snippets=[snippet],
        claim_supports=[
            ClaimSupportLink(
                claim_id="claim.1",
                claim_text="the claim",
                source_ids=["src.repost"],
                snippet_ids=["snippet.repost.relationship"],
                source_relationship_ids=["relationship.repost.original"],
                support_score=0.4,
                metadata={"support_status": "partial"},
            )
        ],
    )

    assert bundle.claim_supports[0].source_ids == ["src.repost"]
    result = build_source_quality_evidence_report(bundle=bundle)

    assert result.bundle_id == "bundle.lineage"
    assert result.candidate_lineage_status == "not_established"
    [relation] = result.candidate_lineage_records
    assert relation.source_id == "src.repost"
    assert relation.target_source_id == "src.original"
    assert relation.basis_snippet_id == "snippet.repost.relationship"
    assert relation.claim_ids == ("claim.1",)
    assert relation.assertion_status == "candidate_unverified"
    assert relation.source_binding_status == "not_established"
    assert relation.dependency_status == "not_established"
    assert relation.independent_evidence_credit == 0
    report = result.source_quality_report
    assert report["summary"]["independent_source_count"] == 0
    assert all(row["independent_evidence"] is False for row in report["assessments"])
    [issue] = [
        issue
        for issue in report["issues"]
        if issue["code"] == "source_quality_candidate_lineage_source_binding_unestablished"
    ]
    assert issue["relation_id"] == "relationship.repost.original"
    assert issue["claim_ids"] == ["claim.1"]


def test_source_quality_evidence_report_revalidates_bundle_relationship_bindings() -> None:
    brief = ResearchBrief(question="the claim")
    source = SourceMetadata(
        source_id="src.repost",
        url="https://repost.example/report",
        domain="repost.example",
        source_relationships=[
            SourceRelationship(
                relation_id="relationship.repost.original",
                relation_type="summarizes",
                target_source_id="src.missing",
                basis_snippet_id="snippet.repost.relationship",
                asserted_by="source_text_candidate",
            )
        ],
    )
    bundle = WebEvidenceBundle.model_construct(
        bundle_id="bundle.corrupt",
        brief=brief,
        query_graph=QueryGraph(brief=brief),
        sources=[source],
        snippets=[
            SourceSnippet(
                snippet_id="snippet.repost.relationship",
                source_id="src.repost",
                url="https://repost.example/report",
                query_node_id="query.1",
                perspective="primary",
                text="Summary of original report.",
                start_char=0,
                end_char=26,
            )
        ],
        claim_supports=[],
    )

    with pytest.raises(ValueError, match="source relationship references missing target source"):
        build_source_quality_evidence_report(bundle=bundle)
