from __future__ import annotations

import asyncio
from contextlib import nullcontext
from decimal import Decimal

import pytest

from polisyos.ir.governance.policy_spec import InterventionSpec, PolicySpec
from polisyos.ir.governance.problem_frame import ConstraintSpec, ProblemDomain
from polisyos.ir.governance.problem_frame import ProblemFrame as IRProblemFrame
from polisyos.ir.kernel.values import MoneyValue
from polisyos.ir.model_layer.model_spec import ModelSpec
from polisyos.ir.trinity import TrinityBundle
from polisyos.scientist.agent.critic import MockCriticAgent
from polisyos.scientist.agent.feasibility import BudgetImpactResult, PopulationQueryResult
from polisyos.scientist.agent.informed_critic import InformedCriticAgent
from polisyos.scientist.agent.protocols import (
    CritiqueCategory,
    CritiqueIssue,
    CritiqueSeverity,
    ProblemFrame,
)


def run(coro):
    return asyncio.run(coro)


def _bundle_with_selector(
    value: str,
    amount: str = "100",
    *,
    amount_currency: str = "USD",
    amount_year: int | None = 2026,
    budget_currency: str = "USD",
    budget_year: int | None = 2026,
    budget_cap: bool = True,
    budget_constraint_id: str = "budget_cap",
    budget_slot_id: str | None = None,
    budget_notes: tuple[str, ...] = (),
) -> TrinityBundle:
    problem_frame = IRProblemFrame(
        problem_id="pf_informed",
        domain=ProblemDomain.FISCAL,
        narrative="Reduce poverty",
        hard_constraints=(
            [
                ConstraintSpec(
                    constraint_id=budget_constraint_id,
                    slot_id=budget_slot_id,
                    value=MoneyValue(
                        amount=Decimal("1000"),
                        currency=budget_currency,
                        nominal_year=budget_year,
                    ),
                    operator="<=",
                    notes=list(budget_notes),
                ),
            ]
            if budget_cap
            else []
        ),
    )
    policy_spec = PolicySpec(
        policy_id="policy_informed",
        interventions=[
            InterventionSpec(
                intervention_id="intv_1",
                kind="tax_subsidy",
                target={
                    "kind": "predicate",
                    "field": "income",
                    "operator": "<",
                    "value": value,
                },
                schedule={"start_step": 0, "duration_steps": 12},
                params={
                    "amount": MoneyValue(
                        amount=Decimal(amount),
                        currency=amount_currency,
                        nominal_year=amount_year,
                    )
                },
            )
        ],
    )
    model_spec = ModelSpec(
        model_id="model_informed",
        data_snapshot_ref="sha256:" + ("0" * 64),
    )
    return TrinityBundle(
        problem_frame=problem_frame,
        policy_spec=policy_spec,
        model_spec=model_spec,
    )


def _agent_problem_frame() -> ProblemFrame:
    return ProblemFrame(
        frame_id="pf_agent_informed",
        domain="fiscal",
        problem_statement="Reduce poverty",
        goals=("reduce poverty",),
        constraints=("Budget <= 1000",),
    )


class ZeroMatchProbe:
    async def count_matching_agents(self, **kwargs):
        return PopulationQueryResult(
            matching_count=0,
            total_count=1000,
            match_ratio=0.0,
            snapshot_ref=kwargs["data_snapshot_ref"],
            query_description="0/1000",
        )

    async def check_attribute_exists(self, **kwargs):
        return True

    async def estimate_budget_impact(self, **kwargs):
        limit = kwargs["budget_limit"]
        amount = kwargs["amount_per_agent"]
        return BudgetImpactResult(
            estimated_total_cost=0.0,
            matching_count=0,
            total_count=1000,
            budget_limit=float(limit.amount),
            feasible=True,
            snapshot_ref=kwargs["data_snapshot_ref"],
            query_description="0",
            currency=amount.currency,
            nominal_year=amount.nominal_year,
        )


class BudgetOverflowProbe:
    async def count_matching_agents(self, **kwargs):
        return PopulationQueryResult(
            matching_count=5,
            total_count=10,
            match_ratio=0.5,
            snapshot_ref=kwargs["data_snapshot_ref"],
            query_description="5/10",
        )

    async def check_attribute_exists(self, **kwargs):
        return True

    async def estimate_budget_impact(self, **kwargs):
        limit = kwargs["budget_limit"]
        amount = kwargs["amount_per_agent"]
        return BudgetImpactResult(
            estimated_total_cost=2500.0,
            matching_count=5,
            total_count=10,
            budget_limit=float(limit.amount),
            feasible=False,
            snapshot_ref=kwargs["data_snapshot_ref"],
            query_description="2500>1000",
            currency=amount.currency,
            nominal_year=amount.nominal_year,
        )


