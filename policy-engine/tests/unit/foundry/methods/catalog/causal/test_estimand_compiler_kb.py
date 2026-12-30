"""Tests for EstimandCompiler with knowledge_base wiring and ExecutorGraph output."""

import dataclasses
from collections.abc import Callable

import pytest

from polisyos.foundry.methods.catalog.causal.ast_lowerer import recursive_compile
from polisyos.foundry.methods.catalog.causal.do_calculus import rewrite_estimand
from polisyos.foundry.methods.catalog.causal.estimand_compiler import (
    EstimatorRecommendation,
    ExecutorGraph,
    ExecutorNode,
    compile_estimand,
    compile_to_method_dag_nodes,
    recommend_estimator,
)
from polisyos.ir.analytics.causal_graph import CausalEdge, CausalGraphModel, GraphType
from polisyos.ir.analytics.estimand import (
    ConditionalInterventionNode,
    CounterfactualNode,
    CrossWorldNode,
    DistributionDomain,
    DistributionRef,
    EdgeInterventionAssignment,
    EdgeInterventionNode,
    EstimandAST,
    EstimandNode,
    ModifiedTreatmentPolicyNode,
    OperatorApplyNode,
    ProductNode,
    ProxyAdjustmentNode,
    StochasticInterventionNode,
    StochasticPolicy,
    make_backdoor_estimand,
    make_counterfactual_estimand,
    make_frontdoor_estimand,
    make_transport_reweight_estimand,
)
from polisyos.ir.analytics.knowledge_base import (
    DataKnowledgeBase,
    DatasetEntry,
    DistributionAvailability,
)


def make_full_kb(ast: EstimandAST) -> DataKnowledgeBase:
    """Provide the one source table used by the backdoor estimand."""
    (source_ref,) = set(ast.required_datasets())
    return DataKnowledgeBase.from_dataset_refs(source_ref=source_ref, source_vars=ast.all_variables)


def make_missing_kb():
    """KB with no datasets — everything UNAVAILABLE."""
    return DataKnowledgeBase(datasets=())


class TestKnowledgeBaseWiring:
    def test_full_kb_confidence_within_bounds(self):
        ast = make_backdoor_estimand(
            treatment="X", outcome="Y", adjustment_set=("Z",), dataset_ref="ds1"
        )
        kb = make_full_kb(ast)
        rec = recommend_estimator(ast, n_obs=500, covariate_dim=3, knowledge_base=kb)
        assert 0.0 <= rec.confidence <= 1.0

    def test_missing_data_reduces_confidence(self):
        ast = make_backdoor_estimand(
            treatment="X", outcome="Y", adjustment_set=("Z",), dataset_ref="ds1"
        )
        kb_none = make_missing_kb()
        kb_full = make_full_kb(ast)
        rec_none = recommend_estimator(ast, n_obs=500, covariate_dim=3, knowledge_base=kb_none)
        rec_full = recommend_estimator(ast, n_obs=500, covariate_dim=3, knowledge_base=kb_full)
        assert rec_none.confidence < rec_full.confidence

    def test_none_kb_baseline_unchanged(self):
        ast = make_backdoor_estimand(
            treatment="X", outcome="Y", adjustment_set=("Z",), dataset_ref="ds1"
        )
        rec1 = recommend_estimator(ast, n_obs=500, covariate_dim=3, knowledge_base=None)
        rec2 = recommend_estimator(ast, n_obs=500, covariate_dim=3, knowledge_base=None)
        assert rec1.confidence == rec2.confidence
        assert rec1.strategy == rec2.strategy

    def test_recommend_returns_estimator_recommendation(self):
        ast = make_backdoor_estimand(treatment="X", outcome="Y", adjustment_set=("Z",))
        rec = recommend_estimator(ast, n_obs=200, covariate_dim=2, knowledge_base=None)
        assert isinstance(rec, EstimatorRecommendation)


