"""Replay measured cohorts under exact event and definition revisions."""

import json
from argparse import ArgumentParser
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from polisyos.core.artifacts import FileSystemCAS, PutOptions
from polisyos.core.contracts.variable_binding import (
    MeasurementAxis,
    MeasurementBindingProfile,
    SelectedVariableBindingRef,
    VariableRepresentation,
    VariableRepresentationRef,
    WindowedRateDefinition,
    compare_measurement_representation_axes,
    load_variable_representation,
    variable_representation_manifest_inputs,
)
from polisyos.data_forge.domains.catalog.knowledge.acquisition_authority import (
    _compare_preacquisition_representation_axes,
)
from polisyos.scientist.methods.backtesting.windowed_measurement import (
    WindowedMeasurementEvent,
    WindowedMeasurementEvents,
    WindowedRateSelection,
    compare_windowed_rates,
    evaluate_windowed_rate_forecast,
    materialize_windowed_rate,
    materialize_windowed_rate_forecast,
    persist_windowed_measurement_events,
    read_windowed_rate,
    read_windowed_rate_forecast,
)
from tests._helpers.artifacts import (
    make_variable_semantic_definition,
    put_selected_variable_contract,
)

_POPULATION = "population:eligible-applicants"
_COVERAGE = "service:local-applications"
_NOW = datetime(2025, 2, 2, tzinfo=UTC)


def _define_rate(store, *, cohort_event, start_event, title, revision):
    definition, _ = make_variable_semantic_definition(store, "test.windowed-completion")
    numerator, _ = make_variable_semantic_definition(store, "test.completed-within-window")
    denominator, _ = make_variable_semantic_definition(store, f"test.{cohort_event}")
    representation = VariableRepresentation(
        schema_version="polisyos.catalog.variable_representation.v4",
        representation_id="test.windowed-completion",
        revision=revision,
        semantic_definition_ref=definition,
        quantity_kind="outcome",
        measure_form="rate",
        unit_id="ratio",
        scale_to_unit=Decimal(1),
        numerator_ref=numerator,
        denominator_ref=denominator,
        time_support="period_rate",
        temporal_granularity="day",
        population_ref=_POPULATION,
        windowed_rate=WindowedRateDefinition(
            title=title,
            cohort_event=cohort_event,
            start_event=start_event,
            end_event="completed",
            window_days=7,
            channels=("office", "online"),
            time_zone="Europe/Kyiv",
            coverage_ref=_COVERAGE,
        ),
    )
    ref = put_selected_variable_contract(
        store,
        representation,
        version="4.0",
        inputs=variable_representation_manifest_inputs(representation),
    )
    return VariableRepresentationRef.model_validate(ref.model_dump())


def _event(subject, event, at, *, channel="online"):
    return WindowedMeasurementEvent(
        event_id=f"{subject}-{event}",
        subject_id=subject,
        event=event,
        channel=channel,
        occurred_at=at,
    )


def _persist_panel(store, events, *, observed_through=_NOW):
    panel = WindowedMeasurementEvents(
        population_ref=_POPULATION,
        coverage_ref=_COVERAGE,
        coverage_start=datetime(2024, 12, 29, tzinfo=UTC),
        observed_through=observed_through,
        available_at=observed_through,
        events=tuple(events),
    )
    source = store.put_json(
        panel.model_dump(mode="json"),
        PutOptions(kind="test.service_event_export", media_type="application/json"),
        return_selected_profile=True,
    )
    return persist_windowed_measurement_events(
        store, panel, source_ref=SelectedVariableBindingRef.model_validate(source.model_dump())
    )


def _calculate(store, representation, panel_ref, *, day=2, as_of=_NOW):
    return materialize_windowed_rate(
        store,
        WindowedRateSelection(
            representation_ref=representation,
            event_panel_ref=panel_ref,
            cohort_start=date(2025, 1, day),
            cohort_end=date(2025, 1, day + 1),
            as_of=as_of,
        ),
    )


