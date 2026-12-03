"""Join a real paid worker interruption to the same job's bounded recursive choices."""

from __future__ import annotations

import gzip
import hashlib
import inspect
import json
import os
import signal
import sqlite3
import time
import uuid
from contextlib import closing
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from polisyos.common import async_tools
from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    artifact_manifest_profile_sha256,
    read_core_json_artifact,
)
from polisyos.core.observability.pricing import estimate_llm_cost_usd
from polisyos.core.run import context as run_context
from polisyos.runtime.http.security import build_fixture_identity_claims
from polisyos.runtime.http.services.control import generation_cycle as cycle_service
from polisyos.runtime.http.services.control.generation_cycle import (
    CompiledRecursiveGenerationCycleRun,
)
from polisyos.runtime.quality.world_model_record import world_model_artifact_views
from polisyos.scientist.orchestration.engine.budget_ledger import (
    BudgetInvocationQuotaPolicy,
    FileBudgetLedger,
)
from polisyos.scientist.orchestration.llm.factory import GatewayLLMConfig
from tests._helpers.control_worker import dispatch_one_control_job
from tests._helpers.controlled_candidate_profile import ControlledCandidateGateway
from tests._helpers.generic_n4_served_replay import prepare_generic_n4_served_replay
from tests._helpers.local_methodjob_provider import wait_for_local_provider
from tests.integration.runtime.http.test_nl_paid_methodjob_cost_report import _selected
from tests.integration.runtime.http.test_nl_paid_methodjob_provider_recovery import (
    _REPO,
    _open_runtime,
    _prepare_fixture,
    _process,
    _provider_counts,
)
from tests.integration.runtime_quality.test_recursive_n5_capacity_frontier import (
    _selected_quota_profile,
)
from tests.unit.runtime.http.test_nl_pipeline_materialization import _DeterministicSpanSupportClient


