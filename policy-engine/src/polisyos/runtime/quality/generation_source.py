"""Persist N4 candidate sources for N6 custody and the existing N9 input bridge.

This owner preserves candidate inputs. It cannot appoint an authority, admit a
protected candidate, replace a missing producer, or promote a synthetic source.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from contextvars import ContextVar, Token
from dataclasses import dataclass, fields
from typing import TYPE_CHECKING, Any, Literal, TypeGuard, cast

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, ValidationInfo, model_validator

from polisyos.core import artifacts, canon
from polisyos.core.artifacts import (
    ArtifactRef,
    ArtifactSameInputClosureInfo,
    ArtifactTenantContextInfo,
    InputRef,
    artifact_ref_identity_key,
    input_ref_from_artifact_ref,
    read_core_json_artifact,
    read_core_manifest_profile,
)
from polisyos.core.artifacts import (
    ensure_ir_artifact_store as _ensure_ir_artifact_store,
)
from polisyos.core.contracts import AgentPipelineCostEvent
from polisyos.data_forge.read_api.academic import (
    ConfidenceLayerVintage,
    confidence_layer_vintage_for_snapshot_digest,
)
from polisyos.ir import TrinityBundle
from polisyos.pdc import gy_content_hash

# isort: split
import polisyos.runtime.quality.design_generation as n4
from polisyos.runtime.quality.candidate_simulation import (
    CandidateSimulationScenarioProfile,
    CandidateSimulationSyntheticModelDeclarationV1,
    candidate_simulation_profile_ref,
)
from polisyos.runtime.quality.cycle_substrate import (
    CycleSubstrateContext,
    cycle_job_profile_selection_ref,
    revalidate_cycle_substrate_context,
)
from polisyos.runtime.quality.design_problem import DesignProblem
from polisyos.runtime.quality.problem_framing import (
    ProblemFramingRepository,
    problem_framing_selection_ref,
)

if TYPE_CHECKING:
    from polisyos.common.canonical_profile import CanonicalProfileRead, CanonicalProfileStatus
    from polisyos.ir import NCMSpec
    from polisyos.runtime.quality.candidate_simulation import (
        CandidateSimulationExecutionV5,
        CandidateSimulationN5InputV5,
    )
    from polisyos.runtime.quality.credal_reference import CredalReference
    from polisyos.runtime.quality.credal_replay import CredalReplayPages
    from polisyos.runtime.quality.generation_cycle import (
        CandidateSummary,
        GenerationSourcePreservationReceipt,
    )
    from polisyos.runtime.quality.generic_simulation_admission import (
        GenericCycleSimulationAdmissionOwner,
    )
    from polisyos.runtime.quality.joint_simulation_horizon import JointSimulationResult

SOURCE_SCHEMA = "policyos.runtime.generation_source_handoff.v1"
NATIVE_SOURCE_SCHEMA = "policyos.runtime.generation_source_handoff.v2"
NATIVE_REQUALIFIED_SOURCE_SCHEMA = "policyos.runtime.generation_source_handoff.v3"
SOURCE_KIND = "runtime.generation_source_handoff"
SOURCE_RULE = "policyos.runtime.generation_source_preservation.v1"
CREDAL_SOURCE_ATTEMPT_SCHEMA = "policyos.runtime.quality.candidate_credal_source_attempt.v1"
CREDAL_SOURCE_ATTEMPT_KIND = "runtime.quality.candidate_credal_source_attempt"
N4_CANDIDATE_PROPOSAL_SCHEMA = "policyos.runtime.quality.n4_candidate_proposal_record.v1"
N4_CANDIDATE_PROPOSAL_V2_SCHEMA = "policyos.runtime.quality.n4_candidate_proposal_record.v2"
N4_CANDIDATE_PROPOSAL_V3_SCHEMA = "policyos.runtime.quality.n4_candidate_proposal_record.v3"
N4_CANDIDATE_PROPOSAL_KIND = "runtime.quality.n4_candidate_proposal"
N4_CANDIDATE_PROPOSAL_LOCATOR_SCHEMA = "policyos.runtime.quality.n4_candidate_proposal_locator.v1"
N4_CANDIDATE_SCENARIO_SOURCE_LOCATOR_SCHEMA = (
    "policyos.runtime.quality.n4_candidate_scenario_source_locator.v1"
)
Identity = tuple[str, str, str]
ExecutionScope = Literal["production", "contract_testing"]
_SOURCE_CANON = canon.CanonSpec(forbid_floats=False, exclude_none=False)
_CANDIDATE_SIMULATION_INPUT_KIND = "runtime.quality.candidate_simulation_n5_input"
_CANDIDATE_SIMULATION_EXECUTION_KIND = "runtime.quality.candidate_simulation_execution"
_N4_CANDIDATE_SCENARIO_SOURCE_KIND = "runtime.quality.n4_candidate_scenario_source"
_N4_CANDIDATE_SCENARIO_SOURCE_SCHEMA = "policyos.runtime.quality.n4_candidate_scenario_source.v1"
_N4_CANDIDATE_SCENARIO_SOURCE_V2_SCHEMA = "policyos.runtime.quality.n4_candidate_scenario_source.v2"
_N4_CANDIDATE_SCENARIO_SOURCE_V3_SCHEMA = "policyos.runtime.quality.n4_candidate_scenario_source.v3"
_CANDIDATE_MODEL_DECLARATION_KIND = "runtime.quality.candidate_simulation_model_declaration"


@dataclass(frozen=True)
class _GenerationSourceReadExpectations:
    """Carry only caller-established scope for a previously persisted source."""

    expected_run_id: str
    expected_job_id: str
    expected_tenant_id: str
    expected_cell_id: str
    context_job_ref: ArtifactRef | None = None
    profile_ref: ArtifactRef | None = None
    n4_child_profile_family_ref: ArtifactRef | None = None


@dataclass(frozen=True)
class _CandidateSimulationV5RecordRead:
    """Carry verified V5 source facts only within the current owner read."""

    record: object
    result: JointSimulationResult | None
    input_record: CandidateSimulationN5InputV5
    source: N4CandidateScenarioSourceRecordV2 | N4CandidateScenarioSourceRecordV3


@dataclass(frozen=True)
class _CandidateSimulationV5NumericalRead:
    """Actual selected V5 facts reopened by the existing source/result owners."""

    execution: CandidateSimulationExecutionV5
    input_record: CandidateSimulationN5InputV5
    source: N4CandidateScenarioSourceRecordV2 | N4CandidateScenarioSourceRecordV3
    result: JointSimulationResult
    authority_blockers: tuple[str, ...]


class _GenerationSourceReadScopeError(ValueError):
    """The caller lacks retained expectations for one selected source view."""


def _validated_content_bound_record[ContentBoundModelT: BaseModel](
    model_type: type[ContentBoundModelT],
    payload: Mapping[str, object],
) -> ContentBoundModelT:
    """Hash the model's canonical JSON projection before content-bound validation."""

    draft = model_type.model_construct(
        **payload,
        content_hash="sha256:" + "0" * 64,
    )
    normalized_payload = draft.model_dump(
        mode="json",
        exclude={"content_hash"},
    )
    return model_type.model_validate(
        {
            **normalized_payload,
            "content_hash": gy_content_hash(normalized_payload),
        }
    )


def _source_write_options(*, input_refs: Sequence[InputRef] = ()) -> artifacts.ArtifactWriteOptions:
    return artifacts.ArtifactWriteOptions(
        kind=SOURCE_KIND,
        media_type="application/json",
        schema=artifacts.SchemaInfo(name=SOURCE_SCHEMA, version="1.0"),
        inputs=list(input_refs) if input_refs else None,
        producer=artifacts.ProducerInfo(component=__name__, version="1.0"),
        canon=artifacts.CanonInfo.from_spec(_SOURCE_CANON),
    )


def _candidate_simulation_write_options(
    *,
    kind: str,
    schema_name: str,
    schema_version: str,
    job_id: str,
    run_id: str,
    tenant_id: str,
    cell_id: str,
    source_ref: str,
    input_refs: Sequence[InputRef] = (),
) -> artifacts.ArtifactWriteOptions:
    """Bind purpose-specific candidate records to the existing job/tenant."""

    return artifacts.ArtifactWriteOptions(
        kind=kind,
        media_type="application/json",
        schema=artifacts.SchemaInfo(name=schema_name, version=schema_version),
        producer=artifacts.ProducerInfo(component=__name__, version="1.0"),
        canon=artifacts.CanonInfo.from_spec(_SOURCE_CANON),
        inputs=list(input_refs),
        tenant_context=ArtifactTenantContextInfo(tenant_id=tenant_id, cell_id=cell_id),
        same_input_closure=ArtifactSameInputClosureInfo(
            closure_id=f"candidate-simulation:{run_id}:{job_id}:{source_ref}",
            status="candidate_only",
            run_id=run_id,
            job_id=job_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        ),
    )


def _candidate_scenario_source_write_options(
    *,
    job_id: str,
    run_id: str,
    tenant_id: str,
    cell_id: str,
    context_job_ref: ArtifactRef,
    source_ref: str,
) -> artifacts.ArtifactWriteOptions:
    """Bind the proposal-only N4 source to its selected context-job view."""

    return artifacts.ArtifactWriteOptions(
        kind=_N4_CANDIDATE_SCENARIO_SOURCE_KIND,
        media_type="application/json",
        schema=artifacts.SchemaInfo(
            name=_N4_CANDIDATE_SCENARIO_SOURCE_SCHEMA,
            version="1.0",
        ),
        producer=artifacts.ProducerInfo(component=__name__, version="1.0"),
        canon=artifacts.CanonInfo.from_spec(_SOURCE_CANON),
        inputs=[
            input_ref_from_artifact_ref(
                context_job_ref,
                role="cycle_substrate_context_job",
            )
        ],
        tenant_context=ArtifactTenantContextInfo(tenant_id=tenant_id, cell_id=cell_id),
        same_input_closure=ArtifactSameInputClosureInfo(
            closure_id=f"candidate-scenario-source:{run_id}:{job_id}:{source_ref}",
            status="candidate_only",
            run_id=run_id,
            job_id=job_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        ),
    )


def _candidate_scenario_source_v2_write_options(
    *,
    source: N4CandidateScenarioSourceRecordV1,
    model_declaration_ref: ArtifactRef,
    ncm_ref: ArtifactRef,
) -> artifacts.ArtifactWriteOptions:
    """Bind V2 source to the context and exact selected model views."""
    return artifacts.ArtifactWriteOptions(
        kind=_N4_CANDIDATE_SCENARIO_SOURCE_KIND,
        media_type="application/json",
        schema=artifacts.SchemaInfo(
            name=_N4_CANDIDATE_SCENARIO_SOURCE_V2_SCHEMA,
            version="2.0",
        ),
        producer=artifacts.ProducerInfo(component=__name__, version="1.0"),
        canon=artifacts.CanonInfo.from_spec(_SOURCE_CANON),
        inputs=[
            input_ref_from_artifact_ref(
                source.context_job_ref,
                role="cycle_substrate_context_job",
            ),
            input_ref_from_artifact_ref(
                model_declaration_ref,
                role="candidate_model_declaration",
            ),
            input_ref_from_artifact_ref(ncm_ref, role="candidate_ncm_spec"),
        ],
        tenant_context=ArtifactTenantContextInfo(
            tenant_id=source.tenant_id,
            cell_id=source.cell_id,
        ),
        same_input_closure=ArtifactSameInputClosureInfo(
            closure_id=(
                f"candidate-scenario-source-v2:{source.run_id}:{source.job_id}:"
                f"{source.design_problem_ref}"
            ),
            status="candidate_only",
            run_id=source.run_id,
            job_id=source.job_id,
            tenant_id=source.tenant_id,
            cell_id=source.cell_id,
        ),
    )


def _candidate_scenario_source_v3_write_options(
    *,
    source: N4CandidateScenarioSourceRecordV2,
    source_ref: ArtifactRef,
    origin_source_ref: ArtifactRef | None,
) -> artifacts.ArtifactWriteOptions:
    """Bind V3 lineage to the selected V2 source and exact current views."""
    refs = [
        input_ref_from_artifact_ref(source_ref, role="n4_source_v2"),
        input_ref_from_artifact_ref(
            source.context_job_ref,
            role="cycle_substrate_context_job",
        ),
        input_ref_from_artifact_ref(
            source.model_declaration_ref,
            role="candidate_model_declaration",
        ),
        input_ref_from_artifact_ref(source.ncm_ref, role="candidate_ncm_spec"),
    ]
    if origin_source_ref is not None:
        refs.append(input_ref_from_artifact_ref(origin_source_ref, role="origin_n4_source_v3"))
    return artifacts.ArtifactWriteOptions(
        kind=_N4_CANDIDATE_SCENARIO_SOURCE_KIND,
        media_type="application/json",
        schema=artifacts.SchemaInfo(
            name=_N4_CANDIDATE_SCENARIO_SOURCE_V3_SCHEMA,
            version="3.0",
        ),
        producer=artifacts.ProducerInfo(component=__name__, version="1.0"),
        canon=artifacts.CanonInfo.from_spec(_SOURCE_CANON),
        inputs=refs,
        tenant_context=ArtifactTenantContextInfo(
            tenant_id=source.tenant_id,
            cell_id=source.cell_id,
        ),
        same_input_closure=ArtifactSameInputClosureInfo(
            closure_id=(
                f"candidate-scenario-source-v3:{source.run_id}:"
                f"{source.job_id}:{source_ref.artifact_id}"
            ),
            status="candidate_only",
            run_id=source.run_id,
            job_id=source.job_id,
            tenant_id=source.tenant_id,
            cell_id=source.cell_id,
        ),
    )


def _has_source_owner_profile(manifest: artifacts.ArtifactManifest) -> bool:
    return _has_owner_profile(manifest, _source_write_options())


def _n4_candidate_proposal_write_options() -> artifacts.ArtifactWriteOptions:
    return artifacts.ArtifactWriteOptions(
        kind=N4_CANDIDATE_PROPOSAL_KIND,
        media_type="application/json",
        schema=artifacts.SchemaInfo(name=N4_CANDIDATE_PROPOSAL_SCHEMA, version="1.0"),
        producer=artifacts.ProducerInfo(component=__name__, version="1.0"),
        canon=artifacts.CanonInfo.from_spec(_SOURCE_CANON),
    )


def _n4_candidate_proposal_v2_write_options() -> artifacts.ArtifactWriteOptions:
    return artifacts.ArtifactWriteOptions(
        kind=N4_CANDIDATE_PROPOSAL_KIND,
        media_type="application/json",
        schema=artifacts.SchemaInfo(name=N4_CANDIDATE_PROPOSAL_V2_SCHEMA, version="2.0"),
        producer=artifacts.ProducerInfo(component=__name__, version="1.0"),
        canon=artifacts.CanonInfo.from_spec(_SOURCE_CANON),
    )


def _n4_candidate_proposal_v3_write_options(
    record: N4CandidateProposalRecordV3,
) -> artifacts.ArtifactWriteOptions:
    selection_ref = problem_framing_selection_ref(record.problem)
    return artifacts.ArtifactWriteOptions(
        kind=N4_CANDIDATE_PROPOSAL_KIND,
        media_type="application/json",
        schema=artifacts.SchemaInfo(name=N4_CANDIDATE_PROPOSAL_V3_SCHEMA, version="3.0"),
        producer=artifacts.ProducerInfo(component=__name__, version="1.0"),
        inputs=(
            [artifacts.input_ref_from_artifact_ref(selection_ref, role="selected_problem_framing")]
            if selection_ref is not None
            else None
        ),
        canon=artifacts.CanonInfo.from_spec(_SOURCE_CANON),
        tenant_context=ArtifactTenantContextInfo(
            tenant_id=record.tenant_id,
            cell_id=record.cell_id,
        ),
        same_input_closure=ArtifactSameInputClosureInfo(
            closure_id=f"n4-candidate-proposal-v3:{record.run_id}:{record.job_id}",
            status="candidate_only",
            run_id=record.run_id,
            job_id=record.job_id,
            tenant_id=record.tenant_id,
            cell_id=record.cell_id,
            evidence_input_refs=(str(selection_ref.artifact_id),) if selection_ref else (),
        ),
    )


def _has_n4_candidate_proposal_owner_profile(
    manifest: artifacts.ArtifactManifest,
) -> bool:
    return _has_owner_profile(manifest, _n4_candidate_proposal_write_options())


def _has_n4_candidate_proposal_v2_owner_profile(
    manifest: artifacts.ArtifactManifest,
) -> bool:
    return _has_owner_profile(manifest, _n4_candidate_proposal_v2_write_options())


def _has_n4_candidate_proposal_v3_owner_profile(
    manifest: artifacts.ArtifactManifest,
    record: N4CandidateProposalRecordV3,
) -> bool:
    return _has_owner_profile(
        manifest,
        _n4_candidate_proposal_v3_write_options(record),
    )


def _has_owner_profile(
    manifest: artifacts.ArtifactManifest,
    options: artifacts.ArtifactWriteOptions,
) -> bool:
    actual = {
        field.alias or name: getattr(manifest, name)
        for name, field in type(manifest).model_fields.items()
    }
    # Compare the complete persistence profile, using Core's declared normalization.
    # Byte size, artifact identity and integrity remain Core verification's concern.
    for field in fields(options):
        expected = getattr(options, field.name)
        # Core's ManifestLifecycle persists absent collection options as empty lists.
        if field.name in {"inputs", "warnings"}:
            expected = list(expected or [])
        if field.name not in actual or actual[field.name] != expected:
            return False
    return True


def _ref_selects_manifest(ref: ArtifactRef, manifest: artifacts.ArtifactManifest) -> bool:
    """Check a typed default or explicit view against its selected manifest."""

    if ref.kind != manifest.kind or ref.media_type != manifest.media_type:
        return False
    return ref.manifest_profile_sha256 is None or (
        ref.manifest_profile_sha256 == artifacts.artifact_manifest_profile_sha256(manifest)
    )


@dataclass(frozen=True, slots=True)
class _GenerationSourceReadProvenance:
    """Typed, non-authoritative provenance for one exact selected Core read."""

    canon_read_status: CanonicalProfileStatus
    source_materialization: Literal["reader_materialized"]
    producer_attestation_status: Literal["not_established"]
    selected_artifact_id: str | None
    selected_manifest_profile_sha256: str | None

    def progress_projection(self) -> dict[str, str | None]:
        """Return the read facts for the durable served-job progress surface."""
        return {
            "canon_read_status": self.canon_read_status,
            "source_materialization": self.source_materialization,
            "producer_attestation_status": self.producer_attestation_status,
            "selected_artifact_id": self.selected_artifact_id,
            "selected_manifest_profile_sha256": self.selected_manifest_profile_sha256,
        }


@dataclass(frozen=True, slots=True)
class _GenerationSourceReadOutcome[T]:
    """Bind the typed value to every selected read used by its repository call."""

    value: T
    provenance: _GenerationSourceReadProvenance
    read_trace: tuple[_GenerationSourceReadProvenance, ...]

    def progress_projection(self) -> dict[str, object]:
        """Project the exact selected read chain without adding authority claims."""
        return {
            **self.provenance.progress_projection(),
            "read_trace": [item.progress_projection() for item in self.read_trace],
        }


_GENERATION_SOURCE_READ_TRACE: ContextVar[list[_GenerationSourceReadProvenance] | None] = (
    ContextVar("generation_source_read_trace", default=None)
)


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _mark_canonical_profile_read[T](
    record: T,
    profile_read: CanonicalProfileRead,
    selector: ArtifactRef | str,
) -> T:
    """Bind selected reader status to a returned model outside its persisted fields."""
    if not isinstance(record, BaseModel):
        raise TypeError("generation_source_read_result_requires_typed_model")
    if isinstance(selector, ArtifactRef):
        artifact_id = profile_read.selected_artifact_id or str(selector.artifact_id)
        profile_sha256 = (
            profile_read.selected_manifest_profile_sha256 or selector.manifest_profile_sha256
        )
    elif isinstance(selector, str):
        artifact_id = profile_read.selected_artifact_id or selector
        profile_sha256 = profile_read.selected_manifest_profile_sha256
    else:
        artifact_id = profile_read.selected_artifact_id
        profile_sha256 = profile_read.selected_manifest_profile_sha256
    provenance = _GenerationSourceReadProvenance(
        canon_read_status=profile_read.status,
        source_materialization="reader_materialized",
        producer_attestation_status="not_established",
        selected_artifact_id=artifact_id,
        selected_manifest_profile_sha256=profile_sha256,
    )
    # Pydantic's declared fields, equality identity, and canonical bytes stay unchanged.
    object.__setattr__(record, "_generation_source_read_provenance", provenance)
    trace = _GENERATION_SOURCE_READ_TRACE.get()
    if trace is not None:
        trace.append(provenance)
    return record


def _generation_source_read_result[T](
    record: T,
    read_trace: Sequence[_GenerationSourceReadProvenance] | None = None,
) -> _GenerationSourceReadOutcome[T] | None:
    """Expose a typed view of this read and its nested repository read chain."""
    provenance = getattr(record, "_generation_source_read_provenance", None)
    if not isinstance(provenance, _GenerationSourceReadProvenance):
        return None
    trace = tuple(read_trace) if read_trace is not None else (provenance,)
    if not trace or trace[-1] != provenance:
        return None
    return _GenerationSourceReadOutcome(
        value=record,
        provenance=provenance,
        read_trace=trace,
    )


class N4CandidateProposalRecord(_StrictModel):
    """Persist one tenant-bound N4 proposal with an explicit authority limitation."""

    schema_version: Literal["policyos.runtime.quality.n4_candidate_proposal_record.v1"] = (
        N4_CANDIDATE_PROPOSAL_SCHEMA
    )
    authority_purpose: Literal["candidate_proposal"] = "candidate_proposal"
    status: Literal["candidate_limited"] = "candidate_limited"
    execution_band: Literal["candidate"] = "candidate"
    stage: Literal["n4_proposal_only"] = "n4_proposal_only"
    limitation_code: Literal["cycle_substrate_context_unavailable"] = (
        "cycle_substrate_context_unavailable"
    )
    n5_status: Literal["not_run"] = "not_run"
    n8_status: Literal["not_run"] = "not_run"
    n9_status: Literal["not_run"] = "not_run"
    s8_status: Literal["not_run"] = "not_run"
    job_id: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    tenant_id: str = Field(min_length=1)
    cell_id: str = Field(min_length=1)
    request_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    design_problem_ref: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    problem: DesignProblem
    proposal: n4.N4CandidateProposalSource
    content_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _candidate_proposal_bindings(self) -> N4CandidateProposalRecord:
        payload = self.model_dump(mode="python", exclude={"content_hash"})
        if self.content_hash != _source_content_hash(payload):
            raise ValueError("n4_candidate_proposal_content_hash_mismatch")
        problem_ref = gy_content_hash(self.problem.model_dump(mode="json"))
        if self.design_problem_ref != problem_ref:
            raise ValueError("n4_candidate_proposal_problem_ref_mismatch")
        if self.proposal.design_problem_ref != problem_ref:
            raise ValueError("n4_candidate_proposal_source_problem_mismatch")
        expected_request_hash = (
            "sha256:"
            + hashlib.sha256(self.problem.nl_provenance.raw_request.encode("utf-8")).hexdigest()
        )
        if self.request_hash != expected_request_hash:
            raise ValueError("n4_candidate_proposal_request_binding_mismatch")
        if self.proposal.execution_band != self.execution_band:
            raise ValueError("n4_candidate_proposal_band_mismatch")
        if self.proposal.limitation_code != self.limitation_code:
            raise ValueError("n4_candidate_proposal_limitation_mismatch")
        if any(
            status != "not_run"
            for status in (
                self.n5_status,
                self.n8_status,
                self.n9_status,
                self.s8_status,
            )
        ):
            raise ValueError("n4_candidate_proposal_crossed_unrun_stage")
        return self


class N4CandidateProposalSimulationDisposition(_StrictModel):
    """Bind a simulate-only attempt to its unavailable cycle-context outcome."""

    execution_intent_band: Literal["simulate_only_attempt"] = "simulate_only_attempt"
    status: Literal["simulation_unavailable"] = "simulation_unavailable"
    reason_code: Literal["cycle_substrate_context_not_established"] = (
        "cycle_substrate_context_not_established"
    )


class N4CandidateProposalSimulationRecord(N4CandidateProposalRecord):
    """Versioned N4 proposal carrying a content-bound simulation disposition."""

    schema_version: Literal["policyos.runtime.quality.n4_candidate_proposal_record.v2"] = (
        N4_CANDIDATE_PROPOSAL_V2_SCHEMA
    )
    simulation_disposition: N4CandidateProposalSimulationDisposition


class N4CandidateProposalRecordV3(N4CandidateProposalRecord):
    """Current N4 proposal source with traced producer events and Core-run binding.

    Historical v1/v2 records remain readable as their original exact models.
    Current V3 events preserve both the DesignProblem compiler and N4 call sets
    so the normal Core-run agent reader can reconcile provider cost provenance.
    """

    schema_version: Literal["policyos.runtime.quality.n4_candidate_proposal_record.v3"] = (
        N4_CANDIDATE_PROPOSAL_V3_SCHEMA
    )
    nl_preflight_cost_events: tuple[AgentPipelineCostEvent, ...]
    n4_generation_cost_events: tuple[AgentPipelineCostEvent, ...]
    simulation_disposition: N4CandidateProposalSimulationDisposition | None = None
    core_run_id: str | None = Field(default=None, min_length=1)
    control_job_attempt: int | None = Field(default=None, ge=1)

    @property
    def producer_cost_events(self) -> tuple[AgentPipelineCostEvent, ...]:
        """Return the deduplicated event rows emitted by both N4 producer stages."""
        return (*self.nl_preflight_cost_events, *self.n4_generation_cost_events)

    @model_validator(mode="after")
    def _verify_v3_cost_events(self) -> N4CandidateProposalRecordV3:
        if (self.core_run_id is None) != (self.control_job_attempt is None):
            raise ValueError("n4_candidate_proposal_core_run_binding_incomplete")
        seen: dict[str, AgentPipelineCostEvent] = {}
        for event in self.producer_cost_events:
            previous = seen.get(event.event_id)
            if previous is not None:
                if previous != event:
                    raise ValueError("n4_candidate_proposal_cost_event_identity_conflict")
                raise ValueError("n4_candidate_proposal_cost_event_duplicate")
            seen[event.event_id] = event
        return self


class N4CandidateProposalLocator(_StrictModel):
    """Versioned job pointer retaining the Core CAS manifest-view selector."""

    schema_version: Literal["policyos.runtime.quality.n4_candidate_proposal_locator.v1"] = (
        N4_CANDIDATE_PROPOSAL_LOCATOR_SCHEMA
    )
    artifact_ref: artifacts.ArtifactRef

    @model_validator(mode="after")
    def _proposal_owner_view(self) -> N4CandidateProposalLocator:
        if (
            self.artifact_ref.kind != N4_CANDIDATE_PROPOSAL_KIND
            or self.artifact_ref.media_type != "application/json"
        ):
            raise ValueError("n4_candidate_proposal_locator_owner_profile_mismatch")
        return self


class N4CandidateScenarioSourceLocator(_StrictModel):
    """Versioned pointer to a configured-profile N4 scenario-source record."""

    schema_version: Literal["policyos.runtime.quality.n4_candidate_scenario_source_locator.v1"] = (
        N4_CANDIDATE_SCENARIO_SOURCE_LOCATOR_SCHEMA
    )
    artifact_ref: artifacts.ArtifactRef

    @model_validator(mode="after")
    def _scenario_source_owner_view(self) -> N4CandidateScenarioSourceLocator:
        if (
            self.artifact_ref.kind != _N4_CANDIDATE_SCENARIO_SOURCE_KIND
            or self.artifact_ref.media_type != "application/json"
        ):
            raise ValueError("n4_candidate_scenario_source_locator_owner_profile_mismatch")
        return self


def _assert_n4_candidate_problem_owner_context(
    problem: DesignProblem,
    *,
    job_id: str,
    run_id: str,
    tenant_id: str,
    cell_id: str,
) -> None:
    """Bind current N4 provenance to its served job owner, not nested claims."""
    source_context = problem.nl_provenance.source_context
    for reserved_carrier in ("runtime_identity", "candidate_context"):
        if reserved_carrier in source_context:
            raise ValueError("n4_candidate_proposal_runtime_identity_not_owner_bound")
    expected = {
        "tenant_id": tenant_id,
        "cell_id": cell_id,
        "job_id": job_id,
        "run_id": run_id,
    }
    for field_name, value in expected.items():
        if source_context.get(field_name) != value:
            label = field_name.removesuffix("_id")
            raise ValueError(f"n4_candidate_proposal_{label}_scope_binding_mismatch")


def _has_synthetic_source(value: object) -> bool:
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, BaseModel):
            pending.append(item.model_dump(mode="python"))
        elif isinstance(item, Mapping):
            if item.get("synthetic") is True:
                return True
            pending.extend(item.values())
        elif isinstance(item, (tuple, list)):
            pending.extend(item)
    return False


def _source_content_hash(payload: Mapping[str, Any]) -> str:
    return "sha256:" + hashlib.sha256(canon.to_canonical_bytes(payload, _SOURCE_CANON)).hexdigest()