class InconsistentBudgetProbe(BudgetOverflowProbe):
    async def estimate_budget_impact(self, **kwargs):
        amount = kwargs["amount_per_agent"]
        return BudgetImpactResult(
            estimated_total_cost=100.0,
            matching_count=5,
            total_count=10,
            budget_limit=1000.0,
            feasible=True,
            snapshot_ref=kwargs["data_snapshot_ref"],
            query_description="forged under-limit amount",
            currency=amount.currency,
            nominal_year=amount.nominal_year,
        )


class UnknownFeasibilityProbe:
    async def count_matching_agents(self, **kwargs):
        return PopulationQueryResult(
            matching_count=-1,
            total_count=-1,
            match_ratio=-1.0,
            snapshot_ref=kwargs["data_snapshot_ref"],
            query_description="population snapshot unavailable",
            confidence=0.0,
            status="unknown",
        )

    async def check_attribute_exists(self, **kwargs):
        del kwargs
        return None

    async def estimate_budget_impact(self, **kwargs):
        amount = kwargs["amount_per_agent"]
        return BudgetImpactResult(
            estimated_total_cost=None,
            matching_count=-1,
            total_count=-1,
            budget_limit=None,
            feasible=None,
            snapshot_ref=kwargs["data_snapshot_ref"],
            query_description="budget estimate unavailable",
            confidence=0.0,
            status="unknown",
            currency=amount.currency,
            nominal_year=amount.nominal_year,
        )


class UnknownPopulationProbe(UnknownFeasibilityProbe):
    async def check_attribute_exists(self, **kwargs):
        del kwargs
        return True


class UnknownBudgetProbe(UnknownPopulationProbe):
    async def count_matching_agents(self, **kwargs):
        return PopulationQueryResult(
            matching_count=5,
            total_count=10,
            match_ratio=0.5,
            snapshot_ref=kwargs["data_snapshot_ref"],
            query_description="measured 5/10",
        )


class _FakeSpan:
    def __init__(self) -> None:
        self.attributes: dict[str, object] = {}

    def __enter__(self) -> _FakeSpan:
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        del exc_type, exc, tb
        return False

    def set_attribute(self, key: str, value: object) -> None:
        self.attributes[key] = value


class _FakeTracer:
    def __init__(self) -> None:
        self.last_span: _FakeSpan | None = None

    def start_as_current_span(self, name: str, attributes: dict[str, object]) -> _FakeSpan:
        del name, attributes
        self.last_span = _FakeSpan()
        return self.last_span


class _FakeMetrics:
    def __init__(self) -> None:
        self.preemptive_catches: list[str] = []
        self.feasibility_statuses: list[str] = []

    def time_informed_critic(self, attrs: dict[str, str]):
        del attrs
        return nullcontext()

    def record_critic_preemptive_catch(self, *, catch_type: str) -> None:
        self.preemptive_catches.append(catch_type)

    def record_feasibility_query(self, *, duration_seconds: float, status: str) -> None:
        del duration_seconds
        self.feasibility_statuses.append(status)

    def set_failure_pattern_index_size(self, size: int) -> None:
        del size


def test_informed_critic_catches_zero_target_before_inner_critic() -> None:
    inner = MockCriticAgent(default_verdict="APPROVE")
    critic = InformedCriticAgent(inner=inner, feasibility_probe=ZeroMatchProbe())

    report = run(critic.critique(_bundle_with_selector("100"), _agent_problem_frame()))

    assert report.verdict == "REJECT"
    feasibility_issues = [
        issue for issue in report.issues if issue.category == CritiqueCategory.FEASIBILITY
    ]
    assert feasibility_issues
    assert any("matches 0" in issue.message for issue in feasibility_issues)


def test_informed_critic_catches_budget_overflow() -> None:
    inner = MockCriticAgent(default_verdict="APPROVE")
    critic = InformedCriticAgent(inner=inner, feasibility_probe=BudgetOverflowProbe())

    report = run(
        critic.critique(_bundle_with_selector("1000", amount="500"), _agent_problem_frame())
    )

    assert report.verdict == "REJECT"
    assert any("exceeds budget limit" in issue.message for issue in report.issues)


