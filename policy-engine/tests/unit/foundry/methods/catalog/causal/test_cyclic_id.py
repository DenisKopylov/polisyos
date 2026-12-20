"""Tests for the Phase-5 cyclic identification path."""

from __future__ import annotations

import numpy as np

from polisyos.foundry.methods.catalog.causal.admg_ops import (
    condense_graph,
    has_directed_cycle,
    tarjan_scc,
    topological_order,
)
from polisyos.foundry.methods.catalog.causal.causal_engine import CausalEngine
from polisyos.foundry.methods.catalog.causal.cyclic_id import (
    _hashable_dynamic_value,
    _source_graph_hash,
    build_sigma_connection_graph,
    cyclic_id_algorithm,
    sigma_separation,
    well_posedness_check,
)
from polisyos.foundry.methods.catalog.causal.estimand_compiler import (
    CyclicExecutionBlock,
    EstimandShape,
    EstimationStrategy,
    classify_estimand,
    compile_estimand,
    recommend_estimator,
)
from polisyos.ir.analytics.causal_graph import CausalEdge, CausalGraphModel, EdgeMark, GraphType
from polisyos.ir.analytics.estimand import make_backdoor_estimand
from polisyos.ir.analytics.negative_certificate import NegativeCertificate


def _cyclic_graph(
    directed: list[tuple[str, str]],
    *,
    metadata: dict | None = None,
) -> CausalGraphModel:
    nodes = sorted({n for edge in directed for n in edge})
    return CausalGraphModel(
        graph_type=GraphType.ADMG,
        nodes=nodes,
        edges=[
            CausalEdge(src=src, dst=dst, mark_src=EdgeMark.TAIL, mark_dst=EdgeMark.ARROW)
            for src, dst in directed
        ],
        metadata=metadata or {},
    )


def test_tarjan_scc_and_condense_graph_produce_dag() -> None:
    graph = _cyclic_graph([("A", "B"), ("B", "A"), ("B", "C")])
    sccs = tarjan_scc(graph)
    assert any(comp == frozenset({"A", "B"}) for comp in sccs)
    condensed = condense_graph(graph, sccs)
    assert not has_directed_cycle(condensed)
    assert topological_order(condensed)


def test_sigma_separation_matches_m_separation_outside_cycle() -> None:
    graph = _cyclic_graph(
        [("A", "B"), ("B", "A"), ("C", "M"), ("M", "D")],
    )
    sigma_graph = build_sigma_connection_graph(graph)
    assert sigma_separation(sigma_graph, frozenset({"C"}), frozenset({"D"}), frozenset({"M"}))


def test_sigma_separation_inside_scc_is_false() -> None:
    graph = _cyclic_graph([("A", "B"), ("B", "A"), ("C", "D")])
    sigma_graph = build_sigma_connection_graph(graph)
    assert not sigma_separation(sigma_graph, frozenset({"A"}), frozenset({"B"}), frozenset())


def test_well_posedness_exact_linear() -> None:
    graph = _cyclic_graph([("A", "B"), ("B", "A")])
    result = well_posedness_check(
        graph,
        {
            "linear_system_variables": ["A", "B"],
            "linear_system_matrix": np.array([[0.0, 0.2], [0.2, 0.0]]),
        },
    )
    assert result.well_posed is True
    assert result.method == "exact_linear"
    assert result.confidence == "exact"


def test_well_posedness_detects_multiple_fixed_points() -> None:
    graph = _cyclic_graph([("A", "B"), ("B", "A")])

    def update_fn(x: float | np.ndarray) -> float:
        value = float(np.asarray(x).reshape(-1)[0])
        return float(np.tanh(2.0 * value))

    result = well_posedness_check(graph, {"update_fn": update_fn})
    assert result.well_posed is False
    assert result.method in {"numerical_sampling", "lipschitz_heuristic"}
    assert result.confidence == "approximate"


