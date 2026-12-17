from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

import pytest

from tools.quality.validation import repository_pytest_attempt_inventory as attempt_inventory
from tools.quality.validation import repository_verification_inventory as inventory


def _attempt(*selected: str) -> dict[str, object]:
    return {
        "attempt_id": "attempt-1",
        "profile": "python-minimal",
        "job": "unit",
        "repeat": 1,
        "selected": list(selected),
    }


def _candidate_path_row(
    root: Path, path: str, collected: list[str], selected: list[str]
) -> dict[str, object]:
    content = (root / path).read_bytes()
    return {
        "path": path,
        "source_status": "read",
        "source_sha256": "sha256:" + hashlib.sha256(content).hexdigest(),
        "source_bytes": len(content),
        "collected_node_ids": [
            node_id for node_id in collected if node_id.split("::", maxsplit=1)[0] == path
        ],
        "selected_node_ids": [
            node_id for node_id in selected if node_id.split("::", maxsplit=1)[0] == path
        ],
    }


def _collection(
    *,
    root: Path,
    candidate_paths: list[str],
    collected: list[str],
    selected: list[str] | None = None,
    deselected: list[str] | None = None,
    reports: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    selected_nodes = collected if selected is None else selected
    deselected_nodes = [] if deselected is None else deselected
    collection_status = (
        "collection_error"
        if reports and any(report.get("outcome") == "failed" for report in reports)
        else "empty_collection"
        if not collected
        else "collected"
    )
    return {
        "attempt_id": "attempt-1",
        "collection_status": collection_status,
        "collected": collected,
        "selected": selected_nodes,
        "deselected": deselected_nodes,
        "collection_reports": [] if reports is None else reports,
        "candidate_paths": [
            _candidate_path_row(root, path, collected, selected_nodes) for path in candidate_paths
        ],
        "selector_reconciliation": "complete",
        "errors": [],
    }


def _phase(node_id: str, when: str, outcome: str = "passed") -> dict[str, str]:
    return {"node_id": node_id, "when": when, "outcome": outcome, "reason": ""}


def test_pytest_candidates_reads_fresh_committed_tree_selection(
    tmp_path: Path, monkeypatch
) -> None:
    outputs = [
        b"tests/test_alpha.py\0tests/helper_test.py\0tests/not_a_test.py\0"
        b"tests/ordinary.py\0tests/not_python.txt\0"
        b"tests/.hidden/test_hidden.py\0tests/__pycache__/test_cached.py\0",
        b"tests/test_beta.py\0",
    ]
    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, outputs.pop(0), b"")

    monkeypatch.setattr(inventory.subprocess, "run", fake_run)

    first = inventory.pytest_candidates(tmp_path)
    second = inventory.pytest_candidates(tmp_path)

    assert first == ["tests/helper_test.py", "tests/not_a_test.py", "tests/test_alpha.py"]
    assert second == ["tests/test_beta.py"]
    assert len(calls) == 2
    assert calls[0][1]["cwd"] == tmp_path.resolve()
    assert calls[0][0] == [
        "git",
        "ls-tree",
        "-r",
        "-z",
        "--name-only",
        "HEAD",
        "--",
        "tests",
    ]


