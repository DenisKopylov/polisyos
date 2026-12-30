"""Outer-artifact replay witnesses for both N6 source-custody outcomes."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.pdc import gy_content_hash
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
from polisyos.runtime.quality.design_axes.coupling_composition import (
    derive_recursive_design_graph,
)
from polisyos.runtime.quality.generation_cycle import (
    GENERATION_CYCLE_SCHEMA_VERSION,
    GenerationCycleController,
    GenerationCycleRun,
)
from polisyos.runtime.quality.recursive_generation_cycle import (
    RecursiveCycleBudget,
    RecursiveGenerationCycleController,
)
from polisyos.scientist.orchestration.engine.budget import BudgetLimit, BudgetState
from tests.unit.runtime.http.test_control_service_di import (
    _build_registry_providers,
    _NoOpRetrievalService,
)
from tests.unit.runtime.quality.test_acquisition_route_loop import _compiled
from tests.unit.runtime.quality.test_generation_cycle import (
    _CgfGenerationPort,
    _CostedDataGapValuePort,
    _problem,
)

pytest_plugins = ("tests.unit.runtime.quality.test_generation_cycle",)


@pytest.mark.asyncio
async def test_n6_run_with_source_store_replays_without_false_custody_limit(
    tmp_path: Path,
    n7_complete_catalog_source: tuple[Path, object],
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
        tmp_path=tmp_path,
    )


async def _compiled_after_source_store_io_failure(
    *,
    recursive_store: FileSystemCAS,
    source_root: Path,
    catalog_source: object,
) -> CompiledRecursiveGenerationCycleRun:
    """Run the same compiled path when the real contract-test CAS root is a file."""
    problem = _problem("ds15_costed_closure")
    problem_ref = gy_content_hash(problem.model_dump(mode="json"))
    root_ref = f"design-problem://{problem_ref.removeprefix('sha256:')}"
    graph = derive_recursive_design_graph(
        design_ref=root_ref,
        module_refs=(),
        parent_child_edges=(),
        rule_version_ref="polisyos.runtime.recursive_generation_cycle.v1",
    )
    recursive = RecursiveGenerationCycleController.for_contract_testing(
        repo_root=source_root,
        artifact_store=recursive_store,
        cycle_controller_factory=lambda _node_ref, _problem: GenerationCycleController(
            generation_port=_CgfGenerationPort(target_world_slots=("administrative_tax_receipts",)),
            value_port=_CostedDataGapValuePort(),
            authority_scope="contract_testing",
            artifact_store=None,
            repo_root=source_root,
            catalog_serving_source=catalog_source,
        ),
    )
    recursive_run = await recursive.run(
        graph,
        problems_by_node={root_ref: problem},
        budget_state=BudgetState(limits={"run": BudgetLimit(key="run", max_usd=Decimal("5.0"))}),
        recursive_budget=RecursiveCycleBudget(
            max_depth=0,
            max_nodes=1,
            min_cycles_per_leaf=1,
            max_cycles_per_leaf=1,
        ),
    )
    payload = {
        "schema_version": COMPILED_RECURSIVE_GENERATION_CYCLE_SCHEMA_VERSION,
        "design_problem_ref": problem_ref,
        "design_problem": problem.model_dump(mode="json"),
        "cycle_substrate_context_ref": None,
        "recursive_run": recursive_run.model_dump(mode="json", exclude={"leaf_nodes"}),
    }
    return CompiledRecursiveGenerationCycleRun.model_validate(
        {**payload, "content_hash": gy_content_hash(payload)}
    )


@pytest.mark.asyncio
async def test_source_store_io_failure_stays_limited_after_guarded_owner_replay(
    tmp_path: Path,
    n7_complete_catalog_source: tuple[Path, object],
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
    compiled = await _compiled_after_source_store_io_failure(
        recursive_store=recursive_store,
        source_root=source_root,
        catalog_source=catalog_source,
    )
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
        tmp_path=tmp_path,
    )


async def _assert_tenant_owner_replay_and_foreign_refusal(
    *,
    compiled: CompiledRecursiveGenerationCycleRun,
    produced_run: GenerationCycleRun,
    tmp_path: Path,
) -> None:
    """Persist/reopen through the production owner and deny a foreign tenant."""
    runtime_root = tmp_path / "runtime-cas"
    tenant_store = guard_runtime_cas(
        FileSystemCAS(runtime_root).with_ambient_ownership_enforcement()
    )
    service = ControlPlaneService(
        cas_root=runtime_root,
        core_runs_root=runtime_root / "runs",
        artifact_store=tenant_store,
        retrieval_service=_NoOpRetrievalService(),
        policy_resolver=RuntimeExecutionPolicyResolver(
            default_profile="dev",
            worker_backend="external",
            state_store_backend="sqlite",
            sqlite_path=str(tmp_path / "control.sqlite3"),
            postgres_dsn=None,
        ),
        registry_providers=_build_registry_providers(),
    )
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

    try:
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
    finally:
        service.close()
        tenant_store.close()
