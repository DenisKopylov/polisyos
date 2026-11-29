"""Level 6 consumes a protected result and preserves read-only historical payloads."""

from dataclasses import replace
from datetime import UTC, datetime
from threading import Barrier, Thread

import pytest

from polisyos.core.contracts.owned_attempt_anchor import SelectedArtifactRef
from polisyos.core.contracts.protected_promotion import (
    ProtectedPromotionEffectReceipt,
    ProtectedPromotionRequest,
    ProtectedPromotionResult,
    ProtectedPromotionScope,
)
from polisyos.scientist.methods.search.funnel.level5_refutation_governance import (
    Level5RefutationGovernanceStage,
)
from polisyos.scientist.methods.search.funnel.level6_promotion import Level6PromotionStage
from polisyos.scientist.methods.search.funnel.types import FunnelStageResult
from polisyos.scientist.methods.search.objective import GDPGrowthObjective, ObjectiveScoreStatus


@pytest.mark.parametrize("preflight", [None, False, {"allowed": False}, "allow", 1, [True], True])
def test_retained_preflight_markers_never_admit_effectful_generic_callback(preflight):
    writes = []
    stage = Level6PromotionStage(
        promotion_runner=lambda candidate, context: writes.append(candidate) or {"promoted": True},
        promotion_owner_recheck=(
            None if preflight is None else lambda candidate, context: preflight
        ),
    )
    result = stage.evaluate(
        {"candidate_id": "candidate-1"},
        {"promotion_owner_recheck_passed": True, "owner_verified": True, "permit": preflight},
    )
    assert writes == []
    assert result.terminal_action == "defer_to_human"
    assert result.feedback["promotion_admission_status"] == "bridge_missing"
    assert (
        result.feedback["promotion_required_contract"]
        == "owner_issued_promotion_permit_and_revoke_serialized_commit"
    )


def test_revoke_after_true_preflight_barrier_has_zero_effects():
    writes = []
    ready = Barrier(2)
    revoked = Barrier(2)
    retained = {"preflight": True, "revoked": False}
    stage = Level6PromotionStage(
        promotion_runner=lambda candidate, context: writes.append(candidate) or {"promoted": True},
        promotion_owner_recheck=lambda candidate, context: retained["preflight"],
    )
    results = []

    def evaluate_after_revoke():
        ready.wait()
        revoked.wait()
        results.append(
            stage.evaluate({}, {"promotion_owner_recheck_passed": retained["preflight"]})
        )

    worker = Thread(target=evaluate_after_revoke)
    worker.start()
    ready.wait()
    retained["revoked"] = True
    revoked.wait()
    worker.join()
    assert retained == {"preflight": True, "revoked": True}
    assert writes == []
    assert results[0].terminal_action == "defer_to_human"


def test_prepared_payload_is_read_only_interpretation_without_callback_effects(
    admissible_score: FunnelStageResult,
) -> None:
    writes = []
    stage = Level6PromotionStage(
        promotion_runner=lambda candidate, context: writes.append(candidate)
    )
    result = stage.evaluate(
        {},
        {
            "_funnel_L5_result": admissible_score,
            "promotion_result": {"decision": "complete", "promoted": True},
        },
    )
    assert result.terminal_action == "complete"
    assert writes == []
    assert result.feedback["promotion_result_read_only"] is True


def test_duration_and_configuration_costs_remain_estimates_at_l5_and_l6():
    l5_result = Level5RefutationGovernanceStage().evaluate({}, {})
    l6_result = Level6PromotionStage().evaluate({}, {})

    assert l5_result.compute_cost_usd is not None
    assert l5_result.compute_cost_origin == "estimated"
    assert l6_result.compute_cost_usd is not None
    assert l6_result.compute_cost_origin == "estimated"


