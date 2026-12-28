"""Exercise scoped candidate framing and its persisted selection boundary."""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime
from decimal import Inexact, localcontext
from hashlib import sha256
from typing import Any

import pytest
from pydantic import ValidationError

from polisyos.core.artifacts import FileSystemCAS
from polisyos.runtime.http.openapi_contract import _nl_problem_framing_documentation_payload
from polisyos.runtime.quality.design_problem import (
    DESIGN_PROBLEM_CURRENT_SCHEMA_VERSION,
    AuthorityProfile,
    DesignProblem,
    DesignProblemAuthorityError,
    DesignStakeholder,
    EvidenceAcquisitionNeeds,
    NLProvenance,
)
from polisyos.runtime.quality.framing_case import (
    FramingAnswer,
    FramingAnswerRecord,
    FramingCaseContext,
    candidate_targets,
)
from polisyos.runtime.quality.problem_framing import (
    ProblemFramingDraft,
    ProblemFramingRepository,
    ProblemFramingRevision,
    ProblemFramingSelectionRequest,
    ProblemFramingSubmission,
)
from polisyos.runtime.quality.program_composition import (
    PROGRAM_COMPOSITION_HINT,
    CandidateProgramAlternatives,
    candidate_program_review,
)


def _single_frame_payload(
    *, question: str | None = None, constraints: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    """Return one open documentation frame for focused contract tests."""
    payload = deepcopy(_nl_problem_framing_documentation_payload()["revision"]["submission"])
    payload["frames"] = payload["frames"][:1]
    frame = payload["frames"][0]
    if question is not None:
        payload["question"] = question
    frame["unknowns"] = []
    frame["evidence_needs"] = []
    frame["constraints"] = constraints or []
    frame["source_excerpt"] = payload["question"]
    return payload


def test_capacity_frame_keeps_the_selected_input_contract_in_scope() -> None:
    """Equal model bytes do not license another model-input interpretation."""
    payload = _single_frame_payload()
    frame = payload["frames"][0]
    frame["capacity_parameters"] = {"resources": "50"}
    selection = {
        "artifact_id": "sha256:" + "2" * 64,
        "kind": "ir.model_input_port_declaration",
        "media_type": "application/json",
        "manifest_profile_sha256": "sha256:" + "3" * 64,
    }
    profile = frame["capacity_profile"] = {
        "model_artifact_id": "sha256:" + "1" * 64,
        "world_scope": "Controlled district",
        "known_at": "2026-01-01T00:00:00Z",
        "protected_minimum": "5",
        "evidence": {"resources": "0"},
        "outcome_path": [[1, "capacity", "capacity"]],
        "observed_inputs": {
            "capacity": {
                **selection,
                "kind": "catalog.scoped_measurement_occurrence",
                "artifact_id": "sha256:" + "4" * 64,
            }
        },
    }
    legacy = ProblemFramingSubmission.model_validate(payload).frames[0]
    assert "input_ports_ref" not in legacy.capacity_profile.model_dump(mode="json")
    assert "population_outcomes" not in legacy.capacity_profile.model_dump(mode="json")
    profile["input_ports_ref"] = selection
    selected = ProblemFramingSubmission.model_validate(payload).frames[0]
    selection["manifest_profile_sha256"] = "sha256:" + "5" * 64
    changed = ProblemFramingSubmission.model_validate(payload).frames[0]
    assert len({draft.scope_ref() for draft in (legacy, selected, changed)}) == 3
    del profile["observed_inputs"]
    with pytest.raises(ValidationError, match="pdc_framing_input_ports_without_observations"):
        ProblemFramingSubmission.model_validate(payload)
    profile["observed_inputs"] = legacy.capacity_profile.observed_inputs
    for missing in ("manifest_profile_sha256", "kind", "media_type"):
        profile["input_ports_ref"] = {
            key: value for key, value in selection.items() if key != missing
        }
        with pytest.raises(ValidationError, match="input_ports_ref"):
            ProblemFramingSubmission.model_validate(payload)


def test_capacity_profile_binds_population_outputs_to_each_declared_period() -> None:
    payload = _single_frame_payload()
    frame = payload["frames"][0]
    frame["capacity_parameters"] = {"resources": "10"}
    frame["target_population"] = [
        {
            "population_id": population_id,
            "name": population_id.title(),
            "eligibility": "Named district output; the protected cohort may overlap both districts",
        }
        for population_id in ("north", "south")
    ]
    profile = frame["capacity_profile"] = {
        "model_artifact_id": "sha256:" + "1" * 64,
        "world_scope": "Controlled district",
        "known_at": "2026-01-01T00:00:00Z",
        "protected_minimum": "5",
        "evidence": {"resources": "0"},
        "outcome_path": [[1, "overall_capacity", "protected_floor"]],
        "population_outcomes": [
            {"period": 1, "metric_id": "north_capacity", "population_id": "north"},
            {"period": 1, "metric_id": "south_capacity", "population_id": "south"},
        ],
    }
    accepted = ProblemFramingSubmission.model_validate(payload).frames[0]
    assert tuple(
        (item.period, item.metric_id, item.population_id)
        for item in accepted.capacity_profile.population_outcomes
    ) == (
        (1, "north_capacity", "north"),
        (1, "south_capacity", "south"),
    )
    reversed_profile = deepcopy(payload)
    reversed_profile["frames"][0]["capacity_profile"]["population_outcomes"].reverse()
    reordered = ProblemFramingSubmission.model_validate(reversed_profile).frames[0]
    assert reordered.scope_ref() == accepted.scope_ref()

    revision_payload = {
        "tenant_id": "fixture-tenant",
        "cell_id": "fixture-cell",
        "actor_subject": "fixture-author",
        "created_at": "2026-12-28T00:00:00Z",
        "revision_number": 1,
        "change": "initial",
        "original_question": payload["question"],
        "original_language": payload["language"],
        "submission": payload,
    }
    current_revision = ProblemFramingRevision.model_validate(revision_payload)
    assert current_revision.schema_version == "polisyos.problem_framing.revision.v3"
    for schema_version, rule_version in (
        ("polisyos.problem_framing.revision.v1", "polisyos.problem_framing.explicit_scope.v1"),
        ("polisyos.problem_framing.revision.v2", "polisyos.problem_framing.explicit_scope.v2"),
    ):
        with pytest.raises(
            ValidationError, match="pdc_framing_legacy_population_outcomes_forbidden"
        ):
            ProblemFramingRevision.model_validate(
                {
                    **revision_payload,
                    "schema_version": schema_version,
                    "rule_version": rule_version,
                }
            )

    profile["population_outcomes"][0]["period"] = 2
    with pytest.raises(ValidationError, match="pdc_framing_population_outcome_periods_mismatch"):
        ProblemFramingSubmission.model_validate(payload)

    profile["population_outcomes"] = [
        {"period": 1, "metric_id": "overall_capacity", "population_id": "north"},
        {"period": 1, "metric_id": "south_capacity", "population_id": "south"},
    ]
    with pytest.raises(ValidationError, match="pdc_framing_population_outcomes_must_be_distinct"):
        ProblemFramingSubmission.model_validate(payload)


def test_capacity_scope_ignores_decimal_context_and_retains_amounts() -> None:
    """Small caller precision must not collapse different operational limits."""
    payload = _single_frame_payload()
    frame = payload["frames"][0]
    frame["capacity_profile"] = {
        "model_artifact_id": "sha256:" + "1" * 64,
        "world_scope": "Controlled district",
        "known_at": "2026-01-01T00:00:00Z",
        "protected_minimum": "5",
        "evidence": {"resources": "0"},
        "outcome_path": [[1, "capacity", "capacity"]],
    }

    def read_frame(amount: str) -> ProblemFramingDraft:
        frame["capacity_parameters"] = {"resources": amount}
        return ProblemFramingSubmission.model_validate(payload).frames[0]

    left, right, same, thousands = map(read_frame, ("50.1", "50.2", "50.10", "1000"))
    for method in ("scope_ref", "scope_ref_v1"):
        expected = [getattr(item, method)() for item in (left, right, same, thousands)]
        assert expected[0] == expected[2] != expected[1]
        with localcontext() as ctx:
            ctx.prec = 2
            ctx.capitals = 0
            assert [getattr(item, method)() for item in (left, right, same, thousands)] == expected
            ctx.traps[Inexact] = True
            assert getattr(left, method)() == expected[0]


def _user_choice_unknown() -> dict[str, Any]:
    return {
        "unknown_id": "growth_interpretation",
        "question": "Should the increase be relative or in percentage points?",
        "next_work": "Use the selected interpretation for the target calculation.",
        "resolution_kind": "user_choice",
        "hard": True,
        "affected_scope_ids": ["outcome"],
        "allow_refusal": True,
        "options": [
            {
                "option_id": "relative_growth",
                "label": "Relative increase",
                "action_effect": "A 40% baseline becomes 44%.",
            },
            {
                "option_id": "percentage_points",
                "label": "Increase by percentage points",
                "action_effect": "A 40% baseline becomes 50%.",
            },
        ],
    }


def _server_case_context(question: str, frame_payload: dict[str, Any]) -> FramingCaseContext:
    frame = ProblemFramingSubmission.model_validate(
        {"question": question, "language": "en", "frames": [frame_payload]}
    ).frames[0]
    problem = DesignProblem(
        schema_version=DESIGN_PROBLEM_CURRENT_SCHEMA_VERSION,
        design_problem_id=frame.frame_id,
        problem_statement=frame.problem_statement,
        domain=frame.domain,
        nl_provenance=NLProvenance(raw_request=question, source_surface="test.framing"),
        authority_profile=AuthorityProfile(
            requester_authority="fixture-author",
            requested_authority_level="research",
            mandate="local conditional framing",
        ),
        jurisdiction_time=frame.jurisdiction_time,
        objectives=list(frame.objectives),
        constraints=list(frame.constraints),
        stakeholders=[
            DesignStakeholder(stakeholder_id=row.population_id, name=row.name, role="beneficiary")
            for row in frame.target_population
        ],
        outcome_of_interest=frame.outcome,
        candidate_lever_space=frame.candidate_lever_space,
        evidence_acquisition_needs=EvidenceAcquisitionNeeds(needs=list(frame.evidence_needs)),
    )
    return FramingCaseContext(
        case_id="case-a",
        question_sha256="sha256:" + sha256(question.encode()).hexdigest(),
        compiler_input_sha256="sha256:" + "a" * 64,
        compiler_model="local-test-compiler",
        producer_kind="local_simulation",
        compiled_problem=problem,
        targets=candidate_targets(question),
    )


def test_clear_single_frame_allows_no_unknowns_or_evidence_needs() -> None:
    submission = ProblemFramingSubmission.model_validate(_single_frame_payload())

    assert len(submission.frames) == 1
    assert submission.frames[0].unknowns == ()
    assert submission.frames[0].evidence_needs == ()
    assert submission.decision_questions() == ()
    basis = submission.common_basis()
    assert basis.status == "candidate"
    assert basis.outcome == submission.frames[0].outcome


def test_constraints_and_open_unknowns_are_scope_bound_but_source_excerpt_is_not() -> None:
    question = "How can the district improve access?"
    base_payload = _single_frame_payload(question=question)
    base_payload["frames"][0]["source_excerpt"] = "improve access"
    base = ProblemFramingSubmission.model_validate(base_payload).frames[0]

    paraphrase_payload = deepcopy(base_payload)
    paraphrase_payload["frames"][0]["source_excerpt"] = "district improve access"
    paraphrase = ProblemFramingSubmission.model_validate(paraphrase_payload).frames[0]
    assert base.scope_ref() == paraphrase.scope_ref()

    constrained_payload = deepcopy(base_payload)
    constrained_payload["frames"][0]["constraints"] = [
        {
            "constraint_id": "no_subsidies",
            "description": "without subsidies",
            "hard": True,
            "admissibility_basis": "request_text",
            "source_text": "without subsidies",
        }
    ]
    with pytest.raises(ValidationError, match="source"):
        ProblemFramingSubmission.model_validate(constrained_payload)

    constrained_payload["question"] = "How can the district improve access without subsidies?"
    constrained_payload["frames"][0]["source_excerpt"] = "without subsidies"
    constrained = ProblemFramingSubmission.model_validate(constrained_payload).frames[0]
    assert constrained.scope_ref() != base.scope_ref()

    invented_payload = deepcopy(constrained_payload)
    invented_payload["frames"][0]["constraints"][0]["source_text"] = "the meeting is next week"
    invented_payload["frames"][0]["constraints"][0]["description"] = "Do not use subsidies."
    with pytest.raises(ValidationError, match="source_not_in_question"):
        ProblemFramingSubmission.model_validate(invented_payload)

    misrepresented_payload = deepcopy(constrained_payload)
    misrepresented_payload["frames"][0]["constraints"][0]["source_text"] = "without subsidies"
    misrepresented_payload["frames"][0]["constraints"][0]["description"] = (
        "Do not use any subsidy program."
    )
    with pytest.raises(ValidationError, match="literal_source_quote"):
        ProblemFramingSubmission.model_validate(misrepresented_payload)

    unowned_payload = deepcopy(constrained_payload)
    unowned_payload["frames"][0]["constraints"][0]["admissibility_basis"] = "authority_profile"
    unowned_payload["frames"][0]["constraints"][0]["source_text"] = "without subsidies"
    with pytest.raises(ValidationError, match="source_owner_unresolved"):
        ProblemFramingSubmission.model_validate(unowned_payload)

    uncertain_payload = deepcopy(base_payload)
    uncertain_payload["frames"][0]["unknowns"] = [_user_choice_unknown()]
    uncertain = ProblemFramingSubmission.model_validate(uncertain_payload).frames[0]
    assert uncertain.scope_ref() != base.scope_ref()


def test_only_user_choice_questions_with_distinct_effects_are_proposed() -> None:
    payload = _single_frame_payload()
    frame = payload["frames"][0]
    frame["evidence_needs"] = [
        {
            "need_id": "denominator",
            "question": "How many residents are eligible?",
            "required_for": "population coverage",
        }
    ]
    frame["unknowns"] = [
        _user_choice_unknown(),
        {
            "unknown_id": "eligibility_count",
            "question": "How many residents are eligible?",
            "next_work": "Reconcile administrative records with the population register.",
            "resolution_kind": "external_fact",
            "hard": False,
            "evidence_need_id": "denominator",
            "affected_scope_ids": ["registered"],
        },
    ]
    submission = ProblemFramingSubmission.model_validate(payload)

    questions = submission.decision_questions()
    assert [question.unknown.unknown_id for question in questions] == ["growth_interpretation"]
    assert [option.option_id for option in questions[0].unknown.options] == [
        "relative_growth",
        "percentage_points",
    ]


def test_user_choice_options_without_distinct_decision_effects_are_rejected() -> None:
    payload = _single_frame_payload()
    unknown = _user_choice_unknown()
    unknown["options"][1]["action_effect"] = unknown["options"][0]["action_effect"]
    payload["frames"][0]["unknowns"] = [unknown]

    with pytest.raises(ValidationError, match="consequence"):
        ProblemFramingSubmission.model_validate(payload)


def test_soft_unknown_keeps_common_candidate_basis_and_marks_it_limited() -> None:
    payload = _single_frame_payload()
    frame = payload["frames"][0]
    frame["evidence_needs"] = [
        {
            "need_id": "denominator",
            "question": "How many residents are eligible?",
            "required_for": "population coverage",
        }
    ]
    frame["unknowns"] = [
        {
            "unknown_id": "eligibility_count",
            "question": "How many residents are eligible?",
            "next_work": "Reconcile the relevant source registers.",
            "resolution_kind": "external_fact",
            "hard": False,
            "evidence_need_id": "denominator",
            "affected_scope_ids": ["outcome"],
        }
    ]
    submission = ProblemFramingSubmission.model_validate(payload)

    basis = submission.common_basis()
    assert basis.status == "limited"
    assert basis.objectives == submission.frames[0].objectives
    assert basis.target_population == submission.frames[0].target_population
    assert basis.outcome == submission.frames[0].outcome
    assert basis.soft_unknown_ids == ("eligibility_count",)
    assert submission.decision_questions() == ()


def test_hard_unknown_limits_only_its_bound_scope_and_keeps_independent_common_part() -> None:
    payload = _single_frame_payload()
    frame = payload["frames"][0]
    frame["unknowns"] = [
        {
            "unknown_id": "outcome_definition",
            "question": "Which outcome definition applies?",
            "next_work": "Confirm the governing measurement definition.",
            "resolution_kind": "unspecified",
            "hard": True,
            "affected_scope_ids": ["outcome"],
        }
    ]
    submission = ProblemFramingSubmission.model_validate(payload)

    basis = submission.common_basis()
    assert basis.status == "blocked"
    assert basis.outcome is None
    assert basis.objectives == submission.frames[0].objectives
    assert basis.blocked_unknown_ids == ("outcome_definition",)


def test_legacy_revision_rejects_new_case_context() -> None:
    payload = _single_frame_payload(question="How can the district improve appointment access?")
    payload["case_context"] = _server_case_context(
        payload["question"], payload["frames"][0]
    ).model_dump(mode="json")
    submission = ProblemFramingSubmission.model_validate(payload)

    with pytest.raises(ValidationError, match="legacy_case_context_forbidden"):
        ProblemFramingRevision(
            schema_version="polisyos.problem_framing.revision.v1",
            rule_version="polisyos.problem_framing.explicit_scope.v1",
            tenant_id="tenant-a",
            cell_id="cell-a",
            actor_subject="analyst-a",
            created_at=datetime.now(UTC),
            revision_number=1,
            change="initial",
            original_question=submission.question,
            original_language=submission.language,
            submission=submission,
        )


def test_server_case_answer_is_bound_to_author_scope_and_option(tmp_path) -> None:
    question = "How can the district improve appointment access?"
    payload = _single_frame_payload(question=question)
    payload["frames"][0]["unknowns"] = [
        {
            "unknown_id": "service_goal",
            "question": "Should the plan prioritize faster service or broader access?",
            "next_work": "Apply the explicit goal choice to the selected frame.",
            "resolution_kind": "user_choice",
            "hard": True,
            "affected_scope_ids": ["outcome"],
            "allow_refusal": True,
            "options": [
                {
                    "option_id": "speed",
                    "label": "Faster service",
                    "action_effect": "Prioritize reducing waiting time.",
                },
                {
                    "option_id": "coverage",
                    "label": "Broader access",
                    "action_effect": "Prioritize serving more eligible residents.",
                },
            ],
        }
    ]
    payload["case_context"] = _server_case_context(question, payload["frames"][0]).model_dump(
        mode="json"
    )
    submission = ProblemFramingSubmission.model_validate(payload)
    repo = ProblemFramingRepository(FileSystemCAS(tmp_path / "cas"))
    scope = {"tenant_id": "tenant-a", "cell_id": "cell-a"}
    author = {"actor_subject": "analyst-a"}
    first = repo.submit(submission, **scope, **author)
    frame = first.revision.submission.frames[0]
    answer = FramingAnswer(
        case_id="case-a",
        previous_revision_ref=first.revision_ref,
        frame_id=frame.frame_id,
        frame_scope_ref=first.frame_scope_refs[frame.frame_id],
        unknown_id="service_goal",
        action="select",
        option_id="speed",
    )
    case_data = submission.case_context.model_dump(mode="json")
    case_data["answers"] = [
        FramingAnswerRecord(
            answer=answer,
            actor_subject=author["actor_subject"],
            answered_at=datetime.now(UTC),
        ).model_dump(mode="json")
    ]
    next_data = submission.model_dump(mode="json")
    next_data["previous_revision_ref"] = first.revision_ref.model_dump(mode="json")
    next_data["case_context"] = case_data
    next_submission = ProblemFramingSubmission.model_validate(next_data)
    second = repo.submit(next_submission, **scope, **author)

    reopened = ProblemFramingRepository(FileSystemCAS(tmp_path / "cas"))
    assert reopened.read_for_actor(second.revision_ref, **scope, **author) == second
    other_case = submission.model_copy(
        update={
            "case_context": submission.case_context.model_copy(update={"case_id": "case-b"}),
            "previous_revision_ref": second.revision_ref,
        }
    )
    with pytest.raises(DesignProblemAuthorityError, match="case_lineage_mismatch"):
        reopened.submit(other_case, **scope, **author)
    assert reopened.read_for_actor(first.revision_ref, **scope, **author) == first
    selection = ProblemFramingSelectionRequest(
        revision_ref=second.revision_ref,
        frame_id=frame.frame_id,
        frame_scope_ref=second.frame_scope_refs[frame.frame_id],
    )
    assert (
        repo.validate_selection(
            selection,
            question=question,
            **scope,
            **author,
        ).revision_number
        == 2
    )

    case_data["answers"][0]["actor_subject"] = "other-actor"
    mismatched_data = submission.model_dump(mode="json")
    mismatched_data["previous_revision_ref"] = first.revision_ref.model_dump(mode="json")
    mismatched_data["case_context"] = case_data
    mismatched_submission = ProblemFramingSubmission.model_validate(mismatched_data)
    with pytest.raises(ValidationError, match="case_answer_actor_mismatch"):
        repo.submit(mismatched_submission, **scope, **author)


def test_refusal_binds_only_to_its_open_evidence_need(tmp_path) -> None:
    """Bind each unknown to its own need through proposal, revision and N4 readback."""
    from polisyos.runtime.http.services.control.framing_proposals import (
        _answered_submission,
        _drafts,
    )

    question = "Can the district shorten waits without adding staff?"
    payload = _single_frame_payload(question=question)["frames"][0]
    needs = [
        {"need_id": "queue_length", "question": "How long is the queue?", "required_for": "model"},
        {
            "need_id": "staffing",
            "question": "Which shifts are staffed?",
            "required_for": "capacity",
        },
    ]
    payload["evidence_needs"] = needs
    case = _server_case_context(question, payload)
    (frame,) = _drafts(case)
    by_need = {row.evidence_need_id: row.unknown_id for row in frame.unknowns}
    assert set(by_need) == {"queue_length", "staffing"}
    assert len(set(by_need.values())) == 2
    payload["evidence_needs"] = list(reversed(needs))
    (reordered,) = _drafts(_server_case_context(question, payload))
    assert reordered.scope_ref() == frame.scope_ref()
    assert {row.evidence_need_id: row.unknown_id for row in reordered.unknowns} == by_need

    owner = {"tenant_id": "tenant-a", "cell_id": "cell-a", "actor_subject": "analyst-a"}
    repo = ProblemFramingRepository(FileSystemCAS(tmp_path / "cas"))
    first = repo.submit(
        ProblemFramingSubmission(
            question=question, language="en", frames=(frame,), case_context=case
        ),
        **owner,
    )
    answer = FramingAnswer(
        case_id=case.case_id,
        previous_revision_ref=first.revision_ref,
        frame_id=frame.frame_id,
        frame_scope_ref=first.frame_scope_refs[frame.frame_id],
        action="refuse_source",
        unknown_id=by_need["staffing"],
        evidence_need_id="staffing",
    )
    with pytest.raises(DesignProblemAuthorityError, match="refusal_need_not_open"):
        _answered_submission(
            first, answer.model_copy(update={"evidence_need_id": "queue_length"}), "analyst-a"
        )
    second = repo.submit(_answered_submission(first, answer, "analyst-a"), **owner)
    selected = ProblemFramingRepository(FileSystemCAS(tmp_path / "cas")).resolve_for_n4(
        ProblemFramingSelectionRequest(
            revision_ref=second.revision_ref,
            frame_id=frame.frame_id,
            frame_scope_ref=second.frame_scope_refs[frame.frame_id],
        ),
        question=question,
        job_id="job-needs",
        run_id="run-needs",
        **owner,
    )
    assert {n.need_id for n in selected.evidence_acquisition_needs.needs} == set(by_need)
    assert [c.constraint_id for c in selected.constraints] == ["source_refusal_staffing"]


def test_each_target_interpretation_keeps_the_full_evidence_limit() -> None:
    from polisyos.runtime.http.services.control.framing_proposals import _drafts

    question = "From a 40% baseline, increase the outcome by 10%."
    payload = _single_frame_payload(question=question)["frames"][0]
    needs = [
        {"need_id": f"metric_{i}", "question": f"Measure {i}?", "required_for": "outcome"}
        for i in range(20)
    ]
    payload["evidence_needs"] = needs
    left, right = _drafts(_server_case_context(question, payload))
    assert left.scope_ref() != right.scope_ref()
    for frame in (left, right):
        choice, *facts = frame.unknowns
        assert choice.unknown_id == "percent_interpretation" and choice.hard
        assert {f.evidence_need_id for f in facts} == {n["need_id"] for n in needs}
    needs.append({"need_id": "extra", "question": "Another?", "required_for": "outcome"})
    with pytest.raises(ValidationError, match="evidence_needs"):
        _server_case_context(question, payload)


def test_deadline_basis_keeps_calendar_unverified_even_when_claimed_in_n4(tmp_path) -> None:
    """Keep a chosen day-count basis and any unresolved calendar in the actual N4 input."""
    scope = {"tenant_id": "tenant-a", "cell_id": "cell-a"}
    author = {"actor_subject": "analyst-a"}
    user_choice = {
        "unknown_id": "deadline_basis",
        "question": "Should the two-day duration count elapsed dates or dates in a work calendar?",
        "next_work": "Keep the chosen counting basis and verify a calendar before assigning a date.",
        "resolution_kind": "user_choice",
        "hard": True,
        "affected_scope_ids": ["jurisdiction_time"],
        "allow_refusal": True,
        "options": [
            {
                "option_id": "elapsed_calendar_days",
                "label": "Elapsed calendar days",
                "action_effect": "Count each elapsed date from the stated start.",
                "admissibility_effect": "No absolute due date is computed by this candidate.",
            },
            {
                "option_id": "scheduled_workdays",
                "label": "Days admitted by the supplied work calendar",
                "action_effect": "Count dates admitted by the supplied work calendar.",
                "admissibility_effect": "A verified calendar is required before assigning a date.",
            },
        ],
    }

    for calendar_claimed in (True, False):
        question = "Submitted Friday evening, deliver within two days."
        if calendar_claimed:
            question += " The supplied schedule closes on weekends and lists no holidays."
        payload = _single_frame_payload(question=question)
        frame_payload = payload["frames"][0]
        frame_payload["source_excerpt"] = question
        frame_payload["jurisdiction_time"] = {
            "region": "unspecified",
            "valid_time": "unspecified",
            "as_of": "unspecified",
            "policy_time": "unspecified",
            "data_time": "unspecified",
            "time_semantics": None,
        }
        frame_payload["unknowns"] = [deepcopy(user_choice)]
        # A user-supplied calendar statement cannot discharge an external evidence need.
        frame_payload["evidence_needs"] = [
            {
                "need_id": "service_calendar",
                "question": "Which source establishes the working calendar for this service?",
                "required_for": "absolute service deadline",
            }
        ]
        frame_payload["unknowns"].append(
            {
                "unknown_id": "working_calendar",
                "question": "Which effective working-day calendar applies?",
                "next_work": "Verify the calendar source and its effective period.",
                "resolution_kind": "external_fact",
                "hard": False,
                "evidence_need_id": "service_calendar",
                "affected_scope_ids": ["jurisdiction_time"],
            }
        )

        submission = ProblemFramingSubmission.model_validate(payload)
        case_context = _server_case_context(question, submission.frames[0])
        submission = submission.model_copy(update={"case_context": case_context})
        repo = ProblemFramingRepository(FileSystemCAS(tmp_path / f"cas-{calendar_claimed}"))
        first = repo.submit(submission, **scope, **author)
        frame = first.revision.submission.frames[0]
        answer = FramingAnswer(
            case_id="case-a",
            previous_revision_ref=first.revision_ref,
            frame_id=frame.frame_id,
            frame_scope_ref=first.frame_scope_refs[frame.frame_id],
            unknown_id="deadline_basis",
            action="select",
            option_id="scheduled_workdays",
        )
        answer_record = FramingAnswerRecord(
            answer=answer,
            actor_subject=author["actor_subject"],
            answered_at=datetime.now(UTC),
        )
        answered = submission.model_copy(
            update={
                "previous_revision_ref": first.revision_ref,
                "case_context": case_context.model_copy(update={"answers": (answer_record,)}),
            }
        )
        second = repo.submit(answered, **scope, **author)
        selected = repo.resolve_for_n4(
            ProblemFramingSelectionRequest(
                revision_ref=second.revision_ref,
                frame_id=frame.frame_id,
                frame_scope_ref=second.frame_scope_refs[frame.frame_id],
            ),
            question=question,
            **scope,
            **author,
            job_id=f"job-{calendar_claimed}",
            run_id=f"run-{calendar_claimed}",
        )

        framing = selected.nl_provenance.source_context["policy_problem_framing"]
        assert selected.nl_provenance.raw_request == question
        assert framing["source_excerpt"] == question
        assert framing["case_context"]["answers"][-1]["answer"]["option_id"] == (
            "scheduled_workdays"
        )
        assert framing["unknowns"][0]["unknown_id"] == "deadline_basis"
        assert [option["action_effect"] for option in framing["unknowns"][0]["options"]] == [
            "Count each elapsed date from the stated start.",
            "Count dates admitted by the supplied work calendar.",
        ]
        assert selected.jurisdiction_time.time_semantics is None
        assert selected.evidence_acquisition_needs.needs == list(frame.evidence_needs)
        assert framing["unknowns"][1]["unknown_id"] == "working_calendar"
        assert framing["unknowns"][1]["resolution_kind"] == "external_fact"
        assert selected.evidence_acquisition_needs.needs[0].need_id == "service_calendar"
        assert selected.evidence_acquisition_needs.needs[0].status == "required"


def test_manual_hard_unknown_requires_a_resolving_revision_not_an_assumption(tmp_path) -> None:
    question = "How can the district improve appointment access?"
    payload = _single_frame_payload(question=question)
    payload["frames"][0]["unknowns"] = [_user_choice_unknown()]
    submission = ProblemFramingSubmission.model_validate(payload)
    repo = ProblemFramingRepository(FileSystemCAS(tmp_path / "cas"))
    scope = {"tenant_id": "tenant-a", "cell_id": "cell-a"}
    author = {"actor_subject": "analyst-a"}
    first = repo.submit(submission, **scope, **author)
    frame = first.revision.submission.frames[0]
    selection = ProblemFramingSelectionRequest(
        revision_ref=first.revision_ref,
        frame_id=frame.frame_id,
        frame_scope_ref=first.frame_scope_refs[frame.frame_id],
        assumptions=({"unknown_id": "growth_interpretation", "text": "Assume relative growth."},),
    )

    with pytest.raises(DesignProblemAuthorityError, match="hard_unknown_unanswered"):
        repo.validate_selection(selection, question=question, **scope, **author)

    resolved_payload = deepcopy(payload)
    resolved_payload["frames"][0]["unknowns"] = []
    resolved_payload["previous_revision_ref"] = first.revision_ref.model_dump(mode="json")
    resolved = repo.submit(
        ProblemFramingSubmission.model_validate(resolved_payload), **scope, **author
    )
    resolved_frame = resolved.revision.submission.frames[0]
    resolved_selection = ProblemFramingSelectionRequest(
        revision_ref=resolved.revision_ref,
        frame_id=resolved_frame.frame_id,
        frame_scope_ref=resolved.frame_scope_refs[resolved_frame.frame_id],
    )
    assert (
        repo.validate_selection(resolved_selection, question=question, **scope, **author)
        == resolved.revision
    )


def test_answer_for_same_unknown_id_does_not_cross_frame_scopes(tmp_path) -> None:
    question = "How can the district improve appointment access?"
    payload = _single_frame_payload(question=question)
    first_frame = payload["frames"][0]
    first_frame["unknowns"] = [_user_choice_unknown()]
    second_frame = deepcopy(first_frame)
    second_frame["frame_id"] = "alternate_frame"
    second_frame["outcome"]["estimand"] = "A distinct access estimand for the same question."
    payload["frames"] = [first_frame, second_frame]
    payload["case_context"] = _server_case_context(question, first_frame).model_dump(mode="json")
    submission = ProblemFramingSubmission.model_validate(payload)
    repo = ProblemFramingRepository(FileSystemCAS(tmp_path / "cas"))
    scope = {"tenant_id": "tenant-a", "cell_id": "cell-a"}
    author = {"actor_subject": "analyst-a"}
    first = repo.submit(submission, **scope, **author)
    first_candidate = first.revision.submission.frames[0]
    answer = FramingAnswer(
        case_id="case-a",
        previous_revision_ref=first.revision_ref,
        frame_id=first_candidate.frame_id,
        frame_scope_ref=first.frame_scope_refs[first_candidate.frame_id],
        unknown_id="growth_interpretation",
        action="select",
        option_id="relative_growth",
    )
    case_context = submission.case_context.model_dump(mode="json")
    case_context["answers"] = [
        FramingAnswerRecord(
            answer=answer,
            actor_subject=author["actor_subject"],
            answered_at=datetime.now(UTC),
        ).model_dump(mode="json")
    ]
    next_payload = submission.model_dump(mode="json")
    next_payload["previous_revision_ref"] = first.revision_ref.model_dump(mode="json")
    next_payload["case_context"] = case_context
    second = repo.submit(ProblemFramingSubmission.model_validate(next_payload), **scope, **author)
    alternate = next(
        frame for frame in second.revision.submission.frames if frame.frame_id == "alternate_frame"
    )
    selection = ProblemFramingSelectionRequest(
        revision_ref=second.revision_ref,
        frame_id=alternate.frame_id,
        frame_scope_ref=second.frame_scope_refs[alternate.frame_id],
    )

    with pytest.raises(DesignProblemAuthorityError, match="hard_unknown_unanswered"):
        repo.validate_selection(selection, question=question, **scope, **author)


def test_answer_from_previous_question_cannot_resolve_same_id_after_edit(tmp_path) -> None:
    question = "How can the district improve appointment access?"
    payload = _single_frame_payload(question=question)
    payload["frames"][0]["unknowns"] = [_user_choice_unknown()]
    payload["case_context"] = _server_case_context(question, payload["frames"][0]).model_dump(
        mode="json"
    )
    submission = ProblemFramingSubmission.model_validate(payload)
    repo = ProblemFramingRepository(FileSystemCAS(tmp_path / "cas"))
    scope = {"tenant_id": "tenant-a", "cell_id": "cell-a"}
    author = {"actor_subject": "analyst-a"}
    first = repo.submit(submission, **scope, **author)
    frame = first.revision.submission.frames[0]
    answer = FramingAnswer(
        case_id="case-a",
        previous_revision_ref=first.revision_ref,
        frame_id=frame.frame_id,
        frame_scope_ref=first.frame_scope_refs[frame.frame_id],
        unknown_id="growth_interpretation",
        action="select",
        option_id="relative_growth",
    )
    changed_question = "How can the district improve appointment access without subsidies?"
    changed_payload = _single_frame_payload(question=changed_question)
    changed_payload["frames"][0]["unknowns"] = [_user_choice_unknown()]
    changed_context = _server_case_context(
        changed_question, changed_payload["frames"][0]
    ).model_dump(mode="json")
    changed_context["answers"] = [
        FramingAnswerRecord(
            answer=answer,
            actor_subject=author["actor_subject"],
            answered_at=datetime.now(UTC),
        ).model_dump(mode="json")
    ]
    changed_payload["case_context"] = changed_context
    changed_payload["previous_revision_ref"] = first.revision_ref.model_dump(mode="json")
    second = repo.submit(
        ProblemFramingSubmission.model_validate(changed_payload), **scope, **author
    )
    changed_frame = second.revision.submission.frames[0]
    selection = ProblemFramingSelectionRequest(
        revision_ref=second.revision_ref,
        frame_id=changed_frame.frame_id,
        frame_scope_ref=second.frame_scope_refs[changed_frame.frame_id],
    )

    with pytest.raises(DesignProblemAuthorityError, match="case_answer_question_changed"):
        repo.validate_selection(selection, question=changed_question, **scope, **author)


def test_numeric_case_answer_must_match_selected_candidate_frame(tmp_path) -> None:
    question = "From a 40% baseline, increase the outcome by 10%."
    targets = candidate_targets(question)
    assert [target.option_id for target in targets] == [
        "relative_percent_change",
        "percentage_point_change",
    ]
    payload = _single_frame_payload(question=question)
    base_frame = payload["frames"][0]
    frame_payloads = []
    for target in targets:
        frame = deepcopy(base_frame)
        frame["frame_id"] = target.option_id
        frame["outcome"]["estimand"] = f"Target {target.target_percent}% under {target.option_id}."
        frame_payloads.append(frame)
    frame_payloads[0]["unknowns"] = [
        {
            "unknown_id": "percent_interpretation",
            "question": "Is the increase relative or in percentage points?",
            "next_work": "Keep both computed targets unselected until the user chooses.",
            "resolution_kind": "user_choice",
            "hard": True,
            "affected_scope_ids": ["outcome"],
            "allow_refusal": True,
            "options": [
                {
                    "option_id": target.option_id,
                    "label": target.option_id,
                    "action_effect": f"Target is {target.target_percent}%.",
                }
                for target in targets
            ],
        }
    ]
    frame_payloads[1]["unknowns"] = deepcopy(frame_payloads[0]["unknowns"])
    payload["frames"] = frame_payloads
    payload["case_context"] = _server_case_context(question, frame_payloads[0]).model_dump(
        mode="json"
    )
    submission = ProblemFramingSubmission.model_validate(payload)
    repo = ProblemFramingRepository(FileSystemCAS(tmp_path / "cas"))
    scope = {"tenant_id": "tenant-a", "cell_id": "cell-a"}
    author = {"actor_subject": "analyst-a"}
    first = repo.submit(submission, **scope, **author)
    frame = first.revision.submission.frames[0]
    answer = FramingAnswer(
        case_id="case-a",
        previous_revision_ref=first.revision_ref,
        frame_id=frame.frame_id,
        frame_scope_ref=first.frame_scope_refs[frame.frame_id],
        unknown_id="percent_interpretation",
        action="select",
        option_id=targets[0].option_id,
    )
    case_context = submission.case_context.model_dump(mode="json")
    case_context["answers"] = [
        FramingAnswerRecord(
            answer=answer,
            actor_subject=author["actor_subject"],
            answered_at=datetime.now(UTC),
        ).model_dump(mode="json")
    ]
    next_payload = submission.model_dump(mode="json")
    next_payload["previous_revision_ref"] = first.revision_ref.model_dump(mode="json")
    next_payload["case_context"] = case_context
    next_submission = ProblemFramingSubmission.model_validate(next_payload)
    second = repo.submit(next_submission, **scope, **author)
    selection = ProblemFramingSelectionRequest(
        revision_ref=second.revision_ref,
        frame_id=targets[0].option_id,
        frame_scope_ref=second.frame_scope_refs[targets[0].option_id],
    )

    assert (
        repo.validate_selection(
            selection,
            question=question,
            **scope,
            **author,
        ).revision_number
        == 2
    )

    wrong_selection = selection.model_copy(update={"frame_id": targets[1].option_id})
    wrong_selection = wrong_selection.model_copy(
        update={"frame_scope_ref": second.frame_scope_refs[targets[1].option_id]}
    )
    with pytest.raises(DesignProblemAuthorityError, match="target_selection_mismatch"):
        repo.validate_selection(
            wrong_selection,
            question=question,
            **scope,
            **author,
        )


def test_selected_version_rejects_removed_source_constraint_until_reader_reselection(
    tmp_path,
) -> None:
    question = (
        "Increase timely appointment access to 50% from 40% without hiring new staff; "
        "confirm the eligible-resident denominator."
    )
    payload = _single_frame_payload(
        question=question,
        constraints=[
            {
                "constraint_id": "no_new_hiring",
                "description": "without hiring new staff",
                "hard": True,
                "admissibility_basis": "request_text",
                "source_text": "without hiring new staff",
            }
        ],
    )
    payload["frames"][0]["source_excerpt"] = "without hiring new staff"
    payload["frames"][0]["objectives"] = [
        {
            "objective_id": "timely_access",
            "description": "Increase timely appointment access from 40% to 50%.",
            "metric_id": "timely_access_rate",
            "direction": "maximize",
        }
    ]
    payload["frames"][0]["evidence_needs"] = [
        {
            "need_id": "eligible_denominator",
            "question": "How many residents are eligible for appointments?",
            "required_for": "Interpret the timely-access rate against the eligible population.",
        }
    ]
    payload["frames"][0]["unknowns"] = [
        {
            "unknown_id": "eligible_denominator",
            "question": "How many residents are eligible for appointments?",
            "next_work": "Verify the current eligibility denominator before comparing rates.",
            "resolution_kind": "external_fact",
            "hard": False,
            "evidence_need_id": "eligible_denominator",
            "affected_scope_ids": ["outcome"],
        }
    ]
    submission = ProblemFramingSubmission.model_validate(payload)
    repo = ProblemFramingRepository(FileSystemCAS(tmp_path / "cas"))
    scope = {"tenant_id": "tenant-a", "cell_id": "cell-a"}
    author = {"actor_subject": "analyst-a"}
    saved = repo.submit(submission, **scope, **author)
    frame = saved.revision.submission.frames[0]
    original_selection = ProblemFramingSelectionRequest(
        revision_ref=saved.revision_ref,
        frame_id=frame.frame_id,
        frame_scope_ref=saved.frame_scope_refs[frame.frame_id],
    )
    original_problem = repo.resolve_for_n4(
        original_selection,
        question=question,
        **scope,
        **author,
        job_id="job-original",
        run_id="run-original",
    )
    original_binding = original_problem.nl_provenance.source_context["policy_problem_framing"]
    assert original_problem.nl_provenance.raw_request == question
    assert original_binding["source_excerpt"] == "without hiring new staff"
    assert original_problem.objectives == list(frame.objectives)
    assert [constraint.constraint_id for constraint in original_problem.constraints] == [
        "no_new_hiring"
    ]
    assert original_binding["constraints"] == [frame.constraints[0].model_dump(mode="json")]
    assert original_binding["unknowns"][0]["unknown_id"] == "eligible_denominator"
    assert original_problem.evidence_acquisition_needs.needs == list(frame.evidence_needs)

    changed_question = (
        "Increase timely appointment access to 50% from 40%, with hiring allowed; "
        "confirm the eligible-resident denominator."
    )
    changed_payload = deepcopy(payload)
    changed_payload["question"] = changed_question
    changed_payload["previous_revision_ref"] = saved.revision_ref.model_dump(mode="json")
    changed_payload["frames"][0]["source_excerpt"] = "with hiring allowed"
    changed_payload["frames"][0]["constraints"] = []
    changed_submission = ProblemFramingSubmission.model_validate(changed_payload)
    changed = repo.submit(changed_submission, **scope, **author)
    changed_frame = changed.revision.submission.frames[0]
    assert changed.revision.change == "changed_scope"
    assert changed.revision.original_question == question
    assert changed.revision.submission.question == changed_question
    assert changed_frame.frame_id == frame.frame_id
    assert changed.frame_scope_refs[frame.frame_id] != saved.frame_scope_refs[frame.frame_id]

    stale_selection = original_selection.model_copy(update={"revision_ref": changed.revision_ref})
    with pytest.raises(DesignProblemAuthorityError, match="scope_changed"):
        repo.resolve_for_n4(
            stale_selection,
            question=changed_question,
            **scope,
            **author,
            job_id="job-stale",
            run_id="run-stale",
        )

    selected = repo.resolve_for_n4(
        ProblemFramingSelectionRequest(
            revision_ref=changed.revision_ref,
            frame_id=changed_frame.frame_id,
            frame_scope_ref=changed.frame_scope_refs[changed_frame.frame_id],
        ),
        question=changed_question,
        **scope,
        **author,
        job_id="job-current",
        run_id="run-current",
    )
    framing = selected.nl_provenance.source_context["policy_problem_framing"]
    assert selected.nl_provenance.raw_request == changed_question
    assert framing["original_question"] == question
    assert framing["source_excerpt"] == "with hiring allowed"
    assert selected.objectives == original_problem.objectives
    assert selected.constraints == []
    assert framing["constraints"] == []
    assert framing["unknowns"] == original_binding["unknowns"]
    assert selected.evidence_acquisition_needs == original_problem.evidence_acquisition_needs
    assert repo.read_for_actor(saved.revision_ref, **scope, **author) == saved


def test_validate_selection_checks_without_persisting_a_receipt(tmp_path, monkeypatch) -> None:
    submission = ProblemFramingSubmission.model_validate(_single_frame_payload())
    repo = ProblemFramingRepository(FileSystemCAS(tmp_path / "cas"))
    scope = {"tenant_id": "tenant-a", "cell_id": "cell-a"}
    author = {"actor_subject": "analyst-a"}
    saved = repo.submit(submission, **scope, **author)
    selection = ProblemFramingSelectionRequest(
        revision_ref=saved.revision_ref,
        frame_id=submission.frames[0].frame_id,
        frame_scope_ref=saved.frame_scope_refs[submission.frames[0].frame_id],
    )

    def fail_if_written(*args, **kwargs):
        pytest.fail("validate_selection must not persist a receipt")

    monkeypatch.setattr(repo, "_put", fail_if_written)
    revision = repo.validate_selection(
        selection,
        question=submission.question,
        **scope,
        **author,
    )
    assert revision.revision_number == saved.revision.revision_number


def test_selected_problem_round_trips_constraints_and_evidence_needs(tmp_path) -> None:
    question = "How can the district improve access without subsidies?"
    payload = _single_frame_payload(
        question=question,
        constraints=[
            {
                "constraint_id": "no_subsidies",
                "description": "without subsidies",
                "hard": True,
                "admissibility_basis": "request_text",
                "source_text": "without subsidies",
            }
        ],
    )
    payload["frames"][0]["source_excerpt"] = "without subsidies"
    payload["frames"][0]["evidence_needs"] = [
        {
            "need_id": "denominator",
            "question": "How many residents are eligible?",
            "required_for": "population coverage",
        }
    ]
    submission = ProblemFramingSubmission.model_validate(payload)
    repo = ProblemFramingRepository(FileSystemCAS(tmp_path / "cas"))
    scope = {"tenant_id": "tenant-a", "cell_id": "cell-a"}
    author = {"actor_subject": "analyst-a"}
    saved = repo.submit(submission, **scope, **author)
    selected = repo.resolve_for_n4(
        ProblemFramingSelectionRequest(
            revision_ref=saved.revision_ref,
            frame_id=submission.frames[0].frame_id,
            frame_scope_ref=saved.frame_scope_refs[submission.frames[0].frame_id],
        ),
        question=submission.question,
        **scope,
        **author,
        job_id="job-a",
        run_id="run-a",
    )

    assert [constraint.model_dump() for constraint in selected.constraints] == [
        constraint.model_dump() for constraint in submission.frames[0].constraints
    ]
    assert selected.evidence_acquisition_needs.needs == list(submission.frames[0].evidence_needs)


def test_selected_problem_preserves_whole_program_options_and_rejects_changed_levers(
    tmp_path: Any,
) -> None:
    """Carry the compiler's grouped options through authenticated framing selection."""
    question = (
        "For the fictional north and south districts, choose either home repair and cash "
        "support or cash support and relocation. Keep the options candidate-only."
    )
    proposal: dict[str, Any] = {
        "status": "candidate_relation",
        "relation": "one_of_bundles",
        "source_quote": "either home repair and cash support or cash support and relocation",
        "member_ids": ["home_repair", "cash_support", "relocation"],
        "options": [
            {
                "source_quote": "home repair and cash support",
                "member_ids": ["home_repair", "cash_support"],
            },
            {
                "source_quote": "cash support and relocation",
                "member_ids": ["cash_support", "relocation"],
            },
        ],
    }
    payload = _single_frame_payload(question=question)
    frame = payload["frames"][0]
    frame["candidate_lever_space"] = {
        "allowed_operator_kinds": ["home_repair", "cash_support", "relocation"],
        "candidate_levers": [
            {
                "lever_id": "home_repair",
                "operator_kind": "home_repair",
                "instrument": "home repair",
                "target_slot": "district.housing",
            },
            {
                "lever_id": "cash_support",
                "operator_kind": "cash_support",
                "instrument": "cash support",
                "target_slot": "district.income",
            },
            {
                "lever_id": "relocation",
                "operator_kind": "relocation",
                "instrument": "relocation support",
                "target_slot": "district.residence",
            },
        ],
    }
    compiler_context = _server_case_context(question, frame)
    compiled_problem = compiler_context.compiled_problem.model_copy(
        update={"runtime_hints": {PROGRAM_COMPOSITION_HINT: proposal}}
    )
    payload["case_context"] = compiler_context.model_copy(
        update={"compiled_problem": compiled_problem}
    ).model_dump(mode="json")
    submission = ProblemFramingSubmission.model_validate(payload)

    repo = ProblemFramingRepository(FileSystemCAS(tmp_path / "cas"))
    scope = {"tenant_id": "tenant-a", "cell_id": "cell-a"}
    actor = {"actor_subject": "analyst-a"}
    saved = repo.submit(submission, **scope, **actor)
    selection = ProblemFramingSelectionRequest(
        revision_ref=saved.revision_ref,
        frame_id=submission.frames[0].frame_id,
        frame_scope_ref=saved.frame_scope_refs[submission.frames[0].frame_id],
    )
    selected = repo.resolve_for_n4(
        selection,
        question=question,
        **scope,
        **actor,
        job_id="job-program-options",
        run_id="run-program-options",
    )

    review = candidate_program_review(selected)
    assert review is not None
    assert review.authority_purpose == "candidate_review_only"
    assert review.relation == "one_of_bundles"
    assert review.member_ids == ("home_repair", "cash_support", "relocation")
    assert review.complete_options() == (
        ("home_repair", "cash_support"),
        ("cash_support", "relocation"),
    )
    assert isinstance(review.proposal, CandidateProgramAlternatives)
    assert [question[start:end] for start, end in review.option_source_spans()] == [
        option["source_quote"] for option in proposal["options"]
    ]
    assert selected.candidate_lever_space == compiled_problem.candidate_lever_space

    changed_payload = deepcopy(payload)
    changed_payload["previous_revision_ref"] = saved.revision_ref.model_dump(mode="json")
    changed_payload["frames"][0]["candidate_lever_space"]["candidate_levers"][0]["target_slot"] = (
        "district.repair"
    )
    changed_submission = ProblemFramingSubmission.model_validate(changed_payload)
    changed = repo.submit(changed_submission, **scope, **actor)
    changed_selection = ProblemFramingSelectionRequest(
        revision_ref=changed.revision_ref,
        frame_id=changed_submission.frames[0].frame_id,
        frame_scope_ref=changed.frame_scope_refs[changed_submission.frames[0].frame_id],
    )
    with pytest.raises(
        DesignProblemAuthorityError,
        match="pdc_framing_program_lever_scope_changed",
    ):
        repo.resolve_for_n4(
            changed_selection,
            question=question,
            **scope,
            **actor,
            job_id="job-changed-program-options",
            run_id="run-changed-program-options",
        )


def test_legacy_scope_digest_is_replay_only_and_rollover_preserves_history(tmp_path) -> None:
    payload = deepcopy(_nl_problem_framing_documentation_payload()["revision"]["submission"])
    payload.pop("case_context", None)
    for frame in payload["frames"]:
        frame.pop("constraints", None)
        for unknown in frame["unknowns"]:
            for name in (
                "resolution_kind",
                "hard",
                "evidence_need_id",
                "affected_scope_ids",
                "allow_refusal",
                "options",
            ):
                unknown.pop(name, None)
    submission = ProblemFramingSubmission.model_validate(payload)
    old_revision = ProblemFramingRevision(
        schema_version="polisyos.problem_framing.revision.v1",
        rule_version="polisyos.problem_framing.explicit_scope.v1",
        tenant_id="tenant-a",
        cell_id="cell-a",
        actor_subject="analyst-a",
        created_at=datetime.now(UTC),
        revision_number=1,
        change="initial",
        original_question=submission.question,
        original_language=submission.language,
        submission=submission,
    )
    repo = ProblemFramingRepository(FileSystemCAS(tmp_path / "cas"))
    old_ref = repo._put(
        old_revision,
        "runtime.quality.problem_framing_revision",
        "polisyos.problem_framing.revision.v1",
        None,
        "previous_revision",
    )
    old_readback = repo.read(old_ref, tenant_id="tenant-a", cell_id="cell-a")
    old_frame = old_readback.revision.submission.frames[0]
    assert old_readback.frame_scope_refs[old_frame.frame_id] == old_frame.scope_ref_v1()
    assert old_frame.scope_ref_v1() != old_frame.scope_ref()
    old_selection = ProblemFramingSelectionRequest(
        revision_ref=old_ref,
        frame_id=old_frame.frame_id,
        frame_scope_ref=old_readback.frame_scope_refs[old_frame.frame_id],
    )
    assert (
        repo.validate_selection(
            old_selection,
            question=submission.question,
            tenant_id="tenant-a",
            cell_id="cell-a",
            actor_subject="analyst-a",
        ).schema_version
        == "polisyos.problem_framing.revision.v1"
    )

    next_submission = submission.model_copy(update={"previous_revision_ref": old_ref})
    new_readback = repo.submit(
        next_submission,
        tenant_id="tenant-a",
        cell_id="cell-a",
        actor_subject="analyst-a",
    )
    assert new_readback.revision.revision_number == 2
    assert new_readback.revision.original_question == submission.question
    assert new_readback.revision.change == "same_scope"
    new_frame = new_readback.revision.submission.frames[0]
    assert new_readback.frame_scope_refs[new_frame.frame_id] == new_frame.scope_ref()

    legacy_digest_on_new_revision = ProblemFramingSelectionRequest(
        revision_ref=new_readback.revision_ref,
        frame_id=new_frame.frame_id,
        frame_scope_ref=old_readback.frame_scope_refs[new_frame.frame_id],
    )
    with pytest.raises(DesignProblemAuthorityError, match="scope_changed"):
        repo.validate_selection(
            legacy_digest_on_new_revision,
            question=submission.question,
            tenant_id="tenant-a",
            cell_id="cell-a",
            actor_subject="analyst-a",
        )
