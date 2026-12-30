"""Public routes retain the canonical owners used by growth-aware consumers."""

from __future__ import annotations

from importlib import import_module

import pytest


@pytest.mark.parametrize(
    ("facade_name", "export_name", "owner_name", "owner_export"),
    [
        (
            "polisyos.ir",
            "ObservedTreatmentSupport",
            "polisyos.ir.analytics.observed_treatment_support",
            "ObservedTreatmentSupport",
        ),
        (
            "polisyos.ir",
            "ObservedTreatmentStratum",
            "polisyos.ir.analytics.observed_treatment_support",
            "ObservedTreatmentStratum",
        ),
        ("polisyos.ir", "FittedCATEQuantiles", "polisyos.ir.analytics.hte", "FittedCATEQuantiles"),
        (
            "polisyos.ir",
            "ATEIntervalEvidence",
            "polisyos.ir.analytics.causal",
            "ATEIntervalEvidence",
        ),
        (
            "polisyos.ir.loading",
            "MAX_PORTFOLIO_POLICIES",
            "polisyos.ir.loading.portfolio",
            "MAX_PORTFOLIO_POLICIES",
        ),
        (
            "polisyos.ir.analytics",
            "load_fairness_audit_report",
            "polisyos.ir.analytics.fairness_audit_report",
            "load_fairness_audit_report",
        ),
        (
            "polisyos.ir.analytics",
            "FairnessAuditReport",
            "polisyos.ir.analytics.fairness_audit_report",
            "FairnessAuditReport",
        ),
        (
            "polisyos.ir.analytics",
            "causal_graph_reconciliation_source_matches",
            "polisyos.ir.analytics.causal_graph",
            "causal_graph_reconciliation_source_matches",
        ),
        (
            "polisyos.ir",
            "PolicyDomainIdentity",
            "polisyos.ir.governance.problem_frame",
            "PolicyDomainIdentity",
        ),
        (
            "polisyos.ir",
            "ProblemFrameCapacity",
            "polisyos.ir.governance.problem_frame",
            "ProblemFrameCapacity",
        ),
        ("polisyos.ir", "PolicyProgram", "polisyos.ir.governance.policy_spec", "PolicyProgram"),
        (
            "polisyos.ir",
            "PolicyProgramPart",
            "polisyos.ir.governance.policy_spec",
            "PolicyProgramPart",
        ),
        (
            "polisyos.ir",
            "default_problem_frame_capacity",
            "polisyos.ir.governance.problem_frame",
            "default_problem_frame_capacity",
        ),
        (
            "polisyos.ir",
            "problem_frame_capacity_scope",
            "polisyos.ir.governance.problem_frame",
            "problem_frame_capacity_scope",
        ),
        (
            "polisyos.ir.loading",
            "DEFAULT_RESOURCE_ARITHMETIC_DIGIT_BUDGET",
            "polisyos.ir.loading.portfolio",
            "DEFAULT_RESOURCE_ARITHMETIC_DIGIT_BUDGET",
        ),
        (
            "polisyos.ir.loading",
            "InteractionMode",
            "polisyos.ir.loading.portfolio",
            "InteractionMode",
        ),
        (
            "polisyos.ir.loading",
            "PolicyPortfolio",
            "polisyos.ir.loading.portfolio",
            "PolicyPortfolio",
        ),
        (
            "polisyos.ir.loading",
            "PortfolioBenefitValidationError",
            "polisyos.ir.loading.portfolio",
            "PortfolioBenefitValidationError",
        ),
        (
            "polisyos.ir.loading",
            "PortfolioCombinationAssessment",
            "polisyos.ir.loading.portfolio",
            "PortfolioCombinationAssessment",
        ),
        (
            "polisyos.ir.loading",
            "PortfolioResourceCapacity",
            "polisyos.ir.loading.portfolio",
            "PortfolioResourceCapacity",
        ),
        (
            "polisyos.ir.loading",
            "PortfolioResourceDemand",
            "polisyos.ir.loading.portfolio",
            "PortfolioResourceDemand",
        ),
        (
            "polisyos.ir.loading",
            "PortfolioResourceDimension",
            "polisyos.ir.loading.portfolio",
            "PortfolioResourceDimension",
        ),
        (
            "polisyos.ir.loading",
            "PortfolioResourcePlan",
            "polisyos.ir.loading.portfolio",
            "PortfolioResourcePlan",
        ),
        (
            "polisyos.ir.loading",
            "PortfolioResourcePool",
            "polisyos.ir.loading.portfolio",
            "PortfolioResourcePool",
        ),
        (
            "polisyos.ir.loading",
            "assess_portfolio_roster",
            "polisyos.ir.loading.portfolio",
            "_assess_portfolio_roster",
        ),
        (
            "polisyos.ir.loading",
            "normalize_portfolio_benefits",
            "polisyos.ir.loading.portfolio",
            "_normalize_portfolio_benefits",
        ),
        (
            "polisyos.ir.loading",
            "resolve_resource_arithmetic_budget",
            "polisyos.ir.loading.portfolio",
            "_resolve_resource_arithmetic_budget",
        ),
    ],
)
def test_growth_route_preserves_owner_identity(
    facade_name: str, export_name: str, owner_name: str, owner_export: str
) -> None:
    facade = import_module(facade_name)
    owner = import_module(owner_name)
    assert export_name in facade.__all__
    assert getattr(facade, export_name) is getattr(owner, owner_export)
