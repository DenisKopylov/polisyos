from __future__ import annotations

import dataclasses
from collections import deque
from types import SimpleNamespace

import pytest

from benchmarks import run_parallel
from benchmarks.advanced import common as advanced_common
from benchmarks.run_parallel import SuiteJob, _pick_launchable_job


def test_composition_payload_augmentation_tolerates_null_result_payload() -> None:
    payload = {
        "cases": [
            {
                "name": "proxy_case",
                "case_id": "proxy_case",
                "verdict": "pass",
                "status": "passed",
                "runtime_budget_exceeded": False,
                "result_payload": None,
            },
            {
                "name": "ok_case",
                "case_id": "ok_case",
                "verdict": "pass",
                "status": "passed",
                "runtime_budget_exceeded": False,
                "result_payload": {"composition_status": "ok", "failure_cards": []},
            },
            {
                "name": "missing_ontology_case",
                "case_id": "missing_ontology_case",
                "verdict": "error",
                "status": "error",
                "runtime_budget_exceeded": False,
                "error_msg": "TypeError: ontology input was not translated",
                "result_payload": None,
            },
        ],
        "pass_rate": 2.0 / 3.0,
        "n_total": 3,
        "n_passed": 2,
        "n_failed": 0,
        "n_errors": 1,
        "n_skipped": 0,
        "n_over_budget": 0,
        "overall_status": "error",
        "blockers": [],
    }
    preflight = {
        "run_id": "run-1",
        "validation_contour": "academic",
        "visibility": "public",
        "dependency_status": {},
        "comparator_status": {},
    }

    updated = advanced_common._augment_composition_payload(
        payload,
        suite_id="composition_alignment_public",
        preflight=preflight,
        expected_case_ids=("proxy_case", "ok_case", "missing_ontology_case"),
    )

    assert updated["suite_id"] == "composition_alignment_public"
    assert updated["certificate_metrics"]["assumption_injection_correctness"] >= 0.0
    assert updated["public_claim_eligible"] is False
    assert updated["blockers"] == ["missing_ontology_case", "proxy_case"]
    assert updated["root_blockers"] == [
        {
            "case_id": "missing_ontology_case",
            "case_status": "error",
            "cause_code": "composition_case_error",
            "message": "TypeError: ontology input was not translated",
            "blocking_reasons": [],
            "failure_types": [],
        },
        {
            "case_id": "proxy_case",
            "case_status": "invalid",
            "cause_code": "composition_case_evidence_invalid",
            "message": "passed case requires a typed composition status and failure-card list",
            "blocking_reasons": [],
            "failure_types": [],
        },
    ]


def test_composition_public_claim_requires_complete_clean_case_denominator() -> None:
    preflight = {
        "run_id": "run-1",
        "validation_contour": "academic",
        "visibility": "public",
        "dependency_status": {},
        "comparator_status": {},
    }
    payload = {
        "cases": [
            {
                "name": "invalid-control",
                "case_id": "invalid-control",
                "verdict": "pass",
                "status": "passed",
                "runtime_budget_exceeded": False,
                "result_payload": {
                    "composition_status": "broken",
                    "failure_cards": [{"failure_type": "edge_mismatch", "severity": "blocker"}],
                },
            },
            {
                "name": "valid-control",
                "case_id": "valid-control",
                "verdict": "pass",
                "status": "passed",
                "runtime_budget_exceeded": False,
                "result_payload": {"composition_status": "ok", "failure_cards": []},
            },
        ],
        "n_total": 2,
        "n_passed": 2,
        "n_failed": 0,
        "n_errors": 0,
        "n_skipped": 0,
        "n_over_budget": 0,
        "pass_rate": 1.0,
        "overall_status": "passed",
        "blockers": [],
    }

    updated = advanced_common._augment_composition_payload(
        payload,
        suite_id="composition_alignment_public",
        preflight=preflight,
        expected_case_ids=("invalid-control", "valid-control"),
    )

    assert updated["root_blockers"] == []
    assert updated["blockers"] == []
    assert updated["public_claim_eligible"] is True

    for inconsistent in ({**payload, "n_passed": 1}, {**payload, "n_passed": True}):
        inconsistent_result = advanced_common._augment_composition_payload(
            inconsistent,
            suite_id="composition_alignment_public",
            preflight=preflight,
            expected_case_ids=("invalid-control", "valid-control"),
        )
        assert inconsistent_result["public_claim_eligible"] is False
        assert any(
            blocker["cause_code"] == "composition_payload_accounting_invalid"
            for blocker in inconsistent_result["root_blockers"]
        )


