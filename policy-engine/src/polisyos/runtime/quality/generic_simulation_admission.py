"""Candidate-only admission owner for server-selected generic N5 profiles.

The separate data-only profiles do not reuse candidate-scenario offer semantics
or establish currentness, causal truth, N9, S8, or publication authority.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, fields, is_dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import TYPE_CHECKING, ClassVar, Literal, TypeGuard

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from polisyos.common import exception_metadata
from polisyos.core import artifacts, canon
from polisyos.core.artifacts import (
    ArtifactRef,
    ArtifactSameInputClosureInfo,
    ArtifactTenantContextInfo,
    artifact_ref_identity_key,
    input_ref_from_artifact_ref,
)
from polisyos.pdc import gy_content_hash
from polisyos.runtime.quality.candidate_simulation import (
    CandidateScenarioDecimalSetToRuleV2,
    CandidateScenarioMaterializationV1,
    CandidateScenarioNumericMaterializationV1,
    CandidateScenarioSetToRule,
    CandidateSimulationContextInputs,
)
from polisyos.runtime.quality.cycle_substrate import (
    CycleSubstrateContext,
    CycleSubstrateContextArtifactOwner,
    CycleSubstrateContextOwnerError,
    VerifiedNLJobScope,
    build_cycle_substrate_context,
    candidate_cycle_substrate_source_profile_selection,
    cycle_job_design_problem_ref,
    cycle_job_profile_selection_ref,
    generic_n4_child_profile_selection_ref,
    revalidate_cycle_substrate_context,
)
from polisyos.runtime.quality.design_problem import DesignProblem
from polisyos.runtime.quality.joint_simulation_horizon import (
    EnginePlan,
    HorizonSpec,
    JointSimulationRequest,
    NCMConditionalComparatorProfile,
    ProgramGraphPairedComparatorProfileV4,
)
from polisyos.runtime.quality.model_input_successor_selection import (
    MODEL_INPUT_SUCCESSOR_SELECTION_KIND,
    ModelInputSuccessorSelection,
    read_model_input_successor_selection,
)
from polisyos.runtime.quality.substrate_registry import load_substrate_registry
from polisyos.runtime.quality.world_model_record import (
    WORLD_MODEL_RECORD_SCHEMA_V2_VERSION,
    WorldModelRecord,
    load_world_model_record,
    world_model_artifact_views,
)
from polisyos.scientist.orchestration.engine import BudgetInvocationQuotaPolicy

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from polisyos.core.contracts import LoweredIR, ProgramGraph
    from polisyos.core.registry import RegistryBundleContent
    from polisyos.ir import ModelSpec, RegistryBundle, TrinityBundle
    from polisyos.runtime.http.resilience import _BlockingDependencyWaitTimeoutError
    from polisyos.runtime.http.services.acquisition_action_service import (
        VerifiedModelInputUseWorker,
    )
    from polisyos.runtime.quality.generation_cycle import (
        JointSimulationPort,
        JointSimulationResult,
    )
    from polisyos.runtime.quality.intervention_atom_binding import InterventionAtomBinding
    from polisyos.runtime.quality.model_input_requirements import (
        ProgramGraphInputPreflight,
        SelectedProgramGraphInputBasis,
    )
    from polisyos.runtime.quality.native_generic_context import (
        NativeModelInputUseSourceSelection,
        NativeModelInputUseWorldSelection,
    )

_HASH_PATTERN = r"^sha256:[0-9a-f]{64}$"
_PROFILE_KIND = "runtime.quality.generic_cycle_simulation_profile"
_PROFILE_SCHEMA = "policyos.runtime.generic_cycle_simulation_profile.v1"
_PROFILE_SCHEMA_VERSION = "1.0"
_CHILD_PROFILE_FAMILY_KIND = "runtime.quality.generic_cycle_simulation_child_profile_family"
_CHILD_PROFILE_FAMILY_SCHEMA = "policyos.runtime.generic_cycle_simulation_child_profile_family.v1"
_CHILD_PROFILE_FAMILY_SCHEMA_VERSION = "1.0"
_PROFILE_CANON = canon.CanonSpec(forbid_floats=False)
_PROFILE_LIMITATIONS = frozenset(
    {
        "controlled_inputs_only",
        "currentness_not_established",
        "n5_simulation_not_world_evidence",
        "n9_not_admitted",
        "s8_blocked",
        "source_truth_not_established",
    }
)


class _StrictModel(BaseModel):
    """Immutable strict base for the virtual request and handoff DTOs."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class _GenericN5VerifiedMismatchError(CycleSubstrateContextOwnerError):
    """An independently compared N5 owner binding is demonstrably unequal."""


@dataclass(frozen=True, slots=True)
class _GenericN5PostProductionFailure:
    """Keep known selected locators without establishing their usable linkage."""

    phase: str
    input_ref: ArtifactRef | None = None
    result_ref: ArtifactRef | None = None
    execution_ref: ArtifactRef | None = None
    unavailable_locator_fields: tuple[str, ...] = ()


def _copy_generic_n5_locator(ref: object) -> ArtifactRef | None:
    """Best-effort copy of a canonical ref; diagnostic failure never escapes."""
    if type(ref) is not ArtifactRef:
        return None
    try:
        selected = ArtifactRef.model_validate(ref.model_dump(mode="json"))
        return selected if selected.manifest_profile_sha256 is not None else None
    except Exception:
        return None


def _retain_generic_n5_post_production_failure(
    error: Exception,
    *,
    phase: str,
    input_ref: ArtifactRef | None = None,
    result_ref: ArtifactRef | None = None,
    execution_ref: ArtifactRef | None = None,
) -> None:
    """Attach actual returned refs without replacing the original exception.

    No locator is inferred from a failed write, exception text or CAS search.
    Nested boundaries preserve the first failing phase and enrich only missing
    locators. The original exception type, code, cause and refusal stay intact.
    """
    metadata = exception_metadata._exception_instance_dict(error)
    if metadata is None:
        return
    previous = metadata.get("_generic_n5_post_production_failure")
    if type(previous) is not _GenericN5PostProductionFailure:
        previous = None

    unavailable = set(previous.unavailable_locator_fields if previous is not None else ())
    refs = {}
    for name, supplied in (
        ("input_ref", input_ref),
        ("result_ref", result_ref),
        ("execution_ref", execution_ref),
    ):
        held = getattr(previous, name) if previous is not None else None
        ref = _copy_generic_n5_locator(held if held is not None else supplied)
        if ref is None and (held is not None or supplied is not None):
            unavailable.add(name)
        refs[name] = ref
    metadata["_generic_n5_post_production_failure"] = _GenericN5PostProductionFailure(
        phase=previous.phase if previous is not None else phase,
        **refs,
        unavailable_locator_fields=tuple(sorted(unavailable)),
    )


class _GenericN5ExecutionReadbackTimeoutError(CycleSubstrateContextOwnerError):
    """Keep a committed locator without claiming that readback established it."""

    def __init__(self, ref: ArtifactRef, wait_error: Exception) -> None:
        super().__init__("content_addressed_storage_timeout")
        self.code = "content_addressed_storage_timeout"
        self.unverified_execution_ref = _copy_generic_n5_locator(ref)
        self.wait_error = wait_error


def _written_n5_readback_wait_timeout(
    error: Exception,
) -> _BlockingDependencyWaitTimeoutError | None:
    """Recognize only actual CAS waits through explicit availability causes.

    This predicate belongs to the existing complete, pure readback boundary.
    A code string, implicit context, semantic refusal, or unknown chain cannot
    authorize another attempt. Late work is never consumed as a verified read.
    """
    from polisyos.runtime.http.resilience import _BlockingDependencyWaitTimeoutError
    from polisyos.runtime.quality.generation_cycle import GenerationCycleError

    nodes, termination = exception_metadata._bounded_exception_cause_nodes(error)
    if termination not in {"no_linked_cause", "context_suppressed"}:
        return None
    for index, node in enumerate(nodes):
        current = node.error
        if type(current) is _BlockingDependencyWaitTimeoutError:
            metadata = exception_metadata._exception_instance_dict(current)
            if (
                metadata is None
                or metadata.get("dependency") != "content_addressed_storage"
                or node.code != "content_addressed_storage_timeout"
                or any(type(tail.error) is not TimeoutError for tail in nodes[index + 1 :])
            ):
                return None
            return current
        wrapper_metadata = exception_metadata._exception_instance_dict(current)
        if (
            type(current) is not GenerationCycleError
            or wrapper_metadata is None
            or "source_refusal_code" not in wrapper_metadata
            or wrapper_metadata["source_refusal_code"] is not None
            or node.code
            not in {
                "joint_simulation_result_unavailable",
                "joint_simulation_semantic_sources_unavailable",
            }
            or index + 1 == len(nodes)
            or BaseException.__cause__.__get__(current, type(current)) is not nodes[index + 1].error
        ):
            return None
    return None


