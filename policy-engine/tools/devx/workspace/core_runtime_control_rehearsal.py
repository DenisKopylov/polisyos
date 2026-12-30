"""Prepare and observe one isolated PostgreSQL control-worker rehearsal."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import multiprocessing as mp
import os
import queue
import re
import stat
import subprocess
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol

if TYPE_CHECKING:
    from polisyos.core.contracts.control import ExecutionProfile
    from polisyos.runtime.http.services.control_plane_store import (
        ControlJobRecord,
        ControlPlaneStore,
        ControlWorkerLeaseRecord,
    )
    from tools.quality.testing.stand2_workload_manifest import VerifiedWorkloadManifest

DISPOSABLE_POSTGRES_DSN_ENV = "POLISYOS_TEST_C57_DISPOSABLE_PG_DSN"
CONTROL_PROFILE_SCHEMA = "polisyos.runtime.control_rehearsal_manifest.v1"
CONTROL_RECEIPT_SCHEMA = "polisyos.runtime.control_rehearsal_receipt.v1"
_WORKER_EXIT_AFTER_COMMIT = 73
_WORKER_ID_PREFIX = "control-rehearsal-"
_OPERATION_DEFINITIONS = (
    (
        "empty_selection_no_dispatch",
        "The real polling worker observes an empty SQL queue without entering its handler.",
        (),
    ),
    (
        "checkpoint_commit_reply_loss",
        "The worker leases once, persists a CAS checkpoint and completion, then exits before replying.",
        ("worker_exit_after_commit_before_reply", "heartbeat_lost"),
    ),
    (
        "cancelled_stale_attempt_refusal",
        "A cancelled job refuses a stale attempt without a second event or CAS publication.",
        ("late_stale_attempt_after_cancel",),
    ),
)
_SYSTEM_SCHEMAS = frozenset({"information_schema", "pg_catalog", "public"})
_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_REVISION_RE = re.compile(r"^[0-9a-f]{40,64}$")
_NAME_RE = re.compile(r"^[a-z][a-z0-9._-]{1,62}$")
_CONTROL_SCHEMA_TABLES = (
    "control_jobs",
    "control_job_events",
    "control_pre_admission_attempts",
    "control_pre_admission_attempt_events",
    "control_job_progress",
    "runtime_acquisition_action_heads",
    "runtime_acquisition_evaluation_frontier_heads",
    "runtime_acquisition_evaluation_frontier_versions",
    "runtime_generic_model_input_evaluation_frontier_heads",
    "runtime_generic_model_input_evaluation_frontier_versions",
    "runtime_generic_model_input_evaluation_uses",
    "control_worker_leases",
    "control_outbox_events",
    "control_search_hte_delivery_order",
    "control_diagnostic_events",
    "runtime_operation_intents",
    "runtime_protected_promotion_effects",
    "runtime_protected_promotion_heads",
    "control_dead_letter_jobs",
    "runtime_scenario_heads",
    "runtime_step_up_replays",
    "runtime_human_decision_reservations",
    "runtime_framing_proposal_heads",
    "runtime_framing_proposal_reservations",
)
_EXPECTED_SQL_TABLE_DELTA = dict.fromkeys(_CONTROL_SCHEMA_TABLES, 0)
_EXPECTED_SQL_TABLE_DELTA.update(
    control_jobs=1,
    control_job_events=3,
    control_job_progress=1,
    control_worker_leases=1,
    control_outbox_events=3,
    control_diagnostic_events=1,
)
_DATABASE_NAME_RE = re.compile(r"^(?:test(?:[0-9]+|_)|disposable_)[a-z0-9_-]+$")


class _MessageQueue(Protocol):
    """Narrow process queue contract used by the worker observer."""

    def put(self, item: dict[str, object], /) -> None: ...

    def get(self, *, timeout: float | None = None) -> dict[str, object]: ...


class _CommitGate(Protocol):
    """Process event that pauses the worker until the observer injects reply loss."""

    def wait(self, timeout: float | None = None) -> bool: ...

    def set(self) -> None: ...


class _ReplyConnection(Protocol):
    """One-way process reply channel whose receiver is closed by the observer."""

    def send(self, item: object) -> None: ...


class ControlRehearsalInputError(ValueError):
    """Reject an incomplete or unsafe local rehearsal input."""


@dataclass(frozen=True, slots=True)
class ControlOperation:
    """One ordered operation in the small runtime control rehearsal profile."""

    label: str
    operation_id: str
    job_id: str | None
    expected_effect: str
    fault_labels: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        """Return the operation with stable JSON field names."""
        return {
            "label": self.label,
            "operation_id": self.operation_id,
            "job_id": self.job_id,
            "expected_effect": self.expected_effect,
            "fault_labels": list(self.fault_labels),
        }


@dataclass(frozen=True, slots=True)
class ControlRehearsalManifest:
    """Bind deterministic operation identities to a verified local test profile."""

    source_revision: str
    runtime_manifest_digest: str
    runtime_profile_root: Path = field(repr=False)
    schema_profile: str
    execution_profile: Literal["dev", "research"]
    seed: int
    run_identity: str
    operations: tuple[ControlOperation, ...]
    workload_recipe_digest: str
    manifest_digest: str

    def operation(self, label: str) -> ControlOperation:
        """Resolve one declared operation by its stable label."""
        for operation in self.operations:
            if operation.label == label:
                return operation
        raise KeyError(label)

    def to_dict(self) -> dict[str, object]:
        """Return the complete input manifest as JSON-safe data."""
        return {
            "schema_version": CONTROL_PROFILE_SCHEMA,
            "source_revision": self.source_revision,
            "runtime_manifest_digest": self.runtime_manifest_digest,
            "runtime_manifest_path": "runtime-workload-manifest.json",
            "schema_profile": self.schema_profile,
            "execution_profile": self.execution_profile,
            "seed": self.seed,
            "run_identity": self.run_identity,
            "operations": [operation.to_dict() for operation in self.operations],
            "operation_ids": [operation.operation_id for operation in self.operations],
            "workload_recipe_digest": self.workload_recipe_digest,
            "manifest_digest": self.manifest_digest,
            "purpose": "isolated local runtime rehearsal",
            "authoritative_for": ["reproducible operation identity", "observed SQL/CAS readback"],
            "may_not_use_for": [
                "production permission",
                "deployment readiness",
                "latency or resource acceptance",
                "PostgreSQL crash or WAL recovery",
            ],
        }


@dataclass(frozen=True, slots=True)
class PostgresScope:
    """Sanitized identity of the only database scope admitted by the rehearsal."""

    database_name: str
    schema_name: str
    server_major: int
    local_server: bool
    server_address: str | None
    server_port: int | None
    schema_objects: tuple[str, ...]


def validate_new_rehearsal_cas_root(path: Path) -> Path:
    """Validate a new, canonical CAS directory path without creating it."""
    absolute = path.absolute()
    try:
        if absolute.resolve(strict=False) != absolute:
            raise ControlRehearsalInputError("cas_root_symlink_alias_refused")
        parent = absolute.parent
        if not parent.is_dir() or parent.resolve(strict=True) != parent.absolute():
            raise ControlRehearsalInputError("cas_root_parent_invalid")
    except OSError as exc:
        raise ControlRehearsalInputError("cas_root_path_validation_failed") from exc
    if absolute.exists() or absolute.is_symlink():
        raise ControlRehearsalInputError("cas_root_must_not_exist")
    return absolute


def create_new_rehearsal_cas_root(path: Path) -> Path:
    """Atomically create an owner-only, previously absent CAS root."""
    absolute = validate_new_rehearsal_cas_root(path)
    try:
        absolute.mkdir(mode=0o700)
    except FileExistsError as exc:
        raise ControlRehearsalInputError("cas_root_must_not_exist") from exc
    if not absolute.is_dir() or absolute.resolve(strict=True) != absolute:
        raise ControlRehearsalInputError("cas_root_created_with_alias")
    return absolute


def _canonical_json(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _sha256(payload: bytes) -> str:
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def build_control_rehearsal_manifest(
    *,
    runtime_workload: VerifiedWorkloadManifest,
    schema_profile: str,
    execution_profile: Literal["dev", "research"] = "dev",
    seed: int = 1015,
    run_identity: str,
    source_revision: str | None = None,
) -> ControlRehearsalManifest:
    """Create operation identities from a verified 10.11 workload manifest."""
    from tools.quality.testing.stand2_workload_manifest import VerifiedWorkloadManifest

    if not isinstance(runtime_workload, VerifiedWorkloadManifest):
        raise ControlRehearsalInputError("verified_runtime_workload_manifest_required")
    profile_root = runtime_workload.manifest_path.parent
    if (
        runtime_workload.manifest_path.name != "runtime-workload-manifest.json"
        or runtime_workload.profile_path.parent != profile_root
        or runtime_workload.profile_path.name != "profile.json"
        or runtime_workload.receipt_path.parent != profile_root
        or runtime_workload.receipt_path.name != "python-receipt.json.gz"
    ):
        raise ControlRehearsalInputError("runtime_workload_manifest_path_invalid")
    runtime_manifest_digest = runtime_workload.workload_digest
    manifest_source_revision = runtime_workload.source_revision
    if source_revision is not None and source_revision != manifest_source_revision:
        raise ControlRehearsalInputError("runtime_workload_source_revision_mismatch")
    source_revision = manifest_source_revision
    if type(source_revision) is not str or not _REVISION_RE.fullmatch(source_revision):
        raise ControlRehearsalInputError("source_revision_must_be_full_git_sha")
    if type(runtime_manifest_digest) is not str or not _SHA256_RE.fullmatch(
        runtime_manifest_digest
    ):
        raise ControlRehearsalInputError("runtime_manifest_digest_must_be_sha256")
    if (
        not _NAME_RE.fullmatch(schema_profile)
        or schema_profile.casefold() in _SYSTEM_SCHEMAS
        or schema_profile.startswith("pg_")
    ):
        raise ControlRehearsalInputError("schema_profile_must_name_a_non_public_schema")
    if execution_profile not in {"dev", "research"}:
        raise ControlRehearsalInputError("execution_profile_invalid")
    if type(seed) is not int or seed < 0:
        raise ControlRehearsalInputError("seed_must_be_a_nonnegative_integer")
    if not _NAME_RE.fullmatch(run_identity):
        raise ControlRehearsalInputError("run_identity_invalid")

    identity_basis = {
        "schema_version": CONTROL_PROFILE_SCHEMA,
        "source_revision": source_revision,
        "runtime_manifest_digest": runtime_manifest_digest,
        "schema_profile": schema_profile,
        "execution_profile": execution_profile,
        "seed": seed,
        "run_identity": run_identity,
    }
    operations: list[ControlOperation] = []
    for label, expected_effect, fault_labels in _OPERATION_DEFINITIONS:
        operation_basis = {**identity_basis, "operation": label}
        operation_id = hashlib.sha256(_canonical_json(operation_basis)).hexdigest()
        job_id = (
            None
            if label == "empty_selection_no_dispatch"
            else f"job-runtime-rehearsal-{operation_id[:32]}"
        )
        operations.append(
            ControlOperation(
                label=label,
                operation_id=operation_id,
                job_id=job_id,
                expected_effect=expected_effect,
                fault_labels=fault_labels,
            )
        )
    recipe = [operation.to_dict() for operation in operations]
    recipe_digest = _sha256(_canonical_json(recipe))
    manifest_basis = {
        **identity_basis,
        "operations": recipe,
        "workload_recipe_digest": recipe_digest,
    }
    manifest_digest = _sha256(_canonical_json(manifest_basis))
    return ControlRehearsalManifest(
        source_revision=source_revision,
        runtime_manifest_digest=runtime_manifest_digest,
        runtime_profile_root=profile_root,
        schema_profile=schema_profile,
        execution_profile=execution_profile,
        seed=seed,
        run_identity=run_identity,
        operations=tuple(operations),
        workload_recipe_digest=recipe_digest,
        manifest_digest=manifest_digest,
    )


def validate_postgres_scope(
    *,
    database_name: str,
    schema_name: str,
    server_version_num: int,
    server_address: str | None,
    expected_schema: str,
    server_port: int | None = None,
    schema_objects: tuple[str, ...] = (),
) -> PostgresScope:
    """Fail closed unless the designated local test database has the expected scope."""
    if not _DATABASE_NAME_RE.fullmatch(database_name.casefold()):
        raise ControlRehearsalInputError("postgres_database_not_a_test_database")
    if (
        schema_name != expected_schema
        or schema_name.casefold() in _SYSTEM_SCHEMAS
        or schema_name.startswith("pg_")
    ):
        raise ControlRehearsalInputError("postgres_schema_profile_mismatch")
    if server_version_num // 10_000 != 16:
        raise ControlRehearsalInputError("postgres_server_must_be_version_16")
    if server_port is not None and not 1 <= server_port <= 65_535:
        raise ControlRehearsalInputError("postgres_server_port_invalid")
    try:
        local_server = server_address is None or ipaddress.ip_address(server_address).is_loopback
    except ValueError as exc:
        raise ControlRehearsalInputError("postgres_server_address_invalid") from exc
    if not local_server:
        raise ControlRehearsalInputError("postgres_server_must_be_local")
    return PostgresScope(
        database_name=database_name,
        schema_name=schema_name,
        server_major=16,
        local_server=True,
        server_address=server_address,
        server_port=server_port,
        schema_objects=schema_objects,
    )


def classify_control_rehearsal(
    readback: Mapping[str, Any],
) -> Literal["verified_after_reply_loss", "recovery_required"]:
    """Resolve the injected uncertainty only when independent SQL and CAS agree."""
    sql = readback.get("sql_readback")
    cas = readback.get("cas_readback")
    heartbeat = readback.get("heartbeat")
    expected_job_id = readback.get("expected_job_id")
    expected_operation_id = readback.get("expected_operation_id")
    expected_manifest_digest = readback.get("expected_manifest_digest")
    if not all(isinstance(value, Mapping) for value in (sql, cas, heartbeat)):
        return "recovery_required"
    receipt = sql.get("receipt")
    if not isinstance(receipt, Mapping):
        return "recovery_required"
    heartbeat_samples = heartbeat.get("samples")
    if not isinstance(heartbeat_samples, list):
        return "recovery_required"
    active_updates = {
        sample.get("heartbeat_at")
        for sample in heartbeat_samples
        if isinstance(sample, Mapping)
        and sample.get("active_job_id") == expected_job_id
        and isinstance(sample.get("heartbeat_at"), str)
    }
    event_payloads = sql.get("event_payloads")
    running_payload = (
        event_payloads.get("job_running") if isinstance(event_payloads, Mapping) else None
    )
    completed_payload = (
        event_payloads.get("job_completed") if isinstance(event_payloads, Mapping) else None
    )
    raw_checkpoint_ref = receipt.get("checkpoint_ref")
    receipt_checkpoint_id = (
        raw_checkpoint_ref.get("artifact_id") if isinstance(raw_checkpoint_ref, Mapping) else None
    )
    checks = (
        readback.get("process_exit_code") == _WORKER_EXIT_AFTER_COMMIT,
        readback.get("reply_fault_injected") is True,
        readback.get("reply_received") is False,
        readback.get("handler_start_count") == 1,
        readback.get("expected_payload_ref") == sql.get("payload_ref"),
        sql.get("run_id") == readback.get("expected_run_id"),
        isinstance(running_payload, Mapping)
        and running_payload.get("attempt") == 1
        and running_payload.get("lease_owner") == readback.get("expected_worker_id"),
        isinstance(completed_payload, Mapping)
        and completed_payload.get("attempt") == 1
        and completed_payload.get("lease_owner") == readback.get("expected_worker_id"),
        readback.get("empty_selection_observed") is True,
        readback.get("empty_selection_dispatch_count") == 0,
        "empty_selection_active_job_id" in readback,
        readback.get("empty_selection_active_job_id") is None,
        readback.get("empty_selection_worker_state") == "idle",
        readback.get("sql_table_delta") == _EXPECTED_SQL_TABLE_DELTA,
        readback.get("cas_selected_count") == 2,
        isinstance(readback.get("input_payload_readback"), Mapping)
        and readback["input_payload_readback"].get("status") == "verified"
        and readback["input_payload_readback"].get("artifact_ref")
        == readback.get("expected_payload_ref"),
        heartbeat.get("lost") is True,
        len(active_updates) >= 2,
        sql.get("job_id") == expected_job_id,
        sql.get("state") == "completed",
        "lease_owner" in sql and sql.get("lease_owner") is None,
        sql.get("outbox_receipt") == receipt,
        sql.get("profile") == readback.get("expected_execution_profile"),
        sql.get("attempt") == 1,
        sql.get("accepted_job_ids") == [expected_job_id],
        sql.get("terminal_job_ids") == [expected_job_id],
        sql.get("event_types") == ["job_created", "job_running", "job_completed"],
        sql.get("outbox_topics")
        == ["control.job.created", "control.job.running", "control.job.completed"],
        receipt.get("schema_version") == CONTROL_RECEIPT_SCHEMA,
        receipt.get("operation_id") == expected_operation_id,
        receipt.get("manifest_digest") == expected_manifest_digest,
        receipt.get("lease_attempt") == 1,
        receipt_checkpoint_id == cas.get("checkpoint_ref"),
        receipt_checkpoint_id == cas.get("checkpoint_sha256"),
        isinstance(raw_checkpoint_ref, Mapping)
        and isinstance(raw_checkpoint_ref.get("manifest_profile_sha256"), str)
        and raw_checkpoint_ref.get("manifest_profile_sha256") == cas.get("manifest_profile_sha256"),
        cas.get("run_id") == readback.get("expected_run_id"),
        cas.get("workflow_manifest_digest") == expected_manifest_digest,
        cas.get("operation_ids") == [expected_operation_id],
        receipt.get("checkpoint_sha256") == cas.get("checkpoint_sha256"),
        cas.get("status") == "verified",
        isinstance(cas.get("checkpoint_ref"), str),
        isinstance(cas.get("checkpoint_sha256"), str),
    )
    return "verified_after_reply_loss" if all(checks) else "recovery_required"


def _read_postgres_scope(dsn: str, schema_profile: str) -> PostgresScope:
    try:
        import psycopg
    except ImportError as exc:
        raise ControlRehearsalInputError("psycopg_unavailable") from exc
    try:
        with psycopg.connect(dsn, autocommit=True) as connection, connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT current_database(), current_schema(),
                       current_setting('server_version_num')::integer,
                       inet_server_addr()::text, inet_server_port()
                """
            )
            database_name, schema_name, version_num, server_address, server_port = cursor.fetchone()
            cursor.execute(
                """
                SELECT object_kind, object_name
                FROM (
                    SELECT 'relation' AS object_kind, rel.relname AS object_name
                    FROM pg_catalog.pg_class AS rel
                    JOIN pg_catalog.pg_namespace AS ns ON ns.oid = rel.relnamespace
                    WHERE ns.nspname = current_schema()
                    UNION ALL
                    SELECT 'routine' AS object_kind, proc.proname AS object_name
                    FROM pg_catalog.pg_proc AS proc
                    JOIN pg_catalog.pg_namespace AS ns ON ns.oid = proc.pronamespace
                    WHERE ns.nspname = current_schema()
                    UNION ALL
                    SELECT 'type' AS object_kind, typ.typname AS object_name
                    FROM pg_catalog.pg_type AS typ
                    JOIN pg_catalog.pg_namespace AS ns ON ns.oid = typ.typnamespace
                    WHERE ns.nspname = current_schema()
                ) AS schema_objects
                ORDER BY object_kind, object_name
                """
            )
            schema_objects = tuple(
                f"{object_kind}:{object_name}" for object_kind, object_name in cursor.fetchall()
            )
    except Exception as exc:
        raise ControlRehearsalInputError("postgres_scope_read_failed") from exc
    if server_address is not None and server_port is None:
        raise ControlRehearsalInputError("postgres_endpoint_port_missing")
    return validate_postgres_scope(
        database_name=str(database_name),
        schema_name=str(schema_name),
        server_version_num=int(version_num),
        server_address=str(server_address) if server_address is not None else None,
        expected_schema=schema_profile,
        server_port=int(server_port) if server_port is not None else None,
        schema_objects=schema_objects,
    )


