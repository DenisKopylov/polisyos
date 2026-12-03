"""Semantic tests for budgeted, source-bound local MethodJob execution."""

from __future__ import annotations

from contextlib import ExitStack
from decimal import Decimal
from pathlib import Path
from typing import Any, ClassVar

import pytest

from polisyos.core.artifacts import (
    ArtifactRef,
    ArtifactWriteOptions,
    ProducerInfo,
    SchemaInfo,
    input_ref_from_artifact_ref,
)
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.canon import CanonSpec, fingerprint
from polisyos.core.contracts.owned_attempt_anchor import SelectedArtifactRef
from polisyos.foundry.methods import (
    ComplexityClass,
    ComputeBackend,
    FidelityLevel,
    MethodMetadata,
    MethodRegistry,
    MethodSignature,
    SlotSpec,
    SlotType,
    Unit,
)
from polisyos.scientist.compute.job_spec import JobKey, JobResult, JobSpec
from polisyos.scientist.methods.autotune.paid_methodjob import (
    MethodJobComputeReceipt,
    PaidMethodJobExecutor,
    PaidMethodJobUnresolvedError,
    persist_local_methodjob_tariff,
)
from polisyos.scientist.orchestration.engine.budget import BudgetLimit, BudgetState
from polisyos.scientist.orchestration.engine.budget_ledger import (
    BudgetLedgerComputeReservation,
    BudgetLedgerProducerRunBinding,
    BudgetLedgerSnapshot,
    FileBudgetLedger,
)
from polisyos.scientist.orchestration.engine.budget_middleware import BudgetMiddleware


class _PaidScoreMethod:
    signature: ClassVar[MethodSignature] = MethodSignature(
        name="paid_score",
        namespace="tests.scientist",
        version="1.0.0",
        input_slots=frozenset(
            {SlotSpec("value", SlotType.SCALAR, Unit("dimensionless", "1"))}
        ),
        output_slots=frozenset(
            {SlotSpec("score", SlotType.SCALAR, Unit("dimensionless", "1"))}
        ),
        parameters=(),
        fidelity=FidelityLevel.LOW,
        complexity=ComplexityClass.O_1,
        backend=ComputeBackend.NUMPY,
        supports_jit=False,
        supports_vmap=False,
        supports_grad=False,
    )
    metadata: ClassVar[MethodMetadata] = MethodMetadata(
        description="Small deterministic paid MethodJob fixture"
    )

    @staticmethod
    def pure_step(state: Any, params: dict[str, Any]) -> dict[str, float]:
        del params
        return {"score": float(state["value"])}


def _selected(ref: Any) -> SelectedArtifactRef:
    return SelectedArtifactRef.model_validate(ref.model_dump(mode="python"), strict=True)


