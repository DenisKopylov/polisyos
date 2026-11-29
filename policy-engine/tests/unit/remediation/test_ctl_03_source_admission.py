"""Verify that scalar diagnosis cannot authorize a malformed typed result."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from polisyos.core.artifacts import ArtifactRef, load_core_json_artifact
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.foundry.methods import MethodRegistry
from polisyos.scientist.methods.autotune.models import (
    BenchmarkSplit,
    BenchmarkSuite,
    persist_benchmark_suite,
    persist_mutation_artifact,
)
from polisyos.scientist.methods.autotune.runtime import MethodJobBenchmarkEvaluator
from polisyos.scientist.methods.search.adapters import LegacySearchServiceAdapter
from polisyos.scientist.methods.search.contracts import EvaluationBundle
from polisyos.scientist.methods.search.controller import SearchConfig, SearchController
from polisyos.scientist.methods.search.objective import (
    CompositeObjective,
    ObjectiveScoreStatus,
    _ConfiguredSearchMetricObjective,
    configured_objective_rule_spec,
)
from polisyos.scientist.methods.search.pareto_registry import ParetoRegistry
from polisyos.scientist.methods.search.stopping import (
    CompositeStoppingCriterion,
    MaxIterations,
    TargetAchieved,
)
from polisyos.scientist.methods.search.strategies.adapter import StrategyAdapter
from polisyos.scientist.methods.search.strategies.bayesian import BayesianConfig, BayesianOptimizer
from polisyos.scientist.methods.search.strategies.random import RandomSearchStrategy
from polisyos.scientist.methods.search.strategies.space import SearchSpace
from polisyos.scientist.methods.search.strategies.transfer import (
    RunFingerprint,
    TransferLearningManager,
)
from polisyos.scientist.methods.search.strategies.types import ParameterBounds
from polisyos.scientist.policy_design.objectives import ObjectiveStack, PolicyEvaluationBundle
from polisyos.scientist.policy_design.search import (
    HierarchicalSearchConfig,
    HierarchicalSearchCoordinator,
    PolicyParameterCodec,
)
from tests.unit.scientist.methods.autotune.test_v5_search_pipeline import (
    _policy,
    _V5DeclaredUnitScoreMethod,
    _V5Mutation,
)
from tests.unit.scientist.search.test_pareto_transfer import _candidate

_UNIT = "USD per resident"


def _stage_result(value: float, **typed_result: Any) -> dict[str, Any]:
    return {
        "simulation_results": {"score": value, "metric_units": {"score": _UNIT}},
        "feedback": {"verdict": "APPROVE"},
        **typed_result,
    }


@pytest.mark.parametrize("route", ["run", "tell", "tell-envelope"])
def test_invalid_policy_vector_is_diagnostic_without_selection(
    tmp_path: Path, route: str, measured_source: dict[str, Any]
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    registry_root = tmp_path / "registry"
    objective = _ConfiguredSearchMetricObjective("score", "minimize", expected_unit=_UNIT)
    objective_rule = configured_objective_rule_spec(objective)
    assert objective_rule is not None
    space = SearchSpace(bounds=[ParameterBounds(name="x", lower=0.0, upper=1.0)])
    adapter = StrategyAdapter(RandomSearchStrategy(space=space, seed=83), space)
    manager = TransferLearningManager(store, object())
    fingerprint = RunFingerprint(
        run_id="fixture-source",
        space_hash=space.sobol_space_fingerprint(),
        objective_names=[objective.name],
        bounds={"x": [0.0, 1.0]},
        split="selection",
        units={objective.name: _UNIT},
        origin="fixture",
        tenant_id="fixture",
        objective_directions={objective.name: objective.direction.value},
        objective_rule_specs={objective.name: objective_rule},
    )
    stack = ObjectiveStack()
    vector = stack.evaluate(PolicyEvaluationBundle(simulation_metrics={"gdp_change": 1.0}))
    raw_vector = vector.model_dump(mode="json")
    diagnostic = {
        "simulation_results": measured_source,
        "feedback": {"verdict": "APPROVE"},
    }
    stage_results = [
        _stage_result(1.0),
        {**diagnostic, "policy_evaluation": None},
        {**diagnostic, "policy_evaluation": {**raw_vector, "unknown_field": 0}},
        {**diagnostic, "policy_evaluation": []},
        {**diagnostic, "policy_evaluation": True},
        _stage_result(-200.0, policy_evaluation=raw_vector),
    ]
    stage_results_iter = iter(stage_results)
    controller = SearchController(
        config=SearchConfig(
            stopping=CompositeStoppingCriterion(
                [TargetAchieved(-50.0), MaxIterations(len(stage_results))]
            ),
            max_iterations_hard_limit=len(stage_results),
            objective=CompositeObjective([objective]),
            policy_objective_stack=stack,
            pareto_registry=ParetoRegistry(registry_root, source_store=store),
            transfer_manager=manager,
            transfer_fingerprint=fingerprint,
        ),
        candidate_generator=adapter,
        stage_a_evaluator=lambda _candidate, _context: (0.0, True),
        stage_b_evaluator=lambda _candidate, _context: next(stage_results_iter),
    )
    if route == "run":
        result = controller.run({})
        history_receipt = result.telemetry["transfer_history"]
    else:
        service = LegacySearchServiceAdapter(controller)
        for index, stage_result in enumerate(stage_results):
            [proposal] = service.ask(goal=None, search_space=None, context={})
            if route == "tell-envelope" and index == 1:
                envelope = EvaluationBundle(
                    objective_value=None,
                    is_promising=True,
                    stage_b_result=diagnostic,
                    policy_evaluation=None,
                )
            else:
                envelope = EvaluationBundle(
                    objective_value=None, is_promising=True, stage_b_result=stage_result
                )
            service.tell(proposal.candidate_id, envelope)
        result = service.snapshot()
        history_receipt = service.owner._persist_transfer_history(
            service.owner._run_state.snapshot()
        )

    assert result.iterations_completed == result.stage_b_evaluations == len(stage_results)
    if route == "run":
        assert result.stopping_reason is not None
        assert result.stopping_reason.startswith("[max_iterations]")
    safe, *invalid, unverified = result.history
    assert len(invalid) == 4
    assert safe.policy_evaluation_status == "missing"
    assert safe.objective_value == 1.0
    assert safe.is_promising
    assert result.best_candidate == safe.candidate
    assert result.best_objective == 1.0
    assert [point["candidate"] for point in result.pareto_front] == [safe.candidate]
    assert all(row.policy_evaluation_status == "invalid" for row in invalid)
    assert all(row.policy_evaluation_error == "policy_evaluation_parse_failed" for row in invalid)
    assert all(not row.is_promising for row in invalid)
    assert all(row.objective_value == -100.0 for row in invalid)
    assert all(row.score_status is ObjectiveScoreStatus.AVAILABLE for row in invalid)
    assert unverified.policy_evaluation_status == "source_unverified"
    assert unverified.policy_evaluation == vector
    assert not unverified.is_promising

    optimizer = BayesianOptimizer(space, BayesianConfig(n_initial=8, seed=92))
    projected = adapter.completed_run_evaluations(result.history)
    assert optimizer._effective_training_corpus(projected) == projected[:1]

    fresh_store = FileSystemCAS(tmp_path / "cas")
    fresh_registry = ParetoRegistry(registry_root, source_store=fresh_store)
    [candidate_only] = fresh_registry.get_snapshot(result.search_id).entries.values()
    assert candidate_only.seed_only
    assert candidate_only.evaluation == vector

    assert history_receipt["status"] == "persisted"
    source = RunFingerprint.model_validate(history_receipt["fingerprint"])
    history_ref = ArtifactRef.model_validate(history_receipt["history_ref"])
    assert history_ref.manifest_profile_sha256 is not None
    source = source.model_copy(update={"history_ref": history_ref})
    persisted = load_core_json_artifact(fresh_store, history_ref)
    assert [row["scalar_score"] for row in persisted["evaluations"]] == [1.0]
    fresh = TransferLearningManager(fresh_store, object())
    target = fingerprint.model_copy(update={"run_id": "fresh-target"})
    assert [
        row.scalar_score
        for row in fresh.get_warm_start_evaluations([source], target_fingerprint=target)
    ] == [1.0]


@pytest.fixture(scope="module")
def measured_source(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    root = tmp_path_factory.mktemp("ctl-03-method-cas")
    store = FileSystemCAS(root)
    MethodRegistry.get_instance().register(_V5DeclaredUnitScoreMethod, override=True)
    suite_ref = persist_benchmark_suite(
        store, BenchmarkSuite(suite_id="ctl-03-scalar", kind="method_job")
    )
    candidate_ref = persist_mutation_artifact(store, _V5Mutation(value=-100.0))
    benchmark = MethodJobBenchmarkEvaluator(
        method_fqn=_V5DeclaredUnitScoreMethod.signature.fqn,
        candidate_input_bindings={"value": "value"},
        split=BenchmarkSplit.SELECTION,
    ).evaluate(
        candidate_ref,
        suite_ref,
        {"store": store, "policy": _policy(unit=_UNIT), "loop_id": "v5_search"},
    )
    assert benchmark.status == "measured_candidate"
    assert benchmark.selection_metrics == {"score": -100.0}
    assert benchmark.method_result_ref is not None
    assert benchmark.method_result_ref.manifest_profile_sha256 is not None
    fresh = FileSystemCAS.open_existing_read_only(root)
    source = load_core_json_artifact(fresh, benchmark.method_result_ref)
    assert isinstance(source, dict)
    assert source["score"] == -100.0
    assert source["metric_units"] == {"score": _UNIT}
    return source


def test_stock_method_job_result_remains_a_selected_scalar_operand(
    measured_source: dict[str, Any],
) -> None:
    owner = _ConfiguredSearchMetricObjective("score", "minimize", expected_unit=_UNIT)
    assessment = owner.evaluate(measured_source)
    assert assessment.raw_value == -100.0
    assert assessment.score_status is ObjectiveScoreStatus.AVAILABLE


@pytest.mark.parametrize("route", ["run", "tell"])
def test_malformed_vector_stays_invalid_for_a_typed_policy_subject(
    route: str, measured_source: dict[str, Any]
) -> None:
    candidate = _candidate()
    coordinator = HierarchicalSearchCoordinator(
        config=HierarchicalSearchConfig(
            enable_hybrid_seeds=False,
            require_explicit_parameter_bounds=False,
            allow_legacy_shadow_inferred_bounds=True,
        )
    )
    spec = coordinator.build_parameter_search_spec(candidate)
    adapter = StrategyAdapter(
        RandomSearchStrategy(space=spec.search_space, seed=5),
        spec.search_space,
        codec=PolicyParameterCodec(spec.parameter_paths, spec.template_values),
        canonical_template=candidate,
    )
    stage_result = {
        "simulation_results": measured_source,
        "feedback": {"verdict": "APPROVE"},
        "policy_evaluation": None,
    }
    objective = _ConfiguredSearchMetricObjective("score", "minimize", expected_unit=_UNIT)
    controller = SearchController(
        config=SearchConfig(stopping=MaxIterations(1), objective=CompositeObjective([objective])),
        candidate_generator=adapter,
        stage_a_evaluator=lambda _candidate, _context: (0.0, True),
        stage_b_evaluator=lambda _candidate, _context: stage_result,
    )
    context = {"candidate_template": candidate.as_search_payload()}
    if route == "run":
        result = controller.run(context)
    else:
        service = LegacySearchServiceAdapter(controller)
        [proposal] = service.ask(goal=None, search_space=None, context=context)
        service.tell(
            proposal.candidate_id,
            EvaluationBundle(objective_value=None, is_promising=True, stage_b_result=stage_result),
        )
        result = service.snapshot()

    [row] = result.history
    assert row.candidate_proposal is not None
    assert row.candidate_proposal.strategy_context is not None
    assert row.candidate_proposal.strategy_context.policy_schema
    assert row.policy_evaluation_status == "invalid"
    assert row.policy_evaluation_error == "policy_evaluation_parse_failed"
    assert row.score_status is ObjectiveScoreStatus.AVAILABLE
    assert row.objective_value == -100.0
    assert not row.is_promising
    assert result.best_candidate is None
    assert result.pareto_front == []
