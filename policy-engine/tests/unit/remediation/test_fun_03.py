"""FUN-03 regression witnesses for calibration and promotion boundaries."""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run.context import RunContext
from polisyos.ir import UncertaintyType
from polisyos.ir.governance.policy_spec import PolicySpec
from polisyos.ir.governance.problem_frame import ProblemDomain, ProblemFrame
from polisyos.ir.model_layer.model_spec import ModelSpec
from polisyos.ir.trinity import TrinityBundle
from polisyos.scientist.evidence.sources import EvidenceSourcesConfig
from polisyos.scientist.methods.search.calibration_report import (
    FunnelCalibrationReport,
    build_calibration_report,
    load_funnel_calibration_report,
    persist_funnel_calibration_report,
)
from polisyos.scientist.methods.search.funnel.level6_promotion import (
    Level6PromotionStage,
)
from polisyos.scientist.methods.search.funnel.orchestrator import FunnelOrchestrator
from polisyos.scientist.methods.search.funnel.types import (
    FunnelStage,
    FunnelStageResult,
    UncertaintyEnvelope,
    UncertaintyEstimate,
)
from polisyos.scientist.methods.search.objective import GDPGrowthObjective, ObjectiveScoreStatus
from polisyos.scientist.methods.search.stages import CorrelationTracker, StageResult
from polisyos.scientist.nodes.builtins.decide import run_policy_blueprint_runtime as runtime
from polisyos.scientist.nodes.builtins.decide.policy_runtime_request import PolicyRuntimeRequest
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.policy_design.objectives import PolicyEvaluationVector
from polisyos.scientist.policy_design.schema import (
    PolicyCandidateSchema,
    persist_policy_candidate_schema,
)


def _stage(
    level: int,
    result: FunnelStageResult,
) -> MagicMock:
    stage = MagicMock(spec=FunnelStage)
    stage.fidelity_level = level
    stage.stage_name = result.stage_name
    stage.estimated_cost_usd = 0.1
    stage.evaluate.return_value = result
    return stage


def _envelope(*, statistical: float, model: float) -> UncertaintyEnvelope:
    envelope = UncertaintyEnvelope.unknown(source="FUN-03 witness")
    return envelope.with_update(
        UncertaintyType.STATISTICAL,
        UncertaintyEstimate(
            level=statistical,
            source="same-scope statistical witness",
            quantification_method="test_measurement",
            is_reducible=True,
        ),
    ).with_update(
        UncertaintyType.MODEL,
        UncertaintyEstimate(
            level=model,
            source="independent model-risk witness",
            quantification_method="test_measurement",
            is_reducible=True,
        ),
    )


def _stage_result(level: int, envelope: UncertaintyEnvelope) -> FunnelStageResult:
    source = {"gdp_change": 0.5, "metric_units": {"gdp_change": "fraction"}}
    score = GDPGrowthObjective(expected_unit="fraction").evaluate(source)
    return FunnelStageResult(
        policy_candidate={"candidate_id": "fun-03"},
        objective_value=score.raw_value,
        is_promising=True,
        score_status=score.score_status,
        score_assessment=score.score_assessment,
        simulation_results=source,
        stage_name=f"L{level}",
        uncertainty_envelope=envelope,
        fidelity_level=level,
    )


def _uncertainty_level(payload: dict[str, Any], uncertainty_type: UncertaintyType) -> float:
    return float(payload["uncertainties"][uncertainty_type.value]["level"])


def _artifact_ref(hex_digit: str) -> ArtifactRef:
    return ArtifactRef(
        artifact_id=f"sha256:{hex_digit * 64}",
        kind="test",
        media_type="application/json",
    )


def _policy_candidate() -> PolicyCandidateSchema:
    return PolicyCandidateSchema.from_trinity_bundle(
        TrinityBundle(
            problem_frame=ProblemFrame(
                problem_id="problem_fun_03",
                domain=ProblemDomain.FISCAL,
            ),
            policy_spec=PolicySpec(policy_id="policy_fun_03"),
            model_spec=ModelSpec(
                model_id="model_fun_03",
                data_snapshot_ref="sha256:" + "1" * 64,
            ),
        ),
        candidate_id="candidate_fun_03",
    )


def test_unbound_refinement_is_unavailable_while_history_keeps_unknown_risk() -> None:
    historical_unknown = UncertaintyEnvelope.unknown(source="deterministic gate")
    refined = _envelope(statistical=0.1, model=0.8)

    orchestrator = FunnelOrchestrator(
        [
            _stage(0, _stage_result(0, historical_unknown)),
            _stage(4, _stage_result(4, refined)),
        ]
    )
    ticket = orchestrator.submit({"candidate_id": "fun-03"}, {"domain": "same-scope"})
    outcome = orchestrator.advance(ticket, policy="full")

    assert outcome.uncertainty_envelope.uncertainties[UncertaintyType.STATISTICAL].level == 1.0
    current = outcome.final_result
    assert current is not None
    assert current.uncertainty_envelope.uncertainties[
        UncertaintyType.STATISTICAL
    ].level == pytest.approx(0.1)
    assert current.uncertainty_envelope.uncertainties[UncertaintyType.MODEL].level == pytest.approx(
        0.8
    )
    assert (
        _uncertainty_level(
            current.feedback["uncertainty_historical_max"], UncertaintyType.STATISTICAL
        )
        == 1.0
    )
    # Identical domain text and a lower last-stage number do not supply a
    # producer-owned permitted refinement relation. The stage diagnostic is
    # retained above; it must not become a bound current scientific result.
    assert current.feedback["uncertainty_current"] is None
    assert current.feedback["uncertainty_current_status"] == "not_established"
    assert outcome.search_uncertainty_current_read is None
    assert outcome.uncertainty_intake_failures == ["pre_dispatch_owner_context_or_store_missing"]
    assert outcome.stage_results[4].feedback["uncertainty_current"] is None
    assert "source_owned_interval" not in outcome.stage_results[4].feedback