def _source_read_receipts() -> list[dict[str, str]]:
    repo_root = Path(__file__).resolve(strict=True).parents[4]
    source_paths = (
        "policy-engine/tools/devx/workspace/core_runtime_long_soak.py",
        "policy-engine/tools/devx/workspace/core_runtime_control_rehearsal.py",
        "policy-engine/src/polisyos/runtime/http/services/control_plane_store.py",
        "policy-engine/src/polisyos/runtime/http/services/control_worker.py",
        "policy-engine/src/polisyos/core/artifacts/store.py",
        "policy-engine/src/polisyos/common/async_tools/__init__.py",
        "policy-engine/src/polisyos/scientist/orchestration/engine/checkpoint.py",
        "policy-engine/src/polisyos/scientist/orchestration/engine/state.py",
    )
    records: list[dict[str, str]] = []
    for relative_path in source_paths:
        candidate = repo_root / relative_path
        absolute = candidate.absolute()
        try:
            path = candidate.resolve(strict=True)
        except OSError as exc:
            raise ControlRehearsalInputError("runner_source_unavailable") from exc
        if path != absolute:
            raise ControlRehearsalInputError("runner_source_symlink_alias_refused")
        info = path.stat()
        if not stat.S_ISREG(info.st_mode):
            raise ControlRehearsalInputError("runner_source_not_regular")
        records.append({"path": relative_path, "sha256": _sha256(path.read_bytes())})
    return records


