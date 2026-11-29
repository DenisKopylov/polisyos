"""Retain interrupted AutoTune search observations and their selected sources."""

from __future__ import annotations

from json import dumps, loads
from typing import TYPE_CHECKING, Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from polisyos.core.artifacts import (
    ArtifactWriteOptions,
    CoreArtifactOwnerProfile,
    validate_core_model_json_artifact,
    validate_owned_core_model_json_artifact,
)
from polisyos.core.artifacts.manifest import (
    ArtifactRef,
    InputRef,
    ProducerInfo,
    SchemaInfo,
    input_ref_from_artifact_ref,
)
from polisyos.core.artifacts.protocol import resolve_manifest_by_profile
from polisyos.core.canon import CanonSpec
from polisyos.scientist.methods.autotune.models import (
    _BENCHMARK_EVALUATION_SCHEMA_NAME,
    BenchmarkEvaluation,
    BenchmarkSuite,
    _benchmark_evaluation_artifact_kind,
    _benchmark_evaluation_input_refs,
)
from polisyos.scientist.methods.search.contracts import read_search_interruption
from polisyos.scientist.methods.search.objective import (
    ObjectiveScoreStatus,
    _validate_objective_score_state,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from polisyos.core.artifacts import CoreJSONArtifactStore
    from polisyos.core.run import RunContext
    from polisyos.scientist.methods.search.contracts import SearchInterruption, SearchIteration

_KIND = "scientist.autotune.search_run_checkpoint"
_SCHEMA = SchemaInfo(name="polisyos.scientist.autotune.SearchRunCheckpoint", version="1.0")
_PRODUCER = ProducerInfo(
    component="polisyos.scientist.methods.autotune.run_checkpoint", version="1.0"
)
_OWNER = CoreArtifactOwnerProfile(
    kind=_KIND,
    media_type="application/json",
    schema_variants=(_SCHEMA,),
    payload_schema_version_by_manifest=(((_SCHEMA.name, _SCHEMA.version), "1.0"),),
)
_EVALUATION_WRITER = ProducerInfo(
    component="polisyos.scientist.methods.autotune.benchmark_evaluator", version="2.0"
)
_CHECKPOINT_REF_ATTR = "_polisyos_autotune_search_checkpoint_ref"


class SearchAttemptCounts(BaseModel):
    """Record the terminal disposition of each entered logical search operation."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    started: int = Field(ge=0)
    completed: int = Field(ge=0)
    failed: int = Field(ge=0)
    cancelled: int = Field(ge=0)

    @model_validator(mode="after")
    def _validate_terminal_counts(self) -> Self:
        if self.started != self.completed + self.failed + self.cancelled:
            raise ValueError("search_checkpoint_attempt_counts_incomplete")
        return self


class SearchCheckpointAttempts(BaseModel):
    """Keep generation and evaluation attempt units separate."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    generation: SearchAttemptCounts
    evaluation: SearchAttemptCounts


class SearchCheckpointStep(BaseModel):
    """Describe one completed ordinary occurrence and its selected evaluation."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)

    iteration: int = Field(ge=0)
    evaluation_ref: ArtifactRef
    score_status: ObjectiveScoreStatus
    objective_value: float | None

    @model_validator(mode="after")
    def _validate_score(self) -> Self:
        _validate_objective_score_state(self.objective_value, self.score_status)
        return self


class SearchRunCheckpoint(BaseModel):
    """Read candidate-grade interrupted search history from canonical evaluation bytes.

    A current run owner separately admits any next execution after reading the
    checkpoint and reconciling its live state.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)

    schema_version: Literal["1.0"] = "1.0"
    grade: Literal["candidate_only"] = "candidate_only"
    run_id: Annotated[str, Field(min_length=1)]
    search_id: Annotated[str, Field(min_length=1)]
    loop_id: Annotated[str, Field(min_length=1)]
    phase: Literal["run", "generation", "evaluation"]
    status: Literal["failed", "cancelled"]
    stopping_reason: Annotated[str, Field(min_length=1)]
    suite_ref: ArtifactRef
    completed: tuple[SearchCheckpointStep, ...]
    sentinel_evaluation_refs: tuple[ArtifactRef, ...] = ()
    best_iteration: int | None = Field(default=None, ge=0)
    iterations_completed: int = Field(ge=0)
    stage_a_evaluations: int = Field(ge=0)
    stage_b_evaluations: int = Field(ge=0)
    attempts: SearchCheckpointAttempts
    producer_budget_observation: dict[str, JsonValue] | None = None

    @model_validator(mode="after")
    def _validate_history(self) -> Self:
        if self.iterations_completed != len(self.completed) or any(
            row.iteration != index for index, row in enumerate(self.completed)
        ):
            raise ValueError("search_checkpoint_history_not_contiguous")
        if len(self.completed) + len(self.sentinel_evaluation_refs) > self.stage_b_evaluations:
            raise ValueError("search_checkpoint_evaluation_counts_inconsistent")
        if self.best_iteration is not None and (
            self.best_iteration >= len(self.completed)
            or self.completed[self.best_iteration].score_status
            is not ObjectiveScoreStatus.AVAILABLE
        ):
            raise ValueError("search_checkpoint_best_row_not_available")
        return self


