"""Compose exact local policy calculations under one candidate world program.

Each selected package remains a one-region calculation. This module reopens
those calculations, reconciles their actual model-state member identities, and
checks the resulting whole-program demand against one declared shared pool.
The result is a candidate review artifact and carries no legal or publication
authority.
"""

from __future__ import annotations

import hashlib
from collections import defaultdict
from typing import TYPE_CHECKING, Annotated, ClassVar, Literal, Self

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, model_validator

from polisyos.core.artifacts import (
    ArtifactManifest,
    ArtifactRef,
    CanonInfo,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    artifact_ref_identity_key,
    input_ref_from_artifact_ref,
    validate_core_model_json_artifact,
)
from polisyos.core.canon import CanonSpec, to_canonical_bytes
from polisyos.core.contracts import VariableRepresentationRef
from polisyos.foundry.execute import admit_execution_source, get_state_path, load_state_snapshot
from polisyos.runtime.quality.design_axes.executed_composition import read_executed_composition
from polisyos.runtime.quality.design_search_portfolio import (
    DesignSearchMetric,
    read_design_search_portfolio,
)
from polisyos.runtime.quality.policy_delivery_incidence import read_policy_delivery_capacity
from polisyos.runtime.quality.policy_package import (
    PackageLegalReading,
    PolicyPackageRead,
    PolicyPackageTrust,
    read_policy_package,
)
from polisyos.runtime.quality.world_model_record import load_world_model_record
from polisyos.scientist.policy_design import MeasuredBoundReading

if TYPE_CHECKING:
    from collections.abc import Mapping

    from polisyos.core.artifacts import CoreJsonReadLimits, FileSystemCAS, InputRef
    from polisyos.core.contracts import ResolvedLimit


_NAME = Annotated[str, Field(min_length=1, max_length=160, pattern=r"\S")]
_COUNT = Annotated[int, Field(ge=0, strict=True)]
_PROGRAM_KIND = "runtime.quality.multi_region_program"
_PROGRAM_SCHEMA = SchemaInfo(name="polisyos.runtime.MultiRegionProgram", version="1.0")
_RESULT_KIND = "runtime.quality.multi_region_program_result"
_RESULT_SCHEMA = SchemaInfo(name="polisyos.runtime.MultiRegionProgramResult", version="1.0")
_PRODUCER = ProducerInfo(component=__name__, version="1.0")
_RESULT_PRODUCER = ProducerInfo(component=__name__, version="1.0")
_RESULT_CANON = CanonSpec(forbid_floats=False, forbid_nan_inf=True)
_ResourceState = Literal["within_limit", "exceeded", "unavailable"]
_LocalConstraintStatus = Literal["locally_consistent", "limited", "contested", "blocked"]
_PackageStatus = Literal["admissible", "limited", "contested", "blocked"]
_ProgramStatus = Literal["candidate_for_review", "limited", "contested", "blocked"]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")


class MultiRegionLocalCalculation(_Record):
    """Select one exact package and the generic model-state path for member identity."""

    region_id: _NAME
    package_ref: ArtifactRef
    member_identity_state_path: _NAME

    @model_validator(mode="after")
    def _exact_package(self) -> Self:
        if self.package_ref.manifest_profile_sha256 is None:
            raise ValueError("multi_region_package_requires_exact_selected_ref")
        return self


class MultiRegionProgramDeclaration(_Record):
    """Declare how one world program composes independent regional calculations.

    The identity namespace and resource concept are caller-declared candidate
    assumptions. Reopened model-state IDs and capacity artifacts are still
    verified against each regional calculation before they are composed.
    """

    world_program_id: _NAME
    member_identity_namespace: _NAME
    shared_resource_concept: _NAME
    shared_operator_pool_id: _NAME
    local_calculations: tuple[MultiRegionLocalCalculation, ...] = Field(min_length=1)
    authority_purpose: Literal["candidate_multi_region_composition"] = (
        "candidate_multi_region_composition"
    )

    @model_validator(mode="after")
    def _unique_regions_and_packages(self) -> Self:
        if len({row.region_id for row in self.local_calculations}) != len(self.local_calculations):
            raise ValueError("multi_region_program_region_repeated")
        identities = {artifact_ref_identity_key(row.package_ref) for row in self.local_calculations}
        if len(identities) != len(self.local_calculations):
            raise ValueError("multi_region_program_package_repeated")
        return self


