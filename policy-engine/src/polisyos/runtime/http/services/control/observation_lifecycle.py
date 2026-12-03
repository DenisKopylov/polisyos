"""Schedule scoped rechecks and retain immutable observation editions."""

from __future__ import annotations

import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Annotated, Literal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import (
    ArtifactTenantContextInfo,
    FileSystemCAS,
    ProducerInfo,
    PutOptions,
    ReadOnlyFileSystemCAS,
    SchemaInfo,
    input_ref_from_artifact_ref,
    read_core_json_artifact,
)
from polisyos.core.canon import fingerprint, to_canonical_bytes
from polisyos.core.contracts import SelectedArtifactRef
from polisyos.scientist.orchestration.engine import BudgetLimit, BudgetState, FileBudgetLedger

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from polisyos.core.security import AccessScope
    from polisyos.scientist.orchestration.engine import BudgetLedgerSnapshot

_Id = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,95}$")]
_Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
_Money = Annotated[Decimal, Field(ge=Decimal(0), max_digits=12, decimal_places=6)]
_Sequence = Annotated[int, Field(strict=True, ge=1, le=10000)]
_Mode = Literal["snapshot", "watch", "closed"]
_OPERATION_KIND = "runtime.observation_lifecycle.provider_receipt"
_CUSTODY_KIND = "runtime.observation_lifecycle.custody_receipt"
_REVISION_KIND = "runtime.observation_lifecycle.edition"
_ISSUER = ProducerInfo(component="runtime.observation_lifecycle", version="1.0")
_RECEIPT_DOMAIN = b"polisyos.observation-lifecycle.provider-receipt.v1\0"
_PAID_BUDGET = "observation-paid"
_CUSTODY_BUDGET = "observation-protected-custody"
_MAX_JOBS_PER_EDITION = 96


class ObservationScopeError(ValueError):
    """The authenticated actor does not have the selected profile's scope."""


class ObservationConflictError(ValueError):
    """The requested operation conflicts with the selected durable history."""


class ObservationCustodyCapacityError(ValueError):
    """The independently reserved owner allocation cannot cover the reaction."""


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ObservationBasis(_Record):
    """Exact source selected for one scoped observation stream."""

    source_id: _Id
    basis_ref: SelectedArtifactRef
    requested_through: _Sequence


class ObservationProfile(_Record):
    """Owner-selected spending, source, actor and custody policy for a cell."""

    profile_id: _Id
    tenant_id: _Id
    cell_id: _Id
    audience: _Id
    readers: tuple[_Id, ...] = Field(min_length=1)
    operators: tuple[_Id, ...] = Field(min_length=1)
    snapshots: tuple[SelectedArtifactRef, ...] = Field(min_length=1)
    sources: tuple[ObservationBasis, ...] = Field(min_length=1, max_length=12)
    custody_obligation_refs: tuple[SelectedArtifactRef, ...] = ()
    paid_limit_usd: _Money
    protected_reserve_usd: _Money
    fixed_check_price_usd: _Money

    @model_validator(mode="after")
    def validate_local_profile(self) -> ObservationProfile:
        """Require distinct sources and an independently protected allocation."""
        if not set(self.operators) <= set(self.readers):
            raise ValueError("observation_operator_read_scope_missing")
        if len({basis.source_id for basis in self.sources}) != len(self.sources):
            raise ValueError("observation_source_id_repeated")
        if not 0 < self.fixed_check_price_usd <= self.paid_limit_usd:
            raise ValueError("observation_paid_allocation_invalid")
        if self.custody_obligation_refs and self.protected_reserve_usd <= 0:
            raise ValueError("observation_custody_allocation_missing")
        return self


class ObservationRevisionCommand(_Record):
    """Create a dated snapshot or revise the paid watch window."""

    command_id: _Id
    expected_revision: Annotated[int, Field(strict=True, ge=0)]
    mode: _Mode
    snapshot_ref: SelectedArtifactRef
    source_ids: tuple[_Id, ...] = Field(max_length=12)
    start_at: AwareDatetime | None = None
    end_at: AwareDatetime | None = None
    cadence_seconds: Annotated[int, Field(strict=True, ge=60)] | None = None

    @model_validator(mode="after")
    def validate_schedule(self) -> ObservationRevisionCommand:
        """Constrain the finite admitted schedule and preserve mode distinctions."""
        if len(set(self.source_ids)) != len(self.source_ids):
            raise ValueError("observation_command_source_repeated")
        window = (self.start_at, self.end_at, self.cadence_seconds)
        if self.mode == "watch":
            begin, end, cadence = window
            if not self.source_ids or begin is None or end is None or cadence is None:
                raise ValueError("observation_watch_requires_sources_and_window")
            duration = end - begin
            if duration <= timedelta(0):
                raise ValueError("observation_watch_window_invalid")
            count = (duration - timedelta(microseconds=1)) // timedelta(seconds=cadence) + 1
            if count * len(self.source_ids) > _MAX_JOBS_PER_EDITION:
                raise ValueError("observation_watch_schedule_unbounded")
        elif any(value is not None for value in window):
            raise ValueError("observation_non_watch_cannot_schedule_paid_operations")
        return self


class ObservationRecheckCommand(_Record):
    """Request one explicit paid source recheck under an exact current edition."""

    command_id: _Id
    expected_revision: Annotated[int, Field(strict=True, ge=1)]
    source_id: _Id


