from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from polisyos.core.artifacts import ArtifactRef
from polisyos.scientist.evidence.claims.head_index import (
    CLAIM_LEDGER_AUTHORITY_PURPOSE,
    ClaimLedgerCurrentHeadProjection,
    ClaimLedgerOwnerKey,
    ClaimLedgerOwnerKeyDerivationInput,
    derive_claim_ledger_owner_scope_ref,
)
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

_DIAGNOSTIC_BOOLEAN_MISSING = object()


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

    def test_legacy_packet_verdict_remains_candidate_only(self) -> None:
        card = DecisionCard.from_packet(
            SimpleNamespace(
                run_id="legacy_candidate",
                generated_at="2026-12-20T00:00:00+00:00",
                feedback={"verdict": "APPROVE", "issues": []},
                simulation_results={},
                policy_ir=None,
            )
        )

        assert card.verdict is Verdict.REVIEW
        assert card.decision_suitability == "unknown"
        assert card.decision_authority_scope == "legacy_packet_candidate_only"
        assert card.decision_can_authorize_action is False
        assert "legacy_candidate_verdict=APPROVE" in card.decision_warnings
        assert "decision_grade_export=not_established" in card.decision_warnings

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
    ("value", "state"),
    [
        pytest.param(True, "true", id="boolean-true"),
        pytest.param(False, "false", id="boolean-false"),
        pytest.param(" TRUE ", "true", id="string-true"),
        pytest.param("false", "false", id="string-false"),
        pytest.param(None, "unknown", id="null"),
        pytest.param(0, "unknown", id="integer-is-not-a-boolean"),
        pytest.param("partial", "unknown", id="partial-is-not-a-boolean"),
        pytest.param("not_established", "unknown", id="not-established-is-not-a-boolean"),
        pytest.param("not_required", "unknown", id="status-text-is-not-a-boolean"),
        pytest.param(_DIAGNOSTIC_BOOLEAN_MISSING, "unknown", id="missing"),
    ],
)
@pytest.mark.parametrize(
    (
        "field",
        "badge_prefix",
        "true_label",
        "false_label",
        "unknown_label",
        "true_kind",
        "false_kind",
    ),
    [
        (
            "legal_executed",
            "legal:",
            "legal:checked",
            "legal:not_run",
            "legal:unknown",
            "ok",
            "warn",
        ),
        (
            "human_review_needed",
            "human-review:",
            "human-review:required",
            "human-review:not_required",
            "human-review:unknown",
            "warn",
            "ok",
        ),
        (
            "uncertainty_available",
            "uncertainty:",
            "uncertainty:available",
            "uncertainty:not_available",
            "uncertainty:unknown",
            "ok",
            "warn",
        ),
    ],
)
def test_diagnostic_boolean_badges_preserve_known_values_and_limit_unknowns(
    value: object,
    state: str,
    field: str,
    badge_prefix: str,
    true_label: str,
    false_label: str,
    unknown_label: str,
    true_kind: str,
    false_kind: str,
) -> None:
    summary: dict[str, object] = {}
    if value is not _DIAGNOSTIC_BOOLEAN_MISSING:
        summary[field] = value

    card = DecisionCard.from_packet(
        {"run_id": "R_diagnostic_boolean", "diagnostics_summary": summary}
    )

    expected_label = {
        "true": true_label,
        "false": false_label,
        "unknown": unknown_label,
    }[state]
    expected_kind = {"true": true_kind, "false": false_kind, "unknown": "warn"}[state]
    badge = next(item for item in card.diagnostic_badges if item.label.startswith(badge_prefix))
    assert badge == DiagnosticBadge(label=expected_label, kind=expected_kind)


