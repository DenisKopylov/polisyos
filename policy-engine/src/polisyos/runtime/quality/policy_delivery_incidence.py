"""Reconcile policy cash and physical delivery against selected scenario inputs."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from itertools import pairwise
from typing import TYPE_CHECKING, Annotated, Any, Literal, Self, cast

import numpy as np
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

from polisyos.core.artifacts import (
    ArtifactRef,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    artifact_ref_identity_key,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    validate_core_model_json_artifact,
)
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts import ExecuteRequest, SimulationResultRef
from polisyos.foundry.execute import (
    admit_execution_source,
    execute,
    get_state_path,
    load_state_snapshot,
)
from polisyos.ir.governance import ORDERED_POLICY_SPEC_SCHEMA_VERSION, PolicySpec, SelectorPredicate
from polisyos.ir.trinity import load_trinity_bundle_artifact
from polisyos.runtime.quality.temporal_policy_baseline import read_temporal_policy_baseline
from polisyos.runtime.quality.world_model_record import (
    load_world_model_record,
    world_model_artifact_views,
)
from polisyos.scientist.methods.backtesting import (
    WindowedRateObservationRef,
    read_windowed_cohort_members,
    read_windowed_rate,
)
from polisyos.scientist.policy_design import load_current_policy_rule

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactStore, FileSystemCAS, InputRef
    from polisyos.pdc import WorldModelRecord
    from polisyos.runtime.quality.temporal_policy_baseline import TemporalPolicyBaselineRead
    from polisyos.scientist.policy_design import CurrentPolicyTrust


_LEGACY_RULE = "policy-delivery-incidence.v1"
_RULE = "policy-delivery-incidence.v2"
_GROUPED_RULE = "policy-delivery-incidence.v3"
_CAPACITY_KIND = "runtime.quality.policy_delivery_capacity"
_CAPACITY_SCHEMA = SchemaInfo(name=f"polisyos.{_CAPACITY_KIND}", version="1.1")
_LEGACY_CAPACITY_SCHEMA = SchemaInfo(name=f"polisyos.{_CAPACITY_KIND}", version="1.0")
_RECEIPT_KIND = "runtime.quality.policy_delivery_incidence"
_RECEIPT_SCHEMA = SchemaInfo(name=f"polisyos.{_RECEIPT_KIND}", version="1.1")
_LEGACY_RECEIPT_SCHEMA = SchemaInfo(name=f"polisyos.{_RECEIPT_KIND}", version="1.0")
_PRODUCER_V1 = ProducerInfo(component=__name__, version=_LEGACY_RULE)
_PRODUCER = ProducerInfo(component=__name__, version=_RULE)
_GROUPED_PRODUCER = ProducerInfo(component=__name__, version=_GROUPED_RULE)
_GROUPED_SCHEMA = SchemaInfo(name=f"polisyos.{_RECEIPT_KIND}", version="1.2")
_CANON = CanonSpec(forbid_floats=False, forbid_nan_inf=True)
_Name = Annotated[str, Field(min_length=1, max_length=160, pattern=r"\S")]
_Count = Annotated[int, Field(strict=True, ge=0, le=1_000_000_000)]
_Positive = Annotated[int, Field(strict=True, gt=0, le=1_000_000_000)]
_Amount = Annotated[Decimal, Field(ge=0, allow_inf_nan=False, max_digits=18, decimal_places=6)]
_Account = Literal["funding_owner", "delivery_agency", "outside_supplier"]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")


class DeliveryCapacityBucket(_Record):
    """A half-open channel interval with separate slots and staff-time capacity."""

    start_on: date
    until_on: date
    channel: _Name
    slots: _Count
    incumbent_slots: _Count = 0
    operator_minutes_per_delivery: _Positive = 1
    available_operator_minutes: _Count | None = None
    operator_pool_id: _Name | None = None
    operator_allocation_priority: _Count | None = None

    @model_validator(mode="after")
    def _valid_bucket(self) -> Self:
        if (
            self.start_on >= self.until_on
            or self.incumbent_slots > self.slots
            or (self.operator_pool_id is None and self.operator_allocation_priority is not None)
            or (self.operator_pool_id is not None and self.available_operator_minutes is not None)
        ):
            raise ValueError("delivery_capacity_bucket_invalid")
        return self

    @property
    def available_slots(self) -> int:
        """Return feasible scenario slots after prior commitments."""
        return self.slots - self.incumbent_slots

    @property
    def service_slot_limit(self) -> int:
        """Return slots constrained by each independently declared capacity."""
        physical_slots = self.available_slots
        if self.available_operator_minutes is None:
            return physical_slots
        staff_slots = self.available_operator_minutes // self.operator_minutes_per_delivery
        return min(physical_slots, staff_slots)


class OperatorCapacityPool(_Record):
    """One declared residual operator-minute budget shared by channel rows."""

    pool_id: _Name
    start_on: date
    until_on: date
    unit: Literal["operator_minute"] = "operator_minute"
    available_minutes: _Count

    @model_validator(mode="after")
    def _valid_period(self) -> Self:
        if self.start_on >= self.until_on:
            raise ValueError("delivery_operator_pool_period_invalid")
        return self


class PolicyDeliveryCapacity(_Record):
    """Declared local service-slot capacity, without legal or empirical authority."""

    case_id: _Name
    district: _Name
    revision: _Name
    evidence_status: Literal["declared_local_scenario"] = "declared_local_scenario"
    unit: Literal["service_slot"] = "service_slot"
    buckets: tuple[DeliveryCapacityBucket, ...] = Field(min_length=1, max_length=128)
    operator_pools: tuple[OperatorCapacityPool, ...] = Field(default=(), max_length=128)

    @model_validator(mode="after")
    def _distinct_buckets(self) -> Self:
        ordered = sorted(self.buckets, key=lambda row: (row.channel, row.start_on))
        if any(
            left.channel == right.channel and left.until_on > right.start_on
            for left, right in pairwise(ordered)
        ):
            raise ValueError("delivery_capacity_channel_period_overlaps")
        pools_by_id: dict[str, list[OperatorCapacityPool]] = defaultdict(list)
        for pool in self.operator_pools:
            pools_by_id[pool.pool_id].append(pool)
        for pool_id, rows in pools_by_id.items():
            pool_rows = sorted(rows, key=lambda row: (row.start_on, row.until_on))
            for left, right in pairwise(pool_rows):
                if left.start_on == right.start_on and left.until_on == right.until_on:
                    if left.available_minutes != right.available_minutes:
                        raise ValueError("delivery_operator_pool_capacity_conflict")
                    raise ValueError("delivery_operator_pool_period_duplicate")
                if left.until_on > right.start_on:
                    raise ValueError("delivery_operator_pool_period_overlaps")
            for bucket in self.buckets:
                if bucket.operator_pool_id == pool_id and not any(
                    pool.start_on == bucket.start_on and pool.until_on == bucket.until_on
                    for pool in pool_rows
                ):
                    raise ValueError("delivery_operator_pool_period_uncovered")
        declared_pool_periods = {
            (pool.pool_id, pool.start_on, pool.until_on) for pool in self.operator_pools
        }
        if any(
            bucket.operator_pool_id is not None
            and (bucket.operator_pool_id, bucket.start_on, bucket.until_on)
            not in declared_pool_periods
            for bucket in self.buckets
        ):
            raise ValueError("delivery_operator_pool_period_uncovered")
        return self

    def isolated_channel_limit(self, bucket: DeliveryCapacityBucket) -> int | None:
        """Return an exact single-channel limit when no competing workload is needed.

        A shared pool has no per-channel entitlement. Its full capacity is
        available to a channel only when it is the sole user, or all users'
        physical maxima fit together. Otherwise the joint schedule is required.
        """
        if bucket not in self.buckets:
            raise ValueError("delivery_capacity_bucket_outside_selection")
        if bucket.operator_pool_id is None:
            return bucket.service_slot_limit
        pool = next(
            item
            for item in self.operator_pools
            if (item.pool_id, item.start_on, item.until_on)
            == (bucket.operator_pool_id, bucket.start_on, bucket.until_on)
        )
        own_maximum = min(
            bucket.available_slots, pool.available_minutes // bucket.operator_minutes_per_delivery
        )
        if own_maximum == 0:
            return 0
        other_minutes = sum(
            row.available_slots * row.operator_minutes_per_delivery
            for row in self.buckets
            if row.operator_pool_id == pool.pool_id
            and row.start_on == pool.start_on
            and row.until_on == pool.until_on
            and row.channel != bucket.channel
        )
        if (
            other_minutes + own_maximum * bucket.operator_minutes_per_delivery
            > pool.available_minutes
        ):
            return None
        return own_maximum


class _LegacyDeliveryCapacityBucket(_Record):
    """The exact v1 bucket wire shape, without later operator-capacity fields."""

    start_on: date
    until_on: date
    channel: _Name
    slots: _Count
    incumbent_slots: _Count = 0
    operator_minutes_per_delivery: _Positive = 1

    @model_validator(mode="after")
    def _valid_bucket(self) -> Self:
        if self.start_on >= self.until_on or self.incumbent_slots > self.slots:
            raise ValueError("delivery_capacity_bucket_invalid")
        return self


class _LegacyPolicyDeliveryCapacity(_Record):
    """The exact v1 capacity wire shape, before independent operator budgets."""

    case_id: _Name
    district: _Name
    revision: _Name
    evidence_status: Literal["declared_local_scenario"] = "declared_local_scenario"
    unit: Literal["service_slot"] = "service_slot"
    buckets: tuple[_LegacyDeliveryCapacityBucket, ...] = Field(min_length=1, max_length=128)

    @model_validator(mode="after")
    def _distinct_buckets(self) -> Self:
        ordered = sorted(self.buckets, key=lambda row: (row.channel, row.start_on))
        if any(
            left.channel == right.channel and left.until_on > right.start_on
            for left, right in pairwise(ordered)
        ):
            raise ValueError("delivery_capacity_channel_period_overlaps")
        return self


def _schema(kind: str) -> SchemaInfo:
    return SchemaInfo(name=f"polisyos.{kind}", version="1.0")


def _persist(
    store: ArtifactStore, kind: str, payload: _Record, inputs: list[InputRef]
) -> ArtifactRef:
    grouped = isinstance(payload, _Receipt) and payload.rule_version == _GROUPED_RULE
    return store.put_json(
        payload,
        PutOptions(
            kind=kind,
            media_type="application/json",
            producer=_GROUPED_PRODUCER if grouped else _PRODUCER,
            schema=(
                _GROUPED_SCHEMA
                if grouped
                else _CAPACITY_SCHEMA
                if kind == _CAPACITY_KIND
                else _RECEIPT_SCHEMA
                if kind == _RECEIPT_KIND
                else _schema(kind)
            ),
            inputs=inputs,
        ),
        canon_spec=_CANON,
        return_selected_profile=True,
    )


def _read[T: _Record](store: ArtifactStore, kind: str, ref: ArtifactRef, model: type[T]) -> T:
    if (
        ref.kind != kind
        or ref.media_type != "application/json"
        or ref.manifest_profile_sha256 is None
    ):
        raise ValueError("delivery_exact_selected_profile_required")
    manifest = store.get_manifest(ref)
    if kind == _CAPACITY_KIND:
        if (
            manifest.artifact_schema == _LEGACY_CAPACITY_SCHEMA
            and manifest.producer == _PRODUCER_V1
        ):
            legacy = validate_core_model_json_artifact(_LegacyPolicyDeliveryCapacity, store, ref)
            capacity = PolicyDeliveryCapacity(
                case_id=legacy.case_id,
                district=legacy.district,
                revision=legacy.revision,
                evidence_status=legacy.evidence_status,
                unit=legacy.unit,
                buckets=tuple(
                    DeliveryCapacityBucket(
                        start_on=row.start_on,
                        until_on=row.until_on,
                        channel=row.channel,
                        slots=row.slots,
                        incumbent_slots=row.incumbent_slots,
                        operator_minutes_per_delivery=row.operator_minutes_per_delivery,
                    )
                    for row in legacy.buckets
                ),
            )
            return cast("T", capacity)
        if manifest.artifact_schema != _CAPACITY_SCHEMA or manifest.producer != _PRODUCER:
            raise ValueError("delivery_artifact_owner_or_schema_mismatch")
    elif kind == _RECEIPT_KIND:
        if manifest.artifact_schema != _RECEIPT_SCHEMA or manifest.producer != _PRODUCER:
            raise ValueError("delivery_artifact_owner_or_schema_mismatch")
    elif manifest.artifact_schema != _schema(kind) or manifest.producer != _PRODUCER:
        raise ValueError("delivery_artifact_owner_or_schema_mismatch")
    return validate_core_model_json_artifact(model, store, ref)


def persist_policy_delivery_capacity(
    store: ArtifactStore, capacity: PolicyDeliveryCapacity
) -> ArtifactRef:
    """Persist the caller-declared capacity as a selected candidate scenario input."""
    return _persist(store, _CAPACITY_KIND, PolicyDeliveryCapacity.model_validate(capacity), [])


def read_policy_delivery_capacity(store: ArtifactStore, ref: ArtifactRef) -> PolicyDeliveryCapacity:
    """Resolve a selected declared capacity and revalidate its entire interval cover."""
    capacity = _read(store, _CAPACITY_KIND, ref, PolicyDeliveryCapacity)
    if store.get_manifest(ref).inputs:
        raise ValueError("delivery_declared_capacity_has_unexpected_lineage")
    return capacity


def allocate_delivery_slots[T](
    available_slots: int, ranked_requests: tuple[T, ...]
) -> tuple[tuple[T, ...], tuple[T, ...]]:
    """Partition ranked requests using the selected bucket's available slots."""
    if type(available_slots) is not int or available_slots < 0:
        raise ValueError("delivery_available_slots_invalid")
    return ranked_requests[:available_slots], ranked_requests[available_slots:]


