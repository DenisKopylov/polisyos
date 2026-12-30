from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any, cast

import pytest

from tools.research.benchmarks import run_parallel


def _registered_job(suite_id: str) -> run_parallel.SuiteJob:
    from benchmarks.suite_registry import spec_by_suite_id

    spec = spec_by_suite_id(suite_id)
    assert spec is not None and spec.suite_id == suite_id
    return run_parallel.SuiteJob(
        spec.suite_id,
        spec.label,
        str(spec.script_path),
        spec.memory_gib_hint,
    )


def _capability_withheld_payload(suite_id: str) -> dict[str, Any]:
    from benchmarks.reporting import WORKFLOW_LEVELS

    payload = _standard_payload(suite_id)
    payload.update(
        {
            "proof_class": "capability_gap",
            "evidence_bundle_complete": False,
            "public_claim_eligible": False,
            "workflow_verdicts": dict.fromkeys(WORKFLOW_LEVELS, "UNKNOWN"),
            "release_gate_results": {
                "passes_all": False,
                "checks": {
                    "control_cases_passed": True,
                    "claim_evidence_verified": False,
                },
            },
        }
    )
    return payload


def _single_pass_report(circuit_name: str, case_name: str) -> Any:
    from benchmarks.harness import BenchmarkCircuit, BenchmarkReport, CaseResult, Verdict

    circuit = BenchmarkCircuit(circuit_name)
    return BenchmarkReport(
        circuits=[circuit],
        cases=[
            CaseResult(
                name=case_name,
                circuit=circuit,
                verdict=Verdict.PASS,
                elapsed_s=0.01,
                memory_delta_mb=0.0,
            )
        ],
        circuit_scores={},
    )


class _ExitedProcess:
    def __init__(self, returncode: int) -> None:
        self.returncode = returncode

    def poll(self) -> int:
        return self.returncode

    def communicate(self) -> tuple[str, str]:
        return "", ""


def _standard_payload(
    suite_id: str = "suite-1",
    *,
    status: str = "passed",
    mode: str | None = None,
    n_total: int = 1,
    n_passed: int = 1,
    n_failed: int = 0,
    n_errors: int = 0,
    n_skipped: int = 0,
    n_over_budget: int = 0,
    failure_reason: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "suite_id": suite_id,
        "mode": mode if mode is not None else run_parallel.MODE,
        "overall_status": status,
        "release_gate_results": {},
        "n_total": n_total,
        "n_passed": n_passed,
        "n_failed": n_failed,
        "n_errors": n_errors,
        "n_skipped": n_skipped,
        "n_over_budget": n_over_budget,
        "pass_rate": n_passed / n_total if n_total else 0.0,
        "cases": [],
    }
    remaining_budget = n_over_budget
    for outcome, count in (
        ("passed", n_passed),
        ("failed", n_failed),
        ("error", n_errors),
        ("skipped", n_skipped),
    ):
        for _ in range(count):
            budget_exceeded = remaining_budget > 0
            if budget_exceeded:
                remaining_budget -= 1
            case_status = "over_budget" if outcome == "passed" and budget_exceeded else outcome
            payload["cases"].append(
                {
                    "case_id": f"case-{len(payload['cases'])}",
                    "status": case_status,
                    "runtime_budget_exceeded": budget_exceeded,
                }
            )
    if failure_reason is not None:
        payload["failure_reason"] = failure_reason
    return payload


def _run_one_suite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    report: dict[str, Any] | list[Any] | None,
    report_text: str | None = None,
    process_exit_code: int = 0,
    job: run_parallel.SuiteJob | None = None,
) -> tuple[int, dict[str, Any]]:
    reports = tmp_path / "reports"
    reports.mkdir()
    report_path = reports / "suite.json"
    if report_text is not None:
        report_path.write_text(report_text, encoding="utf-8")
    elif report is not None:
        report_path.write_text(json.dumps(report), encoding="utf-8")
    active_job = job or run_parallel.SuiteJob("suite-1", "Suite 1", "suite.py", 1.0)
    process = cast("subprocess.Popen[str]", _ExitedProcess(process_exit_code))

    def launch_suite(_job: run_parallel.SuiteJob) -> run_parallel.RunningSuite:
        return run_parallel.RunningSuite(
            job=active_job,
            process=process,
            started_at=time.monotonic(),
            json_file=report_path,
            log_file=reports / "suite.log",
        )

    monkeypatch.setattr(run_parallel, "REPORTS", reports)
    monkeypatch.setattr(run_parallel, "_parse_suites", lambda: [active_job])
    monkeypatch.setattr(run_parallel, "_launch_suite", launch_suite)

    result = run_parallel.main()
    summary = json.loads((reports / "summary.json").read_text(encoding="utf-8"))
    return result, summary


