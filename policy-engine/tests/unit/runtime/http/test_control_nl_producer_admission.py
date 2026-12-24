"""Exercise live NL producer ownership, bounded close, and actual begin receipts."""

from __future__ import annotations

import asyncio
import contextvars
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from polisyos.core.artifacts import ArtifactID
from polisyos.core.contracts import SelectedArtifactRef
from polisyos.core.llm import (
    LLMProducerIntent,
    LLMProducerOperationBinding,
    LLMSettlementOwnershipError,
    producer_operation_binding_digest,
)
from polisyos.fabric.connectors.resilience.circuit_breaker import CircuitBreaker
from polisyos.runtime.http.errors import RuntimeDependencyTimeoutError
from polisyos.runtime.http.resilience import BlockingDependencyGuard
from polisyos.runtime.http.services.control.job_nl_context import _ControlNLJobContext
from polisyos.runtime.http.services.control.job_nl_execution import ControlNLJobExecutionMixin
from polisyos.runtime.http.services.control.nl_pipeline import NaturalLanguagePipelineRefusalError
from polisyos.runtime.http.services.control.producer_basis import (
    _ControlJobProducerBasis,
    _ControlJobProducerIntent,
)
from polisyos.runtime.http.services.control_plane_store import ControlPlaneStore
from polisyos.runtime.quality.evaluation_modes import ExecutionIntentBand
from polisyos.scientist.orchestration.engine import (
    BudgetLedgerProducerRecord,
    BudgetLedgerProducerRunBinding,
)
from polisyos.scientist.orchestration.engine.budget import BudgetState
from polisyos.scientist.orchestration.engine.budget_ledger import (
    BudgetLedgerSettlementOutcomeUnknownError,
    FileBudgetLedger,
)
from polisyos.scientist.orchestration.engine.budget_middleware import BudgetMiddleware
from polisyos.scientist.orchestration.llm.factory import (
    GatewayLLMConfig,
    _gateway_cache_reuse_scope,
    create_traced_gateway_client,
)
from polisyos.scientist.orchestration.llm.prompt_cache import (
    CacheReuseDecision,
    CacheReusePrincipal,
    InMemoryPromptCache,
)


def _create_job(store: ControlPlaneStore, *, known: bool) -> Any:
    scope = {
        "schema_version": "polisyos.runtime.control_execution_scope.v1",
        "status": "established" if known else "not_established",
        "tenant_id": "tenant-a" if known else None,
        "cell_id": "cell-a" if known else None,
        "actor_subject": "actor-a" if known else None,
        "actor_authenticated": known,
        "actor_roles": ["analyst"] if known else [],
    }
    payload = {
        "job_id": "job-a",
        "run_id": "run-a",
        "job_kind": "natural_language_run",
        "pipeline_id": None,
        "payload_ref": "sha256:fixture-payload",
        "submitted_by": "actor-a" if known else None,
        "requested_execution_profile": None,
        "effective_execution_profile": "dev",
        "policy_flags": {"candidate": True},
        "capability_manifest_ref": None,
        "execution_scope": scope,
    }
    return store.create_job(
        job_id="job-a",
        kind="natural_language_run",
        run_id="run-a",
        pipeline_id=None,
        requested_execution_profile=None,
        effective_execution_profile="dev",
        policy_flags={"candidate": True},
        capability_manifest_ref=None,
        payload_ref="sha256:fixture-payload",
        submitted_by="actor-a" if known else None,
        creation_event_payload=payload,
    )


def _binding() -> BudgetLedgerProducerRunBinding:
    return BudgetLedgerProducerRunBinding(
        run_id="run-a",
        tenant_id="tenant-a",
        cell_id="cell-a",
        profile_id="dev",
        control_job_id="job-a",
    )