class DeliveryParticipant(_Record):
    """One scenario arrival and its separately declared intake dates."""

    subject_id: _Name
    arrived_on: date
    registered_on: date | None = None
    assigned_on: date | None = None

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.registered_on is not None and self.registered_on < self.arrived_on:
            raise ValueError("delivery_registration_precedes_arrival")
        if self.assigned_on is not None and (
            self.registered_on is None or self.assigned_on < self.registered_on
        ):
            raise ValueError("delivery_assignment_precedes_registration")
        return self


class DeliveryGroup(_Record):
    """A disjoint selected measurement cohort and its scenario arrival roster."""

    group_id: _Name
    eligibility_group: _Name
    cohort_ref: WindowedRateObservationRef
    participants: tuple[DeliveryParticipant, ...] = Field(min_length=1, max_length=2_000)


class DeliveryRoute(_Record):
    """One declared channel and the participation cost of attempting intake."""

    channel: _Name
    intake_minutes: _Count = 0
    return_trips: _Count = 0
    minutes_per_return_trip: _Count = 0


class DeliveryCashFlow(_Record):
    """An explicitly declared internal funding or transition purchase."""

    paid_on: date
    kind: Literal["funding", "transition_purchase"]
    amount: _Amount


class DeliveryOption(_Record):
    """Candidate delivery channels over one selected capacity calendar."""

    option_id: _Name
    capacity_ref: ArtifactRef
    routes: dict[_Name, DeliveryRoute] = Field(min_length=1, max_length=32)
    payment_not_before: date
    transition_minutes: _Count = 0
    cash_flows: tuple[DeliveryCashFlow, ...] = Field(default=(), max_length=128)


