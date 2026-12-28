"""A nested asynchronous capacity lease cannot outlive its parent."""

from __future__ import annotations

import asyncio

import pytest
from pydantic import ValidationError

from polisyos.ir.governance.problem_frame import (
    ProblemFrame,
    ProblemFrameCapacity,
    default_problem_frame_capacity,
    problem_frame_capacity_scope,
)


def test_nested_async_child_loses_permission_when_parent_exits() -> None:
    parent = ProblemFrameCapacity(profile_id="parent", version="1", max_objectives=21)
    child = ProblemFrameCapacity(profile_id="child", version="1", max_objectives=20)
    payload = {
        "schema_version": "1.1",
        "problem_id": "case",
        "domain": "custom",
        "capacity_profile": child.model_dump(),
    }

    async def run() -> None:
        entered = asyncio.Event()
        resume = asyncio.Event()

        async def worker() -> None:
            with problem_frame_capacity_scope(child):
                assert ProblemFrame.model_validate(payload).capacity_profile == child
                entered.set()
                await resume.wait()
                with pytest.raises(ValidationError, match="scope expired"):
                    ProblemFrame.model_validate(payload)
                with pytest.raises(ValidationError, match="scope expired"):
                    ProblemFrame.model_validate({"problem_id": "case", "domain": "custom"})
                with pytest.raises(ValueError, match="scope expired"):
                    default_problem_frame_capacity()

        with problem_frame_capacity_scope(parent):
            task = asyncio.create_task(worker())
            await entered.wait()
        resume.set()
        await task

    asyncio.run(run())


def test_default_capacity_intersects_parent_without_widening_or_identity_ambiguity() -> None:
    assert default_problem_frame_capacity().max_objectives == 20
    narrow = ProblemFrameCapacity(profile_id="parent", version="1", max_objectives=10)
    broad = ProblemFrameCapacity(profile_id="parent", version="2", max_objectives=21)
    with problem_frame_capacity_scope(narrow):
        first = default_problem_frame_capacity()
        assert first.max_objectives == 10
        assert first == default_problem_frame_capacity()
        with problem_frame_capacity_scope(first):
            assert default_problem_frame_capacity().max_objectives == 10
    with problem_frame_capacity_scope(broad):
        other = default_problem_frame_capacity()
        assert other.max_objectives == 20
    assert first.profile_id != other.profile_id


def test_nested_capacity_cannot_expand_metadata_limits() -> None:
    parent = ProblemFrameCapacity(profile_id="parent", version="1", max_notes=51)
    child = ProblemFrameCapacity(profile_id="child", version="1", max_notes=52)
    with (
        problem_frame_capacity_scope(parent),
        pytest.raises(ValueError, match="cannot expand"),
        problem_frame_capacity_scope(child),
    ):
        pass
