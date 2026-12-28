"""Internal lifecycle owner for the existing search runtime."""

from __future__ import annotations

import os
from collections import Counter
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from math import isfinite
from threading import Lock
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.core.contracts import (
    CompletedExAnteCandidateSource,
    MethodMetricCandidateScore,
)
from polisyos.scientist.methods.search.contracts import (
    _SEARCH_INTERRUPTION_ATTR,
    CandidatePayload,
    CandidateProposal,
    EvaluationBundle,
    GenerationNotice,
    GenerationTransition,
    SearchInterruption,
    SearchIteration,
    SearchResult,
    SearchStatus,
    StageAEvaluator,
    StageBEvaluator,
    _EvaluationDisposition,
    _EvaluationTransition,
    _GeneratedCandidates,
    _policy_result_allows_score,
    _SearchEvaluatorPorts,
    _SearchLifecycleConfig,
)
from polisyos.scientist.methods.search.contracts import (
    _SearchCandidateGenerator as CandidateGenerator,
)
from polisyos.scientist.methods.search.frontier import (
    candidate_payloads_equal,
    dominates,
    funnel_prior_ticket_id,
    invoke_candidate_evaluator,
    materialize_candidate_proposal,
    policy_candidate_hash,
    update_legacy_pareto_front,
)
from polisyos.scientist.methods.search.lifecycle_support import (
    _IMPORT_ERRORS,
    _SEARCH_DEGRADED_ERRORS,
    _as_bool,
    _default_metrics,
    _PolicyEvaluationResolution,
    _search_degraded,
)
from polisyos.scientist.methods.search.lifecycle_support import (
    logger as controller_logger,
)
from polisyos.scientist.methods.search.objective import (
    ObjectiveScoreAdmission,
    ObjectiveScoreAssessment,
    ObjectiveScoreStatus,
    ObjectiveValue,
    evaluate_objective_detailed_with_owner_context,
    evaluate_objective_with_owner_context,
    reconcile_objective_score_assessment,
    score_assessment_matches_source,
    selected_score_admission_status,
)
from polisyos.scientist.methods.search.run_state import _CANCELLATION_ERRORS, SearchRunState
from polisyos.scientist.methods.search.sentinels import extract_sentinel_metadata
from polisyos.scientist.methods.search.stopping import MaxIterations, _finite_cost_amount

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence
    from contextlib import AbstractContextManager
    from typing import Literal

    from polisyos.core.artifacts import (
        ArtifactStore,
        CoreJSONArtifactBoundedMemberReader,
        CoreJsonReadLimits,
    )
    from polisyos.core.observability import MetricsRegistry
    from polisyos.scientist.methods.autotune.paid_methodjob import PaidMethodJobExecutor
    from polisyos.scientist.methods.search.frontier import FrontierPoint
    from polisyos.scientist.methods.search.portfolio import (
        PortfolioSearchCursor,
        PortfolioSearchProfile,
        PortfolioSearchResults,
    )
    from polisyos.scientist.methods.search.portfolio_paid import PortfolioPaidEvaluationOwner
    from polisyos.scientist.policy_design.objectives import PolicyEvaluationVector


@dataclass(slots=True)
class _ServiceProposal:
    """Retain an issued proposal until its owner commits the evaluation."""

    proposal: CandidateProposal | None
    status: Literal["pending", "applying", "completed", "publication_unconfirmed"] = "pending"