def test_pytest_inventory_preserves_nodes_by_path_and_phase_outcomes(
    tmp_path: Path,
) -> None:
    a = tmp_path / "tests" / "test_alpha.py"
    b = tmp_path / "tests" / "test_beta.py"
    a.parent.mkdir()
    a.write_text("def test_alpha(): pass\n")
    b.write_text("def test_beta(): pass\n")
    alpha_first = "tests/test_alpha.py::test_value[low::high]"
    alpha_second = "tests/test_alpha.py::test_value[other]"
    beta_first = "tests/test_beta.py::TestBeta::test_case"
    beta_second = "tests/test_beta.py::test_filtered"
    collection = _collection(
        root=tmp_path,
        candidate_paths=["tests/test_beta.py", "tests/test_alpha.py"],
        collected=[alpha_first, alpha_second, beta_first, beta_second],
        selected=[alpha_first, beta_first],
        deselected=[alpha_second, beta_second],
    )
    phase_rows = [
        _phase(alpha_first, "setup"),
        _phase(alpha_first, "call", "failed"),
        _phase(alpha_first, "teardown"),
        _phase(beta_first, "setup", "skipped"),
        _phase(beta_first, "teardown"),
    ]
    phases = {
        "attempt_id": "attempt-1",
        "phase_reports": phase_rows,
        "errors": [],
        "collection_errors": [],
    }

    rows = inventory.pytest_inventory_rows(
        root=tmp_path,
        attempt=_attempt("tests/test_beta.py", "tests/test_alpha.py"),
        collection=collection,
        phases=phases,
    )
    by_path = {row["path"]: row for row in rows}

    assert list(by_path) == ["tests/test_alpha.py", "tests/test_beta.py"]
    assert by_path["tests/test_alpha.py"]["node_ids"] == [alpha_first, alpha_second]
    assert by_path["tests/test_alpha.py"]["selected_node_ids"] == [alpha_first]
    assert by_path["tests/test_alpha.py"]["deselected_node_ids"] == [alpha_second]
    assert by_path["tests/test_alpha.py"]["source_read_status"] == "read"
    assert by_path["tests/test_alpha.py"]["node_state"] == "phases_observed"
    assert by_path["tests/test_alpha.py"]["phase_reports"] == [
        {"node_id": alpha_first, "when": "setup", "outcome": "passed", "reason": ""},
        {"node_id": alpha_first, "when": "call", "outcome": "failed", "reason": ""},
        {"node_id": alpha_first, "when": "teardown", "outcome": "passed", "reason": ""},
    ]
    assert by_path["tests/test_beta.py"]["node_state"] == "phases_observed"
    assert by_path["tests/test_beta.py"]["phase_reports"][-2]["outcome"] == "skipped"

    reversed_paths = inventory.pytest_inventory_rows(
        root=tmp_path,
        attempt=_attempt("tests/test_alpha.py", "tests/test_beta.py"),
        collection=_collection(
            root=tmp_path,
            candidate_paths=["tests/test_alpha.py", "tests/test_beta.py"],
            collected=[alpha_first, alpha_second, beta_first, beta_second],
            selected=[alpha_first, beta_first],
            deselected=[alpha_second, beta_second],
        ),
        phases=phases,
    )
    assert rows == reversed_paths


def test_pytest_inventory_detects_same_count_cross_path_substitution(
    tmp_path: Path,
) -> None:
    for name in ("test_alpha.py", "test_beta.py"):
        path = tmp_path / "tests" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("def test_value(): pass\n")
    alpha = "tests/test_alpha.py::test_alpha"
    beta = "tests/test_beta.py::test_beta"
    attempt = _attempt("tests/test_alpha.py", "tests/test_beta.py")
    phases = {
        "attempt_id": "attempt-1",
        "phase_reports": [],
        "errors": [],
        "collection_errors": [],
    }

    original = inventory.pytest_inventory_rows(
        root=tmp_path,
        attempt=attempt,
        collection=_collection(
            root=tmp_path,
            candidate_paths=["tests/test_alpha.py", "tests/test_beta.py"],
            collected=[alpha, beta],
        ),
        phases=phases,
    )
    substituted = inventory.pytest_inventory_rows(
        root=tmp_path,
        attempt=attempt,
        collection=_collection(
            root=tmp_path,
            candidate_paths=["tests/test_alpha.py", "tests/test_beta.py"],
            collected=["tests/test_alpha.py::test_beta", "tests/test_beta.py::test_alpha"],
        ),
        phases=phases,
    )

    assert (
        sum(len(row["node_ids"]) for row in original)
        == sum(len(row["node_ids"]) for row in substituted)
        == 2
    )
    assert {row["path"]: row["node_ids"] for row in original} != {
        row["path"]: row["node_ids"] for row in substituted
    }


