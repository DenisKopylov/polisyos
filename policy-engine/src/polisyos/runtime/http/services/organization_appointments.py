"""Resolve institution-signed appointments for exact native runtime actions."""

from __future__ import annotations

import hashlib
import json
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
    from sqlite3 import Connection
    from typing import Self

    from polisyos.runtime.http.services.organization_authority import OrganizationAuthorityLedger

_Id = Annotated[str, StringConstraints(pattern=r"^\S+$", min_length=1, max_length=512)]
_Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
_Signature = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{128}$")]
_ResourceKind = Annotated[str, StringConstraints(pattern=r"^\S+$", max_length=512)]
_ResourceId = Annotated[str, StringConstraints(pattern=r"^\S+$", min_length=1, max_length=2048)]
_SIGN_ORDER = b"polisyos.organization.appointment.v1\x00"
_SIGN_ORDER_V2 = b"polisyos.organization.appointment.v2\x00"
_SIGN_VERIFICATION = b"polisyos.organization.appointment-verification.v1\x00"
_SIGN_DELEGATION = b"polisyos.organization.delegation.v1\x00"
_SIGN_DELEGATION_VERIFICATION = b"polisyos.organization.delegation-verification.v1\x00"


def _valid_resource_id(value: str) -> bool:
    """Accept exact opaque IDs while refusing broad selectors and path traversal."""
    if not value or len(value) > 2048 or value != value.strip() or "*" in value:
        return False
    if "\\" in value or any(part in {".", ".."} for part in value.split("/")):
        return False
    return all(character.isprintable() for character in value)


def _valid_resource_kind(value: str) -> bool:
    """Require an exact resource-kind label rather than a wildcard selector."""
    return (
        bool(value)
        and len(value) <= 512
        and value == value.strip()
        and "*" not in value
        and "\\" not in value
        and not any(part in {".", ".."} for part in value.split("/"))
        and all(character.isprintable() for character in value)
    )


_SCHEMA = """
CREATE TABLE IF NOT EXISTS organization_appointment_events (
    tenant TEXT NOT NULL, cell TEXT NOT NULL, subject TEXT NOT NULL,
    issuer TEXT NOT NULL, appointment TEXT NOT NULL, revision INTEGER NOT NULL,
    proof_json TEXT NOT NULL, record_json TEXT NOT NULL,
    PRIMARY KEY (tenant, cell, subject, issuer, appointment, revision)
);
CREATE TABLE IF NOT EXISTS organization_delegation_events (
    tenant TEXT NOT NULL, cell TEXT NOT NULL, delegation TEXT NOT NULL,
    revision INTEGER NOT NULL, proof_json TEXT NOT NULL, record_json TEXT NOT NULL,
    PRIMARY KEY (tenant, cell, delegation, revision)
);
CREATE TABLE IF NOT EXISTS organization_appointment_governance (
    tenant TEXT NOT NULL, cell TEXT NOT NULL, action TEXT NOT NULL,
    PRIMARY KEY (tenant, cell, action)
);
"""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class OrganizationDelegationScope(_Strict):
    """Bounded action/object effects a named delegate may hold or pass onward."""

    permission: RuntimePermission
    resource_kind: _ResourceKind
    resource_id: _ResourceId
    effects: frozenset[Literal["allow", "deny"]] = Field(min_length=1)
    may_delegate: bool = False

    @model_validator(mode="after")
    def _exact_resource(self) -> Self:
        if not _valid_resource_kind(self.resource_kind) or not _valid_resource_id(self.resource_id):
            raise ValueError("delegation resource scope must use exact bounded identifiers")
        return self


class OrganizationMandateTrust(_Strict):
    """Pin issuer, independent verifier, competence, and the institutional root actor."""

    tenant_id: _Id
    cell_id: _Id
    institutional_issuer: _Id
    issuer_key: _Digest
    independent_verifier: _Id
    verifier_key: _Digest
    competent_actions: frozenset[RuntimePermission] = Field(min_length=1)
    root_delegator: OrganizationPrincipal | None = None
    root_delegation_scopes: tuple[OrganizationDelegationScope, ...] = ()

    @model_validator(mode="after")
    def _independent_keys_and_actions(self) -> Self:
        keys = {
            (item.permission, item.resource_kind, item.resource_id)
            for item in self.root_delegation_scopes
        }
        if (
            self.institutional_issuer == self.independent_verifier
            or self.issuer_key == self.verifier_key
            or len(keys) != len(self.root_delegation_scopes)
            or (self.root_delegator is None) != (not self.root_delegation_scopes)
            or (
                self.root_delegator is not None
                and (
                    self.root_delegator.tenant_id != self.tenant_id
                    or self.root_delegator.cell_id != self.cell_id
                )
            )
            or any(
                item.permission not in self.competent_actions
                for item in self.root_delegation_scopes
            )
        ):
            raise ValueError(
                "appointment trust requires independent verifier, scoped competence, "
                "and a consistent root delegator profile"
            )
        return self


class OrganizationMandateAction(_Strict):
    """Give or withhold one action on one exact request-bound resource."""

    permission: RuntimePermission
    effect: Literal["allow", "deny"]
    resource_kind: _ResourceKind | None = None
    resource_id: _ResourceId | None = None
    may_delegate: bool = False

    @model_validator(mode="after")
    def _resource_pair_is_complete(self) -> Self:
        if (self.resource_kind is None) != (self.resource_id is None):
            raise ValueError("appointment resource kind and id must be paired")
        if self.resource_kind is not None and not _valid_resource_kind(self.resource_kind):
            raise ValueError("appointment resource kind must be an exact identifier")
        if self.resource_id is not None and not _valid_resource_id(self.resource_id):
            raise ValueError("appointment resource ID must be an exact bounded identifier")
        if self.may_delegate and self.resource_kind is None:
            raise ValueError("delegation requires an exact resource scope")
        return self


