"""Run and reconcile finite search workloads against selected Foundry model traces."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC
from decimal import Decimal
from graphlib import TopologicalSorter
from math import isfinite
from time import monotonic_ns, process_time_ns
from typing import TYPE_CHECKING, Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, FiniteFloat, model_validator

from polisyos.core.artifacts import (
    ArtifactRef,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
    resolve_manifest_by_profile,
    validate_core_model_json_artifact,
)
from polisyos.core.canon import CanonSpec, content_hash, to_canonical_bytes
from polisyos.core.contracts import (
    ModelInputScope,
    ScopedMeasurementOccurrenceRef,
    VariableRepresentationRef,
    VariableSemanticDefinitionRef,
)
from polisyos.foundry.methods.causal import NCMEngineMethod
from polisyos.ir import NCMSpec, NCMSpecRef, load_ncm_spec_default_view
from polisyos.scientist.policy_design import (
    FiniteProgramAxis,
    FiniteProgramBudget,
    FiniteProgramCandidate,
    FiniteProgramLegacyHistory,
    FiniteProgramOutcome,
    FiniteProgramRun,
    finite_program_schedule,
    frontier_for_trials,
    run_finite_program_search,
)

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactStore, InputRef

_CANON = CanonSpec(forbid_floats=False)
_VERSION = "1.0"
_PRODUCER = ProducerInfo(component=__name__, version=_VERSION)
_V2 = "2.0"
_PRODUCER_V2 = ProducerInfo(component=__name__, version=_V2)
_MODEL_ID = "selected_model"
_STRATEGY = "coverage_reserved"
_Text = Annotated[str, Field(min_length=1, max_length=200)]
_Count = Annotated[int, Field(strict=True, ge=0)]
_Positive = Annotated[int, Field(strict=True, gt=0)]
_Selector = Annotated[str, Field(pattern=r"^sha256:[a-f0-9]{64}$")]


class _ScaleModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ScalePopulationOutcome(_ScaleModel):
    """Declare one numerical output for one framed population.

    The binding records a candidate author's mapping. It does not independently
    prove that a model output measures the named population.
    """

    metric_id: _Text
    population_id: _Text


class ScaleOutcomePoint(_ScaleModel):
    """Map one period to aggregate, protected, and population-bound outcomes."""

    period: _Positive
    overall: _Text
    protected: _Text
    population_outcomes: tuple[ScalePopulationOutcome, ...] = Field(
        default_factory=tuple, exclude_if=lambda value: not value
    )

    @model_validator(mode="after")
    def _validate_population_bindings(self) -> Self:
        """Keep an optional explicit mapping from outputs to framed populations."""
        if not self.population_outcomes:
            return self
        metric_ids = tuple(item.metric_id for item in self.population_outcomes)
        population_ids = tuple(item.population_id for item in self.population_outcomes)
        if (
            len(set(metric_ids)) != len(metric_ids)
            or len(set(population_ids)) != len(population_ids)
            or set(metric_ids).intersection({self.overall, self.protected})
        ):
            raise ValueError("scale_outcome_population_outputs_must_be_distinct_from_aggregate")
        ordered = tuple(
            sorted(self.population_outcomes, key=lambda item: (item.metric_id, item.population_id))
        )
        return (
            self
            if ordered == self.population_outcomes
            else self.model_copy(update={"population_outcomes": ordered})
        )


class ScaleObservation(_ScaleModel):
    """Map one raw measurement to a candidate input under a declared meaning.

    Replaying the cell proves its value, not the assignment to the model, the
    structural equations, or permission to use the result as evidence.
    """

    variable: _Text
    occurrence_ref: ScopedMeasurementOccurrenceRef
    semantic_definition_ref: VariableSemanticDefinitionRef
    representation_ref: VariableRepresentationRef
    scope: ModelInputScope
    unit_id: _Text
    transform: Literal["identity"] = "identity"
    target_meaning: Literal["consumer_asserted"] = "consumer_asserted"
    source_currentness: Literal["not_established"] = "not_established"
    equation_derivation: Literal["not_established"] = "not_established"
    authority_purpose: Literal["candidate_simulation_input_only"] = (
        "candidate_simulation_input_only"
    )


class ScaleProfile(_ScaleModel):
    """Freeze the model, factual conditioning, budget and reported outcome window."""

    world_scope: _Text
    model_ref: ArtifactRef
    known_at: AwareDatetime
    evidence: dict[_Text, FiniteFloat]
    observations: tuple[ScaleObservation, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    outcome_path: tuple[ScaleOutcomePoint, ...] = Field(min_length=1, max_length=12)
    protected_minimum: FiniteFloat
    seed: Annotated[int, Field(strict=True, ge=0, le=2**32 - 1)]
    budget: FiniteProgramBudget
    attempts_per_program: Literal[1, 2] = 1
    tariff_microcredits_per_attempt: _Positive

    @model_validator(mode="after")
    def _check_periods(self) -> Self:
        variables = tuple(row.variable for row in self.observations)
        if variables != tuple(sorted(set(variables))) or not self.evidence.keys() >= set(variables):
            raise ValueError("scale_observation_variables_invalid")
        if len({str(row.occurrence_ref.artifact_id) for row in self.observations}) != len(
            variables
        ):
            raise ValueError("scale_observation_duplicate_occurrence")
        periods = tuple(point.period for point in self.outcome_path)
        if periods != tuple(sorted(set(periods))):
            raise ValueError("scale_outcome_periods_unordered")
        population_outcomes = tuple(point.population_outcomes for point in self.outcome_path)
        if any(population_outcomes):
            if not all(population_outcomes):
                raise ValueError("scale_outcome_population_outputs_must_be_stable_across_periods")
            mapping_keys = tuple(
                tuple(sorted(item.population_id for item in period_outcomes))
                for period_outcomes in population_outcomes
            )
            if any(item != mapping_keys[0] for item in mapping_keys[1:]):
                raise ValueError("scale_outcome_population_outputs_must_be_stable_across_periods")
        if self.budget.wall_seconds is None:
            raise ValueError("scale_wall_clock_limit_required")
        return self


class ScaleProposal(_ScaleModel):
    """One submitted intervention, with a label free to vary under deduplication."""

    label: _Text
    do: dict[_Text, FiniteFloat] = Field(min_length=1, max_length=24)
    resource_units: _Count


class SearchScaleRequest(_ScaleModel):
    """Run a selected candidate-only finite profile and optionally reuse exact witnesses."""

    profile: ScaleProfile
    proposals: tuple[ScaleProposal, ...] = Field(min_length=2, max_length=8_192)
    reuse_from: ArtifactRef | None = None


class ScaleGeneratorRow(_ScaleModel):
    """Trace one input occurrence to its semantic program and causal dependency slice."""

    input_index: _Count
    candidate_id: _Selector
    mechanism_id: _Selector
    graph_shape: Literal["connected", "modular", "single"]
    dependency_edges: tuple[tuple[_Text, _Text], ...]
    admitted: bool
    reason: _Text | None = None


class ScaleTrajectory(_ScaleModel):
    """Retain one exact world realization emitted by the Foundry engine."""

    request_key: _Selector
    candidate_id: _Selector
    do: dict[_Text, FiniteFloat]
    values: tuple[tuple[FiniteFloat, FiniteFloat], ...]
    population_values: tuple[dict[_Text, FiniteFloat], ...] = Field(
        default_factory=tuple, exclude_if=lambda value: not value
    )
    engine: _Text
    actual_worlds: Literal[1]
    actual_draws: Literal[1]


class ScaleAttempt(_ScaleModel):
    """Record an actual numerical dispatch and its terminal state."""

    sequence: _Positive
    candidate_id: _Selector
    attempt: _Positive
    terminal: Literal["completed", "interrupted"]
    wall_ns: _Count
    cpu_ns: _Count
    result_ref: ArtifactRef | None = None


class _ScaleCalculations(_ScaleModel):
    attempts: tuple[ScaleAttempt, ...]
    cache_reads: dict[_Selector, ArtifactRef]


class _ScalePlan(_ScaleModel):
    cheap_order: tuple[_Selector, ...]
    scheduled: tuple[_Selector, ...]


class _ScaleOutput(_ScaleModel):
    run: FiniteProgramRun
    frontier: tuple[_Selector, ...]


class _ScaleSelection(_ScaleModel):
    request: ArtifactRef
    generated: ArtifactRef
    planned: ArtifactRef
    calculated: ArtifactRef
    received: ArtifactRef

    def sources(self) -> dict[str, ArtifactRef]:
        return {name: getattr(self, name) for name in type(self).model_fields}


class SearchScaleCounts(_ScaleModel):
    """Count logical programs, observed physical work and reconciled reader output."""

    proposals: _Count
    unique_programs: _Count
    admitted_programs: _Count
    excluded_programs: _Count
    scheduled_programs: _Count
    completed_new_trajectories: _Count
    repeated_attempts: _Count
    interrupted_attempts: _Count
    cache_reads: _Count
    deferred_programs: _Count
    confirmed_infeasible: _Count
    confirmed_feasible: _Count
    frontier_programs: _Count
    first_feasible_ns: _Count | None = None
    reader_programs: _Count
    physical_attempts: _Count
    physical_cost_microcredits: _Count
    wall_ns: _Count
    calculator_cpu_ns: _Count


class SearchScaleRead(_ScaleModel):
    """Expose rederived counts and the exact primary evidence selected by the reader."""

    result_ref: ArtifactRef
    status: Literal["complete", "limited", "unreconciled", "legacy_history_only"]
    authority: Literal["candidate_only"] = "candidate_only"
    profile: ScaleProfile | None = None
    source_refs: dict[str, ArtifactRef]
    counts: SearchScaleCounts | None = None
    topology: dict[str, int] = Field(default_factory=dict)
    terminal_results: dict[_Selector, ArtifactRef] = Field(default_factory=dict)
    frontier: tuple[_Selector, ...] = ()
    legacy_history: FiniteProgramLegacyHistory | None = None
    reason: str


@dataclass(frozen=True, slots=True)
class _Basis:
    model: NCMSpec
    rows: tuple[ScaleGeneratorRow, ...]
    programs: dict[str, ScaleProposal]
    candidates: tuple[FiniteProgramCandidate, ...]


@dataclass(frozen=True, slots=True)
class _Verified:
    request: SearchScaleRequest
    basis: _Basis
    output: _ScaleOutput
    measured: _ScaleCalculations
    terminals: dict[str, ArtifactRef]


class _ScaleRefusalError(ValueError):
    """Name a reconciliation failure without turning it into a supported count."""


def _refuse(condition: bool, reason: str) -> None:
    if not condition:
        raise _ScaleRefusalError(reason)


def _digest(payload: object) -> str:
    return content_hash(to_canonical_bytes(payload, _CANON), prefix=True)


def _kind(role: str) -> str:
    return f"runtime.quality.search_scale.{role}"


def _edges(refs: dict[str, ArtifactRef]) -> list[InputRef]:
    return [input_ref_from_artifact_ref(ref, role=role) for role, ref in refs.items()]


def _put(
    store: ArtifactStore,
    role: str,
    value: object,
    refs: dict[str, ArtifactRef],
) -> ArtifactRef:
    kind = _kind(role)
    use_v2 = (
        role == "received"
        or (
            role == "request"
            and isinstance(value, SearchScaleRequest)
            and (
                bool(value.profile.observations)
                or any(point.population_outcomes for point in value.profile.outcome_path)
            )
        )
        or (
            role == "trajectory"
            and isinstance(value, ScaleTrajectory)
            and bool(value.population_values)
        )
    )
    version = _V2 if use_v2 else _VERSION
    producer = _PRODUCER_V2 if use_v2 else _PRODUCER
    return store.put_json(
        value,
        PutOptions(
            kind=kind,
            media_type="application/json",
            schema=SchemaInfo(name=kind, version=version),
            producer=producer,
            inputs=_edges(refs),
        ),
        canon_spec=_CANON,
        return_selected_profile=True,
    )


def _read[ValueT: BaseModel](
    store: ArtifactStore,
    role: str,
    ref: ArtifactRef,
    model: type[ValueT],
    refs: dict[str, ArtifactRef] | None = None,
) -> ValueT:
    kind = _kind(role)
    _refuse(
        ref.kind == kind
        and ref.media_type == "application/json"
        and ref.manifest_profile_sha256 is not None,
        f"scale_{role}_not_selected",
    )
    manifest = store.get_manifest(ref)
    admitted_versions = (
        ((SchemaInfo(name=kind, version=_VERSION), _PRODUCER),)
        if role not in {"received", "request", "trajectory"}
        else (
            (SchemaInfo(name=kind, version=_VERSION), _PRODUCER),
            (SchemaInfo(name=kind, version=_V2), _PRODUCER_V2),
        )
    )
    _refuse(
        (manifest.artifact_schema, manifest.producer) in admitted_versions
        and (refs is None or (manifest.inputs or []) == _edges(refs)),
        f"scale_{role}_source_mismatch",
    )
    if role == "request":
        request = validate_core_model_json_artifact(model, store, ref)
        needs_v2 = isinstance(request, SearchScaleRequest) and (
            bool(request.profile.observations)
            or any(point.population_outcomes for point in request.profile.outcome_path)
        )
        _refuse(
            isinstance(request, SearchScaleRequest)
            and needs_v2 == (manifest.producer == _PRODUCER_V2),
            "scale_request_observation_version_mismatch",
        )
        return request
    return model.model_validate(load_core_json_artifact(store, ref))


def _legacy_received_history(
    store: ArtifactStore,
    selected: _ScaleSelection,
) -> tuple[FiniteProgramLegacyHistory, str] | None:
    """Retain a v1 run with pre-screen rows without assigning current status meaning."""
    ref = selected.received
    kind = _kind("received")
    manifest = store.get_manifest(ref)
    if (
        not store.verify(ref).ok
        or ref.kind != kind
        or ref.media_type != "application/json"
        or ref.manifest_profile_sha256 is None
        or manifest.artifact_schema != SchemaInfo(name=kind, version=_VERSION)
        or manifest.producer != _PRODUCER
        or (manifest.inputs or [])
        != _edges({"planned": selected.planned, "calculated": selected.calculated})
    ):
        return None
    payload = load_core_json_artifact(store, ref)
    if not isinstance(payload, dict):
        return None
    run = payload.get("run")
    if not isinstance(run, dict) or not isinstance(run.get("trials"), list):
        return None
    legacy_rows = [
        row
        for row in run["trials"]
        if isinstance(row, dict)
        and row.get("status") == "infeasible"
        and row.get("joint_result_ref") is None
    ]
    if not legacy_rows:
        return None
    history = FiniteProgramLegacyHistory(
        source_schema=f"{kind}@{_VERSION}",
        artifact_payload=payload,
    )
    try:
        request = _read_request(store, selected.request)
        basis = _basis(store, request)
        generated = _read(
            store, "generated", selected.generated, _Generated, {"request": selected.request}
        )
        if generated.rows != basis.rows:
            return history, "scale_legacy_exclusion_replay_mismatch"
        planned = _read(
            store, "planned", selected.planned, _ScalePlan, {"generated": selected.generated}
        )
        expected_plan = _select_plan(basis, request.profile)
        expected_trials = tuple(
            (row.candidate_id, row.mechanism_id, row.cheap_score, row.protected_exposures)
            for row in basis.candidates
        )
        actual_trials = tuple(
            (
                row.get("candidate_id"),
                row.get("mechanism_id"),
                row.get("cheap_score"),
                tuple(row.get("protected_exposures", ())),
            )
            for row in run["trials"]
            if isinstance(row, dict)
        )
        if (
            planned != expected_plan
            or run.get("cheap_order") != list(expected_plan.cheap_order)
            or run.get("scheduled") != list(expected_plan.scheduled)
            or run.get("strategy") != _STRATEGY
            or run.get("budget") != request.profile.budget.model_dump(mode="json")
            or actual_trials != expected_trials
        ):
            return history, "scale_legacy_exclusion_replay_mismatch"
        candidates = {row.candidate_id: row for row in basis.candidates}
        scheduled = set(expected_plan.scheduled)
        if any(
            row.get("candidate_id") not in candidates
            or not candidates[row["candidate_id"]].exclusion_reasons
            or row["candidate_id"] in scheduled
            or row.get("reasons") != list(candidates[row["candidate_id"]].exclusion_reasons)
            or row.get("model_values")
            or row.get("work_units") != 0
            or row.get("cache_hit") is not False
            for row in legacy_rows
        ):
            return history, "scale_legacy_exclusion_replay_mismatch"
    except (KeyError, OSError, ValueError):
        return history, "scale_legacy_exclusion_replay_mismatch"
    return history, "scale_legacy_history_only"


class _Generated(_ScaleModel):
    rows: tuple[ScaleGeneratorRow, ...]


def _check_declared_observation_ports(
    store: ArtifactStore,
    declaration_ref: ArtifactRef,
    observations: tuple[ScaleObservation, ...],
) -> None:
    """Reconcile the complete measured-input set against the model's own ports.

    The scalar NCM path has an identity mapping, not an entity or period
    aggregation. Matching two declarations does not ground the equations.
    """
    from polisyos.core.contracts import (
        MeasurementBindingProfile,
        compare_measurement_representation_axes,
        load_model_input_port_declaration,
        load_variable_representation,
        verify_model_input_port_semantics,
    )

    declaration = load_model_input_port_declaration(store, declaration_ref)
    by_slot = {row.variable: row for row in observations}
    _refuse(
        len(declaration.ports) == len(observations) == len(by_slot)
        and {port.slot_id for port in declaration.ports} == by_slot.keys(),
        "scale_observation_port_set_mismatch",
    )
    for port in declaration.ports:
        row = by_slot[port.slot_id]
        _refuse(
            port.purpose == "simulation_input"
            and port.carrier == "method_input"
            and port.entity_axis_ref is None
            and port.period_step_profile is None
            and port.physical_encoding is not None
            and port.physical_encoding.shape == ()
            and port.physical_encoding.dtype == "float64",
            "scale_observation_port_carrier_unsupported",
        )
        _refuse(
            row.semantic_definition_ref == port.semantic_definition_ref
            and row.representation_ref == port.representation_ref
            and row.scope == port.scope
            and row.unit_id == port.unit_id,
            "scale_observation_port_semantics_mismatch",
        )
        target = verify_model_input_port_semantics(store, port)
        source = load_variable_representation(store, row.representation_ref)
        rules = validate_core_model_json_artifact(
            MeasurementBindingProfile, store, port.binding_profile_ref
        )
        compared, _optional, refused = compare_measurement_representation_axes(
            source, target, rules
        )
        _refuse(
            not refused and set(rules.required_axes).issubset(compared),
            "scale_observation_port_axes_mismatch",
        )


def _verify_model_inputs(
    store: ArtifactStore, model_ref: ArtifactRef, observations: tuple[ScaleObservation, ...]
) -> tuple[ArtifactRef, ...]:
    """Reopen declared model inputs and their Fabric data-owner bindings."""
    from polisyos.core.contracts import DataSnapshot, ModelInputPortDeclaration
    from polisyos.runtime.quality.data_snapshot_lineage import validate_data_snapshot_owner_lineage

    snapshots: list[ArtifactRef] = []
    ports_ref: ArtifactRef | None = None
    for edge in store.get_manifest(model_ref).inputs:
        profile = edge.manifest_profile_sha256
        manifest = (
            store.get_manifest(edge.artifact_id)
            if profile is None
            else resolve_manifest_by_profile(store, edge.artifact_id, profile)
        )
        if (
            manifest.kind == ModelInputPortDeclaration.ARTIFACT_KIND
            or edge.role == "model_input_ports"
        ):
            _refuse(
                ports_ref is None
                and profile is not None
                and edge.role == "model_input_ports"
                and manifest.kind == ModelInputPortDeclaration.ARTIFACT_KIND
                and manifest.media_type == ModelInputPortDeclaration.ARTIFACT_MEDIA_TYPE,
                "scale_observation_port_selection_invalid",
            )
            ports_ref = ArtifactRef(
                artifact_id=edge.artifact_id,
                kind=manifest.kind,
                media_type=manifest.media_type,
                manifest_profile_sha256=profile,
            )
            continue
        if manifest.kind != DataSnapshot.ARTIFACT_KIND:
            continue
        snapshot_ref = ArtifactRef(
            artifact_id=edge.artifact_id,
            kind=manifest.kind,
            media_type=manifest.media_type,
            manifest_profile_sha256=profile,
        )
        snapshot = validate_core_model_json_artifact(DataSnapshot, store, snapshot_ref)
        validate_data_snapshot_owner_lineage(store, snapshot_ref, snapshot)
        snapshots.append(snapshot_ref)
    if ports_ref is not None:
        _check_declared_observation_ports(store, ports_ref, observations)
    return tuple(snapshots)


def _observed_evidence(
    store: ArtifactStore,
    profile: ScaleProfile,
    observations: tuple[ScaleObservation, ...],
    snapshots: tuple[ArtifactRef, ...],
) -> dict[str, float]:
    """Reopen historical cells without fetching or asserting currentness."""
    from polisyos.core.artifacts import artifact_ref_identity_key
    from polisyos.core.contracts import (
        FabricMeasurementOccurrence,
        VariableSemanticDefinition,
        load_variable_representation,
    )
    from polisyos.data_forge.read_api import catalog

    _refuse(
        len(snapshots) == 1 and snapshots[0].manifest_profile_sha256 is not None,
        "scale_observation_selected_snapshot_required",
    )
    snapshot = snapshots[0]
    resolved: dict[str, float] = {}
    cells: set[tuple[str, int, str]] = set()
    for observation in observations:
        stored, replayed, source = catalog.replay_selected_scoped_measurement_facts(
            store, observation.occurrence_ref, allow_fabric_capture=True
        )
        if (
            not isinstance(stored, FabricMeasurementOccurrence)
            or stored != replayed
            or stored.source_selection != source
        ):
            raise _ScaleRefusalError("scale_observation_capture_mismatch")
        capture = stored.source_selection
        cell = (str(capture.payload_ref.artifact_id), capture.row.index, capture.row.value_field)
        _refuse(cell not in cells, "scale_observation_duplicate_cell")
        cells.add(cell)
        _refuse(
            artifact_ref_identity_key(capture.snapshot_ref) == artifact_ref_identity_key(snapshot)
            and capture.declared_source_definition_ref == observation.semantic_definition_ref
            and capture.declared_source_representation_ref == observation.representation_ref
            and capture.source_scope == observation.scope
            and capture.canonical_unit == observation.unit_id,
            "scale_observation_scope_mismatch",
        )
        definition = validate_core_model_json_artifact(
            VariableSemanticDefinition, store, observation.semantic_definition_ref
        )
        representation = load_variable_representation(store, observation.representation_ref)
        _refuse(
            capture.canonical_variable == f"{definition.namespace}.{definition.stable_id}"
            and representation.semantic_definition_ref == observation.semantic_definition_ref
            and representation.unit_id == observation.unit_id
            and representation.scale_to_unit == 1
            and representation.population_ref == observation.scope.population_ref
            and representation.aggregation == "identity"
            and all(store.verify(ref).ok for ref in definition.definition_evidence_refs),
            "scale_observation_definition_mismatch",
        )
        _refuse(
            observation.scope.period_end < profile.known_at.astimezone(UTC).date()
            and all(
                store.get_manifest(ref).created_at <= profile.known_at
                for ref in (
                    snapshot,
                    capture.measurement_root_ref,
                    capture.fetch_receipt_ref,
                    capture.payload_ref,
                )
            ),
            "scale_observation_not_yet_available",
        )
        exact = Decimal(stored.canonical_value)
        value = float(exact)
        _refuse(
            isfinite(value) and Decimal.from_float(value) == exact,
            "scale_observation_not_exactly_representable",
        )
        resolved[observation.variable] = value
    return resolved


def bind_scale_observations(
    store: ArtifactStore, profile: ScaleProfile, *, observations: tuple[ScaleObservation, ...]
) -> ScaleProfile:
    """Derive selected terms and keep all other inputs as declared assumptions.

    Args:
        store: Selected model and historical Fabric capture owner.
        profile: Candidate profile with only unobserved assumptions filled in.
        observations: Explicit inputs for the remaining variables.

    Returns:
        Profile with replayable selected cells and a complete factual vector.

    Raises:
        ValueError: A declaration is ambiguous, unavailable, or not reproducible.
    """
    profile = ScaleProfile.model_validate(profile.model_dump())
    _refuse(not profile.observations and bool(observations), "scale_observation_binding_conflict")
    ordered = tuple(sorted(observations, key=lambda row: row.variable))
    _refuse(
        not profile.evidence.keys() & {obs.variable for obs in ordered},
        "scale_observation_assumption_collision",
    )
    _refuse(
        profile.model_ref.kind == "ir.ncm_spec"
        and profile.model_ref.manifest_profile_sha256 is not None,
        "scale_model_not_selected",
    )
    snapshots = _verify_model_inputs(store, profile.model_ref, ordered)
    observed = _observed_evidence(store, profile, ordered, snapshots)
    selected = ScaleProfile.model_validate(
        {
            **profile.model_dump(),
            "evidence": profile.evidence | observed,
            "observations": [row.model_dump() for row in ordered],
        }
    )
    _graph(store, selected)
    return selected


def _graph(
    store: ArtifactStore, profile: ScaleProfile
) -> tuple[NCMSpec, dict[str, set[str]], set[str]]:
    ref = profile.model_ref
    _refuse(
        ref.kind == "ir.ncm_spec" and ref.manifest_profile_sha256 is not None,
        "scale_model_not_selected",
    )
    selected = NCMSpecRef.model_validate(ref.model_dump(mode="python"))
    model = load_ncm_spec_default_view(ensure_ir_artifact_store(store), selected)
    try:
        snapshots = _verify_model_inputs(store, ref, profile.observations)
        if profile.observations:
            observed = _observed_evidence(store, profile, profile.observations, snapshots)
            _refuse(
                all(profile.evidence[k] == value for k, value in observed.items()),
                "scale_observation_value_changed",
            )
    except _ScaleRefusalError:
        raise
    except (AttributeError, KeyError, OSError, TypeError, ValueError) as exc:
        raise _ScaleRefusalError("scale_model_input_unreadable") from exc
    equations = {row.variable: row for row in model.structural_equations}
    variables = set(model.endogenous_vars)
    _refuse(
        model.is_acyclic
        and model.scm_spec is None
        and len(equations) == len(model.structural_equations) == len(model.endogenous_vars)
        and variables == equations.keys() == profile.evidence.keys()
        and all(row.equation_type == "linear" and row.is_recursive for row in equations.values()),
        "scale_explicit_finite_linear_profile_required",
    )
    order = {node: tuple(equation.parents) for node, equation in equations.items()}
    _refuse(
        all(
            len(set(parents)) == len(parents) and set(parents) <= variables
            for parents in order.values()
        ),
        "scale_model_dependencies_invalid",
    )
    sorter = TopologicalSorter(order)
    sorter.prepare()
    for equation in equations.values():
        operands = equation.equation_params.get("coefficients", {})
        intercept = equation.equation_params.get("intercept", 0)
        _refuse(
            isinstance(operands, dict)
            and set(operands) <= set(equation.parents)
            and all(
                type(value) in (int, float) and isfinite(value)
                for value in (intercept, *operands.values())
            ),
            "scale_model_numeric_profile_invalid",
        )
    outcomes = {
        name
        for point in profile.outcome_path
        for name in (
            point.overall,
            point.protected,
            *(item.metric_id for item in point.population_outcomes),
        )
    }
    _refuse(outcomes <= variables, "scale_outcome_unavailable")
    target_slice: set[str] = set(outcomes)
    pending = list(target_slice)
    while pending:
        vertex = pending.pop()
        for parent in equations[vertex].parents:
            _refuse(parent in variables, "scale_parent_unavailable")
            if parent not in target_slice:
                target_slice.add(parent)
                pending.append(parent)
    children = {vertex: set() for vertex in target_slice}
    for vertex in target_slice:
        for parent in equations[vertex].parents:
            if float(equations[vertex].equation_params.get("coefficients", {}).get(parent, 0)) != 0:
                children[parent].add(vertex)
    return model, children, outcomes


def _reach(children: dict[str, set[str]], vertex: str) -> set[str]:
    shared: set[str] = set()
    waiting = list(children.get(vertex, ()))
    while waiting:
        child = waiting.pop()
        if child not in shared:
            shared.add(child)
            waiting.extend(children[child])
    return shared


def _basis(store: ArtifactStore, request: SearchScaleRequest) -> _Basis:
    model, children, outcomes = _graph(store, request.profile)
    reach = {vertex: _reach(children, vertex) for vertex in children}
    programs: dict[str, ScaleProposal] = {}
    candidates = []
    rows = []
    for index, proposal in enumerate(request.proposals):
        target = set(proposal.do)
        # Labels and bookkeeping prices do not define a mechanism.
        key = _digest({slot: value + 0.0 for slot, value in proposal.do.items()})
        shape_key = _digest(sorted(target))
        induced = target | set().union(*(reach.get(slot, set()) for slot in target))
        edges = tuple(
            sorted((parent, child) for parent in induced for child in children.get(parent, ()))
        )
        shared_nodes = Counter(
            node for slot in target for node in reach.get(slot, set()) - outcomes
        )
        shape: Literal["connected", "modular", "single"] = (
            "single"
            if len(target) == 1
            else "connected"
            if any(value > 1 for value in shared_nodes.values())
            else "modular"
        )
        reasons = (
            ()
            if all(slot not in outcomes and reach.get(slot, set()) & outcomes for slot in target)
            else ("intervention_has_no_selected_outcome_path",)
        )
        previous = programs.get(key)
        if previous is None:
            programs[key] = proposal
            candidates.append(
                FiniteProgramCandidate(
                    candidate_id=key,
                    mechanism_id=shape_key,
                    cheap_score=sum(proposal.do.values()),
                    effort_limit=request.profile.attempts_per_program,
                    protected_exposures=(shape,) if shape != "single" else (),
                    exclusion_reasons=reasons,
                )
            )
        else:
            _refuse(
                previous.resource_units == proposal.resource_units,
                "scale_duplicate_cost_disagreement",
            )
        rows.append(
            ScaleGeneratorRow(
                input_index=index,
                candidate_id=key,
                mechanism_id=shape_key,
                graph_shape=shape,
                dependency_edges=edges,
                admitted=not reasons,
                reason=reasons[0] if reasons else None,
            )
        )
    return _Basis(model, tuple(rows), programs, tuple(candidates))


def _key(profile: ScaleProfile, candidate_id: str) -> str:
    basis = profile.model_dump(
        mode="json", exclude={"budget", "attempts_per_program", "tariff_microcredits_per_attempt"}
    )
    return _digest(
        {"profile": basis, "candidate": candidate_id, "engine": NCMEngineMethod.signature.fqn}
    )


def _trajectory(
    profile: ScaleProfile, model: NCMSpec, proposal: ScaleProposal, key: str
) -> ScaleTrajectory:
    variables = sorted(
        {
            name
            for point in profile.outcome_path
            for name in (
                point.overall,
                point.protected,
                *(item.metric_id for item in point.population_outcomes),
            )
        }
    )
    native = NCMEngineMethod.pure_step(
        {
            "ncm_query_data": {
                "ncm_spec": model,
                "evidence": profile.evidence,
                "interventions": [proposal.do],
                "query_vars": variables,
                "n_samples": 1,
            }
        },
        {"__seed__": profile.seed},
    )["counterfactual_result"]
    _refuse(native["n_worlds"] == native["n_samples"] == 1, "scale_native_run_not_singleton")
    (row,) = native["world_summaries"]
    _refuse(
        row["intervention"] == proposal.do
        and all(row[name]["n_samples"] == 1 for name in variables)
        and not native["warnings"],
        "scale_native_trajectory_mismatch",
    )
    return ScaleTrajectory(
        request_key=_key(profile, key),
        candidate_id=key,
        do=proposal.do,
        values=tuple(
            (row[point.overall]["mean"], row[point.protected]["mean"])
            for point in profile.outcome_path
        ),
        population_values=(
            tuple(
                {
                    item.population_id: row[item.metric_id]["mean"]
                    for item in point.population_outcomes
                }
                for point in profile.outcome_path
            )
            if profile.outcome_path[0].population_outcomes
            else ()
        ),
        engine=NCMEngineMethod.signature.fqn,
        actual_worlds=1,
        actual_draws=1,
    )


def _recompute_singleton_trajectory(
    profile: ScaleProfile, model: NCMSpec, proposal: ScaleProposal, key: str
) -> ScaleTrajectory:
    """Reconcile a persisted one-draw result from the declared linear equations."""
    equations = {row.variable: row for row in model.structural_equations}
    order = tuple(
        TopologicalSorter(
            {node: tuple(row.parents) for node, row in equations.items()}
        ).static_order()
    )
    _refuse(set(order) == set(profile.evidence), "scale_model_numeric_profile_invalid")
    abducted: dict[str, float] = {}
    factual: dict[str, float] = {}
    for node in order:
        equation = equations[node]
        coefficients = equation.equation_params.get("coefficients", {})
        deterministic = float(equation.equation_params.get("intercept", 0.0)) + sum(
            float(coefficients.get(parent, 0.0)) * factual[parent] for parent in equation.parents
        )
        factual[node] = float(profile.evidence[node])
        abducted[node] = factual[node] - deterministic

    counterfactual: dict[str, float] = {}
    for node in order:
        if node in proposal.do:
            counterfactual[node] = float(proposal.do[node])
            continue
        equation = equations[node]
        coefficients = equation.equation_params.get("coefficients", {})
        counterfactual[node] = (
            float(equation.equation_params.get("intercept", 0.0))
            + sum(
                float(coefficients.get(parent, 0.0)) * counterfactual[parent]
                for parent in equation.parents
            )
            + abducted[node]
        )
        _refuse(isfinite(counterfactual[node]), "scale_native_trajectory_mismatch")

    return ScaleTrajectory(
        request_key=_key(profile, key),
        candidate_id=key,
        do=proposal.do,
        values=tuple(
            (counterfactual[point.overall], counterfactual[point.protected])
            for point in profile.outcome_path
        ),
        population_values=(
            tuple(
                {
                    item.population_id: counterfactual[item.metric_id]
                    for item in point.population_outcomes
                }
                for point in profile.outcome_path
            )
            if profile.outcome_path[0].population_outcomes
            else ()
        ),
        engine=NCMEngineMethod.signature.fqn,
        actual_worlds=1,
        actual_draws=1,
    )


def _outcome(
    trajectory: ScaleTrajectory,
    ref: ArtifactRef,
    profile: ScaleProfile,
    proposal: ScaleProposal,
    *,
    attempts: int,
    cached: bool,
) -> FiniteProgramOutcome:
    overall, small = trajectory.values[-1]
    feasible = small >= profile.protected_minimum
    return FiniteProgramOutcome(
        status="feasible" if feasible else "infeasible",
        joint_result_ref=ref,
        model_values={
            _MODEL_ID: {
                "overall": overall,
                "protected": small,
                "resource": float(proposal.resource_units),
            }
        },
        work_units=attempts,
        cache_hit=cached,
        reasons=() if feasible else ("protected_minimum_violated",),
    )


def _frontier(result: FiniteProgramRun) -> tuple[str, ...]:
    axes = tuple(
        FiniteProgramAxis(metric_id=metric, unit=unit, direction=direction)
        for metric, unit, direction in (
            ("overall", "model_outcome", "maximize"),
            ("protected", "model_outcome", "maximize"),
            ("resource", "resource_unit", "minimize"),
        )
    )
    return frontier_for_trials(axes, (_MODEL_ID,), result.trials)[0]


def _bundle(store: ArtifactStore, ref: ArtifactRef) -> _ScaleSelection:
    selection = _read(store, "selection", ref, _ScaleSelection)
    _refuse(
        store.get_manifest(ref).inputs == _edges(selection.sources()),
        "scale_selection_lineage_changed",
    )
    return selection


def _opening(request: SearchScaleRequest) -> dict[str, ArtifactRef]:
    base = {"model": request.profile.model_ref}
    for index, binding in enumerate(request.profile.observations):
        base[f"observation:{index}"] = binding.occurrence_ref
        base[f"definition:{index}"] = binding.semantic_definition_ref
        base[f"representation:{index}"] = binding.representation_ref
    if request.reuse_from is not None:
        base["cache_predecessor"] = request.reuse_from
    return base


def _read_request(store: ArtifactStore, ref: ArtifactRef) -> SearchScaleRequest:
    request = _read(store, "request", ref, SearchScaleRequest)
    _refuse(
        store.get_manifest(ref).inputs == _edges(_opening(request)),
        "scale_request_lineage_changed",
    )
    return request


def read_search_scale_request(store: ArtifactStore, ref: ArtifactRef) -> SearchScaleRequest:
    """Verify a search's exact request and dependency selectors before reading its results."""
    request = _read_request(store, _bundle(store, ref).request)
    if request.profile.observations:
        _graph(store, request.profile)
    return request


