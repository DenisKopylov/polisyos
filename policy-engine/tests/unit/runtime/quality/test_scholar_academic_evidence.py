# ruff: noqa: S101

from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime
from typing import Any

import pytest

from polisyos.runtime.quality.scholar_academic_evidence import (
    build_scholar_academic_evidence_boundary_record,
    normalize_scholar_academic_evidence_report,
)
from polisyos.scholar import (
    build_scholar_academic_evidence_report_from_web_bundle,
    build_scholar_policy_case_evidence_binding,
)
from polisyos.scholar.search.models import (
    ClaimSupportLink,
    QueryGraph,
    QueryNode,
    ResearchBrief,
    SearchQueryTrace,
    SourceMetadata,
    SourceRelationship,
    SourceSnippet,
    WebEvidenceBundle,
)
from polisyos.scholar.search.service import _build_claim_supports
from polisyos.scholar_requirement import (
    ScholarSupportRequirementCompiler,
    ScholarSupportRequirementSpec,
)
from tests._helpers.hds_quality import (
    blocking_codes,
    complete_job_payload,
    complete_quality_evidence,
    scorecard_for,
    sha,
)


def _scholar_academic_evidence() -> dict[str, object]:
    return {
        "schema_version": "policyos.scholar.academic_evidence.v1",
        "status": "pass",
        "source_binding_status": "recomputed",
        "scholar_evidence_ref": sha("8"),
        "cas_ref": sha("8"),
        "runtime_event_ref": sha("e"),
        "provenance_kind": "runtime_emitted",
        "producer_component": "polisyos.scholar.academic_evidence",
        "research_intent": {
            "intent_id": "research-intent-msme-survival",
            "question": "Does wartime credit support improve MSME survival?",
            "policy_domain": "wartime_msme_support",
            "jurisdictions": ["UA"],
            "required_source_types": ["academic", "grey_literature"],
        },
        "query_graph": {
            "graph_id": "query-graph-msme-survival",
            "root_query": "wartime credit support MSME survival Ukraine evidence",
            "nodes": [
                {
                    "node_id": "q1",
                    "query": "wartime credit support MSME survival Ukraine evidence",
                    "perspective": "supporting academic and grey literature",
                }
            ],
        },
        "provider_traces": [
            {
                "trace_id": "trace-q1-openalex",
                "provider": "openalex",
                "query_node_id": "q1",
                "hit_count": 2,
                "searched_at": "2026-05-17T08:30:00+00:00",
            }
        ],
        "source_scoring": [
            {
                "source_id": "literature:msme-survival-review",
                "quality_score": 0.91,
                "freshness_score": 0.95,
                "relevance_score": 0.89,
                "independence_score": 1.0,
            }
        ],
        "snippets": [
            {
                "snippet_id": "snippet:msme-survival-review:1",
                "source_id": "literature:msme-survival-review",
                "query_node_id": "q1",
                "text": "Credit constraints are associated with lower MSME survival.",
                "start_char": 120,
                "end_char": 186,
            }
        ],
        "citations": [
            {
                "citation_id": "citation:msme-survival-review",
                "source_id": "literature:msme-survival-review",
                "snippet_ids": ["snippet:msme-survival-review:1"],
                "evidence_ref": sha("8"),
                "provenance_kind": "runtime_emitted",
                "source_surface": "scholar_retrieval",
            }
        ],
        "freshness": {
            "status": "pass",
            "as_of": "2026-05-17",
            "max_source_age_days": 730,
            "sources": [
                {
                    "source_id": "literature:msme-survival-review",
                    "published_at": "2025-09-01",
                    "age_days": 258,
                    "status": "pass",
                }
            ],
        },
        "corpus_lineage": {
            "knowledge_bundle_ref": sha("9"),
            "corpus_snapshot_ref": sha("a"),
            "lineage_ref": sha("b"),
        },
        "selected_sources": [
            {
                "source_id": "literature:msme-survival-review",
                "source_family": "academic_peer_reviewed",
                "source_family_independence_tag": "academic_peer_reviewed:journal",
                "rights": "open_metadata",
            }
        ],
        "rejected_sources": [
            {
                "source_id": "literature:procurement-fixture",
                "reason_code": "off_topic",
                "source_family": "grey_literature",
            }
        ],
        "support_links": [
            {
                "link_id": "support:msme-survival-review:rec_1",
                "claim_id": "rec_1",
                "source_ids": ["literature:msme-survival-review"],
                "snippet_ids": ["snippet:msme-survival-review:1"],
                "citation_ids": ["citation:msme-survival-review"],
            }
        ],
        "conflict_links": [
            {
                "link_id": "conflict:literature:resolved",
                "claim_id": "rec_1",
                "resolution": "No active contradiction after source screening.",
            }
        ],
        "duplicate_markers": [],
        "polarity_markers": [
            {
                "marker_id": "polarity:msme-survival-review:rec_1",
                "claim_id": "rec_1",
                "source_id": "literature:msme-survival-review",
                "snippet_id": "snippet:msme-survival-review:1",
                "polarity": "support",
                "support_status": "supported",
            }
        ],
        "dependence_records": [
            {
                "record_id": "dependence:academic_peer_reviewed:journal",
                "claim_id": "rec_1",
                "source_ids": ["literature:msme-survival-review"],
                "source_family_independence_tag": "academic_peer_reviewed:journal",
                "dependence_basis": "single_source_family",
                "raw_source_count": 1,
                "effective_source_count": 1,
            }
        ],
        "participation_downgrade_records": [
            {
                "record_id": "participation-downgrade:rec_1:none",
                "claim_id": "rec_1",
                "claim_use_requested": "academic_support",
                "claim_use_allowed": "academic_support",
                "authority_boundary": "scholar_academic_support_only",
                "downgrade_reason": "not_participation_claim",
            }
        ],
        "literature_deficit_blockers": [],
        "source_family_independence_tags": {
            "literature:msme-survival-review": "academic_peer_reviewed:journal"
        },
    }


_NOT_PROVIDED = object()


