"""Publication and held reads for a local, owner-managed finite JSONL source."""

from __future__ import annotations

import os
import stat
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from polisyos.core.canon import content_hash
from polisyos.core.security import get_current_access_scope_or_none
from polisyos.fabric.ingestion.partition_capture import resolve_partition_capture_access_scope
from polisyos.fabric.ingestion.source_progress import (
    _MAX_FINITE_FIXTURE_BYTES,
    FiniteSourceProgressReader,
    _bytes,
)
from polisyos.fabric.io import atomic

if TYPE_CHECKING:
    from collections.abc import Iterator

    from polisyos.fabric.connectors.base import ConnectionConfig
    from polisyos.fabric.ingestion.source_progress import ReconciledSourceFrame
    from polisyos.ir.connectors import DataVersion


class FiniteSourceOwnerError(ValueError):
    """Refuse an unverified or out-of-scope local source publication or held read."""


def _read_bounded(path: Path, *, max_bytes: int = _MAX_FINITE_FIXTURE_BYTES) -> bytes:
    with path.open("rb") as stream:
        raw = stream.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise FiniteSourceOwnerError("managed finite source exceeds its admission bound")
    return raw


def _append_fsync(path: Path, suffix: bytes) -> None:
    with path.open("ab") as stream:
        stream.write(suffix)
        stream.flush()
        os.fsync(stream.fileno())


def _history_prefix(frame: ReconciledSourceFrame) -> bytes | None:
    if len(frame.snapshots) == 1:
        return None
    return _bytes(
        {
            **frame.fixture_payload,
            "current_version": frame.snapshots[-2].version.value,
            "snapshots": frame.fixture_payload["snapshots"][:-1],
        }
    )


def _transport_bytes(frame: ReconciledSourceFrame | None) -> bytes:
    if frame is None:
        return b""
    return b"".join(_bytes(row) + b"\n" for row in frame.current.rows)


def _matches_publication(
    frame: ReconciledSourceFrame,
    expected_history_sha256: str | None,
    version: DataVersion,
    row: dict[str, Any],
) -> bool:
    prefix = _history_prefix(frame)
    return (
        (content_hash(prefix) if prefix is not None else None) == expected_history_sha256
        and _bytes(frame.current.version.model_dump(mode="json"))
        == _bytes(version.model_dump(mode="json"))
        and _bytes(frame.current.rows[-1]) == _bytes(row)
    )


