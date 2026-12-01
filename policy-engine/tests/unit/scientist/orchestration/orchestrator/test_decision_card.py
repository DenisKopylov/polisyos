from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from polisyos.scientist.orchestration.orchestrator.decision_card import (
    Confidence,
    DecisionCard,
    DiagnosticBadge,
    IssuesSummary,
    KeyMetric,
    Verdict,
    _extract_issues_summary,
    _extract_key_metrics,
)


class TestDecisionCard:
    def test_from_packet_deterministic_core_fields(self) -> None:
        packet = self._create_mock_packet()
        card1 = DecisionCard.from_packet(packet)
        card2 = DecisionCard.from_packet(packet)

        assert card1.source_hash == card2.source_hash
        assert card1.verdict == card2.verdict
        assert card1.confidence == card2.confidence
        assert card1.policy_summary == card2.policy_summary
        assert [m.name for m in card1.key_metrics] == [m.name for m in card2.key_metrics]
        assert [badge.label for badge in card1.diagnostic_badges] == [
            badge.label for badge in card2.diagnostic_badges
        ]

    def test_render_markdown_pure(self) -> None:
        card = DecisionCard(
            run_id="test_001",
            generated_at=datetime(2026, 1, 27, 12, 0, 0, tzinfo=UTC),
            verdict=Verdict.APPROVE,
            confidence=Confidence.HIGH,
            policy_summary="Test policy with 2 interventions",
            intervention_count=2,
            key_metrics=[KeyMetric(name="GDP Change", value=0.02, formatted="+2.00", unit="%")],
            diagnostic_badges=[DiagnosticBadge(label="transport:transportable", kind="ok")],
            issues=IssuesSummary(blocker_count=0, warning_count=1, info_count=0),
            total_duration_ms=1234,
        )

        markdown = card.render_markdown()
        assert "# Decision Card: test_001" in markdown
        assert "✅ **APPROVE**" in markdown
        assert "transport:transportable" in markdown
        assert "GDP Change" in markdown
        assert "**Blockers**: 0" in markdown

    def test_confidence_from_blockers(self) -> None:
        assert Confidence.from_blocker_count(0, 0) == Confidence.HIGH
        assert Confidence.from_blocker_count(0, 5) == Confidence.MEDIUM
        assert Confidence.from_blocker_count(1, 0) == Confidence.LOW
        assert Confidence.from_blocker_count(3, 10) == Confidence.LOW

    def test_extract_key_metrics_handles_missing(self) -> None:
        results = {"gdp_change": 0.015}
        metrics = _extract_key_metrics(results)
        assert len(metrics) == 1
        assert metrics[0].name == "GDP Change"
        assert metrics[0].formatted == "+1.50"

    def test_extract_key_metrics_empty_results(self) -> None:
        assert _extract_key_metrics(None) == []
        assert _extract_key_metrics({}) == []

    def test_extract_issues_summary(self) -> None:
        feedback = {
            "verdict": "NEEDS_REVISION",
            "issues": [
                {"severity": "blocker", "pass_id": "schema"},
                {"severity": "blocker", "pass_id": "schema"},
                {"severity": "warning", "pass_id": "budget"},
                {"severity": "info", "pass_id": "quality"},
            ],
        }
        summary = _extract_issues_summary(feedback)
        assert summary.blocker_count == 2
        assert summary.warning_count == 1
        assert summary.info_count == 1
        assert "schema" in summary.blocked_passes

    def test_to_dict_json_serializable(self) -> None:
        card = DecisionCard(
            run_id="test_002",
            generated_at=datetime.now(UTC),
            verdict=Verdict.REJECT,
            confidence=Confidence.LOW,
            policy_summary="Failed policy",
            issues=IssuesSummary(blocker_count=3, warning_count=0, info_count=0),
        )
        data = card.to_dict()
        serialized = json.dumps(data, default=str)
        assert serialized
        assert "REJECT" in serialized

    def _create_mock_packet(self):
        # Use a fixed generated_at to keep DecisionCard deterministic.
        return SimpleNamespace(
            run_id="mock_run_001",
            generated_at="2026-01-27T00:00:00+00:00",
            policy_ir=None,
            simulation_results={"gdp_change": 0.02, "gini_coefficient": 0.35},
            diagnostics_summary={
                "transport_status": "transportable",
                "legal_executed": False,
                "replay_readiness": "partial",
                "human_review_needed": True,
                "uncertainty_available": False,
            },
            feedback={"verdict": "APPROVE", "issues": []},
            evidence_ref=None,
            run_timeline=None,
            validation_trace=None,
        )


