from __future__ import annotations

import struct
import uuid
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tools.ops_runners.migrations import migrate_duckdb_to_pg as migration

_POLICY = "tenant_id = current_setting('app.current_tenant'::text, true)::uuid"


class _DuckResult:
    def __init__(
        self,
        *,
        rows: list[tuple[Any, ...]] | None = None,
        columns: tuple[str, ...] = (),
    ) -> None:
        self._rows = list(rows or [])
        self._offset = 0
        self.description = tuple((column, "VARCHAR") for column in columns)

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self._rows

    def fetchmany(self, size: int) -> list[tuple[Any, ...]]:
        rows = self._rows[self._offset : self._offset + size]
        self._offset += len(rows)
        return rows


class _DuckConnection:
    def __init__(
        self,
        tables: dict[str, tuple[tuple[str, ...], list[tuple[Any, ...]]]],
        *,
        read_error: BaseException | None = None,
    ) -> None:
        self.tables = tables
        self.read_error = read_error
        self.closed = False

    def execute(self, query: str) -> _DuckResult:
        if "information_schema.tables" in query:
            return _DuckResult(
                rows=[(*table.split(".", maxsplit=1), "BASE TABLE") for table in self.tables]
            )
        if query.startswith("SELECT * FROM ") and query.endswith(" LIMIT 0"):
            table = query.removeprefix("SELECT * FROM ").removesuffix(" LIMIT 0")
            columns, _rows = self.tables[table]
            return _DuckResult(columns=columns)
        if query.startswith("SELECT * FROM "):
            table = query.removeprefix("SELECT * FROM ")
            if self.read_error is not None:
                raise self.read_error
            columns, rows = self.tables[table]
            return _DuckResult(rows=rows, columns=columns)
        raise AssertionError(f"Unexpected DuckDB query: {query}")

    def close(self) -> None:
        self.closed = True


class _PsycopgUnavailableForDryRun:
    def connect(self, *_args: object, **_kwargs: object) -> None:
        pytest.fail("dry run must not connect to PostgreSQL")


class _PgDatabase:
    def __init__(self) -> None:
        self.tables: dict[str, list[tuple[Any, ...]]] = {}
        self.columns: dict[str, tuple[tuple[Any, ...], ...]] = {}
        self.unique_keys: dict[str, tuple[tuple[str, ...], ...]] = {}
        self.stages: dict[str, tuple[str, tuple[str, ...], list[tuple[int, tuple[Any, ...]]]]] = {}
        self.tenant_scope: str | None = None
        self.tenant_scopes: list[str] = []
        self.connect_count = 0
        self.rls_enabled = True
        self.target_database = "targetdb"
        self.target_database_oid = 16384
        self.target_role = "polisyos_app"
        self.target_system_identifier: str | None = "76561198000000000"
        self.system_identifier_sqlstate: str | None = None
        self.server_address: str | None = "127.0.0.1"
        self.server_port: int | None = 5432
        self.configured_port = 5432
        self.client_host: str | None = "db.example"
        self.target_relkind = "r"
        self.target_has_inheritance = False
        self.user_triggers: list[str] = []
        self.rewrite_rules: list[str] = []
        self.on_commit: Callable[[], None] | None = None
        self.commit_count = 0
        self.transaction_statements: list[str] = []
        self.cursor_names: list[str | None] = []

    def define_table(
        self,
        table: str,
        columns: tuple[tuple[str, str, str], ...],
        *,
        unique_keys: tuple[tuple[str, ...], ...] = (),
    ) -> None:
        self.tables.setdefault(table, [])
        self.unique_keys[table] = unique_keys
        type_names = {
            "character varying": "varchar",
            "double precision": "float8",
            "integer": "int4",
            "uuid": "uuid",
            "real": "float4",
            "json": "json",
            "jsonb": "jsonb",
        }
        self.columns[table] = tuple(
            (
                name,
                nullable,
                default,
                "NO",
                "NEVER",
                data_type,
                "pg_catalog",
                type_names.get(data_type, data_type),
                None,
                None,
                None,
                None,
                None,
                ordinal,
            )
            for ordinal, (name, nullable, default, data_type) in enumerate(columns, start=1)
        )

    def connect(self, _dsn: str) -> _PgConnection:
        self.connect_count += 1
        return _PgConnection(self)


class _PgSqlError(Exception):
    def __init__(self, sqlstate: str) -> None:
        super().__init__(f"PostgreSQL error {sqlstate}")
        self.sqlstate = sqlstate


