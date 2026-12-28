from __future__ import annotations

import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from polisyos.scientist.methods.search.strategies import resource_arbiter as resource_arbiter_module
from polisyos.scientist.methods.search.strategies.errors import StrategyAttemptLimitError
from polisyos.scientist.methods.search.strategies.resource_arbiter import (
    ProcessMemoryMeasurement,
    ResourceArbiter,
    ResourceMode,
    ResourcePolicy,
    is_memory_exhaustion,
    measure_process_tree_memory,
)


def _measurement(mb: int) -> ProcessMemoryMeasurement:
    return ProcessMemoryMeasurement(mb * 1024 * 1024, mb * 1024 * 1024, 1, "fixture-v1")


def test_resource_arbiter_owner_tracking() -> None:
    arbiter = ResourceArbiter(policy=ResourcePolicy(mode=ResourceMode.SEQUENTIAL_LOCK))
    assert arbiter.current_owner() is None
    with arbiter.acquire("torch"):
        assert arbiter.current_owner() == "torch"
    assert arbiter.current_owner() is None


def test_resource_arbiter_enforce_limits() -> None:
    arbiter = ResourceArbiter(
        policy=ResourcePolicy(soft_rss_mb=0, hard_rss_mb=0),
        measurement_provider=lambda: _measurement(1),
    )
    soft, hard = arbiter.enforce_limits()
    assert soft
    assert hard


def test_rss_sample_uses_platform_neutral_bytes_and_separate_peak() -> None:
    sample = ProcessMemoryMeasurement(64 * 1024 * 1024, 96 * 1024 * 1024, 2, "fixture-v1")
    arbiter = ResourceArbiter(
        ResourcePolicy(soft_rss_mb=65, hard_rss_mb=128), measurement_provider=lambda: sample
    )

    assert arbiter.enforce_limits() == (False, False)
    assert arbiter.last_measurement is sample
    assert arbiter.memory_status()["process_tree_rss_bytes"] == 64 * 1024 * 1024
    assert arbiter.memory_status()["rss_mb"] == 64.0
    assert arbiter.memory_status()["process_peak_rss_bytes"] == 96 * 1024 * 1024


def test_unavailable_rss_fails_closed_and_is_never_reported_as_zero() -> None:
    def unavailable() -> ProcessMemoryMeasurement:
        raise OSError("measurement API unavailable")

    arbiter = ResourceArbiter(measurement_provider=unavailable)
    status = arbiter.memory_status()
    assert status["measurement_status"] == "unknown"
    assert status["process_tree_rss_bytes"] is None
    assert status["rss_mb"] is None
    assert arbiter.last_measurement is None
    with pytest.raises(StrategyAttemptLimitError, match="resource_measurement_unavailable"):
        arbiter.enforce_limits()


def test_untyped_rss_measurement_is_unknown_not_zero() -> None:
    arbiter = ResourceArbiter(measurement_provider=lambda: None)  # type: ignore[arg-type]

    assert arbiter.memory_status()["measurement_status"] == "unknown"
    with pytest.raises(StrategyAttemptLimitError, match="resource_measurement_unavailable"):
        arbiter.enforce_limits()


def test_pressure_shrinks_promptly_and_recovers_after_stable_samples() -> None:
    values = iter((101, 90, 90, 90, 90, 90))
    arbiter = ResourceArbiter(
        ResourcePolicy(soft_rss_mb=100, hard_rss_mb=200, stable_samples_before_growth=3),
        measurement_provider=lambda: _measurement(next(values)),
    )

    assert arbiter.enforce_limits() == (True, False)
    assert arbiter.work_window(128) == 64
    assert arbiter.enforce_limits() == (True, False)
    assert arbiter.work_window(128) == 64
    assert arbiter.enforce_limits() == (True, False)
    assert arbiter.work_window(128) == 64
    assert arbiter.enforce_limits() == (False, False)
    assert arbiter.work_window(128) == 96
    assert arbiter.enforce_limits() == (False, False)
    assert arbiter.work_window(128) == 128


def test_configured_soft_threshold_cannot_exceed_hard_threshold() -> None:
    with pytest.raises(ValueError, match="soft_rss_mb"):
        ResourcePolicy(soft_rss_mb=201, hard_rss_mb=200)


def test_large_rss_above_legacy_unit_guess_uses_bytes() -> None:
    rss_bytes = 12 * 1024 * 1024 * 1024
    arbiter = ResourceArbiter(
        ResourcePolicy(soft_rss_mb=11_000, hard_rss_mb=13_000),
        measurement_provider=lambda: ProcessMemoryMeasurement(
            rss_bytes, rss_bytes, 1, "fixture-v1"
        ),
    )

    assert arbiter.enforce_limits() == (True, False)
    assert arbiter.memory_status()["process_tree_rss_bytes"] == rss_bytes


