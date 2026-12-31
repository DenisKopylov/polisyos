"""Outer-artifact replay witnesses for both N6 source-custody outcomes."""

from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path

import pytest

from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.runtime.http.execution_policy import RuntimeExecutionPolicyResolver
from polisyos.runtime.http.resilience import guard_runtime_cas
from polisyos.runtime.http.services.control import ControlPlaneService
from polisyos.runtime.http.services.control.generation_cycle import (
    COMPILED_RECURSIVE_GENERATION_CYCLE_SCHEMA_VERSION,
    CompiledRecursiveGenerationCycleRun,
)
from polisyos.runtime.quality.acquisition_route_loop import (
    AcquisitionRouteClosureError,
    AcquisitionRouteLoop,
)
from polisyos.runtime.quality.generation_cycle import (
    GENERATION_CYCLE_SCHEMA_VERSION,
    GenerationCycleRun,
)
from polisyos.runtime.quality.generation_source import GenerationSourceRepository
from polisyos.runtime.quality.substrate_registry import (
    CatalogServingSourcePaths,
    CatalogServingSourceSelection,
)
from tests._helpers.candidate_cycle_source_profile import candidate_cycle_catalog_registry_providers
from tests.unit.runtime.http.test_control_service_di import (
    _build_registry_providers,
)
from tests.unit.runtime.quality.test_acquisition_route_loop import _compiled

pytest_plugins = ("tests.unit.runtime.quality.test_generation_cycle",)


@pytest.mark.asyncio
async def test_n6_run_with_source_store_replays_without_false_custody_limit(
    tmp_path: Path,
    n7_complete_catalog_source: tuple[Path, CatalogServingSourcePaths],
) -> None:
    """A store-backed current run remains un-limited across guarded owner replay."""
    source_root, catalog_source = n7_complete_catalog_source
    source_cas = FileSystemCAS(tmp_path / "compiled-source-cas").for_tenant(
        "tenant-a", cell_id="cell-a"
    )
    compiled = await _compiled(
        cas=source_cas,
        source_root=source_root,
        catalog_source=catalog_source,
    )
    leaf_runs = tuple(
        node.cycle_run for node in compiled.recursive_run.leaf_nodes if node.cycle_run is not None
    )
    assert len(leaf_runs) == 1
    produced_run = leaf_runs[0]
    assert produced_run.schema_version == GENERATION_CYCLE_SCHEMA_VERSION
    assert produced_run.source_custody_limitation is None

    await _assert_tenant_owner_replay_and_foreign_refusal(
        compiled=compiled,
        produced_run=produced_run,
        catalog_source=catalog_source,
        tmp_path=tmp_path,
    )


@pytest.mark.asyncio
async def test_source_store_io_failure_stays_limited_after_guarded_owner_replay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    n7_complete_catalog_source: tuple[Path, CatalogServingSourcePaths],
) -> None:
    """A failed CAS-root creation stays typed and tenant-bound through replay."""
    source_root, catalog_source = n7_complete_catalog_source
    blocked_store_root = source_root / ".tmp" / "n6-generation-source-cas"
    assert not blocked_store_root.exists()
    assert not blocked_store_root.is_symlink()
    blocked_store_root.parent.mkdir(parents=True, exist_ok=True)
    blocked_store_root.write_bytes(b"fixture: this path is intentionally a file")
    assert blocked_store_root.is_file()
    assert not blocked_store_root.is_symlink()

    recursive_store = FileSystemCAS(tmp_path / "source-limited-recursive-cas").for_tenant(
        "tenant-a", cell_id="cell-a"
    )
    # N9 requires the parent's real candidate store. Inject one actual I/O
    # failure at N6 repository opening, leaving the store and all later reads
    # intact. The controller must generate the limitation itself.
    attempted: list[Path] = []
    original_init = GenerationSourceRepository.__init__

    def open_repository(repository, store, **kwargs):
        if store is recursive_store and not attempted:
            attempted.append(blocked_store_root)
            blocked_store_root.mkdir(exist_ok=True)
            pytest.fail("the source store path was expected to be a file")
        original_init(repository, store, **kwargs)

    with monkeypatch.context() as opening:
        opening.setattr(GenerationSourceRepository, "__init__", open_repository)
        compiled = await _compiled(
            cas=recursive_store,
            source_root=source_root,
            catalog_source=catalog_source,
        )
    assert attempted == [blocked_store_root]
    leaf_runs = tuple(
        node.cycle_run for node in compiled.recursive_run.leaf_nodes if node.cycle_run is not None
    )
    assert len(leaf_runs) == 1
    produced_run = leaf_runs[0]
    assert produced_run.schema_version == GENERATION_CYCLE_SCHEMA_VERSION
    assert produced_run.source_custody_limitation is not None
    assert produced_run.source_custody_limitation.status == "not_established"
    assert produced_run.source_custody_limitation.reason_code == "source_store_unavailable"

    await _assert_tenant_owner_replay_and_foreign_refusal(
        compiled=compiled,
        produced_run=produced_run,
        catalog_source=catalog_source,
        tmp_path=tmp_path,
    )