def test_informed_critic_does_not_compare_different_currencies() -> None:
    critic = InformedCriticAgent(
        inner=MockCriticAgent(default_verdict="APPROVE"),
        feasibility_probe=BudgetOverflowProbe(),
    )

    report = run(
        critic.critique(
            _bundle_with_selector("1000", amount_currency="EUR"),
            _agent_problem_frame(),
        )
    )

    assert report.verdict == "NEEDS_REVISION"
    assert any(issue.issue_id == "feasibility_budget_unknown_0" for issue in report.issues)
    assert not any(issue.issue_id == "feasibility_budget_exhausted_0" for issue in report.issues)


def test_informed_critic_recomputes_budget_result_before_accepting_it() -> None:
    critic = InformedCriticAgent(
        inner=MockCriticAgent(default_verdict="APPROVE"),
        feasibility_probe=InconsistentBudgetProbe(),
    )

    report = run(
        critic.critique(
            _bundle_with_selector("1000", amount="500"),
            _agent_problem_frame(),
        )
    )

    assert report.verdict == "NEEDS_REVISION"
    assert any(issue.issue_id == "feasibility_budget_unknown_0" for issue in report.issues)
    assert not any(issue.issue_id == "feasibility_budget_exhausted_0" for issue in report.issues)


def test_ordinary_subsidy_preserves_review_of_declared_budget_without_inventing_scope() -> None:
    from polisyos.scientist.agent.formalizer import MockFormalizerAgent, create_mock_draft

    draft = create_mock_draft(
        narrative="Reduce the municipal service queue.",
        interventions=[{"kind": "tax_subsidy", "params": {"rate": "0.7"}}],
    )
    bundle = run(MockFormalizerAgent().formalize(draft))
    critic = InformedCriticAgent(
        inner=MockCriticAgent(default_verdict="APPROVE"),
        feasibility_probe=BudgetOverflowProbe(),
    )
    report = run(critic.critique(bundle, _agent_problem_frame()))
    assert report.verdict == "NEEDS_REVISION"
    assert not bundle.problem_frame.soft_constraints
    issue = next(
        row for row in report.issues if row.issue_id == "feasibility_budget_limit_unknown_0"
    )
    assert issue.category == CritiqueCategory.FEASIBILITY
    assert issue.evidence["budget_reason"] == "budget_declared_only_as_untyped_text"


def test_informed_critic_keeps_text_only_budget_cap_unknown() -> None:
    critic = InformedCriticAgent(
        inner=MockCriticAgent(default_verdict="APPROVE"),
        feasibility_probe=BudgetOverflowProbe(),
    )

    report = run(
        critic.critique(
            _bundle_with_selector("1000", budget_cap=False),
            _agent_problem_frame(),
        )
    )

    assert report.verdict == "NEEDS_REVISION"
    issue = next(
        item for item in report.issues if item.issue_id == "feasibility_budget_limit_unknown_0"
    )
    assert issue.evidence["budget_reason"] == "budget_declared_only_as_untyped_text"


@pytest.mark.parametrize(
    ("constraint_id", "slot_id", "notes", "expected_status"),
    [
        ("budget_cap", None, (), "established"),
        ("budget_limit", None, (), "established"),
        ("other_constraint", "budget", (), "established"),
        ("other_constraint", "fiscal_cost", (), "established"),
        ("budget_cap", "unit_cost", (), "not_applicable"),
        ("capacity", None, (), "not_applicable"),
        ("unit_cost", None, ("budget cap",), "not_applicable"),
        ("per_beneficiary_cap", None, (), "not_applicable"),
        ("other_constraint", None, ("overall budget ceiling",), "not_applicable"),
    ],
)
def test_informed_critic_uses_explicit_program_budget_identity(
    constraint_id: str,
    slot_id: str | None,
    notes: tuple[str, ...],
    expected_status: str,
) -> None:
    critic = InformedCriticAgent(inner=MockCriticAgent(default_verdict="APPROVE"))
    bundle = _bundle_with_selector(
        "1000",
        budget_constraint_id=constraint_id,
        budget_slot_id=slot_id,
        budget_notes=notes,
    )
    agent_frame = ProblemFrame(
        frame_id="pf_empty_agent_constraints",
        domain="fiscal",
        problem_statement="Review the typed budget identity.",
    )

    assessment = critic._budget_limit(bundle, agent_frame)

    assert assessment.status == expected_status


