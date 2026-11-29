"""Exercise AutoTune interruption retention through the live Runner and Core store."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from asyncio import CancelledError
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, ClassVar

import pytest

from polisyos.core.artifacts import ArtifactWriteOptions
from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.canon import CanonSpec
from polisyos.core.registry.builder import build_default_registry_bundle
from polisyos.core.run import RunContext
from polisyos.foundry.methods import (
    ComplexityClass,
    ComputeBackend,
    FidelityLevel,
    MethodMetadata,
    MethodRegistry,
    MethodSignature,
    SlotSpec,
    SlotType,
    Unit,
)
from polisyos.scientist.methods.autotune.bayesian_generator import (
    BayesianCandidateGenerator,
    SearchSpace,
)
from polisyos.scientist.methods.autotune.models import (
    BenchmarkEvaluation,
    BenchmarkSplit,
    BenchmarkSuite,
    MetricDirection,
    MutationArtifact,
    PromotionPolicy,
    SearchLoopSpec,
    load_model_artifact,
    persist_benchmark_suite,
)
from polisyos.scientist.methods.autotune.registry import ChampionRegistry
from polisyos.scientist.methods.autotune.run_checkpoint import (
    SearchRestartInputs,
    _admit_search_run_continuation,
    _record_new_search_session,
    _search_session_scope,
    read_search_run_checkpoint,
    read_search_run_checkpoint_ref,
    retain_search_run_interruption,
)
from polisyos.scientist.methods.autotune.runtime import (
    MethodJobBenchmarkEvaluator,
    PydanticMutationCodec,
    SearchLoopRunner,
    _build_search_method_run_profile,
)
from polisyos.scientist.methods.autotune.warm_start import WarmStartBridge
from polisyos.scientist.methods.search.contracts import (
    GenerationNotice,
    GenerationTransition,
    SearchStatus,
)
from polisyos.scientist.methods.search.objective import (
    ObjectiveScoreAdmission,
    ObjectiveScoreAssessment,
    ObjectiveValue,
    OptimizationDirection,
    _configured_search_metric_rule_spec,
)
from polisyos.scientist.methods.search.sentinels import (
    SentinelCandidate,
    SentinelInjector,
    SentinelKind,
    SentinelSet,
)
from polisyos.scientist.methods.search.strategies.space import SearchSpace as NativeSearchSpace
from polisyos.scientist.methods.search.strategies.transfer import (
    RunFingerprint,
    TransferLearningManager,
)
from polisyos.scientist.methods.search.strategies.types import ParameterBounds
from polisyos.scientist.orchestration.engine.budget import BudgetState
from polisyos.scientist.orchestration.engine.budget_ledger import FileBudgetLedger
from polisyos.scientist.orchestration.engine.budget_middleware import BudgetMiddleware
from tests.unit.scientist.methods.autotune.test_v5_search_pipeline import _V5VectorIndex

_LOOP = "checkpoint-roundtrip"
_RUN = "checkpoint-core-owner"
_SUITE = "checkpoint-methodjob-suite"


class _Mutation(MutationArtifact):
    loop_id: str = _LOOP
    value: float


class _ScalarMethod:
    signature: ClassVar[MethodSignature] = MethodSignature(
        name="checkpoint_scalar",
        namespace="tests.autotune",
        version="1.0.0",
        input_slots=frozenset({SlotSpec("value", SlotType.SCALAR, Unit("dimensionless", "1"))}),
        output_slots=frozenset({SlotSpec("score", SlotType.SCALAR, Unit("dimensionless", "1"))}),
        parameters=(),
        fidelity=FidelityLevel.LOW,
        complexity=ComplexityClass.O_1,
        backend=ComputeBackend.NUMPY,
        supports_jit=False,
        supports_vmap=False,
        supports_grad=False,
    )
    metadata: ClassVar[MethodMetadata] = MethodMetadata(description="Controlled checkpoint score")
    entered_values: ClassVar[list[float]] = []

    @staticmethod
    def pure_step(state: Any, params: dict[str, Any]) -> dict[str, Any]:
        del params
        value = float(state["value"])
        _ScalarMethod.entered_values.append(value)
        return {"score": value, "metric_units": {"score": "dimensionless"}}


class _InterruptedGenerator:
    def __init__(self, error: BaseException) -> None:
        self.error = error

    def generate(
        self, history: list[Any], current_best: dict[str, Any], context: dict[str, Any]
    ) -> dict[str, Any]:
        assert len(history) == 1
        assert current_best["value"] == 7.0
        assert context["run_id"] == _RUN
        raise self.error


def _make_sobol_spec(
    space: SearchSpace | NativeSearchSpace, seed: int, *, method_seed: int = 0
) -> SearchLoopSpec:
    return SearchLoopSpec(
        loop_id=_LOOP,
        mutation_codec=PydanticMutationCodec(_Mutation),
        candidate_generator=BayesianCandidateGenerator(
            space,
            unit="dimensionless",
            compare_split=BenchmarkSplit.SELECTION,
            n_initial=4,
            seed=seed,
        ),
        benchmark_evaluator=MethodJobBenchmarkEvaluator(
            method_fqn=_ScalarMethod.signature.fqn,
            method_version=_ScalarMethod.signature.version,
            candidate_input_bindings={"value": "value"},
            seed=method_seed,
        ),
        promotion_policy=PromotionPolicy(
            loop_id=_LOOP,
            primary_metric="score",
            unit="dimensionless",
            direction=MetricDirection.MAXIMIZE,
            compare_split=BenchmarkSplit.SELECTION,
        ),
    )


@pytest.mark.parametrize(
    ("failure_type", "status", "withhold_checkpoint"),
    [
        (RuntimeError, "failed", False),
        (CancelledError, "cancelled", False),
        (RuntimeError, "failed", True),
    ],
)
def test_interrupted_runner_retains_selected_work_under_reopened_core_owner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_type: type[BaseException],
    status: str,
    withhold_checkpoint: bool,
) -> None:
    store = FileSystemCAS(tmp_path / "cas").with_ambient_ownership_enforcement()
    registry_bundle = build_default_registry_bundle(store, return_selected_profile=True).bundle_ref
    suite_ref = persist_benchmark_suite(
        store,
        BenchmarkSuite(suite_id=_SUITE, kind="method_job"),
        return_selected_profile=True,
    )
    MethodRegistry.get_instance().register(_ScalarMethod, override=True)
    _ScalarMethod.entered_values.clear()
    original = failure_type("interrupted after a completed benchmark")
    spec = SearchLoopSpec(
        loop_id=_LOOP,
        mutation_codec=PydanticMutationCodec(_Mutation),
        candidate_generator=_InterruptedGenerator(original),
        benchmark_evaluator=MethodJobBenchmarkEvaluator(
            method_fqn=_ScalarMethod.signature.fqn,
            method_version=_ScalarMethod.signature.version,
            candidate_input_bindings={"value": "value"},
            split=BenchmarkSplit.SELECTION,
        ),
        promotion_policy=PromotionPolicy(
            loop_id=_LOOP,
            primary_metric="score",
            unit="dimensionless",
            direction=MetricDirection.MAXIMIZE,
            compare_split=BenchmarkSplit.SELECTION,
        ),
    )
    runner = SearchLoopRunner(
        store=store, registry=ChampionRegistry(root=tmp_path / "champions", store=store)
    )
    if withhold_checkpoint:

        def withhold_sources(*args, **kwargs):
            raise OSError("controlled checkpoint source outage")

        monkeypatch.setattr(
            "polisyos.scientist.methods.autotune.run_checkpoint._validate_sources",
            withhold_sources,
        )

    runtime = RunContext.start(store, registry_bundle, run_id=_RUN, run_dir=tmp_path / "runtime")
    try:
        with pytest.raises(failure_type, match="interrupted after a completed benchmark") as raised:
            runner.run(
                spec,
                suite_ref=suite_ref,
                initial_candidate=_Mutation(value=7.0),
                context={"run_id": _RUN},
                max_iterations=2,
                run_context=runtime,
            )
        assert raised.value is original

        checkpoint_ref = read_search_run_checkpoint_ref(original)
        if withhold_checkpoint:
            assert checkpoint_ref is None
            assert runtime.read_runtime_owner_output_refs() == ()
            assert "AutoTune interruption checkpoint unavailable: OSError" in getattr(
                original, "__notes__", ()
            )
        else:
            assert checkpoint_ref is not None, getattr(original, "__notes__", ())
            assert runtime.read_runtime_owner_output_refs() == (checkpoint_ref,)
        assert runtime.run_manifest.inputs == [suite_ref]
    finally:
        runtime.suspend_for_resume()

    reopened_store = FileSystemCAS(tmp_path / "cas").with_ambient_ownership_enforcement()
    resumed_owner = RunContext.resume(
        reopened_store,
        run_id=_RUN,
        run_dir=tmp_path / "runtime",
        registry_bundle=registry_bundle,
        producer=None,
        env=None,
        access_scope=None,
    )
    try:
        if withhold_checkpoint:
            assert resumed_owner.read_runtime_owner_output_refs() == ()
            fresh_runner = SearchLoopRunner(
                store=reopened_store,
                registry=ChampionRegistry(root=tmp_path / "champions", store=reopened_store),
            )
            with pytest.raises(ValueError, match="search_session_already_started"):
                fresh_runner.run(
                    spec,
                    suite_ref=suite_ref,
                    initial_candidate=_Mutation(value=7.0),
                    max_iterations=2,
                    run_context=resumed_owner,
                )
            assert resumed_owner.run_manifest.inputs == [suite_ref]
            assert _ScalarMethod.entered_values == [7.0]
            return
        assert checkpoint_ref is not None
        assert resumed_owner.read_runtime_owner_output_refs() == (checkpoint_ref,)
        checkpoint = read_search_run_checkpoint(reopened_store, checkpoint_ref)
        assert checkpoint.run_id == _RUN
        assert checkpoint.status == status
        assert checkpoint.phase == "generation"
        assert checkpoint.attempts.evaluation.completed == 1
        assert checkpoint.attempts.generation.started == 1
        assert (
            checkpoint.attempts.generation.failed,
            checkpoint.attempts.generation.cancelled,
        ) == ((1, 0) if status == "failed" else (0, 1))
        assert checkpoint.best_iteration == 0
        assert checkpoint.iterations_completed == checkpoint.stage_b_evaluations == 1
        [step] = checkpoint.completed
        assert step.objective_value == -7.0
        evaluation = load_model_artifact(reopened_store, step.evaluation_ref, BenchmarkEvaluation)
        assert evaluation.selection_metrics == {"score": 7.0}
        assert evaluation.method_job_key is not None and evaluation.method_result_ref is not None
        assert _ScalarMethod.entered_values == [7.0]

        method_bytes, _ = reopened_store._paths(evaluation.method_result_ref.artifact_id)
        withdrawn = tmp_path / "withdrawn-method-result"
        method_bytes.replace(withdrawn)
        try:
            with pytest.raises(FileNotFoundError, match="Artifact not found"):
                read_search_run_checkpoint(reopened_store, checkpoint_ref)
        finally:
            withdrawn.replace(method_bytes)
        assert read_search_run_checkpoint(reopened_store, checkpoint_ref) == checkpoint

        manifest = reopened_store.get_manifest(checkpoint_ref)
        corrupt_profile = reopened_store.put_json(
            checkpoint,
            ArtifactWriteOptions(
                kind=manifest.kind,
                media_type=manifest.media_type,
                schema=manifest.artifact_schema,
                producer=manifest.producer,
                inputs=[edge for edge in manifest.inputs if edge.role == "benchmark_suite"],
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
        assert corrupt_profile.artifact_id == checkpoint_ref.artifact_id
        assert corrupt_profile.manifest_profile_sha256 != checkpoint_ref.manifest_profile_sha256
        with pytest.raises(ValueError, match="search_checkpoint_lineage_mismatch"):
            read_search_run_checkpoint(reopened_store, corrupt_profile)
        assert read_search_run_checkpoint(reopened_store, checkpoint_ref) == checkpoint

        foreign_suite = persist_benchmark_suite(
            reopened_store,
            BenchmarkSuite(suite_id="another-response-suite", kind="method_job"),
            return_selected_profile=True,
        )
        assert (
            retain_search_run_interruption(
                reopened_store,
                original,
                run_id=_RUN,
                loop_id=_LOOP,
                suite_ref=foreign_suite,
            )
            is None
        )
        assert read_search_run_checkpoint_ref(original) == checkpoint_ref
        assert _ScalarMethod.entered_values == [7.0]
    finally:
        resumed_owner.suspend_for_resume()


def test_non_search_exception_does_not_produce_a_checkpoint(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    suite = persist_benchmark_suite(store, BenchmarkSuite(suite_id=_SUITE, kind="method_job"))
    original = RuntimeError("no run started")
    assert (
        retain_search_run_interruption(
            store,
            original,
            run_id=_RUN,
            loop_id=_LOOP,
            suite_ref=suite,
        )
        is None
    )
    assert read_search_run_checkpoint_ref(original) is None


@pytest.mark.parametrize("interruption_phase", ["generation", "evaluation"])
def test_native_sobol_restart_basis_binds_and_consumes_the_core_checkpoint_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    interruption_phase: str,
) -> None:
    store = FileSystemCAS(tmp_path / "cas").with_ambient_ownership_enforcement()
    registry = ChampionRegistry(root=tmp_path / "champions", store=store)
    runner = SearchLoopRunner(store=store, registry=registry)
    registry_bundle = build_default_registry_bundle(store, return_selected_profile=True).bundle_ref
    suite_ref = persist_benchmark_suite(
        store, BenchmarkSuite(suite_id=_SUITE, kind="method_job"), return_selected_profile=True
    )
    budget_path = tmp_path / "budget.json"
    budget_owner = BudgetMiddleware(BudgetState(), ledger=FileBudgetLedger(budget_path))
    context = {"run_id": _RUN, "policy_context": {"case": "sobol_resume"}}
    space = SearchSpace(bounds=[{"name": "value", "lower": 0.0, "upper": 1.0}])
    seed = 17
    MethodRegistry.get_instance().register(_ScalarMethod, override=True)
    _ScalarMethod.entered_values.clear()

    original_generate = BayesianCandidateGenerator.generate
    original_evaluate = SearchLoopRunner._evaluate_candidate
    original_error = RuntimeError("controlled native Search interruption")

    def fail_before_next_draw(self, history, current_best, runtime_context):
        if len(history) == 1:
            raise original_error
        return original_generate(self, history, current_best, runtime_context)

    def fail_after_next_measurement(self, *args, **kwargs):
        result = original_evaluate(self, *args, **kwargs)
        if len(_ScalarMethod.entered_values) == 2:
            raise original_error
        return result

    @contextmanager
    def admit_search_run_continuation(
        run_context: RunContext, ref: ArtifactRef, *, inputs: SearchRestartInputs
    ):
        with _search_session_scope(run_context, run_context.store):
            yield _admit_search_run_continuation(run_context, ref, inputs=inputs).result

    spec = _make_sobol_spec(space, seed)
    original_owner = RunContext.start(
        store, registry_bundle, run_id=_RUN, run_dir=tmp_path / "runtime"
    )
    try:
        with (
            _search_session_scope(original_owner, store),
            monkeypatch.context() as failure,
        ):
            _record_new_search_session(original_owner, suite_ref)
            if interruption_phase == "generation":
                failure.setattr(BayesianCandidateGenerator, "generate", fail_before_next_draw)
            else:
                failure.setattr(
                    SearchLoopRunner, "_evaluate_candidate", fail_after_next_measurement
                )
            with pytest.raises(
                RuntimeError, match="controlled native Search interruption"
            ) as caught:
                runner.run(spec, suite_ref=suite_ref, context=context, max_iterations=2)
        assert caught.value is original_error
        expected_calls = 1 if interruption_phase == "generation" else 2
        assert len(_ScalarMethod.entered_values) == expected_calls

        ref = retain_search_run_interruption(
            store,
            original_error,
            run_id=_RUN,
            loop_id=_LOOP,
            suite_ref=suite_ref,
            run_context=original_owner,
            restart_inputs=SearchRestartInputs(
                spec=spec, max_iterations=2, context=context, budget_owner=budget_owner
            ),
        )
        assert ref is not None
        checkpoint = read_search_run_checkpoint(store, ref)
        assert checkpoint.phase == interruption_phase
        if interruption_phase == "generation":
            assert checkpoint.schema_version == "1.1", getattr(original_error, "__notes__", ())
            assert checkpoint.restart_basis is not None
            assert checkpoint.restart_basis.configuration.budget is not None
        else:
            assert checkpoint.schema_version == "1.0"
            assert checkpoint.restart_basis is None
            assert checkpoint.attempts.evaluation.started == 2
            assert checkpoint.attempts.evaluation.failed == 1
            assert len(checkpoint.completed) == 1
    finally:
        original_owner.suspend_for_resume()

    reopened = FileSystemCAS(tmp_path / "cas")
    resumed_owner = RunContext.resume(
        reopened,
        run_id=_RUN,
        run_dir=tmp_path / "runtime",
        registry_bundle=registry_bundle,
        producer=None,
        env=None,
        access_scope=None,
    )
    try:
        new_spec = _make_sobol_spec(space, seed)
        generator = new_spec.candidate_generator
        assert type(generator) is BayesianCandidateGenerator
        generator.set_search_run_context(context)
        generator._configure_source_store(reopened)
        profile = _build_search_method_run_profile(
            store=reopened, generator=generator, spec=new_spec, suite_ref=suite_ref, context=context
        )
        assert profile is not None
        generator.set_search_method_run_profile(profile)
        reopened_budget = BudgetMiddleware(BudgetState(), ledger=FileBudgetLedger(budget_path))
        inputs = SearchRestartInputs(
            spec=new_spec, max_iterations=2, context=context, budget_owner=reopened_budget
        )
        if interruption_phase == "evaluation":
            with pytest.raises(ValueError, match="search_restart_basis_not_established"):
                with admit_search_run_continuation(resumed_owner, ref, inputs=inputs):
                    pytest.fail("an ambiguous entered physical job cannot be replayed")
            assert resumed_owner.run_manifest.inputs == [suite_ref]
            assert len(_ScalarMethod.entered_values) == 2
            return

        with pytest.raises(ValueError, match="search_restart_configuration_mismatch"):
            with admit_search_run_continuation(
                resumed_owner,
                ref,
                inputs=SearchRestartInputs(
                    spec=new_spec, max_iterations=3, context=context, budget_owner=reopened_budget
                ),
            ):
                pytest.fail("a changed work cap cannot consume an interrupted run")
        with pytest.raises(ValueError, match="search_restart_configuration_mismatch"):
            with admit_search_run_continuation(
                resumed_owner,
                ref,
                inputs=SearchRestartInputs(spec=new_spec, max_iterations=2, context=context),
            ):
                pytest.fail("an omitted saved budget owner cannot consume an interrupted run")
        assert resumed_owner.run_manifest.inputs == [suite_ref]

        with admit_search_run_continuation(resumed_owner, ref, inputs=inputs) as retained:
            assert retained.search_id == checkpoint.search_id
            [first] = retained.history
            assert type(first.score_assessment) is ObjectiveScoreAssessment
            assert type(first.score_admission) is ObjectiveScoreAdmission
            assert all(type(detail) is ObjectiveValue for detail in first.objective_details)
            assert first.candidate["value"] == _ScalarMethod.entered_values[0]
            proposal = generator.generate(retained.history, retained.best_candidate, context)
            expected_next = space.denormalize(space.sample_sobol(2, seed=seed)[1])
            assert proposal["value"] == expected_next["value"]
            assert proposal["value"] != first.candidate["value"]
        assert resumed_owner.run_manifest.inputs == [suite_ref, ref]
        assert _ScalarMethod.entered_values == [first.candidate["value"]]

        with pytest.raises(ValueError, match="search_restart_checkpoint_already_consumed"):
            with admit_search_run_continuation(resumed_owner, ref, inputs=inputs):
                pytest.fail("an accepted checkpoint cannot be consumed again")
    finally:
        resumed_owner.suspend_for_resume()

    replayed_owner = RunContext.resume(
        reopened,
        run_id=_RUN,
        run_dir=tmp_path / "runtime",
        registry_bundle=registry_bundle,
        producer=None,
        env=None,
        access_scope=None,
    )
    try:
        assert replayed_owner.run_manifest.inputs == [suite_ref, ref]
        with pytest.raises(ValueError, match="search_restart_checkpoint_already_consumed"):
            with admit_search_run_continuation(replayed_owner, ref, inputs=inputs):
                pytest.fail("the durable Core input must also refuse a cold owner")
    finally:
        replayed_owner.suspend_for_resume()


def test_runner_resumes_the_exact_completed_sobol_prefix_and_stops_at_the_original_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FileSystemCAS(tmp_path / "cas").with_ambient_ownership_enforcement()
    registry_bundle = build_default_registry_bundle(store, return_selected_profile=True).bundle_ref
    suite_ref = persist_benchmark_suite(
        store, BenchmarkSuite(suite_id=_SUITE, kind="method_job"), return_selected_profile=True
    )
    champion_root = tmp_path / "champions"
    runner = SearchLoopRunner(
        store=store, registry=ChampionRegistry(root=champion_root, store=store)
    )
    run_dir = tmp_path / "runtime"
    context = {"policy_context": {"case": "live_sobol_resume"}}
    space = NativeSearchSpace(bounds=[ParameterBounds(name="value", lower=0.0, upper=1.0)])
    seed = 17
    spec = _make_sobol_spec(space, seed)
    expected = [space.denormalize(vector)["value"] for vector in space.sample_sobol(2, seed=seed)]
    assert expected[0] != expected[1]
    MethodRegistry.get_instance().register(_ScalarMethod, override=True)
    _ScalarMethod.entered_values.clear()
    original_generate = BayesianCandidateGenerator.generate
    original_evaluate = SearchLoopRunner._evaluate_candidate
    evaluated_values = []
    original_error = RuntimeError("generation interrupted before the next draw")

    def interrupt_after_one(self, history, current_best, runtime_context):
        if len(history) == 1:
            raise original_error
        return original_generate(self, history, current_best, runtime_context)

    def observe_evaluation(self, *args, **kwargs):
        evaluated_values.append(kwargs["candidate_payload"]["value"])
        return original_evaluate(self, *args, **kwargs)

    monkeypatch.setattr(SearchLoopRunner, "_evaluate_candidate", observe_evaluation)
    owner = RunContext.start(store, registry_bundle, run_id=_RUN, run_dir=run_dir)
    try:
        with _search_session_scope(owner, store), monkeypatch.context() as overlap:

            def unexpected_prepare(*args, **kwargs):
                pytest.fail("overlapping Core callers must fail before mutable generator setup")

            overlap.setattr(
                BayesianCandidateGenerator, "set_search_run_context", unexpected_prepare
            )
            with pytest.raises(ValueError, match="run_workflow_execution_busy"):
                runner.run(spec, suite_ref=suite_ref, run_context=owner)
            with pytest.raises(ValueError, match="run_workflow_execution_busy"):
                runner.resume(
                    spec, suite_ref=suite_ref, checkpoint_ref=suite_ref, run_context=owner
                )
        assert owner.run_manifest.inputs == []
        assert owner.run_manifest.outputs == []
        assert evaluated_values == []
        assert _ScalarMethod.entered_values == []

        with pytest.raises(ValueError, match="search_checkpoint_core_run_id_conflict"):
            runner.run(
                spec, suite_ref=suite_ref, context={"run_id": "different"}, run_context=owner
            )
        assert owner.run_manifest.inputs == []

        with monkeypatch.context() as failure:
            failure.setattr(BayesianCandidateGenerator, "generate", interrupt_after_one)
            with pytest.raises(RuntimeError, match="interrupted before the next draw") as caught:
                runner.run(
                    spec, suite_ref=suite_ref, context=context, max_iterations=2, run_context=owner
                )
        assert caught.value is original_error
        checkpoint_ref = read_search_run_checkpoint_ref(original_error)
        assert checkpoint_ref is not None, getattr(original_error, "__notes__", ())
        assert owner.read_runtime_owner_output_refs() == (checkpoint_ref,)
        assert owner.run_manifest.inputs == [suite_ref]
        assert evaluated_values == [expected[0]]
        assert _ScalarMethod.entered_values == [expected[0]]
    finally:
        owner.suspend_for_resume()

    fresh_store = FileSystemCAS(tmp_path / "cas").with_ambient_ownership_enforcement()
    fresh_runner = SearchLoopRunner(
        store=fresh_store, registry=ChampionRegistry(root=champion_root, store=fresh_store)
    )
    checkpoint = read_search_run_checkpoint(fresh_store, checkpoint_ref)
    assert checkpoint.restart_basis is not None, getattr(original_error, "__notes__", ())
    [original_step] = checkpoint.completed
    assert original_step.objective_value == -expected[0]
    manifest = fresh_store.get_manifest(checkpoint_ref)
    alternate_ref = fresh_store.put_json(
        checkpoint,
        ArtifactWriteOptions(
            kind=manifest.kind,
            media_type=manifest.media_type,
            schema=manifest.artifact_schema,
            producer=manifest.producer,
            inputs=[edge for edge in manifest.inputs if edge.role == "benchmark_suite"],
        ),
        canon_spec=CanonSpec(forbid_floats=False, exclude_none=False),
        return_selected_profile=True,
    )
    assert alternate_ref.artifact_id == checkpoint_ref.artifact_id
    assert alternate_ref.manifest_profile_sha256 != checkpoint_ref.manifest_profile_sha256

    foreign_owner = RunContext.start(
        fresh_store, registry_bundle, run_id="different-active-search", run_dir=tmp_path / "foreign"
    )
    try:
        with pytest.raises(ValueError, match="search_restart_checkpoint_not_current"):
            fresh_runner.resume(
                _make_sobol_spec(space, seed),
                suite_ref=suite_ref,
                checkpoint_ref=checkpoint_ref,
                run_context=foreign_owner,
                context=context,
                max_iterations=2,
            )
        assert foreign_owner.run_manifest.inputs == []
    finally:
        foreign_owner.suspend_for_resume()

    fresh_owner = RunContext.resume(
        fresh_store,
        run_id=_RUN,
        run_dir=run_dir,
        registry_bundle=registry_bundle,
        producer=None,
        env=None,
        access_scope=None,
    )
    try:

        def resume(spec: SearchLoopSpec, *, ref: ArtifactRef = checkpoint_ref, iterations: int = 2):
            return fresh_runner.resume(
                spec,
                suite_ref=suite_ref,
                checkpoint_ref=ref,
                run_context=fresh_owner,
                context=context,
                max_iterations=iterations,
            )

        with pytest.raises(ValueError, match="search_restart_checkpoint_not_current"):
            resume(_make_sobol_spec(space, seed), ref=alternate_ref)
        with pytest.raises(ValueError, match="search_restart_configuration_mismatch"):
            resume(_make_sobol_spec(space, seed, method_seed=3))
        with pytest.raises(ValueError, match="search_restart_strategy_prefix_unresolved"):
            resume(_make_sobol_spec(space, seed + 1))
        with pytest.raises(ValueError, match="search_restart_configuration_mismatch"):
            resume(_make_sobol_spec(space, seed), iterations=3)
        assert fresh_owner.run_manifest.inputs == [suite_ref]
        assert evaluated_values == [expected[0]]
        assert _ScalarMethod.entered_values == [expected[0]]

        result = resume(_make_sobol_spec(space, seed))
        assert result.search_id == checkpoint.search_id
        assert result.status is SearchStatus.STOPPED
        assert result.stopping_reason == "Maximum iterations (2) reached"
        assert result.iterations_completed == result.stage_b_evaluations == 2
        assert evaluated_values == expected
        assert _ScalarMethod.entered_values == expected
        assert result.telemetry["work_attempts"] == {
            "generation": {"started": 3, "completed": 2, "failed": 1, "cancelled": 0},
            "evaluation": {"started": 2, "completed": 2, "failed": 0, "cancelled": 0},
        }
        assert result.best_candidate is not None
        assert result.best_candidate["value"] == max(expected)
        assert result.best_objective == -max(expected)
        assert result.pareto_front
        assert [row.candidate["value"] for row in result.history] == expected
        evaluation_refs = []
        for row in result.history:
            assert row.stage_b_result is not None
            evaluation_refs.append(
                ArtifactRef.model_validate(
                    row.stage_b_result["metadata"]["evaluation_artifact_ref"]
                )
            )
        assert evaluation_refs[0] == original_step.evaluation_ref
        assert evaluation_refs[1] != evaluation_refs[0]
        assert fresh_owner.run_manifest.inputs == [suite_ref, checkpoint_ref]

        with pytest.raises(ValueError, match="search_restart_checkpoint_already_consumed"):
            resume(_make_sobol_spec(space, seed), ref=alternate_ref)
        with pytest.raises(ValueError, match="search_restart_checkpoint_already_consumed"):
            resume(_make_sobol_spec(space, seed))
        with pytest.raises(ValueError, match="search_session_already_started"):
            fresh_runner.run(
                _make_sobol_spec(space, seed), suite_ref=suite_ref, run_context=fresh_owner
            )
        assert evaluated_values == expected
        assert _ScalarMethod.entered_values == expected
    finally:
        fresh_owner.suspend_for_resume()

    _assert_fresh_resume_evidence(
        tmp_path, registry_bundle, checkpoint_ref, evaluation_refs[1], expected
    )


def _assert_fresh_resume_evidence(
    tmp_path: Path,
    registry_bundle: ArtifactRef,
    checkpoint_ref: ArtifactRef,
    next_evaluation_ref: ArtifactRef,
    expected: list[float],
    *,
    control_scores: tuple[float, ...] = (),
) -> None:
    script = """
