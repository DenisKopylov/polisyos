"""Selected data source and unchanged reconciliation for consumer-level tests."""

from __future__ import annotations

from typing import TYPE_CHECKING

from polisyos.ir.analytics.causal_graph import CausalGraphModel, persist_causal_graph_model

if TYPE_CHECKING:
    from polisyos.ir.artifacts import ArtifactStore
    from polisyos.ir.registry.refs import CausalGraphModelRef


def persist_identity_reconciliation(
    store: ArtifactStore, graph: CausalGraphModel
) -> CausalGraphModelRef:
    """Retain an unchanged graph and its exact source as distinct selected profiles."""
    from polisyos.core.artifacts import InputRef
    from polisyos.ir.analytics import causal_graph_reconciliation_source_matches

    source = persist_causal_graph_model(store, graph, return_selected_profile=True)
    assert not causal_graph_reconciliation_source_matches(store, source, graph)
    selected = persist_causal_graph_model(
        store,
        graph,
        inputs=[
            InputRef(
                artifact_id=source.artifact_id,
                manifest_profile_sha256=source.manifest_profile_sha256,
                role="data_graph",
            )
        ],
        return_selected_profile=True,
    )
    assert source.artifact_id == selected.artifact_id
    assert source.manifest_profile_sha256 != selected.manifest_profile_sha256
    assert causal_graph_reconciliation_source_matches(store, selected, graph)
    return selected
