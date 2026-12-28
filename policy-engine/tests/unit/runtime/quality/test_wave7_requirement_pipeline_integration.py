from __future__ import annotations

# ruff: noqa: S101
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from polisyos.data_requirement import (
    DataQualityMinimums,
    DataRequirementScope,
    DataRequirementSpec,
)
from polisyos.legal_requirement import LegalAuthorityRequirementSpec
from polisyos.method_requirement import MethodValidityRequirementSpec
from polisyos.participation_requirement import (
    ParticipationAuthorityLevel,
    ParticipationClaimPurpose,
    ParticipationClaimUse,
    ParticipationPopulationScope,
    ParticipationProvenanceClass,
    ParticipationProvenanceRecord,
    ParticipationProvenanceRequirementSpec,
    ParticipationRepresentativenessClass,
    ParticipationSourceKind,
)
from polisyos.runtime.quality.producer_pipeline import (
    run_requirement_spec_producer_pipeline,
)
from polisyos.scholar_requirement import ScholarSupportRequirementSpec

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactStore
    from polisyos.scholar.search.models import WebEvidenceBundle


@pytest.mark.parametrize("verified", [True, False])
def test_requirement_spec_pipeline_runs_real_w7_adapters_and_acquisition_bridge(
    tmp_path: Path, verified: bool
) -> None:
    from polisyos.core.artifacts import FileSystemCAS
    from polisyos.runtime.quality.production_data_contract_index import (
        ProductionDataContractIndex,
        _candidate_for_data_requirement_adapter,
    )
    from tests.unit.runtime.quality.test_production_data_contract_index import (
        _complete_contract,
        _production_root,
    )

    family = "production_msme_panel"
    root = _production_root(
        tmp_path,
        contracts=[
            _complete_contract(contract_id="contract.credit_registry", source_family=family)
        ],
        bindings=[
            {
                "binding_id": "binding.credit_registry",
                "contract_id": "contract.credit_registry",
                "scenario_source_family": family,
                "connector_id": "ministry.credit_registry",
                "dataset_id": "wartime_credit_programs",
            }
        ],
    )
    [source] = [
        c for c in ProductionDataContractIndex.load(root).candidates if c.source_family == family
    ]
    candidate = (
        _candidate_for_data_requirement_adapter(source)
        if verified
        else _source_contract_candidate()
    )
    scholar_cas = FileSystemCAS(tmp_path / "scholar-cas")
    scholar_bundle = _scholar_bundle(scholar_cas)

    report = run_requirement_spec_producer_pipeline(
        run_id="run-wave7-real-adapters",
        job_id="job-wave7-real-adapters",
        tenant_id="tenant-wave7",
        request_ref="request:wave7:msme",
        authority_profile="production",
        spine_context={
            "concept_spine_ref": "concept-spine:wave7",
            "jurisdiction_spine_ref": "jurisdiction-spine:ua",
            "canonical_concept_refs": ["concept:msme-survival"],
        },
        claims=[
            {
                "claim_id": "claim-msme-effect",
                "facet_refs": ["facet-msme"],
                "baseline_refs": ["baseline:status-quo"],
                "alternative_refs": ["alternative:credit-guarantee"],
                "portfolio_refs": ["portfolio:wave7"],
                "effective_independence_refs": ["independence:wave7"],
                "argument_refs": ["argument:wave7"],
            }
        ],
        universal_grammar_compilation={"status": "pass", "ref": "grammar:wave7"},
        obligation_graph={"status": "pass", "graph_ref": "obligation-graph:wave7"},
        claim_decomposition={"status": "pass", "ref": "claim-ledger:wave7"},
        data_requirement_specs=[_data_spec()],
        source_contract_candidates=[candidate],
        legal_authority_requirement_specs=[_legal_spec()],
        candidate_norms=[_legal_norm()],
        method_validity_requirement_specs=[_method_spec()],
        candidate_methods=[_method_candidate()],
        scholar_support_requirement_specs=[_scholar_spec()],
        scholar_evidence_bundle=scholar_bundle.model_dump(mode="json", exclude_none=True),
        scholar_source_bytes_store=scholar_cas,
        participation_provenance_requirement_specs=[_participation_spec()],
        participation_records=[_participation_record()],
    )

    # The real Lex owner can locate the norm, but has no independent
    # claim-to-source proof. Four other bindings must not override that limit.
    assert report["status"] == "blocked"
    assert report["capability_reality_label"] == "implemented"
    assert report["producer_state_summary"]["final_states"] == {
        "fabric": "emitted_binding",
        "foundry": "emitted_binding",
        "lex": "blocked",
        "participation": "emitted_binding",
        "scholar": "emitted_binding",
    }
    fabric = report["compiled_requirement_interfaces"]["fabric"]
    [binding] = fabric["source_contract_bindings"]
    if verified:
        assert fabric["summary"]["selected"] == 1
        assert binding["binding_status"] == "selected"
        assert binding["source_contract_validation"]["scope_applicability"]["status"] == "pass"
    else:
        assert fabric["summary"]["selected"] == 0
        assert binding["binding_status"] == "rejected"
        assert binding["reason_code"] == "source_contract_validation_not_verified"
    assert "_verified_source_contract_model" not in str(report)
    legal = report["compiled_requirement_interfaces"]["lex"]
    assert legal["summary"]["candidate_norm_count"] == 1
    assert legal["summary"]["selected_norm_ref_count"] == 0
    assert legal["legal_relation_refusal"] == {
        "code": "legal_source_relation_verification_not_established",
        "status": "verification_missing",
    }
    assert legal["legal_authority_records"][0]["reader_effect"] == "claim_legal_authority_blocked"
    foundry_summary = report["compiled_requirement_interfaces"]["foundry"]["summary"]
    assert foundry_summary["selected_method_count"] == 1
    scholar = report["compiled_requirement_interfaces"]["scholar"]
    assert scholar["status"] == "pass"
    assert scholar["source_binding_status"] == "recomputed"
    assert "policy_design_scholar_source_binding_unverified" not in {
        blocker["code"] for blocker in scholar["literature_deficit_blockers"]
    }
    assert report["compiled_requirement_interfaces"]["participation"]["summary"]["satisfied"] == 1
    assert report["acquisition_planner"]["summary"]["record_count"] == 5
    assert {
        record["requirement_family"]
        for record in report["acquisition_planner"]["acquisition_records"]
    } == {
        "data_requirement",
        "legal_authority_requirement",
        "method_validity_requirement",
        "scholar_support_requirement",
        "participation_provenance_requirement",
    }


