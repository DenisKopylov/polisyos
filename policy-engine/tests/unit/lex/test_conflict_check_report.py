from __future__ import annotations

from polisyos.lex.normpack.conflict_check import (
    build_policy_conflict_check_report,
    normalize_policy_conflict_check_report,
)


def test_conflict_check_passes_when_no_constraints_are_violated() -> None:
    report = build_policy_conflict_check_report(
        policy_claims=[
            {
                "claim_id": "rec_1",
                "action": "targeted_credit_support",
                "eligibility_tags": ["registered_msme", "active_tax_record"],
                "budget_usd": 750_000,
            }
        ],
        corpus_constraints=[
            {
                "constraint_id": "budget_cap_1",
                "constraint_type": "budget_rule",
                "norm_ref": "norm.ua.budget_cap",
                "max_budget_usd": 1_000_000,
            }
        ],
    )

    assert report["status"] == "pass"
    assert report["conflicts"] == []
    assert report["blocking_conflict_count"] == 0


def test_conflict_check_blocks_direct_prohibition_conflict() -> None:
    report = build_policy_conflict_check_report(
        policy_claims=[
            {
                "claim_id": "rec_direct",
                "text": "Launch an uncapped credit subsidy immediately.",
                "action": "uncapped_credit_subsidy",
            }
        ],
        corpus_constraints=[
            {
                "constraint_id": "no_uncapped_subsidy",
                "constraint_type": "direct_prohibition",
                "norm_ref": "norm.ua.subsidy_prohibition",
                "prohibited_actions": ["uncapped_credit_subsidy"],
                "severity": "critical",
            }
        ],
    )

    conflict = report["conflicts"][0]
    assert report["status"] == "fail"
    assert conflict["code"] == "direct_prohibition_conflict"
    assert conflict["severity"] == "critical"
    assert conflict["claim_text"] == "Launch an uncapped credit subsidy immediately."
    assert conflict["next_action"]


def test_direct_prohibition_uses_both_rule_lists_and_all_explicit_actions() -> None:
    rule = {
        "constraint_id": "subsidy_rule",
        "constraint_type": "direct_prohibition",
        "prohibited_actions": ["grant"],
        "blocked_actions": ["subsidy", "GRANT"],
        "norm_ref": "law:cap",
    }
    claim = {
        "claim_id": "action",
        "action": "review",
        "policy_action": ["grant", "GRANT"],
        "intervention_id": "Subsidy",
    }
    report = build_policy_conflict_check_report(policy_claims=[claim], corpus_constraints=[rule])
    assert report["status"] == "fail"
    (finding,) = report["conflicts"]
    assert finding["matched_actions"] == ["grant", "Subsidy"]
    assert finding["norm_refs"] == ["law:cap"]
    assert finding["blocking"]

    # The same terms in a limitation or a different identifier do not propose the action.
    limited = {
        "action": "review",
        "intervention_id": "subsidy_audit",
        "text": "No grant or subsidy",
    }
    for claims, rules in [([limited], [rule]), ([claim], [])]:
        clean = build_policy_conflict_check_report(policy_claims=claims, corpus_constraints=rules)
        assert clean["conflicts"] == []


def test_reading_a_conflict_twice_preserves_exact_counts_and_distinct_origins() -> None:
    block = {
        "constraint_type": "direct_prohibition",
        "constraint_id": "exception",
        "blocked_actions": ["grant"],
        "norm_ref": "local-rule",
    }
    second = {**block, "norm_ref": "national-rule"}
    report = build_policy_conflict_check_report(
        policy_claims=[{"claim_id": "plan", "action": "grant"}],
        corpus_constraints=[block, second, dict(reversed(block.items()))],
    )
    assert report["blocking_conflict_count"] == 2
    assert len({item["conflict_id"] for item in report["conflicts"]}) == 2
    assert [item["norm_refs"] for item in report["conflicts"]] == [
        ["local-rule"],
        ["national-rule"],
    ]
    assert (
        normalize_policy_conflict_check_report(normalize_policy_conflict_check_report(report))
        == report
    )


def test_conflict_check_flattens_active_norm_constraints() -> None:
    report = build_policy_conflict_check_report(
        policy_claims=[
            {
                "claim_id": "rec_direct",
                "text": "Launch an uncapped credit subsidy immediately.",
                "action": "uncapped_credit_subsidy",
                "norm_refs": ["norm.ua.active_subsidy_rules"],
            }
        ],
        corpus_constraints=[
            {
                "norm_id": "norm.ua.active_subsidy_rules",
                "fact_class": "subsidy_control_rule",
                "jurisdiction": "UA",
                "constraints": [
                    {
                        "constraint_id": "no_uncapped_subsidy",
                        "constraint_type": "direct_prohibition",
                        "prohibited_actions": ["uncapped_credit_subsidy"],
                        "severity": "critical",
                    }
                ],
            }
        ],
    )

    conflict = report["conflicts"][0]
    assert report["status"] == "fail"
    assert conflict["constraint_id"] == "no_uncapped_subsidy"
    assert conflict["norm_refs"] == ["norm.ua.active_subsidy_rules"]