class PolicyDeliveryRequest(_Record):
    """Select an enacted baseline, one physical effect, and comparable delivery options."""

    baseline_ref: ArtifactRef
    native_request: ExecuteRequest
    currency: _Name
    opening_cash: dict[_Account, _Amount]
    groups: tuple[DeliveryGroup, ...] = Field(min_length=1, max_length=32)
    options: tuple[DeliveryOption, ...] = Field(min_length=1, max_length=16)

    @model_validator(mode="after")
    def _comparison_coordinates(self) -> Self:
        groups = {group.group_id for group in self.groups}
        if (
            len(groups) != len(self.groups)
            or len({option.option_id for option in self.options}) != len(self.options)
            or self.opening_cash.keys() != {"funding_owner", "delivery_agency", "outside_supplier"}
            or any(option.routes.keys() != groups for option in self.options)
        ):
            raise ValueError("delivery_group_account_or_option_denominator_invalid")
        return self


class DeliveryGroupReading(_Record):
    """Keep distinct denominators and effects conditional on service received."""

    group_id: str
    channel: str
    source_population: int
    eligible: int
    registered: int
    assigned: int
    delivered: int
    delivered_within_window: int
    pending: int
    travel_minutes: int
    return_trips: int
    participation_minutes: int
    agency_minutes: int
    wait_days_observed: int
    wait_days_denominator: int
    maximum_observed_wait_days: int | None
    maximum_pending_wait_days_at_cutoff: int | None
    native_effect_on_delivered: Decimal
    mean_native_effect_on_delivered: Decimal | None
    delivery_risk: Literal[
        "pending_at_cutoff", "eligible_not_served", "late_delivery", "none_in_scenario"
    ]


class DeliveryScheduleReading(_Record):
    """One auditable channel-period capacity and delivery row."""

    start_on: date
    until_on: date
    channel: str
    installed_slots: int
    committed_incumbent_slots: int
    remaining_slots_before_intake: int
    service_slots_after_all_limits: int = 0
    available_operator_minutes: int | None = None
    operator_pool_id: str | None = None
    operator_pool_allocation_status: Literal["resolved", "not_established"] = "resolved"
    first_eligible_by_group: dict[str, int]
    registered_by_group: dict[str, int]
    opening_queue_by_group: dict[str, int]
    assigned_by_group: dict[str, int]
    delivered_by_group: dict[str, int]
    delivered_within_window_by_group: dict[str, int]
    closing_queue_by_group: dict[str, int]
    agency_minutes_by_group: dict[str, int]
    participation_minutes_by_group: dict[str, int]
    travel_minutes_by_group: dict[str, int]
    return_trips_by_group: dict[str, int]
    agency_minutes: int
    incumbent_minutes: int


class OperatorPoolUsage(_Record):
    """One auditable pool-period budget, use and unresolved remainder."""

    pool_id: _Name
    start_on: date
    until_on: date
    available_minutes: _Count
    used_minutes: _Count
    queued_people: _Count
    allocation_status: Literal["resolved", "not_established"] = "resolved"


class CashPosting(_Record):
    """One balanced payment dated separately from the service and legal calendar."""

    paid_on: date
    kind: Literal["funding", "transition_purchase", "native_transfer", "incumbent_obligation"]
    payer: str
    recipient: str
    amount: Decimal


class CashBalance(_Record):
    """Gross flows and period closing cash by account."""

    on: date
    account: str
    opening: Decimal
    receipts: Decimal
    disbursements: Decimal
    closing: Decimal
    funding_gap: Decimal


class IncumbentObligation(_Record):
    """Persist the native baseline rule and funding while candidates are compared."""

    start_on: date
    until_on: date
    rule_ref: ArtifactRef
    native_funding_result_ref: SimulationResultRef
    forecast_obligation: Decimal


class PolicyDeliveryOptionReading(_Record):
    """Decision and operator projections from the same allocation and cash basis."""

    option_id: str
    capacity_ref: ArtifactRef
    groups: tuple[DeliveryGroupReading, ...]
    schedule: tuple[DeliveryScheduleReading, ...]
    cash_postings: tuple[CashPosting, ...]
    cash_balances: tuple[CashBalance, ...]
    total_delivered: int
    total_native_effect: Decimal
    mean_native_effect_on_delivered: Decimal | None
    agency_minutes: int
    incumbent_minutes: int
    participation_minutes: int
    transition_minutes: int
    real_person_minutes: int
    net_transfer_to_delivered: Decimal
    peak_agency_funding_gap: Decimal
    agency_funding_gap_on: date | None
    operator_pool_usage: tuple["OperatorPoolUsage", ...] = ()


@dataclass(frozen=True)
class OperatorCapacityRequest[T]:
    """One indivisible delivery request charged to a shared operator pool."""

    item: T
    channel: str
    minutes: int
    priority: int | None
    ready_on: date
    stable_id: str
    ordinal: int = 0


@dataclass(frozen=True)
class OperatorCapacityAllocation[T]:
    """Resolved shared-pool allocation or a typed priority limitation."""

    served: tuple[OperatorCapacityRequest[T], ...]
    queued: tuple[OperatorCapacityRequest[T], ...]
    used_minutes: int
    priority_established: bool


