"""Reconstruct observed policy and compare candidate changes on the same cases."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from itertools import combinations
from typing import TYPE_CHECKING, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from polisyos.common.canonical_profile import CanonicalProfileRefusalError
from polisyos.core.artifacts import (
    ArtifactIntegrityError,
    ArtifactRef,
    ArtifactUnavailableError,
    FileSystemCAS,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    input_ref_from_artifact_ref,
)
from polisyos.scientist.policy_design.current_policy_inputs import (
    CurrentPolicyTrust,
    PolicyComparisonError,
    PolicyDeliveryJournal,
    PolicyDeliveryRecord,
    PolicyInputArtifact,
    PolicyMeasurement,
    PolicyPopulation,
    PolicyPopulationCase,
    PolicyProcess,
    PolicyRuleCatalog,
    PolicyRuleEdition,
    PolicyRuleRevision,
    PolicySlice,
    Stage,
    Text,
    load_current_policy_catalog,
    load_current_policy_rule,
    load_policy_input,
    select_current_policy_rule,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

_STAGES: tuple[Stage, ...] = ("intake", "eligibility", "delivery")
_RULE_VERSION = "current-policy-comparison.v1"


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PolicyStageChange(_Model):
    """A candidate maximum wait for one stage and a selected part of the roster."""

    stage: Stage
    maximum_wait_days: int = Field(ge=0, le=3650)
    district: Text | None = None
    group: Text | None = None
    channel: Text | None = None

    def applies(self, scope: PolicySlice) -> bool:
        """Check every supplied coordinate against the case's joint scope."""
        return all(
            selected is None or selected == getattr(scope, name)
            for name, selected in (
                ("district", self.district),
                ("group", self.group),
                ("channel", self.channel),
            )
        )


class PolicyVariant(_Model):
    """An editable candidate against the exact observed-practice basis."""

    variant_id: Text
    label: Text
    starts_on: date
    stage_change: PolicyStageChange | None = None
    proposed_rule_ref: ArtifactRef | None = None

    @model_validator(mode="after")
    def _has_material_or_editorial_input(self) -> Self:
        if self.stage_change is None and self.proposed_rule_ref is None:
            raise ValueError("current_policy_empty_candidate")
        return self


