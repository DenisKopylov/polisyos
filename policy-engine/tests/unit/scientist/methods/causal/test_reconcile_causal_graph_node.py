from __future__ import annotations

import logging

import pytest

import polisyos.scientist.nodes.builtins.causal.reconcile_causal_graph as reconcile_module
from polisyos.core.artifacts import ensure_ir_artifact_store as _ensure_ir_artifact_store
from polisyos.core.artifacts.manifest import SchemaInfo
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run.context import RunContext
from polisyos.foundry.methods.catalog.causal.composition_failure_cards import (
    load_composition_failure_card_bundle,
)
from polisyos.ir import FailureSeverity, TypedFailureCard
from polisyos.ir.analytics.alignment_certification import (
    AlignmentOverallStatus,
    AlignmentReviewerState,
    AlignmentReviewStatus,
    AlignmentType,
    AlignmentVerificationConfig,
    load_alignment_report,
    persist_alignment_report,
    verify_fragment_bundle_alignment,
)
from polisyos.ir.analytics.causal_graph import (
    CausalEdge,
    CausalGraphModel,
    EdgeSource,
    GraphType,
    load_causal_graph_model,
    persist_causal_graph_model,
)
from polisyos.ir.analytics.causal_queries import CausalQuery, QueryType
from polisyos.ir.analytics.cross_graph import (
    SCMFragment,
    load_composition_certificate,
    load_interface_mapping,
    persist_composition_certificate,
    persist_interface_mapping,
    persist_scm_fragment,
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
from polisyos.ir.analytics.negative_certificate import (
    BlockingType,
    load_negative_certificate,
)
from polisyos.ir.model_layer.canon import CanonSpec
from polisyos.ir.registry.refs import (
    CausalGraphModelRef,
    LatentBridgeHypothesisRef,
    NegativeCertificateRef,
)
from polisyos.scientist.methods.search.lessons import lesson_from_failure_card
from polisyos.scientist.nodes.builtins.causal.reconcile_causal_graph import (
    ReconcileCausalGraphNode,
)
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_ALIGNMENT_REPORT_REF,
    ARTIFACT_COMPOSITION_CERTIFICATE_REF,
    ARTIFACT_COMPOSITION_FAILURE_CARD_BUNDLE_REF,
    ARTIFACT_INTERFACE_MAPPING_REF,
    ARTIFACT_LITERATURE_PRIOR_REF,
    ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF,
)
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.protocol import NodeOutcome
from polisyos.scientist.orchestration.engine.state import ExperimentState


def _build_ctx(tmp_path):
    store = FileSystemCAS(tmp_path / "cas")
    registry_bundle = build_default_registry_bundle(store).bundle_ref
    run = RunContext.start(store=store, registry_bundle=registry_bundle, run_id="R_phase9_recon")
    ctx = ExecutionContext(store=store, run=run, logger=logging.getLogger("test.phase9.recon"))
    return ctx