def test_packet_diagnostic_badges_keep_all_mixed_badges_in_rendered_text() -> None:
    supplied = [
        {"label": "signal:transport", "kind": "ok"},
        {"label": "signal:legal", "kind": "warn"},
        {"label": "signal:replay", "kind": "fail"},
        {"label": "signal:review", "kind": "info"},
        {"label": "signal:uncertainty", "kind": "ok"},
        {"label": "signal:provenance", "kind": "warn"},
        {"label": "signal:closeout", "kind": "fail"},
    ]
    card = DecisionCard.from_packet(
        {"run_id": "R_all_diagnostic_badges", "diagnostic_badges": supplied}
    )

    expected = [DiagnosticBadge(label=item["label"], kind=item["kind"]) for item in supplied]
    assert card.diagnostic_badges == expected
    rendered = card.render_markdown()
    assert " | ".join(f"`{badge.kind}` {badge.label}" for badge in expected) in rendered


@pytest.mark.parametrize(
    "producer_fields",
    [
        pytest.param(
            {"policy_answer": {"needs_expert_review": True}},
            id="policy-answer-without-summary",
        ),
        pytest.param(
            {"legal_verification": {"needs_expert_review": " TRUE "}},
            id="legal-verification-without-summary",
        ),
        pytest.param(
            {
                "diagnostics_summary": {
                    "requires_expert_review": True,
                    "human_review_needed": False,
                }
            },
            id="diagnostics-summary",
        ),
    ],
)
def test_expert_review_from_any_producer_survives_card_projection(
    producer_fields: dict[str, object],
) -> None:
    card = DecisionCard.from_packet({"run_id": "R_expert_review", **producer_fields})
    labels = [badge.label for badge in card.diagnostic_badges]

    assert "human-review:required" in labels
    assert "expert-review:required" in labels
    assert "human-review:not_required" not in labels
    assert "expert-review:not_required" not in labels


def test_human_review_does_not_infer_expert_review() -> None:
    card = DecisionCard.from_packet(
        {
            "run_id": "R_human_review_only",
            "policy_answer": {"needs_expert_review": False},
            "legal_verification": {"needs_expert_review": False},
            "diagnostics_summary": {
                "requires_expert_review": False,
                "human_review_needed": True,
            },
        }
    )
    labels = [badge.label for badge in card.diagnostic_badges]

    assert "human-review:required" in labels
    assert "expert-review:required" not in labels


def test_explicit_review_badges_cannot_suppress_positive_expert_review() -> None:
    card = DecisionCard.from_packet(
        {
            "run_id": "R_explicit_review_conflict",
            "policy_answer": {"needs_expert_review": True},
            "diagnostic_badges": [
                {"label": "custom:keep", "kind": "info"},
                {"label": "human-review:not_required", "kind": "ok"},
                {"label": "human-review:unknown", "kind": "info"},
                {"label": "human-review:required", "kind": "warn"},
                {"label": "expert-review:not_required", "kind": "ok"},
                {"label": "expert-review:unknown", "kind": "info"},
            ],
        }
    )

    assert card.diagnostic_badges == [
        DiagnosticBadge(label="custom:keep", kind="info"),
        DiagnosticBadge(label="human-review:required", kind="warn"),
        DiagnosticBadge(label="expert-review:required", kind="warn"),
    ]


def test_explicit_expert_warning_survives_negative_fields_and_requires_human_review() -> None:
    card = DecisionCard.from_packet(
        {
            "run_id": "R_explicit_warning",
            "policy_answer": {"needs_expert_review": False},
            "legal_verification": {"needs_expert_review": False},
            "diagnostics_summary": {
                "human_review_needed": False,
                "requires_expert_review": False,
            },
            "diagnostic_badges": [
                {"label": "custom:keep", "kind": "info"},
                {"label": "expert-review:required", "kind": "warn"},
                {"label": "expert-review:not_required", "kind": "ok"},
                {"label": "human-review:not_required", "kind": "ok"},
            ],
        }
    )
    assert card.diagnostic_badges == [
        DiagnosticBadge(label="custom:keep", kind="info"),
        DiagnosticBadge(label="expert-review:required", kind="warn"),
        DiagnosticBadge(label="human-review:required", kind="warn"),
    ]