class OrganizationDelegationRef(_Strict):
    """Content-bound immutable reference to one delegation identity and revision."""

    delegation_id: _Id
    revision: int = Field(ge=1, le=2**63 - 1)
    sha256: _Digest

    @classmethod
    def from_order(cls, order: OrganizationDelegation) -> OrganizationDelegationRef:
        """Build the ref from the canonical signed-document payload."""
        return cls(
            delegation_id=order.delegation_id,
            revision=order.revision,
            sha256=hashlib.sha256(order.signature_payload()).hexdigest(),
        )


class OrganizationAppointment(_Strict):
    """Bind a mandate to an exact action, request resource, source excerpt and interval."""

    schema_version: Literal[
        "polisyos.organization.appointment.v1", "polisyos.organization.appointment.v2"
    ] = "polisyos.organization.appointment.v1"
    appointment_id: _Id
    revision: int = Field(ge=1, le=2**63 - 1)
    institutional_issuer: _Id
    principal: OrganizationPrincipal
    source_id: _Id | None = None
    source_document_sha256: _Digest
    first_line: int = Field(ge=1)
    last_line: int = Field(ge=1)
    selected_fragment: str = Field(min_length=1, max_length=8192)
    delegation_ref: OrganizationDelegationRef | _Id | None = None
    actions: tuple[OrganizationMandateAction, ...] = Field(min_length=1)
    issued_at: datetime
    effective_at: datetime
    expires_at: datetime
    cancelled: bool = False

    @model_validator(mode="after")
    def _valid_action_interval(self) -> Self:
        times = (self.issued_at, self.effective_at, self.expires_at)
        action_scopes = {
            (item.permission, item.resource_kind, item.resource_id) for item in self.actions
        }
        if (
            any(value.utcoffset() is None for value in times)
            or not self.issued_at <= self.effective_at < self.expires_at
            or self.last_line < self.first_line
            or len(action_scopes) != len(self.actions)
        ):
            raise ValueError("appointment scope, time or occurrence is not canonical")
        if self.schema_version.endswith(".v2"):
            if (
                self.source_id is None
                or any(
                    action.resource_kind is None or action.resource_id is None
                    for action in self.actions
                )
                or (
                    self.delegation_ref is not None
                    and not isinstance(self.delegation_ref, OrganizationDelegationRef)
                )
            ):
                raise ValueError("appointment v2 requires source and exact resource binding")
        elif isinstance(self.delegation_ref, OrganizationDelegationRef):
            raise ValueError("appointment v1 cannot claim a v2 delegation ref")
        return self

    def signature_payload(self) -> bytes:
        """Return versioned canonical appointment bytes without reinterpreting v1 grants."""
        value = self.model_dump(mode="json")
        if self.schema_version.endswith(".v1"):
            legacy_fields = {
                "schema_version",
                "appointment_id",
                "revision",
                "institutional_issuer",
                "principal",
                "source_document_sha256",
                "first_line",
                "last_line",
                "selected_fragment",
                "delegation_ref",
                "actions",
                "issued_at",
                "effective_at",
                "expires_at",
                "cancelled",
            }
            value = {key: value[key] for key in legacy_fields}
            value["actions"] = [
                {"permission": item.permission.value, "effect": item.effect}
                for item in self.actions
            ]
            return _SIGN_ORDER + to_canonical_bytes(value)
        return _SIGN_ORDER_V2 + to_canonical_bytes(value)

    def verification_payload(self, verifier: str) -> bytes:
        """Bind the independent checker to this exact signed claim and source digest."""
        rule = (
            "exact_scope_competence_and_delegation.v1"
            if self.schema_version.endswith(".v1")
            else "exact_scope_resource_and_delegation.v2"
        )
        return _SIGN_VERIFICATION + to_canonical_bytes(
            {
                "appointment_sha256": hashlib.sha256(self.signature_payload()).hexdigest(),
                "verifier": verifier,
                "verification_rule": rule,
            }
        )


