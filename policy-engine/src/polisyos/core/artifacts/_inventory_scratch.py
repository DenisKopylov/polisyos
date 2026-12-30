"""Private reusable scratch slot for restartable CAS inventory work."""

from __future__ import annotations

import fcntl
import hashlib
import os
import shutil
import sqlite3
import stat
import tempfile
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from polisyos.core.resources import (
    ResourceReservationError,
    WorkResourceProfile,
    reserve_output_file,
    reserve_work,
)

from ._integrity_ops import ArtifactIntegrityError

if TYPE_CHECKING:
    from collections.abc import Iterator

_MARKER = b"policyos.cas.inventory-scratch.v1\n"
_LOCK_NAME = ".policyos-inventory-lock"
_SCRATCH_MEMBERS = frozenset(
    {
        "inventory.sqlite3",
        "inventory.sqlite3-journal",
        "inventory.sqlite3-wal",
        "inventory.sqlite3-shm",
    }
)


@dataclass(frozen=True, slots=True)
class _InventoryResourceProfile:
    """Owner-selected ceilings for one inventory, not an authority grant.

    The entire selected index ceiling is physically reserved while the cursor
    is open. The work profile is an estimate coordinated with other processes;
    it is not an operating-system memory limit or proof of actual peak memory.
    """

    version: str
    work: WorkResourceProfile
    max_manifest_bytes: int
    max_index_bytes: int
    minimum_free_bytes: int
    sqlite_cache_bytes: int = 1_048_576  # 1 MiB
    reservation_directory: Path | None = None

    def __post_init__(self) -> None:
        if (
            type(self.version) is not str
            or not self.version
            or self.version != self.version.strip()
        ):
            raise ValueError("inventory_resource_profile_version_invalid")
        if type(self.work) is not WorkResourceProfile:
            raise TypeError("inventory_resource_work_profile_invalid")
        WorkResourceProfile.model_validate(self.work.model_dump())
        for name in ("max_manifest_bytes", "max_index_bytes", "sqlite_cache_bytes"):
            value = getattr(self, name)
            if type(value) is not int or value < 1:
                raise ValueError(f"inventory_resource_profile_invalid:{name}")
        if self.sqlite_cache_bytes < 1024:
            raise ValueError("inventory_resource_profile_invalid:sqlite_cache_bytes")
        if type(self.minimum_free_bytes) is not int or self.minimum_free_bytes < 0:
            raise ValueError("inventory_resource_profile_invalid:minimum_free_bytes")
        if self.work.memory_bytes_per_unit < self.max_manifest_bytes + self.sqlite_cache_bytes:
            raise ValueError("inventory_resource_profile_memory_estimate_too_small")
        if self.work.memory_capacity_bytes <= self.work.memory_bytes_per_unit:
            raise ValueError("inventory_resource_profile_capacity_too_small")
        if self.reservation_directory is not None and not isinstance(
            self.reservation_directory, Path
        ):
            raise TypeError("inventory_resource_reservation_directory_invalid")


@contextmanager
def open_inventory_scratch_index(
    store: object,
    *,
    operation: str,
    scratch_directory: Path | None,
    scratch_max_bytes: int | None,
    scratch_slot_id: str | None,
    resource_profile: _InventoryResourceProfile,
) -> Iterator[sqlite3.Connection]:
    """Open the stock owner's reserved, bounded SQLite index for one operation.

    Args:
        store: Exact filesystem CAS owning the scratch mechanism.
        operation: Caller-owned operation identity for limit resolution.
        scratch_directory: Selected filesystem for the temporary index.
        scratch_max_bytes: Optional request that can only narrow the profile.
        scratch_slot_id: Stable caller-owned slot used to reclaim a crashed index.
        resource_profile: Trusted memory, manifest, disk, and free-space bounds.

    Yields:
        A private SQLite connection, closed and removed when the context ends.

    Raises:
        ArtifactIntegrityError: The owner, reservation, or index is unavailable.

    The caller owns SQL shape and cancellation. The main database reservation
    does not bound temporary B-tree files introduced by arbitrary SQL plans.
    """
    from .store import FileSystemCAS, _has_stock_verified_inventory_cursor

    if (
        type(store) is not FileSystemCAS
        or type(resource_profile) is not _InventoryResourceProfile
        or not _has_stock_verified_inventory_cursor(store)
    ):
        raise ArtifactIntegrityError("cas_inventory_scratch_owner_invalid")
    with FileSystemCAS._open_inventory_database(
        store,
        operation=operation,
        scratch_directory=scratch_directory,
        scratch_max_bytes=scratch_max_bytes,
        scratch_slot_id=scratch_slot_id,
        resource_profile=resource_profile,
    ) as db:
        yield db