class CrossRegionMemberOverlap(_Record):
    """Count a model-state identity appearing in more than one local result."""

    region_ids: tuple[_NAME, ...] = Field(min_length=2)
    member_count: _COUNT


class MultiRegionLocalReading(_Record):
    """Replayed local package and the actual member IDs crossing its threshold."""

    region_id: _NAME
    package_ref: ArtifactRef
    capacity_ref: ArtifactRef
    policy_ref: ArtifactRef
    full_composition_ref: ArtifactRef | None
    as_of: str
    known_at: str
    model_population_scope: str
    model_valid_time_scope: str
    model_transaction_time: str
    resource_metric_id: str
    resource_metric_definition_ref: VariableRepresentationRef
    resource_metric_slot_id: str
    resource_metric_slot_unit: str
    resource_metric_population_ref: str
    resource_metric_threshold: FiniteFloat
    local_package_status: _PackageStatus
    local_constraint_status: _LocalConstraintStatus
    capacity_evidence_status: Literal["declared_local_scenario"]
    local_hard_bounds: tuple[MeasuredBoundReading, ...]
    local_legal_readings: tuple[PackageLegalReading, ...]
    model_state_roster_count: _COUNT | None
    newly_completed_member_count: _COUNT | None
    local_physical_slot_limit: _COUNT | None
    local_physical_resource_state: Literal["within_limit", "exceeded", "unavailable"]
    shared_pool_minutes: _COUNT | None
    operator_minutes_per_delivery: _COUNT | None
    reasons: tuple[_NAME, ...] = ()


class _MultiRegionProgramData(_Record):
    """Persistable fields, separated from the content-addressed result reference."""

    program_ref: ArtifactRef
    status: _ProgramStatus
    authority_purpose: Literal["candidate_multi_region_composition"] = (
        "candidate_multi_region_composition"
    )
    local_calculations: tuple[MultiRegionLocalReading, ...]
    raw_local_roster_count: _COUNT | None
    unique_population_member_count: _COUNT | None
    duplicated_local_roster_rows: _COUNT | None
    cross_region_sample_overlaps: tuple[CrossRegionMemberOverlap, ...]
    raw_local_new_member_count: _COUNT | None
    unique_new_member_count: _COUNT | None
    duplicated_local_assignments: _COUNT | None
    cross_region_overlaps: tuple[CrossRegionMemberOverlap, ...]
    shared_operator_pool_id: _NAME
    shared_pool_minutes: _COUNT | None
    operator_minutes_per_delivery: _COUNT | None
    shared_pool_service_limit: _COUNT | None
    whole_program_resource_state: _ResourceState
    reasons: tuple[_NAME, ...]
    limitations: tuple[_NAME, ...]


class MultiRegionProgramRead(_MultiRegionProgramData):
    """Whole-population candidate result with verified local and joint readings."""

    result_ref: ArtifactRef


class _ProgramReceipt(_Record):
    ARTIFACT_KIND: ClassVar[str] = _PROGRAM_KIND
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = _PROGRAM_SCHEMA.name
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = _PROGRAM_SCHEMA.version
    ARTIFACT_MEDIA_TYPE: ClassVar[str] = "application/json"

    declaration: MultiRegionProgramDeclaration


class _ResultReceipt(_Record):
    ARTIFACT_KIND: ClassVar[str] = _RESULT_KIND
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = _RESULT_SCHEMA.name
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = _RESULT_SCHEMA.version
    ARTIFACT_MEDIA_TYPE: ClassVar[str] = "application/json"

    program_ref: ArtifactRef
    local_package_refs: tuple[ArtifactRef, ...]
    reading: _MultiRegionProgramData


def _program_inputs(value: _ProgramReceipt) -> list[InputRef]:
    return [
        input_ref_from_artifact_ref(row.package_ref, role=f"local_policy_package:{index}")
        for index, row in enumerate(value.declaration.local_calculations)
    ]


def _result_inputs(value: _ResultReceipt) -> list[InputRef]:
    return [
        input_ref_from_artifact_ref(value.program_ref, role="declared_world_program"),
        *(
            input_ref_from_artifact_ref(ref, role=f"verified_local_package:{index}")
            for index, ref in enumerate(value.local_package_refs)
        ),
    ]


