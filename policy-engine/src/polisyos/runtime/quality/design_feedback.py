"""Reassess an exact candidate frontier after a scoped, signed local objection."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from fractions import Fraction
from functools import partial
from typing import TYPE_CHECKING, Annotated, Literal, cast

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, TypeAdapter

from polisyos.core.artifacts import (
    ArtifactRef,
    Ed25519Verifier,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    artifact_ref_for_manifest,
    artifact_ref_identity_key,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
    read_core_manifest_profile,
)
from polisyos.core.canon import CanonSpec, content_hash, to_canonical_bytes
from polisyos.ir.trinity import load_trinity_bundle_artifact
from polisyos.runtime.quality.acquisition_planner import (
    ACQUISITION_PLANNER_KIND,
    ACQUISITION_PLANNER_SCHEMA_NAME,
    ACQUISITION_PLANNER_SCHEMA_VERSION_SHORT,
    AcquisitionGap,
    AcquisitionGapType,
    AcquisitionPlannerReport,
    AcquisitionStrategy,
    AuthorityLevel,
    load_acquisition_planner_report,
    persist_acquisition_planner_report,
    plan_evidence_acquisition,
)
from polisyos.runtime.quality.measured_decision_framing import verify_measured_decision_framing
from polisyos.scientist.methods.backtesting import (
    WindowedRateObservationRef,
    read_windowed_cohort_members,
    read_windowed_rate,
)
from polisyos.scientist.policy_design import (
    CurrentPolicyTrust,
    MeasuredBoundReading,
    MeasuredDecisionResultRef,
    check_measured_hard_bound,
    read_measured_decision,
    resolve_measurement_source_ancestry,
)

if TYPE_CHECKING:
    from polisyos.core.artifacts import FileSystemCAS, InputRef
    from polisyos.ir.governance import ConstraintSpec
    from polisyos.runtime.quality.design_search_portfolio import DesignSearchRead

_OBJECTION_KIND = "runtime.quality.design_objection"
_ROUTING_KIND = "runtime.quality.design_feedback_routing"
_FEEDBACK_KIND = "runtime.quality.design_feedback"
_CANON = CanonSpec(forbid_floats=False)
_PRODUCER_COMPONENT = "polisyos.runtime.quality.design_feedback"
_LEGACY_PRODUCER = ProducerInfo(component=_PRODUCER_COMPONENT, version="1.0")
_PRODUCER = ProducerInfo(component=_PRODUCER_COMPONENT, version="1.1")
_AVAILABLE_AT = TypeAdapter(AwareDatetime)
_Name = Annotated[str, Field(min_length=1, max_length=400, pattern=r"\S")]
_USD = Annotated[Decimal, Field(ge=0, max_digits=14, decimal_places=4, allow_inf_nan=False)]
_Admission = Literal[
    "counterexample",
    "corrected_observation",
    "new_observation",
    "dependent_repeat",
    "outside_scope",
    "incomplete_observation",
    "unresolved_source",
    "correction_unbound",
]
_RERUN_REVIEWS = frozenset({"counterexample", "new_observation", "corrected_observation"})


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")


class DesignFeedbackTrust(_Record):
    """Operator-selected local trust for two distinct producer and reviewer roles."""

    search_trust: CurrentPolicyTrust
    reviewer_id: _Name
    reviewer_public_key_pem: _Name
    case_id: _Name
    valid_from: AwareDatetime
    valid_until: AwareDatetime
    followup_limit_usd: _USD


class DesignObjection(_Record):
    """A reviewer's selected observation of one condition on one native trial."""

    case_id: _Name
    reviewer_id: _Name
    submitted_at: AwareDatetime
    search_ref: ArtifactRef
    candidate_id: _Name
    joint_result_ref: ArtifactRef
    constraint_id: _Name
    observation_ref: WindowedRateObservationRef
    corrects_objection_ref: ArtifactRef | None = None
    followup_quote_usd: _USD


class DesignFeedbackRequest(_Record):
    """Submit a local objection against an exact retained design search."""

    objection_ref: ArtifactRef
    preferred_candidate_id: _Name
    as_of: AwareDatetime
    followup_budget_usd: _USD
    previous_feedback_ref: ArtifactRef | None = None


