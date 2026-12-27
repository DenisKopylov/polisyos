"""Bind a selected whole program to a separate candidate planning attempt."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from polisyos.core.artifacts import ArtifactRef, FileSystemCAS, input_ref_from_artifact_ref
from polisyos.core.security import tenant_scope
from polisyos.runtime.http.services.control.nl_pipeline import (
    read_design_problem_compiler_response,
)
from polisyos.runtime.quality.design_problem import DesignProblem
from polisyos.runtime.quality.program_review_source import (
    PROGRAM_SELECTION_SOURCE_KIND,
    ProgramReviewChoice,
    ProgramReviewSource,
    read_program_review_source,
    read_program_selection_source,
    write_program_review_source,
    write_program_selection_source,
)
from tests.unit.runtime.http.test_nl_pipeline_materialization import (
    _design_problem_tool_args,
    _intent_context,
)

_TENANT = "tenant-program-selection"
_CELL = "cell-program-selection"
_ACTOR = "actor-program-selection"
_RAW_REQUEST = (
    "Design a wartime MSME credit guarantee and repayment subsidy for Ukraine within the stated "
    "UAH 10b budget cap."
)


def _problem() -> DesignProblem:
    """Read a source-bound, two-lever whole-program candidate through the compiler boundary."""
    arguments = _design_problem_tool_args()
    arguments["nl_provenance"]["raw_request"] = _RAW_REQUEST
    arguments["candidate_lever_space"] = {
        "allowed_operator_kinds": ["credit_guarantee", "targeted_support"],
        "candidate_levers": [
            {
                "lever_id": "credit_access_guarantee",
                "operator_kind": "credit_guarantee",
                "instrument": "state-backed credit guarantee",
                "target_slot": "credit_access",
            },
            {
                "lever_id": "repayment_subsidy",
                "operator_kind": "targeted_support",
                "instrument": "repayment subsidy",
                "target_slot": "repayment_support",
            },
        ],
    }
    arguments["candidate_program_composition"] = {
        "status": "candidate_relation",
        "relation": "all_of",
        "source_quote": "credit guarantee and repayment subsidy",
        "member_ids": ["credit_access_guarantee", "repayment_subsidy"],
    }
    response = SimpleNamespace(
        tool_calls=[
            SimpleNamespace(
                name="emit_design_problem",
                arguments=arguments,
                error_envelope=None,
            )
        ],
        raw=None,
    )
    return read_design_problem_compiler_response(
        response=response,
        nl_request=_RAW_REQUEST,
        context=_intent_context(as_of="2026-05-12"),
    )


def _parent(store: FileSystemCAS) -> tuple[ArtifactRef, ProgramReviewSource]:
    """Persist and reopen a complete parent review under one tenant and cell."""
    problem = _problem()
    ref = write_program_review_source(
        store,
        problem=problem,
        job_id="parent-job",
        run_id="parent-run",
        core_run_id="parent-core-run",
        attempt=2,
        tenant_id=_TENANT,
        cell_id=_CELL,
        raw_request=_RAW_REQUEST,
    )
    parent = read_program_review_source(
        store,
        ref,
        job_id="parent-job",
        run_id="parent-run",
        core_run_id="parent-core-run",
        attempt=2,
        tenant_id=_TENANT,
        cell_id=_CELL,
        raw_request=_RAW_REQUEST,
    )
    return ref, parent


def _choice(ref: ArtifactRef, parent: ProgramReviewSource) -> ProgramReviewChoice:
    """Build the JSON-shaped choice directly from one complete reviewed option."""
    (members,) = parent.review.complete_options()
    return ProgramReviewChoice.model_validate(
        {
            "parent_job_id": parent.job_id,
            "review_ref": ref.model_dump(mode="json"),
            "member_ids": list(members),
        }
    )


def _write_selection(
    store: FileSystemCAS, ref: ArtifactRef, parent: ProgramReviewSource
) -> tuple[ProgramReviewChoice, ArtifactRef]:
    choice = _choice(ref, parent)
    selected_ref = write_program_selection_source(
        store,
        choice=choice,
        parent=parent,
        actor_subject=_ACTOR,
        job_id="selection-job",
        run_id="selection-run",
        core_run_id="selection-core-run",
        attempt=1,
        tenant_id=_TENANT,
        cell_id=_CELL,
        raw_request=_RAW_REQUEST,
    )
    return choice, selected_ref


def test_whole_option_persists_with_exact_parent_input_edge(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    with tenant_scope(None, tenant_id=_TENANT, cell_id=_CELL):
        parent_ref, parent = _parent(store)
        choice, selected_ref = _write_selection(store, parent_ref, parent)

        selected = read_program_selection_source(
            store,
            selected_ref,
            choice=choice,
            parent=parent,
            actor_subject=_ACTOR,
            job_id="selection-job",
            run_id="selection-run",
            core_run_id="selection-core-run",
            attempt=1,
            tenant_id=_TENANT,
            cell_id=_CELL,
            raw_request=_RAW_REQUEST,
        )
        manifest = store.get_manifest(selected_ref)

    assert selected.choice.review_ref == parent_ref
    assert selected.choice.parent_job_id == parent.job_id
    assert tuple(row.lever_id for row in selected.selected_levers) == choice.member_ids
    assert selected.selected_levers == tuple(parent.problem.candidate_lever_space.candidate_levers)
    assert selected.authority_purpose == "candidate_planning_only"
    assert selected.actor_subject_hash.startswith("sha256:")
    assert manifest.kind == PROGRAM_SELECTION_SOURCE_KIND
    assert manifest.inputs == [
        input_ref_from_artifact_ref(parent_ref, role="program_review_source")
    ]
    assert manifest.same_input_closure.status == "candidate_only"
    assert manifest.authority is None


def test_partial_or_foreign_choice_is_rejected_before_selection_artifact(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    with tenant_scope(None, tenant_id=_TENANT, cell_id=_CELL):
        parent_ref, parent = _parent(store)
        choice = _choice(parent_ref, parent)
        partial = choice.model_copy(update={"member_ids": choice.member_ids[:1]})
        with pytest.raises(ValueError, match="program_selection_not_a_complete_option"):
            partial.require_complete(parent)
        foreign_parent = choice.model_copy(update={"parent_job_id": "different-parent-job"})
        with pytest.raises(ValueError, match="program_selection_parent_job_mismatch"):
            foreign_parent.require_complete(parent)


def test_selection_reopens_parent_and_checks_actor_attempt_and_question(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    with tenant_scope(None, tenant_id=_TENANT, cell_id=_CELL):
        parent_ref, parent = _parent(store)
        choice, selected_ref = _write_selection(store, parent_ref, parent)
        args = {
            "choice": choice,
            "parent": parent,
            "actor_subject": _ACTOR,
            "job_id": "selection-job",
            "run_id": "selection-run",
            "core_run_id": "selection-core-run",
            "attempt": 1,
            "tenant_id": _TENANT,
            "cell_id": _CELL,
            "raw_request": _RAW_REQUEST,
        }
        for changed in (
            {"actor_subject": "other-actor"},
            {"attempt": 2},
            {"raw_request": _RAW_REQUEST + " Changed."},
            {"parent": parent.model_copy(update={"core_run_id": "foreign-core-run"})},
        ):
            with pytest.raises(ValueError):
                read_program_selection_source(store, selected_ref, **(args | changed))


def test_parent_and_child_attempts_are_distinct(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    with tenant_scope(None, tenant_id=_TENANT, cell_id=_CELL):
        parent_ref, parent = _parent(store)
        choice = _choice(parent_ref, parent)
        with pytest.raises(ValueError, match="program_selection_child_job_must_be_distinct"):
            write_program_selection_source(
                store,
                choice=choice,
                parent=parent,
                actor_subject=_ACTOR,
                job_id=parent.job_id,
                run_id="selection-run",
                core_run_id="selection-core-run",
                attempt=1,
                tenant_id=_TENANT,
                cell_id=_CELL,
                raw_request=_RAW_REQUEST,
            )
