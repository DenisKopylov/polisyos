"""Hierarchical policy search over structure, parameters, and narrative."""

from __future__ import annotations

import copy
import hashlib
import json
import math
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from functools import wraps
from itertools import chain
from typing import Any, Concatenate, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator

from polisyos.core.artifacts import ArtifactRef
from polisyos.core.contracts import resolve_limit
from polisyos.ir import (
    ProblemFrameCapacity,
    default_problem_frame_capacity,
    problem_frame_capacity_scope,
)
from polisyos.ir.governance.policy_spec import PolicySearchLevel
from polisyos.ir.kernel.values import CountValue, DurationValue, MoneyValue, RateValue
from polisyos.scientist.methods.search.contracts import (
    CandidateProposal,
    CandidateStrategyContext,
    EvaluationBundle,
    ParetoViewProjection,
)
from polisyos.scientist.methods.search.controller import (
    SearchIteration,
    SearchResult,
    SearchStatus,
)
from polisyos.scientist.methods.search.frontier import (
    _validate_json_subject,
    candidate_payloads_equal,
    funnel_prior_ticket_id,
    invoke_candidate_evaluator,
    materialize_candidate_proposal,
    policy_candidate_hash,
    strategy_candidate_payload,
)
from polisyos.scientist.methods.search.lessons import (
    LessonCard,
    LessonKind,
    LessonRegistry,
    LessonTrustLevel,
)
from polisyos.scientist.methods.search.objective import (
    ObjectiveScoreStatus,
    ObjectiveValue,
    OptimizationDirection,
    _evaluation_matches_selected_objectives,
    _unestablished_score_assessment,
    objective_value_matches_rule,
)
from polisyos.scientist.methods.search.pareto_registry import (
    ParetoRegistry,
    ParetoView,
    verify_policy_evaluation_source,
)
from polisyos.scientist.methods.search.stopping import MaxIterations
from polisyos.scientist.methods.search.strategies.adapter import StrategyAdapter
from polisyos.scientist.methods.search.strategies.codec import _get_path, _set_path
from polisyos.scientist.methods.search.strategies.multi_objective import (
    MOBayesianOptimizer,
)
from polisyos.scientist.methods.search.strategies.space import SearchSpace
from polisyos.scientist.methods.search.strategies.transfer import RunFingerprint
from polisyos.scientist.methods.search.strategies.types import (
    Evaluation,
    ParameterBounds,
    ParameterType,
)
from polisyos.scientist.methods.search.transfer_context import resolve_transfer_context
from polisyos.scientist.orchestration.llm.factory import create_traced_gateway_client
from polisyos.scientist.policy_design.critic import (
    ConstraintCritic,
    ConstraintCriticInput,
)
from polisyos.scientist.policy_design.objectives import (
    ConstraintStatus,
    ObjectiveDirection,
    ObjectiveStack,
    PolicyEvaluationBundle,
    PolicyEvaluationVector,
    _normalize_policy_evaluation_vector,
    _policy_vector_channel_assessment,
    _policy_vector_channel_rule_spec,
)
from polisyos.scientist.policy_design.schema import (
    MonitoringSignalSpec,
    PolicyAssumptionSpec,
    PolicyCandidateSchema,
    TransportAssumptionSpec,
)
from polisyos.scientist.policy_design.translator import (
    PolicyTranslatorWorker,
    TranslatorCompliancePass,
    TranslatorInputBundle,
)


class HierarchicalSearchCapacity(BaseModel):
    """Operational ceilings selected by the search owner for one execution."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    profile_id: str = Field(min_length=1)
    version: str = Field(min_length=1)
    max_structure_candidates: int = Field(default=64, ge=1)
    max_parameter_iterations: int = Field(default=200, ge=1)
    max_narrative_top_k: int = Field(default=10, ge=1)
    max_hybrid_seeds: int = Field(default=10, ge=0)


_DEFAULT_SEARCH_CAPACITY = HierarchicalSearchCapacity(profile_id="legacy", version="1.0")


class HierarchicalSearchConfig(BaseModel):
    """Controls the breadth, LLM budget, and seed policy of the structure-to-narrative search loop."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_structure_candidates: int = Field(default=8, ge=1)
    max_parameter_iterations: int = Field(default=12, ge=1)
    narrative_top_k: int = Field(default=3, ge=1)
    enable_hybrid_seeds: bool = True
    max_hybrid_seeds: int = Field(default=2, ge=0)
    llm_model_name: str = "gpt-5.4"
    llm_provider_hint: str | None = None
    random_seed: int = Field(default=42, ge=0)
    require_explicit_parameter_bounds: bool = True
    allow_legacy_shadow_inferred_bounds: bool = False

    @model_validator(mode="after")
    def _check_selected_capacity(self, info: ValidationInfo) -> HierarchicalSearchConfig:
        capacity = (
            info.context.get("hierarchical_search_capacity")
            if isinstance(info.context, dict)
            else None
        )
        if capacity is None:
            capacity = _DEFAULT_SEARCH_CAPACITY
        if not isinstance(capacity, HierarchicalSearchCapacity):
            raise ValueError("hierarchical search requires a selected capacity profile")
        for field, maximum, unit in (
            ("max_structure_candidates", capacity.max_structure_candidates, "tasks"),
            ("max_parameter_iterations", capacity.max_parameter_iterations, "iterations"),
            ("narrative_top_k", capacity.max_narrative_top_k, "tasks"),
            ("max_hybrid_seeds", capacity.max_hybrid_seeds, "tasks"),
        ):
            requested = getattr(self, field)
            decision = resolve_limit(
                operation=f"policy_design.{field}",
                unit=unit,
                constraints={"selected_profile": maximum},
                requested=requested,
                profile_version=capacity.version,
            )
            if decision.effective != requested:
                raise ValueError(f"{field} exceeds selected search capacity")
        return self