def allocate_operator_capacity[T](
    available_minutes: int,
    requests: tuple[OperatorCapacityRequest[T], ...],
) -> OperatorCapacityAllocation[T]:
    """Allocate one shared minute budget without inventing cross-channel priority."""
    if type(available_minutes) is not int or available_minutes < 0:
        raise ValueError("delivery_operator_pool_capacity_invalid")
    if any(
        type(row.minutes) is not int
        or row.minutes <= 0
        or (row.priority is not None and (type(row.priority) is not int or row.priority < 0))
        for row in requests
    ):
        raise ValueError("delivery_operator_pool_request_invalid")

    def fifo_key(row: OperatorCapacityRequest[T]) -> tuple[date, str, str, int]:
        return row.ready_on, row.stable_id, row.channel, row.ordinal

    def allocated(
        served: list[OperatorCapacityRequest[T]] | tuple[OperatorCapacityRequest[T], ...],
        queued: list[OperatorCapacityRequest[T]] | tuple[OperatorCapacityRequest[T], ...],
        *,
        priority_established: bool,
    ) -> OperatorCapacityAllocation[T]:
        partition = (*served, *queued)
        if len(partition) != len(requests) or sorted(map(id, partition)) != sorted(
            map(id, requests)
        ):
            raise ValueError("delivery_operator_pool_allocation_partition_invalid")
        return OperatorCapacityAllocation(
            tuple(served), tuple(queued), sum(row.minutes for row in served), priority_established
        )

    total_minutes = sum(row.minutes for row in requests)
    if total_minutes <= available_minutes:
        served = tuple(sorted(requests, key=lambda row: (row.priority or 0, *fifo_key(row))))
        return allocated(served, (), priority_established=True)
    channels = {row.channel for row in requests}
    if len(channels) == 1:
        ordered = sorted(requests, key=lambda row: (row.priority or 0, *fifo_key(row)))
        served = []
        queued = []
        remaining = available_minutes
        for index, row in enumerate(ordered):
            if row.minutes <= remaining:
                served.append(row)
                remaining -= row.minutes
            else:
                queued.extend(ordered[index:])
                break
        return allocated(served, queued, priority_established=True)
    if len(channels) > 1 and any(row.priority is None for row in requests):
        return allocated((), requests, priority_established=False)

    served: list[OperatorCapacityRequest[T]] = []
    queued: list[OperatorCapacityRequest[T]] = []
    remaining = available_minutes
    priorities = sorted({row.priority for row in requests if row.priority is not None})
    unresolved = False
    for priority in priorities:
        group = sorted((row for row in requests if row.priority == priority), key=fifo_key)
        group_minutes = sum(row.minutes for row in group)
        if group_minutes <= remaining:
            served.extend(group)
            remaining -= group_minutes
            continue
        if len({row.channel for row in group}) > 1:
            queued.extend(group)
            queued.extend(
                row
                for later in priorities[priorities.index(priority) + 1 :]
                for row in sorted(
                    (item for item in requests if item.priority == later), key=fifo_key
                )
            )
            unresolved = True
            break
        group_queue_start = len(queued)
        for index, row in enumerate(group):
            if row.minutes <= remaining:
                served.append(row)
                remaining -= row.minutes
            else:
                queued.extend(group[index:])
                break
        if len(queued) > group_queue_start:
            queued.extend(
                row
                for later in priorities[priorities.index(priority) + 1 :]
                for row in sorted(
                    (item for item in requests if item.priority == later), key=fifo_key
                )
            )
        break
    return allocated(served, queued, priority_established=not unresolved)


class PolicyDeliveryRead(_Record):
    """A candidate scoped delivery comparison, one basis for both intended audiences."""

    report_ref: ArtifactRef
    baseline_ref: ArtifactRef
    native_result_ref: SimulationResultRef
    case_id: str
    district: str
    currency: str
    time_zone: str
    horizon_start: date
    horizon_until: date
    incumbent_obligations: tuple[IncumbentObligation, ...]
    measurement_cohorts: dict[str, WindowedRateObservationRef]
    options: tuple[PolicyDeliveryOptionReading, ...]
    rule_version: Literal[
        "policy-delivery-incidence.v1",
        "policy-delivery-incidence.v2",
        "policy-delivery-incidence.v3",
    ]
    authority_purpose: Literal["local_candidate_delivery_scenario"] = (
        "local_candidate_delivery_scenario"
    )
    audience_roles: tuple[Literal["decision_owner", "delivery_operator"], ...] = (
        "decision_owner",
        "delivery_operator",
    )
    limitations: tuple[str, ...] = (
        "Declared cohort arrivals, access costs and slot capacities are scenario conditions.",
        "Operator minutes are separate from service slots; "
        "a missing minute capacity is unestablished.",
        "The ordered native run calculates independent direct grants from the opening state.",
        "Channel schedules project when recipients obtain those conditional grants.",
        "Physical delivery feasibility, legal eligibility and publication require owner evidence.",
        "Cash is netted by day and native currency at six decimal places.",
    )

    @model_serializer(mode="wrap")
    def _serialize_legacy_projection(
        self, handler: SerializerFunctionWrapHandler
    ) -> dict[str, Any]:
        payload = handler(self)
        if self.rule_version == _LEGACY_RULE:
            for option in payload["options"]:
                option.pop("operator_pool_usage", None)
                for row in option["schedule"]:
                    row.pop("service_slots_after_all_limits", None)
                    row.pop("available_operator_minutes", None)
                    row.pop("operator_pool_id", None)
                    row.pop("operator_pool_allocation_status", None)
        return payload


class _Receipt(_Record):
    rule_version: Literal["policy-delivery-incidence.v2", "policy-delivery-incidence.v3"]
    request: PolicyDeliveryRequest
    native_result_ref: SimulationResultRef


class _LegacyReceipt(_Record):
    """The exact v1 receipt fields, retained for honest replay."""

    rule_version: Literal["policy-delivery-incidence.v1"] = _LEGACY_RULE
    request: PolicyDeliveryRequest
    native_result_ref: SimulationResultRef


@dataclass(frozen=True)
class _Participant:
    group_id: str
    index: int
    dates: DeliveryParticipant
    eligible_on: date | None
    assignable: bool
    window_start: date | None
    window_days: int

    def delivered_within_window(self, delivered_on: date) -> bool:
        start = self.window_start
        return start is not None and start <= delivered_on <= start + timedelta(
            days=self.window_days
        )


@dataclass(frozen=True)
class _Basis:
    baseline: TemporalPolicyBaselineRead
    world: WorldModelRecord
    participants: tuple[_Participant, ...]
    capacities: dict[str, PolicyDeliveryCapacity]
    time_zone: str


def _within(value: date, start: date, until: date) -> bool:
    return start <= value < until


def _selected_subject_index(subject: str) -> int:
    index = subject.removeprefix("agent:")
    if not index.isascii() or not index.isdecimal() or str(int(index)) != index:
        raise ValueError("delivery_subject_has_no_exact_runtime_index")
    return int(index)


