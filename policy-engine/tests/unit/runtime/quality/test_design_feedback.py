"""Reassess a real N6 search through a selected, persisted N7 counterexample."""

from __future__ import annotations

import subprocess
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import partial
from json import dumps
from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts import (
    ArtifactRef,
    Ed25519Signer,
    FileSystemCAS,
    KeyPair,
    ProducerInfo,
    PutOptions,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
)
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts import SelectedVariableBindingRef
from polisyos.ir.governance import ConstraintSpec
from polisyos.ir.kernel import RateValue
from polisyos.runtime.quality.design_feedback import (
    DesignFeedbackRead,
    DesignFeedbackRequest,
    DesignFeedbackTrust,
    DesignObjection,
    _check_observation_bound,
    _feedback_basis,
    execute_design_feedback,
    persist_design_objection,
    read_design_feedback,
)
from polisyos.runtime.quality.design_search_portfolio import (
    _portfolio_inputs,
    _PortfolioRecord,
    _put,
    execute_design_search_portfolio,
    read_design_search_portfolio,
)
from polisyos.runtime.quality.measured_decision_framing import verify_measured_decision_framing
from polisyos.scientist.methods.backtesting.windowed_measurement import (
    WindowedMeasurementEvent,
    WindowedMeasurementEvents,
    WindowedRateObservationRef,
    WindowedRateSelection,
    materialize_windowed_rate,
    persist_windowed_measurement_events,
    read_windowed_rate,
)
from polisyos.scientist.policy_design import read_measured_decision
from tests._helpers.design_search_portfolio import build_design_search_case

if TYPE_CHECKING:
    from pathlib import Path

    from polisyos.runtime.quality.design_search_portfolio import DesignSearchRead
    from polisyos.scientist.methods.search.measured_decision import MeasuredDefinitionReading


def _oracle(search: DesignSearchRead, removed: frozenset[str] = frozenset()) -> tuple[str, ...]:
    points = {
        row.candidate_id: tuple(
            row.model_values[model][axis.metric_id] * (1 if axis.direction == "minimize" else -1)
            for model in search.model_ids
            for axis in search.axes
        )
        for row in search.trials
        if row.status == "feasible" and row.candidate_id not in removed
    }
    return tuple(
        row
        for row, values in points.items()
        if not any(
            competitor != row
            and all(a <= b for a, b in zip(other, values, strict=True))
            and any(a < b for a, b in zip(other, values, strict=True))
            for competitor, other in points.items()
        )
    )


def _observe(
    store: FileSystemCAS,
    measurement: MeasuredDefinitionReading,
    *,
    trial_ref: ArtifactRef,
    tag: str,
    numerator: int,
    as_of: datetime,
    shift_end: bool = False,
    source_parent: ArtifactRef | None = None,
) -> tuple[WindowedRateObservationRef, ArtifactRef]:
    window = measurement.window
    start = datetime.combine(measurement.cohort_start, datetime.min.time(), tzinfo=UTC)
    end = measurement.cohort_end + timedelta(days=int(shift_end))
    panel = WindowedMeasurementEvents(
        population_ref=measurement.population_ref,
        coverage_ref=window.coverage_ref,
        coverage_start=start,
        observed_through=as_of,
        available_at=as_of,
        events=tuple(
            WindowedMeasurementEvent(
                event_id=f"{tag}:{i}:{name}",
                subject_id=f"{tag}-{i}",
                event=name,
                occurred_at=start + timedelta(hours=index + 1),
                channel=window.channels[0],
            )
            for i in range(4)
            for index, name in enumerate(
                dict.fromkeys((window.cohort_event, window.start_event, window.end_event))
            )
            if name != window.end_event or i < numerator
        ),
    )
    inputs = [input_ref_from_artifact_ref(trial_ref, role="evaluated_program")]
    if source_parent is not None:
        inputs.append(input_ref_from_artifact_ref(source_parent, role="antecedent_observation"))
    source = store.put_json(
        panel.model_dump(mode="json"),
        PutOptions(
            kind="fixture.scoped_design_observation", media_type="application/json", inputs=inputs
        ),
        return_selected_profile=True,
    )
    panel_ref = persist_windowed_measurement_events(
        store, panel, source_ref=SelectedVariableBindingRef.model_validate(source.model_dump())
    )
    observed = materialize_windowed_rate(
        store,
        WindowedRateSelection(
            representation_ref=measurement.representation_ref,
            event_panel_ref=panel_ref,
            cohort_start=measurement.cohort_start,
            cohort_end=end,
            as_of=as_of,
        ),
    )
    return observed, source


