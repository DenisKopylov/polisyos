"""Phase 4.3 characterization tests for the id_engine god-module budget."""

from __future__ import annotations

import importlib
import sys
import types
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[6]
_CATALOG_ROOT = _REPO_ROOT / "src" / "polisyos" / "foundry" / "methods" / "catalog"
_CAUSAL_ROOT = _CATALOG_ROOT / "causal"
_CATALOG_MODULE = "polisyos.foundry.methods.catalog"
_CAUSAL_MODULE = f"{_CATALOG_MODULE}.causal"


@contextmanager
def _synthetic_catalog_namespace() -> Iterator[None]:
    """Isolate the synthetic catalog package used by these characterization imports."""

    previous_modules = {
        name: sys.modules[name]
        for name in tuple(sys.modules)
        if name == _CATALOG_MODULE or name.startswith(f"{_CATALOG_MODULE}.")
    }
    parent_module = sys.modules.get("polisyos.foundry.methods")
    missing = object()
    previous_catalog_attribute = (
        getattr(parent_module, "catalog", missing) if parent_module is not None else missing
    )

    for name in previous_modules:
        del sys.modules[name]

    try:
        catalog_pkg = types.ModuleType(_CATALOG_MODULE)
        catalog_pkg.__path__ = [str(_CATALOG_ROOT)]  # type: ignore[attr-defined]
        sys.modules[_CATALOG_MODULE] = catalog_pkg

        causal_pkg = types.ModuleType(_CAUSAL_MODULE)
        causal_pkg.__path__ = [str(_CAUSAL_ROOT)]  # type: ignore[attr-defined]
        sys.modules[_CAUSAL_MODULE] = causal_pkg
        yield
    finally:
        for name in tuple(sys.modules):
            if name == _CATALOG_MODULE or name.startswith(f"{_CATALOG_MODULE}."):
                del sys.modules[name]
        sys.modules.update(previous_modules)

        if parent_module is not None:
            if previous_catalog_attribute is missing:
                parent_module.__dict__.pop("catalog", None)
            else:
                parent_module.catalog = previous_catalog_attribute


with _synthetic_catalog_namespace():
    _id_contracts = importlib.import_module("polisyos.foundry.methods.catalog.causal._id_contracts")
    _id_engine = importlib.import_module("polisyos.foundry.methods.catalog.causal.id_engine")
_causal_graph = importlib.import_module("polisyos.ir.analytics.causal_graph")

IdentificationStatus = _id_contracts.IdentificationStatus
id_algorithm = _id_engine.id_algorithm
idc_algorithm = _id_engine.idc_algorithm
z_id_algorithm = _id_engine.z_id_algorithm
CausalEdge = _causal_graph.CausalEdge
CausalGraphModel = _causal_graph.CausalGraphModel
EdgeMark = _causal_graph.EdgeMark
GraphType = _causal_graph.GraphType


def _edge(src: str, dst: str, *, bidirected: bool = False) -> CausalEdge:
    if bidirected:
        return CausalEdge(src=src, dst=dst, mark_src=EdgeMark.ARROW, mark_dst=EdgeMark.ARROW)
    return CausalEdge(src=src, dst=dst, mark_src=EdgeMark.TAIL, mark_dst=EdgeMark.ARROW)


def _dag(edges: list[tuple[str, str]], *, extra_nodes: tuple[str, ...] = ()) -> CausalGraphModel:
    nodes = sorted({node for edge in edges for node in edge} | set(extra_nodes))
    return CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=nodes,
        edges=[_edge(src, dst) for src, dst in edges],
    )


def _admg(nodes: list[str], edges: list[CausalEdge]) -> CausalGraphModel:
    return CausalGraphModel(graph_type=GraphType.ADMG, nodes=nodes, edges=edges)


def _formula(result: object) -> str | None:
    estimand = getattr(result, "estimand_ast", None)
    return estimand.to_latex() if estimand is not None else None


def _proof_rules(result: object) -> list[str]:
    return [step.rule_name for step in getattr(result, "proof_steps", [])]


def _required_distribution_snapshot(
    result: object,
) -> list[tuple[tuple[str, ...], tuple[str, ...]]]:
    return [
        (tuple(distribution.variables), tuple(distribution.conditioning))
        for distribution in getattr(result, "required_distributions", [])
    ]


