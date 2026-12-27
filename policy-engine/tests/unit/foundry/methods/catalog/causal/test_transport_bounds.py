from __future__ import annotations

import numpy as np
import pytest

from polisyos.foundry.methods.catalog.causal.transport_bounds import (
    TargetPopulationStratumBound,
    TargetPopulationTransportProfile,
    transport_bounds,
)
from polisyos.foundry.methods.catalog.causal.transport_check import CheckTransportability
from polisyos.foundry.methods.catalog.causal.transport_engine import (
    _run_bounds_only,
    solve_transportability,
)
from polisyos.ir.analytics.causal_graph import (
    CausalEdge,
    CausalGraphModel,
    EdgeMark,
    GraphType,
    graph_content_sha256,
)
from polisyos.ir.analytics.context import ContextProfile
from polisyos.ir.analytics.partial_identification import BoundMethod, compute_manski_bounds
from polisyos.ir.analytics.transportability import (
    SelectionDiagram,
    SNode,
    SNodeOrigin,
    SNodeRole,
    TransportabilityResult,
)


def _make_graph() -> CausalGraphModel:
    return CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=["X", "Y"],
        edges=[
            CausalEdge(src="X", dst="Y", mark_src=EdgeMark.TAIL, mark_dst=EdgeMark.ARROW),
        ],
    )


def _make_selection_diagram(
    *, s_count: int = 2, context_distance: float = 0.45
) -> SelectionDiagram:
    graph = _make_graph()
    s_nodes = [
        SNode(
            target_variable="X" if i == 0 else "Y",
            context_dimension=f"dim_{i}",
            source_value=0.0,
            target_value=1.0,
            delta=1.0,
            severity="medium",
            origin=SNodeOrigin.CONTEXT_DELTA,
            role=SNodeRole.PRE_TREATMENT_COVARIATE if i == 0 else SNodeRole.MEDIATOR,
        )
        for i in range(s_count)
    ]
    return SelectionDiagram(
        base_graph=graph,
        s_nodes=s_nodes,
        source_context=ContextProfile(context_id="source"),
        target_context=ContextProfile(context_id="target"),
        context_distance=context_distance,
    )


def _make_population_diagram() -> SelectionDiagram:
    graph = CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=["X", "Y", "age", "region"],
        edges=[
            CausalEdge(src="X", dst="Y", mark_src=EdgeMark.TAIL, mark_dst=EdgeMark.ARROW),
            CausalEdge(src="age", dst="Y", mark_src=EdgeMark.TAIL, mark_dst=EdgeMark.ARROW),
            CausalEdge(src="region", dst="Y", mark_src=EdgeMark.TAIL, mark_dst=EdgeMark.ARROW),
        ],
    )
    return SelectionDiagram(
        base_graph=graph,
        source_context=ContextProfile(context_id="source"),
        target_context=ContextProfile(context_id="target"),
        context_distance=0.45,
    )


def _binary_data(seed: int = 5, n: int = 600, *, effect: float = 0.45) -> dict[str, np.ndarray]:
    rng = np.random.default_rng(seed)
    treatment = rng.integers(0, 2, size=n).astype(float)
    outcome = (rng.random(size=n) < (0.12 + effect * treatment)).astype(float)
    return {"outcome": outcome, "treatment": treatment}


def test_transport_bounds_are_subset_of_target_manski() -> None:
    diagram = _make_selection_diagram()
    source = _binary_data(seed=5, effect=0.35)
    target = _binary_data(seed=9, effect=0.42)

    result = transport_bounds(
        selection_diagram=diagram,
        data_source=source,
        data_target=target,
    )
    treated = target["treatment"] > 0.5
    manski = compute_manski_bounds(
        outcome_conditioned=np.array(
            [
                float(np.mean(target["outcome"][~treated])),
                float(np.mean(target["outcome"][treated])),
            ]
        ),
        treatment_probs=np.array(
            [
                float(np.mean(~treated)),
                float(np.mean(treated)),
            ]
        ),
        outcome_support=(0.0, 1.0),
    )

    assert result.method == BoundMethod.TRANSPORT_BOUNDS
    assert result.lower_bound >= manski.lower_bound - 1e-9
    assert result.upper_bound <= manski.upper_bound + 1e-9
    assert "transport_selection_relaxation" in result.assumptions_used
    assert "target_partial_identification" in result.assumptions_used


