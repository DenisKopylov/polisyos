from __future__ import annotations

from types import SimpleNamespace

import pytest

from polisyos.core.artifacts import ensure_ir_artifact_store as _ensure_ir_artifact_store
from polisyos.core.artifacts.manifest import ArtifactRef, input_ref_from_artifact_ref
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.foundry.methods.catalog.causal.graph_reconciliation import (
    MAX_RECON_EDGES,
    ComposeSCMFragments,
    ReconcileCausalGraph,
)
from polisyos.foundry.methods.catalog.causal.protocols import (
    FragmentCompositionData,
    GraphReconciliationData,
    LLMStructuralHint,
)
from polisyos.ir.analytics import causal_graph as causal_graph_module
from polisyos.ir.analytics.alignment_certification import (
    AlignmentOverallStatus,
    AlignmentVerificationConfig,
    verify_fragment_alignment,
    verify_fragment_bundle_alignment,
)
from polisyos.ir.analytics.causal_graph import (
    CausalEdge,
    CausalGraphModel,
    EdgeMark,
    EdgeSource,
    GraphType,
    causal_graph_reconciliation_source_matches,
    load_causal_graph_model,
    persist_causal_graph_model,
)
from polisyos.ir.analytics.cross_graph import (
    CompositionPolicy,
    CycleScope,
    CycleType,
    CycleWitness,
    GraphAuditGuarantee,
    InterventionalClosure,
    MarkovSemantics,
    SCMFragment,
    SolverKind,
    UniquenessScope,
)
from polisyos.ir.analytics.latent_bridge_synthesis import (
    LatentBridgeFalsificationTest,
    LatentBridgeFalsificationTestFamily,
    LatentBridgeFalsificationTestStatus,
    LatentBridgeHeldoutMetrics,
    LatentBridgeHypothesis,
    LatentBridgeStatus,
    LatentBridgeSynthesisMode,
    persist_latent_bridge_hypothesis,
)
from polisyos.ir.analytics.literature import (
    LiteratureCausalPrior,
    LiteratureEdgePrior,
    persist_literature_causal_prior,
)
from polisyos.ir.analytics.mgraph import MissingnessKind, build_mgraph
from polisyos.ir.analytics.structural_causal_model import (
    StructuralCausalModelSpec,
    persist_structural_causal_model_spec,
)
from polisyos.ir.artifacts import ArtifactID, InputRef
from polisyos.ir.registry.refs import CausalGraphModelRef, LatentBridgeHypothesisRef
from polisyos.scientist.cross_graph.compiler import (
    _verify_fragment_bundle_alignment_with_governance,
)


def _data_edge(
    src: str,
    dst: str,
    *,
    confidence: float,
    lag: int | None = None,
    metadata: dict | None = None,
) -> CausalEdge:
    return CausalEdge(
        src=src,
        dst=dst,
        lag=lag,
        sources=[EdgeSource.DATA],
        data_confidence=confidence,
        combined_confidence=confidence,
        metadata=metadata or {},
    )


def _graph(
    nodes: list[str], edges: list[CausalEdge], *, graph_type: GraphType = GraphType.DAG
) -> CausalGraphModel:
    return CausalGraphModel(graph_type=graph_type, nodes=nodes, edges=edges)


def _reachable(edges: list[CausalEdge] | tuple[CausalEdge, ...], source: str, target: str) -> bool:
    adjacency: dict[str, set[str]] = {}
    for edge in edges:
        adjacency.setdefault(edge.src, set()).add(edge.dst)
    pending = [source]
    visited: set[str] = set()
    while pending:
        current = pending.pop()
        if current == target:
            return True
        if current in visited:
            continue
        visited.add(current)
        pending.extend(adjacency.get(current, ()))
    return False


def _fragment(
    fragment_id: str,
    *,
    interface_variables: list[str],
    outputs: list[str] | None = None,
    inputs: list[str] | None = None,
    latent_summary: dict[str, str] | None = None,
    definitions: dict[str, str] | None = None,
    units: dict[str, str] | None = None,
    measurement_models: dict[str, str] | None = None,
) -> SCMFragment:
    return SCMFragment(
        fragment_id=fragment_id,
        graph_ref=f"artifact:graph:{fragment_id}",
        semantic_namespace="policy.labor",
        interface_variables=interface_variables,
        exposed_inputs=list(inputs or []),
        exposed_outputs=list(outputs or []),
        latent_summary=dict(latent_summary or {}),
        variable_definitions=dict(definitions or {}),
        variable_units=dict(units or {}),
        measurement_models=dict(measurement_models or {}),
    )


def _persist_latent_bridge_candidate(
    store: FileSystemCAS,
    *,
    pair_key: str,
    human_verified: bool = False,
) -> LatentBridgeHypothesisRef:
    status = LatentBridgeStatus.HUMAN_VERIFIED if human_verified else LatentBridgeStatus.PROPOSED
    return persist_latent_bridge_hypothesis(
        _ensure_ir_artifact_store(store),
        LatentBridgeHypothesis(
            bridge_id=f"latent::bridge::{pair_key}",
            pair_key=pair_key,
            status=status,
            synthesis_mode=LatentBridgeSynthesisMode.MEASUREMENT_MODEL,
            measurement_side_a_refs=["indicator:a:1", "indicator:a:2"],
            measurement_side_b_refs=["indicator:b:1", "indicator:b:2"],
            heldout_metrics=LatentBridgeHeldoutMetrics(
                delta_cv=0.14,
                lower_ci=0.05,
                upper_ci=0.19,
                scoring_rule="loglik",
            ),
            falsification_tests=[
                LatentBridgeFalsificationTest(
                    test_family=LatentBridgeFalsificationTestFamily.CTA,
                    status=LatentBridgeFalsificationTestStatus.PASS,
                    p_value=0.35,
                )
            ],
            metadata={
                "opaque_label_required": True,
                "semantic_interpretation_confidence": "none",
            },
        ),
    )


def _cycle_witness(*, initial_condition_dependent: bool = False) -> CycleWitness:
    return CycleWitness(
        scc_id="feedback_scc",
        solver_kind=SolverKind.LINEAR_SOLVE,
        uniqueness_scope=UniquenessScope.SCC,
        interventional_closure=InterventionalClosure.INTERFACE_ONLY,
        markov_semantics=MarkovSemantics.SIGMA_SEPARATION,
        initial_condition_dependent=initial_condition_dependent,
        existence_conditions=["invertible_linear_block"],
        uniqueness_conditions=["spectral_radius_lt_1"],
        audit_refs=["artifact:witness:feedback"],
    )


def _cyclic_fragment(
    fragment_id: str,
    *,
    interface_variables: list[str],
    outputs: list[str] | None = None,
    inputs: list[str] | None = None,
    definitions: dict[str, str] | None = None,
    units: dict[str, str] | None = None,
    cycle_type: CycleType = CycleType.SIMPLE_CYCLIC,
    cycle_scope: CycleScope = CycleScope.INTERNAL_SCC,
    composition_policy: CompositionPolicy = CompositionPolicy.REQUIRE_HUMAN_REVIEW,
    initial_condition_dependent: bool = False,
) -> SCMFragment:
    return SCMFragment(
        fragment_id=fragment_id,
        graph_ref=f"artifact:graph:{fragment_id}",
        semantic_namespace="policy.labor",
        interface_variables=interface_variables,
        exposed_inputs=list(inputs or []),
        exposed_outputs=list(outputs or []),
        variable_definitions=dict(
            definitions or {name: name.replace("_", " ").title() for name in interface_variables}
        ),
        variable_units=dict(units or {}),
        cycle_type=cycle_type,
        cycle_scope=cycle_scope,
        cycle_witnesses=[_cycle_witness(initial_condition_dependent=initial_condition_dependent)],
        allowed_alignment_types=["exact", "scale_linked"],
        graph_audit_guarantee=GraphAuditGuarantee.SEMANTIC_ONLY,
        composition_policy=composition_policy,
    )


