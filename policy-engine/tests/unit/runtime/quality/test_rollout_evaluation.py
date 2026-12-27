"""Exercise study and delivery decisions from one signed local trajectory."""

from __future__ import annotations

import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts import (
    ArtifactRef,
    Ed25519Signer,
    KeyPair,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    load_core_json_artifact,
)
from polisyos.runtime.quality.legal_action_applicability import LegalActionTarget
from polisyos.runtime.quality.policy_delivery_incidence import (
    DeliveryCapacityBucket,
    OperatorCapacityPool,
    PolicyDeliveryCapacity,
    persist_policy_delivery_capacity,
)
from polisyos.runtime.quality.policy_trajectory import (
    PolicyTrajectoryRequest,
    PolicyTrajectoryTrust,
    execute_policy_trajectory,
    persist_trajectory_history,
    read_policy_trajectory,
)
from polisyos.runtime.quality.rollout_evaluation import (
    _LEGACY_PRODUCER,
    _LEGACY_SCHEMA,
    RolloutEvaluationProfile,
    RolloutEvaluationRead,
    RolloutEvaluationRequest,
    RolloutEvaluationTrust,
    RolloutRivalPrediction,
    _inputs,
    _LegacyReceipt,
    _project,
    execute_rollout_evaluation,
    read_rollout_evaluation,
)
from polisyos.runtime.quality.temporal_policy_baseline import (
    execute_temporal_policy_baseline,
    read_temporal_policy_baseline,
)
from tests._helpers.candidate_mechanism_registry import _produce_baseline
from tests._helpers.legal_action_applicability import (
    LEGAL_SCOPE,
    build_legal_action_fixture,
)
from tests.unit.runtime.quality.test_policy_trajectory import (
    _compile_rollout,
    _controlled_history,
)

if TYPE_CHECKING:
    from pathlib import Path

    from polisyos.core.artifacts import FileSystemCAS


_START = date(2026, 1, 31)
_END = _START + timedelta(days=365)
_AS_OF = datetime(2026, 1, 31, 8, tzinfo=UTC)


def _profile() -> RolloutEvaluationProfile:
    return RolloutEvaluationProfile(
        policy_owner="controlled-local-policy-owner",
        evaluation_owner="controlled-local-evaluator",
        outcome_id="timely_access_score",
        outcome_unit="score_point",
        target_group="priority",
        comparison_group="standard",
        observation_on=_START,
        decision_by=date(2026, 2, 3),
        report_lag_days=2,
        delay_cost_minor_per_person_day=100,
        assumed_effect_per_served=Decimal("1.0"),
        outcome_standard_deviation=Decimal("0.5"),
        decision_relevant_effect=Decimal("1.0"),
        intergroup_spillover_fraction=Decimal("0"),
        exchangeability="declared_local",
        evaluation_required_before_expansion=True,
        rivals=(
            RolloutRivalPrediction(
                id="shared-trend",
                before_treated=Decimal(10),
                before_comparison=Decimal(10),
                after_treated=Decimal(10),
                after_comparison=Decimal(10),
            ),
            RolloutRivalPrediction(
                id="service-effect",
                before_treated=Decimal(10),
                before_comparison=Decimal(10),
                after_treated=Decimal(12),
                after_comparison=Decimal(10),
            ),
        ),
    )


