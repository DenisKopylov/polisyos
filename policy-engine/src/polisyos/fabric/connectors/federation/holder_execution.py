"""Bounded aggregate execution at a source holder and exact recipient intake."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from hashlib import sha256
from typing import TYPE_CHECKING, Annotated, Literal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import (
    ArtifactGovernanceInfo,
    ArtifactTenantContextInfo,
    ArtifactWriteOptions,
    ProducerInfo,
    SchemaInfo,
    load_core_json_artifact,
)
from polisyos.core.canon import to_canonical_bytes
from polisyos.fabric.ingestion.source_rights import (
    SourceAccessRefusal,
    SourceHolder,
    SourceRecipient,
    SourceUseRequest,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from polisyos.core.artifacts import ArtifactRef, CoreJSONArtifactStore
    from polisyos.core.security import AccessScope
    from polisyos.fabric.ingestion.private_source import PrivateSourceService
    from polisyos.fabric.ingestion.source_rights import SourceRightsHead, SourceRightsJournal

_Identifier = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_.:@-]{1,128}$")]
_Digest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
_ExecutionVersion = Literal["bounded-integer-sum.v1"]
_EXECUTE: _ExecutionVersion = "bounded-integer-sum.v1"
_HOLDER_PRODUCER = "fabric.holder_compute"
_HOLDER_KIND = "fabric.holder_compute_receipt"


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


class HolderComputeMeasure(_HolderContract):
    """Measurement configured by the recipient for one exact holder data version."""

    source_id: _Identifier
    source_sha256: _Digest
    unit: _Identifier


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

    schema_version: Literal["1.0"] = "1.0"
    query: HolderComputeQuery
    originating_lease: HolderComputeLease
    holder: SourceHolder
    recipient: SourceRecipient
    grant_event_sha256: _Digest
    observed_at: AwareDatetime
    minimum_units: Annotated[int, Field(ge=3)]
    result: HolderAggregate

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
    ) -> None:
        if type(minimum_units) is not int or minimum_units < 3:
            raise ValueError("holder_compute_minimum_units_invalid")
        self._sources = sources
        self._path = state_path
        self._key = signing_key
        self._holder = holder
        self._profile = execution_profile
        self._minimum = minimum_units
        self._verify_lease = verify_lease
        with closing(self._connect()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS holder_queries ("
                "grant_id TEXT NOT NULL, request_key TEXT NOT NULL, intent TEXT NOT NULL, "
                "receipt BLOB, PRIMARY KEY(grant_id, request_key))"
            )

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self._path, timeout=5)

    def _require_lease(self, lease: HolderComputeLease) -> None:
        if lease.expires_at <= datetime.now(UTC) or not self._verify_lease(lease):
            raise SourceAccessRefusal("holder_compute_lease_not_current")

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
            return signed

    def receipt_for(
        self, scope: AccessScope, query: HolderComputeQuery, lease: HolderComputeLease
    ) -> SignedHolderComputeReceipt:
        """Reconcile a lost response without admitting or repeating physical work."""
        with self._sources.rights.admit(
            scope, query.use, ("read", "compute", "derive", "release")
        ) as head:
            if head.grant.holder != self._holder or query.execution_profile != self._profile:
                raise SourceAccessRefusal("holder_compute_profile_not_admitted")
            self._require_lease(lease)
            receipt = self._select_intent(query, lease, reserve=False)
            if receipt is None:
                raise HolderComputeUnknownError("holder_compute_effect_not_observed")
            return receipt

    async def execute(
        self, scope: AccessScope, query: HolderComputeQuery, lease: HolderComputeLease
    ) -> SignedHolderComputeReceipt:
        """Reserve the exact request, run one holder effect, and sign the bounded result."""
        rights = self._sources.rights
        effects = ("read", "compute", "derive", "release")
        with rights.admit(scope, query.use, effects) as head:
            if head.grant.holder != self._holder or query.execution_profile != self._profile:
                raise SourceAccessRefusal("holder_compute_profile_not_admitted")
            self._require_lease(lease)
            replay = self._select_intent(query, lease, reserve=True)
            if replay is not None:
                return replay
        basis, rows = await self._sources._read_slice(
            scope, query.use, ("read", "compute", "derive"), require_distinct_units=True
        )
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
            self._require_lease(lease)
            receipt = HolderComputeReceipt(
                query=query,
                originating_lease=lease,
                holder=self._holder,
                recipient=head.grant.recipient,
                grant_event_sha256=head.grant_event_sha256,
                observed_at=basis.observed_at,
                minimum_units=self._minimum,
                result=result,
            )
            signed = SignedHolderComputeReceipt(
                receipt=receipt, signature=self._key.sign(receipt.signature_payload()).hex()
            )
            with closing(self._connect()) as db, db:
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
            self._verify(signed, query, head)
            result_ref = store.put_json(
                signed,
                ArtifactWriteOptions(
                    kind=_HOLDER_KIND,
                    media_type="application/json",
                    schema=SchemaInfo(name="fabric.SignedHolderComputeReceipt", version="1.0"),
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
    ) -> HolderAggregate:
        """Release one fresh verified result only under the current exact assignment."""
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
            return self._verify(signed, query, head)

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
