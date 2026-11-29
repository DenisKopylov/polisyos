from __future__ import annotations

from polisyos.scientist.orchestration.orchestrator.decision_card import (
    Confidence,
    DecisionCard,
    IssuesSummary,
    KeyMetric,
    Verdict,
)


def test_render_markdown_includes_ci_table_and_summary() -> None:
    card = DecisionCard(
        run_id="R_card_ci",
        verdict=Verdict.APPROVE,
        confidence=Confidence.HIGH,
        policy_summary="Policy summary",
        key_metrics=[
            KeyMetric(
                name="GDP Growth",
                value=2.5,
                formatted="+2.50",
                unit="%",
                ci_lower=2.1,
                ci_upper=2.9,
                ci_level=0.95,
            )
        ],
        issues=IssuesSummary(blocker_count=0, warning_count=1),
        total_duration_ms=120,
    )

    md = card.render_markdown()

    assert "| Metric | Value | Interval |" in md
    assert "95%" in md
    assert "[+2.10, +2.90]" in md
    assert "## Uncertainty Summary" in md
    assert "relative width" in md


def test_render_markdown_clips_uncertainty_bar() -> None:
    card = DecisionCard(
        run_id="R_card_clip",
        key_metrics=[
            KeyMetric(
                name="Volatile Metric",
                value=0.1,
                formatted="+0.10",
                ci_lower=-0.9,
                ci_upper=1.1,
                ci_level=0.95,
            )
        ],
    )

    md = card.render_markdown()
    assert "`████████████████████`" in md


def test_from_packet_prefers_sourced_interval_and_keeps_unknown_and_incomplete_distinct() -> None:
    envelope_ref = {
        "artifact_id": "sha256:" + "a" * 64,
        "manifest_profile_sha256": "sha256:" + "b" * 64,
    }
    card = DecisionCard.from_packet(
        {
            "run_id": "R_card_qualified",
            "confidence": 0.73,
            "simulation_results": {
                "gdp_change": 0.025,
                "unemployment_change": 0.01,
                "inflation_change": 0.02,
            },
            "uncertainty": {
                "intervals_by_metric": {
                    "gdp_change": {
                        "lower": 0.021,
                        "upper": 0.031,
                        "point": 0.025,
                        "confidence_level": 0.8,
                        "interval_semantics": "confidence_interval",
                        "propagation_method": "delta_method",
                        "inference_method": "bootstrap",
                        "source": "causal",
                        "envelope_ref": envelope_ref,
                    },
                    "unemployment_change": {
                        "lower": -0.01,
                        "upper": 0.02,
                        "point": 0.01,
                        "confidence_level": None,
                        "interval_semantics": "confidence_interval",
                    },
                },
            },
            "uncertainty_bounds": {
                "gdp_change_lower": 0.030,
                "gdp_change_upper": 0.010,
                "gdp_change_ci_level": 0.95,
                "unemployment_change_lower": -0.01,
                "unemployment_change_upper": 0.02,
                "unemployment_change_ci_level": 0.95,
                "inflation_change_lower": -0.02,
                "inflation_change_ci_level": 0.95,
            },
        }
    )

    md = card.render_markdown()
    assert "[+2.10, +3.10]" in md
    assert "80% confidence interval" in md
    assert "causal" in md
    assert "delta method" in md
    assert "bootstrap" in md
    assert "[-1.00, +2.00]" in md and "level unavailable" in md
    assert "| Inflation Change | +2.00 % | — |" in md
    assert "95%" not in md and "73%" not in md
    assert "±" not in md
    assert card.to_dict()["key_metrics"][0]["interval_envelope_ref"] == envelope_ref
