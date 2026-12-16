#!/usr/bin/env python3
"""Migrate tenant-scoped data from DuckDB to PostgreSQL."""

from __future__ import annotations

import argparse
import importlib
import json
import re
import struct
import sys
import uuid
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb

from tools.lib.imports import repo_root_from

if __package__ in {None, ""}:
    sys.path.insert(0, str(repo_root_from(__file__)))

from tools.lib.fs import normalize_filesystem_path
from tools.lib.sql import (
    render_qualified_identifier,
    validate_qualified_sql_identifier,
    validate_sql_identifier,
)
from tools.ops_runners.migrations.contracts import validate_helper_binding

TABLES = [
    "world.world_facts",
    "world.world_nodes",
    "world.world_edges",
    "world.world_events",
    "world.claims",
    "world.claim_citations",
    "world.doc_sources",
    "world.doc_versions",
    "world.doc_fragments",
    "world.conflict_sets",
    "world.conflict_members",
    "world.trust_assessments",
    "world.quality_reports",
    "public.macro_history",
    "public.agents_snapshot",
    "public.run_records",
]

_VALIDATED_TABLES = tuple(
    render_qualified_identifier(
        *validate_qualified_sql_identifier(table, kind="table", min_parts=2, max_parts=2)
    )
    for table in TABLES
)
_EXPECTED_TENANT_POLICY = "tenant_id=current_setting'app.current_tenant'::text,true::uuid"
_MAIN_PUBLIC_SOURCE_TABLES = frozenset(
    {"public.macro_history", "public.agents_snapshot", "public.run_records"}
)
_STAGE_ORDINAL_COLUMN = "migration_source_ordinal"


@dataclass(frozen=True, slots=True)
class _TargetTableSpec:
    """Target-typed staging and exact-multiset statements for one registered table."""

    columns: tuple[str, ...]
    column_types: tuple[str, ...]
    tenant_id: uuid.UUID
    stage_name: str
    create_stage_sql: str
    insert_stage_sql: str
    readback_stage_sql: str
    explain_delta_sql: str
    insert_delta_sql: str
    remaining_rows_sql: str


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse database-copy arguments."""
    parser = argparse.ArgumentParser(description="DuckDB -> PostgreSQL tenant migration")
    parser.add_argument("--duckdb-path", required=True)
    parser.add_argument("--pg-dsn", required=True)
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--batch-size", type=int, default=2000)
    parser.add_argument("--dry-run", action="store_true")
    return parser.parse_args(argv)


def _load_psycopg() -> Any:
    """Load Psycopg before opening the source, including for dry runs."""
    try:
        return importlib.import_module("psycopg")
    except ModuleNotFoundError as exc:
        if exc.name != "psycopg":
            raise
        raise SystemExit("psycopg is required. Install policy-engine[migrations].") from exc


def _present_source_tables(duck: Any) -> dict[str, str]:
    """Census registered names and map only legacy Fabric tables from DuckDB main."""
    print(
        "source_table_selector=information_schema.tables schemas=world,public,main "
        f"registered={len(_VALIDATED_TABLES)}"
    )
    rows = duck.execute(
        "SELECT table_schema, table_name, table_type FROM information_schema.tables "
        "WHERE table_schema IN ('world', 'public', 'main')"
    ).fetchall()
    observed = {f"{schema}.{table}": str(kind) for schema, table, kind in rows}
    selected: dict[str, str] = {}
    registered_present: list[str] = []
    registered_absent: list[str] = []
    ambiguous: dict[str, tuple[str, ...]] = {}

    for table in _VALIDATED_TABLES:
        _schema, name = table.split(".", maxsplit=1)
        candidates = [table]
        if table in _MAIN_PUBLIC_SOURCE_TABLES:
            candidates.append(f"main.{name}")
        matches = tuple(candidate for candidate in candidates if candidate in observed)
        if not matches:
            registered_absent.append(table)
            continue
        registered_present.append(table)
        if len(matches) > 1:
            ambiguous[table] = matches
        else:
            relation = matches[0]
            if observed[relation] != "BASE TABLE":
                raise ValueError(f"registered source {relation} must be a physical base table")
            selected[table] = relation

    print(
        "source_table_census "
        f"registered_present={','.join(registered_present) or '<none>'} "
        f"registered_absent={','.join(registered_absent) or '<none>'}"
    )
    if ambiguous:
        print(
            "source_relation_ambiguities "
            + ",".join(f"{target}=[{','.join(matches)}]" for target, matches in ambiguous.items())
        )
        raise ValueError(
            "ambiguous registered source relation exists in both main and public: "
            + ", ".join(ambiguous)
        )
    print(
        "source_relation_map "
        + ",".join(f"{target}<-{physical}" for target, physical in selected.items())
    )
    if not selected:
        raise ValueError("DuckDB contains none of the registered migration source tables")
    return selected


def _column_names(description: Any, *, table: str) -> tuple[str, ...]:
    """Validate a source or target result's real column names."""
    if not description:
        raise ValueError(f"{table} has no columns")
    names = tuple(validate_sql_identifier(str(column[0]), kind="column") for column in description)
    if len(names) != len(set(names)):
        raise ValueError(f"{table} contains duplicate column names")
    return names


