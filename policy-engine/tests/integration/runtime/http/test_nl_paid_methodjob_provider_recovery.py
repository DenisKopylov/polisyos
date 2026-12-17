"""Recover an independent compute charge after the real Control worker loses its reply."""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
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
from polisyos.runtime.http.services.control.local_paid_methodjob import (
    LocalPaidMethodJobProfile,
    LocalPaidMethodJobWork,
)
from polisyos.scientist.methods.autotune.methodjob_provider import (
    LocalMethodJobProviderProfile,
    MethodJobProviderCall,
    SignedMethodJobProviderCharge,
)
from polisyos.scientist.methods.autotune.paid_methodjob import persist_local_methodjob_tariff
from polisyos.scientist.orchestration.engine.budget import BudgetLimit, BudgetState
from polisyos.scientist.orchestration.engine.budget_ledger import FileBudgetLedger
from polisyos.scientist.orchestration.engine.budget_middleware import BudgetMiddleware
from tests._helpers.candidate_cycle_source_profile import build_isolated_candidate_catalog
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


def _open_runtime(
    root: Path,
    config: dict[str, Any],
    *,
    receipt_view: str = "exact",
    credential: str | None = None,
) -> Any:
    from polisyos.runtime.http.app import create_runtime_api_app
    from polisyos.runtime.http.container import RuntimeContainerOverrides
    from polisyos.runtime.quality.substrate_registry import CatalogServingSourceSelection

    provider = _provider(root, config)
    if receipt_view == "expired":
        provider = replace(provider, receipt_retention_ns=1_000_000)
    if receipt_view == "missing":
        provider = replace(provider, receipt_view="missing")
    if receipt_view in {"changed", "changed_digest"}:
        provider = replace(provider, receipt_view=receipt_view)
    if credential is not None:
        provider = replace(provider, credential=credential)
    port = provider.port()
    if receipt_view == "missing_digest":

        def missing_digest(call: MethodJobProviderCall) -> SignedMethodJobProviderCharge | None:
            database = root / "provider" / "account.sqlite3"
            database_uri = f"{database.as_uri()}?mode=ro"
            with closing(sqlite3.connect(database_uri, uri=True)) as db:
                selected = db.execute(
                    "SELECT receipt FROM charges WHERE account_id = ? AND event_id = ?",
                    (provider.profile.account_id, call.event_id),
                ).fetchone()
            if selected is None:
                return None
            payload = json.loads(selected[0])
            del payload["charge"]["call"]["request_digest"]
            return SignedMethodJobProviderCharge.model_validate_json(json.dumps(payload))

        port = replace(port, receipt_for=missing_digest)
    if receipt_view == "invalid_signature":

        def invalid_signature(
            call: MethodJobProviderCall,
        ) -> SignedMethodJobProviderCharge | None:
            receipt = provider.receipt_for(call)
            if receipt is None:
                return None
            first = "0" if receipt.signature[0] != "0" else "1"
            return receipt.model_copy(update={"signature": first + receipt.signature[1:]})

        port = replace(port, receipt_for=invalid_signature)
    budget_keys = [f"nl-run:{run_id}" for run_id in config.get("run_ids", [config["run_id"]])]
    owner_limit = Decimal(config.get("owner_limit_usd", "1.00"))
    owner = BudgetMiddleware(
        BudgetState(limits={key: BudgetLimit(key=key, max_usd=owner_limit) for key in budget_keys}),
        ledger=FileBudgetLedger(root / "runtime-ledger.json"),
    )
    MethodRegistry.get_instance().register(_S05LocalScoreMethod, override=True)
    profile_options: dict[str, Any] = {}
    if (profile_rows := config.get("generic_profiles")) is not None:
        from polisyos.runtime.quality.generic_simulation_admission import (
            GenericCycleSimulationProfileV1,
        )

        profile_options = {
            "generic_cycle_simulation_profiles": tuple(
                GenericCycleSimulationProfileV1.model_validate_json(json.dumps(row))
                for row in profile_rows
            ),
            "generic_cycle_simulation_root_profile_id": config["generic_root_profile_id"],
        }
    return create_runtime_api_app(
        cas_root=Path(config["cas_root"]),
        core_runs_root=Path(config.get("core_runs_root", root / "core-runs")),
        repo_root=Path(config.get("repo_root", _REPO)),
        catalog_source_selection=(
            CatalogServingSourceSelection.model_validate_json(json.dumps(config["catalog"]))
            if "catalog" in config
            else None
        ),
        allow_fixture_identity=True,
        container_overrides=RuntimeContainerOverrides(
            llm_producer_settlement_store=owner,
            local_paid_methodjob_profile=LocalPaidMethodJobProfile(
                tenant_id=config["tenant_id"],
                cell_id=config["cell_id"],
                data_snapshot_ref=SelectedArtifactRef.model_validate(config["snapshot"]),
                work_ref=SelectedArtifactRef.model_validate(config["work"]),
                provider=port,
            ),
        ),
        **profile_options,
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
        cents_tariff = config.get("provider_tariff_cents")
        charge = Decimal(config.get("fixture_charge_usd", str(_CHARGE)))
        account_options: dict[str, Any] = {
            "account_limit": charge,
            "expected_charge": charge,
            "hold_first_ack": True,
        }
        if cents_tariff is not None:
            account_options = {
                "account_limit": Decimal(cents_tariff["account_limit"]) / Decimal(100),
                "hold_first_ack": False,
                "expected_charge": Decimal(cents_tariff["physical_execution_price"]) / Decimal(100),
                "initial_delivery_count": 2,
                "credentials": frozenset(config["contender_credentials"].values()),
            }
        serve_fixture_compute_account(
            root=root / "provider",
            cas_root=Path(config["cas_root"]),
            tenant_id=config["tenant_id"],
            cell_id=config["cell_id"],
            profile=_provider(root, config).profile,
            key=Ed25519PrivateKey.from_private_bytes((root / "provider" / "signer").read_bytes()),
            **account_options,
        )
        return
    _dispatch_worker(root, config, phase)


def _dispatch_worker(root: Path, config: dict[str, Any], phase: str) -> None:
    from polisyos.runtime.http.services.control_worker import ControlWorker

    app = _open_runtime(
        root,
        config,
        receipt_view=phase.removeprefix("worker-"),
        credential=config.get("contender_credentials", {}).get(phase),
    )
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


def _prepare_fixture(
    root: Path,
    *,
    run_id: str,
    charge_usd: Decimal = _CHARGE,
    run_budget_usd: Decimal | None = None,
    selected_source: tuple[Path, str, str, SelectedArtifactRef] | None = None,
) -> tuple[dict[str, Any], Path]:
    catalog = None
    if selected_source is None:
        selected_source = _make_fixture_snapshot(root)
        catalog = build_isolated_candidate_catalog(root).model_dump(mode="json")
    cas_root, tenant_id, cell_id, snapshot = selected_source
    store = FileSystemCAS(cas_root, tenant_id=tenant_id, cell_id=cell_id, ownership_enforced=True)
    return _prepare_paid_source_fixture(
        root, store, tenant_id, cell_id, snapshot, run_id, charge_usd, run_budget_usd, catalog
    )


def _make_fixture_snapshot(root: Path) -> tuple[Path, str, str, SelectedArtifactRef]:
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
    return cas_root, tenant_id, cell_id, snapshot


def _prepare_paid_source_fixture(
    root: Path,
    store: FileSystemCAS,
    tenant_id: str,
    cell_id: str,
    snapshot: SelectedArtifactRef,
    run_id: str,
    charge_usd: Decimal,
    run_budget_usd: Decimal | None,
    catalog: dict[str, Any] | None,
) -> tuple[dict[str, Any], Path]:
    method_inputs, tariff_ref = _method_inputs(store, tenant_id=tenant_id, cell_id=cell_id)
    spec = method_inputs["spec"]
    if charge_usd != _CHARGE:
        tariff_ref = persist_local_methodjob_tariff(
            store,
            tariff_id="tests-s05-local-cents-per-execution",
            method_fqn=spec.method_fqn,
            fixed_charge_usd=charge_usd,
        )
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
        "cas_root": str(store.root),
        "tenant_id": tenant_id,
        "cell_id": cell_id,
        "snapshot": snapshot.model_dump(mode="json"),
        "work": work_ref.model_dump(mode="json"),
        "provider": profile.model_dump(mode="json"),
        "run_id": run_id,
        "fixture_charge_usd": str(charge_usd),
    }
    if catalog is not None:
        config["catalog"] = catalog
    if run_budget_usd is not None:
        config["run_budget_usd"] = str(run_budget_usd)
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