class TestExecutorGraph:
    def test_compile_returns_executor_graph(self):
        ast = make_backdoor_estimand(
            treatment="X", outcome="Y", adjustment_set=("Z",), dataset_ref="ds1"
        )
        rec = recommend_estimator(ast, n_obs=500, covariate_dim=3, knowledge_base=None)
        eg = compile_to_method_dag_nodes(
            ast, rec, run_id="test-run", use_cross_fitting=False, knowledge_base=None
        )
        assert isinstance(eg, ExecutorGraph)

    def test_nodes_nonempty_for_backdoor(self):
        ast = make_backdoor_estimand(
            treatment="X", outcome="Y", adjustment_set=("Z",), dataset_ref="ds1"
        )
        rec = recommend_estimator(ast, n_obs=500, covariate_dim=3, knowledge_base=None)
        eg = compile_to_method_dag_nodes(
            ast, rec, run_id="r1", use_cross_fitting=False, knowledge_base=None
        )
        assert len(eg.nodes) > 0

    def test_all_nodes_are_executor_nodes(self):
        ast = make_backdoor_estimand(treatment="X", outcome="Y", adjustment_set=("Z",))
        rec = recommend_estimator(ast, n_obs=200, covariate_dim=2, knowledge_base=None)
        eg = compile_to_method_dag_nodes(
            ast, rec, run_id="r2", use_cross_fitting=False, knowledge_base=None
        )
        for node in eg.nodes:
            assert isinstance(node, ExecutorNode)

    def test_edges_are_tuples_of_pairs(self):
        ast = make_backdoor_estimand(treatment="X", outcome="Y", adjustment_set=("Z",))
        rec = recommend_estimator(ast, n_obs=200, covariate_dim=2, knowledge_base=None)
        eg = compile_to_method_dag_nodes(
            ast, rec, run_id="r3", use_cross_fitting=False, knowledge_base=None
        )
        for edge in eg.edges:
            assert len(edge) == 2
            assert isinstance(edge[0], str) and isinstance(edge[1], str)

    def test_nuisance_schedule_subset_of_node_ids(self):
        ast = make_backdoor_estimand(treatment="X", outcome="Y", adjustment_set=("Z",))
        rec = recommend_estimator(ast, n_obs=200, covariate_dim=2, knowledge_base=None)
        eg = compile_to_method_dag_nodes(
            ast, rec, run_id="r4", use_cross_fitting=True, knowledge_base=None
        )
        node_ids = {n.node_id for n in eg.nodes}
        for nid in eg.nuisance_schedule:
            assert nid in node_ids

    def test_to_method_dag_dicts_backward_compat(self):
        ast = make_backdoor_estimand(treatment="X", outcome="Y", adjustment_set=("Z",))
        rec = recommend_estimator(ast, n_obs=200, covariate_dim=2, knowledge_base=None)
        eg = compile_to_method_dag_nodes(
            ast, rec, run_id="r5", use_cross_fitting=False, knowledge_base=None
        )
        dicts = eg.to_method_dag_dicts()
        assert isinstance(dicts, list)
        assert len(dicts) == len(eg.nodes)
        for d in dicts:
            assert isinstance(d, dict)
            assert "node_id" in d

    def test_execution_plan_projection_versions_fqn_and_preserves_compiler_controls(self):
        graph = ExecutorGraph(
            nodes=(
                ExecutorNode(
                    node_id="nuisance",
                    method_fqn="causal.nuisance.outcome_model",
                    method_version="1.2.0",
                    params={"model": "linear"},
                    depends_on=(),
                    reads_slots=("features",),
                    writes_slots=("estimate",),
                    is_nuisance=True,
                    backend="custom",
                    backend_target="sklearn.LinearRegression",
                    dataset_ref="dataset:source",
                ),
                ExecutorNode(
                    node_id="estimate",
                    method_fqn="causal.hte.dr_learner",
                    method_version="2.0.0",
                    params={},
                    depends_on=("nuisance",),
                    reads_slots=("estimate",),
                    writes_slots=("effect",),
                    skip_if_failed=("nuisance",),
                ),
            ),
            edges=(("nuisance", "estimate"),),
            nuisance_schedule=("nuisance",),
        )

        projected = graph.to_execution_plan_method_dag_dicts()

        assert projected[0]["method_fqn"] == "causal.nuisance.outcome_model@1.2.0"
        assert projected[0]["execution_strategy"] == "custom"
        assert projected[0]["backend_target"] == "sklearn.LinearRegression"
        assert projected[0]["is_nuisance"] is True
        assert projected[0]["dataset_ref"] == "dataset:source"
        assert projected[1]["method_fqn"] == "causal.hte.dr_learner@2.0.0"
        assert projected[1]["skip_if_failed"] == ["nuisance"]
        assert graph.to_method_dag_dicts()[0]["method_fqn"] == "causal.nuisance.outcome_model"

        mismatched_version = ExecutorGraph(
            nodes=(
                ExecutorNode(
                    node_id="mismatch",
                    method_fqn="causal.nuisance.outcome_model@1.0.0",
                    method_version="2.0.0",
                    params={},
                    depends_on=(),
                    reads_slots=(),
                    writes_slots=(),
                ),
            ),
            edges=(),
            nuisance_schedule=(),
        )
        with pytest.raises(ValueError, match="executor_method_fqn_version_mismatch"):
            mismatched_version.to_execution_plan_method_dag_dicts()

    def test_executor_graph_is_frozen(self):
        ast = make_backdoor_estimand(treatment="X", outcome="Y", adjustment_set=("Z",))
        rec = recommend_estimator(ast, n_obs=200, covariate_dim=2, knowledge_base=None)
        eg = compile_to_method_dag_nodes(
            ast, rec, run_id="r6", use_cross_fitting=False, knowledge_base=None
        )
        with pytest.raises((AttributeError, TypeError, dataclasses.FrozenInstanceError)):
            eg.run_id = "mutated"