async def _assert_tenant_owner_replay_and_foreign_refusal(
    *,
    compiled: CompiledRecursiveGenerationCycleRun,
    produced_run: GenerationCycleRun,
    catalog_source: CatalogServingSourcePaths,
    tmp_path: Path,
) -> None:
    """Persist/reopen through the production owner and deny a foreign tenant."""
    runtime_root = tmp_path / "runtime-cas"
    tenant_store = guard_runtime_cas(
        FileSystemCAS(runtime_root).with_ambient_ownership_enforcement()
    )
    selection = CatalogServingSourceSelection(
        snapshot_root=catalog_source.snapshot_root,
        source_owner_root=catalog_source.source_owner_root,
        catalog_run_profile=catalog_source.catalog_run_profile,
    )
    with ExitStack() as stack:
        stack.callback(tenant_store.close)
        providers = stack.enter_context(
            candidate_cycle_catalog_registry_providers(
                selection, catalog_source, providers=_build_registry_providers()
            )
        )
        service = ControlPlaneService(
            repo_root=catalog_source.repo_root,
            cas_root=runtime_root,
            core_runs_root=runtime_root / "runs",
            artifact_store=tenant_store,
            policy_resolver=RuntimeExecutionPolicyResolver(
                default_profile="dev",
                worker_backend="external",
                state_store_backend="sqlite",
                sqlite_path=str(tmp_path / "control.sqlite3"),
                postgres_dsn=None,
            ),
            registry_providers=providers,
        )
        stack.callback(service.close)
        owner_reader = AcquisitionRouteLoop(
            control_store=service._control_store,
            artifact_store=tenant_store,
            event_log=service._diagnostic_event_log,
            core_source_resolver=(service.resolve_completed_control_job_core_run_source),
            tenant_id="tenant-a",
            cell_id="cell-a",
        )
        expected_kind = "runtime.compiled_recursive_generation_cycle"
        expected_schema = "polisyos.runtime.CompiledRecursiveGenerationCycleRun"

        with tenant_scope(None, tenant_id="tenant-a", cell_id="cell-a"):
            compiled_ref = service._put_json_artifact(
                compiled.model_dump(mode="json"),
                kind=expected_kind,
                schema_name=expected_schema,
            )
            artifact_manifest = tenant_store.get_manifest(compiled_ref)
            assert artifact_manifest.kind == expected_kind
            assert artifact_manifest.artifact_schema is not None
            assert artifact_manifest.artifact_schema.name == expected_schema
            assert artifact_manifest.artifact_schema.version == "1.0"

            # This is the production acquisition-route reader: it rechecks bytes,
            # content address, kind, and schema before the compiled model replays.
            persisted_payload = owner_reader._read_json_artifact(
                compiled_ref,
                expected_kind=expected_kind,
                expected_schema_name=expected_schema,
            )
            replayed = CompiledRecursiveGenerationCycleRun.model_validate(persisted_payload)
            assert replayed.schema_version == (COMPILED_RECURSIVE_GENERATION_CYCLE_SCHEMA_VERSION)
            replayed_leaf_runs = tuple(
                node.cycle_run
                for node in replayed.recursive_run.leaf_nodes
                if node.cycle_run is not None
            )
            assert len(replayed_leaf_runs) == 1
            replayed_run = replayed_leaf_runs[0]
            assert replayed_run == produced_run
            assert replayed_run.schema_version == produced_run.schema_version
            assert replayed_run.source_custody_limitation == (
                produced_run.source_custody_limitation
            )

        foreign_reader = AcquisitionRouteLoop(
            control_store=service._control_store,
            artifact_store=tenant_store,
            event_log=service._diagnostic_event_log,
            core_source_resolver=(service.resolve_completed_control_job_core_run_source),
            tenant_id="tenant-b",
            cell_id="cell-b",
        )
        with tenant_scope(None, tenant_id="tenant-b", cell_id="cell-b"):
            assert tenant_store.has(compiled_ref) is False
            with pytest.raises(
                AcquisitionRouteClosureError,
                match="source_artifact_unverified",
            ):
                foreign_reader._read_json_artifact(
                    compiled_ref,
                    expected_kind=expected_kind,
                    expected_schema_name=expected_schema,
                )