def _scholar_bundle_for_scope_admission(
    *,
    bundle_id: str = "bundle-general-population",
    brief_scoped_query: object = _NOT_PROVIDED,
    graph_scoped_query: object = _NOT_PROVIDED,
    scoped_discovery: object = _NOT_PROVIDED,
    claim_population_scope: str | None = None,
) -> dict[str, Any]:
    question = "Do credit guarantees improve survival for small businesses?"
    brief: dict[str, Any] = {
        "question": question,
        "domain": "small_business_credit",
        "jurisdictions": ["UA"],
        "required_source_types": ["academic"],
    }
    if brief_scoped_query is not _NOT_PROVIDED:
        brief["scoped_query"] = brief_scoped_query
    graph_brief: dict[str, Any] = {"question": question}
    if graph_scoped_query is not _NOT_PROVIDED:
        graph_brief["scoped_query"] = graph_scoped_query
    support_metadata: dict[str, Any] = {"support_status": "supported"}
    if scoped_discovery is not _NOT_PROVIDED:
        support_metadata["scoped_discovery"] = scoped_discovery
    support: dict[str, Any] = {
        "claim_id": "rec_1",
        "claim_text": "Credit guarantees improve small business survival.",
        "snippet_ids": ["snippet:population-study:1"],
        "source_ids": ["literature:population-study"],
        "support_score": 0.9,
        "support_status": "supported",
        "conflict_score": 0.0,
        "metadata": support_metadata,
    }
    if claim_population_scope is not None:
        support["population_scope"] = claim_population_scope
        support_metadata["population_scope"] = claim_population_scope
    return {
        "bundle_id": bundle_id,
        "brief": brief,
        "query_graph": {
            "brief": graph_brief,
            "nodes": [
                {
                    "node_id": "q1",
                    "query": question,
                    "perspective": "academic evidence",
                    "status": "searched",
                    "hit_count": 1,
                }
            ],
            "root_node_ids": ["q1"],
        },
        "query_traces": [
            {
                "query_node_id": "q1",
                "query": question,
                "perspective": "academic evidence",
                "provider": "fixture",
                "hit_count": 1,
            }
        ],
        "sources": [
            {
                "source_id": "literature:population-study",
                "url": "https://example.org/population-study",
                "title": "Credit guarantees and business survival",
                "domain": "example.org",
                "source_type": "academic",
                "publication_tier": "peer_reviewed",
                "underlying_study_id": "study:population-study-2026",
                "declared_study_id": "study:population-study-2026",
                "published_at": "2026-01-01T00:00:00+00:00",
                "page_age_days": 30,
                "citation_network_refs": ["citation:a", "citation:b"],
                "content_sha256": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                "quality_score": 0.95,
            }
        ],
        "snippets": [
            {
                "snippet_id": "snippet:population-study:1",
                "source_id": "literature:population-study",
                "url": "https://example.org/population-study",
                "query_node_id": "q1",
                "perspective": "academic evidence",
                "text": "The peer-reviewed study reports higher business survival.",
                "start_char": 0,
                "end_char": 58,
                "relevance_score": 0.9,
            }
        ],
        "claim_supports": [support],
    }


def _scope_requirement(population_scope: str) -> ScholarSupportRequirementSpec:
    return ScholarSupportRequirementSpec(
        requirement_id="scholar-support:run:rec_1",
        claim_id="rec_1",
        claim_text="Credit guarantees improve small business survival.",
        population_scope=population_scope,
        required_publication_tier="peer_reviewed",
        recency_days=365,
        required_replication_count=1,
        required_independence_breadth=1,
        required_citation_network_depth=2,
        dependent_corpus_collapse_rules=[
            {"rule_id": "collapse:study", "collapse_on": "underlying_study_id"}
        ],
    )


def _scorecard_with_scholar_report(report: dict[str, Any]) -> dict[str, Any]:
    evidence = complete_quality_evidence()
    evidence["scholar_evidence"] = report
    return scorecard_for(
        job_payload=complete_job_payload(),
        quality_evidence=evidence,
    )


def test_scholar_academic_evidence_missing_is_producer_owned_boundary() -> None:
    boundary = build_scholar_academic_evidence_boundary_record(None)

    assert boundary["status"] == "failed"
    assert boundary["producer_owner"] == "team-scholar"
    assert boundary["reader_owner"] == "team-runtime-quality"
    assert boundary["record_family"] == "scholar_academic_evidence.v1"
    assert boundary["runtime_authority_envelope"]["provenance_kind"] == "runtime_blocker"
    assert {issue["code"] for issue in boundary["issues"]} == {
        "policy_design_scholar_academic_evidence_missing"
    }


def test_scholar_academic_evidence_incomplete_claim_support_reports_all_facets() -> None:
    report = normalize_scholar_academic_evidence_report(
        {
            "schema_version": "policyos.scholar.academic_evidence.v1",
            "scholar_evidence_ref": sha("8"),
            "cas_ref": sha("8"),
            "runtime_event_ref": sha("e"),
            "provenance_kind": "runtime_emitted",
            "producer_component": "polisyos.scholar.academic_evidence",
        }
    )

    assert report["status"] == "fail"
    issue_codes = {issue["code"] for issue in report["issues"]}
    assert issue_codes >= {
        "policy_design_scholar_research_intent_missing",
        "policy_design_scholar_query_graph_missing",
        "policy_design_scholar_provider_traces_missing",
        "policy_design_scholar_source_scoring_missing",
        "policy_design_scholar_snippets_missing",
        "policy_design_scholar_citations_missing",
        "policy_design_scholar_freshness_missing",
        "policy_design_scholar_corpus_lineage_missing",
        "policy_design_scholar_support_links_missing",
        "policy_design_scholar_conflict_links_missing",
    }


def test_scholar_evidence_rejects_narrative_citation_without_runtime_provenance() -> None:
    evidence = complete_quality_evidence()
    scholar = _scholar_academic_evidence()
    citation = deepcopy(scholar["citations"][0])  # type: ignore[index]
    assert isinstance(citation, dict)
    citation["source_surface"] = "narrative_citation"
    citation["provenance_kind"] = "narrative_citation"
    citation["evidence_ref"] = "OECD 2024 says this policy works."
    citation["snippet_ids"] = []
    scholar["citations"] = [citation]
    evidence["scholar_evidence"] = scholar

    scorecard = scorecard_for(
        job_payload=complete_job_payload(),
        quality_evidence=evidence,
    )

    assert "policy_design_scholar_narrative_citation_without_provenance" in blocking_codes(
        scorecard
    )


def test_scholar_evidence_blocks_stale_literature_freshness() -> None:
    evidence = complete_quality_evidence()
    scholar = _scholar_academic_evidence()
    freshness = deepcopy(scholar["freshness"])
    assert isinstance(freshness, dict)
    freshness["status"] = "stale"
    freshness["max_source_age_days"] = 365
    sources = deepcopy(freshness["sources"])
    assert isinstance(sources, list)
    sources[0]["published_at"] = "2021-01-01"
    sources[0]["age_days"] = 1962
    sources[0]["status"] = "stale"
    freshness["sources"] = sources
    scholar["freshness"] = freshness
    evidence["scholar_evidence"] = scholar

    scorecard = scorecard_for(
        job_payload=complete_job_payload(),
        quality_evidence=evidence,
    )

    assert "policy_design_scholar_literature_freshness_stale" in blocking_codes(scorecard)


def test_scholar_evidence_requires_duplicate_polarity_and_dependence_records() -> None:
    report = normalize_scholar_academic_evidence_report(
        {
            key: value
            for key, value in _scholar_academic_evidence().items()
            if key
            not in {
                "duplicate_markers",
                "polarity_markers",
                "dependence_records",
                "participation_downgrade_records",
            }
        }
    )

    issue_codes = {issue["code"] for issue in report["issues"]}

    assert issue_codes >= {
        "policy_design_scholar_duplicate_markers_missing",
        "policy_design_scholar_polarity_markers_missing",
        "policy_design_scholar_dependence_records_missing",
        "policy_design_scholar_participation_downgrade_missing",
    }


