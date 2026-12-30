"""Tests for Phase 4 counterfactual transportability."""

from __future__ import annotations

import pytest

from polisyos.foundry.methods.catalog.causal.ctf_transport import (
    build_ctf_selection_diagram,
    ctf_transport_bounds,
    ctf_transportability,
)
from polisyos.foundry.methods.catalog.causal.id_engine import (
    CtfQuery,
    IdentificationResult,
    IdentificationStatus,
    SourceDomain,
)
from polisyos.ir.analytics.causal_graph import (
    CausalEdge,
    CausalGraphModel,
    EdgeMark,
    GraphType,
)
from polisyos.ir.analytics.estimand import DistributionDomain, DistributionRef
from polisyos.ir.analytics.knowledge_base import DataKnowledgeBase, DistributionAvailability
from polisyos.ir.analytics.negative_certificate import BlockingType, NegativeCertificate
from polisyos.ir.analytics.partial_identification import BoundMethod
from polisyos.ir.analytics.transportability import SNode


def _dag(
    edges: list[tuple[str, str]],
    *,
    extra_nodes: tuple[str, ...] = (),
) -> CausalGraphModel:
    nodes = sorted({node for edge in edges for node in edge} | set(extra_nodes))
    return CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=nodes,
        edges=[
            CausalEdge(src=src, dst=dst, mark_src=EdgeMark.TAIL, mark_dst=EdgeMark.ARROW)
            for src, dst in edges
        ],
    )


def _bow_arc_graph() -> CausalGraphModel:
    return CausalGraphModel(
        graph_type=GraphType.ADMG,
        nodes=["X", "Y"],
        edges=[
            CausalEdge(src="X", dst="Y", mark_src=EdgeMark.TAIL, mark_dst=EdgeMark.ARROW),
            CausalEdge(src="X", dst="Y", mark_src=EdgeMark.ARROW, mark_dst=EdgeMark.ARROW),
        ],
    )


def _snode(variable: str) -> SNode:
    return SNode(
        target_variable=variable,
        context_dimension="mechanism_shift",
        source_value=0.0,
        target_value=1.0,
        delta=1.0,
        severity="medium",
    )


@pytest.mark.parametrize("with_trial", [False, True], ids=["observations", "with_trial"])
@pytest.mark.parametrize(
    ("kind", "evidence", "expected_query"),
    [
        ("pn", (("Y", 1.0),), "P(Y_{X=0} | X=1, Y=1)"),
        ("pns", (), "P(Y_{X=1}, Y_{X=0})"),
    ],
)
def test_ctf_transport_retains_joint_coupling_limitation(
    with_trial: bool,
    kind: str,
    evidence: tuple[tuple[str, float], ...],
    expected_query: str,
) -> None:
    graph = _dag([("X", "Y")])
    query = CtfQuery(
        outcome="Y",
        intervention=(("X", 1.0),),
        evidence=evidence,
        kind=kind,
    )
    source_domains = [SourceDomain(domain_id="observations", dataset_ref="ds:obs")]
    if with_trial:
        source_domains.append(
            SourceDomain(
                domain_id="trial", dataset_ref="ds:trial", z_interventions=frozenset({"X"})
            )
        )
    selection_diagram = build_ctf_selection_diagram(
        graph=graph, s_nodes=[_snode("Y")], source_domains=source_domains
    )
    result = ctf_transportability(query, selection_diagram, source_domains=source_domains)

    assert isinstance(result, IdentificationResult)
    assert result.status is IdentificationStatus.ORACLE_NEEDED
    assert result.estimand_ast is None
    assert result.hedge_certificate is None
    assert result.required_distributions == []
    assert result.metadata["limitation"] == "joint_counterfactual_coupling_unverified"
    assert result.query_str == expected_query
    rules = [step.rule_name for step in result.proof_steps]
    assert rules[0] == "CTF_TRANSPORT_START"
    assert rules[-1] == "ID_STAR_JOINT_COUPLING_ORACLE_REQUIRED"
    assert "ID_STAR_STEP3" not in rules


