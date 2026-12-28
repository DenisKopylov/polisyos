"""Bind one finite capacity comparison to the ordinary candidate run that selected it."""

from __future__ import annotations

from decimal import Decimal
from functools import partial
from typing import TYPE_CHECKING, Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, FiniteFloat, model_validator

from polisyos.core import artifacts, canon
from polisyos.core.artifacts import ArtifactRef, resolve_manifest_by_profile
from polisyos.runtime.quality.problem_framing import (
    CAPACITY_CANDIDATE_CONTEXT_KEY as CAPACITY_CANDIDATE_CONTEXT_KEY,
)
from polisyos.runtime.quality.problem_framing import (
    FRAMING_CONTEXT_KEY,
    ProblemFramingRepository,
    ProblemFramingSelectionRequest,
    problem_framing_selection_ref,
)
from polisyos.runtime.quality.search_scale import (
    ScaleObservation,
    ScaleOutcomePoint,
    ScalePopulationOutcome,
    ScaleProfile,
    ScaleProposal,
    ScaleTrajectory,
    SearchScaleRequest,
    bind_scale_observations,
    execute_search_scale,
    read_search_scale,
    read_search_scale_request,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from polisyos.core.artifacts import ArtifactStore
    from polisyos.runtime.http.services.adapters.core_run import TerminalCoreRunSource
    from polisyos.runtime.quality.problem_framing import ProblemFramingDraft, ProblemFramingReadback


CAPACITY_CANDIDATE_HANDOFF_KIND = "runtime.quality.capacity_candidate_handoff"
_SEARCH_KIND = "runtime.quality.search_scale.selection"
_PROPOSAL_KIND = "runtime.quality.n4_candidate_proposal"
_LEGACY_SCHEMA = artifacts.SchemaInfo(name=CAPACITY_CANDIDATE_HANDOFF_KIND, version="1")
_LEGACY_PRODUCER = artifacts.ProducerInfo(component=__name__, version="1")
_PREVIOUS_SCHEMA = artifacts.SchemaInfo(name=CAPACITY_CANDIDATE_HANDOFF_KIND, version="2")
_PREVIOUS_PRODUCER = artifacts.ProducerInfo(component=__name__, version="2")
_SCHEMA = artifacts.SchemaInfo(name=CAPACITY_CANDIDATE_HANDOFF_KIND, version="3")
_PRODUCER = artifacts.ProducerInfo(component=__name__, version="3")
_CANON = canon.CanonSpec(forbid_floats=False)
_Text = Annotated[str, Field(min_length=1)]
_Digest = Annotated[str, Field(pattern=r"^sha256:[a-f0-9]{64}$")]
_LEGACY_LIMITS = (
    "conditional_model_capacity",
    "no_completion_forecast",
    "no_causal_effect",
    "no_implementation_cost",
    "no_decision_or_publication_authority",
)

_LIMITS = (_LEGACY_LIMITS[0], "snapshot_derivation_not_established", *_LEGACY_LIMITS[1:])

type _FramingView = tuple[str, str, str, str | None]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class CapacityCandidatePreparation(_Record):
    """Request a bounded candidate comparison without precomputed results."""

    mode: Literal["prepare_measured_v1"]
    model_ref: ArtifactRef
    proposals: tuple[ScaleProposal, ...] = Field(min_length=2, max_length=24)
    seed: Annotated[int, Field(strict=True, ge=0, le=2**32 - 1)]
    wall_seconds: Annotated[int, Field(strict=True, ge=1, le=60)]
    tariff_microcredits_per_attempt: Annotated[int, Field(strict=True, gt=0)]


class CapacityCandidateReopen(_Record):
    """Select a prior measured handoff without accepting model values from the caller."""

    mode: Literal["reopen_measured_v1"]
    run_id: Annotated[str, Field(strict=True, min_length=1, max_length=256)]
    handoff_ref: ArtifactRef


class CapacityCandidateSelection(_Record):
    """Select an exact finite search and one of its reconciled arm identities."""

    search_ref: ArtifactRef
    selected_program_id: _Digest


class CapacityMeasurementBasis(_Record):
    """Distinguish historical cells from assumed values after replaying the search."""

    mode: Literal["assumptions_only", "author_assignment", "declared_inputs_matched"]
    measured_input_count: int = Field(strict=True, ge=0, le=24)
    assumed_input_count: int = Field(strict=True, ge=0)
    equation_derivation: Literal["not_established"]
    source_currentness: Literal["not_established"]

    @model_validator(mode="after")
    def _require_consistent_counts(self) -> Self:
        if (self.measured_input_count == 0) != (
            self.mode == "assumptions_only"
        ) or self.measured_input_count + self.assumed_input_count == 0:
            raise ValueError("capacity_candidate_measurement_basis_inconsistent")
        return self


class CapacityCandidateComparison(_Record):
    """Reconciled finite trajectories under the assumptions of the selected search."""

    selected: ScaleTrajectory
    alternatives: tuple[ScaleTrajectory, ...]
    outcome_path: tuple[ScaleOutcomePoint, ...]
    known_at: AwareDatetime
    world_scope: _Text
    protected_minimum: FiniteFloat
    limits: tuple[str, ...]

    def require_current_limits(self) -> None:
        """Require explicit limitations for the served comparison, including source derivation."""
        if self.limits != _LIMITS:
            raise ValueError("capacity_candidate_review_limits_missing")


class CapacityCandidateHandoffScope(_Record):
    """Name the authenticated lease attempt that selected the candidate basis."""

    run_id: _Text
    control_run_id: _Text
    control_job_id: _Text
    control_job_attempt: Annotated[int, Field(strict=True, ge=1)]
    tenant_id: _Text
    cell_id: _Text


class CapacityCandidateHandoffRecord(CapacityCandidateHandoffScope):
    """Bound candidate work with exact model, source, framing, and N4 provenance."""

    authority_purpose: Literal["candidate_only"] = "candidate_only"
    proposal_ref: ArtifactRef
    framing_selection_ref: ArtifactRef
    framing_revision_ref: ArtifactRef
    frame_id: _Text
    frame_scope_ref: _Digest
    data_snapshot_ref: ArtifactRef
    search_ref: ArtifactRef
    selected_program_id: _Digest
    comparison: CapacityCandidateComparison


def _require_exact(ref: ArtifactRef, kind: str) -> None:
    if ref.kind != kind or ref.media_type != "application/json" or not ref.manifest_profile_sha256:
        raise ValueError("capacity_candidate_exact_input_required")


def _framing_root(
    selected: ProblemFramingReadback,
    read: Callable[[ArtifactRef], ProblemFramingReadback],
    roots: dict[_FramingView, ArtifactRef],
) -> ArtifactRef:
    path = []
    current = selected
    while True:
        key = artifacts.artifact_ref_identity_key(current.revision_ref)
        if key in roots:
            root = roots[key]
            break
        path.append(key)
        revision = current.revision
        previous_ref = revision.submission.previous_revision_ref
        if previous_ref is None:
            if revision.revision_number != 1 or revision.change != "initial":
                raise ValueError("capacity_candidate_framing_lineage_invalid")
            root = current.revision_ref
            break
        parent = read(previous_ref)
        if (
            parent.revision.revision_number + 1 != revision.revision_number
            or parent.revision.actor_subject != revision.actor_subject
            or parent.revision.original_question != revision.original_question
            or parent.revision.original_language != revision.original_language
        ):
            raise ValueError("capacity_candidate_framing_lineage_invalid")
        current = parent
    roots.update(dict.fromkeys(path, root))
    return root


def _capacity_frame_for_model(
    store: ArtifactStore,
    *,
    model_ref: ArtifactRef,
    framing: ProblemFramingSelectionRequest,
    snapshot_ref: ArtifactRef,
    tenant_id: str,
    cell_id: str,
) -> ProblemFramingDraft:
    from polisyos.core.contracts import ModelInputPortDeclaration

    _require_exact(model_ref, "ir.ncm_spec")
    _require_exact(snapshot_ref, "fabric.data_snapshot")
    frames = ProblemFramingRepository(store)
    read_framing = partial(frames.read, tenant_id=tenant_id, cell_id=cell_id)
    selected = read_framing(framing.revision_ref)
    if selected.frame_scope_refs.get(framing.frame_id) != framing.frame_scope_ref:
        raise ValueError("capacity_candidate_frame_scope_changed")
    frame = next(
        frame for frame in selected.revision.submission.frames if frame.frame_id == framing.frame_id
    )
    declared = frame.capacity_profile
    if frame.capacity_parameters is None or declared is None:
        raise ValueError("capacity_candidate_frame_parameters_missing")
    if str(model_ref.artifact_id) != declared.model_artifact_id:
        raise ValueError("capacity_candidate_assumption_profile_changed")
    model_inputs = store.get_manifest(model_ref).inputs
    roots: dict[_FramingView, ArtifactRef] = {}
    selected_root = _framing_root(selected, read_framing, roots)
    snapshots = []
    port_edges = []
    frame_edges = []
    for edge in model_inputs:
        if edge.manifest_profile_sha256 is None:
            raise ValueError("capacity_candidate_model_input_profile_required")
        manifest = resolve_manifest_by_profile(
            store, edge.artifact_id, edge.manifest_profile_sha256
        )
        identity = (
            str(edge.artifact_id),
            manifest.kind,
            manifest.media_type,
            edge.manifest_profile_sha256,
        )
        if manifest.kind == snapshot_ref.kind:
            snapshots.append(identity)
        elif manifest.kind == ModelInputPortDeclaration.ARTIFACT_KIND:
            # The scale owner resolves the selected profile and reconciles
            # the complete contract on both execution and replay.
            if edge.role != "model_input_ports" or not declared.observed_inputs:
                raise ValueError("capacity_candidate_model_input_outside_source_basis")
            port_edges.append(identity)
        elif manifest.kind == framing.revision_ref.kind:
            relative = read_framing(
                ArtifactRef(
                    artifact_id=edge.artifact_id,
                    kind=manifest.kind,
                    media_type=manifest.media_type,
                    manifest_profile_sha256=edge.manifest_profile_sha256,
                ),
            )
            if _framing_root(relative, read_framing, roots) != selected_root:
                raise ValueError("capacity_candidate_model_framing_family_changed")
            frame_edges.append(identity)
        else:
            raise ValueError("capacity_candidate_model_input_outside_source_basis")
    expected_ports = (
        []
        if declared.input_ports_ref is None
        else [artifacts.artifact_ref_identity_key(declared.input_ports_ref)]
    )
    if port_edges != expected_ports:
        raise ValueError("capacity_candidate_input_ports_changed")
    if snapshots != [artifacts.artifact_ref_identity_key(snapshot_ref)]:
        raise ValueError("capacity_candidate_snapshot_binding_changed")
    frame_identity = artifacts.artifact_ref_identity_key(framing.revision_ref)
    if frame_identity not in frame_edges:
        raise ValueError("capacity_candidate_frame_binding_missing")
    return frame


def _require_declared_profile(frame: ProblemFramingDraft, profile: ScaleProfile) -> None:
    declared = frame.capacity_profile
    if declared is None:
        raise ValueError("capacity_candidate_frame_parameters_missing")
    population_ids = {population.population_id for population in frame.target_population}
    declared_population_outcomes = tuple(
        sorted(
            (item.period, item.metric_id, item.population_id)
            for item in declared.population_outcomes
        )
    )
    profile_population_outcomes = tuple(
        sorted(
            (point.period, item.metric_id, item.population_id)
            for point in profile.outcome_path
            for item in point.population_outcomes
        )
    )
    if len(population_ids) > 1 or declared_population_outcomes or profile_population_outcomes:
        bound_population_ids = {
            population_id for _, _, population_id in profile_population_outcomes
        }
        if (
            bound_population_ids != population_ids
            or not declared_population_outcomes
            or declared_population_outcomes != profile_population_outcomes
        ):
            raise ValueError("capacity_candidate_population_outcome_binding_required")
    if (
        profile.world_scope != declared.world_scope
        or profile.known_at != declared.known_at
        or Decimal(str(profile.protected_minimum)) != declared.protected_minimum
        or {
            key: artifacts.artifact_ref_identity_key(ref)
            for key, ref in declared.observed_inputs.items()
        }
        != {
            item.variable: artifacts.artifact_ref_identity_key(item.occurrence_ref)
            for item in profile.observations
        }
        or declared.evidence
        != {
            key: Decimal(str(value))
            for key, value in profile.evidence.items()
            if key not in declared.observed_inputs
        }
        or declared.outcome_path
        != tuple((item.period, item.overall, item.protected) for item in profile.outcome_path)
        or frame.outcome.target_variable
        not in (profile.outcome_path[-1].overall, profile.outcome_path[-1].protected)
    ):
        raise ValueError("capacity_candidate_assumption_profile_changed")


def _complete_trajectories(
    store: ArtifactStore, search_ref: ArtifactRef, profile: ScaleProfile
) -> dict[str, ScaleTrajectory]:
    search = read_search_scale(store, search_ref)
    if search.status != "complete" or search.profile != profile:
        raise ValueError("capacity_candidate_search_unreconciled")
    return {
        program_id: artifacts.validate_core_model_json_artifact(ScaleTrajectory, store, ref)
        for program_id, ref in sorted(search.terminal_results.items())
    }


def _require_measured_alternatives(
    frame: ProblemFramingDraft, proposals: tuple[ScaleProposal, ...]
) -> None:
    """Keep every comparison on declared levers and bind exactly one chosen arm."""
    allowed = {lever.target_slot for lever in frame.candidate_lever_space.candidate_levers}
    seen: set[tuple[tuple[str, float], ...]] = set()
    matches = 0
    for proposal in proposals:
        key = tuple(sorted(proposal.do.items()))
        if not proposal.do.keys() <= allowed or key in seen:
            raise ValueError("capacity_candidate_invalid_alternative")
        seen.add(key)
        if {name: Decimal(str(value)) for name, value in key} == frame.capacity_parameters:
            matches += 1
    if matches != 1:
        raise ValueError("capacity_candidate_arm_scope_changed")


def prepare_measured_capacity_candidate(
    store: ArtifactStore,
    *,
    preparation: CapacityCandidatePreparation,
    framing: ProblemFramingSelectionRequest,
    snapshot_ref: ArtifactRef,
    tenant_id: str,
    cell_id: str,
) -> CapacityCandidateSelection:
    """Run a bounded local comparison from the selected frame and historical cells.

    The frame declares each variable assignment. The search owner replays the
    selected cells before calculation and on read. The result is a candidate
    under declared equations, with no source-currentness or policy authority.
    """
    from polisyos.core.contracts import (
        FabricMeasurementOccurrence,
        load_scoped_measurement_occurrence,
    )
    from polisyos.scientist.policy_design import FiniteProgramBudget

    frame = _capacity_frame_for_model(
        store,
        model_ref=preparation.model_ref,
        framing=framing,
        snapshot_ref=snapshot_ref,
        tenant_id=tenant_id,
        cell_id=cell_id,
    )
    declared = frame.capacity_profile
    if declared is None or not declared.observed_inputs:
        raise ValueError("capacity_candidate_observation_required")
    _require_measured_alternatives(frame, preparation.proposals)
    bindings: list[ScaleObservation] = []
    for variable, ref in sorted(declared.observed_inputs.items()):
        occurrence = load_scoped_measurement_occurrence(store, ref)
        if not isinstance(occurrence, FabricMeasurementOccurrence):
            raise ValueError("capacity_candidate_fabric_capture_required")
        source = occurrence.source_selection
        bindings.append(
            ScaleObservation(
                variable=variable,
                occurrence_ref=ref,
                semantic_definition_ref=source.declared_source_definition_ref,
                representation_ref=source.declared_source_representation_ref,
                unit_id=source.canonical_unit,
                scope=source.source_scope,
            )
        )
    size = len(preparation.proposals)
    profile = ScaleProfile(
        world_scope=declared.world_scope,
        model_ref=preparation.model_ref,
        known_at=declared.known_at,
        evidence={name: float(value) for name, value in declared.evidence.items()},
        protected_minimum=float(declared.protected_minimum),
        seed=preparation.seed,
        outcome_path=tuple(
            ScaleOutcomePoint(
                period=period,
                overall=overall,
                protected=protected,
                population_outcomes=tuple(
                    ScalePopulationOutcome(
                        metric_id=item.metric_id, population_id=item.population_id
                    )
                    for item in declared.population_outcomes
                    if item.period == period
                ),
            )
            for period, overall, protected in declared.outcome_path
        ),
        budget=FiniteProgramBudget(
            joint_trials=size, work_units=size, wall_seconds=preparation.wall_seconds
        ),
        tariff_microcredits_per_attempt=preparation.tariff_microcredits_per_attempt,
    )
    profile = bind_scale_observations(store, profile, observations=tuple(bindings))
    _require_declared_profile(frame, profile)
    request = SearchScaleRequest(profile=profile, proposals=preparation.proposals)
    search_ref = execute_search_scale(store, request)
    trajectories = _complete_trajectories(store, search_ref, profile)
    for program_id, trajectory in trajectories.items():
        if frame.capacity_parameters == {
            key: Decimal(str(value)) for key, value in trajectory.do.items()
        }:
            return CapacityCandidateSelection(search_ref=search_ref, selected_program_id=program_id)
    raise ValueError("capacity_candidate_arm_scope_changed")


def resolve_capacity_candidate_comparison(
    store: ArtifactStore,
    *,
    selection: CapacityCandidateSelection,
    framing: ProblemFramingSelectionRequest,
    snapshot_ref: ArtifactRef,
    tenant_id: str,
    cell_id: str,
) -> CapacityCandidateComparison:
    """Reconcile one source-bound search and check its arm against the selected frame."""
    comparison, _ = _resolve_comparison_and_basis(
        store,
        selection=selection,
        framing=framing,
        snapshot_ref=snapshot_ref,
        tenant_id=tenant_id,
        cell_id=cell_id,
    )
    return comparison


def _resolve_comparison_and_basis(
    store: ArtifactStore,
    *,
    selection: CapacityCandidateSelection,
    framing: ProblemFramingSelectionRequest,
    snapshot_ref: ArtifactRef,
    tenant_id: str,
    cell_id: str,
) -> tuple[CapacityCandidateComparison, CapacityMeasurementBasis]:
    """Use one replay for both the persisted comparison and the served input counts."""
    _require_exact(selection.search_ref, _SEARCH_KIND)
    request = read_search_scale_request(store, selection.search_ref)
    profile = request.profile
    if request.reuse_from is not None:
        raise ValueError("capacity_candidate_predecessor_outside_source_basis")
    frame = _capacity_frame_for_model(
        store,
        model_ref=profile.model_ref,
        framing=framing,
        snapshot_ref=snapshot_ref,
        tenant_id=tenant_id,
        cell_id=cell_id,
    )
    _require_declared_profile(frame, profile)
    if profile.observations:
        _require_measured_alternatives(frame, request.proposals)
    trajectories = _complete_trajectories(store, selection.search_ref, profile)
    arm = trajectories.pop(selection.selected_program_id, None)
    if arm is None or frame.capacity_parameters != {
        key: Decimal(str(value)) for key, value in arm.do.items()
    }:
        raise ValueError("capacity_candidate_arm_scope_changed")
    if frame.capacity_profile is None:
        raise ValueError("capacity_candidate_frame_parameters_missing")
    measured = len(profile.observations)
    basis = CapacityMeasurementBasis(
        mode=(
            "assumptions_only"
            if not measured
            else "declared_inputs_matched"
            if frame.capacity_profile.input_ports_ref is not None
            else "author_assignment"
        ),
        measured_input_count=measured,
        assumed_input_count=len(profile.evidence) - measured,
        equation_derivation="not_established",
        source_currentness="not_established",
    )
    return CapacityCandidateComparison(
        selected=arm,
        alternatives=tuple(trajectories.values()),
        outcome_path=profile.outcome_path,
        known_at=profile.known_at,
        world_scope=profile.world_scope,
        protected_minimum=profile.protected_minimum,
        limits=_LIMITS,
    ), basis


def _selected_proposal_frame(
    store: ArtifactStore,
    owner: CapacityCandidateHandoffScope,
    proposal_ref: ArtifactRef,
    framing: ProblemFramingSelectionRequest,
) -> ArtifactRef:
    from polisyos.runtime.quality.generation_source import (
        GenerationSourceRepository,
        N4CandidateProposalLocator,
        N4CandidateProposalRecordV3,
    )

    _require_exact(proposal_ref, _PROPOSAL_KIND)
    frames = ProblemFramingRepository(store)
    revision = frames.read(
        framing.revision_ref, tenant_id=owner.tenant_id, cell_id=owner.cell_id
    ).revision
    proposal = GenerationSourceRepository(store).load_candidate_proposal_for_served_job(
        N4CandidateProposalLocator(artifact_ref=proposal_ref),
        job_id=owner.control_job_id,
        run_id=owner.control_run_id,
        tenant_id=owner.tenant_id,
        cell_id=owner.cell_id,
        raw_request=revision.submission.question,
    )
    if (
        type(proposal) is not N4CandidateProposalRecordV3
        or proposal.core_run_id != owner.run_id
        or proposal.control_job_attempt != owner.control_job_attempt
    ):
        raise ValueError("capacity_candidate_proposal_owner_changed")
    from polisyos.runtime.quality.program_composition import candidate_program_review

    if candidate_program_review(proposal.problem) is not None:
        raise ValueError("capacity_candidate_program_review_required")
    frame_ref = problem_framing_selection_ref(proposal.problem)
    if frame_ref is None:
        raise ValueError("capacity_candidate_proposal_framing_missing")
    problem = frames.read_selected_problem(
        frame_ref,
        tenant_id=owner.tenant_id,
        cell_id=owner.cell_id,
        job_id=owner.control_job_id,
        run_id=owner.control_run_id,
    )
    if (
        problem.candidate_lever_space != proposal.problem.candidate_lever_space
        or candidate_program_review(problem) is not None
    ):
        raise ValueError("capacity_candidate_program_frame_changed")
    current_frame = problem.nl_provenance.source_context[FRAMING_CONTEXT_KEY]
    if (
        framing.frame_id != problem.design_problem_id
        or framing.frame_scope_ref != current_frame["frame_scope_ref"]
        or framing.revision_ref != ArtifactRef.model_validate(current_frame["revision_ref"])
    ):
        raise ValueError("capacity_candidate_proposal_framing_changed")
    return frame_ref


def _edges(record: CapacityCandidateHandoffRecord) -> list[artifacts.InputRef]:
    return [
        artifacts.input_ref_from_artifact_ref(ref, role=role)
        for role, ref in (
            ("n4_proposal", record.proposal_ref),
            ("framing_selection", record.framing_selection_ref),
            ("framing_revision", record.framing_revision_ref),
            ("data_snapshot", record.data_snapshot_ref),
            ("search_scale", record.search_ref),
        )
    ]


def persist_capacity_candidate_handoff(
    store: ArtifactStore,
    *,
    selection: CapacityCandidateSelection,
    framing: ProblemFramingSelectionRequest,
    snapshot_ref: ArtifactRef,
    owner: CapacityCandidateHandoffScope,
    proposal_ref: ArtifactRef,
) -> ArtifactRef:
    """Persist a candidate comparison only after reconciling its exact source and proposal."""
    comparison = resolve_capacity_candidate_comparison(
        store,
        selection=selection,
        framing=framing,
        snapshot_ref=snapshot_ref,
        tenant_id=owner.tenant_id,
        cell_id=owner.cell_id,
    )
    record = CapacityCandidateHandoffRecord(
        **owner.model_dump(),
        proposal_ref=proposal_ref,
        framing_selection_ref=_selected_proposal_frame(store, owner, proposal_ref, framing),
        framing_revision_ref=framing.revision_ref,
        frame_id=framing.frame_id,
        frame_scope_ref=framing.frame_scope_ref,
        data_snapshot_ref=snapshot_ref,
        search_ref=selection.search_ref,
        selected_program_id=selection.selected_program_id,
        comparison=comparison,
    )
    return store.put_json(
        record.model_dump(mode="json"),
        artifacts.ArtifactWriteOptions(
            kind=CAPACITY_CANDIDATE_HANDOFF_KIND,
            media_type="application/json",
            schema=_SCHEMA,
            producer=_PRODUCER,
            inputs=_edges(record),
            tenant_context=artifacts.ArtifactTenantContextInfo(
                tenant_id=owner.tenant_id,
                cell_id=owner.cell_id,
            ),
        ),
        canon_spec=_CANON,
        return_selected_profile=True,
    )


def read_capacity_candidate_binding(
    store: ArtifactStore, terminal: TerminalCoreRunSource, ref: ArtifactRef
) -> CapacityCandidateHandoffRecord:
    """Verify the attempt, exact output denominator, and binding artifact envelope."""
    from polisyos.runtime.http.services.adapters.core_run import derive_control_job_core_run_id

    _require_exact(ref, CAPACITY_CANDIDATE_HANDOFF_KIND)
    manifest, _ = artifacts.read_core_manifest_profile(store, ref)
    legacy = manifest.artifact_schema == _LEGACY_SCHEMA and manifest.producer == _LEGACY_PRODUCER
    previous = (
        manifest.artifact_schema == _PREVIOUS_SCHEMA and manifest.producer == _PREVIOUS_PRODUCER
    )
    current = manifest.artifact_schema == _SCHEMA and manifest.producer == _PRODUCER
    if not (legacy or previous or current):
        raise ValueError("capacity_candidate_receipt_owner_changed")
    record = artifacts.validate_core_model_json_artifact(CapacityCandidateHandoffRecord, store, ref)
    population_fields_declared = any(
        "population_values" in trajectory.model_fields_set
        for trajectory in (
            record.comparison.selected,
            *record.comparison.alternatives,
        )
    ) or any(
        "population_outcomes" in point.model_fields_set for point in record.comparison.outcome_path
    )
    if not current and population_fields_declared:
        raise ValueError("capacity_candidate_legacy_population_outcomes_forbidden")
    if record.comparison.limits != (_LEGACY_LIMITS if legacy else _LIMITS):
        raise ValueError("capacity_candidate_retained_limits_changed")
    if (
        terminal.manifest.status != "ok"
        or terminal.manifest.outputs != [record.proposal_ref, ref]
        or record.data_snapshot_ref not in terminal.manifest.inputs
        or record.search_ref not in terminal.manifest.inputs
        or terminal.manifest.control_job_id != record.control_job_id
        or (terminal.run_id, terminal.tenant_id, terminal.cell_id)
        != (record.run_id, record.tenant_id, record.cell_id)
        or derive_control_job_core_run_id(
            job_id=record.control_job_id,
            control_run_id=record.control_run_id,
            attempt=record.control_job_attempt,
        )
        != terminal.run_id
        or manifest.tenant_context
        != artifacts.ArtifactTenantContextInfo(tenant_id=record.tenant_id, cell_id=record.cell_id)
        or manifest.inputs != _edges(record)
    ):
        raise ValueError("capacity_candidate_terminal_binding_changed")
    return record


def read_capacity_candidate_handoff(
    store: ArtifactStore, terminal: TerminalCoreRunSource, ref: ArtifactRef
) -> CapacityCandidateHandoffRecord:
    """Independently reopen the proposal, exact scope, and the numerical source."""
    record, _ = read_capacity_candidate_projection(store, terminal, ref)
    return record


def read_capacity_candidate_projection(
    store: ArtifactStore, terminal: TerminalCoreRunSource, ref: ArtifactRef
) -> tuple[CapacityCandidateHandoffRecord, CapacityMeasurementBasis]:
    """Read the bound record and derive its presentation from the same verified inputs."""
    record = read_capacity_candidate_binding(store, terminal, ref)
    framing = ProblemFramingSelectionRequest(
        revision_ref=record.framing_revision_ref,
        frame_id=record.frame_id,
        frame_scope_ref=record.frame_scope_ref,
    )
    if record.framing_selection_ref != _selected_proposal_frame(
        store, record, record.proposal_ref, framing
    ):
        raise ValueError("capacity_candidate_framing_selection_changed")
    comparison, basis = _resolve_comparison_and_basis(
        store,
        framing=framing,
        snapshot_ref=record.data_snapshot_ref,
        selection=CapacityCandidateSelection(
            search_ref=record.search_ref,
            selected_program_id=record.selected_program_id,
        ),
        tenant_id=record.tenant_id,
        cell_id=record.cell_id,
    )
    # The binding reader has already required the exact historical limitations.
    # Reconcile every numerical field before exposing today's interpretation.
    if comparison.model_copy(update={"limits": record.comparison.limits}) != record.comparison:
        raise ValueError("capacity_candidate_comparison_changed")
    return record.model_copy(update={"comparison": comparison}), basis