class TestCompileEstimandEndToEnd:
    def test_backdoor_pipeline(self):
        ast = make_backdoor_estimand(
            treatment="X", outcome="Y", adjustment_set=("Z",), dataset_ref="ds1"
        )
        rec, eg = compile_estimand(
            ast,
            run_id="e2e-1",
            n_obs=500,
            covariate_dim=3,
            use_cross_fitting=False,
            knowledge_base=None,
        )
        assert isinstance(rec, EstimatorRecommendation)
        assert isinstance(eg, ExecutorGraph)
        assert len(eg.nodes) > 0

    def test_frontdoor_pipeline(self):
        ast = make_frontdoor_estimand(treatment="X", outcome="Y", mediator="M", dataset_ref="ds1")
        rec, eg = compile_estimand(
            ast,
            run_id="e2e-2",
            n_obs=500,
            covariate_dim=2,
            use_cross_fitting=False,
            knowledge_base=None,
        )
        assert isinstance(eg, ExecutorGraph)

    @pytest.mark.parametrize("supply_kb", [False, True], ids=["no-kb", "observational-kb"])
    def test_transport_pipeline(self, supply_kb: bool) -> None:
        ast = make_transport_reweight_estimand(
            treatment="X",
            outcome="Y",
            reweighting_vars=("Z",),
            source_dataset_ref="src",
            target_dataset_ref="tgt",
        )
        kb = (
            DataKnowledgeBase.from_dataset_refs(
                source_ref="src", source_vars=("X", "Y", "Z"), target_ref="tgt", target_vars=("Z",)
            )
            if supply_kb
            else None
        )
        _, eg = compile_estimand(
            ast,
            run_id="e2e-3",
            n_obs=300,
            covariate_dim=2,
            use_cross_fitting=False,
            knowledge_base=kb,
        )
        assert any(node.method_fqn == "causal.transport.density_ratio" for node in eg.nodes)

    def test_compile_with_kb(self):
        ast = make_backdoor_estimand(
            treatment="X", outcome="Y", adjustment_set=("Z",), dataset_ref="ds_kb"
        )
        kb = make_full_kb(ast)
        rec, eg = compile_estimand(
            ast,
            run_id="kb-1",
            n_obs=500,
            covariate_dim=3,
            use_cross_fitting=False,
            knowledge_base=kb,
        )
        assert isinstance(eg, ExecutorGraph)
        assert isinstance(rec, EstimatorRecommendation)


def _interventional_ast(factor: DistributionRef) -> EstimandAST:
    return EstimandAST(
        query_str="P(Y|do(X), C)",
        root=factor,
        treatment="X",
        outcome="Y",
        all_variables=("X", "C", "Y"),
        schema_version="1.1" if factor.conditioning_values else "1.0",
        object_kind="distribution",
    )