def test_scholar_evidence_collapses_multiple_publications_from_same_underlying_study() -> None:
    scholar = _scholar_academic_evidence()
    scholar["selected_sources"] = [
        {
            "source_id": "literature:study-working-paper",
            "source_family": "academic_working_paper",
            "source_family_independence_tag": "study:credit-panel-2025",
            "underlying_study_id": "credit-panel-2025",
            "rights": "open_metadata",
        },
        {
            "source_id": "literature:study-journal-article",
            "source_family": "academic_peer_reviewed",
            "source_family_independence_tag": "study:credit-panel-2025",
            "underlying_study_id": "credit-panel-2025",
            "rights": "open_metadata",
        },
    ]
    scholar["source_scoring"] = [
        {
            "source_id": "literature:study-working-paper",
            "quality_score": 0.82,
            "freshness_score": 0.9,
            "relevance_score": 0.88,
            "independence_score": 1.0,
        },
        {
            "source_id": "literature:study-journal-article",
            "quality_score": 0.9,
            "freshness_score": 0.95,
            "relevance_score": 0.9,
            "independence_score": 1.0,
        },
    ]
    scholar["freshness"]["sources"] = [  # type: ignore[index]
        {
            "source_id": "literature:study-working-paper",
            "published_at": "2025-05-01",
            "age_days": 381,
            "status": "pass",
        },
        {
            "source_id": "literature:study-journal-article",
            "published_at": "2025-09-01",
            "age_days": 258,
            "status": "pass",
        },
    ]
    scholar["source_family_independence_tags"] = {
        "literature:study-working-paper": "study:credit-panel-2025",
        "literature:study-journal-article": "study:credit-panel-2025",
    }
    scholar["dependence_records"] = []

    report = normalize_scholar_academic_evidence_report(scholar)

    assert "policy_design_scholar_source_family_dependence_unaccounted" in {
        issue["code"] for issue in report["issues"]
    }


def test_scholar_evidence_preserves_participation_like_downgrade() -> None:
    scholar = _scholar_academic_evidence()
    scholar["support_links"] = [
        {
            "link_id": "support:consultation-review:rec_1",
            "claim_id": "rec_1",
            "claim_use_requested": "prevalence",
            "authority_level": "production",
            "population_scope": "affected_population",
            "source_ids": ["literature:msme-survival-review"],
            "snippet_ids": ["snippet:msme-survival-review:1"],
            "citation_ids": ["citation:msme-survival-review"],
        }
    ]
    scholar["participation_downgrade_records"] = [
        {
            "record_id": "participation-downgrade:rec_1:prevalence",
            "claim_id": "rec_1",
            "claim_use_requested": "prevalence",
            "claim_use_allowed": "context-only",
            "authority_level": "production",
            "population_scope": "affected_population",
            "authority_boundary": "academic_publication_not_participation_provenance",
            "downgrade_reason": "scholar_source_cannot_satisfy_affected_population_prevalence",
            "public_projection_effect": "show_limitation",
        }
    ]

    report = normalize_scholar_academic_evidence_report(scholar)

    assert report["issues"] == []
    assert report["status"] == "pass"


def test_scholar_evidence_blocks_participation_like_support_without_downgrade() -> None:
    scholar = _scholar_academic_evidence()
    scholar["support_links"] = [
        {
            "link_id": "support:consultation-review:rec_1",
            "claim_id": "rec_1",
            "claim_use_requested": "prevalence",
            "authority_level": "production",
            "population_scope": "affected_population",
            "source_ids": ["literature:msme-survival-review"],
            "snippet_ids": ["snippet:msme-survival-review:1"],
            "citation_ids": ["citation:msme-survival-review"],
        }
    ]
    scholar["participation_downgrade_records"] = []

    report = normalize_scholar_academic_evidence_report(scholar)

    assert "policy_design_scholar_participation_downgrade_missing" in {
        issue["code"] for issue in report["issues"]
    }


def test_public_statement_and_social_source_cannot_claim_population_support() -> None:
    scholar = _scholar_academic_evidence()
    scholar["selected_sources"] = [
        {
            "source_id": "social:campaign-copy",
            "source_type": "social_media",
            "publication_tier": "grey_literature",
        }
    ]
    scholar["support_links"] = [
        {
            "link_id": "support:campaign-copy:rec_1",
            "claim_id": "rec_1",
            "claim_family": "public_statement",
            "claim_use_requested": "population_support",
            "claim_use_allowed": "academic_support",
            "authority_level": "production",
            "population_scope": "affected_population",
            "source_ids": ["social:campaign-copy"] * 1000,
        }
    ]
    scholar["participation_downgrade_records"] = [
        {
            "record_id": "participation-downgrade:rec_1:population-support",
            "claim_id": "rec_1",
            "claim_use_requested": "population_support",
            "claim_use_allowed": "academic_support",
            "authority_boundary": "academic_publication_not_participation_provenance",
        }
    ]

    report = normalize_scholar_academic_evidence_report(scholar)

    assert "policy_design_scholar_participation_authority_leak" in {
        issue["code"] for issue in report["issues"]
    }
    assert report["participation_downgrade_records"][0]["claim_use_allowed"] == "academic_support"


def test_social_media_source_type_cannot_bypass_participation_boundary() -> None:
    scholar = _scholar_academic_evidence()
    scholar["selected_sources"] = [
        {
            "source_id": "social:campaign-copy",
            "source_type": "social_media",
            "publication_tier": "grey_literature",
        }
    ]
    scholar["support_links"] = [
        {
            "link_id": "support:campaign-copy:rec_1",
            "claim_id": "rec_1",
            "claim_family": "documented_fact",
            "claim_use_requested": "academic_support",
            "claim_use_allowed": "academic_support",
            "source_ids": ["social:campaign-copy"],
        }
    ]
    scholar["participation_downgrade_records"] = [
        {
            "record_id": "participation-downgrade:rec_1:generic-support",
            "claim_id": "rec_1",
            "claim_use_requested": "academic_support",
            "claim_use_allowed": "academic_support",
            "authority_boundary": "scholar_academic_support_only",
        }
    ]

    report = normalize_scholar_academic_evidence_report(scholar)

    assert "policy_design_scholar_participation_authority_leak" in {
        issue["code"] for issue in report["issues"]
    }


