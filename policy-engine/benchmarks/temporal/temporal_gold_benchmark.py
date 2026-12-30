"""Phase C.5 temporal gold benchmark suite."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_BENCH_ROOT = Path(__file__).resolve().parent.parent.parent
_SRC = _BENCH_ROOT / "src"
for _path in (str(_SRC), str(_BENCH_ROOT)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

# Direct CLI execution needs the source-path bootstrap above.
from benchmarks.harness import BenchmarkCircuit, BenchmarkHarness, BenchmarkReport  # noqa: E402
from benchmarks.reporting import (  # noqa: E402
    build_preflight,
    build_report_payload,
    print_preflight,
    summarize_report_outcomes,
    summarize_suite_execution_status,
)
from benchmarks.runtime import resolve_mode, resolve_tier  # noqa: E402
from benchmarks.temporal.common import (  # noqa: E402
    TEMPORAL_BENCHMARK_FAMILY,
    TEMPORAL_LITERATURE_ANCHOR,
    TemporalReadinessRefusal,
    _json_safe,
    benchmark_case_from_fixture,
    build_gold_scorecard,
    build_temporal_suite_backtest,
    extract_temporal_evaluations,
    temporal_case_details,
)
from benchmarks.temporal.fixtures import gold_fixtures  # noqa: E402

SUITE_ID = "temporal_gold"


def _root_blockers(report: BenchmarkReport) -> list[dict[str, object]]:
    """Project failed case outcomes and producer reasons to the suite root."""
    blockers: list[dict[str, object]] = []
    for case in report.cases:
        case_status = str(getattr(case.verdict, "value", case.verdict)).lower()
        if case_status == "pass" and not case.runtime_budget_exceeded:
            continue

        result = case.result_payload
        if isinstance(result, TemporalReadinessRefusal):
            blockers.append(
                {
                    "case_id": case.name,
                    "case_status": case_status,
                    "cause_code": result.reason_code,
                    "message": result.reason,
                    "readiness_decision": result.report.decision,
                    "blocking_reasons": list(result.report.blocking_reasons),
                    "positivity": _json_safe(result.report.positivity),
                    "producer_reason_code": result.reason_code,
                }
            )
            continue
        reason_code = getattr(result, "reason_code", None)
        if reason_code:
            cause_code = str(reason_code)
        elif case_status == "error" and "DataReadinessBlockedError" in str(case.error_msg):
            cause_code = "data_readiness_blocked"
        elif case_status == "error" and "temporal_engine_route_removed" in str(case.error_msg):
            cause_code = "engine_route_unavailable"
        elif case_status == "timeout":
            cause_code = "temporal_case_timeout"
        elif case.runtime_budget_exceeded:
            cause_code = "temporal_case_over_budget"
        else:
            cause_code = "temporal_expected_outcome_not_met"

        blockers.append(
            {
                "case_id": case.name,
                "case_status": case_status,
                "cause_code": cause_code,
                "message": case.error_msg,
                "expected_outcome": getattr(result, "expected_outcome", None),
                "actual_outcome": getattr(result, "actual_outcome", None),
                "producer_reason_code": reason_code,
            }
        )
    return blockers


def _build_payload(mode: str, *, quiet: bool) -> dict[str, object]:
    harness = BenchmarkHarness()
    fixtures = gold_fixtures()
    for fixture in fixtures:
        harness.register(benchmark_case_from_fixture(fixture, circuit=BenchmarkCircuit.ESTIMATION))

    report = harness.run(circuit=BenchmarkCircuit.ESTIMATION)
    evaluations = extract_temporal_evaluations(report)
    scorecard = build_gold_scorecard(evaluations)
    counts = summarize_report_outcomes(report)
    all_cases_evaluated = (
        counts["n_total"] == len(fixtures) == len(evaluations)
        and counts["n_total"] == counts["n_passed"]
    )
    scorecard["checks"]["all_registered_cases_evaluated"] = all_cases_evaluated
    scorecard["passes_all"] = bool(scorecard["passes_all"]) and all_cases_evaluated
    suite_status = summarize_suite_execution_status(counts)
    if suite_status == "passed" and not scorecard["passes_all"]:
        suite_status = "failed"
    public_claim_eligible = bool(scorecard["passes_all"])
    preflight = build_preflight(
        mode=mode,
        benchmark_tier=resolve_tier(mode=resolve_mode(mode)).value,
        data_source="synthetic_temporal_suite",
        dataset_family=TEMPORAL_BENCHMARK_FAMILY,
    )
    if not quiet:
        print_preflight(preflight)

    return build_report_payload(
        report,
        suite_id=SUITE_ID,
        mode=mode,
        preflight=preflight,
        sub_circuit="temporal",
        benchmark_family=TEMPORAL_BENCHMARK_FAMILY,
        proof_class="publication_benchmark",
        claim_profile_targets=[
            "frontier_frontier_claim",
            "full_stack_publication_claim",
        ],
        public_claim_eligible=public_claim_eligible,
        literature_anchor=TEMPORAL_LITERATURE_ANCHOR,
        baseline_snapshot_ref="temporal_gold@synthetic-v1",
        regression_guard={
            "rule": "locked_temporal_gold_snapshot",
            "requires_all_cases_pass": True,
        },
        aggregate_metrics={"temporal_scorecard": scorecard},
        blockers=[] if public_claim_eligible else ["temporal_gold_scorecard_not_met"],
        release_gate_results={
            "checks": dict(scorecard.get("checks") or {}),
            "passes_all": bool(scorecard.get("passes_all")),
        },
        overall_status=suite_status,
        case_details_builder=lambda case: temporal_case_details(
            case,
            include_scenario_metadata=True,
        ),
        extra={
            "temporal_backtest_report": build_temporal_suite_backtest(
                report_id=f"{SUITE_ID}-{mode}",
                evaluations=evaluations,
                suite_id=SUITE_ID,
            ),
            "method_profile": "temporal_causal_dynamics",
            "root_blockers": _root_blockers(report),
        },
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Phase C.5 temporal gold benchmark suite")
    parser.add_argument("--mode", default="smoke")
    parser.add_argument("--json", default=None)
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)

    payload = _build_payload(args.mode, quiet=args.quiet)
    output = json.dumps(payload, indent=2, sort_keys=True)
    if args.json:
        Path(args.json).write_text(output + "\n", encoding="utf-8")
    if not args.quiet:
        print(output)  # noqa: T201 - requested CLI JSON output
    return 0 if payload.get("overall_status") in {"passed", "over_budget", "skipped"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