def test_literature_and_data_agreement_increases_combined_confidence() -> None:
    data_graph = _graph(["X", "Y"], [_data_edge("X", "Y", confidence=0.7)])
    prior = LiteratureCausalPrior(
        edges=[LiteratureEdgePrior(src="X", dst="Y", confidence=0.6)],
    )
    payload = GraphReconciliationData(
        data_graph=data_graph, literature_prior=prior, min_edge_confidence=0.0
    )

    result = ReconcileCausalGraph.pure_step(payload, params={})
    edge = next(
        item for item in result["reconciled_graph"].edges if item.src == "X" and item.dst == "Y"
    )

    assert edge.combined_confidence is not None
    assert edge.combined_confidence > 0.7
    assert edge.combined_confidence > 0.6


def test_data_wins_when_direction_conflicts_with_literature() -> None:
    data_graph = _graph(["A", "B"], [_data_edge("A", "B", confidence=0.9)])
    prior = LiteratureCausalPrior(
        edges=[LiteratureEdgePrior(src="B", dst="A", confidence=0.8)],
    )
    payload = GraphReconciliationData(
        data_graph=data_graph, literature_prior=prior, min_edge_confidence=0.0
    )

    result = ReconcileCausalGraph.pure_step(payload, params={})
    pairs = {(edge.src, edge.dst) for edge in result["reconciled_graph"].edges}

    assert ("A", "B") in pairs
    assert ("B", "A") not in pairs


def test_llm_only_hint_is_marked_unsupported_and_capped() -> None:
    data_graph = _graph(["A", "B"], [])
    payload = GraphReconciliationData(
        data_graph=data_graph,
        llm_hints=[LLMStructuralHint(src="A", dst="B", confidence=0.95)],
        min_edge_confidence=0.0,
    )

    result = ReconcileCausalGraph.pure_step(payload, params={})
    edge = next(
        item for item in result["reconciled_graph"].edges if item.src == "A" and item.dst == "B"
    )

    assert edge.unsupported_by_evidence is True
    assert edge.combined_confidence is not None
    assert edge.combined_confidence <= 0.3


def test_simple_cycle_converts_min_confidence_edge_to_lagged_edge() -> None:
    data_graph = _graph(
        ["A", "B", "C"],
        [
            _data_edge("A", "B", confidence=0.9),
            _data_edge("B", "C", confidence=0.8),
            _data_edge("C", "A", confidence=0.2),
        ],
        graph_type=GraphType.ADMG,
    )
    payload = GraphReconciliationData(data_graph=data_graph, min_edge_confidence=0.0)

    result = ReconcileCausalGraph.pure_step(payload, params={})
    edges = result["reconciled_graph"].edges
    lagged = [edge for edge in edges if edge.dst == "A" and edge.lag == 1]

    assert lagged
    assert any(edge.src.startswith("C_t-1") for edge in lagged)


def test_more_than_eight_cycles_triggers_fallback_removal_warning() -> None:
    nodes: list[str] = []
    edges: list[CausalEdge] = []
    for idx in range(9):
        a = f"A{idx}"
        b = f"B{idx}"
        c = f"C{idx}"
        nodes.extend([a, b, c])
        edges.extend(
            [
                _data_edge(a, b, confidence=0.9),
                _data_edge(b, c, confidence=0.8),
                _data_edge(c, a, confidence=0.1),
            ]
        )
    data_graph = _graph(nodes, edges, graph_type=GraphType.ADMG)
    payload = GraphReconciliationData(data_graph=data_graph, min_edge_confidence=0.0)

    result = ReconcileCausalGraph.pure_step(payload, params={})
    warnings = [str(item).lower() for item in result["warnings"]]

    assert any("cycle resolution budget exceeded" in warning for warning in warnings)
    assert any("fallback removal" in warning for warning in warnings)


def test_cycle_budget_removals_preserve_original_edges_and_limit_inference() -> None:
    edges = [
        _data_edge("A", "B", confidence=0.9),
        _data_edge("B", "A", confidence=0.2),
        _data_edge("B", "C", confidence=0.8),
        _data_edge("C", "B", confidence=0.1),
    ]
    payload = GraphReconciliationData(
        data_graph=_graph(["A", "B", "C"], edges, graph_type=GraphType.ADMG),
        min_edge_confidence=0.0,
        max_lag_depth=0,
        max_lagged_edges=0,
        max_cycles_to_resolve=1,
    )

    result = ReconcileCausalGraph.pure_step(payload, params={})
    reversed_result = ReconcileCausalGraph.pure_step(
        payload.model_copy(
            update={
                "data_graph": payload.data_graph.model_copy(update={"edges": list(reversed(edges))})
            }
        ),
        params={},
    )
    lagged_result = ReconcileCausalGraph.pure_step(
        payload.model_copy(
            update={
                "max_lag_depth": 2,
                "max_lagged_edges": 2,
                "max_cycles_to_resolve": 8,
            }
        ),
        params={},
    )

    resolution = result["cycle_resolution"]
    graph = result["reconciled_graph"]
    assert resolution["status"] == "limited"
    assert resolution["budget_exhausted"] is True
    assert resolution["cycle_free"] is True
    assert [item["reason_code"] for item in resolution["removed_edges"]] == [
        "lag_constraints_exhausted",
        "cycle_resolution_budget_exhausted",
    ]
    assert {
        item["edge"]["src"] + "->" + item["edge"]["dst"] for item in resolution["removed_edges"]
    } == {"B->A", "C->B"}
    assert all(item["cycle_size"] == 2 for item in resolution["removed_edges"])
    assert graph.metadata["reconciliation_completeness"] == "limited"
    assert graph.metadata["causal_inference_admissibility"] == "not_established"
    assert result["needs_expert_review"] is True
    assert reversed_result["cycle_resolution"] == resolution
    assert reversed_result["reconciled_graph"].edges == graph.edges

    lagged_resolution = lagged_result["cycle_resolution"]
    lagged_graph = lagged_result["reconciled_graph"]
    assert lagged_resolution["removed_edges"] == []
    assert lagged_resolution["status"] == "limited"
    assert [
        item["source_edge"]["src"] + "->" + item["source_edge"]["dst"]
        for item in lagged_resolution["lagged_edges"]
    ] == ["B->A", "C->B"]
    assert any(edge.src == "B_t-1" and edge.dst == "A" for edge in lagged_graph.edges)
    assert _reachable(payload.data_graph.edges, "B", "A") is True
    assert _reachable(graph.edges, "B", "A") is False
    assert _reachable(lagged_graph.edges, "B", "A") is False
    assert lagged_graph.metadata["causal_inference_admissibility"] == "not_established"


def test_source_reconciliation_match_survives_serialization_and_detects_removed_edge(
    tmp_path,
) -> None:
    store = _ensure_ir_artifact_store(FileSystemCAS(tmp_path))
    source_graph = _graph(
        ["A", "B", "C"],
        [
            _data_edge("A", "B", confidence=0.9),
            _data_edge("B", "C", confidence=0.8),
            _data_edge("C", "A", confidence=0.2),
        ],
        graph_type=GraphType.ADMG,
    )
    source_ref = persist_causal_graph_model(store, source_graph, return_selected_profile=True)
    source_input = input_ref_from_artifact_ref(
        ArtifactRef.model_validate(source_ref.model_dump(mode="json")),
        role="data_graph",
    )

    incomplete = CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=["A", "B", "C"],
        edges=[
            _data_edge("A", "B", confidence=0.9),
            _data_edge("B", "C", confidence=0.8),
        ],
    )
    serialized_incomplete = CausalGraphModel.model_validate(incomplete.model_dump(mode="json"))
    incomplete_ref = persist_causal_graph_model(
        store,
        serialized_incomplete,
        inputs=[source_input],
        return_selected_profile=True,
    )
    loaded_incomplete = load_causal_graph_model(store, incomplete_ref)

    assert loaded_incomplete.metadata == {}
    assert loaded_incomplete.discovery_method == ""
    assert not causal_graph_reconciliation_source_matches(
        store,
        incomplete_ref,
        loaded_incomplete,
    )

    positive_source = _graph(
        ["X", "Y"],
        [_data_edge("X", "Y", confidence=0.9)],
        graph_type=GraphType.DAG,
    )
    unbound_ref = persist_causal_graph_model(
        store,
        positive_source,
        return_selected_profile=True,
    )
    assert not causal_graph_reconciliation_source_matches(store, unbound_ref, positive_source)
    positive_source_ref = persist_causal_graph_model(
        store,
        positive_source,
        return_selected_profile=True,
    )
    positive_source_input = input_ref_from_artifact_ref(
        ArtifactRef.model_validate(positive_source_ref.model_dump(mode="json")),
        role="data_graph",
    )
    complete = CausalGraphModel.model_validate(positive_source.model_dump(mode="json")).model_copy(
        update={
            "metadata": {},
            "edges": [edge.model_copy(update={"metadata": {}}) for edge in positive_source.edges],
        }
    )
    serialized_complete = CausalGraphModel.model_validate(complete.model_dump(mode="json"))
    complete_ref = persist_causal_graph_model(
        store,
        serialized_complete,
        inputs=[positive_source_input],
        return_selected_profile=True,
    )
    loaded_complete = load_causal_graph_model(store, complete_ref)

    assert loaded_complete.metadata == {}
    assert causal_graph_reconciliation_source_matches(store, complete_ref, loaded_complete)


