"""Typed, diagnostic-only work packets for source-bound causal MethodJobs."""

from __future__ import annotations

import hashlib
from math import isfinite
from typing import TYPE_CHECKING, Any, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import (
    ArtifactRef,
    ArtifactWriteOptions,
    ProducerInfo,
    SchemaInfo,
    input_ref_from_artifact_ref,
)
from polisyos.core.canon import CanonSpec, fingerprint
from polisyos.foundry.methods import BootstrapExecutionWork

from .models import SearchMethodRunProfile

if TYPE_CHECKING:
    from collections.abc import Mapping

    from polisyos.core.artifacts import ArtifactStore
    from polisyos.scientist.compute.job_spec import JobSpec


_METHOD_REQUEST_CANON_SPEC = CanonSpec(
    forbid_floats=False,
    forbid_nan_inf=True,
)


def _fingerprint_method_request_material(value: Any) -> str:
    """Fingerprint finite MethodJob request material without changing integer bytes."""
    return fingerprint(value, canon_spec=_METHOD_REQUEST_CANON_SPEC)


class MethodInputValueFingerprint(BaseModel):
    """Canonical shape and content identity for one dispatched method input slot."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    dtype: str = Field(min_length=1, max_length=32)
    shape: list[int] = Field(min_length=0)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _validate_shape(self) -> MethodInputValueFingerprint:
        if any(dimension < 0 for dimension in self.shape):
            raise ValueError("method input dimensions must be non-negative")
        return self


class MethodDispatchBinding(BaseModel):
    """Producer-recorded method request and input state observed at dispatch."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["1.1", "1.2"] = "1.1"
    method_fqn: str = Field(min_length=1, max_length=256)
    method_version: str | None = Field(default=None, max_length=64)
    method_seed: int = Field(strict=True)
    method_params_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    input_refs: dict[str, ArtifactRef]
    input_schemas: dict[str, SchemaInfo | None]
    input_state_fingerprints: dict[str, MethodInputValueFingerprint]

    @model_validator(mode="after")
    def _validate_dispatch_inputs(self) -> MethodDispatchBinding:
        if set(self.input_refs) != set(self.input_schemas):
            raise ValueError("dispatch binding requires matched refs, schemas, and slots")
        if self.schema_version == "1.1" and (
            not self.input_refs
            or not self.input_state_fingerprints
            or any(not value.shape for value in self.input_state_fingerprints.values())
        ):
            raise ValueError("dispatch binding schema 1.1 requires non-scalar input slots")
        if (
            self.schema_version == "1.2"
            and self.input_state_fingerprints
            and all(value.shape for value in self.input_state_fingerprints.values())
        ):
            raise ValueError("dispatch binding schema 1.2 requires scalar or empty slots")
        return self


def fingerprint_method_input_value(value: Any) -> MethodInputValueFingerprint:
    """Fingerprint a numeric or fixed-width array using canonical shape and bytes."""
    array = np.asarray(value)
    if array.dtype.hasobject:
        raise ValueError("method input must be a non-object array")
    original_shape = [int(dimension) for dimension in array.shape]
    canonical_dtype = array.dtype.newbyteorder("<")
    canonical_array = np.ascontiguousarray(array.astype(canonical_dtype, copy=False))
    return MethodInputValueFingerprint(
        dtype=canonical_dtype.str,
        shape=original_shape,
        sha256=hashlib.sha256(canonical_array.tobytes(order="C")).hexdigest(),
    )


def _recompute_method_dispatch_binding(
    spec: JobSpec,
    *,
    method_state: Mapping[str, Any],
    input_schemas: Mapping[str, SchemaInfo | None],
) -> MethodDispatchBinding:
    """Derive the dispatch witness from an exact job and its selected inputs."""
    if spec.job_kind != "method" or not spec.method_fqn:
        raise ValueError("method_dispatch_requires_exact_method_job")
    fingerprints = {
        name: fingerprint_method_input_value(value) for name, value in sorted(method_state.items())
    }
    return MethodDispatchBinding(
        schema_version=(
            "1.2"
            if not fingerprints or any(not item.shape for item in fingerprints.values())
            else "1.1"
        ),
        method_fqn=spec.method_fqn,
        method_version=spec.method_version,
        method_seed=spec.seed,
        method_params_fingerprint=_fingerprint_method_request_material(dict(spec.method_params)),
        input_refs=dict(spec.input_refs),
        input_schemas=dict(input_schemas),
        input_state_fingerprints=fingerprints,
    )