def _select_plan(basis: _Basis, profile: ScaleProfile) -> _ScalePlan:
    cheap, scheduled = finite_program_schedule(basis.candidates, profile.budget, _STRATEGY)
    return _ScalePlan(cheap_order=cheap, scheduled=scheduled)


def _read_trajectory(
    store: ArtifactStore,
    ref: ArtifactRef,
    profile: ScaleProfile,
    model: NCMSpec,
    candidate: str,
    proposal: ScaleProposal,
) -> ScaleTrajectory:
    result = _read(store, "trajectory", ref, ScaleTrajectory, {"model": profile.model_ref})
    population_bound = any(point.population_outcomes for point in profile.outcome_path)
    manifest = store.get_manifest(ref)
    expected_version = (
        (SchemaInfo(name=_kind("trajectory"), version=_V2), _PRODUCER_V2)
        if population_bound
        else (SchemaInfo(name=_kind("trajectory"), version=_VERSION), _PRODUCER)
    )
    _refuse(
        (manifest.artifact_schema, manifest.producer) == expected_version,
        "scale_trajectory_population_binding_changed",
    )
    _refuse(
        result.request_key == _key(profile, candidate)
        and result.candidate_id == candidate
        and result.do == proposal.do
        and result.engine == NCMEngineMethod.signature.fqn
        and len(result.values) == len(profile.outcome_path),
        "scale_trajectory_subject_changed",
    )
    population_ids = {
        item.population_id for point in profile.outcome_path for item in point.population_outcomes
    }
    population_values_match = (
        len(result.population_values) == len(profile.outcome_path)
        and all(set(values) == population_ids for values in result.population_values)
        if population_ids
        else not result.population_values
    )
    _refuse(population_values_match, "scale_trajectory_population_binding_changed")
    expected = _recompute_singleton_trajectory(profile, model, proposal, candidate)
    _refuse(result == expected, "scale_trajectory_values_changed")
    return result


