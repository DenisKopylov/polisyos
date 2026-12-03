"""Record complete exploratory observation looks in the native hypothesis ledger."""

from __future__ import annotations

from fractions import Fraction
from typing import TYPE_CHECKING, Annotated, ClassVar, Literal, Self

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
    rivals: tuple[_ID, ...] = Field(min_length=1, max_length=12)
    next_observation_cost_minor: int = Field(ge=0, le=10**12)
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")]


class ExploratoryMonitoringPlan(_Strict):
    """Fixed finite look family and exact paired-null rule under a signed local design."""

    KIND: ClassVar[str] = "runtime.quality.exploratory_monitoring_plan"
    scope: MonitoringScope
    plan_id: _ID
    registered_at: AwareDatetime
    windows: tuple[MonitoringLookWindow, ...] = Field(min_length=1, max_length=12)
    hypotheses: tuple[ExploratoryHypothesis, ...] = Field(min_length=1, max_length=64)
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

    designer: MonitoringSigner
    reference_holder: MonitoringSigner
    current_holder: MonitoringSigner

    @model_validator(mode="after")
    def _check_separation(self) -> Self:
        roles = (self.designer, self.reference_holder, self.current_holder)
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


class ExploratoryMonitoringRequest(_Strict):
    """Register a signed design or admit one next predeclared outcome look."""

    operation: Annotated[_Register | _Look, Field(discriminator="kind")]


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
    validity_scope: Literal["finite_under_preregistered_paired_null"] = (
        "finite_under_preregistered_paired_null"
    )
    may_not_use_for: tuple[str, ...] = _FORBIDDEN


class _Frontier(_Strict):
    plan_ref: ArtifactRef
    receipts: tuple[ArtifactRef, ...] = Field(min_length=1, max_length=13)
    pending: _Look | None = None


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
    return _put(store, plan, plan.KIND, inputs=[_edge(plan.scope.policy_ref, "policy")])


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
    if not store.verify(plan.scope.policy_ref).ok or list(store.get_manifest(plan_ref).inputs) != [
        _edge(plan.scope.policy_ref, "policy")
    ]:
        raise ExploratoryMonitoringError("monitoring_plan_lineage_mismatch")
    return plan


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


class _LookReplay(_Strict):
    ledger: HypothesisLedger | None = None
    pairs: frozenset[tuple[str, str]] = frozenset()
    measurement_revision: str | None = None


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
            expected = _ledger_for_look(plan, operation, before, after, decision, replay.ledger)
            ledger_ref = receipt.hypothesis_ledger_ref
            ledger = None
            if ledger_ref is not None:
                ledger = HypothesisLedger.model_validate_json(
                    read_core_json_artifact_bytes(store, ledger_ref)
                )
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
            if decision != receipt.decision or ledger != expected:
                raise ExploratoryMonitoringError("monitoring_candidate_or_risk_replay_mismatch")
            replay = _LookReplay(
                ledger=ledger,
                pairs=replay.pairs.union(keys),
                measurement_revision=after.measurement_revision,
            )
        prior = ref
    return receipt, replay


def execute_exploratory_monitoring(
    store: FileSystemCAS,
    request: ExploratoryMonitoringRequest,
    *,
    trust: ExploratoryMonitoringTrust,
) -> ArtifactRef:
    """Commit a preregistration or a complete next look under one locked stream frontier."""
    operation = request.operation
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
            ledger = _ledger_for_look(plan, operation, before, after, decision, replay.ledger)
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
    return ExploratoryMonitoringRead(
        result_ref=ref,
        plan_ref=plan_ref,
        rule=plan.rule,
        scope=plan.scope,
        look=number,
        prior_ref=result.prior_ref,
        planned_test_denominator=planned,
        observed_test_denominator=elapsed,
        remaining_looks=len(plan.windows) - number,
        allocated_per_test_fraction=str(allocated),
        charged_error_bound_fraction=str(allocated * elapsed),
        hypotheses=result.decision,
        cumulative_candidates=len(replay.ledger.entries) if replay.ledger is not None else 0,
        hypothesis_ledger_ref=result.hypothesis_ledger_ref,
        hypothesis_ledger=replay.ledger,
    )