def test_transport_bounds_with_partial_s_elimination_tighten_monotonically() -> None:
    diagram = _make_selection_diagram(s_count=3, context_distance=0.6)
    source = _binary_data(seed=13, effect=0.4)
    target = _binary_data(seed=17, effect=0.41)

    unresolved = transport_bounds(selection_diagram=diagram, data_source=source, data_target=target)
    partially_resolved = transport_bounds(
        selection_diagram=diagram,
        data_source=source,
        data_target=target,
        constraints={"resolved_s_nodes": ["X"]},
    )
    fully_resolved = transport_bounds(
        selection_diagram=diagram,
        data_source=source,
        data_target=target,
        constraints={"resolved_s_nodes": ["X", "Y", "Z"]},
    )

    assert partially_resolved.bound_width <= unresolved.bound_width + 1e-9
    assert fully_resolved.bound_width <= partially_resolved.bound_width + 1e-9
    assert "resolved_s_nodes=1/3" in partially_resolved.assumptions_used


def test_transport_bounds_can_report_exact_when_all_components_are_exact() -> None:
    diagram = _make_selection_diagram(s_count=1, context_distance=0.0)
    source = _binary_data(seed=21, effect=0.5)
    target = _binary_data(seed=22, effect=0.5)

    result = transport_bounds(
        selection_diagram=diagram,
        data_source=source,
        data_target=target,
        constraints={"resolved_s_nodes": ["X"]},
    )

    assert result.bounds_type == "sharp_lp"
    assert result.relaxation_gap == 0.0
    assert result.discretization_method is not None


def test_transport_engine_bounds_only_uses_transport_bounds() -> None:
    diagram = _make_selection_diagram(s_count=2, context_distance=0.3)
    result = _run_bounds_only(
        diagram=diagram,
        treatment="X",
        outcome="Y",
        trace=["test"],
    )

    assert result.partial_identification_result is not None
    assert result.partial_identification_result.method == BoundMethod.TRANSPORT_BOUNDS
    assert result.identification_trace[-1] == "family:transport_bounds"


def _target_profile(
    diagram: SelectionDiagram,
    *,
    dimensions: dict[str, tuple[str, ...]],
    strata: tuple[TargetPopulationStratumBound, ...],
) -> TargetPopulationTransportProfile:
    return TargetPopulationTransportProfile(
        query_treatment="X",
        query_outcome="Y",
        intervention_unit="one eligible person",
        source_context_id=diagram.source_context.context_id,
        target_context_id=diagram.target_context.context_id,
        source_graph_sha256=graph_content_sha256(diagram.base_graph),
        source_assignment_mechanism_id="source-randomized-v1",
        effect_scale="binary_probability_difference",
        dimensions=dimensions,
        strata=strata,
    )


def _transported_effect_stratum(
    cell: dict[str, str],
    *,
    weight: tuple[float, float],
    effect: tuple[float, float],
    mechanism: str = "target-randomized-v1",
) -> TargetPopulationStratumBound:
    return TargetPopulationStratumBound(
        joint_cell=cell,
        target_weight_lower=weight[0],
        target_weight_upper=weight[1],
        effect_lower=effect[0],
        effect_upper=effect[1],
        effect_basis="source_transport_rule",
        target_assignment_mechanism_id=mechanism,
        effect_assignment_mechanism_id=mechanism,
        source_effect_assignment_mechanism_id="source-randomized-v1",
        source_effect_evidence_ref="source-effect:fixture-v1",
        transport_rule_ref="transport-rule:fixture-v1",
    )