def test_composition_public_claim_rejects_truncated_denominator_even_when_counts_match() -> None:
    preflight = {
        "run_id": "run-1",
        "validation_contour": "academic",
        "visibility": "public",
        "dependency_status": {},
        "comparator_status": {},
    }
    payload = {
        "cases": [
            {
                "name": "invalid-control",
                "case_id": "invalid-control",
                "verdict": "pass",
                "status": "passed",
                "runtime_budget_exceeded": False,
                "result_payload": {
                    "composition_status": "broken",
                    "failure_cards": [{"failure_type": "edge_mismatch", "severity": "blocker"}],
                },
            },
            {
                "name": "valid-control",
                "case_id": "valid-control",
                "verdict": "pass",
                "status": "passed",
                "runtime_budget_exceeded": False,
                "result_payload": {"composition_status": "ok", "failure_cards": []},
            },
        ],
        "n_total": 2,
        "n_passed": 2,
        "n_failed": 0,
        "n_errors": 0,
        "n_skipped": 0,
        "n_over_budget": 0,
        "pass_rate": 1.0,
        "overall_status": "passed",
        "blockers": [],
    }

    updated = advanced_common._augment_composition_payload(
        payload,
        suite_id="composition_alignment_public",
        preflight=preflight,
        expected_case_ids=("invalid-control", "valid-control", "required-third-control"),
    )

    assert updated["public_claim_eligible"] is False
    assert any(
        blocker["cause_code"] == "composition_case_missing"
        and blocker["case_id"] == "required-third-control"
        for blocker in updated["root_blockers"]
    )


def test_composition_public_claim_rejects_empty_case_set() -> None:
    preflight = {
        "run_id": "run-1",
        "validation_contour": "academic",
        "visibility": "public",
        "dependency_status": {},
        "comparator_status": {},
    }
    payload = {
        "cases": [],
        "n_total": 0,
        "n_passed": 0,
        "n_failed": 0,
        "n_errors": 0,
        "n_skipped": 0,
        "n_over_budget": 0,
        "pass_rate": 0.0,
        "overall_status": "skipped",
        "blockers": [],
    }

    updated = advanced_common._augment_composition_payload(
        payload,
        suite_id="composition_alignment_public",
        preflight=preflight,
        expected_case_ids=("required-first-control", "required-second-control"),
    )

    assert updated["public_claim_eligible"] is False
    assert {
        blocker["case_id"]
        for blocker in updated["root_blockers"]
        if blocker["cause_code"] == "composition_case_missing"
    } == {"required-first-control", "required-second-control"}


def test_transport_target_law_positive_controls_reject_removed_binding() -> None:
    from benchmarks.transport.transport_benchmark import (
        _case_tr_chain_target_law_symbolic_control,
        _case_tr_frontdoor_target_law_symbolic_control,
    )
    from polisyos.ir.analytics.estimand import DistributionDomain

    for case in (
        _case_tr_frontdoor_target_law_symbolic_control(),
        _case_tr_chain_target_law_symbolic_control(),
    ):
        positive = case.runner()
        assert case.checker(positive) is True

        unbound_identification = dataclasses.replace(
            positive.identification,
            required_distributions=[
                reference.model_copy(
                    update={"domain": DistributionDomain.SOURCE, "dataset_ref": None}
                )
                for reference in positive.identification.required_distributions
            ],
        )
        unbound = dataclasses.replace(positive, identification=unbound_identification)
        with pytest.raises(AssertionError, match="non-target distribution"):
            case.checker(unbound)


def test_composition_catalog_preflight_reports_missing_repo_data(tmp_path, monkeypatch) -> None:
    fake_root = tmp_path / "repo"
    fake_root.mkdir()
    preflight = {
        "run_id": "run-1",
        "validation_contour": "academic",
        "visibility": "public",
        "dependency_status": {},
        "comparator_status": {},
    }
    monkeypatch.setattr(advanced_common, "_BENCH_ROOT", fake_root)

    with pytest.raises(advanced_common.SuitePreflightFailure) as exc_info:
        advanced_common._composition_catalog_preflight(preflight)

    message = str(exc_info.value)
    assert "seed_variable_alignments.yaml" in message
    assert "proxy_metric_alignments.yaml" in message
    assert "metrics_map.yaml" in message


def test_parallel_scheduler_skips_heavy_job_when_budget_is_exhausted(monkeypatch) -> None:
    monkeypatch.setattr(run_parallel, "MEMORY_BUDGET_GIB", 16)
    pending = deque(
        [
            SuiteJob("heavy-2", "heavy", "/tmp/heavy-2.py", 14.0),
            SuiteJob("small", "small", "/tmp/small.py", 2.0),
        ]
    )
    running = {
        "heavy-1": SimpleNamespace(job=SuiteJob("heavy-1", "heavy", "/tmp/heavy-1.py", 14.0)),
    }

    selected = _pick_launchable_job(pending, running=running)

    assert selected is not None
    assert selected.suite_id == "small"