def _source_revision_read_receipts(
    revision: str,
    working_files: list[dict[str, str]],
) -> list[dict[str, str | None]]:
    """Compare each observed source file with the exact Git tree revision."""
    repo_root = Path(__file__).resolve(strict=True).parents[4]
    environment = {"GIT_OPTIONAL_LOCKS": "0", "PATH": os.environ.get("PATH", "")}
    receipts: list[dict[str, str | None]] = []
    for item in working_files:
        relative_path = item["path"]
        result = subprocess.run(
            ["git", "show", f"{revision}:{relative_path}"],
            cwd=repo_root,
            env=environment,
            check=False,
            capture_output=True,
            timeout=3,
        )
        committed_sha256 = _sha256(result.stdout) if result.returncode == 0 else None
        receipts.append(
            {
                "path": relative_path,
                "working_sha256": item["sha256"],
                "revision_sha256": committed_sha256,
                "status": "matched"
                if committed_sha256 == item["sha256"]
                else "mismatch_or_not_committed",
            }
        )
    return receipts


def _read_head_revision() -> str:
    repo_root = Path(__file__).resolve(strict=True).parents[4]
    environment = {"GIT_OPTIONAL_LOCKS": "0", "PATH": os.environ.get("PATH", "")}
    result = subprocess.run(
        ["git", "rev-parse", "--verify", "HEAD"],
        cwd=repo_root,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
        timeout=3,
    )
    revision = result.stdout.strip().lower()
    if result.returncode != 0 or not _REVISION_RE.fullmatch(revision):
        raise ControlRehearsalInputError("source_revision_read_failed")
    return revision


