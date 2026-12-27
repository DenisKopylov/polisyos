"""Informed critic wrapper with feasibility, norm, and cross-run pattern prechecks."""

from __future__ import annotations

import math
import os
import re
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from polisyos.core.canon import truncated_hash
from polisyos.core.observability import get_metrics, get_tracer
from polisyos.ir.governance.selector_expr import (
    SelectorAll,
    SelectorAny,
    SelectorExpr,
    SelectorNot,
    SelectorPredicate,
)
from polisyos.ir.kernel import MoneyValue
from polisyos.ir.loading.norm_pack import RuleType
from polisyos.ir.trinity import TrinityBundle
from polisyos.scientist.agent.feasibility import (
    FeasibilityProbe,
    NullFeasibilityProbe,
    _finite_nonnegative_number,
)
from polisyos.scientist.agent.knowledge_base import CriticKnowledgeBase
from polisyos.scientist.agent.norm_loader import NormPackLoader
from polisyos.scientist.agent.protocols import (
    CriticAgent,
    CritiqueCategory,
    CritiqueIssue,
    CritiqueReport,
    CritiqueSeverity,
    ProblemFrame,
)

if TYPE_CHECKING:
    from polisyos.core.observability import MetricsRegistry, PolicyOSTracer

_SEVERITY_ORDER: dict[CritiqueSeverity, int] = {
    CritiqueSeverity.INFO: 0,
    CritiqueSeverity.WARNING: 1,
    CritiqueSeverity.BLOCKER: 2,
}