def _attempt_outcome(
    store: ArtifactStore,
    basis: _Basis,
    profile: ScaleProfile,
    candidate: str,
    ledger: list[ScaleAttempt],
    *,
    deadline: int,
) -> FiniteProgramOutcome:
    proposal = basis.programs[candidate]
    actual_attempts = 0
    for number in range(1, profile.attempts_per_program + 1):
        if monotonic_ns() >= deadline:
            break
        actual_attempts = number
        start_wall, start_cpu = monotonic_ns(), process_time_ns()
        try:
            trajectory = _trajectory(profile, basis.model, proposal, candidate)
        except TimeoutError:
            ledger.append(
                ScaleAttempt(
                    sequence=len(ledger) + 1,
                    candidate_id=candidate,
                    attempt=number,
                    terminal="interrupted",
                    wall_ns=monotonic_ns() - start_wall,
                    cpu_ns=process_time_ns() - start_cpu,
                    result_ref=None,
                )
            )
            continue
        ref = _put(store, "trajectory", trajectory, {"model": profile.model_ref})
        ledger.append(
            ScaleAttempt(
                sequence=len(ledger) + 1,
                candidate_id=candidate,
                attempt=number,
                terminal="completed",
                wall_ns=monotonic_ns() - start_wall,
                cpu_ns=process_time_ns() - start_cpu,
                result_ref=ref,
            )
        )
        return _outcome(trajectory, ref, profile, proposal, attempts=number, cached=False)
    return FiniteProgramOutcome(
        status="limited",
        joint_result_ref=None,
        work_units=actual_attempts,
        reasons=("physical_attempts_unfinished",),
    )