def _persist_human_verified_latent_bridge(
    store: FileSystemCAS,
    *,
    pair_key: str,
) -> LatentBridgeHypothesisRef:
    return persist_latent_bridge_hypothesis(
        _ensure_ir_artifact_store(store),
        LatentBridgeHypothesis(
            bridge_id=f"latent::bridge::{pair_key}",
            pair_key=pair_key,
            status=LatentBridgeStatus.HUMAN_VERIFIED,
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


def test_reconcile_causal_graph_node_persists_graph_and_params(tmp_path) -> None:
    ctx = _build_ctx(tmp_path)
    prior = LiteratureCausalPrior(
        edges=[LiteratureEdgePrior(src="tax", dst="employment", confidence=0.7)],
        skg_version_id=2,
    )
    prior_ref = persist_literature_causal_prior(_ensure_ir_artifact_store(ctx.store), prior)
    data_graph = CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=["tax", "employment"],
        edges=[
            CausalEdge(
                src="tax",
                dst="employment",
                sources=[EdgeSource.DATA],
                data_confidence=0.85,
                combined_confidence=0.85,
            )
        ],
    )
    state = ExperimentState(
        run_id="R_phase9_recon",
        artifacts_index={ARTIFACT_LITERATURE_PRIOR_REF: prior_ref},
        params={
            "data_causal_graph": data_graph.model_dump(mode="json"),
            "llm_structural_hints": [
                {"src": "employment", "dst": "tax", "confidence": 0.9},
            ],
        },
    )

    outcome = ReconcileCausalGraphNode().execute(ctx, state)

    assert outcome.status == "ok"
    assert ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF in outcome.state.artifacts_index
    assert outcome.state.params["needs_expert_review"] is True
    assert "reconciliation_diagnostics" in outcome.state.params
    graph_ref = outcome.state.artifacts_index[ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF]
    assert graph_ref.manifest_profile_sha256 is not None
    graph = load_causal_graph_model(_ensure_ir_artifact_store(ctx.store), graph_ref)
    assert graph.metadata["needs_expert_review"] is True
    reopened_store = FileSystemCAS(ctx.store.root)
    graph_manifest = reopened_store.get_manifest(graph_ref)
    data_graph_inputs = [item for item in graph_manifest.inputs if item.role == "data_graph"]
    assert len(data_graph_inputs) == 1
    data_graph_input = data_graph_inputs[0]
    selected_data_graph_ref = CausalGraphModelRef(
        artifact_id=data_graph_input.artifact_id,
        manifest_profile_sha256=data_graph_input.manifest_profile_sha256,
    )
    assert (
        load_causal_graph_model(_ensure_ir_artifact_store(ctx.store), selected_data_graph_ref)
        == data_graph
    )
    assert [
        (str(item.artifact_id), item.role, item.manifest_profile_sha256)
        for item in graph_manifest.inputs
    ] == [
        (
            str(selected_data_graph_ref.artifact_id),
            "data_graph",
            selected_data_graph_ref.manifest_profile_sha256,
        ),
        (
            str(prior_ref.artifact_id),
            "literature_prior",
            prior_ref.manifest_profile_sha256,
        ),
    ]


def test_reconcile_rejects_literature_prior_with_same_bytes_wrong_schema(tmp_path) -> None:
    ctx = _build_ctx(tmp_path)
    prior = LiteratureCausalPrior(
        edges=[LiteratureEdgePrior(src="tax", dst="employment", confidence=0.7)],
        skg_version_id=2,
    )
    expected_ref = persist_literature_causal_prior(_ensure_ir_artifact_store(ctx.store), prior)
    wrong_schema_ref = ctx.store.put_json(
        prior.model_dump(mode="json"),
        PutOptions(
            kind="ir.literature_causal_prior",
            media_type="application/json",
            schema=SchemaInfo(name="test.invalid.LiteratureCausalPrior", version="9.9"),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    assert str(wrong_schema_ref.artifact_id) == str(expected_ref.artifact_id)
    assert wrong_schema_ref.manifest_profile_sha256 is not None
    assert wrong_schema_ref.manifest_profile_sha256 != expected_ref.manifest_profile_sha256

    state = ExperimentState(
        run_id="R_phase9_recon_wrong_literature_schema",
        artifacts_index={ARTIFACT_LITERATURE_PRIOR_REF: wrong_schema_ref},
        params={
            "data_causal_graph": {
                "graph_type": "dag",
                "nodes": ["tax", "employment"],
                "edges": [{"src": "tax", "dst": "employment"}],
            },
        },
    )

    outcome = ReconcileCausalGraphNode().execute(ctx, state)

    assert outcome.status == "fail"
    assert outcome.error is not None
    assert "failed to load supplied literature prior" in outcome.error.message


def test_reconcile_causal_graph_node_skips_without_data_graph(tmp_path) -> None:
    ctx = _build_ctx(tmp_path)
    state = ExperimentState(run_id="R_phase9_recon_skip")

    outcome = ReconcileCausalGraphNode().execute(ctx, state)

    assert outcome.status == "skip"


def _compose_labor_graph(ctx) -> NodeOutcome:
    """Run the real persisted-fragment composition path used by source checks."""
    graph_a = CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=["employment_rate", "tax"],
        edges=[
            CausalEdge(
                src="tax",
                dst="employment_rate",
                sources=[EdgeSource.DATA],
                data_confidence=0.8,
                combined_confidence=0.8,
            )
        ],
    )
    graph_b = CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=["employment_rate", "wages"],
        edges=[
            CausalEdge(
                src="employment_rate",
                dst="wages",
                sources=[EdgeSource.DATA],
                data_confidence=0.75,
                combined_confidence=0.75,
            )
        ],
    )
    graph_a_ref = persist_causal_graph_model(_ensure_ir_artifact_store(ctx.store), graph_a)
    graph_b_ref = persist_causal_graph_model(_ensure_ir_artifact_store(ctx.store), graph_b)
    fragment_a_ref = persist_scm_fragment(
        _ensure_ir_artifact_store(ctx.store),
        SCMFragment(
            fragment_id="labor_a",
            graph_ref=str(graph_a_ref.artifact_id),
            semantic_namespace="policy.labor",
            interface_variables=["employment_rate"],
            exposed_outputs=["employment_rate"],
            variable_definitions={"employment_rate": "Employment rate"},
            variable_units={"employment_rate": "percent"},
        ),
    )
    fragment_b_ref = persist_scm_fragment(
        _ensure_ir_artifact_store(ctx.store),
        SCMFragment(
            fragment_id="labor_b",
            graph_ref=str(graph_b_ref.artifact_id),
            semantic_namespace="policy.labor",
            interface_variables=["employment_rate"],
            exposed_inputs=["employment_rate"],
            variable_definitions={"employment_rate": "Employment rate"},
            variable_units={"employment_rate": "percent"},
        ),
    )

    state = ExperimentState(
        run_id="R_phase9_compose",
        params={
            "scm_fragment_refs": [
                str(fragment_a_ref.artifact_id),
                str(fragment_b_ref.artifact_id),
            ]
        },
    )

    outcome = ReconcileCausalGraphNode().execute(ctx, state)
    return outcome


def test_reconcile_causal_graph_node_composes_fragments_and_persists_artifacts(tmp_path) -> None:
    ctx = _build_ctx(tmp_path)
    outcome = _compose_labor_graph(ctx)

    assert outcome.status == "ok"
    assert ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF in outcome.state.artifacts_index
    assert ARTIFACT_ALIGNMENT_REPORT_REF in outcome.state.artifacts_index
    assert ARTIFACT_INTERFACE_MAPPING_REF in outcome.state.artifacts_index
    assert ARTIFACT_COMPOSITION_CERTIFICATE_REF in outcome.state.artifacts_index
    composed_graph_ref = outcome.state.artifacts_index[ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF]
    assert composed_graph_ref.manifest_profile_sha256 is not None
    composed_graph = load_causal_graph_model(
        _ensure_ir_artifact_store(ctx.store),
        composed_graph_ref,
    )
    mapping = load_interface_mapping(
        _ensure_ir_artifact_store(ctx.store),
        outcome.state.artifacts_index[ARTIFACT_INTERFACE_MAPPING_REF],
    )
    certificate = load_composition_certificate(
        _ensure_ir_artifact_store(ctx.store),
        outcome.state.artifacts_index[ARTIFACT_COMPOSITION_CERTIFICATE_REF],
    )

    assert any(node.startswith("stitched::employment_rate") for node in composed_graph.nodes)
    assert len(mapping.entries) == 1
    assert certificate.status == "preserved"
    assert certificate.structure_status == "valid"
    assert certificate.review_status == "clear"
    assert outcome.state.params["needs_expert_review"] is False
    assert outcome.state.params["reconciliation_diagnostics"]["structure_status"] == "valid"
    assert outcome.state.params["reconciliation_diagnostics"]["review_status"] == "clear"


def test_selected_graph_source_matches_replays_exact_composition_inputs(tmp_path) -> None:
    ctx = _build_ctx(tmp_path)
    outcome = _compose_labor_graph(ctx)
    graph_ref = outcome.state.artifacts_index[ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF]
    graph = load_causal_graph_model(_ensure_ir_artifact_store(ctx.store), graph_ref)

    assert reconcile_module.selected_graph_source_matches(ctx, outcome.state, graph_ref, graph)

    changed_graph = graph.model_copy(update={"nodes": [*graph.nodes, "unbound::variable"]})
    assert not reconcile_module.selected_graph_source_matches(
        ctx, outcome.state, graph_ref, changed_graph
    )

    missing_certificate = outcome.state.model_copy(deep=True)
    del missing_certificate.artifacts_index[ARTIFACT_COMPOSITION_CERTIFICATE_REF]
    assert not reconcile_module.selected_graph_source_matches(
        ctx, missing_certificate, graph_ref, graph
    )

    wrong_mapping = outcome.state.model_copy(deep=True)
    wrong_mapping.artifacts_index[ARTIFACT_INTERFACE_MAPPING_REF] = graph_ref
    assert not reconcile_module.selected_graph_source_matches(ctx, wrong_mapping, graph_ref, graph)

    wrong_alignment = outcome.state.model_copy(deep=True)
    del wrong_alignment.artifacts_index[ARTIFACT_ALIGNMENT_REPORT_REF]
    assert not reconcile_module.selected_graph_source_matches(
        ctx, wrong_alignment, graph_ref, graph
    )


def test_selected_graph_source_matches_does_not_accept_reviewed_composition(tmp_path) -> None:
    ctx = _build_ctx(tmp_path)
    outcome = _compose_labor_graph(ctx)
    graph_ref = outcome.state.artifacts_index[ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF]
    graph = load_causal_graph_model(_ensure_ir_artifact_store(ctx.store), graph_ref)
    certificate_ref = outcome.state.artifacts_index[ARTIFACT_COMPOSITION_CERTIFICATE_REF]
    certificate = load_composition_certificate(
        _ensure_ir_artifact_store(ctx.store), certificate_ref
    )
    review_required_ref = persist_composition_certificate(
        _ensure_ir_artifact_store(ctx.store),
        certificate.model_copy(update={"status": "deferred", "review_status": "pending_review"}),
    )
    state = outcome.state.model_copy(deep=True)
    state.artifacts_index[ARTIFACT_COMPOSITION_CERTIFICATE_REF] = review_required_ref

    assert not reconcile_module.selected_graph_source_matches(ctx, state, graph_ref, graph)


def test_reconcile_causal_graph_node_recomputes_content_mismatched_precomputed_alignment(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _build_ctx(tmp_path)
    graph_a = CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=["employment_rate", "tax"],
        edges=[CausalEdge(src="tax", dst="employment_rate", combined_confidence=0.8)],
    )
    graph_b = CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=["employment_rate", "wages"],
        edges=[CausalEdge(src="employment_rate", dst="wages", combined_confidence=0.7)],
    )
    graph_a_ref = persist_causal_graph_model(_ensure_ir_artifact_store(ctx.store), graph_a)
    graph_b_ref = persist_causal_graph_model(_ensure_ir_artifact_store(ctx.store), graph_b)
    fragments = [
        {
            "fragment_id": "labor_a",
            "graph_ref": str(graph_a_ref.artifact_id),
            "semantic_namespace": "policy.labor",
            "interface_variables": ["employment_rate"],
            "exposed_outputs": ["employment_rate"],
            "variable_definitions": {"employment_rate": "Employment rate"},
            "variable_units": {"employment_rate": "percent"},
        },
        {
            "fragment_id": "labor_b",
            "graph_ref": str(graph_b_ref.artifact_id),
            "semantic_namespace": "policy.labor",
            "interface_variables": ["employment_rate"],
            "exposed_inputs": ["employment_rate"],
            "variable_definitions": {"employment_rate": "Employment rate"},
            "variable_units": {"employment_rate": "percent"},
        },
    ]
    report, mapping = verify_fragment_bundle_alignment(
        [SCMFragment.model_validate(item) for item in fragments]
    )
    certificate = report.per_variable_certificates[0]
    forged_certificate = certificate.model_copy(
        update={
            "alignment_type": AlignmentType.LATENT_BRIDGE,
            "latent_bridge_ref": "artifact:latent:self_attested",
            "reviewer": AlignmentReviewerState.HUMAN_VERIFIED,
            "metadata": {
                **certificate.metadata,
                "latent_bridge_governance": {
                    "readiness_cap": "estimation_ready",
                    "promotion_allowed": True,
                    "not_for_decision_support": False,
                    "metadata": {"latent_artifact_blockers": []},
                    "no_promotion_reasons": [],
                },
            },
        }
    )
    forged_report = report.model_copy(
        update={
            "per_variable_certificates": [forged_certificate],
            "overall_status": AlignmentOverallStatus.ALIGNED,
            "review_status": AlignmentReviewStatus.CLEAR,
        }
    )
    entry = mapping.entries[0]
    forged_mapping = mapping.model_copy(
        update={
            "entries": [
                entry.model_copy(
                    update={
                        "alignment_type": "latent_bridge",
                        "reviewer": "human_verified",
                        "metadata": {
                            **entry.metadata,
                            "latent_bridge_readiness_cap": "estimation_ready",
                            "latent_bridge_promotion_allowed": True,
                            "latent_artifact_blockers": [],
                        },
                    }
                )
            ]
        }
    )
    report_ref = persist_alignment_report(_ensure_ir_artifact_store(ctx.store), forged_report)
    mapping_ref = persist_interface_mapping(_ensure_ir_artifact_store(ctx.store), forged_mapping)
    assert load_alignment_report(_ensure_ir_artifact_store(ctx.store), report_ref) == forged_report
    assert (
        load_interface_mapping(_ensure_ir_artifact_store(ctx.store), mapping_ref) == forged_mapping
    )

    state = ExperimentState(
        run_id="R_phase9_compose_reuse",
        artifacts_index={
            ARTIFACT_ALIGNMENT_REPORT_REF: report_ref,
            ARTIFACT_INTERFACE_MAPPING_REF: mapping_ref,
        },
        params={"scm_fragments": fragments},
    )

    canonical_verify = reconcile_module._verify_fragment_bundle_alignment_with_governance
    verification_calls = 0

    def _track_canonical_verify(*args, **kwargs):
        nonlocal verification_calls
        verification_calls += 1
        return canonical_verify(*args, **kwargs)

    monkeypatch.setattr(
        reconcile_module,
        "_verify_fragment_bundle_alignment_with_governance",
        _track_canonical_verify,
    )

    outcome = ReconcileCausalGraphNode().execute(ctx, state)

    assert outcome.status == "ok"
    assert verification_calls == 1
    assert outcome.state.artifacts_index[ARTIFACT_ALIGNMENT_REPORT_REF].artifact_id != (
        report_ref.artifact_id
    )
    assert outcome.state.artifacts_index[ARTIFACT_INTERFACE_MAPPING_REF].artifact_id != (
        mapping_ref.artifact_id
    )
    loaded_report = load_alignment_report(
        _ensure_ir_artifact_store(ctx.store),
        outcome.state.artifacts_index[ARTIFACT_ALIGNMENT_REPORT_REF],
    )
    assert loaded_report.overall_status.value == "aligned"
    assert loaded_report.review_status.value == "clear"
    assert loaded_report.per_variable_certificates[0].alignment_type is AlignmentType.EXACT


