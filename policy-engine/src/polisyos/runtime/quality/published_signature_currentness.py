"""Reconcile a selected public signature roster and its continuing local custody."""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal, Never

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import (
    ArtifactRef,
    ArtifactTenantContextInfo,
    Ed25519Verifier,
    InputRef,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    input_ref_from_artifact_ref,
    read_core_json_artifact_bytes,
)
from polisyos.core.contracts import SelectedArtifactRef
from polisyos.core.security import AccessScope, PIIAccessLevel
from polisyos.runtime.http.services.control.observation_lifecycle import (
    ObservationCustodyCapacityError,
    ObservationLifecycleService,
    ObservationProfile,
    ObservationProvider,
)
from polisyos.runtime.quality.decision_basis_reissue import (
    DecisionBasisReissueTrust,
    read_decision_basis_reissue,
)
from polisyos.runtime.quality.institutional_event_intake import (
    InstitutionalAct,
    InstitutionalEventScope,
    InstitutionalEventTrust,
    read_institutional_event_intake,
)
from polisyos.scientist.governance.continuous import (
    GovernedPublicCustodyBinding,
    GovernedPublicSignatureObservation,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from datetime import datetime

    from polisyos.core.artifacts import Ed25519Signer, FileSystemCAS
    from polisyos.runtime.http.services.control.observation_lifecycle import (
        ObservationIntent,
        ObservationLifecycleRead,
    )
    from polisyos.scientist.governance.continuous import GovernedPublicRecordOwner

_Name = Annotated[str, Field(min_length=1, max_length=128)]
_Key = Annotated[str, Field(min_length=1, max_length=4096)]
_Cost = Annotated[Decimal, Field(gt=0, max_digits=12, decimal_places=6)]
_Coverage = Literal["not_established", "complete_for_selected_cut", "gap"]
_Disposition = Literal["monitored", "review_required", "protected_review_recorded"]
_INVENTORY = "runtime.published_signature_inventory"
_REACTION = "runtime.published_signature_protected_review"
_RESULT = "runtime.published_signature_currentness"
_PRODUCER = ProducerInfo(component="runtime.published_signature_currentness", version="1.0")


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")


class PublishedSignatureMember(_Record):
    """Enrol the actual signed subject alongside its scoped duty and required source."""

    binding: GovernedPublicCustodyBinding
    event_scope: InstitutionalEventScope
    mandatory_source_id: _Name
    mandatory_basis_ref: SelectedArtifactRef
    minimum_source_sequence: Annotated[int, Field(strict=True, ge=1, le=10_000)]
    obligation_ref: SelectedArtifactRef
    original_owner_id: _Name

    @property
    def review_due_at(self) -> datetime:
        """Use the issuance instant and the deadline interval admitted by the owner."""
        return self.binding.published_at + timedelta(seconds=self.binding.staleness_after_seconds)


class PublishedSignatureInventory(_Record):
    """A complete selected census from one independently verified role."""

    cohort_id: _Name
    role: Literal["operator", "independent_issuer"]
    signer_id: _Name
    captured_at: AwareDatetime
    members: tuple[PublishedSignatureMember, ...] = Field(min_length=1, max_length=128)

    @model_validator(mode="after")
    def _validate_census(self) -> PublishedSignatureInventory:
        ids = {member.binding.record_id for member in self.members}
        signatures = {str(member.binding.signature_ref.artifact_id) for member in self.members}
        if len(ids) != len(self.members) or len(signatures) != len(self.members):
            raise ValueError("signature_inventory_subject_repeated")
        for member in self.members:
            refs = (
                member.binding.signature_ref,
                member.binding.decision_packet_ref,
                member.event_scope.policy_ref,
            )
            if member.binding.published_at > self.captured_at:
                raise ValueError("signature_inventory_publication_after_cut")
            if any(ref.manifest_profile_sha256 is None for ref in refs):
                raise ValueError("signature_inventory_exact_subject_required")
        return self


class SignatureCustodySource(_Record):
    """Appoint a selected owner ledger, independent receipt verifier, and current intake."""

    record_id: _Name
    schedule_path: str = Field(min_length=1)
    ledger_path: str = Field(min_length=1)
    profile: ObservationProfile
    provider_account: _Name
    provider_public_key: str = Field(pattern=r"^[0-9a-f]{64}$")
    reader_id: _Name
    plan_id: _Name
    intake_ref: SelectedArtifactRef
    event_trust: InstitutionalEventTrust
    review_cost_usd: _Cost
    revision_ref: SelectedArtifactRef | None = None
    revision_trust: DecisionBasisReissueTrust | None = None

    @model_validator(mode="after")
    def _validate_appointment(self) -> SignatureCustodySource:
        if self.reader_id not in self.profile.readers:
            raise ValueError("signature_custody_reader_unappointed")
        if (self.revision_ref is None) != (self.revision_trust is None):
            raise ValueError("signature_custody_revision_verifier_required")
        return self


class PublishedSignatureCurrentnessTrust(_Record):
    """Independently pin both inventory signers and the exact active custody inputs."""

    cohort_id: _Name
    operator_id: _Name
    operator_public_key_pem: _Key
    issuer_id: _Name
    issuer_public_key_pem: _Key
    issuer_inventory_ref: SelectedArtifactRef
    sources: tuple[SignatureCustodySource, ...] = Field(min_length=1, max_length=128)

    @model_validator(mode="after")
    def _validate_roles(self) -> PublishedSignatureCurrentnessTrust:
        if self.operator_id == self.issuer_id or len(
            {source.record_id for source in self.sources}
        ) != len(self.sources):
            raise ValueError("signature_inventory_independent_roles_required")
        return self


class PublishedSignatureCurrentnessRequest(_Record):
    """Select the operator and independently emitted censuses at a named review cut."""

    operator_inventory_ref: SelectedArtifactRef
    issuer_inventory_ref: SelectedArtifactRef
    as_of: AwareDatetime


class SignatureCustodyObligation(_Record):
    """Exact obligations visible to the currently appointed local custodian."""

    binding: GovernedPublicCustodyBinding
    owner_id: _Name
    obligation_ref: SelectedArtifactRef
    review_due_at: AwareDatetime
    transfer_event_refs: tuple[ArtifactRef, ...]


class SignatureCurrentnessMemberRead(_Record):
    """Separate the signed window, observation coverage, and capacity for local response."""

    binding: GovernedPublicCustodyBinding
    review_due_at: AwareDatetime
    window: Literal["within_signed_window", "review_due"]
    coverage: _Coverage
    disposition: _Disposition
    reason_codes: tuple[str, ...]
    source_cursor: int
    mandatory_source_sequence: int
    latest_provider_receipt_ref: SelectedArtifactRef | None
    watch_status: str
    watch_edition_ref: SelectedArtifactRef
    ordinary_limit_usd: Decimal
    ordinary_spent_usd: Decimal
    ordinary_pending_usd: Decimal
    protected_available_usd: Decimal
    ledger_revision: int
    duty: SignatureCustodyObligation | None
    protected_receipt_ref: SelectedArtifactRef | None = None
    revision_status: Literal["unchanged", "review_required", "reissued"] | None = None
    successor_packet_ref: ArtifactRef | None = None
    native_reissue_ref: ArtifactRef | None = None


class _Projection(_Record):
    request: PublishedSignatureCurrentnessRequest
    rule_version: Literal["published-signature-currentness.v1"] = (
        "published-signature-currentness.v1"
    )
    input_scope: Literal["selected_local_signature_custody"] = "selected_local_signature_custody"
    authoritative_for: Literal["selected_local_signature_observations"] = (
        "selected_local_signature_observations"
    )
    census_status: Literal["reconciled", "limited"]
    issuer_record_ids: tuple[str, ...]
    operator_record_ids: tuple[str, ...]
    missing_record_ids: tuple[str, ...]
    extra_record_ids: tuple[str, ...]
    divergent_record_ids: tuple[str, ...]
    members: tuple[SignatureCurrentnessMemberRead, ...]


class PublishedSignatureCurrentnessRead(_Projection):
    """Evidence for the selected local signature census and independently reviewed duties."""

    result_ref: ArtifactRef


class _Reaction(_Record):
    binding: GovernedPublicCustodyBinding
    owner_id: _Name
    obligation_ref: SelectedArtifactRef
    duty_transfer_refs: tuple[ArtifactRef, ...]
    review_due_at: AwareDatetime
    issue: Literal["signed_window_expired", "mandatory_source_gap", "decision_basis_review"]
    cost_usd: _Cost


@dataclass(frozen=True, slots=True)
class _Selection:
    projection: _Projection
    member_by_id: dict[str, PublishedSignatureMember]
    source_by_id: dict[str, SignatureCustodySource]


def _edges(refs: Iterable[tuple[str, ArtifactRef]]) -> list[InputRef]:
    return [input_ref_from_artifact_ref(ref, role=role) for role, ref in refs]


def _put(
    store: FileSystemCAS,
    row: _Record,
    kind: str,
    refs: Iterable[tuple[str, ArtifactRef]],
    *,
    scope: InstitutionalEventScope | None = None,
) -> ArtifactRef:
    return store.put_json(
        row.model_dump(mode="json"),
        PutOptions(
            kind=kind,
            media_type="application/json",
            schema=SchemaInfo(name=kind, version="1.0"),
            producer=_PRODUCER,
            inputs=_edges(refs),
            tenant_context=ArtifactTenantContextInfo(
                tenant_id=scope.tenant_id, cell_id=scope.cell_id
            )
            if scope
            else None,
        ),
        return_selected_profile=True,
    )


def _read[T: _Record](store: FileSystemCAS, ref: ArtifactRef, kind: str, model: type[T]) -> T:
    if ref.manifest_profile_sha256 is None or not store.verify(ref).ok:
        raise ValueError("signature_custody_exact_artifact_unverified")
    manifest = store.get_manifest(ref)
    if (
        ref.kind != kind
        or ref.media_type != "application/json"
        or manifest.artifact_schema != SchemaInfo(name=kind, version="1.0")
        or manifest.producer != _PRODUCER
    ):
        raise ValueError("signature_custody_owner_schema_mismatch")
    return model.model_validate_json(read_core_json_artifact_bytes(store, ref))


def _inventory_refs(inventory: PublishedSignatureInventory) -> Iterable[tuple[str, ArtifactRef]]:
    for member in inventory.members:
        yield "governed_signature", member.binding.signature_ref
        yield "decision_packet", member.binding.decision_packet_ref
        yield "institutional_scope", member.event_scope.policy_ref
        yield "required_source", member.mandatory_basis_ref
        yield "custody_obligation", member.obligation_ref


def persist_published_signature_inventory(
    store: FileSystemCAS,
    inventory: PublishedSignatureInventory,
    signer: Ed25519Signer,
    *,
    operators: tuple[GovernedPublicRecordOwner, ...] = (),
) -> ArtifactRef:
    """Sign the stated census, re-entering each governed admission owner for operator input."""
    if inventory.role == "operator":
        if not operators:
            raise ValueError("signature_inventory_native_operator_required")
        admitted: dict[str, GovernedPublicCustodyBinding] = {}
        for operator in operators:
            for record_id in operator.issued_record_ids():
                binding = operator.resolve_selected_custody_binding(record_id)
                if record_id in admitted:
                    raise ValueError("signature_inventory_operator_subject_repeated")
                admitted[record_id] = binding
        if admitted != {member.binding.record_id: member.binding for member in inventory.members}:
            raise ValueError("signature_inventory_native_operator_denominator_mismatch")
    elif operators:
        raise ValueError("signature_inventory_independent_issuer_must_keep_own_denominator")
    ref = _put(store, inventory, _INVENTORY, _inventory_refs(inventory))
    store.sign_artifact(ref, signer, signer_identity=inventory.signer_id)
    return ref


def _read_inventory(
    store: FileSystemCAS,
    ref: ArtifactRef,
    *,
    role: Literal["operator", "independent_issuer"],
    identity: str,
    pem: str,
) -> tuple[PublishedSignatureInventory, str]:
    population = _read(store, ref, _INVENTORY, PublishedSignatureInventory)
    verifier = Ed25519Verifier(strict_identity=True)
    key = verifier.load_trusted_key_pem(pem.encode(), identity=identity)
    verified = store.verify_signature(ref, verifier)
    if (
        population.role != role
        or population.signer_id != identity
        or not verified.ok
        or verified.key_id != key
        or verified.signer_identity != identity
        or store.get_manifest(ref).inputs != _edges(_inventory_refs(population))
    ):
        raise ValueError("signature_inventory_untrusted")
    return population, key


def _watch_service(
    store: FileSystemCAS,
    config: SignatureCustodySource,
    *,
    now: datetime,
    writable: bool = False,
) -> ObservationLifecycleService:
    def deny_dispatch(_intent: ObservationIntent) -> Never:
        raise ValueError("signature_custody_paid_dispatch_unsupported")

    key = bytes.fromhex(config.provider_public_key)
    provider = (
        ObservationProvider(config.provider_account, key, deny_dispatch, deny_dispatch)
        if writable
        else ObservationProvider.read_only(account_id=config.provider_account, verification_key=key)
    )
    return ObservationLifecycleService(
        schedule_path=Path(config.schedule_path),
        ledger_path=Path(config.ledger_path),
        store=store,
        profile=config.profile,
        provider=provider,
        clock=lambda: now,
    )


def _read_scope(config: SignatureCustodySource) -> AccessScope:
    return AccessScope(
        tenant_id=config.profile.tenant_id,
        cell_id=config.profile.cell_id,
        principal_type="user",
        user_sub=config.reader_id,
        roles=frozenset(),
        max_pii_tier=PIIAccessLevel.NONE,
        mfa_verified=False,
    )


def _resolve_duty(
    store: FileSystemCAS,
    member: PublishedSignatureMember,
    config: SignatureCustodySource,
    as_of: datetime,
) -> SignatureCustodyObligation | None:
    intake = read_institutional_event_intake(store, config.intake_ref, trust=config.event_trust)
    if intake.request.scope != member.event_scope:
        raise ValueError("signature_custody_institutional_subject_mismatch")
    if (
        intake.transition_status != "reconciled"
        or intake.request.as_of != as_of
        or intake.request.known_at != as_of
        or any(
            not cut.windows
            or cut.windows[0].start > member.binding.published_at
            or cut.windows[-1].end < as_of
            for cut in intake.coverage
        )
    ):
        return None
    active_owner = member.original_owner_id
    transfers: list[ArtifactRef] = []
    facts = sorted(
        intake.active_events,
        key=lambda row: (row.event.effective_at, row.event.source_id, row.event.sequence),
    )
    last_effective_at = None
    for row in facts:
        if not isinstance(row.fact, InstitutionalAct) or row.fact.decision != "duty_transferred":
            continue
        if (
            row.fact.from_owner != active_owner
            or row.fact.to_owner is None
            or row.event.effective_at <= member.binding.published_at
            or row.event.effective_at == last_effective_at
        ):
            return None
        active_owner = row.fact.to_owner
        transfers.append(row.event_ref)
        last_effective_at = row.event.effective_at
    if active_owner not in config.profile.operators:
        return None
    return SignatureCustodyObligation(
        binding=member.binding,
        owner_id=active_owner,
        obligation_ref=member.obligation_ref,
        review_due_at=member.review_due_at,
        transfer_event_refs=tuple(transfers),
    )


def _reaction(
    member: PublishedSignatureMember,
    row: SignatureCurrentnessMemberRead,
    config: SignatureCustodySource,
) -> _Reaction | None:
    if row.duty is None:
        return None
    if row.window == "review_due":
        issue = "signed_window_expired"
    elif row.coverage == "gap":
        issue = "mandatory_source_gap"
    elif row.revision_status in {"review_required", "reissued"}:
        issue = "decision_basis_review"
    else:
        return None
    return _Reaction(
        binding=member.binding,
        owner_id=row.duty.owner_id,
        obligation_ref=member.obligation_ref,
        duty_transfer_refs=row.duty.transfer_event_refs,
        review_due_at=member.review_due_at,
        issue=issue,
        cost_usd=config.review_cost_usd,
    )


def _reaction_refs(reaction: _Reaction) -> list[tuple[str, ArtifactRef]]:
    return [
        ("signature", reaction.binding.signature_ref),
        ("obligation", reaction.obligation_ref),
        *(("verified_duty_transfer", ref) for ref in reaction.duty_transfer_refs),
    ]


def _verify_paid_reaction(
    store: FileSystemCAS,
    watch: ObservationLifecycleRead,
    reaction: _Reaction,
) -> SelectedArtifactRef | None:
    for slot in watch.custody_reactions:
        receipt = slot.receipt
        if (
            receipt.obligation_ref != reaction.obligation_ref
            or receipt.cost_usd != reaction.cost_usd
        ):
            continue
        selected = _read(store, receipt.reaction_ref, _REACTION, _Reaction)
        if selected == reaction:
            if store.get_manifest(receipt.reaction_ref).inputs != _edges(_reaction_refs(reaction)):
                raise ValueError("signature_custody_reaction_lineage_mismatch")
            return slot.receipt_ref
    return None


def _review_member(
    store: FileSystemCAS,
    member: PublishedSignatureMember,
    config: SignatureCustodySource,
    as_of: datetime,
) -> SignatureCurrentnessMemberRead:
    scope = member.event_scope
    if (scope.tenant_id, scope.cell_id, scope.audience) != (
        config.profile.tenant_id,
        config.profile.cell_id,
        config.profile.audience,
    ) or member.obligation_ref not in config.profile.custody_obligation_refs:
        raise ValueError("signature_custody_watch_subject_mismatch")
    duty = _resolve_duty(store, member, config, as_of)
    watch = _watch_service(store, config, now=as_of).read(_read_scope(config), config.plan_id)
    progress = next(
        (row for row in watch.source_progress if row.source_id == member.mandatory_source_id), None
    )
    if (
        progress is None
        or progress.basis_ref != member.mandatory_basis_ref
        or progress.requested_through < member.minimum_source_sequence
    ):
        raise ValueError("signature_custody_source_obligation_mismatch")
    coverage: _Coverage = "not_established"
    if progress.latest_receipt_ref is not None:
        coverage = (
            "gap"
            if progress.verified_through < member.minimum_source_sequence
            else "complete_for_selected_cut"
        )
    revision = None
    if config.revision_ref is not None and config.revision_trust is not None:
        revision = read_decision_basis_reissue(
            store, config.revision_ref, trust=config.revision_trust
        )
        if (
            revision.request.current_intake_ref != config.intake_ref
            or revision.request.original_packet_ref != member.binding.decision_packet_ref
        ):
            raise ValueError("signature_custody_revision_mismatch")
    expired = as_of >= member.review_due_at
    reasons: list[str] = []
    if expired:
        reasons.append("signed_window_expired")
    if coverage != "complete_for_selected_cut":
        reasons.append(
            "mandatory_source_gap" if coverage == "gap" else "mandatory_source_unobserved"
        )
    if duty is None:
        reasons.append("custody_duty_unverified")
    if revision is not None and revision.status != "unchanged":
        reasons.append("decision_basis_changed")
    result = SignatureCurrentnessMemberRead(
        binding=member.binding,
        review_due_at=member.review_due_at,
        window="review_due" if expired else "within_signed_window",
        coverage=coverage,
        disposition="review_required" if reasons else "monitored",
        reason_codes=tuple(reasons),
        source_cursor=progress.verified_through,
        mandatory_source_sequence=member.minimum_source_sequence,
        latest_provider_receipt_ref=progress.latest_receipt_ref,
        watch_status=watch.status,
        watch_edition_ref=watch.edition_ref,
        ordinary_limit_usd=watch.accounting.ordinary_limit_usd,
        ordinary_spent_usd=watch.accounting.spent_usd,
        ordinary_pending_usd=watch.accounting.pending_usd,
        protected_available_usd=watch.accounting.protected_available_usd,
        ledger_revision=watch.accounting.ledger_revision,
        duty=duty,
        revision_status=revision.status if revision else None,
        successor_packet_ref=revision.request.successor_packet_ref if revision else None,
        native_reissue_ref=revision.native_reissue_ref if revision else None,
    )
    expected_reaction = _reaction(member, result, config)
    if expected_reaction is None:
        return result
    settled = _verify_paid_reaction(store, watch, expected_reaction)
    if settled is not None:
        return result.model_copy(
            update={
                "disposition": "protected_review_recorded",
                "protected_receipt_ref": settled,
            }
        )
    if watch.accounting.protected_available_usd < config.review_cost_usd:
        return result.model_copy(
            update={"reason_codes": (*result.reason_codes, "protected_reserve_insufficient")}
        )
    return result


def _reconcile(
    store: FileSystemCAS,
    request: PublishedSignatureCurrentnessRequest,
    trust: PublishedSignatureCurrentnessTrust,
) -> _Selection:
    if request.issuer_inventory_ref != trust.issuer_inventory_ref:
        raise ValueError("signature_inventory_issuer_head_mismatch")
    operator, operator_key = _read_inventory(
        store,
        request.operator_inventory_ref,
        role="operator",
        identity=trust.operator_id,
        pem=trust.operator_public_key_pem,
    )
    issuer, issuer_key = _read_inventory(
        store,
        request.issuer_inventory_ref,
        role="independent_issuer",
        identity=trust.issuer_id,
        pem=trust.issuer_public_key_pem,
    )
    if (
        operator_key == issuer_key
        or operator.cohort_id != trust.cohort_id
        or issuer.cohort_id != trust.cohort_id
        or operator.captured_at != issuer.captured_at
        or issuer.captured_at > request.as_of
    ):
        raise ValueError("signature_inventory_independent_cut_mismatch")
    expected = {member.binding.record_id: member for member in issuer.members}
    supplied = {member.binding.record_id: member for member in operator.members}
    configs = {source.record_id: source for source in trust.sources}
    missing = tuple(sorted(expected.keys() - supplied.keys()))
    extra = tuple(sorted(supplied.keys() - expected.keys()))
    divergent = tuple(
        sorted(key for key in expected.keys() & supplied.keys() if expected[key] != supplied[key])
    )
    limited = any((missing, extra, divergent))
    if expected.keys() != configs.keys():
        raise ValueError("signature_custody_watch_denominator_mismatch")
    values = (
        ()
        if limited
        else tuple(
            _review_member(store, expected[key], configs[key], request.as_of)
            for key in sorted(expected)
        )
    )
    return _Selection(
        _Projection(
            request=request,
            census_status="limited" if limited else "reconciled",
            issuer_record_ids=tuple(sorted(expected)),
            operator_record_ids=tuple(sorted(supplied)),
            missing_record_ids=missing,
            extra_record_ids=extra,
            divergent_record_ids=divergent,
            members=values,
        ),
        expected,
        configs,
    )


def _result_refs(
    projection: _Projection,
    trust: PublishedSignatureCurrentnessTrust,
) -> Iterable[tuple[str, ArtifactRef]]:
    yield "operator_inventory", projection.request.operator_inventory_ref
    yield "independent_issuer_inventory", projection.request.issuer_inventory_ref
    if projection.census_status == "limited":
        return
    for source in sorted(trust.sources, key=lambda source: source.record_id):
        yield "institutional_intake", source.intake_ref
        if source.revision_ref is not None:
            yield "decision_basis_revision", source.revision_ref
    for row in projection.members:
        yield "watch_edition", row.watch_edition_ref
        if row.latest_provider_receipt_ref is not None:
            yield "source_delivery", row.latest_provider_receipt_ref
        if row.protected_receipt_ref is not None:
            yield "protected_reaction", row.protected_receipt_ref


def execute_published_signature_currentness(
    store: FileSystemCAS,
    request: PublishedSignatureCurrentnessRequest,
    *,
    trust: PublishedSignatureCurrentnessTrust,
) -> ArtifactRef:
    """Persist a selected real custody read, including a visibly incomplete denominator."""
    selection = _reconcile(store, request, trust)
    row = selection.projection
    return _put(store, row, _RESULT, _result_refs(row, trust))


def read_published_signature_currentness(
    store: FileSystemCAS,
    ref: ArtifactRef,
    *,
    trust: PublishedSignatureCurrentnessTrust,
) -> PublishedSignatureCurrentnessRead:
    """Reverify the complete independent census, cut, and live native accounting."""
    stored = _read(store, ref, _RESULT, _Projection)
    selection = _reconcile(store, stored.request, trust)
    if stored != selection.projection or store.get_manifest(ref).inputs != _edges(
        _result_refs(stored, trust)
    ):
        raise ValueError("signature_custody_projection_replay_mismatch")
    return PublishedSignatureCurrentnessRead(result_ref=ref, **stored.model_dump())


def _authorized_duty(
    selection: _Selection,
    record_id: str,
    scope: AccessScope,
) -> tuple[SignatureCurrentnessMemberRead, SignatureCustodyObligation]:
    for row in selection.projection.members:
        if row.binding.record_id != record_id or row.duty is None:
            continue
        event_scope = selection.member_by_id[record_id].event_scope
        if (
            scope.principal_type == "user"
            and scope.user_sub == row.duty.owner_id
            and (scope.tenant_id, scope.cell_id) == (event_scope.tenant_id, event_scope.cell_id)
        ):
            return row, row.duty
    raise PermissionError("signature_custody_duty_unappointed")


def read_published_signature_obligation(
    store: FileSystemCAS,
    request: PublishedSignatureCurrentnessRequest,
    record_id: str,
    *,
    trust: PublishedSignatureCurrentnessTrust,
    scope: AccessScope,
) -> SignatureCustodyObligation:
    """Read the exact obligation only for its confirmed scoped successor or duty holder."""
    _, duty = _authorized_duty(_reconcile(store, request, trust), record_id, scope)
    return duty


def record_published_signature_reaction(
    store: FileSystemCAS,
    request: PublishedSignatureCurrentnessRequest,
    record_id: str,
    *,
    trust: PublishedSignatureCurrentnessTrust,
    scope: AccessScope,
    now: datetime,
) -> ArtifactRef:
    """Record one protective review against its verified duty and distinct reserve."""
    if now.utcoffset() is None or request.as_of != now:
        raise ValueError("signature_custody_current_cut_required")
    selected = _reconcile(store, request, trust)
    row, _ = _authorized_duty(selected, record_id, scope)
    member, config = selected.member_by_id[record_id], selected.source_by_id[record_id]
    reaction = _reaction(member, row, config)
    if reaction is None:
        raise ValueError("signature_custody_review_trigger_missing")
    selected_ref = SelectedArtifactRef.model_validate(
        _put(
            store, reaction, _REACTION, _reaction_refs(reaction), scope=member.event_scope
        ).model_dump()
    )
    service = _watch_service(store, config, now=now, writable=True)
    # Replay will read the current uncovered allocation on capacity refusal.
    with suppress(ObservationCustodyCapacityError):
        service.record_custody_reaction(
            scope,
            config.plan_id,
            obligation_ref=member.obligation_ref,
            reaction_ref=selected_ref,
            cost_usd=config.review_cost_usd,
        )
    return execute_published_signature_currentness(store, request, trust=trust)


def make_public_signature_observation_reader(
    store: FileSystemCAS,
    select_receipt: Callable[[], ArtifactRef | None],
    *,
    trust: PublishedSignatureCurrentnessTrust,
) -> Callable[[GovernedPublicCustodyBinding], GovernedPublicSignatureObservation | None]:
    """Install a read-only adapter from a pinned exact receipt to the ordinary public owner."""

    def read(binding: GovernedPublicCustodyBinding) -> GovernedPublicSignatureObservation | None:
        ref = select_receipt()
        if ref is None:
            return None
        result = read_published_signature_currentness(store, ref, trust=trust)
        row = next((item for item in result.members if item.binding == binding), None)
        if row is None:
            return None
        return GovernedPublicSignatureObservation(
            binding=row.binding,
            observed_at=result.request.as_of,
            coverage=row.coverage,
            disposition=row.disposition,
        )

    return read
