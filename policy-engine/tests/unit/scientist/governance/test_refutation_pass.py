from __future__ import annotations

import pytest

from polisyos.core.artifacts import ensure_ir_artifact_store
from polisyos.core.governance.passes.base import IssueSeverity, PassContext
from polisyos.core.governance.profiles import ValidationProfile
from polisyos.ir.analytics.causal import (
    CausalEffectReport,
    CausalMethod,
    EstimationStatus,
    RefutationResult,
    RefutationTestType,
    persist_causal_effect_report,
)
from polisyos.scientist.governance.passes.refutation_pass import RefutationPass


def _base_report(method: CausalMethod) -> CausalEffectReport:
    return CausalEffectReport(
        method=method,
        status=EstimationStatus.SUCCESS,
        estimand="ATE",
        point_estimate=1.0,
        confidence_interval=(0.8, 1.2),
        inference_method="backdoor.linear_regression",
        sample_size=200,
        n_treated=100,
        n_control=100,
        pre_periods=0,
        post_periods=0,
    )


def _failed_refutations() -> list[RefutationResult]:
    return [
        RefutationResult(
            test_type=RefutationTestType.PLACEBO_TREATMENT,
            original_estimate=1.0,
            refuted_estimate=0.02,
            p_value=0.3,
            passed=True,
            effect_ratio=0.02,
            details={
                "rule": "refuter_target.v2",
                "p_value_threshold": 0.05,
                "effect_tolerance": 0.2,
                "reference_effect": 0.0,
            },
        ),
        RefutationResult(
            test_type=RefutationTestType.RANDOM_COMMON_CAUSE,
            original_estimate=1.0,
            refuted_estimate=0.6,
            p_value=0.01,
            passed=False,
            effect_ratio=0.6,
            details={
                "rule": "refuter_target.v2",
                "p_value_threshold": 0.05,
                "effect_tolerance": 0.2,
                "reference_effect": 1.0,
            },
        ),
        RefutationResult(
            test_type=RefutationTestType.DATA_SUBSET,
            original_estimate=1.0,
            refuted_estimate=0.99,
            p_value=0.5,
            passed=True,
            effect_ratio=0.99,
            details={
                "rule": "refuter_target.v2",
                "p_value_threshold": 0.05,
                "effect_tolerance": 0.2,
                "reference_effect": 1.0,
            },
        ),
        RefutationResult(
            test_type=RefutationTestType.BOOTSTRAP,
            original_estimate=1.0,
            refuted_estimate=1.01,
            p_value=0.4,
            passed=True,
            effect_ratio=1.01,
            details={
                "rule": "refuter_target.v2",
                "p_value_threshold": 0.05,
                "effect_tolerance": 0.2,
                "reference_effect": 1.0,
            },
        ),
    ]


@pytest.mark.parametrize(
    ("report", "expected_code"),
    [
        (_base_report(CausalMethod.DOWHY_BACKDOOR), "REFUTATION_MISSING"),
        (
            _base_report(CausalMethod.DOWHY_BACKDOOR).model_copy(
                update={"refutation_results": _failed_refutations()}
            ),
            "REFUTATION_FAILED",
        ),
    ],
)
def test_refutation_pass_strict_missing_or_failed_yields_blocker(report, expected_code) -> None:
    ctx = PassContext(
        ir=None,
        state={"causal_report": report},
        registry_bundle=None,
        profile=ValidationProfile.strict(),
        run_id="R_refutation_strict",
    )

    issues = RefutationPass().validate(ctx)

    assert any(issue.code == expected_code for issue in issues)
    assert all(issue.severity == IssueSeverity.BLOCKER for issue in issues)


@pytest.mark.parametrize(
    ("report", "expected_code"),
    [
        (_base_report(CausalMethod.DOWHY_IV), "REFUTATION_MISSING"),
        (
            _base_report(CausalMethod.DOWHY_FRONTDOOR).model_copy(
                update={"refutation_results": _failed_refutations()}
            ),
            "REFUTATION_FAILED",
        ),
    ],
)
def test_refutation_pass_mvp_missing_or_failed_yields_warning(report, expected_code) -> None:
    ctx = PassContext(
        ir=None,
        state={"causal_report": report},
        registry_bundle=None,
        profile=ValidationProfile.mvp(),
        run_id="R_refutation_mvp",
    )

    issues = RefutationPass().validate(ctx)

    assert any(issue.code == expected_code for issue in issues)
    assert all(issue.severity == IssueSeverity.WARNING for issue in issues)


