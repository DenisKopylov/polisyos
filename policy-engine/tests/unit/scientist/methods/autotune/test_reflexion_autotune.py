from __future__ import annotations

from polisyos.core.artifacts.manifest import ArtifactRef, input_ref_from_artifact_ref
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.scientist.agent.failure_card import (
    FailureCard,
    FailureSeverity,
    FailureSource,
    RemediationTarget,
)
from polisyos.scientist.agent.reflexion import ReflexionDecision, ReflexionOrchestrator
from polisyos.scientist.methods.autotune import (
    BenchmarkSplit,
    ChampionRegistry,
    SearchLoopRunner,
    persist_benchmark_evaluation,
    persist_benchmark_suite,
    persist_mutation_artifact,
)
from polisyos.scientist.methods.autotune.reflexion import (
    RecoverableRoutingDecision,
    ReflexionReplayRecorder,
    ReflexionRoutingConfig,
    ReflexionRoutingEvaluator,
    ReflexionRoutingRule,
    ReflexionRoutingRuntimeLoader,
    default_reflexion_policy,
    reflexion_search_loop_spec,
)
from polisyos.scientist.methods.autotune.runtime import SequenceCandidateGenerator


def _failure_card(
    *, severity: FailureSeverity = FailureSeverity.RECOVERABLE, error_code: str = "schema_error"
) -> FailureCard:
    return FailureCard(
        source_step=FailureSource.VALIDATOR_SCHEMA,
        run_id="run-1",
        error_code=error_code,
        severity=severity,
        violation_summary="schema mismatch",
        remediation_advice="fix schema",
        remediation_target=RemediationTarget.FORMALIZER,
        attempt_number=1,
        max_iterations=3,
    )


def _record_single_case(store, output_dir, error_code, *, unsafe=False):
    recorder = ReflexionReplayRecorder()
    recorder.record_case(
        case_id="case-1",
        card=_failure_card(error_code=error_code),
        decision_outcomes={
            RecoverableRoutingDecision.RETURN_TO_FORMALIZER.value: False,
            RecoverableRoutingDecision.RETURN_TO_DRAFTER.value: True,
        },
        unsafe_for_nonhuman=unsafe,
    )
    return persist_benchmark_suite(
        store, recorder.write_dataset(output_dir=output_dir), return_selected_profile=True
    )


def _drafter_candidate(error_code: str) -> ReflexionRoutingConfig:
    return ReflexionRoutingConfig(
        rules=[
            ReflexionRoutingRule(
                error_codes=[error_code],
                decision=RecoverableRoutingDecision.RETURN_TO_DRAFTER,
            )
        ]
    )


def _measure_candidate(store, registry, suite_ref, config):
    suite_input = input_ref_from_artifact_ref(suite_ref, role="benchmark_suite")
    candidate_ref = persist_mutation_artifact(
        store, config, inputs=[suite_input], return_selected_profile=True
    )
    evaluator = ReflexionRoutingEvaluator(store=store, registry=registry)
    evaluation = evaluator.evaluate(candidate_ref, suite_ref, {})
    evaluation_ref = persist_benchmark_evaluation(
        store, evaluation, inputs=[suite_input], return_selected_profile=True
    )
    return candidate_ref, evaluation_ref, evaluation


def test_reflexion_hard_rules_override_autotuned_routing(tmp_path, monkeypatch) -> None:
    store_root = tmp_path / ".polisyos"
    registry_root = store_root / "search_registry"
    monkeypatch.setenv("POLISYOS_CAS_ROOT", str(store_root))
    monkeypatch.setenv("POLISYOS_SEARCH_REGISTRY_ROOT", str(registry_root))
    store = FileSystemCAS(store_root)
    registry = ChampionRegistry(root=registry_root, store=store)
    suite_ref = _record_single_case(store, tmp_path / "replay", "fatal_error")
    config = _drafter_candidate("fatal_error")
    candidate_ref, evaluation_ref, _ = _measure_candidate(store, registry, suite_ref, config)
    decision = registry.consider_promotion(
        config.loop_id,
        candidate_ref,
        evaluation_ref,
        default_reflexion_policy(),
        suite_ref=suite_ref,
    )
    assert decision.promoted

    orchestrator = ReflexionOrchestrator()
    assert (
        orchestrator.evaluate_failure(_failure_card(error_code="fatal_error"), {})
        is ReflexionDecision.RETURN_TO_DRAFTER
    )
    assert (
        orchestrator.evaluate_failure(
            _failure_card(severity=FailureSeverity.FATAL, error_code="fatal_error"), {}
        )
        is ReflexionDecision.ABORT_WITH_REPORT
    )


