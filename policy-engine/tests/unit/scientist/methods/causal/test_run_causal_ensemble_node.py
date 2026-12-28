from __future__ import annotations

import logging

import pytest

from polisyos.core.artifacts import (
    ArtifactRef,
    InputRef,
    input_ref_from_artifact_ref,
    profile_bound_ref,
)
from polisyos.core.artifacts import (
    ensure_ir_artifact_store as _ensure_ir_artifact_store,
)
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run.context import RunContext
from polisyos.ir.analytics.causal_ensemble import load_causal_model_ensemble
from polisyos.ir.analytics.causal_graph import (
    CausalEdge,
    CausalGraphModel,
    GraphType,
    load_causal_graph_model,
)
from polisyos.ir.analytics.structural_causal_model import (
    MechanismFamily,
    MechanismSource,
    NodeMechanism,
    StructuralCausalModelSpec,
    persist_structural_causal_model_spec,
)
from polisyos.ir.registry.refs import CausalGraphModelRef
from polisyos.scientist.nodes.builtins.causal.run_causal_ensemble import RunCausalEnsembleNode
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_CAUSAL_ENSEMBLE_ENVELOPE_REF,
    ARTIFACT_CAUSAL_ENSEMBLE_REF,
    ARTIFACT_CAUSAL_ENVELOPE_REF,
    ARTIFACT_STRUCTURAL_CAUSAL_MODEL_SPEC_REF,
)
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.state import ExperimentState


def _build_ctx(tmp_path, *, run_id: str) -> ExecutionContext:
    store = FileSystemCAS(tmp_path)
    registry_bundle = build_default_registry_bundle(store).bundle_ref
    run = RunContext.start(store=store, registry_bundle=registry_bundle, run_id=run_id)
    return ExecutionContext(store=store, run=run, logger=logging.getLogger(f"test.{run_id}"))


def _build_scm(
    *,
    graph: CausalGraphModel,
    coefficient_scale: float,
) -> StructuralCausalModelSpec:
    parents_by_node: dict[str, list[str]] = {node: [] for node in graph.nodes}
    for edge in graph.edges:
        parents_by_node.setdefault(edge.dst, []).append(edge.src)

    mechanisms: list[NodeMechanism] = []
    for node, parents in parents_by_node.items():
        mechanisms.append(
            NodeMechanism(
                variable=node,
                parents=parents,
                family=MechanismFamily.LINEAR,
                family_params={
                    "intercept": 0.0,
                    "coefficients": {parent: float(coefficient_scale) for parent in parents},
                    "noise_std": 0.05,
                },
                source=MechanismSource.DEFAULT,
            )
        )

    return StructuralCausalModelSpec(
        graph=graph,
        mechanisms=mechanisms,
        fitted=False,
        fit_method="manual",
    )


def _bound_test_input(store: FileSystemCAS, *, label: str) -> InputRef:
    source_ref = store.put_json(
        {"label": label},
        PutOptions(kind="test.selected_profile_anchor", media_type="application/json"),
    )
    return input_ref_from_artifact_ref(
        profile_bound_ref(store, source_ref), role="selected_profile_anchor"
    )


def test_run_causal_ensemble_node_skips_without_enable_flag(tmp_path) -> None:
    ctx = _build_ctx(tmp_path, run_id="R_ensemble_skip")
    state = ExperimentState(
        run_id="R_ensemble_skip",
        params={
            "causal_query": {
                "query_type": "interventional",
                "treatment_variable": "X",
                "treatment_value": 1.0,
                "outcome_variable": "Y",
                "n_samples": 64,
            }
        },
    )

    outcome = RunCausalEnsembleNode().execute(ctx, state)
    assert outcome.status == "skip"