def _operation_binding() -> LLMProducerOperationBinding:
    def ref(index: int) -> SelectedArtifactRef:
        return SelectedArtifactRef(
            artifact_id=ArtifactID.from_sha256_hex(f"{index:064x}"),
            kind="test.producer_basis_operation_binding",
            media_type="application/json",
            manifest_profile_sha256=f"sha256:{index + 10:064x}",
        )

    return LLMProducerOperationBinding(
        operation_ref=ref(1),
        input_refs=(ref(2),),
        input_sha256=f"sha256:{'a' * 64}",
        result_schema_ref=ref(3),
        consumer_ref=ref(4),
        permission_ref=ref(5),
        profile_id="producer-basis-test-profile",
        profile_fingerprint=f"sha256:{'b' * 64}",
        endpoint_fingerprint=f"sha256:{'c' * 64}",
        operation_id="producer-basis-test-operation",
        spend_identity="nl-run:run-a",
    )


def test_control_job_producer_basis_does_not_lift_unbound_receipt_into_bound_intent() -> None:
    binding = _binding()
    producer_binding = _operation_binding()
    receipt = BudgetLedgerProducerRecord(
        event_id="producer-basis-event",
        request_digest="1" * 64,
        key=f"nl-run:{binding.run_id}",
        model="m",
        provider="p",
        run_binding=binding,
        control_job_attempt=1,
        revision=1,
    )
    legacy_intent = LLMProducerIntent(
        receipt.event_id,
        receipt.request_digest,
        receipt.key,
        receipt.model,
        receipt.provider,
    )
    assert _ControlJobProducerIntent(intent=legacy_intent, begin_receipt=receipt).begin_receipt == (
        receipt
    )

    bound_intent = LLMProducerIntent(
        receipt.event_id,
        receipt.request_digest,
        receipt.key,
        receipt.model,
        receipt.provider,
        producer_binding,
    )
    with pytest.raises(ValueError, match="producer_basis_actual_operation_binding_mismatch"):
        _ControlJobProducerIntent(intent=bound_intent, begin_receipt=receipt)

    bound_receipt = BudgetLedgerProducerRecord(
        event_id=receipt.event_id,
        request_digest=receipt.request_digest,
        key=receipt.key,
        model=receipt.model,
        provider=receipt.provider,
        run_binding=receipt.run_binding,
        control_job_attempt=receipt.control_job_attempt,
        operation_binding=producer_binding.model_dump(mode="json"),
        binding_digest=producer_operation_binding_digest(producer_binding),
        revision=receipt.revision,
    )
    assert _ControlJobProducerIntent(
        intent=bound_intent, begin_receipt=bound_receipt
    ).begin_receipt == (bound_receipt)


def test_legacy_unknown_scope_refuses_llm_work_with_a_scoped_resubmission_path(
    tmp_path: Path,
) -> None:
    store = ControlPlaneStore(backend="sqlite", sqlite_path=tmp_path / "unknown.sqlite3")
    _create_job(store, known=False)
    leased = store.lease_next_job(worker_id="worker-a", lease_seconds=30)
    assert leased is not None
    service = ControlNLJobExecutionMixin()
    service._control_store = store
    with store.job_execution_fence(job_id="job-a", worker_id="worker-a", attempt=leased.attempt):
        admission = store.current_execution_job_admission()
        assert admission.scope.status == "not_established"
        context = _ControlNLJobContext(
            job=admission.job,
            admission=admission,
            execution_scope=admission.scope,
            payload={"request": "candidate only"},
            capability_manifest_ref="",
            execution_intent_binding={},
            intent_band=ExecutionIntentBand.CANDIDATE_ONLY,
            evaluation_safety=None,
            execution_intent="candidate_only",
            execution_intent_limitation=None,
            model_name="simulated-qwen",
            compiler_context={},
            trusted_source_context={},
            profile_id=None,
        )
        # Candidate state remains unknown. It is not promoted to an invented
        # tenant owner solely to acquire the protected physical-work capability.
        service._persist_current_nl_owner_projection(context)
        with pytest.raises(NaturalLanguagePipelineRefusalError) as caught:
            service._compile_control_nl_job(context)
        assert caught.value.code == "nl_producer_ownership_not_established"
        assert "authenticated scoped route" in str(caught.value)
        assert "execution_owner_binding" not in store.get_job("job-a").progress


