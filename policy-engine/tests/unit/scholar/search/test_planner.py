"""Tests for Scholar research-brief and query-graph planning."""

from __future__ import annotations

from polisyos.core.contracts.scholar import ResearchIntent
from polisyos.scholar.search.models import SearchBudgetControls, SearchConstraints
from polisyos.scholar.search.planner import (
    apply_adaptive_query_reformulation,
    bind_query_graph_replay_context,
    build_research_brief,
    plan_query_graph,
)
from polisyos.scholar_requirement import ScholarSupportRequirementCompiler


def test_build_research_brief_from_intent_uses_domain_perspectives():
    brief = build_research_brief(
        intent=ResearchIntent(
            domain="labor",
            topic="minimum wage effects on youth employment",
            jurisdiction="United States",
            seed_sources=[],
        ),
        locale="en-US",
    )

    assert brief.question == "minimum wage effects on youth employment"
    assert brief.domain == "labor"
    assert "United States" in brief.jurisdictions
    assert "official labor regulation" in brief.perspectives
    assert "academic" in brief.required_source_types
    assert "dol.gov" in brief.preferred_domains


def test_plan_query_graph_expands_perspectives_and_jurisdictions():
    brief = build_research_brief(
        question="carbon border adjustment fiscal impact",
        locale="en-US",
        perspectives=["official policy source", "cross-jurisdiction comparison"],
    )
    graph = plan_query_graph(brief, max_depth=1, per_perspective_queries=2)

    assert len(graph.root_node_ids) == 1
    assert len(graph.nodes) >= 5
    assert any(node.perspective == "official policy source" for node in graph.nodes)
    assert any("site:" in node.query for node in graph.nodes if node.depth == 1)


def test_apply_adaptive_query_reformulation_adds_children_for_low_yield_node():
    brief = build_research_brief(question="land value tax pilot evaluation")
    graph = plan_query_graph(brief, max_depth=1, per_perspective_queries=1)
    root_node_id = graph.root_node_ids[0]
    root = graph.node_by_id(root_node_id)
    root.hit_count = 0

    children = apply_adaptive_query_reformulation(
        graph,
        node_id=root_node_id,
        min_hit_count=2,
        max_children=2,
    )

    assert len(children) >= 1
    assert all(child.parent_id == root_node_id for child in children)
    assert all(child.depth == 1 for child in children)


def test_query_mode_population_and_replay_inputs_change_query_identity():
    brief = build_research_brief(question="Programme 10% wage _pilot", locale="en-US")
    compiler = ScholarSupportRequirementCompiler()

    def requirement(population_scope: str):
        return compiler.compile(
            {
                "run_id": "run.query-replay",
                "authority_level": "production",
                "claims": [
                    {
                        "claim_id": "claim.programme.1",
                        "claim_text": "The programme affected employment.",
                        "claim_type": "causal",
                        "claim_family": "causal",
                        "claim_use": "decision_support",
                        "population_scope": population_scope,
                        "metadata": {
                            "comparison_scope": "eligible non-participants",
                            "support_gap": "employment effect by eligible group",
                        },
                    }
                ],
            }
        ).requirements[0]

    first = plan_query_graph(brief, max_depth=0, requirement_specs=[requirement("youth")])
    changed_population = plan_query_graph(
        brief,
        max_depth=0,
        requirement_specs=[requirement("older workers")],
    )
    first_root = first.node_by_id(first.root_node_ids[0])
    changed_root = changed_population.node_by_id(changed_population.root_node_ids[0])

    assert first_root.query == "Programme 10% wage _pilot"
    assert first_root.query_mode == "literal"
    assert first_root.claim_contexts[0].population_scope == "youth"
    assert first_root.claim_contexts[0].comparison_scope == "eligible non-participants"
    assert first_root.claim_contexts[0].support_gap == "employment effect by eligible group"
    assert first_root.node_id != changed_root.node_id

    budgets = SearchBudgetControls(max_search_queries=3, max_fetch_pages=7)
    constraints = SearchConstraints(locale="en-US")
    bind_query_graph_replay_context(
        first,
        constraints=constraints,
        budgets=budgets,
        result_limit=7,
    )
    bind_query_graph_replay_context(
        changed_population,
        constraints=constraints,
        budgets=budgets,
        result_limit=7,
    )
    assert first_root.replay_context is not None
    assert changed_root.replay_context is not None
    assert first_root.replay_context.replay_key != changed_root.replay_context.replay_key

    explicit_template = plan_query_graph(brief, max_depth=0, root_query_mode="template")
    template_root = explicit_template.node_by_id(explicit_template.root_node_ids[0])
    bind_query_graph_replay_context(
        explicit_template,
        constraints=constraints,
        budgets=budgets,
        result_limit=7,
    )
    assert template_root.query == first_root.query
    assert template_root.query_mode == "template"
    assert template_root.replay_context is not None
    assert template_root.replay_context.replay_key != first_root.replay_context.replay_key