def _canonical_model_content_hash(value: BaseModel) -> str:
    """Hash a complete model using the source repository canonical options."""
    return _source_content_hash(value.model_dump(mode="python"))


@dataclass(frozen=True)
class _ReplayReadContext:
    """Give one checked handoff access to its own page reader, outside persisted data."""

    reader: artifacts.VerifiableArtifactReader
    require_owner: Callable[[GenerationSourceHandoff], None] | None = None


def _replay_pages(payload: Mapping[str, Any] | None) -> CredalReplayPages | None:
    """Dispatch the nested replay schema independently of native graph versions."""
    if payload is None or "replay_schema" not in payload:
        return None
    from polisyos.runtime.quality.credal_replay import CredalReplayPages

    return CredalReplayPages.from_payload(payload)


def _organ_source_payload(
    organ: n4.DesignGenerationOrganRun, *, replay: dict[str, Any] | None
) -> dict[str, Any]:
    payload = {
        "generation_result": organ.result,
        "trinity_bundle": organ.trinity_bundle,
        "cycle_substrate_context": organ.cycle_substrate_context,
        "credal_reference_payload": replay,
        "candidate_sources": organ.candidate_sources,
    }
    if organ.selected_program_graph_linkage is not None:
        payload["selected_program_graph_linkage"] = organ.selected_program_graph_linkage.model_dump(
            mode="python"
        )
    if organ.native_retained_candidate_origin is not None:
        payload["native_retained_candidate_origin"] = (
            organ.native_retained_candidate_origin.model_dump(mode="python")
        )
    return payload


def _writer_projection_preserves_grounding(
    *,
    source: n4.GenerationCandidateSource,
    reference: CredalReference,
    proposal: Mapping[str, Any],
) -> bool:
    """Require the real relation owner to reproduce the entire emitted certificate."""
    from polisyos.runtime.quality.grounding_relation import GroundingRelationEngine

    owner = GroundingRelationEngine(reference)
    original = owner.certificate_for(source.proposal, proposal_id=source.proposal_id)
    projected = owner.certificate_for(proposal, proposal_id=source.proposal_id)
    return original == projected == source.grounding_relation_certificate


def generation_source_synthetic(
    source: object,
    *,
    problem: DesignProblem,
    execution_scope: ExecutionScope,
) -> Literal[True] | None:
    """Aggregate the whole retained source; absence never becomes a false assertion."""
    if execution_scope == "contract_testing":
        return True
    if isinstance(source, n4.DesignGenerationOrganRun):
        # This preflight has no persistence authority. Inspect one edge at a
        # time without constructing the historical inline replay just to find
        # an ancestry marker.
        reference = source.credal_reference
        if reference is not None and (
            _has_synthetic_source(reference.data_forge_catalog_source_profile)
            or _has_synthetic_source(reference.component_versions)
            or any(
                _has_synthetic_source(edge.to_payload())
                for edge in reference.essential_edges.values()
            )
        ):
            return True
        payload = _organ_source_payload(source, replay=None)
    elif isinstance(source, n4.GenerationUnderAResult):
        payload = source.model_dump(mode="python")
    else:
        return None
    return (
        True
        if _has_synthetic_source(
            {
                "problem": problem.model_dump(mode="python"),
                "source": payload,
            }
        )
        else None
    )


class GenerationSourceHandoff(_StrictModel):
    """One immutable, source-bound N4 organ result, never an authority receipt."""

    schema_version: Literal[
        "policyos.runtime.generation_source_handoff.v1",
        "policyos.runtime.generation_source_handoff.v2",
        "policyos.runtime.generation_source_handoff.v3",
    ] = SOURCE_SCHEMA
    authority_purpose: Literal["candidate_source_custody"] = "candidate_source_custody"
    synthetic: bool | None
    execution_scope: ExecutionScope
    run_id: str = Field(min_length=1)
    cycle_index: int = Field(ge=0)
    problem: DesignProblem
    generation_result: n4.GenerationUnderAResult
    trinity_bundle: TrinityBundle | None
    cycle_substrate_context: CycleSubstrateContext | None
    credal_reference_payload: dict[str, Any] | None
    _replay_context: _ReplayReadContext | None = PrivateAttr(default=None)
    candidate_sources: tuple[n4.GenerationCandidateSource, ...]
    selected_program_graph_linkage: n4.N4SelectedProgramGraphLinkage | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    native_retained_candidate_origin: n4.NativeRetainedCandidateOrigin | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    content_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _validate_source_bindings(self, info: ValidationInfo) -> GenerationSourceHandoff:
        payload = self.model_dump(
            mode="python",
            exclude={"content_hash", "selected_program_graph_linkage"},
        )
        if self.selected_program_graph_linkage is not None:
            payload["selected_program_graph_linkage"] = (
                self.selected_program_graph_linkage.model_dump(mode="python")
            )
        if self.content_hash != _source_content_hash(payload):
            raise ValueError("generation_source_content_hash_mismatch")
        native = type(self.selected_program_graph_linkage) is n4.N4SelectedProgramGraphLinkageV2
        if native != (
            self.schema_version in (NATIVE_SOURCE_SCHEMA, NATIVE_REQUALIFIED_SOURCE_SCHEMA)
        ):
            raise ValueError("generation_source_native_linkage_version_mismatch")
        retained = self.native_retained_candidate_origin
        if (retained is not None) != (self.schema_version == NATIVE_REQUALIFIED_SOURCE_SCHEMA):
            raise ValueError("generation_source_retained_origin_version_mismatch")
        if retained is not None:
            linkage = self.selected_program_graph_linkage
            if (
                type(linkage) is not n4.N4SelectedProgramGraphLinkageV2
                or retained.original_generic_input_ref != linkage.original_generic_input_ref
                or retained.native_world_checkpoint_ref != linkage.native_world_checkpoint_ref
                or self.generation_result.llm_calls
                or self.generation_result.status != "generated"
                or len(self.generation_result.candidates) != 1
                or len(self.generation_result.grounding_dispositions) != 1
                or self.generation_result.grounding_dispositions[0].disposition != "shadow_bound"
            ):
                raise ValueError("generation_source_retained_origin_binding_mismatch")
            if (
                retained.original_execution_scope == "contract_testing"
                and self.execution_scope != "contract_testing"
            ):
                raise ValueError("generation_source_retained_scope_elevation_refused")
            n4._require_one_native_retained_candidate(
                self.generation_result.candidates,
                self.generation_result.grounding_dispositions,
                candidate_sources=self.candidate_sources,
                bundle=self.trinity_bundle,
            )
            if self.candidate_sources[0].native_retained_grounding_trace is None:
                raise ValueError("native_retained_candidate_grounding_trace_missing")
        if native and (
            self.cycle_substrate_context is None
            or self.selected_program_graph_linkage.context_content_hash
            != self.cycle_substrate_context.content_hash
        ):
            raise ValueError("generation_source_native_context_binding_mismatch")
        source_payload = {key: value for key, value in payload.items() if key != "synthetic"}
        expected_synthetic = (
            True
            if self.execution_scope == "contract_testing" or _has_synthetic_source(source_payload)
            else None
        )
        if self.synthetic is not expected_synthetic:
            raise ValueError("generation_source_synthetic_ancestry_lost")
        problem_ref = gy_content_hash(self.problem.model_dump(mode="json"))
        if self.generation_result.design_problem_ref != problem_ref:
            raise ValueError("generation_source_problem_mismatch")
        if (
            self.selected_program_graph_linkage is not None
            and self.selected_program_graph_linkage.profile_selection_ref
            != cycle_job_profile_selection_ref(self.problem)
        ):
            raise ValueError("generation_source_selected_program_graph_selection_mismatch")
        context = self.cycle_substrate_context
        if context is not None:
            context = revalidate_cycle_substrate_context(context)
            if context.design_problem_ref != problem_ref:
                raise ValueError("generation_source_substrate_problem_mismatch")
        if type(info.context) is _ReplayReadContext and info.context.require_owner is not None:
            info.context.require_owner(self)
        if _replay_pages(self.credal_reference_payload) is not None:
            if type(info.context) is not _ReplayReadContext:
                raise ValueError("generation_source_page_reader_missing")
            self._replay_context = _ReplayReadContext(info.context.reader)
        reference = self.reference()
        if (
            reference is not None
            and context is not None
            and reference.component_versions.get("WMR") != context.world_model_record.content_hash
        ):
            raise ValueError("generation_source_reference_world_mismatch")
        if reference is not None:
            from polisyos.runtime.quality.credal_reference import (
                credal_reference_l2_source_profile,
            )

            selected_l2_profile = credal_reference_l2_source_profile(reference)
            if (
                selected_l2_profile is not None
                and context is not None
                and (
                    selected_l2_profile.world_model_record_content_hash
                    != context.world_model_record.content_hash
                    or selected_l2_profile.skg_causal_prior_ref
                    != context.world_model_record.skg_causal_prior_ref
                    or selected_l2_profile.authority_band != "candidate"
                    or selected_l2_profile.source_snapshot_authenticity != "not_established"
                    or selected_l2_profile.currentness_status != "not_established"
                )
            ):
                raise ValueError("generation_source_selected_l2_profile_wmr_mismatch")
        if (
            self.generation_result.status == "generated"
            and self.generation_result.diversity_report.action_basis is not None
        ):
            # Unbound proposals also contribute to search coverage. Reconcile
            # their complete ordered source before the no-candidate return.
            if self.trinity_bundle is None:
                raise ValueError("generation_source_diversity_bundle_missing")
            actions = self.trinity_bundle.policy_spec.interventions
            dispositions = self.generation_result.grounding_dispositions
            if len(actions) != len(dispositions) or any(
                gy_content_hash(action.model_dump(mode="json")) != item.raw_candidate_hash
                for action, item in zip(actions, dispositions, strict=True)
            ):
                raise ValueError("generation_source_diversity_action_mismatch")
        candidates = self.generation_result.candidates
        candidate_ids = [candidate.candidate_id for candidate in candidates]
        source_ids = [source.candidate_id for source in self.candidate_sources]
        if (
            len(candidate_ids) != len(set(candidate_ids))
            or len(source_ids) != len(set(source_ids))
            or set(candidate_ids) != set(source_ids)
        ):
            raise ValueError("generation_source_complete_membership_mismatch")
        if not candidates:
            return self
        bundle = self.trinity_bundle
        if bundle is None or context is None or reference is None:
            raise ValueError("generation_source_owner_input_missing")
        interventions = {item.intervention_id: item for item in bundle.policy_spec.interventions}
        if len(interventions) != len(bundle.policy_spec.interventions):
            raise ValueError("generation_source_intervention_identity_ambiguous")
        sources = {source.candidate_id: source for source in self.candidate_sources}
        bundle_ref = gy_content_hash(bundle.model_dump(mode="json"))
        policy_ref = gy_content_hash(bundle.policy_spec.model_dump(mode="json"))
        for candidate in candidates:
            source = sources[candidate.candidate_id]
            intervention = interventions.get(source.intervention_id)
            if intervention is None:
                raise ValueError("generation_source_intervention_missing")
            expected_proposal = n4._grounding_proposal_for_intervention(
                intervention, design_problem=self.problem, bundle_ref=bundle_ref
            )
            if (
                source.proposal != expected_proposal
                or source.proposal_id != expected_proposal["proposal_id"]
            ):
                raise ValueError("generation_source_proposal_mismatch")
            cg1, cg2 = (
                source.grounding_relation_certificate,
                source.grounding_decision_certificate,
            )
            if cg2.cg1_content_hash != cg1.content_hash or cg1.proposal_id != source.proposal_id:
                raise ValueError("generation_source_certificate_binding_mismatch")
            if reference is not None and (
                cg2.reference_hash != reference.reference_hash
                or cg2.reference_epoch != reference.reference_epoch
            ):
                raise ValueError("generation_source_certificate_reference_mismatch")
            provenance = candidate.provenance
            linked_intervention = None
            if self.selected_program_graph_linkage is not None:
                if (
                    self.selected_program_graph_linkage.profile_selection_ref
                    != cycle_job_profile_selection_ref(self.problem)
                    or self.selected_program_graph_linkage.content_hash
                    not in candidate.atom.provenance_refs
                ):
                    raise ValueError("generation_source_selected_program_graph_linkage_mismatch")
                selected_link = candidate.atom.to_trinity_intervention_spec()
                from polisyos.ir import LinkedIntervention

                schedule_start, schedule_end = n4._schedule_bounds(selected_link.schedule)
                linked_intervention = LinkedIntervention(
                    intervention_id=candidate.atom.intervention_id,
                    mechanism_id=candidate.atom.operator_kind.trinity_kind,
                    reads_slots=list(candidate.atom.read_slots),
                    writes_slots=list(candidate.atom.target_world_slots),
                    schedule_start=schedule_start,
                    schedule_end=schedule_end,
                )
            recomputed = n4._shadow_candidate_from_grounding(
                design_problem=self.problem,
                design_problem_ref=problem_ref,
                intervention=intervention,
                model_id=provenance.model_id,
                draft_path=provenance.draft_generator_path,
                formalizer_path=provenance.formalizer_generator_path,
                critic_path=provenance.critic_generator_path,
                critique_verdict=candidate.critique_verdict,
                bundle_ref=bundle_ref,
                policy_spec_ref=policy_ref,
                prompt_hashes=provenance.prompt_hashes,
                raw_responses=provenance.raw_llm_responses,
                cg1=cg1,
                cg2=cg2,
                resolved_world_model_record_ref=context.world_model_record.world_model_record_id,
                world_record=context.world_model_record,
                linked_intervention=linked_intervention,
                selected_program_graph_linkage=self.selected_program_graph_linkage,
            )
            if recomputed.model_dump(mode="json") != candidate.model_dump(mode="json"):
                raise ValueError("generation_source_original_candidate_mismatch")
        return self

    def reference(self) -> CredalReference | None:
        """Reuse the N9 full-reference replay owner, including every edge/hash check."""
        if self.credal_reference_payload is None:
            return None
        pages = _replay_pages(self.credal_reference_payload)
        if pages is not None:
            if self._replay_context is None:
                raise ValueError("generation_source_page_reader_missing")
            return pages.to_reference(self._replay_context.reader)
        from polisyos.runtime.quality.promotion_sequence import (
            _CredalReferenceReplayRecord,
        )

        return _CredalReferenceReplayRecord.model_validate(
            self.credal_reference_payload
        ).to_reference()

    def source_identity_hash(self) -> str:
        """Keep the historical logical identity independent of physical page breaks."""
        payload = self.model_dump(mode="python", exclude={"cycle_index", "content_hash"})
        if _replay_pages(self.credal_reference_payload) is None:
            return _source_content_hash(payload)
        reference = self.reference()
        if reference is None:
            raise ValueError("generation_source_replay_reference_missing")
        return _paged_source_identity_hash(payload, reference)

    def identities(self) -> tuple[Identity, ...]:
        """Enumerate the actual typed candidate denominator in this source artifact."""
        return tuple(
            (
                self.generation_result.design_problem_ref,
                item.candidate_id,
                item.atom.content_hash,
            )
            for item in self.generation_result.candidates
        )


def _paged_source_identity_hash(payload: dict[str, Any], reference: CredalReference) -> str:
    """Hash the exact inline representation while retaining at most one replay edge."""
    from polisyos.runtime.quality.promotion_sequence import (
        _CredalEdgeReplayRecord,
        _CredalReferenceReplayRecord,
    )

    # Use the historical serializer for the metadata, including omitted
    # fields in older epochs. Locate the controlled array by varying only
    # its length, so identical data elsewhere cannot capture the insertion.
    header = _CredalReferenceReplayRecord(
        schema_version=reference.schema_version,
        reference_epoch=reference.reference_epoch,
        reference_hash=reference.reference_hash,
        as_of=reference.as_of,
        component_versions=dict(reference.component_versions),
        essential_edges=(),
        data_forge_catalog_source_profile=reference.data_forge_catalog_source_profile,
    ).model_dump(mode="python")
    payload["credal_reference_payload"] = header
    empty = canon.to_canonical_bytes(payload, _SOURCE_CANON)
    header["essential_edges"] = (True,)
    probe = canon.to_canonical_bytes(payload, _SOURCE_CANON)
    start = next((i for i, (a, b) in enumerate(zip(empty, probe, strict=False)) if a != b), -1)
    if (
        start < 1
        or empty[start - 1 : start + 1] != b"[]"
        or empty[:start] + b"true" + empty[start:] != probe
    ):
        raise ValueError("generation_source_noncanonical_edge_array")
    digest = hashlib.sha256(empty[:start])
    for ordinal, edge in enumerate(reference.iter_edges_sorted(order_by="content_hash")):
        if ordinal:
            digest.update(b",")
        item = _CredalEdgeReplayRecord.from_edge(edge).model_dump(mode="python")
        digest.update(canon.to_canonical_bytes(item, _SOURCE_CANON))
    digest.update(empty[start:])
    return "sha256:" + digest.hexdigest()


def _handoff_write_options(
    artifact: GenerationSourceHandoff,
    *,
    job_id: str | None,
    run_id: str,
    tenant_id: str | None,
    cell_id: str | None,
    context_job_ref: ArtifactRef | None,
    profile_ref: ArtifactRef | None,
    n4_child_profile_family_ref: ArtifactRef | None,
) -> artifacts.ArtifactWriteOptions:
    """Reconcile every declared parent edge before reopening a child page."""
    generic_source_inputs: tuple[InputRef, ...] = ()
    if context_job_ref is not None and profile_ref is not None:
        generic_source_inputs = (
            input_ref_from_artifact_ref(
                context_job_ref,
                role="cycle_substrate_context_job",
            ),
            input_ref_from_artifact_ref(
                profile_ref,
                role="generic_cycle_simulation_profile",
            ),
        )
        if n4_child_profile_family_ref is not None:
            generic_source_inputs += (
                input_ref_from_artifact_ref(
                    n4_child_profile_family_ref,
                    role="n4_child_profile_family",
                ),
            )
    generic_source_inputs += _native_generation_source_inputs(
        artifact,
        context_job_ref=context_job_ref,
        profile_ref=profile_ref,
        n4_child_profile_family_ref=n4_child_profile_family_ref,
    )
    pages = _replay_pages(artifact.credal_reference_payload)
    if pages is not None:
        generic_source_inputs += pages.input_refs()
    if job_id is None:
        return _source_write_options(input_refs=generic_source_inputs)
    else:
        if tenant_id is None or cell_id is None:
            raise ValueError("generation_source_job_scope_incomplete")
        return _candidate_simulation_write_options(
            kind=SOURCE_KIND,
            schema_name=artifact.schema_version,
            schema_version=(
                "3.0"
                if artifact.schema_version == NATIVE_REQUALIFIED_SOURCE_SCHEMA
                else "2.0"
                if artifact.schema_version == NATIVE_SOURCE_SCHEMA
                else "1.0"
            ),
            job_id=job_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            source_ref=artifact.content_hash,
            input_refs=generic_source_inputs,
        )


def _native_generation_source_inputs(
    source: GenerationSourceHandoff,
    *,
    context_job_ref: ArtifactRef | None,
    profile_ref: ArtifactRef | None,
    n4_child_profile_family_ref: ArtifactRef | None,
) -> tuple[InputRef, ...]:
    """Bind Native-only source edges without changing the historical V1 profile."""
    linkage = source.selected_program_graph_linkage
    if type(linkage) is not n4.N4SelectedProgramGraphLinkageV2:
        return ()
    if (
        type(context_job_ref) is not ArtifactRef
        or type(profile_ref) is not ArtifactRef
        or artifact_ref_identity_key(context_job_ref)
        != artifact_ref_identity_key(linkage.context_job_ref)
        or artifact_ref_identity_key(profile_ref) != artifact_ref_identity_key(linkage.profile_ref)
        or n4_child_profile_family_ref is not None
    ):
        raise ValueError("generation_source_native_owner_inputs_mismatch")
    inputs = (
        input_ref_from_artifact_ref(
            linkage.native_world_checkpoint_ref, role="native_world_checkpoint"
        ),
        input_ref_from_artifact_ref(
            linkage.original_generic_input_ref, role="original_generic_input"
        ),
    )
    retained = source.native_retained_candidate_origin
    if retained is not None:
        inputs += (
            input_ref_from_artifact_ref(
                retained.original_generation_source_ref, role="retained_generation_source"
            ),
            input_ref_from_artifact_ref(
                retained.model_input_use_phase_ref, role="model_input_use_phase"
            ),
            input_ref_from_artifact_ref(
                retained.model_input_successor_selection_ref,
                role="model_input_successor_selection",
            ),
        )
    return inputs


class CandidateCredalSourceAttemptV1(_StrictModel):
    """A contract-testing record that N4 did not establish a candidate K_ref source."""

    schema_version: Literal["policyos.runtime.quality.candidate_credal_source_attempt.v1"] = (
        CREDAL_SOURCE_ATTEMPT_SCHEMA
    )
    authority_purpose: Literal["cycle_input_candidate_only"] = "cycle_input_candidate_only"
    execution_scope: Literal["contract_testing"] = "contract_testing"
    status: Literal["not_established"] = "not_established"
    currentness_status: Literal["not_established"] = "not_established"
    publication_authority: Literal[False] = False
    limitation_code: Literal["candidate_source_authority_not_established"] = (
        "candidate_source_authority_not_established"
    )
    job_id: str = Field(min_length=1, strict=True)
    run_id: str = Field(min_length=1, strict=True)
    source_run_id: str = Field(min_length=1, strict=True)
    tenant_id: str = Field(min_length=1, strict=True)
    cell_id: str = Field(min_length=1, strict=True)
    design_problem_ref: str = Field(pattern=r"^sha256:[0-9a-f]{64}$", strict=True)
    n4_source_ref: ArtifactRef
    n4_source_content_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$", strict=True)
    n4_status: Literal["generation_unavailable", "preflight_rejected"]
    context_job_ref: ArtifactRef
    profile_ref: ArtifactRef
    profile_id: str = Field(min_length=1, strict=True)
    profile_selection_ref: str = Field(pattern=r"^sha256:[0-9a-f]{64}$", strict=True)
    n4_child_profile_family_ref: ArtifactRef | None
    credal_reference_ref: None = None
    content_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$", strict=True)

    @model_validator(mode="after")
    def _verify_candidate_only_source_binding(self) -> CandidateCredalSourceAttemptV1:
        payload = self.model_dump(mode="python", exclude={"content_hash"})
        if self.content_hash != _source_content_hash(payload):
            raise ValueError("candidate_credal_source_attempt_content_hash_mismatch")
        if (
            type(self.n4_source_ref) is not ArtifactRef
            or self.n4_source_ref.kind != SOURCE_KIND
            or self.n4_source_ref.media_type != "application/json"
            or type(self.context_job_ref) is not ArtifactRef
            or self.context_job_ref.kind != "runtime.quality.cycle_substrate_context_job"
            or self.context_job_ref.media_type != "application/json"
            or type(self.profile_ref) is not ArtifactRef
            or self.profile_ref.kind != "runtime.quality.generic_cycle_simulation_profile"
            or self.profile_ref.media_type != "application/json"
            or (
                self.n4_child_profile_family_ref is not None
                and (
                    type(self.n4_child_profile_family_ref) is not ArtifactRef
                    or self.n4_child_profile_family_ref.kind
                    != "runtime.quality.generic_cycle_simulation_child_profile_family"
                    or self.n4_child_profile_family_ref.media_type != "application/json"
                )
            )
            or self.credal_reference_ref is not None
        ):
            raise ValueError("candidate_credal_source_attempt_reference_invalid")
        return self


def _require_unavailable_candidate_credal_source(
    source: GenerationSourceHandoff,
    *,
    problem: DesignProblem,
    context: CycleSubstrateContext,
) -> None:
    """Require an actual terminal N4 source with no K_ref or candidate payload."""
    result = source.generation_result
    if (
        source.execution_scope != "contract_testing"
        or source.synthetic is not True
        or _canonical_model_content_hash(source.problem) != _canonical_model_content_hash(problem)
        or source.cycle_substrate_context is None
        or _canonical_model_content_hash(source.cycle_substrate_context)
        != _canonical_model_content_hash(context)
        or result.status not in {"generation_unavailable", "preflight_rejected"}
        or result.candidates
        or result.grounding_dispositions
        or source.candidate_sources
        or source.credal_reference_payload is not None
        or source.reference() is not None
    ):
        raise ValueError("candidate_credal_source_attempt_source_not_terminal_or_absent")


class N4CandidateScenarioSourceRecordV1(_StrictModel):
    """Versioned proposal source for a profile-limited N5 candidate scenario.

    This record is not a normal CGF generation handoff. It retains the exact
    proposal and candidate atom, while explicitly excluding K_ref confidence
    and all grounding/authority claims.
    """

    schema_version: Literal["policyos.runtime.quality.n4_candidate_scenario_source.v1"] = (
        _N4_CANDIDATE_SCENARIO_SOURCE_SCHEMA
    )
    authority_purpose: Literal["candidate_scenario_n5_only"] = "candidate_scenario_n5_only"
    status: Literal["candidate_unverified", "candidate_limited"] = "candidate_limited"
    n5_status: Literal["not_run"] = "not_run"
    n8_status: Literal["not_run"] = "not_run"
    n9_status: Literal["not_admitted"] = "not_admitted"
    s8_status: Literal["blocked"] = "blocked"
    job_id: str = Field(..., min_length=1, strict=True)
    run_id: str = Field(..., min_length=1, strict=True)
    tenant_id: str = Field(..., min_length=1, strict=True)
    cell_id: str = Field(..., min_length=1, strict=True)
    design_problem_ref: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$", strict=True)
    cycle_problem_ref: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$", strict=True)
    problem: DesignProblem
    proposal: n4.N4CandidateProposalSource
    candidate: n4.N4CandidateScenarioProposalCandidate | None = None
    profile: CandidateSimulationScenarioProfile
    profile_config_ref: str = Field(..., min_length=1, strict=True)
    candidate_limitation_code: (
        Literal[
            "candidate_scenario_profile_action_not_matched",
            "candidate_scenario_worker_lease_not_current",
            "candidate_scenario_proposal_atom_not_established",
        ]
        | None
    ) = None
    context_job_ref: ArtifactRef
    context_hash: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$", strict=True)
    world_model_record_hash: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$", strict=True)
    k_ref_limitation_code: Literal[
        "candidate_scenario_l2_not_consumed",
        "historical_l2_confidence_withheld",
        "full_credal_reference_not_established",
        "full_credal_reference_not_consumed",
    ]
    l2_confidence_vintage: ConfidenceLayerVintage | None = None
    credal_reference_payload: Literal[None] = None
    l2_confidence_forwarded: Literal[False] = False
    content_hash: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$", strict=True)

    @model_validator(mode="after")
    def _verify_proposal_source_bindings(self) -> N4CandidateScenarioSourceRecordV1:
        from polisyos.runtime.quality.cycle_substrate import (
            cycle_job_design_problem_ref,
            cycle_job_profile_selection_ref,
        )

        if type(self.profile) is not CandidateSimulationScenarioProfile:
            raise ValueError("n4_candidate_scenario_profile_untyped")
        if self.context_job_ref.kind != "runtime.quality.cycle_substrate_context_job":
            raise ValueError("n4_candidate_scenario_context_job_kind_mismatch")
        if self.context_job_ref.media_type != "application/json":
            raise ValueError("n4_candidate_scenario_context_job_media_mismatch")
        if self.profile_config_ref != candidate_simulation_profile_ref(self.profile):
            raise ValueError("n4_candidate_scenario_profile_ref_mismatch")
        if (
            self.design_problem_ref != gy_content_hash(self.problem.model_dump(mode="json"))
            or self.proposal.design_problem_ref != self.design_problem_ref
            or self.cycle_problem_ref != cycle_job_design_problem_ref(self.problem)
            or self.profile.profile_selection_ref != cycle_job_profile_selection_ref(self.problem)
        ):
            raise ValueError("n4_candidate_scenario_problem_binding_mismatch")
        if self.candidate is None:
            if self.status != "candidate_limited" or self.candidate_limitation_code is None:
                raise ValueError("n4_candidate_scenario_candidate_missing")
        else:
            interventions = tuple(
                item
                for item in self.proposal.trinity_bundle.policy_spec.interventions
                if item.intervention_id == self.candidate.intervention_id
            )
            if (
                len(interventions) != 1
                or self.candidate.atom.problem_frame_ref != self.design_problem_ref
            ):
                raise ValueError("n4_candidate_scenario_proposal_membership_mismatch")
            if (
                self.candidate.atom.intervention_id != interventions[0].intervention_id
                or self.candidate.atom.operator_kind.trinity_kind != interventions[0].kind
                or self.candidate.atom.direct_effect_bundle.params != interventions[0].params
                or self.candidate.atom.target_world_slots != (self.profile.rule.target_world_slot,)
                or self.candidate.atom.causal_do_expr.write_variables
                != (self.profile.rule.target_world_slot,)
                or self.status != "candidate_unverified"
                or self.candidate_limitation_code is not None
            ):
                raise ValueError("n4_candidate_scenario_atom_proposal_binding_mismatch")
            if self.candidate.atom.status != "candidate_unverified":
                raise ValueError("n4_candidate_scenario_atom_not_candidate")
        if self.l2_confidence_vintage is not None:
            if type(self.l2_confidence_vintage) is not ConfidenceLayerVintage:
                raise ValueError("n4_candidate_scenario_l2_vintage_untyped")
            owner_vintage = confidence_layer_vintage_for_snapshot_digest(
                self.l2_confidence_vintage.snapshot_sha256
            )
            if (
                self.k_ref_limitation_code != "historical_l2_confidence_withheld"
                or owner_vintage != self.l2_confidence_vintage
            ):
                raise ValueError("n4_candidate_scenario_l2_vintage_mismatch")
        elif self.k_ref_limitation_code == "historical_l2_confidence_withheld":
            raise ValueError("n4_candidate_scenario_l2_vintage_missing")
        if self.l2_confidence_forwarded or self.credal_reference_payload is not None:
            raise ValueError("n4_candidate_scenario_l2_confidence_forwarded")
        if self.content_hash != _source_content_hash(
            self.model_dump(mode="python", exclude={"content_hash"})
        ):
            raise ValueError("n4_candidate_scenario_source_content_hash_mismatch")
        return self