def test_requirement_pipeline_blocks_scholar_when_cas_citation_span_is_tampered(
    tmp_path: Path,
) -> None:
    from polisyos.core.artifacts import FileSystemCAS

    scholar_cas = FileSystemCAS(tmp_path / "scholar-cas")
    bundle = _scholar_bundle(scholar_cas)
    [snippet] = bundle.snippets
    tampered_bundle = bundle.model_copy(
        update={
            "snippets": [
                snippet.model_copy(update={"text": "Invented support not present in the page."})
            ]
        }
    )

    report = run_requirement_spec_producer_pipeline(
        run_id="run-w7-scholar-binding-negative",
        job_id="job-w7-scholar-binding-negative",
        tenant_id="tenant-w7",
        request_ref="request:w7:scholar-binding-negative",
        authority_profile="production",
        spine_context={
            "concept_spine_ref": "concept-spine:wave7",
            "jurisdiction_spine_ref": "jurisdiction-spine:ua",
            "canonical_concept_refs": ["concept:msme-survival"],
        },
        claims=({"claim_id": "claim-msme-effect", "facet_refs": ["facet-msme"]},),
        scholar_support_requirement_specs=[_scholar_spec()],
        scholar_evidence_bundle=tampered_bundle.model_dump(mode="json", exclude_none=True),
        scholar_source_bytes_store=scholar_cas,
    )

    scholar = report["compiled_requirement_interfaces"]["scholar"]
    assert scholar["status"] == "blocked"
    assert scholar["source_binding_status"] == "not_established"
    assert "policy_design_scholar_source_binding_unverified" in {
        blocker["code"] for blocker in scholar["literature_deficit_blockers"]
    }
    assert report["producer_state_summary"]["final_states"]["scholar"] == "blocked"