def test_cyclic_algorithm_blocks_without_resolvable_graph_artifact() -> None:
    graph = _cyclic_graph(
        [("X", "A"), ("A", "B"), ("B", "A"), ("Y", "B")],
        metadata={
            "well_posedness_spec": {
                "linear_system_variables": ["A", "B"],
                "linear_system_matrix": np.array([[0.0, 0.1], [0.1, 0.0]]),
            }
        },
    )
    result = cyclic_id_algorithm(frozenset({"X"}), frozenset({"Y"}), graph)
    assert result.status.name == "ORACLE_NEEDED"
    assert result.algorithm_version == "cyclic_id_scoped_v1"
    assert result.estimand_ast is None
    dynamic_semantics = result.metadata.get("dynamic_semantics")
    assert isinstance(dynamic_semantics, dict)
    assert dynamic_semantics["semantics_family"] == "ioSCM"
    assert dynamic_semantics["reduction_status"] == "blocked"
    assert dynamic_semantics["markov_criterion_certificate"]["graphical_oracle"] == "sigma"
    source_graph_ref = dynamic_semantics["markov_criterion_certificate"]["source_graph_ref"]
    assert source_graph_ref is None
    graph_digest = dynamic_semantics["well_posedness_witness"]["evidence"]["graph_content_digest"]
    assert isinstance(graph_digest, str) and len(graph_digest) == 64

    changed_matrix_graph = _cyclic_graph(
        [("X", "A"), ("A", "B"), ("B", "A"), ("Y", "B")],
        metadata={
            "well_posedness_spec": {
                "linear_system_variables": ["A", "B"],
                "linear_system_matrix": np.array([[0.2, 0.1], [0.1, 0.2]]),
            }
        },
    )
    changed_result = cyclic_id_algorithm(frozenset({"X"}), frozenset({"Y"}), changed_matrix_graph)
    changed_dynamic = changed_result.metadata["dynamic_semantics"]
    assert (
        changed_dynamic["well_posedness_witness"]["evidence"]["graph_content_digest"]
        == graph_digest
    )
    assert (
        changed_dynamic["well_posedness_witness"]["evidence"]["solver_spec_digest"]
        != dynamic_semantics["well_posedness_witness"]["evidence"]["solver_spec_digest"]
    )


def test_engine_keeps_unbound_cycle_out_of_static_id() -> None:
    graph = _cyclic_graph(
        [("X", "A"), ("A", "B"), ("B", "A"), ("Y", "B")],
        metadata={
            "well_posedness_spec": {
                "linear_system_variables": ["A", "B"],
                "linear_system_matrix": np.array([[0.0, 0.1], [0.1, 0.0]]),
            }
        },
    )
    engine = CausalEngine(registry=None, knowledge_base=None)
    result = engine.identify("X", "Y", graph)
    assert not isinstance(result, NegativeCertificate)
    assert result.status.name == "ORACLE_NEEDED"
    assert result.algorithm_version == "static_profile_gate_v1"
    assert result.estimand_ast is None
    assert result.metadata["limitation_code"] == "causal_graph_profile_invalid"


def test_cyclic_algorithm_returns_oracle_needed_when_validated_reduction_is_unavailable() -> None:
    graph = _cyclic_graph(
        [("A", "B"), ("B", "A")],
        metadata={
            "well_posedness_spec": {
                "update_fn": lambda x: 0.2 * float(np.asarray(x).reshape(-1)[0]),
                "lipschitz_constant": 0.2,
            }
        },
    )

    result = cyclic_id_algorithm(frozenset({"A"}), frozenset({"B"}), graph)

    assert result.status.name == "ORACLE_NEEDED"
    assert result.estimand_ast is None
    assert result.algorithm_version == "cyclic_id_scoped_v1"
    assert result.metadata["dynamic_semantics"]["reduction_status"] == "blocked"
    assert result.metadata["frontier_sketch"]["stage_id"] == "4.4"
    assert (
        result.metadata["frontier_sketch"]["typed_integration_target"]
        == "ProofBundle.dynamic_semantics"
    )


def test_compiler_classifies_cyclic_marker() -> None:
    ast = make_backdoor_estimand(
        treatment="A",
        outcome="B",
        adjustment_set=("C",),
        dataset_ref="ds1",
    ).model_copy(update={"identification_method": "cyclic_id|scc=A,B"})
    assert classify_estimand(ast) is EstimandShape.CYCLIC
    rec = recommend_estimator(ast, n_obs=250)
    assert rec.strategy is EstimationStrategy.FIXED_POINT_SOLVER
    _, eg = compile_estimand(ast, run_id="cyclic-test", n_obs=250)
    assert any(isinstance(node, CyclicExecutionBlock) for node in eg.nodes)


