"""A composed graph must retain its actual basis across Scientist node boundaries."""

from __future__ import annotations

from typing import TYPE_CHECKING

from polisyos.core.artifacts import ensure_ir_artifact_store
from polisyos.ir.analytics.causal_graph import load_causal_graph_model
from polisyos.ir.analytics.structural_causal_model import persist_structural_causal_model_spec
from polisyos.scientist.nodes.builtins.causal.run_causal_ensemble import RunCausalEnsembleNode
from polisyos.scientist.nodes.builtins.causal.run_causal_readiness import RunCausalReadinessNode
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_CAUSAL_ENSEMBLE_REF,
    ARTIFACT_CAUSAL_READINESS_BUNDLE_REF,
    ARTIFACT_COMPOSITION_CERTIFICATE_REF,
    ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF,
    COMPOSITION_SOURCE_STATE_READS,
)
from tests.unit.scientist.methods.causal.test_phase14_causal_ensemble_e2e import _scm_for_graph
from tests.unit.scientist.methods.causal.test_reconcile_causal_graph_node import (
    _build_ctx,
    _compose_labor_graph,
)

if TYPE_CHECKING:
    from pathlib import Path


def test_fragment_handoff_replays_sources_before_readiness_and_ensemble(tmp_path: Path) -> None:
    """Tax to employment to wages needs the same verified composition in both nodes."""
    ctx = _build_ctx(tmp_path)
    composed = _compose_labor_graph(ctx)
    assert composed.status == "ok", composed.error
    state = composed.state.model_copy(deep=True)
    ref = state.artifacts_index[ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF]
    ir = ensure_ir_artifact_store(ctx.store)
    graph = load_causal_graph_model(ir, ref)
    assert graph.discovery_method == "scm_fragment_composition"
    # Local names are qualified by their fragment during composition.
    sources = {edge.src for edge in graph.edges}
    targets = {edge.dst for edge in graph.edges}
    (tax,) = sources - targets
    (wages,) = targets - sources
    assert "tax" in tax and "wages" in wages
    state.params["transportability_check_bundle"] = {
        "checks": [
            {
                "check_id": "same_regime",
                "family": "labor_market",
                "treatment": tax,
                "outcome": wages,
                "source_regime_id": "r1",
                "target_regime_id": "r1",
                "source_context": {"context_id": "UA"},
                "target_context": {"context_id": "UA"},
            }
        ]
    }
    state.params["causal_query"] = {
        "query_type": "interventional",
        "treatment_variable": tax,
        "treatment_value": 1.0,
        "outcome_variable": wages,
        "n_samples": 32,
    }
    state.params["causal_ensemble_enabled"] = True
    model_ref = persist_structural_causal_model_spec(ir, _scm_for_graph(graph, 1.0))
    state.params["causal_ensemble_members"] = [
        {
            "structural_causal_model_spec_ref": model_ref.model_dump(mode="json"),
            "graph_ref": ref.model_dump(mode="json"),
        }
    ]
    consumers = (
        (RunCausalReadinessNode(), ARTIFACT_CAUSAL_READINESS_BUNDLE_REF, "reconciled_causal_graph"),
        (RunCausalEnsembleNode(), ARTIFACT_CAUSAL_ENSEMBLE_REF, "member_0.graph_ref"),
    )
    for node, key, role in consumers:
        assert set(COMPOSITION_SOURCE_STATE_READS) <= set(node.spec.state_reads)
        missing = state.model_copy(deep=True)
        del missing.artifacts_index[ARTIFACT_COMPOSITION_CERTIFICATE_REF]
        refused = node.execute(ctx, missing)
        assert refused.status == "fail"
        assert key not in refused.state.artifacts_index
        admitted = node.execute(ctx, state)
        assert admitted.status == "ok", str(admitted.error)
        result = admitted.state.artifacts_index[key]
        links = [e for e in ctx.store.get_manifest(result).inputs if e.role == role]
        assert len(links) == 1
        assert links[0].artifact_id == ref.artifact_id
        assert links[0].manifest_profile_sha256 == ref.manifest_profile_sha256
