"""Prepare a candidate interpretation without starting an NL run or fetching data."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field

from polisyos.core.artifacts import ArtifactRef
from polisyos.core.contracts import NaturalLanguageRunRequest
from polisyos.runtime.quality.design_problem import DesignProblemAuthorityError
from polisyos.runtime.quality.framing_case import (
    FramingAnswer,
    FramingAnswerRecord,
    FramingCaseContext,
    candidate_targets,
    framing_compiler_output_sha256,
    framing_compiler_turn_sha256,
)
from polisyos.runtime.quality.problem_framing import (
    FRAMING_CONTEXT_KEY,
    FramingOption,
    FramingPopulation,
    FramingUnknown,
    ProblemFramingDraft,
    ProblemFramingReadback,
    ProblemFramingRepository,
    ProblemFramingSelectionRequest,
    ProblemFramingSubmission,
)
from polisyos.scientist import SimulatedGatewayLLMClient, is_llm_simulation_mode_enabled

from .framing_live import FramingLiveProfile, framing_compiler_context
from .nl_pipeline import build_design_problem_from_nl_request

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager

    from polisyos.runtime.http.services.framing_proposal_store import FramingProposalStore


class FramingProposalRequest(BaseModel):
    """Submit the exact words of a new question or an edit to the current case."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    case_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,100}$")
    question: str = Field(min_length=1, max_length=2000, pattern=r"\S")
    language: str = Field(pattern=r"^[a-z]{2,8}(?:-[a-zA-Z0-9]{1,8}){0,3}$")
    previous_revision_ref: ArtifactRef | None = None


def _digest(value: object) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + sha256(raw.encode()).hexdigest()


def _drafts(case: FramingCaseContext) -> tuple[ProblemFramingDraft, ...]:
    problem = case.compiled_problem
    question = problem.nl_provenance.raw_request
    alternatives = case.targets
    questions: list[FramingUnknown] = []
    if len(alternatives) > 1:
        questions.append(
            FramingUnknown(
                unknown_id="percent_interpretation",
                question="Does the change mean a relative percentage or percentage points?",
                next_work="Choose one interpretation before comparing policies.",
                resolution_kind="user_choice",
                hard=True,
                allow_refusal=True,
                options=tuple(
                    FramingOption(
                        option_id=t.option_id,
                        label=(
                            "Relative change"
                            if t.option_id == "relative_percent_change"
                            else "Percentage points"
                        ),
                        action_effect=f"Target {t.target_percent:f}% from {t.baseline_percent:f}%.",
                        admissibility_effect="Requires an explicit interpretation.",
                        affected_group_effect="Population unchanged.",
                        cost_effect="Cost unknown until evaluated.",
                    )
                    for t in alternatives
                ),
            )
        )
    needs = problem.evidence_acquisition_needs.needs
    # A refusal binds to one need. Keep singleton proposals compatible and
    # give each need a stable, bounded identifier regardless of response order.
    for need in sorted(needs, key=lambda row: row.need_id):
        questions.append(
            FramingUnknown(
                unknown_id=(
                    "outcome_evidence"
                    if len(needs) == 1
                    else f"evidence_{sha256(need.need_id.encode()).hexdigest()}"
                ),
                question=need.question,
                next_work="Verify the measurement against an independent source.",
                resolution_kind="external_fact",
                evidence_need_id=need.need_id,
                hard=False,
            )
        )
    frames: list[ProblemFramingDraft] = []
    for target in alternatives or (None,):
        direction = (
            problem.outcome_of_interest.direction
            if target is None
            else "maximize"
            if target.direction == "increase"
            else "minimize"
        )
        description = (
            question
            if target is None
            else f"{target.baseline_percent:f}% → {target.target_percent:f}%"
        )
        frames.append(
            ProblemFramingDraft(
                frame_id=target.option_id if target is not None else "current_request",
                source_excerpt=question,
                problem_statement=description,
                domain=problem.domain,
                objectives=tuple(
                    item.model_copy(update={"description": description, "direction": direction})
                    for item in problem.objectives
                ),
                constraints=tuple(problem.constraints),
                target_population=tuple(
                    FramingPopulation(
                        population_id=item.stakeholder_id,
                        name=item.name,
                        eligibility="Unspecified in the submitted question.",
                    )
                    for item in problem.stakeholders
                    if item.role == "beneficiary"
                ),
                jurisdiction_time=problem.jurisdiction_time,
                outcome=problem.outcome_of_interest.model_copy(update={"direction": direction}),
                measurement_version=(
                    "local_candidate_v1"
                    if case.producer_kind == "local_simulation"
                    else "gateway_candidate_v1"
                ),
                candidate_lever_space=problem.candidate_lever_space,
                evidence_needs=tuple(needs),
                unknowns=tuple(questions),
            )
        )
    return tuple(frames)