def _valid_predecessor(
    store: ArtifactStore,
    request: SearchScaleRequest,
    *,
    trace: frozenset[str],
) -> dict[str, ArtifactRef]:
    if request.reuse_from is None:
        return {}
    bundle = _bundle(store, request.reuse_from)
    prior_request = _read(store, "request", bundle.request, SearchScaleRequest)
    # A selected physical result is reusable only for its exact case, model,
    # purpose, scope, horizon and factual cut. Tariff/availability are run-local.
    if _key(prior_request.profile, "basis") != _key(request.profile, "basis"):
        return {}
    return _verify(store, bundle, trace=trace).terminals


def execute_search_scale(store: ArtifactStore, request: SearchScaleRequest) -> ArtifactRef:
    """Materialize one bounded run through the native planner and Foundry engine."""
    request = SearchScaleRequest.model_validate(request.model_dump())
    basis = _basis(store, request)
    cache = _valid_predecessor(store, request, trace=frozenset())
    input_ref = _put(store, "request", request, _opening(request))
    generated = _put(store, "generated", _Generated(rows=basis.rows), {"request": input_ref})
    planned = _put(store, "planned", _select_plan(basis, request.profile), {"generated": generated})
    attempts: list[ScaleAttempt] = []
    cache_reads: dict[str, ArtifactRef] = {}
    wall = request.profile.budget.wall_seconds
    if wall is None:
        raise ValueError("scale_wall_clock_limit_required")
    deadline = monotonic_ns() + int(wall * 1_000_000_000)

    def evaluate(candidate: FiniteProgramCandidate) -> FiniteProgramOutcome:
        key = candidate.candidate_id
        if key in cache:
            witness = cache[key]
            proposal = basis.programs[key]
            trajectory = _read_trajectory(
                store, witness, request.profile, basis.model, key, proposal
            )
            cache_reads[key] = witness
            return _outcome(trajectory, witness, request.profile, proposal, attempts=0, cached=True)
        return _attempt_outcome(
            store,
            basis,
            request.profile,
            key,
            attempts,
            deadline=deadline,
        )

    result = run_finite_program_search(
        basis.candidates, request.profile.budget, _STRATEGY, evaluate
    )
    calculated = _put(
        store,
        "calculated",
        _ScaleCalculations(attempts=tuple(attempts), cache_reads=cache_reads),
        {"planned": planned},
    )
    received = _put(
        store,
        "received",
        _ScaleOutput(run=result, frontier=_frontier(result)),
        {"planned": planned, "calculated": calculated},
    )
    selection = _ScaleSelection(
        request=input_ref,
        generated=generated,
        planned=planned,
        calculated=calculated,
        received=received,
    )
    return _put(store, "selection", selection, selection.sources())


