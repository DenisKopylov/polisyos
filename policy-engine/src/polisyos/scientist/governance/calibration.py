"""Coordinate C5a calibration governance across passes, adversarial suites, and lessons.

This module evaluates candidate policies before promotion by running global and
family-scoped governance passes, executing required adversarial challenge
suites, optionally planning active disambiguation actions, and publishing
lesson cards into local search memory. It is the policy-facing governance
boundary consumed by C5b validation and leaderboard assembly.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.core.contracts.lex import ComplianceIssue, IssueSeverity
from polisyos.core.governance.passes.base import PassContext, ValidatorPass
from polisyos.core.governance.profiles import ValidationProfile
from polisyos.ir.observation.contracts import ObservationFamily
from polisyos.ir.observation.governance import (
    DEFAULT_OBSERVATION_FAMILY_POLICY_REGISTRY,
    GovernancePassMappingRegistry,
    ObservationFamilyPolicyRegistry,
)
from polisyos.scientist.governance.pass_registry import load_governance_passes
from polisyos.scientist.governance.pipeline import ValidationPipeline
from polisyos.scientist.governance.report import GovernanceReport
from polisyos.scientist.methods.backtesting import (
    ABSTRACTION_LEAKAGE_SUITE_ID,
    MULTIPLICITY_DISCLOSURE_SUITE_ID,
    STRATEGIC_GAMING_SUITE_ID,
)
from polisyos.scientist.methods.backtesting.adversarial import (
    ChallengeSuiteResult,
    run_phase_d4_challenge_suites,
)
from polisyos.scientist.methods.discovery.active import (
    ActiveDisambiguationPlan,
    ActiveDisambiguationPlanner,
    ActiveDisambiguationPlannerInput,
    DisambiguationAction,
    DisambiguationTarget,
)
from polisyos.scientist.methods.search.registry_contracts import (
    LessonRecordLocalCallable,
    publish_lesson_card,
    resolve_lesson_record_local,
)
from polisyos.scientist.methods.search.transfer_context import TransferContext


class CalibrationPassResult(BaseModel):
    """Execution summary for one governance pass within calibration review."""

    model_config = ConfigDict(extra="forbid")

    pass_id: str = Field(min_length=1)
    executed: bool = True
    estimated_cost_ms: int | None = Field(default=None, ge=0)
    duration_ms: int | None = Field(default=None, ge=0)
    issue_count: int = Field(default=0, ge=0)
    blocker_count: int = Field(default=0, ge=0)
    issues: list[ComplianceIssue] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class CalibrationFamilyGovernanceResult(BaseModel):
    """Per-observation-family governance outcome for calibration review."""

    model_config = ConfigDict(extra="forbid")

    family: ObservationFamily
    configured_pass_ids: list[str] = Field(default_factory=list)
    adversarial_aliases: list[str] = Field(default_factory=list)
    pass_results: list[CalibrationPassResult] = Field(default_factory=list)
    issues: list[ComplianceIssue] = Field(default_factory=list)
    blocker_count: int = Field(default=0, ge=0)
    trace: dict[str, Any] = Field(default_factory=dict)
    notes: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class CalibrationAdversarialResult(BaseModel):
    """Outcome of one required adversarial or challenge suite."""

    model_config = ConfigDict(extra="forbid")

    alias: str = Field(min_length=1)
    suite_id: str = Field(min_length=1)
    required: bool = False
    status: Literal["passed", "failed", "missing_inputs", "not_applicable"]
    issues: list[ComplianceIssue] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    suite_result: dict[str, Any] | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class PredictiveLessonSelection(BaseModel):
    """Select a scoped candidate-only lesson based on a persisted prediction reassessment."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    evidence_ref: ArtifactRef
    prior_lesson_ref: ArtifactRef | None = None
    context: TransferContext