class DesignFeedbackScope(_Record):
    """The exact case, program, measurement, and search context inherited by N7."""

    case_id: str
    search_ref: ArtifactRef
    world_ref: ArtifactRef
    frame_ref: ArtifactRef
    decision_ref: ArtifactRef
    registry_ref: ArtifactRef
    candidate_id: str
    joint_result_ref: ArtifactRef
    constraint_id: str
    metric_id: str
    group: str
    population_ref: str
    measurement_definition_ref: ArtifactRef
    definition_revision: str
    cohort_start: date
    cohort_end: date


class ObjectionDisposition(_Record):
    """Observed decision property and the provenance that determined its disposition."""

    objection_ref: ArtifactRef
    candidate_id: str
    constraint_id: str
    status: _Admission
    reason: str
    observed_count: int
    denominator: int
    source_available_at: AwareDatetime
    observation_as_of: AwareDatetime
    bound: MeasuredBoundReading | None = None


class DesignFeedbackRouting(_Record):
    """Replayable local authority and cost terms for the N7 reaction."""

    scope: DesignFeedbackScope
    review: ObjectionDisposition
    as_of: AwareDatetime
    review_owner: str
    followup_question: str
    followup_quote_usd: _USD
    followup_budget_usd: _USD
    followup_review_permitted: bool
    external_spend_permitted: Literal[False] = False


class _Decision(_Record):
    scope: DesignFeedbackScope
    review: ObjectionDisposition
    before_frontier_ids: tuple[str, ...]
    revised_frontier_ids: tuple[str, ...]
    before_choice_id: str | None = None
    revised_choice_id: str | None = None
    excluded_by_objections: dict[str, tuple[ArtifactRef, ...]]
    unchanged_joint_results: dict[str, ArtifactRef]
    unresolved_candidate_ids: tuple[str, ...]
    coverage: Literal["complete_selected_finite_space", "open_selected_finite_space"]
    active_objections: tuple[ArtifactRef, ...]
    followup_question: str
    followup_status: Literal["review_within_budget", "held_for_budget"]
    followup_quote_usd: _USD
    followup_budget_usd: _USD
    original_joint_trial_budget: int
    original_search_work_budget: int
    spend_usd: Literal[0] = 0
    review_owner: str
    n7_disposition: Literal["rerun_selection", "preserve_selection"]
    next_step: Literal["review_frontier", "review_observation", "review_budget"]
    authoritative_for: Literal["candidate_search_revision"] = "candidate_search_revision"
    may_not_use_for: tuple[
        Literal["external_acquisition"], Literal["publication"], Literal["deployment"]
    ] = ("external_acquisition", "publication", "deployment")


class _FeedbackArtifact(_Record):
    request: DesignFeedbackRequest
    routing_ref: ArtifactRef
    plan_ref: ArtifactRef
    decision: _Decision


class DesignFeedbackRead(_Decision):
    """Fresh comparison of the retained and revised choices and replayed N7 plan."""

    feedback_ref: ArtifactRef
    previous_feedback_ref: ArtifactRef | None
    routing_ref: ArtifactRef
    n7_routing: DesignFeedbackRouting
    plan_ref: ArtifactRef
    n7_plan: AcquisitionPlannerReport


@dataclass(frozen=True)
class _Evidence:
    objection: DesignObjection
    review: ObjectionDisposition
    source_id: str | None
    ancestry: frozenset[str]
    sample: frozenset[str]
    vintage: datetime


@dataclass(frozen=True)
class _FeedbackBasis:
    search: DesignSearchRead
    scope: DesignFeedbackScope
    review: ObjectionDisposition
    active: list[_Evidence]
    prior: _Decision | None
    quote_usd: Decimal
    followup_question: str
    within_budget: bool
    review_owner: str


def _schema(kind: str) -> SchemaInfo:
    return SchemaInfo(name=f"polisyos.{kind}", version="1.0")


def _put(
    store: FileSystemCAS, kind: str, payload: BaseModel, inputs: list[InputRef]
) -> ArtifactRef:
    return store.put_json(
        payload,
        PutOptions(
            kind=kind,
            media_type="application/json",
            schema=_schema(kind),
            producer=_PRODUCER,
            inputs=inputs,
        ),
        canon_spec=_CANON,
        return_selected_profile=True,
    )


def _edge(ref: ArtifactRef, role: str) -> InputRef:
    if ref.manifest_profile_sha256 is None or ref.media_type != "application/json":
        raise ValueError("design_feedback_exact_input_required")
    return input_ref_from_artifact_ref(ref, role=role)