def _runtime_workload_source_root() -> Path:
    """Resolve the checkout whose selected sources must match the workload receipt."""
    return Path(__file__).resolve(strict=True).parents[3]


def _first_mapping_row(rows: list[Any]) -> Mapping[str, Any] | None:
    if not rows:
        return None
    row = rows[0]
    return row if isinstance(row, Mapping) else None


def _schema_control_counts(store: ControlPlaneStore) -> dict[str, int]:
    discovered = store._fetchall(
        "SELECT table_name FROM information_schema.tables "
        "WHERE table_schema = current_schema() AND table_type = 'BASE TABLE' ORDER BY table_name",
        (),
    )
    table_names = {str(row["table_name"]) for row in discovered if isinstance(row, Mapping)}
    if table_names != set(_CONTROL_SCHEMA_TABLES):
        raise ControlRehearsalInputError("control_schema_table_set_mismatch")
    # These names are code-owned constants, after requiring the database set to
    # match the same exact tuple. They are not caller-controlled identifiers.
    count_query = "\nUNION ALL\n".join(
        f"SELECT '{table_name}' AS table_name, COUNT(*) AS row_count FROM {table_name}"  # noqa: S608
        for table_name in _CONTROL_SCHEMA_TABLES
    )
    rows = store._fetchall(count_query, ())
    counts = {
        str(row["table_name"]): int(row["row_count"]) for row in rows if isinstance(row, Mapping)
    }
    if set(counts) != set(_CONTROL_SCHEMA_TABLES):
        raise ControlRehearsalInputError("control_table_count_read_failed")
    return counts


def _worker_process(
    dsn: str,
    sqlite_path: str,
    cas_root: str,
    manifest: dict[str, Any],
    operation_id: str,
    job_id: str,
    run_id: str,
    payload_ref: str,
    worker_id: str,
    message_queue: _MessageQueue,
    commit_gate: _CommitGate,
    reply_connection: _ReplyConnection,
) -> None:
    """Run the canonical polling worker and inject a process exit after SQL commit."""
    from polisyos.common.async_tools import run_coro_sync
    from polisyos.core.artifacts.store import FileSystemCAS
    from polisyos.runtime.http.services.control_plane_store import ControlPlaneStore
    from polisyos.runtime.http.services.control_worker import ControlWorker
    from polisyos.scientist.orchestration.engine.checkpoint import CASCheckpointHook
    from polisyos.scientist.orchestration.engine.state import ExperimentState

    store = ControlPlaneStore(
        backend="postgres",
        sqlite_path=Path(sqlite_path),
        postgres_dsn=dsn,
    )
    cas = FileSystemCAS(Path(cas_root))
    emitted_empty = False
    original_lease = store.lease_next_job

    def observe_lease(
        *,
        worker_id: str,
        lease_seconds: int = 60,
        stop_requested: Callable[[], bool] | None = None,
        execution_profile: ExecutionProfile | None = None,
    ) -> ControlJobRecord | None:
        nonlocal emitted_empty
        job = original_lease(
            worker_id=worker_id,
            lease_seconds=lease_seconds,
            stop_requested=stop_requested,
            execution_profile=execution_profile,
        )
        if job is None and not emitted_empty:
            emitted_empty = True
            message_queue.put(
                {
                    "kind": "empty_selection",
                    "worker_id": worker_id,
                    "operation_id": manifest["operations"][0]["operation_id"],
                    "handler_calls": 0,
                }
            )
        return job

    store.lease_next_job = observe_lease  # type: ignore[method-assign]

    def handle(job: ControlJobRecord) -> None:
        try:
            if job.payload_ref is None:
                raise RuntimeError("rehearsal_worker_payload_ref_missing")
            input_payload = json.loads(cas.get_bytes(job.payload_ref).decode("utf-8"))
            expected_payload = {
                "operation_id": operation_id,
                "manifest_digest": manifest["manifest_digest"],
                "job_id": job_id,
                "profile": manifest["execution_profile"],
            }
            if (
                job.job_id != job_id
                or job.run_id != run_id
                or job.effective_execution_profile != manifest["execution_profile"]
                or input_payload != expected_payload
            ):
                raise RuntimeError("rehearsal_worker_input_binding_mismatch")
            message_queue.put(
                {
                    "kind": "handler_started",
                    "worker_id": worker_id,
                    "worker_pid": os.getpid(),
                    "job_id": job.job_id,
                    "profile": job.effective_execution_profile,
                    "payload_ref": job.payload_ref,
                    "attempt": job.attempt,
                }
            )
            if not commit_gate.wait(8):
                raise RuntimeError("rehearsal_commit_gate_timeout")
            hook = CASCheckpointHook(
                store=cas,
                run_dir=Path(cas_root) / "checkpoint-runs" / run_id,
                checkpoint_policy="strict",
            )
            state = ExperimentState(
                run_id=run_id,
                params={
                    "phase": "SIMULATION",
                    "items": [operation_id],
                    "metrics": {"step": 1},
                    "step": 1,
                },
            )
            result = run_coro_sync(
                hook.on_node_complete_async(
                    state=state,
                    alias="runtime_control_rehearsal",
                    node_id="scientist.node_runtime_control_rehearsal@1.0.0",
                    completed_nodes=["runtime_control_rehearsal"],
                    workflow_id="core_runtime_control_rehearsal",
                    workflow_fingerprint=manifest["manifest_digest"].removeprefix("sha256:"),
                    cache_entry_ref=None,
                ),
                timeout_seconds=15,
            )
            if result is None:
                raise RuntimeError("rehearsal_checkpoint_not_written")
            checkpoint_ref = result.checkpoint_ref
            checkpoint_bytes = cas.get_bytes(checkpoint_ref)
            checkpoint_sha256 = _sha256(checkpoint_bytes)
            receipt = {
                "schema_version": CONTROL_RECEIPT_SCHEMA,
                "operation_id": operation_id,
                "manifest_digest": manifest["manifest_digest"],
                "checkpoint_ref": checkpoint_ref.model_dump(mode="json"),
                "checkpoint_sha256": checkpoint_sha256,
                "lease_attempt": job.attempt,
            }
            store.complete_job(
                job_id=job.job_id,
                progress={"runtime_control_rehearsal_receipt": receipt},
            )
            try:
                reply_connection.send({"kind": "job_completed_reply", "job_id": job_id})
            except (BrokenPipeError, EOFError, OSError):
                os._exit(_WORKER_EXIT_AFTER_COMMIT)
            os._exit(_WORKER_EXIT_AFTER_COMMIT + 1)
        except BaseException as exc:
            message_queue.put(
                {
                    "kind": "worker_error",
                    "worker_id": worker_id,
                    "error_class": type(exc).__name__,
                }
            )
            raise

    worker = ControlWorker(
        store=store,
        handler=handle,
        worker_id=worker_id,
        poll_interval_s=0.1,
        lease_seconds=2,
        execution_profile=manifest["execution_profile"],
    )
    message_queue.put({"kind": "worker_ready", "worker_id": worker_id, "worker_pid": os.getpid()})
    worker.start()
    while True:
        time.sleep(0.1)