def _target_effect_stratum(
    cell: dict[str, str],
    *,
    weight: tuple[float, float],
    effect: tuple[float, float],
) -> TargetPopulationStratumBound:
    return TargetPopulationStratumBound(
        joint_cell=cell,
        target_weight_lower=weight[0],
        target_weight_upper=weight[1],
        effect_lower=effect[0],
        effect_upper=effect[1],
        effect_basis="target_effect_evidence",
        target_assignment_mechanism_id="target-randomized-v1",
        effect_assignment_mechanism_id="target-randomized-v1",
        target_effect_evidence_ref="target-effect:independent-v1",
    )


def test_target_population_bounds_keep_supported_effect_and_widen_uncovered_mass() -> None:
    diagram = _make_population_diagram()
    profile = _target_profile(
        diagram,
        dimensions={"region": ("covered", "uncovered")},
        strata=(
            _transported_effect_stratum(
                {"region": "covered"}, weight=(0.6, 0.6), effect=(0.1, 0.1)
            ),
            TargetPopulationStratumBound(
                joint_cell={"region": "uncovered"},
                target_weight_lower=0.4,
                target_weight_upper=0.4,
                effect_lower=-1.0,
                effect_upper=1.0,
                effect_basis="unsupported",
                target_assignment_mechanism_id="target-randomized-v1",
            ),
        ),
    )

    payload = CheckTransportability.pure_step(
        {
            "selection_diagram": diagram,
            "query_treatment": "X",
            "query_outcome": "Y",
        },
        {"transport_solver_mode": "auto", "target_population_profile": profile},
    )
    result = TransportabilityResult.model_validate(payload["transport_result"])
    declared_parameters = {
        parameter.name for parameter in CheckTransportability.signature.parameters
    }

    assert result.partial_identification_result is not None
    assert "target_population_profile" in declared_parameters
    bounds = result.partial_identification_result
    assert result.status.value == "bounded_non_identified"
    assert result.transport_formula is None
    assert bounds.lower_bound == pytest.approx(-0.34)
    assert bounds.upper_bound == pytest.approx(0.46)
    metadata = bounds.solver_metadata["target_population_transport"]
    assert metadata["target_coverage_interval"] == pytest.approx([0.6, 0.6])
    assert metadata["strata"][0]["effect_interval"] == pytest.approx([0.1, 0.1])
    assert result.metadata["gate_predicates"]["effect_and_transfer_evidence"] == "not_established"
    assert "60%–60%" in result.warnings[0]
    assert "remain unverified" in result.warnings[1]
    assert "target_population_profile:query_context_and_graph_bound" in result.identification_trace


def test_target_population_bounds_use_independent_target_effect_for_uncovered_group() -> None:
    diagram = _make_population_diagram()
    profile = _target_profile(
        diagram,
        dimensions={"region": ("covered", "uncovered")},
        strata=(
            _transported_effect_stratum(
                {"region": "covered"}, weight=(0.6, 0.6), effect=(0.1, 0.1)
            ),
            TargetPopulationStratumBound(
                joint_cell={"region": "uncovered"},
                target_weight_lower=0.4,
                target_weight_upper=0.4,
                effect_lower=-0.2,
                effect_upper=-0.2,
                effect_basis="target_effect_evidence",
                target_assignment_mechanism_id="target-randomized-v1",
                effect_assignment_mechanism_id="target-randomized-v1",
                target_effect_evidence_ref="target-effect:independent-v1",
            ),
        ),
    )

    result = transport_bounds(
        selection_diagram=diagram,
        target_population_profile=profile,
    )

    assert result.lower_bound == pytest.approx(-0.02)
    assert result.upper_bound == pytest.approx(-0.02)