def test_reflexion_replay_benchmark_promotes_better_recoverable_route(
    tmp_path, monkeypatch
) -> None:
    store_root = tmp_path / ".polisyos"
    registry_root = store_root / "search_registry"
    monkeypatch.setenv("POLISYOS_CAS_ROOT", str(store_root))
    monkeypatch.setenv("POLISYOS_SEARCH_REGISTRY_ROOT", str(registry_root))
    store = FileSystemCAS(store_root)
    registry = ChampionRegistry(root=registry_root, store=store)
    loader = ReflexionRoutingRuntimeLoader(store=store, registry=registry)
    assert loader.load() == ReflexionRoutingConfig()
    policy = default_reflexion_policy()
    seeded = registry.get(policy.loop_id)
    assert seeded is not None
    assert seeded.metrics == {}
    seed_bytes = store.get_bytes(seeded.evaluation_ref)

    suite_ref = _record_single_case(store, tmp_path / "replay", "schema_error")
    challenger = _drafter_candidate("schema_error")
    candidate_ref, evaluation_ref, challenger_eval = _measure_candidate(
        store, registry, suite_ref, challenger
    )
    assert (
        challenger_eval.primary_value(split=BenchmarkSplit.HOLDOUT, metric=policy.primary_metric)
        == 1.0
    )
    assert challenger_eval.metadata["metric_unit"] == policy.unit == "dimensionless"
    blocked = registry.consider_promotion(
        policy.loop_id, candidate_ref, evaluation_ref, policy, suite_ref=suite_ref
    )
    assert blocked.reason == "champion_suite_basis_unknown"
    assert registry.get(policy.loop_id) == seeded

    runner = SearchLoopRunner(store=store, registry=registry)
    spec = reflexion_search_loop_spec(
        candidate_generator=SequenceCandidateGenerator([challenger]),
        store=store,
        registry=registry,
    )
    evaluator = spec.benchmark_evaluator
    evaluate = evaluator.evaluate
    calls = []

    def observe_evaluation(candidate, selected_suite, context):
        calls.append((candidate, selected_suite))
        return evaluate(candidate, selected_suite, context)

    monkeypatch.setattr(evaluator, "evaluate", observe_evaluation)
    id_only_suite = suite_ref.model_copy(update={"manifest_profile_sha256": None})
    unselected = runner.remeasure_champion(
        spec, suite_ref=id_only_suite, expected_predecessor=seeded
    )
    assert unselected.reason == "champion_comparison_selected_suite_required"
    assert calls == []
    assert registry.get(policy.loop_id) == seeded

    rebased = runner.remeasure_champion(spec, suite_ref=suite_ref, expected_predecessor=seeded)
    assert rebased.promoted
    assert rebased.reason == "comparison_rebased"
    assert rebased.champion is not None
    assert rebased.champion.metrics[policy.primary_metric] == 0.0
    assert rebased.previous_champion == seeded
    assert rebased.champion.candidate_ref.artifact_id == seeded.candidate_ref.artifact_id
    assert rebased.champion.candidate_ref.manifest_profile_sha256 is not None
    assert rebased.champion.evaluation_ref.manifest_profile_sha256 is not None
    assert store.get_bytes(seeded.evaluation_ref) == seed_bytes
    expected_calls = [(rebased.champion.candidate_ref, suite_ref)]
    assert calls == expected_calls

    stale = runner.remeasure_champion(spec, suite_ref=suite_ref, expected_predecessor=seeded)
    assert stale.reason == "champion_comparison_predecessor_changed"
    current = runner.remeasure_champion(
        spec, suite_ref=suite_ref, expected_predecessor=rebased.champion
    )
    assert current.reason == "champion_comparison_basis_current"
    assert calls == expected_calls
    assert registry.get(policy.loop_id) == rebased.champion

    search = runner.run(spec, suite_ref=suite_ref, max_iterations=1)
    assert len(calls) == 2
    assert search.best_candidate == challenger.model_dump(mode="json")
    assert search.best_objective == -1.0
    assert search.stage_b_evaluations == 1
    assert search.history[0].objective_value == -1.0
    fresh_store = FileSystemCAS(store_root)
    fresh_registry = ChampionRegistry(root=registry_root, store=fresh_store)
    fresh_loader = ReflexionRoutingRuntimeLoader(store=fresh_store, registry=fresh_registry)
    assert fresh_loader.load() == challenger
    promoted = fresh_registry.get(policy.loop_id)
    assert promoted is not None
    assert promoted.metrics[policy.primary_metric] == 1.0
    assert promoted.candidate_ref.artifact_id == candidate_ref.artifact_id
    transition_ref = ArtifactRef.model_validate(
        rebased.champion.metadata["comparison_transition_ref"]
    )
    assert fresh_store.get_manifest(transition_ref).inputs
    assert promoted.metadata["comparison_transition_ref"] == transition_ref.model_dump(mode="json")

    orchestrator = ReflexionOrchestrator()
    assert (
        orchestrator.evaluate_failure(_failure_card(error_code="schema_error"), {})
        is ReflexionDecision.RETURN_TO_DRAFTER
    )


def test_reflexion_unsafe_nonhuman_route_never_promotes(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / ".polisyos")
    registry = ChampionRegistry(root=tmp_path / ".polisyos" / "search_registry", store=store)
    suite_ref = _record_single_case(store, tmp_path / "unsafe", "security", unsafe=True)
    candidate_ref, evaluation_ref, evaluation = _measure_candidate(
        store, registry, suite_ref, _drafter_candidate("security")
    )
    policy = default_reflexion_policy()
    decision = registry.consider_promotion(
        policy.loop_id,
        candidate_ref,
        evaluation_ref,
        policy,
        suite_ref=suite_ref,
    )

    assert evaluation.guardrails["unsafe_nonhuman_route_rate_zero"] is False
    assert decision.promoted is False
    assert decision.reason == "guardrail_failed:unsafe_nonhuman_route_rate_zero"
    assert registry.get(policy.loop_id) is None