class CalibrationGovernanceInput(BaseModel):
    """Inputs required to run calibration governance over a candidate policy.

    `pass_state` must already contain the state keys expected by the selected
    governance passes (for example metrics, fairness summaries, or citation
    reports), and `candidate_ref`/`artifacts_index` provide the persisted
    artifacts that adversarial suites and lesson publishing can dereference.
    """

    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    run_id: str = Field(min_length=1)
    observation_families: list[ObservationFamily] = Field(default_factory=list, min_length=1)
    profile: ValidationProfile
    pass_state: dict[str, Any] = Field(default_factory=dict)
    candidate_ref: ArtifactRef
    artifacts_index: dict[str, ArtifactRef] = Field(default_factory=dict)
    params: dict[str, Any] = Field(default_factory=dict)
    selection_metadata: dict[str, Any] | None = None
    lesson_registry: object | None = None
    predictive_lesson: PredictiveLessonSelection | None = None
    active_disambiguation_input: ActiveDisambiguationPlannerInput | None = None


class CalibrationGovernanceReport(BaseModel):
    """Top-level report returned by the calibration governance runner.

    The report preserves global/family pass diagnostics, adversarial challenge
    outcomes, optional active-disambiguation actions, and the resolved verdict
    that C5b promotion scoring consumes.
    """

    model_config = ConfigDict(extra="forbid")

    verdict: Literal["approve", "needs_revision", "reject", "human_gate"]
    global_results: list[CalibrationPassResult] = Field(default_factory=list)
    family_results: list[CalibrationFamilyGovernanceResult] = Field(default_factory=list)
    adversarial_results: list[CalibrationAdversarialResult] = Field(default_factory=list)
    issues: list[ComplianceIssue] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    lesson_card_ref: ArtifactRef | None = None
    active_disambiguation_targets: list[DisambiguationTarget] = Field(default_factory=list)
    active_disambiguation_actions: list[DisambiguationAction] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)

    def resolved_verdict(self) -> Literal["approve", "needs_revision", "reject", "human_gate"]:
        """Compute the effective verdict from the collected issues."""

        if any(issue.code == "HUMAN_REVIEW_REQUESTED" for issue in self.issues):
            return "human_gate"
        if any(issue.severity == IssueSeverity.BLOCKER for issue in self.issues):
            return "reject"
        if self.issues:
            return "needs_revision"
        return "approve"

    def to_governance_report(self) -> GovernanceReport:
        """Project the calibration-specific report into the generic governance format."""

        return GovernanceReport(
            verdict=self.resolved_verdict(),
            issues=[issue.model_dump(mode="json") for issue in self.issues],
            notes=list(self.notes),
        )


class CalibrationAdversarialSuiteRegistry(BaseModel):
    """Registry mapping governance-pass aliases to challenge-suite ids.

    Family policies express adversarial requirements through aliases such as
    `strategic_gaming_adversarial`; this registry resolves each alias to the
    concrete Phase D4 challenge suite that must be executed.
    """

    model_config = ConfigDict(extra="forbid")

    suite_aliases: dict[str, str] = Field(default_factory=dict)

    def suite_id_for(self, alias: str) -> str | None:
        """Return the registered challenge-suite id for a governance alias."""

        return self.suite_aliases.get(alias)

    def is_alias(self, alias: str) -> bool:
        """Return whether a configured pass id is an adversarial-suite alias."""

        return alias in self.suite_aliases

    @classmethod
    def default(cls) -> CalibrationAdversarialSuiteRegistry:
        """Build the default alias map used by policy calibration governance."""

        return cls(
            suite_aliases={
                "strategic_gaming_adversarial": STRATEGIC_GAMING_SUITE_ID,
                "multiplicity_disclosure_adversarial": MULTIPLICITY_DISCLOSURE_SUITE_ID,
                "abstraction_leakage_adversarial": ABSTRACTION_LEAKAGE_SUITE_ID,
            }
        )


