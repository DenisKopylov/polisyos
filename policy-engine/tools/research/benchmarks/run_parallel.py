#!/usr/bin/env python3
"""Parallel benchmark runner with worker and memory-aware scheduling."""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import time
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from tools.lib.imports import repo_root_from

REPO = repo_root_from(__file__)
SRC = REPO / "src"
BENCH_DIR = REPO / "benchmarks"
REPORTS = BENCH_DIR / "_reports"
REPORTS.mkdir(exist_ok=True)

_cpu = os.cpu_count() or 4
MAX_WORKERS = int(os.environ.get("BENCH_WORKERS", str(max(2, _cpu - 2))))
MODE = os.environ.get("BENCH_MODE", "smoke")
RUN_ID = os.environ.get(
    "BENCH_RUN_ID",
    f"parallel-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}",
)

sys.path.insert(0, str(SRC))
sys.path.insert(0, str(REPO))

from benchmarks.reporting import WORKFLOW_LEVELS, summarize_suite_execution_status  # noqa: E402
from benchmarks.suite_registry import filtered_suite_specs, spec_by_suite_id  # noqa: E402


@dataclass(frozen=True)
class SuiteJob:
    suite_id: str
    label: str
    script: str
    memory_gib_hint: float


@dataclass
class RunningSuite:
    job: SuiteJob
    process: subprocess.Popen[str]
    started_at: float
    json_file: Path
    log_file: Path


@dataclass(frozen=True)
class _SuiteReport:
    """Keep report parsing separate from process and suite outcomes."""

    report_status: Literal["missing", "invalid", "valid"]
    suite_status: str | None
    payload: dict[str, Any] | None
    issue: str | None = None


_SUITE_STATUSES = frozenset({"passed", "over_budget", "skipped", "failed", "error"})
_STANDARD_COUNT_FIELDS = (
    "n_total",
    "n_passed",
    "n_failed",
    "n_errors",
    "n_skipped",
    "n_over_budget",
)
_PHASE2_REPORT_SUITE_IDS = frozenset(
    {
        "phase2_econometrics_frontier",
        "phase2_distributional_frontier",
        "phase2_mobility_frontier",
        "phase2_mobility_latent_frontier",
        "phase2_network_identification",
        "phase2_spatial_identification",
    }
)
_LEGACY_KS_SUITE_ID = "capability_ks_lite_multiplicity"
_MODELESS_REPORT_SUITE_IDS = _PHASE2_REPORT_SUITE_IDS | {_LEGACY_KS_SUITE_ID}


def _system_memory_gib() -> int:
    if "BENCH_MEMORY_BUDGET_GIB" in os.environ:
        return max(1, int(float(os.environ["BENCH_MEMORY_BUDGET_GIB"])))
    try:
        page_size = os.sysconf("SC_PAGE_SIZE")
        pages = os.sysconf("SC_PHYS_PAGES")
        total_bytes = int(page_size) * int(pages)
        return max(1, int((total_bytes / (1024**3)) * 0.8))
    except (AttributeError, ValueError, OSError):
        return max(4, MAX_WORKERS * 2)


MEMORY_BUDGET_GIB = _system_memory_gib()


def _parse_suites() -> list[SuiteJob]:
    profile = os.environ.get("BENCH_PROFILE") or None
    contour = os.environ.get("BENCH_CONTOUR") or None
    visibility = os.environ.get("BENCH_VISIBILITY") or None
    specs = filtered_suite_specs(
        profile=profile,
        validation_contour=contour,
        visibility=visibility,
    )
    ordered = sorted(
        specs,
        key=lambda spec: (-float(spec.memory_gib_hint), spec.suite_id),
    )
    return [
        SuiteJob(
            suite_id=spec.suite_id,
            label=spec.label,
            script=str(spec.script_path),
            memory_gib_hint=float(spec.memory_gib_hint),
        )
        for spec in ordered
    ]


def _suite_env() -> dict[str, str]:
    return {
        **os.environ,
        "PYTHONPATH": f"{SRC}:{REPO}:{os.environ.get('PYTHONPATH', '')}",
        "BENCH_MODE": MODE,
        "BENCH_RUN_ID": RUN_ID,
    }