def _assert_outcome(
    summary: dict[str, Any],
    *,
    status: str,
    report_status: str,
    suite_status: str | None,
    process_status: str = "success",
) -> None:
    suite = summary["suite_results"][0]
    assert suite["status"] == status
    assert suite["process_status"] == process_status
    assert suite["report_status"] == report_status
    assert suite["suite_status"] == suite_status


@pytest.mark.parametrize(
    ("report", "report_text", "process_exit_code", "expected_status", "expected_report"),
    [
        (None, None, 0, "error", "missing"),
        (None, "{", 0, "error", "invalid"),
        ([], None, 0, "error", "invalid"),
        ({}, None, 0, "error", "invalid"),
        (_standard_payload(status="failed", n_failed=1, n_passed=0), None, 0, "failed", "valid"),
        (
            _standard_payload(status="passed", n_failed=1, n_passed=0),
            None,
            0,
            "error",
            "invalid",
        ),
        (
            _standard_payload(status="mystery"),
            None,
            0,
            "error",
            "invalid",
        ),
        (
            _standard_payload(status="skipped", n_total=0, n_passed=0),
            None,
            0,
            "skipped",
            "valid",
        ),
        (
            _standard_payload(status="over_budget", n_over_budget=1),
            None,
            0,
            "over_budget",
            "valid",
        ),
        (
            _standard_payload(status="error", n_passed=0, n_errors=1),
            None,
            0,
            "error",
            "valid",
        ),
        (
            _standard_payload(status="passed"),
            None,
            7,
            "error",
            "valid",
        ),
    ],
)
def test_parallel_runner_validates_standard_reports_and_process_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    report: dict[str, Any] | list[Any] | None,
    report_text: str | None,
    process_exit_code: int,
    expected_status: str,
    expected_report: str,
) -> None:
    result, summary = _run_one_suite(
        tmp_path,
        monkeypatch,
        report=report,
        report_text=report_text,
        process_exit_code=process_exit_code,
    )

    assert result == (0 if expected_status in {"passed", "over_budget", "skipped"} else 1)
    suite_status = expected_status if expected_report == "valid" else None
    if process_exit_code != 0 and expected_report == "valid":
        suite_status = "passed"
    _assert_outcome(
        summary,
        status=expected_status,
        report_status=expected_report,
        suite_status=suite_status,
        process_status="success" if process_exit_code == 0 else "error",
    )
    if expected_status == "error":
        assert summary["n_errors"] == 1
        assert summary["n_passed"] == 0
    if process_exit_code != 0:
        suite = summary["suite_results"][0]
        assert suite["n_passed"] == 1
        assert suite["suite_status"] == "passed"
        assert summary["n_errors"] == 1
        assert summary["n_passed"] == 0


def test_parallel_runner_rejects_standard_report_with_wrong_suite_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = _standard_payload("some-other-suite")
    result, summary = _run_one_suite(tmp_path, monkeypatch, report=report)

    assert result == 1
    _assert_outcome(
        summary,
        status="error",
        report_status="invalid",
        suite_status=None,
    )
    assert "suite_id" in summary["suite_results"][0]["report_issue"]


def test_parallel_runner_accepts_temporal_release_gate_failure_with_passed_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = run_parallel.SuiteJob(
        "temporal_gold", "Temporal gold", "benchmarks/temporal/temporal_gold_benchmark.py", 1.0
    )
    report = _standard_payload("temporal_gold", status="failed")
    report["release_gate_results"] = {"passes_all": False}
    result, summary = _run_one_suite(tmp_path, monkeypatch, report=report, job=job)

    assert result == 1
    _assert_outcome(
        summary,
        status="failed",
        report_status="valid",
        suite_status="failed",
    )


def test_parallel_runner_rejects_passing_temporal_gate_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = run_parallel.SuiteJob(
        "temporal_gold", "Temporal gold", "benchmarks/temporal/temporal_gold_benchmark.py", 1.0
    )
    report = _standard_payload("temporal_gold", status="failed")
    report["release_gate_results"] = {"passes_all": True}
    result, summary = _run_one_suite(tmp_path, monkeypatch, report=report, job=job)

    assert result == 1
    _assert_outcome(
        summary,
        status="error",
        report_status="invalid",
        suite_status=None,
    )