@pytest.mark.parametrize(
    ("entry_changes", "detail"),
    [
        pytest.param({}, "verified arm input required", id="exact-kb-match"),
        pytest.param({"available_interventions": (("X", "C"),)}, "unavailable", id="joint"),
        pytest.param({"dataset_ref": "other"}, "unavailable", id="wrong-ref"),
        pytest.param(
            {"availability": DistributionAvailability.PROXY_ONLY}, "proxy_only", id="proxy"
        ),
        pytest.param(None, "knowledge_base_missing", id="no-kb"),
    ],
)
@pytest.mark.parametrize("conditioning_values", [(), (("C", 0.0),)], ids=["free", "fixed"])
@pytest.mark.parametrize("compile_plan", [compile_estimand, recursive_compile])
def test_interventional_input_refusal_reaches_compiler_caller(
    entry_changes: dict[str, object] | None,
    detail: str,
    conditioning_values: tuple[tuple[str, float], ...],
    compile_plan: Callable[..., object],
) -> None:
    factor = DistributionRef(
        variables=("Y",),
        conditioning=("C",),
        conditioning_values=conditioning_values,
        intervention_set=("X",),
        dataset_ref="selected",
        domain=DistributionDomain.SOURCE,
    )
    kb = None
    if entry_changes is not None:
        entry = DatasetEntry(
            dataset_ref="selected",
            variables=("X", "C", "Y"),
            domain=factor.domain,
            available_interventions=(("X",),),
        )
        kb = DataKnowledgeBase(datasets=(entry.model_copy(update=entry_changes),))

    with pytest.raises(ValueError, match=rf"interventional_distribution_.*\({detail}\)$"):
        compile_plan(_interventional_ast(factor), run_id="interventional", knowledge_base=kb)


@pytest.mark.parametrize("domain", tuple(DistributionDomain))
def test_compiler_keeps_interventional_regime_at_the_rewrite_boundary(
    domain: DistributionDomain,
) -> None:
    factor = DistributionRef(
        variables=("Y",),
        conditioning=("C",),
        intervention_set=("X",),
        dataset_ref="trial",
        domain=domain,
    )
    ast = _interventional_ast(factor)
    kb = DataKnowledgeBase(
        datasets=(
            DatasetEntry(
                dataset_ref="trial",
                variables=("X", "C", "Y"),
                domain=domain,
                available_interventions=(("X",),),
            ),
        )
    )
    graph = CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=["X", "C", "Y"],
        edges=[CausalEdge(src="X", dst="Y"), CausalEdge(src="C", dst="Y")],
    )
    rewritten, _ = rewrite_estimand(ast, graph)
    (rewritten_factor,) = rewritten.collect_distribution_refs()
    assert not rewritten_factor.intervention_set
    assert rewritten_factor.dataset_ref == factor.dataset_ref

    with pytest.raises(ValueError, match="interventional_distribution_execution_unavailable"):
        compile_estimand(ast, run_id="with-graph", causal_graph=graph, knowledge_base=kb)
    with pytest.raises(ValueError, match="interventional_distribution_execution_unavailable"):
        compile_to_method_dag_nodes(
            ast, recommend_estimator(ast, knowledge_base=kb), run_id="template", knowledge_base=kb
        )


def test_observational_rewrite_keeps_its_existing_compiler_path() -> None:
    ast = make_backdoor_estimand(
        treatment="X", outcome="Y", adjustment_set=("C",), dataset_ref="observed"
    )
    graph = CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=["X", "C", "Y"],
        edges=[CausalEdge(src="X", dst="Y")],
    )
    _, compiled = compile_estimand(
        ast, causal_graph=graph, run_id="observed", knowledge_base=make_full_kb(ast)
    )
    assert [step.rule_name for step in compiled.proof_steps] == ["RULE1"]
    assert compiled.proof_steps[0].variables_affected == ("C",)