import json
import os
import sys
from pathlib import Path
from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.run import RunContext
from polisyos.scientist.methods.autotune.models import BenchmarkEvaluation, load_model_artifact
from polisyos.scientist.methods.autotune.run_checkpoint import read_search_run_checkpoint

root, run_id, registry_json, checkpoint_json, next_evaluation_json = sys.argv[1:]
root = Path(root)
store = FileSystemCAS(root / 'cas').with_ambient_ownership_enforcement()
ref = ArtifactRef.model_validate_json(checkpoint_json)
checkpoint = read_search_run_checkpoint(store, ref)
[old] = checkpoint.completed
new_ref = ArtifactRef.model_validate_json(next_evaluation_json)
owned = RunContext.resume(
    store, run_id=run_id, run_dir=root / 'runtime',
    registry_bundle=ArtifactRef.model_validate_json(registry_json),
    producer=None, env=None, access_scope=None,
)
try:
    assert owned.run_manifest.inputs == [checkpoint.suite_ref, ref]
    assert owned.read_runtime_owner_output_refs() == (ref,)
    selected = [load_model_artifact(store, item, BenchmarkEvaluation)
                for item in (old.evaluation_ref, new_ref)]
    controls = [load_model_artifact(store, item, BenchmarkEvaluation)
                for item in checkpoint.sentinel_evaluation_refs]
    for evaluation in selected + controls:
        assert evaluation.method_result_ref is not None
        assert evaluation.method_job_key is not None
        store.get_manifest(evaluation.method_result_ref)
    assert selected[0].method_job_key != selected[1].method_job_key
    assert all(e.sentinel_role is None for e in selected)
    assert all(e.sentinel_role is not None for e in controls)
    warm_ref = checkpoint.restart_basis.configuration.warm_source
    if warm_ref is not None:
        store.get_manifest(warm_ref.source.history_ref)
    print(json.dumps({'pid': os.getpid(),
                      'scores': [e.selection_metrics['score'] for e in selected],
                      'controls': [e.selection_metrics['score'] for e in controls]}))