def _source_columns(duck: Any, table: str, source_relation: str) -> tuple[str, ...]:
    """Read source shape without consuming or mutating the source."""
    try:
        result = duck.execute(f"SELECT * FROM {source_relation} LIMIT 0")
    except Exception as exc:
        raise RuntimeError(
            f"failed to inspect registered source table {table} at {source_relation}"
        ) from exc
    columns = _column_names(result.description, table=table)
    print(
        f"source_table_shape_read={table} source_relation={source_relation} "
        f"columns={','.join(columns)}"
    )
    return columns


def _copy_columns(source_columns: tuple[str, ...]) -> tuple[str, ...]:
    """Add the explicit destination tenant only to an unscoped legacy source."""
    if "tenant_id" in source_columns:
        return source_columns
    return (*source_columns, "tenant_id")


def _validated_source_batches(
    duck: Any,
    table: str,
    expected_columns: tuple[str, ...],
    tenant_id: uuid.UUID,
    batch_size: int,
    *,
    source_relation: str,
) -> Iterator[list[tuple[Any, ...]]]:
    """Read bounded batches and refuse rows outside the declared tenant."""
    try:
        source = duck.execute(f"SELECT * FROM {source_relation}")
    except Exception as exc:
        raise RuntimeError(
            f"failed to read registered source table {table} at {source_relation}"
        ) from exc
    columns = _column_names(source.description, table=table)
    if columns != expected_columns:
        raise ValueError(f"{table} source columns changed during migration planning")
    tenant_position = columns.index("tenant_id") if "tenant_id" in columns else None

    while True:
        try:
            rows = source.fetchmany(batch_size)
        except Exception as exc:
            raise RuntimeError(
                f"failed while reading registered source table {table} at {source_relation}"
            ) from exc
        if not rows:
            break
        prepared: list[tuple[Any, ...]] = []
        for row in rows:
            if len(row) != len(columns):
                raise ValueError(f"{table} returned a row with a mismatched column count")
            values = list(row)
            if tenant_position is None:
                values.append(tenant_id)
            else:
                source_tenant = values[tenant_position]
                if source_tenant is None:
                    raise ValueError(f"{table} contains a row with unknown source tenant")
                try:
                    parsed_tenant = uuid.UUID(str(source_tenant))
                except (AttributeError, TypeError, ValueError) as exc:
                    raise ValueError(f"{table} contains an invalid source tenant") from exc
                if parsed_tenant != tenant_id:
                    raise ValueError(f"{table} contains a row for a different tenant")
                values[tenant_position] = tenant_id
            prepared.append(tuple(values))
        yield prepared


def _json_object_without_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Refuse JSON objects whose duplicate keys PostgreSQL JSONB would collapse."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def _json_semantic_value(value: Any) -> Any:
    if not isinstance(value, str):
        raise ValueError("JSON round-trip values must be text")
    return json.loads(
        value,
        parse_float=Decimal,
        parse_int=Decimal,
        object_pairs_hook=_json_object_without_duplicate_keys,
    )


def _number_as_decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value
    if type(value) is int:
        return Decimal(value)
    if type(value) is float:
        return Decimal.from_float(value)
    return None


