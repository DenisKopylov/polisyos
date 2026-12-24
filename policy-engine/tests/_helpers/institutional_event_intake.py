"""Issue controlled institutional source material for shared lifecycle tests."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Literal

from polisyos.core.artifacts import (
    Ed25519Signer,
    KeyPair,
)
from polisyos.runtime.quality.institutional_event_intake import (
    InstitutionalAct,
    InstitutionalActInstrument,
    InstitutionalAppeal,
    InstitutionalCorrection,
    InstitutionalEventAppointment,
    InstitutionalEventIntakeRequest,
    InstitutionalEventTrust,
    InstitutionalEvidenceEvent,
    InstitutionalExecution,
    InstitutionalHarmSignal,
    InstitutionalIntent,
    InstitutionalOutcome,
    InstitutionalSourceCut,
    InstitutionalSourceMember,
    InstitutionalSourceSelection,
    InstitutionalSourceTrust,
    InstitutionalSourceWindow,
    InstitutionalWithdrawal,
    execute_institutional_event_intake,
    persist_institutional_act_instrument,
    persist_institutional_event_appointment,
    persist_institutional_evidence_event,
    persist_institutional_source_cut,
)

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactRef, FileSystemCAS
    from polisyos.runtime.quality.institutional_event_intake import InstitutionalEventScope

EVENT_FIXTURE_START = datetime(2026, 7, 1, tzinfo=UTC)

type EventBody = (
    InstitutionalAct
    | InstitutionalAppeal
    | InstitutionalCorrection
    | InstitutionalExecution
    | InstitutionalHarmSignal
    | InstitutionalIntent
    | InstitutionalOutcome
    | InstitutionalWithdrawal
)
type Permission = Literal[
    "intent",
    "act",
    "duty_transferred",
    "execution",
    "outcome",
    "harm_signal",
    "correction",
    "withdrawal",
    "appeal",
]
_PERMISSIONS: tuple[Permission, ...] = (
    "intent",
    "act",
    "duty_transferred",
    "execution",
    "outcome",
    "correction",
    "withdrawal",
    "appeal",
)


@dataclass(frozen=True)
class InstitutionalTestSigner:
    """Hold one controlled issuer or independent source-custodian key."""

    identity: str
    key: KeyPair = field(default_factory=KeyPair.generate)

    @property
    def pem(self) -> str:
        """Expose the public verification side of the fixture key."""
        return self.key.public_pem().decode()

    def sign(self, store: FileSystemCAS, ref: ArtifactRef) -> ArtifactRef:
        """Sign this exact artifact profile using the controlled identity."""
        store.sign_artifact(ref, Ed25519Signer(self.key.private_key), signer_identity=self.identity)
        return ref


@dataclass
class InstitutionalTestEmitter:
    """Build one real signed history and its sequence of independent source seals."""

    store: FileSystemCAS
    source_id: str
    scope: InstitutionalEventScope
    institution: str
    issuer: InstitutionalTestSigner
    custodian: InstitutionalTestSigner
    appointment_ref: ArtifactRef
    start: datetime
    members: list[InstitutionalSourceMember] = field(default_factory=list)
    history: list[tuple[InstitutionalSourceCut, ArtifactRef]] = field(default_factory=list)

    def act(
        self,
        issued_at: datetime,
        *,
        decision: Literal["adopted", "duty_transferred"] = "adopted",
        norm_id: str | None = None,
        provision_id: str | None = None,
        from_owner: str | None = None,
        to_owner: str | None = None,
        instrument_id: str = "test-instrument",
        version: str = "v1",
    ) -> InstitutionalAct:
        """Issue the separate instrument required for a concrete act fact."""
        instrument = InstitutionalActInstrument(
            instrument_id=instrument_id,
            version=version,
            scope=self.scope,
            issuer_id=self.issuer.identity,
            issued_at=issued_at,
            decision=decision,
            norm_id=norm_id,
            provision_id=provision_id,
            from_owner=from_owner,
            to_owner=to_owner,
        )
        ref = self.issuer.sign(
            self.store, persist_institutional_act_instrument(self.store, instrument)
        )
        return InstitutionalAct(
            decision=decision,
            instrument_ref=ref,
            norm_id=norm_id,
            provision_id=provision_id,
            from_owner=from_owner,
            to_owner=to_owner,
        )

    def record(
        self,
        fact: EventBody,
        *,
        received_at: datetime,
        effective_at: datetime | None = None,
        issued_at: datetime | None = None,
        appointment_ref: ArtifactRef | None = None,
    ) -> ArtifactRef:
        """Emit a signed event and reserve its actual catalog sequence position."""
        event = InstitutionalEvidenceEvent(
            source_id=self.source_id,
            issuer_id=self.issuer.identity,
            sequence=len(self.members) + 1,
            scope=self.scope,
            appointment_ref=appointment_ref or self.appointment_ref,
            issued_at=issued_at or received_at,
            received_at=received_at,
            effective_at=effective_at or issued_at or received_at,
            fact=fact,
        )
        ref = self.issuer.sign(self.store, persist_institutional_evidence_event(self.store, event))
        self.stage(ref, received_at)
        return ref

    def stage(self, ref: ArtifactRef, received_at: datetime) -> None:
        """Deliver a physical receipt by reference for independent source enumeration."""
        self.members.append(
            InstitutionalSourceMember(
                sequence=len(self.members) + 1, event_ref=ref, received_at=received_at
            )
        )

    def seal(self, end: datetime, *, window_id: str | None = None) -> ArtifactRef:
        """Append a fully enumerated bounded source window and sign the new cut."""
        previous = self.history[-1] if self.history else None
        windows = previous[0].windows if previous else ()
        start = windows[-1].end if windows else self.start
        window = InstitutionalSourceWindow(
            window_id=window_id or f"{self.source_id}-window-{len(windows) + 1}",
            start=start,
            end=end,
            members=tuple(member for member in self.members if start <= member.received_at < end),
        )
        cut = InstitutionalSourceCut(
            source_id=self.source_id,
            institution=self.institution,
            scope=self.scope,
            sealed_at=end,
            previous_ref=previous[1] if previous else None,
            windows=(*windows, window),
        )
        ref = self.custodian.sign(self.store, persist_institutional_source_cut(self.store, cut))
        self.history.append((cut, ref))
        return ref

    def selection(
        self,
        known_at: datetime,
        *,
        omitted_sequences: frozenset[int] = frozenset(),
    ) -> InstitutionalSourceSelection:
        """Select the actual deliveries within the source cut known at the requested time."""
        cut, cut_ref = next(
            pair for pair in reversed(self.history) if pair[0].sealed_at <= known_at
        )
        return InstitutionalSourceSelection(
            source_id=self.source_id,
            cut_ref=cut_ref,
            delivered_event_refs=tuple(
                member.event_ref
                for window in cut.windows
                for member in window.members
                if member.sequence not in omitted_sequences
            ),
        )

    def trust(self) -> InstitutionalSourceTrust:
        """Expose the separate source trust and its selected current head."""
        return InstitutionalSourceTrust(
            source_id=self.source_id,
            institution=self.institution,
            custodian_id=self.custodian.identity,
            custodian_public_key_pem=self.custodian.pem,
            head_ref=self.history[-1][1],
        )


@dataclass
class InstitutionalIntakeFixture:
    """Coordinate independent synthetic emitters through the real intake owner."""

    store: FileSystemCAS
    scope: InstitutionalEventScope
    start: datetime = EVENT_FIXTURE_START
    registrar: InstitutionalTestSigner = field(
        default_factory=lambda: InstitutionalTestSigner("independent-test-registrar")
    )
    sources: dict[str, InstitutionalTestEmitter] = field(default_factory=dict)

    def add_source(
        self,
        source_id: str,
        *,
        permissions: tuple[Permission, ...] = _PERMISSIONS,
        harm_review_owner_id: str | None = None,
    ) -> InstitutionalTestEmitter:
        """Appoint a controlled source issuer separately from its catalog custodian."""
        if source_id in self.sources:
            raise ValueError("fixture_institutional_source_duplicated")
        issuer = InstitutionalTestSigner(f"{source_id}-issuer")
        cut_signer = InstitutionalTestSigner(f"{source_id}-custodian")
        institution = f"{source_id}-institution"
        appointment = InstitutionalEventAppointment(
            source_id=source_id,
            institution=institution,
            issuer_id=issuer.identity,
            issuer_public_key_pem=issuer.pem,
            scope=self.scope,
            permissions=permissions,
            harm_review_owner_id=(
                harm_review_owner_id or f"{source_id}-safety-reviewer"
                if "harm_signal" in permissions
                else None
            ),
            valid_from=self.start,
            valid_until=self.start + timedelta(days=3650),
        )
        ref = self.registrar.sign(
            self.store, persist_institutional_event_appointment(self.store, appointment)
        )
        result = InstitutionalTestEmitter(
            store=self.store,
            source_id=source_id,
            scope=self.scope,
            institution=institution,
            issuer=issuer,
            custodian=cut_signer,
            appointment_ref=ref,
            start=self.start,
        )
        self.sources[source_id] = result
        return result

    def trust(self) -> InstitutionalEventTrust:
        """Expose exact latest catalog heads and the independent registrar key."""
        return InstitutionalEventTrust(
            scope=self.scope,
            registrar_id=self.registrar.identity,
            registrar_public_key_pem=self.registrar.pem,
            sources=tuple(source.trust() for source in self.sources.values()),
        )

    def request(
        self,
        known_at: datetime,
        *,
        as_of: datetime | None = None,
        omitted_sequences: dict[str, frozenset[int]] | None = None,
    ) -> InstitutionalEventIntakeRequest:
        """Construct a subject-bound request using actual qualified source cuts."""
        omitted = omitted_sequences or {}
        return InstitutionalEventIntakeRequest(
            scope=self.scope,
            as_of=as_of or known_at,
            known_at=known_at,
            sources=tuple(
                source.selection(
                    known_at, omitted_sequences=omitted.get(source.source_id, frozenset())
                )
                for source in self.sources.values()
            ),
        )

    def publish(
        self,
        known_at: datetime,
        *,
        as_of: datetime | None = None,
    ) -> tuple[ArtifactRef, InstitutionalEventTrust]:
        """Run the real intake with fixture-authorized inputs and return the exact result."""
        request = self.request(known_at, as_of=as_of)
        trust = self.trust()
        return execute_institutional_event_intake(self.store, request, trust=trust), trust