@pytest.mark.parametrize(
    "scope_key",
    ["subject_id", "value_slot", "input_signature", "procedure_id", "population_scope"],
)
def test_scope_identity_prevents_cross_scope_continuation(scope_key: str) -> None:
    historical_unknown = UncertaintyEnvelope.unknown(source="scope A not assessed")
    refined = _envelope(statistical=0.1, model=0.8)
    stage = _stage(4, _stage_result(4, historical_unknown))
    stage.evaluate.side_effect = [
        _stage_result(4, historical_unknown),
        _stage_result(4, refined),
    ]
    orchestrator = FunnelOrchestrator([stage])
    candidate = {"candidate_id": "fun-03"}
    scope_a = {
        "subject_id": "subject-a",
        "value_slot": "value-a",
        "input_signature": "inputs-a",
        "procedure_id": "procedure-a",
        "population_scope": "population-a",
    }
    scope_b = {**scope_a, scope_key: f"{scope_a[scope_key]}-other"}

    ticket_a = orchestrator.submit(candidate, scope_a)
    outcome_a = orchestrator.advance(ticket_a, policy="full")
    ticket_b = orchestrator.submit(candidate, scope_b)

    assert ticket_b is not ticket_a
    assert ticket_b.stage_results == {}
    outcome_b = orchestrator.advance(ticket_b, policy="full")
    assert stage.evaluate.call_count == 2
    assert outcome_a.uncertainty_envelope.uncertainties[UncertaintyType.STATISTICAL].level == 1.0
    assert outcome_b.final_result is not None
    assert outcome_b.final_result.uncertainty_envelope.uncertainties[
        UncertaintyType.STATISTICAL
    ].level == pytest.approx(0.1)


def test_empty_tracker_has_one_explicit_not_established_routing_state() -> None:
    tracker = CorrelationTracker()

    metrics = tracker.compute_metrics()

    assert metrics["sample_count"] == 0
    assert metrics["calibration_state"] == "not_established"
    assert metrics["routing_mode"] == tracker.routing_mode()
    assert metrics["routing_mode"] == "no_promotion"
    assert metrics["promotion_ban_active"] is False
    assert tracker.drift_alerts() == []
    assert metrics["false_negative_rate"] == 0.0
    assert metrics["legacy_metrics_v1"]["false_negative_rate"] == 0.0
    assert metrics["descriptive_metrics"]["qualification_status"] == "insufficient_evidence"
    false_omission = metrics["descriptive_metrics"]["full_window"]["metrics"]["false_omission_rate"]
    assert false_omission["value"] is None
    assert false_omission["status"] == "unavailable"
    assert false_omission["reason"] == "zero_denominator"
    spearman = metrics["descriptive_metrics"]["full_window"]["metrics"]["spearman_correlation"]
    assert spearman["value"] is None
    assert spearman["status"] == "insufficient_window"


def test_persisted_empty_report_fails_closed_over_stale_normal_mode(tmp_path) -> None:
    state = ExperimentState(run_id="fun-03-report-run")
    store = FileSystemCAS(tmp_path / ".polisyos")
    report = FunnelCalibrationReport(
        current_mode="normal",
        routing_health={"sample_count": 0, "promotion_ban_active": False},
    )
    report_ref = persist_funnel_calibration_report(store, report)
    loaded_report = load_funnel_calibration_report(store, report_ref)

    metrics = runtime._resolve_runtime_correlation_metrics(state, loaded_report)

    assert metrics["sample_count"] == 0
    assert metrics["calibration_state"] == "not_established"
    assert metrics["routing_mode"] == "no_promotion"
    assert (
        runtime._resolve_degradation_mode(
            state,
            calibration_report=loaded_report,
        )
        == "no_promotion"
    )


def test_ensure_calibration_report_keeps_unbound_state_metrics_advisory(tmp_path) -> None:
    run_id = "fun-03-state-only-calibration"
    store = FileSystemCAS(tmp_path / ".polisyos")
    registry = build_default_registry_bundle(store)
    run = RunContext.start(store=store, registry_bundle=registry.bundle_ref, run_id=run_id)
    ctx = ExecutionContext(
        store=store,
        run=run,
        logger=logging.getLogger(f"test.{run_id}"),
    )

    tracker = CorrelationTracker()
    for index, score in enumerate((1.0, 2.0, 3.0)):
        tracker.record(
            StageResult(
                policy_candidate={},
                objective_value=1.0,
                predicted_score=score,
                is_promising=True,
                stage_name="L2",
            ),
            StageResult(
                policy_candidate={},
                objective_value=1.0,
                actual_score=score,
                is_promising=True,
                stage_name="L4",
            ),
            f"state-only-{index}",
        )
    state_metrics = tracker.compute_metrics()
    assert state_metrics["sample_count"] == 3
    assert state_metrics["routing_mode"] == "normal"

    state = ExperimentState(
        run_id=run_id,
        params={"correlation_metrics": state_metrics},
    )
    report_ref = runtime._ensure_calibration_report(ctx, state)
    fresh_report = load_funnel_calibration_report(FileSystemCAS(tmp_path / ".polisyos"), report_ref)

    advisory = fresh_report.metadata["state_correlation_metrics_advisory"]
    assert advisory["contract_version"] == "1.0"
    assert advisory["authority"] == "advisory_only"
    assert advisory["binding_status"] == "not_bound_to_report_tracker_snapshot"
    assert advisory["metrics"]["sample_count"] == 3
    assert advisory["metrics"]["routing_mode"] == "normal"
    assert fresh_report.current_mode == "no_promotion"
    assert fresh_report.routing_health["sample_count"] == 0
    assert fresh_report.metadata["correlation_tracker_snapshot"]["records"] == []
    assert (
        fresh_report.routing_health["descriptive_metrics"]["qualification_status"]
        == "insufficient_evidence"
    )

    fresh_metrics = runtime._resolve_runtime_correlation_metrics(
        ExperimentState(run_id="fun-03-fresh-state-only-reader"),
        fresh_report,
    )
    assert fresh_metrics["sample_count"] == 0
    assert fresh_metrics["calibration_state"] == "not_established"
    assert fresh_metrics["routing_mode"] == "no_promotion"
    assert fresh_metrics["state_correlation_metrics_advisory"] == advisory
    assert (
        runtime._resolve_degradation_mode(
            ExperimentState(run_id="fun-03-fresh-state-only-degradation"),
            calibration_report=fresh_report,
        )
        == "no_promotion"
    )


