"""Verify the selected ruptures worker boundary and its candidate result binding."""

from __future__ import annotations

import hashlib
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import get_type_hints

import pytest

from polisyos.foundry.methods.catalog.econometrics import _ruptures_worker as worker


def test_unavailable_worker_capacity_type_reopens_at_runtime() -> None:
    from polisyos.core.contracts import ResolvedLimit

    assert get_type_hints(worker.WorkerUnavailableError.__init__)["capacity_decision"] == (
        ResolvedLimit | None
    )


def _write_profile(directory: Path) -> Path:
    directory.mkdir(parents=True)
    (directory / "worker.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
    (directory / "pyproject.toml").write_text(
        "[project]\n"
        'name = "polisyos-ruptures-worker"\n'
        'version = "1.0.0"\n'
        'requires-python = ">=3.12,<3.13"\n'
        'dependencies = ["ruptures==1.1.10"]\n',
        encoding="utf-8",
    )
    (directory / ".python-version").write_text("3.12\n", encoding="utf-8")
    (directory / "README.md").write_text("test profile\n", encoding="utf-8")
    (directory / "uv.lock").write_text(
        "[[package]]\n"
        'name = "polisyos-ruptures-worker"\n'
        'version = "1.0.0"\n'
        'source = { virtual = "." }\n\n'
        "[[package]]\n"
        'name = "ruptures"\n'
        'version = "1.1.10"\n'
        'source = { registry = "https://pypi.org/simple" }\n',
        encoding="utf-8",
    )
    return directory


def _profile(tmp_path: Path) -> Path:
    return _write_profile(tmp_path / "workers" / worker.PROFILE_ID)


def _fake_interpreter(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Build a symlinked interpreter and the metadata of its isolated venv."""
    environment = tmp_path / "test-python-environment"
    binary_dir = environment / "bin"
    binary_dir.mkdir(parents=True)
    metadata = environment / "pyvenv.cfg"
    metadata.write_text(
        "home = /opt/python312\ninclude-system-site-packages = false\nversion = 3.12.4\n",
        encoding="utf-8",
    )
    target = environment / "python-target"
    target.write_bytes(b"#!/bin/sh\nexit 0\n")
    target.chmod(0o700)
    configured = binary_dir / "python"
    configured.symlink_to(target)
    return configured, target, metadata


def _profile_setting(max_rows: int, rbf_max_rows: int, max_working_set_bytes: int) -> str:
    return json.dumps(
        {
            "schema": "polisyos.ruptures.resource-profile.v2",
            "max_rows": max_rows,
            "rbf_max_rows": rbf_max_rows,
            "max_working_set_bytes": max_working_set_bytes,
        },
        sort_keys=True,
        separators=(",", ":"),
    )


@pytest.fixture(autouse=True)
def _default_operator_resource_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(worker._RESOURCE_PROFILE_ENV, worker._DEFAULT_RESOURCE_PROFILE_ID)


def test_worker_directory_uses_only_fixed_source_layout(tmp_path, monkeypatch):
    checkout = tmp_path / "checkout"
    product = checkout / "policy-engine"
    source_module = (
        product / "src/polisyos/foundry/methods/catalog/econometrics/_ruptures_worker.py"
    )
    source_module.parent.mkdir(parents=True)
    source_module.touch()
    (product / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    source_profile = _write_profile(product / "workers" / worker.PROFILE_ID)
    monkeypatch.setattr(worker, "__file__", str(source_module))
    assert worker._worker_directory() == source_profile

    venv_module = (
        product / ".venv/lib/python3.14/site-packages/polisyos/foundry/methods/catalog/"
        "econometrics/_ruptures_worker.py"
    )
    venv_module.parent.mkdir(parents=True)
    venv_module.touch()
    monkeypatch.setattr(worker, "__file__", str(venv_module))
    with pytest.raises(worker.WorkerUnavailableError, match="profile assets"):
        worker._worker_directory()


def test_missing_or_relative_interpreter_is_unavailable(monkeypatch):
    monkeypatch.delenv("POLISYOS_RUPTURES_WORKER_PYTHON", raising=False)
    monkeypatch.setattr(
        worker._worker_process,
        "observe_available_worker_memory",
        lambda: (128 * 1024 * 1024, "test"),
    )
    assert worker.worker_available() is False
    with pytest.raises(worker.WorkerUnavailableError, match="executable profile"):
        worker.run_breaks([0.0, 1.0], operation="pelt", model="l2")

    monkeypatch.setenv("POLISYOS_RUPTURES_WORKER_PYTHON", "python3")
    assert worker.worker_available() is False


def test_invalid_request_options_fail_before_worker_launch(monkeypatch):
    monkeypatch.setattr(
        worker, "_exchange", lambda *args: pytest.fail("invalid input reached worker launch")
    )
    monkeypatch.setattr(
        worker,
        "_worker_directory",
        lambda: pytest.fail("resource refusal must happen before profile resolution"),
    )
    with pytest.raises(ValueError, match="unsupported ruptures cost model"):
        worker.run_breaks([0.0, 1.0], operation="pelt", model="cosine")
    with pytest.raises(ValueError, match="finite positive"):
        worker.run_breaks([0.0, 1.0], operation="pelt", model="l2", penalty=0.0)
    with pytest.raises(ValueError, match="PELT"):
        worker.run_breaks([0.0, 1.0], operation="pelt", model="l2", breaks=1)
    with pytest.raises(ValueError, match="Binseg uses breaks"):
        worker.run_breaks([0.0, 1.0], operation="binseg", model="l2", penalty=2.0)
    with pytest.raises(
        worker.WorkerUnavailableError,
        match="rows request 100001 row exceeds selected capacity 100000 row",
    ) as caught:
        worker.run_breaks([0.0] * 100_001, operation="pelt", model="l2")
    assert caught.value.capacity_decision.unit == "row"
    assert caught.value.capacity_decision.effective == 100_000


def test_operator_profile_selects_row_capacity_without_task_input(monkeypatch):
    monkeypatch.setattr(
        worker,
        "_exchange",
        lambda *args, **kwargs: pytest.fail("over-limit default input reached worker launch"),
    )
    monkeypatch.setattr(
        worker,
        "_worker_directory",
        lambda: pytest.fail("over-limit default input reached profile resolution"),
    )
    signal = [0.0] * 100_001

    with pytest.raises(worker.WorkerUnavailableError, match="selected capacity 100000 row"):
        worker.run_breaks(signal, operation="pelt", model="l2")

    monkeypatch.setenv(worker._RESOURCE_PROFILE_ENV, worker._EXTENDED_RESOURCE_PROFILE_ID)
    profile = worker._selected_operator_resource_profile()
    assert profile.invocation_profile.max_rows == 200_000
    assert profile.max_rows == 200_000
    assert profile.max_working_set_bytes == 384 * 1024 * 1024


def test_operator_resource_setting_uses_worker_process_environment_boundary(monkeypatch) -> None:
    observed: list[tuple[str, str]] = []

    def read_setting(name: str, default: str) -> str:
        observed.append((name, default))
        return worker._EXTENDED_RESOURCE_PROFILE_ID

    monkeypatch.setattr(worker._worker_process, "read_worker_setting", read_setting)

    profile = worker._selected_operator_resource_profile()

    assert observed == [(worker._RESOURCE_PROFILE_ENV, worker._DEFAULT_RESOURCE_PROFILE_ID)]
    assert (
        profile.profile_id
        == worker._OPERATOR_RESOURCE_PRESETS[worker._EXTENDED_RESOURCE_PROFILE_ID].profile_id
    )


@pytest.mark.parametrize("name", ["HOME", " POLISYOS_WORKER_PROFILE", "POLISYOS_WORKER_PROFILE "])
def test_worker_setting_reader_rejects_unowned_or_noncanonical_names(name: str) -> None:
    with pytest.raises(ValueError, match="canonical PolicyOS environment name"):
        worker._worker_process.read_worker_setting(name, "default")


def test_worker_setting_reader_requires_a_text_default() -> None:
    with pytest.raises(TypeError, match="default must be text"):
        worker._worker_process.read_worker_setting("POLISYOS_WORKER_PROFILE", None)  # type: ignore[arg-type]


def test_operator_profile_identity_is_stable_for_presets_and_typed_settings():
    preset = worker._parse_operator_resource_profile(worker._EXTENDED_RESOURCE_PROFILE_ID)
    custom = worker._parse_operator_resource_profile(
        _profile_setting(200_000, 3_200, 384 * 1024 * 1024)
    )
    reordered_setting = json.dumps(
        {
            "max_working_set_bytes": 384 * 1024 * 1024,
            "rbf_max_rows": 3_200,
            "max_rows": 200_000,
            "schema": "polisyos.ruptures.resource-profile.v2",
        }
    )

    assert preset.profile_id == custom.profile_id
    assert worker._parse_operator_resource_profile(reordered_setting).profile_id == (
        custom.profile_id
    )
    assert custom.profile_id.startswith("ruptures-1110.resource.v2.")
    assert custom.to_worker_mapping() == json.loads(custom.to_worker_json())


def test_extended_operator_profile_admits_100001_rows_and_binds_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from polisyos.core.resources import reservation as shared_reservation

    profile_dir = _profile(tmp_path)
    executable, _target, metadata = _fake_interpreter(tmp_path)
    monkeypatch.setattr(worker, "_worker_directory", lambda: profile_dir)
    monkeypatch.setenv("POLISYOS_RUPTURES_WORKER_PYTHON", str(executable))
    custom_setting = _profile_setting(100_003, 3_200, 384 * 1024 * 1024)
    monkeypatch.setenv(worker._RESOURCE_PROFILE_ENV, custom_setting)
    monkeypatch.setenv("POLISYOS_RESOURCE_RESERVATION_DIR", str(tmp_path / "leases"))
    operator_profile = worker._selected_operator_resource_profile()
    signal = [0.0] * 100_001
    request_bytes = worker._request_bytes(
        operation="pelt",
        signal_values=signal,
        model="l2",
        min_size=2,
        penalty=1.0,
        breaks=0,
    )
    estimated_peak = worker._estimated_peak_bytes("l2", len(signal), len(request_bytes))
    available = max(estimated_peak, operator_profile.max_working_set_bytes)
    monkeypatch.setattr(
        worker._worker_process,
        "observe_available_worker_memory",
        lambda: (available, "test_extended_profile"),
    )
    monkeypatch.setattr(
        shared_reservation,
        "available_memory_bytes",
        lambda: (available, "test_extended_profile"),
    )

    selected_executable = executable

    def exchange(executable_path, script, directory, raw_request, *, resource_profile):
        assert executable_path == str(selected_executable)
        assert resource_profile.profile_id == operator_profile.profile_id
        return json.dumps(
            {
                "schema": "polisyos.ruptures.response.v2",
                "request_sha256": hashlib.sha256(raw_request).hexdigest(),
                "python": "3.12.4",
                "versions": {"ruptures": "1.1.10"},
                "breakpoints": [50_000],
                "resource_profile": resource_profile.to_worker_mapping(),
                "active_max_rows": 100_003,
            }
        ).encode()

    monkeypatch.setattr(worker, "_exchange", exchange)
    breakpoints, provenance = worker.run_breaks(signal, operation="pelt", model="l2")

    assert breakpoints == [50_000]
    assert provenance["operator_resource_profile"] == operator_profile.to_worker_mapping()
    assert provenance["active_max_rows"] == 100_003
    assert provenance["resource_preflight"]["rows"] == len(signal)
    assert provenance["resource_preflight"]["profile_version"] == (operator_profile.profile_id)
    identity = provenance["executable_identity"]
    assert provenance["interpreter"] == str(executable)
    assert identity["configured_path"] == str(executable)
    assert identity["virtual_environment_root"] == str(metadata.parent.resolve())
    assert identity["executable_sha256"] == hashlib.sha256(executable.read_bytes()).hexdigest()
    assert identity["pyvenv_cfg_sha256"] == hashlib.sha256(metadata.read_bytes()).hexdigest()


def test_unknown_operator_profile_refuses_before_worker_launch(monkeypatch):
    monkeypatch.setenv(worker._RESOURCE_PROFILE_ENV, "ruptures-1110.rows-999k.v1")
    monkeypatch.setattr(
        worker,
        "_worker_directory",
        lambda: pytest.fail("unknown operator profile reached profile resolution"),
    )

    with pytest.raises(worker.WorkerUnavailableError, match="profile is invalid"):
        worker.run_breaks([0.0, 1.0], operation="pelt", model="l2")


@pytest.mark.parametrize(
    "setting",
    [
        _profile_setting(100_003, True, 384 * 1024 * 1024),
        _profile_setting(100_003, 100_004, 384 * 1024 * 1024),
        _profile_setting(100_003, 3_200, 128 * 1024 * 1024),
        '{"schema":"polisyos.ruptures.resource-profile.v2",'
        '"max_rows":100003,"max_rows":100003,"rbf_max_rows":3200,'
        '"max_working_set_bytes":402653184}',
        _profile_setting(100_003, 3_200, 384 * 1024 * 1024).replace(
            '"schema":"polisyos.ruptures.resource-profile.v2"',
            '"schema":"polisyos.ruptures.resource-profile.v1"',
        ),
        _profile_setting(100_003, 3_200, 384 * 1024 * 1024).replace(
            '"max_working_set_bytes":402653184',
            '"max_working_set_bytes":402653184,"max_runtime_ms":60001',
        ),
    ],
)
def test_malformed_operator_profile_controls_fail_closed(setting, monkeypatch):
    monkeypatch.setenv(worker._RESOURCE_PROFILE_ENV, setting)
    with pytest.raises(worker.WorkerUnavailableError, match="profile is invalid"):
        worker.run_breaks([0.0, 1.0], operation="pelt", model="l2")


@pytest.mark.parametrize(
    ("profile_id", "rows", "effective_rows"),
    [
        (worker._DEFAULT_RESOURCE_PROFILE_ID, 2_501, 2_500),
        (worker._EXTENDED_RESOURCE_PROFILE_ID, 3_201, 3_200),
    ],
)
def test_rbf_quadratic_memory_model_has_profile_specific_row_refusal(
    profile_id: str,
    rows: int,
    effective_rows: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(worker._RESOURCE_PROFILE_ENV, profile_id)
    monkeypatch.setattr(
        worker,
        "_worker_directory",
        lambda: pytest.fail("RBF over-limit input reached profile resolution"),
    )

    with pytest.raises(worker.WorkerUnavailableError, match="selected capacity") as caught:
        worker.run_breaks([0.0] * rows, operation="pelt", model="rbf")

    assert caught.value.capacity_decision.effective == effective_rows


def test_input_json_byte_estimate_refuses_before_full_request_encoding():
    signal = [1.7976931348623157e308] * 350_000
    with pytest.raises(ValueError, match="8-MiB protocol limit"):
        worker._request_bytes(
            operation="pelt",
            signal_values=signal,
            model="l2",
            min_size=2,
            penalty=1.0,
            breaks=0,
        )


def test_insufficient_or_unknown_worker_memory_refuses_before_profile_or_launch(monkeypatch):
    monkeypatch.setattr(
        worker._worker_process, "observe_available_worker_memory", lambda: (1, "test")
    )
    monkeypatch.setattr(
        worker,
        "_worker_directory",
        lambda: pytest.fail("capacity refusal must happen before profile launch"),
    )

    with pytest.raises(worker.WorkerUnavailableError, match="capacity preflight refused") as caught:
        worker.run_breaks([0.0, 1.0], operation="pelt", model="l2")
    assert caught.value.capacity_decision.effective == 1

    monkeypatch.setattr(
        worker._worker_process,
        "observe_available_worker_memory",
        lambda: (None, "unknown"),
    )
    with pytest.raises(worker.WorkerUnavailableError, match="working_set capacity is unknown"):
        worker.run_breaks([0.0, 1.0], operation="pelt", model="l2")


def test_fake_worker_duplicate_response_is_a_binding_refusal(tmp_path, monkeypatch):
    profile = _profile(tmp_path)
    executable, _target, _metadata = _fake_interpreter(tmp_path)
    monkeypatch.setattr(worker, "_worker_directory", lambda: profile)
    monkeypatch.setenv("POLISYOS_RUPTURES_WORKER_PYTHON", str(executable))
    monkeypatch.setattr(
        worker._worker_process,
        "observe_available_worker_memory",
        lambda: (128 * 1024 * 1024, "test"),
    )
    monkeypatch.setattr(
        worker,
        "_exchange",
        lambda executable, script, directory, request_bytes, **kwargs: (
            b'{"schema":"polisyos.ruptures.response.v2","schema":"polisyos.ruptures.response.v2"}'
        ),
    )

    with pytest.raises(worker.WorkerBindingError, match="duplicate"):
        worker.run_breaks([0.0, 0.0, 10.0, 10.0], operation="pelt", model="l2")


def test_response_from_different_operator_profile_is_refused():
    expected_profile = worker._parse_operator_resource_profile(worker._DEFAULT_RESOURCE_PROFILE_ID)
    wrong_profile = worker._parse_operator_resource_profile(worker._EXTENDED_RESOURCE_PROFILE_ID)
    response = {
        "schema": "polisyos.ruptures.response.v2",
        "request_sha256": "a" * 64,
        "python": "3.12.1",
        "versions": {"ruptures": "1.1.10"},
        "breakpoints": [2],
        "resource_profile": wrong_profile.to_worker_mapping(),
        "active_max_rows": 200_000,
    }
    with pytest.raises(worker.WorkerBindingError, match="does not match operator selection"):
        worker._validate_response(
            json.dumps(response).encode(),
            request_sha256="a" * 64,
            expected_versions={"ruptures": "1.1.10"},
            signal_size=4,
            min_size=2,
            operation="pelt",
            breaks=0,
            model="l2",
            resource_profile=expected_profile,
        )


def test_response_active_model_limit_is_bound_to_the_selected_profile():
    profile = worker._parse_operator_resource_profile(worker._DEFAULT_RESOURCE_PROFILE_ID)
    response = {
        "schema": "polisyos.ruptures.response.v2",
        "request_sha256": "a" * 64,
        "python": "3.12.1",
        "versions": {"ruptures": "1.1.10"},
        "breakpoints": [2],
        "resource_profile": profile.to_worker_mapping(),
        "active_max_rows": profile.max_rows_for_model("l2") - 1,
    }
    with pytest.raises(worker.WorkerBindingError, match="active row limit"):
        worker._validate_response(
            json.dumps(response).encode(),
            request_sha256="a" * 64,
            expected_versions={"ruptures": "1.1.10"},
            signal_size=4,
            min_size=2,
            operation="pelt",
            breaks=0,
            model="l2",
            resource_profile=profile,
        )


def test_actual_adapter_reserves_last_capacity_and_preserves_completed_receipt(
    tmp_path: Path, monkeypatch
) -> None:
    from polisyos.core.resources import reservation as shared_reservation

    profile = _profile(tmp_path)
    executable, _target, _metadata = _fake_interpreter(tmp_path)
    monkeypatch.setattr(worker, "_worker_directory", lambda: profile)
    monkeypatch.setenv("POLISYOS_RUPTURES_WORKER_PYTHON", str(executable))
    leases = tmp_path / "leases"
    monkeypatch.setenv("POLISYOS_RESOURCE_RESERVATION_DIR", str(leases))
    signal_values = [0.0, 0.0, 10.0, 10.0]
    request = worker._request_bytes(
        operation="pelt",
        signal_values=signal_values,
        model="l2",
        min_size=2,
        penalty=1.0,
        breaks=0,
    )
    estimated_peak = 64 * 1024 * 1024 + 256 * len(signal_values) + 8 * len(request)
    monkeypatch.setattr(
        worker._worker_process,
        "observe_available_worker_memory",
        lambda: (estimated_peak, "test_last_capacity"),
    )
    monkeypatch.setattr(
        shared_reservation,
        "available_memory_bytes",
        lambda: (estimated_peak, "test_last_capacity"),
    )
    entered = threading.Event()
    release = threading.Event()
    calls = 0

    selected_executable = executable

    def exchange(executable_path, script, directory, request_bytes, *, resource_profile):
        nonlocal calls
        assert executable_path == str(selected_executable)
        calls += 1
        entered.set()
        if not release.wait(5):
            raise AssertionError("test did not release the first worker")
        return json.dumps(
            {
                "schema": "polisyos.ruptures.response.v2",
                "request_sha256": hashlib.sha256(request_bytes).hexdigest(),
                "python": "3.12.4",
                "versions": {"ruptures": "1.1.10"},
                "breakpoints": [2],
                "resource_profile": resource_profile.to_worker_mapping(),
                "active_max_rows": resource_profile.max_rows_for_model("l2"),
            }
        ).encode()

    monkeypatch.setattr(worker, "_exchange", exchange)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(
            worker.run_breaks,
            signal_values,
            operation="pelt",
            model="l2",
        )
        assert entered.wait(5)
        with pytest.raises(worker.WorkerUnavailableError, match="memory reservation refused"):
            worker.run_breaks(signal_values, operation="pelt", model="l2")
        release.set()
        breakpoints, provenance = first.result(timeout=5)

    assert calls == 1
    assert breakpoints == [2]
    assert not list(leases.glob("*.lease"))
    receipt = provenance["resource_preflight"]
    assert receipt["admission_scope"] == "cross_process_memory_lease"
    assert receipt["memory_reservation"]["requested_bytes"] == estimated_peak
    assert receipt["memory_reservation"]["released_after_invocation"] is True
    assert receipt["executable_profile"]["profile_id"] == worker.PROFILE_ID
    assert receipt["executable_profile"]["configured_path"] == str(executable)
    assert provenance["interpreter"] == str(executable)
    assert provenance["executable_identity"]["configured_path"] == str(executable)
    assert (
        provenance["executable_identity"]["executable_sha256"]
        == hashlib.sha256(executable.read_bytes()).hexdigest()
    )


@pytest.mark.parametrize("mutation", ["executable_bytes", "venv_metadata", "symlink_target"])
def test_worker_identity_refuses_same_path_environment_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutation: str
) -> None:
    from polisyos.core.resources import reservation as shared_reservation

    profile = _profile(tmp_path)
    executable, target, metadata = _fake_interpreter(tmp_path)
    monkeypatch.setattr(worker, "_worker_directory", lambda: profile)
    monkeypatch.setenv("POLISYOS_RUPTURES_WORKER_PYTHON", str(executable))
    monkeypatch.setenv("POLISYOS_RESOURCE_RESERVATION_DIR", str(tmp_path / "leases"))
    signal_values = [0.0, 0.0, 10.0, 10.0]
    request = worker._request_bytes(
        operation="pelt",
        signal_values=signal_values,
        model="l2",
        min_size=2,
        penalty=1.0,
        breaks=0,
    )
    estimated_peak = worker._estimated_peak_bytes("l2", len(signal_values), len(request))
    available = 128 * 1024 * 1024
    monkeypatch.setattr(
        worker._worker_process,
        "observe_available_worker_memory",
        lambda: (available, "test_interpreter_mutation"),
    )
    monkeypatch.setattr(
        shared_reservation,
        "available_memory_bytes",
        lambda: (available, "test_interpreter_mutation"),
    )

    def replace_during_worker(_executable, _script, _directory, raw_request, *, resource_profile):
        response = json.dumps(
            {
                "schema": "polisyos.ruptures.response.v2",
                "request_sha256": hashlib.sha256(raw_request).hexdigest(),
                "python": "3.12.4",
                "versions": {"ruptures": "1.1.10"},
                "breakpoints": [2],
                "resource_profile": resource_profile.to_worker_mapping(),
                "active_max_rows": resource_profile.max_rows_for_model("l2"),
            }
        ).encode()
        if mutation == "executable_bytes":
            target.write_bytes(b"#!/bin/sh\nexit 1\n")
            target.chmod(0o700)
        elif mutation == "venv_metadata":
            metadata.write_text(
                "home = /opt/python312\ninclude-system-site-packages = true\nversion = 3.12.4\n",
                encoding="utf-8",
            )
        else:
            replacement = tmp_path / "replacement-python"
            replacement.write_bytes(b"#!/bin/sh\nexit 2\n")
            replacement.chmod(0o700)
            executable.unlink()
            executable.symlink_to(replacement)
        return response

    monkeypatch.setattr(worker, "_exchange", replace_during_worker)
    with pytest.raises(worker.WorkerBindingError, match="interpreter changed during execution"):
        worker.run_breaks(signal_values, operation="pelt", model="l2")
    assert estimated_peak < available
    assert not list((tmp_path / "leases").glob("*.lease"))


@pytest.mark.parametrize(
    ("operation", "points", "signal_size", "breaks", "message"),
    [
        ("pelt", [0], 6, 0, "outside"),
        ("pelt", [6], 6, 0, "outside"),
        ("pelt", [1], 6, 0, "shorter than min_size"),
        ("pelt", [True], 6, 0, "strict integers"),
        ("binseg", [], 6, 1, "different Binseg break count"),
        ("binseg", [2, 4], 6, 1, "different Binseg break count"),
    ],
)
def test_invalid_breakpoint_results_are_refused(operation, points, signal_size, breaks, message):
    request_sha256 = "a" * 64
    response = {
        "schema": "polisyos.ruptures.response.v2",
        "request_sha256": request_sha256,
        "python": "3.12.1",
        "versions": {"ruptures": "1.1.10"},
        "breakpoints": points,
        "resource_profile": worker._parse_operator_resource_profile(
            worker._DEFAULT_RESOURCE_PROFILE_ID
        ).to_worker_mapping(),
        "active_max_rows": 100_000,
    }
    with pytest.raises(worker.WorkerBindingError, match=message):
        worker._validate_response(
            json.dumps(response).encode("utf-8"),
            request_sha256=request_sha256,
            expected_versions={"ruptures": "1.1.10"},
            signal_size=signal_size,
            min_size=2,
            operation=operation,
            breaks=breaks,
            model="l2",
            resource_profile=worker._parse_operator_resource_profile(
                worker._DEFAULT_RESOURCE_PROFILE_ID
            ),
        )


@pytest.fixture
def selected_worker(monkeypatch):
    configured = os.environ.get("POLISYOS_RUPTURES_WORKER_PYTHON")
    if not configured:
        pytest.skip("Configure POLISYOS_RUPTURES_WORKER_PYTHON for the real profile control")
    executable = Path(configured)
    assert executable.is_absolute() and executable.is_file()
    monkeypatch.setenv("POLISYOS_RUPTURES_WORKER_PYTHON", str(executable))


@pytest.mark.parametrize(
    "resource_setting",
    [
        worker._DEFAULT_RESOURCE_PROFILE_ID,
        worker._EXTENDED_RESOURCE_PROFILE_ID,
        _profile_setting(100_003, 3_200, 384 * 1024 * 1024),
    ],
)
def test_real_profile_probe_and_bounded_pelt_binseg_results(
    selected_worker, monkeypatch, tmp_path, resource_setting
):
    monkeypatch.setenv(worker._RESOURCE_PROFILE_ENV, resource_setting)
    operator_profile = worker._selected_operator_resource_profile()
    assert worker.worker_available() is True

    signal_values = [0.0] * 40 + [10.0] * 40
    pelt, pelt_provenance = worker.run_breaks(
        signal_values, operation="pelt", model="l2", min_size=2, penalty=1.0
    )
    binseg, binseg_provenance = worker.run_breaks(
        signal_values, operation="binseg", model="l2", min_size=2, breaks=1
    )

    assert pelt == [40]
    assert binseg == [40]
    for provenance in (pelt_provenance, binseg_provenance):
        assert provenance["profile"] == worker.PROFILE_ID
        assert provenance["candidate_only"] is True
        assert len(provenance["request_sha256"]) == 64
        assert provenance["python"].startswith("3.12.")
        assert provenance["versions"]["ruptures"] == "1.1.10"
        assert provenance["operator_resource_profile"] == operator_profile.to_worker_mapping()

    monkeypatch.setenv("POLISYOS_RUPTURES_WORKER_PYTHON", str(tmp_path / "changed-worker-profile"))
    assert worker.worker_available() is False