@pytest.mark.parametrize(
    ("case_name", "graph", "expected_formula", "expected_rules", "expected_distributions"),
    [
        (
            "direct_dag",
            _dag([("X", "Y")]),
            r"P(Y \mid X)",
            ["G_FORMULA"],
            [(("Y",), ("X",))],
        ),
        (
            "backdoor_dag",
            _dag([("Z", "X"), ("Z", "Y"), ("X", "Y")]),
            r"\sum_{Z} P(Z) \cdot P(Y \mid X, Z)",
            ["G_FORMULA"],
            [(("Z",), ()), (("Y",), ("X", "Z"))],
        ),
        (
            "frontdoor_admg",
            _admg(
                ["X", "M", "Y"],
                [_edge("X", "M"), _edge("M", "Y"), _edge("X", "Y", bidirected=True)],
            ),
            r"\sum_{M} P(M \mid X) \cdot \sum_{X} P(Y \mid M, X) \cdot P(X)",
            ["FRONTDOOR"],
            [(("M",), ("X",)), (("Y",), ("M", "X")), (("X",), ())],
        ),
    ],
)
def test_id_algorithm_identified_characterization_snapshots(
    case_name: str,
    graph: CausalGraphModel,
    expected_formula: str,
    expected_rules: list[str],
    expected_distributions: list[tuple[tuple[str, ...], tuple[str, ...]]],
) -> None:
    result = id_algorithm(treatment=frozenset({"X"}), outcome=frozenset({"Y"}), graph=graph)

    assert result.status is IdentificationStatus.IDENTIFIED, case_name
    assert _formula(result) == expected_formula
    assert _proof_rules(result) == expected_rules
    assert result.hedge_certificate is None
    assert _required_distribution_snapshot(result) == expected_distributions


def test_id_algorithm_hedge_certificate_characterization_snapshot() -> None:
    result = id_algorithm(
        treatment=frozenset({"X"}),
        outcome=frozenset({"Y"}),
        graph=_admg(
            ["X", "Y"],
            [_edge("X", "Y"), _edge("X", "Y", bidirected=True)],
        ),
    )

    assert result.status is IdentificationStatus.HEDGE_FOUND
    assert _formula(result) is None
    assert _proof_rules(result) == ["HEDGE"]

    certificate = result.hedge_certificate
    assert certificate is not None
    assert certificate.treatment == frozenset({"X"})
    assert certificate.outcome == frozenset({"Y"})
    assert certificate.hedge_forest == frozenset({"X", "Y"})
    assert certificate.hedge_root == frozenset({"Y"})
    assert certificate.c_component_witness == frozenset({"Y"})
    assert certificate.minimal_required_s_nodes == frozenset({"Y"})
    assert certificate.required_data is not None
    assert certificate.required_data.missing_distributions == ()
    assert certificate.required_data.suggested_experiment is None
    assert "NOT identifiable" in certificate.description


def test_rule3_expansion_preserves_a_verified_outer_query_hedge() -> None:
    graph = _admg(
        ["Z", "X", "Y"],
        [
            _edge("Z", "X"),
            _edge("X", "Y"),
            _edge("X", "Y", bidirected=True),
        ],
    )

    result = id_algorithm(
        treatment=frozenset({"X"}),
        outcome=frozenset({"Y"}),
        graph=graph,
    )

    assert result.status is IdentificationStatus.HEDGE_FOUND
    assert result.hedge_certificate is not None
    assert result.hedge_certificate.treatment == frozenset({"X"})
    assert result.hedge_certificate.outcome == frozenset({"Y"})
    assert result.hedge_certificate.hedge_forest == frozenset({"X", "Y"})
    assert [step.rule_name for step in result.proof_steps][-1] == "HEDGE"
    assert "validated outer-query hedge" in result.trace[-1]


def test_admg_without_bidirected_edges_uses_exact_g_formula() -> None:
    graph = _admg(
        ["Z", "X", "Y"],
        [_edge("Z", "X"), _edge("Z", "Y"), _edge("X", "Y")],
    )

    result = id_algorithm(
        treatment=frozenset({"X"}),
        outcome=frozenset({"Y"}),
        graph=graph,
    )

    assert result.status is IdentificationStatus.IDENTIFIED
    assert _formula(result) == r"\sum_{Z} P(Z) \cdot P(Y \mid X, Z)"
    assert _proof_rules(result) == ["G_FORMULA"]
    assert result.estimand_ast is not None
    positivity = [
        condition
        for condition in result.estimand_ast.side_conditions
        if condition.kind.value == "positivity"
    ]
    assert positivity
    assert all("X" in condition.variables for condition in positivity)


