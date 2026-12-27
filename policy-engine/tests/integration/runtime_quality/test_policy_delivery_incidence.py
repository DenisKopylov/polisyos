"""Read delivery incidence against a real ordered Foundry grant and L05 cohort rates."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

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
from polisyos.core.contracts import (
    CompileRequest,
    ExecPlan,
    ExecuteRequest,
    FoundryExecConfig,
    FoundryInputBindingsRef,
    ProgramGraph,
    SelectedVariableBindingRef,
    VariableRepresentation,
    VariableRepresentationRef,
    WindowedRateDefinition,
    variable_representation_manifest_inputs,
)
from polisyos.foundry.compile.api import compile as compile_foundry
from polisyos.ir.governance import (
    ORDERED_POLICY_SPEC_SCHEMA_VERSION,
    InterventionSpec,
    MechanismBinding,
    PolicySpec,
)
from polisyos.ir.trinity import load_trinity_bundle_artifact, persist_trinity_bundle_artifact
from polisyos.runtime.quality.policy_delivery_incidence import (
    DeliveryCapacityBucket,
    DeliveryCashFlow,
    DeliveryGroup,
    DeliveryOption,
    DeliveryParticipant,
    DeliveryRoute,
    OperatorCapacityPool,
    OperatorCapacityRequest,
    PolicyDeliveryCapacity,
    PolicyDeliveryRead,
    PolicyDeliveryRequest,
    allocate_operator_capacity,
    execute_policy_delivery_incidence,
    persist_policy_delivery_capacity,
    read_policy_delivery_capacity,
    read_policy_delivery_incidence,
)
from polisyos.runtime.quality.temporal_policy_baseline import read_temporal_policy_baseline
from polisyos.runtime.quality.world_model_record import (
    load_world_model_record,
    world_model_artifact_views,
)
from polisyos.scientist.methods.backtesting.windowed_measurement import (
    WindowedMeasurementEvent,
    WindowedMeasurementEvents,
    WindowedRateObservationRef,
    WindowedRateSelection,
    materialize_windowed_rate,
    persist_windowed_measurement_events,
)
from polisyos.scientist.policy_design.schema import (
    PolicyCandidateSchema,
    TargetPopulationSpec,
    persist_policy_candidate_schema,
)
from tests._helpers.artifacts import (
    make_variable_semantic_definition,
    put_selected_variable_contract,
)
from tests._helpers.candidate_mechanism_registry import _produce_baseline

if TYPE_CHECKING:
    from pathlib import Path

    from polisyos.core.artifacts import FileSystemCAS
    from polisyos.runtime.quality.temporal_policy_baseline import TemporalPolicyBaselineRead
    from polisyos.scientist.policy_design import CurrentPolicyTrust


_START = date(2026, 1, 31)
_LATER = date(2026, 2, 1)
_DELAYED = date(2026, 2, 2)
_END = date(2026, 2, 3)
_DAYS = (_START, _LATER, _DELAYED)


def _compile_grant(
    store: FileSystemCAS, baseline: TemporalPolicyBaselineRead, *, repeat_target: bool = False
) -> ExecuteRequest:
    world = load_world_model_record(store, baseline.request.world_ref)
    views = world_model_artifact_views(world)
    plan = validate_core_model_json_artifact(ExecPlan, store, baseline.request.exec_plan_ref)
    graph = validate_core_model_json_artifact(ProgramGraph, store, plan.program_ref)
    ir = ensure_ir_artifact_store(store)
    template = load_trinity_bundle_artifact(ir, graph.ir_ref)
    policy = PolicySpec(
        schema_version=ORDERED_POLICY_SPEC_SCHEMA_VERSION,
        policy_id="ordered_delivery_grant",
        interventions=[
            InterventionSpec.model_validate(
                {
                    "intervention_id": action,
                    "kind": "tax_subsidy",
                    "target": {
                        "kind": "predicate",
                        "field": "id",
                        "operator": "==",
                        "value": 0 if repeat_target else idx,
                    },
                    "schedule": {"start_step": 0, "duration_steps": 1},
                    "priority": idx,
                    "execution_prerequisites": ["first"] if idx else [],
                    "params": {"rate": Decimal(".25")},
                }
            )
            for idx, action in enumerate(("first", "second"))
        ],
        mechanism_bindings=[
            MechanismBinding(
                binding_id=f"{name}_grant",
                mechanism_id="tax_subsidy",
                intervention_ids=[name],
            )
            for name in ("first", "second")
        ],
    )
    trinity = template.model_copy(update={"policy_spec": policy})
    candidate = persist_policy_candidate_schema(
        store,
        PolicyCandidateSchema(
            candidate_id="ordered_delivery_grant",
            trinity_bundle=trinity,
            target_population=TargetPopulationSpec(
                population_id=world.population_scope,
                description="Residents of the selected local grant scenario.",
            ),
        ),
        inputs=[
            input_ref_from_artifact_ref(views.data_snapshot_ref, role="world_model_data_snapshot"),
            input_ref_from_artifact_ref(views.registry_bundle_ref, role="world_model_registry"),
        ],
        return_selected_profile=True,
    )
    trinity_ref = persist_trinity_bundle_artifact(
        ir,
        trinity,
        inputs=[input_ref_from_artifact_ref(candidate, role="policy_candidate")],
    )
    compiled = compile_foundry(
        store,
        CompileRequest(
            input_kind="trinity",
            policy_ref=ArtifactRef.model_validate(trinity_ref.model_dump(mode="python")),
            registry_bundle_ref=views.registry_bundle_ref,
            return_selected_profile=True,
        ),
    )
    assert compiled.ok and compiled.exec_plan_ref, compiled.notes
    return ExecuteRequest(
        exec_plan_ref=compiled.exec_plan_ref,
        registry_bundle_ref=views.registry_bundle_ref,
        input_bindings_ref=FoundryInputBindingsRef.model_validate(
            views.input_bindings_ref.model_dump(mode="python")
        ),
        exec_config=FoundryExecConfig(max_steps=1, seed=23, deterministic=True),
        return_selected_profile=True,
    )


def _cohort(
    store: FileSystemCAS, group: str, index: int, revision: str
) -> WindowedRateObservationRef:
    measure, denominator, numerator = (
        make_variable_semantic_definition(store, f"local.{group}_{term}")[0]
        for term in ("completed_rate", "eligible", "completed")
    )
    coverage = f"district:north:incidence:{group}"
    representation = VariableRepresentation(
        schema_version="polisyos.catalog.variable_representation.v4",
        representation_id=f"local.{group}_service",
        revision=revision,
        semantic_definition_ref=measure,
        quantity_kind="outcome",
        measure_form="rate",
        unit_id="ratio",
        scale_to_unit=Decimal(1),
        numerator_ref=numerator,
        denominator_ref=denominator,
        time_support="period_rate",
        temporal_granularity="day",
        population_ref="resident",
        windowed_rate=WindowedRateDefinition(
            title="Delivery within one day of registration",
            cohort_event="eligible",
            start_event="registered",
            end_event="completed",
            window_days=1,
            channels=("counter",),
            time_zone="UTC",
            coverage_ref=coverage,
        ),
    )
    representation_ref = VariableRepresentationRef.model_validate(
        put_selected_variable_contract(
            store,
            representation,
            version="4.0",
            inputs=variable_representation_manifest_inputs(representation),
        ).model_dump(mode="python")
    )
    start = datetime.combine(_START, time.min, tzinfo=UTC)
    observed = datetime.combine(_END + timedelta(days=1), time.min, tzinfo=UTC)
    panel = WindowedMeasurementEvents(
        population_ref="resident",
        coverage_ref=coverage,
        coverage_start=start,
        observed_through=observed,
        available_at=observed,
        events=tuple(
            WindowedMeasurementEvent(
                event_id=f"{group}:{index}:{event}",
                subject_id=f"agent:{index}",
                event=event,
                channel="counter",
                occurred_at=start,
            )
            for event in ("eligible", "registered", "completed")
        ),
    )
    raw = store.put_json(
        panel.model_dump(mode="json"),
        PutOptions(kind="test.district_delivery_events", media_type="application/json"),
        return_selected_profile=True,
    )
    panel_ref = persist_windowed_measurement_events(
        store, panel, source_ref=SelectedVariableBindingRef.model_validate(raw.model_dump())
    )
    return materialize_windowed_rate(
        store,
        WindowedRateSelection(
            representation_ref=representation_ref,
            event_panel_ref=panel_ref,
            cohort_start=_START,
            cohort_end=_END,
            as_of=observed,
        ),
    )


def _groups(store: FileSystemCAS, *, swapped: bool = False) -> tuple[DeliveryGroup, ...]:
    return tuple(
        DeliveryGroup(
            group_id=group,
            eligibility_group="resident",
            cohort_ref=_cohort(store, group, index, "cohort-2" if swapped else "cohort-1"),
            participants=(
                DeliveryParticipant(
                    subject_id=f"agent:{index}",
                    arrived_on=_START,
                    registered_on=_START,
                    assigned_on=_START,
                ),
            ),
        )
        for group, index in zip(
            ("access", "no_access"),
            (1, 0) if swapped else (0, 1),
            strict=True,
        )
    )


def _buckets(
    channel: str, seats: tuple[int, int, int], *, minutes: int, incumbent: int = 0
) -> tuple[DeliveryCapacityBucket, ...]:
    return tuple(
        DeliveryCapacityBucket(
            start_on=day,
            until_on=day + timedelta(days=1),
            channel=channel,
            slots=capacity + (incumbent if day == _START else 0),
            incumbent_slots=incumbent if day == _START else 0,
            operator_minutes_per_delivery=minutes,
        )
        for day, capacity in zip(_DAYS, seats, strict=True)
    )


def _option(
    store: FileSystemCAS,
    name: str,
    routes: dict[str, DeliveryRoute],
    buckets: tuple[DeliveryCapacityBucket, ...],
    *,
    pay_on: date = _START,
) -> DeliveryOption:
    capacity = persist_policy_delivery_capacity(
        store,
        PolicyDeliveryCapacity(
            case_id="district-access", district="north", revision=name, buckets=buckets
        ),
    )
    return DeliveryOption(
        option_id=name,
        capacity_ref=capacity,
        routes=routes,
        payment_not_before=pay_on,
        transition_minutes=2,
        cash_flows=(
            DeliveryCashFlow(paid_on=_LATER, kind="funding", amount=Decimal(10)),
            DeliveryCashFlow(paid_on=_DELAYED, kind="transition_purchase", amount=Decimal(".5")),
        ),
    )


def _route(channel: str, trips: int, minutes: int = 30) -> DeliveryRoute:
    return DeliveryRoute(channel=channel, return_trips=trips, minutes_per_return_trip=minutes)


def _read_in_fresh_process(
    store: FileSystemCAS,
    source: Path,
    trust_path: Path,
    flag: str,
) -> PolicyDeliveryRead:
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "tools.ops_runners.runtime_cli",
            "scientist",
            "compare-policy-delivery",
            "--cas-root",
            str(store.root),
            "--trust",
            str(trust_path),
            flag,
            str(source),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    return PolicyDeliveryRead.model_validate_json(result.stdout)


@pytest.mark.integration
def test_selected_delivery_ledger_replays_equal_effect_and_different_incidence(
    tmp_path: Path,
) -> None:
    """Prove unchanged total effect, moved private burden, and separate dated cash gaps."""
    store, baseline_ref, trust = _produce_baseline(tmp_path, (2.0, 4.0), "counter")
    baseline = read_temporal_policy_baseline(store, baseline_ref, trust=trust)
    assert baseline.currency_unit == "usd"
    physical = _compile_grant(store, baseline)
    counter = _route("counter", 1)
    online = _route("online", 0)
    assisted = _route("assisted", 2)
    online_buckets = _buckets("online", (1, 0, 1), minutes=5)
    assisted_buckets = _buckets("assisted", (1, 0, 1), minutes=20, incumbent=1)
    in_person = _option(
        store,
        "in_person",
        {"access": counter, "no_access": counter},
        _buckets("counter", (2, 0, 1), minutes=20, incumbent=1),
    )
    digital = _option(
        store,
        "digital",
        {"access": online, "no_access": assisted},
        (*online_buckets, *assisted_buckets),
    )
    mixed = _option(
        store,
        "mixed",
        {"access": online, "no_access": counter},
        (*online_buckets, *_buckets("counter", (1, 0, 1), minutes=20, incumbent=1)),
    )
    later_payment = digital.model_copy(
        update={"option_id": "same_delivery_later_payment", "payment_not_before": _LATER}
    )
    request = PolicyDeliveryRequest(
        baseline_ref=baseline_ref,
        native_request=physical,
        currency=baseline.currency_unit,
        opening_cash={
            "funding_owner": Decimal(20),
            "delivery_agency": Decimal(2),
            "outside_supplier": Decimal(0),
        },
        groups=_groups(store),
        options=(in_person, digital, mixed, later_payment),
    )
    request_file = tmp_path / "delivery-request.json"
    trust_file = tmp_path / "delivery-trust.json"
    request_file.write_text(request.model_dump_json(indent=2))
    trust_file.write_text(trust.model_dump_json(indent=2))
    produced = _read_in_fresh_process(store, request_file, trust_file, "--request")
    ref_path = tmp_path / "delivery-report-ref.json"
    ref_path.write_text(produced.report_ref.model_dump_json(indent=2))
    read = _read_in_fresh_process(store, ref_path, trust_file, "--read")
    assert produced == read
    (tmp_path / "fresh-delivery-reader.json").write_text(read.model_dump_json(indent=2))
    face, remote, blend, delayed = read.options

    # Independent hand ledger: two grants 2/4 × 1/4, incumbent calendar
    # 6 × 1/4 then twice 6 × 1/2. The initial agency cash is 2.
    expected_grants = (Decimal(2) + Decimal(4)) / 4
    expected_incumbent = (Decimal(6) / 4, Decimal(6) / 2, Decimal(6) / 2)
    agency_first_day_shortfall = expected_incumbent[0] + expected_grants - Decimal(2)
    assert read.audience_roles == ("decision_owner", "delivery_operator")
    assert [r.forecast_obligation for r in read.incumbent_obligations] == [
        expected_incumbent[0],
        sum(expected_incumbent[1:], Decimal(0)),
    ]
    assert all(
        row.total_delivered == 2
        and row.total_native_effect == expected_grants
        and row.mean_native_effect_on_delivered == expected_grants / 2
        for row in (face, remote, blend, delayed)
    )
    assert face.agency_minutes - remote.agency_minutes == 15
    assert remote.agency_minutes == blend.agency_minutes
    assert remote.groups[1].return_trips - face.groups[1].return_trips == 1
    assert remote.groups[1].travel_minutes - blend.groups[1].travel_minutes == 30
    assert all(
        r.source_population == r.eligible == r.registered == r.assigned == r.delivered == 1
        for r in remote.groups
    )
    first_assisted = next(
        row for row in remote.schedule if row.start_on == _START and row.channel == "assisted"
    )
    assert (
        first_assisted.first_eligible_by_group
        == first_assisted.registered_by_group
        == {"no_access": 1}
    )
    assert first_assisted.agency_minutes_by_group == {"no_access": 20}
    assert first_assisted.participation_minutes_by_group == {"no_access": 2 * 30}
    assert remote.real_person_minutes == delayed.real_person_minutes
    assert remote.net_transfer_to_delivered == delayed.net_transfer_to_delivered == expected_grants
    assert remote.peak_agency_funding_gap == agency_first_day_shortfall
    assert remote.agency_funding_gap_on == _START and delayed.peak_agency_funding_gap == 0
    early_balances = {row.account: row.closing for row in remote.cash_balances if row.on == _START}
    delayed_balances = {
        row.account: row.closing for row in delayed.cash_balances if row.on == _START
    }
    assert (
        early_balances["delivery_agency"] - delayed_balances["delivery_agency"] == -expected_grants
    )
    assert early_balances["cohort:no_access"] - delayed_balances["cohort:no_access"] == Decimal(1)
    for option in read.options:
        cash_days = {r.on for r in option.cash_balances}
        assert all(
            sum((row.closing for row in option.cash_balances if row.on == day), Decimal(0))
            == Decimal(22)
            for day in cash_days
        )
    assert sum(sum(row.delivered_by_group.values()) for row in remote.schedule) == 2

    # Same total installed slots, new early distribution, altered split and trip cost.
    hidden = _option(
        store,
        "deferred_access",
        {"access": online, "no_access": _route("assisted", 2, 37)},
        (*online_buckets, *_buckets("assisted", (0, 0, 2), minutes=20, incumbent=1)),
    )
    changed_input = request.model_copy(
        update={"groups": _groups(store, swapped=True), "options": (hidden,)}
    )
    hidden_ref = execute_policy_delivery_incidence(store, changed_input, trust=trust)
    changed = read_policy_delivery_incidence(store, hidden_ref, trust=trust)
    (changed_option,) = changed.options
    assert sum(x.installed_slots for x in changed_option.schedule) == sum(
        x.installed_slots for x in remote.schedule
    )
    assert next(
        x for x in changed_option.schedule if x.channel == "assisted" and x.start_on == _START
    ).closing_queue_by_group == {"no_access": 1}
    assert changed_option.groups[1].delivered_within_window == 0
    assert changed_option.groups[1].delivery_risk == "late_delivery"
    assert changed_option.groups[1].maximum_observed_wait_days == 2
    assert changed_option.groups[1].travel_minutes == 74
    assert changed_option.groups[1].native_effect_on_delivered == Decimal(".5")
    assert changed_option.total_native_effect == remote.total_native_effect
    (tmp_path / "changed-early-capacity-reader.json").write_text(changed.model_dump_json(indent=2))

    unavailable = _option(
        store,
        "assistance_unavailable",
        hidden.routes,
        (*online_buckets, *_buckets("assisted", (0, 0, 0), minutes=20, incumbent=1)),
    )
    waiting_group = changed_input.groups[1]
    registered_group = waiting_group.model_copy(
        update={
            "participants": (
                waiting_group.participants[0].model_copy(update={"assigned_on": None}),
            )
        }
    )
    for group, assigned, risk in (
        (waiting_group, 1, "pending_at_cutoff"),
        (registered_group, 0, "eligible_not_served"),
    ):
        staged = changed_input.model_copy(
            update={"groups": (changed_input.groups[0], group), "options": (unavailable,)}
        )
        staged_ref = execute_policy_delivery_incidence(store, staged, trust=trust)
        (staged_option,) = read_policy_delivery_incidence(store, staged_ref, trust=trust).options
        subgroup = staged_option.groups[1]
        assert (subgroup.eligible, subgroup.registered, subgroup.assigned, subgroup.delivered) == (
            1,
            1,
            assigned,
            0,
        )
        assert subgroup.pending == assigned and subgroup.delivery_risk == risk
        assert subgroup.maximum_pending_wait_days_at_cutoff == (2 if assigned else None)
        assert subgroup.mean_native_effect_on_delivered is None

    forged = store.get_manifest(read.report_ref)
    forged_ref = store.put_json(
        load_core_json_artifact(store, read.report_ref),
        PutOptions(
            kind=forged.kind,
            media_type=forged.media_type,
            schema=forged.artifact_schema,
            producer=forged.producer,
            inputs=[item for item in forged.inputs if item.role != "capacity:digital"],
        ),
        return_selected_profile=True,
    )
    with pytest.raises(ValueError, match="delivery_receipt_lineage_mismatch"):
        read_policy_delivery_incidence(store, forged_ref, trust=trust)
    with pytest.raises(ValueError, match="delivery_native_comparison_basis_unverified"):
        execute_policy_delivery_incidence(
            store, request.model_copy(update={"currency": "eur"}), trust=trust
        )
    original_capacity = store.get_manifest(digital.capacity_ref)
    wrong_dimension = read_policy_delivery_capacity(store, digital.capacity_ref).model_dump(
        mode="json"
    )
    wrong_dimension["unit"] = "operator_minute"
    wrong_dimension_ref = store.put_json(
        wrong_dimension,
        PutOptions(
            kind=original_capacity.kind,
            media_type=original_capacity.media_type,
            schema=original_capacity.artifact_schema,
            producer=original_capacity.producer,
        ),
        return_selected_profile=True,
    )
    with pytest.raises(ValueError, match="service_slot"):
        execute_policy_delivery_incidence(
            store,
            request.model_copy(
                update={
                    "options": (digital.model_copy(update={"capacity_ref": wrong_dimension_ref}),)
                }
            ),
            trust=trust,
        )
    wrong_group = changed_input.groups[0].model_copy(
        update={"cohort_ref": request.groups[0].cohort_ref}
    )
    with pytest.raises(ValueError, match="delivery_selected_cohort_denominator_mismatch"):
        execute_policy_delivery_incidence(
            store,
            changed_input.model_copy(update={"groups": (wrong_group, changed_input.groups[1])}),
            trust=trust,
        )
    with pytest.raises(ValueError, match="delivery_independent_native_grants_required"):
        execute_policy_delivery_incidence(
            store,
            request.model_copy(
                update={"native_request": _compile_grant(store, baseline, repeat_target=True)}
            ),
            trust=trust,
        )
    with pytest.raises(ValueError, match="delivery_capacity_channel_period_overlaps"):
        PolicyDeliveryCapacity(
            case_id="district-access",
            district="north",
            revision="bad-calendar",
            buckets=(*online_buckets, online_buckets[0]),
        )
    (tmp_path / "independent-delivery-ledger.json").write_text(
        json.dumps(
            {
                "candidate_transfer_usd": str(expected_grants),
                "incumbent_daily_usd": [str(v) for v in expected_incumbent],
                "headroom_first_day_usd": str(Decimal(2) - expected_incumbent[0]),
                "early_disbursement_gap_usd": str(agency_first_day_shortfall),
                "agency_saved_minutes": 20 - 5,
                "additional_trips_no_access": 2 - 1,
                "hidden_wait_days": (_DELAYED - _START).days,
                "hidden_slot_total": (1 + 0 + 1) + (1 + 0 + 2),
            },
            indent=2,
        )
    )


def test_isolated_channel_requires_a_determined_share_of_operator_minutes() -> None:
    """A calendar alone cannot assign a scarce shared pool to every channel."""
    end = _START + timedelta(days=1)
    desk = DeliveryCapacityBucket(
        start_on=_START,
        until_on=end,
        channel="desk",
        slots=11,
        incumbent_slots=1,
        operator_pool_id="team",
        operator_minutes_per_delivery=3,
    )
    mobile = desk.model_copy(update={"channel": "mobile", "operator_minutes_per_delivery": 2})
    pool = OperatorCapacityPool(pool_id="team", start_on=_START, until_on=end, available_minutes=29)
    calendar = PolicyDeliveryCapacity(
        case_id="district-access",
        district="north",
        revision="one-channel",
        buckets=(desk,),
        operator_pools=(pool,),
    )
    assert calendar.isolated_channel_limit(desk) == 9
    with pytest.raises(ValueError, match="delivery_capacity_bucket_outside_selection"):
        calendar.isolated_channel_limit(mobile)
    for minutes, expected in ((0, 0), (29, None), (49, None), (50, 10)):
        joint = PolicyDeliveryCapacity(
            case_id=calendar.case_id,
            district=calendar.district,
            revision=f"both-{minutes}",
            buckets=(desk, mobile),
            operator_pools=(pool.model_copy(update={"available_minutes": minutes}),),
        )
        assert joint.isolated_channel_limit(desk) == expected
        assert joint.isolated_channel_limit(mobile) == expected


def test_delivery_capacity_rejects_conflicting_operator_pool_periods() -> None:
    """A shared pool has one capacity declaration for each exact period."""
    period_end = _START + timedelta(days=1)
    with pytest.raises(ValueError, match="delivery_operator_pool_capacity_conflict"):
        PolicyDeliveryCapacity(
            case_id="district-access",
            district="north",
            revision="conflicting-shared-operator-pool",
            buckets=(
                DeliveryCapacityBucket(
                    start_on=_START,
                    until_on=period_end,
                    channel="counter",
                    slots=1,
                    operator_pool_id="district-operators",
                    operator_allocation_priority=0,
                ),
                DeliveryCapacityBucket(
                    start_on=_START,
                    until_on=period_end,
                    channel="remote",
                    slots=1,
                    operator_pool_id="district-operators",
                    operator_allocation_priority=1,
                ),
            ),
            operator_pools=(
                OperatorCapacityPool(
                    pool_id="district-operators",
                    start_on=_START,
                    until_on=period_end,
                    available_minutes=60,
                ),
                OperatorCapacityPool(
                    pool_id="district-operators",
                    start_on=_START,
                    until_on=period_end,
                    available_minutes=90,
                ),
            ),
        )


def _versioned_incidence_request(
    tmp_path: Path, *, shared_pool: bool
) -> tuple[FileSystemCAS, CurrentPolicyTrust, PolicyDeliveryRequest]:
    store, baseline_ref, trust = _produce_baseline(tmp_path, (2.0, 4.0), "counter")
    baseline = read_temporal_policy_baseline(store, baseline_ref, trust=trust)
    physical = _compile_grant(store, baseline)
    if shared_pool:
        buckets = tuple(
            DeliveryCapacityBucket(
                start_on=day,
                until_on=day + timedelta(days=1),
                channel=channel,
                slots=1,
                operator_minutes_per_delivery=60,
                operator_pool_id="district-operators",
                operator_allocation_priority=priority,
            )
            for day in _DAYS
            for channel, priority in (("counter", 0), ("remote", 1))
        )
        capacity_ref = persist_policy_delivery_capacity(
            store,
            PolicyDeliveryCapacity(
                case_id=baseline.case_id,
                district="north",
                revision="one-shared-pool-for-two-channels",
                buckets=buckets,
                operator_pools=tuple(
                    OperatorCapacityPool(
                        pool_id="district-operators",
                        start_on=day,
                        until_on=day + timedelta(days=1),
                        available_minutes=60,
                    )
                    for day in _DAYS
                ),
            ),
        )
    else:
        legacy_payload = {
            "case_id": baseline.case_id,
            "district": "north",
            "revision": "legacy-independent-channel-capacity",
            "evidence_status": "declared_local_scenario",
            "unit": "service_slot",
            "buckets": [
                {
                    "start_on": day.isoformat(),
                    "until_on": (day + timedelta(days=1)).isoformat(),
                    "channel": channel,
                    "slots": 1,
                    "incumbent_slots": 0,
                    "operator_minutes_per_delivery": 60,
                }
                for day in _DAYS
                for channel in ("counter", "remote")
            ],
        }
        capacity_ref = store.put_json(
            legacy_payload,
            PutOptions(
                kind="runtime.quality.policy_delivery_capacity",
                media_type="application/json",
                producer=ProducerInfo(
                    component="polisyos.runtime.quality.policy_delivery_incidence",
                    version="policy-delivery-incidence.v1",
                ),
                schema=SchemaInfo(
                    name="polisyos.runtime.quality.policy_delivery_capacity", version="1.0"
                ),
                inputs=[],
            ),
            return_selected_profile=True,
        )
    option = DeliveryOption(
        option_id="shared" if shared_pool else "legacy-independent",
        capacity_ref=capacity_ref,
        routes={"access": _route("counter", 0), "no_access": _route("remote", 0)},
        payment_not_before=_START,
    )
    request = PolicyDeliveryRequest(
        baseline_ref=baseline_ref,
        native_request=physical,
        currency=baseline.currency_unit,
        opening_cash={
            "funding_owner": Decimal(20),
            "delivery_agency": Decimal(2),
            "outside_supplier": Decimal(0),
        },
        groups=_groups(store),
        options=(option,),
    )
    return store, trust, request


def _persist_v1_incidence_receipt(
    store: FileSystemCAS, request: PolicyDeliveryRequest, native_result_ref: ArtifactRef
) -> ArtifactRef:
    payload = {
        "rule_version": "policy-delivery-incidence.v1",
        "request": request.model_dump(mode="json"),
        "native_result_ref": native_result_ref.model_dump(mode="json"),
    }
    inputs = [
        input_ref_from_artifact_ref(request.baseline_ref, role="temporal_baseline"),
        input_ref_from_artifact_ref(native_result_ref, role="native_ordered_effect"),
        *(
            input_ref_from_artifact_ref(group.cohort_ref, role=f"cohort:{group.group_id}")
            for group in request.groups
        ),
        *(
            input_ref_from_artifact_ref(option.capacity_ref, role=f"capacity:{option.option_id}")
            for option in request.options
        ),
    ]
    return store.put_json(
        payload,
        PutOptions(
            kind="runtime.quality.policy_delivery_incidence",
            media_type="application/json",
            producer=ProducerInfo(
                component="polisyos.runtime.quality.policy_delivery_incidence",
                version="policy-delivery-incidence.v1",
            ),
            schema=SchemaInfo(
                name="polisyos.runtime.quality.policy_delivery_incidence", version="1.0"
            ),
            inputs=inputs,
        ),
        return_selected_profile=True,
    )


def test_persisted_delivery_incidence_reconciles_shared_operator_pool_once(
    tmp_path: Path,
) -> None:
    """Persisted channel schedules share 60 minutes and preserve the dated queue."""
    store, trust, request = _versioned_incidence_request(tmp_path, shared_pool=True)
    report_ref = execute_policy_delivery_incidence(store, request, trust=trust)
    report = read_policy_delivery_incidence(store, report_ref, trust=trust)
    assert report.rule_version == "policy-delivery-incidence.v2"
    option = report.options[0]
    usage = {row.start_on: row for row in option.operator_pool_usage}
    assert usage[_START].available_minutes == 60
    assert usage[_START].used_minutes == 60
    assert usage[_START].queued_people == 1
    assert usage[_LATER].used_minutes == 60
    assert usage[_LATER].queued_people == 0
    by_period_channel = {(row.start_on, row.channel): row for row in option.schedule}
    assert by_period_channel[_START, "counter"].agency_minutes == 60
    assert by_period_channel[_START, "remote"].agency_minutes == 0
    assert by_period_channel[_START, "remote"].closing_queue_by_group == {"no_access": 1}
    assert by_period_channel[_LATER, "remote"].opening_queue_by_group == {"no_access": 1}
    assert by_period_channel[_LATER, "remote"].agency_minutes == 60
    assert option.agency_minutes == 120


def test_delivery_v1_receipt_rejects_new_operator_pool_capacity(tmp_path: Path) -> None:
    """An exact v1 receipt cannot bind capacity declared by the v2 schema."""
    store, trust, request = _versioned_incidence_request(tmp_path, shared_pool=True)
    current_ref = execute_policy_delivery_incidence(store, request, trust=trust)
    current = read_policy_delivery_incidence(store, current_ref, trust=trust)
    legacy_ref = _persist_v1_incidence_receipt(store, request, current.native_result_ref)
    with pytest.raises(ValueError, match="delivery_v1_capacity_version_not_admitted"):
        read_policy_delivery_incidence(store, legacy_ref, trust=trust)


def test_delivery_v1_readback_preserves_legacy_projection_shape(tmp_path: Path) -> None:
    """A legacy receipt and capacity retain the exact v1 readback shape."""
    store, trust, request = _versioned_incidence_request(tmp_path, shared_pool=False)
    current_ref = execute_policy_delivery_incidence(store, request, trust=trust)
    current = read_policy_delivery_incidence(store, current_ref, trust=trust)
    legacy_ref = _persist_v1_incidence_receipt(store, request, current.native_result_ref)
    legacy = read_policy_delivery_incidence(store, legacy_ref, trust=trust)
    assert legacy.rule_version == "policy-delivery-incidence.v1"
    assert legacy.options[0].agency_minutes == 120
    legacy_dump = legacy.model_dump(mode="json")
    assert "operator_pool_usage" not in legacy_dump["options"][0]
    assert all(
        not {
            "service_slots_after_all_limits",
            "available_operator_minutes",
            "operator_pool_id",
            "operator_pool_allocation_status",
        }.intersection(row)
        for row in legacy_dump["options"][0]["schedule"]
    )


def test_shared_operator_partial_priority_rolls_every_unserved_request_forward() -> None:
    """The daily queue partitions all demand and carries both same- and lower-priority work."""
    requests = tuple(
        OperatorCapacityRequest(
            item=identity,
            channel=channel,
            minutes=60,
            priority=priority,
            ready_on=_START,
            stable_id=identity,
        )
        for identity, channel, priority in (
            ("counter-first", "counter", 0),
            ("counter-next", "counter", 0),
            ("remote-next", "remote", 1),
        )
    )

    first_day = allocate_operator_capacity(60, requests)
    assert tuple(row.item for row in first_day.served) == ("counter-first",)
    assert tuple(row.item for row in first_day.queued) == ("counter-next", "remote-next")
    assert {id(row) for row in (*first_day.served, *first_day.queued)} == {
        id(row) for row in requests
    }

    next_day = allocate_operator_capacity(120, first_day.queued)
    assert tuple(row.item for row in next_day.served) == ("counter-next", "remote-next")
    assert next_day.queued == ()
