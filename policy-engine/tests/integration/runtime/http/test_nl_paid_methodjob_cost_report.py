"""Join a locally settled MethodJob to its current ControlNL report."""

from __future__ import annotations

import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any, ClassVar

import pytest

from polisyos.core.artifacts import ArtifactWriteOptions, FileSystemCAS, ProducerInfo, SchemaInfo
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
from polisyos.runtime.http.container import RuntimeContainerOverrides
from polisyos.scientist.compute.job_spec import JobSpec
from polisyos.scientist.methods.autotune.paid_methodjob import (
    PaidMethodJobExecutor,
    persist_local_methodjob_tariff,
)
from polisyos.scientist.orchestration.engine.budget import BudgetLimit, BudgetState
from polisyos.scientist.orchestration.engine.budget_ledger import (
    BudgetLedgerProducerRunBinding,
    FileBudgetLedger,
)
from polisyos.scientist.orchestration.engine.budget_middleware import BudgetMiddleware
from polisyos.scientist.orchestration.llm.factory import GatewayLLMConfig
from polisyos.scientist.orchestration.llm.simulated_gateway import SimulatedGatewayLLMClient
from tests._helpers.candidate_cycle_source_profile import build_isolated_candidate_catalog
from tests._helpers.control_worker import dispatch_one_control_job
from tests._helpers.runtime_http import (
    build_runtime_api_env,
    build_runtime_api_env_from_fixture_seed,
    close_runtime_api_env,
)


class _S05LocalScoreMethod:
    """Deterministic local method used only to exercise the candidate accounting join."""

    signature: ClassVar[MethodSignature] = MethodSignature(
        name="s05_local_score",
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
        description="Local S05 accounting bridge fixture; not a production method selection"
    )

    @staticmethod
    def pure_step(state: Any, params: dict[str, Any]) -> dict[str, float]:
        del params
        return {"score": float(state["value"])}


def _selected(value: Any) -> SelectedArtifactRef:
    return SelectedArtifactRef.model_validate(value.model_dump(mode="python"), strict=True)