def _basis(
    tmp_path: Path,
    *,
    store: FileSystemCAS | None = None,
    four_week: bool = False,
    missing_week: bool = False,
    legacy: bool = False,
) -> tuple[FileSystemCAS, ArtifactRef, RolloutEvaluationTrust]:
    store, initial_ref, incumbent_trust = _produce_baseline(
        tmp_path, (8.0, 16.0), "counter", store=store
    )
    initial = read_temporal_policy_baseline(store, initial_ref, trust=incumbent_trust)
    baseline_ref = execute_temporal_policy_baseline(
        store,
        initial.request.model_copy(update={"until_on": _END}),
        trust=incumbent_trust,
    )
    baseline = read_temporal_policy_baseline(store, baseline_ref, trust=incumbent_trust)
    mass, _ = _compile_rollout(
        store,
        baseline,
        "simultaneous",
        second_start=0,
        last_channel="counter",
        second_channel="remote" if four_week else "counter",
    )
    staged, staged_source = _compile_rollout(
        store,
        baseline,
        "second_week" if four_week else "staged",
        second_start=7 if four_week else 1,
        last_channel="counter",
        second_channel="remote" if four_week else "counter",
    )
    adapted, _ = _compile_rollout(
        store,
        baseline,
        "adapted",
        second_start=7 if four_week else 1,
        last_channel="remote",
    )
    stopped, _ = _compile_rollout(
        store,
        baseline,
        "stop_after_pilot",
        second_start=1,
        last_channel="counter",
        stop_after_pilot=True,
    )
    history = _controlled_history(store, baseline, baseline_ref)
    if four_week:
        last = _START + timedelta(days=27)
        capacity_ref = persist_policy_delivery_capacity(
            store,
            PolicyDeliveryCapacity(
                case_id=history.case_id,
                district=history.scope.district,
                revision=(
                    "portfolio-consumer-four-week-missing-week"
                    if missing_week
                    else "portfolio-consumer-four-week-capacity"
                ),
                buckets=tuple(
                    DeliveryCapacityBucket(
                        start_on=_START + timedelta(days=day),
                        until_on=_START + timedelta(days=day + 1),
                        channel=channel,
                        slots={0: 5 if legacy else 14, 7: 6, 14: 7, 21: 14}.get(day, 0),
                        operator_minutes_per_delivery=60,
                        operator_pool_id="district-operators",
                        operator_allocation_priority=(0 if channel == "counter" else 1),
                    )
                    for day in range(28)
                    for channel in ("counter", "remote")
                    if not (missing_week and 7 <= day < 14)
                ),
                operator_pools=tuple(
                    OperatorCapacityPool(
                        pool_id="district-operators",
                        start_on=_START + timedelta(days=day),
                        until_on=_START + timedelta(days=day + 1),
                        available_minutes={0: 600, 7: 360, 14: 420, 21: 840}.get(day, 0),
                    )
                    for day in range(28)
                    if not (missing_week and 7 <= day < 14)
                ),
            ),
        )
        if legacy:
            # A real v1 history has channel slots only. The missing week
            # remains absent and the initial counter cannot serve all requests.
            raw = load_core_json_artifact(store, capacity_ref)
            raw.pop("operator_pools")
            for bucket in raw["buckets"]:
                for key in (
                    "available_operator_minutes",
                    "operator_pool_id",
                    "operator_allocation_priority",
                ):
                    bucket.pop(key, None)
            assert [row["slots"] for row in raw["buckets"][:2]] == [5, 5]
            kind = "runtime.quality.policy_delivery_capacity"
            capacity_ref = store.put_json(
                raw,
                PutOptions(
                    kind=kind,
                    media_type="application/json",
                    schema=SchemaInfo(name=f"polisyos.{kind}", version="1.0"),
                    producer=ProducerInfo(
                        component="polisyos.runtime.quality.policy_delivery_incidence",
                        version="policy-delivery-incidence.v1",
                    ),
                    inputs=[],
                ),
                return_selected_profile=True,
            )
        history = history.model_copy(
            update={
                "capacity_ref": capacity_ref,
                "until_on": last + timedelta(days=1),
                "complete_through": last,
                "maximum_wait_days": 2,
                "commitments": (),
                "cohorts": tuple(
                    row.model_copy(
                        update={
                            "first_ready_on": (
                                _START + timedelta(days=14) if row.id == "c" else _START
                            ),
                            "due_on": last,
                        }
                    )
                    for row in history.cohorts
                ),
            }
        )
    observer = KeyPair.generate()
    history_ref = persist_trajectory_history(store, history)
    store.sign_artifact(
        history_ref,
        Ed25519Signer(observer.private_key),
        signer_identity="controlled-local-duty-observer",
    )
    legal = build_legal_action_fixture(
        store,
        targets=(
            LegalActionTarget(
                step_id="c",
                policy_ref=staged_source,
                requirement_id="notice_rule",
                scope=LEGAL_SCOPE,
            ),
        ),
        as_of=date(2026, 2, 2),
        known_at=datetime(2026, 2, 1, 12, tzinfo=UTC),
        tmp_path=tmp_path / "legal-sources",
    )
    trust = PolicyTrajectoryTrust(
        incumbent=incumbent_trust,
        legal=legal.trust,
        history_owner="controlled-local-duty-observer",
        history_key_pem=observer.public_pem().decode(),
    )
    if legacy:
        from tests.unit.runtime.quality.test_policy_trajectory import _persist_v1_trajectory_fixture

        trajectory_ref, trust = _persist_v1_trajectory_fixture(
            store,
            history,
            (mass, staged, adapted, stopped),
            initial_id="simultaneous",
            observer=observer,
            trust=trust,
            as_of=_AS_OF,
        )
        return store, trajectory_ref, RolloutEvaluationTrust(trajectory=trust)
    trajectory_ref = execute_policy_trajectory(
        store,
        PolicyTrajectoryRequest(
            history_ref=history_ref,
            as_of=_AS_OF,
            alternatives=(mass, staged, adapted, stopped),
            initial_id="simultaneous" if four_week else "staged",
            required_delivery_capacities=(
                ("service_slot", "operator_minute") if four_week else ("service_slot",)
            ),
        ),
        trust=trust,
    )
    assert staged_source.kind
    return store, trajectory_ref, RolloutEvaluationTrust(trajectory=trust)


