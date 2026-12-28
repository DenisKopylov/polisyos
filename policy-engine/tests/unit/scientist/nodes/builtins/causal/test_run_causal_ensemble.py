"""Gap-coverage tests for RunCausalEnsembleNode."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import polisyos.scientist.nodes.builtins.causal.run_causal_ensemble as ensemble_module
from polisyos.core.artifacts import ensure_ir_artifact_store as _ensure_ir_artifact_store
from polisyos.core.artifacts._profiled_ref import profile_bound_ref
from polisyos.core.artifacts.manifest import ArtifactRef, input_ref_from_artifact_ref
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.ir import (
    CausalContrastSpec,
    CausalGraphModel,
    CausalQuery,
    CausalQueryResult,
    CausalRegime,
    CausalResultKind,
    InterventionSpec,
    QueryType,
)
from polisyos.ir.analytics.causal_graph import (
    CausalEdge,
    GraphType,
    persist_causal_graph_model,
)
from polisyos.ir.analytics.structural_causal_model import (
    MechanismFamily,
    MechanismSource,
    NodeMechanism,
    StructuralCausalModelSpec,
    persist_structural_causal_model_spec,
)
from polisyos.runtime.http.resilience import guard_runtime_cas
from polisyos.scientist.nodes.builtins import errors as node_errors
from polisyos.scientist.nodes.builtins.causal.run_causal_ensemble import (
    RunCausalEnsembleNode,
    _conditional_model_comparison,
    _ResolvedMember,
    _run_member_query,
)
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_CAUSAL_ENSEMBLE_ENVELOPE_REF,
    ARTIFACT_CAUSAL_ENSEMBLE_REF,
    ARTIFACT_CAUSAL_ENVELOPE_REF,
)
from polisyos.scientist.orchestration.engine.state_branching import (
    branch_state as real_branch_state,
)


def test_conditional_model_range_keeps_observation_scope_and_exact_member_extrema(
    artifact_ref_factory,
) -> None:
    query = CausalQuery(
        query_type=QueryType.ATTRIBUTION,
        treatment_variable="X",
        treatment_value=1.0,
        outcome_variable="Y",
        contrast=CausalContrastSpec(
            target=InterventionSpec(value=1.0),
            comparator=CausalRegime(
                kind="interventional", intervention=InterventionSpec(value=0.0)
            ),
        ),
    )

    def member(
        index: int,
        estimate: float,
        *,
        basis: tuple[str, str] | None,
    ) -> _ResolvedMember:
        graph = CausalGraphModel.model_validate(
            {
                "graph_type": GraphType.ADMG,
                "nodes": ["X", "Y"],
                "edges": [
                    {
                        "src": "X",
                        "dst": "Y",
                        **({"mark_src": "arrow", "mark_dst": "arrow"} if index else {}),
                    }
                ],
            }
        )
        scm = SimpleNamespace(
            graph=graph,
            source_graph=None,
            schema_version="1.2" if basis is not None else "1.0",
            fit_method="gcm" if basis is not None else "manual",
            training_rows=(
                SimpleNamespace(
                    source_ref="observations:case-1",
                    row_sha256=basis[0],
                    data_sha256=basis[1],
                )
                if basis is not None
                else None
            ),
            fit_provenance=(
                SimpleNamespace(resample_indices=(0, 1, 2)) if basis is not None else None
            ),
        )
        graph_ref = artifact_ref_factory(kind="ir.causal_graph_model")
        scm_ref = artifact_ref_factory(kind="ir.structural_causal_model_spec")
        return _ResolvedMember(
            member=ensemble_module.EnsembleMember(
                graph_ref=str(graph_ref.artifact_id),
                discovery_method="synthetic",
                weight=0.5,
                bootstrap_stability=1.0,
            ),
            graph=graph,
            graph_artifact_ref=graph_ref,
            query_result=CausalQueryResult(
                query=query,
                result_kind=CausalResultKind.ITE_DISTRIBUTION,
                result_mean=estimate,
                result_std=0.0,
                result_ci=(estimate, estimate),
                result_distribution=[estimate],
            ),
            raw_weight=1.0,
            scm_ref=scm_ref,
            scm_spec=scm,
            replay_seed=index,
        )

    shared = ("rows-sha256", "data-sha256")
    comparison = _conditional_model_comparison(
        [member(0, -0.25, basis=shared), member(1, 0.75, basis=shared)]
    )
    assert comparison is not None
    assert comparison.status == "conditional_range"
    assert comparison.observation_scope == "same_selected_observations"
    assert comparison.range == (-0.25, 0.75)
    assert comparison.structural_count == 2
    assert comparison.range_semantics == "member_mean_difference_given_declared_models"
    assert comparison.observation_basis_sha256 is not None
    assert len(comparison.observation_basis_sha256) == 64
    assert {item.graph_ref.kind for item in comparison.estimates} == {"ir.causal_graph_model"}

    declared_only = _conditional_model_comparison(
        [member(0, -0.25, basis=None), member(1, 0.75, basis=None)]
    )
    assert declared_only is not None
    assert declared_only.status == "conditional_range"
    assert declared_only.observation_scope == "declared_model_only"
    assert declared_only.range == (-0.25, 0.75)
    assert declared_only.observation_basis_sha256 is None

    repeated_models = _conditional_model_comparison(
        [member(0, -0.25, basis=shared), member(0, 0.75, basis=shared)]
    )
    assert repeated_models is not None
    assert repeated_models.model_count == 2
    assert repeated_models.structural_count == 1
    assert repeated_models.status == "conditional_range"
    assert repeated_models.range == (-0.25, 0.75)

    single_model_first = member(0, -0.25, basis=None)
    single_model_second = replace(
        member(1, 0.75, basis=None),
        member=single_model_first.member,
        graph=single_model_first.graph,
        graph_artifact_ref=single_model_first.graph_artifact_ref,
        scm_ref=single_model_first.scm_ref,
        scm_spec=single_model_first.scm_spec,
    )
    single_model = _conditional_model_comparison([single_model_first, single_model_second])
    assert single_model is not None
    assert single_model.model_count == 1
    assert single_model.structural_count == 1
    assert single_model.status == "single_model"
    assert single_model.range is None
    assert single_model.range_semantics is None
    assert [item.mean_difference for item in single_model.estimates] == [-0.25, 0.75]

    mismatch = _conditional_model_comparison(
        [
            member(0, -0.25, basis=("rows-a", "data-a")),
            member(1, 0.75, basis=("rows-b", "data-b")),
        ]
    )
    assert mismatch is not None
    assert mismatch.status == "scope_unmatched"
    assert mismatch.observation_scope == "unmatched"
    assert mismatch.range is None
    assert mismatch.observation_basis_sha256 is None


def test_consensus_cycle_removal_preserves_edges_and_limited_status() -> None:
    edge_ab = CausalEdge(src="A", dst="B")
    edge_ba = CausalEdge(src="B", dst="A")
    member_a = SimpleNamespace(
        graph=CausalGraphModel(graph_type=GraphType.DAG, nodes=["A", "B"], edges=[edge_ab]),
        member=SimpleNamespace(weight=0.5),
    )
    member_b = SimpleNamespace(
        graph=CausalGraphModel(graph_type=GraphType.DAG, nodes=["A", "B"], edges=[edge_ba]),
        member=SimpleNamespace(weight=0.5),
    )

    graph, removed = ensemble_module._build_consensus_graph(
        resolved_members=[member_a, member_b],
        frequencies={
            ensemble_module._edge_key(edge_ab): 0.5,
            ensemble_module._edge_key(edge_ba): 0.5,
        },
    )

    assert graph is not None
    assert len(removed) == 1
    assert graph.metadata["cycle_resolution"]["status"] == "limited"
    assert graph.metadata["cycle_resolution"]["evidence_complete"] is False
    removed_edge = graph.metadata["cycle_resolution"]["removed_edges"][0]["edge"]
    assert removed_edge in (
        edge_ab.model_dump(mode="json"),
        edge_ba.model_dump(mode="json"),
    )
    assert graph.reconciliation_is_limited() is True


def test_skip_when_ensemble_not_enabled(execution_context, minimal_state):
    """causal_ensemble_enabled not True -> skip."""
    state = minimal_state.model_copy(update={"params": {}})
    outcome = RunCausalEnsembleNode().execute(execution_context, state)
    assert outcome.status == "skip"
    assert any("not true" in e.message.lower() for e in outcome.events)


def test_skip_when_no_candidates_and_no_scm(execution_context, minimal_state):
    """Ensemble enabled but no members and no SCM in artifacts_index -> skip."""
    state = minimal_state.model_copy(
        update={
            "params": {
                "causal_ensemble_enabled": True,
            },
        },
    )
    outcome = RunCausalEnsembleNode().execute(execution_context, state)
    assert outcome.status == "skip"
    assert any("No structural candidates" in e.message for e in outcome.events)


def test_fail_when_members_payload_invalid(execution_context, minimal_state):
    """causal_ensemble_members with invalid content -> fail."""
    state = minimal_state.model_copy(
        update={
            "params": {
                "causal_ensemble_enabled": True,
                # Each member entry must validate as _MemberPayload; a bare int will fail
                "causal_ensemble_members": [42],
            },
        },
    )
    outcome = RunCausalEnsembleNode().execute(execution_context, state)
    assert outcome.status == "fail"
    assert outcome.error is not None
    assert outcome.error.code == node_errors.ERROR_INVALID_STATE


def test_causal_ensemble_member_assertion_is_not_swallowed(
    execution_context, minimal_state, monkeypatch: pytest.MonkeyPatch
):
    state = minimal_state.model_copy(
        update={
            "params": {
                "causal_ensemble_enabled": True,
                "causal_ensemble_members": [
                    {"structural_causal_model_spec_ref": "sha256:" + "a" * 64}
                ],
            },
        },
    )

    def _boom(*args, **kwargs):
        del args, kwargs
        raise AssertionError("ensemble-member-broken")

    monkeypatch.setattr(
        "polisyos.scientist.nodes.builtins.causal.run_causal_ensemble._MemberPayload.model_validate",
        _boom,
    )

    with pytest.raises(AssertionError, match="ensemble-member-broken"):
        RunCausalEnsembleNode().execute(execution_context, state)


def test_run_causal_ensemble_uses_branch_state_for_success_outputs(
    execution_context, minimal_state, artifact_ref_factory
):
    ensemble_ref = profile_bound_ref(
        execution_context.store, artifact_ref_factory(kind="ir.causal_model_ensemble")
    )
    envelope_ref = profile_bound_ref(
        execution_context.store, artifact_ref_factory(kind="ir.uncertainty_envelope")
    )
    query = CausalQuery(
        query_type=QueryType.INTERVENTIONAL,
        treatment_variable="X",
        treatment_value=1.0,
        outcome_variable="Y",
    )
    query_result = CausalQueryResult(
        query=query,
        result_mean=1.05,
        result_std=0.1,
        result_ci=(0.8, 1.3),
        result_distribution=[1.0, 1.1],
    )
    graph = CausalGraphModel.model_validate(
        {
            "graph_type": "dag",
            "nodes": ["X", "Y"],
            "edges": [{"src": "X", "dst": "Y"}],
        }
    )
    graph_store = _ensure_ir_artifact_store(execution_context.store)
    graph_source_ref = persist_causal_graph_model(
        graph_store,
        graph,
        return_selected_profile=True,
    )
    graph_ref_result = {
        "ref": ArtifactRef.model_validate(
            persist_causal_graph_model(
                graph_store,
                CausalGraphModel.model_validate(graph.model_dump(mode="json")),
                inputs=[
                    input_ref_from_artifact_ref(
                        ArtifactRef.model_validate(graph_source_ref.model_dump(mode="json")),
                        role="data_graph",
                    )
                ],
                return_selected_profile=True,
            ).model_dump(mode="json")
        )
    }
    scm_ref = persist_structural_causal_model_spec(
        _ensure_ir_artifact_store(execution_context.store),
        StructuralCausalModelSpec(
            graph=graph,
            mechanisms=[
                NodeMechanism(
                    variable="Y",
                    parents=["X"],
                    family=MechanismFamily.LINEAR,
                    family_params={
                        "intercept": 0.0,
                        "coefficients": {"X": 1.0},
                        "noise_std": 0.1,
                    },
                    source=MechanismSource.DEFAULT,
                )
            ],
            fit_method="manual",
        ),
    )
    assert scm_ref.manifest_profile_sha256 is not None
    candidate = SimpleNamespace(
        order=0,
        scm_inline=None,
        scm_ref=scm_ref,
        graph_ref=None,
        query_result_ref=None,
        discovery_report_ref=None,
        discovery_method="pc",
        explicit_weight=0.7,
        bootstrap_stability=0.8,
    )

    state = minimal_state.model_copy(deep=True)
    state.params.update(
        {
            "causal_ensemble_enabled": True,
            "causal_query": {
                "query_type": "interventional",
                "treatment_variable": "X",
                "treatment_value": 1.0,
                "outcome_variable": "Y",
            },
            "nested": {"baseline": True},
        }
    )
    observed: dict[str, tuple[str, ...]] = {}

    def _spy_branch(base_state, *, write_paths=()):
        observed["write_paths"] = tuple(write_paths)
        return real_branch_state(base_state, write_paths=write_paths)

    graph_load_result = {"graph": graph}
    with (
        patch(
            "polisyos.scientist.nodes.builtins.causal.run_causal_ensemble.branch_state",
            _spy_branch,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.causal.run_causal_ensemble._resolve_members",
            return_value=([candidate], []),
        ),
        patch(
            "polisyos.scientist.nodes.builtins.causal.run_causal_ensemble.ensure_causal_methods_registered",
            return_value=None,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.causal.run_causal_ensemble.load_structural_causal_model_spec",
            return_value=SimpleNamespace(fit_method="pc"),
        ),
        patch(
            "polisyos.scientist.nodes.builtins.causal.run_causal_ensemble._load_graph_for_candidate",
            side_effect=lambda *_args, **_kwargs: (
                graph_load_result["graph"],
                graph_ref_result["ref"],
            ),
        ),
        patch(
            "polisyos.scientist.nodes.builtins.causal.run_causal_ensemble._run_member_query",
            return_value=query_result,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.causal.run_causal_ensemble._build_consensus_graph",
            return_value=(None, []),
        ),
        patch(
            "polisyos.scientist.nodes.builtins.causal.run_causal_ensemble.persist_causal_model_ensemble",
            return_value=ensemble_ref,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.causal.run_causal_ensemble.persist_uncertainty_envelope",
            return_value=envelope_ref,
        ),
    ):
        outcome = RunCausalEnsembleNode().execute(execution_context, state)
        limited_graph = graph.model_copy(
            update={
                "metadata": {
                    "reconciliation_completeness": "limited",
                    "causal_inference_admissibility": "not_established",
                    "reconciliation_warnings": [],
                    "cycle_resolution": {"evidence_complete": False},
                }
            }
        )
        graph_load_result["graph"] = limited_graph
        limited_outcome = RunCausalEnsembleNode().execute(execution_context, state)
        graph_load_result["graph"] = CausalGraphModel.model_validate(
            {
                "graph_type": "dag",
                "nodes": ["X", "Y"],
                "edges": [],
                "metadata": {},
                "discovery_method": "",
            }
        )
        graph_ref_result["ref"] = ArtifactRef.model_validate(
            persist_causal_graph_model(
                graph_store,
                graph_load_result["graph"],
                inputs=[
                    input_ref_from_artifact_ref(
                        ArtifactRef.model_validate(graph_source_ref.model_dump(mode="json")),
                        role="data_graph",
                    )
                ],
                return_selected_profile=True,
            ).model_dump(mode="json")
        )
        unverified_outcome = RunCausalEnsembleNode().execute(execution_context, state)

    assert outcome.status == "ok"
    assert observed["write_paths"] == (
        "params.causal_ensemble_member_count",
        "params.causal_ensemble_methods",
        "params.causal_ensemble_warning",
        "artifacts_index.causal_ensemble_ref",
        "artifacts_index.causal_ensemble_envelope_ref",
        "artifacts_index.causal_envelope_ref",
    )
    assert state.params["nested"] == {"baseline": True}
    assert ARTIFACT_CAUSAL_ENSEMBLE_REF not in state.artifacts_index
    ensemble_output_ref = outcome.state.artifacts_index[ARTIFACT_CAUSAL_ENSEMBLE_REF]
    assert ensemble_output_ref.model_dump(mode="json") == ensemble_ref.model_dump(mode="json")
    assert ensemble_output_ref.manifest_profile_sha256 is not None
    ensemble_envelope_output_ref = outcome.state.artifacts_index[
        ARTIFACT_CAUSAL_ENSEMBLE_ENVELOPE_REF
    ]
    assert ensemble_envelope_output_ref.model_dump(mode="json") == envelope_ref.model_dump(
        mode="json"
    )
    causal_envelope_output_ref = outcome.state.artifacts_index[ARTIFACT_CAUSAL_ENVELOPE_REF]
    assert causal_envelope_output_ref.model_dump(mode="json") == envelope_ref.model_dump(
        mode="json"
    )
    assert limited_outcome.status == "fail"
    assert limited_outcome.error is not None
    assert "limited or unverified cycle reconciliation" in limited_outcome.error.message
    assert unverified_outcome.status == "fail"
    assert unverified_outcome.error is not None
    assert "limited or unverified cycle reconciliation" in unverified_outcome.error.message


def test_member_query_accepts_guarded_rooted_store_and_checks_root_value(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FileSystemCAS(tmp_path)
    query = CausalQuery(
        query_type=QueryType.INTERVENTIONAL,
        treatment_variable="policy",
        treatment_value=1.0,
        outcome_variable="outcome",
    )
    from polisyos.foundry.methods.catalog.causal.gcm_query import GCMQuery
    from polisyos.foundry.methods.registry import MethodRegistry

    scm = StructuralCausalModelSpec(
        graph=CausalGraphModel(
            graph_type="dag",
            nodes=["policy", "outcome"],
            edges=[{"src": "policy", "dst": "outcome"}],
        ),
        mechanisms=[
            NodeMechanism(
                variable="policy",
                parents=[],
                family=MechanismFamily.EMPIRICAL,
                family_params={"mean": 0.0, "std": 1.0},
                source=MechanismSource.DEFAULT,
            ),
            NodeMechanism(
                variable="outcome",
                parents=["policy"],
                family=MechanismFamily.LINEAR,
                family_params={
                    "intercept": -0.5,
                    "coefficients": {"policy": 1.0},
                    "noise_std": 0.0,
                },
                source=MechanismSource.DEFAULT,
            ),
        ],
        fit_method="manual",
    )
    MethodRegistry.get_instance().register(GCMQuery, override=True)
    observed: dict[str, object] = {}
    original = ensemble_module.run_job

    def _run_job(spec, *, cas_root, method_state):
        observed["cas_root"] = cas_root
        return original(spec, cas_root=cas_root, method_state=method_state)

    monkeypatch.setattr(ensemble_module, "run_job", _run_job)
    result = _run_member_query(
        ctx=SimpleNamespace(store=guard_runtime_cas(store)),
        query=query,
        scm_spec=scm,
        seed=7,
    )

    assert result.result_mean == 0.5
    assert observed["cas_root"] == tmp_path
    with pytest.raises(RuntimeError, match="causal_ensemble_rooted_store_required"):
        _run_member_query(
            ctx=SimpleNamespace(store=SimpleNamespace(root=tmp_path)),
            query=query,
            scm_spec=object(),
            seed=7,
        )