def test_missing_joint_cell_stays_unknown_even_when_marginal_domains_are_complete() -> None:
    diagram = _make_population_diagram()
    profile = _target_profile(
        diagram,
        dimensions={"age": ("young", "old"), "region": ("north", "south")},
        strata=(
            _transported_effect_stratum(
                {"age": "young", "region": "north"},
                weight=(0.6, 0.6),
                effect=(0.1, 0.1),
            ),
            TargetPopulationStratumBound(
                joint_cell={"age": "young", "region": "south"},
                target_weight_lower=0.0,
                target_weight_upper=0.0,
                effect_lower=-1.0,
                effect_upper=1.0,
                effect_basis="unsupported",
                target_assignment_mechanism_id="target-randomized-v1",
            ),
            TargetPopulationStratumBound(
                joint_cell={"age": "old", "region": "north"},
                target_weight_lower=0.0,
                target_weight_upper=0.0,
                effect_lower=-1.0,
                effect_upper=1.0,
                effect_basis="unsupported",
                target_assignment_mechanism_id="target-randomized-v1",
            ),
        ),
    )

    result = transport_bounds(selection_diagram=diagram, target_population_profile=profile)

    assert result.lower_bound == pytest.approx(-0.34)
    assert result.upper_bound == pytest.approx(0.46)
    metadata = result.solver_metadata["target_population_transport"]
    assert metadata["joint_cell_count"] == 4
    assert metadata["missing_joint_cell_count"] == 1
    assert metadata["target_coverage_interval"] == pytest.approx([0.6, 0.6])


def test_target_weight_uncertainty_preserves_sign_ambiguity_without_claiming_coverage() -> None:
    diagram = _make_population_diagram()
    profile = _target_profile(
        diagram,
        dimensions={"age": ("young", "old"), "region": ("north", "south")},
        strata=(
            _transported_effect_stratum(
                {"age": "young", "region": "north"},
                weight=(0.5, 0.7),
                effect=(0.1, 0.1),
            ),
            _target_effect_stratum(
                {"age": "young", "region": "south"},
                weight=(0.0, 0.5),
                effect=(-0.2, -0.2),
            ),
            _target_effect_stratum(
                {"age": "old", "region": "north"},
                weight=(0.0, 0.5),
                effect=(-0.2, -0.2),
            ),
            _target_effect_stratum(
                {"age": "old", "region": "south"},
                weight=(0.0, 0.5),
                effect=(-0.2, -0.2),
            ),
        ),
    )

    result = transport_bounds(selection_diagram=diagram, target_population_profile=profile)

    assert result.lower_bound == pytest.approx(-0.05)
    assert result.upper_bound == pytest.approx(0.01)
    assert result.lower_bound < 0.0 < result.upper_bound
    metadata = result.solver_metadata["target_population_transport"]
    assert metadata["transport_rule_coverage_interval"] == pytest.approx([0.5, 0.7])
    assert metadata["independent_target_effect_coverage_interval"] == pytest.approx([0.3, 0.5])


def test_joint_cell_row_permutation_does_not_change_bounds_or_profile_identity() -> None:
    diagram = _make_population_diagram()
    covered = _transported_effect_stratum(
        {"region": "covered"}, weight=(0.6, 0.6), effect=(0.1, 0.1)
    )
    uncovered = TargetPopulationStratumBound(
        joint_cell={"region": "uncovered"},
        target_weight_lower=0.4,
        target_weight_upper=0.4,
        effect_lower=-1.0,
        effect_upper=1.0,
        effect_basis="unsupported",
        target_assignment_mechanism_id="target-randomized-v1",
    )
    profile = _target_profile(
        diagram,
        dimensions={"region": ("covered", "uncovered")},
        strata=(covered, uncovered),
    )
    reversed_profile = _target_profile(
        diagram,
        dimensions={"region": ("covered", "uncovered")},
        strata=(uncovered, covered),
    )

    forward = transport_bounds(selection_diagram=diagram, target_population_profile=profile)
    reverse = transport_bounds(
        selection_diagram=diagram,
        target_population_profile=reversed_profile,
    )

    assert (forward.lower_bound, forward.upper_bound) == pytest.approx(
        (reverse.lower_bound, reverse.upper_bound)
    )
    assert (
        forward.solver_metadata["target_population_transport"]["profile_sha256"]
        == reverse.solver_metadata["target_population_transport"]["profile_sha256"]
    )