def test_parallel_runner_accepts_phase2_writer_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = run_parallel.SuiteJob(
        "phase2_econometrics_frontier", "Phase 2", "benchmarks/econometrics/phase2_frontier.py", 1.0
    )
    report = {
        "suite_id": job.suite_id,
        "status": "pass",
        "metrics": {"post_selection_ci_count": 2},
    }
    result, summary = _run_one_suite(tmp_path, monkeypatch, report=report, job=job)

    assert result == 0
    _assert_outcome(
        summary,
        status="passed",
        report_status="valid",
        suite_status="passed",
    )


@pytest.mark.parametrize(
    "report",
    [
        {"suite_id": "phase2_econometrics_frontier", "status": "pass", "metrics": {}},
        {
            "suite_id": "phase2_econometrics_frontier",
            "status": "mystery",
            "metrics": {"post_selection_ci_count": 2},
        },
    ],
)
def test_parallel_runner_rejects_incomplete_phase2_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, report: dict[str, Any]
) -> None:
    job = run_parallel.SuiteJob(
        "phase2_econometrics_frontier", "Phase 2", "benchmarks/econometrics/phase2_frontier.py", 1.0
    )
    result, summary = _run_one_suite(tmp_path, monkeypatch, report=report, job=job)

    assert result == 1
    _assert_outcome(
        summary,
        status="error",
        report_status="invalid",
        suite_status=None,
    )


def test_parallel_runner_accepts_legacy_ks_writer_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = run_parallel.SuiteJob(
        "capability_ks_lite_multiplicity",
        "KS multiplicity",
        "benchmarks/capability_wins/demo_krusell_smith_multiplicity.py",
        1.0,
    )
    report = {
        "benchmark_id": "demo_krusell_smith_multiplicity",
        "passed": True,
        "metrics": {"num_equilibria": 2},
        "report": {"equilibria": []},
    }
    result, summary = _run_one_suite(tmp_path, monkeypatch, report=report, job=job)

    assert result == 0
    _assert_outcome(
        summary,
        status="passed",
        report_status="valid",
        suite_status="passed",
    )


def test_parallel_runner_rejects_legacy_ks_identity_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = run_parallel.SuiteJob(
        "capability_ks_lite_multiplicity",
        "KS multiplicity",
        "benchmarks/capability_wins/demo_krusell_smith_multiplicity.py",
        1.0,
    )
    report = {
        "benchmark_id": "different_benchmark",
        "passed": True,
        "metrics": {"num_equilibria": 2},
        "report": {"equilibria": []},
    }
    result, summary = _run_one_suite(tmp_path, monkeypatch, report=report, job=job)

    assert result == 1
    _assert_outcome(
        summary,
        status="error",
        report_status="invalid",
        suite_status=None,
    )


@pytest.mark.parametrize(
    ("suite_id", "script", "include_mode"),
    [
        ("ordinary_suite", "ordinary.py", True),
        (
            "phase2_econometrics_frontier",
            "benchmarks/econometrics/phase2_frontier.py",
            False,
        ),
        (
            "capability_ks_lite_multiplicity",
            "benchmarks/capability_wins/demo_krusell_smith_multiplicity.py",
            False,
        ),
    ],
)
def test_launch_suite_preserves_registered_script_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    suite_id: str,
    script: str,
    include_mode: bool,
) -> None:
    reports = tmp_path / "reports"
    reports.mkdir()
    job = run_parallel.SuiteJob(suite_id, suite_id, script, 1.0)
    captured: list[str] = []

    def fake_popen(command: list[str], **_kwargs: Any) -> _ExitedProcess:
        captured.extend(command)
        return _ExitedProcess(0)

    monkeypatch.setattr(run_parallel, "REPORTS", reports)
    monkeypatch.setattr(run_parallel, "_suite_env", lambda: {})
    monkeypatch.setattr(run_parallel.subprocess, "Popen", fake_popen)

    running = run_parallel._launch_suite(job)

    expected = [run_parallel.sys.executable, script]
    if include_mode:
        expected.extend(["--mode", run_parallel.MODE])
    expected.extend(["--json", str(running.json_file)])
    assert captured == expected


def test_parallel_runner_rejects_case_status_count_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = _standard_payload()
    report["cases"][0]["status"] = "failed"
    result, summary = _run_one_suite(tmp_path, monkeypatch, report=report)

    assert result == 1
    _assert_outcome(
        summary,
        status="error",
        report_status="invalid",
        suite_status=None,
    )


