"""Prove selected whole-program membership survives the N4 candidate registry."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import replace
from pathlib import Path

import pytest

from polisyos.core.artifacts import ArtifactRef, input_ref_from_artifact_ref
from polisyos.core.security import tenant_scope
from polisyos.ir.governance import ProblemFrame
from polisyos.runtime.quality import candidate_mechanism_registry as candidate_registry
from polisyos.runtime.quality.candidate_mechanism_registry import (
    CandidateMechanismRegistryRead,
    execute_candidate_mechanism_registry,
    read_candidate_mechanism_registry,
)
from polisyos.runtime.quality.framing_case import FramingCaseContext, candidate_targets
from polisyos.runtime.quality.problem_framing import (
    FRAMING_CONTEXT_KEY,
    ProblemFramingRepository,
    ProblemFramingSelectionRequest,
    ProblemFramingSubmission,
    problem_framing_selection_ref,
)
from polisyos.runtime.quality.program_composition import PROGRAM_COMPOSITION_HINT
from polisyos.runtime.quality.program_review_source import (
    ProgramReviewChoice,
    read_program_review_source,
    write_program_review_source,
    write_program_selection_source,
)
from polisyos.scientist import DraftCompositionProposal
from tests._helpers.candidate_mechanism_registry import (
    CandidateMechanismCase,
    build_candidate_mechanism_case,
    district_funding_action,
    district_funding_policy,
)

_PROGRAM_QUESTION = (
    "How can the district reach more eligible residents at the counter using both an income "
    "tax on resident income and on the public balance?"
)
_PROGRAM_MEMBERS = ("income_tax_0", "income_tax_1")
_PROGRAM_QUOTE = "both an income tax on resident income and on the public balance"
_PROGRAM_JOB = "job-selected-program"
_PROGRAM_RUN = "run-selected-program"


def _selected_program_case(root: Path) -> tuple[CandidateMechanismCase, str]:
    """Build one source-bound PDC selection whose full lever space is a two-member bundle."""
    case = build_candidate_mechanism_case(root, operator_kinds=("income_tax",))
    repository = ProblemFramingRepository(case.store)
    framing_context = case.problem.nl_provenance.source_context[FRAMING_CONTEXT_KEY]
    original_revision_ref = ArtifactRef.model_validate(framing_context["revision_ref"])
    original_revision = repository.read(
        original_revision_ref,
        tenant_id=case.request.tenant_id,
        cell_id=case.request.cell_id,
    ).revision
    actor_subject = original_revision.actor_subject

    proposal = DraftCompositionProposal.model_validate(
        {
            "status": "candidate_relation",
            "relation": "all_of",
            "source_quote": _PROGRAM_QUOTE,
            "member_ids": list(_PROGRAM_MEMBERS),
        }
    )
    compiled_problem = case.problem.model_copy(
        update={
            "nl_provenance": case.problem.nl_provenance.model_copy(
                update={"raw_request": _PROGRAM_QUESTION}
            ),
            "runtime_hints": {PROGRAM_COMPOSITION_HINT: proposal.model_dump(mode="json")},
        }
    )
    case_context = FramingCaseContext(
        case_id="selected_program_case",
        question_sha256="sha256:" + hashlib.sha256(_PROGRAM_QUESTION.encode()).hexdigest(),
        compiler_input_sha256="sha256:"
        + hashlib.sha256(b"selected-program-compiler-input").hexdigest(),
        compiler_model="local-test-compiler",
        producer_kind="local_simulation",
        compiled_problem=compiled_problem,
        targets=candidate_targets(_PROGRAM_QUESTION),
    )
    frames = tuple(
        frame.model_copy(update={"source_excerpt": _PROGRAM_QUESTION})
        for frame in original_revision.submission.frames
    )
    revision = repository.submit(
        ProblemFramingSubmission(
            question=_PROGRAM_QUESTION,
            language=original_revision.submission.language,
            frames=frames,
            case_context=case_context,
        ),
        tenant_id=case.request.tenant_id,
        cell_id=case.request.cell_id,
        actor_subject=actor_subject,
    )
    selected = repository.resolve_for_n4(
        ProblemFramingSelectionRequest(
            revision_ref=revision.revision_ref,
            frame_id=case.problem.design_problem_id,
            frame_scope_ref=revision.frame_scope_refs[case.problem.design_problem_id],
        ),
        question=_PROGRAM_QUESTION,
        tenant_id=case.request.tenant_id,
        cell_id=case.request.cell_id,
        actor_subject=actor_subject,
        job_id=_PROGRAM_JOB,
        run_id=_PROGRAM_RUN,
    )
    selected_ref = problem_framing_selection_ref(selected)
    assert selected_ref is not None
    request = case.request.model_copy(
        update={"selection_ref": selected_ref, "job_id": _PROGRAM_JOB, "run_id": _PROGRAM_RUN}
    )
    selected_case = replace(
        case,
        request=request,
        problem=selected,
        frame=ProblemFrame.model_validate(selected.to_ir_problem_frame()),
    )
    return selected_case, actor_subject


def _program_selection(
    case: CandidateMechanismCase,
    actor_subject: str,
    *,
    review_core_run_id: str = "core-selected-program-review",
    child_suffix: str = "",
):
    """Write the authenticated two-member review and its distinct planning selection."""
    with tenant_scope(None, tenant_id=case.request.tenant_id, cell_id=case.request.cell_id):
        review_ref = write_program_review_source(
            case.store,
            problem=case.problem,
            job_id=_PROGRAM_JOB,
            run_id=_PROGRAM_RUN,
            core_run_id=review_core_run_id,
            attempt=1,
            tenant_id=case.request.tenant_id,
            cell_id=case.request.cell_id,
            raw_request=_PROGRAM_QUESTION,
        )
        parent = read_program_review_source(
            case.store,
            review_ref,
            job_id=_PROGRAM_JOB,
            run_id=_PROGRAM_RUN,
            core_run_id=review_core_run_id,
            attempt=1,
            tenant_id=case.request.tenant_id,
            cell_id=case.request.cell_id,
            raw_request=_PROGRAM_QUESTION,
        )
        choice = ProgramReviewChoice(
            parent_job_id=parent.job_id,
            review_ref=review_ref,
            member_ids=_PROGRAM_MEMBERS,
        )
        program_selection_ref = write_program_selection_source(
            case.store,
            choice=choice,
            parent=parent,
            actor_subject=actor_subject,
            job_id=f"job-program-selection{child_suffix}",
            run_id=f"run-program-selection{child_suffix}",
            core_run_id=f"core-program-selection{child_suffix}",
            attempt=1,
            tenant_id=case.request.tenant_id,
            cell_id=case.request.cell_id,
            raw_request=_PROGRAM_QUESTION,
        )
    return program_selection_ref


def _selected_action(identifier: str, lever_id: str, slot: str):
    """Add an explicit lever identity to an otherwise ordinary authored action."""
    action = district_funding_action(identifier, operator="income_tax", slot=slot, rate=".20")
    return action.model_copy(
        update={
            "params": {
                **action.params,
                "target_world_slot": slot,
                "candidate_lever_id": lever_id,
            }
        }
    )


@pytest.mark.integration
def test_selected_program_requires_and_replays_exact_ordered_bundle(tmp_path: Path) -> None:
    """Accept only the complete selected program, retain its source edge, and reject removal."""
    case, actor_subject = _selected_program_case(tmp_path)
    selection_ref = _program_selection(case, actor_subject)
    first = _selected_action("resident_income_tax", "income_tax_0", "agents.income")
    second = _selected_action("public_balance_tax", "income_tax_1", "government.balance")
    accepted_policy = district_funding_policy("selected_income_program", first, second)
    split_policy = district_funding_policy("split_income_program", first)
    reversed_policy = district_funding_policy("reversed_income_program", second, first)
    grammar_refs = tuple(
        case.persist_grammar(policy) for policy in (accepted_policy, split_policy, reversed_policy)
    )
    request = case.request.model_copy(
        update={"program_selection_ref": selection_ref, "grammar_refs": grammar_refs}
    )

    with pytest.raises(ValueError, match="candidate_registry_program_selection_required"):
        asyncio.run(
            execute_candidate_mechanism_registry(
                case.store,
                request.model_copy(update={"program_selection_ref": None}),
                trust=case.trust,
            )
        )

    registry_ref = asyncio.run(
        execute_candidate_mechanism_registry(case.store, request, trust=case.trust)
    )
    readback = read_candidate_mechanism_registry(case.store, registry_ref, trust=case.trust)
    accepted = [
        row for row in readback.candidates if row.policy.policy_id == "selected_income_program"
    ]
    assert len(accepted) == 1
    assert accepted[0].selected_lever_interventions == {
        "income_tax_0": "resident_income_tax",
        "income_tax_1": "public_balance_tax",
    }
    assert len(accepted[0].actions) == 2
    assert {row.operator for row in accepted[0].actions} == {"income_tax"}
    assert {row.target_slot for row in accepted[0].actions} == {
        "agents.income",
        "government.balance",
    }
    assert accepted[0].origin == "grammar"
    assert accepted[0].derivation == "authored"
    assert readback.schema_version == "1.3"

    changed_association = accepted[0].model_copy(
        update={
            "selected_lever_interventions": {
                "income_tax_0": "public_balance_tax",
                "income_tax_1": "resident_income_tax",
            }
        }
    )
    assert changed_association.mechanism_key == accepted[0].mechanism_key
    assert changed_association.policy == accepted[0].policy
    assert changed_association.actions == accepted[0].actions
    changed_candidates = tuple(
        changed_association if row.candidate_id == accepted[0].candidate_id else row
        for row in readback.candidates
    )
    changed_digest = candidate_registry._candidate_set_digest(
        changed_candidates, readback.excluded, readback.provider
    )
    assert changed_digest != readback.candidate_set_digest
    tampered_payload = readback.model_dump(mode="json")
    tampered_payload["candidates"] = [row.model_dump(mode="json") for row in changed_candidates]
    with pytest.raises(ValueError, match="candidate_registry_denominator_binding_mismatch"):
        CandidateMechanismRegistryRead.model_validate(tampered_payload)

    manifest = case.store.get_manifest(registry_ref)
    program_selection_edges = [item for item in manifest.inputs if item.role == "program_selection"]
    assert program_selection_edges == [
        input_ref_from_artifact_ref(selection_ref, role="program_selection")
    ]
    assert {
        row.policy_id: row.reason_code
        for row in readback.excluded
        if row.policy_id in {"split_income_program", "reversed_income_program"}
    } == {
        "split_income_program": "candidate_program_selection_membership_mismatch",
        "reversed_income_program": "candidate_program_selection_membership_mismatch",
    }

    selection_bytes, _ = case.store._paths(selection_ref.artifact_id)
    withheld_bytes = tmp_path / "withheld-program-selection.blob"
    selection_bytes.rename(withheld_bytes)
    try:
        with pytest.raises(FileNotFoundError):
            read_candidate_mechanism_registry(case.store, registry_ref, trust=case.trust)
    finally:
        withheld_bytes.rename(selection_bytes)
    restored = read_candidate_mechanism_registry(case.store, registry_ref, trust=case.trust)
    assert restored.candidates == readback.candidates


@pytest.mark.integration
def test_program_menu_rejects_selections_from_distinct_parent_reviews(tmp_path: Path) -> None:
    """Do not combine candidate choices from different source review identities."""
    case, actor_subject = _selected_program_case(tmp_path)
    first = _program_selection(case, actor_subject)
    second = _program_selection(
        case,
        actor_subject,
        review_core_run_id="core-independent-program-review",
        child_suffix="-second-review",
    )

    request_type = type(case.request)
    refs = (first, second)
    common = case.request.model_dump(mode="python")

    with pytest.raises(ValueError, match="candidate_registry_program_menu_mismatch"):
        asyncio.run(
            execute_candidate_mechanism_registry(
                case.store,
                request_type.model_validate(
                    {**common, "program_selection_ref": None, "program_selection_refs": refs}
                ),
                trust=case.trust,
            )
        )

    conflicting_selections = (
        {"program_selection_ref": first, "program_selection_refs": refs},
        {"program_selection_ref": None, "program_selection_refs": refs, "model_id": "unused"},
        {"program_selection_ref": None, "program_selection_refs": refs, "composition_depth": 2},
    )
    for conflict in conflicting_selections:
        with pytest.raises(ValueError, match="candidate_registry_selected_program_scope_conflict"):
            request_type.model_validate({**common, **conflict})
