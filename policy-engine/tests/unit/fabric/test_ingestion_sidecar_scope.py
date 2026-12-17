from __future__ import annotations

from pathlib import Path

import pytest

from polisyos.core.security.tenant_context import tenant_scope
from polisyos.fabric.ingestion.ingestion_providers import (
    IngestionStoreBindingError,
    resolve_ingestion_sidecar_scope,
)
from polisyos.fabric.storage.tenant_cas import TenantSidecarScope, tenant_scoped_cas_root

_TENANT_A = "00000000-0000-0000-0000-00000000000a"
_TENANT_B = "00000000-0000-0000-0000-00000000000b"
_PATH_TENANT = "00000000-0000-0000-0000-0000000000ff"
_CELL_A = "region/north"
_CELL_B = "region_north"


def test_explicit_sidecar_scope_uses_authenticated_tenant_not_root_components(
    tmp_path: Path,
) -> None:
    base_root = tmp_path / "policy" / "tenants" / _PATH_TENANT / "cas"

    with tenant_scope(None, tenant_id=_TENANT_A, cell_id="cell-a"):
        scope = TenantSidecarScope.from_current_context(base_root)

    assert scope.base_root == base_root
    assert scope.tenant_id == _TENANT_A
    assert scope.cell_id == "cell-a"
    assert scope.cursor_index_root == scope.sidecar_root
    assert scope.cache_namespace("connector_cache") == (
        f"tenants/{_TENANT_A}/cells/cell-63656c6c2d61/connector_cache"
    )


def test_explicit_sidecar_scope_preserves_unscoped_candidate_root(tmp_path: Path) -> None:
    base_root = tmp_path / "candidate" / "cas"

    scope = TenantSidecarScope.from_current_context(base_root)

    assert scope.base_root == base_root
    assert scope.tenant_id is None
    assert scope.cursor_index_root == base_root
    assert scope.cache_namespace("connector_cache") == "connector_cache"


def test_explicit_pre_scoped_store_root_does_not_add_a_second_tenant_segment(
    tmp_path: Path,
) -> None:
    store_root = tenant_scoped_cas_root(tmp_path / "policy" / "cas", _TENANT_A)

    scope = TenantSidecarScope.for_pre_scoped_store_root(store_root, _TENANT_A)

    assert scope.sidecar_root == store_root
    assert scope.cursor_index_root == store_root
    assert scope.cache_namespace("connector_cache") == "connector_cache"


def test_sidecar_root_cannot_be_supplied_as_an_unbound_path(tmp_path: Path) -> None:
    base_root = tmp_path / "policy" / "cas"

    with pytest.raises((TypeError, ValueError)):
        TenantSidecarScope(
            base_root=base_root,
            tenant_id=_TENANT_A,
            sidecar_root=base_root / "unbound",
        )


@pytest.mark.parametrize(
    "namespace",
    ["/absolute", "../escape", f"tenants/{_TENANT_B}/custom", "Cells/foreign", "TENANTS/other"],
)
def test_explicit_sidecar_scope_rejects_untrusted_or_already_qualified_namespace(
    tmp_path: Path,
    namespace: str,
) -> None:
    with tenant_scope(None, tenant_id=_TENANT_A, cell_id="cell-a"):
        scope = TenantSidecarScope.from_current_context(tmp_path / "cas")

    with pytest.raises(ValueError):
        scope.cache_namespace(namespace)


def test_cell_sidecar_keys_are_injective_and_never_become_path_components(
    tmp_path: Path,
) -> None:
    base_root = tmp_path / "cas"
    cells = (
        "region/north",
        "region_north",
        "aaa",
        "aaG",  # Case-folding the old base64 component collides.
        "a" * 120,
        "a" * 121,
        "a" * 180,
        "../escape/tenants/" + _TENANT_B,
        "регіон/захід",
    )
    roots = {
        cell_id: TenantSidecarScope.for_base_root(
            base_root, _TENANT_A, cell_id=cell_id
        ).sidecar_root
        for cell_id in cells
    }

    assert len(set(roots.values())) == len(cells)
    assert len({str(root).casefold() for root in roots.values()}) == len(cells)
    assert not any(parent in child.parents for parent in roots.values() for child in roots.values())
    assert all(
        root.is_relative_to(base_root / "tenants" / _TENANT_A / "cells") for root in roots.values()
    )
    assert all(".." not in root.parts for root in roots.values())
    assert roots["region/north"] != roots["region_north"]