class GenericCycleN5RequestProfileV1(_StrictModel):
    """Server-owned N5 request settings for one exact generic profile."""

    schema_version: Literal["policyos.runtime.generic_cycle_n5_request_profile.v1"] = (
        "policyos.runtime.generic_cycle_n5_request_profile.v1"
    )
    resource: Literal["ncm_parallel_worlds"] = "ncm_parallel_worlds"
    budget_ref: str = Field(min_length=1, strict=True)
    horizon: HorizonSpec
    baseline_state: dict[str, float] = Field(default_factory=dict)
    comparator_refs: tuple[str, ...] = ()
    seed: int = Field(default=0, strict=True)
    replications: int = Field(default=1, ge=1, strict=True)
    evidence_state: dict[str, float] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    comparator_profile: NCMConditionalComparatorProfile | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    engine_variable_map: dict[str, str] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )

    @field_validator("baseline_state")
    @classmethod
    def _finite_baseline(cls, values: dict[str, float]) -> dict[str, float]:
        if any(not math.isfinite(value) for value in values.values()):
            raise ValueError("generic_cycle_n5_baseline_non_finite")
        return values

    @field_validator("evidence_state")
    @classmethod
    def _finite_evidence_state(cls, values: dict[str, float] | None) -> dict[str, float] | None:
        if values is not None and any(not math.isfinite(value) for value in values.values()):
            raise ValueError("generic_cycle_n5_evidence_non_finite")
        return values

    @field_validator("engine_variable_map", mode="before")
    @classmethod
    def _strict_engine_variable_map(cls, values: object) -> object:
        if not isinstance(values, dict) or any(
            type(key) is not str or type(value) is not str for key, value in values.items()
        ):
            raise ValueError("generic_cycle_n5_engine_variable_map_invalid")
        return values

    @field_validator("engine_variable_map")
    @classmethod
    def _nonblank_engine_variable_map(cls, values: dict[str, str]) -> dict[str, str]:
        if any(not key.strip() or not value.strip() for key, value in values.items()):
            raise ValueError("generic_cycle_n5_engine_variable_map_invalid")
        return values

    @field_validator("comparator_refs")
    @classmethod
    def _unique_comparators(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        if any(not value.strip() for value in values) or len(values) != len(set(values)):
            raise ValueError("generic_cycle_n5_comparator_ref_invalid")
        return values

    @model_validator(mode="after")
    def _comparator_requires_explicit_evidence(self) -> GenericCycleN5RequestProfileV1:
        if self.comparator_profile is not None and self.evidence_state is None:
            raise ValueError("generic_cycle_n5_comparator_evidence_state_required")
        return self


class GenericCycleN5RequestProfileV2(GenericCycleN5RequestProfileV1):
    """Finite ordered NCM choices over one shared candidate request basis.

    Every ref is an exact server-selected WMR view, not a callable plan or a
    claim of automatic model discovery. Horizon performs normal eligibility
    against every actual model in this order. V1's bytes remain unchanged.
    """

    schema_version: Literal["policyos.runtime.generic_cycle_n5_request_profile.v2"] = (
        "policyos.runtime.generic_cycle_n5_request_profile.v2"
    )
    ncm_plan_refs: tuple[ArtifactRef, ...] = Field(min_length=1)

    @field_validator("ncm_plan_refs")
    @classmethod
    def _exact_unique_ncm_views(cls, refs: tuple[ArtifactRef, ...]) -> tuple[ArtifactRef, ...]:
        if any(
            type(ref) is not ArtifactRef
            or ref.kind != "ir.ncm_spec"
            or ref.media_type != "application/json"
            or not ref.manifest_profile_sha256
            for ref in refs
        ):
            raise ValueError("generic_cycle_n5_plan_ref_kind_or_selector_invalid")
        identities = tuple(artifact_ref_identity_key(ref) for ref in refs)
        if len(set(identities)) != len(identities):
            raise ValueError("generic_cycle_n5_plan_ref_duplicate")
        return refs


class GenericCycleN5RequestProfileV3(GenericCycleN5RequestProfileV2):
    """Selected finite models plus explicit source-parameter state-edit rules."""

    schema_version: Literal["policyos.runtime.generic_cycle_n5_request_profile.v3"] = (
        "policyos.runtime.generic_cycle_n5_request_profile.v3"
    )
    component_rules: tuple[
        CandidateScenarioSetToRule | CandidateScenarioDecimalSetToRuleV2, ...
    ] = Field(min_length=1)

    invocation_quota_policy: BudgetInvocationQuotaPolicy | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    invocation_purpose: Literal["standard", "diagnostic", "counterevidence"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _complete_invocation_profile(self) -> GenericCycleN5RequestProfileV3:
        if (self.invocation_quota_policy is None) != (self.invocation_purpose is None):
            raise ValueError("generic_cycle_n5_invocation_profile_incomplete")
        return self

    @field_validator("component_rules")
    @classmethod
    def _unambiguous_components(
        cls, rules: tuple[CandidateScenarioSetToRule | CandidateScenarioDecimalSetToRuleV2, ...]
    ) -> tuple[CandidateScenarioSetToRule | CandidateScenarioDecimalSetToRuleV2, ...]:
        keys = tuple((rule.operator_kind, rule.target_world_slot) for rule in rules)
        if len(keys) != len(set(keys)):
            raise ValueError("generic_cycle_n5_component_rule_ambiguous")
        return rules


class GenericCycleN5ProgramGraphRequestProfileV4(GenericCycleN5RequestProfileV1):
    """Select one exact compiled graph for an ordinary, single-atom N5 job."""

    schema_version: Literal["policyos.runtime.generic_cycle_n5_request_profile.v4"] = (
        "policyos.runtime.generic_cycle_n5_request_profile.v4"
    )
    resource: Literal["program_graph"] = "program_graph"
    compile_report_ref: ArtifactRef
    invocation_quota_policy: BudgetInvocationQuotaPolicy
    invocation_purpose: Literal["standard"] = "standard"

    @model_validator(mode="after")
    def _verify_program_graph_profile(self) -> GenericCycleN5ProgramGraphRequestProfileV4:
        if not _is_selected_json_ref(self.compile_report_ref, "compiler.compile_report"):
            raise ValueError("generic_cycle_program_graph_compile_report_not_selected")
        if (
            self.evidence_state is not None
            or self.comparator_profile is not None
            or self.comparator_refs
            or self.engine_variable_map
        ):
            raise ValueError("generic_cycle_program_graph_ncm_settings_unsupported")
        return self


class GenericCycleN5PairedProgramGraphRequestProfileV5(GenericCycleN5ProgramGraphRequestProfileV4):
    """Select a real paired graph contrast, preserving the unpaired V4 profile."""

    schema_version: Literal["policyos.runtime.generic_cycle_n5_request_profile.v5"] = (
        "policyos.runtime.generic_cycle_n5_request_profile.v5"
    )
    program_graph_comparator_profile: ProgramGraphPairedComparatorProfileV4 = Field(
        default_factory=ProgramGraphPairedComparatorProfileV4
    )

    @model_validator(mode="after")
    def _complete_pair_capacity(self) -> GenericCycleN5PairedProgramGraphRequestProfileV5:
        if (
            self.invocation_quota_policy.total_units - self.invocation_quota_policy.protected_units
            < 2 * self.replications
        ):
            raise ValueError("generic_cycle_paired_program_graph_quota_below_complete_pair")
        return self


def _is_generic_program_graph_n5_profile(
    profile: object,
) -> TypeGuard[
    GenericCycleN5ProgramGraphRequestProfileV4 | GenericCycleN5PairedProgramGraphRequestProfileV5
]:
    """Accept the two explicit server profiles without aliasing their semantics."""
    return type(profile) in {
        GenericCycleN5ProgramGraphRequestProfileV4,
        GenericCycleN5PairedProgramGraphRequestProfileV5,
    }


type _GenericCycleN5RequestProfile = (
    GenericCycleN5RequestProfileV1
    | GenericCycleN5RequestProfileV2
    | GenericCycleN5RequestProfileV3
    | GenericCycleN5ProgramGraphRequestProfileV4
    | GenericCycleN5PairedProgramGraphRequestProfileV5
)


def _current_method_base_artifact_ref(ref: ArtifactRef) -> ArtifactRef:
    """Project canonical method producer refs without dropping selected identity.

    Generic owner records use the exact base ref type. Foundry's writer and
    resolved manifest expose their own bounded ref subtypes; this adapter
    preserves every identity field before the ordinary strict owner checks.
    It does not admit an arbitrary ref type or establish artifact ownership.
    """
    from polisyos.core.contracts import FoundryInputBindingsRef, SelectedVariableBindingRef

    if type(ref) not in (ArtifactRef, FoundryInputBindingsRef, SelectedVariableBindingRef):
        raise TypeError("generic_current_method_ref_type_unsupported")
    selected = ArtifactRef.model_validate(ref.model_dump(mode="python"))
    if artifact_ref_identity_key(selected) != artifact_ref_identity_key(ref):
        raise ValueError("generic_current_method_ref_projection_mismatch")
    return selected


def _is_selected_json_ref(ref: ArtifactRef | None, kind: str) -> TypeGuard[ArtifactRef]:
    return (
        type(ref) is ArtifactRef
        and ref.kind == kind
        and ref.media_type == "application/json"
        and ref.manifest_profile_sha256 is not None
    )


class GenericCycleSimulationProfileV1(_StrictModel):
    """Server-owned context and request profile for generic candidate-only N5."""

    schema_version: Literal[_PROFILE_SCHEMA] = _PROFILE_SCHEMA
    profile_id: str = Field(min_length=1, strict=True)
    profile_selection_ref: str = Field(pattern=_HASH_PATTERN, strict=True)
    profile_selection_kind: Literal["problem", "n4_candidate_child"] = "problem"
    input_purpose: Literal["controlled_generic_cycle_simulation"] = (
        "controlled_generic_cycle_simulation"
    )
    authority_purpose: Literal["cycle_input_candidate_only"] = "cycle_input_candidate_only"
    world_model_record_ref: ArtifactRef
    substrate_registry_ref: ArtifactRef
    selected_ncm_ref: ArtifactRef | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    candidate_value_source_request_ref: ArtifactRef | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    candidate_value_method_discovery: Literal["controlled_builtins"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    context_inputs: CandidateSimulationContextInputs
    n5: _GenericCycleN5RequestProfile
    limitations: tuple[
        Literal[
            "controlled_inputs_only",
            "currentness_not_established",
            "n5_simulation_not_world_evidence",
            "n9_not_admitted",
            "s8_blocked",
            "source_truth_not_established",
        ],
        ...,
    ]
    content_hash: str = Field(pattern=_HASH_PATTERN, strict=True)

    @model_validator(mode="after")
    def _verify_profile(self) -> GenericCycleSimulationProfileV1:
        typed_refs = (
            (self.world_model_record_ref, "runtime.quality.world_model_record"),
            (
                self.substrate_registry_ref,
                "runtime.quality.production_data_substrate_registry",
            ),
        )
        if any(
            type(ref) is not ArtifactRef or ref.kind != kind or ref.media_type != "application/json"
            for ref, kind in typed_refs
        ):
            raise ValueError("generic_cycle_simulation_profile_ref_kind_invalid")
        if _is_generic_program_graph_n5_profile(self.n5):
            if (
                self.profile_selection_kind != "problem"
                or self.selected_ncm_ref is not None
                or not _is_selected_json_ref(
                    self.world_model_record_ref, "runtime.quality.world_model_record"
                )
            ):
                raise ValueError("generic_cycle_program_graph_profile_basis_invalid")
        elif (
            type(self.selected_ncm_ref) is not ArtifactRef
            or self.selected_ncm_ref.kind != "ir.ncm_spec"
            or self.selected_ncm_ref.media_type != "application/json"
        ):
            raise ValueError("generic_cycle_simulation_profile_ref_kind_invalid")
        if isinstance(self.n5, GenericCycleN5RequestProfileV2) and (
            self.selected_ncm_ref is None
            or artifact_ref_identity_key(self.selected_ncm_ref)
            not in {artifact_ref_identity_key(ref) for ref in self.n5.ncm_plan_refs}
        ):
            raise ValueError("generic_cycle_simulation_selected_ncm_not_in_plans")
        if isinstance(self.n5, GenericCycleN5RequestProfileV3):
            slots = {
                slot.slot_id: slot
                for slot in self.context_inputs.world_model_record.policy_slot_map
            }
            if any(
                rule.target_world_slot not in slots
                or slots[rule.target_world_slot].unit != rule.unit_id
                or rule.target_world_slot not in self.n5.baseline_state
                for rule in self.n5.component_rules
            ):
                raise ValueError("generic_cycle_simulation_component_rule_world_mismatch")
        request_ref = self.candidate_value_source_request_ref
        if request_ref is not None and (
            type(request_ref) is not ArtifactRef
            or request_ref.kind != "runtime.value_owner_source_projection_request"
            or request_ref.media_type != "application/json"
            or request_ref.manifest_profile_sha256 is None
        ):
            raise ValueError("generic_cycle_candidate_value_source_request_ref_invalid")
        if self.candidate_value_method_discovery is not None and request_ref is None:
            raise ValueError("generic_cycle_candidate_value_method_discovery_requires_source")
        # An exact manifest selector is an address, not a source-codec claim.
        # The admission owner verifies the actual default NCM codec on read;
        # declaration-sidecar codecs still require their separate owner context.
        if len(self.limitations) != len(set(self.limitations)) or not _PROFILE_LIMITATIONS.issubset(
            self.limitations
        ):
            raise ValueError("generic_cycle_simulation_profile_limitation_missing")
        if (
            self.context_inputs.world_model_record.schema_version
            != WORLD_MODEL_RECORD_SCHEMA_V2_VERSION
        ):
            raise ValueError("generic_cycle_simulation_wmr_v2_required")
        expected = gy_content_hash(self.model_dump(mode="json", exclude={"content_hash"}))
        if self.content_hash != expected:
            raise ValueError("generic_cycle_simulation_profile_content_hash_mismatch")
        return self


def _profile_ncm_plan_refs(profile: GenericCycleSimulationProfileV1) -> tuple[ArtifactRef, ...]:
    """Return the complete ordered model denominator without changing V1."""
    if isinstance(profile.n5, GenericCycleN5RequestProfileV2):
        return profile.n5.ncm_plan_refs
    return (profile.selected_ncm_ref,) if profile.selected_ncm_ref is not None else ()


def _profile_ncm_views_match_world(
    profile: GenericCycleSimulationProfileV1, world: WorldModelRecord
) -> bool:
    """Compare all exact selected views; no alternative is silently omitted."""
    actual = world_model_artifact_views(world).ncm_refs
    expected = _profile_ncm_plan_refs(profile)
    return tuple(artifact_ref_identity_key(ref) for ref in actual) == tuple(
        artifact_ref_identity_key(ref) for ref in expected
    )


def _profile_world_views_match(
    profile: GenericCycleSimulationProfileV1, world: WorldModelRecord
) -> bool:
    if _is_generic_program_graph_n5_profile(profile.n5):
        views = world_model_artifact_views(world)
        # The server profile selects one graph via its compile report. CAS
        # admission verifies that exact view, including the registry and model.
        return any(
            _is_selected_json_ref(ref, "foundry.program_graph") for ref in views.program_graph_refs
        )
    return _profile_ncm_views_match_world(profile, world)


@dataclass(frozen=True, slots=True)
class _SelectedProgramGraph:
    compile_report_ref: ArtifactRef
    registry_bundle_ref: ArtifactRef
    graph_ref: ArtifactRef
    exec_plan_ref: ArtifactRef
    trinity_ref: ArtifactRef
    lowered_ir_ref: ArtifactRef
    graph: ProgramGraph
    lowered_ir: LoweredIR
    trinity: TrinityBundle


@dataclass(frozen=True)
class SelectedProgramGraphLinkage:
    """Reopened V4 owner refs and exact selected registry for N4 candidate linking."""

    profile_ref: ArtifactRef
    profile: GenericCycleSimulationProfileV1
    context: CycleSubstrateContext
    compile_report_ref: ArtifactRef
    registry_bundle_ref: ArtifactRef
    program_graph_ref: ArtifactRef
    exec_plan_ref: ArtifactRef
    trinity_ref: ArtifactRef
    lowered_ir_ref: ArtifactRef
    registry_bundle_content: RegistryBundleContent
    intervention_registry: RegistryBundle
    compiled_singleton: bool
    currentness_status: Literal["not_established"] = "not_established"
    authority_purpose: Literal["cycle_input_candidate_only"] = "cycle_input_candidate_only"


def _require_program_graph_input(
    manifest: artifacts.ArtifactManifest, *, role: str, ref: ArtifactRef
) -> None:
    if [edge for edge in manifest.inputs if edge.role == role] != [
        input_ref_from_artifact_ref(ref, role=role)
    ]:
        raise CycleSubstrateContextOwnerError("generic_cycle_program_graph_lineage_mismatch", role)


class GenericCycleSimulationChildProfileMemberV1(_StrictModel):
    """One immutable child-profile member in a pre-N4 configured family."""

    profile_id: str = Field(min_length=1, strict=True)
    profile_selection_ref: str = Field(pattern=_HASH_PATTERN, strict=True)
    profile_content_hash: str = Field(pattern=_HASH_PATTERN, strict=True)
    profile_ref: ArtifactRef

    @model_validator(mode="after")
    def _typed_profile_ref(self) -> GenericCycleSimulationChildProfileMemberV1:
        if (
            type(self.profile_ref) is not ArtifactRef
            or self.profile_ref.kind != _PROFILE_KIND
            or self.profile_ref.media_type != "application/json"
        ):
            raise ValueError("generic_cycle_simulation_child_family_profile_ref_invalid")
        return self


class GenericCycleSimulationChildProfileFamilyV1(_StrictModel):
    """Owner-persisted complete configured child tuple, written before N4."""

    schema_version: Literal[_CHILD_PROFILE_FAMILY_SCHEMA] = _CHILD_PROFILE_FAMILY_SCHEMA
    authority_purpose: Literal["cycle_input_candidate_only"] = "cycle_input_candidate_only"
    job_id: str = Field(min_length=1, strict=True)
    run_id: str = Field(min_length=1, strict=True)
    tenant_id: str = Field(min_length=1, strict=True)
    cell_id: str = Field(min_length=1, strict=True)
    parent_problem_ref: str = Field(pattern=_HASH_PATTERN, strict=True)
    parent_context_hash: str = Field(pattern=_HASH_PATTERN, strict=True)
    parent_profile_id: str = Field(min_length=1, strict=True)
    parent_profile_selection_ref: str = Field(pattern=_HASH_PATTERN, strict=True)
    parent_context_job_ref: ArtifactRef
    parent_profile_ref: ArtifactRef
    parent_profile_content_hash: str = Field(pattern=_HASH_PATTERN, strict=True)
    children: tuple[GenericCycleSimulationChildProfileMemberV1, ...]
    content_hash: str = Field(pattern=_HASH_PATTERN, strict=True)

    @model_validator(mode="after")
    def _complete_child_tuple(self) -> GenericCycleSimulationChildProfileFamilyV1:
        if (
            type(self.parent_context_job_ref) is not ArtifactRef
            or self.parent_context_job_ref.kind != "runtime.quality.cycle_substrate_context_job"
            or self.parent_context_job_ref.media_type != "application/json"
            or type(self.parent_profile_ref) is not ArtifactRef
            or self.parent_profile_ref.kind != _PROFILE_KIND
            or self.parent_profile_ref.media_type != "application/json"
        ):
            raise ValueError("generic_cycle_simulation_child_family_parent_ref_invalid")
        ids = tuple(member.profile_id for member in self.children)
        if not ids or ids != tuple(sorted(set(ids))):
            raise ValueError("generic_cycle_simulation_child_family_tuple_incomplete")
        selections = tuple(member.profile_selection_ref for member in self.children)
        if len(selections) != len(set(selections)):
            raise ValueError("generic_cycle_simulation_child_family_selection_ambiguous")
        expected = gy_content_hash(self.model_dump(mode="json", exclude={"content_hash"}))
        if self.content_hash != expected:
            raise ValueError("generic_cycle_simulation_child_family_content_hash_mismatch")
        return self


class GenericCycleSimulationContextOfferV1(_StrictModel):
    """Verified configured profile and context before the current-job write."""

    context: CycleSubstrateContext
    profile: GenericCycleSimulationProfileV1
    profile_ref: ArtifactRef
    n4_child_profile_family_ref: ArtifactRef | None = None
    parent_problem: DesignProblem | None = None
    parent_handoff: GenericCycleSimulationContextHandoffV1 | None = None

    @model_validator(mode="after")
    def _bind_offer(self) -> GenericCycleSimulationContextOfferV1:
        if (
            self.profile_ref.kind != _PROFILE_KIND
            or self.profile_ref.media_type != "application/json"
            or self.context.authority_purpose != "cycle_input_candidate_only"
        ):
            raise ValueError("generic_cycle_simulation_offer_binding_invalid")
        if self.n4_child_profile_family_ref is not None and (
            type(self.n4_child_profile_family_ref) is not ArtifactRef
            or self.n4_child_profile_family_ref.kind != _CHILD_PROFILE_FAMILY_KIND
            or self.n4_child_profile_family_ref.media_type != "application/json"
        ):
            raise ValueError("generic_cycle_simulation_offer_family_ref_invalid")
        if (self.parent_problem is None) != (self.parent_handoff is None):
            raise ValueError("generic_cycle_simulation_offer_parent_binding_incomplete")
        if self.n4_child_profile_family_ref is not None and (
            self.parent_handoff is None
            or self.parent_handoff.n4_child_profile_family_ref != self.n4_child_profile_family_ref
            or self.profile.profile_selection_kind != "n4_candidate_child"
        ):
            raise ValueError("generic_cycle_simulation_offer_family_parent_mismatch")
        return self


class GenericCycleSimulationContextHandoffV1(_StrictModel):
    """Persisted generic context/profile pair bound to one active job lease."""

    context: CycleSubstrateContext
    context_job_ref: ArtifactRef
    profile: GenericCycleSimulationProfileV1
    profile_ref: ArtifactRef
    job_id: str = Field(min_length=1, strict=True)
    run_id: str = Field(min_length=1, strict=True)
    tenant_id: str = Field(min_length=1, strict=True)
    cell_id: str = Field(min_length=1, strict=True)
    n4_child_profile_family_ref: ArtifactRef | None = None
    currentness_status: Literal["not_established"] = "not_established"
    authority_purpose: Literal["cycle_input_candidate_only"] = "cycle_input_candidate_only"

    @model_validator(mode="after")
    def _bind_handoff(self) -> GenericCycleSimulationContextHandoffV1:
        if (
            self.context_job_ref.kind != "runtime.quality.cycle_substrate_context_job"
            or self.context_job_ref.media_type != "application/json"
            or self.profile_ref.kind != _PROFILE_KIND
            or self.profile_ref.media_type != "application/json"
            or self.context.authority_purpose != self.authority_purpose
        ):
            raise ValueError("generic_cycle_simulation_handoff_ref_invalid")
        if self.n4_child_profile_family_ref is not None and (
            type(self.n4_child_profile_family_ref) is not ArtifactRef
            or self.n4_child_profile_family_ref.kind != _CHILD_PROFILE_FAMILY_KIND
            or self.n4_child_profile_family_ref.media_type != "application/json"
        ):
            raise ValueError("generic_cycle_simulation_handoff_family_ref_invalid")
        if (
            self.profile.profile_selection_kind == "n4_candidate_child"
            and self.n4_child_profile_family_ref is None
        ):
            raise ValueError("generic_cycle_simulation_child_handoff_family_missing")
        if (
            _is_generic_program_graph_n5_profile(self.profile.n5)
            and self.n4_child_profile_family_ref is not None
        ):
            raise ValueError("generic_cycle_program_graph_child_family_unsupported")
        return self


class GenericCycleNativeWorldContextHandoffV1(_StrictModel):
    """A current acquisition context over an unchanged Generic configuration.

    ``profile`` and ``profile_ref`` retain their original configuration meaning.
    The new world, current problem key, and action ownership are explicit and
    cannot be passed off as an ordinary verified NL worker handoff.
    """

    context: CycleSubstrateContext
    context_job_ref: ArtifactRef
    profile: GenericCycleSimulationProfileV1
    profile_ref: ArtifactRef
    native_world_checkpoint_ref: ArtifactRef
    original_generic_input_ref: ArtifactRef
    current_profile_selection_ref: str = Field(pattern=_HASH_PATTERN, strict=True)
    source_job_id: str = Field(min_length=1, strict=True)
    job_id: str = Field(min_length=1, strict=True)
    run_id: str = Field(min_length=1, strict=True)
    tenant_id: str = Field(min_length=1, strict=True)
    cell_id: str = Field(min_length=1, strict=True)
    n4_child_profile_family_ref: None = None
    currentness_status: Literal["not_established"] = "not_established"
    authority_purpose: Literal["cycle_input_candidate_only"] = "cycle_input_candidate_only"

    @model_validator(mode="after")
    def _selected_native_subject(self) -> GenericCycleNativeWorldContextHandoffV1:
        for ref, kind in (
            (self.context_job_ref, "runtime.quality.cycle_substrate_context_job"),
            (self.profile_ref, "runtime.quality.generic_cycle_simulation_profile"),
            (
                self.native_world_checkpoint_ref,
                "runtime_quality.acquisition_candidate_world_checkpoint",
            ),
            (self.original_generic_input_ref, "runtime.quality.generic_cycle_simulation_n5_input"),
        ):
            if not _is_selected_json_ref(ref, kind):
                raise ValueError("generic_native_world_handoff_selected_ref_invalid")
        if (
            self.source_job_id == self.job_id
            or self.profile.profile_selection_kind != "problem"
            or not _is_generic_program_graph_n5_profile(self.profile.n5)
            or self.context.authority_purpose != self.authority_purpose
        ):
            raise ValueError("generic_native_world_handoff_subject_invalid")
        return self


class NativeModelInputUseWorldSourceRowV1(_StrictModel):
    """Exact previously selected Native source row reopened for a current use."""

    source_node_id: str = Field(min_length=1, strict=True)
    occurrence_ref: ArtifactRef
    source_receipt_ref: ArtifactRef
    source_passport_ref: ArtifactRef
    observation_id: str = Field(min_length=1, strict=True)
    observation_content_sha256: str = Field(pattern=_HASH_PATTERN, strict=True)
    canonical_value: str = Field(min_length=1, strict=True)
    canonical_unit: str = Field(min_length=1, strict=True)

    @model_validator(mode="after")
    def _selected_source_refs(self) -> NativeModelInputUseWorldSourceRowV1:
        refs = (
            (self.occurrence_ref, "catalog.scoped_measurement_occurrence"),
            (self.source_receipt_ref, "epoch.activated_overlay_admission_receipt"),
            (self.source_passport_ref, "epoch.acquisition_passport_snapshot"),
        )
        if any(
            type(ref) is not ArtifactRef or ref.kind != kind or ref.manifest_profile_sha256 is None
            for ref, kind in refs
        ):
            raise ValueError("native_model_input_use_world_source_ref_invalid")
        return self


class NativeModelInputUseWorldCheckpointV1(_StrictModel):
    """Persist a current action's read-only selection over a historical Native world.

    This is a candidate-use bridge. It does not describe world growth, issue an
    acquisition permission, or establish timeless currentness. The previous
    Native checkpoint remains historical source evidence; the ModelInputUse
    phase and selected Catalog input bind the new current action.
    """

    ARTIFACT_KIND: ClassVar[str] = "runtime_quality.acquisition_candidate_world_checkpoint"
    ARTIFACT_MEDIA_TYPE: ClassVar[str] = "application/json"
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = "polisyos.runtime.NativeModelInputUseWorldCheckpoint"
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.0"
    schema_version: Literal["polisyos.runtime.NativeModelInputUseWorldCheckpoint@1.0"] = (
        "polisyos.runtime.NativeModelInputUseWorldCheckpoint@1.0"
    )
    authority_purpose: Literal["cycle_input_candidate_only"] = "cycle_input_candidate_only"
    currentness_status: Literal["not_established"] = "not_established"
    predecessor_terminal_ref: ArtifactRef
    historical_native_world_checkpoint_ref: ArtifactRef
    historical_native_action_job_id: str = Field(min_length=1, strict=True)
    native_input_collection_ref: ArtifactRef
    native_input_bindings_ref: ArtifactRef
    model_input_use_phase_ref: ArtifactRef
    model_input_successor_selection_ref: ArtifactRef
    context_job_ref: ArtifactRef
    original_generic_input_ref: ArtifactRef
    original_profile_ref: ArtifactRef
    world_model_ref: ArtifactRef
    source_job_id: str = Field(min_length=1, strict=True)
    action_job_id: str = Field(min_length=1, strict=True)
    run_id: str = Field(min_length=1, strict=True)
    tenant_id: str = Field(min_length=1, strict=True)
    cell_id: str = Field(min_length=1, strict=True)
    route_id: str = Field(pattern=_HASH_PATTERN, strict=True)
    current_profile_selection_ref: str = Field(pattern=_HASH_PATTERN, strict=True)
    selected_b_source_node_id: str = Field(min_length=1, strict=True)
    source_rows: tuple[NativeModelInputUseWorldSourceRowV1, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _bind_native_input_use(self) -> NativeModelInputUseWorldCheckpointV1:
        refs = (
            (
                self.predecessor_terminal_ref,
                "runtime_quality.acquisition_route_loop_receipt",
            ),
            (
                self.historical_native_world_checkpoint_ref,
                "runtime_quality.acquisition_candidate_world_checkpoint",
            ),
            (
                self.native_input_collection_ref,
                "runtime_quality.native_derivation_input_checkpoint",
            ),
            (self.native_input_bindings_ref, "foundry.input_bindings"),
            (
                self.model_input_use_phase_ref,
                "runtime.quality.model_input_use_action_phase",
            ),
            (self.model_input_successor_selection_ref, MODEL_INPUT_SUCCESSOR_SELECTION_KIND),
            (self.context_job_ref, "runtime.quality.cycle_substrate_context_job"),
            (self.original_generic_input_ref, _N5_INPUT_KIND),
            (self.original_profile_ref, _PROFILE_KIND),
            (self.world_model_ref, "runtime.quality.world_model_record"),
        )
        if any(
            type(ref) is not ArtifactRef
            or ref.kind != kind
            or ref.media_type != "application/json"
            or ref.manifest_profile_sha256 is None
            for ref, kind in refs
        ):
            raise ValueError("native_model_input_use_world_selected_ref_invalid")
        if len({self.source_job_id, self.historical_native_action_job_id, self.action_job_id}) != 3:
            raise ValueError("native_model_input_use_world_action_scope_invalid")
        source_nodes = tuple(row.source_node_id for row in self.source_rows)
        occurrence_refs = tuple(
            artifacts.artifact_ref_identity_key(row.occurrence_ref) for row in self.source_rows
        )
        if (
            source_nodes != tuple(sorted(set(source_nodes)))
            or len(set(occurrence_refs)) != len(occurrence_refs)
            or self.selected_b_source_node_id not in source_nodes
        ):
            raise ValueError("native_model_input_use_world_source_rows_ambiguous")
        return self

    def lineage_inputs(self) -> tuple[artifacts.InputRef, ...]:
        """Return exact history, selected-phase, profile, and A+B source edges."""
        rows = [
            ("predecessor_terminal", self.predecessor_terminal_ref),
            ("historical_native_world_checkpoint", self.historical_native_world_checkpoint_ref),
            ("native_input_collection", self.native_input_collection_ref),
            ("native_input_bindings", self.native_input_bindings_ref),
            ("model_input_use_phase", self.model_input_use_phase_ref),
            ("model_input_successor_selection", self.model_input_successor_selection_ref),
            ("current_cycle_substrate_context", self.context_job_ref),
            ("original_generic_input", self.original_generic_input_ref),
            ("original_profile", self.original_profile_ref),
            ("world_model", self.world_model_ref),
        ]
        for row in self.source_rows:
            prefix = f"source.{row.source_node_id}"
            rows.extend(
                (
                    (f"{prefix}.occurrence", row.occurrence_ref),
                    (f"{prefix}.receipt", row.source_receipt_ref),
                    (f"{prefix}.passport", row.source_passport_ref),
                )
            )
        return tuple(artifacts.input_ref_from_artifact_ref(ref, role=role) for role, ref in rows)


GenericCycleSimulationContextOfferV1.model_rebuild()


class GenericCycleSimulationChildSelectionV1(_StrictModel):
    """Family-verified identity for selecting a configured derived-child profile.

    The complete child problem and its N4/family lineage remain in the record.
    Only the three dynamic lineage references are omitted from the profile key
    by the canonical cycle-substrate selector after family replay.
    """

    schema_version: Literal["policyos.runtime.generic_cycle_simulation_child_selection.v1"] = (
        "policyos.runtime.generic_cycle_simulation_child_selection.v1"
    )
    node_ref: str = Field(min_length=1, strict=True)
    parent_ref: str = Field(min_length=1, strict=True)
    parent_problem: DesignProblem
    parent_handoff: GenericCycleSimulationContextHandoffV1
    problem: DesignProblem
    full_child_problem_ref: str = Field(pattern=_HASH_PATTERN, strict=True)
    parent_problem_ref: str = Field(pattern=_HASH_PATTERN, strict=True)
    source_result_ref: str = Field(pattern=_HASH_PATTERN, strict=True)
    source_atom_refs: tuple[str, ...] = ()
    semantic_ref: str = Field(pattern=_HASH_PATTERN, strict=True)
    n4_source_ref: ArtifactRef
    n4_child_profile_family_ref: ArtifactRef
    profile_selection_ref: str = Field(pattern=_HASH_PATTERN, strict=True)

    @model_validator(mode="after")
    def _verify_child_identity(self) -> GenericCycleSimulationChildSelectionV1:
        source = self.problem.runtime_hints.get("n4_candidate_child_source")
        if (
            type(self.n4_source_ref) is not ArtifactRef
            or self.n4_source_ref.kind != "runtime.generation_source_handoff"
            or self.n4_source_ref.media_type != "application/json"
            or type(self.n4_child_profile_family_ref) is not ArtifactRef
            or self.n4_child_profile_family_ref.kind != _CHILD_PROFILE_FAMILY_KIND
            or self.n4_child_profile_family_ref.media_type != "application/json"
            or self.parent_handoff.n4_child_profile_family_ref != self.n4_child_profile_family_ref
            or cycle_job_design_problem_ref(self.parent_problem) != self.parent_problem_ref
            or self.parent_handoff.profile.profile_selection_kind != "problem"
            or self.parent_handoff.profile.profile_selection_ref
            != cycle_job_profile_selection_ref(self.parent_problem)
            or self.parent_handoff.context.design_problem_ref != self.parent_problem_ref
            or self.full_child_problem_ref != cycle_job_design_problem_ref(self.problem)
            or not isinstance(source, dict)
            or source.get("purpose") != "candidate_lever_exploration_only"
            or source.get("parent_design_problem_ref") != self.parent_problem_ref
            or source.get("source_result_ref") != self.source_result_ref
            or tuple(source.get("source_atom_refs", ())) != self.source_atom_refs
            or source.get("semantic_ref") != self.semantic_ref
            or not self.source_atom_refs
            or self.source_atom_refs != tuple(sorted(set(self.source_atom_refs)))
            or any(
                not isinstance(item, str) or not item.startswith("sha256:")
                for item in self.source_atom_refs
            )
            or self.profile_selection_ref
            != generic_n4_child_profile_selection_ref(
                self.problem,
                parent_problem_ref=self.parent_problem_ref,
                source_result_ref=self.source_result_ref,
                source_atom_refs=self.source_atom_refs,
                semantic_ref=self.semantic_ref,
            )
        ):
            raise ValueError("generic_cycle_simulation_child_selection_binding_mismatch")
        return self


_N5_INPUT_KIND = "runtime.quality.generic_cycle_simulation_n5_input"
_N5_INPUT_SCHEMA = "policyos.runtime.generic_cycle_simulation_n5_input.v1"
_N5_NATIVE_INPUT_SCHEMA = "policyos.runtime.generic_cycle_simulation_n5_input.v2"
_N5_EXECUTION_KIND = "runtime.quality.generic_cycle_simulation_n5_execution"
_N5_EXECUTION_SCHEMA = "policyos.runtime.generic_cycle_simulation_n5_execution.v1"
_N5_EXECUTION_V2_SCHEMA = "policyos.runtime.generic_cycle_simulation_n5_execution.v2"
_N5_EXECUTION_V3_SCHEMA = "policyos.runtime.generic_cycle_simulation_n5_execution.v3"
_N5_EXECUTION_V4_SCHEMA = "policyos.runtime.generic_cycle_simulation_n5_execution.v4"
_N5_EXECUTION_V5_SCHEMA = "policyos.runtime.generic_cycle_simulation_n5_execution.v5"
_N5_TYPED_EXECUTION_SCHEMAS = frozenset(
    {_N5_EXECUTION_V3_SCHEMA, _N5_EXECUTION_V4_SCHEMA, _N5_EXECUTION_V5_SCHEMA}
)
_MODEL_INPUT_OBLIGATION_SET_KIND = "runtime.quality.model_input_obligation_set"
_N5_REQUEST_BINDING_SCHEMA = "policyos.runtime.generic_cycle_simulation_n5_request_binding.v1"
_N5_REQUEST_BINDING_V2_SCHEMA = "policyos.runtime.generic_cycle_simulation_n5_request_binding.v2"
_N5_TYPED_CANON = canon.CanonSpec(forbid_floats=False, exclude_none=False)
_N5_TYPED_CANON_INFO = artifacts.CanonInfo.from_spec(_N5_TYPED_CANON)
_N5_TYPED_CANON_PROFILE_ID = (
    f"{_N5_TYPED_CANON_INFO.name}@{_N5_TYPED_CANON_INFO.version}:"
    f"{canon.fingerprint(_N5_TYPED_CANON_INFO.model_dump(mode='python'))}"
)


def _n5_typed_request_content_hash(request: JointSimulationRequest) -> str:
    """Hash the complete request with Core's pinned typed canonical profile."""
    return canon.fingerprint(
        {
            "schema_version": _N5_REQUEST_BINDING_V2_SCHEMA,
            "canon_profile_id": _N5_TYPED_CANON_PROFILE_ID,
            "request": request,
        },
        prefix=True,
        canon_spec=_N5_TYPED_CANON,
    )


def _n5_typed_execution_content_hash(record: object) -> str:
    """Hash a typed execution body under its versioned canonical profile."""
    if type(record) not in _N5_TYPED_EXECUTION_TYPES:
        raise TypeError("generic_cycle_simulation_n5_execution_v3_untyped")
    return canon.fingerprint(
        {
            "schema_version": record.schema_version,
            "execution": record.model_dump(mode="python", exclude={"content_hash"}),
        },
        prefix=True,
        canon_spec=_N5_TYPED_CANON,
    )


def _same_typed_public_value(left: object, right: object) -> bool:
    """Compare serialized public model values without lossy Python equality."""
    if type(left) is not type(right):
        return False
    if isinstance(left, BaseModel):
        return all(
            field.exclude is True
            or _same_typed_public_value(getattr(left, name), getattr(right, name))
            for name, field in type(left).model_fields.items()
        )
    if isinstance(left, Decimal):
        return left.as_tuple() == right.as_tuple()
    if isinstance(left, float):
        return left.hex() == right.hex()
    if isinstance(left, datetime):
        return (
            left.isoformat() == right.isoformat()
            and left.fold == right.fold
            and type(left.tzinfo) is type(right.tzinfo)
            and str(left.tzinfo) == str(right.tzinfo)
            and left.tzname() == right.tzname()
            and left.utcoffset() == right.utcoffset()
        )
    if isinstance(left, Enum):
        return _same_typed_public_value(left.value, right.value)
    if isinstance(left, Mapping):
        if len(left) != len(right):
            return False
        unmatched_right = list(right.items())
        for left_key, left_value in left.items():
            match_index = next(
                (
                    index
                    for index, (right_key, _) in enumerate(unmatched_right)
                    if _same_typed_public_value(left_key, right_key)
                ),
                None,
            )
            if match_index is None:
                return False
            _, right_value = unmatched_right.pop(match_index)
            if not _same_typed_public_value(left_value, right_value):
                return False
        return not unmatched_right
    if is_dataclass(left):
        return all(
            _same_typed_public_value(getattr(left, item.name), getattr(right, item.name))
            for item in fields(left)
        )
    if isinstance(left, (list, tuple)):
        return len(left) == len(right) and all(
            _same_typed_public_value(left_item, right_item)
            for left_item, right_item in zip(left, right, strict=True)
        )
    if isinstance(left, date):
        return left.isoformat() == right.isoformat()
    if type(left) in {str, int, bool, bytes, type(None)}:
        return bool(left == right)
    return False


def _single_context_value(assumptions: object, prefix: str) -> str | None:
    """Return one non-empty context value for a reserved grounding prefix."""
    if not isinstance(assumptions, (tuple, list)):
        return None
    values = [
        item.removeprefix(prefix)
        for item in assumptions
        if isinstance(item, str) and item.startswith(prefix)
    ]
    return values[0] if len(values) == 1 and values[0] else None


def _validate_n5_typed_request_roundtrip(request: JointSimulationRequest) -> None:
    """Refuse a request if Core cannot reproduce every public typed value."""
    try:
        reopened = JointSimulationRequest.model_validate(
            canon.from_canonical_bytes(canon.to_canonical_bytes(request, _N5_TYPED_CANON))
        )
    except Exception as exc:
        raise ValueError("generic_cycle_simulation_n5_request_canonical_roundtrip_invalid") from exc
    if not _same_typed_public_value(request, reopened):
        raise ValueError("generic_cycle_simulation_n5_request_canonical_roundtrip_mismatch")


class GenericCycleSimulationN5InputV1(_StrictModel):
    """Persisted, source-bound N5 input for one server-owned generic profile."""

    schema_version: Literal[_N5_INPUT_SCHEMA, _N5_NATIVE_INPUT_SCHEMA] = _N5_INPUT_SCHEMA
    authority_purpose: Literal["cycle_input_candidate_only"] = "cycle_input_candidate_only"
    native_world_checkpoint_ref: ArtifactRef | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    original_generic_input_ref: ArtifactRef | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    native_current_profile_selection_ref: str | None = Field(
        default=None, pattern=_HASH_PATTERN, strict=True, exclude_if=lambda value: value is None
    )
    job_id: str = Field(min_length=1, strict=True)
    run_id: str = Field(min_length=1, strict=True)
    source_run_id: str = Field(min_length=1, strict=True)
    tenant_id: str = Field(min_length=1, strict=True)
    cell_id: str = Field(min_length=1, strict=True)
    design_problem_ref: str = Field(pattern=_HASH_PATTERN, strict=True)
    cycle_index: int = Field(ge=0, strict=True)
    n4_source_ref: ArtifactRef
    n4_child_profile_family_ref: ArtifactRef | None = None
    n4_child_profile_set_ref: ArtifactRef | None = None
    child_selection: GenericCycleSimulationChildSelectionV1 | None = None
    context_job_ref: ArtifactRef
    profile_ref: ArtifactRef
    profile: GenericCycleSimulationProfileV1
    candidate_id: str = Field(min_length=1, strict=True)
    candidate_atom_hash: str = Field(pattern=_HASH_PATTERN, strict=True)
    outcome_variable: str = Field(min_length=1, strict=True)
    n5: _GenericCycleN5RequestProfile
    component_materializations: tuple[
        CandidateScenarioMaterializationV1 | CandidateScenarioNumericMaterializationV1, ...
    ] = Field(default=(), exclude_if=lambda value: not value)
    content_hash: str = Field(pattern=_HASH_PATTERN, strict=True)

    @model_validator(mode="after")
    def _bind_n5_input(self) -> GenericCycleSimulationN5InputV1:
        native_fields = {
            "native_world_checkpoint_ref",
            "original_generic_input_ref",
            "native_current_profile_selection_ref",
        }
        if self.schema_version == _N5_INPUT_SCHEMA:
            if native_fields.intersection(self.model_fields_set):
                raise ValueError("generic_native_world_input_legacy_fields_forbidden")
        elif (
            not _is_selected_json_ref(
                self.native_world_checkpoint_ref,
                "runtime_quality.acquisition_candidate_world_checkpoint",
            )
            or not _is_selected_json_ref(self.original_generic_input_ref, _N5_INPUT_KIND)
            or self.native_current_profile_selection_ref is None
            or not _is_generic_program_graph_n5_profile(self.n5)
            or self.child_selection is not None
            or self.n4_child_profile_family_ref is not None
            or self.n4_child_profile_set_ref is not None
        ):
            raise ValueError("generic_native_world_input_subject_invalid")
        refs = (
            (self.n4_source_ref, "runtime.generation_source_handoff"),
            (self.context_job_ref, "runtime.quality.cycle_substrate_context_job"),
            (self.profile_ref, _PROFILE_KIND),
        )
        if any(
            type(ref) is not ArtifactRef or ref.kind != kind or ref.media_type != "application/json"
            for ref, kind in refs
        ):
            raise ValueError("generic_cycle_simulation_n5_input_ref_invalid")
        if self.n4_child_profile_family_ref is not None and (
            type(self.n4_child_profile_family_ref) is not ArtifactRef
            or self.n4_child_profile_family_ref.kind != _CHILD_PROFILE_FAMILY_KIND
            or self.n4_child_profile_family_ref.media_type != "application/json"
        ):
            raise ValueError("generic_cycle_simulation_n5_child_family_ref_invalid")
        if self.n4_child_profile_set_ref is not None and (
            type(self.n4_child_profile_set_ref) is not ArtifactRef
            or self.n4_child_profile_set_ref.kind
            != "runtime.quality.recursive_n4_child_profile_set"
            or self.n4_child_profile_set_ref.media_type != "application/json"
        ):
            raise ValueError("generic_cycle_simulation_n5_child_set_ref_invalid")
        if self.n5 != self.profile.n5:
            raise ValueError("generic_cycle_simulation_n5_profile_mismatch")
        materialized_profile = isinstance(self.n5, GenericCycleN5RequestProfileV3)
        if materialized_profile != bool(self.component_materializations):
            raise ValueError("generic_cycle_simulation_n5_materialization_missing_or_unexpected")
        if any(
            item.profile_hash != self.profile.content_hash
            or item.problem_ref != self.design_problem_ref
            or item.context_job_ref != str(self.context_job_ref.artifact_id)
            or item.source_handoff_ref != str(self.n4_source_ref.artifact_id)
            or item.world_model_record_hash
            != self.profile.context_inputs.world_model_record.content_hash
            or item.candidate_id != self.candidate_id
            or item.original_atom_hash != self.candidate_atom_hash
            for item in self.component_materializations
        ):
            raise ValueError("generic_cycle_simulation_n5_materialization_binding_mismatch")
        if self.profile.profile_selection_kind == "n4_candidate_child" and (
            self.n4_child_profile_family_ref is None
            or self.n4_child_profile_set_ref is None
            or self.child_selection is None
        ):
            raise ValueError("generic_cycle_simulation_n5_child_family_or_set_missing")
        if self.profile.profile_selection_kind == "problem" and (
            self.child_selection is not None or self.n4_child_profile_set_ref is not None
        ):
            raise ValueError("generic_cycle_simulation_parent_input_has_child_binding")
        if (
            _is_generic_program_graph_n5_profile(self.n5)
            and self.n4_child_profile_family_ref is not None
        ):
            raise ValueError("generic_cycle_program_graph_child_family_unsupported")
        if self.child_selection is not None and (
            cycle_job_design_problem_ref(self.child_selection.problem) != self.design_problem_ref
            or self.child_selection.profile_selection_ref != self.profile.profile_selection_ref
            or self.child_selection.n4_child_profile_family_ref != self.n4_child_profile_family_ref
        ):
            raise ValueError("generic_cycle_simulation_n5_child_selection_mismatch")
        if self.outcome_variable not in self.n5.baseline_state:
            raise ValueError("generic_cycle_simulation_n5_outcome_baseline_missing")
        expected = gy_content_hash(self.model_dump(mode="json", exclude={"content_hash"}))
        if self.content_hash != expected:
            raise ValueError("generic_cycle_simulation_n5_input_content_hash_mismatch")
        return self


class GenericCycleSimulationN5RequestBindingV1(_StrictModel):
    """Bind the complete controller request to the persisted N5 input."""

    schema_version: Literal[_N5_REQUEST_BINDING_SCHEMA] = _N5_REQUEST_BINDING_SCHEMA
    authority_purpose: Literal["cycle_input_candidate_only"] = "cycle_input_candidate_only"
    request: JointSimulationRequest
    request_content_hash: str = Field(pattern=_HASH_PATTERN, strict=True)

    @model_validator(mode="after")
    def _request_content_is_bound(self) -> GenericCycleSimulationN5RequestBindingV1:
        expected = (
            _n5_typed_request_content_hash(self.request)
            if self.schema_version == _N5_REQUEST_BINDING_V2_SCHEMA
            else gy_content_hash(self.request.model_dump(mode="json"))
        )
        if self.request_content_hash != expected:
            raise ValueError("generic_cycle_simulation_n5_request_content_hash_mismatch")
        return self


class GenericCycleSimulationN5RequestBindingV2(GenericCycleSimulationN5RequestBindingV1):
    """Bind a request under the exact Core typed canonical profile."""

    schema_version: Literal[_N5_REQUEST_BINDING_V2_SCHEMA] = _N5_REQUEST_BINDING_V2_SCHEMA
    canon_profile_id: Literal[_N5_TYPED_CANON_PROFILE_ID]

    @classmethod
    def from_request(
        cls, request: JointSimulationRequest
    ) -> GenericCycleSimulationN5RequestBindingV2:
        """Create a binding only when typed Core round-trip is lossless."""
        if type(request) is not JointSimulationRequest:
            raise TypeError("generic_cycle_simulation_n5_request_untyped")
        _validate_n5_typed_request_roundtrip(request)
        return cls(
            canon_profile_id=_N5_TYPED_CANON_PROFILE_ID,
            request=request,
            request_content_hash=_n5_typed_request_content_hash(request),
        )

    @model_validator(mode="after")
    def _typed_request_is_recoverable(self) -> GenericCycleSimulationN5RequestBindingV2:
        _validate_n5_typed_request_roundtrip(self.request)
        if self.request_content_hash != _n5_typed_request_content_hash(self.request):
            raise ValueError("generic_cycle_simulation_n5_request_content_hash_mismatch")
        return self


class GenericCycleSimulationN5ExecutionV1(_StrictModel):
    """Persisted binding of one N5 result to its exact source-bound input."""

    schema_version: Literal[_N5_EXECUTION_SCHEMA] = _N5_EXECUTION_SCHEMA
    authority_purpose: Literal["cycle_input_candidate_only"] = "cycle_input_candidate_only"
    status: Literal["joint_simulated", "simulation_blocked"]
    job_id: str = Field(min_length=1, strict=True)
    run_id: str = Field(min_length=1, strict=True)
    source_run_id: str = Field(min_length=1, strict=True)
    tenant_id: str = Field(min_length=1, strict=True)
    cell_id: str = Field(min_length=1, strict=True)
    input_ref: ArtifactRef
    result_ref: ArtifactRef | None = None
    n4_source_ref: ArtifactRef
    n4_child_profile_family_ref: ArtifactRef | None = None
    n4_child_profile_set_ref: ArtifactRef | None = None
    context_job_ref: ArtifactRef
    profile_ref: ArtifactRef
    child_selection: GenericCycleSimulationChildSelectionV1 | None = None
    profile_selection_ref: str = Field(pattern=_HASH_PATTERN, strict=True)
    world_model_record_content_hash: str = Field(pattern=_HASH_PATTERN, strict=True)
    candidate_id: str = Field(min_length=1, strict=True)
    candidate_atom_hash: str = Field(pattern=_HASH_PATTERN, strict=True)
    outcome_variable: str = Field(min_length=1, strict=True)
    limitation_code: str | None = Field(default=None, min_length=1, strict=True)
    content_hash: str = Field(pattern=_HASH_PATTERN, strict=True)

    @model_validator(mode="after")
    def _bind_execution(self) -> GenericCycleSimulationN5ExecutionV1:
        refs = (
            (self.input_ref, _N5_INPUT_KIND),
            (self.n4_source_ref, "runtime.generation_source_handoff"),
            (self.context_job_ref, "runtime.quality.cycle_substrate_context_job"),
            (self.profile_ref, _PROFILE_KIND),
        )
        if any(
            type(ref) is not ArtifactRef or ref.kind != kind or ref.media_type != "application/json"
            for ref, kind in refs
        ):
            raise ValueError("generic_cycle_simulation_n5_execution_ref_invalid")
        if self.result_ref is not None and (
            type(self.result_ref) is not ArtifactRef
            or self.result_ref.kind != "polisyos.runtime.joint_simulation_result"
            or self.result_ref.media_type != "application/json"
        ):
            raise ValueError("generic_cycle_simulation_n5_execution_result_ref_invalid")
        if self.n4_child_profile_family_ref is not None and (
            type(self.n4_child_profile_family_ref) is not ArtifactRef
            or self.n4_child_profile_family_ref.kind != _CHILD_PROFILE_FAMILY_KIND
            or self.n4_child_profile_family_ref.media_type != "application/json"
        ):
            raise ValueError("generic_cycle_simulation_n5_execution_child_family_ref_invalid")
        if self.n4_child_profile_set_ref is not None and (
            type(self.n4_child_profile_set_ref) is not ArtifactRef
            or self.n4_child_profile_set_ref.kind
            != "runtime.quality.recursive_n4_child_profile_set"
            or self.n4_child_profile_set_ref.media_type != "application/json"
        ):
            raise ValueError("generic_cycle_simulation_n5_execution_child_set_ref_invalid")
        if self.n4_child_profile_set_ref is not None and self.n4_child_profile_family_ref is None:
            raise ValueError("generic_cycle_simulation_n5_execution_child_family_missing")
        if self.status == "joint_simulated" and self.result_ref is None:
            raise ValueError("generic_cycle_simulation_n5_execution_result_missing")
        if (
            self.status == "simulation_blocked"
            and self.result_ref is None
            and not self.limitation_code
        ):
            raise ValueError("generic_cycle_simulation_n5_execution_limitation_missing")
        if self.status == "joint_simulated" and self.limitation_code is not None:
            raise ValueError("generic_cycle_simulation_n5_execution_success_has_limitation")
        if (self.child_selection is None) != (self.n4_child_profile_set_ref is None):
            raise ValueError("generic_cycle_simulation_n5_execution_child_selection_pair_mismatch")
        if self.child_selection is not None and (
            self.child_selection.profile_selection_ref != self.profile_selection_ref
            or self.child_selection.n4_child_profile_family_ref != self.n4_child_profile_family_ref
        ):
            raise ValueError("generic_cycle_simulation_n5_execution_child_selection_mismatch")
        expected = (
            _n5_typed_execution_content_hash(self)
            if self.schema_version in _N5_TYPED_EXECUTION_SCHEMAS
            else gy_content_hash(self.model_dump(mode="json", exclude={"content_hash"}))
        )
        if self.content_hash != expected:
            raise ValueError("generic_cycle_simulation_n5_execution_content_hash_mismatch")
        return self


class GenericCycleSimulationN5ExecutionV2(GenericCycleSimulationN5ExecutionV1):
    """Current execution record carrying the complete canonical N5 request."""

    schema_version: Literal[_N5_EXECUTION_V2_SCHEMA] = _N5_EXECUTION_V2_SCHEMA
    request_binding: GenericCycleSimulationN5RequestBindingV1 | None = None

    @model_validator(mode="after")
    def _bind_request_to_execution(self) -> GenericCycleSimulationN5ExecutionV2:
        if self.status == "joint_simulated" and self.request_binding is None:
            raise ValueError("generic_cycle_simulation_n5_execution_request_binding_missing")
        if self.request_binding is not None:
            request = self.request_binding.request
            if request.world_model_record.content_hash != self.world_model_record_content_hash:
                raise ValueError("generic_cycle_simulation_n5_execution_request_wmr_mismatch")
            if request.selected_outcomes != (self.outcome_variable,):
                raise ValueError("generic_cycle_simulation_n5_execution_request_outcome_mismatch")
            if tuple(atom.intervention_id for atom in request.intervention_atoms) == ():
                raise ValueError("generic_cycle_simulation_n5_execution_request_atoms_missing")
        return self


class GenericCycleSimulationN5ExecutionV3(GenericCycleSimulationN5ExecutionV2):
    """Current execution with a typed request binding and Core CAS profile."""

    schema_version: Literal[_N5_EXECUTION_V3_SCHEMA] = _N5_EXECUTION_V3_SCHEMA
    request_binding: GenericCycleSimulationN5RequestBindingV2 = Field(...)
    initial_method_input_purpose: Literal["current_use_method_input_revalidation"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @property
    def current_method_input_bindings_ref(self) -> ArtifactRef | None:
        """Expose the recorded execution projection, never the WMR's own binding."""
        if self.initial_method_input_purpose is None:
            return None
        plans = self.request_binding.request.engine_plan
        selected = plans[0].program_semantic_input_bindings_ref if len(plans) == 1 else None
        return _current_method_base_artifact_ref(selected) if selected is not None else None

    @model_validator(mode="after")
    def _typed_request_binding_is_current(self) -> GenericCycleSimulationN5ExecutionV3:
        if type(self.request_binding) is not GenericCycleSimulationN5RequestBindingV2:
            raise ValueError("generic_cycle_simulation_n5_execution_request_binding_v2_required")
        validated = GenericCycleSimulationN5RequestBindingV2.model_validate(
            self.request_binding.model_dump(mode="python")
        )
        if validated != self.request_binding:
            raise ValueError("generic_cycle_simulation_n5_execution_request_binding_mismatch")
        if self.initial_method_input_purpose is not None and (
            self.schema_version != _N5_EXECUTION_V3_SCHEMA
            or (self.status == "simulation_blocked" and self.result_ref is not None)
            or len(self.request_binding.request.engine_plan) != 1
            or self.request_binding.request.engine_plan[0].engine_kind != "program_graph"
            or not _is_selected_json_ref(
                self.current_method_input_bindings_ref, "foundry.input_bindings"
            )
        ):
            raise ValueError("generic_cycle_simulation_initial_method_selection_invalid")
        return self


class GenericCycleSimulationN5ExecutionV4(GenericCycleSimulationN5ExecutionV3):
    """Typed V3 request plus the selected obligations for a blocked N5 run."""

    schema_version: Literal[_N5_EXECUTION_V4_SCHEMA] = _N5_EXECUTION_V4_SCHEMA
    model_input_obligation_set_ref: ArtifactRef

    @model_validator(mode="after")
    def _selected_model_input_obligations_are_blocked(self) -> GenericCycleSimulationN5ExecutionV4:
        obligation_ref = self.model_input_obligation_set_ref
        if (
            not _is_selected_json_ref(obligation_ref, _MODEL_INPUT_OBLIGATION_SET_KIND)
            or self.status != "simulation_blocked"
            or self.result_ref is not None
            or self.limitation_code != "n5_model_input_obligations_required"
        ):
            raise ValueError(
                "generic_cycle_simulation_n5_execution_model_input_obligation_binding_invalid"
            )
        return self


class GenericCycleSimulationN5ExecutionV5(GenericCycleSimulationN5ExecutionV3):
    """A successful candidate N5 result from one protected semantic successor."""

    schema_version: Literal[_N5_EXECUTION_V5_SCHEMA] = _N5_EXECUTION_V5_SCHEMA
    semantic_successor_ref: ArtifactRef
    action_job_id: str = Field(min_length=1, strict=True)

    @model_validator(mode="after")
    def _require_semantic_successor(self) -> GenericCycleSimulationN5ExecutionV5:
        plans = self.request_binding.request.engine_plan
        if (
            self.status != "joint_simulated"
            or not _is_selected_json_ref(
                self.result_ref, "polisyos.runtime.joint_simulation_result"
            )
            or not _is_selected_json_ref(
                self.semantic_successor_ref, MODEL_INPUT_SUCCESSOR_SELECTION_KIND
            )
            or self.action_job_id == self.job_id
            or self.n4_child_profile_family_ref is not None
            or len(plans) != 1
            or plans[0].engine_kind != "program_graph"
            or plans[0].program_semantic_input_bindings_ref is None
        ):
            raise ValueError("generic_cycle_simulation_n5_semantic_successor_binding_invalid")
        return self


_N5_TYPED_EXECUTION_TYPES = (
    GenericCycleSimulationN5ExecutionV3,
    GenericCycleSimulationN5ExecutionV4,
    GenericCycleSimulationN5ExecutionV5,
)


GenericCycleSimulationN5ExecutionRecord = (
    GenericCycleSimulationN5ExecutionV1
    | GenericCycleSimulationN5ExecutionV2
    | GenericCycleSimulationN5ExecutionV3
    | GenericCycleSimulationN5ExecutionV4
    | GenericCycleSimulationN5ExecutionV5
)


class GenericN5ExecutionJoinExpectation(_StrictModel):
    """Cycle-owned identities that a reopened generic execution must match."""

    input_ref: ArtifactRef
    result_ref: ArtifactRef | None
    status: Literal["joint_simulated", "simulation_blocked"]
    model_input_obligation_set_ref: ArtifactRef | None
    semantic_successor_ref: ArtifactRef | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    n4_source_ref: ArtifactRef
    context_job_ref: ArtifactRef
    profile_ref: ArtifactRef
    child_family_ref: ArtifactRef | None
    child_set_ref: ArtifactRef | None
    profile_selection_ref: str
    profile: GenericCycleSimulationProfileV1 | None = None
    child_selection: GenericCycleSimulationChildSelectionV1 | None = None
    design_problem_ref: str
    outcome_variable: str
    cycle_index: int
    candidate_id: str
    candidate_atom_hash: str
    world_model_record_content_hash: str
    job_id: str
    run_id: str
    source_run_id: str
    tenant_id: str
    cell_id: str

    @model_validator(mode="after")
    def _selected_obligation_ref_matches_blocked_expectation(
        self,
    ) -> GenericN5ExecutionJoinExpectation:
        obligation_ref = self.model_input_obligation_set_ref
        if obligation_ref is not None and (
            not _is_selected_json_ref(obligation_ref, _MODEL_INPUT_OBLIGATION_SET_KIND)
            or self.status != "simulation_blocked"
            or self.result_ref is not None
        ):
            raise ValueError("generic_n5_join_model_input_obligation_ref_invalid")
        if self.semantic_successor_ref is not None and (
            self.status != "joint_simulated"
            or self.result_ref is None
            or not _is_selected_json_ref(
                self.semantic_successor_ref, MODEL_INPUT_SUCCESSOR_SELECTION_KIND
            )
        ):
            raise ValueError("generic_n5_join_semantic_successor_ref_invalid")
        return self


class GenericN5ExecutionJoinOutcome(_StrictModel):
    """Candidate-only evidence for one independently reopened execution join."""

    status: Literal["resolved", "unavailable", "invalid", "mismatch", "not_established"]
    code: str | None = None
    execution: (
        GenericCycleSimulationN5ExecutionV3
        | GenericCycleSimulationN5ExecutionV4
        | GenericCycleSimulationN5ExecutionV5
        | None
    ) = None
    input_record: GenericCycleSimulationN5InputV1 | None = None
    authority_purpose: Literal["cycle_input_candidate_only"] = "cycle_input_candidate_only"

    @model_validator(mode="after")
    def _consistent_outcome(self) -> GenericN5ExecutionJoinOutcome:
        if self.status == "resolved":
            if self.execution is None or self.input_record is None or self.code is not None:
                raise ValueError("generic_n5_join_resolved_shape_invalid")
        elif self.execution is not None or self.input_record is not None or not self.code:
            raise ValueError("generic_n5_join_refusal_shape_invalid")
        return self


@dataclass(frozen=True, slots=True)
class GenericN5ResolvedResult:
    """Ephemeral selected N5 result and runtime request verified by its owner."""

    result: JointSimulationResult
    request: JointSimulationRequest
    initial_method_input: GenericN5InitialMethodInputRequest | None = None
    input_record: GenericCycleSimulationN5InputV1 | None = None


@dataclass(frozen=True, slots=True)
class _ReplayedBlockedGenericN5:
    basis: SelectedProgramGraphInputBasis
    request: JointSimulationRequest
    candidate: object
    problem: DesignProblem


@dataclass(frozen=True, slots=True)
class GenericN5InitialMethodInputRequest:
    """Fresh candidate input selection over the unchanged WMR physical prestate.

    This preparation does not appoint an action, grant current authority, or
    contain a numerical result. Its binding is an execution projection, not
    the immutable WMR's own binding selection.
    """

    request: JointSimulationRequest
    preflight: ProgramGraphInputPreflight
    current_method_input_bindings_ref: ArtifactRef


@dataclass(frozen=True, slots=True)
class GenericN5SemanticSuccessorRequest:
    """Recomputed request and original preflight for one selected semantic input."""

    input_record: GenericCycleSimulationN5InputV1
    candidate: object
    problem: DesignProblem
    request: JointSimulationRequest
    preflight: ProgramGraphInputPreflight
    selection: ModelInputSuccessorSelection

    @property
    def action_job_id(self) -> str:
        """Return the separate job selected for numerical use."""
        return self.selection.action_job_id


def parse_generic_cycle_simulation_n5_execution(
    payload: object,
) -> GenericCycleSimulationN5ExecutionRecord:
    """Parse one known N5 execution wire version without upgrading history."""
    if not isinstance(payload, dict):
        raise ValueError("generic_cycle_simulation_n5_execution_payload_invalid")
    version = payload.get("schema_version")
    if version == _N5_EXECUTION_SCHEMA:
        return GenericCycleSimulationN5ExecutionV1.model_validate(payload)
    if version == _N5_EXECUTION_V2_SCHEMA:
        return GenericCycleSimulationN5ExecutionV2.model_validate(payload)
    if version == _N5_EXECUTION_V3_SCHEMA:
        return GenericCycleSimulationN5ExecutionV3.model_validate(payload)
    if version == _N5_EXECUTION_V4_SCHEMA:
        return GenericCycleSimulationN5ExecutionV4.model_validate(payload)
    if version == _N5_EXECUTION_V5_SCHEMA:
        return GenericCycleSimulationN5ExecutionV5.model_validate(payload)
    raise ValueError("generic_cycle_simulation_n5_execution_schema_unsupported")


class GenericCycleSimulationAdmissionOwner:
    """Select server profiles and persist/replay current-job context handoffs."""

    def __init__(
        self,
        *,
        profiles: Sequence[GenericCycleSimulationProfileV1],
        store: artifacts.ArtifactStore,
    ) -> None:
        by_id: dict[str, GenericCycleSimulationProfileV1] = {}
        by_selection: dict[tuple[str, str], str] = {}
        for raw in profiles:
            if type(raw) is not GenericCycleSimulationProfileV1:
                raise TypeError("generic_cycle_simulation_profile_untyped")
            profile = GenericCycleSimulationProfileV1.model_validate(raw.model_dump(mode="python"))
            if profile.profile_id in by_id:
                raise ValueError("generic_cycle_simulation_profile_id_duplicate")
            selection_key = (
                profile.profile_selection_kind,
                profile.profile_selection_ref,
            )
            if selection_key in by_selection:
                raise ValueError("generic_cycle_simulation_profile_selection_ambiguous")
            by_id[profile.profile_id] = profile
            by_selection[selection_key] = profile.profile_id
        self._profiles = by_id
        self._profile_ids_by_selection = by_selection
        self._store = store
        self._native_world_action_owner: object | None = None
        self._native_action_control_store: object | None = None
        self._native_action_event_log: object | None = None

    def bind_native_world_action_owner(self, service: object) -> None:
        """Bind the existing Control action/history owners without issuing a grant."""
        from polisyos.runtime.quality.native_generic_context import bind_native_world_action_owner

        bind_native_world_action_owner(self, service)

    def bind_native_world_history(self, *, control_store: object, event_log: object) -> None:
        """Supply the actual read-only backend needed by recorded action facts."""
        from polisyos.runtime.quality.native_generic_context import bind_native_world_history

        bind_native_world_history(self, control_store=control_store, event_log=event_log)

    def admit_native_world_context(
        self, *, checkpoint_ref: ArtifactRef, problem: DesignProblem, repo_root: Path | None = None
    ) -> GenericCycleNativeWorldContextHandoffV1:
        """Issue a typed current-action context for the actual selected native world."""
        from polisyos.runtime.quality.native_generic_context import admit_native_world_context

        return admit_native_world_context(
            self, checkpoint_ref=checkpoint_ref, problem=problem, repo_root=repo_root
        )

    def admit_native_model_input_use_world_context(
        self, *, problem: DesignProblem, repo_root: Path | None = None
    ) -> GenericCycleNativeWorldContextHandoffV1:
        """Bind a current ModelInputUse lease to its selected historical Native world."""
        from polisyos.runtime.quality.native_generic_context import (
            admit_native_model_input_use_world_context,
        )

        return admit_native_model_input_use_world_context(
            self, problem=problem, repo_root=repo_root
        )

    def resolve_native_model_input_use_source_selection(
        self, *, worker: VerifiedModelInputUseWorker, problem: DesignProblem
    ) -> NativeModelInputUseSourceSelection:
        """Reopen the complete Native source denominator under a verified use worker."""
        from polisyos.runtime.quality.native_generic_context import (
            resolve_native_model_input_use_source_selection,
        )

        return resolve_native_model_input_use_source_selection(self, worker=worker, problem=problem)

    def resolve_native_model_input_use_world_selection(
        self, checkpoint_ref: ArtifactRef
    ) -> NativeModelInputUseWorldSelection:
        """Replay the typed Native-use checkpoint without asserting currentness."""
        from polisyos.runtime.quality.native_generic_context import (
            replay_native_model_input_use_world_selection,
        )

        return replay_native_model_input_use_world_selection(self, checkpoint_ref=checkpoint_ref)

    def resolve_native_world_handoff(
        self,
        *,
        handoff: GenericCycleNativeWorldContextHandoffV1,
        problem: DesignProblem,
        context_owner: CycleSubstrateContextArtifactOwner | None = None,
        repo_root: Path | None = None,
    ) -> GenericCycleNativeWorldContextHandoffV1:
        """Reconcile the native wrapper without borrowing an NL worker scope."""
        from polisyos.runtime.quality.native_generic_context import resolve_native_world_handoff

        return resolve_native_world_handoff(
            self,
            handoff=handoff,
            problem=problem,
            context_owner=context_owner,
            repo_root=repo_root,
        )

    def _selected_verification_replay_owner(self) -> GenericCycleSimulationAdmissionOwner:
        """Preserve recorded Native history in the existing selected-read boundary.

        The replay owner receives no live action service or current-use grant.
        Its diagnostic reader uses the same actual history backend and the
        selected CAS reader, so the existing Native history bind stays exact.
        """
        from polisyos.runtime.quality.event_log import RuntimeDiagnosticEventLog

        control = self._native_action_control_store
        event_log = self._native_action_event_log
        if (control is None) != (event_log is None) or (
            event_log is not None
            and (
                type(event_log) is not RuntimeDiagnosticEventLog
                or event_log.artifact_store is not self._store
                or event_log._store is not control
            )
        ):
            raise CycleSubstrateContextOwnerError("generic_native_world_history_owner_mismatch")
        if (
            type(self._store) is artifacts.SelectedProfileVerificationReader
            and self._native_world_action_owner is None
        ):
            return self
        reader = (
            self._store
            if type(self._store) is artifacts.SelectedProfileVerificationReader
            else artifacts.SelectedProfileVerificationReader(self._store)
        )
        replay = GenericCycleSimulationAdmissionOwner(profiles=self.profiles, store=reader)
        if control is not None and event_log is not None:
            replay.bind_native_world_history(
                control_store=control,
                event_log=RuntimeDiagnosticEventLog(store=control, artifact_store=reader),
            )
        return replay

    def _effective_input_profile(
        self, input_record: GenericCycleSimulationN5InputV1
    ) -> GenericCycleSimulationProfileV1:
        if input_record.native_world_checkpoint_ref is None:
            return input_record.profile
        from polisyos.runtime.quality.native_generic_context import effective_native_input_profile

        return effective_native_input_profile(self, input_record)

    def _resolve_current_input_profile(self, input_record: GenericCycleSimulationN5InputV1) -> None:
        if input_record.native_world_checkpoint_ref is not None:
            from polisyos.runtime.quality.native_generic_context import require_current_native_input

            require_current_native_input(self, input_record)
            return
        self.resolve_profile(
            input_record.profile_ref,
            expected_profile=input_record.profile,
            job_id=input_record.job_id,
            run_id=input_record.run_id,
            tenant_id=input_record.tenant_id,
            cell_id=input_record.cell_id,
        )

    @property
    def profiles(self) -> tuple[GenericCycleSimulationProfileV1, ...]:
        """Return the immutable server-configured profile set."""
        return tuple(self._profiles.values())

    @property
    def store(self) -> artifacts.ArtifactStore:
        """Return the exact runtime-owned CAS used for every handoff."""
        return self._store

    def configured_profile_id_for_selection_ref(self, profile_selection_ref: str) -> str:
        """Return the unique configured member for an exact problem selection.

        This is a lookup only. The caller must still pass the returned ID to
        :meth:`admit_context`, which rechecks the selected problem and worker
        scope before issuing a persisted handoff.
        """
        if not isinstance(profile_selection_ref, str) or not profile_selection_ref.strip():
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_profile_selection_not_established"
            )
        profile_id = self._profile_ids_by_selection.get(("problem", profile_selection_ref))
        if profile_id is None:
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_profile_selection_not_configured"
            )
        return profile_id

    def admit_context(
        self,
        *,
        generic_simulation_profile_id: str,
        problem: DesignProblem,
        job_id: str,
        run_id: str,
        tenant_id: str,
        cell_id: str,
        verified_nl_job_scope: VerifiedNLJobScope,
    ) -> GenericCycleSimulationContextOfferV1:
        """Resolve a server-configured profile against the full problem key."""
        self._require_scope(
            job_id=job_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            verified_nl_job_scope=verified_nl_job_scope,
        )
        if type(problem) is not DesignProblem:
            raise CycleSubstrateContextOwnerError("generic_cycle_simulation_problem_untyped")
        profile = self._profiles.get(generic_simulation_profile_id)
        if profile is None:
            raise CycleSubstrateContextOwnerError("generic_cycle_simulation_profile_not_configured")
        if (
            profile.profile_selection_kind != "problem"
            or profile.profile_selection_ref != cycle_job_profile_selection_ref(problem)
        ):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_profile_problem_mismatch"
            )
        return self._admit_profile(
            profile=profile,
            problem=problem,
            job_id=job_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            verified_nl_job_scope=verified_nl_job_scope,
        )

    @staticmethod
    def _rebind_child_selection_for_problem(
        *,
        child_selection: GenericCycleSimulationChildSelectionV1 | None,
        problem: DesignProblem,
        profile: GenericCycleSimulationProfileV1,
    ) -> GenericCycleSimulationChildSelectionV1:
        """Derive the current full selection from verified initial child lineage."""

        if type(child_selection) is not GenericCycleSimulationChildSelectionV1:
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_child_handoff_selection_missing"
            )
        selection_payload = child_selection.model_dump(mode="python")
        selection_payload.update(
            {
                "problem": problem,
                "full_child_problem_ref": cycle_job_design_problem_ref(problem),
                "profile_selection_ref": generic_n4_child_profile_selection_ref(
                    problem,
                    parent_problem_ref=child_selection.parent_problem_ref,
                    source_result_ref=child_selection.source_result_ref,
                    source_atom_refs=child_selection.source_atom_refs,
                    semantic_ref=child_selection.semantic_ref,
                ),
            }
        )
        rebound = GenericCycleSimulationChildSelectionV1.model_validate(selection_payload)
        if rebound.profile_selection_ref != profile.profile_selection_ref:
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_child_profile_problem_mismatch"
            )
        return rebound

    def reissue_handoff_for_problem(
        self,
        *,
        handoff: GenericCycleSimulationContextHandoffV1,
        previous_problem: DesignProblem,
        problem: DesignProblem,
        verified_nl_job_scope: VerifiedNLJobScope,
        context_owner: CycleSubstrateContextArtifactOwner,
        repo_root: Path,
        source_context_job_ref: ArtifactRef | None = None,
        cycle_context_job_ref: ArtifactRef | None = None,
        child_selection: GenericCycleSimulationChildSelectionV1 | None = None,
    ) -> tuple[
        GenericCycleSimulationContextHandoffV1,
        GenericCycleSimulationChildSelectionV1 | None,
    ]:
        """Reissue one configured N5 handoff for the exact current problem.

        A source-profile context is accepted only after the current-job context
        owner resolves it. The generic N5 profile remains the source of WMR,
        NCM, registry, and request settings; the persisted V5 context adds the
        current source-owner projection while retaining the full problem hash.
        """
        if type(previous_problem) is not DesignProblem or type(problem) is not DesignProblem:
            raise CycleSubstrateContextOwnerError("generic_cycle_simulation_rebind_problem_untyped")
        if type(context_owner) is not CycleSubstrateContextArtifactOwner:
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_context_owner_not_canonical"
            )
        if context_owner._store is not self._store:
            raise CycleSubstrateContextOwnerError("generic_cycle_simulation_store_owner_mismatch")
        self._require_scope(
            job_id=handoff.job_id,
            run_id=handoff.run_id,
            tenant_id=handoff.tenant_id,
            cell_id=handoff.cell_id,
            verified_nl_job_scope=verified_nl_job_scope,
        )
        current_handoff = self.resolve_handoff(
            handoff=handoff,
            problem=previous_problem,
            verified_nl_job_scope=verified_nl_job_scope,
            context_owner=context_owner,
            repo_root=repo_root,
            child_selection=child_selection,
        )
        profile = current_handoff.profile
        if profile.profile_selection_kind == "problem":
            if child_selection is not None:
                raise CycleSubstrateContextOwnerError(
                    "generic_cycle_simulation_parent_handoff_has_child_selection"
                )
            profile_selection_ref = cycle_job_profile_selection_ref(problem)
            if profile_selection_ref != profile.profile_selection_ref:
                raise CycleSubstrateContextOwnerError(
                    "generic_cycle_simulation_profile_problem_mismatch"
                )
            offer = self.admit_context(
                generic_simulation_profile_id=profile.profile_id,
                problem=problem,
                job_id=current_handoff.job_id,
                run_id=current_handoff.run_id,
                tenant_id=current_handoff.tenant_id,
                cell_id=current_handoff.cell_id,
                verified_nl_job_scope=verified_nl_job_scope,
            )
            rebound_child_selection = None
        else:
            rebound_child_selection = self._rebind_child_selection_for_problem(
                child_selection=child_selection,
                problem=problem,
                profile=profile,
            )
            offer = self.admit_child_context(
                selection=rebound_child_selection,
                job_id=current_handoff.job_id,
                run_id=current_handoff.run_id,
                tenant_id=current_handoff.tenant_id,
                cell_id=current_handoff.cell_id,
                verified_nl_job_scope=verified_nl_job_scope,
                context_owner=context_owner,
                repo_root=repo_root,
            )

        if source_context_job_ref is not None and cycle_context_job_ref is not None:
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_rebind_context_ref_ambiguous"
            )
        source_selection = candidate_cycle_substrate_source_profile_selection(problem)
        if source_selection is None:
            if source_context_job_ref is not None:
                raise CycleSubstrateContextOwnerError(
                    "generic_cycle_simulation_rebind_source_selection_missing"
                )
            if cycle_context_job_ref is not None:
                try:
                    resolved_context_job = context_owner.resolve_for_current_job(
                        cycle_context_job_ref,
                        problem=problem,
                        repo_root=repo_root,
                        verified_nl_job_scope=verified_nl_job_scope,
                    )
                except (OSError, RuntimeError, TypeError, ValueError) as exc:
                    raise CycleSubstrateContextOwnerError(
                        "generic_cycle_simulation_rebind_context_not_current",
                        str(getattr(exc, "code", None) or exc),
                    ) from exc
                resolved_context = getattr(resolved_context_job, "context", None)
                if (
                    type(resolved_context) is not CycleSubstrateContext
                    or resolved_context.source_profile is not None
                    or resolved_context.design_problem_ref != cycle_job_design_problem_ref(problem)
                    or not self.context_matches_profile(resolved_context, offer.profile, problem)
                ):
                    raise CycleSubstrateContextOwnerError(
                        "generic_cycle_simulation_rebind_context_profile_join_mismatch"
                    )
                offer = offer.model_copy(update={"context": resolved_context})
        else:
            if source_context_job_ref is None or cycle_context_job_ref is not None:
                raise CycleSubstrateContextOwnerError(
                    "generic_cycle_simulation_rebind_source_context_missing"
                )
            try:
                resolved_source_job = context_owner.resolve_for_current_job(
                    source_context_job_ref,
                    problem=problem,
                    repo_root=repo_root,
                    verified_nl_job_scope=verified_nl_job_scope,
                )
            except (OSError, RuntimeError, TypeError, ValueError) as exc:
                raise CycleSubstrateContextOwnerError(
                    "generic_cycle_simulation_rebind_source_context_not_current",
                    str(getattr(exc, "code", None) or exc),
                ) from exc
            source_context = getattr(resolved_source_job, "context", None)
            if (
                type(source_context) is not CycleSubstrateContext
                or source_context.source_profile is None
                or source_context.design_problem_ref != cycle_job_design_problem_ref(problem)
                or not self.context_matches_profile(source_context, offer.profile, problem)
            ):
                raise CycleSubstrateContextOwnerError(
                    "generic_cycle_simulation_rebind_source_profile_join_mismatch"
                )
            offer = offer.model_copy(update={"context": source_context})

        rebound = self.persist_handoff(
            offer=offer,
            problem=problem,
            job_id=current_handoff.job_id,
            run_id=current_handoff.run_id,
            tenant_id=current_handoff.tenant_id,
            cell_id=current_handoff.cell_id,
            verified_nl_job_scope=verified_nl_job_scope,
            context_owner=context_owner,
            repo_root=repo_root,
        )
        resolved = self.resolve_handoff(
            handoff=rebound,
            problem=problem,
            verified_nl_job_scope=verified_nl_job_scope,
            context_owner=context_owner,
            repo_root=repo_root,
            child_selection=rebound_child_selection,
        )
        return resolved, rebound_child_selection

    @staticmethod
    def context_matches_profile(
        context: CycleSubstrateContext,
        profile: GenericCycleSimulationProfileV1,
        problem: DesignProblem,
    ) -> bool:
        """Join immutable profile inputs to one exact current V5 owner context.

        The profile artifact retains its own complete, immutable context and N5
        request. V5 independently binds the per-cycle problem and current source
        rows, so its source-specific input hash is not compared to the reusable
        profile's input hash. Shared WMR, registry, selected entries, L6, and any
        profile-declared candidate/transport evidence must still agree.
        """
        if (
            type(context) is not CycleSubstrateContext
            or type(profile) is not GenericCycleSimulationProfileV1
            or type(problem) is not DesignProblem
        ):
            return False
        try:
            expected = GenericCycleSimulationAdmissionOwner.context_for_profile(profile, problem)
            views = world_model_artifact_views(context.world_model_record)
        except (AttributeError, CycleSubstrateContextOwnerError, TypeError, ValueError):
            return False
        if (
            views.substrate_registry_ref is None
            or artifact_ref_identity_key(views.substrate_registry_ref)
            != artifact_ref_identity_key(profile.substrate_registry_ref)
            or not _profile_world_views_match(profile, context.world_model_record)
        ):
            return False
        if context.source_profile is None:
            return context == expected
        source = context.source_profile
        inputs = profile.context_inputs
        profile_candidate_levers_match = (
            not inputs.candidate_levers or context.candidate_levers == inputs.candidate_levers
        )
        return (
            context.schema_version == "policyos.runtime.cycle_substrate_context.v2"
            and context.design_problem_ref == expected.design_problem_ref
            and context.domain == expected.domain
            and context.substrate_registry == expected.substrate_registry
            and context.substrate_registry_content_hash == expected.substrate_registry_content_hash
            and context.selected_registry_entry_hashes == expected.selected_registry_entry_hashes
            and context.world_model_record == inputs.world_model_record
            and context.world_model_record_content_hash == inputs.world_model_record.content_hash
            and context.intervention_substrate == inputs.intervention_substrate
            and profile_candidate_levers_match
            and context.transport_context == inputs.transport_context
            and source.profile_status == "candidate_only"
            and source.owner_recomputation_status == "recomputed"
            and source.authority_purpose == "cycle_input_candidate_only"
            and source.source_basis_status == "not_established"
            and source.source_authenticity_status == "not_established"
            and source.source_currentness_status == "not_established"
            and source.design_problem_ref == cycle_job_design_problem_ref(problem)
            and source.selected_outcome_variable == problem.outcome_of_interest.target_variable
            and source.world_model_record_content_hash == context.world_model_record_content_hash
            and source.s0_registry_content_hash == context.substrate_registry_content_hash
            and source.selected_registry_entry_hashes == context.selected_registry_entry_hashes
        )

    def configured_profile_id_for_child_selection(
        self,
        selection: GenericCycleSimulationChildSelectionV1,
    ) -> str:
        """Select a child profile only from the family-bound typed child identity."""
        if type(selection) is not GenericCycleSimulationChildSelectionV1:
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_child_selection_untyped"
            )
        expected = generic_n4_child_profile_selection_ref(
            selection.problem,
            parent_problem_ref=selection.parent_problem_ref,
            source_result_ref=selection.source_result_ref,
            source_atom_refs=selection.source_atom_refs,
            semantic_ref=selection.semantic_ref,
        )
        if (
            selection.full_child_problem_ref != cycle_job_design_problem_ref(selection.problem)
            or selection.profile_selection_ref != expected
            or selection.parent_handoff.n4_child_profile_family_ref
            != selection.n4_child_profile_family_ref
        ):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_child_selection_not_recomputed"
            )
        profile_id = self._profile_ids_by_selection.get(
            ("n4_candidate_child", selection.profile_selection_ref)
        )
        if profile_id is None:
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_child_profile_not_configured"
            )
        return profile_id

    def admit_child_context(
        self,
        *,
        selection: GenericCycleSimulationChildSelectionV1,
        job_id: str,
        run_id: str,
        tenant_id: str,
        cell_id: str,
        verified_nl_job_scope: VerifiedNLJobScope,
        context_owner: CycleSubstrateContextArtifactOwner,
        repo_root: Path | None = None,
    ) -> GenericCycleSimulationContextOfferV1:
        """Resolve one configured profile for a fully typed N4-derived child."""
        self._require_scope(
            job_id=job_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            verified_nl_job_scope=verified_nl_job_scope,
        )
        if type(selection) is not GenericCycleSimulationChildSelectionV1:
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_child_selection_untyped"
            )
        parent_handoff = self.resolve_handoff(
            handoff=selection.parent_handoff,
            problem=selection.parent_problem,
            verified_nl_job_scope=verified_nl_job_scope,
            context_owner=context_owner,
            repo_root=repo_root,
        )
        family = self.resolve_child_profile_family(
            selection.n4_child_profile_family_ref,
            parent_handoff=parent_handoff,
            parent_problem=selection.parent_problem,
            verified_nl_job_scope=verified_nl_job_scope,
            context_owner=context_owner,
            repo_root=repo_root,
        )
        profile_id = self.configured_profile_id_for_child_selection(selection)
        profile = self._profiles[profile_id]
        if profile.profile_selection_kind != "n4_candidate_child":
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_child_profile_kind_mismatch"
            )
        if not any(
            member.profile_id == profile.profile_id
            and member.profile_selection_ref == profile.profile_selection_ref
            for member in family.children
        ):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_child_profile_outside_family"
            )
        offer = self._admit_profile(
            profile=profile,
            problem=selection.problem,
            job_id=job_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            verified_nl_job_scope=verified_nl_job_scope,
        )
        return GenericCycleSimulationContextOfferV1.model_validate(
            {
                **offer.model_dump(mode="python"),
                "n4_child_profile_family_ref": selection.n4_child_profile_family_ref,
                "parent_problem": selection.parent_problem,
                "parent_handoff": parent_handoff,
            }
        )

    def _admit_profile(
        self,
        *,
        profile: GenericCycleSimulationProfileV1,
        problem: DesignProblem,
        job_id: str,
        run_id: str,
        tenant_id: str,
        cell_id: str,
        verified_nl_job_scope: VerifiedNLJobScope,
    ) -> GenericCycleSimulationContextOfferV1:
        try:
            self._verify_json_artifact(
                profile.world_model_record_ref,
                expected_kind="runtime.quality.world_model_record",
            )
            world = load_world_model_record(self._store, profile.world_model_record_ref)
            views = world_model_artifact_views(world)
            if (
                world != profile.context_inputs.world_model_record
                or views.substrate_registry_ref is None
                or artifact_ref_identity_key(views.substrate_registry_ref)
                != artifact_ref_identity_key(profile.substrate_registry_ref)
                or not _profile_world_views_match(profile, world)
            ):
                raise ValueError("generic_cycle_simulation_source_binding_mismatch")
            self._verify_json_artifact(
                profile.substrate_registry_ref,
                expected_kind="runtime.quality.production_data_substrate_registry",
            )
            registry = load_substrate_registry(self._store, profile.substrate_registry_ref)
            if registry != profile.context_inputs.substrate_registry:
                raise ValueError("generic_cycle_simulation_registry_content_mismatch")
            if _is_generic_program_graph_n5_profile(profile.n5):
                self._read_selected_program_graph(profile.n5, world)
            else:
                for ncm_ref in _profile_ncm_plan_refs(profile):
                    self._verify_json_artifact(ncm_ref, expected_kind="ir.ncm_spec")
                    self._verify_default_ncm(ncm_ref)
        except (OSError, TypeError, ValueError) as exc:
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_source_not_established", str(exc)
            ) from exc

        context = build_cycle_substrate_context(
            design_problem_ref=cycle_job_design_problem_ref(problem),
            domain=problem.domain,
            substrate_registry=registry,
            selected_registry_entry_hashes=profile.context_inputs.selected_registry_entry_hashes,
            world_model_record=world,
            intervention_substrate=profile.context_inputs.intervention_substrate,
            candidate_levers=profile.context_inputs.candidate_levers,
            transport_context=profile.context_inputs.transport_context,
            source_pack_content_hash=profile.context_inputs.source_pack_content_hash,
            substrate_input_content_hash=profile.context_inputs.substrate_input_content_hash,
        )
        context = revalidate_cycle_substrate_context(context)
        profile_ref = self._persist_profile(
            profile=profile,
            job_id=job_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            verified_nl_job_scope=verified_nl_job_scope,
        )
        return GenericCycleSimulationContextOfferV1(
            context=context,
            profile=profile,
            profile_ref=profile_ref,
        )

    def persist_handoff(
        self,
        *,
        offer: GenericCycleSimulationContextOfferV1,
        problem: DesignProblem,
        job_id: str,
        run_id: str,
        tenant_id: str,
        cell_id: str,
        verified_nl_job_scope: VerifiedNLJobScope,
        context_owner: CycleSubstrateContextArtifactOwner,
        repo_root: Path | None = None,
    ) -> GenericCycleSimulationContextHandoffV1:
        """Persist and immediately replay the context using the current-job owner."""
        self._require_scope(
            job_id=job_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            verified_nl_job_scope=verified_nl_job_scope,
        )
        if type(context_owner) is not CycleSubstrateContextArtifactOwner:
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_context_owner_not_canonical"
            )
        if context_owner._store is not self._store:
            raise CycleSubstrateContextOwnerError("generic_cycle_simulation_store_owner_mismatch")
        self.resolve_profile(
            offer.profile_ref,
            expected_profile=offer.profile,
            job_id=job_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        if not self.context_matches_profile(offer.context, offer.profile, problem):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_context_profile_join_mismatch"
            )
        # Keep the persisted ArtifactRef; resolve_profile returns profile content.
        profile_ref = offer.profile_ref
        context_ref = context_owner.persist_for_current_job(
            offer.context,
            problem=problem,
            repo_root=repo_root,
            verified_nl_job_scope=verified_nl_job_scope,
            return_selected_profile=True,
        )
        if context_ref.manifest_profile_sha256 is None:
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_context_selected_profile_not_returned"
            )
        resolved = context_owner.resolve_for_current_job(
            context_ref,
            problem=problem,
            repo_root=repo_root,
            verified_nl_job_scope=verified_nl_job_scope,
        )
        if (
            resolved.context != offer.context
            or resolved.context.content_hash != offer.context.content_hash
            or resolved.job_id != job_id
            or resolved.run_id != run_id
            or resolved.tenant_id != tenant_id
            or resolved.cell_id != cell_id
        ):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_context_readback_mismatch"
            )
        family_ref: ArtifactRef | None = None
        if offer.parent_handoff is not None:
            parent_problem = offer.parent_problem
            if parent_problem is None:
                raise CycleSubstrateContextOwnerError(
                    "generic_cycle_simulation_child_family_parent_problem_missing"
                )
            parent = self.resolve_handoff(
                handoff=offer.parent_handoff,
                problem=parent_problem,
                verified_nl_job_scope=verified_nl_job_scope,
                context_owner=context_owner,
                repo_root=repo_root,
            )
            family_ref = offer.n4_child_profile_family_ref
            if (
                family_ref is None
                or family_ref != parent.n4_child_profile_family_ref
                or offer.parent_handoff != parent
            ):
                raise CycleSubstrateContextOwnerError(
                    "generic_cycle_simulation_child_family_parent_mismatch"
                )
            family = self.resolve_child_profile_family(
                family_ref,
                parent_handoff=parent,
                parent_problem=parent_problem,
                verified_nl_job_scope=verified_nl_job_scope,
                context_owner=context_owner,
                repo_root=repo_root,
            )
            if not any(
                member.profile_id == offer.profile.profile_id
                and member.profile_selection_ref == offer.profile.profile_selection_ref
                and member.profile_ref == offer.profile_ref
                for member in family.children
            ):
                raise CycleSubstrateContextOwnerError(
                    "generic_cycle_simulation_child_profile_outside_family"
                )
        elif (
            offer.profile.profile_selection_kind == "problem"
            and not _is_generic_program_graph_n5_profile(offer.profile.n5)
        ):
            child_profiles = self._configured_child_profiles()
            if child_profiles:
                family_ref = self._persist_child_profile_family(
                    problem=problem,
                    parent_context=resolved.context,
                    parent_context_job_ref=context_ref,
                    parent_profile=offer.profile,
                    parent_profile_ref=profile_ref,
                    child_profiles=child_profiles,
                    job_id=job_id,
                    run_id=run_id,
                    tenant_id=tenant_id,
                    cell_id=cell_id,
                    verified_nl_job_scope=verified_nl_job_scope,
                )
        elif offer.profile.profile_selection_kind == "n4_candidate_child":
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_child_parent_binding_missing"
            )
        return GenericCycleSimulationContextHandoffV1(
            context=resolved.context,
            context_job_ref=context_ref,
            profile=offer.profile,
            profile_ref=profile_ref,
            job_id=job_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            n4_child_profile_family_ref=family_ref,
        )

    def resolve_handoff(
        self,
        *,
        handoff: GenericCycleSimulationContextHandoffV1,
        problem: DesignProblem,
        verified_nl_job_scope: VerifiedNLJobScope,
        context_owner: CycleSubstrateContextArtifactOwner,
        repo_root: Path | None = None,
        child_selection: GenericCycleSimulationChildSelectionV1 | None = None,
    ) -> GenericCycleSimulationContextHandoffV1:
        """Reconcile persisted profile and context against the active worker lease."""
        if type(handoff) is not GenericCycleSimulationContextHandoffV1:
            raise CycleSubstrateContextOwnerError("generic_cycle_simulation_handoff_untyped")
        self._require_scope(
            job_id=handoff.job_id,
            run_id=handoff.run_id,
            tenant_id=handoff.tenant_id,
            cell_id=handoff.cell_id,
            verified_nl_job_scope=verified_nl_job_scope,
        )
        if type(context_owner) is not CycleSubstrateContextArtifactOwner:
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_context_owner_not_canonical"
            )
        if context_owner._store is not self._store:
            raise CycleSubstrateContextOwnerError("generic_cycle_simulation_store_owner_mismatch")
        profile = self.resolve_profile(
            handoff.profile_ref,
            expected_profile=handoff.profile,
            job_id=handoff.job_id,
            run_id=handoff.run_id,
            tenant_id=handoff.tenant_id,
            cell_id=handoff.cell_id,
        )
        resolved = context_owner.resolve_for_current_job(
            handoff.context_job_ref,
            problem=problem,
            repo_root=repo_root,
            verified_nl_job_scope=verified_nl_job_scope,
        )
        if profile.profile_selection_kind == "problem":
            if child_selection is not None:
                raise CycleSubstrateContextOwnerError(
                    "generic_cycle_simulation_parent_handoff_has_child_selection"
                )
            selection_ref = cycle_job_profile_selection_ref(problem)
        else:
            if type(child_selection) is not GenericCycleSimulationChildSelectionV1:
                raise CycleSubstrateContextOwnerError(
                    "generic_cycle_simulation_child_handoff_selection_missing"
                )
            if (
                child_selection.problem != problem
                or child_selection.n4_child_profile_family_ref
                != handoff.n4_child_profile_family_ref
                or child_selection.parent_handoff.n4_child_profile_family_ref
                != handoff.n4_child_profile_family_ref
            ):
                raise CycleSubstrateContextOwnerError(
                    "generic_cycle_simulation_child_handoff_selection_mismatch"
                )
            parent_handoff = self.resolve_handoff(
                handoff=child_selection.parent_handoff,
                problem=child_selection.parent_problem,
                verified_nl_job_scope=verified_nl_job_scope,
                context_owner=context_owner,
                repo_root=repo_root,
            )
            family = self.resolve_child_profile_family(
                child_selection.n4_child_profile_family_ref,
                parent_handoff=parent_handoff,
                parent_problem=child_selection.parent_problem,
                verified_nl_job_scope=verified_nl_job_scope,
                context_owner=context_owner,
                repo_root=repo_root,
            )
            if not any(
                member.profile_id == profile.profile_id
                and member.profile_ref == handoff.profile_ref
                and member.profile_selection_ref == profile.profile_selection_ref
                for member in family.children
            ):
                raise CycleSubstrateContextOwnerError(
                    "generic_cycle_simulation_child_handoff_outside_family"
                )
            if (
                self.configured_profile_id_for_child_selection(child_selection)
                != profile.profile_id
            ):
                raise CycleSubstrateContextOwnerError(
                    "generic_cycle_simulation_child_handoff_profile_mismatch"
                )
            selection_ref = child_selection.profile_selection_ref
        if (
            resolved.context != handoff.context
            or resolved.context.content_hash != handoff.context.content_hash
            or (resolved.job_id, resolved.run_id, resolved.tenant_id, resolved.cell_id)
            != (handoff.job_id, handoff.run_id, handoff.tenant_id, handoff.cell_id)
            or profile.profile_selection_ref != selection_ref
            or not self.context_matches_profile(resolved.context, profile, problem)
        ):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_handoff_binding_mismatch"
            )
        return GenericCycleSimulationContextHandoffV1.model_validate(
            {
                **handoff.model_dump(mode="python"),
                "profile": profile,
                "context": resolved.context,
            }
        )

    def profile_selection_ref_for_handoff(
        self,
        *,
        handoff: GenericCycleSimulationContextHandoffV1 | GenericCycleNativeWorldContextHandoffV1,
        problem: DesignProblem,
        child_selection: GenericCycleSimulationChildSelectionV1 | None,
    ) -> str:
        """Return the current problem key from its exact typed context owner."""
        if type(handoff) is GenericCycleNativeWorldContextHandoffV1:
            if child_selection is not None:
                raise CycleSubstrateContextOwnerError(
                    "generic_native_world_child_profile_unsupported"
                )
            self.resolve_native_world_handoff(handoff=handoff, problem=problem)
            return handoff.current_profile_selection_ref
        if (
            type(handoff) is not GenericCycleSimulationContextHandoffV1
            or type(problem) is not DesignProblem
        ):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_selection_inputs_untyped"
            )
        if handoff.profile.profile_selection_kind == "problem":
            if child_selection is not None:
                raise CycleSubstrateContextOwnerError(
                    "generic_cycle_simulation_parent_handoff_has_child_selection"
                )
            return cycle_job_profile_selection_ref(problem)
        if type(child_selection) is not GenericCycleSimulationChildSelectionV1:
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_child_handoff_selection_missing"
            )
        if (
            child_selection.problem != problem
            or child_selection.n4_child_profile_family_ref != handoff.n4_child_profile_family_ref
            or self.configured_profile_id_for_child_selection(child_selection)
            != handoff.profile.profile_id
            or child_selection.profile_selection_ref != handoff.profile.profile_selection_ref
        ):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_child_handoff_selection_mismatch"
            )
        return child_selection.profile_selection_ref

    @staticmethod
    def context_for_profile(
        profile: GenericCycleSimulationProfileV1,
        problem: DesignProblem,
    ) -> CycleSubstrateContext:
        """Recompute a context from the persisted profile's typed source inputs."""
        if (
            type(profile) is not GenericCycleSimulationProfileV1
            or type(problem) is not DesignProblem
        ):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_context_recompute_inputs_untyped"
            )
        inputs = profile.context_inputs
        context = build_cycle_substrate_context(
            design_problem_ref=cycle_job_design_problem_ref(problem),
            domain=problem.domain,
            substrate_registry=inputs.substrate_registry,
            selected_registry_entry_hashes=inputs.selected_registry_entry_hashes,
            world_model_record=inputs.world_model_record,
            intervention_substrate=inputs.intervention_substrate,
            candidate_levers=inputs.candidate_levers,
            transport_context=inputs.transport_context,
            source_pack_content_hash=inputs.source_pack_content_hash,
            substrate_input_content_hash=inputs.substrate_input_content_hash,
        )
        return revalidate_cycle_substrate_context(context)

    def resolve_profile(
        self,
        ref: ArtifactRef,
        *,
        expected_profile: GenericCycleSimulationProfileV1,
        job_id: str,
        run_id: str,
        tenant_id: str,
        cell_id: str,
    ) -> GenericCycleSimulationProfileV1:
        """Resolve the exact persisted server profile and its whole manifest scope."""
        from polisyos.core.artifacts import load_core_json_artifact

        configured = self._profiles.get(expected_profile.profile_id)
        if configured != expected_profile:
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_profile_not_currently_configured"
            )
        self._verify_json_artifact(ref, expected_kind=_PROFILE_KIND)
        manifest = self._store.get_manifest(ref)
        expected_options = self._profile_write_options(
            profile=configured,
            job_id=job_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        if not self._manifest_matches_profile(manifest, ref, expected_options):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_profile_manifest_binding_mismatch"
            )
        profile = GenericCycleSimulationProfileV1.model_validate(
            load_core_json_artifact(self._store, ref)
        )
        if profile != configured:
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_profile_content_binding_mismatch"
            )
        return profile

    def resolve_profile_historical(
        self,
        ref: ArtifactRef,
        *,
        expected_profile: GenericCycleSimulationProfileV1,
        job_id: str,
        run_id: str,
        tenant_id: str,
        cell_id: str,
    ) -> GenericCycleSimulationProfileV1:
        """Verify a historical configured profile without claiming it is current."""
        from polisyos.core.artifacts import load_core_json_artifact

        if type(expected_profile) is not GenericCycleSimulationProfileV1:
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_historical_profile_untyped"
            )
        self._verify_json_artifact(ref, expected_kind=_PROFILE_KIND)
        manifest = self._store.get_manifest(ref)
        expected_options = self._profile_write_options(
            profile=expected_profile,
            job_id=job_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        if not self._manifest_matches_profile(manifest, ref, expected_options):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_historical_profile_manifest_mismatch"
            )
        profile = GenericCycleSimulationProfileV1.model_validate(
            load_core_json_artifact(self._store, ref)
        )
        if profile != expected_profile:
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_historical_profile_content_mismatch"
            )
        return profile

    def resolve_selected_program_graph_linkage(
        self,
        *,
        handoff: GenericCycleSimulationContextHandoffV1,
        problem: DesignProblem,
        verified_nl_job_scope: VerifiedNLJobScope,
        context_owner: CycleSubstrateContextArtifactOwner,
        repo_root: Path | None = None,
        child_selection: GenericCycleSimulationChildSelectionV1 | None = None,
    ) -> SelectedProgramGraphLinkage:
        """Reopen V4 linkage under the active job scope and selected context."""
        resolved = self.resolve_handoff(
            handoff=handoff,
            problem=problem,
            verified_nl_job_scope=verified_nl_job_scope,
            context_owner=context_owner,
            repo_root=repo_root,
            child_selection=child_selection,
        )
        return self._load_selected_program_graph_linkage(
            profile_ref=resolved.profile_ref,
            profile=resolved.profile,
            context=resolved.context,
            problem=problem,
        )

    def resolve_selected_program_graph_linkage_historical(
        self,
        *,
        profile_ref: ArtifactRef,
        expected_profile_content_hash: str,
        expected_profile_selection_ref: str,
        expected_compile_report_ref: ArtifactRef,
        expected_registry_bundle_ref: ArtifactRef,
        context_job_ref: ArtifactRef,
        expected_context: CycleSubstrateContext,
        problem: DesignProblem,
        job_id: str,
        run_id: str,
        tenant_id: str,
        cell_id: str,
    ) -> SelectedProgramGraphLinkage:
        """Reopen saved V4 linkage without treating its old job lease as current."""
        from polisyos.core.artifacts import artifact_ref_identity_key, load_core_json_artifact
        from polisyos.runtime.quality.cycle_substrate import (
            CycleSubstrateContextArtifactOwner,
        )

        if (
            type(profile_ref) is not ArtifactRef
            or type(expected_compile_report_ref) is not ArtifactRef
            or type(expected_registry_bundle_ref) is not ArtifactRef
            or type(context_job_ref) is not ArtifactRef
            or type(expected_context) is not CycleSubstrateContext
            or type(problem) is not DesignProblem
            or not isinstance(expected_profile_content_hash, str)
            or not isinstance(expected_profile_selection_ref, str)
            or not all(
                isinstance(value, str) and value.strip()
                for value in (job_id, run_id, tenant_id, cell_id)
            )
            or not re.fullmatch(_HASH_PATTERN, expected_profile_content_hash)
            or not re.fullmatch(_HASH_PATTERN, expected_profile_selection_ref)
        ):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_program_graph_historical_selection_untyped"
            )
        self._verify_json_artifact(profile_ref, expected_kind=_PROFILE_KIND)
        profile = GenericCycleSimulationProfileV1.model_validate(
            load_core_json_artifact(self._store, profile_ref)
        )
        if (
            profile.content_hash != expected_profile_content_hash
            or profile.profile_selection_ref != expected_profile_selection_ref
            or not _is_generic_program_graph_n5_profile(profile.n5)
            or artifact_ref_identity_key(profile.n5.compile_report_ref)
            != artifact_ref_identity_key(expected_compile_report_ref)
        ):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_program_graph_historical_profile_binding_mismatch"
            )
        profile = self.resolve_profile_historical(
            profile_ref,
            expected_profile=profile,
            job_id=job_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        context_record = CycleSubstrateContextArtifactOwner(
            store=self._store
        ).resolve_historical_job_artifact(
            context_job_ref,
            problem=problem,
            expected_job_id=job_id,
            expected_run_id=run_id,
            expected_tenant_id=tenant_id,
            expected_cell_id=cell_id,
        )
        context = context_record.context
        if context != expected_context or context.content_hash != expected_context.content_hash:
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_program_graph_historical_context_mismatch"
            )
        linkage = self._load_selected_program_graph_linkage(
            profile_ref=profile_ref,
            profile=profile,
            context=context,
            problem=problem,
        )
        if artifact_ref_identity_key(linkage.registry_bundle_ref) != artifact_ref_identity_key(
            expected_registry_bundle_ref
        ):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_program_graph_historical_registry_binding_mismatch"
            )
        return linkage

    def _load_selected_program_graph_linkage(
        self,
        *,
        profile_ref: ArtifactRef,
        profile: GenericCycleSimulationProfileV1,
        context: CycleSubstrateContext,
        problem: DesignProblem,
    ) -> SelectedProgramGraphLinkage:
        from polisyos.core.artifacts import artifact_ref_identity_key
        from polisyos.core.registry import load_registry_bundle_content
        from polisyos.ir import RegistryBundle

        if not _is_generic_program_graph_n5_profile(profile.n5):
            raise CycleSubstrateContextOwnerError("generic_cycle_program_graph_profile_required")
        if not self.context_matches_profile(context, profile, problem):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_program_graph_context_profile_mismatch"
            )
        self._verify_json_artifact(
            profile.world_model_record_ref,
            expected_kind="runtime.quality.world_model_record",
        )
        world = load_world_model_record(self._store, profile.world_model_record_ref)
        if (
            world != profile.context_inputs.world_model_record
            or context.world_model_record != world
        ):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_program_graph_world_model_reopen_mismatch"
            )
        selection = self._read_selected_program_graph(profile.n5, world)
        registry_content = load_registry_bundle_content(self._store, selection.registry_bundle_ref)
        if artifact_ref_identity_key(registry_content.bundle_ref) != artifact_ref_identity_key(
            selection.registry_bundle_ref
        ):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_program_graph_registry_reopen_mismatch"
            )
        linker_registry = RegistryBundle(
            mechanisms=registry_content.mechanism_registry,
            slots=registry_content.slot_registry,
            merge_rules=registry_content.merge_registry,
            constraints=registry_content.constraint_registry,
            selector_fields=registry_content.selector_field_registry,
            metrics=registry_content.metric_registry,
            units=registry_content.units_registry,
            trust=registry_content.trust_registry,
        )
        enabled_intervention_ids = tuple(
            intervention.intervention_id
            for intervention in selection.trinity.policy_spec.interventions
            if intervention.enabled
        )
        compiled_singleton = (
            len(enabled_intervention_ids) == 1
            and tuple(tuple(item.intervention_ids) for item in selection.lowered_ir.mechanisms)
            == (enabled_intervention_ids,)
            and sum(
                node.op is not None and node.op.op_kind == "apply_mechanism"
                for node in selection.graph.nodes
            )
            == 1
        )
        return SelectedProgramGraphLinkage(
            profile_ref=profile_ref,
            profile=profile,
            context=context,
            compile_report_ref=selection.compile_report_ref,
            registry_bundle_ref=selection.registry_bundle_ref,
            program_graph_ref=selection.graph_ref,
            exec_plan_ref=selection.exec_plan_ref,
            trinity_ref=selection.trinity_ref,
            lowered_ir_ref=selection.lowered_ir_ref,
            registry_bundle_content=registry_content,
            intervention_registry=linker_registry,
            compiled_singleton=compiled_singleton,
        )

    def resolve_child_profile_family(
        self,
        ref: ArtifactRef,
        *,
        parent_handoff: GenericCycleSimulationContextHandoffV1,
        parent_problem: DesignProblem,
        verified_nl_job_scope: VerifiedNLJobScope,
        context_owner: CycleSubstrateContextArtifactOwner,
        repo_root: Path | None = None,
    ) -> GenericCycleSimulationChildProfileFamilyV1:
        """Resolve the whole current child-profile tuple against its parent lease."""
        from polisyos.core.artifacts import load_core_json_artifact

        if type(parent_handoff) is not GenericCycleSimulationContextHandoffV1:
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_child_family_parent_untyped"
            )
        if type(parent_problem) is not DesignProblem:
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_child_family_parent_problem_untyped"
            )
        self._require_scope(
            job_id=parent_handoff.job_id,
            run_id=parent_handoff.run_id,
            tenant_id=parent_handoff.tenant_id,
            cell_id=parent_handoff.cell_id,
            verified_nl_job_scope=verified_nl_job_scope,
        )
        if type(context_owner) is not CycleSubstrateContextArtifactOwner:
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_context_owner_not_canonical"
            )
        if context_owner._store is not self._store:
            raise CycleSubstrateContextOwnerError("generic_cycle_simulation_store_owner_mismatch")
        resolved_parent = self.resolve_handoff(
            handoff=parent_handoff,
            problem=parent_problem,
            verified_nl_job_scope=verified_nl_job_scope,
            context_owner=context_owner,
            repo_root=repo_root,
        )
        if (
            type(ref) is not ArtifactRef
            or ref.kind != _CHILD_PROFILE_FAMILY_KIND
            or ref.media_type != "application/json"
            or resolved_parent.n4_child_profile_family_ref != ref
        ):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_child_family_parent_ref_mismatch"
            )
        self._verify_json_artifact(ref, expected_kind=_CHILD_PROFILE_FAMILY_KIND)
        try:
            family = GenericCycleSimulationChildProfileFamilyV1.model_validate(
                load_core_json_artifact(self._store, ref)
            )
        except (TypeError, ValueError) as exc:
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_child_family_invalid", str(exc)
            ) from exc
        configured_children = self._configured_child_profiles()
        if tuple(member.profile_id for member in family.children) != tuple(
            profile.profile_id for profile in configured_children
        ):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_child_family_tuple_not_current"
            )
        for member, profile in zip(family.children, configured_children, strict=True):
            if (
                member.profile_selection_ref != profile.profile_selection_ref
                or member.profile_content_hash != profile.content_hash
            ):
                raise CycleSubstrateContextOwnerError(
                    "generic_cycle_simulation_child_family_member_mismatch"
                )
            self.resolve_profile(
                member.profile_ref,
                expected_profile=profile,
                job_id=family.job_id,
                run_id=family.run_id,
                tenant_id=family.tenant_id,
                cell_id=family.cell_id,
            )
        expected_parent = resolved_parent
        if (
            family.job_id != expected_parent.job_id
            or family.run_id != expected_parent.run_id
            or family.tenant_id != expected_parent.tenant_id
            or family.cell_id != expected_parent.cell_id
            or family.parent_problem_ref != cycle_job_design_problem_ref(parent_problem)
            or family.parent_context_hash != expected_parent.context.content_hash
            or family.parent_profile_id != expected_parent.profile.profile_id
            or family.parent_profile_selection_ref != expected_parent.profile.profile_selection_ref
            or family.parent_context_job_ref != expected_parent.context_job_ref
            or family.parent_profile_ref != expected_parent.profile_ref
            or family.parent_profile_content_hash != expected_parent.profile.content_hash
        ):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_child_family_parent_binding_mismatch"
            )
        manifest = self._store.get_manifest(ref)
        if not self._manifest_matches_child_profile_family(manifest, ref, family):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_child_family_manifest_mismatch"
            )
        return family

    def resolve_child_profile_family_historical(
        self,
        ref: ArtifactRef,
        *,
        expected_parent_handoff: GenericCycleSimulationContextHandoffV1,
        expected_parent_problem: DesignProblem,
    ) -> GenericCycleSimulationChildProfileFamilyV1:
        """Read a past family without treating its configured tuple as current."""
        from polisyos.core.artifacts import load_core_json_artifact
        from polisyos.runtime.quality.cycle_substrate import (
            CycleSubstrateContextArtifactOwner,
        )

        if (
            type(expected_parent_handoff) is not GenericCycleSimulationContextHandoffV1
            or type(expected_parent_problem) is not DesignProblem
            or type(ref) is not ArtifactRef
            or ref.kind != _CHILD_PROFILE_FAMILY_KIND
            or ref.media_type != "application/json"
            or expected_parent_handoff.n4_child_profile_family_ref != ref
            or expected_parent_handoff.profile.profile_selection_kind != "problem"
            or expected_parent_handoff.profile.profile_selection_ref
            != cycle_job_profile_selection_ref(expected_parent_problem)
        ):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_historical_child_family_parent_invalid"
            )
        self._verify_json_artifact(ref, expected_kind=_CHILD_PROFILE_FAMILY_KIND)
        try:
            family = GenericCycleSimulationChildProfileFamilyV1.model_validate(
                load_core_json_artifact(self._store, ref)
            )
        except (TypeError, ValueError) as exc:
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_historical_child_family_invalid", str(exc)
            ) from exc
        parent = expected_parent_handoff
        if (
            family.job_id != parent.job_id
            or family.run_id != parent.run_id
            or family.tenant_id != parent.tenant_id
            or family.cell_id != parent.cell_id
            or family.parent_problem_ref != cycle_job_design_problem_ref(expected_parent_problem)
            or family.parent_context_hash != parent.context.content_hash
            or family.parent_profile_id != parent.profile.profile_id
            or family.parent_profile_selection_ref != parent.profile.profile_selection_ref
            or family.parent_context_job_ref != parent.context_job_ref
            or family.parent_profile_ref != parent.profile_ref
            or family.parent_profile_content_hash != parent.profile.content_hash
        ):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_historical_child_family_parent_mismatch"
            )
        context_record = CycleSubstrateContextArtifactOwner(
            store=self._store
        ).resolve_historical_job_artifact(
            parent.context_job_ref,
            problem=expected_parent_problem,
            expected_job_id=parent.job_id,
            expected_run_id=parent.run_id,
            expected_tenant_id=parent.tenant_id,
            expected_cell_id=parent.cell_id,
        )
        if getattr(context_record, "context", None) != parent.context:
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_historical_parent_context_mismatch"
            )
        parent_profile = self.resolve_profile_historical(
            parent.profile_ref,
            expected_profile=parent.profile,
            job_id=parent.job_id,
            run_id=parent.run_id,
            tenant_id=parent.tenant_id,
            cell_id=parent.cell_id,
        )
        if parent_profile.content_hash != family.parent_profile_content_hash:
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_historical_parent_profile_mismatch"
            )
        for member in family.children:
            self._verify_json_artifact(member.profile_ref, expected_kind=_PROFILE_KIND)
            try:
                child_profile = GenericCycleSimulationProfileV1.model_validate(
                    load_core_json_artifact(self._store, member.profile_ref)
                )
            except (TypeError, ValueError) as exc:
                raise CycleSubstrateContextOwnerError(
                    "generic_cycle_simulation_historical_child_profile_invalid",
                    str(exc),
                ) from exc
            child_profile = self.resolve_profile_historical(
                member.profile_ref,
                expected_profile=child_profile,
                job_id=family.job_id,
                run_id=family.run_id,
                tenant_id=family.tenant_id,
                cell_id=family.cell_id,
            )
            if (
                child_profile.profile_selection_kind != "n4_candidate_child"
                or child_profile.profile_id != member.profile_id
                or child_profile.profile_selection_ref != member.profile_selection_ref
                or child_profile.content_hash != member.profile_content_hash
            ):
                raise CycleSubstrateContextOwnerError(
                    "generic_cycle_simulation_historical_child_profile_binding_mismatch"
                )
        if not self._manifest_matches_child_profile_family(
            self._store.get_manifest(ref), ref, family
        ):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_historical_child_family_manifest_mismatch"
            )
        return family

    def _configured_child_profiles(
        self,
    ) -> tuple[GenericCycleSimulationProfileV1, ...]:
        return tuple(
            sorted(
                (
                    profile
                    for profile in self._profiles.values()
                    if profile.profile_selection_kind == "n4_candidate_child"
                ),
                key=lambda profile: profile.profile_id,
            )
        )

    def _persist_child_profile_family(
        self,
        *,
        problem: DesignProblem,
        parent_context: CycleSubstrateContext,
        parent_context_job_ref: ArtifactRef,
        parent_profile: GenericCycleSimulationProfileV1,
        parent_profile_ref: ArtifactRef,
        child_profiles: tuple[GenericCycleSimulationProfileV1, ...],
        job_id: str,
        run_id: str,
        tenant_id: str,
        cell_id: str,
        verified_nl_job_scope: VerifiedNLJobScope,
    ) -> ArtifactRef:
        from polisyos.core.artifacts import load_core_json_artifact

        self._require_scope(
            job_id=job_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            verified_nl_job_scope=verified_nl_job_scope,
        )
        members: list[GenericCycleSimulationChildProfileMemberV1] = []
        for profile in child_profiles:
            profile_ref = self._persist_profile(
                profile=profile,
                job_id=job_id,
                run_id=run_id,
                tenant_id=tenant_id,
                cell_id=cell_id,
                verified_nl_job_scope=verified_nl_job_scope,
            )
            members.append(
                GenericCycleSimulationChildProfileMemberV1(
                    profile_id=profile.profile_id,
                    profile_selection_ref=profile.profile_selection_ref,
                    profile_content_hash=profile.content_hash,
                    profile_ref=profile_ref,
                )
            )
        draft = {
            "schema_version": _CHILD_PROFILE_FAMILY_SCHEMA,
            "authority_purpose": "cycle_input_candidate_only",
            "job_id": job_id,
            "run_id": run_id,
            "tenant_id": tenant_id,
            "cell_id": cell_id,
            "parent_problem_ref": cycle_job_design_problem_ref(problem),
            "parent_context_hash": parent_context.content_hash,
            "parent_profile_id": parent_profile.profile_id,
            "parent_profile_selection_ref": parent_profile.profile_selection_ref,
            "parent_context_job_ref": parent_context_job_ref,
            "parent_profile_ref": parent_profile_ref,
            "parent_profile_content_hash": parent_profile.content_hash,
            "children": tuple(members),
        }
        family_body = {
            **draft,
            "content_hash": gy_content_hash(
                GenericCycleSimulationChildProfileFamilyV1.model_construct(
                    **draft, content_hash="sha256:" + "0" * 64
                ).model_dump(mode="json", exclude={"content_hash"})
            ),
        }
        family = GenericCycleSimulationChildProfileFamilyV1.model_validate(family_body)
        options = self._child_profile_family_write_options(family)
        ref = self._store.put_json(
            family.model_dump(mode="json"),
            options,
            canon_spec=_PROFILE_CANON,
            return_selected_profile=True,
        )
        if ref.manifest_profile_sha256 is None:
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_child_family_selected_profile_not_returned"
            )
        self._verify_json_artifact(ref, expected_kind=_CHILD_PROFILE_FAMILY_KIND)
        persisted = GenericCycleSimulationChildProfileFamilyV1.model_validate(
            load_core_json_artifact(self._store, ref)
        )
        manifest = self._store.get_manifest(ref)
        if persisted != family or not self._manifest_matches_child_profile_family(
            manifest, ref, family
        ):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_child_family_readback_mismatch"
            )
        return ref

    def persist_n5_input(
        self,
        *,
        handoff: GenericCycleSimulationContextHandoffV1 | GenericCycleNativeWorldContextHandoffV1,
        source_ref: ArtifactRef,
        source_run_id: str,
        child_profile_family_ref: ArtifactRef | None,
        child_profile_set_ref: ArtifactRef | None,
        problem: DesignProblem,
        cycle_index: int,
        candidate_id: str,
        candidate_atom_hash: str,
        outcome_variable: str,
        child_selection: GenericCycleSimulationChildSelectionV1 | None = None,
    ) -> ArtifactRef:
        """Persist one N4-derived input and immediately resolve its exact view."""
        if type(handoff) is GenericCycleNativeWorldContextHandoffV1:
            from polisyos.runtime.quality.native_generic_context import persist_native_n5_input

            if any(
                value is not None
                for value in (child_profile_family_ref, child_profile_set_ref, child_selection)
            ):
                raise CycleSubstrateContextOwnerError(
                    "generic_native_world_child_profile_unsupported"
                )
            return persist_native_n5_input(
                self,
                handoff=handoff,
                source_ref=source_ref,
                source_run_id=source_run_id,
                problem=problem,
                cycle_index=cycle_index,
                candidate_id=candidate_id,
                candidate_atom_hash=candidate_atom_hash,
                outcome_variable=outcome_variable,
            )
        if type(handoff) is not GenericCycleSimulationContextHandoffV1:
            raise CycleSubstrateContextOwnerError("generic_cycle_simulation_handoff_untyped")
        if type(problem) is not DesignProblem:
            raise CycleSubstrateContextOwnerError("generic_cycle_simulation_problem_untyped")
        if handoff.profile.profile_selection_kind == "problem":
            selected_ref = cycle_job_profile_selection_ref(problem)
            if child_selection is not None:
                raise CycleSubstrateContextOwnerError(
                    "generic_cycle_simulation_parent_input_has_child_selection"
                )
        else:
            if type(child_selection) is not GenericCycleSimulationChildSelectionV1:
                raise CycleSubstrateContextOwnerError(
                    "generic_cycle_simulation_child_input_selection_missing"
                )
            if child_selection.problem != problem:
                raise CycleSubstrateContextOwnerError(
                    "generic_cycle_simulation_child_input_problem_mismatch"
                )
            self.configured_profile_id_for_child_selection(child_selection)
            selected_ref = child_selection.profile_selection_ref
        if selected_ref != handoff.profile.profile_selection_ref:
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_n5_problem_profile_mismatch"
            )
        if child_profile_family_ref != handoff.n4_child_profile_family_ref:
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_n5_child_family_handoff_mismatch"
            )
        if handoff.profile.profile_selection_kind == "n4_candidate_child" and (
            child_profile_family_ref is None or child_profile_set_ref is None
        ):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_n5_child_family_or_set_missing"
            )
        if (
            handoff.profile.profile_selection_kind == "problem"
            and child_profile_set_ref is not None
        ):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_parent_input_has_child_set"
            )
        component_materializations = (
            self.materialize_source_atoms(
                handoff=handoff,
                source_ref=source_ref,
                source_run_id=source_run_id,
                candidate_ids=(candidate_id,),
            )
            if isinstance(handoff.profile.n5, GenericCycleN5RequestProfileV3)
            else ()
        )
        payload = {
            "schema_version": _N5_INPUT_SCHEMA,
            "authority_purpose": "cycle_input_candidate_only",
            "job_id": handoff.job_id,
            "run_id": handoff.run_id,
            "source_run_id": source_run_id,
            "tenant_id": handoff.tenant_id,
            "cell_id": handoff.cell_id,
            "design_problem_ref": cycle_job_design_problem_ref(problem),
            "cycle_index": cycle_index,
            "n4_source_ref": source_ref,
            "n4_child_profile_family_ref": child_profile_family_ref,
            "n4_child_profile_set_ref": child_profile_set_ref,
            "child_selection": child_selection,
            "context_job_ref": handoff.context_job_ref,
            "profile_ref": handoff.profile_ref,
            "profile": handoff.profile,
            "candidate_id": candidate_id,
            "candidate_atom_hash": candidate_atom_hash,
            "outcome_variable": outcome_variable,
            "n5": handoff.profile.n5,
            "component_materializations": component_materializations,
        }
        normalized = GenericCycleSimulationN5InputV1.model_construct(
            **payload,
            content_hash="sha256:" + "0" * 64,
        ).model_dump(mode="json", exclude={"content_hash"})
        record = GenericCycleSimulationN5InputV1.model_validate(
            {**normalized, "content_hash": gy_content_hash(normalized)}
        )
        ref = self._store.put_json(
            record.model_dump(mode="json"),
            self._n5_input_write_options(record),
            canon_spec=_PROFILE_CANON,
            return_selected_profile=True,
        )
        self.resolve_n5_input(ref, expected=record)
        return ref

    def resolve_n5_input(
        self,
        ref: ArtifactRef,
        *,
        expected: GenericCycleSimulationN5InputV1,
    ) -> GenericCycleSimulationN5InputV1:
        """Resolve exact selected N5 bytes and the complete owner manifest."""
        from polisyos.core.artifacts import load_core_json_artifact

        if type(expected) is not GenericCycleSimulationN5InputV1:
            raise CycleSubstrateContextOwnerError("generic_cycle_simulation_n5_input_untyped")
        self._verify_json_artifact(ref, expected_kind=_N5_INPUT_KIND)
        manifest = self._store.get_manifest(ref)
        if not self._manifest_matches_record(manifest, ref, self._n5_input_write_options(expected)):
            raise _GenericN5VerifiedMismatchError(
                "generic_cycle_simulation_n5_input_manifest_mismatch"
            )
        record = GenericCycleSimulationN5InputV1.model_validate(
            load_core_json_artifact(self._store, ref)
        )
        if record != expected:
            raise _GenericN5VerifiedMismatchError(
                "generic_cycle_simulation_n5_input_content_mismatch"
            )
        return record

    def prepare_initial_method_input_request(
        self,
        *,
        input_ref: ArtifactRef,
        input_record: GenericCycleSimulationN5InputV1,
        request: JointSimulationRequest,
    ) -> GenericN5InitialMethodInputRequest | None:
        """Reseal an original WMR method selection for the actual current job.

        The ordinary job builder establishes its current lease and configured
        profile before this call. This owner independently reopens the exact
        persisted input and N4 sources, rechecks current profile selection, and
        uses the canonical current-use producer. No numerical work or action
        authority is issued here. Unresolved physical bindings keep the normal
        missing-input preflight path.
        """
        from polisyos.core.artifacts import CoreJSONArtifactStore, matches_artifact_store_protocol
        from polisyos.foundry.data_plane import load_input_bindings
        from polisyos.runtime.quality.generation_cycle import JointSimulationPort
        from polisyos.runtime.quality.model_input_requirements import (
            derive_program_graph_input_interface,
            preflight_current_use_method_input_revalidation,
        )
        from polisyos.runtime.quality.model_input_routing import (
            reseal_registered_method_input_bindings,
        )

        selected_input = self.resolve_n5_input(input_ref, expected=input_record)
        if not _is_generic_program_graph_n5_profile(selected_input.n5):
            return None
        source_ref = world_model_artifact_views(
            self._effective_input_profile(selected_input).context_inputs.world_model_record
        ).input_bindings_ref
        source_bindings = load_input_bindings(self._store, source_ref)
        if source_bindings.schema_version != "1.4":
            return None
        if not matches_artifact_store_protocol(self._store, CoreJSONArtifactStore):
            raise CycleSubstrateContextOwnerError("generic_initial_method_input_store_unavailable")
        self._resolve_current_input_profile(selected_input)
        source, candidate, context, port = self._replay_n5_input_sources(selected_input)
        if type(port) is not JointSimulationPort:
            raise CycleSubstrateContextOwnerError("generic_initial_method_input_owner_unavailable")
        canonical = self._recompute_n5_request(
            input_record=selected_input,
            source=source,
            source_candidate=candidate,
            source_context=context,
            port=port,
        )
        bound, _, failures = port._request_with_bound_program_state(canonical)
        if failures or not _same_typed_public_value(bound, request):
            raise _GenericN5VerifiedMismatchError("generic_initial_method_input_request_mismatch")
        if len(bound.engine_plan) != 1:
            raise CycleSubstrateContextOwnerError("generic_initial_method_input_plan_unsupported")
        (plan,) = bound.engine_plan
        basis = port._selected_program_graph_input_basis(
            request=bound,
            selected_plan=plan,
            candidate=candidate,
            input_record=selected_input,
        )
        interface_ref = derive_program_graph_input_interface(
            self._store,
            program_graph_ref=basis.program_graph_ref,
            exec_plan_ref=basis.exec_plan_ref,
            registry_bundle_ref=basis.registry_bundle_ref,
        )
        if interface_ref is None:
            raise CycleSubstrateContextOwnerError("generic_initial_method_input_interface_missing")
        preflight = preflight_current_use_method_input_revalidation(
            self._store,
            interface_ref=interface_ref,
            program_graph_ref=basis.program_graph_ref,
            exec_plan_ref=basis.exec_plan_ref,
            registry_bundle_ref=basis.registry_bundle_ref,
            input_bindings_ref=basis.input_bindings_ref,
            context=basis.context,
            steps=basis.steps,
            parameter_override_bundle_ref=basis.parameter_override_bundle_ref,
        )
        materialized = reseal_registered_method_input_bindings(
            self._store,
            source_input_bindings_ref=basis.input_bindings_ref,
            obligation_set_ref=preflight.obligation_set_ref,
            expected_invocation=preflight.invocation,
        )
        return self._replay_initial_method_input_selection(
            input_record=selected_input,
            request=bound,
            candidate=candidate,
            port=port,
            current_method_input_bindings_ref=materialized.input_bindings_ref,
        )

    def _replay_initial_method_input_selection(
        self,
        *,
        input_record: GenericCycleSimulationN5InputV1,
        request: JointSimulationRequest,
        candidate: object,
        port: JointSimulationPort,
        current_method_input_bindings_ref: ArtifactRef,
    ) -> GenericN5InitialMethodInputRequest:
        """Join recorded input facts without reissuing proof or today's ABI.

        This is shared by current preparation after its strict producer and by
        immutable historical intake. The selected set and binding carry their
        exact current-job subject; neither can replace the WMR's original
        physical prestate or establish permission for another use.
        """
        from polisyos.core.contracts import (
            FoundryInputBindingsRef,
            load_model_input_obligation_set,
            load_resolved_input_binding_manifest,
        )
        from polisyos.foundry.data_plane import (
            load_input_bindings,
            replay_selected_method_input_facts,
        )
        from polisyos.runtime.quality.model_input_requirements import ProgramGraphInputPreflight

        current_method_input_bindings_ref = _current_method_base_artifact_ref(
            current_method_input_bindings_ref
        )
        if (
            not _is_generic_program_graph_n5_profile(input_record.n5)
            or len(request.engine_plan) != 1
            or not _is_selected_json_ref(
                current_method_input_bindings_ref, "foundry.input_bindings"
            )
        ):
            raise _GenericN5VerifiedMismatchError("generic_initial_method_input_subject_mismatch")
        (plan,) = request.engine_plan
        views = world_model_artifact_views(request.world_model_record)
        original_ref = views.input_bindings_ref
        if (
            plan.program_store is not self._store
            or plan.program_semantic_input_bindings_ref is None
            or artifact_ref_identity_key(plan.program_semantic_input_bindings_ref)
            != artifact_ref_identity_key(original_ref)
            or artifact_ref_identity_key(current_method_input_bindings_ref)
            == artifact_ref_identity_key(original_ref)
        ):
            raise _GenericN5VerifiedMismatchError(
                "generic_initial_method_input_predecessor_mismatch"
            )
        original = load_input_bindings(self._store, original_ref)
        selected = load_input_bindings(self._store, current_method_input_bindings_ref)
        if (
            original.schema_version != "1.4"
            or selected.schema_version != "1.4"
            or original.resolved_binding_manifest_ref is None
            or selected.resolved_binding_manifest_ref is None
        ):
            raise _GenericN5VerifiedMismatchError("generic_initial_method_input_profile_mismatch")
        original_manifest = load_resolved_input_binding_manifest(
            self._store, original.resolved_binding_manifest_ref
        )
        original_set, _ = load_model_input_obligation_set(
            self._store, original_manifest.model_input_obligation_set_ref
        )
        manifest = load_resolved_input_binding_manifest(
            self._store, selected.resolved_binding_manifest_ref
        )
        selected_set, _ = load_model_input_obligation_set(
            self._store, manifest.model_input_obligation_set_ref
        )
        basis = port._selected_program_graph_input_basis(
            request=request, selected_plan=plan, candidate=candidate, input_record=input_record
        )
        expected_invocation = basis.invocation(selected_set.invocation.interface_ref)
        if (
            original_manifest.schema_version != "2.0"
            or original_set.schema_version != "1.1"
            or manifest.schema_version != "2.0"
            or selected_set.schema_version != "1.3"
            or selected_set.purpose != "current_use_method_input_revalidation"
            or selected_set.authority_purpose != "candidate_execution_input_revalidation_only"
            or selected_set.invocation != expected_invocation
            or manifest.measurements
            or original_manifest.measurements
            or not manifest.derivations
            or artifact_ref_identity_key(original.data_snapshot_ref)
            != artifact_ref_identity_key(views.data_snapshot_ref)
            or artifact_ref_identity_key(manifest.data_snapshot_ref)
            != artifact_ref_identity_key(selected.data_snapshot_ref)
            or any(
                artifact_ref_identity_key(actual) != artifact_ref_identity_key(expected)
                for actual, expected in (
                    (selected_set.prestate_ref, original.bound_state_snapshot_ref),
                    (selected.bound_state_snapshot_ref, views.bound_state_snapshot_ref),
                    (original.bound_state_snapshot_ref, views.bound_state_snapshot_ref),
                    (selected.registry_bundle_ref, views.registry_bundle_ref),
                )
            )
        ):
            raise _GenericN5VerifiedMismatchError("generic_initial_method_input_subject_mismatch")
        facts = replay_selected_method_input_facts(
            self._store,
            input_bindings_ref=current_method_input_bindings_ref,
            expected_invocation=expected_invocation,
        )
        if facts.bindings != selected:
            raise _GenericN5VerifiedMismatchError("generic_initial_method_input_fact_mismatch")
        selected_ref = FoundryInputBindingsRef.model_validate(
            current_method_input_bindings_ref.model_dump(mode="python")
        )
        return GenericN5InitialMethodInputRequest(
            request=request.model_copy(
                update={
                    "engine_plan": (
                        plan.model_copy(
                            update={"program_semantic_input_bindings_ref": selected_ref}
                        ),
                    )
                }
            ),
            preflight=ProgramGraphInputPreflight(
                obligation_refs=selected_set.obligation_refs,
                supplied_initial_slots=selected_set.supplied_initial_slots,
                parameter_override_bundle_ref=expected_invocation.parameter_override_bundle_ref,
                obligation_set_ref=_current_method_base_artifact_ref(
                    manifest.model_input_obligation_set_ref
                ),
                invocation=expected_invocation,
            ),
            current_method_input_bindings_ref=current_method_input_bindings_ref,
        )

    def prepare_semantic_successor_request(
        self,
        *,
        semantic_successor_ref: ArtifactRef,
        expected_blocked_execution_ref: ArtifactRef,
        expected_input_ref: ArtifactRef,
    ) -> GenericN5SemanticSuccessorRequest:
        """Rebuild N5 from an action-owned selection and its exact blocked origin.

        The calling action owner establishes current authority and the worker
        lease before executing the returned request. This read proves input
        identity and supplies the original preflight.
        """
        from polisyos.core.artifacts import load_core_json_artifact

        input_record = GenericCycleSimulationN5InputV1.model_validate(
            load_core_json_artifact(self._store, expected_input_ref)
        )
        return self._replay_semantic_successor_request(
            semantic_successor_ref,
            input_ref=expected_input_ref,
            input_record=input_record,
            expected_blocked_execution_ref=expected_blocked_execution_ref,
        )

    def _read_scoped_semantic_successor(
        self, ref: ArtifactRef, *, input_record: GenericCycleSimulationN5InputV1
    ) -> ModelInputSuccessorSelection:
        selected = read_model_input_successor_selection(self._store, ref)
        if (
            (selected.tenant_id, selected.cell_id, selected.run_id, selected.source_job_id)
            != (
                input_record.tenant_id,
                input_record.cell_id,
                input_record.run_id,
                input_record.job_id,
            )
            or selected.action_job_id == input_record.job_id
            or not _is_generic_program_graph_n5_profile(input_record.n5)
            or input_record.n4_child_profile_family_ref is not None
            or input_record.profile.profile_selection_kind != "problem"
        ):
            raise _GenericN5VerifiedMismatchError(
                "generic_cycle_simulation_n5_semantic_successor_scope_mismatch"
            )
        return selected

    def _replay_semantic_successor_request(
        self,
        semantic_successor_ref: ArtifactRef,
        *,
        input_ref: ArtifactRef,
        input_record: GenericCycleSimulationN5InputV1,
        expected_blocked_execution_ref: ArtifactRef | None = None,
    ) -> GenericN5SemanticSuccessorRequest:
        from polisyos.core.artifacts import (
            CoreJSONArtifactStore,
            load_core_json_artifact,
            matches_artifact_store_protocol,
            validate_core_model_json_artifact,
        )
        from polisyos.core.contracts import (
            ScopedCorrespondenceBasis,
            ScopedMeasurementOccurrence,
            load_model_input_obligation_set,
            load_resolved_input_binding_manifest,
        )
        from polisyos.foundry.data_plane import load_input_bindings
        from polisyos.runtime.quality.model_input_requirements import ProgramGraphInputPreflight
        from polisyos.runtime.quality.model_input_routing import read_model_input_routing_report

        store = self._store
        if not matches_artifact_store_protocol(store, CoreJSONArtifactStore):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_n5_semantic_successor_store_unavailable"
            )
        selected = self._read_scoped_semantic_successor(
            semantic_successor_ref, input_record=input_record
        )
        if (
            expected_blocked_execution_ref is not None
            and selected.blocked_execution_ref != expected_blocked_execution_ref
        ):
            raise _GenericN5VerifiedMismatchError(
                "generic_cycle_simulation_n5_semantic_successor_origin_mismatch"
            )
        blocked = parse_generic_cycle_simulation_n5_execution(
            load_core_json_artifact(store, selected.blocked_execution_ref)
        )
        if (
            type(blocked) is not GenericCycleSimulationN5ExecutionV4
            or blocked.input_ref != input_ref
        ):
            raise _GenericN5VerifiedMismatchError(
                "generic_cycle_simulation_n5_semantic_successor_origin_mismatch"
            )
        _, predecessor, _ = self._resolve_n5_execution_with_program_graph_input_basis(
            selected.blocked_execution_ref, expected=blocked
        )
        if predecessor is None:
            raise _GenericN5VerifiedMismatchError(
                "generic_cycle_simulation_n5_semantic_successor_origin_mismatch"
            )
        basis = predecessor.basis
        report = read_model_input_routing_report(store, selected.routing_report_ref)
        if (
            report.obligation_set_ref != blocked.model_input_obligation_set_ref
            or report.selected_invocation
            != basis.invocation(report.selected_invocation.interface_ref)
            or len(report.routes) != 1
            or (descriptor := report.routes[0].source_descriptor) is None
        ):
            raise _GenericN5VerifiedMismatchError(
                "generic_cycle_simulation_n5_semantic_successor_routing_mismatch"
            )
        obligation_set, _ = load_model_input_obligation_set(
            store, blocked.model_input_obligation_set_ref
        )
        bindings_ref = selected.semantic_foundry_input_bindings_ref
        bindings = load_input_bindings(store, bindings_ref)
        if (
            bindings.schema_version not in {"1.2", "1.4"}
            or bindings.resolved_binding_manifest_ref is None
        ):
            raise _GenericN5VerifiedMismatchError(
                "generic_cycle_simulation_n5_semantic_successor_bindings_required"
            )
        manifest = load_resolved_input_binding_manifest(
            store, bindings.resolved_binding_manifest_ref
        )
        if (
            artifact_ref_identity_key(manifest.model_input_obligation_set_ref)
            != artifact_ref_identity_key(blocked.model_input_obligation_set_ref)
            or artifact_ref_identity_key(bindings.registry_bundle_ref)
            != artifact_ref_identity_key(basis.registry_bundle_ref)
            or len(manifest.measurements) != 1
            or obligation_set.obligation_refs != (report.routes[0].obligation_ref,)
            or artifact_ref_identity_key(manifest.measurements[0].model_input_obligation_ref)
            != artifact_ref_identity_key(report.routes[0].obligation_ref)
        ):
            raise _GenericN5VerifiedMismatchError(
                "generic_cycle_simulation_n5_semantic_successor_binding_mismatch"
            )
        occurrence = validate_core_model_json_artifact(
            ScopedMeasurementOccurrence, store, manifest.measurements[0].selected_occurrence_ref
        )
        correspondence = validate_core_model_json_artifact(
            ScopedCorrespondenceBasis, store, manifest.measurements[0].correspondence_ref
        )
        if (
            artifact_ref_identity_key(occurrence.source_receipt_ref)
            != artifact_ref_identity_key(selected.activation_receipt_ref)
            or occurrence.observation_id != selected.observation_id
            or occurrence.observation_content_sha256 != selected.observation_content_sha256
            or correspondence.source_definition_ref != descriptor.source_semantic_definition_ref
            or correspondence.source_representation_ref != descriptor.source_representation_ref
        ):
            raise _GenericN5VerifiedMismatchError(
                "generic_cycle_simulation_n5_semantic_successor_observation_mismatch"
            )
        (plan,) = predecessor.request.engine_plan
        selected_plan = plan.model_copy(
            update={"program_semantic_input_bindings_ref": bindings_ref}
        )
        return GenericN5SemanticSuccessorRequest(
            input_record=input_record,
            candidate=predecessor.candidate,
            problem=predecessor.problem,
            request=predecessor.request.model_copy(update={"engine_plan": (selected_plan,)}),
            preflight=ProgramGraphInputPreflight(
                obligation_refs=obligation_set.obligation_refs,
                supplied_initial_slots=obligation_set.supplied_initial_slots,
                parameter_override_bundle_ref=basis.parameter_override_bundle_ref,
                obligation_set_ref=blocked.model_input_obligation_set_ref,
                invocation=report.selected_invocation,
            ),
            selection=selected,
        )

    def persist_n5_execution(
        self,
        *,
        input_ref: ArtifactRef,
        input_record: GenericCycleSimulationN5InputV1,
        result_ref: ArtifactRef | None,
        status: Literal["joint_simulated", "simulation_blocked"],
        world_model_record_content_hash: str,
        request_binding: (
            GenericCycleSimulationN5RequestBindingV1
            | GenericCycleSimulationN5RequestBindingV2
            | None
        ) = None,
        model_input_obligation_set_ref: ArtifactRef | None = None,
        semantic_successor_ref: ArtifactRef | None = None,
        initial_method_input_purpose: Literal["current_use_method_input_revalidation"]
        | None = None,
        limitation_code: str | None = None,
    ) -> ArtifactRef:
        """Persist exact source, request, and result linkage as candidate-only data."""
        self.resolve_n5_input(input_ref, expected=input_record)
        if status == "joint_simulated" and (result_ref is None or request_binding is None):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_n5_execution_request_binding_missing"
            )
        if request_binding is not None and type(request_binding) not in {
            GenericCycleSimulationN5RequestBindingV1,
            GenericCycleSimulationN5RequestBindingV2,
        }:
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_n5_request_binding_untyped"
            )
        if request_binding is not None:
            try:
                request_binding = type(request_binding).model_validate(
                    request_binding.model_dump(mode="python")
                )
            except (TypeError, ValueError) as exc:
                raise CycleSubstrateContextOwnerError(
                    "generic_cycle_simulation_n5_request_binding_invalid"
                ) from exc
        is_typed_binding = type(request_binding) is GenericCycleSimulationN5RequestBindingV2
        if model_input_obligation_set_ref is not None and (
            not _is_selected_json_ref(
                model_input_obligation_set_ref, _MODEL_INPUT_OBLIGATION_SET_KIND
            )
            or not is_typed_binding
            or not _is_generic_program_graph_n5_profile(input_record.n5)
            or status != "simulation_blocked"
            or result_ref is not None
            or limitation_code != "n5_model_input_obligations_required"
        ):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_n5_model_input_obligation_binding_invalid"
            )
        if (
            status == "joint_simulated"
            and _is_generic_program_graph_n5_profile(input_record.n5)
            and (
                not is_typed_binding
                or result_ref is None
                or result_ref.manifest_profile_sha256 is None
            )
        ):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_program_graph_selected_execution_required"
            )
        if initial_method_input_purpose is not None and (
            (status == "simulation_blocked" and result_ref is not None)
            or not is_typed_binding
            or semantic_successor_ref is not None
            or model_input_obligation_set_ref is not None
            or not _is_generic_program_graph_n5_profile(input_record.n5)
        ):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_initial_method_selection_invalid"
            )
        selected_successor = None
        if semantic_successor_ref is not None:
            if (
                status != "joint_simulated"
                or model_input_obligation_set_ref is not None
                or type(request_binding) is not GenericCycleSimulationN5RequestBindingV2
            ):
                raise CycleSubstrateContextOwnerError(
                    "generic_cycle_simulation_n5_semantic_successor_binding_invalid"
                )
            selected_successor = self._read_scoped_semantic_successor(
                semantic_successor_ref, input_record=input_record
            )
            plans = request_binding.request.engine_plan
            if (
                len(plans) != 1
                or plans[0].program_semantic_input_bindings_ref is None
                or artifact_ref_identity_key(plans[0].program_semantic_input_bindings_ref)
                != artifact_ref_identity_key(selected_successor.semantic_foundry_input_bindings_ref)
            ):
                raise _GenericN5VerifiedMismatchError(
                    "generic_cycle_simulation_n5_semantic_successor_binding_mismatch"
                )
        draft = {
            "authority_purpose": "cycle_input_candidate_only",
            "status": status,
            "job_id": input_record.job_id,
            "run_id": input_record.run_id,
            "source_run_id": input_record.source_run_id,
            "tenant_id": input_record.tenant_id,
            "cell_id": input_record.cell_id,
            "input_ref": input_ref,
            "result_ref": result_ref,
            "n4_source_ref": input_record.n4_source_ref,
            "n4_child_profile_family_ref": input_record.n4_child_profile_family_ref,
            "n4_child_profile_set_ref": input_record.n4_child_profile_set_ref,
            "context_job_ref": input_record.context_job_ref,
            "profile_ref": input_record.profile_ref,
            "child_selection": input_record.child_selection,
            "profile_selection_ref": input_record.profile.profile_selection_ref,
            "world_model_record_content_hash": world_model_record_content_hash,
            "candidate_id": input_record.candidate_id,
            "candidate_atom_hash": input_record.candidate_atom_hash,
            "outcome_variable": input_record.outcome_variable,
            "limitation_code": limitation_code,
        }
        record_type = (
            GenericCycleSimulationN5ExecutionV5
            if selected_successor is not None
            else GenericCycleSimulationN5ExecutionV4
            if model_input_obligation_set_ref is not None
            else GenericCycleSimulationN5ExecutionV3
            if is_typed_binding
            else GenericCycleSimulationN5ExecutionV2
            if request_binding is not None
            else GenericCycleSimulationN5ExecutionV1
        )
        if request_binding is not None:
            draft["request_binding"] = request_binding
        if initial_method_input_purpose is not None:
            draft["initial_method_input_purpose"] = initial_method_input_purpose
        if model_input_obligation_set_ref is not None:
            draft["model_input_obligation_set_ref"] = model_input_obligation_set_ref
        if selected_successor is not None:
            draft["semantic_successor_ref"] = semantic_successor_ref
            draft["action_job_id"] = selected_successor.action_job_id
        draft_record = record_type.model_construct(
            **draft,
            content_hash="sha256:" + "0" * 64,
        )
        if is_typed_binding:
            normalized = draft_record.model_dump(mode="python", exclude={"content_hash"})
            content_hash = _n5_typed_execution_content_hash(draft_record)
        else:
            normalized = draft_record.model_dump(mode="json", exclude={"content_hash"})
            content_hash = gy_content_hash(normalized)
        record = record_type.model_validate({**normalized, "content_hash": content_hash})
        options = self._n5_execution_write_options(record)
        payload_mode = "python" if is_typed_binding else "json"
        canon_spec = _N5_TYPED_CANON if is_typed_binding else _PROFILE_CANON
        ref = self._store.put_json(
            record.model_dump(mode=payload_mode),
            options,
            canon_spec=canon_spec,
            return_selected_profile=True,
        )
        try:
            self._readback_written_n5_execution(
                ref, record=record, options=options, semantic_successor_ref=semantic_successor_ref
            )
        except Exception as exc:
            _retain_generic_n5_post_production_failure(
                exc,
                phase="execution_readback",
                input_ref=input_ref,
                result_ref=result_ref,
                execution_ref=ref,
            )
            raise
        return ref

    def _readback_written_n5_execution(
        self,
        ref: ArtifactRef,
        *,
        record: GenericCycleSimulationN5ExecutionRecord,
        options: artifacts.ArtifactWriteOptions,
        semantic_successor_ref: ArtifactRef | None,
    ) -> None:
        """Retry only the complete pure readback once after an actual CAS wait.

        The write, producer, current grant and budget operations stay outside
        this boundary. Every attempt reopens the same selected ref and runs all
        manifest, byte, typed-record and source/result verifiers afresh.
        """
        from polisyos.core.artifacts import load_core_json_artifact

        if not _is_selected_json_ref(ref, _N5_EXECUTION_KIND):
            raise _GenericN5VerifiedMismatchError(
                "generic_cycle_simulation_n5_execution_manifest_mismatch"
            )
        for attempt in range(2):
            try:
                self._verify_json_artifact(ref, expected_kind=_N5_EXECUTION_KIND)
                manifest = self._store.get_manifest(ref)
                persisted = parse_generic_cycle_simulation_n5_execution(
                    load_core_json_artifact(self._store, ref)
                )
                if not self._manifest_matches_record(manifest, ref, options) or persisted != record:
                    raise CycleSubstrateContextOwnerError(
                        "generic_cycle_simulation_n5_execution_readback_mismatch"
                    )
                self.resolve_n5_execution(
                    ref, expected=record, expected_semantic_successor_ref=semantic_successor_ref
                )
                return
            except Exception as exc:
                wait_error = _written_n5_readback_wait_timeout(exc)
                if wait_error is None:
                    raise
                if attempt:
                    raise _GenericN5ExecutionReadbackTimeoutError(ref, wait_error) from exc

    def recover_semantic_successor_execution(
        self,
        *,
        expected: GenericN5ExecutionJoinExpectation,
        semantic_successor_ref: ArtifactRef,
        action_job_id: str,
    ) -> tuple[ArtifactRef, GenericCycleSimulationN5ExecutionV5]:
        """Reopen one durable successor output whose worker lost its pointer.

        The existing CAS metadata inventory supplies the complete visible
        manifest set. Only this action's manifests are opened, and the normal
        selected execution/result owner must replay the unique output. Neither
        absence nor an incomplete inventory permits another numerical call.
        """
        from polisyos.core.artifacts import artifact_ref_for_manifest, read_core_json_artifact

        if (
            type(expected) is not GenericN5ExecutionJoinExpectation
            or not _is_selected_json_ref(
                semantic_successor_ref, MODEL_INPUT_SUCCESSOR_SELECTION_KIND
            )
            or type(action_job_id) is not str
            or not action_job_id
            or action_job_id == expected.job_id
        ):
            raise CycleSubstrateContextOwnerError("generic_n5_recovery_scope_invalid")
        inventory = getattr(self._store, "manifest_inventory_snapshot", None)
        if not callable(inventory):
            raise CycleSubstrateContextOwnerError("generic_n5_recovery_inventory_unavailable")
        snapshot = inventory(kind=_N5_EXECUTION_KIND)
        if snapshot.verdict != "pass":
            raise CycleSubstrateContextOwnerError("generic_n5_recovery_inventory_not_established")
        candidates: dict[tuple[str, str, str, str | None], ArtifactRef] = {}
        for entry in snapshot.entries:
            manifest = entry.manifest
            closure = manifest.same_input_closure
            if closure is None or closure.job_id != action_job_id:
                continue
            if (
                closure
                != ArtifactSameInputClosureInfo(
                    closure_id=(
                        f"generic-cycle-n5-execution:{expected.run_id}:"
                        f"{action_job_id}:{expected.candidate_id}"
                    ),
                    status="candidate_only",
                    run_id=expected.run_id,
                    job_id=action_job_id,
                    tenant_id=expected.tenant_id,
                    cell_id=expected.cell_id,
                )
                or manifest.kind != _N5_EXECUTION_KIND
                or manifest.media_type != "application/json"
                or manifest.artifact_schema
                != artifacts.SchemaInfo(name=_N5_EXECUTION_V5_SCHEMA, version="5.0")
                or manifest.producer != artifacts.ProducerInfo(component=__name__, version="1.0")
                or manifest.tenant_context
                != ArtifactTenantContextInfo(tenant_id=expected.tenant_id, cell_id=expected.cell_id)
            ):
                raise CycleSubstrateContextOwnerError("generic_n5_recovery_manifest_mismatch")
            ref = artifact_ref_for_manifest(manifest)
            if ref.manifest_profile_sha256 != entry.manifest_profile_sha256:
                raise CycleSubstrateContextOwnerError("generic_n5_recovery_manifest_mismatch")
            candidates[artifact_ref_identity_key(ref)] = ref
        if not candidates:
            raise CycleSubstrateContextOwnerError("generic_n5_recovery_output_not_established")
        if len(candidates) != 1:
            raise CycleSubstrateContextOwnerError("generic_n5_recovery_output_ambiguous")
        (ref,) = candidates.values()
        record = parse_generic_cycle_simulation_n5_execution(
            read_core_json_artifact(self._store, ref).value
        )
        if (
            type(record) is not GenericCycleSimulationN5ExecutionV5
            or record.action_job_id != action_job_id
            or record.input_ref != expected.input_ref
            or record.semantic_successor_ref != semantic_successor_ref
            or record.result_ref is None
            or record.result_ref.manifest_profile_sha256 is None
        ):
            raise CycleSubstrateContextOwnerError("generic_n5_recovery_execution_mismatch")
        joined = GenericN5ExecutionJoinExpectation.model_validate(
            {
                **expected.model_dump(mode="python"),
                "status": "joint_simulated",
                "result_ref": record.result_ref,
                "model_input_obligation_set_ref": None,
                "semantic_successor_ref": semantic_successor_ref,
            }
        )
        outcome, result = self.resolve_n5_execution_join_with_result(ref, expected=joined)
        if (
            outcome.status != "resolved"
            or type(outcome.execution) is not GenericCycleSimulationN5ExecutionV5
            or outcome.execution != record
            or result is None
        ):
            raise CycleSubstrateContextOwnerError(
                outcome.code or "generic_n5_recovery_result_not_established"
            )
        return ref, record

    def resolve_n5_execution(
        self,
        ref: ArtifactRef,
        *,
        expected: GenericCycleSimulationN5ExecutionRecord,
        expected_semantic_successor_ref: ArtifactRef | None = None,
    ) -> GenericCycleSimulationN5ExecutionRecord:
        """Resolve the complete selected result/input manifest and bytes."""
        if getattr(expected, "semantic_successor_ref", None) != expected_semantic_successor_ref:
            raise _GenericN5VerifiedMismatchError(
                "generic_cycle_simulation_n5_semantic_successor_selection_mismatch"
            )
        execution, _, _ = self._resolve_n5_execution_with_program_graph_input_basis(
            ref, expected=expected
        )
        return execution

    def _resolve_n5_execution_with_program_graph_input_basis(
        self,
        ref: ArtifactRef,
        *,
        expected: GenericCycleSimulationN5ExecutionRecord,
    ) -> tuple[
        GenericCycleSimulationN5ExecutionRecord,
        _ReplayedBlockedGenericN5 | None,
        GenericN5ResolvedResult | None,
    ]:
        """Resolve execution, its replayed basis, and any exact selected result."""
        from polisyos.core.artifacts import load_core_json_artifact

        if type(expected) not in (
            GenericCycleSimulationN5ExecutionV1,
            GenericCycleSimulationN5ExecutionV2,
            *_N5_TYPED_EXECUTION_TYPES,
        ):
            raise CycleSubstrateContextOwnerError("generic_cycle_simulation_n5_execution_untyped")
        self._verify_json_artifact(ref, expected_kind=_N5_EXECUTION_KIND)
        manifest = self._store.get_manifest(ref)
        if not self._manifest_matches_record(
            manifest, ref, self._n5_execution_write_options(expected)
        ):
            raise _GenericN5VerifiedMismatchError(
                "generic_cycle_simulation_n5_execution_manifest_mismatch"
            )
        record = parse_generic_cycle_simulation_n5_execution(
            load_core_json_artifact(self._store, ref)
        )
        input_ref = record.input_ref
        self._verify_json_artifact(input_ref, expected_kind=_N5_INPUT_KIND)
        input_record = GenericCycleSimulationN5InputV1.model_validate(
            load_core_json_artifact(self._store, input_ref)
        )
        self.resolve_n5_input(input_ref, expected=input_record)
        is_successor = type(record) is GenericCycleSimulationN5ExecutionV5
        is_initial_method = (
            type(record) is GenericCycleSimulationN5ExecutionV3
            and record.initial_method_input_purpose is not None
        )
        if is_successor:
            self._require_n5_execution_source_scope(record, input_record)
        else:
            source, source_candidate, source_context, port = self._replay_n5_execution_sources(
                record, input_record
            )
        if (
            type(record) is not type(expected)
            or record != expected
            or record.profile_selection_ref != input_record.profile.profile_selection_ref
            or record.child_selection != input_record.child_selection
            or record.n4_child_profile_family_ref != input_record.n4_child_profile_family_ref
            or record.n4_child_profile_set_ref != input_record.n4_child_profile_set_ref
            or record.world_model_record_content_hash
            != self._effective_input_profile(
                input_record
            ).context_inputs.world_model_record.content_hash
            or record.candidate_id != input_record.candidate_id
            or record.candidate_atom_hash != input_record.candidate_atom_hash
            or record.outcome_variable != input_record.outcome_variable
        ):
            raise _GenericN5VerifiedMismatchError(
                "generic_cycle_simulation_n5_execution_content_mismatch"
            )
        program_graph_profile = _is_generic_program_graph_n5_profile(input_record.n5)
        if (is_successor and not program_graph_profile) or (
            program_graph_profile
            and record.status == "joint_simulated"
            and (
                type(record)
                not in (
                    GenericCycleSimulationN5ExecutionV3,
                    GenericCycleSimulationN5ExecutionV5,
                )
                or record.result_ref is None
                or record.result_ref.manifest_profile_sha256 is None
            )
        ):
            raise _GenericN5VerifiedMismatchError(
                "generic_cycle_program_graph_selected_execution_required"
            )
        blocked_input: _ReplayedBlockedGenericN5 | None = None
        resolved_result: GenericN5ResolvedResult | None = None
        initial_method_input: GenericN5InitialMethodInputRequest | None = None
        if type(record) in (GenericCycleSimulationN5ExecutionV2, *_N5_TYPED_EXECUTION_TYPES):
            binding = record.request_binding
            if binding is None:
                raise CycleSubstrateContextOwnerError(
                    "generic_cycle_simulation_n5_execution_request_binding_missing"
                )
            request = binding.request
            if type(record) is GenericCycleSimulationN5ExecutionV5:
                successor = self._replay_semantic_successor_request(
                    record.semantic_successor_ref, input_ref=input_ref, input_record=input_record
                )
                if record.action_job_id != successor.action_job_id:
                    raise _GenericN5VerifiedMismatchError(
                        "generic_cycle_simulation_n5_semantic_successor_action_mismatch"
                    )
                expected_request = successor.request
            else:
                expected_request = self._recompute_n5_request(
                    input_record=input_record,
                    source=source,
                    source_candidate=source_candidate,
                    source_context=source_context,
                    port=port,
                )
                if is_initial_method:
                    current_ref = record.current_method_input_bindings_ref
                    if current_ref is None:
                        raise _GenericN5VerifiedMismatchError(
                            "generic_initial_method_input_subject_mismatch"
                        )
                    bound, _, failures = port._request_with_bound_program_state(expected_request)
                    if failures:
                        raise CycleSubstrateContextOwnerError(
                            "generic_cycle_program_graph_runtime_replay_unavailable", str(failures)
                        )
                    initial_method_input = self._replay_initial_method_input_selection(
                        input_record=input_record,
                        request=bound,
                        candidate=source_candidate,
                        port=port,
                        current_method_input_bindings_ref=current_ref,
                    )
                    expected_request = initial_method_input.request
            if not _same_typed_public_value(request, expected_request):
                raise _GenericN5VerifiedMismatchError(
                    "generic_cycle_simulation_n5_execution_request_profile_mismatch"
                )
            if record.status == "joint_simulated":
                if record.result_ref is None:
                    raise CycleSubstrateContextOwnerError(
                        "generic_cycle_simulation_n5_execution_result_missing"
                    )
                from polisyos.runtime.quality.joint_simulation_horizon import (
                    JointSimulationHorizonController,
                    _replication_seeds,
                )

                result_request = expected_request if is_successor or is_initial_method else request
                if program_graph_profile and not is_successor and not is_initial_method:
                    # The typed request retains selected compilation identity.
                    # Live stores/state are excluded and must be reopened to
                    # reproduce engine eligibility and physical run identity.
                    result_request, _, failures = port._request_with_bound_program_state(
                        expected_request
                    )
                    if failures:
                        raise CycleSubstrateContextOwnerError(
                            "generic_cycle_program_graph_runtime_replay_unavailable",
                            str(failures),
                        )
                result = JointSimulationHorizonController()._load_selected_result(
                    record.result_ref,
                    store=self._store,
                    expected_world_model_record_content_hash=(
                        record.world_model_record_content_hash
                    ),
                    expected_atom_ids=tuple(
                        atom.intervention_id for atom in request.intervention_atoms
                    ),
                    expected_selected_outcomes=request.selected_outcomes,
                    # Old results can lack a selected profile. They remain
                    # candidate inputs, but cannot carry a verified join.
                    expected_request=(
                        result_request
                        if record.result_ref.manifest_profile_sha256 is not None
                        else None
                    ),
                )
                if (
                    result.horizon != request.horizon
                    or result.world_model_record_ref != request.world_model_record_ref
                    or result.diagnostics.get("generic_n5_request_content_hash")
                    != binding.request_content_hash
                    or result.diagnostics.get("comparator_refs") != list(request.comparator_refs)
                    or result.diagnostics.get("requested_replications") != request.replications
                    or result.diagnostics.get("replication_seeds")
                    != list(_replication_seeds(request))
                    or result.world_credal_state_before != request.world_credal_state_before
                    or result.world_credal_state_after != request.world_credal_state_before
                    or (is_successor and result.state_consumption is not None)
                ):
                    raise _GenericN5VerifiedMismatchError(
                        "generic_cycle_simulation_n5_execution_result_request_mismatch"
                    )
                if record.result_ref.manifest_profile_sha256 is not None:
                    resolved_result = GenericN5ResolvedResult(
                        result=result,
                        request=result_request,
                        initial_method_input=initial_method_input,
                        input_record=input_record,
                    )
            if (
                type(record) is GenericCycleSimulationN5ExecutionV4
                and record.model_input_obligation_set_ref is not None
            ):
                basis, bound_request = self._replay_model_input_obligation_set(
                    record=record,
                    input_record=input_record,
                    request=expected_request,
                    candidate=source_candidate,
                    port=port,
                )
                blocked_input = _ReplayedBlockedGenericN5(
                    basis=basis,
                    request=bound_request,
                    candidate=source_candidate,
                    problem=source.problem,
                )
        return record, blocked_input, resolved_result

    def _replay_model_input_obligation_set(
        self,
        *,
        record: GenericCycleSimulationN5ExecutionV4,
        input_record: GenericCycleSimulationN5InputV1,
        request: JointSimulationRequest,
        candidate: object,
        port: JointSimulationPort,
    ) -> tuple[SelectedProgramGraphInputBasis, JointSimulationRequest]:
        """Replay the exact selected N5 input invocation behind a blocked artifact."""
        from polisyos.runtime.quality.model_input_requirements import (
            replay_selected_program_graph_input_obligations,
        )

        obligation_set_ref = record.model_input_obligation_set_ref
        if (
            obligation_set_ref is None
            or not _is_generic_program_graph_n5_profile(input_record.n5)
            or type(record.request_binding) is not GenericCycleSimulationN5RequestBindingV2
            or record.status != "simulation_blocked"
            or record.result_ref is not None
            or record.limitation_code != "n5_model_input_obligations_required"
        ):
            raise _GenericN5VerifiedMismatchError(
                "generic_cycle_simulation_n5_model_input_obligation_binding_invalid"
            )
        bound_request, _, failures = port._request_with_bound_program_state(request)
        if failures:
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_program_graph_runtime_replay_unavailable", str(failures)
            )
        selected_plans = tuple(
            plan for plan in bound_request.engine_plan if plan.engine_kind == "program_graph"
        )
        if len(selected_plans) != 1 or len(bound_request.engine_plan) != 1:
            raise _GenericN5VerifiedMismatchError(
                "generic_cycle_simulation_n5_model_input_selected_plan_mismatch"
            )
        (selected_plan,) = selected_plans
        basis = port._selected_program_graph_input_basis(
            request=bound_request,
            selected_plan=selected_plan,
            candidate=candidate,
            input_record=input_record,
        )
        store = selected_plan.program_store
        if store is None:
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_n5_model_input_store_not_established"
            )
        try:
            selected_set = replay_selected_program_graph_input_obligations(
                store,
                obligation_set_ref=obligation_set_ref,
                selected_basis=basis,
            )
            if not selected_set.obligation_refs:
                raise _GenericN5VerifiedMismatchError(
                    "generic_cycle_simulation_n5_model_input_obligation_set_empty"
                )
        except (TypeError, ValueError) as exc:
            raise _GenericN5VerifiedMismatchError(
                "generic_cycle_simulation_n5_model_input_obligation_replay_mismatch",
                str(exc),
            ) from exc
        return basis, bound_request

    def resolve_n5_execution_join(
        self,
        ref: ArtifactRef | None,
        *,
        expected: GenericN5ExecutionJoinExpectation,
    ) -> GenericN5ExecutionJoinOutcome:
        """Resolve one exact execution join without exposing its replay basis."""
        outcome, _ = self.resolve_n5_execution_join_with_program_graph_input_basis(
            ref, expected=expected
        )
        return outcome

    def resolve_n5_execution_join_with_program_graph_input_basis(
        self,
        ref: ArtifactRef | None,
        *,
        expected: GenericN5ExecutionJoinExpectation,
    ) -> tuple[GenericN5ExecutionJoinOutcome, SelectedProgramGraphInputBasis | None]:
        """Resolve the exact join and optional blocked model-input basis."""
        outcome, input_basis, _ = self._resolve_n5_execution_join_with_runtime_result(
            ref, expected=expected
        )
        return outcome, input_basis

    def resolve_n5_execution_join_with_result(
        self,
        ref: ArtifactRef | None,
        *,
        expected: GenericN5ExecutionJoinExpectation,
    ) -> tuple[GenericN5ExecutionJoinOutcome, GenericN5ResolvedResult | None]:
        """Resolve an exact join with its already verified selected result."""
        outcome, _, resolved_result = self._resolve_n5_execution_join_with_runtime_result(
            ref, expected=expected
        )
        return outcome, resolved_result

    def _resolve_n5_execution_join_with_runtime_result(
        self,
        ref: ArtifactRef | None,
        *,
        expected: GenericN5ExecutionJoinExpectation,
    ) -> tuple[
        GenericN5ExecutionJoinOutcome,
        SelectedProgramGraphInputBasis | None,
        GenericN5ResolvedResult | None,
    ]:
        """Resolve and classify the exact cycle/result join without an existence proxy.

        This proves only the scoped candidate input consistency provided by the
        existing owner. It does not authenticate an external numerical producer.
        The optional basis is returned only after the exact blocked obligation set
        is replayed against the reopened source candidate and current invocation.
        The selected result stays ephemeral and is returned only after the exact
        persisted request and runtime-bound engine request have been verified.
        """
        from pydantic import ValidationError

        from polisyos.common.canonical_profile import CanonicalProfileRefusalError
        from polisyos.core.artifacts import (
            ArtifactIntegrityError,
            ArtifactOwnershipError,
            ArtifactUnavailableError,
            raise_artifact_read_access_error,
            read_core_json_artifact,
        )
        from polisyos.runtime.http.errors import RuntimeDependencyError
        from polisyos.runtime.quality.generation_cycle import (
            GenerationCycleError,
            _JointSimulationBindingMismatchError,
            _JointSimulationInvalidError,
        )

        if type(self._store) is not artifacts.SelectedProfileVerificationReader:
            # Use one selected-read boundary for all consumers of this owner,
            # including N8; retain the producer's actual store and profile set.
            replay_owner = self._selected_verification_replay_owner()
            return replay_owner._resolve_n5_execution_join_with_runtime_result(
                ref, expected=expected
            )

        def refused_outcome(
            status: Literal["unavailable", "invalid", "mismatch", "not_established"], code: str
        ) -> GenericN5ExecutionJoinOutcome:
            return GenericN5ExecutionJoinOutcome(status=status, code=code)

        def refused(
            status: Literal["unavailable", "invalid", "mismatch", "not_established"], code: str
        ) -> tuple[
            GenericN5ExecutionJoinOutcome,
            SelectedProgramGraphInputBasis | None,
            GenericN5ResolvedResult | None,
        ]:
            return refused_outcome(status, code), None, None

        # Establish every independently available input binding before an
        # unavailable execution can reduce assurance to candidate-only.
        input_problem: GenericN5ExecutionJoinOutcome | None = None
        input_record: GenericCycleSimulationN5InputV1 | None = None
        if expected.input_ref.manifest_profile_sha256 is None:
            input_problem = refused_outcome(
                "not_established", "generic_n5_selected_input_view_missing"
            )
        else:
            try:
                input_record = GenericCycleSimulationN5InputV1.model_validate(
                    read_core_json_artifact(self._store, expected.input_ref).value
                )
                self.resolve_n5_input(expected.input_ref, expected=input_record)
            except FileNotFoundError:
                input_problem = refused_outcome("unavailable", "generic_n5_input_view_absent")
            except CanonicalProfileRefusalError as exc:
                if exc.code in {
                    "canon_profile_raw_manifest_unavailable",
                    "canon_profile_typed_manifest_unavailable",
                    "canon_profile_payload_unavailable",
                }:
                    input_problem = refused_outcome("unavailable", exc.code)
                else:
                    return refused("invalid", exc.code)
            except ArtifactUnavailableError:
                input_problem = refused_outcome("unavailable", "generic_n5_input_owner_unavailable")
            except ArtifactOwnershipError:
                raise
            except (TimeoutError, ConnectionError, RuntimeDependencyError):
                input_problem = refused_outcome(
                    "unavailable", "generic_n5_input_backend_unavailable"
                )
            except (ArtifactIntegrityError, ValidationError):
                return refused("invalid", "generic_n5_input_integrity_invalid")
            except _GenericN5VerifiedMismatchError as exc:
                return refused("mismatch", exc.code)
            except (CycleSubstrateContextOwnerError, TypeError, ValueError) as exc:
                raise_artifact_read_access_error(exc)
                input_problem = refused_outcome(
                    "not_established", "generic_n5_input_replay_not_established"
                )
            else:
                if (input_record.tenant_id, input_record.cell_id) != (
                    expected.tenant_id,
                    expected.cell_id,
                ):
                    return refused("invalid", "generic_n5_input_scope_refused")
                if (
                    input_record.n4_source_ref != expected.n4_source_ref
                    or input_record.context_job_ref != expected.context_job_ref
                    or input_record.profile_ref != expected.profile_ref
                    or input_record.n4_child_profile_family_ref != expected.child_family_ref
                    or input_record.n4_child_profile_set_ref != expected.child_set_ref
                    or input_record.profile.profile_selection_ref != expected.profile_selection_ref
                    or (
                        expected.profile is not None
                        and (
                            input_record.profile != expected.profile
                            or input_record.child_selection != expected.child_selection
                        )
                    )
                    or input_record.design_problem_ref != expected.design_problem_ref
                    or input_record.outcome_variable != expected.outcome_variable
                    or input_record.cycle_index != expected.cycle_index
                    or input_record.candidate_id != expected.candidate_id
                    or input_record.candidate_atom_hash != expected.candidate_atom_hash
                    or self._effective_input_profile(
                        input_record
                    ).context_inputs.world_model_record.content_hash
                    != expected.world_model_record_content_hash
                    or input_record.job_id != expected.job_id
                    or input_record.run_id != expected.run_id
                    or input_record.source_run_id != expected.source_run_id
                ):
                    return refused("mismatch", "generic_n5_input_cycle_join_mismatch")
                if expected.profile is None:
                    input_problem = refused_outcome(
                        "not_established", "generic_n5_expected_profile_not_established"
                    )
        if ref is None:
            return (
                (input_problem, None, None)
                if input_problem is not None
                else refused("not_established", "generic_n5_owner_ref_not_established")
            )
        if type(ref) is not ArtifactRef or ref.kind != _N5_EXECUTION_KIND:
            return refused("invalid", "generic_n5_owner_ref_invalid")
        if ref.manifest_profile_sha256 is None or (
            expected.result_ref is not None and expected.result_ref.manifest_profile_sha256 is None
        ):
            return (
                (input_problem, None, None)
                if input_problem is not None
                else refused("not_established", "generic_n5_selected_owner_view_not_established")
            )
        try:
            payload = read_core_json_artifact(self._store, ref).value
            record = parse_generic_cycle_simulation_n5_execution(payload)
        except FileNotFoundError:
            return refused("unavailable", "generic_n5_owner_view_absent")
        except CanonicalProfileRefusalError as exc:
            if exc.code in {
                "canon_profile_raw_manifest_unavailable",
                "canon_profile_typed_manifest_unavailable",
                "canon_profile_payload_unavailable",
            }:
                return refused("unavailable", exc.code)
            return refused("invalid", exc.code)
        except ArtifactUnavailableError:
            return refused("unavailable", "generic_n5_owner_unavailable")
        except ArtifactOwnershipError:
            raise
        except (TimeoutError, ConnectionError, RuntimeDependencyError):
            return refused("unavailable", "generic_n5_owner_backend_unavailable")
        except (ArtifactIntegrityError, TypeError, ValueError):
            return refused("invalid", "generic_n5_owner_artifact_invalid")
        if type(record) not in _N5_TYPED_EXECUTION_TYPES:
            return refused("not_established", "generic_n5_typed_request_not_established")
        if (record.tenant_id, record.cell_id) != (expected.tenant_id, expected.cell_id):
            return refused("invalid", "generic_n5_execution_scope_refused")
        if (
            record.status != expected.status
            or record.input_ref != expected.input_ref
            or record.result_ref != expected.result_ref
            or getattr(record, "model_input_obligation_set_ref", None)
            != expected.model_input_obligation_set_ref
            or getattr(record, "semantic_successor_ref", None) != expected.semantic_successor_ref
            or record.n4_source_ref != expected.n4_source_ref
            or record.context_job_ref != expected.context_job_ref
            or record.profile_ref != expected.profile_ref
            or record.n4_child_profile_family_ref != expected.child_family_ref
            or record.n4_child_profile_set_ref != expected.child_set_ref
            or record.profile_selection_ref != expected.profile_selection_ref
            or record.candidate_id != expected.candidate_id
            or record.candidate_atom_hash != expected.candidate_atom_hash
            or record.world_model_record_content_hash != expected.world_model_record_content_hash
            or record.job_id != expected.job_id
            or record.run_id != expected.run_id
            or record.source_run_id != expected.source_run_id
        ):
            return refused("mismatch", "generic_n5_execution_cycle_join_mismatch")
        if input_problem is not None:
            return input_problem, None, None
        try:
            try:
                replayed = self._resolve_n5_execution_with_program_graph_input_basis(
                    ref, expected=record
                )
            except (GenerationCycleError, RuntimeDependencyError) as exc:
                if _written_n5_readback_wait_timeout(exc) is None:
                    raise
                # Repeat the complete read-only proof once. Admission,
                # producer work and persistence stay outside this join.
                replayed = self._resolve_n5_execution_with_program_graph_input_basis(
                    ref, expected=record
                )
            verified, blocked_input, resolved_result = replayed
        except FileNotFoundError:
            return refused("unavailable", "generic_n5_execution_dependency_absent")
        except CanonicalProfileRefusalError as exc:
            if exc.code in {
                "canon_profile_raw_manifest_unavailable",
                "canon_profile_typed_manifest_unavailable",
                "canon_profile_payload_unavailable",
            }:
                return refused("unavailable", exc.code)
            return refused("invalid", exc.code)
        except ArtifactUnavailableError:
            return refused("unavailable", "generic_n5_execution_owner_unavailable")
        except ArtifactOwnershipError:
            raise
        except (TimeoutError, ConnectionError, RuntimeDependencyError):
            return refused("unavailable", "generic_n5_execution_backend_unavailable")
        except ArtifactIntegrityError:
            return refused("invalid", "generic_n5_execution_integrity_invalid")
        except _JointSimulationBindingMismatchError as exc:
            return refused("mismatch", exc.code)
        except _JointSimulationInvalidError as exc:
            return refused("invalid", exc.code)
        except GenerationCycleError as exc:
            raise_artifact_read_access_error(exc)
            return refused("not_established", exc.code)
        except _GenericN5VerifiedMismatchError as exc:
            return refused("mismatch", exc.code)
        except (CycleSubstrateContextOwnerError, TypeError, ValueError) as exc:
            raise_artifact_read_access_error(exc)
            # Some old owner failures collapse missing, invalid, and conflicting
            # dependencies. Do not re-label their ambiguous cause as absence.
            return refused("not_established", "generic_n5_execution_replay_not_established")
        if type(verified) not in _N5_TYPED_EXECUTION_TYPES or input_record is None:
            return refused("not_established", "generic_n5_typed_request_not_established")
        if (type(verified) is GenericCycleSimulationN5ExecutionV4) != (blocked_input is not None):
            return refused("not_established", "generic_n5_input_obligation_basis_not_established")
        return (
            GenericN5ExecutionJoinOutcome(
                status="resolved", execution=verified, input_record=input_record
            ),
            blocked_input.basis if blocked_input is not None else None,
            resolved_result,
        )

    @staticmethod
    def _require_n5_execution_source_scope(
        record: GenericCycleSimulationN5ExecutionRecord,
        input_record: GenericCycleSimulationN5InputV1,
    ) -> None:
        if (
            record.n4_source_ref != input_record.n4_source_ref
            or record.context_job_ref != input_record.context_job_ref
            or record.profile_ref != input_record.profile_ref
            or record.n4_child_profile_family_ref != input_record.n4_child_profile_family_ref
            or record.n4_child_profile_set_ref != input_record.n4_child_profile_set_ref
            or (
                record.job_id,
                record.run_id,
                record.source_run_id,
                record.tenant_id,
                record.cell_id,
            )
            != (
                input_record.job_id,
                input_record.run_id,
                input_record.source_run_id,
                input_record.tenant_id,
                input_record.cell_id,
            )
        ):
            raise _GenericN5VerifiedMismatchError(
                "generic_cycle_simulation_n5_source_scope_mismatch"
            )

    def _replay_n5_execution_sources(
        self,
        record: GenericCycleSimulationN5ExecutionRecord,
        input_record: GenericCycleSimulationN5InputV1,
    ) -> tuple[object, object, CycleSubstrateContext, object]:
        """Reopen an execution's actual input without constructing another execution."""
        self._require_n5_execution_source_scope(record, input_record)
        result = self._replay_n5_input_sources(input_record)
        if record.profile_selection_ref != input_record.profile.profile_selection_ref:
            raise _GenericN5VerifiedMismatchError(
                "generic_cycle_simulation_n5_profile_selection_mismatch"
            )
        return result

    def _replay_n5_input_sources(
        self,
        input_record: GenericCycleSimulationN5InputV1,
    ) -> tuple[object, object, CycleSubstrateContext, object]:
        """Reopen the exact N4 candidate, profile context, and N5 builder inputs.

        The caller separately resolves the selected input artifact. This
        common source replay applies before the first execution and when
        reopening an immutable recorded execution; it grants no current use.
        """
        from polisyos.runtime.quality.cycle_substrate import (
            CycleSubstrateContextArtifactOwner,
            cycle_job_design_problem_ref,
        )
        from polisyos.runtime.quality.design_generation import ShadowGeneratedCandidate
        from polisyos.runtime.quality.generation_cycle import JointSimulationPort
        from polisyos.runtime.quality.generation_source import (
            GenerationSourceRepository,
        )

        if input_record.native_world_checkpoint_ref is not None:
            from polisyos.runtime.quality.native_generic_context import (
                replay_native_n5_input_sources,
            )

            return replay_native_n5_input_sources(self, input_record)
        source = GenerationSourceRepository(self._store).load(
            input_record.n4_source_ref,
            run_id=input_record.source_run_id,
            expected_job_id=input_record.job_id,
            expected_run_id=input_record.run_id,
            expected_tenant_id=input_record.tenant_id,
            expected_cell_id=input_record.cell_id,
            context_job_ref=input_record.context_job_ref,
            profile_ref=input_record.profile_ref,
            n4_child_profile_family_ref=input_record.n4_child_profile_family_ref,
        )
        problem = source.problem
        if (
            type(problem) is not DesignProblem
            or source.cycle_index != input_record.cycle_index
            or cycle_job_design_problem_ref(problem) != input_record.design_problem_ref
            or source.cycle_substrate_context is None
        ):
            raise _GenericN5VerifiedMismatchError(
                "generic_cycle_simulation_n5_source_problem_mismatch"
            )
        profile = self.resolve_profile_historical(
            input_record.profile_ref,
            expected_profile=input_record.profile,
            job_id=input_record.job_id,
            run_id=input_record.run_id,
            tenant_id=input_record.tenant_id,
            cell_id=input_record.cell_id,
        )
        context_owner = CycleSubstrateContextArtifactOwner(store=self._store)
        context_record = context_owner.resolve_historical_job_artifact(
            input_record.context_job_ref,
            problem=problem,
            expected_job_id=input_record.job_id,
            expected_run_id=input_record.run_id,
            expected_tenant_id=input_record.tenant_id,
            expected_cell_id=input_record.cell_id,
        )
        source_context = context_record.context
        if (
            source.cycle_substrate_context != source_context
            or source.cycle_substrate_context.content_hash != source_context.content_hash
            or not self.context_matches_profile(source_context, profile, problem)
        ):
            raise _GenericN5VerifiedMismatchError(
                "generic_cycle_simulation_n5_context_source_mismatch"
            )
        expected_context = source_context
        candidates = tuple(
            candidate
            for candidate in source.generation_result.candidates
            if getattr(candidate, "candidate_id", None) == input_record.candidate_id
            and getattr(getattr(candidate, "atom", None), "content_hash", None)
            == input_record.candidate_atom_hash
        )
        if len(candidates) != 1 or type(candidates[0]) is not ShadowGeneratedCandidate:
            raise _GenericN5VerifiedMismatchError(
                "generic_cycle_simulation_n5_candidate_source_mismatch"
            )
        candidate = candidates[0]
        if input_record.child_selection is not None:
            selection = input_record.child_selection
            if (
                selection.problem != problem
                or selection.n4_child_profile_family_ref != input_record.n4_child_profile_family_ref
            ):
                raise _GenericN5VerifiedMismatchError(
                    "generic_cycle_simulation_n5_child_selection_source_mismatch"
                )
            family = self.resolve_child_profile_family_historical(
                input_record.n4_child_profile_family_ref,
                expected_parent_handoff=selection.parent_handoff,
                expected_parent_problem=selection.parent_problem,
            )
            if not any(
                member.profile_id == profile.profile_id
                and member.profile_ref == input_record.profile_ref
                and member.profile_selection_ref == profile.profile_selection_ref
                for member in family.children
            ):
                raise _GenericN5VerifiedMismatchError(
                    "generic_cycle_simulation_n5_child_profile_not_in_family"
                )
        elif profile.profile_selection_kind != "problem":
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_n5_child_selection_missing"
            )
        if profile.profile_selection_kind == "problem":
            expected_selection = cycle_job_profile_selection_ref(problem)
        else:
            selection = input_record.child_selection
            if selection is None:
                raise CycleSubstrateContextOwnerError(
                    "generic_cycle_simulation_n5_child_selection_missing"
                )
            expected_selection = generic_n4_child_profile_selection_ref(
                selection.problem,
                parent_problem_ref=selection.parent_problem_ref,
                source_result_ref=selection.source_result_ref,
                source_atom_refs=selection.source_atom_refs,
                semantic_ref=selection.semantic_ref,
            )
        if (
            profile.profile_selection_ref != expected_selection
            or input_record.profile.profile_selection_ref != expected_selection
        ):
            raise _GenericN5VerifiedMismatchError(
                "generic_cycle_simulation_n5_profile_selection_mismatch"
            )
        self._verify_json_artifact(
            profile.world_model_record_ref,
            expected_kind="runtime.quality.world_model_record",
        )
        world = load_world_model_record(self._store, profile.world_model_record_ref)
        views = world_model_artifact_views(world)
        if (
            world != profile.context_inputs.world_model_record
            or views.substrate_registry_ref is None
            or artifact_ref_identity_key(views.substrate_registry_ref)
            != artifact_ref_identity_key(profile.substrate_registry_ref)
            or not _profile_world_views_match(profile, world)
        ):
            raise _GenericN5VerifiedMismatchError(
                "generic_cycle_simulation_n5_wmr_profile_mismatch"
            )
        self._verify_json_artifact(
            profile.substrate_registry_ref,
            expected_kind="runtime.quality.production_data_substrate_registry",
        )
        registry = load_substrate_registry(self._store, profile.substrate_registry_ref)
        if registry != profile.context_inputs.substrate_registry:
            raise _GenericN5VerifiedMismatchError(
                "generic_cycle_simulation_n5_registry_profile_mismatch"
            )
        for ncm_ref in _profile_ncm_plan_refs(profile):
            self._verify_json_artifact(ncm_ref, expected_kind="ir.ncm_spec")
            self._verify_default_ncm(ncm_ref)

        port = JointSimulationPort(
            cycle_substrate_context=expected_context,
            artifact_store=self._store,
            generic_cycle_simulation_admission_owner=self,
            generic_cycle_simulation_handoff=GenericCycleSimulationContextHandoffV1(
                context=expected_context,
                context_job_ref=input_record.context_job_ref,
                profile=profile,
                profile_ref=input_record.profile_ref,
                job_id=input_record.job_id,
                run_id=input_record.run_id,
                tenant_id=input_record.tenant_id,
                cell_id=input_record.cell_id,
                n4_child_profile_family_ref=input_record.n4_child_profile_family_ref,
            ),
            generic_cycle_simulation_child_selection=input_record.child_selection,
            generic_n4_child_profile_set_ref=input_record.n4_child_profile_set_ref,
        )
        return source, candidate, expected_context, port

    def _read_selected_program_graph(
        self,
        n5: GenericCycleN5ProgramGraphRequestProfileV4,
        world: WorldModelRecord,
    ) -> _SelectedProgramGraph:
        """Reopen one compiler report and compare its selected WMR dependencies."""
        from polisyos.core.artifacts import (
            ensure_ir_artifact_store,
            load_core_json_artifact,
            validate_core_model_json_artifact,
        )
        from polisyos.core.compiler import CompileReport
        from polisyos.core.contracts import ExecPlan, LoweredIR, ProgramGraph
        from polisyos.ir import ModelSpec
        from polisyos.ir.trinity import load_trinity_bundle_artifact

        report_ref = n5.compile_report_ref
        self._verify_json_artifact(report_ref, expected_kind="compiler.compile_report")
        report_manifest = self._store.get_manifest(report_ref)
        report = CompileReport.model_validate(load_core_json_artifact(self._store, report_ref))
        if (
            not report.ok
            or report.schema_version != "1.0"
            or report_manifest.artifact_schema
            != artifacts.SchemaInfo(name="polisyos.core.CompileReport", version="1.0")
        ):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_program_graph_compile_report_invalid"
            )

        graph_ref = report.program_graph_ref
        plan_ref = report.exec_plan_ref
        lowered_ir_ref = report.lowered_ir_ref
        trinity_ref = report.policy_ref
        registry_ref = report.registry_bundle_ref
        if (
            not _is_selected_json_ref(graph_ref, "foundry.program_graph")
            or not _is_selected_json_ref(plan_ref, "foundry.exec_plan")
            or not _is_selected_json_ref(lowered_ir_ref, "foundry.lowered_ir")
            or not _is_selected_json_ref(trinity_ref, "ir.trinity_bundle")
            or not _is_selected_json_ref(registry_ref, "core.registry_bundle")
        ):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_program_graph_compile_dependencies_not_selected"
            )
        for role, ref in (
            ("ir", trinity_ref),
            ("registry_bundle", registry_ref),
            ("program_graph", graph_ref),
            ("exec_plan", plan_ref),
            ("lowered_ir", lowered_ir_ref),
        ):
            _require_program_graph_input(report_manifest, role=role, ref=ref)

        views = world_model_artifact_views(world)
        if (
            world.schema_version != WORLD_MODEL_RECORD_SCHEMA_V2_VERSION
            or sum(
                artifact_ref_identity_key(item) == artifact_ref_identity_key(graph_ref)
                for item in views.program_graph_refs
            )
            != 1
            or artifact_ref_identity_key(views.registry_bundle_ref)
            != artifact_ref_identity_key(registry_ref)
        ):
            raise CycleSubstrateContextOwnerError("generic_cycle_program_graph_wmr_view_mismatch")
        self._verify_json_artifact(registry_ref, expected_kind="core.registry_bundle")

        graph = validate_core_model_json_artifact(ProgramGraph, self._store, graph_ref)
        plan = validate_core_model_json_artifact(ExecPlan, self._store, plan_ref)
        if artifact_ref_identity_key(graph.ir_ref) != artifact_ref_identity_key(
            trinity_ref
        ) or artifact_ref_identity_key(plan.program_ref) != artifact_ref_identity_key(graph_ref):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_program_graph_compiled_pair_mismatch"
            )
        order = {node_id: index for index, node_id in enumerate(plan.order)}
        if (
            len(order) != len(plan.order)
            or set(order) != {node.node_id for node in graph.nodes}
            or any(
                edge.src not in order or edge.dst not in order or order[edge.src] >= order[edge.dst]
                for edge in graph.edges
            )
        ):
            raise CycleSubstrateContextOwnerError("generic_cycle_program_graph_exec_order_mismatch")
        graph_manifest = self._store.get_manifest(graph_ref)
        _require_program_graph_input(graph_manifest, role="ir", ref=trinity_ref)
        _require_program_graph_input(graph_manifest, role="registry_bundle", ref=registry_ref)
        if graph.lowered_ir_ref is None or artifact_ref_identity_key(
            graph.lowered_ir_ref
        ) != artifact_ref_identity_key(lowered_ir_ref):
            raise CycleSubstrateContextOwnerError("generic_cycle_program_graph_lowered_ir_mismatch")
        _require_program_graph_input(graph_manifest, role="lowered_ir", ref=lowered_ir_ref)
        lowered_manifest = self._store.get_manifest(lowered_ir_ref)
        lowered_ir = LoweredIR.model_validate(load_core_json_artifact(self._store, lowered_ir_ref))
        if (
            lowered_manifest.kind != lowered_ir_ref.kind
            or lowered_manifest.media_type != lowered_ir_ref.media_type
            or lowered_manifest.artifact_schema
            != artifacts.SchemaInfo(name="polisyos.foundry.LoweredIR", version="0.2.0")
            or lowered_ir.schema_version != "0.2"
            or artifact_ref_identity_key(lowered_ir.ir_ref)
            != artifact_ref_identity_key(trinity_ref)
        ):
            raise CycleSubstrateContextOwnerError("generic_cycle_program_graph_lowered_ir_invalid")
        _require_program_graph_input(lowered_manifest, role="ir", ref=trinity_ref)
        _require_program_graph_input(lowered_manifest, role="registry_bundle", ref=registry_ref)
        _require_program_graph_input(
            self._store.get_manifest(plan_ref), role="program_graph", ref=graph_ref
        )

        trinity = load_trinity_bundle_artifact(ensure_ir_artifact_store(self._store), trinity_ref)
        constraint_ops = [
            node.op
            for node in graph.nodes
            if node.op is not None and node.op.op_kind == "check_constraints"
        ]
        if (
            trinity.problem_frame.hard_constraints
            or trinity.problem_frame.soft_constraints
            or lowered_ir.constraints
            or lowered_ir.composite_constraints
            or len(constraint_ops) != 1
            or constraint_ops[0].params != {"constraint_ids": []}
            or plan.constraint_mode != lowered_ir.constraint_mode
        ):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_program_graph_constraints_unsupported"
            )
        model_ref = views.model_spec_ref
        self._verify_json_artifact(model_ref, expected_kind="ir.model_spec")
        model = ModelSpec.model_validate(load_core_json_artifact(self._store, model_ref))
        if (
            self._store.get_manifest(model_ref).artifact_schema
            != artifacts.SchemaInfo(
                name="polisyos.ir.model_layer.ModelSpec", version=model.schema_version
            )
            or gy_content_hash(model.model_dump(mode="json"))
            != world.simulation_model_ref.model_spec_hash
            or model.registry_bundle_ref != str(registry_ref.artifact_id)
        ):
            raise CycleSubstrateContextOwnerError("generic_cycle_program_graph_wmr_model_mismatch")
        if not _same_typed_public_value(model, trinity.model_spec):
            self._require_selected_derived_program_graph_model(
                world=world,
                model=model,
                source_model=trinity.model_spec,
                program_ref=graph_ref,
                exec_plan_ref=plan_ref,
                registry_ref=registry_ref,
            )
        return _SelectedProgramGraph(
            compile_report_ref=report_ref,
            registry_bundle_ref=registry_ref,
            graph_ref=graph_ref,
            exec_plan_ref=plan_ref,
            trinity_ref=trinity_ref,
            lowered_ir_ref=lowered_ir_ref,
            graph=graph,
            lowered_ir=lowered_ir,
            trinity=trinity,
        )

    def _require_selected_derived_program_graph_model(
        self,
        *,
        world: WorldModelRecord,
        model: ModelSpec,
        source_model: ModelSpec,
        program_ref: ArtifactRef,
        exec_plan_ref: ArtifactRef,
        registry_ref: ArtifactRef,
    ) -> None:
        """Replay the finite derived-data transition against its complete owner.

        This is immutable subject/transport admission, not current method ABI,
        source rights, calibration transfer, or an authorization to execute.
        Current preparation and every effect fence remain independent.
        """
        from polisyos.core.contracts import (
            load_model_input_obligation_set,
            load_resolved_input_binding_manifest,
        )
        from polisyos.foundry.data_plane import (
            load_input_bindings,
            replay_selected_method_input_facts,
        )
        from polisyos.runtime.quality.data_state_substrate import (
            DERIVED_MODEL_INPUT_CANDIDATE_PROFILE,
            DERIVED_MODEL_INPUT_LIMITATION_CODES,
            DataStateSubstrateError,
            materialize_derived_candidate_model_spec,
        )

        views = world_model_artifact_views(world)
        try:
            expected_model = materialize_derived_candidate_model_spec(
                source_model, views.data_snapshot_ref
            )
        except DataStateSubstrateError as exc:
            raise CycleSubstrateContextOwnerError(exc.code) from exc
        bindings = load_input_bindings(self._store, views.input_bindings_ref)
        manifest_ref = bindings.resolved_binding_manifest_ref
        if bindings.schema_version != "1.4" or manifest_ref is None:
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_program_graph_derived_method_profile_not_established"
            )
        manifest = load_resolved_input_binding_manifest(self._store, manifest_ref)
        selected_set, _ = load_model_input_obligation_set(
            self._store, manifest.model_input_obligation_set_ref
        )
        invocation = selected_set.invocation
        predecessor = load_input_bindings(self._store, invocation.input_bindings_ref)
        expected_joins = (
            (invocation.program_graph_ref, program_ref),
            (invocation.exec_plan_ref, exec_plan_ref),
            (invocation.registry_bundle_ref, registry_ref),
            (predecessor.registry_bundle_ref, registry_ref),
            (bindings.registry_bundle_ref, registry_ref),
            (bindings.data_snapshot_ref, views.data_snapshot_ref),
            (manifest.data_snapshot_ref, views.data_snapshot_ref),
            (bindings.bound_state_snapshot_ref, predecessor.bound_state_snapshot_ref),
            (bindings.bound_state_snapshot_ref, views.bound_state_snapshot_ref),
        )
        if (
            manifest.schema_version != "2.0"
            or not manifest.derivations
            or DERIVED_MODEL_INPUT_CANDIDATE_PROFILE not in world.limitations.transport_limits
            or not set(DERIVED_MODEL_INPUT_LIMITATION_CODES).issubset(
                world.limitations.admissibility_blockers
            )
            or source_model.data_snapshot_ref != str(predecessor.data_snapshot_ref.artifact_id)
            or any(
                artifact_ref_identity_key(actual) != artifact_ref_identity_key(expected)
                for actual, expected in expected_joins
            )
        ):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_program_graph_derived_model_subject_mismatch"
            )
        facts = replay_selected_method_input_facts(
            self._store,
            input_bindings_ref=views.input_bindings_ref,
            expected_invocation=invocation,
        )
        if not _same_typed_public_value(facts.bindings, bindings) or not _same_typed_public_value(
            expected_model, model
        ):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_program_graph_derived_model_transition_mismatch"
            )

    def _require_selected_program_graph_atom(
        self,
        selection: _SelectedProgramGraph,
        atoms: Sequence[InterventionAtomBinding] | None,
    ) -> None:
        """Allow only the actual single intervention compiled into this graph."""
        from polisyos.core.artifacts import load_core_json_artifact
        from polisyos.foundry.methods import resolve_runtime_fidelity
        from polisyos.runtime.quality.intervention_atom_binding import InterventionAtomBinding

        if atoms is None or len(atoms) != 1 or type(atoms[0]) is not InterventionAtomBinding:
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_program_graph_single_n4_atom_required"
            )
        (atom,) = atoms
        policy = selection.trinity.policy_spec
        interventions = tuple(item for item in policy.interventions if item.enabled)
        if len(interventions) != 1:
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_program_graph_n4_intervention_mismatch"
            )
        compiled_intervention = interventions[0]
        candidate_intervention = atom.to_trinity_intervention_spec()
        compiled_without_notes = compiled_intervention.model_copy(update={"notes": []})
        candidate_without_notes = candidate_intervention.model_copy(update={"notes": []})
        context = atom.causal_do_expr.context
        assumptions = context.get("assumptions")
        grounding_note_values = {
            "cg1_certificate": _single_context_value(
                assumptions, "grounding_relation_certificate_id:"
            ),
            "cg1_hash": _single_context_value(assumptions, "grounding_relation_content_hash:"),
            "cg2_certificate": _single_context_value(
                assumptions, "grounding_decision_certificate_id:"
            ),
            "cg2_hash": _single_context_value(assumptions, "grounding_decision_content_hash:"),
            "identified_atom": _single_context_value(assumptions, "identified_cg0_atom:"),
        }
        expected_grounding_notes = [
            f"cg1_certificate:{grounding_note_values['cg1_certificate']}",
            f"cg1_hash:{grounding_note_values['cg1_hash']}",
            f"cg2_certificate:{grounding_note_values['cg2_certificate']}",
            f"cg2_hash:{grounding_note_values['cg2_hash']}",
            f"identified_atom:{grounding_note_values['identified_atom']}",
        ]
        grounding_hashes = (grounding_note_values["cg1_hash"], grounding_note_values["cg2_hash"])
        notes = candidate_intervention.notes
        compiled_notes = compiled_intervention.notes
        grounding_notes_match = (
            all(grounding_note_values.values())
            and len(notes) == len(compiled_notes) + len(expected_grounding_notes)
            and notes[: len(compiled_notes)] == compiled_notes
            and notes[len(compiled_notes) :] == expected_grounding_notes
            and all(re.fullmatch(_HASH_PATTERN, value) for value in grounding_hashes)
            and all(atom.provenance_refs.count(value) == 1 for value in grounding_hashes)
        )
        exact_intervention_match = _same_typed_public_value(
            compiled_intervention, candidate_intervention
        )
        grounded_intervention_match = (
            _same_typed_public_value(compiled_without_notes, candidate_without_notes)
            and grounding_notes_match
        )
        if not exact_intervention_match and not grounded_intervention_match:
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_program_graph_n4_intervention_mismatch"
            )
        (intervention,) = interventions
        if (
            (policy.global_schedule is not None and policy.global_schedule != intervention.schedule)
            or atom.direct_effect_bundle.mechanism_config_overrides
            or atom.direct_effect_bundle.transform_refs
            or atom.direct_effect_bundle.coerce_refs
        ):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_program_graph_n4_execution_override_unsupported"
            )
        if any(
            binding.config_overrides
            for binding in policy.mechanism_bindings
            if intervention.intervention_id in binding.intervention_ids
        ):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_program_graph_n4_execution_override_unsupported"
            )
        nodes = tuple(
            node
            for node in selection.graph.nodes
            if node.op is not None and node.op.op_kind == "apply_mechanism"
        )
        if len(nodes) != 1 or any(
            not (
                node.node_kind == "method"
                or (
                    node.node_kind == "op"
                    and node.op is not None
                    and node.op.op_kind
                    in {
                        "make_mask",
                        "apply_mechanism",
                        "merge_state",
                        "check_constraints",
                    }
                )
            )
            for node in selection.graph.nodes
        ):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_program_graph_n4_node_denominator_unsupported"
            )
        (node,) = nodes
        masks = tuple(
            item
            for item in selection.graph.nodes
            if item.op is not None and item.op.op_kind == "make_mask"
        )
        selector = intervention.target.model_dump(mode="json")
        if (
            node.op is None
            or len(masks) != 1
            or masks[0].node_id != node.op.params.get("mask_id")
            or not any(
                edge.src == masks[0].node_id and edge.dst == node.node_id
                for edge in selection.graph.edges
            )
        ):
            raise CycleSubstrateContextOwnerError("generic_cycle_program_graph_n4_mask_mismatch")
        mask = masks[0].op
        if (
            mask is None
            or mask.params.get("selector") != selector
            or mask.params.get("intervention_ids") != [intervention.intervention_id]
            or mask.params.get("binding_id") != node.op.params.get("binding_id")
        ):
            raise CycleSubstrateContextOwnerError("generic_cycle_program_graph_n4_mask_mismatch")
        params_ref = node.params_ref
        if (
            node.mechanism_type is None
            or node.mechanism_type != atom.direct_effect_bundle.mechanism_id
            or set(node.inputs) != set(atom.read_slots)
            or set(node.outputs) != set(atom.target_world_slots)
            or not _is_selected_json_ref(params_ref, "foundry.lowered_mechanism_payload")
        ):
            raise CycleSubstrateContextOwnerError("generic_cycle_program_graph_n4_node_mismatch")
        if len(selection.lowered_ir.mechanisms) != 1:
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_program_graph_n4_lowering_mismatch"
            )
        (mechanism,) = selection.lowered_ir.mechanisms
        schedule = intervention.schedule.model_dump(mode="json")
        if (
            mechanism.mechanism_id != node.mechanism_type
            or mechanism.binding_id != node.op.params.get("binding_id")
            or mechanism.intervention_ids != [intervention.intervention_id]
            or mechanism.effective_params_ref is None
            or artifact_ref_identity_key(mechanism.effective_params_ref)
            != artifact_ref_identity_key(params_ref)
            or mechanism.target_selector != selector
            or mechanism.effective_schedule != schedule
            or mechanism.priority != intervention.priority
            or mechanism.inputs != node.inputs
            or mechanism.outputs != node.outputs
            or mechanism.selected_fidelity != node.op.params.get("selected_fidelity")
        ):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_program_graph_n4_lowering_mismatch"
            )
        _require_program_graph_input(
            self._store.get_manifest(selection.graph_ref),
            role=f"params:{node.node_id}",
            ref=params_ref,
        )
        params_manifest = self._store.get_manifest(params_ref)
        _require_program_graph_input(params_manifest, role="ir", ref=selection.trinity_ref)
        lowered = load_core_json_artifact(self._store, params_ref)
        if (
            not isinstance(lowered, Mapping)
            or lowered.get("intervention_ids") != [intervention.intervention_id]
            or lowered.get("mechanism_id") != node.mechanism_type
            or lowered.get("binding_id") != node.op.params.get("binding_id")
            or lowered.get("selector") != selector
            or lowered.get("schedule") != schedule
            or lowered.get("priority") != intervention.priority
        ):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_program_graph_n4_lowering_mismatch"
            )
        try:
            fidelity = resolve_runtime_fidelity(
                node.mechanism_type,
                selection.trinity.model_spec.fidelity_level,
                lowered_payload=lowered,
                lowered_payload_schema=params_manifest.artifact_schema,
            )
        except (ValueError, TypeError) as exc:
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_program_graph_n4_lowering_mismatch"
            ) from exc
        if fidelity.value != mechanism.selected_fidelity:
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_program_graph_n4_lowering_mismatch"
            )
        if not _same_typed_public_value(lowered.get("params"), intervention.params):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_program_graph_n4_parameter_mismatch"
            )

    def materialize_source_atoms(
        self,
        *,
        handoff: GenericCycleSimulationContextHandoffV1,
        source_ref: ArtifactRef,
        source_run_id: str,
        candidate_ids: tuple[str, ...],
    ) -> tuple[CandidateScenarioMaterializationV1 | CandidateScenarioNumericMaterializationV1, ...]:
        """Reopen exact N4 members and derive their configured literal state edits.

        This is also the replay oracle for persisted materializations. It never
        evaluates a descriptive expression or substitutes a fixture number.
        The same operation serves a single generic leaf or an explicitly
        authored parent component tuple; source order is supplied explicitly.
        """
        from polisyos.runtime.quality.generation_source import GenerationSourceRepository
        from polisyos.runtime.quality.intervention_substrate import (
            _link_candidate_scenario_intervention,
            materialize_configured_candidate_state_edit,
        )

        if type(handoff) is not GenericCycleSimulationContextHandoffV1:
            raise CycleSubstrateContextOwnerError("generic_component_handoff_untyped")
        profile = handoff.profile
        if not isinstance(profile.n5, GenericCycleN5RequestProfileV3):
            raise CycleSubstrateContextOwnerError("generic_component_rules_not_configured")
        if not candidate_ids or len(candidate_ids) != len(set(candidate_ids)):
            raise CycleSubstrateContextOwnerError("generic_component_candidate_denominator_invalid")
        # This operation establishes immutable derivation, not currentness.
        # Production callers separately resolve their current configured input
        # and live lease; historical readers may own no configured profile set.
        self.resolve_profile_historical(
            handoff.profile_ref,
            expected_profile=profile,
            job_id=handoff.job_id,
            run_id=handoff.run_id,
            tenant_id=handoff.tenant_id,
            cell_id=handoff.cell_id,
        )
        source = GenerationSourceRepository(self._store).load(
            source_ref,
            run_id=source_run_id,
            expected_run_id=handoff.run_id,
            expected_job_id=handoff.job_id,
            expected_tenant_id=handoff.tenant_id,
            expected_cell_id=handoff.cell_id,
            context_job_ref=handoff.context_job_ref,
            profile_ref=handoff.profile_ref,
            n4_child_profile_family_ref=handoff.n4_child_profile_family_ref,
        )
        if source.cycle_substrate_context != handoff.context or not self.context_matches_profile(
            handoff.context, profile, source.problem
        ):
            raise CycleSubstrateContextOwnerError("generic_component_context_binding_mismatch")
        bundle = handoff.context.intervention_substrate
        if bundle is None:
            raise CycleSubstrateContextOwnerError("generic_component_l6_missing")
        by_id = {
            candidate.candidate_id: candidate for candidate in source.generation_result.candidates
        }
        result = []
        for candidate_id in candidate_ids:
            candidate = by_id.get(candidate_id)
            if candidate is None:
                raise CycleSubstrateContextOwnerError("generic_component_candidate_not_in_source")
            rules = tuple(
                rule
                for rule in profile.n5.component_rules
                if rule.operator_kind == candidate.atom.operator_kind.trinity_kind
                and candidate.atom.target_world_slots == (rule.target_world_slot,)
            )
            if len(rules) != 1:
                raise CycleSubstrateContextOwnerError("generic_component_rule_not_unique")
            sources = tuple(
                item
                for item in source.candidate_sources
                if item.candidate_id == candidate_id
                and item.intervention_id == candidate.atom.intervention_id
            )
            if len(sources) != 1:
                raise CycleSubstrateContextOwnerError(
                    "generic_component_source_occurrence_not_unique"
                )
            original_bundle = source.trinity_bundle
            if original_bundle is None:
                raise CycleSubstrateContextOwnerError("generic_component_source_bundle_missing")
            interventions = tuple(
                item
                for item in original_bundle.policy_spec.interventions
                if item.intervention_id == candidate.atom.intervention_id
            )
            if len(interventions) != 1:
                raise CycleSubstrateContextOwnerError("generic_component_intervention_not_unique")
            linked, _ = _link_candidate_scenario_intervention(
                original_bundle,
                intervention_id=candidate.atom.intervention_id,
                candidate_atom=candidate.atom,
                substrate_bundle=bundle,
            )
            result.append(
                materialize_configured_candidate_state_edit(
                    bundle,
                    profile_hash=profile.content_hash,
                    rule=rules[0],
                    candidate=candidate,
                    intervention=interventions[0],
                    linked_intervention=linked,
                    problem=source.problem,
                    context=handoff.context,
                    context_job_ref=str(handoff.context_job_ref.artifact_id),
                    source_handoff_ref=str(source_ref.artifact_id),
                    source_handoff=source,
                )
            )
        return tuple(result)

    def build_engine_plans(
        self,
        *,
        profile: GenericCycleSimulationProfileV1,
        world_record: WorldModelRecord,
        outcome: str,
        variable_map: Mapping[str, str],
        atoms: Sequence[InterventionAtomBinding] | None = None,
    ) -> tuple[EnginePlan, ...]:
        """Reopen the selected compiled graph or full ordered NCM model tuple.

        For a compiled graph, the caller supplies atoms from its reopened N4
        source. The graph profile supports one exact compiled intervention.
        The Horizon consumer still owns binding the actual prestate and running
        the selected engine. NCM profiles retain their ordered alternatives.
        """
        if (
            type(profile) is not GenericCycleSimulationProfileV1
            or type(world_record) is not WorldModelRecord
            or world_record != profile.context_inputs.world_model_record
            or not _profile_world_views_match(profile, world_record)
            or outcome not in profile.n5.baseline_state
            or not isinstance(variable_map, Mapping)
            or not variable_map
            or any(
                not isinstance(key, str)
                or not key.strip()
                or not isinstance(value, str)
                or not value.strip()
                for key, value in variable_map.items()
            )
        ):
            raise CycleSubstrateContextOwnerError("generic_cycle_simulation_n5_plan_basis_mismatch")
        if _is_generic_program_graph_n5_profile(profile.n5):
            selected = self._read_selected_program_graph(profile.n5, world_record)
            self._require_selected_program_graph_atom(selected, atoms)
            state_paths = {slot.slot_id: slot.state_path for slot in world_record.policy_slot_map}
            used_slots = tuple(dict.fromkeys((outcome, *variable_map)))
            if any(slot_id not in state_paths for slot_id in used_slots):
                raise CycleSubstrateContextOwnerError(
                    "generic_cycle_program_graph_wmr_state_path_missing"
                )
            from polisyos.core.contracts import FoundryInputBindingsRef
            from polisyos.foundry.data_plane import load_input_bindings

            views = world_model_artifact_views(world_record)
            bindings = load_input_bindings(self._store, views.input_bindings_ref)
            # A structural 1.0 prestate may still lack method arguments.
            # Default preflight owns the missing-port refusal before N5; only
            # a real selected 1.4 binding becomes a semantic input projection.
            semantic_bindings_ref: FoundryInputBindingsRef | None = None
            if bindings.schema_version == "1.5" or (
                any(node.node_kind == "method" for node in selected.graph.nodes)
                and bindings.schema_version not in {"1.0", "1.4"}
            ):
                raise CycleSubstrateContextOwnerError(
                    "generic_cycle_program_graph_method_profile_not_established"
                )
            if bindings.schema_version == "1.4":
                if (
                    views.input_bindings_ref.manifest_profile_sha256 is None
                    or bindings.resolved_binding_manifest_ref is None
                    or any(
                        artifact_ref_identity_key(getattr(bindings, name))
                        != artifact_ref_identity_key(getattr(views, name))
                        for name in (
                            "data_snapshot_ref",
                            "registry_bundle_ref",
                            "bound_state_snapshot_ref",
                        )
                    )
                ):
                    raise CycleSubstrateContextOwnerError(
                        "generic_cycle_program_graph_selected_method_binding_mismatch"
                    )
                # This transports the WMR's exact selection only. The current
                # invocation preflight still independently admits its meaning,
                # subject, ABI and actual method values before any N5 call.
                semantic_bindings_ref = FoundryInputBindingsRef.model_validate(
                    views.input_bindings_ref.model_dump(mode="python")
                )
            return (
                EnginePlan(
                    engine_kind="program_graph",
                    objective_ref=f"objective://{outcome}",
                    variable_map={slot_id: state_paths[slot_id] for slot_id in used_slots},
                    program_compilation_ref=profile.n5.compile_report_ref,
                    program_graph_ref=selected.graph_ref,
                    exec_plan_ref=selected.exec_plan_ref,
                    **(
                        {"program_semantic_input_bindings_ref": semantic_bindings_ref}
                        if semantic_bindings_ref is not None
                        else {}
                    ),
                ),
            )

        from polisyos.core.artifacts import ensure_ir_artifact_store
        from polisyos.ir import NCMSpecRef, load_ncm_spec_default_view

        merged_variable_map = dict(variable_map)
        profile_variable_map = profile.n5.engine_variable_map
        profile_axes_opted_in = (
            profile.n5.evidence_state is not None
            or profile.n5.comparator_profile is not None
            or bool(profile_variable_map)
        )
        if profile_variable_map:
            world_slots = {slot.slot_id for slot in world_record.policy_slot_map}
            if any(key not in world_slots for key in profile_variable_map):
                raise CycleSubstrateContextOwnerError(
                    "generic_cycle_simulation_n5_plan_basis_mismatch"
                )
            for key, alias in profile_variable_map.items():
                incoming = merged_variable_map.get(key)
                if incoming is not None and incoming != key and incoming != alias:
                    raise CycleSubstrateContextOwnerError(
                        "generic_cycle_simulation_n5_plan_basis_mismatch"
                    )
                merged_variable_map[key] = alias
        if profile_axes_opted_in and len(set(merged_variable_map.values())) != len(
            merged_variable_map
        ):
            raise CycleSubstrateContextOwnerError("generic_cycle_simulation_n5_plan_basis_mismatch")
        plans: list[EnginePlan] = []
        required_variables = set(merged_variable_map.values()) | {
            merged_variable_map.get(outcome, outcome)
        }
        ir_store = ensure_ir_artifact_store(self._store)
        for ref in _profile_ncm_plan_refs(profile):
            self._verify_json_artifact(ref, expected_kind="ir.ncm_spec")
            ncm = load_ncm_spec_default_view(
                ir_store, NCMSpecRef.model_validate(ref.model_dump(mode="python"))
            )
            if (
                isinstance(profile.n5, GenericCycleN5RequestProfileV2) or profile_axes_opted_in
            ) and not (required_variables <= set(ncm.endogenous_vars)):
                raise CycleSubstrateContextOwnerError(
                    "generic_cycle_simulation_n5_plan_estimand_mismatch"
                )
            plans.append(
                EnginePlan(
                    engine_kind=profile.n5.resource,
                    objective_ref=f"objective://{outcome}",
                    eligibility_conditions=("acyclic", "counterfactual_do_worlds"),
                    ncm_spec=ncm,
                    variable_map=dict(merged_variable_map),
                )
            )
        return tuple(plans)

    def _recompute_n5_request(
        self,
        *,
        input_record: GenericCycleSimulationN5InputV1,
        source: object,
        source_candidate: object,
        source_context: CycleSubstrateContext,
        port: object,
    ) -> JointSimulationRequest:
        """Recompute the complete request from the reopened N4 source and profile."""
        from polisyos.runtime.quality.design_generation import ShadowGeneratedCandidate
        from polisyos.runtime.quality.generation_cycle import (
            JointSimulationPort,
            _value_outcome_variable,
        )
        from polisyos.runtime.quality.intervention_atom_binding import (
            InterventionAtomBinding,
        )

        if (
            type(port) is not JointSimulationPort
            or type(source_candidate) is not ShadowGeneratedCandidate
        ):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_n5_request_recompute_inputs_untyped"
            )
        atoms = tuple(getattr(source_candidate, "intervention_atoms", ()) or ())
        if not atoms:
            atoms = (source_candidate.atom,)
        if not atoms or any(type(atom) is not InterventionAtomBinding for atom in atoms):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_n5_request_atoms_untyped"
            )
        if isinstance(input_record.n5, GenericCycleN5RequestProfileV3):
            materializations = self.materialize_source_atoms(
                handoff=port._generic_cycle_simulation_handoff,
                source_ref=input_record.n4_source_ref,
                source_run_id=input_record.source_run_id,
                candidate_ids=(input_record.candidate_id,),
            )
            if materializations != input_record.component_materializations:
                raise _GenericN5VerifiedMismatchError(
                    "generic_cycle_simulation_n5_materialization_replay_mismatch"
                )
            atoms = tuple(item.derived_n5_atom for item in materializations)
        outcome = _value_outcome_variable(source_candidate, source.problem)
        if (
            outcome != input_record.outcome_variable
            or outcome not in input_record.n5.baseline_state
        ):
            raise _GenericN5VerifiedMismatchError(
                "generic_cycle_simulation_n5_request_outcome_mismatch"
            )
        effective_profile = self._effective_input_profile(input_record)
        world_record = port._context_world_model_record(
            candidate=source_candidate, problem=source.problem
        )
        if (
            source_context != port._cycle_substrate_context
            or world_record != effective_profile.context_inputs.world_model_record
        ):
            raise _GenericN5VerifiedMismatchError(
                "generic_cycle_simulation_n5_request_world_model_mismatch"
            )
        variable_map = port._joint_simulation_variable_map(
            atoms=atoms, outcome=outcome, raw_hint=None
        )
        plans = self.build_engine_plans(
            profile=effective_profile,
            world_record=world_record,
            outcome=outcome,
            variable_map=variable_map,
            atoms=atoms,
        )
        expected = JointSimulationRequest(
            world_model_record_ref=world_record.world_model_record_id,
            world_model_record=world_record,
            intervention_atoms=atoms,
            selected_outcomes=(outcome,),
            horizon=input_record.n5.horizon,
            engine_plan=plans,
            baseline_state=dict(input_record.n5.baseline_state),
            evidence_state=(
                dict(input_record.n5.evidence_state)
                if input_record.n5.evidence_state is not None
                else None
            ),
            comparator_refs=input_record.n5.comparator_refs,
            comparator_profile=(
                input_record.n5.comparator_profile.model_copy(deep=True)
                if input_record.n5.comparator_profile is not None
                else None
            ),
            program_graph_comparator_profile=(
                input_record.n5.program_graph_comparator_profile.model_copy(deep=True)
                if type(input_record.n5) is GenericCycleN5PairedProgramGraphRequestProfileV5
                else None
            ),
            budget_ref=input_record.n5.budget_ref,
            seed=input_record.n5.seed,
            replications=input_record.n5.replications,
        )
        return expected

    def _n5_input_write_options(
        self,
        record: GenericCycleSimulationN5InputV1,
    ) -> artifacts.ArtifactWriteOptions:
        inputs = [
            input_ref_from_artifact_ref(record.n4_source_ref, role="n4_generation_source"),
            input_ref_from_artifact_ref(record.context_job_ref, role="cycle_substrate_context_job"),
            input_ref_from_artifact_ref(
                record.profile_ref, role="generic_cycle_simulation_profile"
            ),
        ]
        if record.n4_child_profile_family_ref is not None:
            inputs.append(
                input_ref_from_artifact_ref(
                    record.n4_child_profile_family_ref,
                    role="generic_cycle_simulation_child_profile_family",
                )
            )
        if record.n4_child_profile_set_ref is not None:
            inputs.append(
                input_ref_from_artifact_ref(
                    record.n4_child_profile_set_ref,
                    role="recursive_n4_child_profile_set",
                )
            )
        if record.native_world_checkpoint_ref is not None:
            inputs.extend(
                (
                    input_ref_from_artifact_ref(
                        record.native_world_checkpoint_ref, role="native_world_checkpoint"
                    ),
                    input_ref_from_artifact_ref(
                        record.original_generic_input_ref, role="original_generic_n5_input"
                    ),
                )
            )
        return artifacts.ArtifactWriteOptions(
            kind=_N5_INPUT_KIND,
            media_type="application/json",
            schema=artifacts.SchemaInfo(
                name=record.schema_version,
                version="2.0" if record.native_world_checkpoint_ref is not None else "1.0",
            ),
            producer=artifacts.ProducerInfo(component=__name__, version="1.0"),
            inputs=inputs,
            canon=artifacts.CanonInfo.from_spec(_PROFILE_CANON),
            tenant_context=ArtifactTenantContextInfo(
                tenant_id=record.tenant_id, cell_id=record.cell_id
            ),
            same_input_closure=ArtifactSameInputClosureInfo(
                closure_id=f"generic-cycle-n5:{record.run_id}:{record.job_id}:{record.candidate_id}",
                status="candidate_only",
                run_id=record.run_id,
                job_id=record.job_id,
                tenant_id=record.tenant_id,
                cell_id=record.cell_id,
            ),
        )

    def _n5_execution_write_options(
        self,
        record: GenericCycleSimulationN5ExecutionRecord,
    ) -> artifacts.ArtifactWriteOptions:
        inputs = [
            input_ref_from_artifact_ref(record.input_ref, role="generic_n5_input"),
            input_ref_from_artifact_ref(record.n4_source_ref, role="n4_generation_source"),
            input_ref_from_artifact_ref(record.context_job_ref, role="cycle_substrate_context_job"),
            input_ref_from_artifact_ref(
                record.profile_ref, role="generic_cycle_simulation_profile"
            ),
        ]
        if record.result_ref is not None:
            inputs.insert(
                1,
                input_ref_from_artifact_ref(record.result_ref, role="joint_simulation_result"),
            )
        if (
            type(record) is GenericCycleSimulationN5ExecutionV3
            and record.initial_method_input_purpose is not None
        ):
            selected_method_ref = record.current_method_input_bindings_ref
            if selected_method_ref is None:
                raise ValueError("generic_cycle_simulation_initial_method_selection_invalid")
            inputs.append(
                input_ref_from_artifact_ref(
                    selected_method_ref, role="current_method_input_bindings"
                )
            )
        if type(record) is GenericCycleSimulationN5ExecutionV4:
            inputs.append(
                input_ref_from_artifact_ref(
                    record.model_input_obligation_set_ref,
                    role="model_input_obligation_set",
                )
            )
        if type(record) is GenericCycleSimulationN5ExecutionV5:
            inputs.append(
                input_ref_from_artifact_ref(
                    record.semantic_successor_ref, role="semantic_successor"
                )
            )
        if record.n4_child_profile_family_ref is not None:
            inputs.append(
                input_ref_from_artifact_ref(
                    record.n4_child_profile_family_ref,
                    role="generic_cycle_simulation_child_profile_family",
                )
            )
        if record.n4_child_profile_set_ref is not None:
            inputs.append(
                input_ref_from_artifact_ref(
                    record.n4_child_profile_set_ref,
                    role="recursive_n4_child_profile_set",
                )
            )
        execution_job_id = (
            record.action_job_id
            if type(record) is GenericCycleSimulationN5ExecutionV5
            else record.job_id
        )
        return artifacts.ArtifactWriteOptions(
            kind=_N5_EXECUTION_KIND,
            media_type="application/json",
            schema=artifacts.SchemaInfo(
                name=(
                    _N5_EXECUTION_V5_SCHEMA
                    if type(record) is GenericCycleSimulationN5ExecutionV5
                    else _N5_EXECUTION_V4_SCHEMA
                    if type(record) is GenericCycleSimulationN5ExecutionV4
                    else _N5_EXECUTION_V3_SCHEMA
                    if type(record) is GenericCycleSimulationN5ExecutionV3
                    else _N5_EXECUTION_V2_SCHEMA
                    if type(record) is GenericCycleSimulationN5ExecutionV2
                    else _N5_EXECUTION_SCHEMA
                ),
                version=(
                    "5.0"
                    if type(record) is GenericCycleSimulationN5ExecutionV5
                    else "4.0"
                    if type(record) is GenericCycleSimulationN5ExecutionV4
                    else "3.0"
                    if type(record) is GenericCycleSimulationN5ExecutionV3
                    else "2.0"
                    if type(record) is GenericCycleSimulationN5ExecutionV2
                    else "1.0"
                ),
            ),
            producer=artifacts.ProducerInfo(component=__name__, version="1.0"),
            inputs=inputs,
            canon=artifacts.CanonInfo.from_spec(
                _N5_TYPED_CANON if type(record) in _N5_TYPED_EXECUTION_TYPES else _PROFILE_CANON
            ),
            tenant_context=ArtifactTenantContextInfo(
                tenant_id=record.tenant_id, cell_id=record.cell_id
            ),
            same_input_closure=ArtifactSameInputClosureInfo(
                closure_id=f"generic-cycle-n5-execution:{record.run_id}:{execution_job_id}:{record.candidate_id}",
                status="candidate_only",
                run_id=record.run_id,
                job_id=execution_job_id,
                tenant_id=record.tenant_id,
                cell_id=record.cell_id,
            ),
        )

    @staticmethod
    def _manifest_matches_record(
        manifest: artifacts.ArtifactManifest,
        ref: ArtifactRef,
        expected: artifacts.ArtifactWriteOptions,
    ) -> bool:
        return (
            manifest.artifact_id == ref.artifact_id
            and manifest.kind == expected.kind
            and manifest.media_type == expected.media_type
            and manifest.artifact_schema == expected.schema
            and manifest.producer == expected.producer
            and manifest.inputs == expected.inputs
            and manifest.canon == expected.canon
            and manifest.tenant_context == expected.tenant_context
            and manifest.same_input_closure == expected.same_input_closure
            and manifest.env == expected.env
            and manifest.governance == expected.governance
            and manifest.authority == expected.authority
            and manifest.warnings == (expected.warnings or [])
        )

    def _verify_json_artifact(self, ref: ArtifactRef, *, expected_kind: str) -> None:
        if (
            type(ref) is not ArtifactRef
            or ref.kind != expected_kind
            or ref.media_type != "application/json"
            or not self._store.verify(ref).ok
        ):
            raise ValueError("generic_cycle_simulation_input_integrity_failed")
        manifest = self._store.get_manifest(ref)
        body = self._store.get_bytes(ref)
        if (
            str(manifest.artifact_id) != str(ref.artifact_id)
            or manifest.kind != ref.kind
            or manifest.media_type != ref.media_type
            or "sha256:" + hashlib.sha256(body).hexdigest() != str(ref.artifact_id)
        ):
            raise ValueError("generic_cycle_simulation_input_identity_mismatch")

    def _verify_default_ncm(self, ref: ArtifactRef) -> None:
        """Load only the WMR-default NCM view through the public Core→IR adapter."""
        from polisyos.core.artifacts import ensure_ir_artifact_store
        from polisyos.ir import NCMSpecRef, load_ncm_spec_default_view

        typed = NCMSpecRef.model_validate(ref.model_dump(mode="python"))
        load_ncm_spec_default_view(ensure_ir_artifact_store(self._store), typed)

    def _profile_write_options(
        self,
        *,
        profile: GenericCycleSimulationProfileV1,
        job_id: str,
        run_id: str,
        tenant_id: str,
        cell_id: str,
    ) -> artifacts.ArtifactWriteOptions:
        input_refs = [
            input_ref_from_artifact_ref(profile.world_model_record_ref, role="world_model_record"),
            input_ref_from_artifact_ref(profile.substrate_registry_ref, role="substrate_registry"),
        ]
        if _is_generic_program_graph_n5_profile(profile.n5):
            input_refs.append(
                input_ref_from_artifact_ref(
                    profile.n5.compile_report_ref, role="selected_program_compile_report"
                )
            )
        elif profile.selected_ncm_ref is not None:
            input_refs.append(
                input_ref_from_artifact_ref(profile.selected_ncm_ref, role="selected_ncm")
            )
        if profile.candidate_value_source_request_ref is not None:
            input_refs.append(
                input_ref_from_artifact_ref(
                    profile.candidate_value_source_request_ref,
                    role="candidate_value_source_request",
                )
            )
        if isinstance(profile.n5, GenericCycleN5RequestProfileV2):
            input_refs.extend(
                input_ref_from_artifact_ref(ref, role=f"ncm_plan:{index}")
                for index, ref in enumerate(profile.n5.ncm_plan_refs)
            )
        return artifacts.ArtifactWriteOptions(
            kind=_PROFILE_KIND,
            media_type="application/json",
            schema=artifacts.SchemaInfo(name=_PROFILE_SCHEMA, version=_PROFILE_SCHEMA_VERSION),
            producer=artifacts.ProducerInfo(component=__name__, version="1.0"),
            inputs=input_refs,
            canon=artifacts.CanonInfo.from_spec(_PROFILE_CANON),
            tenant_context=ArtifactTenantContextInfo(tenant_id=tenant_id, cell_id=cell_id),
            same_input_closure=ArtifactSameInputClosureInfo(
                closure_id=f"generic-cycle-simulation:{run_id}:{job_id}:{profile.profile_id}",
                status="candidate_only",
                run_id=run_id,
                job_id=job_id,
                tenant_id=tenant_id,
                cell_id=cell_id,
            ),
        )

    def _child_profile_family_write_options(
        self,
        family: GenericCycleSimulationChildProfileFamilyV1,
    ) -> artifacts.ArtifactWriteOptions:
        inputs = [
            input_ref_from_artifact_ref(
                family.parent_context_job_ref, role="parent_cycle_substrate_context_job"
            ),
            input_ref_from_artifact_ref(
                family.parent_profile_ref,
                role="parent_generic_cycle_simulation_profile",
            ),
        ]
        inputs.extend(
            input_ref_from_artifact_ref(
                member.profile_ref,
                role=f"configured_child_profile:{member.profile_id}",
            )
            for member in family.children
        )
        return artifacts.ArtifactWriteOptions(
            kind=_CHILD_PROFILE_FAMILY_KIND,
            media_type="application/json",
            schema=artifacts.SchemaInfo(
                name=_CHILD_PROFILE_FAMILY_SCHEMA,
                version=_CHILD_PROFILE_FAMILY_SCHEMA_VERSION,
            ),
            producer=artifacts.ProducerInfo(component=__name__, version="1.0"),
            inputs=inputs,
            canon=artifacts.CanonInfo.from_spec(_PROFILE_CANON),
            tenant_context=ArtifactTenantContextInfo(
                tenant_id=family.tenant_id, cell_id=family.cell_id
            ),
            same_input_closure=ArtifactSameInputClosureInfo(
                closure_id=(
                    f"generic-cycle-child-profile-family:{family.run_id}:"
                    f"{family.job_id}:{family.parent_profile_id}"
                ),
                status="candidate_only",
                run_id=family.run_id,
                job_id=family.job_id,
                tenant_id=family.tenant_id,
                cell_id=family.cell_id,
            ),
        )

    def _manifest_matches_child_profile_family(
        self,
        manifest: artifacts.ArtifactManifest,
        ref: ArtifactRef,
        family: GenericCycleSimulationChildProfileFamilyV1,
    ) -> bool:
        expected = self._child_profile_family_write_options(family)
        return (
            manifest.artifact_id == ref.artifact_id
            and manifest.kind == expected.kind
            and manifest.media_type == expected.media_type
            and manifest.artifact_schema == expected.schema
            and manifest.producer == expected.producer
            and manifest.inputs == expected.inputs
            and manifest.canon == expected.canon
            and manifest.tenant_context == expected.tenant_context
            and manifest.same_input_closure == expected.same_input_closure
            and manifest.env == expected.env
            and manifest.governance == expected.governance
            and manifest.authority == expected.authority
            and manifest.warnings == (expected.warnings or [])
            and ref.kind == expected.kind
            and ref.media_type == expected.media_type
        )

    @staticmethod
    def _manifest_matches_profile(
        manifest: artifacts.ArtifactManifest,
        ref: ArtifactRef,
        expected: artifacts.ArtifactWriteOptions,
    ) -> bool:
        """Recompute the complete written profile projection, not marker presence."""
        return (
            manifest.artifact_id == ref.artifact_id
            and manifest.kind == expected.kind
            and manifest.media_type == expected.media_type
            and manifest.artifact_schema == expected.schema
            and manifest.producer == expected.producer
            and manifest.inputs == expected.inputs
            and manifest.canon == expected.canon
            and manifest.tenant_context == expected.tenant_context
            and manifest.same_input_closure == expected.same_input_closure
            and manifest.env == expected.env
            and manifest.governance == expected.governance
            and manifest.authority == expected.authority
            and manifest.warnings == (expected.warnings or [])
            and ref.kind == expected.kind
            and ref.media_type == expected.media_type
        )

    def _persist_profile(
        self,
        *,
        profile: GenericCycleSimulationProfileV1,
        job_id: str,
        run_id: str,
        tenant_id: str,
        cell_id: str,
        verified_nl_job_scope: VerifiedNLJobScope,
    ) -> ArtifactRef:
        self._require_scope(
            job_id=job_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            verified_nl_job_scope=verified_nl_job_scope,
        )
        options = self._profile_write_options(
            profile=profile,
            job_id=job_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        ref = self._store.put_json(
            profile.model_dump(mode="json"),
            options,
            canon_spec=_PROFILE_CANON,
            return_selected_profile=True,
        )
        if ref.manifest_profile_sha256 is None:
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_profile_selected_profile_not_returned"
            )
        self.resolve_profile(
            ref,
            expected_profile=profile,
            job_id=job_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        return ref

    @staticmethod
    def _require_scope(
        *,
        job_id: str,
        run_id: str,
        tenant_id: str,
        cell_id: str,
        verified_nl_job_scope: VerifiedNLJobScope,
    ) -> None:
        if type(verified_nl_job_scope) is not VerifiedNLJobScope or not (
            verified_nl_job_scope._was_issued_by_verified_nl_execution_owner
            and verified_nl_job_scope.intent_band == "simulate_only_attempt"
            and verified_nl_job_scope.canonical_mode == "simulate_only"
            and verified_nl_job_scope.job_id == job_id
            and verified_nl_job_scope.run_id == run_id
            and verified_nl_job_scope.tenant_id == tenant_id
            and verified_nl_job_scope.cell_id == cell_id
        ):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_verified_worker_scope_not_established"
            )
        if not all(
            isinstance(value, str) and value.strip()
            for value in (job_id, run_id, tenant_id, cell_id)
        ):
            raise CycleSubstrateContextOwnerError(
                "generic_cycle_simulation_job_scope_not_established"
            )
