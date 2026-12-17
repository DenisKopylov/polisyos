"""Bounded aggregate execution at a source holder and exact recipient intake."""

from __future__ import annotations

import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from fractions import Fraction
from hashlib import sha256
from typing import TYPE_CHECKING, Annotated, Literal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import (
    ArtifactGovernanceInfo,
    ArtifactRef,
    ArtifactTenantContextInfo,
    ArtifactWriteOptions,
    ProducerInfo,
    SchemaInfo,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
    read_core_json_artifact_bytes,
)
from polisyos.core.canon import to_canonical_bytes
from polisyos.fabric.ingestion.source_rights import (
    SourceAccessRefusal,
    SourceDateWindow,
    SourceEffect,
    SourceHolder,
    SourceRecipient,
    SourceUseRequest,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from polisyos.core.artifacts import CoreJSONArtifactStore, InputRef
    from polisyos.core.security import AccessScope
    from polisyos.fabric.ingestion.private_source import PrivateSourceService
    from polisyos.fabric.ingestion.source_rights import SourceRightsHead, SourceRightsJournal

_Identifier = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_.:@-]{1,128}$")]
_Digest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
_ExecutionVersion = Literal["bounded-integer-sum.v1"]
_EXECUTE: _ExecutionVersion = "bounded-integer-sum.v1"
_HOLDER_PRODUCER = "fabric.holder_compute"
_HOLDER_KIND = "fabric.holder_compute_receipt"
_COMPARISON_KIND = "fabric.holder_jurisdiction_comparison"
_OVERLAP_REFUSAL = "holder_compute_overlap_with_prior_release"
_SINGLE_UNIT_DISCLOSURE_REFUSAL = "holder_compute_single_participant_disclosure"
_MEMBERSHIP_RULE = "holder_protected_unit_membership.v2"
_MEMBERSHIP_POLICY = "protected_unit_membership.v1"
_SINGLE_SNAPSHOT_POLICY = "single_snapshot_disjoint_inclusive_windows+protected_unit_membership.v1"
_COMPARISON_EFFECTS: tuple[SourceEffect, ...] = ("compute", "derive", "release")


