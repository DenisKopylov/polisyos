"""Verify the deployed tenant predicate using an opt-in private PostgreSQL role."""

from __future__ import annotations

import hashlib
import os
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from polisyos.core.security.cell import CellSpec, CellTier, TenantSpec
from polisyos.core.security.db_backend import PostgresBackend
from polisyos.core.security.registry import CellRegistry
from polisyos.core.security.tenant_context import tenant_scope

psycopg = pytest.importorskip("psycopg")
PG_DSN = os.environ.get("POLISYOS_TEST_PG_DSN", "")
pytestmark = pytest.mark.skipif(not PG_DSN, reason="POLISYOS_TEST_PG_DSN is not set")

TENANT_A = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
TENANT_B = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
TENANT_C = "cccccccc-cccc-cccc-cccc-cccccccccccc"
REGION = "us-gov-west-1"
LOCAL_ID = "same-local-id"
PAYLOAD = "same-value"
DIGEST = "sha256:" + hashlib.sha256(PAYLOAD.encode()).hexdigest()


@pytest.fixture
def backend() -> Iterator[PostgresBackend]:
    be = PostgresBackend(PG_DSN)
    be.connect()
    try:
        yield be
    finally:
        be.close()


@pytest.fixture
def rls_schema(backend: PostgresBackend) -> Iterator[str]:
    schema = f"rls_test_{uuid.uuid4().hex}"
    table = f'"{schema}".records'
    with backend.transaction():
        role = backend.fetchall(
            "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
        )[0]
        assert role == (False, False), "RLS exercise requires an ordinary non-bypass role"
        backend.execute(f'CREATE SCHEMA "{schema}"')
        backend.execute(
            f"CREATE TABLE {table} ("
            "tenant_id UUID NOT NULL, cell_id UUID NOT NULL, local_id TEXT NOT NULL, "
            "digest TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY (tenant_id, local_id))"
        )
        backend.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        backend.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        # Route through the registry, then enforce the deployed predicate under an
        # unprivileged table owner. Never execute a migration from the test checkout.
        predicate = "tenant_id = current_setting('app.current_tenant', true)::uuid"
        production = (
            Path(__file__).resolve().parents[4] / "ops/migrations/db/003_rls_enable.sql"
        ).read_text(encoding="utf-8")
        policy = f"USING ({predicate})\n    WITH CHECK ({predicate})"
        assert (
            f"CREATE POLICY tenant_access_macro_history ON public.macro_history\n    {policy};"
            in production
        )
        backend.execute(f"CREATE POLICY tenant_access_records ON {table} {policy}")
        assert backend.fetchall(
            "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE oid = %s::regclass",
            [table],
        ) == [(True, True)]
    yield schema
    with backend.transaction():
        backend.execute(f'DROP SCHEMA "{schema}" CASCADE')


def _cell_registry() -> CellRegistry:
    registry = CellRegistry()
    shared = CellSpec(tier=CellTier.SHARED, region=REGION, max_tenants=2)
    separate = CellSpec(tier=CellTier.SHARED, region=REGION, max_tenants=1)
    registry.register_cell(shared)
    registry.register_cell(separate)
    registry.register_tenant(
        TenantSpec(tenant_id=TENANT_A, name="Tenant A", region=REGION), shared.cell_id
    )
    registry.register_tenant(
        TenantSpec(tenant_id=TENANT_B, name="Tenant B", region=REGION), shared.cell_id
    )
    registry.register_tenant(
        TenantSpec(tenant_id=TENANT_C, name="Tenant C", region=REGION), separate.cell_id
    )
    return registry


@contextmanager
def _tenant_db_scope(
    backend: PostgresBackend, registry: CellRegistry, tenant_id: str
) -> Iterator[None]:
    """Use registry placement for routing; database RLS checks the tenant identity."""
    resolution = registry.resolve(tenant_id)
    with tenant_scope(backend, tenant_id=resolution.tenant_id, cell_id=resolution.cell_id):
        yield


