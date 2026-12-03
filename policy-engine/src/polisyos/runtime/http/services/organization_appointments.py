"""Resolve institution-signed appointments for exact native runtime actions."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Annotated, Literal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from polisyos.core.canon import to_canonical_bytes
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.services.organization_authority import (
    OrganizationAuthorityDenied,
    OrganizationPrincipal,
)

if TYPE_CHECKING:
    from typing import Self

    from polisyos.runtime.http.services.organization_authority import OrganizationAuthorityLedger

_Id = Annotated[str, StringConstraints(pattern=r"^\S+$", min_length=1, max_length=512)]
_Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
_Signature = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{128}$")]
_SIGN_ORDER = b"polisyos.organization.appointment.v1\x00"
_SIGN_VERIFICATION = b"polisyos.organization.appointment-verification.v1\x00"
_ALLOWED_ACTIONS = frozenset(
    {
        RuntimePermission.ARTIFACTS_RENDER,
        RuntimePermission.DECISIONS_VALIDITY_PUBLISH,
        RuntimePermission.EVIDENCE_REVIEW,
        RuntimePermission.RUNS_LAUNCH,
        RuntimePermission.RUNS_REISSUE,
        RuntimePermission.RUNS_REVIEW,
        RuntimePermission.SCENARIOS_CREATE,
    }
)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS organization_appointment_events (
    tenant TEXT NOT NULL, cell TEXT NOT NULL, subject TEXT NOT NULL,
    issuer TEXT NOT NULL, appointment TEXT NOT NULL, revision INTEGER NOT NULL,
    proof_json TEXT NOT NULL, record_json TEXT NOT NULL,
    PRIMARY KEY (tenant, cell, subject, issuer, appointment, revision)
);
CREATE TABLE IF NOT EXISTS organization_appointment_governance (
    tenant TEXT NOT NULL, cell TEXT NOT NULL, action TEXT NOT NULL,
    PRIMARY KEY (tenant, cell, action)
);
"""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class OrganizationMandateTrust(_Strict):
    """Pin competence and a separate delegated-authority verifier for one cell."""

    tenant_id: _Id
    cell_id: _Id
    institutional_issuer: _Id
    issuer_key: _Digest
    independent_verifier: _Id
    verifier_key: _Digest
    competent_actions: frozenset[RuntimePermission] = Field(min_length=1)

    @model_validator(mode="after")
    def _independent_keys_and_actions(self) -> Self:
        if (
            self.institutional_issuer == self.independent_verifier
            or self.issuer_key == self.verifier_key
            or not self.competent_actions <= _ALLOWED_ACTIONS
        ):
            raise ValueError(
                "appointment trust requires independent verifier and scoped competence"
            )
        return self


class OrganizationMandateAction(_Strict):
    """Give or withhold one action within the appointment's exact organization scope."""

    permission: RuntimePermission
    effect: Literal["allow", "deny"]


class OrganizationAppointment(_Strict):
    """Bind a mandate to a native action, exact source excerpt and effective interval."""

    schema_version: Literal["polisyos.organization.appointment.v1"] = (
        "polisyos.organization.appointment.v1"
    )
    appointment_id: _Id
    revision: int = Field(ge=1, le=2**63 - 1)
    institutional_issuer: _Id
    principal: OrganizationPrincipal
    source_document_sha256: _Digest
    first_line: int = Field(ge=1)
    last_line: int = Field(ge=1)
    selected_fragment: str = Field(min_length=1, max_length=8192)
    delegation_ref: _Id | None = None
    actions: tuple[OrganizationMandateAction, ...] = Field(min_length=1)
    issued_at: datetime
    effective_at: datetime
    expires_at: datetime
    cancelled: bool = False

    @model_validator(mode="after")
    def _valid_action_interval(self) -> Self:
        times = (self.issued_at, self.effective_at, self.expires_at)
        if (
            any(value.utcoffset() is None for value in times)
            or not self.issued_at <= self.effective_at < self.expires_at
            or self.last_line < self.first_line
            or len({item.permission for item in self.actions}) != len(self.actions)
        ):
            raise ValueError("appointment scope, time or occurrence is not canonical")
        return self

    def signature_payload(self) -> bytes:
        """Return exact canonical appointment bytes for the institutional issuer."""
        return _SIGN_ORDER + to_canonical_bytes(self.model_dump(mode="json"))

    def verification_payload(self, verifier: str) -> bytes:
        """Bind the independent checker to this exact signed claim and source digest."""
        return _SIGN_VERIFICATION + to_canonical_bytes(
            {
                "appointment_sha256": hashlib.sha256(self.signature_payload()).hexdigest(),
                "verifier": verifier,
                "verification_rule": "exact_scope_competence_and_delegation.v1",
            }
        )


