from __future__ import annotations

# ruff: noqa: S101
from copy import deepcopy
from typing import Any

import pytest

import polisyos.evidence.portfolio.effective_independence_graph as graph_module
from polisyos.evidence.portfolio.effective_independence_graph import (
    EFFECTIVE_INDEPENDENCE_GRAPH_SCHEMA_VERSION,
    EffectiveIndependenceGraphError,
    annotate_pdc_graph_with_effective_independence,
    build_effective_independence_graph,
    validate_effective_independence_graph_record,
)
from polisyos.runtime.quality.evidence_independence import (
    GRADED_INDEPENDENCE_FEATURE_FLAG,
    build_evidence_independence_map,
)
from polisyos.runtime.quality.evidence_portfolio import (
    EVIDENCE_PORTFOLIO_DESIGN_SCHEMA_VERSION,
)
from tests._helpers.hds_quality import sha


def _portfolio_design() -> dict[str, object]:
    return {
        "schema_version": EVIDENCE_PORTFOLIO_DESIGN_SCHEMA_VERSION,
        "portfolio_id": "portfolio-rec-1",
        "claim_ids": ["rec_1"],
        "predeclared": True,
        "declared_at": "2026-05-17T08:00:00+00:00",
        "declared_before_producer_execution": True,
        "authority_level": "production",
        "strands": [
            {
                "strand_id": "literature-strand",
                "claim_id": "rec_1",
                "authority_level": "production",
                "candidate_data_source_families": ["academic_evidence"],
                "candidate_method_families": ["quasi_experimental_panel"],
                "defensible_specification_space": {"primary_estimand": "ATT"},
                "inclusion_rules": ["Include independent scholar publications."],
                "exclusion_rules": ["Exclude repeated reports of the same study."],
                "disconfirming_lines": [{"line_id": "counter-required", "required": True}],
                "synthesis_rules": {"strategy": "effective_independence"},
                "stopping_rules": {"minimum_effective_independent_evidence_count": 2},
                "cost_proportionality": {"budget_tier": "standard"},
            }
        ],
        "candidate_data_source_families": ["academic_evidence"],
        "candidate_method_families": ["quasi_experimental_panel"],
        "inclusion_rules": ["Prefer production-ready evidence lines."],
        "exclusion_rules": ["Reject raw-count inflation."],
        "disconfirming_lines": ["counter-required"],
        "synthesis_rules": {"strategy": "effective_independence"},
        "stopping_rules": {"minimum_effective_independent_evidence_count": 2},
        "cost_proportionality": {"budget_tier": "standard"},
        "cas_ref": sha("portfolio"),
        "runtime_event_ref": sha("portfolio-event"),
    }


