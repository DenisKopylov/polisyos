"""Exercise the dated forecast diagnostic through the normal backtest command."""

import json
from argparse import ArgumentParser
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from polisyos.core.artifacts import ArtifactRef, FileSystemCAS, PutOptions, SchemaInfo
from polisyos.scientist.methods.backtesting.cli import (
    add_backtest_subparser,
    run_backtest_command,
)
from polisyos.scientist.methods.backtesting.dated_replay import (
    DatedReplaySelection,
    DatedReplayVintage,
    persist_dated_replay_vintage,
)
from polisyos.scientist.methods.backtesting.native_replay import (
    load_backtest_report_for_consumption,
)


def _quoted_source(
    store: FileSystemCAS,
    revision: str,
    *,
    value: str,
    available_at: datetime | None,
    period_end: date = date(2025, 12, 31),
    interval: tuple[str, str] | None = None,
    primary_ref: ArtifactRef | None = None,
) -> ArtifactRef:
    if primary_ref is None:
        primary_ref = store.put_bytes(
            revision.encode(),
            PutOptions(kind="test.publisher_release", media_type="application/octet-stream"),
            return_selected_profile=True,
        )
    return persist_dated_replay_vintage(
        store,
        DatedReplayVintage(
            role="observation" if interval is None else "issued_forecast",
            source_revision=revision,
            metric="growth",
            population="test national aggregate",
            unit="percent",
            period_end=period_end,
            value=Decimal(value),
            available_at=available_at,
            confidence_interval=(
                None if interval is None else (Decimal(interval[0]), Decimal(interval[1]))
            ),
            confidence_level=None if interval is None else Decimal("0.70"),
            method_revision=None if interval is None else "fixed_method",
            calibration_basis=None if interval is None else "fixed_interval_rule",
        ),
        (primary_ref,),
    )


def _replay(tmp_path: Path, selection: DatedReplaySelection) -> dict:
    config = tmp_path / "dated-replay.json"
    config.write_text(selection.model_dump_json(), encoding="utf-8")
    parser = ArgumentParser(prog="polisyos scientist")
    add_backtest_subparser(parser.add_subparsers(required=True))
    args = parser.parse_args(
        ["backtest", "--dated-replay", str(config), "--cas-root", str(tmp_path / "cas")]
    )
    result, payload = run_backtest_command(args)
    assert result == 0
    return json.loads(payload)


def test_late_release_changes_only_the_new_report_and_holds_unavailable_branches(tmp_path):
    store = FileSystemCAS(tmp_path / "cas")
    issue = datetime(2025, 9, 17, 18, tzinfo=UTC)
    first_release = datetime(2026, 2, 20, 13, 30, tzinfo=UTC)
    next_release = datetime(2026, 3, 13, 12, 30, tzinfo=UTC)
    forecast = _quoted_source(
        store, "issue", value="1.6", available_at=issue, interval=("0.2", "2.1")
    )
    primary_baseline = store.put_bytes(
        b"same baseline source marker",
        PutOptions(kind="test.publisher_release", media_type="application/octet-stream"),
        return_selected_profile=True,
    )
    baseline = _quoted_source(
        store,
        "prior",
        value="2.5",
        available_at=issue,
        period_end=date(2024, 12, 31),
        primary_ref=primary_baseline,
    )
    original = _quoted_source(store, "observed", value="2.2", available_at=first_release)
    corrected = _quoted_source(store, "observed", value="2.0", available_at=next_release)
    selection = DatedReplaySelection(
        case_id="example",
        forecast_cutoff=issue,
        evaluation_cutoff=first_release,
        baseline_ref=baseline,
        forecast_ref=forecast,
        outcome_ref=original,
    )
    earlier = _replay(tmp_path, selection)
    earlier_ref = ArtifactRef.model_validate(earlier["report_ref"])
    earlier_bytes = store.get_bytes(earlier_ref)
    assert earlier["comparison"] == "baseline_lower_error"
    assert earlier["applicability"] == "limited_by_baseline"
    assert earlier["availability_basis"] == "operator_normalized_release_times"
    assert earlier["report"]["trust_eligible"] is False
    early_issued, early_baseline = earlier["report"]["scenarios"]
    assert early_issued["mae"] == pytest.approx(0.6)
    assert early_issued["interval_hit_count"] == 0
    assert early_issued["interval_evaluated_count"] == 1
    assert early_baseline["mae"] == pytest.approx(0.3)
    assert early_baseline["metadata"]["prediction_origin"] == "reconstructed_baseline"

    future = selection.model_copy(update={"outcome_ref": corrected})
    held = _replay(tmp_path, future)
    assert held["availability"]["outcome"] == "not_available_at_cutoff"
    assert held["comparison"] == "comparison_unavailable"
    assert held["report"]["scenarios"] == []
    assert "value" not in held["sources"]["outcome"]

    later = _replay(tmp_path, future.model_copy(update={"evaluation_cutoff": next_release}))
    assert later["report_ref"] != earlier["report_ref"]
    assert later["comparison"] == "issued_forecast_lower_error"
    assert later["applicability"] == "diagnostic_only"
    assert later["report"]["scenarios"][0]["interval_hit_count"] == 1

    unknown_baseline = _quoted_source(
        store,
        "prior",
        value="2.5",
        available_at=None,
        period_end=date(2024, 12, 31),
        primary_ref=primary_baseline,
    )
    limited = _replay(tmp_path, selection.model_copy(update={"baseline_ref": unknown_baseline}))
    assert limited["availability"]["reconstructed_baseline"] == "availability_unestablished"
    assert [row["scenario_id"] for row in limited["report"]["scenarios"]] == ["issued_forecast"]
    assert limited["applicability"] == "not_established"

    historical = load_backtest_report_for_consumption(store, earlier_ref)
    assert historical.scenarios[0].mae == pytest.approx(0.6)
    assert store.get_bytes(earlier_ref) == earlier_bytes
    assert {
        (edge.role, edge.manifest_profile_sha256) for edge in store.get_manifest(earlier_ref).inputs
    } == {
        ("issued_forecast", forecast.manifest_profile_sha256),
        ("reconstructed_baseline", baseline.manifest_profile_sha256),
        ("observed_outcome", original.manifest_profile_sha256),
    }

    # Removing the primary release edge keeps the issued values and date intact.
    detached = store.put_json(
        json.loads(store.get_bytes(forecast)),
        PutOptions(
            kind=DatedReplayVintage.ARTIFACT_KIND,
            media_type=DatedReplayVintage.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=DatedReplayVintage.ARTIFACT_SCHEMA_NAME,
                version=DatedReplayVintage.ARTIFACT_SCHEMA_VERSION,
            ),
        ),
        return_selected_profile=True,
    )
    assert detached.artifact_id == forecast.artifact_id
    assert detached.manifest_profile_sha256 != forecast.manifest_profile_sha256
    with pytest.raises(ValueError, match="dated_replay_primary_sources_required"):
        _replay(tmp_path, selection.model_copy(update={"forecast_ref": detached}))