class N4CandidateScenarioSourceRecordV2(_StrictModel):
    """Versioned selected-view extension around unchanged historical source V1."""

    schema_version: Literal["policyos.runtime.quality.n4_candidate_scenario_source.v2"] = (
        _N4_CANDIDATE_SCENARIO_SOURCE_V2_SCHEMA
    )
    source_record: N4CandidateScenarioSourceRecordV1
    model_declaration: CandidateSimulationSyntheticModelDeclarationV1
    model_declaration_ref: ArtifactRef
    ncm_ref: ArtifactRef
    world_model_record_id: str = Field(..., min_length=1, strict=True)
    content_hash: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$", strict=True)

    @model_validator(mode="after")
    def _verify_v2_bindings(self) -> N4CandidateScenarioSourceRecordV2:
        source = self.source_record
        declaration = self.model_declaration
        if (
            source.profile_config_ref != declaration.profile_config_ref
            or source.profile.content_hash != declaration.profile_content_hash
            or source.profile.profile_selection_ref != declaration.profile_selection_ref
            or source.profile.rule.target_world_slot != declaration.target_world_slot
            or source.profile.rule.unit_id != declaration.target_unit_id
            or source.profile.n5.baseline_state.get(declaration.target_world_slot)
            != declaration.target_baseline
            or source.profile.n5.baseline_state.get(declaration.outcome_variable)
            != declaration.outcome_baseline
            or self.model_declaration_ref.kind != _CANDIDATE_MODEL_DECLARATION_KIND
            or self.model_declaration_ref.media_type != "application/json"
            or self.ncm_ref.kind != "ir.ncm_spec"
            or self.ncm_ref.media_type != "application/json"
            or not self.world_model_record_id
        ):
            raise ValueError("n4_candidate_scenario_v2_model_binding_mismatch")
        if self.content_hash != _source_content_hash(
            self.model_dump(mode="python", exclude={"content_hash"})
        ):
            raise ValueError("n4_candidate_scenario_v2_content_hash_mismatch")
        return self

    @property
    def status(self) -> str:
        return self.source_record.status

    @property
    def authority_purpose(self) -> Literal["candidate_scenario_n5_only"]:
        return self.source_record.authority_purpose

    @property
    def n5_status(self) -> Literal["not_run"]:
        return self.source_record.n5_status

    @property
    def n8_status(self) -> Literal["not_run"]:
        return self.source_record.n8_status

    @property
    def n9_status(self) -> Literal["not_admitted"]:
        return self.source_record.n9_status

    @property
    def s8_status(self) -> Literal["blocked"]:
        return self.source_record.s8_status

    @property
    def job_id(self) -> str:
        return self.source_record.job_id

    @property
    def run_id(self) -> str:
        return self.source_record.run_id

    @property
    def tenant_id(self) -> str:
        return self.source_record.tenant_id

    @property
    def cell_id(self) -> str:
        return self.source_record.cell_id

    @property
    def design_problem_ref(self) -> str:
        return self.source_record.design_problem_ref

    @property
    def cycle_problem_ref(self) -> str:
        return self.source_record.cycle_problem_ref

    @property
    def problem(self) -> DesignProblem:
        return self.source_record.problem

    @property
    def proposal(self) -> n4.N4CandidateProposalSource:
        return self.source_record.proposal

    @property
    def candidate(self) -> n4.N4CandidateScenarioProposalCandidate | None:
        return self.source_record.candidate

    @property
    def profile(self) -> CandidateSimulationScenarioProfile:
        return self.source_record.profile

    @property
    def profile_config_ref(self) -> str:
        return self.source_record.profile_config_ref

    @property
    def candidate_limitation_code(self) -> str | None:
        return self.source_record.candidate_limitation_code

    @property
    def context_job_ref(self) -> ArtifactRef:
        return self.source_record.context_job_ref

    @property
    def context_hash(self) -> str:
        return self.source_record.context_hash

    @property
    def world_model_record_hash(self) -> str:
        return self.source_record.world_model_record_hash

    @property
    def k_ref_limitation_code(self) -> str:
        return self.source_record.k_ref_limitation_code

    @property
    def l2_confidence_vintage(self) -> ConfidenceLayerVintage | None:
        return self.source_record.l2_confidence_vintage


def candidate_scenario_semantic_values(
    *,
    stable_subject_ref: str,
    proposal: n4.N4CandidateProposalSource,
    candidate: n4.N4CandidateScenarioProposalCandidate,
    profile: CandidateSimulationScenarioProfile,
) -> dict[str, object]:
    """Prepare stable proposal semantics separately from its refreshed occurrence.

    The stable identity binds the original case subject, the complete Trinity
    proposal, the selected intervention, and the profile-selection semantics.
    Current baselines and world/context bytes remain occurrence bindings and are
    deliberately validated through the exact V2 source view instead.
    """
    if (
        not isinstance(stable_subject_ref, str)
        or len(stable_subject_ref) != 71
        or not stable_subject_ref.startswith("sha256:")
    ):
        raise ValueError("n4_candidate_scenario_stable_subject_ref_invalid")
    bundle = proposal.trinity_bundle
    if candidate is None or bundle is None:
        raise ValueError("n4_candidate_scenario_semantic_identity_source_incomplete")
    interventions = tuple(
        item
        for item in bundle.policy_spec.interventions
        if item.intervention_id == candidate.intervention_id
    )
    if len(interventions) != 1:
        raise ValueError("n4_candidate_scenario_semantic_intervention_ambiguous")
    policy_spec = bundle.policy_spec.model_dump(mode="json")
    semantic_profile = {
        "profile_id": profile.profile_id,
        "profile_selection_ref": profile.profile_selection_ref,
        "rule": profile.rule.model_dump(mode="json"),
        "n5": profile.n5.model_dump(
            mode="json",
            exclude={"baseline_state"},
        ),
    }
    return {
        "schema_version": "policyos.runtime.quality.n4_candidate_identity.v1",
        "stable_subject_ref": stable_subject_ref,
        "trinity": {
            "problem_frame": bundle.problem_frame.model_dump(mode="json"),
            "policy_spec": policy_spec,
            "model_spec": bundle.model_spec.model_dump(mode="json"),
        },
        "selected_intervention": interventions[0].model_dump(mode="json"),
        "profile_selection": semantic_profile,
    }


def candidate_scenario_semantic_identity_hash(
    *,
    stable_subject_ref: str,
    proposal: n4.N4CandidateProposalSource,
    candidate: n4.N4CandidateScenarioProposalCandidate,
    profile: CandidateSimulationScenarioProfile,
) -> str:
    """Index the shared stable proposal semantics with the historical hash law."""
    return gy_content_hash(
        candidate_scenario_semantic_values(
            stable_subject_ref=stable_subject_ref,
            proposal=proposal,
            candidate=candidate,
            profile=profile,
        )
    )


class N4CandidateScenarioSourceRecordV3(_StrictModel):
    """Current N4 source with stable subject lineage and exact V2 selected views.

    V1 and V2 remain immutable historical records. V3 wraps the exact V2 view,
    separating stable candidate semantics from this cycle's atom/context
    occurrence and, when re-entering after acquisition, the exact origin source.
    """

    schema_version: Literal["policyos.runtime.quality.n4_candidate_scenario_source.v3"] = (
        _N4_CANDIDATE_SCENARIO_SOURCE_V3_SCHEMA
    )
    source_record: N4CandidateScenarioSourceRecordV2
    source_ref: ArtifactRef
    stable_subject_ref: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$", strict=True)
    semantic_identity_hash: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$", strict=True)
    candidate_occurrence_hash: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$", strict=True)
    profile_selection_ref: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$", strict=True)
    origin_source_ref: ArtifactRef | None = None
    content_hash: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$", strict=True)

    @model_validator(mode="after")
    def _verify_v3_bindings(self) -> N4CandidateScenarioSourceRecordV3:
        source = self.source_record
        candidate = source.candidate
        if candidate is None or source.status != "candidate_unverified":
            raise ValueError("n4_candidate_scenario_v3_candidate_missing")
        if (
            self.source_ref.kind != _N4_CANDIDATE_SCENARIO_SOURCE_KIND
            or self.source_ref.media_type != "application/json"
            or self.profile_selection_ref != source.profile.profile_selection_ref
            or self.candidate_occurrence_hash != candidate.atom.content_hash
            or candidate.candidate_id
            != "candidate_" + self.semantic_identity_hash.removeprefix("sha256:")[:16]
        ):
            raise ValueError("n4_candidate_scenario_v3_source_binding_mismatch")
        if self.origin_source_ref is not None and (
            self.origin_source_ref.kind != _N4_CANDIDATE_SCENARIO_SOURCE_KIND
            or self.origin_source_ref.media_type != "application/json"
            or artifact_ref_identity_key(self.origin_source_ref)
            == artifact_ref_identity_key(self.source_ref)
        ):
            raise ValueError("n4_candidate_scenario_v3_origin_ref_invalid")
        if self.content_hash != _source_content_hash(
            self.model_dump(mode="python", exclude={"content_hash"})
        ):
            raise ValueError("n4_candidate_scenario_v3_content_hash_mismatch")
        return self

    @property
    def status(self) -> str:
        return self.source_record.status

    @property
    def authority_purpose(self) -> Literal["candidate_scenario_n5_only"]:
        return self.source_record.authority_purpose

    @property
    def n5_status(self) -> Literal["not_run"]:
        return self.source_record.n5_status

    @property
    def n8_status(self) -> Literal["not_run"]:
        return self.source_record.n8_status

    @property
    def n9_status(self) -> Literal["not_admitted"]:
        return self.source_record.n9_status

    @property
    def s8_status(self) -> Literal["blocked"]:
        return self.source_record.s8_status

    @property
    def job_id(self) -> str:
        return self.source_record.job_id

    @property
    def run_id(self) -> str:
        return self.source_record.run_id

    @property
    def tenant_id(self) -> str:
        return self.source_record.tenant_id

    @property
    def cell_id(self) -> str:
        return self.source_record.cell_id

    @property
    def design_problem_ref(self) -> str:
        return self.source_record.design_problem_ref

    @property
    def cycle_problem_ref(self) -> str:
        return self.source_record.cycle_problem_ref

    @property
    def problem(self) -> DesignProblem:
        return self.source_record.problem

    @property
    def proposal(self) -> n4.N4CandidateProposalSource:
        return self.source_record.proposal

    @property
    def candidate(self) -> n4.N4CandidateScenarioProposalCandidate:
        candidate = self.source_record.candidate
        if candidate is None:
            raise ValueError("n4_candidate_scenario_v3_candidate_missing")
        return candidate

    @property
    def profile(self) -> CandidateSimulationScenarioProfile:
        return self.source_record.profile

    @property
    def profile_config_ref(self) -> str:
        return self.source_record.profile_config_ref

    @property
    def candidate_limitation_code(self) -> str | None:
        return self.source_record.candidate_limitation_code

    @property
    def model_declaration(self) -> CandidateSimulationSyntheticModelDeclarationV1:
        return self.source_record.model_declaration

    @property
    def model_declaration_ref(self) -> ArtifactRef:
        return self.source_record.model_declaration_ref

    @property
    def ncm_ref(self) -> ArtifactRef:
        return self.source_record.ncm_ref

    @property
    def world_model_record_id(self) -> str:
        return self.source_record.world_model_record_id

    @property
    def context_job_ref(self) -> ArtifactRef:
        return self.source_record.context_job_ref

    @property
    def context_hash(self) -> str:
        return self.source_record.context_hash

    @property
    def world_model_record_hash(self) -> str:
        return self.source_record.world_model_record_hash

    @property
    def k_ref_limitation_code(self) -> str:
        return self.source_record.k_ref_limitation_code

    @property
    def l2_confidence_vintage(self) -> ConfidenceLayerVintage | None:
        return self.source_record.l2_confidence_vintage


type N4CandidateScenarioSourceRecord = (
    N4CandidateScenarioSourceRecordV1
    | N4CandidateScenarioSourceRecordV2
    | N4CandidateScenarioSourceRecordV3
)


class GenerationSourceResolution(_StrictModel):
    """Typed candidate-source resolution; its context carries existing owner objects."""

    status: Literal["resolved", "not_established"]
    code: str
    source_ref: str | None = None
    context: dict[str, Any] = Field(default_factory=dict, exclude=True)


