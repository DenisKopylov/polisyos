from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.ir.analytics.causal import build_data_readiness_report
from polisyos.scientist.methods.autotune.models import persist_benchmark_evaluation
from polisyos.scientist.methods.autotune.registry import ChampionRegistry
from polisyos.scientist.methods.search.judge_stack import (
    JudgeInputBundle,
    JudgeName,
    JudgeStack,
    PolicyPromotionCoordinator,
)
from polisyos.scientist.orchestration.engine.budget import BudgetLimit, BudgetState
from polisyos.scientist.policy_design.schema import persist_policy_candidate_schema
from polisyos.scientist.replay.verification import load_replay_verification_report
from tests.unit.scientist.search.test_phase_b_policy_runtime import (
    _benchmark,
    _candidate,
    _causal_effect_report,
    _cross_graph_profile,
    _distributional_report,
    _evaluation_vector,
    _persist_replay_support,
    _prior_knowledge_bundle,
    _uncertainty,
)


def _phase2_bundle(
    tmp_path,
    monkeypatch,
    *,
    artifact_family: str,
    estimator_name: str,
    query_type: str,
    store: FileSystemCAS | None = None,
    run_id: str = "policy_promotion",
) -> JudgeInputBundle:
    selected_store = store if store is not None else FileSystemCAS(tmp_path / "cas")
    registry = ChampionRegistry(root=tmp_path / "search_registry", store=selected_store)
    coordinator = PolicyPromotionCoordinator(champion_registry=registry, store=selected_store)

    candidate = _candidate(evidence_depth="replicated")
    candidate_ref = persist_policy_candidate_schema(
        selected_store, candidate, return_selected_profile=True
    )
    selection_eval, hidden_holdout = _benchmark(candidate_ref, holdout_score=0.94)
    evaluation_ref = persist_benchmark_evaluation(
        selected_store, selection_eval, return_selected_profile=True
    )
    replay_ref, replay_verification_ref = _persist_replay_support(
        selected_store,
        candidate_ref=candidate_ref,
        evaluation_ref=evaluation_ref,
        monkeypatch=monkeypatch,
        run_id=run_id,
    )
    replay_verification_report = load_replay_verification_report(
        selected_store, replay_verification_ref
    )

    return coordinator.build_input_bundle(
        candidate=candidate,
        benchmark_evaluation=selection_eval,
        hidden_holdout_evaluation=hidden_holdout,
        evaluation_vector=_evaluation_vector(candidate),
        distributional_report=_distributional_report(),
        causal_effect_report=_causal_effect_report(),
        data_readiness_report=build_data_readiness_report(
            sample_size=120,
            measurement_quality="known_good",
            fallback_data_available=True,
        ),
        artifact_family=artifact_family,
        estimator_name=estimator_name,
        query_type=query_type,
        cross_graph_profile=_cross_graph_profile(),
        prior_knowledge_bundle=_prior_knowledge_bundle(status="ok", coverage_complete=True),
        governance_report={"verdict": "approve", "issues": []},
        uncertainty_envelope=_uncertainty(0.1),
        replay_bundle_ref=replay_ref,
        replay_verification_ref=replay_verification_ref,
        replay_verification_report=replay_verification_report,
        budget_state=BudgetState(
            limits={"run": BudgetLimit(key="run", max_usd=Decimal("10.0"))},
            spent={"run": Decimal("1.0")},
        ),
        candidate_ref=candidate_ref,
        evaluation_ref=evaluation_ref,
        state={
            "checkpoints": [
                {"stage": "data_loaded", "timestamp": "2026-03-25T10:00:00Z"},
                {"stage": "estimation_complete", "timestamp": "2026-03-25T10:01:00Z"},
            ],
            "verified_claims": [{"source_ref": "source:1", "confidence": 0.9}],
            "data_sources": [{"name": "dataset", "last_updated": "2026-03-01T00:00:00+00:00"}],
            "knowledge_metadata": {"last_updated": "2026-03-01T00:00:00+00:00"},
            "pii_scan_results": {"max_severity": "none", "total_entities_found": 0},
            "audit_lineage_complete": True,
        },
        run_id=run_id,
        compute_cost_usd=1.0,
        replay_cost_usd=0.5,
        expected_improvement=2.0,
        timeout_risk=0.1,
    )