def test_pre_scoped_cell_root_is_bound_to_its_exact_tenant_and_cell(
    tmp_path: Path,
) -> None:
    base_root = tmp_path / "cas"
    store_root = tenant_scoped_cas_root(base_root, _TENANT_A)
    scope = TenantSidecarScope.for_pre_scoped_store_root(store_root, _TENANT_A, cell_id=_CELL_A)

    assert (
        scope.sidecar_root
        == TenantSidecarScope.for_base_root(base_root, _TENANT_A, cell_id=_CELL_A).sidecar_root
    )
    assert scope.sidecar_root != store_root
    assert scope.cache_namespace("connector_cache") == (
        "cells/cell-726567696f6e2f6e6f727468/connector_cache"
    )
    sibling = TenantSidecarScope.for_pre_scoped_store_root(store_root, _TENANT_A, cell_id=_CELL_B)
    assert sibling.sidecar_root != scope.sidecar_root


def test_authenticated_ingestion_sidecars_bind_the_cell_and_refuse_foreign_cell(
    tmp_path: Path,
) -> None:
    base_root = tmp_path / "cas"
    expected_root = TenantSidecarScope.for_base_root(
        base_root, _TENANT_A, cell_id=_CELL_A
    ).sidecar_root
    with tenant_scope(None, tenant_id=_TENANT_A, cell_id=_CELL_A):
        resolved = resolve_ingestion_sidecar_scope(base_root, tenant_id=_TENANT_A)
        foreign = TenantSidecarScope.for_base_root(base_root, _TENANT_A, cell_id=_CELL_B)
        with pytest.raises(IngestionStoreBindingError, match="scope_mismatch"):
            resolve_ingestion_sidecar_scope(base_root, sidecar_scope=foreign)
        with pytest.raises(IngestionStoreBindingError, match="tenant_mismatch"):
            resolve_ingestion_sidecar_scope(base_root, tenant_id=_TENANT_B)

    assert resolved.sidecar_root == expected_root
    assert resolved.cache_namespace("connector_cache") == (
        "cells/cell-726567696f6e2f6e6f727468/connector_cache"
    )


def test_supplied_tenant_or_cell_cannot_choose_the_active_ingestion_scope(tmp_path: Path) -> None:
    from polisyos.fabric.ingestion.ingestion_providers import (
        IngestionStoreBindingError,
        resolve_ingestion_sidecar_scope,
    )

    root = tmp_path / "cas"
    supplied = TenantSidecarScope.for_base_root(root, _TENANT_A, cell_id=_CELL_A)
    with pytest.raises(IngestionStoreBindingError, match="context_required"):
        resolve_ingestion_sidecar_scope(root, sidecar_scope=supplied)
    with pytest.raises(IngestionStoreBindingError, match="context_required"):
        resolve_ingestion_sidecar_scope(root, tenant_id=_TENANT_A)
    with tenant_scope(None, tenant_id=_TENANT_A, cell_id=None):
        with pytest.raises(IngestionStoreBindingError, match="cell_required"):
            resolve_ingestion_sidecar_scope(root)
    assert not root.exists()


def test_cell_sidecar_root_refuses_existing_symlink_components(tmp_path: Path) -> None:
    base_root = tmp_path / "cas"
    base_root.mkdir()
    tenants = base_root / "tenants"
    tenants.symlink_to(tmp_path / "outside", target_is_directory=True)

    with pytest.raises(ValueError, match="path_symlink"):
        _ = TenantSidecarScope.for_base_root(base_root, _TENANT_A, cell_id=_CELL_A).sidecar_root