def _objection_inputs(value: DesignObjection) -> list[InputRef]:
    inputs = [
        _edge(value.search_ref, "previous_search"),
        _edge(value.joint_result_ref, "evaluated_program"),
        _edge(value.observation_ref, "observed_counterexample"),
    ]
    if value.corrects_objection_ref is not None:
        inputs.append(_edge(value.corrects_objection_ref, "corrected_objection"))
    return inputs


def persist_design_objection(store: FileSystemCAS, objection: DesignObjection) -> ArtifactRef:
    """Select the exact objection bytes for detached signing by its local reviewer."""
    value = DesignObjection.model_validate(objection)
    return _put(store, _OBJECTION_KIND, value, _objection_inputs(value))


def _load[T: BaseModel](store: FileSystemCAS, ref: ArtifactRef, kind: str, model: type[T]) -> T:
    _edge(ref, "selected")
    manifest, _ = read_core_manifest_profile(store, ref)
    if (
        ref.kind != kind
        or manifest.artifact_schema != _schema(kind)
        or manifest.producer not in (_LEGACY_PRODUCER, _PRODUCER)
        or not store.verify(ref).ok
    ):
        raise ValueError("design_feedback_exact_artifact_mismatch")
    return model.model_validate(load_core_json_artifact(store, ref))


def _check_observation_bound(
    required: ConstraintSpec,
    attached: ConstraintSpec,
    metric: str,
    numerator: int,
    denominator: int,
    rate: Decimal,
    *,
    use_exact_counts: bool,
) -> MeasuredBoundReading:
    """Check a measured rate from its counts while retaining a decimal display value."""
    measurement: Decimal | Fraction = Fraction(numerator, denominator) if use_exact_counts else rate
    return check_measured_hard_bound(
        required,
        attached,
        {metric: measurement},
        group_matches=True,
    )


def _uses_exact_counts(store: FileSystemCAS, ref: ArtifactRef) -> bool:
    """Select the bound rule recorded by one persisted feedback producer version."""
    producer = store.get_manifest(ref).producer
    if producer == _PRODUCER:
        return True
    if producer == _LEGACY_PRODUCER:
        return False
    raise ValueError("design_feedback_exact_artifact_mismatch")


def _read_objection(
    store: FileSystemCAS, ref: ArtifactRef, trust: DesignFeedbackTrust, as_of: AwareDatetime
) -> DesignObjection:
    value = _load(store, ref, _OBJECTION_KIND, DesignObjection)
    if (
        value.reviewer_id != trust.reviewer_id
        or value.case_id != trust.case_id
        or not trust.valid_from <= value.submitted_at < trust.valid_until
        or value.submitted_at > as_of
        or list(store.get_manifest(ref).inputs) != _objection_inputs(value)
    ):
        raise ValueError("design_feedback_objection_scope_or_time_mismatch")
    verifier = Ed25519Verifier(strict_identity=True)
    key = verifier.load_trusted_key_pem(
        trust.reviewer_public_key_pem.encode(), identity=trust.reviewer_id
    )
    issuer_key = verifier.load_trusted_key_pem(
        trust.search_trust.public_key_pem.encode(), identity=trust.search_trust.issuer
    )
    if key == issuer_key or trust.reviewer_id == trust.search_trust.issuer:
        raise ValueError("design_feedback_reviewer_and_search_issuer_not_distinct")
    signature = store.verify_signature(ref, verifier)
    if (
        not signature.ok
        or signature.key_id != key
        or signature.signer_identity != trust.reviewer_id
    ):
        raise ValueError("design_feedback_objection_signature_unverified")
    return value


def _routing(request: DesignFeedbackRequest, basis: _FeedbackBasis) -> DesignFeedbackRouting:
    return DesignFeedbackRouting(
        scope=basis.scope,
        review=basis.review,
        as_of=request.as_of,
        review_owner=basis.review_owner,
        followup_question=basis.followup_question,
        followup_quote_usd=basis.quote_usd,
        followup_budget_usd=request.followup_budget_usd,
        followup_review_permitted=basis.within_budget,
    )


