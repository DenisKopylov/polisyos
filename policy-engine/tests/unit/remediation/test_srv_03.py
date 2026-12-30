"""Current-head characterization for the SRV-03 autotune caller migration."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from pydantic import AliasChoices, Field, ValidationError

from polisyos.core.artifacts.manifest import ArtifactRef, input_ref_from_artifact_ref
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.scientist.methods.autotune import (
    BenchmarkEvaluation,
    BenchmarkSplit,
    BenchmarkSuite,
    ChampionRegistry,
    MetricDirection,
    MutationArtifact,
    PromotionPolicy,
    SearchLoopRunner,
    SearchLoopSpec,
    persist_benchmark_suite,
)
from polisyos.scientist.methods.autotune.models import (
    load_model_artifact,
    persist_benchmark_evaluation,
)
from polisyos.scientist.methods.autotune.runtime import (
    PydanticMutationCodec,
    SequenceCandidateGenerator,
)
from polisyos.scientist.methods.search.adapters import LegacySearchServiceAdapter
from polisyos.scientist.methods.search.contracts import (
    EvaluationBundle,
    SearchStatus,
    read_search_interruption,
)
from polisyos.scientist.methods.search.controller import SearchConfig, SearchController
from polisyos.scientist.methods.search.lifecycle import _SearchLifecycleOwner
from polisyos.scientist.methods.search.objective import (
    CompositeObjective,
    ObjectiveScoreStatus,
    ObjectiveValue,
    OptimizationDirection,
    RawMetricObjective,
)
from polisyos.scientist.methods.search.sentinels import (
    SentinelCandidate,
    SentinelInjector,
    SentinelKind,
    SentinelSet,
)
from polisyos.scientist.methods.search.stopping import CostBudgetStopping, MaxIterations

# The repository's test suite uses assert-based pytest witnesses by design.
# ruff: noqa: S101

if TYPE_CHECKING:
    from pathlib import Path


class _CostObjective:
    @property
    def name(self) -> str:
        return "cost"

    def evaluate(self, results: dict[str, Any]) -> ObjectiveValue:
        return ObjectiveValue(
            name=self.name,
            raw_value=float(results["cost"]),
            direction=OptimizationDirection.MINIMIZE,
        )


class _TraceBatchGenerator:
    """Generate the fixed current-head trace used before the native cutover."""

    def __init__(self) -> None:
        self._batches = [
            [],
            [
                {
                    "candidate_id": "sentinel",
                    "__sentinel__": {"sentinel_id": "srv03-sentinel"},
                    "cost": 100.0,
                },
                {"candidate_id": "evaluator-error", "cost": 9.0},
            ],
            [{"candidate_id": "resumed", "cost": 1.0}],
        ]
        self.context_history: list[dict[str, Any]] = []

    def generate_batch(
        self,
        history: list[Any],
        current_best: dict[str, Any] | None,
        context: dict[str, Any],
        batch_size: int,
    ) -> list[dict[str, Any]]:
        del history, current_best, batch_size
        self.context_history.append(dict(context["search_state"]))
        return list(self._batches.pop(0)) if self._batches else []

    def generate(
        self,
        history: list[Any],
        current_best: dict[str, Any] | None,
        context: dict[str, Any],
    ) -> dict[str, Any]:
        del history, current_best, context
        raise AssertionError("the characterization must use the batch path")


@pytest.mark.parametrize(
    "owner_type",
    [SearchController, _SearchLifecycleOwner],
    ids=["compatibility-facade", "native-owner"],
)
def test_current_controller_trace_preserves_warm_sentinel_empty_error_resume(
    owner_type: type[SearchController] | type[_SearchLifecycleOwner],
) -> None:
    """Freeze lifecycle, counters, and detached request context before cutover."""
    generator = _TraceBatchGenerator()
    evaluated: list[str] = []

    def stage_b(candidate: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        del context
        candidate_id = str(candidate["candidate_id"])
        evaluated.append(candidate_id)
        simulation_results = {
            "candidate_cost_eur": candidate["cost"],
            "metric_units": {"candidate_cost_eur": "EUR"},
        }
        if candidate_id == "evaluator-error":
            return {
                "simulation_results": simulation_results,
                "feedback": {"verdict": "REJECT", "reason": "evaluator_error"},
            }
        return {
            "simulation_results": simulation_results,
            "feedback": {"verdict": "APPROVE"},
        }

    controller = owner_type(
        config=SearchConfig(
            stopping=MaxIterations(2),
            objective=CompositeObjective(
                [
                    RawMetricObjective(
                        "candidate_cost_eur",
                        direction=OptimizationDirection.MINIMIZE,
                        expected_unit="EUR",
                    )
                ]
            ),
            batch_size=2,
            initial_evaluations=[
                {
                    "candidate": {"candidate_id": "warm", "cost": 10.0},
                    "objective_value": 10.0,
                    "is_promising": True,
                }
            ],
        ),
        candidate_generator=generator,
        stage_a_evaluator=lambda candidate, context: (0.0, True),
        stage_b_evaluator=stage_b,
    )

    result = controller.run(initial_context={"run_id": "srv03-characterization"})

    assert evaluated == ["sentinel", "evaluator-error", "resumed"]
    assert [record.candidate["candidate_id"] for record in result.history] == [
        "warm",
        "evaluator-error",
        "resumed",
    ]
    assert result.best_candidate == {"candidate_id": "resumed", "cost": 1.0}
    assert result.best_objective == 1.0
    assert result.stage_a_evaluations == 3
    assert result.stage_b_evaluations == 3
    assert result.telemetry["sentinel_evaluations"] == 1
    assert result.telemetry["scientific_evaluations"] == 2
    warm = result.history[0]
    assert warm.score_status is ObjectiveScoreStatus.NOT_ESTABLISHED
    assert warm.objective_value is None
    assert not warm.is_promising
    assert result.telemetry["training_evaluations"] == 0
    assert result.telemetry["generation_transition"]["kind"] == "transient_empty"
    # Sentinel observations are counted separately and intentionally do not
    # enter the ordinary history visible to the next generator call.
    assert [state["history_length"] for state in generator.context_history] == [1, 1, 2]


@pytest.mark.parametrize("boundary", ["evaluator", "feedback", "budget_read"])
def test_lifecycle_owner_propagates_evaluator_exception_with_failed_partial(
    boundary: str,
) -> None:
    """Read the interrupted outcome without admitting the failed evaluation."""

    class _OneCandidate:
        def generate(
            self,
            history: list[Any],
            current_best: dict[str, Any] | None,
            context: dict[str, Any],
        ) -> dict[str, Any]:
            del history, current_best, context
            return {"candidate_id": "stage-b-failure", "cost": 1.0}

    error = RuntimeError("stage_b_failed")
    budget_reader_failed = False

    class _BudgetCriterion(CostBudgetStopping):
        def state_keys(self) -> tuple[str, ...]:
            if budget_reader_failed:
                raise RuntimeError("budget view unavailable")
            return super().state_keys()

    def stage_b(candidate: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        nonlocal budget_reader_failed
        del context
        if candidate["cost"] == 1.0 and boundary != "feedback":
            budget_reader_failed = boundary == "budget_read"
            raise error
        return {
            "simulation_results": {
                "candidate_cost_eur": candidate["cost"],
                "metric_units": {"candidate_cost_eur": "EUR"},
            },
            "feedback": {"verdict": "APPROVE"} if candidate["cost"] == 2.0 else None,
        }

    owner = _SearchLifecycleOwner(
        config=SearchConfig(
            stopping=_BudgetCriterion(max_cost_usd=1.0),
            objective=CompositeObjective(
                [
                    RawMetricObjective(
                        "candidate_cost_eur",
                        direction=OptimizationDirection.MINIMIZE,
                        expected_unit="EUR",
                    )
                ]
            ),
        ),
        candidate_generator=_OneCandidate(),
        stage_a_evaluator=lambda candidate, context: (0.0, True),
        stage_b_evaluator=stage_b,
    )

    with pytest.raises(AttributeError if boundary == "feedback" else RuntimeError) as raised:
        owner.run(
            {"run_id": "srv03-stage-b-failure", "cumulative_cost_usd": 0.25},
            initial_candidate={"candidate_id": "prior", "cost": 2.0},
        )

    if boundary != "feedback":
        assert raised.value is error
    assert owner._status is SearchStatus.FAILED
    interrupted = read_search_interruption(raised.value)
    assert interrupted is not None
    assert interrupted.phase == "evaluation"
    partial = interrupted.result
    assert partial.stopping_reason == "evaluation_failed"
    assert partial.status is SearchStatus.FAILED
    assert [record.candidate for record in partial.history] == [
        {"candidate_id": "prior", "cost": 2.0}
    ]
    assert partial.best_candidate == partial.history[0].candidate
    assert partial.best_objective == 2.0
    assert [point["candidate"] for point in partial.pareto_front] == [partial.best_candidate]
    assert partial.telemetry["budget_available"] is (boundary != "budget_read")
    assert partial.telemetry["budget_spent"] == (None if boundary == "budget_read" else 0.25)
    assert partial.telemetry["work_attempts"]["evaluation"] == {
        "started": 2,
        "completed": 1,
        "failed": 1,
        "cancelled": 0,
    }
    assert owner._run_state.evaluation_iterations == 1
    assert owner._run_lock.acquire(blocking=False)
    owner._run_lock.release()


class _RunnerMutation(MutationArtifact):
    value: int


class _ReservedSubjectMutation(_RunnerMutation):
    semantic: dict[str, str]
    strategy_metadata: dict[str, str] = Field(
        validation_alias=AliasChoices("strategy_metadata", "_strategy_metadata")
    )


class _IdentityGenerator:
    def __init__(self, candidate_id: object, *, include_id: bool = True) -> None:
        self._candidate_id = candidate_id
        self._include_id = include_id

    def generate(
        self,
        history: list[Any],
        current_best: dict[str, Any] | None,
        context: dict[str, Any],
    ) -> dict[str, Any]:
        del history, current_best, context
        payload: dict[str, Any] = {"cost": 1.0}
        if self._include_id:
            payload["candidate_id"] = self._candidate_id
        return payload


def _identity_service(
    candidate_id: object,
    *,
    include_id: bool = True,
) -> LegacySearchServiceAdapter:
    return LegacySearchServiceAdapter(
        SearchController(
            config=SearchConfig(
                stopping=MaxIterations(1),
                objective=CompositeObjective([_CostObjective()]),
            ),
            candidate_generator=_IdentityGenerator(candidate_id, include_id=include_id),
            stage_a_evaluator=lambda candidate, context: (0.0, True),
            stage_b_evaluator=lambda candidate, context: {
                "simulation_results": {"cost": 1.0},
                "feedback": {"verdict": "APPROVE"},
            },
        )
    )


@pytest.mark.parametrize("candidate_id", [0, ""])
def test_native_service_rejects_explicit_falsy_candidate_id(candidate_id: object) -> None:
    """Only an absent ID may use generated identity; falsy IDs must not be rewritten."""
    service = _identity_service(candidate_id)

    with pytest.raises(ValueError, match="explicit non-empty string"):
        service.ask(goal=None, search_space=None, context={})


def test_legacy_ask_tell_adapter_shares_facade_lifecycle_owner() -> None:
    """The compatibility adapter and facade observe one ask/tell run ledger."""
    service = _identity_service("shared-owner")

    assert service.owner is service.controller._lifecycle_owner
    proposal = service.ask(goal=None, search_space=None, context={})[0]
    result = service.tell(
        proposal.candidate_id,
        EvaluationBundle(
            objective_value=1.0,
            is_promising=True,
            stage_a_passed=True,
            stage_b_result={
                "simulation_results": {"cost": 1.0},
                "feedback": {"verdict": "APPROVE"},
            },
        ),
    )

    assert service.controller._run_state is service.owner._run_state
    assert service.controller._run_state.evaluation_iterations == 1
    assert result.history_length == 1
    assert result.best_candidate is None
    assert result.best_objective is None


def test_native_service_preserves_negative_string_candidate_id() -> None:
    """A valid negative string remains the evaluator's identity."""
    service = _identity_service("-1")

    proposal = service.ask(goal=None, search_space=None, context={})[0]

    assert proposal.candidate_id == "-1"
    assert proposal.payload["candidate_id"] == "-1"


