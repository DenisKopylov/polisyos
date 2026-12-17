#!/usr/bin/env python3
"""Migrate tenant-scoped data from DuckDB to PostgreSQL."""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import os
import re
import stat
import struct
import sys
import uuid
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Literal

import duckdb
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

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
_MULTISET_ALGORITHM = "sha256-typed-row-sum-xor-square-multiset-v1"


type _Sha256 = Annotated[str, StringConstraints(pattern=r"^sha256:[0-9a-f]{64}$")]


class _DatabaseCopyModel(BaseModel):
    """Strict, immutable JSON contract for a database copy plan or result."""

    model_config = ConfigDict(
        extra="forbid", strict=True, frozen=True, revalidate_instances="always"
    )


class DatabaseCopyTablePlan(_DatabaseCopyModel):
    """Bind one source table, its tenant-scoped rows, and its admitted target state."""

    table: str
    source_relation: str
    source_columns: tuple[str, ...]
    source_column_types: tuple[str, ...]
    copy_columns: tuple[str, ...]
    target_column_types: tuple[str, ...]
    source_row_count: int = Field(ge=0)
    source_typed_multiset_sha256: _Sha256
    target_expected_multiset_sha256: _Sha256
    target_pre_row_count: int = Field(ge=0)
    target_pre_multiset_sha256: _Sha256
    target_pre_state: Literal["empty", "exact_source"]
    target_schema_sha256: _Sha256
    target_security_sha256: _Sha256
    tenant_assignment_basis: Literal[
        "no_source_rows",
        "source_tenant_id_checked_against_cli",
        "operator_assertion_from_cli_not_verified",
    ]


class DatabaseCopyPlan(_DatabaseCopyModel):
    """Deterministic, secret-free admission snapshot for one DuckDB-to-PostgreSQL copy."""

    schema_version: Literal["1.0"]
    digest_algorithm: Literal["sha256-typed-row-sum-xor-square-multiset-v1"]
    source_sha256: _Sha256
    source_size_bytes: int = Field(ge=0)
    source_device: int = Field(ge=0)
    source_inode: int = Field(ge=0)
    source_mtime_ns: int
    source_locator_sha256: _Sha256
    tenant_id: str
    expected_database: str
    target_pre_state: Literal["empty", "exact_source"]
    target_database: str
    target_database_oid: int
    target_role: str
    target_server_identity_sha256: _Sha256
    batch_size: int = Field(gt=0)
    tables: tuple[DatabaseCopyTablePlan, ...]

    def canonical_json_bytes(self) -> bytes:
        """Return stable JSON bytes suitable for a content-addressed receipt."""
        return _canonical_json_bytes(self.model_dump(mode="json"))

    @property
    def plan_sha256(self) -> str:
        """Return the content digest of this exact serialized plan."""
        return "sha256:" + hashlib.sha256(self.canonical_json_bytes()).hexdigest()


class DatabaseCopyTableResult(_DatabaseCopyModel):
    """Summarize source rows, verified target rows, and newly inserted occurrences."""

    table: str
    source_row_count: int = Field(ge=0)
    source_typed_multiset_sha256: _Sha256
    target_row_count: int = Field(ge=0)
    target_multiset_sha256: _Sha256
    inserted_rows: int = Field(ge=0)
    already_present_rows: int = Field(ge=0)
    tenant_assignment_basis: Literal[
        "no_source_rows",
        "source_tenant_id_checked_against_cli",
        "operator_assertion_from_cli_not_verified",
    ]


class DatabaseCopyResult(_DatabaseCopyModel):
    """Record deterministic, tenant-scoped reconciliation without publication authority."""

    schema_version: Literal["1.0"]
    outcome: Literal["copied", "exact_repeat", "empty_source"]
    plan_sha256: _Sha256
    source_sha256: _Sha256
    tenant_id: str
    target_database: str
    target_database_oid: int
    target_role: str
    target_server_identity_sha256: _Sha256
    tables: tuple[DatabaseCopyTableResult, ...]

    def canonical_json_bytes(self) -> bytes:
        """Return stable JSON bytes suitable for a content-addressed receipt."""
        return _canonical_json_bytes(self.model_dump(mode="json"))


@dataclass(frozen=True, slots=True)
class _SourceFingerprint:
    """Observed filesystem identity and bytes for one resolved DuckDB source."""

    path: Path
    sha256: str
    size_bytes: int
    device: int
    inode: int
    mtime_ns: int
    locator_sha256: str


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
    schema_sha256: str