def test_z_id_does_not_promote_an_unblocked_non_descendant_to_direct_transport() -> None:
    graph = _dag([("U", "X"), ("U", "Y"), ("X", "Y"), ("Z", "Y")])

    result = z_id_algorithm(
        treatment=frozenset({"X"}),
        outcome=frozenset({"Y"}),
        z_interventions=frozenset({"Z"}),
        graph=graph,
    )

    assert result.status.value == IdentificationStatus.IDENTIFIED.value
    assert result.estimand_ast is not None
    assert result.estimand_ast.identification_method != "z_transport"
    assert all(step.rule_name != "Z_TRANSPORT" for step in result.proof_steps)


def test_idc_algorithm_ratio_characterization_snapshot() -> None:
    result = idc_algorithm(
        treatment=frozenset({"X"}),
        outcome=frozenset({"Y"}),
        conditions=frozenset({"Z"}),
        graph=_dag([("Z", "X"), ("Z", "Y"), ("X", "Y")]),
    )

    assert result.status is IdentificationStatus.IDENTIFIED
    assert _formula(result) == r"\frac{P(Z) \cdot P(Y \mid X, Z)}{P(Z)}"
    assert _proof_rules(result) == [
        "IDC_DECOMPOSE",
        "IDC_POSITIVITY",
        "G_FORMULA",
        "ANCESTRAL_COLLAPSE",
        "RULE1",
    ]
    assert result.trace == [
        "idc_algorithm: Y=['Y'], X=['X'], Z=['Z']",
        "idc_algorithm: IDENTIFIED via ratio",
    ]


def test_y0_oracle_runs_locked_direct_id_and_preserves_the_returned_expression() -> None:
    pytest.importorskip("y0")
    graph = _dag([("X", "M"), ("M", "Y")])
    result = _id_engine.id_with_oracle_fallback(
        treatment=frozenset({"X"}),
        outcome=frozenset({"Y"}),
        graph=graph,
        oracle="y0",
        force_y0=True,
    )

    assert result.status is IdentificationStatus.IDENTIFIED
    assert result.estimand_ast is not None
    assert result.algorithm_version.startswith("y0_")
    assert result.metadata["backend_id"] == "y0"
    assert result.metadata["backend_operation"] == "identify_outcomes"
    assert result.metadata["backend_call_attempted"] is True
    assert result.metadata["backend_call_established"] is True
    assert result.metadata["backend_result"] == "expression_returned"
    assert result.metadata["backend_expression_latex"]
    assert result.estimand_ast.identification_method == "y0_oracle"
    assert "P(Y" in result.metadata["backend_expression_latex"]
    assert result.metadata["backend_expression_y0"]
    assert "oracle_y0:api_called:identify_outcomes" in result.trace


def test_y0_api_failure_is_oracle_needed_not_a_negative_identification_witness(monkeypatch) -> None:
    pytest.importorskip("y0")
    identify_module = importlib.import_module("y0.algorithm.identify")

    def raise_runtime_error(**_: object) -> None:
        raise RuntimeError("controlled api failure")

    monkeypatch.setattr(identify_module, "identify_outcomes", raise_runtime_error)
    result = _id_engine.id_with_oracle_fallback(
        treatment=frozenset({"X"}),
        outcome=frozenset({"Y"}),
        graph=_dag([("X", "Y")]),
        oracle="y0",
        force_y0=True,
    )

    assert result.status is IdentificationStatus.ORACLE_NEEDED
    assert result.hedge_certificate is None
    assert result.estimand_ast is None
    assert result.metadata["backend_call_attempted"] is True
    assert result.metadata["backend_call_established"] is False
    assert result.metadata["backend_result"] == "not_returned"
    assert result.metadata["limitation_reason"] == "api_error:RuntimeError"