def _launch_suite(job: SuiteJob) -> RunningSuite:
    json_file = REPORTS / f"{job.suite_id}.json"
    log_file = REPORTS / f".{job.suite_id}.log"
    if json_file.exists():
        json_file.unlink()
    if log_file.exists():
        log_file.unlink()
    command = [sys.executable, job.script]
    if job.suite_id not in _MODELESS_REPORT_SUITE_IDS:
        command.extend(["--mode", MODE])
    command.extend(["--json", str(json_file)])
    process = subprocess.Popen(  # noqa: S603
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_suite_env(),
    )
    return RunningSuite(
        job=job,
        process=process,
        started_at=time.monotonic(),
        json_file=json_file,
        log_file=log_file,
    )


def _write_log(path: Path, stdout: str, stderr: str) -> None:
    path.write_text(
        stdout + (("\n--- STDERR ---\n" + stderr) if stderr else ""),
        encoding="utf-8",
    )


def _invalid_suite_report(issue: str) -> _SuiteReport:
    return _SuiteReport("invalid", None, None, issue)


def _has_metrics(payload: dict[str, Any]) -> bool:
    metrics = payload.get("metrics")
    return (
        isinstance(metrics, dict)
        and bool(metrics)
        and all(isinstance(key, str) and bool(key.strip()) for key in metrics)
    )


def _is_valid_withheld_promotion_execution(
    payload: dict[str, Any],
    job: SuiteJob,
    *,
    suite_status: str,
    derived_status: str,
    gate_results: dict[str, Any],
) -> bool:
    """Recognize registered diagnostic passes whose scientific gate stays closed."""
    if suite_status != "passed" or derived_status != "passed":
        return False
    if gate_results.get("passes_all") is not False:
        return False

    spec = spec_by_suite_id(job.suite_id)
    if (
        spec is None
        or spec.suite_id != job.suite_id
        or Path(job.script) != spec.script_path
        or payload.get("proof_class") != spec.proof_class
    ):
        return False

    checks = gate_results.get("checks")
    if not isinstance(checks, dict):
        return False

    if job.suite_id == "symbolic":
        expected_checks = {
            "full_registered_selection",
            "all_cases_passed_within_budget",
            "native_frontier_obligations_resolved",
        }
        return (
            spec.proof_class == "frontier_correctness"
            and set(checks) == expected_checks
            and all(type(value) is bool for value in checks.values())
            and checks["full_registered_selection"] is True
            and checks["all_cases_passed_within_budget"] is True
            and checks["native_frontier_obligations_resolved"] is False
            and payload.get("evidence_bundle_complete") is not True
            and payload.get("public_claim_eligible") is not True
        )

    if spec.proof_class != "capability_gap":
        return False
    if (
        payload.get("evidence_bundle_complete") is not False
        or payload.get("public_claim_eligible") is not False
    ):
        return False

    if job.suite_id == "capability_multi_source":
        expected_checks = {
            "symbolic_control_cases_passed",
            "complementary_source_laws_verified",
        }
        return (
            set(checks) == expected_checks
            and all(type(value) is bool for value in checks.values())
            and checks["symbolic_control_cases_passed"] is True
            and checks["complementary_source_laws_verified"] is False
        )

    workflow_verdicts = payload.get("workflow_verdicts")
    return (
        set(checks) == {"control_cases_passed", "claim_evidence_verified"}
        and type(checks["control_cases_passed"]) is bool
        and checks["control_cases_passed"] is True
        and checks["claim_evidence_verified"] is False
        and type(checks["claim_evidence_verified"]) is bool
        and isinstance(workflow_verdicts, dict)
        and set(workflow_verdicts) == set(WORKFLOW_LEVELS)
        and all(value == "UNKNOWN" for value in workflow_verdicts.values())
    )