async def _compile_proposal(
    body: FramingProposalRequest,
    *,
    actor_subject: str,
    live_profile: FramingLiveProfile | None = None,
    request_key: str = "",
    recipient_guard: Callable[[], AbstractContextManager[Callable[[], None]]] | None = None,
) -> ProblemFramingSubmission:
    if live_profile is not None:
        if is_llm_simulation_mode_enabled():
            raise DesignProblemAuthorityError("framing_live_in_simulation_forbidden")
        if recipient_guard is None:
            raise DesignProblemAuthorityError("framing_live_recipient_guard_missing")
        model = live_profile.tariff.model
        problem, evidence_ref, input_sha256 = await live_profile.compile(
            question=body.question,
            language=body.language,
            parent=body.previous_revision_ref,
            request_key=request_key,
            recipient_guard=recipient_guard,
        )
        evidence_ref = ArtifactRef.model_validate(evidence_ref.model_dump(mode="json"))
        producer_kind = "gateway"
        billing_status = "unconfirmed"
    else:
        if not is_llm_simulation_mode_enabled():
            raise DesignProblemAuthorityError("framing_live_admission_not_established")
        model = "policyos-framing-local-v1"
        simulator = SimulatedGatewayLLMClient(model=model, supported_model_ids=(model,))
        problem = await build_design_problem_from_nl_request(
            nl_request=body.question,
            context=framing_compiler_context(question=body.question, language=body.language),
            model_name=model,
            gateway_client=simulator,
        )
        if len(simulator.calls) != 1 or simulator.calls[0]["tool_name"] != "emit_design_problem":
            raise DesignProblemAuthorityError("framing_compiler_call_not_established")
        input_sha256 = simulator.calls[0]["input_sha256"]
        if not isinstance(input_sha256, str) or len(input_sha256) != 71:
            raise DesignProblemAuthorityError("framing_compiler_input_digest_not_established")
        evidence_ref = None
        producer_kind = "local_simulation"
        billing_status = "unrun"
    completed_at = datetime.now(UTC)
    question_sha256 = "sha256:" + sha256(body.question.encode()).hexdigest()
    output_sha256 = framing_compiler_output_sha256(problem)
    turn_sha256 = framing_compiler_turn_sha256(
        case_id=body.case_id,
        question_sha256=question_sha256,
        actor_subject=actor_subject,
        language=body.language,
        parent_revision_ref=body.previous_revision_ref,
        completed_at=completed_at,
        model=model,
        input_sha256=input_sha256,
        output_sha256=output_sha256,
        producer_kind=producer_kind,
        billing_status=billing_status,
        live_evidence_ref=evidence_ref,
    )
    case = FramingCaseContext(
        schema_version=(
            "polisyos.problem_framing.case.v3"
            if live_profile
            else "polisyos.problem_framing.case.v2"
        ),
        case_id=body.case_id,
        question_sha256=question_sha256,
        compiler_input_sha256=input_sha256,
        compiler_model=model,
        producer_kind=producer_kind,
        billing_status=billing_status,
        compiler_live_evidence_ref=evidence_ref,
        compiled_problem=problem,
        targets=candidate_targets(body.question),
        compiler_actor_subject=actor_subject,
        compiler_language=body.language,
        compiler_parent_revision_ref=body.previous_revision_ref,
        compiler_completed_at=completed_at,
        compiler_output_sha256=output_sha256,
        compiler_turn_sha256=turn_sha256,
    )
    return ProblemFramingSubmission(
        question=body.question,
        language=body.language,
        previous_revision_ref=body.previous_revision_ref,
        frames=_drafts(case),
        case_context=case,
    )


