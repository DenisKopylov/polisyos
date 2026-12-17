"""Real-PostgreSQL proofs for DS20 durable authorization state."""

from __future__ import annotations

import importlib
import json
import os
import threading
import time
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, nullcontext
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

import pytest

from polisyos.core.artifacts.manifest import SchemaInfo
from polisyos.core.artifacts.ownership import ArtifactOwnershipError
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.artifacts.write_contract import ArtifactWriteOptions
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts.runtime import ScenarioManifest
from polisyos.core.security import tenant_scope
from polisyos.core.security.cell import CellSpec, CellTier
from polisyos.runtime.http.errors import RuntimeHTTPError
from polisyos.runtime.http.services.control_plane_store import ControlPlaneStore
from tests.unit.runtime.http import test_control_plane_store_evaluation_frontier as frontier_helpers

if TYPE_CHECKING:
    from pathlib import Path

_REPRO_COMMAND = (
    "POLISYOS_DS9_REQUIRE_PG=1 POLISYOS_TEST_PG_DSN='postgresql://...' "
    "uv run --extra test --extra runtime --extra multi-tenant pytest -q "
    "tests/unit/runtime/http/test_runtime_postgres_linearizability.py"
)


@pytest.fixture
def postgres_dsn() -> Iterator[str]:
    """Provision an isolated schema on an explicit real PostgreSQL endpoint."""
    require_ds9_pg = os.getenv("POLISYOS_DS9_REQUIRE_PG", "").strip() == "1"

    def _blocked(reason: str) -> None:
        message = f"DS9-PG-PROOF-NONRECEIPT: {reason}; {_REPRO_COMMAND}"
        if require_ds9_pg:
            pytest.fail(message, pytrace=False)
        pytest.skip(f"environment_blocked: {reason}; {_REPRO_COMMAND}")

    dsn = os.getenv("POLISYOS_TEST_PG_DSN", "").strip()
    if not dsn:
        _blocked("POLISYOS_TEST_PG_DSN is absent")
    try:
        psycopg = importlib.import_module("psycopg")
    except ModuleNotFoundError:
        _blocked("psycopg is unavailable")
    from tests._helpers.runtime_http import isolated_postgres_schema_dsn

    with ExitStack() as stack:
        try:
            _schema, isolated_dsn = stack.enter_context(
                isolated_postgres_schema_dsn(dsn, schema_prefix="ds20b")
            )
        except (psycopg.Error, RuntimeError):
            _blocked("PostgreSQL connection/schema provisioning failed")
        yield isolated_dsn


def _configure_postgres_runtime(monkeypatch: pytest.MonkeyPatch, *, dsn: str) -> None:
    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    monkeypatch.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "postgres")
    monkeypatch.setenv("POLISYOS_CONTROL_POSTGRES_DSN", dsn)


def _scenario_quantity(pg_catalog_runtime_api_env: dict[str, Any]) -> dict[str, Any]:
    from tests.unit.runtime.http.test_runtime_api_authz import _AllowOPA, _fixture_bearer

    # Use an authenticated reader in the registered cell, separately from the
    # policy recorder/barrier clients that issue the mutation.
    suffix = uuid.uuid4().hex
    bearer = _fixture_bearer(f"postgres-quantity-reader-{suffix}")
    with _authenticated_client(
        pg_catalog_runtime_api_env,
        opa_client=_AllowOPA(),
        bearer=bearer,
        jti=f"jwt-postgres-quantity-reader-{suffix}",
    ) as reader:
        response = reader.get(
            f"/api/v1/runs/{pg_catalog_runtime_api_env['core_run_id']}/quantities",
            headers=_authorization_headers(pg_catalog_runtime_api_env, bearer=bearer),
        )
    assert response.status_code == 200, response.text
    return next(
        item for item in response.json()["quantities"] if item["metric_id"] == "policy_cost"
    )


def _authenticated_client(
    pg_catalog_runtime_api_env: dict[str, Any],
    *,
    opa_client: Any,
    bearer: str,
    jti: str,
    cell_spec: CellSpec | None = None,
):
    from tests.unit.runtime.http.test_runtime_api_authz import _build_secure_client, _claims

    client, cell, provider = _build_secure_client(
        pg_catalog_runtime_api_env,
        opa_client=opa_client,
        claims_by_token={},
        raise_server_exceptions=False,
        cell_spec=cell_spec,
    )
    provider.put_claim(
        bearer,
        _claims(
            tenant_id=pg_catalog_runtime_api_env["tenant_a"],
            cell_id=cell.cell_id,
            jti=jti,
        ),
    )
    return client


def _authorization_headers(
    pg_catalog_runtime_api_env: dict[str, Any], *, bearer: str
) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {bearer}",
        "X-Tenant-ID": pg_catalog_runtime_api_env["tenant_a"],
    }


def _scenario_head_store(client: Any) -> ControlPlaneStore:
    app = cast("Any", client.app)
    return cast("ControlPlaneStore", app.state._control_service.scenario_head_store)


