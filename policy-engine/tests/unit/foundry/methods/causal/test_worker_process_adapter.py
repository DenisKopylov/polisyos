"""Verify worker subprocess output caps and deadlines at the I/O boundary."""

from __future__ import annotations

import hashlib
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from polisyos.foundry.methods.catalog.causal import _dowhy_worker
from polisyos.foundry.methods.catalog.econometrics import _ruptures_worker
from polisyos.foundry.methods.causal._worker_process import (
    WorkerCapacityInputError,
    WorkerCapacityUnavailableError,
    WorkerExecutableProfile,
    WorkerInterpreterUnavailableError,
    WorkerInvocationProfile,
    WorkerProcessFailure,
    WorkerProcessResult,
    observe_available_worker_memory,
    preflight_worker_invocation,
    read_worker_asset,
    reserve_worker_invocation,
    run_bounded_process,
    select_worker_executable,
    verify_worker_invocation_receipt,
    worker_asset_path,
    worker_executable_identity,
    worker_executable_launch_path,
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


def test_worker_memory_observation_reuses_shared_resource_owner(monkeypatch) -> None:
    from polisyos.core import resources

    monkeypatch.setattr(resources, "available_memory_bytes", lambda: (4096, "shared-test"))
    assert observe_available_worker_memory() == (4096, "shared-test")

    def unavailable():
        raise resources.ResourceReservationError("host_memory_capacity_unknown")

    monkeypatch.setattr(resources, "available_memory_bytes", unavailable)
    assert observe_available_worker_memory() == (None, "unknown")


def test_worker_resource_preflight_intersects_two_profiles_and_exact_boundaries() -> None:
    first = WorkerInvocationProfile(
        profile_id="worker-small",
        profile_version="v1",
        input_form="wide_row",
        partition_strategy="whole_input_only",
        max_request_bytes=8,
        max_response_bytes=6,
        max_runtime_ms=1_000,
        max_rows=4,
        max_columns=2,
    )
    second = WorkerInvocationProfile(
        profile_id="worker-wide",
        profile_version="v2",
        input_form="narrow_long_series",
        partition_strategy="whole_input_only",
        max_request_bytes=16,
        max_response_bytes=12,
        max_runtime_ms=2_000,
        max_rows=8,
        max_columns=2,
    )
    small = preflight_worker_invocation(
        profile=first,
        operation="probe",
        request_bytes=8,
        response_bytes_estimate=6,
        runtime_ms=1_000,
        rows=4,
        columns=2,
        estimated_peak_bytes=32,
        observed_capacity=(32, "test-capacity"),
    )
    wide = preflight_worker_invocation(
        profile=second,
        operation="probe",
        request_bytes=16,
        response_bytes_estimate=12,
        runtime_ms=2_000,
        rows=8,
        columns=2,
        estimated_peak_bytes=64,
        observed_capacity=(64, "test-capacity"),
    )

    assert small.profile_id == "worker-small"
    assert wide.profile_id == "worker-wide"
    assert small.to_json()["input_form"] == "wide_row"
    assert wide.to_json()["partition_strategy"] == "whole_input_only"
    assert all(item.effective == item.requested for item in small.limits)
    assert all(item.effective == item.requested for item in wide.limits)
    assert small.to_json()["memory_source"] == "test-capacity"
    assert small.to_json()["admission_scope"] == "preflight_only"


@pytest.mark.parametrize(
    "profile",
    [_dowhy_worker._EXECUTABLE_PROFILE, _ruptures_worker._EXECUTABLE_PROFILE],
    ids=["dowhy-014", "ruptures-1110"],
)
def test_real_adapter_executable_profiles_select_configured_link(
    profile: WorkerExecutableProfile, tmp_path: Path, monkeypatch
) -> None:
    target = tmp_path / f"{profile.profile_id}-python"
    target.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    target.chmod(0o700)
    link = tmp_path / f"{profile.profile_id}-python-link"
    link.symlink_to(target)
    monkeypatch.setenv(profile.environment_name, str(link))

    selection = select_worker_executable(profile)

    assert selection.profile_id == profile.profile_id
    assert selection.profile_version == profile.profile_version
    assert selection.configured_path == str(link)
    assert selection.resolved_path == str(target)
    assert selection.is_linked_path is True
    assert worker_executable_launch_path(selection) == str(link)

    replacement = tmp_path / f"{profile.profile_id}-replacement-python"
    replacement.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    replacement.chmod(0o700)
    link.unlink()
    link.symlink_to(replacement)
    with pytest.raises(WorkerInterpreterUnavailableError, match="changed after profile selection"):
        worker_executable_launch_path(selection)


def test_worker_executable_identity_binds_same_path_binary_and_venv_metadata(
    tmp_path: Path, monkeypatch
) -> None:
    environment = tmp_path / "worker-venv"
    executable = environment / "bin" / "python"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"selected-interpreter-v1")
    executable.chmod(0o700)
    metadata = environment / "pyvenv.cfg"
    metadata.write_text("home = /opt/python\nversion = 3.12.14\n", encoding="utf-8")
    profile = WorkerExecutableProfile(
        profile_id="identity-test",
        profile_version="identity-test.v1",
        environment_name="POLISYOS_TEST_IDENTITY_WORKER_PYTHON",
        expected_python_minor="3.12",
    )
    monkeypatch.setenv(profile.environment_name, str(executable))
    selection = select_worker_executable(profile)

    initial = worker_executable_identity(selection)
    assert initial.configured_path == str(executable)
    assert initial.virtual_environment_root == str(environment.resolve())
    assert initial.executable_sha256 == hashlib.sha256(b"selected-interpreter-v1").hexdigest()
    assert (
        initial.pyvenv_cfg_sha256
        == hashlib.sha256(b"home = /opt/python\nversion = 3.12.14\n").hexdigest()
    )
    assert set(initial.to_json()) == {
        "configured_path",
        "executable_sha256",
        "virtual_environment_root",
        "pyvenv_cfg_sha256",
    }

    executable.write_bytes(b"selected-interpreter-v2")
    executable.chmod(0o700)
    replaced_binary = worker_executable_identity(selection)
    assert replaced_binary.configured_path == initial.configured_path
    assert replaced_binary.executable_sha256 != initial.executable_sha256

    metadata.write_text("home = /opt/python\nversion = 3.12.15\n", encoding="utf-8")
    replaced_metadata = worker_executable_identity(selection)
    assert replaced_metadata.configured_path == initial.configured_path
    assert replaced_metadata.virtual_environment_root == initial.virtual_environment_root
    assert replaced_metadata.executable_sha256 == replaced_binary.executable_sha256
    assert replaced_metadata.pyvenv_cfg_sha256 != replaced_binary.pyvenv_cfg_sha256