def test_run_causal_ensemble_node_persists_ensemble_and_dual_writes_envelope(tmp_path) -> None:
    ctx = _build_ctx(tmp_path, run_id="R_ensemble_ok")
    graph = CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=["X", "Y"],
        edges=[CausalEdge(src="X", dst="Y")],
        discovery_method="pc",
    )
    scm_spec = _build_scm(graph=graph, coefficient_scale=1.2)
    ir_store = _ensure_ir_artifact_store(ctx.store)
    scm_ref = persist_structural_causal_model_spec(
        ir_store,
        scm_spec,
        inputs=[_bound_test_input(ctx.store, label="producer-input-selected")],
    )
    latest_scm_ref = persist_structural_causal_model_spec(
        ir_store,
        scm_spec,
        inputs=[_bound_test_input(ctx.store, label="producer-input-alternative")],
    )
    current_default_scm_ref = profile_bound_ref(
        ctx.store, scm_ref.model_copy(update={"manifest_profile_sha256": None})
    )
    assert str(scm_ref.artifact_id) == str(latest_scm_ref.artifact_id)
    assert ctx.store.get_bytes(scm_ref) == ctx.store.get_bytes(latest_scm_ref)
    assert scm_ref.manifest_profile_sha256 is not None
    assert latest_scm_ref.manifest_profile_sha256 is not None
    assert scm_ref.manifest_profile_sha256 != latest_scm_ref.manifest_profile_sha256
    selected_scm_ref = next(
        candidate_ref
        for candidate_ref in (scm_ref, latest_scm_ref)
        if candidate_ref.manifest_profile_sha256 != current_default_scm_ref.manifest_profile_sha256
    )
    assert selected_scm_ref.manifest_profile_sha256 is not None
    assert (
        selected_scm_ref.manifest_profile_sha256 != current_default_scm_ref.manifest_profile_sha256
    )
    scm_ref = selected_scm_ref

    state = ExperimentState(
        run_id="R_ensemble_ok",
        artifacts_index={ARTIFACT_STRUCTURAL_CAUSAL_MODEL_SPEC_REF: scm_ref},
        params={
            "causal_ensemble_enabled": True,
            "causal_query": {
                "query_type": "interventional",
                "treatment_variable": "X",
                "treatment_value": 1.0,
                "outcome_variable": "Y",
                "n_samples": 64,
            },
            "causal_ensemble_members": [
                {
                    "structural_causal_model_spec_ref": scm_ref.model_dump(mode="json"),
                    "discovery_method": "pc",
                }
            ],
        },
    )

    outcome = RunCausalEnsembleNode().execute(ctx, state)
    assert outcome.status == "ok", outcome.error

    artifacts = outcome.state.artifacts_index
    assert ARTIFACT_CAUSAL_ENSEMBLE_REF in artifacts
    assert ARTIFACT_CAUSAL_ENSEMBLE_ENVELOPE_REF in artifacts
    assert ARTIFACT_CAUSAL_ENVELOPE_REF in artifacts
    assert (
        artifacts[ARTIFACT_CAUSAL_ENSEMBLE_ENVELOPE_REF].artifact_id
        == artifacts[ARTIFACT_CAUSAL_ENVELOPE_REF].artifact_id
    )

    ensemble_ref = artifacts[ARTIFACT_CAUSAL_ENSEMBLE_REF]
    ensemble = load_causal_model_ensemble(_ensure_ir_artifact_store(ctx.store), ensemble_ref)
    assert len(ensemble.members) == 1
    assert ensemble.members[0].discovery_method == "pc"
    assert outcome.state.params["causal_ensemble_member_count"] == 1

    manifest = ctx.store.get_manifest(ensemble_ref)
    scm_edges = [edge for edge in manifest.inputs if edge.role == "member_0.scm_ref"]
    assert len(scm_edges) == 1
    assert scm_edges[0].manifest_profile_sha256 == scm_ref.manifest_profile_sha256
    assert scm_edges[0].manifest_profile_sha256 != current_default_scm_ref.manifest_profile_sha256
    (method_edge,) = (edge for edge in manifest.inputs if edge.role == "member_0.method_result")
    method_ref = ArtifactRef(
        artifact_id=method_edge.artifact_id,
        kind="scientist.method_result.causal.structural",
        media_type="application/json",
        manifest_profile_sha256=method_edge.manifest_profile_sha256,
    )
    assert method_ref.manifest_profile_sha256 is not None
    assert ctx.store.verify(method_ref).ok
    (method_scm,) = (
        edge for edge in ctx.store.get_manifest(method_ref).inputs if edge.role == "input:scm_spec"
    )
    assert str(method_scm.artifact_id) == str(scm_ref.artifact_id)
    assert method_scm.manifest_profile_sha256 == scm_ref.manifest_profile_sha256
    consensus_edges = [edge for edge in manifest.inputs if edge.role == "consensus_graph_ref"]
    assert ensemble.consensus_graph_ref is not None
    assert len(consensus_edges) == 1
    consensus_edge = consensus_edges[0]
    assert str(consensus_edge.artifact_id) == ensemble.consensus_graph_ref
    assert consensus_edge.manifest_profile_sha256 is not None
    selected_consensus_ref = CausalGraphModelRef.model_validate(
        {
            "artifact_id": str(consensus_edge.artifact_id),
            "kind": "ir.causal_graph_model",
            "media_type": "application/json",
            "manifest_profile_sha256": consensus_edge.manifest_profile_sha256,
        }
    )
    assert load_causal_graph_model(
        _ensure_ir_artifact_store(ctx.store), selected_consensus_ref
    ).nodes == ["X", "Y"]

    member_edges = [edge for edge in manifest.inputs if edge.role == "member_0.graph_ref"]
    assert len(member_edges) == 1
    assert member_edges[0].manifest_profile_sha256 is not None
    selected_member_ref = CausalGraphModelRef.model_validate(
        {
            "artifact_id": str(member_edges[0].artifact_id),
            "kind": "ir.causal_graph_model",
            "media_type": "application/json",
            "manifest_profile_sha256": member_edges[0].manifest_profile_sha256,
        }
    )
    member_graph_manifest = ctx.store.get_manifest(selected_member_ref)
    member_scm_edges = [
        edge for edge in member_graph_manifest.inputs if edge.role == "member_0.scm"
    ]
    assert len(member_scm_edges) == 1
    assert member_scm_edges[0].manifest_profile_sha256 == scm_ref.manifest_profile_sha256
    assert (
        member_scm_edges[0].manifest_profile_sha256
        != current_default_scm_ref.manifest_profile_sha256
    )
    assert load_causal_graph_model(
        _ensure_ir_artifact_store(ctx.store), selected_member_ref
    ).nodes == ["X", "Y"]


