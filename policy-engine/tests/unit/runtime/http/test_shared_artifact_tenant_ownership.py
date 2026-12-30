from __future__ import annotations

import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from polisyos.core.artifacts import (
    ArtifactOwnershipError,
    ArtifactRef,
    FileSystemCAS,
    PutOptions,
    SchemaInfo,
)
from polisyos.core.artifacts.manifest import ProducerInfo
from polisyos.core.run.context import RunContext
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.runtime.http import dependencies, resource_binding
from polisyos.runtime.http.dependencies import RuntimeAccessScope
from polisyos.runtime.http.errors import RuntimeHTTPError
from polisyos.runtime.http.services.run_index import RunIndexService

# Reuse the existing local authorization fixtures for real middleware-backed HTTP checks.
from tests.unit.runtime.http import test_runtime_api_authz as authz_fixtures

_runtime_api_authz_catalog_selection = authz_fixtures._runtime_api_authz_catalog_selection
runtime_api_env = authz_fixtures.runtime_api_env

TENANT_A = "tenant-shared-a"
TENANT_B = "tenant-shared-b"
TENANT_C = "tenant-shared-c"
CELL_A = "cell-shared-a"
CELL_B = "cell-shared-b"


def _request_for(
    tenant_id: str,
    cell_id: str,
    *,
    manifest_profile_sha256: str | None = None,
) -> Request:
    request = Request(
        {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/artifacts",
            "raw_path": b"/artifacts",
            "query_string": (
                f"manifest_profile_sha256={manifest_profile_sha256}".encode()
                if manifest_profile_sha256 is not None
                else b""
            ),
            "headers": [],
            "client": ("test", 1234),
            "server": ("test", 80),
        }
    )
    request.state.access_scope = RuntimeAccessScope.for_service(
        tenant_id=tenant_id,
        cell_id=cell_id,
        spiffe_id=f"spiffe://tests/{tenant_id}",
    )
    return request


def _put_json(store: FileSystemCAS, payload: object, *, kind: str):
    return store.put_json(
        payload,
        PutOptions(
            kind=kind,
            media_type="application/json",
            schema=SchemaInfo(name=kind, version="1.0"),
        ),
        return_selected_profile=True,
    )


