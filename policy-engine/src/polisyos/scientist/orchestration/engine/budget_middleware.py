"""Thread-safe budget enforcement middleware for the workflow engine.

Wraps :class:`BudgetState` with locking and provides pre-execution
budget checks, threshold alerts, and reservation lifecycle.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from polisyos.core.llm import LLMSettlementOwnershipError
from polisyos.core.llm.cache_settlement import CacheSettlementSession
from polisyos.scientist.orchestration.engine.budget import BudgetExhaustedError, BudgetState
from polisyos.scientist.orchestration.engine.budget_ledger import (
    BudgetLedger,
    BudgetLedgerInvocationProfile,
    BudgetLedgerInvocationReservation,
    BudgetLedgerPhysicalAttemptAuthorizer,
    BudgetLedgerPhysicalAttemptPolicy,
    BudgetLedgerProducerRecord,
    BudgetLedgerProducerRunBinding,
    BudgetLedgerReentryBudgetScope,
    BudgetLedgerReentryBudgetWindow,
    BudgetLedgerSettlementOutcomeUnknownError,
    BudgetLedgerSnapshot,
    BudgetLedgerSpendReceipt,
    FileBudgetLedger,
)
from polisyos.scientist.orchestration.engine.physical_attempt_store import (
    IndexedPhysicalAttemptStore,
)

__all__ = ["BudgetMiddleware"]

_CANONICAL_FILE_LEDGER_SNAPSHOT = FileBudgetLedger.snapshot


@dataclass(frozen=True, eq=False)
class _ProducerAttemptScope:
    """One live call scope with identity independent of its attribution values."""

    run_binding: BudgetLedgerProducerRunBinding
    control_job_attempt: int | None
    pre_admission_attempt_id: str | None


class BudgetMiddleware:
    """Thread-safe budget enforcement layer for workflow executors."""

    def __init__(
        self,
        budget_state: BudgetState,
        *,
        ledger: BudgetLedger | None = None,
        continuation_owner_identity: tuple[str, str, str] | None = None,
        continuation_resource_identity: tuple[int, int, str, int, int] | None = None,
        continuation_snapshot_anchor: tuple[int, str] | None = None,
        invocation_settlement_profile: Literal["single_owner_local_v1"] | None = None,
        indexed_physical_attempt_store: IndexedPhysicalAttemptStore | None = None,
    ) -> None:
        if invocation_settlement_profile not in (None, "single_owner_local_v1"):
            raise ValueError("budget_invocation_settlement_profile_invalid")
        if invocation_settlement_profile is not None and type(ledger) is not FileBudgetLedger:
            raise ValueError("budget_ledger_engine_owner_not_supported")
        if (
            invocation_settlement_profile is not None
            and continuation_owner_identity is not None
            and (continuation_resource_identity is None or continuation_snapshot_anchor is None)
        ):
            raise ValueError("budget_ledger_continuation_binding_incomplete")
        self._ledger = ledger
        if (
            indexed_physical_attempt_store is not None
            and type(indexed_physical_attempt_store) is not IndexedPhysicalAttemptStore
        ):
            raise TypeError("indexed_physical_attempt_store_untyped")
        if indexed_physical_attempt_store is not None and type(ledger) is not FileBudgetLedger:
            raise ValueError("indexed_physical_attempt_store_requires_file_ledger")
        if (
            indexed_physical_attempt_store is not None
            and indexed_physical_attempt_store.path
            != IndexedPhysicalAttemptStore.path_for_ledger(ledger._path)
        ):
            raise ValueError("indexed_physical_attempt_store_path_mismatch")
        self._indexed_physical_attempt_store = indexed_physical_attempt_store
        self._invocation_settlement_profile = invocation_settlement_profile
        if continuation_owner_identity is None and (
            continuation_resource_identity is not None or continuation_snapshot_anchor is not None
        ):
            raise ValueError("budget_ledger_continuation_binding_incomplete")
        self._strict_continuation = continuation_resource_identity is not None
        if continuation_owner_identity is not None:
            if ledger is None:
                raise RuntimeError("budget continuation requires a configured ledger")
            if self._strict_continuation or continuation_snapshot_anchor is not None:
                self._budget = ledger.load_existing(
                    continuation_owner_identity,
                    expected_resource_identity=continuation_resource_identity,
                    expected_snapshot_anchor=continuation_snapshot_anchor,
                )
            else:
                self._budget = ledger.load_existing(continuation_owner_identity)
        else:
            self._budget = (
                ledger.load_or_bootstrap(budget_state) if ledger is not None else budget_state
            )
        self._lock = threading.Lock()
        # Registry lifetime cannot wait behind monetary dependency I/O.
        self._producer_binding_lock = threading.Lock()
        self._alerted: set[tuple[str, int]] = set()
        self._active_producer_scopes_by_run: dict[str, set[_ProducerAttemptScope]] = {}
        self._producer_attempt_scope: ContextVar[_ProducerAttemptScope | None] = ContextVar(
            f"budget_producer_attempt_scope_{id(self)}", default=None
        )
        self._scoped_producer_begin: ContextVar[Literal["physical", "reuse"] | None] = ContextVar(
            f"budget_scoped_producer_begin_{id(self)}", default=None
        )
        # Only an actual durable begin issued by this owner is live. Handles
        # survive a waiter cancellation until the shielded producer settles.
        self._live_producer_lock = threading.Lock()
        self._live_producer_attempts: dict[str, BudgetLedgerProducerRecord] = {}

    @property
    def budget_state(self) -> BudgetState:
        if self._ledger is not None:
            with self._lock:
                self._budget = self._ledger.load()
        return self._budget

    @property
    def invocation_settlement_profile(self) -> Literal["single_owner_local_v1"] | None:
        """Return the explicitly selected local invocation-settlement profile."""
        return self._invocation_settlement_profile

    @property
    def settlement_owner_identity(self) -> tuple[str, str, str]:
        """Expose persisted ledger/contract identity without synthetic memory ownership."""
        with self._lock:
            if self._ledger is None:
                raise RuntimeError("durable budget settlement requires a configured ledger")
            return self._ledger.settlement_owner_identity

    def require_file_ledger_for_compute(
        self, run_binding: BudgetLedgerProducerRunBinding
    ) -> FileBudgetLedger:
        """Return the existing durable ledger for this live compute producer."""
        self.require_live_producer_run_binding(run_binding)
        ledger = self._ledger
        if type(ledger) is not FileBudgetLedger:
            raise TypeError("methodjob_compute_requires_file_budget_ledger")
        return ledger

    def supports_durable_physical_scopes(self) -> bool:
        """Report whether the selected file owner is currently readable and bound.

        This is a readiness observation, not a permit; admission repeats its
        checks while holding the ledger's process-shared lock.
        """
        with self._lock:
            if type(self._ledger) is not FileBudgetLedger:
                return False
            try:
                self._ledger.continuation_binding()
                store = self._indexed_physical_store_if_present()
                if store is not None:
                    store.verify_ready()
            except (OSError, RuntimeError, TypeError, ValueError):
                return False
            return True

    @property
    def indexed_physical_attempt_store(self) -> IndexedPhysicalAttemptStore | None:
        """Return the explicitly configured or discovered REST sidecar store."""
        with self._lock:
            return self._indexed_physical_store_if_present()

    def _indexed_physical_store_if_present(self) -> IndexedPhysicalAttemptStore | None:
        """Find a prior opt-in sidecar so a scope cannot silently switch backends."""
        if self._indexed_physical_attempt_store is not None:
            return self._indexed_physical_attempt_store
        if type(self._ledger) is not FileBudgetLedger:
            return None
        sidecar = IndexedPhysicalAttemptStore.path_for_ledger(self._ledger._path)
        anchor = IndexedPhysicalAttemptStore.anchor_path_for_ledger(self._ledger._path)
        if not sidecar.exists():
            if anchor.exists():
                raise ValueError("physical_attempt_store_missing_after_selection")
            return None
        self._indexed_physical_attempt_store = IndexedPhysicalAttemptStore(sidecar, create=False)
        return self._indexed_physical_attempt_store

    def open_physical_scope(
        self, policy: BudgetLedgerPhysicalAttemptPolicy
    ) -> BudgetLedgerPhysicalAttemptPolicy:
        """Select a durable immutable scope without consuming an attempt.

        Args:
            policy: The owner's exact scope, deadline, cap and binding.

        Returns:
            The policy durably selected for the scope.
        """
        with self._lock:
            if type(self._ledger) is not FileBudgetLedger:
                raise RuntimeError("physical_scope_durable_ledger_required")
            with IndexedPhysicalAttemptStore.owner_lock(self._ledger._path):
                store = self._indexed_physical_store_if_present()
                if store is not None and store.get_physical_scope(policy.scope_id) is not None:
                    raise ValueError("physical_attempt_scope_backend_conflict")
                return self._ledger.open_physical_scope(policy)

    def get_physical_scope(self, scope_id: str) -> BudgetLedgerPhysicalAttemptPolicy | None:
        """Read a selected physical scope from the durable ledger.

        Args:
            scope_id: Stable logical-operation scope identity.

        Returns:
            Its existing policy, or None if no scope has been selected.
        """
        with self._lock:
            if type(self._ledger) is not FileBudgetLedger:
                raise RuntimeError("physical_scope_durable_ledger_required")
            with IndexedPhysicalAttemptStore.owner_lock(self._ledger._path):
                store = self._indexed_physical_store_if_present()
                if store is not None and store.get_physical_scope(scope_id) is not None:
                    raise ValueError("physical_attempt_scope_backend_conflict")
                return self._ledger.get_physical_scope(scope_id)

    def open_indexed_physical_scope(
        self, policy: BudgetLedgerPhysicalAttemptPolicy
    ) -> BudgetLedgerPhysicalAttemptPolicy:
        """Select an immutable scope in the dedicated SQLite attempt store."""
        with self._lock:
            if type(self._ledger) is not FileBudgetLedger:
                raise RuntimeError("physical_scope_durable_ledger_required")
            with IndexedPhysicalAttemptStore.owner_lock(self._ledger._path):
                store = self._indexed_physical_store_if_present()
                if store is None:
                    raise RuntimeError("indexed_physical_attempt_store_required")
                if self._ledger.get_physical_scope(policy.scope_id) is not None:
                    raise ValueError("physical_attempt_scope_backend_conflict")
                return store.open_physical_scope(policy)

    def get_indexed_physical_scope(self, scope_id: str) -> BudgetLedgerPhysicalAttemptPolicy | None:
        """Read a policy only when its immutable backend is the SQLite sidecar."""
        with self._lock:
            if type(self._ledger) is not FileBudgetLedger:
                raise RuntimeError("physical_scope_durable_ledger_required")
            with IndexedPhysicalAttemptStore.owner_lock(self._ledger._path):
                store = self._indexed_physical_store_if_present()
                if store is None:
                    raise RuntimeError("indexed_physical_attempt_store_required")
                if self._ledger.get_physical_scope(scope_id) is not None:
                    raise ValueError("physical_attempt_scope_backend_conflict")
                return store.get_physical_scope(scope_id)

    def physical_attempt_authorizer(
        self, policy: BudgetLedgerPhysicalAttemptPolicy
    ) -> BudgetLedgerPhysicalAttemptAuthorizer:
        """Return the durable data-request admission callback for one scope.

        Args:
            policy: The selected scope and immutable attempt rules.

        Returns:
            A callback that atomically reserves before each physical request.
        """
        with self._lock:
            if type(self._ledger) is not FileBudgetLedger:
                raise RuntimeError("physical_scope_durable_ledger_required")
            return self._ledger.physical_attempt_authorizer(policy)

    def physical_health_attempt_authorizer(
        self, policy: BudgetLedgerPhysicalAttemptPolicy
    ) -> BudgetLedgerPhysicalAttemptAuthorizer:
        """Return the durable health-request admission callback for one scope.

        Args:
            policy: The selected scope and immutable attempt rules.

        Returns:
            A callback that atomically reserves before each health request.
        """
        with self._lock:
            if type(self._ledger) is not FileBudgetLedger:
                raise RuntimeError("physical_scope_durable_ledger_required")
            return self._ledger.physical_health_attempt_authorizer(policy)

    def indexed_physical_attempt_authorizer(
        self, policy: BudgetLedgerPhysicalAttemptPolicy
    ) -> BudgetLedgerPhysicalAttemptAuthorizer:
        """Bind a SQLite data-scope admission callback with the ledger contract."""
        return self._indexed_physical_attempt_authorizer(policy, purpose="data")

    def indexed_physical_health_attempt_authorizer(
        self, policy: BudgetLedgerPhysicalAttemptPolicy
    ) -> BudgetLedgerPhysicalAttemptAuthorizer:
        """Bind a SQLite health-scope callback sharing the data attempt ceiling."""
        return self._indexed_physical_attempt_authorizer(policy, purpose="health")

    def _indexed_physical_attempt_authorizer(
        self,
        policy: BudgetLedgerPhysicalAttemptPolicy,
        *,
        purpose: Literal["data", "health"],
    ) -> BudgetLedgerPhysicalAttemptAuthorizer:
        if type(policy) is not BudgetLedgerPhysicalAttemptPolicy:
            raise TypeError("physical_attempt_policy_untyped")
        with self._lock:
            if type(self._ledger) is not FileBudgetLedger:
                raise RuntimeError("physical_scope_durable_ledger_required")
            with IndexedPhysicalAttemptStore.owner_lock(self._ledger._path):
                store = self._indexed_physical_store_if_present()
                if store is None:
                    raise RuntimeError("indexed_physical_attempt_store_required")
                if store.get_physical_scope(policy.scope_id) != policy:
                    raise ValueError("physical_attempt_scope_conflict")
                if self._ledger.get_physical_scope(policy.scope_id) is not None:
                    raise ValueError("physical_attempt_scope_backend_conflict")

        async def authorize(
            attempt_id: str,
            request_digest: str,
            retryable: bool,
            logical_request_id: str,
            operation_binding_digest: str | None = None,
        ) -> None:
            import asyncio

            _, created = await asyncio.to_thread(
                store.reserve_physical_attempt_once,
                attempt_id,
                request_digest,
                policy=policy,
                logical_request_id=logical_request_id,
                retryable=retryable,
                purpose=purpose if policy.scope_binding_sha256 is not None else None,
                operation_binding_digest=operation_binding_digest,
            )
            if not created:
                raise ValueError("physical_attempt_already_admitted")

        return authorize

    def continuation_binding(
        self,
    ) -> tuple[tuple[str, str, str], tuple[int, int, str, int, int], tuple[int, str]]:
        """Obtain the locked owner/resource/snapshot binding for a local continuation."""
        with self._lock:
            if self._ledger is None:
                raise RuntimeError("budget continuation requires a configured ledger")
            return self._ledger.continuation_binding()

    def _bind_live_producer_resource(
        self,
    ) -> tuple[tuple[str, str, str], tuple[int, int, str, int, int]]:
        """Keep producer reads and admissions on the same concrete ledger lock."""
        with self._lock:
            if type(self._ledger) is not FileBudgetLedger:
                raise ValueError("budget_ledger_producer_owner_not_supported")
            return self._ledger._bind_live_producer_resource()

    def _continuation_state(
        self,
    ) -> tuple[
        tuple[str, str, str], tuple[int, int, str, int, int], tuple[int, str], BudgetLedgerSnapshot
    ]:
        """Obtain a single confirmed detached snapshot and its exact local binding."""
        with self._lock:
            if type(self._ledger) is not FileBudgetLedger:
                raise ValueError("budget_ledger_engine_owner_not_supported")
            return self._ledger._continuation_state()

    def _arm_engine_guard(
        self,
        owner: tuple[str, str, str],
        resource: tuple[int, int, str, int, int],
        anchor: tuple[int, str],
    ) -> None:
        """Bind the actual engine owner to its protected local continuation point."""
        with self._lock:
            if (
                type(self._ledger) is not FileBudgetLedger
                or self._invocation_settlement_profile != "single_owner_local_v1"
            ):
                raise ValueError("budget_ledger_engine_owner_not_supported")
            self._budget = self._ledger.load_existing(
                owner, expected_resource_identity=resource, expected_snapshot_anchor=anchor
            )
            self._strict_continuation = True

    def _issue_engine_settlement_writer(
        self,
    ) -> Callable[[str, Decimal, str, str | None], BudgetLedgerSpendReceipt]:
        """Give the engine a narrow event writer, never the raw ledger."""
        with self._lock:
            if type(self._ledger) is not FileBudgetLedger or not self._strict_continuation:
                raise ValueError("budget_ledger_engine_owner_not_supported")
            ledger = self._ledger
            write = ledger._issue_engine_settlement_writer()

        def settle(
            event_id: str, amount: Decimal, payload_digest: str, provider: str | None
        ) -> BudgetLedgerSpendReceipt:
            with self._lock:
                receipt = write(event_id, amount, payload_digest, provider)
                try:
                    self._budget = ledger.load()
                except (OSError, ValueError, BudgetLedgerSettlementOutcomeUnknownError) as exc:
                    raise BudgetLedgerSettlementOutcomeUnknownError(
                        event_id, payload_digest
                    ) from exc
                return receipt

        return settle

    def _read_engine_spent(self) -> Decimal:
        """Read only the confirmed current run spend for an issued engine view."""
        with self._lock:
            if type(self._ledger) is not FileBudgetLedger or not self._strict_continuation:
                raise ValueError("budget_ledger_engine_owner_not_supported")
            self._budget = self._ledger.load()
            return self._budget.spent.get("run", Decimal(0))

    def pre_check(self, alias: str, budget_key: str = "run") -> None:
        """Raise :class:`BudgetExhaustedError` if budget is exhausted."""
        with self._lock:
            if self._ledger is not None and self._strict_continuation:
                self._budget, remaining = self._ledger.load_for_admission(budget_key)
            elif self._ledger is not None:
                self._budget = self._ledger.load()
                remaining = self._budget.remaining(budget_key)
            else:
                remaining = self._budget.remaining(budget_key)
            if remaining is not None and remaining <= Decimal(0):
                raise BudgetExhaustedError(
                    f"Budget '{budget_key}' exhausted before node '{alias}'",
                )

    def check_thresholds(self, budget_key: str = "run") -> list[int]:
        """Return newly crossed thresholds (80, 90). Deduplicates alerts."""
        with self._lock:
            if self._ledger is not None:
                self._budget = self._ledger.load()
            alerts = self._budget.threshold_alerts(budget_key)
            new_alerts = [level for level in alerts if (budget_key, level) not in self._alerted]
            for level in new_alerts:
                self._alerted.add((budget_key, level))
            return new_alerts

    def record_spend_safe(
        self,
        key: str,
        amount: Decimal,
        *,
        provider: str | None = None,
    ) -> None:
        """Thread-safe spend recording."""
        with self._lock:
            if self._ledger is None:
                self._budget.record_spend(key, amount, provider=provider)
            else:
                self._budget = self._ledger.record_spend(
                    key,
                    amount,
                    provider=provider,
                ).state

    def reserve_safe(self, key: str, amount: Decimal) -> bool:
        """Thread-safe reservation."""
        with self._lock:
            if self._ledger is None:
                return self._budget.reserve(key, amount)
            result = self._ledger.reserve(key, amount)
            self._budget = result.state
            return bool(result.reserved)

    def release_safe(self, key: str, amount: Decimal) -> Decimal:
        """Thread-safe release. Returns the actual released amount."""
        with self._lock:
            if self._ledger is None:
                return self._budget.release(key, amount)
            result = self._ledger.release(key, amount)
            self._budget = result.state
            return result.applied_amount

    def commit_safe(
        self,
        key: str,
        amount: Decimal,
        *,
        provider: str | None = None,
    ) -> Decimal:
        """Thread-safe commit (reservation -> spend). Returns committed amount."""
        with self._lock:
            if self._ledger is None:
                return self._budget.commit_reservation(key, amount, provider=provider)
            result = self._ledger.commit_reservation(key, amount, provider=provider)
            self._budget = result.state
            return result.applied_amount

    def settle_spend_safe(
        self,
        event_id: str,
        key: str,
        amount: Decimal,
        *,
        payload_digest: str,
        provider: str | None = None,
    ) -> BudgetLedgerSpendReceipt:
        """Persist one producer charge exactly once through a configured ledger.

        An in-memory BudgetState cannot issue a durable acknowledgment. If
        delivery/readback fails, the same event remains resolvable; callers
        must retain unknown settlement instead of declaring zero cost.
        """
        with self._lock:
            if self._ledger is None:
                raise RuntimeError("durable budget settlement requires a configured ledger")
            receipt = self._ledger.settle_spend(
                event_id, key, amount, payload_digest=payload_digest, provider=provider
            )
            try:
                self._budget = self._ledger.load()
            except (OSError, BudgetLedgerSettlementOutcomeUnknownError) as exc:
                raise BudgetLedgerSettlementOutcomeUnknownError(event_id, payload_digest) from exc
            return receipt

    def resolve_spend_safe(self, event_id: str) -> BudgetLedgerSpendReceipt | None:
        """Resolve a ledger receipt without manufacturing an acknowledgment from memory."""
        with self._lock:
            if self._ledger is None:
                raise RuntimeError("durable budget settlement requires a configured ledger")
            receipt = self._ledger.resolve_spend(event_id)
            try:
                self._budget = self._ledger.load()
            except (OSError, BudgetLedgerSettlementOutcomeUnknownError) as exc:
                digest = receipt.payload_digest if receipt is not None else "readback"
                raise BudgetLedgerSettlementOutcomeUnknownError(event_id, digest) from exc
            return receipt

    @contextmanager
    def _scoped_producer_admission(
        self,
        *,
        required: bool = False,
        reuse_session: CacheSettlementSession | None = None,
        reuse_response: object | None = None,
        reuse_event_id: str | None = None,
        reuse_request_digest: str | None = None,
    ) -> Iterator[None]:
        """Admit attributed physical work or an exact verified reuse receipt."""
        scope = self._producer_attempt_scope.get()
        attributed = scope is not None and (
            scope.control_job_attempt is not None or scope.pre_admission_attempt_id is not None
        )
        if reuse_response is not None:
            attestation = getattr(reuse_response, "_polisyos_reuse_provenance", None)
            proof = (
                reuse_session.verify_reuse_attestation(attestation, reuse_response)
                if type(reuse_session) is CacheSettlementSession and attestation is not None
                else None
            )
            if (
                proof is None
                or proof.reuse_event_id != reuse_event_id
                or proof.request_digest != reuse_request_digest
            ):
                raise LLMSettlementOwnershipError("producer_reuse_proof_not_established")
        mode = "reuse" if reuse_response is not None else "physical"
        token = self._scoped_producer_begin.set(mode if required or attributed else None)
        try:
            yield
        finally:
            self._scoped_producer_begin.reset(token)

    def _finish_scoped_producer_attempt(self, event_id: str, intent: object) -> None:
        """Retire only the exact handle issued for a producer that has finished."""
        with self._live_producer_lock:
            if self._live_producer_attempts.get(event_id) is intent:
                del self._live_producer_attempts[event_id]

    def _is_live_producer_attempt(self, record: BudgetLedgerProducerRecord) -> bool:
        """Read actual current liveness without waiting on monetary I/O."""
        with self._live_producer_lock:
            return self._live_producer_attempts.get(record.event_id) == record

    def begin_producer_event_safe(
        self,
        event_id: str,
        request_digest: str,
        *,
        key: str,
        model: str,
        provider: str,
        operation_binding: dict[str, object] | None = None,
        binding_digest: str | None = None,
    ) -> BudgetLedgerProducerRecord:
        """Durably retain provider intent before dispatching external work."""
        with self._lock:
            if self._ledger is None:
                raise RuntimeError("durable producer settlement requires a configured ledger")
            run_binding = self._active_run_binding_for_key(key)
            scope = self._live_producer_attempt_scope(run_binding)
            control_job_attempt = scope.control_job_attempt if scope is not None else None
            pre_admission_attempt_id = scope.pre_admission_attempt_id if scope is not None else None
            mode = self._scoped_producer_begin.get()
            if mode is not None:
                if scope is None:
                    raise LLMSettlementOwnershipError("producer_job_scope_closed")
                if control_job_attempt is None and pre_admission_attempt_id is None:
                    raise ValueError("producer_spend_attempt_not_established")
                if type(self._ledger) is not FileBudgetLedger:
                    raise ValueError("producer_spend_admission_backend_not_supported")

                def issue() -> BudgetLedgerProducerRecord:
                    assert self._ledger is not None
                    record = self._ledger.begin_producer_event(
                        event_id,
                        request_digest,
                        key,
                        model,
                        provider,
                        run_binding=run_binding,
                        control_job_attempt=control_job_attempt,
                        pre_admission_attempt_id=pre_admission_attempt_id,
                        operation_binding=operation_binding,
                        binding_digest=binding_digest,
                    )
                    return record

                if mode == "physical":
                    with self._ledger._guarded_producer_begin(self._is_live_producer_attempt):
                        record = issue()
                else:
                    # The live Core session just proved this exact response is
                    # a cache reuse; it writes a receipt but cannot dispatch.
                    record = issue()
                with self._live_producer_lock:
                    if record.status != "pending" or event_id in self._live_producer_attempts:
                        raise ValueError("producer_spend_intent_already_issued")
                    self._live_producer_attempts[event_id] = record
                return record
            return self._ledger.begin_producer_event(
                event_id,
                request_digest,
                key,
                model,
                provider,
                run_binding=run_binding,
                control_job_attempt=control_job_attempt,
                pre_admission_attempt_id=pre_admission_attempt_id,
                operation_binding=operation_binding,
                binding_digest=binding_digest,
            )

    def settle_producer_event_safe(
        self,
        event_id: str,
        request_digest: str,
        payload_digest: str,
        *,
        key: str,
        model: str,
        provider: str,
        amount: Decimal | None,
        cost_origin: Literal["reported", "estimated", "reuse", "unknown"],
        origin_event_id: str | None = None,
        cache_reuse_session: CacheSettlementSession | None = None,
        cache_reuse_response: object | None = None,
        operation_binding: dict[str, object] | None = None,
        binding_digest: str | None = None,
    ) -> BudgetLedgerProducerRecord:
        """Persist the final status and charge together; missing amount stays unknown."""
        with self._lock:
            if self._ledger is None:
                raise RuntimeError("durable producer settlement requires a configured ledger")
            active_binding = self._active_run_binding_for_key(key)
            existing = self._ledger.resolve_producer_event(event_id)
            if existing is None:
                run_binding = active_binding
            else:
                if existing.key != key:
                    raise ValueError("producer event budget key conflicts with existing intent")
                if active_binding is not None and active_binding != existing.run_binding:
                    raise ValueError("producer event run binding conflicts with existing intent")
                # The durable begin is the owner issuance boundary. A shielded
                # provider/cache task may settle after its run scope has exited,
                # so retain that exact binding rather than recomputing it from
                # ambient context or silently dropping it.
                run_binding = existing.run_binding
            if existing is None:
                control_job_attempt, pre_admission_attempt_id = self._attempt_attribution_for(
                    active_binding
                )
            else:
                # The durable begin fixes attribution, including an explicit unknown.
                # A later lease scope must not relabel a delayed settlement.
                control_job_attempt = existing.control_job_attempt
                pre_admission_attempt_id = existing.pre_admission_attempt_id
            record = self._ledger.settle_producer_event(
                event_id,
                request_digest,
                payload_digest,
                key,
                model,
                provider,
                amount,
                cost_origin,
                origin_event_id,
                run_binding=run_binding,
                control_job_attempt=control_job_attempt,
                pre_admission_attempt_id=pre_admission_attempt_id,
                cache_reuse_session=cache_reuse_session,
                cache_reuse_response=cache_reuse_response,
                operation_binding=operation_binding,
                binding_digest=binding_digest,
            )
            try:
                self._budget = self._ledger.load()
            except (OSError, BudgetLedgerSettlementOutcomeUnknownError) as exc:
                raise BudgetLedgerSettlementOutcomeUnknownError(event_id, payload_digest) from exc
            return record

    def resolve_producer_event_safe(
        self, event_id: str, *, expected_binding_digest: str | None = None
    ) -> BudgetLedgerProducerRecord | None:
        """Read producer outcome and check its exact operation binding when requested."""
        with self._lock:
            if self._ledger is None:
                raise RuntimeError("durable producer settlement requires a configured ledger")
            record = self._ledger.resolve_producer_event(event_id)
            if (
                record is not None
                and expected_binding_digest is not None
                and record.binding_digest != expected_binding_digest
            ):
                raise LLMSettlementOwnershipError("producer_event_operation_binding_conflict")
            try:
                self._budget = self._ledger.load()
            except (OSError, BudgetLedgerSettlementOutcomeUnknownError) as exc:
                digest = (
                    (record.payload_digest or record.request_digest)
                    if record is not None
                    else "readback"
                )
                raise BudgetLedgerSettlementOutcomeUnknownError(event_id, digest) from exc
            return record

    @contextmanager
    def producer_run_binding_scope(
        self,
        run_binding: BudgetLedgerProducerRunBinding,
        *,
        control_job_attempt: int | None = None,
        pre_admission_attempt_id: str | None = None,
    ) -> Iterator[None]:
        """Bind producer writes to one server-issued owner and call-local attempt."""
        if type(run_binding) is not BudgetLedgerProducerRunBinding:
            raise TypeError("producer_run_binding_must_be_typed")
        if control_job_attempt is not None and (
            type(control_job_attempt) is not int or control_job_attempt < 1
        ):
            raise ValueError("producer_control_job_attempt_must_be_positive_integer")
        if pre_admission_attempt_id is not None and (
            not isinstance(pre_admission_attempt_id, str)
            or not re.fullmatch(r"[a-f0-9]{32}", pre_admission_attempt_id)
        ):
            raise ValueError("producer_pre_admission_attempt_id_invalid")
        if control_job_attempt is not None and pre_admission_attempt_id is not None:
            raise ValueError("producer_attempt_attribution_is_ambiguous")
        prior_scope = self._producer_attempt_scope.get()
        with self._producer_binding_lock:
            scopes = self._active_producer_scopes_by_run.get(run_binding.run_id)
            if scopes is None:
                scopes = set()
                self._active_producer_scopes_by_run[run_binding.run_id] = scopes
            elif next(iter(scopes)).run_binding != run_binding:
                raise ValueError("producer_run_binding_conflict")
            if (
                prior_scope is not None
                and prior_scope in scopes
                and control_job_attempt is None
                and pre_admission_attempt_id is None
            ):
                control_job_attempt = prior_scope.control_job_attempt
                pre_admission_attempt_id = prior_scope.pre_admission_attempt_id
            scope = _ProducerAttemptScope(
                run_binding=run_binding,
                control_job_attempt=control_job_attempt,
                pre_admission_attempt_id=pre_admission_attempt_id,
            )
            scopes.add(scope)
        scope_token = self._producer_attempt_scope.set(scope)
        try:
            yield
        finally:
            with self._producer_binding_lock:
                scopes.remove(scope)
                if not scopes:
                    del self._active_producer_scopes_by_run[run_binding.run_id]
            self._producer_attempt_scope.reset(scope_token)

    def require_live_producer_run_binding(
        self, run_binding: BudgetLedgerProducerRunBinding
    ) -> None:
        """Require the current call's exact producer scope to still be active."""
        if type(run_binding) is not BudgetLedgerProducerRunBinding:
            raise TypeError("producer_run_binding_must_be_typed")
        if self._live_producer_attempt_scope(run_binding) is None:
            raise ValueError("producer_run_binding_not_live")

    def current_control_job_attempt_for(
        self, run_binding: BudgetLedgerProducerRunBinding
    ) -> int | None:
        """Read the exact live Control attempt, if this producer scope has one.

        A pre-admission scope is deliberately not converted into a Control job
        attempt. A missing attempt remains unknown to downstream accounting.
        """
        if type(run_binding) is not BudgetLedgerProducerRunBinding:
            raise TypeError("producer_run_binding_must_be_typed")
        scope = self._live_producer_attempt_scope(run_binding)
        if scope is None:
            raise ValueError("producer_run_binding_not_live")
        if scope.pre_admission_attempt_id is not None:
            return None
        return scope.control_job_attempt

    @contextmanager
    def _hold_live_producer_run_binding(
        self, run_binding: BudgetLedgerProducerRunBinding
    ) -> Iterator[None]:
        """Serialize a prepared ownership commit against the exact scope's exit."""
        if type(run_binding) is not BudgetLedgerProducerRunBinding:
            raise TypeError("producer_run_binding_must_be_typed")
        with self._producer_binding_lock:
            if self._current_producer_attempt_scope_locked(run_binding) is None:
                raise ValueError("producer_run_binding_not_live")
            yield

    def list_producer_events_for_run_safe(
        self,
        run_binding: BudgetLedgerProducerRunBinding,
    ) -> tuple[BudgetLedgerProducerRecord, ...]:
        """Read pending and settled events only for one exact persisted run owner."""
        if type(run_binding) is not BudgetLedgerProducerRunBinding:
            raise TypeError("producer_run_binding_must_be_typed")
        with self._lock:
            if self._ledger is None:
                raise RuntimeError("durable budget settlement requires a configured ledger")
            records = self._ledger.list_producer_events_for_run(run_binding)
            self._budget = self._ledger.load()
            return records

    def snapshot_safe(self) -> BudgetLedgerSnapshot:
        """Read one detached canonical snapshot for cross-event reconciliation.

        Selection and reuse-origin validation must read the same source revision.
        The returned view is not an authorization token or a new ledger writer.
        """
        with self._lock:
            if self._ledger is None:
                raise RuntimeError("durable budget settlement requires a configured ledger")
            ledger = self._ledger
            returns_fresh_file_snapshot = (
                type(ledger) is FileBudgetLedger
                and "snapshot" not in vars(ledger)
                and type(ledger).snapshot is _CANONICAL_FILE_LEDGER_SNAPSHOT
            )
            snapshot = ledger.snapshot()
            if type(snapshot) is not BudgetLedgerSnapshot:
                raise TypeError("budget_ledger_snapshot_must_be_typed")
            self._budget = snapshot.state.model_copy(deep=True)
            if returns_fresh_file_snapshot:
                return snapshot
            return snapshot.model_copy(deep=True)

    def configure_invocation_profile_safe(
        self, profile: BudgetLedgerInvocationProfile
    ) -> BudgetLedgerInvocationProfile:
        """Persist the actual owner's finite non-USD invocation allocation."""
        with self._lock:
            if self._ledger is None:
                raise RuntimeError("invocation quota requires a configured ledger")
            return self._ledger.configure_invocation_profile(profile)

    def select_unconfigured_invocations_safe(self, binding: BudgetLedgerProducerRunBinding) -> None:
        """Bind this run to no unit guarantee only if no allocation was selected."""
        with self._lock:
            if self._ledger is None:
                raise RuntimeError("invocation quota requires a configured ledger")
            self._ledger.select_unconfigured_invocations(binding)

    def open_reentry_budget_window_safe(
        self,
        scope: BudgetLedgerReentryBudgetScope,
        *,
        fresh_limit_usd: Decimal,
        global_limit_usd: Decimal,
    ) -> BudgetLedgerReentryBudgetWindow:
        """Issue the action's one durable USD starting point before source work."""
        with self._lock:
            if type(self._ledger) is not FileBudgetLedger:
                raise RuntimeError("reentry budget requires the durable file ledger owner")
            return self._ledger.open_reentry_budget_window(
                scope, fresh_limit_usd=fresh_limit_usd, global_limit_usd=global_limit_usd
            )

    def resolve_reentry_budget_window_safe(
        self, scope: BudgetLedgerReentryBudgetScope
    ) -> BudgetLedgerReentryBudgetWindow | None:
        """Reopen an existing action window without taking a new baseline."""
        with self._lock:
            if type(self._ledger) is not FileBudgetLedger:
                raise RuntimeError("reentry budget requires the durable file ledger owner")
            return self._ledger.resolve_reentry_budget_window(scope)

    def reserve_invocation_safe(
        self,
        operation_id: str,
        request_digest: str,
        *,
        profile: BudgetLedgerInvocationProfile,
        purpose: Literal["standard", "diagnostic", "counterevidence"],
    ) -> tuple[BudgetLedgerInvocationReservation, bool]:
        """Reserve one physical invocation through the existing ledger owner."""
        with self._lock:
            if self._ledger is None:
                raise RuntimeError("invocation quota requires a configured ledger")
            return self._ledger.reserve_invocation(
                operation_id, request_digest, profile=profile, purpose=purpose
            )

    def finish_invocation_safe(
        self,
        operation_id: str,
        request_digest: str,
        *,
        profile: BudgetLedgerInvocationProfile,
        outcome: Literal["completed", "failed", "unknown"],
    ) -> BudgetLedgerInvocationReservation:
        """Retain the actual outcome without releasing a consumed unit."""
        with self._lock:
            if self._ledger is None:
                raise RuntimeError("invocation quota requires a configured ledger")
            return self._ledger.finish_invocation(
                operation_id, request_digest, profile=profile, outcome=outcome
            )

    def resolve_invocation_safe(
        self, operation_id: str, *, profile: BudgetLedgerInvocationProfile
    ) -> BudgetLedgerInvocationReservation | None:
        """Read the exact durable physical-operation record."""
        with self._lock:
            if self._ledger is None:
                raise RuntimeError("invocation quota requires a configured ledger")
            return self._ledger.resolve_invocation(operation_id, profile=profile)

    def _active_run_binding_for_key(
        self,
        key: str,
    ) -> BudgetLedgerProducerRunBinding | None:
        prefix = "nl-run:"
        if not key.startswith(prefix):
            return None
        with self._producer_binding_lock:
            scopes = self._active_producer_scopes_by_run.get(key.removeprefix(prefix))
            return next(iter(scopes)).run_binding if scopes is not None else None

    def _live_producer_attempt_scope(
        self, run_binding: BudgetLedgerProducerRunBinding | None
    ) -> _ProducerAttemptScope | None:
        if run_binding is None:
            return None
        with self._producer_binding_lock:
            return self._current_producer_attempt_scope_locked(run_binding)

    def _current_producer_attempt_scope_locked(
        self, run_binding: BudgetLedgerProducerRunBinding
    ) -> _ProducerAttemptScope | None:
        scope = self._producer_attempt_scope.get()
        if scope is None or scope.run_binding != run_binding:
            return None
        scopes = self._active_producer_scopes_by_run.get(run_binding.run_id)
        return scope if scopes is not None and scope in scopes else None

    def _attempt_attribution_for(
        self,
        run_binding: BudgetLedgerProducerRunBinding | None,
    ) -> tuple[int | None, str | None]:
        """Return attribution only when the current producer scope is live."""
        scope = self._live_producer_attempt_scope(run_binding)
        if scope is None:
            return None, None
        return scope.control_job_attempt, scope.pre_admission_attempt_id