class _PgCursor:
    def __init__(self, database: _PgDatabase) -> None:
        self.database = database
        self._rows: list[tuple[Any, ...]] = []
        self._offset = 0
        self._one: tuple[Any, ...] | None = None
        self.rowcount = -1

    def __enter__(self) -> _PgCursor:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def execute(self, query: str, params: tuple[Any, ...] = ()) -> _PgCursor:
        self._rows = []
        self._offset = 0
        self._one = None
        self.rowcount = -1
        if query.startswith(
            ("SET TRANSACTION ", "SAVEPOINT ", "ROLLBACK TO SAVEPOINT ", "RELEASE SAVEPOINT ")
        ):
            self.database.transaction_statements.append(query)
            return self
        if query.startswith("SELECT system_identifier::text FROM pg_catalog.pg_control_system()"):
            if self.database.system_identifier_sqlstate is not None:
                raise _PgSqlError(self.database.system_identifier_sqlstate)
            self._one = (self.database.target_system_identifier,)
            return self
        if query.startswith("SELECT d.datname, d.oid, current_user"):
            assert "unix_socket_directories" not in query
            self._one = (
                self.database.target_database,
                self.database.target_database_oid,
                self.database.target_role,
                "170000",
                "",
                self.database.server_address,
                self.database.server_port,
                self.database.configured_port,
            )
            return self
        if query.startswith("SELECT set_config("):
            self.database.tenant_scope = str(params[0])
            self.database.tenant_scopes.append(str(params[0]))
            return self
        if query.startswith("SELECT rolname, rolsuper, rolbypassrls"):
            self._one = (self.database.target_role, False, False)
            return self
        if query.startswith("LOCK TABLE "):
            return self
        if query.startswith("SELECT c.oid, c.relkind, c.relrowsecurity"):
            if self.database.target_relkind == "r":
                enabled = self.database.rls_enabled
                self._one = (4242, "r", enabled, enabled)
            return self
        if query.startswith("SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_inherits"):
            self._one = (self.database.target_has_inheritance,)
            return self
        if query.startswith("SELECT tgname FROM pg_catalog.pg_trigger"):
            self._rows = [(name,) for name in self.database.user_triggers]
            return self
        if query.startswith("SELECT rulename FROM pg_catalog.pg_rewrite"):
            self._rows = [(name,) for name in self.database.rewrite_rules]
            return self
        if query.startswith("SELECT policyname, permissive, roles, cmd, qual, with_check"):
            table = str(params[1])
            self._rows = [
                (f"tenant_access_{table}", "PERMISSIVE", ["public"], "ALL", _POLICY, _POLICY)
            ]
            return self
        if "FROM information_schema.columns" in query:
            table = f"{params[0]}.{params[1]}"
            self._rows = list(self.database.columns.get(table, ()))
            return self
        if (
            query.startswith("SELECT ")
            and query.count(" FROM ") == 1
            and " WHERE tenant_id = %s" in query
        ):
            projection, table_part = query.removeprefix("SELECT ").split(" FROM ", 1)
            table = table_part.split(" WHERE ", 1)[0]
            target_columns = [str(row[0]) for row in self.database.columns.get(table, ())]
            selected_columns = []
            for expression in projection.split(", "):
                if " AS " in expression:
                    expression = expression.split(" AS ", 1)[0].removesuffix("::text")
                selected_columns.append(expression.removesuffix("::text"))
            positions = [target_columns.index(column) for column in selected_columns]
            tenant_position = target_columns.index("tenant_id")
            tenant_id = params[0]
            self._rows = [
                tuple(row[position] for position in positions)
                for row in self.database.tables.get(table, ())
                if row[tenant_position] == tenant_id
            ]
            return self
        if query.startswith("CREATE TEMP TABLE "):
            stage_name = query.split()[3]
            columns_text = query.split(" AS SELECT ", 1)[1].split(" FROM ", 1)[0]
            table = query.split(" FROM ", 1)[1].split(" WITH NO DATA", 1)[0]
            columns = tuple(
                column
                for column in columns_text.split(", ")
                if not column.endswith(" AS migration_source_ordinal")
            )
            self.database.stages[stage_name] = (table, columns, [])
            return self
        if query.startswith("SELECT migration_source_ordinal,"):
            stage_name = query.split("FROM pg_temp.", 1)[1].split()[0]
            first, end = params
            _table, _columns, rows = self.database.stages[stage_name]
            self._rows = [
                (ordinal, *values) for ordinal, values in sorted(rows) if first <= ordinal < end
            ]
            return self
        if query.startswith("EXPLAIN INSERT INTO "):
            return self
        if query.startswith("INSERT INTO ") and "EXCEPT ALL" in query:
            target = query.removeprefix("INSERT INTO ").split(" (", 1)[0]
            stage_name = query.split("FROM pg_temp.", 1)[1].split()[0]
            stage_table, columns, staged_rows = self.database.stages[stage_name]
            source_rows = [values for _ordinal, values in staged_rows]
            assert stage_table == target
            tenant_position = columns.index("tenant_id")
            tenant_id = params[0]
            target_rows = [
                row for row in self.database.tables[target] if row[tenant_position] == tenant_id
            ]
            remaining = Counter(target_rows)
            inserted: list[tuple[Any, ...]] = []
            for row in source_rows:
                if remaining[row]:
                    remaining[row] -= 1
                else:
                    inserted.append(row)
            for row in inserted:
                for unique_key in self.database.unique_keys.get(target, ()):
                    positions = tuple(columns.index(name) for name in unique_key)
                    key = tuple(row[position] for position in positions)
                    if any(
                        tuple(existing[position] for position in positions) == key
                        for existing in self.database.tables[target]
                    ):
                        raise RuntimeError("duplicate key violates unique constraint")
            self.database.tables[target].extend(inserted)
            self.rowcount = len(inserted)
            return self
        if query.startswith("SELECT count(*) FROM (") and "EXCEPT ALL" in query:
            stage_name = query.split("FROM pg_temp.", 1)[1].split()[0]
            target, columns, staged_rows = self.database.stages[stage_name]
            source_rows = [values for _ordinal, values in staged_rows]
            tenant_position = columns.index("tenant_id")
            tenant_id = params[0]
            target_rows = [
                row for row in self.database.tables[target] if row[tenant_position] == tenant_id
            ]
            remaining = Counter(target_rows)
            missing = 0
            for row in source_rows:
                if remaining[row]:
                    remaining[row] -= 1
                else:
                    missing += 1
            self._one = (missing,)
            return self
        if query.startswith("INSERT INTO pg_temp."):
            stage_name = query.removeprefix("INSERT INTO pg_temp.").split(" ", 1)[0]
            _table, _columns, rows = self.database.stages[stage_name]
            rows.extend((int(row[-1]), tuple(row[:-1])) for row in params)
            self.rowcount = len(params)
            return self
        raise AssertionError(f"Unexpected PostgreSQL query: {query}")

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self._rows

    def fetchmany(self, size: int) -> list[tuple[Any, ...]]:
        rows = self._rows[self._offset : self._offset + size]
        self._offset += len(rows)
        return rows

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._one

    def executemany(self, query: str, records: list[tuple[Any, ...]]) -> None:
        assert query.startswith("INSERT INTO pg_temp.")
        stage_name = query.removeprefix("INSERT INTO pg_temp.").split(" ", 1)[0]
        table, columns, rows = self.database.stages[stage_name]
        target_types = {str(row[0]): str(row[5]).lower() for row in self.database.columns[table]}
        for record in records:
            values = list(record[:-1])
            for index, column in enumerate(columns):
                if target_types[column] == "real" and type(values[index]) is float:
                    values[index] = struct.unpack("!f", struct.pack("!f", values[index]))[0]
            rows.append((int(record[-1]), tuple(values)))
        self.rowcount = len(records)