def test_ensemble_refuses_incomplete_comparison_then_reopens_all_members(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from polisyos.ir.analytics.uncertainty import load_uncertainty_envelope

    setting = "POLISYOS_SCIENTIST_CAUSAL_ENSEMBLE_MAX_MEMBERS"
    monkeypatch.delenv(setting, raising=False)
    ctx = _build_ctx(tmp_path, run_id="R_ensemble_cap")
    base_graph = CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=["X", "Y"],
        edges=[CausalEdge(src="X", dst="Y")],
        discovery_method="ges",
    )
    scm_ref = persist_structural_causal_model_spec(
        _ensure_ir_artifact_store(ctx.store),
        _build_scm(graph=base_graph, coefficient_scale=1.0),
    )

    members = [
        {
            "structural_causal_model_spec_ref": scm_ref.model_dump(mode="json"),
            "discovery_method": f"m{i}",
            "explicit_weight": float(1.0 - (i / 20.0)),
        }
        for i in range(12)
    ]
    state = ExperimentState(
        run_id="R_ensemble_cap",
        params={
            "causal_ensemble_enabled": True,
            "causal_query": {
                "query_type": "interventional",
                "treatment_variable": "X",
                "treatment_value": 1.0,
                "outcome_variable": "Y",
                "n_samples": 32,
            },
            "causal_ensemble_members": members,
        },
    )

    # A request cannot raise the operator's capacity, even by supplying a large hint.
    state.params["causal_ensemble_member_limit"] = {"effective": 99}
    refused = RunCausalEnsembleNode().execute(ctx, state)
    assert refused.status == "fail"
    assert refused.error is not None
    assert refused.error.details["member_limit"]["requested"] == len(members)
    assert refused.error.details["member_limit"]["effective"] == 10
    assert not refused.artifacts
    assert ARTIFACT_CAUSAL_ENSEMBLE_REF not in refused.state.artifacts_index
    monkeypatch.setenv(setting, "not-a-number")
    invalid = RunCausalEnsembleNode().execute(ctx, state)
    assert invalid.status == "fail" and not invalid.artifacts
    monkeypatch.setenv(setting, "12")
    zero = state.model_copy(deep=True)
    for member in zero.params["causal_ensemble_members"]:
        member["explicit_weight"] = 0.0
    invalid_vote = RunCausalEnsembleNode().execute(ctx, zero)
    assert invalid_vote.status == "fail" and not invalid_vote.artifacts
    assert invalid_vote.error is not None and "positive total" in invalid_vote.error.message
    outcome = RunCausalEnsembleNode().execute(ctx, state)
    assert outcome.status == "ok", outcome.error
    ensemble = load_causal_model_ensemble(
        _ensure_ir_artifact_store(ctx.store),
        outcome.state.artifacts_index[ARTIFACT_CAUSAL_ENSEMBLE_REF],
    )
    assert len(ensemble.members) == len(members)
    assert ensemble.schema_version == "2.0"
    assert [m.discovery_method for m in ensemble.members] == [f"m{i}" for i in range(12)]
    assert outcome.state.params["causal_ensemble_member_count"] == 12
    receipt = outcome.state.params["causal_ensemble_member_limit"]
    assert receipt["requested"] == receipt["effective"] == 12
    envelope = load_uncertainty_envelope(
        _ensure_ir_artifact_store(ctx.store),
        outcome.state.artifacts_index[ARTIFACT_CAUSAL_ENSEMBLE_ENVELOPE_REF],
    )
    assert envelope.metadata["member_limit"] == receipt
    assert len(envelope.metadata["member_semantics"]) == 12
    assert (
        len(
            [
                item
                for item in ctx.store.get_manifest(
                    outcome.state.artifacts_index[ARTIFACT_CAUSAL_ENSEMBLE_REF]
                ).inputs
                if item.role.endswith(".graph_ref")
            ]
        )
        == 12
    )