def _create_owned_run(
    store: FileSystemCAS,
    *,
    run_root: Path,
    registry_ref,
    root_ref,
    tenant_id: str,
    cell_id: str,
    run_id: str,
) -> None:
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        run = RunContext.start(
            store,
            registry_ref,
            producer=ProducerInfo(component="tests.shared_artifact", version="1.0"),
            run_dir=run_root / run_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        run.add_output(root_ref)
        manifest_ref = run.finalize(status="completed")
        store.record_artifact_owner(
            manifest_ref.artifact_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            writer="test_shared_artifact_tenant_ownership",
        )


def test_shared_cas_artifact_is_accessible_to_each_owner_and_denied_to_others(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cas_root = tmp_path / "cas"
    run_root = tmp_path / "runs"
    run_root.mkdir()
    store_a = FileSystemCAS(cas_root, tenant_id=TENANT_A, cell_id=CELL_A)
    store_b = FileSystemCAS(cas_root, tenant_id=TENANT_B, cell_id=CELL_B)
    store_c = FileSystemCAS(cas_root, tenant_id=TENANT_C, cell_id="cell-shared-c")

    with tenant_scope(None, tenant_id=TENANT_A, cell_id=CELL_A):
        registry_a = _put_json(store_a, {"registry": "shared"}, kind="core.registry_bundle")
        root_a = _put_json(store_a, {"shared": "same-bytes"}, kind="test.shared_root")
    with tenant_scope(None, tenant_id=TENANT_B, cell_id=CELL_B):
        registry_b = _put_json(store_b, {"registry": "shared"}, kind="core.registry_bundle")
        root_b = _put_json(store_b, {"shared": "same-bytes"}, kind="test.shared_root")
    assert root_a.artifact_id == root_b.artifact_id

    _create_owned_run(
        store_a,
        run_root=run_root,
        registry_ref=registry_a,
        root_ref=root_a,
        tenant_id=TENANT_A,
        cell_id=CELL_A,
        run_id="R_shared_a",
    )
    _create_owned_run(
        store_b,
        run_root=run_root,
        registry_ref=registry_b,
        root_ref=root_b,
        tenant_id=TENANT_B,
        cell_id=CELL_B,
        run_id="R_shared_b",
    )
    # The catalog reader is the runtime's unscoped read view: it must inspect
    # manifests from each tenant to assemble membership. Request-side access
    # still uses each tenant/cell-bound store below.
    index_store = FileSystemCAS(cas_root)
    run_index = RunIndexService(store=index_store, core_runs_root=run_root, max_cached_runs=1)
    shared_id = str(root_a.artifact_id)
    assert run_index.get_artifact_tenants(shared_id) == frozenset({TENANT_A, TENANT_B})
    assert run_index.get_artifact_tenant(shared_id) is None

    monkeypatch.setattr(dependencies, "_record_tenant_ownership_denial", lambda *_a, **_k: None)
    context = SimpleNamespace(
        run_index=run_index,
        allow_unscoped_artifacts=True,
        store=store_a,
    )
    from dataclasses import replace

    indexed = run_index.get_run("R_shared_a")
    local = _request_for(TENANT_A, CELL_A)
    dependencies.enforce_run_tenant_access(local, ctx=context, run=indexed)
    unscoped = replace(indexed, details=indexed.details.model_copy(update={"cell_id": None}))
    with pytest.raises(RuntimeHTTPError) as missing_run_cell:
        dependencies.enforce_run_tenant_access(local, ctx=context, run=unscoped)
    assert missing_run_cell.value.status_code == 403
    assert missing_run_cell.value.code == "run_cell_unscoped"
    assert run_index.get_owned_artifact_refs(
        root_a.artifact_id,
        tenant_id=TENANT_A,
        cell_id=CELL_A,
    ) == (root_a,)
    assert run_index.get_owned_artifact_refs(
        root_b.artifact_id,
        tenant_id=TENANT_B,
        cell_id=CELL_B,
    ) == (root_b,)
    assert not run_index.get_owned_artifact_refs(
        root_b.artifact_id,
        tenant_id=TENANT_B,
        cell_id="cell-shared-wrong",
    )
    for tenant_id, cell_id, store in (
        (TENANT_A, CELL_A, store_a),
        (TENANT_B, CELL_B, store_b),
    ):
        selected_ref = root_a if tenant_id == TENANT_A else root_b
        request = _request_for(tenant_id, cell_id)
        scoped_context = SimpleNamespace(
            run_index=run_index,
            allow_unscoped_artifacts=True,
            store=store,
        )
        assert (
            dependencies.enforce_artifact_tenant_access(
                request,
                ctx=scoped_context,
                artifact_id=root_a.artifact_id,
                selected_manifest_profile_sha256=selected_ref.manifest_profile_sha256,
            )
            == tenant_id
        )
        assert (
            dependencies.enforce_artifact_tenant_access(
                request,
                ctx=scoped_context,
                artifact_id=root_a.artifact_id,
                selected_manifest_profile_sha256=selected_ref.manifest_profile_sha256,
                profile_source="lineage",
            )
            == tenant_id
        )
        scope = request.state.access_scope
        assert resource_binding._resolve_owned_artifact(
            scoped_context,
            scope,
            shared_id,
            manifest_profile_sha256=selected_ref.manifest_profile_sha256,
        ) == (shared_id, tenant_id)
        reopened_store = FileSystemCAS(cas_root, tenant_id=tenant_id, cell_id=cell_id)
        assert reopened_store.has_manifest_view(
            selected_ref.artifact_id,
            selected_ref.manifest_profile_sha256,
        )
        assert reopened_store.get_bytes(selected_ref) == b'{"shared":"same-bytes"}'

    with pytest.raises(RuntimeHTTPError) as wrong_exact_profile:
        dependencies.enforce_artifact_tenant_access(
            _request_for(TENANT_A, CELL_A, manifest_profile_sha256="sha256:" + "0" * 64),
            ctx=SimpleNamespace(run_index=run_index, store=store_a),
            artifact_id=root_a.artifact_id,
            selected_manifest_profile_sha256="sha256:" + "0" * 64,
        )
    assert wrong_exact_profile.value.status_code == 404
    assert wrong_exact_profile.value.code == "artifact_manifest_profile_not_found"
    assert (
        dependencies.enforce_artifact_tenant_access(
            _request_for(TENANT_A, CELL_A, manifest_profile_sha256="sha256:" + "0" * 64),
            ctx=SimpleNamespace(run_index=run_index, store=store_a),
            artifact_id=root_a.artifact_id,
            selected_manifest_profile_sha256=None,
        )
        == TENANT_A
    )

    third_party_scope = RuntimeAccessScope.for_service(
        tenant_id=TENANT_C,
        cell_id="cell-shared-c",
        spiffe_id=f"spiffe://tests/{TENANT_C}",
    )
    third_party_request = _request_for(TENANT_C, "cell-shared-c")
    with pytest.raises(RuntimeHTTPError) as rejected:
        dependencies.enforce_artifact_tenant_access(
            third_party_request,
            ctx=context,
            artifact_id=root_a.artifact_id,
        )
    assert rejected.value.status_code == 403
    assert rejected.value.code == "artifact_tenant_mismatch"

    with pytest.raises(RuntimeHTTPError) as binding_rejected:
        resource_binding._resolve_owned_artifact(
            SimpleNamespace(run_index=run_index, store=store_c),
            third_party_scope,
            shared_id,
        )
    assert binding_rejected.value.status_code == 403
    assert binding_rejected.value.code == "authorization_binding_artifact_tenant_mismatch"

    wrong_cell_store = FileSystemCAS(cas_root, tenant_id=TENANT_B, cell_id="cell-wrong")
    with pytest.raises(RuntimeHTTPError) as cell_rejected:
        resource_binding._resolve_owned_artifact(
            SimpleNamespace(run_index=run_index, store=wrong_cell_store),
            RuntimeAccessScope.for_service(
                tenant_id=TENANT_B,
                cell_id="cell-wrong",
                spiffe_id=f"spiffe://tests/{TENANT_B}/wrong-cell",
            ),
            shared_id,
        )
    assert cell_rejected.value.status_code == 403

    # A fresh request cannot reuse the B view after the run that admitted B is gone.
    shutil.rmtree(run_root / "R_shared_b")
    run_index.refresh(force=True)
    stale_request = _request_for(TENANT_B, CELL_B)
    with pytest.raises(RuntimeHTTPError) as stale_reader:
        dependencies.enforce_artifact_tenant_access(
            stale_request,
            ctx=SimpleNamespace(run_index=run_index, store=store_b),
            artifact_id=root_b.artifact_id,
        )
    assert stale_reader.value.status_code == 403
    assert stale_reader.value.code == "artifact_tenant_mismatch"
    with pytest.raises(RuntimeHTTPError) as stale_exact_reader:
        dependencies.enforce_artifact_tenant_access(
            _request_for(TENANT_B, CELL_B),
            ctx=SimpleNamespace(run_index=run_index, store=store_b),
            artifact_id=root_b.artifact_id,
            selected_manifest_profile_sha256=root_b.manifest_profile_sha256,
            profile_source="lineage",
        )
    assert stale_exact_reader.value.status_code == 403


def test_exact_shared_view_grant_allows_only_the_admitted_reader_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cas_root = tmp_path / "cas"
    run_root = tmp_path / "runs"
    run_root.mkdir()
    owner_store = FileSystemCAS(cas_root, tenant_id=TENANT_A, cell_id=CELL_A)
    reader_store = FileSystemCAS(cas_root, tenant_id=TENANT_B, cell_id=CELL_A)
    with tenant_scope(None, tenant_id=TENANT_A, cell_id=CELL_A):
        registry_ref = _put_json(
            owner_store, {"registry": "shared-grant"}, kind="core.registry_bundle"
        )
        granted_ref = _put_json(
            owner_store,
            {"shared": "one exact profile"},
            kind="test.shared_reader.granted",
        )
        ungranted_ref = _put_json(
            owner_store,
            {"shared": "one exact profile"},
            kind="test.shared_reader.ungranted",
        )
    assert granted_ref.artifact_id == ungranted_ref.artifact_id
    _create_owned_run(
        owner_store,
        run_root=run_root,
        registry_ref=registry_ref,
        root_ref=granted_ref,
        tenant_id=TENANT_A,
        cell_id=CELL_A,
        run_id="R_shared_grant_owner",
    )

    reader_store._ownership_index.record_blob_reader(
        granted_ref.artifact_id,
        tenant_id=TENANT_B,
        cell_id=CELL_A,
        writer="test_exact_shared_view_grant",
    )
    reader_store._ownership_index.record_view_owner(
        granted_ref.artifact_id,
        granted_ref.manifest_profile_sha256,
        tenant_id=TENANT_B,
        cell_id=CELL_A,
        writer="test_exact_shared_view_grant",
    )
    run_index = RunIndexService(
        store=FileSystemCAS(cas_root),
        core_runs_root=run_root,
        max_cached_runs=1,
    )
    run_index.refresh(force=True)
    assert run_index.get_artifact_tenants(str(granted_ref.artifact_id)) == frozenset({TENANT_A})
    unsupported_view_store = SimpleNamespace(
        has=lambda *_args: pytest.fail("scoped profile authorization must not call store.has")
    )
    run_backed_context = SimpleNamespace(run_index=run_index, store=unsupported_view_store)
    assert dependencies._has_scoped_artifact_view(
        run_backed_context,
        granted_ref.artifact_id,
        tenant_id=TENANT_A,
        cell_id=CELL_A,
        manifest_profile_sha256=granted_ref.manifest_profile_sha256,
    )
    assert not dependencies._has_scoped_artifact_view(
        run_backed_context,
        granted_ref.artifact_id,
        tenant_id=TENANT_A,
        cell_id=CELL_A,
        manifest_profile_sha256=ungranted_ref.manifest_profile_sha256,
    )
    context = SimpleNamespace(
        run_index=run_index, store=reader_store, allow_unscoped_artifacts=False
    )
    monkeypatch.setattr(dependencies, "_record_tenant_ownership_denial", lambda *_a, **_k: None)

    request = _request_for(
        TENANT_B,
        CELL_A,
        manifest_profile_sha256=granted_ref.manifest_profile_sha256,
    )
    assert (
        dependencies.enforce_artifact_tenant_access(
            request,
            ctx=context,
            artifact_id=granted_ref.artifact_id,
            selected_manifest_profile_sha256=granted_ref.manifest_profile_sha256,
        )
        == TENANT_B
    )
    draft_profile_request = _request_for(
        TENANT_B,
        CELL_A,
        manifest_profile_sha256=ungranted_ref.manifest_profile_sha256,
    )
    assert (
        dependencies.enforce_artifact_tenant_access(
            draft_profile_request,
            ctx=context,
            artifact_id=granted_ref.artifact_id,
            selected_manifest_profile_sha256=granted_ref.manifest_profile_sha256,
        )
        == TENANT_B
    )
    with pytest.raises(RuntimeHTTPError) as unindexed_lineage_grant:
        dependencies.enforce_artifact_tenant_access(
            draft_profile_request,
            ctx=context,
            artifact_id=granted_ref.artifact_id,
            selected_manifest_profile_sha256=granted_ref.manifest_profile_sha256,
            profile_source="lineage",
        )
    assert unindexed_lineage_grant.value.status_code == 403
    with pytest.raises(RuntimeHTTPError) as wrong_explicit_source_profile:
        dependencies.enforce_artifact_tenant_access(
            request,
            ctx=context,
            artifact_id=granted_ref.artifact_id,
            selected_manifest_profile_sha256=ungranted_ref.manifest_profile_sha256,
        )
    assert wrong_explicit_source_profile.value.status_code == 403
    assert wrong_explicit_source_profile.value.code == "artifact_tenant_mismatch"
    assert resource_binding._resolve_owned_artifact(
        context,
        request.state.access_scope,
        str(granted_ref.artifact_id),
        manifest_profile_sha256=granted_ref.manifest_profile_sha256,
    ) == (str(granted_ref.artifact_id), TENANT_B)
    assert reader_store.get_bytes(granted_ref) == b'{"shared":"one exact profile"}'

    with pytest.raises(RuntimeHTTPError) as missing_profile:
        dependencies.enforce_artifact_tenant_access(
            _request_for(TENANT_B, CELL_A),
            ctx=context,
            artifact_id=granted_ref.artifact_id,
        )
    assert missing_profile.value.status_code == 403

    store_c = FileSystemCAS(cas_root, tenant_id=TENANT_C, cell_id="cell-shared-c")
    wrong_cell_store = FileSystemCAS(
        cas_root,
        tenant_id=TENANT_B,
        cell_id="cell-shared-wrong",
    )

    for denied_profile, denied_tenant, denied_cell, denied_store in (
        (ungranted_ref.manifest_profile_sha256, TENANT_B, CELL_A, reader_store),
        (granted_ref.manifest_profile_sha256, TENANT_C, "cell-shared-c", store_c),
        (granted_ref.manifest_profile_sha256, TENANT_B, "cell-shared-wrong", wrong_cell_store),
    ):
        denied_context = SimpleNamespace(
            run_index=run_index,
            store=denied_store,
            allow_unscoped_artifacts=False,
        )
        denied_request = _request_for(
            denied_tenant,
            denied_cell,
            manifest_profile_sha256=denied_profile,
        )
        with pytest.raises(RuntimeHTTPError) as denied:
            dependencies.enforce_artifact_tenant_access(
                denied_request,
                ctx=denied_context,
                artifact_id=granted_ref.artifact_id,
            )
        assert denied.value.status_code == 403
        with pytest.raises(RuntimeHTTPError) as denied_binding:
            resource_binding._resolve_owned_artifact(
                denied_context,
                denied_request.state.access_scope,
                str(granted_ref.artifact_id),
                manifest_profile_sha256=denied_profile,
            )
        assert denied_binding.value.status_code == 403


def test_shared_cas_scopes_exact_views_and_default_inventory(tmp_path: Path) -> None:
    root = tmp_path / "cas"
    store = FileSystemCAS(root).with_ambient_ownership_enforcement()
    payload = {"shared": "same canonical bytes"}
    scopes = (
        (TENANT_A, CELL_A, "test.shared_view.cell_a_tenant_a"),
        (TENANT_B, CELL_A, "test.shared_view.cell_a_tenant_b"),
        (TENANT_A, CELL_B, "test.shared_view.cell_b_tenant_a"),
    )
    selected_refs = {}
    default_refs = {}
    for tenant_id, cell_id, kind in scopes:
        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
            selected_refs[(tenant_id, cell_id)] = _put_json(store, payload, kind=kind)
            default_refs[(tenant_id, cell_id)] = store.put_bytes(
                f"private:{tenant_id}:{cell_id}".encode(),
                PutOptions(
                    kind=f"test.private.{tenant_id}.{cell_id}",
                    media_type="application/octet-stream",
                ),
            )

    refs = tuple(selected_refs.values())
    assert len({str(ref.artifact_id) for ref in refs}) == 1
    assert len({ref.manifest_profile_sha256 for ref in refs}) == len(refs)
    from polisyos.core.canon.canon_json import to_canonical_bytes

    expected_bytes = to_canonical_bytes(payload)

    for (tenant_id, cell_id), selected_ref in selected_refs.items():
        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
            assert store.get_bytes(selected_ref) == expected_bytes
            inventory = store.artifact_inventory_snapshot(selected_ref.artifact_id)
            assert inventory.verdict == "pass"
            visible_kinds = {entry.manifest.kind for entry in inventory.entries}
            assert visible_kinds == {selected_ref.kind}
            visible_ids = {str(artifact_id) for artifact_id in store.iter_artifact_ids()}
            assert str(default_refs[(tenant_id, cell_id)].artifact_id) in visible_ids
            for other_scope, other_ref in selected_refs.items():
                if other_scope != (tenant_id, cell_id):
                    with pytest.raises(ArtifactOwnershipError):
                        store.get_bytes(other_ref)
                    assert other_ref.kind not in visible_kinds
            foreign_default_ids = {
                str(ref.artifact_id)
                for other_scope, ref in default_refs.items()
                if other_scope != (tenant_id, cell_id)
            }
            assert foreign_default_ids.isdisjoint(visible_ids)

    assert store.iter_artifact_ids() == []
    with pytest.raises(ArtifactOwnershipError):
        store.get_bytes(refs[0])


def test_authenticated_scope_without_a_cell_fails_closed() -> None:
    request = _request_for(TENANT_A, CELL_A)
    request.state.access_scope = RuntimeAccessScope.for_service(
        tenant_id=TENANT_A,
        cell_id=None,
        spiffe_id=f"spiffe://tests/{TENANT_A}/no-cell",
    )
    with pytest.raises(RuntimeHTTPError) as missing_cell:
        dependencies.require_access_cell_id(request)
    assert missing_cell.value.status_code == 403
    assert missing_cell.value.code == "missing_cell_scope"

    request.state.access_scope = None
    with pytest.raises(RuntimeHTTPError) as missing_scope:
        dependencies.require_access_cell_id(request)
    assert missing_scope.value.status_code == 401
    assert missing_scope.value.code == "missing_access_scope"


def test_http_run_and_artifact_reads_are_bound_to_tenant_and_routed_cell(
    runtime_api_env,
) -> None:
    from polisyos.core.security.cell import CellSpec, CellTier
    from polisyos.core.security.tenant_context import tenant_scope
    from tests.unit.runtime.http.test_runtime_api_authz import (
        _AllowOPA,
        _build_secure_client,
        _claims,
        _fixture_bearer,
    )

    cas_root = runtime_api_env["cas_root"]
    assert isinstance(cas_root, Path)
    run_root = cas_root / "runs"
    run_root.mkdir(exist_ok=True)
    tenant_a = str(runtime_api_env["tenant_a"])
    tenant_b = str(runtime_api_env["tenant_b"])
    cell_a = CellSpec(tier=CellTier.SHARED, region="us-gov-west-1")
    cell_b = CellSpec(tier=CellTier.SHARED, region="us-gov-west-1")
    store_a = FileSystemCAS(cas_root, tenant_id=tenant_a, cell_id=cell_a.cell_id)
    store_b = FileSystemCAS(cas_root, tenant_id=tenant_b, cell_id=cell_a.cell_id)
    store_a_cell_b = FileSystemCAS(cas_root, tenant_id=tenant_a, cell_id=cell_b.cell_id)
    from tests._helpers.runtime_http import _with_runtime_fixture_authority

    shared_payload = _with_runtime_fixture_authority(
        {"http_scope": "identical bytes for all three scopes"}
    )

    def seed_run(
        store: FileSystemCAS,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        kind: str,
    ) -> ArtifactRef:
        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
            registry_ref = _put_json(
                store,
                {"tenant_id": tenant_id, "cell_id": cell_id},
                kind="core.registry_bundle",
            )
            root_ref = _put_json(store, shared_payload, kind=kind)
        _create_owned_run(
            store,
            run_root=run_root,
            registry_ref=registry_ref,
            root_ref=root_ref,
            tenant_id=tenant_id,
            cell_id=cell_id,
            run_id=run_id,
        )
        return root_ref

    run_a_one = "R_isolation_a_cell_a_one"
    run_a_two = "R_isolation_a_cell_a_two"
    run_b_one = "R_isolation_b_cell_a_one"
    run_a_cell_b = "R_isolation_a_cell_b_one"
    root_a_one = seed_run(
        store_a,
        tenant_id=tenant_a,
        cell_id=cell_a.cell_id,
        run_id=run_a_one,
        kind="test.http.shared_view.a_cell_a_one",
    )
    root_a_two = seed_run(
        store_a,
        tenant_id=tenant_a,
        cell_id=cell_a.cell_id,
        run_id=run_a_two,
        kind="test.http.shared_view.a_cell_a_two",
    )
    root_b_one = seed_run(
        store_b,
        tenant_id=tenant_b,
        cell_id=cell_a.cell_id,
        run_id=run_b_one,
        kind="test.http.shared_view.b_cell_a",
    )
    root_a_other_cell = seed_run(
        store_a_cell_b,
        tenant_id=tenant_a,
        cell_id=cell_b.cell_id,
        run_id=run_a_cell_b,
        kind="test.http.shared_view.a_cell_b",
    )
    with tenant_scope(None, tenant_id=tenant_a, cell_id=cell_a.cell_id):
        shared_reader_ref = _put_json(
            store_a,
            shared_payload,
            kind="test.http.shared_view.a_exact_reader_grant",
        )
    shared_refs = (root_a_one, root_a_two, root_b_one, root_a_other_cell, shared_reader_ref)
    assert len({str(ref.artifact_id) for ref in shared_refs}) == 1
    assert len({ref.manifest_profile_sha256 for ref in shared_refs}) == len(shared_refs)
    shared_reader_store = FileSystemCAS(cas_root).for_tenant(tenant_b, cell_a.cell_id)
    shared_reader_store._ownership_index.record_blob_reader(
        shared_reader_ref.artifact_id,
        tenant_id=tenant_b,
        cell_id=cell_a.cell_id,
        writer="test_http_exact_shared_view_grant",
    )
    shared_reader_store._ownership_index.record_view_owner(
        shared_reader_ref.artifact_id,
        shared_reader_ref.manifest_profile_sha256,
        tenant_id=tenant_b,
        cell_id=cell_a.cell_id,
        writer="test_http_exact_shared_view_grant",
    )

    token_a = _fixture_bearer("isolated-tenant-a-cell-a")
    token_b = _fixture_bearer("isolated-tenant-b-cell-a")
    token_a_without_cell_claim = _fixture_bearer("isolated-tenant-a-no-cell-claim")
    token_a_wrong_cell = _fixture_bearer("isolated-tenant-a-wrong-cell-claim")
    client_a, _, _ = _build_secure_client(
        runtime_api_env,
        opa_client=_AllowOPA(),
        claims_by_token={
            token_a: _claims(tenant_id=tenant_a, cell_id=cell_a.cell_id, jti="isolated-a-cell-a"),
            token_b: _claims(tenant_id=tenant_b, cell_id=cell_a.cell_id, jti="isolated-b-cell-a"),
            token_a_without_cell_claim: _claims(
                tenant_id=tenant_a,
                cell_id=cell_a.cell_id,
                jti="isolated-a-no-cell",
            ).model_copy(update={"cell_id": None}),
            token_a_wrong_cell: _claims(
                tenant_id=tenant_a,
                cell_id=cell_b.cell_id,
                jti="isolated-a-wrong-cell",
            ),
        },
        raise_server_exceptions=False,
        cell_spec=cell_a,
    )
    token_a_cell_b = _fixture_bearer("isolated-tenant-a-cell-b")
    client_a_cell_b, _, _ = _build_secure_client(
        runtime_api_env,
        opa_client=_AllowOPA(),
        claims_by_token={
            token_a_cell_b: _claims(
                tenant_id=tenant_a,
                cell_id=cell_b.cell_id,
                jti="isolated-a-cell-b",
            )
        },
        raise_server_exceptions=False,
        cell_spec=cell_b,
    )

    headers_a = {"Authorization": f"Bearer {token_a}"}
    headers_b = {"Authorization": f"Bearer {token_b}"}
    with client_a, client_a_cell_b:
        listed_a = client_a.get("/api/v1/runs", headers=headers_a, params={"limit": 200})
        listed_b = client_a.get("/api/v1/runs", headers=headers_b, params={"limit": 200})
        assert listed_a.status_code == 200, listed_a.text
        assert listed_b.status_code == 200, listed_b.text
        assert {row["run_id"] for row in listed_a.json()["runs"]} == {run_a_one, run_a_two}
        assert {row["run_id"] for row in listed_b.json()["runs"]} == {run_b_one}
        candidate_response = client_a.get(
            f"/api/v1/runs/{run_a_one}/compare-candidates", headers=headers_a
        )
        assert candidate_response.status_code == 200, candidate_response.text
        assert {item["run_id"] for item in candidate_response.json()["candidates"]} == {run_a_two}

        untrusted_selection = client_a.get(
            "/api/v1/runs",
            headers=headers_a,
            params={"limit": 200, "tenant_id": tenant_b, "cell_id": cell_b.cell_id},
        )
        assert untrusted_selection.status_code == 200, untrusted_selection.text
        assert {row["run_id"] for row in untrusted_selection.json()["runs"]} == {
            run_a_one,
            run_a_two,
        }
        unsigned_tenant_selection = client_a.get(
            "/api/v1/runs",
            headers={**headers_a, "X-Tenant-ID": tenant_b},
        )
        assert unsigned_tenant_selection.status_code == 403
        assert unsigned_tenant_selection.json()["code"] == "tenant_binding_mismatch"

        wrong_tenant_run = client_a.get(f"/api/v1/runs/{run_a_one}/agents", headers=headers_b)
        assert wrong_tenant_run.status_code == 403
        assert wrong_tenant_run.json()["code"] == "run_tenant_mismatch"
        wrong_cell_run = client_a_cell_b.get(
            f"/api/v1/runs/{run_a_one}/agents",
            headers={"Authorization": f"Bearer {token_a_cell_b}"},
        )
        assert wrong_cell_run.status_code == 403
        assert wrong_cell_run.json()["code"] == "run_cell_mismatch"
        own_other_cell = client_a_cell_b.get(
            "/api/v1/runs",
            headers={"Authorization": f"Bearer {token_a_cell_b}"},
            params={"limit": 200},
        )
        assert own_other_cell.status_code == 200, own_other_cell.text
        assert {row["run_id"] for row in own_other_cell.json()["runs"]} == {run_a_cell_b}

        profile_a = client_a.get(
            f"/api/v1/artifacts/{root_a_one.artifact_id}",
            headers=headers_a,
            params={"manifest_profile_sha256": root_a_one.manifest_profile_sha256},
        )
        profile_b = client_a.get(
            f"/api/v1/artifacts/{root_b_one.artifact_id}",
            headers=headers_b,
            params={"manifest_profile_sha256": root_b_one.manifest_profile_sha256},
        )
        assert profile_a.status_code == 200, profile_a.text
        assert profile_b.status_code == 200, profile_b.text
        assert profile_a.json()["artifact"]["manifest_profile_sha256"] == (
            root_a_one.manifest_profile_sha256
        )
        assert profile_b.json()["artifact"]["manifest_profile_sha256"] == (
            root_b_one.manifest_profile_sha256
        )
        shared_reader_profile = client_a.get(
            f"/api/v1/artifacts/{shared_reader_ref.artifact_id}",
            headers=headers_b,
            params={"manifest_profile_sha256": shared_reader_ref.manifest_profile_sha256},
        )
        assert shared_reader_profile.status_code == 200, shared_reader_profile.text
        assert shared_reader_profile.json()["artifact"]["manifest_profile_sha256"] == (
            shared_reader_ref.manifest_profile_sha256
        )
        unqualified_shared_reader_profile = client_a.get(
            f"/api/v1/artifacts/{shared_reader_ref.artifact_id}",
            headers=headers_b,
        )
        assert unqualified_shared_reader_profile.status_code == 404, (
            unqualified_shared_reader_profile.text
        )
        assert unqualified_shared_reader_profile.json()["code"] == (
            "artifact_manifest_profile_not_found"
        )
        unqualified_profile_b = client_a.get(
            f"/api/v1/artifacts/{root_b_one.artifact_id}",
            headers=headers_b,
        )
        assert unqualified_profile_b.status_code == 404, unqualified_profile_b.text
        assert unqualified_profile_b.json()["code"] == "artifact_manifest_profile_not_found"
        malformed_profile_selection = client_a.get(
            f"/api/v1/artifacts/{root_a_one.artifact_id}",
            headers=headers_a,
            params=[
                ("manifest_profile_sha256", root_a_one.manifest_profile_sha256),
                ("manifest_profile_sha256", root_a_one.manifest_profile_sha256),
            ],
        )
        assert malformed_profile_selection.status_code == 400, malformed_profile_selection.text
        assert malformed_profile_selection.json()["code"] == "ambiguous_manifest_profile_selector"
        from polisyos.core.canon.canon_json import to_canonical_bytes

        raw_a = client_a.get(
            f"/api/v1/artifacts/{root_a_one.artifact_id}/content",
            headers={**headers_a, "Accept": "application/octet-stream"},
            params={"manifest_profile_sha256": root_a_one.manifest_profile_sha256},
        )
        raw_b = client_a.get(
            f"/api/v1/artifacts/{root_b_one.artifact_id}/content",
            headers={**headers_b, "Accept": "application/octet-stream"},
            params={"manifest_profile_sha256": root_b_one.manifest_profile_sha256},
        )
        assert raw_a.status_code == 200, raw_a.text
        assert raw_b.status_code == 200, raw_b.text
        assert raw_a.content == to_canonical_bytes(shared_payload)
        assert raw_b.content == to_canonical_bytes(shared_payload)
        raw_shared_reader = client_a.get(
            f"/api/v1/artifacts/{shared_reader_ref.artifact_id}/content",
            headers={**headers_b, "Accept": "application/octet-stream"},
            params={"manifest_profile_sha256": shared_reader_ref.manifest_profile_sha256},
        )
        assert raw_shared_reader.status_code == 200, raw_shared_reader.text
        assert raw_shared_reader.content == to_canonical_bytes(shared_payload)
        denied_same_cell_bytes = client_a.get(
            f"/api/v1/artifacts/{root_a_one.artifact_id}/content",
            headers={**headers_b, "Accept": "application/octet-stream"},
            params={"manifest_profile_sha256": root_a_one.manifest_profile_sha256},
        )
        denied_other_cell_bytes = client_a_cell_b.get(
            f"/api/v1/artifacts/{root_a_one.artifact_id}/content",
            headers={
                "Authorization": f"Bearer {token_a_cell_b}",
                "Accept": "application/octet-stream",
            },
            params={"manifest_profile_sha256": root_a_one.manifest_profile_sha256},
        )
        assert denied_same_cell_bytes.status_code == 404
        assert denied_same_cell_bytes.json()["code"] == "artifact_manifest_profile_not_found"
        assert denied_other_cell_bytes.status_code == 404
        assert denied_other_cell_bytes.json()["code"] == "artifact_manifest_profile_not_found"
        denied_other_cell_shared_reader = client_a_cell_b.get(
            f"/api/v1/artifacts/{shared_reader_ref.artifact_id}/content",
            headers={
                "Authorization": f"Bearer {token_a_cell_b}",
                "Accept": "application/octet-stream",
            },
            params={"manifest_profile_sha256": shared_reader_ref.manifest_profile_sha256},
        )
        assert denied_other_cell_shared_reader.status_code == 404
        assert denied_other_cell_shared_reader.json()["code"] == (
            "artifact_manifest_profile_not_found"
        )
        denied_same_cell_profile = client_a.get(
            f"/api/v1/artifacts/{root_a_one.artifact_id}",
            headers=headers_b,
            params={"manifest_profile_sha256": root_a_one.manifest_profile_sha256},
        )
        denied_other_cell_profile = client_a_cell_b.get(
            f"/api/v1/artifacts/{root_a_one.artifact_id}",
            headers={"Authorization": f"Bearer {token_a_cell_b}"},
            params={"manifest_profile_sha256": root_a_one.manifest_profile_sha256},
        )
        assert denied_same_cell_profile.status_code == 404
        assert denied_same_cell_profile.json()["code"] == "artifact_manifest_profile_not_found"
        assert denied_other_cell_profile.status_code == 404
        assert denied_other_cell_profile.json()["code"] == "artifact_manifest_profile_not_found"

        no_cell_claim = client_a.get(
            "/api/v1/runs",
            headers={"Authorization": f"Bearer {token_a_without_cell_claim}"},
            params={"limit": 200},
        )
        assert no_cell_claim.status_code == 200, no_cell_claim.text
        assert {row["run_id"] for row in no_cell_claim.json()["runs"]} == {
            run_a_one,
            run_a_two,
        }
        untrusted_cell_claim = client_a.get(
            "/api/v1/runs",
            headers={"Authorization": f"Bearer {token_a_wrong_cell}"},
        )
        assert untrusted_cell_claim.status_code == 403
        assert untrusted_cell_claim.json()["code"] == "cell_binding_mismatch"
        missing_scope = client_a.get("/api/v1/runs")
        assert missing_scope.status_code == 401