@pytest.mark.parametrize(
    ("report_pairs", "expected_status"),
    [
        (((1.0, 1.0),), "insufficient_window"),
        (((1.0, 2.0), (1.0, 3.0), (1.0, 4.0)), "undefined_variation"),
    ],
)
def test_same_state_runtime_uses_fresh_v2_report_for_promotion_budget(
    tmp_path,
    monkeypatch,
    report_pairs: tuple[tuple[float, float], ...],
    expected_status: str,
) -> None:
    actual_metrics_resolver = runtime._resolve_runtime_correlation_metrics
    actual_mode_resolver = runtime._resolve_degradation_mode
    harness = _install_actual_runtime_node_dependencies(monkeypatch, tmp_path, mode="normal")

    def record_pairs(pairs: tuple[tuple[float, float], ...], prefix: str) -> CorrelationTracker:
        tracker = CorrelationTracker()
        for index, (predicted, actual) in enumerate(pairs):
            tracker.record(
                StageResult(
                    policy_candidate={},
                    objective_value=1.0,
                    predicted_score=predicted,
                    is_promising=True,
                    stage_name="L2",
                ),
                StageResult(
                    policy_candidate={},
                    objective_value=1.0,
                    actual_score=actual,
                    is_promising=True,
                    stage_name="L4",
                ),
                f"{prefix}-{index}",
            )
        return tracker

    state_tracker = record_pairs(((1.0, 1.0), (2.0, 2.0), (3.0, 3.0)), "spoofed-normal")
    state_metrics = state_tracker.compute_metrics()
    assert state_metrics["routing_mode"] == "normal"
    assert state_metrics["sample_count"] == 3
    harness["state"].params["correlation_metrics"] = state_metrics
    monkeypatch.setattr(runtime, "_resolve_runtime_correlation_metrics", actual_metrics_resolver)
    monkeypatch.setattr(runtime, "_resolve_degradation_mode", actual_mode_resolver)

    report_tracker = record_pairs(report_pairs, "canonical-short-or-constant")
    report_ref = persist_funnel_calibration_report(
        harness["store"],
        build_calibration_report(correlation_tracker=report_tracker),
    )
    fresh_report = load_funnel_calibration_report(harness["store"], report_ref)
    report_metrics = fresh_report.routing_health["descriptive_metrics"]
    rolling_spearman = report_metrics["rolling_window"]["metrics"]["spearman_correlation"]
    assert rolling_spearman["status"] == expected_status
    assert fresh_report.current_mode == "no_promotion"

    # This direct check isolates the calibration decision from independent
    # missing-evidence gates in the full runtime's benchmark preparation.
    resolved = actual_metrics_resolver(harness["state"], fresh_report)
    assert resolved["sample_count"] == len(report_pairs)
    assert resolved["calibration_state"] == "not_established"
    assert resolved["routing_mode"] == "no_promotion"
    assert resolved["state_correlation_metrics_advisory"]["authority"] == "advisory_only"
    assert resolved["state_correlation_metrics_advisory"]["metrics"]["routing_mode"] == "normal"
    assert actual_mode_resolver(harness["state"], calibration_report=fresh_report) == "no_promotion"

    monkeypatch.setattr(runtime, "load_funnel_calibration_report", lambda *_args: fresh_report)
    run_funnel = runtime.run_runtime_funnel
    observed_contexts: list[dict[str, Any]] = []

    def observe_effective_write_budget(session) -> Any:
        assert session.degradation_mode == "no_promotion"
        assert session.funnel_context["promotion_write_allowed"] is False
        assert session.funnel_context["correlation_metrics"]["sample_count"] == len(report_pairs)
        assert (
            session.funnel_context["correlation_metrics"]["state_correlation_metrics_advisory"]
            == resolved["state_correlation_metrics_advisory"]
        )
        observed_contexts.append(session.funnel_context)
        return run_funnel(session)

    monkeypatch.setattr(runtime, "run_runtime_funnel", observe_effective_write_budget)
    outcome = runtime.RunPolicyBlueprintRuntimeNode().execute(harness["ctx"], harness["state"])

    assert outcome.status == "ok"
    assert observed_contexts
    assert harness["runner_calls"] == []
    assert harness["promotion_writes"] == []
    assert outcome.state.params["_funnel_outcome"]["stage_results"]["6"]["terminal_action"] == (
        "defer_to_human"
    )