class _HolderContract(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")


class HolderComputeLease(_HolderContract):
    """Exact native worker ownership checked by the configured job owner."""

    job_id: _Identifier
    attempt: Annotated[int, Field(ge=1)]
    lease_id: _Identifier
    expires_at: AwareDatetime


class HolderComputeQuery(_HolderContract):
    """Receive one bound operation and durable replay identity, without raw locations."""

    use: SourceUseRequest
    execution_profile: _Identifier
    idempotency_key: _Identifier
    executable_version: _ExecutionVersion = _EXECUTE


def _query_sha256(query: HolderComputeQuery) -> str:
    """Hash the exact canonical holder query for disclosure audit and signed replay."""
    return f"sha256:{sha256(to_canonical_bytes(query.model_dump(mode='json'))).hexdigest()}"


def _membership_payload(query_digest: str, units: set[str]) -> bytes:
    """Bind one release to its exact holder-local protected unit set."""
    return b"polisyos.fabric.holder-membership.v1\0" + to_canonical_bytes(
        [query_digest, *sorted(units)]
    )


class HolderMetricDefinition(_HolderContract):
    """Pinned interpretation of the measured value, denominator and time origin."""

    metric_revision: _Identifier
    denominator_definition: _Identifier
    time_origin: _Identifier


class HolderComputeMeasure(_HolderContract):
    """Measurement configured by the recipient for one exact holder data version."""

    source_id: _Identifier
    source_sha256: _Digest
    unit: _Identifier
    definition: HolderMetricDefinition | None = None

    def jurisdiction_profile_id(self) -> str:
        """Bind the immutable source and elected metric interpretation to the signed query."""
        if self.definition is None:
            raise ValueError("holder_comparison_definition_required")
        digest = sha256(to_canonical_bytes(self.model_dump(mode="json"))).hexdigest()
        return f"holder-jurisdiction-v1-{digest}"


class HolderAggregate(_HolderContract):
    """One admitted sum or a non-disclosing small-slice status."""

    state: Literal["complete", "suppressed"]
    row_count: Annotated[int, Field(ge=1)] | None = None
    total: int | None = None
    reason: Literal["insufficient_protected_units"] | None = None

    @model_validator(mode="after")
    def _require_shape(self) -> HolderAggregate:
        if self.state == "complete":
            valid = self.row_count is not None and self.total is not None and self.reason is None
        else:
            valid = self.row_count is None and self.total is None and self.reason is not None
        if not valid:
            raise ValueError("holder_aggregate_status_payload_mismatch")
        return self


class HolderComputeReceipt(_HolderContract):
    """Record original query, exact assignment, signer, and output together."""

    schema_version: Literal["1.0", "2.0"] = "1.0"
    query: HolderComputeQuery
    originating_lease: HolderComputeLease
    holder: SourceHolder
    recipient: SourceRecipient
    grant_event_sha256: _Digest
    observed_at: AwareDatetime
    minimum_units: Annotated[int, Field(ge=3)]
    result: HolderAggregate
    disclosure_query_sha256: _Digest | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    disclosure_policy: (
        Literal[
            "protected_unit_membership.v1",
            "single_snapshot_disjoint_inclusive_windows+protected_unit_membership.v1",
        ]
        | None
    ) = Field(default=None, exclude_if=lambda value: value is None)
    disclosure_decision: Literal["admitted", "suppressed"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _validate_disclosure_decision(self) -> HolderComputeReceipt:
        fields = (
            self.disclosure_query_sha256,
            self.disclosure_policy,
            self.disclosure_decision,
        )
        if self.schema_version == "1.0":
            if any(value is not None for value in fields):
                raise ValueError("holder_compute_legacy_disclosure_fields_forbidden")
            return self
        if any(value is None for value in fields):
            raise ValueError("holder_compute_disclosure_decision_incomplete")
        if self.disclosure_query_sha256 != _query_sha256(self.query):
            raise ValueError("holder_compute_disclosure_query_digest_mismatch")
        expected = "admitted" if self.result.state == "complete" else "suppressed"
        if self.disclosure_decision != expected:
            raise ValueError("holder_compute_disclosure_result_mismatch")
        return self

    def signature_payload(self) -> bytes:
        """Return canonical receipt bytes within the holder execution signing domain."""
        return b"polisyos.fabric.holder-compute.v1\0" + to_canonical_bytes(
            self.model_dump(mode="json")
        )


class SignedHolderComputeReceipt(_HolderContract):
    """Authenticate one exact holder result with the independently pinned holder key."""

    receipt: HolderComputeReceipt
    signature: Annotated[str, Field(pattern=r"^[a-f0-9]{128}$")]


class HolderComputeUnknownError(ValueError):
    """The same operation exists without a reconciled executor receipt."""


class HolderComputeService:
    """Execute only bounded aggregate queries inside a provisioned source holder."""

    def __init__(
        self,
        *,
        sources: PrivateSourceService,
        state_path: Path,
        signing_key: Ed25519PrivateKey,
        holder: SourceHolder,
        execution_profile: str,
        minimum_units: int,
        verify_lease: Callable[[HolderComputeLease], bool],
        single_snapshot_release: HolderComputeMeasure | None = None,
    ) -> None:
        if type(minimum_units) is not int or minimum_units < 3:
            raise ValueError("holder_compute_minimum_units_invalid")
        self._sources = sources
        self._path = state_path
        self._key = signing_key
        self._unit_digest_key = sha256(
            b"polisyos.fabric.holder-compute.protected-unit-key.v1"
            + bytes((0,))
            + signing_key.private_bytes_raw()
        ).digest()
        self._holder = holder
        self._profile = execution_profile
        self._minimum = minimum_units
        self._verify_lease = verify_lease
        self._single_snapshot_release = single_snapshot_release
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "CREATE TABLE IF NOT EXISTS holder_queries ("
                "grant_id TEXT NOT NULL, request_key TEXT NOT NULL, intent TEXT NOT NULL, "
                "receipt BLOB, PRIMARY KEY(grant_id, request_key))"
            )
            self._configure_disclosure(db)

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self._path, timeout=5)

    def _require_lease(self, lease: HolderComputeLease) -> None:
        if lease.expires_at <= datetime.now(UTC) or not self._verify_lease(lease):
            raise SourceAccessRefusal("holder_compute_lease_not_current")

    def _configure_disclosure(self, db: sqlite3.Connection) -> None:
        db.execute(
            "CREATE TABLE IF NOT EXISTS holder_disclosure_basis ("
            "singleton INTEGER PRIMARY KEY CHECK(singleton = 1), basis BLOB NOT NULL)"
        )
        prior = db.execute("SELECT basis FROM holder_disclosure_basis").fetchone()
        measure = self._single_snapshot_release
        if measure is None and prior is not None:
            raise ValueError("holder_compute_disclosure_basis_required")
        if measure is not None:
            if (
                measure.definition is not None
                and self._profile != measure.jurisdiction_profile_id()
            ):
                raise ValueError("holder_comparison_measure_profile_mismatch")
            basis = to_canonical_bytes(
                {
                    "measure": measure.model_dump(mode="json"),
                    "holder": self._holder.model_dump(mode="json"),
                    "signer": self._key.public_key().public_bytes_raw().hex(),
                    "minimum_units": self._minimum,
                    "execution_profile": self._profile,
                    "rule": "single_snapshot_disjoint_inclusive_windows.v1",
                }
            )
            if prior is None:
                if db.execute("SELECT 1 FROM holder_queries LIMIT 1").fetchone() is not None:
                    raise ValueError("holder_compute_disclosure_history_unknown")
                db.execute("INSERT INTO holder_disclosure_basis VALUES (1, ?)", (basis,))
            elif prior != (basis,):
                raise ValueError("holder_compute_disclosure_basis_mismatch")
            db.execute(
                "CREATE TABLE IF NOT EXISTS holder_disclosed_windows ("
                "first_day TEXT NOT NULL, last_day TEXT NOT NULL, "
                "PRIMARY KEY(first_day, last_day))"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS holder_disclosure_refusals ("
                "grant_id TEXT NOT NULL, request_key TEXT NOT NULL, "
                "PRIMARY KEY(grant_id, request_key))"
            )

        ledger_tables = {
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name IN ('holder_disclosed_units', 'holder_disclosure_audit')"
            ).fetchall()
        }
        db.execute(
            "CREATE TABLE IF NOT EXISTS holder_membership_basis ("
            "singleton INTEGER PRIMARY KEY CHECK(singleton = 1), basis BLOB NOT NULL)"
        )
        membership_basis = to_canonical_bytes(
            {
                "holder": self._holder.model_dump(mode="json"),
                "signer": self._key.public_key().public_bytes_raw().hex(),
                "minimum_units": self._minimum,
                "execution_profile": self._profile,
                "protected_unit_columns": self._sources._protected_unit_column_basis(),
                "rule": _MEMBERSHIP_RULE,
                "key_derivation": "sha256-ed25519-private-key-domain-separated.v1",
                "unit_digest": "hmac-sha256.v1",
            }
        )
        prior_membership_basis = db.execute(
            "SELECT basis FROM holder_membership_basis WHERE singleton = 1"
        ).fetchone()
        if prior_membership_basis is None:
            if db.execute("SELECT 1 FROM holder_queries LIMIT 1").fetchone() is not None:
                raise ValueError("holder_compute_disclosure_history_unknown")
            if (
                measure is not None
                and db.execute("SELECT 1 FROM holder_disclosed_windows LIMIT 1").fetchone()
                is not None
            ):
                raise ValueError("holder_compute_disclosure_history_unknown")
            db.execute("INSERT INTO holder_membership_basis VALUES (1, ?)", (membership_basis,))
        elif prior_membership_basis != (membership_basis,):
            raise ValueError("holder_compute_membership_basis_mismatch")
        elif ledger_tables != {"holder_disclosed_units", "holder_disclosure_audit"}:
            raise ValueError("holder_compute_disclosure_history_unknown")

        db.execute(
            "CREATE TABLE IF NOT EXISTS holder_disclosed_units ("
            "grant_id TEXT NOT NULL, request_key TEXT NOT NULL, unit_digest TEXT NOT NULL, "
            "PRIMARY KEY(grant_id, request_key, unit_digest))"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS holder_disclosure_audit ("
            "grant_id TEXT NOT NULL, request_key TEXT NOT NULL, query_sha256 TEXT NOT NULL, "
            "decision TEXT NOT NULL CHECK(decision IN ('admitted', 'suppressed', 'refused')), "
            "reason TEXT NOT NULL, unit_set_signature TEXT, PRIMARY KEY(grant_id, request_key))"
        )

    def _require_profile(self, query: HolderComputeQuery, head: SourceRightsHead) -> None:
        if head.grant.holder != self._holder or query.execution_profile != self._profile:
            raise SourceAccessRefusal("holder_compute_profile_not_admitted")
        measure = self._single_snapshot_release
        if measure is not None and (query.use.source_id, query.use.source_sha256) != (
            measure.source_id,
            measure.source_sha256,
        ):
            raise SourceAccessRefusal("holder_compute_disclosure_source_not_admitted")

    def _select_intent(
        self, query: HolderComputeQuery, lease: HolderComputeLease, *, reserve: bool
    ) -> SignedHolderComputeReceipt | None:
        key = (query.use.grant_id, query.idempotency_key)
        payload = [query.model_dump(mode="json"), lease.job_id]
        intent = sha256(to_canonical_bytes(payload)).hexdigest()
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            prior = db.execute(
                "SELECT intent, receipt FROM holder_queries WHERE grant_id = ? AND request_key = ?",
                key,
            ).fetchone()
            if prior is None:
                if not reserve:
                    raise HolderComputeUnknownError("holder_compute_effect_not_observed")
                db.execute("INSERT INTO holder_queries VALUES (?, ?, ?, NULL)", (*key, intent))
                return None
            if prior[0] != intent:
                raise SourceAccessRefusal("holder_compute_idempotency_conflict")
            if prior[1] is None:
                decision = db.execute(
                    "SELECT decision, reason FROM holder_disclosure_audit "
                    "WHERE grant_id = ? AND request_key = ?",
                    key,
                ).fetchone()
                if decision is not None and decision[0] == "refused":
                    raise SourceAccessRefusal(decision[1])
                if (
                    self._single_snapshot_release is not None
                    and db.execute(
                        "SELECT 1 FROM holder_disclosure_refusals "
                        "WHERE grant_id = ? AND request_key = ?",
                        key,
                    ).fetchone()
                    is not None
                ):
                    raise SourceAccessRefusal(_OVERLAP_REFUSAL)
                raise HolderComputeUnknownError("holder_compute_effect_unreconciled")
            signed = SignedHolderComputeReceipt.model_validate_json(prior[1])
            try:
                self._key.public_key().verify(
                    bytes.fromhex(signed.signature), signed.receipt.signature_payload()
                )
            except InvalidSignature as exc:
                raise SourceAccessRefusal("holder_compute_receipt_signature_invalid") from exc
            if (
                signed.receipt.query != query
                or signed.receipt.originating_lease.job_id != lease.job_id
            ):
                raise SourceAccessRefusal("holder_compute_receipt_binding_mismatch")
            if signed.receipt.schema_version != "2.0":
                raise SourceAccessRefusal("holder_compute_disclosure_decision_missing")
            return signed

    def receipt_for(
        self, scope: AccessScope, query: HolderComputeQuery, lease: HolderComputeLease
    ) -> SignedHolderComputeReceipt:
        """Reconcile a lost response without admitting or repeating physical work."""
        with self._sources.rights.admit(
            scope, query.use, ("read", "compute", "derive", "release")
        ) as head:
            self._require_profile(query, head)
            self._require_lease(lease)
            receipt = self._select_intent(query, lease, reserve=False)
            if receipt is None:
                raise HolderComputeUnknownError("holder_compute_effect_not_observed")
            return receipt

    def _reserve_disclosure(
        self,
        db: sqlite3.Connection,
        query: HolderComputeQuery,
        protected_unit_digests: tuple[str, ...],
        result: HolderAggregate,
    ) -> str | None:
        """Atomically admit one aggregate against prior holder-local unit membership."""
        key = (query.use.grant_id, query.idempotency_key)
        query_sha256 = _query_sha256(query)

        def record(decision: str, reason: str, units: set[str] | None = None) -> None:
            db.execute(
                "INSERT INTO holder_disclosure_audit "
                "(grant_id, request_key, query_sha256, decision, reason, unit_set_signature) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    *key,
                    query_sha256,
                    decision,
                    reason,
                    self._key.sign(_membership_payload(query_sha256, units)).hex()
                    if units is not None
                    else None,
                ),
            )

        if result.state == "suppressed":
            record("suppressed", result.reason or "insufficient_protected_units")
            return None

        current_units = set(protected_unit_digests)
        if len(current_units) != result.row_count or not current_units:
            reason = "holder_compute_disclosure_membership_not_established"
            record("refused", reason)
            return reason

        window = query.use.window
        first, last = window.start.isoformat(), window.end.isoformat()
        if self._single_snapshot_release is not None:
            overlap = db.execute(
                "SELECT 1 FROM holder_disclosed_windows WHERE first_day <= ? AND last_day >= ? "
                "AND (first_day <> ? OR last_day <> ?) LIMIT 1",
                (last, first, first, last),
            ).fetchone()
            if overlap is not None:
                db.execute(
                    "INSERT INTO holder_disclosure_refusals VALUES (?, ?)",
                    key,
                )
                record("refused", _OVERLAP_REFUSAL)
                return _OVERLAP_REFUSAL

        prior_selections: dict[tuple[str, str], set[str]] = {}
        for grant_id, request_key, unit_digest in db.execute(
            "SELECT grant_id, request_key, unit_digest FROM holder_disclosed_units"
        ).fetchall():
            prior_selections.setdefault((grant_id, request_key), set()).add(unit_digest)
        # Compare complete selection sets, including a fully missing prior group.
        # Changing one participant while preserving a row count changes this partition.
        membership: dict[str, set[tuple[str, str]]] = {}
        for grant_id, request_key, receipt, digest, decision, expected in db.execute(
            "SELECT q.grant_id,q.request_key,q.receipt,"
            "a.query_sha256,a.decision,a.unit_set_signature "
            "FROM holder_queries q LEFT JOIN holder_disclosure_audit a "
            "USING(grant_id, request_key) "
            "WHERE q.receipt IS NOT NULL"
        ):
            signed = SignedHolderComputeReceipt.model_validate_json(receipt)
            selected_key = (grant_id, request_key)
            members = prior_selections.pop(selected_key, set())
            try:
                public_key = self._key.public_key()
                public_key.verify(
                    bytes.fromhex(signed.signature), signed.receipt.signature_payload()
                )
                if members:
                    public_key.verify(bytes.fromhex(expected), _membership_payload(digest, members))
            except (InvalidSignature, ValueError, TypeError):
                reason = "holder_compute_disclosure_history_unknown"
                record("refused", reason)
                return reason
            previous = signed.receipt.query
            if (
                signed.receipt.schema_version != "2.0"
                or signed.receipt.holder != self._holder
                or (previous.use.grant_id, previous.idempotency_key) != selected_key
                or digest != signed.receipt.disclosure_query_sha256
                or decision != signed.receipt.disclosure_decision
                or len(members) != (signed.receipt.result.row_count or 0)
                or (not members and expected is not None)
            ):
                reason = "holder_compute_disclosure_history_unknown"
                record("refused", reason)
                return reason
            for unit_digest in members:
                membership.setdefault(unit_digest, set()).add(selected_key)
        if prior_selections:
            reason = "holder_compute_disclosure_history_unknown"
            record("refused", reason)
            return reason
        prior_classes: dict[frozenset[tuple[str, str]], set[str]] = {}
        for unit_digest, pattern in membership.items():
            prior_classes.setdefault(frozenset(pattern), set()).add(unit_digest)
        new_units = current_units - membership.keys()
        if len(new_units) == 1:
            reason = _SINGLE_UNIT_DISCLOSURE_REFUSAL
            record("refused", reason)
            return reason
        for class_units in prior_classes.values():
            selected = class_units & current_units
            unselected = class_units - current_units
            if selected and unselected and (len(selected) == 1 or len(unselected) == 1):
                reason = _SINGLE_UNIT_DISCLOSURE_REFUSAL
                record("refused", reason)
                return reason

        if self._single_snapshot_release is not None:
            db.execute(
                "INSERT OR IGNORE INTO holder_disclosed_windows VALUES (?, ?)", (first, last)
            )
        db.executemany(
            "INSERT INTO holder_disclosed_units (grant_id, request_key, unit_digest) "
            "VALUES (?, ?, ?)",
            ((*key, unit_digest) for unit_digest in sorted(current_units)),
        )
        record("admitted", "", current_units)
        return None

    async def execute(
        self, scope: AccessScope, query: HolderComputeQuery, lease: HolderComputeLease
    ) -> SignedHolderComputeReceipt:
        """Reserve the exact request, run one holder effect, and sign the bounded result."""
        rights = self._sources.rights
        effects = ("read", "compute", "derive", "release")
        with rights.admit(scope, query.use, effects) as head:
            self._require_profile(query, head)
            self._require_lease(lease)
            replay = self._select_intent(query, lease, reserve=True)
            if replay is not None:
                return replay
        selected = await self._sources._read_slice(
            scope,
            query.use,
            ("read", "compute", "derive"),
            require_distinct_units=True,
            unit_digest_key=self._unit_digest_key,
        )
        basis, rows = selected.basis, selected.rows
        result = (
            HolderAggregate(
                state="complete",
                row_count=len(rows.rows),
                total=sum(row.value for row in rows.rows),
            )
            if len(rows.rows) >= self._minimum
            else HolderAggregate(state="suppressed", reason="insufficient_protected_units")
        )
        with rights.admit(scope, query.use, effects) as head:
            self._require_profile(query, head)
            self._require_lease(lease)
            with closing(self._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                refusal = self._reserve_disclosure(
                    db, query, selected.protected_unit_digests, result
                )
                if refusal is not None:
                    db.commit()
                    raise SourceAccessRefusal(refusal)
                receipt = HolderComputeReceipt(
                    schema_version="2.0",
                    query=query,
                    originating_lease=lease,
                    holder=self._holder,
                    recipient=head.grant.recipient,
                    grant_event_sha256=head.grant_event_sha256,
                    observed_at=basis.observed_at,
                    minimum_units=self._minimum,
                    result=result,
                    disclosure_query_sha256=_query_sha256(query),
                    disclosure_policy=(
                        _SINGLE_SNAPSHOT_POLICY
                        if self._single_snapshot_release is not None
                        else _MEMBERSHIP_POLICY
                    ),
                    disclosure_decision=(
                        "admitted" if result.state == "complete" else "suppressed"
                    ),
                )
                signed = SignedHolderComputeReceipt(
                    receipt=receipt, signature=self._key.sign(receipt.signature_payload()).hex()
                )
                update = db.execute(
                    "UPDATE holder_queries SET receipt = ? WHERE grant_id = ? "
                    "AND request_key = ? AND receipt IS NULL",
                    (
                        to_canonical_bytes(signed.model_dump(mode="json")),
                        query.use.grant_id,
                        query.idempotency_key,
                    ),
                )
                if update.rowcount != 1:
                    raise HolderComputeUnknownError("holder_compute_effect_unreconciled")
            return signed


class HolderComputeReceiver:
    """Verify holder output independently, then expose only useful admitted aggregates."""

    def __init__(
        self,
        *,
        rights: SourceRightsJournal,
        holder: SourceHolder,
        execution_profile: str,
        signer_public_key: bytes,
        minimum_units: int,
        comparison_measure: HolderComputeMeasure | None = None,
    ) -> None:
        if type(minimum_units) is not int or minimum_units < 3:
            raise ValueError("holder_compute_minimum_units_invalid")
        self._rights = rights
        self._holder = holder
        self._profile = execution_profile
        self._key = Ed25519PublicKey.from_public_bytes(signer_public_key)
        self._minimum = minimum_units
        self._comparison_measure = comparison_measure

    @property
    def rights(self) -> SourceRightsJournal:
        """Share the source owner with the receiving runtime's egress fence."""
        return self._rights

    def _verify(
        self,
        signed: SignedHolderComputeReceipt,
        query: HolderComputeQuery,
        head: SourceRightsHead,
        *,
        require_disclosure_decision: bool = False,
    ) -> HolderAggregate:
        receipt = signed.receipt
        grant = head.grant
        if (
            receipt.query != query
            or query.execution_profile != self._profile
            or receipt.holder != self._holder
            or grant.holder != self._holder
            or receipt.recipient != grant.recipient
            or receipt.grant_event_sha256 != head.grant_event_sha256
            or receipt.minimum_units != self._minimum
            or not grant.effective_at <= receipt.observed_at < grant.expires_at
            or receipt.observed_at >= receipt.originating_lease.expires_at
            or receipt.observed_at > datetime.now(UTC)
            or (receipt.result.row_count is not None and receipt.result.row_count < self._minimum)
        ):
            raise SourceAccessRefusal("holder_compute_receipt_binding_mismatch")
        if receipt.schema_version == "2.0":
            expected_decision = "admitted" if receipt.result.state == "complete" else "suppressed"
            if (
                receipt.disclosure_query_sha256 != _query_sha256(query)
                or receipt.disclosure_policy not in {_MEMBERSHIP_POLICY, _SINGLE_SNAPSHOT_POLICY}
                or receipt.disclosure_decision != expected_decision
            ):
                raise SourceAccessRefusal("holder_compute_disclosure_decision_invalid")
        elif require_disclosure_decision:
            raise SourceAccessRefusal("holder_compute_disclosure_decision_missing")
        elif any(
            value is not None
            for value in (
                receipt.disclosure_query_sha256,
                receipt.disclosure_policy,
                receipt.disclosure_decision,
            )
        ):
            raise SourceAccessRefusal("holder_compute_legacy_disclosure_fields_forbidden")
        try:
            self._key.verify(bytes.fromhex(signed.signature), receipt.signature_payload())
        except InvalidSignature as exc:
            raise SourceAccessRefusal("holder_compute_receipt_signature_invalid") from exc
        return receipt.result

    @staticmethod
    def _require_scope(scope: AccessScope, store: CoreJSONArtifactStore) -> None:
        scope_check = getattr(store, "has_scoped_read_owner", None)
        if (
            scope.cell_id is None
            or not callable(scope_check)
            or not scope_check(tenant_id=scope.tenant_id, cell_id=scope.cell_id)
        ):
            raise SourceAccessRefusal("holder_compute_cas_scope_not_admitted")

    def admit(
        self,
        scope: AccessScope,
        query: HolderComputeQuery,
        signed: SignedHolderComputeReceipt,
        *,
        store: CoreJSONArtifactStore,
    ) -> ArtifactRef:
        """Publish the exact signed aggregate to the current recipient's bounded CAS."""
        self._require_scope(scope, store)
        with self._rights.admit(
            scope, query.use, ("compute", "derive", "store", "release")
        ) as head:
            self._verify(signed, query, head, require_disclosure_decision=True)
            result_ref = store.put_json(
                signed,
                ArtifactWriteOptions(
                    kind=_HOLDER_KIND,
                    media_type="application/json",
                    schema=SchemaInfo(
                        name="fabric.SignedHolderComputeReceipt",
                        version=signed.receipt.schema_version,
                    ),
                    producer=ProducerInfo(component=_HOLDER_PRODUCER, version="1"),
                    governance=ArtifactGovernanceInfo(classification="internal"),
                    tenant_context=ArtifactTenantContextInfo(
                        tenant_id=scope.tenant_id, cell_id=scope.cell_id
                    ),
                ),
                return_selected_profile=True,
            )
        self._rights.bind_artifacts(scope, query.use, (result_ref,))
        return result_ref

    def read(
        self,
        scope: AccessScope,
        query: HolderComputeQuery,
        ref: ArtifactRef,
        *,
        store: CoreJSONArtifactStore,
        require_disclosure_decision: bool = True,
    ) -> HolderAggregate:
        """Read one current result; opt in explicitly when verifying historical v1 data."""
        self._require_scope(scope, store)
        with self._rights.admit(scope, query.use, ("compute", "derive", "release")) as head:
            binding = self._rights.source_binding_for_ref(ref)
            if (
                binding is None
                or binding.grant_event_sha256 != head.grant_event_sha256
                or ref.kind != _HOLDER_KIND
            ):
                raise SourceAccessRefusal("holder_compute_receipt_not_enrolled")
            payload = load_core_json_artifact(store, ref)
            signed = SignedHolderComputeReceipt.model_validate(payload)
            return self._verify(
                signed,
                query,
                head,
                require_disclosure_decision=require_disclosure_decision,
            )

    def require_selected_release(
        self,
        scope: AccessScope,
        ref: ArtifactRef,
        *,
        store: CoreJSONArtifactStore,
    ) -> None:
        """Verify an exact selected receipt and current grant before source-lineage release."""
        self._require_scope(scope, store)
        if ref.kind != _HOLDER_KIND or ref.manifest_profile_sha256 is None:
            raise SourceAccessRefusal("holder_compute_exact_receipt_required")
        binding = self._rights.source_binding_for_ref(ref)
        if binding is None:
            raise SourceAccessRefusal("holder_compute_receipt_not_enrolled")
        payload = load_core_json_artifact(store, ref)
        signed = SignedHolderComputeReceipt.model_validate(payload)
        if signed.receipt.schema_version != "2.0":
            raise SourceAccessRefusal("holder_compute_disclosure_decision_missing")
        self.read(
            scope,
            signed.receipt.query,
            ref,
            store=store,
            require_disclosure_decision=True,
        )

    def read_for_comparison(
        self,
        scope: AccessScope,
        query: HolderComputeQuery,
        ref: ArtifactRef,
        *,
        unit: str,
        store: CoreJSONArtifactStore,
    ) -> HolderAggregate:
        """Reopen a current receipt only in its configured source measure and unit."""
        measure = self._comparison_measure
        if type(measure) is not HolderComputeMeasure or (
            query.use.source_id,
            query.use.source_sha256,
            unit,
        ) != (measure.source_id, measure.source_sha256, measure.unit):
            raise SourceAccessRefusal("holder_compute_comparison_measure_not_admitted")
        return self.read(scope, query, ref, store=store)

    def _jurisdiction_reading(
        self,
        scope: AccessScope,
        selection: HolderJurisdictionSelection,
        store: CoreJSONArtifactStore,
    ) -> HolderJurisdictionReading:
        query, ref = selection.query, selection.receipt_ref
        measure = self._comparison_measure
        if (
            type(measure) is not HolderComputeMeasure
            or measure.definition is None
            or (query.use.source_id, query.use.source_sha256)
            != (measure.source_id, measure.source_sha256)
            or query.execution_profile != self._profile
            or query.execution_profile != measure.jurisdiction_profile_id()
        ):
            raise SourceAccessRefusal("holder_compute_comparison_measure_not_admitted")
        self._require_scope(scope, store)
        head = self._rights.current_head(query.use.grant_id)
        grant = head.grant
        binding = self._rights.source_binding_for_ref(ref)
        if (
            grant.holder != self._holder
            or not grant.recipient.matches(scope)
            or any(
                getattr(query.use, name) != getattr(grant, name)
                for name in SourceUseRequest.model_fields
            )
            or not set(_COMPARISON_EFFECTS).issubset(grant.effects)
            or ref.kind != _HOLDER_KIND
            or binding is None
            or binding.grant_event_sha256 != head.grant_event_sha256
        ):
            raise SourceAccessRefusal("holder_comparison_source_not_enrolled")
        if head.status == "revoked":
            return HolderJurisdictionReading(
                holder=self._holder,
                definition=measure.definition,
                unit=measure.unit,
                window=query.use.window,
                rights_event_sha256=head.current_event_sha256,
                status="withdrawn",
            )
        aggregate = self.read(scope, query, ref, store=store)
        return HolderJurisdictionReading(
            holder=self._holder,
            receipt_ref=ref,
            definition=measure.definition,
            unit=measure.unit,
            window=query.use.window,
            rights_event_sha256=head.current_event_sha256,
            status=aggregate.state,
            total=aggregate.total,
            row_count=aggregate.row_count,
        )


@dataclass(frozen=True, slots=True)
class HolderJurisdictionSelection:
    """Select an admitted exact receipt and its configured independent verifier."""

    receiver: HolderComputeReceiver
    query: HolderComputeQuery
    receipt_ref: ArtifactRef


class HolderJurisdictionReading(_HolderContract):
    """Describe one jurisdiction's admitted bounded output or its explicit absence."""

    holder: SourceHolder
    receipt_ref: ArtifactRef | None = None
    definition: HolderMetricDefinition
    unit: _Identifier
    window: SourceDateWindow
    rights_event_sha256: _Digest
    status: Literal["complete", "suppressed", "withdrawn"]
    total: int | None = None
    row_count: Annotated[int, Field(ge=1)] | None = None

    @model_validator(mode="after")
    def _require_admitted_values(self) -> HolderJurisdictionReading:
        values = (self.total, self.row_count)
        if self.status == "complete":
            valid = all(value is not None for value in values)
        else:
            valid = all(value is None for value in values)
        if not valid or (self.status == "withdrawn") != (self.receipt_ref is None):
            raise ValueError("holder_jurisdiction_values_status_mismatch")
        return self


class HolderJurisdictionComparison(_HolderContract):
    """Persist a descriptive comparison with its applicable definitions and scopes."""

    schema_version: Literal["1.0"] = "1.0"
    authoritative_for: Literal["bounded_descriptive_comparison"] = "bounded_descriptive_comparison"
    may_not_use_for: tuple[
        Literal["individual_outcomes", "causal_effects", "public_release"], ...
    ] = (
        "individual_outcomes",
        "causal_effects",
        "public_release",
    )
    left: HolderJurisdictionReading
    right: HolderJurisdictionReading
    status: Literal["comparable", "separate", "partial"]
    changed_axes: tuple[str, ...]
    difference_numerator: int | None = None
    difference_denominator: Annotated[int, Field(ge=1)] | None = None

    @model_validator(mode="after")
    def _require_admitted_difference(self) -> HolderJurisdictionComparison:
        values = (self.difference_numerator, self.difference_denominator)
        if self.status == "comparable":
            valid = all(value is not None for value in values) and not self.changed_axes
        else:
            valid = all(value is None for value in values)
        if not valid:
            raise ValueError("holder_jurisdiction_difference_status_mismatch")
        return self


@contextmanager
def _current_jurisdiction_comparison(
    scope: AccessScope,
    left: HolderJurisdictionSelection,
    right: HolderJurisdictionSelection,
    *,
    store: CoreJSONArtifactStore,
) -> Iterator[tuple[HolderJurisdictionComparison, list[InputRef]]]:
    if (
        left.receiver.rights is not right.receiver.rights
        or left.receiver._holder == right.receiver._holder
        or left.receiver._holder.tenant_id == right.receiver._holder.tenant_id
        or left.receiver._key.public_bytes_raw() == right.receiver._key.public_bytes_raw()
        or (left.query.use.purpose, left.query.use.audience)
        != (right.query.use.purpose, right.query.use.audience)
    ):
        raise SourceAccessRefusal("holder_comparison_independent_holders_required")
    baseline = left.receiver._jurisdiction_reading(scope, left, store)
    candidate = right.receiver._jurisdiction_reading(scope, right, store)
    axes = (
        ("unit", baseline.unit, candidate.unit),
        (
            "metric_revision",
            baseline.definition.metric_revision,
            candidate.definition.metric_revision,
        ),
        (
            "denominator_definition",
            baseline.definition.denominator_definition,
            candidate.definition.denominator_definition,
        ),
        ("time_origin", baseline.definition.time_origin, candidate.definition.time_origin),
        ("observation_window", baseline.window, candidate.window),
    )
    changed_axes = tuple(name for name, first, second in axes if first != second)
    difference = None
    status: Literal["comparable", "separate", "partial"] = "partial"
    if (
        baseline.total is not None
        and candidate.total is not None
        and baseline.row_count is not None
        and candidate.row_count is not None
    ):
        if changed_axes:
            status = "separate"
        else:
            status = "comparable"
            difference = Fraction(baseline.total, baseline.row_count) - Fraction(
                candidate.total, candidate.row_count
            )
    active = tuple(
        (role, selection)
        for role, selection, reading in (
            ("left", left, baseline),
            ("right", right, candidate),
        )
        if reading.status != "withdrawn"
    )
    if not active:
        raise SourceAccessRefusal("holder_comparison_no_current_contribution")
    comparison = HolderJurisdictionComparison(
        left=baseline,
        right=candidate,
        status=status,
        changed_axes=changed_axes,
        difference_numerator=difference.numerator if difference is not None else None,
        difference_denominator=difference.denominator if difference is not None else None,
    )
    rights = left.receiver.rights
    grant_ids = tuple(selection.query.use.grant_id for _, selection in active)
    deadline = min(rights.current_head(grant_id).grant.expires_at for grant_id in grant_ids)
    with rights.hold_source_currentness(
        grant_ids,
        scope=scope,
        required_effects=_COMPARISON_EFFECTS,
        purpose=left.query.use.purpose,
        audience=left.query.use.audience,
    ):
        yield (
            comparison,
            [
                input_ref_from_artifact_ref(selection.receipt_ref, role=role)
                for role, selection in active
            ],
        )
        if datetime.now(UTC) >= deadline:
            raise SourceAccessRefusal("source_grant_expired")


def compare_holder_jurisdictions(
    scope: AccessScope,
    left: HolderJurisdictionSelection,
    right: HolderJurisdictionSelection,
    *,
    store: CoreJSONArtifactStore,
) -> ArtifactRef:
    """Persist a bounded comparison while holding its current exact dependencies."""
    with _current_jurisdiction_comparison(scope, left, right, store=store) as (comparison, inputs):
        return store.put_json(
            comparison,
            ArtifactWriteOptions(
                kind=_COMPARISON_KIND,
                media_type="application/json",
                schema=SchemaInfo(name="fabric.HolderJurisdictionComparison", version="1.0"),
                producer=ProducerInfo(component=_COMPARISON_KIND, version="1"),
                inputs=inputs,
                governance=ArtifactGovernanceInfo(classification="internal"),
                tenant_context=ArtifactTenantContextInfo(
                    tenant_id=scope.tenant_id, cell_id=scope.cell_id
                ),
            ),
            return_selected_profile=True,
        )


def read_holder_jurisdiction_comparison(
    scope: AccessScope,
    ref: ArtifactRef,
    left: HolderJurisdictionSelection,
    right: HolderJurisdictionSelection,
    *,
    store: CoreJSONArtifactStore,
) -> HolderJurisdictionComparison:
    """Read an exact comparison only while its scoped evidence supports the saved result."""
    if ref.kind != _COMPARISON_KIND or ref.manifest_profile_sha256 is None:
        raise SourceAccessRefusal("holder_comparison_exact_profile_required")
    with _current_jurisdiction_comparison(scope, left, right, store=store) as (expected, inputs):
        manifest = store.get_manifest(ref)
        if (
            manifest.kind != _COMPARISON_KIND
            or manifest.producer is None
            or manifest.producer.component != _COMPARISON_KIND
            or manifest.inputs != inputs
        ):
            raise SourceAccessRefusal("holder_comparison_lineage_not_current")
        if read_core_json_artifact_bytes(store, ref) != to_canonical_bytes(expected):
            raise SourceAccessRefusal("holder_comparison_replay_mismatch")
        return expected