def _standard_suite_report(
    payload: dict[str, Any], job: SuiteJob, *, expected_mode: str = MODE
) -> _SuiteReport:
    if payload.get("suite_id") != job.suite_id:
        return _invalid_suite_report("suite_id does not match the registered suite")
    if payload.get("mode") != expected_mode:
        return _invalid_suite_report("report mode does not match the requested mode")

    gate_results = payload.get("release_gate_results")
    if not isinstance(gate_results, dict):
        return _invalid_suite_report("standard release_gate_results must be an object")
    if "passes_all" in gate_results and type(gate_results["passes_all"]) is not bool:
        return _invalid_suite_report("release_gate_results.passes_all must be a boolean")
    gate_failed = gate_results.get("passes_all") is False

    raw_status = payload.get("overall_status")
    if not isinstance(raw_status, str):
        return _invalid_suite_report("missing standard overall_status")
    suite_status = raw_status.strip().lower()
    if suite_status not in _SUITE_STATUSES:
        return _invalid_suite_report("unknown standard overall_status")

    counts: dict[str, int] = {}
    for field in _STANDARD_COUNT_FIELDS:
        value = payload.get(field)
        if type(value) is not int or value < 0:
            return _invalid_suite_report(f"invalid {field}")
        counts[field] = value

    cases = payload.get("cases")
    if not isinstance(cases, list) or any(not isinstance(case, dict) for case in cases):
        return _invalid_suite_report("standard cases must be a list of objects")
    if len(cases) != counts["n_total"]:
        return _invalid_suite_report("cases length conflicts with n_total")

    case_counts = dict.fromkeys(("n_passed", "n_failed", "n_errors", "n_skipped"), 0)
    case_over_budget = 0
    for case in cases:
        case_status = case.get("status")
        budget_exceeded = case.get("runtime_budget_exceeded")
        if not isinstance(case_status, str) or type(budget_exceeded) is not bool:
            return _invalid_suite_report("case status or runtime budget flag is missing")
        if case_status == "passed":
            if budget_exceeded:
                return _invalid_suite_report("passed case conflicts with its runtime budget flag")
            case_counts["n_passed"] += 1
        elif case_status == "over_budget":
            if not budget_exceeded:
                return _invalid_suite_report("over_budget case lacks its runtime budget flag")
            case_counts["n_passed"] += 1
        elif case_status == "failed":
            case_counts["n_failed"] += 1
        elif case_status in {"error", "timeout"}:
            case_counts["n_errors"] += 1
        elif case_status == "skipped":
            case_counts["n_skipped"] += 1
        else:
            return _invalid_suite_report("unknown standard case status")
        case_over_budget += int(budget_exceeded)

    outcome_count = sum(
        counts[field] for field in ("n_passed", "n_failed", "n_errors", "n_skipped")
    )
    synthetic_preflight = counts["n_total"] == 0 and not cases and outcome_count > 0
    if synthetic_preflight:
        marker = payload.get("failure_reason")
        degraded_reasons = payload.get("degraded_reasons")
        preflight = payload.get("preflight")
        gate_results = payload.get("release_gate_results")
        synthetic_count = sum(counts[field] for field in ("n_failed", "n_errors", "n_skipped"))
        if (
            not isinstance(marker, str)
            or not marker.strip()
            or not isinstance(degraded_reasons, list)
            or marker not in degraded_reasons
            or not isinstance(preflight, dict)
            or not isinstance(gate_results, dict)
            or gate_results.get("passes_all") is not False
            or outcome_count != 1
            or counts["n_passed"] != 0
            or synthetic_count != 1
            or counts["n_over_budget"] != 0
        ):
            return _invalid_suite_report("zero-case outcome lacks the canonical preflight evidence")
    else:
        if any(case_counts[field] != counts[field] for field in case_counts):
            return _invalid_suite_report("case statuses conflict with outcome counts")
        if case_over_budget != counts["n_over_budget"]:
            return _invalid_suite_report("case runtime budget flags conflict with n_over_budget")
        if outcome_count != counts["n_total"]:
            return _invalid_suite_report("outcome counts conflict with n_total")

    pass_rate = payload.get("pass_rate")
    if isinstance(pass_rate, bool) or not isinstance(pass_rate, (int, float)):
        return _invalid_suite_report("invalid pass_rate")
    if not 0.0 <= pass_rate <= 1.0:
        return _invalid_suite_report("pass_rate must be finite and between zero and one")
    expected_rate = counts["n_passed"] / counts["n_total"] if counts["n_total"] else 0.0
    if not math.isclose(pass_rate, expected_rate, rel_tol=0.0, abs_tol=1e-9):
        return _invalid_suite_report("pass_rate conflicts with counts")

    if counts["n_over_budget"] > counts["n_total"]:
        return _invalid_suite_report("n_over_budget exceeds n_total")

    derived_status = summarize_suite_execution_status(counts)
    smoke_hidden_gate_failure = (
        job.suite_id == "temporal_hidden"
        and expected_mode == "smoke"
        and payload.get("mode") == "smoke"
        and suite_status == "passed"
        and derived_status == "passed"
        and gate_failed
    )
    withheld_promotion_execution = _is_valid_withheld_promotion_execution(
        payload,
        job,
        suite_status=suite_status,
        derived_status=derived_status,
        gate_results=gate_results,
    )
    if (
        suite_status == "passed"
        and gate_failed
        and not smoke_hidden_gate_failure
        and not withheld_promotion_execution
    ):
        return _invalid_suite_report("passed overall_status conflicts with a failed release gate")

    if suite_status == derived_status:
        pass
    elif (
        suite_status == "failed"
        and derived_status == "passed"
        and gate_failed
        and (
            job.suite_id == "temporal_gold"
            or (job.suite_id == "temporal_hidden" and expected_mode != "smoke")
        )
    ):
        # Temporal acceptance runs may fail their release scorecard even when
        # every individual case passes. Hidden smoke runs report execution status
        # separately and retain the failed gate as a distinct field.
        pass
    else:
        return _invalid_suite_report("overall_status conflicts with outcome counts or suite gate")
    return _SuiteReport("valid", suite_status, payload)


