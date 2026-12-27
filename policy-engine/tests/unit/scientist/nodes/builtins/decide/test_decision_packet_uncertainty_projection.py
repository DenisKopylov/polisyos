from __future__ import annotations

import pytest

from polisyos.core.artifacts import ensure_ir_artifact_store, input_ref_from_artifact_ref
from polisyos.core.artifacts._profiled_ref import profile_bound_ref
from polisyos.ir import (
    CausalContrastSpec,
    CausalQuery,
    CausalRegime,
    InterventionSpec,
    QueryType,
)
from polisyos.ir.analytics.uncertainty import (
    IntervalSemantics,
    PropagationMethod,
    UncertaintyEnvelope,
    UncertaintySource,
    persist_uncertainty_envelope,
)
from polisyos.scientist.nodes.builtins.decide.decision_packet.uncertainty_sections import (
    _load_selected_interval,
)


def _query() -> CausalQuery:
    return CausalQuery(
        query_type=QueryType.ATTRIBUTION,
        treatment_variable="X",
        treatment_value=1.0,
        outcome_variable="gdp_change",
        contrast=CausalContrastSpec(
            target=InterventionSpec(value=1.0),
            comparator=CausalRegime(
                kind="interventional", intervention=InterventionSpec(value=0.0)
            ),
        ),
    )


def _persist_interval(
    execution_context,
    *,
    metadata: dict[str, object],
    inputs=(),
):
    envelope = UncertaintyEnvelope(
        point_estimate=0.25,
        confidence_interval=(-0.1, 0.6),
        confidence_level=None,
        source=UncertaintySource.ENSEMBLE,
        propagation_method=PropagationMethod.MONTE_CARLO,
        interval_semantics=IntervalSemantics.HEURISTIC_RANGE,
        is_heuristic_ci=True,
        gate_eligible=False,
        metadata=metadata,
    )
    return persist_uncertainty_envelope(
        ensure_ir_artifact_store(execution_context.store),
        envelope,
        inputs=list(inputs),
    )