@dataclass(frozen=True, slots=True)
class FiniteJsonlSourceOwner:
    """Publish material events for an explicitly configured local source.

    The host installs distinct authenticated publisher and capture service
    identities. The append-only JSONL file is the physical transport. The
    atomic history index is a derived view used by the native CAP reader.
    Publication and a held read use the same native file lock.
    """

    reader: FiniteSourceProgressReader
    tenant_id: str
    cell_id: str
    publisher_spiffe_id: str
    capture_spiffe_id: str
    _root: Path = field(init=False, repr=False)
    _history_path: Path = field(init=False, repr=False)
    _transport_path: Path = field(init=False, repr=False)

    def __post_init__(self) -> None:
        reader = self.reader
        if type(reader) is not FiniteSourceProgressReader:
            raise FiniteSourceOwnerError("managed source requires the native finite reader")
        contract = reader.source_contract
        extension = reader.extension
        if (
            contract.source.profile_id != "owned_finite_jsonl"
            or contract.source_trust.tier != "synthetic"
            or extension.transport_kind != "jsonl_file"
            or extension.version_strategy != "revision"
            or len(extension.version_fields) != 1
        ):
            raise FiniteSourceOwnerError("managed source requires the owned local JSONL profile")
        extension.bind(contract)
        if (
            not self.tenant_id
            or not self.cell_id
            or not self.publisher_spiffe_id.startswith("spiffe://")
            or not self.capture_spiffe_id.startswith("spiffe://")
            or self.publisher_spiffe_id == self.capture_spiffe_id
        ):
            raise FiniteSourceOwnerError(
                "managed source requires distinct scoped service identities"
            )
        history = contract.replay.fixture_ref
        transport = reader.extension.transport_fixture_ref
        if (
            not isinstance(history, str)
            or not isinstance(transport, str)
            or history == transport
            or any(
                Path(name).name != name or not name or name.startswith(".")
                for name in (history, transport)
            )
        ):
            raise FiniteSourceOwnerError(
                "managed source requires distinct local history and transport files"
            )
        root = reader.source_root.resolve(strict=True)
        if not root.is_dir():
            raise FiniteSourceOwnerError("managed source root must be a local directory")
        object.__setattr__(self, "reader", replace(reader, source_root=root))
        object.__setattr__(self, "_root", root)
        object.__setattr__(self, "_history_path", root / history)
        object.__setattr__(self, "_transport_path", root / transport)

    @property
    def _lock_path(self) -> Path:
        return self._root / ".finite-owner.lock"

    @property
    def _scope_path(self) -> Path:
        return self._root / ".finite-owner.scope.json"

    @property
    def _pending_path(self) -> Path:
        return self._root / ".finite-owner.pending.json"

    def _require_actor(self, spiffe_id: str) -> None:
        if atomic.fcntl is None or self._lock_path.is_symlink():
            raise FiniteSourceOwnerError("managed source requires its interprocess lock")
        scope = get_current_access_scope_or_none()
        if (
            scope is None
            or scope.principal_type != "service"
            or scope.spiffe_id != spiffe_id
            or resolve_partition_capture_access_scope() != (self.tenant_id, self.cell_id)
        ):
            raise FiniteSourceOwnerError("managed source actor or access scope differs")

    def _require_owner_scope(self, *, initialize: bool = False) -> None:
        for path in (
            self._scope_path,
            self._transport_path,
            self._history_path,
            self._pending_path,
        ):
            if path.is_symlink():
                raise FiniteSourceOwnerError("managed source paths cannot be symbolic links")
        register = not self._scope_path.exists()
        if register:
            if not initialize or self._history_path.exists() or self._pending_path.exists():
                raise FiniteSourceOwnerError("managed source owner is not registered")
            if not self._transport_path.exists():
                with self._transport_path.open("xb") as stream:
                    os.fsync(stream.fileno())
            if self._transport_path.stat().st_size:
                raise FiniteSourceOwnerError(
                    "managed source cannot register an existing transport archive"
                )
        info = self._transport_path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise FiniteSourceOwnerError("managed source transport must be a single regular file")
        identity = _bytes(
            {
                "schema_version": "fabric.finite_jsonl_owner.v1",
                "tenant_id": self.tenant_id,
                "cell_id": self.cell_id,
                "publisher_spiffe_id": self.publisher_spiffe_id,
                "capture_spiffe_id": self.capture_spiffe_id,
                "source_contract_sha256": self.reader.source_contract.content_hash,
                "progress_contract_sha256": self.reader.extension.content_hash,
                "source_root": str(self._root),
                "transport_device": info.st_dev,
                "transport_inode": info.st_ino,
            }
        )
        if register:
            atomic.atomic_write_text(self._scope_path, identity.decode("utf-8"))
        elif _read_bounded(self._scope_path) != identity:
            raise FiniteSourceOwnerError("managed source owner or transport identity differs")

    def _parse_history(self, raw: bytes) -> ReconciledSourceFrame:
        try:
            frame = self.reader._parse_history(raw, tenant_id=self.tenant_id)
        except (ValueError, TypeError) as exc:
            raise FiniteSourceOwnerError("invalid managed source history") from exc
        if raw != _bytes(frame.fixture_payload):
            raise FiniteSourceOwnerError("managed source history is not in its canonical encoding")
        prefix: tuple[bytes, ...] = ()
        version_field = self.reader.extension.version_fields[0]
        for snapshot in frame.snapshots:
            rows = tuple(_bytes(row) for row in snapshot.rows)
            if not rows or rows[:-1] != prefix:
                raise FiniteSourceOwnerError(
                    "each managed generation must append exactly one record"
                )
            if snapshot.rows[-1].get(version_field) != snapshot.version.value:
                raise FiniteSourceOwnerError(
                    "managed source row version differs from its generation"
                )
            prefix = rows
        return frame

    def _read_selected_history(self) -> ReconciledSourceFrame | None:
        return (
            self._parse_history(
                _read_bounded(
                    self._history_path,
                    max_bytes=self.reader.resource_profile.max_fixture_bytes,
                )
            )
            if self._history_path.exists()
            else None
        )

    def _require_complete_transport(self, frame: ReconciledSourceFrame | None) -> None:
        if _read_bounded(
            self._transport_path,
            max_bytes=self.reader.resource_profile.max_fixture_bytes,
        ) != _transport_bytes(frame):
            raise FiniteSourceOwnerError(
                "managed source transport differs from the selected history"
            )

    def publish_event(
        self,
        *,
        expected_history_sha256: str | None,
        version: DataVersion,
        row: dict[str, Any],
    ) -> str:
        """Append one owned material event and select its verified history digest.

        An exact retry resumes its durable staged append or returns the
        already-published generation. A retry with different data refuses.
        """
        self._require_actor(self.publisher_spiffe_id)
        with atomic.file_lock(self._lock_path):
            self._require_owner_scope(initialize=expected_history_sha256 is None)
            selected = self._read_selected_history()
            if self._pending_path.exists():
                staged = self._parse_history(
                    _read_bounded(
                        self._pending_path,
                        max_bytes=self.reader.resource_profile.max_fixture_bytes,
                    )
                )
                if not _matches_publication(staged, expected_history_sha256, version, row):
                    raise FiniteSourceOwnerError(
                        "interrupted publication differs from the exact retry"
                    )
            else:
                self._require_complete_transport(selected)
                if selected is not None and _matches_publication(
                    selected, expected_history_sha256, version, row
                ):
                    return selected.fixture_hash
                if (
                    selected.fixture_hash if selected is not None else None
                ) != expected_history_sha256:
                    raise FiniteSourceOwnerError(
                        "managed source history changed before publication"
                    )
                payload = (
                    selected.fixture_payload
                    if selected is not None
                    else {
                        "schema_version": "fabric.finite_source_history.v1",
                        "connector_id": self.reader.extension.connector_id,
                        "dataset_id": self.reader.extension.dataset_id,
                        "snapshots": [],
                    }
                )
                prior_rows = selected.current.rows if selected is not None else ()
                staged = self._parse_history(
                    _bytes(
                        {
                            **payload,
                            "current_version": version.value,
                            "snapshots": [
                                *payload["snapshots"],
                                {
                                    "version": version.model_dump(mode="json"),
                                    "rows": [*prior_rows, row],
                                },
                            ],
                        }
                    )
                )
                atomic.atomic_write_text(self._pending_path, staged.fixture_bytes.decode("utf-8"))
            self._finish_publication(staged, selected)
            return staged.fixture_hash

    def _finish_publication(
        self,
        staged: ReconciledSourceFrame,
        selected: ReconciledSourceFrame | None,
    ) -> None:
        prefix = _history_prefix(staged)
        selected_bytes = selected.fixture_bytes if selected is not None else None
        if selected_bytes not in (prefix, staged.fixture_bytes):
            raise FiniteSourceOwnerError("selected history differs from the staged publication")
        prior = self._parse_history(prefix) if prefix is not None else None
        prior_transport = _transport_bytes(prior)
        next_transport = _transport_bytes(staged)
        actual = _read_bounded(
            self._transport_path,
            max_bytes=self.reader.resource_profile.max_fixture_bytes,
        )
        if len(next_transport) > self.reader.resource_profile.max_fixture_bytes:
            raise FiniteSourceOwnerError(
                "managed source transport exceeds its selected resource profile"
            )
        if not actual.startswith(prior_transport) or not next_transport.startswith(actual):
            raise FiniteSourceOwnerError("transport suffix differs from the staged source record")
        _append_fsync(self._transport_path, next_transport[len(actual) :])
        self._require_complete_transport(staged)
        if selected_bytes != staged.fixture_bytes:
            atomic.atomic_write_text(self._history_path, staged.fixture_bytes.decode("utf-8"))
        self._pending_path.unlink()
        atomic.fsync_parent(self._root)

    @contextmanager
    def hold_current_generation(
        self,
        *,
        expected_history_sha256: str,
        connection: ConnectionConfig,
    ) -> Iterator[ReconciledSourceFrame]:
        """Yield the selected complete source while its publisher is excluded.

        Consume the frame during a bounded synchronous operation. The held
        source owner scope confers no rights admission or Runtime authority.
        """
        self._require_actor(self.capture_spiffe_id)
        with atomic.file_lock(self._lock_path):
            self._require_owner_scope()
            if self._pending_path.exists():
                raise FiniteSourceOwnerError("managed source publication is incomplete")
            selected = self._read_selected_history()
            if selected is None or selected.fixture_hash != expected_history_sha256:
                raise FiniteSourceOwnerError("managed source history changed before hold")
            try:
                bound = selected.bind_transport(
                    connection, partition_key=self.reader.extension.partition_key
                )
                bound.assert_current()
                bound.assert_transport_current()
            except (OSError, TypeError, ValueError) as exc:
                raise FiniteSourceOwnerError(
                    "managed source transport could not be verified"
                ) from exc
            if bound.transport_bytes != _transport_bytes(selected):
                raise FiniteSourceOwnerError(
                    "managed source transport differs from the selected history"
                )
            yield bound