def test_ctf_transport_trial_cannot_supply_a_joint_law_for_affected_factual_evidence() -> None:
    graph = CausalGraphModel(
        graph_type=GraphType.ADMG,
        nodes=["X", "Y", "Z"],
        edges=[
            CausalEdge(src="X", dst="Y"),
            CausalEdge(src="X", dst="Z"),
            CausalEdge(src="Y", dst="Z", mark_src=EdgeMark.ARROW, mark_dst=EdgeMark.ARROW),
        ],
    )
    source_domains = [
        SourceDomain(domain_id="observations", dataset_ref="ds:obs"),
        SourceDomain(domain_id="trial", dataset_ref="ds:trial", z_interventions=frozenset({"X"})),
    ]
    diagram = build_ctf_selection_diagram(graph=graph, s_nodes=[_snode("Y")])
    query = CtfQuery(outcome="Y", intervention=(("X", 1.0),), evidence=(("Z", 1.0),))

    result = ctf_transportability(query, diagram, source_domains=source_domains)

    assert isinstance(result, IdentificationResult)
    assert result.status is IdentificationStatus.ORACLE_NEEDED
    assert result.metadata["limitation"] == "joint_counterfactual_coupling_unverified"
    assert result.estimand_ast is None
    assert result.hedge_certificate is None
    assert result.query_str == "P(Y_{X=1} | Z=1)"
    assert result.proof_steps[0].rule_name == "CTF_TRANSPORT_START"
    assert result.proof_steps[-1].antecedent_vars == ("Y", "Z")


def test_ctf_transport_non_transportable() -> None:
    graph = _bow_arc_graph()
    query = CtfQuery(outcome="Y", intervention=(("X", 1.0),), kind="single_world")
    selection_diagram = build_ctf_selection_diagram(graph=graph, s_nodes=[_snode("Y")])

    result = ctf_transportability(query, selection_diagram)

    assert isinstance(result, NegativeCertificate)
    assert result.blocking_type is BlockingType.S_NODE_UNRESOLVED
    assert result.partial_bounds is not None
    assert result.partial_bounds.method is BoundMethod.TRANSPORT_BOUNDS


def test_ctf_transport_reduces_to_l2() -> None:
    graph = _dag([], extra_nodes=("X", "Y"))
    query = CtfQuery(outcome="Y", intervention=(("X", 1.0),), kind="single_world")
    selection_diagram = build_ctf_selection_diagram(graph=graph, s_nodes=[_snode("Y")])

    result = ctf_transportability(query, selection_diagram)

    assert isinstance(result, IdentificationResult)
    assert result.status is IdentificationStatus.IDENTIFIED
    assert result.estimand_ast is not None
    assert isinstance(result.estimand_ast.root, DistributionRef)
    assert result.estimand_ast.root.intervention_set == ()
    assert any(step.rule_name == "CTF_R3" for step in result.proof_steps)


def test_ctf_transport_bounds() -> None:
    graph = _bow_arc_graph()
    query = CtfQuery(outcome="Y", intervention=(("X", 1.0),), kind="single_world")
    selection_diagram = build_ctf_selection_diagram(graph=graph, s_nodes=[_snode("Y")])

    bounds = ctf_transport_bounds(query, selection_diagram)

    assert bounds.method is BoundMethod.TRANSPORT_BOUNDS
    assert bounds.lower_bound == 0.0
    assert bounds.upper_bound == 1.0
    assert "query_kind=single_world" in bounds.assumptions_used