class GenerationSourceRepository:
    """Preserve and replay typed organ sources through the existing Core artifact store."""

    def __init__(
        self,
        store: artifacts.VerifiableArtifactReader,
        *,
        native_world_owner: GenericCycleSimulationAdmissionOwner | None = None,
    ) -> None:
        self.store = store
        self._native_world_owner: GenericCycleSimulationAdmissionOwner | None = None
        if native_world_owner is not None:
            self.bind_native_world_history_owner(native_world_owner)

    def bind_native_world_history_owner(self, owner: GenericCycleSimulationAdmissionOwner) -> None:
        """Attach the actual action-history reader, without granting current rights."""
        from polisyos.runtime.quality.generic_simulation_admission import (
            GenericCycleSimulationAdmissionOwner,
        )

        if (
            type(owner) is not GenericCycleSimulationAdmissionOwner
            or owner.store is not self.store
            or owner._native_action_control_store is None
            or owner._native_action_event_log is None
        ):
            raise ValueError("generation_source_native_history_owner_unavailable")
        if self._native_world_owner is not None and self._native_world_owner is not owner:
            raise ValueError("generation_source_native_history_owner_already_bound")
        self._native_world_owner = owner

    def _resolve_native_retained_candidate(
        self,
        linkage: n4.N4SelectedProgramGraphLinkageV2,
        *,
        job_id: str,
        run_id: str,
        tenant_id: str,
        cell_id: str,
    ) -> tuple[
        n4.NativeRetainedCandidateOrigin, GenerationSourceHandoff, n4.ShadowGeneratedCandidate
    ]:
        """Replay the selected historical candidate without granting current use."""
        from polisyos.runtime.quality.generic_simulation_admission import (
            GenericCycleSimulationN5InputV1,
        )
        from polisyos.runtime.quality.native_generic_context import (
            NativeModelInputUseWorldSelection,
        )

        owner = self._native_world_owner
        if owner is None or type(linkage) is not n4.N4SelectedProgramGraphLinkageV2:
            raise ValueError("native_retained_candidate_history_owner_unavailable")
        selection = owner.resolve_native_model_input_use_world_selection(
            linkage.native_world_checkpoint_ref
        )
        if type(selection) is not NativeModelInputUseWorldSelection:
            raise ValueError("native_retained_candidate_selection_untyped")
        checkpoint = selection.checkpoint
        if (
            checkpoint.action_job_id != job_id
            or checkpoint.run_id != run_id
            or checkpoint.tenant_id != tenant_id
            or checkpoint.cell_id != cell_id
            or checkpoint.original_generic_input_ref != linkage.original_generic_input_ref
            or checkpoint.original_profile_ref != linkage.profile_ref
            or checkpoint.current_profile_selection_ref != linkage.profile_selection_ref
            or checkpoint.context_job_ref != linkage.context_job_ref
        ):
            raise ValueError("native_retained_candidate_selection_scope_mismatch")
        original = GenericCycleSimulationN5InputV1.model_validate(
            read_core_json_artifact(self.store, linkage.original_generic_input_ref).value
        )
        original = owner.resolve_n5_input(linkage.original_generic_input_ref, expected=original)
        if (
            original.schema_version != "policyos.runtime.generic_cycle_simulation_n5_input.v1"
            or original.profile_ref != checkpoint.original_profile_ref
            or original.job_id != checkpoint.source_job_id
            or original.run_id != run_id
            or original.tenant_id != tenant_id
            or original.cell_id != cell_id
            or original.child_selection is not None
            or original.n4_child_profile_family_ref is not None
            or original.n4_child_profile_set_ref is not None
        ):
            raise ValueError("native_retained_candidate_original_input_mismatch")
        source, candidate, _context, _port = owner._replay_n5_input_sources(original)
        if (
            type(source) is not GenerationSourceHandoff
            or type(candidate) is not n4.ShadowGeneratedCandidate
            or source.schema_version != SOURCE_SCHEMA
            or source.cycle_index != original.cycle_index
            or source.generation_result.status != "generated"
            or source.generation_result.preflight.status != "supported"
            or source.trinity_bundle is None
            or len(source.trinity_bundle.policy_spec.interventions) != 1
            or source.problem != selection.source_selection.historical_selection.problem
        ):
            raise ValueError("native_retained_candidate_original_source_invalid")
        members = tuple(
            member
            for member in source.candidate_sources
            if member.candidate_id == candidate.candidate_id
            and member.intervention_id == candidate.atom.intervention_id
        )
        calls = source.generation_result.llm_calls
        provenance = candidate.provenance
        successful_calls = tuple(call for call in calls if call.status == "success")
        if (
            len(members) != 1
            or source.trinity_bundle.policy_spec.interventions[0].intervention_id
            != members[0].intervention_id
            or candidate.candidate_id != original.candidate_id
            or candidate.atom.content_hash != original.candidate_atom_hash
            or provenance.model_id != source.generation_result.model_id
            or source.generation_result.preflight.model_id != source.generation_result.model_id
            or provenance.draft_generator_path != "model_generated"
            or provenance.formalizer_generator_path != "model_generated"
            or provenance.critic_generator_path != "model_generated"
            or provenance.prompt_hashes != tuple(call.prompt_hash for call in calls)
            or provenance.raw_llm_responses
            != tuple(call.raw_llm_response for call in calls if call.raw_llm_response)
            or not {"draft", "formalizer", "critic"}.issubset(
                {call.role_hint for call in successful_calls if call.raw_llm_response}
            )
            or any(
                call.parsed_json != n4._try_parse_json(call.raw_llm_response)
                for call in successful_calls
            )
            or n4.trinity_bundle_formalizer_generator_path(
                source.trinity_bundle, recorded_calls=calls
            )
            != "model_generated"
        ):
            raise ValueError("native_retained_candidate_producer_provenance_mismatch")
        origin = n4.NativeRetainedCandidateOrigin(
            original_generic_input_ref=linkage.original_generic_input_ref,
            original_generation_source_ref=original.n4_source_ref,
            original_candidate_id=candidate.candidate_id,
            original_candidate_atom_hash=candidate.atom.content_hash,
            original_proposal_id=members[0].proposal_id,
            original_execution_scope=source.execution_scope,
            synthetic=source.synthetic,
            native_world_checkpoint_ref=linkage.native_world_checkpoint_ref,
            model_input_use_phase_ref=checkpoint.model_input_use_phase_ref,
            model_input_successor_selection_ref=checkpoint.model_input_successor_selection_ref,
        )
        return origin, source, candidate

    def _verify_native_retained_candidate(
        self,
        source: GenerationSourceHandoff,
        *,
        job_id: str | None,
        run_id: str,
        tenant_id: str | None,
        cell_id: str | None,
    ) -> None:
        """Verify V3 origin and historical model facts against the owned source."""
        retained = source.native_retained_candidate_origin
        if retained is None:
            return
        linkage = source.selected_program_graph_linkage
        if type(linkage) is not n4.N4SelectedProgramGraphLinkageV2 or not all(
            isinstance(value, str) and value.strip() for value in (job_id, tenant_id, cell_id)
        ):
            raise ValueError("native_retained_candidate_replay_scope_missing")
        expected, original, old_candidate = self._resolve_native_retained_candidate(
            linkage,
            job_id=str(job_id),
            run_id=run_id,
            tenant_id=str(tenant_id),
            cell_id=str(cell_id),
        )
        if (
            retained != expected
            or source.problem != original.problem
            or source.trinity_bundle != original.trinity_bundle
            or source.generation_result.model_id != original.generation_result.model_id
            or source.generation_result.preflight != original.generation_result.preflight
            or source.generation_result.llm_calls
            or source.generation_result.effective_runtime_config is not None
            or len(source.generation_result.grounding_dispositions) != 1
            or source.generation_result.grounding_dispositions[0].proposal_id
            != retained.original_proposal_id
            or len(source.generation_result.candidates) != 1
        ):
            raise ValueError("native_retained_candidate_source_mismatch")
        (candidate,) = source.generation_result.candidates
        old_provenance = old_candidate.provenance
        provenance = candidate.provenance
        if (
            candidate.atom.intervention_id != old_candidate.atom.intervention_id
            or candidate.critique_verdict != old_candidate.critique_verdict
            or provenance.model_id != old_provenance.model_id
            or provenance.generator_path != old_provenance.generator_path
            or provenance.draft_generator_path != old_provenance.draft_generator_path
            or provenance.formalizer_generator_path != old_provenance.formalizer_generator_path
            or provenance.critic_generator_path != old_provenance.critic_generator_path
            or provenance.prompt_hashes != old_provenance.prompt_hashes
            or provenance.raw_llm_responses != old_provenance.raw_llm_responses
            or provenance.trinity_bundle_ref != old_provenance.trinity_bundle_ref
            or len(source.candidate_sources) != 1
            or source.candidate_sources[0].proposal_id != retained.original_proposal_id
        ):
            raise ValueError("native_retained_candidate_new_provenance_mismatch")
        reference = source.reference()
        if reference is None:
            raise ValueError("native_retained_candidate_reference_missing")
        context = source.cycle_substrate_context
        if context is None:
            raise ValueError("native_retained_candidate_context_missing")
        n4._require_native_retained_rankings(
            result=source.generation_result,
            design_problem=source.problem,
            substrate=context.intervention_substrate,
        )
        n4._verify_native_retained_grounding_trace(
            source=source.candidate_sources[0],
            disposition=source.generation_result.grounding_dispositions[0],
            reference=reference,
        )

    def _verify_current_native_retained_candidate(
        self,
        source: GenerationSourceHandoff,
        *,
        job_id: str | None,
        run_id: str,
        tenant_id: str | None,
        cell_id: str | None,
    ) -> None:
        """Require the actual live action before and after writing a V3 source."""
        retained = source.native_retained_candidate_origin
        if retained is None:
            return
        from polisyos.core.artifacts import load_core_json_artifact
        from polisyos.runtime.quality.generic_simulation_admission import (
            GenericCycleNativeWorldContextHandoffV1,
            GenericCycleSimulationProfileV1,
        )
        from polisyos.runtime.quality.native_generic_context import (
            _read_verified_native_model_input_use_checkpoint,
            resolve_native_selected_program_graph_linkage,
        )

        owner = self._native_world_owner
        linkage = source.selected_program_graph_linkage
        if (
            owner is None
            or type(linkage) is not n4.N4SelectedProgramGraphLinkageV2
            or source.cycle_substrate_context is None
        ):
            raise ValueError("native_retained_candidate_current_owner_unavailable")
        checkpoint = _read_verified_native_model_input_use_checkpoint(
            owner, linkage.native_world_checkpoint_ref
        )
        if (
            checkpoint.action_job_id,
            checkpoint.run_id,
            checkpoint.tenant_id,
            checkpoint.cell_id,
        ) != (
            job_id,
            run_id,
            tenant_id,
            cell_id,
        ):
            raise ValueError("native_retained_candidate_current_scope_mismatch")
        if checkpoint.context_job_ref != linkage.context_job_ref:
            raise ValueError("native_retained_candidate_current_context_mismatch")
        # Prepare the exact selectors. The current graph owner below replays the
        # complete selection and verifies the source context against live custody.
        profile = GenericCycleSimulationProfileV1.model_validate(
            load_core_json_artifact(owner.store, checkpoint.original_profile_ref)
        )
        handoff = GenericCycleNativeWorldContextHandoffV1(
            context=source.cycle_substrate_context,
            context_job_ref=linkage.context_job_ref,
            profile=profile,
            profile_ref=linkage.profile_ref,
            native_world_checkpoint_ref=linkage.native_world_checkpoint_ref,
            original_generic_input_ref=linkage.original_generic_input_ref,
            current_profile_selection_ref=linkage.profile_selection_ref,
            source_job_id=checkpoint.source_job_id,
            job_id=checkpoint.action_job_id,
            run_id=checkpoint.run_id,
            tenant_id=checkpoint.tenant_id,
            cell_id=checkpoint.cell_id,
        )
        selected = resolve_native_selected_program_graph_linkage(
            owner, handoff=handoff, problem=source.problem
        )
        if (
            not selected.compiled_singleton
            or n4.N4SelectedProgramGraphLinkageV2.from_native_selected_owner(selected) != linkage
        ):
            raise ValueError("native_retained_candidate_current_linkage_changed")

    def _writer(self) -> artifacts.ArtifactStore:
        """Require the real supplied owner to expose the complete writer port."""

        def is_writer(value: object) -> TypeGuard[artifacts.ArtifactStore]:
            return artifacts.matches_runtime_protocol_definition(value, artifacts.ArtifactStore)

        if not is_writer(self.store):
            raise TypeError("generation_source_writer_unavailable")
        return self.store

    @contextmanager
    def capture_read_provenance(
        self,
    ) -> Iterator[list[_GenerationSourceReadProvenance]]:
        """Capture every selected-profile result consumed by one synchronous read path."""
        trace: list[_GenerationSourceReadProvenance] = []
        token: Token[list[_GenerationSourceReadProvenance] | None] = (
            _GENERATION_SOURCE_READ_TRACE.set(trace)
        )
        try:
            yield trace
        finally:
            _GENERATION_SOURCE_READ_TRACE.reset(token)

    def _verify_selected_program_graph_source(
        self,
        source: GenerationSourceHandoff,
        *,
        context_job_ref: ArtifactRef | None,
        profile_ref: ArtifactRef | None,
        job_id: str | None,
        profile_run_id: str,
        tenant_id: str | None,
        cell_id: str | None,
    ) -> None:
        """Reopen V4 source inputs and reproduce the N4 linker footprint."""
        linkage = source.selected_program_graph_linkage
        if linkage is None:
            return
        if (
            type(context_job_ref) is not ArtifactRef
            or type(profile_ref) is not ArtifactRef
            or not all(
                isinstance(value, str) and value.strip() for value in (job_id, tenant_id, cell_id)
            )
            or source.cycle_substrate_context is None
            or source.trinity_bundle is None
            or artifact_ref_identity_key(profile_ref)
            != artifact_ref_identity_key(linkage.profile_ref)
        ):
            raise ValueError("generation_source_selected_program_graph_replay_scope_missing")

        try:
            from polisyos.core.artifacts import load_core_json_artifact
            from polisyos.runtime.quality.generic_simulation_admission import (
                GenericCycleN5PairedProgramGraphRequestProfileV5,
                GenericCycleN5ProgramGraphRequestProfileV4,
                GenericCycleSimulationAdmissionOwner,
                GenericCycleSimulationProfileV1,
            )

            profile = GenericCycleSimulationProfileV1.model_validate(
                load_core_json_artifact(self.store, profile_ref)
            )
            if (
                profile.content_hash != linkage.profile_content_hash
                or profile.profile_selection_ref
                != (
                    linkage.original_profile_selection_ref
                    if type(linkage) is n4.N4SelectedProgramGraphLinkageV2
                    else linkage.profile_selection_ref
                )
                or type(profile.n5)
                not in (
                    GenericCycleN5ProgramGraphRequestProfileV4,
                    GenericCycleN5PairedProgramGraphRequestProfileV5,
                )
            ):
                raise ValueError(
                    "generation_source_selected_program_graph_profile_binding_mismatch"
                )
            if type(linkage) is n4.N4SelectedProgramGraphLinkageV2:
                if self._native_world_owner is None:
                    raise ValueError("generation_source_native_history_owner_unavailable")
                if artifact_ref_identity_key(context_job_ref) != artifact_ref_identity_key(
                    linkage.context_job_ref
                ):
                    raise ValueError("generation_source_native_context_job_mismatch")
                from polisyos.runtime.quality.native_generic_context import (
                    resolve_native_selected_program_graph_linkage_historical,
                )

                selected = resolve_native_selected_program_graph_linkage_historical(
                    self._native_world_owner,
                    checkpoint_ref=linkage.native_world_checkpoint_ref,
                    context_job_ref=context_job_ref,
                    profile_ref=profile_ref,
                    expected_context=source.cycle_substrate_context,
                    problem=source.problem,
                    job_id=str(job_id),
                    run_id=profile_run_id,
                    tenant_id=str(tenant_id),
                    cell_id=str(cell_id),
                )
                reproduced = n4.N4SelectedProgramGraphLinkageV2.from_native_selected_owner(selected)
                if reproduced != linkage:
                    raise ValueError("generation_source_native_owner_linkage_mismatch")
            else:
                # This owner path is read-only here. The exact profile and selected
                # refs are reopened from Core; it does not claim currentness or a
                # new lease for the historical source.
                owner = GenericCycleSimulationAdmissionOwner(
                    profiles=(profile,),
                    store=cast("artifacts.ArtifactStore", self.store),
                )
                selected = owner.resolve_selected_program_graph_linkage_historical(
                    profile_ref=profile_ref,
                    expected_profile_content_hash=linkage.profile_content_hash,
                    expected_profile_selection_ref=linkage.profile_selection_ref,
                    expected_compile_report_ref=linkage.compile_report_ref,
                    expected_registry_bundle_ref=linkage.registry_bundle_ref,
                    context_job_ref=context_job_ref,
                    expected_context=source.cycle_substrate_context,
                    problem=source.problem,
                    job_id=str(job_id),
                    run_id=profile_run_id,
                    tenant_id=str(tenant_id),
                    cell_id=str(cell_id),
                )
            selected_context = n4.N4SelectedProgramGraphLinkContext(
                linkage=linkage,
                registry_content=selected.registry_bundle_content,
            )
            registries = n4._selected_program_graph_link_registries(
                selected_context,
                design_problem=source.problem,
                context=source.cycle_substrate_context,
                bundle=source.trinity_bundle,
            )
            if registries is None:
                raise ValueError("generation_source_selected_program_graph_registry_missing")
            candidates = {item.candidate_id: item for item in source.generation_result.candidates}
            candidate_sources = {item.candidate_id: item for item in source.candidate_sources}
            interventions = {
                item.intervention_id: item
                for item in source.trinity_bundle.policy_spec.interventions
            }
            for candidate_id, candidate in candidates.items():
                candidate_source = candidate_sources[candidate_id]
                intervention = interventions[candidate_source.intervention_id]
                linked_intervention = n4._link_selected_program_graph_grounding(
                    bundle=source.trinity_bundle,
                    intervention=intervention,
                    cg1=candidate_source.grounding_relation_certificate,
                    cg2=candidate_source.grounding_decision_certificate,
                    linkage_context=selected_context,
                    registries=registries,
                )
                provenance = candidate.provenance
                recomputed = n4._shadow_candidate_from_grounding(
                    design_problem=source.problem,
                    design_problem_ref=source.generation_result.design_problem_ref,
                    intervention=intervention,
                    model_id=provenance.model_id,
                    draft_path=provenance.draft_generator_path,
                    formalizer_path=provenance.formalizer_generator_path,
                    critic_path=provenance.critic_generator_path,
                    critique_verdict=candidate.critique_verdict,
                    bundle_ref=gy_content_hash(source.trinity_bundle.model_dump(mode="json")),
                    policy_spec_ref=gy_content_hash(
                        source.trinity_bundle.policy_spec.model_dump(mode="json")
                    ),
                    prompt_hashes=provenance.prompt_hashes,
                    raw_responses=provenance.raw_llm_responses,
                    cg1=candidate_source.grounding_relation_certificate,
                    cg2=candidate_source.grounding_decision_certificate,
                    resolved_world_model_record_ref=(
                        source.cycle_substrate_context.world_model_record.world_model_record_id
                    ),
                    world_record=source.cycle_substrate_context.world_model_record,
                    linked_intervention=linked_intervention,
                    selected_program_graph_linkage=linkage,
                )
                if recomputed.model_dump(mode="json") != candidate.model_dump(mode="json"):
                    raise ValueError("generation_source_selected_program_graph_candidate_mismatch")
        except (OSError, TypeError, ValueError) as exc:
            raise ValueError("generation_source_selected_program_graph_replay_failed") from exc

    def persist_candidate_model_declaration(
        self,
        *,
        declaration: CandidateSimulationSyntheticModelDeclarationV1,
        job_id: str,
        run_id: str,
        tenant_id: str,
        cell_id: str,
    ) -> ArtifactRef:
        """Persist the server-declared candidate model in the active job scope."""
        if type(declaration) is not CandidateSimulationSyntheticModelDeclarationV1:
            raise TypeError("candidate_simulation_model_declaration_untyped")
        record = CandidateSimulationSyntheticModelDeclarationV1.model_validate(
            declaration.model_dump(mode="python")
        )
        options = _candidate_simulation_write_options(
            kind=_CANDIDATE_MODEL_DECLARATION_KIND,
            schema_name=record.schema_version,
            schema_version="1.0",
            job_id=job_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            source_ref=record.profile_content_hash,
        )
        return self._writer().put_bytes(
            canon.to_canonical_bytes(record, _SOURCE_CANON),
            options,
            return_selected_profile=True,
        )

    def load_candidate_model_declaration(
        self,
        ref: ArtifactRef,
        *,
        expected_profile: CandidateSimulationScenarioProfile,
        expected_run_id: str,
        expected_job_id: str,
        expected_tenant_id: str,
        expected_cell_id: str,
    ) -> CandidateSimulationSyntheticModelDeclarationV1:
        """Replay one selected or default declaration view with its owner profile."""
        if not isinstance(ref, ArtifactRef):
            raise ValueError("candidate_simulation_model_declaration_selected_ref_required")
        read_core_manifest_profile(self.store, ref)
        if not self.store.verify(ref).ok:
            raise ValueError("candidate_simulation_model_declaration_integrity_failed")
        manifest = read_core_manifest_profile(self.store, ref)[0]
        if not _ref_selects_manifest(ref, manifest):
            raise ValueError("candidate_simulation_model_declaration_selected_view_mismatch")
        body = self.store.get_bytes(ref)
        if "sha256:" + hashlib.sha256(body).hexdigest() != str(ref.artifact_id):
            raise ValueError("candidate_simulation_model_declaration_content_mismatch")
        try:
            record = CandidateSimulationSyntheticModelDeclarationV1.model_validate(
                (
                    profile_read := read_core_json_artifact(
                        self.store,
                        ref,
                        raw_payload_bytes=body,
                    )
                ).value
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("candidate_simulation_model_declaration_invalid") from exc
        if (
            manifest.kind != _CANDIDATE_MODEL_DECLARATION_KIND
            or manifest.media_type != "application/json"
            or manifest.artifact_schema is None
            or manifest.artifact_schema.name != record.schema_version
            or manifest.artifact_schema.version != "1.0"
        ):
            raise ValueError("candidate_simulation_model_declaration_manifest_mismatch")
        options = _candidate_simulation_write_options(
            kind=_CANDIDATE_MODEL_DECLARATION_KIND,
            schema_name=record.schema_version,
            schema_version="1.0",
            job_id=expected_job_id,
            run_id=expected_run_id,
            tenant_id=expected_tenant_id,
            cell_id=expected_cell_id,
            source_ref=record.profile_content_hash,
        )
        if not _has_owner_profile(manifest, options):
            raise ValueError("candidate_simulation_model_declaration_owner_profile_mismatch")
        if (
            record.profile_content_hash != expected_profile.content_hash
            or record.profile_selection_ref != expected_profile.profile_selection_ref
            or record.profile_config_ref != candidate_simulation_profile_ref(expected_profile)
        ):
            raise ValueError("candidate_simulation_model_declaration_profile_mismatch")
        record = _mark_canonical_profile_read(record, profile_read, ref)
        return record

    def persist_candidate_ncm_selected_view(
        self,
        *,
        ncm_spec: object,
        declaration_ref: ArtifactRef,
        job_id: str,
        run_id: str,
        tenant_id: str,
        cell_id: str,
        profile_content_hash: str,
    ) -> ArtifactRef:
        """Use the existing IR NCM serializer with the runtime's full input ref."""
        from polisyos.ir import NCMSpec, persist_ncm_spec_selected_view

        if type(ncm_spec) is not NCMSpec:
            raise TypeError("candidate_simulation_ncm_spec_untyped")
        if not isinstance(declaration_ref, ArtifactRef):
            raise ValueError("candidate_simulation_ncm_declaration_ref_required")
        options = _candidate_simulation_write_options(
            kind="ir.ncm_spec",
            schema_name="ir.ncm_spec",
            schema_version="1.0",
            job_id=job_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            source_ref=profile_content_hash,
            input_refs=(
                input_ref_from_artifact_ref(
                    declaration_ref,
                    role="candidate_model_declaration",
                ),
            ),
        )
        ref = persist_ncm_spec_selected_view(
            _ensure_ir_artifact_store(self._writer()),
            ncm_spec,
            write_options=options,
            return_selected_profile=True,
        )
        if not isinstance(ref, ArtifactRef):
            raise ValueError("candidate_simulation_ncm_selected_ref_untyped")
        return ref

    def load_candidate_declared_ncm(
        self,
        *,
        declaration_ref: ArtifactRef,
        ncm_ref: ArtifactRef,
        expected_profile: CandidateSimulationScenarioProfile,
        expected_run_id: str,
        expected_job_id: str,
        expected_tenant_id: str,
        expected_cell_id: str,
    ) -> tuple[CandidateSimulationSyntheticModelDeclarationV1, NCMSpec]:
        """Resolve exact selected declaration/NCM bytes and their owner relation."""

        declaration = self.load_candidate_model_declaration(
            declaration_ref,
            expected_profile=expected_profile,
            expected_run_id=expected_run_id,
            expected_job_id=expected_job_id,
            expected_tenant_id=expected_tenant_id,
            expected_cell_id=expected_cell_id,
        )
        ncm_manifest = self.store.get_manifest(ncm_ref)
        ncm_options = _candidate_simulation_write_options(
            kind="ir.ncm_spec",
            schema_name="ir.ncm_spec",
            schema_version="1.0",
            job_id=expected_job_id,
            run_id=expected_run_id,
            tenant_id=expected_tenant_id,
            cell_id=expected_cell_id,
            source_ref=declaration.profile_content_hash,
            input_refs=(
                input_ref_from_artifact_ref(
                    declaration_ref,
                    role="candidate_model_declaration",
                ),
            ),
        )
        if not _ref_selects_manifest(ncm_ref, ncm_manifest) or not _has_owner_profile(
            ncm_manifest, ncm_options
        ):
            raise ValueError("n4_candidate_scenario_source_v2_ncm_owner_profile_mismatch")
        from polisyos.ir import (
            candidate_ncm_spec_from_declaration,
            load_ncm_spec_selected_view,
            prepare_ncm_spec_selected_values,
        )

        ncm_spec = load_ncm_spec_selected_view(
            _ensure_ir_artifact_store(self.store),
            ncm_ref,
            expected_tenant_id=expected_tenant_id,
            expected_cell_id=expected_cell_id,
            expected_declaration_ref=declaration_ref,
        )
        expected_ncm_spec = prepare_ncm_spec_selected_values(
            candidate_ncm_spec_from_declaration(declaration)
        )
        if prepare_ncm_spec_selected_values(ncm_spec).value_bytes != expected_ncm_spec.value_bytes:
            raise ValueError("n4_candidate_scenario_source_v2_ncm_declaration_mismatch")
        return declaration, ncm_spec

    def create_candidate_scenario_source_v2(
        self,
        *,
        source_record: N4CandidateScenarioSourceRecordV1,
        model_declaration: CandidateSimulationSyntheticModelDeclarationV1,
        model_declaration_ref: ArtifactRef,
        ncm_ref: ArtifactRef,
        world_model_record_id: str,
    ) -> N4CandidateScenarioSourceRecordV2:
        """Add selected model refs without changing the historical SourceV1 body."""
        payload = {
            "source_record": source_record,
            "model_declaration": model_declaration,
            "model_declaration_ref": model_declaration_ref,
            "ncm_ref": ncm_ref,
            "world_model_record_id": world_model_record_id,
        }
        draft = N4CandidateScenarioSourceRecordV2.model_construct(
            **payload,
            content_hash="sha256:" + "0" * 64,
        ).model_dump(mode="python", exclude={"content_hash"})
        return N4CandidateScenarioSourceRecordV2.model_validate(
            {**payload, "content_hash": _source_content_hash(draft)}
        )

    def persist_candidate_scenario_source_v2(
        self,
        *,
        source_record: N4CandidateScenarioSourceRecordV2,
    ) -> ArtifactRef:
        """Persist selected-view N4 source V2 with exact upstream manifest inputs."""
        if type(source_record) is not N4CandidateScenarioSourceRecordV2:
            raise TypeError("n4_candidate_scenario_source_v2_untyped")
        record = N4CandidateScenarioSourceRecordV2.model_validate(
            source_record.model_dump(mode="python")
        )
        options = _candidate_scenario_source_v2_write_options(
            source=record.source_record,
            model_declaration_ref=record.model_declaration_ref,
            ncm_ref=record.ncm_ref,
        )
        return self._writer().put_bytes(
            canon.to_canonical_bytes(record, _SOURCE_CANON),
            options,
            return_selected_profile=True,
        )

    def load_candidate_scenario_source_v2(
        self,
        ref: ArtifactRef,
        *,
        expected_run_id: str,
        expected_job_id: str,
        expected_tenant_id: str,
        expected_cell_id: str,
    ) -> N4CandidateScenarioSourceRecordV2:
        """Replay selected source, context, declaration, and NCM exact views."""
        if not isinstance(ref, ArtifactRef):
            raise ValueError("n4_candidate_scenario_source_selected_ref_required")
        read_core_manifest_profile(self.store, ref)
        if not self.store.verify(ref).ok:
            raise ValueError("n4_candidate_scenario_source_cas_integrity_failed")
        manifest = read_core_manifest_profile(self.store, ref)[0]
        if not _ref_selects_manifest(ref, manifest):
            raise ValueError("n4_candidate_scenario_source_selected_view_mismatch")
        body = self.store.get_bytes(ref)
        if "sha256:" + hashlib.sha256(body).hexdigest() != str(ref.artifact_id):
            raise ValueError("n4_candidate_scenario_source_cas_content_mismatch")
        try:
            source = N4CandidateScenarioSourceRecordV2.model_validate(
                (
                    profile_read := read_core_json_artifact(
                        self.store,
                        ref,
                        raw_payload_bytes=body,
                    )
                ).value
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("n4_candidate_scenario_source_v2_invalid") from exc
        if (
            manifest.kind != _N4_CANDIDATE_SCENARIO_SOURCE_KIND
            or manifest.media_type != "application/json"
            or manifest.artifact_schema is None
            or manifest.artifact_schema.name != source.schema_version
            or manifest.artifact_schema.version != "2.0"
        ):
            raise ValueError("n4_candidate_scenario_source_v2_manifest_mismatch")
        options = _candidate_scenario_source_v2_write_options(
            source=source.source_record,
            model_declaration_ref=source.model_declaration_ref,
            ncm_ref=source.ncm_ref,
        )
        if not _has_owner_profile(manifest, options):
            raise ValueError("n4_candidate_scenario_source_v2_owner_profile_mismatch")
        if (
            source.run_id != expected_run_id
            or source.job_id != expected_job_id
            or source.tenant_id != expected_tenant_id
            or source.cell_id != expected_cell_id
        ):
            raise ValueError("n4_candidate_scenario_source_identity_mismatch")
        source_v1 = source.source_record
        from polisyos.runtime.quality.cycle_substrate import (
            CycleSubstrateContextArtifactOwner,
        )

        context_job = CycleSubstrateContextArtifactOwner(
            store=self.store
        ).resolve_historical_job_artifact(
            source_v1.context_job_ref,
            problem=source_v1.problem,
            expected_job_id=source_v1.job_id,
            expected_run_id=source_v1.run_id,
            expected_tenant_id=source_v1.tenant_id,
            expected_cell_id=source_v1.cell_id,
        )
        context_slot_units = {
            item.slot_id: item.unit
            for item in context_job.context.world_model_record.policy_slot_map
        }
        if (
            _canonical_model_content_hash(context_job.problem)
            != _canonical_model_content_hash(source_v1.problem)
            or context_job.design_problem_ref != source_v1.cycle_problem_ref
            or context_job.context.content_hash != source_v1.context_hash
            or context_job.context.world_model_record.content_hash
            != source_v1.world_model_record_hash
            or context_job.context.world_model_record.world_model_record_id
            != source.world_model_record_id
            or str(source.ncm_ref.artifact_id)
            not in context_job.context.world_model_record.simulation_model_ref.ncm_refs
        ):
            raise ValueError("n4_candidate_scenario_source_v2_context_binding_mismatch")
        declaration = self.load_candidate_model_declaration(
            source.model_declaration_ref,
            expected_profile=source_v1.profile,
            expected_run_id=source_v1.run_id,
            expected_job_id=source_v1.job_id,
            expected_tenant_id=source_v1.tenant_id,
            expected_cell_id=source_v1.cell_id,
        )
        if (
            context_slot_units.get(declaration.target_world_slot) != declaration.target_unit_id
            or context_slot_units.get(declaration.outcome_variable) != declaration.outcome_unit_id
        ):
            raise ValueError("n4_candidate_scenario_source_v2_unit_binding_mismatch")
        _declaration, _ncm_spec = self.load_candidate_declared_ncm(
            declaration_ref=source.model_declaration_ref,
            ncm_ref=source.ncm_ref,
            expected_profile=source_v1.profile,
            expected_run_id=expected_run_id,
            expected_job_id=expected_job_id,
            expected_tenant_id=expected_tenant_id,
            expected_cell_id=expected_cell_id,
        )
        source = _mark_canonical_profile_read(source, profile_read, ref)
        return source

    def create_candidate_scenario_source_v3(
        self,
        *,
        source_record: N4CandidateScenarioSourceRecordV2,
        source_ref: ArtifactRef,
        stable_subject_ref: str,
        origin_source_ref: ArtifactRef | None,
    ) -> N4CandidateScenarioSourceRecordV3:
        """Issue current source V3 around one exact V2 source artifact view."""
        if type(source_record) is not N4CandidateScenarioSourceRecordV2:
            raise TypeError("n4_candidate_scenario_source_v2_untyped")
        if not isinstance(source_ref, ArtifactRef):
            raise TypeError("n4_candidate_scenario_source_v2_selected_ref_required")
        candidate = source_record.candidate
        if candidate is None:
            raise ValueError("n4_candidate_scenario_v3_candidate_missing")
        semantic_hash = candidate_scenario_semantic_identity_hash(
            stable_subject_ref=stable_subject_ref,
            proposal=source_record.proposal,
            candidate=candidate,
            profile=source_record.profile,
        )
        if candidate.candidate_id != ("candidate_" + semantic_hash.removeprefix("sha256:")[:16]):
            raise ValueError("n4_candidate_scenario_v3_candidate_identity_mismatch")
        payload = {
            "source_record": source_record,
            "source_ref": source_ref,
            "stable_subject_ref": stable_subject_ref,
            "semantic_identity_hash": semantic_hash,
            "candidate_occurrence_hash": candidate.atom.content_hash,
            "profile_selection_ref": source_record.profile.profile_selection_ref,
            "origin_source_ref": origin_source_ref,
        }
        draft = N4CandidateScenarioSourceRecordV3.model_construct(
            **payload,
            content_hash="sha256:" + "0" * 64,
        ).model_dump(mode="python", exclude={"content_hash"})
        return N4CandidateScenarioSourceRecordV3.model_validate(
            {**payload, "content_hash": _source_content_hash(draft)}
        )

    def persist_candidate_scenario_source_v3(
        self,
        *,
        source_record: N4CandidateScenarioSourceRecordV3,
    ) -> ArtifactRef:
        """Persist current source V3 with exact nested and origin views."""
        if type(source_record) is not N4CandidateScenarioSourceRecordV3:
            raise TypeError("n4_candidate_scenario_source_v3_untyped")
        record = N4CandidateScenarioSourceRecordV3.model_validate(
            source_record.model_dump(mode="python")
        )
        options = _candidate_scenario_source_v3_write_options(
            source=record.source_record,
            source_ref=record.source_ref,
            origin_source_ref=record.origin_source_ref,
        )
        return self._writer().put_bytes(
            canon.to_canonical_bytes(record, _SOURCE_CANON),
            options,
            return_selected_profile=True,
        )

    def load_candidate_scenario_source_v3(
        self,
        ref: ArtifactRef,
        *,
        expected_run_id: str,
        expected_job_id: str,
        expected_tenant_id: str,
        expected_cell_id: str,
        _visited_refs: frozenset[tuple[str, str, str, str | None]] = frozenset(),
    ) -> N4CandidateScenarioSourceRecordV3:
        """Replay V3 identity and exact current/origin selected source views."""
        if not isinstance(ref, ArtifactRef):
            raise ValueError("n4_candidate_scenario_source_selected_ref_required")
        ref_key = artifact_ref_identity_key(ref)
        if ref_key in _visited_refs:
            raise ValueError("n4_candidate_scenario_source_v3_origin_cycle")
        read_core_manifest_profile(self.store, ref)
        if not self.store.verify(ref).ok:
            raise ValueError("n4_candidate_scenario_source_cas_integrity_failed")
        manifest = read_core_manifest_profile(self.store, ref)[0]
        if not _ref_selects_manifest(ref, manifest):
            raise ValueError("n4_candidate_scenario_source_selected_view_mismatch")
        body = self.store.get_bytes(ref)
        if "sha256:" + hashlib.sha256(body).hexdigest() != str(ref.artifact_id):
            raise ValueError("n4_candidate_scenario_source_cas_content_mismatch")
        try:
            source = N4CandidateScenarioSourceRecordV3.model_validate(
                (
                    profile_read := read_core_json_artifact(
                        self.store,
                        ref,
                        raw_payload_bytes=body,
                    )
                ).value
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("n4_candidate_scenario_source_v3_invalid") from exc
        if (
            manifest.kind != _N4_CANDIDATE_SCENARIO_SOURCE_KIND
            or manifest.media_type != "application/json"
            or manifest.artifact_schema is None
            or manifest.artifact_schema.name != _N4_CANDIDATE_SCENARIO_SOURCE_V3_SCHEMA
            or manifest.artifact_schema.version != "3.0"
        ):
            raise ValueError("n4_candidate_scenario_source_v3_manifest_mismatch")
        options = _candidate_scenario_source_v3_write_options(
            source=source.source_record,
            source_ref=source.source_ref,
            origin_source_ref=source.origin_source_ref,
        )
        if not _has_owner_profile(manifest, options):
            raise ValueError("n4_candidate_scenario_source_v3_owner_profile_mismatch")
        if (
            source.run_id != expected_run_id
            or source.job_id != expected_job_id
            or source.tenant_id != expected_tenant_id
            or source.cell_id != expected_cell_id
        ):
            raise ValueError("n4_candidate_scenario_source_identity_mismatch")

        current_v2 = self.load_candidate_scenario_source_v2(
            source.source_ref,
            expected_run_id=expected_run_id,
            expected_job_id=expected_job_id,
            expected_tenant_id=expected_tenant_id,
            expected_cell_id=expected_cell_id,
        )
        if _canonical_model_content_hash(current_v2) != (
            _canonical_model_content_hash(source.source_record)
        ):
            raise ValueError("n4_candidate_scenario_source_v3_nested_source_mismatch")
        if (
            candidate_scenario_semantic_identity_hash(
                stable_subject_ref=source.stable_subject_ref,
                proposal=current_v2.proposal,
                candidate=current_v2.candidate,
                profile=current_v2.profile,
            )
            != source.semantic_identity_hash
        ):
            raise ValueError("n4_candidate_scenario_source_v3_identity_recompute_mismatch")
        if source.origin_source_ref is not None:
            # An origin belongs to its own persisted worker occurrence. Its
            # job field selects that historical owner scope; it grants no new
            # run/tenant/cell access. The full source/context/declaration owner
            # is then replayed and the semantic lineage is reconciled below.
            origin = self._load_candidate_scenario_source_v3_in_owner_scope(
                source.origin_source_ref,
                expected_run_id=expected_run_id,
                expected_tenant_id=expected_tenant_id,
                expected_cell_id=expected_cell_id,
                visited_refs=_visited_refs | {ref_key},
            )
            if (
                origin.origin_source_ref is not None
                or origin.stable_subject_ref != source.stable_subject_ref
                or origin.semantic_identity_hash != source.semantic_identity_hash
                or origin.profile_selection_ref != source.profile_selection_ref
                or origin.candidate.candidate_id != source.candidate.candidate_id
                or origin.candidate_occurrence_hash == source.candidate_occurrence_hash
                or origin.world_model_record_hash == source.world_model_record_hash
            ):
                raise ValueError("n4_candidate_scenario_source_v3_origin_binding_mismatch")
        source = _mark_canonical_profile_read(source, profile_read, ref)
        return source

    def load_candidate_scenario_source_in_owner_scope(
        self,
        ref: ArtifactRef,
        *,
        expected_run_id: str,
        expected_tenant_id: str,
        expected_cell_id: str,
    ) -> N4CandidateScenarioSourceRecord:
        """Replay a historical source in its actual job without weakening its case.

        The decoded job is only a parser selector. The maintained selected-view
        loader must verify the complete source, context and declaration under
        that job and the caller's unchanged run/tenant/cell before returning it.
        """

        manifest = read_core_manifest_profile(self.store, ref)[0]
        schema = manifest.artifact_schema
        models = {
            (_N4_CANDIDATE_SCENARIO_SOURCE_SCHEMA, "1.0"): N4CandidateScenarioSourceRecordV1,
            (_N4_CANDIDATE_SCENARIO_SOURCE_V2_SCHEMA, "2.0"): N4CandidateScenarioSourceRecordV2,
            (_N4_CANDIDATE_SCENARIO_SOURCE_V3_SCHEMA, "3.0"): N4CandidateScenarioSourceRecordV3,
        }
        model = models.get((schema.name, schema.version)) if schema is not None else None
        if model is None:
            raise ValueError("n4_candidate_scenario_source_schema_unsupported")
        selected = model.model_validate(read_core_json_artifact(self.store, ref).value)
        return self.load_candidate_scenario_source_for_n5(
            ref,
            expected_run_id=expected_run_id,
            expected_job_id=selected.job_id,
            expected_tenant_id=expected_tenant_id,
            expected_cell_id=expected_cell_id,
        )

    def _load_candidate_scenario_source_v3_in_owner_scope(
        self,
        ref: ArtifactRef,
        *,
        expected_run_id: str,
        expected_tenant_id: str,
        expected_cell_id: str,
        visited_refs: frozenset[tuple[str, str, str, str | None]] = frozenset(),
    ) -> N4CandidateScenarioSourceRecordV3:
        """Replay an exact historical source under its actual persisted job.

        The first parse is only a scope selector. No field from that parse is
        admitted until the normal owner has verified the selected CAS bytes,
        manifest, source/context/declaration and complete lineage. Run, tenant
        and cell are still supplied by the current verified parent occurrence.
        """

        selected = N4CandidateScenarioSourceRecordV3.model_validate(
            read_core_json_artifact(self.store, ref).value
        )
        return self.load_candidate_scenario_source_v3(
            ref,
            expected_run_id=expected_run_id,
            expected_job_id=selected.job_id,
            expected_tenant_id=expected_tenant_id,
            expected_cell_id=expected_cell_id,
            _visited_refs=visited_refs,
        )

    def load_candidate_scenario_source_for_lineage(
        self,
        ref: ArtifactRef,
        *,
        expected_run_id: str,
        expected_tenant_id: str,
        expected_cell_id: str,
        expected_stable_subject_ref: str,
        expected_semantic_identity_hash: str,
        expected_candidate_id: str,
        expected_profile_selection_ref: str,
    ) -> N4CandidateScenarioSourceRecordV3:
        """Reconcile an exact origin against the new proposal's stable semantics."""

        source = self._load_candidate_scenario_source_v3_in_owner_scope(
            ref,
            expected_run_id=expected_run_id,
            expected_tenant_id=expected_tenant_id,
            expected_cell_id=expected_cell_id,
        )
        if (
            source.stable_subject_ref != expected_stable_subject_ref
            or source.semantic_identity_hash != expected_semantic_identity_hash
            or source.candidate.candidate_id != expected_candidate_id
            or source.profile_selection_ref != expected_profile_selection_ref
        ):
            raise ValueError("n4_candidate_scenario_reissue_semantic_lineage_mismatch")
        return source

    def load_candidate_scenario_source_for_reissue(
        self,
        ref: ArtifactRef,
        *,
        expected_run_id: str,
        expected_tenant_id: str,
        expected_cell_id: str,
        expected_candidate_id: str,
        expected_candidate_content_hash: str,
        expected_world_content_hash: str,
        expected_context_job_ref: ArtifactRef,
    ) -> N4CandidateScenarioSourceRecordV3:
        """Resolve the exact prior evaluation source before same-candidate reissue.

        Each prior job is verified in its own owner scope. A new worker cannot
        substitute an arbitrary historical proposal: its persisted candidate,
        atom, world and selected context must all match the selected prior
        evaluation supplied by the already-verified continuation owner.
        """

        source = self._load_candidate_scenario_source_v3_in_owner_scope(
            ref,
            expected_run_id=expected_run_id,
            expected_tenant_id=expected_tenant_id,
            expected_cell_id=expected_cell_id,
        )
        if (
            source.candidate.candidate_id != expected_candidate_id
            or source.candidate.atom.content_hash != expected_candidate_content_hash
            or source.world_model_record_hash != expected_world_content_hash
            or artifact_ref_identity_key(source.source_record.source_record.context_job_ref)
            != artifact_ref_identity_key(expected_context_job_ref)
        ):
            raise ValueError("n4_candidate_scenario_reissue_evaluation_binding_mismatch")
        return source

    def load_candidate_scenario_source_for_n5(
        self,
        ref: ArtifactRef,
        *,
        expected_run_id: str,
        expected_job_id: str,
        expected_tenant_id: str,
        expected_cell_id: str,
    ) -> N4CandidateScenarioSourceRecord:
        """Dispatch a scenario source by its persisted manifest schema version."""
        # Parse the selected raw profile before a manifest-only lookup can hide a
        # malformed-present sidecar as a generic absence or schema failure. The
        # selected payload is still decoded and conformance-checked by its owner.
        manifest = read_core_manifest_profile(self.store, ref)[0]
        schema = manifest.artifact_schema
        if schema is None:
            raise ValueError("n4_candidate_scenario_source_manifest_mismatch")
        if schema.name == _N4_CANDIDATE_SCENARIO_SOURCE_SCHEMA and schema.version == "1.0":
            return self.load_candidate_scenario_source_v1(
                ref,
                expected_run_id=expected_run_id,
                expected_job_id=expected_job_id,
                expected_tenant_id=expected_tenant_id,
                expected_cell_id=expected_cell_id,
            )
        if schema.name == _N4_CANDIDATE_SCENARIO_SOURCE_V2_SCHEMA and schema.version == "2.0":
            return self.load_candidate_scenario_source_v2(
                ref,
                expected_run_id=expected_run_id,
                expected_job_id=expected_job_id,
                expected_tenant_id=expected_tenant_id,
                expected_cell_id=expected_cell_id,
            )
        if schema.name == _N4_CANDIDATE_SCENARIO_SOURCE_V3_SCHEMA and schema.version == "3.0":
            return self.load_candidate_scenario_source_v3(
                ref,
                expected_run_id=expected_run_id,
                expected_job_id=expected_job_id,
                expected_tenant_id=expected_tenant_id,
                expected_cell_id=expected_cell_id,
            )
        raise ValueError("n4_candidate_scenario_source_schema_unsupported")

    def create_candidate_scenario_source_v1(
        self,
        *,
        status: Literal["candidate_unverified", "candidate_limited"],
        job_id: str,
        run_id: str,
        tenant_id: str,
        cell_id: str,
        design_problem_ref: str,
        cycle_problem_ref: str,
        problem: DesignProblem,
        proposal: n4.N4CandidateProposalSource,
        candidate: n4.N4CandidateScenarioProposalCandidate | None,
        profile: CandidateSimulationScenarioProfile,
        profile_config_ref: str,
        candidate_limitation_code: Literal[
            "candidate_scenario_profile_action_not_matched",
            "candidate_scenario_worker_lease_not_current",
            "candidate_scenario_proposal_atom_not_established",
        ]
        | None,
        context_job_ref: ArtifactRef,
        context_hash: str,
        world_model_record_hash: str,
        k_ref_limitation_code: Literal[
            "candidate_scenario_l2_not_consumed",
            "historical_l2_confidence_withheld",
            "full_credal_reference_not_established",
            "full_credal_reference_not_consumed",
        ],
        l2_confidence_vintage: ConfidenceLayerVintage | None,
        credal_reference_payload: None,
        l2_confidence_forwarded: Literal[False],
    ) -> N4CandidateScenarioSourceRecordV1:
        """Issue one immutable proposal-source record through this source owner."""

        payload = {
            "status": status,
            "job_id": job_id,
            "run_id": run_id,
            "tenant_id": tenant_id,
            "cell_id": cell_id,
            "design_problem_ref": design_problem_ref,
            "cycle_problem_ref": cycle_problem_ref,
            "problem": problem,
            "proposal": proposal,
            "candidate": candidate,
            "profile": profile,
            "profile_config_ref": profile_config_ref,
            "candidate_limitation_code": candidate_limitation_code,
            "context_job_ref": context_job_ref,
            "context_hash": context_hash,
            "world_model_record_hash": world_model_record_hash,
            "k_ref_limitation_code": k_ref_limitation_code,
            "l2_confidence_vintage": l2_confidence_vintage,
            "credal_reference_payload": credal_reference_payload,
            "l2_confidence_forwarded": l2_confidence_forwarded,
        }
        draft = N4CandidateScenarioSourceRecordV1.model_construct(
            **payload,
            content_hash="sha256:" + "0" * 64,
        ).model_dump(mode="python", exclude={"content_hash"})
        return N4CandidateScenarioSourceRecordV1.model_validate(
            {**payload, "content_hash": _source_content_hash(draft)}
        )

    def persist_candidate_simulation_input_v2(self, *, input_record: object) -> str:
        """Persist one v2 N5 input through the runtime-supplied artifact store."""

        from polisyos.runtime.quality.candidate_simulation import (
            CandidateSimulationN5InputV2,
        )

        if type(input_record) is not CandidateSimulationN5InputV2:
            raise TypeError("candidate_simulation_n5_input_untyped")
        record = CandidateSimulationN5InputV2.model_validate(input_record.model_dump(mode="python"))
        options = _candidate_simulation_write_options(
            kind=_CANDIDATE_SIMULATION_INPUT_KIND,
            schema_name=record.schema_version,
            schema_version="2.0",
            job_id=record.job_id,
            run_id=record.run_id,
            tenant_id=record.tenant_id,
            cell_id=record.cell_id,
            source_ref=record.n4_source_ref,
        )
        ref = self._writer().put_bytes(canon.to_canonical_bytes(record, _SOURCE_CANON), options)
        return str(ref.artifact_id)

    def persist_candidate_scenario_source_v1(
        self,
        *,
        source_record: object,
    ) -> ArtifactRef:
        """Persist one typed N4 proposal source through the runtime artifact store."""

        if type(source_record) is not N4CandidateScenarioSourceRecordV1:
            raise TypeError("n4_candidate_scenario_source_untyped")
        record = N4CandidateScenarioSourceRecordV1.model_validate(
            source_record.model_dump(mode="python")
        )
        options = _candidate_scenario_source_write_options(
            job_id=record.job_id,
            run_id=record.run_id,
            tenant_id=record.tenant_id,
            cell_id=record.cell_id,
            context_job_ref=record.context_job_ref,
            source_ref=record.design_problem_ref,
        )
        return self._writer().put_bytes(
            canon.to_canonical_bytes(record, _SOURCE_CANON),
            options,
            return_selected_profile=True,
        )

    def load_candidate_scenario_source_v1(
        self,
        ref: ArtifactRef,
        *,
        expected_run_id: str,
        expected_job_id: str,
        expected_tenant_id: str,
        expected_cell_id: str,
    ) -> N4CandidateScenarioSourceRecordV1:
        """Replay the exact selected proposal-source view and its context owner."""

        if not isinstance(ref, ArtifactRef):
            raise ValueError("n4_candidate_scenario_source_selected_ref_required")
        read_core_manifest_profile(self.store, ref)
        if not self.store.verify(ref).ok:
            raise ValueError("n4_candidate_scenario_source_cas_integrity_failed")
        manifest = read_core_manifest_profile(self.store, ref)[0]
        if not _ref_selects_manifest(ref, manifest):
            raise ValueError("n4_candidate_scenario_source_selected_view_mismatch")
        body = self.store.get_bytes(ref)
        artifact_id = str(ref.artifact_id)
        if "sha256:" + hashlib.sha256(body).hexdigest() != artifact_id:
            raise ValueError("n4_candidate_scenario_source_cas_content_mismatch")
        try:
            source = N4CandidateScenarioSourceRecordV1.model_validate(
                (
                    profile_read := read_core_json_artifact(
                        self.store,
                        ref,
                        raw_payload_bytes=body,
                    )
                ).value
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("n4_candidate_scenario_source_record_invalid") from exc
        if (
            manifest.kind != _N4_CANDIDATE_SCENARIO_SOURCE_KIND
            or manifest.media_type != "application/json"
            or manifest.artifact_schema is None
            or manifest.artifact_schema.name != source.schema_version
            or manifest.artifact_schema.version != "1.0"
        ):
            raise ValueError("n4_candidate_scenario_source_manifest_mismatch")
        options = _candidate_scenario_source_write_options(
            job_id=source.job_id,
            run_id=source.run_id,
            tenant_id=source.tenant_id,
            cell_id=source.cell_id,
            context_job_ref=source.context_job_ref,
            source_ref=source.design_problem_ref,
        )
        if not _has_owner_profile(manifest, options):
            raise ValueError("n4_candidate_scenario_source_owner_profile_mismatch")
        if artifact_ref_identity_key(ref) != artifact_ref_identity_key(
            ArtifactRef(
                artifact_id=manifest.artifact_id,
                kind=manifest.kind,
                media_type=manifest.media_type,
                manifest_profile_sha256=(
                    artifacts.artifact_manifest_profile_sha256(manifest)
                    if ref.manifest_profile_sha256 is not None
                    else None
                ),
            )
        ):
            raise ValueError("n4_candidate_scenario_source_selected_view_mismatch")
        if (
            source.run_id != expected_run_id
            or source.job_id != expected_job_id
            or source.tenant_id != expected_tenant_id
            or source.cell_id != expected_cell_id
        ):
            raise ValueError("n4_candidate_scenario_source_identity_mismatch")

        from polisyos.runtime.quality.cycle_substrate import (
            CycleSubstrateContextArtifactOwner,
        )

        context_job = CycleSubstrateContextArtifactOwner(
            store=self.store,
        ).resolve_historical_job_artifact(
            source.context_job_ref,
            problem=source.problem,
            expected_job_id=source.job_id,
            expected_run_id=source.run_id,
            expected_tenant_id=source.tenant_id,
            expected_cell_id=source.cell_id,
        )
        if (
            _canonical_model_content_hash(context_job.problem)
            != _canonical_model_content_hash(source.problem)
            or context_job.design_problem_ref != source.cycle_problem_ref
            or context_job.context.content_hash != source.context_hash
            or context_job.context.world_model_record.content_hash != source.world_model_record_hash
            or source.profile.context_inputs.world_model_record.content_hash
            != source.world_model_record_hash
            or source.profile.context_inputs.intervention_substrate is None
            or context_job.context.intervention_substrate is None
            or source.profile.context_inputs.intervention_substrate.content_hash
            != context_job.context.intervention_substrate.content_hash
        ):
            raise ValueError("n4_candidate_scenario_source_context_binding_mismatch")
        source = _mark_canonical_profile_read(source, profile_read, ref)
        return source

    def persist_candidate_simulation_input_v3(self, *, input_record: object) -> ArtifactRef:
        """Persist N5 input while retaining the selected upstream CAS views."""

        from polisyos.runtime.quality.candidate_simulation import (
            CandidateSimulationN5InputV3,
        )

        if type(input_record) is not CandidateSimulationN5InputV3:
            raise TypeError("candidate_simulation_n5_input_untyped")
        record = CandidateSimulationN5InputV3.model_validate(input_record.model_dump(mode="python"))
        options = _candidate_simulation_write_options(
            kind=_CANDIDATE_SIMULATION_INPUT_KIND,
            schema_name=record.schema_version,
            schema_version="3.0",
            job_id=record.job_id,
            run_id=record.run_id,
            tenant_id=record.tenant_id,
            cell_id=record.cell_id,
            source_ref=str(record.n4_source_ref.artifact_id),
            input_refs=(
                input_ref_from_artifact_ref(record.n4_source_ref, role="n4_source"),
                input_ref_from_artifact_ref(
                    record.context_job_ref, role="cycle_substrate_context_job"
                ),
            ),
        )
        return self._writer().put_bytes(canon.to_canonical_bytes(record, _SOURCE_CANON), options)

    def persist_candidate_simulation_input_v4(
        self,
        *,
        input_record: object,
    ) -> ArtifactRef:
        """Persist the additive proposal-source N5 input with exact CAS views."""

        from polisyos.runtime.quality.candidate_simulation import (
            CandidateSimulationN5InputV4,
        )

        if type(input_record) is not CandidateSimulationN5InputV4:
            raise TypeError("candidate_simulation_n5_input_untyped")
        record = CandidateSimulationN5InputV4.model_validate(input_record.model_dump(mode="python"))
        options = _candidate_simulation_write_options(
            kind=_CANDIDATE_SIMULATION_INPUT_KIND,
            schema_name=record.schema_version,
            schema_version="4.0",
            job_id=record.job_id,
            run_id=record.run_id,
            tenant_id=record.tenant_id,
            cell_id=record.cell_id,
            source_ref=str(record.n4_source_ref.artifact_id),
            input_refs=(
                input_ref_from_artifact_ref(record.n4_source_ref, role="n4_source"),
                input_ref_from_artifact_ref(
                    record.context_job_ref,
                    role="cycle_substrate_context_job",
                ),
            ),
        )
        return self._writer().put_bytes(
            canon.to_canonical_bytes(record, _SOURCE_CANON),
            options,
            return_selected_profile=True,
        )

    def persist_candidate_simulation_input_v5(
        self,
        *,
        input_record: object,
    ) -> ArtifactRef:
        """Persist the declared-model N5 input with every selected CAS view."""
        from polisyos.runtime.quality.candidate_simulation import (
            CandidateSimulationN5InputV5,
        )

        if type(input_record) is not CandidateSimulationN5InputV5:
            raise TypeError("candidate_simulation_n5_input_untyped")
        record = CandidateSimulationN5InputV5.model_validate(input_record.model_dump(mode="python"))
        options = _candidate_simulation_write_options(
            kind=_CANDIDATE_SIMULATION_INPUT_KIND,
            schema_name=record.schema_version,
            schema_version="5.0",
            job_id=record.job_id,
            run_id=record.run_id,
            tenant_id=record.tenant_id,
            cell_id=record.cell_id,
            source_ref=str(record.n4_source_ref.artifact_id),
            input_refs=(
                input_ref_from_artifact_ref(record.n4_source_ref, role="n4_source"),
                input_ref_from_artifact_ref(
                    record.context_job_ref,
                    role="cycle_substrate_context_job",
                ),
                input_ref_from_artifact_ref(
                    record.model_declaration_ref,
                    role="candidate_model_declaration",
                ),
                input_ref_from_artifact_ref(record.ncm_ref, role="candidate_ncm_spec"),
            ),
        )
        return self._writer().put_bytes(
            canon.to_canonical_bytes(record, _SOURCE_CANON),
            options,
            return_selected_profile=True,
        )

    def persist_candidate_simulation_execution_v2(
        self,
        *,
        input_ref: str,
        simulation: object,
        handoff: object,
    ) -> str:
        """Bind an actual persisted N5 result to the exact admitted input."""

        from polisyos.runtime.quality.candidate_simulation import (
            CandidateSimulationContextHandoff,
            CandidateSimulationExecutionV2,
            CandidateSimulationN5InputV2,
        )
        from polisyos.runtime.quality.generation_cycle import SimulationPortObservation

        if type(handoff) is not CandidateSimulationContextHandoff:
            raise TypeError("candidate_simulation_handoff_untyped")
        if type(simulation) is not SimulationPortObservation:
            raise TypeError("candidate_simulation_observation_untyped")
        if (
            simulation.status != "joint_simulated"
            or simulation.simulation_result_ref is None
            or simulation.simulation_ref is None
        ):
            raise ValueError("candidate_simulation_execution_requires_persisted_n5_result")
        input_record = self._load_candidate_simulation_input_v2(input_ref)
        if type(input_record) is not CandidateSimulationN5InputV2:
            raise ValueError("candidate_simulation_input_ref_not_input_record")
        if (
            input_record.context_job_ref != handoff.context_job_ref
            or input_record.job_id != handoff.job_id
            or input_record.run_id != handoff.run_id
            or input_record.tenant_id != handoff.tenant_id
            or input_record.cell_id != handoff.cell_id
            or input_record.profile.content_hash != handoff.profile.content_hash
            or input_record.materialization.context_hash != handoff.context.content_hash
        ):
            raise ValueError("candidate_simulation_execution_handoff_mismatch")
        result_ref = str(simulation.simulation_result_ref.artifact_id)
        if (
            simulation.k_world_ref_before != input_record.materialization.world_model_record_hash
            or simulation.k_world_ref_after != input_record.materialization.world_model_record_hash
        ):
            raise ValueError("candidate_simulation_execution_world_binding_mismatch")
        payload = {
            "schema_version": "policyos.runtime.candidate_simulation.execution.v2",
            "authority_purpose": "candidate_scenario_n5_only",
            "n5_input_ref": input_ref,
            "n4_source_ref": input_record.n4_source_ref,
            "context_job_ref": input_record.context_job_ref,
            "profile_config_ref": input_record.profile_config_ref,
            "job_id": input_record.job_id,
            "run_id": input_record.run_id,
            "tenant_id": input_record.tenant_id,
            "cell_id": input_record.cell_id,
            "original_candidate_id": input_record.original_candidate_id,
            "original_candidate_hash": input_record.original_candidate_hash,
            "original_n4_atom_hash": input_record.original_n4_atom_hash,
            "derived_n5_atom_hash": input_record.materialization.derived_n5_atom.content_hash,
            "problem_ref": input_record.materialization.problem_ref,
            "world_model_record_hash": input_record.materialization.world_model_record_hash,
            "n5_result_ref": result_ref,
            "n5_result_content_hash": simulation.simulation_ref,
            "k_world_ref_before": str(simulation.k_world_ref_before),
            "k_world_ref_after": str(simulation.k_world_ref_after),
        }
        record = CandidateSimulationExecutionV2.model_validate(
            {**payload, "content_hash": gy_content_hash(payload)}
        )
        options = _candidate_simulation_write_options(
            kind=_CANDIDATE_SIMULATION_EXECUTION_KIND,
            schema_name=record.schema_version,
            schema_version="2.0",
            job_id=record.job_id,
            run_id=record.run_id,
            tenant_id=record.tenant_id,
            cell_id=record.cell_id,
            source_ref=record.n4_source_ref,
        )
        ref = self._writer().put_bytes(canon.to_canonical_bytes(record, _SOURCE_CANON), options)
        return str(ref.artifact_id)

    def persist_candidate_simulation_execution_v3(
        self,
        *,
        input_ref: ArtifactRef,
        simulation: object,
        handoff: object,
    ) -> ArtifactRef:
        """Persist N5 result binding with selected input/source/context views."""

        from polisyos.runtime.quality.candidate_simulation import (
            CandidateSimulationContextHandoff,
            CandidateSimulationExecutionV3,
            CandidateSimulationN5InputV3,
        )
        from polisyos.runtime.quality.generation_cycle import SimulationPortObservation

        if type(handoff) is not CandidateSimulationContextHandoff:
            raise TypeError("candidate_simulation_handoff_untyped")
        if type(simulation) is not SimulationPortObservation:
            raise TypeError("candidate_simulation_observation_untyped")
        if (
            simulation.status != "joint_simulated"
            or simulation.simulation_result_ref is None
            or simulation.simulation_ref is None
        ):
            raise ValueError("candidate_simulation_execution_requires_persisted_n5_result")
        input_record = self._load_candidate_simulation_input_v3(input_ref)
        if type(input_record) is not CandidateSimulationN5InputV3:
            raise ValueError("candidate_simulation_input_ref_not_input_record")
        if (
            artifact_ref_identity_key(input_record.context_job_ref)
            != artifact_ref_identity_key(handoff.context_job_ref)
            or input_record.job_id != handoff.job_id
            or input_record.run_id != handoff.run_id
            or input_record.tenant_id != handoff.tenant_id
            or input_record.cell_id != handoff.cell_id
            or input_record.profile.content_hash != handoff.profile.content_hash
            or input_record.materialization.context_hash != handoff.context.content_hash
        ):
            raise ValueError("candidate_simulation_execution_handoff_mismatch")
        if (
            simulation.k_world_ref_before != input_record.materialization.world_model_record_hash
            or simulation.k_world_ref_after != input_record.materialization.world_model_record_hash
        ):
            raise ValueError("candidate_simulation_execution_world_binding_mismatch")
        payload = {
            "schema_version": "policyos.runtime.candidate_simulation.execution.v3",
            "authority_purpose": "candidate_scenario_n5_only",
            "n5_input_ref": input_ref,
            "n4_source_ref": input_record.n4_source_ref,
            "context_job_ref": input_record.context_job_ref,
            "profile_config_ref": input_record.profile_config_ref,
            "job_id": input_record.job_id,
            "run_id": input_record.run_id,
            "tenant_id": input_record.tenant_id,
            "cell_id": input_record.cell_id,
            "original_candidate_id": input_record.original_candidate_id,
            "original_candidate_hash": input_record.original_candidate_hash,
            "original_n4_atom_hash": input_record.original_n4_atom_hash,
            "derived_n5_atom_hash": input_record.materialization.derived_n5_atom.content_hash,
            "problem_ref": input_record.materialization.problem_ref,
            "world_model_record_hash": input_record.materialization.world_model_record_hash,
            "n5_result_ref": simulation.simulation_result_ref,
            "n5_result_content_hash": simulation.simulation_ref,
            "k_world_ref_before": str(simulation.k_world_ref_before),
            "k_world_ref_after": str(simulation.k_world_ref_after),
        }
        record = _validated_content_bound_record(
            CandidateSimulationExecutionV3,
            payload,
        )
        options = _candidate_simulation_write_options(
            kind=_CANDIDATE_SIMULATION_EXECUTION_KIND,
            schema_name=record.schema_version,
            schema_version="3.0",
            job_id=record.job_id,
            run_id=record.run_id,
            tenant_id=record.tenant_id,
            cell_id=record.cell_id,
            source_ref=str(record.n4_source_ref.artifact_id),
            input_refs=(
                input_ref_from_artifact_ref(input_ref, role="n5_input"),
                input_ref_from_artifact_ref(record.n4_source_ref, role="n4_source"),
                input_ref_from_artifact_ref(
                    record.context_job_ref, role="cycle_substrate_context_job"
                ),
                input_ref_from_artifact_ref(record.n5_result_ref, role="n5_result"),
            ),
        )
        return self._writer().put_bytes(canon.to_canonical_bytes(record, _SOURCE_CANON), options)

    def persist_candidate_simulation_execution_v4(
        self,
        *,
        input_ref: ArtifactRef,
        simulation: object,
        handoff: object,
    ) -> ArtifactRef:
        """Persist the N5 result joined to exact proposal source and input views."""

        from polisyos.runtime.quality.candidate_simulation import (
            CandidateSimulationContextHandoff,
            CandidateSimulationExecutionV4,
            CandidateSimulationN5InputV4,
        )
        from polisyos.runtime.quality.generation_cycle import SimulationPortObservation

        if type(handoff) is not CandidateSimulationContextHandoff:
            raise TypeError("candidate_simulation_handoff_untyped")
        if type(simulation) is not SimulationPortObservation:
            raise TypeError("candidate_simulation_observation_untyped")
        if (
            simulation.status != "joint_simulated"
            or simulation.simulation_result_ref is None
            or simulation.simulation_ref is None
        ):
            raise ValueError("candidate_simulation_execution_requires_persisted_n5_result")
        input_record = self._load_candidate_simulation_input_v4(input_ref)
        if type(input_record) is not CandidateSimulationN5InputV4:
            raise ValueError("candidate_simulation_input_ref_not_input_record")
        if (
            artifact_ref_identity_key(input_record.context_job_ref)
            != artifact_ref_identity_key(handoff.context_job_ref)
            or input_record.job_id != handoff.job_id
            or input_record.run_id != handoff.run_id
            or input_record.tenant_id != handoff.tenant_id
            or input_record.cell_id != handoff.cell_id
            or input_record.profile.content_hash != handoff.profile.content_hash
            or input_record.materialization.context_hash != handoff.context.content_hash
        ):
            raise ValueError("candidate_simulation_execution_handoff_mismatch")
        if (
            simulation.k_world_ref_before != input_record.materialization.world_model_record_hash
            or simulation.k_world_ref_after != input_record.materialization.world_model_record_hash
        ):
            raise ValueError("candidate_simulation_execution_world_binding_mismatch")
        payload = {
            "schema_version": "policyos.runtime.candidate_simulation.execution.v4",
            "authority_purpose": "candidate_scenario_n5_only",
            "n5_input_ref": input_ref,
            "n4_source_ref": input_record.n4_source_ref,
            "context_job_ref": input_record.context_job_ref,
            "profile_config_ref": input_record.profile_config_ref,
            "job_id": input_record.job_id,
            "run_id": input_record.run_id,
            "tenant_id": input_record.tenant_id,
            "cell_id": input_record.cell_id,
            "original_candidate_id": input_record.original_candidate_id,
            "original_candidate_hash": input_record.original_candidate_hash,
            "original_n4_atom_hash": input_record.original_n4_atom_hash,
            "derived_n5_atom_hash": input_record.materialization.derived_n5_atom.content_hash,
            "problem_ref": input_record.materialization.problem_ref,
            "world_model_record_hash": input_record.materialization.world_model_record_hash,
            "n5_result_ref": simulation.simulation_result_ref,
            "n5_result_content_hash": simulation.simulation_ref,
            "k_world_ref_before": str(simulation.k_world_ref_before),
            "k_world_ref_after": str(simulation.k_world_ref_after),
        }
        record = _validated_content_bound_record(
            CandidateSimulationExecutionV4,
            payload,
        )
        options = _candidate_simulation_write_options(
            kind=_CANDIDATE_SIMULATION_EXECUTION_KIND,
            schema_name=record.schema_version,
            schema_version="4.0",
            job_id=record.job_id,
            run_id=record.run_id,
            tenant_id=record.tenant_id,
            cell_id=record.cell_id,
            source_ref=str(record.n4_source_ref.artifact_id),
            input_refs=(
                input_ref_from_artifact_ref(input_ref, role="n5_input"),
                input_ref_from_artifact_ref(record.n4_source_ref, role="n4_source"),
                input_ref_from_artifact_ref(
                    record.context_job_ref,
                    role="cycle_substrate_context_job",
                ),
                input_ref_from_artifact_ref(record.n5_result_ref, role="n5_result"),
            ),
        )
        return self._writer().put_bytes(
            canon.to_canonical_bytes(record, _SOURCE_CANON),
            options,
            return_selected_profile=True,
        )

    def persist_candidate_simulation_execution_v5(
        self,
        *,
        input_ref: ArtifactRef,
        simulation: object,
        handoff: object,
    ) -> ArtifactRef:
        """Persist a served N5 result with the complete declared-model lineage."""
        from polisyos.runtime.quality.candidate_simulation import (
            CandidateSimulationContextHandoff,
            CandidateSimulationExecutionV5,
            CandidateSimulationN5InputV5,
        )
        from polisyos.runtime.quality.generation_cycle import SimulationPortObservation

        if type(handoff) is not CandidateSimulationContextHandoff:
            raise TypeError("candidate_simulation_handoff_untyped")
        if type(simulation) is not SimulationPortObservation:
            raise TypeError("candidate_simulation_observation_untyped")
        if (
            simulation.status != "joint_simulated"
            or simulation.simulation_result_ref is None
            or simulation.simulation_ref is None
        ):
            raise ValueError("candidate_simulation_execution_requires_persisted_n5_result")
        input_record = self._load_candidate_simulation_input_v5(input_ref)
        if type(input_record) is not CandidateSimulationN5InputV5:
            raise ValueError("candidate_simulation_input_ref_not_input_record")
        if (
            artifact_ref_identity_key(input_record.context_job_ref)
            != artifact_ref_identity_key(handoff.context_job_ref)
            or input_record.model_declaration_ref != handoff.model_declaration_ref
            or input_record.ncm_ref != handoff.ncm_ref
            or input_record.job_id != handoff.job_id
            or input_record.run_id != handoff.run_id
            or input_record.tenant_id != handoff.tenant_id
            or input_record.cell_id != handoff.cell_id
            or input_record.profile.content_hash != handoff.profile.content_hash
            or input_record.materialization.context_hash != handoff.context.content_hash
        ):
            raise ValueError("candidate_simulation_execution_handoff_mismatch")
        if (
            simulation.k_world_ref_before != input_record.materialization.world_model_record_hash
            or simulation.k_world_ref_after != input_record.materialization.world_model_record_hash
        ):
            raise ValueError("candidate_simulation_execution_world_binding_mismatch")
        payload = {
            "schema_version": "policyos.runtime.candidate_simulation.execution.v5",
            "authority_purpose": "candidate_scenario_n5_only",
            "n5_input_ref": input_ref,
            "n4_source_ref": input_record.n4_source_ref,
            "context_job_ref": input_record.context_job_ref,
            "model_declaration_ref": input_record.model_declaration_ref,
            "ncm_ref": input_record.ncm_ref,
            "profile_config_ref": input_record.profile_config_ref,
            "job_id": input_record.job_id,
            "run_id": input_record.run_id,
            "tenant_id": input_record.tenant_id,
            "cell_id": input_record.cell_id,
            "original_candidate_id": input_record.original_candidate_id,
            "original_candidate_hash": input_record.original_candidate_hash,
            "original_n4_atom_hash": input_record.original_n4_atom_hash,
            "derived_n5_atom_hash": input_record.materialization.derived_n5_atom.content_hash,
            "problem_ref": input_record.materialization.problem_ref,
            "world_model_record_hash": input_record.materialization.world_model_record_hash,
            "n5_result_ref": simulation.simulation_result_ref,
            "n5_result_content_hash": simulation.simulation_ref,
            "k_world_ref_before": str(simulation.k_world_ref_before),
            "k_world_ref_after": str(simulation.k_world_ref_after),
        }
        record = _validated_content_bound_record(
            CandidateSimulationExecutionV5,
            payload,
        )
        options = _candidate_simulation_write_options(
            kind=_CANDIDATE_SIMULATION_EXECUTION_KIND,
            schema_name=record.schema_version,
            schema_version="5.0",
            job_id=record.job_id,
            run_id=record.run_id,
            tenant_id=record.tenant_id,
            cell_id=record.cell_id,
            source_ref=str(record.n4_source_ref.artifact_id),
            input_refs=(
                input_ref_from_artifact_ref(input_ref, role="n5_input"),
                input_ref_from_artifact_ref(record.n4_source_ref, role="n4_source"),
                input_ref_from_artifact_ref(
                    record.context_job_ref,
                    role="cycle_substrate_context_job",
                ),
                input_ref_from_artifact_ref(
                    record.model_declaration_ref,
                    role="candidate_model_declaration",
                ),
                input_ref_from_artifact_ref(record.ncm_ref, role="candidate_ncm_spec"),
                input_ref_from_artifact_ref(
                    record.n5_result_ref,
                    role="n5_result",
                ),
            ),
        )
        return self._writer().put_bytes(
            canon.to_canonical_bytes(record, _SOURCE_CANON),
            options,
            return_selected_profile=True,
        )

    def resolve_candidate_simulation_v2(
        self,
        *,
        ref: str,
        expected_run_id: str,
        expected_job_id: str | None = None,
        expected_tenant_id: str | None = None,
        expected_cell_id: str | None = None,
        require_current_lease: bool = False,
        current_lease_resolver: Callable[[object], bool] | None = None,
    ) -> object:
        """Resolve and replay one purpose-specific v2 input or execution record."""

        from polisyos.runtime.quality.candidate_simulation import (
            CandidateSimulationExecutionV2,
            CandidateSimulationN5InputV2,
        )

        read_core_manifest_profile(self.store, ref)
        if not self.store.verify(ref).ok:
            raise ValueError("candidate_simulation_v2_cas_integrity_failed")
        manifest = read_core_manifest_profile(self.store, ref)[0]
        body = self.store.get_bytes(ref)
        if "sha256:" + hashlib.sha256(body).hexdigest() != ref:
            raise ValueError("candidate_simulation_v2_cas_content_mismatch")
        try:
            payload = (
                profile_read := read_core_json_artifact(self.store, ref, raw_payload_bytes=body)
            ).value
            if manifest.kind == _CANDIDATE_SIMULATION_INPUT_KIND:
                record: object = CandidateSimulationN5InputV2.model_validate(payload)
            elif manifest.kind == _CANDIDATE_SIMULATION_EXECUTION_KIND:
                record = CandidateSimulationExecutionV2.model_validate(payload)
            else:
                raise ValueError("candidate_simulation_v2_manifest_kind_mismatch")
        except (TypeError, ValueError) as exc:
            raise ValueError("candidate_simulation_v2_record_invalid") from exc
        is_input = type(record) is CandidateSimulationN5InputV2
        expected_schema = record.schema_version
        expected_kind = (
            _CANDIDATE_SIMULATION_INPUT_KIND if is_input else _CANDIDATE_SIMULATION_EXECUTION_KIND
        )
        if (
            manifest.kind != expected_kind
            or manifest.media_type != "application/json"
            or manifest.artifact_schema is None
            or manifest.artifact_schema.name != expected_schema
            or manifest.artifact_schema.version != "2.0"
        ):
            raise ValueError("candidate_simulation_v2_manifest_profile_mismatch")
        job_id = record.job_id
        run_id = record.run_id
        tenant_id = record.tenant_id
        cell_id = record.cell_id
        if (
            run_id != expected_run_id
            or (expected_job_id is not None and job_id != expected_job_id)
            or (expected_tenant_id is not None and tenant_id != expected_tenant_id)
            or (expected_cell_id is not None and cell_id != expected_cell_id)
        ):
            raise ValueError("candidate_simulation_v2_identity_mismatch")
        options = _candidate_simulation_write_options(
            kind=expected_kind,
            schema_name=expected_schema,
            schema_version="2.0",
            job_id=job_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            source_ref=record.n4_source_ref,
        )
        if not _has_owner_profile(manifest, options):
            raise ValueError("candidate_simulation_v2_owner_profile_mismatch")
        source = self.load(record.n4_source_ref, run_id=run_id)
        source_candidate = next(
            (
                candidate
                for candidate in source.generation_result.candidates
                if candidate.candidate_id == record.original_candidate_id
                and candidate.atom.content_hash == record.original_n4_atom_hash
            ),
            None,
        )
        if source_candidate is None:
            raise ValueError("candidate_simulation_v2_n4_source_membership_mismatch")
        from polisyos.runtime.quality.cycle_substrate import (
            CycleSubstrateContextArtifactOwner,
        )

        source_problem = source.problem
        context_job = CycleSubstrateContextArtifactOwner(
            store=self.store,
        ).resolve_historical_job_artifact(
            record.context_job_ref,
            problem=source_problem,
            expected_job_id=job_id,
            expected_run_id=run_id,
            expected_tenant_id=tenant_id,
            expected_cell_id=cell_id,
        )
        expected_problem_ref = (
            record.materialization.problem_ref if is_input else record.problem_ref
        )
        expected_context_hash = (
            record.materialization.context_hash if is_input else context_job.context.content_hash
        )
        if (
            context_job.design_problem_ref != expected_problem_ref
            or context_job.context.content_hash != expected_context_hash
            or _canonical_model_content_hash(source_problem)
            != _canonical_model_content_hash(context_job.problem)
            or source.cycle_substrate_context is None
            or source.cycle_substrate_context.content_hash != context_job.context.content_hash
        ):
            raise ValueError("candidate_simulation_v2_context_job_binding_mismatch")
        if not is_input and (
            context_job.context.world_model_record.content_hash != record.world_model_record_hash
        ):
            raise ValueError("candidate_simulation_v2_context_world_binding_mismatch")
        if require_current_lease and (
            current_lease_resolver is None or not current_lease_resolver(record)
        ):
            raise ValueError("candidate_simulation_v2_current_lease_not_established")
        if type(record) is CandidateSimulationExecutionV2:
            input_record = self._load_candidate_simulation_input_v2(record.n5_input_ref)
            if (
                type(input_record) is not CandidateSimulationN5InputV2
                or input_record.n4_source_ref != record.n4_source_ref
                or input_record.context_job_ref != record.context_job_ref
                or input_record.profile_config_ref != record.profile_config_ref
                or input_record.original_candidate_id != record.original_candidate_id
                or input_record.original_candidate_hash != record.original_candidate_hash
                or input_record.original_n4_atom_hash != record.original_n4_atom_hash
                or input_record.materialization.derived_n5_atom.content_hash
                != record.derived_n5_atom_hash
                or input_record.materialization.problem_ref != context_job.design_problem_ref
                or input_record.materialization.context_hash != context_job.context.content_hash
                or input_record.materialization.world_model_record_hash
                != record.world_model_record_hash
            ):
                raise ValueError("candidate_simulation_v2_execution_input_mismatch")
            from polisyos.runtime.quality.generation_cycle import (
                JOINT_SIMULATION_RESULT_ARTIFACT_KIND,
                load_joint_simulation_result,
            )

            result = load_joint_simulation_result(
                {
                    "artifact_id": record.n5_result_ref,
                    "kind": JOINT_SIMULATION_RESULT_ARTIFACT_KIND,
                    "media_type": "application/json",
                },
                store=self.store,
                expected_world_model_record_content_hash=record.world_model_record_hash,
                expected_atom_ids=(input_record.materialization.derived_n5_atom.intervention_id,),
            )
            if result.receipt.payload_hash != record.n5_result_content_hash:
                raise ValueError("candidate_simulation_v2_result_hash_mismatch")
        record = _mark_canonical_profile_read(record, profile_read, ref)
        return record

    def _load_candidate_simulation_input_v2(self, ref: str) -> object:
        """Resolve one v2 input internally through the same owner and store."""

        from polisyos.runtime.quality.candidate_simulation import (
            CandidateSimulationN5InputV2,
        )

        read_core_manifest_profile(self.store, ref)
        if not self.store.verify(ref).ok:
            raise ValueError("candidate_simulation_v2_input_cas_integrity_failed")
        manifest = read_core_manifest_profile(self.store, ref)[0]
        body = self.store.get_bytes(ref)
        if (
            "sha256:" + hashlib.sha256(body).hexdigest() != ref
            or manifest.kind != _CANDIDATE_SIMULATION_INPUT_KIND
            or manifest.media_type != "application/json"
            or manifest.artifact_schema is None
            or manifest.artifact_schema.name != "policyos.runtime.candidate_simulation.n5_input.v2"
            or manifest.artifact_schema.version != "2.0"
        ):
            raise ValueError("candidate_simulation_v2_input_manifest_mismatch")
        record = CandidateSimulationN5InputV2.model_validate(
            (
                profile_read := read_core_json_artifact(
                    self.store,
                    ref,
                    raw_payload_bytes=body,
                )
            ).value
        )
        options = _candidate_simulation_write_options(
            kind=_CANDIDATE_SIMULATION_INPUT_KIND,
            schema_name=record.schema_version,
            schema_version="2.0",
            job_id=record.job_id,
            run_id=record.run_id,
            tenant_id=record.tenant_id,
            cell_id=record.cell_id,
            source_ref=record.n4_source_ref,
        )
        if not _has_owner_profile(manifest, options):
            raise ValueError("candidate_simulation_v2_input_owner_profile_mismatch")
        record = _mark_canonical_profile_read(record, profile_read, ref)
        return record

    def resolve_candidate_simulation_v3(
        self,
        *,
        ref: ArtifactRef,
        expected_run_id: str,
        expected_job_id: str | None = None,
        expected_tenant_id: str | None = None,
        expected_cell_id: str | None = None,
        require_current_lease: bool = False,
        current_lease_resolver: Callable[[object], bool] | None = None,
    ) -> object:
        """Resolve selector-preserving N5 input or execution through its owners."""

        from polisyos.runtime.quality.candidate_simulation import (
            CandidateSimulationExecutionV3,
            CandidateSimulationN5InputV3,
        )

        if not isinstance(ref, ArtifactRef):
            raise ValueError("candidate_simulation_v3_selected_ref_required")
        read_core_manifest_profile(self.store, ref)
        if not self.store.verify(ref).ok:
            raise ValueError("candidate_simulation_v3_cas_integrity_failed")
        manifest = read_core_manifest_profile(self.store, ref)[0]
        if not _ref_selects_manifest(ref, manifest):
            raise ValueError("candidate_simulation_v3_selected_view_mismatch")
        body = self.store.get_bytes(ref)
        artifact_id = str(ref.artifact_id)
        if "sha256:" + hashlib.sha256(body).hexdigest() != artifact_id:
            raise ValueError("candidate_simulation_v3_cas_content_mismatch")
        try:
            payload = (
                profile_read := read_core_json_artifact(self.store, ref, raw_payload_bytes=body)
            ).value
            if manifest.kind == _CANDIDATE_SIMULATION_INPUT_KIND:
                record: object = CandidateSimulationN5InputV3.model_validate(payload)
            elif manifest.kind == _CANDIDATE_SIMULATION_EXECUTION_KIND:
                record = CandidateSimulationExecutionV3.model_validate(payload)
            else:
                raise ValueError("candidate_simulation_v3_manifest_kind_mismatch")
        except (TypeError, ValueError) as exc:
            raise ValueError("candidate_simulation_v3_record_invalid") from exc
        is_input = type(record) is CandidateSimulationN5InputV3
        expected_kind = (
            _CANDIDATE_SIMULATION_INPUT_KIND if is_input else _CANDIDATE_SIMULATION_EXECUTION_KIND
        )
        expected_schema = record.schema_version
        if (
            manifest.kind != expected_kind
            or manifest.media_type != "application/json"
            or manifest.artifact_schema is None
            or manifest.artifact_schema.name != expected_schema
            or manifest.artifact_schema.version != "3.0"
        ):
            raise ValueError("candidate_simulation_v3_manifest_profile_mismatch")
        if artifact_ref_identity_key(ref) != artifact_ref_identity_key(
            ArtifactRef(
                artifact_id=manifest.artifact_id,
                kind=manifest.kind,
                media_type=manifest.media_type,
                manifest_profile_sha256=(
                    artifacts.artifact_manifest_profile_sha256(manifest)
                    if ref.manifest_profile_sha256 is not None
                    else None
                ),
            )
        ):
            raise ValueError("candidate_simulation_v3_selected_view_mismatch")
        options = _candidate_simulation_write_options(
            kind=expected_kind,
            schema_name=expected_schema,
            schema_version="3.0",
            job_id=record.job_id,
            run_id=record.run_id,
            tenant_id=record.tenant_id,
            cell_id=record.cell_id,
            source_ref=str(record.n4_source_ref.artifact_id),
            input_refs=(
                (
                    input_ref_from_artifact_ref(record.n4_source_ref, role="n4_source"),
                    input_ref_from_artifact_ref(
                        record.context_job_ref, role="cycle_substrate_context_job"
                    ),
                )
                if is_input
                else (
                    input_ref_from_artifact_ref(record.n5_input_ref, role="n5_input"),
                    input_ref_from_artifact_ref(record.n4_source_ref, role="n4_source"),
                    input_ref_from_artifact_ref(
                        record.context_job_ref, role="cycle_substrate_context_job"
                    ),
                    input_ref_from_artifact_ref(record.n5_result_ref, role="n5_result"),
                )
            ),
        )
        if not _has_owner_profile(manifest, options):
            raise ValueError("candidate_simulation_v3_owner_profile_mismatch")
        if (
            record.run_id != expected_run_id
            or (expected_job_id is not None and record.job_id != expected_job_id)
            or (expected_tenant_id is not None and record.tenant_id != expected_tenant_id)
            or (expected_cell_id is not None and record.cell_id != expected_cell_id)
        ):
            raise ValueError("candidate_simulation_v3_identity_mismatch")
        source = self.load(record.n4_source_ref, run_id=record.run_id)
        source_candidate = next(
            (
                candidate
                for candidate in source.generation_result.candidates
                if candidate.candidate_id == record.original_candidate_id
                and candidate.atom.content_hash == record.original_n4_atom_hash
            ),
            None,
        )
        if source_candidate is None:
            raise ValueError("candidate_simulation_v3_n4_source_membership_mismatch")
        from polisyos.runtime.quality.cycle_substrate import (
            CycleSubstrateContextArtifactOwner,
        )

        context_job = CycleSubstrateContextArtifactOwner(
            store=self.store
        ).resolve_historical_job_artifact(
            record.context_job_ref,
            problem=source.problem,
            expected_job_id=record.job_id,
            expected_run_id=record.run_id,
            expected_tenant_id=record.tenant_id,
            expected_cell_id=record.cell_id,
        )
        if (
            source.cycle_substrate_context is None
            or source.cycle_substrate_context.content_hash != context_job.context.content_hash
            or _canonical_model_content_hash(source.problem)
            != _canonical_model_content_hash(context_job.problem)
        ):
            raise ValueError("candidate_simulation_v3_context_job_binding_mismatch")
        if is_input:
            if (
                record.materialization.problem_ref != context_job.design_problem_ref
                or record.materialization.context_hash != context_job.context.content_hash
                or record.materialization.world_model_record_hash
                != context_job.context.world_model_record.content_hash
            ):
                raise ValueError("candidate_simulation_v3_input_context_mismatch")
        else:
            if (
                record.problem_ref != context_job.design_problem_ref
                or record.world_model_record_hash
                != context_job.context.world_model_record.content_hash
            ):
                raise ValueError("candidate_simulation_v3_execution_context_mismatch")
        if require_current_lease and (
            current_lease_resolver is None or not current_lease_resolver(record)
        ):
            raise ValueError("candidate_simulation_v3_current_lease_not_established")
        if type(record) is CandidateSimulationExecutionV3:
            input_record = self._load_candidate_simulation_input_v3(record.n5_input_ref)
            if (
                type(input_record) is not CandidateSimulationN5InputV3
                or artifact_ref_identity_key(input_record.n4_source_ref)
                != artifact_ref_identity_key(record.n4_source_ref)
                or artifact_ref_identity_key(input_record.context_job_ref)
                != artifact_ref_identity_key(record.context_job_ref)
                or input_record.profile_config_ref != record.profile_config_ref
                or input_record.original_candidate_id != record.original_candidate_id
                or input_record.original_candidate_hash != record.original_candidate_hash
                or input_record.original_n4_atom_hash != record.original_n4_atom_hash
                or input_record.materialization.derived_n5_atom.content_hash
                != record.derived_n5_atom_hash
                or input_record.materialization.problem_ref != record.problem_ref
                or input_record.materialization.world_model_record_hash
                != record.world_model_record_hash
            ):
                raise ValueError("candidate_simulation_v3_execution_input_mismatch")
            from polisyos.runtime.quality.generation_cycle import (
                JOINT_SIMULATION_RESULT_ARTIFACT_KIND,
                load_joint_simulation_result,
            )

            result = load_joint_simulation_result(
                record.n5_result_ref,
                store=self.store,
                expected_world_model_record_content_hash=record.world_model_record_hash,
                expected_atom_ids=(input_record.materialization.derived_n5_atom.intervention_id,),
            )
            if (
                result.receipt.payload_hash != record.n5_result_content_hash
                or record.n5_result_ref.kind != JOINT_SIMULATION_RESULT_ARTIFACT_KIND
            ):
                raise ValueError("candidate_simulation_v3_result_hash_mismatch")
        record = _mark_canonical_profile_read(record, profile_read, ref)
        return record

    def resolve_candidate_simulation_v4(
        self,
        *,
        ref: ArtifactRef,
        expected_run_id: str,
        expected_job_id: str | None = None,
        expected_tenant_id: str | None = None,
        expected_cell_id: str | None = None,
        require_current_lease: bool = False,
        current_lease_resolver: Callable[[object], bool] | None = None,
    ) -> object:
        """Replay one proposal-profile input or execution with exact selected views."""

        from polisyos.runtime.quality.candidate_simulation import (
            CandidateSimulationExecutionV4,
            CandidateSimulationN5InputV4,
        )

        if not isinstance(ref, ArtifactRef):
            raise ValueError("candidate_simulation_v4_selected_ref_required")
        read_core_manifest_profile(self.store, ref)
        if not self.store.verify(ref).ok:
            raise ValueError("candidate_simulation_v4_cas_integrity_failed")
        manifest = read_core_manifest_profile(self.store, ref)[0]
        if not _ref_selects_manifest(ref, manifest):
            raise ValueError("candidate_simulation_v4_selected_view_mismatch")
        body = self.store.get_bytes(ref)
        if "sha256:" + hashlib.sha256(body).hexdigest() != str(ref.artifact_id):
            raise ValueError("candidate_simulation_v4_cas_content_mismatch")
        try:
            payload = (
                profile_read := read_core_json_artifact(self.store, ref, raw_payload_bytes=body)
            ).value
            if manifest.kind == _CANDIDATE_SIMULATION_INPUT_KIND:
                record: object = CandidateSimulationN5InputV4.model_validate(payload)
            elif manifest.kind == _CANDIDATE_SIMULATION_EXECUTION_KIND:
                record = CandidateSimulationExecutionV4.model_validate(payload)
            else:
                raise ValueError("candidate_simulation_v4_manifest_kind_mismatch")
        except (TypeError, ValueError) as exc:
            raise ValueError("candidate_simulation_v4_record_invalid") from exc
        is_input = type(record) is CandidateSimulationN5InputV4
        expected_kind = (
            _CANDIDATE_SIMULATION_INPUT_KIND if is_input else _CANDIDATE_SIMULATION_EXECUTION_KIND
        )
        if (
            manifest.kind != expected_kind
            or manifest.media_type != "application/json"
            or manifest.artifact_schema is None
            or manifest.artifact_schema.name != record.schema_version
            or manifest.artifact_schema.version != "4.0"
        ):
            raise ValueError("candidate_simulation_v4_manifest_profile_mismatch")
        if artifact_ref_identity_key(ref) != artifact_ref_identity_key(
            ArtifactRef(
                artifact_id=manifest.artifact_id,
                kind=manifest.kind,
                media_type=manifest.media_type,
                manifest_profile_sha256=(
                    artifacts.artifact_manifest_profile_sha256(manifest)
                    if ref.manifest_profile_sha256 is not None
                    else None
                ),
            )
        ):
            raise ValueError("candidate_simulation_v4_selected_view_mismatch")

        options = _candidate_simulation_write_options(
            kind=expected_kind,
            schema_name=record.schema_version,
            schema_version="4.0",
            job_id=record.job_id,
            run_id=record.run_id,
            tenant_id=record.tenant_id,
            cell_id=record.cell_id,
            source_ref=str(record.n4_source_ref.artifact_id),
            input_refs=(
                (
                    input_ref_from_artifact_ref(record.n4_source_ref, role="n4_source"),
                    input_ref_from_artifact_ref(
                        record.context_job_ref,
                        role="cycle_substrate_context_job",
                    ),
                )
                if is_input
                else (
                    input_ref_from_artifact_ref(record.n5_input_ref, role="n5_input"),
                    input_ref_from_artifact_ref(record.n4_source_ref, role="n4_source"),
                    input_ref_from_artifact_ref(
                        record.context_job_ref,
                        role="cycle_substrate_context_job",
                    ),
                    input_ref_from_artifact_ref(record.n5_result_ref, role="n5_result"),
                )
            ),
        )
        if not _has_owner_profile(manifest, options):
            raise ValueError("candidate_simulation_v4_owner_profile_mismatch")
        if (
            record.run_id != expected_run_id
            or (expected_job_id is not None and record.job_id != expected_job_id)
            or (expected_tenant_id is not None and record.tenant_id != expected_tenant_id)
            or (expected_cell_id is not None and record.cell_id != expected_cell_id)
        ):
            raise ValueError("candidate_simulation_v4_identity_mismatch")

        # The N5 input owns the profile. Execution V4 persists only its
        # profile reference, so replay must resolve that exact input before
        # checking source membership.
        input_record = (
            record if is_input else self._load_candidate_simulation_input_v4(record.n5_input_ref)
        )
        if not is_input and (
            type(input_record) is not CandidateSimulationN5InputV4
            or artifact_ref_identity_key(input_record.n4_source_ref)
            != artifact_ref_identity_key(record.n4_source_ref)
            or artifact_ref_identity_key(input_record.context_job_ref)
            != artifact_ref_identity_key(record.context_job_ref)
            or input_record.profile_config_ref != record.profile_config_ref
            or input_record.original_candidate_id != record.original_candidate_id
            or input_record.original_candidate_hash != record.original_candidate_hash
            or input_record.original_n4_atom_hash != record.original_n4_atom_hash
            or input_record.materialization.derived_n5_atom.content_hash
            != record.derived_n5_atom_hash
            or input_record.materialization.problem_ref != record.problem_ref
            or input_record.materialization.world_model_record_hash
            != record.world_model_record_hash
        ):
            raise ValueError("candidate_simulation_v4_execution_input_mismatch")

        source = self.load_candidate_scenario_source_v1(
            record.n4_source_ref,
            expected_run_id=record.run_id,
            expected_job_id=record.job_id,
            expected_tenant_id=record.tenant_id,
            expected_cell_id=record.cell_id,
        )
        if (
            source.candidate is None
            or source.candidate.candidate_id != record.original_candidate_id
            or source.candidate.atom.content_hash != record.original_n4_atom_hash
            or source.candidate.atom.content_hash != record.original_candidate_hash
            or source.profile.content_hash != input_record.profile.content_hash
            or source.profile_config_ref != input_record.profile_config_ref
            or artifact_ref_identity_key(source.context_job_ref)
            != artifact_ref_identity_key(record.context_job_ref)
        ):
            raise ValueError("candidate_simulation_v4_n4_source_membership_mismatch")
        if is_input:
            materialization = record.materialization
            if (
                artifact_ref_identity_key(materialization.n4_source_ref)
                != artifact_ref_identity_key(record.n4_source_ref)
                or artifact_ref_identity_key(materialization.context_job_ref)
                != artifact_ref_identity_key(record.context_job_ref)
                or materialization.profile_hash != source.profile.content_hash
                or materialization.problem_ref != source.cycle_problem_ref
                or materialization.context_hash != source.context_hash
                or materialization.world_model_record_hash != source.world_model_record_hash
                or materialization.original_atom_hash != source.candidate.atom.content_hash
            ):
                raise ValueError("candidate_simulation_v4_input_context_mismatch")
        else:
            from polisyos.runtime.quality.generation_cycle import (
                JOINT_SIMULATION_RESULT_ARTIFACT_KIND,
                load_joint_simulation_result,
            )

            result = load_joint_simulation_result(
                record.n5_result_ref,
                store=self.store,
                expected_world_model_record_content_hash=record.world_model_record_hash,
                expected_atom_ids=(input_record.materialization.derived_n5_atom.intervention_id,),
            )
            if (
                result.receipt.payload_hash != record.n5_result_content_hash
                or record.n5_result_ref.kind != JOINT_SIMULATION_RESULT_ARTIFACT_KIND
            ):
                raise ValueError("candidate_simulation_v4_result_hash_mismatch")
        if require_current_lease and (
            current_lease_resolver is None or not current_lease_resolver(record)
        ):
            raise ValueError("candidate_simulation_v4_current_lease_not_established")
        record = _mark_canonical_profile_read(record, profile_read, ref)
        return record

    def resolve_candidate_simulation_v5(
        self,
        *,
        ref: ArtifactRef,
        expected_run_id: str,
        expected_job_id: str | None = None,
        expected_tenant_id: str | None = None,
        expected_cell_id: str | None = None,
        require_current_lease: bool = False,
        current_lease_resolver: Callable[[object], bool] | None = None,
    ) -> object:
        """Resolve the versioned selected-model input or its N5 execution."""
        return self._resolve_candidate_simulation_v5_record(
            ref=ref,
            expected_run_id=expected_run_id,
            expected_job_id=expected_job_id,
            expected_tenant_id=expected_tenant_id,
            expected_cell_id=expected_cell_id,
            require_current_lease=require_current_lease,
            current_lease_resolver=current_lease_resolver,
        )

    def _resolve_selected_candidate_simulation_v5_pair(
        self,
        *,
        source_ref: ArtifactRef,
        execution_ref: ArtifactRef,
        input_ref: ArtifactRef,
        expected_run_id: str,
        expected_tenant_id: str,
        expected_cell_id: str,
    ) -> tuple[
        N4CandidateScenarioSourceRecordV3,
        object,
        object,
        JointSimulationResult,
    ]:
        """Resolve one selected N4 source and its paired V5 input/execution.

        The source snapshot is created by this repository under the unchanged
        run/tenant/cell and exact selected CAS view. It is shared only between
        the two V5 membership checks in this call; it is not an admission or a
        reusable permission result. The execution result travels with this read
        so its immediate consumer does not reopen the same selected CAS view.
        """
        from polisyos.runtime.quality.candidate_simulation import (
            CandidateSimulationExecutionV5,
            CandidateSimulationN5InputV5,
        )

        source = self.load_candidate_scenario_source_in_owner_scope(
            source_ref,
            expected_run_id=expected_run_id,
            expected_tenant_id=expected_tenant_id,
            expected_cell_id=expected_cell_id,
        )
        if type(source) is not N4CandidateScenarioSourceRecordV3:
            raise ValueError("acquisition_prior_source_semantics_unobserved")

        input_read = self._read_candidate_simulation_v5_record(
            ref=input_ref,
            expected_run_id=expected_run_id,
            expected_job_id=source.job_id,
            expected_tenant_id=expected_tenant_id,
            expected_cell_id=expected_cell_id,
            _source_snapshot=source,
            _source_ref=source_ref,
        )
        input_record = input_read.record
        if type(input_record) is not CandidateSimulationN5InputV5:
            raise ValueError("candidate_simulation_v5_input_record_required")

        execution_read = self._read_candidate_simulation_v5_record(
            ref=execution_ref,
            expected_run_id=expected_run_id,
            expected_job_id=source.job_id,
            expected_tenant_id=expected_tenant_id,
            expected_cell_id=expected_cell_id,
            _source_snapshot=source,
            _source_ref=source_ref,
            _input_snapshot=input_record,
            _input_ref=input_ref,
        )
        execution = execution_read.record
        if type(execution) is not CandidateSimulationExecutionV5:
            raise ValueError("candidate_simulation_v5_execution_record_required")
        if execution_read.result is None:
            raise ValueError("candidate_simulation_v5_execution_result_required")
        return source, execution, input_record, execution_read.result

    def _resolve_candidate_simulation_v5_record(
        self,
        *,
        ref: ArtifactRef,
        expected_run_id: str,
        expected_job_id: str | None = None,
        expected_tenant_id: str | None = None,
        expected_cell_id: str | None = None,
        require_current_lease: bool = False,
        current_lease_resolver: Callable[[object], bool] | None = None,
        _source_snapshot: N4CandidateScenarioSourceRecordV2
        | N4CandidateScenarioSourceRecordV3
        | None = None,
        _source_ref: ArtifactRef | None = None,
        _input_snapshot: object | None = None,
        _input_ref: ArtifactRef | None = None,
    ) -> object:
        """Return the canonical record without exposing its ephemeral result read."""
        return self._read_candidate_simulation_v5_record(
            ref=ref,
            expected_run_id=expected_run_id,
            expected_job_id=expected_job_id,
            expected_tenant_id=expected_tenant_id,
            expected_cell_id=expected_cell_id,
            require_current_lease=require_current_lease,
            current_lease_resolver=current_lease_resolver,
            _source_snapshot=_source_snapshot,
            _source_ref=_source_ref,
            _input_snapshot=_input_snapshot,
            _input_ref=_input_ref,
        ).record

    def _read_candidate_simulation_v5_record(
        self,
        *,
        ref: ArtifactRef,
        expected_run_id: str,
        expected_job_id: str | None = None,
        expected_tenant_id: str | None = None,
        expected_cell_id: str | None = None,
        require_current_lease: bool = False,
        current_lease_resolver: Callable[[object], bool] | None = None,
        _source_snapshot: N4CandidateScenarioSourceRecordV2
        | N4CandidateScenarioSourceRecordV3
        | None = None,
        _source_ref: ArtifactRef | None = None,
        _input_snapshot: object | None = None,
        _input_ref: ArtifactRef | None = None,
        _require_selected_outcome: bool = False,
    ) -> _CandidateSimulationV5RecordRead:
        """Validate one V5 record; only the paired owner path supplies snapshots."""
        import hashlib

        from polisyos.runtime.quality.candidate_simulation import (
            CandidateSimulationExecutionV5,
            CandidateSimulationN5InputV5,
        )

        if not isinstance(ref, ArtifactRef):
            raise ValueError("candidate_simulation_v5_selected_ref_required")
        read_core_manifest_profile(self.store, ref)
        if not self.store.verify(ref).ok:
            raise ValueError("candidate_simulation_v5_cas_integrity_failed")
        manifest = read_core_manifest_profile(self.store, ref)[0]
        if not _ref_selects_manifest(ref, manifest):
            raise ValueError("candidate_simulation_v5_selected_view_mismatch")
        body = self.store.get_bytes(ref)
        if "sha256:" + hashlib.sha256(body).hexdigest() != str(ref.artifact_id):
            raise ValueError("candidate_simulation_v5_cas_content_mismatch")
        try:
            payload = (
                profile_read := read_core_json_artifact(self.store, ref, raw_payload_bytes=body)
            ).value
            if manifest.kind == _CANDIDATE_SIMULATION_INPUT_KIND:
                record: object = CandidateSimulationN5InputV5.model_validate(payload)
            elif manifest.kind == _CANDIDATE_SIMULATION_EXECUTION_KIND:
                record = CandidateSimulationExecutionV5.model_validate(payload)
            else:
                raise ValueError("candidate_simulation_v5_manifest_kind_mismatch")
        except (TypeError, ValueError) as exc:
            raise ValueError("candidate_simulation_v5_record_invalid") from exc
        is_input = type(record) is CandidateSimulationN5InputV5
        expected_kind = (
            _CANDIDATE_SIMULATION_INPUT_KIND if is_input else _CANDIDATE_SIMULATION_EXECUTION_KIND
        )
        if (
            manifest.kind != expected_kind
            or manifest.media_type != "application/json"
            or manifest.artifact_schema is None
            or manifest.artifact_schema.name != record.schema_version
            or manifest.artifact_schema.version != "5.0"
        ):
            raise ValueError("candidate_simulation_v5_manifest_profile_mismatch")
        record_input_refs = (
            (
                input_ref_from_artifact_ref(record.n4_source_ref, role="n4_source"),
                input_ref_from_artifact_ref(
                    record.context_job_ref,
                    role="cycle_substrate_context_job",
                ),
                input_ref_from_artifact_ref(
                    record.model_declaration_ref,
                    role="candidate_model_declaration",
                ),
                input_ref_from_artifact_ref(record.ncm_ref, role="candidate_ncm_spec"),
            )
            if is_input
            else (
                input_ref_from_artifact_ref(record.n5_input_ref, role="n5_input"),
                input_ref_from_artifact_ref(record.n4_source_ref, role="n4_source"),
                input_ref_from_artifact_ref(
                    record.context_job_ref,
                    role="cycle_substrate_context_job",
                ),
                input_ref_from_artifact_ref(
                    record.model_declaration_ref,
                    role="candidate_model_declaration",
                ),
                input_ref_from_artifact_ref(record.ncm_ref, role="candidate_ncm_spec"),
                input_ref_from_artifact_ref(record.n5_result_ref, role="n5_result"),
            )
        )
        options = _candidate_simulation_write_options(
            kind=expected_kind,
            schema_name=record.schema_version,
            schema_version="5.0",
            job_id=record.job_id,
            run_id=record.run_id,
            tenant_id=record.tenant_id,
            cell_id=record.cell_id,
            source_ref=str(record.n4_source_ref.artifact_id),
            input_refs=record_input_refs,
        )
        if not _has_owner_profile(manifest, options):
            raise ValueError("candidate_simulation_v5_owner_profile_mismatch")
        if (
            record.run_id != expected_run_id
            or (expected_job_id is not None and record.job_id != expected_job_id)
            or (expected_tenant_id is not None and record.tenant_id != expected_tenant_id)
            or (expected_cell_id is not None and record.cell_id != expected_cell_id)
        ):
            raise ValueError("candidate_simulation_v5_identity_mismatch")

        # The N5 input owns the profile. Execution V5 persists only its
        # profile reference, so replay must resolve that exact input before
        # checking source membership.
        if is_input:
            if _input_snapshot is not None or _input_ref is not None:
                raise ValueError("candidate_simulation_v5_execution_input_mismatch")
            input_record = record
        elif _input_snapshot is None:
            if _input_ref is not None or (_source_snapshot is not None and _source_ref is None):
                raise ValueError("candidate_simulation_v5_execution_input_mismatch")
            input_read = self._read_candidate_simulation_v5_record(
                ref=record.n5_input_ref,
                expected_run_id=record.run_id,
                expected_job_id=record.job_id,
                expected_tenant_id=record.tenant_id,
                expected_cell_id=record.cell_id,
                _source_snapshot=_source_snapshot,
                _source_ref=_source_ref,
            )
            input_record = input_read.record
            if _source_snapshot is None:
                _source_snapshot = input_read.source
                _source_ref = input_read.input_record.n4_source_ref
        else:
            input_read = _generation_source_read_result(_input_snapshot)
            if (
                type(_input_snapshot) is not CandidateSimulationN5InputV5
                or not isinstance(_input_ref, ArtifactRef)
                or artifact_ref_identity_key(record.n5_input_ref)
                != artifact_ref_identity_key(_input_ref)
                or input_read is None
                or input_read.provenance.selected_artifact_id != str(_input_ref.artifact_id)
                or input_read.provenance.selected_manifest_profile_sha256
                != _input_ref.manifest_profile_sha256
            ):
                raise ValueError("candidate_simulation_v5_execution_input_mismatch")
            input_record = _input_snapshot
        if not is_input and (
            type(input_record) is not CandidateSimulationN5InputV5
            or artifact_ref_identity_key(input_record.n4_source_ref)
            != artifact_ref_identity_key(record.n4_source_ref)
            or artifact_ref_identity_key(input_record.context_job_ref)
            != artifact_ref_identity_key(record.context_job_ref)
            or input_record.model_declaration_ref != record.model_declaration_ref
            or input_record.ncm_ref != record.ncm_ref
            or input_record.profile_config_ref != record.profile_config_ref
            or input_record.original_candidate_id != record.original_candidate_id
            or input_record.original_candidate_hash != record.original_candidate_hash
            or input_record.original_n4_atom_hash != record.original_n4_atom_hash
            or input_record.materialization.derived_n5_atom.content_hash
            != record.derived_n5_atom_hash
            or input_record.materialization.problem_ref != record.problem_ref
            or input_record.materialization.world_model_record_hash
            != record.world_model_record_hash
        ):
            raise ValueError("candidate_simulation_v5_execution_input_mismatch")

        if _source_snapshot is None:
            if _source_ref is not None:
                raise ValueError("candidate_simulation_v5_n4_source_membership_mismatch")
            source = self.load_candidate_scenario_source_for_n5(
                record.n4_source_ref,
                expected_run_id=record.run_id,
                expected_job_id=record.job_id,
                expected_tenant_id=record.tenant_id,
                expected_cell_id=record.cell_id,
            )
        else:
            source_read = _generation_source_read_result(_source_snapshot)
            if (
                not isinstance(_source_ref, ArtifactRef)
                or artifact_ref_identity_key(record.n4_source_ref)
                != artifact_ref_identity_key(_source_ref)
                or source_read is None
                or source_read.provenance.selected_artifact_id != str(_source_ref.artifact_id)
                or source_read.provenance.selected_manifest_profile_sha256
                != _source_ref.manifest_profile_sha256
            ):
                raise ValueError("candidate_simulation_v5_n4_source_membership_mismatch")
            source = _source_snapshot
        source_v2 = (
            source.source_record
            if type(source) is N4CandidateScenarioSourceRecordV3
            else source
            if type(source) is N4CandidateScenarioSourceRecordV2
            else None
        )
        if source_v2 is None:
            raise ValueError("candidate_simulation_v5_n4_source_schema_mismatch")
        source_v1 = source_v2.source_record
        if (
            artifact_ref_identity_key(source_v1.context_job_ref)
            != artifact_ref_identity_key(record.context_job_ref)
            or source_v2.model_declaration_ref != record.model_declaration_ref
            or source_v2.ncm_ref != record.ncm_ref
            or source_v1.profile.content_hash != input_record.profile.content_hash
            or source_v1.profile_config_ref != input_record.profile_config_ref
            or source_v1.candidate is None
            or source_v1.candidate.candidate_id != record.original_candidate_id
            or source_v1.candidate.atom.content_hash != record.original_candidate_hash
            or source_v1.candidate.atom.content_hash != record.original_n4_atom_hash
        ):
            raise ValueError("candidate_simulation_v5_n4_source_membership_mismatch")
        result: JointSimulationResult | None = None
        if is_input:
            materialization = record.materialization
            if (
                artifact_ref_identity_key(materialization.n4_source_ref)
                != artifact_ref_identity_key(record.n4_source_ref)
                or artifact_ref_identity_key(materialization.context_job_ref)
                != artifact_ref_identity_key(record.context_job_ref)
                or materialization.model_declaration_ref != record.model_declaration_ref
                or materialization.ncm_ref != record.ncm_ref
                or materialization.profile_hash != source_v1.profile.content_hash
                or materialization.problem_ref != source_v1.cycle_problem_ref
                or materialization.context_hash != source_v1.context_hash
                or materialization.world_model_record_hash != source_v1.world_model_record_hash
                or materialization.original_atom_hash != source_v1.candidate.atom.content_hash
                or materialization.outcome_variable
                != source_v1.problem.outcome_of_interest.target_variable
            ):
                raise ValueError("candidate_simulation_v5_input_context_mismatch")
        else:
            from polisyos.runtime.quality.generation_cycle import (
                JOINT_SIMULATION_RESULT_ARTIFACT_KIND,
                load_joint_simulation_result,
            )

            result = load_joint_simulation_result(
                record.n5_result_ref,
                store=self.store,
                expected_world_model_record_content_hash=record.world_model_record_hash,
                expected_atom_ids=(input_record.materialization.derived_n5_atom.intervention_id,),
                expected_selected_outcomes=(input_record.outcome_variable,)
                if _require_selected_outcome
                else None,
                expected_receipt_payload_hash=record.n5_result_content_hash
                if _require_selected_outcome
                else None,
            )
            if (
                result.receipt.payload_hash != record.n5_result_content_hash
                or record.n5_result_ref.kind != JOINT_SIMULATION_RESULT_ARTIFACT_KIND
            ):
                raise ValueError("candidate_simulation_v5_result_hash_mismatch")
        if require_current_lease and (
            current_lease_resolver is None or not current_lease_resolver(record)
        ):
            raise ValueError("candidate_simulation_v5_current_lease_not_established")
        record = _mark_canonical_profile_read(record, profile_read, ref)
        return _CandidateSimulationV5RecordRead(record, result, input_record, source)

    def _read_candidate_simulation_v5_numerical_output(
        self,
        *,
        ref: ArtifactRef,
        expected_run_id: str,
        expected_job_id: str,
        expected_tenant_id: str,
        expected_cell_id: str,
    ) -> _CandidateSimulationV5NumericalRead:
        """Reopen one numerical completion without granting currentness or authority."""
        from polisyos.runtime.quality.candidate_simulation import (
            CandidateSimulationExecutionV5,
            CandidateSimulationN5InputV5,
        )
        from polisyos.runtime.quality.cycle_substrate import CycleSubstrateContextArtifactOwner
        from polisyos.runtime.quality.generation_cycle import _joint_simulation_port_outcome

        expected = {
            "expected_run_id": expected_run_id,
            "expected_job_id": expected_job_id,
            "expected_tenant_id": expected_tenant_id,
            "expected_cell_id": expected_cell_id,
        }
        selected_read = self._read_candidate_simulation_v5_record(
            ref=ref, _require_selected_outcome=True, **expected
        )
        execution = selected_read.record
        if type(execution) is not CandidateSimulationExecutionV5:
            raise ValueError("candidate_simulation_v5_numerical_execution_required")
        selected_refs = (
            ref,
            execution.n5_input_ref,
            execution.n4_source_ref,
            execution.n5_result_ref,
        )
        if any(selected.manifest_profile_sha256 is None for selected in selected_refs):
            raise ValueError("candidate_simulation_v5_numerical_selected_view_missing")
        input_record = selected_read.input_record
        if type(input_record) is not CandidateSimulationN5InputV5:
            raise ValueError("candidate_simulation_v5_numerical_input_required")
        source = selected_read.source
        if type(source) not in (
            N4CandidateScenarioSourceRecordV2,
            N4CandidateScenarioSourceRecordV3,
        ):
            raise ValueError("candidate_simulation_v5_numerical_source_required")
        context = CycleSubstrateContextArtifactOwner(
            store=self.store
        ).resolve_historical_job_artifact(
            execution.context_job_ref, problem=source.problem, **expected
        )
        if (
            context.context.world_model_record.content_hash != execution.world_model_record_hash
            or context.context.content_hash != input_record.materialization.context_hash
        ):
            raise ValueError("candidate_simulation_v5_numerical_context_mismatch")
        result = selected_read.result
        if result is None:
            raise ValueError("candidate_simulation_v5_execution_result_required")
        status, blockers = _joint_simulation_port_outcome(result)
        if status != "joint_simulated":
            raise ValueError("candidate_simulation_v5_numerical_result_not_completed")
        return _CandidateSimulationV5NumericalRead(
            execution, input_record, source, result, tuple(blockers)
        )

    def _load_candidate_simulation_input_v5(self, ref: ArtifactRef) -> object:
        """Resolve one exact V5 input and its upstream candidate source."""
        from polisyos.runtime.quality.candidate_simulation import (
            CandidateSimulationN5InputV5,
        )

        if not isinstance(ref, ArtifactRef):
            raise ValueError("candidate_simulation_v5_selected_ref_required")
        read_core_manifest_profile(self.store, ref)
        if not self.store.verify(ref).ok:
            raise ValueError("candidate_simulation_v5_input_cas_integrity_failed")
        body = self.store.get_bytes(ref)
        try:
            record = CandidateSimulationN5InputV5.model_validate(
                (
                    profile_read := read_core_json_artifact(
                        self.store,
                        ref,
                        raw_payload_bytes=body,
                    )
                ).value
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("candidate_simulation_v5_input_invalid") from exc
        resolved = self.resolve_candidate_simulation_v5(
            ref=ref,
            expected_run_id=record.run_id,
            expected_job_id=record.job_id,
            expected_tenant_id=record.tenant_id,
            expected_cell_id=record.cell_id,
        )
        resolved_read = _generation_source_read_result(resolved)
        if (
            resolved_read is None
            or resolved_read.provenance.canon_read_status != profile_read.status
            or resolved_read.provenance.selected_artifact_id != str(ref.artifact_id)
            or resolved_read.provenance.selected_manifest_profile_sha256
            != ref.manifest_profile_sha256
        ):
            raise ValueError("candidate_simulation_v5_input_read_outcome_mismatch")
        return _mark_canonical_profile_read(resolved, profile_read, ref)

    def _load_candidate_simulation_input_v4(self, ref: ArtifactRef) -> object:
        """Load one v4 input only after the shared resolver replays its lineage."""

        from polisyos.runtime.quality.candidate_simulation import (
            CandidateSimulationN5InputV4,
        )

        if not isinstance(ref, ArtifactRef):
            raise ValueError("candidate_simulation_v4_selected_ref_required")
        read_core_manifest_profile(self.store, ref)
        if not self.store.verify(ref).ok:
            raise ValueError("candidate_simulation_v4_input_cas_integrity_failed")
        manifest = read_core_manifest_profile(self.store, ref)[0]
        if not _ref_selects_manifest(ref, manifest):
            raise ValueError("candidate_simulation_v4_input_selected_view_mismatch")
        body = self.store.get_bytes(ref)
        try:
            record = CandidateSimulationN5InputV4.model_validate(
                (
                    profile_read := read_core_json_artifact(
                        self.store,
                        ref,
                        raw_payload_bytes=body,
                    )
                ).value
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("candidate_simulation_v4_input_invalid") from exc
        resolved = self.resolve_candidate_simulation_v4(
            ref=ref,
            expected_run_id=record.run_id,
            expected_job_id=record.job_id,
            expected_tenant_id=record.tenant_id,
            expected_cell_id=record.cell_id,
        )
        resolved_read = _generation_source_read_result(resolved)
        if (
            resolved_read is None
            or resolved_read.provenance.canon_read_status != profile_read.status
            or resolved_read.provenance.selected_artifact_id != str(ref.artifact_id)
            or resolved_read.provenance.selected_manifest_profile_sha256
            != ref.manifest_profile_sha256
        ):
            raise ValueError("candidate_simulation_v4_input_read_outcome_mismatch")
        return _mark_canonical_profile_read(resolved, profile_read, ref)

    def _load_candidate_simulation_input_v3(self, ref: ArtifactRef) -> object:
        """Load one exact typed N5 input view through its persistence owner."""

        from polisyos.runtime.quality.candidate_simulation import (
            CandidateSimulationN5InputV3,
        )

        if not isinstance(ref, ArtifactRef):
            raise ValueError("candidate_simulation_v3_selected_ref_required")
        read_core_manifest_profile(self.store, ref)
        if not self.store.verify(ref).ok:
            raise ValueError("candidate_simulation_v3_input_cas_integrity_failed")
        manifest = read_core_manifest_profile(self.store, ref)[0]
        if not _ref_selects_manifest(ref, manifest):
            raise ValueError("candidate_simulation_v3_input_selected_view_mismatch")
        body = self.store.get_bytes(ref)
        if "sha256:" + hashlib.sha256(body).hexdigest() != str(ref.artifact_id):
            raise ValueError("candidate_simulation_v3_input_cas_content_mismatch")
        record = CandidateSimulationN5InputV3.model_validate(
            (
                profile_read := read_core_json_artifact(
                    self.store,
                    ref,
                    raw_payload_bytes=body,
                )
            ).value
        )
        if (
            manifest.kind != _CANDIDATE_SIMULATION_INPUT_KIND
            or manifest.media_type != "application/json"
            or manifest.artifact_schema is None
            or manifest.artifact_schema.name != record.schema_version
            or manifest.artifact_schema.version != "3.0"
        ):
            raise ValueError("candidate_simulation_v3_input_manifest_mismatch")
        options = _candidate_simulation_write_options(
            kind=_CANDIDATE_SIMULATION_INPUT_KIND,
            schema_name=record.schema_version,
            schema_version="3.0",
            job_id=record.job_id,
            run_id=record.run_id,
            tenant_id=record.tenant_id,
            cell_id=record.cell_id,
            source_ref=str(record.n4_source_ref.artifact_id),
            input_refs=(
                input_ref_from_artifact_ref(record.n4_source_ref, role="n4_source"),
                input_ref_from_artifact_ref(
                    record.context_job_ref, role="cycle_substrate_context_job"
                ),
            ),
        )
        if not _has_owner_profile(manifest, options):
            raise ValueError("candidate_simulation_v3_input_owner_profile_mismatch")
        if artifact_ref_identity_key(ref) != artifact_ref_identity_key(
            ArtifactRef(
                artifact_id=manifest.artifact_id,
                kind=manifest.kind,
                media_type=manifest.media_type,
                manifest_profile_sha256=(
                    artifacts.artifact_manifest_profile_sha256(manifest)
                    if ref.manifest_profile_sha256 is not None
                    else None
                ),
            )
        ):
            raise ValueError("candidate_simulation_v3_input_selected_view_mismatch")
        record = _mark_canonical_profile_read(record, profile_read, ref)
        return record

    def persist_candidate_proposal(
        self,
        *,
        job_id: str,
        run_id: str,
        tenant_id: str,
        cell_id: str,
        raw_request: str,
        problem: DesignProblem,
        proposal: n4.N4CandidateProposalSource,
        simulation_disposition: N4CandidateProposalSimulationDisposition | None = None,
        nl_preflight_cost_events: Sequence[AgentPipelineCostEvent] = (),
        n4_generation_cost_events: Sequence[AgentPipelineCostEvent] = (),
        core_run_id: str | None = None,
        control_job_attempt: int | None = None,
    ) -> artifacts.ArtifactRef:
        """Persist current N4 output, traced producer events, and Core-run binding."""
        if simulation_disposition is not None:
            simulation_disposition = N4CandidateProposalSimulationDisposition.model_validate(
                simulation_disposition.model_dump(mode="python")
            )
        if problem.nl_provenance.raw_request != raw_request:
            raise ValueError("n4_candidate_proposal_request_mismatch")
        _assert_n4_candidate_problem_owner_context(
            problem,
            job_id=job_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        problem_ref = gy_content_hash(problem.model_dump(mode="json"))
        if proposal.design_problem_ref != problem_ref:
            raise ValueError("n4_candidate_proposal_problem_mismatch")
        seen_events: dict[str, AgentPipelineCostEvent] = {}

        def normalize_events(
            rows: Sequence[AgentPipelineCostEvent],
        ) -> tuple[AgentPipelineCostEvent, ...]:
            normalized: list[AgentPipelineCostEvent] = []
            for raw_event in rows:
                event_payload = (
                    raw_event.model_dump(mode="python")
                    if isinstance(raw_event, AgentPipelineCostEvent)
                    else raw_event
                )
                event = AgentPipelineCostEvent.model_validate(event_payload)
                previous = seen_events.get(event.event_id)
                if previous is not None:
                    if previous != event:
                        raise ValueError("n4_candidate_proposal_cost_event_identity_conflict")
                    continue
                seen_events[event.event_id] = event
                normalized.append(event)
            return tuple(normalized)

        normalized_preflight_events = normalize_events(nl_preflight_cost_events)
        normalized_n4_events = normalize_events(n4_generation_cost_events)
        payload = {
            "job_id": job_id,
            "run_id": run_id,
            "tenant_id": tenant_id,
            "cell_id": cell_id,
            "request_hash": "sha256:" + hashlib.sha256(raw_request.encode("utf-8")).hexdigest(),
            "design_problem_ref": problem_ref,
            "problem": problem,
            "proposal": proposal,
            "nl_preflight_cost_events": normalized_preflight_events,
            "n4_generation_cost_events": normalized_n4_events,
            "simulation_disposition": simulation_disposition,
            "core_run_id": core_run_id,
            "control_job_attempt": control_job_attempt,
        }
        draft = N4CandidateProposalRecordV3.model_construct(
            **payload,
            content_hash="sha256:" + "0" * 64,
        ).model_dump(mode="python", exclude={"content_hash"})
        draft["content_hash"] = _source_content_hash(draft)
        artifact = N4CandidateProposalRecordV3.model_validate(draft)
        body = canon.to_canonical_bytes(artifact, _SOURCE_CANON)
        return self._writer().put_bytes(
            body,
            _n4_candidate_proposal_v3_write_options(artifact),
            return_selected_profile=True,
        )

    def load_candidate_proposal(
        self,
        ref: artifacts.ArtifactRef | N4CandidateProposalLocator | Mapping[str, Any],
        *,
        job_id: str,
        run_id: str,
        tenant_id: str,
        cell_id: str,
        raw_request: str,
    ) -> (
        N4CandidateProposalRecord
        | N4CandidateProposalSimulationRecord
        | N4CandidateProposalRecordV3
    ):
        """Verify exact bytes, owner profile, and served job/tenant identity."""
        locator = (
            ref
            if isinstance(ref, N4CandidateProposalLocator)
            else N4CandidateProposalLocator(artifact_ref=ref)
            if isinstance(ref, artifacts.ArtifactRef)
            else N4CandidateProposalLocator.model_validate(ref)
        )
        artifact_ref = locator.artifact_ref
        # Preserve the exact manifest-profile selection through every Core read.
        selected_ref = artifact_ref
        # Parse the raw selected profile before integrity/manifest readers can
        # collapse a malformed-present sidecar into a generic manifest failure.
        read_core_manifest_profile(self.store, selected_ref)
        if not self.store.verify(selected_ref).ok:
            raise ValueError("n4_candidate_proposal_cas_integrity_failed")
        profile_read = read_core_json_artifact(self.store, selected_ref)
        manifest = self.store.get_manifest(selected_ref)
        body = profile_read.raw_payload_bytes
        if "sha256:" + hashlib.sha256(body).hexdigest() != str(artifact_ref.artifact_id):
            raise ValueError("n4_candidate_proposal_cas_content_mismatch")
        payload = profile_read.value
        schema_name = (
            manifest.artifact_schema.name if manifest.artifact_schema is not None else None
        )
        if schema_name == N4_CANDIDATE_PROPOSAL_SCHEMA:
            if not _has_n4_candidate_proposal_owner_profile(manifest):
                raise ValueError("n4_candidate_proposal_owner_profile_mismatch")
            artifact = N4CandidateProposalRecord.model_validate(payload)
        elif schema_name == N4_CANDIDATE_PROPOSAL_V2_SCHEMA:
            if not _has_n4_candidate_proposal_v2_owner_profile(manifest):
                raise ValueError("n4_candidate_proposal_owner_profile_mismatch")
            artifact = N4CandidateProposalSimulationRecord.model_validate(payload)
        elif schema_name == N4_CANDIDATE_PROPOSAL_V3_SCHEMA:
            artifact = N4CandidateProposalRecordV3.model_validate(payload)
            if not _has_n4_candidate_proposal_v3_owner_profile(manifest, artifact):
                raise ValueError("n4_candidate_proposal_owner_profile_mismatch")
        else:
            raise ValueError("n4_candidate_proposal_owner_profile_mismatch")
        artifact = _mark_canonical_profile_read(artifact, profile_read, selected_ref)
        expected = {
            "job_id": job_id,
            "run_id": run_id,
            "tenant_id": tenant_id,
            "cell_id": cell_id,
            "request_hash": "sha256:" + hashlib.sha256(raw_request.encode("utf-8")).hexdigest(),
        }
        for field_name, value in expected.items():
            if getattr(artifact, field_name) != value:
                label = "tenant" if field_name == "tenant_id" else field_name.removesuffix("_id")
                raise ValueError(f"n4_candidate_proposal_{label}_binding_mismatch")
        selection_ref = problem_framing_selection_ref(artifact.problem)
        if selection_ref is not None:
            reopened = ProblemFramingRepository(self.store).read_selected_problem(
                selection_ref, tenant_id=tenant_id, cell_id=cell_id, job_id=job_id, run_id=run_id
            )
            if reopened != artifact.problem:
                raise ValueError("n4_candidate_proposal_framing_binding_mismatch")
        return artifact

    def load_candidate_proposal_for_served_job(
        self,
        ref: artifacts.ArtifactRef | N4CandidateProposalLocator | Mapping[str, Any],
        *,
        job_id: str,
        run_id: str,
        tenant_id: str,
        cell_id: str,
        raw_request: str,
    ) -> (
        N4CandidateProposalRecord
        | N4CandidateProposalSimulationRecord
        | N4CandidateProposalRecordV3
    ):
        """Admit a current served proposal only when inner provenance matches its owner.

        Historical v1 proposals remain byte-exact; current workers use this
        owner-reconciling boundary before consuming either proposal schema.
        """
        artifact = self.load_candidate_proposal(
            ref,
            job_id=job_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            raw_request=raw_request,
        )
        _assert_n4_candidate_problem_owner_context(
            artifact.problem,
            job_id=job_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        return artifact

    def load_candidate_proposal_projection_for_served_job(
        self,
        locator: (
            N4CandidateProposalLocator | N4CandidateScenarioSourceLocator | Mapping[str, Any]
        ),
        *,
        job_id: str,
        run_id: str,
        tenant_id: str,
        cell_id: str,
        raw_request: str,
        expected_design_problem: DesignProblem | None = None,
    ) -> (
        N4CandidateProposalRecord
        | N4CandidateProposalSimulationRecord
        | N4CandidateProposalRecordV3
        | N4CandidateScenarioSourceRecord
    ):
        """Dispatch the existing progress pointer to its exact N4 source owner."""

        typed_locator: N4CandidateProposalLocator | N4CandidateScenarioSourceLocator
        if (
            type(locator) is N4CandidateProposalLocator
            or type(locator) is N4CandidateScenarioSourceLocator
        ):
            typed_locator = locator
        elif isinstance(locator, Mapping):
            schema_version = locator.get("schema_version")
            if schema_version == N4_CANDIDATE_PROPOSAL_LOCATOR_SCHEMA:
                typed_locator = N4CandidateProposalLocator.model_validate(locator)
            elif schema_version == N4_CANDIDATE_SCENARIO_SOURCE_LOCATOR_SCHEMA:
                typed_locator = N4CandidateScenarioSourceLocator.model_validate(locator)
            else:
                raise ValueError("n4_candidate_proposal_locator_schema_unsupported")
        else:
            raise TypeError("n4_candidate_proposal_locator_untyped")

        if type(typed_locator) is N4CandidateProposalLocator:
            artifact = self.load_candidate_proposal_for_served_job(
                typed_locator,
                job_id=job_id,
                run_id=run_id,
                tenant_id=tenant_id,
                cell_id=cell_id,
                raw_request=raw_request,
            )
            if expected_design_problem is not None and (
                _canonical_model_content_hash(artifact.problem)
                != _canonical_model_content_hash(expected_design_problem)
            ):
                raise ValueError("n4_candidate_proposal_projection_problem_mismatch")
            return artifact

        artifact = self.load_candidate_scenario_source_for_n5(
            typed_locator.artifact_ref,
            expected_run_id=run_id,
            expected_job_id=job_id,
            expected_tenant_id=tenant_id,
            expected_cell_id=cell_id,
        )
        if artifact.problem.nl_provenance.raw_request != raw_request:
            raise ValueError("n4_candidate_scenario_projection_request_mismatch")
        if expected_design_problem is not None and (
            _canonical_model_content_hash(artifact.problem)
            != _canonical_model_content_hash(expected_design_problem)
        ):
            raise ValueError("n4_candidate_scenario_projection_problem_mismatch")
        return artifact

    def persist(
        self,
        *,
        run_id: str,
        cycle_index: int,
        problem: DesignProblem,
        organ: n4.DesignGenerationOrganRun,
        execution_scope: ExecutionScope = "production",
    ) -> str:
        """Persist original producer objects once; never recover them from summaries."""
        return str(
            self.persist_ref(
                run_id=run_id,
                cycle_index=cycle_index,
                problem=problem,
                organ=organ,
                execution_scope=execution_scope,
            ).artifact_id
        )

    def persist_ref(
        self,
        *,
        run_id: str,
        cycle_index: int,
        problem: DesignProblem,
        organ: n4.DesignGenerationOrganRun,
        execution_scope: ExecutionScope = "production",
        job_id: str | None = None,
        expected_run_id: str | None = None,
        tenant_id: str | None = None,
        cell_id: str | None = None,
        context_job_ref: ArtifactRef | None = None,
        profile_ref: ArtifactRef | None = None,
        n4_child_profile_family_ref: ArtifactRef | None = None,
        return_selected_profile: bool = False,
    ) -> ArtifactRef:
        """Persist original N4 bytes and return the exact owner-selected view.

        When the caller is serving a natural-language job, the optional job
        identity binds the source view to that job's run and tenant. Existing
        non-served callers retain the historical unscoped source profile.
        """

        scope = (job_id, tenant_id, cell_id)
        if any(value is not None for value in scope) and not all(
            isinstance(value, str) and value.strip() for value in scope
        ):
            raise ValueError("generation_source_job_scope_incomplete")
        if expected_run_id is not None and (
            not isinstance(expected_run_id, str) or not expected_run_id.strip()
        ):
            raise ValueError("generation_source_expected_run_id_invalid")
        if (context_job_ref is None) != (profile_ref is None):
            raise ValueError("generation_source_generic_profile_input_pair_incomplete")
        if context_job_ref is not None:
            if not all(value is not None for value in scope):
                raise ValueError("generation_source_generic_profile_scope_incomplete")
            if (
                type(context_job_ref) is not ArtifactRef
                or context_job_ref.kind != "runtime.quality.cycle_substrate_context_job"
                or context_job_ref.media_type != "application/json"
                or type(profile_ref) is not ArtifactRef
                or profile_ref.kind != "runtime.quality.generic_cycle_simulation_profile"
                or profile_ref.media_type != "application/json"
            ):
                raise ValueError("generation_source_generic_profile_input_ref_invalid")

        if n4_child_profile_family_ref is not None and (
            context_job_ref is None
            or type(n4_child_profile_family_ref) is not ArtifactRef
            or n4_child_profile_family_ref.kind
            != "runtime.quality.generic_cycle_simulation_child_profile_family"
            or n4_child_profile_family_ref.media_type != "application/json"
        ):
            raise ValueError("generation_source_generic_child_family_input_ref_invalid")
        replay = None
        pages = None
        reference = organ.credal_reference
        if reference is not None:
            from polisyos.runtime.quality.credal_replay import (
                persist_credal_replay_pages,
                requires_paged_credal_replay,
            )
            from polisyos.runtime.quality.promotion_sequence import _CredalReferenceReplayRecord

            if requires_paged_credal_replay(reference):
                pages = persist_credal_replay_pages(reference, self._writer())
                replay = pages.model_dump(mode="python")
            else:
                replay = _CredalReferenceReplayRecord.from_reference(reference).model_dump(
                    mode="python"
                )
        payload = {
            "run_id": run_id,
            "cycle_index": cycle_index,
            "problem": problem,
            "execution_scope": execution_scope,
            **_organ_source_payload(organ, replay=replay),
        }
        if organ.native_retained_candidate_origin is not None:
            if expected_run_id is None or not all(value is not None for value in scope):
                raise ValueError("native_retained_candidate_current_scope_missing")
            payload["schema_version"] = NATIVE_REQUALIFIED_SOURCE_SCHEMA
        elif type(organ.selected_program_graph_linkage) is n4.N4SelectedProgramGraphLinkageV2:
            payload["schema_version"] = NATIVE_SOURCE_SCHEMA
        draft = GenerationSourceHandoff.model_construct(
            **payload,
            synthetic=True
            if execution_scope == "contract_testing" or _has_synthetic_source(payload)
            else None,
            content_hash="sha256:" + "0" * 64,
        ).model_dump(mode="python", exclude={"content_hash"})
        draft["content_hash"] = _source_content_hash(draft)
        artifact = GenerationSourceHandoff.model_validate(
            draft, context=_ReplayReadContext(self.store)
        )
        if artifact.selected_program_graph_linkage is not None:
            self._verify_selected_program_graph_source(
                artifact,
                context_job_ref=context_job_ref,
                profile_ref=profile_ref,
                job_id=job_id,
                profile_run_id=expected_run_id or run_id,
                tenant_id=tenant_id,
                cell_id=cell_id,
            )
        self._verify_native_retained_candidate(
            artifact,
            job_id=job_id,
            run_id=expected_run_id or run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        body = canon.to_canonical_bytes(artifact, _SOURCE_CANON)
        options = _handoff_write_options(
            artifact,
            job_id=job_id,
            run_id=expected_run_id or run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            context_job_ref=context_job_ref,
            profile_ref=profile_ref,
            n4_child_profile_family_ref=n4_child_profile_family_ref,
        )
        self._verify_current_native_retained_candidate(
            artifact,
            job_id=job_id,
            run_id=expected_run_id or run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        ref = self._writer().put_bytes(
            body,
            options,
            return_selected_profile=return_selected_profile or bool(options.inputs),
        )
        self._verify_current_native_retained_candidate(
            artifact,
            job_id=job_id,
            run_id=expected_run_id or run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        if options.inputs and ref.manifest_profile_sha256 is None:
            raise ValueError("generation_source_generic_selected_profile_not_returned")
        if artifact.selected_program_graph_linkage is not None or pages is not None:
            readback = self.load(
                ref,
                run_id=run_id,
                expected_run_id=expected_run_id,
                expected_job_id=job_id,
                expected_tenant_id=tenant_id,
                expected_cell_id=cell_id,
                context_job_ref=context_job_ref,
                profile_ref=profile_ref,
                n4_child_profile_family_ref=n4_child_profile_family_ref,
            )
            if readback.content_hash != artifact.content_hash:
                raise ValueError("generation_source_selected_program_graph_readback_mismatch")
        return ref

    def load(
        self,
        ref: ArtifactRef | str,
        *,
        run_id: str,
        expected_run_id: str | None = None,
        expected_job_id: str | None = None,
        expected_tenant_id: str | None = None,
        expected_cell_id: str | None = None,
        context_job_ref: ArtifactRef | None = None,
        profile_ref: ArtifactRef | None = None,
        n4_child_profile_family_ref: ArtifactRef | None = None,
    ) -> GenerationSourceHandoff:
        """Verify Core custody, exact typed source and its canonical run binding."""
        scope = (expected_job_id, expected_tenant_id, expected_cell_id)
        if any(value is not None for value in scope) and not all(
            isinstance(value, str) and value.strip() for value in scope
        ):
            raise ValueError("generation_source_expected_job_scope_incomplete")
        if expected_run_id is not None and (
            not isinstance(expected_run_id, str) or not expected_run_id.strip()
        ):
            raise ValueError("generation_source_expected_run_id_invalid")
        if (context_job_ref is None) != (profile_ref is None):
            raise ValueError("generation_source_generic_profile_input_pair_incomplete")
        if context_job_ref is not None:
            if expected_job_id is None or expected_tenant_id is None or expected_cell_id is None:
                raise ValueError("generation_source_generic_profile_scope_incomplete")
            if (
                type(context_job_ref) is not ArtifactRef
                or context_job_ref.kind != "runtime.quality.cycle_substrate_context_job"
                or context_job_ref.media_type != "application/json"
                or type(profile_ref) is not ArtifactRef
                or profile_ref.kind != "runtime.quality.generic_cycle_simulation_profile"
                or profile_ref.media_type != "application/json"
            ):
                raise ValueError("generation_source_generic_profile_input_ref_invalid")
        if n4_child_profile_family_ref is not None and (
            context_job_ref is None
            or type(n4_child_profile_family_ref) is not ArtifactRef
            or n4_child_profile_family_ref.kind
            != "runtime.quality.generic_cycle_simulation_child_profile_family"
            or n4_child_profile_family_ref.media_type != "application/json"
        ):
            raise ValueError("generation_source_generic_child_family_input_ref_invalid")
        artifact_id = str(ref.artifact_id) if isinstance(ref, ArtifactRef) else ref
        # Establish malformed-present versus absent before `verify` or the typed
        # manifest accessor can reject the selected sidecar generically.
        read_core_manifest_profile(self.store, ref)
        if not self.store.verify(ref).ok:
            raise ValueError("generation_source_cas_integrity_failed")
        profile_read = read_core_json_artifact(self.store, ref)
        manifest = self.store.get_manifest(ref)
        if isinstance(ref, ArtifactRef) and not _ref_selects_manifest(ref, manifest):
            raise ValueError("generation_source_selected_view_mismatch")
        body = profile_read.raw_payload_bytes
        if "sha256:" + hashlib.sha256(body).hexdigest() != artifact_id:
            raise ValueError("generation_source_cas_content_mismatch")

        def require_owner(source: GenerationSourceHandoff) -> None:
            if source.run_id != run_id:
                raise ValueError("generation_source_run_mismatch")
            if source.native_retained_candidate_origin is not None and expected_run_id is None:
                raise ValueError("native_retained_candidate_current_scope_missing")
            owner_options = _handoff_write_options(
                source,
                job_id=expected_job_id,
                run_id=expected_run_id or run_id,
                tenant_id=expected_tenant_id,
                cell_id=expected_cell_id,
                context_job_ref=context_job_ref,
                profile_ref=profile_ref,
                n4_child_profile_family_ref=n4_child_profile_family_ref,
            )
            if not _has_owner_profile(manifest, owner_options):
                raise ValueError("generation_source_owner_profile_mismatch")

        artifact = GenerationSourceHandoff.model_validate(
            profile_read.value, context=_ReplayReadContext(self.store, require_owner)
        )
        artifact = _mark_canonical_profile_read(artifact, profile_read, ref)
        if artifact.selected_program_graph_linkage is not None:
            self._verify_selected_program_graph_source(
                artifact,
                context_job_ref=context_job_ref,
                profile_ref=profile_ref,
                job_id=expected_job_id,
                profile_run_id=expected_run_id or run_id,
                tenant_id=expected_tenant_id,
                cell_id=expected_cell_id,
            )
        self._verify_native_retained_candidate(
            artifact,
            job_id=expected_job_id,
            run_id=expected_run_id or run_id,
            tenant_id=expected_tenant_id,
            cell_id=expected_cell_id,
        )
        return artifact

    def persist_candidate_credal_source_attempt(
        self,
        *,
        n4_source_ref: ArtifactRef,
        source_run_id: str,
        job_id: str,
        run_id: str,
        tenant_id: str,
        cell_id: str,
        problem: DesignProblem,
        context: CycleSubstrateContext,
        context_job_ref: ArtifactRef,
        profile_ref: ArtifactRef,
        profile_id: str,
        profile_selection_ref: str,
        n4_child_profile_family_ref: ArtifactRef | None = None,
    ) -> ArtifactRef | None:
        """Persist a no-reference terminal source as candidate-only typed history.

        This writer is available only to the explicit contract-testing runtime
        configuration. It never stores a CredalReference, edge, confidence, or
        currentness assertion.
        """
        source = self.load(
            n4_source_ref,
            run_id=source_run_id,
            expected_run_id=run_id,
            expected_job_id=job_id,
            expected_tenant_id=tenant_id,
            expected_cell_id=cell_id,
            context_job_ref=context_job_ref,
            profile_ref=profile_ref,
            n4_child_profile_family_ref=n4_child_profile_family_ref,
        )
        if source.execution_scope != "contract_testing" or source.synthetic is not True:
            raise ValueError("candidate_credal_source_attempt_contract_testing_scope_required")
        if source.generation_result.status == "generated" or source.reference() is not None:
            return None
        _require_unavailable_candidate_credal_source(
            source,
            problem=problem,
            context=context,
        )
        problem_ref = gy_content_hash(problem.model_dump(mode="json"))
        if (
            type(n4_source_ref) is not ArtifactRef
            or type(context_job_ref) is not ArtifactRef
            or type(profile_ref) is not ArtifactRef
            or (
                n4_child_profile_family_ref is not None
                and (
                    type(n4_child_profile_family_ref) is not ArtifactRef
                    or n4_child_profile_family_ref.kind
                    != "runtime.quality.generic_cycle_simulation_child_profile_family"
                    or n4_child_profile_family_ref.media_type != "application/json"
                )
            )
            or n4_source_ref.kind != SOURCE_KIND
            or profile_ref.kind != "runtime.quality.generic_cycle_simulation_profile"
            or not profile_id.strip()
            or not profile_selection_ref.startswith("sha256:")
            or source.generation_result.design_problem_ref != problem_ref
        ):
            raise ValueError("candidate_credal_source_attempt_input_binding_invalid")
        payload = {
            "schema_version": CREDAL_SOURCE_ATTEMPT_SCHEMA,
            "authority_purpose": "cycle_input_candidate_only",
            "execution_scope": "contract_testing",
            "status": "not_established",
            "currentness_status": "not_established",
            "publication_authority": False,
            "limitation_code": "candidate_source_authority_not_established",
            "job_id": job_id,
            "run_id": run_id,
            "source_run_id": source_run_id,
            "tenant_id": tenant_id,
            "cell_id": cell_id,
            "design_problem_ref": problem_ref,
            "n4_source_ref": n4_source_ref,
            "n4_source_content_hash": source.content_hash,
            "n4_status": source.generation_result.status,
            "context_job_ref": context_job_ref,
            "profile_ref": profile_ref,
            "profile_id": profile_id,
            "profile_selection_ref": profile_selection_ref,
            "n4_child_profile_family_ref": n4_child_profile_family_ref,
            "credal_reference_ref": None,
        }
        draft = CandidateCredalSourceAttemptV1.model_construct(
            **payload,
            content_hash="sha256:" + "0" * 64,
        ).model_dump(mode="python", exclude={"content_hash"})
        record = CandidateCredalSourceAttemptV1.model_validate(
            {**draft, "content_hash": _source_content_hash(draft)}
        )
        input_refs = (
            input_ref_from_artifact_ref(n4_source_ref, role="n4_generation_source"),
            input_ref_from_artifact_ref(context_job_ref, role="cycle_substrate_context_job"),
            input_ref_from_artifact_ref(profile_ref, role="generic_cycle_simulation_profile"),
        )
        if n4_child_profile_family_ref is not None:
            input_refs += (
                input_ref_from_artifact_ref(
                    n4_child_profile_family_ref,
                    role="n4_child_profile_family",
                ),
            )
        options = _candidate_simulation_write_options(
            kind=CREDAL_SOURCE_ATTEMPT_KIND,
            schema_name=CREDAL_SOURCE_ATTEMPT_SCHEMA,
            schema_version="1.0",
            job_id=job_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            source_ref=source.content_hash,
            input_refs=input_refs,
        )
        ref = self._writer().put_bytes(
            canon.to_canonical_bytes(record, _SOURCE_CANON),
            options,
            return_selected_profile=True,
        )
        readback = self.load_candidate_credal_source_attempt(
            ref,
            n4_source_ref=n4_source_ref,
            source_run_id=source_run_id,
            job_id=job_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            problem=problem,
            context=context,
            context_job_ref=context_job_ref,
            profile_ref=profile_ref,
            profile_id=profile_id,
            profile_selection_ref=profile_selection_ref,
            n4_child_profile_family_ref=n4_child_profile_family_ref,
        )
        if _canonical_model_content_hash(readback) != (_canonical_model_content_hash(record)):
            raise ValueError("candidate_credal_source_attempt_readback_mismatch")
        return ref

    def load_candidate_credal_source_attempt(
        self,
        ref: ArtifactRef,
        *,
        n4_source_ref: ArtifactRef,
        source_run_id: str,
        job_id: str,
        run_id: str,
        tenant_id: str,
        cell_id: str,
        problem: DesignProblem,
        context: CycleSubstrateContext,
        context_job_ref: ArtifactRef,
        profile_ref: ArtifactRef,
        profile_id: str,
        profile_selection_ref: str,
        n4_child_profile_family_ref: ArtifactRef | None = None,
    ) -> CandidateCredalSourceAttemptV1:
        """Reopen the exact source, owner manifest, and candidate-only attempt."""
        if type(ref) is not ArtifactRef or ref.kind != CREDAL_SOURCE_ATTEMPT_KIND:
            raise ValueError("candidate_credal_source_attempt_selected_ref_invalid")
        read_core_manifest_profile(self.store, ref)
        if not self.store.verify(ref).ok:
            raise ValueError("candidate_credal_source_attempt_cas_integrity_failed")
        manifest = read_core_manifest_profile(self.store, ref)[0]
        if not _ref_selects_manifest(ref, manifest):
            raise ValueError("candidate_credal_source_attempt_selected_view_mismatch")
        body = self.store.get_bytes(ref)
        if f"sha256:{hashlib.sha256(body).hexdigest()}" != str(ref.artifact_id):
            raise ValueError("candidate_credal_source_attempt_cas_content_mismatch")
        try:
            record = CandidateCredalSourceAttemptV1.model_validate(
                (
                    profile_read := read_core_json_artifact(
                        self.store,
                        ref,
                        raw_payload_bytes=body,
                    )
                ).value
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("candidate_credal_source_attempt_payload_invalid") from exc
        source = self.load(
            n4_source_ref,
            run_id=source_run_id,
            expected_run_id=run_id,
            expected_job_id=job_id,
            expected_tenant_id=tenant_id,
            expected_cell_id=cell_id,
            context_job_ref=context_job_ref,
            profile_ref=profile_ref,
            n4_child_profile_family_ref=n4_child_profile_family_ref,
        )
        _require_unavailable_candidate_credal_source(
            source,
            problem=problem,
            context=context,
        )
        if (
            record.n4_source_ref != n4_source_ref
            or record.n4_source_content_hash != source.content_hash
            or record.source_run_id != source_run_id
            or record.job_id != job_id
            or record.run_id != run_id
            or record.tenant_id != tenant_id
            or record.cell_id != cell_id
            or record.design_problem_ref != gy_content_hash(problem.model_dump(mode="json"))
            or record.n4_status != source.generation_result.status
            or record.context_job_ref != context_job_ref
            or record.profile_ref != profile_ref
            or record.profile_id != profile_id
            or record.profile_selection_ref != profile_selection_ref
            or record.n4_child_profile_family_ref != n4_child_profile_family_ref
            or record.credal_reference_ref is not None
        ):
            raise ValueError("candidate_credal_source_attempt_binding_mismatch")
        input_refs = (
            input_ref_from_artifact_ref(n4_source_ref, role="n4_generation_source"),
            input_ref_from_artifact_ref(context_job_ref, role="cycle_substrate_context_job"),
            input_ref_from_artifact_ref(profile_ref, role="generic_cycle_simulation_profile"),
        )
        if n4_child_profile_family_ref is not None:
            input_refs += (
                input_ref_from_artifact_ref(
                    n4_child_profile_family_ref,
                    role="n4_child_profile_family",
                ),
            )
        options = _candidate_simulation_write_options(
            kind=CREDAL_SOURCE_ATTEMPT_KIND,
            schema_name=CREDAL_SOURCE_ATTEMPT_SCHEMA,
            schema_version="1.0",
            job_id=job_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            source_ref=source.content_hash,
            input_refs=input_refs,
        )
        if not _has_owner_profile(manifest, options):
            raise ValueError("candidate_credal_source_attempt_owner_profile_mismatch")
        record = _mark_canonical_profile_read(record, profile_read, ref)
        return record

    def _load_retained_source(
        self,
        ref: ArtifactRef | str,
        *,
        run_id: str,
        read_expectations_by_ref: Mapping[
            tuple[str, str, str, str | None], _GenerationSourceReadExpectations
        ]
        | None,
    ) -> GenerationSourceHandoff:
        if read_expectations_by_ref is None:
            return self.load(ref, run_id=run_id)
        key = (
            artifact_ref_identity_key(ref) if isinstance(ref, ArtifactRef) else (ref, "", "", None)
        )
        expectations = read_expectations_by_ref.get(key)
        if type(expectations) is not _GenerationSourceReadExpectations:
            raise _GenerationSourceReadScopeError("generation_source_read_scope_not_established")
        return self.load(
            ref,
            run_id=run_id,
            expected_run_id=expectations.expected_run_id,
            expected_job_id=expectations.expected_job_id,
            expected_tenant_id=expectations.expected_tenant_id,
            expected_cell_id=expectations.expected_cell_id,
            context_job_ref=expectations.context_job_ref,
            profile_ref=expectations.profile_ref,
            n4_child_profile_family_ref=expectations.n4_child_profile_family_ref,
        )

    def resolve(
        self,
        *,
        refs: Sequence[ArtifactRef | str],
        run_id: str,
        summary: CandidateSummary,
        problem: DesignProblem,
        read_expectations_by_ref: Mapping[
            tuple[str, str, str, str | None], _GenerationSourceReadExpectations
        ]
        | None = None,
    ) -> GenerationSourceResolution:
        """Resolve the whole source set before selecting one exact candidate occurrence."""
        ref_keys = tuple(
            artifact_ref_identity_key(ref) if isinstance(ref, ArtifactRef) else (ref, "", "", None)
            for ref in refs
        )
        if len(ref_keys) != len(set(ref_keys)):
            return GenerationSourceResolution(status="not_established", code="source_ref_duplicate")
        problem_ref = gy_content_hash(problem.model_dump(mode="json"))
        identity = (problem_ref, summary.candidate_id, summary.content_hash)
        identity_matches = []
        matched = []
        try:
            for ref in refs:
                artifact = self._load_retained_source(
                    ref, run_id=run_id, read_expectations_by_ref=read_expectations_by_ref
                )
                if identity in artifact.identities():
                    identity_matches.append((ref, artifact))
                    if artifact.cycle_index == summary.cycle_index:
                        matched.append((ref, artifact))
        except _GenerationSourceReadScopeError as exc:
            return GenerationSourceResolution(status="not_established", code=str(exc))
        except (KeyError, OSError, ValueError, TypeError):
            return GenerationSourceResolution(status="not_established", code="source_replay_failed")
        if not matched:
            return GenerationSourceResolution(
                status="not_established",
                code="source_occurrence_missing" if identity_matches else "source_missing",
            )
        if len({item.source_identity_hash() for _, item in matched}) != 1:
            return GenerationSourceResolution(
                status="not_established",
                code="source_ambiguous",
            )
        ref, artifact = matched[0]
        source = next(
            item for item in artifact.candidate_sources if item.candidate_id == identity[1]
        )
        candidate = next(
            item
            for item in artifact.generation_result.candidates
            if item.candidate_id == identity[1]
        )
        context = artifact.cycle_substrate_context
        context = revalidate_cycle_substrate_context(context)
        reference = artifact.reference()
        result = {
            "world_model_record": context.world_model_record,
            "grounding_decision_certificate": source.grounding_decision_certificate,
            "credal_reference": reference,
        }
        intervention = next(
            item
            for item in artifact.trinity_bundle.policy_spec.interventions
            if item.intervention_id == source.intervention_id
        )
        parameter = n4._candidate_parameter_value(intervention, default=None)
        if context.intervention_substrate is not None and parameter is not None:
            from polisyos.runtime.quality.promotion_sequence import (
                _EffectObligationWriterInput,
            )

            # Non-scalar parameters stay absent; no catalog value is substituted.
            with suppress(ValueError):
                writer = _EffectObligationWriterInput(
                    intervention_atom=candidate.atom,
                    intervention_substrate=context.intervention_substrate,
                    world_model_record=context.world_model_record,
                    operator_kind=candidate.atom.operator_kind.trinity_kind,
                    parameter_value=parameter,
                    proposal=source.proposal,
                    proposal_id=source.proposal_id,
                    declared_estimand=artifact.problem.outcome_of_interest.estimand,
                    causal_mechanism_ref=None,
                )
                # Only the existing writer DTO owns its JSON wire projection.
                # The capsule above keeps the exact original typed proposal.
                proposal = writer.model_dump(mode="json")["proposal"]
                if not _writer_projection_preserves_grounding(
                    source=source, reference=reference, proposal=proposal
                ):
                    return GenerationSourceResolution(
                        status="not_established",
                        code="effect_writer_projection_grounding_mismatch",
                        source_ref=(str(ref.artifact_id) if isinstance(ref, ArtifactRef) else ref),
                    )
                result["effect_obligation_writer_input"] = writer.model_copy(
                    update={"proposal": proposal}
                )
        return GenerationSourceResolution(
            status="resolved",
            code="candidate_sources_replayed",
            source_ref=(str(ref.artifact_id) if isinstance(ref, ArtifactRef) else ref),
            context=result,
        )

    def preservation_receipt(
        self,
        *,
        run_id: str,
        refs: Sequence[ArtifactRef | str],
        expected: Sequence[Identity],
        prior_issues: Sequence[str] = (),
        scope_synthetic: Literal[True] | None = None,
        read_expectations_by_ref: Mapping[
            tuple[str, str, str, str | None], _GenerationSourceReadExpectations
        ]
        | None = None,
    ) -> GenerationSourcePreservationReceipt:
        """Re-read every persisted candidate and compare complete identity sets."""
        from polisyos.runtime.quality.generation_cycle import (
            GenerationSourcePreservationReceipt,
        )

        issues = list(prior_issues)
        retained: list[Identity] = []
        owners: dict[Identity, str] = {}
        synthetic = scope_synthetic
        ref_keys = tuple(
            artifact_ref_identity_key(ref) if isinstance(ref, ArtifactRef) else (ref, "", "", None)
            for ref in refs
        )
        if len(ref_keys) != len(set(ref_keys)):
            issues.append("source_ref_duplicate")
        for ref in refs:
            try:
                artifact = self._load_retained_source(
                    ref, run_id=run_id, read_expectations_by_ref=read_expectations_by_ref
                )
                source_ref = str(ref.artifact_id) if isinstance(ref, ArtifactRef) else ref
                if isinstance(ref, ArtifactRef):
                    default_manifest = self.store.get_manifest(source_ref)
                    if not _ref_selects_manifest(ref, default_manifest):
                        issues.append("source_selected_view_not_retained_by_n6_id")
                source_hash = artifact.source_identity_hash()
                for identity in artifact.identities():
                    if identity in owners and owners[identity] != source_hash:
                        issues.append("source_identity_conflict")
                    owners[identity] = source_hash
                    retained.append(identity)
                if artifact.synthetic is True:
                    synthetic = True
            except _GenerationSourceReadScopeError as exc:
                issues.append(str(exc))
            except (KeyError, OSError, ValueError, TypeError):
                issues.append("source_replay_failed")
        if set(expected) != set(retained):
            issues.append("source_identity_set_mismatch")
        payload = {
            "run_id": run_id,
            "source_refs": tuple(
                str(ref.artifact_id) if isinstance(ref, ArtifactRef) else ref for ref in refs
            ),
            "synthetic": synthetic,
            "expected_identity_count": len(set(expected)),
            "expected_identity_digest": gy_content_hash(sorted(set(expected))),
            "retained_identity_count": len(set(retained)),
            "retained_identity_digest": gy_content_hash(sorted(set(retained))),
            "issues": tuple(sorted(set(issues))),
            "status": "drift" if issues else ("strangled" if expected else "not_established"),
        }
        draft = GenerationSourcePreservationReceipt.model_construct(
            **payload, content_hash="sha256:" + "0" * 64
        ).model_dump(mode="json", exclude={"content_hash"})
        return GenerationSourcePreservationReceipt.model_validate(
            {**draft, "content_hash": gy_content_hash(draft)}
        )