def test_worker_executable_identity_refuses_missing_or_unreadable_venv_metadata(
    tmp_path: Path, monkeypatch
) -> None:
    environment = tmp_path / "worker-venv"
    executable = environment / "bin" / "python"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"selected-interpreter")
    executable.chmod(0o700)
    profile = WorkerExecutableProfile(
        profile_id="identity-test",
        profile_version="identity-test.v1",
        environment_name="POLISYOS_TEST_IDENTITY_WORKER_PYTHON",
        expected_python_minor="3.12",
    )
    monkeypatch.setenv(profile.environment_name, str(executable))
    selection = select_worker_executable(profile)

    with pytest.raises(WorkerInterpreterUnavailableError, match="environment metadata"):
        worker_executable_identity(selection)

    metadata = environment / "pyvenv.cfg"
    metadata.write_text("version = 3.12.14\n", encoding="utf-8")
    original_open = Path.open

    def deny_metadata(path: Path, mode: str = "r", *args, **kwargs):
        if path == metadata:
            raise PermissionError("test metadata read refusal")
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", deny_metadata)
    with pytest.raises(WorkerInterpreterUnavailableError, match="environment metadata"):
        worker_executable_identity(selection)


def test_worker_memory_reservation_receipt_survives_lease_release(
    tmp_path: Path, monkeypatch
) -> None:
    from polisyos.core.resources import reservation as shared_reservation

    profile = WorkerInvocationProfile(
        profile_id="worker-small",
        profile_version="v1",
        input_form="wide_row",
        partition_strategy="whole_input_only",
        max_request_bytes=8,
        max_response_bytes=6,
        max_runtime_ms=1_000,
    )
    executable_profile = WorkerExecutableProfile(
        profile_id="worker-small",
        profile_version="worker-small.executable.v1",
        environment_name="POLISYOS_TEST_WORKER_PYTHON",
        expected_python_minor="3.12",
    )
    executable = tmp_path / "worker-python"
    executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    executable.chmod(0o700)
    monkeypatch.setenv(executable_profile.environment_name, str(executable))
    selection = select_worker_executable(executable_profile)
    monkeypatch.setattr(shared_reservation, "available_memory_bytes", lambda: (64, "test"))
    args = {
        "profile": profile,
        "operation": "probe",
        "request_bytes": 8,
        "response_bytes_estimate": 6,
        "runtime_ms": 1_000,
        "rows": 1,
        "columns": 1,
        "estimated_peak_bytes": 64,
        "observed_capacity": (64, "test"),
    }
    preflight = preflight_worker_invocation(**args)

    with reserve_worker_invocation(preflight, reservation_dir=tmp_path / "leases") as lease:
        completed = replace(preflight, executable=selection, reservation=lease)
        assert lease.reserved_bytes == 64
        assert list((tmp_path / "leases").glob("*.lease"))

    assert not list((tmp_path / "leases").glob("*.lease"))
    archived = completed.to_json()
    assert archived["admission_scope"] == "cross_process_memory_lease"
    assert archived["memory_reservation"]["released_after_invocation"] is True
    assert (
        verify_worker_invocation_receipt(
            archived,
            **args,
            executable_profile=executable_profile,
            require_reservation=True,
        )
        == preflight
    )

    removed = dict(archived)
    removed["memory_reservation"] = None
    removed["admission_scope"] = "preflight_only"
    with pytest.raises(WorkerCapacityInputError, match="reservation receipt is missing"):
        verify_worker_invocation_receipt(
            removed,
            **args,
            executable_profile=executable_profile,
            require_reservation=True,
        )