def test_source_reconciliation_requires_exact_selected_scm_parent_for_embedded_graph(
    tmp_path,
) -> None:
    store = _ensure_ir_artifact_store(FileSystemCAS(tmp_path))
    source_graph = _graph(["A", "B"], [], graph_type=GraphType.DAG).model_copy(
        update={"discovery_method": "pc"}
    )
    scm_ref = persist_structural_causal_model_spec(
        store,
        StructuralCausalModelSpec(
            graph=source_graph,
            fit_method="manual",
        ),
    )
    scm_input = input_ref_from_artifact_ref(
        ArtifactRef.model_validate(scm_ref.model_dump(mode="json")),
        role="member_0.scm",
    )

    exact_graph = CausalGraphModel.model_validate(source_graph.model_dump(mode="json"))
    exact_ref = persist_causal_graph_model(
        store,
        exact_graph,
        inputs=[scm_input],
        return_selected_profile=True,
    )
    assert causal_graph_reconciliation_source_matches(store, exact_ref, exact_graph)

    unbound_ref = persist_causal_graph_model(
        store,
        exact_graph,
        return_selected_profile=True,
    )
    assert not causal_graph_reconciliation_source_matches(store, unbound_ref, exact_graph)

    unselected_scm_input = InputRef(artifact_id=scm_ref.artifact_id, role="member_0.scm")
    unselected_ref = persist_causal_graph_model(
        store,
        exact_graph,
        inputs=[unselected_scm_input],
        return_selected_profile=True,
    )
    assert not causal_graph_reconciliation_source_matches(store, unselected_ref, exact_graph)

    changed_profile_input = InputRef(
        artifact_id=scm_ref.artifact_id,
        role="member_0.scm",
        manifest_profile_sha256=f"sha256:{'0' * 64}",
    )
    changed_profile_graph_ref = persist_causal_graph_model(
        store,
        exact_graph,
        inputs=[changed_profile_input],
        return_selected_profile=True,
    )
    assert not causal_graph_reconciliation_source_matches(
        store, changed_profile_graph_ref, exact_graph
    )

    substituted_graph = _graph(
        ["A", "B"],
        [CausalEdge(src="B", dst="A")],
        graph_type=GraphType.DAG,
    )
    substituted_ref = persist_causal_graph_model(
        store,
        substituted_graph,
        inputs=[scm_input],
        return_selected_profile=True,
    )
    assert not causal_graph_reconciliation_source_matches(store, substituted_ref, substituted_graph)

    generated_scm = StructuralCausalModelSpec(
        graph=source_graph.model_copy(update={"discovery_method": "ensemble_consensus"}),
        fit_method="manual",
    )
    generated_scm_ref = persist_structural_causal_model_spec(store, generated_scm)
    generated_input = input_ref_from_artifact_ref(
        ArtifactRef.model_validate(generated_scm_ref.model_dump(mode="json")),
        role="member_0.scm",
    )
    generated_graph = CausalGraphModel.model_validate(generated_scm.graph.model_dump(mode="json"))
    generated_ref = persist_causal_graph_model(
        store,
        generated_graph,
        inputs=[generated_input],
        return_selected_profile=True,
    )
    assert not causal_graph_reconciliation_source_matches(store, generated_ref, generated_graph)


def test_source_reconciliation_canonicalizes_endpoint_marks_without_reversing_meaning(
    tmp_path,
) -> None:
    store = _ensure_ir_artifact_store(FileSystemCAS(tmp_path))
    source_edge = CausalEdge(
        src="B",
        dst="A",
        mark_src=EdgeMark.ARROW,
        mark_dst=EdgeMark.CIRCLE,
        sources=[EdgeSource.DATA],
    )
    source_graph = _graph(["A", "B"], [source_edge], graph_type=GraphType.PAG)
    source_ref = persist_causal_graph_model(store, source_graph, return_selected_profile=True)
    source_input = input_ref_from_artifact_ref(
        ArtifactRef.model_validate(source_ref.model_dump(mode="json")),
        role="data_graph",
    )

    equivalent_edge = source_edge.model_copy(
        update={
            "src": "A",
            "dst": "B",
            "mark_src": EdgeMark.CIRCLE,
            "mark_dst": EdgeMark.ARROW,
        }
    )
    equivalent_graph = _graph(["A", "B"], [equivalent_edge], graph_type=GraphType.PAG)
    equivalent_ref = persist_causal_graph_model(
        store,
        equivalent_graph,
        inputs=[source_input],
        return_selected_profile=True,
    )
    assert causal_graph_reconciliation_source_matches(store, equivalent_ref, equivalent_graph)

    opposite_edge = source_edge.model_copy(
        update={"mark_src": EdgeMark.CIRCLE, "mark_dst": EdgeMark.ARROW}
    )
    opposite_graph = _graph(["A", "B"], [opposite_edge], graph_type=GraphType.PAG)
    opposite_ref = persist_causal_graph_model(
        store,
        opposite_graph,
        inputs=[source_input],
        return_selected_profile=True,
    )
    assert not causal_graph_reconciliation_source_matches(store, opposite_ref, opposite_graph)


def test_source_reconciliation_lineage_depth_is_iterative_and_rejects_cycles(monkeypatch) -> None:
    graph = _graph(["A", "B"], [])
    depth = 1_100
    refs = [
        CausalGraphModelRef(
            artifact_id=ArtifactID(f"sha256:{index:064x}"),
            manifest_profile_sha256=f"sha256:{index + depth:064x}",
        )
        for index in range(depth)
    ]
    manifests: dict[tuple[str, str | None], SimpleNamespace] = {}
    for index, ref in enumerate(refs):
        inputs = (
            [
                InputRef(
                    artifact_id=refs[index + 1].artifact_id,
                    role="data_graph",
                    manifest_profile_sha256=refs[index + 1].manifest_profile_sha256,
                )
            ]
            if index + 1 < depth
            else []
        )
        manifests[(str(ref.artifact_id), ref.manifest_profile_sha256)] = SimpleNamespace(
            kind="ir.causal_graph_model",
            inputs=inputs,
        )

    class FakeStore:
        def get_manifest(self, ref: CausalGraphModelRef) -> SimpleNamespace:
            return manifests[(str(ref.artifact_id), ref.manifest_profile_sha256)]

    monkeypatch.setattr(causal_graph_module, "load_causal_graph_model", lambda _store, _ref: graph)
    store = FakeStore()

    assert causal_graph_reconciliation_source_matches(store, refs[0], graph)

    manifests[(str(refs[-1].artifact_id), refs[-1].manifest_profile_sha256)].inputs = [
        InputRef(
            artifact_id=refs[0].artifact_id,
            role="data_graph",
            manifest_profile_sha256=refs[0].manifest_profile_sha256,
        )
    ]
    assert not causal_graph_reconciliation_source_matches(store, refs[0], graph)


