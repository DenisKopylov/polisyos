from __future__ import annotations

import struct
import uuid
from collections import Counter
from collections.abc import Callable
from pathlib import Path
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
        self.description = tuple((column,) for column in columns)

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

    def define_table(
        self,
        table: str,
        columns: tuple[tuple[str, str, str], ...],
        *,
        unique_keys: tuple[tuple[str, ...], ...] = (),
    ) -> None:
        self.tables.setdefault(table, [])
        self.unique_keys[table] = unique_keys
        self.columns[table] = tuple(
            (name, nullable, default, "NO", "NEVER", data_type)
            for name, nullable, default, data_type in columns
        )

    def connect(self, _dsn: str) -> _PgConnection:
        self.connect_count += 1
        return _PgConnection(self)


class _PgCursor:
    def __init__(self, database: _PgDatabase) -> None:
        self.database = database
        self._rows: list[tuple[Any, ...]] = []
        self._one: tuple[Any, ...] | None = None
        self.rowcount = -1

    def __enter__(self) -> _PgCursor:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def execute(self, query: str, params: tuple[Any, ...] = ()) -> _PgCursor:
        self._rows = []
        self._one = None
        self.rowcount = -1
        if query.startswith("SELECT set_config("):
            self.database.tenant_scope = str(params[0])
            self.database.tenant_scopes.append(str(params[0]))
            return self
        if query.startswith("SELECT rolsuper, rolbypassrls"):
            self._one = (False, False)
            return self
        if query.startswith("LOCK TABLE "):
            return self
        if query.startswith("SELECT c.relrowsecurity"):
            enabled = self.database.rls_enabled
            self._one = (enabled, enabled)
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
        self._snapshot: dict[str, list[tuple[Any, ...]]] = {}
        self._old_tenant_scope: str | None = None

    def __enter__(self) -> _PgConnection:
        self._snapshot = {table: list(rows) for table, rows in self.database.tables.items()}
        self._old_tenant_scope = self.database.tenant_scope
        return self

    def __exit__(self, exc_type: object, *_args: object) -> None:
        if exc_type is not None:
            self.database.tables = self._snapshot
        self.database.stages.clear()
        self.database.tenant_scope = self._old_tenant_scope

    def cursor(self) -> _PgCursor:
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
