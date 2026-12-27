"""Exercise the selected Runtime frame through a fresh Scientist command."""

from __future__ import annotations

import json
import subprocess
import sys
from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts import FileSystemCAS
from polisyos.core.contracts import SelectedArtifactRef
from polisyos.ir.governance.problem_frame import ProblemFrame
from polisyos.runtime.http.openapi_contract import _nl_problem_framing_documentation_payload
from polisyos.runtime.quality.design_problem import DesignProblemAuthorityError
from polisyos.runtime.quality.problem_framing import (
    FRAMING_CONTEXT_KEY,
    ProblemFramingRepository,
    ProblemFramingSelectionRequest,
    ProblemFramingSubmission,
)
from polisyos.scientist.methods.search.measured_decision import (
    MeasuredDecisionFramingSource,
    MeasuredDecisionReadback,
)
from tests.unit.scientist.methods.search.test_measured_decision import (
    _frame_ref,
    build_measured_case,
)

if TYPE_CHECKING:
    from pathlib import Path


def test_fresh_search_revalidates_the_selected_policy_framing(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    frame, search = build_measured_case(
        store, case_id="work_queue", rule_owner="service-operations"
    )
    example = _nl_problem_framing_documentation_payload()["revision"]["submission"]
    draft = example["frames"][0]
    draft.update(
        frame_id=frame.problem_id,
        measurement_version="operations.eligible.v1",
        objectives=[
            {
                "objective_id": "timely",
                "description": "Timely service for registered groups",
                "metric_id": "overall",
            }
        ],
        outcome={"target_variable": "overall", "metric_id": "overall", "estimand": "completion"},
        target_population=[
            {
                "population_id": "overall",
                "name": "All eligible residents",
                "eligibility": "Eligible residents of the district",
                "population_ref": "local:operations:overall",
            },
            {
                "population_id": "small_group",
                "name": "Small group",
                "eligibility": "Eligible members of the small group",
                "population_ref": "local:operations:small",
            },
        ],
    )
    draft["jurisdiction_time"].update(
        as_of=search.as_of.isoformat(),
        time_semantics={
            "frequency": "M",
            "start_date": search.cohort_start.isoformat(),
            "end_date": search.cohort_end.isoformat(),
        },
    )
    source = ProblemFramingSubmission.model_validate(example)
    repo = ProblemFramingRepository(store)
    scope = {"tenant_id": "fixture-tenant", "cell_id": "fixture-cell"}
    actor = {"actor_subject": "fixture-analyst"}
    saved = repo.submit(source, **scope, **actor)
    run = {"job_id": "job-framing-search", "run_id": "run-framing-search"}
    unresolved = ProblemFramingSelectionRequest(
        revision_ref=saved.revision_ref,
        frame_id=frame.problem_id,
        frame_scope_ref=saved.frame_scope_refs[frame.problem_id],
    )
    with pytest.raises(DesignProblemAuthorityError, match="pdc_framing_hard_unknown_unanswered"):
        repo.resolve_for_n4(unresolved, question=source.question, **scope, **actor, **run)

    # Limit the new question to the supplied synthetic register. This
    # denominator makes no claim about unlogged requests in the district.
    example["previous_revision_ref"] = saved.revision_ref.model_dump(mode="json")
    draft.update(
        problem_statement="Compare timely service among the eligible registered requests only.",
        unknowns=[],
        evidence_needs=[],
    )
    source = ProblemFramingSubmission.model_validate(example)
    saved = repo.submit(source, **scope, **actor)
    assert saved.frame_scope_refs[frame.problem_id] != unresolved.frame_scope_ref
    problem = repo.resolve_for_n4(
        ProblemFramingSelectionRequest(
            revision_ref=saved.revision_ref,
            frame_id=frame.problem_id,
            frame_scope_ref=saved.frame_scope_refs[frame.problem_id],
        ),
        question=source.question,
        **scope,
        **actor,
        **run,
    )
    context = problem.nl_provenance.source_context[FRAMING_CONTEXT_KEY]
    frame_source = MeasuredDecisionFramingSource(
        selection_ref=SelectedArtifactRef.model_validate(context["selection_ref"]),
        **scope,
        **run,
    )
    actual = ProblemFrame.model_validate(problem.to_ir_problem_frame())
    scoped = actual.model_copy(
        update={"hard_constraints": frame.hard_constraints, "objectives": frame.objectives}
    )
    search = search.model_copy(
        update={
            "frame_ref": _frame_ref(store, scoped),
            "selected_framing": frame_source,
            "planning_time": problem.jurisdiction_time.time_semantics,
            "measurement_groups": {"small": "small_group", "overall": "overall"},
        }
    )
    selection = tmp_path / "request.json"
    selection.write_text(search.model_dump_json(), encoding="utf-8")
    command = [
        sys.executable,
        "-B",
        "-m",
        "tools.ops_runners.runtime_cli",
        "scientist",
        "search-measured-policy",
        "--cas-root",
        str(tmp_path / "cas"),
    ]
    first = subprocess.run(
        [*command, "--request", str(selection)], check=False, text=True, capture_output=True
    )
    assert first.returncode == 0, first.stdout + first.stderr
    decision = MeasuredDecisionReadback.model_validate_json(first.stdout)
    assert decision.selection.selected_framing == frame_source
    assert decision.rule_version == "scientist.measured_candidate_search.v2"
    balanced = next(row for row in decision.alternatives if row.alternative_id == "balanced")
    assert balanced.measurement_counts == {"overall": (32, 40), "small": (2, 4)}
    assert balanced.objective_score_ratio == (-4, 5)
    assert decision.admissible_alternative_ids == ("access", "balanced")

    ref = tmp_path / "selected-result.json"
    ref.write_text(decision.result_ref.model_dump_json(), encoding="utf-8")
    replay = subprocess.run(
        [*command, "--read", str(ref)], check=False, text=True, capture_output=True
    )
    assert replay.returncode == 0, replay.stdout + replay.stderr
    assert json.loads(replay.stdout) == json.loads(first.stdout)

    # Preserve the frame ID, selection ref and original projection note. Swap only
    # the group-to-measurement binding, then verify the selected search refuses it.
    swapped = search.model_copy(
        update={"measurement_groups": {"small": "overall", "overall": "small_group"}}
    )
    selection.write_text(swapped.model_dump_json(), encoding="utf-8")
    refusal = subprocess.run(
        [*command, "--request", str(selection)], check=False, text=True, capture_output=True
    )
    assert refusal.returncode != 0
    assert "measured_search_framing_population_changed" in refusal.stderr

    # The selected plan may have a different time role from the observation
    # cohort. Only a change of the governing planning coordinates is refused here.
    assert search.planning_time is not None
    changed_horizon = search.model_copy(
        update={"planning_time": search.planning_time.model_copy(update={"end_date": "2027-02-01"})}
    )
    selection.write_text(changed_horizon.model_dump_json(), encoding="utf-8")
    refusal = subprocess.run(
        [*command, "--request", str(selection)], check=False, text=True, capture_output=True
    )
    assert refusal.returncode != 0
    assert "measured_search_framing_horizon_changed" in refusal.stderr
    (tmp_path / "fresh-search.json").write_text(replay.stdout, encoding="utf-8")