def persist_multi_region_program(
    store: FileSystemCAS, declaration: MultiRegionProgramDeclaration
) -> ArtifactRef:
    """Persist one declared program that selects independent regional packages."""
    receipt = _ProgramReceipt(declaration=MultiRegionProgramDeclaration.model_validate(declaration))
    return store.put_json(
        receipt.model_dump(mode="json"),
        PutOptions(
            kind=receipt.ARTIFACT_KIND,
            media_type=receipt.ARTIFACT_MEDIA_TYPE,
            schema=_PROGRAM_SCHEMA,
            producer=_PRODUCER,
            inputs=_program_inputs(receipt),
        ),
        return_selected_profile=True,
    )


def _read_program(store: FileSystemCAS, ref: ArtifactRef) -> _ProgramReceipt:
    if ref.manifest_profile_sha256 is None:
        raise ValueError("multi_region_program_requires_exact_selected_ref")
    receipt = validate_core_model_json_artifact(_ProgramReceipt, store, ref)
    manifest = store.get_manifest(ref)
    if (
        manifest.producer != _PRODUCER
        or manifest.artifact_schema != _PROGRAM_SCHEMA
        or list(manifest.inputs) != _program_inputs(receipt)
    ):
        raise ValueError("multi_region_program_owner_or_inputs_mismatch")
    if (
        receipt.declaration.authority_purpose != "candidate_multi_region_composition"
        or "authority_purpose" not in receipt.declaration.model_fields_set
    ):
        raise ValueError("multi_region_program_authority_purpose_mismatch")
    return receipt


def _trusts_for(
    declaration: MultiRegionProgramDeclaration,
    trusts: Mapping[str, PolicyPackageTrust],
) -> dict[str, PolicyPackageTrust]:
    expected = {row.region_id for row in declaration.local_calculations}
    if set(trusts) != expected:
        raise ValueError("multi_region_trust_scope_mismatch")
    return {key: PolicyPackageTrust.model_validate(value) for key, value in trusts.items()}


def _stable_member_key(value: object) -> str:
    scalar = value.item() if isinstance(value, np.generic) else value
    if isinstance(scalar, bool):
        raise ValueError("multi_region_member_identity_boolean_not_supported")
    if isinstance(scalar, int):
        return f"int:{scalar}"
    if isinstance(scalar, str) and scalar:
        return f"str:{scalar}"
    raise ValueError("multi_region_member_identity_requires_nonempty_string_or_integer")


def _member_digest(namespace: str, key: str) -> str:
    return hashlib.sha256(f"{namespace}\0{key}".encode()).hexdigest()


def _newly_completed_member_keys(
    *,
    baseline_keys: tuple[str, ...],
    full_keys: tuple[str, ...],
    baseline_values: np.ndarray,
    full_values: np.ndarray,
    threshold: float,
) -> tuple[str, ...]:
    """Reconcile metric transitions by stable ID, independent of row order."""
    if len(baseline_keys) != baseline_values.size or len(full_keys) != full_values.size:
        raise ValueError("multi_region_member_roster_shape_mismatch")
    if len(set(baseline_keys)) != len(baseline_keys) or len(set(full_keys)) != len(full_keys):
        raise ValueError("multi_region_member_identity_not_unique")
    if set(baseline_keys) != set(full_keys):
        raise ValueError("multi_region_member_roster_changed_between_baseline_and_full")
    baseline_completed = {
        key: bool(value >= threshold)
        for key, value in zip(baseline_keys, baseline_values, strict=True)
    }
    return tuple(
        key
        for key, value in zip(full_keys, full_values, strict=True)
        if bool(value >= threshold) and not baseline_completed[key]
    )


def _composition_snapshot(
    store: FileSystemCAS,
    ref: ArtifactRef,
    candidate_id: str,
    composition_limit: ResolvedLimit | None,
    direct_read_limits: CoreJsonReadLimits | None,
) -> object:
    composition = read_executed_composition(
        store,
        ref,
        composition_limit=composition_limit,
        direct_read_limits=direct_read_limits,
    )
    admitted = admit_execution_source(store, composition.result_ref)
    snapshot = admitted.simulation_result.state_snapshot_ref
    if composition.candidate_ref != candidate_id or snapshot is None:
        raise ValueError("multi_region_native_composition_snapshot_unavailable")
    return load_state_snapshot(store, snapshot_ref=snapshot)