def _value_preserved(source: Any, staged: Any, target_type: str) -> bool:
    """Compare a source value with its target-typed PostgreSQL staging readback."""
    if source is None or staged is None:
        return source is None and staged is None
    if target_type == "json":
        return isinstance(source, str) and isinstance(staged, str) and source == staged
    if target_type == "jsonb":
        try:
            return _json_semantic_value(source) == _json_semantic_value(staged)
        except (TypeError, ValueError, json.JSONDecodeError):
            return False
    if target_type == "uuid":
        try:
            source_uuid = source if isinstance(source, uuid.UUID) else uuid.UUID(str(source))
        except (AttributeError, TypeError, ValueError):
            return False
        return source_uuid == staged

    if isinstance(source, bool) or isinstance(staged, bool):
        return type(source) is bool and type(staged) is bool and source is staged
    if type(source) is float and type(staged) is float:
        return struct.pack("!d", source) == struct.pack("!d", staged)

    source_number = _number_as_decimal(source)
    staged_number = _number_as_decimal(staged)
    if source_number is not None or staged_number is not None:
        if source_number is None or staged_number is None or type(source) is not type(staged):
            return False
        if source_number.is_nan() or staged_number.is_nan():
            return (
                source_number.is_nan()
                and staged_number.is_nan()
                and source_number.is_signed() == staged_number.is_signed()
            )
        if source_number.is_zero() and staged_number.is_zero():
            return source_number.is_signed() == staged_number.is_signed()
        return source_number == staged_number

    if isinstance(source, (bytes, bytearray, memoryview)) or isinstance(
        staged, (bytes, bytearray, memoryview)
    ):
        try:
            return bytes(source) == bytes(staged)
        except (TypeError, ValueError):
            return False
    if isinstance(source, (list, tuple)) or isinstance(staged, (list, tuple)):
        return (
            isinstance(source, (list, tuple))
            and isinstance(staged, (list, tuple))
            and len(source) == len(staged)
            and all(
                _value_preserved(left, right, "")
                for left, right in zip(source, staged, strict=True)
            )
        )
    if isinstance(source, Mapping) or isinstance(staged, Mapping):
        return (
            isinstance(source, Mapping)
            and isinstance(staged, Mapping)
            and source.keys() == staged.keys()
            and all(_value_preserved(source[key], staged[key], "") for key in source)
        )
    if type(source) is not type(staged):
        return False
    try:
        return bool(source == staged)
    except (TypeError, ValueError):
        return False


def _verify_staged_batch(
    cursor: Any,
    table: str,
    spec: _TargetTableSpec,
    source_rows: list[tuple[Any, ...]],
    first_ordinal: int,
) -> None:
    """Check one bounded batch after PostgreSQL has applied target column casts."""
    cursor.execute(
        spec.readback_stage_sql,
        (first_ordinal, first_ordinal + len(source_rows)),
    )
    staged_rows = cursor.fetchall()
    if len(staged_rows) != len(source_rows):
        raise RuntimeError(f"{table} staging readback returned an incomplete source batch")
    for offset, (source_row, staged_row) in enumerate(zip(source_rows, staged_rows, strict=True)):
        ordinal, *staged_values = staged_row
        expected_ordinal = first_ordinal + offset
        if ordinal != expected_ordinal or len(staged_values) != len(spec.columns):
            raise RuntimeError(f"{table} staging readback lost source-row ordering")
        for column, source_value, staged_value, target_type in zip(
            spec.columns, source_row, staged_values, spec.column_types, strict=True
        ):
            if not _value_preserved(source_value, staged_value, target_type):
                raise ValueError(
                    f"{table}.{column} changed after PostgreSQL {target_type} cast "
                    f"at source ordinal {ordinal}"
                )


def _normalized_policy_expression(value: object) -> str | None:
    """Normalize PostgreSQL's rendered form of the required tenant predicate."""
    if not isinstance(value, str):
        return None
    compact = re.sub(r"\s+", "", value).lower().replace("pg_catalog.", "")
    return compact.replace("(", "").replace(")", "")


def _require_rls_role(cursor: Any) -> None:
    """Refuse superuser and BYPASSRLS connections that would evade tenant scope."""
    cursor.execute("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user")
    role = cursor.fetchone()
    if role is None or bool(role[0]) or bool(role[1]):
        raise ValueError("PostgreSQL migration role must not bypass row-level security")