def _controlled_rate(
    store: FileSystemCAS, source: ArtifactRef, measurement: MeasuredDefinitionReading
) -> tuple[int, int, Decimal]:
    window = measurement.window
    rows = load_core_json_artifact(store, source)["events"]
    cohort = {row["subject_id"] for row in rows if row["event"] == window.cohort_event}
    reached = {row["subject_id"] for row in rows if row["event"] == window.end_event}
    observed = len(cohort & reached)
    return observed, len(cohort), Decimal(observed) / len(cohort)


def _signed(store: FileSystemCAS, objection: DesignObjection, key: KeyPair) -> ArtifactRef:
    ref = persist_design_objection(store, objection)
    store.sign_artifact(ref, Ed25519Signer(key.private_key), signer_identity=objection.reviewer_id)
    return ref


def _run_cli(
    store: FileSystemCAS,
    trust_path: Path,
    flag: str,
    input_path: Path,
) -> DesignFeedbackRead:
    process = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "tools.ops_runners.runtime_cli",
            "scientist",
            "replay-design-feedback",
            "--cas-root",
            str(store.root),
            "--trust",
            str(trust_path),
            flag,
            str(input_path),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert process.returncode == 0, process.stdout + process.stderr
    return DesignFeedbackRead.model_validate_json(process.stdout)


def test_observation_bound_uses_exact_cohort_counts_at_a_decimal_boundary() -> None:
    """Separate the exact 2/3 cohort from its rounded decimal display at the gate."""
    rounded_two_thirds = Decimal("0.6666666666666666666666666667")
    exact_boundary = ConstraintSpec(
        constraint_id="two_thirds_or_more",
        slot_id="resident.coverage",
        operator=">=",
        value=rounded_two_thirds,
    )
    legacy = _check_observation_bound(
        exact_boundary,
        exact_boundary,
        "resident.coverage",
        2,
        3,
        rounded_two_thirds,
        use_exact_counts=False,
    )
    exact = _check_observation_bound(
        exact_boundary,
        exact_boundary,
        "resident.coverage",
        2,
        3,
        rounded_two_thirds,
        use_exact_counts=True,
    )
    assert legacy.status == "compliant"
    assert exact.status == "violated"

    just_below = exact_boundary.model_copy(
        update={"value": Decimal("0.6666666666666666666666666666")}
    )
    accepted = _check_observation_bound(
        just_below,
        just_below,
        "resident.coverage",
        2,
        3,
        rounded_two_thirds,
        use_exact_counts=True,
    )
    assert accepted.status == "compliant"