def _package_member_reading(
    store: FileSystemCAS,
    local: MultiRegionLocalCalculation,
    package: PolicyPackageRead,
    trust: PolicyPackageTrust,
    namespace: str,
) -> tuple[
    int | None,
    int | None,
    tuple[str, ...] | None,
    tuple[str, ...] | None,
    DesignSearchMetric,
]:
    baseline_ref = package.baseline.composition_ref
    full_ref = package.full.composition_ref
    search = read_design_search_portfolio(
        store,
        package.request.search_ref,
        trust=trust.search_trust,
        composition_limit=trust.composition_limit,
        direct_read_limits=trust.composition_direct_read_limits,
    )
    metric = next(
        (
            row
            for row in search.request.metrics
            if row.metric_id == package.request.resource_metric_id
        ),
        None,
    )
    world_ref = search.request.model_worlds.get(package.request.model_id)
    if metric is None or metric.threshold is None or world_ref is None:
        raise ValueError("multi_region_resource_metric_or_world_missing")
    if metric.population_ref != package.model_population_scope or metric.population_positions:
        raise ValueError("multi_region_resource_metric_population_scope_mismatch")
    if baseline_ref is None or full_ref is None:
        return None, None, None, None, metric
    world = load_world_model_record(store, world_ref)
    slot = world.slot_binding(metric.slot_id)
    if slot is None or slot.unit != metric.slot_unit:
        raise ValueError("multi_region_resource_slot_binding_mismatch")

    baseline_state = _composition_snapshot(
        store,
        baseline_ref,
        package.request.candidate_id,
        trust.composition_limit,
        trust.composition_direct_read_limits,
    )
    full_state = _composition_snapshot(
        store,
        full_ref,
        package.request.candidate_id,
        trust.composition_limit,
        trust.composition_direct_read_limits,
    )
    try:
        baseline_ids = np.asarray(get_state_path(baseline_state, local.member_identity_state_path))
        full_ids = np.asarray(get_state_path(full_state, local.member_identity_state_path))
        baseline_values = np.asarray(get_state_path(baseline_state, slot.state_path))
        full_values = np.asarray(get_state_path(full_state, slot.state_path))
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("multi_region_member_or_metric_state_path_unavailable") from exc

    arrays = (baseline_ids, full_ids, baseline_values, full_values)
    if any(row.ndim != 1 for row in arrays) or not (
        len(baseline_ids) == len(full_ids) == len(baseline_values) == len(full_values)
    ):
        raise ValueError("multi_region_member_roster_shape_mismatch")
    if (
        not np.issubdtype(baseline_values.dtype, np.number)
        or not np.issubdtype(full_values.dtype, np.number)
        or not np.isfinite(baseline_values).all()
        or not np.isfinite(full_values).all()
    ):
        raise ValueError("multi_region_metric_values_not_finite_numeric")
    baseline_keys = tuple(_stable_member_key(row) for row in baseline_ids)
    full_keys = tuple(_stable_member_key(row) for row in full_ids)
    newly_completed_keys = _newly_completed_member_keys(
        baseline_keys=baseline_keys,
        full_keys=full_keys,
        baseline_values=baseline_values,
        full_values=full_values,
        threshold=metric.threshold,
    )
    newly_completed = {_member_digest(namespace, key) for key in newly_completed_keys}
    if package.full.service_slots_used != len(newly_completed):
        raise ValueError("multi_region_member_count_does_not_match_verified_package")
    roster_keys = tuple(_member_digest(namespace, key) for key in full_keys)
    return len(full_keys), len(newly_completed), roster_keys, tuple(sorted(newly_completed)), metric


def _local_constraint_status(
    legal: tuple[PackageLegalReading, ...],
    hard_bounds: tuple[MeasuredBoundReading, ...],
    physical_resource: _ResourceState,
) -> _LocalConstraintStatus:
    if (
        physical_resource == "exceeded"
        or any(row.status == "inapplicable" for row in legal)
        or any(row.status == "violated" for row in hard_bounds)
    ):
        return "blocked"
    if physical_resource == "unavailable":
        return "limited"
    if any(row.status == "contested" for row in legal):
        return "contested"
    if any(row.status != "admissible" for row in legal) or any(
        row.status != "compliant" for row in hard_bounds
    ):
        return "limited"
    return "locally_consistent"