_AMOUNT_PARAM_HINTS = (
    "amount",
    "subsidy",
    "transfer",
    "payment",
    "payout",
    "benefit",
    "grant",
)
_BUDGET_CONSTRAINT_HINT = re.compile(
    r"budget|spend|spending|cost|envelope|cap|ceiling|allocation",
    flags=re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class _BudgetLimitAssessment:
    """Typed cap input or a reason that budget comparison is unavailable."""

    limit: MoneyValue | None
    status: Literal["established", "not_applicable", "not_established"]
    reason: str | None = None


def _default_tracer() -> PolicyOSTracer:
    return get_tracer()


def _default_metrics() -> MetricsRegistry:
    return get_metrics()


class InformedCriticConfig(BaseModel):
    """Feature flags and thresholds for informed critic rollout control."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    enable_feasibility_check: bool = Field(default=True)
    enable_budget_check: bool = Field(default=True)
    enable_norm_check: bool = Field(default=True)
    enable_failure_patterns: bool = Field(default=True)
    feasibility_min_match_ratio: float = Field(default=0.001, ge=0.0, le=1.0)
    failure_pattern_threshold: int = Field(default=3, ge=1, le=20)

    @classmethod
    def from_env(cls) -> InformedCriticConfig:
        kwargs: dict[str, Any] = {}
        if os.getenv("POLISYOS_FEASIBILITY_CHECK_ENABLED", "").lower() == "false":
            kwargs["enable_feasibility_check"] = False
        if os.getenv("POLISYOS_BUDGET_FEASIBILITY_ENABLED", "").lower() == "false":
            kwargs["enable_budget_check"] = False
        if os.getenv("POLISYOS_NORM_CHECK_ENABLED", "").lower() == "false":
            kwargs["enable_norm_check"] = False
        if os.getenv("POLISYOS_FAILURE_PATTERN_CHECK_ENABLED", "").lower() == "false":
            kwargs["enable_failure_patterns"] = False
        ratio = os.getenv("POLISYOS_FEASIBILITY_MIN_MATCH_RATIO")
        if ratio:
            kwargs["feasibility_min_match_ratio"] = float(ratio)
        threshold = os.getenv("POLISYOS_FAILURE_PATTERN_THRESHOLD")
        if threshold:
            kwargs["failure_pattern_threshold"] = int(threshold)
        return cls(**kwargs)


class InformedCriticAgent:
    """Decorates existing critic with deterministic prechecks and pattern memory."""

    def __init__(
        self,
        inner: CriticAgent,
        *,
        norm_loader: NormPackLoader | None = None,
        feasibility_probe: FeasibilityProbe | None = None,
        knowledge_base: CriticKnowledgeBase | None = None,
        config: InformedCriticConfig | None = None,
        enable_feasibility_check: bool = True,
        enable_budget_check: bool = True,
        enable_norm_check: bool = True,
        enable_failure_patterns: bool = True,
        feasibility_min_match_ratio: float = 0.001,
        failure_pattern_threshold: int = 3,
        tracer: PolicyOSTracer | None = None,
        metrics: MetricsRegistry | None = None,
    ) -> None:
        resolved_config = config or InformedCriticConfig(
            enable_feasibility_check=enable_feasibility_check,
            enable_budget_check=enable_budget_check,
            enable_norm_check=enable_norm_check,
            enable_failure_patterns=enable_failure_patterns,
            feasibility_min_match_ratio=feasibility_min_match_ratio,
            failure_pattern_threshold=failure_pattern_threshold,
        )
        self._inner = inner
        self._norm_loader = norm_loader
        self._feasibility = feasibility_probe or NullFeasibilityProbe()
        self._knowledge_base = knowledge_base
        self._enable_feasibility_check = resolved_config.enable_feasibility_check
        self._enable_budget_check = resolved_config.enable_budget_check
        self._enable_norm_check = resolved_config.enable_norm_check
        self._enable_failure_patterns = resolved_config.enable_failure_patterns
        self._feasibility_min_match_ratio = max(0.0, resolved_config.feasibility_min_match_ratio)
        self._failure_pattern_threshold = max(1, resolved_config.failure_pattern_threshold)
        self._tracer = tracer if tracer is not None else _default_tracer()
        self._metrics = metrics if metrics is not None else _default_metrics()

    async def critique(
        self,
        ir: TrinityBundle,
        problem_frame: ProblemFrame,
        *,
        depth: str = "standard",
    ) -> CritiqueReport:
        bundle = self._to_bundle(ir)
        domain = self._domain(problem_frame)

        with self._metrics.time_informed_critic({"domain": domain}):
            with self._tracer.start_as_current_span(
                "critic.informed_critique",
                attributes={
                    "polisyos.critic.domain": domain,
                    "polisyos.critic.depth": depth,
                },
            ) as span:
                pre_issues: list[CritiqueIssue] = []

                if self._enable_failure_patterns:
                    pre_issues.extend(self._pattern_issues(problem_frame))

                if self._enable_feasibility_check:
                    pre_issues.extend(await self._feasibility_issues(bundle, problem_frame))

                if self._enable_norm_check:
                    pre_issues.extend(self._norm_issues(bundle, problem_frame))

                inner_report = await self._inner.critique(bundle, problem_frame, depth=depth)
                merged_issues = self._merge_issues(pre_issues, inner_report.issues, domain)

                verdict = (
                    "REJECT"
                    if any(issue.severity == CritiqueSeverity.BLOCKER for issue in pre_issues)
                    else self._recompute_verdict(inner_report.verdict, merged_issues)
                )
                hint = await self._inner.generate_hint(merged_issues) if merged_issues else ""

                report = CritiqueReport(
                    report_id=inner_report.report_id or f"critique_{uuid.uuid4().hex[:8]}",
                    ir_ref=(
                        inner_report.ir_ref
                        or f"bundle_{truncated_hash(bundle.model_dump_json(), length=16)}"
                    ),
                    problem_frame_ref=inner_report.problem_frame_ref or problem_frame.frame_id,
                    verdict=verdict,
                    issues=merged_issues,
                    alignment_score=inner_report.alignment_score,
                    completeness_score=inner_report.completeness_score,
                    overall_quality=inner_report.overall_quality,
                    reflexion_hint=hint,
                    metadata={
                        **inner_report.metadata,
                        "informed_critic": True,
                        "pre_issues_count": len(pre_issues),
                    },
                    created_at=inner_report.created_at or datetime.now(UTC),
                )

                if self._knowledge_base is not None:
                    self._knowledge_base.record_critique(report, problem_frame)
                    self._metrics.set_failure_pattern_index_size(self._knowledge_base.pattern_count)

                span.set_attribute("polisyos.critic.pre_issues", len(pre_issues))
                span.set_attribute("polisyos.critic.total_issues", len(report.issues))
                span.set_attribute("polisyos.critic.verdict", report.verdict)
                return report

    async def generate_hint(self, issues: list[CritiqueIssue]) -> str:
        return await self._inner.generate_hint(issues)

    async def check_alignment(self, ir: TrinityBundle, problem_frame: ProblemFrame) -> float:
        return await self._inner.check_alignment(ir, problem_frame)

    def _pattern_issues(self, problem_frame: ProblemFrame) -> list[CritiqueIssue]:
        if self._knowledge_base is None:
            return []

        domain = self._domain(problem_frame)
        issues: list[CritiqueIssue] = []
        for pattern, score in self._knowledge_base.search_patterns(
            domain=domain,
            top_k=3,
            min_occurrence=self._failure_pattern_threshold,
        ):
            message = (
                f"Recurring failure pattern '{pattern.error_code}' observed "
                f"{pattern.occurrence_count} times (similarity={score:.2f})."
            )
            issues.append(
                CritiqueIssue(
                    issue_id=f"pattern_{pattern.signature_id}",
                    category=CritiqueCategory.COMPLIANCE,
                    severity=CritiqueSeverity.WARNING,
                    message=message,
                    location="",
                    suggestion=pattern.remediation,
                    evidence={"occurrence_count": pattern.occurrence_count},
                )
            )
            self._metrics.record_critic_preemptive_catch(catch_type="pattern_match")
        return issues

    async def _feasibility_issues(
        self,
        bundle: TrinityBundle,
        problem_frame: ProblemFrame,
    ) -> list[CritiqueIssue]:
        issues: list[CritiqueIssue] = []
        budget_limit = self._budget_limit(bundle, problem_frame)

        for idx, intervention in enumerate(bundle.policy_spec.interventions):
            selector = intervention.target
            fields = list(self._selector_fields(selector))
            snapshot_ref = bundle.model_spec.data_snapshot_ref
            unresolved_attribute = False
            missing_attribute = False

            for field in fields:
                exists = await self._feasibility.check_attribute_exists(
                    attribute_name=field,
                    data_snapshot_ref=snapshot_ref,
                )
                if exists is True:
                    continue
                if exists is None:
                    unresolved_attribute = True
                    self._metrics.record_critic_preemptive_catch(
                        catch_type="feasibility_attr_unknown"
                    )
                    issues.append(
                        CritiqueIssue(
                            issue_id=f"feasibility_attr_unknown_{idx}_{field}",
                            category=CritiqueCategory.FEASIBILITY,
                            severity=CritiqueSeverity.WARNING,
                            message=(
                                f"Availability of selector field '{field}' could not be "
                                "established from the selected snapshot."
                            ),
                            location=f"policy_spec.interventions[{idx}].target",
                            suggestion="Resolve the source snapshot or declare the field limitation.",
                            evidence={"snapshot_ref": snapshot_ref},
                        )
                    )
                    continue
                missing_attribute = True
                issues.append(
                    CritiqueIssue(
                        issue_id=f"feasibility_attr_missing_{idx}_{field}",
                        category=CritiqueCategory.FEASIBILITY,
                        severity=CritiqueSeverity.BLOCKER,
                        message=(
                            f"Intervention '{intervention.intervention_id}' references "
                            f"selector field '{field}' absent in snapshot."
                        ),
                        location=f"policy_spec.interventions[{idx}].target",
                        suggestion="Use an existing selector field or adjust registry mapping.",
                    )
                )
                self._metrics.record_critic_preemptive_catch(catch_type="feasibility_attr")

            if unresolved_attribute or missing_attribute:
                continue

            query_started = datetime.now(UTC)
            result = await self._feasibility.count_matching_agents(
                selector_expr=selector,
                data_snapshot_ref=snapshot_ref,
            )
            query_duration = (datetime.now(UTC) - query_started).total_seconds()
            population_unknown = (
                result.status == "unknown"
                or result.matching_count < 0
                or result.total_count < 0
                or result.total_count < result.matching_count
                or not math.isfinite(result.match_ratio)
                or not 0.0 <= result.match_ratio <= 1.0
                or not math.isclose(
                    result.match_ratio,
                    result.matching_count / result.total_count if result.total_count > 0 else 0.0,
                    rel_tol=0.0,
                    abs_tol=1e-12,
                )
            )
            self._metrics.record_feasibility_query(
                duration_seconds=query_duration,
                status="unknown" if population_unknown else "ok",
            )

            if population_unknown:
                issues.append(
                    CritiqueIssue(
                        issue_id=f"feasibility_population_unknown_{idx}",
                        category=CritiqueCategory.FEASIBILITY,
                        severity=CritiqueSeverity.WARNING,
                        message=(
                            f"Population for intervention '{intervention.intervention_id}' "
                            "could not be established; target size and budget feasibility "
                            "remain unknown."
                        ),
                        location=f"policy_spec.interventions[{idx}].target",
                        suggestion="Resolve a versioned population snapshot before claiming feasibility.",
                        evidence={
                            "snapshot_ref": snapshot_ref,
                            "probe_description": result.query_description,
                            "confidence": result.confidence,
                        },
                    )
                )
                self._metrics.record_critic_preemptive_catch(
                    catch_type="feasibility_population_unknown"
                )
                continue

            if result.matching_count == 0:
                issues.append(
                    CritiqueIssue(
                        issue_id=f"feasibility_empty_target_{idx}",
                        category=CritiqueCategory.FEASIBILITY,
                        severity=CritiqueSeverity.BLOCKER,
                        message=(
                            f"Intervention '{intervention.intervention_id}' selector "
                            f"matches 0/{result.total_count} agents."
                        ),
                        location=f"policy_spec.interventions[{idx}].target",
                        suggestion="Broaden selector or verify population attributes.",
                        evidence={"snapshot_ref": snapshot_ref},
                    )
                )
                self._metrics.record_critic_preemptive_catch(catch_type="feasibility_empty")
            elif (
                result.matching_count > 0 and result.match_ratio < self._feasibility_min_match_ratio
            ):
                issues.append(
                    CritiqueIssue(
                        issue_id=f"feasibility_tiny_target_{idx}",
                        category=CritiqueCategory.FEASIBILITY,
                        severity=CritiqueSeverity.WARNING,
                        message=(
                            f"Intervention '{intervention.intervention_id}' selector "
                            f"matches only {result.matching_count}/{result.total_count} agents "
                            f"({result.match_ratio:.4%})."
                        ),
                        location=f"policy_spec.interventions[{idx}].target",
                        suggestion="Confirm this very narrow target is intentional.",
                        evidence={"snapshot_ref": snapshot_ref},
                    )
                )

            if self._enable_budget_check and budget_limit.status == "not_established":
                self._metrics.record_feasibility_query(
                    duration_seconds=0.0, status="budget_unknown"
                )
                self._metrics.record_critic_preemptive_catch(
                    catch_type="feasibility_budget_limit_unknown"
                )
                issues.append(
                    CritiqueIssue(
                        issue_id=f"feasibility_budget_limit_unknown_{idx}",
                        category=CritiqueCategory.FEASIBILITY,
                        severity=CritiqueSeverity.WARNING,
                        message=(
                            f"Budget limit for intervention '{intervention.intervention_id}' "
                            "could not be established from a typed, versioned monetary constraint."
                        ),
                        location="problem_frame.hard_constraints",
                        suggestion="Provide one finite budget cap with an explicit currency and nominal year.",
                        evidence={"budget_reason": budget_limit.reason},
                    )
                )
                continue

            if (
                self._enable_budget_check
                and budget_limit.status == "established"
                and budget_limit.limit is not None
            ):
                amount = self._extract_amount_per_agent(intervention.params)
                if amount is None:
                    self._metrics.record_feasibility_query(
                        duration_seconds=0.0, status="budget_unknown"
                    )
                    self._metrics.record_critic_preemptive_catch(
                        catch_type="feasibility_amount_unknown"
                    )
                    issues.append(
                        CritiqueIssue(
                            issue_id=f"feasibility_amount_unknown_{idx}",
                            category=CritiqueCategory.FEASIBILITY,
                            severity=CritiqueSeverity.WARNING,
                            message=(
                                f"Per-agent amount for intervention '{intervention.intervention_id}' "
                                "could not be established; budget feasibility remains unknown."
                            ),
                            location=f"policy_spec.interventions[{idx}].params",
                            suggestion=(
                                "Provide one typed, finite non-negative MoneyValue with the "
                                "same currency and nominal year as the budget cap."
                            ),
                            evidence={"snapshot_ref": snapshot_ref},
                        )
                    )
                    continue

                budget_started = datetime.now(UTC)
                budget = await self._feasibility.estimate_budget_impact(
                    selector_expr=selector,
                    amount_per_agent=amount,
                    data_snapshot_ref=snapshot_ref,
                    budget_limit=budget_limit.limit,
                )
                budget_duration = (datetime.now(UTC) - budget_started).total_seconds()
                self._metrics.record_feasibility_query(
                    duration_seconds=budget_duration,
                    status="budget" if budget.status == "measured" else "budget_unknown",
                )

                budget_measurement_valid = (
                    budget.status == "measured"
                    and budget.estimated_total_cost is not None
                    and math.isfinite(budget.estimated_total_cost)
                    and budget.estimated_total_cost >= 0.0
                    and budget.matching_count >= 0
                    and budget.total_count >= budget.matching_count
                    and budget.matching_count == result.matching_count
                    and budget.total_count == result.total_count
                    and budget.snapshot_ref == snapshot_ref
                    and budget.budget_limit is not None
                    and math.isfinite(budget.budget_limit)
                    and budget.budget_limit >= 0.0
                    and budget.budget_limit == float(budget_limit.limit.amount)
                    and budget.currency == amount.currency
                    and budget.nominal_year == amount.nominal_year
                    and budget.currency == budget_limit.limit.currency
                    and budget.nominal_year == budget_limit.limit.nominal_year
                    and math.isclose(
                        budget.estimated_total_cost,
                        float(amount.amount) * budget.matching_count,
                        rel_tol=1e-12,
                        abs_tol=1e-9,
                    )
                    and budget.feasible == (budget.estimated_total_cost <= budget.budget_limit)
                )
                if budget_measurement_valid and budget.feasible is False:
                    issues.append(
                        CritiqueIssue(
                            issue_id=f"feasibility_budget_exhausted_{idx}",
                            category=CritiqueCategory.FEASIBILITY,
                            severity=CritiqueSeverity.BLOCKER,
                            message=(
                                f"Estimated intervention cost {budget.estimated_total_cost:.2f} "
                                f"{amount.currency} nominal {amount.nominal_year} exceeds budget "
                                f"limit {float(budget_limit.limit.amount):.2f} "
                                f"{budget_limit.limit.currency} nominal "
                                f"{budget_limit.limit.nominal_year}."
                            ),
                            location=f"policy_spec.interventions[{idx}].params",
                            suggestion="Reduce per-agent amount or tighten targeting.",
                            evidence={
                                "estimated_total_cost": budget.estimated_total_cost,
                                "budget_limit": float(budget_limit.limit.amount),
                                "currency": budget.currency,
                                "nominal_year": budget.nominal_year,
                            },
                        )
                    )
                    self._metrics.record_critic_preemptive_catch(catch_type="budget_exhausted")
                elif not budget_measurement_valid:
                    issues.append(
                        CritiqueIssue(
                            issue_id=f"feasibility_budget_unknown_{idx}",
                            category=CritiqueCategory.FEASIBILITY,
                            severity=CritiqueSeverity.WARNING,
                            message=(
                                f"Budget feasibility for intervention '{intervention.intervention_id}' "
                                "could not be established from the available amount, population, "
                                "or limit."
                            ),
                            location=f"policy_spec.interventions[{idx}].params",
                            suggestion="Keep the cost conditional until a finite, comparable estimate exists.",
                            evidence={
                                "snapshot_ref": snapshot_ref,
                                "probe_description": budget.query_description,
                                "confidence": budget.confidence,
                            },
                        )
                    )
                    self._metrics.record_critic_preemptive_catch(
                        catch_type="feasibility_budget_unknown"
                    )

        return issues

    def _norm_issues(
        self,
        bundle: TrinityBundle,
        problem_frame: ProblemFrame,
    ) -> list[CritiqueIssue]:
        if self._norm_loader is None:
            return []

        domain = self._domain(problem_frame)
        jurisdiction = self._jurisdiction(bundle, problem_frame)
        norm_pack = self._norm_loader.load_for_context(
            jurisdiction=jurisdiction,
            domain=domain,
            as_of=None,
        )
        if norm_pack is None:
            return []

        issues: list[CritiqueIssue] = []
        for prohibition in (
            norm for norm in norm_pack.norms if norm.rule_type == RuleType.PROHIBITION
        ):
            prohibition_tokens = set(self._keywords(prohibition.description))
            if not prohibition_tokens:
                continue
            for idx, intervention in enumerate(bundle.policy_spec.interventions):
                kind_tokens = set(self._keywords(intervention.kind))
                if not (kind_tokens & prohibition_tokens):
                    continue
                issues.append(
                    CritiqueIssue(
                        issue_id=f"norm_risk_{prohibition.norm_id}_{idx}",
                        category=CritiqueCategory.COMPLIANCE,
                        severity=CritiqueSeverity.WARNING,
                        message=(
                            f"Intervention '{intervention.intervention_id}' may conflict with "
                            f"prohibition '{prohibition.norm_id}'."
                        ),
                        location=f"policy_spec.interventions[{idx}]",
                        suggestion=f"Review prohibition: {prohibition.description[:180]}",
                    )
                )
                self._metrics.record_critic_preemptive_catch(catch_type="norm_prohibition")
        return issues

    def _merge_issues(
        self,
        pre_issues: Iterable[CritiqueIssue],
        inner_issues: Iterable[CritiqueIssue],
        domain: str,
    ) -> list[CritiqueIssue]:
        merged: dict[str, CritiqueIssue] = {}
        for issue in list(pre_issues) + list(inner_issues):
            signature = self._issue_signature(issue, domain=domain)
            current = merged.get(signature)
            if (
                current is None
                or _SEVERITY_ORDER[issue.severity] > _SEVERITY_ORDER[current.severity]
            ):
                merged[signature] = issue
        return list(merged.values())

    def _recompute_verdict(self, inner_verdict: str, issues: list[CritiqueIssue]) -> str:
        has_blockers = any(issue.severity == CritiqueSeverity.BLOCKER for issue in issues)
        has_unresolved_feasibility = any(
            issue.category == CritiqueCategory.FEASIBILITY
            and issue.severity == CritiqueSeverity.WARNING
            and "unknown" in issue.issue_id
            for issue in issues
        )
        has_unresolved_decision_scope = any(issue.requires_review for issue in issues)
        warning_count = sum(1 for issue in issues if issue.severity == CritiqueSeverity.WARNING)

        if has_unresolved_decision_scope:
            if inner_verdict == "REJECT" and any(
                issue.blocks_outside_review_scope for issue in issues
            ):
                return "REJECT"
            return "NEEDS_REVISION"
        if inner_verdict == "REJECT" or has_blockers:
            return "REJECT"
        if inner_verdict == "NEEDS_REVISION" or has_unresolved_feasibility or warning_count > 2:
            return "NEEDS_REVISION"
        return "APPROVE" if inner_verdict == "APPROVE" else "NEEDS_REVISION"

    def _budget_limit(
        self,
        bundle: TrinityBundle,
        problem_frame: ProblemFrame,
    ) -> _BudgetLimitAssessment:
        """Resolve one typed cap; textual budget statements remain unknown."""
        candidates = [
            constraint
            for constraint in bundle.problem_frame.hard_constraints
            if _BUDGET_CONSTRAINT_HINT.search(
                " ".join(
                    (
                        constraint.constraint_id,
                        constraint.slot_id or "",
                        *constraint.notes,
                    )
                )
            )
        ]
        if not candidates:
            if any(
                _BUDGET_CONSTRAINT_HINT.search(str(constraint))
                for constraint in problem_frame.constraints
            ):
                return _BudgetLimitAssessment(
                    None,
                    "not_established",
                    "budget_declared_only_as_untyped_text",
                )
            return _BudgetLimitAssessment(None, "not_applicable", "no_budget_cap_declared")
        if len(candidates) != 1:
            return _BudgetLimitAssessment(None, "not_established", "multiple_budget_caps")

        candidate = candidates[0]
        if candidate.operator not in {"<", "<="}:
            return _BudgetLimitAssessment(None, "not_established", "budget_operator_is_not_a_cap")
        if not isinstance(candidate.value, MoneyValue):
            return _BudgetLimitAssessment(None, "not_established", "budget_cap_is_not_typed_money")
        if (
            _finite_nonnegative_number(candidate.value.amount) is None
            or candidate.value.nominal_year is None
        ):
            return _BudgetLimitAssessment(
                None, "not_established", "budget_cap_unit_or_value_unknown"
            )
        return _BudgetLimitAssessment(candidate.value, "established")

    @staticmethod
    def _extract_amount_per_agent(params: dict[str, Any]) -> MoneyValue | None:
        values = [
            value
            for key, value in params.items()
            if any(hint in str(key).lower() for hint in _AMOUNT_PARAM_HINTS)
        ]
        if len(values) != 1 or not isinstance(values[0], MoneyValue):
            return None
        amount = values[0]
        if _finite_nonnegative_number(amount.amount) is None or amount.nominal_year is None:
            return None
        return amount

    @staticmethod
    def _selector_fields(selector: SelectorExpr) -> set[str]:
        fields: set[str] = set()
        if isinstance(selector, SelectorPredicate):
            fields.add(selector.field)
        elif isinstance(selector, SelectorNot):
            fields.update(InformedCriticAgent._selector_fields(selector.clause))
        elif isinstance(selector, (SelectorAll, SelectorAny)):
            for clause in selector.clauses:
                fields.update(InformedCriticAgent._selector_fields(clause))
        return fields

    @staticmethod
    def _keywords(text: str) -> list[str]:
        return [token for token in text.lower().replace("_", " ").split() if len(token) > 3]

    @staticmethod
    def _domain(problem_frame: ProblemFrame) -> str:
        domain = getattr(problem_frame, "domain", "general")
        return str(getattr(domain, "value", domain or "general"))

    @staticmethod
    def _jurisdiction(bundle: TrinityBundle, problem_frame: ProblemFrame) -> str:
        labels = getattr(bundle.problem_frame, "labels", None)
        if isinstance(labels, list) and labels:
            return str(labels[0])
        context = getattr(problem_frame, "context", {})
        if isinstance(context, dict) and isinstance(context.get("jurisdiction"), str):
            return str(context["jurisdiction"])
        return "default"

    @staticmethod
    def _to_bundle(ir: TrinityBundle) -> TrinityBundle:
        if isinstance(ir, TrinityBundle):
            return ir
        raise TypeError(f"Unsupported IR type for informed critique: {type(ir)}")

    @staticmethod
    def _issue_signature(issue: CritiqueIssue, *, domain: str) -> str:
        normalized_location = issue.location.replace("[", "[]") if issue.location else ""
        material = "|".join(
            [
                issue.category.value,
                issue.severity.value,
                normalized_location,
                issue.message.lower().strip(),
                domain.lower(),
            ]
        )
        return truncated_hash(material, length=24)


__all__ = ["InformedCriticAgent", "InformedCriticConfig"]