@pytest.mark.parametrize(
    ("registered_methods", "expected_candidate_ids"),
    [
        (
            (
                ("causal_effect_estimation", ("other_tag",)),
                ("household_projection", ("causal_effect_estimation",)),
            ),
            ("tests.d23.fresh_causal@1.0.0",),
        ),
        (
            (("household_projection", ("causal_effect_estimation",)),),
            (),
        ),
    ],
)
def test_recorded_method_requirement_exposes_only_matching_fresh_registry_plans(
    registered_methods: tuple[tuple[str, tuple[str, ...]], ...],
    expected_candidate_ids: tuple[str, ...],
) -> None:
    from polisyos.foundry.methods import get_registry
    from polisyos.foundry.methods.selection.registry import registry_scope

    with registry_scope() as registry:
        assert get_registry() is registry
        for index, (family, tags) in enumerate(registered_methods):
            registry.register(_fresh_registered_method(index=index, family=family, tags=tags))

        report = run_requirement_spec_producer_pipeline(
            run_id="run-d23-registry-plan",
            job_id="job-d23-registry-plan",
            tenant_id="tenant-d23",
            request_ref="request:d23:registry-plan",
            authority_profile="production",
            spine_context={
                "concept_spine_ref": "concept-spine:d23",
                "jurisdiction_spine_ref": "jurisdiction-spine:ua",
                "canonical_concept_refs": ["concept:msme-survival"],
            },
            claims=({"claim_id": "claim-msme-effect", "facet_refs": ["facet-msme"]},),
            method_validity_requirement_specs=(_method_spec(),),
        )

    foundry = report["compiled_requirement_interfaces"]["foundry"]
    candidates = foundry["planning_candidates"]
    assert tuple(row["method_id"] for row in candidates) == expected_candidate_ids
    assert foundry["summary"]["registered_method_candidate_count"] == len(expected_candidate_ids)
    assert foundry["selected_methods"] == []
    assert foundry["method_requirement_statuses"] == {
        "method-requirement:claim-msme-effect": "missing"
    }
    if expected_candidate_ids:
        [candidate] = candidates
        assert candidate["candidate_status"] == "planning_only"
        assert candidate["execution_status"] == "not_run"
        assert candidate["evidence_status"] == "not_established"
        assert candidate["method_requirement_refs"] == ["method-requirement:claim-msme-effect"]


def _fresh_registered_method(*, index: int, family: str, tags: tuple[str, ...]) -> type:
    from dataclasses import replace

    from polisyos.foundry.methods.catalog.causal.bounds_engine import BoundsEngineMethod

    name = "fresh_causal" if family == "causal_effect_estimation" else f"decoy_{index}"
    return type(
        f"FreshRegisteredMethod{index}",
        (BoundsEngineMethod,),
        {
            "signature": replace(
                BoundsEngineMethod.signature,
                namespace="tests.d23",
                name=name,
                version="1.0.0",
                family=family,
                variant=name,
            ),
            "metadata": replace(BoundsEngineMethod.metadata, tags=frozenset(tags)),
        },
    )


def _data_spec() -> DataRequirementSpec:
    return DataRequirementSpec(
        metadata={
            "source_contract_purpose": "policy_analysis",
            "source_contract_decision_time": "2026-06-01T00:00:00Z",
        },
        requirement_id="data-requirement:claim-msme-effect",
        claim_id="claim-msme-effect",
        required_data_families=("production_msme_panel",),
        scope=DataRequirementScope(
            population="msmes",
            geography="state_or_region",
            time="annual",
            time_role="observation_time",
        ),
        recency_horizon="P90D",
        lineage_strictness="strict",
        quality_minima=DataQualityMinimums(min_quality_score=0.8, min_completeness=0.95),
        missingness_tolerance=0.02,
        transformation_tolerance="none",
        admissibility_predicates=("source_family_matches_compiled_requirement",),
        mandatory_facets=("source_contract_ref", "lineage_refs"),
        facet_refs=("facet-msme",),
        concept_spine_refs=("concept:msme-survival",),
        authority_profile_refs=("authority_profile.production",),
    )


def _source_contract_candidate() -> dict[str, object]:
    return {
        "candidate_ref": "source-contract:production-msme-panel",
        "source_family": "production_msme_panel",
        "present_facets": ["source_contract_ref", "lineage_refs"],
        "source_contract_validation": {"status": "pass"},
    }


def _legal_spec() -> LegalAuthorityRequirementSpec:
    return LegalAuthorityRequirementSpec.model_validate(
        {
            "requirement_id": "legal-requirement:claim-msme-effect",
            "claim_ref": "claim:claim-msme-effect",
            "claim_id": "claim-msme-effect",
            "mandatory": True,
            "required_hierarchy_depth": 2,
            "temporal_competence_window": {
                "start": "2026-01-01",
                "end": "2026-12-31",
                "time_role": "implementation_period",
            },
            "authority_types": ["implementing"],
            "required_instrument_classes": ["credit_guarantee"],
            "required_actor_refs": ["kyiv_city_council"],
            "implementation_authority_required": True,
            "jurisdiction": "UA-30-KYIV",
            "authority_profile_ref": "production",
        }
    )