def _plan(
    routing: DesignFeedbackRouting, routing_ref: ArtifactRef, inputs: list[InputRef]
) -> AcquisitionPlannerReport:
    scope = routing.scope
    gap_type = (
        AcquisitionGapType.METHOD_OBLIGATION
        if routing.review.status in _RERUN_REVIEWS
        else AcquisitionGapType.COUNTEREVIDENCE_REBUTTAL
    )
    return plan_evidence_acquisition(
        run_id=f"{scope.case_id}:feedback:{routing.review.objection_ref.artifact_id}",
        generated_at=routing.as_of,
        planning_context_hash=content_hash(
            to_canonical_bytes(
                {
                    "routing": routing.model_dump(mode="json"),
                    "inputs": [item.model_dump(mode="json") for item in inputs],
                },
                _CANON,
            ),
            prefix=True,
        ),
        gaps=(
            AcquisitionGap(
                gap_id=f"{scope.candidate_id}:{scope.constraint_id}",
                gap_type=gap_type,
                claim_ref=f"{scope.search_ref.artifact_id}/{scope.candidate_id}/{scope.constraint_id}",
                scenario_requirement_refs=(
                    str(scope.world_ref.artifact_id),
                    str(scope.joint_result_ref.artifact_id),
                    str(scope.decision_ref.artifact_id),
                    str(routing_ref.artifact_id),
                ),
                missing_requirement_fields=(routing.followup_question,),
                authority_level=AuthorityLevel.RESEARCH,
                limitation_permitted=True,
                decision_owner_ref=routing.review_owner,
                producer_output_ref=str(routing.review.objection_ref.artifact_id),
            ),
        ),
    )


def _routing_inputs(request: DesignFeedbackRequest, objection: DesignObjection) -> list[InputRef]:
    inputs = [*_objection_inputs(objection), _edge(request.objection_ref, "signed_objection")]
    if request.previous_feedback_ref is not None:
        inputs.append(_edge(request.previous_feedback_ref, "previous_feedback"))
    return inputs


def _plan_inputs(
    request: DesignFeedbackRequest, objection: DesignObjection, routing_ref: ArtifactRef
) -> list[InputRef]:
    return [*_routing_inputs(request, objection), _edge(routing_ref, "scoped_feedback_routing")]


def _feedback_inputs(value: _FeedbackArtifact, objection: DesignObjection) -> list[InputRef]:
    return [
        *_plan_inputs(value.request, objection, value.routing_ref),
        _edge(value.plan_ref, "n7_reaction_plan"),
    ]


def _capture_lineage(
    store: FileSystemCAS, panel_ref: ArtifactRef, trial_ref: ArtifactRef | None = None
) -> tuple[str, set[str] | None, bool]:
    panel_manifest = store.get_manifest(panel_ref)
    (origin,) = panel_manifest.inputs
    source, _ = read_core_manifest_profile(
        store, origin.artifact_id, manifest_profile_sha256=origin.manifest_profile_sha256
    )
    source_id = str(origin.artifact_id)
    context: tuple[InputRef, ...] = ()
    if trial_ref is not None:
        context = (_edge(trial_ref, "evaluated_program"),)
        if tuple(edge for edge in source.inputs if edge.role == "evaluated_program") != context:
            return source_id, None, False
    lineage = resolve_measurement_source_ancestry(
        store, (artifact_ref_for_manifest(source),), non_evidentiary_inputs=context
    )
    return source_id, lineage, True