def _stand_model_costs(exchange_root: Path, previous: set[Path]) -> list[Decimal]:
    """Re-estimate the model cost independently from the stand's exact exchanges."""
    prices = []
    for receipt_path in sorted(set(exchange_root.glob("*/receipt.json")) - previous):
        receipt = json.loads(receipt_path.read_bytes())
        request = gzip.decompress(receipt_path.with_name("request.json.gz").read_bytes())
        response = gzip.decompress(receipt_path.with_name("response.json.gz").read_bytes())
        assert hashlib.sha256(request).hexdigest() == receipt["request_bytes_sha256"]
        assert hashlib.sha256(response).hexdigest() == receipt["serialized_response_bytes_sha256"]
        completion = json.loads(response)
        prices.append(
            Decimal(
                str(
                    estimate_llm_cost_usd(
                        model=completion["model"],
                        prompt_tokens=completion["usage"]["prompt_tokens"],
                        completion_tokens=completion["usage"]["completion_tokens"],
                    )
                )
            )
        )
    return sorted(prices)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_paid_worker_recovers_into_same_partial_recursive_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read an already evaluated choice and a signed charge after a worker replacement."""
    claims = build_fixture_identity_claims()
    assert claims.cell_id is not None
    tenant_id, cell_id = claims.tenant_id, claims.cell_id
    run_id = str(uuid.uuid4())
    compute_price = Decimal("0.125")
    requested = 4.00
    budget_scope = "metered_paid_producers_and_bounded_candidate"
    account = tmp_path / "paid-calculator"
    account.mkdir()
    for key, value in {
        "PYTHONPATH": os.pathsep.join(map(str, (_REPO / "src", _REPO, _REPO / "tests"))),
        "POLISYOS_RESEARCH_ALLOW_LOCAL_CONTROL_PLANE": "1",
        "POLISYOS_LLM_GATEWAY_API_KEY": "sk-l07-controlled-fixture-key",
        "POLISYOS_LLM_GATEWAY_MAX_RETRIES": "0",
        "POLISYOS_LLM_FALLBACK_URLS": "",
        "POLISYOS_LLM_CACHE_TTL_S": "0",
        "POLISYOS_LLM_CACHE_MAXSIZE": "0",
        "POLISYOS_LLM_PROMPT_SANITIZER": "false",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("POLISYOS_LLM_SIMULATION_MODE", raising=False)

    with ControlledCandidateGateway() as gateway:
        monkeypatch.setenv("POLISYOS_LLM_GATEWAY_BASE_URL", gateway.base_url)
        gateway_config = GatewayLLMConfig.from_env()
        assert gateway_config is not None
        assert gateway_config.base_url == gateway.base_url and not gateway_config.fallback_urls
        prepared = await prepare_generic_n4_served_replay(
            tmp_path=tmp_path,
            controlled_candidate_gateway=gateway,
            monkeypatch=monkeypatch,
            tenant_id=tenant_id,
            cell_id=cell_id,
            recording_mode="original_second_capture",
            child_count=2,
            materialize_source_parameters=True,
            synthetic_settled_provider=True,
            condition_synthetic_provider_on_child_sources=True,
        )
        assert prepared.source_root is not None
        replicas = prepared.generic_child_profiles[0].n5.replications
        assert replicas > 0
        quota = BudgetInvocationQuotaPolicy(
            allocation_id="l07-matching-search-share", total_units=replicas, protected_units=0
        )
        profiles = tuple(
            _selected_quota_profile(profile, quota) for profile in prepared.generic_profiles
        )
        compiler = cycle_service.build_design_problem_from_nl_request

        async def compile_with_stand_evidence(**kwargs: Any) -> Any:
            kwargs["span_support_client"] = _DeterministicSpanSupportClient()
            return await compiler(**kwargs)

        monkeypatch.setattr(
            cycle_service, "build_design_problem_from_nl_request", compile_with_stand_evidence
        )
        invocation_deadlines = []
        native_bridge = async_tools.run_coro_sync

        def observe_native_deadline(awaitable: Any, *, timeout_seconds: float | None = None) -> Any:
            if (
                inspect.iscoroutine(awaitable)
                and awaitable.cr_code.co_name == "compile_and_run_recursive_generation_cycle"
            ):
                invocation_deadlines.append(timeout_seconds)
            return native_bridge(awaitable, timeout_seconds=timeout_seconds)

        monkeypatch.setattr(async_tools, "run_coro_sync", observe_native_deadline)
        store = FileSystemCAS(
            prepared.cas_root, tenant_id=tenant_id, cell_id=cell_id, ownership_enforced=True
        )
        snapshot_ref = world_model_artifact_views(
            prepared.root_profile.context_inputs.world_model_record
        ).data_snapshot_ref
        if snapshot_ref.manifest_profile_sha256 is None:
            snapshot_ref = snapshot_ref.model_copy(
                update={
                    "manifest_profile_sha256": artifact_manifest_profile_sha256(
                        store.get_manifest(snapshot_ref)
                    )
                }
            )
        snapshot = _selected(snapshot_ref)
        config, provider_dir = _prepare_fixture(
            account,
            run_id=run_id,
            charge_usd=compute_price,
            selected_source=(prepared.cas_root, tenant_id, cell_id, snapshot),
        )
        config.update(
            owner_limit_usd="5.00",
            core_runs_root=str(prepared.runtime_api_context.core_runs_root),
            repo_root=str(prepared.source_root),
            generic_profiles=[profile.model_dump(mode="json") for profile in profiles],
            generic_root_profile_id=prepared.root_profile.profile_id,
        )
        (account / "fixture.json").write_text(json.dumps(config), encoding="utf-8")
        launch_payload = {
            **prepared.request_json,
            "max_iterations": 1,
            "run_budget_usd": requested,
            "run_budget_scope": budget_scope,
            "data_source": {"data_snapshot_ref": config["snapshot"]},
        }
        model_exchange_root = tmp_path / "synthetic-stage-exchanges"
        prepared_exchanges = set(model_exchange_root.glob("*/receipt.json"))
        with TestClient(_open_runtime(account, config)) as client, monkeypatch.context() as patch:
            patch.setattr(run_context, "new_run_id", lambda: run_id)
            launched = client.post(
                "/api/v1/control/runs/nl",
                headers={"Idempotency-Key": uuid.uuid4().hex},
                json=launch_payload,
            )
            assert launched.status_code == 200, launched.text
            job_id = launched.json()["job_id"]

        ledger = FileBudgetLedger(account / "runtime-ledger.json")
        budget_key = f"nl-run:{run_id}"
        with _process(account, "provider") as provider:
            wait_for_local_provider(
                lambda: (provider_dir / "ready").exists() or provider.poll() is not None,
                what="recursive case provider ready",
            )
            assert provider.poll() is None, (account / "provider.log").read_text()
            cut = provider_dir / "committed-before-ack.json"
            with _process(account, "worker-original") as original:
                wait_for_local_provider(
                    lambda: cut.exists() or original.poll() is not None,
                    what="recursive case charge before worker acknowledgement",
                    timeout_s=90,
                )
                assert cut.exists(), (account / "worker-original.log").read_text()
                original.kill()
                assert original.wait(timeout=10) == -signal.SIGKILL
            event_id = json.loads(cut.read_text())["event_id"]
            before = ledger.resolve_compute(event_id)
            assert before is not None and before.status == "reserved"
            assert before.request_limit_usd == Decimal(str(requested))
            assert ledger.snapshot().state.reserved[budget_key] == compute_price
            charged = _provider_counts(provider_dir)
            assert (
                len(charged["charges"])
                == len(charged["executions"])
                == len(charged["deliveries"])
                == 1
            )

            def original_lease_has_expired() -> bool:
                with closing(
                    sqlite3.connect(os.environ["POLISYOS_CONTROL_SQLITE_PATH"])
                ) as database:
                    row = database.execute(
                        "SELECT attempt, lease_expires_at FROM control_jobs WHERE job_id = ?",
                        (job_id,),
                    ).fetchone()
                return bool(
                    row
                    and row[0] == 1
                    and row[1]
                    and datetime.fromisoformat(row[1]) <= datetime.now(UTC)
                )

            wait_for_local_provider(
                original_lease_has_expired, what="initial recursive lease expiration"
            )
            reopened_worker = _open_runtime(account, config)
            worker_start = time.monotonic_ns()
            with TestClient(reopened_worker):
                service = reopened_worker.state._control_service
                assert (
                    dispatch_one_control_job(
                        store=service._control_store,
                        handler=service._process_control_job,
                        expected_job_id=job_id,
                    )
                    == job_id
                )
            worker_elapsed = time.monotonic_ns() - worker_start
            assert invocation_deadlines == [120.0]
            assert _provider_counts(provider_dir) == charged
            (provider_dir / "stop").touch()
            assert provider.wait(timeout=10) == 0

        after = ledger.resolve_compute(event_id)
        assert after is not None and after.status == "settled"
        assert before.provider_dispatch == after.provider_dispatch
        assert after.reconciled_control_job_attempt == 2 and after.actual_amount == compute_price
        assert ledger.snapshot().state.reserved[budget_key] == 0
        with TestClient(_open_runtime(account, config)) as reader:
            job_response = reader.get(f"/api/v1/control/jobs/{job_id}")
            assert job_response.status_code == 200, job_response.text
            job = job_response.json()
            assert job["state"] == "completed", job["error_message"]
            [compute_row] = job["progress"]["methodjob_compute_cost_events"]
            assert compute_row["run_id"] == run_id and compute_row["control_job_id"] == job_id
            assert (
                compute_row["event_id"] == event_id
                and Decimal(compute_row["amount_usd"]) == compute_price
            )
            assert (
                compute_row["control_job_attempt"] == 1
                and compute_row["reconciled_control_job_attempt"] == 2
            )
            core_run_id = job["progress"]["core_run_id"]
            run_response = reader.get(f"/api/v1/runs/{core_run_id}")
            assert run_response.status_code == 200, run_response.text
            projection = run_response.json()["run"]["generic_cycle_simulation"]
            checkpoint = projection["recursive_cycle_checkpoint"]
            assert checkpoint is not None, [
                (row.get("status"), row.get("limitation_code"))
                for row in projection["n5_observations"]
            ]
            assert (
                checkpoint["status"] == "partial" and projection["publication_authority"] is False
            )
            stopped = checkpoint["capacity_pending_child_node_ref"]
            assert checkpoint["capacity_limitation_code"] == "physical_need_not_established"
            assert checkpoint["pending_frontier"] == [stopped]
            successful = [
                row
                for row in projection["n5_observations"]
                if row["status"] == "joint_simulated"
                and row["simulation_result_body_status"] == "resolved"
            ]
            assert successful
            assert all(row["node_ref"] != stopped for row in successful)
            compiled_ref = ArtifactRef.model_validate(projection["source_ref"])
            compiled = CompiledRecursiveGenerationCycleRun.model_validate(
                read_core_json_artifact(store, compiled_ref).value
            )
            assert (
                compiled.recursive_run.traversal_stop_reason
                == "standard_n5_invocation_capacity_exhausted"
            )
            model_rows = compiled.n4_generation_cost_events
            model_costs = _stand_model_costs(model_exchange_root, prepared_exchanges)
            assert model_rows and all(
                event.amount is not None
                and event.settlement_status == "committed"
                and event.durability == "ledger"
                for event in model_rows
            )
            assert model_costs == sorted(event.amount for event in model_rows)
            state = ledger.snapshot()
            persisted = state.producer_settlements
            assert all(
                persisted[event.event_id].run_binding.run_id == run_id
                and persisted[event.event_id].run_binding.control_job_id == job_id
                and persisted[event.event_id].amount == event.amount
                for event in model_rows
            )
            invocations = [
                row for row in state.invocation_reservations.values() if row.run_id == run_id
            ]
            assert sum(row.units for row in invocations) == replicas
            assert all(row.status == "completed" for row in invocations)
            model_total = sum(
                (event.amount for event in (*compiled.nl_preflight_cost_events, *model_rows)),
                Decimal(0),
            )
            assert model_total + compute_price <= Decimal(str(requested))

            compiled_path, _ = store._paths(compiled_ref.artifact_id)
            saved_path = compiled_path.with_name(compiled_path.name + ".l07-check")
            assert compiled_path.resolve(strict=True).is_relative_to(tmp_path)
            compiled_path.replace(saved_path)
            try:
                unavailable = reader.get(f"/api/v1/control/jobs/{job_id}").json()["progress"]
                assert unavailable["methodjob_compute_cost_projection_status"] == "not_established"
                assert not unavailable.get("methodjob_compute_cost_events")
            finally:
                saved_path.replace(compiled_path)
            recovered = reader.get(f"/api/v1/control/jobs/{job_id}").json()["progress"]
            assert recovered["methodjob_compute_cost_events"] == [compute_row]
        evidence = {
            "job_id": job_id,
            "logical_run_id": run_id,
            "core_run_id": core_run_id,
            "data_snapshot_ref": config["snapshot"],
            "data_purchase_usd": "0",
            "configured_search_budget_usd": str(requested),
            "declared_budget_scope": budget_scope,
            "configured_ledger_owner_limit_usd": config["owner_limit_usd"],
            "reserve_before": before.model_dump(mode="json"),
            "settlement_after": after.model_dump(mode="json"),
            "provider_deliveries": len(charged["deliveries"]),
            "provider_charge_usd": charged["charges"][0][1],
            "worker_restart_wall_ns": worker_elapsed,
            "native_recursive_deadline_s": invocation_deadlines[0],
            "controlled_model_attempts": len(model_costs),
            "controlled_model_trace_usd": str(model_total),
            "physical_simulation_limit": quota.total_units,
            "physical_simulations_used": sum(row.units for row in invocations),
            "checkpoint": checkpoint,
            "completed_choices": successful,
            "selected_compute_readback": compute_row,
        }
        (tmp_path / "l07-paid-partial.json").write_text(
            json.dumps(evidence, indent=2, sort_keys=True), encoding="utf-8"
        )