class MethodJobExecutionWorkPacket(BaseModel):
    """Diagnostic-only, source-bound observation of one native MethodJob's measured work."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["1.2", "1.3", "1.4"] = "1.2"
    authority_purpose: Literal["engineering_execution_observation"] = (
        "engineering_execution_observation"
    )
    candidate_status: Literal["diagnostic_only"] = "diagnostic_only"
    run_id: str = Field(min_length=1, max_length=256)
    evaluation_id: str = Field(min_length=1, max_length=256)
    evaluation_attempt_id: str = Field(min_length=1, max_length=256)
    candidate_ref: ArtifactRef
    benchmark_suite_ref: ArtifactRef
    data_snapshot_ref: ArtifactRef
    data_ref: ArtifactRef
    method_result_ref: ArtifactRef
    method_evidence_ref: ArtifactRef
    method_job_key: str = Field(min_length=1, max_length=256)
    method_fqn: str = Field(min_length=1, max_length=256)
    method_version: str | None = Field(default=None, max_length=64)
    method_seed: int = Field(strict=True)
    configured_method_params: dict[str, Any]
    effective_method_config: dict[str, Any]
    candidate_slot_bindings: dict[str, str] = Field(default_factory=dict)
    data_slot_bindings: dict[str, str]
    search_method_run_profile: SearchMethodRunProfile | None = None
    search_parameter_values: dict[str, Any] = Field(default_factory=dict)
    method_profile_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    actual_sample_count: int = Field(strict=True, ge=1)
    bootstrap_execution: BootstrapExecutionWork
    execution_measurement: MethodExecutionMeasurement | None = None

    @model_validator(mode="after")
    def _validate_work_binding(self) -> MethodJobExecutionWorkPacket:
        if self.data_snapshot_ref.kind != "fabric.data_snapshot":
            raise ValueError("data_snapshot_ref must identify a Fabric DataSnapshot")
        if not self.candidate_slot_bindings and not self.data_slot_bindings:
            raise ValueError("work packet requires source slot bindings")
        if set(self.candidate_slot_bindings) & set(self.data_slot_bindings):
            raise ValueError("candidate and DataSnapshot slot bindings must not overlap")
        if self.configured_method_params.get("capture_execution_work") is not True:
            raise ValueError("work capture must be explicitly enabled for the MethodJob")
        if self.schema_version == "1.2":
            if self.search_method_run_profile is not None or self.search_parameter_values:
                raise ValueError("legacy work packets cannot carry Search parameter bindings")
        elif self.schema_version == "1.3":
            profile = self.search_method_run_profile
            if (
                profile is None
                or profile.schema_version != "2"
                or not profile.search_parameter_bindings
                or set(self.search_parameter_values) != set(profile.search_parameter_bindings)
            ):
                raise ValueError(
                    "schema 1.3 work packets require a complete Search parameter profile"
                )
            if any(
                isinstance(value, bool)
                or type(value) not in {int, float}
                or not isfinite(float(value))
                for value in self.search_parameter_values.values()
            ):
                raise ValueError("Search parameter values must be finite strict numbers")
        else:
            profile = self.search_method_run_profile
            if profile is None:
                if self.search_parameter_values:
                    raise ValueError("Search parameter values require a Search run profile")
            elif (
                profile.schema_version != "2"
                or not profile.search_parameter_bindings
                or set(self.search_parameter_values) != set(profile.search_parameter_bindings)
            ):
                raise ValueError(
                    "schema 1.4 work packets require a complete Search parameter profile"
                )
            if any(
                isinstance(value, bool)
                or type(value) not in {int, float}
                or not isfinite(float(value))
                for value in self.search_parameter_values.values()
            ):
                raise ValueError("Search parameter values must be finite strict numbers")
        if self.schema_version == "1.4" and self.execution_measurement is None:
            raise ValueError("schema 1.4 work packets require a measured execution record")
        if self.schema_version != "1.4" and self.execution_measurement is not None:
            raise ValueError("legacy work packets cannot carry execution measurements")
        effective_draws = self.effective_method_config.get("bootstrap_draws")
        if (
            isinstance(effective_draws, bool)
            or not isinstance(effective_draws, int)
            or effective_draws != self.bootstrap_execution.requested_draw_count
        ):
            raise ValueError("measured requested draws must match effective method config")
        return self


class MethodExecutionMeasurement(BaseModel):
    """Exact diagnostic measurements recorded for one selected MethodJob result.

    Timing comes from the selected backend's persisted MethodResult evidence. The repeat count
    is scoped to this one result artifact; it is not a total across other evaluation attempts or
    a bootstrap draw count. Native peak memory is explicitly unmeasured until the producer has a
    per-call native allocator/RSS measurement.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["1.0"] = "1.0"
    timing_scope: Literal["selected_backend_method"] = "selected_backend_method"
    selected_backend: str = Field(min_length=1, max_length=64)
    wall_time_ms: float = Field(strict=True, ge=0)
    cpu_time_ms: float | None = Field(default=None, strict=True, ge=0)
    compile_time_ms: float | None = Field(default=None, strict=True, ge=0)
    dispatch_attempt_count: int = Field(strict=True, ge=1)
    method_job_repeat_count: Literal[1] = 1
    native_peak_memory_status: Literal["not_measured"] = "not_measured"
    native_peak_memory_bytes: int | None = None
    energy_status: Literal["not_measured"] = "not_measured"
    energy_joules: None = None

    @model_validator(mode="after")
    def _validate_method_execution_measurement(self) -> MethodExecutionMeasurement:
        if not isfinite(self.wall_time_ms) or any(
            value is not None and not isfinite(value)
            for value in (self.cpu_time_ms, self.compile_time_ms)
        ):
            raise ValueError("execution timing measurements must be finite")
        if self.native_peak_memory_bytes is not None:
            raise ValueError("native peak memory cannot be claimed without a native measurement")
        if self.energy_joules is not None:
            raise ValueError("energy cannot be claimed without an energy measurement")
        return self