def _assessment(
    store: FileSystemCAS,
    search: DesignSearchRead,
    ref: ArtifactRef,
    objection: DesignObjection,
    as_of: AwareDatetime,
    *,
    use_exact_counts: bool = True,
) -> tuple[DesignFeedbackScope, _Evidence]:
    trial = next((row for row in search.trials if row.candidate_id == objection.candidate_id), None)
    if (
        trial is None
        or trial.status != "feasible"
        or trial.joint_result_ref is None
        or artifact_ref_identity_key(trial.joint_result_ref)
        != artifact_ref_identity_key(objection.joint_result_ref)
    ):
        raise ValueError("design_feedback_native_trial_mismatch")
    decision_ref = MeasuredDecisionResultRef.model_validate(
        search.request.decision_ref.model_dump()
    )
    decision = read_measured_decision(
        store, decision_ref, verify_framing=partial(verify_measured_decision_framing, store)
    )
    rule = decision.controlling_rule
    if (
        decision.case_id != objection.case_id
        or rule is None
        or decision.selection.as_of > objection.submitted_at
    ):
        raise ValueError("design_feedback_measured_decision_scope_mismatch")
    required = next(
        (item for item in rule.constraints if item.constraint_id == objection.constraint_id),
        None,
    )
    frame = load_trinity_bundle_artifact(ensure_ir_artifact_store(store), decision.frame_ref)
    attached = next(
        (
            item
            for item in frame.problem_frame.hard_constraints
            if item.constraint_id == objection.constraint_id
        ),
        None,
    )
    if required is None or required.slot_id is None or attached is None:
        raise ValueError("design_feedback_bound_unattached")
    metric = required.slot_id
    definition = decision.measurement_definitions.get(metric)
    group = rule.protected_groups.get(required.constraint_id)
    if (
        definition is None
        or group is None
        or group != definition.stakeholder_id
        or rule.measurement_definitions.get(metric) != definition.representation_ref
        or attached.model_dump(mode="json") != required.model_dump(mode="json")
    ):
        raise ValueError("design_feedback_bound_scope_mismatch")
    scope = DesignFeedbackScope(
        case_id=decision.case_id,
        search_ref=objection.search_ref,
        world_ref=search.request.world_ref,
        frame_ref=decision.frame_ref,
        decision_ref=search.request.decision_ref,
        registry_ref=search.request.registry_ref,
        candidate_id=objection.candidate_id,
        joint_result_ref=objection.joint_result_ref,
        constraint_id=objection.constraint_id,
        metric_id=metric,
        group=group,
        population_ref=definition.population_ref,
        measurement_definition_ref=definition.representation_ref,
        definition_revision=definition.definition_revision,
        cohort_start=definition.cohort_start,
        cohort_end=definition.cohort_end,
    )
    value = read_windowed_rate(store, objection.observation_ref)
    # The native reader has reconciled this panel to its selected source.
    panel = load_core_json_artifact(store, value.selection.event_panel_ref)
    vintage = _AVAILABLE_AT.validate_python(panel["available_at"])
    reading = ObjectionDisposition(
        objection_ref=ref,
        candidate_id=objection.candidate_id,
        constraint_id=objection.constraint_id,
        status="new_observation",
        reason="new_scoped_observation",
        observed_count=value.numerator,
        denominator=value.denominator,
        source_available_at=vintage,
        observation_as_of=value.selection.as_of,
    )
    rejected = frozenset()
    if (
        value.selection.representation_ref != definition.representation_ref
        or value.population_ref != definition.population_ref
        or value.selection.cohort_start != definition.cohort_start
        or value.selection.cohort_end != definition.cohort_end
        or value.selection.as_of > min(as_of, objection.submitted_at)
    ):
        reading = reading.model_copy(
            update={"status": "outside_scope", "reason": "observation_scope_or_cutoff_mismatch"}
        )
        return scope, _Evidence(objection, reading, None, rejected, rejected, vintage)
    if value.status != "complete" or value.rate is None:
        reading = reading.model_copy(
            update={
                "status": "incomplete_observation",
                "reason": "observation_denominator_incomplete",
            }
        )
        return scope, _Evidence(objection, reading, None, rejected, rejected, vintage)
    source_id, lineage, trial_bound = _capture_lineage(
        store, value.selection.event_panel_ref, objection.joint_result_ref
    )
    if not trial_bound:
        reading = reading.model_copy(
            update={"status": "outside_scope", "reason": "observation_trial_scope_mismatch"}
        )
        return scope, _Evidence(objection, reading, None, rejected, rejected, vintage)
    if lineage is None:
        reading = reading.model_copy(
            update={"status": "unresolved_source", "reason": "source_ancestry_not_resolved"}
        )
        return scope, _Evidence(objection, reading, None, rejected, rejected, vintage)
    sample = frozenset(read_windowed_cohort_members(store, objection.observation_ref))
    bound = _check_observation_bound(
        required,
        attached,
        metric,
        value.numerator,
        value.denominator,
        value.rate,
        use_exact_counts=use_exact_counts,
    )
    status: _Admission = "new_observation"
    if bound.status == "violated":
        status = "counterexample"
    elif bound.status == "unknown":
        status = "incomplete_observation"
    reading = reading.model_copy(
        update={
            "bound": bound,
            "status": status,
            "reason": bound.reason,
        }
    )
    for baseline_ref in (
        observations[metric]
        for observations in decision.selection.alternatives.values()
        if metric in observations
    ):
        baseline = read_windowed_rate(store, baseline_ref)
        _, baseline_source, _ = _capture_lineage(store, baseline.selection.event_panel_ref)
        if baseline_source is None:
            reading = reading.model_copy(
                update={
                    "status": "unresolved_source",
                    "reason": "original_design_source_ancestry_not_resolved",
                }
            )
            break
        baseline_sample = (
            set(read_windowed_cohort_members(store, baseline_ref))
            if baseline.status == "complete"
            else set()
        )
        if lineage.intersection(baseline_source) or sample.intersection(baseline_sample):
            reading = reading.model_copy(
                update={
                    "status": "dependent_repeat",
                    "reason": "source_or_cohort_in_original_design",
                }
            )
            break
    return scope, _Evidence(objection, reading, source_id, frozenset(lineage), sample, vintage)