def test_malformed_review_fields_do_not_promote_explicit_unknowns() -> None:
    card = DecisionCard.from_packet(
        {
            "run_id": "R_malformed_review_signals",
            "policy_answer": {"needs_expert_review": "not_required"},
            "legal_verification": {"needs_expert_review": 1},
            "diagnostics_summary": {
                "requires_expert_review": "partial",
                "human_review_needed": "not_required",
            },
            "diagnostic_badges": [
                {"label": "human-review:unknown", "kind": "info"},
                {"label": "expert-review:unknown", "kind": "warn"},
            ],
        }
    )

    assert card.diagnostic_badges == [
        DiagnosticBadge(label="human-review:unknown", kind="info"),
        DiagnosticBadge(label="expert-review:unknown", kind="warn"),
    ]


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


def _decision_grade_card_export(
    *,
    status: str | None = "valid",
    generation: int | None = 4,
    head_content_hash: str | None = "sha256:" + "a" * 64,
    audience: str = "reviewer",
    extra_payload: dict | None = None,
):
    current_head = _decision_grade_head().model_dump(mode="json")
    if generation is None:
        current_head.pop("head_generation")
    else:
        current_head["head_generation"] = generation
    if head_content_hash is None:
        current_head.pop("head_content_hash")
    else:
        current_head["head_content_hash"] = head_content_hash
    payload = {
        "run_id": "run_decision_grade_card",
        "audience": audience,
        "generated_at": "2026-12-16T00:00:00+00:00",
        "summary": "A governed policy summary.",
        "continuous_governance": ({"status": status} if status is not None else {}),
        "blocked_claim_summary": {"blocked_count": 0},
        "claim_ledger_summary": {
            "claim_count": 1,
            "publishability_counts": {
                "publishable": 1,
                "blocked": 0,
                "review_required": 0,
                "internal_only": 0,
                "draft": 0,
            },
            "blocked_claim_ids": [],
            "review_required_claim_ids": [],
            "publication_ready": True,
            "claim_currentness": "current",
            "claim_bridge_pending": False,
        },
        "trust_provenance": {
            "claims_ref": {"artifact_id": "sha256:" + "b" * 64},
            "research_dag_ref": {"artifact_id": "sha256:" + "c" * 64},
            "claim_count": 1,
            "blocked_claim_count": 0,
            "research_step_count": 0,
            "research_dag_status": "available",
            "continuous_governance_status": status,
        },
        "claim_current_head": current_head,
    }
    if extra_payload:
        payload.update(extra_payload)
    return SimpleNamespace(
        run_id="run_decision_grade_card",
        audience=audience,
        payload=payload,
    )


def test_decision_grade_card_shows_current_status_and_version() -> None:
    card = DecisionCard.from_decision_grade_export(_decision_grade_card_export())

    assert card.verdict is Verdict.APPROVE
    assert card.confidence is Confidence.HIGH
    assert card.decision_status == "valid"
    assert card.decision_status_source == "payload.continuous_governance.status"
    assert card.decision_version == f"generation=4 sha256:{'a' * 64}"
    assert (
        card.decision_version_source
        == "payload.claim_current_head.head_generation+head_content_hash"
    )
    assert card.decision_audience == "reviewer"
    assert card.decision_suitability == "admissible"
    assert card.decision_freshness == "current"
    assert card.decision_can_authorize_action is False
    assert card.decision_authority_scope == "internal_export_assessment_only"
    serialized = json.loads(json.dumps(card.to_dict()))
    assert serialized["decision_status"] == "valid"
    assert serialized["decision_version"] == card.decision_version
    assert serialized["decision_can_authorize_action"] is False
    markdown = card.render_markdown()
    assert "| Status | valid |" in markdown
    assert "| Audience | reviewer |" in markdown
    assert "does not grant institutional authority" in markdown


