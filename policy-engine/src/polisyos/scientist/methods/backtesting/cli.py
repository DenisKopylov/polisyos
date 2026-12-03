"""Public backtesting cli module API."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from polisyos.scientist.methods.backtesting.orchestrator import BacktestOrchestrator
from polisyos.scientist.methods.backtesting.plan import HistoricalValidationPlan, PredictionSource

if TYPE_CHECKING:
    from argparse import Namespace


def add_backtest_subparser(scientist_sub) -> None:
    """Add backtest subparser helper."""
    parser = scientist_sub.add_parser(
        "backtest",
        help="Run historical validation and generate BacktestReport",
    )
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--config", default=None, help="Path to JSON config with plans[]")
    selection.add_argument(
        "--dated-replay",
        type=Path,
        default=None,
        help="Compare one issued forecast, reconstructed baseline, and observed data revision "
        "using exact CAS refs and separate knowledge cutoffs. Returns JSON.",
    )
    selection.add_argument(
        "--windowed-replay",
        type=Path,
        default=None,
        help="Compare windowed cohort observations from JSON baseline_ref and current_ref, "
        "optionally evaluating forecast_ref. Returns JSON.",
    )
    parser.add_argument("--cas-root", default=".polisyos/cas")
    parser.add_argument("--output", "-o", default=None)
    parser.add_argument("--format", choices=["json", "summary", "markdown"], default="json")
    parser.add_argument("--json", action="store_true", help="Alias for --format json")

    # Inline mode for quick single-scenario runs.
    parser.add_argument("--run-id", default=None, help="Scenario id for inline mode")
    parser.add_argument("--historical-data", default=None, help="Path to historical JSON")
    parser.add_argument("--metric", action="append", default=[], help="Target metric (repeatable)")
    parser.add_argument(
        "--ground-truth",
        action="append",
        default=[],
        help="Ground truth as metric=v1,v2,... (repeatable)",
    )
    parser.add_argument("--intervention-step", type=int, default=None)
    parser.add_argument(
        "--prediction-source", choices=[item.value for item in PredictionSource], default="naive"
    )
    parser.add_argument(
        "--predicted",
        action="append",
        default=[],
        help="Predictions as metric=v1,v2,... for prediction_source=provided",
    )


def run_backtest_command(args) -> tuple[int, str]:
    """Run backtest command."""
    if getattr(args, "dated_replay", None) is not None:
        return _run_dated_replay(args)
    if getattr(args, "windowed_replay", None) is not None:
        return _run_windowed_replay(args)

    from polisyos.scientist.governance.backtest_matrix import verify_backtest_trust_projection

    plans = _load_plans(args)
    orchestrator = BacktestOrchestrator(cas_root=args.cas_root)
    report = orchestrator.run(plans)
    trust = verify_backtest_trust_projection(report)
    payload = report.model_dump(mode="json")
    payload.update(
        trust_eligible=trust.eligible,
        trust_score=trust.score,
        trust_grade=trust.grade,
        trust_score_status=trust.status,
        trust_score_reason=trust.reason,
        degraded=report.degraded or not trust.eligible,
    )
    if not trust.eligible:
        reason = f"backtest_trust_unavailable:{trust.reason}"
        if reason not in payload["degraded_reasons"]:
            payload["degraded_reasons"].append(reason)

    output_format = "json" if bool(getattr(args, "json", False)) else args.format
    if output_format == "summary":
        rendered = _render_summary(payload)
    elif output_format == "markdown":
        rendered = _render_markdown(payload)
    else:
        rendered = json.dumps(payload, indent=2)

    if args.output:
        Path(args.output).write_text(rendered, encoding="utf-8")
        return 0, f"backtest_report={args.output}"
    return 0, rendered


def _run_dated_replay(args: Namespace) -> tuple[int, str]:
    from polisyos.core.artifacts import FileSystemCAS
    from polisyos.scientist.methods.backtesting.dated_replay import (
        DatedReplaySelection,
        run_dated_replay,
    )

    if args.format != "json" and not args.json:
        raise ValueError("--dated-replay requires JSON output")
    selection = DatedReplaySelection.model_validate_json(args.dated_replay.read_bytes())
    payload = run_dated_replay(FileSystemCAS(Path(args.cas_root)), selection)
    return _render_replay_json(args, payload)


def _run_windowed_replay(args: Namespace) -> tuple[int, str]:
    from polisyos.core.artifacts import FileSystemCAS
    from polisyos.scientist.methods.backtesting.windowed_measurement import (
        WindowedRateForecastRef,
        WindowedRateObservationRef,
        compare_windowed_rates,
        evaluate_windowed_rate_forecast,
        read_windowed_rate,
        read_windowed_rate_forecast,
    )

    if args.format != "json" and not args.json:
        raise ValueError("--windowed-replay requires JSON output")
    selection = json.loads(args.windowed_replay.read_text(encoding="utf-8"))
    if (
        not isinstance(selection, dict)
        or not {"baseline_ref", "current_ref"} <= selection.keys()
        or selection.keys() - {"baseline_ref", "current_ref", "forecast_ref"}
    ):
        raise ValueError(
            "Windowed replay requires baseline_ref and current_ref with optional forecast_ref"
        )
    store = FileSystemCAS(Path(args.cas_root))
    baseline_ref = WindowedRateObservationRef.model_validate(selection["baseline_ref"])
    current_ref = WindowedRateObservationRef.model_validate(selection["current_ref"])
    payload = {
        "baseline": read_windowed_rate(store, baseline_ref).model_dump(mode="json"),
        "current": read_windowed_rate(store, current_ref).model_dump(mode="json"),
        "comparison": compare_windowed_rates(store, baseline_ref, current_ref).model_dump(
            mode="json"
        ),
    }
    if "forecast_ref" in selection:
        forecast_ref = WindowedRateForecastRef.model_validate(selection["forecast_ref"])
        forecast = read_windowed_rate_forecast(store, forecast_ref)
        if forecast.baseline_ref != baseline_ref:
            raise ValueError("Windowed replay forecast does not match the selected baseline")
        payload["forecast"] = forecast.model_dump(mode="json")
        payload["evaluation"] = evaluate_windowed_rate_forecast(
            store, forecast_ref, current_ref
        ).model_dump(mode="json")
    return _render_replay_json(args, payload)


def _render_replay_json(args: Namespace, payload: dict[str, Any]) -> tuple[int, str]:
    rendered = json.dumps(payload, indent=2, ensure_ascii=False)
    if args.output:
        Path(args.output).write_text(rendered, encoding="utf-8")
        return 0, f"backtest_report={args.output}"
    return 0, rendered


def _load_plans(args) -> list[HistoricalValidationPlan]:
    if args.config:
        payload = json.loads(Path(args.config).read_text(encoding="utf-8"))
        plans_raw = payload.get("plans", payload)
        if not isinstance(plans_raw, list):
            raise ValueError("Backtest config must be a list or an object with plans[]")
        return [HistoricalValidationPlan.model_validate(item) for item in plans_raw]
    return [_build_inline_plan(args)]


def _build_inline_plan(args) -> HistoricalValidationPlan:
    if not args.run_id:
        raise ValueError("Inline mode requires --run-id")
    if not args.historical_data:
        raise ValueError("Inline mode requires --historical-data")
    if not args.metric:
        raise ValueError("Inline mode requires at least one --metric")
    if not args.ground_truth:
        raise ValueError("Inline mode requires --ground-truth metric=v1,v2,...")

    ground_truth = _parse_series_pairs(args.ground_truth)
    predicted = _parse_series_pairs(args.predicted) if args.predicted else None
    target_metrics = [str(item) for item in args.metric]
    return HistoricalValidationPlan(
        plan_id=str(args.run_id),
        plan_label=str(args.run_id),
        historical_data_path=str(args.historical_data),
        intervention_step=args.intervention_step,
        target_metrics=target_metrics,
        ground_truth_outcomes=ground_truth,
        prediction_source=PredictionSource(args.prediction_source),
        predicted_outcomes=predicted,
    )


def _parse_series_pairs(raw_items: list[str]) -> dict[str, list[float]]:
    parsed: dict[str, list[float]] = {}
    for item in raw_items:
        if "=" not in item:
            raise ValueError(f"Invalid series format {item!r}; expected metric=v1,v2,...")
        metric, values_raw = item.split("=", 1)
        values = []
        for token in values_raw.split(","):
            token = token.strip()
            if not token:
                continue
            values.append(float(token))
        parsed[metric.strip()] = values
    return parsed


def _render_summary(payload: dict[str, Any]) -> str:
    lines = [
        f"report_id={payload.get('report_id')}",
        f"n_scenarios={payload.get('n_scenarios')}",
        f"overall_rmse={payload.get('overall_rmse')}",
        f"overall_mae={payload.get('overall_mae')}",
        f"overall_mape={payload.get('overall_mape')}",
        f"overall_coverage_probability={payload.get('overall_coverage_probability')}",
        f"trust_score={payload.get('trust_score')}",
        f"trust_grade={payload.get('trust_grade')}",
        f"trust_score_status={payload.get('trust_score_status')}",
        f"cas_artifact_id={payload.get('cas_artifact_id')}",
    ]
    return "\n".join(lines)


def _render_markdown(payload: dict[str, Any]) -> str:
    lines = [
        "# Backtest Report",
        "",
        f"- report_id: `{payload.get('report_id')}`",
        f"- scenarios: `{payload.get('n_scenarios')}`",
        f"- RMSE: `{payload.get('overall_rmse')}`",
        f"- MAE: `{payload.get('overall_mae')}`",
        f"- MAPE: `{payload.get('overall_mape')}`",
        f"- coverage: `{payload.get('overall_coverage_probability')}`",
        f"- trust: `{payload.get('trust_score')}` (`{payload.get('trust_grade')}`)",
        f"- trust status: `{payload.get('trust_score_status')}`",
        "",
        "## Scenarios",
    ]
    for scenario in payload.get("scenarios", []):
        lines.extend(
            [
                f"- `{scenario.get('scenario_id')}`: rmse={scenario.get('rmse')}, "
                f"mae={scenario.get('mae')}, mape={scenario.get('mape')}, "
                f"coverage={scenario.get('coverage_probability')}",
            ]
        )
    return "\n".join(lines)


__all__ = ["add_backtest_subparser", "run_backtest_command"]