@pytest.mark.parametrize(
    ("score_pairs", "expected_status"),
    [
        (((1.0, 1.0),), "insufficient_window"),
        (((1.0, 2.0), (1.0, 3.0), (1.0, 4.0)), "undefined_variation"),
        (((1.0, 1.0), (2.0, 2.0), (3.0, 3.0)), "observed"),
    ],
)
def test_fresh_runtime_consumers_follow_v2_measurement_state(
    tmp_path,
    score_pairs: tuple[tuple[float, float], ...],
    expected_status: str,
) -> None:
    tracker = CorrelationTracker()
    for index, (score_a, score_b) in enumerate(score_pairs):
        tracker.record(
            StageResult(
                policy_candidate={},
                objective_value=1.0,
                predicted_score=score_a,
                is_promising=True,
                stage_name="L2",
            ),
            StageResult(
                policy_candidate={},
                objective_value=1.0,
                actual_score=score_b,
                is_promising=True,
                stage_name="L4",
            ),
            f"runtime-consumer-{index}",
        )

    tracker_metrics = tracker.compute_metrics()
    spearman = tracker_metrics["descriptive_metrics"]["rolling_window"]["metrics"][
        "spearman_correlation"
    ]
    assert spearman["status"] == expected_status
    expected_calibration_state = "observed" if expected_status == "observed" else "not_established"
    expected_routing_mode = "normal" if expected_status == "observed" else "no_promotion"
    assert tracker_metrics["calibration_state"] == expected_calibration_state
    assert tracker_metrics["routing_mode"] == expected_routing_mode

    store = FileSystemCAS(tmp_path / ".polisyos")
    report = build_calibration_report(correlation_tracker=tracker)
    assert report.routing_health["descriptive_metrics"]["qualification_status"] == (
        "insufficient_evidence"
    )
    report_ref = persist_funnel_calibration_report(
        store,
        report,
    )
    fresh_report = load_funnel_calibration_report(FileSystemCAS(tmp_path / ".polisyos"), report_ref)
    report_metrics = runtime._resolve_runtime_correlation_metrics(
        ExperimentState(run_id="fun-03-v2-report-consumer"),
        fresh_report,
    )
    assert report_metrics["calibration_state"] == expected_calibration_state
    assert report_metrics["routing_mode"] == expected_routing_mode
    assert (
        runtime._resolve_degradation_mode(
            ExperimentState(run_id="fun-03-v2-report-degradation"),
            calibration_report=fresh_report,
        )
        == expected_routing_mode
    )

    state = ExperimentState(run_id="fun-03-v2-state-consumer")
    state.params["correlation_metrics"] = tracker_metrics
    state_metrics = runtime._resolve_runtime_correlation_metrics(state, None)
    assert state_metrics["calibration_state"] == expected_calibration_state
    assert state_metrics["routing_mode"] == expected_routing_mode


def test_fresh_runtime_consumer_preserves_observed_legacy_calibration() -> None:
    report = FunnelCalibrationReport(
        schema_version="1.1",
        current_mode="normal",
        routing_health={"sample_count": 3},
    )

    metrics = runtime._resolve_runtime_correlation_metrics(
        ExperimentState(run_id="fun-03-legacy-report-consumer"),
        report,
    )

    assert metrics["calibration_state"] == "observed"
    assert metrics["routing_mode"] == "normal"


def test_statistically_bad_tracker_is_observed_drift_not_empty_state() -> None:
    tracker = CorrelationTracker(drift_window_size=5)
    for index in range(5):
        tracker.record(
            MagicMock(
                predicted_score=float(index), objective_value=float(index), is_promising=True
            ),
            MagicMock(
                actual_score=float(5 - index),
                objective_value=float(5 - index),
                is_promising=True,
            ),
            f"fun-03-{index}",
        )

    metrics = tracker.compute_metrics()

    assert metrics["calibration_state"] == "observed"
    assert metrics["sample_count"] == 5
    assert metrics["routing_mode"] == "no_promotion"
    assert tracker.promotion_ban_active() is True
    assert metrics["legacy_metrics_v1"]["spearman_correlation"] == pytest.approx(-1.0)
    descriptive_spearman = metrics["descriptive_metrics"]["full_window"]["metrics"][
        "spearman_correlation"
    ]
    assert descriptive_spearman["value"] == pytest.approx(-1.0)
    assert descriptive_spearman["status"] == "observed"


def test_level6_degradation_preflight_reads_existing_payload_without_runner() -> None:
    calls: list[str] = []
    payload = {"decision": "complete", "reason": "already calculated"}

    def runner(_candidate: dict[str, Any], _context: dict[str, Any]) -> dict[str, str]:
        calls.append("runner")
        return {"decision": "complete"}

    result = Level6PromotionStage(promotion_runner=runner).evaluate(
        {"candidate_id": "fun-03"},
        {
            "funnel_degradation_mode": "no_promotion",
            "promotion_result": payload,
        },
    )

    assert calls == []
    assert result.terminal_action == "defer_to_human"
    assert result.feedback["promotion_result"] == payload
    assert result.feedback["promotion_result_read_only"] is True


def test_level6_owner_recheck_happens_before_effectful_runner() -> None:
    calls: list[str] = []

    def runner(_candidate: dict[str, Any], _context: dict[str, Any]) -> dict[str, str]:
        calls.append("runner")
        return {"decision": "complete"}

    result = Level6PromotionStage(
        promotion_runner=runner,
        promotion_owner_recheck=lambda _candidate, _context: False,
    ).evaluate({"candidate_id": "fun-03"}, {"funnel_degradation_mode": "normal"})

    assert calls == []
    assert result.terminal_action == "defer_to_human"
    assert any(
        card.failure_type == "promotion_owner_recheck_failed" for card in result.failure_cards
    )


