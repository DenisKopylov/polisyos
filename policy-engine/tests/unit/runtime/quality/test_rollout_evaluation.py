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
    PutOptions,
    load_core_json_artifact,
)
from polisyos.runtime.quality.legal_action_applicability import LegalActionTarget
from polisyos.runtime.quality.policy_trajectory import (
    PolicyTrajectoryRequest,
    PolicyTrajectoryTrust,
    execute_policy_trajectory,
    persist_trajectory_history,
)
from polisyos.runtime.quality.rollout_evaluation import (
    RolloutEvaluationProfile,
    RolloutEvaluationRead,
    RolloutEvaluationRequest,
    RolloutEvaluationTrust,
    RolloutRivalPrediction,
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
    tmp_path: Path, *, store: FileSystemCAS | None = None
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
        store, baseline, "simultaneous", second_start=0, last_channel="counter"
    )
    staged, staged_source = _compile_rollout(
        store, baseline, "staged", second_start=1, last_channel="counter"
    )
    adapted, _ = _compile_rollout(store, baseline, "adapted", second_start=1, last_channel="remote")
    stopped, _ = _compile_rollout(
        store,
        baseline,
        "stop_after_pilot",
        second_start=1,
        last_channel="counter",
        stop_after_pilot=True,
    )
    history = _controlled_history(store, baseline, baseline_ref)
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
    trajectory_ref = execute_policy_trajectory(
        store,
        PolicyTrajectoryRequest(
            history_ref=history_ref,
            as_of=_AS_OF,
            alternatives=(mass, staged, adapted, stopped),
            initial_id="staged",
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