def test_reconcile_causal_graph_node_updates_query_preservation_cache_without_recomposing(
    tmp_path,
) -> None:
    ctx = _build_ctx(tmp_path)
    graph_a = CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=["schooling", "employment_rate", "wages"],
        edges=[
            CausalEdge(
                src="schooling",
                dst="employment_rate",
                sources=[EdgeSource.DATA],
                data_confidence=0.8,
                combined_confidence=0.8,
            ),
            CausalEdge(
                src="schooling",
                dst="wages",
                sources=[EdgeSource.DATA],
                data_confidence=0.8,
                combined_confidence=0.8,
            ),
            CausalEdge(
                src="employment_rate",
                dst="wages",
                sources=[EdgeSource.DATA],
                data_confidence=0.8,
                combined_confidence=0.8,
            ),
        ],
    )
    graph_b = CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=["employment_rate", "wages", "training_slots"],
        edges=[
            CausalEdge(
                src="employment_rate",
                dst="training_slots",
                sources=[EdgeSource.DATA],
                data_confidence=0.75,
                combined_confidence=0.75,
            )
        ],
    )
    graph_a_ref = persist_causal_graph_model(_ensure_ir_artifact_store(ctx.store), graph_a)
    graph_b_ref = persist_causal_graph_model(_ensure_ir_artifact_store(ctx.store), graph_b)
    fragment_a_ref = persist_scm_fragment(
        _ensure_ir_artifact_store(ctx.store),
        SCMFragment(
            fragment_id="labor_core",
            graph_ref=str(graph_a_ref.artifact_id),
            semantic_namespace="policy.labor",
            interface_variables=["employment_rate", "wages"],
            exposed_outputs=["employment_rate", "wages"],
            variable_definitions={
                "employment_rate": "Employment rate",
                "wages": "Average wage level",
            },
            variable_units={"employment_rate": "percent", "wages": "usd_per_month"},
        ),
    )
    fragment_b_ref = persist_scm_fragment(
        _ensure_ir_artifact_store(ctx.store),
        SCMFragment(
            fragment_id="training",
            graph_ref=str(graph_b_ref.artifact_id),
            semantic_namespace="policy.training",
            interface_variables=["employment_rate", "wages"],
            exposed_inputs=["employment_rate", "wages"],
            variable_definitions={
                "employment_rate": "Employment rate",
                "wages": "Average wage level",
            },
            variable_units={"employment_rate": "percent", "wages": "usd_per_month"},
        ),
    )

    initial_state = ExperimentState(
        run_id="R_phase9_compose_query",
        params={
            "scm_fragment_refs": [
                str(fragment_a_ref.artifact_id),
                str(fragment_b_ref.artifact_id),
            ]
        },
    )
    initial_outcome = ReconcileCausalGraphNode().execute(ctx, initial_state)
    assert initial_outcome.status == "ok"

    replay_state = initial_outcome.state.model_copy(deep=True)
    replay_state.params.pop("scm_fragment_refs", None)
    replay_state.params.pop("scm_fragments", None)
    replay_state.params["query_preservation_queries"] = [
        CausalQuery(
            query_type=QueryType.INTERVENTIONAL,
            treatment_variable="employment_rate",
            treatment_value=1.0,
            outcome_variable="wages",
            condition={"schooling": 1.0},
        ).model_dump(mode="json")
    ]
    replay_outcome = ReconcileCausalGraphNode().execute(ctx, replay_state)

    assert replay_outcome.status == "ok"
    certificate = load_composition_certificate(
        _ensure_ir_artifact_store(ctx.store),
        replay_outcome.state.artifacts_index[ARTIFACT_COMPOSITION_CERTIFICATE_REF],
    )
    assert len(certificate.checked_queries) == 1
    assert set(certificate.checked_queries.values()) == {"preserved"}
    diagnostics = replay_outcome.state.params["reconciliation_diagnostics"]
    assert diagnostics["query_preservation_statuses"] == certificate.checked_queries
    assert set(diagnostics["query_preservation_reasons"].values()) == {"evaluated"}


