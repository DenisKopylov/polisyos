"""Recover an independent compute charge after the real Control worker loses its reply."""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import uuid
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from polisyos.core.artifacts import (
    ArtifactWriteOptions,
    FileSystemCAS,
    ProducerInfo,
    SchemaInfo,
    input_ref_from_artifact_ref,
)
from polisyos.core.contracts import DataSnapshot, SelectedArtifactRef
from polisyos.foundry.methods import MethodRegistry
from polisyos.runtime.http.app import create_runtime_api_app
from polisyos.runtime.http.container import RuntimeContainerOverrides
from polisyos.runtime.http.services.control.local_paid_methodjob import (
    LocalPaidMethodJobProfile,
    LocalPaidMethodJobWork,
)
from polisyos.runtime.http.services.control_worker import ControlWorker
from polisyos.scientist.methods.autotune.methodjob_provider import (
    LocalMethodJobProviderProfile,
    SignedMethodJobProviderCharge,
)
from polisyos.scientist.orchestration.engine.budget import BudgetLimit, BudgetState
from polisyos.scientist.orchestration.engine.budget_ledger import FileBudgetLedger
from polisyos.scientist.orchestration.engine.budget_middleware import BudgetMiddleware
from tests._helpers.local_methodjob_provider import (
    FixtureMethodJobProvider,
    serve_fixture_compute_account,
    wait_for_local_provider,
)
from tests.integration.runtime.http.test_nl_paid_methodjob_cost_report import (
    _method_inputs,
    _S05LocalScoreMethod,
    _selected,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

_CHARGE = Decimal("0.125")
_REPO = Path(__file__).resolve().parents[4]


def _provider(root: Path, config: dict[str, Any]) -> FixtureMethodJobProvider:
    return FixtureMethodJobProvider(
        root / "provider", LocalMethodJobProviderProfile.model_validate(config["provider"])
    )


def _open_runtime(root: Path, config: dict[str, Any], *, receipt_view: str = "exact") -> Any:
    provider = _provider(root, config)
    if receipt_view == "missing":
        provider = replace(provider, receipt_view="missing")
    if receipt_view == "changed":
        provider = replace(provider, receipt_view="changed")
    budget_key = f"nl-run:{config['run_id']}"
    owner = BudgetMiddleware(
        BudgetState(limits={budget_key: BudgetLimit(key=budget_key, max_usd=Decimal("1.00"))}),
        ledger=FileBudgetLedger(root / "runtime-ledger.json"),
    )
    MethodRegistry.get_instance().register(_S05LocalScoreMethod, override=True)
    return create_runtime_api_app(
        cas_root=Path(config["cas_root"]),
        core_runs_root=root / "core-runs",
        repo_root=_REPO,
        allow_fixture_identity=True,
        container_overrides=RuntimeContainerOverrides(
            llm_producer_settlement_store=owner,
            local_paid_methodjob_profile=LocalPaidMethodJobProfile(
                tenant_id=config["tenant_id"],
                cell_id=config["cell_id"],
                data_snapshot_ref=SelectedArtifactRef.model_validate(config["snapshot"]),
                work_ref=SelectedArtifactRef.model_validate(config["work"]),
                provider=provider.port(),
            ),
        ),
    )


@contextmanager
def _process(root: Path, phase: str) -> Iterator[subprocess.Popen[bytes]]:
    with (
        (root / f"{phase}.log").open("wb") as output,
        subprocess.Popen(
            [sys.executable, "-B", str(Path(__file__).resolve()), str(root), phase],
            cwd=_REPO,
            stdout=output,
            stderr=subprocess.STDOUT,
        ) as process,
    ):
        try:
            yield process
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=10)