def _observed(
    store: ArtifactStore,
    basis: _Basis,
    profile: ScaleProfile,
    output: _ScaleOutput,
    calculations: _ScaleCalculations,
    cache: dict[str, ArtifactRef],
) -> dict[str, ArtifactRef]:
    grouped = defaultdict(list)
    for sequence, row in enumerate(calculations.attempts, start=1):
        _refuse(row.sequence == sequence, "scale_attempt_sequence_missing")
        grouped[row.candidate_id].append(row)
    observed_keys = set(grouped) | calculations.cache_reads.keys()
    dispatches = sorted(
        (trial.completed_ns, trial.candidate_id)
        for trial in output.run.trials
        if trial.completed_ns is not None
    )
    dispatch_ids = tuple(candidate for _, candidate in dispatches)
    all_terminals: dict[str, ArtifactRef] = {}
    _refuse(
        not set(grouped) & calculations.cache_reads.keys()
        and observed_keys <= set(dispatch_ids)
        and dispatch_ids == output.run.scheduled[: len(dispatch_ids)]
        and output.run.native_stage_a == output.run.native_stage_b == len(dispatch_ids)
        and len(calculations.attempts) <= profile.budget.work_units
        and tuple(grouped)
        == tuple(candidate for candidate in dispatch_ids if candidate in grouped),
        "scale_physical_schedule_disagrees",
    )
    for rows in grouped.values():
        for number, row in enumerate(rows, start=1):
            _refuse(
                row.attempt == number <= profile.attempts_per_program
                and (row.terminal == "completed") == (row.result_ref is not None)
                and (row.terminal != "completed" or number == len(rows)),
                "scale_repeated_or_unbound_terminal",
            )
    candidate_by_id = {candidate.candidate_id: candidate for candidate in basis.candidates}
    for trial in output.run.trials:
        key = trial.candidate_id
        rows = grouped.get(key, [])
        result = rows[-1].result_ref if rows else calculations.cache_reads.get(key)
        cached = key in calculations.cache_reads
        if cached:
            _refuse(cache.get(key) == result, "scale_cache_has_no_exact_predecessor")
        if result is not None:
            proposal = basis.programs[key]
            value = _read_trajectory(store, result, profile, basis.model, key, proposal)
            expected = _outcome(value, result, profile, proposal, attempts=len(rows), cached=cached)
            _refuse(
                trial.status == expected.status
                and trial.model_values == expected.model_values
                and trial.reasons == expected.reasons,
                "scale_reader_value_changed",
            )
            all_terminals[key] = result
        elif trial.status == "excluded":
            candidate = candidate_by_id.get(key)
            _refuse(
                candidate is not None
                and bool(candidate.exclusion_reasons)
                and trial.reasons == candidate.exclusion_reasons
                and key not in output.run.scheduled,
                "scale_exclusion_basis_changed",
            )
        else:
            _refuse(
                trial.status in {"open", "limited"},
                "scale_missing_terminal",
            )
        _refuse(
            trial.joint_result_ref == result
            and trial.cache_hit == cached
            and trial.work_units == len(rows)
            and (
                trial.duration_ns == 0
                if trial.completed_ns is None
                else trial.duration_ns <= trial.completed_ns <= output.run.elapsed_ns
            ),
            "scale_reader_and_physical_ledgers_disagree",
        )
    # Carry only a calibrated cache lineage: each reused binding came from
    # either this run's terminal or a previously revalidated physical terminal.
    return all_terminals