@pytest.mark.parametrize(
    ("counts_and_shares", "visible"),
    [
        ((0, 0, 0.0, 0.0), "**Winners:** 0 groups (0% share) | **Losers:** 0 groups (0% share)"),
        (
            (None, None, None, None),
            "**Winners:** count unavailable (share unavailable) | "
            "**Losers:** count unavailable (share unavailable)",
        ),
        (
            (6, None, 0.12, None),
            "**Winners:** 6 groups (12% share) | **Losers:** count unavailable (share unavailable)",
        ),
    ],
)
def test_distributional_card_preserves_independent_counts_and_shares(
    counts_and_shares: tuple[int | None, int | None, float | None, float | None],
    visible: str,
) -> None:
    keys = ("winners_count", "losers_count", "winners_share", "losers_share")
    supplied = dict(zip(keys, counts_and_shares, strict=True))
    card = DecisionCard.from_packet(
        {
            "run_id": "R_card_distributional",
            "distributional": {
                **supplied,
                "breakdowns": [
                    {
                        "dimension_label": "Example cohort dimension",
                        "primary_metric_unit": "absolute",
                        "cohorts": [
                            {
                                "cohort_label": "Reported cohort",
                                "population_share": 0,
                                "delta": 0,
                                "impact_direction": "neutral",
                            },
                            {"cohort_label": "Unmeasured cohort", "population_share": None},
                            {
                                "cohort_label": "Vulnerable cohort",
                                "delta": -3,
                                "impact_direction": "negative",
                                "is_vulnerable": True,
                            },
                        ],
                    },
                ],
            },
        }
    )

    body = json.loads(json.dumps(card.to_dict()))["distributional"]
    assert {key: body[key] for key in keys} == supplied
    assert body["vulnerable_losers_count"] is None
    markdown = card.render_markdown()
    assert visible in markdown
    assert "Recorded share (denominator unavailable)" in markdown
    assert "| Reported cohort | 0% (count unavailable) | +0.00 | ~ |" in markdown
    assert "| Unmeasured cohort | — | — | — |" in markdown
    assert "External target-population coverage: not established." in markdown


def test_distributional_card_does_not_select_an_unbound_raw_breakdown() -> None:
    card = DecisionCard.from_packet(
        {
            "run_id": "R_card_distributional_denominator",
            "distributional": {
                "breakdowns": [
                    {
                        "dimension_label": "Income quintiles",
                        "denominator_count": 10,
                        "denominator_scope": "selected_modeled_agent_rows",
                        # A packet assertion cannot establish external coverage.
                        "population_coverage_status": "established",
                        "cohorts": [
                            {
                                "cohort_label": "Q1",
                                "member_count": 0,
                                "population_share": 0,
                                "delta": 0,
                                "impact_direction": "neutral",
                            },
                            {
                                "cohort_label": "Q5",
                                "member_count": 10,
                                "population_share": 1,
                                "delta": 1,
                                "impact_direction": "positive",
                            },
                        ],
                    }
                ]
            },
        }
    )

    markdown = card.render_markdown()
    assert "Share of 10 selected modeled rows" not in markdown
    assert "Recorded share (denominator unavailable)" in markdown
    assert "| Q1 | 0% (count unavailable) | +0.00 | ~ |" in markdown
    assert "| Q5 | 100% (count unavailable) | +1.00 | + |" in markdown
    assert "External target-population coverage: not established." in markdown