def test_candidate_source_relationship_limits_independence_in_claim_bound_search() -> None:
    claim = "C17 credit support and C17 кредитна підтримка"
    brief = ResearchBrief(question=claim, locale="uk-UA")
    graph = QueryGraph(
        brief=brief,
        nodes=[
            QueryNode(
                node_id="q1",
                query=claim,
                perspective="study support",
                status="searched",
                hit_count=3,
            )
        ],
        root_node_ids=["q1"],
    )
    source_ids = ("source:english", "source:ukrainian", "source:other-jurisdiction")
    texts = (
        "C17 credit support improved firm survival in this study.",
        (
            "C17 кредитна підтримка покращила виживання фірм. "
            "Це перепублікація матеріалу джерела source:english."
        ),
        "C17 credit support improved firm survival in a different jurisdiction and cohort.",
    )
    sources = [
        SourceMetadata(
            source_id=source_id,
            url=f"https://research.example/{index}",
            title=title,
            domain="research.example",
            source_type="academic",
            provider="fixture",
            content_sha256=f"content-{index}",
            underlying_study_id=f"study-{index}",
        )
        for index, (source_id, title) in enumerate(
            zip(
                source_ids,
                (
                    "C17 credit support",
                    "C17 кредитна підтримка",
                    "C17 credit support",
                ),
                strict=True,
            )
        )
    ]
    snippets = [
        SourceSnippet(
            snippet_id=f"snippet:{index}",
            source_id=source_id,
            url=f"https://research.example/{index}",
            query_node_id="q1",
            perspective="study support",
            text=text,
            start_char=0,
            end_char=len(text),
        )
        for index, (source_id, text) in enumerate(zip(source_ids, texts, strict=True))
    ]
    relation = SourceRelationship(
        relation_id="relation:ukrainian-repost",
        relation_type="reposts",
        target_source_id=source_ids[0],
        basis_snippet_id="snippet:1",
        asserted_by="source_text_candidate",
    )
    sources[1] = sources[1].model_copy(update={"source_relationships": [relation]})
    supports = _build_claim_supports(claim_texts=[claim], snippets=snippets, sources=sources)
    assert supports[0].source_relationship_ids == [relation.relation_id]
    assert set(supports[0].source_ids) == set(source_ids)

    bundle = WebEvidenceBundle(
        bundle_id="bundle.multilingual-candidate-origin",
        brief=brief,
        query_graph=graph,
        sources=sources,
        snippets=snippets,
        claim_supports=supports,
    )
    report = build_scholar_academic_evidence_report_from_web_bundle(
        scholar_evidence_ref=sha("candidate-origin"),
        bundle=bundle,
        corpus_snapshot_ref=sha("candidate-corpus"),
        lineage_ref=sha("candidate-lineage"),
    )
    support = report["support_links"][0]
    assert support["source_relationship_ids"] == [relation.relation_id]
    assert support["independence_status"] == "overlap_unknown"
    assert support["raw_support_count"] == 3
    assert support["effective_support_count"] == 1
    assert {row["raw_source_count"] for row in report["dependence_records"]} == {1}
    assert all(row["effective_source_count"] == 1 for row in report["dependence_records"])
    assert (
        next(row for row in report["selected_sources"] if row["source_id"] == source_ids[1])[
            "source_relationships"
        ][0]["assertion_status"]
        == "candidate_unverified"
    )

    # Same-name material from another jurisdiction stays separately counted.
    relation_free_sources = [
        source.model_copy(update={"source_relationships": []}) for source in sources
    ]
    relation_free_supports = _build_claim_supports(
        claim_texts=[claim],
        snippets=snippets,
        sources=relation_free_sources,
    )
    relation_free = build_scholar_academic_evidence_report_from_web_bundle(
        scholar_evidence_ref=sha("same-name-separate-origin"),
        bundle=WebEvidenceBundle(
            bundle_id="bundle.same-name-separate-origin",
            brief=brief,
            query_graph=graph,
            sources=relation_free_sources,
            snippets=snippets,
            claim_supports=relation_free_supports,
        ),
        corpus_snapshot_ref=sha("separate-corpus"),
        lineage_ref=sha("separate-lineage"),
    )
    assert relation_free["support_links"][0]["independence_status"] == (
        "declared_ancestry_resolved"
    )
    assert relation_free["support_links"][0]["effective_support_count"] == 3


def test_scholar_web_bundle_adapter_emits_w3d_markers_and_participation_downgrade() -> None:
    brief = ResearchBrief(
        question="Do affected MSMEs prefer wartime credit guarantees?",
        domain="wartime_msme_support",
        jurisdictions=["UA"],
        required_source_types=["academic"],
    )
    graph = QueryGraph(
        brief=brief,
        nodes=[
            QueryNode(
                node_id="q1",
                query="affected MSME credit guarantees preference Ukraine study",
                perspective="academic evidence",
                status="searched",
                hit_count=2,
            )
        ],
        root_node_ids=["q1"],
    )
    sources = [
        SourceMetadata(
            source_id="literature:credit-panel-working-paper",
            url="https://example.org/credit-panel-working-paper",
            title="Credit guarantees and MSME outcomes",
            domain="example.org",
            source_type="academic",
            provider="fixture",
            search_query="affected MSME credit guarantees preference Ukraine study",
            search_rank=1,
            fetched_at=datetime(2026, 5, 17, tzinfo=UTC),
            published_at=datetime(2025, 9, 1, tzinfo=UTC),
            page_age_days=258,
            content_sha256="credit-panel-study",
            quality_score=0.91,
        ),
        SourceMetadata(
            source_id="literature:credit-panel-journal-article",
            url="https://example.org/credit-panel-journal-article",
            title="Credit guarantees and MSME outcomes, journal version",
            domain="example.org",
            source_type="academic",
            provider="fixture",
            search_query="affected MSME credit guarantees preference Ukraine study",
            search_rank=2,
            fetched_at=datetime(2026, 5, 17, tzinfo=UTC),
            published_at=datetime(2025, 10, 1, tzinfo=UTC),
            page_age_days=228,
            content_sha256="credit-panel-study",
            quality_score=0.88,
            duplicate_of_source_id="literature:credit-panel-working-paper",
            source_relationships=[
                SourceRelationship(
                    relation_id="relation:journal-repost",
                    relation_type="reposts",
                    target_source_id="literature:credit-panel-working-paper",
                    basis_snippet_id="snippet:journal-article:1",
                    asserted_by="llm_candidate",
                )
            ],
        ),
    ]
    snippets = [
        SourceSnippet(
            snippet_id="snippet:working-paper:1",
            source_id="literature:credit-panel-working-paper",
            url="https://example.org/credit-panel-working-paper",
            query_node_id="q1",
            perspective="academic evidence",
            text=(
                "The study reports improved access to finance, but not affected-person preference."
            ),
            start_char=10,
            end_char=88,
            relevance_score=0.9,
        ),
        SourceSnippet(
            snippet_id="snippet:journal-article:1",
            source_id="literature:credit-panel-journal-article",
            url="https://example.org/credit-panel-journal-article",
            query_node_id="q1",
            perspective="academic evidence",
            text="The journal article reuses the same underlying study population.",
            start_char=12,
            end_char=74,
            relevance_score=0.87,
        ),
    ]
    bundle = WebEvidenceBundle(
        bundle_id="bundle-credit-panel",
        brief=brief,
        query_graph=graph,
        query_traces=[
            SearchQueryTrace(
                query_node_id="q1",
                query="affected MSME credit guarantees preference Ukraine study",
                perspective="academic evidence",
                provider="fixture",
                hit_count=2,
            )
        ],
        sources=sources,
        snippets=snippets,
        claim_supports=[
            ClaimSupportLink(
                claim_id="rec_1",
                claim_text="Affected MSMEs prefer wartime credit guarantees.",
                snippet_ids=["snippet:working-paper:1", "snippet:journal-article:1"],
                source_ids=[
                    "literature:credit-panel-working-paper",
                    "literature:credit-panel-journal-article",
                ],
                query_node_ids=["q1"],
                query_context_status="bound_from_snippets",
                source_relationship_ids=["relation:journal-repost"],
                support_score=0.24,
                conflict_score=0.0,
                metadata={
                    "support_status": "supported",
                    "claim_use_requested": "prevalence",
                    "authority_level": "production",
                    "population_scope": "affected_population",
                },
            )
        ],
    )

    report = build_scholar_academic_evidence_report_from_web_bundle(
        scholar_evidence_ref=sha("8"),
        bundle=bundle,
        corpus_snapshot_ref=sha("a"),
        lineage_ref=sha("b"),
    )

    assert report["issues"] == []
    assert report["status"] == "blocked"
    assert {row["code"] for row in report["literature_deficit_blockers"]} == {
        "policy_design_scholar_source_binding_unverified"
    }
    assert report["capability_reality_status"] == "implemented"
    assert "academic_support_links" in report["runtime_authority_envelope"]["authoritative_for"]
    assert (
        "affected_person_representativeness"
        in report["runtime_authority_envelope"]["may_not_use_for"]
    )
    assert report["duplicate_markers"] == [
        {
            "marker_id": "duplicate:literature:credit-panel-journal-article",
            "source_id": "literature:credit-panel-journal-article",
            "duplicate_source_id": "literature:credit-panel-journal-article",
            "canonical_source_id": "literature:credit-panel-working-paper",
            "duplicate_basis": "content_sha256",
        }
    ]
    assert report["dependence_records"][0]["raw_source_count"] == 2
    assert report["dependence_records"][0]["effective_source_count"] == 1
    assert report["selected_sources"][1]["source_relationships"][0] == {
        "relation_id": "relation:journal-repost",
        "relation_type": "reposts",
        "target_source_id": "literature:credit-panel-working-paper",
        "basis_snippet_id": "snippet:journal-article:1",
        "asserted_by": "llm_candidate",
        "assertion_status": "candidate_unverified",
    }
    assert report["support_links"][0]["source_relationship_ids"] == ["relation:journal-repost"]
    assert report["source_binding_status"] == "not_established"
    assert report["status"] == "blocked"
    assert any(
        blocker["code"] == "policy_design_scholar_source_binding_unverified"
        for blocker in report["literature_deficit_blockers"]
    )
    assert report["participation_downgrade_records"][0]["claim_use_allowed"] == "context-only"