class _SearchLifecycleOwner:
    """Own configuration, evaluation, mutable state, and run flow for search.

    Candidate generation is delegated to `CandidateGenerator`, evaluator feedback
    is captured in `SearchIteration`, optional transfer/Pareto/diversity state is
    injected into generation context, and stopping criteria terminate the loop.
    Only one run, ask, or tell operation may mutate the lifecycle at a time.
    Overlapping operations are refused before invoking callbacks or changing state.
    """

    def __init__(
        self,
        config: _SearchLifecycleConfig,
        candidate_generator: CandidateGenerator,
        stage_a_evaluator: StageAEvaluator | None = None,
        stage_b_evaluator: StageBEvaluator | None = None,
        *,
        evaluators: _SearchEvaluatorPorts | None = None,
        metrics: MetricsRegistry | None = None,
        metrics_factory: Callable[[], MetricsRegistry] | None = None,
        bound_owner_validator: Callable[[CandidateGenerator, Any, Any], None] | None = None,
        sentinel_admission: Callable[[dict[str, Any]], bool] | None = None,
        paid_methodjob_executor: PaidMethodJobExecutor | None = None,
    ) -> None:
        self._config = config
        self._generator = candidate_generator
        self._sentinel_admission = sentinel_admission
        self._paid_methodjob_executor = paid_methodjob_executor
        self._budget_store = config.producer_settlement_store
        self._budget_binding = config.producer_run_binding
        if paid_methodjob_executor is not None:
            from polisyos.scientist.methods.autotune.paid_methodjob import PaidMethodJobExecutor

            if type(paid_methodjob_executor) is not PaidMethodJobExecutor:
                raise TypeError("search_methodjob_compute_executor_must_be_concrete")
            if self._budget_store is None:
                if "_source_budget_remaining_usd" not in config.stopping.state_keys():
                    raise ValueError("search_methodjob_budget_stopping_required")
                self._budget_store = paid_methodjob_executor.budget_owner
                self._budget_binding = paid_methodjob_executor.run_binding
            elif (
                not paid_methodjob_executor.uses_budget_owner(self._budget_store)
                or paid_methodjob_executor.run_binding != self._budget_binding
            ):
                raise ValueError("search_methodjob_budget_owner_or_binding_mismatch")
        if config.producer_settlement_store is not None:
            assert config.producer_run_binding is not None
            if bound_owner_validator is None:
                raise ValueError("protected search requires a bound-owner validator")
            bound_owner_validator(
                candidate_generator,
                config.producer_settlement_store,
                config.producer_run_binding,
            )
        if evaluators is not None:
            if stage_a_evaluator is not None or stage_b_evaluator is not None:
                raise ValueError(
                    "Pass either SearchEvaluatorPorts or legacy evaluator arguments, not both"
                )
            stage_a_evaluator = evaluators.stage_a
            stage_b_evaluator = evaluators.stage_b
        if stage_a_evaluator is None or stage_b_evaluator is None:
            raise ValueError("SearchController requires Stage A and Stage B evaluators")
        self._stage_a = stage_a_evaluator
        self._stage_b = stage_b_evaluator

        self._run_lock = Lock()
        self._run_active = False
        self._run_generation = 0
        self._service_ask_iteration = 0
        self._service_proposals: dict[str, _ServiceProposal] = {}
        self._run_state = SearchRunState(status=SearchStatus.NOT_STARTED)
        self._source_budget_snapshot: dict[str, Any] = {"status": "not_configured"}
        self._metrics = metrics if metrics is not None else (metrics_factory or _default_metrics)()
        self._diversity_enabled = _as_bool(
            os.getenv("POLISYOS_SEARCH_DIVERSITY_ENABLED"),
            default=False,
        )
        self._diversity_tracker = None
        self._reset_diversity_tracker(operation="initialize_diversity_tracker")

    def _reset_diversity_tracker(self, *, operation: str) -> None:
        """Allocate fresh optional diversity telemetry for one lifecycle."""
        if not self._diversity_enabled:
            self._diversity_tracker = None
            return
        try:
            from polisyos.scientist.methods.search.diversity import DiversityTracker
        except _IMPORT_ERRORS as exc:
            _search_degraded(
                operation=operation,
                reason="optional_dependency_unavailable",
                exc=exc,
            )
            self._diversity_enabled = False
            self._diversity_tracker = None
        else:
            self._diversity_tracker = DiversityTracker()

    @property
    def _history(self) -> list[SearchIteration]:
        """Compatibility view onto the current run-state history."""
        return self._run_state.history

    @_history.setter
    def _history(self, value: list[SearchIteration]) -> None:
        self._run_state.history = value

    @property
    def _best_candidate(self) -> dict[str, Any] | None:
        """Compatibility view onto the current run-state champion."""
        return self._run_state.best_candidate

    @_best_candidate.setter
    def _best_candidate(self, value: dict[str, Any] | None) -> None:
        self._run_state.best_candidate = value

    @property
    def _best_objective(self) -> float:
        """Compatibility view onto the current run-state objective."""
        return self._run_state.best_objective

    @_best_objective.setter
    def _best_objective(self, value: float) -> None:
        self._run_state.best_objective = value

    @property
    def _status(self) -> SearchStatus:
        """Compatibility view onto the current run-state status."""
        return cast("SearchStatus", self._run_state.status)

    @_status.setter
    def _status(self, value: SearchStatus) -> None:
        self._run_state.status = value

    @property
    def _search_id(self) -> str:
        """Compatibility view onto the current run identity."""
        return self._run_state.search_id

    @_search_id.setter
    def _search_id(self, value: str) -> None:
        self._run_state.search_id = value

    @property
    def _pareto_front(self) -> list[dict[str, Any]]:
        """Compatibility view onto the current run frontier."""
        return self._run_state.pareto_front

    @_pareto_front.setter
    def _pareto_front(self, value: list[dict[str, Any]]) -> None:
        self._run_state.pareto_front = value

    @property
    def _pareto_points(self) -> list[FrontierPoint]:
        """Compatibility view onto the current run frontier points."""
        return self._run_state.pareto_points

    @_pareto_points.setter
    def _pareto_points(self, value: list[FrontierPoint]) -> None:
        self._run_state.pareto_points = value

    @property
    def _stage_a_count(self) -> int:
        """Compatibility view onto Stage A evaluation count."""
        return self._run_state.stage_a_evaluations

    @_stage_a_count.setter
    def _stage_a_count(self, value: int) -> None:
        self._run_state.stage_a_evaluations = value

    @property
    def _stage_b_count(self) -> int:
        """Compatibility view onto Stage B evaluation count."""
        return self._run_state.stage_b_evaluations

    @_stage_b_count.setter
    def _stage_b_count(self, value: int) -> None:
        self._run_state.stage_b_evaluations = value

    @property
    def _sentinel_evaluations(self) -> int:
        """Compatibility view onto sentinel evaluation count."""
        return self._run_state.sentinel_evaluations

    @_sentinel_evaluations.setter
    def _sentinel_evaluations(self, value: int) -> None:
        self._run_state.sentinel_evaluations = value

    @contextmanager
    def _run_operation(self, *, full_run: bool = False) -> Iterator[None]:
        """Admit an exclusive operation while letting callbacks run outside the mutex."""
        reason = (
            "SearchController.run is not reentrant"
            if full_run
            else "Search service operation is already in flight"
        )
        lock = self._run_lock
        if not lock.acquire(blocking=False):
            raise RuntimeError(reason)
        try:
            if self._run_active:
                raise RuntimeError(reason)
            self._run_active = True
        finally:
            lock.release()
        try:
            yield
        finally:
            with lock:
                self._run_active = False

    def _replace_run_state(self, search_id: str, *, prepared: SearchRunState | None = None) -> None:
        """Install a fresh run after admission and invalidate its predecessor's routes."""
        self._run_state = (
            prepared
            if prepared is not None
            else SearchRunState(
                search_id=search_id, status=SearchStatus.RUNNING, started_at=datetime.now(UTC)
            )
        )
        self._run_generation += 1
        self._service_ask_iteration = 0
        self._service_proposals.clear()

    def _prepare_service_run(self, context: dict[str, Any]) -> tuple[int, int]:
        """Open the initial service run or continue its admitted generation."""
        if self._run_state.status in {SearchStatus.FAILED, SearchStatus.CANCELLED}:
            raise RuntimeError("interrupted search requires a fresh run")
        if self._run_state.status in {None, SearchStatus.NOT_STARTED}:
            self._begin_native_run(context)
        return self._run_generation, self._service_ask_iteration

    def _pending_service_proposals(self) -> tuple[CandidateProposal, ...]:
        """Return detached outstanding proposals in the current run generation."""
        return tuple(
            deepcopy(entry.proposal)
            for entry in self._service_proposals.values()
            if entry.status in {"pending", "applying"} and entry.proposal is not None
        )

    def _supports_explicit_search_request(self) -> bool:
        """Require the selected source to declare the contextual ask profile."""
        return getattr(type(self._generator), "supports_explicit_search_request", False) is True

    def _publish_service_proposals(
        self, generation: int, proposals: dict[str, CandidateProposal]
    ) -> None:
        """Publish an entire validated batch under the admitted owner generation."""
        if generation != self._run_generation:
            raise ValueError("stale search generation while issuing proposals")
        for candidate_id in proposals:
            if candidate_id in self._service_proposals:
                raise ValueError(f"duplicate search candidate id: {candidate_id}")
        self._service_proposals.update(
            {
                candidate_id: _ServiceProposal(proposal)
                for candidate_id, proposal in proposals.items()
            }
        )
        self._service_ask_iteration += 1

    @contextmanager
    def _claim_service_tell(
        self, candidate_id: str, generation: int
    ) -> Iterator[CandidateProposal]:
        """Reserve a pending proposal and reopen it on a precommit failure."""
        if generation != self._run_generation:
            raise ValueError(f"stale search generation for candidate: {candidate_id}")
        entry = self._service_proposals[candidate_id]
        if entry.status == "completed":
            raise ValueError(f"duplicate search evaluation: {candidate_id}")
        if entry.status == "publication_unconfirmed":
            raise RuntimeError(f"search evaluation publication is unconfirmed: {candidate_id}")
        if entry.status != "pending" or entry.proposal is None:
            raise RuntimeError(f"search evaluation is already in flight: {candidate_id}")

        entry.status = "applying"
        try:
            yield entry.proposal
        finally:
            if entry.status == "applying":
                entry.status = "pending"

    def _require_service_claim(
        self, proposal: CandidateProposal, generation: int
    ) -> _ServiceProposal:
        """Check that the same proposal is still reserved before owner work or commit."""
        if generation != self._run_generation:
            raise ValueError(f"stale search generation for candidate: {proposal.candidate_id}")
        entry = self._service_proposals[proposal.candidate_id]
        if entry.status != "applying" or entry.proposal is not proposal:
            raise RuntimeError(f"search evaluation claim is not current: {proposal.candidate_id}")
        return entry

    def _accept_tell(
        self,
        *,
        generation: int,
        candidate_proposal: CandidateProposal,
        is_promising: bool,
        stage_a_passed: bool,
        stage_b_result: dict[str, Any],
        duration_seconds: float,
    ) -> SearchIteration:
        """Prepare and commit one claimed result through the native lifecycle owner."""
        claimed_proposal = candidate_proposal
        self._require_service_claim(claimed_proposal, generation)
        candidate_proposal = deepcopy(claimed_proposal)
        candidate = materialize_candidate_proposal(candidate_proposal)
        policy_resolution = self._resolve_policy_evaluation_with_status(
            candidate,
            stage_b_result,
            candidate_proposal=candidate_proposal,
        )
        policy_evaluation = policy_resolution.value
        self._validate_result_candidate_identity(
            candidate, candidate_proposal, policy_evaluation, stage_b_result
        )
        candidate_ref, evaluation_ref, source_verified = self._resolve_policy_source(
            candidate_proposal, policy_evaluation, stage_b_result
        )
        effective_objective = None
        effective_score_status = ObjectiveScoreStatus.NOT_ESTABLISHED
        effective_assessment: ObjectiveScoreAssessment | None = None
        effective_details: list[ObjectiveValue] = []
        source_results = stage_b_result.get("simulation_results")
        if isinstance(source_results, dict):
            recomputed = evaluate_objective_with_owner_context(
                self._config.objective,
                source_results,
                owner_context=self._config.policy_source_store,
            )
            effective_assessment = recomputed.score_assessment
            effective_score_status = recomputed.score_status
            effective_details = evaluate_objective_detailed_with_owner_context(
                self._config.objective,
                source_results,
                owner_context=self._config.policy_source_store,
            )
            if (
                effective_score_status is ObjectiveScoreStatus.AVAILABLE
                and selected_score_admission_status(
                    effective_assessment,
                    source_results,
                    owner_context=self._config.policy_source_store,
                )
                is ObjectiveScoreStatus.AVAILABLE
            ):
                effective_objective = (
                    effective_assessment.value if effective_assessment is not None else None
                )
            elif effective_score_status is ObjectiveScoreStatus.AVAILABLE:
                effective_score_status = ObjectiveScoreStatus.NOT_ESTABLISHED
        else:
            effective_score_status = ObjectiveScoreStatus.NOT_ESTABLISHED
        if effective_score_status not in {
            ObjectiveScoreStatus.AVAILABLE,
            ObjectiveScoreStatus.NOT_ESTABLISHED,
        }:
            effective_objective = None

        effective_admission = reconcile_objective_score_assessment(
            effective_assessment,
            source_results,
            reported_status=effective_score_status,
            reported_value=effective_objective,
            owner_context=self._config.policy_source_store,
        )
        is_sentinel = extract_sentinel_metadata(candidate) is not None
        policy_subject = (
            candidate_proposal.strategy_context is not None
            and candidate_proposal.strategy_context.policy_schema
        )
        policy_resolution = self._reconcile_policy_source(
            policy_resolution, policy_subject=policy_subject, source_verified=source_verified
        )
        unverified_policy_source = policy_resolution.status == "source_unverified"
        policy_invalid = policy_resolution.status == "invalid"
        if unverified_policy_source or (
            policy_invalid and effective_admission.status is not ObjectiveScoreStatus.AVAILABLE
        ):
            effective_objective = None
            effective_score_status = (
                ObjectiveScoreStatus.INVALID
                if policy_invalid
                else ObjectiveScoreStatus.NOT_ESTABLISHED
            )
            effective_assessment = None
            effective_details = []
            effective_admission = reconcile_objective_score_assessment(
                None,
                source_results,
                reported_status=effective_score_status,
                reported_value=None,
                owner_context=self._config.policy_source_store,
            )
        feedback = stage_b_result.get("feedback")
        verdict = feedback.get("verdict") if isinstance(feedback, dict) else None
        accepted = (
            bool(is_promising)
            and bool(stage_a_passed)
            and _policy_result_allows_score(policy_resolution.status, stage_b_result)
            and (policy_evaluation is None or policy_evaluation.feasible)
            and verdict == "APPROVE"
            and effective_score_status is ObjectiveScoreStatus.AVAILABLE
            and effective_assessment is not None
            and selected_score_admission_status(
                effective_assessment,
                source_results,
                owner_context=self._config.policy_source_store,
            )
            is ObjectiveScoreStatus.AVAILABLE
        )
        frontier_eligible = (
            stage_a_passed
            and not is_sentinel
            and _policy_result_allows_score(policy_resolution.status, stage_b_result)
            and effective_score_status is ObjectiveScoreStatus.AVAILABLE
            and effective_objective is not None
        )
        new_best = None
        if (
            frontier_eligible
            and effective_objective is not None
            and effective_objective < self._best_objective
        ):
            new_best = (effective_objective, deepcopy(candidate))

        record = SearchIteration(
            iteration=self._run_state.evaluation_iterations,
            candidate=deepcopy(candidate),
            objective_value=effective_objective,
            objective_details=deepcopy(effective_details),
            is_promising=accepted,
            stage_a_passed=bool(stage_a_passed),
            stage_b_result=deepcopy(stage_b_result),
            duration_seconds=float(duration_seconds),
            policy_evaluation=deepcopy(policy_evaluation),
            policy_evaluation_status=policy_resolution.status,
            policy_evaluation_error=policy_resolution.reason,
            candidate_ref=candidate_ref,
            evaluation_ref=evaluation_ref,
            score_status=effective_admission.status,
            score_assessment=effective_assessment,
            score_admission=effective_admission,
            candidate_proposal=deepcopy(candidate_proposal),
        )
        transition = _EvaluationTransition(
            disposition=(
                _EvaluationDisposition.SENTINEL if is_sentinel else _EvaluationDisposition.ORDINARY
            ),
            record=record,
        )
        entry = self._require_service_claim(claimed_proposal, generation)
        if unverified_policy_source and not is_sentinel and policy_evaluation is not None:
            self._record_candidate_only_evaluation(
                candidate,
                candidate_proposal,
                policy_evaluation,
                candidate_ref,
                evaluation_ref,
                service_claim=entry,
            )
        elif frontier_eligible and effective_details:
            self._update_policy_or_legacy_frontier(
                candidate=candidate,
                objective_details=effective_details,
                policy_evaluation=policy_evaluation,
                stage_b_result=stage_b_result,
                candidate_proposal=candidate_proposal,
                service_claim=entry,
            )

        self._run_state.apply_tell_transition(
            transition,
            stage_a_evaluated=self._config.enable_stage_a,
            stage_b_evaluated=stage_a_passed,
        )
        if self._run_state.stopping_reason == "search_evaluation_capacity_reserved":
            self._run_state.stopping_reason = None
        if policy_resolution.status == "invalid":
            self._run_state.policy_evaluation_errors += 1
        if new_best is not None:
            self._best_objective, self._best_candidate = new_best
        entry.status = "completed"
        entry.proposal = None
        return record

    def _service_tell_snapshot(self) -> dict[str, Any]:
        """Return detached state feedback for the ask/tell compatibility bridge."""
        snapshot = self._run_state.snapshot()
        return {
            "best_candidate": deepcopy(snapshot.best_candidate),
            "best_objective": (
                None if snapshot.best_objective == float("inf") else float(snapshot.best_objective)
            ),
            "history_length": snapshot.history_size,
            "registry_update": {"search_id": snapshot.search_id},
            "lesson_cards": [],
            "frontier_delta": deepcopy(snapshot.pareto_front),
            "pareto_projection": snapshot.pareto_projection,
        }

    def _service_run_snapshot(self) -> SearchResult:
        """Read the shared run and its outstanding split work without publishing it."""
        if self._budget_store is not None:
            self._reconcile_report_budget(self._run_state.budget_snapshot)
        result = self._make_run_result(
            start_time=self._run_state.started_at or datetime.now(UTC),
            stopping_reason=self._run_state.stopping_reason,
            persist_transfer=False,
        )
        result.telemetry["pending_evaluations"] = sum(
            entry.status in {"pending", "applying"} for entry in self._service_proposals.values()
        )
        return result

    def _begin_native_run(self, initial_context: dict[str, Any]) -> None:
        """Initialize one native service run and seed its warm history."""
        self._validate_transfer_basis()
        search_id = str(uuid4())[:8]
        self._reset_diversity_tracker(operation="reset_diversity_tracker")
        self._replace_run_state(search_id)
        self._config.stopping.reset()
        self._refresh_budget_snapshot(initial_context)
        self._run_state.training_evaluations = 0

        for eval_dict in self._config.initial_evaluations:
            stage_b_result = deepcopy(eval_dict.get("stage_b_result"))
            source_results = (
                stage_b_result.get("simulation_results")
                if isinstance(stage_b_result, dict)
                else None
            )
            assessment: ObjectiveScoreAssessment | None = None
            score_status = ObjectiveScoreStatus.NOT_ESTABLISHED
            obj_value = eval_dict.get("objective_value")
            if isinstance(source_results, dict):
                recomputed = evaluate_objective_with_owner_context(
                    self._config.objective,
                    source_results,
                    owner_context=self._config.policy_source_store,
                )
                assessment = recomputed.score_assessment
                score_status = recomputed.score_status
                if (
                    score_status is ObjectiveScoreStatus.AVAILABLE
                    and score_assessment_matches_source(
                        assessment,
                        source_results,
                        owner_context=self._config.policy_source_store,
                    )
                ):
                    obj_value = assessment.value if assessment is not None else None
                else:
                    if score_status is ObjectiveScoreStatus.AVAILABLE:
                        score_status = ObjectiveScoreStatus.NOT_ESTABLISHED
                    obj_value = eval_dict.get("objective_value")
            admission = reconcile_objective_score_assessment(
                assessment,
                source_results,
                reported_status=score_status,
                reported_value=obj_value,
                owner_context=self._config.policy_source_store,
            )
            warm_candidate = deepcopy(eval_dict.get("candidate", {}))
            proposal_data = eval_dict.get("candidate_proposal")
            warm_proposal = (
                CandidateProposal.model_validate(proposal_data)
                if proposal_data is not None
                else None
            )
            if warm_proposal is not None and not candidate_payloads_equal(
                materialize_candidate_proposal(warm_proposal), warm_candidate
            ):
                raise ValueError("warm_start_candidate_subject_mismatch")
            warm_resolution = self._resolve_policy_evaluation_with_status(
                warm_candidate, stage_b_result or {}, candidate_proposal=warm_proposal
            )
            warm_vector = warm_resolution.value
            warm_candidate_ref, warm_evaluation_ref, warm_verified = self._resolve_policy_source(
                warm_proposal, warm_vector, stage_b_result or {}
            )
            warm_policy_subject = (
                warm_proposal is not None
                and warm_proposal.strategy_context is not None
                and warm_proposal.strategy_context.policy_schema
            )
            warm_resolution = self._reconcile_policy_source(
                warm_resolution, policy_subject=warm_policy_subject, source_verified=warm_verified
            )
            if warm_resolution.status in {"invalid", "source_unverified"}:
                score_status = ObjectiveScoreStatus.NOT_ESTABLISHED
                obj_value = None
                assessment = None
                admission = reconcile_objective_score_assessment(
                    None,
                    source_results,
                    reported_status=score_status,
                    reported_value=None,
                    owner_context=self._config.policy_source_store,
                )
            record = SearchIteration(
                iteration=-1,
                candidate=warm_candidate,
                objective_value=obj_value,
                objective_details=[],
                is_promising=eval_dict.get("is_promising", False)
                and admission.status is ObjectiveScoreStatus.AVAILABLE,
                stage_a_passed=True,
                stage_b_result=stage_b_result,
                duration_seconds=0.0,
                policy_evaluation=warm_vector,
                policy_evaluation_status=warm_resolution.status,
                policy_evaluation_error=warm_resolution.reason,
                candidate_ref=warm_candidate_ref,
                evaluation_ref=warm_evaluation_ref,
                score_status=admission.status,
                score_assessment=assessment,
                score_admission=admission,
                candidate_proposal=warm_proposal,
            )
            self._history.append(record)
            if (
                score_status is ObjectiveScoreStatus.AVAILABLE
                and assessment is not None
                and score_assessment_matches_source(
                    assessment,
                    source_results,
                    owner_context=self._config.policy_source_store,
                )
            ):
                self._run_state.training_evaluations += 1
            if (
                score_status is ObjectiveScoreStatus.AVAILABLE
                and obj_value is not None
                and obj_value < self._best_objective
            ):
                self._best_objective = float(obj_value)
                self._best_candidate = deepcopy(record.candidate)

        controller_logger.info(f"Starting search {search_id}")

    def _resume_native_run(
        self,
        retained: SearchResult,
        initial_context: dict[str, Any],
        *,
        retained_control_refs: tuple[ArtifactRef, ...] = (),
    ) -> datetime:
        """Install one admitted single-stage continuation without replaying work."""
        if (
            type(retained) is not SearchResult
            or retained.status not in (SearchStatus.FAILED, SearchStatus.CANCELLED)
            or retained.stopping_reason != f"generation_{retained.status.value}"
            or not retained.search_id
            or self._run_generation != 0
        ):
            raise ValueError("search_resume_run_or_phase_invalid")
        stopping = self._config.stopping
        if self._paid_methodjob_executor is not None:
            from polisyos.scientist.methods.search.controller import _OwnerBudgetStopping

            if (
                type(stopping) is not _OwnerBudgetStopping
                or self._config.producer_settlement_store is not None
                or retained_control_refs
            ):
                raise ValueError("search_resume_profile_unsupported")
            stopping = stopping._delegate
        elif self._budget_store is not None:
            raise ValueError("search_resume_profile_unsupported")
        if (
            self._config.enable_stage_a
            or type(stopping) is not MaxIterations
            or self._config.initial_evaluations
            or self._config.transfer_manager is not None
            or self._config.pareto_registry is not None
            or self._diversity_enabled
        ):
            raise ValueError("search_resume_profile_unsupported")
        if type(retained_control_refs) is not tuple or any(
            type(ref) is not ArtifactRef or ref.manifest_profile_sha256 is None
            for ref in retained_control_refs
        ):
            raise ValueError("search_resume_selected_control_refs_required")
        controls = len(retained_control_refs)
        completed_evaluations = retained.iterations_completed + controls
        if (
            retained.pareto_projection is not None
            or retained.stage_a_evaluations != 0
            or retained.stage_b_evaluations != completed_evaluations
            or len(retained.history) != retained.iterations_completed
            or not retained.history
            or retained.telemetry.get("sentinel_evaluations") != controls
            or retained.telemetry.get("sentinel_stage_b_evaluations") != controls
            or retained.telemetry.get("training_evaluations") != 0
        ):
            raise ValueError("search_resume_retained_work_unresolved")
        if not isfinite(retained.total_duration_seconds) or retained.total_duration_seconds < 0:
            raise ValueError("search_resume_elapsed_time_invalid")
        try:
            start_time = datetime.now(UTC) - timedelta(seconds=retained.total_duration_seconds)
        except OverflowError as error:
            raise ValueError("search_resume_elapsed_time_invalid") from error
        resumed = SearchRunState(
            search_id=retained.search_id,
            status=SearchStatus.RUNNING,
            started_at=start_time,
            history=deepcopy(retained.history),
            evaluation_iterations=retained.iterations_completed,
            stage_b_evaluations=retained.stage_b_evaluations,
            sentinel_evaluations=controls,
            sentinel_stage_b_evaluations=controls,
        )
        resumed.restore_work_attempts(retained.telemetry.get("work_attempts"))
        attempts = resumed.work_attempt_payload()
        self._restore_retained_empty_streak(
            resumed, retained.telemetry.get("generation_transition")
        )
        generation = attempts["generation"]
        evaluation = attempts["evaluation"]
        expected_generation = (
            (completed_evaluations + resumed.empty_generation_attempts,)
            if controls
            else (retained.iterations_completed - 1, retained.iterations_completed)
        )
        if (
            evaluation["started"] != completed_evaluations
            or evaluation["completed"] != completed_evaluations
            or generation["failed"] + generation["cancelled"] == 0
            or generation["completed"] not in expected_generation
        ):
            raise ValueError("search_resume_attempts_do_not_match_retained_work")
        if self._paid_methodjob_executor is not None:
            self._verify_retained_paid_budget(retained)
        self._restore_retained_search_frontier(resumed)
        if (
            resumed.best_candidate is None
            or retained.best_candidate is None
            or not candidate_payloads_equal(resumed.best_candidate, retained.best_candidate)
            or resumed.best_objective != retained.best_objective
            or not candidate_payloads_equal(
                {"frontier": resumed.pareto_front}, {"frontier": retained.pareto_front}
            )
        ):
            raise ValueError("search_resume_derived_frontier_mismatch")
        self._config.stopping.reset()
        self._replace_run_state(retained.search_id, prepared=resumed)
        self._refresh_budget_snapshot(initial_context)
        return start_time

    def _verify_retained_paid_budget(self, retained: SearchResult) -> None:
        """Confirm the retained paid prefix against the current exact ledger before work."""
        snapshot = self._read_source_budget_snapshot()
        if (
            retained.telemetry.get("budget_available") is not True
            or snapshot.get("status") != "resolved"
            or snapshot.get("reserved") != 0
            or snapshot.get("event_count") != 0
            or snapshot.get("compute_event_count") != retained.iterations_completed
            or self._source_budget_telemetry(snapshot)
            != retained.telemetry.get("producer_budget_owner")
        ):
            raise ValueError("search_resume_paid_budget_unresolved")

    def _restore_retained_empty_streak(self, resumed: SearchRunState, transition: Any) -> None:
        """Keep measured retry attempts without recreating a previous process's clock."""
        if not resumed.sentinel_evaluations and transition is None:
            return
        if (
            not resumed.sentinel_evaluations
            or type(transition) is not dict
            or transition.get("kind") != GenerationTransition.TRANSIENT_EMPTY.value
            or "terminal_reason" in transition
            or "reuse" in transition
        ):
            raise ValueError("search_resume_generation_transition_unresolved")
        retries = transition.get("empty_generation_attempts")
        reason = transition.get("source_reason")
        if (
            type(retries) is not int
            or not 0 < retries < self._config.max_empty_generation_attempts
            or (reason is not None and (type(reason) is not str or not reason.strip()))
        ):
            raise ValueError("search_resume_empty_streak_invalid")
        resumed.empty_generation_attempts = retries
        resumed.empty_generation_retry_expired = True
        resumed.generation_transition = GenerationTransition.TRANSIENT_EMPTY
        resumed.generation_source_reason = reason

    def _restore_retained_search_frontier(self, resumed: SearchRunState) -> None:
        """Recompute local selection from retained observations under the same rules."""
        for index, row in enumerate(resumed.history):
            if (
                type(row) is not SearchIteration
                or row.iteration != index
                or not row.stage_a_passed
                or extract_sentinel_metadata(row.candidate) is not None
                or row.policy_evaluation_status != "missing"
                or row.policy_evaluation is not None
                or not _policy_result_allows_score(row.policy_evaluation_status, row.stage_b_result)
                or not isinstance(row.stage_b_result, dict)
                or row.score_status is not ObjectiveScoreStatus.AVAILABLE
                or row.objective_value is None
            ):
                raise ValueError("search_resume_retained_row_invalid")
            proposal = row.candidate_proposal
            if proposal is not None and not candidate_payloads_equal(
                materialize_candidate_proposal(proposal), row.candidate
            ):
                raise ValueError("search_resume_retained_candidate_mismatch")
            self._validate_result_candidate_identity(
                row.candidate, proposal, None, row.stage_b_result
            )
            source = row.stage_b_result.get("simulation_results")
            if not isinstance(source, dict):
                raise ValueError("search_resume_retained_score_source_missing")
            selected = evaluate_objective_with_owner_context(
                self._config.objective, source, owner_context=self._config.policy_source_store
            )
            details = evaluate_objective_detailed_with_owner_context(
                self._config.objective, source, owner_context=self._config.policy_source_store
            )
            if (
                selected.score_status is not ObjectiveScoreStatus.AVAILABLE
                or selected.score_assessment != row.score_assessment
                or not score_assessment_matches_source(
                    row.score_assessment, source, owner_context=self._config.policy_source_store
                )
                or selected.raw_value != row.objective_value
                or details != row.objective_details
            ):
                raise ValueError("search_resume_retained_score_mismatch")
            if row.objective_value < resumed.best_objective:
                resumed.best_objective = row.objective_value
                resumed.best_candidate = deepcopy(row.candidate)
            if details:
                resumed.pareto_points = update_legacy_pareto_front(
                    resumed.pareto_points,
                    candidate=row.candidate,
                    objectives=details,
                    cap=100,
                    proposal=proposal,
                )
        resumed.pareto_front = [point.as_payload() for point in resumed.pareto_points]

    def _validate_transfer_basis(self) -> None:
        """Reconcile transferable numeric history against the actual producer."""
        fingerprint = self._config.transfer_fingerprint
        if fingerprint is None:
            return
        from polisyos.scientist.methods.search.objective import (
            configured_objective_rule_spec,
            configured_objective_unit,
        )
        from polisyos.scientist.methods.search.strategies.adapter import StrategyAdapter
        from polisyos.scientist.methods.search.strategies.transfer import (
            RunFingerprint,
            TransferLearningManager,
        )

        if (
            type(self._generator) is not StrategyAdapter
            or type(self._config.transfer_manager) is not TransferLearningManager
        ):
            raise ValueError("transfer_history_owner_or_producer_missing")
        if type(fingerprint) is not RunFingerprint:
            raise TypeError("transfer_history_fingerprint_required")
        space = self._generator.search_space
        for bound in space.bounds:
            policy_candidate_hash({"categories": list(bound.categories or ())})
        actual_bounds = {bound.name: [bound.lower, bound.upper] for bound in space.bounds}
        objectives = self._config.objective.objectives
        names = [item.name for item in objectives]
        rules = {item.name: configured_objective_rule_spec(item) for item in objectives}
        units = {
            name: configured_objective_unit(rule)
            for name, rule in rules.items()
            if rule is not None
        }
        directions = {item.name: item.direction.value for item in objectives}
        if (
            fingerprint.space_hash != space.sobol_space_fingerprint()
            or fingerprint.bounds != actual_bounds
            or fingerprint.objective_names != names
            or fingerprint.objective_rule_specs != rules
            or fingerprint.units != units
            or fingerprint.objective_directions != directions
        ):
            raise ValueError("transfer_history_fingerprint_producer_mismatch")

    def _finish_native_run(
        self,
        *,
        start_time: datetime,
        stopping_reason: str | None,
    ) -> SearchResult:
        """Build a detached result from the lifecycle-owned run state."""
        if self._status == SearchStatus.RUNNING:
            self._status = SearchStatus.STOPPED
            stopping_reason = (
                f"Hard iteration limit ({self._config.max_iterations_hard_limit}) reached"
            )
        self._run_state.stopping_reason = stopping_reason
        return self._make_run_result(start_time=start_time, stopping_reason=stopping_reason)

    def _record_native_interruption(
        self,
        error: BaseException,
        *,
        start_time: datetime,
        context: dict[str, Any],
    ) -> None:
        """Attach completed work to an interruption without replacing the original error."""
        status = (
            SearchStatus.CANCELLED
            if isinstance(error, _CANCELLATION_ERRORS)
            else SearchStatus.FAILED
        )
        self._status = status
        phase = self._run_state.interrupted_phase or "run"
        self._run_state.stopping_reason = f"{phase}_{status.value}"
        try:
            budget_refresh_error = self._reconcile_report_budget(context)
            partial = self._make_run_result(
                start_time=start_time,
                stopping_reason=self._run_state.stopping_reason,
                interrupted=True,
            )
            if budget_refresh_error is not None:
                partial.telemetry["budget_snapshot_error"] = budget_refresh_error
            vars(error)[_SEARCH_INTERRUPTION_ATTR] = SearchInterruption(phase=phase, result=partial)
        except BaseException as finalization_error:
            BaseException.add_note(
                error,
                f"Search interruption snapshot unavailable: {type(finalization_error).__name__}",
            )

    def _reconcile_report_budget(self, context: dict[str, Any]) -> str | None:
        """Recover a current owner reading even if the local budget view is unavailable."""
        try:
            self._refresh_budget_snapshot(context)
        except BaseException as error:
            self._run_state.budget_snapshot = {}
            self._run_state.budget_available = False
            self._run_state.budget_spent = None
            # The source owner can still be read independently of the criterion.
            try:
                self._source_budget_snapshot = self._read_source_budget_snapshot()
            except BaseException:
                self._source_budget_snapshot = {"status": "unavailable"}
            return type(error).__name__
        return None

    def _make_run_result(
        self,
        *,
        start_time: datetime,
        stopping_reason: str | None,
        interrupted: bool = False,
        persist_transfer: bool = True,
    ) -> SearchResult:
        """Project the selected run without a second mutable or budget ledger."""
        total_duration = (datetime.now(UTC) - start_time).total_seconds()
        snapshot = self._run_state.snapshot()
        telemetry: dict[str, Any] = {
            "history_size": snapshot.history_size,
            "training_evaluations": snapshot.training_evaluations,
            "new_evaluations": snapshot.new_evaluations,
            "evaluation_count": snapshot.evaluation_count,
            "scientific_evaluations": snapshot.scientific_evaluations,
            "sentinel_evaluations": snapshot.sentinel_evaluations,
            "sentinel_stage_b_evaluations": snapshot.sentinel_stage_b_evaluations,
            "work_attempts": snapshot.work_attempt_payload(),
            "policy_evaluation_errors": snapshot.policy_evaluation_errors,
            "budget_required": snapshot.budget_required,
            "budget_available": snapshot.budget_available,
            "budget_snapshot": deepcopy(snapshot.budget_snapshot),
            "budget_spent": (snapshot.budget_spent if snapshot.budget_available else None),
        }
        source_budget = self._source_budget_telemetry()
        if source_budget is not None:
            telemetry["producer_budget_owner"] = source_budget
        if self._diversity_tracker is not None:
            telemetry["diversity_unique_mechanisms_total"] = (
                self._diversity_tracker.unique_mechanisms_total
            )
            telemetry["diversity_ratio"] = self._diversity_tracker.diversity_ratio
        if interrupted and self._config.transfer_manager is not None:
            telemetry["transfer_history"] = {"status": "not_persisted_interrupted"}
        elif (
            self._config.transfer_manager is not None and self._config.transfer_fingerprint is None
        ):
            telemetry["transfer_history"] = {"status": "fingerprint_missing"}
        elif persist_transfer and self._config.transfer_fingerprint is not None:
            try:
                telemetry["transfer_history"] = self._persist_transfer_history(snapshot)
            except (OSError, RuntimeError, TypeError, ValueError) as exc:
                # The search result remains useful. A failed history write may
                # have left an orphan artifact, so its publication is unconfirmed.
                telemetry["transfer_history"] = {
                    "status": "not_confirmed",
                    "reason": type(exc).__name__,
                }
        transition_payload = snapshot.generation_transition_payload()
        if transition_payload is not None:
            telemetry["generation_transition"] = transition_payload

        return SearchResult(
            search_id=snapshot.search_id,
            status=cast("SearchStatus", snapshot.status),
            best_candidate=snapshot.best_candidate,
            best_objective=snapshot.best_objective,
            iterations_completed=snapshot.evaluation_iterations,
            history=snapshot.history,
            stopping_reason=stopping_reason,
            total_duration_seconds=total_duration,
            stage_a_evaluations=snapshot.stage_a_evaluations,
            stage_b_evaluations=snapshot.stage_b_evaluations,
            pareto_front=snapshot.pareto_front,
            pareto_projection=snapshot.pareto_projection,
            candidate_grade_scores=self._read_candidate_grade_scores(snapshot.history),
            telemetry=deepcopy(telemetry),
        )

    def _read_candidate_grade_scores(
        self, history: list[SearchIteration]
    ) -> dict[int, MethodMetricCandidateScore] | None:
        """Revalidate explicitly selected candidate scores for the detached reader."""
        reader = self._config.completed_candidate_score_reader
        if reader is None:
            return None
        scores: dict[int, MethodMetricCandidateScore] = {}
        for row in history:
            if (
                row.iteration < 0
                or not isinstance(row.stage_b_result, dict)
                or "completed_ex_ante_candidate_source" not in row.stage_b_result
            ):
                continue
            if row.policy_evaluation_status == "invalid":
                scores[row.iteration] = MethodMetricCandidateScore(
                    status="invalid", limitations=("policy_evaluation_invalid",)
                )
                continue
            if (
                row.policy_evaluation is None
                or row.candidate_ref is None
                or row.evaluation_ref is None
            ):
                scores[row.iteration] = MethodMetricCandidateScore(
                    status="verification_missing",
                    limitations=("completed_candidate_score_input_not_established",),
                )
                continue
            try:
                source = CompletedExAnteCandidateSource.model_validate(
                    row.stage_b_result["completed_ex_ante_candidate_source"]
                )
                if source.candidate_ref != row.candidate_ref:
                    raise ValueError("completed_candidate_score_candidate_mismatch")
                candidate_hash = policy_candidate_hash(row.candidate_proposal or row.candidate)
                score = reader(source, row.evaluation_ref, candidate_hash, row.policy_evaluation)
                if type(score) is not MethodMetricCandidateScore or (
                    score.status == "selected"
                    and (
                        score.candidate_ref != source.candidate_ref
                        or score.source_vector_ref != row.evaluation_ref
                    )
                ):
                    raise ValueError("completed_candidate_score_result_mismatch")
                scores[row.iteration] = score
            except (TypeError, ValueError):
                scores[row.iteration] = MethodMetricCandidateScore(
                    status="invalid", limitations=("completed_candidate_score_binding_invalid",)
                )
            except (OSError, RuntimeError):
                scores[row.iteration] = MethodMetricCandidateScore(
                    status="verification_missing",
                    limitations=("completed_candidate_score_reader_failed",),
                )
        return scores or None

    def _persist_transfer_history(self, snapshot: Any) -> dict[str, Any]:
        self._validate_transfer_basis()
        from polisyos.scientist.methods.search.strategies.adapter import StrategyAdapter
        from polisyos.scientist.methods.search.strategies.transfer import (
            RunFingerprint,
            TransferLearningManager,
        )

        manager = self._config.transfer_manager
        if (
            type(manager) is not TransferLearningManager
            or type(self._generator) is not StrategyAdapter
        ):
            raise ValueError("transfer_history_owner_or_producer_missing")
        if type(self._config.transfer_fingerprint) is not RunFingerprint:
            raise TypeError("transfer_history_fingerprint_required")
        evaluations = self._generator.completed_run_evaluations(snapshot.history)
        fingerprint = self._config.transfer_fingerprint.model_copy(
            update={"run_id": snapshot.search_id}
        )
        if not manager._has_complete_binding_basis(fingerprint):
            raise ValueError("transfer_history_fingerprint_incomplete")
        evaluations = [
            manager._project_live_history_evaluation(item, fingerprint) for item in evaluations
        ]
        admitted = [
            item
            for item in evaluations
            if manager._evaluation_matches_fingerprint(item, fingerprint)
        ]
        fingerprint = fingerprint.model_copy(update={"num_evaluations": len(admitted)})
        history_ref = manager.register_run(fingerprint, admitted)
        return {
            "status": "persisted" if history_ref is not None else "no_eligible_evaluations",
            "history_ref": history_ref.model_dump(mode="json") if history_ref is not None else None,
            "fingerprint": fingerprint.model_dump(mode="json"),
        }

    def run(
        self,
        initial_context: dict[str, Any],
        initial_candidate: dict[str, Any] | None = None,
    ) -> SearchResult:
        """Execute the native ask/tell driver through the compatibility entrypoint."""
        from polisyos.scientist.methods.search.service import _NativeSearchServiceDriver

        return _NativeSearchServiceDriver(self).run_search(
            initial_context=initial_context, initial_candidate=initial_candidate
        )

    def _producer_scope(self) -> AbstractContextManager[None]:
        """Bind either service entry point to the configured producer owner."""
        if self._config.producer_settlement_store is None:
            return nullcontext()
        assert self._config.producer_run_binding is not None
        return self._config.producer_settlement_store.producer_run_binding_scope(
            self._config.producer_run_binding
        )

    def _stopping_state(self) -> dict[str, Any]:
        """Build stopping input from run counters and declared budget owners."""
        state = {
            "iteration": self._run_state.evaluation_iterations,
            "evaluation_iterations": self._run_state.evaluation_iterations,
            "generation_attempts": self._run_state.generation_attempts,
            "empty_generation_attempts": self._run_state.empty_generation_attempts,
            "best_objective": self._best_objective,
            "budget_spent": self._run_state.budget_spent,
        }
        state.update(self._run_state.budget_snapshot)
        if self._source_budget_snapshot.get("status") == "resolved":
            state["_source_budget_remaining_usd"] = self._source_budget_snapshot["remaining"]
        return state

    def _refresh_budget_snapshot(self, context: dict[str, Any]) -> None:
        """Capture one detached snapshot from the declared budget owner.

        The lifecycle owner never forwards the mutable evaluator context directly to
        stopping criteria.  Only keys explicitly requested by the criterion are
        copied into the run-owned snapshot, so both stopping checkpoints and the
        final report observe the same owner contract without creating a ledger.
        """
        required_keys = self._config.stopping.state_keys()
        self._run_state.budget_required = bool(required_keys)
        source_budget_key = "_source_budget_remaining_usd"
        context_required_keys = tuple(key for key in required_keys if key != source_budget_key)
        snapshot: dict[str, float] = {}
        for key in context_required_keys:
            if self._budget_store is not None and key == "cumulative_cost_usd":
                continue
            cost = _finite_cost_amount(context.get(key))
            if cost is not None:
                snapshot[key] = cost

        source_available = True
        if self._budget_store is None:
            self._source_budget_snapshot = {"status": "not_configured"}
            spent = snapshot.get("cumulative_cost_usd", next(iter(snapshot.values()), None))
        else:
            self._source_budget_snapshot = self._read_source_budget_snapshot()
            spent = (
                _finite_cost_amount(self._source_budget_snapshot.get("spent"))
                if self._source_budget_snapshot.get("status") == "resolved"
                else None
            )
            source_available = spent is not None
            if spent is not None and "cumulative_cost_usd" in required_keys:
                snapshot["cumulative_cost_usd"] = spent
        self._run_state.budget_snapshot = snapshot
        context_available = all(key in snapshot for key in context_required_keys)
        self._run_state.budget_available = (
            bool(required_keys) and context_available and source_available
        )
        self._run_state.budget_spent = spent if self._run_state.budget_available else None

    def _read_source_budget_snapshot(self) -> dict[str, Any]:
        """Reconcile provider and selected compute charges against one durable revision."""
        store = self._budget_store
        binding = self._budget_binding
        if store is None or binding is None:
            return {"status": "not_configured"}

        amounts: dict[str, Any] = {
            "status": "unavailable",
            "owner_identity": None,
            "run_binding": binding.model_dump(mode="json"),
        }
        try:
            from polisyos.scientist.orchestration.engine.budget import BudgetState

            owner_identity = store.settlement_owner_identity
            if (
                type(owner_identity) is not tuple
                or len(owner_identity) != 3
                or any(not isinstance(value, str) or not value.strip() for value in owner_identity)
            ):
                raise ValueError("settlement_owner_identity_not_established")
            amounts["owner_identity"] = owner_identity
            snapshot = store.snapshot_safe()
            budget_state = snapshot.state
            if type(budget_state) is not BudgetState:
                raise TypeError("budget_owner_returned_untyped_state")
            budget_key = f"nl-run:{binding.run_id}"
            limit = budget_state.limits.get(budget_key)
            if limit is None or limit.max_usd <= 0:
                raise ValueError("run_budget_limit_not_established")
            spent = budget_state.spent.get(budget_key, Decimal(0))
            reserved = budget_state.reserved.get(budget_key, Decimal(0))
            remaining = limit.max_usd - spent - reserved
            records = tuple(
                record
                for record in snapshot.producer_settlements.values()
                if record.run_binding == binding or record.key == budget_key
            )
            compute_records = tuple(
                record
                for record in snapshot.compute_reservations.values()
                if record.key == budget_key
            )
            amounts.update(
                budget_key=budget_key,
                ledger_revision=snapshot.revision,
                limit=limit.max_usd,
                spent=spent,
                reserved=reserved,
                remaining=remaining,
                event_count=len(records),
                event_status_counts=dict(Counter(record.status for record in records)),
                compute_event_count=len(compute_records),
                compute_event_status_counts=dict(
                    Counter(record.status for record in compute_records)
                ),
                compute_spent=None,
            )

            producer_spent = Decimal(0)
            for record in records:
                if record.run_binding != binding or record.key != budget_key:
                    raise ValueError("producer_event_scope_mismatch")
                if record.status != "committed" or record.amount is None:
                    raise ValueError("producer_event_settlement_unresolved")
                producer_spent += record.amount
            amounts["producer_spent"] = producer_spent

            compute_spent = Decimal(0)
            compute_receipt_refs: list[dict[str, Any]] = []
            compute_owner = self._paid_methodjob_executor
            for record in compute_records:
                if (
                    compute_owner is None
                    or record.selected_receipt_ref is None
                    or record.status != "settled"
                ):
                    raise ValueError("methodjob_compute_settlement_unresolved")
                receipt = compute_owner.read_settled_receipt(record)
                compute_spent += receipt.fixed_charge_usd
                compute_receipt_refs.append(record.selected_receipt_ref.model_dump(mode="json"))
            amounts["compute_spent"] = compute_spent
            amounts["compute_receipt_refs"] = compute_receipt_refs

            if spent != producer_spent + compute_spent:
                raise ValueError("producer_settlement_spend_disagrees_with_budget_owner")
            if (
                self._config.producer_settlement_store is not None
                and self._run_state.generation_attempts > 0
                and not records
            ):
                raise ValueError("producer_event_missing_after_search_work")
            if self._run_state.stage_b_evaluations > 0 and not (records or compute_records):
                raise ValueError("budget_event_missing_after_search_evaluation")
            amounts["status"] = "resolved"
        except Exception as exc:
            if self._paid_methodjob_executor is None and not amounts.get("compute_event_count"):
                amounts = {key: amounts[key] for key in ("status", "owner_identity", "run_binding")}
            amounts["reason_code"] = f"source_budget_{type(exc).__name__.lower()}"
        return amounts

    def _source_budget_telemetry(
        self, snapshot: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        """Project source-bound accounting values without exposing event payloads."""
        if snapshot is None:
            snapshot = self._source_budget_snapshot
        if snapshot.get("status") == "not_configured":
            return None
        payload = dict(snapshot)
        for key in ("limit", "spent", "reserved", "remaining", "producer_spent", "compute_spent"):
            value = payload.get(key)
            if isinstance(value, Decimal):
                payload[key] = str(value)
        if self._paid_methodjob_executor is not None and isinstance(
            owner_identity := payload.get("owner_identity"), tuple
        ):
            payload["owner_identity"] = list(owner_identity)
        return payload

    def _generate_candidates(
        self,
        iteration: int,
        initial_candidate: dict[str, Any] | None,
        context: dict[str, Any],
        max_candidates: int | None = None,
        pending: tuple[CandidateProposal, ...] = (),
    ) -> _GeneratedCandidates:
        if iteration == 0 and initial_candidate is not None:
            return [initial_candidate], None

        effective_context = context
        if self._diversity_enabled:
            try:
                from polisyos.scientist.methods.search.diversity import (
                    enrich_context_with_diversity,
                )
            except _IMPORT_ERRORS as exc:
                _search_degraded(
                    operation="enrich_diversity_context",
                    reason="optional_dependency_unavailable",
                    exc=exc,
                    details={"iteration": iteration},
                )
                effective_context = context
            else:
                try:
                    effective_context = enrich_context_with_diversity(context, self._history)
                except _SEARCH_DEGRADED_ERRORS as exc:
                    _search_degraded(
                        operation="enrich_diversity_context",
                        reason="diversity_context_failed",
                        exc=exc,
                        details={"iteration": iteration},
                    )
                    effective_context = context
        effective_context = self._build_generation_context(effective_context, iteration=iteration)

        # Adaptive batch sizing based on evaluation cost
        batch_size = max(1, int(self._config.batch_size))
        if self._history:
            durations = [h.duration_seconds for h in self._history if h.duration_seconds > 0]
            if durations:
                avg_duration = sum(durations) / len(durations)
                if avg_duration < 1.0:
                    batch_size = min(batch_size * 2, 16)
                elif avg_duration > 30.0:
                    batch_size = max(1, batch_size // 2)
        if max_candidates is not None:
            batch_size = min(batch_size, max_candidates)
        source_kwargs: dict[str, Any] = {}
        if pending:
            from polisyos.scientist.methods.search.strategies.adapter import StrategyAdapter

            if type(self._generator) is StrategyAdapter:
                source_kwargs["pending"] = pending
        generate_proposal = getattr(self._generator, "generate_proposal", None)
        generate_batch_proposals = getattr(self._generator, "generate_batch_proposals", None)
        if batch_size > 1 and callable(generate_batch_proposals):
            return self._call_candidate_source(
                generate_batch_proposals,
                effective_context,
                batch_size=batch_size,
                typed=True,
                source_kwargs=source_kwargs,
            )
        if callable(generate_proposal):
            return self._call_candidate_source(
                generate_proposal, effective_context, typed=True, source_kwargs=source_kwargs
            )
        generate_batch = getattr(self._generator, "generate_batch", None)
        if batch_size > 1 and callable(generate_batch):
            return self._call_candidate_source(
                generate_batch, effective_context, batch_size=batch_size
            )
        return self._call_candidate_source(self._generator.generate, effective_context)

    def _call_candidate_source(
        self,
        source: Callable[..., Any],
        context: dict[str, Any],
        *,
        batch_size: int | None = None,
        typed: bool = False,
        source_kwargs: dict[str, Any] | None = None,
    ) -> _GeneratedCandidates:
        args = (self._history, self._best_candidate, context)
        kwargs = source_kwargs or {}
        try:
            candidates = (
                [source(*args, **kwargs)]
                if batch_size is None
                else source(*args, batch_size, **kwargs)
            )
        except GenerationNotice as notice:
            if len(notice.candidates) > (batch_size or 1):
                raise ValueError("generation_notice_exceeds_requested_candidates") from notice
            if typed:
                self._admit_generated_proposals(notice.candidates)
            elif not all(isinstance(item, dict) for item in notice.candidates):
                raise TypeError("search_candidate_payload_required") from notice
            return list(notice.candidates), notice
        if typed:
            self._admit_generated_proposals(candidates)
        return candidates, None

    def _admit_generated_proposals(
        self, proposals: Sequence[dict[str, Any] | CandidateProposal]
    ) -> None:
        """Admit producer context only from the actual StrategyAdapter boundary."""
        from polisyos.scientist.methods.search.strategies.adapter import StrategyAdapter

        for proposal in proposals:
            if not isinstance(proposal, CandidateProposal):
                raise TypeError("search_candidate_proposal_required")
            if (
                proposal.strategy_context is not None
                and type(self._generator) is not StrategyAdapter
            ):
                raise ValueError("candidate_strategy_producer_unestablished")
            if (
                proposal.metadata
                or proposal.service_iteration is not None
                or proposal.service_request is not None
            ):
                raise ValueError("candidate_service_context_already_present")
            materialize_candidate_proposal(proposal)

    def _evaluate_candidate(
        self,
        candidate: dict[str, Any] | CandidateProposal,
        iteration: int,
        context: dict[str, Any],
    ) -> _EvaluationTransition:
        candidate_proposal = (
            deepcopy(candidate) if isinstance(candidate, CandidateProposal) else None
        )
        candidate = (
            materialize_candidate_proposal(candidate_proposal)
            if candidate_proposal is not None
            else deepcopy(candidate)
        )
        policy_candidate_hash(candidate_proposal or candidate)
        stage_a_ticket: str | None = None
        iter_start = datetime.now(UTC)
        is_sentinel = (
            self._sentinel_admission(candidate)
            if self._sentinel_admission is not None
            else extract_sentinel_metadata(candidate) is not None
        )

        stage_a_passed = True
        stage_a_score: float | None = None

        if self._config.enable_stage_a:
            self._stage_a_count += 1
            stage_a_result = invoke_candidate_evaluator(
                self._stage_a, deepcopy(candidate), context, candidate_proposal
            )
            if isinstance(stage_a_result, EvaluationBundle):
                stage_a_score = stage_a_result.objective_value
                stage_a_passed = stage_a_result.stage_a_passed
                stage_a_ticket = funnel_prior_ticket_id(
                    self._stage_a, self._stage_b, stage_a_result
                )
            else:
                stage_a_score, stage_a_passed = stage_a_result
            if not stage_a_passed:
                controller_logger.debug(
                    "Iteration %s: Stage A did not continue candidate (score=%s)",
                    iteration,
                    stage_a_score,
                )

        stage_b_result: dict[str, Any] | None = None
        objective_value: float | None = None
        score_status = ObjectiveScoreStatus.UNAVAILABLE
        score_assessment: ObjectiveScoreAssessment | None = None
        objective_details: list[ObjectiveValue] = []
        policy_evaluation = None
        policy_resolution = _PolicyEvaluationResolution(value=None, status="missing")
        policy_subject = (
            candidate_proposal is not None
            and candidate_proposal.strategy_context is not None
            and candidate_proposal.strategy_context.policy_schema
        )
        candidate_ref = evaluation_ref = None
        source_verified = False
        sim_results: dict[str, Any] | None = None
        iter_duration = 0.0

        if stage_a_passed:
            arbiter = self._config.resource_arbiter
            with arbiter.acquire("jax") if arbiter is not None else nullcontext():
                self._run_state.record_stage_b(sentinel=is_sentinel)
                stage_b_result = invoke_candidate_evaluator(
                    self._stage_b,
                    deepcopy(candidate),
                    context,
                    candidate_proposal,
                    prior_ticket_id=stage_a_ticket,
                )

            sim_results = stage_b_result.get("simulation_results", {})
            policy_resolution = self._resolve_policy_evaluation_with_status(
                candidate,
                stage_b_result,
                candidate_proposal=candidate_proposal,
            )
            policy_evaluation = policy_resolution.value
            try:
                self._validate_result_candidate_identity(
                    candidate, candidate_proposal, policy_evaluation, stage_b_result
                )
            except (TypeError, ValueError):
                # Evaluation happened: retain its failure and the real stage
                # counts, but do not update best, ranking or registry.
                self._run_state.policy_evaluation_errors += 1
                record = SearchIteration(
                    iteration=iteration,
                    candidate=deepcopy(candidate),
                    objective_value=None,
                    objective_details=[],
                    is_promising=False,
                    stage_a_passed=stage_a_passed,
                    stage_b_result=deepcopy(stage_b_result),
                    duration_seconds=(datetime.now(UTC) - iter_start).total_seconds(),
                    policy_evaluation_status="invalid",
                    policy_evaluation_error="candidate_identity_mismatch",
                    score_status=ObjectiveScoreStatus.INVALID,
                    candidate_proposal=candidate_proposal,
                )
                return _EvaluationTransition(
                    disposition=(
                        _EvaluationDisposition.SENTINEL
                        if is_sentinel
                        else _EvaluationDisposition.ORDINARY
                    ),
                    record=record,
                )
            candidate_ref, evaluation_ref, source_verified = self._resolve_policy_source(
                candidate_proposal, policy_evaluation, stage_b_result
            )
            policy_resolution = self._reconcile_policy_source(
                policy_resolution, policy_subject=policy_subject, source_verified=source_verified
            )
            if policy_resolution.status == "source_unverified":
                score_status = ObjectiveScoreStatus.NOT_ESTABLISHED
            else:
                obj_eval = evaluate_objective_with_owner_context(
                    self._config.objective,
                    sim_results,
                    owner_context=self._config.policy_source_store,
                )
                score_status = obj_eval.score_status
                score_assessment = obj_eval.score_assessment
                if score_status is ObjectiveScoreStatus.AVAILABLE:
                    if score_assessment_matches_source(
                        score_assessment,
                        sim_results,
                        owner_context=self._config.policy_source_store,
                    ):
                        objective_value = (
                            score_assessment.value if score_assessment is not None else None
                        )
                    else:
                        score_status = ObjectiveScoreStatus.NOT_ESTABLISHED
                if policy_resolution.status == "invalid" and objective_value is None:
                    score_status = ObjectiveScoreStatus.INVALID
                    score_assessment = None
                else:
                    objective_details = evaluate_objective_detailed_with_owner_context(
                        self._config.objective,
                        sim_results,
                        owner_context=self._config.policy_source_store,
                    )
            if policy_resolution.status == "invalid":
                self._run_state.policy_evaluation_errors += 1

        score_admission = reconcile_objective_score_assessment(
            score_assessment,
            sim_results,
            reported_status=score_status,
            reported_value=objective_value,
            owner_context=self._config.policy_source_store,
        )
        score_status = score_admission.status
        iter_duration = (datetime.now(UTC) - iter_start).total_seconds()
        policy_score_allowed = _policy_result_allows_score(policy_resolution.status, stage_b_result)
        record = SearchIteration(
            iteration=iteration,
            candidate=deepcopy(candidate),
            objective_value=objective_value,
            objective_details=deepcopy(objective_details),
            is_promising=stage_a_passed
            and policy_score_allowed
            and (policy_evaluation is None or policy_evaluation.feasible)
            and (stage_b_result or {}).get("feedback", {}).get("verdict") == "APPROVE"
            and score_status is ObjectiveScoreStatus.AVAILABLE
            and selected_score_admission_status(
                score_assessment,
                sim_results,
                owner_context=self._config.policy_source_store,
            )
            is ObjectiveScoreStatus.AVAILABLE,
            stage_a_passed=stage_a_passed,
            stage_b_result=deepcopy(stage_b_result),
            duration_seconds=iter_duration,
            policy_evaluation=deepcopy(policy_evaluation),
            policy_evaluation_status=policy_resolution.status,
            policy_evaluation_error=policy_resolution.reason,
            score_status=score_status,
            score_assessment=score_assessment,
            score_admission=score_admission,
            candidate_proposal=candidate_proposal,
            candidate_ref=candidate_ref,
            evaluation_ref=evaluation_ref,
        )
        if not is_sentinel and self._diversity_tracker is not None:
            self._diversity_tracker.record_iteration(candidate)
        if not is_sentinel and policy_resolution.status != "invalid":
            if policy_evaluation is not None and not source_verified:
                self._record_candidate_only_evaluation(
                    candidate,
                    candidate_proposal,
                    policy_evaluation,
                    candidate_ref,
                    evaluation_ref,
                )
            if (
                policy_score_allowed
                and record.score_status is ObjectiveScoreStatus.AVAILABLE
                and record.objective_value is not None
            ):
                next_best = (
                    deepcopy(candidate) if record.objective_value < self._best_objective else None
                )
                self._update_policy_or_legacy_frontier(
                    candidate=candidate,
                    objective_details=objective_details,
                    policy_evaluation=policy_evaluation,
                    stage_b_result=stage_b_result,
                    candidate_proposal=candidate_proposal,
                )
                if next_best is not None:
                    self._best_objective = record.objective_value
                    self._best_candidate = next_best
        return _EvaluationTransition(
            disposition=(
                _EvaluationDisposition.SENTINEL if is_sentinel else _EvaluationDisposition.ORDINARY
            ),
            record=record,
        )

    def _build_generation_context(
        self,
        context: dict[str, Any],
        *,
        iteration: int,
    ) -> dict[str, Any]:
        enriched = dict(context)
        best_candidate = self._best_candidate
        best_objective = self._best_objective
        if best_candidate is None and best_objective == float("inf"):
            best_objective = None
        enriched["search_state"] = {
            "iteration": int(iteration),
            "history_length": len(self._history),
            "current_best_candidate": best_candidate,
            "current_best_objective": best_objective,
        }
        if self._history:
            enriched["last_stage_b_result"] = self._history[-1].stage_b_result
        lesson_hints = self._build_lesson_hints(enriched)
        if "lesson_registry" in enriched or "lesson_query" in enriched:
            enriched.pop("lesson_registry", None)
            enriched.pop("lesson_query", None)
            enriched.pop("lesson_hints", None)
        if lesson_hints:
            enriched["lesson_hints"] = lesson_hints
        try:
            from polisyos.scientist.methods.autotune.execution_plan import (
                build_execution_plan_generation_context,
            )
        except _IMPORT_ERRORS as exc:
            _search_degraded(
                operation="build_generation_context",
                reason="execution_plan_context_unavailable",
                exc=exc,
                details={"iteration": iteration},
            )
            return enriched

        try:
            execution_plan_context = build_execution_plan_generation_context(
                history=self._history,
                current_best=self._best_candidate,
                context=enriched,
            )
        except _SEARCH_DEGRADED_ERRORS as exc:
            _search_degraded(
                operation="build_generation_context",
                reason="execution_plan_context_failed",
                exc=exc,
                details={"iteration": iteration},
            )
            return enriched

        if execution_plan_context.get("execution_plan_topology_mutation_payload"):
            enriched.update(execution_plan_context)
        return enriched

    def _build_lesson_hints(self, context: dict[str, Any]) -> list[dict[str, Any]]:
        lesson_registry = context.get("lesson_registry")
        if lesson_registry is None:
            return []
        try:
            from polisyos.scientist.methods.search.lessons import LessonQuery
            from polisyos.scientist.methods.search.transfer_context import lesson_hint_payload

            query, transfer_context = LessonQuery.for_search_context(context)
            if hasattr(lesson_registry, "query_with_transfer"):
                cards = lesson_registry.query_with_transfer(query, target_context=transfer_context)
                return [lesson_hint_payload(card) for card in cards]
            if context.get("lesson_query") is None and hasattr(lesson_registry, "top_patterns"):
                return [
                    {
                        "summary": pattern.summary,
                        "failure_type": pattern.failure_type,
                        "remediation_hint": pattern.remediation_hint,
                        "trust_level": (
                            pattern.trust_level.value
                            if hasattr(pattern.trust_level, "value")
                            else str(pattern.trust_level)
                        ),
                        "provenance_weight": float(
                            getattr(pattern, "provenance_weight", 1.0) or 0.0
                        ),
                        "domain": getattr(pattern, "domain", "general"),
                        "task_family": getattr(pattern, "task_family", "policy"),
                    }
                    for pattern in lesson_registry.top_patterns(limit=3)
                ]
        except (*_IMPORT_ERRORS, *_SEARCH_DEGRADED_ERRORS) as exc:
            _search_degraded(
                operation="build_lesson_hints",
                reason="lesson_hint_generation_failed",
                exc=exc,
            )
        return []

    def _resolve_policy_evaluation(
        self,
        candidate: dict[str, Any],
        stage_b_result: dict[str, Any] | None,
    ) -> PolicyEvaluationVector | None:
        """Resolve a typed evaluation while preserving the legacy private API."""
        resolution = self._resolve_policy_evaluation_with_status(candidate, stage_b_result)
        return cast("PolicyEvaluationVector | None", resolution.value)

    def _resolve_policy_evaluation_with_status(
        self,
        candidate: dict[str, Any],
        stage_b_result: dict[str, Any] | None,
        *,
        candidate_proposal: CandidateProposal | None = None,
    ) -> _PolicyEvaluationResolution:
        """Resolve typed evaluation input without conflating absent and invalid data."""
        if not stage_b_result:
            return _PolicyEvaluationResolution(value=None, status="missing")

        typed_vector_present = "policy_evaluation" in stage_b_result
        typed_bundle_present = (
            "policy_evaluation_bundle" in stage_b_result
            or "_policy_evaluation_bundle" in stage_b_result
        )
        if not typed_vector_present and not typed_bundle_present:
            return _PolicyEvaluationResolution(value=None, status="missing")

        try:
            from polisyos.scientist.policy_design.objectives import (
                PolicyEvaluationBundle,
                _normalize_policy_evaluation_vector,
            )
            from polisyos.scientist.policy_design.schema import PolicyCandidateSchema
        except _IMPORT_ERRORS as exc:
            _search_degraded(
                operation="resolve_policy_evaluation",
                reason="policy_objective_stack_unavailable",
                exc=exc,
            )
            return _PolicyEvaluationResolution(
                value=None,
                status="invalid",
                reason="policy_objective_stack_unavailable",
            )

        if typed_vector_present:
            raw_vector = stage_b_result.get("policy_evaluation")
            try:
                return _PolicyEvaluationResolution(
                    value=_normalize_policy_evaluation_vector(raw_vector, allow_mapping=True),
                    status="valid",
                )
            except _SEARCH_DEGRADED_ERRORS as exc:
                _search_degraded(
                    operation="resolve_policy_evaluation",
                    reason="policy_evaluation_parse_failed",
                    exc=exc,
                )
                return _PolicyEvaluationResolution(
                    value=None, status="invalid", reason="policy_evaluation_parse_failed"
                )

        objective_stack = self._config.policy_objective_stack
        if objective_stack is None:
            return _PolicyEvaluationResolution(
                value=None,
                status="invalid",
                reason="policy_evaluation_stack_unavailable",
            )

        bundle_field = (
            "policy_evaluation_bundle"
            if "policy_evaluation_bundle" in stage_b_result
            else "_policy_evaluation_bundle"
        )
        raw_bundle = stage_b_result[bundle_field]
        if raw_bundle is None:
            return _PolicyEvaluationResolution(
                value=None,
                status="invalid",
                reason="policy_evaluation_bundle_missing",
            )
        try:
            if isinstance(raw_bundle, PolicyEvaluationBundle):
                bundle = raw_bundle
            else:
                if hasattr(raw_bundle, "model_dump"):
                    raw_bundle = raw_bundle.model_dump(mode="python")
                bundle = PolicyEvaluationBundle.model_validate(raw_bundle)
        except _SEARCH_DEGRADED_ERRORS as exc:
            _search_degraded(
                operation="resolve_policy_evaluation",
                reason="policy_evaluation_bundle_parse_failed",
                exc=exc,
            )
            return _PolicyEvaluationResolution(
                value=None,
                status="invalid",
                reason="policy_evaluation_bundle_parse_failed",
            )

        bound_policy_candidate = None
        if (
            candidate_proposal is not None
            and candidate_proposal.strategy_context is not None
            and candidate_proposal.strategy_context.policy_schema
        ):
            materialize_candidate_proposal(candidate_proposal)
            bound_policy_candidate = PolicyCandidateSchema.model_validate(
                candidate_proposal.strategy_context.subject
            )
            if (
                bundle.candidate is not None
                and bundle.candidate.candidate_hash() != bound_policy_candidate.candidate_hash()
            ):
                return _PolicyEvaluationResolution(
                    value=None, status="invalid", reason="policy_bundle_candidate_mismatch"
                )
            if bundle.candidate is None:
                bundle = bundle.model_copy(update={"candidate": bound_policy_candidate})

        if bundle.candidate is None:
            candidate_schema = stage_b_result.get("_policy_candidate_schema") or stage_b_result.get(
                "policy_candidate"
            )
            if isinstance(candidate_schema, PolicyCandidateSchema):
                bundle = bundle.model_copy(update={"candidate": candidate_schema})
            else:
                try:
                    if hasattr(candidate_schema, "model_dump"):
                        candidate_payload = candidate_schema.model_dump(mode="python")
                    else:
                        candidate_payload = candidate_schema
                    if isinstance(candidate_payload, dict):
                        bundle = bundle.model_copy(
                            update={
                                "candidate": PolicyCandidateSchema.model_validate(candidate_payload)
                            }
                        )
                except _SEARCH_DEGRADED_ERRORS as exc:
                    _search_degraded(
                        operation="resolve_policy_evaluation",
                        reason="policy_candidate_parse_failed",
                        exc=exc,
                    )
            if (
                bundle.candidate is None
                and isinstance(candidate, dict)
                and "trinity_bundle" in candidate
            ):
                try:
                    bundle = bundle.model_copy(
                        update={"candidate": PolicyCandidateSchema.model_validate(candidate)}
                    )
                except _SEARCH_DEGRADED_ERRORS as exc:
                    _search_degraded(
                        operation="resolve_policy_evaluation",
                        reason="policy_candidate_validation_failed",
                        exc=exc,
                    )

        if (
            bound_policy_candidate is None
            and bundle.candidate is not None
            and candidate_proposal is None
        ):
            try:
                if candidate_payloads_equal(
                    candidate, bundle.candidate.model_dump(mode="json", exclude_none=True)
                ):
                    bound_policy_candidate = bundle.candidate
            except (TypeError, ValueError):
                pass

        try:
            evaluation = objective_stack.evaluate(bundle)
            try:
                normalized = _normalize_policy_evaluation_vector(evaluation)
            except TypeError as exc:
                _search_degraded(
                    operation="resolve_policy_evaluation",
                    reason="objective_stack_returned_untyped_result",
                    exc=exc,
                )
                return _PolicyEvaluationResolution(
                    value=None,
                    status="invalid",
                    reason="objective_stack_returned_untyped_result",
                )
            except _SEARCH_DEGRADED_ERRORS as exc:
                _search_degraded(
                    operation="resolve_policy_evaluation",
                    reason="objective_stack_returned_invalid_vector",
                    exc=exc,
                )
                return _PolicyEvaluationResolution(
                    value=None,
                    status="invalid",
                    reason="objective_stack_returned_invalid_vector",
                )
            if bound_policy_candidate is None:
                return _PolicyEvaluationResolution(
                    value=None, status="invalid", reason="policy_bundle_subject_unbound"
                )
            identity = policy_candidate_hash(candidate_proposal or candidate)
            supplied = normalized.metadata.get("candidate_hash")
            if supplied not in (None, "", identity):
                return _PolicyEvaluationResolution(
                    value=None, status="invalid", reason="policy_bundle_candidate_mismatch"
                )
            normalized = normalized.model_copy(
                update={"metadata": {**normalized.metadata, "candidate_hash": identity}}
            )
            return _PolicyEvaluationResolution(value=normalized, status="valid")
        except _SEARCH_DEGRADED_ERRORS as exc:
            _search_degraded(
                operation="resolve_policy_evaluation",
                reason="objective_stack_evaluation_failed",
                exc=exc,
            )
            return _PolicyEvaluationResolution(
                value=None,
                status="invalid",
                reason="objective_stack_evaluation_failed",
            )

    def _resolve_policy_source(
        self,
        proposal: CandidateProposal | None,
        evaluation: PolicyEvaluationVector | None,
        stage_b_result: dict[str, Any],
    ) -> tuple[Any | None, Any | None, bool]:
        from polisyos.scientist.methods.search.pareto_registry import (
            verify_policy_evaluation_source,
        )

        def ref(value: Any) -> ArtifactRef | None:
            if value is None:
                return None
            try:
                return ArtifactRef.model_validate(value)
            except (TypeError, ValueError):
                return None

        candidate_ref = ref(stage_b_result.get("candidate_ref"))
        evaluation_ref = ref(stage_b_result.get("policy_evaluation_ref"))
        store = self._config.policy_source_store
        if store is None and self._config.pareto_registry is not None:
            store = self._config.pareto_registry._source_store
        return (
            candidate_ref,
            evaluation_ref,
            verify_policy_evaluation_source(
                store, proposal, evaluation, candidate_ref, evaluation_ref
            ),
        )

    @staticmethod
    def _reconcile_policy_source(
        resolution: _PolicyEvaluationResolution,
        *,
        policy_subject: bool,
        source_verified: bool,
    ) -> _PolicyEvaluationResolution:
        """Keep parse failure distinct from the authority of a well-formed result."""
        if (
            resolution.status != "invalid"
            and (policy_subject or resolution.value is not None)
            and not source_verified
        ):
            return _PolicyEvaluationResolution(
                value=resolution.value,
                status="source_unverified",
                reason="policy_evaluation_source_unverified",
            )
        return resolution

    def _record_candidate_only_evaluation(
        self,
        candidate: dict[str, Any],
        proposal: CandidateProposal | None,
        evaluation: PolicyEvaluationVector,
        candidate_ref: Any | None,
        evaluation_ref: Any | None,
        *,
        service_claim: _ServiceProposal | None = None,
    ) -> None:
        registry = self._config.pareto_registry
        if registry is None:
            return
        from polisyos.scientist.methods.search.transfer_context import resolve_transfer_context

        transfer = resolve_transfer_context(candidate=candidate, fallback_run_id=self._search_id)
        candidate_hash = policy_candidate_hash(proposal or candidate)
        if service_claim is not None:
            service_claim.status = "publication_unconfirmed"
        registry.update(
            self._search_id,
            candidate_hash=candidate_hash,
            evaluation=evaluation,
            candidate_ref=candidate_ref,
            evaluation_ref=evaluation_ref,
            seed_payload=dict(candidate),
            candidate_proposal=proposal,
            seed_only=True,
            transfer_context=transfer,
        )

    def _update_policy_or_legacy_frontier(
        self,
        *,
        candidate: dict[str, Any],
        objective_details: list[ObjectiveValue],
        policy_evaluation: PolicyEvaluationVector | None,
        stage_b_result: dict[str, Any] | None,
        candidate_proposal: CandidateProposal | None = None,
        service_claim: _ServiceProposal | None = None,
    ) -> None:
        registry = self._config.pareto_registry
        source_results = (
            stage_b_result.get("simulation_results") if isinstance(stage_b_result, dict) else None
        )
        vector_is_reconciled = (
            policy_evaluation is not None
            and policy_evaluation.score_assessment_matches_channels(
                source_results if isinstance(source_results, dict) else None
            )
        )
        if policy_evaluation is not None and vector_is_reconciled and registry is not None:
            try:
                from polisyos.scientist.methods.search.transfer_context import (
                    resolve_transfer_context,
                )
            except _IMPORT_ERRORS as exc:
                _search_degraded(
                    operation="update_frontier",
                    reason="transfer_context_unavailable",
                    exc=exc,
                )
                transfer_context = None
            else:
                transfer_context = resolve_transfer_context(
                    candidate=candidate, fallback_run_id=self._search_id
                )
            candidate_hash = self._policy_candidate_hash(
                candidate=candidate,
                policy_evaluation=policy_evaluation,
                stage_b_result=stage_b_result or {},
                candidate_proposal=candidate_proposal,
            )
            if service_claim is not None:
                # Registry update may persist before projection returns; leave the claim
                # unconfirmed unless the caller finishes its local commit.
                service_claim.status = "publication_unconfirmed"
            registry.update(
                self._search_id,
                candidate_hash=candidate_hash,
                evaluation=policy_evaluation,
                candidate_id=policy_evaluation.candidate_id,
                candidate_ref=(stage_b_result or {}).get("candidate_ref"),
                evaluation_ref=(stage_b_result or {}).get("policy_evaluation_ref"),
                policy_family=(str(policy_evaluation.metadata.get("policy_family") or "") or None),
                promotion_metadata={
                    "iteration": len(self._history),
                    "feedback": dict((stage_b_result or {}).get("feedback", {})),
                },
                seed_payload=dict(candidate),
                candidate_proposal=candidate_proposal,
                task_family=(
                    transfer_context.task_family if transfer_context is not None else None
                ),
                domain=(transfer_context.domain if transfer_context is not None else None),
                transfer_context=transfer_context,
                objective_basis_by_view=(self._config.pareto_objective_basis_by_view or None),
            )
            from polisyos.scientist.methods.search.pareto_registry import ParetoView

            projection = registry.get_snapshot(
                self._search_id, transfer_context=transfer_context
            ).project_view(ParetoView.GLOBAL_FEASIBLE)
            frontier = registry.as_legacy_frontier_payload(
                self._search_id, transfer_context=transfer_context
            )
            self._run_state.pareto_projection = projection
            self._pareto_front = frontier
            return

        if objective_details:
            self._update_pareto_front(candidate, objective_details, candidate_proposal)

    @staticmethod
    def _validate_result_candidate_identity(
        candidate: dict[str, Any],
        candidate_proposal: CandidateProposal | None,
        policy_evaluation: PolicyEvaluationVector | None,
        stage_b_result: dict[str, Any],
    ) -> str:
        metadata_hash = (
            policy_evaluation.metadata.get("candidate_hash") if policy_evaluation else None
        )
        explicit_hash = stage_b_result.get("candidate_hash")
        return policy_candidate_hash(
            candidate_proposal or candidate,
            metadata_hash=metadata_hash,
            explicit_hash=explicit_hash,
        )

    @staticmethod
    def _policy_candidate_hash(
        *,
        candidate: dict[str, Any],
        policy_evaluation: PolicyEvaluationVector,
        stage_b_result: dict[str, Any],
        candidate_proposal: CandidateProposal | None = None,
    ) -> str:
        metadata_hash = policy_evaluation.metadata.get("candidate_hash")
        if metadata_hash is not None and not isinstance(metadata_hash, str):
            raise ValueError("candidate_identity_supplied_hash_invalid")
        explicit = stage_b_result.get("candidate_hash")
        if explicit is not None and not isinstance(explicit, str):
            raise ValueError("candidate_identity_supplied_hash_invalid")
        return policy_candidate_hash(
            candidate_proposal or candidate,
            metadata_hash=metadata_hash,
            explicit_hash=explicit,
        )

    def _update_pareto_front(
        self,
        candidate: dict[str, Any],
        objectives: list[ObjectiveValue],
        candidate_proposal: CandidateProposal | None = None,
    ) -> None:
        """Update the Pareto front with a new candidate if non-dominated."""
        points = update_legacy_pareto_front(
            self._pareto_points,
            candidate=candidate,
            objectives=objectives,
            cap=100,
            proposal=candidate_proposal,
        )
        frontier = [point.as_payload() for point in points]
        self._pareto_points = points
        self._pareto_front = frontier

    @staticmethod
    def _dominates(a: list[float], b: list[float]) -> bool:
        """Return True if *a* dominates *b* (all <= and at least one <)."""
        return dominates(a, b)

    def _to_history_dict(self, iteration: SearchIteration) -> dict[str, Any]:
        """Expose objective values to stopping rules only after source reconciliation."""
        policy_score_allowed = _policy_result_allows_score(
            iteration.policy_evaluation_status, iteration.stage_b_result
        )
        score_status = iteration.score_status
        if not policy_score_allowed:
            score_status = (
                ObjectiveScoreStatus.INVALID
                if iteration.policy_evaluation_status == "invalid"
                else ObjectiveScoreStatus.NOT_ESTABLISHED
            )
        record = {
            "iteration": iteration.iteration,
            "score_status": score_status.value,
            "score_admission": (
                None
                if not policy_score_allowed or iteration.score_admission is None
                else iteration.score_admission.to_surface_payload()
            ),
            "is_promising": iteration.is_promising,
            "stage_a_passed": iteration.stage_a_passed,
        }
        if (
            score_status is ObjectiveScoreStatus.AVAILABLE
            and iteration.score_assessment is not None
            and score_assessment_matches_source(
                iteration.score_assessment,
                iteration.stage_b_result,
                owner_context=self._config.policy_source_store,
            )
        ):
            record["objective_value"] = iteration.score_assessment.value
        return record

    def run_portfolio_search(
        self,
        *,
        portfolio: Any,
        evaluator: Callable[[Any, dict[str, Any]], Any],
        mode: str = "enumerate",
        max_evaluations: int = 100,
        base_benefits: dict[str, float] | None = None,
        initial_context: dict[str, Any] | None = None,
        enumeration_limit: int | None = None,
        search_profile: PortfolioSearchProfile | None = None,
        evaluation_basis: str | None = None,
        evaluation_execution: Literal[
            "not_established", "caller_asserted_pure"
        ] = "not_established",
        paid_owner: PortfolioPaidEvaluationOwner | None = None,
        continuation: PortfolioSearchCursor | None = None,
        checkpoint_store: ArtifactStore | None = None,
        continuation_ref: ArtifactRef | None = None,
        checkpoint_read_limits: CoreJsonReadLimits | None = None,
    ) -> PortfolioSearchResults:
        """Rank exploratory combinations only, without a policy recommendation.

        Returns a list-compatible result with a report recording search coverage.
        Continuation requires a stable evaluation basis and remains a candidate.
        The paid owner accounts for one fixed local charge per outer callback; it
        does not establish the callback's provider cost or individual sends.
        """

        from polisyos.scientist.methods.search.portfolio import (
            DEFAULT_PORTFOLIO_SEARCH_PROFILE,
            PortfolioCheckpointWriteError,
            PortfolioCombination,
            PortfolioEvaluationResult,
            PortfolioSearchMode,
            PortfolioSearchResults,
            PortfolioSearchSpace,
            PortfolioSearchUnsupportedError,
            PortfolioSweep,
            PortfolioSweepConfig,
            read_portfolio_sweep_page,
            save_portfolio_sweep_page,
        )
        from polisyos.scientist.methods.search.portfolio_paid import PortfolioPaidEvaluationOwner

        # Resumable searches bind the actual complete context, not a label
        # supplied by the caller. Isolate it from later outside mutation while
        # retaining the historical unbound behavior for legacy calls.
        context = (
            deepcopy(initial_context or {})
            if evaluation_basis is not None
            else dict(initial_context or {})
        )
        base = dict(base_benefits or {})
        if type(max_evaluations) is not int or max_evaluations < 1:
            raise ValueError("portfolio max_evaluations must be a positive integer")
        if paid_owner is not None and (
            type(paid_owner) is not PortfolioPaidEvaluationOwner
            or evaluation_execution != "not_established"
            or not evaluation_basis
        ):
            raise ValueError("portfolio paid execution requires a selected owner and basis")
        if self._budget_store is not None:
            raise ValueError("portfolio paid execution requires a live producer ownership bridge")
        selected_execution = (
            "durable_paid_owner" if paid_owner is not None else evaluation_execution
        )
        if checkpoint_store is not None and not evaluation_basis:
            raise ValueError("portfolio checkpoint requires an evaluation basis")
        if checkpoint_store is not None and selected_execution not in (
            "caller_asserted_pure",
            "durable_paid_owner",
        ):
            raise ValueError(
                "portfolio checkpoint requires caller-asserted pure evaluation or a paid owner"
            )
        if continuation_ref is not None:
            if (
                checkpoint_store is None
                or checkpoint_read_limits is None
                or continuation is not None
            ):
                raise ValueError(
                    "portfolio continuation ref requires one selected store and read profile"
                )
            previous = read_portfolio_sweep_page(
                cast("CoreJSONArtifactBoundedMemberReader", checkpoint_store),
                continuation_ref,
                limits=checkpoint_read_limits,
            )
            if previous.next_cursor is None:
                raise ValueError("portfolio saved page has no continuation")
            continuation = previous.next_cursor

        search_mode = PortfolioSearchMode(mode)
        if checkpoint_store is not None and search_mode is not PortfolioSearchMode.ENUMERATE:
            raise ValueError("portfolio checkpoint requires enumeration mode")
        evaluations_attempted = 0

        def record_refusal(exc: PortfolioSearchUnsupportedError) -> None:
            portfolio_id = str(getattr(portfolio, "portfolio_id", "portfolio"))
            reason = ",".join(exc.reasons)
            helper = getattr(self._metrics, "record_portfolio_search", None)
            if callable(helper):
                helper(
                    portfolio_id=portfolio_id,
                    combinations_evaluated=evaluations_attempted,
                    best_objective=None,
                )
            else:
                counter = getattr(self._metrics, "portfolio_combinations_evaluated", None)
                if counter is not None and hasattr(counter, "add"):
                    counter.add(evaluations_attempted, {"portfolio_id": portfolio_id})
            degraded = getattr(self._metrics, "record_degraded_path", None)
            if callable(degraded):
                degraded(
                    component="scientist_search",
                    operation="portfolio_search",
                    reason=reason,
                    error_type=type(exc).__name__,
                )
            controller_logger.warning("Portfolio search refused for {} ({})", portfolio_id, reason)

        try:
            sweep_config = PortfolioSweepConfig(
                portfolio=portfolio,
                combination_mode=search_mode,
                max_combinations=max_evaluations,
                enumeration_limit=enumeration_limit,
                search_profile=(
                    search_profile
                    if search_profile is not None
                    else DEFAULT_PORTFOLIO_SEARCH_PROFILE
                ),
                base_benefits=base,
                evaluation_basis=evaluation_basis,
                evaluation_context=context if evaluation_basis is not None else None,
                evaluation_execution=selected_execution,
                paid_owner_ref=paid_owner.binding_ref if paid_owner is not None else None,
            )
            search_space = PortfolioSearchSpace(
                portfolio, enumeration_limit=sweep_config.applied_enumeration_limit
            )
            if search_space.unsupported_reasons:
                raise PortfolioSearchUnsupportedError(search_space.unsupported_reasons)

            def require_current_definition() -> None:
                reasons = search_space.unsupported_reasons
                if reasons:
                    raise PortfolioSearchUnsupportedError(reasons)

            def evaluate(combination: PortfolioCombination) -> PortfolioEvaluationResult:
                nonlocal evaluations_attempted
                require_current_definition()
                evaluations_attempted += 1
                raw = evaluator(combination, context)
                require_current_definition()
                if isinstance(raw, PortfolioEvaluationResult):
                    return raw
                if isinstance(raw, dict):
                    if "objective_value" not in raw:
                        raise ValueError("portfolio evaluator omitted objective_value")
                    return PortfolioEvaluationResult(
                        combination=combination, objective_value=raw["objective_value"], metrics=raw
                    )
                return PortfolioEvaluationResult(combination=combination, objective_value=raw)

            report = PortfolioSweep(sweep_config).run(
                evaluate, continuation=continuation, paid_owner=paid_owner
            )
            if (
                not report.all_results
                and report.coverage_reasons
                and all(reason.startswith("portfolio_") for reason in report.coverage_reasons)
            ):
                raise PortfolioSearchUnsupportedError(report.coverage_reasons)
            results = PortfolioSearchResults(report)
            require_current_definition()
            if checkpoint_store is not None:
                try:
                    results.checkpoint_ref = save_portfolio_sweep_page(checkpoint_store, report)
                except Exception as exc:
                    raise PortfolioCheckpointWriteError(report) from exc
        except PortfolioSearchUnsupportedError as exc:
            record_refusal(exc)
            raise

        results.sort(key=lambda item: item.objective_value, reverse=True)

        portfolio_id = str(getattr(portfolio, "portfolio_id", "portfolio"))
        helper = getattr(self._metrics, "record_portfolio_search", None)
        if callable(helper):
            helper(
                portfolio_id=portfolio_id,
                combinations_evaluated=evaluations_attempted,
                best_objective=(float(results[0].objective_value) if results else None),
            )
        else:
            counter = getattr(self._metrics, "portfolio_combinations_evaluated", None)
            if counter is not None and hasattr(counter, "add"):
                counter.add(evaluations_attempted, {"portfolio_id": portfolio_id})
            gauge = getattr(self._metrics, "portfolio_best_objective", None)
            if results and gauge is not None and hasattr(gauge, "set"):
                gauge.set(float(results[0].objective_value), {"portfolio_id": portfolio_id})

        return results


__all__: list[str] = []