def _basis(
    store: FileSystemCAS, request: PolicyDeliveryRequest, trust: CurrentPolicyTrust
) -> _Basis:
    baseline = read_temporal_policy_baseline(store, request.baseline_ref, trust=trust)
    start, until = baseline.request.start_on, baseline.request.until_on
    native = request.native_request
    world = load_world_model_record(store, baseline.request.world_ref)
    views = world_model_artifact_views(world)
    if (
        request.currency != baseline.currency_unit
        or not native.return_selected_profile
        or not native.exec_config.deterministic
        or native.exec_config.max_steps != 1
        or native.registry_bundle_ref is None
        or artifact_ref_identity_key(native.registry_bundle_ref)
        != artifact_ref_identity_key(views.registry_bundle_ref)
        or artifact_ref_identity_key(native.input_bindings_ref)
        != artifact_ref_identity_key(views.input_bindings_ref)
        or native.actuation_selection_ref is not None
        or native.feedback_config_ref is not None
        or native.parameter_override_bundle_ref is not None
        or native.observed_range_bundle_ref is not None
    ):
        raise ValueError("delivery_native_comparison_basis_unverified")

    eligible_by_period = {
        (period.start_on, period.until_on): load_current_policy_rule(
            store, period.rule_edition.rule_ref
        ).eligible_groups
        for period in baseline.periods
    }
    participants = []
    all_indices: set[int] = set()
    time_zones: set[str] = set()
    for group in request.groups:
        cohort = read_windowed_rate(store, group.cohort_ref)
        time_zones.add(cohort.time_zone)
        member_ids = read_windowed_cohort_members(store, group.cohort_ref)
        if (
            cohort.population_ref != world.population_scope
            or cohort.cohort_event != "eligible"
            or cohort.window_start_event not in {"eligible", "registered", "admitted", "assigned"}
            or cohort.window_end_event not in {"delivered", "completed"}
            or cohort.selection.cohort_start != start
            or cohort.selection.cohort_end != until
            or len(group.participants) != len(member_ids)
            or {row.subject_id for row in group.participants} != set(member_ids)
        ):
            raise ValueError("delivery_selected_cohort_denominator_mismatch")
        for member in group.participants:
            index = _selected_subject_index(member.subject_id)
            if index in all_indices or any(
                not _within(day, start, until)
                for day in (member.arrived_on, member.registered_on, member.assigned_on)
                if day is not None
            ):
                raise ValueError("delivery_participant_scope_mismatch")
            all_indices.add(index)
            eligible = min(
                (
                    max(interval[0], member.arrived_on)
                    for interval, admitted in eligible_by_period.items()
                    if interval[1] > member.arrived_on and group.eligibility_group in admitted
                ),
                default=None,
            )
            assignable = member.assigned_on is not None and any(
                _within(member.assigned_on, *interval) and group.eligibility_group in admitted
                for interval, admitted in eligible_by_period.items()
            )
            window_start = {
                "eligible": eligible,
                "registered": member.registered_on,
                "admitted": member.assigned_on,
                "assigned": member.assigned_on,
            }[cohort.window_start_event]
            participants.append(
                _Participant(
                    group.group_id,
                    index,
                    member,
                    eligible,
                    assignable,
                    window_start,
                    cohort.window_days,
                )
            )

    if len(time_zones) != 1:
        raise ValueError("delivery_cohort_time_zone_mismatch")
    capacities = {}
    for option in request.options:
        capacity = read_policy_delivery_capacity(store, option.capacity_ref)
        if (capacity.case_id, capacity.district) != (
            baseline.case_id,
            baseline.request.scope.district,
        ):
            raise ValueError("delivery_capacity_outside_selected_case")
        channels = {route.channel for route in option.routes.values()}
        if {bucket.channel for bucket in capacity.buckets} != channels:
            raise ValueError("delivery_capacity_channel_inventory_mismatch")
        for channel in channels:
            buckets = sorted(
                (bucket for bucket in capacity.buckets if bucket.channel == channel),
                key=lambda bucket: bucket.start_on,
            )
            if (
                not buckets
                or buckets[0].start_on != start
                or buckets[-1].until_on != until
                or any(a.until_on != b.start_on for a, b in pairwise(buckets))
            ):
                raise ValueError("delivery_capacity_calendar_incomplete")
        if not _within(option.payment_not_before, start, until) or any(
            not _within(row.paid_on, start, until) for row in option.cash_flows
        ):
            raise ValueError("delivery_cash_flow_outside_horizon")
        capacities[option.option_id] = capacity
    return _Basis(baseline, world, tuple(participants), capacities, next(iter(time_zones)))


_ZERO = Decimal(0)
_MONEY_PRECISION = Decimal("0.000001")


def _money(value: float) -> Decimal:
    return Decimal(str(value)).quantize(_MONEY_PRECISION)


def _require_independent_grants(policy: PolicySpec, indices: set[int]) -> bool:
    """Verify exact disjoint ID coverage and identify grouped native grants."""
    grouped = False
    if policy.schema_version != ORDERED_POLICY_SPEC_SCHEMA_VERSION:
        raise ValueError("delivery_ordered_native_program_required")
    targets: set[int] = set()
    action_ids = {action.intervention_id for action in policy.interventions}
    bindings = [action for row in policy.mechanism_bindings for action in row.intervention_ids]
    if (
        policy.composition is not None
        or policy.mechanism_design is not None
        or set(bindings) != action_ids
        or len(bindings) != len(action_ids)
        or any(row.mechanism_id != "tax_subsidy" for row in policy.mechanism_bindings)
    ):
        raise ValueError("delivery_independent_native_grants_required")
    for action in policy.interventions:
        target = action.target
        if (
            action.kind != "tax_subsidy"
            or not action.enabled
            or action.strategic_response_expected
            or action.transmission_channels
            or not isinstance(target, SelectorPredicate)
            or target.field not in {"id", "agent_id"}
        ):
            raise ValueError("delivery_independent_native_grants_required")
        if target.operator == "==" and type(target.value) is int:
            members = [target.value]
        elif target.operator == "in" and isinstance(target.value, list) and target.value:
            members = target.value
            grouped = True
        else:
            raise ValueError("delivery_independent_native_grants_required")
        for member in members:
            if type(member) is not int or member in targets:
                raise ValueError("delivery_independent_native_grants_required")
            targets.add(member)
    if targets != indices:
        raise ValueError("delivery_independent_native_grant_targets_mismatch")
    return grouped


def _native_effects(
    store: FileSystemCAS, basis: _Basis, native: ExecuteRequest, ref: SimulationResultRef
) -> tuple[dict[int, Decimal], bool]:
    execution = admit_execution_source(store, ref)
    observed = execution.basis
    terminal = execution.simulation_result.state_snapshot_ref
    views = world_model_artifact_views(basis.world)
    if (
        execution.mode != "single_step_basis"
        or observed is None
        or observed.request != native
        or observed.effective_step != 0
        or terminal is None
        or artifact_ref_identity_key(observed.bound_state_snapshot_ref)
        != artifact_ref_identity_key(views.bound_state_snapshot_ref)
        or artifact_ref_identity_key(observed.data_snapshot_ref)
        != artifact_ref_identity_key(views.data_snapshot_ref)
    ):
        raise ValueError("delivery_native_execution_binding_mismatch")
    selected_policy = load_trinity_bundle_artifact(
        ensure_ir_artifact_store(store), observed.trinity_bundle_ref
    ).policy_spec
    indices = {item.index for item in basis.participants}
    grouped = _require_independent_grants(selected_policy, indices)

    world = basis.world
    income = world.slot_binding("agents.income")
    treasury = world.slot_binding("government.balance")
    if income is None or treasury is None:
        raise ValueError("delivery_native_finance_slots_missing")
    first = load_state_snapshot(store, snapshot_ref=observed.bound_state_snapshot_ref)
    last = load_state_snapshot(store, snapshot_ref=terminal)
    active = np.asarray(get_state_path(first, "agents.active"))
    still_active = np.asarray(get_state_path(last, "agents.active"))
    opening_income = np.asarray(get_state_path(first, income.state_path))
    closing_income = np.asarray(get_state_path(last, income.state_path))
    opening_cash = np.asarray(get_state_path(first, treasury.state_path))
    closing_cash = np.asarray(get_state_path(last, treasury.state_path))
    if (
        active.ndim != 1
        or active.dtype.kind != "b"
        or not np.array_equal(still_active, active)
        or not indices <= set(np.flatnonzero(active).tolist())
        or opening_income.shape != active.shape
        or closing_income.shape != active.shape
        or opening_cash.shape != ()
        or closing_cash.shape != ()
        or any(
            value.dtype.kind not in "fiu" or not np.isfinite(value).all()
            for value in (opening_income, closing_income, opening_cash, closing_cash)
        )
    ):
        raise ValueError("delivery_native_finance_shape_or_population_mismatch")
    deltas = {
        idx: _money(float(after) - float(before))
        for idx, (before, after) in enumerate(zip(opening_income, closing_income, strict=True))
    }
    treasury_debit = _money(float(opening_cash.item()) - float(closing_cash.item()))
    if (
        any(value < 0 or (index not in indices and value) for index, value in deltas.items())
        or sum(deltas.values(), _ZERO) != treasury_debit
    ):
        raise ValueError("delivery_native_transfer_not_balanced_in_selected_population")
    return {index: deltas[index] for index in sorted(indices)}, grouped