def _reject_non_json_constant(value: str) -> None:
    raise ValueError(f"non-standard JSON constant: {value}")


def _suite_status_from_artifacts(
    json_file: Path, job: SuiteJob, *, expected_mode: str = MODE
) -> _SuiteReport:
    """Validate a registered suite's required JSON report and semantic status."""
    try:
        if json_file.is_symlink():
            return _invalid_suite_report("report path is a symlink")
        if not json_file.exists():
            return _SuiteReport("missing", None, None, "report file was not created")
        if not json_file.is_file():
            return _invalid_suite_report("report path is not a regular file")
        payload = json.loads(
            json_file.read_text(encoding="utf-8"), parse_constant=_reject_non_json_constant
        )
    except (OSError, UnicodeError, ValueError):
        return _invalid_suite_report("report could not be read as JSON")
    if not isinstance(payload, dict):
        return _invalid_suite_report("report root must be an object")

    if job.suite_id in _PHASE2_REPORT_SUITE_IDS:
        if payload.get("suite_id") != job.suite_id:
            return _invalid_suite_report("suite_id does not match the registered suite")
        if payload.get("status") != "pass" or not _has_metrics(payload):
            return _invalid_suite_report("invalid phase2 status or metrics")
        return _SuiteReport("valid", "passed", payload)

    if job.suite_id == _LEGACY_KS_SUITE_ID:
        if payload.get("benchmark_id") != Path(job.script).stem:
            return _invalid_suite_report("benchmark_id does not match the registered script")
        if type(payload.get("passed")) is not bool:
            return _invalid_suite_report("legacy passed must be a boolean")
        if not _has_metrics(payload) or not isinstance(payload.get("report"), dict):
            return _invalid_suite_report("invalid legacy metrics or report")
        return _SuiteReport("valid", "passed" if payload["passed"] else "failed", payload)

    return _standard_suite_report(payload, job, expected_mode=expected_mode)


def _finalize_suite(running: RunningSuite) -> dict[str, Any]:
    stdout, stderr = running.process.communicate()
    _write_log(running.log_file, stdout, stderr)
    elapsed = round(time.monotonic() - running.started_at, 1)
    report = _suite_status_from_artifacts(running.json_file, running.job, expected_mode=MODE)
    exit_code = running.process.returncode
    process_status = "success" if exit_code == 0 else "error"
    suite_status = report.suite_status
    status = (
        suite_status if process_status == "success" and report.report_status == "valid" else "error"
    )
    payload = report.payload
    counts = {field: payload.get(field, 0) if payload else 0 for field in _STANDARD_COUNT_FIELDS}
    gate_results = payload.get("release_gate_results") if payload else None
    gate_passes_all = gate_results.get("passes_all") if isinstance(gate_results, dict) else None
    return {
        "suite_id": running.job.suite_id,
        "label": running.job.label,
        "status": status,
        "process_status": process_status,
        "report_status": report.report_status,
        "report_mode": payload.get("mode") if payload else None,
        "release_gate_results": gate_results,
        "release_gate_passes_all": gate_passes_all,
        "report_issue": report.issue,
        "suite_status": suite_status,
        "exit_code": exit_code,
        "elapsed_s": elapsed,
        "report_exists": running.json_file.exists(),
        "report_path": str(running.json_file),
        "log_path": str(running.log_file),
        "memory_gib_hint": running.job.memory_gib_hint,
        **counts,
    }


def _status_tag(status: str) -> str:
    return {
        "passed": "PASS",
        "over_budget": "BUDGET",
        "skipped": "SKIP",
        "failed": "FAIL",
        "error": "ERROR",
    }.get(status, status.upper())


def _can_launch(job: SuiteJob, *, running: dict[str, RunningSuite]) -> bool:
    if len(running) >= MAX_WORKERS:
        return False
    used_memory = sum(item.job.memory_gib_hint for item in running.values())
    if not running:
        return True
    return used_memory + job.memory_gib_hint <= MEMORY_BUDGET_GIB