def test_y0_api_none_is_oracle_needed_not_a_negative_identification_witness(monkeypatch) -> None:
    pytest.importorskip("y0")
    identify_module = importlib.import_module("y0.algorithm.identify")
    monkeypatch.setattr(identify_module, "identify_outcomes", lambda **_: None)
    result = _id_engine.id_with_oracle_fallback(
        treatment=frozenset({"X"}),
        outcome=frozenset({"Y"}),
        graph=_dag([("X", "Y")]),
        oracle="y0",
        force_y0=True,
    )

    assert result.status is IdentificationStatus.ORACLE_NEEDED
    assert result.hedge_certificate is None
    assert result.estimand_ast is None
    assert result.metadata["backend_call_attempted"] is True
    assert result.metadata["backend_call_established"] is True
    assert result.metadata["backend_result"] == "none_returned"
    assert result.metadata["limitation_reason"] == "identify_outcomes_returned_none"


def test_consistency_distribution_reaches_the_observed_conditional_consumer() -> None:
    # Reuse the consistent synthetic module loaded at collection time. Reloading
    # it after ordinary ID calls can leave parent-package child attributes bound
    # to a prior namespace and split CtfQuery class identity.
    id_engine = _id_engine
    query = id_engine.counterfactual.CtfQuery(
        outcome="Y",
        intervention=(("X", 1.0),),
        evidence=(("X", 1.0),),
        conditioning=("Z",),
        kind="ett",
    )
    result = id_engine.id_star_algorithm(
        query,
        _admg(["X", "Y", "Z"], [_edge("X", "Y"), _edge("Z", "Y")]),
    )
    compiler = importlib.import_module("polisyos.foundry.methods.catalog.causal.estimand_compiler")
    nuisance_resolver = importlib.import_module(
        "polisyos.foundry.methods.catalog.causal.nuisance_resolver"
    )
    knowledge_base_module = importlib.import_module("polisyos.ir.analytics.knowledge_base")
    estimand_ir = importlib.import_module("polisyos.ir.analytics.estimand")
    assert result.estimand_ast is not None
    distribution = result.estimand_ast.root
    assert type(distribution) is estimand_ir.DistributionRef
    assert result.estimand_ast.object_kind == "distribution"
    assert result.estimand_ast.collect_distribution_refs() == result.required_distributions
    assert result.required_distributions[0].conditioning == ("X", "Z")
    assert result.required_distributions[0].conditioning_values == (("X", 1.0),)
    assert [condition.kind.value for condition in result.estimand_ast.side_conditions] == [
        "consistency",
        "positivity",
    ]

    knowledge_base = knowledge_base_module.DataKnowledgeBase.from_dataset_refs(
        source_ref="source-xyz", source_vars=("Z", "X", "Y")
    )
    recommendation, executor_graph = compiler.compile_estimand(
        result.estimand_ast,
        run_id="observed-consistency",
        n_obs=100,
        covariate_dim=2,
        knowledge_base=knowledge_base,
    )
    method_node = next(
        node
        for node in executor_graph.nodes
        if node.method_fqn == "causal.nuisance.empirical_conditional_law"
    )
    assert recommendation.shape.value == "observed_conditional"
    assert recommendation.primary_method_fqn == ("causal.nuisance.empirical_conditional_law@1.0.0")
    assert method_node.params["conditioning_values"] == [["X", 1.0]]
    assert method_node.params["conditioning_column_order"] == ["Z", "X"]
    assert method_node.dataset_ref == "source-xyz"

    causal_api = importlib.import_module("polisyos.foundry.methods.causal")
    registry_module = importlib.import_module("polisyos.foundry.methods.registry")
    dispatch_module = importlib.import_module("polisyos.foundry.methods.backends.dispatch")

    def run_consumer(input_state, *, params=None):
        causal_api.ensure_causal_methods_registered()
        registered = registry_module.MethodRegistry.get_instance().get(
            "causal.nuisance.empirical_conditional_law@1.0.0"
        )
        assert registered is nuisance_resolver.EmpiricalConditionalLawEstimator
        execution = dispatch_module.MethodDispatcher.get_instance().dispatch(
            method_class=registered,
            signature=registered.signature,
            state=input_state,
            params=method_node.params if params is None else params,
            seed=42,
        )
        return execution.output

    state = {
        "X": [[0.0, 0.0], [0.0, 1.0], [0.0, 1.0], [1.0, 1.0], [1.0, 1.0]],
        "X_column_names": ["Z", "X"],
        "outcome": [10.0, 0.0, 2.0, 1.0, 1.0],
    }
    output = run_consumer(state)
    with pytest.raises(ValueError, match="cannot evaluate interventional distributions"):
        run_consumer(state, params={**method_node.params, "intervention_set": ["X"]})

    large_integer = 2**53 + 1
    lossy_x_state = {
        **state,
        "X": [*state["X"], [0.0, large_integer]],
        "outcome": [*state["outcome"], 0.0],
    }
    float_boundary_params = {
        **method_node.params,
        "conditioning_values": [["X", float(2**53)]],
    }
    with pytest.raises(ValueError, match="lossless"):
        run_consumer(lossy_x_state, params=float_boundary_params)

    lossy_outcome_state = {
        **state,
        "outcome": [10.0, 0.0, 2.0, 1.0, large_integer],
    }
    with pytest.raises(ValueError, match="lossless"):
        run_consumer(lossy_outcome_state)

    lossy_assignment_params = {
        **method_node.params,
        "conditioning_values": [["X", large_integer]],
    }
    with pytest.raises(ValueError, match="lossless"):
        run_consumer(state, params=lossy_assignment_params)

    with pytest.raises(ValueError, match="lossless"):
        estimand_ir.DistributionRef(
            domain=estimand_ir.DistributionDomain.SOURCE,
            variables=("Y",),
            conditioning=("X",),
            conditioning_values=(("X", large_integer),),
        )

    atoms = output["conditional_law_atoms"]
    weights = atoms[:, 1]
    assert atoms.shape == (5, 3)
    assert weights.tolist() == pytest.approx([0.0, 0.5, 0.5, 0.5, 0.5])
    law_columns = output["conditional_law_columns"]
    assert law_columns == ("outcome:Y", "mass", "Z")
    law_at_z_zero = sorted(
        (atoms[i, 0], weights[i])
        for i in range(len(atoms))
        if atoms[i, 2] == 0.0 and weights[i] > 0.0
    )
    law_at_z_one = sorted(
        (atoms[i, 0], weights[i])
        for i in range(len(atoms))
        if atoms[i, 2] == 1.0 and weights[i] > 0.0
    )
    assert law_at_z_zero == [(0.0, 0.5), (2.0, 0.5)]
    assert law_at_z_one == [(1.0, 0.5), (1.0, 0.5)]

    same_mean_different_law = {
        **state,
        "outcome": [10.0, 1.0, 1.0, 1.0, 1.0],
    }
    second_atoms = run_consumer(same_mean_different_law)["conditional_law_atoms"]
    law_with_same_mean = sorted(
        (second_atoms[i, 0], second_atoms[i, 1])
        for i in range(len(second_atoms))
        if second_atoms[i, 2] == 0.0 and second_atoms[i, 1] > 0.0
    )
    assert law_with_same_mean == [(1.0, 0.5), (1.0, 0.5)]
    assert law_with_same_mean != law_at_z_zero

    with pytest.raises(ValueError, match="no support"):
        run_consumer(
            {
                "X": [[0.0, 0.0], [1.0, 0.0]],
                "X_column_names": ["Z", "X"],
                "outcome": [0.0, 1.0],
            }
        )
    with pytest.raises(ValueError, match="joint support"):
        run_consumer(
            {
                "X": [[0.0, 1.0], [1.0, 0.0]],
                "X_column_names": ["Z", "X"],
                "outcome": [0.0, 1.0],
            }
        )
    with pytest.raises(ValueError, match="bound dataset order"):
        run_consumer({**state, "X_column_names": ["X", "Z"]})


