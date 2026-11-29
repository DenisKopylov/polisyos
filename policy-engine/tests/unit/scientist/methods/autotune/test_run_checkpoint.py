"""Exercise AutoTune interruption retention through the live Runner and Core store."""

from __future__ import annotations

from asyncio import CancelledError
from pathlib import Path
from typing import Any, ClassVar

import pytest

from polisyos.core.artifacts import ArtifactWriteOptions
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
    read_search_run_checkpoint,
    read_search_run_checkpoint_ref,
    retain_search_run_interruption,
)
from polisyos.scientist.methods.autotune.runtime import (
    MethodJobBenchmarkEvaluator,
    PydanticMutationCodec,
    SearchLoopRunner,
)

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


@pytest.mark.parametrize(
    ("failure_type", "status"),
    [(RuntimeError, "failed"), (CancelledError, "cancelled")],
)
def test_interrupted_runner_retains_selected_work_under_reopened_core_owner(
    tmp_path: Path, failure_type: type[BaseException], status: str
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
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
    runtime = RunContext.start(store, registry_bundle, run_id=_RUN, run_dir=tmp_path / "runtime")
    try:
        with pytest.raises(failure_type, match="interrupted after a completed benchmark") as raised:
            runner.run(
                spec,
                suite_ref=suite_ref,
                initial_candidate=_Mutation(value=7.0),
                context={"run_id": _RUN},
                max_iterations=2,
            )
        assert raised.value is original

        checkpoint_ref = retain_search_run_interruption(
            store,
            original,
            run_id=_RUN,
            loop_id=_LOOP,
            suite_ref=suite_ref,
            run_context=runtime,
        )
        assert checkpoint_ref is not None, (
            original.__notes__ if hasattr(original, "__notes__") else ()
        )
        assert read_search_run_checkpoint_ref(original) == checkpoint_ref
        assert runtime.read_runtime_owner_output_refs() == (checkpoint_ref,)
    finally:
        runtime.suspend_for_resume()

    reopened_store = FileSystemCAS(tmp_path / "cas")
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