def _verify(
    store: ArtifactStore,
    selected: _ScaleSelection,
    *,
    trace: frozenset[str],
) -> _Verified:
    request = _read_request(store, selected.request)
    key = str(selected.request.artifact_id)
    _refuse(key not in trace and len(trace) < 12, "scale_cache_lineage_unresolved")
    basis = _basis(store, request)
    generated = _read(
        store, "generated", selected.generated, _Generated, {"request": selected.request}
    )
    _refuse(generated.rows == basis.rows, "scale_compiled_semantics_disagree")
    planned = _read(
        store, "planned", selected.planned, _ScalePlan, {"generated": selected.generated}
    )
    _refuse(planned == _select_plan(basis, request.profile), "scale_planned_denominator_changed")
    calc = _read(
        store, "calculated", selected.calculated, _ScaleCalculations, {"planned": selected.planned}
    )
    output = _read(
        store,
        "received",
        selected.received,
        _ScaleOutput,
        {"planned": selected.planned, "calculated": selected.calculated},
    )
    run = output.run
    _refuse(
        run.cheap_order == planned.cheap_order
        and run.scheduled == planned.scheduled
        and run.budget == request.profile.budget
        and run.strategy == _STRATEGY
        and tuple(
            (t.candidate_id, t.mechanism_id, t.cheap_score, t.protected_exposures)
            for t in run.trials
        )
        == tuple(
            (c.candidate_id, c.mechanism_id, c.cheap_score, c.protected_exposures)
            for c in basis.candidates
        ),
        "scale_reader_denominator_changed",
    )
    cache = _valid_predecessor(store, request, trace=trace | {key}) if calc.cache_reads else {}
    terminals = _observed(store, basis, request.profile, output, calc, cache)
    _refuse(output.frontier == _frontier(run), "scale_reader_frontier_changed")
    return _Verified(request, basis, output, calc, terminals)