def test_pytest_inventory_distinguishes_empty_error_deselected_and_missing_phases(
    tmp_path: Path,
) -> None:
    paths = [
        tmp_path / "tests" / name
        for name in (
            "test_error.py",
            "test_empty.py",
            "test_deselected.py",
            "test_missing_phase.py",
        )
    ]
    paths[0].parent.mkdir()
    for path in paths:
        path.write_text("")
    empty_node = "tests/test_deselected.py::test_filtered"
    missing_node = "tests/test_missing_phase.py::test_observed"
    collection = _collection(
        root=tmp_path,
        candidate_paths=[f"tests/{path.name}" for path in paths],
        collected=[empty_node, missing_node],
        selected=[missing_node],
        deselected=[empty_node],
        reports=[
            {
                "node_id": "tests/test_error.py",
                "outcome": "failed",
                "reason": "ModuleNotFoundError",
            }
        ],
    )

    rows = inventory.pytest_inventory_rows(
        root=tmp_path,
        attempt=_attempt(*(f"tests/{path.name}" for path in paths)),
        collection=collection,
        phases=None,
    )
    by_path = {row["path"]: row for row in rows}

    assert by_path["tests/test_error.py"]["node_state"] == "collection_error"
    assert by_path["tests/test_empty.py"]["node_state"] == "empty"
    assert by_path["tests/test_deselected.py"]["node_state"] == "deselected"
    assert by_path["tests/test_missing_phase.py"]["node_state"] == "phase_observer_missing"
    assert by_path["tests/test_empty.py"]["phase_status"] == "missing"


def test_pytest_inventory_preserves_unrun_candidates_and_missing_files(
    tmp_path: Path, monkeypatch
) -> None:
    selected = tmp_path / "tests" / "test_alpha.py"
    selected.parent.mkdir()
    selected.write_text("def test_alpha(): pass\n")
    monkeypatch.setattr(
        inventory,
        "pytest_candidates",
        lambda _root: ["tests/test_alpha.py", "tests/test_removed.py"],
    )
    node_id = "tests/test_alpha.py::test_alpha"

    rows = inventory.pytest_inventory_rows(
        root=tmp_path,
        attempt=_attempt("tests/test_alpha.py"),
        collection=_collection(
            root=tmp_path,
            candidate_paths=["tests/test_alpha.py"],
            collected=[node_id],
        ),
        phases={
            "attempt_id": "attempt-1",
            "phase_reports": [],
            "errors": [],
            "collection_errors": [],
        },
        full_tree=True,
    )
    by_path = {row["path"]: row for row in rows}

    assert by_path["tests/test_alpha.py"]["source_read_status"] == "read"
    assert by_path["tests/test_removed.py"]["static_candidate"] is True
    assert by_path["tests/test_removed.py"]["source_read_status"] == "missing"
    assert by_path["tests/test_removed.py"]["node_state"] == "unrun"


def test_pytest_inventory_refuses_node_partition_substitution(
    tmp_path: Path,
) -> None:
    path = tmp_path / "tests" / "test_alpha.py"
    path.parent.mkdir()
    path.write_text("def test_alpha(): pass\n")

    rows = inventory.pytest_inventory_rows(
        root=tmp_path,
        attempt=_attempt("tests/test_alpha.py"),
        collection=_collection(
            root=tmp_path,
            candidate_paths=["tests/test_alpha.py"],
            collected=["tests/test_alpha.py::test_alpha"],
            selected=["tests/test_alpha.py::test_sibling"],
        ),
        phases={
            "attempt_id": "attempt-1",
            "phase_reports": [],
            "errors": [],
            "collection_errors": [],
        },
    )

    assert rows[0]["node_state"] == "unresolved"
    assert "collection_node_partition_mismatch" in rows[0]["integrity_issues"]