@pytest.mark.parametrize("source_mechanism", [None, "different-source-assignment"])
def test_source_mechanism_mismatch_does_not_narrow_target_bounds(
    source_mechanism: str | None,
) -> None:
    diagram = _make_population_diagram()
    candidate = _transported_effect_stratum(
        {"region": "covered"},
        weight=(0.6, 0.6),
        effect=(0.1, 0.1),
    )
    profile = _target_profile(
        diagram,
        dimensions={"region": ("covered", "uncovered")},
        strata=(
            candidate.model_copy(
                update={"source_effect_assignment_mechanism_id": source_mechanism}
            ),
        ),
    )
    result = transport_bounds(selection_diagram=diagram, target_population_profile=profile)
    assert (result.lower_bound, result.upper_bound) == pytest.approx((-1.0, 1.0))
    diagnostic = result.solver_metadata["target_population_transport"]
    assert diagnostic["transport_rule_coverage_interval"] == [0.0, 0.0]
    assert diagnostic["strata"][0]["source_assignment_matches"] is False


def test_target_assignment_mechanism_change_invalidates_point_transfer() -> None:
    diagram = _make_population_diagram()
    profile = _target_profile(
        diagram,
        dimensions={"region": ("covered",)},
        strata=(
            _transported_effect_stratum(
                {"region": "covered"},
                weight=(1.0, 1.0),
                effect=(0.1, 0.1),
                mechanism="target-randomized-v2",
            ).model_copy(update={"effect_assignment_mechanism_id": "target-randomized-v1"}),
        ),
    )

    result = solve_transportability(
        selection_diagram=diagram,
        query_treatment="X",
        query_outcome="Y",
        target_population_profile=profile,
    )

    assert result.partial_identification_result is not None
    assert result.partial_identification_result.lower_bound == pytest.approx(-1.0)
    assert result.partial_identification_result.upper_bound == pytest.approx(1.0)
    assert result.status.value == "bounded_non_identified"


@pytest.mark.parametrize("field", ["query_treatment", "query_outcome"])
def test_direct_profile_bounds_require_both_query_nodes(field: str) -> None:
    diagram = _make_population_diagram()
    profile = _target_profile(
        diagram,
        dimensions={"region": ("covered",)},
        strata=(
            _transported_effect_stratum(
                {"region": "covered"}, weight=(1.0, 1.0), effect=(0.1, 0.1)
            ),
        ),
    )
    with pytest.raises(ValueError, match="profile_query_not_in_graph"):
        transport_bounds(
            selection_diagram=diagram,
            target_population_profile=profile.model_copy(update={field: "absent"}),
        )


def test_profile_effect_modifier_must_belong_to_the_bound_causal_graph() -> None:
    diagram = _make_selection_diagram(s_count=0)
    profile = _target_profile(
        diagram,
        dimensions={"region": ("covered",)},
        strata=(
            _transported_effect_stratum(
                {"region": "covered"}, weight=(1.0, 1.0), effect=(0.1, 0.1)
            ),
        ),
    )

    with pytest.raises(ValueError, match="effect_modifiers_not_in_graph"):
        transport_bounds(selection_diagram=diagram, target_population_profile=profile)


def test_infeasible_target_weights_fail_closed_without_renormalization() -> None:
    diagram = _make_population_diagram()
    profile = _target_profile(
        diagram,
        dimensions={"region": ("covered", "uncovered")},
        strata=(
            _transported_effect_stratum(
                {"region": "covered"}, weight=(0.2, 0.2), effect=(0.1, 0.1)
            ),
            TargetPopulationStratumBound(
                joint_cell={"region": "uncovered"},
                target_weight_lower=0.2,
                target_weight_upper=0.2,
                effect_lower=-1.0,
                effect_upper=1.0,
                effect_basis="unsupported",
                target_assignment_mechanism_id="target-randomized-v1",
            ),
        ),
    )

    result = solve_transportability(
        selection_diagram=diagram,
        query_treatment="X",
        query_outcome="Y",
        target_population_profile=profile,
    )

    assert result.status.value == "unsupported"
    assert result.unsupported_reason == "transport_bounds_api_error:ValueError"
    assert result.partial_identification_result is None