def _line(
    line_id: str,
    *,
    primary_source: str,
    study_id: str,
    polarity: str = "support",
    quality: float = 1.0,
    institution: str = "policy-lab",
    method_family: str = "difference_in_differences",
    dataset: str = "dataset-a",
    snapshot: str = "snapshot-a",
    preprocessing: str = "prep-a",
    identification: str = "did-identification",
    concept_spine: str = "concept-spine:msme-credit",
) -> dict[str, Any]:
    return {
        "schema_version": "policyos.runtime.policy_design_case.evidence_line.v1",
        "line_id": line_id,
        "portfolio_id": "portfolio-rec-1",
        "portfolio_strand_id": "literature-strand",
        "claim_id": "rec_1",
        "evidence_strand": "literature",
        "polarity": polarity,
        "quality_score": quality,
        "source_refs": [f"source:{line_id}"],
        "primary_source": primary_source,
        "retrieval_path": f"scholar-search:{line_id}",
        "source_lineage": {
            "source_id": primary_source,
            "source_ref": f"source:{line_id}",
            "lineage_refs": [f"lineage:{line_id}"],
            "corpus_id": dataset,
            "corpus_ancestry": [dataset],
            "snapshot_id": snapshot,
            "preprocessing": preprocessing,
            "transformation_lineage": [f"transform:{dataset}:{preprocessing}"],
            "retrieval_path": f"scholar-search:{line_id}",
        },
        "underlying_study_id": study_id,
        "legal_authority": ["research-use-permit-2026"],
        "author_ids": ["author:policy-eval-cell"],
        "institution_ids": [institution],
        "sponsor_ids": ["public-interest-fund"],
        "dataset_id": dataset,
        "corpus_ancestry": [dataset],
        "snapshot_id": snapshot,
        "subject_pool": "msme-credit-applicants",
        "preprocessing_pipeline_id": preprocessing,
        "transformation_lineage": [f"transform:{dataset}:{preprocessing}"],
        "method_id": f"foundry.{method_family}.{line_id}",
        "method_family": method_family,
        "method_assumptions": ["parallel-trends", "no-anticipation"],
        "identification_strategy_id": identification,
        "shared_failure_modes": ["selection-on-unobservables"],
        "proof_reuse_status": "fresh_proof",
        "llm_generation_path": {
            "model": "none",
            "prompt_ref": "deterministic-producer",
            "retrieval_ref": f"scholar-search:{line_id}",
        },
        "simulation_dgp": {
            "dgp_ref": "not_simulated",
            "calibration_ref": "not_applicable",
            "assumption_family": "not_applicable",
        },
        "participation_sample_frame": "not_participation_evidence",
        "concept_spine_refs": [concept_spine],
        "jurisdiction": "UA",
        "time_roles": {
            "publication_time": "2025-01-01",
            "retrieval_time": "2026-05-17T09:00:00+00:00",
            "legal_valid_time": "2026-01-01/2026-12-31",
        },
        "specification_id": f"spec:{line_id}",
        "producer_identity": {
            "component": "polisyos.scholar.evidence",
            "version": "2026.05.24+w8f",
            "owner": "team-science-quality",
        },
        "execution_context": {
            "run_id": "run-w8f",
            "job_id": f"job:{line_id}",
            "tenant_id": "tenant-prod",
            "trace_id": f"trace:{line_id}",
        },
        "evidence_ref": sha(f"evidence:{line_id}"),
        "runtime_event_ref": sha(f"event:{line_id}"),
    }


def _graded_config() -> dict[str, Any]:
    return {
        "owner": "team-science-quality",
        "version": "2026-05-24.provisional",
        "status": "provisional",
        "weights": {
            "method_family": 0.25,
            "author_institution_sponsor": 0.20,
            "concept_spine": 0.10,
        },
    }


def test_graph_hard_collapses_multiple_publications_from_same_study() -> None:
    graph = build_effective_independence_graph(
        [
            _line("pub-1", primary_source="journal-a", study_id="study-42"),
            _line("pub-2", primary_source="working-paper", study_id="study-42"),
            _line("pub-3", primary_source="policy-report", study_id="study-42"),
        ],
        portfolio_designs=[_portfolio_design()],
        graph_id="effective-independence-graph-1",
        producer_execution_started_at="2026-05-17T09:00:00+00:00",
    )

    assert graph["schema_version"] == EFFECTIVE_INDEPENDENCE_GRAPH_SCHEMA_VERSION
    assert graph["raw_evidence_line_count"] == 3
    assert graph["hard_effective_line_count"] == 1
    assert graph["hard_collapse_clusters"][0]["collapse_reasons"][0]["reason_code"] == (
        "same_study_reported_multiple_times"
    )
    assert graph["mass_report"]["hard_effective_support_count"] == 1
    assert graph["mass_report"]["graded_effective_support_mass"] == 1.0
    assert graph["mass_report"]["raw_count_authority"] == "diagnostic_only"