class LessonCardPublisher:
    """Publish calibration-governance outcomes into the local lesson registry.

    Successful verdicts become reusable positive lessons; blockers and warnings
    become failure lessons with remediation hints so future candidate search can
    avoid repeating rejected patterns.
    """

    def publish(
        self,
        bundle: CalibrationGovernanceInput,
        report: CalibrationGovernanceReport,
        *,
        record_local: LessonRecordLocalCallable | None = None,
    ) -> ArtifactRef | None:
        """Write a local lesson card when the bundle exposes a lesson registry."""

        from polisyos.scientist.methods.search.lessons import (
            LessonCard,
            LessonKind,
            LessonRegistry,
            LessonTrustLevel,
        )
        from polisyos.scientist.methods.search.transfer_context import resolve_transfer_context

        if (selection := bundle.predictive_lesson) is not None:
            if type(bundle.lesson_registry) is not LessonRegistry:
                raise TypeError("selected predictive lesson requires the stock lesson registry")
            context = resolve_transfer_context(
                transfer_context=selection.context, run_id=bundle.run_id
            )
            return bundle.lesson_registry.record_predictive_assessment(
                selection.evidence_ref,
                candidate_ref=bundle.candidate_ref,
                prior_lesson_ref=selection.prior_lesson_ref,
                context=context,
            )

        selected_record_local = record_local
        if selected_record_local is None:
            selected_record_local = resolve_lesson_record_local(bundle.lesson_registry)
        if selected_record_local is None:
            return None

        verdict = report.resolved_verdict()
        kind = LessonKind.SUCCESS if verdict == "approve" else LessonKind.FAILURE
        failed_pass_ids = sorted({issue.pass_id for issue in report.issues if issue.pass_id})
        suite_ids = [
            result.suite_id
            for result in report.adversarial_results
            if result.status != "not_applicable"
        ]
        metadata = {
            "run_id": bundle.run_id,
            "observation_families": [family.value for family in bundle.observation_families],
            "failed_pass_ids": failed_pass_ids,
            "suite_ids": suite_ids,
            "verdict": verdict,
            "candidate_ref": bundle.candidate_ref.model_dump(mode="json"),
            "artifacts_index": {
                key: ref.model_dump(mode="json") for key, ref in bundle.artifacts_index.items()
            },
            **dict(report.metadata),
        }
        remediation = next(
            (issue.suggestion for issue in report.issues if issue.suggestion),
            None,
        )
        lesson_context = resolve_transfer_context(
            run_id=bundle.run_id,
            task_family="policy",
        )
        card = LessonCard(
            kind=kind,
            summary=(
                f"Calibration governance completed with verdict '{verdict}' "
                f"for {len(bundle.observation_families)} observation families."
            ),
            failure_type=(
                "calibration_governance_success"
                if verdict == "approve"
                else f"calibration_governance_{verdict}"
            ),
            stage_name="calibration_governance",
            fidelity_level=0,
            candidate_hash=str(bundle.candidate_ref.artifact_id),
            source_run_id=bundle.run_id,
            confidence=1.0 if verdict == "approve" else 0.75,
            trust_level=LessonTrustLevel.LOCAL,
            task_family=lesson_context.task_family,
            domain=lesson_context.domain,
            tags=[family.value for family in bundle.observation_families],
            remediation_hint=remediation,
            trace_refs=list(report.metadata.get("execution_sequence", [])),
            metadata=metadata,
        )
        return publish_lesson_card(selected_record_local, card, context=lesson_context)


class ActiveDisambiguationIntegration:
    """Bridge calibration governance to the active-disambiguation planner.

    The wrapper keeps planner wiring optional while exposing a stable `plan()`
    entrypoint that can emit follow-up evidence collection actions after pass
    diagnostics reveal ambiguous observational gaps.
    """

    def __init__(self, planner: ActiveDisambiguationPlanner | None = None) -> None:
        self._planner = planner or ActiveDisambiguationPlanner()

    def plan(
        self,
        planner_input: ActiveDisambiguationPlannerInput | None,
    ) -> ActiveDisambiguationPlan | None:
        """Return a disambiguation plan when planner input is available."""

        if planner_input is None:
            return None
        return self._planner.plan(planner_input)