def test_scholar_web_bundle_adapter_discounts_same_family_without_duplicate_flag() -> None:
    bundle = {
        "bundle_id": "bundle-shared-study",
        "brief": {
            "question": "Do credit guarantees improve MSME survival?",
            "domain": "wartime_msme_support",
            "jurisdictions": ["UA"],
            "required_source_types": ["academic"],
        },
        "query_graph": {
            "nodes": [
                {
                    "node_id": "q1",
                    "query": "credit guarantees MSME survival Ukraine study",
                    "perspective": "academic evidence",
                    "status": "searched",
                    "hit_count": 2,
                }
            ],
            "root_node_ids": ["q1"],
        },
        "query_traces": [
            {
                "query_node_id": "q1",
                "query": "credit guarantees MSME survival Ukraine study",
                "perspective": "academic evidence",
                "provider": "fixture",
                "hit_count": 2,
            }
        ],
        "sources": [
            {
                "source_id": "literature:working-paper",
                "url": "https://example.org/working-paper",
                "title": "Credit guarantees and MSME survival",
                "domain": "example.org",
                "source_type": "academic",
                "provider": "fixture",
                "published_at": "2025-09-01T00:00:00+00:00",
                "page_age_days": 258,
                "content_sha256": "same-underlying-study",
                "quality_score": 0.9,
            },
            {
                "source_id": "literature:journal-version",
                "url": "https://example.org/journal-version",
                "title": "Credit guarantees and MSME survival, journal version",
                "domain": "example.org",
                "source_type": "academic",
                "provider": "fixture",
                "published_at": "2025-10-01T00:00:00+00:00",
                "page_age_days": 228,
                "content_sha256": "same-underlying-study",
                "quality_score": 0.88,
            },
        ],
        "snippets": [
            {
                "snippet_id": "snippet:working-paper:1",
                "source_id": "literature:working-paper",
                "url": "https://example.org/working-paper",
                "query_node_id": "q1",
                "perspective": "academic evidence",
                "text": "The working paper reports higher MSME survival.",
                "start_char": 0,
                "end_char": 48,
                "relevance_score": 0.9,
            },
            {
                "snippet_id": "snippet:journal-version:1",
                "source_id": "literature:journal-version",
                "url": "https://example.org/journal-version",
                "query_node_id": "q1",
                "perspective": "academic evidence",
                "text": "The journal article uses the same underlying study.",
                "start_char": 0,
                "end_char": 52,
                "relevance_score": 0.87,
            },
        ],
        "claim_supports": [
            {
                "claim_id": "rec_1",
                "claim_text": "Credit guarantees improve MSME survival.",
                "snippet_ids": [
                    "snippet:working-paper:1",
                    "snippet:journal-version:1",
                ],
                "source_ids": [
                    "literature:working-paper",
                    "literature:journal-version",
                ],
                "support_score": 0.7,
                "conflict_score": 0.0,
                "metadata": {"support_status": "supported"},
            }
        ],
    }

    report = build_scholar_academic_evidence_report_from_web_bundle(
        scholar_evidence_ref=sha("9"),
        bundle=bundle,
        corpus_snapshot_ref=sha("a"),
        lineage_ref=sha("b"),
    )

    assert report["issues"] == []
    assert report["dependence_records"] == [
        {
            "record_id": "dependence:same-underlying-study",
            "source_ids": ["literature:working-paper", "literature:journal-version"],
            "source_family_independence_tag": "same-underlying-study",
            "underlying_study_id": "same-underlying-study",
            "dependence_basis": "source_family_independence_tag",
            "raw_source_count": 2,
            "effective_source_count": 1,
            "ancestry_status": "unknown",
        }
    ]
    assert report["support_links"][0]["effective_support_count"] == 0
    assert {row["source_id"]: row["independence_score"] for row in report["source_scoring"]} == {
        "literature:working-paper": 0.5,
        "literature:journal-version": 0.5,
    }


def test_versioned_bundle_validation_runs_without_source_relationships() -> None:
    bundle = {
        "schema_version": "1.2",
        "bundle_id": "bundle.invalid-without-relations",
        "brief": {"question": "Does the programme work?"},
        "query_graph": {"nodes": [], "root_node_ids": []},
        "sources": [],
        "snippets": [],
        "claim_supports": [],
    }

    with pytest.raises(ValueError, match=r"query_graph\.brief"):
        build_scholar_academic_evidence_report_from_web_bundle(
            scholar_evidence_ref=sha("invalid-versioned-bundle"),
            bundle=bundle,
            corpus_snapshot_ref=sha("a"),
            lineage_ref=sha("b"),
        )