@pytest.mark.parametrize(
    ("probe_type", "unknown_message"),
    [
        (UnknownFeasibilityProbe, "could not be established from the selected snapshot"),
        (UnknownPopulationProbe, "target size and budget feasibility remain unknown"),
        (UnknownBudgetProbe, "Budget feasibility for intervention"),
    ],
)
def test_informed_critic_preserves_unknown_feasibility_as_warning(
    probe_type,
    unknown_message: str,
) -> None:
    metrics = _FakeMetrics()
    critic = InformedCriticAgent(
        inner=MockCriticAgent(default_verdict="APPROVE"),
        feasibility_probe=probe_type(),
        metrics=metrics,
    )

    report = run(
        critic.critique(_bundle_with_selector("100", amount="100"), _agent_problem_frame())
    )

    feasibility_issues = [
        issue for issue in report.issues if issue.category == CritiqueCategory.FEASIBILITY
    ]
    assert any(unknown_message in issue.message for issue in feasibility_issues)
    assert all(issue.severity.value == "warning" for issue in feasibility_issues)
    assert not any("matches 0" in issue.message for issue in feasibility_issues)
    assert report.verdict == "NEEDS_REVISION"
    assert "feasibility_attr_unknown" in metrics.preemptive_catches or any(
        status in {"unknown", "budget_unknown"} for status in metrics.feasibility_statuses
    )


def test_informed_critic_does_not_approve_one_unresolved_decision_warning() -> None:
    class WarningCritic(MockCriticAgent):
        async def critique(self, ir, problem_frame, *, depth: str = "standard"):
            report = await super().critique(ir, problem_frame, depth=depth)
            report.issues.clear()
            report.issues.append(
                CritiqueIssue(
                    issue_id="objective_comparison_not_established",
                    category=CritiqueCategory.ALIGNMENT,
                    severity=CritiqueSeverity.WARNING,
                    message="The objective comparison is not established.",
                    location="problem_frame.objectives[0].metric_id",
                )
            )
            report.verdict = "APPROVE"
            return report

    critic = InformedCriticAgent(
        inner=WarningCritic(default_verdict="APPROVE"),
        enable_feasibility_check=False,
        enable_budget_check=False,
        enable_norm_check=False,
        enable_failure_patterns=False,
    )

    report = run(critic.critique(_bundle_with_selector("100"), _agent_problem_frame()))

    assert report.verdict == "NEEDS_REVISION"
    assert len(report.issues) == 1
    assert report.issues[0].issue_id == "objective_comparison_not_established"
    assert report.issues[0].severity == CritiqueSeverity.WARNING

    mixed = InformedCriticAgent(inner=WarningCritic(), feasibility_probe=BudgetOverflowProbe())
    blocked = run(
        mixed.critique(_bundle_with_selector("1000", amount="500"), _agent_problem_frame())
    )
    assert blocked.verdict == "REJECT"
    assert any(issue.issue_id == "objective_comparison_not_established" for issue in blocked.issues)
    assert any(
        issue.severity == CritiqueSeverity.BLOCKER and "exceeds budget limit" in issue.message
        for issue in blocked.issues
    )


def test_informed_critic_accepts_injected_observability(monkeypatch) -> None:
    def _fail_get_tracer():
        raise AssertionError("global tracer lookup should not be used")

    def _fail_get_metrics():
        raise AssertionError("global metrics lookup should not be used")

    monkeypatch.setattr(
        "polisyos.scientist.agent.informed_critic.get_tracer",
        _fail_get_tracer,
    )
    monkeypatch.setattr(
        "polisyos.scientist.agent.informed_critic.get_metrics",
        _fail_get_metrics,
    )

    tracer = _FakeTracer()
    metrics = _FakeMetrics()
    critic = InformedCriticAgent(
        inner=MockCriticAgent(default_verdict="APPROVE"),
        feasibility_probe=BudgetOverflowProbe(),
        tracer=tracer,
        metrics=metrics,
    )

    report = run(
        critic.critique(_bundle_with_selector("1000", amount="500"), _agent_problem_frame())
    )

    assert report.verdict == "REJECT"
    assert "budget_exhausted" in metrics.preemptive_catches
    assert "ok" in metrics.feasibility_statuses
    assert "budget" in metrics.feasibility_statuses
    assert tracer.last_span is not None
    assert tracer.last_span.attributes["polisyos.critic.verdict"] == "REJECT"
