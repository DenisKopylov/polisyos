"""Verify signed contingent commitments through the selected trajectory producer and reader."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    KeyPair,
    PutOptions,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
)
from polisyos.runtime.quality.policy_delivery_incidence import (
    DeliveryCapacityBucket,
    PolicyDeliveryCapacity,
    persist_policy_delivery_capacity,
    read_policy_delivery_capacity,
)
from polisyos.runtime.quality.policy_trajectory import (
    _PRODUCER,
    _TRAJECTORY_SCHEMA,
    ContingentAssessment,
    ContingentTerms,
    PolicyTrajectoryRequest,
    PolicyTrajectoryTrust,
    TrajectoryCommitment,
    execute_policy_trajectory,
    persist_trajectory_history,
    read_policy_trajectory,
)
from polisyos.runtime.quality.temporal_policy_baseline import (
    execute_temporal_policy_baseline,
    read_temporal_policy_baseline,
)
from tests._helpers.candidate_mechanism_registry import _produce_baseline
from tests._helpers.legal_action_applicability import (
    LEGAL_SCOPE,
    LegalActionTarget,
    build_legal_action_fixture,
)
from tests.unit.runtime.quality.test_policy_trajectory import (
    _END,
    _OBSERVER,
    _REVIEW,
    _START,
    _SWITCH,
    _compile_rollout,
    _controlled_history,
    _sign,
)

_ISSUE_ON = date(2026, 6, 30)
_EVENT_ON = date(2026, 7, 1)
_COVERED_THROUGH = date(2026, 12, 31)
_UNDER_CAP_DUE = date(2026, 12, 31)
_OVER_CAP_DUE = date(2027, 1, 1)
_PENDING_DUE = date(2027, 1, 2)
_NO_TRIGGER_DUE = date(2027, 1, 3)
_PROPOSED_DUE = date(2027, 1, 4)


def test_signed_contingent_commitments_reopen_as_capped_due_date_costs(tmp_path) -> None:
    """Replay settled, pending, no-trigger, and candidate-only issuance outcomes."""
    store, opening_ref, incumbent_trust = _produce_baseline(tmp_path, (8.0, 16.0), "counter")
    initial_baseline = read_temporal_policy_baseline(store, opening_ref, trust=incumbent_trust)
    baseline_ref = execute_temporal_policy_baseline(
        store,
        initial_baseline.request.model_copy(update={"until_on": _END}),
        trust=incumbent_trust,
    )
    baseline = read_temporal_policy_baseline(store, baseline_ref, trust=incumbent_trust)
    staged, staged_source = _compile_rollout(
        store,
        baseline,
        "contingent_staged",
        second_start=1,
        last_channel="counter",
        last_start=2,
    )
    late, _ = _compile_rollout(
        store,
        baseline,
        "contingent_late",
        second_start=1,
        last_channel="remote",
        last_start=(_EVENT_ON - _START).days,
    )

    history = _controlled_history(store, baseline, baseline_ref)
    existing_capacity = read_policy_delivery_capacity(store, history.capacity_ref)
    event_capacity = tuple(
        DeliveryCapacityBucket(
            start_on=_EVENT_ON,
            until_on=_EVENT_ON + timedelta(days=1),
            channel=channel,
            slots=slots,
            incumbent_slots=incumbent,
            operator_minutes_per_delivery=minutes,
            available_operator_minutes=(slots - incumbent) * minutes,
        )
        for channel, slots, incumbent, minutes in (
            ("counter", 12, 2, 15),
            ("remote", 7, 0, 5),
        )
    )
    capacity_ref = persist_policy_delivery_capacity(
        store,
        PolicyDeliveryCapacity(
            case_id=existing_capacity.case_id,
            district=existing_capacity.district,
            revision="contingent-issuance-date",
            buckets=(*existing_capacity.buckets, *event_capacity),
            operator_pools=existing_capacity.operator_pools,
        ),
    )

    verified_trigger = datetime(2026, 7, 3, 12, tzinfo=UTC)
    trigger_received = datetime(2026, 7, 2, 12, tzinfo=UTC)
    no_trigger_received = datetime(2027, 1, 1, 12, tzinfo=UTC)
    no_trigger_verified = datetime(2027, 1, 2, 12, tzinfo=UTC)

    def terms(assessment: ContingentAssessment | None) -> ContingentTerms:
        return ContingentTerms(
            issuer="agency",
            issue_from=date(2026, 1, 1),
            issue_through=_ISSUE_ON,
            covered_through=_COVERED_THROUGH,
            eligible_minor=1000,
            coverage_bps=8000,
            assessment=assessment,
        )

    commitments = (
        TrajectoryCommitment(
            id="under-cap",
            group="resident",
            incurred_on=_ISSUE_ON,
            due_on=_UNDER_CAP_DUE,
            amount_minor=500,
            contingency=terms(
                ContingentAssessment(
                    status="triggered",
                    event_on=_EVENT_ON,
                    loss_minor=401,  # 320.8 minor units must round down once.
                    recovery_minor=0,
                    received_at=trigger_received,
                    verified_at=verified_trigger,
                )
            ),
        ),
        TrajectoryCommitment(
            id="over-cap",
            group="resident",
            incurred_on=_ISSUE_ON,
            due_on=_OVER_CAP_DUE,
            amount_minor=500,
            contingency=terms(
                ContingentAssessment(
                    status="triggered",
                    event_on=_EVENT_ON,
                    loss_minor=750,
                    recovery_minor=50,
                    received_at=trigger_received,
                    verified_at=verified_trigger,
                )
            ),
        ),
        TrajectoryCommitment(
            id="pending",
            group="resident",
            incurred_on=_ISSUE_ON,
            due_on=_PENDING_DUE,
            amount_minor=500,
            contingency=terms(None),
        ),
        TrajectoryCommitment(
            id="no-trigger",
            group="resident",
            incurred_on=_ISSUE_ON,
            due_on=_NO_TRIGGER_DUE,
            amount_minor=500,
            contingency=terms(
                ContingentAssessment(
                    status="no_trigger",
                    event_on=None,
                    received_at=no_trigger_received,
                    verified_at=no_trigger_verified,
                )
            ),
        ),
        TrajectoryCommitment(
            id="candidate-issue-window",
            group="residents",
            release_action="c",
            due_on=_PROPOSED_DUE,
            amount_minor=500,
            contingency=terms(None),
        ),
    )
    history = history.model_copy(
        update={
            "capacity_ref": capacity_ref,
            "available_at": no_trigger_verified + timedelta(hours=1),
            "cohorts": tuple(
                row.model_copy(update={"due_on": _COVERED_THROUGH}) if row.id == "c" else row
                for row in history.cohorts
            ),
            "commitments": commitments,
        }
    )
    assert verified_trigger <= history.available_at
    assert no_trigger_verified <= history.available_at
    assert history.available_at <= datetime(2027, 1, 3, 12, tzinfo=UTC)
    assert history.complete_through >= _COVERED_THROUGH
    signer = KeyPair.generate()
    history_ref = _sign(store, signer, persist_trajectory_history(store, history))
    history_manifest = store.get_manifest(history_ref)
    assert history_manifest.producer.version == "3.0"
    assert history_manifest.artifact_schema.version == "1.1"
    legal_target = LegalActionTarget(
        step_id="c",
        policy_ref=staged_source,
        requirement_id="notice_rule",
        scope=LEGAL_SCOPE,
    )
    legal = build_legal_action_fixture(
        store,
        targets=(legal_target,),
        as_of=_SWITCH,
        known_at=_REVIEW,
        tmp_path=tmp_path / "unused-legal-trust",
    )
    trust = PolicyTrajectoryTrust(
        incumbent=incumbent_trust,
        legal=legal.trust,
        history_owner=_OBSERVER,
        history_key_pem=signer.public_pem().decode(),
    )
    request = PolicyTrajectoryRequest(
        history_ref=history_ref,
        as_of=datetime(2027, 1, 3, 12, tzinfo=UTC),
        alternatives=(staged, late),
        initial_id=staged.id,
    )

    result_ref = execute_policy_trajectory(store, request, trust=trust)
    result = read_policy_trajectory(store, result_ref, trust=trust)
    assert result.rule_version == "policy-trajectory.v3"
    assert result.authority_purpose == "local_candidate_trajectory"
    result_manifest = store.get_manifest(result_ref)
    assert result_manifest.producer.version == "3.0"
    assert result_manifest.artifact_schema.version == "1.2"
    assert read_policy_trajectory(store, result_ref, trust=trust) == result
    assert read_policy_trajectory(FileSystemCAS(store.root), result_ref, trust=trust) == result
    plans = {row.strategy_id: row for row in result.plans}
    staged_plan = plans[staged.id]
    late_plan = plans[late.id]
    staged_readings = {row.commitment_id: row for row in staged_plan.contingent_readings}
    late_readings = {row.commitment_id: row for row in late_plan.contingent_readings}

    assert staged_readings["under-cap"].status == "triggered"
    assert staged_readings["under-cap"].issued_on == _ISSUE_ON
    assert staged_readings["under-cap"].payout_minor == 320
    assert staged_readings["under-cap"].exposure_minor == 0
    assert staged_readings["over-cap"].status == "triggered"
    assert staged_readings["over-cap"].issued_on == _ISSUE_ON
    assert staged_readings["over-cap"].payout_minor == 500
    assert staged_readings["over-cap"].exposure_minor == 0
    assert staged_readings["pending"].status == "pending"
    assert staged_readings["pending"].payout_minor is None
    assert staged_readings["pending"].exposure_minor == 500
    assert (
        staged_readings["under-cap"].payout_minor,
        staged_readings["under-cap"].exposure_minor,
    ) != (
        staged_readings["pending"].payout_minor,
        staged_readings["pending"].exposure_minor,
    )
    assert staged_readings["no-trigger"].status == "no_trigger"
    assert staged_readings["no-trigger"].payout_minor == 0
    assert staged_readings["no-trigger"].exposure_minor == 0
    assert staged_readings["candidate-issue-window"].status == "pending"
    assert staged_readings["candidate-issue-window"].exposure_minor == 500
    assert staged_plan.plan_status == "conditional"

    assert late_readings["candidate-issue-window"].status == "issuance_blocked"
    assert late_readings["candidate-issue-window"].issued_on is None
    assert late_readings["candidate-issue-window"].payout_minor is None
    assert late_readings["candidate-issue-window"].exposure_minor == 0
    assert late_plan.plan_status == "infeasible"
    assert late_plan.incurred_cost_minor == 820
    blocked_due = next(row for row in late_plan.calendar if row.on == _PROPOSED_DUE)
    assert blocked_due.cost_minor == 0
    assert blocked_due.unresolved_cost_ids == ()
    for commitment_id in ("under-cap", "over-cap", "pending", "no-trigger"):
        assert late_readings[commitment_id] == staged_readings[commitment_id]

    staged_calendar = {row.on: row for row in staged_plan.calendar}
    assert staged_calendar[_UNDER_CAP_DUE].cost_minor == 320
    assert staged_calendar[_OVER_CAP_DUE].cost_minor == 500
    assert staged_calendar[_PENDING_DUE].cost_minor == 0
    assert staged_calendar[_NO_TRIGGER_DUE].cost_minor == 0
    assert staged_calendar[_PROPOSED_DUE].cost_minor == 0
    assert staged_calendar[_EVENT_ON].cost_minor == 0
    assert staged_calendar[_ISSUE_ON].cost_minor == 0
    assert staged_calendar[_UNDER_CAP_DUE - timedelta(days=1)].cost_minor == 0

    assert staged_calendar[_PENDING_DUE].unresolved_cost_ids == ("pending",)
    assert staged_calendar[_NO_TRIGGER_DUE].unresolved_cost_ids == ()
    assert staged_calendar[_PROPOSED_DUE].unresolved_cost_ids == ("candidate-issue-window",)
    assert staged_plan.incurred_cost_minor == 820
    assert {row.id for row in staged_plan.open_commitments} == {"pending", "candidate-issue-window"}
    assert {row.id for row in late_plan.open_commitments} == {"pending"}

    # A receipt cannot claim the new figures with the prior rule, nor change only a payout.
    payload = load_core_json_artifact(store, result_ref)

    def rewritten(*, old: bool) -> ArtifactRef:
        return store.put_json(
            payload,
            PutOptions(
                kind=result_ref.kind,
                media_type=result_ref.media_type,
                schema=_TRAJECTORY_SCHEMA if old else result_manifest.artifact_schema,
                producer=_PRODUCER if old else result_manifest.producer,
                inputs=list(result_manifest.inputs),
            ),
            return_selected_profile=True,
        )

    with pytest.raises(ValueError, match="trajectory_receipt_rule_mismatch"):
        read_policy_trajectory(store, rewritten(old=True), trust=trust)
    payload["projection"]["selected_path"]["contingent_readings"][0]["payout_minor"] = 499
    with pytest.raises(ValueError, match="trajectory_projection_semantic_replay_mismatch"):
        read_policy_trajectory(store, rewritten(old=False), trust=trust)

    # Missing origins are not evidence that the issue was deliberately omitted.
    orphan = commitments[-1].model_copy(update={"release_action": "missing"})
    orphaned = history.model_copy(update={"commitments": (orphan,)})
    orphan_ref = _sign(store, signer, persist_trajectory_history(store, orphaned))
    with pytest.raises(ValueError, match="trajectory_commitment_origin_unresolved"):
        execute_policy_trajectory(
            store, request.model_copy(update={"history_ref": orphan_ref}), trust=trust
        )

    for change, reason in (
        ({"available_at": no_trigger_verified - timedelta(seconds=1)}, "assessment_not_available"),
        ({"complete_through": _ISSUE_ON}, "assessment_not_available"),
        (
            {"commitments": (commitments[0].model_copy(update={"incurred_on": _EVENT_ON}),)},
            "issuance_outside_window",
        ),
    ):
        with pytest.raises(ValueError, match=reason):
            persist_trajectory_history(store, history.model_copy(update=change))

    wrong_link = store.put_json(
        history.model_dump(mode="json"),
        PutOptions(
            kind=history_ref.kind,
            media_type=history_ref.media_type,
            schema=history_manifest.artifact_schema,
            producer=history_manifest.producer,
            inputs=[input_ref_from_artifact_ref(history.world_ref, role="world")],
        ),
        return_selected_profile=True,
    )
    wrong_link = _sign(store, signer, wrong_link)
    with pytest.raises(ValueError, match="trajectory_operating_history_not_admitted"):
        execute_policy_trajectory(
            store, request.model_copy(update={"history_ref": wrong_link}), trust=trust
        )
