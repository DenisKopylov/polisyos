"""Runtime-owned physical-attempt admission for paginated REST ingestion.

The runtime selects the resource profile and durable owner. The caller's
intent identifies an operation but cannot increase the host's ceilings.
Neither an admitted GET nor a matching page checksum proves source rights or
independent source completeness.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from polisyos.core.canon import CanonSpec, fingerprint
from polisyos.fabric.connectors import (
    ConnectionConfig,
    ConnectionHandle,
    GenericRESTConnector,
    require_canonical_rest_page_owner,
    rest_connection_scope_fingerprint,
)
from polisyos.runtime.http.services.run_operation_idempotency import RuntimeOperationIntentKey
from polisyos.scientist.orchestration.engine import (
    BudgetLedgerPhysicalAttemptPolicy,
    BudgetMiddleware,
    FileBudgetLedger,
)

if TYPE_CHECKING:
    from polisyos.core.security import AccessScope
    from polisyos.ir.connectors import FetchRequest
    from polisyos.scientist.orchestration.engine import IndexedPhysicalAttemptStore


PhysicalAuthorizer = Callable[[str, str, bool, str, str | None], Awaitable[None]]
_PHYSICAL_BACKEND_SELECTION_SCHEMA = 1
_PHYSICAL_BACKEND_SELECTION_SUFFIX = ".rest-physical.backend.json"
_PHYSICAL_BACKEND_INITIALIZE_ENV = "POLICYOS_REST_INGESTION_PHYSICAL_ATTEMPT_STORE_INITIALIZE"


def _physical_backend_selection_path(ledger_path: Path) -> Path:
    return ledger_path.with_name(ledger_path.name + _PHYSICAL_BACKEND_SELECTION_SUFFIX)


def _physical_backend_selection_payload(ledger_path: Path, backend: str) -> dict[str, object]:
    identity = str(ledger_path)
    return {
        "schema_version": _PHYSICAL_BACKEND_SELECTION_SCHEMA,
        "ledger_path_sha256": hashlib.sha256(identity.encode("utf-8")).hexdigest(),
        "backend": backend,
    }


def _unique_backend_selection_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("rest_ingestion_physical_backend_selection_duplicate_key")
        result[key] = value
    return result


def _read_physical_backend_selection(ledger_path: Path) -> str | None:
    path = _physical_backend_selection_path(ledger_path)
    if path.is_symlink():
        raise ValueError("rest_ingestion_physical_backend_selection_unowned")
    if not path.exists():
        return None
    try:
        if not path.is_file() or path.stat().st_mode & 0o077:
            raise ValueError("rest_ingestion_physical_backend_selection_permissions_invalid")
        payload = json.loads(
            path.read_text(encoding="utf-8"), object_pairs_hook=_unique_backend_selection_object
        )
        expected = _physical_backend_selection_payload(ledger_path, "file_json_v1")
        if (
            type(payload) is not dict
            or set(payload) != set(expected)
            or type(payload.get("schema_version")) is not int
            or payload.get("schema_version") != _PHYSICAL_BACKEND_SELECTION_SCHEMA
            or payload.get("ledger_path_sha256") != expected["ledger_path_sha256"]
            or payload.get("backend") not in {"file_json_v1", "sqlite_indexed_v1"}
        ):
            raise ValueError("rest_ingestion_physical_backend_selection_invalid")
        return payload["backend"]
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError("rest_ingestion_physical_backend_selection_invalid") from exc


def _write_physical_backend_selection(ledger_path: Path, backend: str) -> None:
    path = _physical_backend_selection_path(ledger_path)
    if path.exists() or path.is_symlink():
        raise ValueError("rest_ingestion_physical_backend_selection_already_exists")
    payload = json.dumps(
        _physical_backend_selection_payload(ledger_path, backend),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    temporary = path.with_name(path.name + f".tmp-{os.getpid()}-{uuid4().hex}")
    descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    try:
        offset = 0
        while offset < len(payload):
            written = os.write(descriptor, payload[offset:])
            if written <= 0:
                raise OSError("physical backend marker write made no progress")
            offset += written
        os.fsync(descriptor)
    except BaseException:
        os.close(descriptor)
        temporary.unlink(missing_ok=True)
        raise
    else:
        os.close(descriptor)
    try:
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def bootstrap_rest_ingestion_physical_attempt_store(
    ledger_path: Path,
    *,
    backend: Literal["file_json_v1", "sqlite_indexed_v1"],
) -> IndexedPhysicalAttemptStore | None:
    """Select one durable backend and explicitly provision a new SQLite owner.

    The runtime records the selected backend beside the budget ledger so removal
    of both SQLite files cannot make a routine restart look like first boot.
    Set ``POLICYOS_REST_INGESTION_PHYSICAL_ATTEMPT_STORE_INITIALIZE=1`` only for
    the initial SQLite provisioning when no store or selection marker exists.
    Existing incomplete stores fail closed and are never recreated.
    """
    from polisyos.scientist.orchestration.engine import IndexedPhysicalAttemptStore

    if not isinstance(ledger_path, Path) or not ledger_path.is_absolute():
        raise ValueError("rest_ingestion_budget_ledger_path_must_be_absolute")
    if backend not in {"file_json_v1", "sqlite_indexed_v1"}:
        raise ValueError("rest_ingestion_physical_backend_invalid")
    if ledger_path.is_symlink() or not ledger_path.parent.is_dir():
        raise ValueError("rest_ingestion_budget_ledger_path_not_owned")
    initialize = os.environ.get(_PHYSICAL_BACKEND_INITIALIZE_ENV, "0")
    if initialize not in {"0", "1"}:
        raise ValueError("rest_ingestion_physical_backend_initialize_invalid")
    if initialize == "1" and backend != "sqlite_indexed_v1":
        raise ValueError("rest_ingestion_physical_backend_initialize_requires_sqlite")

    sidecar_path = IndexedPhysicalAttemptStore.path_for_ledger(ledger_path)
    anchor_path = IndexedPhysicalAttemptStore.anchor_path_for_store(sidecar_path)
    with IndexedPhysicalAttemptStore.owner_lock(ledger_path):
        selected = _read_physical_backend_selection(ledger_path)
        if selected is not None and selected != backend:
            raise ValueError("rest_ingestion_physical_backend_selection_conflict")
        if backend == "file_json_v1":
            if (
                sidecar_path.exists()
                or sidecar_path.is_symlink()
                or anchor_path.exists()
                or anchor_path.is_symlink()
            ):
                raise ValueError("rest_ingestion_physical_backend_selection_conflict")
            if selected is None:
                _write_physical_backend_selection(ledger_path, backend)
            return None

        if selected is None:
            sidecar_exists = sidecar_path.exists() or sidecar_path.is_symlink()
            anchor_exists = anchor_path.exists() or anchor_path.is_symlink()
            if sidecar_exists != anchor_exists:
                raise ValueError("physical_attempt_store_missing_after_selection")
            if ledger_path.is_file():
                legacy_snapshot = FileBudgetLedger(ledger_path).snapshot()
                if legacy_snapshot.physical_attempts or legacy_snapshot.physical_scope_policies:
                    raise ValueError(
                        "rest_ingestion_indexed_store_legacy_json_attempt_state_present"
                    )
            if not sidecar_exists and initialize != "1":
                raise ValueError("rest_ingestion_indexed_store_initial_provision_required")
            store = IndexedPhysicalAttemptStore(
                sidecar_path,
                create=not sidecar_exists,
            )
            _write_physical_backend_selection(ledger_path, backend)
            return store

        return IndexedPhysicalAttemptStore(sidecar_path, create=False)


@dataclass(frozen=True, slots=True)
class RESTIngestionHostProfile:
    """Deployment-selected ceilings, never supplied by an ingestion caller.

    Args:
        profile_id: Stable name of the deployment selection.
        version: Version of the selected profile.
        max_attempts: Shared maximum across health checks, pages and retries.
        duration_seconds: Maximum lifetime, starting before the first attempt.
        default_json_bytes: Page JSON capacity when no smaller request is made.
        max_json_bytes: Maximum page JSON capacity this host will admit.
        max_response_bytes: Maximum HTTP response transport capacity.
        max_decompressed_bytes: Maximum decoded page capacity.
    """

    profile_id: str
    version: str
    max_attempts: int
    duration_seconds: float
    default_json_bytes: int
    max_json_bytes: int
    max_response_bytes: int
    max_decompressed_bytes: int
    physical_attempt_backend: Literal["file_json_v1", "sqlite_indexed_v1"] = "file_json_v1"

    @classmethod
    def from_environment(cls) -> RESTIngestionHostProfile:
        """Load deployment-owned ceilings; request fields can only narrow them."""

        def integer(name: str, default: int) -> int:
            raw = os.environ.get(name)
            if raw is None:
                return default
            try:
                return int(raw)
            except ValueError as exc:
                raise ValueError(f"{name.lower()}_invalid") from exc

        raw_duration = os.environ.get("POLICYOS_REST_INGESTION_DURATION_SECONDS", "300")
        try:
            duration = float(raw_duration)
        except ValueError as exc:
            raise ValueError("policyos_rest_ingestion_duration_seconds_invalid") from exc
        return cls(
            profile_id=os.environ.get("POLICYOS_REST_INGESTION_PROFILE_ID", "runtime_default"),
            version=os.environ.get("POLICYOS_REST_INGESTION_PROFILE_VERSION", "1"),
            max_attempts=integer("POLICYOS_REST_INGESTION_MAX_ATTEMPTS", 12),
            duration_seconds=duration,
            default_json_bytes=integer(
                "POLICYOS_REST_INGESTION_DEFAULT_JSON_BYTES", 8 * 1024 * 1024
            ),
            max_json_bytes=integer("POLICYOS_REST_INGESTION_MAX_JSON_BYTES", 64 * 1024 * 1024),
            max_response_bytes=integer(
                "POLICYOS_REST_INGESTION_MAX_RESPONSE_BYTES", 64 * 1024 * 1024
            ),
            max_decompressed_bytes=integer(
                "POLICYOS_REST_INGESTION_MAX_DECOMPRESSED_BYTES", 64 * 1024 * 1024
            ),
            physical_attempt_backend=os.environ.get(
                "POLICYOS_REST_INGESTION_PHYSICAL_ATTEMPT_BACKEND", "file_json_v1"
            ),
        )

    def __post_init__(self) -> None:
        for name in ("profile_id", "version"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value or value != value.strip():
                raise ValueError(f"rest_ingestion_profile_{name}_invalid")
        if self.physical_attempt_backend not in {"file_json_v1", "sqlite_indexed_v1"}:
            raise ValueError("rest_ingestion_profile_physical_attempt_backend_invalid")
        for name in (
            "max_attempts",
            "default_json_bytes",
            "max_json_bytes",
            "max_response_bytes",
            "max_decompressed_bytes",
        ):
            value = getattr(self, name)
            if type(value) is not int or value < 1:
                raise ValueError(f"rest_ingestion_profile_{name}_invalid")
        if (
            type(self.duration_seconds) not in {int, float}
            or not math.isfinite(self.duration_seconds)
            or self.duration_seconds <= 0
        ):
            raise ValueError("rest_ingestion_profile_duration_invalid")
        if self.default_json_bytes > self.max_json_bytes:
            raise ValueError("rest_ingestion_profile_default_exceeds_ceiling")
        if self.max_json_bytes > self.max_decompressed_bytes:
            raise ValueError("rest_ingestion_profile_json_exceeds_decoded_ceiling")

    @property
    def binding_sha256(self) -> str:
        """Identify every host-selected dimension without an implicit default."""
        selected = {
            "schema": "runtime.rest_ingestion_host_profile.v1",
            "profile_id": self.profile_id,
            "version": self.version,
            "max_attempts": self.max_attempts,
            "duration_seconds": self.duration_seconds,
            "default_json_bytes": self.default_json_bytes,
            "max_json_bytes": self.max_json_bytes,
            "max_response_bytes": self.max_response_bytes,
            "max_decompressed_bytes": self.max_decompressed_bytes,
        }
        # Keep the pre-index JSON identity byte-for-byte stable for selected
        # legacy scopes. The indexed choice is part of its operation authority.
        if self.physical_attempt_backend != "file_json_v1":
            selected["physical_attempt_backend"] = self.physical_attempt_backend
        return fingerprint(
            selected,
            canon_spec=CanonSpec(forbid_floats=False),
        )


@dataclass(frozen=True, slots=True)
class RESTIngestionSource:
    """Actual selected connector, request and host-bounded connection."""

    connector_id: str
    dataset_id: str
    connector_class: type[GenericRESTConnector] = field(repr=False, compare=False)
    config: ConnectionConfig = field(repr=False, compare=False)
    request: FetchRequest = field(repr=False, compare=False)
    operation_binding_sha256: str
    connection_scope: str


@dataclass(frozen=True, slots=True)
class RESTIngestionGrant:
    """Narrow data/health callbacks under one durable physical-attempt scope."""

    scope_binding_sha256: str
    policy_sha256: str
    deadline_utc: datetime
    data_authorizer: PhysicalAuthorizer = field(repr=False, compare=False)
    health_authorizer: PhysicalAuthorizer = field(repr=False, compare=False)


def select_rest_source(
    *,
    connector_id: str,
    connector_class: type[GenericRESTConnector],
    config: ConnectionConfig,
    request: FetchRequest,
    profile: RESTIngestionHostProfile,
    requested_json_bytes: int | None,
) -> RESTIngestionSource:
    """Resolve exact source semantics and a page bound within the host profile."""
    if type(profile) is not RESTIngestionHostProfile:
        raise TypeError("rest_ingestion_profile_untyped")
    if not isinstance(connector_class, type) or not issubclass(
        connector_class, GenericRESTConnector
    ):
        raise ValueError("rest_ingestion_connector_not_supported")
    if requested_json_bytes is None:
        selected_json = profile.default_json_bytes
    elif (
        type(requested_json_bytes) is not int
        or not 1 <= requested_json_bytes <= profile.max_json_bytes
    ):
        raise ValueError("rest_ingestion_page_capacity_outside_host_profile")
    else:
        selected_json = requested_json_bytes
    headers = dict(config.headers)
    headers.update(
        {
            "X-REST-MaxJsonBytes": str(selected_json),
            "X-REST-MaxResponseBytes": str(profile.max_response_bytes),
            "X-REST-MaxDecompressedBytes": str(profile.max_decompressed_bytes),
        }
    )
    selected = replace(config, headers=headers)
    connector = connector_class()
    require_canonical_rest_page_owner(connector)
    if connector.connector_id != connector_id or request.dataset_id == "":
        raise ValueError("rest_ingestion_source_identity_mismatch")
    handle = ConnectionHandle(connector_id=connector_id, config=selected)
    return RESTIngestionSource(
        connector_id=connector_id,
        dataset_id=request.dataset_id,
        connector_class=connector_class,
        config=selected,
        request=request,
        operation_binding_sha256=connector.physical_operation_binding(handle, request),
        connection_scope=rest_connection_scope_fingerprint(selected),
    )


@dataclass(frozen=True, slots=True)
class RESTIngestionOperationOwner:
    """Runtime-owned admission using the existing durable physical ledger."""

    budget: BudgetMiddleware = field(repr=False, compare=False)
    profile: RESTIngestionHostProfile

    def __post_init__(self) -> None:
        if type(self.budget) is not BudgetMiddleware:
            raise TypeError("rest_ingestion_budget_owner_untyped")
        if type(self.profile) is not RESTIngestionHostProfile:
            raise TypeError("rest_ingestion_profile_untyped")
        if (
            self.profile.physical_attempt_backend == "sqlite_indexed_v1"
            and self.budget.indexed_physical_attempt_store is None
        ):
            raise ValueError("rest_ingestion_indexed_store_required")

    def prepare(
        self,
        *,
        key: RuntimeOperationIntentKey,
        scope: AccessScope,
        sources: tuple[RESTIngestionSource, ...],
        actor_issuer_sha256: str | None = None,
        now: datetime | None = None,
    ) -> dict[tuple[str, str], RESTIngestionGrant]:
        """Open or recover one immutable policy for every source in this operation."""
        import hashlib

        subject = scope.user_sub or scope.spiffe_id
        actor_binding = "|".join((scope.principal_type, subject or "", actor_issuer_sha256 or ""))
        if (
            type(key) is not RuntimeOperationIntentKey
            or not subject
            or scope.cell_id is None
            or key.tenant_id != scope.tenant_id
            or key.cell_id != scope.cell_id
            or (
                scope.principal_type == "user"
                and (not actor_issuer_sha256 or not actor_issuer_sha256.startswith("sha256:"))
            )
            or key.actor_subject_sha256 != hashlib.sha256(actor_binding.encode("utf-8")).hexdigest()
            or key.scope_kind != "route"
            or key.scope_id != "control.data.ingest"
        ):
            raise ValueError("rest_ingestion_operation_scope_mismatch")
        if not sources or any(type(source) is not RESTIngestionSource for source in sources):
            raise ValueError("rest_ingestion_source_portfolio_invalid")
        identities = [(source.connector_id, source.dataset_id) for source in sources]
        if len(identities) != len(set(identities)):
            raise ValueError("rest_ingestion_source_identity_ambiguous")
        portfolio_sha = fingerprint(
            {
                "schema": "runtime.rest_ingestion_portfolio.v1",
                "intent_body_sha256": key.body_sha256,
                "host_profile_sha256": self.profile.binding_sha256,
                "sources": [
                    {
                        "connector_id": source.connector_id,
                        "dataset_id": source.dataset_id,
                        "connection_scope": source.connection_scope,
                        "operation_binding_sha256": source.operation_binding_sha256,
                    }
                    for source in sources
                ],
            }
        )
        scope_id = "rest-ingest:" + fingerprint({"scope_identity": list(key.scope_identity)})
        current_time = now or datetime.now(UTC)
        if current_time.tzinfo is None or current_time.utcoffset() is None:
            raise ValueError("rest_ingestion_clock_not_utc_aware")
        indexed = self.profile.physical_attempt_backend == "sqlite_indexed_v1"
        get_scope = (
            self.budget.get_indexed_physical_scope if indexed else self.budget.get_physical_scope
        )
        open_scope = (
            self.budget.open_indexed_physical_scope if indexed else self.budget.open_physical_scope
        )
        policy = get_scope(scope_id)
        if policy is None:
            candidate = BudgetLedgerPhysicalAttemptPolicy(
                scope_id=scope_id,
                max_attempts=self.profile.max_attempts,
                deadline_utc=current_time + timedelta(seconds=self.profile.duration_seconds),
                scope_binding_sha256=portfolio_sha,
            )
            try:
                policy = open_scope(candidate)
            except ValueError:
                # Another process may have opened the same operation first.
                # Its original deadline remains authoritative.
                policy = get_scope(scope_id)
                if policy is None:
                    raise
        if (
            policy.scope_id != scope_id
            or policy.max_attempts != self.profile.max_attempts
            or policy.scope_binding_sha256 != portfolio_sha
        ):
            raise ValueError("rest_ingestion_operation_policy_conflict")
        if current_time >= policy.deadline_utc:
            raise ValueError("rest_ingestion_operation_deadline_expired")
        data_delegate = (
            self.budget.indexed_physical_attempt_authorizer(policy)
            if indexed
            else self.budget.physical_attempt_authorizer(policy)
        )
        health_delegate = (
            self.budget.indexed_physical_health_attempt_authorizer(policy)
            if indexed
            else self.budget.physical_health_attempt_authorizer(policy)
        )
        policy_sha = fingerprint(policy.model_dump(mode="json"))

        def grant_for(source: RESTIngestionSource) -> RESTIngestionGrant:
            async def authorize(
                attempt_id: str,
                request_digest: str,
                retryable: bool,
                logical_request_id: str,
                actual_binding: str | None,
            ) -> None:
                if actual_binding != source.operation_binding_sha256:
                    raise ValueError("rest_ingestion_actual_operation_binding_changed")
                await data_delegate(
                    attempt_id, request_digest, retryable, logical_request_id, portfolio_sha
                )

            return RESTIngestionGrant(
                scope_binding_sha256=portfolio_sha,
                policy_sha256=policy_sha,
                deadline_utc=policy.deadline_utc,
                data_authorizer=authorize,
                health_authorizer=health_delegate,
            )

        return {(source.connector_id, source.dataset_id): grant_for(source) for source in sources}


def is_rest_ingestion_owner_ready(owner: object) -> bool:
    """Check the configured runtime owner before route-owned replay is bypassed."""
    if type(owner) is not RESTIngestionOperationOwner:
        return False
    try:
        return owner.budget.supports_durable_physical_scopes()
    except (OSError, RuntimeError, TypeError, ValueError):
        return False
