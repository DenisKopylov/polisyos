"""Candidate-grade Pareto reports based on selected MethodJob observations."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from polisyos.core.artifacts import (
    ArtifactRef,
    ArtifactWriteOptions,
    CoreJSONArtifactStore,
    InputRef,
    ProducerInfo,
    SchemaInfo,
    input_ref_from_artifact_ref,
    read_core_manifest_profile,
    validate_core_model_json_artifact,
)
from polisyos.core.canon import CanonSpec

from .execution_work import MethodExecutionMeasurement
from .models import (
    BenchmarkEvaluation,
    BenchmarkSplit,
    BenchmarkSuite,
    MetricDirection,
    PromotionPolicy,
    load_model_artifact,
)
from .pareto import (
    ParetoFront,
    ParetoHypervolumeIndicator,
    ParetoPromoter,
    _coordinate_for_policy,
)
from .registry import _methodjob_source_admission_failure

# The selection coordinate is measured from a freshly read, method-bound
# execution packet. It is not a benchmark quality metric or a promotion policy.
SELECTED_METHOD_WALL_TIME_METRIC = "selected_method.wall_time_ms.v1"
_SELECTED_METHOD_WALL_TIME_UNIT = "ms"


_REPORT_KIND = "scientist.autotune.method_job.pareto_front"
_REPORT_SCHEMA_V1 = SchemaInfo(
    name="polisyos.scientist.methods.autotune.MethodJobParetoReport",
    version="1.0",
)
_REPORT_SCHEMA = SchemaInfo(
    name="polisyos.scientist.methods.autotune.MethodJobParetoReport",
    version="1.1",
)
_REPORT_PRODUCER_V1 = ProducerInfo(
    component="polisyos.scientist.methods.autotune.benchmark_pareto",
    version="1.0",
)
_REPORT_PRODUCER = ProducerInfo(
    component="polisyos.scientist.methods.autotune.benchmark_pareto",
    version="1.1",
)


class MethodJobExecutionObservation(BaseModel):
    """Consumer-side view of one selected MethodJob's diagnostic resource evidence."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    evaluation_ref: ArtifactRef
    status: Literal["available", "historical_limited", "unavailable", "rejected"]
    method_job_key: str | None = Field(default=None, min_length=1, max_length=256)
    evaluation_attempt_id: str | None = Field(default=None, min_length=1, max_length=256)
    execution_work_packet_ref: ArtifactRef | None = None
    measurement: MethodExecutionMeasurement | None = None
    limitation: str | None = Field(default=None, max_length=256)

    @model_validator(mode="after")
    def _validate_execution_observation(self) -> MethodJobExecutionObservation:
        if self.status == "available" and (
            self.execution_work_packet_ref is None or self.measurement is None
        ):
            raise ValueError("available MethodJob observation requires its measured packet")
        if self.status == "historical_limited" and (
            self.execution_work_packet_ref is None or self.measurement is not None
        ):
            raise ValueError("historical MethodJob observation requires an unmeasured packet")
        if self.status in {"unavailable", "rejected"} and self.measurement is not None:
            raise ValueError("unavailable MethodJob observation cannot expose measurements")
        return self


class MethodJobParetoCandidate(BaseModel):
    """Pair the exact candidate profile with selected evaluations by coordinate."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    candidate_ref: ArtifactRef
    evaluation_refs_by_coordinate: dict[str, ArtifactRef] = Field(default_factory=dict)
    execution_observations_by_coordinate: dict[str, MethodJobExecutionObservation] = Field(
        default_factory=dict
    )


class MethodJobParetoReport(BaseModel):
    """Replayable candidate geometry without ranked policy or publication authority."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["1.0", "1.1"] = "1.1"
    purpose: Literal["candidate_comparison"] = "candidate_comparison"
    suite_ref: ArtifactRef
    policies: tuple[PromotionPolicy, ...]
    candidates: tuple[MethodJobParetoCandidate, ...]
    declared_reference_point: dict[str, float] | None = None
    coordinate_refusals: tuple[dict[str, str], ...]
    front: ParetoFront
    hypervolume_indicator: ParetoHypervolumeIndicator | None = None