def test_transport_template_requires_an_observational_source_when_kb_is_supplied() -> None:
    ast = make_transport_reweight_estimand(
        treatment="X",
        outcome="Y",
        reweighting_vars=("C",),
        source_dataset_ref="src",
        target_dataset_ref="tgt",
    )
    kb = DataKnowledgeBase(
        datasets=(
            DatasetEntry(
                dataset_ref="src",
                variables=("X", "C", "Y"),
                domain=DistributionDomain.SOURCE,
                available_interventions=(("X",),),
            ),
            DatasetEntry(dataset_ref="tgt", variables=("C",), domain=DistributionDomain.TARGET),
        )
    )
    with pytest.raises(ValueError, match="interventional_distribution_execution_unavailable"):
        compile_estimand(ast, run_id="transport", knowledge_base=kb)


def test_transport_marker_alone_does_not_change_an_interventional_factor() -> None:
    ast = _interventional_ast(
        DistributionRef(
            variables=("Y",),
            conditioning=("X", "C"),
            intervention_set=("X",),
            dataset_ref="trial",
            domain=DistributionDomain.SOURCE,
        )
    ).model_copy(update={"identification_method": "transport_reweight"})

    with pytest.raises(ValueError, match="interventional_distribution_unavailable"):
        compile_estimand(ast, run_id="transport")


def test_recursive_observational_factor_uses_the_appointed_data_reader() -> None:
    ast = make_backdoor_estimand(
        treatment="X", outcome="Y", adjustment_set=(), dataset_ref="observed"
    )
    kb = make_full_kb(ast)
    other = kb.datasets[0].model_copy(update={"dataset_ref": "other"})
    kb = kb.with_added_entry(other)
    _, graph = compile_estimand(ast, run_id="observed", force_recursive=True, knowledge_base=kb)
    (reader,) = [node for node in graph.nodes if node.method_fqn == "causal.data.distribution_read"]
    assert reader.dataset_ref == "observed"


@pytest.mark.parametrize("reverse", [False, True], ids=["forward", "reverse"])
def test_compiler_refuses_scalar_execution_of_joint_worlds(reverse: bool) -> None:
    ast = make_counterfactual_estimand(variable="Y", intervention={"X": 0.5})
    worlds = (
        CounterfactualNode(variable="Y", intervention={"X": 0.5}, world_index=1),
        CounterfactualNode(variable="Y", intervention={"X": 2.0}, world_index=2),
    )
    ast = ast.model_copy(
        update={"root": CrossWorldNode(worlds=worlds[::-1] if reverse else worlds)}
    )
    graph = CausalGraphModel(graph_type=GraphType.DAG, nodes=["X", "Y"], edges=[])

    with pytest.raises(ValueError, match="counterfactual_executor_requires_single_world"):
        compile_estimand(ast, run_id="joint", causal_graph=graph)
    with pytest.raises(ValueError, match="counterfactual_executor_requires_single_world"):
        compile_to_method_dag_nodes(ast, recommend_estimator(ast), run_id="joint-template")


@pytest.mark.parametrize(
    "wrap",
    [
        pytest.param(
            lambda child: StochasticInterventionNode(
                treatment_var="X",
                policy=StochasticPolicy(policy_type="soft", policy_expr="incremental_odds(2)"),
                inner_do_node=child,
                integration_var="X",
            ),
            id="stochastic",
        ),
        pytest.param(
            lambda child: ConditionalInterventionNode(
                treatment="X", outcome="Y", condition_vars=("C",), inner_do_node=child
            ),
            id="conditional",
        ),
        pytest.param(
            lambda child: ProxyAdjustmentNode(inner_do_node=child, proxy_map=(("C", "P"),)),
            id="proxy",
        ),
        pytest.param(
            lambda child: EdgeInterventionNode(
                assignments=(EdgeInterventionAssignment(source="X", target="Y", value_expr="1"),),
                inner_node=child,
            ),
            id="edge",
        ),
        pytest.param(
            lambda child: ModifiedTreatmentPolicyNode(
                treatment_var="X",
                policy_expr="X + 1",
                natural_treatment_var="X",
                inner_node=child,
            ),
            id="modified-policy",
        ),
        pytest.param(
            lambda child: OperatorApplyNode(operator=child, probe_ref="probe"),
            id="operator",
        ),
    ],
)
def test_compiler_refuses_joint_worlds_inside_typed_children(
    wrap: Callable[[EstimandNode], EstimandNode],
) -> None:
    ast = make_backdoor_estimand(treatment="X", outcome="Y", adjustment_set=())
    control = ast.model_copy(update={"root": wrap(ast.root)})
    _, graph = compile_estimand(control, run_id="observational-child")
    assert graph.nodes

    joint = CrossWorldNode(
        worlds=(
            CounterfactualNode(variable="Y", intervention={"X": 0.5}, world_index=1),
            CounterfactualNode(variable="Y", intervention={"X": 2.0}, world_index=2),
        )
    )
    wrapped = wrap(ProductNode(factors=(ast.root, joint)))
    requested = ast.model_copy(update={"root": wrapped})
    with pytest.raises(ValueError, match="counterfactual_executor_requires_single_world"):
        compile_estimand(requested, run_id="joint-child")
    with pytest.raises(ValueError, match="counterfactual_executor_requires_single_world"):
        compile_to_method_dag_nodes(
            requested, recommend_estimator(requested), run_id="joint-child-template"
        )