def _step_from_iteration(row: SearchIteration) -> SearchCheckpointStep:
    stage_result = row.stage_b_result
    metadata = stage_result.get("metadata") if isinstance(stage_result, dict) else None
    evaluation_ref = metadata.get("evaluation_artifact_ref") if isinstance(metadata, dict) else None
    if evaluation_ref is None:
        raise ValueError("search_checkpoint_completed_evaluation_ref_required")
    return SearchCheckpointStep(
        iteration=row.iteration,
        evaluation_ref=ArtifactRef.model_validate(evaluation_ref),
        score_status=row.score_status,
        objective_value=row.objective_value,
    )


def _checkpoint_from_interruption(
    interruption: SearchInterruption,
    *,
    run_id: str,
    loop_id: str,
    suite_ref: ArtifactRef,
    sentinel_evaluation_refs: Sequence[ArtifactRef],
) -> SearchRunCheckpoint:
    result = interruption.result
    if result.status.value not in ("failed", "cancelled") or result.stopping_reason is None:
        raise ValueError("search_checkpoint_terminal_interruption_required")
    best_iteration = None
    if result.best_candidate is not None:
        best_iteration = next(
            (
                row.iteration
                for row in result.history
                if row.candidate == result.best_candidate
                and row.objective_value == result.best_objective
                and row.score_status is ObjectiveScoreStatus.AVAILABLE
            ),
            None,
        )
        if best_iteration is None:
            raise ValueError("search_checkpoint_best_source_missing")
    budget_observation = result.telemetry.get("producer_budget_owner")
    return SearchRunCheckpoint(
        run_id=run_id,
        loop_id=loop_id,
        search_id=result.search_id,
        phase=interruption.phase,
        status=result.status.value,
        stopping_reason=result.stopping_reason,
        suite_ref=suite_ref,
        completed=tuple(_step_from_iteration(row) for row in result.history),
        sentinel_evaluation_refs=tuple(sentinel_evaluation_refs),
        best_iteration=best_iteration,
        iterations_completed=result.iterations_completed,
        stage_a_evaluations=result.stage_a_evaluations,
        stage_b_evaluations=result.stage_b_evaluations,
        attempts=SearchCheckpointAttempts.model_validate(result.telemetry["work_attempts"]),
        producer_budget_observation=(
            loads(dumps(budget_observation, allow_nan=False))
            if budget_observation is not None
            else None
        ),
    )


def _inputs(checkpoint: SearchRunCheckpoint) -> list[InputRef]:
    return [
        input_ref_from_artifact_ref(checkpoint.suite_ref, role="benchmark_suite"),
        *(
            input_ref_from_artifact_ref(
                row.evaluation_ref, role=f"ordinary_evaluation:{row.iteration}"
            )
            for row in checkpoint.completed
        ),
        *(
            input_ref_from_artifact_ref(ref, role=f"sentinel_evaluation:{index}")
            for index, ref in enumerate(checkpoint.sentinel_evaluation_refs)
        ),
    ]


def _same_inputs(actual: Sequence[InputRef], expected: Sequence[InputRef]) -> bool:
    return len(actual) == len(expected) and all(edge in actual for edge in expected)