def _require_tenant_rls(cursor: Any, table: str) -> None:
    """Require the target's published forced-RLS policy before copying rows."""
    schema, table_name = table.split(".", maxsplit=1)
    cursor.execute(
        "SELECT c.relrowsecurity, c.relforcerowsecurity "
        "FROM pg_catalog.pg_class AS c "
        "JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace "
        "WHERE n.nspname = %s AND c.relname = %s AND c.relkind IN ('r', 'p')",
        (schema, table_name),
    )
    security = cursor.fetchone()
    if security != (True, True):
        raise ValueError(f"{table} target does not have ENABLE and FORCE ROW LEVEL SECURITY")

    cursor.execute(
        "SELECT policyname, permissive, roles, cmd, qual, with_check "
        "FROM pg_policies WHERE schemaname = %s AND tablename = %s",
        (schema, table_name),
    )
    policies = cursor.fetchall()
    if len(policies) != 1:
        raise ValueError(f"{table} target does not have exactly one tenant policy")
    policy_name, permissive, roles, command, using, with_check = policies[0]
    role_names = (
        {str(role).lower() for role in roles} if isinstance(roles, (list, tuple)) else set()
    )
    if (
        policy_name != f"tenant_access_{table_name}"
        or str(permissive).upper() != "PERMISSIVE"
        or role_names != {"public"}
        or str(command).upper() != "ALL"
        or _normalized_policy_expression(using) != _EXPECTED_TENANT_POLICY
        or _normalized_policy_expression(with_check) != _EXPECTED_TENANT_POLICY
    ):
        raise ValueError(f"{table} target tenant policy does not match the migration contract")


def _target_table_spec(
    cursor: Any,
    table: str,
    columns: tuple[str, ...],
    tenant_id: uuid.UUID,
) -> _TargetTableSpec:
    """Resolve target types and multiset statements before inserting any source rows."""
    schema, table_name = table.split(".", maxsplit=1)
    cursor.execute(
        "SELECT column_name, is_nullable, column_default, is_identity, is_generated, data_type "
        "FROM information_schema.columns "
        "WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position",
        (schema, table_name),
    )
    target_rows = cursor.fetchall()
    if not target_rows:
        raise ValueError(f"PostgreSQL target table is missing: {table}")

    target_columns = tuple(
        validate_sql_identifier(str(row[0]), kind="target column") for row in target_rows
    )
    if len(target_columns) != len(set(target_columns)):
        raise ValueError(f"PostgreSQL target table has duplicate columns: {table}")
    missing_source = sorted(set(columns) - set(target_columns))
    if missing_source:
        raise ValueError(f"{table} target is missing source columns: {missing_source!r}")
    if "tenant_id" not in target_columns:
        raise ValueError(f"{table} target has no tenant_id column")

    data_types = {str(row[0]): str(row[5]).lower() for row in target_rows}
    column_types = tuple(data_types[column] for column in columns)
    if data_types["tenant_id"] != "uuid":
        raise ValueError(f"{table} target tenant_id must have PostgreSQL UUID type")
    if _STAGE_ORDINAL_COLUMN in columns:
        raise ValueError(f"{table} source uses a reserved migration staging column")
    required_missing = sorted(
        name
        for name, is_nullable, default, is_identity, is_generated, _data_type in target_rows
        if name not in columns
        and str(is_nullable).upper() == "NO"
        and default is None
        and str(is_identity).upper() != "YES"
        and str(is_generated or "NEVER").upper() == "NEVER"
    )
    if required_missing:
        raise ValueError(
            f"{table} target requires columns absent from source: {required_missing!r}"
        )
    generated_present = sorted(
        name
        for name, _nullable, _default, _identity, is_generated, _data_type in target_rows
        if name in columns and str(is_generated or "NEVER").upper() != "NEVER"
    )
    if generated_present:
        raise ValueError(f"{table} source includes generated target columns: {generated_present!r}")

    stage_name = validate_sql_identifier(
        f"migration_stage_{schema}_{table_name}", kind="temporary table"
    )
    ordinal_column = validate_sql_identifier(_STAGE_ORDINAL_COLUMN, kind="temporary column")
    selected = ", ".join(columns)
    stage_columns = ", ".join(
        f"%s::{data_types[column]}" if data_types[column] in {"json", "jsonb"} else "%s"
        for column in columns
    )
    stage_readback_columns = ", ".join(
        f"{column}::text AS {column}" if data_types[column] in {"json", "jsonb"} else column
        for column in columns
    )
    comparison = ", ".join(
        f"{column}::text AS {column}" if data_types[column] == "json" else column
        for column in columns
    )
    insertion_projection = ", ".join(
        f"{column}::json" if data_types[column] == "json" else column for column in columns
    )
    difference = (
        f"SELECT {comparison} FROM pg_temp.{stage_name} "
        f"EXCEPT ALL SELECT {comparison} FROM {table} WHERE tenant_id = %s"
    )
    return _TargetTableSpec(
        columns=columns,
        column_types=column_types,
        tenant_id=tenant_id,
        stage_name=stage_name,
        create_stage_sql=(
            f"CREATE TEMP TABLE {stage_name} ON COMMIT DROP "
            f"AS SELECT {selected}, NULL::bigint AS {ordinal_column} "
            f"FROM {table} WITH NO DATA"
        ),
        insert_stage_sql=(
            f"INSERT INTO pg_temp.{stage_name} ({selected}, {ordinal_column}) "
            f"VALUES ({stage_columns}, %s)"
        ),
        readback_stage_sql=(
            f"SELECT {ordinal_column}, {stage_readback_columns} "
            f"FROM pg_temp.{stage_name} WHERE {ordinal_column} >= %s "
            f"AND {ordinal_column} < %s ORDER BY {ordinal_column}"
        ),
        explain_delta_sql=f"EXPLAIN INSERT INTO {table} ({selected}) "
        f"SELECT {insertion_projection} FROM ({difference}) AS missing",
        insert_delta_sql=f"INSERT INTO {table} ({selected}) "
        f"SELECT {insertion_projection} FROM ({difference}) AS missing",
        remaining_rows_sql=f"SELECT count(*) FROM ({difference}) AS missing",
    )


