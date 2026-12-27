"""Keep native roster denominators fixed while routing equal demand differently."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    PutOptions,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
    validate_core_model_json_artifact,
)
from polisyos.core.contracts import (
    CompileRequest,
    ExecPlan,
    ExecuteRequest,
    ProgramGraph,
    SelectedVariableBindingRef,
    VariableRepresentation,
    VariableRepresentationRef,
    WindowedRateDefinition,
    variable_representation_manifest_inputs,
)
from polisyos.foundry.compile.api import compile as compile_foundry
from polisyos.foundry.execute import (
    admit_execution_source,
    get_state_path,
    load_state_snapshot,
)
from polisyos.ir.governance import (
    ORDERED_POLICY_SPEC_SCHEMA_VERSION,
    InterventionSpec,
    MechanismBinding,
    PolicySpec,
)
from polisyos.ir.trinity import load_trinity_bundle_artifact, persist_trinity_bundle_artifact
from polisyos.runtime.quality.policy_delivery_incidence import (
    _CANON,
    _PRODUCER,
    _RECEIPT_SCHEMA,
    DeliveryGroup,
    DeliveryParticipant,
    PolicyDeliveryRequest,
    _require_independent_grants,
    execute_policy_delivery_incidence,
    read_policy_delivery_incidence,
)
from polisyos.runtime.quality.temporal_policy_baseline import (
    TemporalPolicyBaselineRead,
    read_temporal_policy_baseline,
)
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
from tests.integration.runtime_quality.test_policy_delivery_incidence import (
    _END,
    _START,
    _buckets,
    _compile_grant,
    _option,
    _route,
)


def _cohort_for_roster(
    store: FileSystemCAS, group_id: str, subject_ids: tuple[str, ...]
) -> WindowedRateObservationRef:
    measure, denominator, numerator = (
        make_variable_semantic_definition(store, f"d42.{group_id}.{term}")[0]
        for term in ("completed_rate", "eligible", "completed")
    )
    coverage = f"district:north:d42:{group_id}"
    representation = VariableRepresentation(
        schema_version="polisyos.catalog.variable_representation.v4",
        representation_id=f"d42.{group_id}.service",
        revision="d42-roster-1",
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
                event_id=f"{group_id}:{subject_id}:{event}",
                subject_id=subject_id,
                event=event,
                channel="counter",
                occurred_at=start,
            )
            for subject_id in subject_ids
            for event in ("eligible", "registered", "completed")
        ),
    )
    raw_panel_ref = store.put_json(
        panel.model_dump(mode="json"),
        PutOptions(kind="test.d42_delivery_events", media_type="application/json"),
        return_selected_profile=True,
    )
    panel_ref = persist_windowed_measurement_events(
        store,
        panel,
        source_ref=SelectedVariableBindingRef.model_validate(raw_panel_ref.model_dump()),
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


def _compile_roster_grant(
    store: FileSystemCAS, baseline: TemporalPolicyBaselineRead
) -> ExecuteRequest:
    """Compile disjoint grant cohorts without issuing one method per resident."""
    prototype = _compile_grant(store, baseline)
    world = load_world_model_record(store, baseline.request.world_ref)
    views = world_model_artifact_views(world)
    plan = validate_core_model_json_artifact(ExecPlan, store, baseline.request.exec_plan_ref)
    graph = validate_core_model_json_artifact(ProgramGraph, store, plan.program_ref)
    ir = ensure_ir_artifact_store(store)
    template = load_trinity_bundle_artifact(ir, graph.ir_ref)
    count = len(
        get_state_path(
            load_state_snapshot(store, snapshot_ref=views.bound_state_snapshot_ref), "agents.income"
        )
    )
    actions = tuple(
        InterventionSpec.model_validate(
            {
                "intervention_id": f"grant_{index:03d}",
                "kind": "tax_subsidy",
                "target": {
                    "kind": "predicate",
                    "field": "id",
                    "operator": "in",
                    "value": list(range(index, min(index + 40, count))),
                },
                "schedule": {"start_step": 0, "duration_steps": 1},
                "priority": index,
                "params": {"rate": Decimal(".25")},
            }
        )
        for index in range(0, count, 40)
    )
    policy = PolicySpec(
        schema_version=ORDERED_POLICY_SPEC_SCHEMA_VERSION,
        policy_id="d42_roster_delivery_grant",
        interventions=actions,
        mechanism_bindings=tuple(
            MechanismBinding(
                binding_id=f"{action.intervention_id}_binding",
                mechanism_id="tax_subsidy",
                intervention_ids=[action.intervention_id],
            )
            for action in actions
        ),
    )
    left, right = actions
    for last, reason in (
        ([39, *range(41, count)], "delivery_independent_native_grants_required"),
        ([40, 40, *range(42, count)], "delivery_independent_native_grants_required"),
        (list(range(41, count)), "delivery_independent_native_grant_targets_mismatch"),
    ):
        wrong = right.model_copy(update={"target": right.target.model_copy(update={"value": last})})
        with pytest.raises(ValueError, match=reason):
            _require_independent_grants(
                policy.model_copy(update={"interventions": (left, wrong)}), set(range(count))
            )

    trinity = template.model_copy(update={"policy_spec": policy})
    candidate_ref = persist_policy_candidate_schema(
        store,
        PolicyCandidateSchema(
            candidate_id="d42_roster_delivery_grant",
            trinity_bundle=trinity,
            target_population=TargetPopulationSpec(
                population_id=world.population_scope,
                description="The exact selected local roster used by the delivery comparison.",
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
        inputs=[input_ref_from_artifact_ref(candidate_ref, role="policy_candidate")],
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
    return prototype.model_copy(update={"exec_plan_ref": compiled.exec_plan_ref})


@pytest.mark.integration
def test_group_routing_reopens_exact_roster_under_equal_geographic_capacity(
    tmp_path: Path,
) -> None:
    """Compare equal 80-person alternatives under 50+50 and shared 100 slots."""
    store, baseline_ref, trust = _produce_baseline(tmp_path, (2.0,) * 80, "counter")
    baseline = read_temporal_policy_baseline(store, baseline_ref, trust=trust)
    roster = tuple(f"agent:{index}" for index in range(80))
    partitions = {
        "north_core": roster[:40],
        "north_extension": roster[40:60],
        "south": roster[60:],
    }
    assert tuple(map(len, partitions.values())) == (40, 20, 20)
    groups = tuple(
        DeliveryGroup(
            group_id=group_id,
            eligibility_group="resident",
            cohort_ref=_cohort_for_roster(store, group_id, members),
            participants=tuple(
                DeliveryParticipant(
                    subject_id=subject_id,
                    arrived_on=_START,
                    registered_on=_START,
                    assigned_on=_START,
                )
                for subject_id in members
            ),
        )
        for group_id, members in partitions.items()
    )
    native_request = _compile_roster_grant(store, baseline)
    north = _route("north", 0, 0)
    south = _route("south", 0, 0)
    shared = _route("shared", 0, 0)
    restricted_buckets = (
        *_buckets("north", (50, 0, 0), minutes=30),
        *_buckets("south", (50, 0, 0), minutes=30),
    )
    option_a = _option(
        store,
        "option_a_60_20",
        {"north_core": north, "north_extension": north, "south": south},
        restricted_buckets,
    )
    option_b = _option(
        store,
        "option_b_40_40",
        {"north_core": north, "north_extension": south, "south": south},
        restricted_buckets,
    )
    option_shared = _option(
        store,
        "shared_100",
        {"north_core": shared, "north_extension": shared, "south": shared},
        _buckets("shared", (100, 0, 0), minutes=30),
    )
    request = PolicyDeliveryRequest(
        baseline_ref=baseline_ref,
        native_request=native_request,
        currency=baseline.currency_unit,
        opening_cash={
            "funding_owner": Decimal(20),
            "delivery_agency": Decimal(2),
            "outside_supplier": Decimal(0),
        },
        groups=groups,
        options=(option_a, option_b, option_shared),
    )

    report_ref = execute_policy_delivery_incidence(store, request, trust=trust)
    fresh_store = FileSystemCAS(store.root)
    reopened = read_policy_delivery_incidence(fresh_store, report_ref, trust=trust)
    assert reopened.report_ref == report_ref
    assert reopened.rule_version == "policy-delivery-incidence.v3"
    persisted = PolicyDeliveryRequest.model_validate(
        load_core_json_artifact(fresh_store, report_ref)["request"]
    )
    persisted_roster = tuple(
        participant.subject_id for group in persisted.groups for participant in group.participants
    )
    assert len(persisted_roster) == len(set(persisted_roster)) == 80
    assert set(persisted_roster) == set(roster)
    native_execution = admit_execution_source(fresh_store, reopened.native_result_ref)
    assert native_execution.basis is not None
    assert native_execution.basis.request == persisted.native_request
    native_state_ref = native_execution.simulation_result.state_snapshot_ref
    assert native_state_ref is not None
    native_active = get_state_path(
        load_state_snapshot(fresh_store, snapshot_ref=native_state_ref), "agents.active"
    )
    assert native_active.shape == (80,) and native_active.all()

    by_option = {option.option_id: option for option in reopened.options}
    assert set(by_option) == {"option_a_60_20", "option_b_40_40", "shared_100"}
    assert {
        name: sum(row.installed_slots for row in option.schedule)
        for name, option in by_option.items()
    } == {
        "option_a_60_20": 100,
        "option_b_40_40": 100,
        "shared_100": 100,
    }
    assert {
        name: {
            channel: sum(row.installed_slots for row in option.schedule if row.channel == channel)
            for channel in {row.channel for row in option.schedule}
        }
        for name, option in by_option.items()
    } == {
        "option_a_60_20": {"north": 50, "south": 50},
        "option_b_40_40": {"north": 50, "south": 50},
        "shared_100": {"shared": 100},
    }
    independent_expected = {
        "option_a_60_20": min(40 + 20, 50) + min(20, 50),
        "option_b_40_40": min(40, 50) + min(20 + 20, 50),
        "shared_100": min(40 + 20 + 20, 100),
    }
    assert independent_expected == {
        "option_a_60_20": 70,
        "option_b_40_40": 80,
        "shared_100": 80,
    }
    assert {name: option.total_delivered for name, option in by_option.items()} == (
        independent_expected
    )

    group_readings = {
        name: {row.group_id: row for row in option.groups} for name, option in by_option.items()
    }
    assert {
        group_id: (row.channel, row.source_population, row.delivered)
        for group_id, row in group_readings["option_a_60_20"].items()
    } == {
        "north_core": ("north", 40, 40),
        "north_extension": ("north", 20, 10),
        "south": ("south", 20, 20),
    }
    assert {
        group_id: (row.channel, row.source_population, row.delivered)
        for group_id, row in group_readings["option_b_40_40"].items()
    } == {
        "north_core": ("north", 40, 40),
        "north_extension": ("south", 20, 20),
        "south": ("south", 20, 20),
    }
    assert all(
        row.channel == "shared" and row.source_population == row.delivered
        for row in group_readings["shared_100"].values()
    )
    assert all(
        sum(row.source_population for row in option.groups)
        == sum(row.assigned for row in option.groups)
        == 80
        for option in by_option.values()
    )

    payload = load_core_json_artifact(fresh_store, report_ref)
    assert payload["rule_version"] == "policy-delivery-incidence.v3"

    def downgrade() -> ArtifactRef:
        return fresh_store.put_json(
            payload,
            PutOptions(
                kind=report_ref.kind,
                media_type="application/json",
                schema=_RECEIPT_SCHEMA,
                producer=_PRODUCER,
                inputs=list(fresh_store.get_manifest(report_ref).inputs),
            ),
            canon_spec=_CANON,
            return_selected_profile=True,
        )

    with pytest.raises(ValueError, match="delivery_receipt_rule_mismatch"):
        read_policy_delivery_incidence(fresh_store, downgrade(), trust=trust)
    payload["rule_version"] = "policy-delivery-incidence.v2"
    with pytest.raises(ValueError, match="delivery_native_target_rule_mismatch"):
        read_policy_delivery_incidence(fresh_store, downgrade(), trust=trust)
