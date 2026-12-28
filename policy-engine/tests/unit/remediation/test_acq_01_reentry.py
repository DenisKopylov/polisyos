"""Controller boundaries for compiler-selected ACQ-01 measurement routes."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from pathlib import Path

import pytest

from polisyos.runtime.quality.substrate_registry import catalog_serving_source_scope
from tests.unit.remediation import test_acq_01 as acq


def test_acq01_controller_scopes_reentry_to_its_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reject a missing, incompatible or foreign store before the first planner write."""
    with (
        acq._published_macro_context_case(tmp_path, monkeypatch) as (case, route, job),
        catalog_serving_source_scope(route.catalog_source),
    ):
        foreign_root = tmp_path / "foreign"
        foreign = acq.FileSystemCAS(foreign_root)
        original_files = {p for p in foreign_root.rglob("*") if p.is_file()}
        for label, store, reason in (
            # Contract tests provision a scratch source repository when the
            # selected store is missing. It cannot stand in for the job owner.
            ("missing", None, "n7_runtime_store_identity_mismatch"),
            ("unsupported", object(), "n7_compiler_report_persistence_unavailable"),
            ("foreign", foreign, "n7_runtime_store_identity_mismatch"),
        ):
            simulation = acq._WorldBoundSimulation(pending_n5=True)
            controller = acq._build_acq01_real_route_controller(
                case=case,
                route=route,
                simulation=simulation,
                repo_root=route.catalog_source.repo_root,
                artifact_store=store,
                grounding_port=acq._Acq01MacroContextGrounding(case=case, route=route),
                capability_resolver=case.capability_resolver,
                context_owner=job.context_owner,
                verified_scope=job.verified_scope,
            )
            run = asyncio.run(
                controller.run(
                    case.problem,
                    budget_state=acq.BudgetState(
                        limits={"run": acq.BudgetLimit(key="run", max_usd=Decimal("5.0"))}
                    ),
                    max_cycles=1,
                )
            )
            cycle = run.cycles[0]
            assert cycle.counterexample.diagnostic.code == f"n6.acquisition.{reason}", label
            assert cycle.counterexample.routed_to == "acquisition"
            assert not run.acquisition_receipts
            assert simulation.world_refs == [
                case.before_context.world_model_record.world_model_record_id
            ]
            assert controller._cycle_substrate_context == case.before_context
            assert controller._candidate_cycle_context_job_ref is None
            assert {p for p in foreign_root.rglob("*") if p.is_file()} == original_files


def test_n7_acq01_reentry_rebuilds_fresh_context_before_n5_and_n7(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-entry offers the new world to N5 without declaring a simulation result."""
    with acq._published_macro_context_case(tmp_path, monkeypatch) as (case, route, job):
        grounding = acq._Acq01MacroContextGrounding(case=case, route=route)
        simulation = acq._WorldBoundSimulation(pending_n5=True)
        with catalog_serving_source_scope(route.catalog_source):
            controller = acq._published_macro_route_controller(
                case=case,
                route=route,
                job=job,
                simulation=simulation,
                repo_root=route.catalog_source.repo_root,
                grounding=grounding,
            )
            before = controller._candidate_cycle_context_job_ref
            run = asyncio.run(
                controller.run(
                    case.problem,
                    budget_state=acq.BudgetState(
                        limits={"run": acq.BudgetLimit(key="run", max_usd=Decimal("5.0"))}
                    ),
                    max_cycles=1,
                )
            )
        cycle = run.cycles[0]
        assert len(simulation.world_refs) == 2, (
            run.blocked_reason,
            cycle.counterexample.diagnostic.code,
            cycle.voi_decision.next_action,
            len(run.acquisition_receipts),
        )
        after = controller._cycle_substrate_context
        assert run.blocked_reason is None
        assert after is not None
        assert after.content_hash != case.before_context.content_hash
        acq._assert_n7_world_model_record_semantics(
            after.world_model_record, route.world_build.record
        )
        assert simulation.world_refs == [
            case.before_context.world_model_record.world_model_record_id,
            after.world_model_record.world_model_record_id,
        ]
        assert {"grounding_authority", "transport_authority", "promotion_authority"}.issubset(
            after.may_not_use_for
        )
        issued = controller._candidate_cycle_context_job_ref
        assert issued is not None and issued != before
        reopened = job.context_owner.resolve_for_current_job(
            issued,
            problem=case.problem,
            repo_root=route.catalog_source.repo_root,
            verified_nl_job_scope=job.verified_scope,
        )
        assert reopened.context.content_hash == after.content_hash
        assert cycle.grounding.status == "grounding_unavailable"
        assert cycle.simulation.status == "simulation_pending_n5"
        assert cycle.simulation.simulation_result_ref is None
        assert len(run.acquisition_receipts) == 1
        assert run.acquisition_receipts[0]["status"] == "completed_no_results"