def _review_active(
    current: _Evidence, history: list[_Evidence]
) -> tuple[ObjectionDisposition, list[_Evidence]]:
    reading, objection = current.review, current.objection
    if reading.status not in _RERUN_REVIEWS or reading.bound is None:
        return reading, history
    if objection.corrects_objection_ref is not None:
        target = next(
            (
                row
                for row in history
                if row.review.objection_ref == objection.corrects_objection_ref
            ),
            None,
        )
        if (
            target is None
            or target.objection.candidate_id != objection.candidate_id
            or target.objection.constraint_id != objection.constraint_id
            or target.objection.submitted_at >= objection.submitted_at
            or target.source_id == current.source_id
            or target.source_id not in current.ancestry
            or target.sample != current.sample
            or target.vintage >= current.vintage
            or target.objection.observation_ref == objection.observation_ref
        ):
            return (
                reading.model_copy(
                    update={
                        "status": "correction_unbound",
                        "reason": "corrected_source_not_reconciled",
                    }
                ),
                history,
            )
        return (
            reading.model_copy(update={"status": "corrected_observation"}),
            [*(row for row in history if row is not target), current],
        )
    if any(
        row.ancestry.intersection(current.ancestry) or row.sample.intersection(current.sample)
        for row in history
    ):
        return (
            reading.model_copy(
                update={"status": "dependent_repeat", "reason": "source_or_cohort_already_used"}
            ),
            history,
        )
    return reading, [*history, current]


def _feedback_basis(
    store: FileSystemCAS,
    request: DesignFeedbackRequest,
    objection: DesignObjection,
    trust: DesignFeedbackTrust,
    verified_search: DesignSearchRead | None = None,
    *,
    use_exact_counts: bool = True,
) -> _FeedbackBasis:
    from polisyos.runtime.quality.design_search_portfolio import read_design_search_portfolio

    if verified_search is None:
        search = read_design_search_portfolio(store, objection.search_ref, trust=trust.search_trust)
    elif verified_search.search_ref != objection.search_ref:
        raise ValueError("design_feedback_revision_scope_or_budget_changed")
    else:
        search = verified_search
    if use_exact_counts:
        search.require_current_comparison()
    if (
        request.preferred_candidate_id not in search.frontier_ids
        or request.followup_budget_usd > trust.followup_limit_usd
    ):
        raise ValueError("design_feedback_original_choice_or_budget_unbound")
    scope, assessment = _assessment(
        store,
        search,
        request.objection_ref,
        objection,
        request.as_of,
        use_exact_counts=use_exact_counts,
    )
    prior = None
    history = []
    if request.previous_feedback_ref is not None:
        retained, _, _ = _read_result(
            store, request.previous_feedback_ref, trust, request.as_of, verified_search=search
        )
        previous_use_exact_counts = _uses_exact_counts(store, request.previous_feedback_ref)
        prior = retained.decision
        if (
            retained.decision.scope.search_ref != scope.search_ref
            or retained.request.preferred_candidate_id != request.preferred_candidate_id
            or retained.request.followup_budget_usd != request.followup_budget_usd
        ):
            raise ValueError("design_feedback_revision_scope_or_budget_changed")
        for prior_ref in prior.active_objections:
            previous = _read_objection(store, prior_ref, trust, retained.request.as_of)
            _, evidence = _assessment(
                store,
                search,
                prior_ref,
                previous,
                retained.request.as_of,
                use_exact_counts=previous_use_exact_counts,
            )
            history.append(evidence)
    review, active = _review_active(assessment, history)
    question = (
        f"Which independent observation tests {scope.metric_id} against "
        f"{scope.constraint_id} for {scope.group} in the selected cohort "
        f"after the {scope.candidate_id} trial?"
    )
    return _FeedbackBasis(
        search=search,
        scope=scope,
        review=review,
        active=active,
        prior=prior,
        quote_usd=objection.followup_quote_usd,
        followup_question=question,
        within_budget=objection.followup_quote_usd <= request.followup_budget_usd,
        review_owner=trust.reviewer_id,
    )