def _records(schema: str, statement: str) -> str:
    return (
        psycopg.sql.SQL(statement)
        .format(records=psycopg.sql.Identifier(schema, "records"))
        .as_string()
    )


def _insert_same_row(
    backend: PostgresBackend, schema: str, registry: CellRegistry, tenant_id: str
) -> None:
    cell_id = registry.resolve(tenant_id).cell_id
    backend.execute(
        _records(
            schema,
            "INSERT INTO {records} (tenant_id, cell_id, local_id, digest, payload) VALUES (%s, %s, %s, %s, %s)",
        ),
        [tenant_id, cell_id, LOCAL_ID, DIGEST, PAYLOAD],
    )


def _visible_rows(backend: PostgresBackend, schema: str) -> list[tuple[str, ...]]:
    return backend.fetchall(
        _records(
            schema,
            "SELECT tenant_id::text, cell_id::text, local_id, digest, payload FROM {records} ORDER BY tenant_id::text",
        )
    )


def _seed_three_tenants(backend: PostgresBackend, schema: str, registry: CellRegistry) -> None:
    assert registry.resolve(TENANT_A).cell_id == registry.resolve(TENANT_B).cell_id
    assert registry.resolve(TENANT_A).cell_id != registry.resolve(TENANT_C).cell_id
    for tenant_id in (TENANT_A, TENANT_B, TENANT_C):
        with backend.transaction(), _tenant_db_scope(backend, registry, tenant_id):
            _insert_same_row(backend, schema, registry, tenant_id)


def test_rls_isolates_identical_local_rows_and_nested_scopes(
    backend: PostgresBackend, rls_schema: str
) -> None:
    registry = _cell_registry()
    _seed_three_tenants(backend, rls_schema, registry)

    with backend.transaction(), _tenant_db_scope(backend, registry, TENANT_A):
        assert _visible_rows(backend, rls_schema) == [
            (TENANT_A, registry.resolve(TENANT_A).cell_id, LOCAL_ID, DIGEST, PAYLOAD)
        ]
        with _tenant_db_scope(backend, registry, TENANT_B):
            assert _visible_rows(backend, rls_schema) == [
                (TENANT_B, registry.resolve(TENANT_B).cell_id, LOCAL_ID, DIGEST, PAYLOAD)
            ]
        assert _visible_rows(backend, rls_schema) == [
            (TENANT_A, registry.resolve(TENANT_A).cell_id, LOCAL_ID, DIGEST, PAYLOAD)
        ]

    with backend.transaction(), _tenant_db_scope(backend, registry, TENANT_C):
        assert _visible_rows(backend, rls_schema) == [
            (TENANT_C, registry.resolve(TENANT_C).cell_id, LOCAL_ID, DIGEST, PAYLOAD)
        ]


def test_rls_missing_scope_on_new_and_reused_connections(
    backend: PostgresBackend, rls_schema: str
) -> None:
    registry = _cell_registry()
    _seed_three_tenants(backend, rls_schema, registry)
    # A connection that has never selected a scope has no such setting.
    fresh = PostgresBackend(PG_DSN)
    try:
        with fresh.transaction():
            assert fresh.fetchall("SELECT current_setting('app.current_tenant', true)") == [(None,)]
            assert _visible_rows(fresh, rls_schema) == []
    finally:
        fresh.close()

    # PostgreSQL retains the empty setting after a transaction-local assignment.
    # Under the deployed UUID cast this is an explicit refusal, not another tenant.
    with pytest.raises(psycopg.errors.InvalidTextRepresentation) as refusal:
        with backend.transaction():
            assert backend.fetchall("SELECT current_setting('app.current_tenant', true)") == [("",)]
            _visible_rows(backend, rls_schema)
    assert refusal.value.sqlstate == "22P02"
    with backend.transaction(), _tenant_db_scope(backend, registry, TENANT_B):
        assert _visible_rows(backend, rls_schema) == [
            (TENANT_B, registry.resolve(TENANT_B).cell_id, LOCAL_ID, DIGEST, PAYLOAD)
        ]