def test_distributional_card_reconciles_packet_rows_before_projecting_denominator() -> None:
    report_ref = "sha256:" + "a" * 64
    profile_ref = "sha256:" + "b" * 64
    packet = {
        "run_id": "R_card_reconcile_denominator",
        "distributional": {
            "report_ref": report_ref,
            "report_selector_ref": {
                "artifact_id": report_ref,
                "kind": "ir.distributional_report",
                "media_type": "application/json",
                "manifest_profile_sha256": profile_ref,
            },
            "source_simulation_ref": "sha256:" + "c" * 64,
            "winners_count": 1,
            "losers_count": 1,
            "neutral_count": 0,
            "winners_share": 0.5,
            "losers_share": 0.5,
            "neutral_share": 0,
            "vulnerable_losers_count": 1,
            "outcome_basis": {
                "kind": "modeled_cohort_partition",
                "dimension": "income_quintile",
                "metric_id": "income_change_pct",
                "report_artifact_id": report_ref,
                "report_manifest_profile_sha256": profile_ref,
                "source_simulation_ref": "sha256:" + "c" * 64,
                "winners_cohort_ids": ["upper"],
                "losers_cohort_ids": ["lower"],
                "neutral_cohort_ids": [],
                "denominator_count": "10",
                "denominator_scope": "selected_modeled_agent_rows",
                "population_coverage_status": "established",
            },
            "breakdowns": [
                {
                    "dimension": "income_quintile",
                    "dimension_label": "Income groups",
                    "primary_metric": "income_change_pct",
                    "denominator_count": 10,
                    "denominator_scope": "selected_modeled_agent_rows",
                    "population_coverage_status": "established",
                    "cohorts": [
                        {
                            "cohort_id": "lower",
                            "cohort_label": "Lower half",
                            "member_count": 5,
                            "population_share": 0.5,
                            "delta": -1,
                            "is_vulnerable": True,
                        },
                        {
                            "cohort_id": "upper",
                            "cohort_label": "Upper half",
                            "member_count": 5,
                            "population_share": 0.5,
                            "delta": 1,
                            "is_vulnerable": False,
                        },
                    ],
                }
            ],
        },
    }
    card = DecisionCard.from_packet(packet)
    distributional = card.to_dict()["distributional"]
    assert distributional["winners_count"] == 1
    assert distributional["losers_count"] == 1
    assert distributional["neutral_count"] == 0
    assert distributional["neutral_share"] == 0
    assert distributional["outcome_basis"]["denominator_count"] == "10"
    assert distributional["outcome_basis"]["population_coverage_status"] == "not_established"
    assert distributional["breakdowns"][0][1][0]["member_count"] == 5
    assert distributional["breakdowns"][0][1][0]["cohort_id"] == "lower"
    assert distributional["breakdowns"][0][2:] == ("income_quintile", "income_change_pct")
    assert "Share of 10 selected modeled rows" in card.render_markdown()

    malformed = json.loads(json.dumps(packet))
    malformed["distributional"]["breakdowns"][0]["cohorts"][1]["member_count"] = 4
    malformed_card = DecisionCard.from_packet(malformed)
    malformed_summary = malformed_card.to_dict()["distributional"]
    assert malformed_summary["outcome_basis"] is None
    assert malformed_summary["breakdowns"][0][1][0]["member_count"] is None
    assert "denominator unavailable" in malformed_card.render_markdown()

    stale_share = json.loads(json.dumps(packet))
    stale_share["distributional"]["winners_share"] = 0.4
    stale_card = DecisionCard.from_packet(stale_share)
    assert stale_card.to_dict()["distributional"]["outcome_basis"] is None

    stale_source = json.loads(json.dumps(packet))
    stale_source["distributional"]["report_selector_ref"]["artifact_id"] = "sha256:" + "d" * 64
    stale_source_card = DecisionCard.from_packet(stale_source)
    assert stale_source_card.to_dict()["distributional"]["outcome_basis"] is None

    ambiguous = json.loads(json.dumps(packet))
    ambiguous["distributional"]["breakdowns"].append(
        json.loads(json.dumps(ambiguous["distributional"]["breakdowns"][0]))
    )
    ambiguous_card = DecisionCard.from_packet(ambiguous)
    assert ambiguous_card.to_dict()["distributional"]["outcome_basis"] is None

    same_dimension_different_metric = json.loads(json.dumps(packet))
    second_breakdown = json.loads(
        json.dumps(same_dimension_different_metric["distributional"]["breakdowns"][0])
    )
    second_breakdown["primary_metric"] = "employment_change_pct"
    same_dimension_different_metric["distributional"]["breakdowns"].append(second_breakdown)
    duplicate_dimension_card = DecisionCard.from_packet(same_dimension_different_metric)
    assert duplicate_dimension_card.to_dict()["distributional"]["outcome_basis"] is None

    malformed_selector = json.loads(json.dumps(packet))
    malformed_selector["distributional"]["report_selector_ref"]["kind"] = "ir.other_report"
    malformed_selector_card = DecisionCard.from_packet(malformed_selector)
    assert malformed_selector_card.to_dict()["distributional"]["outcome_basis"] is None

    malformed_media_type = json.loads(json.dumps(packet))
    malformed_media_type["distributional"]["report_selector_ref"]["media_type"] = "text/plain"
    malformed_media_card = DecisionCard.from_packet(malformed_media_type)
    assert malformed_media_card.to_dict()["distributional"]["outcome_basis"] is None

    malformed_profile = json.loads(json.dumps(packet))
    malformed_profile["distributional"]["report_selector_ref"]["manifest_profile_sha256"] = (
        "profile"
    )
    malformed_profile_card = DecisionCard.from_packet(malformed_profile)
    assert malformed_profile_card.to_dict()["distributional"]["outcome_basis"] is None

    matching_invalid_refs = json.loads(json.dumps(packet))
    matching_invalid_refs["distributional"]["report_ref"] = "report"
    matching_invalid_refs["distributional"]["report_selector_ref"]["artifact_id"] = "report"
    matching_invalid_refs["distributional"]["outcome_basis"]["report_artifact_id"] = "report"
    matching_invalid_refs["distributional"]["report_selector_ref"]["manifest_profile_sha256"] = (
        "profile"
    )
    matching_invalid_refs["distributional"]["outcome_basis"]["report_manifest_profile_sha256"] = (
        "profile"
    )
    matching_invalid_refs_card = DecisionCard.from_packet(matching_invalid_refs)
    assert matching_invalid_refs_card.to_dict()["distributional"]["outcome_basis"] is None

    unsupported_dimension = json.loads(json.dumps(packet))
    unsupported_dimension["distributional"]["outcome_basis"]["dimension"] = "income_group"
    unsupported_dimension["distributional"]["breakdowns"][0]["dimension"] = "income_group"
    unsupported_dimension_card = DecisionCard.from_packet(unsupported_dimension)
    assert unsupported_dimension_card.to_dict()["distributional"]["outcome_basis"] is None

    missing_source_binding = json.loads(json.dumps(packet))
    del missing_source_binding["distributional"]["outcome_basis"]["source_simulation_ref"]
    missing_source_card = DecisionCard.from_packet(missing_source_binding)
    assert missing_source_card.to_dict()["distributional"]["outcome_basis"] is None

    historical_null_source = json.loads(json.dumps(packet))
    historical_null_source["distributional"]["source_simulation_ref"] = None
    del historical_null_source["distributional"]["outcome_basis"]["source_simulation_ref"]
    historical_null_card = DecisionCard.from_packet(historical_null_source)
    assert historical_null_card.to_dict()["distributional"]["outcome_basis"] is not None

    archived_numeric_strings = json.loads(json.dumps(packet))
    archived_numeric_strings["distributional"].update(
        {
            "winners_count": "1",
            "losers_count": "1",
            "neutral_count": "0",
            "winners_share": "0.5",
            "losers_share": "0.5",
            "neutral_share": "0",
            "vulnerable_losers_count": "1",
        }
    )
    archived_numeric_string_card = DecisionCard.from_packet(archived_numeric_strings)
    archived_summary = archived_numeric_string_card.to_dict()["distributional"]
    assert archived_summary["outcome_basis"] is None
    assert archived_summary["winners_count"] == 1
    assert archived_summary["losers_count"] == 1
    assert archived_summary["winners_share"] == 0.5
    assert archived_summary["losers_share"] == 0.5

    huge_count = json.loads(json.dumps(packet))
    huge_count["distributional"]["breakdowns"][0]["denominator_count"] = 10**400
    huge_count["distributional"]["breakdowns"][0]["cohorts"][0]["member_count"] = 10**400
    huge_card = DecisionCard.from_packet(huge_count)
    assert huge_card.to_dict()["distributional"]["outcome_basis"] is None
    assert huge_card.to_dict()["distributional"]["breakdowns"][0][1][0]["member_count"] is None