def test_level6_normal_true_preflight_does_not_authorize_effectful_runner() -> None:
    calls: list[str] = []

    def recheck(_candidate: dict[str, Any], _context: dict[str, Any]) -> bool:
        calls.append("recheck")
        return True

    def runner(_candidate: dict[str, Any], _context: dict[str, Any]) -> dict[str, str]:
        calls.append("runner")
        return {"decision": "complete"}

    result = Level6PromotionStage(
        promotion_runner=runner,
        promotion_owner_recheck=recheck,
    ).evaluate({"candidate_id": "fun-03"}, {"funnel_degradation_mode": "normal"})

    assert calls == []
    assert result.terminal_action == "defer_to_human"
    assert result.feedback["promotion_admission_status"] == "bridge_missing"


def test_production_owner_recheck_requires_explicit_write_permission(monkeypatch) -> None:
    candidate_ref = _artifact_ref("a")
    evidence_ref = _artifact_ref("b")
    state = ExperimentState(run_id="fun-03-owner-run")

    class _EvidenceBundle:
        def __init__(self, bound_candidate_ref: ArtifactRef) -> None:
            self.candidate_ref = bound_candidate_ref
            self.compatible_runs: list[str] = []

        def assert_compatible_with_run(self, run_id: str) -> None:
            self.compatible_runs.append(run_id)

    bundle = _EvidenceBundle(candidate_ref)
    monkeypatch.setattr(runtime, "load_promotion_evidence_bundle", lambda _store, _ref: bundle)
    context = {
        "funnel_degradation_mode": "normal",
        "policy_candidate_ref": candidate_ref,
        "promotion_evidence_bundle_ref": evidence_ref,
    }
    ctx = MagicMock(store=MagicMock())

    assert runtime._policy_promotion_owner_recheck(ctx, state, candidate_ref, context) is False
    assert (
        runtime._policy_promotion_owner_recheck(
            ctx,
            state,
            candidate_ref,
            {**context, "promotion_write_allowed": False},
        )
        is False
    )
    assert (
        runtime._policy_promotion_owner_recheck(
            ctx,
            state,
            candidate_ref,
            {**context, "promotion_write_allowed": True},
        )
        is True
    )
    assert bundle.compatible_runs == [state.run_id]


def test_orchestrator_honors_persisted_no_promotion_projection_without_tracker() -> None:
    calls: list[str] = []

    def runner(_candidate: dict[str, Any], _context: dict[str, Any]) -> dict[str, str]:
        calls.append("runner")
        return {"decision": "complete"}

    orchestrator = FunnelOrchestrator([Level6PromotionStage(promotion_runner=runner)])
    ticket = orchestrator.submit(
        {"candidate_id": "fun-03"},
        {
            "funnel_degradation_mode": "no_promotion",
            "correlation_metrics": {
                "sample_count": 0,
                "calibration_state": "not_established",
                "routing_mode": "no_promotion",
            },
        },
    )
    outcome = orchestrator.advance(ticket, policy="full")

    assert calls == []
    assert outcome.degradation_mode == "no_promotion"
    assert outcome.final_action == "defer_to_human"