def test_source_reconciliation_added_literature_edge_requires_exact_prior_and_citations(
    tmp_path,
) -> None:
    store = _ensure_ir_artifact_store(FileSystemCAS(tmp_path))
    source_graph = _graph(["A", "B", "C", "D"], [_data_edge("A", "B", confidence=0.8)])
    source_ref = persist_causal_graph_model(store, source_graph, return_selected_profile=True)
    source_input = input_ref_from_artifact_ref(
        ArtifactRef.model_validate(source_ref.model_dump(mode="json")),
        role="data_graph",
    )
    prior = LiteratureCausalPrior(
        edges=[
            LiteratureEdgePrior(
                src="C",
                dst="D",
                confidence=0.65,
                article_refs=["article:study-17", "article:study-29"],
            )
        ]
    )
    prior_ref = persist_literature_causal_prior(store, prior)
    prior_input = input_ref_from_artifact_ref(
        ArtifactRef.model_validate(prior_ref.model_dump(mode="json")),
        role="literature_prior",
    )

    def persist_output(
        evidence_refs: list[str],
        *,
        include_prior: bool = True,
        selected_prior_ref=prior_ref,
    ) -> tuple[CausalGraphModelRef, CausalGraphModel]:
        added_edge = CausalEdge(
            src="C",
            dst="D",
            sources=[EdgeSource.LITERATURE],
            literature_confidence=0.65,
            combined_confidence=0.65,
            evidence_refs=evidence_refs,
        )
        output_graph = CausalGraphModel(
            graph_type=GraphType.DAG,
            nodes=["A", "B", "C", "D"],
            edges=[*source_graph.edges, added_edge],
            discovery_method="reconciled_prior_graph",
        )
        inputs = [source_input]
        if include_prior:
            selected_prior_input = input_ref_from_artifact_ref(
                ArtifactRef.model_validate(selected_prior_ref.model_dump(mode="json")),
                role="literature_prior",
            )
            inputs.append(selected_prior_input)
        selected_ref = persist_causal_graph_model(
            store,
            output_graph,
            inputs=inputs,
            return_selected_profile=True,
        )
        return selected_ref, output_graph

    exact_ref, exact_graph = persist_output(["article:study-17", "article:study-29"])
    assert causal_graph_reconciliation_source_matches(store, exact_ref, exact_graph)

    missing_prior_ref, missing_prior_graph = persist_output(
        ["article:study-17", "article:study-29"], include_prior=False
    )
    assert not causal_graph_reconciliation_source_matches(
        store, missing_prior_ref, missing_prior_graph
    )

    unrelated_prior_ref = persist_literature_causal_prior(
        store,
        LiteratureCausalPrior(
            edges=[
                LiteratureEdgePrior(
                    src="C",
                    dst="A",
                    confidence=0.65,
                    article_refs=["article:study-17", "article:study-29"],
                )
            ]
        ),
    )
    unrelated_ref, unrelated_graph = persist_output(
        ["article:study-17", "article:study-29"], selected_prior_ref=unrelated_prior_ref
    )
    assert not causal_graph_reconciliation_source_matches(store, unrelated_ref, unrelated_graph)

    missing_citation_ref, missing_citation_graph = persist_output([])
    assert not causal_graph_reconciliation_source_matches(
        store, missing_citation_ref, missing_citation_graph
    )

    unrelated_citation_ref, unrelated_citation_graph = persist_output(["article:unrelated"])
    assert not causal_graph_reconciliation_source_matches(
        store, unrelated_citation_ref, unrelated_citation_graph
    )


def test_reconciliation_does_not_promote_an_inherited_limited_graph() -> None:
    source_graph = _graph(["A", "B"], [_data_edge("A", "B", confidence=0.9)]).model_copy(
        update={
            "metadata": {
                "reconciliation_completeness": "limited",
                "causal_inference_admissibility": "not_established",
                "reconciliation_warnings": [],
                "cycle_resolution": {
                    "schema_version": "policyos.causal.cycle_resolution.v1",
                    "status": "limited",
                    "evidence_complete": False,
                    "budget_exhausted": True,
                    "cycle_free": True,
                    "limits": {"max_cycles_to_resolve": 1},
                    "removed_edges": [{"reason_code": "cycle_resolution_budget_exhausted"}],
                    "lagged_edges": [],
                },
            }
        }
    )

    result = ReconcileCausalGraph.pure_step(
        GraphReconciliationData(data_graph=source_graph), params={}
    )

    assert result["cycle_resolution"]["local_evidence_complete"] is True
    assert result["cycle_resolution"]["inherited_reconciliation_limited"] is True
    assert result["cycle_resolution"]["evidence_complete"] is False
    assert result["reconciled_graph"].metadata["reconciliation_completeness"] == "limited"
    assert (
        result["reconciled_graph"].metadata["causal_inference_admissibility"] == "not_established"
    )


def test_legacy_cycle_lag_metadata_marks_graph_limited_without_warning() -> None:
    graph = _graph(
        ["A_t-1", "B"],
        [
            CausalEdge(
                src="A_t-1",
                dst="B",
                lag=1,
                metadata={"cycle_resolved_via_lag": True},
            )
        ],
    )

    assert graph.reconciliation_is_limited() is True


def test_cycle_edge_with_lag_depth_limit_is_removed() -> None:
    data_graph = _graph(
        ["A", "B", "C"],
        [
            _data_edge("A", "B", confidence=0.9),
            _data_edge("B", "C", confidence=0.8),
            _data_edge("C", "A", confidence=0.1, lag=2),
        ],
        graph_type=GraphType.ADMG,
    )
    payload = GraphReconciliationData(
        data_graph=data_graph,
        min_edge_confidence=0.0,
        max_lag_depth=2,
    )

    # A supplied compact temporal relation cannot be removed to admit a static DAG.
    with pytest.raises(ValueError, match="Unsupported static ADMG profile.*lag=2"):
        ReconcileCausalGraph.pure_step(payload, params={})


def test_triangle_conflict_produces_positive_cyclic_inconsistency_norm() -> None:
    data_graph = _graph(
        ["A", "B", "C"],
        [
            _data_edge("A", "B", confidence=0.8),
            _data_edge("B", "C", confidence=0.9),
            _data_edge("A", "C", confidence=0.2),
        ],
    )
    payload = GraphReconciliationData(data_graph=data_graph, min_edge_confidence=0.0)

    result = ReconcileCausalGraph.pure_step(payload, params={})
    diagnostics = result["diagnostics"]

    assert diagnostics.cyclic_inconsistency_norm > 0.0


def test_irreducible_conflict_triggers_expert_review_flag() -> None:
    data_graph = _graph(["A", "B"], [_data_edge("A", "B", confidence=0.9)])
    payload = GraphReconciliationData(
        data_graph=data_graph,
        llm_hints=[LLMStructuralHint(src="B", dst="A", confidence=0.9)],
        min_edge_confidence=0.0,
    )

    result = ReconcileCausalGraph.pure_step(payload, params={})

    assert result["diagnostics"].irreducible_conflict_norm > 0.5
    assert result["needs_expert_review"] is True
    assert result["reconciled_graph"].metadata["needs_expert_review"] is True


def test_diagnostics_truncated_when_hard_limits_exceeded() -> None:
    nodes = [f"N{i}" for i in range(MAX_RECON_EDGES + 3)]
    edges = [
        _data_edge(nodes[idx], nodes[idx + 1], confidence=0.55)
        for idx in range(MAX_RECON_EDGES + 2)
    ]
    data_graph = _graph(nodes, edges, graph_type=GraphType.ADMG)
    payload = GraphReconciliationData(data_graph=data_graph, min_edge_confidence=0.0)

    result = ReconcileCausalGraph.pure_step(payload, params={})
    diagnostics = result["diagnostics"]

    assert diagnostics.diagnostics_truncated is True
    assert diagnostics.truncation_reason is not None


@pytest.mark.parametrize("graph_type", [GraphType.CPDAG, GraphType.PAG, GraphType.MGRAPH])
def test_compose_scm_fragments_refuses_other_semantic_profiles(graph_type) -> None:
    """Resolved arrows do not authorize a different fragment graph family."""
    fragments = [_fragment(name, interface_variables=["X"]) for name in ("a", "b")]
    report, mapping = verify_fragment_bundle_alignment(fragments)
    payload = FragmentCompositionData(
        fragments=fragments,
        fragment_graphs={
            "a": _graph(["X", "Y"], [_data_edge("X", "Y", confidence=0.9)]),
            "b": _graph(["X", "Z"], [_data_edge("X", "Z", confidence=0.9)]),
        },
        alignment_report=report,
        interface_mapping=mapping,
    )
    # DTO construction already rejects unsupported types. Public model_copy
    # does not validate updates; a typed instance cannot bypass runtime intake.
    payload = payload.model_copy(
        update={
            "fragment_graphs": {
                **payload.fragment_graphs,
                "a": _graph(
                    ["X", "Y"], [_data_edge("X", "Y", confidence=0.9)], graph_type=graph_type
                ),
            }
        }
    )
    with pytest.raises(ValueError, match="Unsupported graph reconciliation profile"):
        ComposeSCMFragments.pure_step(payload, params={})