def test_pytest_inventory_distinguishes_collection_skip_and_observer_error(
    tmp_path: Path,
) -> None:
    skipped = tmp_path / "tests" / "test_skipped.py"
    observer = tmp_path / "tests" / "test_observer.py"
    skipped.parent.mkdir()
    skipped.write_text("")
    observer.write_text("")
    base = _collection(
        root=tmp_path,
        candidate_paths=["tests/test_skipped.py", "tests/test_observer.py"],
        collected=[],
        reports=[
            {
                "node_id": "tests/test_skipped.py",
                "outcome": "skipped",
                "reason": "module skipped",
            }
        ],
    )
    rows = inventory.pytest_inventory_rows(
        root=tmp_path,
        attempt=_attempt("tests/test_skipped.py", "tests/test_observer.py"),
        collection=base,
        phases=None,
    )
    by_path = {row["path"]: row for row in rows}
    assert by_path["tests/test_skipped.py"]["node_state"] == "collection_skipped"
    assert by_path["tests/test_observer.py"]["node_state"] == "empty"

    failed_observer = _collection(
        root=tmp_path,
        candidate_paths=["tests/test_observer.py"],
        collected=[],
        reports=[],
    )
    failed_observer["errors"] = [{"code": "collection_capture_error", "message": "lost hook"}]
    rows = inventory.pytest_inventory_rows(
        root=tmp_path,
        attempt=_attempt("tests/test_observer.py"),
        collection=failed_observer,
        phases=None,
    )
    assert rows[0]["node_state"] == "unresolved"
    assert "collection_observer_error" in rows[0]["integrity_issues"]


def test_pytest_inventory_reconciles_child_file_rows_beyond_total_counts(
    tmp_path: Path,
) -> None:
    for name in ("test_alpha.py", "test_beta.py"):
        path = tmp_path / "tests" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("def test_value(): pass\n")
    alpha = "tests/test_alpha.py::test_alpha"
    beta = "tests/test_beta.py::test_beta"
    collection = _collection(
        root=tmp_path,
        candidate_paths=["tests/test_alpha.py", "tests/test_beta.py"],
        collected=[alpha, beta],
    )
    candidate_rows = collection["candidate_paths"]
    assert isinstance(candidate_rows, list)
    candidate_rows[0]["collected_node_ids"] = [beta]

    rows = inventory.pytest_inventory_rows(
        root=tmp_path,
        attempt=_attempt("tests/test_alpha.py", "tests/test_beta.py"),
        collection=collection,
        phases=None,
    )
    by_path = {row["path"]: row for row in rows}
    assert sum(len(row["node_ids"]) for row in rows) == 2
    assert by_path["tests/test_alpha.py"]["node_state"] == "unresolved"
    assert (
        "candidate_collected_node_ids_mismatch"
        in by_path["tests/test_alpha.py"]["integrity_issues"]
    )


def test_pytest_inventory_detects_source_changed_after_child_observation(
    tmp_path: Path,
) -> None:
    path = tmp_path / "tests" / "test_alpha.py"
    path.parent.mkdir()
    path.write_text("def test_alpha(): pass\n")
    node_id = "tests/test_alpha.py::test_alpha"
    collection = _collection(
        root=tmp_path,
        candidate_paths=["tests/test_alpha.py"],
        collected=[node_id],
    )
    path.write_text("def test_alpha(): return 'changed'\n")

    rows = inventory.pytest_inventory_rows(
        root=tmp_path,
        attempt=_attempt("tests/test_alpha.py"),
        collection=collection,
        phases=None,
    )
    assert rows[0]["node_state"] == "unresolved"
    assert "candidate_source_sha256_changed" in rows[0]["integrity_issues"]


