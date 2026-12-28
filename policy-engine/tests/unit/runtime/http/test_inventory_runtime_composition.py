"""Verify runtime deployment selection reaches the bounded epoch reader."""

from __future__ import annotations

from pathlib import Path

import pytest

from polisyos.core.artifacts import InventoryResourceProfile
from polisyos.core.resources import WorkResourceProfile
from polisyos.runtime.http.container import RuntimeContainerConfig
from polisyos.runtime.http.dependencies import build_runtime_api_context


def _profile(tmp_path: Path) -> InventoryResourceProfile:
    return InventoryResourceProfile(
        version="test.runtime-inventory.v1",
        work=WorkResourceProfile(
            owner="test.runtime-inventory",
            work_unit="bounded-record-and-sqlite-cache",
            memory_bytes_per_unit=256 * 1024,
            memory_capacity_bytes=1024 * 1024,
            memory_estimate_source="test.runtime-inventory.v1",
            capacity_source="test.runtime-inventory.v1",
        ),
        max_manifest_bytes=8192,
        max_index_bytes=128 * 1024,
        minimum_free_bytes=3 * 1024**3,
        sqlite_cache_bytes=4096,
        reservation_directory=tmp_path / "leases",
    )


def test_runtime_selection_reaches_registered_epoch_reader(tmp_path: Path) -> None:
    profile = _profile(tmp_path)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    context = build_runtime_api_context(
        cas_root=tmp_path / "cas",
        core_runs_root=tmp_path / "runs",
        inventory_resource_profile=profile,
        inventory_scratch_directory=scratch,
    )
    reader = context.run_index._decision_validity_service

    assert reader._epoch_index_resource_profile is profile
    assert reader._epoch_index_scratch_directory == scratch
    with reader.hold_completed_epoch_snapshot() as snapshot:
        assert snapshot.completed == ()
        assert snapshot.pending == ()
    assert list(scratch.iterdir())
    assert not list((tmp_path / "leases").glob("*.lease"))


@pytest.mark.parametrize("selection", ["profile", "scratch", "max_bytes"])
def test_runtime_config_rejects_incomplete_inventory_selection(
    tmp_path: Path, selection: str
) -> None:
    values: dict[str, object]
    if selection == "profile":
        values = {"inventory_resource_profile": _profile(tmp_path)}
    elif selection == "scratch":
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        values = {"inventory_scratch_directory": scratch}
    else:
        values = {"inventory_scratch_max_bytes": 1024}

    with pytest.raises(ValueError, match="runtime_inventory_scan_configuration_incomplete"):
        RuntimeContainerConfig(
            cas_root=tmp_path / "cas",
            core_runs_root=tmp_path / "runs",
            **values,
        )


def test_runtime_config_keeps_legacy_selection_when_absent(tmp_path: Path) -> None:
    config = RuntimeContainerConfig(cas_root=tmp_path / "cas", core_runs_root=tmp_path / "runs")

    assert config.inventory_resource_profile is None
    assert config.inventory_scratch_directory is None
