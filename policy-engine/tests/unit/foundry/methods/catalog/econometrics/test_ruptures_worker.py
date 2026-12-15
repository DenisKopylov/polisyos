"""Verify the selected ruptures worker boundary and its candidate result binding."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from polisyos.foundry.methods.catalog.econometrics import _ruptures_worker as worker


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
    assert worker.worker_available() is False
    with pytest.raises(worker.WorkerUnavailableError, match="absolute interpreter"):
        worker.run_breaks([0.0, 1.0], operation="pelt", model="l2")

    monkeypatch.setenv("POLISYOS_RUPTURES_WORKER_PYTHON", "python3")
    assert worker.worker_available() is False


def test_invalid_request_options_fail_before_worker_launch(monkeypatch):
    monkeypatch.setattr(
        worker, "_exchange", lambda *args: pytest.fail("invalid input reached worker launch")
    )
    with pytest.raises(ValueError, match="unsupported ruptures cost model"):
        worker.run_breaks([0.0, 1.0], operation="pelt", model="cosine")
    with pytest.raises(ValueError, match="finite positive"):
        worker.run_breaks([0.0, 1.0], operation="pelt", model="l2", penalty=0.0)
    with pytest.raises(ValueError, match="PELT"):
        worker.run_breaks([0.0, 1.0], operation="pelt", model="l2", breaks=1)
    with pytest.raises(ValueError, match="Binseg uses breaks"):
        worker.run_breaks([0.0, 1.0], operation="binseg", model="l2", penalty=2.0)
    with pytest.raises(ValueError, match="100000-value"):
        worker.run_breaks([0.0] * 100_001, operation="pelt", model="l2")


def test_fake_worker_duplicate_response_is_a_binding_refusal(tmp_path, monkeypatch):
    profile = _profile(tmp_path)
    executable = tmp_path / "fake-python"
    executable.write_text("fake executable placeholder\n", encoding="utf-8")
    monkeypatch.setattr(worker, "_worker_directory", lambda: profile)
    monkeypatch.setenv("POLISYOS_RUPTURES_WORKER_PYTHON", str(executable))
    monkeypatch.setattr(
        worker,
        "_exchange",
        lambda executable, script, directory, request_bytes: (
            b'{"schema":"polisyos.ruptures.response.v1","schema":"polisyos.ruptures.response.v1"}'
        ),
    )

    with pytest.raises(worker.WorkerBindingError, match="duplicate"):
        worker.run_breaks([0.0, 0.0, 10.0, 10.0], operation="pelt", model="l2")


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
        "schema": "polisyos.ruptures.response.v1",
        "request_sha256": request_sha256,
        "python": "3.12.1",
        "versions": {"ruptures": "1.1.10"},
        "breakpoints": points,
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
        )


@pytest.fixture
def selected_worker(monkeypatch):
    configured = os.environ.get("POLISYOS_RUPTURES_WORKER_PYTHON")
    if not configured:
        pytest.skip("Configure POLISYOS_RUPTURES_WORKER_PYTHON for the real profile control")
    executable = Path(configured)
    assert executable.is_absolute() and executable.is_file()
    monkeypatch.setenv("POLISYOS_RUPTURES_WORKER_PYTHON", str(executable))


def test_real_profile_probe_and_bounded_pelt_binseg_results(selected_worker, monkeypatch, tmp_path):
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

    monkeypatch.setenv("POLISYOS_RUPTURES_WORKER_PYTHON", str(tmp_path / "changed-worker-profile"))
    assert worker.worker_available() is False