def _read_backtest_cli(tmp_path, store, *, baseline_ref, current_ref, forecast_ref):
    from polisyos.scientist.methods.backtesting.cli import (
        add_backtest_subparser,
        run_backtest_command,
    )

    config = tmp_path / "windowed-replay.json"
    config.write_text(
        json.dumps(
            {
                "baseline_ref": baseline_ref.model_dump(mode="json"),
                "current_ref": current_ref.model_dump(mode="json"),
                "forecast_ref": forecast_ref.model_dump(mode="json"),
            }
        ),
        encoding="utf-8",
    )
    parser = ArgumentParser(prog="polisyos scientist")
    add_backtest_subparser(parser.add_subparsers(required=True))
    args = parser.parse_args(
        ["backtest", "--windowed-replay", str(config), "--cas-root", str(store.root)]
    )
    exit_code, output = run_backtest_command(args)
    assert exit_code == 0, output
    return json.loads(output)


def test_registered_rise_does_not_establish_a_rise_for_eligible_population(tmp_path):
    store = FileSystemCAS(tmp_path / "cas")
    events = []
    for day, registered in ((2, 800), (16, 750)):
        t = datetime(2025, 1, day, 9, tzinfo=UTC)
        for index in range(1000):
            subject = f"{day}-{index}"
            channel = "online" if index % 2 else "office"
            for event in ("eligible", "first_contact"):
                events.append(_event(subject, event, t, channel=channel))
            if index < registered:
                events.append(_event(subject, "registered", t, channel=channel))
            if index < 600:
                events.append(_event(subject, "completed", t + timedelta(days=2), channel=channel))
    panel = _persist_panel(store, events)
    registered = _define_rate(
        store,
        cohort_event="registered",
        start_event="first_contact",
        title="Timely completion among registered applicants",
        revision="1",
    )
    eligible = _define_rate(
        store,
        cohort_event="eligible",
        start_event="first_contact",
        title="Timely completion among eligible applicants",
        revision="2",
    )
    r1 = _calculate(store, registered, panel)
    r2 = _calculate(store, registered, panel, day=16)
    e1 = _calculate(store, eligible, panel)
    e2 = _calculate(store, eligible, panel, day=16)
    fresh = FileSystemCAS.open_existing_read_only(store.root)

    # An independent count from source events does not consume the saved rate.
    for ref, day, cohort_event, expected in (
        (r1, 2, "registered", (600, 800)),
        (r2, 16, "registered", (600, 750)),
        (e1, 2, "eligible", (600, 1000)),
        (e2, 16, "eligible", (600, 1000)),
    ):
        completed = {row.subject_id for row in events if row.event == "completed"}
        cohort = {
            row.subject_id
            for row in events
            if row.event == cohort_event and row.occurred_at.day == day
        }
        assert (len(cohort & completed), len(cohort)) == expected
        observation = read_windowed_rate(fresh, ref)
        assert (observation.numerator, observation.denominator) == expected
        assert observation.rate == Decimal(expected[0]) / Decimal(expected[1])
        assert cohort_event in observation.title

    assert compare_windowed_rates(fresh, r1, r2).rate_delta == Decimal("0.05")
    assert compare_windowed_rates(fresh, e1, e2).rate_delta == Decimal(0)
    inverse = compare_windowed_rates(fresh, r1, e2)
    assert inverse.changed_axes == ("denominator_ref", "cohort_event")
    assert inverse.status == "definition_changed" and inverse.rate_delta is None

    issued = datetime(2025, 1, 12, tzinfo=UTC)
    prior = _persist_panel(
        store,
        [row for row in events if row.occurred_at <= issued],
        observed_through=issued,
    )
    for representation, observed_ref, cross_definition_ref, point, delta in (
        (registered, r2, e2, Decimal("0.75"), Decimal("0.05")),
        (eligible, e2, r2, Decimal("0.6"), Decimal(0)),
    ):
        baseline_ref = _calculate(store, representation, prior, as_of=issued)
        forecast_ref = materialize_windowed_rate_forecast(
            store,
            baseline_ref,
            cohort_start=date(2025, 1, 16),
            cohort_end=date(2025, 1, 17),
            issued_at=issued,
        )
        reader = FileSystemCAS.open_existing_read_only(store.root)
        forecast = read_windowed_rate_forecast(reader, forecast_ref)
        assert forecast.point == point
        assert forecast.representation_ref == representation
        outcome = evaluate_windowed_rate_forecast(reader, forecast_ref, observed_ref)
        assert outcome.status == "observed"
        assert outcome.observed_minus_forecast == delta
        changed = evaluate_windowed_rate_forecast(reader, forecast_ref, cross_definition_ref)
        assert changed.status == "definition_changed"
        assert changed.observed_minus_forecast is None
        rendered = _read_backtest_cli(
            tmp_path,
            store,
            baseline_ref=baseline_ref,
            current_ref=observed_ref,
            forecast_ref=forecast_ref,
        )
        assert rendered["forecast"] == forecast.model_dump(mode="json")
        assert rendered["evaluation"] == outcome.model_dump(mode="json")
        assert rendered["current"] == read_windowed_rate(reader, observed_ref).model_dump(
            mode="json"
        )