@pytest.mark.parametrize(
    ("platform", "raw_peak", "expected_bytes"),
    [("darwin", 16_000_000, 16_000_000), ("linux", 15_625, 16_000_000)],
)
def test_peak_rss_normalizes_linux_and_macos_units(
    monkeypatch: pytest.MonkeyPatch, platform: str, raw_peak: int, expected_bytes: int
) -> None:
    monkeypatch.setattr(resource_arbiter_module.sys, "platform", platform)
    monkeypatch.setattr(
        resource_arbiter_module.resource,
        "getrusage",
        lambda _: SimpleNamespace(ru_maxrss=raw_peak),
    )

    assert resource_arbiter_module._process_peak_rss_bytes() == expected_bytes


def test_live_process_tree_measurement_has_explicit_byte_units() -> None:
    sample = measure_process_tree_memory()
    assert sample.process_tree_rss_bytes > 0
    assert sample.process_count >= 1
    assert sample.process_peak_rss_bytes is None or sample.process_peak_rss_bytes > 0
    assert sample.sampler == "ps-process-table-rss-kib-v1"


def test_live_process_tree_measurement_includes_a_touched_child_process() -> None:
    before = measure_process_tree_memory()
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import time; payload = bytearray(32 * 1024 * 1024); "
            "[payload.__setitem__(i, 1) for i in range(0, len(payload), 4096)]; time.sleep(10)",
        ]
    )
    try:
        deadline = time.monotonic() + 5
        after = before
        while time.monotonic() < deadline:
            after = measure_process_tree_memory()
            if after.process_count > before.process_count:
                break
            time.sleep(0.05)
        assert after.process_count > before.process_count
        assert after.process_tree_rss_bytes - before.process_tree_rss_bytes > 8 * 1024 * 1024
    finally:
        child.terminate()
        child.wait(timeout=5)


def test_work_reservation_uses_post_work_measurement_to_shrink(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from polisyos.core.resources import reservation as reservation_module

    monkeypatch.setattr(
        reservation_module,
        "available_memory_bytes",
        lambda: (2 * 1024 * 1024 * 1024, "fixture.host.v1"),
    )
    samples = iter((_measurement(10), _measurement(90)))
    arbiter = ResourceArbiter(
        ResourcePolicy(
            soft_rss_mb=80,
            hard_rss_mb=200,
            stable_samples_before_growth=3,
            enable_cleanup=False,
        ),
        measurement_provider=lambda: next(samples),
        reservation_dir=tmp_path,
    )

    with arbiter.reserve_work(
        "test.optimizer",
        requested_units=10,
        dimension=1,
        work_unit="test.sample",
    ) as reservation:
        assert reservation.effective_units == 10

    assert arbiter.soft_pressure_active
    assert arbiter._work_window == 5


def test_failed_memory_estimate_configuration_is_rejected() -> None:
    with pytest.raises(ValueError, match="memory_estimate_multiplier"):
        ResourcePolicy(memory_estimate_multiplier=0)


def test_backend_resource_exhaustion_text_is_not_treated_as_random_fallback() -> None:
    class BackendError(Exception):
        pass

    assert is_memory_exhaustion(BackendError("RESOURCE_EXHAUSTED: failed to allocate buffer"))
    assert not is_memory_exhaustion(BackendError("optimizer did not converge"))


def test_resource_arbiter_from_env(monkeypatch) -> None:
    monkeypatch.setenv("SCIENTIST_RESOURCE_MODE", "disabled")
    monkeypatch.setenv("SCIENTIST_SOFT_RSS_MB", "999")
    monkeypatch.setenv("SCIENTIST_HARD_RSS_MB", "1111")
    monkeypatch.setenv("SCIENTIST_RESOURCE_STABLE_SAMPLES", "5")
    monkeypatch.setenv("SCIENTIST_RESOURCE_MEMORY_ESTIMATE_MULTIPLIER", "3")
    monkeypatch.setenv("SCIENTIST_ENABLE_MEMORY_CLEANUP", "0")

    arbiter = ResourceArbiter.from_env()
    assert arbiter.policy.mode == ResourceMode.DISABLED
    assert arbiter.policy.soft_rss_mb == 999
    assert arbiter.policy.hard_rss_mb == 1111
    assert arbiter.policy.stable_samples_before_growth == 5
    assert arbiter.policy.memory_estimate_multiplier == 3
    assert not arbiter.policy.enable_cleanup