class _PgConnection:
    def __init__(self, database: _PgDatabase) -> None:
        self.database = database
        self.info = SimpleNamespace(host=database.client_host)
        self._snapshot: dict[str, list[tuple[Any, ...]]] = {}
        self._old_tenant_scope: str | None = None
        self._committed = False

    def __enter__(self) -> _PgConnection:
        self._snapshot = {table: list(rows) for table, rows in self.database.tables.items()}
        self._old_tenant_scope = self.database.tenant_scope
        return self

    def __exit__(self, exc_type: object, *_args: object) -> None:
        if exc_type is not None and not self._committed:
            self.database.tables = self._snapshot
        self.database.stages.clear()
        self.database.tenant_scope = self._old_tenant_scope

    def commit(self) -> None:
        self._committed = True
        self.database.commit_count += 1
        if self.database.on_commit is not None:
            self.database.on_commit()

    def cursor(self, name: str | None = None) -> _PgCursor:
        self.database.cursor_names.append(name)
        return _PgCursor(self.database)


class _Psycopg:
    def __init__(self, database: _PgDatabase) -> None:
        self.database = database

    def connect(self, dsn: str) -> _PgConnection:
        return self.database.connect(dsn)


def _source_file(tmp_path: Path) -> Path:
    path = tmp_path / "source.duckdb"
    path.write_bytes(b"test source placeholder")
    return path


def _arguments(source_path: Path, tenant_id: uuid.UUID, *, dry_run: bool) -> list[str]:
    return [
        "--duckdb-path",
        str(source_path),
        "--pg-dsn",
        "postgresql://unused",
        "--tenant-id",
        str(tenant_id),
        "--batch-size",
        "2",
        *(["--dry-run"] if dry_run else []),
    ]


def _bind_duckdb(
    monkeypatch: pytest.MonkeyPatch,
    factory: Callable[[], _DuckConnection],
) -> list[_DuckConnection]:
    opened: list[_DuckConnection] = []

    def connect_source(_path: str, *, read_only: bool) -> _DuckConnection:
        assert read_only is True
        connection = factory()
        opened.append(connection)
        return connection

    monkeypatch.setattr(migration.duckdb, "connect", connect_source)
    return opened


def _database_with_table(table: str, *, macro_value_type: str = "double precision") -> _PgDatabase:
    database = _PgDatabase()
    if table == "world.world_facts":
        database.define_table(
            table,
            (
                ("fact_id", "NO", None, "character varying"),
                ("value", "YES", None, "character varying"),
                ("tenant_id", "NO", None, "uuid"),
            ),
            unique_keys=(("fact_id",),),
        )
    elif table == "public.macro_history":
        database.define_table(
            table,
            (
                ("run_id", "NO", None, "character varying"),
                ("step", "NO", None, "integer"),
                ("value", "YES", None, macro_value_type),
                ("tenant_id", "NO", None, "uuid"),
            ),
        )
    else:
        raise AssertionError(table)
    return database