def test_rls_rejects_cross_tenant_writes_and_preserves_own_writes(
    backend: PostgresBackend, rls_schema: str
) -> None:
    registry = _cell_registry()
    _seed_three_tenants(backend, rls_schema, registry)

    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with backend.transaction(), _tenant_db_scope(backend, registry, TENANT_A):
            cell_b = registry.resolve(TENANT_B).cell_id
            backend.execute(
                _records(
                    rls_schema,
                    "INSERT INTO {records} (tenant_id, cell_id, local_id, digest, payload) VALUES (%s, %s, %s, %s, %s)",
                ),
                [TENANT_B, cell_b, "foreign-insert", DIGEST, PAYLOAD],
            )

    with backend.transaction(), _tenant_db_scope(backend, registry, TENANT_A):
        assert (
            backend.fetchall(
                _records(
                    rls_schema,
                    "UPDATE {records} SET payload = %s WHERE tenant_id = %s RETURNING local_id",
                ),
                ["stolen", TENANT_B],
            )
            == []
        )
        assert (
            backend.fetchall(
                _records(
                    rls_schema, "DELETE FROM {records} WHERE tenant_id = %s RETURNING local_id"
                ),
                [TENANT_B],
            )
            == []
        )
        assert backend.fetchall(
            _records(
                rls_schema,
                "UPDATE {records} SET payload = %s WHERE tenant_id = %s RETURNING payload",
            ),
            ["updated-a", TENANT_A],
        ) == [("updated-a",)]

    with backend.transaction(), _tenant_db_scope(backend, registry, TENANT_B):
        assert _visible_rows(backend, rls_schema) == [
            (TENANT_B, registry.resolve(TENANT_B).cell_id, LOCAL_ID, DIGEST, PAYLOAD)
        ]
    with backend.transaction(), _tenant_db_scope(backend, registry, TENANT_A):
        assert backend.fetchall(
            _records(rls_schema, "DELETE FROM {records} WHERE tenant_id = %s RETURNING local_id"),
            [TENANT_A],
        ) == [(LOCAL_ID,)]
        assert _visible_rows(backend, rls_schema) == []

    survivors = {}
    for tenant in (TENANT_B, TENANT_C):
        with backend.transaction(), _tenant_db_scope(backend, registry, tenant):
            survivors[tenant] = _visible_rows(backend, rls_schema)
            assert survivors[tenant] == [
                (tenant, registry.resolve(tenant).cell_id, LOCAL_ID, DIGEST, PAYLOAD)
            ]


def test_interrupted_transaction_cannot_publish_an_unfinished_tenant_write(
    backend: PostgresBackend, rls_schema: str
) -> None:
    registry = _cell_registry()
    with (
        pytest.raises(KeyboardInterrupt),
        backend.transaction(),
        _tenant_db_scope(backend, registry, TENANT_A),
    ):
        _insert_same_row(backend, rls_schema, registry, TENANT_A)
        raise KeyboardInterrupt

    with backend.transaction(), _tenant_db_scope(backend, registry, TENANT_B):
        _insert_same_row(backend, rls_schema, registry, TENANT_B)
        with (
            pytest.raises(ValueError, match="canceled"),
            _tenant_db_scope(backend, registry, TENANT_A),
        ):
            raise ValueError("canceled")
        assert _visible_rows(backend, rls_schema) == [
            (TENANT_B, registry.resolve(TENANT_B).cell_id, LOCAL_ID, DIGEST, PAYLOAD)
        ]

    with backend.transaction(), _tenant_db_scope(backend, registry, TENANT_A):
        assert _visible_rows(backend, rls_schema) == []
