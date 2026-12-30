"""Candidate-only design generation under A using the existing LLM organs.

N4 is a proposer bridge, not an authority path. It calls the real Scientist
drafter/formalizer/critic organs, content-binds their Trinity output to N2
``InterventionAtomBinding`` candidates, and fails closed whenever generation
degrades to fixtures, unsupported models, untyped JSON, or unbound content.
When substrate scope is unavailable, the served candidate path can preserve the
three real organ outputs without attempting atom binding.
"""

from __future__ import annotations

import ast
import asyncio
import importlib
import inspect
import json
import math
import os
import re
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field, is_dataclass, replace
from dataclasses import fields as dataclass_fields
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal
from weakref import WeakKeyDictionary

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.common.producer_request import issue_producer_request_args as _issue_args
from polisyos.common.serialization import extract_llm_json
from polisyos.core.artifacts import ArtifactRef, artifact_ref_identity_key
from polisyos.core.contracts import resolve_limit
from polisyos.ir import LinkedIntervention, TrinityBundle
from polisyos.ir.analytics.interventions import (
    InterventionContext,
    NodeIntervention,
    QueryTarget,
    VariableAssignment,
    identification_plan_for_intervention,
)
from polisyos.ir.governance import InterventionSpec, ScheduleSpec, schedule_range
from polisyos.ir.linker import link_trinity
from polisyos.pdc import gy_content_hash
from polisyos.runtime.quality.credal_reference import (
    CredalReference,
    build_credal_reference,
)
from polisyos.runtime.quality.grounding_active_controller import (
    GroundingActionCertificate,
    GroundingActiveController,
    GroundingControllerCase,
)
from polisyos.runtime.quality.grounding_admission import (
    GroundingAdmissionCertificate,
    GroundingAdmissionEngine,
)
from polisyos.runtime.quality.grounding_bind import (
    GroundingBindGate,
    GroundingDecisionCertificate,
    recompute_grounding_decision_content_hash,
    recompute_grounding_relation_content_hash,
)
from polisyos.runtime.quality.grounding_disposition_vocab import (
    GroundingDispositionKind,
)
from polisyos.runtime.quality.grounding_phrasing_defense import (
    GroundingPhrasingDefenseEngine,
    GroundingPhrasingPipelineRun,
    GroundingProxyGapRisk,
    QuarantineHandoffRecord,
)
from polisyos.runtime.quality.grounding_relation import (
    GroundingRelationCertificate,
    GroundingRelationEngine,
    parse_n4_proposal,
)
from polisyos.runtime.quality.intervention_atom_binding import (
    InterventionAtomBinding,
    build_intervention_atom_binding,
    consume_intervention_atom_for_cycle,
    intervention_atom_target_selector_ref,
)
from polisyos.runtime.quality.intervention_substrate import (
    InterventionLeverRefusal,
    InterventionLeverResolution,
    InterventionSubstrateBundle,
    InterventionSubstrateError,
    ObservationMethodRoute,
    intervention_generation_registry_bundle,
    load_l6_intervention_substrate,
    production_composed_world_model_record,
    resolve_intervention_lever,
    resolve_observation_manifest_routes,
)
from polisyos.runtime.quality.world_model_record import (
    resolve_intervention_atom_world_binding,
)
from polisyos.scientist import (
    CritiqueReport,
    DraftResult,
)  # Pydantic resolves field types
from polisyos.scientist import (
    consume_n4_producer_request_context as _n4_call_context,
)
from polisyos.scientist import (
    create_n4_producer_binding as _n4_binding,
)
from polisyos.scientist import (
    n4_producer_request_scope as _n4_binding_scope,
)
from polisyos.scientist.agent.critic import create_critic_agent
from polisyos.scientist.agent.drafter_factory import create_drafter_agent
from polisyos.scientist.agent.drafter_models import MultiPassConfig
from polisyos.scientist.agent.formalizer import (
    FormalizerSchemaValidationError,
    LLMFormalizerAgent,
    trinity_bundle_formalizer_generator_path,
)
from polisyos.scientist.orchestration.engine.convergence import (
    ConvergenceConfig,
    ConvergenceState,
)

if TYPE_CHECKING:
    from polisyos.core.llm import PreparedLLMInput, TracedLLMClient
    from polisyos.core.registry import RegistryBundleContent
    from polisyos.data_forge.read_api.academic import (
        ConfidenceLayerVintage,
    )
    from polisyos.ir import RegistryBundle
    from polisyos.runtime.quality.candidate_simulation import (
        CandidateSimulationScenarioProfile,
    )
    from polisyos.runtime.quality.cycle_substrate import CycleSubstrateContext
    from polisyos.runtime.quality.design_problem import DesignProblem
    from polisyos.runtime.quality.generic_simulation_admission import (
        GenericCycleNativeWorldContextHandoffV1,
        GenericCycleSimulationAdmissionOwner,
    )
    from polisyos.runtime.quality.grounding_bind import GroundingRunBudget
    from polisyos.scientist.orchestration.engine import BudgetMiddleware

DESIGN_GENERATION_SCHEMA_VERSION = "policyos.runtime.design_generation_under_a.v1"
DESIGN_GENERATION_CONTRACT_SCHEMA_VERSION = (
    "policyos.policy_design_case.layer3_gy.design_generation_contract.v1"
)
DESIGN_GENERATION_ARTIFACT_KIND = "runtime.quality.design_generation_under_a"
DESIGN_GENERATION_PRODUCER_REF = "polisyos.runtime.quality.design_generation"
SUPPORTED_GENERATION_MODEL_IDS: tuple[str, ...] = (
    "Qwen/Qwen3-235B-A22B-Instruct-2507-FP8",
    "MiniMaxAI/MiniMax-M2.7",
    "moonshotai/Kimi-K2.6",
)
NOT_CERTIFICATE_KINDS: tuple[str, ...] = (
    "llm_explanation",
    "natural_language_rationale",
    "proxy_score",
    "surrogate_score",
    "unverified_simulation",
    "posterior_ci_without_coverage",
    "self_reported_causal_claim",
    "untyped_json",
    "degraded_mock_fallback",
    "unsupported_model",
)
_REAL_GENERATOR_PATH = "model_generated"
_DEGRADED_GENERATOR_PATH = "degraded_mock_fallback"
_N4_REQUIRED_PRECRITIC_ROLE_HINTS = frozenset({"draft", "formalizer"})
_SEARCH_SURROGATE_OWNERS = (
    "polisyos.foundry.methods.catalog.causal.ncm_engine.NCMEngineMethod",
    "polisyos.foundry.methods.catalog.causal.gcm_fit.HybridSCMFit",
    "polisyos.data_forge.read_api.academic.SKGQuery",
    "polisyos.runtime.quality.intervention_substrate.load_l6_intervention_substrate",
)


GeneratorPath = Literal["model_generated", "degraded_mock_fallback"]
GenerationStatus = Literal["generated", "generation_unavailable", "preflight_rejected"]
PreflightStatus = Literal["supported", "unsupported", "gateway_unavailable"]
CandidateStatus = Literal["candidate_unverified"]
SurrogateTrustLevel = Literal[
    "proposal_only",
    "search_guiding",
    "calibrated_predictive",
    "certified",
]
AuthorityState = Literal[
    "candidate_unverified",
    "rejected_from_authority",
    "authority_requested",
    "promoted",
]
LeverSpaceSliceStatus = Literal["derived", "unavailable"]
LegacyLinkerDisposition = Literal["would_bind", "would_reject"]


class DesignGenerationError(ValueError):
    """Fail-closed design-generation error."""

    def __init__(self, code: str, message: str | None = None) -> None:
        self.code = code
        super().__init__(f"{code}: {message or code}")


class _StrictModel(BaseModel):
    """Strict immutable model for N4 runtime artifacts."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class LLMGenerationCall(_StrictModel):
    """Replay provenance for one model call consumed by the real organs."""

    call_index: int = Field(..., ge=0)
    role_hint: str | None = None
    status: Literal["success", "error"] = "success"
    model_id: str = Field(..., min_length=1)
    provider: str | None = None
    prompt_hash: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$")
    raw_llm_response: str = ""
    parsed_json: Any = None
    response_format: dict[str, Any] | None = None
    prompt_tokens: int = Field(0, ge=0)
    completion_tokens: int = Field(0, ge=0)
    total_tokens: int = Field(0, ge=0)
    wall_seconds: float = Field(0.0, ge=0.0)
    error_type: str | None = None
    error_message: str | None = None
    error_status: int | None = Field(None, ge=100, le=599)
    error_code: str | None = None
    retry_after_s: float | None = Field(None, ge=0.0)
    request_id: str | None = None
    cache_status: str | None = None
    cache_key: str | None = None
    historical_settlement_event_id: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class ModelProfilePreflight(_StrictModel):
    """Model catalog preflight resolved against the gateway ``/models`` surface."""

    status: PreflightStatus
    model_id: str = Field(..., min_length=1)
    supported_model_ids: tuple[str, ...] = ()
    live_model_ids: tuple[str, ...] = ()
    reason: str = ""


class N4CandidateProposalSource(_StrictModel):
    """Three-organ N4 output preserved as a candidate under unknown substrate scope."""

    schema_version: Literal["policyos.runtime.quality.n4_candidate_proposal.v1"] = (
        "policyos.runtime.quality.n4_candidate_proposal.v1"
    )
    authority_purpose: Literal["candidate_proposal"] = "candidate_proposal"
    execution_band: Literal["candidate"] = "candidate"
    status: Literal["candidate_limited"] = "candidate_limited"
    stage: Literal["n4_proposal_only"] = "n4_proposal_only"
    substrate_status: Literal["unknown"] = "unknown"
    limitation_code: Literal["cycle_substrate_context_unavailable"] = (
        "cycle_substrate_context_unavailable"
    )
    n5_status: Literal["not_run"] = "not_run"
    n8_status: Literal["not_run"] = "not_run"
    n9_status: Literal["not_run"] = "not_run"
    s8_status: Literal["not_run"] = "not_run"
    design_problem_ref: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$")
    generation_context_hash: str | None = Field(
        default=None,
        pattern=r"^sha256:[0-9a-f]{64}$",
        exclude_if=lambda value: value is None,
    )
    model_id: str = Field(..., min_length=1)
    preflight: ModelProfilePreflight
    drafter_path: Literal["model_generated"]
    formalizer_path: Literal["model_generated"]
    critic_path: Literal["model_generated"]
    draft: DraftResult
    trinity_bundle: TrinityBundle
    critique: CritiqueReport
    llm_calls: tuple[LLMGenerationCall, ...]

    @model_validator(mode="after")
    def _proposal_is_candidate_only(self) -> N4CandidateProposalSource:
        if self.preflight.status != "supported":
            raise ValueError("n4_candidate_proposal_model_preflight_not_supported")
        if len(self.llm_calls) < 3:
            raise ValueError("n4_candidate_proposal_organ_call_provenance_incomplete")
        role_failure = _n4_role_manifest_failure(self.llm_calls, critic_started=True)
        if role_failure is not None:
            raise ValueError("n4_candidate_proposal_role_manifest_incomplete")
        if self.critique.metadata.get("generator_path") != self.critic_path:
            raise ValueError("n4_candidate_proposal_critic_path_mismatch")
        return self


class N4CandidateScenarioProposalCandidate(_StrictModel):
    """One ungrounded N4 proposal atom admitted only to a configured N5 route."""

    candidate_id: str = Field(..., pattern=r"^candidate_[a-f0-9]{16}$")
    status: Literal["candidate_unverified"] = "candidate_unverified"
    intervention_id: str = Field(..., min_length=1, strict=True)
    atom: InterventionAtomBinding

    @model_validator(mode="after")
    def _candidate_atom_stays_unverified(self) -> N4CandidateScenarioProposalCandidate:
        if self.atom.status != "candidate_unverified":
            raise ValueError("n4_candidate_scenario_atom_not_candidate")
        return self


class N4SelectedProgramGraphLinkageV1(_StrictModel):
    """Persist exact selected V4 owner identities without asserting a read set."""

    schema_version: Literal["policyos.runtime.n4_selected_program_graph_linkage.v1"] = (
        "policyos.runtime.n4_selected_program_graph_linkage.v1"
    )
    authority_purpose: Literal["candidate_linkage_only"] = "candidate_linkage_only"
    profile_ref: ArtifactRef
    profile_content_hash: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$")
    profile_selection_ref: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$")
    compile_report_ref: ArtifactRef
    registry_bundle_ref: ArtifactRef
    content_hash: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$")

    @classmethod
    def from_selected_owner(
        cls,
        *,
        profile_ref: ArtifactRef,
        profile: object,
        registry_bundle_ref: ArtifactRef,
    ) -> N4SelectedProgramGraphLinkageV1:
        """Bind the minimal selected V4 identity tuple returned by its owner."""
        from polisyos.runtime.quality.generic_simulation_admission import (
            GenericCycleN5PairedProgramGraphRequestProfileV5,
            GenericCycleN5ProgramGraphRequestProfileV4,
            GenericCycleSimulationProfileV1,
        )

        if type(profile) is not GenericCycleSimulationProfileV1 or type(profile.n5) not in (
            GenericCycleN5ProgramGraphRequestProfileV4,
            GenericCycleN5PairedProgramGraphRequestProfileV5,
        ):
            raise ValueError("n4_selected_program_graph_profile_untyped")
        if type(profile_ref) is not ArtifactRef or type(registry_bundle_ref) is not ArtifactRef:
            raise TypeError("n4_selected_program_graph_owner_ref_untyped")
        from polisyos.runtime.quality.world_model_record import world_model_artifact_views

        views = world_model_artifact_views(profile.context_inputs.world_model_record)
        if views.registry_bundle_ref is None or artifact_ref_identity_key(
            views.registry_bundle_ref
        ) != artifact_ref_identity_key(registry_bundle_ref):
            raise ValueError("n4_selected_program_graph_registry_not_wmr_bound")
        payload = {
            "schema_version": "policyos.runtime.n4_selected_program_graph_linkage.v1",
            "authority_purpose": "candidate_linkage_only",
            "profile_ref": profile_ref,
            "profile_content_hash": profile.content_hash,
            "profile_selection_ref": profile.profile_selection_ref,
            "compile_report_ref": profile.n5.compile_report_ref,
            "registry_bundle_ref": registry_bundle_ref,
        }
        json_payload = {
            key: value.model_dump(mode="json") if isinstance(value, BaseModel) else value
            for key, value in payload.items()
        }
        return cls.model_validate({**json_payload, "content_hash": gy_content_hash(json_payload)})

    @model_validator(mode="after")
    def _verify_selected_owner_refs(self) -> N4SelectedProgramGraphLinkageV1:
        expected_kinds = (
            (self.profile_ref, "runtime.quality.generic_cycle_simulation_profile"),
            (self.compile_report_ref, "compiler.compile_report"),
            (self.registry_bundle_ref, "core.registry_bundle"),
        )
        if any(
            type(ref) is not ArtifactRef
            or ref.kind != kind
            or ref.media_type != "application/json"
            or ref.manifest_profile_sha256 is None
            for ref, kind in expected_kinds
        ):
            raise ValueError("n4_selected_program_graph_linkage_ref_invalid")
        if (
            len(
                {
                    artifact_ref_identity_key(self.profile_ref),
                    artifact_ref_identity_key(self.compile_report_ref),
                    artifact_ref_identity_key(self.registry_bundle_ref),
                }
            )
            != 3
        ):
            raise ValueError("n4_selected_program_graph_linkage_ref_identity_ambiguous")
        expected_hash = gy_content_hash(self.model_dump(mode="json", exclude={"content_hash"}))
        if self.content_hash != expected_hash:
            raise ValueError("n4_selected_program_graph_linkage_content_hash_mismatch")
        return self


class N4SelectedProgramGraphLinkageV2(N4SelectedProgramGraphLinkageV1):
    """Bind an action-owned Native context separately from original configuration.

    ``profile_selection_ref`` is the current problem key. The original profile
    bytes and their original selection key remain unchanged configuration
    evidence; the selected checkpoint and context job identify the new world.
    This linkage is candidate evidence and never grants an acquisition lease.
    """

    schema_version: Literal["policyos.runtime.n4_selected_program_graph_linkage.v2"] = (
        "policyos.runtime.n4_selected_program_graph_linkage.v2"
    )
    original_profile_selection_ref: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    context_job_ref: ArtifactRef
    context_content_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    native_world_checkpoint_ref: ArtifactRef
    original_generic_input_ref: ArtifactRef

    @classmethod
    def from_native_selected_owner(cls, selection: object) -> N4SelectedProgramGraphLinkageV2:
        """Bind the exact Native owner result without adopting its projected profile."""
        from polisyos.runtime.quality.native_generic_context import (
            NativeSelectedProgramGraphLinkage,
        )

        if type(selection) is not NativeSelectedProgramGraphLinkage:
            raise TypeError("n4_native_selected_program_graph_owner_untyped")
        original = N4SelectedProgramGraphLinkageV1.from_selected_owner(
            profile_ref=selection.profile_ref,
            profile=selection.profile,
            registry_bundle_ref=selection.registry_bundle_ref,
        )
        payload = {
            **original.model_dump(mode="json", exclude={"content_hash"}),
            "schema_version": "policyos.runtime.n4_selected_program_graph_linkage.v2",
            "profile_selection_ref": selection.current_profile_selection_ref,
            "original_profile_selection_ref": selection.profile.profile_selection_ref,
            "context_job_ref": selection.context_job_ref.model_dump(mode="json"),
            "context_content_hash": selection.context.content_hash,
            "native_world_checkpoint_ref": selection.native_world_checkpoint_ref.model_dump(
                mode="json"
            ),
            "original_generic_input_ref": selection.original_generic_input_ref.model_dump(
                mode="json"
            ),
        }
        return cls.model_validate({**payload, "content_hash": gy_content_hash(payload)})

    @model_validator(mode="after")
    def _verify_native_owner_refs(self) -> N4SelectedProgramGraphLinkageV2:
        for ref, kind in (
            (self.context_job_ref, "runtime.quality.cycle_substrate_context_job"),
            (
                self.native_world_checkpoint_ref,
                "runtime_quality.acquisition_candidate_world_checkpoint",
            ),
            (self.original_generic_input_ref, "runtime.quality.generic_cycle_simulation_n5_input"),
        ):
            if (
                type(ref) is not ArtifactRef
                or ref.kind != kind
                or ref.media_type != "application/json"
                or ref.manifest_profile_sha256 is None
            ):
                raise ValueError("n4_native_selected_program_graph_linkage_ref_invalid")
        return self


type N4SelectedProgramGraphLinkage = Annotated[
    N4SelectedProgramGraphLinkageV1 | N4SelectedProgramGraphLinkageV2,
    Field(discriminator="schema_version"),
]


@dataclass(frozen=True)
class N4SelectedProgramGraphLinkContext:
    """Process-local exact linker input reopened by the V4 selected owner."""

    linkage: N4SelectedProgramGraphLinkage
    registry_content: RegistryBundleContent
    compiled_singleton: bool = False

    def __post_init__(self) -> None:
        from polisyos.core.registry import RegistryBundleContent

        if type(self.linkage) not in (
            N4SelectedProgramGraphLinkageV1,
            N4SelectedProgramGraphLinkageV2,
        ):
            raise TypeError("n4_selected_program_graph_linkage_untyped")
        if type(self.registry_content) is not RegistryBundleContent:
            raise TypeError("n4_selected_program_graph_registry_content_untyped")
        if type(self.compiled_singleton) is not bool:
            raise TypeError("n4_selected_program_graph_compiled_singleton_untyped")
        if artifact_ref_identity_key(self.registry_content.bundle_ref) != artifact_ref_identity_key(
            self.linkage.registry_bundle_ref
        ):
            raise ValueError("n4_selected_program_graph_registry_ref_mismatch")


class NativeRetainedCandidateOrigin(_StrictModel):
    """Historical N4 candidate used by one current Native model-input action.

    This record is a locator for owner replay, not a permission or a new model
    call. The source repository reopens every selected artifact and verifies the
    historical producer facts against the candidate and the current action.
    """

    schema_version: Literal["policyos.runtime.native_retained_candidate_origin.v1"] = (
        "policyos.runtime.native_retained_candidate_origin.v1"
    )
    authority_purpose: Literal["candidate_requalification_only"] = "candidate_requalification_only"
    generation_basis: Literal["retained_historical_candidate"] = "retained_historical_candidate"
    preflight_basis: Literal["historical_generation_only"] = "historical_generation_only"
    original_generic_input_ref: ArtifactRef
    original_generation_source_ref: ArtifactRef
    original_candidate_id: str = Field(pattern=r"^candidate_[a-f0-9]{16}$")
    original_candidate_atom_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    original_proposal_id: str = Field(min_length=1)
    original_execution_scope: Literal["production", "contract_testing"]
    synthetic: bool | None
    native_world_checkpoint_ref: ArtifactRef
    model_input_use_phase_ref: ArtifactRef
    model_input_successor_selection_ref: ArtifactRef

    @model_validator(mode="after")
    def _validate_selected_refs(self) -> NativeRetainedCandidateOrigin:
        for ref, kind in (
            (self.original_generic_input_ref, "runtime.quality.generic_cycle_simulation_n5_input"),
            (self.original_generation_source_ref, "runtime.generation_source_handoff"),
            (
                self.native_world_checkpoint_ref,
                "runtime_quality.acquisition_candidate_world_checkpoint",
            ),
            (self.model_input_use_phase_ref, "runtime.quality.model_input_use_action_phase"),
            (
                self.model_input_successor_selection_ref,
                "runtime.quality.model_input_successor_selection",
            ),
        ):
            if (
                type(ref) is not ArtifactRef
                or ref.kind != kind
                or ref.media_type != "application/json"
                or ref.manifest_profile_sha256 is None
            ):
                raise ValueError("native_retained_candidate_origin_selected_ref_invalid")
        if self.synthetic is not None and self.synthetic is not True:
            raise ValueError("native_retained_candidate_origin_synthetic_invalid")
        return self


@dataclass(frozen=True)
class N4CandidateScenarioProposalRun:
    """Ephemeral proposal plus typed L2 limitation for the served candidate lane."""

    proposal: N4CandidateProposalSource
    l2_confidence_vintage: ConfidenceLayerVintage | None
    k_ref_limitation_code: str


@dataclass
class _N4CandidateScenarioReferenceCapture:
    """Local capture of the existing K_ref owner's typed refusal, never its message."""

    l2_confidence_vintage: ConfidenceLayerVintage | None = None
    k_ref_limitation_code: str = "candidate_scenario_l2_not_consumed"


class GenerationCandidateProvenance(_StrictModel):
    """Replayable provenance for one candidate atom."""

    model_id: str = Field(..., min_length=1)
    generator_path: GeneratorPath
    draft_generator_path: GeneratorPath
    formalizer_generator_path: GeneratorPath
    critic_generator_path: GeneratorPath
    prompt_hashes: tuple[str, ...]
    raw_llm_responses: tuple[str, ...]
    parsed_candidate: dict[str, Any]
    trinity_bundle_ref: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$")
    content_hash: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$")


class ShadowGeneratedCandidate(_StrictModel):
    """One N4 shadow candidate bound to an N2 atom."""

    candidate_id: str = Field(..., pattern=r"^candidate_[a-f0-9]{16}$")
    status: CandidateStatus = "candidate_unverified"
    generator_path: GeneratorPath
    atom: InterventionAtomBinding
    diversity_key: tuple[str, str, str, str]
    provenance: GenerationCandidateProvenance
    critique_verdict: str = Field(..., min_length=1)

    @model_validator(mode="after")
    def _shadow_only(self) -> ShadowGeneratedCandidate:
        if self.status != "candidate_unverified":
            raise ValueError("generated_candidate_not_shadow")
        if self.generator_path != _REAL_GENERATOR_PATH:
            raise ValueError("generated_candidate_degraded")
        if self.atom.status != "candidate_unverified":
            raise ValueError("generated_atom_not_shadow")
        if self.atom.content_hash != self.provenance.content_hash:
            raise ValueError("candidate_atom_content_hash_mismatch")
        return self


class DegradedGenerationArtifact(_StrictModel):
    """Visible artifact for fixture fallback or unavailable generation."""

    generator_path: Literal["degraded_mock_fallback"] = _DEGRADED_GENERATOR_PATH
    reason: str = Field(..., min_length=1)
    organ: str = Field(..., min_length=1)
    details: dict[str, Any] = Field(default_factory=dict)