def _reassess(
    request: DesignFeedbackRequest, basis: _FeedbackBasis, n7: AcquisitionPlannerReport
) -> _Decision:
    (action,) = n7.acquisition_records
    rerun = action.recommended_strategy is AcquisitionStrategy.RERUN and action.status == "ready"
    search, scope, prior = basis.search, basis.scope, basis.prior
    exclusions: dict[str, tuple[ArtifactRef, ...]] = {}
    for evidence in basis.active:
        row = evidence.review
        if row.bound is not None and row.bound.status == "violated":
            exclusions[row.candidate_id] = (
                *exclusions.get(row.candidate_id, ()),
                row.objection_ref,
            )
    before = prior.revised_frontier_ids if prior is not None else search.frontier_ids
    before_choice = prior.revised_choice_id if prior is not None else request.preferred_candidate_id
    if rerun:
        revised = search.frontier_without(frozenset(exclusions))
        preferred = request.preferred_candidate_id
        choice = preferred if preferred in revised else revised[0] if len(revised) == 1 else None
        active_refs = tuple(item.review.objection_ref for item in basis.active)
    else:
        revised, choice = before, before_choice
        exclusions = prior.excluded_by_objections if prior is not None else {}
        active_refs = prior.active_objections if prior is not None else ()
    return _Decision(
        scope=scope,
        review=basis.review,
        before_frontier_ids=before,
        revised_frontier_ids=revised,
        before_choice_id=before_choice,
        revised_choice_id=choice,
        excluded_by_objections=exclusions,
        unchanged_joint_results={
            trial.candidate_id: trial.joint_result_ref
            for trial in search.trials
            if trial.candidate_id != scope.candidate_id and trial.joint_result_ref is not None
        },
        unresolved_candidate_ids=tuple(
            trial.candidate_id for trial in search.trials if trial.status in {"open", "limited"}
        ),
        coverage=search.coverage,
        active_objections=active_refs,
        followup_question=basis.followup_question,
        followup_status="review_within_budget" if basis.within_budget else "held_for_budget",
        followup_quote_usd=basis.quote_usd,
        followup_budget_usd=request.followup_budget_usd,
        original_joint_trial_budget=search.request.budget.joint_trials,
        original_search_work_budget=search.request.budget.work_units,
        review_owner=basis.review_owner,
        n7_disposition="rerun_selection" if rerun else "preserve_selection",
        next_step=(
            "review_budget"
            if not basis.within_budget
            else "review_frontier"
            if before != revised
            else "review_observation"
        ),
    )


def _read_plan(
    store: FileSystemCAS,
    ref: ArtifactRef,
    expected: AcquisitionPlannerReport,
    inputs: list[InputRef],
) -> AcquisitionPlannerReport:
    n7_manifest, _ = read_core_manifest_profile(store, ref)
    n7 = load_acquisition_planner_report(store, ref)
    if (
        ref.kind != ACQUISITION_PLANNER_KIND
        or n7_manifest.artifact_schema
        != SchemaInfo(
            name=ACQUISITION_PLANNER_SCHEMA_NAME, version=ACQUISITION_PLANNER_SCHEMA_VERSION_SHORT
        )
        or not ref.manifest_profile_sha256
        or not store.verify(ref).ok
        or list(n7_manifest.inputs) != inputs
        or n7.model_dump(mode="json") != expected.model_dump(mode="json")
    ):
        raise ValueError("design_feedback_n7_plan_replay_mismatch")
    return n7


def _read_routing(
    store: FileSystemCAS,
    ref: ArtifactRef,
    expected: DesignFeedbackRouting,
    inputs: list[InputRef],
) -> DesignFeedbackRouting:
    routing = _load(store, ref, _ROUTING_KIND, DesignFeedbackRouting)
    if (
        to_canonical_bytes(routing, _CANON) != to_canonical_bytes(expected, _CANON)
        or list(store.get_manifest(ref).inputs) != inputs
    ):
        raise ValueError("design_feedback_n7_routing_replay_mismatch")
    return routing


