"""Shared resource reservations for local verified CAS inventory tests."""

from __future__ import annotations

from pathlib import Path

from polisyos.core.artifacts._inventory_scratch import _InventoryResourceProfile
from polisyos.core.resources import WorkResourceProfile


def inventory_resource_profile(
    tmp_path: Path,
    *,
    manifest_bytes: int = 8192,
    index_bytes: int = 256 * 1024,
    minimum_free: int = 3 * 1024**3,
    work_capacity: int = 128 * 1024,
) -> _InventoryResourceProfile:
    """Select a small profile with real workspace limits and private leases."""
    work = WorkResourceProfile(
        owner="test.inventory",
        work_unit="manifest-and-index-cache",
        memory_bytes_per_unit=32 * 1024,
        memory_capacity_bytes=work_capacity,
        memory_estimate_source="test.profile.v1",
        capacity_source="test.profile.v1",
    )
    return _InventoryResourceProfile(
        version="test.inventory.v1",
        work=work,
        max_manifest_bytes=manifest_bytes,
        max_index_bytes=index_bytes,
        minimum_free_bytes=minimum_free,
        sqlite_cache_bytes=4096,
        reservation_directory=tmp_path / "leases",
    )
