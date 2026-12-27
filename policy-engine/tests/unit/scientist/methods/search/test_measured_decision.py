"""Replay measured policy search with a separate floor-bearing rule and small group."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts import (
    FileSystemCAS,
    PutOptions,
    ensure_ir_artifact_store,
    validate_core_model_json_artifact,
)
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
    MeasuredDecisionReadback,
    MeasuredDecisionRule,
    MeasuredDecisionRuleRef,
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
    eligible_count: int | None = None,
) -> WindowedRateObservationRef:
    if eligible_count is not None and not 1 <= eligible_count <= _SIZES[group]:
        raise ValueError("eligible_count must be within the selected fixture population")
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
        for index in range(eligible_count or _SIZES[group])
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


def _rebind_frame_and_rule(
    store: FileSystemCAS,
    frame: ProblemFrame,
    selection: MeasuredDecisionSelection,
    *,
    objectives: list[ObjectiveSpec],
    hard_constraints: list[ConstraintSpec] | None = None,
    rule_revision: str,
) -> tuple[ProblemFrame, MeasuredDecisionSelection]:
    """Persist the altered goal against the same selected local rule owner."""
    selected_frame = frame.model_copy(
        update={
            "objectives": objectives,
            "hard_constraints": hard_constraints or frame.hard_constraints,
        }
    )
    frame_ref = _frame_ref(store, selected_frame)
    if selection.rule_ref is None:
        raise AssertionError("fixture needs its authenticated local rule")
    parent_rule = validate_core_model_json_artifact(
        MeasuredDecisionRule,
        store,
        MeasuredDecisionRuleRef.model_validate(selection.rule_ref.model_dump()),
    )
    rule_ref = persist_measured_decision_rule(
        store,
        parent_rule.model_copy(
            update={
                "revision": rule_revision,
                "source_ref": frame_ref,
                "constraints": tuple(selected_frame.hard_constraints),
            }
        ),
    )
    return selected_frame, selection.model_copy(
        update={"frame_ref": frame_ref, "rule_ref": rule_ref}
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


def test_decimal_objective_weights_keep_the_exact_winner_after_reopen(
    tmp_path: Path,
) -> None:
    """Keep the small weight that breaks an otherwise exact policy-search tie."""
    store = FileSystemCAS(tmp_path)
    frame, selection = build_measured_case(
        store, case_id="weighted_queue", rule_owner="service-owner"
    )

    def goals(small_weight: Decimal) -> list[ObjectiveSpec]:
        return [
            ObjectiveSpec(
                objective_id="timely",
                metric_id="overall",
                direction="maximize",
                target=Decimal(".75"),
                weight=Decimal(1),
            ),
            ObjectiveSpec(
                objective_id="small_access",
                metric_id="small",
                direction="maximize",
                target=Decimal(".625"),
                weight=small_weight,
            ),
        ]

    def replay(
        small_weight: Decimal, revision: str, *, reverse: bool = False
    ) -> MeasuredDecisionReadback:
        selected_goals = goals(small_weight)
        if reverse:
            selected_goals.reverse()
        _, selected = _rebind_frame_and_rule(
            store,
            frame,
            selection,
            objectives=selected_goals,
            rule_revision=revision,
        )
        result_ref = materialize_measured_decision(store, selected)
        return read_measured_decision(FileSystemCAS(tmp_path), result_ref)

    tie = replay(Decimal(".4"), "weighted.tie.v1")
    reverse_tie = replay(Decimal(".4"), "weighted.tie.reversed.v1", reverse=True)
    assert tie.rule_version == "scientist.measured_candidate_search.v2"
    assert tie.controlling_rule is not None
    assert tie.controlling_rule.rule_owner == "service-owner"
    assert set(tie.best_admissible_alternative_ids) == {"access", "balanced"}
    tie_scores = {row.alternative_id: row.objective_score for row in tie.alternatives}
    assert tie_scores["access"] == tie_scores["balanced"] == Decimal("-1")
    assert reverse_tie.best_admissible_alternative_ids == tie.best_admissible_alternative_ids
    assert {
        row.alternative_id: row.objective_score for row in reverse_tie.alternatives
    } == tie_scores

    just_above = replay(Decimal("0.40000000000000000001"), "weighted.access.v1")
    just_below = replay(Decimal("0.39999999999999999999"), "weighted.balanced.v1")
    assert just_above.best_admissible_alternative_ids == ("access",)
    assert just_below.best_admissible_alternative_ids == ("balanced",)
    above_reversed = replay(
        Decimal("0.40000000000000000001"), "weighted.access.reversed.v1", reverse=True
    )
    below_reversed = replay(
        Decimal("0.39999999999999999999"), "weighted.balanced.reversed.v1", reverse=True
    )
    for original, reversed_goals in ((just_above, above_reversed), (just_below, below_reversed)):
        assert (
            reversed_goals.best_admissible_alternative_ids
            == original.best_admissible_alternative_ids
        )
        assert {
            row.alternative_id: row.objective_score_ratio for row in reversed_goals.alternatives
        } == {row.alternative_id: row.objective_score_ratio for row in original.alternatives}
    above_scores = {row.alternative_id: row.objective_score for row in just_above.alternatives}
    below_scores = {row.alternative_id: row.objective_score for row in just_below.alternatives}
    assert above_scores["access"] < above_scores["balanced"]
    assert below_scores["balanced"] < below_scores["access"]


def test_exact_measured_ratio_controls_floor_and_preferred_target(tmp_path: Path) -> None:
    """Compare the exact 2/3 ratio against adjacent decimal gates on owner-backed data."""
    store = FileSystemCAS(tmp_path)
    frame, selection = build_measured_case(
        store, case_id="ratio_boundary", rule_owner="service-owner"
    )
    small_observation = _observed(
        store,
        "small",
        2,
        selection.measurement_definitions["small"],
        eligible_count=3,
    )
    selected_alternatives = {
        **selection.alternatives,
        "balanced": {
            **selection.alternatives["balanced"],
            "small": small_observation,
        },
    }
    selected = selection.model_copy(update={"alternatives": selected_alternatives})
    rounded_ratio = Decimal("0.6666666666666666666666666667")

    def replay(threshold: Decimal, revision: str) -> MeasuredDecisionReadback:
        floor = frame.hard_constraints[0].model_copy(update={"value": RateValue(value=threshold)})
        goals = [
            ObjectiveSpec(
                objective_id="timely",
                metric_id="overall",
                direction="maximize",
                target=Decimal(".85"),
                weight=Decimal(".6"),
            ),
            ObjectiveSpec(
                objective_id="small_access",
                metric_id="small",
                direction="maximize",
                target=threshold,
                weight=Decimal(".4"),
            ),
        ]
        _, constrained = _rebind_frame_and_rule(
            store,
            frame,
            selected,
            objectives=goals,
            hard_constraints=[floor, *frame.hard_constraints[1:]],
            rule_revision=revision,
        )
        result_ref = materialize_measured_decision(store, constrained)
        return read_measured_decision(FileSystemCAS(tmp_path), result_ref)

    above = replay(rounded_ratio, "ratio.above.v1")
    below_threshold = Decimal("0.6666666666666666666666666666")
    below = replay(below_threshold, "ratio.below.v1")
    assert above.controlling_rule is not None
    assert above.controlling_rule.source_ref == above.frame_ref
    assert above.controlling_rule.rule_owner == "service-owner"
    assert (
        above.selection.alternatives["balanced"]["small"]
        == (below.selection.alternatives["balanced"]["small"])
    )

    above_balanced = next(row for row in above.alternatives if row.alternative_id == "balanced")
    above_floor = next(
        bound for bound in above_balanced.bounds if bound.constraint_id == "small_floor"
    )
    assert above_balanced.measurements["small"] == rounded_ratio
    assert above_balanced.measurement_counts == {"overall": (32, 40), "small": (2, 3)}
    assert above_balanced.objective_score_ratio == (-56, 75)
    assert above_floor.measured == rounded_ratio
    assert above_floor.threshold == rounded_ratio
    assert above_floor.status == "violated"
    assert above_balanced.preferred_targets_satisfied["small_access"] is False
    assert above.admissible_alternative_ids == ("access",)

    below_balanced = next(row for row in below.alternatives if row.alternative_id == "balanced")
    below_floor = next(
        bound for bound in below_balanced.bounds if bound.constraint_id == "small_floor"
    )
    assert below_balanced.measurements["small"] == rounded_ratio
    assert below_floor.measured == rounded_ratio
    assert below_floor.threshold == below_threshold
    assert below_floor.status == "compliant"
    assert below_balanced.preferred_targets_satisfied["small_access"] is True
    assert set(below.admissible_alternative_ids) == {"access", "balanced"}


def test_exact_rule_replay_separates_measurement_revisions_from_migration(tmp_path: Path) -> None:
    """Reopen old ties, reject mixed-rule attribution and forged new decisions."""
    from polisyos.core.artifacts import ProducerInfo, SchemaInfo
    from polisyos.scientist.methods.search import measured_decision as owner

    store = FileSystemCAS(tmp_path)
    frame, selection = build_measured_case(store, case_id="history", rule_owner="operations")
    controls = [
        frame.objectives[0],
        ObjectiveSpec(
            objective_id="access",
            metric_id="small",
            direction="maximize",
            weight=Decimal(".40000000000000000001"),
        ),
    ]
    _, selected = _rebind_frame_and_rule(
        store, frame, selection, objectives=controls, rule_revision="access.v1"
    )
    legacy = owner._search(
        store, selected, None, rule_version="scientist.measured_candidate_search.v1"
    )

    def persist(
        result: owner.MeasuredDecisionResult, version: str
    ) -> owner.MeasuredDecisionResultRef:
        ref = store.put_json(
            result,
            PutOptions(
                kind=result.ARTIFACT_KIND,
                media_type=result.ARTIFACT_MEDIA_TYPE,
                schema=SchemaInfo(name=result.ARTIFACT_SCHEMA_NAME, version=version),
                producer=ProducerInfo(component=owner.__name__, version=result.rule_version),
                inputs=selected.lineage_inputs(),
            ),
            return_selected_profile=True,
        )
        return owner.MeasuredDecisionResultRef.model_validate(ref.model_dump())

    old_ref = persist(legacy, "1.0")
    current_ref = materialize_measured_decision(store, selected)
    old = read_measured_decision(store, old_ref)
    current = read_measured_decision(store, current_ref)
    assert old.best_admissible_alternative_ids == ("access", "balanced")
    assert current.best_admissible_alternative_ids == ("access",)
    assert all("measurement_counts" not in row.model_dump() for row in old.alternatives)
    bad_manifest = persist(legacy, "2.0")
    with pytest.raises(ValueError, match="measured_decision_rule_schema_mismatch"):
        read_measured_decision(store, bad_manifest)
    with pytest.raises(
        ValueError, match="measured_decision_revision_requires_current_rule_baseline"
    ):
        owner.replay_measured_decision_observation(
            store,
            predecessor_ref=old_ref,
            alternative_id="balanced",
            metric_id="small",
            previous_observation_ref=selected.alternatives["balanced"]["small"],
            replacement_observation_ref=selected.alternatives["access"]["small"],
        )
    actual = owner.MeasuredDecisionResult.model_validate(current.model_dump(exclude={"result_ref"}))
    forged = persist(
        actual.model_copy(
            update={"best_admissible_alternative_ids": old.best_admissible_alternative_ids}
        ),
        "2.0",
    )
    with pytest.raises(ValueError, match="measured_decision_replay_mismatch"):
        read_measured_decision(store, forged)
    assert read_measured_decision(store, old_ref) == old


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


def _district_coverage(
    store: FileSystemCAS,
    definition: VariableRepresentationRef,
    *,
    overlap: int | None,
    capacity: int | None = None,
    include_a: bool = True,
    swap_member: bool = False,
) -> WindowedRateObservationRef:
    """Supply individual event rows, retaining both records for a shared recipient."""
    eligible = tuple(f"{'north' if i % 2 else 'south'}-{i}" for i in range(1000))
    if swap_member:
        eligible = (*eligible[:-1], "north-other")
    accepted = set(range(400))
    entries = [
        WindowedMeasurementEvent(
            event_id=f"admission:{person}",
            subject_id=person,
            event="eligible",
            channel="office",
            occurred_at=_START + timedelta(days=1),
        )
        for person in eligible
    ]
    groups = {"baseline": range(400)}
    if include_a:
        groups["a"] = range(400, 450)
    if overlap is not None:
        groups["b"] = range(450 - overlap, 510 - overlap)
    for group, recipients in groups.items():
        for index in recipients:
            if capacity is not None and index not in accepted and len(accepted) >= capacity + 400:
                continue
            accepted.add(index)
            entries.append(
                WindowedMeasurementEvent(
                    event_id=f"{group}:{eligible[index]}",
                    subject_id=eligible[index],
                    event="completed",
                    channel="office",
                    occurred_at=_START + timedelta(days=4),
                )
            )
    panel = WindowedMeasurementEvents(
        events=tuple(entries),
        population_ref="local:districts:overall",
        coverage_ref="local:districts:queue",
        coverage_start=_START,
        observed_through=_AS_OF,
        available_at=_AS_OF,
    )
    raw = store.put_json(
        panel.model_dump(mode="json"),
        PutOptions(kind="test.district_service_records", media_type="application/json"),
        return_selected_profile=True,
    )
    return materialize_windowed_rate(
        store,
        WindowedRateSelection(
            representation_ref=definition,
            event_panel_ref=persist_windowed_measurement_events(
                store, panel, source_ref=SelectedVariableBindingRef.model_validate(raw.model_dump())
            ),
            cohort_start=_START.date(),
            cohort_end=_COHORT_END,
            as_of=_AS_OF,
        ),
    )


def test_revised_district_overlap_replays_one_search_slot_against_the_same_floor(
    tmp_path: Path,
) -> None:
    """Distinguish an input change from an actual switch in admissible alternatives."""
    from polisyos.scientist.methods.search.measured_decision import (
        read_measured_decision_revision,
        replay_measured_decision_observation,
    )

    store = FileSystemCAS(tmp_path / "cas")
    definition = _definition(store, "overall", context="districts")
    floor = ConstraintSpec(
        constraint_id="coverage_floor",
        slot_id="overall",
        operator=">=",
        value=RateValue(value=Decimal(".5")),
    )
    frame = ProblemFrame(
        problem_id="two_district_reach",
        domain="custom",
        objectives=[ObjectiveSpec(objective_id="reach", metric_id="overall", direction="maximize")],
        hard_constraints=[floor],
    )
    frame_ref = _frame_ref(store, frame)
    definitions = {"overall": definition}
    rule_ref = persist_measured_decision_rule(
        store,
        MeasuredDecisionRule(
            case_id=frame.problem_id,
            revision="trial.1",
            rule_owner="local-scenario",
            source_ref=frame_ref,
            constraints=(floor,),
            measurement_definitions=definitions,
        ),
    )

    def panel(
        overlap: int | None, *, include_a: bool = True, swap_member: bool = False
    ) -> WindowedRateObservationRef:
        return _district_coverage(
            store, definition, overlap=overlap, include_a=include_a, swap_member=swap_member
        )

    original = panel(25)
    base = panel(None, include_a=False)
    a_only = panel(None)
    selection = MeasuredDecisionSelection(
        frame_ref=frame_ref,
        rule_ref=rule_ref,
        measurement_definitions=definitions,
        cohort_start=_START.date(),
        cohort_end=_COHORT_END,
        as_of=_AS_OF,
        alternatives={
            "baseline": {"overall": base},
            "A": {"overall": a_only},
            "A+B": {"overall": original},
        },
    )
    predecessor_ref = materialize_measured_decision(store, selection)
    initial = read_measured_decision(store, predecessor_ref)
    assert {r.alternative_id: r.measurements["overall"] for r in initial.alternatives} == {
        "baseline": Decimal(".4"),
        "A": Decimal(".45"),
        "A+B": Decimal(".485"),
    }
    assert initial.best_admissible_alternative_ids == ()

    for overlap, capacity, expected, changed in (
        (9, None, ".501", True),
        (10, None, ".500", True),
        (11, None, ".499", False),
        (20, None, ".490", False),
        (10, 80, ".480", False),
        (25, 80, ".480", False),
    ):
        updated = _district_coverage(store, definition, overlap=overlap, capacity=capacity)
        revision_ref = replay_measured_decision_observation(
            store,
            predecessor_ref=predecessor_ref,
            alternative_id="A+B",
            metric_id="overall",
            previous_observation_ref=original,
            replacement_observation_ref=updated,
        )
        fresh = FileSystemCAS(store.root)
        comparison = read_measured_decision_revision(
            fresh, revision_ref, predecessor_ref=predecessor_ref
        )
        assert comparison.previous == initial
        assert comparison.choice_changed is changed
        revised = comparison.revised
        assert revised.authority_purpose == "candidate_policy_search"
        assert revised.best_admissible_alternative_ids == (("A+B",) if changed else ())
        assert revised.selection.alternatives == {
            **selection.alternatives,
            "A+B": {"overall": updated},
        }
        assert {r.alternative_id: r.measurements["overall"] for r in revised.alternatives} == {
            "baseline": Decimal(".4"),
            "A": Decimal(".45"),
            "A+B": Decimal(expected),
        }
        if overlap == 10 and capacity is None:
            with pytest.raises(ValueError):
                read_measured_decision_revision(
                    fresh, revision_ref, predecessor_ref=revised.result_ref
                )

    assert read_measured_decision(FileSystemCAS(store.root), predecessor_ref) == initial
    for old, wrong in (
        (original, original),
        (base, panel(10)),
        (original, panel(10, swap_member=True)),
    ):
        with pytest.raises(ValueError):
            replay_measured_decision_observation(
                store,
                predecessor_ref=predecessor_ref,
                alternative_id="A+B",
                metric_id="overall",
                previous_observation_ref=old,
                replacement_observation_ref=wrong,
            )


def test_reselection_refuses_removed_limitations_and_misbound_operands(tmp_path: Path) -> None:
    """Keep profile and cohort identity mandatory even at the same measured rate."""
    from polisyos.scientist.methods.search.measured_decision import (
        MeasuredDecisionRevisionRef,
        read_measured_decision_revision,
        replay_measured_decision_observation,
    )

    store = FileSystemCAS(tmp_path / "cas")
    _, selection = build_measured_case(store, case_id="queue_review", rule_owner="local")
    predecessor = materialize_measured_decision(store, selection)
    old = selection.alternatives["balanced"]["overall"]
    new = _observed(
        store,
        "overall",
        25,
        selection.measurement_definitions["overall"],
        subgroup_completions=2,
    )
    revision_ref = replay_measured_decision_observation(
        store,
        predecessor_ref=predecessor,
        alternative_id="balanced",
        metric_id="overall",
        previous_observation_ref=old,
        replacement_observation_ref=new,
    )
    comparison = read_measured_decision_revision(store, revision_ref, predecessor_ref=predecessor)
    assert comparison.previous.best_admissible_alternative_ids == ("balanced",)
    assert comparison.revised.best_admissible_alternative_ids == ("access",)
    assert comparison.choice_changed
    assert comparison.revision.authority_purpose == "candidate_comparison_only"
    manifest = store.get_manifest(revision_ref)
    for mutation, reason in (
        ("limitations", "limitations"),
        ("lineage", "exact_owner_or_lineage_mismatch"),
        ("winner", "revision_replay_mismatch"),
    ):
        payload = comparison.revision.model_dump(mode="json")
        inputs = manifest.inputs
        if mutation == "limitations":
            del payload["limitations"]
        elif mutation == "lineage":
            inputs = [item for item in inputs if item.role != "replacement_observation"]
        else:
            payload["choice_changed"] = False
        changed_ref = store.put_json(
            payload,
            PutOptions(
                kind=manifest.kind,
                media_type=manifest.media_type,
                schema=manifest.artifact_schema,
                producer=manifest.producer,
                inputs=inputs,
            ),
            return_selected_profile=True,
        )
        if mutation == "lineage":
            assert changed_ref.artifact_id == revision_ref.artifact_id
            assert changed_ref.manifest_profile_sha256 != revision_ref.manifest_profile_sha256
        with pytest.raises(ValueError, match=reason):
            read_measured_decision_revision(
                FileSystemCAS(store.root),
                MeasuredDecisionRevisionRef.model_validate(changed_ref.model_dump()),
                predecessor_ref=predecessor,
            )

    for replacement, reason in (
        (selection.alternatives["fast"]["overall"], "already_selected"),
        (
            _observed(
                store,
                "overall",
                25,
                selection.measurement_definitions["overall"],
                cohort_end=date(2025, 1, 23),
            ),
            "scope_changed",
        ),
        (
            _observed(
                store, "overall", 25, _definition(store, "overall", cohort_event="registered")
            ),
            "scope_changed",
        ),
    ):
        with pytest.raises(ValueError, match=reason):
            replay_measured_decision_observation(
                store,
                predecessor_ref=predecessor,
                alternative_id="balanced",
                metric_id="overall",
                previous_observation_ref=old,
                replacement_observation_ref=replacement,
            )