def test_compose_scm_fragments_refuses_retagged_known_profile() -> None:
    """Fragment composition shares the prior/Node profile-consistency boundary."""
    fragments = [_fragment(name, interface_variables=["X"]) for name in ("a", "b")]
    report, mapping = verify_fragment_bundle_alignment(fragments)
    value = build_mgraph(
        substantive_vars=["X", "Y"],
        directed_edges=[("X", "Y")],
        missingness_map={"X": MissingnessKind.MCAR},
    ).model_dump(mode="json")
    value["graph_type"] = "dag"
    # The actual DTO accepts declared DAG with this known conflicting contract.
    payload = FragmentCompositionData(
        fragments=fragments,
        fragment_graphs={
            "a": CausalGraphModel.model_validate(value),
            "b": _graph(["X", "Z"], [_data_edge("X", "Z", confidence=0.9)]),
        },
        alignment_report=report,
        interface_mapping=mapping,
    )
    with pytest.raises(ValueError, match="contradicts reserved MGraph metadata"):
        ComposeSCMFragments.pure_step(payload, params={})


def test_compose_scm_fragments_preserves_exact_observed_interface() -> None:
    fragment_a = _fragment(
        "a",
        interface_variables=["employment_rate"],
        outputs=["employment_rate"],
        definitions={"employment_rate": "Employment rate"},
        units={"employment_rate": "percent"},
    )
    fragment_b = _fragment(
        "b",
        interface_variables=["employment_rate"],
        inputs=["employment_rate"],
        definitions={"employment_rate": "Employment rate"},
        units={"employment_rate": "percent"},
    )
    report, mapping = verify_fragment_alignment(fragment_a, fragment_b)

    result = ComposeSCMFragments.pure_step(
        FragmentCompositionData(
            fragments=[fragment_a, fragment_b],
            fragment_graphs={
                "a": _graph(
                    ["employment_rate", "tax"],
                    [_data_edge("tax", "employment_rate", confidence=0.8)],
                ),
                "b": _graph(
                    ["employment_rate", "wages"],
                    [_data_edge("employment_rate", "wages", confidence=0.7)],
                ),
            },
            alignment_report=report,
            interface_mapping=mapping,
            source_fragment_refs={"a": "artifact:fragment:a", "b": "artifact:fragment:b"},
            source_fragment_graph_refs={"a": "artifact:graph:a", "b": "artifact:graph:b"},
            metadata={
                "alignment_report_ref": "artifact:alignment:1",
                "interface_mapping_ref": "artifact:mapping:1",
            },
        ),
        params={},
    )

    assert result["composition_certificate"].status == "preserved"
    assert result["composition_certificate"].structure_status == "valid"
    assert result["composition_certificate"].review_status == "clear"
    assert result["needs_expert_review"] is False
    assert result["composition_certificate"].checked_queries == {}
    assert result["composition_certificate"].source_fragment_refs == {
        "a": "artifact:fragment:a",
        "b": "artifact:fragment:b",
    }
    assert result["composition_certificate"].source_fragment_graph_refs == {
        "a": "artifact:graph:a",
        "b": "artifact:graph:b",
    }
    assert result["composed_graph"] is not None
    assert any(
        node.startswith("stitched::employment_rate") for node in result["composed_graph"].nodes
    )

    metadata = result["composition_certificate"].metadata
    assert metadata["completeness_scope"] == "exact_observed_dag_adjustment_v1"
    assert metadata["completeness_basis"] == [
        "structured_cospan_composition",
        "dag_adjustment_complete",
    ]
    assert metadata["non_completeness_reason"] is None


def test_compose_scm_fragments_keeps_limited_source_from_becoming_inference_ready() -> None:
    fragment_a = _fragment(
        "a",
        interface_variables=["X"],
        outputs=["X"],
        definitions={"X": "X"},
        units={"X": "count"},
    )
    fragment_b = _fragment(
        "b",
        interface_variables=["X"],
        inputs=["X"],
        definitions={"X": "X"},
        units={"X": "count"},
    )
    fragments = [fragment_a, fragment_b]
    report, mapping = verify_fragment_alignment(fragment_a, fragment_b)
    source_a = _graph(["X", "Y"], [_data_edge("X", "Y", confidence=0.9)])
    source_b = _graph(["X", "Z"], [_data_edge("X", "Z", confidence=0.8)])
    baseline = ComposeSCMFragments.pure_step(
        FragmentCompositionData(
            fragments=fragments,
            fragment_graphs={"a": source_a, "b": source_b},
            alignment_report=report,
            interface_mapping=mapping,
        ),
        params={},
    )
    assert baseline["composition_certificate"].status == "preserved"

    limited_source = _graph(["X", "Y"], [_data_edge("X", "Y", confidence=0.9)]).model_copy(
        update={
            "metadata": {
                "reconciliation_completeness": "limited",
                "causal_inference_admissibility": "not_established",
                "reconciliation_warnings": [],
                "cycle_resolution": {
                    "schema_version": "policyos.causal.cycle_resolution.v1",
                    "status": "limited",
                    "evidence_complete": False,
                    "budget_exhausted": True,
                    "cycle_free": True,
                    "limits": {"max_cycles_to_resolve": 1},
                    "removed_edges": [{"reason_code": "cycle_resolution_budget_exhausted"}],
                    "lagged_edges": [],
                },
            }
        }
    )

    result = ComposeSCMFragments.pure_step(
        FragmentCompositionData(
            fragments=fragments,
            fragment_graphs={
                "a": limited_source,
                "b": source_b,
            },
            alignment_report=report,
            interface_mapping=mapping,
        ),
        params={},
    )

    assert result["composition_certificate"].status == "deferred"
    assert result["needs_expert_review"] is True
    assert result["composed_graph"] is not None
    assert result["composed_graph"].metadata[
        "source_graph_reconciliation_limited_fragment_ids"
    ] == ["a"]
    assert result["composed_graph"].metadata["reconciliation_completeness"] == "limited"
    assert result["composed_graph"].reconciliation_is_limited() is True


def test_compose_scm_fragments_defers_when_cycle_contract_requires_review() -> None:
    fragment_a = _fragment(
        "macro",
        interface_variables=["employment_rate"],
        outputs=["employment_rate"],
        definitions={"employment_rate": "Employment rate"},
        units={"employment_rate": "percent"},
    )
    fragment_b = _cyclic_fragment(
        "feedback",
        interface_variables=["employment_rate"],
        inputs=["employment_rate"],
        definitions={"employment_rate": "Employment rate"},
        units={"employment_rate": "percent"},
        composition_policy=CompositionPolicy.REQUIRE_HUMAN_REVIEW,
    )
    report, mapping = verify_fragment_bundle_alignment([fragment_a, fragment_b])

    result = ComposeSCMFragments.pure_step(
        FragmentCompositionData(
            fragments=[fragment_a, fragment_b],
            fragment_graphs={
                "macro": _graph(
                    ["employment_rate", "wages"],
                    [_data_edge("employment_rate", "wages", confidence=0.9)],
                ),
                "feedback": _graph(
                    ["employment_rate", "training_slots"],
                    [_data_edge("employment_rate", "training_slots", confidence=0.8)],
                ),
            },
            alignment_report=report,
            interface_mapping=mapping,
            metadata={
                "alignment_report_ref": "artifact:alignment:cycle-review",
                "interface_mapping_ref": "artifact:mapping:cycle-review",
            },
        ),
        params={},
    )

    certificate = result["composition_certificate"]

    assert certificate.review_status == "pending_review"
    assert certificate.status == "deferred"
    assert any(
        contract["fragment_id"] == "feedback" and contract["cycle_type"] == "simple_cyclic"
        for contract in certificate.metadata["cycle_contracts"]
    )