@pytest.mark.parametrize(
    ("status", "suitability", "freshness", "confidence"),
    [
        ("withdrawn", "blocked", "withdrawn", Confidence.HIGH),
        ("revoked", "blocked", "revoked", Confidence.HIGH),
        ("warning", "limited", "warning", Confidence.MEDIUM),
        ("superseded", "blocked", "superseded", Confidence.HIGH),
        ("reissued", "blocked", "reissued", Confidence.HIGH),
        ("stale", "limited", "stale", Confidence.MEDIUM),
        ("review_required", "limited", "review_required", Confidence.MEDIUM),
    ],
)
def test_decision_grade_card_composes_status_with_zero_blockers(
    status: str,
    suitability: str,
    freshness: str,
    confidence: Confidence,
) -> None:
    card = DecisionCard.from_decision_grade_export(_decision_grade_card_export(status=status))

    assert card.trust_provenance is not None
    assert card.issues.blocker_count == 0
    assert card.verdict is Verdict.REVIEW
    assert card.confidence is confidence
    assert card.decision_status == status
    assert card.decision_suitability == suitability
    assert card.decision_freshness == freshness
    assert card.decision_next_step
    assert status in card.render_markdown()
    assert card.to_dict()["decision_status"] == status


@pytest.mark.parametrize(
    ("summary", "expected_issue"),
    [
        ({}, "not_established"),
        (
            {
                "claim_count": 1,
                "publishability_counts": {
                    "publishable": 0,
                    "blocked": 0,
                    "review_required": 0,
                    "internal_only": 0,
                    "draft": 1,
                },
                "blocked_claim_ids": [],
                "review_required_claim_ids": [],
                "publication_ready": True,
                "claim_currentness": "current",
                "claim_bridge_pending": False,
            },
            "mismatch",
        ),
        (
            {
                "claim_count": 1,
                "publishability_counts": {
                    "publishable": 0,
                    "blocked": 0,
                    "review_required": 0,
                    "internal_only": 1,
                    "draft": 0,
                },
                "blocked_claim_ids": [],
                "review_required_claim_ids": [],
                "publication_ready": False,
                "claim_currentness": "current",
                "claim_bridge_pending": False,
            },
            "not_ready",
        ),
    ],
    ids=["missing", "false-declaration", "internal-only"],
)
def test_decision_grade_card_requires_reconciled_publication_readiness(
    summary: dict[str, object],
    expected_issue: str,
) -> None:
    card = DecisionCard.from_decision_grade_export(
        _decision_grade_card_export(extra_payload={"claim_ledger_summary": summary})
    )

    assert card.verdict is Verdict.REVIEW
    assert card.decision_suitability == "limited"
    assert any(
        f"claim_ledger_summary.publication_ready={expected_issue}" in warning
        for warning in card.decision_warnings
    )


@pytest.mark.parametrize("status", ["draft", "internal_only"])
def test_nonpublishable_claim_status_limits_the_card_without_blocker_count(
    status: str,
) -> None:
    card = DecisionCard.from_decision_grade_export(
        _decision_grade_card_export(
            extra_payload={"claim_ledger_export": {"claims": [{"publishability": status}]}}
        )
    )

    assert card.issues.blocker_count == 0
    assert card.verdict is Verdict.REVIEW
    assert card.decision_suitability == "limited"
    assert any(status in warning for warning in card.decision_warnings)


def test_unrecognized_validity_status_preserves_its_exact_source_value() -> None:
    raw_status = " valid "
    card = DecisionCard.from_decision_grade_export(_decision_grade_card_export(status=raw_status))
    raw_warning = 'payload.continuous_governance.status.raw=" valid "'

    assert card.decision_status == "unknown"
    assert card.decision_status_source == "payload.continuous_governance.status"
    assert card.verdict is Verdict.REVIEW
    assert raw_warning in card.decision_warnings
    assert raw_warning in card.to_dict()["decision_warnings"]
    assert raw_warning in card.render_markdown()


