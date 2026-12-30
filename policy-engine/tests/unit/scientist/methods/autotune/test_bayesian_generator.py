"""Tests for BayesianCandidateGenerator."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from polisyos.core.artifacts.ids import ArtifactID
from polisyos.core.artifacts.manifest import ArtifactRef, input_ref_from_artifact_ref
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.scientist.methods.autotune.bayesian_generator import (
    BayesianCandidateGenerator,
    benchmark_to_evaluation,
)
from polisyos.scientist.methods.autotune.bayesian_generator import (
    SearchSpace as AutotuneSearchSpace,
)
from polisyos.scientist.methods.autotune.models import (
    BenchmarkEvaluation,
    BenchmarkSplit,
    BenchmarkSuite,
    MetricDirection,
    MutationArtifact,
    SearchGPFitBound,
    SearchMethodRunProfile,
    persist_benchmark_evaluation,
    persist_benchmark_suite,
    persist_mutation_artifact,
)
from polisyos.scientist.methods.search.contracts import (
    GenerationNotice,
    GenerationTransition,
    SearchResult,
)
from polisyos.scientist.methods.search.controller import (
    SearchConfig,
    SearchController,
    SearchIteration,
)
from polisyos.scientist.methods.search.objective import (
    CompositeObjective,
    ObjectiveScoreStatus,
    ObjectiveValue,
    OptimizationDirection,
    RawMetricObjective,
    _ConfiguredSearchMetricObjective,
)
from polisyos.scientist.methods.search.stopping import MaxIterations
from polisyos.scientist.methods.search.strategies.errors import OptionalDependencyUnavailableError
from polisyos.scientist.methods.search.strategies.space import SearchSpace
from polisyos.scientist.methods.search.strategies.types import (
    EvaluationStatus,
    ParameterBounds,
    ParameterType,
)


def test_fit_bound_retains_historical_numbers_and_rejects_unrepresentable_integer() -> None:
    historical = '{"name":"n","lower":0.0,"upper":1.0,"dtype":"integer","log_scale":false}'
    original = SearchGPFitBound.model_validate_json(historical)
    assert original.model_dump_json(exclude_none=True) == historical
    exact = SearchGPFitBound(
        name="n", lower=2**53, upper=2**53 + 4, dtype="integer", log_scale=False
    )
    assert exact.lower == 2**53
    assert exact.upper == 2**53 + 4
    with pytest.raises(ValidationError, match="cannot be encoded exactly"):
        SearchGPFitBound(
            name="n", lower=2**53 + 1, upper=2**53 + 4, dtype="integer", log_scale=False
        )


def _ref() -> ArtifactRef:
    return ArtifactRef(artifact_id=f"sha256:{'a' * 64}", kind="test", media_type="application/json")


def _ref_with_id(artifact_id: str) -> ArtifactRef:
    return ArtifactRef(artifact_id=artifact_id, kind="test", media_type="application/json")


def _native_space() -> SearchSpace:
    return SearchSpace(bounds=[ParameterBounds(name="x", lower=0.0, upper=10.0)])


def _run_candidate_cost_search(
    generator: BayesianCandidateGenerator,
    *,
    coordinate: str = "x",
    initial_candidate: dict[str, Any] | None = None,
) -> tuple[SearchResult, list[int | float]]:
    measured: list[int | float] = []

    def stage_b(candidate, _context):
        value = candidate[coordinate]
        measured.append(value)
        return {
            "simulation_results": {
                "candidate_cost": value,
                "metric_units": {"candidate_cost": "EUR"},
            },
            "feedback": {"verdict": "APPROVE"},
        }

    controller = SearchController(
        config=SearchConfig(
            stopping=MaxIterations(5),
            objective=CompositeObjective(
                [
                    RawMetricObjective(
                        "candidate_cost",
                        direction=OptimizationDirection.MINIMIZE,
                        expected_unit="EUR",
                    )
                ]
            ),
        ),
        candidate_generator=generator,
        stage_a_evaluator=lambda _candidate, _context: (0.0, True),
        stage_b_evaluator=stage_b,
    )
    return controller.run({coordinate: 8}, initial_candidate=initial_candidate), measured


def _without_native_gp(monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable() -> None:
        raise OptionalDependencyUnavailableError("controlled optional BoTorch absence")

    monkeypatch.setattr(
        "polisyos.scientist.methods.search.strategies.bayesian.require_botorch", unavailable
    )


class TestBayesianCandidateGeneratorFallback:
    @pytest.mark.parametrize("reason", ["backend_unavailable", "wiring_error"])
    def test_served_fallback_marks_reuse_without_new_measurement(self, monkeypatch, reason):
        wiring_attempts = []
        if reason == "backend_unavailable":
            monkeypatch.setattr(
                "polisyos.scientist.methods.autotune.bayesian_generator._try_import_bayesian",
                lambda: None,
            )
        generator = BayesianCandidateGenerator(search_space=_native_space(), n_initial=1)
        if reason == "wiring_error":

            def fail_proposal_wiring(_profile):
                wiring_attempts.append(True)
                raise ValueError("controlled failure recording the proposal source")

            monkeypatch.setattr(generator, "_persist_gp_fit_basis", fail_proposal_wiring)

        result, measured = _run_candidate_cost_search(generator, initial_candidate={"x": 7.0})

        assert measured == [7.0]
        assert result.best_candidate == {"x": 7.0}
        assert result.best_objective == 7.0
        assert len(wiring_attempts) == (1 if reason == "wiring_error" else 0)
        assert len(result.history) == result.stage_b_evaluations == 1
        assert result.stopping_reason == "generation_repair_required"
        transition = result.telemetry["generation_transition"]
        assert transition["kind"] == "repair_required"
        assert transition["source_reason"] == reason
        assert transition["reuse"] == "reuse_current_best"

    def test_backend_fallback_checks_retained_candidate_shape(self, monkeypatch):
        monkeypatch.setattr(
            "polisyos.scientist.methods.autotune.bayesian_generator._try_import_bayesian",
            lambda: None,
        )
        generator = BayesianCandidateGenerator(search_space=_native_space())
        with pytest.raises(GenerationNotice) as raised:
            generator.generate([{"candidate": {"x": 7.0}}], {"x": 11.0}, {"x": 8.0})

        assert raised.value.transition is GenerationTransition.REPAIR_REQUIRED
        assert raised.value.reason == "backend_unavailable"
        assert raised.value.reuse == "reuse_history"
        assert raised.value.candidates == ()

        with pytest.raises(GenerationNotice) as invalid:
            generator.generate([{"candidate": {"x": False}}], {}, {"x": 8.0})
        assert invalid.value.reuse is None
        assert invalid.value.candidates == ()

    def test_context_never_becomes_a_fallback_candidate(self):
        result, measured = _run_candidate_cost_search(BayesianCandidateGenerator())

        assert measured == []
        assert result.history == []
        assert result.best_candidate is None
        assert result.stage_b_evaluations == 0
        transition = result.telemetry["generation_transition"]
        assert transition["kind"] == "repair_required"
        assert transition["source_reason"] == "wiring_error"
        assert "reuse" not in transition

    def test_botorch_not_available(self):
        gen = BayesianCandidateGenerator(search_space=None)
        assert gen.botorch_available is False

    def test_warm_start_no_crash(self):
        gen = BayesianCandidateGenerator(search_space=None)
        gen.warm_start([])  # should not raise


def test_native_random_gives_working_candidate_with_gp_unavailable(monkeypatch) -> None:
    _without_native_gp(monkeypatch)
    generator = BayesianCandidateGenerator(search_space=_native_space(), n_initial=0, seed=7)

    proposal = generator.generate([], None, {})

    assert generator.botorch_available is True
    assert generator.native_gp_ready is False
    assert 0.0 <= proposal["x"] <= 10.0
    assert proposal["_strategy_metadata"]["source"] == "random_no_botorch"
    assert not proposal["_strategy_metadata"]["warm_start_compatibility"]["warm_start_eligible"]


@pytest.mark.parametrize(
    ("upper", "measured", "transition", "reason", "stop"),
    [
        (1, [0, 1], "exhausted", "finite_domain_exhausted", "generation_source_exhausted"),
        (
            99,
            [0],
            "attempt_limit",
            "proposal_search_budget_exhausted",
            "generation_source_attempt_limit",
        ),
    ],
)
def test_single_generation_keeps_actual_domain_outcome_through_search(
    monkeypatch, upper, measured, transition, reason, stop
) -> None:
    _without_native_gp(monkeypatch)
    space = SearchSpace(bounds=[ParameterBounds("n", 0, upper, ParameterType.INTEGER)])
    generator = BayesianCandidateGenerator(search_space=space, n_initial=0, seed=7)
    draws = 0

    def duplicate_draw():
        nonlocal draws
        draws += 1
        return 0.0

    monkeypatch.setattr(generator._optimizer._rng, "random", duplicate_draw)
    result, actually_measured = _run_candidate_cost_search(
        generator, coordinate="n", initial_candidate={"n": 0}
    )

    assert actually_measured == measured
    assert result.stage_b_evaluations == len(measured)
    assert result.stopping_reason == stop
    outcome = result.telemetry["generation_transition"]
    assert outcome["kind"] == transition
    assert outcome["source_reason"] == reason
    assert "reuse" not in outcome
    assert draws == (40 if upper == 1 else 20)


def test_first_sobol_candidate_uses_native_search_space_protocol() -> None:
    """The autotune wrapper must drive the native mixed-type SearchSpace protocol."""
    native_space = SearchSpace(
        bounds=[
            ParameterBounds(name="tax_rate", lower=0.0, upper=10.0),
            ParameterBounds(
                name="budget_steps",
                lower=0,
                upper=1,
                dtype=ParameterType.INTEGER,
            ),
            ParameterBounds(
                name="regime",
                dtype=ParameterType.CATEGORICAL,
                categories=("A", "B"),
            ),
            ParameterBounds(name="scale", lower=1.0, upper=100.0, log_scale=True),
        ]
    )
    autotune_space = AutotuneSearchSpace(
        [
            {"name": "tax_rate", "lower": 0.0, "upper": 10.0},
            {"name": "budget_steps", "lower": 0, "upper": 1, "dtype": ParameterType.INTEGER},
            {"name": "regime", "dtype": ParameterType.CATEGORICAL, "categories": ("A", "B")},
            {"name": "scale", "lower": 1.0, "upper": 100.0, "log_scale": True},
        ]
    )
    generator = BayesianCandidateGenerator(
        search_space=autotune_space,
        n_initial=1,
        seed=7,
    )

    candidate = generator.generate(history=[], current_best=None, context={})
    expected_vector = native_space.sample_sobol(n_samples=1, seed=7)[0]
    expected_params = native_space.denormalize(expected_vector)

    assert {name: candidate[name] for name in expected_params} == expected_params
    assert candidate["_strategy_metadata"]["source"] == "sobol_init"
    assert autotune_space.normalize(
        {"tax_rate": 5, "budget_steps": 0, "regime": "B", "scale": 10}
    ) == (
        0.5,
        0.0,
        0.0,
        1.0,
        0.5,
    )


def test_injected_optimizer_is_not_admitted_as_native_gp_profile() -> None:
    class InjectedOptimizer:
        _config = {"n_initial": 1}
        _space = _native_space()
        _model = None

        @staticmethod
        def _effective_training_corpus(evaluations):
            return list(evaluations)

    generator = BayesianCandidateGenerator(
        search_space=AutotuneSearchSpace([{"name": "x", "lower": 0.0, "upper": 10.0}])
    )
    generator._optimizer = InjectedOptimizer()
    generator._botorch_available = True

    profile = generator._build_source_profile(
        candidate=SimpleNamespace(source_strategy="injected_optimizer"),
        evaluations=[],
        context={"unit": "dimensionless"},
    )

    assert profile.profile_kind == "injected_optimizer"
    assert profile.optimizer_fqn.endswith("InjectedOptimizer")
    assert profile.gp_model_fqn is None
    assert profile.warm_start_eligible is False


def test_injected_optimizer_without_effective_corpus_keeps_training_unknown() -> None:
    class InjectedOptimizerWithoutCorpus:
        _config = {"n_initial": 1}
        _space = _native_space()
        _model = None

    generator = BayesianCandidateGenerator(
        search_space=AutotuneSearchSpace([{"name": "x", "lower": 0.0, "upper": 10.0}])
    )
    generator._optimizer = InjectedOptimizerWithoutCorpus()
    generator._botorch_available = True

    profile = generator._build_source_profile(
        candidate=SimpleNamespace(source_strategy="injected_optimizer"),
        evaluations=[object()],
        context={"unit": "dimensionless"},
    )

    assert profile.training_corpus_fingerprint is None
    assert profile.training_observation_count is None
    assert profile.warm_start_eligible is False


def test_source_profile_uses_canonical_effective_fit_profile() -> None:
    generator = BayesianCandidateGenerator(
        search_space=AutotuneSearchSpace([{"name": "x", "lower": 0.0, "upper": 10.0}])
    )
    seen: dict[str, object] = {}

    def effective_fit_profile(**kwargs):
        seen.update(kwargs)
        return {
            "profile_kind": "configured_native_gp",
            "optimizer_fqn": (
                "polisyos.scientist.methods.search.strategies.bayesian.BayesianOptimizer"
            ),
            "optimizer_config_fingerprint": "config/actual",
            "proposal_source": kwargs["proposal_source"],
            "search_space_fingerprint": generator._search_space._native.sobol_space_fingerprint(),
            "input_transform_fingerprint": "Normalize[0,1]",
            "input_transform_state_fingerprint": "transform/fit-state",
            "outcome_transform_fingerprint": "Standardize[m=1]",
            "outcome_transform_state_fingerprint": "outcome/fit-state",
            "noise_model_fingerprint": "GaussianLikelihood[inferred]",
            "noise_model_state_fingerprint": "likelihood/fit-state",
            "objective_fingerprint": kwargs["objective_fingerprint"],
            "context_fingerprint": kwargs["context_fingerprint"],
            "training_corpus_fingerprint": "corpus/actual-fit",
            "training_observation_count": 3,
            "gp_model_fqn": "botorch.models.gp_regression.SingleTaskGP",
            "warm_start_eligible": True,
        }

    generator._optimizer.effective_fit_profile = effective_fit_profile
    profile = generator._build_source_profile(
        candidate=SimpleNamespace(source_strategy="bayesian_acquisition"),
        evaluations=[],
        context={"year": 2030},
    )

    assert profile.profile_kind == "configured_native_gp"
    assert profile.training_corpus_fingerprint is None
    assert profile.warm_start_eligible is False
    assert seen == {}


def test_method_run_profile_binds_selected_objective_unit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def optional_stack_unavailable() -> None:
        from polisyos.scientist.methods.search.strategies.errors import (
            OptionalDependencyUnavailableError,
        )

        raise OptionalDependencyUnavailableError("run-profile unit binding test")

    monkeypatch.setattr(
        "polisyos.scientist.methods.search.strategies.bayesian.require_botorch",
        optional_stack_unavailable,
    )
    generator = BayesianCandidateGenerator(
        search_space=AutotuneSearchSpace([{"name": "x", "lower": 0.0, "upper": 1.0}]),
        primary_metric="candidate_cost",
        direction=MetricDirection.MINIMIZE,
    )
    objective_fingerprint = generator._objective_profile_fingerprint(unit="USD per resident")
    assert objective_fingerprint is not None

    profile = SearchMethodRunProfile(
        loop_id="loop-unit-binding",
        suite_ref=_ref(),
        method_fqn="example.methods.CandidateCostMethod",
        method_params_fingerprint="a" * 64,
        candidate_input_bindings={},
        data_snapshot_bindings={},
        method_seed=17,
        primary_metric="candidate_cost",
        direction="minimize",
        split="selection",
        unit="USD per resident",
        search_space_fingerprint="b" * 64,
        context_fingerprint="c" * 64,
        objective_fingerprint=objective_fingerprint,
    )
    generator.set_search_run_context({"loop": "unit-bound"})
    generator.set_search_method_run_profile(profile)
    assert generator._objective_profile_fingerprint() == objective_fingerprint
    assert generator._optimizer._run_objective_fingerprint == objective_fingerprint

    changed_unit = profile.model_copy(update={"unit": "EUR per resident"})
    with pytest.raises(ValueError, match="selected Bayesian objective basis"):
        generator.set_search_method_run_profile(changed_unit)


def test_search_iteration_history_preserves_origin_params_split_and_full_ids() -> None:
    native_space = _native_space()
    observations = [
        (
            f"sha256:{'c' * 64}",
            f"sha256:{'e' * 64}",
            7.0,
            "search-run-17",
            "selection",
            0.25,
        ),
        (
            f"sha256:{'f' * 64}",
            f"sha256:{'1' * 64}",
            2.0,
            "search-run-18",
            "holdout",
            0.75,
        ),
    ]
    iterations = [
        SearchIteration(
            iteration=index,
            candidate={
                "x": x,
                "_strategy_metadata": {
                    "candidate_id": candidate_id,
                    "evaluation_id": evaluation_id,
                    "origin": origin,
                    "split": split,
                },
            },
            objective_value=score,
            objective_details=[
                ObjectiveValue(
                    name="score",
                    raw_value=score,
                    direction=OptimizationDirection.MINIMIZE,
                )
            ],
            is_promising=True,
            stage_a_passed=True,
            stage_b_result={
                "candidate_id": candidate_id,
                "evaluation_id": evaluation_id,
                "origin": origin,
                "params": {"x": x},
                "score": score,
                "split": split,
            },
            duration_seconds=0.1,
            timestamp=datetime.now(UTC),
        )
        for index, (candidate_id, evaluation_id, x, origin, split, score) in enumerate(observations)
    ]
    generator = BayesianCandidateGenerator(search_space=native_space)

    evaluations = generator._history_to_evaluations(iterations)

    assert len(evaluations) == len(observations)
    assert evaluations[0].params_normalized != evaluations[1].params_normalized
    for evaluation, (candidate_id, evaluation_id, x, origin, split, _score) in zip(
        evaluations, observations, strict=True
    ):
        assert evaluation.candidate_id == candidate_id
        assert evaluation.params == {"x": x}
        assert evaluation.params_normalized == native_space.normalize({"x": x})
        assert evaluation.metadata["origin"] == origin
        assert evaluation.metadata["split"] == split
        assert evaluation.metadata["evaluation_id"] == evaluation_id
        assert evaluation.stage_b_result is not None
        assert evaluation.stage_b_result["params"] == {"x": x}


@pytest.mark.parametrize(
    "identity_field",
    ["candidate_id", "evaluation_id", "split", "origin"],
)
def test_history_identity_conflicts_fail_closed(identity_field: str) -> None:
    native_space = _native_space()
    values = {
        "candidate_id": ("candidate-id", "runtime-id", "metadata-id"),
        "evaluation_id": ("candidate-eval", "runtime-eval", "metadata-eval"),
        "split": ("selection", "holdout", "metadata-split"),
        "origin": ("candidate-origin", "runtime-origin", "metadata-origin"),
    }
    candidate_value, runtime_value, metadata_value = values[identity_field]
    canonical_identity = {
        "candidate_id": "shared-candidate-id",
        "evaluation_id": "shared-evaluation-id",
        "split": "selection",
        "origin": "shared-origin",
    }
    candidate_metadata = dict(canonical_identity)
    runtime_identity = dict(canonical_identity)
    metadata_identity = dict(canonical_identity)
    candidate_metadata[identity_field] = candidate_value
    runtime_identity[identity_field] = runtime_value
    metadata_identity[identity_field] = metadata_value

    iteration = SearchIteration(
        iteration=0,
        candidate={"x": 7.0, "_strategy_metadata": candidate_metadata},
        objective_value=0.25,
        objective_details=[
            ObjectiveValue(
                name="score",
                raw_value=0.25,
                direction=OptimizationDirection.MINIMIZE,
            )
        ],
        is_promising=True,
        stage_a_passed=True,
        stage_b_result={
            **runtime_identity,
            "metadata": metadata_identity,
            "params": {"x": 7.0},
            "score": 0.25,
        },
        duration_seconds=0.1,
        timestamp=datetime.now(UTC),
    )

    evaluations = BayesianCandidateGenerator(search_space=native_space)._history_to_evaluations(
        [iteration]
    )

    assert not any(evaluation.is_valid for evaluation in evaluations)


def test_policy_invalid_history_retains_resolved_score_outside_training(tmp_path: Path) -> None:
    class Mutation(MutationArtifact):
        x: float

    store = FileSystemCAS(tmp_path / "cas")
    suite = BenchmarkSuite(suite_id="policy-status", kind="generic")
    suite_ref = persist_benchmark_suite(store, suite, return_selected_profile=True)
    edges = [input_ref_from_artifact_ref(suite_ref, role="benchmark_suite")]
    generator = BayesianCandidateGenerator(
        search_space=_native_space(),
        direction=MetricDirection.MINIMIZE,
        unit="dimensionless",
        compare_split=BenchmarkSplit.SELECTION,
    )
    generator._configure_source_store(store)
    measurements = iter((-100.0, 5.0))

    def measure(candidate: dict[str, Any], _context: dict[str, Any]) -> dict[str, Any]:
        score = next(measurements)
        mutation = Mutation(loop_id="policy-history", x=float(candidate["x"]))
        candidate_ref = persist_mutation_artifact(
            store, mutation, inputs=edges, return_selected_profile=True
        )
        evaluation = BenchmarkEvaluation(
            loop_id=mutation.loop_id,
            suite_id=suite.suite_id,
            suite_version=suite.suite_version,
            candidate_ref=candidate_ref,
            selection_metrics={"score": score},
            metadata={"metric_unit": "dimensionless"},
            runtime_split_type=BenchmarkSplit.SELECTION,
        )
        evaluation_ref = persist_benchmark_evaluation(
            store, evaluation, inputs=edges, return_selected_profile=True
        )
        result = {
            "simulation_results": {"score": score, "metric_units": {"score": "dimensionless"}},
            "metadata": {"evaluation_artifact_ref": evaluation_ref.model_dump(mode="json")},
            "feedback": {"status": evaluation.status, "verdict": "APPROVE"},
        }
        if score == -100.0:
            result["policy_evaluation"] = None
        return result

    result = SearchController(
        config=SearchConfig(
            stopping=MaxIterations(2),
            objective=CompositeObjective(
                [
                    _ConfiguredSearchMetricObjective(
                        "score", "minimize", expected_unit="dimensionless"
                    )
                ]
            ),
            enable_stage_a=False,
        ),
        candidate_generator=generator,
        stage_a_evaluator=lambda _candidate, _context: (0.0, True),
        stage_b_evaluator=measure,
    ).run({})
    invalid, optional = result.history
    assert (invalid.policy_evaluation_status, optional.policy_evaluation_status) == (
        "invalid",
        "missing",
    )
    assert result.best_objective == 5.0
    unverified_mapping = {
        "candidate": invalid.candidate,
        "stage_b_result": invalid.stage_b_result,
        "policy_evaluation_status": "valid",
        "timestamp": invalid.timestamp,
    }
    observations = generator._history_to_evaluations([invalid, optional, unverified_mapping])
    assert [row.scalar_score for row in observations] == [-100.0, 5.0, -100.0]
    assert all(row.score_status is ObjectiveScoreStatus.AVAILABLE for row in observations)
    assert [row.status for row in observations] == [
        EvaluationStatus.STAGE_B_ERROR,
        EvaluationStatus.SUCCESS,
        EvaluationStatus.STAGE_B_ERROR,
    ]
    assert observations[0].metadata["policy_evaluation_status"] == "invalid"
    assert observations[2].metadata["policy_evaluation_status"] == "source_unverified"
    assert generator._optimizer._effective_training_corpus(observations) == [observations[1]]


def test_history_without_score_is_not_a_successful_zero_observation() -> None:
    generator = BayesianCandidateGenerator(search_space=_native_space())

    evaluations = generator._history_to_evaluations([{"x": 7.0}])

    assert not any(evaluation.is_valid for evaluation in evaluations)
    assert all(
        not (evaluation.status is EvaluationStatus.SUCCESS and evaluation.scalar_score == 0.0)
        for evaluation in evaluations
    )


def test_history_normalizes_executed_integer_and_retains_relaxed_proposal() -> None:
    space = SearchSpace(bounds=[ParameterBounds("n", 0, 1, ParameterType.INTEGER)])
    generator = BayesianCandidateGenerator(search_space=space)
    valid = {
        "candidate": {"n": 0, "_strategy_metadata": {"proposal_vector": [0.9]}},
        "stage_b_result": {"simulation_results": {"score": 0.25}},
        "timestamp": "2026-01-10T12:34:56Z",
    }
    invalid = [
        {"candidate": {"params": params}, "stage_b_result": valid["stage_b_result"]}
        for params in ({}, {"n": True}, {"n": 2}, {"n": 0, "extra": 1})
    ]

    evaluations = generator._history_to_evaluations([valid, *invalid])

    assert len(evaluations) == 1
    (evaluation,) = evaluations
    assert evaluation.params == {"n": 0}
    assert evaluation.params_normalized == (0.0,)
    assert evaluation.metadata["proposal_vector"] == [0.9]
    assert evaluation.timestamp == datetime(2026, 1, 10, 12, 34, 56, tzinfo=UTC)
    assert evaluation.scalar_score is None


def test_unbound_history_keeps_unknown_historical_time() -> None:
    generator = BayesianCandidateGenerator(search_space=_native_space())
    (evaluation,) = generator._history_to_evaluations([{"x": 7.0, "score": 0.5}])

    assert evaluation.timestamp is None
    assert evaluation.params == {"x": 7.0}
    assert evaluation.objectives[0].raw_value == -0.5
    assert generator._optimizer._effective_training_corpus([evaluation]) == []
    assert generator._optimizer._proposal_occupancy([evaluation], pending=None) == []


def test_primary_metric_admission_uses_source_rule_and_retains_unbound_diagnostics() -> None:
    generator = BayesianCandidateGenerator(
        search_space=_native_space(),
        primary_metric="score",
        direction=MetricDirection.MAXIMIZE,
    )

    def history_row(
        stage_b_result: dict[str, object], objective_value: float = 123.0
    ) -> SearchIteration:
        return SearchIteration(
            iteration=0,
            candidate={"x": 2.0},
            objective_value=objective_value,
            objective_details=[
                ObjectiveValue(
                    name="score",
                    raw_value=objective_value,
                    direction=OptimizationDirection.MINIMIZE,
                )
            ],
            is_promising=True,
            stage_a_passed=True,
            stage_b_result=stage_b_result,
            duration_seconds=0.1,
            timestamp=datetime.now(UTC),
        )

    sourced = generator._history_to_evaluations(
        [history_row({"simulation_results": {"score": 0.8}})]
    )[0]
    # A numeric observation without the declared source unit is diagnostic.
    assert not sourced.is_valid
    assert sourced.scalar_score is None
    assert sourced.objectives[0].raw_value == -0.8
    assert sourced.objectives[0].score_status is ObjectiveScoreStatus.UNAVAILABLE
    assert sourced.objectives[0].score_assessment is not None
    assert sourced.objectives[0].score_assessment.rule_spec is not None
    assert '"source_direction":"maximize"' in sourced.objectives[0].score_assessment.rule_spec

    # Entry-level scalar claims remain visible only as unbound diagnostic values.
    legacy = generator._history_to_evaluations([history_row({})])[0]
    assert not legacy.is_valid
    assert legacy.scalar_score is None
    assert legacy.objectives[0].raw_value == -123.0
    assert legacy.score_status is ObjectiveScoreStatus.UNAVAILABLE

    malformed = generator._history_to_evaluations(
        [history_row({"simulation_results": {"score": "not-a-number"}})]
    )[0]
    assert not malformed.is_valid
    assert malformed.scalar_score is None
    assert malformed.score_status is ObjectiveScoreStatus.INVALID

    conflicting = generator._history_to_evaluations(
        [history_row({"score": 0.8, "simulation_results": {"score": 0.9}})]
    )[0]
    assert not conflicting.is_valid
    assert conflicting.scalar_score is None
    assert conflicting.score_status is ObjectiveScoreStatus.INVALID


class TestBenchmarkToEvaluation:
    def test_uses_typed_physical_coordinates_and_retains_supplied_proposal_vector(self):
        bench = BenchmarkEvaluation(
            loop_id="typed-physical",
            suite_id="floating-endpoints",
            candidate_ref=_ref(),
            holdout_metrics={"score": 0.8},
            runtime_split_type=BenchmarkSplit.HOLDOUT,
            metadata={"metric_unit": "dimensionless", "params_normalized": [0.9]},
        )
        integer_space = SearchSpace(bounds=[ParameterBounds("n", 0, 1, ParameterType.INTEGER)])

        def convert(params, space):
            return benchmark_to_evaluation(
                bench.model_copy(update={"metadata": {**bench.metadata, "params": params}}),
                primary_metric="score",
                search_space=space,
                expected_unit="dimensionless",
            )

        integer = convert({"n": 0}, integer_space)
        assert integer is not None and integer.is_valid
        assert integer.params_normalized == (0.0,)
        assert integer.metadata["proposal_vector"] == [0.9]
        for params in ({}, {"n": 2}, {"n": True}, {"n": 0.5}):
            assert convert(params, integer_space) is None

        continuous_space = _native_space()
        low = convert({"x": 0}, continuous_space)
        high = convert({"x": 10}, continuous_space)
        assert low is not None and high is not None
        assert low.params_normalized == (0.0,)
        assert high.params_normalized == (1.0,)
        assert low.scalar_score == high.scalar_score == -0.8

    def test_converts_evaluation(self):
        bench = BenchmarkEvaluation(
            loop_id="loop1",
            suite_id="suite1",
            candidate_ref=_ref(),
            holdout_metrics={"score": 0.8},
            runtime_split_type=BenchmarkSplit.HOLDOUT,
            metadata={
                "metric_unit": "dimensionless",
                "params": {"x": 0.2, "y": 0.4, "z": 0.6},
                "params_normalized": [0.2, 0.4, 0.6],
            },
        )
        result = benchmark_to_evaluation(
            bench,
            primary_metric="score",
            direction=MetricDirection.MAXIMIZE,
            dim=3,
            expected_unit="dimensionless",
        )
        assert result is not None
        assert result.scalar_score == -0.8
        assert result.stage_a_passed is True
        assert result.is_valid
        assert result.score_assessment is not None
        assert result.metadata["search_source_assurance"] == (
            "generic_caller_declared_candidate_only"
        )
        assert result.stage_b_result == {
            "metrics": {"score": 0.8},
            "metric_units": {"score": "dimensionless"},
        }
        assert (
            benchmark_to_evaluation(
                bench.model_copy(update={"status": "failed"}),
                primary_metric="score",
                direction=MetricDirection.MAXIMIZE,
                dim=3,
                expected_unit="dimensionless",
            )
            is None
        )

    def test_returns_none_for_missing_metric(self):
        bench = BenchmarkEvaluation(
            loop_id="loop1",
            suite_id="suite1",
            candidate_ref=_ref(),
            holdout_metrics={"other": 0.5},
        )
        result = benchmark_to_evaluation(bench, primary_metric="score")
        # Either None (no deps) or None (missing metric)
        assert result is None

    def test_preserves_full_identity_split_origin_and_candidate_params(self):
        native_space = _native_space()
        observations = [
            (f"sha256:{'b' * 64}", f"sha256:{'d' * 64}", 7.0, "benchmark-run-17"),
            (f"sha256:{'2' * 64}", f"sha256:{'3' * 64}", 2.0, "benchmark-run-18"),
        ]
        for candidate_id, evaluation_id, x, origin in observations:
            bench = BenchmarkEvaluation(
                loop_id="loop1",
                suite_id="suite1",
                candidate_ref=_ref_with_id(candidate_id),
                selection_metrics={"score": 0.8},
                holdout_metrics={"score": 0.4},
                runtime_split_type=BenchmarkSplit.SELECTION,
                metadata={
                    "metric_unit": "dimensionless",
                    "evaluation_id": evaluation_id,
                    "origin": origin,
                    "params": {"x": x},
                    "params_normalized": list(native_space.normalize({"x": x})),
                    "split": "selection",
                },
            )

            result = benchmark_to_evaluation(
                bench,
                primary_metric="score",
                direction=MetricDirection.MAXIMIZE,
                split=BenchmarkSplit.SELECTION,
                dim=1,
                expected_unit="dimensionless",
            )

            assert result is not None
            assert result.candidate_id == candidate_id
            assert result.params == {"x": x}
            assert result.params_normalized == native_space.normalize({"x": x})
            assert result.metadata["evaluation_id"] == evaluation_id
            assert result.metadata["origin"] == origin
            assert result.metadata["split"] == "selection"

    def test_rejects_metadata_split_conflicting_with_typed_runtime_split(self):
        native_space = _native_space()
        bench = BenchmarkEvaluation(
            loop_id="loop1",
            suite_id="suite1",
            candidate_ref=_ref_with_id(f"sha256:{'b' * 64}"),
            selection_metrics={"score": 0.8},
            runtime_split_type=BenchmarkSplit.SELECTION,
            metadata={
                "metric_unit": "dimensionless",
                "evaluation_id": f"sha256:{'d' * 64}",
                "origin": "benchmark-run-conflict",
                "params": {"x": 7.0},
                "params_normalized": list(native_space.normalize({"x": 7.0})),
                "split": "holdout",
            },
        )

        result = benchmark_to_evaluation(
            bench,
            primary_metric="score",
            direction=MetricDirection.MAXIMIZE,
            split=BenchmarkSplit.SELECTION,
            dim=1,
            expected_unit="dimensionless",
        )

        assert result is None or not result.is_valid

    def test_methodjob_unit_metadata_without_cas_verifier_is_refused(self):
        native_space = _native_space()
        bench = BenchmarkEvaluation(
            loop_id="loop1",
            suite_id="suite1",
            candidate_ref=_ref_with_id(f"sha256:{'b' * 64}"),
            selection_metrics={"score": 0.8},
            method_result_ref=_ref(),
            runtime_split_type=BenchmarkSplit.SELECTION,
            metadata={
                "candidate_id": f"sha256:{'b' * 64}",
                "evaluation_id": f"sha256:{'d' * 64}",
                "origin": "benchmark-run-metadata-unit-only",
                "params": {"x": 7.0},
                "params_normalized": list(native_space.normalize({"x": 7.0})),
                "split": "selection",
                "metric_unit": "dimensionless",
            },
        )

        assert (
            benchmark_to_evaluation(
                bench,
                primary_metric="score",
                direction=MetricDirection.MAXIMIZE,
                split=BenchmarkSplit.SELECTION,
                dim=1,
                search_space=native_space,
                expected_unit="dimensionless",
            )
            is None
        )

    def test_merges_canonical_artifact_id_wire_identity_and_rejects_distinct_wire_id(self):
        native_space = _native_space()
        typed_ref = ArtifactRef(
            artifact_id=ArtifactID.from_sha256_hex("a" * 64),
            kind="test",
            media_type="application/json",
        )
        round_tripped_ref = ArtifactRef.model_validate_json(typed_ref.model_dump_json())
        canonical_wire_id = round_tripped_ref.model_dump(mode="json")["artifact_id"]

        assert isinstance(round_tripped_ref.artifact_id, ArtifactID)
        assert canonical_wire_id == f"sha256:{'a' * 64}"
        metadata = {
            "candidate_id": canonical_wire_id,
            "evaluation_id": f"sha256:{'d' * 64}",
            "origin": "benchmark-run-canonical-id",
            "metric_unit": "dimensionless",
            "params": {"x": 7.0},
            "split": "selection",
        }
        accepted_bench = BenchmarkEvaluation(
            loop_id="loop1",
            suite_id="suite1",
            candidate_ref=round_tripped_ref,
            selection_metrics={"score": 0.8},
            runtime_split_type=BenchmarkSplit.SELECTION,
            metadata=metadata,
        )

        accepted = benchmark_to_evaluation(
            accepted_bench,
            primary_metric="score",
            direction=MetricDirection.MAXIMIZE,
            split=BenchmarkSplit.SELECTION,
            dim=1,
            search_space=native_space,
            expected_unit="dimensionless",
        )

        assert accepted is not None
        assert accepted.is_valid
        assert accepted.candidate_id == canonical_wire_id

        rejected_bench = accepted_bench.model_copy(
            update={"metadata": {**metadata, "candidate_id": f"sha256:{'b' * 64}"}}
        )
        rejected = benchmark_to_evaluation(
            rejected_bench,
            primary_metric="score",
            direction=MetricDirection.MAXIMIZE,
            split=BenchmarkSplit.SELECTION,
            dim=1,
            search_space=native_space,
            expected_unit="dimensionless",
        )

        assert rejected is None or not rejected.is_valid