def test_ctf_transport_multi_domain() -> None:
    graph = _dag([], extra_nodes=("X", "Y"))
    query = CtfQuery(outcome="Y", intervention=(("X", 1.0),), kind="single_world")
    source_domains = [
        SourceDomain(domain_id="source_obs", dataset_ref="study_obs"),
        SourceDomain(
            domain_id="source_rct", z_interventions=frozenset({"X"}), dataset_ref="study_rct"
        ),
    ]
    selection_diagram = build_ctf_selection_diagram(graph=graph, source_domains=source_domains)

    result = ctf_transportability(
        query,
        selection_diagram,
        source_domains=source_domains,
    )

    assert isinstance(result, IdentificationResult)
    assert result.status is IdentificationStatus.IDENTIFIED
    assert any(step.rule_name == "CTF_TRANSPORT_MZ" for step in result.proof_steps)
    assert result.estimand_ast is not None
    refs = result.estimand_ast.collect_distribution_refs()
    assert refs
    assert refs[0].dataset_ref == "study_obs"
    assert refs[0].domain is DistributionDomain.SOURCE


@pytest.mark.parametrize("selection_target", ["Y", "M"])
def test_shifted_source_observations_cannot_supply_the_target_leaf(selection_target: str) -> None:
    graph = _dag(
        [("M", "Y")] if selection_target == "M" else [],
        extra_nodes=("X", "Y"),
    )
    query = CtfQuery(outcome="Y", intervention=(("X", 1.0),), kind="single_world")
    shifted = SourceDomain(
        domain_id="observations",
        s_nodes=frozenset({selection_target}),
        dataset_ref="ds:obs",
    )
    diagram = build_ctf_selection_diagram(graph=graph, source_domains=[shifted])

    result = ctf_transportability(query, diagram, source_domains=[shifted], dataset_ref="ds:obs")

    assert isinstance(result, IdentificationResult)
    assert result.status is IdentificationStatus.IDENTIFIED
    assert result.estimand_ast is not None
    assert result.estimand_ast.required_datasets() == []
    [leaf] = result.required_distributions
    assert leaf.domain is DistributionDomain.TARGET
    assert leaf.variables == ("Y",)
    assert leaf.dataset_ref is None
    assert any(step.rule_name == "CTF_TARGET_OBSERVATION_REQUIRED" for step in result.proof_steps)

    trial = SourceDomain(
        domain_id="trial", z_interventions=frozenset({"X"}), dataset_ref="ds:trial"
    )
    mixed = ctf_transportability(query, diagram, source_domains=[shifted, trial])

    assert isinstance(mixed, IdentificationResult)
    assert mixed.status is IdentificationStatus.ORACLE_NEEDED
    assert mixed.metadata["limitation_reason"] == "ctf_experimental_law_unresolved"
    assert mixed.estimand_ast is None
    assert mixed.hedge_certificate is None
    assert not mixed.required_distributions

    same_population = SourceDomain(domain_id="observations", dataset_ref="ds:obs")
    available = ctf_transportability(
        query, build_ctf_selection_diagram(graph=graph), source_domains=[same_population]
    )
    assert isinstance(available, IdentificationResult)
    assert available.status is IdentificationStatus.IDENTIFIED
    [observed] = available.required_distributions
    assert observed.domain is DistributionDomain.SOURCE
    assert observed.variables == ("Y",)
    assert observed.dataset_ref == "ds:obs"