def test_cyclic_algorithm_keeps_numerical_nonuniqueness_at_the_oracle_frontier() -> None:
    from polisyos.foundry.methods.catalog.causal.cyclic_id import cyclic_id_algorithm

    graph = _cyclic_graph([("A", "B"), ("B", "A")])
    result = cyclic_id_algorithm(
        frozenset({"A"}),
        frozenset({"B"}),
        graph,
        scm_spec={"update_fn": lambda x: float(np.tanh(2.0 * float(np.asarray(x).reshape(-1)[0])))},
    )
    assert not isinstance(result, NegativeCertificate)
    assert result.status.name == "ORACLE_NEEDED"
    assert result.hedge_certificate is None
    assert result.estimand_ast is None
    assert "dynamic_semantics" in result.metadata
    dynamic_semantics = result.metadata["dynamic_semantics"]
    assert dynamic_semantics["reduction_status"] == "blocked"
    witness = dynamic_semantics["well_posedness_witness"]["evidence"]
    assert witness["solver_spec_digest"] is None
    assert witness["source_model_digest"] is None
    assert "CYCLIC_FIXED_POINT_UNCERTAIN" in [step.rule_name for step in result.proof_steps]


def test_cyclic_solver_identity_binds_graph_and_external_spec() -> None:
    graph = _cyclic_graph([("A", "B"), ("B", "A")])
    first = {"linear_system_matrix": np.array([[0.0, 0.1], [0.2, 0.0]])}
    second = {"linear_system_matrix": np.array([[0.0, 0.2], [0.1, 0.0]])}

    from polisyos.foundry.methods.catalog.causal.cyclic_id import (
        _linear_matrix_profile,
        _solver_spec_content,
        _solver_spec_hash,
    )

    first["linear_system_variables"] = ["A", "B"]
    second["linear_system_variables"] = ["A", "B"]
    first_profile = _linear_matrix_profile(graph, first)
    second_profile = _linear_matrix_profile(graph, second)
    first_content = _solver_spec_content(first, first_profile)
    second_content = _solver_spec_content(second, second_profile)
    assert _solver_spec_hash(first_content) != _solver_spec_hash(second_content)
    assert first_profile is not None
    first_result = cyclic_id_algorithm(frozenset({"A"}), frozenset({"B"}), graph, scm_spec=first)
    second_result = cyclic_id_algorithm(frozenset({"A"}), frozenset({"B"}), graph, scm_spec=second)
    first_evidence = first_result.metadata["dynamic_semantics"]
    second_evidence = second_result.metadata["dynamic_semantics"]
    assert first_evidence["markov_criterion_certificate"]["source_graph_ref"] is None
    assert second_evidence["markov_criterion_certificate"]["source_graph_ref"] is None
    assert (
        first_evidence["well_posedness_witness"]["evidence"]["graph_content_digest"]
        == second_evidence["well_posedness_witness"]["evidence"]["graph_content_digest"]
    )
    assert (
        first_evidence["well_posedness_witness"]["evidence"]["solver_spec_digest"]
        != second_evidence["well_posedness_witness"]["evidence"]["solver_spec_digest"]
    )
    first["linear_system_matrix"][0, 0] = 0.01
    assert _solver_spec_content(first, first_profile) is None


def test_dynamic_value_identity_distinguishes_arrays_and_nested_containers() -> None:
    array_value = np.array([1.0, 2.0])
    encoded_array = _hashable_dynamic_value(array_value)
    assert _hashable_dynamic_value(encoded_array) != encoded_array
    assert _hashable_dynamic_value([{"x": (1, 2)}]) != _hashable_dynamic_value({"x": [1, 2]})


def test_source_graph_hash_distinguishes_typed_array_from_its_encoded_mapping() -> None:
    array = np.array([0.2, 0.3])
    encoded = _hashable_dynamic_value(array)
    array_graph = _cyclic_graph(
        [("A", "B"), ("B", "A")],
        metadata={"payload": array},
    )
    mapping_graph = _cyclic_graph(
        [("A", "B"), ("B", "A")],
        metadata={"payload": encoded},
    )

    assert _source_graph_hash(array_graph) != _source_graph_hash(mapping_graph)


def test_unbound_callable_metadata_blocks_exact_cyclic_reduction() -> None:
    graph = _cyclic_graph(
        [("X", "A"), ("A", "B"), ("B", "A"), ("Y", "B")],
        metadata={
            "well_posedness_spec": {
                "linear_system_variables": ["A", "B"],
                "linear_system_matrix": np.array([[0.0, 0.1], [0.1, 0.0]]),
                "update_fn": lambda value: value,
            }
        },
    )

    result = cyclic_id_algorithm(frozenset({"X"}), frozenset({"Y"}), graph)
    dynamic = result.metadata["dynamic_semantics"]

    assert result.status.name == "ORACLE_NEEDED"
    assert result.estimand_ast is None
    assert dynamic["reduction_status"] == "blocked"
    witness = dynamic["well_posedness_witness"]["evidence"]
    assert witness["solver_spec_digest"] is None
    assert witness["source_model_digest"] is None


