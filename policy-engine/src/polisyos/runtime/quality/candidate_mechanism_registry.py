"""Produce bounded N4 mechanism alternatives and reopen them for native N6 search."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, ClassVar, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, model_validator

from polisyos.core import artifacts, canon
from polisyos.core.registry import load_registry_bundle_content
from polisyos.foundry import validate_mechanism_params
from polisyos.ir.governance import ORDERED_POLICY_SPEC_SCHEMA_VERSION, PolicySpec, ProblemFrame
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
_RULE = "n4.bounded_mechanism_identity.v1"
_PRODUCER = artifacts.ProducerInfo(component=__name__, version=_RULE)
_CANON = canon.CanonSpec(forbid_floats=False)
_SLOT_FIELDS = ("target_world_slot", "world_slot", "slot", "target_slot", "state_variable")
_METRIC_FIELDS = ("metric_id", "outcome_metric_id", "expected_metric_id", "outcome_metric")
type _Origin = Literal["grammar", "model"]
type _Derivation = Literal["authored", "bounded_parameter", "model_proposal"]
type _ProviderState = Literal["disabled", "produced", "limited"]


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

    @model_validator(mode="after")
    def _selected_sources(self) -> Self:
        refs = (self.selection_ref, self.baseline_ref, *self.grammar_refs)
        identities = tuple(artifacts.artifact_ref_identity_key(ref) for ref in refs)
        if len(set(identities)) != len(identities) or any(
            ref.manifest_profile_sha256 is None for ref in refs
        ):
            raise ValueError("candidate_registry_exact_distinct_sources_required")
        return self


class CandidateMechanismAction(_Model):
    """Expose the typed direct action and the coordinates used to compare it."""

    operator: str
    target_slot: str
    reads_slots: tuple[str, ...]
    writes_slots: tuple[str, ...]
    target: JsonValue
    direct_change: dict[str, JsonValue]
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
    origin: _Origin
    derivation: _Derivation
    goal_metrics: tuple[str, ...]
    status: Literal["candidate_unverified"] = "candidate_unverified"


class CandidateMechanismExclusion(_Model):
    """Keep excluded alternatives, exact ancestry and the semantic discriminator."""

    policy_id: str
    intervention_ids: tuple[str, ...]
    source_ref: artifacts.ArtifactRef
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
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.0"

    schema_version: Literal["1.0"] = "1.0"
    rule_version: Literal["n4.bounded_mechanism_identity.v1"] = _RULE
    authority_purpose: Literal["candidate_search_only"] = "candidate_search_only"
    coverage: Literal["selected_grammar_and_observed_proposals_only"] = (
        "selected_grammar_and_observed_proposals_only"
    )
    grammar_expansion: Literal["authored_and_first_bounded_coordinate_endpoints"] = (
        "authored_and_first_bounded_coordinate_endpoints"
    )
    request: CandidateMechanismRegistryRequest
    baseline_scope: PolicySlice
    baseline_knowledge_cutoff: AwareDatetime
    measurement_version: str
    provider: CandidateProviderObservation
    candidates: tuple[CandidateMechanism, ...]
    excluded: tuple[CandidateMechanismExclusion, ...]


class CandidateMechanismRegistryRead(_CandidateMechanismReceipt):
    """The N6 input set, with a selected CAS reference for downstream work."""

    registry_ref: artifacts.ArtifactRef


def _hash(value: object) -> str:
    return canon.content_hash(canon.to_canonical_bytes(value, _CANON), prefix=True)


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
    if provider_ref is not None:
        result.append(artifacts.input_ref_from_artifact_ref(provider_ref, role="provider_attempt"))
    return result


def _open_basis(
    store: artifacts.FileSystemCAS,
    request: CandidateMechanismRegistryRequest,
    trust: CurrentPolicyTrust,
) -> tuple[DesignProblem, WorldModelRecord, dict[str, JsonValue]]:
    problem = ProblemFramingRepository(store).read_selected_problem(
        request.selection_ref,
        tenant_id=request.tenant_id,
        cell_id=request.cell_id,
        job_id=request.job_id,
        run_id=request.run_id,
    )
    baseline = read_temporal_policy_baseline(store, request.baseline_ref, trust=trust)
    world = load_world_model_record(store, baseline.request.world_ref)
    view = problem.nl_provenance.source_context[FRAMING_CONTEXT_KEY]
    as_of = datetime.fromisoformat(problem.jurisdiction_time.as_of)
    populations = {
        entry["population_ref"] or entry["population_id"] for entry in view["target_population"]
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
    return problem, world, context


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
    # Ordinary N4's draft contains separate proposals. Only explicit policy
    # composition or order constraints claim a joint intervention program.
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


def _grammar_parameter_variants(policy: PolicySpec) -> tuple[PolicySpec, ...]:
    """Expand at most one explicitly bounded, enabled coordinate in each seed."""
    actions = {action.intervention_id: action for action in policy.interventions if action.enabled}
    for spec in sorted(
        policy.parameters, key=lambda item: (item.sensitivity_priority, item.param_id)
    ):
        action = actions.get(spec.intervention_id)
        if not spec.tunable or action is None or spec.param_path not in _direct_params(action):
            continue
        try:
            lower, upper = Decimal(str(spec.min_value)), Decimal(str(spec.max_value))
            current = Decimal(str(action.params[spec.param_path]))
        except InvalidOperation:
            continue
        if (
            not all(value.is_finite() for value in (lower, current, upper))
            or not lower <= current <= upper
        ):
            continue
        return tuple(
            policy.model_copy(
                update={
                    "interventions": [
                        item.model_copy(
                            update={"params": {**item.params, spec.param_path: str(value)}}
                        )
                        if item.intervention_id == spec.intervention_id
                        else item
                        for item in policy.interventions
                    ]
                }
            )
            for value in dict.fromkeys((lower, upper))
            if value != current
        )
    return ()


def _resolve_action(
    action: InterventionSpec,
    policy: PolicySpec,
    problem: DesignProblem,
    world: WorldModelRecord,
    registry: MechanismTypeRegistry,
    metrics: tuple[str, ...],
    positions: dict[str, int],
) -> CandidateMechanismAction:
    framing = problem.nl_provenance.source_context[FRAMING_CONTEXT_KEY]
    populations = {
        entry["population_ref"] or entry["population_id"] for entry in framing["target_population"]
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
    slots = {
        lever.target_slot
        for lever in levers
        if all(hint == lever.target_slot for hint in hinted)
        and world.slot_binding(lever.target_slot) is not None
    }
    outcome_slot = problem.outcome_of_interest.target_variable
    if not hinted and lever_ref is None:
        outcome_targets = {
            slot
            for slot in slots
            if slot == outcome_slot or slot.rsplit(".", 1)[-1] == outcome_slot
        }
        if len(outcome_targets) == 1:
            slots = outcome_targets
    if len(slots) != 1:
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
    return CandidateMechanismAction(
        operator=action.kind,
        target_slot=slot,
        reads_slots=tuple(sorted(mechanism.reads_slots)),
        writes_slots=tuple(sorted(mechanism.writes_slots)),
        target=_selector(raw["target"]),
        direct_change={
            "parameters": {
                **(explicit.model_dump(mode="json")["config_overrides"] if explicit else {}),
                **{key: raw["params"][key] for key in params},
            },
            "registered_mechanism": mechanism_id,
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
        _resolve_action(action, policy, problem, world, registry, metrics, positions)
        for action in enabled
    )
    # Foundry lowers authored actions independently of their array order.
    # Preserve effective execution priorities and prerequisite relationships.
    indices = sorted(
        range(len(resolved)),
        key=lambda index: (
            resolved[index].priority is None,
            resolved[index].priority or 0,
            _hash(resolved[index].model_dump(mode="json", exclude={"execution_prerequisites"})),
        ),
    )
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
    semantics = {
        "rule_version": _RULE,
        "policy_schema": policy.schema_version,
        "goals": sorted((item.metric_id, item.direction) for item in problem.objectives),
        "actions": [item.model_dump(mode="json") for item in actions],
        "conditions": [
            item.model_dump(mode="json", exclude={"constraint_id", "notes"})
            for item in policy.temporal_constraints
        ],
        "composition": policy.model_dump(mode="json")["composition"],
        "strategic_mechanism": policy.model_dump(mode="json")["mechanism_design"],
    }
    key = _hash(semantics)
    return CandidateMechanism(
        candidate_id=f"candidate_{key.removeprefix('sha256:')[:16]}",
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
    )


def _assemble(
    store: artifacts.FileSystemCAS,
    request: CandidateMechanismRegistryRequest,
    problem: DesignProblem,
    world: WorldModelRecord,
    context: dict[str, JsonValue],
    model_ref: artifacts.ArtifactRef | None,
) -> _CandidateMechanismReceipt:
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
        bundle = load_trinity_bundle_artifact(artifacts.ensure_ir_artifact_store(store), ref)
        if bundle.problem_frame != selected_frame or bundle.model_spec != selected_model:
            raise ValueError("candidate_registry_grammar_selected_basis_mismatch")
        inputs.append((bundle.policy_spec, ref, "grammar", "authored"))
        inputs.extend(
            (policy, ref, "grammar", "bounded_parameter")
            for policy in _grammar_parameter_variants(bundle.policy_spec)
        )
    if model_policy is not None and model_ref is not None:
        inputs.extend(
            (policy, model_ref, "model", "model_proposal")
            for policy in _model_programs(model_policy)
        )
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
        try:
            candidate = _classify(policy, problem, world, registry, origin, derivation, ref)
        except ValueError as exc:
            excluded.append(CandidateMechanismExclusion(**reference, reason_code=str(exc)))
            continue
        existing = accepted.get(candidate.mechanism_key)
        if existing is not None:
            excluded.append(
                CandidateMechanismExclusion(
                    **reference,
                    reason_code="candidate_same_mechanism",
                    equivalent_candidate_id=existing.candidate_id,
                )
            )
        else:
            accepted[candidate.mechanism_key] = candidate
    return _CandidateMechanismReceipt(
        request=request,
        baseline_scope=PolicySlice.model_validate(context["baseline_scope"]),
        baseline_knowledge_cutoff=datetime.fromisoformat(str(context["baseline_knowledge_cutoff"])),
        measurement_version=str(context["measurement_version"]),
        provider=observation,
        candidates=tuple(accepted.values()),
        excluded=tuple(excluded),
    )


async def execute_candidate_mechanism_registry(
    store: artifacts.FileSystemCAS,
    request: CandidateMechanismRegistryRequest,
    *,
    trust: CurrentPolicyTrust,
) -> artifacts.ArtifactRef:
    """Run the N4 candidate producer over the selected inputs and persist its work."""
    problem, world, context = _open_basis(store, request, trust)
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
    receipt = _assemble(store, request, problem, world, context, model_ref)
    return store.put_json(
        receipt.model_dump(mode="json"),
        artifacts.PutOptions(
            kind=_KIND,
            media_type="application/json",
            schema=artifacts.SchemaInfo(
                name=receipt.ARTIFACT_SCHEMA_NAME, version=receipt.ARTIFACT_SCHEMA_VERSION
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
    if ref.manifest_profile_sha256 is None:
        raise ValueError("candidate_registry_exact_view_required")
    receipt = artifacts.validate_core_model_json_artifact(_CandidateMechanismReceipt, store, ref)
    manifest = store.get_manifest(ref)
    model_ref = receipt.provider.source_ref
    if manifest.producer != _PRODUCER or list(manifest.inputs) != _input_refs(
        receipt.request, model_ref
    ):
        raise ValueError("candidate_registry_owner_or_lineage_mismatch")
    problem, world, context = _open_basis(store, receipt.request, trust)
    replay = _assemble(store, receipt.request, problem, world, context, model_ref)
    if replay != receipt:
        raise ValueError("candidate_registry_semantic_replay_mismatch")
    return CandidateMechanismRegistryRead(**replay.model_dump(), registry_ref=ref)