def test_scholar_adapter_blocks_requirement_support_inflation_from_dependent_corpus() -> None:
    spec = (
        ScholarSupportRequirementCompiler()
        .compile(
            {
                "run_id": "run.scholar.w7d",
                "authority_level": "production",
                "claims": [
                    {
                        "claim_id": "rec_1",
                        "claim_text": "Credit guarantees improve MSME survival.",
                        "claim_type": "causal",
                        "claim_family": "causal",
                        "claim_use": "decision_support",
                    }
                ],
            }
        )
        .requirements[0]
    )
    bundle = {
        "bundle_id": "bundle-shared-study",
        "brief": {
            "question": "Do credit guarantees improve MSME survival?",
            "required_source_types": ["academic"],
        },
        "query_graph": {
            "nodes": [
                {
                    "node_id": "q1",
                    "query": "credit guarantees MSME survival Ukraine study",
                    "perspective": "academic evidence",
                    "status": "searched",
                    "hit_count": 2,
                }
            ],
            "root_node_ids": ["q1"],
        },
        "query_traces": [
            {
                "query_node_id": "q1",
                "query": "credit guarantees MSME survival Ukraine study",
                "perspective": "academic evidence",
                "provider": "fixture",
                "hit_count": 2,
            }
        ],
        "sources": [
            {
                "source_id": "literature:working-paper",
                "url": "https://example.org/working-paper",
                "title": "Credit guarantees and MSME survival",
                "domain": "example.org",
                "source_type": "academic",
                "publication_tier": "peer_reviewed",
                "underlying_study_id": "credit-panel-2025",
                "provider": "fixture",
                "published_at": "2025-09-01T00:00:00+00:00",
                "page_age_days": 258,
                "content_sha256": "credit-panel-study",
                "quality_score": 0.9,
            },
            {
                "source_id": "literature:journal-version",
                "url": "https://example.org/journal-version",
                "title": "Credit guarantees and MSME survival, journal version",
                "domain": "example.org",
                "source_type": "academic",
                "publication_tier": "peer_reviewed",
                "underlying_study_id": "credit-panel-2025",
                "provider": "fixture",
                "published_at": "2025-10-01T00:00:00+00:00",
                "page_age_days": 228,
                "content_sha256": "credit-panel-study",
                "quality_score": 0.88,
            },
        ],
        "snippets": [
            {
                "snippet_id": "snippet:working-paper:1",
                "source_id": "literature:working-paper",
                "url": "https://example.org/working-paper",
                "query_node_id": "q1",
                "perspective": "academic evidence",
                "text": "The working paper reports higher MSME survival.",
                "start_char": 0,
                "end_char": 48,
                "relevance_score": 0.9,
            },
            {
                "snippet_id": "snippet:journal-version:1",
                "source_id": "literature:journal-version",
                "url": "https://example.org/journal-version",
                "query_node_id": "q1",
                "perspective": "academic evidence",
                "text": "The journal article uses the same underlying study.",
                "start_char": 0,
                "end_char": 52,
                "relevance_score": 0.87,
            },
        ],
        "claim_supports": [
            {
                "claim_id": "rec_1",
                "claim_text": "Credit guarantees improve MSME survival.",
                "snippet_ids": ["snippet:working-paper:1", "snippet:journal-version:1"],
                "source_ids": ["literature:working-paper", "literature:journal-version"],
                "support_score": 0.7,
                "conflict_score": 0.0,
                "metadata": {"support_status": "supported"},
            }
        ],
    }

    report = build_scholar_academic_evidence_report_from_web_bundle(
        scholar_evidence_ref=sha("w7d-dependent-corpus"),
        bundle=bundle,
        corpus_snapshot_ref=sha("a"),
        lineage_ref=sha("b"),
        requirement_specs=[spec],
    )

    assert report["status"] == "blocked"
    assert report["support_links"][0]["requirement_id"] == spec.requirement_id
    assert report["support_links"][0]["effective_support_count"] == 1
    assert report["support_links"][0]["required_replication_count"] == 2
    assert report["dependence_records"][0]["collapse_reasons"] == ["shared_underlying_study"]
    assert {blocker["code"] for blocker in report["literature_deficit_blockers"]} >= {
        "policy_design_scholar_requirement_replication_unmet",
        "policy_design_scholar_requirement_independence_unmet",
    }


def test_scoped_discovery_hits_remain_candidates_through_the_literature_gate() -> None:
    scoped_query = {
        "population_scope": "affected-small-business-owners",
        "query_variant": "SME credit guarantees Ukraine",
    }
    bundle = _scholar_bundle_for_scope_admission(
        bundle_id="webkb.scoped.ua-small-businesses",
        brief_scoped_query=scoped_query,
        graph_scoped_query=scoped_query,
        scoped_discovery={"population_scope": "affected-small-business-owners"},
        claim_population_scope="affected-small-business-owners",
    )

    report = build_scholar_academic_evidence_report_from_web_bundle(
        scholar_evidence_ref=sha("scoped-candidate-only"),
        bundle=bundle,
        corpus_snapshot_ref=sha("a"),
        lineage_ref=sha("b"),
    )

    assert report["status"] == "blocked"
    assert "policy_design_scholar_scoped_discovery_candidate_only" in {
        blocker["code"] for blocker in report["literature_deficit_blockers"]
    }
    support = report["support_links"][0]
    assert support["support_status"] == "unsupported"
    assert support["support_score"] == 0.0
    assert support["source_ids"] == []
    assert support["snippet_ids"] == []
    assert support["citation_ids"] == []
    assert support["metadata"]["support_status"] == "unsupported"

    scorecard = _scorecard_with_scholar_report(report)
    assert "policy_design_scholar_literature_deficit_blocker" in blocking_codes(scorecard)


def test_scoped_discovery_is_detected_without_metadata_and_with_missing_scope() -> None:
    mismatched_descriptor_bundle = _scholar_bundle_for_scope_admission(
        bundle_id="bundle-with-descriptor-only",
        brief_scoped_query={"population_scope": "affected-msme-owners"},
        graph_scoped_query={"population_scope": "large-enterprises"},
    )
    missing_population_bundle = _scholar_bundle_for_scope_admission(
        bundle_id="webkb.scoped.missing-population",
        brief_scoped_query=None,
        graph_scoped_query=None,
    )

    for bundle in (mismatched_descriptor_bundle, missing_population_bundle):
        report = build_scholar_academic_evidence_report_from_web_bundle(
            scholar_evidence_ref=sha("scoped-missing-or-mismatched-population"),
            bundle=bundle,
            corpus_snapshot_ref=sha("a"),
            lineage_ref=sha("b"),
        )
        assert report["status"] == "blocked"
        assert "policy_design_scholar_scoped_discovery_candidate_only" in {
            blocker["code"] for blocker in report["literature_deficit_blockers"]
        }
        assert report["support_links"][0]["support_status"] == "unsupported"
        assert report["support_links"][0]["source_ids"] == []
        if bundle is mismatched_descriptor_bundle:
            assert "policy_design_scholar_literature_deficit_blocker" in blocking_codes(
                _scorecard_with_scholar_report(report)
            )


