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

    schema_version: Literal["1.2", "1.3"] = "1.2"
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
        else:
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
        effective_draws = self.effective_method_config.get("bootstrap_draws")
        if (
            isinstance(effective_draws, bool)
            or not isinstance(effective_draws, int)
            or effective_draws != self.bootstrap_execution.requested_draw_count
        ):
            raise ValueError("measured requested draws must match effective method config")
        return self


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
    "MethodInputValueFingerprint",
    "MethodJobExecutionWorkPacket",
    "fingerprint_method_input_value",
    "persist_method_job_execution_work_packet",
]