@dataclass(frozen=True)
class _ScopeRunResult:
    pass_results: list[CalibrationPassResult]
    issues: list[ComplianceIssue]
    blocker_count: int
    trace: dict[str, Any]
    executed_pass_ids: list[str]


class CalibrationGovernanceRunner:
    """Runner that executes the calibration-governance stack.

    The runner evaluates global passes, family-scoped passes, required
    adversarial suites, and optional active disambiguation, then assembles a
    promotion-oriented governance report and lesson card.
    """

    def __init__(
        self,
        *,
        passes: Sequence[ValidatorPass] | None = None,
        policy_registry: ObservationFamilyPolicyRegistry | None = None,
        mapping_registry: GovernancePassMappingRegistry | None = None,
        adversarial_suite_registry: CalibrationAdversarialSuiteRegistry | None = None,
        lesson_publisher: LessonCardPublisher | None = None,
        active_disambiguation_integration: ActiveDisambiguationIntegration | None = None,
    ) -> None:
        self._passes = list(passes or load_governance_passes())
        self._pass_lookup = {validator.pass_id: validator for validator in self._passes}
        self._pipeline = ValidationPipeline(self._passes)
        self._policy_registry = policy_registry or DEFAULT_OBSERVATION_FAMILY_POLICY_REGISTRY
        self._mapping_registry = (
            mapping_registry
            or GovernancePassMappingRegistry.from_policy_registry(self._policy_registry)
        )
        self._adversarial_suite_registry = (
            adversarial_suite_registry or CalibrationAdversarialSuiteRegistry.default()
        )
        self._lesson_publisher = lesson_publisher or LessonCardPublisher()
        self._active_disambiguation_integration = (
            active_disambiguation_integration or ActiveDisambiguationIntegration()
        )

    def run(self, bundle: CalibrationGovernanceInput) -> CalibrationGovernanceReport:
        """Run calibration governance for the supplied candidate bundle.

        Args:
            bundle: Candidate artifact refs, pass state, profile thresholds,
                observation families, and optional lesson/disambiguation hooks.

        Returns:
            `CalibrationGovernanceReport` with the resolved verdict, pass traces,
            adversarial outcomes, optional lesson refs, and planned follow-up
            actions.
        """

        record_local = resolve_lesson_record_local(bundle.lesson_registry)
        families = _ordered_families(bundle.observation_families)
        execution_sequence: list[str] = []
        global_results, family_results, adversarial_results = [], [], []
        issues: list[ComplianceIssue] = []
        notes: list[str] = []
        short_circuited = False

        global_scope = self._run_scope(
            run_id=bundle.run_id,
            profile=bundle.profile,
            pass_ids=list(self._mapping_registry.global_mandatory_passes),
            pass_state=dict(bundle.pass_state),
        )
        global_results.extend(global_scope.pass_results)
        issues.extend(global_scope.issues)
        execution_sequence.extend(f"global:{pass_id}" for pass_id in global_scope.executed_pass_ids)
        if global_scope.blocker_count > 0 and bundle.profile.short_circuit_on_blocker:
            short_circuited = True

        configured_family_aliases: dict[ObservationFamily, list[str]] = {}
        if not short_circuited:
            for family in families:
                configured_pass_ids = self._mapping_registry.for_family(family)
                adversarial_aliases = [
                    pass_id
                    for pass_id in configured_pass_ids
                    if self._adversarial_suite_registry.is_alias(pass_id)
                ]
                configured_family_aliases[family] = adversarial_aliases
                scope = self._run_scope(
                    run_id=bundle.run_id,
                    profile=bundle.profile,
                    pass_ids=configured_pass_ids,
                    pass_state={**bundle.pass_state, "observation_family": family.value},
                )
                family_results.append(
                    CalibrationFamilyGovernanceResult(
                        family=family,
                        configured_pass_ids=configured_pass_ids,
                        adversarial_aliases=adversarial_aliases,
                        pass_results=scope.pass_results,
                        issues=scope.issues,
                        blocker_count=scope.blocker_count,
                        trace=scope.trace,
                    )
                )
                issues.extend(scope.issues)
                execution_sequence.extend(
                    f"{family.value}:{pass_id}" for pass_id in scope.executed_pass_ids
                )
                if scope.blocker_count > 0 and bundle.profile.short_circuit_on_blocker:
                    short_circuited = True
                    break

        if not short_circuited:
            adversarial_outcome = self._run_adversarial(bundle, configured_family_aliases)
            adversarial_results.extend(adversarial_outcome.results)
            issues.extend(adversarial_outcome.issues)
            notes.extend(adversarial_outcome.notes)
            execution_sequence.extend(adversarial_outcome.execution_sequence)

        active_disambiguation_plan = self._active_disambiguation_integration.plan(
            bundle.active_disambiguation_input
        )
        if active_disambiguation_plan is None:
            notes.append("active_disambiguation:not_requested")
            active_targets: list[DisambiguationTarget] = []
            active_actions: list[DisambiguationAction] = []
        else:
            notes.append(f"active_disambiguation:{active_disambiguation_plan.status}")
            active_targets = list(active_disambiguation_plan.targets)
            active_actions = list(active_disambiguation_plan.actions)

        report = CalibrationGovernanceReport(
            verdict="approve",
            global_results=global_results,
            family_results=family_results,
            adversarial_results=adversarial_results,
            issues=issues,
            notes=notes,
            active_disambiguation_targets=active_targets,
            active_disambiguation_actions=active_actions,
            metadata={
                "execution_sequence": execution_sequence,
                "short_circuited": short_circuited,
                "observation_families": [family.value for family in families],
                "global_mandatory_passes": list(self._mapping_registry.global_mandatory_passes),
            },
        )
        report = report.model_copy(update={"verdict": report.resolved_verdict()})
        lesson_card_ref = self._lesson_publisher.publish(bundle, report, record_local=record_local)
        if lesson_card_ref is not None:
            report = report.model_copy(update={"lesson_card_ref": lesson_card_ref})
        return report

    def _run_scope(
        self,
        *,
        run_id: str,
        profile: ValidationProfile,
        pass_ids: list[str],
        pass_state: dict[str, Any],
    ) -> _ScopeRunResult:
        real_pass_ids = [
            pass_id
            for pass_id in pass_ids
            if not self._adversarial_suite_registry.is_alias(pass_id)
        ]
        missing_pass_ids = [
            pass_id for pass_id in real_pass_ids if pass_id not in self._pass_lookup
        ]
        issues = [
            ComplianceIssue(
                pass_id=pass_id,
                path=["governance", "pass_registry", pass_id],
                message=f"Configured governance pass '{pass_id}' is unavailable.",
                severity=IssueSeverity.BLOCKER,
                code="GOVERNANCE_PASS_UNAVAILABLE",
                suggestion="Register the pass in scientist.governance.pass_entrypoints.",
            )
            for pass_id in missing_pass_ids
        ]
        selected_pass_ids = [pass_id for pass_id in real_pass_ids if pass_id in self._pass_lookup]
        trace_dict: dict[str, Any] = {}
        if selected_pass_ids:
            effective_profile = ValidationProfile(
                level=profile.level,
                pass_ids=frozenset(selected_pass_ids),
                thresholds=dict(profile.thresholds),
                short_circuit_on_blocker=profile.short_circuit_on_blocker,
            )
            pass_ctx = PassContext(
                ir=None,
                state=pass_state,
                registry_bundle=None,
                profile=effective_profile,
                run_id=run_id,
            )
            pipeline_issues, trace = self._pipeline.validate(pass_ctx, effective_profile)
            issues.extend(pipeline_issues)
            trace_dict = trace.to_dict()
        else:
            trace_dict = {
                "run_id": run_id,
                "profile": profile.level.value,
                "short_circuited": False,
                "spans": [],
            }

        span_by_id = {
            str(span["pass_id"]): span
            for span in trace_dict.get("spans", [])
            if isinstance(span, dict) and span.get("pass_id")
        }
        pass_results: list[CalibrationPassResult] = []
        for pass_id in selected_pass_ids:
            span = span_by_id.get(pass_id)
            pass_issues = [issue for issue in issues if issue.pass_id == pass_id]
            pass_results.append(
                CalibrationPassResult(
                    pass_id=pass_id,
                    executed=span is not None,
                    estimated_cost_ms=self._pass_lookup[pass_id].estimated_cost_ms,
                    duration_ms=None if span is None else span.get("duration_ms"),
                    issue_count=len(pass_issues),
                    blocker_count=sum(
                        1 for issue in pass_issues if issue.severity == IssueSeverity.BLOCKER
                    ),
                    issues=pass_issues,
                    metadata={
                        "skipped_due_to_short_circuit": (
                            span is None and bool(trace_dict.get("short_circuited"))
                        )
                    },
                )
            )
        for pass_id in missing_pass_ids:
            pass_results.append(
                CalibrationPassResult(
                    pass_id=pass_id,
                    executed=False,
                    issue_count=1,
                    blocker_count=1,
                    issues=[issue for issue in issues if issue.pass_id == pass_id],
                    metadata={"missing_validator": True},
                )
            )

        blocker_count = sum(1 for issue in issues if issue.severity == IssueSeverity.BLOCKER)
        executed_pass_ids = [
            str(span["pass_id"])
            for span in trace_dict.get("spans", [])
            if isinstance(span, dict) and span.get("pass_id")
        ]
        return _ScopeRunResult(
            pass_results=pass_results,
            issues=issues,
            blocker_count=blocker_count,
            trace=trace_dict,
            executed_pass_ids=executed_pass_ids,
        )

    def _run_adversarial(
        self,
        bundle: CalibrationGovernanceInput,
        configured_family_aliases: dict[ObservationFamily, list[str]],
    ) -> _AdversarialOutcome:
        required = {
            "multiplicity_disclosure_adversarial": True,
            "strategic_gaming_adversarial": (
                any(
                    "strategic_gaming_adversarial" in aliases
                    for aliases in configured_family_aliases.values()
                )
                or any(
                    self._policy_registry.for_family(family).requires_strategic_response_check
                    for family in configured_family_aliases
                )
            ),
            "abstraction_leakage_adversarial": _uses_abstraction(bundle),
        }
        store = bundle.pass_state.get("_store")
        if store is None:
            suite_results: list[ChallengeSuiteResult] = []
            warnings = ["adversarial_suite_store_missing"]
        else:
            suite_results, warnings = run_phase_d4_challenge_suites(
                store=store,
                run_id=bundle.run_id,
                loop_id=str(bundle.params.get("loop_id") or "calibration_governance"),
                candidate_ref=bundle.candidate_ref,
                params=bundle.params,
                artifacts_index=bundle.artifacts_index,
                selection_metadata=bundle.selection_metadata,
            )
        results_by_suite = {result.suite_id: result for result in suite_results}
        suite_bindings = list(self._adversarial_suite_registry.suite_aliases.items())
        # D.4 also discovers abstraction use while reading the selected solver
        # evidence. Family defaults and optional indices cannot override it.
        if ABSTRACTION_LEAKAGE_SUITE_ID in results_by_suite:
            required["abstraction_leakage_adversarial"] = True
            # A custom mapping may impose another check for this obligation.
            # Preserve that check and evaluate both distinct (alias, suite) pairs.
            observed = ("abstraction_leakage_adversarial", ABSTRACTION_LEAKAGE_SUITE_ID)
            if observed not in suite_bindings:
                suite_bindings.append(observed)

        adversarial_results: list[CalibrationAdversarialResult] = []
        issues: list[ComplianceIssue] = []
        execution_sequence: list[str] = []
        for alias, suite_id in suite_bindings:
            suite_result = results_by_suite.get(suite_id)
            is_required = bool(required.get(alias, False))
            if suite_result is None:
                status: Literal["passed", "failed", "missing_inputs", "not_applicable"]
                status = "missing_inputs" if is_required else "not_applicable"
                result_issues = []
                if is_required:
                    result_issues.append(_adversarial_missing_issue(alias, suite_id))
                    issues.extend(result_issues)
                adversarial_results.append(
                    CalibrationAdversarialResult(
                        alias=alias,
                        suite_id=suite_id,
                        required=is_required,
                        status=status,
                        issues=result_issues,
                        warnings=list(warnings),
                    )
                )
                continue

            execution_sequence.append(f"adversarial:{alias}")
            failed = not suite_result.benchmark_evaluation.promotable
            result_issues = []
            if failed and is_required:
                result_issues.append(_adversarial_failure_issue(alias, suite_result))
                issues.extend(result_issues)
            adversarial_results.append(
                CalibrationAdversarialResult(
                    alias=alias,
                    suite_id=suite_id,
                    required=is_required,
                    status="failed" if failed else "passed",
                    issues=result_issues,
                    warnings=list(warnings),
                    suite_result=_challenge_suite_payload(suite_result),
                )
            )

        return _AdversarialOutcome(
            results=adversarial_results,
            issues=issues,
            notes=list(warnings),
            execution_sequence=execution_sequence,
        )