def test_malformed_claim_currentness_is_not_established_without_raising() -> None:
    export = _decision_grade_card_export()
    export.payload["claim_ledger_summary"]["claim_currentness"] = []

    card = DecisionCard.from_decision_grade_export(export)

    assert card.verdict is Verdict.REVIEW
    assert card.decision_suitability == "limited"
    assert "claim_ledger_summary.publication_ready=not_established" in card.decision_warnings


@pytest.mark.parametrize("status", ["warn", "warning", "partial", "near_binding", "contested"])
def test_decision_grade_card_preserves_soft_status_with_zero_blockers(status: str) -> None:
    card = DecisionCard.from_decision_grade_export(
        _decision_grade_card_export(
            extra_payload={"claim_ledger_export": {"claims": [{"support_status": status}]}}
        )
    )

    assert card.issues.blocker_count == 0
    assert card.verdict is Verdict.REVIEW
    assert card.confidence is Confidence.MEDIUM
    assert card.decision_suitability == "limited"
    assert any(status in warning for warning in card.decision_warnings)
    assert status in card.render_markdown()


def test_live_assessment_digest_binds_limitations_despite_unchanged_source_identity() -> None:
    """Removing the only contested reason changes the consumer's display binding."""
    card = DecisionCard.from_decision_grade_export(
        _decision_grade_card_export(
            extra_payload={"claim_ledger_export": {"claims": [{"support_status": "contested"}]}}
        )
    )
    assert len(card.decision_warnings) == 1
    removed = replace(card, decision_warnings=())
    substituted = replace(card, decision_warnings=("reviewed",))
    promoted = replace(
        removed,
        verdict=Verdict.APPROVE,
        decision_suitability="admissible",
        issues=replace(card.issues, warning_count=0),
    )
    bodies = [
        json.loads(json.dumps(item.to_dict())) for item in (card, removed, substituted, promoted)
    ]
    assert {body["source_hash"] for body in bodies} == {card.source_hash}
    assert len({body["decision_assessment_sha256"] for body in bodies}) == 4
    assert "decision_assessment_sha256" not in DecisionCard(run_id=card.run_id).to_dict()


def test_decision_grade_card_fails_closed_for_missing_status_or_version() -> None:
    missing_status = DecisionCard.from_decision_grade_export(
        _decision_grade_card_export(status=None)
    )
    missing_version = DecisionCard.from_decision_grade_export(
        _decision_grade_card_export(generation=None, head_content_hash=None)
    )

    assert missing_status.decision_status == "unknown"
    assert missing_status.decision_suitability == "unknown"
    assert missing_status.verdict is Verdict.REVIEW
    assert missing_version.decision_status == "valid"
    assert missing_version.decision_version is None
    assert missing_version.decision_suitability == "unknown"
    assert missing_version.verdict is Verdict.REVIEW
    assert "| Status | unknown |" in missing_status.render_markdown()
    assert "| Version | unknown |" in missing_version.render_markdown()


def test_decision_grade_card_requires_matching_payload_identity() -> None:
    mismatched_run = _decision_grade_card_export()
    mismatched_run.payload["run_id"] = "another-run"
    mismatched_audience = _decision_grade_card_export()
    mismatched_audience.payload["audience"] = "public"

    run_card = DecisionCard.from_decision_grade_export(mismatched_run)
    audience_card = DecisionCard.from_decision_grade_export(mismatched_audience)

    assert run_card.verdict is Verdict.REVIEW
    assert run_card.decision_status == "unknown"
    assert run_card.decision_version is None
    assert run_card.decision_audience == "reviewer"
    assert audience_card.verdict is Verdict.REVIEW
    assert audience_card.decision_status == "unknown"
    assert audience_card.decision_version is None
    assert audience_card.decision_audience == "unknown"