@dataclass(frozen=True)
class _Served:
    on: date
    agency_minutes: int


def _group_count(group_ids: tuple[str, ...], people: tuple[_Participant, ...]) -> dict[str, int]:
    count = dict.fromkeys(group_ids, 0)
    for person in people:
        count[person.group_id] += 1
    return count


def _assignment_date(participant: _Participant) -> date:
    assigned = participant.dates.assigned_on
    if assigned is None:
        raise ValueError("delivery_assignable_participant_missing_assignment")
    return assigned


def _allocate(
    option: DeliveryOption, basis: _Basis
) -> tuple[tuple[DeliveryScheduleReading, ...], dict[int, _Served], tuple[OperatorPoolUsage, ...]]:
    capacity = basis.capacities[option.option_id]
    scheduled = []
    served = {}
    pool_usage = []
    by_channel: dict[str, tuple[str, ...]] = {}
    for channel in sorted({route.channel for route in option.routes.values()}):
        by_channel[channel] = tuple(
            sorted(group for group, route in option.routes.items() if route.channel == channel)
        )
    pending: dict[str, tuple[_Participant, ...]] = dict.fromkeys(by_channel, ())
    periods: dict[tuple[date, date], list[DeliveryCapacityBucket]] = defaultdict(list)
    for bucket in capacity.buckets:
        periods[bucket.start_on, bucket.until_on].append(bucket)
    for (start_on, until_on), period_buckets in sorted(periods.items()):
        contexts = {}
        for bucket in sorted(period_buckets, key=lambda row: row.channel):
            group_ids = by_channel[bucket.channel]
            cohort = tuple(row for row in basis.participants if row.group_id in group_ids)
            newly_eligible = tuple(
                row
                for row in cohort
                if row.eligible_on is not None
                and _within(row.eligible_on, bucket.start_on, bucket.until_on)
            )
            registered = _group_count(
                group_ids,
                tuple(
                    row
                    for row in cohort
                    if row.dates.registered_on is not None
                    and _within(row.dates.registered_on, bucket.start_on, bucket.until_on)
                ),
            )
            trips = {
                group: registered[group] * option.routes[group].return_trips for group in group_ids
            }
            travel = {
                group: trips[group] * option.routes[group].minutes_per_return_trip
                for group in group_ids
            }
            added = tuple(
                sorted(
                    (
                        participant
                        for participant in cohort
                        if participant.assignable
                        and _within(_assignment_date(participant), bucket.start_on, bucket.until_on)
                    ),
                    key=lambda participant: (_assignment_date(participant), participant.index),
                )
            )
            opening = pending[bucket.channel]
            physical_candidates, physical_queue = allocate_delivery_slots(
                bucket.available_slots, (*opening, *added)
            )
            contexts[bucket.channel] = {
                "bucket": bucket,
                "group_ids": group_ids,
                "newly_eligible": newly_eligible,
                "registered": registered,
                "trips": trips,
                "travel": travel,
                "added": added,
                "opening": opening,
                "physical_candidates": physical_candidates,
                "physical_queue": physical_queue,
                "completing": (),
                "allocation_status": "resolved",
                "pool_available_minutes": bucket.available_operator_minutes,
            }

        channels_by_pool: dict[str, list[str]] = defaultdict(list)
        for channel, context in contexts.items():
            bucket = context["bucket"]
            if bucket.operator_pool_id is None:
                completing, pending[channel] = allocate_delivery_slots(
                    bucket.service_slot_limit,
                    (*context["opening"], *context["added"]),
                )
                context["completing"] = completing
            else:
                channels_by_pool[bucket.operator_pool_id].append(channel)

        for pool_id, pool_channels in sorted(channels_by_pool.items()):
            pool = next(
                row
                for row in capacity.operator_pools
                if row.pool_id == pool_id and row.start_on == start_on and row.until_on == until_on
            )
            requests = tuple(
                OperatorCapacityRequest(
                    item=participant,
                    channel=channel,
                    minutes=contexts[channel]["bucket"].operator_minutes_per_delivery,
                    priority=contexts[channel]["bucket"].operator_allocation_priority,
                    ready_on=_assignment_date(participant),
                    stable_id=f"{participant.index:012d}",
                    ordinal=ordinal,
                )
                for channel in sorted(pool_channels)
                for ordinal, participant in enumerate(contexts[channel]["physical_candidates"])
            )
            allocation = allocate_operator_capacity(pool.available_minutes, requests)
            served_by_channel: dict[str, list[_Participant]] = defaultdict(list)
            queued_by_channel: dict[str, list[_Participant]] = defaultdict(list)
            for request_row in allocation.served:
                served_by_channel[request_row.channel].append(request_row.item)
            for request_row in allocation.queued:
                queued_by_channel[request_row.channel].append(request_row.item)
            for channel in pool_channels:
                context = contexts[channel]
                bucket = context["bucket"]
                context["completing"] = tuple(served_by_channel[channel])
                context["allocation_status"] = (
                    "resolved" if allocation.priority_established else "not_established"
                )
                context["pool_available_minutes"] = pool.available_minutes
                pending[channel] = tuple(
                    sorted(
                        (*queued_by_channel[channel], *context["physical_queue"]),
                        key=lambda participant: (_assignment_date(participant), participant.index),
                    )
                )
            pool_usage.append(
                OperatorPoolUsage(
                    pool_id=pool_id,
                    start_on=start_on,
                    until_on=until_on,
                    available_minutes=pool.available_minutes,
                    used_minutes=allocation.used_minutes,
                    queued_people=sum(len(pending[channel]) for channel in pool_channels),
                    allocation_status=(
                        "resolved" if allocation.priority_established else "not_established"
                    ),
                )
            )

        for channel, context in sorted(contexts.items()):
            bucket = context["bucket"]
            completing = context["completing"]
            if bucket.operator_pool_id is None:
                pending[channel] = allocate_delivery_slots(
                    bucket.service_slot_limit,
                    (*context["opening"], *context["added"]),
                )[1]
            for participant in completing:
                served[participant.index] = _Served(
                    max(bucket.start_on, _assignment_date(participant)),
                    bucket.operator_minutes_per_delivery,
                )
            in_window = tuple(
                participant
                for participant in completing
                if participant.delivered_within_window(served[participant.index].on)
            )
            group_ids = context["group_ids"]
            delivered = _group_count(group_ids, completing)
            scheduled.append(
                DeliveryScheduleReading(
                    start_on=bucket.start_on,
                    until_on=bucket.until_on,
                    channel=bucket.channel,
                    installed_slots=bucket.slots,
                    committed_incumbent_slots=bucket.incumbent_slots,
                    remaining_slots_before_intake=bucket.available_slots,
                    service_slots_after_all_limits=(
                        bucket.service_slot_limit
                        if bucket.operator_pool_id is None
                        else len(completing)
                    ),
                    available_operator_minutes=context["pool_available_minutes"],
                    operator_pool_id=bucket.operator_pool_id,
                    operator_pool_allocation_status=context["allocation_status"],
                    first_eligible_by_group=_group_count(group_ids, context["newly_eligible"]),
                    registered_by_group=context["registered"],
                    opening_queue_by_group=_group_count(group_ids, context["opening"]),
                    assigned_by_group=_group_count(group_ids, context["added"]),
                    delivered_by_group=delivered,
                    delivered_within_window_by_group=_group_count(group_ids, in_window),
                    closing_queue_by_group=_group_count(group_ids, pending[channel]),
                    agency_minutes_by_group={
                        group: delivered[group] * bucket.operator_minutes_per_delivery
                        for group in group_ids
                    },
                    participation_minutes_by_group={
                        group: context["travel"][group]
                        + context["registered"][group] * option.routes[group].intake_minutes
                        for group in group_ids
                    },
                    travel_minutes_by_group=context["travel"],
                    return_trips_by_group=context["trips"],
                    agency_minutes=len(completing) * bucket.operator_minutes_per_delivery,
                    incumbent_minutes=bucket.incumbent_slots * bucket.operator_minutes_per_delivery,
                )
            )
    return tuple(scheduled), served, tuple(pool_usage)