def test_refutation_pass_non_dowhy_report_has_no_issues() -> None:
    report = _base_report(CausalMethod.SYNTHETIC_CONTROL)
    ctx = PassContext(
        ir=None,
        state={"causal_report": report},
        registry_bundle=None,
        profile=ValidationProfile.strict(),
        run_id="R_refutation_non_dowhy",
    )

    assert RefutationPass().validate(ctx) == []


def test_refutation_pass_invalid_report_payload_emits_blocker_for_strict() -> None:
    ctx = PassContext(
        ir=None,
        state={"causal_report": {"invalid": True}},
        registry_bundle=None,
        profile=ValidationProfile.strict(),
        run_id="R_refutation_invalid",
    )

    issues = RefutationPass().validate(ctx)

    assert len(issues) == 1
    assert issues[0].code == "REFUTATION_CAUSAL_REPORT_INVALID"
    assert issues[0].severity == IssueSeverity.BLOCKER


def test_refutation_pass_consumes_persisted_report(pass_context_factory, strict_profile) -> None:
    report = _base_report(CausalMethod.DOWHY_BACKDOOR).model_copy(
        update={"refutation_results": _failed_refutations()}
    )
    ctx = pass_context_factory(profile=strict_profile)
    report_ref = persist_causal_effect_report(ensure_ir_artifact_store(ctx.state["_store"]), report)
    ctx.state["artifacts_index"] = {"causal_report_ref": report_ref}

    issues = RefutationPass().validate(ctx)

    assert any(issue.code == "REFUTATION_FAILED" for issue in issues)
    assert not any(issue.code == "REFUTATION_CAUSAL_REPORT_INVALID" for issue in issues)
    assert all(issue.severity == IssueSeverity.BLOCKER for issue in issues)


def test_historical_credit_must_be_rechecked_against_the_selected_effect(
    pass_context_factory, strict_profile
):
    from polisyos.scientist.policy_design.objectives import _robustness_score

    ctx = pass_context_factory(profile=strict_profile)
    report = _base_report(CausalMethod.DOWHY_BACKDOOR)
    rows = [row.model_copy(update={"passed": True, "details": {}}) for row in _failed_refutations()]

    def read(rows):
        value = report.model_copy(update={"refutation_results": rows})
        ctx.state["causal_report"] = value
        return RefutationPass().validate(ctx), _robustness_score(value)

    issues, score = read(rows)
    assert score == 0 and any(issue.code == "REFUTATION_TESTS_INCOMPLETE" for issue in issues)
    assert not any(issue.code == "REFUTATION_FAILED" for issue in issues)
    current = []
    for row in rows:
        target = 0.0 if row.test_type == RefutationTestType.PLACEBO_TREATMENT else 1.0
        current.append(
            row.model_copy(
                update={
                    "details": {
                        "rule": "refuter_target.v2",
                        "reference_effect": target,
                        "effect_tolerance": 0.2,
                        "p_value_threshold": 0.05,
                    },
                    "p_value": 0.5,
                    "effect_ratio": target,
                    "refuted_estimate": target,
                }
            )
        )
    from polisyos.scientist.methods.discovery.utility_judge import _score_estimation_quality

    assert read(current) == ([], 1.0)
    for submitted, rate, finding in (
        ([], 0, "REFUTATION_MISSING"),
        (current[:1], 0.25, "REFUTATION_TESTS_INCOMPLETE"),
        ([*current, current[0]], 0.75, "REFUTATION_TESTS_INCOMPLETE"),
        ([current[0]] * 4, 0, "REFUTATION_TESTS_INCOMPLETE"),
    ):
        issues, score = read(submitted)
        assert score == rate and any(issue.code == finding for issue in issues)
        quality, _ = _score_estimation_quality(ctx.state["causal_report"])
        assert abs(quality - (0.4 + 0.3 / 1.4 + 0.3 * rate)) < 1e-10
    for mutation in [{"p_value": None}, {"original_estimate": 5.0}, {"refuted_estimate": 1.0}]:
        issues, score = read([current[0].model_copy(update=mutation), *current[1:]])
        assert score == 0.75 and any(
            issue.code == "REFUTATION_TESTS_INCOMPLETE" for issue in issues
        )