def test_path_metadata_cannot_replace_joint_worlds_before_forced_recursion() -> None:
    worlds = (
        CounterfactualNode(variable="Y", intervention={"X": 0.5}, world_index=1),
        CounterfactualNode(variable="Y", intervention={"X": 2.0}, world_index=2),
    )
    ast = make_counterfactual_estimand(variable="Y", intervention={"X": 0.5}).model_copy(
        update={
            "root": CrossWorldNode(worlds=worlds, joint=False),
            "identification_method": "path_specific_compiled",
        }
    )
    alternative = make_backdoor_estimand(treatment="X", outcome="Y", adjustment_set=())
    with pytest.raises(ValueError, match="counterfactual_executor_requires_single_world"):
        compile_estimand(
            ast,
            run_id="world-collection",
            force_recursive=True,
            identification_metadata={
                "compiled_path_specific_estimand_ast": alternative.model_dump()
            },
        )


@pytest.mark.parametrize(
    ("intervention", "error"),
    [
        ({}, "requires_single_assignment"),
        ({"X": 1, "C": 0}, "requires_single_assignment"),
        ({"X": "1"}, "requires_exact_numeric_assignment"),
        ({"X": 2**53 + 1}, "requires_exact_numeric_assignment"),
        ({"X": float("nan")}, "requires_exact_numeric_assignment"),
        ({"C": 1}, "variable_binding_mismatch"),
    ],
)
def test_display_query_cannot_supply_an_unbound_counterfactual_assignment(
    intervention: dict[str, object], error: str
) -> None:
    ast = make_counterfactual_estimand(variable="Y", intervention={"X": 1}).model_copy(
        update={"root": CounterfactualNode(variable="Y", intervention=intervention)}
    )

    with pytest.raises(ValueError, match=f"counterfactual_executor_{error}"):
        compile_estimand(ast, run_id="unsupported-counterfactual")


def test_compiler_requires_factual_condition_binding_for_a_conditioned_world() -> None:
    ast = make_counterfactual_estimand(
        variable="Y", intervention={"X": 0.5}, conditioning=("C",)
    ).model_copy(update={"query_str": "P(Y_{X=0.5} | C=2)"})
    with pytest.raises(
        ValueError, match="counterfactual_executor_requires_bound_factual_condition"
    ):
        compile_estimand(ast, run_id="conditioned-world")


def test_single_world_uses_typed_assignment_through_symbolic_reduction() -> None:
    ast = make_counterfactual_estimand(variable="Y", intervention={"X": 0.125}).model_copy(
        update={"query_str": "P(Y_{X=1} | X=0)"}
    )
    graph = CausalGraphModel(graph_type=GraphType.DAG, nodes=["X", "Y"], edges=[])
    _, compiled = compile_estimand(
        ast, run_id="typed-world", causal_graph=graph, force_recursive=True
    )

    assert [step.rule_name for step in compiled.proof_steps] == ["CTF_R3"]
    (twin,) = [
        node for node in compiled.nodes if node.method_fqn == "causal.structural.twin_network_query"
    ]
    assert twin.params["treatment_variable"] == "X"
    assert twin.params["counterfactual_treatment_value"] == 0.125
    assert "factual_treatment_value" not in twin.params
    assert "factual_condition" not in twin.params