def _group_reading(
    group_id: str,
    route: DeliveryRoute,
    basis: _Basis,
    served: dict[int, _Served],
    effects: dict[int, Decimal],
) -> DeliveryGroupReading:
    people = [row for row in basis.participants if row.group_id == group_id]
    eligible = sum(row.eligible_on is not None for row in people)
    registered = sum(row.dates.registered_on is not None for row in people)
    assigned = sum(row.assignable for row in people)
    delivered = [row for row in people if row.index in served]
    waiting = [
        (served[row.index].on - (row.dates.registered_on or row.dates.arrived_on)).days
        for row in delivered
    ]
    pending_waits = [
        (basis.baseline.request.until_on - timedelta(days=1) - _assignment_date(row)).days
        for row in people
        if row.assignable and row.index not in served
    ]
    travel = registered * route.return_trips * route.minutes_per_return_trip
    in_window = sum(row.delivered_within_window(served[row.index].on) for row in delivered)
    effect = sum((effects[row.index] for row in delivered), _ZERO)
    return DeliveryGroupReading(
        group_id=group_id,
        channel=route.channel,
        source_population=len(people),
        eligible=eligible,
        registered=registered,
        assigned=assigned,
        delivered=len(delivered),
        delivered_within_window=in_window,
        pending=assigned - len(delivered),
        travel_minutes=travel,
        return_trips=registered * route.return_trips,
        participation_minutes=travel + registered * route.intake_minutes,
        agency_minutes=sum(served[row.index].agency_minutes for row in delivered),
        wait_days_observed=sum(waiting),
        wait_days_denominator=len(waiting),
        maximum_observed_wait_days=max(waiting, default=None),
        maximum_pending_wait_days_at_cutoff=max(pending_waits, default=None),
        native_effect_on_delivered=effect,
        mean_native_effect_on_delivered=effect / len(delivered) if delivered else None,
        delivery_risk=(
            "pending_at_cutoff"
            if assigned > len(delivered)
            else "eligible_not_served"
            if eligible > len(delivered)
            else "late_delivery"
            if in_window < len(delivered)
            else "none_in_scenario"
        ),
    )


def _postings(
    option: DeliveryOption,
    basis: _Basis,
    served: dict[int, _Served],
    effects: dict[int, Decimal],
) -> tuple[CashPosting, ...]:
    postings = [
        CashPosting(
            paid_on=flow.paid_on,
            amount=flow.amount,
            kind=flow.kind,
            payer="funding_owner" if flow.kind == "funding" else "delivery_agency",
            recipient="delivery_agency" if flow.kind == "funding" else "outside_supplier",
        )
        for flow in option.cash_flows
    ]
    for period in basis.baseline.periods:
        postings.extend(
            CashPosting(
                paid_on=period.start_on + timedelta(days=lag),
                kind="incumbent_obligation",
                payer="delivery_agency",
                recipient="incumbent_recipients",
                amount=_money(period.enacted.daily_cost),
            )
            for lag in range((period.until_on - period.start_on).days)
            if period.enacted.daily_cost
        )
    native: dict[tuple[date, str], Decimal] = defaultdict(Decimal)
    for row in basis.participants:
        if (delivery := served.get(row.index)) is not None:
            due = max(delivery.on, option.payment_not_before)
            native[(due, row.group_id)] += effects[row.index]
    postings.extend(
        CashPosting(
            paid_on=day,
            kind="native_transfer",
            payer="delivery_agency",
            recipient=f"cohort:{group}",
            amount=amount,
        )
        for (day, group), amount in native.items()
        if amount
    )
    return tuple(
        sorted(postings, key=lambda p: (p.paid_on, p.kind, p.payer, p.recipient, p.amount))
    )


def _cash_book(
    opening_cash: dict[_Account, Decimal],
    postings: tuple[CashPosting, ...],
    calendar: tuple[date, ...],
    cohort_accounts: tuple[str, ...],
) -> tuple[tuple[CashBalance, ...], Decimal, date | None]:
    incoming: dict[tuple[date, str], Decimal] = defaultdict(Decimal)
    outgoing: dict[tuple[date, str], Decimal] = defaultdict(Decimal)
    accounts = {*opening_cash, *cohort_accounts, "incumbent_recipients"}
    for posting in postings:
        accounts.update((posting.payer, posting.recipient))
        incoming[(posting.paid_on, posting.recipient)] += posting.amount
        outgoing[(posting.paid_on, posting.payer)] += posting.amount
    balances = {account: opening_cash.get(account, _ZERO) for account in sorted(accounts)}
    initial_total = sum(balances.values(), _ZERO)
    rows = []
    largest_gap, gap_on = _ZERO, None
    for day in sorted(set(calendar) | {posting.paid_on for posting in postings}):
        for account, opening in balances.items():
            receipts, disbursements = incoming[day, account], outgoing[day, account]
            closing = opening + receipts - disbursements
            balances[account] = closing
            deficit = max(_ZERO, -closing)
            if account == "delivery_agency" and deficit > largest_gap:
                largest_gap, gap_on = deficit, day
            rows.append(
                CashBalance(
                    on=day,
                    account=account,
                    opening=opening,
                    receipts=receipts,
                    disbursements=disbursements,
                    closing=closing,
                    funding_gap=deficit,
                )
            )
        if sum(balances.values(), _ZERO) != initial_total:
            raise ValueError("delivery_cash_postings_do_not_balance")
    return tuple(rows), largest_gap, gap_on