def _count_source_rows(
    duck: Any,
    table: str,
    source_columns: tuple[str, ...],
    tenant_id: uuid.UUID,
    batch_size: int,
    *,
    source_relation: str,
) -> int:
    """Run the same source and tenant validation used by the real copy."""
    count = 0
    for batch in _validated_source_batches(
        duck,
        table,
        source_columns,
        tenant_id,
        batch_size,
        source_relation=source_relation,
    ):
        count += len(batch)
    return count


def _stage_source_rows(
    duck: Any,
    cursor: Any,
    table: str,
    source_columns: tuple[str, ...],
    spec: _TargetTableSpec,
    tenant_id: uuid.UUID,
    batch_size: int,
    *,
    source_relation: str,
) -> int:
    """Validate and stage rows in bounded batches, checking PostgreSQL's casts."""
    count = 0
    for batch in _validated_source_batches(
        duck,
        table,
        source_columns,
        tenant_id,
        batch_size,
        source_relation=source_relation,
    ):
        first_ordinal = count
        records = [(*row, first_ordinal + index) for index, row in enumerate(batch)]
        cursor.executemany(spec.insert_stage_sql, records)
        _verify_staged_batch(cursor, table, spec, batch, first_ordinal)
        count += len(batch)
    return count


def _publish_staged_rows(cursor: Any, table: str, spec: _TargetTableSpec, count: int) -> int:
    """Insert the source multiset delta and verify that every source occurrence exists."""
    cursor.execute(spec.insert_delta_sql, (spec.tenant_id,))
    inserted = cursor.rowcount
    if type(inserted) is not int or inserted < 0 or inserted > count:
        raise RuntimeError(f"{table} PostgreSQL did not report an exact inserted-row count")
    cursor.execute(spec.remaining_rows_sql, (spec.tenant_id,))
    remaining = cursor.fetchone()
    if remaining is None or remaining[0] != 0:
        raise RuntimeError(f"{table} target does not contain the complete source row multiset")
    return inserted


