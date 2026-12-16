"""Semantic checks for summaries of replayed pytest diagnostic attempts."""

from __future__ import annotations

import copy
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tools.quality.testing.pytest_diagnostic_run import replay_attempt, run_attempt
from tools.quality.testing.pytest_diagnostic_summary import (
    record_from_observation,
    summarize_attempts,
)


def _record(
    attempt_id: str,
    file_name: str,
    node: str,
    *,
    status: str = "passed",
    messages: list[dict[str, object]] | None = None,
    phases: list[dict[str, object]] | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": "policyos.pytest.diagnostic_attempt_summary.v1",
        "attempt_id": attempt_id,
        "profile": "local",
        "job": "probe",
        "repeat": 1,
        "selected_files": [file_name],
        "selectors": [node],
        "status": status,
        "unrun_reason": "required_input_unavailable" if status == "unrun" else None,
        "problems": [],
        "nodes": {} if status == "unrun" else {node: status},
        "phase_status": "observed" if phases else "missing",
        "phase_reports": phases or [],
        "messages": messages or [],
        "source_identity": None,
    }


def test_replayed_observation_projects_bound_phases_and_summarizes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real child attempt feeds the public record projection and aggregator."""
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.delenv("PYTEST_PLUGINS", raising=False)
    source = tmp_path / "source"
    (source / "tests").mkdir(parents=True)
    (source / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    test_path = "tests/test_probe.py"
    (source / test_path).write_text("def test_probe(): pass\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(source)], check=True)
    subprocess.run(["git", "-C", str(source), "add", "pytest.ini", test_path], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(source),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "diagnostic fixture",
        ],
        check=True,
    )
    output = tmp_path / "attempt"
    report = run_attempt(
        cwd=source,
        directory=output,
        selectors=[test_path + "::test_probe"],
        profile="local",
        job="probe",
        wall_seconds=20,
        max_rss_bytes=1024**3,
        disk_floor_bytes=0,
    )
    observed = replay_attempt(output, attempt_id=report["attempt_id"])
    attempt = json.loads((output / "attempt.json").read_bytes())
    phases = json.loads((output / "phases.json").read_bytes())
    record = record_from_observation(attempt, observed, phases)
    summary = summarize_attempts([record], expected_attempt_ids=[report["attempt_id"]])

    assert summary["coverage"]["complete"] is True
    assert summary["counts"]["unique_nodes"] == 1
    assert summary["phase_outcome_counts"] == [
        {"phase": "call", "outcome": "passed", "count": 1},
        {"phase": "setup", "outcome": "passed", "count": 1},
        {"phase": "teardown", "outcome": "passed", "count": 1},
    ]
    assert summary["authority_status"] == "not_established"


def test_message_edges_conflicts_unknowns_and_duplicates_are_separate() -> None:
    node = "tests/test_a.py::test_a"
    shared: dict[str, object] = {
        "message_id": "finding-1",
        "category": "fixture",
        "cause_status": "unknown",
        "node_id": node,
    }
    first = _record(
        "attempt-a",
        "tests/test_a.py",
        node,
        messages=[
            shared,
            {
                "message_id": "finding-2",
                "category": "test",
                "cause_status": "product_failure",
                "node_id": node,
            },
            {
                "message_id": "finding-2",
                "category": "test",
                "cause_status": "product_failure",
                "node_id": node,
            },
        ],
        phases=[
            {"node_id": node, "when": "setup", "outcome": "passed", "reason": "private phase text"},
            {"node_id": node, "when": "call", "outcome": "passed"},
            {"node_id": node, "when": "teardown", "outcome": "passed"},
        ],
    )
    second = _record(
        "attempt-b",
        "tests/test_b.py",
        "tests/test_b.py::test_b",
        status="unrun",
        messages=[
            {
                "message_id": "finding-1",
                "category": "environment",
                "cause_status": "input_unavailable",
            },
        ],
    )
    summary = summarize_attempts([first, second], expected_attempt_ids=["attempt-a", "attempt-b"])
    encoded = json.dumps(summary, sort_keys=True)

    assert summary["counts"]["unique_nodes"] == 1
    assert summary["counts"]["unique_files"] == 2
    assert summary["counts"]["unique_messages"] == 2
    assert summary["counts"]["duplicate_message_rows"] == 1
    assert summary["counts"]["message_attempt_edges"] == 3
    assert summary["counts"]["message_node_edges"] == 2
    assert summary["attempt_status_counts"] == {"passed": 1, "unrun": 1}
    assert summary["unrun_reason_counts"] == {"required_input_unavailable": 1}
    assert summary["conflicts"]["messages"] == [
        {"kind": "category", "message_id": "finding-1", "values": ["environment", "fixture"]},
        {
            "kind": "cause_status",
            "message_id": "finding-1",
            "values": ["input_unavailable", "unknown"],
        },
    ]
    assert "private phase text" not in encoded
    assert [
        edge["attempt_id"] for edge in summary["message_edges"] if edge["message_id"] == "finding-1"
    ] == [
        "attempt-a",
        "attempt-b",
    ]


def test_summary_is_order_independent_and_missing_receipt_is_incomplete() -> None:
    a = _record(
        "attempt-a",
        "tests/a.py",
        "tests/a.py::test_a",
        phases=[
            {"node_id": "tests/a.py::test_a", "when": "call", "outcome": "failed"},
        ],
    )
    b = _record("attempt-b", "tests/b.py", "tests/b.py::test_b", status="unrun")
    expected = ["attempt-a", "attempt-b"]
    forward = summarize_attempts([a, b], expected_attempt_ids=expected)
    reverse = summarize_attempts([b, a], expected_attempt_ids=expected)
    missing = summarize_attempts([a], expected_attempt_ids=expected)

    assert forward == reverse
    assert forward["phase_outcome_counts"] == [{"phase": "call", "outcome": "failed", "count": 1}]
    assert missing["coverage"] == {
        "expected_count": 2,
        "observed_unique_count": 1,
        "missing_attempt_ids": ["attempt-b"],
        "unexpected_attempt_ids": [],
        "complete": False,
    }


def test_duplicate_receipts_and_conflicting_attempt_rows_do_not_add_nodes() -> None:
    node = "tests/a.py::test_a"
    original = _record("attempt-a", "tests/a.py", node)
    duplicate = copy.deepcopy(original)
    duplicate["messages"] = [
        {"message_id": "finding-3", "category": "test", "cause_status": "unknown", "node_id": node},
    ]
    summary = summarize_attempts(
        [original, duplicate],
        expected_attempt_ids=["attempt-a"],
    )
    changed = copy.deepcopy(duplicate)
    changed["status"] = "failed"
    changed["nodes"] = {node: "failed"}
    conflict = summarize_attempts(
        [original, changed],
        expected_attempt_ids=["attempt-a"],
    )

    assert summary["coverage"]["complete"] is True
    assert summary["counts"]["duplicate_attempt_rows"] == 1
    assert summary["counts"]["unique_nodes"] == 1
    assert summary["counts"]["unique_messages"] == 1
    assert not summary["conflicts"]["attempt_records"]
    assert conflict["counts"]["unique_nodes"] == 1
    assert conflict["attempt_status_counts"] == {"conflicting": 1}
    assert conflict["summary_status"] == "conflicted"
    assert conflict["conflicts"]["attempt_records"][0]["attempt_id"] == "attempt-a"
    assert conflict["conflicts"]["node_states"] == [
        {"attempt_id": "attempt-a", "node_id": node, "statuses": ["failed", "passed"]},
    ]


def test_message_node_must_belong_to_observed_attempt() -> None:
    record = _record(
        "attempt-a",
        "tests/a.py",
        "tests/a.py::test_a",
        messages=[
            {
                "message_id": "finding-1",
                "category": "test",
                "cause_status": "unknown",
                "node_id": "tests/b.py::test_b",
            },
        ],
    )
    with pytest.raises(ValueError, match="outside the attempt"):
        summarize_attempts([record], expected_attempt_ids=["attempt-a"])


def test_summary_rejects_raw_message_text_and_duplicate_expected_ids() -> None:
    record = _record(
        "attempt-a",
        "tests/a.py",
        "tests/a.py::test_a",
        messages=[
            {
                "message_id": "finding-1",
                "category": "test",
                "cause_status": "unknown",
                "text": "private error message",
            },
        ],
    )
    with pytest.raises(ValueError, match="outside the code-only contract"):
        summarize_attempts([record], expected_attempt_ids=["attempt-a"])
    with pytest.raises(ValueError, match="duplicates"):
        summarize_attempts(
            [_record("attempt-a", "tests/a.py", "tests/a.py::test_a")],
            expected_attempt_ids=["attempt-a", "attempt-a"],
        )


def test_preflight_only_unrun_keeps_its_digest_and_missing_phases() -> None:
    identity = "sha256:" + "a" * 64
    preflight = "sha256:" + "b" * 64
    attempt = {
        "attempt_id": "attempt-preflight",
        "profile": "local",
        "job": "preflight",
        "repeat": 1,
        "selected": ["tests/test_preflight.py"],
        "selectors": ["tests/test_preflight.py::test_consumer"],
        "parent_identity": {"identity_sha256": identity},
        "input_witness": {"identity_sha256": identity},
        "preflight_sha256": preflight,
    }
    observation = {
        "attempt_id": "attempt-preflight",
        "profile": "local",
        "job": "preflight",
        "repeat": 1,
        "selected": ["tests/test_preflight.py"],
        "status": "unrun",
        "unrun_reason": "dataset_not_found",
        "problems": ["missing:collection.json", "missing:phases.json"],
        "nodes": {},
        "sources": None,
        "preflight_sha256": preflight,
    }
    record = record_from_observation(attempt, observation, None)
    summary = summarize_attempts([record], expected_attempt_ids=["attempt-preflight"])

    assert record["phase_status"] == "missing"
    assert record["phase_reports"] == []
    assert record["problems"] == ["missing"]
    assert record["source_identity"]["evidence_sha256"]["preflight.json"] == preflight
    assert summary["coverage"]["complete"] is True
    assert summary["summary_status"] == "complete"
    assert summary["attempt_status_counts"] == {"unrun": 1}
    assert summary["unrun_reason_counts"] == {"dataset_not_found": 1}
    assert summary["counts"]["unique_nodes"] == 0