finally:
    owned.suspend_for_resume()
"""
    reader = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            script,
            str(tmp_path),
            _RUN,
            registry_bundle.model_dump_json(),
            checkpoint_ref.model_dump_json(),
            next_evaluation_ref.model_dump_json(),
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert reader.returncode == 0, reader.stdout + reader.stderr
    payload = json.loads(reader.stdout)
    assert payload["pid"] != os.getpid()
    assert payload["scores"] == expected
    assert payload["controls"] == list(control_scores)


@pytest.mark.parametrize("another_empty", [False, True])
def test_runner_reopens_warm_control_and_empty_prefix_without_repeating_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, another_empty: bool
) -> None:
    store = FileSystemCAS(tmp_path / "cas").with_ambient_ownership_enforcement()
    bundle = build_default_registry_bundle(store, return_selected_profile=True).bundle_ref
    suite = persist_benchmark_suite(
        store, BenchmarkSuite(suite_id=_SUITE, kind="method_job"), return_selected_profile=True
    )
    space = SearchSpace(bounds=[{"name": "value", "lower": 0.0, "upper": 1.0}])
    MethodRegistry.get_instance().register(_ScalarMethod, override=True)
    _ScalarMethod.entered_values.clear()
    warm_runner = SearchLoopRunner(
        store=store, registry=ChampionRegistry(root=tmp_path / "warm-champion", store=store)
    )
    warm_spec = _make_sobol_spec(space, 31)
    warm_result = warm_runner.run(warm_spec, suite_ref=suite, max_iterations=1)
    historical = warm_spec.candidate_generator._history_to_evaluations(warm_result.history)
    [warm_value] = _ScalarMethod.entered_values
    rule = _configured_search_metric_rule_spec("score", "maximize", "dimensionless")
    assert rule is not None
    source = RunFingerprint(
        run_id="historical",
        space_hash=space._native.sobol_space_fingerprint(),
        objective_names=["score"],
        bounds={"value": {"lower": 0.0, "upper": 1.0}},
        split="selection",
        units={"score": "dimensionless"},
        origin="native-control-proof",
        tenant_id=None,
        objective_directions={"score": OptimizationDirection.MINIMIZE.value},
        objective_rule_specs={"score": rule},
        embedding=[1.0],
        num_evaluations=1,
    )
    transfer = TransferLearningManager(store, _V5VectorIndex())
    warm_ref = transfer.register_run(source, historical)
    assert warm_ref is not None
    target = source.model_copy(update={"run_id": _RUN})
    controls = SentinelSet(
        set_id="checkpoint-controls",
        suite_id=_SUITE,
        injection_rate=1,
        sentinels=[
            SentinelCandidate(
                sentinel_id="checkpoint-control",
                kind=SentinelKind.REGRESSION,
                candidate=_Mutation(value=0.625).model_dump(mode="json"),
            )
        ],
    )

    def wrapped_spec(control_set: SentinelSet = controls) -> SearchLoopSpec:
        spec = _make_sobol_spec(space, 17)
        return replace(
            spec,
            candidate_generator=SentinelInjector(control_set).wrap_candidate_generator(
                spec.candidate_generator
            ),
        )

    expected = [space.denormalize(point)["value"] for point in space.sample_sobol(2, seed=17)]
    champion_root = tmp_path / "champions"
    runner = SearchLoopRunner(
        store=store, registry=ChampionRegistry(root=champion_root, store=store)
    )
    run_dir = tmp_path / "runtime"
    error = RuntimeError("interrupted after the real transient")
    original_generate = BayesianCandidateGenerator.generate
    transients = []

    def deliver_then_interrupt(self, history, current, context):
        if len(history) == 1:
            if not transients:
                transients.append("ordinary source temporarily empty")
                raise GenerationNotice(
                    GenerationTransition.TRANSIENT_EMPTY, transients[0], retry_after_seconds=0.01
                )
            raise error
        return original_generate(self, history, current, context)

    owner = RunContext.start(store, bundle, run_id=_RUN, run_dir=run_dir)
    try:
        with monkeypatch.context() as fault:
            fault.setattr(BayesianCandidateGenerator, "generate", deliver_then_interrupt)
            with pytest.raises(
                RuntimeError, match="interrupted after the real transient"
            ) as raised:
                runner.run(
                    wrapped_spec(),
                    suite_ref=suite,
                    max_iterations=2,
                    run_context=owner,
                    warm_start_bridge=WarmStartBridge(transfer),
                    warm_start_fingerprint=target,
                )
        assert raised.value is error
        ref = read_search_run_checkpoint_ref(error)
        assert ref is not None, getattr(error, "__notes__", ())
        assert owner.run_manifest.inputs == [suite]
    finally:
        owner.suspend_for_resume()
    assert _ScalarMethod.entered_values == [warm_value, expected[0], 0.625]

    reopened = FileSystemCAS(tmp_path / "cas").with_ambient_ownership_enforcement()
    checkpoint = read_search_run_checkpoint(reopened, ref)
    assert checkpoint.schema_version == "1.2", getattr(error, "__notes__", ())
    basis = checkpoint.restart_basis
    assert basis is not None
    assert basis.configuration.warm_source is not None
    assert basis.configuration.warm_source.source.history_ref == warm_ref
    [control_ref] = checkpoint.sentinel_evaluation_refs
    [old] = checkpoint.completed
    assert checkpoint.attempts.generation.started == 4
    assert checkpoint.attempts.evaluation.completed == 2

    fresh_runner = SearchLoopRunner(
        store=reopened, registry=ChampionRegistry(root=champion_root, store=reopened)
    )
    # The reopened bridge uses the selected source directly with an empty index.
    fresh_bridge = WarmStartBridge(TransferLearningManager(reopened, _V5VectorIndex()))
    owner = RunContext.resume(
        reopened,
        run_id=_RUN,
        run_dir=run_dir,
        registry_bundle=bundle,
        producer=None,
        env=None,
        access_scope=None,
    )
    try:

        def continue_with(spec, warm_target=target):
            return fresh_runner.resume(
                spec,
                suite_ref=suite,
                checkpoint_ref=ref,
                run_context=owner,
                max_iterations=2,
                warm_start_bridge=fresh_bridge,
                warm_start_fingerprint=warm_target,
            )

        with pytest.raises(ValueError, match="search_restart_warm_target_mismatch"):
            continue_with(wrapped_spec(), target.model_copy(update={"origin": "another"}))
        with pytest.raises(ValueError, match="search_restart_sentinel_set_mismatch"):
            continue_with(wrapped_spec(controls.model_copy(update={"injection_rate": 2})))
        warm_bytes, _ = reopened._paths(warm_ref.artifact_id)
        withdrawn = tmp_path / "warm-source-withdrawn"
        warm_bytes.replace(withdrawn)
        try:
            with pytest.raises(FileNotFoundError, match="Artifact not found"):
                continue_with(wrapped_spec())
        finally:
            withdrawn.replace(warm_bytes)
        assert owner.run_manifest.inputs == [suite]
        assert _ScalarMethod.entered_values == [warm_value, expected[0], 0.625]

        def still_empty(*args):
            raise GenerationNotice(
                GenerationTransition.TRANSIENT_EMPTY, "source still empty", retry_after_seconds=0.01
            )

        with monkeypatch.context() as resumed:
            if another_empty:
                resumed.setattr(BayesianCandidateGenerator, "generate", still_empty)
            result = continue_with(wrapped_spec())
        assert result.search_id == checkpoint.search_id
        assert result.status is SearchStatus.STOPPED
        assert owner.run_manifest.inputs == [suite, ref]
        assert result.telemetry["training_evaluations"] == 0
        assert result.telemetry["sentinel_stage_b_evaluations"] == 1
        assert result.telemetry["sentinel_benchmark_evaluation_refs"] == [
            control_ref.model_dump(mode="json")
        ]
        assert result.telemetry["work_attempts"]["generation"] == {
            "started": 5,
            "completed": 4,
            "failed": 1,
            "cancelled": 0,
        }
        evaluation_count = 2 if another_empty else 3
        assert result.stage_b_evaluations == evaluation_count
        assert result.telemetry["work_attempts"]["evaluation"] == {
            "started": evaluation_count,
            "completed": evaluation_count,
            "failed": 0,
            "cancelled": 0,
        }
        assert result.best_candidate is not None
        assert result.best_candidate["value"] == expected[0]
        assert result.pareto_front
        first_result = result.history[0].stage_b_result
        assert first_result is not None
        assert ArtifactRef.model_validate(first_result["metadata"]["evaluation_artifact_ref"]) == (
            old.evaluation_ref
        )
        if another_empty:
            assert result.stopping_reason == "generation_retry_deadline"
            assert result.iterations_completed == 1
            assert _ScalarMethod.entered_values == [warm_value, expected[0], 0.625]
        else:
            assert result.stopping_reason == "Maximum iterations (2) reached"
            assert [row.candidate["value"] for row in result.history] == expected
            assert _ScalarMethod.entered_values == [warm_value, expected[0], 0.625, expected[1]]
            next_stage = result.history[1].stage_b_result
            assert next_stage is not None
            next_evaluation_ref = ArtifactRef.model_validate(
                next_stage["metadata"]["evaluation_artifact_ref"]
            )
    finally:
        owner.suspend_for_resume()
    if not another_empty:
        _assert_fresh_resume_evidence(
            tmp_path, bundle, ref, next_evaluation_ref, expected, control_scores=(0.625,)
        )