def _configure_runtime(root: Path, monkeypatch: pytest.MonkeyPatch, api_key: str) -> None:
    for key, value in {
        "PYTHONPATH": os.pathsep.join(map(str, (_REPO / "src", _REPO, _REPO / "tests"))),
        "POLISYOS_EXECUTION_PROFILE": "dev",
        "POLISYOS_CONTROL_WORKER_BACKEND": "external",
        "POLISYOS_CONTROL_STATE_STORE_BACKEND": "sqlite",
        "POLISYOS_CONTROL_SQLITE_PATH": str(root / "jobs.sqlite3"),
        "POLISYOS_RESEARCH_ALLOW_LOCAL_CONTROL_PLANE": "1",
        "POLISYOS_LLM_SIMULATION_MODE": "1",
        "POLISYOS_LLM_GATEWAY_BASE_URL": "http://127.0.0.1:1/v1",
        "POLISYOS_LLM_GATEWAY_API_KEY": api_key,
        "POLISYOS_CACHE_HOME": str(root / "cache"),
    }.items():
        monkeypatch.setenv(key, value)


def _launch(client: TestClient, config: dict[str, Any]) -> str:
    payload = {
        "request": "Analyze a small-business liquidity support policy.",
        "llm_model": "simulated-qwen",
        "max_iterations": 1,
        "data_source": {"data_snapshot_ref": config["snapshot"]},
    }
    if "run_budget_usd" in config:
        payload["run_budget_usd"] = config["run_budget_usd"]
    launched = client.post(
        "/api/v1/control/runs/nl",
        headers={"Idempotency-Key": uuid.uuid4().hex},
        json=payload,
    )
    assert launched.status_code == 200, launched.text
    return launched.json()["job_id"]