def _resource_interval_result(
    lower_bound: int | None, upper_bound: int | None, service_limit: int
) -> tuple[_ResourceState, str | None]:
    """Return only conclusions proved by the range of possible repeated-service demand."""
    if (
        service_limit < 0
        or (lower_bound is not None and lower_bound < 0)
        or (upper_bound is not None and upper_bound < 0)
    ):
        raise ValueError("multi_region_resource_bounds_must_be_nonnegative")
    if lower_bound is not None and upper_bound is not None and lower_bound > upper_bound:
        raise ValueError("multi_region_resource_bounds_inverted")
    if lower_bound is not None and lower_bound > service_limit:
        return "exceeded", "whole_program_shared_operator_pool_exceeded"
    if upper_bound is not None and upper_bound <= service_limit:
        return "within_limit", None
    if lower_bound is None or upper_bound is None:
        return "unavailable", "whole_program_shared_operator_pool_unverified"
    return "unavailable", "whole_program_shared_operator_pool_interval_crosses_limit"


def _compose_program_status(
    resource_state: _ResourceState,
    local_constraint_statuses: tuple[_LocalConstraintStatus, ...],
    local_package_statuses: tuple[_PackageStatus, ...],
    *,
    has_cross_region_overlap: bool,
) -> _ProgramStatus:
    """Compose proven block, contested overlap, and ordinary limitations in order."""
    if resource_state == "exceeded" or any(
        status == "blocked" for status in (*local_constraint_statuses, *local_package_statuses)
    ):
        return "blocked"
    if has_cross_region_overlap or any(
        status == "contested" for status in (*local_constraint_statuses, *local_package_statuses)
    ):
        return "contested"
    if resource_state == "unavailable" or any(
        status == "limited" for status in (*local_constraint_statuses, *local_package_statuses)
    ):
        return "limited"
    return "candidate_for_review"


def _read_local(
    store: FileSystemCAS,
    local: MultiRegionLocalCalculation,
    trust: PolicyPackageTrust,
    declaration: MultiRegionProgramDeclaration,
) -> tuple[
    MultiRegionLocalReading,
    tuple[str, ...] | None,
    tuple[str, ...] | None,
    str | None,
    int | None,
]:
    package = read_policy_package(store, local.package_ref, trust=trust)
    if package.district != local.region_id:
        raise ValueError("multi_region_package_region_mismatch")
    population_count, completed_count, roster_keys, member_keys, metric = _package_member_reading(
        store, local, package, trust, declaration.member_identity_namespace
    )
    capacity = read_policy_delivery_capacity(store, package.request.capacity_ref)
    matching = [
        row
        for row in capacity.buckets
        if row.channel == package.request.channel
        and row.start_on <= package.request.as_of < row.until_on
    ]
    if len(matching) != 1:
        raise ValueError("multi_region_local_capacity_bucket_unavailable")
    bucket = matching[0]
    pool = [
        row
        for row in capacity.operator_pools
        if row.pool_id == declaration.shared_operator_pool_id
        and row.start_on == bucket.start_on
        and row.until_on == bucket.until_on
    ]
    if bucket.operator_pool_id != declaration.shared_operator_pool_id or len(pool) != 1:
        raise ValueError("multi_region_shared_operator_pool_binding_mismatch")
    (selected_pool,) = pool
    local_legal = tuple(row for row in package.legal if row.measure_id in package.full.measures)
    if completed_count is None:
        physical_resource: Literal["within_limit", "exceeded", "unavailable"] = "unavailable"
    else:
        physical_resource = (
            "exceeded" if completed_count > bucket.available_slots else "within_limit"
        )
    constraint_status = _local_constraint_status(
        local_legal, package.full.hard_bounds, physical_resource
    )
    reasons = tuple(
        sorted(
            {
                *package.full.reasons,
                *(
                    ("local_physical_service_slots_exceeded",)
                    if physical_resource == "exceeded"
                    else ()
                ),
                *(
                    ("local_member_sample_unavailable",)
                    if physical_resource == "unavailable"
                    else ()
                ),
                *(
                    f"legal:{row.measure_id}:{row.reason}"
                    for row in local_legal
                    if row.status != "admissible"
                ),
                *(
                    f"bound:{row.constraint_id}:{row.reason}"
                    for row in package.full.hard_bounds
                    if row.status != "compliant"
                ),
            }
        )
    )
    reading = MultiRegionLocalReading(
        region_id=local.region_id,
        package_ref=local.package_ref,
        capacity_ref=package.request.capacity_ref,
        policy_ref=package.policy_ref,
        full_composition_ref=package.full.composition_ref,
        as_of=package.request.as_of.isoformat(),
        known_at=package.request.known_at.isoformat(),
        model_population_scope=package.model_population_scope,
        model_valid_time_scope=package.model_valid_time_scope,
        model_transaction_time=package.model_transaction_time,
        resource_metric_id=package.request.resource_metric_id,
        resource_metric_definition_ref=metric.definition_ref,
        resource_metric_slot_id=metric.slot_id,
        resource_metric_slot_unit=metric.slot_unit,
        resource_metric_population_ref=metric.population_ref,
        resource_metric_threshold=metric.threshold,
        local_package_status=package.full.status,
        local_constraint_status=constraint_status,
        capacity_evidence_status=capacity.evidence_status,
        local_hard_bounds=package.full.hard_bounds,
        local_legal_readings=local_legal,
        model_state_roster_count=population_count,
        newly_completed_member_count=completed_count,
        local_physical_slot_limit=bucket.available_slots,
        local_physical_resource_state=physical_resource,
        shared_pool_minutes=selected_pool.available_minutes,
        operator_minutes_per_delivery=bucket.operator_minutes_per_delivery,
        reasons=reasons,
    )
    return (
        reading,
        roster_keys,
        member_keys,
        bucket.until_on.isoformat() + ":" + bucket.start_on.isoformat(),
        selected_pool.available_minutes,
    )