def test_reconcile_causal_graph_node_persists_latent_projection_certificate_artifacts(
    tmp_path,
) -> None:
    ctx = _build_ctx(tmp_path)
    graph_a = CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=["policy", "shared_pressure", "mediator"],
        edges=[
            CausalEdge(
                src="shared_pressure",
                dst="policy",
                sources=[EdgeSource.DATA],
                data_confidence=0.8,
                combined_confidence=0.8,
            ),
            CausalEdge(
                src="policy",
                dst="mediator",
                sources=[EdgeSource.DATA],
                data_confidence=0.8,
                combined_confidence=0.8,
            ),
        ],
    )
    graph_b = CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=["shared_pressure", "mediator", "outcome"],
        edges=[
            CausalEdge(
                src="shared_pressure",
                dst="outcome",
                sources=[EdgeSource.DATA],
                data_confidence=0.8,
                combined_confidence=0.8,
            ),
            CausalEdge(
                src="mediator",
                dst="outcome",
                sources=[EdgeSource.DATA],
                data_confidence=0.8,
                combined_confidence=0.8,
            ),
        ],
    )
    graph_a_ref = persist_causal_graph_model(_ensure_ir_artifact_store(ctx.store), graph_a)
    graph_b_ref = persist_causal_graph_model(_ensure_ir_artifact_store(ctx.store), graph_b)
    fragment_a_ref = persist_scm_fragment(
        _ensure_ir_artifact_store(ctx.store),
        SCMFragment(
            fragment_id="a",
            graph_ref=str(graph_a_ref.artifact_id),
            semantic_namespace="policy.a",
            interface_variables=["shared_pressure", "mediator"],
            exposed_outputs=["shared_pressure", "mediator"],
            variable_definitions={
                "shared_pressure": "Shared pressure index",
                "mediator": "Observed mediator",
            },
            variable_units={"shared_pressure": "index", "mediator": "points"},
        ),
    )
    fragment_b_ref = persist_scm_fragment(
        _ensure_ir_artifact_store(ctx.store),
        SCMFragment(
            fragment_id="b",
            graph_ref=str(graph_b_ref.artifact_id),
            semantic_namespace="policy.b",
            interface_variables=["shared_pressure", "mediator"],
            exposed_inputs=["shared_pressure", "mediator"],
            variable_definitions={
                "shared_pressure": "Shared pressure index",
                "mediator": "Observed mediator",
            },
            variable_units={"shared_pressure": "index", "mediator": "points"},
        ),
    )
    latent_pair_key = "a:shared_pressure|b:shared_pressure"
    latent_hypothesis_ref = _persist_human_verified_latent_bridge(
        ctx.store,
        pair_key=latent_pair_key,
    )

    state = ExperimentState(
        run_id="R_phase9_latent_projection_frontdoor",
        params={
            "scm_fragment_refs": [
                str(fragment_a_ref.artifact_id),
                str(fragment_b_ref.artifact_id),
            ],
            "alignment_verification_config": AlignmentVerificationConfig(
                explicit_latent_bridges={latent_pair_key: latent_hypothesis_ref},
                human_verified_pairs=[latent_pair_key],
            ).model_dump(mode="json"),
            "query_preservation_queries": [
                CausalQuery(
                    query_type=QueryType.INTERVENTIONAL,
                    treatment_variable="policy",
                    treatment_value=1.0,
                    outcome_variable="outcome",
                ).model_dump(mode="json")
            ],
        },
    )

    outcome = ReconcileCausalGraphNode().execute(ctx, state)

    assert outcome.status == "ok"
    certificate = load_composition_certificate(
        _ensure_ir_artifact_store(ctx.store),
        outcome.state.artifacts_index[ARTIFACT_COMPOSITION_CERTIFICATE_REF],
    )
    assert len(certificate.query_certificates) == 1
    record = next(iter(certificate.query_certificates.values()))
    assert record.status == "preserved"
    assert record.theorem_family == "frontdoor_exact"
    assert record.latent_projection_ref is not None
    assert record.negative_certificate_ref is None
    projection_ref = next(
        artifact
        for artifact in outcome.artifacts
        if str(artifact.artifact_id) == record.latent_projection_ref
    )
    assert projection_ref.manifest_profile_sha256 is not None
    diagnostics = outcome.state.params["reconciliation_diagnostics"]
    trace_payload = next(iter(diagnostics["query_preservation_traces"].values()))
    assert trace_payload["theorem_family"] == "frontdoor_exact"
    assert trace_payload["latent_projection_ref"] == record.latent_projection_ref