@pytest.mark.parametrize(
    "case",
    [
        "exact",
        "missing",
        "expired",
        "changed",
        "changed_digest",
        "invalid_signature",
        "missing_digest",
    ],
)
def test_ordinary_nl_worker_reconciles_independent_charge_after_sigkill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    from polisyos.core.run import context as run_context

    run_id = str(uuid.uuid4())
    _configure_runtime(tmp_path, monkeypatch, "local-simulated-only")
    config, provider_dir = _prepare_fixture(tmp_path, run_id=run_id, run_budget_usd=Decimal("0.15"))
    with TestClient(_open_runtime(tmp_path, config)) as client, monkeypatch.context() as patch:
        patch.setattr(run_context, "new_run_id", lambda: run_id)
        job_id = _launch(client, config)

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
        assert reserved.request_limit_usd == Decimal(config["run_budget_usd"])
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
        if case in {"changed", "changed_digest"}:
            field = "attempt" if case == "changed" else "digest"
            changed = SignedMethodJobProviderCharge.model_validate_json(
                (provider_dir / f"wrong-{field}-receipt.json").read_bytes()
            )
            changed.require_verified(provider_profile, changed.charge.call)
            if case == "changed":
                assert changed.charge.call == call.model_copy(update={"control_job_attempt": 2})
            else:
                other_digest = changed.charge.call.request_digest
                assert other_digest != call.request_digest
                assert changed.charge.call == call.model_copy(
                    update={"request_digest": other_digest}
                )
            assert changed.charge == receipt.charge.model_copy(update={"call": changed.charge.call})

        def lease_expired() -> bool:
            _, lease = _job_row(tmp_path, job_id)
            return bool(lease and datetime.fromisoformat(lease) <= datetime.now(UTC))

        wait_for_local_provider(lease_expired, what="original worker lease expiration")
        if case == "expired":
            # Only provider readback expires. The original charge remains in its account.
            current = _provider(tmp_path, config)
            assert current.receipt_for(call) == receipt
            expired = replace(current, receipt_retention_ns=1_000_000)
            assert expired.receipt_for(call) is None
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
    assert reconciled.request_limit_usd == reserved.request_limit_usd
    assert reconciled.request_digest == reserved.request_digest
    ledger_state = ledger.snapshot()
    progress = visible["progress"]
    assert _job_row(tmp_path, job_id) == (2, None), visible
    reserve_balance = ledger_state.state.reserved.get(budget_key, Decimal(0))
    if case == "exact":
        assert visible["state"] == "completed", visible
        assert progress["candidate_proposal_ref"] and progress["status"] == "candidate_limited"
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
        assert visible["error_message"] == "methodjob_provider_outcome_unresolved"
        assert reconciled.status == "unknown" and reconciled.actual_amount is None
        assert reconciled.reconciled_control_job_attempt is None and reserve_balance == _CHARGE
        assert event_id not in ledger_state.spend_receipts
        assert not progress.get("methodjob_compute_cost_events")
        assert not progress.get("candidate_proposal_ref")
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
                "declared_run_limit_usd": config["run_budget_usd"],
                "api_error_message": visible["error_message"],
                "runtime_spend_rows_for_event": int(event_id in ledger_state.spend_receipts),
                "api_state": visible["state"],
                "api_candidate_status": progress.get("status"),
                "api_candidate_proposal_ref": progress.get("candidate_proposal_ref"),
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