def _compute(
    store: FileSystemCAS,
    program_ref: ArtifactRef,
    declaration: MultiRegionProgramDeclaration,
    trusts: Mapping[str, PolicyPackageTrust],
) -> _MultiRegionProgramData:
    selected_trusts = _trusts_for(declaration, trusts)
    local_rows = []
    roster_sets: dict[str, set[str]] = {}
    member_sets: dict[str, set[str]] = {}
    capacity_periods = set()
    pool_minutes = set()
    operator_minutes = set()
    comparison_scopes = set()
    for local in declaration.local_calculations:
        reading, roster_keys, completed_keys, capacity_period, selected_minutes = _read_local(
            store, local, selected_trusts[local.region_id], declaration
        )
        local_rows.append(reading)
        if roster_keys is not None:
            roster_sets[local.region_id] = set(roster_keys)
        if completed_keys is not None:
            member_sets[local.region_id] = set(completed_keys)
        capacity_periods.add(capacity_period)
        pool_minutes.add(selected_minutes)
        operator_minutes.add(reading.operator_minutes_per_delivery)
        comparison_scopes.add(
            (
                reading.as_of,
                reading.known_at,
                reading.model_population_scope,
                reading.model_valid_time_scope,
                reading.model_transaction_time,
                reading.resource_metric_id,
                artifact_ref_identity_key(reading.resource_metric_definition_ref),
                reading.resource_metric_slot_id,
                reading.resource_metric_slot_unit,
                reading.resource_metric_population_ref,
                reading.resource_metric_threshold,
            )
        )

    if (
        len(capacity_periods) != 1
        or len(pool_minutes) != 1
        or len(operator_minutes) != 1
        or len(comparison_scopes) != 1
    ):
        raise ValueError("multi_region_shared_pool_scope_or_cost_mismatch")
    selected_pool_minutes = next(iter(pool_minutes))
    selected_operator_minutes = next(iter(operator_minutes))
    all_members: dict[str, list[str]] = defaultdict(list)
    for region_id, member_ids in member_sets.items():
        for member_id in member_ids:
            all_members[member_id].append(region_id)
    overlap_counts: dict[tuple[str, ...], int] = defaultdict(int)
    for region_ids in all_members.values():
        if len(region_ids) > 1:
            overlap_counts[tuple(sorted(region_ids))] += 1
    overlaps = tuple(
        CrossRegionMemberOverlap(region_ids=regions, member_count=count)
        for regions, count in sorted(overlap_counts.items())
    )
    sample_members: dict[str, list[str]] = defaultdict(list)
    for region_id, member_ids in roster_sets.items():
        for member_id in member_ids:
            sample_members[member_id].append(region_id)
    sample_overlap_counts: dict[tuple[str, ...], int] = defaultdict(int)
    for region_ids in sample_members.values():
        if len(region_ids) > 1:
            sample_overlap_counts[tuple(sorted(region_ids))] += 1
    sample_overlaps = tuple(
        CrossRegionMemberOverlap(region_ids=regions, member_count=count)
        for regions, count in sorted(sample_overlap_counts.items())
    )
    sample_counts_available = len(roster_sets) == len(declaration.local_calculations)
    raw_roster_count = (
        sum(len(members) for members in roster_sets.values()) if sample_counts_available else None
    )
    unique_population_count = len(sample_members) if sample_counts_available else None
    duplicate_roster_rows = (
        raw_roster_count - unique_population_count
        if raw_roster_count is not None and unique_population_count is not None
        else None
    )
    counts_available = len(member_sets) == len(declaration.local_calculations)
    raw_count = sum(len(members) for members in member_sets.values()) if counts_available else None
    unique_count = len(all_members) if counts_available else None
    duplicated = (
        raw_count - unique_count if raw_count is not None and unique_count is not None else None
    )
    shared_limit = selected_pool_minutes // selected_operator_minutes
    # Known regional samples establish a lower bound even when another region
    # is unavailable; they do not establish a complete count or upper bound.
    known_unique_member_lower_bound = len(all_members)
    resource_state, resource_reason = _resource_interval_result(
        known_unique_member_lower_bound,
        raw_count if counts_available else None,
        shared_limit,
    )
    reasons = []
    if not counts_available:
        reasons.append("one_or_more_actual_member_samples_unavailable")
    if overlaps:
        reasons.append("cross_region_member_overlap_requires_program_level_review")
    if any(row.local_constraint_status == "blocked" for row in local_rows):
        reasons.append("regional_local_constraint_blocked")
    if resource_reason is not None:
        reasons.append(resource_reason)
    if any(row.local_constraint_status in {"limited", "contested"} for row in local_rows):
        reasons.append("regional_local_constraints_are_not_uniformly_admissible")
    if any(row.local_package_status != "admissible" for row in local_rows):
        reasons.append("regional_package_status_not_admissible")

    status = _compose_program_status(
        resource_state,
        tuple(row.local_constraint_status for row in local_rows),
        tuple(row.local_package_status for row in local_rows),
        has_cross_region_overlap=bool(overlaps),
    )
    return _MultiRegionProgramData(
        program_ref=program_ref,
        status=status,
        local_calculations=tuple(local_rows),
        raw_local_roster_count=raw_roster_count,
        unique_population_member_count=unique_population_count,
        duplicated_local_roster_rows=duplicate_roster_rows,
        cross_region_sample_overlaps=sample_overlaps,
        raw_local_new_member_count=raw_count,
        unique_new_member_count=unique_count,
        duplicated_local_assignments=duplicated,
        cross_region_overlaps=overlaps,
        shared_operator_pool_id=declaration.shared_operator_pool_id,
        shared_pool_minutes=selected_pool_minutes,
        operator_minutes_per_delivery=selected_operator_minutes,
        shared_pool_service_limit=shared_limit,
        whole_program_resource_state=resource_state,
        reasons=tuple(sorted(reasons)),
        limitations=(
            "candidate_model_state_identity_not_institutionally_verified",
            "shared_resource_concept_is_caller_declared",
            "cross_region_delivery_routing_and_repeat_service_semantics_not_established",
            "local_package_authority_does_not_promote_to_program_authority",
        ),
    )