def test_matrix_properties_without_declared_spec_fields_cannot_bind_solver_input() -> None:
    from dataclasses import dataclass

    @dataclass
    class PropertySpec:
        label: str

        @property
        def linear_system_variables(self) -> list[str]:
            return ["A", "B"]

        @property
        def linear_system_matrix(self) -> np.ndarray:
            return np.array([[0.0, 0.1], [0.1, 0.0]])

    graph = _cyclic_graph([("A", "B"), ("B", "A")])
    result = cyclic_id_algorithm(
        frozenset({"A"}), frozenset({"B"}), graph, scm_spec=PropertySpec("opaque")
    )

    assert result.status.name == "ORACLE_NEEDED"
    assert result.estimand_ast is None
    witness = result.metadata["dynamic_semantics"]["well_posedness_witness"]["evidence"]
    assert witness["solver_spec_digest"] is None
    assert result.metadata["dynamic_semantics"]["reduction_status"] == "blocked"


def test_wrong_linear_matrix_dimension_is_unestablished_not_a_hedge() -> None:
    graph = _cyclic_graph([("A", "B"), ("B", "A")])
    spec = {
        "linear_system_variables": ["A", "B"],
        "linear_system_matrix": np.array([[0.1]]),
    }

    check = well_posedness_check(graph, spec)
    result = cyclic_id_algorithm(frozenset({"A"}), frozenset({"B"}), graph, scm_spec=spec)

    assert check.well_posed is False
    assert check.proof_status == "not_established"
    assert result.status.name == "ORACLE_NEEDED"
    assert result.hedge_certificate is None


def test_exact_rational_profile_does_not_refute_near_singular_nonzero_system() -> None:
    graph = _cyclic_graph([("A", "B"), ("B", "A")])
    spec = {
        "linear_system_variables": ["A", "B"],
        "linear_system_matrix": np.array([[0.0, 1.0], [0.999999999, 0.0]]),
    }

    check = well_posedness_check(graph, spec)
    result = cyclic_id_algorithm(frozenset({"A"}), frozenset({"B"}), graph, scm_spec=spec)

    assert check.proof_status == "proved"
    assert check.well_posed is True
    assert result.status.name == "ORACLE_NEEDED"
    assert result.hedge_certificate is None


def test_exact_singular_bound_profile_can_issue_a_hedge() -> None:
    graph = _cyclic_graph(
        [("A", "B"), ("B", "A")],
        metadata={
            "well_posedness_spec": {
                "linear_system_variables": ["A", "B"],
                "linear_system_matrix": np.array([[0.0, 1.0], [1.0, 0.0]]),
            }
        },
    )

    result = cyclic_id_algorithm(frozenset({"A"}), frozenset({"B"}), graph)

    assert result.status.name == "ORACLE_NEEDED"
    assert result.hedge_certificate is None
    assert result.metadata["dynamic_semantics"]["reduction_status"] == "blocked"
    evidence = result.metadata["dynamic_semantics"]["well_posedness_witness"]["evidence"]
    assert evidence["proof_status"] == "refuted"
    assert evidence["source_graph_ref"] is None
    assert evidence["graph_content_digest"] is not None


def test_mixed_and_ragged_solver_inputs_cannot_issue_exact_linear_witnesses() -> None:
    graph = _cyclic_graph([("A", "B"), ("B", "A"), ("B", "Y")])
    # Homogeneous float coercion would round away the unit and turn the
    # nonzero determinant of I - A into a spurious exact singularity.
    for coefficients in (
        [[0, 2**53 + 1], [2**-53, 0]],
        [[0.0, 1.0], [1.0]],
        [[0.0, 1.0], ["unavailable", 0.0]],
    ):
        spec = {"linear_system_variables": ["A", "B"], "linear_system_matrix": coefficients}
        check = well_posedness_check(graph, spec)
        assert check.proof_status == "not_established"
        result = cyclic_id_algorithm(frozenset({"A"}), frozenset({"Y"}), graph, scm_spec=spec)
        assert result.status.name == "ORACLE_NEEDED"
        assert result.hedge_certificate is None
        evidence = result.metadata["dynamic_semantics"]["well_posedness_witness"]["evidence"]
        assert evidence["solver_spec_digest"] is None

    ambiguous = {
        "linear_system_variables": ["A", "B"],
        "linear_system_matrix": [[0, 1], [1, 0]],
        "coefficient_matrix": [[0, 0.1], [0.1, 0]],
    }
    assert well_posedness_check(graph, ambiguous).proof_status == "not_established"