def test_pytest_inventory_keeps_successful_root_collection_scope_level(
    tmp_path: Path,
) -> None:
    path = tmp_path / "tests" / "test_alpha.py"
    path.parent.mkdir()
    path.write_text("def test_alpha(): pass\n")
    node_id = "tests/test_alpha.py::test_alpha"
    collection = _collection(
        root=tmp_path,
        candidate_paths=["tests/test_alpha.py"],
        collected=[node_id],
        reports=[{"node_id": "", "outcome": "passed", "reason": None}],
    )

    rows = inventory.pytest_inventory_rows(
        root=tmp_path,
        attempt=_attempt("tests/test_alpha.py"),
        collection=collection,
        phases=None,
    )

    assert len(rows) == 1
    assert rows[0]["path"] == "tests/test_alpha.py"
    assert rows[0]["scope_collection_reports"] == collection["collection_reports"]
    assert "collection_report_not_bound_to_file" not in rows[0]["integrity_issues"]


def test_pytest_inventory_retains_failed_and_skipped_root_collection_scope(
    tmp_path: Path,
) -> None:
    path = tmp_path / "tests" / "test_alpha.py"
    path.parent.mkdir()
    path.write_text("def test_alpha(): pass\n")
    node_id = "tests/test_alpha.py::test_alpha"

    for outcome in ("failed", "skipped"):
        collection = _collection(
            root=tmp_path,
            candidate_paths=["tests/test_alpha.py"],
            collected=[node_id],
            reports=[{"node_id": "", "outcome": outcome, "reason": "scope issue"}],
        )
        rows = inventory.pytest_inventory_rows(
            root=tmp_path,
            attempt=_attempt("tests/test_alpha.py"),
            collection=collection,
            phases=None,
        )
        scope_rows = [row for row in rows if row["path"] is None]
        assert len(scope_rows) == 1
        assert scope_rows[0]["node_state"] == "unresolved_collection_scope"
        assert scope_rows[0]["collection_reports"] == collection["collection_reports"]


def test_pytest_inventory_distinguishes_collected_without_phase_body(
    tmp_path: Path,
) -> None:
    path = tmp_path / "tests" / "test_empty_body.py"
    path.parent.mkdir()
    path.write_text("def test_empty_body(): pass\n")
    node_id = "tests/test_empty_body.py::test_empty_body"
    rows = inventory.pytest_inventory_rows(
        root=tmp_path,
        attempt=_attempt("tests/test_empty_body.py"),
        collection=_collection(
            root=tmp_path,
            candidate_paths=["tests/test_empty_body.py"],
            collected=[node_id],
        ),
        phases={
            "attempt_id": "attempt-1",
            "phase_reports": [],
            "errors": [],
            "collection_errors": [],
        },
    )

    assert rows[0]["node_state"] == "collected_no_body"


def test_pytest_inventory_marks_dynamic_path_outside_committed_selector(
    tmp_path: Path, monkeypatch
) -> None:
    path = tmp_path / "tests" / "test_working_only.py"
    path.parent.mkdir()
    path.write_text("def test_working_only(): pass\n")
    monkeypatch.setattr(inventory, "pytest_candidates", lambda _root: ["tests/test_committed.py"])
    node_id = "tests/test_working_only.py::test_working_only"
    rows = inventory.pytest_inventory_rows(
        root=tmp_path,
        attempt=_attempt("tests/test_working_only.py"),
        collection=_collection(
            root=tmp_path,
            candidate_paths=["tests/test_working_only.py"],
            collected=[node_id],
        ),
        phases=None,
        full_tree=True,
    )
    by_path = {row["path"]: row for row in rows}

    assert by_path["tests/test_working_only.py"]["static_candidate"] is False
    assert by_path["tests/test_working_only.py"]["node_state"] == "unresolved"
    assert (
        "selected_path_not_in_committed_tree"
        in by_path["tests/test_working_only.py"]["integrity_issues"]
    )


def test_full_tree_attempt_inventory_requires_committed_candidate_evidence(
    tmp_path: Path,
) -> None:
    collection = _collection(root=tmp_path, candidate_paths=[], collected=[])

    with pytest.raises(ValueError, match="requires committed candidate paths"):
        attempt_inventory.build_pytest_attempt_inventory_rows(
            root=tmp_path,
            attempt=_attempt(),
            collection=collection,
            phases=None,
            test_file_pattern=inventory.TEST_FILE_RE,
            full_tree=True,
        )