def _selected_coordinate(
    store: CoreJSONArtifactStore,
    *,
    suite_ref: ArtifactRef,
    candidate_ref: ArtifactRef,
    evaluation_ref: ArtifactRef | None,
    policy: PromotionPolicy,
) -> tuple[float | None, str | None]:
    if evaluation_ref is None:
        return None, "coordinate_source_missing"
    if evaluation_ref.manifest_profile_sha256 is None:
        return None, "coordinate_selected_profile_required"
    try:
        manifest, _ = read_core_manifest_profile(store, evaluation_ref)
        if (
            manifest.kind != f"scientist.autotune.{policy.loop_id}.evaluation"
            or manifest.artifact_schema is None
            or manifest.artifact_schema.name
            != "polisyos.scientist.methods.autotune.BenchmarkEvaluation"
        ):
            return None, "coordinate_evaluation_schema_mismatch"
        evaluation = load_model_artifact(store, evaluation_ref, BenchmarkEvaluation)
        if manifest.artifact_schema.version != evaluation.suite_version:
            return None, "coordinate_evaluation_schema_mismatch"
        if policy.compare_split not in {BenchmarkSplit.SELECTION, BenchmarkSplit.HOLDOUT}:
            return None, "coordinate_method_job_split_unsupported"
        if evaluation.runtime_split_type is not policy.compare_split:
            return None, "coordinate_runtime_split_mismatch"
        source_policy = policy
        selected_runtime = policy.primary_metric == SELECTED_METHOD_WALL_TIME_METRIC
        if selected_runtime:
            if (
                policy.compare_split is not BenchmarkSplit.SELECTION
                or policy.direction is not MetricDirection.MINIMIZE
                or policy.unit != _SELECTED_METHOD_WALL_TIME_UNIT
            ):
                return None, "coordinate_execution_measurement_policy_mismatch"
            basis = evaluation.metadata.get("method_request_basis")
            if not isinstance(basis, Mapping):
                return None, "methodjob_source_request_incomplete"
            try:
                source_policy = PromotionPolicy.model_validate(
                    {
                        "loop_id": policy.loop_id,
                        "primary_metric": basis["primary_metric"],
                        "direction": basis["direction"],
                        "compare_split": basis["split"],
                        "unit": basis.get("unit"),
                    }
                )
            except (KeyError, TypeError, ValueError, ValidationError):
                return None, "methodjob_source_request_invalid"
        elif evaluation.metadata.get("metric_unit") != policy.unit:
            return None, "coordinate_unit_mismatch"
        refusal = _methodjob_source_admission_failure(
            store=store,
            candidate_ref=candidate_ref,
            evaluation_ref=evaluation_ref,
            evaluation=evaluation,
            suite_ref=suite_ref,
            policy=source_policy,
        )
        if refusal is not None:
            return None, refusal
        if selected_runtime:
            observation = _selected_execution_observation(store, evaluation_ref=evaluation_ref)
            if observation.status != "available" or observation.measurement is None:
                return None, "coordinate_execution_measurement_" + observation.status
            return observation.measurement.wall_time_ms, None
        value = evaluation.primary_value(split=policy.compare_split, metric=policy.primary_metric)
        if value is None:
            return None, "coordinate_source_metric_missing"
        return value, None
    except (KeyError, OSError, OverflowError, RuntimeError, TypeError, ValueError, ValidationError):
        return None, "coordinate_source_unavailable"