def test_selected_interval_keeps_exact_structural_range_and_manifest_provenance(
    execution_context, artifact_ref_factory
) -> None:
    store = execution_context.store
    query = _query()
    selected_members = []
    inputs = []
    estimates = []
    for index, estimate in enumerate((-0.25, 0.75)):
        scm_ref = profile_bound_ref(
            store, artifact_ref_factory(kind="ir.structural_causal_model_spec")
        )
        graph_ref = profile_bound_ref(store, artifact_ref_factory(kind="ir.causal_graph_model"))
        selected_members.append((scm_ref, graph_ref))
        inputs.extend(
            (
                input_ref_from_artifact_ref(scm_ref, role=f"member_{index}.scm_ref"),
                input_ref_from_artifact_ref(graph_ref, role=f"member_{index}.graph_ref"),
            )
        )
        estimates.append(
            {
                "scm_ref": scm_ref.model_dump(mode="json"),
                "graph_ref": graph_ref.model_dump(mode="json"),
                "query": query.model_dump(mode="json"),
                "mean_difference": estimate,
                "direction": "comparator_higher" if estimate < 0 else "target_higher",
                "replay_seed": index,
            }
        )
    comparison = {
        "query": query.model_dump(mode="json"),
        "status": "conditional_range",
        "observation_scope": "same_selected_observations",
        "observation_basis_sha256": "d" * 64,
        "model_count": 2,
        "structural_count": 2,
        "range": [-0.25, 0.75],
        "range_semantics": "member_mean_difference_given_declared_models",
        "estimates": estimates,
    }
    ref = _persist_interval(
        execution_context,
        metadata={"conditional_model_comparison": comparison},
        inputs=inputs,
    )

    interval = _load_selected_interval(
        execution_context, ref.model_dump(mode="json"), metric_id="gdp_change"
    )

    # Dropping a disagreeing member and recomputing a consistent one-model
    # summary must still disagree with the selected producer's full input set.
    incomplete = {
        **comparison,
        "status": "single_model",
        "model_count": 1,
        "structural_count": 1,
        "range": None,
        "range_semantics": None,
        "estimates": estimates[:1],
    }
    for projection, selected_inputs in (
        (incomplete, inputs),
        (
            comparison,
            [*inputs, input_ref_from_artifact_ref(selected_members[1][0], role="member_0.scm_ref")],
        ),
    ):
        malformed = _persist_interval(
            execution_context,
            metadata={"conditional_model_comparison": projection},
            inputs=selected_inputs,
        )
        with pytest.raises(ValueError, match="uncertainty_structural_comparison_manifest_mismatch"):
            _load_selected_interval(
                execution_context, malformed.model_dump(mode="json"), metric_id="gdp_change"
            )

    assert interval["metric_id"] == "gdp_change"
    assert (interval["lower"], interval["upper"], interval["point"]) == (-0.1, 0.6, 0.25)
    assert interval["interval_semantics"] == "heuristic_range"
    assert interval["source"] == "ensemble"
    assert interval["gate_eligible"] is False
    sensitivity = interval["structural_model_sensitivity"]
    assert sensitivity["metric_id"] == interval["metric_id"]
    assert sensitivity["range_unit_basis"] == "same_as_pooled_interval"
    assert sensitivity["range"] == (-0.25, 0.75)
    assert sensitivity["range_semantics"] == "member_mean_difference_given_declared_models"
    assert sensitivity["observation_scope"] == "same_selected_observations"
    assert sensitivity["observation_basis_sha256"] == "d" * 64
    assert sensitivity["observation_basis_provenance"] == "selected_observation_basis_fingerprinted"
    assert sensitivity["gate_eligible"] is False
    assert [item["scm_ref"]["manifest_profile_sha256"] for item in sensitivity["estimates"]] == [
        member[0].manifest_profile_sha256 for member in selected_members
    ]
    assert [item["graph_ref"]["manifest_profile_sha256"] for item in sensitivity["estimates"]] == [
        member[1].manifest_profile_sha256 for member in selected_members
    ]

    declared_comparison = {
        **comparison,
        "observation_scope": "declared_model_only",
    }
    declared_comparison.pop("observation_basis_sha256")
    declared_ref = _persist_interval(
        execution_context,
        metadata={"conditional_model_comparison": declared_comparison},
        inputs=inputs,
    )
    declared = _load_selected_interval(
        execution_context, declared_ref.model_dump(mode="json"), metric_id="gdp_change"
    )
    declared_sensitivity = declared["structural_model_sensitivity"]
    assert declared_sensitivity["range"] == (-0.25, 0.75)
    assert declared_sensitivity["observation_scope"] == "declared_model_only"
    assert declared_sensitivity["observation_basis_sha256"] is None
    assert declared_sensitivity["observation_basis_provenance"] == "declared_models_only"


def test_selected_interval_rejects_member_reference_outside_envelope_manifest(
    execution_context, artifact_ref_factory
) -> None:
    store = execution_context.store
    query = _query()
    selected_scm = profile_bound_ref(
        store, artifact_ref_factory(kind="ir.structural_causal_model_spec")
    )
    selected_graph = profile_bound_ref(store, artifact_ref_factory(kind="ir.causal_graph_model"))
    foreign_scm = profile_bound_ref(
        store, artifact_ref_factory(kind="ir.structural_causal_model_spec")
    )
    comparison = {
        "query": query.model_dump(mode="json"),
        "status": "single_model",
        "observation_scope": "declared_model_only",
        "model_count": 1,
        "structural_count": 1,
        "range": [0.5, 0.5],
        "estimates": [
            {
                "scm_ref": foreign_scm.model_dump(mode="json"),
                "graph_ref": selected_graph.model_dump(mode="json"),
                "query": query.model_dump(mode="json"),
                "mean_difference": 0.5,
                "direction": "target_higher",
                "replay_seed": 0,
            }
        ],
    }
    ref = _persist_interval(
        execution_context,
        metadata={"conditional_model_comparison": comparison},
        inputs=(
            input_ref_from_artifact_ref(selected_scm, role="member_0.scm_ref"),
            input_ref_from_artifact_ref(selected_graph, role="member_0.graph_ref"),
        ),
    )

    with pytest.raises(ValueError, match="uncertainty_structural_comparison_manifest_mismatch"):
        _load_selected_interval(execution_context, ref.model_dump(mode="json"))


def test_selected_interval_keeps_legacy_ensemble_envelope_readable(
    execution_context,
) -> None:
    ref = _persist_interval(execution_context, metadata={})

    interval = _load_selected_interval(execution_context, ref.model_dump(mode="json"))

    assert interval["gate_eligible"] is False
    assert interval["interval_semantics"] == "heuristic_range"
    assert "structural_model_sensitivity" not in interval