def test_reconcile_causal_graph_node_persists_negative_certificate_for_latent_hedge(
    tmp_path,
) -> None:
    ctx = _build_ctx(tmp_path)
    graph_a = CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=["shared_pressure", "policy"],
        edges=[
            CausalEdge(
                src="shared_pressure",
                dst="policy",
                sources=[EdgeSource.DATA],
                data_confidence=0.8,
                combined_confidence=0.8,
            ),
        ],
    )
    graph_b = CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=["shared_pressure", "policy", "outcome"],
        edges=[
            CausalEdge(
                src="shared_pressure",
                dst="outcome",
                sources=[EdgeSource.DATA],
                data_confidence=0.8,
                combined_confidence=0.8,
            ),
            CausalEdge(
                src="policy",
                dst="outcome",
                sources=[EdgeSource.DATA],
                data_confidence=0.8,
                combined_confidence=0.8,
            ),
        ],
    )
    graph_a_ref = persist_causal_graph_model(_ensure_ir_artifact_store(ctx.store), graph_a)
    graph_b_ref = persist_causal_graph_model(_ensure_ir_artifact_store(ctx.store), graph_b)
    fragment_a_ref = persist_scm_fragment(
        _ensure_ir_artifact_store(ctx.store),
        SCMFragment(
            fragment_id="a",
            graph_ref=str(graph_a_ref.artifact_id),
            semantic_namespace="policy.a",
            interface_variables=["shared_pressure", "policy"],
            exposed_outputs=["shared_pressure", "policy"],
            variable_definitions={
                "shared_pressure": "Shared pressure index",
                "policy": "Policy switch",
            },
            variable_units={"shared_pressure": "index", "policy": "binary"},
        ),
    )
    fragment_b_ref = persist_scm_fragment(
        _ensure_ir_artifact_store(ctx.store),
        SCMFragment(
            fragment_id="b",
            graph_ref=str(graph_b_ref.artifact_id),
            semantic_namespace="policy.b",
            interface_variables=["shared_pressure", "policy"],
            exposed_inputs=["shared_pressure", "policy"],
            variable_definitions={
                "shared_pressure": "Shared pressure index",
                "policy": "Policy switch",
            },
            variable_units={"shared_pressure": "index", "policy": "binary"},
        ),
    )
    latent_pair_key = "a:shared_pressure|b:shared_pressure"
    latent_hypothesis_ref = _persist_human_verified_latent_bridge(
        ctx.store,
        pair_key=latent_pair_key,
    )

    state = ExperimentState(
        run_id="R_phase9_latent_projection_hedge",
        params={
            "scm_fragment_refs": [
                str(fragment_a_ref.artifact_id),
                str(fragment_b_ref.artifact_id),
            ],
            "alignment_verification_config": AlignmentVerificationConfig(
                explicit_latent_bridges={latent_pair_key: latent_hypothesis_ref},
                human_verified_pairs=[latent_pair_key],
            ).model_dump(mode="json"),
            "query_preservation_queries": [
                CausalQuery(
                    query_type=QueryType.INTERVENTIONAL,
                    treatment_variable="policy",
                    treatment_value=1.0,
                    outcome_variable="outcome",
                ).model_dump(mode="json")
            ],
        },
    )

    outcome = ReconcileCausalGraphNode().execute(ctx, state)

    assert outcome.status == "ok"
    certificate = load_composition_certificate(
        _ensure_ir_artifact_store(ctx.store),
        outcome.state.artifacts_index[ARTIFACT_COMPOSITION_CERTIFICATE_REF],
    )
    assert len(certificate.query_certificates) == 1
    record = next(iter(certificate.query_certificates.values()))
    assert record.status == "broken"
    assert record.negative_certificate_ref is not None
    negative_certificate = load_negative_certificate(
        _ensure_ir_artifact_store(ctx.store),
        NegativeCertificateRef.model_validate({"artifact_id": record.negative_certificate_ref}),
    )
    assert negative_certificate.blocking_type is BlockingType.HEDGE_STRUCTURE
    diagnostics = outcome.state.params["reconciliation_diagnostics"]
    trace_payload = next(iter(diagnostics["query_preservation_traces"].values()))
    assert trace_payload["negative_certificate_ref"] == record.negative_certificate_ref


