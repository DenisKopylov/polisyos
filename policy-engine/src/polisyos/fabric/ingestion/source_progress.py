"""Finite source-owner reconciliation for cursor and stream admission.

SourceContract remains the owner of source, schema and role semantics. This
reader is a bounded integrate adapter over its actual replay fixture. It reads
that entire source file independently of connector output; no caller-supplied
expected member list, row count or completeness declaration is an oracle.

The admitted scope is exactly ``finite_source_fixture``. This adapter does not
verify production completeness/currentness, law, rights or institutional facts.
A live provider needs its own independently admitted source-owner reader.
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, fields, replace
from datetime import datetime
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from polisyos.core.artifacts import load_core_json_artifact
from polisyos.core.artifacts.manifest import ArtifactRef, SchemaInfo, artifact_ref_identity_key
from polisyos.core.artifacts.write_contract import ArtifactWriteOptions
from polisyos.core.canon import CanonSpec, content_hash, to_canonical_bytes
from polisyos.core.contracts.fabric import EvidenceBundle, EvidenceBundleRef
from polisyos.core.contracts.provenance import RelationType
from polisyos.core.resources import (
    ResourceReservationError,
    WorkReservation,
    WorkResourceProfile,
    reserve_work,
)
from polisyos.fabric.connectors.contracts.source_contract import (
    SourceContract,
    SourceProgressContract,
)
from polisyos.fabric.connectors.types import FetchError
from polisyos.fabric.ingestion._source_evidence_schema import (
    load_source_evidence_bundle,
    require_source_evidence_schema,
)
from polisyos.ir.connectors import DataVersion, FetchRequest, FetchResult, VersionStrategy

if TYPE_CHECKING:
    from polisyos.core.artifacts.protocol import ArtifactStore
    from polisyos.core.contracts.cursor import CursorState
    from polisyos.fabric.connectors.base import ConnectionConfig

_WITNESS_KIND = "fabric.source_progress_witness"
_WITNESS_SCHEMA = "fabric.FiniteSourceProgressWitness"
_SOURCE_PROGRESS_RESOURCE_SCHEMA = "fabric.source_progress_resource_profile.v1"
_DEFAULT_FINITE_FIXTURE_BYTES = 8 * 1024 * 1024
# Compatibility for the managed owner module; runtime readers use their selected profile.
_MAX_FINITE_FIXTURE_BYTES = _DEFAULT_FINITE_FIXTURE_BYTES


class SourceProgressResourceProfile(BaseModel):
    """Versioned host-selected limits for finite owner proof work.

    The profile governs resource admission only. It does not establish source
    completeness, source rights or provider authority.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: str = _SOURCE_PROGRESS_RESOURCE_SCHEMA
    profile_id: str = "finite_source_default"
    version: str = "1"
    max_fixture_bytes: int = Field(default=_DEFAULT_FINITE_FIXTURE_BYTES, ge=1)
    max_history_rows: int = Field(default=200_000, ge=1)
    max_snapshots: int = Field(default=10_000, ge=1)
    max_spill_bytes: int = Field(default=64 * 1024 * 1024, ge=16 * 1024)
    external_index_memory_bytes: int = Field(default=1024 * 1024, ge=64 * 1024)
    max_working_memory_bytes: int = Field(default=256 * 1024 * 1024, ge=1024 * 1024)

    @model_validator(mode="after")
    def _validate_profile(self) -> SourceProgressResourceProfile:
        if self.schema_version != _SOURCE_PROGRESS_RESOURCE_SCHEMA:
            raise ValueError("source_progress_resource_profile_schema_unsupported")
        if not self.profile_id or self.profile_id != self.profile_id.strip():
            raise ValueError("source_progress_resource_profile_id_invalid")
        if not self.version or self.version != self.version.strip():
            raise ValueError("source_progress_resource_profile_version_invalid")
        if self.max_history_rows < 1 or self.max_spill_bytes < 16 * 1024:
            raise ValueError("source_progress_resource_profile_bound_invalid")
        if self.external_index_memory_bytes > self.max_working_memory_bytes:
            raise ValueError("source_progress_resource_profile_memory_invalid")
        if self.max_fixture_bytes * 16 > self.max_working_memory_bytes:
            raise ValueError("source_progress_resource_profile_fixture_memory_invalid")
        return self


class _HeldSourceWorkReservation:
    """Keep estimated frame capacity leased until its retained rows are released."""

    def __init__(self, reservation: WorkReservation) -> None:
        self._reservation = reservation

    def __del__(self) -> None:
        with suppress(Exception):
            self._reservation.release()


