"""Check the exact temporal scope supported by the portfolio execution route."""

from __future__ import annotations

import pytest

from polisyos.runtime.quality.design_search_portfolio import _supports_single_native_step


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