def test_id_star_consistency_rejects_lossy_assignment_comparison() -> None:
    id_engine = _id_engine
    query = id_engine.counterfactual.CtfQuery(
        outcome="Y",
        intervention=(("X", 2**53 + 1),),
        evidence=(("X", float(2**53)),),
        conditioning=("Z",),
        kind="ett",
    )
    graph = _admg(["X", "Y", "Z"], [_edge("X", "Y"), _edge("Z", "Y")])

    with pytest.raises(ValueError, match="lossless"):
        id_engine.id_star_algorithm(query, graph)


def test_point_conditioning_keeps_legacy_v1_bytes_and_versions_new_semantics() -> None:
    from polisyos.ir.analytics.estimand import (
        DistributionDomain,
        DistributionRef,
        EstimandAST,
        ProductNode,
        RatioNode,
    )

    def ast_for(value: float | None) -> EstimandAST:
        kwargs = {} if value is None else {"conditioning_values": (("X", value),)}
        root = DistributionRef(
            domain=DistributionDomain.SOURCE,
            variables=("Y",),
            conditioning=("X",),
            **kwargs,
        )
        return EstimandAST(
            schema_version="1.0" if value is None else "1.1",
            query_str="P(Y | X)",
            root=root,
            treatment="X",
            outcome="Y",
            all_variables=("X", "Y"),
            object_kind="distribution",
        )

    legacy = ast_for(None)
    assert "conditioning_values" not in legacy.canonical_payload()["root"]
    assert legacy.canonical_bytes() == (
        b'{"all_variables":["X","Y"],"identification_method":"","object_kind":"distribution",'
        b'"outcome":"Y","root":{"conditioning":["X"],"dataset_ref":null,"domain":"source",'
        b'"event":null,"intervention_set":[],"node_type":"dist","side_conditions":[],'
        b'"variables":["Y"]},"schema_version":"1.0","side_conditions":[],"treatment":"X"}'
    )

    at_zero = ast_for(0.0).canonical_payload()
    at_one = ast_for(1.0).canonical_payload()
    assert at_zero["semantic_extensions"] == ["distribution_ref_point_conditioning_v1"]
    assert at_one["semantic_extensions"] == ["distribution_ref_point_conditioning_v1"]
    assert at_zero["root"]["conditioning_values"] == (("X", 0.0),)
    assert at_one["root"]["conditioning_values"] == (("X", 1.0),)
    assert ast_for(0.0).canonical_bytes() != ast_for(1.0).canonical_bytes()

    def compound_ast(
        root: ProductNode | RatioNode,
        *,
        schema_version: str = "1.0",
    ) -> EstimandAST:
        return EstimandAST(
            schema_version=schema_version,
            query_str="compound distribution expression",
            root=root,
            treatment="X",
            outcome="Y",
            all_variables=("X", "Y"),
            object_kind="scalar",
        )

    marginal_x = DistributionRef(domain=DistributionDomain.SOURCE, variables=("X",))
    conditional_y = DistributionRef(
        domain=DistributionDomain.SOURCE, variables=("Y",), conditioning=("X",)
    )
    product = compound_ast(ProductNode(factors=(marginal_x, conditional_y)))
    ratio = compound_ast(RatioNode(numerator=conditional_y, denominator=marginal_x))
    assert product.canonical_bytes() == (
        b'{"all_variables":["X","Y"],"identification_method":"","object_kind":"scalar",'
        b'"outcome":"Y","root":{"factors":[{"conditioning":["X"],"dataset_ref":null,'
        b'"domain":"source","event":null,"intervention_set":[],"node_type":"dist",'
        b'"side_conditions":[],"variables":["Y"]},{"conditioning":[],"dataset_ref":null,'
        b'"domain":"source","event":null,"intervention_set":[],"node_type":"dist",'
        b'"side_conditions":[],"variables":["X"]}],"node_type":"product"},"schema_version":"1.0",'
        b'"side_conditions":[],"treatment":"X"}'
    )
    assert ratio.canonical_bytes() == (
        b'{"all_variables":["X","Y"],"identification_method":"","object_kind":"scalar",'
        b'"outcome":"Y","root":{"denominator":{"conditioning":[],"dataset_ref":null,'
        b'"domain":"source","event":null,"intervention_set":[],"node_type":"dist",'
        b'"side_conditions":[],"variables":["X"]},"node_type":"ratio","numerator":'
        b'{"conditioning":["X"],"dataset_ref":null,"domain":"source","event":null,'
        b'"intervention_set":[],"node_type":"dist","side_conditions":[],"variables":["Y"]}},'
        b'"schema_version":"1.0","side_conditions":[],"treatment":"X"}'
    )
    assert all(
        "conditioning_values" not in ref for ref in product.canonical_payload()["root"]["factors"]
    )

    assigned_zero = compound_ast(
        RatioNode(
            numerator=conditional_y.model_copy(update={"conditioning_values": (("X", 0.0),)}),
            denominator=marginal_x,
        ),
        schema_version="1.1",
    )
    assigned_one = compound_ast(
        RatioNode(
            numerator=conditional_y.model_copy(update={"conditioning_values": (("X", 1.0),)}),
            denominator=marginal_x,
        ),
        schema_version="1.1",
    )
    assert assigned_zero.canonical_payload()["semantic_extensions"] == [
        "distribution_ref_point_conditioning_v1"
    ]
    assert assigned_zero.canonical_bytes() != assigned_one.canonical_bytes()


