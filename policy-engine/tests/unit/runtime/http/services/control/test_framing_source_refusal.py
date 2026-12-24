"""Keep source refusals scoped, unresolved, and restrictive for N4 planning."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts import FileSystemCAS
from polisyos.runtime.http.services.control import framing_proposals as proposals
from polisyos.runtime.http.services.control_plane_store import ControlPlaneStore
from polisyos.runtime.quality.design_problem import (
    DesignConstraint,
    DesignProblem,
    DesignProblemAuthorityError,
)
from polisyos.runtime.quality.framing_case import FramingAnswer
from polisyos.runtime.quality.problem_framing import (
    ProblemFramingRepository,
    ProblemFramingSelectionRequest,
)

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.asyncio
async def test_refuse_source_keeps_need_unknown_and_blocks_acquisition_permission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A case author can refuse one need without changing its evidence status."""
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    repository = ProblemFramingRepository(FileSystemCAS(tmp_path / "cas"))
    store = ControlPlaneStore(backend="sqlite", sqlite_path=tmp_path / "control.sqlite")
    service = proposals.FramingProposals(repository, store, "tenant", "cell", "analyst")
    body = proposals.FramingProposalRequest(
        question="Улучшить доступ к муниципальной поддержке. Нельзя предоставлять субсидии.",
        case_id="source-refusal",
        language="ru",
    )
    source = await service.submit(body, key="initial")
    source_case = source.revision.submission.case_context
    assert source_case is not None
    frame = source.revision.submission.frames[0]
    unknown = next(row for row in frame.unknowns if row.resolution_kind == "external_fact")
    need = next(row for row in frame.evidence_needs if row.need_id == unknown.evidence_need_id)
    assert need.status == "required" and need.artifact_ref is None

    answer = FramingAnswer(
        case_id=body.case_id,
        previous_revision_ref=source.revision_ref,
        frame_id=frame.frame_id,
        frame_scope_ref=source.frame_scope_refs[frame.frame_id],
        unknown_id=unknown.unknown_id,
        action="refuse_source",
        evidence_need_id=need.need_id,
    )
    with pytest.raises(DesignProblemAuthorityError, match="framing_source_refusal_need_not_open"):
        await service.submit(
            answer.model_copy(update={"evidence_need_id": "another_need"}), key="wrong-need"
        )
    with pytest.raises(DesignProblemAuthorityError, match="framing_answer_scope_mismatch"):
        await service.submit(
            answer.model_copy(update={"frame_scope_ref": "sha256:" + "0" * 64}), key="wrong-scope"
        )

    refused = await service.submit(answer, key="refuse-source")
    refusal_case = refused.revision.submission.case_context
    assert refusal_case is not None and len(refusal_case.answers) == 1
    record = refusal_case.answers[0]
    assert record.actor_subject == "analyst"
    assert record.answer == answer
    reopened = repository.read_for_actor(
        refused.revision_ref,
        tenant_id="tenant",
        cell_id="cell",
        actor_subject="analyst",
    )
    assert reopened == refused
    refused_frame = refused.revision.submission.frames[0]
    assert (
        next(row for row in refused_frame.unknowns if row.unknown_id == unknown.unknown_id)
        == unknown
    )
    refused_need = next(row for row in refused_frame.evidence_needs if row.need_id == need.need_id)
    assert refused_need == need

    selection = ProblemFramingSelectionRequest(
        revision_ref=refused.revision_ref,
        frame_id=refused_frame.frame_id,
        frame_scope_ref=refused.frame_scope_refs[refused_frame.frame_id],
    )
    problem = repository.resolve_for_n4(
        selection,
        question=body.question,
        tenant_id="tenant",
        cell_id="cell",
        actor_subject="analyst",
        job_id="job",
        run_id="run",
    )
    refusal_constraint = next(
        item
        for item in problem.constraints
        if item.constraint_id == f"source_refusal_{need.need_id}"
    )
    assert refusal_constraint.hard is True
    assert refusal_constraint.admissibility_basis == "authenticated_user_refusal"
    assert "Do not order, collect, monitor, or request" in refusal_constraint.description
    assert need.need_id in refusal_constraint.description
    assert "no observation" in refusal_constraint.description
    assert "unresolved" in refusal_constraint.description
    assert problem.evidence_acquisition_needs.needs == [need]
    assert problem.evidence_acquisition_needs.needs[0].status == "required"
    assert problem.evidence_acquisition_needs.needs[0].artifact_ref is None
    framing = problem.nl_provenance.source_context["policy_problem_framing"]
    assert framing["case_context"]["answers"][0]["actor_subject"] == "analyst"
    assert framing["case_context"]["answers"][0]["answer"]["evidence_need_id"] == need.need_id

    binding = refusal_constraint.source_refusal_binding
    assert binding is not None
    wrong_binding = binding.model_copy(update={"actor_subject": "different-actor"})
    unbound_constraint = refusal_constraint.model_copy(
        update={"source_refusal_binding": wrong_binding}
    )
    unbound_data = problem.model_dump(mode="python")
    unbound_data["constraints"] = [unbound_constraint]
    with pytest.raises(ValueError, match="invented_admissibility:source_refusal_"):
        DesignProblem.model_validate(unbound_data)

    with pytest.raises(ValueError, match="design_constraint_source_refusal_binding_required"):
        DesignConstraint(
            constraint_id="unbound_source_refusal",
            description="Do not use a source.",
            hard=True,
            admissibility_basis="authenticated_user_refusal",
        )

    with pytest.raises(DesignProblemAuthorityError, match="framing_case_stale_or_in_progress"):
        await service.submit(answer, key="old-source-refusal")
    head = store.get_framing_proposal_head(
        tenant_id="tenant", cell_id="cell", actor_subject="analyst", case_id=body.case_id
    )
    assert head is not None and head.proposal_ref == refused.revision_ref
