"""Check the exact temporal scope supported by the portfolio execution route."""

from __future__ import annotations

import pytest

from polisyos.core.artifacts import ArtifactRef
from polisyos.ir.governance.schedule import ScheduleSpec
from polisyos.runtime.quality.design_search_portfolio import (
    DesignSearchProgram,
    DesignSearchRequest,
    _joint_trial_matches_selected_scope,
    _JointTrial,
    _ModelAttempt,
    _supports_single_native_step,
)
from polisyos.scientist.methods.search.measured_decision import MeasuredDecisionResultRef


@pytest.mark.parametrize(
    ("schedules", "supported"),
    [
        (({"start_step": 0, "duration_steps": 1},), True),
        (({"start_step": 0, "end_step": 0},), True),
        (
            (
                {"start_step": 0, "duration_steps": 1},
                {"start_step": 0, "end_step": 0, "duration_steps": 1},
            ),
            True,
        ),
        (({"start_step": 1, "duration_steps": 1},), False),
        (({"start_step": 0, "duration_steps": 2},), False),
        (({"start_step": 0, "end_step": 1},), False),
        (({"duration_steps": 1},), False),
        ((), False),
    ],
)
def test_temporal_schedule_requires_exact_single_native_step(
    schedules: tuple[dict[str, object], ...], supported: bool
) -> None:
    assert _supports_single_native_step(schedules) is supported


def test_joint_trial_requires_exact_world_and_program_identity() -> None:
    """A reused model label cannot hide a changed world or compiled policy."""
    profile = "sha256:" + "f" * 64

    def selected_ref(label: str, kind: str) -> ArtifactRef:
        return ArtifactRef(
            artifact_id="sha256:" + label * 64,
            kind=kind,
            media_type="application/json",
            manifest_profile_sha256=profile,
        )

    registry = selected_ref("1", "runtime.candidate_registry")
    decision = MeasuredDecisionResultRef.model_validate(
        selected_ref("2", "scientist.measured_decision_result").model_dump()
    )
    model_a = selected_ref("3", "runtime.world")
    model_b = selected_ref("4", "runtime.world")
    compile_a = selected_ref("5", "compiler.compile_report")
    compile_b = selected_ref("6", "compiler.compile_report")
    worlds = {"controlled": model_a, "rival": model_b}
    reports = {"controlled": compile_a, "rival": compile_b}
    request = DesignSearchRequest.model_construct(
        registry_ref=registry,
        decision_ref=decision,
        model_worlds=worlds,
    )
    program = DesignSearchProgram(candidate_id="program-a", compile_reports=reports)
    trial = _JointTrial(
        registry_ref=registry,
        decision_ref=decision,
        candidate_id="program-a",
        worlds=worlds,
        compile_reports=reports,
        attempts=(
            _ModelAttempt(model_id="controlled", failure="native_execution_refused"),
            _ModelAttempt(model_id="rival", failure="native_execution_refused"),
        ),
    )

    assert _joint_trial_matches_selected_scope(trial, request, program, ("controlled", "rival"))

    replacement_world = selected_ref("7", "runtime.world")
    changed_world_request = request.model_copy(
        update={"model_worlds": {"controlled": replacement_world, "rival": model_b}}
    )
    assert not _joint_trial_matches_selected_scope(
        trial, changed_world_request, program, ("controlled", "rival")
    )

    substituted_program = DesignSearchProgram(
        candidate_id="program-a",
        compile_reports={"controlled": compile_b, "rival": compile_b},
    )
    assert not _joint_trial_matches_selected_scope(
        trial, request, substituted_program, ("controlled", "rival")
    )
    renamed_program = DesignSearchProgram(candidate_id="program-b", compile_reports=reports)
    assert not _joint_trial_matches_selected_scope(
        trial, request, renamed_program, ("controlled", "rival")
    )
    assert not _joint_trial_matches_selected_scope(trial, request, program, ("controlled",))


@pytest.mark.parametrize(
    ("schedule", "supported"),
    [
        (ScheduleSpec(start_step=0, duration_steps=1), True),
        (ScheduleSpec(start_step=1, duration_steps=1), False),
        (ScheduleSpec(start_step=0, duration_steps=2), False),
    ],
)
def test_schedule_spec_mapping_matches_declared_single_native_step_boundary(
    schedule: ScheduleSpec, supported: bool
) -> None:
    assert _supports_single_native_step((schedule.model_dump(mode="json"),)) is supported