def policy_program_fingerprint(candidate: PolicyCandidateSchema) -> str:
    """Fingerprint executable policy content independently from its evaluation basis.

    Candidate IDs, policy IDs, metadata, evidence, transport assumptions, model
    context, and sibling fallback choices do not change the executable subject.
    The full candidate hash still binds those fields. This program fingerprint
    supports duplicate-program comparison inside a search. It is not an
    evaluation cache key because runtime rules and evaluator versions are owned
    by the evaluator that performs the work.
    """
    policy = candidate.trinity_bundle.policy_spec.model_dump(mode="json", exclude_none=True)
    policy.pop("policy_id", None)
    payload = {
        "schema_version": candidate.schema_version,
        "policy_spec": policy,
        "rollout_plan": [
            item.model_dump(mode="json", exclude_none=True) for item in candidate.rollout_plan
        ],
        "target_population": candidate.target_population.model_dump(mode="json", exclude_none=True),
        "parameter_schedule": [
            item.model_dump(mode="json", exclude_none=True) for item in candidate.parameter_schedule
        ],
        "budget_allocation": [
            item.model_dump(mode="json", exclude_none=True) for item in candidate.budget_allocation
        ],
        "monitoring_plan": [
            item.model_dump(mode="json", exclude_none=True) for item in candidate.monitoring_plan
        ],
        "expected_harm_envelope": candidate.expected_harm_envelope.model_dump(
            mode="json", exclude_none=True
        ),
    }
    encoded = json.dumps(
        payload, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def policy_evaluation_basis_fingerprint(candidate: PolicyCandidateSchema) -> str:
    """Fingerprint candidate-side world, objective, evidence, and transport inputs.

    This is a basis identity, not a complete evaluation cache key. Callers still
    need to bind the evaluator and rule versions that govern a concrete run.
    """
    bundle = candidate.trinity_bundle
    payload = {
        "problem_frame": bundle.problem_frame.model_dump(mode="json", exclude_none=True),
        "model_spec": bundle.model_spec.model_dump(mode="json", exclude_none=True),
        "evidence_assumptions": [
            item.model_dump(mode="json", exclude_none=True)
            for item in candidate.evidence_assumptions
        ],
        "transport_assumptions": [
            item.model_dump(mode="json", exclude_none=True)
            for item in candidate.transport_assumptions
        ],
        "period_capacity_schedule": [
            item.model_dump(mode="json", exclude_none=True)
            for item in candidate.period_capacity_schedule
        ],
        "metadata": {
            key: value
            for key, value in candidate.metadata.items()
            if key
            not in {
                "policy_family",
                "fallback_variant_id",
                "parent_candidate_hash",
                "parent_structure_hash",
            }
        },
    }
    encoded = json.dumps(
        payload, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


class StructureCandidate(BaseModel):
    """Structure candidate with complete, program, and evaluation-basis identities."""

    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    structure_id: str = Field(min_length=1)
    candidate: PolicyCandidateSchema
    candidate_hash: str = Field(min_length=1)
    program_fingerprint: str | None = None
    evaluation_basis_fingerprint: str | None = None
    policy_family: str = Field(min_length=1)
    source: str = Field(min_length=1)
    accepted: bool = True
    rejection_reason: str | None = None
    mutation_hints: list[str] = Field(default_factory=list)
    equivalent_candidate_ids: tuple[str, ...] = ()
    equivalent_candidate_hashes: tuple[str, ...] = ()
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _bind_program_fingerprint(self) -> StructureCandidate:
        self.program_fingerprint, self.evaluation_basis_fingerprint = self._checked_identity(
            derive_missing=True
        )
        return self

    def _checked_identity(self, *, derive_missing: bool = False) -> tuple[str, str]:
        """Recheck the actual input before grouping or spending an evaluation."""
        if "parent_structure_hash" in self.metadata and self.metadata[
            "parent_structure_hash"
        ] != self.candidate.metadata.get("parent_structure_hash"):
            raise ValueError("structure_candidate_parent_mismatch")
        if self.accepted and self.rejection_reason is not None:
            raise ValueError("structure_candidate_conflicting_admission")
        if self.candidate_hash != self.candidate.candidate_hash():
            raise ValueError("structure_candidate_content_hash_mismatch")
        if not derive_missing and (
            self.program_fingerprint is None or self.evaluation_basis_fingerprint is None
        ):
            raise ValueError("structure_candidate_fingerprint_missing")
        expected = policy_program_fingerprint(self.candidate)
        if self.program_fingerprint not in (None, expected):
            raise ValueError("structure_candidate_program_fingerprint_mismatch")
        expected_basis = policy_evaluation_basis_fingerprint(self.candidate)
        if self.evaluation_basis_fingerprint not in (None, expected_basis):
            raise ValueError("structure_candidate_evaluation_basis_fingerprint_mismatch")
        return expected, expected_basis

    def evaluation_context(
        self, context: dict[str, Any], *, loop_id: str, task_family: str, domain: str
    ) -> dict[str, Any]:
        """Bind the search template after resolving the caller's transfer scope."""
        self._checked_identity()
        if not self.accepted:
            raise ValueError("structure_candidate_rejected")
        return {
            **context,
            "loop_id": loop_id,
            "candidate_template": self.candidate.as_search_payload(),
            "candidate_id": self.candidate.candidate_id,
            "candidate_hash": self.candidate_hash,
            "policy_family": self.policy_family,
            "policy_search_context": {
                **context.get("policy_search_context", {}),
                "structure_id": self.structure_id,
                "policy_family": self.policy_family,
                "structure_candidate_hash": self.candidate_hash,
                "candidate_hash": self.candidate_hash,
                "parent_structure_hash": self.candidate.metadata.get("parent_structure_hash"),
                "task_family": task_family,
                "domain": domain,
            },
        }


class DeferredStructureCandidate(BaseModel):
    """A generated structure omitted from the current bounded search."""

    model_config = ConfigDict(extra="forbid")

    candidate: StructureCandidate
    reason: Literal["structure_budget_exceeded", "admission_record_budget_exceeded"]
    assessment: Literal["not_assessed", "assessed"]


class StructureCandidateSelection(list[StructureCandidate]):
    """List-compatible selected structures with the omitted candidates retained."""

    def __init__(
        self,
        selected: list[StructureCandidate],
        deferred: list[DeferredStructureCandidate],
    ) -> None:
        super().__init__(selected)
        self.deferred = tuple(deferred)


def _proposal_context(context: dict[str, Any], candidate: dict[str, Any]) -> dict[str, Any]:
    """Give each stage its own binding to the materialized parameter proposal."""
    return {
        **context,
        "candidate_id": candidate["candidate_id"],
        "candidate_hash": candidate["candidate_hash"],
        "candidate_template": copy.deepcopy(context["candidate_template"]),
        "policy_search_context": {
            **context["policy_search_context"],
            "candidate_hash": candidate["candidate_hash"],
        },
    }


def _checked_structure_keys(candidates: list[StructureCandidate]) -> list[tuple[str, str]]:
    """Check the content before allowing any key to index a search result."""
    subjects: dict[str, tuple[str, bool, str | None]] = {}
    keys: list[tuple[str, str]] = []
    for item in candidates:
        keys.append(item._checked_identity())
        subject = (item.candidate_hash, item.accepted, item.rejection_reason)
        if subjects.setdefault(item.structure_id, subject) != subject:
            raise ValueError("structure_candidate_id_conflict")
    return keys


def _canonicalize_structure_candidates(
    candidates: list[StructureCandidate],
    *,
    max_candidates: int,
    assess: Callable[[StructureCandidate], StructureCandidate] | None = None,
    deferred: list[DeferredStructureCandidate] | None = None,
) -> list[StructureCandidate]:
    """Collapse executable aliases while preserving their candidate identities."""
    keys = _checked_structure_keys(candidates)
    canonical: list[StructureCandidate] = []
    seen_programs: dict[tuple[str, str, bool, str | None], int] = {}
    representatives: dict[tuple[str, str], int] = {}
    for candidate, key in zip(candidates, keys, strict=True):
        if len(representatives) >= max_candidates and key not in representatives:
            if deferred is not None:
                deferred.append(
                    DeferredStructureCandidate(
                        candidate=candidate,
                        reason="structure_budget_exceeded",
                        assessment="not_assessed",
                    )
                )
            continue
        if assess is not None:
            candidate = assess(candidate)
            candidate._checked_identity()
        deduplication_key = (*key, candidate.accepted, candidate.rejection_reason)
        prior_index = seen_programs.get(deduplication_key)
        if prior_index is not None:
            prior = canonical[prior_index]
            equivalent_ids = list(prior.equivalent_candidate_ids)
            equivalent_hashes = list(prior.equivalent_candidate_hashes)
            if candidate.candidate.candidate_id != prior.candidate.candidate_id:
                equivalent_ids.append(candidate.candidate.candidate_id)
            if candidate.candidate_hash != prior.candidate_hash:
                equivalent_hashes.append(candidate.candidate_hash)
            canonical[prior_index] = prior.model_copy(
                update={
                    "equivalent_candidate_ids": tuple(dict.fromkeys(equivalent_ids)),
                    "equivalent_candidate_hashes": tuple(dict.fromkeys(equivalent_hashes)),
                }
            )
            continue
        preferred = representatives.get(key)
        if preferred is None or (candidate.accepted and not canonical[preferred].accepted):
            representatives[key] = len(canonical)
        seen_programs[deduplication_key] = len(canonical)
        canonical.append(candidate)

    # Reserve one slot per selected program and basis. Additional rejection
    # records may use spare slots, but cannot displace a permitted alias.
    if len(canonical) <= max_candidates:
        return canonical
    retained = set(representatives.values())
    for index in range(len(canonical)):
        if len(retained) >= max_candidates:
            break
        retained.add(index)
    if deferred is not None:
        deferred.extend(
            DeferredStructureCandidate(
                candidate=candidate,
                reason="admission_record_budget_exceeded",
                assessment="assessed" if assess is not None else "not_assessed",
            )
            for index, candidate in enumerate(canonical)
            if index not in retained
        )
    return [canonical[index] for index in sorted(retained)]


class ParameterSearchSpec(BaseModel):
    """Parameter-search bundle for one structure candidate, including codec paths and search space."""

    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    structure_id: str = Field(min_length=1)
    candidate: PolicyCandidateSchema
    parameter_paths: dict[str, str] = Field(default_factory=dict)
    template_values: dict[str, Any] = Field(default_factory=dict)
    search_space: SearchSpace
    policy_family: str = Field(min_length=1)


@dataclass(slots=True)
class OptimizerObjectiveSpec:
    """Objective mapping that tells the optimizer which signals define the shared frontier."""

    objective_names: list[str]
    directions: list[OptimizationDirection]
    objective_rule_specs: dict[str, str]
    frontier_projection_names: list[str]
    constraint_extractors: dict[str, Callable[[PolicyEvaluationVector], float]]


class NarrativeVariant(BaseModel):
    """Narrative variant public type."""

    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    variant_id: str = Field(min_length=1)
    candidate_hash: str = Field(min_length=1)
    brief: Any
    compliance_result: Any
    score: float = 0.0
    metadata: dict[str, Any] = Field(default_factory=dict)


def _tunable_paths(candidate: PolicyCandidateSchema) -> dict[str, str]:
    """Resolve the only fields a parameter proposal may vary in its template."""
    policy = candidate.trinity_bundle.policy_spec
    indexes = {item.intervention_id: index for index, item in enumerate(policy.interventions)}
    paths = {
        item.param_id: (
            f"trinity_bundle.policy_spec.interventions.{indexes[item.intervention_id]}"
            f".params.{item.param_path}"
        )
        for item in policy.parameters
        if item.tunable
    }
    tunable = set(paths)
    for index, entry in enumerate(candidate.parameter_schedule):
        if entry.param_id in tunable:
            paths[f"schedule::{entry.entry_id}"] = f"parameter_schedule.{index}.scheduled_value"
    return paths


def _verify_parameter_result(structure: StructureCandidate, result: SearchResult) -> None:
    """Reconcile actual proposals with the selected template, excluding external warm starts."""
    if result.telemetry.get("structure_candidate_hash") != structure.candidate_hash:
        raise ValueError("structure_candidate_result_mismatch")
    paths = _tunable_paths(structure.candidate)
    template = structure.candidate.model_dump(mode="json", exclude_none=True)
    for trial in result.history:
        if trial.iteration < 0 and not trial.current_policy_reevaluation:
            continue
        proposal = trial.candidate_proposal
        if proposal is None or not candidate_payloads_equal(
            materialize_candidate_proposal(proposal), trial.candidate
        ):
            raise ValueError("structure_candidate_result_mismatch")
        expected = copy.deepcopy(template)
        for path in paths.values():
            _set_path(expected, path, _get_path(trial.candidate, path))
        observed = dict(trial.candidate)
        observed.pop("candidate_hash", None)
        if not candidate_payloads_equal(expected, observed):
            raise ValueError("structure_candidate_result_mismatch")


class HierarchicalSearchState(BaseModel):
    """Mutable snapshot of the structure, parameter, and narrative stages for one search run."""

    model_config = ConfigDict(
        extra="forbid", arbitrary_types_allowed=True, validate_assignment=True
    )

    schema_version: Literal["1.0", "1.1"] = "1.0"
    current_level: PolicySearchLevel = PolicySearchLevel.STRUCTURE
    selected_search_capacity: HierarchicalSearchCapacity | None = None
    selected_problem_frame_capacity: ProblemFrameCapacity | None = None
    applied_search_config: dict[str, Any] | None = None
    structure_candidates: list[StructureCandidate] = Field(default_factory=list)
    deferred_structure_candidates: list[DeferredStructureCandidate] = Field(default_factory=list)
    pending_parameter_structure_ids: list[str] = Field(default_factory=list)
    pending_narrative_candidate_hashes: list[str] = Field(default_factory=list)
    narrative_scope: Literal["not_requested", "limited", "all_supplied"] = "not_requested"
    structure_coverage: Literal["open_candidate_space"] = "open_candidate_space"
    parameter_search_results: dict[str, SearchResult] = Field(default_factory=dict)
    narrative_variants: list[NarrativeVariant] = Field(default_factory=list)
    lessons_created: list[LessonCard] = Field(default_factory=list)

    @field_validator("structure_candidates")
    @classmethod
    def _validate_search_subjects(cls, items: list[StructureCandidate]) -> list[StructureCandidate]:
        _checked_structure_keys(items)
        return items

    def verify_structure_bindings(
        self,
        *,
        search_capacity: HierarchicalSearchCapacity | None = None,
        problem_frame_capacity: ProblemFrameCapacity | None = None,
        search_config: HierarchicalSearchConfig | None = None,
    ) -> None:
        """Recheck mutable search inputs before recording or selecting results."""
        expected_search = search_capacity or _DEFAULT_SEARCH_CAPACITY
        expected_frame = problem_frame_capacity or default_problem_frame_capacity()
        saved = (
            self.selected_search_capacity,
            self.selected_problem_frame_capacity,
            self.applied_search_config,
        )
        if self.schema_version == "1.1":
            if any(item is None for item in saved):
                raise ValueError("hierarchical search selected capacity record is incomplete")
            if self.selected_search_capacity != expected_search:
                raise ValueError("hierarchical search capacity profile mismatch")
            if self.selected_problem_frame_capacity != expected_frame:
                raise ValueError("hierarchical search frame profile mismatch")
            applied_config = HierarchicalSearchConfig.model_validate(
                self.applied_search_config,
                context={"hierarchical_search_capacity": expected_search},
            )
            if search_config is not None and applied_config != search_config:
                raise ValueError("hierarchical search config mismatch")
        elif any(item is not None for item in saved):
            raise ValueError("legacy hierarchical search has unexpected capacity fields")
        elif search_config is not None:
            raise ValueError("legacy hierarchical search config is not established")
        _checked_structure_keys(self.structure_candidates)
        for item in [
            *self.structure_candidates,
            *(item.candidate for item in self.deferred_structure_candidates),
        ]:
            item._checked_identity()
            PolicyCandidateSchema.model_validate(
                item.candidate.model_dump(mode="python"),
                context=_frame_validation_context(expected_frame),
            )
        accepted = {
            item.structure_id: item
            for item in self.structure_candidates
            if item.accepted and item.rejection_reason is None
        }
        if self.parameter_search_results.keys() - accepted.keys():
            raise ValueError("structure_candidate_result_unbound")
        for name, result in self.parameter_search_results.items():
            _verify_parameter_result(accepted[name], result)


class HierarchicalSearchResult(BaseModel):
    """Final coordinator output containing the stage state and published shared frontier."""

    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    state: HierarchicalSearchState
    shared_frontier: list[dict[str, Any]] = Field(default_factory=list)
    pareto_projection: ParetoViewProjection | None = None


# SearchResult is a dataclass whose deferred annotation includes ParetoViewProjection.
# Resolve the containing Pydantic models after the imported contracts are available so
# coordinator construction does not fail lazily on its first runtime result.
HierarchicalSearchState.model_rebuild()
HierarchicalSearchResult.model_rebuild()


class Phase2BoundsApplicability(BaseModel):
    """Search-owned applicability result for explicit Phase-2 parameter bounds."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    result_id: str
    invocation_id: str
    status: str
    checked_preconditions: list[dict[str, Any]] = Field(default_factory=list)
    failed_preconditions: list[dict[str, Any]] = Field(default_factory=list)
    repair_options: list[dict[str, Any]] = Field(default_factory=list)


class Phase2BoundsBlocker(BaseModel):
    """Search-owned blocker for missing or invalid Phase-2 lex bounds."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    blocker_id: str
    workspace_id: str
    blocked_port: str
    missing_input: str
    reason: str
    frontier_snapshot_ref: str
    applicability_result_ref: str
    repair_options: list[dict[str, Any]] = Field(default_factory=list)
    producer_missing_label: str = "producer_missing"


class Phase2ParameterBoundsResult(BaseModel):
    """Applicability plus frontier provenance for Phase-2 parameter search bounds."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    applicability: Phase2BoundsApplicability
    blocker: Phase2BoundsBlocker | None = None
    frontier_payload: dict[str, Any]


@dataclass(slots=True)
class PolicyParameterCodec:
    """Policy parameter codec public type."""

    parameter_paths: dict[str, str]
    template_values: dict[str, Any]

    def encode(self, candidate: dict[str, Any]) -> dict[str, Any]:
        encoded: dict[str, Any] = {}
        for name, path in self.parameter_paths.items():
            value = _get_path(candidate, path)
            exemplar = self.template_values.get(name)
            if isinstance(exemplar, (MoneyValue, RateValue, CountValue, DurationValue)):
                if isinstance(value, dict):
                    if (
                        isinstance(exemplar, (CountValue, DurationValue))
                        and type(value.get("value")) is not int
                    ):
                        raise ValueError("policy_search_quantity_integer_required")
                    value = type(exemplar).model_validate(value)
                if not isinstance(value, type(exemplar)):
                    raise ValueError("policy_search_quantity_type_mismatch")
                _check_quantity_unit(value, exemplar)
            if type(exemplar) in (int, bool):
                value = _restore_value_like(value, exemplar)
            encoded[name] = _normalize_value_like(value)
        return encoded

    def decode(
        self,
        params: dict[str, Any],
        *,
        context: dict[str, Any] | None = None,
        template: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        del context
        output = copy.deepcopy(template or {})
        for name, value in params.items():
            path = self.parameter_paths[name]
            exemplar = self.template_values.get(name)
            _set_path(output, path, _restore_value_like(value, exemplar))
        return output


def _frame_validation_context(
    capacity: ProblemFrameCapacity | None,
) -> dict[str, ProblemFrameCapacity] | None:
    """Carry only the caller-selected capacity to nested frame validation."""
    return {"problem_frame_capacity": capacity} if capacity is not None else None


_SELECTED_SEARCH_FRAME: ContextVar[tuple[object, ProblemFrameCapacity] | None] = ContextVar(
    "policy_design_search_frame_capacity", default=None
)


def _selected_search_frame() -> ProblemFrameCapacity | None:
    active = _SELECTED_SEARCH_FRAME.get()
    return active[1] if active is not None else None


def _with_frame_capacity[**P, R](
    method: Callable[Concatenate[HierarchicalSearchCoordinator, P], R],
) -> Callable[Concatenate[HierarchicalSearchCoordinator, P], R]:
    """Carry a selected capacity through nested runtime readers for one call."""

    @wraps(method)
    def wrapped(self: HierarchicalSearchCoordinator, *args: P.args, **kwargs: P.kwargs) -> R:
        active = _SELECTED_SEARCH_FRAME.get()
        capacity = (
            active[1]
            if active is not None and active[0] is self
            else self._problem_frame_capacity or default_problem_frame_capacity()
        )
        with problem_frame_capacity_scope(capacity):
            token = _SELECTED_SEARCH_FRAME.set((self, capacity))
            try:
                return method(self, *args, **kwargs)
            finally:
                _SELECTED_SEARCH_FRAME.reset(token)

    return wrapped


class HierarchicalSearchCoordinator:
    """Additive structure -> parameter -> narrative policy search."""

    def __init__(
        self,
        *,
        pareto_registry: ParetoRegistry | None = None,
        source_store: Any | None = None,
        lesson_registry: LessonRegistry | None = None,
        translator_worker: PolicyTranslatorWorker | None = None,
        translator_compliance: TranslatorCompliancePass | None = None,
        constraint_critic: ConstraintCritic | None = None,
        config: HierarchicalSearchConfig | None = None,
        problem_frame_capacity: ProblemFrameCapacity | None = None,
        search_capacity: HierarchicalSearchCapacity | None = None,
    ) -> None:
        self._pareto_registry = pareto_registry
        self._source_store = source_store
        self._lesson_registry = lesson_registry
        self._translator_worker = translator_worker or PolicyTranslatorWorker()
        self._translator_compliance = translator_compliance or TranslatorCompliancePass()
        self._constraint_critic = constraint_critic or ConstraintCritic()
        if search_capacity is not None and not isinstance(
            search_capacity, HierarchicalSearchCapacity
        ):
            raise TypeError("search capacity must be a selected HierarchicalSearchCapacity")
        self._search_capacity = (
            HierarchicalSearchCapacity.model_validate(search_capacity.model_dump(mode="python"))
            if search_capacity is not None
            else _DEFAULT_SEARCH_CAPACITY
        )
        self._config = HierarchicalSearchConfig.model_validate(
            (config or HierarchicalSearchConfig()).model_dump(mode="python"),
            context={"hierarchical_search_capacity": self._search_capacity},
        )
        if problem_frame_capacity is not None and not isinstance(
            problem_frame_capacity, ProblemFrameCapacity
        ):
            raise TypeError("problem frame capacity must be a trusted ProblemFrameCapacity")
        self._problem_frame_capacity = (
            ProblemFrameCapacity.model_validate(problem_frame_capacity.model_dump(mode="python"))
            if problem_frame_capacity is not None
            else None
        )

    @_with_frame_capacity
    def generate_structure_candidates(
        self,
        candidate: PolicyCandidateSchema,
        *,
        structure_validator: Callable[[PolicyCandidateSchema], bool] | None = None,
    ) -> StructureCandidateSelection:
        seeds: list[StructureCandidate] = []
        base_family = str(candidate.metadata.get("policy_family") or candidate.candidate_id)
        base_candidate = self._with_policy_family(candidate, base_family)
        seeds.append(
            StructureCandidate(
                structure_id=f"{candidate.candidate_id}_base",
                candidate=base_candidate,
                candidate_hash=base_candidate.candidate_hash(),
                policy_family=base_family,
                source="deterministic_base",
            )
        )

        for variant in candidate.fallback_variants:
            variant_bundle = variant.trinity_bundle
            intervention_ids = {
                intervention.intervention_id
                for intervention in variant_bundle.policy_spec.interventions
            }
            constraint_ids = {
                constraint.constraint_id
                for constraint in [
                    *variant_bundle.problem_frame.hard_constraints,
                    *variant_bundle.problem_frame.soft_constraints,
                ]
            }
            metric_ids = {
                item.metric_id
                for item in [
                    *variant_bundle.problem_frame.objectives,
                    *variant_bundle.problem_frame.kpis,
                ]
            }
            variant_candidate = PolicyCandidateSchema.from_trinity_bundle(
                variant_bundle,
                candidate_id=f"{candidate.candidate_id}_{variant.variant_id}",
                metadata={
                    **candidate.metadata,
                    "policy_family": base_family,
                    "parent_candidate_hash": candidate.candidate_hash(),
                    "parent_structure_hash": candidate.candidate_hash(),
                    "fallback_variant_id": variant.variant_id,
                },
            ).model_copy(
                update={
                    "schema_version": candidate.schema_version,
                    "target_population": candidate.target_population,
                    "budget_allocation": [
                        allocation
                        for allocation in candidate.budget_allocation
                        if (
                            allocation.intervention_id is None
                            or allocation.intervention_id in intervention_ids
                        )
                        and (
                            allocation.constraint_id is None
                            or allocation.constraint_id in constraint_ids
                        )
                    ],
                    "period_capacity_schedule": candidate.period_capacity_schedule,
                    "monitoring_plan": [
                        signal
                        for signal in candidate.monitoring_plan
                        if signal.metric_id in metric_ids
                        and (
                            signal.intervention_id is None
                            or signal.intervention_id in intervention_ids
                        )
                    ],
                    "expected_harm_envelope": candidate.expected_harm_envelope,
                    "transport_assumptions": candidate.transport_assumptions,
                    "implementation_notes": list(variant.notes),
                }
            )
            variant_candidate = PolicyCandidateSchema.model_validate(
                variant_candidate.model_dump(mode="python"),
                context=_frame_validation_context(_selected_search_frame()),
            )
            seeds.append(
                StructureCandidate(
                    structure_id=f"{candidate.candidate_id}_{variant.variant_id}",
                    candidate=variant_candidate,
                    candidate_hash=variant_candidate.candidate_hash(),
                    policy_family=base_family,
                    source="fallback_variant",
                )
            )

        seeds.extend(self._transfer_seed_candidates(candidate, base_family))
        seeds.extend(self._rollout_mutation_seeds(candidate, base_family))
        if self._config.enable_hybrid_seeds:
            seeds.extend(self._hybrid_seed_candidates(candidate, base_family))

        def assess(seed: StructureCandidate) -> StructureCandidate:
            critique = self._constraint_critic.evaluate(
                ConstraintCriticInput(candidate=seed.candidate)
            )
            if structure_validator is not None and not structure_validator(seed.candidate):
                seed = seed.model_copy(
                    update={
                        "accepted": False,
                        "rejection_reason": "structure_validator_rejected",
                    }
                )
            elif not critique.passed:
                seed = seed.model_copy(
                    update={
                        "accepted": False,
                        "rejection_reason": "constraint_critic_blocked",
                        "mutation_hints": critique.mutation_hints,
                    }
                )
            else:
                seed = seed.model_copy(update={"mutation_hints": critique.mutation_hints})
            return seed

        deferred: list[DeferredStructureCandidate] = []
        selected = _canonicalize_structure_candidates(
            seeds,
            max_candidates=self._config.max_structure_candidates,
            assess=assess,
            deferred=deferred,
        )
        return StructureCandidateSelection(selected, deferred)

    @_with_frame_capacity
    def build_parameter_search_spec(self, candidate: PolicyCandidateSchema) -> ParameterSearchSpec:
        parameter_specs = {
            parameter.param_id: parameter
            for parameter in candidate.trinity_bundle.policy_spec.parameters
        }
        bounds: list[ParameterBounds] = []
        parameter_paths = _tunable_paths(candidate)
        template_values: dict[str, Any] = {}

        for parameter in candidate.trinity_bundle.policy_spec.parameters:
            if not parameter.tunable:
                continue
            default = _normalize_value_like(parameter.default_value)
            lower = (
                None if parameter.min_value is None else _normalize_value_like(parameter.min_value)
            )
            upper = (
                None if parameter.max_value is None else _normalize_value_like(parameter.max_value)
            )
            dtype = _parameter_type(parameter.default_value)
            if self._config.require_explicit_parameter_bounds:
                phase2_bounds = derive_phase2_parameter_bounds(
                    workspace_id=str(
                        candidate.metadata.get("workspace_id") or candidate.candidate_id
                    ),
                    invocation_id=f"invoke-{parameter.param_id}",
                    default=default,
                    lower=lower,
                    upper=upper,
                )
                if phase2_bounds.blocker is not None:
                    raise ValueError(phase2_bounds.blocker.reason)
                bounds.append(
                    ParameterBounds.explicit(
                        name=parameter.param_id,
                        lower=lower,
                        upper=upper,
                        dtype=dtype,
                    )
                )
            else:
                if not self._config.allow_legacy_shadow_inferred_bounds:
                    raise ValueError(
                        "Inferred lex bounds are legacy-shadow/candidate-only; "
                        "set allow_legacy_shadow_inferred_bounds=True for compatibility."
                    )
                derived_lower, derived_upper = _derive_bounds(default, lower, upper)
                bounds.append(
                    ParameterBounds(
                        name=parameter.param_id,
                        lower=derived_lower,
                        upper=derived_upper,
                        dtype=dtype,
                    )
                )
            template_values[parameter.param_id] = parameter.default_value

        for entry in candidate.parameter_schedule:
            parameter = parameter_specs[entry.param_id]
            if not parameter.tunable:
                continue
            default = _normalize_value_like(entry.scheduled_value)
            lower = (
                None if parameter.min_value is None else _normalize_value_like(parameter.min_value)
            )
            upper = (
                None if parameter.max_value is None else _normalize_value_like(parameter.max_value)
            )
            dtype = _parameter_type(entry.scheduled_value)
            if self._config.require_explicit_parameter_bounds:
                phase2_bounds = derive_phase2_parameter_bounds(
                    workspace_id=str(
                        candidate.metadata.get("workspace_id") or candidate.candidate_id
                    ),
                    invocation_id=f"invoke-schedule-{entry.entry_id}",
                    default=default,
                    lower=lower,
                    upper=upper,
                )
                if phase2_bounds.blocker is not None:
                    raise ValueError(phase2_bounds.blocker.reason)
                bounds.append(
                    ParameterBounds.explicit(
                        name=f"schedule::{entry.entry_id}",
                        lower=lower,
                        upper=upper,
                        dtype=dtype,
                    )
                )
            else:
                if not self._config.allow_legacy_shadow_inferred_bounds:
                    raise ValueError(
                        "Inferred schedule bounds are legacy-shadow/candidate-only; "
                        "set allow_legacy_shadow_inferred_bounds=True for compatibility."
                    )
                lower, upper = _derive_bounds(default, lower, upper)
                bounds.append(
                    ParameterBounds(
                        name=f"schedule::{entry.entry_id}",
                        lower=lower,
                        upper=upper,
                        dtype=dtype,
                    )
                )
            template_values[f"schedule::{entry.entry_id}"] = entry.scheduled_value

        if not bounds:
            raise ValueError("No tunable policy parameters available for parameter search")

        # Check the selectable physical range before the strategy can draw a
        # value that the evaluator's existing JSON subject cannot carry.
        for bound in bounds:
            if bound.dtype == ParameterType.INTEGER:
                try:
                    _validate_json_subject([math.ceil(bound.lower), math.floor(bound.upper)])
                except ValueError as error:
                    raise ValueError(
                        f"policy_search_integer_bounds_outside_safe_json_range:{bound.name}"
                    ) from error

        return ParameterSearchSpec(
            structure_id=candidate.candidate_id,
            candidate=candidate,
            parameter_paths=parameter_paths,
            template_values=template_values,
            search_space=SearchSpace(bounds=bounds),
            policy_family=str(candidate.metadata.get("policy_family") or candidate.candidate_id),
        )

    def build_optimizer_objective_spec(
        self,
        candidate: PolicyCandidateSchema,
    ) -> OptimizerObjectiveSpec:
        template = ObjectiveStack().evaluate(PolicyEvaluationBundle(candidate=candidate))
        grouped_channels = [
            *(("primary", channel) for channel in template.primary.values()),
            *(("secondary", channel) for channel in template.secondary.values()),
            *(("penalties", channel) for channel in template.penalties.values()),
        ]
        channels_by_name: dict[str, tuple[str, Any]] = {}
        for group, channel in grouped_channels:
            existing = channels_by_name.get(channel.name)
            if existing is not None and _policy_vector_channel_rule_spec(
                existing[1], existing[0]
            ) != _policy_vector_channel_rule_spec(channel, group):
                raise ValueError(
                    f"selected policy objective {channel.name!r} has ambiguous channel rules"
                )
            channels_by_name.setdefault(channel.name, (group, channel))
        objective_names = list(channels_by_name)
        directions = [_to_search_direction(channels_by_name[name][1]) for name in objective_names]
        objective_rule_specs = {
            name: _policy_vector_channel_rule_spec(channel, group)
            for name, (group, channel) in channels_by_name.items()
        }
        frontier_projection_names = list(
            dict.fromkeys(template.frontier_objectives("global_feasible").keys())
        )
        constraint_extractors = {
            name: (
                lambda evaluation, constraint_name=name: float(
                    evaluation.hard_constraints.get(constraint_name).value
                    if evaluation.hard_constraints.get(constraint_name) is not None
                    else 1.0
                )
            )
            for name in template.hard_constraints
        }
        return OptimizerObjectiveSpec(
            objective_names=objective_names,
            directions=directions,
            objective_rule_specs=objective_rule_specs,
            frontier_projection_names=frontier_projection_names,
            constraint_extractors=constraint_extractors,
        )

    @_with_frame_capacity
    def run_parameter_search(
        self,
        structure: StructureCandidate,
        *,
        loop_id: str,
        stage_b_evaluator: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]],
        stage_a_evaluator: Callable[[dict[str, Any], dict[str, Any]], tuple[float, bool]]
        | None = None,
        initial_context: dict[str, Any] | None = None,
        candidate_only_seed_evaluations: list[Evaluation] | None = None,
    ) -> SearchResult:
        context = dict(initial_context or {})
        transfer_context = resolve_transfer_context(
            candidate=structure.candidate,
            context=context,
            run_id=loop_id,
        )
        context = structure.evaluation_context(
            context,
            loop_id=loop_id,
            task_family=transfer_context.task_family,
            domain=transfer_context.domain,
        )
        context["transfer_context"] = transfer_context
        spec = self.build_parameter_search_spec(structure.candidate)
        objective_spec = self.build_optimizer_objective_spec(structure.candidate)
        codec = PolicyParameterCodec(spec.parameter_paths, spec.template_values)
        strategy = MOBayesianOptimizer(
            spec.search_space,
            objective_names=objective_spec.objective_names,
            directions=objective_spec.directions,
            objective_rule_specs=objective_spec.objective_rule_specs,
        )
        adapter = StrategyAdapter(
            strategy,
            spec.search_space,
            codec=codec,
            canonical_template=structure.candidate,
            objective_extractor=lambda iteration: _optimizer_objectives_for_iteration(
                iteration,
                objective_spec,
            ),
        )
        seed_bundle = None
        initial_evaluations: list[dict[str, Any]] = []
        if self._pareto_registry is not None:
            max_seeds = max(1, self._config.max_hybrid_seeds + 1)
            seed_bundle = self._pareto_registry.get_seed_bundle(
                transfer_context,
                max_seeds=max_seeds,
            )
            initial_evaluations = self._pareto_registry.build_warm_start_evaluations(
                transfer_context,
                max_seeds=max_seeds,
            )
        effective_stage_a = stage_a_evaluator or _always_pass_stage_a
        (
            transfer_initials,
            transfer_report,
            transfer_stage_a_count,
            transfer_stage_b_count,
        ) = _reevaluate_candidate_only_transfer_seeds(
            candidate_only_seed_evaluations or [],
            spec=spec,
            objective_spec=objective_spec,
            codec=codec,
            context=context,
            stage_a_evaluator=effective_stage_a,
            stage_b_evaluator=stage_b_evaluator,
            constraint_critic=self._constraint_critic,
            source_store=self._source_store,
            problem_frame_capacity=_selected_search_frame(),
        )
        initial_evaluations.extend(transfer_initials)
        result = _run_blueprint_parameter_search(
            loop_id=loop_id,
            adapter=adapter,
            max_iterations=self._config.max_parameter_iterations,
            stage_b_evaluator=stage_b_evaluator,
            stage_a_evaluator=effective_stage_a,
            context=context,
            initial_evaluations=initial_evaluations,
            source_store=self._source_store,
        )
        result.telemetry["structure_candidate_hash"] = structure.candidate_hash
        _verify_parameter_result(structure, result)
        result.stage_a_evaluations += transfer_stage_a_count
        result.stage_b_evaluations += transfer_stage_b_count
        if candidate_only_seed_evaluations is not None:
            result.telemetry["candidate_only_transfer"] = transfer_report
        result.telemetry["optimizer_objectives"] = list(objective_spec.objective_names)
        result.telemetry["frontier_projection_names"] = list(
            objective_spec.frontier_projection_names
        )
        result.telemetry["constraint_names"] = sorted(objective_spec.constraint_extractors)
        if seed_bundle is not None:
            result.telemetry["frontier_seed_count"] = len(seed_bundle.entries)
            result.telemetry["frontier_scope_refusals"] = [
                refusal.model_dump(mode="json") for refusal in seed_bundle.scope_refusals
            ]
            result.telemetry["seed_domains"] = list(seed_bundle.seed_domains)
            result.telemetry["cross_domain_seed_count"] = seed_bundle.cross_domain_seed_count
        if self._pareto_registry is not None:
            for iteration in result.history:
                if iteration.policy_evaluation is None:
                    continue
                if iteration.iteration < 0 and not iteration.current_policy_reevaluation:
                    continue
                self._pareto_registry.update(
                    loop_id,
                    candidate_hash=policy_candidate_hash(
                        iteration.candidate_proposal or iteration.candidate
                    ),
                    evaluation=iteration.policy_evaluation,
                    candidate_id=iteration.policy_evaluation.candidate_id,
                    candidate_ref=iteration.candidate_ref,
                    evaluation_ref=iteration.evaluation_ref,
                    policy_family=structure.policy_family,
                    seed_payload=dict(iteration.candidate),
                    candidate_proposal=iteration.candidate_proposal,
                    task_family=transfer_context.task_family,
                    domain=transfer_context.domain,
                    transfer_context=transfer_context,
                    metadata={
                        "structure_id": structure.structure_id,
                        "parent_structure_hash": structure.candidate.metadata.get(
                            "parent_structure_hash"
                        ),
                    },
                )
            result.pareto_front = self._pareto_registry.as_legacy_frontier_payload(
                loop_id, transfer_context=transfer_context
            )
            result.pareto_projection = self._pareto_registry.get_snapshot(
                loop_id, transfer_context=transfer_context
            ).project_view(ParetoView.GLOBAL_FEASIBLE)
        return result

    @_with_frame_capacity
    def run_narrative_search(
        self,
        bundles: list[tuple[str, TranslatorInputBundle]],
    ) -> list[NarrativeVariant]:
        variants: list[NarrativeVariant] = []
        for index, (candidate_hash, bundle) in enumerate(
            bundles[: self._config.narrative_top_k],
            start=1,
        ):
            brief = self._translator_worker.translate(bundle)
            compliance = self._translator_compliance.evaluate(
                brief,
                dossier=bundle.dossier,
                readiness_contract=bundle.readiness_contract,
                constraint_report=bundle.constraint_report,
                subgroup_report=bundle.subgroup_report,
                uncertainty_report=bundle.uncertainty_report,
            )
            variants.append(
                NarrativeVariant(
                    variant_id=f"{candidate_hash}_narrative_{index}",
                    candidate_hash=candidate_hash,
                    brief=brief,
                    compliance_result=compliance,
                    score=_score_narrative_variant(brief, compliance),
                    metadata={
                        "readiness_level": brief.readiness_level,
                        "compliance_passed": compliance.passed,
                    },
                )
            )
        variants.sort(key=lambda item: item.score, reverse=True)
        return variants

    @_with_frame_capacity
    def run(
        self,
        candidate: PolicyCandidateSchema,
        *,
        loop_id: str,
        stage_b_evaluator: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]] | None = None,
        stage_a_evaluator: Callable[[dict[str, Any], dict[str, Any]], tuple[float, bool]]
        | None = None,
        structure_validator: Callable[[PolicyCandidateSchema], bool] | None = None,
        narrative_input_builder: Callable[
            [StructureCandidate, SearchResult | None], TranslatorInputBundle | None
        ]
        | None = None,
        initial_context: dict[str, Any] | None = None,
        candidate_only_seed_evaluations: list[Evaluation] | None = None,
    ) -> HierarchicalSearchResult:
        if candidate_only_seed_evaluations and stage_b_evaluator is None:
            raise ValueError("candidate-only transfer requires a policy Stage B evaluator")
        transfer_context = resolve_transfer_context(
            candidate=candidate,
            context=initial_context or {},
            run_id=loop_id,
        )
        state = HierarchicalSearchState(
            schema_version="1.1",
            current_level=PolicySearchLevel.STRUCTURE,
            selected_search_capacity=self._search_capacity,
            selected_problem_frame_capacity=_selected_search_frame(),
            applied_search_config=self._config.model_dump(mode="python"),
        )
        structures = self.generate_structure_candidates(
            candidate,
            structure_validator=structure_validator,
        )
        state.structure_candidates = structures
        state.deferred_structure_candidates = list(structures.deferred)
        state.lessons_created.extend(self._record_rejection_lessons(structures, loop_id))

        accepted = [item for item in structures if item.accepted]
        if stage_b_evaluator is None:
            state.pending_parameter_structure_ids = [item.structure_id for item in accepted]
        if stage_b_evaluator is not None:
            state.current_level = PolicySearchLevel.PARAMETER
            for structure in accepted:
                state.parameter_search_results[structure.structure_id] = self.run_parameter_search(
                    structure,
                    loop_id=loop_id,
                    stage_b_evaluator=stage_b_evaluator,
                    stage_a_evaluator=stage_a_evaluator,
                    initial_context=initial_context,
                    candidate_only_seed_evaluations=candidate_only_seed_evaluations,
                )

        if candidate_only_seed_evaluations:
            admitted = sum(
                int(result.telemetry.get("candidate_only_transfer", {}).get("accepted_count", 0))
                for result in state.parameter_search_results.values()
            )
            if admitted == 0:
                raise ValueError(
                    "candidate-only transfer requested but no source candidate passed "
                    "policy validation and Stage A/Stage B re-evaluation"
                )

        if narrative_input_builder is not None:
            state.current_level = PolicySearchLevel.NARRATIVE
            bundles: list[tuple[str, TranslatorInputBundle]] = []
            for structure in accepted:
                result = state.parameter_search_results.get(structure.structure_id)
                structure._checked_identity()
                bundle = narrative_input_builder(structure, result)
                structure._checked_identity()
                if bundle is None:
                    state.pending_narrative_candidate_hashes.append(structure.candidate_hash)
                    continue
                bundles.append((structure.candidate_hash, bundle))
            state.pending_narrative_candidate_hashes.extend(
                candidate_hash for candidate_hash, _ in bundles[self._config.narrative_top_k :]
            )
            state.narrative_scope = (
                "limited" if state.pending_narrative_candidate_hashes else "all_supplied"
            )
            state.narrative_variants = self.run_narrative_search(bundles)

        shared_frontier: list[dict[str, Any]] = []
        pareto_projection = None
        if self._pareto_registry is not None:
            shared_frontier = self._pareto_registry.as_legacy_frontier_payload(
                loop_id, transfer_context=transfer_context
            )
            pareto_projection = self._pareto_registry.get_snapshot(
                loop_id, transfer_context=transfer_context
            ).project_view(ParetoView.GLOBAL_FEASIBLE)
        state.verify_structure_bindings(
            search_capacity=self._search_capacity,
            problem_frame_capacity=_selected_search_frame(),
            search_config=self._config,
        )
        return HierarchicalSearchResult(
            state=state,
            shared_frontier=shared_frontier,
            pareto_projection=pareto_projection,
        )

    def _rollout_mutation_seeds(
        self,
        candidate: PolicyCandidateSchema,
        policy_family: str,
    ) -> list[StructureCandidate]:
        if len(candidate.rollout_plan) < 2:
            return []
        reordered = [
            step.model_copy(update={"order": index})
            for index, step in enumerate(reversed(candidate.rollout_plan))
        ]
        try:
            mutated = candidate.model_copy(
                update={
                    "candidate_id": f"{candidate.candidate_id}_rollout_reverse",
                    "rollout_plan": reordered,
                    "metadata": {
                        **candidate.metadata,
                        "policy_family": policy_family,
                        "parent_structure_hash": candidate.candidate_hash(),
                    },
                }
            )
        except Exception:
            return []
        return [
            StructureCandidate(
                structure_id=f"{candidate.candidate_id}_rollout_reverse",
                candidate=mutated,
                candidate_hash=mutated.candidate_hash(),
                policy_family=policy_family,
                source="rollout_mutation",
                metadata={"parent_structure_hash": candidate.candidate_hash()},
            )
        ]

    def _transfer_seed_candidates(
        self,
        candidate: PolicyCandidateSchema,
        policy_family: str,
    ) -> list[StructureCandidate]:
        if self._pareto_registry is None:
            return []
        target_context = resolve_transfer_context(
            candidate=candidate, fallback_run_id=candidate.candidate_id
        )
        bundle = self._pareto_registry.get_seed_bundle(
            target_context,
            max_seeds=max(1, self._config.max_hybrid_seeds),
        )
        seeds: list[StructureCandidate] = []
        for index, entry in enumerate(bundle.entries, start=1):
            if not entry.seed_payload:
                continue
            try:
                proposal = entry.candidate_proposal
                source = (
                    proposal.strategy_context.subject
                    if proposal is not None
                    and proposal.strategy_context is not None
                    and proposal.strategy_context.policy_schema
                    else entry.seed_payload
                )
                seeded_candidate = PolicyCandidateSchema.model_validate(
                    source, context=_frame_validation_context(_selected_search_frame())
                )
            except Exception:
                continue
            seeded_candidate = seeded_candidate.model_copy(
                update={
                    "metadata": {
                        **seeded_candidate.metadata,
                        "policy_family": policy_family,
                        "transfer_seed_domain": entry.domain,
                        "transfer_seed_weight": entry.provenance_weight,
                        "parent_structure_hash": candidate.candidate_hash(),
                    }
                }
            )
            seeds.append(
                StructureCandidate(
                    structure_id=f"{candidate.candidate_id}_transfer_seed_{index}",
                    candidate=seeded_candidate,
                    candidate_hash=seeded_candidate.candidate_hash(),
                    policy_family=policy_family,
                    source="transfer_seed",
                    metadata={
                        "transfer_seed_domain": entry.domain,
                        "transfer_provenance_weight": entry.provenance_weight,
                        "parent_structure_hash": candidate.candidate_hash(),
                    },
                )
            )
        return seeds

    def _hybrid_seed_candidates(
        self,
        candidate: PolicyCandidateSchema,
        policy_family: str,
    ) -> list[StructureCandidate]:
        if self._config.max_hybrid_seeds <= 0:
            return []
        client = create_traced_gateway_client(
            model_name=self._config.llm_model_name,
            provider_hint=self._config.llm_provider_hint,
            run_id=f"{candidate.candidate_id}_hybrid_seed",
        )
        gateway_available = client is not None
        candidates: list[PolicyCandidateSchema] = []

        monitoring_seed = self._build_monitoring_hybrid_seed(candidate)
        if monitoring_seed is not None:
            candidates.append(monitoring_seed)
        transport_seed = self._build_transport_hybrid_seed(candidate)
        if transport_seed is not None:
            candidates.append(transport_seed)
        evidence_seed = self._build_evidence_hybrid_seed(candidate)
        if evidence_seed is not None:
            candidates.append(evidence_seed)

        seeds: list[StructureCandidate] = []
        parent = candidate.candidate_hash()
        seen_hashes = {
            self._with_policy_family(candidate, policy_family, parent=parent).candidate_hash()
        }
        for index, hybrid_candidate in enumerate(candidates, start=1):
            hybrid_candidate = self._with_policy_family(
                hybrid_candidate, policy_family, parent=parent
            )
            candidate_hash = hybrid_candidate.candidate_hash()
            if candidate_hash in seen_hashes:
                continue
            seen_hashes.add(candidate_hash)
            seeds.append(
                StructureCandidate(
                    structure_id=f"{candidate.candidate_id}_hybrid_{index}",
                    candidate=hybrid_candidate,
                    candidate_hash=candidate_hash,
                    policy_family=policy_family,
                    source="hybrid_seed_deterministic",
                    metadata={
                        "parent_structure_hash": parent,
                        "hybrid_gateway_available": gateway_available,
                    },
                )
            )
            if len(seeds) >= self._config.max_hybrid_seeds:
                break
        return seeds

    def _build_monitoring_hybrid_seed(
        self,
        candidate: PolicyCandidateSchema,
    ) -> PolicyCandidateSchema | None:
        bundle = candidate.trinity_bundle
        known_metric_ids = {signal.metric_id for signal in candidate.monitoring_plan}
        metric_id = next(
            (
                item.metric_id
                for item in chain(bundle.problem_frame.kpis, bundle.problem_frame.objectives)
                if item.metric_id not in known_metric_ids
            ),
            None,
        )
        intervention_id = None
        if bundle.policy_spec.interventions:
            intervention_id = bundle.policy_spec.interventions[0].intervention_id
        if metric_id is None:
            return None
        monitoring_signal = MonitoringSignalSpec(
            monitoring_id=f"monitor_hybrid_{candidate.candidate_id}",
            metric_id=metric_id,
            intervention_id=intervention_id,
            notes=["Hybrid seed added monitoring coverage for an untracked policy metric."],
        )
        return candidate.model_copy(
            update={
                "candidate_id": f"{candidate.candidate_id}_hybrid_monitoring",
                "monitoring_plan": [*candidate.monitoring_plan, monitoring_signal],
                "metadata": {
                    **candidate.metadata,
                    "hybrid_seed_type": "monitoring_expansion",
                },
            }
        )

    def _build_transport_hybrid_seed(
        self,
        candidate: PolicyCandidateSchema,
    ) -> PolicyCandidateSchema | None:
        if candidate.transport_assumptions:
            return None
        domain = str(candidate.metadata.get("domain") or candidate.candidate_id)
        assumption = TransportAssumptionSpec(
            transport_id=f"transport_hybrid_{candidate.candidate_id}",
            description="Policy effects transport from the observed sample to the declared target population.",
            source_context=domain,
            target_context=str(candidate.target_population.geography or domain),
            compatible_population_tags=list(candidate.target_population.compatible_transport_tags),
            caveats=[
                "Hybrid seed surfaces transport assumptions explicitly for later judge review."
            ],
        )
        return candidate.model_copy(
            update={
                "candidate_id": f"{candidate.candidate_id}_hybrid_transport",
                "transport_assumptions": [assumption],
                "metadata": {
                    **candidate.metadata,
                    "hybrid_seed_type": "transport_surface",
                },
            }
        )

    def _build_evidence_hybrid_seed(
        self,
        candidate: PolicyCandidateSchema,
    ) -> PolicyCandidateSchema | None:
        if candidate.evidence_assumptions:
            return None
        model_assumptions = list(candidate.trinity_bundle.model_spec.assumptions)
        if not model_assumptions:
            return None
        source = model_assumptions[0]
        assumption = PolicyAssumptionSpec(
            assumption_id=f"evidence_hybrid_{candidate.candidate_id}",
            description=source.description,
            source_assumption_id=source.assumption_id,
            notes=[
                "Hybrid seed promotes model assumption into surfaced policy evidence assumption."
            ],
        )
        return candidate.model_copy(
            update={
                "candidate_id": f"{candidate.candidate_id}_hybrid_evidence",
                "evidence_assumptions": [assumption],
                "metadata": {
                    **candidate.metadata,
                    "hybrid_seed_type": "evidence_surface",
                },
            }
        )

    def _with_policy_family(
        self,
        candidate: PolicyCandidateSchema,
        policy_family: str,
        *,
        parent: str | None = None,
    ) -> PolicyCandidateSchema:
        metadata = {**candidate.metadata, "policy_family": policy_family}
        if parent is not None:
            metadata["parent_structure_hash"] = parent
        return candidate.model_copy(update={"metadata": metadata})

    def _record_rejection_lessons(
        self,
        structures: list[StructureCandidate],
        loop_id: str,
    ) -> list[LessonCard]:
        if self._lesson_registry is None:
            return []
        lessons: list[LessonCard] = []
        transfer_context = resolve_transfer_context(
            candidate=structures[0].candidate if structures else None,
            run_id=loop_id,
        )
        for structure in structures:
            if structure.accepted:
                continue
            lesson = LessonCard(
                kind=LessonKind.FAILURE,
                summary=(
                    f"Structure candidate '{structure.structure_id}' was rejected: "
                    f"{structure.rejection_reason or 'unknown'}."
                ),
                failure_type=structure.rejection_reason or "structure_rejected",
                stage_name="hierarchical_structure_search",
                fidelity_level=1,
                candidate_hash=structure.candidate_hash,
                source_run_id=loop_id,
                confidence=0.8,
                trust_level=LessonTrustLevel.LOCAL,
                tags=["policy_mode", "hierarchical_search"],
                mutation_hints=list(structure.mutation_hints),
                metadata={"structure_id": structure.structure_id},
            )
            self._lesson_registry.record_local(lesson, context=transfer_context)
            lessons.append(lesson)
        return lessons


def _optional_artifact_ref(value: Any) -> ArtifactRef | None:
    if value is None:
        return None
    try:
        return ArtifactRef.model_validate(value)
    except (TypeError, ValueError):
        return None


def _run_blueprint_parameter_search(
    *,
    loop_id: str,
    adapter: StrategyAdapter,
    max_iterations: int,
    stage_b_evaluator: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]],
    stage_a_evaluator: Callable[[dict[str, Any], dict[str, Any]], tuple[float, bool]],
    context: dict[str, Any],
    initial_evaluations: list[dict[str, Any]],
    source_store: Any | None = None,
) -> SearchResult:
    start = datetime.now(UTC)
    stopping = MaxIterations(max_iterations)
    stopping.reset()
    history: list[SearchIteration] = []
    best_candidate: dict[str, Any] | None = None
    best_objective = float("inf")
    best_rank_key: tuple[Any, ...] | None = None
    stage_a_count = 0
    stage_b_count = 0
    telemetry: dict[str, Any] = {"runtime": "blueprint_parameter_search"}

    for warm_start in initial_evaluations:
        source_payload = warm_start.get("stage_b_result")
        source_results = (
            source_payload.get("simulation_results") if isinstance(source_payload, dict) else None
        )
        policy_evaluation = _coerce_policy_evaluation(source_payload)
        warm_metadata = warm_start.get("metadata")
        proposal_data = warm_start.get("candidate_proposal")
        proposal = (
            CandidateProposal.model_validate(proposal_data) if proposal_data is not None else None
        )
        warm_candidate = dict(warm_start.get("candidate", {}))
        if proposal is not None and not candidate_payloads_equal(
            materialize_candidate_proposal(proposal), warm_candidate
        ):
            raise ValueError("warm_start_candidate_subject_mismatch")
        warm_candidate_ref = _optional_artifact_ref(warm_start.get("candidate_ref"))
        warm_evaluation_ref = _optional_artifact_ref(warm_start.get("evaluation_ref"))
        source_verified = verify_policy_evaluation_source(
            source_store, proposal, policy_evaluation, warm_candidate_ref, warm_evaluation_ref
        )
        seed_only = (
            isinstance(warm_metadata, dict) and warm_metadata.get("seed_only") is True
        ) or not source_verified
        objective_value: float | None = None
        score_status = ObjectiveScoreStatus.NOT_ESTABLISHED
        score_assessment = None
        objective_details: list[ObjectiveValue] = []
        rank_key = None
        if policy_evaluation is not None and not seed_only:
            objective_value, score_status = policy_evaluation.legacy_scalar_proxy_for_search(
                source_results if isinstance(source_results, dict) else None
            )
            score_assessment = policy_evaluation.score_assessment
            rank_key = _policy_rank_key(
                policy_evaluation,
                source_results if isinstance(source_results, dict) else None,
            )
            objective_details = policy_evaluation.as_legacy_objectives(
                source_results if isinstance(source_results, dict) else None
            )
        record = SearchIteration(
            iteration=-1,
            candidate=warm_candidate,
            objective_value=(
                objective_value
                if score_status is ObjectiveScoreStatus.AVAILABLE
                else None
                if seed_only
                else warm_start.get("objective_value")
            ),
            objective_details=objective_details,
            is_promising=not seed_only and bool(warm_start.get("is_promising", False)),
            stage_a_passed=True,
            stage_b_result=source_payload,
            duration_seconds=0.0,
            policy_evaluation=policy_evaluation,
            score_status=score_status,
            score_assessment=score_assessment,
            candidate_proposal=proposal,
            candidate_ref=warm_candidate_ref,
            evaluation_ref=warm_evaluation_ref,
            current_policy_reevaluation=(
                warm_start.get("current_policy_reevaluation") is True and source_verified
            ),
        )
        history.append(record)
        if rank_key is not None:
            if best_rank_key is None or rank_key > best_rank_key:
                best_rank_key = rank_key
                best_candidate = dict(record.candidate)
                best_objective = _diagnostic_policy_score(
                    policy_evaluation,
                    source_results if isinstance(source_results, dict) else None,
                )

    stopping_reason: str | None = None
    iteration = 0
    while iteration < max_iterations:
        stop_check = stopping.check(
            [_history_record(item) for item in history if item.iteration >= 0],
            {"iteration": iteration, "best_objective": best_objective},
        )
        if stop_check.should_stop:
            stopping_reason = stop_check.reason
            break

        proposal = adapter.generate_proposal(history, best_candidate, context)
        candidate = materialize_candidate_proposal(proposal)
        iter_start = datetime.now(UTC)
        stage_a_count += 1
        stage_a_result = invoke_candidate_evaluator(
            stage_a_evaluator,
            copy.deepcopy(candidate),
            _proposal_context(context, candidate),
            proposal,
        )
        if isinstance(stage_a_result, EvaluationBundle):
            stage_a_passed = stage_a_result.stage_a_passed
            stage_a_ticket = funnel_prior_ticket_id(
                stage_a_evaluator, stage_b_evaluator, stage_a_result
            )
        else:
            _, stage_a_passed = stage_a_result
            stage_a_ticket = None
        stage_b_result: dict[str, Any] | None = None
        policy_evaluation: PolicyEvaluationVector | None = None
        objective_value: float | None = None
        score_status = ObjectiveScoreStatus.NOT_ESTABLISHED
        score_assessment = None
        objective_details: list[Any] = []
        is_promising = False
        candidate_ref: ArtifactRef | None = None
        evaluation_ref: ArtifactRef | None = None
        source_verified = False
        if stage_a_passed:
            stage_b_count += 1
            stage_b_result = invoke_candidate_evaluator(
                stage_b_evaluator,
                copy.deepcopy(candidate),
                _proposal_context(context, candidate),
                proposal,
                prior_ticket_id=stage_a_ticket,
            )
            policy_evaluation = _coerce_policy_evaluation(stage_b_result)
            try:
                policy_candidate_hash(
                    proposal,
                    metadata_hash=(
                        policy_evaluation.metadata.get("candidate_hash")
                        if policy_evaluation
                        else None
                    ),
                    explicit_hash=(
                        stage_b_result.get("candidate_hash")
                        if isinstance(stage_b_result, dict)
                        else None
                    ),
                )
            except (TypeError, ValueError):
                policy_evaluation = None
                score_status = ObjectiveScoreStatus.INVALID
                stage_b_result = {**(stage_b_result or {}), "candidate_identity_error": "mismatch"}
            if policy_evaluation is not None:
                candidate_ref = _optional_artifact_ref(stage_b_result.get("candidate_ref"))
                evaluation_ref = _optional_artifact_ref(stage_b_result.get("policy_evaluation_ref"))
                source_verified = verify_policy_evaluation_source(
                    source_store, proposal, policy_evaluation, candidate_ref, evaluation_ref
                )
            if policy_evaluation is not None and source_verified:
                objective_details = policy_evaluation.as_legacy_objectives(
                    stage_b_result.get("simulation_results")
                    if isinstance(stage_b_result.get("simulation_results"), dict)
                    else None
                )
                source_results = stage_b_result.get("simulation_results")
                score_assessment = policy_evaluation.score_assessment
                objective_value, score_status = policy_evaluation.legacy_scalar_proxy_for_search(
                    source_results if isinstance(source_results, dict) else None
                )
                rank_key = _policy_rank_key(
                    policy_evaluation,
                    source_results if isinstance(source_results, dict) else None,
                )
                if rank_key is not None and (best_rank_key is None or rank_key > best_rank_key):
                    best_rank_key = rank_key
                    best_candidate = dict(candidate)
                    diagnostic_score = _diagnostic_policy_score(
                        policy_evaluation,
                        source_results if isinstance(source_results, dict) else None,
                    )
                    if diagnostic_score is not None:
                        best_objective = diagnostic_score
            is_promising = (
                policy_evaluation is not None
                and source_verified
                and bool(stage_b_result)
                and str((stage_b_result or {}).get("feedback", {}).get("verdict", "")).upper()
                == "APPROVE"
            )

        history.append(
            SearchIteration(
                iteration=iteration,
                candidate=dict(candidate),
                objective_value=objective_value,
                objective_details=objective_details,
                is_promising=is_promising,
                stage_a_passed=stage_a_passed,
                stage_b_result=stage_b_result,
                duration_seconds=(datetime.now(UTC) - iter_start).total_seconds(),
                policy_evaluation=policy_evaluation,
                score_status=score_status,
                score_assessment=score_assessment,
                candidate_proposal=proposal,
                candidate_ref=candidate_ref,
                evaluation_ref=evaluation_ref,
            )
        )
        iteration += 1

    if stopping_reason is None:
        stopping_reason = f"Maximum iterations ({max_iterations}) reached"

    return SearchResult(
        search_id=loop_id,
        status=SearchStatus.STOPPED,
        best_candidate=best_candidate,
        best_objective=best_objective,
        iterations_completed=iteration,
        history=history,
        stopping_reason=stopping_reason,
        total_duration_seconds=(datetime.now(UTC) - start).total_seconds(),
        stage_a_evaluations=stage_a_count,
        stage_b_evaluations=stage_b_count,
        telemetry=telemetry,
    )


def _coerce_policy_evaluation(stage_b_result: Any) -> PolicyEvaluationVector | None:
    if isinstance(stage_b_result, dict):
        raw = stage_b_result.get("policy_evaluation", stage_b_result)
    else:
        raw = stage_b_result
    try:
        return _normalize_policy_evaluation_vector(raw, allow_mapping=isinstance(raw, dict))
    except (TypeError, ValueError):
        return None


def _optimizer_objectives_for_iteration(
    iteration: SearchIteration,
    spec: OptimizerObjectiveSpec,
) -> list[ObjectiveValue]:
    if iteration.policy_evaluation is None:
        return list(iteration.objective_details)
    return _optimizer_objectives_from_policy_evaluation(
        iteration.policy_evaluation, spec, iteration.stage_b_result
    )


def _optimizer_objectives_from_policy_evaluation(
    evaluation: PolicyEvaluationVector,
    spec: OptimizerObjectiveSpec,
    source: Any = None,
) -> list[ObjectiveValue]:
    infeasibility_penalty = _constraint_penalty(evaluation, spec)
    values: list[ObjectiveValue] = []
    groups = ("primary", "secondary", "penalties")
    for name, direction in zip(spec.objective_names, spec.directions, strict=True):
        expected_rule_spec = spec.objective_rule_specs.get(name)
        if expected_rule_spec is None:
            continue
        try:
            rule = json.loads(expected_rule_spec)
            group = rule["group"]
        except (KeyError, TypeError, ValueError):
            continue
        if group not in groups or rule.get("name") != name:
            continue
        channels = getattr(evaluation, group)
        channel = channels.get(name)
        if channel is None:
            continue
        raw_value = float(channel.value)
        assessment = _policy_vector_channel_assessment(channel, group, source)
        source_is_selected = (
            assessment.rule_spec == expected_rule_spec
            and objective_value_matches_rule(
                ObjectiveValue(
                    name=name,
                    raw_value=raw_value,
                    direction=direction,
                    weight=float(channel.weight),
                    is_satisfied=bool(channel.satisfied is not False),
                    threshold=channel.threshold,
                    score_status=assessment.status,
                    score_assessment=assessment,
                ),
                source,
                expected_name=name,
                expected_direction=direction,
                expected_rule_spec=expected_rule_spec,
            )
        )
        if infeasibility_penalty > 0.0:
            if direction is OptimizationDirection.MAXIMIZE:
                raw_value -= infeasibility_penalty
            else:
                raw_value += infeasibility_penalty
            source_is_selected = False
        values.append(
            ObjectiveValue(
                name=name,
                raw_value=raw_value,
                direction=direction,
                weight=float(channel.weight),
                is_satisfied=bool(channel.satisfied is not False),
                threshold=channel.threshold,
                score_status=(
                    ObjectiveScoreStatus.AVAILABLE
                    if source_is_selected
                    else ObjectiveScoreStatus.NOT_ESTABLISHED
                ),
                score_assessment=(
                    assessment
                    if source_is_selected
                    else _unestablished_score_assessment(
                        "selected_policy_objective_rule_not_reconciled"
                    )
                ),
            )
        )
    return values


def _constraint_penalty(
    evaluation: PolicyEvaluationVector,
    spec: OptimizerObjectiveSpec,
) -> float:
    penalty = 0.0
    for name, extractor in spec.constraint_extractors.items():
        channel = evaluation.hard_constraints.get(name)
        if channel is None:
            penalty += 25.0
            continue
        raw_value = abs(float(extractor(evaluation)))
        if channel.status is ConstraintStatus.VIOLATED:
            penalty += 100.0 + raw_value
        elif channel.status is ConstraintStatus.NEAR_BINDING:
            penalty += 10.0 + (0.1 * raw_value)
    if not evaluation.feasible:
        penalty += 250.0 + (25.0 * float(len(evaluation.blocking_reasons)))
    return penalty


def _to_search_direction(channel: Any) -> OptimizationDirection:
    if channel is not None and channel.direction is ObjectiveDirection.MINIMIZE:
        return OptimizationDirection.MINIMIZE
    return OptimizationDirection.MAXIMIZE


def _policy_rank_key(
    evaluation: PolicyEvaluationVector,
    source_results: dict[str, Any] | None = None,
) -> tuple[Any, ...] | None:
    objectives = evaluation.frontier_objectives("global_feasible", source_results)
    if not {"policy_value", "employment"}.issubset(objectives):
        return None
    return (
        1 if evaluation.feasible else 0,
        float(objectives["policy_value"]),
        float(objectives["employment"]),
        -float(len(evaluation.blocking_reasons)),
    )


def _diagnostic_policy_score(
    evaluation: PolicyEvaluationVector,
    source_results: dict[str, Any] | None = None,
) -> float | None:
    score, status = evaluation.legacy_scalar_proxy_for_search(source_results)
    return score if status is ObjectiveScoreStatus.AVAILABLE else None


def _history_record(iteration: SearchIteration) -> dict[str, Any]:
    """Expose only source-reconciled objective scores to stopping criteria."""
    record = {
        "iteration": iteration.iteration,
        "score_status": iteration.score_status.value,
        "is_promising": iteration.is_promising,
        "stage_a_passed": iteration.stage_a_passed,
    }
    policy_evaluation = iteration.policy_evaluation
    stage_b_result = iteration.stage_b_result
    source_results = (
        stage_b_result.get("simulation_results") if isinstance(stage_b_result, dict) else None
    )
    if (
        iteration.score_status is ObjectiveScoreStatus.AVAILABLE
        and policy_evaluation is not None
        and iteration.score_assessment is not None
        and iteration.score_assessment == policy_evaluation.score_assessment
        and policy_evaluation.score_assessment_matches_channels(
            source_results if isinstance(source_results, dict) else None
        )
    ):
        record["objective_value"] = iteration.score_assessment.value
    return record


def _reevaluate_candidate_only_transfer_seeds(
    evaluations: list[Evaluation],
    *,
    spec: ParameterSearchSpec,
    objective_spec: OptimizerObjectiveSpec,
    codec: PolicyParameterCodec,
    context: dict[str, Any],
    stage_a_evaluator: Callable[[dict[str, Any], dict[str, Any]], tuple[float, bool]],
    stage_b_evaluator: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]],
    constraint_critic: ConstraintCritic,
    source_store: Any | None = None,
    problem_frame_capacity: ProblemFrameCapacity | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any], int, int]:
    """Turn exact-space V5 rows into policy candidates, never into policy scores."""
    from polisyos.scientist.methods.autotune.models import BayesianSourceProfile

    accepted: list[dict[str, Any]] = []
    report: dict[str, Any] = {
        "requested_count": len(evaluations),
        "considered_count": 0,
        "accepted_count": 0,
        "rejected_by_reason": {},
        "source_reported_profile_kind_counts": {},
        "accepted_sources": [],
        "generic_source_objectives_used": False,
        "generic_source_scalar_used_as_policy_objective": False,
        "source_scalar_may_order_candidate_proposals": True,
        "candidate_policy_stage_b_recomputed": True,
        "candidate_policy_constraint_critic_applied": True,
        "source_profile_attestation": "producer_reported_not_independently_recomputed",
    }
    stage_a_count = 0
    stage_b_count = 0

    def reject(reason: str) -> None:
        reasons = report["rejected_by_reason"]
        reasons[reason] = int(reasons.get(reason, 0)) + 1

    expected_space = spec.search_space.sobol_space_fingerprint()
    selected_directions = {
        name: direction
        for name, direction in zip(
            objective_spec.objective_names, objective_spec.directions, strict=True
        )
    }
    for evaluation in evaluations:
        report["considered_count"] += 1
        if not _evaluation_matches_selected_objectives(
            evaluation,
            objective_names=objective_spec.objective_names,
            objective_directions=selected_directions,
            objective_rule_specs=objective_spec.objective_rule_specs,
        ):
            reject("source_selected_objective_basis_not_reconciled")
            continue
        source_metadata = evaluation.metadata
        history_payload = source_metadata.get("candidate_only_transfer_source_history_ref")
        binding_payload = source_metadata.get("candidate_only_transfer_source_binding")
        index_payload = source_metadata.get("candidate_only_transfer_index_ref")
        try:
            history_ref = ArtifactRef.model_validate(history_payload)
            index_ref = ArtifactRef.model_validate(index_payload)
            if not isinstance(binding_payload, dict):
                raise TypeError("source binding must be an object")
            source_binding = RunFingerprint.model_validate({**binding_payload, "embedding": []})
        except (TypeError, ValueError):
            reject("source_history_or_index_ref_invalid")
            continue
        if (history_ref.kind, history_ref.media_type) != (
            "search.transfer.history",
            "application/json",
        ) or (index_ref.kind, index_ref.media_type) != (
            "vector_memory.bundle",
            "application/json",
        ):
            reject("source_history_or_index_ref_kind_mismatch")
            continue
        profile_payload = source_metadata.get("warm_start_compatibility")
        try:
            profile = BayesianSourceProfile.model_validate(profile_payload)
        except (TypeError, ValueError):
            reject("source_profile_missing_or_invalid")
            continue
        profile_kinds = report["source_reported_profile_kind_counts"]
        profile_kinds[profile.profile_kind] = int(profile_kinds.get(profile.profile_kind, 0)) + 1
        if source_binding.history_ref != history_ref or source_binding.run_id != str(
            source_metadata.get("source_run_id") or ""
        ):
            reject("source_index_binding_history_mismatch")
            continue
        expected_directions = {
            name: direction.value for name, direction in selected_directions.items()
        }
        if (
            source_binding.objective_names != objective_spec.objective_names
            or source_binding.objective_directions != expected_directions
            or source_binding.objective_rule_specs != objective_spec.objective_rule_specs
        ):
            reject("source_selected_objective_binding_mismatch")
            continue
        if (
            profile.search_space_fingerprint != expected_space
            or profile.search_space_fingerprint != source_binding.space_hash
        ):
            reject("source_profile_search_space_mismatch")
            continue
        params = evaluation.params
        invalid_params = _candidate_only_parameter_error(params, spec.search_space)
        if invalid_params is not None:
            reject(invalid_params)
            continue
        try:
            candidate_payload = codec.decode(
                dict(params),
                template=spec.candidate.as_search_payload(),
            )
            candidate_payload.pop("candidate_hash", None)
            policy_candidate = PolicyCandidateSchema.model_validate(
                candidate_payload, context=_frame_validation_context(problem_frame_capacity)
            )
        except (TypeError, ValueError):
            reject("source_parameters_do_not_form_policy_candidate")
            continue
        candidate_context = CandidateStrategyContext(
            producer="policy_design",
            subject=policy_candidate.model_dump(mode="json", exclude_none=True),
            policy_schema=True,
            policy_transport=True,
        )
        candidate_payload = strategy_candidate_payload(candidate_context)
        proposal = CandidateProposal(
            candidate_id=policy_candidate.candidate_id,
            payload=candidate_payload,
            strategy_context=candidate_context,
        )
        candidate_hash = policy_candidate_hash(proposal)
        critique = constraint_critic.evaluate(ConstraintCriticInput(candidate=policy_candidate))
        stage_a_count += 1
        if not critique.passed:
            reject("policy_constraint_critic_rejected")
            continue
        stage_a_result = invoke_candidate_evaluator(
            stage_a_evaluator,
            copy.deepcopy(candidate_payload),
            _proposal_context(context, candidate_payload),
            proposal,
        )
        if isinstance(stage_a_result, EvaluationBundle):
            stage_a_passed = stage_a_result.stage_a_passed
            stage_a_ticket = funnel_prior_ticket_id(
                stage_a_evaluator, stage_b_evaluator, stage_a_result
            )
        else:
            _, stage_a_passed = stage_a_result
            stage_a_ticket = None
        if not stage_a_passed:
            reject("policy_stage_a_rejected")
            continue
        stage_b_count += 1
        transfer_record = {
            "source_run_id": str(source_metadata.get("source_run_id") or ""),
            "source_candidate_id": evaluation.candidate_id,
            "source_history_ref": history_ref.model_dump(mode="json"),
            "source_index_ref": index_ref.model_dump(mode="json"),
            "source_run_binding": binding_payload,
            "source_profile": profile.model_dump(mode="json", exclude_none=True),
            "source_profile_attestation": "producer_reported_not_independently_recomputed",
            "source_profile_kind": profile.profile_kind,
            "source_proposal_source": profile.proposal_source,
            "source_warm_start_eligible": profile.warm_start_eligible,
            "candidate_hash": candidate_hash,
            "generic_source_objectives_used": False,
            "generic_source_scalar_used_as_policy_objective": False,
            "evaluation_basis": "current_policy_constraint_critic_and_stage_b",
            "source_scalar_may_order_candidate_proposals": True,
        }
        stage_context = {
            **_proposal_context(context, candidate_payload),
            "candidate_only_transfer": transfer_record,
        }
        stage_b_result = invoke_candidate_evaluator(
            stage_b_evaluator,
            copy.deepcopy(candidate_payload),
            stage_context,
            proposal,
            prior_ticket_id=stage_a_ticket,
        )
        if not isinstance(stage_b_result, dict) or stage_b_result.get("status") != "ok":
            reject("policy_stage_b_did_not_complete")
            continue
        policy_evaluation = _coerce_policy_evaluation(stage_b_result)
        if (
            policy_evaluation is None
            or policy_evaluation.metadata.get("candidate_hash") != candidate_hash
        ):
            reject("policy_stage_b_vector_not_bound_to_candidate")
            continue
        candidate_ref = _optional_artifact_ref(stage_b_result.get("candidate_ref"))
        evaluation_ref = _optional_artifact_ref(stage_b_result.get("policy_evaluation_ref"))
        if not verify_policy_evaluation_source(
            source_store, proposal, policy_evaluation, candidate_ref, evaluation_ref
        ):
            reject("policy_stage_b_source_unverified")
            continue
        current_stage_b_result = {
            **stage_b_result,
            "policy_evaluation": policy_evaluation.model_dump(mode="json"),
            "candidate_only_transfer": transfer_record,
        }
        accepted.append(
            {
                "candidate": candidate_payload,
                "candidate_proposal": proposal.model_dump(mode="json"),
                "current_policy_reevaluation": True,
                "candidate_ref": candidate_ref.model_dump(mode="json") if candidate_ref else None,
                "evaluation_ref": evaluation_ref.model_dump(mode="json")
                if evaluation_ref
                else None,
                "stage_b_result": current_stage_b_result,
                "objective_value": _diagnostic_policy_score(
                    policy_evaluation,
                    stage_b_result.get("simulation_results")
                    if isinstance(stage_b_result.get("simulation_results"), dict)
                    else None,
                ),
                "is_promising": policy_evaluation.feasible,
            }
        )
        report["accepted_sources"].append(
            {
                "source_run_id": transfer_record["source_run_id"],
                "source_candidate_id": evaluation.candidate_id,
                "source_history_ref": transfer_record["source_history_ref"],
                "source_profile_kind": profile.profile_kind,
                "source_warm_start_eligible": profile.warm_start_eligible,
                "candidate_hash": candidate_hash,
            }
        )
    report["accepted_count"] = len(accepted)
    report["policy_stage_a_evaluations"] = stage_a_count
    report["policy_stage_b_evaluations"] = stage_b_count
    return accepted, report, stage_a_count, stage_b_count


def _candidate_only_parameter_error(
    params: dict[str, Any],
    search_space: SearchSpace,
) -> str | None:
    """Reject incomplete, clipped, or type-coerced transferred parameters."""
    if set(params) != {bound.name for bound in search_space.bounds}:
        return "source_parameter_set_mismatch"
    for bound in search_space.bounds:
        value = params[bound.name]
        if bound.dtype is ParameterType.CATEGORICAL:
            if bound.categories is None or value not in bound.categories:
                return "source_parameter_category_mismatch"
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return "source_parameter_type_mismatch"
        numeric = float(value)
        if not math.isfinite(numeric):
            return "source_parameter_non_finite"
        if numeric < bound.lower or numeric > bound.upper:
            return "source_parameter_out_of_bounds"
        if bound.dtype is ParameterType.INTEGER and not numeric.is_integer():
            return "source_parameter_integer_mismatch"
    return None


def _always_pass_stage_a(candidate: dict[str, Any], context: dict[str, Any]) -> tuple[float, bool]:
    del candidate, context
    return 0.0, True


def _check_quantity_unit(value: Any, exemplar: Any) -> None:
    if isinstance(exemplar, MoneyValue):
        matches = (value.currency, value.nominal_year) == (exemplar.currency, exemplar.nominal_year)
    elif isinstance(exemplar, CountValue):
        matches = value.label == exemplar.label
    elif isinstance(exemplar, DurationValue):
        matches = value.unit == exemplar.unit
    else:
        # Both rate bases have an explicit, lossless conversion to a ratio.
        matches = True
    if not matches:
        raise ValueError("policy_search_quantity_unit_mismatch")


def _search_decimal(value: Any) -> Decimal:
    if isinstance(value, bool):
        raise ValueError("policy_search_numeric_value_required")
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("policy_search_numeric_value_required") from exc
    if not number.is_finite():
        raise ValueError("policy_search_finite_value_required")
    return number


def _scale_percent(value: Decimal, places: int) -> Decimal:
    # Shifting the exponent doesn't round long decimal coefficients to the
    # ambient precision before the search representation is checked.
    sign, digits, exponent = value.as_tuple()
    if not isinstance(exponent, int):
        raise ValueError("policy_search_finite_value_required")
    return Decimal((sign, digits, exponent + places))


def _continuous_search_value(value: Decimal) -> float:
    numeric = float(value)
    if not math.isfinite(numeric) or Decimal(str(numeric)) != value:
        raise ValueError("policy_search_decimal_precision_loss")
    return numeric


def _normalize_value_like(value: Any) -> float | int:
    if value is None:
        raise ValueError("policy_search_numeric_value_required")
    if isinstance(value, bool):
        raise ValueError("policy_search_boolean_requires_categorical")
    if isinstance(value, int):
        return value
    if isinstance(value, Decimal):
        return _continuous_search_value(value)
    if isinstance(value, MoneyValue):
        return _continuous_search_value(value.amount)
    if isinstance(value, RateValue):
        ratio = _scale_percent(value.value, -2) if value.base == "percent" else value.value
        return _continuous_search_value(ratio)
    if isinstance(value, (CountValue, DurationValue)):
        return value.value
    return _continuous_search_value(_search_decimal(value))


def _restore_value_like(value: Any, exemplar: Any) -> Any:
    if isinstance(exemplar, bool):
        raise ValueError("policy_search_boolean_requires_categorical")
    if exemplar is None:
        return value
    if isinstance(exemplar, Decimal):
        return _search_decimal(value)
    if isinstance(exemplar, (CountValue, DurationValue)) or type(exemplar) is int:
        if isinstance(value, bool):
            raise ValueError("policy_search_integer_required")
        numeric = _search_decimal(value)
        if numeric != numeric.to_integral_value():
            raise ValueError("policy_search_integer_required")
        integer = int(numeric)
        if isinstance(exemplar, CountValue):
            return CountValue(value=integer, label=exemplar.label)
        if isinstance(exemplar, DurationValue):
            return DurationValue(value=integer, unit=exemplar.unit)
        return integer
    if isinstance(exemplar, float):
        return _continuous_search_value(_search_decimal(value))
    if isinstance(exemplar, MoneyValue):
        return MoneyValue(
            amount=_search_decimal(value),
            currency=exemplar.currency,
            nominal_year=exemplar.nominal_year,
        )
    if isinstance(exemplar, RateValue):
        numeric = _search_decimal(value)
        return RateValue(
            value=_scale_percent(numeric, 2) if exemplar.base == "percent" else numeric,
            base=exemplar.base,
        )
    return value


def _parameter_type(value: Any) -> ParameterType:
    if isinstance(value, (int, CountValue, DurationValue)) and not isinstance(value, bool):
        return ParameterType.INTEGER
    return ParameterType.CONTINUOUS


def _derive_bounds(
    default: float | int,
    lower: float | int | None,
    upper: float | int | None,
) -> tuple[float, float]:
    if lower is not None and upper is not None:
        return float(lower), float(upper)
    base = float(default)
    if base == 0.0:
        return (
            float(lower if lower is not None else -1.0),
            float(upper if upper is not None else 1.0),
        )
    span = abs(base) * 0.2
    derived_lower = float(lower if lower is not None else base - span)
    derived_upper = float(upper if upper is not None else base + span)
    if derived_lower == derived_upper:
        derived_upper = derived_lower + 1.0
    if derived_lower > derived_upper:
        derived_lower, derived_upper = derived_upper, derived_lower
    return derived_lower, derived_upper


def _observed_lex_bound(value: float | int | None) -> float | int | None:
    # Retain the old float projection when converting an integer is lossless
    # throughout its range. Larger exact integers must keep their ordering.
    if value is None or (type(value) is int and value.bit_length() > 53):
        return value
    return float(value)


def derive_phase2_parameter_bounds(
    *,
    workspace_id: str,
    invocation_id: str,
    default: float | int,
    lower: float | int | None,
    upper: float | int | None,
) -> Phase2ParameterBoundsResult:
    """Return the GY Phase-2 fail-closed bounds gate result for real search paths."""

    del default
    failed: list[dict[str, Any]] = []
    lower_value = _observed_lex_bound(lower)
    upper_value = _observed_lex_bound(upper)
    if lower_value is None:
        failed.append(_phase2_failed_bound("lower_bound", "bounds.lower"))
    elif isinstance(lower_value, float) and not math.isfinite(lower_value):
        failed.append(_phase2_failed_bound("lower_bound", "bounds.lower", "non_finite_bound"))
    if upper_value is None:
        failed.append(_phase2_failed_bound("upper_bound", "bounds.upper"))
    elif isinstance(upper_value, float) and not math.isfinite(upper_value):
        failed.append(_phase2_failed_bound("upper_bound", "bounds.upper", "non_finite_bound"))
    if lower_value is not None and upper_value is not None and lower_value > upper_value:
        failed.append(
            {
                "predicate_id": "phase2.lex_bounds.ordered",
                "input_path": "bounds",
                "reason": "lower_bound_exceeds_upper_bound",
                "severity": "hard",
            }
        )
    applicability = Phase2BoundsApplicability(
        result_id="applicability-lex-bounds",
        invocation_id=invocation_id,
        status="repair_required" if failed else "applicable",
        checked_preconditions=[
            {
                "predicate_id": "phase2.lex_bounds.present",
                "status": "failed" if failed else "passed",
                "lower_observed": lower_value,
                "upper_observed": upper_value,
                "rule_version": "policyos.gy.phase2.spine_repair.v1",
            }
        ],
        failed_preconditions=failed,
        repair_options=[
            {
                "operation_class": "REFINE",
                "reason": "Provide finite lower and upper bounds for lex search.",
            }
        ]
        if failed
        else [],
    )
    blocker = None
    if failed:
        first = failed[0]
        blocker = Phase2BoundsBlocker(
            blocker_id=f"blocker-{_slug(str(first['reason']))}",
            workspace_id=workspace_id,
            blocked_port=str(first.get("input_path") or "bounds"),
            missing_input=str(first.get("missing_input") or first.get("reason")),
            reason="Lex search bounds are missing or invalid; no default zero may be used.",
            frontier_snapshot_ref="frontier-lex-bounds",
            applicability_result_ref=applicability.result_id,
            repair_options=applicability.repair_options,
        )
    return Phase2ParameterBoundsResult(
        applicability=applicability,
        blocker=blocker,
        frontier_payload={
            "rule_version": "policyos.gy.phase2.spine_repair.v1",
            "bounded_frontier": not failed,
            "bounds": {"lower": lower_value, "upper": upper_value},
            "frontier_provenance": {
                "source": "scientist.policy_design.search",
                "exhaustive": False,
                "authority_disposition": "frontier_only_not_producer_evidence",
            },
        },
    )


def _phase2_failed_bound(
    missing_input: str,
    input_path: str,
    reason: str = "missing_bound",
) -> dict[str, Any]:
    return {
        "predicate_id": f"phase2.lex_bounds.{_slug(missing_input)}",
        "input_path": input_path,
        "missing_input": missing_input,
        "reason": reason,
        "severity": "hard",
    }


def _slug(value: str) -> str:
    normalized = "".join(char.lower() if char.isalnum() else "-" for char in value)
    compact = "-".join(part for part in normalized.split("-") if part)
    return compact or "item"


def _score_narrative_variant(brief: Any, compliance: Any) -> float:
    base = 1.0 if getattr(compliance, "passed", False) else 0.0
    action_score = min(len(getattr(brief, "recommended_actions", [])), 3) / 10.0
    tradeoff_score = min(len(getattr(brief, "tradeoffs", [])), 4) / 10.0
    summary_length = len(str(getattr(brief, "executive_summary", "")))
    readability_bonus = 0.1 if 80 <= summary_length <= 400 else 0.0
    return base + action_score + tradeoff_score + readability_bonus


__all__ = [
    "HierarchicalSearchConfig",
    "HierarchicalSearchCoordinator",
    "HierarchicalSearchResult",
    "HierarchicalSearchState",
    "NarrativeVariant",
    "ParameterSearchSpec",
    "PolicyParameterCodec",
    "PolicySearchLevel",
    "StructureCandidate",
    "derive_phase2_parameter_bounds",
]