def test_compose_scm_fragments_blocks_research_only_cycle_contracts() -> None:
    fragment_a = _fragment(
        "macro",
        interface_variables=["employment_rate"],
        outputs=["employment_rate"],
        definitions={"employment_rate": "Employment rate"},
        units={"employment_rate": "percent"},
    )
    fragment_b = _cyclic_fragment(
        "feedback",
        interface_variables=["employment_rate"],
        inputs=["employment_rate"],
        definitions={"employment_rate": "Employment rate"},
        units={"employment_rate": "percent"},
        cycle_type=CycleType.DSCM_SEMANTICS,
        composition_policy=CompositionPolicy.REQUIRE_HUMAN_REVIEW,
    )
    report, mapping = verify_fragment_bundle_alignment([fragment_a, fragment_b])

    result = ComposeSCMFragments.pure_step(
        FragmentCompositionData(
            fragments=[fragment_a, fragment_b],
            fragment_graphs={
                "macro": _graph(
                    ["employment_rate", "wages"],
                    [_data_edge("employment_rate", "wages", confidence=0.9)],
                ),
                "feedback": _graph(
                    ["employment_rate", "training_slots"],
                    [_data_edge("employment_rate", "training_slots", confidence=0.8)],
                ),
            },
            alignment_report=report,
            interface_mapping=mapping,
            metadata={
                "alignment_report_ref": "artifact:alignment:cycle-block",
                "interface_mapping_ref": "artifact:mapping:cycle-block",
            },
        ),
        params={},
    )

    assert result["composition_certificate"].status == "broken"
    assert any(
        "research-only cycle semantics dscm_semantics" in reason
        for reason in result["blocking_reasons"]
    )


def test_compose_scm_fragments_allows_supported_internal_cyclic_scc() -> None:
    fragment_a = _fragment(
        "macro",
        interface_variables=["employment_rate"],
        outputs=["employment_rate"],
        definitions={"employment_rate": "Employment rate"},
        units={"employment_rate": "percent"},
    )
    fragment_b = _cyclic_fragment(
        "feedback",
        interface_variables=["employment_rate"],
        inputs=["employment_rate"],
        definitions={"employment_rate": "Employment rate"},
        units={"employment_rate": "percent"},
        composition_policy=CompositionPolicy.ALLOW,
    )
    report, mapping = verify_fragment_bundle_alignment([fragment_a, fragment_b])

    result = ComposeSCMFragments.pure_step(
        FragmentCompositionData(
            fragments=[fragment_a, fragment_b],
            fragment_graphs={
                "macro": _graph(
                    ["tax", "employment_rate"],
                    [_data_edge("tax", "employment_rate", confidence=0.9)],
                ),
                "feedback": _graph(
                    ["employment_rate", "wage_pressure"],
                    [
                        _data_edge("employment_rate", "wage_pressure", confidence=0.8),
                        _data_edge("wage_pressure", "employment_rate", confidence=0.8),
                    ],
                    graph_type=GraphType.ADMG,
                ),
            },
            alignment_report=report,
            interface_mapping=mapping,
            metadata={
                "alignment_report_ref": "artifact:alignment:cycle-allow",
                "interface_mapping_ref": "artifact:mapping:cycle-allow",
            },
        ),
        params={},
    )

    certificate = result["composition_certificate"]

    assert certificate.status == "preserved"
    assert certificate.structure_status == "valid"
    assert certificate.review_status == "clear"
    assert result["composed_graph"] is not None
    assert result["composed_graph"].graph_type is GraphType.ADMG
    assert result["composed_graph"].metadata["cycle_semantics_mode"] == "sigma_separation"
    assert result["composed_graph"].metadata["directed_cycle_present"] is True
    assert certificate.metadata["cross_fragment_cycle_components"] == []
    assert not any("directed cycle" in reason.lower() for reason in result["blocking_reasons"])


def test_compose_scm_fragments_blocks_cross_fragment_cyclic_scc() -> None:
    fragment_a = _cyclic_fragment(
        "macro_feedback",
        interface_variables=["employment_rate", "inflation"],
        inputs=["employment_rate", "inflation"],
        definitions={
            "employment_rate": "Employment rate",
            "inflation": "Inflation rate",
        },
        units={"employment_rate": "percent", "inflation": "percent"},
        composition_policy=CompositionPolicy.ALLOW,
    )
    fragment_b = _cyclic_fragment(
        "wage_feedback",
        interface_variables=["employment_rate", "inflation"],
        inputs=["employment_rate", "inflation"],
        definitions={
            "employment_rate": "Employment rate",
            "inflation": "Inflation rate",
        },
        units={"employment_rate": "percent", "inflation": "percent"},
        composition_policy=CompositionPolicy.ALLOW,
    )
    report, mapping = verify_fragment_bundle_alignment([fragment_a, fragment_b])

    result = ComposeSCMFragments.pure_step(
        FragmentCompositionData(
            fragments=[fragment_a, fragment_b],
            fragment_graphs={
                "macro_feedback": _graph(
                    ["employment_rate", "inflation"],
                    [_data_edge("inflation", "employment_rate", confidence=0.8)],
                    graph_type=GraphType.ADMG,
                ),
                "wage_feedback": _graph(
                    ["employment_rate", "inflation"],
                    [_data_edge("employment_rate", "inflation", confidence=0.8)],
                    graph_type=GraphType.ADMG,
                ),
            },
            alignment_report=report,
            interface_mapping=mapping,
            metadata={
                "alignment_report_ref": "artifact:alignment:cross-cycle",
                "interface_mapping_ref": "artifact:mapping:cross-cycle",
            },
        ),
        params={},
    )

    assert result["composition_certificate"].status == "broken"
    assert result["composed_graph"] is not None
    assert any("disconnected" in reason.lower() for reason in result["blocking_reasons"])
    assert {card.failure_type for card in result["failure_cards"]} >= {
        "fragment_topology_disconnected",
        "completeness_scope_cyclic",
        "completeness_scope_non_dag",
    }


def test_compose_scm_fragments_promotes_output_to_admg_when_any_fragment_is_admg() -> None:
    fragment_a = _fragment(
        "a", interface_variables=["employment_rate"], outputs=["employment_rate"]
    )
    fragment_b = _fragment("b", interface_variables=["employment_rate"], inputs=["employment_rate"])
    report, mapping = verify_fragment_alignment(fragment_a, fragment_b)

    result = ComposeSCMFragments.pure_step(
        FragmentCompositionData(
            fragments=[fragment_a, fragment_b],
            fragment_graphs={
                "a": _graph(
                    ["employment_rate", "tax"],
                    [_data_edge("tax", "employment_rate", confidence=0.8)],
                ),
                "b": _graph(
                    ["employment_rate", "latent_u"],
                    [
                        CausalEdge(
                            src="employment_rate",
                            dst="latent_u",
                            mark_src=EdgeMark.ARROW,
                            mark_dst=EdgeMark.ARROW,
                            sources=[EdgeSource.DATA],
                            combined_confidence=0.6,
                        )
                    ],
                    graph_type=GraphType.ADMG,
                ),
            },
            alignment_report=report,
            interface_mapping=mapping,
            metadata={
                "alignment_report_ref": "artifact:alignment:2",
                "interface_mapping_ref": "artifact:mapping:2",
            },
        ),
        params={},
    )

    assert result["composed_graph"] is not None
    assert result["composed_graph"].graph_type is GraphType.ADMG