def test_parallel_runner_accepts_advanced_preflight_skip_builder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from benchmarks.advanced.common import _suite_state_payload

    suite_id = "temporal_paths_hidden_release"
    reason = "hidden release manifest unavailable"
    payload = _suite_state_payload(
        suite_id,
        mode="acceptance",
        overall_status="skipped",
        reason=reason,
    )
    job = run_parallel.SuiteJob(suite_id, "Hidden temporal paths", "suite.py", 1.0)

    result = run_parallel._standard_suite_report(payload, job, expected_mode="acceptance")

    assert result.report_status == "valid"
    assert result.suite_status == "skipped"
    assert payload["n_total"] == 0
    assert payload["n_skipped"] == 1
    assert payload["cases"] == []
    assert payload["failure_reason"] == reason
    assert reason in payload["degraded_reasons"]


def test_parallel_runner_reconciles_real_report_builder_cases_and_counts() -> None:
    from benchmarks.harness import BenchmarkCircuit, BenchmarkReport, CaseResult, Verdict
    from benchmarks.reporting import build_report_payload

    circuit = BenchmarkCircuit.ESTIMATION
    report = BenchmarkReport(
        circuits=[circuit],
        cases=[
            CaseResult(
                name="budgeted-pass",
                circuit=circuit,
                verdict=Verdict.PASS,
                elapsed_s=0.2,
                memory_delta_mb=0.0,
                runtime_budget_s=0.1,
                runtime_budget_exceeded=True,
            ),
            CaseResult(
                name="ordinary-pass",
                circuit=circuit,
                verdict=Verdict.PASS,
                elapsed_s=0.01,
                memory_delta_mb=0.0,
            ),
            CaseResult(
                name="real-failure",
                circuit=circuit,
                verdict=Verdict.FAIL,
                elapsed_s=0.01,
                memory_delta_mb=0.0,
            ),
        ],
        circuit_scores={},
    )
    payload = build_report_payload(
        report,
        suite_id="suite-1",
        mode=run_parallel.MODE,
        preflight={"run_id": "unit-test", "data_source": "synthetic"},
    )

    validated = run_parallel._standard_suite_report(
        payload, run_parallel.SuiteJob("suite-1", "Suite 1", "suite.py", 1.0)
    )

    assert validated.report_status == "valid"
    assert validated.suite_status == "failed"
    assert payload["n_passed"] == 2
    assert payload["n_failed"] == 1
    assert payload["n_over_budget"] == 1
    assert [case["status"] for case in payload["cases"]] == [
        "over_budget",
        "passed",
        "failed",
    ]


def test_parallel_runner_rejects_passed_status_with_failed_release_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = _standard_payload()
    report["release_gate_results"] = {"passes_all": False}
    result, summary = _run_one_suite(tmp_path, monkeypatch, report=report)

    assert result == 1
    _assert_outcome(
        summary,
        status="error",
        report_status="invalid",
        suite_status=None,
    )