def test_reconcile_causal_graph_node_persists_failure_card_bundle_for_broken_composition(
    tmp_path,
) -> None:
    ctx = _build_ctx(tmp_path)
    labor_graph_ref = persist_causal_graph_model(
        _ensure_ir_artifact_store(ctx.store),
        CausalGraphModel(graph_type=GraphType.DAG, nodes=["rate"], edges=[]),
    )
    health_graph_ref = persist_causal_graph_model(
        _ensure_ir_artifact_store(ctx.store),
        CausalGraphModel(graph_type=GraphType.DAG, nodes=["rate"], edges=[]),
    )
    fragment_a_ref = persist_scm_fragment(
        _ensure_ir_artifact_store(ctx.store),
        SCMFragment(
            fragment_id="labor",
            graph_ref=str(labor_graph_ref.artifact_id),
            semantic_namespace="policy.labor",
            interface_variables=["rate"],
            exposed_outputs=["rate"],
            variable_definitions={"rate": "Employment rate among working-age adults"},
            variable_units={"rate": "percent"},
            measurement_models={"rate": "artifact:mm:labor"},
        ),
    )
    fragment_b_ref = persist_scm_fragment(
        _ensure_ir_artifact_store(ctx.store),
        SCMFragment(
            fragment_id="health",
            graph_ref=str(health_graph_ref.artifact_id),
            semantic_namespace="policy.health",
            interface_variables=["rate"],
            exposed_inputs=["rate"],
            variable_definitions={"rate": "Hospital occupancy beds"},
            variable_units={"rate": "beds_per_hospital"},
            measurement_models={"rate": "artifact:mm:health"},
        ),
    )

    state = ExperimentState(
        run_id="R_phase9_compose_failure_cards",
        params={
            "scm_fragment_refs": [
                str(fragment_a_ref.artifact_id),
                str(fragment_b_ref.artifact_id),
            ]
        },
    )

    outcome = ReconcileCausalGraphNode().execute(ctx, state)

    assert outcome.status == "ok"
    assert ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF not in outcome.state.artifacts_index
    assert ARTIFACT_COMPOSITION_FAILURE_CARD_BUNDLE_REF in outcome.state.artifacts_index
    failure_card_bundle_ref = outcome.state.artifacts_index[
        ARTIFACT_COMPOSITION_FAILURE_CARD_BUNDLE_REF
    ]
    failure_card_manifest = ctx.store.get_manifest(failure_card_bundle_ref.artifact_id)
    assert failure_card_manifest.artifact_schema is not None
    assert failure_card_manifest.artifact_schema.name == ("ir.composition_failure_card_bundle")
    assert failure_card_manifest.artifact_schema.version == "1.0"
    certificate = load_composition_certificate(
        _ensure_ir_artifact_store(ctx.store),
        outcome.state.artifacts_index[ARTIFACT_COMPOSITION_CERTIFICATE_REF],
    )
    assert certificate.status == "broken"
    assert certificate.failure_card_bundle_ref is not None
    bundle = load_composition_failure_card_bundle(
        ctx.store,
        failure_card_bundle_ref,
    )
    card = next(card for card in bundle.cards if card.failure_type == "alignment_incompatible")
    lesson = lesson_from_failure_card(
        card,
        candidate_hash="candidate:broken-composition",
        stage_name="causal_graph_reconciliation",
        fidelity_level=4,
        source_run_id=state.run_id,
    )

    assert type(card) is TypedFailureCard
    assert card.severity is FailureSeverity.BLOCKER
    assert lesson.failure_type == "alignment_incompatible"
    assert lesson.confidence == 1.0