def test_compose_scm_fragments_allows_asymmetric_output_input_stitch() -> None:
    fragment_a = _fragment(
        "a",
        interface_variables=["employment_rate"],
        outputs=["employment_rate"],
        definitions={"employment_rate": "Employment rate"},
        units={"employment_rate": "percent"},
    )
    fragment_b = _fragment(
        "b",
        interface_variables=["employment_rate", "wages"],
        inputs=["employment_rate"],
        outputs=["wages"],
        definitions={
            "employment_rate": "Employment rate",
            "wages": "Average wage level",
        },
        units={"employment_rate": "percent", "wages": "usd_per_month"},
    )
    report, mapping = verify_fragment_alignment(fragment_a, fragment_b)

    assert report.overall_status is AlignmentOverallStatus.ALIGNED
    assert report.incompatible_pairs == []
    assert report.metadata["boundary_interface_variables"] == {"a": [], "b": ["wages"]}

    result = ComposeSCMFragments.pure_step(
        FragmentCompositionData(
            fragments=[fragment_a, fragment_b],
            fragment_graphs={
                "a": _graph(
                    ["employment_rate", "tax"],
                    [_data_edge("tax", "employment_rate", confidence=0.8)],
                ),
                "b": _graph(
                    ["employment_rate", "wages"],
                    [_data_edge("employment_rate", "wages", confidence=0.7)],
                ),
            },
            alignment_report=report,
            interface_mapping=mapping,
            metadata={
                "alignment_report_ref": "artifact:alignment:asym",
                "interface_mapping_ref": "artifact:mapping:asym",
            },
        ),
        params={},
    )

    assert result["composition_certificate"].status == "preserved"
    assert result["composition_certificate"].structure_status == "valid"
    assert result["composition_certificate"].review_status == "clear"
    assert result["blocking_reasons"] == []
    assert result["failure_cards"] == []


def test_compose_scm_fragments_allows_chain_topology() -> None:
    fragments = [
        _fragment(
            "a",
            interface_variables=["employment_rate"],
            outputs=["employment_rate"],
            definitions={"employment_rate": "Employment rate"},
            units={"employment_rate": "percent"},
        ),
        _fragment(
            "b",
            interface_variables=["employment_rate", "wages"],
            inputs=["employment_rate"],
            outputs=["wages"],
            definitions={"employment_rate": "Employment rate", "wages": "Average wage level"},
            units={"employment_rate": "percent", "wages": "usd_per_month"},
        ),
        _fragment(
            "c",
            interface_variables=["wages"],
            inputs=["wages"],
            definitions={"wages": "Average wage level"},
            units={"wages": "usd_per_month"},
        ),
    ]
    report, mapping = verify_fragment_bundle_alignment(fragments)

    result = ComposeSCMFragments.pure_step(
        FragmentCompositionData(
            fragments=fragments,
            fragment_graphs={
                "a": _graph(
                    ["tax", "employment_rate"],
                    [_data_edge("tax", "employment_rate", confidence=0.8)],
                ),
                "b": _graph(
                    ["employment_rate", "wages"],
                    [_data_edge("employment_rate", "wages", confidence=0.7)],
                ),
                "c": _graph(
                    ["wages", "consumption"], [_data_edge("wages", "consumption", confidence=0.7)]
                ),
            },
            alignment_report=report,
            interface_mapping=mapping,
            metadata={
                "alignment_report_ref": "artifact:alignment:chain",
                "interface_mapping_ref": "artifact:mapping:chain",
            },
        ),
        params={},
    )

    assert report.metadata["selected_stitch_pairs"] == [["a", "b"], ["b", "c"]]
    assert result["composition_certificate"].status == "preserved"
    assert result["composition_certificate"].structure_status == "valid"
    assert result["composition_certificate"].review_status == "clear"
    assert result["blocking_reasons"] == []


def test_compose_scm_fragments_rejects_disconnected_fragment_topology() -> None:
    fragments = [
        _fragment(
            "a",
            interface_variables=["employment_rate"],
            outputs=["employment_rate"],
            definitions={"employment_rate": "Employment rate"},
            units={"employment_rate": "percent"},
        ),
        _fragment(
            "b",
            interface_variables=["employment_rate"],
            inputs=["employment_rate"],
            definitions={"employment_rate": "Employment rate"},
            units={"employment_rate": "percent"},
        ),
        _fragment(
            "c",
            interface_variables=["hospital_occupancy"],
            outputs=["hospital_occupancy"],
            definitions={"hospital_occupancy": "Hospital occupancy rate"},
            units={"hospital_occupancy": "beds_per_hospital"},
        ),
    ]
    report, mapping = verify_fragment_bundle_alignment(fragments)

    result = ComposeSCMFragments.pure_step(
        FragmentCompositionData(
            fragments=fragments,
            fragment_graphs={
                "a": _graph(
                    ["tax", "employment_rate"],
                    [_data_edge("tax", "employment_rate", confidence=0.8)],
                ),
                "b": _graph(
                    ["employment_rate", "wages"],
                    [_data_edge("employment_rate", "wages", confidence=0.7)],
                ),
                "c": _graph(["hospital_occupancy"], []),
            },
            alignment_report=report,
            interface_mapping=mapping,
            metadata={
                "alignment_report_ref": "artifact:alignment:disconnected",
                "interface_mapping_ref": "artifact:mapping:disconnected",
            },
        ),
        params={},
    )

    assert result["composition_certificate"].status == "broken"
    assert result["composition_certificate"].structure_status == "invalid"
    assert result["composition_certificate"].review_status == "clear"
    assert "c" in result["composition_certificate"].metadata["disconnected_fragment_ids"]
    assert {card.failure_type for card in result["failure_cards"]} >= {
        "fragment_topology_disconnected"
    }


def test_compose_scm_fragments_rejects_unobserved_or_latent_pending_interfaces() -> None:
    fragment_a = _fragment(
        "a",
        interface_variables=["employment_rate"],
        outputs=["employment_rate"],
        latent_summary={"employment_rate": "latent proxy"},
    )
    fragment_b = _fragment("b", interface_variables=["employment_rate"], inputs=["employment_rate"])
    report, mapping = verify_fragment_alignment(fragment_a, fragment_b)

    result = ComposeSCMFragments.pure_step(
        FragmentCompositionData(
            fragments=[fragment_a, fragment_b],
            fragment_graphs={
                "a": _graph(["employment_rate"], []),
                "b": _graph(["employment_rate"], []),
            },
            alignment_report=report,
            interface_mapping=mapping,
            metadata={
                "alignment_report_ref": "artifact:alignment:3",
                "interface_mapping_ref": "artifact:mapping:3",
            },
        ),
        params={},
    )

    assert result["composition_certificate"].status == "broken"
    assert result["composition_certificate"].structure_status == "invalid"
    assert result["composition_certificate"].review_status == "pending_review"
    assert result["needs_expert_review"] is True
    assert any("unobserved" in reason.lower() for reason in result["blocking_reasons"])
    assert {card.failure_type for card in result["failure_cards"]} >= {"unobserved_interface"}


def test_compose_scm_fragments_allows_proxy_but_marks_deferred() -> None:
    fragment_a = _fragment(
        "a",
        interface_variables=["RL.EST"],
        outputs=["RL.EST"],
        definitions={"RL.EST": "Rule of law estimate"},
    )
    fragment_b = _fragment(
        "b",
        interface_variables=["GE.EST"],
        inputs=["GE.EST"],
        definitions={"GE.EST": "Government effectiveness estimate"},
    )
    report, mapping = verify_fragment_alignment(fragment_a, fragment_b)

    result = ComposeSCMFragments.pure_step(
        FragmentCompositionData(
            fragments=[fragment_a, fragment_b],
            fragment_graphs={
                "a": _graph(["RL.EST", "tax"], [_data_edge("tax", "RL.EST", confidence=0.8)]),
                "b": _graph(["GE.EST", "wages"], [_data_edge("GE.EST", "wages", confidence=0.7)]),
            },
            alignment_report=report,
            interface_mapping=mapping,
            metadata={
                "alignment_report_ref": "artifact:alignment:4",
                "interface_mapping_ref": "artifact:mapping:4",
            },
        ),
        params={},
    )

    assert result["composition_certificate"].status == "deferred"
    assert result["composition_certificate"].structure_status == "valid"
    assert result["composition_certificate"].review_status == "pending_review"
    assert result["needs_expert_review"] is True
    assert result["composed_graph"] is not None
    assert {card.failure_type for card in result["failure_cards"]} >= {
        "proxy_alignment_pending_review"
    }

    metadata = result["composition_certificate"].metadata
    assert metadata["completeness_scope"] is None
    assert metadata["completeness_basis"] == [
        "structured_cospan_composition",
        "dag_adjustment_complete",
    ]
    non_completeness_codes = set(metadata["non_completeness_reason"].split(";"))
    assert {"pending_review", "proxy_alignment"}.issubset(non_completeness_codes)