def test_backtest_refuses_unchanged_title_after_cohort_boundary_changes(tmp_path):
    store = FileSystemCAS(tmp_path / "cas")
    title = "Timely completion"
    original = _define_rate(
        store,
        cohort_event="eligible",
        start_event="first_contact",
        title=title,
        revision="1",
    )
    revised = _define_rate(
        store,
        cohort_event="registered",
        start_event="first_contact",
        title=title,
        revision="2",
    )

    # The Jan 16 local cohort starts the previous evening in UTC.
    opens_at = datetime(2025, 1, 15, 22, tzinfo=UTC)
    closes_at = opens_at + timedelta(days=1)
    historical_start = datetime(2025, 1, 2, 9, tzinfo=UTC)
    issued_at = datetime(2025, 1, 12, tzinfo=UTC)
    events = []
    for subject, eligible_at, registered_at in (
        ("prior", historical_start, historical_start),
        ("before", opens_at - timedelta(seconds=1), opens_at - timedelta(seconds=1)),
        ("at-opening", opens_at, opens_at),
        ("inside", opens_at + timedelta(hours=1), opens_at + timedelta(hours=1)),
        ("at-closing", closes_at - timedelta(seconds=1), closes_at),
    ):
        events.extend(
            (
                _event(subject, "eligible", eligible_at),
                _event(subject, "first_contact", eligible_at),
                _event(subject, "registered", registered_at),
            )
        )
    events.extend(
        (
            _event("prior", "completed", historical_start + timedelta(days=1)),
            _event("at-opening", "completed", opens_at + timedelta(days=1)),
            _event("at-closing", "completed", closes_at + timedelta(days=1)),
        )
    )
    prior_panel = _persist_panel(
        store,
        [event for event in events if event.occurred_at <= issued_at],
        observed_through=issued_at,
    )
    baseline_ref = _calculate(store, original, prior_panel, as_of=issued_at)
    forecast_ref = materialize_windowed_rate_forecast(
        store,
        baseline_ref,
        cohort_start=date(2025, 1, 16),
        cohort_end=date(2025, 1, 17),
        issued_at=issued_at,
    )
    current_panel = _persist_panel(store, events)
    original_outcome = _calculate(store, original, current_panel, day=16)
    revised_outcome = _calculate(store, revised, current_panel, day=16)
    independent_membership = {
        kind: {
            event.subject_id
            for event in events
            if event.event == kind and opens_at <= event.occurred_at < closes_at
        }
        for kind in ("eligible", "registered")
    }
    assert independent_membership == {
        "eligible": {"at-opening", "inside", "at-closing"},
        "registered": {"at-opening", "inside"},
    }

    original_view = _read_backtest_cli(
        tmp_path,
        store,
        baseline_ref=baseline_ref,
        current_ref=original_outcome,
        forecast_ref=forecast_ref,
    )
    revised_view = _read_backtest_cli(
        tmp_path,
        store,
        baseline_ref=baseline_ref,
        current_ref=revised_outcome,
        forecast_ref=forecast_ref,
    )
    assert original_view["current"]["title"] == revised_view["current"]["title"] == title
    assert original_view["current"]["denominator"] == len(independent_membership["eligible"])
    assert revised_view["current"]["denominator"] == len(independent_membership["registered"])
    assert original_view["current"]["numerator"] == 2
    assert revised_view["current"]["numerator"] == 1
    assert original_view["evaluation"]["status"] == "observed"
    assert revised_view["evaluation"]["status"] == "definition_changed"
    assert revised_view["evaluation"]["observed_minus_forecast"] is None
    assert revised_view["comparison"]["changed_axes"] == ["denominator_ref", "cohort_event"]
    assert revised_view["forecast"] == original_view["forecast"]
    assert revised_view["baseline"] == original_view["baseline"]


