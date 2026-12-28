"""The HTTP census bridge must retain the exact filesystem owner and guard."""

from __future__ import annotations

from pathlib import Path
from types import MethodType

import pytest

from polisyos.core.artifacts import ArtifactUnavailableError, FileSystemCAS, PutOptions
from polisyos.core.security import tenant_scope
from polisyos.runtime.http.errors import RuntimeHTTPError
from polisyos.runtime.http.resilience import (
    GuardedDependencyProxy,
    _apply_guarded_artifact_profile_census,
    _consume_guarded_verified_inventory_cursor,
    build_runtime_cas_guard,
    guard_runtime_cas,
)
from polisyos.runtime.http.routes.artifacts import _run_with_artifact_profile_census
from polisyos.scientist.evidence.claims.head_index import _GuardedClaimInventoryScanRequest

_PROTECTED = frozenset({"scientist.decision_grade_export"})


def test_registered_census_runs_through_stock_owner_and_rejects_instance_shadow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = FileSystemCAS(tmp_path / "cas").with_ambient_ownership_enforcement()
    with tenant_scope(None, tenant_id="tenant-a", cell_id="cell-a"):
        ref = backend.put_bytes(
            b"ordinary artifact",
            PutOptions(kind="test.ordinary", media_type="text/plain"),
            return_selected_profile=True,
        )
    guarded = guard_runtime_cas(backend)
    calls: list[str] = []

    def apply() -> str:
        calls.append("applied")
        return "selected"

    def census() -> str:
        return _apply_guarded_artifact_profile_census(
            guarded,
            ref,
            protected_kinds=_PROTECTED,
            allowed_protected_ref=None,
            allowed_same_kind_schema=None,
            max_manifest_bytes=1024 * 1024,
            max_total_manifest_bytes=2 * 1024 * 1024,
            max_scanned_entries=100,
            stop_probe=lambda: None,
            apply=apply,
        )

    try:
        with tenant_scope(None, tenant_id="tenant-a", cell_id="cell-a"):
            assert census() == "selected"
            monkeypatch.setattr(
                backend,
                "apply_if_unprotected_artifact",
                MethodType(lambda *_args, **_kwargs: "forged", backend),
            )
            with pytest.raises(ArtifactUnavailableError):
                census()
        assert calls == ["applied"]
    finally:
        guarded.close()


def test_missing_legacy_ownership_metadata_refuses_without_creating_it(tmp_path: Path) -> None:
    backend = FileSystemCAS(tmp_path / "cas").with_ambient_ownership_enforcement()
    with tenant_scope(None, tenant_id="tenant-a", cell_id="cell-a"):
        ref = backend.put_bytes(
            b"old store artifact",
            PutOptions(kind="test.legacy", media_type="text/plain"),
            return_selected_profile=True,
        )
    index = backend._ownership_index.path
    assert index.is_file() and index.resolve().is_relative_to(tmp_path.resolve())
    index.unlink()
    guarded = guard_runtime_cas(backend)
    called: list[bool] = []
    try:
        with (
            tenant_scope(None, tenant_id="tenant-a", cell_id="cell-a"),
            pytest.raises(ArtifactUnavailableError),
        ):
            _apply_guarded_artifact_profile_census(
                guarded,
                ref,
                protected_kinds=_PROTECTED,
                allowed_protected_ref=None,
                allowed_same_kind_schema=None,
                max_manifest_bytes=1024 * 1024,
                max_total_manifest_bytes=2 * 1024 * 1024,
                max_scanned_entries=100,
                stop_probe=lambda: None,
                apply=lambda: called.append(True),
            )
        assert not index.exists()
        assert called == []
    finally:
        guarded.close()


def test_derivative_write_is_not_started_when_same_bytes_have_protected_view(
    tmp_path: Path,
) -> None:
    backend = FileSystemCAS(tmp_path / "cas").with_ambient_ownership_enforcement()
    with tenant_scope(None, tenant_id="tenant-a", cell_id="cell-a"):
        source = backend.put_bytes(
            b"same immutable bytes",
            PutOptions(kind="decision_packet", media_type="application/json"),
            return_selected_profile=True,
        )
        backend.put_bytes(
            b"same immutable bytes",
            PutOptions(kind="scientist.decision_grade_export", media_type="application/json"),
            return_selected_profile=True,
        )
    guarded = guard_runtime_cas(backend)
    writes: list[str] = []
    try:
        with (
            tenant_scope(None, tenant_id="tenant-a", cell_id="cell-a"),
            pytest.raises(RuntimeHTTPError) as raised,
        ):
            _run_with_artifact_profile_census(
                guarded,
                source,
                lambda: writes.append("draft-written"),
            )
        assert raised.value.code == "artifact_profile_census_unavailable"
        assert writes == []
    finally:
        guarded.close()


def test_claim_inventory_cursor_requires_registered_stock_proxy(tmp_path: Path) -> None:
    backend = FileSystemCAS(tmp_path / "cas").with_ambient_ownership_enforcement()
    with tenant_scope(None, tenant_id="tenant-a", cell_id="cell-a"):
        backend.put_bytes(
            b"one claim candidate", PutOptions(kind="test.claim", media_type="text/plain")
        )
    request = _GuardedClaimInventoryScanRequest(
        scratch_directory=None,
        scratch_max_bytes=None,
        scratch_slot_id="test.claim.inventory",
        max_manifest_bytes=1024 * 1024,
        resource_profile=None,
        stop_probe=None,
        consume_artifact_id=lambda _artifact_id: None,
    )
    unregistered = GuardedDependencyProxy(target=backend, guard=build_runtime_cas_guard())
    try:
        with (
            tenant_scope(None, tenant_id="tenant-a", cell_id="cell-a"),
            pytest.raises(ArtifactUnavailableError),
        ):
            _consume_guarded_verified_inventory_cursor(unregistered, request)
    finally:
        unregistered.close()

    guarded = guard_runtime_cas(backend)
    observed: list[str] = []
    request = _GuardedClaimInventoryScanRequest(
        scratch_directory=None,
        scratch_max_bytes=None,
        scratch_slot_id="test.claim.inventory",
        max_manifest_bytes=1024 * 1024,
        resource_profile=None,
        stop_probe=None,
        consume_artifact_id=lambda artifact_id: observed.append(str(artifact_id)),
    )
    try:
        with tenant_scope(None, tenant_id="tenant-a", cell_id="cell-a"):
            assert guarded.consume_verified_inventory_cursor(request) == 1
        assert len(observed) == 1
    finally:
        guarded.close()