class OrganizationDelegation(_Strict):
    """Signed authority chain node with exact parent, grantee, action and source scope."""

    schema_version: Literal["polisyos.organization.delegation.v1"] = (
        "polisyos.organization.delegation.v1"
    )
    delegation_id: _Id
    revision: int = Field(ge=1, le=2**63 - 1)
    institutional_issuer: _Id
    delegator: OrganizationPrincipal
    delegate: OrganizationPrincipal
    parent_ref: OrganizationDelegationRef | None = None
    scopes: tuple[OrganizationDelegationScope, ...] = Field(min_length=1)
    source_id: _Id
    source_document_sha256: _Digest
    first_line: int = Field(ge=1)
    last_line: int = Field(ge=1)
    selected_fragment: str = Field(min_length=1, max_length=8192)
    issued_at: datetime
    effective_at: datetime
    expires_at: datetime
    cancelled: bool = False

    @model_validator(mode="after")
    def _valid_delegation(self) -> Self:
        times = (self.issued_at, self.effective_at, self.expires_at)
        scope_keys = {
            (item.permission, item.resource_kind, item.resource_id) for item in self.scopes
        }
        same_cell = (
            self.delegator.tenant_id,
            self.delegator.cell_id,
        ) == (self.delegate.tenant_id, self.delegate.cell_id)
        if (
            not same_cell
            or self.delegator == self.delegate
            or self.first_line > self.last_line
            or len(scope_keys) != len(self.scopes)
            or any(value.utcoffset() is None for value in times)
            or not self.issued_at <= self.effective_at < self.expires_at
            or (self.parent_ref is not None and self.parent_ref.delegation_id == self.delegation_id)
        ):
            raise ValueError("delegation identity, scope or time is not canonical")
        return self

    def signature_payload(self) -> bytes:
        """Return deterministic exact delegation bytes for the institutional issuer."""
        value = self.model_dump(mode="json")
        value["scopes"] = [
            {
                **scope.model_dump(mode="json", exclude={"effects"}),
                "effects": sorted(scope.effects),
            }
            for scope in self.scopes
        ]
        return _SIGN_DELEGATION + to_canonical_bytes(value)

    def verification_payload(self, verifier: str) -> bytes:
        """Bind the verifier to this delegation, scope, source and parent chain ref."""
        return _SIGN_DELEGATION_VERIFICATION + to_canonical_bytes(
            {
                "delegation_sha256": hashlib.sha256(self.signature_payload()).hexdigest(),
                "verifier": verifier,
                "verification_rule": "exact_parent_child_scope_and_term.v1",
            }
        )


class SignedOrganizationDelegation(_Strict):
    """Retain distinct institutional issuer and independent verifier signatures."""

    delegation: OrganizationDelegation
    issuer_signature: _Signature
    verification_signature: _Signature | None = None


class OrganizationDelegationRecord(_Strict):
    """Persist one signed delegation document and its independently verified outcome."""

    delegation: OrganizationDelegation
    source_document: str = Field(min_length=1, max_length=65536)
    outcome: Literal["verified", "review_required"]
    reason: str
    independent_verifier: str | None = None
    recorded_at: datetime


class OrganizationAppointmentScopeProjection(_Strict):
    """Expose exact current appointment evidence without asserting action authorization."""

    appointment_id: _Id
    revision: int = Field(ge=1)
    subject: _Id
    institutional_issuer: _Id
    permission: RuntimePermission
    effect: Literal["allow", "deny"]
    resource_kind: _ResourceKind | None
    resource_id: _ResourceId | None
    source_id: _Id | None
    source_document_sha256: _Digest
    first_line: int
    last_line: int
    selected_fragment: str
    status: Literal["verified", "review_required"]
    reason: str
    authority_purpose: Literal["projection_only"] = "projection_only"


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
    """Explain one permission for one exact request-bound resource."""

    permission: RuntimePermission
    resource_kind: _ResourceKind | None = None
    resource_id: _ResourceId | None = None
    status: Literal["allowed", "denied", "contested", "review_required"]
    reason: str
    records: tuple[OrganizationAppointmentRecord, ...] = ()


def _signature_matches(key: str, signature: str, payload: bytes) -> bool:
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(key)).verify(
            bytes.fromhex(signature), payload
        )
    except (InvalidSignature, ValueError, TypeError):
        return False
    return True


def _source_text(source_document: str | bytes) -> tuple[str, bytes] | None:
    """Decode exact UTF-8 source bytes while retaining the bytes for digest verification."""
    try:
        if type(source_document) is bytes:
            raw = source_document
            text = raw.decode("utf-8")
        elif type(source_document) is str:
            text = source_document
            raw = text.encode("utf-8")
        else:
            return None
    except UnicodeError:
        return None
    if len(raw) > 65536:
        return None
    return text, raw


