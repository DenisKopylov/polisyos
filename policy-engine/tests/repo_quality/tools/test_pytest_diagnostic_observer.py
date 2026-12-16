"""Exercise the opt-in diagnostic observer through real pytest child processes."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]


def _attempt_directory(root: Path, selected: list[str]) -> Path:
    """Create one parent-owned attempt directory and input witness."""
    directory = root / "attempt"
    directory.mkdir()
    witness = {
        "identity_sha256": "sha256:"
        + hashlib.sha256("\n".join(selected).encode("utf-8")).hexdigest()
    }
    attempt = {
        "attempt_id": hashlib.sha256(str(root).encode("utf-8")).hexdigest(),
        "profile": "diagnostic-test",
        "job": "unit",
        "repeat": 1,
        "selected": selected,
        "input_witness": witness,
    }
    (directory / "attempt.json").write_text(
        json.dumps(attempt, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    return directory


def _workspace(root: Path, files: dict[str, str]) -> Path:
    """Write a tiny independent pytest checkout."""
    workspace = root / "checkout"
    workspace.mkdir()
    (workspace / "pytest.ini").write_text("[pytest]\naddopts =\n", encoding="utf-8")
    for relative, contents in files.items():
        path = workspace / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents, encoding="utf-8")
    return workspace


def _run(
    workspace: Path,
    attempt: Path,
    selected: list[str],
    *pytest_args: str,
) -> subprocess.CompletedProcess[str]:
    """Run the repository diagnostic plugin in a real isolated pytest process."""
    environment = dict(os.environ)
    old_pythonpath = environment.get("PYTHONPATH")
    environment["PYTHONPATH"] = (
        str(REPO_ROOT) if not old_pythonpath else str(REPO_ROOT) + os.pathsep + old_pythonpath
    )
    environment["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    environment["POLISYOS_DIAGNOSTIC_ATTEMPT"] = str(attempt / "attempt.json")
    environment.pop("PYTEST_ADDOPTS", None)
    environment.pop("PYTEST_PLUGINS", None)
    command = [
        sys.executable,
        "-B",
        "-m",
        "pytest",
        "-p",
        "tools.quality.testing.pytest_diagnostic_observer",
        "--diagnostic-dir",
        str(attempt.resolve()),
        "-q",
        "-o",
        "addopts=",
        *pytest_args,
        *selected,
    ]
    return subprocess.run(
        command,
        cwd=workspace,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def _receipts(attempt: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """Read both child receipts and verify their cross-file binding."""
    collection_bytes = (attempt / "collection.json").read_bytes()
    collection = json.loads(collection_bytes)
    phases = json.loads((attempt / "phases.json").read_bytes())
    digest = "sha256:" + hashlib.sha256(collection_bytes).hexdigest()
    assert phases["collection_sha256"] == digest
    assert collection["attempt_sha256"] == phases["attempt_sha256"]
    assert collection["attempt_id"] == phases["attempt_id"]
    assert collection["child_identity_status"] == "observed", collection["errors"]
    assert isinstance(collection["child_identity"], dict)
    return collection, phases


def test_dynamic_ids_and_normalized_phases_are_recorded(tmp_path: Path) -> None:
    """Capture parametrized IDs, skips, child identity, and attempt hashes."""
    source = (
        "import pytest\n"
        "@pytest.mark.parametrize('value', [1, 2], ids=['one', 'two'])\n"
        "def test_dynamic(value):\n    assert value > 0\n\n"
        "def test_skipped():\n    pytest.skip('synthetic skip')\n\n"
        "def test_shared_serializer_replacement(monkeypatch):\n"
        "    import json\n"
        "    def fail(*args, **kwargs):\n        raise AssertionError('serializer replaced')\n"
        "    monkeypatch.setattr(json, 'dumps', fail)\n"
        "    assert True\n"
    )
    temp = tmp_path
    workspace = _workspace(temp, {"tests/test_probe.py": source})
    selected = ["tests/test_probe.py"]
    attempt = _attempt_directory(temp, selected)
    result = _run(workspace, attempt, selected)
    assert result.returncode == 0, result.stdout + result.stderr

    collection, phases = _receipts(attempt)
    assert collection["collection_status"] == "collected"
    assert collection["collected"] == collection["selected"]
    assert len(collection["collected"]) == 4
    assert any(node.endswith("[one]") for node in collection["selected"])
    assert any(node.endswith("[two]") for node in collection["selected"])
    assert collection["deselected"] == []
    assert collection["selector_reconciliation"] == "complete"
    assert collection["candidate_paths"][0]["source_status"] == "read"
    assert collection["candidate_paths"][0]["collected_node_ids"] == collection["collected"]
    outcomes = {(row["node_id"], row["when"]): row["outcome"] for row in phases["phase_reports"]}
    assert outcomes[("tests/test_probe.py::test_skipped", "call")] == "skipped"
    assert all(
        any(key[0] == node and key[1] == "call" for key in outcomes)
        for node in collection["selected"]
    )


def test_real_deselection_is_distinct_from_silent_item_removal(tmp_path: Path) -> None:
    """Compare pytest's deselected hook with a plugin that silently pops an item."""
    temp = tmp_path
    selected = ["tests/test_probe.py"]
    workspace = _workspace(
        temp,
        {
            "tests/test_probe.py": (
                "def test_keep():\n    assert True\n\ndef test_drop():\n    assert True\n"
            )
        },
    )
    attempt = _attempt_directory(temp, selected)
    result = _run(workspace, attempt, selected, "-k", "keep")
    assert result.returncode == 0, result.stdout + result.stderr
    collection, _ = _receipts(attempt)
    assert len(collection["collected"]) == 2
    assert collection["selected"] == ["tests/test_probe.py::test_keep"]
    assert collection["deselected"] == ["tests/test_probe.py::test_drop"]
    assert collection["selector_reconciliation"] == "complete"

    second = temp / "silent"
    second.mkdir()
    second_workspace = _workspace(
        second,
        {
            "tests/conftest.py": (
                "def pytest_collection_modifyitems(items):\n    if items:\n        items.pop()\n"
            ),
            "tests/test_probe.py": (
                "def test_first():\n    assert True\n\ndef test_second():\n    assert True\n"
            ),
        },
    )
    second_attempt = _attempt_directory(second, selected)
    hidden = _run(second_workspace, second_attempt, selected)
    assert hidden.returncode == 0, hidden.stdout + hidden.stderr
    hidden_collection, _ = _receipts(second_attempt)
    assert len(hidden_collection["collected"]) == 2
    assert len(hidden_collection["selected"]) == 1
    assert hidden_collection["deselected"] == []
    assert hidden_collection["selector_reconciliation"] == "incomplete"
    assert len(hidden_collection["unreported_deselections"]) == 1