def method_execution_measurement_from_evidence(
    evidence_payload: Any,
    *,
    method_fqn: str,
) -> MethodExecutionMeasurement:
    """Recompute selected-method timing and dispatch attempts from persisted evidence."""
    if not isinstance(evidence_payload, dict):
        raise ValueError("method_execution_evidence_unavailable")
    artifacts = evidence_payload.get("artifacts")
    if not isinstance(artifacts, dict):
        raise ValueError("method_execution_artifacts_unavailable")
    attribution = artifacts.get("cost_attribution")
    trace = artifacts.get("dispatch_trace")
    if (
        not isinstance(attribution, dict)
        or attribution.get("method_fqn") != method_fqn
        or not isinstance(trace, dict)
        or trace.get("method_fqn") != method_fqn
        or not isinstance(attribution.get("backend"), str)
        or trace.get("selected_backend") != attribution.get("backend")
    ):
        raise ValueError("method_execution_evidence_binding_mismatch")

    def finite_nonnegative(value: Any, *, field_name: str) -> float:
        if (
            isinstance(value, bool)
            or type(value) not in {int, float}
            or not isfinite(float(value))
            or float(value) < 0
        ):
            raise ValueError(f"method_execution_{field_name}_invalid")
        return float(value)

    wall_time_ms = finite_nonnegative(attribution.get("wall_time_ms"), field_name="wall_time")
    raw_cpu_time_ms = attribution.get("cpu_time_ms")
    cpu_time_ms = (
        None
        if raw_cpu_time_ms is None
        else finite_nonnegative(raw_cpu_time_ms, field_name="cpu_time")
    )
    raw_compile_time_ms = attribution.get("compile_time_ms")
    compile_time_ms = (
        None
        if raw_compile_time_ms is None
        else finite_nonnegative(raw_compile_time_ms, field_name="compile_time")
    )
    attempts = trace.get("attempts")
    if (
        not isinstance(attempts, list)
        or not attempts
        or any(
            not isinstance(item, dict)
            or not isinstance(item.get("backend"), str)
            or not isinstance(item.get("outcome"), str)
            for item in attempts
        )
    ):
        raise ValueError("method_execution_dispatch_attempts_invalid")
    return MethodExecutionMeasurement(
        selected_backend=attribution["backend"],
        wall_time_ms=wall_time_ms,
        cpu_time_ms=cpu_time_ms,
        compile_time_ms=compile_time_ms,
        dispatch_attempt_count=len(attempts),
    )


MethodJobExecutionWorkPacket.model_rebuild()


def persist_method_job_execution_work_packet(
    store: ArtifactStore,
    packet: MethodJobExecutionWorkPacket,
) -> ArtifactRef:
    """Persist measured native MethodJob work with all source and result lineage."""
    inputs = [
        ("candidate", packet.candidate_ref),
        ("benchmark_suite", packet.benchmark_suite_ref),
        ("data_snapshot", packet.data_snapshot_ref),
        ("data", packet.data_ref),
        ("method_result", packet.method_result_ref),
        ("method_evidence", packet.method_evidence_ref),
    ]
    return store.put_json(
        packet,
        ArtifactWriteOptions(
            kind="scientist.autotune.method_execution_work_packet",
            media_type="application/json",
            schema=SchemaInfo(
                name="polisyos.scientist.methods.autotune.MethodJobExecutionWorkPacket",
                version=packet.schema_version,
            ),
            producer=ProducerInfo(
                component="polisyos.scientist.methods.autotune.method_job_work_observer",
                version=packet.schema_version,
            ),
            inputs=[input_ref_from_artifact_ref(ref, role=role) for role, ref in inputs],
        ),
        canon_spec=CanonSpec(forbid_floats=False, forbid_nan_inf=True),
        return_selected_profile=True,
    )


__all__ = [
    "MethodDispatchBinding",
    "MethodExecutionMeasurement",
    "MethodInputValueFingerprint",
    "MethodJobExecutionWorkPacket",
    "fingerprint_method_input_value",
    "method_execution_measurement_from_evidence",
    "persist_method_job_execution_work_packet",
]
