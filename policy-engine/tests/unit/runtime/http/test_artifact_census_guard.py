"""The HTTP census bridge must retain the exact filesystem owner and guard."""

from __future__ import annotations

import gc
import weakref
from pathlib import Path
from types import MethodType

import pytest

from polisyos.core.artifacts import (
    ArtifactUnavailableError,
    FileSystemCAS,
    PutOptions,
    _registered_runtime_cas_port_for,
    _RegisteredRuntimeCASPort,
)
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


def test_scoped_cas_preserves_owner_and_parent_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tenant selection cannot turn guarded I/O into a synchronous raw-store call."""
    from threading import Event

    from polisyos.runtime.http.errors import RuntimeDependencyTimeoutError
    from polisyos.runtime.http.resilience import _scoped_runtime_artifact_store

    backend = FileSystemCAS(tmp_path / "cas").with_ambient_ownership_enforcement()
    writer = backend.for_tenant("north", "a")
    ref = writer.put_bytes(
        b"owned",
        PutOptions(kind="test.ordinary", media_type="text/plain"),
        return_selected_profile=True,
    )
    monkeypatch.setenv("POLISYOS_RUNTIME_CAS_TIMEOUT_SECONDS", "0.4")
    guarded = guard_runtime_cas(backend)
    started, release, finished = Event(), Event(), Event()
    try:
        view = _scoped_runtime_artifact_store(guarded, tenant_id="north", cell_id="a")
        assert isinstance(view, GuardedDependencyProxy)
        assert view._guard is guarded._guard
        assert view.get_bytes(ref) == b"owned"
        assert view.manifest_inventory_snapshot(kind="test.ordinary").verdict == "pass"
        assert not _scoped_runtime_artifact_store(guarded, tenant_id="north", cell_id="b").has(ref)
        reader = view._target.get_bytes

        def blocked_read(*args, **kwargs):
            started.set()
            try:
                release.wait(timeout=5)
                return reader(*args, **kwargs)
            finally:
                finished.set()

        monkeypatch.setattr(view._target, "get_bytes", blocked_read)
        with pytest.raises(RuntimeDependencyTimeoutError):
            view.get_bytes(ref)
        assert started.is_set() and not finished.is_set()
        release.set()
        assert finished.wait(timeout=5)
        monkeypatch.setattr(backend, "for_tenant", lambda *_args: writer)
        with pytest.raises(
            ArtifactUnavailableError, match="tenant_scoped_artifact_guard_unavailable"
        ):
            _scoped_runtime_artifact_store(guarded, tenant_id="north", cell_id="b")
    finally:
        release.set()
        guarded.close()


def test_manifest_inventory_snapshot_requires_registered_stock_proxy(tmp_path: Path) -> None:
    backend = FileSystemCAS(tmp_path / "cas").with_ambient_ownership_enforcement()
    with tenant_scope(None, tenant_id="tenant-a", cell_id="cell-a"):
        packet_ref = backend.put_bytes(
            b"{}",
            PutOptions(kind="scientist.decision_packet", media_type="application/json"),
            return_selected_profile=True,
        )

    unregistered = GuardedDependencyProxy(target=backend, guard=build_runtime_cas_guard())
    try:
        with (
            tenant_scope(None, tenant_id="tenant-a", cell_id="cell-a"),
            pytest.raises(ArtifactUnavailableError),
        ):
            unregistered.manifest_inventory_snapshot(kind="scientist.decision_packet")
        with (
            tenant_scope(None, tenant_id="tenant-a", cell_id="cell-a"),
            pytest.raises(ArtifactUnavailableError),
        ):
            unregistered.ownership_scope_evidence()
    finally:
        unregistered.close()

    guarded = guard_runtime_cas(backend)
    try:
        with tenant_scope(None, tenant_id="tenant-a", cell_id="cell-a"):
            port = _registered_runtime_cas_port_for(guarded)
            assert type(port) is _RegisteredRuntimeCASPort
            assert port is not None and port.is_bound_to(guarded)
            shadowed_calls: list[str] = []
            guarded.__dict__["manifest_inventory_snapshot"] = lambda **_kwargs: (
                shadowed_calls.append("instance shadow")
            )
            scope = guarded.ownership_scope_evidence()
            inventory = port.manifest_inventory_snapshot(kind="scientist.decision_packet")
            assert shadowed_calls == []
            del guarded.__dict__["manifest_inventory_snapshot"]
            from polisyos.scientist.evidence.claims.head_index import (
                _packet_census_is_scoped,
            )

            assert _packet_census_is_scoped(port)
        assert scope["tenant_id"] == "tenant-a"
        assert scope["cell_id"] == "cell-a"
        assert inventory.verdict == "pass"
        assert all(
            entry.manifest.kind == "scientist.decision_packet" for entry in inventory.entries
        )
        assert any(entry.artifact_ref == packet_ref for entry in inventory.entries)
        with pytest.raises(ValueError, match="claim_root_independent_scope_not_established"):
            _packet_census_is_scoped(port)
    finally:
        guarded.close()


def test_runtime_cas_port_rejects_shadow_types_and_has_no_guard_registry_cycle(
    tmp_path: Path,
) -> None:
    backend = FileSystemCAS(tmp_path / "cas")
    guarded = guard_runtime_cas(backend)
    proxy_reference = weakref.ref(guarded)
    guarded.__dict__["_registered_cas_port"] = lambda: object()
    port = _registered_runtime_cas_port_for(guarded)
    assert port is not None and port.is_bound_to(guarded)
    del guarded.__dict__["_registered_cas_port"]

    class ShadowProxy:
        def __init__(self, delegate: object) -> None:
            self._delegate = delegate

        def __getattr__(self, name: str) -> object:
            return getattr(self._delegate, name)

    ShadowProxy.__name__ = "GuardedDependencyProxy"
    ShadowProxy.__module__ = "polisyos.runtime.http.resilience"
    shadow = ShadowProxy(guarded)
    assert type(shadow).__name__ == "GuardedDependencyProxy"
    assert type(shadow).__module__ == "polisyos.runtime.http.resilience"
    assert _registered_runtime_cas_port_for(shadow) is None

    unregistered = GuardedDependencyProxy(target=backend, guard=build_runtime_cas_guard())
    try:
        with pytest.raises(ValueError, match="registered_runtime_cas_port_not_established"):
            _registered_runtime_cas_port_for(unregistered)
    finally:
        unregistered.close()

    manual = _RegisteredRuntimeCASPort(owner=shadow, operations=())
    assert _registered_runtime_cas_port_for(manual) is None
    with pytest.raises(TypeError, match="cannot_be_subclassed"):
        type("ManualRuntimeCASPort", (_RegisteredRuntimeCASPort,), {})

    del port
    del manual
    del shadow
    guarded.close()
    del guarded
    gc.collect()
    assert proxy_reference() is None