def test_run_causal_ensemble_node_builds_consensus_graph_from_three_members(tmp_path) -> None:
    ctx = _build_ctx(tmp_path, run_id="R_ensemble_consensus")
    graph_a = CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=["X", "M", "Y"],
        edges=[CausalEdge(src="X", dst="M"), CausalEdge(src="M", dst="Y")],
        discovery_method="pc",
    )
    graph_b = CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=["X", "M", "Y"],
        edges=[CausalEdge(src="X", dst="M"), CausalEdge(src="X", dst="Y")],
        discovery_method="fci",
    )
    graph_c = CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=["X", "M", "Y"],
        edges=[CausalEdge(src="M", dst="Y"), CausalEdge(src="X", dst="Y")],
        discovery_method="ges",
    )
    scm_refs = [
        persist_structural_causal_model_spec(
            _ensure_ir_artifact_store(ctx.store),
            _build_scm(graph=graph_a, coefficient_scale=0.8),
        ),
        persist_structural_causal_model_spec(
            _ensure_ir_artifact_store(ctx.store),
            _build_scm(graph=graph_b, coefficient_scale=1.1),
        ),
        persist_structural_causal_model_spec(
            _ensure_ir_artifact_store(ctx.store),
            _build_scm(graph=graph_c, coefficient_scale=1.4),
        ),
    ]

    state = ExperimentState(
        run_id="R_ensemble_consensus",
        params={
            "causal_ensemble_enabled": True,
            "causal_query": {
                "query_type": "interventional",
                "treatment_variable": "X",
                "treatment_value": 1.0,
                "outcome_variable": "Y",
                "n_samples": 64,
            },
            "causal_ensemble_members": [
                {
                    "structural_causal_model_spec_ref": ref.model_dump(mode="json"),
                    "discovery_method": method,
                }
                for ref, method in zip(scm_refs, ("pc", "fci", "ges"), strict=True)
            ],
        },
    )

    outcome = RunCausalEnsembleNode().execute(ctx, state)
    assert outcome.status == "ok", outcome.error

    ensemble = load_causal_model_ensemble(
        _ensure_ir_artifact_store(ctx.store),
        outcome.state.artifacts_index[ARTIFACT_CAUSAL_ENSEMBLE_REF],
    )
    assert len(ensemble.members) == 3
    assert ensemble.consensus_graph_ref is not None
    assert pytest.approx(ensemble.edge_inclusion_frequency["X→M"], rel=1e-6) == (2.0 / 3.0)
    assert pytest.approx(ensemble.edge_inclusion_frequency["M→Y"], rel=1e-6) == (2.0 / 3.0)
    assert pytest.approx(ensemble.edge_inclusion_frequency["X→Y"], rel=1e-6) == (2.0 / 3.0)

    consensus_ref = CausalGraphModelRef.model_validate(
        {
            "artifact_id": ensemble.consensus_graph_ref,
            "kind": "ir.causal_graph_model",
            "media_type": "application/json",
        }
    )
    consensus_graph = load_causal_graph_model(_ensure_ir_artifact_store(ctx.store), consensus_ref)
    consensus_edges = {(edge.src, edge.dst) for edge in consensus_graph.edges}
    assert consensus_edges == {("X", "M"), ("M", "Y"), ("X", "Y")}

    from polisyos.ir.analytics.causal_ensemble import persist_causal_model_ensemble
    from polisyos.scientist.nodes.builtins.causal.run_causal_ensemble import (
        selected_consensus_matches,
    )

    selected_ensemble = outcome.state.artifacts_index[ARTIFACT_CAUSAL_ENSEMBLE_REF]
    inputs = ctx.store.get_manifest(selected_ensemble).inputs
    (consensus_edge,) = (edge for edge in inputs if edge.role == "consensus_graph_ref")
    selected_graph = consensus_ref.model_copy(
        update={"manifest_profile_sha256": consensus_edge.manifest_profile_sha256}
    )
    assert selected_consensus_matches(ctx, outcome.state, selected_graph, consensus_graph)
    requested = outcome.state.params["causal_ensemble_members"]
    for changed_request in (
        [],
        requested[::-1],
        [requested[1], *requested[1:]],
        [dict(requested[0], explicit_weight=0.1), *requested[1:]],
    ):
        stale = outcome.state.model_copy(deep=True)
        stale.params["causal_ensemble_members"] = changed_request
        assert not selected_consensus_matches(ctx, stale, selected_graph, consensus_graph)
    assert (
        RunCausalEnsembleNode()
        .execute(
            ctx,
            state.model_copy(update={"params": {**state.params, "causal_ensemble_members": []}}),
        )
        .status
        == "fail"
    )
    assert not selected_consensus_matches(ctx, outcome.state, consensus_ref, consensus_graph)
    changed = consensus_graph.model_copy(update={"edges": consensus_graph.edges[:-1]})
    assert not selected_consensus_matches(ctx, outcome.state, selected_graph, changed)

    # Same ensemble bytes and same majority topology, but a different selected parent.
    for suffix in ("scm_ref", "method_result", "method_evidence"):
        (other,) = (edge for edge in inputs if edge.role == f"member_0.{suffix}")
        swapped = [
            other.model_copy(update={"role": edge.role})
            if edge.role == f"member_1.{suffix}"
            else edge
            for edge in inputs
        ]
        mismatch = persist_causal_model_ensemble(
            _ensure_ir_artifact_store(ctx.store), ensemble, inputs=swapped
        )
        assert str(mismatch.artifact_id) == str(selected_ensemble.artifact_id)
        assert mismatch.manifest_profile_sha256 != selected_ensemble.manifest_profile_sha256
        rebound = outcome.state.model_copy(deep=True)
        rebound.artifacts_index[ARTIFACT_CAUSAL_ENSEMBLE_REF] = ArtifactRef.model_validate(
            mismatch.model_dump(mode="json")
        )
        assert not selected_consensus_matches(ctx, rebound, selected_graph, consensus_graph)
    changed_query = outcome.state.model_copy(deep=True)
    changed_query.params["causal_query"]["treatment_value"] = 2.0
    assert not selected_consensus_matches(ctx, changed_query, selected_graph, consensus_graph)