def _cli(
    root: Path,
    store: FileSystemCAS,
    trust: RolloutEvaluationTrust,
    payload: RolloutEvaluationRequest | ArtifactRef,
    name: str,
) -> RolloutEvaluationRead:
    mode = "request" if isinstance(payload, RolloutEvaluationRequest) else "read"
    source = root / f"{name}.{mode}.json"
    source.write_text(payload.model_dump_json(indent=2) + "\n", encoding="utf-8")
    trust_path = root / "rollout-trust.json"
    trust_path.write_text(trust.model_dump_json(indent=2) + "\n", encoding="utf-8")
    process = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "tools.ops_runners.runtime_cli",
            "scientist",
            "compare-policy-rollouts",
            "--cas-root",
            str(store.root),
            "--trust",
            str(trust_path),
            "--" + mode,
            str(source),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    (root / f"{name}.stderr.txt").write_text(process.stderr, encoding="utf-8")
    assert process.returncode == 0, process.stderr
    (root / f"{name}.output.json").write_text(process.stdout, encoding="utf-8")
    return RolloutEvaluationRead.model_validate_json(process.stdout)


def test_rollout_cost_power_and_revision_follow_selected_sources(tmp_path: Path) -> None:
    """Read real versions; a contaminated control changes the decision without erasing history."""
    store, trajectory_ref, trust = _basis(tmp_path)
    request = RolloutEvaluationRequest(
        trajectory_ref=trajectory_ref, as_of=_AS_OF, profile=_profile()
    )
    first = _cli(tmp_path, store, trust, request, "opening")
    assert first.selected_strategy_id == "staged"
    assert first.trajectory_selected_strategy_id == "staged"
    assert "minimum_cost_with_declared_delay_loss" in first.selection_criteria
    assert any(
        "simultaneous:delivery:waiting_or_access_limit_exceeded" in item
        for item in first.selection_exclusions
    )
    assert first.selected_program_ref == first.selected_arm.program_ref
    assert first.incumbent_ref is not None
    assert first.incumbent_periods
    assert first.incumbent_enacted_cost is not None
    assert first.operating_window_until == _END
    assert first.capacity_ref
    assert first.first_start_on == _START
    assert first.study.identifiability_status == "conditional"
    assert first.study.treated_n == 8
    assert first.study.comparison_n == 6
    assert first.study.eligible_total_n == 14
    assert first.study.required_n_per_arm == 4
    assert first.study.minimum_detectable_effect is not None
    assert Decimal("0.75") < first.study.minimum_detectable_effect < Decimal("0.77")
    assert first.study.rivals_match_pre_period and first.study.rival_discriminating
    assert first.study.expected_result_on == date(2026, 2, 2)
    assert first.study.days_until_useful_result == 2
    assert first.selected_arm.waiting_person_days == 6
    assert first.selected_arm.delay_cost_minor == 600
    assert first.selected_arm.commitment_cost_minor == 1700
    assert first.selected_arm.cost_with_delay_minor == 2300
    assert first.selected_arm.delivered_people == 21
    assert first.selected_arm.assumed_incremental_effect == 21
    assert first.arms[0].strategy_id == "simultaneous"
    assert first.arms[0].route_status == "infeasible"
    assert first.arms[0].study.identifiability_status == "unavailable"
    assert first.arms[0].study.comparison_n == 4
    assert first.arms[-1].strategy_id == "observe_no_change"
    assert first.arms[-1].program_ref is None
    assert first.arms[-1].waiting_person_days == 14 * 365 + 7 * 363
    assert first.arms[-1].study.identifiability_status == "unavailable"
    assert "empirical_causal_effect" in first.authority_boundary.may_not_use_for

    contaminated = request.model_copy(
        update={
            "as_of": _AS_OF + timedelta(hours=1),
            "previous_ref": first.result_ref,
            "profile": request.profile.model_copy(
                update={"intergroup_spillover_fraction": Decimal("0.25")}
            ),
        }
    )
    second = _cli(tmp_path, store, trust, contaminated, "spillover")
    assert second.selected_strategy_id == "observe_no_change"
    assert second.selected_program_ref is None
    assert second.study.identifiability_status == "unavailable"
    assert "comparison_contaminated_by_spillover" in second.arms[1].study.reasons
    assert second.previous is not None
    assert second.previous.previous_ref == first.result_ref
    assert second.previous.previous_strategy_id == "staged"
    assert second.previous.previous_cost_with_delay_minor == 2300
    assert second.previous.change_reasons == ("spillover_assumption_changed",)
    assert _cli(tmp_path, store, trust, first.result_ref, "fresh-opening") == first
    assert _cli(tmp_path, store, trust, second.result_ref, "fresh-spillover") == second

    unresolved_counterfactual = request.model_copy(
        update={
            "as_of": _AS_OF + timedelta(hours=2),
            "previous_ref": second.result_ref,
            "profile": request.profile.model_copy(update={"exchangeability": "not_established"}),
        }
    )
    unresolved = _cli(
        tmp_path, store, trust, unresolved_counterfactual, "unresolved-counterfactual"
    )
    assert unresolved.selected_strategy_id == "observe_no_change"
    assert unresolved.study.identifiability_status == "unavailable"
    assert "exchangeability_not_established" in unresolved.study.reasons
    assert "empirical_causal_effect" in unresolved.authority_boundary.may_not_use_for

    shifted_window = request.model_copy(
        update={
            "as_of": _AS_OF + timedelta(hours=3),
            "previous_ref": first.result_ref,
            "profile": request.profile.model_copy(update={"observation_on": date(2026, 2, 1)}),
        }
    )
    late = read_rollout_evaluation(
        store, execute_rollout_evaluation(store, shifted_window, trust=trust), trust=trust
    )
    assert late.selected_strategy_id == "observe_no_change"
    assert late.arms[1].study.comparison_n == 0
    assert "comparison_exposed_or_missing" in late.arms[1].study.reasons
    assert late.arms[1].study.eligible_total_n == 14
    assert late.previous is not None
    assert late.previous.change_reasons == ("observation_calendar_changed",)

    fake_llm = request.model_dump(mode="python")
    fake_llm["llm_claim"] = "Confident causal effect despite no comparison"
    with pytest.raises(ValueError, match="extra_forbidden"):
        RolloutEvaluationRequest.model_validate(fake_llm)

    manifest = store.get_manifest(first.result_ref)
    rebased = store.put_json(
        load_core_json_artifact(store, first.result_ref),
        PutOptions(
            kind=first.result_ref.kind,
            media_type=first.result_ref.media_type,
            producer=manifest.producer,
            schema=manifest.artifact_schema,
            inputs=[],
        ),
        return_selected_profile=True,
    )
    assert rebased.artifact_id == first.result_ref.artifact_id
    with pytest.raises(ValueError, match="rollout_receipt_selected_lineage_mismatch"):
        read_rollout_evaluation(store, rebased, trust=trust)