def test_conflict_check_blocks_eligibility_mismatch() -> None:
    report = build_policy_conflict_check_report(
        policy_claims=[
            {
                "claim_id": "rec_eligibility",
                "action": "targeted_credit_support",
                "eligibility_tags": ["all_businesses"],
            }
        ],
        corpus_constraints=[
            {
                "constraint_id": "msme_only",
                "constraint_type": "eligibility_constraint",
                "norm_ref": "norm.ua.credit_eligibility",
                "allowed_eligibility_tags": ["registered_msme", "active_tax_record"],
                "severity": "high",
            }
        ],
    )

    issue_codes = {conflict["code"] for conflict in report["conflicts"]}
    assert report["status"] == "fail"
    assert "eligibility_mismatch" in issue_codes


def test_conflict_check_blocks_budget_rule_mismatch() -> None:
    report = build_policy_conflict_check_report(
        policy_claims=[
            {
                "claim_id": "rec_budget",
                "action": "targeted_credit_support",
                "budget_usd": 3_000_000,
            }
        ],
        corpus_constraints=[
            {
                "constraint_id": "budget_cap_1",
                "constraint_type": "budget_rule",
                "norm_ref": "norm.ua.budget_cap",
                "max_budget_usd": 1_000_000,
                "severity": "high",
            }
        ],
    )

    issue_codes = {conflict["code"] for conflict in report["conflicts"]}
    assert report["status"] == "fail"
    assert "budget_rule_mismatch" in issue_codes


def _aggregate_budget_claim(
    claim_id: str, value: int, *, resource: str | None = None
) -> dict[str, object]:
    return {
        "claim_id": claim_id,
        "budget_usd": value,
        "budget_unit_id": "usd",
        "budget_resource_ref": resource or claim_id,
        "norm_refs": [f"norm:{claim_id}"],
    }


def _aggregate_budget_constraint() -> dict[str, object]:
    return {
        "constraint_id": "whole_policy_cap",
        "constraint_type": "budget_rule",
        "aggregate_scope": "whole_policy",
        "unit_id": "usd",
        "max_budget_usd": 100,
        "severity": "high",
        "norm_refs": ["norm:whole_policy_cap"],
    }


def test_aggregate_budget_finds_three_way_conflict_with_minimal_witness() -> None:
    claims = [
        _aggregate_budget_claim("payout_a", 40),
        _aggregate_budget_claim("payout_b", 40),
        _aggregate_budget_claim("payout_c", 40),
    ]
    report = build_policy_conflict_check_report(
        policy_claims=claims,
        corpus_constraints=[_aggregate_budget_constraint()],
    )

    [conflict] = [
        item for item in report["conflicts"] if item["code"] == "aggregate_budget_rule_mismatch"
    ]
    assert report["status"] == "fail"
    assert conflict["aggregate_total"] == 120
    assert conflict["max_budget"] == 100
    assert conflict["unit_id"] == "usd"
    assert conflict["witness_claim_ids"] == ["payout_a", "payout_b", "payout_c"]
    assert conflict["witness_norm_refs"] == [
        "norm:payout_a",
        "norm:payout_b",
        "norm:payout_c",
        "norm:whole_policy_cap",
    ]
    assert conflict["witness_resources"] == [
        {
            "resource_ref": "payout_a",
            "claim_id": "payout_a",
            "amount": 40.0,
            "unit_id": "usd",
        },
        {
            "resource_ref": "payout_b",
            "claim_id": "payout_b",
            "amount": 40.0,
            "unit_id": "usd",
        },
        {
            "resource_ref": "payout_c",
            "claim_id": "payout_c",
            "amount": 40.0,
            "unit_id": "usd",
        },
    ]
    assert conflict["witness_total"] == 120

    # Pairwise checks all pass; changing only one payment brings the set under cap.
    for first, second in ((0, 1), (0, 2), (1, 2)):
        pair = build_policy_conflict_check_report(
            policy_claims=[claims[first], claims[second]],
            corpus_constraints=[_aggregate_budget_constraint()],
        )
        assert not any(
            item["code"] == "aggregate_budget_rule_mismatch" for item in pair["conflicts"]
        )
    reduced = build_policy_conflict_check_report(
        policy_claims=[claims[0], claims[1], _aggregate_budget_claim("payout_c", 20)],
        corpus_constraints=[_aggregate_budget_constraint()],
    )
    assert not any(
        item["code"] == "aggregate_budget_rule_mismatch" for item in reduced["conflicts"]
    )


def test_aggregate_budget_is_order_independent_and_counts_shared_resource_once() -> None:
    claims = [
        _aggregate_budget_claim("first_reference", 60, resource="resource-a"),
        _aggregate_budget_claim("duplicate_reference", 60, resource="resource-a"),
        _aggregate_budget_claim("second_resource", 50, resource="resource-b"),
    ]
    reports = [
        build_policy_conflict_check_report(
            policy_claims=ordered,
            corpus_constraints=[_aggregate_budget_constraint()],
        )
        for ordered in (claims, list(reversed(claims)))
    ]
    conflicts = [
        next(
            item for item in report["conflicts"] if item["code"] == "aggregate_budget_rule_mismatch"
        )
        for report in reports
    ]
    assert conflicts[0]["aggregate_total"] == conflicts[1]["aggregate_total"] == 110
    assert (
        conflicts[0]["resource_refs"]
        == conflicts[1]["resource_refs"]
        == [
            "resource-a",
            "resource-b",
        ]
    )
    assert (
        conflicts[0]["witness_claim_ids"]
        == conflicts[1]["witness_claim_ids"]
        == [
            "duplicate_reference",
            "second_resource",
        ]
    )


