"""Gap-coverage tests for ReconcileCausalGraphNode."""

from __future__ import annotations

from unittest.mock import patch

import pytest

import polisyos.scientist.nodes.builtins.causal.reconcile_causal_graph as reconcile_causal_graph_module
from polisyos.core.artifacts import ensure_ir_artifact_store
from polisyos.core.artifacts.manifest import ArtifactRef as CoreArtifactRef
from polisyos.ir.analytics.causal_graph import (
    CausalGraphModel,
    load_causal_graph_model,
    persist_causal_graph_model,
)
from polisyos.ir.analytics.cross_graph import SCMFragment
from polisyos.ir.registry.refs import CausalGraphModelRef
from polisyos.scientist.nodes.builtins import errors as node_errors
from polisyos.scientist.nodes.builtins.causal.reconcile_causal_graph import (
    ReconcileCausalGraphNode,
)
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_ALIGNMENT_REPORT_REF,
    ARTIFACT_COMPOSITION_CERTIFICATE_REF,
    ARTIFACT_INTERFACE_MAPPING_REF,
    ARTIFACT_LITERATURE_PRIOR_REF,
    ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF,
)
from polisyos.scientist.orchestration.engine.state_branching import (
    branch_state as real_branch_state,
)


def test_skip_when_no_data_causal_graph(execution_context, minimal_state):
    """No data_causal_graph in params and no method result -> skip."""
    state = minimal_state.model_copy(update={"params": {}})
    outcome = ReconcileCausalGraphNode().execute(execution_context, state)
    assert outcome.status == "skip"
    assert any("No data causal graph" in e.message for e in outcome.events)
    assert outcome.skip_blocker is not None
    assert outcome.skip_blocker.missing_input == "data_causal_graph"
    assert outcome.skip_blocker.blocker_code == "gy_phase2_blocked_input_producer_missing"


def test_already_reconciled_returns_ok(execution_context, minimal_state, artifact_ref_factory):
    """A shaped absent graph ref cannot authorize cached intake success."""
    ref = artifact_ref_factory(kind="ir.causal_graph_model")
    state = minimal_state.model_copy(deep=True)
    state.artifacts_index[ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF] = ref
    outcome = ReconcileCausalGraphNode().execute(execution_context, state)
    assert outcome.status == "fail"
    assert outcome.error.code == node_errors.ERROR_INVALID_STATE


def test_fail_when_reconcile_pure_step_returns_incomplete(execution_context, minimal_state):
    """When pure_step returns missing reconciled_graph or diagnostics, fail."""
    state = minimal_state.model_copy(
        update={
            "params": {
                "data_causal_graph": {
                    "graph_type": "dag",
                    "nodes": ["X", "Y"],
                    "edges": [{"src": "X", "dst": "Y"}],
                },
            },
        },
    )
    with patch(
        "polisyos.scientist.nodes.builtins.causal.reconcile_causal_graph.ReconcileCausalGraph.pure_step",
        return_value={"reconciled_graph": None, "diagnostics": None},
    ):
        outcome = ReconcileCausalGraphNode().execute(execution_context, state)
    assert outcome.status == "fail"
    assert outcome.error is not None
    assert outcome.error.code == node_errors.ERROR_INVALID_STATE


def test_fail_when_pure_step_raises(execution_context, minimal_state):
    """When ReconcileCausalGraph.pure_step raises, node returns fail."""
    state = minimal_state.model_copy(
        update={
            "params": {
                "data_causal_graph": {
                    "graph_type": "dag",
                    "nodes": ["X", "Y"],
                    "edges": [{"src": "X", "dst": "Y"}],
                },
            },
        },
    )
    with patch(
        "polisyos.scientist.nodes.builtins.causal.reconcile_causal_graph.ReconcileCausalGraph.pure_step",
        side_effect=RuntimeError("reconciliation engine crashed"),
    ):
        outcome = ReconcileCausalGraphNode().execute(execution_context, state)
    assert outcome.status == "fail"
    assert outcome.error is not None
    assert outcome.error.code == node_errors.ERROR_FOUNDRY_EXECUTE_FAILED
    assert "reconciliation engine crashed" in outcome.error.message


def test_fail_when_pure_step_returns_graph_but_no_diagnostics(execution_context, minimal_state):
    """When pure_step returns reconciled_graph but diagnostics is None, fail."""
    from unittest.mock import MagicMock

    state = minimal_state.model_copy(
        update={
            "params": {
                "data_causal_graph": {
                    "graph_type": "dag",
                    "nodes": ["A", "B"],
                    "edges": [{"src": "A", "dst": "B"}],
                },
            },
        },
    )
    mock_graph = MagicMock()
    with patch(
        "polisyos.scientist.nodes.builtins.causal.reconcile_causal_graph.ReconcileCausalGraph.pure_step",
        return_value={"reconciled_graph": mock_graph, "diagnostics": None},
    ):
        outcome = ReconcileCausalGraphNode().execute(execution_context, state)
    assert outcome.status == "fail"
    assert outcome.error is not None
    assert outcome.error.code == node_errors.ERROR_INVALID_STATE
    assert "did not return graph and diagnostics" in outcome.error.message