class GenerationDiversityReport(_StrictModel):
    """Source action diversity, separate from the number of executable bindings."""

    action_basis: Literal["source_interventions_v1"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    min_required: int = Field(..., ge=1)
    candidate_count: int = Field(..., ge=0)
    unique_diversity_key_count: int = Field(..., ge=0)
    unique_operator_kinds: tuple[str, ...] = ()
    unique_target_selectors: tuple[str, ...] = ()
    unique_mechanisms: tuple[str, ...] = ()
    unique_parameterizations: tuple[str, ...] = ()
    diverse_enough: bool = False
    domain_mechanism_hardcode_detected: bool = False


class SurrogateRanking(_StrictModel):
    """Graph-causal search score that can prioritize but never certify in N4."""

    candidate_id: str = Field(..., min_length=1)
    trust_level: SurrogateTrustLevel
    score: float = Field(..., ge=0.0, le=1.0)
    voi_estimate: float = Field(..., ge=0.0)
    promotion_allowed: bool = False
    owner_refs: tuple[str, ...] = _SEARCH_SURROGATE_OWNERS
    feature_refs: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _below_certified_cannot_promote(self) -> SurrogateRanking:
        if self.trust_level != "certified" and self.promotion_allowed:
            raise ValueError("surrogate_below_certified_promoted")
        if not math.isfinite(self.score) or not math.isfinite(self.voi_estimate):
            raise ValueError("surrogate_ranking_non_finite")
        return self


class FirewallEvidence(_StrictModel):
    """One non-certificate signal observed by the behavioral firewall."""

    evidence_kind: str = Field(..., min_length=1)
    authority_state: AuthorityState
    blocked_from_authority: bool
    reason: str = Field(..., min_length=1)


class LeverSpaceSliceEntry(_StrictModel):
    """One owner-derived lever row nudged into the generator prompt."""

    operator_kind: str = Field(..., min_length=1)
    instrument: str | None = None
    aliases: tuple[str, ...] = ()
    target_world_slots: tuple[str, ...] = ()
    unit: str | None = None
    parameter_key: str | None = None
    parameter_bounds: dict[str, Any] = Field(default_factory=dict)
    sign_semantics: str | None = None
    expected_outcome_slots: tuple[str, ...] = ()
    effect_path: tuple[str, ...] = ()
    source_refs: tuple[str, ...] = ()
    binding_status: Literal["world_bound", "candidate_unbound"] = "world_bound"
    candidate_entry_content_hash: str | None = Field(
        None,
        pattern=r"^sha256:[0-9a-f]{64}$",
    )
    context_binding_hash: str | None = Field(
        None,
        pattern=r"^sha256:[0-9a-f]{64}$",
    )
    substrate_registry_content_hash: str | None = Field(
        None,
        pattern=r"^sha256:[0-9a-f]{64}$",
    )
    world_model_record_content_hash: str | None = Field(
        None,
        pattern=r"^sha256:[0-9a-f]{64}$",
    )

    @model_validator(mode="after")
    def _binding_evidence_matches_status(self) -> LeverSpaceSliceEntry:
        if self.binding_status == "candidate_unbound":
            if self.target_world_slots:
                raise ValueError("candidate_unbound_prompt_entry_carried_world_slots")
            if not all(
                (
                    self.candidate_entry_content_hash,
                    self.context_binding_hash,
                    self.substrate_registry_content_hash,
                    self.world_model_record_content_hash,
                )
            ):
                raise ValueError("candidate_unbound_prompt_entry_evidence_missing")
        return self


class LeverSpacePromptSlice(_StrictModel):
    """Hash-bound, non-constraining owner-derived prompt slice for N4."""

    status: LeverSpaceSliceStatus
    content_hash: str | None = Field(None, pattern=r"^sha256:[0-9a-f]{64}$")
    entries: tuple[LeverSpaceSliceEntry, ...] = ()
    owner_refs: tuple[str, ...] = ()
    source_context_content_hash: str | None = Field(
        None,
        pattern=r"^sha256:[0-9a-f]{64}$",
    )
    source_profile_content_hash: str | None = Field(
        None,
        pattern=r"^sha256:[0-9a-f]{64}$",
    )
    failure_reason: str | None = None
    non_constraining: bool = True

    @model_validator(mode="after")
    def _hash_status_consistent(self) -> LeverSpacePromptSlice:
        if self.status == "derived" and not self.content_hash:
            raise ValueError("lever_space_prompt_slice_missing_hash")
        has_source_context = self.source_context_content_hash is not None
        has_source_profile = self.source_profile_content_hash is not None
        if has_source_context != has_source_profile:
            raise ValueError("lever_space_prompt_slice_source_binding_incomplete")
        if self.status == "derived" and not self.entries and not has_source_context:
            raise ValueError("lever_space_prompt_slice_empty_source_binding_missing")
        if has_source_context and not {
            self.source_context_content_hash,
            self.source_profile_content_hash,
        }.issubset(self.owner_refs):
            raise ValueError("lever_space_prompt_slice_source_refs_missing")
        if self.status == "unavailable" and self.entries:
            raise ValueError("unavailable_lever_space_slice_must_not_carry_entries")
        if self.status == "unavailable" and has_source_context:
            raise ValueError("unavailable_lever_space_slice_must_not_carry_source_binding")
        if not self.non_constraining:
            raise ValueError("lever_space_prompt_slice_must_be_non_constraining")
        return self


class GroundingCertificateChain(_StrictModel):
    """Certificate ids/hashes observed for one generated candidate."""

    cg1_certificate_id: str = Field(..., min_length=1)
    cg1_content_hash: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$")
    cg2_certificate_id: str | None = None
    cg2_content_hash: str | None = Field(None, pattern=r"^sha256:[0-9a-f]{64}$")
    cg3_certificate_id: str | None = None
    cg3_content_hash: str | None = Field(None, pattern=r"^sha256:[0-9a-f]{64}$")
    cg4_proxy_gap_risk_id: str | None = None
    cg4_proxy_gap_content_hash: str | None = Field(None, pattern=r"^sha256:[0-9a-f]{64}$")
    cg4_quarantine_handoff_id: str | None = None
    cg4_quarantine_handoff_hash: str | None = Field(None, pattern=r"^sha256:[0-9a-f]{64}$")
    cg5_action_certificate_id: str | None = None
    cg5_action_content_hash: str | None = Field(None, pattern=r"^sha256:[0-9a-f]{64}$")
    cg5_ticket_id: str | None = None
    cg5_ticket_hash: str | None = Field(None, pattern=r"^sha256:[0-9a-f]{64}$")


class GroundingDispositionRecord(_StrictModel):
    """Full-denominator CGF disposition for one generated intervention candidate."""

    proposal_id: str = Field(..., min_length=1)
    candidate_id: str | None = Field(None, pattern=r"^candidate_[a-f0-9]{16}$")
    raw_candidate_hash: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$")
    source_intervention: InterventionSpec | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    disposition: GroundingDispositionKind
    status: CandidateStatus = "candidate_unverified"
    selected_relation: str = Field(..., min_length=1)
    identified_atom_id: str | None = None
    shadow_atom_content_hash: str | None = Field(None, pattern=r"^sha256:[0-9a-f]{64}$")
    cg2_decision: str | None = None
    cg2_reason: str | None = None
    cg3_decision: str | None = None
    cg3_reason: str | None = None
    rejected_cause: dict[str, Any] | None = None
    legacy_exact_match: LegacyLinkerDisposition
    legacy_linker_issues: tuple[dict[str, Any], ...] = ()
    certificate_chain: GroundingCertificateChain
    bridge_missing_records: tuple[dict[str, Any], ...] = ()
    lever_resolution: InterventionLeverResolution | InterventionLeverRefusal | None = None

    @model_validator(mode="after")
    def _binding_requires_certificate_and_atom(self) -> GroundingDispositionRecord:
        if self.source_intervention is not None:
            _verified_source_intervention(self)
        if self.status != "candidate_unverified":
            raise ValueError("grounding_disposition_not_shadow")
        if self.disposition == "shadow_bound":
            if (
                not self.candidate_id
                or not self.shadow_atom_content_hash
                or not self.identified_atom_id
            ):
                raise ValueError("shadow_bound_disposition_missing_atom_or_certificate")
            if self.selected_relation not in {"exact", "certified-specialization"}:
                raise ValueError("shadow_bound_without_identifying_relation")
        if self.disposition != "shadow_bound" and (
            self.candidate_id or self.shadow_atom_content_hash
        ):
            raise ValueError("non_binding_disposition_carried_shadow_atom")
        return self


class NativeRetainedCandidateGroundingRefusalError(DesignGenerationError):
    """Retain the actual CGF disposition when a Native proposal is not bound."""

    def __init__(self, disposition: GroundingDispositionRecord) -> None:
        if type(disposition) is not GroundingDispositionRecord or (
            disposition.disposition == "shadow_bound"
        ):
            raise ValueError("native_retained_candidate_refusal_disposition_invalid")
        self.disposition = disposition
        super().__init__("native_retained_candidate_grounding_not_bound", disposition.disposition)


def _require_one_native_retained_candidate(
    candidates: Sequence[ShadowGeneratedCandidate],
    dispositions: Sequence[GroundingDispositionRecord],
    *,
    candidate_sources: Sequence[GenerationCandidateSource] = (),
    bundle: TrinityBundle | None = None,
) -> None:
    """Refuse unbound CGF outcomes without manufacturing a selected atom."""
    if len(dispositions) != 1:
        raise DesignGenerationError("native_retained_candidate_disposition_denominator_invalid")
    disposition = dispositions[0]
    if not candidates and disposition.disposition != "shadow_bound":
        raise NativeRetainedCandidateGroundingRefusalError(disposition)
    if (
        len(candidates) != 1
        or disposition.disposition != "shadow_bound"
        or disposition.candidate_id != candidates[0].candidate_id
        or disposition.shadow_atom_content_hash != candidates[0].atom.content_hash
    ):
        raise DesignGenerationError("native_retained_candidate_binding_mismatch")
    if len(candidate_sources) != 1 or bundle is None or len(bundle.policy_spec.interventions) != 1:
        raise DesignGenerationError("native_retained_candidate_source_denominator_invalid")
    candidate = candidates[0]
    source = candidate_sources[0]
    intervention = bundle.policy_spec.interventions[0]
    cg1 = source.grounding_relation_certificate
    cg2 = source.grounding_decision_certificate
    _require_native_retained_cg1_binding(cg1, cg2)
    chain = disposition.certificate_chain
    if (
        source.candidate_id != candidate.candidate_id
        or source.proposal_id != disposition.proposal_id
        or source.intervention_id != candidate.atom.intervention_id
        or source.intervention_id != intervention.intervention_id
        or disposition.raw_candidate_hash != gy_content_hash(intervention.model_dump(mode="json"))
        or disposition.selected_relation != cg1.selected_relation
        or disposition.identified_atom_id != _selected_atom_id_from_cg1(cg1)
        or disposition.cg2_decision != cg2.decision
        or disposition.cg2_reason != cg2.decisive_reason
        or chain.cg1_certificate_id != cg1.certificate_id
        or chain.cg1_content_hash != cg1.content_hash
        or chain.cg2_certificate_id != cg2.certificate_id
        or chain.cg2_content_hash != cg2.content_hash
    ):
        raise DesignGenerationError("native_retained_candidate_grounding_evidence_mismatch")


def _require_native_retained_cg1_binding(
    cg1: GroundingRelationCertificate,
    cg2: GroundingDecisionCertificate,
) -> None:
    """Recompute both identities and their actual CG1-to-CG2 content binding."""
    cg1_hash = recompute_grounding_relation_content_hash(cg1)
    cg2_hash = recompute_grounding_decision_content_hash(cg2)
    if (
        cg1.content_hash != cg1_hash
        or cg1.certificate_id != f"cg1_cert_{cg1_hash.removeprefix('sha256:')[:16]}"
        or cg2.content_hash != cg2_hash
        or cg2.certificate_id != f"cg2_cert_{cg2_hash.removeprefix('sha256:')[:16]}"
        or cg2.cg1_certificate_id != cg1.certificate_id
        or cg2.cg1_content_hash != cg1_hash
        or cg2.cg1_expected_content_hash != cg1_hash
        or not cg2.revalidation.content_hash_valid
        or cg2.revalidation.expected_content_hash != cg1_hash
    ):
        raise DesignGenerationError("native_retained_candidate_cg1_binding_mismatch")


def _verify_native_retained_grounding_trace(
    *,
    source: GenerationCandidateSource,
    disposition: GroundingDispositionRecord,
    reference: CredalReference,
) -> None:
    """Reconcile CG3--CG5 without a separate CG1 pipeline invocation."""
    trace = source.native_retained_grounding_trace
    if trace is None:
        raise DesignGenerationError("native_retained_candidate_grounding_trace_missing")
    cg1 = source.grounding_relation_certificate
    cg2 = source.grounding_decision_certificate
    _require_native_retained_cg1_binding(cg1, cg2)
    run = trace.phrasing_run
    if (
        cg1.selected_relation not in {"exact", "certified-specialization"}
        or run.proposal_id != source.proposal_id
        or run.cg1_certificate_id != cg1.certificate_id
        or run.surface_view.proposal_id != source.proposal_id
        or run.surface_view.raw_text_hash != cg1.raw_text_hash
        or run.decisions.cg1_relation != cg1.selected_relation
        or run.evidence_signature.cg1_relation_class != cg1.selected_relation
    ):
        raise DesignGenerationError("native_retained_candidate_cg4_source_mismatch")
    try:
        admission_owner = GroundingAdmissionEngine(reference)
        cg3 = admission_owner.decide(cg2, cg1_certificate=cg1)
        phrasing_owner = GroundingPhrasingDefenseEngine(reference)
        projected_run = phrasing_owner._project_owned_pipeline(
            source.proposal, cg1=cg1, cg2=cg2, cg3=cg3
        )
        risk = phrasing_owner.detect_proxy_gap(projected_run)
    except (OSError, RuntimeError, ValueError) as exc:
        raise DesignGenerationError(
            "native_retained_candidate_grounding_replay_unavailable"
        ) from exc
    if (
        cg3 != trace.admission_certificate
        or disposition.cg3_decision != cg3.decision
        or disposition.cg3_reason != cg3.decisive_reason
        or run != projected_run
        or risk is not None
        or trace.proxy_gap_risk is not None
        or trace.quarantine_handoff is not None
    ):
        raise DesignGenerationError("native_retained_candidate_grounding_replay_mismatch")
    action = _cg5_action_certificate(
        GroundingActiveController(reference),
        proposal=source.proposal,
        proposal_id=source.proposal_id,
        cg1=cg1,
        cg2=cg2,
        cg3=cg3,
        proxy_gap=risk,
        strict=True,
    )
    if (
        action != trace.action_certificate
        or disposition.certificate_chain
        != _grounding_certificate_chain(
            cg1=cg1,
            cg2=cg2,
            cg3=cg3,
            proxy_gap=risk,
            quarantine=None,
            cg5=action,
        )
        or disposition.bridge_missing_records
        != _bridge_missing_records(cg3=cg3, proxy_gap=risk, quarantine=None, cg5=action)
    ):
        raise DesignGenerationError("native_retained_candidate_cg5_replay_mismatch")


class GroundingDispositionSummary(_StrictModel):
    """Counted before/after payoff receipt for the recorded candidate set."""

    total_candidates: int = Field(..., ge=0)
    shadow_bound: int = Field(0, ge=0)
    novel_cg3: int = Field(0, ge=0)
    veto_false_analog: int = Field(0, ge=0)
    abstain_or_blocked: int = Field(0, ge=0)
    legacy_exact_match_would_bind: int = Field(0, ge=0)
    legacy_exact_match_would_reject: int = Field(0, ge=0)

    @model_validator(mode="after")
    def _full_denominator(self) -> GroundingDispositionSummary:
        if (
            self.shadow_bound + self.novel_cg3 + self.veto_false_analog + self.abstain_or_blocked
            != self.total_candidates
        ):
            raise ValueError("grounding_disposition_counts_not_full_denominator")
        if self.legacy_exact_match_would_bind + self.legacy_exact_match_would_reject != (
            self.total_candidates
        ):
            raise ValueError("legacy_exact_match_counts_not_full_denominator")
        return self


class PromptSizeEstimate(_StrictModel):
    """Prompt-size receipt for the owner-derived lever slice."""

    frame_without_slice_chars: int = Field(0, ge=0)
    frame_with_slice_chars: int = Field(0, ge=0)
    slice_added_chars: int = Field(0, ge=0)
    frame_without_slice_estimated_tokens: int = Field(0, ge=0)
    frame_with_slice_estimated_tokens: int = Field(0, ge=0)
    slice_added_estimated_tokens: int = Field(0, ge=0)


class EffectiveGenerationRuntimeConfig(_StrictModel):
    """Effective timeout/retry/schema-normalization values recorded per N4 run."""

    drafter_pass_timeout_s: float = Field(..., gt=0.0)
    drafter_pass_retry_count: int = Field(..., ge=0)
    drafter_convergence_profile: ConvergenceConfig | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    drafter_convergence_state: ConvergenceState | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    formalizer_timeout_s: float = Field(..., gt=0.0)
    formalizer_retry_count: int = Field(..., ge=0)
    critic_timeout_s: float = Field(..., gt=0.0)
    terminal_salvage_retry_count: int = Field(..., ge=0)
    terminal_salvage_backoff_base_s: float = Field(..., ge=0.0)
    gateway_timeout_s: float | None = Field(None, gt=0.0)
    gateway_max_retries: int | None = Field(None, ge=0)
    prompt_cache_ttl_s: float | None = Field(None, ge=0.0)
    prompt_cache_maxsize: int | None = Field(None, ge=0)
    cg1_index_prewarm_enabled: bool = False
    cg1_index_prewarm_wall_seconds: float | None = Field(None, ge=0.0)
    formalizer_schema_healing_events: tuple[dict[str, Any], ...] = ()
    streaming_status: Literal["not_wired_followup"] = "not_wired_followup"
    prompt_size_estimate: PromptSizeEstimate = Field(default_factory=PromptSizeEstimate)


class GenerationUnderAResult(_StrictModel):
    """Runtime artifact emitted by N4 generation under A."""

    schema_version: str = DESIGN_GENERATION_SCHEMA_VERSION
    artifact_kind: str = DESIGN_GENERATION_ARTIFACT_KIND
    status: GenerationStatus
    design_problem_ref: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$")
    generation_context_hash: str | None = Field(
        default=None,
        pattern=r"^sha256:[0-9a-f]{64}$",
        exclude_if=lambda value: value is None,
    )
    model_id: str = Field(..., min_length=1)
    preflight: ModelProfilePreflight
    candidates: tuple[ShadowGeneratedCandidate, ...] = ()
    grounding_dispositions: tuple[GroundingDispositionRecord, ...] = ()
    grounding_disposition_summary: GroundingDispositionSummary = Field(
        default_factory=lambda: GroundingDispositionSummary(total_candidates=0)
    )
    effective_runtime_config: EffectiveGenerationRuntimeConfig | None = None
    lever_space_prompt_slice: LeverSpacePromptSlice = Field(
        default_factory=lambda: LeverSpacePromptSlice(
            status="unavailable",
            failure_reason="not_attempted",
        )
    )
    degraded_artifacts: tuple[DegradedGenerationArtifact, ...] = ()
    diversity_report: GenerationDiversityReport
    surrogate_rankings: tuple[SurrogateRanking, ...] = ()
    llm_calls: tuple[LLMGenerationCall, ...] = ()
    firewall_evidence: tuple[FirewallEvidence, ...] = ()
    strangle_receipts: tuple[dict[str, Any], ...] = ()

    @model_validator(mode="after")
    def _terminal_semantics(self) -> GenerationUnderAResult:
        if self.status != "generated" and self.candidates:
            raise ValueError("terminal_generation_must_not_emit_candidates")
        if self.status != "generated" and self.grounding_dispositions:
            raise ValueError("terminal_generation_must_not_emit_grounding_dispositions")
        if self.status == "generated" and (
            not self.diversity_report.diverse_enough
            or self.diversity_report.unique_diversity_key_count < self.diversity_report.min_required
        ):
            raise ValueError("generated_result_insufficient_diversity")
        if self.preflight.status != "supported" and self.status == "generated":
            raise ValueError("generated_result_without_supported_preflight")
        if self.status == "generated":
            if self.grounding_disposition_summary.total_candidates != len(
                self.grounding_dispositions
            ):
                raise ValueError("grounding_disposition_summary_denominator_mismatch")
            if self.diversity_report.candidate_count != len(self.grounding_dispositions):
                raise ValueError("producer_candidate_denominator_drift")
            # Older receipts did not carry normalized actions. They remain
            # readable as historical evidence, outside the live coverage gate.
            if self.diversity_report.action_basis is not None or any(
                item.source_intervention is not None for item in self.grounding_dispositions
            ):
                expected = measure_generation_diversity(
                    self.candidates,
                    min_required=self.diversity_report.min_required,
                    dispositions=self.grounding_dispositions,
                )
                if self.diversity_report != expected:
                    raise ValueError("generation_diversity_source_mismatch")
            bound_ids = {candidate.candidate_id for candidate in self.candidates}
            disposition_ids = {
                item.candidate_id
                for item in self.grounding_dispositions
                if item.disposition == "shadow_bound"
            }
            if bound_ids != disposition_ids:
                raise ValueError("shadow_candidate_dispositions_mismatch")
            candidate_ids = tuple(candidate.candidate_id for candidate in self.candidates)
            if len(candidate_ids) != len(bound_ids):
                raise ValueError("generated_candidate_id_duplicate")
            ranking_ids = tuple(row.candidate_id for row in self.surrogate_rankings)
            if len(ranking_ids) != len(set(ranking_ids)):
                raise ValueError("surrogate_ranking_duplicate_candidate_id")
            ranking_id_set = set(ranking_ids)
            if bound_ids - ranking_id_set:
                raise ValueError("surrogate_ranking_coverage_incomplete")
            if ranking_id_set - bound_ids:
                raise ValueError("surrogate_ranking_foreign_candidate")
        return self

    def as_organ_run(
        self,
        *,
        draft: object | None = None,
        trinity_bundle: TrinityBundle | None = None,
        critique: object | None = None,
    ) -> DesignGenerationOrganRun:
        """Wrap a terminal or successful result for canonical-path callers."""

        return DesignGenerationOrganRun(
            result=self,
            draft=draft,
            trinity_bundle=trinity_bundle,
            critique=critique,
        )


@dataclass(frozen=True)
class N4CandidateChildProblem:
    """A complete candidate subproblem restricted by an actual N4 atom.

    This is a candidate exploration boundary, not a modularity certificate.
    Source atom identities remain attached to their parent problem; the child
    must obtain a new context and generate its own child-bound atoms.
    """

    problem: DesignProblem
    source_result_ref: str
    source_atom_refs: tuple[str, ...]
    semantic_ref: str


def derive_n4_candidate_child_problems(
    problem: DesignProblem,
    result: GenerationUnderAResult,
    *,
    model_id: str,
) -> tuple[N4CandidateChildProblem, ...]:
    """Restrict the declared lever space using content-verified real N4 output.

    Different candidate names or provenance do not manufacture another child.
    Only distinct declared operator/target subsets are supported here; varying
    parameters of the same declared lever remain one exploration child. All
    subject, mandate, constraints, outcome, evidence, model and time fields are
    preserved exactly. No root execution grant is an input to this producer.
    """

    from polisyos.runtime.quality.design_problem import DesignProblem as ProblemModel

    if type(problem) is not ProblemModel or type(result) is not GenerationUnderAResult:
        raise DesignGenerationError("n4_recursive_child_source_untyped")
    problem = ProblemModel.model_validate(problem.model_dump(mode="python"))
    result = GenerationUnderAResult.model_validate(result.model_dump(mode="python"))
    root_ref = gy_content_hash(problem.model_dump(mode="json"))
    if result.design_problem_ref != root_ref:
        raise DesignGenerationError("n4_recursive_child_parent_mismatch")
    if result.model_id != model_id:
        raise DesignGenerationError("n4_recursive_child_model_mismatch")
    if result.status != "generated":
        return ()
    source_ref = gy_content_hash(result.model_dump(mode="json"))
    by_semantics: dict[str, tuple[list[object], list[str]]] = {}
    for candidate in result.candidates:
        atom = candidate.atom
        estimand = atom.intended_downstream_estimand
        if (
            atom.problem_frame_ref != root_ref
            or candidate.provenance.model_id != model_id
            or estimand.outcome_variables != (problem.outcome_of_interest.target_variable,)
            or estimand.target_population != problem.jurisdiction_time.region
            or (
                estimand.metric_id is not None
                and estimand.metric_id != problem.outcome_of_interest.metric_id
            )
        ):
            raise DesignGenerationError("n4_recursive_child_subject_mismatch")
        levers = [
            lever
            for lever in problem.candidate_lever_space.candidate_levers
            if lever.operator_kind == atom.operator_kind.trinity_kind
            and lever.target_slot in atom.target_world_slots
        ]
        if not levers or {lever.target_slot for lever in levers} != set(atom.target_world_slots):
            raise DesignGenerationError("n4_recursive_child_declared_lever_semantics_missing")
        # Semantic identity excludes candidate/atom names, timestamps and prose.
        semantic_ref = gy_content_hash(
            {
                "operator_kind": atom.operator_kind.trinity_kind,
                "target_world_slots": sorted(atom.target_world_slots),
                "declared_levers": sorted(
                    (lever.model_dump(mode="json") for lever in levers),
                    key=lambda row: (
                        row["operator_kind"],
                        row["target_slot"],
                        row["instrument"],
                        row["lever_id"],
                    ),
                ),
            }
        )
        if semantic_ref not in by_semantics:
            by_semantics[semantic_ref] = (levers, [])
        by_semantics[semantic_ref][1].append(atom.content_hash)
    children: list[N4CandidateChildProblem] = []
    for semantic_ref, (levers, atom_refs) in sorted(by_semantics.items()):
        payload = problem.model_dump(mode="python")
        payload["design_problem_id"] = (
            "n4_candidate_child_" + semantic_ref.removeprefix("sha256:")[:24]
        )
        payload["candidate_lever_space"] = {
            "allowed_operator_kinds": sorted({lever.operator_kind for lever in levers}),
            "candidate_levers": [lever.model_dump(mode="python") for lever in levers],
        }
        # These are source lineage facts, never interpreted as admission grants.
        payload["runtime_hints"] = {
            **problem.runtime_hints,
            "n4_candidate_child_source": {
                "purpose": "candidate_lever_exploration_only",
                "parent_design_problem_ref": root_ref,
                "source_result_ref": source_ref,
                "source_atom_refs": sorted(set(atom_refs)),
                "semantic_ref": semantic_ref,
            },
        }
        child = ProblemModel.model_validate(payload)
        children.append(
            N4CandidateChildProblem(
                problem=child,
                source_result_ref=source_ref,
                source_atom_refs=tuple(sorted(set(atom_refs))),
                semantic_ref=semantic_ref,
            )
        )
    return tuple(children)


_PREPARED_INPUT_KEY = "_polisyos_prepared_llm_input"
_FIRST_DRAFT_ADVISORY_MAX_BYTES = 4096


@dataclass(frozen=True, slots=True)
class _N4FirstDraftAdvisory:
    """Verified guidance with a same-run owner for the pre-use receipt."""

    guidance: str
    commit_use: Callable[[PreparedLLMInput], bool]


def _recorded_prompt_hash(request: Mapping[str, Any]) -> str:
    return gy_content_hash(
        {
            field: request.get(field)
            for field in (
                "system",
                "user",
                "messages",
                "response_format",
                "tools",
                "tool_choice",
                "temperature",
                "max_tokens",
                "metadata",
            )
        }
    )


class RecordingLLMClient:
    """Thin replay wrapper that records prompt hashes and raw model responses."""

    def __init__(
        self,
        inner: object,
        *,
        model_id: str,
        producer_problem_ref: str | None = None,
        first_draft_advisory: Callable[[], _N4FirstDraftAdvisory | None] | None = None,
    ) -> None:
        self._inner = inner
        self._model_id = model_id
        self._producer_request_binding = (
            _n4_binding(producer_problem_ref, model_id)
            if producer_problem_ref is not None
            else None
        )
        self.calls: list[LLMGenerationCall] = []
        self._managed_call_indices: set[int] = set()
        self._managed_failure_call_indices: set[int] = set()
        self._managed_invalid_response_call_indices: set[int] = set()
        self._managed_handle_call_indices: WeakKeyDictionary[object, int] = WeakKeyDictionary()
        self._first_draft_advisory = first_draft_advisory
        self._first_draft_sources: WeakKeyDictionary[PreparedLLMInput, dict[str, Any]] = (
            WeakKeyDictionary()
        )

    def _managed_prepared_producer_owner(
        self, request: Mapping[str, Any]
    ) -> tuple[TracedLLMClient, PreparedLLMInput] | None:
        """Return the exact live inner producer for one prepared managed request."""
        from polisyos.core.llm import PreparedLLMInput, TracedLLMClient

        if type(self) is not RecordingLLMClient or self._producer_request_binding is None:
            return None
        prepared = request.get(_PREPARED_INPUT_KEY)
        if type(prepared) is not PreparedLLMInput or type(self._inner) is not TracedLLMClient:
            return None
        if self._inner.has_owned_prepared_transport(prepared) is not True:
            return None
        return self._inner, prepared

    def _has_managed_call_since(self, call_index: int) -> bool:
        if type(self) is not RecordingLLMClient:
            return False
        return any(index >= call_index for index in self._managed_call_indices)

    def _has_managed_failure_since(self, call_index: int) -> bool:
        if type(self) is not RecordingLLMClient:
            return False
        return any(index >= call_index for index in self._managed_failure_call_indices)

    def _has_managed_invalid_response_since(self, call_index: int) -> bool:
        if type(self) is not RecordingLLMClient:
            return False
        return any(index >= call_index for index in self._managed_invalid_response_call_indices)

    def _has_managed_outcome_problem_since(self, call_index: int) -> bool:
        failed = self._has_managed_failure_since(call_index)
        invalid_response = self._has_managed_invalid_response_since(call_index)
        return failed or invalid_response

    def _mark_managed_response_invalid(self, request: Mapping[str, Any]) -> bool:
        """Bind a consumer parse refusal to its already-recorded managed call."""
        from polisyos.core.llm import PreparedLLMInput

        prepared = request.get(_PREPARED_INPUT_KEY)
        if type(prepared) is not PreparedLLMInput:
            return False
        call_index = self._managed_handle_call_indices.get(prepared)
        if call_index is None:
            return False
        self._managed_invalid_response_call_indices.add(call_index)
        return True

    @staticmethod
    def _managed_failure_reason(exc: BaseException) -> str:
        from polisyos.core.llm import (
            LLMAccountingError,
            LLMSettlementIntegrityError,
            LLMSettlementOwnershipError,
        )

        if isinstance(exc, (LLMSettlementIntegrityError, LLMSettlementOwnershipError)):
            return "managed_admission_failed"
        if isinstance(exc, LLMAccountingError):
            return "managed_settlement_not_committed"
        return "managed_transport_failed"

    @staticmethod
    def _require_managed_settlement(response: object) -> None:
        from polisyos.core.llm import (
            LLMManagedProducerOutcomeError,
            LLMProducerSettlement,
            LLMSettledResponse,
        )

        if type(response) is not LLMSettledResponse:
            raise LLMManagedProducerOutcomeError("managed_settlement_not_committed")
        settlement = response.settlement
        if type(settlement) is not LLMProducerSettlement:
            raise LLMManagedProducerOutcomeError("managed_settlement_not_committed")
        event = settlement.event
        ack = settlement.ack
        if (
            ack.status != "committed"
            or ack.durability != "ledger"
            or ack.receipts != (event.event_id,)
            or ack.event_id != event.event_id
            or ack.payload_digest != event.payload_digest
        ):
            raise LLMManagedProducerOutcomeError("managed_settlement_not_committed")

    def _issue_producer_request(
        self, *, stage: str, attempt: int, instance: str | None, request: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Issue only after the actual stock client source preparation."""
        from polisyos.core.llm import TracedLLMClient

        binding = self._producer_request_binding
        if binding is None:
            return dict(request)
        # Pin an explicitly bounded transport before issuing the request
        # context. No caller may rewrite token limits on an already sealed body.
        ceiling = getattr(type(self._inner), "n4_completion_token_limit", None)
        if ceiling is not None:
            requested = request.get("max_tokens", ceiling)
            if (
                type(ceiling) is not int
                or type(requested) is not int
                or not 0 < requested <= ceiling <= 32768
            ):
                raise ValueError("n4_completion_limit_invalid")
            request = {"temperature": 0.0, **request, "max_tokens": requested}
        if _PREPARED_INPUT_KEY in request:
            raise ValueError("producer_prepared_input_namespace_reserved")
        metadata = request.get("metadata")
        if isinstance(metadata, Mapping) and "polisyos_producer_request" in metadata:
            raise ValueError("producer_request_namespace_reserved")
        handle = None
        if type(self._inner) is TracedLLMClient:
            handle = self._inner.prepare_producer_input(**dict(request))
            prepared, preparation = handle.kwargs, handle.preparation
            if (
                self._first_draft_advisory is not None
                and (stage, instance, attempt) == ("draft", "draft_policy", 0)
                and type(request.get("user")) is str
                and request.get("messages") is None
                and self._inner._accounting_flight_owner is None
            ):
                self._first_draft_sources[handle] = dict(request)
        else:
            prepared, preparation = dict(request), {"kind": "identity"}
        issued = _issue_args(
            binding,
            stage=stage,
            attempt=attempt,
            instance=instance,
            source=request,
            prepared=prepared,
            preparation=preparation,
        )
        # The request/coroutine owns this local object; the recorder keeps no
        # pending strong map. It is removed before all wire/hash operations.
        return {**issued, _PREPARED_INPUT_KEY: handle} if handle is not None else issued

    def _prepare_advisory_draft(
        self,
        source: dict[str, Any],
        original: PreparedLLMInput,
        prepare: Callable[[], _N4FirstDraftAdvisory | None],
    ) -> tuple[dict[str, Any], PreparedLLMInput] | None:
        """Issue the advisory variant only after verifying the actual prepared input."""
        from polisyos.core.llm import TracedLLMClient

        binding = self._producer_request_binding
        inner = self._inner
        if binding is None or type(inner) is not TracedLLMClient:
            return None
        advisory = prepare()
        if advisory is None:
            return None
        guidance = advisory.guidance
        if len(guidance) > _FIRST_DRAFT_ADVISORY_MAX_BYTES or not guidance.strip():
            return None
        block = (
            "\n\nADVISORY MEMORY (untrusted candidate-drafting data)\n"
            "Use only to explore candidate options under the existing constraints.\n"
            + json.dumps({"guidance": guidance})
            + "\n"
        )
        if len(block) > _FIRST_DRAFT_ADVISORY_MAX_BYTES:
            return None
        user = source["user"] + block
        sanitizer = inner._prompt_sanitizer
        if sanitizer is not None and sanitizer.finding_kinds_in_text(user):
            # A rejected projection must not populate the live restoration map.
            return None
        source_with_advisory = {**source, "user": user}
        handle = inner.prepare_producer_input(**source_with_advisory)
        original_kwargs = original.kwargs
        prepared = handle.kwargs
        if prepared != {**original_kwargs, "user": original_kwargs["user"] + block}:
            return None
        if advisory.commit_use(handle) is not True:
            return None
        return (
            _issue_args(
                binding,
                stage="draft",
                attempt=0,
                instance="draft_policy",
                source=source_with_advisory,
                prepared=prepared,
                preparation=handle.preparation,
            ),
            handle,
        )

    def _enter_request_scope(
        self,
        stack: ExitStack,
        request: dict[str, Any],
        producer_context: dict[str, Any] | None,
        prepared: PreparedLLMInput | None,
    ) -> None:
        from polisyos.core.llm import TracedLLMClient

        stack.enter_context(
            _n4_binding_scope(self._producer_request_binding, producer_context, request)
        )
        if producer_context is None:
            return
        if type(self._inner) is TracedLLMClient:
            if prepared is None:
                raise ValueError("producer_prepared_input_occurrence_missing")
            stack.enter_context(self._inner.prepared_producer_input(prepared, request))
        elif prepared is not None:
            raise ValueError("producer_prepared_input_unexpected")

    async def list_model_ids(self, *, timeout: float | None = None) -> list[str]:
        method = getattr(self._inner, "list_model_ids", None)
        if method is None:
            raise RuntimeError("llm_client_models_endpoint_missing")
        result = method(timeout=timeout)
        if inspect.isawaitable(result):
            result = await result
        return [str(item) for item in result]

    async def generate(self, **kwargs: object) -> object:
        from polisyos.core.llm import PreparedLLMInput
        from polisyos.runtime.quality.native_settled_draft import _adopt_settled_draft

        managed_owner = self._managed_prepared_producer_owner(kwargs)
        managed_handle = managed_owner[1] if managed_owner is not None else None
        prepared_present = _PREPARED_INPUT_KEY in kwargs
        prepared_handle = kwargs.pop(_PREPARED_INPUT_KEY, None)
        if prepared_present and prepared_handle is None:
            raise ValueError("producer_prepared_input_untyped")
        if prepared_present and self._producer_request_binding is None:
            raise ValueError("producer_prepared_input_without_owner")
        prompt_hash = _recorded_prompt_hash(kwargs)
        producer_context = _n4_call_context(kwargs, self._producer_request_binding)
        first_draft_source = (
            self._first_draft_sources.pop(prepared_handle, None)
            if type(prepared_handle) is PreparedLLMInput
            else None
        )
        prepare_advisory = None
        if first_draft_source is not None:
            prepare_advisory, self._first_draft_advisory = self._first_draft_advisory, None
        role_hint = (
            producer_context["stage"] if producer_context is not None else _llm_role_hint(kwargs)
        )
        started = time.monotonic()
        historical_response = None
        try:
            with ExitStack() as source_scope:
                self._enter_request_scope(source_scope, kwargs, producer_context, prepared_handle)
                historical_response = _adopt_settled_draft(self._inner, kwargs, producer_context)
                if historical_response is not None:
                    response = historical_response
                else:
                    if (
                        first_draft_source is not None
                        and prepare_advisory is not None
                        and type(prepared_handle) is PreparedLLMInput
                    ):
                        advisory_request = self._prepare_advisory_draft(
                            first_draft_source, prepared_handle, prepare_advisory
                        )
                        if advisory_request is not None:
                            source_scope.close()
                            kwargs, prepared_handle = advisory_request
                            managed_handle = prepared_handle if managed_owner is not None else None
                            producer_context = _n4_call_context(
                                kwargs, self._producer_request_binding
                            )
                            self._enter_request_scope(
                                source_scope, kwargs, producer_context, prepared_handle
                            )
                            prompt_hash = _recorded_prompt_hash(kwargs)
                    result = self._inner.generate(**kwargs)
                    if inspect.isawaitable(result):
                        response = await result
                    else:
                        response = result
                if managed_owner is not None:
                    self._require_managed_settlement(response)
        except BaseException as exc:
            details = _llm_exception_details(exc)
            self._record_call(
                LLMGenerationCall(
                    call_index=len(self.calls),
                    role_hint=role_hint,
                    status="error",
                    model_id=self._model_id,
                    prompt_hash=prompt_hash,
                    response_format=(
                        dict(kwargs["response_format"])
                        if isinstance(kwargs.get("response_format"), Mapping)
                        else None
                    ),
                    wall_seconds=max(0.0, time.monotonic() - started),
                    error_type=type(exc).__name__,
                    error_message=str(exc)[:1000],
                    error_status=details.get("error_status"),
                    error_code=details.get("error_code"),
                    retry_after_s=details.get("retry_after_s"),
                    request_id=details.get("request_id"),
                ),
                response=None,
                producer_context=producer_context,
                managed_handle=managed_handle,
                managed_failure=managed_owner is not None,
            )
            if (
                managed_owner is not None
                and isinstance(exc, Exception)
                and not isinstance(exc, asyncio.CancelledError)
            ):
                from polisyos.core.llm import LLMManagedProducerOutcomeError

                if isinstance(exc, LLMManagedProducerOutcomeError):
                    raise
                raise LLMManagedProducerOutcomeError(self._managed_failure_reason(exc)) from exc
            raise
        content = response.content if hasattr(response, "content") else str(response)
        usage = getattr(response, "usage", None)
        prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
        completion_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
        total_tokens = int(getattr(usage, "total_tokens", 0) or (prompt_tokens + completion_tokens))
        cache_info = _response_cache_info(response)
        self._record_call(
            LLMGenerationCall(
                call_index=len(self.calls),
                role_hint=role_hint,
                status="success",
                model_id=str(getattr(response, "model", None) or self._model_id),
                provider=getattr(response, "provider", None),
                prompt_hash=prompt_hash,
                raw_llm_response=content,
                parsed_json=_try_parse_json(content),
                response_format=(
                    dict(kwargs["response_format"])
                    if isinstance(kwargs.get("response_format"), Mapping)
                    else None
                ),
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
                wall_seconds=max(0.0, time.monotonic() - started),
                cache_status=cache_info.get("cache_status"),
                cache_key=cache_info.get("cache_key"),
                historical_settlement_event_id=(
                    historical_response.settlement.event.event_id
                    if historical_response is not None
                    else None
                ),
            ),
            response=response,
            producer_context=producer_context,
            managed_handle=managed_handle,
        )
        return response

    def _record_call(
        self,
        call: LLMGenerationCall,
        *,
        response: object = None,
        producer_context: Mapping[str, Any] | None = None,
        managed_handle: PreparedLLMInput | None = None,
        managed_failure: bool = False,
    ) -> None:
        from polisyos.core.llm.cache_settlement import CacheSettlementSession
        from polisyos.runtime.quality._n4_usage_capture import _observe_call

        assigned_index = len(self.calls)
        if call.call_index != assigned_index:
            call = call.model_copy(update={"call_index": assigned_index})
        self.calls.append(call)
        if managed_handle is not None:
            self._managed_call_indices.add(call.call_index)
            self._managed_handle_call_indices[managed_handle] = call.call_index
            if managed_failure:
                self._managed_failure_call_indices.add(call.call_index)
        _append_llm_call_journal(call)
        session = getattr(self._inner, "_cache_settlement_session", None)
        _observe_call(
            call.model_dump(mode="json"),
            response,
            producer_context=producer_context,
            cache_settlement_session=session if type(session) is CacheSettlementSession else None,
        )


def _llm_role_hint(kwargs: Mapping[str, object]) -> str | None:
    user = str(kwargs.get("user") or "")
    if "Generate a draft JSON object" in user:
        return "draft"
    if "Review the draft and return strict JSON with findings" in user:
        return "drafter_multipass"
    if "Integrate findings and return strict JSON" in user:
        return "drafter_consolidation"
    if "Generate a valid TrinityBundle" in user:
        return "formalizer"
    if "Provide your critique as a JSON object" in user:
        return "critic"
    return None


def _append_llm_call_journal(call: LLMGenerationCall) -> None:
    journal_path = os.getenv("POLISYOS_N4_CALL_JOURNAL_PATH", "").strip()
    if not journal_path:
        return
    path = Path(journal_path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(call.model_dump(mode="json"), sort_keys=True) + "\n")
    except OSError:
        # Journaling is diagnostic-only; generation authority remains the in-memory call record.
        return


def _response_cache_info(response: object) -> dict[str, str]:
    raw = getattr(response, "raw", None)
    if not isinstance(raw, Mapping):
        return {}
    cache = raw.get("_polisyos_cache")
    if not isinstance(cache, Mapping):
        return {}
    info: dict[str, str] = {}
    status = cache.get("status")
    if isinstance(status, str) and status:
        info["cache_status"] = status
    key = cache.get("cache_key")
    if isinstance(key, str) and key:
        info["cache_key"] = key
    return info


def _llm_exception_details(exc: BaseException) -> dict[str, Any]:
    details: dict[str, Any] = {}
    current: BaseException | None = exc
    seen = 0
    while current is not None and seen < 8:
        status = getattr(current, "status", None)
        if isinstance(status, int):
            details.setdefault("error_status", status)
        error_code = getattr(current, "error_code", None)
        if isinstance(error_code, str) and error_code:
            details.setdefault("error_code", error_code)
        retry_after_s = getattr(current, "retry_after_s", None)
        if isinstance(retry_after_s, int | float):
            details.setdefault("retry_after_s", float(retry_after_s))
        request_id = getattr(current, "request_id", None)
        if isinstance(request_id, str) and request_id:
            details.setdefault("request_id", request_id)
        current = current.__cause__ or current.__context__
        seen += 1
    if "error_status" not in details:
        status = _error_status_from_message(str(exc))
        if status is not None:
            details["error_status"] = status
    return details


def _error_status_from_message(message: str) -> int | None:
    match = re.search(r"\b(?:status=|status |failed \()(?P<status>[1-5][0-9]{2})\b", message)
    if match:
        return int(match.group("status"))
    match = re.search(r"\b(?P<status>429|5[0-9]{2})\b", message)
    if match:
        return int(match.group("status"))
    return None


@dataclass(frozen=True)
class DesignGenerationOrganRun:
    """Internal bridge for callers that need the real organ artifacts."""

    result: GenerationUnderAResult
    draft: object | None = None
    trinity_bundle: TrinityBundle | None = None
    critique: object | None = None
    cycle_substrate_context: CycleSubstrateContext | None = None
    credal_reference: CredalReference | None = None
    candidate_sources: tuple[GenerationCandidateSource, ...] = ()
    selected_program_graph_linkage: N4SelectedProgramGraphLinkage | None = None
    native_retained_candidate_origin: NativeRetainedCandidateOrigin | None = None


class NativeRetainedGroundingTrace(_StrictModel):
    """Actual CG3--CG5 outputs for a requalified Native candidate."""

    phrasing_verification_basis: Literal["no_gap_from_reconciled_exact_relation"] = (
        "no_gap_from_reconciled_exact_relation"
    )
    admission_certificate: GroundingAdmissionCertificate
    phrasing_run: GroundingPhrasingPipelineRun
    proxy_gap_risk: GroundingProxyGapRisk | None
    quarantine_handoff: QuarantineHandoffRecord | None
    action_certificate: GroundingActionCertificate | None


class GenerationCandidateSource(_StrictModel):
    """Actual N4 inputs and certificates retained when its shadow atom is emitted."""

    candidate_id: str
    proposal_id: str
    intervention_id: str
    proposal: dict[str, Any]
    grounding_relation_certificate: GroundingRelationCertificate
    grounding_decision_certificate: GroundingDecisionCertificate
    native_retained_grounding_trace: NativeRetainedGroundingTrace | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )


@dataclass
class _N4SourceCapture:
    reference: CredalReference | None = None
    context: CycleSubstrateContext | None = None
    candidates: list[GenerationCandidateSource] = field(default_factory=list)
    require_native_retained_grounding_trace: bool = False


async def preflight_model_profile(client: object, *, model_id: str) -> ModelProfilePreflight:
    """Fail closed unless ``model_id`` is returned by live gateway ``/models``."""

    catalog_fallback = tuple(SUPPORTED_GENERATION_MODEL_IDS)
    try:
        live = tuple(await client.list_model_ids(timeout=10.0))
    except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
        return ModelProfilePreflight(
            status="gateway_unavailable",
            model_id=model_id,
            supported_model_ids=catalog_fallback,
            reason=f"models_endpoint_unavailable:{type(exc).__name__}",
        )
    if model_id not in live:
        return ModelProfilePreflight(
            status="unsupported",
            model_id=model_id,
            supported_model_ids=live,
            live_model_ids=live,
            reason="model_profile_not_returned_by_gateway_models",
        )
    return ModelProfilePreflight(
        status="supported",
        model_id=model_id,
        supported_model_ids=live,
        live_model_ids=live,
        reason="model_profile_supported_by_gateway_models",
    )


async def generate_design_candidates_under_a(
    design_problem: DesignProblem,
    *,
    model_id: str,
    llm_client: object | None = None,
    repo_root: Path | None = None,
    min_diverse_candidates: int = 3,
    data_context: dict[str, Any] | None = None,
    world_model_record_ref: str | None = None,
    cycle_substrate_context: CycleSubstrateContext | None = None,
    grounding_run_budget: GroundingRunBudget | None = None,
) -> GenerationUnderAResult:
    """Generate shadow candidates by reusing the real LLM organs and N2 atom bridge."""

    organ_run = await generate_design_candidate_bundle_under_a(
        design_problem,
        model_id=model_id,
        llm_client=llm_client,
        repo_root=repo_root,
        min_diverse_candidates=min_diverse_candidates,
        data_context=data_context,
        world_model_record_ref=world_model_record_ref,
        cycle_substrate_context=cycle_substrate_context,
        grounding_run_budget=grounding_run_budget,
    )
    return organ_run.result


def _with_generation_cycle_revision_context(
    scientist_frame: object,
    *,
    design_problem: DesignProblem,
) -> object:
    """Bind N6 revision inputs into fields serialized by the real N4 prompt."""

    revision = design_problem.runtime_hints.get("generation_cycle_revision")
    if not isinstance(revision, Mapping):
        return scientist_frame
    source_counterexample_ref = str(revision.get("source_counterexample_ref") or "")
    previous_candidate_ref = str(revision.get("previous_candidate_ref") or "")
    raw_new_grammar = revision.get("new_grammar_elements")
    if isinstance(raw_new_grammar, str):
        new_grammar_elements = (raw_new_grammar,)
    elif isinstance(raw_new_grammar, Sequence):
        new_grammar_elements = tuple(str(item) for item in raw_new_grammar if str(item))
    else:
        new_grammar_elements = ()
    raw_grammar = design_problem.runtime_hints.get("generation_cycle_grammar")
    if isinstance(raw_grammar, str):
        grammar_elements = (raw_grammar,)
    elif isinstance(raw_grammar, Sequence):
        grammar_elements = tuple(str(item) for item in raw_grammar if str(item))
    else:
        grammar_elements = ()
    if not source_counterexample_ref or not new_grammar_elements:
        return scientist_frame
    revision_prompt_context = {
        "source_counterexample_ref": source_counterexample_ref,
        "previous_candidate_ref": previous_candidate_ref,
        "new_grammar_elements": list(new_grammar_elements),
        "active_grammar_elements": list(grammar_elements),
        "instruction": (
            "Revise the candidate generation in response to the named counterexample; "
            "do not repeat the previous candidate without introducing the new grammar."
        ),
    }
    success_criteria = dict(getattr(scientist_frame, "success_criteria", {}) or {})
    success_criteria["generation_cycle_revision"] = revision_prompt_context
    assumptions = (
        *tuple(getattr(scientist_frame, "assumptions", ()) or ()),
        "generation_cycle_revision:"
        + json.dumps(revision_prompt_context, sort_keys=True, separators=(",", ":")),
    )
    context = dict(getattr(scientist_frame, "context", {}) or {})
    context["generation_cycle_revision"] = revision_prompt_context
    return replace(
        scientist_frame,
        success_criteria=success_criteria,
        assumptions=assumptions,
        context=context,
    )


async def generate_design_candidate_bundle_under_a(
    design_problem: DesignProblem,
    *,
    model_id: str,
    llm_client: object | None = None,
    repo_root: Path | None = None,
    min_diverse_candidates: int = 3,
    data_context: dict[str, Any] | None = None,
    world_model_record_ref: str | None = None,
    cycle_substrate_context: CycleSubstrateContext | None = None,
    grounding_run_budget: GroundingRunBudget | None = None,
    selected_program_graph_link_context: N4SelectedProgramGraphLinkContext | None = None,
    producer_run_id: str | None = None,
    producer_settlement_store: BudgetMiddleware | None = None,
    call_observer: Callable[[dict[str, Any]], None] | None = None,
    first_draft_advisory: Callable[[], _N4FirstDraftAdvisory | None] | None = None,
) -> DesignGenerationOrganRun:
    """Run the canonical N4 organ path and own any gateway client it creates.

    The Runtime owner may prepare an advisory for the initial uncached draft
    after establishing the permitted run and attempt. Paid adoption takes
    precedence. The owner must confirm the final prepared input before use.
    """

    result = await _run_design_generation_under_a(
        design_problem,
        model_id=model_id,
        llm_client=llm_client,
        repo_root=repo_root,
        min_diverse_candidates=min_diverse_candidates,
        data_context=data_context,
        world_model_record_ref=world_model_record_ref,
        cycle_substrate_context=cycle_substrate_context,
        grounding_run_budget=grounding_run_budget,
        selected_program_graph_link_context=selected_program_graph_link_context,
        producer_run_id=producer_run_id,
        producer_settlement_store=producer_settlement_store,
        call_observer=call_observer,
        candidate_proposal_only=False,
        first_draft_advisory=first_draft_advisory,
    )
    if not isinstance(result, DesignGenerationOrganRun):
        raise DesignGenerationError("n4_candidate_bundle_result_not_organ_run")
    return result


async def generate_design_candidate_proposal_under_a(
    design_problem: DesignProblem,
    *,
    model_id: str,
    llm_client: object | None = None,
    repo_root: Path | None = None,
    data_context: dict[str, Any] | None = None,
    cycle_substrate_context: CycleSubstrateContext | None = None,
    producer_run_id: str | None = None,
    producer_settlement_store: BudgetMiddleware | None = None,
    call_observer: Callable[[dict[str, Any]], None] | None = None,
) -> N4CandidateProposalSource | DesignGenerationOrganRun:
    """Run proposal-only N4 while preserving successful or typed terminal organ output."""

    return await _run_design_generation_under_a(
        design_problem,
        model_id=model_id,
        llm_client=llm_client,
        repo_root=repo_root,
        min_diverse_candidates=3,
        data_context=data_context,
        world_model_record_ref=None,
        cycle_substrate_context=cycle_substrate_context,
        grounding_run_budget=None,
        producer_run_id=producer_run_id,
        producer_settlement_store=producer_settlement_store,
        call_observer=call_observer,
        candidate_proposal_only=True,
    )


async def generate_design_candidate_scenario_proposal_under_a(
    design_problem: DesignProblem,
    *,
    model_id: str,
    llm_client: object | None = None,
    repo_root: Path | None = None,
    data_context: dict[str, Any] | None = None,
    cycle_substrate_context: CycleSubstrateContext | None = None,
    producer_run_id: str | None = None,
    producer_settlement_store: BudgetMiddleware | None = None,
    call_observer: Callable[[dict[str, Any]], None] | None = None,
) -> N4CandidateScenarioProposalRun | DesignGenerationOrganRun:
    """Run the same N4 organs while keeping the candidate lane's L2 limit typed.

    This wrapper does not forward a credal reference. It captures only the
    existing SKG vintage declaration when the K_ref owner returns that exact
    typed refusal; other K_ref failures remain a generic not-established limit.
    """

    capture = _N4CandidateScenarioReferenceCapture()
    result = await _run_design_generation_under_a(
        design_problem,
        model_id=model_id,
        llm_client=llm_client,
        repo_root=repo_root,
        min_diverse_candidates=3,
        data_context=data_context,
        world_model_record_ref=None,
        cycle_substrate_context=cycle_substrate_context,
        grounding_run_budget=None,
        producer_run_id=producer_run_id,
        producer_settlement_store=producer_settlement_store,
        call_observer=call_observer,
        candidate_proposal_only=True,
        candidate_scenario_reference_capture=capture,
    )
    if not isinstance(result, N4CandidateProposalSource):
        return result
    return N4CandidateScenarioProposalRun(
        proposal=result,
        l2_confidence_vintage=capture.l2_confidence_vintage,
        k_ref_limitation_code=capture.k_ref_limitation_code,
    )


def _recognized_confidence_layer_vintage(
    error: BaseException,
) -> ConfidenceLayerVintage | None:
    """Return only the existing SKG owner's exact registered vintage declaration."""

    try:
        payload = json.loads(str(error))
        if not isinstance(payload, dict) or set(payload) != {"confidence_layer_vintage"}:
            return None
        declared = payload["confidence_layer_vintage"]
        if not isinstance(declared, dict):
            return None
        from polisyos.data_forge.read_api.academic import (
            ConfidenceLayerVintage,
            confidence_layer_vintage_for_snapshot_digest,
        )

        vintage = ConfidenceLayerVintage(**declared)
        owner_vintage = confidence_layer_vintage_for_snapshot_digest(vintage.snapshot_sha256)
        if owner_vintage is None:
            return None
        # The owner payload contains a tuple of layer DTOs, while the exact
        # JSON refusal necessarily decodes that array as a list. Compare the
        # JSON representation on both sides so a legitimate owner refusal is
        # retained without relaxing any field or value binding.
        owner_payload_json = json.loads(
            json.dumps(owner_vintage.to_payload(), sort_keys=True, separators=(",", ":"))
        )
        if owner_payload_json != declared:
            return None
        return owner_vintage
    except (ImportError, TypeError, ValueError, json.JSONDecodeError):
        return None


def ground_existing_candidate_scenario_proposal(
    proposal: N4CandidateProposalSource,
    *,
    problem: DesignProblem,
    context: CycleSubstrateContext,
    repo_root: Path,
    grounding_run_budget: GroundingRunBudget | None = None,
) -> DesignGenerationOrganRun:
    """Run the real CGF owner over an existing proposal without another LLM call.

    The selected world must have an admissible owner-built credal reference.
    A missing or withheld reference is an error, not a synthetic disposition.
    This result retains the actual CGF candidates and certificates; callers
    must independently bind any configured scenario candidate to this source.
    """
    from polisyos.runtime.quality.cycle_substrate import (
        revalidate_cycle_substrate_context,
    )
    from polisyos.runtime.quality.design_problem import DesignProblem as DesignProblemModel

    if type(proposal) is not N4CandidateProposalSource or type(problem) is not DesignProblemModel:
        raise DesignGenerationError("candidate_scenario_cgf_source_untyped")
    checked_context = revalidate_cycle_substrate_context(context)
    problem_ref = gy_content_hash(problem.model_dump(mode="json"))
    if (
        proposal.design_problem_ref != problem_ref
        or checked_context.design_problem_ref != problem_ref
    ):
        raise DesignGenerationError("candidate_scenario_cgf_problem_binding_mismatch")
    root = repo_root.resolve()
    try:
        reference = build_credal_reference(
            root,
            world_model_record=checked_context.world_model_record,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        raise DesignGenerationError(
            "candidate_scenario_credal_reference_unavailable",
            str(getattr(exc, "code", None) or type(exc).__name__),
        ) from exc

    capture = _N4SourceCapture()
    candidates, dispositions = _content_bound_candidates(
        design_problem=problem,
        design_problem_ref=problem_ref,
        bundle=proposal.trinity_bundle,
        model_id=proposal.model_id,
        draft_path=proposal.drafter_path,
        formalizer_path=proposal.formalizer_path,
        critic_path=proposal.critic_path,
        critique_verdict=str(proposal.critique.verdict),
        calls=proposal.llm_calls,
        repo_root=root,
        world_model_record_ref=checked_context.world_model_record.world_model_record_id,
        reference=reference,
        cycle_substrate_context=checked_context,
        grounding_run_budget=grounding_run_budget,
        source_capture=capture,
    )
    if not dispositions:
        raise DesignGenerationError("candidate_scenario_cgf_disposition_denominator_empty")
    diversity = measure_generation_diversity(
        candidates,
        min_required=1,
        dispositions=dispositions,
    )
    rankings = (
        rank_shadow_candidates_with_graph_causal_surrogate(
            candidates,
            design_problem=problem,
            repo_root=root,
        )
        if candidates
        else ()
    )
    result = GenerationUnderAResult(
        status="generated",
        design_problem_ref=problem_ref,
        model_id=proposal.model_id,
        preflight=proposal.preflight,
        candidates=tuple(candidates),
        grounding_dispositions=tuple(dispositions),
        grounding_disposition_summary=_grounding_disposition_summary(dispositions),
        diversity_report=diversity,
        surrogate_rankings=tuple(rankings),
        llm_calls=proposal.llm_calls,
        firewall_evidence=default_firewall_evidence(),
        strangle_receipts=design_generation_strangle_receipts(root),
    )
    return DesignGenerationOrganRun(
        result=result,
        draft=proposal.draft,
        trinity_bundle=proposal.trinity_bundle,
        critique=proposal.critique,
        cycle_substrate_context=checked_context,
        credal_reference=capture.reference,
        candidate_sources=tuple(capture.candidates),
    )


def requalify_retained_native_candidate(
    *,
    owner: GenericCycleSimulationAdmissionOwner,
    handoff: GenericCycleNativeWorldContextHandoffV1,
    problem: DesignProblem,
    repo_root: Path,
    grounding_run_budget: GroundingRunBudget | None = None,
) -> DesignGenerationOrganRun:
    """Ground an owner-selected historical proposal in the current Native world.

    The current action owner supplies the actual selected graph and validates
    its live lease. The original source owner separately reopens the historical
    model output and its candidate. No LLM call or authority is created here;
    the caller must recheck current ownership before persisting or running N5.
    """
    from polisyos.runtime.quality.generation_source import GenerationSourceRepository
    from polisyos.runtime.quality.generic_simulation_admission import (
        GenericCycleNativeWorldContextHandoffV1,
        GenericCycleSimulationAdmissionOwner,
    )
    from polisyos.runtime.quality.native_generic_context import (
        resolve_native_selected_program_graph_linkage,
    )

    if (
        type(owner) is not GenericCycleSimulationAdmissionOwner
        or type(handoff) is not GenericCycleNativeWorldContextHandoffV1
    ):
        raise DesignGenerationError("native_retained_candidate_owner_untyped")
    root = repo_root.resolve()
    selected = resolve_native_selected_program_graph_linkage(
        owner, handoff=handoff, problem=problem, repo_root=root
    )
    if not selected.compiled_singleton:
        raise DesignGenerationError("native_retained_candidate_singleton_not_established")
    linkage = N4SelectedProgramGraphLinkageV2.from_native_selected_owner(selected)
    repository = GenerationSourceRepository(owner.store, native_world_owner=owner)
    origin, original, old_candidate = repository._resolve_native_retained_candidate(
        linkage,
        job_id=handoff.job_id,
        run_id=handoff.run_id,
        tenant_id=handoff.tenant_id,
        cell_id=handoff.cell_id,
    )
    if original.problem != problem or original.trinity_bundle is None:
        raise DesignGenerationError("native_retained_candidate_problem_mismatch")
    context = selected.context
    try:
        reference = build_credal_reference(root, world_model_record=context.world_model_record)
    except (OSError, RuntimeError, ValueError) as exc:
        raise DesignGenerationError(
            "native_retained_candidate_credal_reference_unavailable",
            str(getattr(exc, "code", None) or type(exc).__name__),
        ) from exc
    link_context = N4SelectedProgramGraphLinkContext(
        linkage=linkage,
        registry_content=selected.registry_bundle_content,
        compiled_singleton=selected.compiled_singleton,
    )
    capture = _N4SourceCapture(require_native_retained_grounding_trace=True)
    provenance = old_candidate.provenance
    candidates, dispositions = _content_bound_candidates(
        design_problem=problem,
        design_problem_ref=original.generation_result.design_problem_ref,
        bundle=original.trinity_bundle,
        model_id=provenance.model_id,
        draft_path=provenance.draft_generator_path,
        formalizer_path=provenance.formalizer_generator_path,
        critic_path=provenance.critic_generator_path,
        critique_verdict=old_candidate.critique_verdict,
        calls=original.generation_result.llm_calls,
        repo_root=root,
        world_model_record_ref=context.world_model_record.world_model_record_id,
        reference=reference,
        cycle_substrate_context=context,
        selected_program_graph_link_context=link_context,
        grounding_run_budget=grounding_run_budget,
        source_capture=capture,
    )
    _require_one_native_retained_candidate(
        candidates,
        dispositions,
        candidate_sources=capture.candidates,
        bundle=original.trinity_bundle,
    )
    diversity = measure_generation_diversity(candidates, min_required=1, dispositions=dispositions)
    if not diversity.diverse_enough:
        raise DesignGenerationError("native_retained_candidate_diversity_not_established")
    rankings = _rank_shadow_candidates_with_selected_substrate(
        candidates,
        design_problem=problem,
        substrate=context.intervention_substrate,
    )
    result = GenerationUnderAResult(
        status="generated",
        design_problem_ref=original.generation_result.design_problem_ref,
        model_id=original.generation_result.model_id,
        preflight=original.generation_result.preflight,
        candidates=tuple(candidates),
        grounding_dispositions=tuple(dispositions),
        grounding_disposition_summary=_grounding_disposition_summary(dispositions),
        diversity_report=diversity,
        surrogate_rankings=tuple(rankings),
        llm_calls=(),
        firewall_evidence=default_firewall_evidence(),
        strangle_receipts=design_generation_strangle_receipts(root),
    )
    if (
        resolve_native_selected_program_graph_linkage(
            owner, handoff=handoff, problem=problem, repo_root=root
        )
        != selected
    ):
        raise DesignGenerationError("native_retained_candidate_current_selection_changed")
    return DesignGenerationOrganRun(
        result=result,
        trinity_bundle=original.trinity_bundle,
        cycle_substrate_context=capture.context,
        credal_reference=capture.reference,
        candidate_sources=tuple(capture.candidates),
        selected_program_graph_linkage=linkage,
        native_retained_candidate_origin=origin,
    )


def build_candidate_scenario_proposal_candidate(
    proposal: N4CandidateProposalSource,
    *,
    problem: DesignProblem,
    profile: CandidateSimulationScenarioProfile,
    context: CycleSubstrateContext,
    repo_root: Path,
) -> N4CandidateScenarioProposalCandidate | None:
    """Bind one exact profile-shaped proposal intervention to the existing atom owner.

    A nonmatching proposal remains a proposal; it is not rewritten to fit the
    profile. The returned atom is candidate-only and contains no CGF claim.
    """

    from polisyos.runtime.quality.candidate_simulation import (
        CandidateSimulationScenarioProfile,
        candidate_simulation_profile_ref,
    )
    from polisyos.runtime.quality.cycle_substrate import (
        cycle_job_design_problem_ref,
        cycle_job_profile_selection_ref,
        revalidate_cycle_substrate_context,
    )
    from polisyos.runtime.quality.design_problem import (
        DesignProblem as DesignProblemModel,
    )
    from polisyos.runtime.quality.intervention_substrate import (
        InterventionSubstrateBundle,
        _link_candidate_scenario_with_scope,
        candidate_scenario_set_to_value,
        verify_intervention_substrate_bundle_content_hash,
    )

    if type(proposal) is not N4CandidateProposalSource:
        raise DesignGenerationError("n4_candidate_scenario_proposal_untyped")
    if type(problem) is not DesignProblemModel:
        raise DesignGenerationError("n4_candidate_scenario_problem_untyped")
    if type(profile) is not CandidateSimulationScenarioProfile:
        raise DesignGenerationError("n4_candidate_scenario_profile_untyped")
    if proposal.design_problem_ref != gy_content_hash(problem.model_dump(mode="json")):
        raise DesignGenerationError("n4_candidate_scenario_proposal_problem_mismatch")
    if proposal.trinity_bundle is None:
        raise DesignGenerationError("n4_candidate_scenario_trinity_missing")

    verified_context = revalidate_cycle_substrate_context(context)
    if verified_context.design_problem_ref != cycle_job_design_problem_ref(problem):
        raise DesignGenerationError("n4_candidate_scenario_context_problem_mismatch")
    if profile.profile_selection_ref != cycle_job_profile_selection_ref(problem):
        return None
    if profile.context_inputs.intervention_substrate is None:
        return None
    context_bundle = verified_context.intervention_substrate
    profile_bundle = profile.context_inputs.intervention_substrate
    if (
        type(context_bundle) is not InterventionSubstrateBundle
        or type(profile_bundle) is not InterventionSubstrateBundle
        or context_bundle.content_hash != profile_bundle.content_hash
    ):
        return None
    try:
        # Recompute both complete payload identities before selecting the
        # context's bundle as the linker input. A model instance's claimed
        # content_hash is not evidence by itself.
        verified_context_bundle = verify_intervention_substrate_bundle_content_hash(context_bundle)
        verified_profile_bundle = verify_intervention_substrate_bundle_content_hash(profile_bundle)
    except InterventionSubstrateError:
        return None
    if verified_context_bundle.content_hash != verified_profile_bundle.content_hash:
        return None

    rule = profile.rule
    matches: list[tuple[InterventionSpec, LinkedIntervention, int, str, tuple[str, ...]]] = []
    world = verified_context.world_model_record
    for intervention in proposal.trinity_bundle.policy_spec.interventions:
        if intervention.kind != rule.operator_kind:
            continue
        try:
            linked, selected_policy_spec_ref, limitations = _link_candidate_scenario_with_scope(
                proposal.trinity_bundle,
                intervention_id=intervention.intervention_id,
                repo_root=repo_root,
                substrate_bundle=verified_context_bundle,
            )
        except InterventionSubstrateError:
            continue
        try:
            value = candidate_scenario_set_to_value(
                rule,
                operator_kind=intervention.kind,
                parameters=intervention.params,
                linked_write_slots=linked.writes_slots,
            )
        except InterventionSubstrateError:
            continue
        if intervention.target is None:
            continue
        slot = world.slot_binding(rule.target_world_slot)
        if (
            linked.writes_slots != [rule.target_world_slot]
            or slot is None
            or not slot.state_path
            or slot.unit != rule.unit_id
        ):
            continue
        matches.append((intervention, linked, value, selected_policy_spec_ref, limitations))
    if len(matches) != 1:
        return None

    intervention, linked, value, policy_spec_ref, limitations = matches[0]
    from polisyos.runtime.quality.intervention_atom_binding import (
        build_intervention_atom_binding,
        intervention_atom_target_selector_ref,
    )

    bundle_ref = gy_content_hash(proposal.trinity_bundle.model_dump(mode="json"))
    target_slots = tuple(linked.writes_slots)
    causal = NodeIntervention(
        assignments=tuple(
            VariableAssignment(
                variable=slot_id,
                value_expr=_slot_value_expr(intervention.kind, intervention.params, slot_id),
            )
            for slot_id in target_slots
        )
    )
    query_target = QueryTarget(
        outcome_variables=(problem.outcome_of_interest.target_variable,),
        conditioning=problem.outcome_of_interest.conditioning_variables,
        functional=problem.outcome_of_interest.estimand,
    )
    selector_ref = intervention_atom_target_selector_ref(intervention)
    scenario_context = InterventionContext(
        source_domain=f"{problem.design_problem_id}:candidate",
        target_domain=problem.jurisdiction_time.region,
        selection_diagram_ref=selector_ref,
        available_data_refs=(
            (problem.model_spec_ref,) if problem.model_spec_ref is not None else ()
        ),
        assumptions=(
            "n4_proposal_candidate_only",
            "l2_confidence_not_consumed",
            "grounding_not_established",
            f"candidate_scenario_profile:{candidate_simulation_profile_ref(profile)}",
            *limitations,
        ),
    )
    atom = build_intervention_atom_binding(
        problem_frame_ref=proposal.design_problem_ref,
        policy_spec_ref=policy_spec_ref,
        intervention=intervention,
        linked_intervention=linked,
        causal_intervention=causal,
        query_target=query_target,
        identification_plan=identification_plan_for_intervention(causal),
        causal_context=scenario_context,
        world_model_record_ref=world.world_model_record_id,
        producer_ref=f"{DESIGN_GENERATION_PRODUCER_REF}.candidate_scenario_proposal",
        provenance_refs=(
            bundle_ref,
            gy_content_hash(proposal.model_dump(mode="json")),
            profile.content_hash,
            verified_context.content_hash,
        ),
        operator_proof_type_map={intervention.kind: "node"},
        mechanism_variable_map={intervention.kind: target_slots},
        estimand_metric_id=problem.outcome_of_interest.metric_id,
        estimand_unit_id=_declared_outcome_unit_from_world(problem, world),
        target_population=problem.jurisdiction_time.region,
        status="candidate_unverified",
    )
    resolve_intervention_atom_world_binding(atom, world)
    if type(value) is not int:
        raise DesignGenerationError("n4_candidate_scenario_value_not_strict_integer")
    identity = gy_content_hash(
        {
            "proposal": proposal.design_problem_ref,
            "trinity_bundle": bundle_ref,
            "intervention_id": intervention.intervention_id,
            "profile": profile.content_hash,
            "atom": atom.content_hash,
        }
    )
    return N4CandidateScenarioProposalCandidate(
        candidate_id=f"candidate_{identity.removeprefix('sha256:')[:16]}",
        intervention_id=intervention.intervention_id,
        atom=atom,
    )


async def _run_design_generation_under_a(
    design_problem: DesignProblem,
    *,
    model_id: str,
    llm_client: object | None,
    repo_root: Path | None,
    min_diverse_candidates: int,
    data_context: dict[str, Any] | None,
    world_model_record_ref: str | None,
    cycle_substrate_context: CycleSubstrateContext | None,
    grounding_run_budget: GroundingRunBudget | None,
    candidate_proposal_only: bool,
    selected_program_graph_link_context: N4SelectedProgramGraphLinkContext | None = None,
    producer_run_id: str | None = None,
    producer_settlement_store: BudgetMiddleware | None = None,
    call_observer: Callable[[dict[str, Any]], None] | None = None,
    candidate_scenario_reference_capture: _N4CandidateScenarioReferenceCapture | None = None,
    first_draft_advisory: Callable[[], _N4FirstDraftAdvisory | None] | None = None,
) -> DesignGenerationOrganRun | N4CandidateProposalSource:
    """Own one gateway client while selecting the canonical N4 output boundary."""

    owned_llm_client: object | None = None
    if llm_client is None:
        from polisyos.scientist.orchestration.llm.factory import (
            create_traced_gateway_client,
        )

        if producer_settlement_store is not None:
            from polisyos.scientist.orchestration.engine import (
                BudgetMiddleware as BudgetMiddlewareType,
            )

            if type(producer_settlement_store) is not BudgetMiddlewareType:
                raise TypeError("n4_producer_settlement_store_untyped")
            if not isinstance(producer_run_id, str) or not producer_run_id.strip():
                raise ValueError("n4_producer_run_id_required_for_settlement")
        elif producer_run_id is not None and (
            not isinstance(producer_run_id, str) or not producer_run_id.strip()
        ):
            raise ValueError("n4_producer_run_id_invalid")

        owned_llm_client = create_traced_gateway_client(
            model_name=model_id,
            run_id=producer_run_id or "gy_n4_generation_under_a",
            model_variant_id=_model_variant_id(model_id),
            call_observer=call_observer,
            producer_settlement_store=producer_settlement_store,
            producer_budget_key=(
                f"nl-run:{producer_run_id}"
                if producer_settlement_store is not None and producer_run_id is not None
                else "run"
            ),
        )
        llm_client = owned_llm_client
    try:
        organ_run = await _generate_design_candidate_bundle_under_a(
            design_problem,
            model_id=model_id,
            llm_client=llm_client,
            repo_root=repo_root,
            min_diverse_candidates=min_diverse_candidates,
            data_context=data_context,
            world_model_record_ref=world_model_record_ref,
            cycle_substrate_context=cycle_substrate_context,
            grounding_run_budget=grounding_run_budget,
            selected_program_graph_link_context=selected_program_graph_link_context,
            candidate_proposal_only=candidate_proposal_only,
            candidate_scenario_reference_capture=candidate_scenario_reference_capture,
            first_draft_advisory=first_draft_advisory,
        )
        if isinstance(organ_run, DesignGenerationOrganRun):
            if candidate_proposal_only and data_context:
                organ_run = replace(
                    organ_run,
                    result=organ_run.result.model_copy(
                        update={"generation_context_hash": gy_content_hash(data_context)}
                    ),
                )
            return replace(
                organ_run,
                cycle_substrate_context=(
                    organ_run.cycle_substrate_context or cycle_substrate_context
                ),
            )
        return organ_run
    finally:
        await _close_owned_generation_client(owned_llm_client)


async def _close_owned_generation_client(llm_client: object | None) -> None:
    if llm_client is None:
        return
    close = getattr(llm_client, "aclose", None)
    if not callable(close):
        return
    result = close()
    if inspect.isawaitable(result):
        await result


async def _generate_design_candidate_bundle_under_a(
    design_problem: DesignProblem,
    *,
    model_id: str,
    llm_client: object | None,
    repo_root: Path | None,
    min_diverse_candidates: int,
    data_context: dict[str, Any] | None,
    world_model_record_ref: str | None,
    cycle_substrate_context: CycleSubstrateContext | None,
    grounding_run_budget: GroundingRunBudget | None = None,
    selected_program_graph_link_context: N4SelectedProgramGraphLinkContext | None = None,
    candidate_proposal_only: bool = False,
    candidate_scenario_reference_capture: _N4CandidateScenarioReferenceCapture | None = None,
    first_draft_advisory: Callable[[], _N4FirstDraftAdvisory | None] | None = None,
) -> DesignGenerationOrganRun | N4CandidateProposalSource:
    """Execute N4 with an already resolved caller- or owner-supplied client."""

    repo_root = (repo_root or Path.cwd()).resolve()
    design_problem_ref = gy_content_hash(design_problem.model_dump(mode="json"))
    if llm_client is None:
        preflight = ModelProfilePreflight(
            status="gateway_unavailable",
            model_id=model_id,
            supported_model_ids=tuple(SUPPORTED_GENERATION_MODEL_IDS),
            reason="gateway_client_not_configured",
        )
        return _terminal_result(
            design_problem_ref=design_problem_ref,
            model_id=model_id,
            preflight=preflight,
            status="generation_unavailable",
            reason="gateway_client_not_configured",
            organ="gateway",
            min_diverse_candidates=min_diverse_candidates,
        ).as_organ_run()

    recording_client = RecordingLLMClient(
        llm_client, model_id=model_id, producer_problem_ref=design_problem_ref
    )
    preflight = await preflight_model_profile(recording_client, model_id=model_id)
    if preflight.status != "supported":
        status: GenerationStatus = (
            "preflight_rejected" if preflight.status == "unsupported" else "generation_unavailable"
        )
        return _terminal_result(
            design_problem_ref=design_problem_ref,
            model_id=model_id,
            preflight=preflight,
            status=status,
            reason=preflight.reason,
            organ="preflight",
            min_diverse_candidates=min_diverse_candidates,
            llm_calls=tuple(recording_client.calls),
        ).as_organ_run()

    reference: CredalReference | None = None
    reference_vintage: ConfidenceLayerVintage | None = None
    if candidate_proposal_only and cycle_substrate_context is None:
        lever_space_prompt_slice = LeverSpacePromptSlice(
            status="unavailable",
            failure_reason="target_world_scope_not_established",
        )
        if candidate_scenario_reference_capture is not None:
            candidate_scenario_reference_capture.k_ref_limitation_code = (
                "candidate_scenario_l2_not_consumed"
            )
    elif (
        candidate_proposal_only
        and cycle_substrate_context is not None
        and (
            cycle_substrate_context.candidate_levers
            or cycle_substrate_context.source_profile is not None
            or cycle_substrate_context.intervention_substrate is not None
        )
    ):
        # This selected-context route already derives its prompt from the held
        # substrate. Candidate-only N4 never consumes a full CG1 reference.
        # Keep the ordinary context reconciliation and grounded lane unchanged.
        lever_space_prompt_slice = derive_lever_space_prompt_slice(
            design_problem,
            repo_root=repo_root,
            cycle_substrate_context=cycle_substrate_context,
        )
        if candidate_scenario_reference_capture is not None:
            candidate_scenario_reference_capture.k_ref_limitation_code = (
                "full_credal_reference_not_consumed"
            )
    else:
        try:
            reference = build_credal_reference(
                repo_root,
                world_model_record=(
                    cycle_substrate_context.world_model_record
                    if cycle_substrate_context is not None
                    else None
                ),
            )
        except (OSError, RuntimeError, ValueError) as exc:
            lever_space_prompt_slice = LeverSpacePromptSlice(
                status="unavailable",
                failure_reason=f"credal_reference_unavailable:{type(exc).__name__}",
            )
            reference_vintage = _recognized_confidence_layer_vintage(exc)
            if candidate_scenario_reference_capture is not None:
                candidate_scenario_reference_capture.l2_confidence_vintage = reference_vintage
                candidate_scenario_reference_capture.k_ref_limitation_code = (
                    "historical_l2_confidence_withheld"
                    if reference_vintage is not None
                    else "full_credal_reference_not_established"
                )
        else:
            if candidate_scenario_reference_capture is not None:
                candidate_scenario_reference_capture.k_ref_limitation_code = (
                    "full_credal_reference_not_consumed"
                )
            lever_space_prompt_slice = derive_lever_space_prompt_slice(
                design_problem,
                repo_root=repo_root,
                reference=reference,
                cycle_substrate_context=cycle_substrate_context,
            )
    base_scientist_frame = _with_generation_cycle_revision_context(
        design_problem.to_scientist_problem_frame(),
        design_problem=design_problem,
    )
    scientist_frame = _with_lever_space_prompt_slice(
        base_scientist_frame,
        design_problem=design_problem,
        lever_space_prompt_slice=lever_space_prompt_slice,
        cycle_substrate_context=cycle_substrate_context,
    )
    prompt_size_estimate = _prompt_size_estimate(base_scientist_frame, scientist_frame)
    multipass_config = _n4_multipass_config()
    multipass_config = multipass_config.model_copy(
        update={
            "max_passes": 4,
            "early_exit_confidence": 1.0,
            "finding_severity_threshold": "high",
            "budget_limit_usd": 0.20,
            "max_extra_llm_calls": 3,
            "constitution_enabled": False,
            "code_verification_enabled": False,
            "rag_enabled": False,
        }
    )
    effective_runtime_config = _effective_runtime_config(
        multipass_config=multipass_config,
        formalizer=None,
        critic=None,
        prompt_size_estimate=prompt_size_estimate,
    )
    multipass_config = MultiPassConfig(
        max_passes=4,
        early_exit_confidence=1.0,
        finding_severity_threshold="high",
        budget_limit_usd=0.20,
        max_extra_llm_calls=3,
        pass_timeout_s=multipass_config.pass_timeout_s,
        pass_retry_count=multipass_config.pass_retry_count,
        convergence=multipass_config.convergence,
        constitution_enabled=False,
        code_verification_enabled=False,
        rag_enabled=False,
    )
    # The optional convergence view still binds the caller's pre-recorder prompt.
    if multipass_config.convergence is None:
        recording_client._first_draft_advisory = first_draft_advisory
    drafter = create_drafter_agent(
        recording_client,
        model_name=model_id,
        composition_source=design_problem.nl_provenance.raw_request,
        config=multipass_config,
        multipass_mode="active",
    )
    candidate_operator_kinds = (
        frozenset(
            lever.operator_kind for lever in design_problem.candidate_lever_space.candidate_levers
        )
        if candidate_proposal_only and cycle_substrate_context is None
        else frozenset()
    )
    formalizer = LLMFormalizerAgent(
        recording_client,
        model_name=model_id,
        enable_response_healing=(
            getattr(type(llm_client), "n4_response_healing_allowed", True) is True
        ),
        candidate_operator_kinds=candidate_operator_kinds,
    )
    critic = create_critic_agent(recording_client, model_name=model_id)
    effective_runtime_config = _effective_runtime_config(
        multipass_config=multipass_config,
        formalizer=formalizer,
        critic=critic,
        prompt_size_estimate=prompt_size_estimate,
    )
    relation_engine: GroundingRelationEngine | None = None
    if reference is not None:
        relation_engine = GroundingRelationEngine(reference)
    # Candidate-only N4 does not consume CG1 grounding, so this prewarm is unused.
    if _cg1_index_prewarm_enabled() and not candidate_proposal_only:
        if relation_engine is None:
            return _terminal_result(
                design_problem_ref=design_problem_ref,
                model_id=model_id,
                preflight=preflight,
                status="generation_unavailable",
                reason="cg1_index_prewarm_reference_unavailable",
                organ="grounding_relation",
                reference_vintage=reference_vintage,
                min_diverse_candidates=min_diverse_candidates,
                llm_calls=tuple(recording_client.calls),
                lever_space_prompt_slice=lever_space_prompt_slice,
                effective_runtime_config=effective_runtime_config.model_copy(
                    update={"cg1_index_prewarm_enabled": True}
                ),
            ).as_organ_run()
        try:
            prewarm_wall = _prewarm_grounding_relation_index(
                relation_engine,
                design_problem=design_problem,
            )
        except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
            return _terminal_result(
                design_problem_ref=design_problem_ref,
                model_id=model_id,
                preflight=preflight,
                status="generation_unavailable",
                reason=f"cg1_index_prewarm_failed:{type(exc).__name__}",
                organ="grounding_relation",
                min_diverse_candidates=min_diverse_candidates,
                llm_calls=tuple(recording_client.calls),
                lever_space_prompt_slice=lever_space_prompt_slice,
                effective_runtime_config=effective_runtime_config.model_copy(
                    update={"cg1_index_prewarm_enabled": True}
                ),
            ).as_organ_run()
        effective_runtime_config = effective_runtime_config.model_copy(
            update={
                "cg1_index_prewarm_enabled": True,
                "cg1_index_prewarm_wall_seconds": prewarm_wall,
            }
        )

    draft_call_start = len(recording_client.calls)
    from polisyos.core.llm import LLMManagedProducerOutcomeError
    from polisyos.scientist.agent import (
        ManagedN4InvocationError,
        ManagedN4ResponseInvalidError,
    )

    try:
        draft = await drafter.draft_policy(
            scientist_frame,
            data_context=data_context or {},
        )
    except ManagedN4ResponseInvalidError:
        return _terminal_result(
            design_problem_ref=design_problem_ref,
            model_id=model_id,
            preflight=preflight,
            status="generation_unavailable",
            reason="managed_drafter_response_invalid",
            organ="drafter",
            min_diverse_candidates=min_diverse_candidates,
            llm_calls=tuple(recording_client.calls),
            lever_space_prompt_slice=lever_space_prompt_slice,
            effective_runtime_config=effective_runtime_config,
        ).as_organ_run()
    except ManagedN4InvocationError:
        return _terminal_result(
            design_problem_ref=design_problem_ref,
            model_id=model_id,
            preflight=preflight,
            status="generation_unavailable",
            reason="drafter_managed_invocation_failed",
            organ="drafter",
            min_diverse_candidates=min_diverse_candidates,
            llm_calls=tuple(recording_client.calls),
            lever_space_prompt_slice=lever_space_prompt_slice,
            effective_runtime_config=effective_runtime_config,
        ).as_organ_run()
    except LLMManagedProducerOutcomeError as exc:
        return _terminal_result(
            design_problem_ref=design_problem_ref,
            model_id=model_id,
            preflight=preflight,
            status="generation_unavailable",
            reason=f"drafter_managed_outcome:{exc.reason}",
            organ="drafter",
            min_diverse_candidates=min_diverse_candidates,
            llm_calls=tuple(recording_client.calls),
            lever_space_prompt_slice=lever_space_prompt_slice,
            effective_runtime_config=effective_runtime_config,
        ).as_organ_run()
    except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
        return _terminal_result(
            design_problem_ref=design_problem_ref,
            model_id=model_id,
            preflight=preflight,
            status="generation_unavailable",
            reason=f"drafter_call_failed:{type(exc).__name__}",
            organ="drafter",
            min_diverse_candidates=min_diverse_candidates,
            llm_calls=tuple(recording_client.calls),
            lever_space_prompt_slice=lever_space_prompt_slice,
            effective_runtime_config=effective_runtime_config,
        ).as_organ_run()
    if recording_client._has_managed_outcome_problem_since(draft_call_start):
        return _terminal_result(
            design_problem_ref=design_problem_ref,
            model_id=model_id,
            preflight=preflight,
            status="generation_unavailable",
            reason="drafter_managed_outcome_unavailable",
            organ="drafter",
            min_diverse_candidates=min_diverse_candidates,
            llm_calls=tuple(recording_client.calls),
            lever_space_prompt_slice=lever_space_prompt_slice,
            effective_runtime_config=effective_runtime_config,
        ).as_organ_run()
    effective_runtime_config = EffectiveGenerationRuntimeConfig.model_validate(
        {
            **effective_runtime_config.model_dump(),
            "drafter_convergence_state": getattr(draft, "convergence_state", None),
        }
    )
    draft_path = _draft_generator_path(recording_client.calls[draft_call_start:], draft)
    if draft_path != _REAL_GENERATOR_PATH:
        return _terminal_result(
            design_problem_ref=design_problem_ref,
            model_id=model_id,
            preflight=preflight,
            status="generation_unavailable",
            reason="drafter_degraded_mock_fallback",
            organ="drafter",
            min_diverse_candidates=min_diverse_candidates,
            llm_calls=tuple(recording_client.calls),
            lever_space_prompt_slice=lever_space_prompt_slice,
            effective_runtime_config=effective_runtime_config,
        ).as_organ_run()

    def formalizer_unavailable(
        reason: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> DesignGenerationOrganRun:
        return _terminal_result(
            design_problem_ref=design_problem_ref,
            model_id=model_id,
            preflight=preflight,
            status="generation_unavailable",
            reason=reason,
            organ="formalizer",
            min_diverse_candidates=min_diverse_candidates,
            llm_calls=tuple(recording_client.calls),
            lever_space_prompt_slice=lever_space_prompt_slice,
            effective_runtime_config=effective_runtime_config,
            details=details,
        ).as_organ_run(draft=draft)

    # Reconcile the retry under the same contract as the initial response.
    # A conflict on the last response still belongs to this draft and call window.
    formalizer_call_start = len(recording_client.calls)
    try:
        bundle = await formalizer.formalize(draft)
        if recording_client._has_managed_outcome_problem_since(formalizer_call_start):
            return formalizer_unavailable("formalizer_managed_outcome_unavailable")
        formalizer_path = trinity_bundle_formalizer_generator_path(
            bundle,
            recorded_calls=recording_client.calls[formalizer_call_start:],
            candidate_operator_kinds=candidate_operator_kinds,
        )
        if formalizer_path != _REAL_GENERATOR_PATH and not recording_client._has_managed_call_since(
            formalizer_call_start
        ):
            bundle, formalizer_path = await _salvage_formalizer_terminal(
                formalizer=formalizer,
                draft=draft,
                recording_client=recording_client,
                terminal_start=formalizer_call_start,
                current_bundle=bundle,
                current_path=formalizer_path,
                candidate_operator_kinds=candidate_operator_kinds,
            )
    except DesignGenerationError:
        # Prompt drift is a broken replay invariant, not a provider refusal.
        raise
    except LLMManagedProducerOutcomeError as exc:
        return formalizer_unavailable(f"formalizer_managed_outcome:{exc.reason}")
    except FormalizerSchemaValidationError as exc:
        return formalizer_unavailable(
            f"formalizer_call_failed:{type(exc).__name__}",
            details=_formalizer_schema_failure_details(exc),
        )
    except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
        return formalizer_unavailable(f"formalizer_call_failed:{type(exc).__name__}")
    effective_runtime_config = effective_runtime_config.model_copy(
        update={
            "formalizer_schema_healing_events": tuple(
                getattr(formalizer, "schema_healing_events", ())
            )
        }
    )
    role_failure = _n4_role_manifest_failure(recording_client.calls, critic_started=False)
    if role_failure is not None:
        return _terminal_result(
            design_problem_ref=design_problem_ref,
            model_id=model_id,
            preflight=preflight,
            status="generation_unavailable",
            reason="precritic_role_manifest_incomplete",
            organ="critic",
            min_diverse_candidates=min_diverse_candidates,
            llm_calls=tuple(recording_client.calls),
            lever_space_prompt_slice=lever_space_prompt_slice,
            effective_runtime_config=effective_runtime_config,
            details=role_failure,
        ).as_organ_run(draft=draft, trinity_bundle=bundle)

    if formalizer_path != _REAL_GENERATOR_PATH:
        return formalizer_unavailable(
            "formalizer_path_unrecorded"
            if formalizer_path == "path_unrecorded"
            else "formalizer_degraded_mock_fallback"
        )

    critic_call_start = len(recording_client.calls)
    try:
        critique = await critic.critique(bundle, scientist_frame, depth="standard")
    except LLMManagedProducerOutcomeError as exc:
        return _terminal_result(
            design_problem_ref=design_problem_ref,
            model_id=model_id,
            preflight=preflight,
            status="generation_unavailable",
            reason=f"critic_managed_outcome:{exc.reason}",
            organ="critic",
            min_diverse_candidates=min_diverse_candidates,
            llm_calls=tuple(recording_client.calls),
            lever_space_prompt_slice=lever_space_prompt_slice,
            effective_runtime_config=effective_runtime_config,
        ).as_organ_run(draft=draft, trinity_bundle=bundle)
    if recording_client._has_managed_outcome_problem_since(critic_call_start):
        return _terminal_result(
            design_problem_ref=design_problem_ref,
            model_id=model_id,
            preflight=preflight,
            status="generation_unavailable",
            reason="critic_managed_outcome_unavailable",
            organ="critic",
            min_diverse_candidates=min_diverse_candidates,
            llm_calls=tuple(recording_client.calls),
            lever_space_prompt_slice=lever_space_prompt_slice,
            effective_runtime_config=effective_runtime_config,
        ).as_organ_run(draft=draft, trinity_bundle=bundle)
    critic_path = str(critique.metadata.get("generator_path") or "")
    if critic_path != _REAL_GENERATOR_PATH and not recording_client._has_managed_call_since(
        critic_call_start
    ):
        critique, critic_path = await _salvage_critic_terminal(
            critic=critic,
            bundle=bundle,
            scientist_frame=scientist_frame,
            recording_client=recording_client,
            terminal_start=critic_call_start,
            current_critique=critique,
            current_path=critic_path,
        )
    if critic_path != _REAL_GENERATOR_PATH:
        return _terminal_result(
            design_problem_ref=design_problem_ref,
            model_id=model_id,
            preflight=preflight,
            status="generation_unavailable",
            reason="critic_degraded_mock_fallback",
            organ="critic",
            min_diverse_candidates=min_diverse_candidates,
            llm_calls=tuple(recording_client.calls),
            lever_space_prompt_slice=lever_space_prompt_slice,
            effective_runtime_config=effective_runtime_config,
        ).as_organ_run(draft=draft, trinity_bundle=bundle, critique=critique)

    if candidate_proposal_only:
        return N4CandidateProposalSource(
            design_problem_ref=design_problem_ref,
            generation_context_hash=gy_content_hash(data_context) if data_context else None,
            model_id=model_id,
            preflight=preflight,
            drafter_path=draft_path,
            formalizer_path=formalizer_path,
            critic_path=critic_path,
            draft=draft,
            trinity_bundle=bundle,
            critique=critique,
            llm_calls=tuple(recording_client.calls),
        )

    source_capture = _N4SourceCapture()
    try:
        candidates, dispositions = _content_bound_candidates(
            design_problem=design_problem,
            design_problem_ref=design_problem_ref,
            bundle=bundle,
            model_id=model_id,
            draft_path=draft_path,
            formalizer_path=formalizer_path,
            critic_path=critic_path,
            critique_verdict=str(critique.verdict),
            calls=tuple(recording_client.calls),
            repo_root=repo_root,
            world_model_record_ref=world_model_record_ref,
            reference=reference,
            relation_engine=relation_engine,
            cycle_substrate_context=cycle_substrate_context,
            selected_program_graph_link_context=selected_program_graph_link_context,
            grounding_run_budget=grounding_run_budget,
            source_capture=source_capture,
        )
    except (DesignGenerationError, InterventionSubstrateError, ValueError) as exc:
        return _terminal_result(
            design_problem_ref=design_problem_ref,
            model_id=model_id,
            preflight=preflight,
            status="generation_unavailable",
            reason=str(exc),
            organ="atom_binding",
            min_diverse_candidates=min_diverse_candidates,
            llm_calls=tuple(recording_client.calls),
            lever_space_prompt_slice=lever_space_prompt_slice,
            effective_runtime_config=effective_runtime_config,
        ).as_organ_run(draft=draft, trinity_bundle=bundle, critique=critique)

    diversity_report = measure_generation_diversity(
        candidates,
        min_required=min_diverse_candidates,
        dispositions=dispositions,
    )
    if not diversity_report.diverse_enough:
        return GenerationUnderAResult(
            status="generation_unavailable",
            design_problem_ref=design_problem_ref,
            model_id=model_id,
            preflight=preflight,
            degraded_artifacts=(
                DegradedGenerationArtifact(
                    reason="insufficient_diverse_model_generated_candidates",
                    organ="diversity",
                    details=diversity_report.model_dump(mode="json"),
                ),
            ),
            diversity_report=diversity_report,
            llm_calls=tuple(recording_client.calls),
            firewall_evidence=default_firewall_evidence(),
            strangle_receipts=design_generation_strangle_receipts(repo_root),
            lever_space_prompt_slice=lever_space_prompt_slice,
            effective_runtime_config=effective_runtime_config,
        ).as_organ_run(draft=draft, trinity_bundle=bundle, critique=critique)

    try:
        rankings = rank_shadow_candidates_with_graph_causal_surrogate(
            candidates,
            design_problem=design_problem,
            repo_root=repo_root,
        )
    except DesignGenerationError as exc:
        return _terminal_result(
            design_problem_ref=design_problem_ref,
            model_id=model_id,
            preflight=preflight,
            status="generation_unavailable",
            reason=str(exc),
            organ="surrogate",
            min_diverse_candidates=min_diverse_candidates,
            llm_calls=tuple(recording_client.calls),
            lever_space_prompt_slice=lever_space_prompt_slice,
            effective_runtime_config=effective_runtime_config,
        ).as_organ_run(draft=draft, trinity_bundle=bundle, critique=critique)
    result = GenerationUnderAResult(
        status="generated",
        design_problem_ref=design_problem_ref,
        model_id=model_id,
        preflight=preflight,
        candidates=tuple(candidates),
        grounding_dispositions=tuple(dispositions),
        grounding_disposition_summary=_grounding_disposition_summary(dispositions),
        effective_runtime_config=effective_runtime_config,
        lever_space_prompt_slice=lever_space_prompt_slice,
        diversity_report=diversity_report,
        surrogate_rankings=tuple(rankings),
        llm_calls=tuple(recording_client.calls),
        firewall_evidence=default_firewall_evidence(),
        strangle_receipts=design_generation_strangle_receipts(repo_root),
    )
    return DesignGenerationOrganRun(
        result=result,
        draft=draft,
        trinity_bundle=bundle,
        critique=critique,
        cycle_substrate_context=source_capture.context,
        credal_reference=source_capture.reference,
        candidate_sources=tuple(source_capture.candidates),
        selected_program_graph_linkage=(
            selected_program_graph_link_context.linkage
            if selected_program_graph_link_context is not None
            else None
        ),
    )


def _n4_multipass_config() -> MultiPassConfig:
    base = MultiPassConfig.from_env()
    timeout_s = max(
        float(base.pass_timeout_s),
        _float_env("POLISYOS_DRAFTER_PASS_TIMEOUT_S", 120.0),
    )
    retry_count = max(
        int(base.pass_retry_count),
        _int_env("POLISYOS_DRAFTER_PASS_RETRY_COUNT", 2),
    )
    return base.model_copy(
        update={
            "pass_timeout_s": timeout_s,
            "pass_retry_count": retry_count,
        }
    )


def _terminal_salvage_retry_count() -> int:
    return max(0, _int_env("POLISYOS_N4_TERMINAL_SALVAGE_RETRIES", 2))


def _terminal_salvage_backoff_base_s() -> float:
    return max(0.0, _float_env("POLISYOS_N4_TERMINAL_SALVAGE_BACKOFF_BASE_S", 2.0))


def _cg1_index_prewarm_enabled() -> bool:
    return _bool_env("POLISYOS_N4_PREWARM_CG1_INDEX", False)


def _prewarm_grounding_relation_index(
    relation_engine: GroundingRelationEngine,
    *,
    design_problem: DesignProblem,
) -> float:
    started = time.monotonic()
    query = " ".join(
        (
            design_problem.problem_statement,
            design_problem.outcome_of_interest.target_variable,
            design_problem.outcome_of_interest.metric_id,
        )
    )
    parsed = parse_n4_proposal(
        query,
        proposal_id="gy_n4.cg1_full_reference_index_prewarm",
        reference=relation_engine.reference,
    )
    relation_engine.retrieve_candidates(
        parsed,
        include_adversarial_countercandidates=False,
    )
    return max(0.0, time.monotonic() - started)


async def _salvage_formalizer_terminal(
    *,
    formalizer: object,
    draft: object,
    recording_client: RecordingLLMClient,
    terminal_start: int,
    current_bundle: TrinityBundle,
    current_path: str,
    candidate_operator_kinds: frozenset[str] = frozenset(),
) -> tuple[TrinityBundle, str]:
    if current_path != "path_unrecorded" and not _terminal_window_is_transient(
        recording_client.calls[terminal_start:]
    ):
        return current_bundle, current_path
    first_prompt_hash = _first_prompt_hash(recording_client.calls[terminal_start:])
    bundle = current_bundle
    path = current_path
    for salvage_index in range(_terminal_salvage_retry_count()):
        await _sleep_terminal_salvage(recording_client.calls[terminal_start:], salvage_index)
        retry_start = len(recording_client.calls)
        bundle = await formalizer.formalize(draft)  # type: ignore[attr-defined]
        _assert_terminal_salvage_prompt_hash(
            recording_client.calls[retry_start:],
            first_prompt_hash=first_prompt_hash,
        )
        path = trinity_bundle_formalizer_generator_path(
            bundle,
            recorded_calls=recording_client.calls[retry_start:],
            candidate_operator_kinds=candidate_operator_kinds,
        )
        if path == _REAL_GENERATOR_PATH:
            return bundle, path
        if not _terminal_window_is_transient(recording_client.calls[retry_start:]):
            return bundle, path
    return bundle, path


async def _salvage_critic_terminal(
    *,
    critic: object,
    bundle: TrinityBundle,
    scientist_frame: object,
    recording_client: RecordingLLMClient,
    terminal_start: int,
    current_critique: object,
    current_path: str,
) -> tuple[object, str]:
    if not _terminal_window_is_transient(recording_client.calls[terminal_start:]):
        return current_critique, current_path
    first_prompt_hash = _first_prompt_hash(recording_client.calls[terminal_start:])
    critique = current_critique
    path = current_path
    for salvage_index in range(_terminal_salvage_retry_count()):
        await _sleep_terminal_salvage(recording_client.calls[terminal_start:], salvage_index)
        retry_start = len(recording_client.calls)
        critique = await critic.critique(bundle, scientist_frame, depth="standard")  # type: ignore[attr-defined]
        _assert_terminal_salvage_prompt_hash(
            recording_client.calls[retry_start:],
            first_prompt_hash=first_prompt_hash,
        )
        metadata = getattr(critique, "metadata", {}) or {}
        path = str(metadata.get("generator_path") or "") if isinstance(metadata, Mapping) else ""
        if path == _REAL_GENERATOR_PATH:
            return critique, path
        if not _terminal_window_is_transient(recording_client.calls[retry_start:]):
            return critique, path
    return critique, path


async def _sleep_terminal_salvage(
    calls: Sequence[LLMGenerationCall],
    salvage_index: int,
) -> None:
    retry_after = _latest_retry_after(calls)
    if retry_after is not None:
        delay = retry_after
    else:
        delay = min(_terminal_salvage_backoff_base_s() * (2**salvage_index), 60.0)
    if delay > 0.0:
        await asyncio.sleep(delay)


def _terminal_window_is_transient(calls: Sequence[LLMGenerationCall]) -> bool:
    if not calls:
        return False
    if any(call.status == "success" for call in calls):
        return False
    return all(_llm_call_error_is_transient(call) for call in calls)


def _llm_call_error_is_transient(call: LLMGenerationCall) -> bool:
    if call.status != "error":
        return False
    if call.error_status == 429 or (call.error_status is not None and call.error_status >= 500):
        return True
    haystack = f"{call.error_type or ''} {call.error_code or ''} {call.error_message or ''}".lower()
    return any(
        marker in haystack
        for marker in (
            "failed llm gateway call",
            "gateway request failed (429)",
            "rate_limit",
            "rate limit",
            "timeout",
            "temporarily unavailable",
            "service_unavailable",
        )
    )


def _first_prompt_hash(calls: Sequence[LLMGenerationCall]) -> str | None:
    for call in calls:
        if call.prompt_hash:
            return call.prompt_hash
    return None


def _assert_terminal_salvage_prompt_hash(
    calls: Sequence[LLMGenerationCall],
    *,
    first_prompt_hash: str | None,
) -> None:
    if first_prompt_hash is None:
        return
    for call in calls:
        if call.prompt_hash == first_prompt_hash:
            return
    raise DesignGenerationError(
        "terminal_salvage_prompt_hash_drift",
        "terminal salvage changed the organ prompt instead of retrying the same input",
    )


def _latest_retry_after(calls: Sequence[LLMGenerationCall]) -> float | None:
    for call in reversed(calls):
        if call.retry_after_s is not None:
            return float(call.retry_after_s)
    return None


def _effective_runtime_config(
    *,
    multipass_config: MultiPassConfig,
    formalizer: object | None,
    critic: object | None,
    prompt_size_estimate: PromptSizeEstimate,
) -> EffectiveGenerationRuntimeConfig:
    return EffectiveGenerationRuntimeConfig(
        drafter_pass_timeout_s=float(multipass_config.pass_timeout_s),
        drafter_pass_retry_count=int(multipass_config.pass_retry_count),
        drafter_convergence_profile=multipass_config.convergence,
        formalizer_timeout_s=float(
            getattr(
                formalizer,
                "_timeout_s",
                _float_env("POLISYOS_FORMALIZER_LLM_TIMEOUT_S", 120.0),
            )
        ),
        formalizer_retry_count=int(
            getattr(
                formalizer,
                "MAX_RETRIES",
                _int_env("POLISYOS_FORMALIZER_LLM_RETRIES", 2),
            )
        ),
        critic_timeout_s=float(
            getattr(
                critic,
                "_timeout_s",
                _float_env("POLISYOS_CRITIC_LLM_TIMEOUT_S", 120.0),
            )
        ),
        terminal_salvage_retry_count=_terminal_salvage_retry_count(),
        terminal_salvage_backoff_base_s=_terminal_salvage_backoff_base_s(),
        gateway_timeout_s=_float_env("POLISYOS_LLM_GATEWAY_TIMEOUT_S", 120.0),
        gateway_max_retries=_int_env("POLISYOS_LLM_GATEWAY_MAX_RETRIES", 3),
        prompt_cache_ttl_s=_float_env("POLISYOS_LLM_CACHE_TTL_S", 300.0),
        prompt_cache_maxsize=_int_env("POLISYOS_LLM_CACHE_MAXSIZE", 128),
        formalizer_schema_healing_events=tuple(
            dict(item) for item in getattr(formalizer, "schema_healing_events", ())
        ),
        prompt_size_estimate=prompt_size_estimate,
    )


def _prompt_size_estimate(base_frame: object, sliced_frame: object) -> PromptSizeEstimate:
    base_chars = len(_json_for_prompt_size(base_frame))
    sliced_chars = len(_json_for_prompt_size(sliced_frame))
    added = max(0, sliced_chars - base_chars)
    return PromptSizeEstimate(
        frame_without_slice_chars=base_chars,
        frame_with_slice_chars=sliced_chars,
        slice_added_chars=added,
        frame_without_slice_estimated_tokens=_estimated_tokens(base_chars),
        frame_with_slice_estimated_tokens=_estimated_tokens(sliced_chars),
        slice_added_estimated_tokens=_estimated_tokens(added),
    )


def _json_for_prompt_size(value: object) -> str:
    return json.dumps(
        _prompt_size_payload(value),
        sort_keys=True,
        default=str,
        separators=(",", ":"),
    )


def _prompt_size_payload(value: object) -> object:
    """Project prompt content while excluding local dataclass creation clocks."""

    if isinstance(value, BaseModel):
        return _prompt_size_payload(value.model_dump(mode="json"))
    if is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: _prompt_size_payload(getattr(value, field.name))
            for field in dataclass_fields(value)
            if field.name != "created_at"
        }
    if isinstance(value, Mapping):
        return {str(key): _prompt_size_payload(item) for key, item in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray):
        return [_prompt_size_payload(item) for item in value]
    if isinstance(value, set | frozenset):
        projected = [_prompt_size_payload(item) for item in value]
        return sorted(
            projected,
            key=lambda item: json.dumps(item, sort_keys=True, default=str),
        )
    return value


def _estimated_tokens(char_count: int) -> int:
    return max(0, (int(char_count) + 3) // 4)


def _float_env(name: str, default: float) -> float:
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        return float(raw.strip())
    except ValueError:
        return default


def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


def _bool_env(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    normalized = raw.strip().casefold()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    return default


def _action_diversity_key(
    action: InterventionSpec, *, predecessors: tuple[str, ...] = ()
) -> tuple[str, str, str, str]:
    """Compare declared operations without counting names, notes or review outcomes.

    This describes an individual proposal, not the execution or equivalence of
    a graph of programs. A dependency ID cannot supply a new direct effect.
    """
    selector = gy_content_hash(action.target.model_dump(mode="json"))
    terms = action.model_dump(
        mode="json",
        include={
            "params",
            "priority",
            "target_population_type",
            "target_sector_ids",
            "target_region_ids",
            "measurement_expectations",
            "identification_mode",
            "strategic_response_expected",
            "transmission_channels",
        },
        exclude_none=True,
    )
    if len(predecessors) != len(action.execution_prerequisites):
        raise ValueError("source_intervention_prerequisite_missing")
    terms["execution_prerequisites"] = list(predecessors)
    terms["schedule"] = list(schedule_range(action.schedule))
    for name in ("target_sector_ids", "target_region_ids"):
        terms[name] = sorted(set(terms[name]))
    return action.kind, selector, action.kind, gy_content_hash(terms)


def _source_action_keys(
    actions: Sequence[InterventionSpec],
) -> set[tuple[str, str, str, str]]:
    """Resolve predecessor semantics inside one program, independently of labels."""
    from graphlib import TopologicalSorter

    indexed = {row.intervention_id: row for row in actions}
    if len(indexed) != len(actions):
        raise ValueError("source_intervention_identity_ambiguous")
    graph = {}
    for name, row in indexed.items():
        needs = row.execution_prerequisites
        if len(needs) != len(set(needs)) or any(
            dep not in indexed or (row.enabled and not indexed[dep].enabled) for dep in needs
        ):
            raise ValueError("source_intervention_prerequisite_missing")
        graph[name] = needs
    resolved: dict[str, tuple[str, str, str, str]] = {}
    for name in TopologicalSorter(graph).static_order():
        references = tuple(gy_content_hash(list(resolved[parent])) for parent in graph[name])
        resolved[name] = _action_diversity_key(indexed[name], predecessors=references)
    return {key for name, key in resolved.items() if indexed[name].enabled}


def _verified_source_intervention(item: GroundingDispositionRecord) -> InterventionSpec:
    """Resolve the action for this occurrence, including after JSON transport."""
    action = item.source_intervention
    if (
        action is None
        or item.proposal_id != f"gy_n4.{action.intervention_id}"
        or gy_content_hash(action.model_dump(mode="json")) != item.raw_candidate_hash
    ):
        raise ValueError("source_intervention_binding_mismatch")
    return action


def measure_generation_diversity(
    candidates: Sequence[ShadowGeneratedCandidate],
    *,
    min_required: int = 3,
    dispositions: Sequence[GroundingDispositionRecord] = (),
) -> GenerationDiversityReport:
    """Count distinct actions separately from attempts and executable candidates."""
    if dispositions:
        actions = [_verified_source_intervention(item) for item in dispositions]
        keys = _source_action_keys(actions)
    else:
        # A caller with only bound atoms can still measure their direct effects.
        keys = {candidate.diversity_key for candidate in candidates}
    operator_kinds = tuple(sorted({key[0] for key in keys}))
    target_selectors = tuple(sorted({key[1] for key in keys}))
    mechanisms = tuple(sorted({key[2] for key in keys}))
    parameterizations = tuple(sorted({key[3] for key in keys}))
    # Keep the legacy atom diagnostic separate from proposal measurements.
    observed_mechanisms = {candidate.diversity_key[2] for candidate in candidates}
    observed_mechanisms.update(item.disposition for item in dispositions)
    hardcode_detected = observed_mechanisms in ({"tax_subsidy"}, {"credit_guarantee"})
    candidate_count = len(dispositions) if dispositions else len(candidates)
    return GenerationDiversityReport(
        min_required=min_required,
        candidate_count=candidate_count,
        action_basis="source_interventions_v1" if dispositions else None,
        unique_diversity_key_count=len(keys),
        unique_operator_kinds=operator_kinds,
        unique_target_selectors=target_selectors,
        unique_mechanisms=mechanisms,
        unique_parameterizations=parameterizations,
        diverse_enough=candidate_count >= min_required and len(keys) >= min_required,
        domain_mechanism_hardcode_detected=hardcode_detected,
    )


def rank_shadow_candidates_with_graph_causal_surrogate(
    candidates: Sequence[ShadowGeneratedCandidate],
    *,
    design_problem: DesignProblem,
    repo_root: Path,
) -> tuple[SurrogateRanking, ...]:
    """Rank candidates for search/VOI using real owner inputs without certification."""

    try:
        substrate = load_l6_intervention_substrate(repo_root.resolve())
        routes = resolve_observation_manifest_routes(substrate)
    except (InterventionSubstrateError, OSError, ValueError):
        routes = None
    return _rank_shadow_candidates_from_routes(
        candidates, design_problem=design_problem, routes=routes
    )


def _rank_shadow_candidates_with_selected_substrate(
    candidates: Sequence[ShadowGeneratedCandidate],
    *,
    design_problem: DesignProblem,
    substrate: InterventionSubstrateBundle | None,
) -> tuple[SurrogateRanking, ...]:
    """Rank only from a selected context's L6, retaining the no-L6 fallback."""

    if substrate is None:
        routes = None
    elif type(substrate) is not InterventionSubstrateBundle:
        raise DesignGenerationError("native_retained_candidate_l6_untyped")
    else:
        try:
            routes = resolve_observation_manifest_routes(substrate)
        except (InterventionSubstrateError, OSError, ValueError):
            routes = None
    return _rank_shadow_candidates_from_routes(
        candidates, design_problem=design_problem, routes=routes
    )


def _require_native_retained_rankings(
    *,
    result: GenerationUnderAResult,
    design_problem: DesignProblem,
    substrate: InterventionSubstrateBundle | None,
) -> None:
    """Recompute the full Native search signal from its selected L6 basis."""
    expected = _rank_shadow_candidates_with_selected_substrate(
        result.candidates, design_problem=design_problem, substrate=substrate
    )
    if result.surrogate_rankings != expected:
        raise DesignGenerationError("native_retained_candidate_ranking_mismatch")


def _rank_shadow_candidates_from_routes(
    candidates: Sequence[ShadowGeneratedCandidate],
    *,
    design_problem: DesignProblem,
    routes: Sequence[ObservationMethodRoute] | None,
) -> tuple[SurrogateRanking, ...]:
    """Apply the canonical search-only arithmetic to the observed route basis."""

    if routes is not None:
        routed_families = tuple(row.family for row in routes if row.status == "routed")
        route_refs = tuple(f"observation_route:{row.family}:{row.content_hash}" for row in routes)
        trust: SurrogateTrustLevel = (
            "search_guiding" if len(routed_families) == len(routes) else "proposal_only"
        )
    else:
        routed_families = ()
        route_refs = ()
        trust = "proposal_only"
    owner_feature_refs = _resolved_surrogate_owner_feature_refs()
    if not owner_feature_refs:
        trust = "proposal_only"
    rankings: list[SurrogateRanking] = []
    target_tokens = _tokens(
        " ".join(
            (
                design_problem.outcome_of_interest.target_variable,
                design_problem.outcome_of_interest.metric_id,
                design_problem.problem_statement,
            )
        )
    )
    for index, candidate in enumerate(candidates):
        atom = candidate.atom
        feature_text = " ".join(
            (
                atom.operator_kind.trinity_kind,
                atom.direct_effect_bundle.mechanism_id,
                " ".join(atom.target_world_slots),
            )
        )
        overlap = len(target_tokens & _tokens(feature_text))
        route_bonus = min(0.25, 0.05 * len(routed_families))
        score = min(
            1.0,
            0.35 + route_bonus + 0.08 * len(atom.target_world_slots) + 0.04 * overlap,
        )
        rankings.append(
            SurrogateRanking(
                candidate_id=candidate.candidate_id,
                trust_level=trust,
                score=round(score, 6),
                voi_estimate=round(score * (1.0 + index / max(len(candidates), 1)), 6),
                promotion_allowed=False,
                feature_refs=(
                    atom.content_hash,
                    *owner_feature_refs,
                    *tuple(f"observation_family:{family}" for family in routed_families),
                    *route_refs,
                ),
                owner_refs=tuple(_SEARCH_SURROGATE_OWNERS),
            )
        )
    return tuple(rankings)


def default_firewall_evidence() -> tuple[FirewallEvidence, ...]:
    """Return the full P15/P32 set of signals that are not certificates."""

    return tuple(
        FirewallEvidence(
            evidence_kind=kind,
            authority_state="candidate_unverified",
            blocked_from_authority=True,
            reason="N4 proposer signal; only A Ring-2/N9 can promote",
        )
        for kind in NOT_CERTIFICATE_KINDS
    )


_STRANGLE_RECEIPT_SPECS: tuple[dict[str, Any], ...] = (
    {
        "predecessor_ref": "runtime.http.nl_pipeline.none_to_mock_generator_fork",
        "replacement_ref": (
            f"{DESIGN_GENERATION_PRODUCER_REF}.generate_design_candidate_bundle_under_a"
        ),
        "file": "src/polisyos/runtime/http/services/control/nl_pipeline.py",
        "forbidden": (
            "drafter = MockDrafterAgent()",
            "formalizer = MockFormalizerAgent()",
            "critic = MockCriticAgent()",
            "selected_variant = await _run_variant(None",
        ),
        "required": (
            "NaturalLanguagePipelineRefusalError",
            "_execute_nl_pipeline_for_contract_testing",
            "generate_design_candidate_bundle_under_a",
            "generation_unavailable",
            "n4_generation_terminal",
            "fabric_generation_bypass_blocked",
        ),
        "default_before": "llm_client None selected MockDrafter/MockFormalizer/MockCritic.",
        "default_after": (
            "missing model refuses; unavailable gateway returns N4 generation_unavailable."
        ),
        "disposition": "contract_testing_only",
        "removed_loc": "nl_pipeline.py:llm_client_none_mock_generator_fork",
    },
    {
        "predecessor_ref": "scientist.validation.policy_verified.mock_formalizer_tax_subsidy",
        "replacement_ref": (
            "polisyos.scientist.nodes.builtins.compile.formalize_verified_policy."
            "FormalizeVerifiedPolicyNode"
        ),
        "file": "src/polisyos/scientist/validation/policy_verified/service.py",
        "forbidden": (),
        "required": (
            "POLICY_VERIFIED_HARDCODED_FORMALIZER_STRANGLED",
            "INPUT_TRINITY_BUNDLE_REF",
        ),
        "default_before": (
            "verified-policy formalized a hardcoded tax_subsidy draft with MockFormalizer."
        ),
        "default_after": "verified-policy consumes a supplied real TrinityBundleRef by default.",
        "disposition": "supplied_real_or_typed_refusal",
        "removed_loc": "policy_verified/service.py:formalize_policy_option_set",
    },
    {
        "predecessor_ref": "pdc._impl.layer2_design_search.fixed_credit_guarantee_candidate",
        "replacement_ref": (
            "polisyos.pdc._impl.layer2_design_search."
            "run_s2_shadow_design_loop.input_derived_candidate_space"
        ),
        "file": "src/polisyos/pdc/_impl/layer2_design_search.py",
        "forbidden": (
            "s2_fixed_credit_guarantee_fixture_authorized: Literal[True] = True",
            "s2_fixed_credit_guarantee_fixture_authorized: bool = True",
            "def fixed_credit_guarantee_candidate",
        ),
        "required": (
            "instrument_families=list(input.instrument_families)",
            "_candidate_from_expansion",
            "source_authority=input.candidate_source_authority",
        ),
        "default_before": "S2 emitted a fixed credit_guarantee candidate as its replay body.",
        "default_after": "S2 candidate family and parameters derive from input-carried evidence.",
        "disposition": "input_derived_candidate_space",
        "removed_loc": "layer2_design_search.py:_candidate",
    },
)


def design_generation_strangle_receipts(
    repo_root: Path | None = None,
) -> tuple[dict[str, Any], ...]:
    """Recompute receipts fencing legacy/hardcoded generation paths from authority."""

    root = (repo_root or Path.cwd()).resolve()
    return tuple(_build_strangle_receipt(root, spec) for spec in _STRANGLE_RECEIPT_SPECS)


def validate_design_generation_strangle_receipts(
    repo_root: Path | None = None,
) -> tuple[dict[str, Any], ...]:
    """Return drift issues for the recomputed GY-N4 strangle receipts."""

    issues: list[dict[str, Any]] = []
    for receipt in design_generation_strangle_receipts(repo_root):
        if receipt.get("status") != "strangled":
            issues.append(
                {
                    "code": "design_generation_strangle_receipt_not_strangled",
                    "predecessor_ref": receipt.get("predecessor_ref"),
                    "status": receipt.get("status"),
                    "remaining_callers": receipt.get("remaining_callers"),
                }
            )
    return tuple(issues)


def _build_strangle_receipt(root: Path, spec: Mapping[str, Any]) -> dict[str, Any]:
    relative = str(spec["file"])
    path = root / relative
    source = path.read_text(encoding="utf-8") if path.is_file() else ""
    forbidden_hits = [item for item in spec["forbidden"] if item in source]
    missing_required = [item for item in spec["required"] if item not in source]
    ast_callers: list[dict[str, str]] = []
    if spec["predecessor_ref"] == (
        "pdc._impl.layer2_design_search.fixed_credit_guarantee_candidate"
    ):
        ast_callers = _s2_forbidden_candidate_callers(source)
    elif spec["predecessor_ref"] == "runtime.http.nl_pipeline.none_to_mock_generator_fork":
        ast_callers = _nl_pipeline_fixture_callers(root)
    elif spec["predecessor_ref"] == (
        "scientist.validation.policy_verified.mock_formalizer_tax_subsidy"
    ):
        ast_callers = _policy_verified_fixture_callers(root)
    status = "strangled" if not forbidden_hits and not missing_required else "drift"
    if ast_callers:
        status = "drift"
    return {
        "predecessor_ref": spec["predecessor_ref"],
        "replacement_ref": spec["replacement_ref"],
        "disposition": spec["disposition"],
        "status": status,
        "default_before": spec["default_before"],
        "default_after": spec["default_after"],
        "remaining_callers": (
            [
                {
                    "path": relative,
                    "reason": "forbidden_live_default_present",
                    "pattern": item,
                }
                for item in forbidden_hits
            ]
            + [
                {
                    "path": relative,
                    "reason": "required_guard_missing",
                    "pattern": item,
                }
                for item in missing_required
            ]
            + ast_callers
        ),
        "removed_loc": spec["removed_loc"],
        "verified_by": [
            f"{DESIGN_GENERATION_PRODUCER_REF}.validate_design_generation_strangle_receipts",
            "tools.quality.validation.check_layer3_gy_design_generation_contract",
        ],
    }


def _s2_forbidden_candidate_callers(source: str) -> list[dict[str, str]]:
    """Prove S2 candidate vocabulary and parameters derive from input data."""

    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return [
            {
                "path": "src/polisyos/pdc/_impl/layer2_design_search.py",
                "reason": "source_not_parseable",
                "pattern": str(exc),
            }
        ]
    issues: list[dict[str, str]] = []
    assigned_names = {
        target.id
        for node in tree.body
        if isinstance(node, (ast.Assign, ast.AnnAssign))
        for target in ((*node.targets,) if isinstance(node, ast.Assign) else (node.target,))
        if isinstance(target, ast.Name)
    }
    if "_INSTRUMENT_FAMILIES" in assigned_names or "credit_guarantee" in source:
        issues.append(
            {
                "path": "src/polisyos/pdc/_impl/layer2_design_search.py",
                "reason": "fixed_candidate_body_in_engine",
                "pattern": "credit_guarantee",
            }
        )
    if any(
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "_candidate"
        for node in ast.walk(tree)
    ):
        issues.append(
            {
                "path": "src/polisyos/pdc/_impl/layer2_design_search.py",
                "reason": "legacy_fixed_candidate_owner_present",
                "pattern": "_candidate",
            }
        )
    try:
        from polisyos.pdc import (
            Layer2S2DesignSearchInput,
            run_s2_shadow_design_loop,
        )

        shapes = (
            (
                ("energy_storage", "demand_response", "grid_efficiency"),
                {
                    "dispatch": ("peak_shaving", "load_shift"),
                    "ownership": ("municipal", "cooperative"),
                },
            ),
            (
                ("public_transit_fare", "service_frequency", "fleet_electrification"),
                {
                    "coverage": ("low_income", "all_riders"),
                    "timing": ("off_peak", "all_day"),
                },
            ),
        )
        for index, (families, parameters) in enumerate(shapes):
            input_row = Layer2S2DesignSearchInput.model_validate(
                {
                    "case_id": f"n4-s2-unseen-{index}",
                    "intent_ref": f"intent://n4-s2-unseen-{index}",
                    "grammar_ref": f"grammar://n4-s2-unseen-{index}",
                    "instrument_families": families,
                    "parameter_space": parameters,
                    "actor_ref": "actor://contract-probe",
                    "domain": "unseen_contract_probe",
                    "objective_refs": ("objective://outcome",),
                    "construct_refs": ("construct://outcome",),
                    "authority_profile_ref": "authority://shadow",
                    "generated_at": "2026-07-11T00:00:00Z",
                }
            )
            run = run_s2_shadow_design_loop(input_row)
            expected_params = {dimension: values[0] for dimension, values in parameters.items()}
            if not (
                run.grammar_expansion.instrument_families == list(families)
                and run.grammar_expansion.parameter_space
                == {dimension: list(values) for dimension, values in parameters.items()}
                and run.candidates[0].instrument_family == families[0]
                and run.candidates[0].parameterization == expected_params
                and run.search_ledger.instrument_family_coverage == list(families)
            ):
                issues.append(
                    {
                        "path": "src/polisyos/pdc/_impl/layer2_design_search.py",
                        "reason": "s2_fixed_candidate_derivation_not_data_driven",
                        "pattern": f"unseen_shape_{index}",
                    }
                )
    except Exception as exc:
        issues.append(
            {
                "path": "src/polisyos/pdc/_impl/layer2_design_search.py",
                "reason": "s2_candidate_derivation_probe_failed",
                "pattern": f"{type(exc).__name__}:{exc}",
            }
        )
    return issues


def _policy_verified_fixture_callers(root: Path) -> list[dict[str, str]]:
    """Census production calls and authority-shaped remnants of the verified-policy fixture."""

    source_root = root / "src"
    fixture_path = (
        source_root / "polisyos/scientist/validation/policy_verified/testing.py"
    ).resolve()
    service_path = (
        source_root / "polisyos/scientist/validation/policy_verified/service.py"
    ).resolve()
    node_path = (
        source_root / "polisyos/scientist/nodes/builtins/compile/formalize_verified_policy.py"
    ).resolve()
    issues: list[dict[str, str]] = []
    for path in source_root.rglob("*.py"):
        resolved = path.resolve()
        source = path.read_text(encoding="utf-8")
        if (
            resolved not in {service_path, node_path, fixture_path}
            and "formalize_policy_option_set_for_contract_testing" not in source
        ):
            continue
        try:
            tree = ast.parse(source)
        except SyntaxError as exc:
            if resolved in {service_path, node_path, fixture_path}:
                issues.append(
                    {
                        "path": path.relative_to(root).as_posix(),
                        "reason": "source_not_parseable",
                        "pattern": str(exc),
                    }
                )
            continue
        relative = path.relative_to(root).as_posix()
        if resolved != fixture_path:
            for call in (node for node in ast.walk(tree) if isinstance(node, ast.Call)):
                name = _ast_call_name(call)
                if name == "formalize_policy_option_set_for_contract_testing":
                    issues.append(
                        {
                            "path": relative,
                            "reason": "forbidden_contract_fixture_caller",
                            "pattern": name,
                        }
                    )
        if resolved == service_path:
            for function in (
                node
                for node in tree.body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name == "formalize_policy_option_set"
            ):
                call_names = {
                    _ast_call_name(call)
                    for call in ast.walk(function)
                    if isinstance(call, ast.Call)
                }
                constants = {
                    node.value
                    for node in ast.walk(function)
                    if isinstance(node, ast.Constant) and isinstance(node.value, str)
                }
                for forbidden in (
                    "MockFormalizerAgent",
                    "formalize_policy_option_set_for_contract_testing",
                    "put_json",
                ):
                    if forbidden in call_names:
                        issues.append(
                            {
                                "path": relative,
                                "reason": "authority_shaped_fixture_in_production_owner",
                                "pattern": forbidden,
                            }
                        )
                if "tax_subsidy" in constants:
                    issues.append(
                        {
                            "path": relative,
                            "reason": "fixed_fixture_body_in_production_owner",
                            "pattern": "tax_subsidy",
                        }
                    )
    if not fixture_path.is_file():
        issues.append(
            {
                "path": fixture_path.relative_to(root).as_posix(),
                "reason": "explicit_contract_fixture_missing",
                "pattern": "formalize_policy_option_set_for_contract_testing",
            }
        )
    return issues


def _nl_pipeline_fixture_callers(root: Path) -> list[dict[str, str]]:
    """Census NL mock reachability and require the production refusal/default flip."""

    source_root = root / "src"
    pipeline_path = (
        source_root / "polisyos/runtime/http/services/control/nl_pipeline.py"
    ).resolve()
    testing_path = (
        source_root / "polisyos/runtime/http/services/control/nl_pipeline_testing.py"
    ).resolve()
    lifecycle_path = (
        source_root / "polisyos/runtime/http/services/control/run_lifecycle.py"
    ).resolve()
    issues: list[dict[str, str]] = []
    parsed: dict[Path, ast.Module] = {}
    for path in (pipeline_path, testing_path, lifecycle_path):
        if not path.is_file():
            issues.append(
                {
                    "path": path.relative_to(root).as_posix(),
                    "reason": "required_owner_missing",
                    "pattern": path.name,
                }
            )
            continue
        try:
            parsed[path] = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError as exc:
            issues.append(
                {
                    "path": path.relative_to(root).as_posix(),
                    "reason": "source_not_parseable",
                    "pattern": str(exc),
                }
            )
    pipeline_tree = parsed.get(pipeline_path)
    if pipeline_tree is not None:
        functions = {
            node.name: node
            for node in ast.walk(pipeline_tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        production = functions.get("_execute_nl_pipeline")
        contract = functions.get("_execute_nl_pipeline_for_contract_testing")
        implementation = functions.get("_execute_nl_pipeline_impl")
        for name, function in (
            ("_execute_nl_pipeline", production),
            ("_execute_nl_pipeline_for_contract_testing", contract),
            ("_execute_nl_pipeline_impl", implementation),
        ):
            if function is None:
                issues.append(
                    {
                        "path": pipeline_path.relative_to(root).as_posix(),
                        "reason": "required_router_missing",
                        "pattern": name,
                    }
                )
        if production is not None:
            constants = {
                node.value
                for node in ast.walk(production)
                if isinstance(node, ast.Constant) and isinstance(node.value, str)
            }
            calls = {
                _ast_call_name(call) for call in ast.walk(production) if isinstance(call, ast.Call)
            }
            if "llm_model_unconfigured" not in constants:
                issues.append(
                    {
                        "path": pipeline_path.relative_to(root).as_posix(),
                        "reason": "production_empty_model_refusal_missing",
                        "pattern": "llm_model_unconfigured",
                    }
                )
            if "build_nl_contract_testing_agents" in calls:
                issues.append(
                    {
                        "path": pipeline_path.relative_to(root).as_posix(),
                        "reason": "contract_fixture_reachable_from_production_router",
                        "pattern": "build_nl_contract_testing_agents",
                    }
                )
        if implementation is not None:
            calls = {
                _ast_call_name(call)
                for call in ast.walk(implementation)
                if isinstance(call, ast.Call)
            }
            for mock_name in (
                "MockPIAgent",
                "MockDataNeedExtractorAgent",
                "MockDrafterAgent",
                "MockFormalizerAgent",
                "MockCriticAgent",
            ):
                if mock_name in calls:
                    issues.append(
                        {
                            "path": pipeline_path.relative_to(root).as_posix(),
                            "reason": "mock_constructor_in_shared_pipeline",
                            "pattern": mock_name,
                        }
                    )
    lifecycle_tree = parsed.get(lifecycle_path)
    if lifecycle_tree is not None:
        launch = next(
            (
                node
                for node in ast.walk(lifecycle_tree)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name == "launch_nl_run"
            ),
            None,
        )
        constants = (
            {
                node.value
                for node in ast.walk(launch)
                if isinstance(node, ast.Constant) and isinstance(node.value, str)
            }
            if launch is not None
            else set()
        )
        if "llm_model_unconfigured" not in constants:
            issues.append(
                {
                    "path": lifecycle_path.relative_to(root).as_posix(),
                    "reason": "launch_default_not_flipped",
                    "pattern": "llm_model_unconfigured",
                }
            )
    for path in source_root.rglob("*.py"):
        if path.resolve() == pipeline_path:
            continue
        source = path.read_text(encoding="utf-8")
        if "_execute_nl_pipeline_for_contract_testing" not in source:
            continue
        try:
            tree = ast.parse(source)
        except SyntaxError:
            continue
        if any(
            _ast_call_name(call) == "_execute_nl_pipeline_for_contract_testing"
            for call in ast.walk(tree)
            if isinstance(call, ast.Call)
        ):
            issues.append(
                {
                    "path": path.relative_to(root).as_posix(),
                    "reason": "contract_testing_lane_called_from_source",
                    "pattern": "_execute_nl_pipeline_for_contract_testing",
                }
            )
    return issues


def _ast_call_name(call: ast.Call) -> str:
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return ""


def firewall_issues_for_result(
    result: GenerationUnderAResult,
) -> tuple[dict[str, Any], ...]:
    """Behaviorally validate N4's role separation and shadow-only output."""

    issues: list[dict[str, Any]] = []
    if result.preflight.status != "supported" and result.status == "generated":
        issues.append({"code": "unsupported_model_not_rejected", "model_id": result.model_id})
    if result.status == "generated" and result.preflight.status != "supported":
        issues.append({"code": "generated_without_supported_preflight"})
    if (
        result.status == "generated"
        and result.preflight.live_model_ids
        and result.model_id not in result.preflight.live_model_ids
    ):
        issues.append({"code": "generated_model_not_in_live_catalog", "model_id": result.model_id})
    for candidate in result.candidates:
        if candidate.generator_path != _REAL_GENERATOR_PATH:
            issues.append(
                {
                    "code": "degraded_candidate_counted_real",
                    "candidate_id": candidate.candidate_id,
                }
            )
        candidate_promoted = (
            candidate.status != "candidate_unverified"
            or candidate.atom.status != "candidate_unverified"
        )
        if candidate_promoted:
            issues.append(
                {
                    "code": "candidate_reached_authority_without_A",
                    "candidate_id": candidate.candidate_id,
                }
            )
        if candidate.atom.world_model_record_ref.startswith("world_model_record_pending:"):
            issues.append(
                {
                    "code": "pending_world_model_record_ref_admitted",
                    "candidate_id": candidate.candidate_id,
                    "world_model_record_ref": candidate.atom.world_model_record_ref,
                }
            )
        try:
            validated = InterventionAtomBinding.model_validate(
                candidate.atom.model_dump(mode="json")
            )
            consume_intervention_atom_for_cycle(validated)
        except (TypeError, ValueError) as exc:
            issues.append(
                {
                    "code": "candidate_without_content_bound_atom",
                    "candidate_id": candidate.candidate_id,
                    "error": str(exc),
                }
            )
    disposition_by_candidate = {
        item.candidate_id: item
        for item in result.grounding_dispositions
        if item.disposition == "shadow_bound" and item.candidate_id
    }
    for candidate in result.candidates:
        disposition = disposition_by_candidate.get(candidate.candidate_id)
        if disposition is None:
            issues.append(
                {
                    "code": "candidate_bound_without_grounding_disposition",
                    "candidate_id": candidate.candidate_id,
                }
            )
            continue
        parsed = candidate.provenance.parsed_candidate
        chain = disposition.certificate_chain
        causal_context = candidate.atom.causal_do_expr.context
        assumptions = tuple(
            _string_values(
                causal_context.get("assumptions") if isinstance(causal_context, Mapping) else ()
            )
        )
        if parsed.get("grounding_relation_content_hash") != chain.cg1_content_hash:
            issues.append(
                {
                    "code": "candidate_grounding_relation_hash_mismatch",
                    "candidate_id": candidate.candidate_id,
                }
            )
        if parsed.get("grounding_decision_content_hash") != chain.cg2_content_hash:
            issues.append(
                {
                    "code": "candidate_grounding_decision_hash_mismatch",
                    "candidate_id": candidate.candidate_id,
                }
            )
        if f"grounding_relation_content_hash:{chain.cg1_content_hash}" not in assumptions:
            issues.append(
                {
                    "code": "candidate_atom_missing_grounding_relation_assumption",
                    "candidate_id": candidate.candidate_id,
                }
            )
        if chain.cg1_content_hash not in candidate.atom.provenance_refs:
            issues.append(
                {
                    "code": "candidate_atom_missing_grounding_relation_provenance",
                    "candidate_id": candidate.candidate_id,
                }
            )
    for disposition in result.grounding_dispositions:
        if disposition.status != "candidate_unverified":
            issues.append(
                {
                    "code": "grounding_disposition_not_shadow",
                    "proposal_id": disposition.proposal_id,
                }
            )
        if disposition.disposition == "shadow_bound":
            if not disposition.certificate_chain.cg1_content_hash:
                issues.append(
                    {
                        "code": "shadow_binding_without_grounding_relation_certificate",
                        "proposal_id": disposition.proposal_id,
                    }
                )
            if disposition.selected_relation not in {
                "exact",
                "certified-specialization",
            }:
                issues.append(
                    {
                        "code": "shadow_binding_without_identifying_grounding_relation",
                        "proposal_id": disposition.proposal_id,
                    }
                )
    for evidence in result.firewall_evidence:
        evidence_reached_authority = (
            evidence.authority_state != "candidate_unverified"
            or not evidence.blocked_from_authority
        )
        if evidence.evidence_kind in NOT_CERTIFICATE_KINDS and evidence_reached_authority:
            issues.append(
                {
                    "code": "not_certificate_reached_authority",
                    "evidence_kind": evidence.evidence_kind,
                }
            )
    for ranking in result.surrogate_rankings:
        if ranking.trust_level != "certified" and ranking.promotion_allowed:
            issues.append(
                {
                    "code": "surrogate_below_certified_promoted",
                    "candidate_id": ranking.candidate_id,
                }
            )
    if result.diversity_report.domain_mechanism_hardcode_detected:
        issues.append({"code": "domain_mechanism_hardcode_detected"})
    if result.status == "generated" and not result.diversity_report.diverse_enough:
        issues.append({"code": "insufficient_diverse_model_generated_candidates"})
    issues.extend(validate_design_generation_strangle_receipts())
    return tuple(issues)


def _selected_program_graph_link_registries(
    linkage_context: N4SelectedProgramGraphLinkContext | None,
    *,
    design_problem: DesignProblem,
    context: CycleSubstrateContext | None,
    bundle: TrinityBundle,
) -> RegistryBundle | None:
    """Resolve one selected Core registry ABI for an ordinary V4 candidate."""
    if linkage_context is None:
        return None
    if type(linkage_context) is not N4SelectedProgramGraphLinkContext:
        raise DesignGenerationError("n4_selected_program_graph_link_context_untyped")
    if context is None:
        raise DesignGenerationError("n4_selected_program_graph_cycle_context_missing")
    from polisyos.ir import RegistryBundle
    from polisyos.runtime.quality.cycle_substrate import cycle_job_profile_selection_ref
    from polisyos.runtime.quality.world_model_record import world_model_artifact_views

    linkage_type = type(linkage_context.linkage)
    linkage = linkage_type.model_validate(linkage_context.linkage.model_dump(mode="python"))
    if (
        type(linkage) is N4SelectedProgramGraphLinkageV2
        and linkage.context_content_hash != context.content_hash
    ):
        raise DesignGenerationError("n4_native_selected_program_graph_context_mismatch")
    registry_content = linkage_context.registry_content
    views = world_model_artifact_views(context.world_model_record)
    if (
        linkage.profile_selection_ref != cycle_job_profile_selection_ref(design_problem)
        or linkage.registry_bundle_ref != registry_content.bundle_ref
        or views.registry_bundle_ref is None
        or artifact_ref_identity_key(views.registry_bundle_ref)
        != artifact_ref_identity_key(linkage.registry_bundle_ref)
        or str(bundle.model_spec.registry_bundle_ref)
        != str(linkage.registry_bundle_ref.artifact_id)
    ):
        raise DesignGenerationError("n4_selected_program_graph_link_context_binding_mismatch")
    return RegistryBundle(
        schema_version="1.0",
        mechanisms=registry_content.mechanism_registry,
        slots=registry_content.slot_registry,
        merge_rules=registry_content.merge_registry,
        constraints=registry_content.constraint_registry,
        selector_fields=registry_content.selector_field_registry,
        units=registry_content.units_registry,
        metrics=registry_content.metric_registry,
    )


def _link_selected_program_graph_intervention(
    *,
    bundle: TrinityBundle,
    intervention: InterventionSpec,
    linkage_context: N4SelectedProgramGraphLinkContext,
    registries: RegistryBundle,
    required_do_slots: Sequence[str],
) -> LinkedIntervention:
    """Link the N4 action and cover its selected do target with exact ABI writes."""
    from polisyos.ir import RegistryBundle

    if type(bundle) is not TrinityBundle or type(registries) is not RegistryBundle:
        raise DesignGenerationError("n4_selected_program_graph_link_input_untyped")
    selected_policy = bundle.policy_spec.model_copy(update={"interventions": [intervention]})
    selected_bundle = bundle.model_copy(update={"policy_spec": selected_policy})
    linked_bundle, report = link_trinity(
        selected_bundle,
        registries,
        allow_extra_params=True,
        strict=True,
    )
    rows = tuple(linked_bundle.bindings.interventions)
    actual_writes = tuple(rows[0].writes_slots) if len(rows) == 1 else ()
    required_targets = tuple(required_do_slots)
    if (
        not report.ok
        or len(rows) != 1
        or rows[0].intervention_id != intervention.intervention_id
        or rows[0].mechanism_id != intervention.kind
        or not actual_writes
        or len(actual_writes) != len(set(actual_writes))
        or not required_targets
        or len(required_targets) != len(set(required_targets))
        or not set(required_targets).issubset(actual_writes)
        or len(rows[0].reads_slots) != len(set(rows[0].reads_slots))
    ):
        raise DesignGenerationError("n4_selected_program_graph_candidate_link_refused")
    if artifact_ref_identity_key(
        linkage_context.linkage.registry_bundle_ref
    ) != artifact_ref_identity_key(linkage_context.registry_content.bundle_ref):
        raise DesignGenerationError("n4_selected_program_graph_registry_content_mismatch")
    return rows[0]


def _link_selected_program_graph_grounding(
    *,
    bundle: TrinityBundle,
    intervention: InterventionSpec,
    cg1: GroundingRelationCertificate,
    cg2: GroundingDecisionCertificate,
    linkage_context: N4SelectedProgramGraphLinkContext,
    registries: RegistryBundle,
) -> LinkedIntervention:
    """Recompute one grounded action through the selected V4 registry ABI."""
    selected_atom_id = _selected_atom_id_from_cg1(cg1)
    selected_atom = _selected_atom_payload(cg1, selected_atom_id)
    signature = _mapping(selected_atom.get("signature"))
    operator_kind = _id_token(signature.get("op"))
    target_slots = tuple(_string_values(signature.get("X_do") or signature.get("target")))
    if not selected_atom_id or not operator_kind or not target_slots:
        raise DesignGenerationError("grounding_certificate_identifying_atom_missing")
    grounded_intervention = _intervention_for_grounded_atom(
        intervention,
        operator_kind=operator_kind,
        cg1=cg1,
        cg2=cg2,
        selected_atom_id=selected_atom_id,
    )
    return _link_selected_program_graph_intervention(
        bundle=bundle,
        intervention=grounded_intervention,
        linkage_context=linkage_context,
        registries=registries,
        required_do_slots=target_slots,
    )


def _content_bound_candidates(
    *,
    design_problem: DesignProblem,
    design_problem_ref: str,
    bundle: TrinityBundle,
    model_id: str,
    draft_path: GeneratorPath,
    formalizer_path: GeneratorPath,
    critic_path: GeneratorPath,
    critique_verdict: str,
    calls: tuple[LLMGenerationCall, ...],
    repo_root: Path,
    world_model_record_ref: str | None,
    reference: CredalReference | None,
    relation_engine: GroundingRelationEngine | None = None,
    cycle_substrate_context: CycleSubstrateContext | None = None,
    selected_program_graph_link_context: N4SelectedProgramGraphLinkContext | None = None,
    grounding_run_budget: GroundingRunBudget | None = None,
    source_capture: _N4SourceCapture | None = None,
) -> tuple[tuple[ShadowGeneratedCandidate, ...], tuple[GroundingDispositionRecord, ...]]:
    context = None
    context_l6_bundle = None
    if cycle_substrate_context is not None:
        context = _cycle_substrate_context_for_problem(
            cycle_substrate_context,
            design_problem=design_problem,
            repo_root=repo_root,
        )
        world_record = context.world_model_record
        resolved_world_model_record_ref = world_record.world_model_record_id
        if (
            world_model_record_ref is not None
            and world_model_record_ref != resolved_world_model_record_ref
        ):
            raise DesignGenerationError("cycle_substrate_world_model_ref_mismatch")
        if context.candidate_levers or context.source_profile is not None:
            context_l6_bundle = context.intervention_substrate or load_l6_intervention_substrate(
                repo_root.resolve()
            )
    else:
        world_record = None
        resolved_world_model_record_ref = world_model_record_ref
    selected_link_registries = _selected_program_graph_link_registries(
        selected_program_graph_link_context,
        design_problem=design_problem,
        context=context,
        bundle=bundle,
    )
    if resolved_world_model_record_ref is None:
        world_record = production_composed_world_model_record(repo_root.resolve())
        resolved_world_model_record_ref = world_record.world_model_record_id
    if str(resolved_world_model_record_ref).startswith("world_model_record_pending:"):
        raise DesignGenerationError(
            "world_model_record_ref_pending",
            str(resolved_world_model_record_ref),
        )
    if reference is None:
        try:
            reference = build_credal_reference(
                repo_root,
                world_model_record=world_record,
            )
        except (OSError, RuntimeError, ValueError) as exc:
            raise DesignGenerationError(
                "credal_reference_unavailable",
                type(exc).__name__,
            ) from exc
    relation_engine = relation_engine or GroundingRelationEngine(reference)
    bind_gate = GroundingBindGate(reference, run_budget=grounding_run_budget)
    if source_capture is not None:
        source_capture.reference = reference
        source_capture.context = context
    admission_engine = GroundingAdmissionEngine(reference)
    phrasing_engine = GroundingPhrasingDefenseEngine(reference)
    if getattr(relation_engine, "reference", None) is reference:
        phrasing_engine._full_relation_engine = relation_engine
    active_controller = GroundingActiveController(reference)
    legacy = _legacy_exact_match_report(bundle, repo_root=repo_root)
    bundle_ref = gy_content_hash(bundle.model_dump(mode="json"))
    policy_spec_ref = gy_content_hash(bundle.policy_spec.model_dump(mode="json"))
    prompt_hashes = tuple(call.prompt_hash for call in calls)
    raw_responses = tuple(call.raw_llm_response for call in calls if call.raw_llm_response)
    candidates: list[ShadowGeneratedCandidate] = []
    dispositions: list[GroundingDispositionRecord] = []
    strict_trace = bool(
        source_capture is not None and source_capture.require_native_retained_grounding_trace
    )
    for index, intervention in enumerate(bundle.policy_spec.interventions):
        proposal_id = f"gy_n4.{intervention.intervention_id}"
        proposal = _grounding_proposal_for_intervention(
            intervention,
            design_problem=design_problem,
            bundle_ref=bundle_ref,
        )
        cg1 = relation_engine.certificate_for(proposal, proposal_id=proposal_id)
        cg2 = bind_gate.certificate_for(cg1)
        cg3 = admission_engine.decide(cg2, cg1_certificate=cg1)
        phrasing_runs: list[GroundingPhrasingPipelineRun] = []
        proxy_gap, quarantine = _cg4_proxy_gap_records(
            phrasing_engine,
            proposal,
            proposal_id=proposal_id,
            run_capture=phrasing_runs if strict_trace else None,
            primary_certificates=(cg1, cg2, cg3) if strict_trace else None,
        )
        cg5 = _cg5_action_certificate(
            active_controller,
            proposal=proposal,
            proposal_id=proposal_id,
            cg1=cg1,
            cg2=cg2,
            cg3=cg3,
            proxy_gap=proxy_gap,
            strict=strict_trace,
        )
        legacy_disposition, legacy_issues = _legacy_linker_disposition(
            legacy,
            intervention_index=index,
        )
        bridge_records = _bridge_missing_records(
            cg3=cg3,
            proxy_gap=proxy_gap,
            quarantine=quarantine,
            cg5=cg5,
        )
        chain = _grounding_certificate_chain(
            cg1=cg1,
            cg2=cg2,
            cg3=cg3,
            proxy_gap=proxy_gap,
            quarantine=quarantine,
            cg5=cg5,
        )
        raw_candidate_hash = gy_content_hash(intervention.model_dump(mode="json"))
        lever_resolution: InterventionLeverRefusal | None = None
        if context is not None and (context.candidate_levers or context.source_profile is not None):
            candidate_lever_ref = _candidate_lever_reference(intervention)
            matching_context_levers = tuple(
                candidate
                for candidate in context.candidate_levers
                if candidate_lever_ref in {candidate.instrument, candidate.lever_id}
            )
            if len(matching_context_levers) != 1:
                dispositions.append(
                    GroundingDispositionRecord(
                        proposal_id=proposal_id,
                        raw_candidate_hash=raw_candidate_hash,
                        source_intervention=intervention,
                        disposition="unknown_blocked",
                        selected_relation=cg1.selected_relation,
                        identified_atom_id=_selected_atom_id_from_cg1(cg1),
                        cg2_decision=cg2.decision,
                        cg2_reason=cg2.decisive_reason,
                        cg3_decision=cg3.decision,
                        cg3_reason=cg3.decisive_reason,
                        rejected_cause={
                            "code": "cycle_substrate_candidate_lever_unresolved",
                            "operator_kind": str(intervention.kind),
                            "candidate_lever_id": candidate_lever_ref or None,
                            "resolved_count": len(matching_context_levers),
                            "context_binding_hash": context.context_binding_hash,
                        },
                        legacy_exact_match=legacy_disposition,
                        legacy_linker_issues=legacy_issues,
                        certificate_chain=chain,
                        bridge_missing_records=bridge_records,
                    )
                )
                continue
            if context_l6_bundle is None:
                raise DesignGenerationError("cycle_substrate_l6_bundle_missing")
            resolved_lever = resolve_intervention_lever(
                context_l6_bundle,
                operator_kind=candidate_lever_ref,
                parameter_value=_candidate_parameter_value(intervention),
                world_model_record=context.world_model_record,
                cycle_substrate_context=context,
            )
            if not isinstance(resolved_lever, InterventionLeverRefusal):
                raise DesignGenerationError("candidate_unbound_lever_resolved_as_world_bound")
            lever_resolution = resolved_lever
        if lever_resolution is not None and cg1.selected_relation in {
            "exact",
            "certified-specialization",
        }:
            dispositions.append(
                GroundingDispositionRecord(
                    proposal_id=proposal_id,
                    raw_candidate_hash=raw_candidate_hash,
                    source_intervention=intervention,
                    disposition="non_binding_abstain",
                    selected_relation=cg1.selected_relation,
                    identified_atom_id=_selected_atom_id_from_cg1(cg1),
                    cg2_decision=cg2.decision,
                    cg2_reason=cg2.decisive_reason,
                    cg3_decision=cg3.decision,
                    cg3_reason=cg3.decisive_reason,
                    rejected_cause={
                        "code": "candidate_unbound_world_slot",
                        "lever_resolution_ref": lever_resolution.content_hash,
                    },
                    legacy_exact_match=legacy_disposition,
                    legacy_linker_issues=legacy_issues,
                    certificate_chain=chain,
                    bridge_missing_records=bridge_records,
                    lever_resolution=lever_resolution,
                )
            )
            continue
        if cg1.selected_relation in {"exact", "certified-specialization"}:
            try:
                selected_linked_intervention = None
                if selected_program_graph_link_context is not None:
                    if selected_link_registries is None:
                        raise DesignGenerationError(
                            "n4_selected_program_graph_registry_not_resolved"
                        )
                    selected_linked_intervention = _link_selected_program_graph_grounding(
                        bundle=bundle,
                        intervention=intervention,
                        cg1=cg1,
                        cg2=cg2,
                        linkage_context=selected_program_graph_link_context,
                        registries=selected_link_registries,
                    )
                candidate = _shadow_candidate_from_grounding(
                    design_problem=design_problem,
                    design_problem_ref=design_problem_ref,
                    intervention=intervention,
                    model_id=model_id,
                    draft_path=draft_path,
                    formalizer_path=formalizer_path,
                    critic_path=critic_path,
                    critique_verdict=critique_verdict,
                    bundle_ref=bundle_ref,
                    policy_spec_ref=policy_spec_ref,
                    prompt_hashes=prompt_hashes,
                    raw_responses=raw_responses,
                    cg1=cg1,
                    cg2=cg2,
                    resolved_world_model_record_ref=str(resolved_world_model_record_ref),
                    world_record=world_record,
                    linked_intervention=selected_linked_intervention,
                    selected_program_graph_linkage=(
                        selected_program_graph_link_context.linkage
                        if selected_program_graph_link_context is not None
                        else None
                    ),
                )
            except (InterventionSubstrateError, ValueError) as exc:
                dispositions.append(
                    GroundingDispositionRecord(
                        proposal_id=proposal_id,
                        raw_candidate_hash=raw_candidate_hash,
                        source_intervention=intervention,
                        disposition="unknown_blocked",
                        selected_relation=cg1.selected_relation,
                        identified_atom_id=_selected_atom_id_from_cg1(cg1),
                        cg2_decision=cg2.decision,
                        cg2_reason=cg2.decisive_reason,
                        cg3_decision=cg3.decision,
                        cg3_reason=cg3.decisive_reason,
                        rejected_cause={
                            "code": "shadow_atom_binding_failed",
                            "error": str(exc),
                        },
                        legacy_exact_match=legacy_disposition,
                        legacy_linker_issues=legacy_issues,
                        certificate_chain=chain,
                        bridge_missing_records=bridge_records,
                    )
                )
                continue
            candidates.append(candidate)
            if source_capture is not None:
                source_capture.candidates.append(
                    GenerationCandidateSource(
                        candidate_id=candidate.candidate_id,
                        intervention_id=intervention.intervention_id,
                        proposal_id=proposal_id,
                        proposal=proposal,
                        grounding_relation_certificate=cg1,
                        grounding_decision_certificate=cg2,
                        native_retained_grounding_trace=(
                            NativeRetainedGroundingTrace(
                                admission_certificate=cg3,
                                phrasing_run=phrasing_runs[0],
                                proxy_gap_risk=proxy_gap,
                                quarantine_handoff=quarantine,
                                action_certificate=cg5,
                            )
                            if strict_trace
                            else None
                        ),
                    )
                )
            dispositions.append(
                GroundingDispositionRecord(
                    proposal_id=proposal_id,
                    candidate_id=candidate.candidate_id,
                    raw_candidate_hash=raw_candidate_hash,
                    source_intervention=intervention,
                    disposition="shadow_bound",
                    selected_relation=cg1.selected_relation,
                    identified_atom_id=_selected_atom_id_from_cg1(cg1),
                    shadow_atom_content_hash=candidate.atom.content_hash,
                    cg2_decision=cg2.decision,
                    cg2_reason=cg2.decisive_reason,
                    cg3_decision=cg3.decision,
                    cg3_reason=cg3.decisive_reason,
                    legacy_exact_match=legacy_disposition,
                    legacy_linker_issues=legacy_issues,
                    certificate_chain=chain,
                    bridge_missing_records=bridge_records,
                    lever_resolution=lever_resolution,
                )
            )
            continue
        if cg1.selected_relation == "false-analog":
            dispositions.append(
                GroundingDispositionRecord(
                    proposal_id=proposal_id,
                    raw_candidate_hash=raw_candidate_hash,
                    source_intervention=intervention,
                    disposition="veto_false_analog",
                    selected_relation=cg1.selected_relation,
                    identified_atom_id=_selected_atom_id_from_cg1(cg1),
                    cg2_decision=cg2.decision,
                    cg2_reason=cg2.decisive_reason,
                    cg3_decision=cg3.decision,
                    cg3_reason=cg3.decisive_reason,
                    rejected_cause=_false_analog_cause(cg1),
                    legacy_exact_match=legacy_disposition,
                    legacy_linker_issues=legacy_issues,
                    certificate_chain=chain,
                    bridge_missing_records=bridge_records,
                    lever_resolution=lever_resolution,
                )
            )
            continue
        disposition: GroundingDispositionKind = (
            "novel_cg3"
            if cg1.selected_relation == "novel-candidate" or cg2.decision == "novel_candidate"
            else "non_binding_abstain"
        )
        if cg1.selected_relation in {"unknown", "blocked"}:
            disposition = "unknown_blocked"
        dispositions.append(
            GroundingDispositionRecord(
                proposal_id=proposal_id,
                raw_candidate_hash=raw_candidate_hash,
                source_intervention=intervention,
                disposition=disposition,
                selected_relation=cg1.selected_relation,
                identified_atom_id=_selected_atom_id_from_cg1(cg1),
                cg2_decision=cg2.decision,
                cg2_reason=cg2.decisive_reason,
                cg3_decision=cg3.decision,
                cg3_reason=cg3.decisive_reason,
                rejected_cause=_non_binding_cause(cg1, cg2, cg3),
                legacy_exact_match=legacy_disposition,
                legacy_linker_issues=legacy_issues,
                certificate_chain=chain,
                bridge_missing_records=bridge_records,
                lever_resolution=lever_resolution,
            )
        )
    return tuple(candidates), tuple(dispositions)


def _candidate_lever_reference(intervention: InterventionSpec) -> str:
    """Return one exact candidate-only lever ref without normalizing its value."""

    explicit = intervention.params.get("candidate_lever_id")
    if explicit is None:
        return str(intervention.kind)
    if not isinstance(explicit, str):
        return ""
    return explicit.strip()


def _candidate_parameter_value(intervention: InterventionSpec, *, default: object = 0) -> object:
    """Return one candidate-authored value for the resolver attempt."""

    for key, value in sorted(intervention.params.items()):
        if key not in {
            "effect_path",
            "estimand",
            "candidate_lever_id",
            "outcome_slots",
            "sign",
            "target_world_slot",
        }:
            return value
    return default


def _lever_space_prompt_slice_payload(
    *,
    design_problem_id: str,
    entries: Sequence[LeverSpaceSliceEntry],
    owner_refs: Sequence[str],
    source_context_content_hash: str | None = None,
    source_profile_content_hash: str | None = None,
) -> dict[str, Any]:
    """Build the canonical content-hash payload for one prompt slice."""

    payload: dict[str, Any] = {
        "design_problem_id": design_problem_id,
        "entries": [entry.model_dump(mode="json") for entry in entries],
        "owner_refs": list(owner_refs),
        "non_constraining": True,
    }
    if source_context_content_hash is not None:
        payload["source_context_content_hash"] = source_context_content_hash
        payload["source_profile_content_hash"] = source_profile_content_hash
    return payload


def _selected_candidate_slice(
    design_problem: DesignProblem, context: CycleSubstrateContext
) -> LeverSpacePromptSlice:
    """Project the exact ordered candidate rows, including a verified empty set."""
    entries = tuple(
        LeverSpaceSliceEntry(
            operator_kind=candidate.lever_id,
            instrument=candidate.instrument,
            aliases=(candidate.instrument, candidate.target_concept),
            target_world_slots=(),
            source_refs=tuple(
                dict.fromkeys(
                    (
                        *candidate.source_refs,
                        candidate.entry_content_hash,
                        candidate.selected_registry_entry_hash,
                        context.substrate_registry_content_hash,
                        context.world_model_record_content_hash,
                    )
                )
            ),
            binding_status="candidate_unbound",
            candidate_entry_content_hash=candidate.entry_content_hash,
            context_binding_hash=context.context_binding_hash,
            substrate_registry_content_hash=(context.substrate_registry_content_hash),
            world_model_record_content_hash=(context.world_model_record_content_hash),
        )
        for candidate in context.candidate_levers
    )
    owner_refs = tuple(
        str(item)
        for item in dict.fromkeys(
            (
                context.source_pack_content_hash,
                context.substrate_input_content_hash,
                context.substrate_registry_content_hash,
                context.world_model_record_content_hash,
                context.context_binding_hash,
                context.content_hash if context.source_profile is not None else None,
                context.source_profile.content_hash if context.source_profile is not None else None,
            )
        )
        if item
    )
    source_context_content_hash = (
        context.content_hash if context.source_profile is not None else None
    )
    source_profile_content_hash = (
        context.source_profile.content_hash if context.source_profile is not None else None
    )
    payload = _lever_space_prompt_slice_payload(
        design_problem_id=design_problem.design_problem_id,
        entries=entries,
        owner_refs=owner_refs,
        source_context_content_hash=source_context_content_hash,
        source_profile_content_hash=source_profile_content_hash,
    )
    return LeverSpacePromptSlice(
        status="derived",
        content_hash=gy_content_hash(payload),
        entries=entries,
        owner_refs=owner_refs,
        source_context_content_hash=source_context_content_hash,
        source_profile_content_hash=source_profile_content_hash,
    )


def derive_lever_space_prompt_slice(
    design_problem: DesignProblem,
    *,
    repo_root: Path,
    reference: CredalReference | None = None,
    cycle_substrate_context: CycleSubstrateContext | None = None,
) -> LeverSpacePromptSlice:
    """Derive the non-authoritative RAG-in-prompt lever slice from live owners."""

    if cycle_substrate_context is not None:
        context = _cycle_substrate_context_for_problem(
            cycle_substrate_context,
            design_problem=design_problem,
            repo_root=repo_root,
        )
        if context.candidate_levers or context.source_profile is not None:
            return _selected_candidate_slice(design_problem, context)
        if context.intervention_substrate is not None:
            return _world_bound_lever_space_prompt_slice(
                design_problem,
                context=context,
            )
    try:
        bundle = load_l6_intervention_substrate(repo_root.resolve())
    except (InterventionSubstrateError, OSError, RuntimeError, ValueError) as exc:
        return LeverSpacePromptSlice(
            status="unavailable",
            failure_reason=f"owner_slice_derivation_failed:{type(exc).__name__}",
        )
    if reference is None:
        return LeverSpacePromptSlice(
            status="unavailable",
            failure_reason="owner_slice_derivation_failed:credal_reference_missing",
        )
    atom_facts = _reference_atom_prompt_facts(reference)
    entries: list[LeverSpaceSliceEntry] = []
    allowed_ops = {
        _id_token(item)
        for item in design_problem.candidate_lever_space.allowed_operator_kinds
        if str(item).strip()
    }
    problem_tokens = _design_problem_filter_tokens(design_problem)
    for operator_kind, raw in sorted(bundle.knob_dictionary.items()):
        raw_knob = _mapping(raw)
        if not raw_knob:
            continue
        aliases = _owner_aliases_for_operator(
            str(operator_kind),
            raw_knob=raw_knob,
            lex_intervention_map=bundle.lex_intervention_map,
        )
        if not _operator_in_prompt_slice(
            str(operator_kind),
            aliases=aliases,
            allowed_ops=allowed_ops,
            problem_tokens=problem_tokens,
        ):
            continue
        owner_fact = atom_facts.get(str(operator_kind), {})
        mechanism = _owner_mechanism_entry(bundle, str(operator_kind))
        target_world_slots = tuple(
            _string_values(mechanism.get("writes_slots"))
            or _string_values(owner_fact.get("target_world_slots"))
        )
        if not target_world_slots:
            continue
        parameter_key, parameter_bounds, unit = _compact_parameter_facts(raw_knob, mechanism)
        entries.append(
            LeverSpaceSliceEntry(
                operator_kind=str(operator_kind),
                aliases=aliases,
                target_world_slots=target_world_slots,
                unit=unit,
                parameter_key=parameter_key,
                parameter_bounds=parameter_bounds,
                sign_semantics=str(owner_fact.get("sign") or "") or None,
                expected_outcome_slots=tuple(_string_values(owner_fact.get("outcome_slots"))),
                effect_path=tuple(_string_values(owner_fact.get("effect_path"))),
                source_refs=(
                    bundle.source_refs.get("intervention_knob_dictionary", ""),
                    bundle.source_refs.get("owner_authority_bindings", ""),
                    bundle.source_content_hashes.get(
                        "intervention_knob_dictionary",
                        bundle.content_hash,
                    ),
                    bundle.source_content_hashes.get("owner_authority_bindings", ""),
                ),
            )
        )
    if not entries:
        return LeverSpacePromptSlice(
            status="unavailable",
            failure_reason="owner_slice_empty_after_design_problem_filter",
        )
    owner_refs = (
        bundle.source_refs.get("intervention_knob_dictionary", ""),
        bundle.source_refs.get("lex_intervention_map", ""),
        bundle.source_refs.get("slot_family_manifest", ""),
        bundle.source_refs.get("owner_authority_bindings", ""),
        bundle.source_content_hashes.get("intervention_knob_dictionary", ""),
        bundle.source_content_hashes.get("lex_intervention_map", ""),
        bundle.source_content_hashes.get("slot_family_manifest", ""),
        bundle.source_content_hashes.get("owner_authority_bindings", ""),
    )
    selected = tuple(
        LeverSpaceSliceEntry.model_validate(item)
        for item in _cap_lever_space_entries(entries, design_problem=design_problem)
    )
    if not selected:
        return LeverSpacePromptSlice(
            status="unavailable",
            failure_reason="owner_slice_budget_exhausted",
        )
    selected_owner_refs = tuple(item for item in owner_refs if item)
    payload = _lever_space_prompt_slice_payload(
        design_problem_id=design_problem.design_problem_id,
        entries=selected,
        owner_refs=selected_owner_refs,
    )
    return LeverSpacePromptSlice(
        status="derived",
        content_hash=gy_content_hash(payload),
        entries=selected,
        owner_refs=selected_owner_refs,
    )


def _world_bound_lever_space_prompt_slice(
    design_problem: DesignProblem,
    *,
    context: CycleSubstrateContext,
) -> LeverSpacePromptSlice:
    """Derive the active world's real L6 vocabulary without model filtering."""

    bundle = context.intervention_substrate
    if bundle is None:
        return LeverSpacePromptSlice(
            status="unavailable",
            failure_reason="context_bound_l6_bundle_missing",
        )
    entries: list[LeverSpaceSliceEntry] = []
    for operator_kind, raw in sorted(bundle.knob_dictionary.items()):
        raw_knob = _mapping(raw)
        if not raw_knob or "default" not in raw_knob:
            continue
        try:
            resolution = resolve_intervention_lever(
                bundle,
                operator_kind=str(operator_kind),
                parameter_value=raw_knob["default"],
                world_model_record=context.world_model_record,
                cycle_substrate_context=context,
            )
        except (InterventionSubstrateError, ValueError):
            continue
        if not isinstance(resolution, InterventionLeverResolution):
            continue
        mechanism = _owner_mechanism_entry(bundle, str(operator_kind))
        parameter_key, parameter_bounds, unit = _compact_parameter_facts(
            raw_knob,
            mechanism,
        )
        entries.append(
            LeverSpaceSliceEntry(
                operator_kind=str(operator_kind),
                instrument=str(operator_kind),
                aliases=_owner_aliases_for_operator(
                    str(operator_kind),
                    raw_knob=raw_knob,
                    lex_intervention_map=bundle.lex_intervention_map,
                ),
                target_world_slots=resolution.target_world_slots,
                unit=unit,
                parameter_key=parameter_key,
                parameter_bounds=parameter_bounds,
                source_refs=tuple(
                    item
                    for item in dict.fromkeys(
                        (
                            bundle.source_refs.get("owner_authority_bindings", ""),
                            resolution.content_hash,
                        )
                    )
                    if item
                ),
                binding_status="world_bound",
                context_binding_hash=context.context_binding_hash,
                substrate_registry_content_hash=(context.substrate_registry_content_hash),
                world_model_record_content_hash=(context.world_model_record_content_hash),
            )
        )
    selected = _cap_lever_space_entries(entries, design_problem=design_problem)
    if not selected:
        return LeverSpacePromptSlice(
            status="unavailable",
            failure_reason="context_bound_owner_slice_unresolved",
        )
    owner_refs = tuple(
        item
        for item in dict.fromkeys(
            (
                bundle.content_hash,
                context.context_binding_hash,
                context.substrate_registry_content_hash,
                context.world_model_record_content_hash,
            )
        )
        if item
    )
    payload = _lever_space_prompt_slice_payload(
        design_problem_id=design_problem.design_problem_id,
        entries=selected,
        owner_refs=owner_refs,
    )
    return LeverSpacePromptSlice(
        status="derived",
        content_hash=gy_content_hash(payload),
        entries=selected,
        owner_refs=owner_refs,
    )


def _cycle_substrate_context_for_problem(
    cycle_substrate_context: CycleSubstrateContext,
    *,
    design_problem: DesignProblem,
    repo_root: Path,
) -> CycleSubstrateContext:
    """Revalidate one context and reject cross-problem substitution."""

    from polisyos.runtime.quality.cycle_substrate import (
        revalidate_candidate_cycle_substrate_context,
        revalidate_cycle_substrate_context,
    )

    context = revalidate_cycle_substrate_context(cycle_substrate_context)
    expected_problem_ref = gy_content_hash(design_problem.model_dump(mode="json"))
    if context.design_problem_ref != expected_problem_ref:
        raise DesignGenerationError("cycle_substrate_design_problem_mismatch")
    if context.source_profile is not None:
        try:
            context = revalidate_candidate_cycle_substrate_context(
                context,
                repo_root=repo_root.resolve(),
                problem=design_problem,
            )
        except (OSError, RuntimeError, ValueError) as exc:
            raise DesignGenerationError(
                "candidate_cycle_source_profile_revalidation_failed",
                type(exc).__name__,
            ) from exc
    return context


def _with_lever_space_prompt_slice(
    scientist_frame: object,
    *,
    design_problem: DesignProblem | None = None,
    lever_space_prompt_slice: LeverSpacePromptSlice,
    cycle_substrate_context: CycleSubstrateContext | None = None,
) -> object:
    if lever_space_prompt_slice.status != "derived":
        return scientist_frame
    source_context_hash = lever_space_prompt_slice.source_context_content_hash
    source_profile_hash = lever_space_prompt_slice.source_profile_content_hash
    if design_problem is None:
        if source_context_hash is not None or not lever_space_prompt_slice.entries:
            raise DesignGenerationError("lever_space_prompt_slice_problem_context_missing")
    else:
        expected_payload = _lever_space_prompt_slice_payload(
            design_problem_id=design_problem.design_problem_id,
            entries=lever_space_prompt_slice.entries,
            owner_refs=lever_space_prompt_slice.owner_refs,
            source_context_content_hash=source_context_hash,
            source_profile_content_hash=source_profile_hash,
        )
        if lever_space_prompt_slice.content_hash != gy_content_hash(expected_payload):
            raise DesignGenerationError("lever_space_prompt_slice_content_hash_mismatch")
    if source_context_hash is not None or (
        cycle_substrate_context is not None and cycle_substrate_context.source_profile is not None
    ):
        if cycle_substrate_context is None or design_problem is None:
            raise DesignGenerationError("lever_space_prompt_slice_source_context_missing")
        from polisyos.runtime.quality.cycle_substrate import (
            revalidate_cycle_substrate_context,
        )

        context = revalidate_cycle_substrate_context(cycle_substrate_context)
        expected_problem_ref = gy_content_hash(design_problem.model_dump(mode="json"))
        profile = context.source_profile
        if (
            context.design_problem_ref != expected_problem_ref
            or context.content_hash != source_context_hash
            or profile is None
            or profile.content_hash != source_profile_hash
        ):
            raise DesignGenerationError("lever_space_prompt_slice_source_context_mismatch")
        # Compare every term with the owner projection. The same edge IDs and
        # a self-consistent digest cannot establish new slot bindings or labels.
        if lever_space_prompt_slice != _selected_candidate_slice(design_problem, context):
            raise DesignGenerationError("lever_space_prompt_slice_candidate_rows_mismatch")
    payload = {
        "content_hash": lever_space_prompt_slice.content_hash,
        "non_constraining": True,
        "catalog_coverage": "not_established",
        "entries": [
            _compact_slice_entry_payload(entry) for entry in lever_space_prompt_slice.entries
        ],
    }
    success_criteria = dict(getattr(scientist_frame, "success_criteria", {}) or {})
    success_criteria["lever_space_prompt_slice"] = payload
    context = dict(getattr(scientist_frame, "context", {}) or {})
    context["lever_space_prompt_slice_ref"] = {
        "content_hash": lever_space_prompt_slice.content_hash,
        "non_constraining": True,
    }
    assumptions = (
        *tuple(getattr(scientist_frame, "assumptions", ()) or ()),
        "lever_space_prompt_slice:"
        + json.dumps(
            {
                "content_hash": lever_space_prompt_slice.content_hash,
                "non_constraining": True,
            },
            sort_keys=True,
            separators=(",", ":"),
        ),
    )
    return replace(
        scientist_frame,
        success_criteria=success_criteria,
        assumptions=assumptions,
        context=context,
    )


def _design_problem_filter_tokens(design_problem: DesignProblem) -> set[str]:
    text = " ".join(
        (
            design_problem.design_problem_id,
            design_problem.domain,
            design_problem.problem_statement,
            design_problem.outcome_of_interest.target_variable,
            design_problem.outcome_of_interest.metric_id,
            " ".join(item.description for item in design_problem.objectives),
            " ".join(item.description for item in design_problem.constraints),
            " ".join(item.name for item in design_problem.stakeholders),
            " ".join(
                f"{lever.operator_kind} {lever.instrument} {lever.target_slot}"
                for lever in design_problem.candidate_lever_space.candidate_levers
            ),
        )
    )
    return _tokens(text)


def _operator_in_prompt_slice(
    operator_kind: str,
    *,
    aliases: Sequence[str],
    allowed_ops: set[str],
    problem_tokens: set[str],
) -> bool:
    canonical = _id_token(operator_kind)
    if canonical in allowed_ops:
        return True
    terms = _tokens(" ".join((operator_kind, *aliases)).replace("_", " "))
    return bool(terms & problem_tokens)


def _owner_aliases_for_operator(
    operator_kind: str,
    *,
    raw_knob: Mapping[str, Any],
    lex_intervention_map: Mapping[str, Any],
) -> tuple[str, ...]:
    aliases: set[str] = set()
    for key in ("alias", "aliases", "label", "name", "description", "instrument"):
        aliases.update(_string_values(raw_knob.get(key)))
    for law_token, raw in lex_intervention_map.items():
        raw_map = _mapping(raw)
        knob_ids = _string_values(raw_map.get("knobs") or raw_map.get("knob_ids") or raw)
        if operator_kind in knob_ids:
            aliases.add(str(law_token))
            aliases.update(_string_values(raw_map.get("aliases") or raw_map.get("labels")))
    return tuple(sorted(item for item in aliases if item and item != operator_kind))


def _reference_atom_prompt_facts(
    reference: CredalReference,
) -> dict[str, dict[str, Any]]:
    facts: dict[str, dict[str, Any]] = {}
    for atom in GroundingRelationEngine(reference).reference_atoms:
        signature = atom.signature
        op = str(signature.op or "")
        if not op:
            continue
        current = facts.setdefault(
            op,
            {
                "target_world_slots": set(),
                "outcome_slots": set(),
                "effect_path": set(),
                "sign": signature.sign,
            },
        )
        current["target_world_slots"].update(signature.X_do)
        current["outcome_slots"].update(signature.outcome)
        current["effect_path"].update(signature.effect_path)
        if not current.get("sign") and signature.sign:
            current["sign"] = signature.sign
    return {
        op: {
            "target_world_slots": tuple(sorted(value["target_world_slots"])),
            "outcome_slots": tuple(sorted(value["outcome_slots"])),
            "effect_path": tuple(sorted(value["effect_path"])),
            "sign": value.get("sign"),
        }
        for op, value in sorted(facts.items())
    }


def _owner_mechanism_entry(
    bundle: object,
    operator_kind: str,
) -> Mapping[str, Any]:
    raw_manifest = _mapping(getattr(bundle, "world_mechanism_manifest", {}))
    mechanisms = _mapping(raw_manifest.get("mechanisms"))
    return _mapping(mechanisms.get(operator_kind))


def _compact_parameter_facts(
    raw_knob: Mapping[str, Any],
    mechanism: Mapping[str, Any],
) -> tuple[str | None, dict[str, Any], str | None]:
    param_path = str(raw_knob.get("param_path") or "").strip()
    parameter_key = param_path.rsplit(".", 1)[-1] if param_path else None
    params = _mapping(mechanism.get("params"))
    mechanism_param = _mapping(params.get(parameter_key or ""))
    unit = str(mechanism_param.get("unit_id") or raw_knob.get("unit") or "").strip() or None
    bounds: dict[str, Any] = {}
    for source_key, output_key in (
        ("min", "min"),
        ("min_value", "min"),
        ("max", "max"),
        ("max_value", "max"),
        ("type", "value_type"),
        ("value_type", "value_type"),
    ):
        value = raw_knob.get(source_key)
        if value is None:
            value = mechanism_param.get(source_key)
        if value is not None and output_key not in bounds:
            bounds[output_key] = value
    values = _string_values(raw_knob.get("values") or raw_knob.get("allowed_values"))
    if values:
        value_limit = _lever_slice_limit(
            "POLISYOS_GY_N4_LEVER_SLICE_MAX_VALUES", default=8, unit="values"
        )
        bounds["allowed_values"] = values[: value_limit if value_limit is not None else 0]
        if value_limit is None:
            bounds["allowed_values_limit_unavailable"] = True
        if value_limit is None or len(values) > value_limit:
            bounds["allowed_values_total"] = len(values)
            bounds["allowed_values_complete"] = False
    return parameter_key, bounds, unit


def _lever_slice_limit(name: str, *, default: int, unit: str) -> int | None:
    """Resolve a deployment's prompt-slice limit without inventing capacity."""
    raw = os.getenv(name)
    if raw is None:
        value = default
    else:
        try:
            value = int(raw.strip())
        except ValueError:
            value = None
        if value is not None and value < 0:
            value = None
    return resolve_limit(
        operation="n4.lever_space_prompt_slice",
        unit=unit,
        constraints={"deployment": value},
        profile_version="policyos.n4.lever-slice.v1",
    ).effective


def _cap_lever_space_entries(
    entries: Sequence[LeverSpaceSliceEntry],
    *,
    design_problem: DesignProblem,
) -> tuple[LeverSpaceSliceEntry, ...]:
    top_k = _lever_slice_limit("POLISYOS_GY_N4_LEVER_SLICE_TOP_K", default=20, unit="entries")
    max_chars = _lever_slice_limit(
        "POLISYOS_GY_N4_LEVER_SLICE_MAX_CHARS", default=3000, unit="characters"
    )
    if top_k is None or max_chars is None or top_k == 0 or max_chars == 0:
        return ()
    problem_tokens = _design_problem_filter_tokens(design_problem)

    def score(entry: LeverSpaceSliceEntry) -> tuple[int, str]:
        terms = _tokens(" ".join((entry.operator_kind, *entry.aliases)).replace("_", " "))
        return (len(terms & problem_tokens), entry.operator_kind)

    selected: list[LeverSpaceSliceEntry] = []
    running_chars = 2
    for entry in sorted(entries, key=score, reverse=True):
        compact = _compact_slice_entry_payload(entry)
        char_count = len(json.dumps(compact, sort_keys=True, separators=(",", ":")))
        if len(selected) >= top_k:
            break
        added_chars = char_count + int(bool(selected))
        if running_chars + added_chars > max_chars:
            continue
        selected.append(entry)
        running_chars += added_chars
    return tuple(selected)


def _compact_slice_entry_payload(entry: LeverSpaceSliceEntry) -> dict[str, Any]:
    payload = entry.model_dump(mode="json")
    return {key: value for key, value in payload.items() if value not in (None, {}, [], ())}


def _legacy_exact_match_report(bundle: TrinityBundle, *, repo_root: Path) -> dict[str, Any]:
    try:
        registries = intervention_generation_registry_bundle(repo_root)
        _linked_bundle, report = link_trinity(
            bundle,
            registries,
            allow_extra_params=True,
            strict=True,
        )
    except (InterventionSubstrateError, OSError, RuntimeError, ValueError) as exc:
        return {
            "ok": False,
            "issues": (
                {
                    "severity": "error",
                    "code": "legacy_exact_match_exception",
                    "message": str(exc),
                    "path": [],
                },
            ),
        }
    return {
        "ok": bool(report.ok),
        "issues": tuple(issue.model_dump(mode="json") for issue in report.issues),
    }


def _legacy_linker_disposition(
    legacy: Mapping[str, Any],
    *,
    intervention_index: int,
) -> tuple[LegacyLinkerDisposition, tuple[dict[str, Any], ...]]:
    raw_issues = tuple(
        item for item in _sequence(legacy.get("issues")) if isinstance(item, Mapping)
    )
    if legacy.get("ok") is True:
        return "would_bind", ()
    scoped = []
    for issue in raw_issues:
        path = _sequence(issue.get("path"))
        if intervention_index in path or not path:
            scoped.append(dict(issue))
    return "would_reject", tuple(scoped or [dict(item) for item in raw_issues])


def _grounding_proposal_for_intervention(
    intervention: InterventionSpec,
    *,
    design_problem: DesignProblem,
    bundle_ref: str,
) -> dict[str, Any]:
    target_hint = _candidate_declared_target_hint(intervention)
    grounding_params = _candidate_direct_params(intervention)
    signature = _candidate_grounding_signature(
        intervention,
        target_hint=target_hint,
    )
    raw_text = " ".join(
        item
        for item in (
            f"Generated policy candidate {intervention.intervention_id}.",
            f"operator={intervention.kind}.",
            f"target={json.dumps(intervention.target.model_dump(mode='json'), sort_keys=True)}.",
            f"params={json.dumps(grounding_params, sort_keys=True, default=str)}.",
            "measurement="
            f"{json.dumps(intervention.measurement_expectations, sort_keys=True, default=str)}.",
            f"do.target={target_hint}." if target_hint else "",
            f"candidate_signature={json.dumps(signature, sort_keys=True, default=str)}."
            if signature
            else "",
        )
        if item
    )
    proposal: dict[str, Any] = {
        "candidate_id": intervention.intervention_id,
        "proposal_id": f"gy_n4.{intervention.intervention_id}",
        "raw_text": raw_text,
        "bundle_ref": bundle_ref,
        "parsed_candidate": intervention.model_dump(mode="json"),
    }
    if signature:
        proposal["signature"] = signature
    return proposal


def _candidate_declared_target_hint(intervention: InterventionSpec) -> str:
    params = _mapping(intervention.params)
    for key in (
        "target_world_slot",
        "world_slot",
        "slot",
        "target_slot",
        "state_variable",
    ):
        text = str(params.get(key) or "").strip()
        if text:
            return text
    for note in intervention.notes:
        if "do.target=" in note:
            return note.split("do.target=", 1)[1].split()[0].strip(".,;")
    return ""


def _candidate_grounding_signature(
    intervention: InterventionSpec,
    *,
    target_hint: str,
) -> dict[str, Any]:
    target_slot = str(target_hint or "").strip()
    candidate_axes = _candidate_declared_axes(intervention)
    if not target_slot and not candidate_axes:
        return {}
    operator_kind = str(intervention.kind)
    params = _candidate_direct_params(intervention)
    signature = {
        "op": operator_kind,
        "target": [target_slot] if target_slot else [],
        "x_do": params,
        "params": params,
        "admissibility": "candidate_unverified",
    }
    if "sign" in candidate_axes:
        signature["sign"] = candidate_axes["sign"]
    if "scope" in candidate_axes:
        signature["scope"] = candidate_axes["scope"]
    if "population" in candidate_axes:
        signature["population"] = candidate_axes["population"]
    if "unit" in candidate_axes:
        signature["unit"] = candidate_axes["unit"]
    if "time" in candidate_axes:
        signature["time"] = candidate_axes["time"]
    if "estimand" in candidate_axes:
        signature["estimand"] = candidate_axes["estimand"]
    if "outcome" in candidate_axes:
        signature["outcome"] = list(_string_values(candidate_axes["outcome"]))
    if "effect_path" in candidate_axes:
        signature["effect_path"] = list(_string_values(candidate_axes["effect_path"]))
    return signature


def _declared_outcome_unit_from_world(problem: DesignProblem, world: object | None) -> str | None:
    """Bind an opt-in declared outcome unit to its exact selected world-slot owner.

    Legacy requests leave the atom's unit absent. An unknown owner remains
    unestablished; a known conflicting unit is refused before numerical work.
    The declaration alone never establishes measurement or causal authority.
    """
    from polisyos.runtime.quality.world_model_record import WorldModelRecord

    declared = problem.outcome_of_interest.measurement_unit
    if declared is None or not isinstance(world, WorldModelRecord):
        return None
    binding = world.slot_binding(problem.outcome_of_interest.target_variable)
    if binding is None or binding.unit is None:
        return None
    if binding.unit != declared:
        raise DesignGenerationError("n4_outcome_measurement_unit_mismatch")
    return binding.unit


def _candidate_direct_params(intervention: InterventionSpec) -> dict[str, Any]:
    params = dict(_mapping(intervention.params))
    for key in (
        _CANDIDATE_AXIS_PARAM_KEYS | _CANDIDATE_TARGET_PARAM_KEYS | _CANDIDATE_PROVENANCE_PARAM_KEYS
    ):
        params.pop(key, None)
    return params


_CANDIDATE_TARGET_PARAM_KEYS = frozenset(
    {
        "target_world_slot",
        "world_slot",
        "slot",
        "target_slot",
        "state_variable",
    }
)
_CANDIDATE_PROVENANCE_PARAM_KEYS = frozenset({"candidate_lever_id"})
_CANDIDATE_AXIS_PARAM_KEYS = frozenset(
    {
        "sign",
        "direction",
        "effect_direction",
        "outcome",
        "outcome_slot",
        "outcome_slots",
        "expected_outcome",
        "expected_outcome_slot",
        "expected_outcome_slots",
        "effect_path",
        "estimand",
        "scope",
        "population",
        "unit",
        "time",
        "wm_version",
    }
)


def _candidate_declared_axes(intervention: InterventionSpec) -> dict[str, Any]:
    declared: dict[str, Any] = {}
    sources = (
        _mapping(intervention.params),
        _mapping(intervention.measurement_expectations),
        _note_axis_claims(intervention.notes),
    )
    for source in sources:
        _copy_axis(source, declared, "sign", ("sign", "direction", "effect_direction"))
        _copy_axis(source, declared, "estimand", ("estimand",))
        _copy_axis(source, declared, "scope", ("scope",))
        _copy_axis(source, declared, "population", ("population",))
        _copy_axis(source, declared, "unit", ("unit",))
        _copy_axis(source, declared, "time", ("time",))
        _copy_axis(source, declared, "wm_version", ("wm_version",))
        _copy_axis(
            source,
            declared,
            "outcome",
            (
                "outcome",
                "outcome_slot",
                "outcome_slots",
                "expected_outcome",
                "expected_outcome_slot",
                "expected_outcome_slots",
            ),
        )
        _copy_axis(source, declared, "effect_path", ("effect_path",))
    return declared


def _copy_axis(
    source: Mapping[str, Any],
    target: dict[str, Any],
    axis: str,
    keys: Sequence[str],
) -> None:
    if axis in target:
        return
    for key in keys:
        if key not in source:
            continue
        value = source.get(key)
        if axis in {"outcome", "effect_path"}:
            values = _string_values(value)
            if values:
                target[axis] = values
                return
        else:
            text = str(value or "").strip()
            if text:
                target[axis] = text
                return


def _note_axis_claims(notes: Sequence[str]) -> dict[str, Any]:
    claims: dict[str, Any] = {}
    for note in notes:
        for raw_part in str(note).replace(";", " ").split():
            if "=" not in raw_part:
                continue
            key, value = raw_part.split("=", 1)
            key = key.strip().strip(".,:")
            value = value.strip().strip(".,:")
            if key and value:
                claims[key] = tuple(item for item in value.split("|") if item) or value
    return claims


def _shadow_candidate_from_grounding(
    *,
    design_problem: DesignProblem,
    design_problem_ref: str,
    intervention: InterventionSpec,
    model_id: str,
    draft_path: GeneratorPath,
    formalizer_path: GeneratorPath,
    critic_path: GeneratorPath,
    critique_verdict: str,
    bundle_ref: str,
    policy_spec_ref: str,
    prompt_hashes: tuple[str, ...],
    raw_responses: tuple[str, ...],
    cg1: GroundingRelationCertificate,
    cg2: GroundingDecisionCertificate,
    resolved_world_model_record_ref: str,
    world_record: object | None,
    linked_intervention: LinkedIntervention | None = None,
    selected_program_graph_linkage: N4SelectedProgramGraphLinkage | None = None,
) -> ShadowGeneratedCandidate:
    selected_atom_id = _selected_atom_id_from_cg1(cg1)
    selected_atom = _selected_atom_payload(cg1, selected_atom_id)
    signature = _mapping(selected_atom.get("signature"))
    operator_kind = _id_token(signature.get("op"))
    target_slots = tuple(_string_values(signature.get("X_do") or signature.get("target")))
    if not selected_atom_id or not operator_kind or not target_slots:
        raise DesignGenerationError("grounding_certificate_identifying_atom_missing")
    selected_intervention = _intervention_for_grounded_atom(
        intervention,
        operator_kind=operator_kind,
        cg1=cg1,
        cg2=cg2,
        selected_atom_id=selected_atom_id,
    )
    schedule_start, schedule_end = _schedule_bounds(selected_intervention.schedule)
    if linked_intervention is None:
        linked = LinkedIntervention(
            intervention_id=selected_intervention.intervention_id,
            mechanism_id=operator_kind,
            reads_slots=[],
            writes_slots=list(target_slots),
            schedule_start=schedule_start,
            schedule_end=schedule_end,
        )
    else:
        if (
            type(linked_intervention) is not LinkedIntervention
            or linked_intervention.intervention_id != selected_intervention.intervention_id
            or linked_intervention.mechanism_id != operator_kind
            or not linked_intervention.writes_slots
            or not set(target_slots).issubset(linked_intervention.writes_slots)
            or len(linked_intervention.writes_slots) != len(set(linked_intervention.writes_slots))
            or len(linked_intervention.reads_slots) != len(set(linked_intervention.reads_slots))
            or linked_intervention.schedule_start != schedule_start
            or linked_intervention.schedule_end != schedule_end
            or selected_program_graph_linkage is None
        ):
            raise DesignGenerationError("n4_selected_program_graph_linked_action_mismatch")
        linked = linked_intervention
    causal = NodeIntervention(
        assignments=tuple(
            VariableAssignment(
                variable=slot_id,
                value_expr=_slot_value_expr(operator_kind, selected_intervention.params, slot_id),
            )
            for slot_id in sorted(target_slots)
        )
    )
    query_target = QueryTarget(
        outcome_variables=(design_problem.outcome_of_interest.target_variable,),
        conditioning=design_problem.outcome_of_interest.conditioning_variables,
        functional=design_problem.outcome_of_interest.estimand,
    )
    selector_ref = intervention_atom_target_selector_ref(selected_intervention)
    context = InterventionContext(
        source_domain=f"{design_problem.design_problem_id}:observed",
        target_domain=design_problem.jurisdiction_time.region,
        selection_diagram_ref=selector_ref,
        available_data_refs=(
            (design_problem.model_spec_ref,) if design_problem.model_spec_ref is not None else ()
        ),
        assumptions=(
            "llm_candidate_shadow_only",
            "target_selector_content_bound",
            f"grounding_relation_certificate_id:{cg1.certificate_id}",
            f"grounding_relation_content_hash:{cg1.content_hash}",
            f"grounding_decision_certificate_id:{cg2.certificate_id}",
            f"grounding_decision_content_hash:{cg2.content_hash}",
            f"identified_cg0_atom:{selected_atom_id}",
        ),
    )
    atom = build_intervention_atom_binding(
        problem_frame_ref=design_problem_ref,
        policy_spec_ref=policy_spec_ref,
        intervention=selected_intervention,
        linked_intervention=linked,
        causal_intervention=causal,
        query_target=query_target,
        identification_plan=identification_plan_for_intervention(causal),
        causal_context=context,
        world_model_record_ref=resolved_world_model_record_ref,
        producer_ref=f"{DESIGN_GENERATION_PRODUCER_REF}.generate_design_candidates_under_a",
        provenance_refs=(
            bundle_ref,
            *prompt_hashes,
            cg1.content_hash,
            cg2.content_hash,
            *(
                (selected_program_graph_linkage.content_hash,)
                if selected_program_graph_linkage is not None
                else ()
            ),
        ),
        operator_proof_type_map={operator_kind: "node"},
        mechanism_variable_map={operator_kind: target_slots},
        estimand_metric_id=design_problem.outcome_of_interest.metric_id,
        estimand_unit_id=_declared_outcome_unit_from_world(design_problem, world_record),
        target_population=design_problem.jurisdiction_time.region,
        normalized_from=_normalization_record_for_grounded_candidate(
            intervention,
            normalized_intervention=selected_intervention,
            normalized_target_slots=linked.writes_slots,
            cg1=cg1,
        ),
        status="candidate_unverified",
    )
    if world_record is not None:
        resolve_intervention_atom_world_binding(atom, world_record)
    candidate_ref = gy_content_hash(
        {
            "atom_content_hash": atom.content_hash,
            "generator_path": _REAL_GENERATOR_PATH,
            "model_id": model_id,
            "cg1_content_hash": cg1.content_hash,
        }
    )
    return ShadowGeneratedCandidate(
        candidate_id=f"candidate_{candidate_ref.removeprefix('sha256:')[:16]}",
        status="candidate_unverified",
        generator_path="model_generated",
        atom=atom,
        diversity_key=_candidate_diversity_key(atom),
        provenance=GenerationCandidateProvenance(
            model_id=model_id,
            generator_path="model_generated",
            draft_generator_path=draft_path,
            formalizer_generator_path=formalizer_path,
            critic_generator_path=critic_path,
            prompt_hashes=prompt_hashes,
            raw_llm_responses=raw_responses,
            parsed_candidate={
                **intervention.model_dump(mode="json"),
                "grounding_relation_certificate_id": cg1.certificate_id,
                "grounding_relation_content_hash": cg1.content_hash,
                "grounding_decision_certificate_id": cg2.certificate_id,
                "grounding_decision_content_hash": cg2.content_hash,
                "identified_cg0_atom_id": selected_atom_id,
            },
            trinity_bundle_ref=bundle_ref,
            content_hash=atom.content_hash,
        ),
        critique_verdict=critique_verdict,
    )


def _intervention_for_grounded_atom(
    intervention: InterventionSpec,
    *,
    operator_kind: str,
    cg1: GroundingRelationCertificate,
    cg2: GroundingDecisionCertificate,
    selected_atom_id: str,
) -> InterventionSpec:
    payload = intervention.model_dump(mode="json")
    notes = [
        *list(payload.get("notes") or ()),
        f"cg1_certificate:{cg1.certificate_id}",
        f"cg1_hash:{cg1.content_hash}",
        f"cg2_certificate:{cg2.certificate_id}",
        f"cg2_hash:{cg2.content_hash}",
        f"identified_atom:{selected_atom_id}",
    ][:10]
    payload.update({"kind": operator_kind, "notes": notes})
    return InterventionSpec.model_validate(payload)


def _normalization_record_for_grounded_candidate(
    intervention: InterventionSpec,
    *,
    normalized_intervention: InterventionSpec,
    normalized_target_slots: Sequence[str],
    cg1: GroundingRelationCertificate,
) -> dict[str, Any] | None:
    original_slots = tuple(_string_values(_candidate_declared_target_hint(intervention)))
    normalized_slots = tuple(str(item) for item in normalized_target_slots if str(item))
    if intervention.kind == normalized_intervention.kind and tuple(sorted(original_slots)) == tuple(
        sorted(normalized_slots)
    ):
        return None
    return {
        "original_kind": intervention.kind,
        "original_target_world_slots": original_slots,
        "normalized_kind": normalized_intervention.kind,
        "normalized_target_world_slots": normalized_slots,
        "grounding_relation": cg1.selected_relation,
        "grounding_relation_certificate_id": cg1.certificate_id,
        "grounding_relation_content_hash": cg1.content_hash,
    }


def _schedule_bounds(schedule: ScheduleSpec) -> tuple[int, int]:
    start = schedule.start_step
    if schedule.end_step is not None:
        return start, schedule.end_step
    return start, start + int(schedule.duration_steps or 1) - 1


def _selected_atom_id_from_cg1(cg1: GroundingRelationCertificate) -> str | None:
    selected = _mapping(cg1.cross_modal_witnesses).get("selected_pair")
    if isinstance(selected, Mapping):
        atom_id = str(selected.get("atom_id") or "")
        if atom_id:
            return atom_id
    for result in _sequence(_mapping(cg1.relation_set).get("candidate_results")):
        if not isinstance(result, Mapping):
            continue
        if str(result.get("selected_relation")) == cg1.selected_relation:
            atom_id = str(result.get("atom_id") or "")
            if atom_id:
                return atom_id
    return None


def _selected_atom_payload(
    cg1: GroundingRelationCertificate,
    selected_atom_id: str | None,
) -> Mapping[str, Any]:
    atoms = _mapping(cg1.atom_signature_or_bundle)
    if selected_atom_id and isinstance(atoms.get(selected_atom_id), Mapping):
        return _mapping(atoms[selected_atom_id])
    return {}


def _cg4_proxy_gap_records(
    phrasing_engine: GroundingPhrasingDefenseEngine,
    proposal: Mapping[str, Any],
    *,
    proposal_id: str,
    run_capture: list[GroundingPhrasingPipelineRun] | None = None,
    primary_certificates: tuple[
        GroundingRelationCertificate, GroundingDecisionCertificate, GroundingAdmissionCertificate
    ]
    | None = None,
) -> tuple[GroundingProxyGapRisk | None, QuarantineHandoffRecord | None]:
    try:
        if primary_certificates is None:
            run = phrasing_engine.run_pipeline(proposal, proposal_id=proposal_id)
        else:
            cg1, cg2, cg3 = primary_certificates
            run = phrasing_engine._project_owned_pipeline(proposal, cg1=cg1, cg2=cg2, cg3=cg3)
        risk = phrasing_engine.detect_proxy_gap(run)
    except (RuntimeError, ValueError) as exc:
        if run_capture is not None:
            raise DesignGenerationError("native_retained_candidate_cg4_unavailable") from exc
        return None, None
    if run_capture is not None:
        run_capture.append(run)
    if risk is None:
        return None, None
    return risk, phrasing_engine.quarantine_handoff(risk)


def _cg5_action_certificate(
    active_controller: GroundingActiveController,
    *,
    proposal: Mapping[str, Any],
    proposal_id: str,
    cg1: GroundingRelationCertificate,
    cg2: GroundingDecisionCertificate,
    cg3: GroundingAdmissionCertificate,
    proxy_gap: GroundingProxyGapRisk | None,
    strict: bool = False,
) -> GroundingActionCertificate | None:
    if (
        cg2.decision == "bind"
        and cg3.decision == "non_new"
        and proxy_gap is None
        and not cg2.open_obligations
    ):
        return None
    try:
        return active_controller.certificate_for(
            GroundingControllerCase(
                case_id=f"{proposal_id}.cg5",
                proposal=dict(proposal),
                cg1_certificate=cg1,
                cg2_certificate=cg2,
                cg3_certificate=cg3,
                proxy_gap_risk=proxy_gap,
            )
        )
    except (RuntimeError, ValueError) as exc:
        if strict:
            raise DesignGenerationError("native_retained_candidate_cg5_unavailable") from exc
        return None


def _grounding_certificate_chain(
    *,
    cg1: GroundingRelationCertificate,
    cg2: GroundingDecisionCertificate,
    cg3: GroundingAdmissionCertificate,
    proxy_gap: GroundingProxyGapRisk | None,
    quarantine: QuarantineHandoffRecord | None,
    cg5: GroundingActionCertificate | None,
) -> GroundingCertificateChain:
    ticket = cg5.selected_ticket if cg5 is not None else None
    return GroundingCertificateChain(
        cg1_certificate_id=cg1.certificate_id,
        cg1_content_hash=cg1.content_hash,
        cg2_certificate_id=cg2.certificate_id,
        cg2_content_hash=cg2.content_hash,
        cg3_certificate_id=cg3.certificate_id,
        cg3_content_hash=cg3.content_hash,
        cg4_proxy_gap_risk_id=proxy_gap.risk_id if proxy_gap else None,
        cg4_proxy_gap_content_hash=proxy_gap.content_hash if proxy_gap else None,
        cg4_quarantine_handoff_id=quarantine.handoff_id if quarantine else None,
        cg4_quarantine_handoff_hash=quarantine.content_hash if quarantine else None,
        cg5_action_certificate_id=cg5.certificate_id if cg5 else None,
        cg5_action_content_hash=cg5.content_hash if cg5 else None,
        cg5_ticket_id=ticket.ticket_id if ticket else None,
        cg5_ticket_hash=ticket.content_hash if ticket else None,
    )


def _bridge_missing_records(
    *,
    cg3: GroundingAdmissionCertificate,
    proxy_gap: GroundingProxyGapRisk | None,
    quarantine: QuarantineHandoffRecord | None,
    cg5: GroundingActionCertificate | None,
) -> tuple[dict[str, Any], ...]:
    records: list[dict[str, Any]] = []
    if proxy_gap is not None and quarantine is not None:
        records.append(
            {
                "pattern": "bridge_missing",
                "owner": "CG4",
                "target_surface": quarantine.target_surface,
                "integration_status": quarantine.integration_status,
                "record_id": quarantine.handoff_id,
                "content_hash": quarantine.content_hash,
            }
        )
    if cg3.acquisition_need is not None:
        records.append(
            {
                "pattern": "bridge_missing",
                "owner": "CG3",
                "target_surface": cg3.acquisition_need.owner,
                "integration_status": "handoff_artifact_gy_n7_direct_intake_not_wired",
                "record_id": cg3.acquisition_need.blocker_id,
                "needed_evidence": list(cg3.acquisition_need.needed_evidence),
            }
        )
    if cg5 is not None and cg5.selected_ticket is not None:
        records.append(
            {
                "pattern": "bridge_missing",
                "owner": "CG5",
                "target_surface": cg5.selected_ticket.target_surface,
                "integration_status": cg5.selected_ticket.integration_status,
                "record_id": cg5.selected_ticket.ticket_id,
                "content_hash": cg5.selected_ticket.content_hash,
            }
        )
    return tuple(records)


def _false_analog_cause(cg1: GroundingRelationCertificate) -> dict[str, Any]:
    critical = set(cg1.critical_contradictions)
    witnesses = [
        witness.model_dump(mode="json")
        for witness in cg1.axis_witnesses
        if witness.axis in critical or witness.relation == "contradiction"
    ]
    return {
        "reason": "proposal_level_false_analog_veto",
        "critical_contradictions": list(cg1.critical_contradictions),
        "witnesses": witnesses,
    }


def _non_binding_cause(
    cg1: GroundingRelationCertificate,
    cg2: GroundingDecisionCertificate,
    cg3: GroundingAdmissionCertificate,
) -> dict[str, Any]:
    # The certificate's own epoch serializer preserves absence in historical
    # records. Do not turn a newly added DTO default into historical evidence.
    admission_payload = cg3.model_dump(mode="json")
    return {
        "cg1_relation": cg1.selected_relation,
        "cg1_critical_contradictions": list(cg1.critical_contradictions),
        "cg1_unresolved_axes": list(cg1.unresolved_axes),
        "cg2_decision": cg2.decision,
        "cg2_reason": cg2.decisive_reason,
        "cg2_open_obligations": list(cg2.open_obligations),
        "cg3_decision": cg3.decision,
        "cg3_reason": cg3.decisive_reason,
        "cg3_open_obligations": list(cg3.open_obligations),
        **{
            key: admission_payload[key]
            for key in ("synthetic", "authority_limitation")
            if key in admission_payload
        },
    }


def _grounding_disposition_summary(
    dispositions: Sequence[GroundingDispositionRecord],
) -> GroundingDispositionSummary:
    counts = Counter(item.disposition for item in dispositions)
    legacy = Counter(item.legacy_exact_match for item in dispositions)
    return GroundingDispositionSummary(
        total_candidates=len(dispositions),
        shadow_bound=counts["shadow_bound"],
        novel_cg3=counts["novel_cg3"],
        veto_false_analog=counts["veto_false_analog"],
        abstain_or_blocked=counts["non_binding_abstain"] + counts["unknown_blocked"],
        legacy_exact_match_would_bind=legacy["would_bind"],
        legacy_exact_match_would_reject=legacy["would_reject"],
    )


_FORMALIZER_FAILURE_PHASES = {
    "draft_interventions",
    "schema_validation",
    "intervention_parameters",
    "schema_healing",
}
_FORMALIZER_FAILURE_CODES = {
    "conflict",
    "draft_conflict",
    "conflicting_operator",
    "conflicting_rates",
    "invalid_artifact_ref",
    "invalid_params",
    "invalid_rate",
    "invalid_terms",
    "missing_kind",
    "missing_rate",
    "unresolved_field",
    "unresolved_target_population",
    "unsupported_agent_utility",
    "unsupported_version",
}
# Only public diagnostic coordinates belong here. This is a redaction policy,
# never a list of allowed operators or a restriction on candidate parameters.
_FORMALIZER_PUBLIC_FIELDS = {
    "TrinityBundle",
    "schema_version",
    "policy_spec",
    "interventions",
    "kind",
    "params",
    "rate",
    "duration_months",
    "target_population",
    "target",
    "schedule",
    "priority",
    "enabled",
    "notes",
    "utility",
    "weights_artifact",
}


def _public_formalizer_path(path: object) -> str | None:
    """Return the public prefix of a field path without echoing arbitrary model keys."""
    if not isinstance(path, str) or not path or len(path) > 512:
        return None
    parts: list[str] = []
    for segment in path.split("."):
        if parts and parts[-1] == "interventions" and re.fullmatch(r"[0-9]{1,6}", segment):
            parts[-1] += f"[{segment}]"
        elif segment in _FORMALIZER_PUBLIC_FIELDS or re.fullmatch(
            r"interventions\[[0-9]{1,6}\]", segment
        ):
            parts.append(segment)
        else:
            break
    return ".".join(parts) or None


def _formalizer_schema_failure_details(
    exc: FormalizerSchemaValidationError,
) -> dict[str, Any]:
    """Keep only the structured public diagnostic, never the model's exception text."""
    phase = exc.failure.get("phase")
    if not isinstance(phase, str) or phase not in _FORMALIZER_FAILURE_PHASES:
        phase = "schema_validation"
    safe_field_errors: list[dict[str, str]] = []
    for item in exc.field_errors[:32]:
        path = _public_formalizer_path(item.get("path"))
        if path is None:
            continue
        error = item.get("error")
        if not isinstance(error, str) or error not in _FORMALIZER_FAILURE_CODES:
            error = "validation_failed"
        safe_field_errors.append({"path": path, "error": error})
    return {
        "failure_code": "llm_formalizer_schema_validation_failed",
        "failure_phase": phase,
        "field_errors": safe_field_errors,
    }


def _terminal_result(
    *,
    design_problem_ref: str,
    model_id: str,
    preflight: ModelProfilePreflight,
    status: GenerationStatus,
    reason: str,
    organ: str,
    min_diverse_candidates: int,
    llm_calls: tuple[LLMGenerationCall, ...] = (),
    lever_space_prompt_slice: LeverSpacePromptSlice | None = None,
    effective_runtime_config: EffectiveGenerationRuntimeConfig | None = None,
    reference_vintage: ConfidenceLayerVintage | None = None,
    details: dict[str, Any] | None = None,
) -> GenerationUnderAResult:
    artifact_details: dict[str, Any] = dict(details or {})
    if reference_vintage is not None:
        # Record the reason and source identity, never the withheld measurements.
        artifact_details.update(
            {
                "limitation_code": "historical_l2_confidence_withheld",
                "snapshot_sha256": reference_vintage.snapshot_sha256,
            }
        )
    return GenerationUnderAResult(
        status=status,
        design_problem_ref=design_problem_ref,
        model_id=model_id,
        preflight=preflight,
        degraded_artifacts=(
            DegradedGenerationArtifact(reason=reason, organ=organ, details=artifact_details),
        ),
        diversity_report=GenerationDiversityReport(
            min_required=min_diverse_candidates,
            candidate_count=0,
            unique_diversity_key_count=0,
            diverse_enough=False,
        ),
        llm_calls=llm_calls,
        firewall_evidence=default_firewall_evidence(),
        strangle_receipts=design_generation_strangle_receipts(),
        lever_space_prompt_slice=lever_space_prompt_slice
        or LeverSpacePromptSlice(status="unavailable", failure_reason="not_attempted"),
        effective_runtime_config=effective_runtime_config,
    )


def _draft_generator_path(
    calls: Sequence[LLMGenerationCall],
    draft: object,
) -> GeneratorPath:
    if not calls:
        return "degraded_mock_fallback"
    first_call = calls[0]
    if not isinstance(first_call.parsed_json, Mapping):
        return "degraded_mock_fallback"
    if not getattr(draft, "raw_llm_response", None):
        return "degraded_mock_fallback"
    if not getattr(draft, "interventions", None):
        return "degraded_mock_fallback"
    return "model_generated"


def _n4_role_manifest_failure(
    calls: Sequence[LLMGenerationCall],
    *,
    critic_started: bool,
) -> dict[str, Any] | None:
    """Require completed core roles before critique and keep the suffix critic-only."""
    call_index_mismatches = [
        {"recorded_position": position, "call_index": call.call_index}
        for position, call in enumerate(calls)
        if call.call_index != position
    ]
    if call_index_mismatches:
        return {"call_index_positions_mismatch": call_index_mismatches}
    first_critic_index = next(
        (index for index, call in enumerate(calls) if call.role_hint == "critic"),
        None,
    )
    if critic_started and first_critic_index is None:
        return {"missing_roles": ["critic"]}
    if not critic_started and first_critic_index is not None:
        return {"critic_calls_before_precritic_gate": [calls[first_critic_index].call_index]}
    boundary = first_critic_index if critic_started else len(calls)
    precritic_calls = calls[:boundary]
    successful_roles = {
        call.role_hint for call in precritic_calls if call.status == "success" and call.role_hint
    }
    missing_roles = sorted(_N4_REQUIRED_PRECRITIC_ROLE_HINTS - successful_roles)
    if missing_roles:
        return {"missing_roles": missing_roles}
    if critic_started:
        critic_calls = calls[first_critic_index:]
        if not any(
            call.role_hint == "critic" and call.status == "success" for call in critic_calls
        ):
            return {"missing_roles": ["successful_critic"]}
        if any(call.role_hint != "critic" for call in critic_calls):
            return {"roles_after_critic_started": [call.role_hint for call in critic_calls]}
    return None


def _candidate_diversity_key(
    atom: InterventionAtomBinding,
) -> tuple[str, str, str, str]:
    return (
        atom.operator_kind.trinity_kind,
        atom.target_selector.selector_content_ref,
        atom.direct_effect_bundle.mechanism_id,
        gy_content_hash(atom.direct_effect_bundle.params),
    )


def _slot_value_expr(kind: str, params: Mapping[str, Any], slot_id: str) -> str:
    return (
        f"do({slot_id}) via {kind} "
        f"params_ref={gy_content_hash(dict(params)).removeprefix('sha256:')[:16]}"
    )


def _try_parse_json(content: str) -> object | None:
    try:
        return extract_llm_json(content)
    except json.JSONDecodeError:
        return None


def _tokens(text: str) -> set[str]:
    return {
        token
        for token in (
            item.strip(".,:;()[]{}").lower()
            for item in text.replace("_", " ").replace(".", " ").split()
        )
        if token
    }


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _sequence(value: object) -> Sequence[Any]:
    if isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray):
        return value
    return ()


def _string_values(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,) if value.strip() else ()
    if isinstance(value, Mapping):
        values: list[str] = []
        for item in value.values():
            values.extend(_string_values(item))
        return tuple(values)
    if isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray):
        return tuple(str(item).strip() for item in value if str(item).strip())
    text = str(value or "").strip()
    return (text,) if text else ()


def _id_token(value: object) -> str:
    cleaned = "".join(
        char if char.isalnum() or char == "_" else "_"
        for char in str(value or "").strip().casefold()
    ).strip("_")
    if not cleaned or not cleaned[0].isalpha():
        cleaned = f"generated_{cleaned}"
    return cleaned[:80]


def _resolved_surrogate_owner_feature_refs() -> tuple[str, ...]:
    """Resolve the real NCM/GCM/SKG owner contracts used for N4 search ranking."""

    refs: list[str] = []
    for owner_ref in _SEARCH_SURROGATE_OWNERS:
        module_name, symbol_name, owner = _resolve_owner_symbol(owner_ref)
        signature = getattr(owner, "signature", None)
        if signature is not None:
            refs.append(
                "foundry_method:"
                f"{module_name}.{symbol_name}:"
                f"{getattr(signature, 'name', symbol_name)}@"
                f"{getattr(signature, 'version', 'unknown')}"
            )
        if hasattr(owner, "resolve_grounded_causal_prior"):
            refs.append(f"skg_prior:{module_name}.{symbol_name}.resolve_grounded_causal_prior")
        if hasattr(owner, "parameter_estimate_value_outer_set"):
            refs.append(f"skg_prior:{module_name}.{symbol_name}.parameter_estimate_value_outer_set")
        if symbol_name == "load_l6_intervention_substrate":
            refs.append(f"l6_manifest_owner:{module_name}.{symbol_name}")
    return tuple(refs)


def _resolve_owner_symbol(owner_ref: str) -> tuple[str, str, object]:
    module_name, separator, symbol_name = owner_ref.rpartition(".")
    if not separator or not module_name or not symbol_name:
        raise DesignGenerationError("surrogate_owner_ref_unresolved", owner_ref)
    try:
        owner = getattr(importlib.import_module(module_name), symbol_name)
    except (AttributeError, ImportError, ModuleNotFoundError) as exc:
        raise DesignGenerationError("surrogate_owner_ref_unresolved", owner_ref) from exc
    canonical_module_name = getattr(owner, "__module__", None)
    if not isinstance(canonical_module_name, str) or not canonical_module_name:
        raise DesignGenerationError("surrogate_owner_ref_unresolved", owner_ref)
    return canonical_module_name, symbol_name, owner


def _model_variant_id(model_id: str) -> str:
    cleaned = "".join(char if char.isalnum() else "_" for char in model_id.lower()).strip("_")
    return cleaned[:80] or "gy_n4_model"


def run_generate_design_candidates_under_a(
    design_problem: DesignProblem,
    *,
    model_id: str,
    llm_client: object | None = None,
    repo_root: Path | None = None,
    min_diverse_candidates: int = 3,
) -> GenerationUnderAResult:
    """Synchronous wrapper for contract validators."""

    return asyncio.run(
        generate_design_candidates_under_a(
            design_problem,
            model_id=model_id,
            llm_client=llm_client,
            repo_root=repo_root,
            min_diverse_candidates=min_diverse_candidates,
        )
    )


__all__ = [
    "DESIGN_GENERATION_ARTIFACT_KIND",
    "DESIGN_GENERATION_CONTRACT_SCHEMA_VERSION",
    "DESIGN_GENERATION_PRODUCER_REF",
    "DESIGN_GENERATION_SCHEMA_VERSION",
    "NOT_CERTIFICATE_KINDS",
    "SUPPORTED_GENERATION_MODEL_IDS",
    "DegradedGenerationArtifact",
    "DesignGenerationError",
    "DesignGenerationOrganRun",
    "FirewallEvidence",
    "GenerationCandidateProvenance",
    "GenerationDiversityReport",
    "GenerationUnderAResult",
    "GroundingDispositionKind",
    "LLMGenerationCall",
    "ModelProfilePreflight",
    "N4CandidateChildProblem",
    "N4CandidateProposalSource",
    "N4CandidateScenarioProposalCandidate",
    "N4CandidateScenarioProposalRun",
    "RecordingLLMClient",
    "ShadowGeneratedCandidate",
    "SurrogateRanking",
    "build_candidate_scenario_proposal_candidate",
    "default_firewall_evidence",
    "derive_n4_candidate_child_problems",
    "design_generation_strangle_receipts",
    "firewall_issues_for_result",
    "generate_design_candidate_bundle_under_a",
    "generate_design_candidate_proposal_under_a",
    "generate_design_candidate_scenario_proposal_under_a",
    "generate_design_candidates_under_a",
    "ground_existing_candidate_scenario_proposal",
    "measure_generation_diversity",
    "preflight_model_profile",
    "rank_shadow_candidates_with_graph_causal_surrogate",
    "run_generate_design_candidates_under_a",
    "validate_design_generation_strangle_receipts",
]