def _install_actual_runtime_node_dependencies(
    monkeypatch,
    tmp_path,
    *,
    mode: str,
    revoke_permission_at_commit: bool = False,
    backend_error: Exception | None = None,
) -> dict[str, Any]:
    """Stub non-funnel boundaries while retaining node, L4, orchestrator, and L6."""
    run_id = f"fun-03-node-{mode}"
    store = FileSystemCAS(tmp_path / run_id)
    registry = build_default_registry_bundle(store)
    run = RunContext.start(store=store, registry_bundle=registry.bundle_ref, run_id=run_id)
    ctx = ExecutionContext(
        store=store,
        run=run,
        logger=logging.getLogger(f"test.{run_id}"),
    )
    state = ExperimentState(
        run_id=run_id,
        params={"policy_mode": True},
        artifacts_index={},
        reports_index={},
    )
    candidate = _policy_candidate()
    candidate_ref = persist_policy_candidate_schema(store, candidate, return_selected_profile=True)
    runtime_request = PolicyRuntimeRequest(
        candidate=candidate,
        candidate_ref=candidate_ref,
        uncertainty_envelope=_envelope(statistical=0.3, model=0.4),
        governance_report=None,
        causal_report=None,
        distributional_report=None,
        cross_graph_profile=None,
        evidence_sources=EvidenceSourcesConfig(),
        simulation_metrics={"policy_value": 0.2},
        ambiguity_certificate=None,
        ambiguity_certificate_ref=None,
        execution_plan_ref=None,
        method_catalog_snapshot_ref=None,
        execution_profile=None,
        causal_method_fqn=None,
        causal_method_params={},
    )
    backend_calls: list[str] = []
    runner_calls: list[str] = []
    owner_checks: list[bool] = []
    promotion_writes: list[dict[str, Any]] = []
    selection_vector = PolicyEvaluationVector(candidate_id=candidate.candidate_id)
    provenance = SimpleNamespace(
        backend_kind="controlled_test_backend",
        promotable_source=True,
        degradation_mode=None,
        source_components=(),
        notes=(),
    )
    selection_artifact = SimpleNamespace(
        evaluation_vector=selection_vector,
        provenance=provenance,
        completed_projection_binding=None,
    )

    class _Backend:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def with_method_metric_projection_basis(self, **_kwargs: Any) -> _Backend:
            return self

        def evaluate(self, _candidate: Any, *, fidelity: str, **_kwargs: Any) -> Any:
            backend_calls.append(fidelity)
            if backend_error is not None:
                raise backend_error
            return SimpleNamespace(
                simulation_results={"gdp_change": 0.2, "gov_balance": 0.0},
                evaluation_vector=PolicyEvaluationVector(
                    candidate_id=_candidate.candidate_id,
                    feasible=True,
                ),
                provenance=provenance,
            )

    class _PassingStage:
        def __init__(self, fidelity_level: int) -> None:
            self._fidelity_level = fidelity_level

        @property
        def fidelity_level(self) -> int:
            return self._fidelity_level

        @property
        def stage_name(self) -> str:
            return f"controlled_L{self._fidelity_level}"

        @property
        def estimated_cost_usd(self) -> float:
            return 0.01

        def evaluate(
            self,
            candidate_payload: dict[str, Any],
            _context: dict[str, Any],
        ) -> FunnelStageResult:
            source = {"gdp_change": 0.0, "metric_units": {"gdp_change": "fraction"}}
            assessment = (
                GDPGrowthObjective(expected_unit="fraction").evaluate(source).score_assessment
            )
            assert assessment is not None
            return FunnelStageResult(
                policy_candidate=candidate_payload,
                objective_value=assessment.value,
                is_promising=True,
                score_status=assessment.status,
                score_assessment=assessment,
                simulation_results=source,
                stage_name=self.stage_name,
                uncertainty_envelope=UncertaintyEnvelope.unknown(
                    source="controlled pre/post-L4 stage"
                ),
                fidelity_level=self.fidelity_level,
                feedback={"verdict": "APPROVE"},
            )

    class _BenchmarkRegistry:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def record_evaluation(self, *_args: Any, **_kwargs: Any) -> None:
            return None

        def resolve_family_bundle(self, *_args: Any, **_kwargs: Any) -> Any:
            return SimpleNamespace(
                hidden_holdout_evaluation_ref=None,
                rotating_challenge_evaluation_refs=[],
            )

        def require_promotion_evidence(self, *_args: Any, **_kwargs: Any) -> list[str]:
            return []

        def record(self, *_args: Any, **_kwargs: Any) -> None:
            return None

    class _VOIScheduler:
        def update_calibration_state(self, _state: dict[str, Any]) -> None:
            return None

        def model_status(self) -> list[Any]:
            return []

        def report_for_decisions(self, **_kwargs: Any) -> Any:
            return SimpleNamespace()

    strategic_output = SimpleNamespace(
        strategic_scm_ref=None,
        strategic_response_bundle_ref=None,
        strategic_response_summary=None,
        warnings=(),
    )
    original_owner_recheck = runtime._policy_promotion_owner_recheck
    original_promotion_runner = runtime._policy_promotion_runner

    def observe_owner_recheck(
        owner_ctx: Any,
        owner_state: ExperimentState,
        owner_candidate_ref: ArtifactRef,
        owner_context: dict[str, Any],
    ) -> bool:
        owner_checks.append(owner_context.get("promotion_write_allowed") is True)
        return original_owner_recheck(
            owner_ctx,
            owner_state,
            owner_candidate_ref,
            owner_context,
        )

    def observe_promotion_runner(
        owner_ctx: Any,
        owner_state: ExperimentState,
        owner_candidate: PolicyCandidateSchema,
        owner_candidate_ref: ArtifactRef,
        owner_context: dict[str, Any],
    ) -> Any:
        runner_calls.append("runner")
        return original_promotion_runner(
            owner_ctx,
            owner_state,
            owner_candidate,
            owner_candidate_ref,
            owner_context,
        )

    def extract_level4_evaluation(
        _owner_ctx: Any,
        *,
        candidate_ref: ArtifactRef,
        context: dict[str, Any],
    ) -> tuple[object, ArtifactRef]:
        if revoke_permission_at_commit:
            context["promotion_write_allowed"] = False
        return object(), candidate_ref

    replacements: dict[str, Any] = {
        "_is_policy_mode": lambda _state: True,
        "resolve_policy_runtime_request": lambda *_args: runtime_request,
        "_resolve_policy_runtime_source_statuses": lambda **_kwargs: {},
        "ProductionPolicyEvaluationBackend": _Backend,
        "_world_model_record_from_state": lambda _state: None,
        "policy_runtime_input_signature": lambda **_kwargs: "controlled-input-signature",
        "build_policy_runtime_evaluation": lambda *_args, **_kwargs: selection_artifact,
        "_resolve_existing_strategic_output": lambda _state: strategic_output,
        "_build_runtime_abstraction_metadata": lambda *_args, **_kwargs: {},
        "build_selection_benchmark_evaluation": lambda **_kwargs: SimpleNamespace(
            loop_id="loop_fun_03"
        ),
        "persist_benchmark_evaluation": lambda *_args, **_kwargs: _artifact_ref("c"),
        "_resolve_benchmark_scope": lambda **_kwargs: {
            "artifact_family": "controlled_policy",
            "claim_mode": "estimation",
            "query_type": "policy",
            "estimator_name": "controlled",
            "readiness_target": "deployment_ready",
        },
        "BenchmarkRegistry": _BenchmarkRegistry,
        "_load_existing_promotion_evidence": lambda *_args, **_kwargs: None,
        "_register_runtime_benchmark_inputs": lambda *_args, **_kwargs: None,
        "_run_and_register_phase_d4_challenge_suites": lambda *_args, **_kwargs: ([], [], ()),
        "_dedupe_phase_d4_rotating_refs": lambda _ctx, refs: list(refs),
        "_load_benchmark_if_present": lambda *_args, **_kwargs: None,
        "_ensure_calibration_report": lambda *_args, **_kwargs: _artifact_ref("d"),
        "load_funnel_calibration_report": lambda *_args, **_kwargs: SimpleNamespace(
            current_mode=mode,
            routing_health={},
        ),
        "_ensure_platform_meta_report": lambda *_args, **_kwargs: None,
        "_ensure_stress_test_report": lambda *_args, **_kwargs: None,
        "_resolve_replay_bundle_ref": lambda *_args, **_kwargs: None,
        "_resolve_degradation_mode": lambda *_args, **_kwargs: mode,
        "_resolve_runtime_correlation_metrics": lambda *_args, **_kwargs: {
            "sample_count": 0,
            "calibration_state": "not_established",
            "routing_mode": mode,
        },
        "_resolve_runtime_correlation_tracker": lambda *_args, **_kwargs: None,
        "load_predictive_voi_scheduler": lambda *_args, **_kwargs: _VOIScheduler(),
        "persist_predictive_voi_scheduler": lambda *_args, **_kwargs: None,
        "_resolve_runtime_policy_evaluation": lambda *args, **kwargs: (
            kwargs["fallback"],
            kwargs["candidate_ref"],
        ),
        "persist_voi_run_report": lambda *_args, **_kwargs: _artifact_ref("e"),
        "_candidate_search_payload": lambda candidate_arg, _state: {
            "candidate_id": candidate_arg.candidate_id,
            "metadata": dict(candidate_arg.metadata),
        },
        "Level0StaticValidator": lambda: _PassingStage(0),
        "Level1CheapHeuristic": lambda: _PassingStage(1),
        "Level2CausalPlausibility": lambda: _PassingStage(2),
        "Level3MediumFidelity": lambda **_kwargs: _PassingStage(3),
        "Level5RefutationGovernanceStage": lambda **_kwargs: _PassingStage(5),
        "_policy_promotion_owner_recheck": observe_owner_recheck,
        "_policy_promotion_runner": observe_promotion_runner,
        "_extract_level4_policy_evaluation": extract_level4_evaluation,
        "run_promotion_with_evidence": lambda **kwargs: promotion_writes.append(kwargs)
        or {"decision": "complete"},
    }
    for name, value in replacements.items():
        monkeypatch.setattr(runtime, name, value)

    return {
        "ctx": ctx,
        "state": state,
        "candidate": candidate,
        "candidate_ref": candidate_ref,
        "backend_calls": backend_calls,
        "runner_calls": runner_calls,
        "owner_checks": owner_checks,
        "promotion_writes": promotion_writes,
        "store": store,
    }