class CurrentPolicyComparisonRequest(_Model):
    """Select immutable sources, effective and knowledge cutoffs, and candidate edits."""

    profile: Text
    case_id: Text
    catalog_ref: ArtifactRef
    current_rule_ref: ArtifactRef
    process_ref: ArtifactRef
    population_ref: ArtifactRef
    journal_ref: ArtifactRef
    measurement_ref: ArtifactRef
    effective_on: date
    known_on: date
    horizon_on: date
    variants: tuple[PolicyVariant, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _comparison_scope(self) -> Self:
        ids = [variant.variant_id for variant in self.variants]
        if len(ids) != len(set(ids)) or "continue_practice" in ids:
            raise ValueError("current_policy_variant_id_conflict")
        if self.horizon_on < self.effective_on or any(
            variant.starts_on > self.horizon_on for variant in self.variants
        ):
            raise ValueError("current_policy_comparison_horizon_invalid")
        return self


class PolicyRate(_Model):
    """Report a fraction with exact denominator and its evidentiary grade."""

    numerator: int = Field(ge=0)
    denominator: int = Field(ge=0)
    value: Decimal | None
    basis: Literal["complete_local", "covered_cases_only", "population_lower_bound", "unavailable"]


class PolicyOutcome(_Model):
    """A single run's eligibility, observed coverage, and delivery measures."""

    population_cases: int
    evidenced_cases: int
    eligible_by_rule: int
    registered: int
    admitted: int
    completed: int
    completed_per_registered: PolicyRate
    completed_per_population: PolicyRate


class PolicySliceOutcome(_Model):
    """Keep outcomes for the actual subgroup and channel visible."""

    scope: PolicySlice
    outcome: PolicyOutcome


class PolicyQueueContrast(_Model):
    """Measured difference between districts at a matched process stage and slice."""

    stage: Stage
    group: Text
    channel: Text
    first_district: Text
    second_district: Text
    first_event_pairs: int
    second_event_pairs: int
    first_mean_days: Decimal
    second_mean_days: Decimal
    first_open_cases: int
    second_open_cases: int
    comparable_scope: bool


class PolicyDiagnosisHypothesis(_Model):
    """A candidate explanation and a concrete discriminator for further evidence."""

    mechanism: Literal["rule_design", "process_delivery", "measurement"]
    evidence: Text
    competing_explanation: Text
    discriminating_observation: Text


class PolicyCaseTransition(_Model):
    """Exact changes in eligibility or observed/modelled stages for one scoped case."""

    case_id: Text
    scope: PolicySlice
    before_rule_eligible: bool
    after_rule_eligible: bool
    before: PolicyDeliveryRecord
    after: PolicyDeliveryRecord


class PolicyScenarioOutcome(_Model):
    """A bounded comparison arm with exact rule, version, effects and role action."""

    variant_id: Text
    label: Text
    disposition: Literal[
        "observed_practice",
        "process_candidate",
        "normative_candidate",
        "combined_candidate",
        "editorial_only",
    ]
    rule_ref: ArtifactRef
    rule_revision: Text
    rule_text: Text
    starts_on: date | None
    horizon_on: date
    stage_change: PolicyStageChange | None
    previous_stage_planned_days: int | None
    groups_added: tuple[str, ...]
    groups_removed: tuple[str, ...]
    actuation_before: Decimal
    actuation_after: Decimal
    process_revision: Text
    measurement_version: Text
    next_action_roles: tuple[Text, ...]
    next_action: Text | None
    outcome: PolicyOutcome
    scoped_outcomes: tuple[PolicySliceOutcome, ...]
    altered_cases: tuple[PolicyCaseTransition, ...]


class PolicyComparison(PolicyInputArtifact):
    """A reproducible local diagnostic and decision-support record."""

    ARTIFACT_KIND = "scientist.current_policy_comparison"
    ARTIFACT_SCHEMA_NAME = "polisyos.scientist.policy_design.PolicyComparison"

    rule_version: Literal["current-policy-comparison.v1"] = _RULE_VERSION
    authority_purpose: Literal["local_diagnostic_and_candidate_comparison"] = (
        "local_diagnostic_and_candidate_comparison"
    )
    may_not_use_for: tuple[str, ...]
    request: CurrentPolicyComparisonRequest
    current_rule: PolicyRuleRevision
    known_editions: tuple[PolicyRuleEdition, ...]
    process: PolicyProcess
    journal_revision: Text
    population_revision: Text
    measurement: PolicyMeasurement
    observed_through: date
    journal_known_on: date
    missing_slices: tuple[PolicySlice, ...]
    findings: tuple[str, ...]
    queue_contrasts: tuple[PolicyQueueContrast, ...]
    hypotheses: tuple[PolicyDiagnosisHypothesis, ...]
    scenarios: tuple[PolicyScenarioOutcome, ...]


class CurrentPolicyComparisonRead(_Model):
    """Freshly recomputed comparison or its scope and provenance failure."""

    status: Literal["available", "limited", "inapplicable"]
    comparison_ref: ArtifactRef
    reasons: tuple[str, ...] = ()
    comparison: PolicyComparison | None = None


@dataclass(frozen=True)
class _Inputs:
    catalog: PolicyRuleCatalog
    rule: PolicyRuleRevision
    process: PolicyProcess
    population: PolicyPopulation
    journal: PolicyDeliveryJournal
    measurement: PolicyMeasurement


@dataclass(frozen=True)
class _Case:
    population: PolicyPopulationCase
    delivery: PolicyDeliveryRecord | None
    rule_eligible: bool


def _read_basis(
    store: FileSystemCAS, request: CurrentPolicyComparisonRequest, trust: CurrentPolicyTrust
) -> _Inputs:
    catalog = load_current_policy_catalog(store, request.catalog_ref, trust=trust)
    edition = select_current_policy_rule(
        catalog, effective_on=request.effective_on, known_on=request.known_on
    )
    if edition is None or edition.rule_ref != request.current_rule_ref:
        raise PolicyComparisonError("current_policy_claimed_edition_inapplicable")
    basis = _Inputs(
        catalog=catalog,
        rule=load_current_policy_rule(store, edition.rule_ref),
        process=load_policy_input(store, PolicyProcess, request.process_ref),
        population=load_policy_input(store, PolicyPopulation, request.population_ref),
        journal=load_policy_input(store, PolicyDeliveryJournal, request.journal_ref),
        measurement=load_policy_input(store, PolicyMeasurement, request.measurement_ref),
    )
    cases = {
        catalog.case_id,
        basis.rule.case_id,
        basis.process.case_id,
        basis.population.case_id,
        basis.journal.case_id,
        basis.measurement.case_id,
    }
    if cases != {request.case_id}:
        raise PolicyComparisonError("current_policy_input_case_mismatch")
    return basis


def _effective_cases(
    basis: _Inputs, request: CurrentPolicyComparisonRequest
) -> tuple[tuple[_Case, ...], tuple[str, ...]]:
    findings = []
    if basis.journal.known_on > request.known_on:
        findings.append("journal_not_available_at_knowledge_cutoff")
    if basis.journal.measurement_version != basis.measurement.version:
        findings.append("journal_measurement_version_incomparable")
    cutoff = min(basis.journal.observed_through, request.effective_on)
    arrivals = {case.case_id: case for case in basis.population.cases}
    by_case = {} if findings else {row.case_id: row for row in basis.journal.records}
    if set(by_case) - arrivals.keys():
        raise PolicyComparisonError("current_policy_journal_case_outside_population")
    cases = []
    for case in basis.population.cases:
        if case.arrived_on > request.effective_on:
            continue
        delivery = by_case.get(case.case_id)
        if delivery is not None and delivery.registered_on is not None:
            if delivery.registered_on < case.arrived_on:
                raise PolicyComparisonError("current_policy_registration_before_arrival")
        delivery = (
            _at_cutoff(delivery, cutoff)
            if delivery is not None and case.arrived_on <= cutoff
            else None
        )
        cases.append(_Case(case, delivery, case.scope.group in basis.rule.eligible_groups))
    if not cases:
        findings.append("source_population_empty_at_effective_cutoff")
    if any(case.delivery is None for case in cases):
        findings.append("delivery_coverage_incomplete")
    if any(
        case.delivery and case.delivery.admitted_on and not case.rule_eligible for case in cases
    ):
        findings.append("observed_admission_outside_selected_rule")
    if _delivery_crosses_rule_edition(cases, basis.catalog, request):
        findings.append("delivery_observations_span_other_rule_edition")
    if cutoff < request.effective_on:
        findings.append("observation_cutoff_precedes_effective_cutoff")
    if request.horizon_on > request.effective_on:
        findings.append("scenario_future_delivery_uses_described_process_assumptions")
    return tuple(cases), tuple(findings)


def _delivery_crosses_rule_edition(
    cases: Sequence[_Case],
    catalog: PolicyRuleCatalog,
    request: CurrentPolicyComparisonRequest,
) -> bool:
    observed_decision_days = {
        event
        for case in cases
        if case.delivery is not None
        for event in (case.delivery.registered_on, case.delivery.admitted_on)
        if event is not None
    }
    for day in observed_decision_days:
        observed_edition = select_current_policy_rule(
            catalog, effective_on=day, known_on=request.known_on
        )
        if observed_edition is None or observed_edition.rule_ref != request.current_rule_ref:
            return True
    return False


def _stage_events(record: PolicyDeliveryRecord) -> tuple[date | None, ...]:
    return record.registered_on, record.admitted_on, record.completed_on


def _at_cutoff(record: PolicyDeliveryRecord, cutoff: date) -> PolicyDeliveryRecord:
    return _record(
        record.case_id,
        tuple(day if day is not None and day <= cutoff else None for day in _stage_events(record)),
    )


def _record(case_id: str, events: Sequence[date | None]) -> PolicyDeliveryRecord:
    return PolicyDeliveryRecord(
        case_id=case_id, registered_on=events[0], admitted_on=events[1], completed_on=events[2]
    )


def _ratio(numerator: int, denominator: int) -> Decimal | None:
    if denominator == 0:
        return None
    with localcontext() as context:
        context.prec = 24
        return (Decimal(numerator) / Decimal(denominator)).quantize(
            Decimal("0.000001"), rounding=ROUND_HALF_EVEN
        )


def _outcome(cases: Sequence[_Case]) -> PolicyOutcome:
    delivery = [case.delivery for case in cases if case.delivery is not None]
    registered = sum(row.registered_on is not None for row in delivery)
    admitted = sum(row.admitted_on is not None for row in delivery)
    completed = sum(row.completed_on is not None for row in delivery)
    complete = bool(cases) and len(delivery) == len(cases)
    return PolicyOutcome(
        population_cases=len(cases),
        evidenced_cases=len(delivery),
        eligible_by_rule=sum(case.rule_eligible for case in cases),
        registered=registered,
        admitted=admitted,
        completed=completed,
        completed_per_registered=PolicyRate(
            numerator=completed,
            denominator=registered,
            value=_ratio(completed, registered),
            basis=(
                "unavailable"
                if not registered
                else "complete_local"
                if complete
                else "covered_cases_only"
            ),
        ),
        completed_per_population=PolicyRate(
            numerator=completed,
            denominator=len(cases),
            value=_ratio(completed, len(cases)) if delivery else None,
            basis=(
                "unavailable"
                if not delivery
                else "complete_local"
                if complete
                else "population_lower_bound"
            ),
        ),
    )


def _scope_key(scope: PolicySlice) -> tuple[str, str, str]:
    return scope.district, scope.group, scope.channel


def _by_scope(cases: Sequence[_Case]) -> dict[PolicySlice, list[_Case]]:
    scopes: dict[PolicySlice, list[_Case]] = defaultdict(list)
    for case in cases:
        scopes[case.population.scope].append(case)
    return scopes


def _stage_delays(cases: Sequence[_Case], stage: Stage) -> tuple[list[int], int]:
    i = _STAGES.index(stage)
    delays = []
    waiting = 0
    for case in cases:
        if case.delivery is None:
            continue
        events = _stage_events(case.delivery)
        start = case.population.arrived_on if i == 0 else events[i - 1]
        end = events[i]
        if start is not None:
            if end is None:
                waiting += 1
            else:
                delays.append((end - start).days)
    return delays, waiting


def _queue_contrasts(
    cases: Sequence[_Case], *, comparable_rule: bool
) -> tuple[PolicyQueueContrast, ...]:
    by_scope = _by_scope(cases)
    by_group_channel: dict[tuple[str, str], list[PolicySlice]] = defaultdict(list)
    for scope in sorted(by_scope, key=_scope_key):
        by_group_channel[scope.group, scope.channel].append(scope)
    contrasts = []
    for (group, channel), scopes in sorted(by_group_channel.items()):
        for first, second in combinations(scopes, 2):
            complete = all(
                row.delivery is not None for scope in (first, second) for row in by_scope[scope]
            )
            for stage in _STAGES:
                left, left_open = _stage_delays(by_scope[first], stage)
                right, right_open = _stage_delays(by_scope[second], stage)
                if not left or not right:
                    continue
                first_mean = _ratio(sum(left), len(left))
                second_mean = _ratio(sum(right), len(right))
                if first_mean is None or second_mean is None:
                    continue
                if first_mean != second_mean or (
                    left_open * len(by_scope[second]) != right_open * len(by_scope[first])
                ):
                    contrasts.append(
                        PolicyQueueContrast(
                            stage=stage,
                            group=group,
                            channel=channel,
                            first_district=first.district,
                            second_district=second.district,
                            first_event_pairs=len(left),
                            second_event_pairs=len(right),
                            first_mean_days=first_mean,
                            second_mean_days=second_mean,
                            first_open_cases=left_open,
                            second_open_cases=right_open,
                            comparable_scope=complete and comparable_rule,
                        )
                    )
    return tuple(contrasts)


def _wait_days(
    index: int, previous: date | None, events: Sequence[date | None], process: PolicyProcess
) -> int:
    observed = events[index]
    if observed is not None and previous is not None:
        return (observed - previous).days
    return process.stages[index].planned_days


def _through_horizon(day: date, elapsed_days: int, horizon: date) -> date | None:
    return day + timedelta(days=elapsed_days) if elapsed_days <= (horizon - day).days else None


def _candidate_case(
    case: _Case,
    variant: PolicyVariant,
    rule: PolicyRuleRevision,
    process: PolicyProcess,
    horizon_on: date,
) -> _Case:
    delivery = case.delivery
    if delivery is None:
        return _Case(case.population, None, _candidate_eligibility(case, variant, rule))
    eligible = _candidate_eligibility(case, variant, rule)
    current_events = _stage_events(delivery)
    new_events = list(current_events)
    if eligible != case.rule_eligible:
        if eligible and current_events[0] is not None:
            start = max(current_events[0], variant.starts_on)
            admission = _through_horizon(start, process.stages[1].planned_days, horizon_on)
            new_events[1] = admission
            new_events[2] = (
                _through_horizon(admission, process.stages[2].planned_days, horizon_on)
                if admission is not None
                else None
            )
        elif not eligible:
            new_events[1:] = [None, None]
    change = variant.stage_change
    if change is not None and change.applies(case.population.scope):
        index = _STAGES.index(change.stage)
        previous = case.population.arrived_on if index == 0 else new_events[index - 1]
        if previous is not None and (index == 0 or eligible):
            target = _through_horizon(
                max(previous, variant.starts_on), change.maximum_wait_days, horizon_on
            )
            current = new_events[index]
            if target is not None and (current is None or current > target):
                original_events = tuple(new_events)
                new_events[index] = target
                projected = target
                for downstream in range(index + 1, len(new_events)):
                    if not eligible:
                        break
                    days = _wait_days(
                        downstream, original_events[downstream - 1], original_events, process
                    )
                    projected = (
                        _through_horizon(projected, days, horizon_on)
                        if projected is not None
                        else None
                    )
                    new_events[downstream] = projected
    changed = _at_cutoff(_record(delivery.case_id, new_events), horizon_on)
    return _Case(case.population, changed, eligible)


def _candidate_eligibility(
    case: _Case,
    variant: PolicyVariant,
    rule: PolicyRuleRevision,
) -> bool:
    delivery = case.delivery
    decision_day = delivery.admitted_on if delivery is not None else None
    if decision_day is not None and decision_day < variant.starts_on:
        return case.rule_eligible
    return case.population.scope.group in rule.eligible_groups


def _scenario(
    basis: _Inputs,
    request: CurrentPolicyComparisonRequest,
    observed: tuple[_Case, ...],
    variant: PolicyVariant | None,
    rule: PolicyRuleRevision,
) -> PolicyScenarioOutcome:
    groups_added = tuple(sorted(set(rule.eligible_groups) - set(basis.rule.eligible_groups)))
    groups_removed = tuple(sorted(set(basis.rule.eligible_groups) - set(rule.eligible_groups)))
    normative = bool(
        groups_added or groups_removed or rule.actuation_value != basis.rule.actuation_value
    )
    change = variant.stage_change if variant is not None else None
    previous_days = None
    owners = []
    if change is not None:
        stage = basis.process.stages[_STAGES.index(change.stage)]
        previous_days = stage.planned_days
        owners.append(stage.owner)
    if normative:
        owners.append(basis.process.normative_review_owner)
    if variant is None:
        cases = observed
        disposition = "observed_practice"
        next_action = None
    else:
        cases = tuple(
            _candidate_case(row, variant, rule, basis.process, request.horizon_on)
            for row in observed
        )
        if normative:
            disposition = "combined_candidate" if change is not None else "normative_candidate"
            next_action = (
                "Review the exact candidate rule and its scope with the competent legal owner. "
                "Verify the adoption instrument, effective date, competence, and affected cases."
            )
        elif change is not None:
            disposition = "process_candidate"
            next_action = "Confirm the scoped timing change with the named process owner."
        else:
            disposition = "editorial_only"
            owners.append(basis.process.normative_review_owner)
            next_action = "Check the revised wording against the unchanged structured rule."
    transitions = tuple(
        PolicyCaseTransition(
            case_id=previous.population.case_id,
            scope=previous.population.scope,
            before_rule_eligible=previous.rule_eligible,
            after_rule_eligible=current.rule_eligible,
            before=previous.delivery,
            after=current.delivery,
        )
        for previous, current in zip(observed, cases, strict=True)
        if previous.delivery is not None
        and current.delivery is not None
        and (
            previous.delivery != current.delivery or previous.rule_eligible != current.rule_eligible
        )
    )
    return PolicyScenarioOutcome(
        variant_id=variant.variant_id if variant else "continue_practice",
        label=variant.label if variant else "Continue observed practice",
        disposition=disposition,
        rule_ref=(
            variant.proposed_rule_ref
            if variant and variant.proposed_rule_ref
            else request.current_rule_ref
        ),
        rule_revision=rule.revision,
        rule_text=rule.text,
        starts_on=variant.starts_on if variant else None,
        horizon_on=request.horizon_on,
        stage_change=change,
        previous_stage_planned_days=previous_days,
        groups_added=groups_added,
        groups_removed=groups_removed,
        actuation_before=basis.rule.actuation_value,
        actuation_after=rule.actuation_value,
        process_revision=basis.process.revision,
        measurement_version=basis.measurement.version,
        next_action_roles=tuple(dict.fromkeys(owners)),
        next_action=next_action,
        outcome=_outcome(cases),
        scoped_outcomes=tuple(
            PolicySliceOutcome(scope=scope, outcome=_outcome(rows))
            for scope, rows in sorted(
                _by_scope(cases).items(), key=lambda item: _scope_key(item[0])
            )
        ),
        altered_cases=transitions,
    )


def _hypotheses(
    observed: tuple[_Case, ...],
    contrasts: tuple[PolicyQueueContrast, ...],
) -> tuple[PolicyDiagnosisHypothesis, ...]:
    outside = sum(case.delivery is not None and not case.rule_eligible for case in observed)
    missing = sum(case.delivery is None for case in observed)
    observed_delays = (
        ", ".join(f"{item.stage}/{item.group}/{item.channel}" for item in contrasts[:4])
        if contrasts
        else "No matched pair with unequal measured wait was established"
    )
    return (
        PolicyDiagnosisHypothesis(
            mechanism="rule_design",
            evidence=f"{outside} recorded cases lie outside the selected eligibility condition.",
            competing_explanation="Some otherwise eligible applicants may leave a delivery queue.",
            discriminating_observation="Record disposition reasons under the same intake and rule.",
        ),
        PolicyDiagnosisHypothesis(
            mechanism="process_delivery",
            evidence=observed_delays,
            competing_explanation="A shift in the observed case mix can move the stage average.",
            discriminating_observation="Audit matched case timestamps and rejected intake attempts.",
        ),
        PolicyDiagnosisHypothesis(
            mechanism="measurement",
            evidence=f"{missing} roster cases lack comparable release records.",
            competing_explanation="The measured stage difference might be a real delivery delay.",
            discriminating_observation="Reconcile both channel rosters and event dates at one version.",
        ),
    )


def _resolve_comparison(
    store: FileSystemCAS, request: CurrentPolicyComparisonRequest, trust: CurrentPolicyTrust
) -> PolicyComparison:
    basis = _read_basis(store, request, trust)
    observed, findings = _effective_cases(basis, request)
    scenarios = [_scenario(basis, request, observed, None, basis.rule)]
    for variant in request.variants:
        rule = (
            load_current_policy_rule(store, variant.proposed_rule_ref)
            if variant.proposed_rule_ref is not None
            else basis.rule
        )
        if rule.case_id != request.case_id:
            raise PolicyComparisonError("current_policy_candidate_case_mismatch")
        scenarios.append(_scenario(basis, request, observed, variant, rule))
    contrasts = _queue_contrasts(
        observed, comparable_rule="delivery_observations_span_other_rule_edition" not in findings
    )
    return PolicyComparison(
        may_not_use_for=("legal_advice", "enactment", "causal_certification", "publication"),
        request=request,
        current_rule=basis.rule,
        known_editions=tuple(
            edition for edition in basis.catalog.editions if edition.known_on <= request.known_on
        ),
        process=basis.process,
        journal_revision=basis.journal.revision,
        population_revision=basis.population.revision,
        measurement=basis.measurement,
        observed_through=min(basis.journal.observed_through, request.effective_on),
        journal_known_on=basis.journal.known_on,
        missing_slices=tuple(
            sorted(
                {row.population.scope for row in observed if row.delivery is None}, key=_scope_key
            )
        ),
        findings=findings,
        queue_contrasts=contrasts,
        hypotheses=_hypotheses(observed, contrasts),
        scenarios=tuple(scenarios),
    )


def _comparison_sources(
    request: CurrentPolicyComparisonRequest,
) -> tuple[tuple[ArtifactRef, str], ...]:
    return (
        (request.catalog_ref, "enactment_catalog"),
        (request.current_rule_ref, "current_rule"),
        (request.process_ref, "described_process"),
        (request.population_ref, "source_population"),
        (request.journal_ref, "delivery_journal"),
        (request.measurement_ref, "measurement_definition"),
        *(
            (item.proposed_rule_ref, f"candidate_rule:{item.variant_id}")
            for item in request.variants
            if item.proposed_rule_ref is not None
        ),
    )


def compare_current_policy(
    store: FileSystemCAS, request: CurrentPolicyComparisonRequest, *, trust: CurrentPolicyTrust
) -> ArtifactRef:
    """Produce and persist a content-bound comparison with every deciding input."""
    result = _resolve_comparison(store, request, trust)
    return store.put_json(
        result.model_dump(mode="json"),
        PutOptions(
            kind=result.ARTIFACT_KIND,
            media_type=result.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(name=result.ARTIFACT_SCHEMA_NAME, version="1.0"),
            producer=ProducerInfo(
                component="polisyos.scientist.policy_design.current_policy", version=_RULE_VERSION
            ),
            inputs=[
                input_ref_from_artifact_ref(ref, role=role)
                for ref, role in _comparison_sources(request)
            ],
        ),
        return_selected_profile=True,
    )


def read_current_policy_comparison(
    store: FileSystemCAS,
    comparison_ref: ArtifactRef,
    *,
    trust: CurrentPolicyTrust,
    selected_rule_ref: ArtifactRef | None = None,
) -> CurrentPolicyComparisonRead:
    """Reread and recompute exact source semantics before exposing any effects."""
    try:
        result = load_policy_input(store, PolicyComparison, comparison_ref)
        if selected_rule_ref is not None and selected_rule_ref != result.request.current_rule_ref:
            raise PolicyComparisonError("current_policy_comparison_rule_inapplicable")
        manifest = store.get_manifest(comparison_ref)
        inputs = tuple(
            input_ref_from_artifact_ref(ref, role=role)
            for ref, role in _comparison_sources(result.request)
        )
        if tuple(manifest.inputs or ()) != inputs:
            raise PolicyComparisonError("current_policy_comparison_lineage_mismatch")
        if _resolve_comparison(store, result.request, trust) != result:
            raise PolicyComparisonError("current_policy_comparison_semantics_mismatch")
    except PolicyComparisonError as exc:
        return CurrentPolicyComparisonRead(
            status="inapplicable", comparison_ref=comparison_ref, reasons=(str(exc),)
        )
    except (
        ArtifactIntegrityError,
        ArtifactUnavailableError,
        CanonicalProfileRefusalError,
        FileNotFoundError,
        ValidationError,
    ):
        return CurrentPolicyComparisonRead(
            status="inapplicable",
            comparison_ref=comparison_ref,
            reasons=("current_policy_comparison_source_unverified",),
        )
    return CurrentPolicyComparisonRead(
        status="limited" if result.findings else "available",
        comparison_ref=comparison_ref,
        reasons=result.findings,
        comparison=result,
    )


__all__ = [
    "CurrentPolicyComparisonRead",
    "CurrentPolicyComparisonRequest",
    "CurrentPolicyTrust",
    "PolicyStageChange",
    "PolicyVariant",
    "compare_current_policy",
    "read_current_policy_comparison",
]