def test_reconcile_causal_graph_node_rejects_disconnected_fragment_topology(tmp_path) -> None:
    ctx = _build_ctx(tmp_path)
    graph_a_ref = persist_causal_graph_model(
        _ensure_ir_artifact_store(ctx.store),
        CausalGraphModel(graph_type=GraphType.DAG, nodes=["employment_rate"], edges=[]),
    )
    graph_b_ref = persist_causal_graph_model(
        _ensure_ir_artifact_store(ctx.store),
        CausalGraphModel(graph_type=GraphType.DAG, nodes=["employment_rate"], edges=[]),
    )
    graph_c_ref = persist_causal_graph_model(
        _ensure_ir_artifact_store(ctx.store),
        CausalGraphModel(graph_type=GraphType.DAG, nodes=["hospital_occupancy"], edges=[]),
    )
    refs = [
        persist_scm_fragment(
            _ensure_ir_artifact_store(ctx.store),
            SCMFragment(
                fragment_id="a",
                graph_ref=str(graph_a_ref.artifact_id),
                semantic_namespace="policy.labor",
                interface_variables=["employment_rate"],
                exposed_outputs=["employment_rate"],
                variable_definitions={"employment_rate": "Employment rate"},
                variable_units={"employment_rate": "percent"},
            ),
        ),
        persist_scm_fragment(
            _ensure_ir_artifact_store(ctx.store),
            SCMFragment(
                fragment_id="b",
                graph_ref=str(graph_b_ref.artifact_id),
                semantic_namespace="policy.training",
                interface_variables=["employment_rate"],
                exposed_inputs=["employment_rate"],
                variable_definitions={"employment_rate": "Employment rate"},
                variable_units={"employment_rate": "percent"},
            ),
        ),
        persist_scm_fragment(
            _ensure_ir_artifact_store(ctx.store),
            SCMFragment(
                fragment_id="c",
                graph_ref=str(graph_c_ref.artifact_id),
                semantic_namespace="policy.health",
                interface_variables=["hospital_occupancy"],
                exposed_outputs=["hospital_occupancy"],
                variable_definitions={"hospital_occupancy": "Hospital occupancy rate"},
                variable_units={"hospital_occupancy": "beds_per_hospital"},
            ),
        ),
    ]
    state = ExperimentState(
        run_id="R_phase9_compose_disconnected",
        params={"scm_fragment_refs": [str(ref.artifact_id) for ref in refs]},
    )

    outcome = ReconcileCausalGraphNode().execute(ctx, state)

    assert outcome.status == "ok"
    certificate = load_composition_certificate(
        _ensure_ir_artifact_store(ctx.store),
        outcome.state.artifacts_index[ARTIFACT_COMPOSITION_CERTIFICATE_REF],
    )
    assert certificate.status == "broken"
    bundle = load_composition_failure_card_bundle(
        ctx.store,
        outcome.state.artifacts_index[ARTIFACT_COMPOSITION_FAILURE_CARD_BUNDLE_REF],
    )
    assert {card.failure_type for card in bundle.cards} >= {"fragment_topology_disconnected"}
