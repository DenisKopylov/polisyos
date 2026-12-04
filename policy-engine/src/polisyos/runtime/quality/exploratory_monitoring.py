"""Record complete exploratory observation looks in the native hypothesis ledger."""

from __future__ import annotations

from datetime import UTC, datetime
from fractions import Fraction
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import (
    ArtifactRef,
    Ed25519Verifier,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    artifact_manifest_profile_sha256,
    artifact_ref_identity_key,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
    read_core_json_artifact_bytes,
)
from polisyos.core.canon import content_hash, to_canonical_bytes
from polisyos.fabric import atomic_write_json, file_lock
from polisyos.runtime.quality.hypothesis_ledger import (
    CANDIDATE_AUTHORITY_SLOTS,
    HYPOTHESIS_LEDGER_KIND,
    HYPOTHESIS_LEDGER_SCHEMA,
    CandidateAuthorityEnvelope,
    HypothesisLedger,
    HypothesisLedgerEntry,
    append_hypothesis_ledger_entry,
    persist_hypothesis_ledger,
)
from polisyos.scientist import evaluate_exploratory_family

if TYPE_CHECKING:
    from pathlib import Path

    from polisyos.core.artifacts import FileSystemCAS, InputRef

_VERSION = "1.0"
_ISSUER = ProducerInfo(component=__name__, version=_VERSION)
_RULE = "paired-binary-sign/finite-bonferroni.v1"
_ID = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")]
_BIT = Annotated[int, Field(strict=True, ge=0, le=1)]
_FORBIDDEN = (
    *CANDIDATE_AUTHORITY_SLOTS,
    "independent_confirmation",
    "operative_world_write",
    "posterior_write",
)