def test_ordinary_nl_refuses_provider_before_dispatch_beyond_request_ceiling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The signed calculator's tariff must fit even when owner headroom is larger."""
    from polisyos.core.run import context as run_context

    run_id = str(uuid.uuid4())
    _configure_runtime(tmp_path, monkeypatch, "local-simulated-only")
    config, provider_dir = _prepare_fixture(
        tmp_path, run_id=run_id, run_budget_usd=Decimal("0.124")
    )
    with TestClient(_open_runtime(tmp_path, config)) as client, monkeypatch.context() as patch:
        patch.setattr(run_context, "new_run_id", lambda: run_id)
        job_id = _launch(client, config)

    with _process(tmp_path, "provider") as provider:
        wait_for_local_provider(
            lambda: (provider_dir / "ready").exists() or provider.poll() is not None,
            what="provider readiness",
        )
        assert provider.poll() is None, (tmp_path / "provider.log").read_text()
        with _process(tmp_path, "worker-capped") as worker:
            assert worker.wait(timeout=130) == 0, (tmp_path / "worker-capped.log").read_text()
        assert _provider_counts(provider_dir) == {"executions": [], "charges": [], "deliveries": []}
        assert not tuple((provider_dir / "requests").glob("*.json"))
        (provider_dir / "stop").touch()
        assert provider.wait(timeout=10) == 0
    with TestClient(_open_runtime(tmp_path, config)) as reader:
        report = reader.get(f"/api/v1/control/jobs/{job_id}")
    assert report.status_code == 200, report.text
    visible = report.json()
    assert (
        visible["state"] == "failed"
        and visible["error_message"] == "compute_request_budget_exhausted"
    )
    ledger = FileBudgetLedger(tmp_path / "runtime-ledger.json").snapshot()
    budget_key = f"nl-run:{run_id}"
    assert not ledger.compute_reservations
    assert ledger.state.limits[budget_key].max_usd == Decimal("1")
    assert ledger.state.reserved.get(budget_key, Decimal(0)) == 0
    assert ledger.state.spent.get(budget_key, Decimal(0)) == 0
    (tmp_path / "capped-witness.json").write_text(
        json.dumps(
            {
                "api_state": visible["state"],
                "api_error_message": visible["error_message"],
                "declared_run_limit_usd": config["run_budget_usd"],
                "configured_owner_limit_usd": str(ledger.state.limits[budget_key].max_usd),
                "provider_tariff_usd": str(_CHARGE),
                "provider_counts": _provider_counts(provider_dir),
                "runtime_reservations": len(ledger.compute_reservations),
            },
            indent=2,
            sort_keys=True,
        ),
        encoding="utf-8",
    )


