"""Tests for ProofStep emission in z_id_algorithm and mz_id_algorithm (Phase 3)."""

from polisyos.ir.analytics.causal_graph import CausalEdge, CausalGraphModel, EdgeMark, GraphType
from polisyos.ir.analytics.estimand import DistributionDomain, DistributionRef, SumNode

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _dag(edges: list[tuple[str, str]]) -> CausalGraphModel:
    nodes = sorted({n for e in edges for n in e})
    return CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=nodes,
        edges=[
            CausalEdge(src=s, dst=d, mark_src=EdgeMark.TAIL, mark_dst=EdgeMark.ARROW)
            for s, d in edges
        ],
    )


def _source_domain(
    domain_id: str,
    s_nodes: frozenset[str] | None = None,
    z_interventions: frozenset[str] | None = None,
    dataset_ref: str | None = None,
):
    from polisyos.foundry.methods.catalog.causal.id_engine import SourceDomain

    return SourceDomain(
        domain_id=domain_id,
        s_nodes=s_nodes or frozenset(),
        z_interventions=z_interventions or frozenset(),
        dataset_ref=dataset_ref,
    )


def _z_id(
    treatment: str,
    outcome: str,
    z_interventions: frozenset[str],
    graph: CausalGraphModel,
    dataset_ref: str | None = None,
    experimental_dataset_ref: str | None = None,
):
    from polisyos.foundry.methods.catalog.causal.id_engine import z_id_algorithm

    return z_id_algorithm(
        treatment=frozenset({treatment}),
        outcome=frozenset({outcome}),
        z_interventions=z_interventions,
        graph=graph,
        dataset_ref=dataset_ref,
        experimental_dataset_ref=experimental_dataset_ref,
    )


def _mz_id(
    treatment: str,
    outcome: str,
    source_domains,
    graph: CausalGraphModel,
    dataset_ref: str | None = None,
):
    from polisyos.foundry.methods.catalog.causal.id_engine import mz_id_algorithm

    return mz_id_algorithm(
        treatment=frozenset({treatment}),
        outcome=frozenset({outcome}),
        source_domains=source_domains,
        graph=graph,
        dataset_ref=dataset_ref,
    )


# ---------------------------------------------------------------------------
# z_id_algorithm — exact trial and observational proof steps
# ---------------------------------------------------------------------------


class TestZIdProofSteps:
    def test_empty_z_falls_back_to_standard_id(self):
        """No z-interventions → standard ID, no Z_TRANSPORT step."""
        from polisyos.foundry.methods.catalog.causal.id_engine import IdentificationStatus

        graph = _dag([("X", "Y")])
        result = _z_id("X", "Y", frozenset(), graph)
        # Should succeed via standard ID
        assert result.status is IdentificationStatus.IDENTIFIED
        assert [step.rule_name for step in result.proof_steps] == ["G_FORMULA"]

    def test_exact_trial_has_a_fixed_arm_proof(self):
        from polisyos.foundry.methods.catalog.causal.id_engine import IdentificationStatus

        graph = _dag([("X", "Y")])
        result = _z_id("X", "Y", frozenset({"X"}), graph, "ds:obs", "ds:trial")

        assert result.status is IdentificationStatus.IDENTIFIED
        assert result.estimand_ast is not None
        leaf = DistributionRef(
            domain=DistributionDomain.EXPERIMENTAL,
            variables=("Y",),
            intervention_set=("X",),
            dataset_ref="ds:trial",
        )
        assert result.estimand_ast.root == leaf
        assert result.required_distributions == [leaf]
        assert [step.rule_name for step in result.proof_steps] == ["Z_EXACT_TRIAL"]
        assert result.proof_steps[0].antecedent_vars == ("X",)
        assert result.proof_steps[0].consequent_vars == ("Y",)

    def test_z_id_returns_identification_result(self):
        from polisyos.foundry.methods.catalog.causal.id_engine import IdentificationResult

        graph = _dag([("X", "Y")])
        result = _z_id("X", "Y", frozenset({"X"}), graph)
        assert isinstance(result, IdentificationResult)

    def test_unbound_exact_trial_leaves_observational_identification_available(self):
        from polisyos.foundry.methods.catalog.causal.id_engine import IdentificationStatus

        graph = _dag([("X", "Y")])
        result = _z_id("X", "Y", frozenset({"X"}), graph, "ds:obs")

        assert result.status is IdentificationStatus.IDENTIFIED
        assert [step.rule_name for step in result.proof_steps] == ["G_FORMULA"]
        assert result.required_distributions[0].domain is DistributionDomain.SOURCE
        assert result.required_distributions[0].dataset_ref == "ds:obs"
        assert result.required_distributions[0].conditioning == ("X",)
        assert result.required_distributions[0].intervention_set == ()

    def test_z_id_proof_steps_is_list(self):
        graph = _dag([("X", "Y")])
        result = _z_id("X", "Y", frozenset({"X"}), graph)
        assert isinstance(result.proof_steps, list)

    def test_z_id_trace_non_empty(self):
        graph = _dag([("X", "Y")])
        result = _z_id("X", "Y", frozenset({"X"}), graph)
        assert len(result.trace) > 0

    def test_mediator_trial_leaves_the_observational_g_formula_intact(self):
        graph = _dag([("X", "M"), ("M", "Y")])
        result = _z_id("X", "Y", frozenset({"M"}), graph, "ds:obs", "ds:trial")

        assert result.estimand_ast is not None
        assert isinstance(result.estimand_ast.root, SumNode)
        assert result.estimand_ast.root.summation_vars == ("M",)
        assert [step.rule_name for step in result.proof_steps] == ["G_FORMULA"]
        assert [
            (ref.variables, ref.conditioning, ref.intervention_set, ref.domain, ref.dataset_ref)
            for ref in result.required_distributions
        ] == [
            (("M",), ("X",), (), DistributionDomain.SOURCE, "ds:obs"),
            (("Y",), ("M",), (), DistributionDomain.SOURCE, "ds:obs"),
        ]