def test_point_conditioning_persistence_uses_versioned_wire_and_reads_legacy_v1(
    tmp_path: Path,
) -> None:
    from typing import Any, Literal

    from pydantic import BaseModel, ConfigDict, ValidationError

    from polisyos.core.artifacts import ensure_ir_artifact_store
    from polisyos.core.artifacts.store import FileSystemCAS
    from polisyos.ir.analytics.estimand import (
        DistributionDomain,
        DistributionRef,
        EstimandAST,
        load_estimand_ast,
        persist_estimand_ast,
    )
    from polisyos.ir.artifacts import get_json_artifact

    class LegacyDistributionRef(BaseModel):
        model_config = ConfigDict(extra="forbid", frozen=True)

        node_type: Literal["dist"] = "dist"
        domain: DistributionDomain
        variables: tuple[str, ...]
        conditioning: tuple[str, ...] = ()
        intervention_set: tuple[str, ...] = ()
        dataset_ref: str | None = None
        side_conditions: tuple[Any, ...] = ()
        event: Any | None = None

    class LegacyEstimandAST(BaseModel):
        model_config = ConfigDict(extra="forbid", frozen=True)

        schema_version: Literal["1.0"]
        query_str: str
        root: LegacyDistributionRef
        treatment: str
        outcome: str
        all_variables: tuple[str, ...]
        object_kind: Literal["scalar", "function", "distribution", "operator"] = "scalar"
        side_conditions: tuple[Any, ...] = ()
        identification_method: str = ""

    store = ensure_ir_artifact_store(FileSystemCAS(tmp_path))
    legacy_ast = EstimandAST(
        query_str="P(Y | X)",
        root=DistributionRef(
            domain=DistributionDomain.SOURCE,
            variables=("Y",),
            conditioning=("X",),
        ),
        treatment="X",
        outcome="Y",
        all_variables=("X", "Y"),
        object_kind="distribution",
    )
    legacy_ref = persist_estimand_ast(store, legacy_ast)
    legacy_wire = get_json_artifact(store, legacy_ref)
    assert legacy_wire["schema_version"] == "1.0"
    assert "conditioning_values" not in legacy_wire["root"]
    assert load_estimand_ast(store, legacy_ref).schema_version == "1.0"
    assert LegacyEstimandAST.model_validate(legacy_wire).schema_version == "1.0"

    point_ast = legacy_ast.model_copy(
        update={
            "schema_version": "1.1",
            "root": legacy_ast.root.model_copy(update={"conditioning_values": (("X", 1.0),)}),
        }
    )
    point_ref = persist_estimand_ast(store, point_ast)
    point_wire = get_json_artifact(store, point_ref)
    assert point_wire["schema_version"] == "1.1"
    assert point_wire["root"]["conditioning_values"] == [["X", 1.0]]
    assert load_estimand_ast(store, point_ref).root.conditioning_values == (("X", 1.0),)
    with pytest.raises(ValidationError):
        LegacyEstimandAST.model_validate(point_wire)


def test_multi_intervention_consistency_is_not_scalarized_for_id_consumers() -> None:
    with _synthetic_catalog_namespace():
        id_engine = importlib.import_module("polisyos.foundry.methods.catalog.causal.id_engine")
        graph = _admg(
            ["A", "B", "Y"],
            [_edge("A", "Y"), _edge("B", "Y")],
        )
        query = id_engine.CtfQuery(
            outcome="Y",
            intervention=(("A", 0.0), ("B", 1.0)),
            evidence=(("A", 0.0), ("B", 1.0)),
            kind="single_world",
        )

        for identify in (id_engine.id_star_algorithm, id_engine.idc_star_algorithm):
            result = identify(query, graph)

            assert result.status.value == IdentificationStatus.ORACLE_NEEDED.value
            assert result.estimand_ast is None
            assert result.hedge_certificate is None
            assert result.metadata["limitation"] == (
                "multi_intervention_consumer_binding_unavailable"
            )
            assert result.proof_steps[0].rule_name == "CTF_MULTI_INTERVENTION_ORACLE_REQUIRED"