@pytest.mark.parametrize("mode", ["no_promotion", "reduced_judge", "auto_cap"])
def test_run_policy_blueprint_execute_caps_promotion_after_real_l4_candidate_work(
    tmp_path,
    monkeypatch,
    mode: str,
) -> None:
    harness = _install_actual_runtime_node_dependencies(
        monkeypatch,
        tmp_path,
        mode=mode,
    )

    outcome = runtime.RunPolicyBlueprintRuntimeNode().execute(
        harness["ctx"],
        harness["state"],
    )

    assert outcome.status == "ok"
    assert harness["backend_calls"] == ["full"]
    assert harness["runner_calls"] == []
    assert harness["promotion_writes"] == []
    assert outcome.state.params["_funnel_outcome"]["final_action"] == "defer_to_human"
    level6 = outcome.state.params["_funnel_outcome"]["stage_results"]["6"]
    assert level6["terminal_action"] == "defer_to_human"
    assert "degraded_mode_promotion_cap" in {
        card["failure_type"] for card in level6["failure_cards"]
    }
    assert (
        outcome.state.params["_funnel_outcome"]["stage_results"]["4"]["feedback"][
            "policy_runtime_fidelity"
        ]
        == "full"
    )


def test_run_policy_blueprint_rejects_runtime_metric_intent_with_missing_basis(
    tmp_path,
    monkeypatch,
) -> None:
    harness = _install_actual_runtime_node_dependencies(monkeypatch, tmp_path, mode="normal")
    build_context = runtime.build_runtime_funnel_context

    def with_missing_basis(session) -> None:
        build_context(session)
        assert session.funnel_context.pop("_funnel_method_metric_projection_basis") is None

    monkeypatch.setattr(runtime, "build_runtime_funnel_context", with_missing_basis)

    outcome = runtime.RunPolicyBlueprintRuntimeNode().execute(harness["ctx"], harness["state"])

    assert outcome.status == "ok"
    assert harness["backend_calls"] == ["full"]
    assert harness["runner_calls"] == []
    assert harness["promotion_writes"] == []
    projection = outcome.state.params["funnel_outcome"]
    assert projection["final_action"] == "reject"
    assert "5" not in projection["stage_results"]
    stage = projection["stage_results"]["4"]
    assert stage["objective_value"] is None
    assert stage["score_status"] == "invalid"
    assert (
        stage["score_admission"]["reason"] == "completed_method_metric_source_run_request_invalid"
    )


def test_run_policy_blueprint_execute_refuses_without_typed_owner_commit_bridge(
    tmp_path,
    monkeypatch,
) -> None:
    harness = _install_actual_runtime_node_dependencies(
        monkeypatch,
        tmp_path,
        mode="normal",
        revoke_permission_at_commit=True,
    )

    outcome = runtime.RunPolicyBlueprintRuntimeNode().execute(
        harness["ctx"],
        harness["state"],
    )

    assert outcome.status == "ok"
    assert harness["backend_calls"] == ["full"]
    assert harness["runner_calls"] == []
    assert harness["owner_checks"] == []
    assert harness["promotion_writes"] == []
    assert "policy_promotion_result" not in outcome.state.params
    level6 = outcome.state.params["_funnel_outcome"]["stage_results"]["6"]
    assert level6["feedback"]["promotion_admission_status"] == "bridge_missing"
    assert outcome.state.params["_funnel_outcome"]["final_action"] == "defer_to_human"