@pytest.mark.parametrize("exit_kind", ["normal", "error", "cancel"])
@pytest.mark.parametrize("stall_at", ["authorizer", "ledger_begin"])
def test_running_dependency_timeout_closes_without_holding_the_job_transaction(
    monkeypatch: Any,
    tmp_path: Path,
    exit_kind: str,
    stall_at: str,
) -> None:
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    store = ControlPlaneStore(backend="sqlite", sqlite_path=tmp_path / "job.sqlite3")
    _create_job(store, known=True)
    leased = store.lease_next_job(worker_id="worker-a", lease_seconds=30)
    assert leased is not None
    ledger = FileBudgetLedger(tmp_path / "ledger.json")
    middleware = BudgetMiddleware(BudgetState(), ledger=ledger)
    entered, release, returned = threading.Event(), threading.Event(), threading.Event()
    closure: list[bool] = []

    class StalledOwner:
        def authorize_reuse(self, request: Any) -> CacheReuseDecision:
            if stall_at == "authorizer":
                entered.set()
            try:
                if stall_at == "authorizer":
                    assert release.wait(3)
                return CacheReuseDecision(
                    issuer="component-fixture",
                    epoch="epoch-a",
                    actor_id=request.actor_id,
                    tenant=request.tenant,
                    scope=request.scope,
                    purpose=request.purpose,
                    model=request.model,
                    parameters_digest=request.parameters_digest,
                    evidence=request.evidence,
                )
            finally:
                if stall_at == "authorizer":
                    returned.set()

    if stall_at == "ledger_begin":
        original_begin = ledger.begin_producer_event

        def paused_ledger_begin(*args: Any, **kwargs: Any) -> Any:
            # Middleware's actual monetary mutex is already held here. The
            # run/attempt have been captured before durable dependency I/O.
            entered.set()
            try:
                assert release.wait(3)
                return original_begin(*args, **kwargs)
            finally:
                returned.set()

        monkeypatch.setattr(ledger, "begin_producer_event", paused_ledger_begin)

    import hashlib

    content = b"immutable local fixture"
    context = {
        "tenant": "tenant-a",
        "scope": "tenant-a/cell-a",
        "purpose": "test",
        "snapshot": {
            "ref": "sha256:" + hashlib.sha256(content).hexdigest(),
            "version": "profile-a",
            "immutable": True,
            "content": content,
            "content_hash": "sha256:" + hashlib.sha256(content).hexdigest(),
        },
    }
    guard = BlockingDependencyGuard(
        dependency_name="control_plane_store",
        timeout_seconds=0.1,
        breaker=CircuitBreaker("c05-timeout"),
        executor_max_workers=2,
    )
    try:
        with (
            ThreadPoolExecutor(max_workers=2) as requests,
            store.job_execution_fence(job_id="job-a", worker_id="worker-a", attempt=leased.attempt),
        ):
            admission = store.current_execution_job_admission()
            try:
                with (
                    middleware.producer_run_binding_scope(_binding(), control_job_attempt=1),
                    _gateway_cache_reuse_scope(
                        authorizer=StalledOwner(),
                        principal=CacheReusePrincipal("actor-a", "tenant-a", "tenant-a/cell-a"),
                        context=context,
                        cache=InMemoryPromptCache(),
                        run_id="run-a",
                        settlement_store=middleware,
                        reuse_guard=guard.run,
                        validate_admission=lambda: guard.run(
                            store.verify_llm_producer_admission, expected=admission
                        ),
                        on_close=closure.append,
                    ),
                ):
                    client = create_traced_gateway_client(
                        model_name="simulated-qwen",
                        config=GatewayLLMConfig(
                            base_url="http://fixture.invalid", api_key="fixture"
                        ),
                    )
                    assert client is not None
                    copied = contextvars.copy_context()
                    producing = requests.submit(
                        copied.run,
                        lambda: asyncio.run(client.generate(user="same", temperature=0)),
                    )
                    assert entered.wait(3)
                    # This real concurrent write would block behind the
                    # former SQL transaction surrounding the callback.
                    updating = requests.submit(
                        store.update_progress_state,
                        job_id="job-a",
                        state="running",
                        progress={"phase": "concurrent"},
                        expected_lease_owner="worker-a",
                        expected_attempt=leased.attempt,
                    )
                    updating.result(timeout=1)
                    with pytest.raises(RuntimeDependencyTimeoutError):
                        producing.result(timeout=2)
                    if exit_kind == "error":
                        raise RuntimeError("scope exit")
                    if exit_kind == "cancel":
                        raise asyncio.CancelledError()
            except (RuntimeError, asyncio.CancelledError):
                assert exit_kind != "normal"
            # Actual timed-out callback is still blocked; all closes returned.
            assert not returned.is_set()
            assert closure == [False]
            assert store.current_execution_job_record().progress["phase"] == "concurrent"
            with pytest.raises(LLMSettlementOwnershipError, match="scope_closed"):
                asyncio.run(client.generate(user="same", temperature=0))
            assert not client.unwrap().calls
            # The fixture stalls before acquiring the file's own lock.
            assert not FileBudgetLedger(tmp_path / "ledger.json").snapshot().producer_settlements
    finally:
        release.set()
        assert returned.wait(3)
        guard.close()
    snapshot = FileBudgetLedger(tmp_path / "ledger.json").snapshot()
    if stall_at == "ledger_begin":
        rows = tuple(snapshot.producer_settlements.values())
        assert len(rows) == 1 and rows[0].status == "pending"
        assert rows[0].run_binding == _binding() and rows[0].control_job_attempt == 1
    else:
        assert not snapshot.producer_settlements
    assert not client.unwrap().calls