def test_parallel_runner_accepts_symbolic_execution_with_frontier_promotion_withheld(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from benchmarks.symbolic import run_symbolic_benchmark

    report = _single_pass_report("symbolic", "registered-frontier-control")
    case = report.cases[0]
    monkeypatch.setattr(run_symbolic_benchmark, "_build_cases", lambda: [case])
    monkeypatch.setattr(run_symbolic_benchmark, "_claim_replay_cases", lambda _cases: [case])
    payload = run_symbolic_benchmark._report_to_dict(
        report,
        mode=run_symbolic_benchmark.BenchmarkMode.SMOKE,
        preflight={"run_id": "unit-test", "data_source": "synthetic"},
    )
    job = _registered_job("symbolic")

    result, summary = _run_one_suite(tmp_path, monkeypatch, report=payload, job=job)

    assert payload["overall_status"] == "passed"
    assert payload["release_gate_results"]["checks"] == {
        "full_registered_selection": True,
        "all_cases_passed_within_budget": True,
        "native_frontier_obligations_resolved": False,
    }
    assert result == 0
    _assert_outcome(
        summary,
        status="passed",
        report_status="valid",
        suite_status="passed",
    )
    assert summary["suite_results"][0]["release_gate_passes_all"] is False


def test_parallel_runner_rejects_symbolic_withheld_gate_with_failed_execution_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = _registered_job("symbolic")
    report = _standard_payload("symbolic")
    report.update(
        {
            "proof_class": "frontier_correctness",
            "release_gate_results": {
                "passes_all": False,
                "checks": {
                    "full_registered_selection": False,
                    "all_cases_passed_within_budget": True,
                    "native_frontier_obligations_resolved": False,
                },
            },
        }
    )

    result, summary = _run_one_suite(tmp_path, monkeypatch, report=report, job=job)

    assert result == 1
    _assert_outcome(
        summary,
        status="error",
        report_status="invalid",
        suite_status=None,
    )


def test_parallel_runner_accepts_registered_capability_execution_with_promotion_withheld(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from benchmarks.capability_wins import demo_fusion_plus_missingness

    job = _registered_job("capability_fusion_missingness")
    report = _single_pass_report("capability_wins", "missingness-control")
    payload = demo_fusion_plus_missingness._report_to_dict(
        report,
        mode=run_parallel.MODE,
        preflight={"run_id": "unit-test", "data_source": "synthetic"},
    )

    result, summary = _run_one_suite(tmp_path, monkeypatch, report=payload, job=job)

    assert payload["overall_status"] == "passed"
    assert payload["release_gate_results"]["checks"] == {
        "control_cases_passed": True,
        "claim_evidence_verified": False,
    }
    assert result == 0
    _assert_outcome(
        summary,
        status="passed",
        report_status="valid",
        suite_status="passed",
    )
    assert summary["suite_results"][0]["release_gate_passes_all"] is False


@pytest.mark.parametrize("mutation", ["eligible", "control_failed", "workflow_pass"])
def test_parallel_runner_rejects_inconsistent_shared_capability_promotion_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutation: str
) -> None:
    job = _registered_job("capability_fusion_missingness")
    report = _capability_withheld_payload(job.suite_id)
    if mutation == "eligible":
        report["public_claim_eligible"] = True
    elif mutation == "control_failed":
        report["release_gate_results"]["checks"]["control_cases_passed"] = False
    else:
        report["workflow_verdicts"]["identifiable"] = "PASS"

    result, summary = _run_one_suite(tmp_path, monkeypatch, report=report, job=job)

    assert result == 1
    _assert_outcome(
        summary,
        status="error",
        report_status="invalid",
        suite_status=None,
    )


def test_parallel_runner_accepts_multi_source_diagnostic_execution_with_promotion_withheld(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from benchmarks.capability_wins import demo_multi_source_transport
    from benchmarks.claim_gate import _evaluate_suite_report
    from benchmarks.suite_registry import spec_by_suite_id

    job = _registered_job("capability_multi_source")
    report = _single_pass_report("capability_wins", "exact-trial-control")
    payload = demo_multi_source_transport._report_to_dict(
        report,
        mode=run_parallel.MODE,
        preflight={"run_id": "unit-test", "data_source": "synthetic"},
    )

    result, summary = _run_one_suite(tmp_path, monkeypatch, report=payload, job=job)

    assert payload["overall_status"] == "passed"
    assert payload["evidence_bundle_complete"] is False
    assert payload["public_claim_eligible"] is False
    assert payload["release_gate_results"]["checks"] == {
        "symbolic_control_cases_passed": True,
        "complementary_source_laws_verified": False,
    }
    assert result == 0
    _assert_outcome(
        summary,
        status="passed",
        report_status="valid",
        suite_status="passed",
    )
    assert summary["suite_results"][0]["release_gate_passes_all"] is False

    claim_dir = tmp_path / "claim_reports"
    claim_dir.mkdir()
    (claim_dir / f"{job.suite_id}.json").write_text(json.dumps(payload), encoding="utf-8")
    spec = spec_by_suite_id(job.suite_id)
    assert spec is not None
    claim_result = _evaluate_suite_report(spec, json_dir=claim_dir)
    assert claim_result["claim_ready"] is False
    assert claim_result["status"] == "failed"


@pytest.mark.parametrize(
    ("suite_id", "script"),
    [
        ("suite-1", "suite.py"),
        ("capability_fusion_missingness", "unregistered.py"),
    ],
)
def test_parallel_runner_rejects_withheld_capability_shape_outside_registry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    suite_id: str,
    script: str,
) -> None:
    job = run_parallel.SuiteJob(suite_id, suite_id, script, 1.0)
    report = _capability_withheld_payload(suite_id)
    result, summary = _run_one_suite(tmp_path, monkeypatch, report=report, job=job)

    assert result == 1
    _assert_outcome(
        summary,
        status="error",
        report_status="invalid",
        suite_status=None,
    )


def test_parallel_runner_rejects_overflowing_pass_rate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report_text = json.dumps(_standard_payload()).replace('"pass_rate": 1.0', '"pass_rate": 1e999')
    result, summary = _run_one_suite(tmp_path, monkeypatch, report=None, report_text=report_text)

    assert result == 1
    _assert_outcome(
        summary,
        status="error",
        report_status="invalid",
        suite_status=None,
    )


def test_parallel_runner_rejects_missing_case_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = _standard_payload()
    del report["cases"][0]["status"]
    result, summary = _run_one_suite(tmp_path, monkeypatch, report=report)

    assert result == 1
    _assert_outcome(
        summary,
        status="error",
        report_status="invalid",
        suite_status=None,
    )


@pytest.mark.parametrize(
    ("mode", "status", "expected_report"),
    [
        ("smoke", "passed", "valid"),
        ("acceptance", "passed", "invalid"),
        ("acceptance", "failed", "valid"),
    ],
)
def test_temporal_hidden_gate_outcome_is_mode_scoped(
    mode: str, status: str, expected_report: str
) -> None:
    payload = _standard_payload("temporal_hidden", status=status, mode=mode)
    payload["release_gate_results"] = {"passes_all": False}
    job = run_parallel.SuiteJob(
        "temporal_hidden", "Hidden temporal", "temporal_hidden_benchmark.py", 1.0
    )

    report = run_parallel._standard_suite_report(payload, job, expected_mode=mode)

    assert report.report_status == expected_report
    assert report.suite_status == (status if expected_report == "valid" else None)


def test_temporal_hidden_smoke_keeps_failed_gate_visible_in_summary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from benchmarks.harness import BenchmarkCircuit, BenchmarkReport, CaseResult, Verdict
    from benchmarks.temporal import temporal_hidden_benchmark

    monkeypatch.setattr(run_parallel, "MODE", "smoke")
    circuit = BenchmarkCircuit.ESTIMATION
    report = BenchmarkReport(
        circuits=[circuit],
        cases=[
            CaseResult(
                name="smoke-case",
                circuit=circuit,
                verdict=Verdict.PASS,
                elapsed_s=0.01,
                memory_delta_mb=0.0,
            )
        ],
        circuit_scores={},
    )

    class StubHarness:
        def register(self, _case: object) -> None:
            pass

        def run(self, *, circuit: BenchmarkCircuit) -> BenchmarkReport:
            return report

    hidden_summary = {
        "n_total": 1,
        "n_passed": 1,
        "pass_rate": 1.0,
        "passes_all": False,
        "safe_rejection_rate": 0.0,
        "diagnostics_presence_rate": 1.0,
        "fallback_success_rate": 1.0,
        "artifact_reload_failure_rate": 0.0,
    }
    monkeypatch.setattr(temporal_hidden_benchmark, "BenchmarkHarness", StubHarness)
    monkeypatch.setattr(temporal_hidden_benchmark, "hidden_fixtures", lambda: [object()])
    monkeypatch.setattr(
        temporal_hidden_benchmark,
        "benchmark_case_from_fixture",
        lambda _fixture, *, circuit: object(),
    )
    monkeypatch.setattr(
        temporal_hidden_benchmark, "extract_temporal_evaluations", lambda _report: []
    )
    monkeypatch.setattr(
        temporal_hidden_benchmark, "build_hidden_summary", lambda _evaluations: hidden_summary
    )
    monkeypatch.setattr(
        temporal_hidden_benchmark, "build_temporal_suite_backtest", lambda **_kwargs: {}
    )

    payload = temporal_hidden_benchmark._build_payload("smoke", quiet=True)
    gates = payload["release_gate_results"]
    job = run_parallel.SuiteJob(
        "temporal_hidden",
        "Hidden temporal",
        "benchmarks/temporal/temporal_hidden_benchmark.py",
        1.0,
    )
    result, summary = _run_one_suite(tmp_path, monkeypatch, report=payload, job=job)

    assert payload["overall_status"] == "passed"
    assert payload["mode"] == "smoke"
    assert gates["passes_all"] is False
    assert result == 0
    suite = summary["suite_results"][0]
    assert suite["status"] == "passed"
    assert suite["suite_status"] == "passed"
    assert suite["report_mode"] == "smoke"
    assert suite["release_gate_results"] == gates
    assert suite["release_gate_passes_all"] is False
    assert summary["n_passed"] == 1
    assert summary["n_release_gates_not_passed"] == 1
    output = capsys.readouterr().out
    assert "[SMOKE]" in output
    assert "release gates not passed" in output