def test_compose_scm_fragments_promotes_human_verified_proxy_to_preserved() -> None:
    fragment_a = _fragment(
        "a",
        interface_variables=["RL.EST"],
        outputs=["RL.EST"],
        definitions={"RL.EST": "Rule of law estimate"},
    )
    fragment_b = _fragment(
        "b",
        interface_variables=["GE.EST"],
        inputs=["GE.EST"],
        definitions={"GE.EST": "Government effectiveness estimate"},
    )
    report, mapping = verify_fragment_alignment(
        fragment_a,
        fragment_b,
        config=AlignmentVerificationConfig(human_verified_pairs=["a:RL.EST|b:GE.EST"]),
    )

    result = ComposeSCMFragments.pure_step(
        FragmentCompositionData(
            fragments=[fragment_a, fragment_b],
            fragment_graphs={
                "a": _graph(["RL.EST", "tax"], [_data_edge("tax", "RL.EST", confidence=0.8)]),
                "b": _graph(["GE.EST", "wages"], [_data_edge("GE.EST", "wages", confidence=0.7)]),
            },
            alignment_report=report,
            interface_mapping=mapping,
            metadata={
                "alignment_report_ref": "artifact:alignment:4b",
                "interface_mapping_ref": "artifact:mapping:4b",
            },
        ),
        params={},
    )

    assert result["composition_certificate"].status == "preserved"
    assert result["composition_certificate"].structure_status == "valid"
    assert result["composition_certificate"].review_status == "clear"
    assert result["needs_expert_review"] is False
    assert {card.failure_type for card in result["failure_cards"]} == {"completeness_scope_proxy"}

    # Even with human review promoting proxy to `preserved`, the certificate is
    # engineering-verdict preserved rather than theorem-backed: the alignment
    # type remains ``proxy`` and therefore falls outside the
    # ``exact_observed_dag_adjustment_v1`` completeness scope.
    metadata = result["composition_certificate"].metadata
    assert metadata["completeness_scope"] is None
    assert metadata["non_completeness_reason"] == "proxy_alignment"


def test_compose_scm_fragments_blocks_explicit_incompatible_pair_labels() -> None:
    fragment_a = _fragment(
        "labor",
        interface_variables=["rate"],
        outputs=["rate"],
        definitions={"rate": "Employment rate among working-age adults"},
        units={"rate": "percent"},
        measurement_models={"rate": "artifact:mm:labor"},
    )
    fragment_b = _fragment(
        "health",
        interface_variables=["rate"],
        inputs=["rate"],
        definitions={"rate": "Hospital occupancy beds"},
        units={"rate": "beds_per_hospital"},
        measurement_models={"rate": "artifact:mm:health"},
    )
    report, mapping = verify_fragment_alignment(fragment_a, fragment_b)

    result = ComposeSCMFragments.pure_step(
        FragmentCompositionData(
            fragments=[fragment_a, fragment_b],
            fragment_graphs={
                "labor": _graph(["rate"], []),
                "health": _graph(["rate"], []),
            },
            alignment_report=report,
            interface_mapping=mapping,
            metadata={
                "alignment_report_ref": "artifact:alignment:strict",
                "interface_mapping_ref": "artifact:mapping:strict",
            },
        ),
        params={},
    )

    assert result["composition_certificate"].status == "broken"
    assert result["composition_certificate"].structure_status == "invalid"
    assert result["composition_certificate"].review_status == "clear"
    assert result["needs_expert_review"] is False
    assert any("labor:rate <-> health:rate" in reason for reason in result["blocking_reasons"])
    assert {card.failure_type for card in result["failure_cards"]} >= {"alignment_incompatible"}


def test_compose_scm_fragments_defers_pending_latent_bridge_and_rejects_cycles(
    tmp_path,
) -> None:
    fragment_a = _fragment(
        "a",
        interface_variables=["x", "y"],
        outputs=["x", "y"],
        definitions={"x": "Labor market state", "y": "Wage outcome"},
    )
    fragment_b = _fragment(
        "b",
        interface_variables=["x", "y"],
        inputs=["x", "y"],
        definitions={"x": "Labor market state", "y": "Wage outcome"},
    )
    pair_key = "a:x|b:x"
    store = FileSystemCAS(tmp_path / "cas")
    hypothesis_ref = _persist_latent_bridge_candidate(store, pair_key=pair_key)
    report, mapping = _verify_fragment_bundle_alignment_with_governance(
        [fragment_a, fragment_b],
        config=AlignmentVerificationConfig(explicit_latent_bridges={pair_key: hypothesis_ref}),
        artifact_store=store,
    )

    latent_result = ComposeSCMFragments.pure_step(
        FragmentCompositionData(
            fragments=[fragment_a, fragment_b],
            fragment_graphs={
                "a": _graph(["x", "y"], [_data_edge("x", "y", confidence=0.8)]),
                "b": _graph(["x", "y", "z"], [_data_edge("x", "z", confidence=0.7)]),
            },
            alignment_report=report,
            interface_mapping=mapping,
            metadata={
                "alignment_report_ref": "artifact:alignment:5",
                "interface_mapping_ref": "artifact:mapping:5",
            },
        ),
        params={},
    )

    assert latent_result["composition_certificate"].status == "deferred"
    assert latent_result["composition_certificate"].structure_status == "valid"
    assert latent_result["composition_certificate"].review_status == "pending_review"
    assert latent_result["blocking_reasons"] == []
    assert {card.failure_type for card in latent_result["failure_cards"]} >= {
        "latent_bridge_pending_review"
    }

    exact_report, exact_mapping = verify_fragment_alignment(
        fragment_a,
        fragment_b,
        config=AlignmentVerificationConfig(),
    )
    cycle_result = ComposeSCMFragments.pure_step(
        FragmentCompositionData(
            fragments=[fragment_a, fragment_b],
            fragment_graphs={
                "a": _graph(["x", "y"], [_data_edge("x", "y", confidence=0.8)]),
                "b": _graph(["x", "y"], [_data_edge("y", "x", confidence=0.7)]),
            },
            alignment_report=exact_report,
            interface_mapping=exact_mapping,
            metadata={
                "alignment_report_ref": "artifact:alignment:6",
                "interface_mapping_ref": "artifact:mapping:6",
            },
        ),
        params={},
    )

    assert cycle_result["composition_certificate"].status == "broken"
    assert cycle_result["composition_certificate"].structure_status == "invalid"
    assert any("cycle" in reason.lower() for reason in cycle_result["blocking_reasons"])
    assert {card.failure_type for card in cycle_result["failure_cards"]} >= {"directed_cycle"}


def test_compose_scm_fragments_allows_human_verified_latent_bridge(tmp_path) -> None:
    fragment_a = _fragment(
        "a",
        interface_variables=["x"],
        outputs=["x"],
        definitions={"x": "Labor market state"},
    )
    fragment_b = _fragment(
        "b",
        interface_variables=["x"],
        inputs=["x"],
        definitions={"x": "Labor market state"},
    )
    pair_key = "a:x|b:x"
    store = FileSystemCAS(tmp_path / "cas")
    hypothesis_ref = _persist_latent_bridge_candidate(
        store,
        pair_key=pair_key,
        human_verified=True,
    )
    report, mapping = _verify_fragment_bundle_alignment_with_governance(
        [fragment_a, fragment_b],
        config=AlignmentVerificationConfig(
            explicit_latent_bridges={pair_key: hypothesis_ref},
            human_verified_pairs=[pair_key],
        ),
        artifact_store=store,
    )

    result = ComposeSCMFragments.pure_step(
        FragmentCompositionData(
            fragments=[fragment_a, fragment_b],
            fragment_graphs={
                "a": _graph(["x", "tax"], [_data_edge("tax", "x", confidence=0.8)]),
                "b": _graph(["x", "wages"], [_data_edge("x", "wages", confidence=0.7)]),
            },
            alignment_report=report,
            interface_mapping=mapping,
            metadata={
                "alignment_report_ref": "artifact:alignment:6b",
                "interface_mapping_ref": "artifact:mapping:6b",
            },
        ),
        params={},
    )

    assert result["composition_certificate"].status == "preserved"
    assert result["composition_certificate"].structure_status == "valid"
    assert result["composition_certificate"].review_status == "clear"
    assert result["needs_expert_review"] is False
    assert {card.failure_type for card in result["failure_cards"]} == {
        "completeness_scope_latent_bridge"
    }