@dataclass(frozen=True)
class _AdversarialOutcome:
    results: list[CalibrationAdversarialResult]
    issues: list[ComplianceIssue]
    notes: list[str]
    execution_sequence: list[str]


def _ordered_families(families: Sequence[ObservationFamily]) -> list[ObservationFamily]:
    seen = {family for family in families}
    return [family for family in ObservationFamily if family in seen]


def _uses_abstraction(bundle: CalibrationGovernanceInput) -> bool:
    if bool(bundle.params.get("uses_abstraction")):
        return True
    if bundle.params.get("abstraction_preservation_type") is not None:
        return True
    if bundle.params.get("abm_alignment_warnings") is not None:
        return True
    return any(
        key in bundle.artifacts_index
        for key in {"abstraction_certificate_ref", "finite_state_abstraction_map_ref"}
    )


def _challenge_suite_payload(result: ChallengeSuiteResult) -> dict[str, Any]:
    return {
        "suite_id": result.suite_id,
        "suite_version": result.suite_version,
        "runtime_split_type": result.runtime_split_type.value,
        "benchmark_evaluation": result.benchmark_evaluation.model_dump(mode="json"),
        "stress_test_report": (
            None
            if result.stress_test_report is None
            else result.stress_test_report.model_dump(mode="json")
        ),
        "warnings": list(result.warnings),
    }