def test_point_conditioned_transport_requires_its_own_target_observations() -> None:
    graph = _dag([("X", "Y")])
    selection = build_ctf_selection_diagram(graph=graph, s_nodes=[_snode("Y")])
    query = CtfQuery(
        outcome="Y",
        intervention=(("X", 1.0),),
        evidence=(("X", 1.0),),
        kind="ett",
    )
    source_domains = [
        SourceDomain(domain_id="source", s_nodes=frozenset({"Y"}), dataset_ref="source-rows"),
        SourceDomain(domain_id="sibling", dataset_ref="other-source-rows"),
    ]
    identified = ctf_transportability(
        query, selection, source_domains=source_domains, dataset_ref="source-rows"
    )

    assert isinstance(identified, IdentificationResult)
    assert identified.status is IdentificationStatus.IDENTIFIED
    assert identified.estimand_ast is not None
    leaf = identified.estimand_ast.root
    assert isinstance(leaf, DistributionRef)
    assert leaf.domain is DistributionDomain.TARGET
    assert leaf.dataset_ref is None
    assert leaf.conditioning_values == (("X", 1.0),)
    assert identified.required_distributions == [leaf]
    rules = {step.rule_name for step in identified.proof_steps}
    assert "CTF_TARGET_OBSERVATION_REQUIRED" in rules
    assert "CTF_TRANSPORT_EXACT" not in rules and "CTF_TRANSPORT_MZ" not in rules

    source_only = DataKnowledgeBase.from_dataset_refs(
        source_ref="source-rows", source_vars=("X", "Y")
    )
    actual_target = DataKnowledgeBase.from_dataset_refs(
        source_ref="source-rows",
        source_vars=("X", "Y"),
        target_ref="target-rows",
        target_vars=("X", "Y"),
    )
    assert source_only.can_identify_distribution(leaf) == (
        DistributionAvailability.UNAVAILABLE,
        None,
    )
    assert actual_target.can_identify_distribution(leaf) == (
        DistributionAvailability.AVAILABLE,
        "target-rows",
    )


def test_proxy_trial_cannot_supply_the_point_conditioned_observational_law() -> None:
    graph = _dag([("X", "M"), ("M", "Y")])
    query = CtfQuery(
        outcome="Y",
        intervention=(("X", 1.0),),
        evidence=(("X", 1.0),),
        kind="ett",
    )
    trial = SourceDomain(
        domain_id="trial", z_interventions=frozenset({"M"}), dataset_ref="ds:trial"
    )
    selection = build_ctf_selection_diagram(graph=graph, source_domains=[trial])

    for dataset_ref in (None, "ds:trial"):
        unresolved = ctf_transportability(
            query, selection, source_domains=[trial], dataset_ref=dataset_ref
        )
        assert isinstance(unresolved, IdentificationResult)
        assert unresolved.status is IdentificationStatus.ORACLE_NEEDED
        assert unresolved.metadata["limitation_reason"] == "ctf_experimental_law_unresolved"
        assert unresolved.estimand_ast is None
        assert unresolved.hedge_certificate is None
        assert unresolved.required_distributions == []

    observation = SourceDomain(domain_id="observational", dataset_ref="ds:obs")
    for domains in ([trial, observation], [observation, trial]):
        identified = ctf_transportability(query, selection, source_domains=domains)
        assert isinstance(identified, IdentificationResult)
        assert identified.status is IdentificationStatus.IDENTIFIED
        [leaf] = identified.required_distributions
        assert leaf.domain is DistributionDomain.SOURCE
        assert leaf.dataset_ref == "ds:obs"
        assert leaf.intervention_set == ()
        assert leaf.conditioning_values == (("X", 1.0),)


def test_experimental_counterfactual_uncertainty_does_not_inherit_an_observational_hedge() -> None:
    graph = _bow_arc_graph()
    query = CtfQuery(outcome="Y", intervention=(("X", 1.0),), kind="single_world")
    selection = build_ctf_selection_diagram(graph=graph)
    trial = SourceDomain(
        domain_id="trial", z_interventions=frozenset({"X"}), dataset_ref="ds:trial"
    )

    observational = ctf_transportability(query, selection)
    assert isinstance(observational, NegativeCertificate)
    assert observational.blocking_type is BlockingType.HEDGE_STRUCTURE

    unresolved = ctf_transportability(query, selection, source_domains=[trial])
    assert isinstance(unresolved, IdentificationResult)
    assert unresolved.status is IdentificationStatus.ORACLE_NEEDED
    assert unresolved.metadata["limitation_reason"] == "ctf_experimental_reduction_unsupported"
    assert unresolved.query_str == "P(Y_{X=1})"
    assert unresolved.estimand_ast is None
    assert unresolved.hedge_certificate is None
    assert all(step.rule_name != "CTF_TRANSPORT_FALLBACK" for step in unresolved.proof_steps)