def test_empty_module_and_import_error_have_separate_collection_states(tmp_path: Path) -> None:
    """Keep a valid zero-node module distinct from an import failure."""
    temp = tmp_path
    selected = ["tests/test_probe.py"]
    workspace = _workspace(temp, {"tests/test_probe.py": "module_value = 1\n"})
    attempt = _attempt_directory(temp, selected)
    empty = _run(workspace, attempt, selected)
    assert empty.returncode == 5, empty.stdout + empty.stderr
    collection, phases = _receipts(attempt)
    assert collection["collection_status"] == "empty_collection"
    assert collection["collected"] == []
    assert collection["selected"] == []
    assert collection["candidate_paths"][0]["source_status"] == "read"
    assert any(row["outcome"] == "passed" for row in collection["collection_reports"])
    assert phases["phase_reports"] == []

    second = temp / "import-error"
    second.mkdir()
    broken = _workspace(second, {"tests/test_probe.py": "raise ImportError('missing fixture')\n"})
    broken_attempt = _attempt_directory(second, selected)
    failed = _run(broken, broken_attempt, selected)
    assert failed.returncode != 0
    bad_collection, _ = _receipts(broken_attempt)
    assert bad_collection["collection_status"] == "collection_error"
    assert any(row["outcome"] == "failed" for row in bad_collection["collection_reports"])
    assert any(
        "missing fixture" in (row["reason"] or "") for row in bad_collection["collection_reports"]
    )


def test_attempt_mutation_and_existing_output_are_reported_without_overwrite(
    tmp_path: Path,
) -> None:
    """Bind child inputs and keep a failed observer write visible."""
    temp = tmp_path
    selected = ["tests/test_probe.py"]
    changed = _workspace(
        temp,
        {
            "tests/conftest.py": (
                "from pathlib import Path\n"
                "import os\n"
                "def pytest_collection_modifyitems(items):\n"
                "    path = Path(os.environ['POLISYOS_DIAGNOSTIC_ATTEMPT'])\n"
                "    path.write_bytes(path.read_bytes() + b' ')\n"
            ),
            "tests/test_probe.py": "def test_case():\n    assert True\n",
        },
    )
    changed_attempt = _attempt_directory(temp, selected)
    result = _run(changed, changed_attempt, selected)
    assert result.returncode == 0, result.stdout + result.stderr
    collection, _ = _receipts(changed_attempt)
    assert collection["attempt_current_sha256"] != collection["attempt_sha256"]
    assert any(error["code"] == "attempt_changed" for error in collection["errors"])

    collision_root = temp / "collision"
    collision_root.mkdir()
    collision_workspace = _workspace(
        collision_root,
        {"tests/test_probe.py": "def test_case():\n    assert True\n"},
    )
    collision = _attempt_directory(collision_root, selected)
    sentinel = b"preserve previous bytes\n"
    (collision / "collection.json").write_bytes(sentinel)
    environment = dict(os.environ)
    old_pythonpath = environment.get("PYTHONPATH")
    environment["PYTHONPATH"] = (
        str(REPO_ROOT) if not old_pythonpath else str(REPO_ROOT) + os.pathsep + old_pythonpath
    )
    environment["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    environment["POLISYOS_DIAGNOSTIC_ATTEMPT"] = str(collision / "attempt.json")
    environment.pop("PYTEST_ADDOPTS", None)
    environment.pop("PYTEST_PLUGINS", None)
    command = [
        sys.executable,
        "-B",
        "-m",
        "pytest",
        "-p",
        "tools.quality.testing.pytest_diagnostic_observer",
        "--diagnostic-dir",
        str(collision.resolve()),
        "-q",
        "-o",
        "addopts=",
        *selected,
    ]
    failed_write = subprocess.run(
        command,
        cwd=collision_workspace,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert failed_write.returncode == 0, failed_write.stdout + failed_write.stderr
    assert (collision / "collection.json").read_bytes() == sentinel
    phases = json.loads((collision / "phases.json").read_text(encoding="utf-8"))
    assert phases["collection_sha256"] is None
    assert any(error["code"] == "collection_capture_error" for error in phases["collection_errors"])