def test_large_integer_solver_coefficients_refuse_lossy_float_profile() -> None:
    exact = 2**53 + 1
    graph = CausalGraphModel(
        graph_type=GraphType.ADMG,
        nodes=["A", "B", "C", "Y"],
        edges=[
            CausalEdge(src="B", dst="A"),
            CausalEdge(src="C", dst="A"),
            CausalEdge(src="A", dst="B"),
            CausalEdge(src="A", dst="C"),
        ],
    )
    spec = {
        "linear_system_variables": ["A", "B", "C"],
        "linear_system_matrix": [
            [0, exact, exact - 1],
            [1, 0, 0],
            [-1, 0, 0],
        ],
    }

    check = well_posedness_check(graph, spec)
    result = cyclic_id_algorithm(frozenset({"C"}), frozenset({"Y"}), graph, scm_spec=spec)

    assert check.proof_status == "not_established"
    assert result.status.name == "ORACLE_NEEDED"
    assert result.hedge_certificate is None
    evidence = result.metadata["dynamic_semantics"]["well_posedness_witness"]["evidence"]
    assert evidence["solver_spec_digest"] is None


def test_intervention_must_preserve_uniqueness_of_residual_cycle_sccs() -> None:
    matrix = np.array(
        [
            [0.0, 1.0, 1.0],
            [1.0, 0.0, 0.0],
            [1.0, 0.0, 0.0],
        ]
    )
    spec = {
        "linear_system_variables": ["A", "B", "C"],
        "linear_system_matrix": matrix,
    }
    graph = CausalGraphModel(
        graph_type=GraphType.ADMG,
        nodes=["A", "B", "C", "Y"],
        edges=[
            CausalEdge(src="B", dst="A"),
            CausalEdge(src="C", dst="A"),
            CausalEdge(src="A", dst="B"),
            CausalEdge(src="A", dst="C"),
        ],
        metadata={"well_posedness_spec": spec},
    )

    base = well_posedness_check(graph, spec)
    result = cyclic_id_algorithm(frozenset({"C"}), frozenset({"Y"}), graph)

    assert base.well_posed is True
    assert base.proof_status == "proved"
    assert result.status.name == "ORACLE_NEEDED"
    dynamic = result.metadata["dynamic_semantics"]
    assert dynamic["reduction_status"] == "blocked"
    assert dynamic["well_posedness_witness"]["evidence"]["intervention_well_posed"] is False
    assert "exactly singular residual cycle" in dynamic["well_posedness_witness"]["warning"]


def test_sigma_projection_preserves_source_metadata_and_hash_alias() -> None:
    graph = _cyclic_graph(
        [("A", "B"), ("B", "A")],
        metadata={"provenance": "imported-model", "source_graph_hash": "upstream"},
    )
    sigma_graph = build_sigma_connection_graph(graph)

    import hashlib
    import json

    legacy_payload = graph.model_dump(mode="python")
    legacy_expected = hashlib.sha256(
        json.dumps(legacy_payload, sort_keys=True, separators=(",", ":"), default=str).encode(
            "utf-8"
        )
    ).hexdigest()
    assert sigma_graph.metadata["provenance"] == "imported-model"
    assert sigma_graph.metadata["source_graph_hash"] == legacy_expected
    assert sigma_graph.metadata["source_graph_content_digest"] == _source_graph_hash(graph)
    assert (
        sigma_graph.metadata["source_graph_content_digest"]
        != sigma_graph.metadata["source_graph_hash"]
    )


def test_sigma_separation_projects_array_edge_metadata_before_static_cache() -> None:
    graph = CausalGraphModel(
        graph_type=GraphType.ADMG,
        nodes=["X", "A", "B", "Y"],
        edges=[
            CausalEdge(src="X", dst="A", metadata={"weights": np.array([0.2, 0.3])}),
            CausalEdge(src="A", dst="B", metadata={"weights": np.array([0.3, 0.2])}),
            CausalEdge(src="B", dst="A", metadata={"weights": np.array([0.3, 0.2])}),
            CausalEdge(src="Y", dst="B", metadata={"weights": np.array([0.2, 0.3])}),
        ],
        metadata={
            "well_posedness_spec": {
                "linear_system_variables": ["A", "B"],
                "linear_system_matrix": np.array([[0.0, 0.1], [0.1, 0.0]]),
            }
        },
    )

    result = cyclic_id_algorithm(frozenset({"X"}), frozenset({"Y"}), graph)

    assert result.status.name == "ORACLE_NEEDED"
    assert (
        result.metadata["dynamic_semantics"]["well_posedness_witness"]["evidence"][
            "graph_content_digest"
        ]
        is not None
    )
