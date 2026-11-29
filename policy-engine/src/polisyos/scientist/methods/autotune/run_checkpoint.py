"""Retain interrupted AutoTune search observations and their selected sources."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from decimal import Decimal
from json import dumps, loads
from typing import TYPE_CHECKING, Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter, model_validator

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
    artifact_ref_identity_key,
    input_ref_from_artifact_ref,
)
from polisyos.core.artifacts.protocol import resolve_manifest_by_profile
from polisyos.core.canon import CanonSpec, fingerprint
from polisyos.scientist.methods.autotune.models import (
    _BENCHMARK_EVALUATION_SCHEMA_NAME,
    BenchmarkEvaluation,
    BenchmarkSuite,
    PromotionPolicy,
    PydanticMutationCodec,
    SearchMethodRunProfile,
    _benchmark_evaluation_artifact_kind,
    _benchmark_evaluation_input_refs,
)
from polisyos.scientist.methods.search.contracts import (
    SearchInterruption,
    SearchResult,
    read_search_interruption,
)
from polisyos.scientist.methods.search.objective import (
    ObjectiveScoreStatus,
    _validate_objective_score_state,
)
from polisyos.scientist.methods.search.sentinels import (
    _restore_sentinel_cadence,
    _sentinel_cadence_state,
    _sentinel_wrapped_source,
    _SentinelCadenceState,
)
from polisyos.scientist.methods.search.strategies.transfer import (
    RunFingerprint,
    TransferLearningManager,
)
from polisyos.scientist.orchestration.engine.budget_ledger import BudgetLedgerProducerRunBinding

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence
    from typing import Any

    from polisyos.core.artifacts import CoreJSONArtifactStore
    from polisyos.core.run import RunContext
    from polisyos.scientist.methods.autotune.models import SearchLoopSpec
    from polisyos.scientist.methods.autotune.paid_methodjob import PaidMethodJobExecutor
    from polisyos.scientist.methods.search.contracts import SearchIteration
    from polisyos.scientist.methods.search.strategies.bayesian import BayesianOptimizer
    from polisyos.scientist.methods.search.strategies.types import Evaluation, StrategyState
    from polisyos.scientist.orchestration.engine.budget_middleware import BudgetMiddleware

_KIND = "scientist.autotune.search_run_checkpoint"
_SCHEMA = SchemaInfo(name="polisyos.scientist.autotune.SearchRunCheckpoint", version="1.0")
_RESTART_SCHEMA = SchemaInfo(name=_SCHEMA.name, version="1.1")
_CONTROL_RESTART_SCHEMA = SchemaInfo(name=_SCHEMA.name, version="1.2")
_PAID_RESTART_SCHEMA = SchemaInfo(name=_SCHEMA.name, version="1.3")
_SCHEMAS_BY_VERSION = {
    "1.0": _SCHEMA,
    "1.1": _RESTART_SCHEMA,
    "1.2": _CONTROL_RESTART_SCHEMA,
    "1.3": _PAID_RESTART_SCHEMA,
}
_PRODUCER = ProducerInfo(
    component="polisyos.scientist.methods.autotune.run_checkpoint", version="1.0"
)
_OWNER = CoreArtifactOwnerProfile(
    kind=_KIND,
    media_type="application/json",
    schema_variants=tuple(_SCHEMAS_BY_VERSION.values()),
    payload_schema_version_by_manifest=(
        ((_SCHEMA.name, _SCHEMA.version), "1.0"),
        ((_RESTART_SCHEMA.name, _RESTART_SCHEMA.version), "1.1"),
        ((_CONTROL_RESTART_SCHEMA.name, _CONTROL_RESTART_SCHEMA.version), "1.2"),
        ((_PAID_RESTART_SCHEMA.name, _PAID_RESTART_SCHEMA.version), "1.3"),
    ),
)
_EVALUATION_WRITER = ProducerInfo(
    component="polisyos.scientist.methods.autotune.benchmark_evaluator", version="2.0"
)
_CHECKPOINT_REF_ATTR = "_polisyos_autotune_search_checkpoint_ref"
_RESTART_CANON = CanonSpec(forbid_floats=False, exclude_none=False)
_RESULT_CODEC = TypeAdapter(SearchResult)
_JSON_OBJECT_CODEC = TypeAdapter(dict[str, JsonValue])


@dataclass(frozen=True, slots=True, kw_only=True)
class SearchRestartInputs:
    """Supply the actual configured Runner objects for restart-basis reconciliation."""

    spec: SearchLoopSpec
    max_iterations: int
    context: Mapping[str, Any]
    budget_owner: BudgetMiddleware | None = None
    warm_source: SearchRestartWarmSource | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class _AdmittedSearchContinuation:
    result: SearchResult
    retained_control_refs: tuple[ArtifactRef, ...]


class SearchRestartBudget(BaseModel):
    """Keep the observed budget owner and its exact durable snapshot anchor."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    owner_identity: tuple[str, str, str]
    resource_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    revision: int = Field(ge=0)
    snapshot_sha256: str = Field(pattern=r"^(?:sha256:)?[0-9a-f]{64}$")