def _method_inputs(
    store: FileSystemCAS, *, tenant_id: str, cell_id: str
) -> tuple[dict[str, Any], SelectedArtifactRef]:
    """Write the exact synthetic MethodJob inputs and local tariff."""
    MethodRegistry.get_instance().register(_S05LocalScoreMethod, override=True)
    candidate_ref = _selected(
        store.put_json(
            {"value": 0.25},
            ArtifactWriteOptions(
                kind="test.s05.paid_methodjob.candidate",
                media_type="application/json",
                schema=SchemaInfo(name="tests.S05Candidate", version="1.0"),
                producer=ProducerInfo(component="tests.s05", version="1.0"),
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
    )
    suite_ref = _selected(
        store.put_json(
            {"suite_id": "s05-local-only"},
            ArtifactWriteOptions(
                kind="test.s05.paid_methodjob.suite",
                media_type="application/json",
                schema=SchemaInfo(name="tests.S05Suite", version="1.0"),
                producer=ProducerInfo(component="tests.s05", version="1.0"),
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
    )
    spec = JobSpec(
        job_kind="method",
        method_fqn=_S05LocalScoreMethod.signature.fqn,
        method_version=_S05LocalScoreMethod.signature.version,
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
    tariff_ref = persist_local_methodjob_tariff(
        store,
        tariff_id="tests-s05-local-only-fixed-v1",
        method_fqn=_S05LocalScoreMethod.signature.fqn,
        fixed_charge_usd=Decimal("0.125"),
    )
    inputs = {
        "spec": spec,
        "method_state": method_state,
        "request_basis": request_basis,
        "subject_refs": {"candidate": candidate_ref, "benchmark_suite": suite_ref},
        "cas_root": store.root,
        "store_factory": lambda root: FileSystemCAS(
            root,
            tenant_id=tenant_id,
            cell_id=cell_id,
            ownership_enforced=True,
        ),
    }
    return inputs, tariff_ref


@pytest.mark.parametrize("case", ["settled", "missing", "unknown", "other_attempt"])
def test_control_nl_report_joins_only_current_settled_methodjob(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    case: str,
) -> None:
    from polisyos.core.run import context as run_context
    from polisyos.scientist.compute.runner import run_job
    from tests._helpers import runtime_http

    run_id = str(uuid.uuid4())
    budget_key = f"nl-run:{run_id}"
    budget_state = BudgetState(
        limits={budget_key: BudgetLimit(key=budget_key, max_usd=Decimal("1.00"))}
    )
    ledger_path = tmp_path / ".polisyos" / "runs" / ".runtime" / "llm-cost-ledger.json"
    ledger = FileBudgetLedger(ledger_path)
    owner = BudgetMiddleware(budget_state, ledger=ledger)
    overrides = RuntimeContainerOverrides(llm_producer_settlement_store=owner)

    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    simulated_config = GatewayLLMConfig(
        base_url="http://127.0.0.1:1/v1",
        api_key="s05-local-test-key",
        cache_maxsize=0,
        cache_ttl_s=60,
        enable_prompt_sanitizer=False,
    )
    monkeypatch.setattr(
        GatewayLLMConfig,
        "from_env",
        classmethod(lambda _cls: simulated_config),
    )
    core_runs_root = tmp_path / ".polisyos-core-runs"
    create_runtime_api_app = runtime_http.create_runtime_api_app
    control_plane_service = runtime_http.ControlPlaneService

    def create_app_with_distinct_roots(**kwargs: Any) -> Any:
        assert kwargs["core_runs_root"] == kwargs["cas_root"] / "runs"
        kwargs["core_runs_root"] = core_runs_root
        return create_runtime_api_app(**kwargs)

    def create_control_service_with_distinct_roots(**kwargs: Any) -> Any:
        assert kwargs["core_runs_root"] == kwargs["cas_root"] / "runs"
        kwargs["core_runs_root"] = core_runs_root
        return control_plane_service(**kwargs)

    monkeypatch.setattr(runtime_http, "create_runtime_api_app", create_app_with_distinct_roots)
    monkeypatch.setattr(
        runtime_http,
        "ControlPlaneService",
        create_control_service_with_distinct_roots,
    )
    catalog = build_isolated_candidate_catalog(tmp_path)
    env = build_runtime_api_env(
        tmp_path,
        include_test_client=True,
        app_kwargs={"catalog_source_selection": catalog, "container_overrides": overrides},
    )
    reader_env: dict[str, object] | None = None
    try:
        original_new_run_id = run_context.new_run_id
        first_run_id = True

        def reserve_one_synthetic_run_id() -> str:
            nonlocal first_run_id
            if first_run_id:
                first_run_id = False
                return run_id
            return original_new_run_id()

        monkeypatch.setattr(run_context, "new_run_id", reserve_one_synthetic_run_id)

        cas_root = Path(env["cas_root"])
        runtime_container = env["app"].state.runtime_container
        assert runtime_container.config.cas_root == cas_root
        assert runtime_container.config.core_runs_root == core_runs_root
        assert runtime_container.config.core_runs_root != cas_root / "runs"
        tenant_id = str(env["tenant_a"])
        cell_id = str(env["cell_a"])
        store = FileSystemCAS(
            cas_root,
            tenant_id=tenant_id,
            cell_id=cell_id,
            ownership_enforced=True,
        )
        method_inputs, tariff_ref = _method_inputs(
            store,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        control_service = env["app"].state._control_service
        assert control_service._cas_root == cas_root
        assert control_service._core_runs_root == core_runs_root
        worker = getattr(control_service, "_worker", None)
        if worker is not None:
            worker.stop()
        run_outcomes: list[Any] = []
        physical_simulated_calls: list[dict[str, Any]] = []
        original_generate = SimulatedGatewayLLMClient.generate

        async def run_local_method_inside_admitted_attempt(
            client: SimulatedGatewayLLMClient,
            **kwargs: Any,
        ) -> Any:
            physical_simulated_calls.append(dict(kwargs))
            if case in {"settled", "other_attempt"} and not run_outcomes:
                admission = control_service._control_store.current_execution_job_admission()
                assert admission.job.run_id == run_id
                scope = admission.scope
                binding = BudgetLedgerProducerRunBinding(
                    run_id=run_id,
                    tenant_id=scope.tenant_id,
                    cell_id=scope.cell_id,
                    profile_id=admission.job.effective_execution_profile,
                    control_job_id=admission.job.job_id,
                )
                assert owner.current_control_job_attempt_for(binding) == admission.attempt
                executor = PaidMethodJobExecutor(
                    store=store,
                    fresh_store_factory=lambda: FileSystemCAS(
                        cas_root,
                        tenant_id=tenant_id,
                        cell_id=cell_id,
                        ownership_enforced=True,
                    ),
                    ledger=FileBudgetLedger(ledger_path),
                    producer_settlement_store=owner,
                    run_binding=binding,
                    tariff_ref=tariff_ref,
                )
                run_outcomes.append(executor.run_once(**method_inputs, run_job=run_job))
                if case == "other_attempt":
                    # A run-key reservation from another attempt must not be silently
                    # filtered out of the current attempt's accounting posture.
                    other_spec = method_inputs["spec"].model_copy(
                        update={"seed": method_inputs["spec"].seed + 1}
                    )
                    other_inputs = {
                        **method_inputs,
                        "spec": other_spec,
                        "request_basis": {
                            **method_inputs["request_basis"],
                            "job_spec": other_spec.model_dump(
                                mode="json", exclude_none=True
                            ),
                        },
                    }
                    with owner.producer_run_binding_scope(binding, control_job_attempt=2):
                        other_executor = PaidMethodJobExecutor(
                            store=store,
                            fresh_store_factory=lambda: FileSystemCAS(
                                cas_root,
                                tenant_id=tenant_id,
                                cell_id=cell_id,
                                ownership_enforced=True,
                            ),
                            ledger=FileBudgetLedger(ledger_path),
                            producer_settlement_store=owner,
                            run_binding=binding,
                            tariff_ref=tariff_ref,
                        )
                        run_outcomes.append(
                            other_executor.run_once(**other_inputs, run_job=run_job)
                        )
            return await original_generate(client, **kwargs)

        monkeypatch.setattr(
            SimulatedGatewayLLMClient,
            "generate",
            run_local_method_inside_admitted_attempt,
        )
        client = env["client"]
        launch = client.post(
            "/api/v1/control/runs/nl",
            headers={"Idempotency-Key": uuid.uuid4().hex},
            json={
                "request": "Analyze a small-business liquidity support policy.",
                "llm_model": "simulated-qwen",
                "max_iterations": 1,
                "data_source": {
                    "data_snapshot_ref": str(env["data_snapshot_artifact_id"])
                },
            },
        )
        assert launch.status_code == 200, launch.text
        job_id = str(launch.json()["job_id"])
        admitted_job = control_service._control_store.get_job(job_id)
        assert admitted_job is not None and admitted_job.run_id == run_id
        created = control_service._control_store.get_job_created_event_payload(job_id)
        assert created["execution_scope"]["status"] == "established"
        dispatch_one_control_job(
            store=control_service._control_store,
            handler=control_service._process_control_job,
            expected_job_id=job_id,
        )
        completed = control_service._control_store.get_job(job_id)
        assert completed is not None and completed.state == "completed"
        assert completed.progress.get("candidate_proposal_ref")
        assert physical_simulated_calls

        if case in {"settled", "other_attempt"}:
            expected_outcomes = 1 if case == "settled" else 2
            assert len(run_outcomes) == expected_outcomes
            assert run_outcomes[0].reservation.status == "settled"
            assert run_outcomes[0].newly_charged_usd == Decimal("0.125")
            if case == "other_attempt":
                assert run_outcomes[1].reservation.status == "settled"
                assert run_outcomes[1].job_result.job_key != run_outcomes[0].job_result.job_key
                assert run_outcomes[1].reservation.revision > run_outcomes[0].reservation.revision
        else:
            assert not run_outcomes
        if case == "unknown":
            unresolved_event_id = "s05-test-unresolved-compute"
            unresolved_digest = "a" * 64
            ledger.reserve_compute_once(
                unresolved_event_id,
                unresolved_digest,
                budget_key,
                Decimal("0.01"),
            )
            ledger.mark_compute_unknown(unresolved_event_id, unresolved_digest)

        endpoint = f"/api/v1/control/jobs/{job_id}"
        response = client.get(endpoint)
        assert response.status_code == 200, response.text
        progress = response.json()["progress"]
        if case == "settled":
            assert progress["methodjob_compute_cost_projection_status"] == "reconciled"
            assert progress["methodjob_compute_cost_basis"] == "selected_settled_methodjob_receipts"
            assert progress["methodjob_compute_cost_total_usd"] == "0.125"
            assert progress["methodjob_compute_cost_ledger_id"]
            assert progress["methodjob_compute_cost_ledger_revision"] > 0
            assert progress["methodjob_compute_cost_as_of"]
            assert len(progress["methodjob_compute_cost_events"]) == 1
            event = progress["methodjob_compute_cost_events"][0]
            assert event["amount_usd"] == "0.125"
            assert event["run_id"] == run_id
            assert event["control_job_id"] == job_id
            assert event["control_job_attempt"] == completed.attempt == 1
            assert event["reservation_revision"] <= progress["methodjob_compute_cost_ledger_revision"]
            assert event["tariff_id"] == "tests-s05-local-only-fixed-v1"
            assert event["method_fqn"] == _S05LocalScoreMethod.signature.fqn
            assert event["authority_purpose"] == "candidate_only_compute_accounting"
            assert progress["methodjob_compute_cost_authority_purpose"] == (
                "candidate_only_compute_accounting"
            )
            assert set(progress["methodjob_compute_cost_may_not_use_for"]) == {
                "provider_invoice",
                "method_selection",
                "policy_decision",
            }

            reader_owner = BudgetMiddleware(
                budget_state,
                ledger=FileBudgetLedger(ledger_path),
            )
            reader_env = build_runtime_api_env_from_fixture_seed(
                env,
                include_test_client=True,
                app_kwargs={
                    "catalog_source_selection": catalog,
                    "container_overrides": RuntimeContainerOverrides(
                        llm_producer_settlement_store=reader_owner
                    ),
                },
            )
            assert reader_owner is not owner
            assert reader_env["app"].state.runtime_container.config.core_runs_root == (
                core_runs_root
            )
            fresh_response = reader_env["client"].get(endpoint)
            assert fresh_response.status_code == 200, fresh_response.text
            fresh_progress = fresh_response.json()["progress"]
            assert fresh_progress["methodjob_compute_cost_projection_status"] == "reconciled"
            assert fresh_progress["methodjob_compute_cost_ledger_revision"] == progress[
                "methodjob_compute_cost_ledger_revision"
            ]
            assert fresh_progress["methodjob_compute_cost_events"] == progress[
                "methodjob_compute_cost_events"
            ]
        else:
            assert progress["methodjob_compute_cost_projection_status"] == "not_established"
            assert "methodjob_compute_cost_total_usd" not in progress
            assert "methodjob_compute_cost_events" not in progress
            expected_limitation = (
                "compute_outcome_unresolved"
                if case == "unknown"
                else "compute_scope_or_attempt_mismatch"
                if case == "other_attempt"
                else "compute_reservations_missing"
            )
            assert progress["methodjob_compute_cost_projection_limitation_code"] == (
                expected_limitation
            )
    finally:
        if reader_env is not None:
            close_runtime_api_env(reader_env)
        close_runtime_api_env(env)