def test_native_service_generates_id_only_when_candidate_id_is_absent() -> None:
    """Generated IDs remain the fallback for payloads with no identity field."""
    service = _identity_service(None, include_id=False)

    proposal = service.ask(goal=None, search_space=None, context={})[0]

    assert proposal.candidate_id == "candidate_0_0"
    assert "candidate_id" not in proposal.payload


class _RunnerEvaluator:
    def __init__(
        self,
        mutation_type: type[_RunnerMutation] = _RunnerMutation,
        *,
        metric_unit: str | None = "dimensionless",
        runtime_split_type: BenchmarkSplit = BenchmarkSplit.HOLDOUT,
    ) -> None:
        self.mutation_type = mutation_type
        self.metric_unit = metric_unit
        self.runtime_split_type = runtime_split_type
        self.seen: list[tuple[ArtifactRef, int, object]] = []

    def evaluate(
        self,
        candidate_ref: ArtifactRef,
        suite_ref: ArtifactRef,
        context: dict[str, Any],
    ) -> BenchmarkEvaluation:
        del suite_ref
        candidate = load_model_artifact(context["store"], candidate_ref, self.mutation_type)
        self.seen.append((candidate_ref, candidate.value, context.get("sentinel_role")))
        score = float(candidate.value)
        return BenchmarkEvaluation(
            loop_id="srv03-loop",
            suite_id="srv03-suite",
            suite_version="1.0",
            candidate_ref=candidate_ref,
            selection_metrics={"score": score},
            holdout_metrics={"score": score},
            sample_counts={
                BenchmarkSplit.SELECTION.value: 1,
                BenchmarkSplit.HOLDOUT.value: 1,
            },
            guardrails={"score_present": True},
            promotable=True,
            runtime_split_type=self.runtime_split_type,
            metadata={} if self.metric_unit is None else {"metric_unit": self.metric_unit},
        )