def _phase5_judge_inputs(
    store: FileSystemCAS,
    run_id: str,
    tmp_path: Path,
    monkeypatch,
) -> dict[str, object]:
    """Return a JSON-round-tripped, full-estimation judge bundle over selected CAS refs."""
    from polisyos.scientist.orchestration.workflows import builder as workflow_builder

    live_workflow = workflow_builder.run_selected_workflow
    with monkeypatch.context() as patch:
        bundle = _phase2_bundle(
            tmp_path,
            patch,
            artifact_family="econometrics_frontier",
            estimator_name="high_dimensional_post_selection_iv",
            query_type="post_selection_inference",
            store=store,
            run_id=run_id,
        )
        measured_replay = workflow_builder.run_selected_workflow

    # The verifier runs the controlled reference workload again on every
    # read. Never replace the actual packet or report workflow.
    def run_with_measured_replay(*args, **kwargs):
        state = kwargs.get("initial_state")
        if state is not None and state.params.get("replay_mode") is True:
            return measured_replay(*args, **kwargs)
        return live_workflow(*args, **kwargs)

    monkeypatch.setattr(workflow_builder, "run_selected_workflow", run_with_measured_replay)
    assert bundle.effective_claim_mode() == "estimation"
    for ref in (bundle.candidate_ref, bundle.evaluation_ref, bundle.replay_bundle_ref):
        assert ref is not None
        assert ref.manifest_profile_sha256 is not None
    return json.loads(bundle.model_dump_json())


def test_phase2_econometrics_frontier_six_judge_promote(tmp_path, monkeypatch) -> None:
    verdict = JudgeStack(store=FileSystemCAS(tmp_path / "cas")).evaluate(
        _phase2_bundle(
            tmp_path,
            monkeypatch,
            artifact_family="econometrics_frontier",
            estimator_name="high_dimensional_post_selection_iv",
            query_type="post_selection_inference",
        )
    )

    assert verdict.composite_decision == "promote"


def test_phase5_preflight_evaluates_and_passes_all_six_judges(tmp_path, monkeypatch) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    verdict = JudgeStack(store=store).evaluate_phase5_preflight(
        _phase2_bundle(
            tmp_path,
            monkeypatch,
            artifact_family="econometrics_frontier",
            estimator_name="high_dimensional_post_selection_iv",
            query_type="post_selection_inference",
            store=store,
        )
    )

    assert set(verdict.per_judge) == {judge.value for judge in JudgeName}
    assert all(judge_status.passed for judge_status in verdict.per_judge.values())
    assert verdict.composite_decision == "promote"
    assert not verdict.blocking_failures


def test_phase2_distributional_frontier_six_judge_promote(tmp_path, monkeypatch) -> None:
    verdict = JudgeStack(store=FileSystemCAS(tmp_path / "cas")).evaluate(
        _phase2_bundle(
            tmp_path,
            monkeypatch,
            artifact_family="distributional_frontier",
            estimator_name="distributional_bounds_engine",
            query_type="partial_identification",
        )
    )

    assert verdict.composite_decision == "promote"


def test_phase2_mobility_frontier_six_judge_promote(tmp_path, monkeypatch) -> None:
    verdict = JudgeStack(store=FileSystemCAS(tmp_path / "cas")).evaluate(
        _phase2_bundle(
            tmp_path,
            monkeypatch,
            artifact_family="mobility_frontier",
            estimator_name="attrition_adjusted_transition_matrix",
            query_type="mobility_under_attrition",
        )
    )

    assert verdict.composite_decision == "promote"


def test_phase2_network_identification_six_judge_promote(tmp_path, monkeypatch) -> None:
    verdict = JudgeStack(store=FileSystemCAS(tmp_path / "cas")).evaluate(
        _phase2_bundle(
            tmp_path,
            monkeypatch,
            artifact_family="network_identification",
            estimator_name="network_missingness_frontier",
            query_type="partial_observability_bounds",
        )
    )

    assert verdict.composite_decision == "promote"


def test_phase2_spatial_identification_six_judge_promote(tmp_path, monkeypatch) -> None:
    verdict = JudgeStack(store=FileSystemCAS(tmp_path / "cas")).evaluate(
        _phase2_bundle(
            tmp_path,
            monkeypatch,
            artifact_family="spatial_identification",
            estimator_name="spatial_interference_frontier",
            query_type="maup_and_interference_identification",
        )
    )

    assert verdict.composite_decision == "promote"