def _canonical_json_bytes(value: Any) -> bytes:
    """Encode deterministic JSON without accepting non-finite bare values."""
    return json.dumps(
        value,
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def _payload_sha256(value: Any) -> str:
    """Hash canonical JSON as a labeled SHA-256 digest."""
    return "sha256:" + hashlib.sha256(_canonical_json_bytes(value)).hexdigest()


def _source_signature(info: os.stat_result) -> tuple[int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _assert_no_source_wal(path: Path) -> None:
    wal_path = Path(f"{path}.wal")
    if wal_path.exists() or wal_path.is_symlink():
        raise ValueError("DuckDB source has a WAL sidecar and is not an immutable input")


def _fingerprint_source(value: str | Path) -> _SourceFingerprint:
    """Resolve and hash one stable DuckDB file, refusing an adjacent WAL."""
    path = normalize_filesystem_path(
        value, kind="DuckDB path", must_exist=True, allow_directory=False
    )
    _assert_no_source_wal(path)
    before = path.stat()
    if not stat.S_ISREG(before.st_mode):
        raise ValueError("DuckDB source must be a regular file")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        opened_before = os.fstat(stream.fileno())
        if _source_signature(opened_before) != _source_signature(before):
            raise RuntimeError("DuckDB source changed while its fingerprint was opening")
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
        opened_after = os.fstat(stream.fileno())
    after = path.stat()
    _assert_no_source_wal(path)
    signature = _source_signature(before)
    if signature != _source_signature(opened_after) or signature != _source_signature(after):
        raise RuntimeError("DuckDB source changed while its bytes were being fingerprinted")
    return _SourceFingerprint(
        path=path,
        sha256="sha256:" + digest.hexdigest(),
        size_bytes=before.st_size,
        device=before.st_dev,
        inode=before.st_ino,
        mtime_ns=before.st_mtime_ns,
        locator_sha256="sha256:" + hashlib.sha256(os.fsencode(str(path))).hexdigest(),
    )


def _require_same_source(expected: _SourceFingerprint, value: str | Path) -> _SourceFingerprint:
    """Rehash the resolved source and require the exact prepared file identity."""
    actual = _fingerprint_source(value)
    if actual != expected:
        raise RuntimeError("DuckDB source bytes or filesystem identity changed after planning")
    return actual


def _commit_and_recheck_source(
    connection: Any,
    expected: _SourceFingerprint,
    result: DatabaseCopyResult,
) -> DatabaseCopyResult:
    """Commit PostgreSQL, then recheck the source.

    A cross-database rollback is unavailable if this final check detects drift.
    """
    connection.commit()
    _require_same_source(expected, expected.path)
    return result


def _decimal_atom(value: Decimal) -> dict[str, Any]:
    parts = value.as_tuple()
    exponent: int | str = parts.exponent if isinstance(parts.exponent, int) else str(parts.exponent)
    return {
        "type": "decimal",
        "sign": parts.sign,
        "digits": "".join(str(digit) for digit in parts.digits),
        "exponent": exponent,
    }


def _json_decimal_atom(value: Decimal) -> dict[str, Any]:
    """Canonicalize JSONB numbers by numeric value, as PostgreSQL equality does."""
    if not value.is_finite():
        raise ValueError("non-finite JSON numbers are not admissible")
    parts = value.as_tuple()
    digits = list(parts.digits)
    exponent = int(parts.exponent)
    if not any(digits):
        return {"type": "json_number", "sign": 0, "digits": "0", "exponent": 0}
    while len(digits) > 1 and digits[-1] == 0:
        digits.pop()
        exponent += 1
    return {
        "type": "json_number",
        "sign": parts.sign,
        "digits": "".join(str(digit) for digit in digits),
        "exponent": exponent,
    }


def _json_value_atom(value: Any) -> Any:
    """Encode a JSON tree with PostgreSQL JSONB's object and numeric equality."""
    if value is None:
        return {"type": "null"}
    if isinstance(value, bool):
        return {"type": "boolean", "value": value}
    if isinstance(value, str):
        return {"type": "string", "value": value}
    if isinstance(value, Decimal):
        return _json_decimal_atom(value)
    if type(value) is int:
        return _json_decimal_atom(Decimal(value))
    if type(value) is float:
        return _json_decimal_atom(Decimal(str(value)))
    if isinstance(value, (list, tuple)):
        return {"type": "array", "items": [_json_value_atom(item) for item in value]}
    if isinstance(value, Mapping):
        if any(not isinstance(key, str) for key in value):
            raise TypeError("JSON object keys must be strings")
        return {
            "type": "object",
            "items": [[key, _json_value_atom(value[key])] for key in sorted(value)],
        }
    raise TypeError(f"unsupported JSON value type: {type(value).__name__}")


def _typed_atom(value: Any, target_type: str | None = None) -> Any:
    """Encode a row value with type tags and only declared target equivalences."""
    if value is None:
        return {"type": "null"}
    if target_type == "uuid":
        try:
            parsed = value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
        except (AttributeError, TypeError, ValueError) as exc:
            raise ValueError("source value cannot be represented by the target UUID") from exc
        return {"type": "uuid", "value": parsed.hex}
    if target_type == "json":
        if not isinstance(value, str):
            raise TypeError("JSON source values must be text")
        return {"type": "json_text", "value": value}
    if target_type == "jsonb":
        parsed = _json_semantic_value(value) if isinstance(value, str) else value
        return _json_value_atom(parsed)
    if isinstance(value, bool):
        return {"type": "boolean", "value": value}
    if isinstance(value, uuid.UUID):
        return {"type": "uuid", "value": value.hex}
    if type(value) is int:
        return {"type": "integer", "value": str(value)}
    if isinstance(value, Decimal):
        if target_type in {"numeric", "decimal"}:
            if value.is_nan():
                return {"type": "decimal", "special": "nan", "sign": value.is_signed()}
            if value.is_infinite():
                return {
                    "type": "decimal",
                    "special": "infinity",
                    "sign": value.is_signed(),
                }
            parts = value.as_tuple()
            digits = list(parts.digits)
            exponent = (
                int(parts.exponent) if isinstance(parts.exponent, int) else str(parts.exponent)
            )
            if value.is_finite() and not any(digits):
                digits = [0]
                exponent = 0
            elif value.is_finite():
                while len(digits) > 1 and digits[-1] == 0:
                    digits.pop()
                    exponent += 1
            return {
                "type": "decimal",
                "sign": parts.sign,
                "digits": "".join(str(digit) for digit in digits),
                "exponent": exponent,
            }
        return _decimal_atom(value)
    if type(value) is float:
        return {"type": "float64", "bits": struct.pack("!d", value).hex()}
    if isinstance(value, str):
        return {"type": "string", "value": value}
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"type": "bytes", "value": bytes(value).hex()}
    if isinstance(value, datetime):
        normalized = value
        if target_type == "timestamp with time zone" and value.utcoffset() is not None:
            normalized = value.astimezone(UTC)
        return {
            "type": "datetime",
            "value": normalized.isoformat(timespec="microseconds"),
            "fold": normalized.fold,
        }
    if isinstance(value, date):
        return {"type": "date", "value": value.isoformat()}
    if isinstance(value, time):
        return {
            "type": "time",
            "value": value.isoformat(timespec="microseconds"),
            "fold": value.fold,
        }
    if isinstance(value, timedelta):
        return {
            "type": "timedelta",
            "days": value.days,
            "seconds": value.seconds,
            "microseconds": value.microseconds,
        }
    if isinstance(value, (list, tuple)):
        return {"type": "sequence", "items": [_typed_atom(item) for item in value]}
    if isinstance(value, Mapping):
        keyed = [(_canonical_json_bytes(_typed_atom(key)), key) for key in value]
        return {
            "type": "mapping",
            "items": [
                [_typed_atom(key), _typed_atom(value[key])]
                for _encoded_key, key in sorted(keyed, key=lambda item: item[0])
            ],
        }
    raise TypeError(f"unsupported migration value type: {type(value).__name__}")


class _TypedMultisetDigest:
    """Order-invariant, duplicate-sensitive digest with fixed memory use."""

    def __init__(self, *, context: Mapping[str, Any], columns: tuple[str, ...]) -> None:
        self.context = dict(context)
        self.columns = columns
        self.count = 0
        self._sum = 0
        self._xor = 0
        self._sum_squares = 0

    def add(self, row: tuple[Any, ...], target_types: tuple[str, ...] | None = None) -> None:
        if len(row) != len(self.columns):
            raise ValueError("typed multiset row does not match its declared columns")
        if target_types is not None and len(target_types) != len(row):
            raise ValueError("target type list does not match its declared columns")
        values = [
            _typed_atom(value, target_types[index] if target_types is not None else None)
            for index, value in enumerate(row)
        ]
        row_hash = hashlib.sha256(
            _canonical_json_bytes({"columns": self.columns, "values": values})
        ).digest()
        integer = int.from_bytes(row_hash, "big")
        self._sum = (self._sum + integer) % (1 << 256)
        self._xor ^= integer
        self._sum_squares = (self._sum_squares + integer * integer) % (1 << 256)
        self.count += 1

    def finish(self) -> str:
        return _payload_sha256(
            {
                "algorithm": _MULTISET_ALGORITHM,
                "columns": self.columns,
                "context": self.context,
                "count": self.count,
                "sum_mod_2_256": f"{self._sum:064x}",
                "sum_squares_mod_2_256": f"{self._sum_squares:064x}",
                "xor": f"{self._xor:064x}",
            }
        )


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


def _present_source_tables(duck: Any, *, report: bool = True) -> dict[str, str]:
    """Census registered names and map only legacy Fabric tables from DuckDB main."""
    if report:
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

    if report:
        print(
            "source_table_census "
            f"registered_present={','.join(registered_present) or '<none>'} "
            f"registered_absent={','.join(registered_absent) or '<none>'}"
        )
    if ambiguous:
        if report:
            print(
                "source_relation_ambiguities "
                + ",".join(
                    f"{target}=[{','.join(matches)}]" for target, matches in ambiguous.items()
                )
            )
        raise ValueError(
            "ambiguous registered source relation exists in both main and public: "
            + ", ".join(ambiguous)
        )
    if report:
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


def _source_columns(
    duck: Any, table: str, source_relation: str, *, report: bool = True
) -> tuple[str, ...]:
    """Read source shape without consuming or mutating the source."""
    try:
        result = duck.execute(f"SELECT * FROM {source_relation} LIMIT 0")
    except Exception as exc:
        raise RuntimeError(
            f"failed to inspect registered source table {table} at {source_relation}"
        ) from exc
    columns = _column_names(result.description, table=table)
    if report:
        print(
            f"source_table_shape_read={table} source_relation={source_relation} "
            f"columns={','.join(columns)}"
        )
    return columns


def _source_column_types(duck: Any, table: str, source_relation: str) -> tuple[str, ...]:
    """Return the source engine's declared type for every physical column."""
    result = duck.execute(f"SELECT * FROM {source_relation} LIMIT 0")
    description = result.description
    if not description or any(len(column) < 2 or column[1] is None for column in description):
        raise ValueError(f"{table} source does not expose declared column types")
    return tuple(str(column[1]) for column in description)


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


def _require_rls_role(cursor: Any) -> str:
    """Refuse superuser and BYPASSRLS connections and return the actual role name."""
    cursor.execute(
        "SELECT rolname, rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
    )
    role = cursor.fetchone()
    if role is None or bool(role[1]) or bool(role[2]):
        raise ValueError("PostgreSQL migration role must not bypass row-level security")
    return str(role[0])


def _require_tenant_rls(cursor: Any, table: str) -> str:
    """Require forced tenant RLS and a trigger/rule-free ordinary table."""
    schema, table_name = table.split(".", maxsplit=1)
    cursor.execute(
        "SELECT c.oid, c.relkind, c.relrowsecurity, c.relforcerowsecurity "
        "FROM pg_catalog.pg_class AS c "
        "JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace "
        "WHERE n.nspname = %s AND c.relname = %s AND c.relkind = 'r'",
        (schema, table_name),
    )
    security = cursor.fetchone()
    if security is None:
        raise ValueError(f"{table} target must be an ordinary, non-partitioned table")
    if tuple(security[2:]) != (True, True):
        raise ValueError(f"{table} target does not have ENABLE and FORCE ROW LEVEL SECURITY")

    cursor.execute(
        "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_inherits "
        "WHERE inhrelid = %s OR inhparent = %s)",
        (security[0], security[0]),
    )
    inheritance = cursor.fetchone()
    if inheritance is None or bool(inheritance[0]):
        raise ValueError(f"{table} target must not use table inheritance or partitions")

    cursor.execute(
        "SELECT tgname FROM pg_catalog.pg_trigger "
        "WHERE tgrelid = %s AND NOT tgisinternal ORDER BY tgname",
        (security[0],),
    )
    user_triggers = cursor.fetchall()
    if user_triggers:
        raise ValueError(f"{table} target has unbounded user-defined trigger effects")

    cursor.execute(
        "SELECT rulename FROM pg_catalog.pg_rewrite WHERE ev_class = %s ORDER BY rulename",
        (security[0],),
    )
    rewrite_rules = cursor.fetchall()
    if rewrite_rules:
        raise ValueError(f"{table} target has unbounded rewrite-rule effects")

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
    return _payload_sha256(
        {
            "relation": list(security),
            "policy": [
                policy_name,
                str(permissive).upper(),
                sorted(role_names),
                str(command).upper(),
                _normalized_policy_expression(using),
                _normalized_policy_expression(with_check),
            ],
            "write_effects": {
                "inheritance": bool(inheritance[0]),
                "user_triggers": [row[0] for row in user_triggers],
                "rewrite_rules": [row[0] for row in rewrite_rules],
            },
        }
    )


def _target_table_spec(
    cursor: Any,
    table: str,
    columns: tuple[str, ...],
    tenant_id: uuid.UUID,
) -> _TargetTableSpec:
    """Resolve target types and multiset statements before inserting any source rows."""
    schema, table_name = table.split(".", maxsplit=1)
    cursor.execute(
        "SELECT column_name, is_nullable, column_default, is_identity, is_generated, data_type, "
        "udt_schema, udt_name, character_maximum_length, numeric_precision, numeric_scale, "
        "datetime_precision, collation_name, ordinal_position "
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
        str(row[0])
        for row in target_rows
        if row[0] not in columns
        and str(row[1]).upper() == "NO"
        and row[2] is None
        and str(row[3]).upper() != "YES"
        and str(row[4] or "NEVER").upper() == "NEVER"
    )
    if required_missing:
        raise ValueError(
            f"{table} target requires columns absent from source: {required_missing!r}"
        )
    generated_present = sorted(
        str(row[0])
        for row in target_rows
        if row[0] in columns and str(row[4] or "NEVER").upper() != "NEVER"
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
        schema_sha256=_payload_sha256({"table": table, "columns": target_rows}),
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


def _digest_context(
    *,
    table: str,
    source_relation: str,
    source_columns: tuple[str, ...],
    source_column_types: tuple[str, ...],
    copy_columns: tuple[str, ...],
    tenant_id: uuid.UUID,
    view: str,
    target_column_types: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Bind a typed row digest to the selected source, tenant and projection."""
    context: dict[str, Any] = {
        "table": table,
        "source_relation": source_relation,
        "source_columns": source_columns,
        "source_column_types": source_column_types,
        "copy_columns": copy_columns,
        "tenant_id": str(tenant_id),
        "view": view,
    }
    if target_column_types:
        context["target_column_types"] = target_column_types
    return context


def _source_table_multisets(
    duck: Any,
    table: str,
    source_columns: tuple[str, ...],
    source_column_types: tuple[str, ...],
    target_column_types: tuple[str, ...],
    tenant_id: uuid.UUID,
    batch_size: int,
    *,
    source_relation: str,
) -> tuple[int, str, str]:
    """Compute raw-source and target-equivalent multiset digests in bounded memory."""
    copy_columns = _copy_columns(source_columns)
    source_digest = _TypedMultisetDigest(
        context=_digest_context(
            table=table,
            source_relation=source_relation,
            source_columns=source_columns,
            source_column_types=source_column_types,
            copy_columns=copy_columns,
            tenant_id=tenant_id,
            view="source_native",
        ),
        columns=copy_columns,
    )
    target_digest = _TypedMultisetDigest(
        context=_digest_context(
            table=table,
            source_relation=source_relation,
            source_columns=source_columns,
            source_column_types=source_column_types,
            copy_columns=copy_columns,
            tenant_id=tenant_id,
            view="target_typed",
            target_column_types=target_column_types,
        ),
        columns=copy_columns,
    )
    for batch in _validated_source_batches(
        duck,
        table,
        source_columns,
        tenant_id,
        batch_size,
        source_relation=source_relation,
    ):
        for row in batch:
            source_digest.add(row)
            target_digest.add(row, target_column_types)
    if source_digest.count != target_digest.count:
        raise RuntimeError(f"{table} source digest counts diverged")
    return source_digest.count, source_digest.finish(), target_digest.finish()


def _empty_target_multiset_sha256(table_plan: DatabaseCopyTablePlan, tenant_id: uuid.UUID) -> str:
    """Return the target-view digest for a genuinely empty selected table."""
    digest = _TypedMultisetDigest(
        context=_digest_context(
            table=table_plan.table,
            source_relation=table_plan.source_relation,
            source_columns=table_plan.source_columns,
            source_column_types=table_plan.source_column_types,
            copy_columns=table_plan.copy_columns,
            tenant_id=tenant_id,
            view="target_typed",
            target_column_types=table_plan.target_column_types,
        ),
        columns=table_plan.copy_columns,
    )
    return digest.finish()


def _target_table_multiset(
    connection: Any,
    table_plan: DatabaseCopyTablePlan,
    tenant_id: uuid.UUID,
    batch_size: int,
) -> tuple[int, str]:
    """Read and digest the complete RLS-scoped target multiset without ordering it."""
    digest = _TypedMultisetDigest(
        context=_digest_context(
            table=table_plan.table,
            source_relation=table_plan.source_relation,
            source_columns=table_plan.source_columns,
            source_column_types=table_plan.source_column_types,
            copy_columns=table_plan.copy_columns,
            tenant_id=tenant_id,
            view="target_typed",
            target_column_types=table_plan.target_column_types,
        ),
        columns=table_plan.copy_columns,
    )
    projection = ", ".join(
        f"{column}::text AS {column}" if target_type in {"json", "jsonb"} else column
        for column, target_type in zip(
            table_plan.copy_columns, table_plan.target_column_types, strict=True
        )
    )
    with connection.cursor(name="migration_target_digest") as cursor:
        cursor.execute(
            f"SELECT {projection} FROM {table_plan.table} WHERE tenant_id = %s",
            (tenant_id,),
        )
        while rows := cursor.fetchmany(batch_size):
            for row in rows:
                digest.add(tuple(row), table_plan.target_column_types)
    return digest.count, digest.finish()


def _generation_state(
    observed: Mapping[str, tuple[int, str]],
    expected: Mapping[str, tuple[int, str]],
) -> Literal["empty", "exact_source"]:
    """Admit only a wholly empty target or a wholly matching selected generation."""
    if set(observed) != set(expected) or not expected:
        raise ValueError("database copy plan has an incomplete selected-table set")
    is_empty = all(row_count == 0 for row_count, _digest in observed.values())
    is_exact = all(observed[table] == expected[table] for table in expected)
    if is_empty:
        return "empty"
    if is_exact:
        return "exact_source"
    raise ValueError(
        "target tenant state is neither empty nor the exact selected source generation"
    )


def _optional_system_identifier(cursor: Any, server_version_num: str) -> str | None:
    """Read PostgreSQL's system identifier when the restricted role may access it."""
    if int(server_version_num) < 100000:
        return None
    savepoint = "migration_system_identity_probe"
    cursor.execute(f"SAVEPOINT {savepoint}")
    try:
        cursor.execute("SELECT system_identifier::text FROM pg_catalog.pg_control_system()")
        row = cursor.fetchone()
    except Exception as exc:
        sqlstate = getattr(exc, "sqlstate", None)
        cursor.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
        cursor.execute(f"RELEASE SAVEPOINT {savepoint}")
        if sqlstate in {"42501", "42883"}:
            return None
        raise
    cursor.execute(f"RELEASE SAVEPOINT {savepoint}")
    if row is None or row[0] is None:
        return None
    system_identifier = row[0]
    if type(system_identifier) is not str or not system_identifier.isdigit():
        raise ValueError("PostgreSQL system identifier is malformed")
    return system_identifier


def _client_connection_host(connection: Any) -> str | None:
    """Return only the host/socket endpoint from the live connection metadata."""
    info = getattr(connection, "info", None)
    host = getattr(info, "host", None)
    if host is not None and type(host) is not str:
        raise ValueError("PostgreSQL connection host identity is malformed")
    return host


def _target_database_identity(
    cursor: Any,
    expected_database: str,
    *,
    client_host: str | None = None,
) -> tuple[str, int, str, str]:
    """Bind database, server/cluster and TCP or Unix-socket endpoint identities."""
    cursor.execute(
        "SELECT d.datname, d.oid, current_user, current_setting('server_version_num'), "
        "current_setting('cluster_name', true), inet_server_addr()::text, inet_server_port(), "
        "current_setting('port') "
        "FROM pg_catalog.pg_database AS d WHERE d.datname = current_database()"
    )
    identity = cursor.fetchone()
    if identity is None:
        raise ValueError("PostgreSQL did not report its current database identity")
    (
        database,
        database_oid,
        current_user,
        version,
        cluster,
        address,
        port,
        configured_port,
    ) = identity
    database = str(database)
    if database != expected_database:
        raise ValueError(
            f"PostgreSQL target database {database!r} does not match expected database"
        )
    server_version_num = str(version)
    system_identifier = _optional_system_identifier(cursor, server_version_num)
    if address is None:
        # libpq reports the socket actually used. Reading the server-wide
        # directory list requires privileges the writer should not need.
        if not client_host or not client_host.startswith(("/", "@")):
            raise ValueError("PostgreSQL Unix-socket endpoint identity is unavailable")
        endpoint: dict[str, Any] = {
            "transport": "unix_socket",
            "client_host_sha256": _payload_sha256({"client_host": client_host}),
            "server_port": int(configured_port),
        }
    else:
        if port is None:
            raise ValueError("PostgreSQL TCP endpoint identity is incomplete")
        endpoint = {
            "transport": "tcp",
            "client_host_sha256": (
                _payload_sha256({"client_host": client_host}) if client_host is not None else None
            ),
            "server_address": str(address),
            "server_port": int(port),
        }
    fingerprint = _payload_sha256(
        {
            "database": database,
            "database_oid": int(database_oid),
            "role": str(current_user),
            "server_version_num": server_version_num,
            "system_identifier": system_identifier,
            "cluster_name": str(cluster or ""),
            "endpoint": endpoint,
        }
    )
    return database, int(database_oid), str(current_user), fingerprint


def _check_plan_source(plan: DatabaseCopyPlan, fingerprint: _SourceFingerprint) -> None:
    """Require exact file bytes and resolved filesystem identity from preparation."""
    if (
        fingerprint.sha256 != plan.source_sha256
        or fingerprint.size_bytes != plan.source_size_bytes
        or fingerprint.device != plan.source_device
        or fingerprint.inode != plan.source_inode
        or fingerprint.mtime_ns != plan.source_mtime_ns
        or fingerprint.locator_sha256 != plan.source_locator_sha256
    ):
        raise RuntimeError("DuckDB source does not match the prepared migration plan")


def _source_type_context(
    duck: Any, table: str, relation: str, *, report: bool = True
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    columns = _source_columns(duck, table, relation, report=report)
    types = _source_column_types(duck, table, relation)
    if len(columns) != len(types):
        raise ValueError(f"{table} source column names and types do not align")
    return columns, types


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
    plan_table: DatabaseCopyTablePlan | None = None,
) -> int:
    """Validate/stage bounded rows and match the prepared typed source digests."""
    count = 0
    source_digest = None
    target_digest = None
    if plan_table is not None:
        source_digest = _TypedMultisetDigest(
            context=_digest_context(
                table=table,
                source_relation=source_relation,
                source_columns=plan_table.source_columns,
                source_column_types=plan_table.source_column_types,
                copy_columns=plan_table.copy_columns,
                tenant_id=tenant_id,
                view="source_native",
            ),
            columns=plan_table.copy_columns,
        )
        target_digest = _TypedMultisetDigest(
            context=_digest_context(
                table=table,
                source_relation=source_relation,
                source_columns=plan_table.source_columns,
                source_column_types=plan_table.source_column_types,
                copy_columns=plan_table.copy_columns,
                tenant_id=tenant_id,
                view="target_typed",
                target_column_types=plan_table.target_column_types,
            ),
            columns=plan_table.copy_columns,
        )
    for batch in _validated_source_batches(
        duck,
        table,
        source_columns,
        tenant_id,
        batch_size,
        source_relation=source_relation,
    ):
        if source_digest is not None and target_digest is not None:
            for row in batch:
                source_digest.add(row)
                target_digest.add(row, spec.column_types)
        first_ordinal = count
        records = [(*row, first_ordinal + index) for index, row in enumerate(batch)]
        cursor.executemany(spec.insert_stage_sql, records)
        _verify_staged_batch(cursor, table, spec, batch, first_ordinal)
        count += len(batch)
    if plan_table is not None and (
        source_digest is None
        or target_digest is None
        or count != plan_table.source_row_count
        or source_digest.finish() != plan_table.source_typed_multiset_sha256
        or target_digest.finish() != plan_table.target_expected_multiset_sha256
    ):
        raise RuntimeError(f"{table} typed source rows changed after planning")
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


def prepare_database_copy(
    *,
    duckdb_path: Path,
    pg_dsn: str,
    tenant_id: str,
    batch_size: int,
    expected_database: str,
) -> DatabaseCopyPlan:
    """Prepare a read-only, content-bound plan for one DuckDB tenant copy.

    The plan records no DSN, credentials, raw local path, or database endpoint.
    PostgreSQL is inspected in a read-only repeatable-read transaction. The target
    generation must be wholly empty or already equal to the full typed source set.
    """
    if type(batch_size) is not int or batch_size <= 0:
        raise ValueError("batch_size must be a positive integer")
    if (
        not isinstance(expected_database, str)
        or not expected_database
        or expected_database != expected_database.strip()
    ):
        raise ValueError("expected_database must be a non-empty exact database name")
    if not isinstance(tenant_id, str):
        raise ValueError("tenant_id must be a UUID string")
    try:
        tenant = uuid.UUID(tenant_id)
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError("tenant_id must be a UUID") from exc

    psycopg = _load_psycopg()
    source_fingerprint = _fingerprint_source(duckdb_path)
    duck = duckdb.connect(str(source_fingerprint.path), read_only=True)
    try:
        _require_same_source(source_fingerprint, source_fingerprint.path)
        source_relations = _present_source_tables(duck, report=False)
        source_shapes = {
            table: _source_type_context(duck, table, source_relations[table], report=False)
            for table in source_relations
        }
        with psycopg.connect(pg_dsn) as pg, pg.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            target_database, database_oid, current_user, server_identity = (
                _target_database_identity(
                    cursor, expected_database, client_host=_client_connection_host(pg)
                )
            )
            cursor.execute("SELECT set_config('app.current_tenant', %s, true)", (str(tenant),))
            target_role = _require_rls_role(cursor)
            if target_role != current_user:
                raise RuntimeError("PostgreSQL current role changed during migration preflight")

            target_specs: dict[str, _TargetTableSpec] = {}
            security_digests: dict[str, str] = {}
            target_multisets: dict[str, tuple[int, str]] = {}
            for table in source_relations:
                source_columns, _source_types = source_shapes[table]
                security_digests[table] = _require_tenant_rls(cursor, table)
                target_specs[table] = _target_table_spec(
                    cursor, table, _copy_columns(source_columns), tenant
                )
            source_multisets = {
                table: _source_table_multisets(
                    duck,
                    table,
                    source_shapes[table][0],
                    source_shapes[table][1],
                    target_specs[table].column_types,
                    tenant,
                    batch_size,
                    source_relation=source_relations[table],
                )
                for table in source_relations
            }
            for table in source_relations:
                source_columns, source_types = source_shapes[table]
                partial_plan = DatabaseCopyTablePlan(
                    table=table,
                    source_relation=source_relations[table],
                    source_columns=source_columns,
                    source_column_types=source_types,
                    copy_columns=_copy_columns(source_columns),
                    target_column_types=target_specs[table].column_types,
                    source_row_count=source_multisets[table][0],
                    source_typed_multiset_sha256=source_multisets[table][1],
                    target_expected_multiset_sha256=source_multisets[table][2],
                    target_pre_row_count=0,
                    target_pre_multiset_sha256=_payload_sha256({"pending": table}),
                    target_pre_state="empty",
                    target_schema_sha256=target_specs[table].schema_sha256,
                    target_security_sha256=security_digests[table],
                    tenant_assignment_basis=_tenant_assignment_basis(
                        source_columns, source_multisets[table][0]
                    ),
                )
                target_multisets[table] = _target_table_multiset(
                    pg, partial_plan, tenant, batch_size
                )
            _require_same_source(source_fingerprint, source_fingerprint.path)
    finally:
        duck.close()
    _require_same_source(source_fingerprint, source_fingerprint.path)

    expected_multisets = {
        table: (count, target_digest)
        for table, (count, _source_digest, target_digest) in source_multisets.items()
    }
    target_state = _generation_state(target_multisets, expected_multisets)
    table_plans = tuple(
        DatabaseCopyTablePlan(
            table=table,
            source_relation=source_relations[table],
            source_columns=source_shapes[table][0],
            source_column_types=source_shapes[table][1],
            copy_columns=_copy_columns(source_shapes[table][0]),
            target_column_types=target_specs[table].column_types,
            source_row_count=source_multisets[table][0],
            source_typed_multiset_sha256=source_multisets[table][1],
            target_expected_multiset_sha256=source_multisets[table][2],
            target_pre_row_count=target_multisets[table][0],
            target_pre_multiset_sha256=target_multisets[table][1],
            target_pre_state=target_state,
            target_schema_sha256=target_specs[table].schema_sha256,
            target_security_sha256=security_digests[table],
            tenant_assignment_basis=_tenant_assignment_basis(
                source_shapes[table][0], source_multisets[table][0]
            ),
        )
        for table in source_relations
    )
    return DatabaseCopyPlan(
        schema_version="1.0",
        digest_algorithm=_MULTISET_ALGORITHM,
        source_sha256=source_fingerprint.sha256,
        source_size_bytes=source_fingerprint.size_bytes,
        source_device=source_fingerprint.device,
        source_inode=source_fingerprint.inode,
        source_mtime_ns=source_fingerprint.mtime_ns,
        source_locator_sha256=source_fingerprint.locator_sha256,
        tenant_id=str(tenant),
        expected_database=expected_database,
        target_pre_state=target_state,
        target_database=target_database,
        target_database_oid=database_oid,
        target_role=target_role,
        target_server_identity_sha256=server_identity,
        batch_size=batch_size,
        tables=table_plans,
    )


def _validated_database_copy_plan(plan: DatabaseCopyPlan) -> DatabaseCopyPlan:
    """Revalidate an immutable plan and its internal generation bindings."""
    if not isinstance(plan, DatabaseCopyPlan):
        raise TypeError("plan must be a DatabaseCopyPlan")
    plan = DatabaseCopyPlan.model_validate(plan.model_dump(mode="python"))
    tables = tuple(item.table for item in plan.tables)
    registered = tuple(table for table in _VALIDATED_TABLES if table in set(tables))
    if not tables or tables != registered or len(set(tables)) != len(tables):
        raise ValueError("database copy plan has an invalid or unordered table selection")
    try:
        tenant = uuid.UUID(plan.tenant_id)
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError("database copy plan tenant is invalid") from exc
    if str(tenant) != plan.tenant_id or plan.target_database != plan.expected_database:
        raise ValueError("database copy plan has inconsistent tenant or database identity")
    if type(plan.batch_size) is not int or plan.batch_size <= 0:
        raise ValueError("database copy plan batch size must be positive")
    for item in plan.tables:
        allowed_relations = {item.table}
        if item.table in _MAIN_PUBLIC_SOURCE_TABLES:
            allowed_relations.add(f"main.{item.table.split('.', maxsplit=1)[1]}")
        if item.source_relation not in allowed_relations:
            raise ValueError(f"{item.table} plan source relation is not an approved mapping")
        if item.copy_columns != _copy_columns(item.source_columns):
            raise ValueError(f"{item.table} plan copy columns are inconsistent")
        if len(item.source_columns) != len(item.source_column_types):
            raise ValueError(f"{item.table} plan source schema is inconsistent")
        if len(item.copy_columns) != len(item.target_column_types):
            raise ValueError(f"{item.table} plan target types are inconsistent")
        if len(set(item.source_columns)) != len(item.source_columns):
            raise ValueError(f"{item.table} plan has duplicate source columns")
        for column in item.copy_columns:
            validate_sql_identifier(column, kind="plan column")
        if _STAGE_ORDINAL_COLUMN in item.copy_columns:
            raise ValueError(f"{item.table} plan uses the reserved stage ordinal")
        if item.target_pre_state != plan.target_pre_state:
            raise ValueError("database copy table state disagrees with the selected generation")
        if item.tenant_assignment_basis != _tenant_assignment_basis(
            item.source_columns, item.source_row_count
        ):
            raise ValueError(f"{item.table} plan tenant assignment basis is inconsistent")
        if plan.target_pre_state == "empty":
            if (
                item.target_pre_row_count != 0
                or item.target_pre_multiset_sha256 != _empty_target_multiset_sha256(item, tenant)
            ):
                raise ValueError(f"{item.table} empty target pre-state is inconsistent")
        elif (
            item.target_pre_row_count != item.source_row_count
            or item.target_pre_multiset_sha256 != item.target_expected_multiset_sha256
        ):
            raise ValueError(f"{item.table} exact target pre-state is inconsistent")
    if plan.source_size_bytes < 0 or plan.source_device < 0 or plan.source_inode < 0:
        raise ValueError("database copy plan has invalid source file metadata")
    return plan


def execute_database_copy(
    plan: DatabaseCopyPlan,
    *,
    duckdb_path: Path,
    pg_dsn: str,
    batch_size: int,
) -> DatabaseCopyResult:
    """Copy and reconcile the exact prepared generation in one PostgreSQL transaction."""
    plan = _validated_database_copy_plan(plan)
    if type(batch_size) is not int or batch_size != plan.batch_size:
        raise ValueError("batch_size must match the prepared plan")
    psycopg = _load_psycopg()
    fingerprint = _fingerprint_source(duckdb_path)
    _check_plan_source(plan, fingerprint)
    duck = duckdb.connect(str(fingerprint.path), read_only=True)
    try:
        _require_same_source(fingerprint, fingerprint.path)
        source_relations = _present_source_tables(duck, report=False)
        expected_relations = {item.table: item.source_relation for item in plan.tables}
        if source_relations != expected_relations:
            raise RuntimeError("registered source table selection changed after planning")
        source_shapes = {
            table: _source_type_context(duck, table, source_relations[table], report=False)
            for table in source_relations
        }
        by_table = {item.table: item for item in plan.tables}
        for table, (columns, column_types) in source_shapes.items():
            if (
                columns != by_table[table].source_columns
                or column_types != by_table[table].source_column_types
            ):
                raise RuntimeError(f"{table} source schema changed after planning")

        for item in plan.tables:
            count, source_digest, target_digest = _source_table_multisets(
                duck,
                item.table,
                item.source_columns,
                item.source_column_types,
                item.target_column_types,
                uuid.UUID(plan.tenant_id),
                batch_size,
                source_relation=item.source_relation,
            )
            if (
                count != item.source_row_count
                or source_digest != item.source_typed_multiset_sha256
                or target_digest != item.target_expected_multiset_sha256
            ):
                raise RuntimeError(f"{item.table} source rows do not match the prepared plan")
        _require_same_source(fingerprint, fingerprint.path)
        with psycopg.connect(pg_dsn) as pg, pg.cursor() as cursor:
            cursor.execute("SELECT set_config('app.current_tenant', %s, true)", (plan.tenant_id,))
            for table in expected_relations:
                cursor.execute(f"LOCK TABLE {table} IN SHARE ROW EXCLUSIVE MODE")
            target_database, database_oid, current_user, server_identity = (
                _target_database_identity(
                    cursor,
                    plan.expected_database,
                    client_host=_client_connection_host(pg),
                )
            )
            target_role = _require_rls_role(cursor)
            if (
                target_database != plan.target_database
                or database_oid != plan.target_database_oid
                or current_user != plan.target_role
                or target_role != plan.target_role
                or server_identity != plan.target_server_identity_sha256
            ):
                raise RuntimeError("PostgreSQL target identity changed after planning")

            tenant = uuid.UUID(plan.tenant_id)
            specs: dict[str, _TargetTableSpec] = {}
            for item in plan.tables:
                security_digest = _require_tenant_rls(cursor, item.table)
                spec = _target_table_spec(cursor, item.table, item.copy_columns, tenant)
                if (
                    security_digest != item.target_security_sha256
                    or spec.schema_sha256 != item.target_schema_sha256
                    or spec.column_types != item.target_column_types
                ):
                    raise RuntimeError(
                        f"{item.table} target schema or security changed after planning"
                    )
                specs[item.table] = spec

            expected_multisets = {
                item.table: (item.source_row_count, item.target_expected_multiset_sha256)
                for item in plan.tables
            }
            observed_multisets = {
                item.table: _target_table_multiset(pg, item, tenant, batch_size)
                for item in plan.tables
            }
            observed_state = _generation_state(observed_multisets, expected_multisets)
            if observed_state != plan.target_pre_state and not (
                plan.target_pre_state == "empty" and observed_state == "exact_source"
            ):
                raise RuntimeError("PostgreSQL target state changed after planning")
            if observed_state == "exact_source":
                _require_same_source(fingerprint, fingerprint.path)
                return _commit_and_recheck_source(
                    pg,
                    fingerprint,
                    DatabaseCopyResult(
                        schema_version="1.0",
                        outcome="exact_repeat",
                        plan_sha256=plan.plan_sha256,
                        source_sha256=plan.source_sha256,
                        tenant_id=plan.tenant_id,
                        target_database=plan.target_database,
                        target_database_oid=plan.target_database_oid,
                        target_role=plan.target_role,
                        target_server_identity_sha256=plan.target_server_identity_sha256,
                        tables=tuple(
                            DatabaseCopyTableResult(
                                table=item.table,
                                source_row_count=item.source_row_count,
                                source_typed_multiset_sha256=item.source_typed_multiset_sha256,
                                target_row_count=observed_multisets[item.table][0],
                                target_multiset_sha256=observed_multisets[item.table][1],
                                inserted_rows=0,
                                already_present_rows=item.source_row_count,
                                tenant_assignment_basis=item.tenant_assignment_basis,
                            )
                            for item in plan.tables
                        ),
                    ),
                )

            if all(item.source_row_count == 0 for item in plan.tables):
                _require_same_source(fingerprint, fingerprint.path)
                return _commit_and_recheck_source(
                    pg,
                    fingerprint,
                    DatabaseCopyResult(
                        schema_version="1.0",
                        outcome="empty_source",
                        plan_sha256=plan.plan_sha256,
                        source_sha256=plan.source_sha256,
                        tenant_id=plan.tenant_id,
                        target_database=plan.target_database,
                        target_database_oid=plan.target_database_oid,
                        target_role=plan.target_role,
                        target_server_identity_sha256=plan.target_server_identity_sha256,
                        tables=tuple(
                            DatabaseCopyTableResult(
                                table=item.table,
                                source_row_count=0,
                                source_typed_multiset_sha256=item.source_typed_multiset_sha256,
                                target_row_count=0,
                                target_multiset_sha256=observed_multisets[item.table][1],
                                inserted_rows=0,
                                already_present_rows=0,
                                tenant_assignment_basis=item.tenant_assignment_basis,
                            )
                            for item in plan.tables
                        ),
                    ),
                )

            for item in plan.tables:
                spec = specs[item.table]
                cursor.execute(spec.create_stage_sql)
                cursor.execute(spec.explain_delta_sql, (tenant,))
                cursor.fetchall()
            inserted_by_table: dict[str, int] = {}
            for item in plan.tables:
                staged_count = _stage_source_rows(
                    duck,
                    cursor,
                    item.table,
                    item.source_columns,
                    specs[item.table],
                    tenant,
                    batch_size,
                    source_relation=item.source_relation,
                    plan_table=item,
                )
                if staged_count != item.source_row_count:
                    raise RuntimeError(f"{item.table} source row count changed after planning")
            _require_same_source(fingerprint, fingerprint.path)
            for item in plan.tables:
                inserted_by_table[item.table] = _publish_staged_rows(
                    cursor, item.table, specs[item.table], item.source_row_count
                )
            post_multisets = {
                item.table: _target_table_multiset(pg, item, tenant, batch_size)
                for item in plan.tables
            }
            if _generation_state(post_multisets, expected_multisets) != "exact_source":
                raise RuntimeError(
                    "PostgreSQL post-copy readback differs from the source generation"
                )
            _require_same_source(fingerprint, fingerprint.path)
            return _commit_and_recheck_source(
                pg,
                fingerprint,
                DatabaseCopyResult(
                    schema_version="1.0",
                    outcome="copied",
                    plan_sha256=plan.plan_sha256,
                    source_sha256=plan.source_sha256,
                    tenant_id=plan.tenant_id,
                    target_database=plan.target_database,
                    target_database_oid=plan.target_database_oid,
                    target_role=plan.target_role,
                    target_server_identity_sha256=plan.target_server_identity_sha256,
                    tables=tuple(
                        DatabaseCopyTableResult(
                            table=item.table,
                            source_row_count=item.source_row_count,
                            source_typed_multiset_sha256=item.source_typed_multiset_sha256,
                            target_row_count=post_multisets[item.table][0],
                            target_multiset_sha256=post_multisets[item.table][1],
                            inserted_rows=inserted_by_table[item.table],
                            already_present_rows=item.source_row_count
                            - inserted_by_table[item.table],
                            tenant_assignment_basis=item.tenant_assignment_basis,
                        )
                        for item in plan.tables
                    ),
                ),
            )
    finally:
        duck.close()


def validate_database_replay(
    plan: DatabaseCopyPlan,
    observed: DatabaseCopyPlan,
    result: DatabaseCopyResult | None,
) -> None:
    """Require a fresh observation and optional result to reconcile to one plan."""
    plan = _validated_database_copy_plan(plan)
    observed = _validated_database_copy_plan(observed)
    original = plan.model_dump(mode="json")
    fresh = observed.model_dump(mode="json")
    for payload in (original, fresh):
        payload.pop("target_pre_state")
        for table in payload["tables"]:
            table.pop("target_pre_row_count")
            table.pop("target_pre_multiset_sha256")
            table.pop("target_pre_state")
    if original != fresh:
        raise ValueError("fresh database observation differs from the prepared plan")

    all_empty_source = all(item.source_row_count == 0 for item in plan.tables)
    if observed.target_pre_state != "exact_source" and not (
        all_empty_source and observed.target_pre_state == "empty"
    ):
        raise ValueError("fresh database observation is not the exact source generation")
    expected_target = {
        item.table: (item.source_row_count, item.target_expected_multiset_sha256)
        for item in plan.tables
    }
    actual_target = {
        item.table: (item.target_pre_row_count, item.target_pre_multiset_sha256)
        for item in observed.tables
    }
    if observed.target_pre_state == "exact_source" and actual_target != expected_target:
        raise ValueError("fresh database observation does not contain the exact planned rows")
    if result is None:
        return
    if not isinstance(result, DatabaseCopyResult):
        raise TypeError("result must be a DatabaseCopyResult or None")
    result = DatabaseCopyResult.model_validate(result.model_dump(mode="python"))
    if (
        result.plan_sha256 != plan.plan_sha256
        or result.source_sha256 != plan.source_sha256
        or result.tenant_id != plan.tenant_id
        or result.target_database != plan.target_database
        or result.target_database_oid != plan.target_database_oid
        or result.target_role != plan.target_role
        or result.target_server_identity_sha256 != plan.target_server_identity_sha256
        or tuple(item.table for item in result.tables) != tuple(item.table for item in plan.tables)
    ):
        raise ValueError("database copy result is not bound to the prepared plan")
    observed_by_table = {item.table: item for item in observed.tables}
    for planned, actual in zip(plan.tables, result.tables, strict=True):
        fresh_table = observed_by_table[planned.table]
        if (
            actual.source_row_count != planned.source_row_count
            or actual.source_typed_multiset_sha256 != planned.source_typed_multiset_sha256
            or actual.target_row_count != planned.source_row_count
            or actual.target_multiset_sha256 != planned.target_expected_multiset_sha256
            or actual.inserted_rows < 0
            or actual.already_present_rows < 0
            or actual.inserted_rows + actual.already_present_rows != planned.source_row_count
            or actual.tenant_assignment_basis != planned.tenant_assignment_basis
            or actual.target_row_count != fresh_table.target_pre_row_count
            or actual.target_multiset_sha256 != fresh_table.target_pre_multiset_sha256
        ):
            raise ValueError(f"{planned.table} reconciliation does not match the source plan")
    if result.outcome == "exact_repeat" and all_empty_source:
        raise ValueError("an empty source is not an exact-repeat copy")
    if result.outcome == "copied" and (all_empty_source or plan.target_pre_state != "empty"):
        raise ValueError("copied result is inconsistent with the prepared target state")
    if result.outcome == "exact_repeat" and any(
        item.inserted_rows != 0 or item.already_present_rows != item.source_row_count
        for item in result.tables
    ):
        raise ValueError("exact-repeat result reports rows that were not already present")
    if result.outcome == "copied" and any(
        item.inserted_rows != item.source_row_count or item.already_present_rows != 0
        for item in result.tables
    ):
        raise ValueError("copied result does not match an initially empty generation")
    if result.outcome == "empty_source" and (
        not all_empty_source or plan.target_pre_state != "empty"
    ):
        raise ValueError("empty-source result conflicts with the prepared source or target")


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