# ---------------------------------------------------------------------------
# mz_id_algorithm — MZ_FACTORIZE and S_DOMAIN_SELECT ProofSteps
# ---------------------------------------------------------------------------


class TestMzIdProofSteps:
    def test_no_source_domains_falls_back_to_standard_id(self):
        """Empty source_domains → standard ID fallback."""
        from polisyos.foundry.methods.catalog.causal.id_engine import IdentificationStatus

        graph = _dag([("X", "Y")])
        result = _mz_id("X", "Y", [], graph)
        # Standard ID on simple DAG should succeed
        assert result.status is IdentificationStatus.IDENTIFIED

    def test_single_domain_no_s_no_z(self):
        """Domain with no S-nodes, no Z: should run standard ID."""
        from polisyos.foundry.methods.catalog.causal.id_engine import IdentificationStatus

        graph = _dag([("X", "Y")])
        dom = _source_domain("dom1")
        result = _mz_id("X", "Y", [dom], graph)
        assert result.status is IdentificationStatus.IDENTIFIED

    def test_single_domain_with_exact_trial_uses_its_experimental_law(self):
        from polisyos.foundry.methods.catalog.causal.id_engine import IdentificationStatus

        graph = _dag([("X", "Y")])
        dom = _source_domain("dom1", z_interventions=frozenset({"X"}), dataset_ref="ds:trial")
        result = _mz_id("X", "Y", [dom], graph)
        assert result.status is IdentificationStatus.IDENTIFIED
        assert [step.rule_name for step in result.proof_steps] == ["Z_EXACT_TRIAL"]
        assert result.required_distributions[0].dataset_ref == "ds:trial"
        assert result.required_distributions[0].intervention_set == ("X",)

    def test_mz_id_trace_non_empty(self):
        graph = _dag([("X", "Y")])
        dom = _source_domain("dom1")
        result = _mz_id("X", "Y", [dom], graph)
        assert len(result.trace) > 0

    def test_connected_parent_districts_do_not_prove_a_marginal_effect(self):
        from polisyos.foundry.methods.catalog.causal.id_engine import IdentificationStatus

        graph = _dag([("X", "Y"), ("Z", "Y")])
        dom1 = _source_domain("dom1", z_interventions=frozenset({"Y"}), dataset_ref="ds:y")
        dom2 = _source_domain("dom2", z_interventions=frozenset({"Z"}), dataset_ref="ds:z")
        result = _mz_id("X", "Y", [dom1, dom2], graph)
        assert result.status is IdentificationStatus.ORACLE_NEEDED
        assert result.estimand_ast is None
        assert result.hedge_certificate is None
        assert "cross-component parents require a kernel derivation" in "\n".join(result.trace)

    def test_s_domain_select_step_has_correct_antecedents(self):
        """S_DOMAIN_SELECT steps (if emitted) reference domain and c-component vars."""
        graph = _dag([("X", "Y"), ("Z", "Y")])
        dom1 = _source_domain("dom1", s_nodes=frozenset({"X"}))
        dom2 = _source_domain("dom2", s_nodes=frozenset({"Z"}))
        result = _mz_id("X", "Y", [dom1, dom2], graph)
        for step in result.proof_steps:
            if step.rule_name == "S_DOMAIN_SELECT":
                # Each S_DOMAIN_SELECT step should document which c-component
                assert len(step.consequent_vars) > 0 or len(step.applied_to_graph_state) > 0

    def test_mz_id_result_is_identification_result(self):
        from polisyos.foundry.methods.catalog.causal.id_engine import IdentificationResult

        graph = _dag([("X", "Y")])
        result = _mz_id("X", "Y", [_source_domain("d1")], graph)
        assert isinstance(result, IdentificationResult)

    def test_multiple_domains_same_graph_no_crash(self):
        """Smoke test: multiple domains with overlapping S-nodes should not crash."""
        graph = _dag([("W", "X"), ("X", "Y")])
        dom1 = _source_domain("d1", s_nodes=frozenset({"W"}), z_interventions=frozenset({"X"}))
        dom2 = _source_domain("d2", s_nodes=frozenset({"X"}))
        result = _mz_id("X", "Y", [dom1, dom2], graph)
        # Should not raise, status is valid
        from polisyos.foundry.methods.catalog.causal.id_engine import IdentificationStatus

        assert result.status in set(IdentificationStatus)
