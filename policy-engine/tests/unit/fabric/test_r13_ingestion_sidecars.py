from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from polisyos.core.artifacts import ArtifactWriteOptions
from polisyos.core.artifacts.ownership import ArtifactOwnershipError
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.contracts.cursor import CursorState, WatermarkType
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.fabric.connectors.base import FetchRequest, FetchResult
from polisyos.fabric.connectors.cache import ConnectorCacheStore, TTLPolicy
from polisyos.fabric.data_plane.cursor_store import CursorStore
from polisyos.fabric.storage.tenant_cas import TenantSidecarScope
from polisyos.ir.connectors import DataVersion, QualityTier, VersionStrategy

_TENANT_A = "00000000-0000-0000-0000-00000000000a"
_TENANT_B = "00000000-0000-0000-0000-00000000000b"
_PATH_TENANT = "00000000-0000-0000-0000-0000000000ff"
_CELL_A = "00000000-0000-0000-0000-0000000000ca"
_CELL_B = "00000000-0000-0000-0000-0000000000cb"


def test_cursor_sidecars_do_not_alias_for_tenants_on_path_with_tenants_component(
    tmp_path: Path,
) -> None:
    base_root = tmp_path / "policy" / "tenants" / _PATH_TENANT / "cas"
    artifact_store = FileSystemCAS(base_root)
    scope_a = TenantSidecarScope.for_base_root(base_root, _TENANT_A)
    scope_b = TenantSidecarScope.for_base_root(base_root, _TENANT_B)
    cursors_a = CursorStore(artifact_store, index_root=scope_a.cursor_index_root)
    cursors_b = CursorStore(artifact_store, index_root=scope_b.cursor_index_root)

    def save(cursor_store: CursorStore, value: str) -> None:
        cursor_store.save_cursor(
            CursorState(
                cursor_id="connector:dataset",
                connector_id="connector",
                dataset_id="dataset",
                watermark_type=WatermarkType.OFFSET,
                watermark_value=value,
                created_at=datetime(2026, 9, 28, tzinfo=UTC),
            )
        )

    save(cursors_a, "a1")
    save(cursors_b, "b1")
    save(cursors_a, "a2")

    assert cursors_a._index_path != cursors_b._index_path
    assert cursors_a.find_latest_cursor("connector", "dataset").watermark_value == "a2"
    assert cursors_b.find_latest_cursor("connector", "dataset").watermark_value == "b1"


def test_connector_cache_indexes_are_isolated_and_tenant_identity_is_explicit(
    tmp_path: Path,
) -> None:
    base_root = tmp_path / "policy" / "tenants" / _PATH_TENANT / "cas"
    artifact_store = FileSystemCAS(base_root)
    scope_a = TenantSidecarScope.for_base_root(base_root, _TENANT_A)
    scope_b = TenantSidecarScope.for_base_root(base_root, _TENANT_B)
    policy = TTLPolicy(ttl=timedelta(hours=1))
    cache_a = ConnectorCacheStore(
        artifact_store,
        policy,
        namespace=scope_a.cache_namespace("connector_cache"),
        tenant_id=scope_a.tenant_id,
    )
    cache_b = ConnectorCacheStore(
        artifact_store,
        policy,
        namespace=scope_b.cache_namespace("connector_cache"),
        tenant_id=scope_b.tenant_id,
    )
    request = FetchRequest(dataset_id="tenant-scope-test")
    now = datetime(2026, 9, 28, tzinfo=UTC)

    def result(value: str) -> FetchResult:
        digest = "sha256:" + hashlib.sha256(value.encode()).hexdigest()
        return FetchResult(
            data=[{"value": value}],
            row_count=1,
            schema_id="tenant-scope-test",
            schema_version="1.0",
            version=DataVersion(
                strategy=VersionStrategy.CONTENT_HASH,
                value=digest,
                timestamp=now,
                content_hash=digest,
            ),
            fetched_at=now,
            completeness=1.0,
            quality_tier=QualityTier.SILVER,
        )

    try:
        cache_a.put(request, result("a"), connector_id="connector")
        cache_b.put(request, result("b"), connector_id="connector")

        assert cache_a._tenant_id == _TENANT_A
        assert cache_b._tenant_id == _TENANT_B
        assert cache_a._cache_root != cache_b._cache_root
        assert cache_a.get(request, connector_id="connector").result.data[0]["value"] == "a"
        assert cache_b.get(request, connector_id="connector").result.data[0]["value"] == "b"

        assert cache_a.hard_delete(connector_id="connector", dataset_id="tenant-scope-test") == 1
        assert cache_b.get(request, connector_id="connector") is not None
    finally:
        cache_a.close()
        cache_b.close()