def test_aggregate_budget_with_missing_value_or_unit_requires_review() -> None:
    claims = [
        _aggregate_budget_claim("known", 40),
        {"claim_id": "missing_amount", "budget_unit_id": "usd", "budget_resource_ref": "p-2"},
        _aggregate_budget_claim("wrong_unit", 10),
    ]
    claims[-1]["budget_unit_id"] = "households"
    report = build_policy_conflict_check_report(
        policy_claims=claims,
        corpus_constraints=[_aggregate_budget_constraint()],
    )

    [conflict] = report["conflicts"]
    assert conflict["code"] == "aggregate_budget_basis_not_established"
    assert conflict["blocking"] is False
    assert conflict["review_required"] is True
    assert conflict["unestablished_claim_ids"] == ["missing_amount", "wrong_unit"]
    assert report["status"] == "warn"
    assert report["review_required"] is True
    assert report["summary"]["review_required"] is True


def test_conflict_check_warns_for_reviewable_indirect_conflict() -> None:
    report = build_policy_conflict_check_report(
        policy_claims=[
            {
                "claim_id": "rec_review",
                "text": "Provide bridge credit guarantees through regional banks.",
                "action": "bridge_credit_guarantee",
                "norm_refs": ["norm.ua.state_aid_review"],
            }
        ],
        corpus_constraints=[
            {
                "constraint_id": "state_aid_review",
                "constraint_type": "indirect_policy_conflict",
                "norm_ref": "norm.ua.state_aid_review",
                "related_actions": ["bridge_credit_guarantee"],
                "severity": "medium",
                "message": "State-aid compatibility depends on operator review.",
            }
        ],
    )

    conflict = report["conflicts"][0]
    assert report["status"] == "warn"
    assert report["review_required"] is True
    assert report["operator_action_required"] is True
    assert conflict["code"] == "indirect_policy_conflict"
    assert conflict["classification"] == "indirect_reviewable_conflict"
    assert conflict["blocking"] is False
    assert conflict["requires_operator_action"] is True
    assert "operator" in conflict["next_action"].casefold()


def test_conflict_check_records_informational_overlap_without_quality_warning() -> None:
    report = build_policy_conflict_check_report(
        policy_claims=[
            {
                "claim_id": "rec_overlap",
                "text": "Publish monitoring metrics for wartime MSME credit support.",
                "action": "publish_monitoring_metrics",
                "norm_refs": ["norm.ua.reporting_guidance"],
            }
        ],
        corpus_constraints=[
            {
                "constraint_id": "reporting_guidance_overlap",
                "constraint_type": "informational_overlap",
                "norm_ref": "norm.ua.reporting_guidance",
                "related_actions": ["publish_monitoring_metrics"],
                "severity": "info",
            }
        ],
    )

    assert report["status"] == "pass"
    assert report["conflicts"] == []
    overlap = report["informational_overlaps"][0]
    assert overlap["code"] == "informational_overlap"
    assert overlap["classification"] == "informational_overlap"
    assert overlap["requires_operator_action"] is False


def test_conflict_check_classifies_equity_access_conflict_by_severity() -> None:
    report = build_policy_conflict_check_report(
        policy_claims=[
            {
                "claim_id": "rec_equity",
                "action": "targeted_credit_support",
                "equity_access_impact": {
                    "status": "fail",
                    "affected_groups": ["women_owned_msme"],
                },
            }
        ],
        corpus_constraints=[
            {
                "constraint_id": "equity_access_1",
                "constraint_type": "equity_access_requirement",
                "norm_ref": "norm.ua.equal_access",
                "protected_groups": ["women_owned_msme"],
                "severity": "medium",
            }
        ],
    )

    conflict = report["conflicts"][0]
    assert report["status"] == "warn"
    assert conflict["code"] == "equity_access_conflict"
    assert conflict["severity"] == "medium"
    assert conflict["blocking"] is False


def test_normalize_report_refuses_raw_pass_with_direct_conflict() -> None:
    normalized = normalize_policy_conflict_check_report(
        {
            "status": "pass",
            "conflicts": [
                {
                    "conflict_id": "c1",
                    "code": "direct_prohibition_conflict",
                    "conflict_type": "direct_prohibition",
                    "severity": "critical",
                    "claim_id": "rec_direct",
                    "norm_refs": ["norm.ua.subsidy_prohibition"],
                }
            ],
        }
    )

    assert normalized["status"] == "fail"
    assert normalized["conflicts"][0]["blocking"] is True
    assert normalized["blocking_conflict_count"] == 1