class ObservationIntent(_Record):
    """Durable physical operation selected before contacting an independent provider."""

    event_id: _Id
    tenant_id: _Id
    cell_id: _Id
    audience: _Id
    plan_id: _Id
    revision: Annotated[int, Field(strict=True, ge=1)]
    edition_ref: SelectedArtifactRef
    mode: Literal["scheduled", "recheck"]
    basis: ObservationBasis
    due_at: AwareDatetime
    provider_profile_sha256: _Digest
    quoted_usd: _Money

    @property
    def digest(self) -> str:
        """Compute the complete provider request identity."""
        return fingerprint(self.model_dump(mode="json"))


class ObservationProviderCharge(_Record):
    """Independent receipt covering the charge and observed source sequence."""

    event_id: _Id
    intent_sha256: _Digest
    checked_at: AwareDatetime
    transaction_id: _Id
    charged_usd: _Money
    observed_sequences: tuple[_Sequence, ...] = Field(max_length=10000)

    @model_validator(mode="after")
    def validate_sequences(self) -> ObservationProviderCharge:
        """Require an actual set of positive, ordered source positions."""
        if sorted(set(self.observed_sequences)) != list(self.observed_sequences):
            raise ValueError("observation_receipt_sequences_invalid")
        return self

    def signature_payload(self) -> bytes:
        """Return domain-separated canonical receipt bytes."""
        return _RECEIPT_DOMAIN + to_canonical_bytes(self.model_dump(mode="json"))


class SignedObservationCharge(_Record):
    """Provider signature and the precise charge/checkpoint it establishes."""

    charge: ObservationProviderCharge
    signature: Annotated[str, Field(pattern=r"^[a-f0-9]{128}$")]


@dataclass(frozen=True, slots=True)
class ObservationProvider:
    """Composition-selected provider dispatch and independent receipt reader."""

    account_id: str
    verification_key: bytes
    dispatch: Callable[[ObservationIntent], SignedObservationCharge]
    receipt_for: Callable[[ObservationIntent], SignedObservationCharge | None]
    dispatch_enabled: bool = True

    def __post_init__(self) -> None:
        if (
            not self.account_id.strip()
            or not callable(self.dispatch)
            or not callable(self.receipt_for)
        ):
            raise ValueError("observation_provider_not_configured")
        Ed25519PublicKey.from_public_bytes(self.verification_key)

    @property
    def profile_sha256(self) -> str:
        """Bind the chosen account and receipt verifier to the physical attempt."""
        return fingerprint({"account": self.account_id, "public_key": self.verification_key.hex()})

    @classmethod
    def read_only(cls, *, account_id: str, verification_key: bytes) -> ObservationProvider:
        """Reopen retained receipts on a process without a dispatch capability."""

        def unsupported(_intent: ObservationIntent) -> SignedObservationCharge:
            raise ObservationScopeError("observation_provider_read_only")

        return cls(account_id, verification_key, unsupported, unsupported, False)

    def verify(
        self, receipt: SignedObservationCharge, intent: ObservationIntent, *, now: datetime
    ) -> None:
        """Verify the signed receipt against the authorized operation and actual clock."""
        if (
            type(receipt) is not SignedObservationCharge
            or intent.provider_profile_sha256 != self.profile_sha256
            or receipt.charge.event_id != intent.event_id
            or receipt.charge.intent_sha256 != intent.digest
            or receipt.charge.charged_usd != intent.quoted_usd
            or not intent.due_at <= receipt.charge.checked_at <= now
            or any(n > intent.basis.requested_through for n in receipt.charge.observed_sequences)
        ):
            raise ValueError("observation_receipt_outside_selected_intent")
        try:
            key = Ed25519PublicKey.from_public_bytes(self.verification_key)
            key.verify(bytes.fromhex(receipt.signature), receipt.charge.signature_payload())
        except InvalidSignature as exc:
            raise ValueError("observation_provider_signature_invalid") from exc


class _Edition(_Record):
    profile_sha256: _Digest
    plan_id: _Id
    revision: Annotated[int, Field(strict=True, ge=1)]
    issued_at: AwareDatetime
    command: ObservationRevisionCommand
    basis: tuple[ObservationBasis, ...]
    predecessor: SelectedArtifactRef | None = None


class ObservationOperationRead(_Record):
    """Scheduled, canceled, indeterminate or exactly settled work at read time."""

    intent: ObservationIntent
    status: Literal["scheduled", "cancelled", "awaiting_receipt", "settled"]
    cancellation_reason: Literal["superseded_edition", "closed", "window_ended"] | None = None
    actually_charged_usd: _Money | None = None
    receipt_ref: SelectedArtifactRef | None = None


class ObservationProgress(_Record):
    """A paid receipt and continuity of source coverage remain separate facts."""

    source_id: _Id
    basis_ref: SelectedArtifactRef
    requested_through: _Sequence
    verified_through: Annotated[int, Field(strict=True, ge=0)]
    has_gap: bool
    latest_receipt_ref: SelectedArtifactRef | None = None


class ObservationAccounting(_Record):
    """Read back actual amounts and separated reserve from the native ledger."""

    ordinary_limit_usd: _Money
    spent_usd: _Money
    pending_usd: _Money
    protected_reserve_usd: _Money
    protected_available_usd: _Money
    ledger_revision: Annotated[int, Field(strict=True, ge=0)]


class ObservationCustodyReceipt(_Record):
    """Local accounting for an exact already-produced custody reaction."""

    profile_sha256: _Digest
    event_id: _Id
    plan_id: _Id
    obligation_ref: SelectedArtifactRef
    reaction_ref: SelectedArtifactRef
    cost_usd: _Money