def _reconcile_report(
    store: CoreJSONArtifactStore,
    *,
    suite_ref: ArtifactRef,
    policies: tuple[PromotionPolicy, ...],
    candidates: tuple[MethodJobParetoCandidate, ...],
    declared_reference_point: dict[str, float] | None,
    schema_version: Literal["1.0", "1.1"] = "1.1",
) -> MethodJobParetoReport:
    if (
        suite_ref.manifest_profile_sha256 is None
        or suite_ref.kind != "scientist.autotune.method_job.suite"
    ):
        raise ValueError("Pareto comparison requires a selected MethodJob suite")
    suite_manifest, _ = read_core_manifest_profile(store, suite_ref)
    suite = load_model_artifact(store, suite_ref, BenchmarkSuite)
    if (
        suite.kind != "method_job"
        or suite_manifest.kind != suite_ref.kind
        or suite_manifest.media_type != "application/json"
        or suite_manifest.artifact_schema
        != SchemaInfo(
            name="polisyos.scientist.methods.autotune.BenchmarkSuite",
            version=suite.suite_version,
        )
    ):
        raise ValueError("Pareto comparison suite manifest does not match the MethodJob suite")
    if not policies or len({policy.loop_id for policy in policies}) != 1:
        raise ValueError("Pareto comparison requires policies from one benchmark loop")
    if len({str(candidate.candidate_ref.artifact_id) for candidate in candidates}) != len(
        candidates
    ):
        raise ValueError("Pareto comparison repeats a candidate")
    promoter = ParetoPromoter(list(policies))
    policy_by_axis = {_coordinate_for_policy(policy).coordinate_id: policy for policy in policies}
    metric_counts = Counter((policy.compare_split, policy.primary_metric) for policy in policies)

    evaluations: list[BenchmarkEvaluation] = []
    reconciled_candidates: list[MethodJobParetoCandidate] = []
    coordinate_values: list[dict[str, float]] = []
    coordinate_refusals: list[dict[str, str]] = []
    for candidate in candidates:
        if candidate.candidate_ref.manifest_profile_sha256 is None:
            raise ValueError("Pareto comparison requires selected candidate profiles")
        if not candidate.evaluation_refs_by_coordinate.keys() <= policy_by_axis.keys():
            raise ValueError("Pareto comparison source names an undeclared coordinate")
        values: dict[str, float] = {}
        refusals: dict[str, str] = {}
        observations: dict[str, MethodJobExecutionObservation] = {}
        selection: dict[str, float] = {}
        holdout: dict[str, float] = {}
        for axis, policy in policy_by_axis.items():
            value, refusal = _selected_coordinate(
                store,
                suite_ref=suite_ref,
                candidate_ref=candidate.candidate_ref,
                evaluation_ref=candidate.evaluation_refs_by_coordinate.get(axis),
                policy=policy,
            )
            evaluation_ref = candidate.evaluation_refs_by_coordinate.get(axis)
            if schema_version == "1.1" and evaluation_ref is not None:
                if refusal is None:
                    observations[axis] = _selected_execution_observation(
                        store,
                        evaluation_ref=evaluation_ref,
                    )
                else:
                    observations[axis] = MethodJobExecutionObservation(
                        evaluation_ref=evaluation_ref,
                        status="rejected",
                        limitation=f"coordinate_not_admitted:{refusal}",
                    )
            if value is None:
                assert refusal is not None
                refusals[axis] = refusal
                continue
            values[axis] = value
            # The legacy split maps can represent only one value for a metric.
            # Canonical rows retain each unit/direction even if that label repeats.
            if (
                policy.primary_metric != SELECTED_METHOD_WALL_TIME_METRIC
                and metric_counts[policy.compare_split, policy.primary_metric] == 1
            ):
                metrics = selection if policy.compare_split is BenchmarkSplit.SELECTION else holdout
                metrics[policy.primary_metric] = value
        evaluations.append(
            BenchmarkEvaluation(
                loop_id=policies[0].loop_id,
                suite_id=suite.suite_id,
                suite_version=suite.suite_version,
                candidate_ref=candidate.candidate_ref,
                selection_metrics=selection,
                holdout_metrics=holdout,
                status="candidate_comparison",
            )
        )
        reconciled_candidates.append(
            MethodJobParetoCandidate(
                candidate_ref=candidate.candidate_ref,
                evaluation_refs_by_coordinate=dict(candidate.evaluation_refs_by_coordinate),
                execution_observations_by_coordinate=observations,
            )
        )
        coordinate_values.append(values)
        coordinate_refusals.append(refusals)
    front, indicator = promoter._compute_front_with_indicator(
        evaluations,
        declared_reference_point=declared_reference_point,
        coordinate_values=coordinate_values,
    )
    return MethodJobParetoReport(
        schema_version=schema_version,
        suite_ref=suite_ref,
        policies=policies,
        candidates=tuple(reconciled_candidates),
        declared_reference_point=declared_reference_point,
        coordinate_refusals=tuple(coordinate_refusals),
        front=front,
        hypervolume_indicator=indicator,
    )