def _answered_submission(
    current: ProblemFramingReadback, answer: FramingAnswer, subject: str
) -> ProblemFramingSubmission:
    submission = current.revision.submission
    case = submission.case_context
    if (
        case is None
        or case.case_id != answer.case_id
        or current.revision.actor_subject != subject
        or current.revision_ref != answer.previous_revision_ref
        or current.frame_scope_refs.get(answer.frame_id) != answer.frame_scope_ref
    ):
        raise DesignProblemAuthorityError("framing_answer_scope_mismatch")
    frame = next(f for f in submission.frames if f.frame_id == answer.frame_id)
    question = next((q for q in frame.unknowns if q.unknown_id == answer.unknown_id), None)
    if question is None:
        raise DesignProblemAuthorityError("framing_option_not_offered")
    if answer.action == "refuse_source":
        need = next(
            (need for need in frame.evidence_needs if need.need_id == answer.evidence_need_id), None
        )
        if (
            question.resolution_kind != "external_fact"
            or question.evidence_need_id != answer.evidence_need_id
            or need is None
            or need.status != "required"
            or need.artifact_ref is not None
        ):
            raise DesignProblemAuthorityError("framing_source_refusal_need_not_open")
    elif (
        question.resolution_kind != "user_choice"
        or (answer.action == "decline" and not question.allow_refusal)
        or (
            answer.action == "select"
            and answer.option_id not in {o.option_id for o in question.options}
        )
        or (
            answer.unknown_id == "percent_interpretation"
            and answer.action == "select"
            and answer.option_id != frame.frame_id
        )
    ):
        raise DesignProblemAuthorityError("framing_option_not_offered")
    recorded = FramingAnswerRecord(
        answer=answer, actor_subject=subject, answered_at=datetime.now(UTC)
    )
    return ProblemFramingSubmission(
        question=submission.question,
        language=submission.language,
        frames=submission.frames,
        previous_revision_ref=current.revision_ref,
        case_context=FramingCaseContext.model_validate(
            {**case.model_dump(), "answers": (*case.answers, recorded)}
        ),
    )