def test_postgres_step_up_one_use_has_exactly_one_winner_across_store_instances(
    postgres_dsn: str,
    tmp_path: Path,
) -> None:
    """Prove one assertion cannot be consumed twice by separate PostgreSQL stores."""
    stores = (
        ControlPlaneStore(
            backend="postgres",
            sqlite_path=tmp_path / "unused-first.sqlite3",
            postgres_dsn=postgres_dsn,
        ),
        ControlPlaneStore(
            backend="postgres",
            sqlite_path=tmp_path / "unused-second.sqlite3",
            postgres_dsn=postgres_dsn,
        ),
    )
    assert all(store.backend == "postgres" for store in stores)
    assertion_id = f"ds20b-postgres-step-up-{uuid.uuid4().hex}"
    expires_at = int(time.time()) + 60
    barrier = threading.Barrier(2)

    def _consume(store: ControlPlaneStore) -> bool:
        barrier.wait(timeout=10)
        return store.consume_step_up_assertion(
            assertion_id=assertion_id,
            expires_at=expires_at,
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = tuple(executor.map(_consume, stores))

    assert sorted(outcomes) == [False, True]


def test_human_decision_concurrent_reservation_has_one_postgres_winner(
    postgres_dsn: str,
    tmp_path: Path,
) -> None:
    """The reservation CAS remains linearizable across PostgreSQL connections."""

    stores = (
        ControlPlaneStore(
            backend="postgres",
            sqlite_path=tmp_path / "unused-human-decision-first.sqlite3",
            postgres_dsn=postgres_dsn,
        ),
        ControlPlaneStore(
            backend="postgres",
            sqlite_path=tmp_path / "unused-human-decision-second.sqlite3",
            postgres_dsn=postgres_dsn,
        ),
    )
    barrier = threading.Barrier(2)
    now = datetime(2026, 8, 24, 12, tzinfo=UTC)

    def _reserve(index: int):
        barrier.wait(timeout=10)
        return stores[index].reserve_human_decision_action(
            tenant_id="tenant-postgres",
            governed_action_key="sha256:" + "9" * 64,
            reservation_id=f"postgres-reservation-{uuid.uuid4().hex}",
            binding_sha256="sha256:" + "8" * 64,
            now=now,
            lease_seconds=30,
            record_valid_until=now + timedelta(hours=1),
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = tuple(executor.map(_reserve, range(2)))

    assert sorted(result.acquired for result in results) == [False, True]
    losing = next(result for result in results if not result.acquired)
    assert losing.issue_code == "DS9-OVERLAPPING-REISSUE"


def test_human_decision_later_generation_postgres_loser_returns_typed_overlap(
    postgres_dsn: str,
    tmp_path: Path,
) -> None:
    """Two writers racing for v2 produce one winner and one typed loser."""

    stores = (
        ControlPlaneStore(
            backend="postgres",
            sqlite_path=tmp_path / "unused-human-decision-v2-first.sqlite3",
            postgres_dsn=postgres_dsn,
        ),
        ControlPlaneStore(
            backend="postgres",
            sqlite_path=tmp_path / "unused-human-decision-v2-second.sqlite3",
            postgres_dsn=postgres_dsn,
        ),
    )
    started_at = datetime(2026, 8, 24, 12, tzinfo=UTC)
    governed_action_key = "sha256:" + "7" * 64
    binding_sha256 = "sha256:" + "6" * 64
    first = stores[0].reserve_human_decision_action(
        tenant_id="tenant-postgres",
        governed_action_key=governed_action_key,
        reservation_id="postgres-generation-1",
        binding_sha256=binding_sha256,
        now=started_at,
        lease_seconds=1,
        record_valid_until=started_at + timedelta(hours=1),
    )
    assert first.acquired is True
    recovery = stores[0].reserve_human_decision_action(
        tenant_id="tenant-postgres",
        governed_action_key=governed_action_key,
        reservation_id="postgres-generation-1-retry",
        binding_sha256=binding_sha256,
        now=started_at + timedelta(seconds=2),
        lease_seconds=1,
        record_valid_until=started_at + timedelta(hours=1),
    )
    assert recovery.acquired is False
    assert recovery.issue_code == "DS9-RESERVATION-RECOVERY-REQUIRED"
    reconciled = stores[0]._reconcile_empty_human_decision_reservation(
        tenant_id="tenant-postgres",
        governed_action_key=governed_action_key,
        reservation_id=first.reservation.reservation_id,
        reservation_version=first.reservation.reservation_version,
        reconciled_at=started_at + timedelta(seconds=3),
    )
    assert reconciled.state == "reconciled_empty"
    barrier = threading.Barrier(2)

    def _reserve_generation_2(index: int):
        barrier.wait(timeout=10)
        return stores[index].reserve_human_decision_action(
            tenant_id="tenant-postgres",
            governed_action_key=governed_action_key,
            reservation_id=f"postgres-generation-2-{index}",
            binding_sha256=binding_sha256,
            now=started_at + timedelta(seconds=4),
            lease_seconds=30,
            record_valid_until=started_at + timedelta(hours=1),
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = tuple(executor.map(_reserve_generation_2, range(2)))

    assert sorted(result.acquired for result in results) == [False, True]
    winner = next(result for result in results if result.acquired)
    loser = next(result for result in results if not result.acquired)
    assert winner.reservation.reservation_version == 2
    assert loser.issue_code == "DS9-OVERLAPPING-REISSUE"
    assert loser.reservation.reservation_version == 2
    assert loser.reservation.reservation_id == winner.reservation.reservation_id


def test_postgres_scenario_cas_two_apps_allows_one_mutation_and_one_conflict(
    postgres_dsn: str,
    pg_catalog_runtime_api_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prove two runtime apps cannot both claim the same scenario revision."""
    from tests.unit.runtime.http.test_runtime_api_authz import (
        _BarrierOPA,
        _fixture_bearer,
        _scenario_create_body,
    )

    _configure_postgres_runtime(monkeypatch, dsn=postgres_dsn)
    barrier = threading.Barrier(2)
    first_opa = _BarrierOPA(barrier)
    second_opa = _BarrierOPA(barrier)
    suffix = uuid.uuid4().hex
    bearer = _fixture_bearer(f"postgres-scenario-race-{suffix}")
    cell_spec = pg_catalog_runtime_api_env["test_registered_cell"]
    first_client = _authenticated_client(
        pg_catalog_runtime_api_env,
        opa_client=first_opa,
        bearer=bearer,
        jti=f"jwt-postgres-scenario-race-first-{suffix}",
        cell_spec=cell_spec,
    )
    second_client = _authenticated_client(
        pg_catalog_runtime_api_env,
        opa_client=second_opa,
        bearer=bearer,
        jti=f"jwt-postgres-scenario-race-second-{suffix}",
        cell_spec=cell_spec,
    )
    quantity = _scenario_quantity(pg_catalog_runtime_api_env)
    scenario_id = f"scn_ds20b_pg_race_{suffix}"
    first_body = _scenario_create_body(scenario_id=scenario_id, quantity=quantity)
    first_body["policy_question"] = "First PostgreSQL contender"
    second_body = _scenario_create_body(scenario_id=scenario_id, quantity=quantity)
    second_body["policy_question"] = "Second PostgreSQL contender"
    path = f"/api/v1/runs/{pg_catalog_runtime_api_env['core_run_id']}/scenarios"
    headers = _authorization_headers(pg_catalog_runtime_api_env, bearer=bearer)

    def _post(client: Any, body: dict[str, Any]):
        return client.post(path, headers=headers, json=body)

    with first_client, second_client:
        stores = (
            _scenario_head_store(first_client),
            _scenario_head_store(second_client),
        )
        assert all(store.backend == "postgres" for store in stores)
        with ThreadPoolExecutor(max_workers=2) as executor:
            responses = tuple(
                executor.map(
                    lambda contender: _post(*contender),
                    ((first_client, first_body), (second_client, second_body)),
                )
            )
        heads = tuple(store.get_scenario_head(scenario_id) for store in stores)

    assert sorted(response.status_code for response in responses) == [200, 409]
    winner = next(response for response in responses if response.status_code == 200)
    loser = next(response for response in responses if response.status_code == 409)
    assert loser.json()["code"] == "scenario_authorization_binding_changed"
    assert heads[0] is not None and heads[0] == heads[1]
    assert heads[0].revision == 1
    assert heads[0].manifest_hash == winner.json()["scenario"]["manifest_hash"]
    assert len(first_opa.inputs) == 1
    assert len(second_opa.inputs) == 1


def test_postgres_corrupted_scenario_head_is_denied_before_opa(
    postgres_dsn: str,
    pg_catalog_runtime_api_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prove a PostgreSQL head that fails content binding cannot authorize mutation."""
    from tests.unit.runtime.http.test_runtime_api_authz import (
        _CaptureOPA,
        _fixture_bearer,
        _scenario_create_body,
    )

    _configure_postgres_runtime(monkeypatch, dsn=postgres_dsn)
    suffix = uuid.uuid4().hex
    scenario_id = f"scn_ds20b_pg_corrupt_{suffix}"
    bearer = _fixture_bearer(f"postgres-corrupted-head-{suffix}")
    opa = _CaptureOPA()
    client = _authenticated_client(
        pg_catalog_runtime_api_env,
        opa_client=opa,
        bearer=bearer,
        jti=f"jwt-postgres-corrupted-head-{suffix}",
    )
    body = _scenario_create_body(
        scenario_id=scenario_id,
        quantity=_scenario_quantity(pg_catalog_runtime_api_env),
    )
    path = f"/api/v1/runs/{pg_catalog_runtime_api_env['core_run_id']}/scenarios"
    headers = _authorization_headers(pg_catalog_runtime_api_env, bearer=bearer)

    with client:
        store = _scenario_head_store(client)
        assert store.backend == "postgres"
        created = client.post(path, headers=headers, json=body)
        assert created.status_code == 200, created.text
        opa.inputs.clear()

        psycopg = importlib.import_module("psycopg")
        with psycopg.connect(postgres_dsn, autocommit=False) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE runtime_scenario_heads
                    SET manifest_hash = %s
                    WHERE scenario_id = %s
                    """,
                    ("sha256:corrupted-postgres-head", scenario_id),
                )
                assert cursor.rowcount == 1
            connection.commit()

        response = client.post(path, headers=headers, json=body)

    assert response.status_code == 503, response.text
    assert response.json()["code"] == "scenario_head_content_mismatch"
    assert opa.inputs == []


def test_postgres_fresh_app_ignores_unheaded_scenario_candidate_artifact(
    postgres_dsn: str,
    pg_catalog_runtime_api_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prove a fresh app selects only the PostgreSQL head, never a loose CAS artifact."""
    from polisyos.runtime.http.services.scenarios import _finalize_manifest_hash
    from tests.unit.runtime.http.test_runtime_api_authz import (
        _AllowOPA,
        _fixture_bearer,
        _scenario_create_body,
    )

    _configure_postgres_runtime(monkeypatch, dsn=postgres_dsn)
    suffix = uuid.uuid4().hex
    scenario_id = f"scn_ds20b_pg_unheaded_{suffix}"
    bearer = _fixture_bearer(f"postgres-unheaded-{suffix}")
    cell = pg_catalog_runtime_api_env["test_registered_cell"]
    first_client = _authenticated_client(
        pg_catalog_runtime_api_env,
        opa_client=_AllowOPA(),
        bearer=bearer,
        jti=f"jwt-postgres-unheaded-first-{suffix}",
        cell_spec=cell,
    )
    body = _scenario_create_body(
        scenario_id=scenario_id,
        quantity=_scenario_quantity(pg_catalog_runtime_api_env),
    )
    body["policy_question"] = "Authoritative PostgreSQL winner"
    path = f"/api/v1/runs/{pg_catalog_runtime_api_env['core_run_id']}/scenarios"
    headers = _authorization_headers(pg_catalog_runtime_api_env, bearer=bearer)

    with first_client:
        first_store = _scenario_head_store(first_client)
        assert first_store.backend == "postgres"
        created = first_client.post(path, headers=headers, json=body)
        assert created.status_code == 200, created.text
        winner = ScenarioManifest.model_validate(created.json()["scenario"])
        head = first_store.get_scenario_head(scenario_id)
        assert head is not None

    unheaded = _finalize_manifest_hash(
        winner.model_copy(update={"policy_question": "Unheaded PostgreSQL loser"})
    )
    artifact_store = FileSystemCAS(pg_catalog_runtime_api_env["cas_root"])
    unheaded_ref = artifact_store.put_json(
        unheaded.model_dump(mode="json"),
        ArtifactWriteOptions(
            kind="runtime.scenario_manifest",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.runtime.scenario_manifest", version="1"),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
    )
    assert str(unheaded_ref.artifact_id) != head.artifact_ref

    second_client = _authenticated_client(
        pg_catalog_runtime_api_env,
        opa_client=_AllowOPA(),
        bearer=bearer,
        jti=f"jwt-postgres-unheaded-second-{suffix}",
        cell_spec=cell,
    )
    with second_client:
        second_store = _scenario_head_store(second_client)
        assert second_store.backend == "postgres"
        assert second_store.get_scenario_head(scenario_id) == head
        scenario_service = second_client.app.state.runtime_container.runtime_api_context.scenarios
        wrong_cell = CellSpec(tier=CellTier.SHARED, region="us-gov-west-1")
        for denied_scope in (
            nullcontext(),
            tenant_scope(
                None, tenant_id=pg_catalog_runtime_api_env["tenant_b"], cell_id=cell.cell_id
            ),
            tenant_scope(
                None, tenant_id=pg_catalog_runtime_api_env["tenant_a"], cell_id=wrong_cell.cell_id
            ),
        ):
            with denied_scope, pytest.raises(RuntimeHTTPError) as denial:
                scenario_service.get_persisted_manifest_for_head(head)
            assert denial.value.code == "scenario_head_artifact_unavailable"
            assert isinstance(denial.value.__cause__, ArtifactOwnershipError)

        fetched = second_client.get(f"/api/v1/scenarios/{scenario_id}", headers=headers)

    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["scenario"]["policy_question"] == "Authoritative PostgreSQL winner"
    assert fetched.json()["scenario"]["manifest_hash"] == head.manifest_hash


def test_postgres_acquisition_head_legacy_schema_migrates_without_profile_backfill(
    postgres_dsn: str,
    tmp_path: Path,
) -> None:
    """Migrate the real prior head schema and retain its unknown selected profile."""
    psycopg = importlib.import_module("psycopg")
    legacy_ref = frontier_helpers._sha("postgres-legacy-receipt")
    route = frontier_helpers._sha("postgres-legacy-route")
    with psycopg.connect(postgres_dsn) as connection:
        connection.execute(
            "CREATE TABLE runtime_acquisition_action_heads ("
            "tenant_id TEXT NOT NULL, cell_id TEXT NOT NULL, run_id TEXT NOT NULL, "
            "source_job_id TEXT NOT NULL, route_id TEXT NOT NULL, "
            "action_generation INTEGER NOT NULL, head_generation INTEGER NOT NULL, "
            "receipt_ref TEXT NOT NULL, receipt_sha256 TEXT NOT NULL, "
            "durable_event_id TEXT NOT NULL, coarse_phase TEXT NOT NULL, "
            "receipt_phase TEXT NOT NULL, recovery_state TEXT NOT NULL, job_id TEXT NOT NULL, "
            "predecessor_receipt_ref TEXT, evaluation_frontier_before_ref TEXT, "
            "evaluation_frontier_ref TEXT, created_at TIMESTAMPTZ NOT NULL, "
            "PRIMARY KEY (tenant_id, cell_id, run_id, source_job_id, route_id, "
            "action_generation, head_generation))"
        )
        connection.execute(
            "INSERT INTO runtime_acquisition_action_heads "
            "(tenant_id, cell_id, run_id, source_job_id, route_id, action_generation, "
            "head_generation, receipt_ref, receipt_sha256, durable_event_id, coarse_phase, "
            "receipt_phase, recovery_state, job_id, predecessor_receipt_ref, created_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                "tenant-a",
                "cell-a",
                "run-a",
                "source-nl",
                route,
                1,
                1,
                legacy_ref,
                legacy_ref,
                "legacy-event",
                "terminal",
                "terminal",
                "complete",
                "legacy-job",
                None,
                "2026-01-01T00:00:00+00:00",
            ),
        )
    store = ControlPlaneStore(
        backend="postgres",
        sqlite_path=tmp_path / "unused-legacy.sqlite3",
        postgres_dsn=postgres_dsn,
    )
    scope = frontier_helpers._oracle_action_scope(frontier_helpers._key(), "postgres-legacy-route")
    legacy = store.get_acquisition_action_head(**scope)
    assert legacy is not None
    assert legacy.receipt_ref == legacy_ref
    assert legacy.receipt_manifest_profile_sha256 is None
    assert store.get_acquisition_action_head_by_receipt(**scope, receipt_ref=legacy_ref) == legacy
    reopened = ControlPlaneStore(
        backend="postgres",
        sqlite_path=tmp_path / "unused-reopen.sqlite3",
        postgres_dsn=postgres_dsn,
    )
    assert reopened.get_acquisition_action_head(**scope) == legacy


def test_postgres_acquisition_frontier_cas_race_is_linearizable(
    postgres_dsn: str,
    tmp_path: Path,
) -> None:
    """Exercise frontier CAS through two real PostgreSQL store instances."""
    suffix = uuid.uuid4().hex
    stores = (
        ControlPlaneStore(
            backend="postgres",
            sqlite_path=tmp_path / f"unused-frontier-first-{suffix}.sqlite3",
            postgres_dsn=postgres_dsn,
        ),
        ControlPlaneStore(
            backend="postgres",
            sqlite_path=tmp_path / f"unused-frontier-second-{suffix}.sqlite3",
            postgres_dsn=postgres_dsn,
        ),
    )
    assert all(store.backend == "postgres" for store in stores)

    _, initial, _ = frontier_helpers._bootstrap(
        stores[0],
        tmp_path,
        source_job_id=f"frontier-source-{suffix}",
    )
    key = initial.key
    jobs = tuple(
        frontier_helpers._create_action_job(
            stores[0],
            job_id=f"frontier-action-{suffix}-{index}",
        )
        for index in range(2)
    )
    replacements = (
        frontier_helpers._value("compiled-frontier-a", "tuple-frontier-a"),
        frontier_helpers._value("compiled-frontier-b", "tuple-frontier-b"),
    )
    selected_receipts = tuple(
        frontier_helpers._selected_receipt_ref(tmp_path, f"pg-selected-{index}", version=str(index))
        for index in range(2)
    )
    assert all(ref.manifest_profile_sha256 is not None for ref in selected_receipts)
    barrier = threading.Barrier(2)

    def _compete(index: int) -> tuple[str, Any]:
        job, worker, attempt = jobs[index]
        barrier.wait(timeout=10)
        try:
            committed = frontier_helpers._append_action(
                stores[index],
                job=job,
                worker_id=worker,
                attempt=attempt,
                key=key,
                expected_revision=1,
                expected_ref=initial.frontier_ref,
                route_id=f"frontier-race-{suffix}-{index}",
                replacement=replacements[index],
                receipt_ref=str(selected_receipts[index].artifact_id),
                receipt_manifest_profile_sha256=selected_receipts[index].manifest_profile_sha256,
            )
        except ValueError as exc:
            return "conflict", exc
        return "committed", committed

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = tuple(pool.map(_compete, range(2)))
    winners = [result for outcome, result in outcomes if outcome == "committed"]
    conflicts = [result for outcome, result in outcomes if outcome == "conflict"]
    assert len(winners) == 1
    assert len(conflicts) == 1
    assert "acquisition_evaluation_frontier_conflict" in str(conflicts[0])

    winning_commit = winners[0]
    winning_index = next(
        index for index, (outcome, _) in enumerate(outcomes) if outcome == "committed"
    )
    losing_index = 1 - winning_index
    assert winning_commit.head.receipt_ref == str(selected_receipts[winning_index].artifact_id)
    assert (
        winning_commit.head.receipt_manifest_profile_sha256
        == selected_receipts[winning_index].manifest_profile_sha256
    )
    assert stores[0].read_acquisition_evaluation_frontier(key) == winning_commit.frontier
    assert stores[1].read_acquisition_evaluation_frontier(key) == winning_commit.frontier
    assert stores[1].get_acquisition_evaluation_frontier_by_ref(initial.frontier_ref) == initial
    reopened = ControlPlaneStore(
        backend="postgres",
        sqlite_path=tmp_path / "unused-pg-reopen.sqlite3",
        postgres_dsn=postgres_dsn,
    )
    winner_scope = {
        "tenant_id": key.tenant_id,
        "cell_id": key.cell_id,
        "run_id": "run-a",
        "source_job_id": key.source_job_id,
        "route_id": frontier_helpers._sha(f"frontier-race-{suffix}-{winning_index}"),
        "action_generation": 1,
    }
    assert reopened.get_acquisition_action_head(**winner_scope) == winning_commit.head
    assert (
        reopened.get_acquisition_action_head_by_receipt(
            **winner_scope, receipt_ref=winning_commit.head.receipt_ref
        )
        == winning_commit.head
    )
    assert (
        stores[0].get_acquisition_action_head(
            tenant_id=key.tenant_id,
            cell_id=key.cell_id,
            run_id="run-a",
            source_job_id=key.source_job_id,
            route_id=frontier_helpers._sha(f"frontier-race-{suffix}-{winning_index}"),
            action_generation=1,
        )
        is not None
    )
    assert (
        stores[0].get_acquisition_action_head(
            tenant_id=key.tenant_id,
            cell_id=key.cell_id,
            run_id="run-a",
            source_job_id=key.source_job_id,
            route_id=frontier_helpers._sha(f"frontier-race-{suffix}-{losing_index}"),
            action_generation=1,
        )
        is None
    )

    psycopg = importlib.import_module("psycopg")
    with psycopg.connect(postgres_dsn) as connection:
        rows = connection.execute(
            "SELECT revision, frontier_ref "
            "FROM runtime_acquisition_evaluation_frontier_versions "
            "WHERE tenant_id = %s AND cell_id = %s AND source_job_id = %s "
            "AND design_problem_ref = %s AND candidate_id = %s "
            "ORDER BY revision",
            (
                key.tenant_id,
                key.cell_id,
                key.source_job_id,
                key.design_problem_ref,
                key.candidate_id,
            ),
        ).fetchall()
    assert rows == [
        (1, initial.frontier_ref),
        (2, winning_commit.frontier.frontier_ref),
    ]

    for label, expected_revision, expected_ref in (
        ("stale-revision", 1, winning_commit.frontier.frontier_ref),
        ("stale-ref", 2, frontier_helpers._sha("not-current-frontier")),
    ):
        job, worker, attempt = frontier_helpers._create_action_job(
            stores[0],
            job_id=f"frontier-{label}-{suffix}",
        )
        with pytest.raises(ValueError, match="acquisition_evaluation_frontier_conflict"):
            frontier_helpers._append_action(
                stores[0],
                job=job,
                worker_id=worker,
                attempt=attempt,
                key=key,
                expected_revision=expected_revision,
                expected_ref=expected_ref,
                route_id=f"frontier-{label}-{suffix}",
                replacement=None,
            )
        assert stores[1].read_acquisition_evaluation_frontier(key) == winning_commit.frontier
        assert (
            stores[1].get_acquisition_action_head(
                tenant_id=key.tenant_id,
                cell_id=key.cell_id,
                run_id="run-a",
                source_job_id=key.source_job_id,
                route_id=frontier_helpers._sha(f"frontier-{label}-{suffix}"),
                action_generation=1,
            )
            is None
        )

    rollback_job, rollback_worker, rollback_attempt = frontier_helpers._create_action_job(
        stores[0],
        job_id=f"frontier-rollback-{suffix}",
    )
    with pytest.raises(ValueError, match="acquisition_action_predecessor_conflict"):
        frontier_helpers._append_action(
            stores[0],
            job=rollback_job,
            worker_id=rollback_worker,
            attempt=rollback_attempt,
            key=key,
            expected_revision=2,
            expected_ref=winning_commit.frontier.frontier_ref,
            route_id=f"frontier-race-{suffix}-{winning_index}",
            replacement=frontier_helpers._value("compiled-frontier-rollback", "tuple-rollback"),
        )
    assert stores[1].read_acquisition_evaluation_frontier(key) == winning_commit.frontier
    assert stores[1].get_acquisition_evaluation_frontier_by_ref(initial.frontier_ref) == initial
    with psycopg.connect(postgres_dsn) as connection:
        final_rows = connection.execute(
            "SELECT revision, frontier_ref "
            "FROM runtime_acquisition_evaluation_frontier_versions "
            "WHERE tenant_id = %s AND cell_id = %s AND source_job_id = %s "
            "AND design_problem_ref = %s AND candidate_id = %s "
            "ORDER BY revision",
            (
                key.tenant_id,
                key.cell_id,
                key.source_job_id,
                key.design_problem_ref,
                key.candidate_id,
            ),
        ).fetchall()
    assert final_rows == rows


def test_postgres_generic_model_input_frontier_roundtrips_current_use_and_legacy_family(
    postgres_dsn: str,
    tmp_path: Path,
) -> None:
    """Retain initial Generic N5, check equivalent use, then advance same subject key."""
    suffix = uuid.uuid4().hex
    store = ControlPlaneStore(
        backend="postgres",
        sqlite_path=tmp_path / f"unused-generic-roundtrip-{suffix}.sqlite3",
        postgres_dsn=postgres_dsn,
    )
    (
        source,
        key,
        initial_job,
        _,
        _,
        _,
        _,
        _,
        initial_evaluation,
        _,
        initial,
    ) = frontier_helpers._commit_generic_initial(
        store,
        tmp_path,
        source_job_id=f"generic-source-{suffix}",
        action_job_id=f"generic-initial-{suffix}",
    )
    legacy_initial = store.read_acquisition_evaluation_frontier(
        frontier_helpers._key(source.job_id)
    )
    assert legacy_initial is not None
    assert initial.selected_evaluation == initial_evaluation
    assert store.get_job(initial_job.job_id).state == "completed"
    assert (
        key.tenant_id,
        key.cell_id,
        key.source_job_id,
        key.design_problem_ref,
        key.candidate_id,
    ) == (
        legacy_initial.key.tenant_id,
        legacy_initial.key.cell_id,
        legacy_initial.key.source_job_id,
        legacy_initial.key.design_problem_ref,
        legacy_initial.key.candidate_id,
    )

    (
        equivalent_job,
        equivalent_worker,
        equivalent_attempt,
        _,
        equivalent_decision,
        equivalent_decision_ref,
        equivalent_replacement_basis,
        equivalent_cas,
    ) = frontier_helpers._prepare_generic_comparison(
        store,
        tmp_path,
        source_job_id=source.job_id,
        prior=initial,
        action_job_id=f"generic-equivalent-{suffix}",
        result="equivalent",
    )
    assert equivalent_replacement_basis is None
    with store.job_execution_fence(
        job_id=equivalent_job.job_id,
        worker_id=equivalent_worker,
        attempt=equivalent_attempt,
    ):
        store.complete_job(
            job_id=equivalent_job.job_id,
            run_id="run-a",
            progress={},
            generic_model_input_frontier_cas=equivalent_cas,
        )
    assert store.read_generic_model_input_frontier(key) == initial
    equivalent_use = store.get_generic_model_input_use(key=key, action_job_id=equivalent_job.job_id)
    assert equivalent_use is not None
    assert equivalent_use.decision_ref == equivalent_decision_ref
    assert equivalent_use.frontier_ref == initial.frontier_ref
    assert equivalent_decision.comparison_result == "equivalent"
    equivalent_event = store.get_job_terminal_source_event_record(equivalent_job.job_id)
    equivalent_outbox = store.get_job_completed_outbox_event(equivalent_job.job_id)
    assert (
        equivalent_event.payload["generic_model_input_current_use"]["frontier_ref"]
        == initial.frontier_ref
    )
    assert (
        equivalent_outbox.payload["generic_model_input_current_use"]
        == equivalent_outbox.payload["progress"]["generic_model_input_current_use"]
    )

    (
        changed_job,
        changed_worker,
        changed_attempt,
        _,
        changed_decision,
        changed_decision_ref,
        changed_replacement_basis,
        changed_cas,
    ) = frontier_helpers._prepare_generic_comparison(
        store,
        tmp_path,
        source_job_id=source.job_id,
        prior=initial,
        action_job_id=f"generic-changed-{suffix}",
        result="different",
    )
    assert changed_replacement_basis is not None
    with store.job_execution_fence(
        job_id=changed_job.job_id,
        worker_id=changed_worker,
        attempt=changed_attempt,
    ):
        store.complete_job(
            job_id=changed_job.job_id,
            run_id="run-a",
            progress={},
            generic_model_input_frontier_cas=changed_cas,
        )

    changed = store.read_generic_model_input_frontier(key)
    assert changed is not None and changed.revision == 2
    assert changed.key == initial.key
    assert changed.frontier_ref != initial.frontier_ref
    assert changed.selected_evaluation.action_job_id == changed_job.job_id
    assert store.get_generic_model_input_frontier_by_ref(initial.frontier_ref) == initial
    assert store.read_acquisition_evaluation_frontier(frontier_helpers._key(source.job_id)) == (
        legacy_initial
    )
    changed_use = store.get_generic_model_input_use(key=key, action_job_id=changed_job.job_id)
    assert changed_use is not None
    assert changed_use.decision_ref == changed_decision_ref
    assert changed_use.frontier_ref == changed.frontier_ref
    assert changed_decision.comparison_result == "different"
    changed_event = store.get_job_terminal_source_event_record(changed_job.job_id)
    changed_outbox = store.get_job_completed_outbox_event(changed_job.job_id)
    changed_projection = changed_event.payload["generic_model_input_current_use"]
    assert changed_projection["frontier_ref"] == changed.frontier_ref
    assert (
        changed_outbox.payload["generic_model_input_current_use"]
        == changed_outbox.payload["progress"]["generic_model_input_current_use"]
        == changed_projection
    )

    reopened = ControlPlaneStore(
        backend="postgres",
        sqlite_path=tmp_path / f"unused-generic-roundtrip-reopen-{suffix}.sqlite3",
        postgres_dsn=postgres_dsn,
    )
    assert reopened.read_generic_model_input_frontier(key) == changed
    assert reopened.get_generic_model_input_frontier_by_ref(initial.frontier_ref) == initial
    assert reopened.get_generic_model_input_use(key=key, action_job_id=changed_job.job_id) == (
        changed_use
    )
    assert reopened.get_job_completed_outbox_event(changed_job.job_id) == changed_outbox
    assert reopened.read_acquisition_evaluation_frontier(frontier_helpers._key(source.job_id)) == (
        legacy_initial
    )


def test_postgres_generic_model_input_frontier_cas_race_rolls_back_loser_completion(
    postgres_dsn: str,
    tmp_path: Path,
) -> None:
    """Race same-key Generic replacements and prove winner-only durable completion."""
    suffix = uuid.uuid4().hex
    stores = (
        ControlPlaneStore(
            backend="postgres",
            sqlite_path=tmp_path / f"unused-generic-race-first-{suffix}.sqlite3",
            postgres_dsn=postgres_dsn,
        ),
        ControlPlaneStore(
            backend="postgres",
            sqlite_path=tmp_path / f"unused-generic-race-second-{suffix}.sqlite3",
            postgres_dsn=postgres_dsn,
        ),
    )
    (
        source,
        key,
        _,
        _,
        _,
        _,
        _,
        _,
        _,
        _,
        initial,
    ) = frontier_helpers._commit_generic_initial(
        stores[0],
        tmp_path,
        source_job_id=f"generic-race-source-{suffix}",
        action_job_id=f"generic-race-initial-{suffix}",
    )
    legacy_initial = stores[0].read_acquisition_evaluation_frontier(
        frontier_helpers._key(source.job_id)
    )
    assert legacy_initial is not None
    assert stores[1].read_generic_model_input_frontier(key) == initial

    prepared = tuple(
        frontier_helpers._prepare_generic_comparison(
            stores[0],
            tmp_path,
            source_job_id=source.job_id,
            prior=initial,
            action_job_id=f"generic-race-action-{suffix}-{index}",
            result="different",
        )
        for index in range(2)
    )
    barrier = threading.Barrier(2)

    def _compete(index: int) -> tuple[str, Any]:
        job, worker, attempt, _, _, _, _, cas = prepared[index]
        barrier.wait(timeout=10)
        try:
            with stores[index].job_execution_fence(
                job_id=job.job_id,
                worker_id=worker,
                attempt=attempt,
            ):
                stores[index].complete_job(
                    job_id=job.job_id,
                    run_id="run-a",
                    progress={},
                    generic_model_input_frontier_cas=cas,
                )
        except ValueError as exc:
            return "conflict", exc
        return "committed", job

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = tuple(pool.map(_compete, range(2)))
    winners = [
        (index, result) for index, (kind, result) in enumerate(outcomes) if kind == "committed"
    ]
    conflicts = [
        (index, result) for index, (kind, result) in enumerate(outcomes) if kind == "conflict"
    ]
    assert len(winners) == 1
    assert len(conflicts) == 1
    assert "generic_model_input_frontier_conflict" in str(conflicts[0][1])
    winner_index, winner_job = winners[0]
    loser_index, _ = conflicts[0]
    assert loser_index == 1 - winner_index
    loser_job = prepared[loser_index][0]

    current = stores[0].read_generic_model_input_frontier(key)
    assert current is not None and current.revision == 2
    assert current.key == initial.key
    assert current.selected_evaluation.action_job_id == winner_job.job_id
    assert stores[1].read_generic_model_input_frontier(key) == current
    assert stores[1].get_generic_model_input_frontier_by_ref(initial.frontier_ref) == initial
    assert (
        stores[0].get_generic_model_input_use(key=key, action_job_id=winner_job.job_id) is not None
    )
    assert stores[0].get_generic_model_input_use(key=key, action_job_id=loser_job.job_id) is None
    assert stores[0].get_job(winner_job.job_id).state == "completed"
    assert stores[0].get_job(loser_job.job_id).state == "running"
    with pytest.raises(frontier_helpers.store_module.ControlJobLeaseLostError):
        stores[0].get_job_terminal_source_event_record(loser_job.job_id)

    winner_event = stores[0].get_job_terminal_source_event_record(winner_job.job_id)
    winner_outbox = stores[1].get_job_completed_outbox_event(winner_job.job_id)
    winner_use = stores[1].get_generic_model_input_use(key=key, action_job_id=winner_job.job_id)
    assert winner_use is not None
    assert winner_event.payload["generic_model_input_current_use"]["frontier_ref"] == (
        current.frontier_ref
    )
    assert (
        winner_outbox.payload["generic_model_input_current_use"]
        == winner_outbox.payload["progress"]["generic_model_input_current_use"]
        == winner_event.payload["generic_model_input_current_use"]
    )
    assert winner_outbox.event_key == f"{winner_job.job_id}:job_completed"

    psycopg = importlib.import_module("psycopg")
    with psycopg.connect(postgres_dsn) as connection:
        version_rows = connection.execute(
            "SELECT revision, frontier_ref "
            "FROM runtime_generic_model_input_evaluation_frontier_versions "
            "WHERE tenant_id = %s AND cell_id = %s AND source_job_id = %s "
            "AND design_problem_ref = %s AND candidate_id = %s "
            "AND family = %s ORDER BY revision",
            (
                key.tenant_id,
                key.cell_id,
                key.source_job_id,
                key.design_problem_ref,
                key.candidate_id,
                key.family,
            ),
        ).fetchall()
        outbox_counts = connection.execute(
            "SELECT job_id, COUNT(*) FROM control_outbox_events "
            "WHERE topic = %s AND job_id IN (%s, %s) GROUP BY job_id",
            ("control.job.completed", winner_job.job_id, loser_job.job_id),
        ).fetchall()
    assert version_rows == [(1, initial.frontier_ref), (2, current.frontier_ref)]
    assert outbox_counts == [(winner_job.job_id, 1)]
    assert stores[0].read_acquisition_evaluation_frontier(frontier_helpers._key(source.job_id)) == (
        legacy_initial
    )

    reopened = ControlPlaneStore(
        backend="postgres",
        sqlite_path=tmp_path / f"unused-generic-race-reopen-{suffix}.sqlite3",
        postgres_dsn=postgres_dsn,
    )
    assert reopened.read_generic_model_input_frontier(key) == current
    assert reopened.get_generic_model_input_frontier_by_ref(initial.frontier_ref) == initial
    assert (
        reopened.get_generic_model_input_use(key=key, action_job_id=winner_job.job_id) == winner_use
    )
    assert reopened.get_generic_model_input_use(key=key, action_job_id=loser_job.job_id) is None
    assert reopened.get_job_completed_outbox_event(winner_job.job_id) == winner_outbox
    assert reopened.read_acquisition_evaluation_frontier(frontier_helpers._key(source.job_id)) == (
        legacy_initial
    )


def test_postgres_stale_owner_cannot_complete_after_successor_succeeds(
    postgres_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reject an expired attempt after the replacement attempt commits first."""
    suffix = uuid.uuid4().hex
    stores = (
        ControlPlaneStore(
            backend="postgres",
            sqlite_path=tmp_path / f"unused-stale-owner-first-{suffix}.sqlite3",
            postgres_dsn=postgres_dsn,
        ),
        ControlPlaneStore(
            backend="postgres",
            sqlite_path=tmp_path / f"unused-stale-owner-second-{suffix}.sqlite3",
            postgres_dsn=postgres_dsn,
        ),
    )
    job = frontier_helpers._create_job(
        stores[0], job_id=f"stale-owner-{suffix}", kind="acquisition", run_id="run-a"
    )
    stale_owner_id = f"worker-stale-{suffix}"
    stale_lease = stores[0].lease_next_job(worker_id=stale_owner_id, lease_seconds=1)
    assert stale_lease is not None and stale_lease.job_id == job.job_id
    assert stale_lease.attempt == 1 and stale_lease.lease_expires_at is not None

    successor_time = stale_lease.lease_expires_at + timedelta(microseconds=1)
    monkeypatch.setattr(frontier_helpers.store_module, "_utc_now", lambda: successor_time)
    successor_owner_id = f"worker-successor-{suffix}"
    successor_lease = stores[1].lease_next_job(worker_id=successor_owner_id, lease_seconds=60)
    assert successor_lease is not None and successor_lease.job_id == job.job_id
    assert successor_lease.attempt == 2
    # While completion is still possible, changing only the attempt must
    # prevent the stale write even with the current owner's identity.
    with pytest.raises(frontier_helpers.store_module.ControlJobLeaseLostError) as old_attempt:
        stores[0].complete_job(
            job_id=job.job_id,
            run_id="run-a",
            progress={"phase": "successor_completed"},
            expected_lease_owner=successor_owner_id,
            expected_attempt=stale_lease.attempt,
        )
    active_refusal = str(old_attempt.value)
    assert stores[1].get_job(job.job_id) == successor_lease
    assert (
        stores[1]._fetchone(
            "SELECT count(*) AS n FROM control_outbox_events WHERE job_id = ? AND topic = ?",
            (job.job_id, "control.job.completed"),
        )["n"]
        == 0
    )
    cas = FileSystemCAS(tmp_path / "attempt-result")
    result_ref = cas.put_json(
        {"job": job.job_id, "attempt": successor_lease.attempt},
        ArtifactWriteOptions(
            kind="control.worker_result",
            media_type="application/json",
            schema=SchemaInfo(name="control.worker_result", version="1"),
        ),
    )
    result_bytes = cas.get_bytes(result_ref)
    completed_progress = {
        "phase": "successor_completed",
        "result_ref": result_ref.model_dump(mode="json"),
    }
    with stores[1].job_execution_fence(
        job_id=job.job_id,
        worker_id=successor_owner_id,
        attempt=successor_lease.attempt,
    ):
        stores[1].complete_job(
            job_id=job.job_id,
            run_id="run-a",
            progress=completed_progress,
        )

    successor_terminal_event = stores[1].get_job_terminal_source_event_record(job.job_id)
    successor_completion_outbox = stores[1].get_job_completed_outbox_event(job.job_id)
    successor_terminal_event_id = successor_terminal_event.event_id
    successor_completion_outbox_id = successor_completion_outbox.event_id
    assert successor_terminal_event.payload["attempt"] == successor_lease.attempt
    assert successor_terminal_event.payload["lease_owner"] == successor_owner_id
    assert successor_completion_outbox.payload["attempt"] == successor_lease.attempt
    assert successor_completion_outbox.event_key == f"{job.job_id}:job_completed"

    psycopg = importlib.import_module("psycopg")

    def _read_stale_attempt_sql() -> tuple[Any, Any, Any]:
        with psycopg.connect(postgres_dsn) as connection:
            stale_job_sql = connection.execute(
                "SELECT state, attempt, lease_owner, lease_expires_at "
                "FROM control_jobs WHERE job_id = %s",
                (job.job_id,),
            ).fetchone()
            stale_events_sql = connection.execute(
                "SELECT event_id, event_type, payload_json FROM control_job_events "
                "WHERE job_id = %s ORDER BY event_id",
                (job.job_id,),
            ).fetchall()
            stale_outbox_sql = connection.execute(
                "SELECT event_id, topic, event_key, payload_json FROM control_outbox_events "
                "WHERE job_id = %s ORDER BY event_id",
                (job.job_id,),
            ).fetchall()
        return stale_job_sql, stale_events_sql, stale_outbox_sql

    stale_attempt_sql_before = _read_stale_attempt_sql()
    with pytest.raises(
        frontier_helpers.store_module.ControlJobLeaseLostError
    ) as stale_write_refusal:
        stores[0].complete_job(
            job_id=job.job_id,
            run_id="run-a",
            progress={"phase": "stale_attempt_must_not_publish", "result_ref": None},
            expected_lease_owner=stale_owner_id,
            expected_attempt=stale_lease.attempt,
        )
    stale_attempt_sql_after = _read_stale_attempt_sql()

    terminal_refusal = str(stale_write_refusal.value)
    assert terminal_refusal == "control job cannot complete from terminal state"
    assert stale_attempt_sql_after == stale_attempt_sql_before
    stored_result = stores[0].get_job(job.job_id)
    assert stored_result is not None
    assert stored_result.progress["result_ref"] == result_ref.model_dump(mode="json")
    assert (
        successor_completion_outbox.payload["progress"]["result_ref"]
        == stored_result.progress["result_ref"]
    )
    assert FileSystemCAS(tmp_path / "attempt-result").get_bytes(result_ref) == result_bytes
    stale_job_sql_after, stale_events_sql_after, stale_outbox_sql_after = stale_attempt_sql_after
    assert stale_job_sql_after is not None
    assert stale_job_sql_after[0:3] == ("completed", successor_lease.attempt, None)
    stale_terminal_event_rows = [row for row in stale_events_sql_after if row[1] == "job_completed"]
    stale_completion_outbox_rows = [
        row for row in stale_outbox_sql_after if row[1] == "control.job.completed"
    ]
    assert len(stale_terminal_event_rows) == 1
    assert stale_terminal_event_rows[0][0] == successor_terminal_event_id
    assert len(stale_completion_outbox_rows) == 1
    assert stale_completion_outbox_rows[0][0] == successor_completion_outbox_id
    assert stale_completion_outbox_rows[0][2] == f"{job.job_id}:job_completed"


def test_postgres_generic_frontier_rollback_then_reopen_committed_manifest_use(
    postgres_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Roll back terminal and CAS rows together, then reopen the committed exact profile."""
    from polisyos.core.artifacts import (
        ArtifactIntegrityError,
        artifact_manifest_profile_sha256,
    )
    from polisyos.runtime.quality.acquisition_evaluation import (
        GenericModelInputEvaluationBasisV1,
    )

    suffix = uuid.uuid4().hex
    stores = (
        ControlPlaneStore(
            backend="postgres",
            sqlite_path=tmp_path / f"unused-frontier-rollback-first-{suffix}.sqlite3",
            postgres_dsn=postgres_dsn,
        ),
        ControlPlaneStore(
            backend="postgres",
            sqlite_path=tmp_path / f"unused-frontier-rollback-reader-{suffix}.sqlite3",
            postgres_dsn=postgres_dsn,
        ),
    )
    (
        source_job,
        frontier_key,
        _,
        _,
        _,
        _,
        _,
        _,
        _,
        _,
        initial_frontier,
    ) = frontier_helpers._commit_generic_initial(
        stores[0],
        tmp_path,
        source_job_id=f"frontier-rollback-source-{suffix}",
        action_job_id=f"frontier-rollback-seed-{suffix}",
    )
    action_job, action_worker_id, action_attempt, _, _, _, replacement_basis, frontier_cas = (
        frontier_helpers._prepare_generic_comparison(
            stores[0],
            tmp_path,
            source_job_id=source_job.job_id,
            prior=initial_frontier,
            action_job_id=f"frontier-rollback-action-{suffix}",
            result="different",
        )
    )
    assert replacement_basis is not None
    assert frontier_cas.replacement is not None
    assert stores[1].read_generic_model_input_frontier(frontier_key) == initial_frontier

    psycopg = importlib.import_module("psycopg")

    def _read_frontier_completion_sql() -> tuple[Any, ...]:
        with psycopg.connect(postgres_dsn) as connection:
            action_job_sql = connection.execute(
                "SELECT j.state, j.attempt, j.lease_owner, j.lease_expires_at, p.progress_json "
                "FROM control_jobs AS j LEFT JOIN control_job_progress AS p USING (job_id) "
                "WHERE j.job_id = %s",
                (action_job.job_id,),
            ).fetchone()
            action_events_sql = connection.execute(
                "SELECT event_id, event_type, payload_json FROM control_job_events "
                "WHERE job_id = %s ORDER BY event_id",
                (action_job.job_id,),
            ).fetchall()
            action_outbox_sql = connection.execute(
                "SELECT event_id, topic, event_key, payload_json FROM control_outbox_events "
                "WHERE job_id = %s ORDER BY event_id",
                (action_job.job_id,),
            ).fetchall()
            frontier_head_sql = connection.execute(
                "SELECT revision, frontier_ref FROM "
                "runtime_generic_model_input_evaluation_frontier_heads "
                "WHERE tenant_id = %s AND cell_id = %s AND source_job_id = %s "
                "AND design_problem_ref = %s AND candidate_id = %s AND family = %s",
                (
                    frontier_key.tenant_id,
                    frontier_key.cell_id,
                    frontier_key.source_job_id,
                    frontier_key.design_problem_ref,
                    frontier_key.candidate_id,
                    frontier_key.family,
                ),
            ).fetchall()
            frontier_versions_sql = connection.execute(
                "SELECT revision, frontier_ref FROM "
                "runtime_generic_model_input_evaluation_frontier_versions "
                "WHERE tenant_id = %s AND cell_id = %s AND source_job_id = %s "
                "AND design_problem_ref = %s AND candidate_id = %s AND family = %s "
                "ORDER BY revision",
                (
                    frontier_key.tenant_id,
                    frontier_key.cell_id,
                    frontier_key.source_job_id,
                    frontier_key.design_problem_ref,
                    frontier_key.candidate_id,
                    frontier_key.family,
                ),
            ).fetchall()
            action_use_sql = connection.execute(
                "SELECT action_job_id, attempt, frontier_revision, frontier_ref "
                "FROM runtime_generic_model_input_evaluation_uses "
                "WHERE tenant_id = %s AND cell_id = %s AND source_job_id = %s "
                "AND design_problem_ref = %s AND candidate_id = %s AND family = %s "
                "AND action_job_id = %s",
                (
                    frontier_key.tenant_id,
                    frontier_key.cell_id,
                    frontier_key.source_job_id,
                    frontier_key.design_problem_ref,
                    frontier_key.candidate_id,
                    frontier_key.family,
                    action_job.job_id,
                ),
            ).fetchall()
        return (
            action_job_sql,
            action_events_sql,
            action_outbox_sql,
            frontier_head_sql,
            frontier_versions_sql,
            action_use_sql,
        )

    frontier_rollback_sql_before = _read_frontier_completion_sql()
    original_frontier_commit = stores[0]._commit_generic_model_input_frontier_in_transaction

    def _commit_frontier_then_raise(
        cas: Any,
        *,
        job_id: str,
        run_id: str | None,
        fence: tuple[str, int] | None,
    ) -> None:
        original_frontier_commit(cas, job_id=job_id, run_id=run_id, fence=fence)
        raise RuntimeError("controlled_frontier_commit_rollback")

    monkeypatch.setattr(
        stores[0],
        "_commit_generic_model_input_frontier_in_transaction",
        _commit_frontier_then_raise,
    )
    with (
        pytest.raises(
            RuntimeError, match="controlled_frontier_commit_rollback"
        ) as rollback_refusal,
        stores[0].job_execution_fence(
            job_id=action_job.job_id,
            worker_id=action_worker_id,
            attempt=action_attempt,
        ),
    ):
        stores[0].complete_job(
            job_id=action_job.job_id,
            run_id="run-a",
            progress={},
            generic_model_input_frontier_cas=frontier_cas,
        )
    frontier_rollback_sql_after = _read_frontier_completion_sql()
    assert "controlled_frontier_commit_rollback" in str(rollback_refusal.value)
    assert frontier_rollback_sql_after == frontier_rollback_sql_before

    rollback_reader = ControlPlaneStore(
        backend="postgres",
        sqlite_path=tmp_path / f"unused-frontier-rollback-reopen-{suffix}.sqlite3",
        postgres_dsn=postgres_dsn,
    )
    rollback_job_consumer = rollback_reader.get_job(action_job.job_id)
    assert rollback_job_consumer is not None and rollback_job_consumer.state == "running"
    assert rollback_reader.read_generic_model_input_frontier(frontier_key) == initial_frontier
    assert (
        rollback_reader.get_generic_model_input_use(
            key=frontier_key, action_job_id=action_job.job_id
        )
        is None
    )
    with pytest.raises(frontier_helpers.store_module.ControlJobLeaseLostError):
        rollback_reader.get_job_terminal_source_event_record(action_job.job_id)

    monkeypatch.setattr(
        stores[0], "_commit_generic_model_input_frontier_in_transaction", original_frontier_commit
    )
    with stores[0].job_execution_fence(
        job_id=action_job.job_id,
        worker_id=action_worker_id,
        attempt=action_attempt,
    ):
        stores[0].complete_job(
            job_id=action_job.job_id,
            run_id="run-a",
            progress={},
            generic_model_input_frontier_cas=frontier_cas,
        )

    committed_reader = ControlPlaneStore(
        backend="postgres",
        sqlite_path=tmp_path / f"unused-frontier-commit-reopen-{suffix}.sqlite3",
        postgres_dsn=postgres_dsn,
    )
    committed_frontier = committed_reader.read_generic_model_input_frontier(frontier_key)
    assert committed_frontier is not None and committed_frontier.revision == 2
    assert committed_frontier.frontier_ref != initial_frontier.frontier_ref
    assert committed_frontier.basis_ref == frontier_cas.replacement.basis_ref
    committed_use = committed_reader.get_generic_model_input_use(
        key=frontier_key, action_job_id=action_job.job_id
    )
    assert committed_use is not None
    assert committed_use.frontier_ref == committed_frontier.frontier_ref
    assert committed_use.frontier_revision == committed_frontier.revision
    committed_job_consumer = committed_reader.get_job(action_job.job_id)
    assert committed_job_consumer is not None and committed_job_consumer.state == "completed"
    committed_terminal_event = committed_reader.get_job_terminal_source_event_record(
        action_job.job_id
    )
    committed_completion_outbox = committed_reader.get_job_completed_outbox_event(action_job.job_id)
    committed_terminal_event_id = committed_terminal_event.event_id
    committed_completion_outbox_id = committed_completion_outbox.event_id
    committed_projection = committed_terminal_event.payload["generic_model_input_current_use"]
    assert committed_projection["frontier_ref"] == committed_frontier.frontier_ref
    assert (
        committed_completion_outbox.payload["generic_model_input_current_use"]
        == committed_completion_outbox.payload["progress"]["generic_model_input_current_use"]
        == committed_projection
    )
    assert (
        committed_job_consumer.progress["generic_model_input_current_use"] == committed_projection
    )

    committed_frontier_sql = _read_frontier_completion_sql()
    committed_terminal_event_sql = [
        row for row in committed_frontier_sql[1] if row[1] == "job_completed"
    ]
    committed_outbox_sql = [
        row for row in committed_frontier_sql[2] if row[1] == "control.job.completed"
    ]
    assert len(committed_terminal_event_sql) == 1
    assert committed_terminal_event_sql[0][0] == committed_terminal_event_id
    assert len(committed_outbox_sql) == 1
    assert committed_outbox_sql[0][0] == committed_completion_outbox_id
    assert committed_outbox_sql[0][2] == f"{action_job.job_id}:job_completed"
    assert (
        committed_reader.get_job_completed_outbox_event(action_job.job_id)
        == committed_completion_outbox
    )
    assert (
        committed_reader.get_job_terminal_source_event_record(action_job.job_id)
        == committed_terminal_event
    )
    assert _read_frontier_completion_sql() == committed_frontier_sql
    assert committed_frontier_sql[3] == [(2, committed_frontier.frontier_ref)]
    assert committed_frontier_sql[4] == [
        (1, initial_frontier.frontier_ref),
        (2, committed_frontier.frontier_ref),
    ]
    assert committed_frontier_sql[5] == [
        (
            action_job.job_id,
            action_attempt,
            committed_frontier.revision,
            committed_frontier.frontier_ref,
        )
    ]

    cas_consumer = FileSystemCAS(tmp_path / "generic-frontier-artifacts")
    committed_basis_manifest = cas_consumer.get_manifest(committed_frontier.basis_ref)
    committed_basis_bytes = cas_consumer.get_bytes(committed_frontier.basis_ref)
    manifest_bound_cas_consumer = GenericModelInputEvaluationBasisV1.model_validate_json(
        committed_basis_bytes
    )
    assert committed_basis_manifest.kind == committed_frontier.basis_ref.kind
    assert artifact_manifest_profile_sha256(committed_basis_manifest) == (
        committed_frontier.basis_ref.manifest_profile_sha256
    )
    assert manifest_bound_cas_consumer == replacement_basis
    assert manifest_bound_cas_consumer.content_hash == committed_frontier.basis_content_hash

    wrong_manifest_profile = frontier_helpers._sha(
        f"forged-profile:{committed_frontier.basis_ref.artifact_id}"
    )
    wrong_profile_same_artifact_ref = committed_frontier.basis_ref.model_copy(
        update={"manifest_profile_sha256": wrong_manifest_profile}
    )
    assert wrong_profile_same_artifact_ref.artifact_id == committed_frontier.basis_ref.artifact_id
    assert (
        wrong_profile_same_artifact_ref.manifest_profile_sha256
        != committed_frontier.basis_ref.manifest_profile_sha256
    )
    with pytest.raises(
        (FileNotFoundError, ArtifactIntegrityError, ArtifactOwnershipError)
    ) as manifest_profile_refusal:
        cas_consumer.get_manifest(wrong_profile_same_artifact_ref)
    assert manifest_profile_refusal.value is not None

    # Keep the typed use, job and terminal event intact. Change only the
    # selected profile in the durable delivery receipt.
    changed_payload = json.loads(json.dumps(committed_completion_outbox.payload))
    changed_payload["progress"]["generic_model_input_current_use"]["replacement_basis_ref"][
        "manifest_profile_sha256"
    ] = wrong_manifest_profile
    assert (
        committed_reader._execute(
            "UPDATE control_outbox_events SET payload_json = ? WHERE event_id = ?",
            (json.dumps(changed_payload), committed_completion_outbox_id),
        )
        == 1
    )
    assert (
        committed_reader.get_job_terminal_source_event_record(action_job.job_id)
        == committed_terminal_event
    )
    with pytest.raises(
        RuntimeError, match="generic_model_input_use_completion_mismatch"
    ) as altered:
        committed_reader.get_generic_model_input_use(
            key=frontier_key, action_job_id=action_job.job_id
        )
    altered_outcome = str(altered.value)


def test_postgres_lease_lock_timeout_leaves_one_retryable_unleased_job(
    postgres_dsn: str, tmp_path: Path
) -> None:
    """Distinguish a rolled-back SQL lock timeout from a terminal application refusal."""
    psycopg = importlib.import_module("psycopg")
    conninfo = importlib.import_module("psycopg.conninfo")
    options = conninfo.conninfo_to_dict(postgres_dsn).get("options", "")
    bounded = conninfo.make_conninfo(postgres_dsn, options=f"{options} -clock_timeout=150ms")
    store = ControlPlaneStore(
        backend="postgres", sqlite_path=tmp_path / "unused", postgres_dsn=bounded
    )
    pending = frontier_helpers._create_job(
        store, job_id="lock-probe", kind="acquisition", run_id="lock-probe-run"
    )
    with psycopg.connect(postgres_dsn) as blocker:
        blocker.execute("LOCK TABLE control_jobs IN ACCESS EXCLUSIVE MODE")
        with pytest.raises(psycopg.errors.LockNotAvailable) as exc:
            store.lease_next_job(worker_id="blocked")
        sqlstate = exc.value.sqlstate
        assert sqlstate == "55P03"
    reader = ControlPlaneStore(
        backend="postgres", sqlite_path=tmp_path / "unused-reader", postgres_dsn=postgres_dsn
    )
    after_timeout = reader.get_job(pending.job_id)
    assert after_timeout == pending
    transitions = reader.list_job_state_transitions(pending.job_id)
    assert transitions == ["pending"]
    assert [e.topic for e in reader.list_outbox_events(state=None)] == ["control.job.created"]
    retried = reader.lease_next_job(worker_id="available")
    assert retried is not None and retried.job_id == pending.job_id and retried.attempt == 1
    assert retried.lease_owner == "available"