class ExploratoryMonitoringError(ValueError):
    """Refuse a look whose design, source, or exposure history cannot be verified."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class MonitoringScope(_Strict):
    """The exact deployment edition, population and observation system under review."""

    policy_ref: ArtifactRef
    population: _ID
    measurement_system: _ID

    def stream_key(self) -> str:
        """Derive a stable budget key independent of experiment names or ref profiles."""
        raw = to_canonical_bytes(
            {
                "policy": str(self.policy_ref.artifact_id),
                "population": self.population,
                "measurement_system": self.measurement_system,
            }
        )
        return content_hash(raw)


class MonitoringLookWindow(_Strict):
    """A half-open interval fixed before its outcome records are inspected."""

    start: AwareDatetime
    end: AwareDatetime

    @model_validator(mode="after")
    def _check_order(self) -> Self:
        if self.start >= self.end:
            raise ValueError("monitoring_window_not_ordered")
        return self


class ExploratoryHypothesis(_Strict):
    """A named test, plausible rivals and cost of the next independent observation."""

    hypothesis_id: _ID
    question_id: _ID | None = Field(default=None, exclude_if=lambda value: value is None)
    rivals: tuple[_ID, ...] = Field(min_length=1, max_length=12)
    next_observation_cost_minor: int = Field(ge=0, le=10**12)
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")]


class ExploratoryResearchQuestion(_Strict):
    """Bind two competing mechanisms to one natively valued follow-up measurement."""

    question_id: _ID
    display_label: str = Field(min_length=1, max_length=256)
    hypothesis_ids: tuple[_ID, ...] = Field(min_length=2, max_length=2)
    objective_id: _ID
    value_of_information_ref: ArtifactRef

    @model_validator(mode="after")
    def _check_hypothesis_identity(self) -> Self:
        if len(set(self.hypothesis_ids)) != len(self.hypothesis_ids):
            raise ValueError("research_question_hypothesis_identity_repeated")
        return self


class ExploratoryResearchCommission(_Strict):
    """Owner-signed finite assignment binding the exact O2 design and recommendation budget."""

    KIND: ClassVar[str] = "runtime.quality.exploratory_research_commission"
    commission_id: _ID
    plan_id: _ID
    plan_content_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    scope: MonitoringScope
    question_voi_refs: dict[_ID, ArtifactRef] = Field(min_length=1, max_length=64)
    topic: Annotated[str, Field(min_length=1, max_length=2048)]
    recipient_identity: _ID
    allowed_data_system: _ID
    issued_at: AwareDatetime
    deadline: AwareDatetime
    budget_ceiling: int = Field(strict=True, gt=0, le=10**12)
    budget_unit: Annotated[str, Field(min_length=1, max_length=128)]

    @model_validator(mode="after")
    def _check_order(self) -> Self:
        if self.issued_at >= self.deadline:
            raise ValueError("research_commission_deadline_not_after_issue")
        return self


class ExploratoryMonitoringPlan(_Strict):
    """Fixed finite look family and exact paired-null rule under a signed local design."""

    KIND: ClassVar[str] = "runtime.quality.exploratory_monitoring_plan"
    scope: MonitoringScope
    plan_id: _ID
    registered_at: AwareDatetime
    windows: tuple[MonitoringLookWindow, ...] = Field(min_length=1, max_length=12)
    hypotheses: tuple[ExploratoryHypothesis, ...] = Field(min_length=1, max_length=64)
    research_questions: tuple[ExploratoryResearchQuestion, ...] = Field(
        default=(), max_length=64, exclude_if=lambda value: not value
    )
    commission_ref: ArtifactRef | None = Field(default=None, exclude_if=lambda value: value is None)
    pairs_per_hypothesis: int = Field(ge=1, le=2048)
    alpha_basis_points: int = Field(gt=0, le=1000)
    null_model: Literal["independent_pairs_exchangeable_sign_given_discordance"] = (
        "independent_pairs_exchangeable_sign_given_discordance"
    )
    rule: Literal["paired-binary-sign/finite-bonferroni.v1"] = _RULE

    @model_validator(mode="after")
    def _check_closed_design(self) -> Self:
        ids = [row.hypothesis_id for row in self.hypotheses]
        if len(set(ids)) != len(ids):
            raise ValueError("monitoring_hypothesis_identity_repeated")
        hypotheses_by_id = {row.hypothesis_id: row for row in self.hypotheses}
        questions_by_id = {row.question_id: row for row in self.research_questions}
        if len(questions_by_id) != len(self.research_questions):
            raise ValueError("research_question_identity_repeated")
        assigned_hypotheses: set[str] = set()
        for question in self.research_questions:
            if not set(question.hypothesis_ids).issubset(ids):
                raise ValueError("research_question_hypothesis_missing")
            if assigned_hypotheses.intersection(question.hypothesis_ids):
                raise ValueError("research_question_hypothesis_assigned_more_than_once")
            assigned_hypotheses.update(question.hypothesis_ids)
            if any(
                hypotheses_by_id[hypothesis_id].question_id != question.question_id
                for hypothesis_id in question.hypothesis_ids
            ):
                raise ValueError("research_question_hypothesis_binding_mismatch")
        if self.research_questions and assigned_hypotheses != set(ids):
            raise ValueError("research_question_hypothesis_set_incomplete")
        if not self.research_questions and self.commission_ref is not None:
            raise ValueError("research_commission_without_questions")
        if self.registered_at >= self.windows[0].start or any(
            left.end > right.start
            for left, right in zip(self.windows, self.windows[1:], strict=False)
        ):
            raise ValueError("monitoring_preregistration_or_window_order_invalid")
        return self


class PairedOutcome(_Strict):
    """One separately reported member of a predeclared matched binary comparison."""

    hypothesis_id: _ID
    pair_id: _ID
    value: _BIT


class ExploratoryOutcomeJournal(_Strict):
    """Holder-signed observations for a single side of one preregistered look."""

    KIND: ClassVar[str] = "runtime.quality.exploratory_outcome_journal"
    plan_ref: ArtifactRef
    scope: MonitoringScope
    side: Literal["reference", "current"]
    look: int = Field(ge=1, le=12)
    window: MonitoringLookWindow
    sealed_at: AwareDatetime
    measurement_revision: _ID
    selection_process: Literal["unchanged", "policy_induced", "unestablished"]
    rows: tuple[PairedOutcome, ...] = Field(min_length=1, max_length=64 * 2048)


class MonitoringSigner(_Strict):
    """One exact trust root whose custody role is supplied by the local operator."""

    identity: _ID
    public_key_pem: str = Field(min_length=1, max_length=4096)


class ExploratoryMonitoringTrust(_Strict):
    """Independent designer and two independent outcome journal holdership roles."""

    tenant_id: _ID | None = Field(default=None, exclude_if=lambda value: value is None)
    cell_id: _ID | None = Field(default=None, exclude_if=lambda value: value is None)
    designer: MonitoringSigner
    reference_holder: MonitoringSigner
    current_holder: MonitoringSigner
    task_owner: MonitoringSigner | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _check_separation(self) -> Self:
        if (self.tenant_id is None) != (self.cell_id is None):
            raise ValueError("monitoring_trust_tenant_and_cell_must_be_paired")
        roles = tuple(
            row
            for row in (
                self.designer,
                self.reference_holder,
                self.current_holder,
                self.task_owner,
            )
            if row is not None
        )
        if len({row.identity for row in roles}) != len(roles) or len(
            {_verifier(row)[1] for row in roles}
        ) != len(roles):
            raise ValueError("monitoring_designer_and_holders_must_be_independent")
        return self


class _Register(_Strict):
    kind: Literal["register"] = "register"
    plan_ref: ArtifactRef


class _Look(_Strict):
    kind: Literal["look"] = "look"
    plan_ref: ArtifactRef
    reference_ref: ArtifactRef
    current_ref: ArtifactRef


class ExploratoryResearchStop(_Strict):
    """Immutable task-owner revocation bound to the latest receipt and optional active look."""

    KIND: ClassVar[str] = "runtime.quality.exploratory_research_stop"
    stop_id: _ID
    commission_ref: ArtifactRef
    plan_ref: ArtifactRef
    prior_ref: ArtifactRef
    interrupted_look: _Look | None = None
    reason: Literal["commission_revoked", "source_permission_revoked", "budget_exhausted"]
    stopped_at: AwareDatetime


class _Stop(_Strict):
    kind: Literal["stop"] = "stop"
    stop_ref: ArtifactRef


class ExploratoryMonitoringRequest(_Strict):
    """Register a signed design or admit one next predeclared outcome look."""

    operation: Annotated[_Register | _Look | _Stop, Field(discriminator="kind")]


class ExploratoryQuestionAccounting(_Strict):
    """Report complete question opportunities and deduplicated candidate questions."""

    planned_opportunities: int = Field(ge=0)
    observed_opportunities: int = Field(ge=0)
    candidate_occurrences: int = Field(ge=0)
    unique_candidate_questions: int = Field(ge=0)
    deduplicated_occurrences: int = Field(ge=0)


class ExploratoryQuestionCaseOpening(_Strict):
    """Verified O2 candidate projection selected by its commissioned recipient."""

    schema_version: Literal["polisyos.runtime.exploratory_question_case_opening.v1"] = (
        "polisyos.runtime.exploratory_question_case_opening.v1"
    )
    action: Literal["open_candidate_case"]
    result_ref: ArtifactRef
    hypothesis_ledger_ref: ArtifactRef
    plan_ref: ArtifactRef
    commission_ref: ArtifactRef
    candidate_id: str = Field(min_length=1, max_length=512)
    question: ExploratoryResearchQuestion
    competing_hypotheses: tuple[ExploratoryHypothesis, ExploratoryHypothesis]
    natively_recomputed_measurement_value: dict[str, Any]
    recipient_identity: _ID
    commission_deadline: AwareDatetime
    authority_purpose: Literal["candidate_only_case_seed"] = "candidate_only_case_seed"
    admission_state: Literal["candidate_unverified"] = "candidate_unverified"
    may_not_use_for: tuple[str, ...] = _FORBIDDEN


class ExploratoryTestReading(_Strict):
    """Recomputed exact p and conservative adjusted q for one complete pair set."""

    hypothesis_id: _ID
    paired_observations: int
    increases: int
    decreases: int
    p_value_fraction: str
    adjusted_q_fraction: str
    candidate: bool


class _Receipt(_Strict):
    KIND: ClassVar[str] = "runtime.quality.exploratory_monitoring"
    request: ExploratoryMonitoringRequest
    prior_ref: ArtifactRef | None = None
    look: int
    decision: tuple[ExploratoryTestReading, ...] = ()
    hypothesis_ledger_ref: ArtifactRef | None = None


class ExploratoryMonitoringRead(_Strict):
    """Replayed ledger, test denominator, charged error budget and candidate ceiling."""

    result_ref: ArtifactRef
    plan_ref: ArtifactRef
    rule: str
    scope: MonitoringScope
    look: int
    prior_ref: ArtifactRef | None
    planned_test_denominator: int
    observed_test_denominator: int
    remaining_looks: int
    allocated_per_test_fraction: str
    charged_error_bound_fraction: str
    hypotheses: tuple[ExploratoryTestReading, ...]
    cumulative_candidates: int
    hypothesis_ledger_ref: ArtifactRef | None
    hypothesis_ledger: HypothesisLedger | None
    research_stop_ref: ArtifactRef | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    research_stop: ExploratoryResearchStop | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    question_accounting: ExploratoryQuestionAccounting | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    validity_scope: Literal["finite_under_preregistered_paired_null"] = (
        "finite_under_preregistered_paired_null"
    )
    may_not_use_for: tuple[str, ...] = _FORBIDDEN


class _Frontier(_Strict):
    plan_ref: ArtifactRef
    receipts: tuple[ArtifactRef, ...] = Field(min_length=1, max_length=13)
    pending: _Look | None = None


class _ResearchTaskCurrentness(_Strict):
    """Monotonic local currentness head for one commissioned O2 task."""

    commission_ref: ArtifactRef
    stop_ref: ArtifactRef


class _RegistrationAnchor(_Strict):
    initial_ref: ArtifactRef
    look_reserved: bool = False


def _edge(ref: ArtifactRef, role: str) -> InputRef:
    if not ref.manifest_profile_sha256:
        raise ExploratoryMonitoringError("learning_exact_manifest_profile_required")
    return input_ref_from_artifact_ref(ref, role=role)


def _put(
    store: FileSystemCAS, body: BaseModel, kind: str, *, inputs: list[InputRef]
) -> ArtifactRef:
    return store.put_json(
        body.model_dump(mode="json", exclude_none=True),
        PutOptions(
            kind=kind,
            media_type="application/json",
            producer=_ISSUER,
            schema=SchemaInfo(name=kind, version=_VERSION),
            inputs=inputs,
        ),
        return_selected_profile=True,
    )


def _read[Model: BaseModel](
    store: FileSystemCAS, ref: ArtifactRef, kind: str, expected: type[Model]
) -> Model:
    _edge(ref, "selected")
    manifest = store.get_manifest(ref)
    if (
        ref.kind != kind
        or manifest.artifact_schema != SchemaInfo(name=kind, version=_VERSION)
        or manifest.producer != _ISSUER
    ):
        raise ExploratoryMonitoringError("monitoring_artifact_owner_or_schema_mismatch")
    return expected.model_validate_json(read_core_json_artifact_bytes(store, ref))


def _verifier(signer: MonitoringSigner) -> tuple[Ed25519Verifier, str]:
    verifier = Ed25519Verifier(strict_identity=True)
    key_id = verifier.load_trusted_key_pem(signer.public_key_pem.encode(), identity=signer.identity)
    return verifier, key_id


def _signature(store: FileSystemCAS, ref: ArtifactRef, signer: MonitoringSigner) -> None:
    verifier, key_id = _verifier(signer)
    verified = store.verify_signature(ref, verifier)
    if not verified.ok or verified.signer_identity != signer.identity or verified.key_id != key_id:
        raise ExploratoryMonitoringError("monitoring_source_signature_failed")


def persist_exploratory_plan(store: FileSystemCAS, plan: ExploratoryMonitoringPlan) -> ArtifactRef:
    """Prepare an exact plan artifact for the configured designer to sign."""
    return _put(store, plan, plan.KIND, inputs=_plan_inputs(plan))


def persist_exploratory_commission(
    store: FileSystemCAS, commission: ExploratoryResearchCommission
) -> ArtifactRef:
    """Prepare the owner-signed finite research assignment for signature."""
    return _put(store, commission, commission.KIND, inputs=_commission_inputs(commission))


def persist_exploratory_task_stop(
    store: FileSystemCAS, stop: ExploratoryResearchStop
) -> ArtifactRef:
    """Prepare an immutable task-owner stop record for signature."""
    return _put(store, stop, stop.KIND, inputs=_stop_inputs(stop))


def persist_exploratory_outcome_journal(
    store: FileSystemCAS, journal: ExploratoryOutcomeJournal
) -> ArtifactRef:
    """Prepare one exact look journal for its independent source holder to sign."""
    return _put(
        store,
        journal,
        journal.KIND,
        inputs=[_edge(journal.plan_ref, "plan"), _edge(journal.scope.policy_ref, "policy")],
    )


def _selected_plan(
    store: FileSystemCAS, plan_ref: ArtifactRef, trust: ExploratoryMonitoringTrust
) -> ExploratoryMonitoringPlan:
    plan = _read(store, plan_ref, ExploratoryMonitoringPlan.KIND, ExploratoryMonitoringPlan)
    _signature(store, plan_ref, trust.designer)
    if not store.verify(plan.scope.policy_ref).ok or list(
        store.get_manifest(plan_ref).inputs
    ) != _plan_inputs(plan):
        raise ExploratoryMonitoringError("monitoring_plan_lineage_mismatch")
    if plan.research_questions:
        if plan.commission_ref is None or trust.task_owner is None:
            raise ExploratoryMonitoringError("research_question_commission_unverified")
        commission = _read(
            store,
            plan.commission_ref,
            ExploratoryResearchCommission.KIND,
            ExploratoryResearchCommission,
        )
        _signature(store, plan.commission_ref, trust.task_owner)
        question_refs = {
            question.question_id: question.value_of_information_ref
            for question in plan.research_questions
        }
        if (
            list(store.get_manifest(plan.commission_ref).inputs) != _commission_inputs(commission)
            or commission.plan_id != plan.plan_id
            or commission.plan_content_sha256 != _plan_design_digest(plan)
            or commission.scope != plan.scope
            or commission.question_voi_refs != question_refs
            or commission.allowed_data_system != plan.scope.measurement_system
            or commission.issued_at > plan.registered_at
            or commission.deadline < plan.windows[-1].end
        ):
            raise ExploratoryMonitoringError("research_question_commission_plan_mismatch")
        values = tuple(
            _selected_question_value(store, question, plan.scope)
            for question in plan.research_questions
        )
        costs = tuple(
            row.get("cost_basis") for row in values if isinstance(row.get("cost_basis"), dict)
        )
        if len(costs) != len(values) or any(
            cost.get("unit") != commission.budget_unit
            or not isinstance(cost.get("total"), (int, float))
            for cost in costs
        ):
            raise ExploratoryMonitoringError("research_question_commission_budget_unit_mismatch")
        if sum(float(cost["total"]) for cost in costs) > commission.budget_ceiling:
            raise ExploratoryMonitoringError("research_question_commission_budget_exceeded")
    return plan


def _plan_inputs(plan: ExploratoryMonitoringPlan) -> list[InputRef]:
    """Bind the owner commission and every preselected VOI report into the O2 design."""
    return [
        _edge(plan.scope.policy_ref, "policy"),
        *([] if plan.commission_ref is None else [_edge(plan.commission_ref, "commission")]),
        *(
            _edge(question.value_of_information_ref, f"question_voi:{question.question_id}")
            for question in plan.research_questions
        ),
    ]


def _commission_inputs(commission: ExploratoryResearchCommission) -> list[InputRef]:
    return [
        _edge(commission.scope.policy_ref, "policy"),
        *(
            _edge(commission.question_voi_refs[question_id], f"question_voi:{question_id}")
            for question_id in sorted(commission.question_voi_refs)
        ),
    ]


def _plan_design_digest(plan: ExploratoryMonitoringPlan) -> str:
    """Hash the complete plan content without its commission pointer to avoid a ref cycle."""
    return content_hash(
        to_canonical_bytes(
            plan.model_dump(mode="json", exclude={"commission_ref"}, exclude_none=True)
        )
    )


def _stop_inputs(stop: ExploratoryResearchStop) -> list[InputRef]:
    edges = [
        _edge(stop.plan_ref, "plan"),
        _edge(stop.commission_ref, "commission"),
        _edge(stop.prior_ref, "previous"),
    ]
    if stop.interrupted_look is not None:
        edges.extend(
            (
                _edge(stop.interrupted_look.reference_ref, "interrupted_reference"),
                _edge(stop.interrupted_look.current_ref, "interrupted_current"),
            )
        )
    return edges


def _selected_question_value(
    store: FileSystemCAS,
    question: ExploratoryResearchQuestion,
    scope: MonitoringScope,
    *,
    valid_at: datetime | None = None,
) -> dict[str, object]:
    """Reopen a bound native VOI report and retain its exact question, value and cost."""
    from polisyos.core.artifacts import validate_core_model_json_artifact
    from polisyos.scientist.methods.search.measurement_voi import (
        MEASUREMENT_BASIS_REF,
        MEASUREMENT_COST_REF,
        MEASUREMENT_EXPERIMENT_REF,
        MeasurementCostBasis,
        MeasurementDecisionBasis,
        MeasurementExperiment,
        read_measurement_decision,
    )
    from polisyos.scientist.methods.search.voi_models import VOIDecisionType
    from polisyos.scientist.methods.search.voi_scheduler import (
        VOI_RUN_REPORT_KIND,
        load_voi_run_report,
        voi_run_report_inputs,
    )

    report_ref = question.value_of_information_ref
    if (
        report_ref.kind != VOI_RUN_REPORT_KIND
        or report_ref.media_type != "application/json"
        or report_ref.manifest_profile_sha256 is None
        or not store.verify(report_ref).ok
    ):
        raise ExploratoryMonitoringError("research_question_voi_report_unverified")
    report = load_voi_run_report(store, report_ref)
    manifest = store.get_manifest(report_ref)
    if manifest.inputs != voi_run_report_inputs(report):
        raise ExploratoryMonitoringError("research_question_voi_report_lineage_mismatch")

    records = tuple(
        row for row in report.decisions if row.decision_type is VOIDecisionType.MEASUREMENT
    )
    if len(records) != 1:
        raise ExploratoryMonitoringError("research_question_voi_decision_not_unique")
    record = records[0]
    roles_by_kind = {
        MeasurementDecisionBasis.ARTIFACT_KIND: MEASUREMENT_BASIS_REF,
        MeasurementExperiment.ARTIFACT_KIND: MEASUREMENT_EXPERIMENT_REF,
        MeasurementCostBasis.ARTIFACT_KIND: MEASUREMENT_COST_REF,
    }
    selected_inputs: dict[str, ArtifactRef] = {}
    for ref in record.input_refs:
        role = roles_by_kind.get(ref.kind)
        if role is None or role in selected_inputs or ref.manifest_profile_sha256 is None:
            raise ExploratoryMonitoringError("research_question_voi_input_set_mismatch")
        selected_inputs[role] = ref
    if set(selected_inputs) != set(roles_by_kind.values()):
        raise ExploratoryMonitoringError("research_question_voi_input_set_mismatch")
    experiment = validate_core_model_json_artifact(
        MeasurementExperiment,
        store,
        selected_inputs[MEASUREMENT_EXPERIMENT_REF],
    )

    projection = read_measurement_decision(
        store,
        report,
        report_ref=report_ref,
        run_id=report.run_id,
        selected_inputs=selected_inputs,
    )
    objectives = tuple(
        row
        for row in (projection.objectives if projection is not None else ())
        if row.objective == question.objective_id
    )
    if (
        projection is None
        or projection.status != "available"
        or projection.scope is None
        or projection.scope.population != scope.population
        or len(objectives) != 1
    ):
        raise ExploratoryMonitoringError("research_question_voi_scope_or_objective_mismatch")
    objective = objectives[0]
    if (
        objective.next_action != "request_measurement"
        or objective.request is None
        or objective.gross_evsi is None
        or objective.net_value is None
        or objective.gross_evsi < 0
        or objective.net_value < 0
        or projection.cost_basis is None
        or projection.cost_basis.experiment_ref != selected_inputs[MEASUREMENT_EXPERIMENT_REF]
        or projection.cost_basis.total > projection.cost_basis.cost_ceiling
        or objective.request.scope != projection.scope
        or objective.request.source != experiment.source
        or objective.request.addressee != experiment.source_addressee
        or objective.request.deadline != experiment.deliver_by
        or objective.request.cost_unit != projection.cost_basis.unit
        or objective.request.cost_ceiling != projection.cost_basis.cost_ceiling
    ):
        raise ExploratoryMonitoringError("research_question_voi_value_or_budget_unavailable")
    if valid_at is not None and valid_at >= objective.request.deadline:
        raise ExploratoryMonitoringError("research_question_case_measurement_deadline_elapsed")
    return {
        "report_ref": report_ref.model_dump(mode="json"),
        "objective": objective.model_dump(mode="json"),
        "cost_basis": {
            **projection.cost_basis.model_dump(mode="json"),
            "total": projection.cost_basis.total,
        },
    }


def _window_data(
    store: FileSystemCAS,
    operation: _Look,
    plan: ExploratoryMonitoringPlan,
    trust: ExploratoryMonitoringTrust,
    number: int,
) -> tuple[ExploratoryOutcomeJournal, ExploratoryOutcomeJournal]:
    sides = []
    for side, ref, signer in (
        ("reference", operation.reference_ref, trust.reference_holder),
        ("current", operation.current_ref, trust.current_holder),
    ):
        journal = _read(store, ref, ExploratoryOutcomeJournal.KIND, ExploratoryOutcomeJournal)
        _signature(store, ref, signer)
        if (
            journal.plan_ref != operation.plan_ref
            or journal.scope != plan.scope
            or journal.look != number
            or journal.window != plan.windows[number - 1]
            or journal.side != side
            or journal.sealed_at < journal.window.end
            or list(store.get_manifest(ref).inputs)
            != [
                _edge(operation.plan_ref, "plan"),
                _edge(plan.scope.policy_ref, "policy"),
            ]
        ):
            raise ExploratoryMonitoringError("monitoring_look_or_selected_source_mismatch")
        if journal.selection_process != "unchanged":
            raise ExploratoryMonitoringError("monitoring_observation_process_unqualified")
        sides.append(journal)
    before, after = sides
    if before.measurement_revision != after.measurement_revision:
        raise ExploratoryMonitoringError("monitoring_observation_revision_changed")
    return before, after


def _align_pairs(
    plan: ExploratoryMonitoringPlan,
    before: ExploratoryOutcomeJournal,
    after: ExploratoryOutcomeJournal,
    previous_keys: set[tuple[str, str]],
) -> tuple[dict[str, tuple[list[int], list[int]]], set[tuple[str, str]]]:
    hypotheses = {row.hypothesis_id for row in plan.hypotheses}
    by_side = [{(r.hypothesis_id, r.pair_id): r.value for r in j.rows} for j in (before, after)]
    left, right = by_side
    if (
        left.keys() != right.keys()
        or len(left) != len(before.rows)
        or len(right) != len(after.rows)
        or {h for h, _ in left} != hypotheses
        or not left.keys().isdisjoint(previous_keys)
    ):
        raise ExploratoryMonitoringError("monitoring_missing_or_repeated_pair_identity")
    pairs: dict[str, tuple[list[int], list[int]]] = {}
    for hypothesis in hypotheses:
        keys = sorted(k for k in left if k[0] == hypothesis)
        if len(keys) != plan.pairs_per_hypothesis:
            raise ExploratoryMonitoringError("monitoring_incomplete_preregistered_denominator")
        pairs[hypothesis] = ([left[k] for k in keys], [right[k] for k in keys])
    return pairs, set(left)


def _paired_look(
    plan: ExploratoryMonitoringPlan,
    number: int,
    pairs: dict[str, tuple[list[int], list[int]]],
) -> tuple[ExploratoryTestReading, ...]:
    readings = evaluate_exploratory_family(
        pairs=pairs,
        alpha_basis_points=plan.alpha_basis_points,
        look_number=number,
        planned_looks=len(plan.windows),
    )
    return tuple(
        ExploratoryTestReading(
            hypothesis_id=row.hypothesis_id,
            paired_observations=row.pairs,
            increases=row.increased,
            decreases=row.decreased,
            p_value_fraction=str(row.p_value),
            adjusted_q_fraction=str(row.adjusted_q),
            candidate=row.candidate,
        )
        for row in readings
    )


def _ledger_for_look(
    store: FileSystemCAS,
    plan: ExploratoryMonitoringPlan,
    operation: _Look,
    before: ExploratoryOutcomeJournal,
    after: ExploratoryOutcomeJournal,
    results: tuple[ExploratoryTestReading, ...],
    prior: HypothesisLedger | None,
) -> HypothesisLedger | None:
    measured_at = max(before.sealed_at, after.sealed_at)
    ledger = prior.model_copy(update={"generated_at": measured_at}) if prior is not None else None
    profiles = {x.hypothesis_id: x for x in plan.hypotheses}
    if plan.research_questions:
        results_by_id = {row.hypothesis_id: row for row in results}
        for question in plan.research_questions:
            question_results = tuple(results_by_id[item] for item in question.hypothesis_ids)
            if not any(row.candidate for row in question_results):
                continue
            question_value = _selected_question_value(store, question, plan.scope)
            candidate_key = _research_question_candidate_id(plan.scope, question, profiles)
            if ledger is not None and candidate_key in ledger.entries_by_ref():
                continue
            candidate = HypothesisLedgerEntry(
                candidate_id=candidate_key,
                candidate_ref=candidate_key,
                source_class="deterministic_producer",
                candidate_kind="preregistered_research_question",
                target_authority_slots=("operative_world_write", "posterior_write"),
                authority_envelope=CandidateAuthorityEnvelope(may_not_use_for=_FORBIDDEN),
                emitted_at=measured_at,
                content={
                    "research_question": question.model_dump(mode="json"),
                    "competing_hypotheses": [
                        {
                            **profiles[row.hypothesis_id].model_dump(mode="json"),
                            **row.model_dump(mode="json"),
                        }
                        for row in question_results
                    ],
                    "natively_recomputed_measurement_value": question_value,
                },
                provenance={
                    "look": before.look,
                    "window": before.window.model_dump(mode="json"),
                    "rule": plan.rule,
                    "planned_hypothesis_denominator": len(plan.windows) * len(plan.hypotheses),
                    "planned_question_denominator": (
                        len(plan.windows) * len(plan.research_questions)
                    ),
                    "plan_ref": operation.plan_ref.model_dump(mode="json"),
                    "reference_ref": operation.reference_ref.model_dump(mode="json"),
                    "current_ref": operation.current_ref.model_dump(mode="json"),
                },
            )
            ledger = (
                append_hypothesis_ledger_entry(ledger, candidate)
                if ledger is not None
                else HypothesisLedger(
                    run_id=plan.scope.stream_key(),
                    job_id=plan.plan_id,
                    generated_at=measured_at,
                    entries=(candidate,),
                )
            )
        return ledger

    for result in (r for r in results if r.candidate):
        candidate_key = f"{plan.scope.stream_key()}:{before.look}:{result.hypothesis_id}"
        candidate = HypothesisLedgerEntry(
            candidate_id=candidate_key,
            candidate_ref=candidate_key,
            source_class="deterministic_producer",
            candidate_kind="preregistered_outcome_shift",
            target_authority_slots=("operative_world_write", "posterior_write"),
            authority_envelope=CandidateAuthorityEnvelope(may_not_use_for=_FORBIDDEN),
            emitted_at=measured_at,
            content={
                **profiles[result.hypothesis_id].model_dump(mode="json"),
                **result.model_dump(mode="json"),
            },
            provenance={
                "look": before.look,
                "window": before.window.model_dump(mode="json"),
                "rule": plan.rule,
                "planned_denominator": len(plan.windows) * len(plan.hypotheses),
                "plan_ref": operation.plan_ref.model_dump(mode="json"),
                "reference_ref": operation.reference_ref.model_dump(mode="json"),
                "current_ref": operation.current_ref.model_dump(mode="json"),
            },
        )
        ledger = (
            append_hypothesis_ledger_entry(ledger, candidate)
            if ledger is not None
            else HypothesisLedger(
                run_id=plan.scope.stream_key(),
                job_id=plan.plan_id,
                generated_at=measured_at,
                entries=(candidate,),
            )
        )
    return ledger


def _research_question_candidate_id(
    scope: MonitoringScope,
    question: ExploratoryResearchQuestion,
    hypotheses: dict[str, ExploratoryHypothesis],
) -> str:
    """Keep presentation renames grouped while separating changed meanings/scopes."""
    question_profile = content_hash(
        to_canonical_bytes(
            {
                "scope": scope.model_dump(mode="json"),
                "question_id": question.question_id,
                "hypotheses": [
                    hypotheses[hypothesis_id].model_dump(mode="json")
                    for hypothesis_id in question.hypothesis_ids
                ],
                "objective_id": question.objective_id,
                "value_of_information_ref": question.value_of_information_ref.model_dump(
                    mode="json"
                ),
            }
        )
    )
    return f"research-question:{question.question_id}:{question_profile}"


def _receipt_inputs(receipt: _Receipt) -> list[InputRef]:
    operation = receipt.request.operation
    edges = [_edge(operation.plan_ref, "plan")]
    if isinstance(operation, _Look):
        edges.extend(
            (_edge(operation.reference_ref, "reference"), _edge(operation.current_ref, "current"))
        )
    if receipt.prior_ref is not None:
        edges.append(_edge(receipt.prior_ref, "previous"))
    if receipt.hypothesis_ledger_ref is not None:
        edges.append(_edge(receipt.hypothesis_ledger_ref, "hypothesis_ledger"))
    return edges


def _frontier_path(store: FileSystemCAS, scope: MonitoringScope) -> Path:
    return store.root / "exploratory-monitoring" / f"{scope.stream_key()}.json"


def _research_task_path(store: FileSystemCAS, plan: ExploratoryMonitoringPlan) -> Path | None:
    if plan.commission_ref is None:
        return None
    key = content_hash(to_canonical_bytes(plan.commission_ref.model_dump(mode="json")))
    return store.root / "exploratory-research-currentness" / f"{key}.json"


def _current_research_stop(
    store: FileSystemCAS,
    plan: ExploratoryMonitoringPlan,
    trust: ExploratoryMonitoringTrust,
) -> tuple[ArtifactRef, ExploratoryResearchStop] | None:
    """Resolve the monotonic task-owner head, verifying its immutable stop receipt."""
    path = _research_task_path(store, plan)
    if path is None or not path.is_file():
        return None
    state = _ResearchTaskCurrentness.model_validate_json(path.read_bytes())
    if (
        plan.commission_ref is None
        or state.commission_ref != plan.commission_ref
        or trust.task_owner is None
    ):
        raise ExploratoryMonitoringError("research_task_currentness_owner_mismatch")
    stop = _read(store, state.stop_ref, ExploratoryResearchStop.KIND, ExploratoryResearchStop)
    _signature(store, state.stop_ref, trust.task_owner)
    if stop.commission_ref != plan.commission_ref or list(
        store.get_manifest(state.stop_ref).inputs
    ) != _stop_inputs(stop):
        raise ExploratoryMonitoringError("research_task_currentness_receipt_mismatch")
    return state.stop_ref, stop


def _apply_research_stop(
    store: FileSystemCAS,
    stop_ref: ArtifactRef,
    stop: ExploratoryResearchStop,
    plan: ExploratoryMonitoringPlan,
    trust: ExploratoryMonitoringTrust,
) -> ArtifactRef:
    """Set one irreversible, owner-signed task stop before a pending O2 effect."""
    if plan.commission_ref is None or trust.task_owner is None:
        raise ExploratoryMonitoringError("research_task_stop_owner_unverified")
    _signature(store, stop_ref, trust.task_owner)
    if (
        stop.commission_ref != plan.commission_ref
        or stop.plan_ref.kind != ExploratoryMonitoringPlan.KIND
        or not store.verify(stop.prior_ref).ok
        or list(store.get_manifest(stop_ref).inputs) != _stop_inputs(stop)
    ):
        raise ExploratoryMonitoringError("research_task_stop_lineage_mismatch")
    path = _frontier_path(store, plan.scope)
    task_path = _research_task_path(store, plan)
    if task_path is None or not path.is_file():
        raise ExploratoryMonitoringError("monitoring_preregistration_not_committed")
    with file_lock(task_path.with_suffix(".lock")):
        current = _current_research_stop(store, plan, trust)
        frontier = _Frontier.model_validate_json(path.read_bytes())
        if frontier.plan_ref != stop.plan_ref or not frontier.receipts:
            raise ExploratoryMonitoringError("research_task_stop_plan_mismatch")
        if current is not None:
            selected_stop_ref, _ = current
            if artifact_ref_identity_key(selected_stop_ref) == artifact_ref_identity_key(stop_ref):
                return frontier.receipts[-1]
            raise ExploratoryMonitoringError("monitoring_research_task_already_stopped")
        if stop.prior_ref != frontier.receipts[-1]:
            raise ExploratoryMonitoringError("research_task_stop_prior_receipt_mismatch")
        if frontier.pending is not None and stop.interrupted_look != frontier.pending:
            raise ExploratoryMonitoringError("research_task_stop_pending_look_mismatch")
        if stop.interrupted_look is not None and (
            stop.interrupted_look.plan_ref != stop.plan_ref
            or stop.interrupted_look.reference_ref.manifest_profile_sha256 is None
            or stop.interrupted_look.current_ref.manifest_profile_sha256 is None
        ):
            raise ExploratoryMonitoringError("research_task_stop_selected_inputs_unbound")
        atomic_write_json(
            task_path,
            _ResearchTaskCurrentness(
                commission_ref=plan.commission_ref,
                stop_ref=stop_ref,
            ).model_dump(mode="json"),
        )
    return frontier.receipts[-1]


class _LookReplay(_Strict):
    ledger: HypothesisLedger | None = None
    pairs: frozenset[tuple[str, str]] = frozenset()
    measurement_revision: str | None = None
    question_candidate_occurrences: int = Field(default=0, ge=0)


def _replay_prefix(
    store: FileSystemCAS,
    frontier: _Frontier,
    plan: ExploratoryMonitoringPlan,
    trust: ExploratoryMonitoringTrust,
    position: int,
) -> tuple[_Receipt, _LookReplay]:
    prior = None
    replay = _LookReplay()
    for number, ref in enumerate(frontier.receipts[: position + 1]):
        receipt = _read(store, ref, _Receipt.KIND, _Receipt)
        operation = receipt.request.operation
        if (
            receipt.look != number
            or receipt.prior_ref != prior
            or operation.plan_ref != frontier.plan_ref
            or list(store.get_manifest(ref).inputs) != _receipt_inputs(receipt)
        ):
            raise ExploratoryMonitoringError("monitoring_look_history_mismatch")
        if number == 0:
            if (
                not isinstance(operation, _Register)
                or receipt.decision
                or receipt.hypothesis_ledger_ref is not None
            ):
                raise ExploratoryMonitoringError("monitoring_missing_original_registration")
        else:
            if not isinstance(operation, _Look) or number > len(plan.windows):
                raise ExploratoryMonitoringError("monitoring_missing_accounted_look")
            before, after = _window_data(store, operation, plan, trust, number)
            if replay.measurement_revision not in (None, after.measurement_revision):
                raise ExploratoryMonitoringError("monitoring_observation_revision_changed")
            pairs, keys = _align_pairs(plan, before, after, set(replay.pairs))
            decision = _paired_look(plan, number, pairs)
            decision_by_id = {row.hypothesis_id: row for row in decision}
            new_question_occurrences = sum(
                any(decision_by_id[item].candidate for item in question.hypothesis_ids)
                for question in plan.research_questions
            )
            expected = _ledger_for_look(
                store, plan, operation, before, after, decision, replay.ledger
            )
            ledger_ref = receipt.hypothesis_ledger_ref
            ledger = None
            if ledger_ref is not None:
                ledger = HypothesisLedger.model_validate(load_core_json_artifact(store, ledger_ref))
                manifest = store.get_manifest(ledger_ref)
                bare = receipt.model_copy(update={"hypothesis_ledger_ref": None})
                if (
                    manifest.kind != HYPOTHESIS_LEDGER_KIND
                    or manifest.artifact_schema is None
                    or manifest.artifact_schema.name != HYPOTHESIS_LEDGER_SCHEMA
                    or list(manifest.inputs) != _receipt_inputs(bare)
                ):
                    raise ExploratoryMonitoringError(
                        "monitoring_hypothesis_ledger_lineage_mismatch"
                    )
            if decision != receipt.decision:
                raise ExploratoryMonitoringError("monitoring_decision_replay_mismatch")
            if ledger != expected:
                raise ExploratoryMonitoringError("monitoring_candidate_or_risk_replay_mismatch")
            replay = _LookReplay(
                ledger=ledger,
                pairs=replay.pairs.union(keys),
                measurement_revision=after.measurement_revision,
                question_candidate_occurrences=(
                    replay.question_candidate_occurrences + new_question_occurrences
                ),
            )
        prior = ref
    return receipt, replay


def execute_exploratory_monitoring(
    store: FileSystemCAS,
    request: ExploratoryMonitoringRequest,
    *,
    trust: ExploratoryMonitoringTrust,
) -> ArtifactRef:
    """Commit registration/look effects or apply a signed owner stop at the effect boundary."""
    operation = request.operation
    if isinstance(operation, _Stop):
        stop = _read(
            store,
            operation.stop_ref,
            ExploratoryResearchStop.KIND,
            ExploratoryResearchStop,
        )
        plan = _selected_plan(store, stop.plan_ref, trust)
        return _apply_research_stop(store, operation.stop_ref, stop, plan, trust)
    if not isinstance(operation, (_Register, _Look)):
        raise ExploratoryMonitoringError("monitoring_request_operation_invalid")
    plan = _selected_plan(store, operation.plan_ref, trust)
    path = _frontier_path(store, plan.scope)
    with file_lock(path.with_suffix(".lock")):
        anchor_path = path.with_suffix(".registered")
        anchor = (
            _RegistrationAnchor.model_validate_json(anchor_path.read_bytes())
            if anchor_path.exists()
            else None
        )
        frontier = _Frontier.model_validate_json(path.read_bytes()) if path.exists() else None
        if frontier is not None and (
            anchor is None
            or anchor.initial_ref != frontier.receipts[0]
            or (len(frontier.receipts) > 1 and not anchor.look_reserved)
        ):
            raise ExploratoryMonitoringError("monitoring_registration_anchor_mismatch")
        if _current_research_stop(store, plan, trust) is not None:
            raise ExploratoryMonitoringError("monitoring_research_task_stopped")
        ledger = None
        if isinstance(operation, _Register):
            if frontier is not None:
                if frontier.plan_ref != operation.plan_ref:
                    raise ExploratoryMonitoringError("monitoring_preregistration_already_bound")
                _replay_prefix(store, frontier, plan, trust, len(frontier.receipts) - 1)
                return frontier.receipts[0]
            if anchor is not None:
                if anchor.look_reserved:
                    raise ExploratoryMonitoringError("monitoring_registered_history_missing")
                initial = _get_registration(store, anchor.initial_ref)
                if initial.request != request:
                    raise ExploratoryMonitoringError("monitoring_preregistration_already_bound")
                recovered = _Frontier(plan_ref=operation.plan_ref, receipts=(anchor.initial_ref,))
                if _current_research_stop(store, plan, trust) is not None:
                    raise ExploratoryMonitoringError("monitoring_research_task_stopped")
                atomic_write_json(path, recovered.model_dump(mode="json"))
                return anchor.initial_ref
            receipt = _Receipt(request=request, look=0)
            previous = ()
        else:
            if anchor is None or frontier is None or frontier.plan_ref != operation.plan_ref:
                raise ExploratoryMonitoringError("monitoring_preregistration_not_committed")
            previous = frontier.receipts
            number = len(previous)
            if number > len(plan.windows):
                raise ExploratoryMonitoringError("monitoring_look_budget_exhausted")
            if frontier.pending is not None and frontier.pending != operation:
                raise ExploratoryMonitoringError("monitoring_different_inputs_for_reserved_look")
            _, replay = _replay_prefix(store, frontier, plan, trust, number - 1)
            before, after = _window_data(store, operation, plan, trust, number)
            if replay.measurement_revision not in (None, after.measurement_revision):
                raise ExploratoryMonitoringError("monitoring_observation_revision_changed")
            pairs, _ = _align_pairs(plan, before, after, set(replay.pairs))
            if _current_research_stop(store, plan, trust) is not None:
                raise ExploratoryMonitoringError("monitoring_research_task_stopped")
            # Once computation may observe the comparisons, only these exact
            # selected journals can finish this look after an interrupted write.
            if frontier.pending is None:
                if not anchor.look_reserved:
                    marked = anchor.model_copy(update={"look_reserved": True})
                    atomic_write_json(anchor_path, marked.model_dump(mode="json"))
                reservation = frontier.model_copy(update={"pending": operation})
                atomic_write_json(path, reservation.model_dump(mode="json"))
            decision = _paired_look(plan, number, pairs)
            receipt = _Receipt(
                request=request, prior_ref=previous[-1], look=number, decision=decision
            )
            ledger = _ledger_for_look(
                store, plan, operation, before, after, decision, replay.ledger
            )
        task_path = _research_task_path(store, plan)
        effect_lock = (
            task_path.with_suffix(".lock")
            if task_path is not None
            else path.with_suffix(".effect.lock")
        )
        with file_lock(effect_lock):
            if _current_research_stop(store, plan, trust) is not None:
                raise ExploratoryMonitoringError("monitoring_research_task_stopped")
            if ledger is not None:
                result = persist_hypothesis_ledger(
                    ledger, store=store, inputs=_receipt_inputs(receipt)
                )
                default_ref = ArtifactRef(
                    artifact_id=str(result.artifact_id),
                    kind=result.kind,
                    media_type=result.media_type,
                )
                profile = artifact_manifest_profile_sha256(store.get_manifest(default_ref))
                ledger_ref = default_ref.model_copy(update={"manifest_profile_sha256": profile})
                store.get_manifest(ledger_ref)
                receipt = receipt.model_copy(update={"hypothesis_ledger_ref": ledger_ref})
            selected = _put(store, receipt, receipt.KIND, inputs=_receipt_inputs(receipt))
            next_frontier = _Frontier(plan_ref=operation.plan_ref, receipts=(*previous, selected))
            if isinstance(operation, _Register):
                registered = _RegistrationAnchor(initial_ref=selected)
                atomic_write_json(anchor_path, registered.model_dump(mode="json"))
            atomic_write_json(path, next_frontier.model_dump(mode="json"))
    return selected


def _get_registration(store: FileSystemCAS, ref: ArtifactRef) -> _Receipt:
    receipt = _read(store, ref, _Receipt.KIND, _Receipt)
    if (
        not isinstance(receipt.request.operation, _Register)
        or receipt.look != 0
        or receipt.prior_ref is not None
        or receipt.decision
        or receipt.hypothesis_ledger_ref is not None
        or list(store.get_manifest(ref).inputs) != _receipt_inputs(receipt)
    ):
        raise ExploratoryMonitoringError("monitoring_initial_registration_receipt_invalid")
    return receipt


def read_exploratory_monitoring(
    store: FileSystemCAS, ref: ArtifactRef, *, trust: ExploratoryMonitoringTrust
) -> ExploratoryMonitoringRead:
    """Reconcile the selected look and its preceding signed source history afresh."""
    selected = _read(store, ref, _Receipt.KIND, _Receipt)
    plan_ref = selected.request.operation.plan_ref
    plan = _selected_plan(store, plan_ref, trust)
    path = _frontier_path(store, plan.scope)
    anchor_path = path.with_suffix(".registered")
    if not path.is_file() or not anchor_path.is_file():
        raise ExploratoryMonitoringError("monitoring_exposure_frontier_missing")
    frontier = _Frontier.model_validate_json(path.read_bytes())
    anchor = _RegistrationAnchor.model_validate_json(anchor_path.read_bytes())
    research_stop = _current_research_stop(store, plan, trust)
    if research_stop is not None:
        _stop_ref, stop = research_stop
        if (
            stop.plan_ref != plan_ref
            or stop.prior_ref != frontier.receipts[-1]
            or (frontier.pending is not None and stop.interrupted_look != frontier.pending)
        ):
            raise ExploratoryMonitoringError("research_task_stop_currentness_mismatch")
    number = selected.look
    if (
        frontier.plan_ref != plan_ref
        or anchor.initial_ref != frontier.receipts[0]
        or (number > 0 and not anchor.look_reserved)
        or not 0 <= number < len(frontier.receipts)
        or artifact_ref_identity_key(frontier.receipts[number]) != artifact_ref_identity_key(ref)
    ):
        raise ExploratoryMonitoringError("monitoring_result_outside_committed_exposure_history")
    result, replay = _replay_prefix(store, frontier, plan, trust, number)
    planned = len(plan.hypotheses) * len(plan.windows)
    elapsed = len(plan.hypotheses) * number
    allocated = Fraction(plan.alpha_basis_points, 10_000 * planned)
    question_accounting = None
    if plan.research_questions:
        unique_questions = len(replay.ledger.entries) if replay.ledger is not None else 0
        question_accounting = ExploratoryQuestionAccounting(
            planned_opportunities=len(plan.research_questions) * len(plan.windows),
            observed_opportunities=len(plan.research_questions) * number,
            candidate_occurrences=replay.question_candidate_occurrences,
            unique_candidate_questions=unique_questions,
            deduplicated_occurrences=max(
                0, replay.question_candidate_occurrences - unique_questions
            ),
        )
    return ExploratoryMonitoringRead(
        result_ref=ref,
        plan_ref=plan_ref,
        rule=plan.rule,
        scope=plan.scope,
        look=number,
        prior_ref=result.prior_ref,
        planned_test_denominator=planned,
        observed_test_denominator=elapsed,
        remaining_looks=0 if research_stop is not None else len(plan.windows) - number,
        allocated_per_test_fraction=str(allocated),
        charged_error_bound_fraction=str(allocated * elapsed),
        hypotheses=result.decision,
        cumulative_candidates=len(replay.ledger.entries) if replay.ledger is not None else 0,
        hypothesis_ledger_ref=result.hypothesis_ledger_ref,
        hypothesis_ledger=replay.ledger,
        research_stop_ref=research_stop[0] if research_stop is not None else None,
        research_stop=research_stop[1] if research_stop is not None else None,
        question_accounting=question_accounting,
    )


def resolve_exploratory_question_case_opening(
    store: FileSystemCAS,
    *,
    result_ref: ArtifactRef,
    candidate_id: str,
    recipient_identity: str,
    tenant_id: str,
    cell_id: str,
    trust: ExploratoryMonitoringTrust,
    now: datetime | None = None,
) -> ExploratoryQuestionCaseOpening:
    """Reopen O2 provenance and authorize only the commissioned recipient's candidate handoff."""
    if type(result_ref) is not ArtifactRef or result_ref.kind != _Receipt.KIND:
        raise ExploratoryMonitoringError("research_question_case_result_ref_invalid")
    if not candidate_id or len(candidate_id) > 512:
        raise ExploratoryMonitoringError("research_question_case_candidate_id_invalid")
    if type(trust) is not ExploratoryMonitoringTrust:
        raise ExploratoryMonitoringError("research_question_case_trust_not_established")
    if not recipient_identity.strip():
        raise ExploratoryMonitoringError("research_question_case_recipient_not_authenticated")
    if (
        trust.tenant_id is None
        or trust.cell_id is None
        or trust.tenant_id != tenant_id
        or trust.cell_id != cell_id
    ):
        raise ExploratoryMonitoringError("research_question_case_trust_scope_mismatch")

    opened = read_exploratory_monitoring(store, result_ref, trust=trust)
    if opened.research_stop_ref is not None:
        raise ExploratoryMonitoringError("research_question_case_task_stopped")
    if opened.hypothesis_ledger_ref is None or opened.hypothesis_ledger is None:
        raise ExploratoryMonitoringError("research_question_case_candidate_missing")

    plan = _selected_plan(store, opened.plan_ref, trust)
    frontier_path = _frontier_path(store, plan.scope)
    if not frontier_path.is_file():
        raise ExploratoryMonitoringError("research_question_case_frontier_missing")
    frontier = _Frontier.model_validate_json(frontier_path.read_bytes())
    if (
        frontier.plan_ref != opened.plan_ref
        or not frontier.receipts
        or artifact_ref_identity_key(frontier.receipts[-1]) != artifact_ref_identity_key(result_ref)
    ):
        raise ExploratoryMonitoringError("research_question_case_result_not_latest")
    commission_ref = plan.commission_ref
    if commission_ref is None or trust.task_owner is None:
        raise ExploratoryMonitoringError("research_question_case_commission_missing")
    commission = _read(
        store,
        commission_ref,
        ExploratoryResearchCommission.KIND,
        ExploratoryResearchCommission,
    )
    _signature(store, commission_ref, trust.task_owner)
    if (
        commission.recipient_identity != recipient_identity
        or commission.plan_id != plan.plan_id
        or commission.scope != plan.scope
        or commission.plan_content_sha256 != _plan_design_digest(plan)
    ):
        raise ExploratoryMonitoringError("research_question_case_recipient_or_commission_mismatch")
    selected_at = now or datetime.now(UTC)
    if selected_at.tzinfo is None or selected_at.utcoffset() is None:
        raise ExploratoryMonitoringError("research_question_case_selection_time_not_aware")
    selected_at = selected_at.astimezone(UTC)
    if not commission.issued_at <= selected_at < commission.deadline:
        raise ExploratoryMonitoringError("research_question_case_commission_expired")

    entries = [
        entry for entry in opened.hypothesis_ledger.entries if entry.candidate_id == candidate_id
    ]
    if len(entries) != 1:
        raise ExploratoryMonitoringError("research_question_case_candidate_not_in_selected_ledger")
    entry = entries[0]
    if (
        entry.admission_state != "candidate_unverified"
        or entry.source_class != "deterministic_producer"
        or entry.candidate_kind != "preregistered_research_question"
        or entry.candidate_ref != candidate_id
        or entry.producer_validation_refs
        or entry.reader_validation_refs
    ):
        raise ExploratoryMonitoringError("research_question_case_candidate_posture_mismatch")
    hypotheses_by_id = {row.hypothesis_id: row for row in plan.hypotheses}
    raw_question = entry.content.get("research_question")
    matching_questions = [
        question
        for question in plan.research_questions
        if _research_question_candidate_id(plan.scope, question, hypotheses_by_id) == candidate_id
    ]
    if len(matching_questions) != 1:
        raise ExploratoryMonitoringError("research_question_case_candidate_question_invalid")
    question = matching_questions[0]
    if (
        not isinstance(raw_question, dict)
        or raw_question != question.model_dump(mode="json")
        or not set(question.hypothesis_ids).issubset(hypotheses_by_id)
        or commission.question_voi_refs.get(question.question_id)
        != question.value_of_information_ref
        or entry.provenance.get("plan_ref") != opened.plan_ref.model_dump(mode="json")
    ):
        raise ExploratoryMonitoringError("research_question_case_candidate_binding_mismatch")
    source_look = entry.provenance.get("look")
    if type(source_look) is not int or not 1 <= source_look <= len(plan.windows):
        raise ExploratoryMonitoringError("research_question_case_source_look_invalid")
    if selected_at < plan.windows[source_look - 1].end:
        raise ExploratoryMonitoringError("research_question_case_candidate_not_yet_observed")
    measurement_value = _selected_question_value(store, question, plan.scope, valid_at=selected_at)
    if measurement_value != entry.content.get("natively_recomputed_measurement_value"):
        raise ExploratoryMonitoringError("research_question_case_measurement_value_mismatch")
    return ExploratoryQuestionCaseOpening(
        action="open_candidate_case",
        result_ref=result_ref,
        hypothesis_ledger_ref=opened.hypothesis_ledger_ref,
        plan_ref=opened.plan_ref,
        commission_ref=commission_ref,
        candidate_id=candidate_id,
        question=question,
        competing_hypotheses=tuple(hypotheses_by_id[item] for item in question.hypothesis_ids),
        natively_recomputed_measurement_value=measurement_value,
        recipient_identity=commission.recipient_identity,
        commission_deadline=commission.deadline,
    )