@pytest.fixture
def selected_promotion() -> ProtectedPromotionRequest:
    return ProtectedPromotionRequest(
        scope=ProtectedPromotionScope(
            tenant_id="fixture-tenant",
            cell_id="fixture-cell",
            subject_id="fixture-subject",
            purpose="sandbox_internal_policy_status_promotion",
        ),
        requester_identity="test-actor",
        attempt_id="job-fixture:2",
        expected_predecessor_ref=None,
        candidate_ref=SelectedArtifactRef.model_validate(
            {
                "artifact_id": "sha256:" + "a" * 64,
                "kind": "scientist.policy_design.candidate",
                "media_type": "application/json",
                "manifest_profile_sha256": "sha256:" + "d" * 64,
            }
        ),
        selected_source_ref=SelectedArtifactRef.model_validate(
            {
                "artifact_id": "sha256:" + "b" * 64,
                "kind": "runtime.n9.sandbox_promotion_selection",
                "media_type": "application/json",
                "manifest_profile_sha256": "sha256:" + "e" * 64,
            }
        ),
    )


@pytest.fixture
def admissible_score() -> FunnelStageResult:
    source = {"gdp_change": 0.0, "metric_units": {"gdp_change": "fixture-unit"}}
    assessment = GDPGrowthObjective(expected_unit="fixture-unit").evaluate(source).score_assessment
    assert assessment is not None
    return FunnelStageResult(
        policy_candidate={"candidate_id": "fixture"},
        objective_value=0.0,
        is_promising=True,
        stage_name="funnel_L5_governance",
        score_status=ObjectiveScoreStatus.AVAILABLE,
        score_assessment=assessment,
        simulation_results=source,
        fidelity_level=5,
    )


def test_protected_receipt_projects_the_exact_selected_request(
    selected_promotion: ProtectedPromotionRequest, admissible_score: FunnelStageResult
) -> None:
    receipt = ProtectedPromotionEffectReceipt(
        request=selected_promotion,
        permit_ref="sha256:" + "c" * 64,
        issuer_identity="n9",
        authority_generation=1,
        committed_at=datetime(2026, 11, 24, tzinfo=UTC),
    )
    events: list[str] = []

    def prepare() -> ProtectedPromotionRequest:
        events.append("prepare")
        return selected_promotion

    def protected_port(request: ProtectedPromotionRequest) -> ProtectedPromotionResult:
        assert request is selected_promotion
        events.append("runtime_port")
        return ProtectedPromotionResult(status="committed", reason="committed", receipt=receipt)

    stage = Level6PromotionStage(promotion_port=protected_port, prepare_protected_promotion=prepare)
    result = stage.evaluate({"candidate_id": "fixture"}, {"_funnel_L5_result": admissible_score})
    assert result.terminal_action == "complete"
    assert result.objective_value == 0.0
    assert events == ["prepare", "runtime_port"]
    assert result.feedback["protected_promotion_result"] == {
        "status": "committed",
        "reason": "committed",
        "receipt": receipt.model_dump(mode="json"),
    }


@pytest.mark.parametrize("mismatch", ["source_unit", "partial_method_capsule"])
def test_protected_stage_keeps_rejected_score_consistent_with_effect_gate(
    admissible_score: FunnelStageResult, mismatch: str
) -> None:
    def unexpected_prepare() -> ProtectedPromotionRequest:
        pytest.fail("invalid source attempted protected promotion")

    def unexpected_port(request: ProtectedPromotionRequest) -> ProtectedPromotionResult:
        pytest.fail(f"invalid source reached Runtime promotion with {request!r}")

    context = {"_funnel_L5_result": admissible_score}
    if mismatch == "source_unit":
        context["_funnel_L5_result"] = replace(
            admissible_score,
            simulation_results={"gdp_change": 0.0, "metric_units": {"gdp_change": "foreign-unit"}},
        )
    else:
        context["_funnel_method_metric_projection_basis"] = object()

    stage = Level6PromotionStage(
        promotion_port=unexpected_port, prepare_protected_promotion=unexpected_prepare
    )
    result = stage.evaluate({"candidate_id": "fixture"}, context)
    assert result.terminal_action == "reject"
    assert result.score_status is ObjectiveScoreStatus.INVALID
    assert result.score_admission is not None
    assert result.score_admission.status is ObjectiveScoreStatus.INVALID
    assert result.objective_value is None
    assert result.feedback["selected_objective_admission"] == "invalid"
    assert "protected_promotion_result" not in result.feedback