def _legal_norm() -> dict[str, object]:
    return {
        "norm_id": "norm.ua.local_credit",
        "norm_version_ref": "norm.ua.local_credit@2026-01-01",
        "source_provenance_ref": "lex-corpus:ua-local-credit",
        "jurisdiction": "UA-30-KYIV",
        "policy_domain": "wartime_msme_support",
        "effective_from": "2025-01-01",
        "source_authority": "Kyiv City Council",
        "authority_level": "local",
        "hierarchy_depth": 2,
        "authority_basis": "statutory_delegation",
        "authority_types": ["implementing"],
        "competent_actor_ref": "kyiv_city_council",
        "instrument_types": ["credit_guarantee"],
        "implementation_authority_ref": "kyiv_city_program_office",
        "hierarchy_position": "local",
        "legal_as_of": "2026-05-23",
        "legal_effective_window": {"start": "2025-01-01", "end": None},
        "rule_version_ref": "lex-legal-authority:v2",
        "provenance_kind": "deterministic_producer",
    }


def _method_spec() -> MethodValidityRequirementSpec:
    return MethodValidityRequirementSpec(
        requirement_id="method-requirement:claim-msme-effect",
        run_id="run-wave7-real-adapters",
        claim_id="claim-msme-effect",
        identification_class="point",
        method_expectations=["causal_effect_estimation"],
        required_method_families=["causal_effect_estimation"],
        transportability_requirement="target_population_limits",
        uncertainty_class="interval",
        assumption_validation_needs=[
            {"assumption_id": "parallel_trends"},
            {"assumption_id": "overlap_or_support"},
        ],
    )


def _method_candidate() -> dict[str, object]:
    return {
        "method_id": "causal.did.runtime",
        "method_family": "causal_effect_estimation",
        "method_expectations": ["causal_effect_estimation"],
        "truthfulness_status": "runtime_consistent",
        "runtime_assumption_gates": [
            {
                "gate_ref": "gate://parallel-trends",
                "assumption": "parallel_trends",
                "status": "pass",
            },
            {"gate_ref": "gate://overlap", "assumption": "overlap_or_support", "status": "pass"},
        ],
        "uncertainty_refs": {"uncertainty_envelope_ref": "sha256:" + "6" * 64},
        "limitation_refs": {"method_limitation_ref": "sha256:" + "5" * 64},
        "method_result_refs": {"method_result_ref": "sha256:" + "4" * 64},
    }


def _scholar_spec() -> ScholarSupportRequirementSpec:
    return ScholarSupportRequirementSpec(
        requirement_id="scholar-support:claim-msme-effect",
        claim_id="claim-msme-effect",
        claim_text="Credit guarantees improve MSME survival.",
        claim_type="causal",
        authority_level="production",
        required_publication_tier="peer_reviewed",
        recency_days=730,
        required_replication_count=1,
        required_independence_breadth=1,
        required_citation_network_depth=0,
        dependent_corpus_collapse_rules=[
            {"rule_id": "collapse-study", "collapse_on": "underlying_study_id"}
        ],
    )