@contextmanager
def _reserved_inventory_index(
    path: Path, *, size: int, profile: _InventoryResourceProfile
) -> Iterator[None]:
    """Hold real disk allocation and cooperative work memory on the DB inode.

    SQLite understands a valid small image followed by preallocated pages. The
    database may use those pages but must not release the reserved inode, size,
    or physical allocation. Named scratch slots reclaim it after process death.
    """
    if type(size) is not int or size < 1:
        raise ArtifactIntegrityError("cas_batch_inventory_scratch_exhausted")
    try:
        seed = sqlite3.connect(":memory:")
        try:
            seed.execute("PRAGMA user_version=1")
            image = seed.serialize()
        finally:
            seed.close()
        if len(image) > size:
            raise ArtifactIntegrityError("cas_batch_inventory_scratch_exhausted")
        with ExitStack() as stack:
            stack.enter_context(
                reserve_work(
                    profile=profile.work,
                    requested_units=1,
                    reservation_dir=profile.reservation_directory,
                )
            )
            reserved = reserve_output_file(
                path,
                disk_bytes=size,
                memory_bytes=1,
                minimum_free_bytes=profile.minimum_free_bytes,
                owner="cas.inventory.index",
                reservation_dir=profile.reservation_directory,
            )
            stack.callback(reserved.discard)
            reserved.write(image)
            reserved.flush()
            opened = os.fstat(reserved.fileno())

            def check() -> None:
                current = os.fstat(reserved.fileno())
                visible = path.lstat()
                if (
                    (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino)
                    or (visible.st_dev, visible.st_ino) != (opened.st_dev, opened.st_ino)
                    or not stat.S_ISREG(visible.st_mode)
                    or current.st_size != size
                    or current.st_blocks * 512 < size
                ):
                    raise ArtifactIntegrityError("cas_inventory_reservation_lost")
                if shutil.disk_usage(path.parent).free < profile.minimum_free_bytes:
                    raise ArtifactIntegrityError("cas_inventory_minimum_free_not_preserved")

            check()
            yield
            check()
    except ResourceReservationError as exc:
        raise ArtifactIntegrityError(f"cas_inventory_resource_refused:{exc.reason}") from exc
    except (OSError, sqlite3.Error) as exc:
        raise ArtifactIntegrityError("cas_batch_inventory_scratch_unavailable") from exc


@contextmanager
def _inventory_scratch_workspace(parent: Path | None, slot_id: str | None) -> Iterator[Path]:
    """Hold one private slot and discard only its known stale SQLite files.

    A fixed slot allows a restarted process to reuse space left by a crash.
    Lock files are retained so concurrent workers cannot create different
    locks for the same slot. A slot never deletes an unexpected member.
    """
    if slot_id is None:
        try:
            temporary = tempfile.TemporaryDirectory(prefix="polisyos-cas-inventory-", dir=parent)
        except OSError as exc:
            raise ArtifactIntegrityError("cas_batch_inventory_scratch_unavailable") from exc
        with temporary as scratch:
            yield Path(scratch)
        return

    if type(slot_id) is not str or not slot_id:
        raise ArtifactIntegrityError("cas_inventory_scratch_slot_invalid")
    try:
        parent_path = Path(parent if parent is not None else tempfile.gettempdir()).resolve(
            strict=True
        )
        if not parent_path.is_dir():
            raise OSError("scratch_parent_not_directory")
        slot_hash = hashlib.sha256(slot_id.encode("utf-8")).hexdigest()
        scratch = parent_path / f"polisyos-cas-inventory-slot-{slot_hash}"
        with suppress(FileExistsError):
            scratch.mkdir(mode=0o700)
        info = scratch.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) & 0o077
            or scratch.resolve(strict=True) != scratch
        ):
            raise ArtifactIntegrityError("cas_inventory_scratch_slot_invalid")
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(scratch / _LOCK_NAME, flags, 0o600)
    except OSError as exc:
        raise ArtifactIntegrityError("cas_batch_inventory_scratch_unavailable") from exc

    try:
        lock_info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(lock_info.st_mode)
            or lock_info.st_nlink != 1
            or lock_info.st_uid != os.geteuid()
            or stat.S_IMODE(lock_info.st_mode) & 0o077
        ):
            raise ArtifactIntegrityError("cas_inventory_scratch_lock_invalid")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ArtifactIntegrityError("cas_inventory_scratch_slot_busy") from exc
        os.lseek(descriptor, 0, os.SEEK_SET)
        marker = os.read(descriptor, len(_MARKER) + 1)
        if not marker:
            if any(item.name != _LOCK_NAME for item in scratch.iterdir()):
                raise ArtifactIntegrityError("cas_inventory_scratch_lock_invalid")
            os.write(descriptor, _MARKER)
            os.fsync(descriptor)
        elif marker != _MARKER:
            raise ArtifactIntegrityError("cas_inventory_scratch_lock_invalid")

        def clean_known_members() -> None:
            for item in scratch.iterdir():
                if item.name == _LOCK_NAME:
                    continue
                if item.name not in _SCRATCH_MEMBERS:
                    raise ArtifactIntegrityError("cas_inventory_scratch_unknown_member")
                info = item.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ArtifactIntegrityError("cas_inventory_scratch_member_invalid")
                item.unlink()

        clean_known_members()
        try:
            yield scratch
        finally:
            clean_known_members()
    except OSError as exc:
        raise ArtifactIntegrityError("cas_batch_inventory_scratch_unavailable") from exc
    finally:
        os.close(descriptor)