def _adversarial_missing_issue(alias: str, suite_id: str) -> ComplianceIssue:
    return ComplianceIssue(
        pass_id=alias,
        path=["adversarial", alias],
        message=f"Required adversarial suite '{suite_id}' is missing required inputs.",
        severity=IssueSeverity.BLOCKER,
        code="ADVERSARIAL_SUITE_MISSING_INPUTS",
        suggestion="Provide the artifacts or summary payload needed by the calibration challenge suite.",
    )


def _adversarial_failure_issue(
    alias: str,
    suite_result: ChallengeSuiteResult,
) -> ComplianceIssue:
    return ComplianceIssue(
        pass_id=alias,
        path=["adversarial", alias],
        message=f"Required adversarial suite '{suite_result.suite_id}' failed promotion guardrails.",
        severity=IssueSeverity.BLOCKER,
        code="ADVERSARIAL_SUITE_FAILED",
        suggestion="Review the suite diagnostics and repair the calibration before promotion.",
        input_value=suite_result.suite_id,
    )


__all__ = [
    "ActiveDisambiguationIntegration",
    "CalibrationAdversarialResult",
    "CalibrationAdversarialSuiteRegistry",
    "CalibrationFamilyGovernanceResult",
    "CalibrationGovernanceInput",
    "CalibrationGovernanceReport",
    "CalibrationGovernanceRunner",
    "CalibrationPassResult",
    "LessonCardPublisher",
]
