"""Runtime-selected SQLite admission over the real loopback REST connector."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

import pytest

from polisyos.core.security.cell import CellSpec, CellTier
from polisyos.core.security.identity import PolicyOSRole
from polisyos.fabric.connectors import ConnectionConfig, GenericRESTConnector
from polisyos.fabric.connectors.profiles.registry import SourceProfileRegistry
from polisyos.fabric.connectors.registry import ConnectorRegistry
from polisyos.runtime.http.services.control.rest_ingestion_budget import (
    RESTIngestionHostProfile,
    bootstrap_rest_ingestion_physical_attempt_store,
)
from polisyos.scientist.orchestration import engine as engine_facade
from polisyos.scientist.orchestration.engine import IndexedPhysicalAttemptStore
from polisyos.scientist.orchestration.engine.budget import BudgetLimit, BudgetState
from polisyos.scientist.orchestration.engine.budget_ledger import (
    BudgetLedgerPhysicalAttemptPolicy,
    FileBudgetLedger,
)
from tests.unit.runtime.http.test_runtime_api_authz import (
    _AllowOPA,
    _build_secure_client,
    _claims,
    _fixture_bearer,
    _install_bound_test_step_up,
)

_BACKEND_ENV = "POLICYOS_REST_INGESTION_PHYSICAL_ATTEMPT_BACKEND"
_INITIALIZE_ENV = "POLICYOS_REST_INGESTION_PHYSICAL_ATTEMPT_STORE_INITIALIZE"
_CONNECTOR_ID = GenericRESTConnector.connector_id
_DATASET_ID = "d50-local-rows"


@pytest.fixture(autouse=True)
def _isolated_registry_and_explicit_sqlite_bootstrap(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    ConnectorRegistry.reset_instance()
    SourceProfileRegistry.reset_instance()
    monkeypatch.setenv(_BACKEND_ENV, "sqlite_indexed_v1")
    monkeypatch.setenv(_INITIALIZE_ENV, "1")
    yield
    ConnectorRegistry.reset_instance()
    SourceProfileRegistry.reset_instance()


@contextmanager
def _loopback_rest_endpoint() -> Iterator[tuple[str, list[tuple[str, int]]]]:
    """Serve one mixed health result and successful data locally, with no internet."""
    requests: list[tuple[str, int]] = []
    lock = threading.Lock()
    health_calls = 0

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - stdlib handler contract
            nonlocal health_calls
            is_health = not urlsplit(self.path).query
            with lock:
                if is_health:
                    health_calls += 1
                    status = 503 if health_calls == 1 else 200
                else:
                    status = 200
                requests.append((self.path, status))
            payload = (
                b'{"health":"temporary failure"}'
                if status == 503
                else b'{"data":[{"id":"local-1","value":7}]}'
            )
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, name="d50-local-rest", daemon=True)
    thread.start()
    host, port = cast("tuple[str, int]", server.server_address)
    try:
        yield f"http://{host}:{port}/api", requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _secure_client(runtime_api_env: dict[str, object], *, case: str, cell_spec: CellSpec):
    bearer = _fixture_bearer(f"d50-rest-{case}")
    tenant_id = cast("str", runtime_api_env["tenant_a"])
    client, cell, _provider = _build_secure_client(
        runtime_api_env,
        opa_client=_AllowOPA(),
        claims_by_token={
            bearer: _claims(
                tenant_id=tenant_id,
                cell_id=cell_spec.cell_id,
                jti=f"jwt-d50-rest-{case}",
                roles=frozenset({PolicyOSRole.ANALYST}),
            )
        },
        raise_server_exceptions=False,
        cell_spec=cell_spec,
    )
    return client, bearer, cell


def _request_headers(
    client: Any, runtime_api_env: dict[str, object], bearer: str
) -> dict[str, str]:
    step_up = f"{_install_bound_test_step_up(client)}-{bearer}"
    return {
        "Authorization": f"Bearer {bearer}",
        "X-Tenant-ID": str(runtime_api_env["tenant_a"]),
        "X-PolicyOS-Step-Up": step_up,
        "Idempotency-Key": "d50-replay-after-runtime-restart",
    }


def test_sqlite_backend_requires_explicit_initial_provision_and_keeps_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "IndexedPhysicalAttemptStore" in engine_facade.__all__
    ledger_path = tmp_path / ".runtime" / "llm-cost-ledger.json"
    ledger_path.parent.mkdir(parents=True)
    monkeypatch.delenv(_INITIALIZE_ENV, raising=False)

    with pytest.raises(ValueError, match="rest_ingestion_indexed_store_initial_provision_required"):
        bootstrap_rest_ingestion_physical_attempt_store(ledger_path, backend="sqlite_indexed_v1")

    sidecar = IndexedPhysicalAttemptStore.path_for_ledger(ledger_path)
    anchor = IndexedPhysicalAttemptStore.anchor_path_for_store(sidecar)
    selection = ledger_path.with_name(ledger_path.name + ".rest-physical.backend.json")
    assert not sidecar.exists()
    assert not anchor.exists()
    assert not selection.exists()

    monkeypatch.setenv(_INITIALIZE_ENV, "1")
    store = bootstrap_rest_ingestion_physical_attempt_store(
        ledger_path, backend="sqlite_indexed_v1"
    )
    assert store is not None
    assert sidecar.is_file()
    assert anchor.is_file()
    assert selection.is_file()
    assert selection.stat().st_mode & 0o077 == 0

    # A routine restart reopens the same owner even if the one-time flag is left set.
    reopened = bootstrap_rest_ingestion_physical_attempt_store(
        ledger_path, backend="sqlite_indexed_v1"
    )
    assert reopened is not None and reopened.path == store.path

    # The separate selector survives loss of both SQLite files and prevents reset.
    sidecar.unlink()
    anchor.unlink()
    with pytest.raises(ValueError, match="physical_attempt_store_missing_after_selection"):
        bootstrap_rest_ingestion_physical_attempt_store(ledger_path, backend="sqlite_indexed_v1")


def test_file_json_backend_remains_default_and_cannot_switch_silently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger_path = tmp_path / ".runtime" / "llm-cost-ledger.json"
    ledger_path.parent.mkdir(parents=True)
    monkeypatch.delenv(_BACKEND_ENV, raising=False)
    monkeypatch.delenv(_INITIALIZE_ENV, raising=False)

    assert RESTIngestionHostProfile.from_environment().physical_attempt_backend == "file_json_v1"
    assert (
        bootstrap_rest_ingestion_physical_attempt_store(ledger_path, backend="file_json_v1") is None
    )
    selection = ledger_path.with_name(ledger_path.name + ".rest-physical.backend.json")
    assert json.loads(selection.read_text(encoding="utf-8"))["backend"] == "file_json_v1"

    monkeypatch.setenv(_INITIALIZE_ENV, "1")
    with pytest.raises(ValueError, match="rest_ingestion_physical_backend_selection_conflict"):
        bootstrap_rest_ingestion_physical_attempt_store(ledger_path, backend="sqlite_indexed_v1")

    monkeypatch.delenv(_INITIALIZE_ENV, raising=False)
    marker_text = selection.read_text(encoding="utf-8")
    selection.write_text(
        marker_text.replace(
            '"backend":"file_json_v1"',
            '"backend":"file_json_v1","backend":"sqlite_indexed_v1"',
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="rest_ingestion_physical_backend_selection_invalid"):
        bootstrap_rest_ingestion_physical_attempt_store(ledger_path, backend="file_json_v1")


def test_sqlite_initial_provision_refuses_legacy_json_attempt_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger_path = tmp_path / ".runtime" / "llm-cost-ledger.json"
    ledger_path.parent.mkdir(parents=True)
    ledger = FileBudgetLedger(ledger_path)
    ledger.load_or_bootstrap(BudgetState(limits={"run": BudgetLimit(key="run", max_usd="1")}))
    ledger.open_physical_scope(
        BudgetLedgerPhysicalAttemptPolicy(
            scope_id="legacy-json-scope",
            max_attempts=2,
            deadline_utc=datetime.now(UTC) + timedelta(minutes=2),
            scope_binding_sha256="b" * 64,
        )
    )
    monkeypatch.setenv(_INITIALIZE_ENV, "1")

    with pytest.raises(
        ValueError, match="rest_ingestion_indexed_store_legacy_json_attempt_state_present"
    ):
        bootstrap_rest_ingestion_physical_attempt_store(ledger_path, backend="sqlite_indexed_v1")
    assert not IndexedPhysicalAttemptStore.path_for_ledger(ledger_path).exists()


def test_indexed_rest_ingestion_records_local_failures_and_replays_after_restart(
    runtime_api_env: dict[str, object],
) -> None:
    with _loopback_rest_endpoint() as (local_url, requests):
        registry = ConnectorRegistry.get_instance(bootstrap=False)
        registry.register(
            GenericRESTConnector,
            config=ConnectionConfig(url=local_url, max_retries=1, retry_delay_seconds=0),
        )
        request_body = {
            "datasets": [{"connector_id": _CONNECTOR_ID, "dataset_id": _DATASET_ID}],
            "source": "d50-local-rest",
            "license_name": "open",
        }
        selected_cell = CellSpec(
            tier=CellTier.SHARED,
            region="us-gov-west-1",
            max_tenants=50,
        )

        first_client, bearer, _cell = _secure_client(
            runtime_api_env, case="first", cell_spec=selected_cell
        )
        with first_client:
            first_headers = _request_headers(first_client, runtime_api_env, bearer)
            first_response = first_client.post(
                "/api/v1/control/data/ingest", json=request_body, headers=first_headers
            )
            assert first_response.status_code == 200, first_response.text
            first_payload = first_response.json()
            runtime_container = first_client.app.state.runtime_container
            budget = runtime_container.llm_producer_settlement_store
            store = budget.indexed_physical_attempt_store
            assert store is not None
            sidecar_path = store.path

        recorded_before_restart = list(requests)
        health_statuses = [
            status for path, status in recorded_before_restart if not urlsplit(path).query
        ]
        data_statuses = [status for path, status in recorded_before_restart if urlsplit(path).query]
        assert 503 in health_statuses and 200 in health_statuses
        assert data_statuses and set(data_statuses) == {200}

        with sqlite3.connect(sidecar_path) as connection:
            stored_attempts = [
                json.loads(row[0])
                for row in connection.execute(
                    "SELECT attempt_json FROM physical_attempts ORDER BY revision"
                )
            ]
        assert len(stored_attempts) == len(recorded_before_restart)
        assert {attempt["purpose"] for attempt in stored_attempts} == {"health", "data"}
        assert sum(attempt["purpose"] == "health" for attempt in stored_attempts) == len(
            health_statuses
        )
        assert sum(attempt["purpose"] == "data" for attempt in stored_attempts) == len(
            data_statuses
        )

        ConnectorRegistry.reset_instance()
        ConnectorRegistry.get_instance(bootstrap=False).register(
            GenericRESTConnector,
            config=ConnectionConfig(url=local_url, max_retries=1, retry_delay_seconds=0),
        )
        restarted_client, restarted_bearer, _restarted_cell = _secure_client(
            runtime_api_env, case="first", cell_spec=selected_cell
        )
        with restarted_client:
            replay_headers = _request_headers(restarted_client, runtime_api_env, restarted_bearer)
            replay_response = restarted_client.post(
                "/api/v1/control/data/ingest", json=request_body, headers=replay_headers
            )
            assert replay_response.status_code == 200, replay_response.text
            replay_payload = replay_response.json()

        first_payload.pop("meta", None)
        replay_payload.pop("meta", None)
        assert replay_payload == first_payload
        assert requests == recorded_before_restart
