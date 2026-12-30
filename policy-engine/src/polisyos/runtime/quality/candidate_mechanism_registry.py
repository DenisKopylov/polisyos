"""Produce bounded N4 mechanism alternatives and reopen them for native N6 search."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation
from itertools import product
from typing import TYPE_CHECKING, ClassVar, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, model_validator

from polisyos.core import artifacts, canon
from polisyos.core.registry import load_registry_bundle_content
from polisyos.foundry import validate_mechanism_params
from polisyos.ir.governance import (
    ORDERED_POLICY_SPEC_SCHEMA_VERSION,
    ParameterSpec,
    PolicySpec,
    ProblemFrame,
)
from polisyos.ir.trinity import ModelSpec, load_trinity_bundle_artifact
from polisyos.pdc import gy_content_hash
from polisyos.runtime.quality.design_generation import (
    N4CandidateProposalSource,
    _candidate_direct_params,
    generate_design_candidate_proposal_under_a,
)
from polisyos.runtime.quality.generation_source import (
    N4_CANDIDATE_PROPOSAL_KIND,
    GenerationSourceRepository,
)
from polisyos.runtime.quality.problem_framing import FRAMING_CONTEXT_KEY, ProblemFramingRepository
from polisyos.runtime.quality.program_composition import (
    PROGRAM_COMPOSITION_HINT,
    candidate_program_review,
)
from polisyos.runtime.quality.program_review_source import read_framed_program_selection
from polisyos.runtime.quality.temporal_policy_baseline import read_temporal_policy_baseline
from polisyos.runtime.quality.world_model_record import (
    load_world_model_record,
    world_model_artifact_views,
)
from polisyos.scientist.policy_design import PolicySlice

if TYPE_CHECKING:
    from polisyos.ir.governance import InterventionSpec
    from polisyos.ir.kernel import MechanismTypeRegistry, ParamValue
    from polisyos.pdc import WorldModelRecord
    from polisyos.runtime.quality.design_problem import DesignProblem
    from polisyos.scientist.policy_design import CurrentPolicyTrust

_KIND = "runtime.quality.candidate_mechanism_registry"
_LEGACY_RULE = "n4.bounded_mechanism_identity.v2"
_RULE = "n4.bounded_mechanism_identity.v3"
_PRODUCER = artifacts.ProducerInfo(component=__name__, version=_RULE)
_CANON = canon.CanonSpec(forbid_floats=False)
_MAX_PARAMETER_COMBINATIONS = 4_096
_MAX_REGISTRY_CANDIDATES = 20_000
_SLOT_FIELDS = ("target_world_slot", "world_slot", "slot", "target_slot", "state_variable")
_METRIC_FIELDS = ("metric_id", "outcome_metric_id", "expected_metric_id", "outcome_metric")
type _Origin = Literal["grammar", "model", "composition"]
type _Derivation = Literal["authored", "bounded_parameter", "model_proposal", "composition"]
type _ProviderState = Literal["disabled", "produced", "limited"]
type _RuleVersion = Literal["n4.bounded_mechanism_identity.v2", "n4.bounded_mechanism_identity.v3"]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class CandidateMechanismRegistryRequest(_Model):
    """Select the framed question, temporal baseline and native grammar policies."""

    selection_ref: artifacts.ArtifactRef
    tenant_id: str = Field(min_length=1)
    cell_id: str = Field(min_length=1)
    job_id: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    baseline_ref: artifacts.ArtifactRef
    grammar_refs: tuple[artifacts.ArtifactRef, ...] = Field(min_length=1, max_length=100)
    model_id: str | None = Field(default=None, min_length=1)
    composition_depth: int = Field(default=1, ge=1, le=3)
    program_selection_ref: artifacts.ArtifactRef | None = Field(
        default=None, exclude_if=lambda v: v is None
    )

    # All explicit choices of one review in authored order. Singular sources
    # retain the original receipt and execution identities.
    program_selection_refs: tuple[artifacts.ArtifactRef, ...] = Field(
        default=(), max_length=100, exclude_if=lambda refs: not refs
    )

    @model_validator(mode="after")
    def _selected_sources(self) -> Self:
        refs = (self.selection_ref, self.baseline_ref, *self.grammar_refs)
        if self.program_selection_ref is not None or self.program_selection_refs:
            refs = (*refs, *self.selected_sources())
            if (
                (self.program_selection_ref is not None and self.program_selection_refs)
                or self.model_id is not None
                or self.composition_depth != 1
            ):
                raise ValueError("candidate_registry_selected_program_scope_conflict")
        identities = tuple(artifacts.artifact_ref_identity_key(ref) for ref in refs)
        if len(set(identities)) != len(identities) or any(
            ref.manifest_profile_sha256 is None for ref in refs
        ):
            raise ValueError("candidate_registry_exact_distinct_sources_required")
        if len(self.program_selection_refs) == 1:
            raise ValueError("candidate_registry_program_menu_mismatch")
        return self

    def selected_sources(self) -> tuple[artifacts.ArtifactRef, ...]:
        """Return only explicitly supplied whole-program choices."""
        return (
            (self.program_selection_ref,)
            if self.program_selection_ref is not None
            else self.program_selection_refs
        )


def _registry_schema(request: CandidateMechanismRegistryRequest, rule_version: _RuleVersion) -> str:
    if request.selected_sources():
        if rule_version != _RULE:
            raise ValueError("candidate_registry_selected_program_legacy_rule")
        return "1.4" if request.program_selection_refs else "1.3"
    return "1.1" if rule_version == _LEGACY_RULE else "1.2"


class CandidateMechanismAction(_Model):
    """Expose the typed direct action and the coordinates used to compare it."""

    operator: str
    target_slot: str
    reads_slots: tuple[str, ...]
    writes_slots: tuple[str, ...]
    target: JsonValue
    direct_change: dict[str, JsonValue]
    parameter_units: dict[str, str | None]
    schedule: dict[str, JsonValue]
    priority: int | None
    execution_prerequisites: tuple[int, ...]
    target_population_type: str | None
    target_sector_ids: tuple[str, ...]
    target_region_ids: tuple[str, ...]
    lex_provision_ref: str | None
    identification_mode: str | None
    strategic_response_expected: bool
    transmission_channels: tuple[JsonValue, ...]


class CandidateMechanism(_Model):
    """One semantically distinct program eligible for candidate compilation."""

    candidate_id: str
    mechanism_key: str
    policy: PolicySpec
    actions: tuple[CandidateMechanismAction, ...]
    source_ref: artifacts.ArtifactRef
    source_refs: tuple[artifacts.ArtifactRef, ...] = ()
    source_policy_ids: tuple[str, ...] = ()
    origin: _Origin
    derivation: _Derivation
    goal_metrics: tuple[str, ...]
    status: Literal["candidate_unverified"] = "candidate_unverified"
    program_selection_ref: artifacts.ArtifactRef | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    # Candidate grammar association only. No N4 execution or effect is attested.
    selected_lever_interventions: dict[str, str] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )


class CandidateMechanismExclusion(_Model):
    """Keep excluded alternatives, exact ancestry and the semantic discriminator."""

    policy_id: str
    intervention_ids: tuple[str, ...]
    source_ref: artifacts.ArtifactRef
    source_refs: tuple[artifacts.ArtifactRef, ...] = ()
    origin: _Origin
    derivation: _Derivation
    reason_code: str
    equivalent_candidate_id: str | None = None


class CandidateProviderObservation(_Model):
    """Report the actual model source and the bounds accepted by this registry."""

    state: _ProviderState
    source_ref: artifacts.ArtifactRef | None = None
    model_id: str | None = None
    reason_code: str | None = None
    observed_calls: int = 0
    successful_calls: int = 0
    generation_context_hash: str


class _CandidateMechanismReceipt(_Model):
    ARTIFACT_KIND: ClassVar[str] = _KIND
    ARTIFACT_MEDIA_TYPE: ClassVar[str] = "application/json"
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = "policyos.runtime.quality.candidate_mechanism_registry"
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.4"
    ARTIFACT_SCHEMA_VERSIONS: ClassVar[tuple[str, ...]] = ("1.1", "1.2", "1.3", "1.4")

    schema_version: Literal["1.1", "1.2", "1.3", "1.4"] = "1.2"
    rule_version: _RuleVersion = _RULE
    authority_purpose: Literal["candidate_search_only"] = "candidate_search_only"
    coverage: Literal["selected_grammar_and_observed_proposals_only"] = (
        "selected_grammar_and_observed_proposals_only"
    )
    grammar_expansion: Literal["authored_and_all_bounded_coordinate_combinations"] = (
        "authored_and_all_bounded_coordinate_combinations"
    )
    request: CandidateMechanismRegistryRequest
    baseline_scope: PolicySlice
    baseline_knowledge_cutoff: AwareDatetime
    measurement_version: str
    provider: CandidateProviderObservation
    candidates: tuple[CandidateMechanism, ...]
    excluded: tuple[CandidateMechanismExclusion, ...]
    execution_key: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    candidate_set_digest: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    candidate_count: int = Field(ge=0)

    @model_validator(mode="after")
    def _complete_candidate_set(self) -> Self:
        keys = tuple(candidate.mechanism_key for candidate in self.candidates)
        ids = tuple(candidate.candidate_id for candidate in self.candidates)
        expected_schema = _registry_schema(self.request, self.rule_version)
        if self.schema_version != expected_schema:
            raise ValueError("candidate_registry_rule_schema_version_mismatch")
        if (
            self.candidate_count != len(self.candidates)
            or keys != tuple(sorted(keys))
            or len(keys) != len(set(keys))
            or len(ids) != len(set(ids))
            or self.candidate_set_digest
            != _candidate_set_digest(self.candidates, self.excluded, self.provider)
        ):
            raise ValueError("candidate_registry_denominator_binding_mismatch")
        return self


class ExploratoryProgramProjection(_Model):
    """Identify ungrouped N4 actions without claiming they were authored alternatives."""

    source_ref: artifacts.ArtifactRef
    policy_id: str
    intervention_ids: tuple[str, ...] = Field(min_length=2)
    relation_status: Literal["not_established"] = "not_established"
    use: Literal["exploratory_atoms_only"] = "exploratory_atoms_only"


class CandidateMechanismRegistryRead(_CandidateMechanismReceipt):
    """The N6 input set, with a selected CAS reference for downstream work."""

    registry_ref: artifacts.ArtifactRef
    # Derived from the retained provider proposal, including excluded members.
    # Historical receipts have the same selected source edge and can be reopened.
    model_projection: ExploratoryProgramProjection | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class CandidateMechanismRegistryPage(_Model):
    """One read-only page bound to the exact complete candidate registry."""

    registry_ref: artifacts.ArtifactRef
    model_projection: ExploratoryProgramProjection | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    execution_key: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    candidate_set_digest: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    candidate_count: int = Field(ge=0)
    offset: int = Field(ge=0)
    page_size: int = Field(ge=1, le=256)
    next_offset: int | None = Field(default=None, ge=0)
    candidates: tuple[CandidateMechanism, ...]

    @model_validator(mode="after")
    def _page_boundary(self) -> Self:
        expected_next = self.offset + len(self.candidates)
        if (
            self.offset > self.candidate_count
            or len(self.candidates) > self.page_size
            or expected_next > self.candidate_count
            or self.next_offset != (expected_next if expected_next < self.candidate_count else None)
        ):
            raise ValueError("candidate_registry_page_boundary_mismatch")
        return self


def _hash(value: object) -> str:
    return canon.content_hash(canon.to_canonical_bytes(value, _CANON), prefix=True)


def _candidate_set_digest(
    candidates: tuple[CandidateMechanism, ...],
    excluded: tuple[CandidateMechanismExclusion, ...],
    provider: CandidateProviderObservation,
) -> str:
    """Bind the complete stable denominator, including rejected alternatives."""
    excluded_rows = [
        {
            "policy_id": row.policy_id,
            "intervention_ids": row.intervention_ids,
            "source_refs": sorted(
                artifacts.artifact_ref_identity_key(ref)
                for ref in (row.source_refs or (row.source_ref,))
            ),
            "origin": row.origin,
            "derivation": row.derivation,
            "reason_code": row.reason_code,
            "equivalent_candidate_id": row.equivalent_candidate_id,
        }
        for row in excluded
    ]
    excluded_rows.sort(key=_hash)
    payload: dict[str, object] = {
        "candidate_mechanism_keys": sorted(row.mechanism_key for row in candidates),
        "excluded": excluded_rows,
        "provider": provider.model_dump(mode="json"),
    }
    # The semantic key deliberately omits provenance. Bind the authored
    # association separately, preserving the unselected 1.1/1.2 denominator.
    associations = {
        row.mechanism_key: row.selected_lever_interventions
        for row in candidates
        if row.selected_lever_interventions is not None
    }
    if associations:
        payload["selected_lever_interventions"] = associations
    selections = {
        row.mechanism_key: artifacts.artifact_ref_identity_key(row.program_selection_ref)
        for row in candidates
        if row.program_selection_ref is not None
    }
    if selections:
        payload["program_selections"] = selections
    return _hash(payload)


def _problem_goal_basis(problem: DesignProblem) -> dict[str, JsonValue]:
    """Project the exact selected goals, units and feasibility boundaries."""
    frame = ProblemFrame.model_validate(problem.to_ir_problem_frame())
    return {
        "objectives": sorted(
            (item.model_dump(mode="json") for item in frame.objectives),
            key=lambda item: str(item["objective_id"]),
        ),
        "kpis": sorted(
            (item.model_dump(mode="json") for item in frame.kpis),
            key=lambda item: str(item["kpi_id"]),
        ),
        "success_criteria": sorted(
            (item.model_dump(mode="json", exclude={"notes"}) for item in frame.success_criteria),
            key=lambda item: str(item["criterion_id"]),
        ),
        "hard_constraints": sorted(
            (item.model_dump(mode="json", exclude={"notes"}) for item in frame.hard_constraints),
            key=lambda item: str(item["constraint_id"]),
        ),
        "soft_constraints": sorted(
            (item.model_dump(mode="json", exclude={"notes"}) for item in frame.soft_constraints),
            key=lambda item: str(item["constraint_id"]),
        ),
        "normative_frame": (
            frame.normative_frame.model_dump(mode="json", exclude={"notes"})
            if frame.normative_frame is not None
            else None
        ),
    }


def _execution_key(
    request: CandidateMechanismRegistryRequest,
    problem: DesignProblem,
    world: WorldModelRecord,
    context: dict[str, JsonValue],
    mechanism_registry: MechanismTypeRegistry,
    *,
    rule_version: _RuleVersion = _RULE,
) -> str:
    """Bind candidate evaluation to its exact pre-compile world and question basis."""
    views = world_model_artifact_views(world)
    return _hash(
        {
            "rule_version": rule_version,
            "selection_ref": request.selection_ref.model_dump(mode="json"),
            **(
                {"program_selection_ref": request.program_selection_ref.model_dump(mode="json")}
                if request.program_selection_ref is not None
                else {}
            ),
            **(
                {
                    "program_selection_refs": [
                        ref.model_dump(mode="json") for ref in request.program_selection_refs
                    ]
                }
                if request.program_selection_refs
                else {}
            ),
            "baseline_ref": request.baseline_ref.model_dump(mode="json"),
            "baseline_scope": context["baseline_scope"],
            "baseline_knowledge_cutoff": context["baseline_knowledge_cutoff"],
            "measurement_version": context["measurement_version"],
            "jurisdiction_time": problem.jurisdiction_time.model_dump(mode="json"),
            "selected_problem_goals_and_constraints": _problem_goal_basis(problem),
            "candidate_lever_space": problem.candidate_lever_space.model_dump(mode="json"),
            "world_model_record": world.model_dump(mode="json"),
            "world_artifact_views": views.model_dump(mode="json"),
            "mechanism_registry": mechanism_registry.model_dump(mode="json"),
        }
    )


def _input_refs(
    request: CandidateMechanismRegistryRequest, provider_ref: artifacts.ArtifactRef | None
) -> list[artifacts.InputRef]:
    result = [
        artifacts.input_ref_from_artifact_ref(request.selection_ref, role="selected_frame"),
        artifacts.input_ref_from_artifact_ref(request.baseline_ref, role="temporal_baseline"),
        *(
            artifacts.input_ref_from_artifact_ref(ref, role=f"grammar.{index}")
            for index, ref in enumerate(request.grammar_refs)
        ),
    ]
    if request.program_selection_ref is not None:
        result.append(
            artifacts.input_ref_from_artifact_ref(
                request.program_selection_ref, role="program_selection"
            )
        )
    result.extend(
        artifacts.input_ref_from_artifact_ref(ref, role=f"program_selection.{index}")
        for index, ref in enumerate(request.program_selection_refs)
    )
    if provider_ref is not None:
        result.append(artifacts.input_ref_from_artifact_ref(provider_ref, role="provider_attempt"))
    return result


type _ProgramSelections = dict[tuple[str, ...], artifacts.ArtifactRef]


def _selected_programs(
    store: artifacts.FileSystemCAS,
    request: CandidateMechanismRegistryRequest,
    problem: DesignProblem,
) -> _ProgramSelections:
    refs = request.selected_sources()
    if not refs:
        if PROGRAM_COMPOSITION_HINT in problem.runtime_hints:
            raise ValueError("candidate_registry_program_selection_required")
        return {}
    choices = tuple(
        read_framed_program_selection(
            store,
            ref,
            problem=problem,
            job_id=request.job_id,
            run_id=request.run_id,
            tenant_id=request.tenant_id,
            cell_id=request.cell_id,
        )
        for ref in refs
    )
    members = tuple(item.choice.member_ids for item in choices)
    if request.program_selection_refs:
        review = candidate_program_review(problem)
        if (
            review is None
            or members != review.complete_options()
            or len(
                {artifacts.artifact_ref_identity_key(item.choice.review_ref) for item in choices}
            )
            != 1
            or any(
                len(identifiers) != len(choices)
                for identifiers in (
                    {item.job_id for item in choices},
                    {item.run_id for item in choices},
                    {item.core_run_id for item in choices},
                )
            )
        ):
            raise ValueError("candidate_registry_program_menu_mismatch")
    return dict(zip(members, refs, strict=True))


def _open_basis(
    store: artifacts.FileSystemCAS,
    request: CandidateMechanismRegistryRequest,
    trust: CurrentPolicyTrust,
) -> tuple[DesignProblem, WorldModelRecord, dict[str, JsonValue], _ProgramSelections]:
    problem, world, context, selections, _ = _open_basis_with_world_ref(store, request, trust)
    return problem, world, context, selections


def _open_basis_with_world_ref(
    store: artifacts.FileSystemCAS,
    request: CandidateMechanismRegistryRequest,
    trust: CurrentPolicyTrust,
) -> tuple[
    DesignProblem,
    WorldModelRecord,
    dict[str, JsonValue],
    _ProgramSelections,
    artifacts.ArtifactRef,
]:
    """Open the registry basis and retain the verified baseline's exact world view.

    Args:
        store: Artifact store that owns the registry inputs.
        request: Selected registry request.
        trust: Current-policy trust required to reopen its temporal baseline.

    Returns:
        tuple: Selected problem, verified world, admitted context, program selections, and the
            exact world reference carried by the verified baseline.
    """
    problem = ProblemFramingRepository(store).read_selected_problem(
        request.selection_ref,
        tenant_id=request.tenant_id,
        cell_id=request.cell_id,
        job_id=request.job_id,
        run_id=request.run_id,
    )
    selections = _selected_programs(store, request, problem)
    baseline = read_temporal_policy_baseline(store, request.baseline_ref, trust=trust)
    world = load_world_model_record(store, baseline.request.world_ref)
    view = problem.nl_provenance.source_context[FRAMING_CONTEXT_KEY]
    as_of = datetime.fromisoformat(problem.jurisdiction_time.as_of)
    populations = {
        value
        for entry in view["target_population"]
        for value in (entry["population_id"], entry["population_ref"])
        if value is not None
    }
    if (
        problem.jurisdiction_time.region != baseline.request.scope.district
        or baseline.request.scope.group not in populations
        or baseline.measurement_version != view["measurement_version"]
        or as_of.utcoffset() is None
        or baseline.request.known_at > as_of
    ):
        raise ValueError("candidate_registry_baseline_framing_scope_mismatch")
    # Only already admitted candidate-start coordinates go to the normal model organ.
    context: dict[str, JsonValue] = {
        "baseline_ref": request.baseline_ref.model_dump(mode="json"),
        "world_ref": baseline.request.world_ref.model_dump(mode="json"),
        "baseline_scope": baseline.request.scope.model_dump(mode="json"),
        "baseline_knowledge_cutoff": baseline.request.known_at.isoformat(),
        "measurement_version": baseline.measurement_version,
        "observed_completion_range": list(baseline.conditional_current_estimate.possible_completed),
    }
    if request.program_selection_ref is not None:
        context["selected_program_members"] = list(next(iter(selections)))
    if request.program_selection_refs:
        context["selected_program_options"] = [list(members) for members in selections]
    return problem, world, context, selections, baseline.request.world_ref


def _provider_observation(
    store: artifacts.FileSystemCAS,
    request: CandidateMechanismRegistryRequest,
    problem: DesignProblem,
    context_hash: str,
    ref: artifacts.ArtifactRef | None,
) -> tuple[CandidateProviderObservation, PolicySpec | None]:
    if request.model_id is None and ref is None:
        return CandidateProviderObservation(
            state="disabled",
            reason_code="model_not_requested",
            generation_context_hash=context_hash,
        ), None
    if request.model_id is None or ref is None or ref.manifest_profile_sha256 is None:
        raise ValueError("candidate_registry_model_provenance_missing")
    owner = GenerationSourceRepository(store)
    scope = {
        "job_id": request.job_id,
        "run_id": request.run_id,
        "tenant_id": request.tenant_id,
        "cell_id": request.cell_id,
    }
    if ref.kind == N4_CANDIDATE_PROPOSAL_KIND:
        artifact = owner.load_candidate_proposal_for_served_job(
            ref, **scope, raw_request=problem.nl_provenance.raw_request
        )
        proposal = artifact.proposal
        if (
            artifact.problem != problem
            or proposal.model_id != request.model_id
            or proposal.generation_context_hash != context_hash
        ):
            raise ValueError("candidate_registry_model_scope_mismatch")
        calls = proposal.llm_calls
        if not any(call.status == "success" for call in calls):
            raise ValueError("candidate_registry_observed_model_calls_missing")
        return CandidateProviderObservation(
            state="produced",
            source_ref=ref,
            model_id=proposal.model_id,
            generation_context_hash=context_hash,
            observed_calls=len(calls),
            successful_calls=sum(call.status == "success" for call in calls),
        ), proposal.trinity_bundle.policy_spec

    failure = owner.load(
        ref,
        run_id=request.run_id,
        expected_run_id=request.run_id,
        expected_job_id=request.job_id,
        expected_tenant_id=request.tenant_id,
        expected_cell_id=request.cell_id,
    )
    result = failure.generation_result
    if (
        failure.problem != problem
        or result.model_id != request.model_id
        or result.generation_context_hash != context_hash
        or result.status == "generated"
    ):
        raise ValueError("candidate_registry_model_failure_scope_mismatch")
    reason_code = (
        result.degraded_artifacts[0].reason if result.degraded_artifacts else str(result.status)
    )
    return CandidateProviderObservation(
        state="limited",
        source_ref=ref,
        model_id=result.model_id,
        generation_context_hash=context_hash,
        reason_code=reason_code,
        observed_calls=len(result.llm_calls),
        successful_calls=sum(call.status == "success" for call in result.llm_calls),
    ), None


def _model_programs(policy: PolicySpec) -> tuple[PolicySpec, ...]:
    if policy.temporal_constraints or policy.composition is not None or policy.mechanism_design:
        return (policy,)
    if any(action.execution_prerequisites for action in policy.interventions):
        return (policy,)
    priorities = {action.priority for action in policy.interventions if action.priority is not None}
    if policy.schema_version == ORDERED_POLICY_SPEC_SCHEMA_VERSION and len(priorities) > 1:
        return (policy,)
    # Missing grouping permits exploration of atoms only. It does not prove
    # that the author proposed independent alternatives.
    return tuple(
        policy.model_copy(
            update={
                "policy_id": action.intervention_id,
                "interventions": [action],
                "mechanism_bindings": [
                    binding.model_copy(update={"intervention_ids": [action.intervention_id]})
                    for binding in policy.mechanism_bindings
                    if action.intervention_id in binding.intervention_ids
                ],
                "parameters": [
                    parameter
                    for parameter in policy.parameters
                    if parameter.intervention_id == action.intervention_id
                ],
            }
        )
        for action in policy.interventions
    ) or (policy,)


def _selector(value: JsonValue) -> JsonValue:
    if not isinstance(value, dict):
        return value
    children = value.get("clauses")
    if value.get("kind") in {"all_of", "any_of"} and isinstance(children, list):
        return {**value, "clauses": sorted((_selector(child) for child in children), key=_hash)}
    return {key: _selector(item) if isinstance(item, dict) else item for key, item in value.items()}


def _direct_params(action: InterventionSpec) -> dict[str, ParamValue]:
    return {
        key: value
        for key, value in _candidate_direct_params(action).items()
        if key not in _METRIC_FIELDS
    }


def _parameter_path_parts(path: str) -> tuple[str, ...]:
    normalized = path.removeprefix("params.")
    return tuple(part for part in normalized.split(".") if part)


def _read_parameter_path(params: dict[str, ParamValue], path: str) -> tuple[bool, object]:
    value: object = params
    for part in _parameter_path_parts(path):
        if not isinstance(value, dict) or part not in value:
            return False, None
        value = value[part]
    return True, value


def _write_parameter_path(
    params: dict[str, ParamValue], path: str, value: str
) -> dict[str, ParamValue]:
    parts = _parameter_path_parts(path)
    if not parts:
        raise ValueError("candidate_parameter_path_empty")
    updated: dict[str, ParamValue] = dict(params)
    cursor = updated
    for part in parts[:-1]:
        child = cursor.get(part)
        if not isinstance(child, dict):
            raise ValueError("candidate_parameter_path_unresolved")
        copied = dict(child)
        cursor[part] = copied
        cursor = copied
    if parts[-1] not in cursor:
        raise ValueError("candidate_parameter_path_unresolved")
    cursor[parts[-1]] = value
    return updated


def _grammar_parameter_variants(
    policy: PolicySpec, *, combination_limit: int = _MAX_PARAMETER_COMBINATIONS
) -> tuple[PolicySpec, ...]:
    """Enumerate every bounded endpoint combination in the selected grammar seed."""
    actions = {action.intervention_id: action for action in policy.interventions if action.enabled}
    domains: list[tuple[ParameterSpec, tuple[Decimal, ...]]] = []
    seen_coordinates: set[tuple[str, str]] = set()
    for spec in sorted(
        policy.parameters, key=lambda item: (item.sensitivity_priority, item.param_id)
    ):
        action = actions.get(spec.intervention_id)
        if not spec.tunable or action is None:
            continue
        found, current_raw = _read_parameter_path(action.params, spec.param_path)
        if not found:
            continue
        coordinate = (spec.intervention_id, spec.param_path)
        if coordinate in seen_coordinates:
            raise ValueError("candidate_registry_parameter_coordinate_ambiguous")
        seen_coordinates.add(coordinate)
        try:
            lower, upper = Decimal(str(spec.min_value)), Decimal(str(spec.max_value))
            current = Decimal(str(current_raw))
        except (InvalidOperation, TypeError, ValueError):
            continue
        if (
            not all(value.is_finite() for value in (lower, current, upper))
            or not lower <= current <= upper
        ):
            continue
        domain = tuple(dict.fromkeys((lower, current, upper)))
        if len(domain) > 1:
            domains.append((spec, domain))
    if not domains:
        return ()
    combination_count = 1
    for _, domain in domains:
        if combination_count > combination_limit // len(domain):
            raise ValueError("candidate_registry_parameter_space_exceeds_materialization_limit")
        combination_count *= len(domain)

    variants: list[PolicySpec] = []
    for values in product(*(domain for _, domain in domains)):
        selected = tuple((spec, value) for (spec, _), value in zip(domains, values, strict=True))
        current_values = tuple(
            Decimal(
                str(
                    _read_parameter_path(
                        actions[spec.intervention_id].params,
                        spec.param_path,
                    )[1]
                )
            )
            for spec, _ in domains
        )
        if values == current_values:
            continue
        params_by_action = {
            spec.intervention_id: dict(actions[spec.intervention_id].params) for spec, _ in selected
        }
        for spec, value in selected:
            params_by_action[spec.intervention_id] = _write_parameter_path(
                params_by_action[spec.intervention_id],
                spec.param_path,
                "0" if value == 0 else format(value.normalize(), "f"),
            )
        variants.append(
            policy.model_copy(
                update={
                    "interventions": [
                        item.model_copy(
                            update={
                                "params": params_by_action.get(item.intervention_id, item.params)
                            }
                        )
                        for item in policy.interventions
                    ]
                }
            )
        )
    return tuple(variants)


def _resolve_action(
    action: InterventionSpec,
    policy: PolicySpec,
    problem: DesignProblem,
    world: WorldModelRecord,
    registry: MechanismTypeRegistry,
    metrics: tuple[str, ...],
    positions: dict[str, int],
    *,
    rule_version: _RuleVersion = _RULE,
) -> CandidateMechanismAction:
    framing = problem.nl_provenance.source_context[FRAMING_CONTEXT_KEY]
    populations = {
        value
        for entry in framing["target_population"]
        for value in (entry["population_id"], entry["population_ref"])
        if value is not None
    }
    if (
        action.target_population_type is not None
        and action.target_population_type not in populations
    ):
        raise ValueError("candidate_target_population_unresolved")
    if set(action.target_region_ids) - {problem.jurisdiction_time.region}:
        raise ValueError("candidate_target_jurisdiction_unresolved")
    levers = tuple(
        lever
        for lever in problem.candidate_lever_space.candidate_levers
        if lever.operator_kind == action.kind
    )
    lever_ref = action.params.get("candidate_lever_id")
    if lever_ref is not None:
        levers = tuple(lever for lever in levers if lever.lever_id == lever_ref)
    hinted = tuple(action.params[key] for key in _SLOT_FIELDS if key in action.params)
    matching_levers = tuple(
        lever
        for lever in levers
        if all(hint == lever.target_slot for hint in hinted)
        and world.slot_binding(lever.target_slot) is not None
    )
    slots = {lever.target_slot for lever in matching_levers}
    outcome_slot = problem.outcome_of_interest.target_variable
    if not hinted and lever_ref is None:
        outcome_targets = {
            slot
            for slot in slots
            if slot == outcome_slot or slot.rsplit(".", 1)[-1] == outcome_slot
        }
        if len(outcome_targets) == 1:
            slots = outcome_targets
            matching_levers = tuple(
                lever for lever in matching_levers if lever.target_slot in outcome_targets
            )
    instruments = {lever.instrument for lever in matching_levers}
    if len(slots) != 1 or (rule_version == _RULE and len(instruments) != 1):
        raise ValueError("candidate_operator_or_world_slot_unresolved")
    for source in (action.params, action.measurement_expectations):
        if any(field in source and source[field] not in metrics for field in _METRIC_FIELDS):
            raise ValueError("candidate_outcome_metric_unresolved")
    prerequisites = action.execution_prerequisites
    if any(parent not in positions for parent in prerequisites):
        raise ValueError("candidate_execution_prerequisite_unresolved")
    bindings = [
        binding
        for binding in policy.mechanism_bindings
        if action.intervention_id in binding.intervention_ids
    ]
    if len(bindings) > 1:
        raise ValueError("candidate_mechanism_binding_ambiguous")
    explicit = bindings[0] if bindings else None
    mechanism_id = explicit.mechanism_id if explicit else action.kind
    if mechanism_id != action.kind or (policy.mechanism_bindings and not bindings):
        raise ValueError("candidate_mechanism_binding_unresolved")
    mechanism = registry.mechanisms.get(mechanism_id)
    slot = next(iter(slots))
    if mechanism is None or slot not in mechanism.writes_slots:
        raise ValueError("candidate_mechanism_registered_write_unresolved")
    overrides = explicit.config_overrides if explicit else {}
    params = _direct_params(action)
    try:
        validate_mechanism_params(mechanism_id, {**overrides, **params}, mechanism_spec=mechanism)
    except (ValueError, ArithmeticError) as exc:
        raise ValueError("candidate_mechanism_parameters_unresolved") from exc
    raw = action.model_dump(mode="json")
    direct_change: dict[str, JsonValue] = {
        "parameters": {
            **(explicit.model_dump(mode="json")["config_overrides"] if explicit else {}),
            **{key: raw["params"][key] for key in params},
        },
        "registered_mechanism": mechanism_id,
    }
    if rule_version == _RULE:
        direct_change["selected_instrument"] = next(iter(instruments))
    return CandidateMechanismAction(
        operator=action.kind,
        target_slot=slot,
        reads_slots=tuple(sorted(mechanism.reads_slots)),
        writes_slots=tuple(sorted(mechanism.writes_slots)),
        target=_selector(raw["target"]),
        direct_change=direct_change,
        parameter_units={
            key: mechanism.params[key].unit_id if key in mechanism.params else None
            for key in sorted(
                {
                    *(explicit.config_overrides if explicit else {}),
                    *params,
                }
            )
        },
        schedule=(policy.global_schedule or action.schedule).model_dump(mode="json"),
        priority=action.priority,
        execution_prerequisites=tuple(sorted(positions[parent] for parent in prerequisites)),
        target_population_type=action.target_population_type,
        target_sector_ids=tuple(sorted(set(action.target_sector_ids))),
        target_region_ids=tuple(sorted(set(action.target_region_ids))),
        lex_provision_ref=action.lex_provision_ref,
        identification_mode=raw["identification_mode"],
        strategic_response_expected=action.strategic_response_expected,
        transmission_channels=tuple(raw["transmission_channels"]),
    )


def _classify(
    policy: PolicySpec,
    problem: DesignProblem,
    world: WorldModelRecord,
    registry: MechanismTypeRegistry,
    origin: _Origin,
    derivation: _Derivation,
    source_ref: artifacts.ArtifactRef,
    *,
    rule_version: _RuleVersion = _RULE,
) -> CandidateMechanism:
    metrics = tuple(
        sorted(
            {
                problem.outcome_of_interest.metric_id,
                *(objective.metric_id for objective in problem.objectives),
            }
        )
    )
    enabled = tuple(action for action in policy.interventions if action.enabled)
    if not enabled:
        raise ValueError("candidate_active_mechanism_missing")
    positions = {action.intervention_id: index for index, action in enumerate(enabled)}
    resolved = tuple(
        _resolve_action(
            action,
            policy,
            problem,
            world,
            registry,
            metrics,
            positions,
            rule_version=rule_version,
        )
        for action in enabled
    )
    # Foundry lowers authored actions independently of their array order.
    # Preserve effective execution priorities and prerequisite relationships.
    if all(action.priority is not None for action in resolved) and len(
        {action.priority for action in resolved}
    ) == len(resolved):
        indices = sorted(range(len(resolved)), key=lambda index: resolved[index].priority or 0)
        prior_positions = {prior: index for index, prior in enumerate(indices)}
        if any(
            prior_positions[parent] >= current
            for current, prior in enumerate(indices)
            for parent in resolved[prior].execution_prerequisites
        ):
            raise ValueError("candidate_priority_prerequisite_conflict")
    elif (
        not policy.temporal_constraints
        and policy.composition is None
        and policy.mechanism_design is None
        and all(
            not (
                (set(left.writes_slots) & (set(right.reads_slots) | set(right.writes_slots)))
                or (set(right.writes_slots) & (set(left.reads_slots) | set(left.writes_slots)))
                or left.execution_prerequisites
                or right.execution_prerequisites
                or left.strategic_response_expected
                or right.strategic_response_expected
                or left.transmission_channels
                or right.transmission_channels
            )
            for left_index, left in enumerate(resolved)
            for right in resolved[left_index + 1 :]
        )
    ):
        indices = sorted(
            range(len(resolved)),
            key=lambda index: _hash(
                resolved[index].model_dump(mode="json", exclude={"execution_prerequisites"})
            ),
        )
    else:
        indices = list(range(len(resolved)))
    canonical_positions = {prior: current for current, prior in enumerate(indices)}
    actions = tuple(
        resolved[index].model_copy(
            update={
                "execution_prerequisites": tuple(
                    sorted(
                        canonical_positions[parent]
                        for parent in resolved[index].execution_prerequisites
                    )
                )
            }
        )
        for index in indices
    )
    goal_basis = _problem_goal_basis(problem)
    semantics = {
        "rule_version": rule_version,
        "policy_schema": policy.schema_version,
        "goals_and_constraints": goal_basis,
        "actions": [item.model_dump(mode="json") for item in actions],
        "conditions": [
            item.model_dump(mode="json", exclude={"constraint_id", "notes"})
            for item in policy.temporal_constraints
        ],
        "composition": policy.model_dump(mode="json")["composition"],
        "strategic_mechanism": policy.model_dump(mode="json")["mechanism_design"],
    }
    key = _hash(semantics)
    candidate_id = f"candidate_{key.removeprefix('sha256:')[:16]}"
    return CandidateMechanism(
        candidate_id=candidate_id,
        mechanism_key=key,
        policy=policy.model_copy(
            update={
                "interventions": [
                    action.model_copy(update={"params": _direct_params(action)})
                    for action in policy.interventions
                ]
            }
        ),
        origin=origin,
        derivation=derivation,
        actions=actions,
        goal_metrics=metrics,
        source_ref=source_ref,
        source_refs=(source_ref,),
        source_policy_ids=(policy.policy_id,),
    )


def _unique_source_refs(
    refs: tuple[artifacts.ArtifactRef, ...],
) -> tuple[artifacts.ArtifactRef, ...]:
    """Return exact source views in an order independent of input presentation."""
    by_identity = {artifacts.artifact_ref_identity_key(ref): ref for ref in refs}
    return tuple(by_identity[key] for key in sorted(by_identity))


def _compose_policy_pair(first: CandidateMechanism, second: CandidateMechanism) -> PolicySpec:
    """Compose two selected atomic candidates as an explicit ordered program."""
    return _compose_policy_sequence((first, second))


def _compose_policy_sequence(candidates: tuple[CandidateMechanism, ...]) -> PolicySpec:
    """Compose a bounded ordered chain of selected atomic candidate programs."""
    if len(candidates) < 2:
        raise ValueError("candidate_composition_requires_multiple_programs")
    policies = tuple(candidate.policy for candidate in candidates)
    pair = len(policies) == 2
    if any(
        len(policy.interventions) != 1 or not policy.interventions[0].enabled for policy in policies
    ):
        raise ValueError(
            "candidate_composition_requires_atomic_programs"
            if pair
            else "candidate_composition_requires_mergeable_atomic_programs"
        )
    if any(
        policy.temporal_constraints
        or policy.composition is not None
        or policy.mechanism_design is not None
        for policy in policies
    ):
        raise ValueError(
            "candidate_composition_policy_semantics_not_mergeable"
            if pair
            else "candidate_composition_requires_mergeable_atomic_programs"
        )
    first = policies[0]
    if any(policy.problem_frame_ref != first.problem_frame_ref for policy in policies[1:]):
        raise ValueError(
            "candidate_composition_problem_frame_mismatch"
            if pair
            else "candidate_composition_selected_basis_mismatch"
        )
    if any(policy.global_schedule != first.global_schedule for policy in policies[1:]):
        raise ValueError(
            "candidate_composition_global_schedule_mismatch"
            if pair
            else "candidate_composition_selected_basis_mismatch"
        )
    action_ids = tuple(f"step_{index}" for index in range(len(policies)))
    actions = []
    bindings = []
    parameters = []
    for index, source_policy in enumerate(policies):
        source_action = source_policy.interventions[0]
        target_action_id = action_ids[index]
        actions.append(
            source_action.model_copy(
                update={
                    "intervention_id": target_action_id,
                    "priority": index + 1,
                    "execution_prerequisites": [action_ids[index - 1]] if index else [],
                }
            )
        )
        for binding_index, binding in enumerate(source_policy.mechanism_bindings):
            if set(binding.intervention_ids) != {source_action.intervention_id}:
                raise ValueError("candidate_composition_mechanism_binding_not_atomic")
            bindings.append(
                binding.model_copy(
                    update={
                        "binding_id": f"step_{index}_binding_{binding_index}",
                        "intervention_ids": [target_action_id],
                    }
                )
            )
        for parameter in source_policy.parameters:
            if parameter.intervention_id != source_action.intervention_id:
                raise ValueError("candidate_composition_parameter_not_atomic")
            parameters.append(
                parameter.model_copy(
                    update={
                        "param_id": f"step_{index}_{parameter.param_id}",
                        "intervention_id": target_action_id,
                    }
                )
            )
    ordered_keys = tuple(candidate.mechanism_key for candidate in candidates)
    policy_id = "compose_" + _hash(ordered_keys).removeprefix("sha256:")[:16]
    return first.model_copy(
        update={
            "schema_version": ORDERED_POLICY_SPEC_SCHEMA_VERSION,
            "policy_id": policy_id,
            "interventions": actions,
            "mechanism_bindings": bindings,
            "parameters": parameters,
            "temporal_constraints": [],
            "composition": None,
            "mechanism_design": None,
            "name": None,
            "labels": sorted({label for policy in policies for label in policy.labels}),
            "notes": [],
        }
    )


def _assemble(
    store: artifacts.FileSystemCAS,
    request: CandidateMechanismRegistryRequest,
    problem: DesignProblem,
    world: WorldModelRecord,
    context: dict[str, JsonValue],
    model_ref: artifacts.ArtifactRef | None,
    selections: _ProgramSelections,
    *,
    rule_version: _RuleVersion = _RULE,
    parameter_combination_limit: int = _MAX_PARAMETER_COMBINATIONS,
    base_input_limit: int | None = None,
    candidate_limit: int = _MAX_REGISTRY_CANDIDATES,
) -> tuple[_CandidateMechanismReceipt, ExploratoryProgramProjection | None]:
    observation, model_policy = _provider_observation(
        store, request, problem, gy_content_hash(context), model_ref
    )
    views = world_model_artifact_views(world)
    registry = load_registry_bundle_content(store, views.registry_bundle_ref).mechanism_registry
    selected_frame = ProblemFrame.model_validate(problem.to_ir_problem_frame())
    selected_model = ModelSpec.model_validate(
        artifacts.load_core_json_artifact(store, views.model_spec_ref)
    )
    inputs: list[tuple[PolicySpec, artifacts.ArtifactRef, _Origin, _Derivation]] = []
    for ref in request.grammar_refs:
        if base_input_limit is not None and len(inputs) >= base_input_limit:
            raise ValueError("candidate_registry_base_work_budget_exceeded")
        bundle = load_trinity_bundle_artifact(artifacts.ensure_ir_artifact_store(store), ref)
        if bundle.problem_frame != selected_frame or bundle.model_spec != selected_model:
            raise ValueError("candidate_registry_grammar_selected_basis_mismatch")
        inputs.append((bundle.policy_spec, ref, "grammar", "authored"))
        parameter_limit = parameter_combination_limit
        if base_input_limit is not None:
            # One grid cell is the authored value and is not emitted twice.
            parameter_limit = min(parameter_limit, base_input_limit - len(inputs) + 1)
        inputs.extend(
            (policy, ref, "grammar", "bounded_parameter")
            for policy in _grammar_parameter_variants(
                bundle.policy_spec, combination_limit=parameter_limit
            )
        )
    projection = None
    if model_policy is not None and model_ref is not None:
        programs = _model_programs(model_policy)
        if len(programs) > 1:
            projection = ExploratoryProgramProjection(
                source_ref=model_ref,
                policy_id=model_policy.policy_id,
                intervention_ids=tuple(
                    action.intervention_id for action in model_policy.interventions
                ),
            )
        inputs.extend((policy, model_ref, "model", "model_proposal") for policy in programs)
    accepted: dict[str, CandidateMechanism] = {}
    excluded: list[CandidateMechanismExclusion] = []
    for policy, ref, origin, derivation in inputs:
        reference = {
            "policy_id": policy.policy_id,
            "intervention_ids": tuple(action.intervention_id for action in policy.interventions),
            "source_ref": ref,
            "origin": origin,
            "derivation": derivation,
        }
        matched = None
        try:
            if selections:
                # Prove the original authored mapping before _classify strips
                # provenance-only parameters from the executable PolicySpec.
                # The owner checks operator, instrument, target and world writes.
                ids = tuple(
                    action.params.get("candidate_lever_id") for action in policy.interventions
                )
                if all(isinstance(item, str) for item in ids):
                    matched = selections.get(tuple(str(item) for item in ids))
                if (
                    matched is None
                    or not all(action.enabled for action in policy.interventions)
                    or len({action.intervention_id for action in policy.interventions}) != len(ids)
                ):
                    raise ValueError("candidate_program_selection_membership_mismatch")
            candidate = _classify(
                policy,
                problem,
                world,
                registry,
                origin,
                derivation,
                ref,
                rule_version=rule_version,
            )
            if selections:
                candidate = candidate.model_copy(
                    update={
                        "program_selection_ref": matched
                        if request.program_selection_refs
                        else None,
                        "selected_lever_interventions": {
                            str(action.params["candidate_lever_id"]): action.intervention_id
                            for action in policy.interventions
                        },
                    }
                )
        except ValueError as exc:
            excluded.append(CandidateMechanismExclusion(**reference, reason_code=str(exc)))
            continue
        existing = accepted.get(candidate.mechanism_key)
        if existing is not None:
            if existing.program_selection_ref != candidate.program_selection_ref:
                raise ValueError("candidate_registry_program_menu_ambiguous_mechanism")
            excluded.append(
                CandidateMechanismExclusion(
                    **reference,
                    reason_code="candidate_same_mechanism",
                    equivalent_candidate_id=existing.candidate_id,
                )
            )
            refs = _unique_source_refs((*existing.source_refs, *candidate.source_refs))
            accepted[candidate.mechanism_key] = existing.model_copy(
                update={
                    "source_ref": refs[0],
                    "source_refs": refs,
                    "source_policy_ids": tuple(
                        sorted(set(existing.source_policy_ids) | set(candidate.source_policy_ids))
                    ),
                }
            )
        else:
            accepted[candidate.mechanism_key] = candidate
            if len(accepted) > candidate_limit:
                raise ValueError("candidate_registry_exceeds_materialization_limit")
    if request.composition_depth >= 2:
        atomic = tuple(
            sorted(
                (
                    candidate
                    for candidate in accepted.values()
                    if len(candidate.policy.interventions) == 1
                    and candidate.policy.interventions[0].enabled
                ),
                key=lambda candidate: candidate.mechanism_key,
            )
        )
        composition_count = len(atomic) ** request.composition_depth
        if composition_count > candidate_limit:
            raise ValueError("candidate_registry_composition_space_exceeds_materialization_limit")
        for sequence in product(atomic, repeat=request.composition_depth):
            source_refs = _unique_source_refs(
                tuple(ref for candidate in sequence for ref in candidate.source_refs)
            )
            source_policy_ids = tuple(
                sorted(
                    {
                        policy_id
                        for candidate in sequence
                        for policy_id in candidate.source_policy_ids
                    }
                )
            )
            try:
                policy = _compose_policy_sequence(sequence)
                candidate = _classify(
                    policy,
                    problem,
                    world,
                    registry,
                    "composition",
                    "composition",
                    source_refs[0],
                ).model_copy(
                    update={
                        "source_ref": source_refs[0],
                        "source_refs": source_refs,
                        "source_policy_ids": source_policy_ids,
                    }
                )
            except ValueError as exc:
                excluded.append(
                    CandidateMechanismExclusion(
                        policy_id="compose_" + "_".join(row.candidate_id for row in sequence),
                        intervention_ids=tuple(
                            action.intervention_id
                            for row in sequence
                            for action in row.policy.interventions
                        ),
                        source_ref=source_refs[0],
                        source_refs=source_refs,
                        origin="composition",
                        derivation="composition",
                        reason_code=str(exc),
                    )
                )
                continue
            existing = accepted.get(candidate.mechanism_key)
            if existing is None:
                accepted[candidate.mechanism_key] = candidate
                if len(accepted) > candidate_limit:
                    raise ValueError("candidate_registry_exceeds_materialization_limit")
                continue
            excluded.append(
                CandidateMechanismExclusion(
                    policy_id=policy.policy_id,
                    intervention_ids=tuple(
                        action.intervention_id for action in policy.interventions
                    ),
                    source_ref=source_refs[0],
                    source_refs=source_refs,
                    origin="composition",
                    derivation="composition",
                    reason_code="candidate_same_mechanism",
                    equivalent_candidate_id=existing.candidate_id,
                )
            )
            refs = _unique_source_refs((*existing.source_refs, *source_refs))
            accepted[candidate.mechanism_key] = existing.model_copy(
                update={
                    "source_ref": refs[0],
                    "source_refs": refs,
                    "source_policy_ids": tuple(
                        sorted(set(existing.source_policy_ids) | set(source_policy_ids))
                    ),
                }
            )
    if len(accepted) > candidate_limit:
        raise ValueError("candidate_registry_exceeds_materialization_limit")
    candidates = tuple(accepted[key] for key in sorted(accepted))
    if request.program_selection_refs and {
        artifacts.artifact_ref_identity_key(candidate.program_selection_ref)
        for candidate in candidates
        if candidate.program_selection_ref is not None
    } != {artifacts.artifact_ref_identity_key(ref) for ref in request.program_selection_refs}:
        raise ValueError("candidate_registry_program_menu_unrepresented")
    excluded_rows = tuple(
        sorted(
            excluded,
            key=lambda row: (
                row.reason_code,
                row.policy_id,
                row.intervention_ids,
                tuple(
                    artifacts.artifact_ref_identity_key(ref)
                    for ref in (row.source_refs or (row.source_ref,))
                ),
                row.equivalent_candidate_id or "",
            ),
        )
    )
    execution_key = _execution_key(
        request, problem, world, context, registry, rule_version=rule_version
    )
    return _CandidateMechanismReceipt(
        schema_version=_registry_schema(request, rule_version),
        rule_version=rule_version,
        request=request,
        baseline_scope=PolicySlice.model_validate(context["baseline_scope"]),
        baseline_knowledge_cutoff=datetime.fromisoformat(str(context["baseline_knowledge_cutoff"])),
        measurement_version=str(context["measurement_version"]),
        provider=observation,
        candidates=candidates,
        excluded=excluded_rows,
        execution_key=execution_key,
        candidate_set_digest=_candidate_set_digest(candidates, excluded_rows, observation),
        candidate_count=len(candidates),
    ), projection


async def execute_candidate_mechanism_registry(
    store: artifacts.FileSystemCAS,
    request: CandidateMechanismRegistryRequest,
    *,
    trust: CurrentPolicyTrust,
) -> artifacts.ArtifactRef:
    """Run the N4 candidate producer over the selected inputs and persist its work."""
    # Recheck even an unvalidated model_copy before any optional provider call.
    request = CandidateMechanismRegistryRequest.model_validate(dict(request))
    problem, world, context, selections = _open_basis(store, request, trust)
    model_ref = None
    if request.model_id is not None:
        result = await generate_design_candidate_proposal_under_a(
            problem,
            model_id=request.model_id,
            producer_run_id=request.run_id,
            data_context=dict(context),
        )
        repository = GenerationSourceRepository(store)
        if isinstance(result, N4CandidateProposalSource):
            model_ref = repository.persist_candidate_proposal(
                run_id=request.run_id,
                job_id=request.job_id,
                tenant_id=request.tenant_id,
                cell_id=request.cell_id,
                raw_request=problem.nl_provenance.raw_request,
                problem=problem,
                proposal=result,
            )
        else:
            model_ref = repository.persist_ref(
                run_id=request.run_id,
                cycle_index=0,
                problem=problem,
                organ=result,
                execution_scope="contract_testing",
                job_id=request.job_id,
                expected_run_id=request.run_id,
                tenant_id=request.tenant_id,
                cell_id=request.cell_id,
                return_selected_profile=True,
            )
    receipt, _ = _assemble(store, request, problem, world, context, model_ref, selections)
    return store.put_json(
        receipt.model_dump(mode="json"),
        artifacts.PutOptions(
            kind=_KIND,
            media_type="application/json",
            schema=artifacts.SchemaInfo(
                name=receipt.ARTIFACT_SCHEMA_NAME, version=receipt.schema_version
            ),
            producer=_PRODUCER,
            inputs=_input_refs(request, model_ref),
        ),
        canon_spec=_CANON,
        return_selected_profile=True,
    )


def read_candidate_mechanism_registry(
    store: artifacts.FileSystemCAS, ref: artifacts.ArtifactRef, *, trust: CurrentPolicyTrust
) -> CandidateMechanismRegistryRead:
    """Reopen the exact N4 sources and derive the bounded N6 candidate set again."""
    registry, _ = _read_candidate_mechanism_registry_owner(store, ref, trust=trust)
    return registry


def _read_candidate_mechanism_registry_owner(
    store: artifacts.FileSystemCAS,
    ref: artifacts.ArtifactRef,
    *,
    trust: CurrentPolicyTrust,
) -> tuple[CandidateMechanismRegistryRead, artifacts.ArtifactRef]:
    """Replay one registry and retain its verified baseline world reference.

    Args:
        store: Artifact store that owns the registry and its selected inputs.
        ref: Exact persisted registry view to replay.
        trust: Current-policy trust required to reopen the registry basis.

    Returns:
        tuple: Replayed public registry read and the typed world reference from its verified
            temporal baseline.
    """
    if ref.manifest_profile_sha256 is None:
        raise ValueError("candidate_registry_exact_view_required")
    receipt = artifacts.validate_core_model_json_artifact(_CandidateMechanismReceipt, store, ref)
    manifest = store.get_manifest(ref)
    model_ref = receipt.provider.source_ref
    expected_producer = artifacts.ProducerInfo(component=__name__, version=receipt.rule_version)
    if (
        manifest.producer != expected_producer
        or manifest.artifact_schema is None
        or manifest.artifact_schema.version != receipt.schema_version
        or list(manifest.inputs) != _input_refs(receipt.request, model_ref)
    ):
        raise ValueError("candidate_registry_owner_or_lineage_mismatch")
    problem, world, context, selections, baseline_world_ref = _open_basis_with_world_ref(
        store, receipt.request, trust
    )
    replay, projection = _assemble(
        store,
        receipt.request,
        problem,
        world,
        context,
        model_ref,
        selections,
        rule_version=receipt.rule_version,
    )
    if replay != receipt:
        raise ValueError("candidate_registry_semantic_replay_mismatch")
    return (
        CandidateMechanismRegistryRead(
            **replay.model_dump(), registry_ref=ref, model_projection=projection
        ),
        baseline_world_ref,
    )


def read_candidate_mechanism_registry_page(
    store: artifacts.FileSystemCAS,
    ref: artifacts.ArtifactRef,
    *,
    trust: CurrentPolicyTrust,
    offset: int,
    page_size: int = 64,
) -> CandidateMechanismRegistryPage:
    """Reopen the complete denominator and return one exact read-only page."""
    if (
        isinstance(offset, bool)
        or not isinstance(offset, int)
        or offset < 0
        or isinstance(page_size, bool)
        or not isinstance(page_size, int)
        or not 1 <= page_size <= 256
    ):
        raise ValueError("candidate_registry_page_request_invalid")
    registry = read_candidate_mechanism_registry(store, ref, trust=trust)
    return page_candidate_mechanism_registry(registry, offset=offset, page_size=page_size)


def page_candidate_mechanism_registry(
    registry: CandidateMechanismRegistryRead,
    *,
    offset: int,
    page_size: int = 64,
) -> CandidateMechanismRegistryPage:
    """Return a page from one already verified full read without replaying CAS."""
    if (
        isinstance(offset, bool)
        or not isinstance(offset, int)
        or offset < 0
        or isinstance(page_size, bool)
        or not isinstance(page_size, int)
        or not 1 <= page_size <= 256
    ):
        raise ValueError("candidate_registry_page_request_invalid")
    if type(registry) is not CandidateMechanismRegistryRead:
        raise ValueError("candidate_registry_exact_read_required")
    if offset > registry.candidate_count:
        raise ValueError("candidate_registry_page_offset_out_of_range")
    candidates = registry.candidates[offset : offset + page_size]
    next_offset = offset + len(candidates)
    return CandidateMechanismRegistryPage(
        registry_ref=registry.registry_ref,
        model_projection=registry.model_projection,
        execution_key=registry.execution_key,
        candidate_set_digest=registry.candidate_set_digest,
        candidate_count=registry.candidate_count,
        offset=offset,
        page_size=page_size,
        next_offset=next_offset if next_offset < registry.candidate_count else None,
        candidates=candidates,
    )