def _counts(verified: _Verified) -> SearchScaleCounts:
    run = verified.output.run
    attempts = verified.measured.attempts
    feasible_times = [
        row.completed_ns
        for row in run.trials
        if row.status == "feasible" and row.completed_ns is not None
    ]
    return SearchScaleCounts(
        proposals=len(verified.basis.rows),
        unique_programs=len(verified.basis.programs),
        admitted_programs=sum(not row.exclusion_reasons for row in verified.basis.candidates),
        excluded_programs=sum(bool(row.exclusion_reasons) for row in verified.basis.candidates),
        scheduled_programs=len(run.scheduled),
        completed_new_trajectories=sum(row.terminal == "completed" for row in attempts),
        repeated_attempts=sum(row.attempt > 1 for row in attempts),
        interrupted_attempts=sum(row.terminal == "interrupted" for row in attempts),
        cache_reads=len(verified.measured.cache_reads),
        deferred_programs=sum(row.status in {"limited", "open"} for row in run.trials),
        confirmed_infeasible=sum(
            row.status == "infeasible" and row.candidate_id in verified.terminals
            for row in run.trials
        ),
        confirmed_feasible=len(feasible_times),
        frontier_programs=len(verified.output.frontier),
        first_feasible_ns=min(feasible_times, default=None),
        reader_programs=len(verified.terminals),
        physical_attempts=len(attempts),
        physical_cost_microcredits=len(attempts)
        * verified.request.profile.tariff_microcredits_per_attempt,
        wall_ns=run.elapsed_ns,
        calculator_cpu_ns=sum(row.cpu_ns for row in attempts),
    )