def test_reconcile_fragment_load_assertion_is_not_swallowed(
    execution_context,
    minimal_state,
    artifact_ref_factory,
    monkeypatch: pytest.MonkeyPatch,
):
    state = minimal_state.model_copy(
        update={
            "params": {
                "scm_fragment_refs": [str(artifact_ref_factory(kind="ir.scm_fragment").artifact_id)]
            }
        },
    )

    def _boom(*args, **kwargs):
        del args, kwargs
        raise AssertionError("fragment loader invariant")

    monkeypatch.setattr(execution_context.store, "get_manifest", _boom)

    with pytest.raises(AssertionError, match="fragment loader invariant"):
        ReconcileCausalGraphNode().execute(execution_context, state)


def test_reconcile_literature_prior_assertion_is_not_swallowed(
    execution_context,
    minimal_state,
    artifact_ref_factory,
    monkeypatch: pytest.MonkeyPatch,
):
    state = minimal_state.model_copy(deep=True)
    state.params["data_causal_graph"] = {
        "graph_type": "dag",
        "nodes": ["X", "Y"],
        "edges": [{"src": "X", "dst": "Y"}],
    }
    state.artifacts_index[ARTIFACT_LITERATURE_PRIOR_REF] = artifact_ref_factory(
        kind="ir.literature_causal_prior"
    )

    def _boom(*args, **kwargs):
        del args, kwargs
        raise AssertionError("literature prior invariant")

    monkeypatch.setattr(reconcile_causal_graph_module, "load_literature_causal_prior", _boom)

    with pytest.raises(AssertionError, match="literature prior invariant"):
        ReconcileCausalGraphNode().execute(execution_context, state)


def test_reconcile_causal_graph_uses_branch_state_for_declared_outputs(
    execution_context, minimal_state
):
    state = minimal_state.model_copy(
        update={
            "params": {
                "data_causal_graph": {
                    "graph_type": "dag",
                    "nodes": ["X", "Y"],
                    "edges": [{"src": "X", "dst": "Y"}],
                },
            },
        }
    )
    state.params["nested"] = {"baseline": True}
    observed: dict[str, tuple[str, ...]] = {}
    reconciled_graph = CausalGraphModel.model_validate(
        {
            "graph_type": "dag",
            "nodes": ["X", "Y"],
            "edges": [{"src": "X", "dst": "Y"}],
        }
    )

    def _spy_branch(base_state, *, write_paths=()):
        observed["write_paths"] = tuple(write_paths)
        return real_branch_state(base_state, write_paths=write_paths)

    with (
        patch(
            "polisyos.scientist.nodes.builtins.causal.reconcile_causal_graph.branch_state",
            _spy_branch,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.causal.reconcile_causal_graph.ReconcileCausalGraph.pure_step",
            return_value={
                "reconciled_graph": reconciled_graph,
                "diagnostics": type(
                    "_Diagnostics",
                    (),
                    {"model_dump": staticmethod(lambda mode="json": {"status": "ok"})},
                )(),
                "needs_expert_review": False,
                "warnings": [],
            },
        ),
    ):
        outcome = ReconcileCausalGraphNode().execute(execution_context, state)

    assert outcome.status == "ok"
    assert observed["write_paths"] == (
        "artifacts_index.reconciled_causal_graph_ref",
        "artifacts_index.alignment_report_ref",
        "artifacts_index.interface_mapping_ref",
        "artifacts_index.composition_certificate_ref",
        "artifacts_index.composition_failure_card_bundle_ref",
        "params.needs_expert_review",
        "params.reconciliation_completeness",
        "params.causal_inference_admissibility",
        "params.reconciliation_diagnostics",
        "params.reconciliation_warnings",
        "params.composition_blocking_reasons",
    )
    assert state.params["nested"] == {"baseline": True}
    assert ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF not in state.artifacts_index
    assert ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF in outcome.state.artifacts_index


