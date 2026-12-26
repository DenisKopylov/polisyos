"""Exercise explicit academic selection through the production discovery node."""

from __future__ import annotations

import logging
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from polisyos.core.artifacts import ArtifactRef, FileSystemCAS
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run.context import RunContext
from polisyos.data_forge.read_api.academic import load_academic_vector_search_selection
from polisyos.scientist.methods.discovery.priors import (
    GraphPriorBuilder,
    load_prior_knowledge_bundle,
)
from polisyos.scientist.nodes.builtins.planning.run_discovery_blueprint_runtime import (
    RunDiscoveryBlueprintRuntimeNode,
)
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.state import ExperimentState
from tests.integration.scholar_scientist.test_local_search_to_prior_consumer import (
    _prepare_study_index,
    _prior_request,
)

pytestmark = pytest.mark.integration


def test_discovery_selection_reaches_persisted_prior_and_binds_cache_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from polisyos.scientist.methods.discovery import portfolio
    from polisyos.scientist.methods.discovery.output import (
        load_active_disambiguation_plan,
        load_discovery_artifact_bundle,
    )

    # One real CPU method suffices here. Full portfolio benchmarking is independent
    # of search selection and would refit six discovery models on every resample.
    monkeypatch.setattr(
        portfolio,
        "_select_methods",
        lambda _state: ([portfolio.DiscoveryMethod.PAIRWISE_HEURISTIC], {}),
    )
    db_path, index_dir = _prepare_study_index(tmp_path, monkeypatch)
    store = FileSystemCAS(tmp_path / "discovery", ownership_enforced=False)
    registry = build_default_registry_bundle(store).bundle_ref
    run = RunContext.start(store=store, registry_bundle=registry, run_id="R_discovery_selection")
    ctx = ExecutionContext(store=store, run=run, logger=logging.getLogger(__name__))
    node = RunDiscoveryBlueprintRuntimeNode()
    # Hold the requested graph edge fixed so only retrieval can change study membership.
    monkeypatch.setattr(GraphPriorBuilder, "build", lambda *_args, **_kwargs: _prior_request())
    values = np.random.default_rng(7).normal(size=(36, 2))
    values[:, 1] -= values[:, 0]
    state = ExperimentState(
        run_id="R_discovery_selection",
        params={
            "discovery_data": values.tolist(),
            "discovery_query": {
                "query_type": "interventional",
                "treatment_variable": "tax_rate",
                "treatment_value": 0.25,
                "outcome_variable": "employment",
            },
            "discovery_variable_names": ["tax_rate", "employment"],
            "academic_db_path": str(db_path),
            "academic_index_dir": str(index_dir),
            "discovery_academic_search": {
                "query_vector": [0.0, 1.0],
                "top_k": 1,
                "min_similarity": 0.9,
            },
        },
    )
    try:
        missing_query = state.model_copy(deep=True)
        del missing_query.params["discovery_query"]
        invalid = node.execute(ctx, missing_query)
        assert invalid.status == "fail" and invalid.error is not None
        assert invalid.error.code == "node.validation_error"
        assert "discovery_query" in invalid.error.message
        prepared = node.prepare_cache_input(ctx, state)
        assert prepared is not None
        try:
            selection_ref = prepared.search_selection_ref
            assert selection_ref is not None
            binding = prepared.cache_binding(selector_version="test")
            assert binding["search_selection_id"] == str(selection_ref.artifact_id)
            with_read = replace(ctx, prepared_skg_read=prepared)
            outcome = node.execute(with_read, state)
            assert outcome.status == "ok", outcome.error
            prior = load_prior_knowledge_bundle(
                store, outcome.state.inputs["prior_knowledge_bundle_ref"]
            )
            persisted = ArtifactRef.model_validate(prior.metadata["search_selection_ref"])
            assert persisted == selection_ref
            selection = load_academic_vector_search_selection(store, persisted)
            assert [hit.id for hit in selection.results] == ["W2"]
            assert [row.article_refs for row in prior.support_rows] == [["W2"]]
            assert prior.unresolved_edges == ["tax_rate->employment"]
            discovery = load_discovery_artifact_bundle(store, outcome.artifacts[0])
            follow_up = load_active_disambiguation_plan(
                store, discovery.active_disambiguation_plan_ref
            )
            assert any(
                target.target_type == "academic_conflict"
                and target.edge_key == "tax_rate->employment"
                for target in follow_up.targets
            )
            state.params["discovery_academic_search"] = {
                "query_vector": [1.0, 0.0],
                "top_k": 1,
                "min_similarity": 0.9,
            }
            refused = node.execute(with_read, state)
            assert refused.status == "fail"
            assert refused.error is not None
            assert refused.error.message == "discovery_academic_search_request_mismatch"
            assert "prior_knowledge_bundle_ref" not in refused.state.inputs
        finally:
            prepared.close()
        different = node.prepare_cache_input(ctx, state)
        assert different is not None
        try:
            second = different.cache_binding(selector_version="test")
            assert second["source_snapshot_sha256"] == binding["source_snapshot_sha256"]
            assert second["search_selection_id"] != binding["search_selection_id"]
        finally:
            different.close()
        uncached = node.execute(ctx, state)
        assert uncached.status == "ok", uncached.error
        updated = load_prior_knowledge_bundle(
            store, uncached.state.inputs["prior_knowledge_bundle_ref"]
        )
        assert [row.article_refs for row in updated.support_rows] == [["W1"]]
    finally:
        run.suspend_for_resume()