class ObservationCustodyRead(_Record):
    """Read one covered reaction with the native allocation receipt."""

    receipt: ObservationCustodyReceipt
    receipt_ref: SelectedArtifactRef


class ObservationLifecycleRead(_Record):
    """Tenant and audience bounded readback of dated observation work."""

    plan_id: _Id
    tenant_id: _Id
    cell_id: _Id
    audience: _Id
    recipients: tuple[_Id, ...]
    as_of: AwareDatetime
    revision: int
    edition_ref: SelectedArtifactRef
    mode: _Mode
    status: Literal["snapshot", "watching", "budget_exhausted", "closed", "expired"]
    historical: bool
    issued_at: AwareDatetime
    snapshot_ref: SelectedArtifactRef
    basis: tuple[ObservationBasis, ...]
    start_at: AwareDatetime | None
    end_at: AwareDatetime | None
    cadence_seconds: int | None
    paid_future_operations: int
    paid_future_price_usd: _Money
    operations: tuple[ObservationOperationRead, ...]
    source_progress: tuple[ObservationProgress, ...]
    accounting: ObservationAccounting
    custody_obligation_refs: tuple[SelectedArtifactRef, ...]
    custody_reactions: tuple[ObservationCustodyRead, ...]
    authority_purpose: Literal["local_observation_accounting"] = "local_observation_accounting"


@dataclass(frozen=True, slots=True)
class _Operation:
    intent: ObservationIntent
    recheck_id: str | None
    cancellation: Literal["superseded_edition", "closed", "window_ended"] | None


def _selected(ref: object) -> SelectedArtifactRef:
    if isinstance(ref, BaseModel):
        ref = ref.model_dump(mode="python")
    return SelectedArtifactRef.model_validate(ref)