def test_cursor_sidecars_are_isolated_by_tenant_and_cell_with_local_removal(
    tmp_path: Path,
) -> None:
    base_root = tmp_path / "policy" / "tenants" / _PATH_TENANT / "cas"
    shared = FileSystemCAS(base_root)
    identities = (
        (_TENANT_A, _CELL_A, "a-cell-a"),
        (_TENANT_A, _CELL_B, "a-cell-b"),
        (_TENANT_B, _CELL_A, "b-cell-a"),
    )
    cursor_stores: dict[str, CursorStore] = {}
    cas_views: dict[str, FileSystemCAS] = {}
    states: dict[str, CursorState] = {}
    refs = {}
    for tenant_id, cell_id, key in identities:
        scope = TenantSidecarScope.for_base_root(base_root, tenant_id, cell_id=cell_id)
        cas = shared.for_tenant(tenant_id, cell_id)
        cursor_stores[key] = CursorStore(cas, index_root=scope.cursor_index_root)
        cas_views[key] = cas

    for tenant_id, cell_id, key in identities:
        state = CursorState(
            cursor_id="connector:dataset",
            connector_id="connector",
            dataset_id="dataset",
            watermark_type=WatermarkType.OFFSET,
            watermark_value=key,
            created_at=datetime(2026, 9, 28, tzinfo=UTC),
        )
        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
            refs[key] = cursor_stores[key].save_cursor(state)
            assert cursor_stores[key].list_cursors() == [state]
            assert cursor_stores[key].find_latest_cursor("connector", "dataset") == state
        states[key] = state

    assert len({store._index_path for store in cursor_stores.values()}) == 3
    remaining = dict(states)
    for tenant_id, cell_id, key in identities:
        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
            expected = states[key]
            cursor_stores[key].remove_cursor(expected.cursor_id, expected_cursor=expected)
            del remaining[key]
            assert cursor_stores[key].list_cursors() == []
        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
            assert cas_views[key].get_bytes(refs[key].artifact_id)
        for foreign_tenant, foreign_cell, foreign_key in identities:
            if foreign_key == key:
                continue
            with tenant_scope(None, tenant_id=foreign_tenant, cell_id=foreign_cell):
                assert cursor_stores[foreign_key].find_latest_cursor(
                    "connector", "dataset"
                ) == remaining.get(foreign_key)
                with pytest.raises(ArtifactOwnershipError):
                    cas_views[foreign_key].get_bytes(refs[key].artifact_id)


