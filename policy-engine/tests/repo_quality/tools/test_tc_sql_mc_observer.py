"""Integration checks that the SQL witness stays outside test serialization."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

PRODUCT_ROOT = Path(__file__).resolve().parents[3]
CHECKOUT_ROOT = PRODUCT_ROOT.parent
OBSERVER_ROOT = PRODUCT_ROOT / "tools/quality/testing/tc_sql_mc_witness"
RUN_CASE = OBSERVER_ROOT / "run_case.py"
TARGET = "tests/unit/common/test_canonical_v3.py::test_bounded_codec_refuses_large_string_before_materialization"
PHASE = "bounded_codec"


def _receipt_module() -> object:
    spec = importlib.util.spec_from_file_location(
        "_policyos_observer_receipt", OBSERVER_ROOT / "observer_receipt.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as stream:
        json.dump(payload, stream, sort_keys=True)


def _prepare_observed_output(root: Path) -> Path:
    root.mkdir()
    index = root / "git-index.json"
    _write_json(index, {})
    return index


def _run_baseline(root: Path) -> subprocess.CompletedProcess[str]:
    root.mkdir()
    command = [
        sys.executable,
        "-B",
        "-m",
        "pytest",
        "-q",
        "-ra",
        "--tb=short",
        "-o",
        f"cache_dir={root / 'pytest-cache'}",
        f"--basetemp={root / 'pytest-tmp'}",
        f"--junitxml={root / 'junit.xml'}",
        TARGET,
    ]
    env = dict(os.environ)
    for name in ("E02C_OUT", "E02C_ROOT", "E02C_INDEX", "E02C_PHASE"):
        env.pop(name, None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.pop("PYTEST_ADDOPTS", None)
    original_paths = [
        entry
        for entry in env.get("PYTHONPATH", "").split(os.pathsep)
        if entry and Path(entry).resolve() != OBSERVER_ROOT.resolve()
    ]
    if original_paths:
        env["PYTHONPATH"] = os.pathsep.join(original_paths)
    else:
        env.pop("PYTHONPATH", None)
    return subprocess.run(
        command,
        cwd=PRODUCT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def _run_observed(
    root: Path, index: Path, *, failure_plugin: bool = False, crash: bool = False
) -> tuple[subprocess.CompletedProcess[str], Path]:
    output, scratch = root / "output", root / "scratch"
    output.mkdir(parents=True)
    # The documented operator opens these two wrapper redirections first.
    (output / "commands").mkdir()
    for stream in ("stdout", "stderr"):
        (output / "commands" / f"{PHASE}.wrapper.{stream}").touch(exist_ok=False)
    _write_json(output / "pins.json", {"expected_nodes": {PHASE: [TARGET]}})
    plugin_root = root / "plugins"
    plugin_root.mkdir(parents=True)
    env = dict(os.environ)
    env.update(
        E02C_ROOT=str(CHECKOUT_ROOT),
        E02C_OUT=str(output),
        E02C_INDEX=str(index),
        E02C_PHASE=PHASE,
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONPATH=os.pathsep.join((str(OBSERVER_ROOT), str(plugin_root), str(PRODUCT_ROOT))),
    )
    if crash:
        (plugin_root / "observer_crash.py").write_text(
            """import os
from pathlib import Path

def pytest_runtest_logreport(report):
    with (Path(os.environ['E02C_OUT']) / 'independent-phases').open('a') as stream:
        print(report.nodeid, report.when, report.outcome, file=stream)

def pytest_sessionstart(session):
    import cloud_observer
    def stop_writer(*args, **kwargs):
        os._exit(73)
    cloud_observer._atomic_write_text = stop_writer
""",
            encoding="utf-8",
        )
        env["PYTEST_ADDOPTS"] = "-p observer_crash"
    elif failure_plugin:
        (plugin_root / "observer_failure_plugin.py").write_text(
            """def pytest_sessionstart(session):
    import cloud_observer

    def fail_writer(*args, **kwargs):
        raise AssertionError("injected observer write failure")

    cloud_observer._atomic_write_text = fail_writer