def test_runtime_workflow_failure_keeps_l4_score_unestablished(
    tmp_path,
    monkeypatch,
) -> None:
    harness = _install_actual_runtime_node_dependencies(
        monkeypatch,
        tmp_path,
        mode="normal",
        backend_error=RuntimeError("controlled workflow failure"),
    )

    outcome = runtime.RunPolicyBlueprintRuntimeNode().execute(
        harness["ctx"],
        harness["state"],
    )

    assert outcome.status == "ok"
    assert outcome.error is None
    assert harness["backend_calls"] == ["full"]
    assert harness["runner_calls"] == []
    assert harness["promotion_writes"] == []
    assert "policy_promotion_result" not in outcome.state.params
    assert "funnel_outcome" not in harness["state"].params
    projection = outcome.state.params["funnel_outcome"]
    assert projection["final_action"] == "reject"
    assert "5" not in projection["stage_results"]
    stage = projection["stage_results"]["4"]
    assert stage["stage_name"] == "funnel_L4_full"
    assert stage["objective_value"] is None
    assert stage["score_status"] == "not_established"
    assert stage["score_admission"]["reason"] == "score_assessment_missing"
    assert stage["is_promising"] is False
    assert stage["feedback"]["issues"] == [{"message": "controlled workflow failure"}]


def test_empty_runtime_funnel_retains_not_evaluated_status_without_a_score(
    tmp_path,
    monkeypatch,
) -> None:
    harness = _install_actual_runtime_node_dependencies(
        monkeypatch,
        tmp_path,
        mode="normal",
    )
    monkeypatch.setattr(runtime, "FunnelOrchestrator", lambda **_kwargs: FunnelOrchestrator([]))

    outcome = runtime.RunPolicyBlueprintRuntimeNode().execute(
        harness["ctx"],
        harness["state"],
    )

    empty_result = FunnelOrchestrator._empty_result({"candidate_id": "candidate_fun_03"})
    assert empty_result.objective_value is None
    assert empty_result.score_status is ObjectiveScoreStatus.UNAVAILABLE
    assert empty_result.feedback["funnel_evaluation_status"] == "not_evaluated"
    assert outcome.status == "ok"
    assert harness["backend_calls"] == []
    assert harness["promotion_writes"] == []
    source_statuses = outcome.state.params["policy_runtime_source_statuses"]
    assert source_statuses == {"completed_method_metric_projection": "verification_missing"}
    source_event = next(
        event for event in outcome.events if "evidence_source_statuses_json" in event.attrs
    )
    serialized_statuses = source_event.attrs["evidence_source_statuses_json"]
    assert isinstance(serialized_statuses, str)
    assert json.loads(serialized_statuses) == source_statuses
    assert outcome.state.params["funnel_outcome"]["trace"] == []
    assert outcome.state.params["funnel_outcome"]["stage_results"] == {}
    assert "objective_value" not in outcome.state.params["funnel_outcome"]


@pytest.mark.parametrize(
    ("non_finite", "expected_kind"),
    [
        (float("inf"), "positive_infinity"),
        (float("-inf"), "negative_infinity"),
        (float("nan"), "nan"),
    ],
)
def test_nested_non_finite_projection_refuses_before_state_attachment(
    tmp_path,
    monkeypatch,
    non_finite: float,
    expected_kind: str,
) -> None:
    harness = _install_actual_runtime_node_dependencies(
        monkeypatch,
        tmp_path,
        mode="no_promotion",
    )
    serialize = runtime._serialize_funnel_outcome
    serialized: dict[str, Any] = {}

    def serialize_with_nested_non_finite(outcome: Any) -> dict[str, Any]:
        projection = serialize(outcome)
        projection["stage_results"]["4"]["feedback"]["probe"] = {
            "preserved_marker": "nested-non-finite-probe",
            "diagnostic": {"value": non_finite},
        }
        serialized["projection"] = projection
        return projection

    monkeypatch.setattr(runtime, "_serialize_funnel_outcome", serialize_with_nested_non_finite)

    outcome = runtime.RunPolicyBlueprintRuntimeNode().execute(
        harness["ctx"],
        harness["state"],
    )

    assert outcome.status == "fail"
    assert outcome.error is not None
    assert outcome.error.code == "node.invalid_state"
    assert outcome.state is harness["state"]
    assert "funnel_outcome" not in outcome.state.params
    assert "_funnel_outcome" not in outcome.state.params
    assert harness["backend_calls"] == ["full"]
    assert harness["runner_calls"] == []
    assert harness["promotion_writes"] == []
    assert any(ref.artifact_id == harness["candidate_ref"].artifact_id for ref in outcome.artifacts)
    projection = serialized["projection"]
    assert projection["stage_results"]["4"]["stage_name"] == "funnel_L4_full"
    assert (
        projection["stage_results"]["4"]["feedback"]["probe"]["preserved_marker"]
        == "nested-non-finite-probe"
    )
    assert any(
        item["kind"] == expected_kind and item["location"].endswith(".probe.diagnostic.value")
        for item in outcome.error.details["non_finite_values"]
    )
    assert outcome.error.details["failure_basis"] == (
        "canonical_json_rejected_non_finite_funnel_leaf"
    )
