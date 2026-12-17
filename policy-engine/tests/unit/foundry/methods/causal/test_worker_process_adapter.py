"""Verify worker subprocess output caps and deadlines at the I/O boundary."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from polisyos.foundry.methods.causal._worker_process import (
    WorkerProcessFailure,
    WorkerProcessResult,
    read_worker_asset,
    run_bounded_process,
    worker_asset_path,
)


def _run_program(
    source: str,
    *,
    input_bytes: bytes | None = None,
    timeout_s: float = 2.0,
    max_stdout_bytes: int = 64,
    max_stderr_bytes: int = 64,
) -> WorkerProcessResult:
    return run_bounded_process(
        [sys.executable, "-I", "-c", source],
        cwd=Path.cwd(),
        env={},
        input_bytes=input_bytes,
        timeout_s=timeout_s,
        max_stdout_bytes=max_stdout_bytes,
        max_stderr_bytes=max_stderr_bytes,
    )


def test_bounded_process_returns_input_and_both_bounded_streams() -> None:
    result = _run_program(
        "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read()); "
        "sys.stderr.buffer.write(b'diagnostic')",
        input_bytes=b"request",
        max_stderr_bytes=16,
    )

    assert result.returncode == 0
    assert result.stdout == b"request"
    assert result.stderr == b"diagnostic"


def test_successful_early_exit_cannot_acknowledge_a_truncated_request() -> None:
    with pytest.raises(WorkerProcessFailure) as caught:
        _run_program(
            "import os; os.read(0, 1); os.close(0); os.write(1, b'premature')",
            input_bytes=b"x" * (4 * 1024 * 1024),
            timeout_s=10.0,
        )

    assert caught.value.reason == "transport"
    assert caught.value.stdout == b"premature"


def test_stdout_limit_is_enforced_before_unbounded_capture() -> None:
    with pytest.raises(WorkerProcessFailure) as caught:
        _run_program("import sys; sys.stdout.buffer.write(b'x' * 1000)", max_stdout_bytes=7)

    assert caught.value.reason == "stdout_limit"
    assert caught.value.limit_bytes == 7
    assert caught.value.observed_bytes == 8
    assert caught.value.stdout == b"x" * 7


def test_stderr_limit_is_enforced_before_unbounded_capture() -> None:
    with pytest.raises(WorkerProcessFailure) as caught:
        _run_program("import sys; sys.stderr.buffer.write(b'e' * 1000)", max_stderr_bytes=5)

    assert caught.value.reason == "stderr_limit"
    assert caught.value.limit_bytes == 5
    assert caught.value.observed_bytes == 6
    assert caught.value.stderr == b"e" * 5


def test_deadline_carries_only_partial_captured_output() -> None:
    with pytest.raises(WorkerProcessFailure) as caught:
        _run_program(
            "import sys, time; sys.stdout.buffer.write(b'ready'); "
            "sys.stdout.flush(); time.sleep(5)",
            timeout_s=0.05,
        )

    assert caught.value.reason == "timeout"
    assert caught.value.stdout == b"ready"


def test_worker_asset_read_rejects_escape_and_reads_selected_bytes(tmp_path: Path) -> None:
    profile = tmp_path / "profile"
    profile.mkdir()
    (profile / "worker.py").write_bytes(b"fixed worker")
    (tmp_path / "outside.py").write_bytes(b"outside")

    assert read_worker_asset(profile, "worker.py") == b"fixed worker"
    assert worker_asset_path(profile, "worker.py") == (profile / "worker.py").resolve()
    with pytest.raises(ValueError, match="fixed relative path"):
        worker_asset_path(profile, "../outside.py")