def test_graph_separates_same_study_reprints_from_a_distinct_shared_instrument_study() -> None:
    reprint_a = _line("reprint-a", primary_source="journal", study_id="study-shared")
    reprint_b = _line("reprint-b", primary_source="working-paper", study_id="study-shared")
    separate_study = _line(
        "separate-study",
        primary_source="journal-independent",
        study_id="study-separate",
        institution="publisher-a",
        dataset="dataset-separate",
        snapshot="snapshot-separate",
        preprocessing="prep-separate",
        identification="did-separate",
    )
    for line in (reprint_a, reprint_b, separate_study):
        line["shared_failure_modes"] = ["shared-calibration-instrument"]

    graph = build_effective_independence_graph(
        [reprint_a, reprint_b, separate_study],
        portfolio_designs=[_portfolio_design()],
        graph_id="effective-independence-shared-instrument",
    )

    assert graph["raw_evidence_line_count"] == 3
    assert graph["hard_effective_line_count"] == 2
    duplicate = next(
        cluster for cluster in graph["hard_collapse_clusters"] if cluster["raw_line_count"] == 2
    )
    assert set(duplicate["line_ids"]) == {"reprint-a", "reprint-b"}
    assert "same_study_reported_multiple_times" in {
        reason["reason_code"] for reason in duplicate["collapse_reasons"]
    }
    separate = next(
        cluster
        for cluster in graph["hard_collapse_clusters"]
        if cluster["line_ids"] == ["separate-study"]
    )
    assert separate["collapse_reasons"] == []
    review = graph["shared_failure_review"]
    assert review["overlaps"] == [
        {
            "claim_id": graph["claim_ids"][0],
            "polarity": graph["evidence_line_identities"][0]["polarity"],
            "failure_mode": "shared-calibration-instrument",
            "line_ids": ["reprint-a", "reprint-b", "separate-study"],
        }
    ]
    annotated = annotate_pdc_graph_with_effective_independence(
        {
            "claims": [{"claim_id": "rec_1"}, {"claim_id": "other"}],
            "effective_independence_summaries": [{"graph_id": graph["graph_id"]}],
        },
        graph,
    )
    assert (
        annotated["effective_independence_summaries"][0]["shared_failure_overlaps"]
        == review["overlaps"]
    )
    assert (
        annotated["claims"][0]["effective_independence_summary"]["shared_failure_overlaps"]
        == review["overlaps"]
    )
    assert "effective_independence_summary" not in annotated["claims"][1]
    assert "shared_failure_mode_requires_review" in graph["mass_report"]["limiting_deficits"]
    for change in ("remove", "reassign"):
        damaged = deepcopy(graph)
        if change == "remove":
            del damaged["shared_failure_review"]
        else:
            damaged["shared_failure_review"]["overlaps"][0]["line_ids"].pop()
        with pytest.raises(EffectiveIndependenceGraphError, match="shared_failure"):
            validate_effective_independence_graph_record(damaged)
    assert graph["graded_calculus"]["authority_posture"] == "strict_hard_collapse_only"
    assert graph["mass_report"]["raw_count_authority"] == "diagnostic_only"


def test_graph_graded_partial_collapse_uses_quality_times_novelty_mass() -> None:
    graph = build_effective_independence_graph(
        [
            _line(
                "line-a",
                primary_source="journal-a",
                study_id="study-a",
                quality=0.8,
            ),
            _line(
                "line-b",
                primary_source="journal-b",
                study_id="study-b",
                quality=0.6,
                dataset="dataset-b",
                snapshot="snapshot-b",
                preprocessing="prep-b",
                identification="synthetic-control",
            ),
        ],
        portfolio_designs=[_portfolio_design()],
        graph_id="effective-independence-graph-1",
        producer_execution_started_at="2026-05-17T09:00:00+00:00",
        feature_flags={GRADED_INDEPENDENCE_FEATURE_FLAG: True},
        graded_independence_config=_graded_config(),
    )

    pair = graph["graded_calculus"]["pairwise_dependencies"][0]
    assert pair["dependence_score"] == pytest.approx(0.55)
    assert pair["independence_score"] == pytest.approx(0.45)
    assert pair["overlap_contributions"] == [
        {"dimension": "method_family", "weight": 0.25, "overlap": 1.0, "contribution": 0.25},
        {
            "dimension": "author_institution_sponsor",
            "weight": 0.2,
            "overlap": 1.0,
            "contribution": 0.2,
        },
        {"dimension": "concept_spine", "weight": 0.1, "overlap": 1.0, "contribution": 0.1},
    ]
    assert graph["mass_report"]["line_contributions"] == [
        {
            "line_id": "line-a",
            "polarity": "support",
            "quality": 0.8,
            "novelty": 1.0,
            "mass": 0.8,
            "formula": "quality(a) * novelty(a | S)",
        },
        {
            "line_id": "line-b",
            "polarity": "support",
            "quality": 0.6,
            "novelty": pytest.approx(0.45),
            "mass": pytest.approx(0.27),
            "formula": "quality(a) * novelty(a | S)",
        },
    ]
    assert graph["mass_report"]["graded_effective_support_mass"] == pytest.approx(1.07)
    assert graph["mass_report"]["independence_status"] == "recomputed"