def _read_result(
    store: FileSystemCAS,
    ref: ArtifactRef,
    trust: DesignFeedbackTrust,
    before: AwareDatetime | None,
    *,
    verified_search: DesignSearchRead | None = None,
) -> tuple[_FeedbackArtifact, DesignFeedbackRouting, AcquisitionPlannerReport]:
    use_exact_counts = _uses_exact_counts(store, ref)
    retained = _load(store, ref, _FEEDBACK_KIND, _FeedbackArtifact)
    if before is not None and retained.request.as_of >= before:
        raise ValueError("design_feedback_revision_time_not_increasing")
    objection = _read_objection(
        store, retained.request.objection_ref, trust, retained.request.as_of
    )
    if list(store.get_manifest(ref).inputs) != _feedback_inputs(retained, objection):
        raise ValueError("design_feedback_manifest_inputs_changed")
    basis = _feedback_basis(
        store,
        retained.request,
        objection,
        trust,
        verified_search=verified_search,
        use_exact_counts=use_exact_counts,
    )
    routing = _read_routing(
        store,
        retained.routing_ref,
        _routing(retained.request, basis),
        _routing_inputs(retained.request, objection),
    )
    n7_inputs = _plan_inputs(retained.request, objection, retained.routing_ref)
    expected_plan = _plan(routing, retained.routing_ref, n7_inputs)
    n7 = _read_plan(store, retained.plan_ref, expected_plan, n7_inputs)
    replayed = _reassess(retained.request, basis, n7)
    if to_canonical_bytes(replayed, _CANON) != to_canonical_bytes(retained.decision, _CANON):
        raise ValueError("design_feedback_replay_mismatch")
    return retained, routing, n7


def execute_design_feedback(
    store: FileSystemCAS, request: DesignFeedbackRequest, *, trust: DesignFeedbackTrust
) -> ArtifactRef:
    """Admit the local objection, persist N7's advisory plan, and run N6 selection."""
    request = DesignFeedbackRequest.model_validate(request)
    trust = DesignFeedbackTrust.model_validate(trust)
    objection = _read_objection(store, request.objection_ref, trust, request.as_of)
    basis = _feedback_basis(store, request, objection, trust)
    expected_routing = _routing(request, basis)
    routing_inputs = _routing_inputs(request, objection)
    routing_ref = _put(store, _ROUTING_KIND, expected_routing, routing_inputs)
    routing = _read_routing(store, routing_ref, expected_routing, routing_inputs)
    inputs = _plan_inputs(request, objection, routing_ref)
    n7 = _plan(routing, routing_ref, inputs)
    unselected = persist_acquisition_planner_report(store, n7, inputs=inputs)
    plan_ref = artifact_ref_for_manifest(store.get_manifest(unselected))
    plan = _read_plan(store, plan_ref, n7, inputs)
    result = _reassess(request, basis, plan)
    value = _FeedbackArtifact(
        request=request, routing_ref=routing_ref, plan_ref=plan_ref, decision=result
    )
    return _put(store, _FEEDBACK_KIND, value, _feedback_inputs(value, objection))


def read_design_feedback(
    store: FileSystemCAS, ref: ArtifactRef, *, trust: DesignFeedbackTrust
) -> DesignFeedbackRead:
    """Open both sides of the local revision from exact retained inputs."""
    value, routing, plan = _read_result(store, ref, DesignFeedbackTrust.model_validate(trust), None)
    return DesignFeedbackRead(
        **value.decision.model_dump(),
        feedback_ref=ref,
        previous_feedback_ref=value.request.previous_feedback_ref,
        routing_ref=value.routing_ref,
        n7_routing=routing,
        plan_ref=value.plan_ref,
        n7_plan=plan,
    )


def main(argv: list[str] | None = None) -> int:
    """Prepare a selected local objection for the reviewer's detached signature."""
    import argparse
    import sys
    from pathlib import Path

    from polisyos.core.artifacts import ArtifactStoreConfig, build_artifact_store

    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument("--cas-root", type=Path, required=True)
    parser.add_argument("--objection", type=Path, required=True, help="DesignObjection JSON")
    args = parser.parse_args(argv)
    objection = DesignObjection.model_validate_json(args.objection.read_bytes())
    selected = persist_design_objection(
        cast(
            "FileSystemCAS",
            build_artifact_store(
                ArtifactStoreConfig(backend="filesystem", root=str(args.cas_root))
            ),
        ),
        objection,
    )
    sys.stdout.write(selected.model_dump_json(indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