def _child(root: Path, phase: str) -> None:
    config = json.loads((root / "fixture.json").read_text(encoding="utf-8"))
    if phase == "provider":
        MethodRegistry.get_instance().register(_S05LocalScoreMethod, override=True)
        serve_fixture_compute_account(
            root=root / "provider",
            cas_root=Path(config["cas_root"]),
            tenant_id=config["tenant_id"],
            cell_id=config["cell_id"],
            profile=_provider(root, config).profile,
            key=Ed25519PrivateKey.from_private_bytes((root / "provider" / "signer").read_bytes()),
            account_limit=_CHARGE,
            hold_first_ack=True,
        )
        return
    app = _open_runtime(root, config, receipt_view=phase.removeprefix("worker-"))
    with TestClient(app):
        service = app.state._control_service
        worker = ControlWorker(
            store=service._control_store,
            handler=service._process_control_job,
            lease_seconds=2,
            worker_id=f"local-provider-{phase}",
        )
        try:
            assert worker.dispatch_once()
        finally:
            assert worker.stop()


def _prepare_fixture(root: Path, *, run_id: str) -> tuple[dict[str, Any], Path]:
    cas_root = root / "cas"
    tenant_id, cell_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", "cell-a"
    store = FileSystemCAS(cas_root, tenant_id=tenant_id, cell_id=cell_id, ownership_enforced=True)
    source = store.put_json(
        {"liquidity_cases": [1, 2, 3]},
        ArtifactWriteOptions(kind="tests.local_methodjob_source", media_type="application/json"),
        return_selected_profile=True,
    )
    snapshot = _selected(
        store.put_json(
            DataSnapshot(data_ref=source),
            ArtifactWriteOptions(
                kind=DataSnapshot.ARTIFACT_KIND,
                media_type=DataSnapshot.ARTIFACT_MEDIA_TYPE,
                schema=SchemaInfo(
                    name=DataSnapshot.ARTIFACT_SCHEMA_NAME,
                    version=DataSnapshot.ARTIFACT_SCHEMA_VERSION,
                ),
                inputs=[input_ref_from_artifact_ref(source, role="data_ref")],
            ),
            return_selected_profile=True,
        )
    )
    method_inputs, tariff_ref = _method_inputs(store, tenant_id=tenant_id, cell_id=cell_id)
    spec = method_inputs["spec"]
    work = LocalPaidMethodJobWork(
        tariff_ref=tariff_ref,
        spec=spec.model_copy(update={"input_refs": {**spec.input_refs, "data_snapshot": snapshot}}),
    )
    work_ref = _selected(
        store.put_json(
            work,
            ArtifactWriteOptions(
                kind=work.ARTIFACT_KIND,
                media_type=work.ARTIFACT_MEDIA_TYPE,
                schema=SchemaInfo(
                    name=work.ARTIFACT_SCHEMA_NAME, version=work.ARTIFACT_SCHEMA_VERSION
                ),
                producer=ProducerInfo(component="tests.local_methodjob_profile", version="1"),
            ),
            return_selected_profile=True,
        )
    )

    provider_dir = root / "provider"
    provider_dir.mkdir()
    signer = Ed25519PrivateKey.generate()
    fd = os.open(provider_dir / "signer", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as key:
        key.write(signer.private_bytes_raw())
    profile = LocalMethodJobProviderProfile(
        provider_id="fixture-calculator",
        account_id="fixture-shared-account",
        verification_key=signer.public_key().public_bytes_raw().hex(),
    )
    config = {
        "cas_root": str(cas_root),
        "tenant_id": tenant_id,
        "cell_id": cell_id,
        "snapshot": snapshot.model_dump(mode="json"),
        "work": work_ref.model_dump(mode="json"),
        "provider": profile.model_dump(mode="json"),
        "run_id": run_id,
    }
    (root / "fixture.json").write_text(json.dumps(config), encoding="utf-8")
    return config, provider_dir


def _provider_counts(provider_dir: Path) -> dict[str, Any]:
    with closing(sqlite3.connect(provider_dir / "account.sqlite3")) as db:
        return {
            "executions": db.execute("SELECT event_id FROM executions").fetchall(),
            "charges": db.execute("SELECT event_id, amount_usd, receipt FROM charges").fetchall(),
            "deliveries": db.execute(
                "SELECT event_id, credential, connector, outcome FROM deliveries"
            ).fetchall(),
        }


def _job_row(root: Path, job_id: str) -> tuple[int, str | None]:
    with closing(sqlite3.connect(root / "jobs.sqlite3")) as db:
        return db.execute(
            "SELECT attempt, lease_expires_at FROM control_jobs WHERE job_id = ?", (job_id,)
        ).fetchone()


@pytest.mark.parametrize("case", ["exact", "missing", "changed"])
def test_ordinary_nl_worker_reconciles_independent_charge_after_sigkill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    from polisyos.core.run import context as run_context

    run_id = str(uuid.uuid4())
    for key, value in {
        "PYTHONPATH": os.pathsep.join(map(str, (_REPO / "src", _REPO, _REPO / "tests"))),
        "POLISYOS_EXECUTION_PROFILE": "dev",
        "POLISYOS_CONTROL_WORKER_BACKEND": "external",
        "POLISYOS_CONTROL_STATE_STORE_BACKEND": "sqlite",
        "POLISYOS_CONTROL_SQLITE_PATH": str(tmp_path / "jobs.sqlite3"),
        "POLISYOS_RESEARCH_ALLOW_LOCAL_CONTROL_PLANE": "1",
        "POLISYOS_LLM_SIMULATION_MODE": "1",
        "POLISYOS_LLM_GATEWAY_BASE_URL": "http://127.0.0.1:1/v1",
        "POLISYOS_LLM_GATEWAY_API_KEY": "local-simulated-only",
        "POLISYOS_CACHE_HOME": str(tmp_path / "cache"),
    }.items():
        monkeypatch.setenv(key, value)
    config, provider_dir = _prepare_fixture(tmp_path, run_id=run_id)
    with TestClient(_open_runtime(tmp_path, config)) as client, monkeypatch.context() as patch:
        patch.setattr(run_context, "new_run_id", lambda: run_id)
        launched = client.post(
            "/api/v1/control/runs/nl",
            headers={"Idempotency-Key": uuid.uuid4().hex},
            json={
                "request": "Analyze a small-business liquidity support policy.",
                "llm_model": "simulated-qwen",
                "max_iterations": 1,
                "data_source": {"data_snapshot_ref": config["snapshot"]},
            },
        )
        assert launched.status_code == 200, launched.text
        job_id = launched.json()["job_id"]

    ledger = FileBudgetLedger(tmp_path / "runtime-ledger.json")
    with _process(tmp_path, "provider") as provider:
        wait_for_local_provider(
            lambda: (provider_dir / "ready").exists() or provider.poll() is not None,
            what="provider readiness",
        )
        assert provider.poll() is None, (tmp_path / "provider.log").read_text()
        with _process(tmp_path, "worker-original") as original:
            cut = provider_dir / "committed-before-ack.json"
            wait_for_local_provider(
                lambda: cut.exists() or original.poll() is not None or provider.poll() is not None,
                what="provider charge before acknowledgement",
            )
            assert cut.exists(), "\n".join(
                (tmp_path / f"{phase}.log").read_text() for phase in ("provider", "worker-original")
            )
            assert not tuple((provider_dir / "replies").glob("*.json"))
            original.kill()
            assert original.wait(timeout=10) == -signal.SIGKILL
        event_id = json.loads(cut.read_text())["event_id"]
        reserved = ledger.resolve_compute(event_id)
        assert reserved is not None and reserved.status == "reserved"
        assert reserved.provider_dispatch is not None
        assert reserved.provider_dispatch.control_job_attempt == 1
        budget_key = f"nl-run:{run_id}"
        reserved_before = ledger.snapshot().state.reserved[budget_key]
        assert reserved_before == _CHARGE
        before = _provider_counts(provider_dir)
        assert before["executions"] == [(event_id,)]
        [(charged_event, charged_amount, signed_bytes)] = before["charges"]
        assert charged_event == event_id and Decimal(charged_amount) == _CHARGE
        receipt = SignedMethodJobProviderCharge.model_validate_json(signed_bytes)
        call = receipt.charge.call
        assert (
            call.event_id,
            call.request_digest,
            call.control_job_attempt,
            call.charge_usd,
        ) == (event_id, reserved.request_digest, 1, _CHARGE)
        provider_profile = _provider(tmp_path, config).profile
        receipt.require_verified(provider_profile, call)
        if case == "changed":
            changed = SignedMethodJobProviderCharge.model_validate_json(
                (provider_dir / "wrong-attempt-receipt.json").read_bytes()
            )
            changed.require_verified(provider_profile, changed.charge.call)
            assert changed.charge.call == call.model_copy(update={"control_job_attempt": 2})
            assert changed.charge == receipt.charge.model_copy(update={"call": changed.charge.call})

        def lease_expired() -> bool:
            _, lease = _job_row(tmp_path, job_id)
            return bool(lease and datetime.fromisoformat(lease) <= datetime.now(UTC))

        wait_for_local_provider(lease_expired, what="original worker lease expiration")
        phase = f"worker-{case}"
        with _process(tmp_path, phase) as successor:
            assert successor.wait(timeout=130) == 0, (tmp_path / f"{phase}.log").read_text()
        after = _provider_counts(provider_dir)
        assert after == before
        (provider_dir / "stop").touch()
        assert provider.wait(timeout=10) == 0

    with TestClient(_open_runtime(tmp_path, config)) as fresh_reader:
        report = fresh_reader.get(f"/api/v1/control/jobs/{job_id}")
        assert report.status_code == 200, report.text
        visible = report.json()
    reconciled = ledger.resolve_compute(event_id)
    assert reconciled is not None and reconciled.provider_dispatch == reserved.provider_dispatch
    ledger_state = ledger.snapshot()
    progress = visible["progress"]
    assert _job_row(tmp_path, job_id) == (2, None), visible
    reserve_balance = ledger_state.state.reserved.get(budget_key, Decimal(0))
    if case == "exact":
        assert visible["state"] == "completed", visible
        assert reconciled.status == "settled" and reconciled.actual_amount == _CHARGE
        assert reconciled.reconciled_control_job_attempt == 2
        assert ledger_state.spend_receipts[event_id].amount == _CHARGE and reserve_balance == 0
        assert progress["methodjob_compute_cost_projection_status"] == "reconciled", progress
        [charge] = progress["methodjob_compute_cost_events"]
        assert charge["event_id"] == event_id and Decimal(charge["amount_usd"]) == _CHARGE
        assert charge["control_job_attempt"] == 1 and charge["reconciled_control_job_attempt"] == 2
        assert Decimal(progress["methodjob_compute_cost_total_usd"]) == _CHARGE
    else:
        assert visible["state"] == "failed", visible
        assert reconciled.status == "unknown" and reconciled.actual_amount is None
        assert reconciled.reconciled_control_job_attempt is None and reserve_balance == _CHARGE
        assert event_id not in ledger_state.spend_receipts
        assert not progress.get("methodjob_compute_cost_events")
    (tmp_path / "witness.json").write_text(
        json.dumps(
            {
                "case": case,
                "control_job_id": job_id,
                "run_id": run_id,
                "provider_pid": provider.pid,
                "original_worker_pid": original.pid,
                "successor_worker_pid": successor.pid,
                "worker_exit": -signal.SIGKILL,
                "physical_provider_executions": len(after["executions"]),
                "provider_charges": len(after["charges"]),
                "provider_deliveries": len(after["deliveries"]),
                "provider_receipt": receipt.model_dump(mode="json"),
                "reservation_before": reserved.model_dump(mode="json"),
                "reservation_after": reconciled.model_dump(mode="json"),
                "reserved_usd_before": str(reserved_before),
                "reserved_usd_after": str(reserve_balance),
                "runtime_spend_rows_for_event": int(event_id in ledger_state.spend_receipts),
                "api_state": visible["state"],
                "control_store_attempt": _job_row(tmp_path, job_id)[0],
                "api_cost_progress": {
                    key: value
                    for key, value in progress.items()
                    if key.startswith("methodjob_compute_cost")
                },
            },
            indent=2,
            sort_keys=True,
        ),
        encoding="utf-8",
    )


if __name__ == "__main__":
    _child(Path(sys.argv[1]), sys.argv[2])