def test_concrete_population_requirement_blocks_copied_scope_with_general_control() -> None:
    bundle = _scholar_bundle_for_scope_admission(
        bundle_id="bundle-ordinary-search",
        claim_population_scope="affected-small-business-owners",
    )
    concrete_requirement = _scope_requirement("affected-small-business-owners")
    scoped_report = build_scholar_academic_evidence_report_from_web_bundle(
        scholar_evidence_ref=sha("concrete-population-not-established"),
        bundle=bundle,
        corpus_snapshot_ref=sha("a"),
        lineage_ref=sha("b"),
        requirement_specs=[concrete_requirement],
    )

    assert scoped_report["status"] == "blocked"
    scope_blocker = next(
        blocker
        for blocker in scoped_report["literature_deficit_blockers"]
        if blocker["code"] == "policy_design_scholar_requirement_population_scope_unestablished"
    )
    assert scope_blocker["observed"] == "not_established"
    assert scope_blocker["required"] == "affected-small-business-owners"
    assert scoped_report["support_links"][0]["population_scope"] == (
        "affected-small-business-owners"
    )
    assert scoped_report["support_links"][0]["support_status"] == "unsupported"
    assert scoped_report["support_links"][0]["source_ids"] == []
    assert "policy_design_scholar_literature_deficit_blocker" in blocking_codes(
        _scorecard_with_scholar_report(scoped_report)
    )

    general_bundle = _scholar_bundle_for_scope_admission(bundle_id="bundle-legacy-general")
    general_report = build_scholar_academic_evidence_report_from_web_bundle(
        scholar_evidence_ref=sha("general-population-control"),
        bundle=general_bundle,
        corpus_snapshot_ref=sha("a"),
        lineage_ref=sha("b"),
        requirement_specs=[_scope_requirement("general_population")],
    )

    assert general_report["status"] == "blocked"
    assert {row["code"] for row in general_report["literature_deficit_blockers"]} == {
        "policy_design_scholar_source_binding_unverified"
    }
    assert general_report["support_links"][0]["support_status"] == "supported"
    assert general_report["support_links"][0]["source_ids"] == ["literature:population-study"]
    assert "policy_design_scholar_literature_deficit_blocker" in blocking_codes(
        _scorecard_with_scholar_report(general_report)
    )


def test_general_requirement_does_not_adopt_negated_or_narrower_evidence_by_id() -> None:
    """Changing only polarity or population cannot make a study support a broader claim."""
    spec = _scope_requirement("general_population")
    for changed in (
        {"claim_text": "Credit guarantees do not improve small business survival."},
        {"population_scope": "large-enterprises"},
        {"support_status": "unsupported"},
        {"metadata": {"support_status": "contested"}},
        {"snippet_ids": ["snippet:another-study:1"]},
    ):
        bundle = _scholar_bundle_for_scope_admission()
        bundle["claim_supports"][0].update(changed)
        report = build_scholar_academic_evidence_report_from_web_bundle(
            scholar_evidence_ref=sha("binding"),
            bundle=bundle,
            corpus_snapshot_ref=sha("a"),
            lineage_ref=sha("b"),
            requirement_specs=[spec],
        )
        assert report["status"] == "blocked"
        assert report["support_links"][0]["effective_support_count"] == 0
        assert report["support_links"][0]["support_status"] == "unsupported"
        assert report["literature_deficit_blockers"]


def test_scholar_requirement_satisfied_by_claim_source_has_no_deficit_blockers() -> None:
    spec = ScholarSupportRequirementSpec(
        requirement_id="scholar-support:run:rec_1",
        claim_id="rec_1",
        claim_text="Credit guarantees improve MSME survival.",
        required_publication_tier="peer_reviewed",
        recency_days=365,
        required_replication_count=1,
        required_independence_breadth=1,
        required_citation_network_depth=2,
        dependent_corpus_collapse_rules=[
            {"rule_id": "collapse:study", "collapse_on": "underlying_study_id"}
        ],
    )
    bundle = {
        "bundle_id": "bundle-satisfied-requirement",
        "brief": {
            "question": "Do credit guarantees improve MSME survival?",
            "required_source_types": ["academic"],
        },
        "query_graph": {
            "nodes": [
                {
                    "node_id": "q1",
                    "query": "credit guarantees MSME survival peer reviewed",
                    "perspective": "academic evidence",
                    "status": "searched",
                    "hit_count": 1,
                }
            ],
            "root_node_ids": ["q1"],
        },
        "query_traces": [
            {
                "query_node_id": "q1",
                "query": "credit guarantees MSME survival peer reviewed",
                "perspective": "academic evidence",
                "provider": "fixture",
                "hit_count": 1,
            }
        ],
        "sources": [
            {
                "source_id": "literature:peer-current",
                "url": "https://example.org/peer-current",
                "title": "Credit guarantees and MSME survival",
                "domain": "example.org",
                "source_type": "academic",
                "publication_tier": "peer_reviewed",
                "underlying_study_id": "peer-current",
                "provider": "fixture",
                "page_age_days": 30,
                "citation_network_refs": ["citation:a", "citation:b"],
                "quality_score": 0.95,
            }
        ],
        "snippets": [
            {
                "snippet_id": "snippet:peer-current:1",
                "source_id": "literature:peer-current",
                "url": "https://example.org/peer-current",
                "query_node_id": "q1",
                "perspective": "academic evidence",
                "text": "The peer-reviewed study reports higher MSME survival.",
                "start_char": 0,
                "end_char": 55,
                "relevance_score": 0.9,
            }
        ],
        "claim_supports": [
            {
                "claim_id": "rec_1",
                "claim_text": "Credit guarantees improve MSME survival.",
                "snippet_ids": ["snippet:peer-current:1"],
                "source_ids": ["literature:peer-current"],
                "support_score": 0.8,
                "conflict_score": 0.0,
                "metadata": {"support_status": "supported"},
            }
        ],
    }

    report = build_scholar_academic_evidence_report_from_web_bundle(
        scholar_evidence_ref=sha("w7d-satisfied-requirement"),
        bundle=bundle,
        corpus_snapshot_ref=sha("a"),
        lineage_ref=sha("b"),
        requirement_specs=[spec],
    )

    assert report["status"] == "blocked"
    assert {row["code"] for row in report["literature_deficit_blockers"]} == {
        "policy_design_scholar_source_binding_unverified"
    }


