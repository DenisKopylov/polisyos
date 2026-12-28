"""Tests for the shared retry policy's bounded exponential delay."""

from __future__ import annotations

import asyncio
import math
import sys
from decimal import Decimal, localcontext

import pytest

import polisyos.core.resilience.retry as retry_module
from polisyos.core.resilience.retry import RetryExhaustedError, RetryPolicy
from polisyos.fabric.connectors.resilience import RetryPolicy as FabricRetryPolicy


@pytest.mark.parametrize("attempt", [1, 2, 3, 10, 1_024])
@pytest.mark.parametrize("factor", [2, 2.0, 1.5])
def test_existing_delays_keep_the_original_jitter_draw(
    monkeypatch: pytest.MonkeyPatch, attempt: int, factor: float
) -> None:
    draws: list[tuple[float, float]] = []

    class FixedRandom:
        def uniform(self, start: float, end: float) -> float:
            draws.append((start, end))
            return 0.25

    monkeypatch.setattr(retry_module, "_JITTER_RANDOM", FixedRandom())
    policy = RetryPolicy(base_delay=0.125, backoff_factor=factor, jitter_max=0.5)

    expected = min(0.125 * (factor ** (attempt - 1)) + 0.25, policy.max_delay)
    assert policy.calculate_delay(attempt) == expected
    assert draws == [(0, 0.5)]


@pytest.mark.parametrize("factor", [2, 2.0, 1.0000000000000002])
@pytest.mark.parametrize("attempt", [2_001, 10**400])
def test_very_large_attempt_is_bounded_without_skipping_jitter(
    monkeypatch: pytest.MonkeyPatch, factor: float, attempt: int
) -> None:
    draws: list[tuple[float, float]] = []

    class FixedRandom:
        def uniform(self, start: float, end: float) -> float:
            draws.append((start, end))
            return 0.25

    monkeypatch.setattr(retry_module, "_JITTER_RANDOM", FixedRandom())
    policy = RetryPolicy(base_delay=1.0, backoff_factor=factor, jitter_max=0.5)

    result = policy.calculate_delay(attempt)
    if factor == 1.0000000000000002 and attempt == 2_001:
        assert result < policy.max_delay
    else:
        assert result == policy.max_delay
    assert draws == [(0, 0.5)]


def test_power_overflow_can_have_a_finite_scaled_result() -> None:
    smallest_float = float.fromhex("0x0.0000000000001p-1022")
    policy = RetryPolicy(base_delay=smallest_float, backoff_factor=2.0, jitter_max=0.0)

    assert policy.calculate_delay(1_025) == 2.0**-50


def test_finite_scaled_result_retains_the_jitter_draw(monkeypatch: pytest.MonkeyPatch) -> None:
    draws: list[tuple[float, float]] = []

    class FixedRandom:
        def uniform(self, start: float, end: float) -> float:
            draws.append((start, end))
            return 0.25

    monkeypatch.setattr(retry_module, "_JITTER_RANDOM", FixedRandom())
    smallest_float = float.fromhex("0x0.0000000000001p-1022")
    policy = RetryPolicy(base_delay=smallest_float, backoff_factor=2.0, jitter_max=0.5)

    assert policy.calculate_delay(1_025) == 0.25 + 2.0**-50
    assert draws == [(0, 0.5)]


def test_large_integer_factor_can_have_a_finite_scaled_result() -> None:
    smallest_float = float.fromhex("0x0.0000000000001p-1022")
    policy = RetryPolicy(
        base_delay=smallest_float,
        backoff_factor=2**1024,
        jitter_max=0.0,
        max_delay=sys.float_info.max,
    )

    assert policy.calculate_delay(2) == 2.0**-50
    assert policy.calculate_delay(3) == 2.0**974


def test_large_integer_factor_retains_bits_beyond_the_rounding_tie() -> None:
    smallest_float = float.fromhex("0x0.0000000000001p-1022")
    factor = 2**1024 + 2**971 + 1
    policy = RetryPolicy(base_delay=smallest_float, backoff_factor=factor, jitter_max=0.0)

    assert policy.calculate_delay(2) == math.nextafter(2.0**-50, math.inf)


def test_integer_base_and_factor_do_not_overflow_when_adding_jitter() -> None:
    policy = RetryPolicy(base_delay=1, backoff_factor=2, jitter_max=0.0)

    assert policy.calculate_delay(1_025) == 60.0


@pytest.mark.parametrize("factor", [2, 2.0])
def test_scaled_result_stays_finite_until_the_floating_point_boundary(factor: float) -> None:
    smallest_float = float.fromhex("0x0.0000000000001p-1022")
    policy = RetryPolicy(
        base_delay=smallest_float,
        backoff_factor=factor,
        jitter_max=0.0,
        max_delay=sys.float_info.max,
    )

    assert policy.calculate_delay(2_098) == 2.0**1023
    assert policy.calculate_delay(2_099) == sys.float_info.max


def test_non_binary_factor_is_scaled_before_saturating() -> None:
    smallest_float = float.fromhex("0x0.0000000000001p-1022")
    policy = RetryPolicy(
        base_delay=smallest_float, backoff_factor=1.5, jitter_max=0.0, max_delay=1e100
    )
    with localcontext() as ctx:
        ctx.prec = 80
        expected = float(Decimal.from_float(smallest_float) * Decimal("1.5") ** 2_000)

    assert policy.calculate_delay(2_001) == pytest.approx(expected, rel=1e-12)


def test_factor_one_handles_an_unrepresentable_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(retry_module._JITTER_RANDOM, "uniform", lambda _low, _high: 0.25)
    policy = RetryPolicy(base_delay=2.0, backoff_factor=1.0, jitter_max=0.5)

    assert policy.calculate_delay(10**400) == 2.25


def test_nonpositive_attempt_and_zero_base_do_not_draw_jitter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_if_drawn(_start: float, _end: float) -> float:
        raise AssertionError("zero delay must not draw jitter")

    monkeypatch.setattr(retry_module._JITTER_RANDOM, "uniform", fail_if_drawn)
    assert RetryPolicy().calculate_delay(0) == 0.0
    assert RetryPolicy(base_delay=0).calculate_delay(10**400) == 0.0


@pytest.mark.asyncio
async def test_actual_fabric_retry_consumer_exhausts_after_large_attempt_series(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert FabricRetryPolicy is RetryPolicy
    delays: list[float] = []
    attempts = 0

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)

    async def always_fail() -> None:
        nonlocal attempts
        attempts += 1
        raise ConnectionError("temporary")

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    policy = FabricRetryPolicy(max_attempts=1_026, base_delay=1.0, jitter_max=0.0, max_delay=1.0)

    with pytest.raises(RetryExhaustedError) as exc:
        await policy.execute(always_fail)

    assert attempts == exc.value.attempts == 1_026
    assert delays == [1.0] * 1_025