def _scholar_bundle(cas: ArtifactStore) -> WebEvidenceBundle:
    from datetime import UTC, datetime, timedelta

    from polisyos.core.canon import content_hash
    from polisyos.scholar.search.cache import UrlFetchCache
    from polisyos.scholar.search.fetcher import (
        _extract_title_and_text,
        local_source_key_from_url_and_content,
    )
    from polisyos.scholar.search.models import (
        ClaimSupportLink,
        FetchResult,
        QueryGraph,
        QueryNode,
        ResearchBrief,
        SearchQueryTrace,
        WebEvidenceBundle,
        WebSearchHit,
    )
    from polisyos.scholar.search.scoring import (
        build_source_metadata,
        compress_page_to_snippets,
    )
    from polisyos.scholar.search.security import sanitize_untrusted_text

    url = "https://example.org/journal-version"
    raw_bytes = (
        b"<html><title>Credit guarantees and MSME survival</title>"
        b"<body><p>The peer-reviewed study reports higher MSME survival.</p></body></html>"
    )
    title, extracted = _extract_title_and_text(raw_bytes, mime="text/html", final_url=url)
    extracted = sanitize_untrusted_text(extracted)
    digest = content_hash(raw_bytes)
    fetched = FetchResult(
        url=url,
        final_url=url,
        title=title,
        text=extracted,
        content_type="text/html",
        content_sha256=digest,
        byte_size=len(raw_bytes),
        source_type="academic",
    )
    fetched = UrlFetchCache(cas=cas).put(fetched, raw_bytes=raw_bytes).to_fetch_result()
    source_id = local_source_key_from_url_and_content(url, digest)
    query = "credit guarantees MSME survival peer reviewed"
    hit = WebSearchHit(
        url=url,
        title=title,
        provider="fixture",
        query=query,
        rank=1,
        source_type="academic",
        published_at=datetime.now(UTC) - timedelta(days=30),
        underlying_study_id="credit-panel-2025",
    )
    source = build_source_metadata(source_id=source_id, hit=hit, fetch=fetched).model_copy(
        update={"publication_tier": "peer_reviewed"}
    )
    snippets = compress_page_to_snippets(
        source_id=source_id,
        url=url,
        text=extracted,
        query_node_id="q1",
        perspective="academic evidence",
        query_terms=["credit guarantees", "MSME survival"],
        max_snippets=1,
        window_chars=len(extracted),
    )
    brief = ResearchBrief(
        question="Do credit guarantees improve MSME survival?",
        domain="wartime_msme_support",
        jurisdictions=["UA"],
        required_source_types=["academic"],
    )
    return WebEvidenceBundle(
        schema_version="1.1",
        bundle_id="bundle-wave7-scholar",
        brief=brief,
        query_graph=QueryGraph(
            brief=brief,
            nodes=[
                QueryNode(
                    node_id="q1",
                    query=query,
                    perspective="academic evidence",
                    status="searched",
                    hit_count=1,
                )
            ],
            root_node_ids=["q1"],
        ),
        query_traces=[
            SearchQueryTrace(
                query_node_id="q1",
                query=query,
                perspective="academic evidence",
                provider="fixture",
                hit_count=1,
            )
        ],
        sources=[source],
        snippets=snippets,
        claim_supports=[
            ClaimSupportLink(
                claim_id="claim-msme-effect",
                claim_text="Credit guarantees improve MSME survival.",
                snippet_ids=[snippet.snippet_id for snippet in snippets],
                source_ids=[source_id],
                query_node_ids=["q1"],
                query_context_status="bound_from_snippets",
                support_score=0.8,
                conflict_score=0.0,
                metadata={"support_status": "supported"},
            )
        ],
    )


def _participation_spec() -> ParticipationProvenanceRequirementSpec:
    return ParticipationProvenanceRequirementSpec(
        requirement_id="participation-requirement:claim-msme-effect",
        run_id="run-wave7-real-adapters",
        claim_id="claim-msme-effect",
        claim_family="preference",
        claim_purpose=ParticipationClaimPurpose.PREFERENCE,
        claim_use_requested=ParticipationClaimUse.PREVALENCE,
        authority_level=ParticipationAuthorityLevel.PRODUCTION,
        population_scope=ParticipationPopulationScope.AFFECTED_POPULATION,
        required_modes=(ParticipationSourceKind.SURVEY,),
        required_sampling_frame="scope_matched_sampling_frame",
        minimum_provenance_class=ParticipationProvenanceClass.A_REPRESENTATIVE_POPULATION,
        minimum_representativeness_class=ParticipationRepresentativenessClass.REPRESENTATIVE,
        consent_redaction="redacted_microdata",
        dissent_handling="dissent_recorded",
        sponsor_disclosure="sponsor_disclosed",
    )


def _participation_record() -> ParticipationProvenanceRecord:
    return ParticipationProvenanceRecord(
        participation_ref="participation:survey:msme-owners",
        claim_refs=("claim-msme-effect",),
        source_kind=ParticipationSourceKind.SURVEY,
        provenance_class=ParticipationProvenanceClass.A_REPRESENTATIVE_POPULATION,
        representativeness_class=ParticipationRepresentativenessClass.REPRESENTATIVE,
        sampling_or_recruitment_frame="scope_matched_sampling_frame",
        affected_group_map={"groups": ["affected_msmes"]},
        consent_redaction_state="redacted_microdata",
        dissent_state="recorded",
        sponsor_disclosure="sponsor_disclosed",
        evidence_ref="sha256:" + "1" * 64,
    )