def execute_multi_region_program(
    store: FileSystemCAS,
    program_ref: ArtifactRef,
    *,
    trusts: Mapping[str, PolicyPackageTrust],
) -> ArtifactRef:
    """Replay selected local packages and persist their whole-program composition."""
    receipt = _read_program(store, program_ref)
    reading = _compute(store, program_ref, receipt.declaration, trusts)
    result = _ResultReceipt(
        program_ref=program_ref,
        local_package_refs=tuple(row.package_ref for row in receipt.declaration.local_calculations),
        reading=reading,
    )
    result_ref = store.put_json(
        result.model_dump(mode="json"),
        PutOptions(
            kind=result.ARTIFACT_KIND,
            media_type=result.ARTIFACT_MEDIA_TYPE,
            schema=_RESULT_SCHEMA,
            producer=_RESULT_PRODUCER,
            inputs=_result_inputs(result),
        ),
        canon_spec=_RESULT_CANON,
        return_selected_profile=True,
    )
    return result_ref


def read_multi_region_program(
    store: FileSystemCAS,
    result_ref: ArtifactRef,
    *,
    trusts: Mapping[str, PolicyPackageTrust],
) -> MultiRegionProgramRead:
    """Reopen local packages and verify the stored whole-program reading exactly."""
    if result_ref.manifest_profile_sha256 is None:
        raise ValueError("multi_region_result_requires_exact_selected_ref")
    receipt = validate_core_model_json_artifact(_ResultReceipt, store, result_ref)
    if (
        receipt.reading.authority_purpose != "candidate_multi_region_composition"
        or "authority_purpose" not in receipt.reading.model_fields_set
    ):
        raise ValueError("multi_region_result_authority_purpose_mismatch")
    manifest = store.get_manifest(result_ref)
    _validate_result_manifest(manifest, _result_inputs(receipt))
    program = _read_program(store, receipt.program_ref)
    selected_refs = tuple(row.package_ref for row in program.declaration.local_calculations)
    if selected_refs != receipt.local_package_refs:
        raise ValueError("multi_region_result_package_denominator_mismatch")
    recomputed = _compute(store, receipt.program_ref, program.declaration, trusts)
    if recomputed != receipt.reading:
        differences = _model_equality_differences(receipt.reading, recomputed)
        detail = ",".join(differences) or "model_equality"
        raise ValueError(f"multi_region_result_replay_mismatch:{detail}")
    stored_claim = to_canonical_bytes(receipt.reading.model_dump(mode="json"), _RESULT_CANON)
    replayed_claim = to_canonical_bytes(recomputed.model_dump(mode="json"), _RESULT_CANON)
    if stored_claim != replayed_claim:
        raise ValueError("multi_region_result_replay_mismatch:canonical_claim_bytes")
    return MultiRegionProgramRead(result_ref=result_ref, **recomputed.model_dump(mode="python"))