class SignedOrganizationAppointment(_Strict):
    """Keep independent verifier evidence distinct from the originating signature."""

    appointment: OrganizationAppointment
    issuer_signature: _Signature
    verification_signature: _Signature | None = None


class OrganizationAppointmentRecord(_Strict):
    """Persist the authored source, verifier outcome and transaction time."""

    appointment: OrganizationAppointment
    source_document: str = Field(min_length=1, max_length=65536)
    outcome: Literal["verified", "review_required"]
    reason: str
    independent_verifier: str | None = None
    recorded_at: datetime


class OrganizationActionDecision(_Strict):
    """Explain one permission independently from neighboring appointment actions."""

    permission: RuntimePermission
    status: Literal["allowed", "denied", "contested", "review_required"]
    reason: str
    records: tuple[OrganizationAppointmentRecord, ...] = ()


def _signature_matches(key: str, signature: str, payload: bytes) -> bool:
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(key)).verify(
            bytes.fromhex(signature), payload
        )
    except InvalidSignature:
        return False
    return True


class OrganizationAppointmentBook:
    """Store signed revisions and project only presently valid appointment decisions."""

    def __init__(
        self, ledger: OrganizationAuthorityLedger, trusts: tuple[OrganizationMandateTrust, ...]
    ) -> None:
        self._ledger = ledger
        self._trust = {
            (item.tenant_id, item.cell_id, item.institutional_issuer): item for item in trusts
        }
        if len(self._trust) != len(trusts):
            raise ValueError("duplicate organization appointment authority")
        with ledger.connection() as connection:
            connection.executescript(_SCHEMA)
            connection.executemany(
                "INSERT OR IGNORE INTO organization_appointment_governance VALUES (?,?,?)",
                [
                    (item.tenant_id, item.cell_id, action.value)
                    for item in trusts
                    for action in item.competent_actions
                ],
            )

    def governed_actions(self, tenant_id: str, cell_id: str) -> frozenset[RuntimePermission]:
        """Resolve exact actions owned by this institutional appointment profile."""
        with self._ledger.connection() as connection:
            rows = connection.execute(
                "SELECT action FROM organization_appointment_governance WHERE tenant=? AND cell=?",
                (tenant_id, cell_id),
            ).fetchall()
        return frozenset(RuntimePermission(row[0]) for row in rows)

    def _current_verifier(self, signed: SignedOrganizationAppointment) -> str | None:
        order = signed.appointment
        who = order.principal
        trust = self._trust.get((who.tenant_id, who.cell_id, order.institutional_issuer))
        if (
            trust is None
            or not order.delegation_ref
            or not signed.verification_signature
            or not all(action.permission in trust.competent_actions for action in order.actions)
            or not _signature_matches(
                trust.issuer_key, signed.issuer_signature, order.signature_payload()
            )
            or not _signature_matches(
                trust.verifier_key,
                signed.verification_signature,
                order.verification_payload(trust.independent_verifier),
            )
        ):
            return None
        return trust.independent_verifier

    def record(
        self, signed: SignedOrganizationAppointment, *, source_document: str
    ) -> OrganizationAppointmentRecord:
        """Verify signature, source bytes and independent delegation before durable admission."""
        order = signed.appointment
        who = order.principal
        issuer = order.institutional_issuer
        trust = self._trust.get((who.tenant_id, who.cell_id, issuer))
        if (
            trust is None
            or issuer == who.subject
            or issuer == who.effective_subject
            or not _signature_matches(
                trust.issuer_key, signed.issuer_signature, order.signature_payload()
            )
        ):
            raise OrganizationAuthorityDenied("organization_appointment_issuer_untrusted")
        lines = source_document.splitlines()
        if (
            len(source_document) > 65536
            or order.source_document_sha256
            != hashlib.sha256(source_document.encode("utf-8")).hexdigest()
            or order.last_line > len(lines)
            or "\n".join(lines[order.first_line - 1 : order.last_line]) != order.selected_fragment
        ):
            raise OrganizationAuthorityDenied("organization_appointment_source_mismatch")
        competent = all(action.permission in trust.competent_actions for action in order.actions)
        verifier = self._current_verifier(signed)
        reason = (
            "appointment_verified"
            if verifier is not None
            else "appointment_competence_not_established"
            if not competent
            else "appointment_delegation_not_verified"
        )
        record = OrganizationAppointmentRecord(
            appointment=order,
            source_document=source_document,
            outcome="verified" if verifier is not None else "review_required",
            reason=reason,
            independent_verifier=verifier,
            recorded_at=datetime.now(UTC),
        )
        key = (
            who.tenant_id,
            who.cell_id,
            who.effective_subject,
            issuer,
            order.appointment_id,
            order.revision,
        )
        serialized = to_canonical_bytes(signed.model_dump(mode="json")).decode("utf-8")
        with self._ledger.connection(locked=True) as connection:
            prior = connection.execute(
                "SELECT proof_json,record_json FROM organization_appointment_events "
                "WHERE tenant=? AND cell=? AND subject=? AND issuer=? AND appointment=? "
                "AND revision=?",
                key,
            ).fetchone()
            if prior is not None:
                if prior[0] != serialized:
                    raise OrganizationAuthorityDenied("organization_appointment_revision_conflict")
                return OrganizationAppointmentRecord.model_validate_json(prior[1])
            connection.execute(
                "INSERT INTO organization_appointment_events VALUES (?,?,?,?,?,?,?,?)",
                (*key, serialized, record.model_dump_json()),
            )
        return record

    def current_records(
        self, tenant_id: str, cell_id: str, subject: str | None
    ) -> tuple[OrganizationAppointmentRecord, ...]:
        """Read latest exact issuer appointments for self or an authorized administrator."""
        sql = (
            "SELECT proof_json,record_json FROM organization_appointment_events "
            "WHERE tenant=? AND cell=?"
        )
        parameters = (tenant_id, cell_id)
        if subject is not None:
            sql += " AND subject=?"
            parameters += (subject,)
        sql += " ORDER BY subject, issuer, appointment, revision DESC"
        with self._ledger.connection() as connection:
            records = connection.execute(sql, parameters).fetchall()
        now = datetime.now(UTC)
        current = {}
        for proof_json, record_json in records:
            record = OrganizationAppointmentRecord.model_validate_json(record_json)
            order = record.appointment
            actor = order.principal
            if order.effective_at > now:
                continue
            key = (
                actor.effective_subject,
                order.institutional_issuer,
                order.appointment_id,
                record.outcome,
            )
            if key in current:
                continue
            proof = SignedOrganizationAppointment.model_validate_json(proof_json)
            if (
                (actor.tenant_id, actor.cell_id) != (tenant_id, cell_id)
                or (subject is not None and actor.effective_subject != subject)
                or proof.appointment != order
                or not order.source_document_sha256
                == hashlib.sha256(record.source_document.encode("utf-8")).hexdigest()
            ):
                raise OrganizationAuthorityDenied(
                    "organization_appointment_history_binding_changed"
                )
            current_verifier = self._current_verifier(proof)
            if record.outcome == "verified" and (
                current_verifier is None or current_verifier != record.independent_verifier
            ):
                record = record.model_copy(
                    update={
                        "outcome": "review_required",
                        "reason": "appointment_current_verifier_unavailable",
                        "independent_verifier": None,
                    }
                )
            current[key] = record
        return tuple(current.values())

    def decide(
        self, tenant_id: str, cell_id: str, subject: str, permission: RuntimePermission
    ) -> OrganizationActionDecision | None:
        """Apply exact current appointment evidence to one native permission."""
        if permission not in self.governed_actions(tenant_id, cell_id):
            return None
        rows = self.current_records(tenant_id, cell_id, subject)
        applicable = tuple(
            row
            for row in rows
            if any(item.permission == permission for item in row.appointment.actions)
        )
        now = datetime.now(UTC)
        live = tuple(
            row
            for row in applicable
            if not row.appointment.cancelled
            and row.appointment.effective_at <= now < row.appointment.expires_at
        )
        effects = {
            action.effect
            for row in live
            if row.outcome == "verified"
            for action in row.appointment.actions
            if action.permission == permission
        }
        verdict: tuple[Literal["allowed", "denied", "contested", "review_required"], str]
        if effects == {"allow", "deny"}:
            verdict = ("contested", "organization_appointment_conflict")
        elif effects == {"deny"}:
            verdict = ("denied", "organization_appointment_denied")
        elif effects == {"allow"}:
            verdict = ("allowed", "organization_appointment_verified")
        elif any(row.outcome == "review_required" for row in live):
            verdict = ("review_required", "organization_appointment_review_required")
        else:
            verdict = ("denied", "organization_appointment_not_current")
        return OrganizationActionDecision(
            permission=permission,
            status=verdict[0],
            reason=verdict[1],
            records=applicable,
        )