def test_connector_cache_namespace_and_payloads_are_isolated_by_cell(
    tmp_path: Path,
) -> None:
    base_root = tmp_path / "cas"
    shared = FileSystemCAS(base_root)
    identities = (
        (_TENANT_A, _CELL_A, "a-cell-a"),
        (_TENANT_A, _CELL_B, "a-cell-b"),
        (_TENANT_B, _CELL_A, "b-cell-a"),
    )
    policy = TTLPolicy(ttl=timedelta(hours=1))
    caches: dict[str, ConnectorCacheStore] = {}
    for tenant_id, cell_id, key in identities:
        scope = TenantSidecarScope.for_base_root(base_root, tenant_id, cell_id=cell_id)
        caches[key] = ConnectorCacheStore(
            shared.for_tenant(tenant_id, cell_id),
            policy,
            namespace=scope.cache_namespace("connector_cache"),
            tenant_id=tenant_id,
        )
    request = FetchRequest(dataset_id="tenant-cell-scope-test")
    now = datetime(2026, 9, 28, tzinfo=UTC)

    def result(value: str) -> FetchResult:
        digest = "sha256:" + hashlib.sha256(value.encode()).hexdigest()
        return FetchResult(
            data=[{"value": value}],
            row_count=1,
            schema_id="tenant-cell-scope-test",
            schema_version="1.0",
            version=DataVersion(
                strategy=VersionStrategy.CONTENT_HASH,
                value=digest,
                timestamp=now,
                content_hash=digest,
            ),
            fetched_at=now,
            completeness=1.0,
            quality_tier=QualityTier.SILVER,
        )

    try:
        for tenant_id, cell_id, key in identities:
            with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
                caches[key].put(request, result(key), connector_id="connector")
                cached = caches[key].get(request, connector_id="connector")
                assert cached is not None
                assert cached.result.data[0]["value"] == key

        assert len({cache._cache_root for cache in caches.values()}) == 3
        for tenant_id, cell_id, key in identities:
            with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
                cached = caches[key].get(request, connector_id="connector")
                assert cached is not None
                assert cached.result.data[0]["value"] == key

        with tenant_scope(None, tenant_id=_TENANT_A, cell_id=_CELL_A):
            assert (
                caches["a-cell-a"].hard_delete(
                    connector_id="connector", dataset_id="tenant-cell-scope-test"
                )
                == 1
            )
        with tenant_scope(None, tenant_id=_TENANT_A, cell_id=_CELL_B):
            assert caches["a-cell-b"].get(request, connector_id="connector") is not None
        with tenant_scope(None, tenant_id=_TENANT_B, cell_id=_CELL_A):
            assert caches["b-cell-a"].get(request, connector_id="connector") is not None
    finally:
        for cache in caches.values():
            cache.close()


def test_filesystem_cas_keeps_same_digest_access_bound_to_each_tenant_cell(
    tmp_path: Path,
) -> None:
    shared = FileSystemCAS(tmp_path / "shared-cas").with_ambient_ownership_enforcement()
    identities = (
        (_TENANT_A, _CELL_A),
        (_TENANT_A, _CELL_B),
        (_TENANT_B, _CELL_A),
    )
    views = {
        (tenant_id, cell_id): shared.for_tenant(tenant_id, cell_id)
        for tenant_id, cell_id in identities
    }
    payload = b"same immutable bytes across independent owner scopes"
    options = ArtifactWriteOptions(
        kind="fabric.cell_scope_probe",
        media_type="application/octet-stream",
    )
    refs = []
    for tenant_id, cell_id in identities:
        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
            refs.append(
                views[(tenant_id, cell_id)].put_bytes(
                    payload, options, return_selected_profile=True
                )
            )

    assert len({str(ref.artifact_id) for ref in refs}) == 1
    shared_ref = refs[0].artifact_id
    for (tenant_id, cell_id), selected in zip(identities, refs, strict=True):
        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
            view = views[(tenant_id, cell_id)]
            assert selected.manifest_profile_sha256 is not None
            assert view.get_bytes(selected) == payload
            if (tenant_id, cell_id) == identities[0]:
                assert view.get_bytes(shared_ref) == payload
                assert shared_ref in view.iter_artifact_ids()
            else:
                # A second owner receives precisely its selected view. Deduplication
                # cannot silently grant the first owner's default manifest.
                with pytest.raises(ArtifactOwnershipError):
                    view.get_bytes(shared_ref)
                assert shared_ref not in view.iter_artifact_ids()

    unique_payload = b"owned only by tenant A cell A"
    with tenant_scope(None, tenant_id=_TENANT_A, cell_id=_CELL_A):
        unique_ref = views[(_TENANT_A, _CELL_A)].put_bytes(unique_payload, options)
        assert unique_ref.artifact_id in views[(_TENANT_A, _CELL_A)].iter_artifact_ids()

    for foreign_scope in ((_TENANT_A, _CELL_B), (_TENANT_B, _CELL_A)):
        with tenant_scope(None, tenant_id=foreign_scope[0], cell_id=foreign_scope[1]):
            view = views[foreign_scope]
            with pytest.raises(ArtifactOwnershipError):
                view.get_bytes(unique_ref.artifact_id)
            assert unique_ref.artifact_id not in view.iter_artifact_ids()
