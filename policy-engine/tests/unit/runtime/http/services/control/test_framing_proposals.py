"""Exercise the real local compiler, case head, CAS, and candidate selection together."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts import FileSystemCAS
from polisyos.runtime.http.services.control import framing_proposals as proposals
from polisyos.runtime.http.services.control_plane_store import ControlPlaneStore
from polisyos.runtime.quality.design_problem import DesignProblemAuthorityError
from polisyos.runtime.quality.framing_case import FramingAnswer
from polisyos.runtime.quality.problem_framing import (
    ProblemFramingRepository,
    ProblemFramingSelectionRequest,
)

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.asyncio
async def test_local_proposal_and_answer_replay_once_with_no_implicit_choice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    repository = ProblemFramingRepository(FileSystemCAS(tmp_path / "cas"))
    store = ControlPlaneStore(backend="sqlite", sqlite_path=tmp_path / "control.sqlite")
    service = proposals.FramingProposals(repository, store, "tenant", "cell", "analyst")
    body = proposals.FramingProposalRequest(
        question="From a 40% baseline, increase by 10%. Do not reduce access.",
        case_id="access",
        language="en",
    )
    source = await service.submit(body, key="initial")
    case = source.revision.submission.case_context
    assert case is not None and case.status == "candidate_unverified"
    assert case.billing_status == "unrun" and not case.answers
    assert [target.target_percent for target in case.targets] == [44, 50]
    assert case.compiled_problem.constraints[0].source_text == "Do not reduce access."
    assert case.compiled_problem.jurisdiction_time.region == "unspecified"
    assert len(source.revision.submission.frames) == 2
    assert all(f.constraints for f in source.revision.submission.frames)
    choice = "relative_percent_change"
    selection = ProblemFramingSelectionRequest(
        revision_ref=source.revision_ref,
        frame_id=choice,
        frame_scope_ref=source.frame_scope_refs[choice],
    )
    scope = {
        "tenant_id": "tenant",
        "cell_id": "cell",
        "actor_subject": "analyst",
        "job_id": "job",
        "run_id": "run",
        "question": body.question,
    }
    with pytest.raises(DesignProblemAuthorityError):
        repository.resolve_for_n4(selection, **scope)

    answer = FramingAnswer(
        case_id=body.case_id,
        previous_revision_ref=source.revision_ref,
        frame_id=choice,
        frame_scope_ref=source.frame_scope_refs[choice],
        unknown_id="percent_interpretation",
        action="select",
        option_id=choice,
    )
    with pytest.raises(DesignProblemAuthorityError, match="option_not_offered"):
        await service.submit(answer.model_copy(update={"option_id": "invented"}), key="bad")
    confirmed = await service.submit(answer, key="choose")
    assert confirmed.revision.revision_number == 2
    assert confirmed.revision.submission.case_context.answers[0].answer == answer
    selected = selection.model_copy(update={"revision_ref": confirmed.revision_ref})
    queued = {"policy_problem_framing": selected.model_dump(mode="json")}
    original = {"request": body.question, "context": queued}
    service.require_queued_selection(queued, raw_request=original)
    for changed in (None, {}, {"policy_problem_framing": selection.model_dump(mode="json")}):
        with pytest.raises(ValueError, match="authorized_selection_changed"):
            service.require_queued_selection(changed, raw_request=original)
    with pytest.raises(ValueError, match="authorized_selection_changed"):
        service.require_queued_selection(queued, raw_request={"request": body.question})
    problem = repository.resolve_for_n4(selected, **scope)
    assert "44%" in problem.problem_statement and "50%" not in problem.problem_statement
    assert problem.constraints == case.compiled_problem.constraints
    assert problem.authority_profile.requested_authority_level == "research"

    points = "percentage_point_change"
    change = answer.model_copy(
        update={
            "previous_revision_ref": confirmed.revision_ref,
            "frame_id": points,
            "option_id": points,
            "frame_scope_ref": confirmed.frame_scope_refs[points],
        }
    )
    corrected = await service.submit(change, key="correct")
    superseded = selected.model_copy(update={"revision_ref": corrected.revision_ref})
    with pytest.raises(DesignProblemAuthorityError, match="target_selection_mismatch"):
        service.require_current(superseded, question=body.question)
    latest = ProblemFramingSelectionRequest(
        revision_ref=corrected.revision_ref,
        frame_id=points,
        frame_scope_ref=corrected.frame_scope_refs[points],
    )
    service.require_current(latest, question=body.question)
    assert "50%" in repository.resolve_for_n4(latest, **scope).problem_statement
    assert "44%" in repository.resolve_for_n4(selected, **scope).problem_statement

    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "0")
    assert await service.submit(body, key="initial") == source
    assert await service.submit(answer, key="choose") == confirmed
    with pytest.raises(DesignProblemAuthorityError, match="stale_or_in_progress"):
        await service.submit(answer, key="stale")
    with pytest.raises(DesignProblemAuthorityError, match="stale_or_in_progress"):
        await service.submit(body.model_copy(update={"language": "uk"}), key="initial")
    assert not source.revision.submission.case_context.answers


@pytest.mark.asyncio
async def test_replay_only_does_not_reserve_and_lost_read_preserves_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = ProblemFramingRepository(FileSystemCAS(tmp_path / "cas"))
    store = ControlPlaneStore(backend="sqlite", sqlite_path=tmp_path / "control.sqlite")
    service = proposals.FramingProposals(repository, store, "tenant", "cell", "analyst")
    body = proposals.FramingProposalRequest(
        question="From a 40% baseline, increase by 10%.", case_id="access", language="en"
    )
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "0")
    with pytest.raises(DesignProblemAuthorityError, match="live_admission_not_established"):
        await service.submit(body, key="preview")

    def unavailable(*args: object, **kwargs: object) -> None:
        raise OSError("readback unavailable")

    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    with monkeypatch.context() as temporary:
        temporary.setattr(proposals.FramingProposals, "_read", unavailable)
        with pytest.raises(OSError, match="readback unavailable"):
            await service.submit(body, key="preview")
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "0")
    restored = await service.submit(body, key="preview")
    assert restored.revision.revision_number == 1
    assert restored.revision.submission.question == body.question
    head = store.get_framing_proposal_head(
        tenant_id="tenant", cell_id="cell", actor_subject="analyst", case_id="access"
    )
    assert head is not None and head.proposal_ref == restored.revision_ref