def test_rollout_consumer_uses_day_eight_capacity_and_withholds_missing_week(
    tmp_path: Path,
) -> None:
    """The downstream choice follows the dated queue and preserves its source candidate."""
    store, trajectory_ref, trust = _basis(tmp_path / "complete", four_week=True)
    request = RolloutEvaluationRequest(
        trajectory_ref=trajectory_ref,
        as_of=_AS_OF,
        profile=_profile(),
    )
    tied = read_rollout_evaluation(
        store,
        execute_rollout_evaluation(store, request, trust=trust),
        trust=trust,
    )
    assert tied.source_rule_version == "rollout-evaluation.v2"
    assert tied.equal_cost_strategy_ids == ("adapted", "second_week")
    assert tied.selected_strategy_id == "observe_no_change"
    assert tied.selected_program_ref is None
    assert "equal_cost_programs_require_selection_basis" in tied.selection_criteria
    trajectory = read_policy_trajectory(store, trajectory_ref, trust=trust.trajectory)
    with pytest.raises(ValueError, match="rollout_v1_trajectory_version_not_admitted"):
        _project(store, request, trust, None, preserve_v1_source_selection=True)

    # Relabel the first tied option so that the lexical winner would flip.
    # Nothing material changed and neither spelling supplies a preference.
    reordered = tuple(
        row.model_copy(update={"id": "zz_adapted"}) if row.id == "adapted" else row
        for row in reversed(trajectory.request.alternatives)
    )
    for source_choice in ("simultaneous", "second_week"):
        revised_trajectory = trajectory.request.model_copy(
            update={"alternatives": reordered, "initial_id": source_choice}
        )
        revised_ref = execute_policy_trajectory(store, revised_trajectory, trust=trust.trajectory)
        revised_request = request.model_copy(update={"trajectory_ref": revised_ref})
        revised = read_rollout_evaluation(
            store,
            execute_rollout_evaluation(store, revised_request, trust=trust),
            trust=trust,
        )
        assert revised.equal_cost_strategy_ids == ("second_week", "zz_adapted")
        if source_choice == "simultaneous":
            assert revised.selected_strategy_id == "observe_no_change"
            assert revised.selected_program_ref is None
            assert revised.selection_criteria == tied.selection_criteria
        else:
            assert revised.selected_strategy_id == source_choice
            assert revised.selected_program_ref is not None
            assert "trajectory_choice_breaks_equal_cost_ties" in revised.selection_criteria

    conflicting = tuple(
        row.model_copy(update={"id": "observe_no_change"}) if row.id == "adapted" else row
        for row in trajectory.request.alternatives
    )
    conflicting_ref = execute_policy_trajectory(
        store,
        trajectory.request.model_copy(update={"alternatives": conflicting}),
        trust=trust.trajectory,
    )
    with pytest.raises(ValueError, match="rollout_no_change_strategy_identity_conflict"):
        execute_rollout_evaluation(
            store, request.model_copy(update={"trajectory_ref": conflicting_ref}), trust=trust
        )

    # Re-run the declared two-channel comparison with just one qualified
    # second-week program. The independent equal-cost case above remains open.
    alternatives = tuple(
        option for option in trajectory.request.alternatives if option.id != "adapted"
    )
    distinct_ref = execute_policy_trajectory(
        store,
        trajectory.request.model_copy(update={"alternatives": alternatives}),
        trust=trust.trajectory,
    )
    distinct = request.model_copy(update={"trajectory_ref": distinct_ref})
    complete = read_rollout_evaluation(
        store, execute_rollout_evaluation(store, distinct, trust=trust), trust=trust
    )
    assert complete.equal_cost_strategy_ids == ()
    trajectory = read_policy_trajectory(store, distinct_ref, trust=trust.trajectory)
    simultaneous_plan = next(row for row in trajectory.plans if row.strategy_id == "simultaneous")
    assert simultaneous_plan.calendar[0].operator_pool_usage[0].available_minutes == 600
    assert simultaneous_plan.calendar[0].operator_pool_usage[0].used_minutes == 600
    assert simultaneous_plan.calendar[0].operator_pool_usage[0].queued_people == 4
    assert simultaneous_plan.calendar[7].operator_pool_usage[0].used_minutes == 240
    complete_arms = {row.strategy_id: row for row in complete.arms}
    assert complete.trajectory_selected_strategy_id == "simultaneous"
    assert complete.selected_strategy_id == "second_week"
    assert complete.selected_program_ref == complete_arms["second_week"].program_ref
    assert complete_arms["simultaneous"].route_status == "infeasible"
    assert complete_arms["simultaneous"].waiting_person_days == 28
    assert complete_arms["second_week"].route_status == "feasible"
    # Six people were ready on day one. They wait seven days for the
    # scheduled release, then no additional days in the operational queue.
    assert complete_arms["second_week"].waiting_person_days == 6 * 7
    second_plan = next(row for row in trajectory.plans if row.strategy_id == "second_week")
    assert (
        sum(
            event.queue_wait_days * event.people
            for day in second_plan.calendar
            for event in day.delivery
        )
        == 0
    )
    assert complete_arms["second_week"].delay_cost_minor == 4200
    assert "minimum_cost_with_declared_delay_loss" in complete.selection_criteria
    assert any(
        "simultaneous:delivery:waiting_or_access_limit_exceeded" in item
        for item in complete.selection_exclusions
    )

    incomplete_store, incomplete_ref, incomplete_trust = _basis(
        tmp_path / "missing-week", four_week=True, missing_week=True
    )
    incomplete_request = RolloutEvaluationRequest(
        trajectory_ref=incomplete_ref,
        as_of=_AS_OF,
        profile=_profile().model_copy(update={"evaluation_required_before_expansion": False}),
    )
    incomplete = read_rollout_evaluation(
        incomplete_store,
        execute_rollout_evaluation(incomplete_store, incomplete_request, trust=incomplete_trust),
        trust=incomplete_trust,
    )
    incomplete_arms = {row.strategy_id: row for row in incomplete.arms}
    assert incomplete.trajectory_selected_strategy_id == "simultaneous"
    assert incomplete.selected_strategy_id == "observe_no_change"
    assert incomplete.selected_program_ref is None
    assert incomplete_arms["second_week"].route_status == "conditional"
    assert "delivery_bucket_unestablished" in incomplete_arms["second_week"].limitations
    assert any(
        "second_week:delivery:delivery_bucket_unestablished" in item
        for item in incomplete.selection_exclusions
    )