def _pick_launchable_job(
    pending: deque[SuiteJob], *, running: dict[str, RunningSuite]
) -> SuiteJob | None:
    for _ in range(len(pending)):
        job = pending[0]
        if _can_launch(job, running=running):
            return pending.popleft()
        pending.rotate(-1)
    return None


def main() -> int:
    suites = _parse_suites()
    if not suites:
        print(
            "No suites matched the current filter. Check BENCH_PROFILE / BENCH_CONTOUR "
            "/ BENCH_VISIBILITY."
        )
        return 1

    print(f"=== Parallel benchmark run: {len(suites)} suites, {MAX_WORKERS} workers ===")
    print(f"    Run ID        : {RUN_ID}")
    print(f"    Mode          : {MODE}")
    print(f"    Python        : {sys.executable}")
    print(f"    Reports       : {REPORTS}")
    print(f"    Memory budget : {MEMORY_BUDGET_GIB} GiB")
    print("    Timeout mode  : informational only")
    print(flush=True)

    pending: deque[SuiteJob] = deque(suites)
    running: dict[str, RunningSuite] = {}
    results: list[dict[str, Any]] = []
    started = time.monotonic()

    while pending or running:
        launched = False
        while pending:
            job = _pick_launchable_job(pending, running=running)
            if job is None:
                break
            running[job.suite_id] = _launch_suite(job)
            launched = True
            print(
                f"  [RUN ] {job.suite_id:50} hint={job.memory_gib_hint:>4.1f}GiB"
                f" active={len(running):>2}/{MAX_WORKERS}",
                flush=True,
            )

        completed_ids: list[str] = []
        for suite_id, item in running.items():
            if item.process.poll() is None:
                continue
            result = _finalize_suite(item)
            results.append(result)
            completed_ids.append(suite_id)
            gate_note = (
                " (release gates not passed)" if result["release_gate_passes_all"] is False else ""
            )
            status_tag = (
                "SMOKE"
                if result["status"] == "passed"
                and result["report_mode"] == "smoke"
                and result["release_gate_passes_all"] is False
                else _status_tag(result["status"])
            )
            print(
                f"  [{status_tag}] {result['suite_id']:50}"
                f" {result['elapsed_s']:7.1f}s  {result['status']}{gate_note}",
                flush=True,
            )
        for suite_id in completed_ids:
            running.pop(suite_id, None)

        if running and not launched and not completed_ids:
            time.sleep(1.0)

    wall = round(time.monotonic() - started, 1)
    by_status = {
        key: sum(1 for item in results if item["status"] == key)
        for key in ("passed", "over_budget", "skipped", "failed", "error")
    }
    blocking = by_status["failed"] + by_status["error"]
    gates_not_passed = sum(1 for item in results if item["release_gate_passes_all"] is False)
    summary = {
        "run_id": RUN_ID,
        "mode": MODE,
        "workers": MAX_WORKERS,
        "memory_budget_gib": MEMORY_BUDGET_GIB,
        "n_total": len(results),
        "n_passed": by_status["passed"],
        "n_over_budget": by_status["over_budget"],
        "n_skipped": by_status["skipped"],
        "n_failed": by_status["failed"],
        "n_errors": by_status["error"],
        "n_blocking": blocking,
        "n_release_gates_not_passed": gates_not_passed,
        "pass_rate": round(by_status["passed"] / len(results), 4) if results else 0.0,
        "wall_time_s": wall,
        "timestamp": datetime.now(UTC).isoformat(),
        "suite_results": sorted(results, key=lambda item: item["elapsed_s"]),
    }
    (REPORTS / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

    sep = "=" * 72
    print(f"\n{sep}")
    print(f"  DONE in {wall:.0f}s wall time ({MAX_WORKERS} workers)")
    print(f"  Passed     : {by_status['passed']}")
    print(f"  Over budget: {by_status['over_budget']}")
    print(f"  Skipped    : {by_status['skipped']}")
    print(f"  Failed     : {by_status['failed']}")
    print(f"  Errors     : {by_status['error']}")
    print(f"  Gates not passed: {gates_not_passed}")
    if blocking > 0:
        print("  Blocking suites:")
        for item in sorted(
            [result for result in results if result["status"] in {"failed", "error"}],
            key=lambda result: result["elapsed_s"],
            reverse=True,
        )[:10]:
            print(f"    >> {item['suite_id']:45} {item['elapsed_s']:7.1f}s  {item['status']}")
    print(f"  Summary    : {REPORTS / 'summary.json'}")
    print(sep)
    return 0 if blocking == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