def test_same_title_and_new_clock_preserve_historical_rate_and_censoring(tmp_path):
    store = FileSystemCAS(tmp_path / "cas")
    t = datetime(2025, 1, 2, 9, tzinfo=UTC)
    observed_through = t + timedelta(days=8)
    events = []
    for subject in ("unchanged", "shifted", "pending", "missing"):
        events.append(_event(subject, "eligible", t))
        if subject != "missing":
            events.append(_event(subject, "first_contact", t))
        if subject != "missing":
            offset = {"unchanged": 0, "shifted": 1, "pending": 3}[subject]
            events.append(_event(subject, "registered", t + timedelta(days=offset)))
    events.extend(
        [
            _event("unchanged", "completed", t + timedelta(days=1)),
            _event("shifted", "completed", t + timedelta(days=8)),
        ]
    )
    old = _define_rate(
        store,
        cohort_event="eligible",
        start_event="first_contact",
        title="Timely completion",
        revision="1",
    )
    new = _define_rate(
        store,
        cohort_event="eligible",
        start_event="registered",
        title="Timely completion",
        revision="2",
    )
    early = _persist_panel(store, events, observed_through=observed_through)
    old_ref = _calculate(store, old, early)
    new_ref = _calculate(store, new, early)
    fresh = FileSystemCAS.open_existing_read_only(store.root)
    old_read = read_windowed_rate(fresh, old_ref)
    new_read = read_windowed_rate(fresh, new_ref)
    assert old_read.title == new_read.title
    assert (old_read.numerator, new_read.numerator) == (1, 2)
    assert old_read.denominator == new_read.denominator == 4
    assert (old_read.right_censored, new_read.right_censored) == (0, 1)
    assert old_read.missing_start == new_read.missing_start == 1
    assert new_read.status == "incomplete" and new_read.rate is None
    changed = compare_windowed_rates(fresh, old_ref, new_ref)
    assert changed.changed_axes == ("start_event",)
    assert changed.rate_delta is None
    assert changed.baseline_observed_share == Decimal("0.75")
    assert changed.current_observed_share == Decimal("0.5")
    assert read_windowed_rate(fresh, old_ref) == old_read

    old_representation = load_variable_representation(fresh, old)
    new_representation = load_variable_representation(fresh, new)
    legacy = MeasurementBindingProfile(
        profile_id="test.annual",
        revision="1",
        required_axes=(
            MeasurementAxis.QUANTITY_KIND,
            MeasurementAxis.MEASURE_FORM,
            MeasurementAxis.UNIT_ID,
            MeasurementAxis.TIME_SUPPORT,
            MeasurementAxis.NUMERATOR_REF,
            MeasurementAxis.DENOMINATOR_REF,
        ),
    )
    assert compare_measurement_representation_axes(old_representation, new_representation, legacy)[
        2
    ] == ("profile_windowed_rate_axis_not_required",)
    assert (
        _compare_preacquisition_representation_axes(old_representation, new_representation, legacy)[
            2
        ]
        == "profile_windowed_rate_axis_not_required"
    )
    windowed = MeasurementBindingProfile.model_validate(
        legacy.model_dump()
        | {
            "schema_version": "polisyos.catalog.measurement_binding_profile.v4",
            "required_axes": (*legacy.required_axes, MeasurementAxis.WINDOWED_RATE),
        }
    )
    assert compare_measurement_representation_axes(
        old_representation, new_representation, windowed
    )[2] == ("required_axis_mismatch:windowed_rate",)

    too_early = new_read.selection.model_copy(update={"as_of": t})
    with pytest.raises(ValueError, match="windowed_measurement_selected_coverage_mismatch"):
        materialize_windowed_rate(store, too_early)