def test_concurrent_control_workers_share_one_provider_account_under_cents_tariff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Use the independently issued cents tariff before two Control workers compete."""
    from polisyos.core.run import context as run_context

    api_key = f"local-gateway-{uuid.uuid4().hex}"
    credentials = {f"worker-race-{label}": f"private-{uuid.uuid4().hex}" for label in ("a", "b")}
    _configure_runtime(tmp_path, monkeypatch, api_key)
    run_ids = [str(uuid.uuid4()), str(uuid.uuid4())]
    # The Runtime owner's selected tariff is USD. The independent provider uses cents.
    runtime_charge = Decimal("0.09")
    config, provider_dir = _prepare_fixture(tmp_path, run_id=run_ids[0], charge_usd=runtime_charge)
    config.update(
        run_ids=run_ids,
        provider_tariff_cents={"physical_execution_price": 9, "account_limit": 9},
        contender_credentials=credentials,
    )
    (tmp_path / "fixture.json").write_text(json.dumps(config), encoding="utf-8")
    provider_started_at = time.monotonic()
    with _process(tmp_path, "provider") as provider:
        with TestClient(_open_runtime(tmp_path, config)) as client:
            job_ids = []
            for run_id in run_ids:
                with monkeypatch.context() as patch:
                    patch.setattr(run_context, "new_run_id", lambda run_id=run_id: run_id)
                    job_ids.append(_launch(client, config))
        assert len(set(job_ids)) == 2
        wait_for_local_provider(
            lambda: (provider_dir / "ready").exists() or provider.poll() is not None,
            what="independent account readiness",
            timeout_s=180,
        )
        assert provider.poll() is None, (tmp_path / "provider.log").read_text()
        provider_startup_and_queue_s = time.monotonic() - provider_started_at
        try:
            with ThreadPoolExecutor(max_workers=2) as workers:
                contenders = [
                    workers.submit(_dispatch_worker, tmp_path, config, label)
                    for label in credentials
                ]
                # The independent provider does not reply until both workers have dispatched.
                wait_for_local_provider(
                    lambda: len(list((provider_dir / "requests").glob("*.json"))) >= 2
                    or any(contender.done() for contender in contenders),
                    what="two concurrent provider dispatches",
                    timeout_s=180,
                )
                assert len(list((provider_dir / "requests").glob("*.json"))) == 2, [
                    contender.exception() for contender in contenders if contender.done()
                ]
                for contender in contenders:
                    contender.result(timeout=130)
        finally:
            (provider_dir / "stop").touch()
        assert provider.wait(timeout=10) == 0
    jobs_database = tmp_path / "jobs.sqlite3"
    with closing(sqlite3.connect(f"{jobs_database.as_uri()}?mode=ro", uri=True)) as db:
        worker_bindings = db.execute(
            """
            SELECT job_id, json_extract(payload_json, '$.lease_owner')
            FROM control_job_events
            WHERE event_type = 'job_running' AND job_id IN (?, ?)
            """,
            job_ids,
        ).fetchall()
    assert {job for job, _worker in worker_bindings} == set(job_ids)
    assert {worker for _job, worker in worker_bindings} == {
        f"local-provider-{phase}" for phase in credentials
    }
    assert provider.pid != os.getpid()

    # Read the independent book with its owner stopped, then use the normal Runtime reader.
    book = _provider_counts(provider_dir)
    [(charged_event, charged_amount, signed)] = book["charges"]
    assert book["executions"] == [(charged_event,)]
    assert Counter(row[3] for row in book["deliveries"]) == {"charged": 1, "budget_refused": 1}
    assert {row[1] for row in book["deliveries"]} == set(credentials.values())
    booked = SignedMethodJobProviderCharge.model_validate_json(signed)
    booked.require_verified(_provider(tmp_path, config).profile, booked.charge.call)
    assert booked.charge.call.event_id == charged_event
    assert booked.charge.call.charge_usd == Decimal(charged_amount) == runtime_charge
    with TestClient(_open_runtime(tmp_path, config)) as reader:
        views = [reader.get(f"/api/v1/control/jobs/{job_id}") for job_id in job_ids]
        assert all(view.status_code == 200 for view in views)
    reports = {view.json()["state"]: view.json()["progress"] for view in views}
    assert set(reports) == {"completed", "failed"}
    [event] = reports["completed"]["methodjob_compute_cost_events"]
    assert event["event_id"] == charged_event and Decimal(event["amount_usd"]) == runtime_charge
    assert not reports["failed"].get("methodjob_compute_cost_events")
    ledger = FileBudgetLedger(tmp_path / "runtime-ledger.json").snapshot()
    assert set(ledger.spend_receipts) >= {charged_event}
    assert ledger.spend_receipts[charged_event].amount == runtime_charge
    assert Counter(item.status for item in ledger.compute_reservations.values()) == {
        "settled": 1,
        "unknown": 1,
    }
    [held] = [item for item in ledger.compute_reservations.values() if item.status == "unknown"]
    assert held.event_id not in ledger.spend_receipts
    assert ledger.state.reserved[held.key] == runtime_charge
    assert [_job_row(tmp_path, job_id) for job_id in job_ids] == [(1, None), (1, None)]

    traces = sorted((tmp_path / "core-runs").rglob("trace.jsonl"))
    assert traces
    public_observations = [
        *(view.content for view in views),
        *(trace.read_bytes() for trace in traces),
    ]
    assert all(
        secret.encode() not in observation
        for secret in (api_key, *credentials.values())
        for observation in public_observations
    )
    (tmp_path / "v32-account-race-witness.json").write_text(
        json.dumps(
            {
                "provider_pid": provider.pid,
                "provider_startup_and_queue_s": round(provider_startup_and_queue_s, 3),
                "worker_job_bindings": sorted(worker_bindings),
                "simultaneous_provider_dispatches": len(book["deliveries"]),
                "provider_tariff_cents": config["provider_tariff_cents"],
                "physical_executions": len(book["executions"]),
                "recorded_charge_usd": charged_amount,
                "verified_independent_transaction": booked.charge.transaction_id,
                "api_states": sorted(reports),
                "api_cost_event": event,
                "unresolved_reserved_usd": str(ledger.state.reserved[held.key]),
                "traces_checked_for_credentials": len(traces),
            },
            indent=2,
        ),
        encoding="utf-8",
    )


if __name__ == "__main__":
    _child(Path(sys.argv[1]), sys.argv[2])
