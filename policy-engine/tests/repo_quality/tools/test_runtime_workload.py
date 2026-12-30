from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tools.quality.testing.runtime_workload import (
    _PROFILE_FIELDS,
    _PROFILE_SCHEMA,
    RuntimeWorkloadError,
    verify_runtime_workload_receipt,
)

PROJECT_ROOT = Path(__file__).resolve().parents[3]
PLUGIN = "tools.quality.testing.pytest_workload_receipt"


def _profile(tmp_path: Path, files: dict[str, dict[str, str]]) -> Path:
    path = tmp_path / "profile.json"
    path.write_text(
        json.dumps({"schema_version": _PROFILE_SCHEMA, "files": files}, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return path


def _fields(**changes: str) -> dict[str, str]:
    result = dict.fromkeys(_PROFILE_FIELDS, "not_applicable")
    result.update(changes)
    return result


def _run_collector(
    root: Path,
    *,
    profile: Path,
    receipt: Path,
    selectors: tuple[str, ...],
) -> subprocess.CompletedProcess[str]:
    config = root / "pytest.ini"
    config.write_text("[pytest]\n", encoding="utf-8")
    environment = dict(os.environ)
    for name in tuple(environment):
        if name.startswith("POLISYOS_PYTEST_RECEIPT_"):
            environment.pop(name)
    environment.update(
        {
            "POLISYOS_PYTEST_RUNTIME_WORKLOAD_PROFILE": str(profile),
            "POLISYOS_PYTEST_RUNTIME_WORKLOAD_RECEIPT": str(receipt),
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
            "PYTEST_ADDOPTS": "",
            "PYTEST_PLUGINS": "",
            "PYTHONPATH": str(PROJECT_ROOT) + os.pathsep + environment.get("PYTHONPATH", ""),
        }
    )
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "-p",
            PLUGIN,
            "-c",
            str(config),
            "--confcutdir",
            str(root),
            *selectors,
        ],
        cwd=root,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def _read_receipt(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def test_actual_pytest_collection_records_profiles_selection_and_collect_only(
    tmp_path: Path,
) -> None:
    root = tmp_path / "suite"
    tests = root / "tests"
    tests.mkdir(parents=True)
    source = tests / "test_sample.py"
    source.write_text(
        "import pytest\n"
        "@pytest.fixture\n"
        "def state(): return 'local'\n"
        "def test_selected(state): assert state == 'local'\n"
        "def test_filtered(): assert True\n",
        encoding="utf-8",
    )
    profile = _profile(root, {"tests/test_sample.py": _fields(backend="sqlite")})
    receipt_path = root / "receipt.json"

    result = _run_collector(
        root,
        profile=profile,
        receipt=receipt_path,
        selectors=("--collect-only", "-k", "selected", "tests/test_sample.py"),
    )

    assert result.returncode == 0, result.stdout + result.stderr
    receipt = _read_receipt(receipt_path)
    verified = verify_runtime_workload_receipt(receipt_path.read_bytes())
    assert receipt["schema_version"] == "policyos.runtime_workload_receipt.v1"
    assert verified.receipt_digest == receipt["receipt_digest"]
    assert verified.workload_digest == receipt["workload_digest"]
    assert verified.selected_node_ids == tuple(receipt["identity"]["selected_node_ids"])
    assert dict(verified.source_hashes) == {
        "tests/test_sample.py": receipt["identity"]["files"]["tests/test_sample.py"][
            "source_sha256"
        ]
    }
    assert receipt["collection_status"] == "complete"
    assert receipt["execution_status"] == "collect_only_no_execution"
    assert {row["status"] for row in receipt["execution_items"]} == {
        "not_executed_collect_only",
        "not_selected",
    }
    assert receipt["identity"]["files"]["tests/test_sample.py"]["profile"]["backend"] == "sqlite"
    rows = receipt["identity"]["items"]
    assert [row["disposition"] for row in rows] == ["selected", "deselected"]
    assert [row["pre_selection_order"] for row in rows] == [0, 1]
    assert [row["selection_order"] for row in rows] == [0, None]
    assert rows[0]["node_id"] == "tests/test_sample.py::test_selected"
    assert rows[0]["fixtures"] == ["state"]
    assert rows[1]["reason"].startswith("not retained after collection selection")
    assert receipt["identity"]["pre_selection_node_ids"] == [
        "tests/test_sample.py::test_selected",
        "tests/test_sample.py::test_filtered",
    ]
    assert receipt["identity"]["selected_node_ids"] == ["tests/test_sample.py::test_selected"]
    assert receipt["identity"]["post_selection_node_ids"] == ["tests/test_sample.py::test_selected"]
    assert receipt["identity"]["post_selection_items"][0]["order"] == 0
    assert receipt["identity"]["files"]["tests/test_sample.py"]["source_sha256"].startswith(
        "sha256:"
    )
    assert receipt["identity"]["unresolved_by_construction"]
    assert receipt["workload_digest"].startswith("sha256:")
    assert receipt["receipt_digest"].startswith("sha256:")
    other = root / "other-receipt.json"
    selection = _run_collector(
        root,
        profile=profile,
        receipt=other,
        selectors=("--collect-only", "-k", "filtered", "tests/test_sample.py"),
    )
    assert selection.returncode == 0, selection.stdout + selection.stderr
    swapped = _read_receipt(other)
    assert swapped["identity"]["selected_node_ids"] == ["tests/test_sample.py::test_filtered"]
    assert swapped["workload_digest"] != receipt["workload_digest"]

    changed = dict(swapped)
    changed["workload_digest"] = "sha256:" + "0" * 64
    changed_bytes = json.dumps(changed, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    with pytest.raises(RuntimeWorkloadError, match="workload digest does not match"):
        verify_runtime_workload_receipt((changed_bytes + "\n").encode("utf-8"))


def test_actual_pytest_run_records_skip_as_an_observed_phase(tmp_path: Path) -> None:
    root = tmp_path / "suite"
    tests = root / "tests"
    tests.mkdir(parents=True)
    (tests / "test_outcomes.py").write_text(
        "import pytest\n"
        "def test_passed(): assert True\n"
        "@pytest.mark.skip('declared skip')\n"
        "def test_skipped(): assert True\n",
        encoding="utf-8",
    )
    profile = _profile(root, {"tests/test_outcomes.py": _fields(outcome="mixed")})
    receipt_path = root / "receipt.json"

    result = _run_collector(
        root,
        profile=profile,
        receipt=receipt_path,
        selectors=("tests/test_outcomes.py",),
    )

    assert result.returncode == 0, result.stdout + result.stderr
    receipt = _read_receipt(receipt_path)
    assert receipt["execution_status"] == "run_finished"
    assert {report["outcome"] for report in receipt["phase_reports"]} >= {"passed", "skipped"}
    by_id = {row["node_id"]: row for row in receipt["execution_items"]}
    skipped = "tests/test_outcomes.py::test_skipped"
    assert by_id[skipped]["phase_outcomes"] == ["passed", "skipped"]
    assert [
        (row["when"], row["outcome"])
        for row in receipt["phase_reports"]
        if row["node_id"] == skipped
    ] == [("setup", "skipped"), ("teardown", "passed")]
    assert by_id["tests/test_outcomes.py::test_passed"]["phase_outcomes"] == ["passed"]


def test_actual_pytest_collection_rejects_missing_profile_source(tmp_path: Path) -> None:
    root = tmp_path / "suite"
    tests = root / "tests"
    tests.mkdir(parents=True)
    (tests / "test_present.py").write_text("def test_present(): pass\n", encoding="utf-8")
    profile = _profile(root, {"tests/test_missing.py": _fields()})
    receipt_path = root / "receipt.json"

    result = _run_collector(
        root,
        profile=profile,
        receipt=receipt_path,
        selectors=("tests/test_present.py",),
    )

    assert result.returncode != 0
    receipt = _read_receipt(receipt_path)
    assert receipt["collection_status"] == "error"
    assert receipt["execution_status"] == "not_started"
    assert any(error["code"] == "missing_profile_source" for error in receipt["errors"])


def test_actual_pytest_collection_rejects_items_outside_profile_universe(
    tmp_path: Path,
) -> None:
    root = tmp_path / "suite"
    tests = root / "tests"
    tests.mkdir(parents=True)
    (tests / "test_expected.py").write_text("def test_expected(): pass\n", encoding="utf-8")
    (tests / "test_outside.py").write_text("def test_outside(): pass\n", encoding="utf-8")
    profile = _profile(root, {"tests/test_expected.py": _fields()})
    receipt_path = root / "receipt.json"

    result = _run_collector(
        root,
        profile=profile,
        receipt=receipt_path,
        selectors=("tests/test_expected.py", "tests/test_outside.py"),
    )

    assert result.returncode != 0
    receipt = _read_receipt(receipt_path)
    assert receipt["collection_status"] == "error"
    assert any(error["code"] == "outside_profile_universe" for error in receipt["errors"])


def test_actual_pytest_collection_rejects_duplicate_node_ids_from_hook(
    tmp_path: Path,
) -> None:
    root = tmp_path / "suite"
    tests = root / "tests"
    tests.mkdir(parents=True)
    (tests / "test_duplicate.py").write_text("def test_duplicate(): pass\n", encoding="utf-8")
    (root / "conftest.py").write_text(
        "import pytest\n"
        "@pytest.hookimpl(trylast=True)\n"
        "def pytest_collection_modifyitems(items):\n"
        "    if items: items.append(items[0])\n",
        encoding="utf-8",
    )
    profile = _profile(root, {"tests/test_duplicate.py": _fields()})
    receipt_path = root / "receipt.json"

    result = _run_collector(
        root,
        profile=profile,
        receipt=receipt_path,
        selectors=("tests/test_duplicate.py",),
    )

    assert result.returncode != 0
    receipt = _read_receipt(receipt_path)
    assert receipt["collection_status"] == "error"
    assert any(error["code"] == "duplicate_node_id" for error in receipt["errors"])
    node_ids = [row["node_id"] for row in receipt["identity"]["items"]]
    assert len(node_ids) == len(set(node_ids))


def test_late_duplicate_cannot_execute_work(tmp_path: Path) -> None:
    """A duplicated item after collection must not execute even its first copy."""
    root = tmp_path / "suite"
    cases = root / "tests"
    cases.mkdir(parents=True)
    (cases / "test_late.py").write_text(
        "from pathlib import Path\ndef test_effect(): Path('effect').touch()\n", encoding="utf-8"
    )
    (root / "conftest.py").write_text(
        "import pytest\n@pytest.hookimpl(trylast=True)\n"
        "def pytest_collection_finish(session): session.items.append(session.items[0])\n",
        encoding="utf-8",
    )
    profile = _profile(root, {"tests/test_late.py": _fields()})
    path = root / "receipt.json"
    result = _run_collector(root, profile=profile, receipt=path, selectors=("tests/test_late.py",))
    assert result.returncode != 0
    assert not (root / "effect").exists()
    receipt = _read_receipt(path)
    assert receipt["collection_status"] != "complete"
    assert any(error["code"] == "post_selection_snapshot_drift" for error in receipt["errors"])


def test_late_collection_removal_invalidates_receipt(tmp_path: Path) -> None:
    """A late filter cannot make an unobserved removal look like a full collection."""
    root = tmp_path / "suite"
    cases = root / "tests"
    cases.mkdir(parents=True)
    (cases / "test_late.py").write_text(
        "def test_kept(): pass\ndef test_lost(): assert False\n", encoding="utf-8"
    )
    (root / "conftest.py").write_text(
        "import pytest\n@pytest.hookimpl(trylast=True)\n"
        "def pytest_collection_finish(session): session.items.pop()\n",
        encoding="utf-8",
    )
    profile = _profile(root, {"tests/test_late.py": _fields()})
    path = root / "receipt.json"
    result = _run_collector(
        root, profile=profile, receipt=path, selectors=("--collect-only", "tests/test_late.py")
    )
    assert result.returncode != 0
    receipt = _read_receipt(path)
    assert receipt["collection_status"] != "complete"
    assert any(error["code"] == "post_selection_snapshot_drift" for error in receipt["errors"])


def test_workload_digest_changes_with_path_profile_and_node_id(tmp_path: Path) -> None:
    root = tmp_path / "suite"
    tests = root / "tests"
    tests.mkdir(parents=True)

    def collect(source_name: str, test_name: str, backend: str, label: str) -> str:
        source = tests / source_name
        source.write_text(f"def {test_name}(): pass\n", encoding="utf-8")
        profile = _profile(root, {f"tests/{source_name}": _fields(backend=backend)})
        receipt_path = root / f"receipt-{label}.json"
        result = _run_collector(
            root,
            profile=profile,
            receipt=receipt_path,
            selectors=(f"tests/{source_name}",),
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return str(_read_receipt(receipt_path)["workload_digest"])

    initial = collect("test_a.py", "test_case", "sqlite", "initial")
    changed_path = collect("test_b.py", "test_case", "sqlite", "path")
    changed_profile = collect("test_b.py", "test_case", "postgres", "profile")
    changed_id = collect("test_b.py", "test_renamed", "postgres", "id")

    assert initial != changed_path
    assert changed_path != changed_profile
    assert changed_profile != changed_id