def test_objection_replays_n7_and_revises_only_the_bound_n6_branch(tmp_path: Path) -> None:
    case = build_design_search_case(tmp_path)
    store = case.store
    search_ref = execute_design_search_portfolio(store, case.request, trust=case.trust)
    search = read_design_search_portfolio(store, search_ref, trust=case.trust)
    assert search.frontier_ids == _oracle(search)
    assert len([row for row in search.trials if row.status == "feasible"]) >= 2
    (tmp_path / "original-n6-reader.json").write_text(
        search.model_dump_json(indent=2), encoding="utf-8"
    )
    original_choice = search.frontier_ids[0]
    trial = next(row for row in search.trials if row.candidate_id == original_choice)
    assert trial.joint_result_ref is not None
    exact = read_measured_decision(
        store,
        case.request.decision_ref,
        verify_framing=partial(verify_measured_decision_framing, store),
    )
    assert exact.controlling_rule is not None
    constraint = next(
        row
        for row in exact.controlling_rule.constraints
        if row.constraint_id in exact.controlling_rule.protected_groups
    )
    assert constraint.operator == ">=" and constraint.slot_id is not None
    threshold = (
        constraint.value.as_ratio()
        if isinstance(constraint.value, RateValue)
        else Decimal(str(constraint.value))
    )
    assert Decimal(1) / 4 < threshold <= 1
    metric = exact.measurement_definitions[constraint.slot_id]
    observe = partial(_observe, store, metric, trial_ref=trial.joint_result_ref)
    at = max(
        exact.selection.as_of,
        datetime.combine(metric.cohort_end, datetime.min.time(), tzinfo=UTC)
        + timedelta(days=metric.window.window_days),
    ) + timedelta(days=1)
    key = KeyPair.generate()
    trust = DesignFeedbackTrust(
        search_trust=case.trust,
        reviewer_id="local-measurement-reviewer",
        reviewer_public_key_pem=key.public_pem().decode(),
        case_id=exact.case_id,
        valid_from=at,
        valid_until=at + timedelta(days=8),
        followup_limit_usd=Decimal(25),
    )
    trust_path = tmp_path / "feedback-trust.json"
    trust_path.write_text(trust.model_dump_json(), encoding="utf-8")
    observed, source = observe(tag="first", numerator=1, as_of=at)
    initial_count, initial_denominator, initial_rate = _controlled_rate(store, source, metric)
    assert initial_rate < threshold
    objection = DesignObjection(
        case_id=exact.case_id,
        reviewer_id=trust.reviewer_id,
        submitted_at=at,
        search_ref=search_ref,
        candidate_id=original_choice,
        joint_result_ref=trial.joint_result_ref,
        constraint_id=constraint.constraint_id,
        observation_ref=observed,
        followup_quote_usd=Decimal("12.00"),
    )
    request = DesignFeedbackRequest(
        objection_ref=_signed(store, objection, key),
        preferred_candidate_id=original_choice,
        as_of=at,
        followup_budget_usd=Decimal("15.00"),
    )
    legacy_record = _PortfolioRecord(
        request=search.request,
        run=search.run,
        rule_version="policyos.runtime.design_search_portfolio.v1",
    )
    legacy_search_ref = _put(store, legacy_record, _portfolio_inputs(legacy_record))
    legacy_search = read_design_search_portfolio(store, legacy_search_ref, trust=case.trust)
    legacy_objection = objection.model_copy(update={"search_ref": legacy_search_ref})
    legacy_request = request.model_copy(
        update={"objection_ref": _signed(store, legacy_objection, key)}
    )
    with pytest.raises(ValueError, match="design_search_historical_portfolio_requires_reissue"):
        _feedback_basis(
            store,
            legacy_request,
            legacy_objection,
            trust,
            verified_search=legacy_search,
        )
    with pytest.raises(ValueError, match="design_feedback_objection_signature_unverified"):
        execute_design_feedback(
            store,
            request,
            trust=trust.model_copy(
                update={"reviewer_public_key_pem": KeyPair.generate().public_pem().decode()}
            ),
        )
    request_path = tmp_path / "feedback-request.json"
    request_path.write_text(request.model_dump_json(), encoding="utf-8")
    produced = _run_cli(store, trust_path, "--request", request_path)
    (tmp_path / "feedback-producer.json").write_text(
        produced.model_dump_json(indent=2), encoding="utf-8"
    )
    locator = tmp_path / "feedback-ref.json"
    locator.write_text(produced.feedback_ref.model_dump_json(), encoding="utf-8")
    fresh = _run_cli(store, trust_path, "--read", locator)
    assert fresh == produced
    assert fresh.review.status == "counterexample"
    feedback_manifest = store.get_manifest(fresh.feedback_ref)
    assert feedback_manifest.producer == ProducerInfo(
        component="polisyos.runtime.quality.design_feedback", version="1.1"
    )
    legacy_feedback_ref = store.put_json(
        load_core_json_artifact(store, fresh.feedback_ref),
        PutOptions(
            kind=fresh.feedback_ref.kind,
            media_type=fresh.feedback_ref.media_type,
            schema=feedback_manifest.artifact_schema,
            producer=ProducerInfo(
                component="polisyos.runtime.quality.design_feedback", version="1.0"
            ),
            inputs=list(feedback_manifest.inputs),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    legacy_replay = read_design_feedback(store, legacy_feedback_ref, trust=trust)
    assert legacy_replay.review == fresh.review
    assert (fresh.review.observed_count, fresh.review.denominator) == (
        initial_count,
        initial_denominator,
    )
    assert fresh.review.bound is not None
    assert (fresh.review.bound.measured, fresh.review.bound.threshold) == (
        initial_rate,
        threshold,
    )
    assert fresh.n7_disposition == "rerun_selection"
    assert fresh.n7_plan.acquisition_records[0].recommended_strategy == "rerun"
    assert str(fresh.routing_ref.artifact_id) in (
        fresh.n7_plan.acquisition_records[0].scenario_requirement_refs
    )
    assert fresh.n7_routing.scope == fresh.scope and fresh.n7_routing.review == fresh.review
    assert fresh.n7_routing.followup_quote_usd == Decimal("12.00")
    assert fresh.n7_routing.followup_budget_usd == Decimal("15.00")
    assert fresh.n7_routing.followup_review_permitted
    assert not fresh.n7_routing.external_spend_permitted
    assert fresh.before_choice_id == original_choice
    expected_frontier = _oracle(search, frozenset({original_choice}))
    expected_choice = expected_frontier[0] if len(expected_frontier) == 1 else None
    assert fresh.revised_frontier_ids == expected_frontier
    assert fresh.revised_choice_id == expected_choice
    assert original_choice not in fresh.revised_frontier_ids and fresh.revised_frontier_ids
    assert fresh.next_step == "review_frontier"
    assert fresh.followup_status == "review_within_budget" and fresh.spend_usd == 0
    assert fresh.original_joint_trial_budget == search.request.budget.joint_trials
    assert fresh.original_search_work_budget == search.request.budget.work_units
    assert fresh.unchanged_joint_results == {
        row.candidate_id: row.joint_result_ref
        for row in search.trials
        if row.candidate_id != original_choice and row.joint_result_ref is not None
    }
    (tmp_path / "feedback-reader.json").write_text(
        fresh.model_dump_json(indent=2), encoding="utf-8"
    )

    def update(
        name: str,
        *,
        old: DesignFeedbackRead | None,
        revision_day: int = 2,
        **changes: object,
    ) -> DesignFeedbackRead:
        changed_at = at + timedelta(days=revision_day)
        updated = DesignObjection.model_validate(
            {
                **objection.model_dump(),
                "submitted_at": changed_at,
                **changes,
            }
        )
        reaction = request.model_copy(
            update={
                "objection_ref": _signed(store, updated, key),
                "as_of": changed_at,
                "previous_feedback_ref": old.feedback_ref if old is not None else None,
            }
        )
        ref = execute_design_feedback(store, reaction, trust=trust)
        result_path = tmp_path / f"{name}-ref.json"
        result_path.write_text(ref.model_dump_json(), encoding="utf-8")
        if name in {"reprint", "scope", "corrected"}:
            read = _run_cli(store, trust_path, "--read", result_path)
        else:
            read = read_design_feedback(FileSystemCAS(store.root), ref, trust=trust)
        (tmp_path / f"{name}-reader.json").write_text(
            read.model_dump_json(indent=2), encoding="utf-8"
        )
        return read

    copied, _ = observe(tag="reprint", numerator=4, as_of=at, source_parent=source)
    repeat = update("reprint", old=fresh, observation_ref=copied)
    assert repeat.review.status == "dependent_repeat"
    assert repeat.excluded_by_objections == fresh.excluded_by_objections
    assert repeat.revised_frontier_ids == fresh.revised_frontier_ids
    assert repeat.n7_disposition == "preserve_selection"
    assert repeat.followup_question == fresh.followup_question
    assert repeat.followup_quote_usd == fresh.followup_quote_usd
    held = update("budget", old=fresh, observation_ref=copied, followup_quote_usd=Decimal(20))
    assert held.followup_status == "held_for_budget" and held.next_step == "review_budget"
    assert held.followup_budget_usd == fresh.followup_budget_usd and held.spend_usd == 0
    assert not held.n7_routing.followup_review_permitted
    different, _ = observe(tag="other-scope", numerator=1, as_of=at, shift_end=True)
    wrong_scope = update("scope", old=None, observation_ref=different)
    assert wrong_scope.review.status == "outside_scope"
    assert wrong_scope.revised_frontier_ids == search.frontier_ids
    assert wrong_scope.revised_choice_id == original_choice
    assert wrong_scope.unchanged_joint_results == fresh.unchanged_joint_results
    assert wrong_scope.followup_question == fresh.followup_question
    assert wrong_scope.followup_quote_usd == fresh.followup_quote_usd
    other_trial_ref = next(
        row.joint_result_ref
        for row in search.trials
        if (
            row.candidate_id != original_choice
            and row.status == "feasible"
            and row.joint_result_ref is not None
        )
    )
    assert other_trial_ref is not None
    other_trial, _ = observe(trial_ref=other_trial_ref, tag="other-trial", numerator=1, as_of=at)
    wrong_trial = update("trial", old=None, observation_ref=other_trial)
    assert wrong_trial.review.status == "outside_scope"
    assert wrong_trial.review.reason == "observation_trial_scope_mismatch"
    assert wrong_trial.revised_choice_id == original_choice
    original_measurement = read_windowed_rate(store, observed)
    newer_cutoff = materialize_windowed_rate(
        store,
        original_measurement.selection.model_copy(update={"as_of": at + timedelta(days=1)}),
    )
    falsely_corrected = update(
        "correction-unbound",
        old=fresh,
        observation_ref=newer_cutoff,
        corrects_objection_ref=request.objection_ref,
    )
    assert falsely_corrected.review.status == "correction_unbound"
    assert falsely_corrected.review.source_available_at == fresh.review.source_available_at
    assert falsely_corrected.review.observation_as_of > fresh.review.observation_as_of
    assert falsely_corrected.revised_frontier_ids == fresh.revised_frontier_ids
    newer, corrected_source = observe(
        tag="first",
        numerator=4,
        as_of=at + timedelta(days=1),
        source_parent=source,
    )
    final_count, final_denominator, final_rate = _controlled_rate(store, corrected_source, metric)
    assert final_rate >= threshold
    corrected = update(
        "corrected",
        old=fresh,
        observation_ref=newer,
        corrects_objection_ref=request.objection_ref,
    )
    assert corrected.review.status == "corrected_observation"
    assert corrected.revised_frontier_ids == search.frontier_ids
    assert corrected.revised_choice_id == original_choice
    assert corrected.excluded_by_objections == {}
    assert corrected.review.bound is not None and corrected.review.bound.measured == final_rate
    copied_bad, _ = observe(tag="copy-of-older-report", numerator=1, as_of=at, source_parent=source)
    repeated_fault = update(
        "repeated-fault", old=corrected, revision_day=3, observation_ref=copied_bad
    )
    assert repeated_fault.review.status == "dependent_repeat"
    assert repeated_fault.revised_choice_id == original_choice
    assert repeated_fault.excluded_by_objections == {}
    assert read_design_feedback(FileSystemCAS(store.root), fresh.feedback_ref, trust=trust) == fresh
    assert read_design_search_portfolio(
        FileSystemCAS(store.root), search_ref, trust=case.trust
    ) == (search)

    stored = load_core_json_artifact(store, fresh.feedback_ref)
    manifest = store.get_manifest(fresh.feedback_ref)
    inputs = list(manifest.inputs)
    forged = store.put_json(
        stored,
        PutOptions(
            kind=fresh.feedback_ref.kind,
            media_type=fresh.feedback_ref.media_type,
            schema=manifest.artifact_schema,
            producer=manifest.producer,
            inputs=[edge for edge in inputs if edge.role != "n7_reaction_plan"],
        ),
        return_selected_profile=True,
    )
    with pytest.raises(ValueError, match="design_feedback_manifest_inputs_changed"):
        read_design_feedback(store, forged, trust=trust)

    plan = load_core_json_artifact(store, fresh.plan_ref)
    plan["acquisition_records"][0]["recommended_strategy"] = "accepted_deficit"
    plan_manifest = store.get_manifest(fresh.plan_ref)
    mutated_plan = store.put_json(
        plan,
        PutOptions(
            kind=fresh.plan_ref.kind,
            media_type=fresh.plan_ref.media_type,
            schema=plan_manifest.artifact_schema,
            inputs=list(plan_manifest.inputs),
        ),
        canon_spec=CanonSpec(forbid_floats=False, exclude_none=False),
        return_selected_profile=True,
    )
    forged = store.put_json(
        {**stored, "plan_ref": mutated_plan.model_dump(mode="json")},
        PutOptions(
            kind=fresh.feedback_ref.kind,
            media_type=fresh.feedback_ref.media_type,
            schema=manifest.artifact_schema,
            producer=manifest.producer,
            inputs=[
                input_ref_from_artifact_ref(mutated_plan, role=edge.role)
                if edge.role == "n7_reaction_plan"
                else edge
                for edge in inputs
            ],
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    with pytest.raises(ValueError, match="design_feedback_n7_plan_replay_mismatch"):
        read_design_feedback(store, forged, trust=trust)
    (tmp_path / "independent-oracle.json").write_text(
        dumps(
            {
                "candidate_ids": case.ids,
                "before_frontier_ids": _oracle(search),
                "before_choice_id": original_choice,
                "bounded_candidate_id": original_choice,
                "threshold": str(threshold),
                "counterexample": [initial_count, initial_denominator, str(initial_rate)],
                "corrected_observation": [final_count, final_denominator, str(final_rate)],
                "revised_frontier_ids": expected_frontier,
                "revised_choice_id": expected_choice,
                "corrected_frontier_ids": _oracle(search),
                "changed_next_step": fresh.next_step,
                "retained_trial_count": len(fresh.unchanged_joint_results),
            },
            indent=2,
        ),
        encoding="utf-8",
    )