@contextmanager
def _external_index(
    profile: SourceProgressResourceProfile, spill_directory: Path | None
) -> Iterator[sqlite3.Connection]:
    """Run an exact key join in a bounded temporary SQLite index."""

    resource = WorkResourceProfile(
        owner="fabric.source_progress",
        work_unit="bounded_external_key_join",
        memory_bytes_per_unit=profile.external_index_memory_bytes,
        memory_capacity_bytes=profile.max_working_memory_bytes,
        memory_estimate_source="source_progress_profile_sqlite_cache.v1",
        capacity_source=f"{profile.profile_id}@{profile.version}",
    )
    try:
        reservation = reserve_work(profile=resource, requested_units=1)
    except ResourceReservationError as exc:
        raise ValueError("source_progress_external_memory_unavailable") from exc
    try:
        with tempfile.TemporaryDirectory(
            prefix="polisyos-source-progress-",
            dir=str(spill_directory) if spill_directory is not None else None,
        ) as temporary:
            database_path = Path(temporary) / "index.sqlite"
            connection = sqlite3.connect(database_path)
            try:
                connection.execute("PRAGMA page_size=4096")
                connection.execute("PRAGMA journal_mode=OFF")
                connection.execute("PRAGMA synchronous=OFF")
                connection.execute("PRAGMA temp_store=MEMORY")
                connection.execute(
                    f"PRAGMA cache_size=-{max(64, profile.external_index_memory_bytes // 1024)}"
                )
                max_pages = max(4, profile.max_spill_bytes // 4096)
                connection.execute(f"PRAGMA max_page_count={max_pages}")
                yield connection
                connection.commit()
                if database_path.stat().st_size > profile.max_spill_bytes:
                    raise ValueError("source_progress_external_spill_budget_exhausted")
            except sqlite3.Error as exc:
                detail = str(exc).lower()
                reason = (
                    "source_progress_external_spill_budget_exhausted"
                    if "full" in detail or "disk" in detail
                    else "source_progress_external_join_failed"
                )
                raise ValueError(reason) from exc
            finally:
                connection.close()
    finally:
        reservation.release()


def _normalized_row(
    row: Mapping[str, Any],
    *,
    data_fields: frozenset[str],
    transport_fields: frozenset[str],
    allow_transport: bool,
) -> dict[str, Any]:
    """Remove only the transport fields explicitly bound by the owner."""

    present_transport = set(row) & transport_fields
    if present_transport and not allow_transport:
        raise ValueError("source owner data contains transport-only fields")
    unknown = set(row) - data_fields - (transport_fields if allow_transport else frozenset())
    if unknown:
        raise ValueError("source row contains undeclared fields")
    return {name: value for name, value in row.items() if name not in present_transport}


def _same_row_multiset(
    expected_rows: list[Mapping[str, Any]],
    actual_rows: list[Mapping[str, Any]],
    *,
    profile: SourceProgressResourceProfile,
    spill_directory: Path | None,
    data_fields: frozenset[str],
    transport_fields: frozenset[str],
) -> bool:
    """Compare exact canonical row multiplicities without holding sorted copies."""

    with _external_index(profile, spill_directory) as connection:
        connection.execute(
            "CREATE TABLE row_counts (payload BLOB PRIMARY KEY, expected INTEGER, actual INTEGER)"
        )
        for row in expected_rows:
            normalized = _normalized_row(
                row,
                data_fields=data_fields,
                transport_fields=transport_fields,
                allow_transport=False,
            )
            payload = _bytes(normalized)
            connection.execute(
                "INSERT INTO row_counts(payload, expected, actual) VALUES(?, 1, 0) "
                "ON CONFLICT(payload) DO UPDATE SET expected=expected+1",
                (payload,),
            )
        for row in actual_rows:
            normalized = _normalized_row(
                row,
                data_fields=data_fields,
                transport_fields=transport_fields,
                allow_transport=True,
            )
            payload = _bytes(normalized)
            connection.execute(
                "INSERT INTO row_counts(payload, expected, actual) VALUES(?, 0, 1) "
                "ON CONFLICT(payload) DO UPDATE SET actual=actual+1",
                (payload,),
            )
        return (
            connection.execute(
                "SELECT 1 FROM row_counts WHERE expected != actual LIMIT 1"
            ).fetchone()
            is None
        )


def _owner_key_table(
    connection: sqlite3.Connection,
    *,
    name: str,
    rows: tuple[Mapping[str, Any], ...] | list[Mapping[str, Any]],
    key_fields: tuple[str, ...],
    data_fields: frozenset[str],
    transport_fields: frozenset[str],
) -> None:
    connection.execute(f"CREATE TABLE {name} (key BLOB PRIMARY KEY, payload BLOB NOT NULL)")
    for row in rows:
        normalized = _normalized_row(
            row,
            data_fields=data_fields,
            transport_fields=transport_fields,
            allow_transport=False,
        )
        key = _key(normalized, key_fields).encode("utf-8")
        try:
            connection.execute(
                f"INSERT INTO {name}(key, payload) VALUES(?, ?)",
                (key, _bytes(normalized)),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError("source event/version key is duplicated") from exc


def _require_append_only_rows(
    rows: list[Mapping[str, Any]],
    prior_rows: tuple[Mapping[str, Any], ...],
    *,
    key_fields: tuple[str, ...],
    data_fields: frozenset[str],
    transport_fields: frozenset[str],
    profile: SourceProgressResourceProfile,
    spill_directory: Path | None,
) -> None:
    """Reconcile one history boundary with its predecessor in bounded storage."""

    with _external_index(profile, spill_directory) as connection:
        _owner_key_table(
            connection,
            name="current_rows",
            rows=rows,
            key_fields=key_fields,
            data_fields=data_fields,
            transport_fields=transport_fields,
        )
        for row in prior_rows:
            normalized = _normalized_row(
                row,
                data_fields=data_fields,
                transport_fields=transport_fields,
                allow_transport=False,
            )
            key = _key(normalized, key_fields).encode("utf-8")
            payload = _bytes(normalized)
            selected = connection.execute(
                "SELECT payload FROM current_rows WHERE key=?", (key,)
            ).fetchone()
            if selected is None or selected[0] != payload:
                raise ValueError("finite owner is not append-only event/version history")


def _rows_not_in_prior(
    rows: tuple[Mapping[str, Any], ...] | list[Mapping[str, Any]],
    prior_rows: tuple[Mapping[str, Any], ...],
    *,
    key_fields: tuple[str, ...],
    data_fields: frozenset[str],
    transport_fields: frozenset[str],
    profile: SourceProgressResourceProfile,
    spill_directory: Path | None,
) -> list[dict[str, Any]]:
    """Return rows whose owner keys were absent from the preceding snapshot."""

    with _external_index(profile, spill_directory) as connection:
        connection.execute("CREATE TABLE prior_keys (key BLOB PRIMARY KEY)")
        for row in prior_rows:
            normalized = _normalized_row(
                row,
                data_fields=data_fields,
                transport_fields=transport_fields,
                allow_transport=False,
            )
            connection.execute(
                "INSERT INTO prior_keys(key) VALUES(?)",
                (_key(normalized, key_fields).encode("utf-8"),),
            )
        result = []
        for row in rows:
            normalized = _normalized_row(
                row,
                data_fields=data_fields,
                transport_fields=transport_fields,
                allow_transport=False,
            )
            key = _key(normalized, key_fields).encode("utf-8")
            if (
                connection.execute("SELECT 1 FROM prior_keys WHERE key=?", (key,)).fetchone()
                is None
            ):
                result.append(row)
        return result


class SourceProgressAdmissionError(FetchError):
    """Refuse a source result that differs from its independent finite owner."""


def _json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("duplicate key in source-owner fixture")
        result[name] = value
    return result


def _bytes(value: object) -> bytes:
    return to_canonical_bytes(value, spec=CanonSpec(forbid_floats=False))


def _freeze_json_value(value: object) -> object:
    """Make nested source rows immutable while preserving canonical JSON shape."""
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze_json_value(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze_json_value(item) for item in value)
    return value


def _thaw_json_value(value: object) -> object:
    """Return ordinary JSON containers for downstream artifact consumers."""
    if isinstance(value, Mapping):
        return {key: _thaw_json_value(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw_json_value(item) for item in value]
    return value


def _iter_jsonl_lines(raw: bytes) -> Iterator[bytes]:
    """Yield JSONL records without constructing a second full line list."""
    from io import BytesIO

    with BytesIO(raw) as stream:
        for line in stream:
            if line.strip():
                yield line


def _rows(payload: object) -> list[dict[str, Any]]:
    if not isinstance(payload, list) or any(not isinstance(row, dict) for row in payload):
        from polisyos.fabric.data_plane.tabular import payload_to_dataframe

        frame = payload_to_dataframe(payload)
        if frame is None:
            raise ValueError("source payload is not tabular")
        payload = frame.to_dict(orient="records")
    if not isinstance(payload, list) or any(not isinstance(row, dict) for row in payload):
        raise ValueError("source payload does not contain object rows")
    return [dict(row) for row in payload]


def _key(row: Mapping[str, Any], fields: tuple[str, ...]) -> str:
    values = []
    for name in fields:
        value = row.get(name)
        if type(value) not in {str, int} or value == "":
            raise ValueError("source event/version key is missing or ambiguous")
        values.append(value)
    return _bytes(values).decode("utf-8")


def snapshot_fetch_request(request: FetchRequest) -> dict[str, Any]:
    """Snapshot every owner-defined constructor field without filesystem probes."""
    names = {field.name for field in fields(FetchRequest) if field.init}
    return cast(
        "dict[str, Any]",
        TypeAdapter(FetchRequest).dump_python(request, mode="json", include=names),
    )


def _restore_fetch_request(payload: object) -> FetchRequest:
    if not isinstance(payload, dict) or set(payload) != {
        field.name for field in fields(FetchRequest) if field.init
    }:
        raise ValueError("persisted actual request is incomplete or has unknown fields")
    return TypeAdapter(FetchRequest).validate_python(payload)


@dataclass(frozen=True)
class _FiniteSnapshot:
    version: DataVersion
    rows: tuple[Mapping[str, Any], ...]


@dataclass(frozen=True)
class ReconciledSourceFrame:
    """Frozen whole-fixture basis, independently read before connector fetch."""

    reader: FiniteSourceProgressReader
    fixture_hash: str
    fixture_payload: Mapping[str, Any]
    fixture_bytes: bytes
    snapshots: tuple[_FiniteSnapshot, ...]
    current_index: int
    resource_profile: SourceProgressResourceProfile
    tenant_id: str | None
    transport_payload_verified: bool = True
    _memory_reservation: _HeldSourceWorkReservation | None = field(
        default=None, repr=False, compare=False
    )
    _transport_identity: Mapping[str, str] | None = field(default=None, repr=False)
    transport_bytes_hash: str | None = None
    transport_bytes: bytes | None = field(default=None, repr=False, compare=False)

    @property
    def extension(self) -> SourceProgressContract:
        """Return the separately versioned, source-bound role contract."""
        return self.reader.extension

    @property
    def transport_identity(self) -> dict[str, str] | None:
        """Return a defensive copy of the bound physical transport identity."""
        return dict(self._transport_identity) if self._transport_identity is not None else None

    @property
    def current(self) -> _FiniteSnapshot:
        """Return the finite owner's actual current snapshot."""
        return self.snapshots[self.current_index]

    def snapshot_for(self, value: str) -> _FiniteSnapshot:
        """Resolve one unambiguous version from the frozen complete owner file."""
        matches = [snapshot for snapshot in self.snapshots if snapshot.version.value == value]
        if len(matches) != 1:
            raise ValueError("source version is absent or ambiguous in the owner history")
        return matches[0]

    def assert_current(self) -> None:
        """Refuse source movement while this invocation is using its frozen frame."""
        if content_hash(self.reader.read_fixture_bytes()) != self.fixture_hash:
            raise ValueError("source-owner fixture changed during ingestion")

    def _local_transport_path(self, config: ConnectionConfig) -> Path:
        from polisyos.fabric.connectors.base import _safe_local_path

        parsed = urlparse(config.url)
        if parsed.scheme != "file" or parsed.netloc not in {"", "localhost"}:
            raise ValueError("finite source authority requires actual local file replay transport")
        actual = _safe_local_path(config.url, scheme="file").resolve(strict=True)
        expected = self.reader.transport_path
        if not actual.is_file() or not actual.samefile(expected):
            raise ValueError("actual transport differs from the source-owned replay file")
        return actual

    def bind_transport(
        self, config: ConnectionConfig, *, partition_key: str = "default"
    ) -> ReconciledSourceFrame:
        """Bind the actual local file, not a live endpoint or a producer assertion.

        History replay reads the history file itself as its sole producer. JSONL
        uses the existing EventStream file reader and independently enumerates
        its entire physical file here. Network locations never gain authority
        from a separate finite fixture, even if their visible rows are identical.
        """
        if partition_key != self.extension.partition_key:
            raise ValueError("actual partition differs from the source-owned partition")
        path = self._local_transport_path(config)
        with path.open("rb") as stream:
            raw = stream.read(self.resource_profile.max_fixture_bytes + 1)
        if len(raw) > self.resource_profile.max_fixture_bytes:
            raise ValueError("actual replay transport exceeds its selected resource profile")
        self._validate_transport_bytes(raw)
        stat = path.stat()
        return replace(
            self,
            _transport_identity=MappingProxyType(
                {
                    "kind": self.extension.transport_kind,
                    "path": str(path),
                    "device": str(stat.st_dev),
                    "inode": str(stat.st_ino),
                    "connection_scope": config.cache_scope_fingerprint,
                    "partition_key": partition_key,
                }
            ),
            transport_bytes_hash=content_hash(raw),
            transport_bytes=raw,
        )

    def _validate_transport_bytes(self, raw: bytes) -> None:
        if len(raw) > self.resource_profile.max_fixture_bytes:
            raise ValueError("actual replay transport exceeds its selected resource profile")
        if self.extension.transport_kind == "finite_history_file":
            if content_hash(raw) != self.fixture_hash:
                raise ValueError("actual history replay differs from the frozen source")
            return
        roles = self.extension.event_fields + self.extension.version_fields
        schema = self.extension.bind(self.reader.source_contract)

        data_fields = frozenset(schema.field_names())
        transport_fields = frozenset(self.extension.transport_fields)
        with _external_index(self.resource_profile, self.reader.spill_directory) as connection:
            _owner_key_table(
                connection,
                name="owner_rows",
                rows=self.current.rows,
                key_fields=roles,
                data_fields=data_fields,
                transport_fields=transport_fields,
            )
            connection.execute("CREATE TABLE seen (key BLOB PRIMARY KEY, payload BLOB NOT NULL)")
            for line in _iter_jsonl_lines(raw):
                row = json.loads(line, object_pairs_hook=_json_object)
                if not isinstance(row, dict):
                    raise ValueError("actual JSONL transport contains a non-object event")
                self._validate_key_schema(row)
                normalized = _normalized_row(
                    row,
                    data_fields=data_fields,
                    transport_fields=transport_fields,
                    allow_transport=True,
                )
                key = _key(normalized, roles).encode("utf-8")
                payload = _bytes(normalized)
                owner = connection.execute(
                    "SELECT payload FROM owner_rows WHERE key=?", (key,)
                ).fetchone()
                if owner is None or owner[0] != payload:
                    raise ValueError("actual JSONL source row differs from owner content")
                previous = connection.execute(
                    "SELECT payload FROM seen WHERE key=?", (key,)
                ).fetchone()
                if previous is not None and previous[0] != payload:
                    raise ValueError("actual JSONL redelivery changed source content")
                connection.execute(
                    "INSERT OR IGNORE INTO seen(key, payload) VALUES(?, ?)", (key, payload)
                )
            if (
                connection.execute(
                    "SELECT 1 FROM owner_rows o LEFT JOIN seen s ON s.key=o.key "
                    "WHERE s.key IS NULL LIMIT 1"
                ).fetchone()
                is not None
            ):
                raise ValueError("actual whole JSONL source differs from owner history")

    def _validate_transport_identity_only(self, raw: bytes) -> None:
        """Reopen a legacy stream witness while preserving its weaker claim."""

        if len(raw) > self.resource_profile.max_fixture_bytes:
            raise ValueError("actual replay transport exceeds its selected resource profile")
        if self.extension.transport_kind == "finite_history_file":
            if content_hash(raw) != self.fixture_hash:
                raise ValueError("actual history replay differs from the frozen source")
            return
        roles = self.extension.event_fields + self.extension.version_fields
        schema = self.extension.bind(self.reader.source_contract)
        from polisyos.fabric.data_plane.schema_rows import field_value_violation

        with _external_index(self.resource_profile, self.reader.spill_directory) as connection:
            connection.execute("CREATE TABLE owner_keys (key BLOB PRIMARY KEY)")
            for row in self.current.rows:
                connection.execute(
                    "INSERT INTO owner_keys(key) VALUES(?)",
                    (_key(row, roles).encode("utf-8"),),
                )
            connection.execute("CREATE TABLE seen_keys (key BLOB PRIMARY KEY)")
            for line in _iter_jsonl_lines(raw):
                row = json.loads(line, object_pairs_hook=_json_object)
                if not isinstance(row, dict):
                    raise ValueError("actual JSONL transport contains a non-object event")
                if any(
                    field_value_violation(row.get(field.name), field) is not None
                    for field in schema.fields
                    if field.name in roles
                ):
                    raise ValueError("actual source event/version violates its owned schema")
                key = _key(row, roles).encode("utf-8")
                if (
                    connection.execute("SELECT 1 FROM owner_keys WHERE key=?", (key,)).fetchone()
                    is None
                ):
                    raise ValueError("legacy JSONL identity is absent from the source owner")
                connection.execute("INSERT OR IGNORE INTO seen_keys(key) VALUES(?)", (key,))
            if (
                connection.execute(
                    "SELECT 1 FROM owner_keys o LEFT JOIN seen_keys s ON s.key=o.key "
                    "WHERE s.key IS NULL LIMIT 1"
                ).fetchone()
                is not None
            ):
                raise ValueError("legacy JSONL transport omitted an owner identity")

    def assert_transport_current(self) -> None:
        """Require the bound physical source at every protected admission."""
        if self.transport_identity is None or self.transport_bytes_hash is None:
            raise ValueError("actual finite replay transport is not established")
        path = self.reader.transport_path
        stat = path.stat()
        with path.open("rb") as stream:
            raw = stream.read(self.resource_profile.max_fixture_bytes + 1)
        if (
            len(raw) > self.resource_profile.max_fixture_bytes
            or str(path) != self.transport_identity["path"]
            or str(stat.st_dev) != self.transport_identity["device"]
            or str(stat.st_ino) != self.transport_identity["inode"]
            or content_hash(raw) != self.transport_bytes_hash
        ):
            raise ValueError("actual finite replay transport changed during ingestion")

    def replay_fetch(self, config: ConnectionConfig, request: FetchRequest) -> FetchResult[Any]:
        """Execute bounded file replay, with no call to a live connector fetch.

        The same exact owner file is both the actual source and complete finite
        denominator. This adapter owns only replay IO and event progress, never
        provider completeness or production currentness.
        """
        if self.extension.transport_kind != "finite_history_file":
            raise ValueError("batch replay requires an actual history-file transport")
        rebound = self.bind_transport(config)
        if rebound.transport_identity != self.transport_identity:
            raise ValueError("actual handle differs from the admitted source transport")
        self.assert_current()
        self.assert_transport_current()
        rows = [_thaw_json_value(row) for row in self.current.rows]
        if request.incremental_since is not None:
            prior = self.snapshot_for(request.incremental_since.value)
            if request.incremental_since.strategy != prior.version.strategy:
                raise ValueError("request predecessor strategy differs from actual source")
            schema = self.extension.bind(self.reader.source_contract)
            rows = _rows_not_in_prior(
                rows,
                prior.rows,
                key_fields=self.extension.event_fields + self.extension.version_fields,
                data_fields=frozenset(schema.field_names()),
                transport_fields=frozenset(self.extension.transport_fields),
                profile=self.resource_profile,
                spill_directory=self.reader.spill_directory,
            )
        return FetchResult(
            data=rows,
            row_count=len(rows),
            schema_id=self.extension.schema_id,
            schema_version=self.extension.schema_version_bound,
            version=self.current.version,
            fetched_at=self.current.version.timestamp,
            source_updated_at=(
                self.current.version.timestamp
                if self.current.version.strategy is VersionStrategy.TIMESTAMP
                else None
            ),
            completeness=1.0,
        )

    def scope_payload(self, witness_ref: ArtifactRef) -> dict[str, Any]:
        """Carry bounded authority on the artifact read by downstream consumers."""
        self.assert_transport_current()
        return {
            "schema_version": "fabric.source_progress_scope.v1",
            "admission_scope": "finite_source_fixture",
            "predicate_class": "recomputed",
            "transport": self.transport_identity,
            "transport_sha256": self.transport_bytes_hash,
            "transport_payload_status": (
                "verified_source_content"
                if self.transport_payload_verified
                else "identity_only_not_source_content"
            ),
            "source_witness_ref": witness_ref.model_dump(mode="json"),
            "production_currentness": "not_established",
            "external_source_rights": "not_established",
            "production_event_identity_semantics": "not_established",
        }

    def reconcile_fetch(self, request: FetchRequest, result: FetchResult[Any]) -> FetchResult[Any]:
        """Reconcile every actual source row and return its full materialized state.

        Incremental transport is append-only event/version identity. Unchanged
        sources may return an empty delta; the verified whole source state is
        retained for a fresh consumer of this invocation's published result.
        """
        try:
            self.assert_current()
            self.assert_transport_current()
            if (
                request.dataset_id != self.extension.dataset_id
                or request.filters
                or request.date_start is not None
                or request.date_end is not None
                or request.as_of is not None
                or request.page_token is not None
            ):
                raise ValueError("finite owner does not admit a filtered/paginated source view")
            current = self.current
            if (
                result.version.strategy != current.version.strategy
                or result.version.value != current.version.value
                or (
                    current.version.strategy is VersionStrategy.TIMESTAMP
                    and (
                        result.version.timestamp != current.version.timestamp
                        or result.source_updated_at != current.version.timestamp
                    )
                )
                or result.schema_id != self.extension.schema_id
                or result.schema_version != self.extension.schema_version_bound
                or result.has_more
                or result.next_page_token is not None
                or result.completeness != 1.0
            ):
                raise ValueError("source result boundary/schema differs from the finite owner")
            expected_rows = list(current.rows)
            if request.incremental_since is not None:
                previous = self.snapshot_for(request.incremental_since.value)
                if (
                    request.incremental_since.strategy != previous.version.strategy
                    or request.incremental_since.timestamp != previous.version.timestamp
                    or self.snapshots.index(previous) > self.current_index
                ):
                    raise ValueError("request predecessor differs from the owner history")
                schema = self.extension.bind(self.reader.source_contract)
                expected_rows = _rows_not_in_prior(
                    current.rows,
                    previous.rows,
                    key_fields=self.extension.event_fields + self.extension.version_fields,
                    data_fields=frozenset(schema.field_names()),
                    transport_fields=frozenset(self.extension.transport_fields),
                    profile=self.resource_profile,
                    spill_directory=self.reader.spill_directory,
                )
            actual_rows = _rows(result.data)
            schema = self.extension.bind(self.reader.source_contract)
            if result.row_count != len(actual_rows) or not _same_row_multiset(
                expected_rows,
                actual_rows,
                profile=self.resource_profile,
                spill_directory=self.reader.spill_directory,
                data_fields=frozenset(schema.field_names()),
                transport_fields=frozenset(self.extension.transport_fields),
            ):
                raise ValueError("actual source rows differ from the complete owner view")
            materialized_rows = [_thaw_json_value(row) for row in current.rows]
            return result.model_copy(
                update={
                    "data": materialized_rows,
                    "row_count": len(materialized_rows),
                    "version": current.version.model_copy(
                        update={"content_hash": "sha256:" + content_hash(_bytes(materialized_rows))}
                    ),
                    "not_modified": result.not_modified,
                }
            )
        except (OSError, TypeError, ValueError) as exc:
            raise SourceProgressAdmissionError(
                "source_progress_not_reconciled",
                connector_id=self.extension.connector_id,
                dataset_id=self.extension.dataset_id,
            ) from exc

    def verify_materialization(
        self, result: FetchResult[Any], *, version: str | None = None
    ) -> None:
        """Verify all rows of a persisted full source contribution."""
        expected = self.snapshot_for(version) if version is not None else self.current
        actual = _rows(result.data)
        schema = self.extension.bind(self.reader.source_contract)
        if (
            result.version.strategy != expected.version.strategy
            or result.version.value != expected.version.value
            or result.version.timestamp != expected.version.timestamp
            or result.schema_id != self.extension.schema_id
            or result.schema_version != self.extension.schema_version_bound
            or result.row_count != len(actual)
            or not _same_row_multiset(
                list(expected.rows),
                actual,
                profile=self.resource_profile,
                spill_directory=self.reader.spill_directory,
                data_fields=frozenset(schema.field_names()),
                transport_fields=frozenset(self.extension.transport_fields),
            )
        ):
            raise ValueError("persisted source contribution differs from the owner view")

    def _validate_key_schema(self, row: dict[str, Any]) -> None:
        from polisyos.fabric.data_plane.schema_rows import field_value_violation

        schema = self.extension.bind(self.reader.source_contract)
        roles = self.extension.event_fields + self.extension.version_fields
        if any(
            field_value_violation(row.get(field.name), field) is not None
            for field in schema.fields
            if field.name in roles
        ):
            raise ValueError("actual source event/version violates its owned schema")

    def admit_stream_rows(self, rows: list[object]) -> None:
        """Resolve stream identity and source payload against the owner view.

        Redeliveries may differ in declared transport fields. All source data
        fields must match the owner row; unknown fields remain visible as a
        refusal instead of being silently discarded.
        """
        self.assert_current()
        self.assert_transport_current()
        if not self.transport_payload_verified:
            raise ValueError("source transport history establishes identity only")
        fields = self.extension.event_fields + self.extension.version_fields
        schema = self.extension.bind(self.reader.source_contract)
        data_fields = frozenset(schema.field_names())
        transport_fields = frozenset(self.extension.transport_fields)
        with _external_index(self.resource_profile, self.reader.spill_directory) as connection:
            _owner_key_table(
                connection,
                name="owner_rows",
                rows=self.current.rows,
                key_fields=fields,
                data_fields=data_fields,
                transport_fields=transport_fields,
            )
            for row in rows:
                if not isinstance(row, dict):
                    raise ValueError("stream source identity is not an object")
                self._validate_key_schema(row)
                normalized = _normalized_row(
                    row,
                    data_fields=data_fields,
                    transport_fields=transport_fields,
                    allow_transport=True,
                )
                actual_key = _key(normalized, fields).encode("utf-8")
                expected = connection.execute(
                    "SELECT payload FROM owner_rows WHERE key=?", (actual_key,)
                ).fetchone()
                if expected is None:
                    raise ValueError("stream event/version is absent from the source owner")
                if expected[0] != _bytes(normalized):
                    raise ValueError("stream row payload differs from the source owner")

    def _load_retained_witness(
        self, store: ArtifactStore, witness_ref: ArtifactRef
    ) -> ReconciledSourceFrame | None:
        try:
            old = load_source_progress_witness(store, witness_ref)
            if (
                self.transport_identity is None
                or old.tenant_id != self.tenant_id
                or old.extension != self.extension
                or old.reader.source_contract != self.reader.source_contract
                or old.transport_identity != self.transport_identity
            ):
                return None
            if self.snapshots[: len(old.snapshots)] != old.snapshots:
                return None
            return old
        except (LookupError, OSError, TypeError, ValueError):
            return None

    def retained_witness_is_current(self, store: ArtifactStore, witness_ref: ArtifactRef) -> bool:
        """Reconcile retained source bytes through the complete actual owner parser."""
        return self._load_retained_witness(store, witness_ref) is not None

    def witness(self, store: ArtifactStore) -> ArtifactRef:
        """Persist the exact bounded source bytes and recomputed admission scope."""
        self.assert_current()
        self.assert_transport_current()
        payload = {
            "schema_version": "fabric.finite_source_progress_witness.v1",
            "predicate_class": "recomputed",
            "admission_scope": "finite_source_fixture",
            "unresolved_by_construction": [
                "live_provider_completeness_currentness",
                "external_source_rights",
                "production_event_identity_semantics",
            ],
            "tenant_id": self.tenant_id,
            "transport_identity": self.transport_identity,
            "transport_sha256": self.transport_bytes_hash,
            "transport_payload_status": (
                "verified_source_content"
                if self.transport_payload_verified
                else "identity_only_not_source_content"
            ),
            "resource_profile": self.resource_profile.model_dump(mode="json"),
            # The history file is already retained below. JSONL is a separate
            # physical transport: retain its deciding bytes once so a fresh
            # reader can recompute its complete logical key universe.
            "transport_jsonl": self.transport_bytes.decode("utf-8")
            if self.extension.transport_kind == "jsonl_file" and self.transport_bytes is not None
            else None,
            "source_contract": self.reader.source_contract.model_dump(mode="json"),
            "extension": self.extension.model_dump(mode="json"),
            "extension_content_hash": self.extension.content_hash,
            "fixture_sha256": self.fixture_hash,
            "source_history_json": self.fixture_bytes.decode("utf-8"),
        }
        ref = store.put_json(
            payload,
            ArtifactWriteOptions(
                kind=_WITNESS_KIND,
                media_type="application/json",
                schema=SchemaInfo(name=_WITNESS_SCHEMA, version="1.0"),
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
        if (
            ref.kind != _WITNESS_KIND
            or ref.media_type != "application/json"
            or ref.manifest_profile_sha256 is None
            or not store.verify(ref).ok
            or load_core_json_artifact(store, ref) != payload
        ):
            raise ValueError("source-progress witness was not persisted as its exact selected view")
        return ref

    def admit_cursor(self, cursor: CursorState, store: ArtifactStore) -> DataVersion | None:
        """Resolve source witness, payload and provenance before issuing a hint."""
        try:
            proof = cursor.metadata.get("source_progress")
            if not isinstance(proof, dict):
                return None
            witness_ref = ArtifactRef.model_validate(proof["witness_ref"])
            payload_ref = ArtifactRef.model_validate(proof["payload_ref"])
            evidence_ref = EvidenceBundleRef.model_validate(proof["evidence_ref"])
            if (
                witness_ref.kind != _WITNESS_KIND
                or witness_ref.media_type != "application/json"
                or witness_ref.manifest_profile_sha256 is None
                or payload_ref.manifest_profile_sha256 is None
                or evidence_ref.manifest_profile_sha256 is None
                or cursor.connector_id != self.extension.connector_id
                or cursor.dataset_id != self.extension.dataset_id
                or str(evidence_ref.artifact_id) != cursor.evidence_bundle_ref
                or cursor.ingestion_run_id != cursor.evidence_bundle_ref
            ):
                return None
            old = self._load_retained_witness(store, witness_ref)
            if (
                old is None
                or not old.transport_payload_verified
                or old.current.version.value != cursor.watermark_value
            ):
                return None
            actual_request = _restore_fetch_request(proof.get("actual_request"))
            if (
                actual_request.dataset_id != cursor.dataset_id
                or actual_request.cache_key != proof.get("actual_request_key")
            ):
                return None
            bundle, _manifest = load_source_evidence_bundle(
                store, evidence_ref, require_selected_profile=True
            )
            if (
                not any(
                    artifact_ref_identity_key(ref) == artifact_ref_identity_key(payload_ref)
                    for ref in bundle.sources
                )
                or bundle.provenance_ref is None
            ):
                return None
            from polisyos.fabric.connectors.cache._store_serialization import ResultSerializer

            persisted = ResultSerializer.deserialize(store.get_bytes(payload_ref))
            from polisyos.fabric.ingestion.ingestion import _cache_payload_ref_matches_result

            if not _cache_payload_ref_matches_result(store, payload_ref, persisted):
                return None
            self.verify_materialization(persisted, version=cursor.watermark_value)
            graph_ref = bundle.provenance_ref
            from polisyos.core.contracts.provenance import ProvenanceCoreRef
            from polisyos.fabric.evidence import load_provenance_graph

            graph = load_provenance_graph(
                store,
                ProvenanceCoreRef.from_dict(graph_ref.model_dump()),
                require_selected_profile=True,
            )
            entity_id = f"dataset.{cursor.connector_id}.{cursor.dataset_id}"
            entity = graph.entities.get(entity_id)
            if (
                graph.graph_id != graph_ref.graph_id
                or graph.compute_stable_id() != graph_ref.stable_id
                or entity is None
                or entity.attributes.get("fetch_status") != "complete"
                or entity.attributes.get("cache_key") != proof.get("actual_request_key")
                or entity.attributes.get("data_artifact_id") != payload_ref.artifact_id.hex
                or entity.attributes.get("version_value") != cursor.watermark_value
                or not any(
                    edge.source_id == entity_id
                    and edge.target_id == "connector_ingestion_run"
                    and edge.relation is RelationType.WAS_GENERATED_BY
                    for edge in graph.edges
                )
            ):
                return None
            version = self.snapshot_for(cursor.watermark_value).version
            if version.strategy.value != cursor.watermark_type.value:
                return None
            self.assert_current()
            self.assert_transport_current()
            return version
        except PermissionError:
            raise
        except (KeyError, LookupError, OSError, TypeError, ValueError):
            return None


@dataclass(frozen=True)
class FiniteSourceProgressReader:
    """Host-configured read-only adapter over one actual source-owned fixture.

    The connector cannot select an expected row set or install this dependency.
    The owner-bound fixture itself is the complete finite source denominator.
    No production source is admitted by this bounded adapter.
    """

    source_root: Path
    source_contract: SourceContract
    extension: SourceProgressContract
    resource_profile: SourceProgressResourceProfile = field(
        default_factory=SourceProgressResourceProfile
    )
    spill_directory: Path | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        # Revalidate actual model values; a model_construct() or subclass
        # self-attestation must not substitute for the source owner contract.
        object.__setattr__(
            self,
            "source_contract",
            SourceContract.model_validate(self.source_contract.model_dump(mode="python")),
        )
        object.__setattr__(
            self,
            "extension",
            SourceProgressContract.model_validate(self.extension.model_dump(mode="python")),
        )
        object.__setattr__(
            self,
            "resource_profile",
            SourceProgressResourceProfile.model_validate(
                self.resource_profile.model_dump(mode="python")
            ),
        )
        if self.spill_directory is not None:
            path = self.spill_directory.absolute()
            info = path.lstat()
            if path.resolve() != path or not path.is_dir() or path.is_symlink():
                raise ValueError("source progress spill directory must be a real directory")
            if info.st_uid != os.getuid():
                raise ValueError("source progress spill directory is not owned by this user")

    @property
    def fixture_path(self) -> Path:
        """Resolve only the exact source-owner replay fixture within its root."""
        self.extension.bind(self.source_contract)
        raw = self.source_contract.replay.fixture_ref
        if not isinstance(raw, str):
            raise ValueError("source owner has no finite fixture")
        relative = Path(raw)
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("finite source fixture must be relative to its configured root")
        root = self.source_root.resolve()
        result = (root / relative).resolve(strict=True)
        if not result.is_relative_to(root) or not result.is_file():
            raise ValueError("source fixture escapes its configured root")
        return result

    @property
    def transport_path(self) -> Path:
        """Resolve the actual source-owner transport under the same admitted root."""
        if self.extension.transport_kind == "finite_history_file":
            return self.fixture_path
        raw = self.extension.transport_fixture_ref
        if not isinstance(raw, str):
            raise ValueError("source owner has no actual JSONL transport fixture")
        relative = Path(raw)
        root = self.source_root.resolve()
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("actual source transport must be relative to its configured root")
        path = (root / relative).resolve(strict=True)
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError("actual source transport escapes its configured root")
        return path

    def read_fixture_bytes(self) -> bytes:
        """Bound actual owner bytes before JSON parsing or history materialization."""
        with self.fixture_path.open("rb") as stream:
            raw = stream.read(self.resource_profile.max_fixture_bytes + 1)
        if len(raw) > self.resource_profile.max_fixture_bytes:
            raise ValueError("finite source fixture exceeds its selected resource profile")
        return raw

    def freeze(self, *, tenant_id: str | None) -> ReconciledSourceFrame:
        """Independently read the bounded actual finite source profile."""
        return self._parse_history(self.read_fixture_bytes(), tenant_id=tenant_id)

    def _parse_history(self, raw: bytes, *, tenant_id: str | None) -> ReconciledSourceFrame:
        if len(raw) > self.resource_profile.max_fixture_bytes:
            raise ValueError("finite source fixture exceeds its selected resource profile")
        estimated_memory = max(1024 * 1024, len(raw) * 16)
        memory_profile = WorkResourceProfile(
            owner="fabric.source_progress",
            work_unit="retained_finite_source_frame",
            memory_bytes_per_unit=estimated_memory,
            memory_capacity_bytes=self.resource_profile.max_working_memory_bytes,
            memory_estimate_source="finite_source_fixture_bytes_x16.v1",
            capacity_source=f"{self.resource_profile.profile_id}@{self.resource_profile.version}",
        )
        try:
            reservation = reserve_work(profile=memory_profile, requested_units=1)
        except ResourceReservationError as exc:
            raise ValueError("source_progress_frame_memory_unavailable") from exc
        try:
            frame = self._parse_history_reserved(raw, tenant_id=tenant_id)
        except BaseException:
            reservation.release()
            raise
        object.__setattr__(frame, "_memory_reservation", _HeldSourceWorkReservation(reservation))
        return frame

    def _parse_history_reserved(
        self, raw: bytes, *, tenant_id: str | None
    ) -> ReconciledSourceFrame:
        if len(raw) > self.resource_profile.max_fixture_bytes:
            raise ValueError("finite source fixture exceeds its selected resource profile")
        schema = self.extension.bind(self.source_contract)
        from polisyos.fabric.data_plane.schema_rows import field_value_violation

        payload = json.loads(raw, object_pairs_hook=_json_object)
        if not isinstance(payload, dict) or set(payload) != {
            "schema_version",
            "connector_id",
            "dataset_id",
            "current_version",
            "snapshots",
        }:
            raise ValueError("invalid finite source-owner history")
        if (
            payload["schema_version"] != "fabric.finite_source_history.v1"
            or payload["connector_id"] != self.extension.connector_id
            or payload["dataset_id"] != self.extension.dataset_id
            or not isinstance(payload["snapshots"], list)
            or not payload["snapshots"]
        ):
            raise ValueError("finite source owner identity differs")
        if len(payload["snapshots"]) > self.resource_profile.max_snapshots:
            raise ValueError("source history exceeds its selected snapshot profile")
        snapshots: list[_FiniteSnapshot] = []
        version_values: set[str] = set()
        total_rows = 0
        roles = self.extension.event_fields + self.extension.version_fields
        data_fields = frozenset(schema.field_names())
        transport_fields = frozenset(self.extension.transport_fields)
        for snapshot in payload["snapshots"]:
            if not isinstance(snapshot, dict) or set(snapshot) != {"version", "rows"}:
                raise ValueError("invalid source-owner snapshot")
            raw_version = snapshot["version"]
            raw_time = raw_version.get("timestamp") if isinstance(raw_version, dict) else None
            parsed_time = datetime.fromisoformat(raw_time) if isinstance(raw_time, str) else None
            if parsed_time is None or parsed_time.utcoffset() is None:
                raise ValueError("source-owner version timestamp must declare a timezone")
            version = DataVersion.model_validate(raw_version)
            if version.strategy.value != self.extension.version_strategy:
                raise ValueError(
                    "source boundary strategy differs from its versioned owner contract"
                )
            if not version.value.strip():
                raise ValueError("source boundary value is empty")
            if version.strategy is VersionStrategy.REVISION:
                if not version.value.isascii() or not version.value.isdecimal():
                    raise ValueError("source revision must be an unsigned decimal value")
                if snapshots and int(version.value) <= int(snapshots[-1].version.value):
                    raise ValueError("source revisions do not advance")
            if version.strategy is VersionStrategy.TIMESTAMP:
                value_time = datetime.fromisoformat(version.value)
                if value_time.utcoffset() is None or value_time != version.timestamp:
                    raise ValueError("source timestamp value and declared epoch differ")
                if snapshots and version.timestamp <= snapshots[-1].version.timestamp:
                    raise ValueError("source timestamp boundaries do not advance")
            if version.value in version_values:
                raise ValueError("ambiguous source boundary")
            version_values.add(version.value)
            records = _rows(snapshot["rows"])
            total_rows += len(records)
            if total_rows > self.resource_profile.max_history_rows:
                raise ValueError("source history exceeds its selected row profile")
            for row in records:
                if any(
                    field_value_violation(row.get(field.name), field) is not None
                    for field in schema.fields
                    if field.name in roles
                ):
                    raise ValueError("source owner event/version violates its concrete schema")
                _normalized_row(
                    row,
                    data_fields=data_fields,
                    transport_fields=transport_fields,
                    allow_transport=False,
                )
            _require_append_only_rows(
                records,
                snapshots[-1].rows if snapshots else (),
                key_fields=roles,
                data_fields=data_fields,
                transport_fields=transport_fields,
                profile=self.resource_profile,
                spill_directory=self.spill_directory,
            )
            snapshots.append(
                _FiniteSnapshot(
                    version,
                    tuple(_freeze_json_value(dict(row)) for row in records),
                )
            )
        selected = [
            index
            for index, snapshot in enumerate(snapshots)
            if snapshot.version.value == payload["current_version"]
        ]
        if selected != [len(snapshots) - 1]:
            raise ValueError("current source boundary must be the final actual owner snapshot")
        return ReconciledSourceFrame(
            reader=self,
            fixture_hash=content_hash(raw),
            fixture_payload=cast("Mapping[str, Any]", _freeze_json_value(payload)),
            fixture_bytes=raw,
            snapshots=tuple(snapshots),
            current_index=selected[0],
            resource_profile=self.resource_profile,
            tenant_id=tenant_id,
        )


def resolve_source_progress_frame(
    readers: tuple[FiniteSourceProgressReader, ...],
    *,
    connector_id: str,
    dataset_id: str,
    tenant_id: str | None,
) -> ReconciledSourceFrame | None:
    """Resolve a unique host-selected reader without a second source registry."""
    selected = [
        reader
        for reader in readers
        if type(reader) is FiniteSourceProgressReader
        and reader.extension.connector_id == connector_id
        and reader.extension.dataset_id == dataset_id
    ]
    if not selected:
        return None
    if len(selected) != 1:
        raise ValueError("source progress reader is ambiguous")
    return selected[0].freeze(tenant_id=tenant_id)


def load_source_progress_witness(
    store: ArtifactStore, witness_ref: ArtifactRef
) -> ReconciledSourceFrame:
    """Recompute a retained bounded replay proof for a fresh downstream reader.

    This proves the recorded finite source view, not that a local path is still
    current. Cursor and stream authority additionally bind/assert the actual
    physical transport in the current invocation. No saved declaration alone
    grants currentness or live provider authority.
    """
    if (
        witness_ref.kind != _WITNESS_KIND
        or witness_ref.media_type != "application/json"
        or witness_ref.manifest_profile_sha256 is None
    ):
        raise ValueError("source witness has no exact selected profile")
    witness = load_core_json_artifact(store, witness_ref)
    if not isinstance(witness, dict) or (
        witness.get("schema_version") != "fabric.finite_source_progress_witness.v1"
        or witness.get("predicate_class") != "recomputed"
        or witness.get("admission_scope") != "finite_source_fixture"
        or witness.get("unresolved_by_construction")
        != [
            "live_provider_completeness_currentness",
            "external_source_rights",
            "production_event_identity_semantics",
        ]
    ):
        raise ValueError("source witness scope is not the bounded replay contract")
    source = SourceContract.model_validate(witness.get("source_contract"))
    extension_payload = witness.get("extension")
    extension = SourceProgressContract.model_validate(extension_payload)
    legacy_extension = isinstance(extension_payload, dict) and "transport_fields" not in (
        extension_payload
    )
    legacy_identity_only = extension.transport_kind == "jsonl_file" and legacy_extension
    expected_extension_hash = (
        content_hash(to_canonical_bytes(extension_payload, spec=CanonSpec(forbid_floats=False)))
        if legacy_extension
        else extension.content_hash
    )
    if witness.get("extension_content_hash") != expected_extension_hash:
        raise ValueError("source witness extension hash differs from its actual owner")
    profile_payload = witness.get("resource_profile")
    profile = (
        SourceProgressResourceProfile()
        if profile_payload is None
        else SourceProgressResourceProfile.model_validate(profile_payload)
    )
    tenant = witness.get("tenant_id")
    if tenant is not None and not isinstance(tenant, str):
        raise ValueError("source witness tenant is invalid")
    raw = witness.get("source_history_json")
    if not isinstance(raw, str) or content_hash(raw.encode()) != witness.get("fixture_sha256"):
        raise ValueError("source witness history bytes do not match")
    reader = FiniteSourceProgressReader(Path("."), source, extension, resource_profile=profile)
    old = reader._parse_history(raw.encode(), tenant_id=tenant)
    identity = witness.get("transport_identity")
    if (
        not isinstance(identity, dict)
        or set(identity) != {"kind", "path", "device", "inode", "connection_scope", "partition_key"}
        or any(not isinstance(value, str) or not value for value in identity.values())
    ):
        raise ValueError("source witness transport identity is incomplete")
    if (
        identity["kind"] != extension.transport_kind
        or identity["partition_key"] != extension.partition_key
    ):
        raise ValueError("source witness transport/partition differs from its owner")
    transport_raw = (
        raw if extension.transport_kind == "finite_history_file" else witness.get("transport_jsonl")
    )
    if not isinstance(transport_raw, str) or content_hash(transport_raw.encode()) != witness.get(
        "transport_sha256"
    ):
        raise ValueError("source witness transport bytes do not match")
    if legacy_identity_only:
        old._validate_transport_identity_only(transport_raw.encode())
    else:
        old._validate_transport_bytes(transport_raw.encode())
    return replace(
        old,
        _transport_identity=MappingProxyType(identity),
        transport_bytes_hash=content_hash(transport_raw.encode()),
        transport_bytes=transport_raw.encode(),
        transport_payload_verified=not legacy_identity_only,
    )


def project_partial_source_scope(
    store: ArtifactStore,
    evidence_ref: EvidenceBundleRef,
    *,
    frames: dict[tuple[str, str], ReconciledSourceFrame],
    advanced: set[tuple[str, str]],
) -> EvidenceBundleRef:
    """Persist explicit finite limitations on inspectable partial evidence itself.

    These notes are an audit projection, never an admission predicate. Actual
    protected progress still uses the resolved owner/payload/provenance intake.
    The original evidence remains a direct selected input of this projection.
    """
    from polisyos.core.artifacts.manifest import input_ref_from_artifact_ref
    from polisyos.core.contracts.fabric import EvidenceStep

    evidence, manifest = load_source_evidence_bundle(store, evidence_ref)
    evidence_schema = require_source_evidence_schema(manifest)
    inputs = [input_ref_from_artifact_ref(evidence_ref, role="source_evidence")]
    steps = list(evidence.transforms)
    notes = [
        *evidence.notes,
        "Partial evidence is not a completed source collection; production completeness, "
        "currentness, rights and live event meaning are not established by this replay adapter.",
    ]
    for key, frame in sorted(frames.items()):
        try:
            witness = frame.witness(store)
        except (LookupError, OSError, TypeError, ValueError):
            notes.append(
                f"source_progress:{key[0]}:{key[1]}:not_established; "
                "current source witness unavailable"
            )
            continue
        inputs.append(input_ref_from_artifact_ref(witness, role="source_progress_witness"))
        steps.append(
            EvidenceStep(
                op="bounded_source_progress_scope",
                details={
                    "connector_id": key[0],
                    "dataset_id": key[1],
                    "admission_scope": "finite_source_fixture",
                    "production_currentness": "not_established",
                    "source_cursor_advanced": key in advanced,
                    "witness_ref": str(witness.artifact_id),
                    "witness_manifest_profile_sha256": witness.manifest_profile_sha256 or "",
                },
            )
        )
        notes.append(
            f"source_progress:{key[0]}:{key[1]}:finite_source_fixture; "
            "production_currentness, rights and live event semantics not_established; "
            "partial evidence is not a completed source collection"
        )
    projected = evidence.model_copy(update={"transforms": steps, "notes": notes})
    ref = store.put_json(
        projected,
        ArtifactWriteOptions(
            kind=evidence_ref.kind,
            media_type="application/json",
            schema=evidence_schema,
            governance=manifest.governance,
            inputs=inputs,
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    if (
        not store.verify(ref).ok
        or EvidenceBundle.model_validate(load_core_json_artifact(store, ref)) != projected
    ):
        raise ValueError("partial source scope projection did not persist exactly")
    return EvidenceBundleRef.model_validate(ref.model_dump(mode="python"))