def _source_matches(
    *,
    source_document: str | bytes,
    source_id: str,
    source_sha256: str,
    first_line: int,
    last_line: int,
    selected_fragment: str,
) -> tuple[str, str] | None:
    decoded = _source_text(source_document)
    if decoded is None:
        return None
    text, raw = decoded
    lines = text.splitlines()
    if (
        (source_id and (source_id != source_id.strip() or len(source_id) > 512))
        or hashlib.sha256(raw).hexdigest() != source_sha256
        or last_line > len(lines)
        or "\n".join(lines[first_line - 1 : last_line]) != selected_fragment
    ):
        return None
    return text, hashlib.sha256(raw).hexdigest()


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
            connection.executemany(
                "INSERT OR IGNORE INTO organization_appointment_governance VALUES (?,?,?)",
                [
                    (item.tenant_id, item.cell_id, action.value)
                    for item in trusts
                    for action in item.competent_actions
                ],
            )

    @staticmethod
    def prepare_schema(connection: Connection) -> None:
        """Install tables before the owning ledger opens its enrollment transaction."""
        connection.executescript(_SCHEMA)

    def governed_actions(self, tenant_id: str, cell_id: str) -> frozenset[RuntimePermission]:
        """Resolve exact actions owned by this institutional appointment profile."""
        with self._ledger.connection() as connection:
            rows = connection.execute(
                "SELECT action FROM organization_appointment_governance WHERE tenant=? AND cell=?",
                (tenant_id, cell_id),
            ).fetchall()
        return frozenset(RuntimePermission(row[0]) for row in rows)

    @staticmethod
    def _scope_contains(
        parent: OrganizationDelegationScope, child: OrganizationDelegationScope
    ) -> bool:
        return (
            (parent.permission, parent.resource_kind, parent.resource_id)
            == (child.permission, child.resource_kind, child.resource_id)
            and child.effects <= parent.effects
            and (not child.may_delegate or parent.may_delegate)
        )

    def _assess_delegation(
        self,
        connection: Connection,
        signed: SignedOrganizationDelegation,
        *,
        source_document: str,
        at: datetime,
        ancestry: frozenset[str] = frozenset(),
    ) -> tuple[
        Literal["verified", "review_required"],
        str,
        str | None,
        tuple[SignedOrganizationDelegation, ...],
    ]:
        """Recompute source, signer, verifier, parent scope and the full active chain."""
        order = signed.delegation
        delegator = order.delegator
        trust = self._trust.get(
            (delegator.tenant_id, delegator.cell_id, order.institutional_issuer)
        )
        if trust is None:
            return "review_required", "delegation_issuer_profile_unavailable", None, ()
        if (
            _source_matches(
                source_document=source_document,
                source_id=order.source_id,
                source_sha256=order.source_document_sha256,
                first_line=order.first_line,
                last_line=order.last_line,
                selected_fragment=order.selected_fragment,
            )
            is None
        ):
            return "review_required", "delegation_source_binding_changed", None, ()
        if not signed.verification_signature or not _signature_matches(
            trust.verifier_key,
            signed.verification_signature,
            order.verification_payload(trust.independent_verifier),
        ):
            return "review_required", "delegation_independent_verification_missing", None, ()
        if order.cancelled or not order.effective_at <= at < order.expires_at:
            return "review_required", "delegation_not_current", None, ()
        if order.delegation_id in ancestry or len(ancestry) >= 32:
            return "review_required", "delegation_chain_cycle_or_depth", None, ()
        if order.parent_ref is None:
            if order.delegator != trust.root_delegator or not trust.root_delegation_scopes:
                return "review_required", "delegation_root_authority_not_established", None, ()
            if any(
                not any(
                    self._scope_contains(root_scope, child_scope)
                    for root_scope in trust.root_delegation_scopes
                )
                for child_scope in order.scopes
            ):
                return "review_required", "delegation_root_scope_exceeded", None, ()
            return "verified", "delegation_verified", trust.independent_verifier, (signed,)

        if (
            order.parent_ref.delegation_id in ancestry
            or order.parent_ref.delegation_id == order.delegation_id
        ):
            return "review_required", "delegation_chain_cycle_or_depth", None, ()
        parent_chain = self._resolve_delegation(
            connection,
            delegator.tenant_id,
            delegator.cell_id,
            order.parent_ref,
            at=at,
            ancestry=ancestry | {order.delegation_id},
        )
        if parent_chain is None:
            return "review_required", "delegation_parent_not_current", None, ()
        parent_order = parent_chain[-1].delegation
        ancestor_delegators = {item.delegation.delegator for item in parent_chain}
        if order.delegate in ancestor_delegators:
            return "review_required", "delegation_principal_cycle", None, ()
        if (
            parent_order.delegate != order.delegator
            or parent_order.institutional_issuer != order.institutional_issuer
            or order.issued_at < parent_order.issued_at
            or order.issued_at < parent_order.effective_at
            or order.effective_at < parent_order.effective_at
            or order.expires_at > parent_order.expires_at
            or any(
                not any(
                    parent_scope.may_delegate and self._scope_contains(parent_scope, child_scope)
                    for parent_scope in parent_order.scopes
                )
                for child_scope in order.scopes
            )
        ):
            return "review_required", "delegation_child_scope_or_holder_mismatch", None, ()
        return (
            "verified",
            "delegation_verified",
            trust.independent_verifier,
            (*parent_chain, signed),
        )

    def _resolve_delegation(
        self,
        connection: Connection,
        tenant_id: str,
        cell_id: str,
        reference: OrganizationDelegationRef,
        *,
        at: datetime,
        ancestry: frozenset[str] = frozenset(),
    ) -> tuple[SignedOrganizationDelegation, ...] | None:
        """Resolve the exact latest effective delegation and verify its complete chain."""
        if reference.delegation_id in ancestry or len(ancestry) >= 32:
            return None
        rows = connection.execute(
            "SELECT tenant,cell,delegation,revision,proof_json,record_json "
            "FROM organization_delegation_events WHERE "
            "(tenant=? AND cell=? AND delegation=?) OR ("
            "CASE WHEN json_valid(proof_json) THEN "
            "json_extract(proof_json,'$.delegation.delegator.tenant_id') END=? AND "
            "CASE WHEN json_valid(proof_json) THEN "
            "json_extract(proof_json,'$.delegation.delegator.cell_id') END=? AND "
            "CASE WHEN json_valid(proof_json) THEN "
            "json_extract(proof_json,'$.delegation.delegation_id') END=?) "
            "ORDER BY tenant,cell,delegation,revision DESC",
            (
                tenant_id,
                cell_id,
                reference.delegation_id,
                tenant_id,
                cell_id,
                reference.delegation_id,
            ),
        ).fetchall()
        selected: tuple[SignedOrganizationDelegation, OrganizationDelegationRecord] | None = None
        identity: tuple[str, OrganizationPrincipal] | None = None
        for row_tenant, row_cell, row_id, row_revision, proof_json, record_json in rows:
            stored_match = (row_tenant, row_cell, row_id) == (
                tenant_id,
                cell_id,
                reference.delegation_id,
            )
            if not stored_match:
                try:
                    raw_order = json.loads(proof_json)["delegation"]
                    signed_match = (
                        raw_order["delegator"]["tenant_id"],
                        raw_order["delegator"]["cell_id"],
                        raw_order["delegation_id"],
                    ) == (tenant_id, cell_id, reference.delegation_id)
                except (KeyError, TypeError, ValueError):
                    continue
                if not signed_match:
                    continue
            signed = SignedOrganizationDelegation.model_validate_json(proof_json)
            order = signed.delegation
            signed_match = (
                order.delegator.tenant_id,
                order.delegator.cell_id,
                order.delegation_id,
            ) == (tenant_id, cell_id, reference.delegation_id)
            if not stored_match and not signed_match:
                continue
            if (row_tenant, row_cell, row_id, row_revision) != (
                order.delegator.tenant_id,
                order.delegator.cell_id,
                order.delegation_id,
                order.revision,
            ):
                raise OrganizationAuthorityDenied("organization_delegation_index_binding_changed")
            record = OrganizationDelegationRecord.model_validate_json(record_json)
            if (
                record.delegation != order
                or order.revision < 1
                or _source_matches(
                    source_document=record.source_document,
                    source_id=order.source_id,
                    source_sha256=order.source_document_sha256,
                    first_line=order.first_line,
                    last_line=order.last_line,
                    selected_fragment=order.selected_fragment,
                )
                is None
            ):
                # The index still identifies this chain. Treat it as unresolved without
                # falling back to an older grant or suppressing other appointments.
                return None
            current_identity = (order.institutional_issuer, order.delegator)
            if identity is not None and identity != current_identity:
                return None
            identity = current_identity
            trust = self._trust.get((tenant_id, cell_id, order.institutional_issuer))
            if trust is None or not _signature_matches(
                trust.issuer_key, signed.issuer_signature, order.signature_payload()
            ):
                return None
            if order.effective_at <= at and selected is None:
                selected = signed, record
        if selected is None:
            return None
        signed, record = selected
        order = signed.delegation
        if OrganizationDelegationRef.from_order(order) != reference or record.outcome != "verified":
            return None
        status, _, verifier, chain = self._assess_delegation(
            connection,
            signed,
            source_document=record.source_document,
            at=at,
            ancestry=ancestry,
        )
        if status != "verified" or verifier != record.independent_verifier:
            return None
        return chain

    def record_delegation(
        self, signed: SignedOrganizationDelegation, *, source_document: str | bytes
    ) -> OrganizationDelegationRecord:
        """Admit a signed delegation source and persist its independently checked result."""
        order = signed.delegation
        delegator = order.delegator
        trust = self._trust.get(
            (delegator.tenant_id, delegator.cell_id, order.institutional_issuer)
        )
        if trust is None or not _signature_matches(
            trust.issuer_key, signed.issuer_signature, order.signature_payload()
        ):
            raise OrganizationAuthorityDenied("organization_delegation_issuer_untrusted")
        decoded = _source_text(source_document)
        if decoded is None:
            raise OrganizationAuthorityDenied("organization_delegation_source_mismatch")
        source_text, _ = decoded
        if (
            _source_matches(
                source_document=source_document,
                source_id=order.source_id,
                source_sha256=order.source_document_sha256,
                first_line=order.first_line,
                last_line=order.last_line,
                selected_fragment=order.selected_fragment,
            )
            is None
        ):
            raise OrganizationAuthorityDenied("organization_delegation_source_mismatch")
        key = (
            delegator.tenant_id,
            delegator.cell_id,
            order.delegation_id,
            order.revision,
        )
        serialized = to_canonical_bytes(signed.model_dump(mode="json")).decode("utf-8")
        now = datetime.now(UTC)
        with self._ledger.connection(locked=True) as connection:
            status, reason, verifier, _chain = self._assess_delegation(
                connection,
                signed,
                source_document=source_text,
                at=order.effective_at if order.effective_at > now else now,
            )
            record = OrganizationDelegationRecord(
                delegation=order,
                source_document=source_text,
                outcome=status,
                reason=reason,
                independent_verifier=verifier,
                recorded_at=now,
            )
            prior = connection.execute(
                "SELECT proof_json,record_json FROM organization_delegation_events "
                "WHERE tenant=? AND cell=? AND delegation=? AND revision=?",
                key,
            ).fetchone()
            if prior is not None:
                if prior[0] != serialized:
                    raise OrganizationAuthorityDenied("organization_delegation_revision_conflict")
                return OrganizationDelegationRecord.model_validate_json(prior[1])
            highest = connection.execute(
                "SELECT MAX(revision) FROM organization_delegation_events "
                "WHERE tenant=? AND cell=? AND delegation=?",
                key[:3],
            ).fetchone()[0]
            if highest is not None and order.revision <= highest:
                raise OrganizationAuthorityDenied("organization_delegation_revision_not_monotonic")
            connection.execute(
                "INSERT INTO organization_delegation_events VALUES (?,?,?,?,?,?)",
                (*key, serialized, record.model_dump_json()),
            )
        return record

    def _current_verifier(
        self,
        connection: Connection,
        signed: SignedOrganizationAppointment,
        *,
        at: datetime,
    ) -> str | None:
        order = signed.appointment
        who = order.principal
        trust = self._trust.get((who.tenant_id, who.cell_id, order.institutional_issuer))
        if (
            trust is None
            or order.schema_version != "polisyos.organization.appointment.v2"
            or not isinstance(order.delegation_ref, OrganizationDelegationRef)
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
        grant_chain = self._resolve_delegation(
            connection,
            who.tenant_id,
            who.cell_id,
            order.delegation_ref,
            at=at,
        )
        if grant_chain is None:
            return None
        delegation = grant_chain[-1].delegation
        if (
            delegation.delegate != who
            or delegation.institutional_issuer != order.institutional_issuer
            or delegation.issued_at > order.issued_at
            or delegation.effective_at > order.issued_at
            or delegation.expires_at < order.expires_at
            or any(
                not any(
                    action.permission == scope.permission
                    and action.resource_kind == scope.resource_kind
                    and action.resource_id == scope.resource_id
                    and action.effect in scope.effects
                    and (not action.may_delegate or scope.may_delegate)
                    for scope in delegation.scopes
                )
                for action in order.actions
            )
        ):
            return None
        return trust.independent_verifier

    def record(
        self, signed: SignedOrganizationAppointment, *, source_document: str | bytes
    ) -> OrganizationAppointmentRecord:
        """Verify exact source bytes and issuer evidence before persisting a revision."""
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
        decoded = _source_text(source_document)
        if decoded is None:
            raise OrganizationAuthorityDenied("organization_appointment_source_mismatch")
        source_text, _ = decoded
        if (
            _source_matches(
                source_document=source_document,
                source_id=order.source_id or "",
                source_sha256=order.source_document_sha256,
                first_line=order.first_line,
                last_line=order.last_line,
                selected_fragment=order.selected_fragment,
            )
            is None
        ):
            raise OrganizationAuthorityDenied("organization_appointment_source_mismatch")
        key = (
            who.tenant_id,
            who.cell_id,
            who.effective_subject,
            issuer,
            order.appointment_id,
            order.revision,
        )
        serialized = to_canonical_bytes(signed.model_dump(mode="json")).decode("utf-8")
        now = datetime.now(UTC)
        with self._ledger.connection(locked=True) as connection:
            verifier = self._current_verifier(
                connection, signed, at=order.effective_at if order.effective_at > now else now
            )
            reason = (
                "appointment_verified"
                if verifier is not None
                else "appointment_exact_scope_or_delegation_not_established"
                if order.schema_version == "polisyos.organization.appointment.v2"
                else "appointment_legacy_version_unverifiable"
            )
            record = OrganizationAppointmentRecord(
                appointment=order,
                source_document=source_text,
                outcome="verified" if verifier is not None else "review_required",
                reason=reason,
                independent_verifier=verifier,
                recorded_at=now,
            )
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
            highest = connection.execute(
                "SELECT MAX(revision) FROM organization_appointment_events "
                "WHERE tenant=? AND cell=? AND subject=? AND issuer=? AND appointment=?",
                key[:5],
            ).fetchone()[0]
            if highest is not None and order.revision <= highest:
                raise OrganizationAuthorityDenied("organization_appointment_revision_not_monotonic")
            connection.execute(
                "INSERT INTO organization_appointment_events VALUES (?,?,?,?,?,?,?,?)",
                (*key, serialized, record.model_dump_json()),
            )
        return record

    def current_records(
        self, tenant_id: str, cell_id: str, subject: str | None
    ) -> tuple[OrganizationAppointmentRecord, ...]:
        """Read current revisions and reconcile their SQL indexes with signed identities."""
        stored_scope = "tenant=? AND cell=?"
        parameters: list[str] = [tenant_id, cell_id]
        if subject is not None:
            stored_scope += " AND subject=?"
            parameters.append(subject)
        signed_scope = (
            "CASE WHEN json_valid(proof_json) THEN "
            "json_extract(proof_json,'$.appointment.principal.tenant_id') END=? AND "
            "CASE WHEN json_valid(proof_json) THEN "
            "json_extract(proof_json,'$.appointment.principal.cell_id') END=?"
        )
        parameters.extend((tenant_id, cell_id))
        sql = (
            "SELECT tenant,cell,subject,issuer,appointment,revision,proof_json,record_json "
            "FROM organization_appointment_events WHERE ("
            + stored_scope
            + ") OR ("
            + signed_scope
            + ") ORDER BY tenant,cell,subject,issuer,appointment,revision DESC"
        )
        now = datetime.now(UTC)
        current: dict[tuple[str, str, str], OrganizationAppointmentRecord] = {}
        with self._ledger.connection() as connection:
            rows = connection.execute(sql, parameters).fetchall()
            for (
                row_tenant,
                row_cell,
                row_subject,
                row_issuer,
                row_appointment,
                row_revision,
                proof_json,
                record_json,
            ) in rows:
                stored_applies = (
                    row_tenant == tenant_id
                    and row_cell == cell_id
                    and (subject is None or row_subject == subject)
                )
                if subject is not None and not stored_applies:
                    try:
                        raw_principal = json.loads(proof_json)["appointment"]["principal"]
                        raw_identity = (
                            raw_principal["issuer"],
                            raw_principal["audience"],
                            raw_principal["subject"],
                        )
                        if not all(type(item) is str for item in raw_identity):
                            continue
                        raw_subject = (
                            "org-user:"
                            + hashlib.sha256(to_canonical_bytes(list(raw_identity))).hexdigest()
                        )
                    except (KeyError, TypeError, ValueError):
                        continue
                    if raw_subject != subject:
                        continue
                signed = SignedOrganizationAppointment.model_validate_json(proof_json)
                order = signed.appointment
                actor = order.principal
                signed_applies = (
                    actor.tenant_id == tenant_id
                    and actor.cell_id == cell_id
                    and (subject is None or actor.effective_subject == subject)
                )
                if not stored_applies and not signed_applies:
                    continue
                expected_key = (
                    actor.tenant_id,
                    actor.cell_id,
                    actor.effective_subject,
                    order.institutional_issuer,
                    order.appointment_id,
                    order.revision,
                )
                stored_key = (
                    row_tenant,
                    row_cell,
                    row_subject,
                    row_issuer,
                    row_appointment,
                    row_revision,
                )
                if stored_key != expected_key:
                    raise OrganizationAuthorityDenied(
                        "organization_appointment_index_binding_changed"
                    )
                record = OrganizationAppointmentRecord.model_validate_json(record_json)
                if (
                    record.appointment != order
                    or _source_matches(
                        source_document=record.source_document,
                        source_id=order.source_id or "",
                        source_sha256=order.source_document_sha256,
                        first_line=order.first_line,
                        last_line=order.last_line,
                        selected_fragment=order.selected_fragment,
                    )
                    is None
                ):
                    raise OrganizationAuthorityDenied(
                        "organization_appointment_history_binding_changed"
                    )
                # Time determines which signed revision supersedes its predecessor.
                # Check the issuer before trusting even a future effective date.
                trust = self._trust.get(
                    (actor.tenant_id, actor.cell_id, order.institutional_issuer)
                )
                if trust is not None:
                    if not _signature_matches(
                        trust.issuer_key, signed.issuer_signature, order.signature_payload()
                    ):
                        raise OrganizationAuthorityDenied(
                            "organization_appointment_signature_changed"
                        )
                    if order.effective_at > now:
                        continue
                key = (actor.effective_subject, order.institutional_issuer, order.appointment_id)
                if key in current:
                    continue
                current_verifier = self._current_verifier(connection, signed, at=now)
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

    def project_current_scopes(
        self,
        tenant_id: str,
        cell_id: str,
        subject: str,
        *,
        permission: RuntimePermission | None = None,
    ) -> tuple[OrganizationAppointmentScopeProjection, ...]:
        """Project present source-bound scopes for display without granting permissions."""
        now = datetime.now(UTC)
        projections: list[OrganizationAppointmentScopeProjection] = []
        for record in self.current_records(tenant_id, cell_id, subject):
            order = record.appointment
            if order.expires_at <= now or (order.cancelled and record.outcome == "verified"):
                continue
            for action in order.actions:
                if permission is not None and action.permission != permission:
                    continue
                projections.append(
                    OrganizationAppointmentScopeProjection(
                        appointment_id=order.appointment_id,
                        revision=order.revision,
                        subject=order.principal.effective_subject,
                        institutional_issuer=order.institutional_issuer,
                        permission=action.permission,
                        effect=action.effect,
                        resource_kind=action.resource_kind,
                        resource_id=action.resource_id,
                        source_id=order.source_id,
                        source_document_sha256=order.source_document_sha256,
                        first_line=order.first_line,
                        last_line=order.last_line,
                        selected_fragment=order.selected_fragment,
                        status=("verified" if record.outcome == "verified" else "review_required"),
                        reason=record.reason,
                    )
                )
        return tuple(
            sorted(
                projections,
                key=lambda item: (
                    item.permission.value,
                    item.resource_kind or "",
                    item.resource_id or "",
                    item.appointment_id,
                    item.revision,
                    item.effect,
                ),
            )
        )

    def _compose_decision(
        self,
        rows: tuple[OrganizationAppointmentRecord, ...],
        permission: RuntimePermission,
        *,
        resource_kind: str | None,
        resource_id: str | None,
        evaluated_at: datetime | None = None,
    ) -> OrganizationActionDecision:
        """Compose one exact-resource decision from reconciled current records."""
        missing_resource = (
            resource_kind is None
            or resource_id is None
            or not isinstance(resource_kind, str)
            or not _valid_resource_kind(resource_kind)
            or not isinstance(resource_id, str)
            or not _valid_resource_id(resource_id)
        )
        applicable = tuple(
            row
            for row in rows
            if any(
                action.permission == permission
                and (
                    missing_resource
                    or action.resource_kind is None
                    or action.resource_id is None
                    or (action.resource_kind == resource_kind and action.resource_id == resource_id)
                )
                for action in row.appointment.actions
            )
        )
        now = evaluated_at if evaluated_at is not None else datetime.now(UTC)
        live = tuple(
            row
            for row in applicable
            if not row.appointment.cancelled
            and row.appointment.effective_at <= now < row.appointment.expires_at
        )
        pending = tuple(
            row
            for row in applicable
            if row.outcome == "review_required"
            and row.appointment.effective_at <= now < row.appointment.expires_at
        )
        if missing_resource:
            verdict: tuple[Literal["allowed", "denied", "contested", "review_required"], str] = (
                "review_required",
                "organization_appointment_exact_resource_required",
            )
        elif pending:
            verdict = ("review_required", "organization_appointment_review_required")
        else:
            effects = {
                action.effect
                for row in live
                if row.outcome == "verified"
                for action in row.appointment.actions
                if action.permission == permission
                and action.resource_kind == resource_kind
                and action.resource_id == resource_id
            }
            if effects == {"allow", "deny"}:
                verdict = ("contested", "organization_appointment_conflict")
            elif effects == {"deny"}:
                verdict = ("denied", "organization_appointment_denied")
            elif effects == {"allow"}:
                verdict = ("allowed", "organization_appointment_verified")
            elif not any(
                action.permission == permission
                for row in rows
                for action in row.appointment.actions
            ) or any(
                not row.appointment.cancelled
                and row.appointment.expires_at <= now
                and (source := self._ledger.membership_source_policy_for(row.appointment.principal))
                is not None
                and source.max_event_age_seconds is not None
                for row in applicable
            ):
                # No evidence or an expired offline order needs a fresh observation.
                # Preserve the refusal code. Neither condition authorizes this resource.
                verdict = ("review_required", "organization_appointment_not_current")
            else:
                verdict = ("denied", "organization_appointment_not_current")
        return OrganizationActionDecision(
            permission=permission,
            resource_kind=resource_kind if not missing_resource else None,
            resource_id=resource_id if not missing_resource else None,
            status=verdict[0],
            reason=verdict[1],
            records=applicable,
        )

    def project_current_actions(
        self, tenant_id: str, cell_id: str, subject: str
    ) -> tuple[
        datetime, tuple[OrganizationAppointmentRecord, ...], tuple[OrganizationActionDecision, ...]
    ]:
        """Explain current orders at one instant using the exact enforcement composer.

        The caller holds the membership projection. Return superseding orders even when
        no longer usable so the subject can see why a command disappeared.
        """
        rows = self.current_records(tenant_id, cell_id, subject)
        now = datetime.now(UTC)
        governed = self.governed_actions(tenant_id, cell_id)
        scopes = dict.fromkeys(
            (action.permission, action.resource_kind, action.resource_id)
            for row in rows
            if row.appointment.expires_at > now
            and not (row.appointment.cancelled and row.outcome == "verified")
            for action in row.appointment.actions
            if action.permission in governed
        )
        return (
            now,
            rows,
            tuple(
                self._compose_decision(
                    rows, permission, resource_kind=kind, resource_id=identifier, evaluated_at=now
                )
                for permission, kind, identifier in scopes
            ),
        )

    def decide(
        self,
        tenant_id: str,
        cell_id: str,
        subject: str,
        permission: RuntimePermission,
        *,
        resource_kind: str | None = None,
        resource_id: str | None = None,
    ) -> OrganizationActionDecision | None:
        """Apply current signed evidence to one permission and its exact request resource."""
        if permission not in self.governed_actions(tenant_id, cell_id):
            return None
        rows = self.current_records(tenant_id, cell_id, subject)
        return self._compose_decision(
            rows,
            permission,
            resource_kind=resource_kind,
            resource_id=resource_id,
        )

    def confirmed_action_refs(
        self,
        tenant_id: str,
        cell_id: str,
        subject: str,
        permission: RuntimePermission,
        *,
        resource_kind: str,
        resource_id: str,
        decision: OrganizationActionDecision,
    ) -> tuple[tuple[str, str, int], ...]:
        """Confirm exact current signed grants represented by a prior allowed decision.

        Args:
            tenant_id: Tenant whose persisted appointment rows are reconciled.
            cell_id: Cell whose persisted appointment rows are reconciled.
            subject: Exact effective subject whose grants are reconciled.
            permission: Runtime-owned action requested by the subject.
            resource_kind: Exact kind from the consumer's bound resource.
            resource_id: Exact ID from the consumer's bound resource.
            decision: Prior result that must exactly match a fresh composition.

        Returns:
            Sorted issuer, appointment ID and revision triples for current grants.

        Raises:
            OrganizationAuthorityDenied: If the scope, decision, or current signed
                appointment rows do not confirm an allowed action.
        """
        if (
            type(tenant_id) is not str
            or not tenant_id
            or tenant_id != tenant_id.strip()
            or type(cell_id) is not str
            or not cell_id
            or cell_id != cell_id.strip()
            or type(subject) is not str
            or not subject
            or subject != subject.strip()
            or type(permission) is not RuntimePermission
            or type(resource_kind) is not str
            or not _valid_resource_kind(resource_kind)
            or type(resource_id) is not str
            or not _valid_resource_id(resource_id)
            or type(decision) is not OrganizationActionDecision
            or type(decision.permission) is not RuntimePermission
            or type(decision.resource_kind) is not str
            or type(decision.resource_id) is not str
        ):
            raise OrganizationAuthorityDenied("organization_appointment_confirmation_scope_invalid")
        if permission not in self.governed_actions(tenant_id, cell_id):
            raise OrganizationAuthorityDenied(
                "organization_appointment_confirmation_action_not_governed"
            )
        if (
            decision.permission is not permission
            or decision.resource_kind != resource_kind
            or decision.resource_id != resource_id
            or decision.status != "allowed"
            or decision.reason != "organization_appointment_verified"
        ):
            raise OrganizationAuthorityDenied(
                "organization_appointment_confirmation_decision_mismatch"
            )

        rows = self.current_records(tenant_id, cell_id, subject)
        evaluated_at = datetime.now(UTC)
        current = self._compose_decision(
            rows,
            permission,
            resource_kind=resource_kind,
            resource_id=resource_id,
            evaluated_at=evaluated_at,
        )
        if current != decision:
            raise OrganizationAuthorityDenied("organization_appointment_confirmation_not_current")
        confirmed = tuple(
            sorted(
                (
                    record.appointment.institutional_issuer,
                    record.appointment.appointment_id,
                    record.appointment.revision,
                )
                for record in current.records
                if record.outcome == "verified"
                and record.appointment.principal.tenant_id == tenant_id
                and record.appointment.principal.cell_id == cell_id
                and record.appointment.principal.effective_subject == subject
                and not record.appointment.cancelled
                and record.appointment.effective_at <= evaluated_at < record.appointment.expires_at
                and any(
                    action.permission is permission
                    and action.effect == "allow"
                    and action.resource_kind == resource_kind
                    and action.resource_id == resource_id
                    for action in record.appointment.actions
                )
            )
        )
        if not confirmed:
            raise OrganizationAuthorityDenied("organization_appointment_confirmation_not_current")
        return confirmed
