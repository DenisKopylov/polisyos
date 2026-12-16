"""Semantic checks for receipt pins over replayed pytest attempts."""

from __future__ import annotations

import copy
import hashlib
import json
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from tools.quality.testing.pytest_diagnostic_run import replay_attempt, run_attempt
from tools.quality.testing.pytest_diagnostic_summary import record_from_observation
from tools.quality.testing.pytest_diagnostic_verification import (
    DiagnosticReceipt,
    DiagnosticScope,
    ReceiptPin,
    receipt_digest,
    verify_diagnostic_receipts,
)


def _sha256(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _real_receipts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[DiagnosticReceipt, DiagnosticReceipt]:
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.delenv("PYTEST_PLUGINS", raising=False)
    source = tmp_path / "source"
    (source / "tests").mkdir(parents=True)
    (source / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (source / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    test_path = "tests/test_probe.py"
    (source / test_path).write_text("def test_probe():\n    assert True\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(source)], check=True)
    subprocess.run(["git", "-C", str(source), "add", "."], check=True)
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
            "fixture",
        ],
        check=True,
    )

    def make_receipt(label: str, inputs: tuple[Path, ...]) -> DiagnosticReceipt:
        directory = tmp_path / label
        report = run_attempt(
            cwd=source,
            directory=directory,
            selectors=[test_path + "::test_probe"],
            profile="local",
            job="verification-test",
            repeat=1,
            inputs=inputs,
            wall_seconds=20,
            max_rss_bytes=1024**3,
            disk_floor_bytes=0,
        )
        observed = replay_attempt(directory, attempt_id=report["attempt_id"])
        attempt = json.loads((directory / "attempt.json").read_bytes())
        phases_path = directory / "phases.json"
        phases = json.loads(phases_path.read_bytes()) if phases_path.is_file() else None
        record = record_from_observation(attempt, observed, phases)
        identity = record["source_identity"]
        evidence = identity["evidence_sha256"]
        parent = attempt["parent_identity"]
        scope = DiagnosticScope(
            commit=parent["repository"]["head"],
            tree=parent["repository"]["tree"],
            profile=record["profile"],
            job=record["job"],
            lock_sha256=_sha256((source / "uv.lock").read_bytes()),
            inputs_sha256=_sha256(
                json.dumps(parent["inputs"], sort_keys=True, separators=(",", ":")).encode()
            ),
            environment_sha256=identity["identity_sha256"],
        )
        return DiagnosticReceipt(
            scope=scope,
            record=record,
            junit_sha256=observed.get("sources", {}).get("junit.xml"),
            observer_sha256=evidence["phases.json"],
            collection_sha256=evidence["collection.json"],
        )

    passed = make_receipt("passed", (source / "uv.lock",))
    preflight = make_receipt("preflight", (source / "missing-required.json",))
    return passed, preflight


@pytest.fixture(scope="module")
def real_receipts(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[DiagnosticReceipt, DiagnosticReceipt]:
    """Capture immutable source receipts once, with no leaked process environment."""
    with pytest.MonkeyPatch.context() as patch:
        return _real_receipts(tmp_path_factory.mktemp("verified-attempts"), patch)


def _pins(receipts: tuple[DiagnosticReceipt, ...]) -> dict[str, ReceiptPin]:
    return {
        receipt.record["attempt_id"]: ReceiptPin(
            scope=receipt.scope,
            owner="tests",
            receipt_sha256=receipt_digest(receipt),
        )
        for receipt in receipts
    }


def test_real_attempt_and_preflight_unrun_remain_distinct_and_reorderable(
    real_receipts: tuple[DiagnosticReceipt, DiagnosticReceipt],
) -> None:
    passed, preflight = real_receipts
    receipts = (passed, preflight)
    pins = _pins(receipts)

    result = verify_diagnostic_receipts(pins, receipts)

    assert result["complete"] is True
    assert result["issues"] == {}
    assert result["retry_attempt_ids"] == []
    assert result["attempt_status_counts"] == {"passed": 1, "unrun": 1}
    assert result["authority_status"] == "not_established"
    assert verify_diagnostic_receipts(pins, tuple(reversed(receipts))) == result
    assert preflight.record["unrun_reason"] == "required_input_unavailable"
    assert preflight.observer_sha256 is None
    assert preflight.junit_sha256 is None


def test_missing_witnesses_retry_only_the_passed_attempt(
    real_receipts: tuple[DiagnosticReceipt, DiagnosticReceipt],
) -> None:
    passed, preflight = real_receipts
    pins = _pins((passed, preflight))
    passed_id = passed.record["attempt_id"]

    for damaged in (
        replace(passed, junit_sha256=None),
        replace(passed, observer_sha256=None),
        replace(passed, collection_sha256=None),
    ):
        result = verify_diagnostic_receipts(pins, (damaged, preflight))

        assert result["complete"] is False
        assert result["issues"]
        assert result["retry_attempt_ids"] == [passed_id]
        assert result["attempt_status_counts"].get("unrun") == 1


def test_forged_unrun_record_and_stale_scope_are_localized(
    real_receipts: tuple[DiagnosticReceipt, DiagnosticReceipt],
) -> None:
    passed, preflight = real_receipts
    receipts = (passed, preflight)
    pins = _pins(receipts)
    passed_id = passed.record["attempt_id"]
    preflight_id = preflight.record["attempt_id"]

    forged_record: dict[str, Any] = copy.deepcopy(dict(passed.record))
    forged_record.update(
        status="unrun",
        unrun_reason="required_input_unavailable",
        nodes={},
        phase_status="missing",
        phase_reports=[],
    )
    forged = replace(passed, record=forged_record)
    forged_result = verify_diagnostic_receipts(pins, (forged, preflight))
    assert forged_result["complete"] is False
    assert forged_result["retry_attempt_ids"] == [passed_id]
    assert forged_result["attempt_status_counts"].get("unrun") == 1

    forged_pass = replace(
        preflight, record={**preflight.record, "status": "passed", "unrun_reason": None}
    )
    # Even a newly pinned marker cannot stand in for a JUnit report and phase stream.
    malformed = (passed, forged_pass)
    refused = verify_diagnostic_receipts(_pins(malformed), malformed)
    assert refused["retry_attempt_ids"] == [preflight_id]
    assert refused["attempt_status_counts"] == {"passed": 1}

    wrong_node = copy.deepcopy(dict(passed.record))
    wrong_node["status"] = "call_failed"
    wrong_node["nodes"] = dict.fromkeys(wrong_node["nodes"], "call_failed")
    wrong_terminal = (replace(passed, record=wrong_node), preflight)
    mismatch = verify_diagnostic_receipts(_pins(wrong_terminal), wrong_terminal)
    assert mismatch["issues"] == {passed_id: "inconsistent_phases"}

    stale_scope = replace(passed.scope, profile="stale-profile")
    stale_pins = dict(pins)
    stale_pins[passed_id] = replace(pins[passed_id], scope=stale_scope)
    stale_result = verify_diagnostic_receipts(stale_pins, receipts)
    assert stale_result["complete"] is False
    assert stale_result["retry_attempt_ids"] == [passed_id]
    assert preflight_id not in stale_result["retry_attempt_ids"]


def test_missing_receipt_names_only_the_absent_attempt(
    real_receipts: tuple[DiagnosticReceipt, DiagnosticReceipt],
) -> None:
    passed, preflight = real_receipts
    pins = _pins((passed, preflight))

    result = verify_diagnostic_receipts(pins, (passed,))

    assert result["complete"] is False
    assert result["issues"]
    assert result["retry_attempt_ids"] == [preflight.record["attempt_id"]]
    assert result["authority_status"] == "not_established"


def test_compact_selection_cannot_credit_a_missing_node(
    real_receipts: tuple[DiagnosticReceipt, DiagnosticReceipt],
) -> None:
    passed, preflight = real_receipts
    record = passed.record
    evidence = record["source_identity"]["evidence_sha256"]
    selected = list(record["nodes"])
    node_hash = _sha256(json.dumps(selected).encode())
    row = {
        "attempt_id": record["attempt_id"],
        "environment_sha256": passed.scope.environment_sha256,
        "attempt_sha256": evidence["attempt.json"],
        "source_sha256": passed.scope.inputs_sha256,
        "binding_sha256": _sha256(json.dumps(vars(passed.scope), sort_keys=True).encode()),
        "receipt_sha256": receipt_digest(passed),
        "order_sha256": node_hash,
        "node_set_sha256": node_hash,
        "junit_sha256": passed.junit_sha256,
        "observer_sha256": passed.observer_sha256,
        "collection_sha256": passed.collection_sha256,
        "expected_count": 2,
        "selected_count": len(selected),
        "missing_count": 1,
        "unexpected_count": 0,
        "observed_status": record["status"],
        "status": "selection_incomplete",
        "exit": 0,
        "counted_successes": 0,
        "terminal": {"passed": 1},
        "phase_totals": {f"{e['when']}/{e['outcome']}": 1 for e in record["phase_reports"]},
    }
    compact = replace(passed, record=row)
    batch = (compact, preflight)
    result = verify_diagnostic_receipts(_pins(batch), batch)
    assert result["complete"]
    assert result["attempt_status_counts"] == {"selection_incomplete": 1, "unrun": 1}
    assert result["compact_selected_occurrences"] == 1
    assert result["detailed_counts"]["unique_nodes"] == 0
    assert selected[0] not in json.dumps(result)

    upgraded = replace(compact, record={**row, "status": "passed", "counted_successes": 1})
    mutant = (upgraded, preflight)
    rejected = verify_diagnostic_receipts(_pins(mutant), mutant)
    assert rejected["issues"] == {record["attempt_id"]: "inconsistent_totals"}
    assert rejected["attempt_status_counts"] == {"unrun": 1}