def test_decision_grade_card_review_summary_limits_approval() -> None:
    card = DecisionCard.from_decision_grade_export(
        _decision_grade_card_export(
            extra_payload={
                "claim_ledger_summary": {
                    "publishability_counts": {"review_required": 1, "blocked": 0},
                    "review_required_claim_ids": ["claim-1"],
                }
            }
        )
    )

    assert card.verdict is Verdict.REVIEW
    assert card.decision_suitability == "limited"
    assert any("review_required" in warning for warning in card.decision_warnings)


def test_visible_limitations_only_narrow_the_card_and_bind_its_identity() -> None:
    export = _decision_grade_card_export()
    original = DecisionCard.from_decision_grade_export(export)
    limited = DecisionCard.from_decision_grade_export(
        export, additional_warnings=("source under review", "partial coverage")
    )
    reordered = DecisionCard.from_decision_grade_export(
        export, additional_warnings=("partial coverage", "source under review", "partial coverage")
    )
    assert limited == reordered
    assert limited.decision_version == original.decision_version
    assert limited.source_hash != original.source_hash
    assert limited.verdict is Verdict.REVIEW
    assert limited.decision_suitability == "limited"
    assert original.verdict is Verdict.APPROVE
    assert DecisionCard.from_decision_grade_export(export) == original


def test_decision_grade_card_identity_changes_with_status_and_head_version() -> None:
    original = DecisionCard.from_decision_grade_export(_decision_grade_card_export())
    status_changed = DecisionCard.from_decision_grade_export(
        _decision_grade_card_export(status="withdrawn")
    )
    version_changed = DecisionCard.from_decision_grade_export(
        _decision_grade_card_export(
            generation=5,
            head_content_hash="sha256:" + "d" * 64,
        )
    )

    assert original.source_hash != status_changed.source_hash
    assert original.source_hash != version_changed.source_hash
    assert original.decision_version != version_changed.decision_version


def _decision_grade_hash(char: str) -> str:
    return "sha256:" + char * 64


def _decision_grade_ref(char: str, *, kind: str) -> ArtifactRef:
    return ArtifactRef(
        artifact_id=_decision_grade_hash(char),
        kind=kind,
        media_type="application/octet-stream",
    )


def _decision_grade_head() -> ClaimLedgerCurrentHeadProjection:
    derivation = ClaimLedgerOwnerKeyDerivationInput(
        base_claims_ref=_decision_grade_ref("1", kind="scientist.claim_ledger"),
        base_claims_content_hash=_decision_grade_hash("1"),
        requested_authority_purpose=CLAIM_LEDGER_AUTHORITY_PURPOSE,
    )
    owner_key = ClaimLedgerOwnerKey(
        scope_ref=derive_claim_ledger_owner_scope_ref(derivation),
        claim_owner_ref="decision-grade-card-owner",
        authority_purpose=CLAIM_LEDGER_AUTHORITY_PURPOSE,
        derivation_input=derivation,
    )
    return ClaimLedgerCurrentHeadProjection(
        run_id="run_decision_grade_card",
        owner_key=owner_key,
        root_identity=_decision_grade_hash("2"),
        root_receipt_ref=_decision_grade_ref("2", kind="scientist.claims.ledger_root"),
        root_receipt_content_hash=_decision_grade_hash("2"),
        head_ref=_decision_grade_ref("3", kind="scientist.claims.ledger_head"),
        head_content_hash=_decision_grade_hash("a"),
        head_generation=4,
        ledger_artifact_ref=_decision_grade_ref("4", kind="scientist.claim_ledger_v2"),
        ledger_raw_cas_hash=_decision_grade_hash("4"),
        issuance_verifier_receipt_ref=_decision_grade_ref(
            "5", kind="scientist.claims.ledger_root_verification"
        ),
        issuance_verifier_receipt_content_hash=_decision_grade_hash("5"),
        claim_currentness="current",
        claim_bridge_pending=False,
        completed_batch_denominator_established=True,
    )