@dataclass(frozen=True, slots=True)
class FramingProposals:
    """Join an immutable CAS revision to a single durable compiler reservation."""

    repository: ProblemFramingRepository
    store: FramingProposalStore
    tenant_id: str
    cell_id: str
    actor_subject: str
    live_profiles: tuple[FramingLiveProfile, ...] = ()
    recipient_guard: Callable[[], AbstractContextManager[Callable[[], None]]] | None = None

    def _live_for(self, question: str, case_id: str) -> FramingLiveProfile | None:
        question_sha = "sha256:" + sha256(question.encode()).hexdigest()
        selected = [
            profile
            for profile in self.live_profiles
            if (
                type(profile) is FramingLiveProfile
                and profile.matches(
                    tenant=self.tenant_id,
                    cell=self.cell_id,
                    subject=self.actor_subject,
                    case_id=case_id,
                )
                and profile.source.source_sha256 == question_sha
            )
        ]
        if len(selected) > 1:
            raise DesignProblemAuthorityError("framing_live_profile_ambiguous")
        return selected[0] if selected else None

    def _verify_case(self, case: FramingCaseContext) -> None:
        if case.producer_kind == "gateway":
            profile = self._live_for(case.compiled_problem.nl_provenance.raw_request, case.case_id)
            if profile is None:
                raise DesignProblemAuthorityError("framing_live_admission_not_established")
            try:
                profile.verify_case(case)
            except DesignProblemAuthorityError:
                raise
            except (LookupError, OSError, RuntimeError, TypeError, ValueError) as exc:
                raise DesignProblemAuthorityError("framing_live_evidence_not_reconciled") from exc

    def require_queued_selection(self, context: object, *, raw_request: object) -> None:
        """Reject insertion, replacement or removal of the authorized framing in transit."""
        submitted = raw_request.get("context") if isinstance(raw_request, Mapping) else None
        if not any(
            isinstance(item, Mapping) and FRAMING_CONTEXT_KEY in item
            for item in (context, submitted)
        ):
            return
        if not isinstance(raw_request, Mapping):
            raise ValueError("nl_framing_authorized_snapshot_missing")
        original = NaturalLanguageRunRequest.model_validate(dict(raw_request))
        if (
            not isinstance(context, Mapping)
            or FRAMING_CONTEXT_KEY not in context
            or FRAMING_CONTEXT_KEY not in original.context
            or original.context[FRAMING_CONTEXT_KEY] != context[FRAMING_CONTEXT_KEY]
        ):
            raise ValueError("nl_framing_authorized_selection_changed")
        self.require_current(context[FRAMING_CONTEXT_KEY], question=original.request)

    def require_current(self, selection: object, *, question: str) -> None:
        """Validate original approval and reject a superseded managed case at launch."""
        chosen = ProblemFramingSelectionRequest.model_validate(selection)
        revision = self.repository.validate_selection(
            chosen,
            question=question,
            tenant_id=self.tenant_id,
            cell_id=self.cell_id,
            actor_subject=self.actor_subject,
        )
        case = revision.submission.case_context
        if case is None:
            return
        head = self.store.get_framing_proposal_head(
            tenant_id=self.tenant_id,
            cell_id=self.cell_id,
            actor_subject=self.actor_subject,
            case_id=case.case_id,
        )
        if (
            head is None
            or head.proposal_ref != chosen.revision_ref
            or head.revision != revision.revision_number
            or (case.producer_kind == "local_simulation" and not is_llm_simulation_mode_enabled())
        ):
            raise DesignProblemAuthorityError("framing_current_local_selection_required")
        self._verify_case(case)

    def _read(self, ref: ArtifactRef, case_id: str) -> ProblemFramingReadback:
        current = self.repository.read_for_actor(
            ref, tenant_id=self.tenant_id, cell_id=self.cell_id, actor_subject=self.actor_subject
        )
        case = current.revision.submission.case_context
        if (
            current.revision_ref != ref
            or current.revision.actor_subject != self.actor_subject
            or case is None
            or case.case_id != case_id
        ):
            raise DesignProblemAuthorityError("framing_case_scope_mismatch")
        self._verify_case(case)
        return current

    async def submit(
        self, body: FramingProposalRequest | FramingAnswer, *, key: str
    ) -> ProblemFramingReadback:
        """Replay an exact request or commit one freshly checked revision."""
        previous = body.previous_revision_ref
        if previous is not None and not previous.manifest_profile_sha256:
            raise DesignProblemAuthorityError("framing_selected_revision_required")
        if isinstance(body, FramingAnswer):
            current = self._read(body.previous_revision_ref, body.case_id)
            update = _answered_submission(current, body, self.actor_subject)
        elif previous is not None:
            self._read(previous, body.case_id)

        live = (
            self._live_for(body.question, body.case_id)
            if isinstance(body, FramingProposalRequest) and not is_llm_simulation_mode_enabled()
            else None
        )
        admission = self.store.reserve_framing_proposal(
            tenant_id=self.tenant_id,
            cell_id=self.cell_id,
            actor_subject=self.actor_subject,
            case_id=body.case_id,
            request_key=key,
            previous_revision_ref=previous,
            request_digest=_digest(body.model_dump(mode="json")),
            replay_only=isinstance(body, FramingProposalRequest)
            and not is_llm_simulation_mode_enabled()
            and live is None,
        )
        if admission.status == "replay" and admission.proposal_ref is not None:
            return self._read(admission.proposal_ref, body.case_id)
        if (
            admission.status != "lease_acquired"
            or not admission.reservation_id
            or not admission.lease_token
        ):
            if admission.reason == "framing_replay_not_found":
                raise DesignProblemAuthorityError("framing_live_admission_not_established")
            raise DesignProblemAuthorityError("framing_case_stale_or_in_progress")
        try:
            if isinstance(body, FramingProposalRequest):
                update = await _compile_proposal(
                    body,
                    actor_subject=self.actor_subject,
                    live_profile=live,
                    request_key=key,
                    recipient_guard=self.recipient_guard,
                )
            result = self.repository.submit(
                update,
                tenant_id=self.tenant_id,
                cell_id=self.cell_id,
                actor_subject=self.actor_subject,
            )
            if result.revision.submission != update:
                raise DesignProblemAuthorityError("framing_persisted_candidate_mismatch")
            head = self.store.commit_framing_proposal(
                reservation_id=admission.reservation_id,
                lease_token=admission.lease_token,
                proposal_ref=result.revision_ref,
            )
        except BaseException:
            self.store.mark_framing_proposal_indeterminate(
                reservation_id=admission.reservation_id, lease_token=admission.lease_token
            )
            raise
        # A lost read after commit can be recovered with the same key. It cannot
        # turn a committed compiler result into an indeterminate reservation.
        return self._read(head.proposal_ref, body.case_id)