def test_graph_unknown_dependence_does_not_receive_independent_support_mass() -> None:
    missing_lineage = _line(
        "line-b",
        primary_source="journal-b",
        study_id="study-b",
        quality=0.6,
        dataset="dataset-b",
        snapshot="snapshot-b",
        preprocessing="prep-b",
        identification="synthetic-control",
    )
    missing_lineage.update(
        {
            "method_id": "",
            "method_family": "",
            "author_ids": [],
            "institution_ids": [],
            "sponsor_ids": [],
            "concept_spine_refs": [],
        }
    )
    graph = build_effective_independence_graph(
        [
            _line(
                "line-a",
                primary_source="journal-a",
                study_id="study-a",
                quality=0.8,
            ),
            missing_lineage,
        ],
        portfolio_designs=[_portfolio_design()],
        graph_id="effective-independence-graph-unknown-lineage",
        feature_flags={GRADED_INDEPENDENCE_FEATURE_FLAG: True},
        graded_independence_config=_graded_config(),
    )

    pair = graph["graded_calculus"]["pairwise_dependencies"][0]
    assert pair["independence_status"] == "not_established"
    assert pair["independence_score"] is None
    assert pair["unestablished_dimensions"] == [
        "author_institution_sponsor",
        "concept_spine",
        "method_family",
    ]
    assert graph["mass_report"]["independence_status"] == "not_established"
    assert graph["mass_report"]["graded_effective_support_mass"] == pytest.approx(0.8)


def test_graph_readback_recomputes_cluster_from_bound_identity_lines() -> None:
    graph = build_effective_independence_graph(
        [
            _line("pub-1", primary_source="journal-a", study_id="study-42"),
            _line("pub-2", primary_source="working-paper", study_id="study-42"),
        ],
        portfolio_designs=[_portfolio_design()],
        graph_id="effective-independence-graph-identity-check",
    )
    forged = deepcopy(graph)
    forged["evidence_line_identities"][1]["identity_dimensions"]["underlying_study"] = [
        "study-other"
    ]

    with pytest.raises(
        EffectiveIndependenceGraphError,
        match="policy_design_effective_independence_derived_clusters_mismatch",
    ):
        validate_effective_independence_graph_record(forged)


def test_graph_classifies_structural_scarcity_without_support_inflation() -> None:
    graph = build_effective_independence_graph(
        [_line("line-a", primary_source="journal-a", study_id="study-a")],
        portfolio_designs=[_portfolio_design()],
        graph_id="effective-independence-graph-1",
        producer_execution_started_at="2026-05-17T09:00:00+00:00",
        rare_domain_context={
            "scarcity_kind": "scarcity_structural",
            "minimum_effective_independent_evidence_count": 3,
            "accepted_deficit_ref": "deficit:single-independent-line-reviewed",
            "review_status": "reviewed",
        },
    )

    scarcity = graph["scarcity_path"]
    assert scarcity["status"] == "scarcity_structural"
    assert scarcity["support_inflation_allowed"] is False
    assert scarcity["effective_support_mass_after_scarcity"] == 1.0
    assert scarcity["closeout_path"] == ("lower_authority_closeout_or_reviewed_single_line_deficit")
    assert "scarcity_structural" in graph["mass_report"]["limiting_deficits"]

    invalid = deepcopy(graph)
    invalid["scarcity_path"]["effective_support_mass_after_scarcity"] = 3.0
    with pytest.raises(
        EffectiveIndependenceGraphError,
        match="policy_design_effective_independence_scarcity_support_inflation",
    ):
        validate_effective_independence_graph_record(invalid)