@pytest.mark.asyncio
async def test_actual_begin_receipt_with_lost_attempt_is_refused_before_dispatch(
    monkeypatch: Any,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    store = ControlPlaneStore(backend="sqlite", sqlite_path=tmp_path / "job.sqlite3")
    _create_job(store, known=True)
    leased = store.lease_next_job(worker_id="worker-a", lease_seconds=30)
    assert leased is not None
    ledger_path = tmp_path / "actual-begin.json"
    middleware = BudgetMiddleware(BudgetState(), ledger=FileBudgetLedger(ledger_path))
    actual_begin = middleware.begin_producer_event_safe

    def lose_attempt(*args: Any, **kwargs: Any) -> Any:
        token = middleware._producer_attempt_scope.set(None)
        # Remove the upstream spend-admission guard to keep the independent
        # producer-basis negative control exercised with an actual bad receipt.
        admission_token = middleware._scoped_producer_begin.set(None)
        try:
            return actual_begin(*args, **kwargs)
        finally:
            middleware._scoped_producer_begin.reset(admission_token)
            middleware._producer_attempt_scope.reset(token)

    monkeypatch.setattr(middleware, "begin_producer_event_safe", lose_attempt)
    persisted: list[Any] = []
    basis = _ControlJobProducerBasis(
        run_binding=_binding(),
        attempt=1,
        persist=persisted.append,
        readback=lambda intent: middleware.resolve_producer_event_safe(
            intent.event_id, expected_binding_digest=intent.binding_digest
        ),
    )
    with store.job_execution_fence(job_id="job-a", worker_id="worker-a", attempt=leased.attempt):
        admission = store.current_execution_job_admission()
        with (
            middleware.producer_run_binding_scope(_binding(), control_job_attempt=1),
            _gateway_cache_reuse_scope(
                authorizer=None,
                principal=None,
                context=None,
                cache=None,
                run_id="run-a",
                settlement_store=middleware,
                reuse_guard=lambda operation: operation(),
                validate_admission=lambda: store.verify_llm_producer_admission(expected=admission),
                intent_observer=basis.observe,
                on_close=basis.close_admission,
            ),
        ):
            client = create_traced_gateway_client(
                model_name="simulated-qwen",
                config=GatewayLLMConfig(
                    base_url="http://fixture.invalid", api_key="fixture", cache_maxsize=0
                ),
            )
            assert client is not None
            with pytest.raises(ValueError, match="producer_basis_actual_begin_not_established"):
                await client.generate(user="same", temperature=0)
            assert store.verify_llm_producer_admission(expected=admission).attempt == 1
            assert not client.unwrap().calls
    rows = FileBudgetLedger(ledger_path).list_producer_events_for_run(_binding())
    assert len(rows) == 1 and rows[0].status == "pending"
    assert rows[0].run_binding == _binding() and rows[0].control_job_attempt is None
    assert not persisted and basis.closed_snapshot() == (False, ())


@pytest.mark.asyncio
async def test_scoped_spend_admission_refuses_a_lost_attempt_before_any_write_or_dispatch(
    monkeypatch: Any, tmp_path: Path
) -> None:
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    store = ControlPlaneStore(backend="sqlite", sqlite_path=tmp_path / "job.sqlite3")
    _create_job(store, known=True)
    leased = store.lease_next_job(worker_id="worker-a", lease_seconds=30)
    assert leased is not None
    ledger_path = tmp_path / "lost-attempt.json"
    middleware = BudgetMiddleware(BudgetState(), ledger=FileBudgetLedger(ledger_path))
    actual_begin = middleware.begin_producer_event_safe

    def lose_attempt(*args: Any, **kwargs: Any) -> Any:
        token = middleware._producer_attempt_scope.set(None)
        try:
            return actual_begin(*args, **kwargs)
        finally:
            middleware._producer_attempt_scope.reset(token)

    monkeypatch.setattr(middleware, "begin_producer_event_safe", lose_attempt)
    with store.job_execution_fence(job_id="job-a", worker_id="worker-a", attempt=leased.attempt):
        admission = store.current_execution_job_admission()
        with (
            middleware.producer_run_binding_scope(_binding(), control_job_attempt=1),
            _gateway_cache_reuse_scope(
                authorizer=None,
                principal=None,
                context=None,
                cache=None,
                run_id="run-a",
                settlement_store=middleware,
                reuse_guard=lambda operation: operation(),
                validate_admission=lambda: store.verify_llm_producer_admission(expected=admission),
            ),
        ):
            client = create_traced_gateway_client(
                model_name="simulated-qwen",
                config=GatewayLLMConfig(
                    base_url="http://fixture.invalid", api_key="fixture", cache_maxsize=0
                ),
            )
            assert client is not None
            with pytest.raises(LLMSettlementOwnershipError, match="scope_closed"):
                await client.generate(user="same", temperature=0)
            assert not client.unwrap().calls
    assert not FileBudgetLedger(ledger_path).snapshot().producer_settlements


@pytest.mark.asyncio
async def test_reopened_nl_attempt_refuses_unresolved_provider_begin_before_dispatch(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """A restarted worker cannot dispatch while a prior provider begin is unresolved."""
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    ledger_path = tmp_path / "unresolved-attempt.json"
    owner = _binding()
    first_worker = BudgetMiddleware(BudgetState(), ledger=FileBudgetLedger(ledger_path))
    request_digest = "a" * 64
    with first_worker.producer_run_binding_scope(owner, control_job_attempt=1):
        token = first_worker._scoped_producer_begin.set("physical")
        try:
            prior = first_worker.begin_producer_event_safe(
                "prior-attempt-begin",
                request_digest,
                key=f"nl-run:{owner.run_id}",
                model="simulated-qwen",
                provider="fixture",
            )
        finally:
            first_worker._scoped_producer_begin.reset(token)
    assert prior.status == "pending"
    assert prior.control_job_attempt == 1

    # A new middleware instance models process restart: it has no local proof that
    # the prior pending begin is still the active attempt. The next physical begin
    # must therefore stop before the traced client reaches its provider transport.
    restarted_worker = BudgetMiddleware(BudgetState(), ledger=FileBudgetLedger(ledger_path))
    with (
        restarted_worker.producer_run_binding_scope(owner, control_job_attempt=2),
        _gateway_cache_reuse_scope(
            authorizer=None,
            principal=None,
            context=None,
            cache=None,
            run_id=owner.run_id,
            settlement_store=restarted_worker,
            reuse_guard=lambda operation: operation(),
            validate_admission=lambda: None,
        ),
    ):
        client = create_traced_gateway_client(
            model_name="simulated-qwen",
            config=GatewayLLMConfig(
                base_url="http://fixture.invalid", api_key="fixture", cache_maxsize=0
            ),
        )
        assert client is not None
        with pytest.raises(BudgetLedgerSettlementOutcomeUnknownError):
            await client.generate(user="same admitted request", temperature=0)
        assert not client.unwrap().calls

    records = restarted_worker.list_producer_events_for_run_safe(owner)
    assert [record.event_id for record in records] == ["prior-attempt-begin"]
    assert records[0].status in {"pending", "unknown"}