def _take_message(
    messages: _MessageQueue,
    observed: list[dict[str, object]],
    expected_kind: str,
    *,
    timeout: float,
) -> dict[str, object]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            event = messages.get(timeout=min(0.2, max(0.01, deadline - time.monotonic())))
        except queue.Empty:
            continue
        observed.append(event)
        if event.get("kind") == "worker_error":
            raise ControlRehearsalInputError("worker_process_error")
        if event.get("kind") == expected_kind:
            return event
    raise ControlRehearsalInputError(f"worker_message_timeout:{expected_kind}")


def _lease_snapshot(store: ControlPlaneStore, worker_id: str) -> ControlWorkerLeaseRecord | None:
    return next(
        (
            lease
            for lease in store.list_worker_leases(active_only=False)
            if lease.worker_id == worker_id
        ),
        None,
    )


def _database_now(store: ControlPlaneStore) -> datetime:
    row = store._fetchone("SELECT CURRENT_TIMESTAMP AS observed_at", ())
    if row is None:
        raise ControlRehearsalInputError("database_clock_read_failed")
    value = row.get("observed_at") if isinstance(row, Mapping) else row[0]
    if not isinstance(value, datetime):
        raise ControlRehearsalInputError("database_clock_not_datetime")
    return value


def _heartbeat_sample(
    lease: ControlWorkerLeaseRecord, observed_at: datetime
) -> dict[str, str | None]:
    return {
        "observed_at": observed_at.astimezone(UTC).isoformat(),
        "worker_id": lease.worker_id,
        "state": lease.state,
        "active_job_id": lease.active_job_id,
        "heartbeat_at": lease.heartbeat_at.astimezone(UTC).isoformat(),
        "lease_expires_at": lease.lease_expires_at.astimezone(UTC).isoformat(),
    }


def _readback_sql(store: ControlPlaneStore, job_id: str) -> dict[str, Any]:
    job = store.get_job(job_id)
    events = store._fetchall(
        """
        SELECT event_type, payload_json
        FROM control_job_events
        WHERE job_id = ?
        ORDER BY event_id ASC
        """,
        (job_id,),
    )
    event_types = [str(row["event_type"]) for row in events]
    event_payloads = {
        str(row["event_type"]): json.loads(str(row["payload_json"])) for row in events
    }
    created = store.get_job_created_outbox_event(job_id)
    running = store._get_outbox_event_by_key(
        topic="control.job.running",
        event_key=f"{job_id}:job_running",
    )
    completed = store.get_job_completed_outbox_event(job_id)
    outbox = [item for item in (created, running, completed) if item is not None]
    completion_progress = completed.payload.get("progress") if completed else None
    receipt = None
    if job is not None:
        receipt = job.progress.get("runtime_control_rehearsal_receipt")
    return {
        "job_id": job.job_id if job is not None else None,
        "run_id": job.run_id if job is not None else None,
        "state": job.state if job is not None else None,
        "profile": job.effective_execution_profile if job is not None else None,
        "payload_ref": job.payload_ref if job is not None else None,
        "attempt": job.attempt if job is not None else None,
        "lease_owner": job.lease_owner if job is not None else None,
        "accepted_job_ids": [job_id] if created is not None else [],
        "terminal_job_ids": [job_id] if completed is not None else [],
        "event_types": event_types,
        "event_payloads": event_payloads,
        "outbox_topics": [item.topic for item in outbox],
        "outbox_payloads": [item.payload for item in outbox],
        "outbox_receipt": (
            completion_progress.get("runtime_control_rehearsal_receipt")
            if isinstance(completion_progress, Mapping)
            else None
        ),
        "receipt": receipt,
    }


def _readback_cas(cas_root: Path, receipt: object) -> dict[str, Any]:
    from polisyos.core.artifacts.manifest import ArtifactRef
    from polisyos.core.artifacts.store import FileSystemCAS

    if not isinstance(receipt, Mapping):
        return {"status": "unavailable"}
    raw_ref = receipt.get("checkpoint_ref")
    if not isinstance(raw_ref, Mapping):
        return {"status": "unavailable"}
    ref = ArtifactRef.model_validate(dict(raw_ref), strict=True)
    cas = FileSystemCAS(cas_root)
    if not ref.manifest_profile_sha256 or not cas.verify(ref).ok:
        return {"status": "mismatch"}
    from polisyos.scientist.orchestration.engine.checkpoint import load_checkpoint

    checkpoint = load_checkpoint(cas, ref)
    if checkpoint.state is None or not isinstance(checkpoint.state.get("params"), dict):
        return {"status": "mismatch"}
    payload = cas.get_bytes(ref)
    actual_digest = _sha256(payload)
    expected_digest = receipt.get("checkpoint_sha256")
    if ref.kind != "scientist.checkpoint" or expected_digest != actual_digest:
        return {
            "status": "mismatch",
            "checkpoint_ref": str(ref.artifact_id),
            "checkpoint_sha256": actual_digest,
        }
    return {
        "status": "verified",
        "checkpoint_ref": str(ref.artifact_id),
        "checkpoint_sha256": actual_digest,
        "checkpoint_bytes": len(payload),
        "checkpoint_kind": ref.kind,
        "manifest_profile_sha256": ref.manifest_profile_sha256,
        "run_id": checkpoint.metadata.run_id,
        "workflow_manifest_digest": "sha256:" + checkpoint.metadata.workflow_fingerprint,
        "operation_ids": checkpoint.state["params"].get("items"),
    }


