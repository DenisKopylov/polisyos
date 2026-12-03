"""Replay measured policy search with a separate floor-bearing rule and small group."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts import FileSystemCAS, PutOptions, ensure_ir_artifact_store
from polisyos.core.contracts import (
    SelectedArtifactRef,
    SelectedVariableBindingRef,
    VariableRepresentationRef,
)
from polisyos.core.contracts.variable_binding import (
    VariableRepresentation,
    WindowedRateDefinition,
    variable_representation_manifest_inputs,
)
from polisyos.ir.governance.problem_frame import (
    ConstraintSpec,
    ObjectiveSpec,
    ProblemFrame,
    StakeholderSpec,
)
from polisyos.ir.kernel.values import RateValue
from polisyos.ir.trinity import (
    ModelSpec,
    PolicySpec,
    TrinityBundle,
    persist_trinity_bundle_artifact,
)
from polisyos.scientist.methods.backtesting.windowed_measurement import (
    WindowedMeasurementEvent,
    WindowedMeasurementEvents,
    WindowedRateObservationRef,
    WindowedRateSelection,
    materialize_windowed_rate,
    persist_windowed_measurement_events,
)
from polisyos.scientist.methods.search.measured_decision import (
    MeasuredDecisionRule,
    MeasuredDecisionSelection,
    materialize_measured_decision,
    persist_measured_decision_rule,
    read_measured_decision,
)
from tests._helpers.artifacts import (
    make_variable_semantic_definition,
    put_selected_variable_contract,
)

if TYPE_CHECKING:
    from pathlib import Path

_START = datetime(2025, 1, 1, tzinfo=UTC)
_END = datetime(2025, 2, 1, tzinfo=UTC)
_COHORT_END = _END.date()
_AS_OF = datetime(2025, 2, 15, tzinfo=UTC)
_SIZES = {"overall": 40, "small": 4}
_COMPLETIONS = {"fast": (36, 1), "balanced": (32, 2), "access": (28, 3)}


def _frame_ref(store: FileSystemCAS, frame: ProblemFrame) -> SelectedArtifactRef:
    return SelectedArtifactRef.model_validate(
        persist_trinity_bundle_artifact(
            ensure_ir_artifact_store(store),
            TrinityBundle(
                problem_frame=frame,
                policy_spec=PolicySpec(policy_id="queue_policy"),
                model_spec=ModelSpec(
                    model_id="queue_model",
                    data_snapshot_ref=f"sha256:{'0' * 64}",
                    fidelity_level="hybrid",
                ),
            ),
        ).model_dump()
    )


def _definition(
    store: FileSystemCAS,
    group: str,
    *,
    cohort_event: str = "eligible",
    context: str = "operations",
) -> VariableRepresentationRef:
    prefix = f"local.{context}_{group}"
    semantic, _ = make_variable_semantic_definition(store, f"{prefix}_timely_service")
    numerator, _ = make_variable_semantic_definition(store, f"{prefix}_completions")
    denominator, _ = make_variable_semantic_definition(store, f"{prefix}_{cohort_event}")
    measure = VariableRepresentation(
        schema_version="polisyos.catalog.variable_representation.v4",
        representation_id=f"{prefix}_timely_service",
        revision=f"{context}.{cohort_event}.v1",
        semantic_definition_ref=semantic,
        quantity_kind="outcome",
        measure_form="rate",
        unit_id="ratio",
        scale_to_unit=Decimal(1),
        numerator_ref=numerator,
        denominator_ref=denominator,
        time_support="period_rate",
        temporal_granularity="day",
        population_ref=f"local:{context}:{group}",
        windowed_rate=WindowedRateDefinition(
            title="Timely service",
            cohort_event=cohort_event,
            start_event="eligible",
            end_event="completed",
            window_days=7,
            channels=("office",),
            time_zone="UTC",
            coverage_ref=f"local:{context}:queue",
        ),
    )
    return VariableRepresentationRef.model_validate(
        put_selected_variable_contract(
            store,
            measure,
            version="4.0",
            inputs=variable_representation_manifest_inputs(measure),
        ).model_dump()
    )


def _observed(
    store: FileSystemCAS,
    group: str,
    completions: int,
    definition: VariableRepresentationRef,
    *,
    cohort_end: date = _COHORT_END,
    context: str = "operations",
    subgroup_completions: int | None = None,
) -> WindowedRateObservationRef:
    completed = set(range(completions))
    if subgroup_completions is not None:
        small_size = _SIZES["small"]
        completed = set(range(subgroup_completions)) | set(
            range(small_size, small_size + completions - subgroup_completions)
        )
    events = tuple(
        WindowedMeasurementEvent(
            event_id=f"{index}:{kind}",
            subject_id=str(index),
            event=kind,
            occurred_at=_START + timedelta(days=day),
            channel="office",
        )
        for index in range(_SIZES[group])
        for (kind, day) in [("eligible", 2), ("registered", 3), ("completed", 5)]
        if (kind != "completed" or index in completed)
        and (kind != "registered" or index < _SIZES[group] - 1)
    )
    panel = WindowedMeasurementEvents(
        events=events,
        population_ref=f"local:{context}:{group}",
        coverage_ref=f"local:{context}:queue",
        coverage_start=_START,
        observed_through=_AS_OF,
        available_at=_AS_OF,
    )
    source_ref = store.put_json(
        panel.model_dump(mode="json"),
        PutOptions(kind="test.queue_events", media_type="application/json"),
        return_selected_profile=True,
    )
    return materialize_windowed_rate(
        store,
        WindowedRateSelection(
            representation_ref=definition,
            event_panel_ref=persist_windowed_measurement_events(
                store,
                panel,
                source_ref=SelectedVariableBindingRef.model_validate(source_ref.model_dump()),
            ),
            cohort_start=_START.date(),
            cohort_end=cohort_end,
            as_of=_AS_OF,
        ),
    )


def build_measured_case(
    store: FileSystemCAS,
    *,
    case_id: str,
    rule_owner: str,
    municipal: bool = False,
) -> tuple[ProblemFrame, MeasuredDecisionSelection]:
    """Provide configurable local rules and a finite comparison to the public search."""
    floor = ConstraintSpec(
        constraint_id="small_floor",
        slot_id="small",
        operator=">=",
        value=RateValue(value=Decimal(".5")),
    )
    legal_minimum = ConstraintSpec(
        constraint_id="service_minimum",
        slot_id="overall",
        operator=">=",
        value=RateValue(value=Decimal(".65")),
    )
    context = "municipal" if municipal else "operations"
    cohort_end = date(2025, 1, 20) if municipal else _COHORT_END
    frame = ProblemFrame(
        problem_id=case_id,
        domain="custom",
        stakeholders=[
            StakeholderSpec(
                stakeholder_id="small_group",
                entity_type="agent",
                role="protected residents" if municipal else "protected service staff",
                attributes={"protection": True},
            )
        ],
        objectives=[
            ObjectiveSpec(
                objective_id="timely",
                metric_id="overall",
                direction="maximize",
                target=Decimal(".85"),
            )
        ],
        hard_constraints=[floor, legal_minimum],
    )
    frame_ref = _frame_ref(store, frame)
    definitions = {group: _definition(store, group, context=context) for group in _SIZES}
    rule_ref = persist_measured_decision_rule(
        store,
        MeasuredDecisionRule(
            case_id=case_id,
            revision="owner-rule.1",
            rule_owner=rule_owner,
            source_ref=frame_ref,
            constraints=(floor, legal_minimum),
            measurement_definitions=definitions,
            protected_groups={"small_floor": "small_group"},
        ),
    )
    alternatives = {
        lever: {
            group: _observed(
                store,
                group,
                counts[index],
                definitions[group],
                cohort_end=cohort_end,
                context=context,
                subgroup_completions=counts[1] if group == "overall" else None,
            )
            for index, group in enumerate(_SIZES)
        }
        for lever, counts in _COMPLETIONS.items()
    }
    return frame, MeasuredDecisionSelection(
        frame_ref=frame_ref,
        rule_ref=rule_ref,
        measurement_definitions=definitions,
        measurement_groups={"small": "small_group"},
        cohort_start=_START.date(),
        cohort_end=cohort_end,
        as_of=_AS_OF,
        alternatives=alternatives,
    )


@pytest.mark.parametrize(
    ("case_id", "owner"),
    [("work_queue", "service-operations"), ("town_service", "municipal-service")],
)
def test_floor_gates_weighted_search_in_two_cases(tmp_path: Path, case_id: str, owner: str) -> None:
    store = FileSystemCAS(tmp_path)
    municipal = case_id == "town_service"
    frame, selection = build_measured_case(
        store, case_id=case_id, rule_owner=owner, municipal=municipal
    )
    ref = materialize_measured_decision(store, selection)
    reopened = FileSystemCAS(tmp_path)
    result = read_measured_decision(reopened, ref)

    expected = {
        label: (Decimal(overall) / 40, Decimal(small) / 4)
        for label, (overall, small) in _COMPLETIONS.items()
    }
    assert result.result_ref == ref
    assert result.case_id == case_id
    assert result.controlling_rule is not None and result.controlling_rule.rule_owner == owner
    context = "municipal" if municipal else "operations"
    assert result.measurement_definitions["small"].population_ref == f"local:{context}:small"
    assert result.measurement_definitions["small"].stakeholder_id == "small_group"
    assert result.measurement_definitions["overall"].unit == "ratio"
    assert result.stakeholders[0].role == (
        "protected residents" if municipal else "protected service staff"
    )
    assert result.selection.cohort_end == (date(2025, 1, 20) if municipal else _COHORT_END)
    assert {
        row.alternative_id: (row.measurements["overall"], row.measurements["small"])
        for row in result.alternatives
    } == expected
    assert set(result.admissible_alternative_ids) == {
        label
        for label, (overall, small) in expected.items()
        if small >= Decimal(".5") and overall >= Decimal(".65")
    }
    assert result.best_admissible_alternative_ids == ("balanced",)
    assert {row.alternative_id: row.objective_score for row in result.alternatives} == {
        label: -overall for label, (overall, _) in expected.items()
    }

    edited = frame.model_copy(
        update={
            "objectives": [
                frame.objectives[0].model_copy(
                    update={"weight": Decimal(2), "target": Decimal(".75")}
                )
            ]
        }
    )
    edited_selection = selection.model_copy(update={"frame_ref": _frame_ref(store, edited)})
    edited_result = read_measured_decision(
        store, materialize_measured_decision(store, edited_selection)
    )
    assert edited_result.frame_ref != result.frame_ref
    assert edited_result.best_admissible_alternative_ids == result.best_admissible_alternative_ids
    assert not result.alternatives[1].preferred_targets_satisfied["timely"]
    assert edited_result.alternatives[1].preferred_targets_satisfied["timely"]
    assert edited_result.alternatives[1].objective_score == Decimal("-1.6")


def test_changed_denominator_scope_and_unattached_floor_retain_conditional_search(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path)
    frame, selection = build_measured_case(store, case_id="work_queue", rule_owner="service-owner")
    changed = _definition(store, "small", cohort_event="registered")
    changed_refs = {
        **selection.alternatives["balanced"],
        "small": _observed(store, "small", 2, changed),
    }
    alternate = selection.model_copy(
        update={"alternatives": {**selection.alternatives, "balanced": changed_refs}}
    )
    readback = read_measured_decision(store, materialize_measured_decision(store, alternate))
    balanced = next(row for row in readback.alternatives if row.alternative_id == "balanced")
    assert "small" not in balanced.measurements
    assert balanced.measurement_limitations["small"] == "measurement_definition_or_horizon_changed"
    assert balanced.constraint_status == "unknown"
    assert "balanced" in readback.conditional_alternative_ids
    assert readback.admissible_alternative_ids == ("access",)

    rebased = alternate.model_copy(
        update={
            "measurement_definitions": {**selection.measurement_definitions, "small": changed},
        }
    )
    rebased_result = read_measured_decision(store, materialize_measured_decision(store, rebased))
    changed_row = next(
        row for row in rebased_result.alternatives if row.alternative_id == "balanced"
    )
    assert changed_row.measurements["small"] == Decimal(2) / 3
    assert changed_row.constraint_status == "unknown"
    assert rebased_result.admissible_alternative_ids == ()
    assert rebased_result.controlling_rule is not None
    tampered = rebased_result.controlling_rule.model_copy(
        update={
            "constraints": (
                frame.hard_constraints[0].model_copy(
                    update={"value": RateValue(value=Decimal(".2"))}
                ),
                frame.hard_constraints[1],
            ),
        }
    )
    with pytest.raises(ValueError, match="rule_source_condition_mismatch"):
        persist_measured_decision_rule(store, tampered)

    revised = frame.model_copy(
        update={
            "hard_constraints": frame.hard_constraints[1:],
            "objectives": [frame.objectives[0].model_copy(update={"weight": Decimal(10)})],
        }
    )
    unbound = selection.model_copy(
        update={
            "frame_ref": _frame_ref(store, revised),
            "conditional_assumptions": {"small_floor": "Ask owner for the applicable group floor."},
        }
    )
    result = read_measured_decision(store, materialize_measured_decision(store, unbound))
    assert result.stakeholders[0].attributes["protection"]
    assert result.admissible_alternative_ids == ()
    assert result.conditional_alternative_ids == ("access", "balanced", "fast")
    assert result.selection.conditional_assumptions == unbound.conditional_assumptions
    for row in result.alternatives:
        missing = next(bound for bound in row.bounds if bound.constraint_id == "small_floor")
        assert missing.reason == "obligatory_condition_unattached_or_scope_mismatched"
        assert row.objective_score is not None