"""
        )
        env["PYTEST_ADDOPTS"] = "-p observer_failure_plugin"
    else:
        env.pop("PYTEST_ADDOPTS", None)
    command = [
        sys.executable,
        "-B",
        str(RUN_CASE),
        "--phase",
        PHASE,
        "--out",
        str(output),
        "--scratch",
        str(scratch),
        "--memory-cap-bytes",
        str(2 * 1024 * 1024 * 1024),
        "--disk-floor-bytes",
        "0",
        "--output-floor-bytes",
        "0",
        "--timeout-seconds",
        "120",
        TARGET,
    ]
    return (
        subprocess.run(
            command,
            cwd=PRODUCT_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=150,
            check=False,
        ),
        output,
    )


def _junit_call_status(path: Path) -> tuple[int, int, int]:
    report = path.read_bytes()

    def count(tag: bytes) -> int:
        return len(re.findall(rb"<" + tag + rb"(?:\s|>)", report))

    return count(b"testcase"), count(b"failure"), count(b"error")


def test_real_codec_child_matches_without_and_with_the_observer(tmp_path: Path) -> None:
    """The shared json.dumps restriction preserves the real test result."""
    baseline = _run_baseline(tmp_path / "baseline")
    assert baseline.returncode == 0, baseline.stdout + baseline.stderr
    assert _junit_call_status(tmp_path / "baseline/junit.xml") == (1, 0, 0)

    index = _prepare_observed_output(tmp_path / "observed")
    observed, output = _run_observed(tmp_path / "observed-run", index)
    assert observed.returncode == 0, observed.stdout + observed.stderr
    command = json.loads((output / "commands" / f"{PHASE}.command.json").read_bytes())
    assert command["exit_code"] == baseline.returncode
    assert command["junit_present"] is True
    junit = output / "commands" / f"{PHASE}.junit.xml"
    assert _junit_call_status(junit) == (1, 0, 0)
    assert command["observer_receipt"]["status"] == "recorded"
    receipts = list((output / "observations").glob(f"{PHASE}-pytest-*.json"))
    (receipt,) = receipts
    payload = json.loads(receipt.read_bytes())
    assert payload["collection_comparison"]["exact_order_match"] is True
    assert any(
        row["nodeid"] == TARGET and row["when"] == "call" and row["outcome"] == "passed"
        for row in payload["reports"]
    )
    assert not any(row.get("observer_error") for row in payload["owner_events"])

    mismatch = _receipt_module().observer_receipt_status(
        receipt, phase=PHASE, pid=command["pid"], exit_code=0, expected_nodes=["replacement"]
    )
    assert mismatch["status"] == "collection_mismatch"
    prior = receipt.read_bytes()
    env = dict(os.environ, E02C_ROOT=str(CHECKOUT_ROOT))
    # Admission precedes another child or any overwrite of the original evidence.
    for phase, reason in [
        (PHASE, "already exists"),
        ("../escape", "phase key"),
        ("other", "admission"),
    ]:
        args = list(observed.args)
        args[args.index("--phase") + 1] = phase
        duplicate = subprocess.run(
            args, env=env, capture_output=True, text=True, timeout=20, check=False
        )
        assert duplicate.returncode == 2 and reason in duplicate.stderr
        assert receipt.read_bytes() == prior
    withheld = receipt.with_suffix(receipt.suffix + ".withheld")
    receipt.rename(withheld)
    assert withheld.is_file()
    receipt_module = _receipt_module()
    lost = receipt_module.observer_receipt_status(
        receipt,
        phase=PHASE,
        expected_nodes=[TARGET],
        pid=command["pid"],
        exit_code=command["exit_code"],
    )
    assert lost["status"] == "missing"
    assert _junit_call_status(junit) == (1, 0, 0)


def test_observer_write_failure_does_not_relabel_a_passing_child(
    tmp_path: Path,
) -> None:
    """A failed observer receipt remains separate from the pytest result."""
    index = _prepare_observed_output(tmp_path / "inputs")
    completed, output = _run_observed(tmp_path / "failure-run", index, failure_plugin=True)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    command = json.loads((output / "commands" / f"{PHASE}.command.json").read_bytes())
    assert command["exit_code"] == 0
    assert command["junit_present"] is True
    assert _junit_call_status(output / "commands" / f"{PHASE}.junit.xml") == (1, 0, 0)
    assert command["observer_receipt"]["status"] == "writer_failed"
    assert command["origin_output"]["status"] == "present"
    assert command["origin_output"]["source_identity_status"] == "not_reconciled_by_run_case"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(b"", "empty"), (b"{", "invalid_json")],
)
def test_empty_and_malformed_observer_outputs_have_distinct_states(
    tmp_path: Path, raw: bytes, expected: str
) -> None:
    path = tmp_path / "receipt.json"
    path.write_bytes(raw)
    module = _receipt_module()
    result = module.observer_receipt_status(
        path, phase=PHASE, pid=1, exit_code=0, expected_nodes=[TARGET]
    )
    assert result["status"] == expected


def test_successful_exit_with_a_missing_call_phase_is_incomplete(
    tmp_path: Path,
) -> None:
    """A zero process exit cannot fill a missing semantic phase."""
    path = tmp_path / "receipt.json"
    _write_json(
        path,
        {
            "phase": PHASE,
            "pid": 17,
            "exitstatus": 0,
            "collection": [TARGET],
            "collection_comparison": {
                "exact_order_match": True,
                "expected_count": 1,
                "actual_count": 1,
            },
            "reports": [
                {"nodeid": TARGET, "when": "setup", "outcome": "passed"},
                {"nodeid": TARGET, "when": "teardown", "outcome": "passed"},
            ],
            "owner_events": [],
            "bounded_code_capture": {
                "completion": "normal_exit_receipt_required",
            },
        },
    )
    module = _receipt_module()
    result = module.observer_receipt_status(
        path, phase=PHASE, pid=17, exit_code=0, expected_nodes=[TARGET]
    )
    assert result["status"] == "missing_phase"
    data = json.loads(path.read_bytes())
    for outcome, code in (("skipped", 0), ("failed", 1)):
        data["reports"][0]["outcome"] = outcome
        data["exitstatus"] = code
        stopped = tmp_path / (outcome + ".json")
        _write_json(stopped, data)
        result = module.observer_receipt_status(
            stopped, phase=PHASE, pid=17, exit_code=code, expected_nodes=[TARGET]
        )
        assert result["status"] == "recorded" and result["setup_prevented_call"] == [TARGET]


def test_abrupt_observer_exit_preserves_independent_phase_results(tmp_path: Path) -> None:
    """An interrupted writer is not a test failure or a complete receipt."""
    index = _prepare_observed_output(tmp_path / "inputs")
    completed, output = _run_observed(tmp_path / "crash", index, crash=True)
    command = json.loads((output / "commands" / f"{PHASE}.command.json").read_bytes())
    assert completed.returncode == command["exit_code"] == 73
    assert command["observer_receipt"]["status"] == "missing_after_nonzero_exit"
    assert command["origin_output"]["status"] == "missing"
    assert (output / "independent-phases").read_text().splitlines() == [
        f"{TARGET} {when} passed" for when in ("setup", "call", "teardown")
    ]