def test_scholar_requirement_deficits_are_claim_bound() -> None:
    spec = ScholarSupportRequirementSpec(
        requirement_id="scholar-support:run:rec_1",
        claim_id="rec_1",
        claim_text="Credit guarantees improve MSME survival.",
        required_publication_tier="peer_reviewed",
        recency_days=365,
        required_replication_count=1,
        required_independence_breadth=1,
        required_citation_network_depth=2,
        dependent_corpus_collapse_rules=[
            {"rule_id": "collapse:study", "collapse_on": "underlying_study_id"}
        ],
    )
    bundle = {
        "bundle_id": "bundle-claim-bound-tier",
        "brief": {
            "question": "Do credit guarantees improve MSME survival?",
            "required_source_types": ["academic"],
        },
        "query_graph": {
            "nodes": [
                {
                    "node_id": "q1",
                    "query": "credit guarantees MSME survival evidence",
                    "perspective": "academic evidence",
                    "status": "searched",
                    "hit_count": 2,
                }
            ],
            "root_node_ids": ["q1"],
        },
        "query_traces": [
            {
                "query_node_id": "q1",
                "query": "credit guarantees MSME survival evidence",
                "perspective": "academic evidence",
                "provider": "fixture",
                "hit_count": 2,
            }
        ],
        "sources": [
            {
                "source_id": "literature:grey-stale",
                "url": "https://example.org/grey-stale",
                "title": "Credit guarantee note",
                "domain": "example.org",
                "source_type": "grey_literature",
                "publication_tier": "grey_literature",
                "underlying_study_id": "grey-note",
                "provider": "fixture",
                "page_age_days": 900,
                "citation_network_refs": ["citation:one-hop"],
                "quality_score": 0.5,
            },
            {
                "source_id": "literature:peer-other-claim",
                "url": "https://example.org/peer-other",
                "title": "Peer-reviewed study for another claim",
                "domain": "example.org",
                "source_type": "academic",
                "publication_tier": "peer_reviewed",
                "underlying_study_id": "peer-other",
                "provider": "fixture",
                "page_age_days": 30,
                "citation_network_refs": ["citation:a", "citation:b"],
                "quality_score": 0.95,
            },
        ],
        "snippets": [
            {
                "snippet_id": "snippet:grey-stale:1",
                "source_id": "literature:grey-stale",
                "url": "https://example.org/grey-stale",
                "query_node_id": "q1",
                "perspective": "academic evidence",
                "text": "The policy note claims higher MSME survival.",
                "start_char": 0,
                "end_char": 45,
                "relevance_score": 0.7,
            },
            {
                "snippet_id": "snippet:peer-other:1",
                "source_id": "literature:peer-other-claim",
                "url": "https://example.org/peer-other",
                "query_node_id": "q1",
                "perspective": "academic evidence",
                "text": "The peer-reviewed study concerns a separate monitoring claim.",
                "start_char": 0,
                "end_char": 61,
                "relevance_score": 0.8,
            },
        ],
        "claim_supports": [
            {
                "claim_id": "rec_1",
                "claim_text": "Credit guarantees improve MSME survival.",
                "snippet_ids": ["snippet:grey-stale:1"],
                "source_ids": ["literature:grey-stale"],
                "support_score": 0.6,
                "conflict_score": 0.0,
                "metadata": {"support_status": "supported"},
            },
            {
                "claim_id": "rec_2",
                "claim_text": "Monitoring reports improve compliance.",
                "snippet_ids": ["snippet:peer-other:1"],
                "source_ids": ["literature:peer-other-claim"],
                "support_score": 0.6,
                "conflict_score": 0.0,
                "metadata": {"support_status": "supported"},
            },
        ],
    }

    report = build_scholar_academic_evidence_report_from_web_bundle(
        scholar_evidence_ref=sha("w7d-claim-bound-tier"),
        bundle=bundle,
        corpus_snapshot_ref=sha("a"),
        lineage_ref=sha("b"),
        requirement_specs=[spec],
    )

    assert report["status"] == "blocked"
    assert report["support_links"][0]["required_recency_days"] == 365
    assert {blocker["code"] for blocker in report["literature_deficit_blockers"]} >= {
        "policy_design_scholar_requirement_publication_tier_unmet",
        "policy_design_scholar_requirement_recency_unmet",
        "policy_design_scholar_requirement_citation_network_depth_unmet",
    }


def test_scholar_adapter_preserves_participation_firewall_with_requirement_spec() -> None:
    spec = (
        ScholarSupportRequirementCompiler()
        .compile(
            {
                "run_id": "run.scholar.participation",
                "authority_level": "production",
                "claims": [
                    {
                        "claim_id": "rec_1",
                        "claim_text": "Affected MSMEs prefer credit guarantees.",
                        "claim_type": "factual",
                        "claim_family": "preference",
                        "claim_use": "prevalence",
                        "population_scope": "affected_population",
                    }
                ],
            }
        )
        .requirements[0]
    )
    scholar = _scholar_academic_evidence()
    scholar["support_requirement_specs"] = [spec.model_dump(mode="json")]
    scholar["support_links"] = [
        {
            "link_id": "support:publication:rec_1",
            "claim_id": "rec_1",
            "claim_use_requested": "prevalence",
            "claim_use_allowed": "context-only",
            "authority_level": "production",
            "population_scope": "affected_population",
            "requirement_id": spec.requirement_id,
            "source_ids": ["literature:msme-survival-review"],
            "snippet_ids": ["snippet:msme-survival-review:1"],
            "citation_ids": ["citation:msme-survival-review"],
        }
    ]
    scholar["participation_downgrade_records"] = []

    report = normalize_scholar_academic_evidence_report(scholar)

    assert report["issues"] == []
    assert report["participation_downgrade_records"][0]["claim_use_allowed"] == "context-only"
    assert (
        report["participation_downgrade_records"][0]["authority_boundary"]
        == "academic_publication_not_participation_provenance"
    )


def test_scholar_spine_binding_carries_requirement_refs() -> None:
    spec = ScholarSupportRequirementSpec(
        requirement_id="scholar-support:run:claim.1",
        claim_id="claim.1",
        claim_text="A supported claim.",
        required_publication_tier="peer_reviewed",
        recency_days=730,
        required_replication_count=2,
        required_independence_breadth=2,
        required_citation_network_depth=2,
        dependent_corpus_collapse_rules=[
            {"rule_id": "collapse:study", "collapse_on": "underlying_study_id"}
        ],
    )

    binding = build_scholar_policy_case_evidence_binding(
        literature_refs=["sha256:literature"],
        requirement_specs=[spec],
    )

    assert binding["requirement_refs"] == ["scholar-support:run:claim.1"]
    assert binding["requirements"][0]["required_independence_breadth"] == 2


def test_social_media_metadata_and_type_conflicts_cannot_gain_academic_authority() -> None:
    source_id = "source:public-voice"
    snippet_id = "snippet:public-voice"
    query = "documented public voice"

    for direct_type, metadata_type, explicit_tier in (
        (None, "social_media", None),
        ("academic", "social_media", "peer_reviewed"),
    ):
        source = {
            "source_id": source_id,
            "url": "https://example.org/public-voice",
            "domain": "example.org",
            "metadata": {"source_type": metadata_type},
            "fetch_status": "ok",
        }
        if direct_type is not None:
            source["source_type"] = direct_type
        if explicit_tier is not None:
            source["publication_tier"] = explicit_tier
        bundle = {
            "bundle_id": f"bundle-public-voice-{direct_type or 'metadata-only'}",
            "brief": {
                "question": query,
                "domain": "public-opinion",
                "jurisdictions": ["UA"],
                "required_source_types": ["web"],
            },
            "query_graph": {
                "nodes": [
                    {
                        "node_id": "q-public-voice",
                        "query": query,
                        "perspective": "public voice",
                    }
                ],
                "root_node_ids": ["q-public-voice"],
            },
            "query_traces": [
                {
                    "query_node_id": "q-public-voice",
                    "query": query,
                    "perspective": "public voice",
                    "provider": "fixture",
                    "hit_count": 1,
                }
            ],
            "sources": [source],
            "snippets": [
                {
                    "snippet_id": snippet_id,
                    "source_id": source_id,
                    "query_node_id": "q-public-voice",
                    "text": "Public comments about the programme.",
                    "start_char": 0,
                    "end_char": 35,
                }
            ],
            "claim_supports": [
                {
                    "claim_id": "claim.public-voice",
                    "claim_text": "The affected population prefers the programme.",
                    "source_ids": [source_id],
                    "snippet_ids": [snippet_id],
                    "support_score": 0.8,
                    "metadata": {
                        "support_status": "supported",
                        "claim_use_requested": "academic_support",
                        "population_scope": "affected_population",
                    },
                }
            ],
        }

        report = build_scholar_academic_evidence_report_from_web_bundle(
            scholar_evidence_ref=sha("c"),
            bundle=bundle,
            corpus_snapshot_ref=sha("d"),
            lineage_ref=sha("e"),
        )

        assert report["selected_sources"][0]["publication_tier"] == "grey_literature"
        assert report["participation_downgrade_records"][0]["claim_use_allowed"] == "context-only"
        assert report["source_binding_status"] == "not_established"