class ObservationLifecycleService:
    """Use the native budget ledger for a bounded local observation scheduler."""

    def __init__(
        self,
        *,
        schedule_path: Path,
        ledger_path: Path,
        store: FileSystemCAS | ReadOnlyFileSystemCAS,
        profile: ObservationProfile,
        provider: ObservationProvider,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """Install one authorised cell's schedule and budget owner."""
        if provider.dispatch_enabled and isinstance(store, ReadOnlyFileSystemCAS):
            raise ValueError("observation_dispatch_requires_writable_artifact_store")
        self._path = schedule_path
        if provider.dispatch_enabled:
            self._path.parent.mkdir(parents=True, exist_ok=True)
        elif not self._path.is_file() or not ledger_path.is_file():
            raise FileNotFoundError("observation_retained_owner_not_established")
        self._store = store
        self._profile = profile
        self._profile_digest = fingerprint(profile.model_dump(mode="json"))
        self._provider = provider
        self._clock = clock
        self._tenant = ArtifactTenantContextInfo(
            tenant_id=profile.tenant_id, cell_id=profile.cell_id
        )
        self._sources = {basis.source_id: basis for basis in profile.sources}
        ledger_id = fingerprint(
            {
                "tenant": profile.tenant_id,
                "cell": profile.cell_id,
                "provider": provider.profile_sha256,
                "purpose": "observation_accounting",
            }
        )
        self._ledger = FileBudgetLedger(ledger_path, ledger_id=ledger_id)
        self._limits = {
            _PAID_BUDGET: BudgetLimit(key=_PAID_BUDGET, max_usd=profile.paid_limit_usd),
            _CUSTODY_BUDGET: BudgetLimit(
                key=_CUSTODY_BUDGET, max_usd=profile.protected_reserve_usd
            ),
        }
        if provider.dispatch_enabled:
            self._ledger.load_or_bootstrap(BudgetState(limits=self._limits))
        self._budget()
        if provider.dispatch_enabled:
            with closing(sqlite3.connect(self._path, timeout=10)) as conn:
                conn.executescript("""
                CREATE TABLE IF NOT EXISTS profile (
                    singleton INTEGER PRIMARY KEY,
                    sha256 TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS editions (
                    plan_id TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    command_id TEXT NOT NULL,
                    ref TEXT NOT NULL,
                    PRIMARY KEY (plan_id, revision),
                    UNIQUE (plan_id, command_id)
                );
                CREATE TABLE IF NOT EXISTS operations (
                    event_id TEXT PRIMARY KEY,
                    plan_id TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    recheck_id TEXT,
                    intent TEXT NOT NULL,
                    cancellation TEXT,
                    UNIQUE (plan_id, recheck_id)
                );
                """)
        with self._connection(write=provider.dispatch_enabled) as conn:
            prior = conn.execute("SELECT sha256 FROM profile WHERE singleton=1").fetchone()
            pin = fingerprint({"profile": self._profile_digest, "ledger_id": ledger_id})
            if prior is None and provider.dispatch_enabled:
                conn.execute("INSERT INTO profile VALUES (1, ?)", (pin,))
            elif prior is None or prior[0] != pin:
                raise ObservationConflictError("observation_existing_profile_mismatch")

    @contextmanager
    def _connection(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        if write and not self._provider.dispatch_enabled:
            raise ObservationScopeError("observation_provider_read_only")
        location = self._path.resolve().as_uri() + ("" if write else "?mode=ro")
        with closing(sqlite3.connect(location, uri=True, timeout=10)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield conn

    def _now(self) -> datetime:
        selected = self._clock()
        if selected.utcoffset() is None:
            raise ObservationConflictError("observation_clock_must_be_aware")
        return selected.astimezone(UTC)

    def _authorize(self, scope: AccessScope, *, write: bool = False) -> None:
        allowed = self._profile.operators if write else self._profile.readers
        expected = self._profile.tenant_id, self._profile.cell_id
        if (
            (scope.tenant_id, scope.cell_id) != expected
            or scope.principal_type != "user"
            or scope.user_sub not in allowed
            or (write and not self._provider.dispatch_enabled)
        ):
            raise ObservationScopeError("observation_owner_scope_denied")

    def _budget(self) -> BudgetLedgerSnapshot:
        snapshot = self._ledger.snapshot()
        if snapshot.state.limits != self._limits:
            raise ObservationConflictError("observation_existing_allocation_mismatch")
        return snapshot

    def _verify_source(self, ref: SelectedArtifactRef) -> None:
        meta = self._store.get_manifest(ref)
        if meta.tenant_context != self._tenant:
            raise ObservationScopeError("observation_source_cell_mismatch")
        self._store.get_bytes(ref)

    def _put(
        self, payload: BaseModel, kind: str, refs: dict[str, SelectedArtifactRef]
    ) -> SelectedArtifactRef:
        if isinstance(self._store, ReadOnlyFileSystemCAS):
            raise ObservationScopeError("observation_store_read_only")
        return _selected(
            self._store.put_json(
                payload.model_dump(mode="json"),
                PutOptions(
                    kind=kind,
                    schema=SchemaInfo(name=kind, version="1.0"),
                    media_type="application/json",
                    producer=_ISSUER,
                    tenant_context=self._tenant,
                    inputs=[
                        input_ref_from_artifact_ref(ref, role=role) for role, ref in refs.items()
                    ],
                ),
                return_selected_profile=True,
            )
        )

    def _read_artifact[T: BaseModel](
        self, ref: SelectedArtifactRef, kind: str, model: type[T]
    ) -> T:
        manifest = self._store.get_manifest(ref)
        if (
            ref.kind != kind
            or manifest.artifact_schema != SchemaInfo(name=kind, version="1.0")
            or manifest.producer != _ISSUER
            or manifest.tenant_context != self._tenant
        ):
            raise ObservationConflictError("observation_artifact_origin_mismatch")
        return model.model_validate(read_core_json_artifact(self._store, ref).value)

    def _edition(
        self, conn: sqlite3.Connection, plan_id: str, revision: int | None = None
    ) -> tuple[_Edition, SelectedArtifactRef] | None:
        row = conn.execute(
            "SELECT revision, ref FROM editions WHERE plan_id=? AND (? IS NULL OR revision=?) "
            "ORDER BY revision DESC LIMIT 1",
            (plan_id, revision, revision),
        ).fetchone()
        if row is None:
            return None
        ref = SelectedArtifactRef.model_validate_json(row[1])
        edition = self._read_artifact(ref, _REVISION_KIND, _Edition)
        if (
            (edition.plan_id, edition.revision) != (plan_id, row[0])
            or edition.command.expected_revision != edition.revision - 1
            or edition.profile_sha256 != self._profile_digest
            or edition.command.snapshot_ref not in self._profile.snapshots
            or edition.basis != tuple(self._sources.get(id_) for id_ in edition.command.source_ids)
        ):
            raise ObservationConflictError("observation_edition_binding_mismatch")
        refs = self._edition_refs(edition)
        self._check_edges(ref, refs)
        self._verify_source(edition.command.snapshot_ref)
        for basis in edition.basis:
            self._verify_source(basis.basis_ref)
        return edition, ref

    def _check_edges(self, ref: SelectedArtifactRef, edges: dict[str, SelectedArtifactRef]) -> None:
        current = self._store.get_manifest(ref).inputs or []
        expected = [input_ref_from_artifact_ref(ref, role=role) for role, ref in edges.items()]
        if sorted(current, key=lambda item: item.role or "") != sorted(
            expected, key=lambda item: item.role or ""
        ):
            raise ObservationConflictError("observation_exact_input_edges_mismatch")

    @staticmethod
    def _edition_refs(edition: _Edition) -> dict[str, SelectedArtifactRef]:
        refs = {"snapshot": edition.command.snapshot_ref}
        refs.update({f"source:{row.source_id}": row.basis_ref for row in edition.basis})
        if edition.predecessor is not None:
            refs["previous_edition"] = edition.predecessor
        return refs

    def revise(
        self, scope: AccessScope, plan_id: str, command: ObservationRevisionCommand
    ) -> ObservationLifecycleRead:
        """Append one authorized mode edition and retire unstarted earlier jobs."""
        self._authorize(scope, write=True)
        now = self._now()
        if command.snapshot_ref not in self._profile.snapshots or any(
            key not in self._sources for key in command.source_ids
        ):
            raise ObservationScopeError("observation_inputs_not_admitted")
        with self._connection(write=True) as conn:
            prior = self._edition(conn, plan_id)
            duplicate = conn.execute(
                "SELECT revision FROM editions WHERE plan_id=? AND command_id=?",
                (plan_id, command.command_id),
            ).fetchone()
            if duplicate is not None:
                edition, _ref = self._require_edition(conn, plan_id, duplicate[0])
                if edition.command != command:
                    raise ObservationConflictError("observation_revision_key_conflict")
                historical = edition.revision if prior is None or prior[0] != edition else None
                return self._read(conn, plan_id, revision=historical, now=now)
            revision = prior[0].revision if prior is not None else 0
            if command.expected_revision != revision:
                raise ObservationConflictError("observation_expected_revision_mismatch")
            if prior is None and command.mode == "closed":
                raise ObservationConflictError("observation_plan_not_established")
            if command.mode == "watch" and (command.start_at is None or command.start_at < now):
                raise ObservationConflictError("observation_watch_cannot_start_in_the_past")
            self._verify_source(command.snapshot_ref)
            basis = tuple(self._sources[key] for key in command.source_ids)
            for row in basis:
                self._verify_source(row.basis_ref)
            new = _Edition(
                profile_sha256=self._profile_digest,
                plan_id=plan_id,
                revision=revision + 1,
                issued_at=now,
                command=command,
                basis=basis,
                predecessor=prior[1] if prior else None,
            )
            ref = self._put(new, _REVISION_KIND, self._edition_refs(new))
            conn.execute(
                "INSERT INTO editions VALUES (?, ?, ?, ?)",
                (plan_id, new.revision, command.command_id, ref.model_dump_json()),
            )
            self._cancel(
                conn,
                plan_id,
                self._budget(),
                reason="closed" if command.mode == "closed" else "superseded_edition",
            )
            if command.mode == "watch":
                self._schedule(conn, new, ref)
            return self._read(conn, plan_id, revision=None, now=now)

    def _require_edition(
        self, conn: sqlite3.Connection, plan_id: str, revision: int | None = None
    ) -> tuple[_Edition, SelectedArtifactRef]:
        selected = self._edition(conn, plan_id, revision)
        if selected is None:
            raise KeyError("observation_edition_unavailable")
        return selected

    def _revision_history(
        self, conn: sqlite3.Connection, head: _Edition, head_ref: SelectedArtifactRef
    ) -> dict[int, tuple[_Edition, SelectedArtifactRef]]:
        history = {
            revision: self._require_edition(conn, head.plan_id, revision)
            for revision in range(1, head.revision)
        }
        history[head.revision] = (head, head_ref)
        predecessor = None
        for edition, ref in history.values():
            if edition.predecessor != predecessor:
                raise ObservationConflictError("observation_predecessor_mismatch")
            predecessor = ref
        return history

    def _schedule(
        self, conn: sqlite3.Connection, edition: _Edition, ref: SelectedArtifactRef
    ) -> None:
        for due_at, basis in self._scheduled_checks(edition):
            self._insert_intent(conn, edition, ref, basis, due_at=due_at)

    @staticmethod
    def _scheduled_checks(edition: _Edition) -> Iterator[tuple[datetime, ObservationBasis]]:
        if edition.command.mode != "watch":
            return
        begin, end, cadence = (
            edition.command.start_at,
            edition.command.end_at,
            edition.command.cadence_seconds,
        )
        if begin is None or end is None or cadence is None:
            raise ObservationConflictError("observation_watch_requires_sources_and_window")
        while begin < end:
            for basis in edition.basis:
                yield begin, basis
            begin += timedelta(seconds=cadence)

    def _insert_intent(
        self,
        conn: sqlite3.Connection,
        edition: _Edition,
        ref: SelectedArtifactRef,
        basis: ObservationBasis,
        *,
        due_at: datetime,
        recheck_id: str | None = None,
    ) -> ObservationIntent:
        event_id = self._event_id(edition.plan_id, ref, basis, due_at, recheck_id)
        intent = ObservationIntent(
            event_id=event_id,
            tenant_id=self._profile.tenant_id,
            cell_id=self._profile.cell_id,
            audience=self._profile.audience,
            plan_id=edition.plan_id,
            revision=edition.revision,
            edition_ref=ref,
            mode="recheck" if recheck_id is not None else "scheduled",
            basis=basis,
            due_at=due_at,
            quoted_usd=self._profile.fixed_check_price_usd,
            provider_profile_sha256=self._provider.profile_sha256,
        )
        conn.execute(
            "INSERT INTO operations VALUES (?, ?, ?, ?, ?, NULL)",
            (
                intent.event_id,
                edition.plan_id,
                edition.revision,
                recheck_id,
                intent.model_dump_json(),
            ),
        )
        return intent

    def _event_id(
        self,
        plan_id: str,
        ref: SelectedArtifactRef,
        basis: ObservationBasis,
        due_at: datetime,
        recheck_id: str | None,
    ) -> str:
        digest = fingerprint(
            [
                self._profile.tenant_id,
                self._profile.cell_id,
                plan_id,
                ref.model_dump(mode="json"),
                basis.model_dump(mode="json"),
                due_at.astimezone(UTC).isoformat(),
                recheck_id,
            ]
        )
        return f"observation:{digest}"

    def _operations(self, conn: sqlite3.Connection, plan_id: str) -> tuple[_Operation, ...]:
        rows = conn.execute(
            "SELECT event_id, revision, intent, recheck_id, cancellation "
            "FROM operations WHERE plan_id=?",
            (plan_id,),
        )
        result = []
        for event_id, revision, value, recheck_id, cancellation in rows:
            intent = ObservationIntent.model_validate_json(value)
            if (intent.event_id, intent.plan_id, intent.revision) != (event_id, plan_id, revision):
                raise ObservationConflictError("observation_operation_binding_mismatch")
            result.append(_Operation(intent, recheck_id, cancellation))
        return tuple(
            sorted(result, key=lambda row: (row.intent.due_at, row.intent.basis.source_id))
        )

    def _verify_schedule(
        self,
        edition: _Edition,
        operations: tuple[_Operation, ...],
    ) -> None:
        expected = {(due_at, basis.source_id) for due_at, basis in self._scheduled_checks(edition)}
        actual = {
            (row.intent.due_at, row.intent.basis.source_id)
            for row in operations
            if row.intent.revision == edition.revision and row.intent.mode == "scheduled"
        }
        if actual != expected:
            raise ObservationConflictError("observation_schedule_denominator_mismatch")

    def _cancel(
        self,
        conn: sqlite3.Connection,
        plan_id: str,
        budget: BudgetLedgerSnapshot,
        *,
        reason: Literal["superseded_edition", "closed", "window_ended"],
    ) -> None:
        for row in self._operations(conn, plan_id):
            if row.cancellation is None and row.intent.event_id not in budget.compute_reservations:
                conn.execute(
                    "UPDATE operations SET cancellation=? WHERE event_id=?",
                    (reason, row.intent.event_id),
                )

    def recheck(
        self, scope: AccessScope, plan_id: str, command: ObservationRecheckCommand
    ) -> ObservationLifecycleRead:
        """Retain a new one-off intent before invoking an allowed provider."""
        self._authorize(scope, write=True)
        now = self._now()
        with self._connection(write=True) as conn:
            row = conn.execute(
                "SELECT intent FROM operations WHERE plan_id=? AND recheck_id=?",
                (plan_id, command.command_id),
            ).fetchone()
            if row is not None:
                intent = ObservationIntent.model_validate_json(row[0])
                if (intent.revision, intent.basis.source_id) != (
                    command.expected_revision,
                    command.source_id,
                ):
                    raise ObservationConflictError("observation_recheck_key_conflict")
            else:
                edition, ref = self._require_edition(conn, plan_id)
                if (
                    edition.revision != command.expected_revision
                    or edition.command.mode == "closed"
                ):
                    raise ObservationConflictError("observation_recheck_edition_not_current")
                selected = next(
                    (row for row in edition.basis if row.source_id == command.source_id), None
                )
                if selected is None:
                    raise ObservationScopeError("observation_recheck_source_not_admitted")
                intent = self._insert_intent(
                    conn, edition, ref, selected, due_at=now, recheck_id=command.command_id
                )
        return self._advance(scope, plan_id, selected_event=intent.event_id)

    def advance(self, scope: AccessScope, plan_id: str) -> ObservationLifecycleRead:
        """Run due admitted work or retrieve an uncertain effect's exact receipt."""
        return self._advance(scope, plan_id, selected_event=None)

    def _advance(
        self, scope: AccessScope, plan_id: str, *, selected_event: str | None
    ) -> ObservationLifecycleRead:
        self._authorize(scope, write=True)
        now = self._now()
        with self._connection(write=True) as conn:
            head, ref = self._require_edition(conn, plan_id)
            editions = self._revision_history(conn, head, ref)
            operations = self._operations(conn, plan_id)
            for selected, _ref in editions.values():
                self._verify_schedule(selected, operations)
            for row in operations:
                self._require_intent(conn, editions, row)
            ended = head.command.end_at is not None and head.command.end_at <= now
            if ended:
                self._cancel(conn, plan_id, self._budget(), reason="window_ended")
            budget = self._budget()
            for row in operations:
                intent = row.intent
                if row.cancellation is not None or (
                    selected_event is not None and selected_event != intent.event_id
                ):
                    continue
                record = budget.compute_reservations.get(intent.event_id)
                if record is not None and record.status == "settled":
                    continue
                if record is None and (
                    ended or intent.revision != head.revision or intent.due_at > now
                ):
                    continue
                self._admit_and_reconcile(intent)
            return self._read(conn, plan_id, revision=None, now=self._now())

    def _require_intent(
        self,
        conn: sqlite3.Connection,
        editions: dict[int, tuple[_Edition, SelectedArtifactRef]],
        row: _Operation,
    ) -> None:
        intent = row.intent
        if intent.revision not in editions:
            editions[intent.revision] = self._require_edition(conn, intent.plan_id, intent.revision)
        edition, ref = editions[intent.revision]
        if (
            intent.edition_ref != ref
            or intent.basis not in edition.basis
            or (intent.tenant_id, intent.cell_id, intent.audience)
            != (self._profile.tenant_id, self._profile.cell_id, self._profile.audience)
            or intent.provider_profile_sha256 != self._provider.profile_sha256
            or intent.quoted_usd != self._profile.fixed_check_price_usd
            or intent.event_id
            != self._event_id(intent.plan_id, ref, intent.basis, intent.due_at, row.recheck_id)
            or (intent.mode == "recheck") != (row.recheck_id is not None)
        ):
            raise ObservationConflictError("observation_intent_scope_mismatch")
        if intent.mode == "scheduled":
            begin, end, cadence = (
                edition.command.start_at,
                edition.command.end_at,
                edition.command.cadence_seconds,
            )
            if (
                begin is None
                or end is None
                or cadence is None
                or not begin <= intent.due_at < end
                or (intent.due_at - begin) % timedelta(seconds=cadence)
            ):
                raise ObservationConflictError("observation_operation_not_in_selected_window")
        elif edition.command.mode == "closed" or intent.due_at < edition.issued_at:
            raise ObservationConflictError("observation_recheck_outside_edition")

    def record_custody_reaction(
        self,
        scope: AccessScope,
        plan_id: str,
        *,
        obligation_ref: SelectedArtifactRef,
        reaction_ref: SelectedArtifactRef,
        cost_usd: Decimal,
    ) -> ObservationLifecycleRead:
        """Account once for a selected owner's already-produced custody reaction."""
        self._authorize(scope, write=True)
        if obligation_ref not in self._profile.custody_obligation_refs:
            raise ObservationScopeError("observation_custody_obligation_not_admitted")
        if type(cost_usd) is not Decimal or not cost_usd.is_finite() or cost_usd <= 0:
            raise ObservationConflictError("observation_custody_price_invalid")
        for ref in (obligation_ref, reaction_ref):
            self._verify_source(ref)
        with self._connection(write=True) as conn:
            self._require_edition(conn, plan_id)
            self._budget()
            event_id = self._custody_event(plan_id, obligation_ref, reaction_ref)
            receipt = ObservationCustodyReceipt(
                profile_sha256=self._profile_digest,
                event_id=event_id,
                plan_id=plan_id,
                obligation_ref=obligation_ref,
                reaction_ref=reaction_ref,
                cost_usd=cost_usd.normalize(),
            )
            digest = fingerprint(receipt.model_dump(mode="json"))
            try:
                self._ledger.reserve_compute_once(event_id, digest, _CUSTODY_BUDGET, cost_usd)
            except ValueError as exc:
                if str(exc) == "compute_budget_exhausted":
                    raise ObservationCustodyCapacityError(
                        "observation_custody_reserve_exhausted"
                    ) from exc
                raise
            ref = self._put(
                receipt, _CUSTODY_KIND, {"obligation": obligation_ref, "reaction": reaction_ref}
            )
            self._ledger.settle_compute(
                event_id,
                digest,
                digest,
                cost_usd,
                selected_receipt_ref=ref,
            )
            return self._read(conn, plan_id, revision=None, now=self._now())

    def _custody_event(
        self, plan_id: str, obligation: SelectedArtifactRef, reaction: SelectedArtifactRef
    ) -> str:
        subject = {
            "profile": self._profile_digest,
            "plan": plan_id,
            "obligation": obligation.model_dump(mode="json"),
            "reaction": reaction.model_dump(mode="json"),
        }
        return f"observation-custody:{fingerprint(subject)}"

    def _custody_receipts(
        self, budget: BudgetLedgerSnapshot, plan_id: str
    ) -> tuple[ObservationCustodyRead, ...]:
        result = []
        for row in budget.compute_reservations.values():
            if row.key != _CUSTODY_BUDGET or row.status != "settled":
                continue
            ref = row.selected_receipt_ref
            if ref is None:
                raise ObservationConflictError("observation_custody_receipt_missing")
            receipt = self._read_artifact(ref, _CUSTODY_KIND, ObservationCustodyReceipt)
            identity = self._custody_event(
                receipt.plan_id, receipt.obligation_ref, receipt.reaction_ref
            )
            if (
                receipt.profile_sha256 != self._profile_digest
                or row.event_id != receipt.event_id
                or row.event_id != identity
                or receipt.cost_usd != row.actual_amount
                or receipt.obligation_ref not in self._profile.custody_obligation_refs
                or fingerprint(receipt.model_dump(mode="json")) != row.settlement_digest
            ):
                raise ObservationConflictError("observation_custody_receipt_mismatch")
            self._check_edges(
                ref, {"obligation": receipt.obligation_ref, "reaction": receipt.reaction_ref}
            )
            if receipt.plan_id == plan_id:
                self._verify_source(receipt.reaction_ref)
                result.append(ObservationCustodyRead(receipt=receipt, receipt_ref=ref))
        return tuple(result)

    def _admit_and_reconcile(self, intent: ObservationIntent) -> None:
        try:
            reservation, first = self._ledger.reserve_compute_once(
                intent.event_id, intent.digest, _PAID_BUDGET, intent.quoted_usd
            )
        except ValueError as exc:
            if str(exc) in {"compute_budget_unresolved_reservation", "compute_budget_exhausted"}:
                return
            raise
        if reservation.status == "settled":
            return
        try:
            receipt = (
                self._provider.dispatch(intent) if first else self._provider.receipt_for(intent)
            )
            if receipt is None:
                self._ledger.mark_compute_unknown(intent.event_id, intent.digest)
                return
            self._provider.verify(receipt, intent, now=self._now())
        except (OSError, ValueError):
            self._ledger.mark_compute_unknown(intent.event_id, intent.digest)
            return
        edges = {"edition": intent.edition_ref, "selected_basis": intent.basis.basis_ref}
        ref = self._put(receipt, _OPERATION_KIND, edges)
        self._ledger.settle_compute(
            intent.event_id,
            intent.digest,
            fingerprint(receipt.model_dump(mode="json")),
            receipt.charge.charged_usd,
            selected_receipt_ref=ref,
        )

    def _settled_receipt(
        self, intent: ObservationIntent, budget: BudgetLedgerSnapshot, now: datetime
    ) -> SignedObservationCharge:
        record = budget.compute_reservations[intent.event_id]
        ref = record.selected_receipt_ref
        if (
            record.key != _PAID_BUDGET
            or record.request_digest != intent.digest
            or record.reserved_amount != intent.quoted_usd
            or ref is None
            or record.actual_amount is None
        ):
            raise ObservationConflictError("observation_settlement_binding_mismatch")
        receipt = self._read_artifact(ref, _OPERATION_KIND, SignedObservationCharge)
        self._check_edges(
            ref, {"edition": intent.edition_ref, "selected_basis": intent.basis.basis_ref}
        )
        self._provider.verify(receipt, intent, now=now)
        if (
            receipt.charge.charged_usd != record.actual_amount
            or fingerprint(receipt.model_dump(mode="json")) != record.settlement_digest
        ):
            raise ObservationConflictError("observation_settlement_receipt_changed")
        return receipt

    def read(
        self, scope: AccessScope, plan_id: str, revision: int | None = None
    ) -> ObservationLifecycleRead:
        """Reconstruct the exact authorized edition without dispatch or receipt fetch."""
        self._authorize(scope)
        with self._connection() as conn:
            return self._read(conn, plan_id, revision=revision, now=self._now())

    def _read(
        self, conn: sqlite3.Connection, plan_id: str, *, revision: int | None, now: datetime
    ) -> ObservationLifecycleRead:
        edition, ref = self._require_edition(conn, plan_id, revision)
        editions = self._revision_history(conn, edition, ref)
        budget = self._budget()
        state = budget.state
        mode = edition.command.mode
        spent = state.spent.get(_PAID_BUDGET, Decimal(0))
        pending = state.reserved.get(_PAID_BUDGET, Decimal(0))
        remaining = max(Decimal(0), self._profile.paid_limit_usd - spent - pending)
        report_rows: list[ObservationOperationRead] = []
        positions: dict[str, set[int]] = {}
        latest: dict[str, tuple[datetime, SelectedArtifactRef]] = {}
        operations = self._operations(conn, plan_id)
        for selected, _ref in editions.values():
            self._verify_schedule(selected, operations)
        for row in operations:
            intent = row.intent
            if revision is not None and intent.revision != edition.revision:
                continue
            self._require_intent(conn, editions, row)
            record = budget.compute_reservations.get(intent.event_id)
            if record is not None and (
                row.cancellation is not None
                or record.request_digest != intent.digest
                or record.key != _PAID_BUDGET
            ):
                raise ObservationConflictError("observation_active_reservation_conflict")
            if record is not None and record.status == "settled":
                receipt = self._settled_receipt(intent, budget, now)
                report_rows.append(
                    ObservationOperationRead(
                        intent=intent,
                        status="settled",
                        actually_charged_usd=record.actual_amount,
                        receipt_ref=record.selected_receipt_ref,
                    )
                )
                if intent.basis in edition.basis:
                    source = intent.basis.source_id
                    positions.setdefault(source, set()).update(receipt.charge.observed_sequences)
                    stamp = receipt.charge.checked_at
                    if record.selected_receipt_ref is None:
                        raise ObservationConflictError("observation_settlement_binding_mismatch")
                    if source not in latest or stamp >= latest[source][0]:
                        latest[source] = (stamp, record.selected_receipt_ref)
                continue
            report_rows.append(
                ObservationOperationRead(
                    intent=intent,
                    status="awaiting_receipt"
                    if record
                    else "cancelled"
                    if row.cancellation
                    else "scheduled",
                    cancellation_reason=row.cancellation,
                )
            )
        progress = []
        for basis in edition.basis:
            seen = positions.get(basis.source_id, set())
            through = next(
                (n - 1 for n in range(1, basis.requested_through + 1) if n not in seen),
                basis.requested_through,
            )
            progress.append(
                ObservationProgress(
                    **basis.model_dump(mode="python"),
                    verified_through=through,
                    has_gap=through < basis.requested_through,
                    latest_receipt_ref=latest[basis.source_id][1]
                    if basis.source_id in latest
                    else None,
                )
            )
        for obligation in self._profile.custody_obligation_refs:
            self._verify_source(obligation)
        ended = edition.command.end_at is not None and edition.command.end_at <= now
        status = (
            "closed"
            if mode == "closed"
            else "snapshot"
            if mode == "snapshot"
            else "expired"
            if ended
            else "budget_exhausted"
            if spent + self._profile.fixed_check_price_usd > self._profile.paid_limit_usd
            else "watching"
        )
        future = 0
        if revision is None and status == "watching" and not pending:
            future = min(
                int(remaining // self._profile.fixed_check_price_usd),
                sum(
                    row.intent.revision == edition.revision
                    and row.status == "scheduled"
                    and row.intent.mode == "scheduled"
                    and row.intent.due_at >= now
                    for row in report_rows
                ),
            )
        return ObservationLifecycleRead(
            plan_id=plan_id,
            tenant_id=self._profile.tenant_id,
            cell_id=self._profile.cell_id,
            audience=self._profile.audience,
            recipients=self._profile.readers,
            as_of=now,
            revision=edition.revision,
            edition_ref=ref,
            mode=mode,
            status=status,
            historical=revision is not None,
            issued_at=edition.issued_at,
            snapshot_ref=edition.command.snapshot_ref,
            basis=edition.basis,
            start_at=edition.command.start_at,
            end_at=edition.command.end_at,
            cadence_seconds=edition.command.cadence_seconds,
            paid_future_operations=future,
            paid_future_price_usd=future * self._profile.fixed_check_price_usd,
            operations=tuple(report_rows),
            source_progress=tuple(progress),
            accounting=ObservationAccounting(
                ordinary_limit_usd=self._profile.paid_limit_usd,
                spent_usd=spent,
                pending_usd=pending,
                protected_reserve_usd=self._profile.protected_reserve_usd,
                protected_available_usd=max(
                    Decimal(0), state.remaining(_CUSTODY_BUDGET) or Decimal(0)
                ),
                ledger_revision=budget.revision,
            ),
            custody_obligation_refs=self._profile.custody_obligation_refs,
            custody_reactions=self._custody_receipts(budget, plan_id),
        )