@pytest.mark.parametrize(
    (
        "request_bytes",
        "response_bytes",
        "runtime_ms",
        "rows",
        "columns",
        "peak_bytes",
        "capacity",
    ),
    [
        (9, 6, 1_000, 4, 2, 32, (32, "test-capacity")),
        (8, 7, 1_000, 4, 2, 32, (32, "test-capacity")),
        (8, 6, 1_001, 4, 2, 32, (32, "test-capacity")),
        (8, 6, 1_000, 5, 2, 32, (32, "test-capacity")),
        (8, 6, 1_000, 4, 3, 32, (32, "test-capacity")),
        (8, 6, 1_000, 4, 2, 33, (32, "test-capacity")),
        (8, 6, 1_000, 4, 2, 32, (None, "unknown")),
    ],
)
def test_worker_resource_preflight_refuses_each_exceeded_or_unknown_dimension(
    request_bytes: int,
    response_bytes: int,
    runtime_ms: int,
    rows: int,
    columns: int,
    peak_bytes: int,
    capacity: tuple[int | None, str],
) -> None:
    profile = WorkerInvocationProfile(
        profile_id="worker-small",
        profile_version="v1",
        input_form="wide_row",
        partition_strategy="whole_input_only",
        max_request_bytes=8,
        max_response_bytes=6,
        max_runtime_ms=1_000,
        max_rows=4,
        max_columns=2,
    )

    with pytest.raises(WorkerCapacityUnavailableError) as caught:
        preflight_worker_invocation(
            profile=profile,
            operation="probe",
            request_bytes=request_bytes,
            response_bytes_estimate=response_bytes,
            runtime_ms=runtime_ms,
            rows=rows,
            columns=columns,
            estimated_peak_bytes=peak_bytes,
            observed_capacity=capacity,
        )

    assert caught.value.decision.requested is not None
    assert caught.value.decision.unit in {"byte", "millisecond", "row", "column"}


def test_worker_resource_preflight_rejects_malformed_capacity_inputs() -> None:
    profile = WorkerInvocationProfile(
        profile_id="worker-small",
        profile_version="v1",
        input_form="wide_row",
        partition_strategy="whole_input_only",
        max_request_bytes=8,
        max_response_bytes=6,
        max_runtime_ms=1_000,
    )
    with pytest.raises(WorkerCapacityInputError, match="nonnegative integers"):
        preflight_worker_invocation(
            profile=profile,
            operation="probe",
            request_bytes=-1,
            response_bytes_estimate=1,
            runtime_ms=1,
            rows=2,
            columns=4,
            estimated_peak_bytes=4,
            observed_capacity=(8, "test-capacity"),
        )


def test_worker_resource_receipt_readback_rejects_removed_limit_record() -> None:
    profile = WorkerInvocationProfile(
        profile_id="worker-small",
        profile_version="v1",
        input_form="wide_row",
        partition_strategy="whole_input_only",
        max_request_bytes=8,
        max_response_bytes=6,
        max_runtime_ms=1_000,
        max_rows=4,
        max_columns=2,
    )
    args = {
        "profile": profile,
        "operation": "probe",
        "request_bytes": 8,
        "response_bytes_estimate": 6,
        "runtime_ms": 1_000,
        "rows": 4,
        "columns": 2,
        "estimated_peak_bytes": 32,
        "observed_capacity": (32, "test-capacity"),
    }
    receipt = preflight_worker_invocation(**args)
    assert verify_worker_invocation_receipt(receipt.to_json(), **args) == receipt

    changed = receipt.to_json()
    changed["limits"].pop()
    with pytest.raises(WorkerCapacityInputError, match="limit records are incomplete"):
        verify_worker_invocation_receipt(changed, **args)
