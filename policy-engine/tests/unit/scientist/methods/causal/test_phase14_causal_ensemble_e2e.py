from __future__ import annotations

import logging
from decimal import Decimal
from types import SimpleNamespace

import pytest

from polisyos.core.artifacts import ensure_ir_artifact_store as _ensure_ir_artifact_store
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run.context import RunContext
from polisyos.ir.analytics.causal import (
    CausalEffectReport,
    CausalMethod,
    EstimationStatus,
    load_causal_effect_report,
    persist_causal_effect_report,
)
from polisyos.ir.analytics.causal_ensemble import load_causal_model_ensemble
from polisyos.ir.analytics.causal_graph import CausalEdge, CausalGraphModel, GraphType
from polisyos.ir.analytics.structural_causal_model import (
    MechanismFamily,
    MechanismSource,
    NodeMechanism,
    StructuralCausalModelSpec,
    persist_structural_causal_model_spec,
)
from polisyos.ir.analytics.uncertainty import load_uncertainty_envelope
from polisyos.scientist.nodes.builtins.causal.resolve_transport import RunTransportabilityNode
from polisyos.scientist.nodes.builtins.causal.run_causal_ensemble import RunCausalEnsembleNode
from polisyos.scientist.nodes.builtins.causal.run_causal_queries import RunCausalQueriesNode
from polisyos.scientist.nodes.builtins.decide.decision_packet.uncertainty_sections import (
    _load_selected_interval,
)
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_CAUSAL_ENSEMBLE_REF,
    ARTIFACT_CAUSAL_ENVELOPE_REF,
    ARTIFACT_CAUSAL_QUERY_ENVELOPE_REF,
    ARTIFACT_CAUSAL_QUERY_RESULT_REF,
    ARTIFACT_CAUSAL_REPORT_REF,
    ARTIFACT_STRUCTURAL_CAUSAL_MODEL_SPEC_REF,
)
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.state import ExperimentState


def _build_ctx(tmp_path, *, run_id: str) -> ExecutionContext:
    store = FileSystemCAS(tmp_path)
    registry_bundle = build_default_registry_bundle(store).bundle_ref
    run = RunContext.start(store=store, registry_bundle=registry_bundle, run_id=run_id)
    return ExecutionContext(store=store, run=run, logger=logging.getLogger(f"test.{run_id}"))


def _diamond_graph(method: str) -> CausalGraphModel:
    base_edges = [
        CausalEdge(src="X", dst="M"),
        CausalEdge(src="X", dst="N"),
    ]
    if method in {"pc", "fci"}:
        base_edges.append(CausalEdge(src="M", dst="Y"))
    if method in {"pc", "ges"}:
        base_edges.append(CausalEdge(src="N", dst="Y"))
    return CausalGraphModel(
        graph_type=GraphType.PAG,
        nodes=["X", "M", "N", "Y"],
        edges=base_edges,
        discovery_method=method,
    )