@pytest.mark.parametrize("mode", ["no_promotion", "reduced_judge", "auto_cap", "freeze_frontier"])
def test_degradation_never_prepares_a_protected_effect(
    mode: str, admissible_score: FunnelStageResult
) -> None:
    def unexpected_prepare() -> ProtectedPromotionRequest:
        pytest.fail("degraded mode requested protected promotion")

    def unexpected_port(request: ProtectedPromotionRequest) -> ProtectedPromotionResult:
        pytest.fail(f"degraded mode called Runtime promotion with {request!r}")

    stage = Level6PromotionStage(
        promotion_port=unexpected_port, prepare_protected_promotion=unexpected_prepare
    )
    result = stage.evaluate(
        {},
        {"_funnel_L5_result": admissible_score, "funnel_degradation_mode": mode},
    )
    assert result.terminal_action == "defer_to_human"
    assert "protected_promotion_result" not in result.feedback


def test_historical_payload_cannot_supply_a_protected_receipt_or_clear_read_only(
    admissible_score: FunnelStageResult,
) -> None:
    def unexpected_prepare() -> ProtectedPromotionRequest:
        pytest.fail("retained payload requested a new permit")

    def unexpected_port(request: ProtectedPromotionRequest) -> ProtectedPromotionResult:
        pytest.fail(f"retained payload called Runtime promotion with {request!r}")

    stage = Level6PromotionStage(
        promotion_port=unexpected_port, prepare_protected_promotion=unexpected_prepare
    )
    retained = {
        "decision": "complete",
        "promotion_result_read_only": False,
        "protected_promotion_result": {"status": "committed"},
    }
    result = stage.evaluate(
        {}, {"_funnel_L5_result": admissible_score, "promotion_result": retained}
    )
    assert result.terminal_action == "complete"
    assert result.feedback["promotion_result_read_only"] is True
    assert result.feedback["promotion_result"] == retained
    assert "protected_promotion_result" not in result.feedback


def test_score_must_be_recomputed_before_preparing_a_permit() -> None:
    def unexpected_prepare() -> ProtectedPromotionRequest:
        pytest.fail("unsupported selected score requested a permit")

    def unexpected_port(request: ProtectedPromotionRequest) -> ProtectedPromotionResult:
        pytest.fail(f"unsupported selected score called Runtime with {request!r}")

    stage = Level6PromotionStage(
        promotion_port=unexpected_port, prepare_protected_promotion=unexpected_prepare
    )
    result = stage.evaluate({}, {"promotion_write_allowed": True})
    assert result.terminal_action == "defer"
    assert "protected_promotion_result" not in result.feedback


def test_invalid_runtime_receipt_does_not_complete_l6(
    selected_promotion: ProtectedPromotionRequest, admissible_score: FunnelStageResult
) -> None:
    foreign = selected_promotion.model_copy(update={"attempt_id": "other-attempt"})
    receipt = ProtectedPromotionEffectReceipt(
        request=foreign,
        permit_ref="sha256:" + "c" * 64,
        issuer_identity="n9",
        authority_generation=1,
        committed_at=datetime(2026, 11, 24, tzinfo=UTC),
    )

    def misbound_port(request: ProtectedPromotionRequest) -> ProtectedPromotionResult:
        assert request == selected_promotion
        return ProtectedPromotionResult(status="replayed", reason="replayed", receipt=receipt)

    stage = Level6PromotionStage(
        promotion_port=misbound_port, prepare_protected_promotion=lambda: selected_promotion
    )
    result = stage.evaluate({}, {"_funnel_L5_result": admissible_score})
    assert result.terminal_action == "defer_to_human"
    assert result.feedback["protected_promotion_result"] == {
        "status": "blocked",
        "reason": "protected_promotion_receipt_binding_invalid",
        "receipt": None,
    }