def _tenant_assignment_basis(source_columns: tuple[str, ...], row_count: int) -> str:
    """Describe the tenant input without claiming independent ownership verification."""
    if row_count == 0:
        return "no_source_rows"
    if "tenant_id" in source_columns:
        return "source_tenant_id_checked_against_cli"
    return "operator_assertion_from_cli_not_verified"


def main(argv: Sequence[str] | None = None) -> int:
    """Validate and copy registered tenant rows from a read-only DuckDB source."""
    args = parse_args(argv) if argv is not None else parse_args()
    validate_helper_binding(
        "duckdb_to_postgresql",
        expected_implementation="tools.ops_runners.migrations.migrate_duckdb_to_pg",
        expected_route_kind="database_copy",
    )
    tenant_id = uuid.UUID(args.tenant_id)
    duckdb_path = normalize_filesystem_path(
        Path(args.duckdb_path),
        kind="DuckDB path",
        must_exist=True,
        allow_directory=False,
    )
    if args.batch_size <= 0:
        raise SystemExit("--batch-size must be positive")

    # Check even for dry-run, before DuckDB is opened, so a partial profile cannot
    # appear to qualify the registered database route.
    psycopg = _load_psycopg()
    duck = duckdb.connect(str(duckdb_path), read_only=True)
    try:
        source_relations = _present_source_tables(duck)
        source_tables = tuple(source_relations)
        source_columns = {
            table: _source_columns(duck, table, source_relations[table]) for table in source_tables
        }

        if args.dry_run:
            migrated_total = 0
            for table in source_tables:
                columns = source_columns[table]
                count = _count_source_rows(
                    duck,
                    table,
                    columns,
                    tenant_id,
                    args.batch_size,
                    source_relation=source_relations[table],
                )
                basis = _tenant_assignment_basis(columns, count)
                if count == 0:
                    print(f"skip {table}: no rows tenant_assignment_basis={basis}")
                    continue
                migrated_total += count
                print(
                    f"dry-run {table}: {count} rows, "
                    f"columns={', '.join(_copy_columns(columns))} "
                    f"tenant_assignment_basis={basis}"
                )
            print(f"dry-run completed: validated_rows={migrated_total}")
            return 0

        table_results: list[tuple[str, int, int, str]] = []
        with psycopg.connect(args.pg_dsn) as pg, pg.cursor() as cursor:
            cursor.execute(
                "SELECT set_config('app.current_tenant', %s, true)",
                (str(tenant_id),),
            )
            _require_rls_role(cursor)
            for table in source_tables:
                cursor.execute(f"LOCK TABLE {table} IN SHARE ROW EXCLUSIVE MODE")
            for table in source_tables:
                _require_tenant_rls(cursor, table)
            specs = {
                table: _target_table_spec(
                    cursor,
                    table,
                    _copy_columns(source_columns[table]),
                    tenant_id,
                )
                for table in source_tables
            }
            for table in source_tables:
                spec = specs[table]
                cursor.execute(spec.create_stage_sql)
                cursor.execute(spec.explain_delta_sql, (tenant_id,))
                cursor.fetchall()

            source_counts = {
                table: _stage_source_rows(
                    duck,
                    cursor,
                    table,
                    source_columns[table],
                    specs[table],
                    tenant_id,
                    args.batch_size,
                    source_relation=source_relations[table],
                )
                for table in source_tables
            }
            for table in source_tables:
                count = source_counts[table]
                inserted = _publish_staged_rows(cursor, table, specs[table], count)
                basis = _tenant_assignment_basis(source_columns[table], count)
                table_results.append((table, inserted, count - inserted, basis))

        for table, inserted, already_present, basis in table_results:
            print(
                f"migrated {table}: inserted={inserted}, "
                f"already_present={already_present} tenant_assignment_basis={basis}"
            )
        inserted_total = sum(inserted for _table, inserted, _present, _basis in table_results)
        already_present_total = sum(present for _table, _inserted, present, _basis in table_results)
        print(
            "migration completed: "
            f"selected_tables={len(table_results)} inserted_rows={inserted_total}, "
            f"already_present_rows={already_present_total}"
        )
        return 0
    finally:
        duck.close()


if __name__ == "__main__":
    raise SystemExit(main())