def _option_read(
    request: PolicyDeliveryRequest,
    option: DeliveryOption,
    basis: _Basis,
    effects: dict[int, Decimal],
) -> PolicyDeliveryOptionReading:
    schedule, served, pool_usage = _allocate(option, basis)
    groups = tuple(
        _group_reading(group, route, basis, served, effects)
        for group, route in sorted(option.routes.items())
    )
    cash = _postings(option, basis, served, effects)
    balances, gap, gap_on = _cash_book(
        request.opening_cash,
        cash,
        tuple(row.start_on for row in schedule),
        tuple(f"cohort:{group.group_id}" for group in groups),
    )
    agency = sum(group.agency_minutes for group in groups)
    participation = sum(group.participation_minutes for group in groups)
    incumbent = sum(row.incumbent_minutes for row in schedule)
    total_effect = sum((group.native_effect_on_delivered for group in groups), _ZERO)
    return PolicyDeliveryOptionReading(
        option_id=option.option_id,
        capacity_ref=option.capacity_ref,
        groups=groups,
        schedule=schedule,
        cash_postings=cash,
        cash_balances=balances,
        total_delivered=len(served),
        total_native_effect=total_effect,
        mean_native_effect_on_delivered=total_effect / len(served) if served else None,
        agency_minutes=agency,
        incumbent_minutes=incumbent,
        participation_minutes=participation,
        transition_minutes=option.transition_minutes,
        real_person_minutes=agency + incumbent + participation + option.transition_minutes,
        net_transfer_to_delivered=sum(
            (row.amount for row in cash if row.kind == "native_transfer"),
            _ZERO,
        ),
        peak_agency_funding_gap=gap,
        agency_funding_gap_on=gap_on,
        operator_pool_usage=pool_usage,
    )


def _inputs(receipt: _Receipt | _LegacyReceipt) -> list[InputRef]:
    request = receipt.request
    return [
        input_ref_from_artifact_ref(request.baseline_ref, role="temporal_baseline"),
        input_ref_from_artifact_ref(receipt.native_result_ref, role="native_ordered_effect"),
        *(
            input_ref_from_artifact_ref(group.cohort_ref, role=f"cohort:{group.group_id}")
            for group in request.groups
        ),
        *(
            input_ref_from_artifact_ref(option.capacity_ref, role=f"capacity:{option.option_id}")
            for option in request.options
        ),
    ]


def _read_receipt(store: FileSystemCAS, ref: ArtifactRef) -> _Receipt | _LegacyReceipt:
    if (
        ref.kind != _RECEIPT_KIND
        or ref.media_type != "application/json"
        or ref.manifest_profile_sha256 is None
    ):
        raise ValueError("delivery_exact_selected_profile_required")
    manifest = store.get_manifest(ref)
    if manifest.artifact_schema == _LEGACY_RECEIPT_SCHEMA and manifest.producer == _PRODUCER_V1:
        return validate_core_model_json_artifact(_LegacyReceipt, store, ref)
    if (manifest.artifact_schema == _RECEIPT_SCHEMA and manifest.producer == _PRODUCER) or (
        manifest.artifact_schema == _GROUPED_SCHEMA and manifest.producer == _GROUPED_PRODUCER
    ):
        receipt = validate_core_model_json_artifact(_Receipt, store, ref)
        if (receipt.rule_version == _GROUPED_RULE) != (manifest.artifact_schema == _GROUPED_SCHEMA):
            raise ValueError("delivery_receipt_rule_mismatch")
        return receipt
    raise ValueError("delivery_artifact_owner_or_schema_mismatch")


def _require_v1_capacity_inputs(store: FileSystemCAS, request: PolicyDeliveryRequest) -> None:
    for option in request.options:
        manifest = store.get_manifest(option.capacity_ref)
        if manifest.artifact_schema != _LEGACY_CAPACITY_SCHEMA or manifest.producer != _PRODUCER_V1:
            raise ValueError("delivery_v1_capacity_version_not_admitted")


def execute_policy_delivery_incidence(
    store: FileSystemCAS,
    request: PolicyDeliveryRequest,
    *,
    trust: CurrentPolicyTrust,
) -> ArtifactRef:
    """Execute the selected native grant and persist its resource-comparison basis."""
    request = PolicyDeliveryRequest.model_validate(request)
    basis = _basis(store, request, trust)
    native = execute(store, request.native_request)
    if not native.ok or native.simulation_result_ref is None:
        raise ValueError("delivery_native_foundry_execution_refused")
    _, grouped = _native_effects(store, basis, request.native_request, native.simulation_result_ref)
    receipt = _Receipt(
        rule_version=_GROUPED_RULE if grouped else _RULE,
        request=request,
        native_result_ref=native.simulation_result_ref,
    )
    return _persist(store, _RECEIPT_KIND, receipt, _inputs(receipt))


def read_policy_delivery_incidence(
    store: FileSystemCAS,
    ref: ArtifactRef,
    *,
    trust: CurrentPolicyTrust,
) -> PolicyDeliveryRead:
    """Recompute both policy-decision and operator views from exact native receipts."""
    receipt = _read_receipt(store, ref)
    rule_version = _LEGACY_RULE if isinstance(receipt, _LegacyReceipt) else receipt.rule_version
    if rule_version == _LEGACY_RULE:
        _require_v1_capacity_inputs(store, receipt.request)
    if list(store.get_manifest(ref).inputs) != _inputs(receipt):
        raise ValueError("delivery_receipt_lineage_mismatch")
    request = receipt.request
    basis = _basis(store, request, trust)
    effects, grouped = _native_effects(
        store, basis, request.native_request, receipt.native_result_ref
    )
    if grouped != (rule_version == _GROUPED_RULE):
        raise ValueError("delivery_native_target_rule_mismatch")
    baseline = basis.baseline
    return PolicyDeliveryRead(
        report_ref=ref,
        baseline_ref=request.baseline_ref,
        native_result_ref=receipt.native_result_ref,
        case_id=baseline.case_id,
        district=baseline.request.scope.district,
        currency=request.currency,
        time_zone=basis.time_zone,
        horizon_start=baseline.request.start_on,
        horizon_until=baseline.request.until_on,
        incumbent_obligations=tuple(
            IncumbentObligation(
                start_on=period.start_on,
                until_on=period.until_on,
                rule_ref=period.rule_edition.rule_ref,
                native_funding_result_ref=period.enacted.result_ref,
                forecast_obligation=_money(period.enacted.total_cost),
            )
            for period in baseline.periods
        ),
        measurement_cohorts={group.group_id: group.cohort_ref for group in request.groups},
        options=tuple(_option_read(request, option, basis, effects) for option in request.options),
        rule_version=rule_version,
    )