def read_search_scale(store: ArtifactStore, ref: ArtifactRef) -> SearchScaleRead:
    """Reconcile full source ledgers and withhold counts when a deciding source is lost."""
    selection = _bundle(store, ref)
    refs = selection.sources()
    try:
        verified = _verify(store, selection, trace=frozenset())
    except (KeyError, OSError, ValueError) as error:
        reason = (
            str(error)
            if isinstance(error, _ScaleRefusalError)
            else "scale_selected_source_unreadable"
        )
        try:
            legacy = _legacy_received_history(store, selection)
        except (KeyError, OSError, ValueError):
            legacy = None
        if legacy is not None:
            history, legacy_reason = legacy
            return SearchScaleRead(
                result_ref=ref,
                status=(
                    "legacy_history_only"
                    if legacy_reason == "scale_legacy_history_only"
                    else "unreconciled"
                ),
                source_refs=refs,
                legacy_history=history,
                reason=legacy_reason,
            )
        return SearchScaleRead(
            result_ref=ref,
            status="unreconciled",
            source_refs=refs,
            reason=reason,
        )
    counts = _counts(verified)
    shape = {row.candidate_id: row.graph_shape for row in verified.basis.rows if row.admitted}
    status = "limited" if counts.deferred_programs else "complete"
    return SearchScaleRead(
        result_ref=ref,
        status=status,
        source_refs=refs,
        profile=verified.request.profile,
        counts=counts,
        topology=dict(Counter(shape.values())),
        terminal_results=verified.terminals,
        frontier=verified.output.frontier,
        reason=verified.output.run.stopping_reason,
    )