def _validate_sources(store: CoreJSONArtifactStore, checkpoint: SearchRunCheckpoint) -> None:
    suite = validate_core_model_json_artifact(BenchmarkSuite, store, checkpoint.suite_ref)
    evaluations = [
        *((row.evaluation_ref, False) for row in checkpoint.completed),
        *((ref, True) for ref in checkpoint.sentinel_evaluation_refs),
    ]
    for ref, sentinel in evaluations:
        if ref.manifest_profile_sha256 is None:
            raise ValueError("search_checkpoint_selected_evaluation_required")
        evaluation = validate_core_model_json_artifact(BenchmarkEvaluation, store, ref)
        manifest = store.get_manifest(ref)
        expected_inputs = _benchmark_evaluation_input_refs(
            evaluation, suite_ref=checkpoint.suite_ref
        )
        if (
            ref.kind != _benchmark_evaluation_artifact_kind(checkpoint.loop_id)
            or manifest.producer != _EVALUATION_WRITER
            or manifest.artifact_schema
            != SchemaInfo(name=_BENCHMARK_EVALUATION_SCHEMA_NAME, version=suite.suite_version)
            or evaluation.loop_id != checkpoint.loop_id
            or evaluation.suite_id != suite.suite_id
            or evaluation.suite_version != suite.suite_version
            or (evaluation.sentinel_role is not None) != sentinel
            or not _same_inputs(manifest.inputs, expected_inputs)
        ):
            raise ValueError("search_checkpoint_evaluation_lineage_mismatch")
        for edge in expected_inputs:
            if edge.role == "benchmark_suite":
                continue
            if edge.manifest_profile_sha256 is None:
                store.get_bytes(edge.artifact_id)
            else:
                resolve_manifest_by_profile(store, edge.artifact_id, edge.manifest_profile_sha256)


def retain_search_run_interruption(
    store: CoreJSONArtifactStore,
    error: BaseException,
    *,
    run_id: str,
    loop_id: str,
    suite_ref: ArtifactRef,
    sentinel_evaluation_refs: Sequence[ArtifactRef] = (),
    run_context: RunContext | None = None,
) -> ArtifactRef | None:
    """Publish the native partial carried by the original runner exception.

    Args:
        store: Core store used by the executing runner.
        error: Original exception or cancellation carrying the native partial.
        run_id: Outer execution ID used by the native runner.
        loop_id: AutoTune specification's loop identity.
        suite_ref: Exact suite reference supplied to the runner.
        sentinel_evaluation_refs: Completed control evaluations retained by the runner.
        run_context: Current Core run owner when the caller has a durable session.

    Returns:
        Selected checkpoint reference if publication completes. The same
        reference is attached to the original exception.
    """
    try:
        interruption = read_search_interruption(error)
        if interruption is None:
            return None
        if run_context is not None and (
            run_context.store is not store or run_context.run_manifest.run_id != run_id
        ):
            raise ValueError("search_checkpoint_core_run_owner_mismatch")
        checkpoint = _checkpoint_from_interruption(
            interruption,
            run_id=run_id,
            loop_id=loop_id,
            suite_ref=suite_ref,
            sentinel_evaluation_refs=sentinel_evaluation_refs,
        )
        _validate_sources(store, checkpoint)
        ref = store.put_json(
            checkpoint,
            ArtifactWriteOptions(
                kind=_KIND,
                media_type="application/json",
                schema=_SCHEMA,
                producer=_PRODUCER,
                inputs=_inputs(checkpoint),
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
        if ref.manifest_profile_sha256 is None:
            raise ValueError("search_checkpoint_selected_output_required")
        if run_context is not None:
            run_context.add_output(ref)
        vars(error)[_CHECKPOINT_REF_ATTR] = ref.model_copy(deep=True)
        return ref
    except BaseException as publication_error:
        BaseException.add_note(
            error,
            f"AutoTune interruption checkpoint unavailable: {type(publication_error).__name__}",
        )
        return None


def read_search_run_checkpoint_ref(error: BaseException) -> ArtifactRef | None:
    """Read the selected checkpoint from the original exception."""
    ref = vars(error).get(_CHECKPOINT_REF_ATTR)
    return ref.model_copy(deep=True) if type(ref) is ArtifactRef else None


def read_search_run_checkpoint(
    store: CoreJSONArtifactStore, ref: ArtifactRef
) -> SearchRunCheckpoint:
    """Reopen a selected checkpoint and verify its complete live source lineage."""
    if ref.manifest_profile_sha256 is None:
        raise ValueError("search_checkpoint_selected_ref_required")
    owned = validate_owned_core_model_json_artifact(
        SearchRunCheckpoint, store, ref, expected_owner=_OWNER
    )
    manifest = store.get_manifest(ref)
    checkpoint = owned.value
    if manifest.producer != _PRODUCER or not _same_inputs(manifest.inputs, _inputs(checkpoint)):
        raise ValueError("search_checkpoint_lineage_mismatch")
    _validate_sources(store, checkpoint)
    return checkpoint