class SearchRestartWarmSource(BaseModel):
    """Bind the exact selected diagnostic history and the rows actually delivered."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    source: RunFingerprint
    target_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    delivered_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _validate_selected_history(self) -> Self:
        ref = self.source.history_ref
        if (
            ref is None
            or ref.kind != "search.transfer.history"
            or ref.manifest_profile_sha256 is None
            or not TransferLearningManager._has_complete_binding_basis(self.source)
        ):
            raise ValueError("search_restart_warm_history_profile_required")
        return self


class SearchRestartPaidSource(BaseModel):
    """Bind priced continuation to the exact original run capability and tariff."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    run_binding: BudgetLedgerProducerRunBinding
    tariff_ref: ArtifactRef

    @model_validator(mode="after")
    def _validate_tariff_profile(self) -> Self:
        if self.tariff_ref.manifest_profile_sha256 is None:
            raise ValueError("search_restart_paid_tariff_profile_required")
        return self


class SearchRestartConfiguration(BaseModel):
    """Record one supported native Sobol and MethodJob configuration."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)

    profile: Literal[
        "native_bayesian_sobol_methodjob_v1",
        "native_bayesian_sobol_methodjob_controls_v1",
        "native_bayesian_sobol_methodjob_paid_v1",
    ] = "native_bayesian_sobol_methodjob_v1"
    method: SearchMethodRunProfile
    method_abi_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    promotion_policy: PromotionPolicy
    mutation_codec_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    max_iterations: int = Field(ge=1)
    registry_bundle_ref: ArtifactRef
    control_job_id: str | None
    budget: SearchRestartBudget | None
    warm_source: SearchRestartWarmSource | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    paid_source: SearchRestartPaidSource | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class SearchRestartBasis(BaseModel):
    """Carry a validated historical prefix and the native portable RNG cursor."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    configuration: SearchRestartConfiguration
    strategy_state: dict[str, JsonValue]
    retained_result: dict[str, JsonValue]
    control_cadence: _SentinelCadenceState | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _validate_control_profile(self) -> Self:
        complex_profile = (
            self.configuration.profile == "native_bayesian_sobol_methodjob_controls_v1"
        )
        if complex_profile != (self.control_cadence is not None) or complex_profile != (
            self.configuration.warm_source is not None
        ):
            raise ValueError("search_restart_control_profile_mismatch")
        paid_profile = self.configuration.profile == "native_bayesian_sobol_methodjob_paid_v1"
        if paid_profile != (self.configuration.paid_source is not None) or (
            paid_profile and self.configuration.budget is None
        ):
            raise ValueError("search_restart_paid_profile_mismatch")
        return self