def _scm_for_graph(
    graph: CausalGraphModel, coef: float, *, adverse_outcome: bool = False
) -> StructuralCausalModelSpec:
    parents_by_node: dict[str, list[str]] = {node: [] for node in graph.nodes}
    for edge in graph.edges:
        parents_by_node.setdefault(edge.dst, []).append(edge.src)
    mechanisms: list[NodeMechanism] = []
    for node, parents in parents_by_node.items():
        if not parents:
            continue
        mechanisms.append(
            NodeMechanism(
                variable=node,
                parents=parents,
                family=MechanismFamily.LINEAR,
                family_params={
                    "intercept": 0.0,
                    "coefficients": dict.fromkeys(
                        parents, -coef if adverse_outcome and node == "Y" else coef
                    ),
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


@pytest.mark.parametrize(
    "policy_pair", [pytest.param(False, id="outcome"), pytest.param(True, id="policy-pair")]
)
def test_phase14_causal_ensemble_full_e2e_acceptance(tmp_path, policy_pair: bool) -> None:
    ctx = _build_ctx(tmp_path, run_id="R_phase14_e2e")

    scm_refs = {}
    for method, coef in (("pc", 1.0), ("fci", 2.0), ("ges", 3.0)):
        graph = _diamond_graph(method)
        scm_refs[method] = persist_structural_causal_model_spec(
            _ensure_ir_artifact_store(ctx.store),
            _scm_for_graph(graph, coef=coef, adverse_outcome=policy_pair and method == "fci"),
        )

    query_payload: dict[str, object] = {
        "query_type": "interventional",
        "treatment_variable": "X",
        "treatment_value": 1.0,
        "outcome_variable": "Y",
        "n_samples": 64,
    }
    if policy_pair:
        query_payload.update(
            query_type="attribution",
            contrast={
                "target": {"type": "atomic", "value": 1.0},
                "comparator": {
                    "kind": "interventional",
                    "intervention": {"type": "atomic", "value": 0.0},
                },
            },
        )

    state = ExperimentState(
        run_id="R_phase14_e2e",
        artifacts_index={ARTIFACT_STRUCTURAL_CAUSAL_MODEL_SPEC_REF: scm_refs["pc"]},
        params={
            "causal_query": query_payload,
            "structural_causal_model_ref": scm_refs["pc"].model_dump(mode="json"),
        },
    )
    if policy_pair:
        state.params["random_seed"] = 17
    query_outcome = RunCausalQueriesNode().execute(ctx, state)
    assert query_outcome.status == "ok", query_outcome.error

    single_envelope_ref = query_outcome.state.artifacts_index[ARTIFACT_CAUSAL_QUERY_ENVELOPE_REF]
    single_envelope = load_uncertainty_envelope(
        _ensure_ir_artifact_store(ctx.store), single_envelope_ref
    )
    single_width = single_envelope.confidence_interval[1] - single_envelope.confidence_interval[0]

    ensemble_state = query_outcome.state.model_copy(deep=True)
    ensemble_state.params["causal_ensemble_enabled"] = True
    ensemble_state.params["causal_ensemble_members"] = [
        {
            "structural_causal_model_spec_ref": scm_refs["pc"].model_dump(mode="json"),
            "discovery_method": "pc",
        },
        {
            "structural_causal_model_spec_ref": scm_refs["fci"].model_dump(mode="json"),
            "discovery_method": "fci",
        },
        {
            "structural_causal_model_spec_ref": scm_refs["ges"].model_dump(mode="json"),
            "discovery_method": "ges",
        },
    ]
    ensemble_outcome = RunCausalEnsembleNode().execute(ctx, ensemble_state)
    assert ensemble_outcome.status == "ok", ensemble_outcome.error

    ensemble_ref = ensemble_outcome.state.artifacts_index[ARTIFACT_CAUSAL_ENSEMBLE_REF]
    ensemble = load_causal_model_ensemble(_ensure_ir_artifact_store(ctx.store), ensemble_ref)
    assert len(ensemble.members) == 3
    assert pytest.approx(ensemble.edge_inclusion_frequency["M→Y"], rel=1e-6) == (2.0 / 3.0)
    assert pytest.approx(ensemble.edge_inclusion_frequency["N→Y"], rel=1e-6) == (2.0 / 3.0)

    assert (
        ensemble_outcome.state.artifacts_index[ARTIFACT_CAUSAL_ENVELOPE_REF].artifact_id
        != single_envelope_ref.artifact_id
    )
    reader_store = FileSystemCAS(tmp_path)
    ensemble_envelope = load_uncertainty_envelope(
        _ensure_ir_artifact_store(reader_store),
        ensemble_outcome.state.artifacts_index[ARTIFACT_CAUSAL_ENVELOPE_REF],
    )
    ensemble_width = (
        ensemble_envelope.confidence_interval[1] - ensemble_envelope.confidence_interval[0]
    )
    assert ensemble_width > single_width
    comparison = ensemble_envelope.metadata.get("conditional_model_comparison")
    if policy_pair:
        # The two direct legs in the first graph each contribute 1. The second
        # graph has one negative leg (-2 * 2), the third one positive (3 * 3).
        assert comparison["range"] == pytest.approx([-4.0, 9.0])
        assert comparison["status"] == "conditional_range"
        assert comparison["model_count"] == 3
        assert comparison["structural_count"] == 3
        assert comparison["observation_scope"] == "declared_model_only"
        assert comparison["query"]["contrast"] == {
            "target": ensemble_envelope.metadata["contrast_target"],
            "comparator": ensemble_envelope.metadata["contrast_comparator"],
        }
        estimates = comparison["estimates"]
        assert [estimate["mean_difference"] for estimate in estimates] == pytest.approx(
            [2.0, -4.0, 9.0]
        )
        assert [estimate["direction"] for estimate in estimates] == [
            "target_higher",
            "comparator_higher",
            "target_higher",
        ]
        assert [estimate["replay_seed"] for estimate in estimates] == [17, 17, 17]
        assert [estimate["scm_ref"]["artifact_id"] for estimate in estimates] == [
            str(ref.artifact_id) for ref in scm_refs.values()
        ]
        assert all(estimate["graph_ref"]["manifest_profile_sha256"] for estimate in estimates)
        assert all(estimate["scm_ref"]["manifest_profile_sha256"] for estimate in estimates)
        assert not ensemble_envelope.gate_eligible

        persisted_interval = _load_selected_interval(
            SimpleNamespace(store=reader_store),
            ensemble_outcome.state.artifacts_index[ARTIFACT_CAUSAL_ENVELOPE_REF].model_dump(
                mode="json"
            ),
            metric_id="Y",
        )
        assert persisted_interval["metric_id"] == "Y"
        assert persisted_interval["gate_eligible"] is False
        assert (
            persisted_interval["lower"],
            persisted_interval["upper"],
        ) == ensemble_envelope.confidence_interval
        persisted_sensitivity = persisted_interval["structural_model_sensitivity"]
        assert persisted_sensitivity["range"] == (-4.0, 9.0)
        assert persisted_sensitivity["observation_scope"] == "declared_model_only"
        assert persisted_sensitivity["observation_basis_sha256"] is None
        assert persisted_sensitivity["gate_eligible"] is False
        assert [
            estimate["mean_difference"] for estimate in persisted_sensitivity["estimates"]
        ] == pytest.approx([2.0, -4.0, 9.0])
        assert all(
            estimate["scm_ref"]["manifest_profile_sha256"]
            and estimate["graph_ref"]["manifest_profile_sha256"]
            for estimate in persisted_sensitivity["estimates"]
        )

        wrong_outcome = state.model_copy(deep=True)
        wrong_outcome.params["causal_query"] = {**query_payload, "outcome_variable": "M"}
        wrong_outcome_run = RunCausalQueriesNode().execute(ctx, wrong_outcome)
        assert wrong_outcome_run.status == "ok", wrong_outcome_run.error
        inputs = [query_outcome, wrong_outcome_run]
        precomputed = ensemble_state.model_copy(deep=True)
        precomputed.params.pop("causal_query")
        precomputed.params["causal_ensemble_members"] = [
            {
                "structural_causal_model_spec_ref": scm_refs["pc"].model_dump(mode="json"),
                "causal_query_result_ref": run.state.artifacts_index[
                    ARTIFACT_CAUSAL_QUERY_RESULT_REF
                ].model_dump(mode="json"),
            }
            for run in inputs
        ]
        rejected_scope = RunCausalEnsembleNode().execute(ctx, precomputed)
        assert rejected_scope.status == "ok", rejected_scope.error
        withheld_envelope = load_uncertainty_envelope(
            _ensure_ir_artifact_store(reader_store),
            rejected_scope.state.artifacts_index[ARTIFACT_CAUSAL_ENVELOPE_REF],
        )
        assert withheld_envelope.metadata["empty_estimates"]
        withheld_range = withheld_envelope.metadata["conditional_model_comparison"]
        assert withheld_range["status"] == "scope_unmatched"
        assert withheld_range["range"] is None
        assert [item["query"]["outcome_variable"] for item in withheld_range["estimates"]] == [
            "Y",
            "M",
        ]

        precomputed.params["causal_ensemble_members"].pop()
        single_scope = RunCausalEnsembleNode().execute(ctx, precomputed)
        assert single_scope.status == "ok", single_scope.error
        one_model = load_uncertainty_envelope(
            _ensure_ir_artifact_store(reader_store),
            single_scope.state.artifacts_index[ARTIFACT_CAUSAL_ENVELOPE_REF],
        ).metadata["conditional_model_comparison"]
        assert one_model["status"] == "single_model"
        assert one_model["range"] is None
        replayed_one_model_interval = _load_selected_interval(
            SimpleNamespace(store=reader_store),
            single_scope.state.artifacts_index[ARTIFACT_CAUSAL_ENVELOPE_REF].model_dump(
                mode="json"
            ),
            metric_id="Y",
        )
        assert replayed_one_model_interval["gate_eligible"] is False
        assert replayed_one_model_interval["interval_semantics"] == "heuristic_range"
        assert replayed_one_model_interval["metric_id"] == "Y"
        assert replayed_one_model_interval["structural_model_sensitivity"]["status"] == (
            "single_model"
        )
        assert replayed_one_model_interval["structural_model_sensitivity"]["range"] is None
        return

    assert comparison is None

    report_ref = persist_causal_effect_report(
        _ensure_ir_artifact_store(ctx.store),
        CausalEffectReport(
            method=CausalMethod.DOWHY_BACKDOOR,
            status=EstimationStatus.SUCCESS,
            estimand="ATE",
            point_estimate=1.0,
            confidence_interval=(0.9, 1.1),
            inference_method="backdoor.linear_regression",
            sample_size=120,
            n_treated=60,
            n_control=60,
            pre_periods=0,
            post_periods=0,
            method_params={"query_treatment": "X", "query_outcome": "Y"},
        ),
    )
    transport_state = ensemble_outcome.state.model_copy(deep=True)
    transport_state.artifacts_index[ARTIFACT_CAUSAL_REPORT_REF] = report_ref
    transport_state.params["source_context"] = {"context_id": "DE", "income_level": "high"}
    transport_state.params["target_context"] = {
        "context_id": "UA",
        "income_level": "lower_middle",
    }
    transport_state.params["pag_identification_policy"] = "probabilistic"

    transport_outcome = RunTransportabilityNode().execute(ctx, transport_state)
    assert transport_outcome.status == "ok"

    updated_report_ref = transport_outcome.state.artifacts_index[ARTIFACT_CAUSAL_REPORT_REF]
    updated_report = load_causal_effect_report(
        _ensure_ir_artifact_store(ctx.store), updated_report_ref
    )
    assert updated_report.transport_result is not None
    assert updated_report.transport_result.id_confidence_under_pag is not None


def test_transportability_without_verified_source_relation_persists_exact_refusal(
    tmp_path,
) -> None:
    """The current legal gate clears stale PAG confidence and keeps its refusal."""
    from polisyos.ir.analytics.causal_graph import persist_causal_graph_model
    from polisyos.ir.analytics.transportability import load_transportability_result
    from polisyos.scientist.nodes.builtins.state_keys import (
        ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF,
        ARTIFACT_TRANSPORTABILITY_RESULT_REF,
    )

    run_id = "R_phase14_source_relation_refusal"
    ctx = _build_ctx(tmp_path, run_id=run_id)
    report_ref = persist_causal_effect_report(
        _ensure_ir_artifact_store(ctx.store),
        CausalEffectReport(
            method=CausalMethod.DOWHY_BACKDOOR,
            status=EstimationStatus.SUCCESS,
            estimand="ATE",
            point_estimate=1.0,
            confidence_interval=(0.9, 1.1),
            inference_method="backdoor.linear_regression",
            sample_size=120,
            n_treated=60,
            n_control=60,
            pre_periods=0,
            post_periods=0,
            method_params={"treatment": "X", "outcome": "Y"},
        ),
    )
    graph_ref = persist_causal_graph_model(
        _ensure_ir_artifact_store(ctx.store), _diamond_graph("pc")
    )
    transport_state = ExperimentState(
        run_id=run_id,
        artifacts_index={
            ARTIFACT_CAUSAL_REPORT_REF: report_ref,
            ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF: graph_ref,
        },
        params={
            "source_context": {"context_id": "DE", "income_level": "high"},
            "target_context": {"context_id": "UA", "income_level": "lower_middle"},
            "pag_identification_policy": "probabilistic",
            "transportability_id_confidence_under_pag": 0.91,
        },
    )

    outcome = RunTransportabilityNode().execute(ctx, transport_state)

    assert outcome.status == "ok", outcome.error
    assert transport_state.params["transportability_id_confidence_under_pag"] == Decimal("0.91")
    assert "transportability_id_confidence_under_pag" not in outcome.state.params
    transport_ref = outcome.state.artifacts_index[ARTIFACT_TRANSPORTABILITY_RESULT_REF]
    transport = load_transportability_result(_ensure_ir_artifact_store(ctx.store), transport_ref)
    assert transport.status.value == "unsupported"
    assert transport.transport_mode.value == "none"
    assert transport.unsupported_reason == "legal_source_relation_verification_not_established"
    assert transport.metadata["legal_source_relation_refusal"] == {
        "code": "legal_source_relation_verification_not_established",
        "status": "verification_missing",
    }
    assert transport.id_confidence_under_pag is None
    assert transport.final_confidence == 0.0
    assert transport.feasible is False


def test_phase14_declared_dag_transport_candidate_distinguishes_selection_coverage(
    tmp_path,
) -> None:
    """Exercise the mathematical candidate path without asserting legal readiness.

    The declared DAG is a small partial causal graph: X causes Y and N is outside
    that path. A shift on N is removable by recomputed S-admissibility; a shift on
    Y is not. These synthetic declarations are not source-relation evidence or
    permission to use the result for a policy action.
    """
    from polisyos.ir.analytics.transportability import load_transportability_result
    from polisyos.ir.observation.bundles import TransportabilityCheckBundle
    from polisyos.ir.registry.refs import TransportabilityResultRef
    from polisyos.scientist.methods.causal.readiness import TransportabilityChecker

    ctx = _build_ctx(tmp_path, run_id="R_phase14_math_candidate_transport")
    graph = CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=["X", "N", "Y"],
        edges=[CausalEdge(src="X", dst="Y")],
        discovery_method="declared_partial_candidate",
    )
    check_notes = [
        "Declared synthetic graph condition for mathematical candidate coverage only.",
        "No verified source relation or policy permission is asserted.",
    ]
    bundle = TransportabilityCheckBundle(
        checks=[
            {
                "check_id": "irrelevant_selection_shift",
                "treatment": "X",
                "outcome": "Y",
                "source_regime_id": "source",
                "target_regime_id": "target",
                "source_context": {"context_id": "source"},
                "target_context": {"context_id": "target"},
                "explicit_s_nodes": [
                    {
                        "target_variable": "N",
                        "context_dimension": "declared_test_shift",
                        "source_value": 0.0,
                        "target_value": 1.0,
                        "delta": 1.0,
                        "severity": "high",
                    }
                ],
                "notes": check_notes,
            },
            {
                "check_id": "outcome_mechanism_shift",
                "treatment": "X",
                "outcome": "Y",
                "source_regime_id": "source",
                "target_regime_id": "target",
                "source_context": {"context_id": "source"},
                "target_context": {"context_id": "target"},
                "explicit_s_nodes": [
                    {
                        "target_variable": "Y",
                        "context_dimension": "declared_test_shift",
                        "source_value": 0.0,
                        "target_value": 1.0,
                        "delta": 1.0,
                        "severity": "high",
                    }
                ],
                "notes": check_notes,
            },
        ]
    )

    entries = {
        entry.check_id: entry
        for entry in TransportabilityChecker(graph=graph, store=ctx.store).run(bundle)
    }

    candidate = entries["irrelevant_selection_shift"]
    assert candidate.cross_regime is True
    assert candidate.status == "identified"
    assert candidate.identification_engine == "tr_s_admissibility_source_id_v1"
    assert any(
        "identified through transport_engine s_admissibility_source_id_v1" in step
        for step in candidate.trace
    )
    assert candidate.result_ref is not None
    candidate_result = load_transportability_result(
        _ensure_ir_artifact_store(ctx.store),
        TransportabilityResultRef.model_validate(candidate.result_ref.model_dump(mode="json")),
    )
    assert candidate_result.status.value == "identified"
    assert candidate_result.estimand_ast is not None

    blocked = entries["outcome_mechanism_shift"]
    assert blocked.cross_regime is True
    assert blocked.status == "blocked"
    assert blocked.blocking_s_nodes == ["Y"]
    assert blocked.result_ref is not None
    blocked_result = load_transportability_result(
        _ensure_ir_artifact_store(ctx.store),
        TransportabilityResultRef.model_validate(blocked.result_ref.model_dump(mode="json")),
    )
    assert blocked_result.status.value == "unsupported"
    assert blocked_result.transport_mode.value == "none"
    assert blocked_result.unsupported_reason is not None