def test_reconcile_node_persists_cycle_budget_limit_for_consumers(
    execution_context,
    minimal_state,
) -> None:
    state = minimal_state.model_copy(
        update={
            "params": {
                "data_causal_graph": {
                    "graph_type": "admg",
                    "nodes": ["A", "B", "C"],
                    "edges": [
                        {"src": "A", "dst": "B", "data_confidence": 0.9},
                        {"src": "B", "dst": "A", "data_confidence": 0.2},
                        {"src": "B", "dst": "C", "data_confidence": 0.8},
                        {"src": "C", "dst": "B", "data_confidence": 0.1},
                    ],
                },
                "reconciliation_min_edge_confidence": 0.0,
                "reconciliation_max_lag_depth": 0,
                "reconciliation_max_lagged_edges": 0,
                "reconciliation_max_cycles_to_resolve": 1,
            }
        }
    )

    outcome = ReconcileCausalGraphNode().execute(execution_context, state)

    assert outcome.status == "ok"
    assert outcome.state.params["needs_expert_review"] is True
    assert outcome.state.params["reconciliation_completeness"] == "limited"
    assert outcome.state.params["causal_inference_admissibility"] == "not_established"
    state_round_trip = type(outcome.state).model_validate(outcome.state.model_dump(mode="json"))
    selected_ref = state_round_trip.artifacts_index[ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF]
    assert isinstance(selected_ref, CoreArtifactRef)
    ref = CausalGraphModelRef.model_validate(selected_ref.model_dump(mode="json"))
    graph = load_causal_graph_model(ensure_ir_artifact_store(execution_context.store), ref)
    assert graph.metadata["cycle_resolution"]["budget_exhausted"] is True
    assert len(graph.metadata["cycle_resolution"]["removed_edges"]) == 2
    manifest = execution_context.store.get_manifest(ref)
    source_inputs = [item for item in manifest.inputs if item.role == "data_graph"]
    assert len(source_inputs) == 1
    source_ref = CausalGraphModelRef.model_validate(
        {
            "artifact_id": source_inputs[0].artifact_id,
            "kind": "ir.causal_graph_model",
            "media_type": "application/json",
            "manifest_profile_sha256": source_inputs[0].manifest_profile_sha256,
        }
    )
    source_graph = load_causal_graph_model(
        ensure_ir_artifact_store(execution_context.store), source_ref
    )
    assert len(source_graph.edges) == 4
    assert any(edge.src == "C" and edge.dst == "B" for edge in source_graph.edges)


def test_reconcile_node_passes_configured_ontology_to_warning_consumer(
    execution_context, minimal_state
):
    labor_graph = CausalGraphModel.model_validate(
        {
            "graph_type": "dag",
            "nodes": ["rate", "employment"],
            "edges": [{"src": "rate", "dst": "employment"}],
        }
    )
    health_graph = CausalGraphModel.model_validate(
        {
            "graph_type": "dag",
            "nodes": ["rate", "hospitalization"],
            "edges": [{"src": "rate", "dst": "hospitalization"}],
        }
    )
    labor_graph_ref = persist_causal_graph_model(
        ensure_ir_artifact_store(execution_context.store),
        labor_graph,
        return_selected_profile=True,
    )
    health_graph_ref = persist_causal_graph_model(
        ensure_ir_artifact_store(execution_context.store),
        health_graph,
        return_selected_profile=True,
    )
    fragments = [
        SCMFragment(
            fragment_id="labor",
            graph_ref=str(labor_graph_ref.artifact_id),
            semantic_namespace="policy.employment",
            interface_variables=["rate"],
            exposed_outputs=["rate"],
            variable_definitions={"rate": "standard employment rate"},
        ),
        SCMFragment(
            fragment_id="health",
            graph_ref=str(health_graph_ref.artifact_id),
            semantic_namespace="policy.employment",
            interface_variables=["rate"],
            exposed_inputs=["rate"],
            variable_definitions={"rate": "hospital employment rate"},
        ),
    ]
    state = minimal_state.model_copy(deep=True)
    state.params.update(
        {
            "data_causal_graph": labor_graph.model_dump(mode="json"),
            "scm_fragments": [fragment.model_dump(mode="json") for fragment in fragments],
            "direct_stitch_pairs": [["labor", "health"]],
            "cross_graph_evidence_config": {
                "ontology": [
                    {
                        "concept_id": "standard_employment_rate",
                        "concept_kind": "variable",
                        "label": "standard employment rate",
                    },
                    {
                        "concept_id": "hospital_employment_rate",
                        "concept_kind": "variable",
                        "label": "hospital employment rate",
                    },
                ],
            },
        }
    )

    outcome = ReconcileCausalGraphNode().execute(execution_context, state)

    assert outcome.status == "ok"
    state_round_trip = type(outcome.state).model_validate(outcome.state.model_dump(mode="json"))
    for key in (
        ARTIFACT_ALIGNMENT_REPORT_REF,
        ARTIFACT_INTERFACE_MAPPING_REF,
        ARTIFACT_COMPOSITION_CERTIFICATE_REF,
    ):
        assert isinstance(state_round_trip.artifacts_index[key], CoreArtifactRef)
    graph_ref = state_round_trip.artifacts_index.get(ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF)
    if graph_ref is not None:
        assert isinstance(graph_ref, CoreArtifactRef)
    warnings = outcome.state.params["reconciliation_warnings"]
    assert any(
        "Ontology mismatch for alignment pair" in warning
        and "health:rate" in warning
        and "labor:rate" in warning
        and "standard_employment_rate" in warning
        and "hospital_employment_rate" in warning
        for warning in warnings
    ), (warnings, outcome.state.params["reconciliation_diagnostics"])

    state_without_ontology = state.model_copy(deep=True)
    del state_without_ontology.params["cross_graph_evidence_config"]
    no_ontology_outcome = ReconcileCausalGraphNode().execute(
        execution_context,
        state_without_ontology,
    )

    assert no_ontology_outcome.status == "ok"
    assert not any(
        "Ontology mismatch for alignment pair" in warning
        for warning in no_ontology_outcome.state.params["reconciliation_warnings"]
    )