def test_graph_preserves_counterevidence_separately_from_support() -> None:
    graph = build_effective_independence_graph(
        [
            _line("support-a", primary_source="journal-a", study_id="study-42"),
            _line(
                "counter-a",
                primary_source="journal-a",
                study_id="study-42",
                polarity="counterevidence",
            ),
        ],
        portfolio_designs=[_portfolio_design()],
        graph_id="effective-independence-graph-1",
        producer_execution_started_at="2026-05-17T09:00:00+00:00",
        feature_flags={GRADED_INDEPENDENCE_FEATURE_FLAG: True},
        graded_independence_config=_graded_config(),
    )

    assert graph["hard_effective_line_count"] == 2
    assert graph["mass_report"]["support_line_ids"] == ["support-a"]
    assert graph["mass_report"]["counterevidence_line_ids"] == ["counter-a"]
    assert graph["mass_report"]["hard_effective_support_count"] == 1
    assert graph["mass_report"]["hard_effective_counterevidence_count"] == 1
    assert graph["counterevidence_policy"]["collapse_across_support"] == "forbidden"
    assert graph["graded_calculus"]["pairwise_dependencies"][0]["collapse_eligible"] is False
    assert (
        graph["graded_calculus"]["pairwise_dependencies"][0]["exclusion_reason"]
        == "counterevidence_preserved_separately"
    )


def test_graph_annotates_runtime_pdc_graph_claims_with_effective_independence_ref() -> None:
    graph = build_effective_independence_graph(
        [_line("line-a", primary_source="journal-a", study_id="study-a")],
        portfolio_designs=[_portfolio_design()],
        graph_id="effective-independence-graph-1",
        producer_execution_started_at="2026-05-17T09:00:00+00:00",
    )

    annotated = annotate_pdc_graph_with_effective_independence(
        {"graph_id": "pdc-graph-1", "claims": [{"claim_id": "rec_1"}]},
        graph,
    )

    assert annotated["effective_independence_graph_refs"] == ["effective-independence-graph-1"]
    assert annotated["claims"][0]["effective_independence_refs"] == [
        "effective-independence-graph-1"
    ]
    assert (
        annotated["claims"][0]["effective_independence_summary"]["graded_effective_support_mass"]
        == 1.0
    )
    assert annotated["claims"][0]["effective_independence_summary"]["independence_status"] == (
        "recomputed"
    )
    assert annotated["claims"][0]["effective_independence_summary"]["unestablished_pair_count"] == 0
    assert (
        annotated["claims"][0]["effective_independence_summary"]["authority_posture"]
        == "strict_hard_collapse_only"
    )


def test_w4b_independence_map_exposes_feature_flagged_graded_graph() -> None:
    independence_map = build_evidence_independence_map(
        [
            _line(
                "line-a",
                primary_source="journal-a",
                study_id="study-a",
                quality=0.8,
            ),
            _line(
                "line-b",
                primary_source="journal-b",
                study_id="study-b",
                quality=0.6,
                dataset="dataset-b",
                snapshot="snapshot-b",
                preprocessing="prep-b",
                identification="synthetic-control",
            ),
        ],
        portfolio_designs=[_portfolio_design()],
        map_id="independence-map-rec-1",
        producer_execution_started_at="2026-05-17T09:00:00+00:00",
        feature_flags={GRADED_INDEPENDENCE_FEATURE_FLAG: True},
        graded_independence_config=_graded_config(),
    )

    graded = independence_map["graded_independence"]
    assert independence_map["effective_mass_report"]["independence_status"] == "not_established"
    assert graded["enabled"] is True
    assert graded["effective_independence_graph_ref"] == (
        "effective-independence-graph:independence-map-rec-1"
    )
    assert graded["pairwise_model"] == "D(a,b)=min(0.95,sum(weight_c*overlap_c));I(a,b)=1-D(a,b)"
    assert graded["graded_effective_support_mass"] == pytest.approx(1.07)


