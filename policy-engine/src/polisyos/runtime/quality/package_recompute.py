"""Run and reopen a finite coupled service-slot package at a selected revision."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING, Annotated, ClassVar, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import (
    ArtifactRef,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
    validate_core_model_json_artifact,
)
from polisyos.core.canon import fingerprint
from polisyos.foundry.methods.causal import NCMEngineMethod
from polisyos.ir import (
    ExogenousSpec,
    NCMSpec,
    NCMSpecRef,
    StructuralEquation,
    load_ncm_spec_default_view,
    persist_ncm_spec,
)

if TYPE_CHECKING:
    from polisyos.core.artifacts import FileSystemCAS, InputRef
    from polisyos.runtime.quality.policy_package import PolicyPackageTrust

_VERSION = "2.0"
_PRODUCER = ProducerInfo(component=__name__, version=_VERSION)
_PROFILE = "policyos.fixed-service-slot-package.v2"
_FAN_IN = 64
_MAX_MODEL_NODES = 1050
_MAX_EDGES = 8100
_DEMAND = "@demand"
_CONFLICT = "@conflict"
_NORM = "@norm"
_RELEASE = "@release"
_CAPACITY = "@capacity"
_Mode = Literal["full", "selective", "conservative_full", "unchanged"]
_Text = Annotated[str, Field(min_length=1, max_length=128)]
_Id = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")]
_Count = Annotated[int, Field(strict=True, ge=0, le=10**6)]
_ReadCount = Annotated[int, Field(strict=True, ge=0)]
_Signed = Annotated[int, Field(strict=True)]
_Year = Annotated[int, Field(strict=True, ge=1900, le=3000)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")


class PackageScaleMeasure(_Model):
    """One identified service measure and its demand for distinct follow-up slots."""

    measure_id: _Id
    base_slots: _Count
    predecessor_ids: tuple[_Id, ...] = Field(default=(), max_length=4)
    uses_norm: bool = False
    uses_resource_release: bool = False


class _FoundryBasis(_Model):
    package_ref: ArtifactRef
    trust_ref: ArtifactRef
    joint_execution_ref: ArtifactRef
    resource_ref: ArtifactRef
    source_measure_ids: tuple[str, ...]
    basis_measure_id: _Id
    observed_service_slots: _Count
    as_of: date
    known_at: AwareDatetime


class PackageScaleProgram(_Model):
    """An ordered roster of unique service measures and their known dependencies."""

    package_id: _Id
    year: _Year
    measures: tuple[PackageScaleMeasure, ...] = Field(min_length=2, max_length=1000)
    unresolved_dependency_ids: tuple[_Id, ...] = ()
    foundry_basis: _FoundryBasis | None = None

    @model_validator(mode="after")
    def _check_roster(self) -> Self:
        seen: dict[str, int] = {}
        for measure in self.measures:
            parents = measure.predecessor_ids
            if (
                measure.measure_id in seen
                or len(parents) != len(set(parents))
                or not all(parent in seen for parent in parents)
            ):
                raise ValueError("package measure identities and predecessor order must be exact")
            seen[measure.measure_id] = 1 + max((seen[parent] for parent in parents), default=0)
        # These caps keep the entire positive sum within the binary64 exact
        # integer range even when all four predecessor roles are used.
        if max(seen.values()) > 10 or len({row.base_slots for row in self.measures}) > 29:
            raise ValueError("package exceeds the supported exact integer graph")
        unknown = self.unresolved_dependency_ids
        if not set(unknown).issubset(seen) or len(set(unknown)) != len(unknown):
            raise ValueError("unresolved package dependencies must identify unique measures")
        basis = self.foundry_basis
        if basis is not None:
            rows = {row.measure_id: row.base_slots for row in self.measures}
            if rows.get(basis.basis_measure_id) != basis.observed_service_slots or (
                basis.as_of.year != self.year
            ):
                raise ValueError("package basis differs from the selected Foundry service count")
        return self


class PackageScaleNorm(_Model):
    """A selected modeled norm occurrence adding mandatory slots per eligible measure."""

    version: _Text
    year: _Year
    mandatory_slots: _Count


class PackageScaleResource(_Model):
    """A selected shared resource occurrence with release and available slot counts."""

    version: _Text
    year: _Year
    released_slots: _Count
    available_slots: _Count


class PackageRecomputeRequest(_Model):
    """Select exact program and sources and, for a revision, a completed baseline."""

    program_ref: ArtifactRef
    norm_ref: ArtifactRef
    resource_ref: ArtifactRef
    mode: Literal["full", "selective"] = "full"
    baseline_run_ref: ArtifactRef | None = None

    @model_validator(mode="after")
    def _check_baseline(self) -> Self:
        if self.mode == "selective" and self.baseline_run_ref is None:
            raise ValueError("selective package calculation requires a selected baseline")
        return self


class _NativeRun(_Model):
    model_ref: NCMSpecRef
    interventions: dict[str, _Signed]
    proposed_nodes: tuple[str, ...]
    observed_outputs: dict[str, _Signed]
    engine: str
    actual_worlds: Literal[1] = 1
    actual_draws: Literal[1] = 1


class _JointConflict(_Model):
    measure_outputs_fingerprint: str
    slots_requested: _ReadCount
    slots_available: _ReadCount
    signed_slot_shortfall: _Signed


class _Run(_Model):
    ARTIFACT_KIND: ClassVar[str] = "runtime.quality.package_recompute.run"
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = ARTIFACT_KIND
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = _VERSION
    ARTIFACT_MEDIA_TYPE: ClassVar[str] = "application/json"

    profile: Literal["policyos.fixed-service-slot-package.v2"] = _PROFILE
    request: PackageRecomputeRequest
    native: _NativeRun | None = None
    results: dict[str, _Signed]
    conflict_ref: ArtifactRef
    calculated_node_ids: tuple[str, ...]
    affected_measure_ids: tuple[_Id, ...]
    effective_mode: _Mode


class PackageRecomputeRead(_Model):
    """Fresh readback of exact selected results, reach and one shared slot conflict."""

    run_ref: ArtifactRef
    request: PackageRecomputeRequest
    program: PackageScaleProgram
    norm: PackageScaleNorm
    resource: PackageScaleResource
    coverage: Literal["complete_for_selected_model", "limited_by_unresolved_dependencies"]
    authority: Literal["candidate_only"] = "candidate_only"
    effective_mode: _Mode
    measure_slots: dict[_Id, _ReadCount]
    affected_measure_ids: tuple[_Id, ...]
    calculated_node_ids: tuple[str, ...]
    slots_requested: _ReadCount
    slots_available: _ReadCount
    signed_slot_shortfall: _Signed
    conflict_ref: ArtifactRef
    native_model_ref: NCMSpecRef | None


def _kind(role: str) -> str:
    return f"runtime.quality.package_recompute.{role}"


def _edges(refs: dict[str, ArtifactRef]) -> list[InputRef]:
    return [input_ref_from_artifact_ref(ref, role=role) for role, ref in refs.items()]


def _put(
    store: FileSystemCAS,
    role: str,
    value: BaseModel | dict[str, object],
    refs: dict[str, ArtifactRef],
) -> ArtifactRef:
    kind = _kind(role)
    return store.put_json(
        value,
        PutOptions(
            kind=kind,
            media_type="application/json",
            schema=SchemaInfo(name=kind, version=_VERSION),
            producer=_PRODUCER,
            inputs=_edges(refs),
        ),
        return_selected_profile=True,
    )


def _read[ModelT: BaseModel](
    store: FileSystemCAS,
    role: str,
    ref: ArtifactRef,
    model: type[ModelT],
) -> ModelT:
    if ref.kind != _kind(role) or ref.manifest_profile_sha256 is None:
        raise ValueError(f"package {role} requires an exact selected reference")
    manifest = store.get_manifest(ref)
    if (
        manifest.artifact_schema != SchemaInfo(name=ref.kind, version=_VERSION)
        or manifest.producer != _PRODUCER
    ):
        raise ValueError(f"package {role} provenance differs")
    return model.model_validate(load_core_json_artifact(store, ref))


def _basis_refs(program: PackageScaleProgram) -> dict[str, ArtifactRef]:
    basis = program.foundry_basis
    return (
        {}
        if basis is None
        else {
            "foundry_package": basis.package_ref,
            "source_read_context": basis.trust_ref,
            "joint_execution": basis.joint_execution_ref,
            "selected_delivery_resource": basis.resource_ref,
        }
    )


def persist_package_scale_program(
    store: FileSystemCAS, program: PackageScaleProgram
) -> ArtifactRef:
    """Persist the typed program and any exact originating native source selections."""
    return _put(store, "program", program, _basis_refs(program))


def persist_package_scale_program_from_policy_package(
    store: FileSystemCAS,
    program: PackageScaleProgram,
    *,
    package_ref: ArtifactRef,
    trust: PolicyPackageTrust,
    basis_measure_id: str,
) -> ArtifactRef:
    """Ground a control measure in the slot count of a selected native Foundry package."""
    from polisyos.runtime.quality.policy_package import read_policy_package

    selected = read_policy_package(store, package_ref, trust=trust)
    trial = selected.full
    if trial.composition_ref is None or trial.service_slots_used is None:
        raise ValueError("package basis requires a completed native joint service-slot result")
    basis = _FoundryBasis(
        package_ref=package_ref,
        trust_ref=_put(store, "foundry_trust", trust.model_dump(mode="json"), {}),
        joint_execution_ref=trial.composition_ref,
        resource_ref=selected.request.capacity_ref,
        source_measure_ids=trial.measures,
        basis_measure_id=basis_measure_id,
        observed_service_slots=trial.service_slots_used,
        as_of=selected.request.as_of,
        known_at=selected.request.known_at,
    )
    return persist_package_scale_program(
        store,
        PackageScaleProgram.model_validate(program.model_dump() | {"foundry_basis": basis}),
    )


def persist_package_scale_norm(store: FileSystemCAS, norm: PackageScaleNorm) -> ArtifactRef:
    """Persist a modeled normative occurrence independently of the resource."""
    return _put(store, "norm", norm, {})


def persist_package_scale_resource(
    store: FileSystemCAS,
    resource: PackageScaleResource,
) -> ArtifactRef:
    """Persist independently selected release and capacity in one resource occurrence."""
    return _put(store, "resource", resource, {})


@dataclass(frozen=True)
class _Selection:
    program: PackageScaleProgram
    norm: PackageScaleNorm
    resource: PackageScaleResource

    def interventions(self) -> dict[str, int]:
        return {f"@base:{row.base_slots}": row.base_slots for row in self.program.measures} | {
            _NORM: self.norm.mandatory_slots,
            _RELEASE: self.resource.released_slots,
            _CAPACITY: self.resource.available_slots,
        }


def _reopen_basis(store: FileSystemCAS, basis: _FoundryBasis) -> None:
    from polisyos.runtime.quality.policy_package import PolicyPackageTrust, read_policy_package

    trust = _read(store, "foundry_trust", basis.trust_ref, PolicyPackageTrust)
    selected = read_policy_package(store, basis.package_ref, trust=trust)
    if (
        selected.full.composition_ref != basis.joint_execution_ref
        or selected.full.measures != basis.source_measure_ids
        or selected.full.service_slots_used != basis.observed_service_slots
        or selected.request.capacity_ref != basis.resource_ref
        or selected.request.as_of != basis.as_of
        or selected.request.known_at != basis.known_at
    ):
        raise ValueError("package basis differs from the selected native Foundry arm")


def _select(store: FileSystemCAS, request: PackageRecomputeRequest) -> _Selection:
    program = _read(store, "program", request.program_ref, PackageScaleProgram)
    norm = _read(store, "norm", request.norm_ref, PackageScaleNorm)
    resource = _read(store, "resource", request.resource_ref, PackageScaleResource)
    if (
        program.year != norm.year
        or program.year != resource.year
        or list(store.get_manifest(request.program_ref).inputs) != _edges(_basis_refs(program))
    ):
        raise ValueError("package source period or provenance differs")
    if program.foundry_basis is not None:
        _reopen_basis(store, program.foundry_basis)
    return _Selection(program, norm, resource)


def _topology(program: PackageScaleProgram) -> dict[str, dict[str, int]]:
    upstream: dict[str, dict[str, int]] = {}
    for measure in program.measures:
        parents = dict.fromkeys((f"@base:{measure.base_slots}", *measure.predecessor_ids), 1)
        if measure.uses_norm:
            parents[_NORM] = 1
        if measure.uses_resource_release:
            parents[_RELEASE] = 1
        upstream[measure.measure_id] = parents
    measures = tuple(upstream)
    groups: list[str] = []
    for offset in range(0, len(measures), _FAN_IN):
        group_id = f"@group:{offset // _FAN_IN:02d}"
        upstream[group_id] = dict.fromkeys(measures[offset : offset + _FAN_IN], 1)
        groups.append(group_id)
    upstream[_DEMAND] = dict.fromkeys(groups, 1)
    upstream[_CONFLICT] = {_DEMAND: 1, _CAPACITY: -1}
    return upstream


def _request_refs(request: PackageRecomputeRequest) -> dict[str, ArtifactRef]:
    return {
        "program": request.program_ref,
        "norm": request.norm_ref,
        "resource": request.resource_ref,
    }


def _run_refs(run: _Run) -> dict[str, ArtifactRef]:
    refs = _request_refs(run.request) | {"joint_conflict": run.conflict_ref}
    if run.native is not None:
        refs["native_model"] = run.native.model_ref
    if run.request.baseline_run_ref is not None:
        refs["baseline"] = run.request.baseline_run_ref
    return refs


def _open_run(store: FileSystemCAS, ref: ArtifactRef) -> _Run:
    run = validate_core_model_json_artifact(_Run, store, ref)
    manifest = store.get_manifest(ref)
    if (
        not ref.manifest_profile_sha256
        or manifest.producer != _PRODUCER
        or list(manifest.inputs) != _edges(_run_refs(run))
    ):
        raise ValueError("package run scope or selected manifest differs")
    return run


def _baseline(
    store: FileSystemCAS,
    request: PackageRecomputeRequest,
    roster: set[str],
) -> _Run | None:
    if request.baseline_run_ref is None:
        return None
    prior = _open_run(store, request.baseline_run_ref)
    if (
        prior.request.program_ref != request.program_ref
        or prior.request.baseline_run_ref is not None
        or prior.effective_mode != "full"
        or set(prior.results) != roster
    ):
        raise ValueError("package baseline must be an initial full run of the selected program")
    return prior


def _schedule(
    request: PackageRecomputeRequest,
    program: PackageScaleProgram,
    topology: dict[str, dict[str, int]],
    prior: _Run | None,
) -> tuple[set[str], set[str], _Mode]:
    if prior is None:
        return set(topology), set(topology), "full"
    changed: set[str] = set()
    if request.norm_ref != prior.request.norm_ref:
        changed.add(_NORM)
    if request.resource_ref != prior.request.resource_ref:
        changed.update((_RELEASE, _CAPACITY))
    affected: set[str] = set()
    for node_id, parents in topology.items():
        if any(supplier in changed or supplier in affected for supplier in parents):
            affected.add(node_id)
    if program.unresolved_dependency_ids:
        return set(topology), set(topology), "conservative_full"
    if request.mode == "full":
        return affected, set(topology), "full"
    return affected, affected, "selective" if affected else "unchanged"


@dataclass(frozen=True)
class _NativeQuery:
    model: NCMSpec
    interventions: dict[str, int]
    nodes: tuple[str, ...]


def _compile(
    selected: _Selection,
    topology: dict[str, dict[str, int]],
    calculated: set[str],
    retained: dict[str, int],
) -> _NativeQuery:
    observed_sources = selected.interventions()
    nodes = tuple(node_id for node_id in topology if node_id in calculated)
    inputs = {
        parent: observed_sources[parent] if parent in observed_sources else retained[parent]
        for node_id in nodes
        for parent in topology[node_id]
        if parent not in calculated
    }
    graph = {node_id: {} for node_id in sorted(inputs)}
    graph.update({node_id: topology[node_id] for node_id in nodes})
    if (
        len(graph) > _MAX_MODEL_NODES
        or sum(len(parents) for parents in graph.values()) > _MAX_EDGES
    ):
        raise ValueError("package native model exceeds the finite graph budget")
    spec = NCMSpec(
        endogenous_vars=list(graph),
        structural_equations=[
            StructuralEquation(
                variable=node_id,
                parents=list(parents),
                exogenous=f"U:{node_id}",
                equation_type="linear",
                equation_params={"intercept": 0, "coefficients": parents},
            )
            for node_id, parents in graph.items()
        ],
        exogenous_specs=[
            ExogenousSpec(
                variable=f"U:{node_id}",
                associated_endogenous=node_id,
                distribution_params={"mean": 0, "std": 0},
            )
            for node_id in graph
        ],
        fit_method="declared_candidate_assumption",
    )
    return _NativeQuery(spec, inputs, nodes)


def _simulate(query: _NativeQuery) -> dict[str, int]:
    # The exact zero factual assignment satisfies every zero-intercept equation.
    # Foundry abducts those zero residuals, then applies the selected slot inputs.
    intervention = {node: float(slots) for node, slots in query.interventions.items()}
    native = NCMEngineMethod.pure_step(
        {
            "ncm_query_data": {
                "ncm_spec": query.model,
                "evidence": dict.fromkeys(query.model.endogenous_vars, 0.0),
                "interventions": [intervention],
                "query_vars": list(query.nodes),
                "n_samples": 1,
            }
        },
        {"__seed__": 0},
    )["counterfactual_result"]
    (world,) = native["world_summaries"]
    if (
        native["n_worlds"] != 1
        or native["n_samples"] != 1
        or native["warnings"]
        or world["intervention"] != intervention
    ):
        raise ValueError("package native execution did not complete its exact selected world")
    results: dict[str, int] = {}
    for node in query.nodes:
        observable = world[node]
        value = observable["mean"]
        if observable["n_samples"] != 1 or abs(value) > 2**53 or value != int(value):
            raise ValueError(f"package native outcome is not an exact slot count at {node}")
        results[node] = int(value)
    return results


def _measure_ids(program: PackageScaleProgram, nodes: set[str]) -> tuple[str, ...]:
    return tuple(row.measure_id for row in program.measures if row.measure_id in nodes)


def _conflict(selected: _Selection, results: dict[str, int]) -> _JointConflict:
    return _JointConflict(
        measure_outputs_fingerprint=fingerprint(
            {
                measure.measure_id: results[measure.measure_id]
                for measure in selected.program.measures
            },
            prefix=True,
        ),
        slots_requested=results[_DEMAND],
        slots_available=selected.resource.available_slots,
        signed_slot_shortfall=results[_CONFLICT],
    )


def execute_package_recompute(
    store: FileSystemCAS, request: PackageRecomputeRequest
) -> ArtifactRef:
    """Run a package or its exact retained-boundary cut through native Foundry."""
    selected = _select(store, request)
    topology = _topology(selected.program)
    prior = _baseline(store, request, set(topology))
    affected, calculated, mode = _schedule(request, selected.program, topology, prior)
    results = {} if prior is None else dict(prior.results)
    native = None
    if calculated:
        query = _compile(selected, topology, calculated, results)
        model_ref = persist_ncm_spec(
            ensure_ir_artifact_store(store),
            query.model,
            inputs=_edges(_request_refs(request)),
        )
        native = _NativeRun(
            model_ref=model_ref,
            interventions=query.interventions,
            proposed_nodes=query.nodes,
            observed_outputs=_simulate(query),
            engine=NCMEngineMethod.signature.fqn,
        )
        results.update(native.observed_outputs)
    joint = _conflict(selected, results)
    run = _Run(
        request=request,
        native=native,
        results=results,
        conflict_ref=_put(store, "conflict", joint, _request_refs(request)),
        calculated_node_ids=() if native is None else native.proposed_nodes,
        affected_measure_ids=_measure_ids(selected.program, affected),
        effective_mode=mode,
    )
    return _put(store, "run", run, _run_refs(run))


def _reopen_native(store: FileSystemCAS, run: _Run, query: _NativeQuery) -> dict[str, int]:
    native = run.native
    if native is None:
        raise ValueError("package native result is missing")
    model_ref = native.model_ref
    if (
        not model_ref.manifest_profile_sha256
        or list(store.get_manifest(model_ref).inputs) != _edges(_request_refs(run.request))
        or load_ncm_spec_default_view(ensure_ir_artifact_store(store), model_ref) != query.model
        or native.proposed_nodes != query.nodes
        or native.interventions != query.interventions
        or native.engine != NCMEngineMethod.signature.fqn
    ):
        raise ValueError("package native model, variants or selected dependencies differ")
    actual = _simulate(query)
    if actual != native.observed_outputs:
        raise ValueError("package native execution values differ from its selected trace")
    return actual


def read_package_recompute(
    store: FileSystemCAS,
    run_ref: ArtifactRef,
    *,
    expected_request: PackageRecomputeRequest,
) -> PackageRecomputeRead:
    """Reopen the native trace and verify all fresh outputs, including any reused cut."""
    run = _open_run(store, run_ref)
    if run.request != expected_request:
        raise ValueError("package run differs from the independently selected request")
    selected = _select(store, run.request)
    topology = _topology(selected.program)
    prior = _baseline(store, run.request, set(topology))
    affected, calculated, mode = _schedule(run.request, selected.program, topology, prior)
    if (
        run.calculated_node_ids != tuple(node for node in topology if node in calculated)
        or set(run.results) != set(topology)
        or run.affected_measure_ids != _measure_ids(selected.program, affected)
        or run.effective_mode != mode
        or bool(calculated) != (run.native is not None)
    ):
        raise ValueError("package result or influence denominator differs")
    results = {} if prior is None else dict(prior.results)
    if calculated:
        results.update(
            _reopen_native(store, run, _compile(selected, topology, calculated, results))
        )
    if results != run.results:
        raise ValueError("package result differs from its exact selected native dependencies")
    if calculated != set(topology) and results != _simulate(
        _compile(selected, topology, set(topology), {}),
    ):
        raise ValueError("package retained cut differs from independent full native replay")
    joint = _conflict(selected, results)
    if _read(store, "conflict", run.conflict_ref, _JointConflict) != joint or list(
        store.get_manifest(run.conflict_ref).inputs
    ) != _edges(_request_refs(run.request)):
        raise ValueError("package conflict differs from the native joint result")
    return PackageRecomputeRead(
        run_ref=run_ref,
        request=run.request,
        program=selected.program,
        norm=selected.norm,
        resource=selected.resource,
        coverage="limited_by_unresolved_dependencies"
        if selected.program.unresolved_dependency_ids
        else "complete_for_selected_model",
        effective_mode=mode,
        measure_slots={
            row.measure_id: results[row.measure_id] for row in selected.program.measures
        },
        affected_measure_ids=_measure_ids(selected.program, affected),
        calculated_node_ids=run.calculated_node_ids,
        slots_requested=joint.slots_requested,
        slots_available=joint.slots_available,
        signed_slot_shortfall=joint.signed_slot_shortfall,
        conflict_ref=run.conflict_ref,
        native_model_ref=None if run.native is None else run.native.model_ref,
    )