def test_v1_rollout_readout_names_preserved_infeasible_source_selection(
    tmp_path: Path,
) -> None:
    """A v1 source choice remains visible with a truthful legacy criterion."""
    store, trajectory_ref, trust = _basis(
        tmp_path / "v1", four_week=True, missing_week=True, legacy=True
    )
    request = RolloutEvaluationRequest(
        trajectory_ref=trajectory_ref,
        as_of=_AS_OF,
        profile=_profile().model_copy(update={"evaluation_required_before_expansion": False}),
    )
    old = read_policy_trajectory(store, trajectory_ref, trust=trust.trajectory)
    assert old.selected_path.calendar[0].new_slots == 10
    assert old.selected_path.calendar[0].waiting_people == 4
    assert "waiting_or_access_limit_exceeded" in old.selected_path.limitations
    projection = _project(store, request, trust, None, preserve_v1_source_selection=True)
    assert projection.selected_strategy_id == "simultaneous"
    legacy_ref = store.put_json(
        _LegacyReceipt(request=request, projection=projection),
        PutOptions(
            kind="runtime.quality.rollout_evaluation",
            media_type="application/json",
            producer=_LEGACY_PRODUCER,
            schema=_LEGACY_SCHEMA,
            inputs=_inputs(request),
        ),
        return_selected_profile=True,
    )
    legacy = read_rollout_evaluation(store, legacy_ref, trust=trust)
    assert legacy.source_rule_version == "rollout-evaluation.v1"
    assert legacy.authority_boundary.rule_version_refs == ["rollout-evaluation.v1"]
    assert legacy.selected_strategy_id == legacy.trajectory_selected_strategy_id == "simultaneous"
    assert legacy.selected_arm.route_status == "infeasible"
    assert legacy.selection_criteria == (
        "v1_legacy_source_choice_preserved_without_feasibility_gate",
    )
    assert "no_program_candidate_has_established_feasible_delivery" not in (
        legacy.selection_criteria
    )