def _selected_execution_observation(
    store: CoreJSONArtifactStore,
    *,
    evaluation_ref: ArtifactRef,
) -> MethodJobExecutionObservation:
    """Read one admitted evaluation's actual work packet for a diagnostic projection."""
    from .runtime import read_method_job_execution_work_packet

    evaluation = load_model_artifact(store, evaluation_ref, BenchmarkEvaluation)
    packet_ref = evaluation.execution_work_packet_ref
    if packet_ref is None:
        return MethodJobExecutionObservation(
            evaluation_ref=evaluation_ref,
            status=(
                "unavailable"
                if evaluation.execution_work_packet_status == "unavailable"
                else "rejected"
            ),
            method_job_key=evaluation.method_job_key,
            limitation=evaluation.execution_work_packet_note
            or "execution_work_packet_not_available",
        )
    try:
        packet = read_method_job_execution_work_packet(store, packet_ref)
    except (KeyError, OSError, RuntimeError, TypeError, ValueError, ValidationError):
        return MethodJobExecutionObservation(
            evaluation_ref=evaluation_ref,
            status="rejected",
            method_job_key=evaluation.method_job_key,
            execution_work_packet_ref=packet_ref,
            limitation="persisted_execution_work_packet_failed_readback",
        )
    if (
        packet.candidate_ref != evaluation.candidate_ref
        or packet.method_result_ref != evaluation.method_result_ref
        or packet.method_job_key != evaluation.method_job_key
    ):
        return MethodJobExecutionObservation(
            evaluation_ref=evaluation_ref,
            status="rejected",
            method_job_key=evaluation.method_job_key,
            execution_work_packet_ref=packet_ref,
            evaluation_attempt_id=packet.evaluation_attempt_id,
            limitation="execution_work_packet_evaluation_binding_mismatch",
        )
    if packet.execution_measurement is None:
        return MethodJobExecutionObservation(
            evaluation_ref=evaluation_ref,
            status="historical_limited",
            method_job_key=packet.method_job_key,
            evaluation_attempt_id=packet.evaluation_attempt_id,
            execution_work_packet_ref=packet_ref,
            limitation="historical_packet_has_no_execution_measurement",
        )
    return MethodJobExecutionObservation(
        evaluation_ref=evaluation_ref,
        status="available",
        method_job_key=packet.method_job_key,
        evaluation_attempt_id=packet.evaluation_attempt_id,
        execution_work_packet_ref=packet_ref,
        measurement=packet.execution_measurement,
    )


def _comparison_inputs(report: MethodJobParetoReport) -> list[InputRef]:
    inputs = [input_ref_from_artifact_ref(report.suite_ref, role="benchmark_suite")]
    for index, candidate in enumerate(report.candidates):
        inputs.append(
            input_ref_from_artifact_ref(candidate.candidate_ref, role=f"candidate:{index}")
        )
        inputs.extend(
            input_ref_from_artifact_ref(ref, role=f"coordinate:{index}:{axis}")
            for axis, ref in sorted(candidate.evaluation_refs_by_coordinate.items())
        )
    return inputs


def persist_method_job_front(
    store: CoreJSONArtifactStore,
    *,
    suite_ref: ArtifactRef,
    policies: tuple[PromotionPolicy, ...],
    candidates: tuple[MethodJobParetoCandidate, ...],
    declared_reference_point: dict[str, float] | None = None,
) -> ArtifactRef:
    """Reconcile the selected evaluations and persist their candidate comparison."""
    report = _reconcile_report(
        store,
        suite_ref=suite_ref,
        policies=tuple(policy.model_copy(deep=True) for policy in policies),
        candidates=tuple(candidate.model_copy(deep=True) for candidate in candidates),
        declared_reference_point=(
            dict(declared_reference_point) if declared_reference_point is not None else None
        ),
    )
    return store.put_json(
        report,
        ArtifactWriteOptions(
            kind=_REPORT_KIND,
            media_type="application/json",
            schema=_REPORT_SCHEMA,
            producer=_REPORT_PRODUCER,
            inputs=_comparison_inputs(report),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )


def load_method_job_front(
    store: CoreJSONArtifactStore,
    ref: ArtifactRef,
) -> MethodJobParetoReport:
    """Reopen the exact report and recompute it from the selected source graph."""
    if ref.kind != _REPORT_KIND or ref.manifest_profile_sha256 is None:
        raise ValueError("Pareto comparison report requires its selected manifest profile")
    manifest, _ = read_core_manifest_profile(store, ref)
    if manifest.kind != _REPORT_KIND or manifest.artifact_schema not in (
        _REPORT_SCHEMA_V1,
        _REPORT_SCHEMA,
    ):
        raise ValueError("Pareto comparison report manifest mismatch")
    report = validate_core_model_json_artifact(MethodJobParetoReport, store, ref)
    expected_producer = _REPORT_PRODUCER_V1 if report.schema_version == "1.0" else _REPORT_PRODUCER
    if (
        manifest.artifact_schema.version != report.schema_version
        or manifest.producer != expected_producer
    ):
        raise ValueError("Pareto comparison report manifest mismatch")
    if manifest.inputs != _comparison_inputs(report):
        raise ValueError("Pareto comparison report source edges mismatch")
    expected = _reconcile_report(
        store,
        suite_ref=report.suite_ref,
        policies=report.policies,
        candidates=report.candidates,
        declared_reference_point=report.declared_reference_point,
        schema_version=report.schema_version,
    )
    if report != expected:
        raise ValueError("Pareto comparison report no longer matches the selected source")
    return report