def _fixture(tmp_path: Path):
    MethodRegistry.get_instance().register(_PaidScoreMethod, override=True)
    cas_root = tmp_path / "cas"
    store = FileSystemCAS(cas_root)
    candidate_ref = _selected(
        store.put_json(
            {"value": 0.25},
            ArtifactWriteOptions(
                kind="test.paid_methodjob.candidate",
                media_type="application/json",
                schema=SchemaInfo(name="tests.PaidMethodJobCandidate", version="1.0"),
                producer=ProducerInfo(component="tests.paid_methodjob", version="1.0"),
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
    )
    suite_ref = _selected(
        store.put_json(
            {"suite_id": "paid-methodjob"},
            ArtifactWriteOptions(
                kind="test.paid_methodjob.suite",
                media_type="application/json",
                schema=SchemaInfo(name="tests.PaidMethodJobSuite", version="1.0"),
                producer=ProducerInfo(component="tests.paid_methodjob", version="1.0"),
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
    )
    spec = JobSpec(
        job_kind="method",
        method_fqn=_PaidScoreMethod.signature.fqn,
        method_version=_PaidScoreMethod.signature.version,
        method_params={},
        input_refs={"candidate": candidate_ref, "benchmark_suite": suite_ref},
        seed=11,
    )
    method_state = {"value": 0.25}
    request_basis = {
        "schema_version": "1",
        "job_spec": spec.model_dump(mode="json", exclude_none=True),
        "candidate_ref": candidate_ref.model_dump(mode="json"),
        "suite_ref": suite_ref.model_dump(mode="json"),
        "method_state_fingerprint": fingerprint(
            method_state,
            canon_spec=CanonSpec(forbid_floats=False, forbid_nan_inf=False),
        ),
    }
    binding = BudgetLedgerProducerRunBinding(
        run_id="paid-run",
        tenant_id="tenant-a",
        cell_id="cell-a",
        profile_id="profile-a",
        control_job_id="job-a",
    )
    budget_key = f"nl-run:{binding.run_id}"
    budget_state = BudgetState(
        limits={budget_key: BudgetLimit(key=budget_key, max_usd=Decimal("1.00"))}
    )
    ledger_path = tmp_path / "budget.json"
    ledger = FileBudgetLedger(ledger_path)
    ledger.load_or_bootstrap(budget_state)
    owner = BudgetMiddleware(budget_state, ledger=ledger)
    tariff_ref = persist_local_methodjob_tariff(
        store,
        tariff_id="tests-paid-score-fixed-v1",
        method_fqn=_PaidScoreMethod.signature.fqn,
        fixed_charge_usd=Decimal("0.125"),
    )

    def executor(
        *,
        selected_store: FileSystemCAS = store,
        selected_ledger: FileBudgetLedger = ledger,
        selected_owner: BudgetMiddleware = owner,
    ) -> PaidMethodJobExecutor:
        return PaidMethodJobExecutor(
            store=selected_store,
            fresh_store_factory=lambda: FileSystemCAS(cas_root),
            ledger=selected_ledger,
            producer_settlement_store=selected_owner,
            run_binding=binding,
            tariff_ref=tariff_ref,
        )

    inputs = {
        "spec": spec,
        "method_state": method_state,
        "request_basis": request_basis,
        "subject_refs": {"candidate": candidate_ref, "benchmark_suite": suite_ref},
        "cas_root": cas_root,
        "store_factory": lambda requested_root: FileSystemCAS(requested_root),
    }
    return executor, inputs, binding, budget_state, ledger_path, ledger, owner


def test_paid_methodjob_settles_once_and_fresh_reader_reuses_exact_cas_refs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.scientist.compute.runner import run_job

    make_executor, inputs, binding, budget_state, ledger_path, ledger, owner = _fixture(
        tmp_path
    )
    physical_calls = 0

    def execute_once(*args: Any, **kwargs: Any) -> JobResult:
        nonlocal physical_calls
        physical_calls += 1
        return run_job(*args, **kwargs)

    persist = ledger._persist_snapshot
    lost_settlement_ack = False

    def write_then_lose_settlement_ack(snapshot: Any) -> Any:
        nonlocal lost_settlement_ack
        written = persist(snapshot)
        if not lost_settlement_ack and any(
            item.status == "settled" for item in snapshot.compute_reservations.values()
        ):
            lost_settlement_ack = True
            raise OSError("controlled settlement acknowledgement loss")
        return written

    monkeypatch.setattr(ledger, "_persist_snapshot", write_then_lose_settlement_ack)
    with owner.producer_run_binding_scope(binding, control_job_attempt=3):
        outcome = make_executor().run_once(**inputs, run_job=execute_once)

    assert lost_settlement_ack
    assert physical_calls == 1
    assert outcome.replayed is False
    assert outcome.newly_charged_usd == Decimal("0.125")
    assert outcome.job_result.method_result_ref is not None
    assert outcome.job_result.method_evidence_ref is not None
    assert outcome.reservation.status == "settled"
    assert outcome.reservation.selected_receipt_ref == outcome.receipt_ref

    duplicate = make_executor().run_once(**inputs, run_job=execute_once)
    assert duplicate.replayed is True
    assert duplicate.newly_charged_usd == Decimal("0")
    assert duplicate.receipt_ref == outcome.receipt_ref
    assert physical_calls == 1

    conflicting = dict(inputs)
    conflicting["request_basis"] = {**inputs["request_basis"], "alias": "different"}
    assert JobKey.from_spec(conflicting["spec"]) == JobKey.from_spec(inputs["spec"])
    with pytest.raises(PaidMethodJobUnresolvedError, match="event_identity_conflict"):
        make_executor().run_once(**conflicting, run_job=execute_once)
    assert physical_calls == 1

    reopened_ledger = FileBudgetLedger(ledger_path)
    reopened_owner = BudgetMiddleware(budget_state, ledger=reopened_ledger)
    fresh_executor = make_executor(
        selected_store=FileSystemCAS(inputs["cas_root"]),
        selected_ledger=reopened_ledger,
        selected_owner=reopened_owner,
    )
    accounting_receipt = fresh_executor.read_settled_receipt(outcome.reservation)
    assert accounting_receipt.event_id == outcome.reservation.event_id
    assert accounting_receipt.method_result_ref == outcome.job_result.method_result_ref
    assert accounting_receipt.control_job_attempt == 3
    attempt_bound_receipt = PaidMethodJobExecutor.read_receipt_for_control_attempt(
        outcome.reservation,
        store=FileSystemCAS(inputs["cas_root"]),
        fresh_store_factory=lambda: FileSystemCAS(inputs["cas_root"]),
        producer_settlement_store=reopened_owner,
        run_binding=binding,
        control_job_attempt=3,
    )
    assert attempt_bound_receipt == accounting_receipt
    with pytest.raises(PaidMethodJobUnresolvedError, match="attempt_binding_mismatch"):
        PaidMethodJobExecutor.read_receipt_for_control_attempt(
            outcome.reservation,
            store=FileSystemCAS(inputs["cas_root"]),
            fresh_store_factory=lambda: FileSystemCAS(inputs["cas_root"]),
            producer_settlement_store=reopened_owner,
            run_binding=binding,
            control_job_attempt=4,
        )
    assert fresh_executor.uses_budget_owner(reopened_owner)
    assert not fresh_executor.uses_budget_owner(owner)
    replay = fresh_executor.read_settled(
        **{key: value for key, value in inputs.items() if key != "store_factory"}
    )
    assert replay.replayed is True
    assert replay.newly_charged_usd == Decimal("0")
    assert replay.receipt_ref == outcome.receipt_ref
    assert replay.job_result.method_result_ref == outcome.job_result.method_result_ref
    assert replay.job_result.method_evidence_ref == outcome.job_result.method_evidence_ref
    assert physical_calls == 1

    legacy_receipt = MethodJobComputeReceipt.model_validate(
        accounting_receipt.model_dump(
            mode="python",
            exclude={"schema_version", "control_job_attempt"},
        ),
        strict=True,
    )
    legacy_store = FileSystemCAS(inputs["cas_root"])
    legacy_input_refs = [
        input_ref_from_artifact_ref(legacy_receipt.tariff_ref, role="tariff"),
        *(
            input_ref_from_artifact_ref(ref, role=f"subject_{name}")
            for name, ref in sorted(legacy_receipt.subject_refs.items())
        ),
        input_ref_from_artifact_ref(legacy_receipt.method_result_ref, role="method_result"),
        input_ref_from_artifact_ref(legacy_receipt.method_evidence_ref, role="method_evidence"),
    ]
    legacy_ref = _selected(
        legacy_store.put_json(
            legacy_receipt,
            ArtifactWriteOptions(
                kind="scientist.autotune.methodjob_compute_receipt",
                media_type="application/json",
                schema=SchemaInfo(
                    name="polisyos.scientist.methods.autotune.MethodJobComputeReceipt",
                    version="1.0",
                ),
                producer=ProducerInfo(
                    component="polisyos.scientist.methods.autotune.paid_methodjob",
                    version="1.0",
                ),
                inputs=legacy_input_refs,
            ),
            canon_spec=CanonSpec(forbid_floats=False, forbid_nan_inf=True),
            return_selected_profile=True,
        )
    )
    legacy_record = outcome.reservation.model_copy(
        update={
            "selected_receipt_ref": legacy_ref,
            "settlement_digest": fingerprint(
                legacy_receipt.model_dump(mode="json", exclude_none=True),
                canon_spec=CanonSpec(forbid_floats=False, forbid_nan_inf=True),
            ),
        }
    )
    original_resolve_compute = reopened_ledger.resolve_compute
    monkeypatch.setattr(
        reopened_ledger,
        "resolve_compute",
        lambda event_id: (
            legacy_record
            if event_id == legacy_record.event_id
            else original_resolve_compute(event_id)
        ),
    )
    legacy_read = make_executor(
        selected_store=legacy_store,
        selected_ledger=reopened_ledger,
        selected_owner=reopened_owner,
    ).read_settled_receipt(legacy_record)
    assert type(legacy_read) is MethodJobComputeReceipt
    assert legacy_read.event_id == outcome.reservation.event_id
    with pytest.raises(
        PaidMethodJobUnresolvedError,
        match="control_attempt_binding_unavailable",
    ):
        PaidMethodJobExecutor.read_receipt_for_control_attempt(
            legacy_record,
            store=legacy_store,
            fresh_store_factory=lambda: FileSystemCAS(inputs["cas_root"]),
            producer_settlement_store=reopened_owner,
            run_binding=binding,
            control_job_attempt=3,
        )

    snapshot = reopened_ledger.snapshot()
    assert snapshot.state.spent[f"nl-run:{binding.run_id}"] == Decimal("0.125")
    assert snapshot.state.reserved.get(f"nl-run:{binding.run_id}", Decimal("0")) == 0


def test_lost_methodjob_ack_is_unknown_and_never_retried(
    tmp_path: Path,
) -> None:
    from polisyos.scientist.compute.runner import run_job

    make_executor, inputs, binding, _budget_state, _ledger_path, ledger, owner = _fixture(
        tmp_path
    )
    physical_calls = 0

    def execute_then_lose_ack(*args: Any, **kwargs: Any) -> JobResult:
        nonlocal physical_calls
        physical_calls += 1
        run_job(*args, **kwargs)
        raise RuntimeError("controlled lost MethodJob acknowledgement")

    with owner.producer_run_binding_scope(binding):
        with pytest.raises(RuntimeError, match="controlled lost MethodJob acknowledgement"):
            make_executor().run_once(**inputs, run_job=execute_then_lose_ack)
        with pytest.raises(PaidMethodJobUnresolvedError, match="outcome_unresolved"):
            make_executor().run_once(**inputs, run_job=execute_then_lose_ack)

    records = tuple(ledger.snapshot().compute_reservations.values())
    assert len(records) == 1
    assert records[0].status == "unknown"
    assert records[0].selected_receipt_ref is None
    assert physical_calls == 1


@pytest.mark.parametrize(
    "loss", ["transient", "persistent", "expired", "new_attempt", "changed_receipt"]
)
def test_methodjob_continues_only_exact_live_settlement_after_precommit_loss(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    loss: str,
) -> None:
    from polisyos.scientist.compute.runner import run_job

    make_executor, inputs, binding, budget_state, ledger_path, ledger, owner = _fixture(
        tmp_path
    )
    physical_calls = 0
    proposed: list[BudgetLedgerComputeReservation] = []
    persist = ledger._persist_snapshot
    changed_receipt_reads = 0

    def dispatch(*args: Any, **kwargs: Any) -> JobResult:
        nonlocal physical_calls
        physical_calls += 1
        return run_job(*args, **kwargs)

    with ExitStack() as scopes:
        scopes.enter_context(owner.producer_run_binding_scope(binding, control_job_attempt=1))

        def lose_before_settlement(snapshot: BudgetLedgerSnapshot) -> BudgetLedgerSnapshot:
            record = next(iter(snapshot.compute_reservations.values()))
            if record.status != "settled":
                return persist(snapshot)
            proposed.append(record)
            if len(proposed) > 1 and loss == "transient":
                return persist(snapshot)
            if len(proposed) == 1 and loss == "expired":
                scopes.close()
            if len(proposed) == 1 and loss == "new_attempt":
                scopes.enter_context(owner.producer_run_binding_scope(binding, control_job_attempt=2))
            if len(proposed) == 1 and loss == "changed_receipt":
                selected_ref = record.selected_receipt_ref
                assert selected_ref is not None
                get_bytes = FileSystemCAS.get_bytes

                def change_after_storage_verifies(
                    store: FileSystemCAS, selector: ArtifactRef
                ) -> bytes:
                    nonlocal changed_receipt_reads
                    raw = get_bytes(store, selector)
                    if (
                        isinstance(selector, ArtifactRef)
                        and selector.artifact_id == selected_ref.artifact_id
                        and selector.manifest_profile_sha256 == selected_ref.manifest_profile_sha256
                    ):
                        changed_receipt_reads += 1
                        return raw + b" "
                    return raw

                monkeypatch.setattr(FileSystemCAS, "get_bytes", change_after_storage_verifies)
            raise OSError("controlled failure before settling a verified receipt")

        monkeypatch.setattr(ledger, "_persist_snapshot", lose_before_settlement)
        if loss == "transient":
            outcome = make_executor().run_once(**inputs, run_job=dispatch)
            assert outcome.newly_charged_usd == Decimal("0.125")
            assert outcome.receipt_ref == proposed[0].selected_receipt_ref
        else:
            with pytest.raises(
                PaidMethodJobUnresolvedError, match="settlement_or_receipt_unresolved"
            ) as error:
                make_executor().run_once(**inputs, run_job=dispatch)
            if loss == "changed_receipt":
                assert "canon_profile_selected_payload_identity_mismatch" in str(
                    error.value.__cause__
                )
                assert changed_receipt_reads == 1

    if loss in {"transient", "persistent"}:
        assert len(proposed) == 2
        assert proposed[0] == proposed[1]
    else:
        assert len(proposed) == 1
    assert proposed[0].selected_receipt_ref is not None

    reopened_ledger = FileBudgetLedger(ledger_path)
    reopened_owner = BudgetMiddleware(budget_state, ledger=reopened_ledger)
    snapshot = reopened_ledger.snapshot()
    event_id = proposed[0].event_id
    record = snapshot.compute_reservations[event_id]
    fresh_executor = make_executor(selected_ledger=reopened_ledger, selected_owner=reopened_owner)
    if loss == "transient":
        assert record == proposed[0]
        assert set(snapshot.spend_receipts) == {event_id}
        assert snapshot.state.spent[record.key] == Decimal("0.125")
        assert snapshot.state.reserved[record.key] == 0
        receipt = PaidMethodJobExecutor.read_receipt_for_control_attempt(
            record,
            store=FileSystemCAS.open_existing_read_only(inputs["cas_root"]),
            fresh_store_factory=lambda: FileSystemCAS.open_existing_read_only(inputs["cas_root"]),
            producer_settlement_store=reopened_owner,
            run_binding=binding,
            control_job_attempt=1,
        )
        assert receipt.fixed_charge_usd == Decimal("0.125")
        assert fresh_executor.run_once(**inputs, run_job=dispatch).newly_charged_usd == 0
    else:
        assert record.status == "unknown"
        assert record.actual_amount is None
        assert record.selected_receipt_ref is None
        assert snapshot.spend_receipts == {}
        assert snapshot.state.reserved[record.key] == Decimal("0.125")
        with reopened_owner.producer_run_binding_scope(binding, control_job_attempt=3):
            with pytest.raises(PaidMethodJobUnresolvedError, match="outcome_unresolved"):
                fresh_executor.run_once(**inputs, run_job=dispatch)
    assert physical_calls == 1


def test_paid_methodjob_refuses_same_spec_when_actual_dispatched_state_is_mutated(
    tmp_path: Path,
) -> None:
    from polisyos.scientist.compute.runner import run_job
    from polisyos.scientist.methods.autotune.models import load_json_artifact

    make_executor, inputs, binding, _budget_state, _ledger_path, ledger, owner = _fixture(
        tmp_path
    )
    dispatched: list[JobResult] = []

    def execute_with_wrong_state(*args: Any, **kwargs: Any) -> JobResult:
        kwargs["method_state"]["value"] = 0.75
        result = run_job(*args, **kwargs)
        dispatched.append(result)
        return result

    with owner.producer_run_binding_scope(binding):
        with pytest.raises(PaidMethodJobUnresolvedError) as exc_info:
            make_executor().run_once(**inputs, run_job=execute_with_wrong_state)

    assert isinstance(exc_info.value.__cause__, PaidMethodJobUnresolvedError)
    assert dispatched[0].method_result_ref is not None
    assert dispatched[0].method_evidence_ref is not None
    assert dispatched[0].job_key == JobKey.from_spec(inputs["spec"])
    output = load_json_artifact(
        FileSystemCAS(inputs["cas_root"]),
        dispatched[0].method_result_ref,
    )
    assert output["score"] == 0.75
    records = tuple(ledger.snapshot().compute_reservations.values())
    assert len(records) == 1
    assert records[0].key == f"nl-run:{binding.run_id}"
    assert records[0].status == "unknown"
    assert records[0].selected_receipt_ref is None


def test_paid_methodjob_requires_a_live_typed_run_scope_before_reserving(
    tmp_path: Path,
) -> None:
    make_executor, inputs, _binding, _budget_state, _ledger_path, ledger, _owner = _fixture(
        tmp_path
    )

    with pytest.raises(PaidMethodJobUnresolvedError, match="live_run_capability_unavailable"):
        make_executor().run_once(
            **inputs,
            run_job=lambda *_args, **_kwargs: pytest.fail("must not dispatch"),
        )

    assert ledger.snapshot().compute_reservations == {}
