"""Verify signed contingent commitments affect every rollout arm."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts import (
    Ed25519Signer,
    KeyPair,
    PutOptions,
    load_core_json_artifact,
)
from polisyos.runtime.quality.policy_trajectory import (
    ContingentAssessment,
    ContingentTerms,
    TrajectoryCommitment,
    TrajectoryHistory,
    execute_policy_trajectory,
    persist_trajectory_history,
    read_policy_trajectory,
)
from polisyos.runtime.quality.rollout_evaluation import (
    _PRODUCER,
    _SCHEMA,
    RolloutEvaluationRequest,
    RolloutEvaluationTrust,
    execute_rollout_evaluation,
    read_rollout_evaluation,
)
from tests.unit.runtime.quality.test_rollout_evaluation import _basis, _profile

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactRef, FileSystemCAS

_LATER_AS_OF = datetime(2026, 2, 10, 8, tzinfo=UTC)


def _signed_contingent_trajectory(
    store: FileSystemCAS,
    trajectory_ref: ArtifactRef,
    trust: RolloutEvaluationTrust,
    assessment: ContingentAssessment | None,
    *,
    release_action: str | None = None,
    issue_from_offset: int = 0,
) -> tuple[ArtifactRef, RolloutEvaluationTrust]:
    """Issue a signed recorded commitment and recompute the native trajectory."""
    source = read_policy_trajectory(store, trajectory_ref, trust=trust.trajectory)
    history = TrajectoryHistory.model_validate(
        load_core_json_artifact(store, source.request.history_ref)
    )
    start = history.start_on
    contingent = TrajectoryCommitment(
        id="recorded-guarantee" if release_action is None else "release-guarantee",
        group="resident",
        incurred_on=start if release_action is None else None,
        release_action=release_action,
        due_on=start + timedelta(days=8),
        amount_minor=500,
        contingency=ContingentTerms(
            issuer="controlled-local-guarantor",
            issue_from=start + timedelta(days=issue_from_offset),
            issue_through=start + timedelta(days=issue_from_offset + 1),
            covered_through=start + timedelta(days=7),
            eligible_minor=500,
            coverage_bps=8000,
            assessment=assessment,
        ),
    )
    updated_history = TrajectoryHistory.model_validate(
        history.model_copy(
            update={
                "available_at": _LATER_AS_OF - timedelta(days=1),
                "commitments": (*history.commitments, contingent),
            }
        )
    )
    history_ref = persist_trajectory_history(store, updated_history)
    observer = KeyPair.generate()
    store.sign_artifact(
        history_ref,
        Ed25519Signer(observer.private_key),
        signer_identity=trust.trajectory.history_owner,
    )
    trajectory_trust = trust.trajectory.model_copy(
        update={"history_key_pem": observer.public_pem().decode()}
    )
    updated_ref = execute_policy_trajectory(
        store,
        source.request.model_copy(update={"history_ref": history_ref, "as_of": _LATER_AS_OF}),
        trust=trajectory_trust,
    )
    return updated_ref, trust.model_copy(update={"trajectory": trajectory_trust})


def test_assessed_recorded_contingency_adds_verified_payout_to_every_arm(
    tmp_path: Path,
) -> None:
    """Apply the capped 160 payout to programs and observe_no_change alike."""
    store, source_ref, trust = _basis(tmp_path)
    profile = _profile()
    original = read_rollout_evaluation(
        store,
        execute_rollout_evaluation(
            store,
            RolloutEvaluationRequest(
                trajectory_ref=source_ref,
                as_of=_LATER_AS_OF,
                profile=profile,
            ),
            trust=trust,
        ),
        trust=trust,
    )
    contingent_ref, contingent_trust = _signed_contingent_trajectory(
        store,
        source_ref,
        trust,
        ContingentAssessment(
            status="triggered",
            event_on=date(2026, 2, 1),
            received_at=datetime(2026, 2, 2, 9, tzinfo=UTC),
            verified_at=datetime(2026, 2, 3, 9, tzinfo=UTC),
            loss_minor=250,
            recovery_minor=50,
        ),
    )
    trajectory = read_policy_trajectory(store, contingent_ref, trust=contingent_trust.trajectory)
    assert trajectory.rule_version == "policy-trajectory.v3"
    trajectory_manifest = store.get_manifest(contingent_ref)
    assert trajectory_manifest.producer.version == "3.0"
    assert trajectory_manifest.artifact_schema.version == "1.2"
    selected_history = TrajectoryHistory.model_validate(
        load_core_json_artifact(store, trajectory.request.history_ref)
    )
    recorded = next(row for row in selected_history.commitments if row.id == "recorded-guarantee")
    assert recorded.incurred_on == selected_history.start_on
    assert recorded.release_action is None
    assert all(
        next(
            reading.payout_minor
            for reading in plan.contingent_readings
            if reading.commitment_id == "recorded-guarantee"
        )
        == 160
        for plan in (*trajectory.plans, trajectory.selected_path)
    )

    revised_ref = execute_rollout_evaluation(
        store,
        RolloutEvaluationRequest(
            trajectory_ref=contingent_ref,
            as_of=_LATER_AS_OF,
            profile=profile,
        ),
        trust=contingent_trust,
    )
    revised = read_rollout_evaluation(store, revised_ref, trust=contingent_trust)
    assert revised.source_rule_version == "rollout-evaluation.v3"
    assert revised.contingent_cost_rule == "policy-trajectory.v3"
    revised_manifest = store.get_manifest(revised_ref)
    assert revised_manifest.producer.version == "3.0"
    assert revised_manifest.artifact_schema.version == "1.2"
    before = {arm.strategy_id: arm.commitment_cost_minor for arm in original.arms}
    after = {arm.strategy_id: arm.commitment_cost_minor for arm in revised.arms}
    assert before.keys() == after.keys()
    assert all(after[strategy_id] - amount == 160 for strategy_id, amount in before.items())

    downgraded_ref = store.put_json(
        load_core_json_artifact(store, revised_ref),
        PutOptions(
            kind=revised_manifest.kind,
            media_type=revised_manifest.media_type,
            producer=_PRODUCER,
            schema=_SCHEMA,
            inputs=list(revised_manifest.inputs),
        ),
        return_selected_profile=True,
    )
    with pytest.raises(ValueError, match="rollout_receipt_rule_mismatch"):
        read_rollout_evaluation(store, downgraded_ref, trust=contingent_trust)


@pytest.mark.parametrize(
    ("assessment_status", "expected_reading_status"),
    [("pending", "pending"), ("contested", "contested")],
)
def test_unestablished_contingent_cost_blocks_rollout(
    tmp_path: Path,
    assessment_status: str,
    expected_reading_status: str,
) -> None:
    """Do not compare arms while a recorded payout has no settled amount."""
    store, source_ref, trust = _basis(tmp_path)
    assessment = (
        ContingentAssessment(
            status="contested",
            received_at=datetime(2026, 2, 2, 9, tzinfo=UTC),
            verified_at=datetime(2026, 2, 3, 9, tzinfo=UTC),
        )
        if assessment_status == "contested"
        else None
    )
    contingent_ref, contingent_trust = _signed_contingent_trajectory(
        store, source_ref, trust, assessment
    )
    trajectory = read_policy_trajectory(store, contingent_ref, trust=contingent_trust.trajectory)
    assert all(
        next(
            reading.status
            for reading in plan.contingent_readings
            if reading.commitment_id == "recorded-guarantee"
        )
        == expected_reading_status
        for plan in (*trajectory.plans, trajectory.selected_path)
    )
    with pytest.raises(ValueError, match="rollout_contingent_cost_unestablished"):
        execute_rollout_evaluation(
            store,
            RolloutEvaluationRequest(
                trajectory_ref=contingent_ref,
                as_of=_LATER_AS_OF,
                profile=_profile(),
            ),
            trust=contingent_trust,
        )


def test_blocked_release_contingency_keeps_other_arms_reviewable(tmp_path: Path) -> None:
    """A closed issuance window blocks proposing programs but leaves observation readable."""
    store, source_ref, trust = _basis(tmp_path)
    contingent_ref, contingent_trust = _signed_contingent_trajectory(
        store,
        source_ref,
        trust,
        None,
        release_action="b",
        issue_from_offset=3,
    )
    revised_ref = execute_rollout_evaluation(
        store,
        RolloutEvaluationRequest(
            trajectory_ref=contingent_ref,
            as_of=_LATER_AS_OF,
            profile=_profile(),
        ),
        trust=contingent_trust,
    )
    trajectory = read_policy_trajectory(store, contingent_ref, trust=contingent_trust.trajectory)
    plans = {plan.strategy_id: plan for plan in trajectory.plans}
    for strategy_id in ("simultaneous", "staged", "adapted"):
        assert plans[strategy_id].contingent_readings[0].status == "issuance_blocked"
    assert plans["stop_after_pilot"].contingent_readings[0].status == "not_issued"
    revised = read_rollout_evaluation(store, revised_ref, trust=contingent_trust)
    assert revised.source_rule_version == "rollout-evaluation.v3"
    by_strategy = {arm.strategy_id: arm for arm in revised.arms}
    assert by_strategy["simultaneous"].route_status == "infeasible"
    assert by_strategy["staged"].route_status == "infeasible"
    assert by_strategy["adapted"].route_status == "infeasible"
    assert by_strategy["observe_no_change"].program_ref is None
    assert by_strategy["observe_no_change"].route_status == "conditional"