def _validate_result_manifest(manifest: ArtifactManifest, expected_inputs: list[InputRef]) -> None:
    """Require the selected result owner and the declared numeric canon profile."""
    if (
        manifest.producer != _RESULT_PRODUCER
        or manifest.artifact_schema != _RESULT_SCHEMA
        or manifest.canon != CanonInfo.from_spec(_RESULT_CANON)
        or list(manifest.inputs) != expected_inputs
    ):
        raise ValueError("multi_region_result_owner_or_inputs_mismatch")


def _model_equality_differences(
    expected: object, actual: object, path: str = "reading"
) -> tuple[str, ...]:
    """Locate typed, private, extra, or field-level Pydantic replay differences."""
    if type(expected) is not type(actual):
        return (f"{path}.type:{type(expected).__qualname__}!={type(actual).__qualname__}",)
    if isinstance(expected, BaseModel) and isinstance(actual, BaseModel):
        if expected.__pydantic_private__ != actual.__pydantic_private__:
            return (f"{path}.__pydantic_private__",)
        if expected.__pydantic_extra__ != actual.__pydantic_extra__:
            return (f"{path}.__pydantic_extra__",)
        differences = tuple(
            difference
            for field_name in type(expected).model_fields
            for difference in _model_equality_differences(
                getattr(expected, field_name), getattr(actual, field_name), f"{path}.{field_name}"
            )
        )
        if not differences and expected != actual:
            return (f"{path}.model_equality_metadata",)
        return differences
    if isinstance(expected, dict) and isinstance(actual, dict):
        if expected.keys() != actual.keys():
            return (f"{path}.keys",)
        return tuple(
            difference
            for key in expected
            for difference in _model_equality_differences(
                expected[key], actual[key], f"{path}[{key!r}]"
            )
        )
    if isinstance(expected, (tuple, list)) and isinstance(actual, (tuple, list)):
        if len(expected) != len(actual):
            return (f"{path}.length",)
        return tuple(
            difference
            for index, (expected_item, actual_item) in enumerate(zip(expected, actual, strict=True))
            for difference in _model_equality_differences(
                expected_item, actual_item, f"{path}[{index}]"
            )
        )
    if expected != actual:
        return (f"{path}.value",)
    return ()