def test_large_shared_provenance_group_uses_a_linear_star_and_keeps_the_collapse() -> None:
    lines = [
        _line(
            f"shared-publication-{index:03}",
            primary_source="source:shared",
            study_id=f"study:{index:03}",
        )
        for index in range(100)
    ]
    calls = 0
    original = graph_module._hard_collapse_reasons

    def counted(left: object, right: object) -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        return original(left, right)  # type: ignore[arg-type]

    graph_module._hard_collapse_reasons = counted
    try:
        graph = build_effective_independence_graph(
            lines,
            portfolio_designs=[_portfolio_design()],
            graph_id="effective-independence-large-source-group",
            feature_flags={GRADED_INDEPENDENCE_FEATURE_FLAG: True},
            graded_independence_config=_graded_config(),
        )
    finally:
        graph_module._hard_collapse_reasons = original

    assert graph["hard_effective_line_count"] == 1
    assert graph["hard_collapse_clusters"][0]["raw_line_count"] == 100
    assert graph["hard_collapse_clusters"][0]["representative_line_id"] == "shared-publication-000"
    assert calls < 20 * len(lines)
    assert graph["mass_report"]["graded_effective_support_mass"] == 1.0
    assert graph["graded_calculus"]["pairwise_details"] == {
        "status": "not_enumerated",
        "representation": "identity_bound",
        "required_pair_count": 4_950,
        "materialized_pair_count": 0,
        "authority_posture": "advisory_only",
    }
    assert graph["graded_calculus"]["pairwise_dependencies"] == []
    assert graph["mass_report"]["independence_status"] == "recomputed"
    assert graph["mass_report"]["unestablished_pair_count"] == 0
    assert graph["mass_report"]["unestablished_pair_count_exact"] is True
    consumer = annotate_pdc_graph_with_effective_independence(
        {"claims": [{"claim_id": "rec_1"}]},
        graph,
    )
    assert (
        consumer["claims"][0]["effective_independence_summary"]["graded_effective_support_mass"]
        == 1.0
    )
    assert consumer["claims"][0]["effective_independence_summary"]["unestablished_pair_count"] == 0
    assert validate_effective_independence_graph_record(graph) == graph


def test_pair_detail_limit_keeps_unknown_dependence_explicit_for_reader() -> None:
    lines = [
        _line(
            f"unknown-line-{index}",
            primary_source=f"journal-{index}",
            study_id=f"study-{index}",
            dataset=f"dataset-{index}",
            snapshot=f"snapshot-{index}",
            preprocessing=f"prep-{index}",
            identification=f"strategy-{index}",
        )
        for index in range(3)
    ]
    graph = build_effective_independence_graph(
        lines,
        portfolio_designs=[_portfolio_design()],
        graph_id="effective-independence-limited-pairs",
        feature_flags={GRADED_INDEPENDENCE_FEATURE_FLAG: True},
        graded_independence_config=_graded_config(),
        requested_pairwise_detail_limit=1,
    )

    details = graph["graded_calculus"]["pairwise_details"]
    assert details["status"] == "not_enumerated"
    assert details["required_pair_count"] == 3
    assert details["materialized_pair_count"] == 0
    assert graph["graded_calculus"]["pairwise_detail_policy"]["effective"] == 1
    assert graph["mass_report"]["independence_status"] == "not_established"
    assert graph["mass_report"]["unestablished_pair_count"] is None
    assert graph["mass_report"]["unestablished_pair_count_exact"] is False
    assert graph["mass_report"]["unestablished_pair_ids"] == []
    assert graph["mass_report"]["unestablished_pair_groups"] == [
        {
            "claim_id": "rec_1",
            "strand": "literature",
            "polarity": "support",
            "line_ids": ["unknown-line-0", "unknown-line-1", "unknown-line-2"],
            "hard_cluster_ids": [
                "effective-hard-cluster-1",
                "effective-hard-cluster-2",
                "effective-hard-cluster-3",
            ],
            "pair_rule": "same_claim_strand_and_polarity_excluding_hard_collapse",
            "identity_source": "evidence_line_identities",
            "hard_collapse_source": "hard_collapse_clusters",
        }
    ]
    annotated = annotate_pdc_graph_with_effective_independence(
        {"claims": [{"claim_id": "rec_1"}]},
        graph,
    )
    summary = annotated["claims"][0]["effective_independence_summary"]
    assert summary["independence_status"] == "not_established"
    assert summary["unestablished_pair_count"] is None
    assert validate_effective_independence_graph_record(graph) == graph

    forged_policy = deepcopy(graph)
    forged_policy["graded_calculus"]["pairwise_detail_policy"]["constraints"] = [
        ["evidence_portfolio_default", 100]
    ]
    with pytest.raises(
        EffectiveIndependenceGraphError,
        match="policy_design_effective_independence_pair_budget_invalid",
    ):
        validate_effective_independence_graph_record(forged_policy)

    forged = deepcopy(graph)
    forged["mass_report"]["unestablished_pair_groups"][0]["line_ids"].pop()
    with pytest.raises(
        EffectiveIndependenceGraphError,
        match="policy_design_effective_independence_derived_mass_mismatch",
    ):
        validate_effective_independence_graph_record(forged)