def _base_report(
    manifest: ControlRehearsalManifest,
    *,
    status: str,
    error_code: str | None,
    inputs_read: list[dict[str, Any]],
    source_files: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    profile = manifest.to_dict()
    operations = [dict(item) for item in profile["operations"]]
    for item in operations:
        item["execution_status"] = (
            "not_run_in_10_15_fault_probe"
            if item["label"] == "cancelled_stale_attempt_refusal"
            else "not_established"
        )
    return {
        "schema_version": CONTROL_RECEIPT_SCHEMA,
        "generated_at": datetime.now(UTC).isoformat(),
        "status": status,
        "error_code": error_code,
        "manifest": profile,
        "inputs_read": inputs_read,
        "source_files": source_files or [],
        "selectors": [item["operation_id"] for item in profile["operations"]],
        "exclusions": [
            {
                "operation_id": manifest.operation("cancelled_stale_attempt_refusal").operation_id,
                "reason": (
                    "executed by the matching 10.14 cancellation profile, "
                    "outside this 10.15 fault probe"
                ),
            }
        ],
        "enumerated_denominator": len(profile["operations"]),
        "operations": operations,
        "accepted_job_ids": [],
        "terminal_job_ids": [],
        "sql_table_counts": {"before": {}, "after": {}, "delta": {}},
        "cas_selected_objects": {"count": 0, "items": []},
        "heartbeat_samples": [],
        "sql_readback": {},
        "cas_readback": {},
        "fault_labels_observed": [],
        "resource_thresholds": {
            "latency": "not_measured",
            "memory": "not_measured",
            "wal": "not_measured",
        },
        "unresolved_by_construction": [
            "cancelled_stale_attempt_refusal is exercised by the matching 10.14 profile",
            "production identity, real provider calls and deployments are out of scope",
            "long-duration throughput, memory and WAL thresholds are not measured",
            "PostgreSQL crash, failover and WAL recovery are not exercised",
            "runtime workload digest and operation-set verification are external to this runner",
        ],
        "authoritative_for": ["this isolated local rehearsal readback"],
        "may_not_use_for": [
            "production permission",
            "deployment readiness",
            "performance acceptance",
            "database crash or WAL recovery claims",
        ],
    }


def run_postgres_control_rehearsal(
    manifest: ControlRehearsalManifest,
    *,
    cas_root: Path,
    environment: Mapping[str, str] | None = None,
    startup_timeout_s: float = 8.0,
    heartbeat_timeout_s: float = 4.0,
    recovery_timeout_s: float = 4.0,
) -> dict[str, Any]:
    """Run one local PG16 worker fault probe and reconcile it from outside the worker."""
    try:
        cas_root = validate_new_rehearsal_cas_root(cas_root)
    except ControlRehearsalInputError as exc:
        return _base_report(
            manifest,
            status="not_established",
            error_code=exc.args[0] if exc.args else "cas_root_invalid",
            inputs_read=[],
        )
    from tools.quality.testing.stand2_workload_manifest import (
        WorkloadManifestError,
        verify_workload_manifest,
    )

    profile_root = manifest.runtime_profile_root
    try:
        runtime_workload = verify_workload_manifest(
            profile_root,
            profile_root / "runtime-workload-manifest.json",
            source_root=_runtime_workload_source_root(),
        )
    except WorkloadManifestError:
        return _base_report(
            manifest,
            status="not_established",
            error_code="runtime_workload_manifest_unverified",
            inputs_read=[
                {
                    "name": "10.11 runtime workload manifest",
                    "source": "fixed profile manifest, census inputs and compressed pytest receipt",
                    "status": "refused",
                    "error_code": "runtime_workload_manifest_unverified",
                }
            ],
        )
    if (
        runtime_workload.workload_digest != manifest.runtime_manifest_digest
        or runtime_workload.source_revision != manifest.source_revision
    ):
        return _base_report(
            manifest,
            status="not_established",
            error_code="runtime_workload_manifest_changed_after_binding",
            inputs_read=[
                {
                    "name": "10.11 runtime workload manifest",
                    "source": "fixed profile manifest, census inputs and compressed pytest receipt",
                    "status": "mismatch",
                    "recomputed_sha256": runtime_workload.workload_digest,
                    "bound_sha256": manifest.runtime_manifest_digest,
                    "recomputed_source_revision": runtime_workload.source_revision,
                    "bound_source_revision": manifest.source_revision,
                }
            ],
        )
    inputs_read: list[dict[str, Any]] = [
        {
            "name": "10.11 runtime workload manifest",
            "source": "canonical manifest, selector census, source bindings and compressed pytest receipt",
            "status": "verified",
            "path": "runtime-workload-manifest.json",
            "sha256": runtime_workload.workload_digest,
            "selected_python_files": runtime_workload.totals["selected_python_files"],
            "selected_dashboard_files": runtime_workload.totals["selected_dashboard_files"],
            "selected_pytest_cases": runtime_workload.totals["selected_pytest_cases"],
            "selected_vitest_cases": runtime_workload.totals["selected_vitest_cases"],
        },
        {
            "name": "source revision",
            "source": "verified 10.11 runtime workload manifest and local git HEAD",
            "status": "bound_to_workload_manifest",
            "value": manifest.source_revision,
        },
        {
            "name": "schema profile, seed and run identity",
            "source": "caller",
            "status": "read",
            "schema_profile": manifest.schema_profile,
            "execution_profile": manifest.execution_profile,
            "seed": manifest.seed,
            "run_identity": manifest.run_identity,
        },
    ]
    env = os.environ if environment is None else environment
    dsn = env.get(DISPOSABLE_POSTGRES_DSN_ENV)
    inputs_read.append(
        {
            "name": "PostgreSQL DSN",
            "source": DISPOSABLE_POSTGRES_DSN_ENV,
            "status": "read" if dsn else "absent",
            "value": "<redacted>" if dsn else None,
        }
    )
    if not dsn:
        return _base_report(
            manifest,
            status="not_established",
            error_code="disposable_postgres_dsn_missing",
            inputs_read=inputs_read,
        )

    try:
        source_files = _source_read_receipts()
        head_revision = _read_head_revision()
    except (ControlRehearsalInputError, OSError, subprocess.SubprocessError) as exc:
        return _base_report(
            manifest,
            status="not_established",
            error_code=exc.args[0]
            if isinstance(exc, ControlRehearsalInputError)
            else "source_read_failed",
            inputs_read=inputs_read,
        )
    source_revision_files = _source_revision_read_receipts(head_revision, source_files)
    source_files_match = all(item["status"] == "matched" for item in source_revision_files)
    inputs_read.extend(
        [
            {
                "name": "local git revision",
                "source": "git rev-parse --verify HEAD",
                "status": "matched" if head_revision == manifest.source_revision else "mismatch",
                "value": head_revision,
            },
            {
                "name": "runner source files",
                "source": "regular-file byte reads and git show content binding",
                "status": "matched" if source_files_match else "mismatch",
                "files": source_revision_files,
            },
        ]
    )
    if head_revision != manifest.source_revision:
        return _base_report(
            manifest,
            status="not_established",
            error_code="source_revision_mismatch",
            inputs_read=inputs_read,
            source_files=source_files,
        )
    if not source_files_match:
        return _base_report(
            manifest,
            status="not_established",
            error_code="source_files_revision_mismatch",
            inputs_read=inputs_read,
            source_files=source_files,
        )
    repeat_manifest = build_control_rehearsal_manifest(
        source_revision=manifest.source_revision,
        runtime_workload=runtime_workload,
        schema_profile=manifest.schema_profile,
        execution_profile=manifest.execution_profile,
        seed=manifest.seed,
        run_identity=manifest.run_identity,
    )
    repeat_matches = repeat_manifest == manifest
    inputs_read.append(
        {
            "name": "repeat manifest generation",
            "source": "same revision, runtime digest, schema, seed and run identity",
            "status": "matched" if repeat_matches else "mismatch",
            "manifest_digest": repeat_manifest.manifest_digest,
            "operation_ids": [item.operation_id for item in repeat_manifest.operations],
        }
    )
    if not repeat_matches:
        return _base_report(
            manifest,
            status="not_established",
            error_code="repeat_manifest_mismatch",
            inputs_read=inputs_read,
            source_files=source_files,
        )
    try:
        scope = _read_postgres_scope(dsn, manifest.schema_profile)
    except ControlRehearsalInputError as exc:
        inputs_read.append(
            {
                "name": "PostgreSQL scope",
                "source": "read-only connection identity query",
                "status": "refused",
                "error_code": exc.args[0],
            }
        )
        return _base_report(
            manifest,
            status="not_established",
            error_code=exc.args[0],
            inputs_read=inputs_read,
            source_files=source_files,
        )
    inputs_read.append(
        {
            "name": "PostgreSQL endpoint and database scope",
            "source": "read-only connection identity query",
            "status": "verified",
            "database_name": scope.database_name,
            "server_endpoint": {
                "address": scope.server_address or "unix-socket",
                "port": scope.server_port,
            },
            "schema_name": scope.schema_name,
            "server_major": scope.server_major,
            "local_server": scope.local_server,
        }
    )
    inputs_read.append(
        {
            "name": "schema state before ControlPlaneStore initialization",
            "source": "read-only PostgreSQL catalog query",
            "status": "pristine" if not scope.schema_objects else "refused",
            "object_count": len(scope.schema_objects),
            "objects": list(scope.schema_objects),
        }
    )
    if scope.schema_objects:
        return _base_report(
            manifest,
            status="not_established",
            error_code="control_schema_not_pristine",
            inputs_read=inputs_read,
            source_files=source_files,
        )

    from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
    from polisyos.runtime.http.services.control_plane_store import ControlPlaneStore

    sqlite_path = cas_root.parent / "unused-control.sqlite3"
    writer: Any | None = None
    observer: Any | None = None
    process: Any | None = None
    messages: Any | None = None
    commit_gate: Any | None = None
    reply_reader: Any | None = None
    reply_writer: Any | None = None
    reply_channel_closed = False
    observed: list[dict[str, Any]] = []
    heartbeat_samples: list[dict[str, str | None]] = []
    created_job_id: str | None = None
    cas_root_created = False
    try:
        writer = ControlPlaneStore(
            backend="postgres",
            sqlite_path=sqlite_path,
            postgres_dsn=dsn,
        )
        observer = ControlPlaneStore(
            backend="postgres",
            sqlite_path=sqlite_path,
            postgres_dsn=dsn,
        )
        table_counts = _schema_control_counts(writer)
        inputs_read.append(
            {
                "name": "preexisting control workload",
                "source": "all known runtime control tables in the selected schema",
                "status": "empty" if not any(table_counts.values()) else "refused",
                "table_count": len(table_counts),
                "row_counts": table_counts,
            }
        )
        if any(table_counts.values()):
            return _base_report(
                manifest,
                status="not_established",
                error_code="control_schema_not_empty",
                inputs_read=inputs_read,
                source_files=source_files,
            )

        checkpoint_operation = manifest.operation("checkpoint_commit_reply_loss")
        worker_id = f"{_WORKER_ID_PREFIX}{checkpoint_operation.operation_id[:20]}"
        run_id = f"R_control_{checkpoint_operation.operation_id[:24]}"
        cas_root = create_new_rehearsal_cas_root(cas_root)
        cas_root_created = True
        cas = FileSystemCAS(cas_root)
        payload = {
            "operation_id": checkpoint_operation.operation_id,
            "manifest_digest": manifest.manifest_digest,
            "job_id": checkpoint_operation.job_id,
            "profile": manifest.execution_profile,
        }
        payload_ref = cas.put_json(
            payload,
            PutOptions(kind="runtime.control_rehearsal_input", media_type="application/json"),
        )
        payload_bytes = cas.get_bytes(payload_ref.artifact_id)
        payload_digest = _sha256(payload_bytes)
        empty_operation = manifest.operation("empty_selection_no_dispatch")

        context = mp.get_context("spawn")
        messages = context.Queue()
        commit_gate = context.Event()
        reply_reader, reply_writer = context.Pipe(duplex=False)
        assert checkpoint_operation.job_id is not None
        process = context.Process(
            target=_worker_process,
            args=(
                dsn,
                str(sqlite_path),
                str(cas_root),
                manifest.to_dict(),
                checkpoint_operation.operation_id,
                checkpoint_operation.job_id,
                run_id,
                str(payload_ref.artifact_id),
                worker_id,
                messages,
                commit_gate,
                reply_writer,
            ),
            name=worker_id,
        )
        process.start()
        reply_writer.close()
        reply_writer = None
        _take_message(messages, observed, "worker_ready", timeout=startup_timeout_s)
        _take_message(messages, observed, "empty_selection", timeout=startup_timeout_s)
        empty_dispatch_count = sum(
            1 for event in observed if event.get("kind") == "handler_started"
        )
        idle_lease = _lease_snapshot(observer, worker_id)
        empty_selection_active_job_id = idle_lease.active_job_id if idle_lease is not None else None
        empty_selection_worker_state = idle_lease.state if idle_lease is not None else None
        job = writer.create_job(
            job_id=checkpoint_operation.job_id,
            kind="workflow_run",
            run_id=run_id,
            pipeline_id=None,
            requested_execution_profile=None,
            effective_execution_profile=manifest.execution_profile,
            policy_flags={},
            capability_manifest_ref=None,
            payload_ref=str(payload_ref.artifact_id),
            submitted_by="tool:core_runtime_long_soak",
        )
        created_job_id = job.job_id
        _take_message(messages, observed, "handler_started", timeout=startup_timeout_s)

        heartbeat_deadline = time.monotonic() + heartbeat_timeout_s
        seen_heartbeat_times: set[str] = set()
        active_updates = 0
        while time.monotonic() < heartbeat_deadline and active_updates < 2:
            lease = _lease_snapshot(observer, worker_id)
            if lease is not None and lease.active_job_id == job.job_id:
                heartbeat_at = lease.heartbeat_at.astimezone(UTC).isoformat()
                if heartbeat_at not in seen_heartbeat_times:
                    heartbeat_samples.append(_heartbeat_sample(lease, _database_now(observer)))
                    seen_heartbeat_times.add(heartbeat_at)
                    active_updates = len(seen_heartbeat_times)
            time.sleep(0.05)
        if active_updates >= 2:
            reply_reader.close()
            reply_reader = None
            reply_channel_closed = True
            commit_gate.set()
        process.join(timeout=startup_timeout_s)
        if process.is_alive():
            process.terminate()
            process.join(timeout=2)
        worker_exit_code = process.exitcode

        heartbeat_lost = False
        heartbeat_lost_deadline = time.monotonic() + recovery_timeout_s
        final_lease = None
        while time.monotonic() < heartbeat_lost_deadline:
            final_lease = _lease_snapshot(observer, worker_id)
            database_now = _database_now(observer)
            if final_lease is not None and final_lease.active_job_id == job.job_id:
                heartbeat_at = final_lease.heartbeat_at.astimezone(UTC).isoformat()
                if heartbeat_at not in seen_heartbeat_times:
                    heartbeat_samples.append(_heartbeat_sample(final_lease, database_now))
                    seen_heartbeat_times.add(heartbeat_at)
            if (
                not process.is_alive()
                and final_lease is not None
                and final_lease.active_job_id == job.job_id
                and final_lease.lease_expires_at <= database_now
            ):
                heartbeat_samples.append(_heartbeat_sample(final_lease, database_now))
                heartbeat_lost = True
                break
            time.sleep(0.05)

        sql_readback = _readback_sql(observer, job.job_id)
        cas_readback = _readback_cas(cas_root, sql_readback.get("receipt"))
        table_counts_after = _schema_control_counts(observer)
        table_count_delta = {
            key: table_counts_after[key] - table_counts[key] for key in table_counts
        }
        reply_received = any(
            event.get("kind") in {"worker_completed", "job_completed_reply"}
            and event.get("job_id") == job.job_id
            for event in observed
        )
        readback = {
            "process_exit_code": worker_exit_code,
            "reply_fault_injected": reply_channel_closed
            and worker_exit_code == _WORKER_EXIT_AFTER_COMMIT,
            "reply_received": reply_received,
            "handler_start_count": sum(
                1 for event in observed if event.get("kind") == "handler_started"
            ),
            "expected_payload_ref": str(payload_ref.artifact_id),
            "expected_worker_id": worker_id,
            "expected_run_id": run_id,
            "expected_execution_profile": manifest.execution_profile,
            "empty_selection_observed": any(
                event.get("kind") == "empty_selection"
                and event.get("operation_id") == empty_operation.operation_id
                for event in observed
            ),
            "empty_selection_dispatch_count": empty_dispatch_count,
            "empty_selection_active_job_id": empty_selection_active_job_id,
            "empty_selection_worker_state": empty_selection_worker_state,
            "heartbeat": {"lost": heartbeat_lost, "samples": heartbeat_samples},
            "expected_job_id": job.job_id,
            "expected_operation_id": checkpoint_operation.operation_id,
            "expected_manifest_digest": manifest.manifest_digest,
            "sql_readback": sql_readback,
            "cas_readback": cas_readback,
            "sql_table_delta": table_count_delta,
            "cas_selected_count": 2 if cas_readback.get("status") == "verified" else 1,
            "input_payload_readback": {
                "status": "verified",
                "artifact_ref": str(payload_ref.artifact_id),
                "sha256": payload_digest,
                "bytes": len(payload_bytes),
            },
        }
        result_status = classify_control_rehearsal(readback)
        report = _base_report(
            manifest,
            status=result_status,
            error_code=None
            if result_status == "verified_after_reply_loss"
            else "readback_incomplete",
            inputs_read=inputs_read,
            source_files=source_files,
        )
        report["operations"][0]["execution_status"] = (
            "observed_no_dispatch" if readback["empty_selection_observed"] else "not_established"
        )
        report["operations"][1]["execution_status"] = result_status
        report["accepted_job_ids"] = sql_readback["accepted_job_ids"]
        report["terminal_job_ids"] = sql_readback["terminal_job_ids"]
        report["heartbeat_samples"] = heartbeat_samples
        report["sql_readback"] = {
            key: sql_readback[key]
            for key in (
                "job_id",
                "run_id",
                "state",
                "profile",
                "attempt",
                "lease_owner",
                "payload_ref",
                "accepted_job_ids",
                "terminal_job_ids",
                "event_types",
                "event_payloads",
                "outbox_topics",
                "outbox_receipt",
                "receipt",
            )
        }
        report["cas_readback"] = cas_readback
        report["cas_storage"] = {
            "root": str(cas_root),
            "directory_created_by_rehearsal": cas_root_created,
            "checkpoint_readback": cas_readback.get("status"),
        }
        report["sql_table_counts"] = {
            "before": table_counts,
            "after": table_counts_after,
            "delta": table_count_delta,
        }
        report["cas_selected_objects"] = {
            "count": 2 if cas_readback.get("status") == "verified" else 1,
            "items": [
                {
                    "role": "worker_input_payload",
                    "artifact_ref": str(payload_ref.artifact_id),
                    "sha256": payload_digest,
                    "bytes": len(payload_bytes),
                    "status": "verified",
                },
                {"role": "checkpoint_output", **cas_readback},
            ],
        }
        report["worker_process"] = {
            "worker_id": worker_id,
            "exit_code": worker_exit_code,
            "reply_received": reply_received,
            "reply_channel_closed_by_observer": reply_channel_closed,
            "event_trace": observed,
        }
        report["fault_labels_observed"] = [
            label
            for label, observed_fault in (
                (
                    "worker_exit_after_commit_before_reply",
                    reply_channel_closed and worker_exit_code == _WORKER_EXIT_AFTER_COMMIT,
                ),
                ("heartbeat_lost", heartbeat_lost),
            )
            if observed_fault
        ]
        report["queue_readback"] = {
            "empty_claim_operation_id": empty_operation.operation_id,
            "handler_calls_before_job": empty_dispatch_count,
            "empty_selection_active_job_id": empty_selection_active_job_id,
            "empty_selection_worker_state": empty_selection_worker_state,
            "completed_job_attempt": sql_readback.get("attempt"),
        }
        report["cas_input_readback"] = {
            "payload_ref": str(payload_ref.artifact_id),
            "payload_sha256": payload_digest,
            "payload_bytes": len(payload_bytes),
        }
        return report
    except ControlRehearsalInputError as exc:
        status: Literal["not_established", "recovery_required"] = (
            "recovery_required" if created_job_id is not None else "not_established"
        )
        report = _base_report(
            manifest,
            status=status,
            error_code=exc.args[0] if exc.args else "rehearsal_input_error",
            inputs_read=inputs_read,
            source_files=locals().get("source_files"),
        )
        report["heartbeat_samples"] = heartbeat_samples
        if cas_root_created:
            report["cas_storage"] = {
                "root": str(cas_root),
                "directory_created_by_rehearsal": True,
                "checkpoint_readback": "not_established",
            }
        report["worker_process"] = {
            "exit_code": process.exitcode if process is not None else None,
            "reply_received": False,
            "event_trace": observed,
        }
        if created_job_id is not None:
            report["accepted_job_ids"] = [created_job_id]
        return report
    except Exception as exc:
        status = "recovery_required" if created_job_id is not None else "not_established"
        report = _base_report(
            manifest,
            status=status,
            error_code=f"rehearsal_{type(exc).__name__.casefold()}",
            inputs_read=inputs_read,
            source_files=locals().get("source_files"),
        )
        report["heartbeat_samples"] = heartbeat_samples
        if cas_root_created:
            report["cas_storage"] = {
                "root": str(cas_root),
                "directory_created_by_rehearsal": True,
                "checkpoint_readback": "not_established",
            }
        report["worker_process"] = {
            "exit_code": process.exitcode if process is not None else None,
            "reply_received": False,
            "event_trace": observed,
        }
        if created_job_id is not None:
            report["accepted_job_ids"] = [created_job_id]
        return report
    finally:
        if process is not None and process.is_alive():
            process.terminate()
            process.join(timeout=2)
        if messages is not None:
            messages.close()
        if reply_reader is not None:
            reply_reader.close()
        if reply_writer is not None:
            reply_writer.close()
        if writer is not None:
            writer.close()
        if observer is not None:
            observer.close()
