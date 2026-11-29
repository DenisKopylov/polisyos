"""Level 6 promotion funnel stage."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from polisyos.common.logger import get_logger
from polisyos.core.contracts.protected_promotion import (
    ProtectedPromotionRequest,
    ProtectedPromotionResult,
)
from polisyos.ir import FailureSeverity, TypedFailureCard
from polisyos.scientist.methods.search.actionable_side_information import (
    ActionableSideInformation,
    persist_actionable_side_information,
    resolve_actionable_store,
)
from polisyos.scientist.methods.search.funnel.types import (
    FunnelStage,
    FunnelStageResult,
)
from polisyos.scientist.methods.search.objective import (
    ObjectiveScoreAdmission,
    ObjectiveScoreStatus,
    reconcile_objective_score_assessment,
)
from polisyos.scientist.methods.search.uncertainty import UncertaintyEnvelope

if TYPE_CHECKING:
    from polisyos.core.contracts.protected_promotion import ProtectedPromotionPort

logger = get_logger(__name__)

_PromotionRunner = Callable[[dict[str, Any], dict[str, Any]], Any]
_PromotionOwnerRecheck = Callable[[dict[str, Any], dict[str, Any]], Any]


class Level6PromotionStage(FunnelStage):
    """Consume an owner-appointed internal effect or interpret legacy read-only feedback."""

    def __init__(
        self,
        *,
        promotion_runner: _PromotionRunner | None = None,
        estimated_cost_usd: float = 0.05,
        cost_per_second_usd: float = 0.002,
        allow_noop_complete: bool = False,
        promotion_owner_recheck: _PromotionOwnerRecheck | None = None,
        promotion_port: ProtectedPromotionPort | None = None,
        prepare_protected_promotion: Callable[[], ProtectedPromotionRequest | None] | None = None,
        store=None,
    ) -> None:
        self._promotion_runner = promotion_runner
        self._estimated_cost_usd = float(estimated_cost_usd)
        self._cost_per_second_usd = float(cost_per_second_usd)
        self._allow_noop_complete = bool(allow_noop_complete)
        self._promotion_owner_recheck = promotion_owner_recheck
        if (promotion_port is None) != (prepare_protected_promotion is None):
            raise ValueError("protected_promotion_preparation_and_port_required")
        self._promotion_port = promotion_port
        self._prepare_protected_promotion = prepare_protected_promotion
        self._store = store

    @property
    def stage_name(self) -> str:
        return "funnel_L6_promotion"

    @property
    def fidelity_level(self) -> int:
        return 6

    @property
    def estimated_cost_usd(self) -> float:
        return self._estimated_cost_usd

    def evaluate(
        self,
        candidate: dict[str, Any],
        context: dict[str, Any],
    ) -> FunnelStageResult:
        start = datetime.now(UTC)
        prior_result = _prior_result(context)
        score_admission = (
            _recheck_promotion_score(prior_result, context) if prior_result is not None else None
        )
        score_status = (
            score_admission.status
            if score_admission is not None
            else ObjectiveScoreStatus.UNAVAILABLE
        )
        objective_value = (
            score_admission.recomputed_assessment.value
            if score_admission is not None
            and score_status is ObjectiveScoreStatus.AVAILABLE
            and score_admission.recomputed_assessment is not None
            else None
        )
        promotion_payload = context.get("promotion_result")
        protected_result: ProtectedPromotionResult | None = None
        failure_cards: list[TypedFailureCard] = []
        terminal_action = "complete"
        audit_refs = list(getattr(prior_result, "audit_refs", []))
        feedback = dict(getattr(prior_result, "feedback", {}) or {})
        if promotion_payload is not None:
            feedback["promotion_result_read_only"] = True
        degradation_mode = str(context.get("funnel_degradation_mode", "normal"))
        preflight_blocked = degradation_mode in {
            "no_promotion",
            "reduced_judge",
            "auto_cap",
            "freeze_frontier",
        }

        if (
            promotion_payload is None
            and self._promotion_port is None
            and self._promotion_runner is not None
            and not preflight_blocked
        ):
            # The legacy callback and boolean recheck cannot exercise the
            # appointed N9 permit and protected Runtime transaction.
            terminal_action = "defer_to_human"
            failure_cards.append(_owner_recheck_failure_card())
            feedback["promotion_admission_status"] = "bridge_missing"
            feedback["promotion_required_contract"] = (
                "owner_issued_promotion_permit_and_revoke_serialized_commit"
            )

        if preflight_blocked:
            terminal_action = "defer_to_human"
            failure_cards.append(
                TypedFailureCard(
                    judge_name="L6_promotion",
                    failure_type="degraded_mode_promotion_cap",
                    severity=FailureSeverity.WARNING,
                    description=(
                        f"Promotion is capped by degraded funnel mode '{degradation_mode}'."
                    ),
                )
            )

        if terminal_action != "complete":
            feedback["promotion_mode"] = "degraded_cap"
            if failure_cards and any(
                card.failure_type == "promotion_owner_recheck_failed" for card in failure_cards
            ):
                feedback["promotion_mode"] = "owner_recheck_failed"
            if promotion_payload is not None:
                feedback["promotion_result"] = _promotion_payload_for_feedback(promotion_payload)
                feedback["promotion_result_read_only"] = True
        elif promotion_payload is None and self._promotion_port is not None:
            if score_status is ObjectiveScoreStatus.AVAILABLE:
                prepare = self._prepare_protected_promotion
                assert prepare is not None
                protected_result = _submit_protected_promotion(prepare, self._promotion_port)
                if protected_result.status == "blocked":
                    terminal_action = "defer_to_human"
                    failure_cards.append(
                        TypedFailureCard(
                            judge_name="L6_promotion",
                            failure_type="protected_promotion_denied",
                            severity=FailureSeverity.WARNING,
                            description=protected_result.reason,
                        )
                    )
        elif _looks_like_policy_promotion_result(promotion_payload):
            judge_verdict = promotion_payload.judge_verdict
            promotion_decision = promotion_payload.promotion_decision
            readiness_contract = promotion_payload.readiness_contract
            readiness_ref = getattr(promotion_payload, "readiness_ref", None)
            failure_cards.extend(judge_verdict.blocking_failures)
            failure_cards.extend(judge_verdict.warnings)
            if promotion_decision.promoted:
                terminal_action = "complete"
            elif judge_verdict.composite_decision == "defer_to_human":
                terminal_action = "defer_to_human"
            else:
                terminal_action = "reject"
                if not judge_verdict.blocking_failures:
                    failure_cards.append(
                        TypedFailureCard(
                            judge_name="L6_promotion",
                            failure_type="promotion_denied",
                            severity=FailureSeverity.WARNING,
                            description=promotion_decision.reason,
                        )
                    )
            if readiness_ref is not None:
                audit_refs.append(readiness_ref)
            feedback.update(
                {
                    "promotion_result": _promotion_payload_for_feedback(promotion_payload),
                    "promotion_reason": promotion_decision.reason,
                    "judge_verdict": judge_verdict.model_dump(mode="json"),
                    "decision_readiness_contract": readiness_contract.model_dump(mode="json"),
                    "readiness_level": readiness_contract.readiness_level.value,
                }
            )
        elif isinstance(promotion_payload, dict):
            raw_action = str(
                promotion_payload.get("decision")
                or promotion_payload.get("final_action")
                or promotion_payload.get("recommended_action")
                or ("complete" if promotion_payload.get("promoted") else "reject")
            )
            terminal_action = (
                raw_action
                if raw_action in {"complete", "reject", "defer_to_human", "defer"}
                else "reject"
            )
            if terminal_action != "complete":
                failure_cards.append(
                    TypedFailureCard(
                        judge_name="L6_promotion",
                        failure_type="promotion_denied",
                        severity=FailureSeverity.WARNING,
                        description=str(
                            promotion_payload.get("reason")
                            or promotion_payload.get("message")
                            or "Promotion payload denied candidate advancement."
                        ),
                    )
                )
            feedback.update(dict(promotion_payload))
            feedback["promotion_result"] = dict(promotion_payload)
        elif promotion_payload is None:
            if self._allow_noop_complete:
                terminal_action = "complete"
                feedback["promotion_mode"] = "noop_complete"
            else:
                terminal_action = "defer_to_human"
                failure_cards.append(
                    TypedFailureCard(
                        judge_name="L6_promotion",
                        failure_type="promotion_runtime_unavailable",
                        severity=FailureSeverity.WARNING,
                        description="Promotion runtime was not attached to the Level 6 funnel stage.",
                        remediation_hint="Attach a promotion_result or promotion_runner to Level 6.",
                    )
                )
        else:
            terminal_action = "reject"
            failure_cards.append(
                TypedFailureCard(
                    judge_name="L6_promotion",
                    failure_type="promotion_payload_unsupported",
                    severity=FailureSeverity.WARNING,
                    description=(
                        "Level 6 received an unsupported promotion payload and rejected promotion."
                    ),
                )
            )

        # Only this invocation's typed Runtime result may occupy this field.
        # Legacy payloads may contain arbitrary, historically recorded keys.
        feedback.pop("protected_promotion_result", None)
        if protected_result is not None:
            feedback["protected_promotion_result"] = protected_result.model_dump(mode="json")
        if promotion_payload is not None:
            feedback["promotion_result_read_only"] = True

        if terminal_action == "complete" and score_status is not ObjectiveScoreStatus.AVAILABLE:
            terminal_action = "reject" if score_status is ObjectiveScoreStatus.INVALID else "defer"
            feedback["selected_objective_admission"] = score_status.value

        duration = (datetime.now(UTC) - start).total_seconds()
        cost_usd = max(self._estimated_cost_usd, duration * self._cost_per_second_usd)
        side_information = ActionableSideInformation(
            candidate_id=str(
                candidate.get("candidate_id")
                or candidate.get("id")
                or candidate.get("name")
                or "unknown_candidate"
            ),
            profiler_output={
                "stage_name": self.stage_name,
                "duration_seconds": float(duration),
                "terminal_action": terminal_action,
            },
            timeout_diagnostics={},
            identifiability_blockers=[],
            sensitivity_failures=[
                card.description
                for card in failure_cards
                if card.severity == FailureSeverity.BLOCKER
            ],
            subgroup_harm_notes=[],
            legality_failures=[],
            transport_failures=[],
            discovery_ambiguity_notes=[],
            policy_budget_explanation={},
            compute_budget_explanation={
                "level6_wall_seconds": float(duration),
                "level6_usd": cost_usd,
            },
            metadata={
                "terminal_action": terminal_action,
                "compute_cost_evidence": {
                    "amount_usd": cost_usd,
                    "origin": "estimated",
                },
            },
        )
        store = resolve_actionable_store(context=context, store=self._store)
        side_information_ref = None
        if store is not None:
            side_information_ref = persist_actionable_side_information(
                store,
                side_information,
            )
            audit_refs.append(side_information_ref)

        feedback.update(
            {
                "fidelity_level": self.fidelity_level,
                "funnel_action": terminal_action,
                "actionable_side_information_ref": None
                if side_information_ref is None
                else side_information_ref.model_dump(mode="json"),
            }
        )
        return FunnelStageResult(
            policy_candidate=candidate,
            objective_value=objective_value,
            is_promising=terminal_action in {"complete", "advance"},
            score_status=score_status,
            score_assessment=(
                score_admission.reported_assessment if score_admission is not None else None
            ),
            score_admission=score_admission,
            stage_name=self.stage_name,
            duration_seconds=duration,
            timestamp=datetime.now(UTC),
            simulation_results=getattr(prior_result, "simulation_results", {}),
            feedback=feedback,
            predicted_score=getattr(prior_result, "predicted_score", None),
            actual_score=(
                getattr(prior_result, "actual_score", objective_value)
                if score_status is ObjectiveScoreStatus.AVAILABLE
                else None
            ),
            uncertainty_envelope=(
                prior_result.uncertainty_envelope
                if prior_result is not None
                else UncertaintyEnvelope.unknown()
            ),
            failure_cards=failure_cards,
            compute_cost_usd=cost_usd,
            compute_cost_origin="estimated",
            fidelity_level=self.fidelity_level,
            audit_refs=audit_refs,
            actionable_side_information_ref=side_information_ref,
            terminal_action=terminal_action,
        )


def _submit_protected_promotion(
    prepare: Callable[[], ProtectedPromotionRequest | None],
    port: ProtectedPromotionPort,
) -> ProtectedPromotionResult:
    request = prepare()
    if type(request) is not ProtectedPromotionRequest:
        return ProtectedPromotionResult(
            status="blocked", reason="protected_promotion_preparation_unavailable"
        )
    result = port(request)
    if type(result) is not ProtectedPromotionResult:
        return ProtectedPromotionResult(
            status="blocked", reason="protected_promotion_runtime_result_invalid"
        )
    if result.receipt is not None and result.receipt.request != request:
        return ProtectedPromotionResult(
            status="blocked", reason="protected_promotion_receipt_binding_invalid"
        )
    return result


def _recheck_promotion_score(
    prior_result: FunnelStageResult, context: dict[str, Any]
) -> ObjectiveScoreAdmission:
    """Reopen candidate score evidence before asking the appointed action owner."""
    from polisyos.scientist.methods.search.funnel.method_metric_source import (
        revalidate_completed_method_metric_basis,
    )
    from polisyos.scientist.nodes.builtins.decide.policy_runtime_method_metrics import (
        admit_funnel_method_metric_objective_score,
    )

    assessment = prior_result.score_assessment
    metric_intent = admit_funnel_method_metric_objective_score(context)
    owner_context = None
    if metric_intent is not None:
        if metric_intent.status is not ObjectiveScoreStatus.AVAILABLE:
            return metric_intent
        if assessment != metric_intent.reported_assessment:
            return ObjectiveScoreAdmission(
                status=ObjectiveScoreStatus.INVALID,
                predicate_status="not_established",
                reported_assessment=assessment,
                recomputed_assessment=None,
                reason="promotion_score_selected_method_basis_mismatch",
            )
        current = revalidate_completed_method_metric_basis(
            context.get("store"),
            context.get("_funnel_method_metric_projection_basis"),
            candidate_ref=context.get("policy_candidate_ref"),
        )
        if current is not None:
            owner_context = current.basis
    return reconcile_objective_score_assessment(
        assessment,
        prior_result.simulation_results,
        reported_status=prior_result.score_status,
        reported_value=prior_result.objective_value,
        owner_context=owner_context,
    )


def _prior_result(context: dict[str, Any]) -> FunnelStageResult | None:
    for key in ("_funnel_L6_result", "_funnel_L5_result", "_funnel_L4_result"):
        result = context.get(key)
        if isinstance(result, FunnelStageResult):
            return result
    return None


def _looks_like_policy_promotion_result(value: Any) -> bool:
    return all(
        hasattr(value, attribute)
        for attribute in (
            "judge_verdict",
            "promotion_decision",
            "readiness_contract",
        )
    )


def _owner_recheck_allows_write(value: Any) -> bool:
    """Legacy callback results cannot establish promotion-purpose admission."""
    return False


def _owner_recheck_failure_card() -> TypedFailureCard:
    return TypedFailureCard(
        judge_name="L6_promotion",
        failure_type="promotion_owner_recheck_failed",
        severity=FailureSeverity.WARNING,
        description="Promotion lacks an owner-issued permit, independent current verifier, and revoke-serialized commit boundary.",
        remediation_hint="Integrate the appointed promotion writer's typed current-admission contract before effectful promotion.",
    )


def _promotion_payload_for_feedback(value: Any) -> Any:
    """Expose an existing payload as data without invoking a new producer."""

    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        try:
            return model_dump(mode="json")
        except (AttributeError, TypeError, ValueError):
            return model_dump()
    if isinstance(value, dict):
        return dict(value)
    return value


__all__ = ["Level6PromotionStage"]