def _checkpoint_version(basis: SearchRestartBasis | None) -> Literal["1.0", "1.1", "1.2", "1.3"]:
    if basis is None:
        return "1.0"
    if basis.configuration.paid_source is not None:
        return "1.3"
    return "1.2" if basis.control_cadence is not None else "1.1"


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

    schema_version: Literal["1.0", "1.1", "1.2", "1.3"] = "1.0"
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
    restart_basis: SearchRestartBasis | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _validate_history(self) -> Self:
        if self.schema_version != _checkpoint_version(self.restart_basis):
            raise ValueError("search_checkpoint_restart_schema_mismatch")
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
    inputs = [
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
    if checkpoint.restart_basis is not None:
        configuration = checkpoint.restart_basis.configuration
        inputs.append(
            input_ref_from_artifact_ref(configuration.registry_bundle_ref, role="registry_bundle")
        )
        warm_source = configuration.warm_source
        if warm_source is not None:
            assert warm_source.source.history_ref is not None
            inputs.append(
                input_ref_from_artifact_ref(
                    warm_source.source.history_ref, role="warm_start_history"
                )
            )
        if configuration.paid_source is not None:
            inputs.append(
                input_ref_from_artifact_ref(
                    configuration.paid_source.tariff_ref, role="paid_tariff"
                )
            )
    return inputs


def _same_inputs(actual: Sequence[InputRef], expected: Sequence[InputRef]) -> bool:
    return len(actual) == len(expected) and all(edge in actual for edge in expected)


def _selected_compute_receipt_input(
    store: CoreJSONArtifactStore,
    evaluation: BenchmarkEvaluation,
    *,
    run_id: str,
    suite_ref: ArtifactRef,
) -> InputRef | None:
    """Read an optional paid source without using it as continuation authority."""
    key = "method_job_compute_receipt_ref"
    if key not in evaluation.metadata:
        return None
    from .paid_methodjob import MethodJobComputeReceipt, _receipt_manifest_matches

    ref = ArtifactRef.model_validate(evaluation.metadata[key])
    if ref.manifest_profile_sha256 is None:
        raise ValueError("search_checkpoint_selected_compute_receipt_required")
    manifest = store.get_manifest(ref)
    receipt = validate_core_model_json_artifact(MethodJobComputeReceipt, store, ref)
    receipt_candidate = receipt.subject_refs.get("candidate")
    receipt_suite = receipt.subject_refs.get("benchmark_suite")
    if (
        manifest.kind != ref.kind
        or manifest.media_type != ref.media_type
        or len(manifest.inputs) != len(receipt.subject_refs) + 3
        or not _receipt_manifest_matches(manifest, receipt=receipt)
        or receipt.method_job_key != evaluation.method_job_key
        or receipt.run_binding.run_id != run_id
        or receipt_candidate is None
        or artifact_ref_identity_key(receipt_candidate)
        != artifact_ref_identity_key(evaluation.candidate_ref)
        or receipt_suite is None
        or artifact_ref_identity_key(receipt_suite) != artifact_ref_identity_key(suite_ref)
        or evaluation.method_result_ref is None
        or artifact_ref_identity_key(receipt.method_result_ref)
        != artifact_ref_identity_key(evaluation.method_result_ref)
        or evaluation.method_evidence_ref is None
        or artifact_ref_identity_key(receipt.method_evidence_ref)
        != artifact_ref_identity_key(evaluation.method_evidence_ref)
    ):
        raise ValueError("search_checkpoint_compute_receipt_source_mismatch")
    return input_ref_from_artifact_ref(ref, role="method_job_compute_receipt")


def _validate_sources(store: CoreJSONArtifactStore, checkpoint: SearchRunCheckpoint) -> None:
    suite = validate_core_model_json_artifact(BenchmarkSuite, store, checkpoint.suite_ref)
    basis = checkpoint.restart_basis
    if basis is not None and basis.configuration.warm_source is not None:
        warm_ref = basis.configuration.warm_source.source.history_ref
        if warm_ref is None or warm_ref.manifest_profile_sha256 is None:
            raise ValueError("search_restart_warm_history_profile_required")
        resolve_manifest_by_profile(store, warm_ref.artifact_id, warm_ref.manifest_profile_sha256)
        store.get_bytes(warm_ref.artifact_id)
    if basis is not None and basis.configuration.paid_source is not None:
        tariff_ref = basis.configuration.paid_source.tariff_ref
        if tariff_ref.manifest_profile_sha256 is None:
            raise ValueError("search_restart_paid_tariff_profile_required")
        resolve_manifest_by_profile(
            store, tariff_ref.artifact_id, tariff_ref.manifest_profile_sha256
        )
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
        compute_receipt_input = _selected_compute_receipt_input(
            store, evaluation, run_id=checkpoint.run_id, suite_ref=checkpoint.suite_ref
        )
        if compute_receipt_input is not None:
            expected_inputs.append(compute_receipt_input)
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


def _restart_budget(owner: BudgetMiddleware | None) -> SearchRestartBudget | None:
    if owner is None:
        return None
    from polisyos.scientist.orchestration.engine.budget_middleware import BudgetMiddleware

    if type(owner) is not BudgetMiddleware:
        raise ValueError("search_restart_budget_owner_unsupported")
    owner_identity, resource, (revision, snapshot_sha256) = owner.continuation_binding()
    return SearchRestartBudget(
        owner_identity=owner_identity,
        resource_fingerprint=fingerprint(resource),
        revision=revision,
        snapshot_sha256=snapshot_sha256,
    )


def _warm_delivery_fingerprint(evaluations: Sequence[Evaluation]) -> str:
    return fingerprint(
        [TransferLearningManager._serialize_evaluation(row) for row in evaluations],
        canon_spec=_RESTART_CANON,
    )


def _prepare_restart_warm_source(
    bridge: Any,
    target: Any,
    store: CoreJSONArtifactStore,
    *,
    expected: SearchRestartWarmSource | None,
) -> tuple[list[Evaluation], SearchRestartWarmSource | None]:
    """Read the original warm source through the stock bridge on continuation."""
    from .warm_start import WarmStartBridge

    if (
        type(bridge) is not WarmStartBridge
        or type(bridge._manager) is not TransferLearningManager
        or bridge._manager._store is not store
        or type(target) is not RunFingerprint
        or not TransferLearningManager._has_complete_binding_basis(target)
    ):
        if expected is not None:
            raise ValueError("search_restart_warm_bridge_mismatch")
        return bridge.load_warm_start(target), None
    target_sha256 = fingerprint(target, canon_spec=_RESTART_CANON)
    if expected is not None:
        if target_sha256 != expected.target_sha256:
            raise ValueError("search_restart_warm_target_mismatch")
        sources = [expected.source]
    else:
        sources = bridge._manager.find_similar_runs(target, top_k=bridge._top_k_runs)
    evaluations = bridge.load_warm_start(target, similar_runs=sources)
    if len(sources) != 1 or not evaluations or sources[0].history_ref is None:
        if expected is not None:
            raise ValueError("search_restart_warm_delivery_unavailable")
        return evaluations, None
    source = SearchRestartWarmSource(
        source=sources[0],
        target_sha256=target_sha256,
        delivered_sha256=_warm_delivery_fingerprint(evaluations),
    )
    if expected is not None and source != expected:
        raise ValueError("search_restart_warm_delivery_mismatch")
    return evaluations, source


def _configured_restart_paid_executor(inputs: SearchRestartInputs) -> PaidMethodJobExecutor | None:
    from .runtime import _is_method_job_benchmark_evaluator

    evaluator = inputs.spec.benchmark_evaluator
    if _is_method_job_benchmark_evaluator(evaluator):
        return evaluator._paid_methodjob_executor
    return None


def _priced_restart_source(
    run_context: RunContext, executor: PaidMethodJobExecutor
) -> SearchRestartPaidSource:
    from .paid_methodjob import PaidMethodJobExecutor

    binding = executor.run_binding
    manifest = run_context.run_manifest
    if (
        type(executor) is not PaidMethodJobExecutor
        or executor._store is not run_context.store
        or binding.run_id != manifest.run_id
        or binding.tenant_id != manifest.tenant_id
        or binding.cell_id != manifest.cell_id
        or manifest.execution_profile not in (None, binding.profile_id)
        or manifest.control_job_id not in (None, binding.control_job_id)
    ):
        raise ValueError("search_restart_paid_owner_scope_mismatch")
    return SearchRestartPaidSource(
        run_binding=binding,
        tariff_ref=ArtifactRef.model_validate(executor.tariff_ref.model_dump(mode="python")),
    )


def _restart_configuration(
    run_context: RunContext,
    inputs: SearchRestartInputs,
) -> tuple[SearchRestartConfiguration, BayesianOptimizer]:
    from polisyos.scientist.methods.autotune.bayesian_generator import BayesianCandidateGenerator
    from polisyos.scientist.methods.autotune.runtime import (
        MethodJobBenchmarkEvaluator,
        _build_search_method_run_profile,
    )
    from polisyos.scientist.methods.search.strategies.bayesian import BayesianOptimizer

    spec = inputs.spec
    dispatch_generator = spec.candidate_generator
    wrapped_source = _sentinel_wrapped_source(dispatch_generator)
    warm_source = inputs.warm_source
    paid_executor = _configured_restart_paid_executor(inputs)
    generator, codec, evaluator = (
        dispatch_generator if wrapped_source is None else wrapped_source,
        spec.mutation_codec,
        spec.benchmark_evaluator,
    )
    if (
        type(generator) is not BayesianCandidateGenerator
        or type(codec) is not PydanticMutationCodec
        or type(evaluator) is not MethodJobBenchmarkEvaluator
        or type(generator._optimizer) is not BayesianOptimizer
        or generator._source_store is not run_context.store
        or generator._issued_source_profiles
        or generator._warm_start_accepted_count
        or (wrapped_source is not None) != (warm_source is not None)
        or bool(generator._warm_evals) != (warm_source is not None)
    ):
        raise ValueError("search_restart_producer_profile_unsupported")
    if warm_source is not None and (
        inputs.budget_owner is not None
        or paid_executor is not None
        or not generator._warm_start_applied
        or _warm_delivery_fingerprint(generator._warm_evals) != warm_source.delivered_sha256
    ):
        raise ValueError("search_restart_warm_diagnostic_unresolved")
    paid_source = None
    budget_owner = inputs.budget_owner
    if paid_executor is not None:
        if budget_owner is not None:
            raise ValueError("search_restart_paid_owner_scope_mismatch")
        paid_source = _priced_restart_source(run_context, paid_executor)
        budget_owner = paid_executor.budget_owner
    profile = generator._search_method_run_profile
    signature = evaluator._resolve_method_signature()
    policy = spec.promotion_policy
    manifest = run_context.run_manifest
    if (
        type(profile) is not SearchMethodRunProfile
        or signature is None
        or policy.unit is None
        or manifest.registry_bundle.manifest_profile_sha256 is None
        or profile.suite_ref.manifest_profile_sha256 is None
        or profile.context_fingerprint != generator._search_run_context_fingerprint
        or profile.context_fingerprint != generator._profile_fingerprint(inputs.context)
        or profile.loop_id != spec.loop_id
        or profile.loop_id != policy.loop_id
        or profile.method_fqn != signature.fqn
        or profile.method_version != signature.version
        or profile.primary_metric != policy.primary_metric
        or profile.unit != policy.unit
        or profile.direction != policy.direction.value
        or profile.split != policy.compare_split.value
        or profile.data_snapshot_ref is not None
        or profile.search_parameter_bindings
    ):
        raise ValueError("search_restart_method_profile_mismatch")
    if profile != _build_search_method_run_profile(
        store=run_context.store,
        generator=generator,
        spec=spec,
        suite_ref=profile.suite_ref,
        context=inputs.context,
    ):
        raise ValueError("search_restart_method_profile_changed")
    mutation_type = codec._model_cls
    codec_id = {
        "type": f"{mutation_type.__module__}.{mutation_type.__qualname__}",
        "schema": mutation_type.model_json_schema(),
    }
    return (
        SearchRestartConfiguration(
            profile=(
                "native_bayesian_sobol_methodjob_paid_v1"
                if paid_source is not None
                else (
                    "native_bayesian_sobol_methodjob_v1"
                    if warm_source is None
                    else "native_bayesian_sobol_methodjob_controls_v1"
                )
            ),
            method=profile,
            method_abi_sha256=signature.abi_digest(),
            promotion_policy=policy,
            mutation_codec_sha256=fingerprint(codec_id, canon_spec=_RESTART_CANON),
            max_iterations=inputs.max_iterations,
            registry_bundle_ref=manifest.registry_bundle,
            control_job_id=manifest.control_job_id,
            budget=_restart_budget(budget_owner),
            warm_source=warm_source,
            paid_source=paid_source,
        ),
        generator._optimizer,
    )


def _validate_control_prefix(
    store: CoreJSONArtifactStore,
    checkpoint: SearchRunCheckpoint,
    basis: SearchRestartBasis,
    retained: SearchResult,
    inputs: SearchRestartInputs,
) -> tuple[int, int]:
    """Reconcile actual controls and the trailing empty streak for this profile."""
    from polisyos.scientist.methods.search.sentinels import SENTINEL_METADATA_KEY

    from .models import SearchSentinelRole, load_json_artifact
    from .registry import _methodjob_source_admission_failure

    cadence = basis.control_cadence
    transition = retained.telemetry.get("generation_transition")
    refs = checkpoint.sentinel_evaluation_refs
    if cadence is None:
        if refs or transition is not None:
            raise ValueError("search_restart_interruption_boundary_unresolved")
        return 0, 0

    dispatch = inputs.spec.candidate_generator
    current = _sentinel_cadence_state(dispatch)
    if current.set_fingerprint != cadence.set_fingerprint:
        raise ValueError("search_restart_sentinel_set_mismatch")
    sentinel_set = dispatch._injector._sentinel_set
    suite = validate_core_model_json_artifact(BenchmarkSuite, store, checkpoint.suite_ref)
    if (
        not refs
        or len(refs) != len({str(ref.artifact_id) for ref in refs})
        or not sentinel_set.sentinels
        or sentinel_set.suite_id != suite.suite_id
        or sentinel_set.suite_version != suite.suite_version
        or cadence.cursor != len(refs)
        or cadence.regulars_since_last >= sentinel_set.injection_rate
        or (cadence.sentinel_due and cadence.regulars_since_last)
        or (cadence.cursor + int(cadence.sentinel_due)) * sentinel_set.injection_rate
        + cadence.regulars_since_last
        != checkpoint.iterations_completed
    ):
        raise ValueError("search_restart_sentinel_prefix_unresolved")
    empty_attempts = (
        transition.get("empty_generation_attempts") if isinstance(transition, dict) else None
    )
    if (
        not isinstance(transition, dict)
        or transition.get("kind") != "transient_empty"
        or transition.get("terminal_reason") is not None
        or transition.get("reuse") is not None
        or type(empty_attempts) is not int
        or empty_attempts <= 0
    ):
        raise ValueError("search_restart_empty_generation_streak_unresolved")
    codec = inputs.spec.mutation_codec
    assert type(codec) is PydanticMutationCodec
    for index, ref in enumerate(refs):
        control = sentinel_set.sentinels[index % len(sentinel_set.sentinels)]
        evaluation = validate_core_model_json_artifact(BenchmarkEvaluation, store, ref)
        expected_role = SearchSentinelRole(
            sentinel_id=control.sentinel_id,
            sentinel_kind=control.kind.value,
            candidate_hash=control.candidate_hash,
            expected_stage_a_pass=control.expected_stage_a_pass,
            expected_stage_b_approve=control.expected_stage_b_approve,
            expected_min_level=control.expected_min_level,
        )
        payload = dict(control.candidate)
        payload.pop(SENTINEL_METADATA_KEY, None)
        expected_candidate = codec.decode(payload).model_dump(mode="json")
        if (
            evaluation.sentinel_role != expected_role
            or evaluation.method_job_key is None
            or evaluation.metadata.get("method_job_compute_receipt_ref") is not None
            or load_json_artifact(store, evaluation.candidate_ref) != expected_candidate
            or _methodjob_source_admission_failure(
                store=store,
                candidate_ref=evaluation.candidate_ref,
                evaluation_ref=ref,
                evaluation=evaluation,
                suite_ref=checkpoint.suite_ref,
                policy=inputs.spec.promotion_policy,
            )
            is not None
        ):
            raise ValueError("search_restart_sentinel_source_mismatch")
    return len(refs), empty_attempts


def _validate_paid_prefix(
    executor: PaidMethodJobExecutor,
    configuration: SearchRestartConfiguration,
    observation: dict[str, JsonValue],
    evaluation_receipts: Sequence[ArtifactRef],
) -> None:
    """Reopen actual settled rows and reconcile them to the selected prefix."""
    snapshot = executor.budget_owner.snapshot_safe()
    key = executor.budget_key
    binding = executor.run_binding
    budget = configuration.budget
    records = tuple(row for row in snapshot.compute_reservations.values() if row.key == key)
    limit = snapshot.state.limits.get(key)
    if (
        budget is None
        or snapshot.revision != budget.revision
        or limit is None
        or len(records) != len(evaluation_receipts)
        or any(
            row.key == key or row.run_binding == binding
            for row in snapshot.producer_settlements.values()
        )
    ):
        raise ValueError("search_restart_paid_ledger_history_unresolved")
    total = Decimal(0)
    durable_receipts = []
    for record in records:
        if record.selected_receipt_ref is None or record.status != "settled":
            raise ValueError("search_restart_paid_ledger_history_unresolved")
        receipt = executor.read_settled_receipt(record)
        total += receipt.fixed_charge_usd
        durable_receipts.append(record.selected_receipt_ref)
    durable_receipt_keys = {artifact_ref_identity_key(ref) for ref in durable_receipts}
    raw_observed_receipts = observation.get("compute_receipt_refs")
    expected = {
        "status": "resolved",
        "owner_identity": list(budget.owner_identity),
        "run_binding": binding.model_dump(mode="json"),
        "budget_key": key,
        "ledger_revision": budget.revision,
        "event_count": 0,
        "event_status_counts": {},
        "compute_event_count": len(records),
        "compute_event_status_counts": {"settled": len(records)},
    }
    if (
        snapshot.state.spent.get(key, Decimal(0)) != total
        or snapshot.state.reserved.get(key, Decimal(0)) != 0
        or limit.max_usd < total
        or len(durable_receipt_keys) != len(records)
        or durable_receipt_keys != {artifact_ref_identity_key(ref) for ref in evaluation_receipts}
        or any(observation.get(name) != value for name, value in expected.items())
        or not isinstance(raw_observed_receipts, list)
        or len(raw_observed_receipts) != len(records)
        or durable_receipt_keys
        != {
            artifact_ref_identity_key(ArtifactRef.model_validate(ref))
            for ref in raw_observed_receipts
        }
    ):
        raise ValueError("search_restart_paid_ledger_observation_mismatch")
    amounts = {
        "limit": limit.max_usd,
        "spent": total,
        "reserved": Decimal(0),
        "remaining": limit.max_usd - total,
        "producer_spent": Decimal(0),
        "compute_spent": total,
    }
    for name, amount in amounts.items():
        value = observation.get(name)
        if not isinstance(value, str) or Decimal(value) != amount:
            raise ValueError("search_restart_paid_ledger_amount_mismatch")


def _validate_restart_prefix(
    store: CoreJSONArtifactStore,
    checkpoint: SearchRunCheckpoint,
    basis: SearchRestartBasis,
    retained: SearchResult,
    strategy_state: StrategyState,
    optimizer: BayesianOptimizer,
    *,
    inputs: SearchRestartInputs,
) -> None:
    from polisyos.scientist.methods.autotune.source_profile_verification import (
        _method_request_matches_search_run_profile,
        _verify_search_source_profile_receipt,
    )

    count = checkpoint.iterations_completed
    attempts = checkpoint.attempts
    method = basis.configuration.method
    paid_profile = basis.configuration.paid_source is not None
    sentinel_count, empty_attempts = _validate_control_prefix(
        store, checkpoint, basis, retained, inputs
    )
    evaluations = count + sentinel_count
    generations = evaluations + empty_attempts
    if (
        checkpoint.phase != "generation"
        or not 0 < count < basis.configuration.max_iterations
        or checkpoint.stage_a_evaluations
        or checkpoint.stage_b_evaluations != evaluations
        or (checkpoint.producer_budget_observation is not None) != paid_profile
        or retained.telemetry.get("sentinel_evaluations") != sentinel_count
        or retained.telemetry.get("sentinel_stage_b_evaluations") != sentinel_count
        or retained.telemetry.get("training_evaluations") != 0
        or attempts.evaluation.started != evaluations
        or attempts.evaluation.completed != evaluations
        or attempts.generation.completed != generations
        or attempts.generation.started != generations + 1
        or method.loop_id != checkpoint.loop_id
        or method.suite_ref != checkpoint.suite_ref
    ):
        raise ValueError("search_restart_interruption_boundary_unresolved")
    projected = _checkpoint_from_interruption(
        SearchInterruption(phase=checkpoint.phase, result=retained),
        run_id=checkpoint.run_id,
        loop_id=checkpoint.loop_id,
        suite_ref=checkpoint.suite_ref,
        sentinel_evaluation_refs=checkpoint.sentinel_evaluation_refs,
    )
    if projected != checkpoint.model_copy(update={"schema_version": "1.0", "restart_basis": None}):
        raise ValueError("search_restart_retained_history_mismatch")

    current_state = optimizer.get_state()
    sobol = strategy_state.rng_state.get("sobol")
    cache = sobol.get("cache") if isinstance(sobol, dict) else None
    if (
        strategy_state.strategy_name != "BayesianOptimizer"
        or strategy_state.model_state is not None
        or any(
            key in strategy_state.metadata for key in ("train_X", "train_y_bo", "gp_continuation")
        )
        or strategy_state.metadata.get("config") != current_state.metadata.get("config")
        or strategy_state.metadata.get("selected_objective_binding")
        != current_state.metadata.get("selected_objective_binding")
        or not isinstance(sobol, dict)
        or sobol.get("space") != method.search_space_fingerprint
        or sobol.get("cursor") != count
        or not isinstance(cache, list)
        or len(cache) != count
    ):
        raise ValueError("search_restart_strategy_prefix_unresolved")

    paid_evaluation_receipts = []
    for row, history_row, vector in zip(checkpoint.completed, retained.history, cache, strict=True):
        if not isinstance(vector, list) or row.score_status is not ObjectiveScoreStatus.AVAILABLE:
            raise ValueError("search_restart_retained_source_unavailable")
        expected_params = optimizer._space.denormalize(tuple(vector))
        retained_params = {name: history_row.candidate.get(name) for name in expected_params}
        strategy_metadata = history_row.candidate.get("_strategy_metadata")
        proposal_id = (
            strategy_metadata.get("candidate_id") if isinstance(strategy_metadata, dict) else None
        )
        if not isinstance(proposal_id, str) or fingerprint(
            retained_params, canon_spec=_RESTART_CANON
        ) != fingerprint(expected_params, canon_spec=_RESTART_CANON):
            raise ValueError("search_restart_retained_candidate_mismatch")
        evaluation = validate_core_model_json_artifact(
            BenchmarkEvaluation, store, row.evaluation_ref
        )
        raw_receipt = evaluation.metadata.get("method_job_compute_receipt_ref")
        verified = _verify_search_source_profile_receipt(
            store=store,
            evaluation_ref=row.evaluation_ref,
            expected_params=expected_params,
            expected_proposal_id=proposal_id,
            expected_scalar=row.objective_value,
            _skip_fit_recomputation=True,
        )
        if verified is None:
            raise ValueError("search_restart_retained_source_unavailable")
        profile, receipt, candidate_ref = verified
        stage_result = history_row.stage_b_result
        simulation = (
            stage_result.get("simulation_results") if isinstance(stage_result, dict) else None
        )
        if (
            not isinstance(simulation, dict)
            or simulation.get("candidate_ref") != str(candidate_ref.artifact_id)
            or simulation.get("evaluation_ref") != str(row.evaluation_ref.artifact_id)
            or evaluation.sentinel_role is not None
            or (raw_receipt is not None) != paid_profile
            or profile.proposal_source != "sobol_init"
            or profile.search_space_fingerprint != method.search_space_fingerprint
            or profile.context_fingerprint != method.context_fingerprint
            or not _method_request_matches_search_run_profile(
                reader=store, evaluation=evaluation, receipt=receipt, run_profile=method
            )
        ):
            raise ValueError("search_restart_retained_source_mismatch")
        if raw_receipt is not None:
            paid_evaluation_receipts.append(ArtifactRef.model_validate(raw_receipt))
    if paid_profile:
        executor = _configured_restart_paid_executor(inputs)
        observation = checkpoint.producer_budget_observation
        if executor is None or observation is None:
            raise ValueError("search_restart_paid_ledger_history_unresolved")
        _validate_paid_prefix(executor, basis.configuration, observation, paid_evaluation_receipts)


def _build_restart_basis(
    run_context: RunContext,
    inputs: SearchRestartInputs,
    checkpoint: SearchRunCheckpoint,
    retained: SearchResult,
) -> SearchRestartBasis:
    configuration, optimizer = _restart_configuration(run_context, inputs)
    strategy_state = optimizer.get_state()
    retained_result = _JSON_OBJECT_CODEC.validate_json(
        _RESULT_CODEC.dump_json(retained, warnings="error"), strict=True
    )
    if _RESULT_CODEC.validate_json(dumps(retained_result), strict=True) != retained:
        raise ValueError("search_restart_result_not_portable")
    basis = SearchRestartBasis(
        configuration=configuration,
        strategy_state=_JSON_OBJECT_CODEC.validate_json(strategy_state.to_artifact(), strict=True),
        retained_result=retained_result,
        control_cadence=(
            None
            if configuration.warm_source is None
            else _sentinel_cadence_state(inputs.spec.candidate_generator)
        ),
    )
    _validate_restart_prefix(
        run_context.store, checkpoint, basis, retained, strategy_state, optimizer, inputs=inputs
    )
    return basis


def retain_search_run_interruption(
    store: CoreJSONArtifactStore,
    error: BaseException,
    *,
    run_id: str,
    loop_id: str,
    suite_ref: ArtifactRef,
    sentinel_evaluation_refs: Sequence[ArtifactRef] = (),
    run_context: RunContext | None = None,
    restart_inputs: SearchRestartInputs | None = None,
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
        restart_inputs: Explicit live configuration for the supported restart profile.

    Returns:
        Selected checkpoint reference if publication completes. The same
        reference is attached to the original exception.
    """
    try:
        interruption = read_search_interruption(error)
        if interruption is None:
            return None
        if run_context is not None:
            from polisyos.core.run import RunContext

            if (
                type(run_context) is not RunContext
                or run_context.store is not store
                or run_context.run_manifest.run_id != run_id
            ):
                raise ValueError("search_checkpoint_core_run_owner_mismatch")
            run_context._read_active_runtime_owner_trace()
        checkpoint = _checkpoint_from_interruption(
            interruption,
            run_id=run_id,
            loop_id=loop_id,
            suite_ref=suite_ref,
            sentinel_evaluation_refs=sentinel_evaluation_refs,
        )
        _validate_sources(store, checkpoint)
        if restart_inputs is not None and run_context is not None:
            try:
                restart_basis = _build_restart_basis(
                    run_context, restart_inputs, checkpoint, interruption.result
                )
            except Exception as restart_error:
                BaseException.add_note(
                    error,
                    f"AutoTune restart basis unavailable: {type(restart_error).__name__}",
                )
            else:
                checkpoint = checkpoint.model_copy(
                    update={
                        "schema_version": _checkpoint_version(restart_basis),
                        "restart_basis": restart_basis,
                    }
                )
        ref = store.put_json(
            checkpoint,
            ArtifactWriteOptions(
                kind=_KIND,
                media_type="application/json",
                schema=_SCHEMAS_BY_VERSION[checkpoint.schema_version],
                producer=_PRODUCER,
                inputs=_inputs(checkpoint),
            ),
            canon_spec=(
                _RESTART_CANON
                if checkpoint.restart_basis is not None
                else CanonSpec(forbid_floats=False)
            ),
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


@contextmanager
def _search_session_scope(
    run_context: RunContext | None,
    store: CoreJSONArtifactStore,
) -> Iterator[None]:
    """Hold the Core owner's execution lease before preparing mutable search state."""
    if run_context is None:
        yield
        return

    from polisyos.core.run import RunContext

    if type(run_context) is not RunContext or run_context.store is not store:
        raise ValueError("search_checkpoint_core_run_owner_mismatch")
    with run_context._workflow_execution_guard():
        yield


def _record_new_search_session(
    run_context: RunContext,
    suite_ref: ArtifactRef,
) -> None:
    """Record the selected suite under the already held execution lease."""
    records = run_context._read_active_runtime_owner_trace()
    inputs, outputs = run_context._owner_refs_from_records(records)
    if any(_is_search_suite_ref(item) for item in inputs) or any(
        item.kind == _KIND for item in outputs
    ):
        raise ValueError("search_session_already_started")
    if suite_ref.manifest_profile_sha256 is None or not _is_search_suite_ref(suite_ref):
        raise ValueError("search_checkpoint_selected_suite_required")
    suite = validate_core_model_json_artifact(BenchmarkSuite, run_context.store, suite_ref)
    if suite_ref.kind != f"scientist.autotune.{suite.kind}.suite":
        raise ValueError("search_checkpoint_suite_kind_mismatch")
    run_context.add_input(suite_ref)
    recorded = run_context._read_active_runtime_owner_trace()
    recorded_inputs, _ = run_context._owner_refs_from_records(recorded)
    if recorded_inputs.count(suite_ref) != 1:
        raise ValueError("search_session_source_not_established")


def _is_search_suite_ref(ref: ArtifactRef) -> bool:
    return ref.kind.startswith("scientist.autotune.") and ref.kind.endswith(".suite")


def _admit_search_run_continuation(
    run_context: RunContext,
    ref: ArtifactRef,
    *,
    inputs: SearchRestartInputs,
) -> _AdmittedSearchContinuation:
    """Claim an exact interrupted prefix under the already held execution lease.

    The original checkpoint becomes a durable Core input before the private
    driver can enter the next operation.
    """
    from polisyos.scientist.methods.search.strategies.types import StrategyState

    records = run_context._read_active_runtime_owner_trace()
    consumed, outputs = run_context._owner_refs_from_records(records)
    if any(item.kind == _KIND and item.artifact_id == ref.artifact_id for item in consumed):
        raise ValueError("search_restart_checkpoint_already_consumed")
    current = next((item for item in reversed(outputs) if item.kind == _KIND), None)
    if ref != current:
        raise ValueError("search_restart_checkpoint_not_current")
    checkpoint = read_search_run_checkpoint(run_context.store, ref)
    basis = checkpoint.restart_basis
    if basis is None or checkpoint.run_id != run_context.run_manifest.run_id:
        raise ValueError("search_restart_basis_not_established")
    if tuple(item for item in consumed if _is_search_suite_ref(item)) != (checkpoint.suite_ref,):
        raise ValueError("search_restart_session_source_mismatch")
    configuration, optimizer = _restart_configuration(run_context, inputs)
    if configuration != basis.configuration:
        raise ValueError("search_restart_configuration_mismatch")
    paid_executor = _configured_restart_paid_executor(inputs)
    budget_owner = inputs.budget_owner
    if paid_executor is not None:
        budget_owner = paid_executor.budget_owner
        try:
            budget_owner.require_live_producer_run_binding(paid_executor.run_binding)
        except ValueError as error:
            raise ValueError("search_restart_paid_live_scope_required") from error
    retained = _RESULT_CODEC.validate_json(dumps(basis.retained_result), strict=True)
    state = StrategyState.from_artifact(dumps(basis.strategy_state).encode("utf-8"))
    _validate_restart_prefix(
        run_context.store, checkpoint, basis, retained, state, optimizer, inputs=inputs
    )
    cadence = basis.control_cadence
    dispatch = inputs.spec.candidate_generator
    if cadence is not None:
        current = _sentinel_cadence_state(dispatch)
        if current.cursor or current.regulars_since_last or current.sentinel_due:
            raise ValueError("search_sentinel_checkpoint_target_not_pristine")
    fresh_strategy = optimizer.get_state()
    fresh_sobol = fresh_strategy.rng_state.get("sobol")
    if not isinstance(fresh_sobol, dict) or fresh_sobol.get("cursor") != 0:
        raise ValueError("search_restart_strategy_already_used")
    optimizer.set_state(state)
    try:
        if _restart_budget(budget_owner) != configuration.budget:
            raise ValueError("search_restart_budget_anchor_changed")
        with ExitStack() as claim_scope:
            if paid_executor is not None:
                try:
                    claim_scope.enter_context(
                        paid_executor.budget_owner._hold_live_producer_run_binding(
                            paid_executor.run_binding
                        )
                    )
                except ValueError as error:
                    raise ValueError("search_restart_paid_live_scope_required") from error
            run_context.add_input(ref)
        recorded = run_context._read_active_runtime_owner_trace()
        recorded_inputs, _ = run_context._owner_refs_from_records(recorded)
        if recorded_inputs.count(ref) != 1:
            raise ValueError("search_restart_claim_not_established")
    except BaseException as admission_error:
        try:
            optimizer.set_state(fresh_strategy)
        except BaseException as restore_error:
            BaseException.add_note(
                admission_error,
                f"Search strategy could not be reset: {type(restore_error).__name__}",
            )
        raise
    if cadence is not None:
        _restore_sentinel_cadence(dispatch, cadence)
    return _AdmittedSearchContinuation(
        result=retained, retained_control_refs=checkpoint.sentinel_evaluation_refs
    )