def test_missing_psycopg_refuses_before_opening_read_only_source(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    source_path = _source_file(tmp_path)
    real_import = migration.importlib.import_module

    def import_without_psycopg(name: str, package: str | None = None) -> Any:
        if name == "psycopg":
            raise ModuleNotFoundError("No module named 'psycopg'", name="psycopg")
        return real_import(name, package)

    monkeypatch.setattr(migration.importlib, "import_module", import_without_psycopg)
    monkeypatch.setattr(
        migration.duckdb,
        "connect",
        lambda *_args, **_kwargs: pytest.fail("driver must be checked before source open"),
    )
    with pytest.raises(SystemExit, match="Install policy-engine\[migrations\]"):
        migration.main(_arguments(source_path, uuid.uuid4(), dry_run=True))


def test_dry_run_uses_read_only_source_and_shared_tenant_validation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tenant_id = uuid.uuid4()
    source = _DuckConnection(
        {"world.world_facts": (("fact_id", "value"), [("fact-1", "grounded")])}
    )
    opened = _bind_duckdb(monkeypatch, lambda: source)
    monkeypatch.setattr(migration, "_load_psycopg", lambda: _PsycopgUnavailableForDryRun())

    assert migration.main(_arguments(_source_file(tmp_path), tenant_id, dry_run=True)) == 0
    assert opened == [source]
    assert source.closed
    output = capsys.readouterr().out
    assert "dry-run world.world_facts: 1 rows" in output
    assert "registered_present=world.world_facts" in output
    assert "world.world_nodes" in output and "public.run_records" in output
    assert "registered_absent=" in output and "public.macro_history" in output


def test_no_registered_source_is_not_a_successful_empty_migration(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    source = _DuckConnection({})
    _bind_duckdb(monkeypatch, lambda: source)
    monkeypatch.setattr(migration, "_load_psycopg", lambda: _PsycopgUnavailableForDryRun())

    with pytest.raises(ValueError, match="none of the registered migration source tables"):
        migration.main(_arguments(_source_file(tmp_path), uuid.uuid4(), dry_run=True))
    assert source.closed


def test_read_error_for_present_table_is_not_reported_as_missing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    source = _DuckConnection(
        {"world.world_facts": (("fact_id", "value"), [])},
        read_error=OSError("source storage read failed"),
    )
    _bind_duckdb(monkeypatch, lambda: source)
    monkeypatch.setattr(migration, "_load_psycopg", lambda: _PsycopgUnavailableForDryRun())

    with pytest.raises(
        RuntimeError, match=r"failed to read registered source table world\.world_facts"
    ) as error:
        migration.main(_arguments(_source_file(tmp_path), uuid.uuid4(), dry_run=True))
    assert isinstance(error.value.__cause__, OSError)
    assert source.closed


def test_foreign_source_tenant_is_rejected_before_persistent_copy(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    tenant_id = uuid.uuid4()
    source = _DuckConnection(
        {
            "world.world_facts": (
                ("fact_id", "value", "tenant_id"),
                [("fact-1", "foreign", str(uuid.uuid4()))],
            )
        }
    )
    database = _database_with_table("world.world_facts")
    _bind_duckdb(monkeypatch, lambda: source)
    monkeypatch.setattr(migration, "_load_psycopg", lambda: _Psycopg(database))

    with pytest.raises(ValueError, match="different tenant"):
        migration.main(_arguments(_source_file(tmp_path), tenant_id, dry_run=False))
    assert database.tables["world.world_facts"] == []
    assert source.closed


def test_exact_repeat_preserves_duplicate_rows_without_a_primary_key(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    tenant_id = uuid.uuid4()
    duplicate = ("run-1", 1, None)
    source_rows = [duplicate, duplicate]

    def source_factory() -> _DuckConnection:
        return _DuckConnection(
            {"public.macro_history": (("run_id", "step", "value"), list(source_rows))}
        )

    database = _database_with_table("public.macro_history")
    _bind_duckdb(monkeypatch, source_factory)
    monkeypatch.setattr(migration, "_load_psycopg", lambda: _Psycopg(database))
    arguments = _arguments(_source_file(tmp_path), tenant_id, dry_run=False)

    assert migration.main(arguments) == 0
    original = list(database.tables["public.macro_history"])
    assert len(original) == 2
    assert migration.main(arguments) == 0
    assert database.tables["public.macro_history"] == original
    assert len(database.tables["public.macro_history"]) == 2
    assert database.tenant_scopes == [str(tenant_id), str(tenant_id)]


def test_unique_key_collision_aborts_the_transaction_without_overwrite(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    tenant_id = uuid.uuid4()
    source = _DuckConnection(
        {"world.world_facts": (("fact_id", "value"), [("fact-1", "new value")])}
    )
    database = _database_with_table("world.world_facts")
    original = ("fact-1", "old value", tenant_id)
    database.tables["world.world_facts"].append(original)
    _bind_duckdb(monkeypatch, lambda: source)
    monkeypatch.setattr(migration, "_load_psycopg", lambda: _Psycopg(database))

    with pytest.raises(RuntimeError, match="unique constraint"):
        migration.main(_arguments(_source_file(tmp_path), tenant_id, dry_run=False))
    assert database.tables["world.world_facts"] == [original]


@pytest.mark.parametrize(
    ("attribute", "value", "message"),
    [
        ("target_relkind", "p", "ordinary, non-partitioned"),
        ("target_has_inheritance", True, "inheritance or partitions"),
        ("user_triggers", ["custom_after_insert"], "unbounded user-defined trigger effects"),
        ("rewrite_rules", ["custom_write_rule"], "unbounded rewrite-rule effects"),
    ],
)
def test_target_with_unbounded_write_effects_is_blocked_before_copy(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    attribute: str,
    value: Any,
    message: str,
) -> None:
    tenant_id = uuid.uuid4()
    source = _DuckConnection(
        {"world.world_facts": (("fact_id", "value"), [("fact-1", "grounded")])}
    )
    database = _database_with_table("world.world_facts")
    setattr(database, attribute, value)
    _bind_duckdb(monkeypatch, lambda: source)
    monkeypatch.setattr(migration, "_load_psycopg", lambda: _Psycopg(database))

    with pytest.raises(ValueError, match=message):
        migration.main(_arguments(_source_file(tmp_path), tenant_id, dry_run=False))
    assert database.tables["world.world_facts"] == []


def test_target_without_forced_tenant_rls_is_blocked_before_copy(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    tenant_id = uuid.uuid4()
    source = _DuckConnection(
        {"world.world_facts": (("fact_id", "value"), [("fact-1", "grounded")])}
    )
    database = _database_with_table("world.world_facts")
    database.rls_enabled = False
    _bind_duckdb(monkeypatch, lambda: source)
    monkeypatch.setattr(migration, "_load_psycopg", lambda: _Psycopg(database))

    with pytest.raises(ValueError, match="ENABLE and FORCE ROW LEVEL SECURITY"):
        migration.main(_arguments(_source_file(tmp_path), tenant_id, dry_run=False))
    assert database.tables["world.world_facts"] == []


def test_main_schema_fabric_table_maps_to_public_and_reports_cli_tenant_assertion(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tenant_id = uuid.uuid4()
    rows = [("run-1", 1, None)]

    def source_factory() -> _DuckConnection:
        return _DuckConnection(
            {
                "main.macro_history": (("run_id", "step", "value"), list(rows)),
                "main.world_facts": (("fact_id", "value"), [("unmapped", "ignored")]),
            }
        )

    _bind_duckdb(monkeypatch, source_factory)
    monkeypatch.setattr(migration, "_load_psycopg", lambda: _PsycopgUnavailableForDryRun())
    source_path = _source_file(tmp_path)
    assert migration.main(_arguments(source_path, tenant_id, dry_run=True)) == 0
    dry_output = capsys.readouterr().out
    assert "public.macro_history<-main.macro_history" in dry_output
    assert "operator_assertion_from_cli_not_verified" in dry_output
    assert "main.world_facts" not in dry_output

    database = _database_with_table("public.macro_history")
    _bind_duckdb(monkeypatch, source_factory)
    monkeypatch.setattr(migration, "_load_psycopg", lambda: _Psycopg(database))
    assert migration.main(_arguments(source_path, tenant_id, dry_run=False)) == 0
    real_output = capsys.readouterr().out
    assert "operator_assertion_from_cli_not_verified" in real_output
    assert database.tables["public.macro_history"] == [("run-1", 1, None, tenant_id)]


def test_main_and_public_fabric_tables_are_rejected_as_ambiguous(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    row = ("run-1", 1, None)
    source = _DuckConnection(
        {
            "main.macro_history": (("run_id", "step", "value"), [row]),
            "public.macro_history": (("run_id", "step", "value"), [row]),
        }
    )
    _bind_duckdb(monkeypatch, lambda: source)
    monkeypatch.setattr(migration, "_load_psycopg", lambda: _PsycopgUnavailableForDryRun())

    with pytest.raises(ValueError, match="ambiguous registered source relation"):
        migration.main(_arguments(_source_file(tmp_path), uuid.uuid4(), dry_run=True))
    output = capsys.readouterr().out
    assert "registered_present=public.macro_history" in output
    assert "source_relation_ambiguities" in output
    assert source.closed


def test_lossy_target_float_cast_is_rejected_before_persistent_copy(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    tenant_id = uuid.uuid4()
    source = _DuckConnection(
        {"public.macro_history": (("run_id", "step", "value"), [("run-1", 1, 0.1)])}
    )
    database = _database_with_table("public.macro_history", macro_value_type="real")
    _bind_duckdb(monkeypatch, lambda: source)
    monkeypatch.setattr(migration, "_load_psycopg", lambda: _Psycopg(database))

    with pytest.raises(
        ValueError, match=r"macro_history\.value changed after PostgreSQL real cast"
    ):
        migration.main(_arguments(_source_file(tmp_path), tenant_id, dry_run=False))
    assert database.tables["public.macro_history"] == []
    assert source.closed


def test_jsonb_round_trip_accounts_for_normalization_and_duplicate_key_loss() -> None:
    assert migration._value_preserved(
        '{"x": 1, "y": 0.1}',
        '{"y":0.10,"x":1.0}',
        "jsonb",
    )
    assert not migration._value_preserved('{"x": 1, "x": 2}', '{"x": 2}', "jsonb")
    assert not migration._value_preserved('{"x": 1}', '{"x":1}', "json")


def test_numeric_cast_must_preserve_source_numeric_type() -> None:
    assert not migration._value_preserved(1.0, 1, "integer")
    assert migration._value_preserved(1, 1, "integer")
    assert migration._value_preserved(0.1, 0.1, "double precision")


def test_registered_view_cannot_stand_in_for_the_whole_source_table(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A filtered view with a registered name cannot establish row completeness."""
    import duckdb

    path = tmp_path / "view.duckdb"
    with duckdb.connect(str(path)) as db:
        db.execute("CREATE TABLE observed AS SELECT i AS step FROM range(2) AS t(i)")
        db.execute("CREATE VIEW macro_history AS SELECT * FROM observed WHERE step=0")
        assert db.execute("SELECT count(*) FROM macro_history").fetchone() == (1,)
    monkeypatch.setattr(migration, "_load_psycopg", lambda: _PsycopgUnavailableForDryRun())
    before = path.read_bytes()
    with pytest.raises(
        ValueError, match=r"registered source main\.macro_history must be a physical base table"
    ):
        migration.main(_arguments(path, uuid.uuid4(), dry_run=True))
    assert path.read_bytes() == before


_EXAMPLE_DSN = "postgresql://operator:do-not-record@database.invalid/targetdb"


def _prepare_database_copy(
    source_path: Path,
    tenant_id: uuid.UUID,
) -> migration.DatabaseCopyPlan:
    return migration.prepare_database_copy(
        duckdb_path=source_path,
        pg_dsn=_EXAMPLE_DSN,
        tenant_id=str(tenant_id),
        batch_size=2,
        expected_database="targetdb",
    )


def _macro_source_factory(
    rows: list[tuple[Any, ...]],
) -> Callable[[], _DuckConnection]:
    return lambda: _DuckConnection(
        {"public.macro_history": (("run_id", "step", "value"), list(rows))}
    )


def test_typed_multiset_digest_is_order_invariant_and_duplicate_sensitive() -> None:
    context = {"table": "public.macro_history", "tenant": "tenant-1"}
    left = migration._TypedMultisetDigest(context=context, columns=("value", "nullable"))
    right = migration._TypedMultisetDigest(context=context, columns=("value", "nullable"))
    fewer = migration._TypedMultisetDigest(context=context, columns=("value", "nullable"))
    for row in (("same", None), ("same", None), ("other", None)):
        left.add(row)
    for row in (("other", None), ("same", None), ("same", None)):
        right.add(row)
    for row in (("same", None), ("other", None)):
        fewer.add(row)
    assert left.finish() == right.finish()
    assert left.finish() != fewer.finish()


def test_target_numeric_digest_normalizes_only_accepted_numeric_scale() -> None:
    from decimal import Decimal

    context = {"table": "world.world_facts", "tenant": "tenant-1"}
    first = migration._TypedMultisetDigest(context=context, columns=("value",))
    second = migration._TypedMultisetDigest(context=context, columns=("value",))
    first.add((Decimal("1.0"),), ("numeric",))
    second.add((Decimal("1.00"),), ("numeric",))
    assert first.finish() == second.finish()


def test_source_fingerprint_refuses_a_duckdb_wal_sidecar(tmp_path: Path) -> None:
    source_path = _source_file(tmp_path)
    Path(f"{source_path}.wal").write_bytes(b"uncheckpointed")
    with pytest.raises(ValueError, match="WAL sidecar"):
        migration._fingerprint_source(source_path)


def test_prepare_database_copy_is_secret_free_read_only_and_repeatable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tenant_id = uuid.uuid4()
    source_path = _source_file(tmp_path)
    _bind_duckdb(monkeypatch, _macro_source_factory([("run-1", 1, None), ("run-1", 1, None)]))
    database = _database_with_table("public.macro_history")
    monkeypatch.setattr(migration, "_load_psycopg", lambda: _Psycopg(database))

    plan = _prepare_database_copy(source_path, tenant_id)
    repeated = _prepare_database_copy(source_path, tenant_id)

    assert plan.model_dump(mode="json") == repeated.model_dump(mode="json")
    assert plan.canonical_json_bytes() == repeated.canonical_json_bytes()
    assert plan.target_pre_state == "empty"
    assert plan.tables[0].source_row_count == 2
    assert plan.tables[0].tenant_assignment_basis == "operator_assertion_from_cli_not_verified"
    assert _EXAMPLE_DSN not in plan.canonical_json_bytes().decode("utf-8")
    assert "do-not-record" not in repr(plan.model_dump(mode="json"))
    assert str(source_path) not in repr(plan.model_dump(mode="json"))
    assert database.tables["public.macro_history"] == []
    assert database.transaction_statements == [
        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY",
        "SAVEPOINT migration_system_identity_probe",
        "RELEASE SAVEPOINT migration_system_identity_probe",
        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY",
        "SAVEPOINT migration_system_identity_probe",
        "RELEASE SAVEPOINT migration_system_identity_probe",
    ]
    assert database.cursor_names.count("migration_target_digest") == 2
    assert capsys.readouterr().out == ""


def test_target_identity_binds_unix_socket_and_optional_system_identifier() -> None:
    database = _PgDatabase()
    database.server_address = None
    database.server_port = None
    database.client_host = "/var/run/postgresql"
    cursor = _PgCursor(database)

    first = migration._target_database_identity(
        cursor, "targetdb", client_host=database.client_host
    )
    database.client_host = "/private/postgres-socket"
    second = migration._target_database_identity(
        cursor, "targetdb", client_host=database.client_host
    )
    database.target_system_identifier = "76561198000000001"
    third = migration._target_database_identity(
        cursor, "targetdb", client_host=database.client_host
    )

    assert first[3] != second[3]
    assert second[3] != third[3]
    assert "/var/run/postgresql" not in repr(first)
    assert "/private/postgres-socket" not in repr(second)

    with pytest.raises(ValueError, match="Unix-socket endpoint identity"):
        migration._target_database_identity(cursor, "targetdb", client_host=None)
    database.system_identifier_sqlstate = "42501"
    assert migration._optional_system_identifier(cursor, "170000") is None
    assert "SAVEPOINT migration_system_identity_probe" in database.transaction_statements
    assert (
        "ROLLBACK TO SAVEPOINT migration_system_identity_probe" in database.transaction_statements
    )
    assert "RELEASE SAVEPOINT migration_system_identity_probe" in database.transaction_statements


def test_prepare_database_copy_requires_exact_database_and_exact_generation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    tenant_id = uuid.uuid4()
    source_path = _source_file(tmp_path)
    database = _database_with_table("public.macro_history")
    _bind_duckdb(monkeypatch, _macro_source_factory([("run-1", 1, None)]))
    monkeypatch.setattr(migration, "_load_psycopg", lambda: _Psycopg(database))

    database.target_database = "wrong-database"
    with pytest.raises(ValueError, match="does not match expected database"):
        _prepare_database_copy(source_path, tenant_id)
    database.target_database = "targetdb"

    database.tables["public.macro_history"].append(("unrelated", 99, None, tenant_id))
    with pytest.raises(ValueError, match="neither empty nor the exact selected source"):
        _prepare_database_copy(source_path, tenant_id)


def test_prepare_database_copy_accepts_only_exact_existing_generation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    tenant_id = uuid.uuid4()
    source_path = _source_file(tmp_path)
    rows = [("run-1", 1, None), ("run-1", 1, None)]
    database = _database_with_table("public.macro_history")
    database.tables["public.macro_history"] = [(*row, tenant_id) for row in rows]
    _bind_duckdb(monkeypatch, _macro_source_factory(rows))
    monkeypatch.setattr(migration, "_load_psycopg", lambda: _Psycopg(database))

    plan = _prepare_database_copy(source_path, tenant_id)

    assert plan.target_pre_state == "exact_source"
    assert plan.tables[0].target_pre_row_count == 2
    assert (
        plan.tables[0].target_pre_multiset_sha256 == plan.tables[0].target_expected_multiset_sha256
    )


def test_execute_database_copy_is_atomic_and_confirms_exact_repeat(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tenant_id = uuid.uuid4()
    source_path = _source_file(tmp_path)
    rows = [("run-1", 1, None), ("run-1", 1, None)]
    database = _database_with_table("public.macro_history")
    _bind_duckdb(monkeypatch, _macro_source_factory(rows))
    monkeypatch.setattr(migration, "_load_psycopg", lambda: _Psycopg(database))
    plan = _prepare_database_copy(source_path, tenant_id)

    first = migration.execute_database_copy(
        plan,
        duckdb_path=source_path,
        pg_dsn=_EXAMPLE_DSN,
        batch_size=2,
    )
    second = migration.execute_database_copy(
        plan,
        duckdb_path=source_path,
        pg_dsn=_EXAMPLE_DSN,
        batch_size=2,
    )
    observed = _prepare_database_copy(source_path, tenant_id)

    assert first.outcome == "copied"
    assert first.tables[0].inserted_rows == 2
    assert second.outcome == "exact_repeat"
    assert second.tables[0].inserted_rows == 0
    assert second.tables[0].already_present_rows == 2
    assert database.tables["public.macro_history"] == [
        ("run-1", 1, None, tenant_id),
        ("run-1", 1, None, tenant_id),
    ]
    round_tripped = migration.DatabaseCopyResult.model_validate_json(first.canonical_json_bytes())
    assert first.canonical_json_bytes() == round_tripped.canonical_json_bytes()
    assert _EXAMPLE_DSN not in first.canonical_json_bytes().decode("utf-8")
    migration.validate_database_replay(plan, observed, first)
    migration.validate_database_replay(plan, observed, second)
    assert capsys.readouterr().out == ""


def test_source_change_during_postgres_commit_is_reported_after_commit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    tenant_id = uuid.uuid4()
    source_path = _source_file(tmp_path)
    database = _database_with_table("public.macro_history")
    rows = [("run-1", 1, None)]
    _bind_duckdb(monkeypatch, _macro_source_factory(rows))
    monkeypatch.setattr(migration, "_load_psycopg", lambda: _Psycopg(database))
    plan = _prepare_database_copy(source_path, tenant_id)
    database.on_commit = lambda: source_path.write_bytes(b"changed during commit")

    with pytest.raises(
        RuntimeError, match="DuckDB source bytes or filesystem identity changed after planning"
    ):
        migration.execute_database_copy(
            plan,
            duckdb_path=source_path,
            pg_dsn=_EXAMPLE_DSN,
            batch_size=2,
        )

    assert database.commit_count == 1
    assert database.tables["public.macro_history"] == [("run-1", 1, None, tenant_id)]


def test_execute_database_copy_rejects_changed_source_before_pg_connect(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    tenant_id = uuid.uuid4()
    source_path = _source_file(tmp_path)
    database = _database_with_table("public.macro_history")
    _bind_duckdb(monkeypatch, _macro_source_factory([("run-1", 1, None)]))
    monkeypatch.setattr(migration, "_load_psycopg", lambda: _Psycopg(database))
    plan = _prepare_database_copy(source_path, tenant_id)
    source_path.write_bytes(b"different source bytes")

    with pytest.raises(RuntimeError, match="does not match the prepared migration plan"):
        migration.execute_database_copy(
            plan,
            duckdb_path=source_path,
            pg_dsn=_EXAMPLE_DSN,
            batch_size=2,
        )
    assert database.connect_count == 1


def test_execute_database_copy_rolls_back_when_selected_rows_change(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    tenant_id = uuid.uuid4()
    source_path = _source_file(tmp_path)
    database = _database_with_table("public.macro_history")
    original_rows = [("run-1", 1, None)]
    changed_rows = [("run-1", 1, "changed")]
    opens = 0

    class _ChangingDuckConnection(_DuckConnection):
        def __init__(self) -> None:
            super().__init__(
                {"public.macro_history": (("run_id", "step", "value"), list(original_rows))}
            )
            self.row_reads = 0

        def execute(self, query: str) -> _DuckResult:
            if query.startswith("SELECT * FROM ") and not query.endswith(" LIMIT 0"):
                if self.row_reads:
                    self.tables["public.macro_history"] = (
                        ("run_id", "step", "value"),
                        list(changed_rows),
                    )
                self.row_reads += 1
            return super().execute(query)

    def source_factory() -> _DuckConnection:
        nonlocal opens
        opens += 1
        if opens == 1:
            return _DuckConnection(
                {"public.macro_history": (("run_id", "step", "value"), list(original_rows))}
            )
        return _ChangingDuckConnection()

    _bind_duckdb(monkeypatch, source_factory)
    monkeypatch.setattr(migration, "_load_psycopg", lambda: _Psycopg(database))
    plan = _prepare_database_copy(source_path, tenant_id)

    with pytest.raises(RuntimeError, match="typed source rows changed after planning"):
        migration.execute_database_copy(
            plan,
            duckdb_path=source_path,
            pg_dsn=_EXAMPLE_DSN,
            batch_size=2,
        )
    assert database.tables["public.macro_history"] == []


def test_validate_database_replay_rejects_a_tampered_result(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    tenant_id = uuid.uuid4()
    source_path = _source_file(tmp_path)
    database = _database_with_table("public.macro_history")
    _bind_duckdb(monkeypatch, _macro_source_factory([("run-1", 1, None)]))
    monkeypatch.setattr(migration, "_load_psycopg", lambda: _Psycopg(database))
    plan = _prepare_database_copy(source_path, tenant_id)
    result = migration.execute_database_copy(
        plan,
        duckdb_path=source_path,
        pg_dsn=_EXAMPLE_DSN,
        batch_size=2,
    )
    observed = _prepare_database_copy(source_path, tenant_id)
    corrupted_table = result.tables[0].model_copy(update={"already_present_rows": 1})
    corrupted = result.model_copy(update={"tables": (corrupted_table,)})

    with pytest.raises(ValueError, match="reconciliation does not match"):
        migration.validate_database_replay(plan, observed, corrupted)