def test_current_autotune_runner_characterizes_real_cas_consumer_path(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """The autotune caller persists evaluated candidates and promotes the best one."""

    def fail_legacy_controller_run(*args: object, **kwargs: object) -> None:
        del args, kwargs
        raise AssertionError("autotune must use the native service driver")

    def fail_legacy_controller_init(*args: object, **kwargs: object) -> None:
        del args, kwargs
        raise AssertionError("autotune must not construct the compatibility controller")

    monkeypatch.setattr(SearchController, "run", fail_legacy_controller_run)
    monkeypatch.setattr(SearchController, "__init__", fail_legacy_controller_init)

    store = FileSystemCAS(tmp_path / "cas")
    registry = ChampionRegistry(root=tmp_path / "registry", store=store)
    suite_ref = persist_benchmark_suite(
        store,
        BenchmarkSuite(suite_id="srv03-suite", suite_version="1.0"),
    )
    spec = SearchLoopSpec(
        loop_id="srv03-loop",
        mutation_codec=PydanticMutationCodec(_RunnerMutation),
        candidate_generator=SequenceCandidateGenerator(
            [
                _RunnerMutation(loop_id="srv03-loop", value=2),
                _RunnerMutation(loop_id="srv03-loop", value=7),
            ]
        ),
        benchmark_evaluator=_RunnerEvaluator(),
        promotion_policy=PromotionPolicy(
            loop_id="srv03-loop",
            primary_metric="score",
            unit="dimensionless",
            direction=MetricDirection.MAXIMIZE,
            compare_split=BenchmarkSplit.HOLDOUT,
            min_sample_count=1,
            required_guardrails=["score_present"],
        ),
    )

    result = SearchLoopRunner(store=store, registry=registry).run(
        spec,
        suite_ref=suite_ref,
        initial_candidate=_RunnerMutation(loop_id="srv03-loop", value=1),
        context={"request_id": "srv03-user-path"},
        max_iterations=3,
    )

    assert result.best_candidate == {
        "loop_id": "srv03-loop",
        "artifact_version": "1.0",
        "search_space_version": "1.0",
        "notes": [],
        "value": 7,
    }
    assert result.iterations_completed == 3
    assert result.stage_a_evaluations == 0
    assert result.stage_b_evaluations == 3
    champion = registry.get("srv03-loop")
    assert champion is not None
    persisted_candidate_ref = champion.candidate_ref

    fresh_store = FileSystemCAS(tmp_path / "cas")
    fresh_registry = ChampionRegistry(root=tmp_path / "registry", store=fresh_store)
    fresh_champion = fresh_registry.get("srv03-loop")
    assert fresh_store is not store
    assert fresh_champion is not None
    assert fresh_champion.candidate_ref == persisted_candidate_ref

    promoted = load_model_artifact(fresh_store, persisted_candidate_ref, _RunnerMutation)
    assert promoted.model_dump(mode="json") == result.best_candidate
    assert result.best_objective == -7.0
    assert [record.score_status.value for record in result.history] == ["available"] * 3


@pytest.mark.parametrize("marker_retained", [True, False])
def test_actual_runner_benchmarks_and_persists_control_without_promoting_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    marker_retained: bool,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    registry = ChampionRegistry(root=tmp_path / "registry", store=store)
    suite_ref = persist_benchmark_suite(
        store, BenchmarkSuite(suite_id="srv03-suite", suite_version="1.0")
    )
    ordinary = SequenceCandidateGenerator(
        [_RunnerMutation(loop_id="srv03-loop", value=value) for value in (2, 7, 3)]
    )
    injector = SentinelInjector(
        SentinelSet(
            set_id="srv03-controls",
            suite_id="srv03-suite",
            injection_rate=2,
            sentinels=[
                SentinelCandidate(
                    sentinel_id="srv03-control",
                    kind=SentinelKind.REGRESSION,
                    candidate=_RunnerMutation(loop_id="srv03-loop", value=99).model_dump(
                        mode="json"
                    ),
                )
            ],
        )
    )
    benchmark = _RunnerEvaluator()
    policy = PromotionPolicy(
        loop_id="srv03-loop",
        primary_metric="score",
        unit="dimensionless",
        compare_split=BenchmarkSplit.HOLDOUT,
        required_guardrails=["score_present"],
    )
    spec = SearchLoopSpec(
        loop_id="srv03-loop",
        mutation_codec=PydanticMutationCodec(_RunnerMutation),
        candidate_generator=injector.wrap_candidate_generator(ordinary),
        benchmark_evaluator=benchmark,
        promotion_policy=policy,
    )

    runner = SearchLoopRunner(store=store, registry=registry)
    if not marker_retained:
        # The real injector still issues the control occurrence. A producer
        # mutation removing the carrier must never reclassify it as ordinary.
        original = SentinelInjector._decorated_sentinel

        def remove_marker(
            injector: SentinelInjector, sentinel: SentinelCandidate
        ) -> dict[str, Any]:
            candidate = original(injector, sentinel)
            candidate.pop("__sentinel__")
            return candidate

        monkeypatch.setattr(SentinelInjector, "_decorated_sentinel", remove_marker)
        with pytest.raises(ValueError, match="search_sentinel_role_invalid") as raised:
            runner.run(spec, suite_ref=suite_ref, max_iterations=3)
        assert [value for _, value, _ in benchmark.seen] == [2, 7]
        interruption = read_search_interruption(raised.value)
        assert interruption is not None
        assert interruption.result.stage_b_evaluations == 2
        assert interruption.result.telemetry["sentinel_stage_b_evaluations"] == 0
        assert interruption.result.best_objective == -7.0
        return

    result = runner.run(spec, suite_ref=suite_ref, max_iterations=3)

    assert [value for _, value, _ in benchmark.seen] == [2, 7, 99, 3]
    sentinel_ref, _, role = benchmark.seen[2]
    assert role is not None
    assert result.telemetry["sentinel_evaluations"] == 1
    assert result.stage_b_evaluations == 4
    assert [step.candidate["value"] for step in result.history] == [2, 7, 3]
    assert result.best_objective == -7.0
    assert result.best_candidate is not None
    assert result.best_candidate["value"] == 7
    assert [point["candidate"]["value"] for point in result.pareto_front] == [7]

    fresh_store = FileSystemCAS(tmp_path / "cas")
    fresh_registry = ChampionRegistry(root=tmp_path / "registry", store=fresh_store)
    champion = fresh_registry.get("srv03-loop")
    assert champion is not None
    assert champion.candidate_ref == benchmark.seen[1][0]
    [control_ref] = [
        ArtifactRef.model_validate(raw)
        for raw in result.telemetry["sentinel_benchmark_evaluation_refs"]
    ]
    assert control_ref.manifest_profile_sha256 is not None
    control = load_model_artifact(fresh_store, control_ref, BenchmarkEvaluation)
    assert control.candidate_ref == sentinel_ref
    assert control.sentinel_role == role
    assert control.primary_value(split=BenchmarkSplit.HOLDOUT, metric="score") == 99.0
    assert control.promotable is False
    # Independently replay the ordinary promotion API with the same persisted role,
    # including a caller reasserting the earlier evaluator's promising flag.
    evaluation_ref = persist_benchmark_evaluation(
        fresh_store,
        control.model_copy(update={"promotable": True}),
        inputs=[input_ref_from_artifact_ref(suite_ref, role="benchmark_suite")],
    )
    denied = fresh_registry.consider_promotion(
        "srv03-loop", sentinel_ref, evaluation_ref, policy, suite_ref=suite_ref
    )
    assert denied.promoted is False
    assert denied.reason == "sentinel_evaluation_ineligible"
    assert fresh_registry.get("srv03-loop") == champion


@pytest.mark.parametrize("surface", ["initial", "sequence", "wrapped_batch"])
def test_actual_runner_refuses_unissued_control_before_benchmark(
    tmp_path: Path, surface: str
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    registry = ChampionRegistry(root=tmp_path / "registry", store=store)
    suite_ref = persist_benchmark_suite(
        store, BenchmarkSuite(suite_id="srv03-suite", suite_version="1.0")
    )
    ordinary = _RunnerMutation(loop_id="srv03-loop", value=2)
    sentinel_set = SentinelSet(
        set_id="srv03-controls",
        suite_id="srv03-suite",
        injection_rate=1,
        sentinels=[
            SentinelCandidate(
                sentinel_id="srv03-control",
                kind=SentinelKind.REGRESSION,
                candidate=_RunnerMutation(loop_id="srv03-loop", value=99).model_dump(mode="json"),
            )
        ],
    )
    # The exact marker is valid for a different injector. At the batch boundary
    # the active injector will emit its own identical control after this raw row.
    raw_control = SentinelInjector(sentinel_set).inject_batch([ordinary.model_dump(mode="json")])[1]
    generator = SequenceCandidateGenerator([raw_control, ordinary])
    if surface != "sequence":
        generator = SentinelInjector(sentinel_set).wrap_candidate_generator(generator)
    benchmark = _RunnerEvaluator()
    policy = PromotionPolicy(
        loop_id="srv03-loop",
        primary_metric="score",
        unit="dimensionless",
        compare_split=BenchmarkSplit.HOLDOUT,
    )
    spec = SearchLoopSpec(
        loop_id="srv03-loop",
        mutation_codec=PydanticMutationCodec(_RunnerMutation),
        candidate_generator=generator,
        benchmark_evaluator=benchmark,
        promotion_policy=policy,
    )
    initial = {"initial": raw_control, "sequence": None, "wrapped_batch": ordinary}[surface]
    with pytest.raises(ValueError, match="search_sentinel_role_unissued") as raised:
        SearchLoopRunner(store=store, registry=registry).run(
            spec, suite_ref=suite_ref, initial_candidate=initial, max_iterations=2
        )

    expected_calls = [2] if surface == "wrapped_batch" else []
    assert [value for _, value, _ in benchmark.seen] == expected_calls
    assert all(role is None for _, _, role in benchmark.seen)
    assert (registry.get("srv03-loop") is not None) == bool(expected_calls)
    interruption = read_search_interruption(raised.value)
    assert interruption is not None
    assert interruption.result.stage_b_evaluations == len(expected_calls)
    assert interruption.result.telemetry["sentinel_stage_b_evaluations"] == 0
    assert interruption.result.telemetry["sentinel_evaluations"] == 0


def test_actual_runner_keeps_declared_reserved_alias_and_rejects_unknown_subject(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    suite_ref = persist_benchmark_suite(
        store, BenchmarkSuite(suite_id="srv03-suite", suite_version="1.0")
    )
    registry = ChampionRegistry(root=tmp_path / "registry", store=store)
    benchmark = _RunnerEvaluator(_ReservedSubjectMutation)
    subject = {
        "loop_id": "srv03-loop",
        "value": 3,
        "semantic": {"constraint": "expenditure ceiling"},
        "_strategy_metadata": {"district": "north"},
    }
    spec = SearchLoopSpec(
        loop_id="srv03-loop",
        mutation_codec=PydanticMutationCodec(_ReservedSubjectMutation),
        candidate_generator=SequenceCandidateGenerator([subject]),
        benchmark_evaluator=benchmark,
        promotion_policy=PromotionPolicy(
            loop_id="srv03-loop",
            primary_metric="score",
            unit="dimensionless",
            compare_split=BenchmarkSplit.HOLDOUT,
        ),
    )
    runner = SearchLoopRunner(store=store, registry=registry)

    result = runner.run(spec, suite_ref=suite_ref, max_iterations=1)

    selected = _ReservedSubjectMutation.model_validate(result.history[0].candidate)
    fresh = FileSystemCAS(tmp_path / "cas")
    decoded = load_model_artifact(fresh, benchmark.seen[0][0], _ReservedSubjectMutation)
    assert selected == decoded
    assert decoded.semantic == {"constraint": "expenditure ceiling"}
    assert decoded.strategy_metadata == {"district": "north"}
    with pytest.raises(ValidationError, match="unexpected"):
        runner.run(
            spec,
            suite_ref=suite_ref,
            initial_candidate={**subject, "__unexpected": True},
            max_iterations=1,
        )
    assert len(benchmark.seen) == 1

    strict_spec = SearchLoopSpec(
        loop_id="srv03-loop",
        mutation_codec=PydanticMutationCodec(_RunnerMutation),
        candidate_generator=SequenceCandidateGenerator([subject]),
        benchmark_evaluator=benchmark,
        promotion_policy=spec.promotion_policy,
    )
    for name in ("semantic", "_strategy_metadata"):
        with pytest.raises(ValidationError, match=name):
            runner.run(
                strict_spec,
                suite_ref=suite_ref,
                initial_candidate={"loop_id": "srv03-loop", "value": 3, name: subject[name]},
                max_iterations=1,
            )
    with pytest.raises(ValueError, match="search_sentinel_role_invalid"):
        runner.run(
            strict_spec,
            suite_ref=suite_ref,
            initial_candidate={"loop_id": "srv03-loop", "value": 3, "__sentinel__": False},
            max_iterations=1,
        )
    assert len(benchmark.seen) == 1


@pytest.mark.parametrize(
    ("observed_unit", "observed_split", "selected_split", "expected_status"),
    [
        (None, BenchmarkSplit.HOLDOUT, BenchmarkSplit.HOLDOUT, ObjectiveScoreStatus.UNAVAILABLE),
        ("EUR", BenchmarkSplit.HOLDOUT, BenchmarkSplit.HOLDOUT, ObjectiveScoreStatus.INVALID),
        (
            "dimensionless",
            BenchmarkSplit.SELECTION,
            BenchmarkSplit.HOLDOUT,
            ObjectiveScoreStatus.UNAVAILABLE,
        ),
        (
            "dimensionless",
            BenchmarkSplit.SENTINEL,
            BenchmarkSplit.SENTINEL,
            ObjectiveScoreStatus.UNAVAILABLE,
        ),
    ],
)
def test_actual_runner_withholds_incompatible_benchmark_score(
    tmp_path: Path,
    observed_unit: str | None,
    observed_split: BenchmarkSplit,
    selected_split: BenchmarkSplit,
    expected_status: ObjectiveScoreStatus,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    registry = ChampionRegistry(root=tmp_path / "registry", store=store)
    suite_ref = persist_benchmark_suite(
        store, BenchmarkSuite(suite_id="srv03-suite", suite_version="1.0")
    )
    candidate = _RunnerMutation(loop_id="srv03-loop", value=3)
    benchmark = _RunnerEvaluator(metric_unit=observed_unit, runtime_split_type=observed_split)
    spec = SearchLoopSpec(
        loop_id="srv03-loop",
        mutation_codec=PydanticMutationCodec(_RunnerMutation),
        candidate_generator=SequenceCandidateGenerator([candidate]),
        benchmark_evaluator=benchmark,
        promotion_policy=PromotionPolicy(
            loop_id="srv03-loop",
            primary_metric="score",
            unit="dimensionless",
            compare_split=selected_split,
        ),
    )
    result = SearchLoopRunner(store=store, registry=registry).run(
        spec, suite_ref=suite_ref, max_iterations=1
    )
    assert len(benchmark.seen) == 1
    [step] = result.history
    assert step.score_status is expected_status
    assert step.objective_value is None
    assert result.best_candidate is None
    assert result.pareto_front == []
    assert registry.get("srv03-loop") is None
