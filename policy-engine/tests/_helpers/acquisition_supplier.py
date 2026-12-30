"""Native supplier terminal fixture; live HTTP authority has its separate served witness."""

from types import SimpleNamespace

import pytest

from polisyos.core.security.tenant_context import tenant_scope
from polisyos.runtime.http.execution_policy import RuntimePrincipal
from polisyos.runtime.http.services.acquisition_action_service import AcquisitionActionService
from polisyos.runtime.http.services.control_plane_store import ControlJobLeaseLostError
from polisyos.runtime.quality.acquisition_route_loop import persist_world_commit_and_reenter
from tests._helpers.acquisition_chain import make_wdi_port_case
from tests._helpers.acquisition_production import (
    install_fixture_wdi_cost_basis,
    persist_wdi_route,
)
from tests._helpers.catalog_source_admission import _write_substrate_catalog_fixture
from tests._helpers.runtime_http import _build_control_service


async def build_supplier_terminal_case(tmp_path, monkeypatch, *, revised_source: bool = False):
    """Run actual live/epoch/N6/sink owners with an explicitly synthetic decision input."""
    install_fixture_wdi_cost_basis(monkeypatch)
    control = _build_control_service(tmp_path / "control")
    catalog_root = tmp_path / "substrate"
    _write_substrate_catalog_fixture(catalog_root)
    closure, request = await persist_wdi_route(
        control,
        revised_source=revised_source,
        generation_cycle_repo_root=catalog_root,
    )
    case = make_wdi_port_case(tmp_path / "wdi", monkeypatch, control=control, closure=closure)
    quarantined = case.port.execute(closure)
    assert quarantined.disposition == "quarantined_no_growth"
    assert quarantined.admitted_observation_delta == 0
    retained_negative = {
        ref: control._artifact_store.get_bytes(ref) for ref in quarantined.owner_receipt_refs
    }
    before = tuple(case.transport_calls)
    case.appoint_native_policy()
    decision_ref = control._put_json_artifact(
        {"scope": "fixture-only-supplier-custody", "synthetic": True},
        kind="fixture.acquisition_decision",
        schema_name="FixtureAcquisitionDecision",
    )
    sink = control.acquisition_route_sink
    job_id = AcquisitionActionService._job_id(closure, request)
    operation, invocation, intent = AcquisitionActionService._action_tuple(closure, request)
    with tenant_scope(None, tenant_id=closure.tenant_id, cell_id=closure.cell_id):
        queued = control.enqueue_acquisition_job(
            job_id=job_id,
            run_id=closure.run_id,
            payload={
                "tenant_id": closure.tenant_id,
                "cell_id": closure.cell_id,
                "run_id": closure.run_id,
                "route_id": closure.route_id,
                "decision_ref": decision_ref,
                "request": request.model_dump(mode="json"),
                "operation": operation.model_dump(mode="json"),
                "invocation": invocation.model_dump(mode="json"),
                "intent": intent.model_dump(mode="json"),
            },
            principal=RuntimePrincipal(
                subject="fixture-supplier-custodian",
                tenant_id=closure.tenant_id,
                cell_id=closure.cell_id,
                authenticated=True,
                roles=frozenset({"analyst"}),
            ),
        )
    store = control._control_store
    worker_id = "fixture-supplier-worker"
    leased = store.lease_next_job(worker_id=worker_id, lease_seconds=600)
    assert leased is not None and leased.job_id == queued.job_id
    lease = {"job_id": job_id, "worker_id": worker_id, "attempt": leased.attempt}
    with store.job_execution_fence(**lease):
        admission = store.current_execution_job_admission()
        with control._install_execution_scope(admission.scope):
            predecessor = None
            for phase in ("requested", "executing"):
                receipt = AcquisitionActionService._phase_receipt(
                    closure=closure,
                    job_id=job_id,
                    decision_ref=decision_ref,
                    receipt_phase=phase,
                    predecessor_receipt_ref=predecessor,
                    owner_receipt_refs=(),
                )
                predecessor = sink.persist_phase(receipt).receipt_ref
            assert predecessor is not None
            result = case.port.execute(closure, action_phase_ref=predecessor)
            assert result.disposition == "world_committed"
            selected = sink.persist_action_outcome_selection(predecessor, result.owner_receipt_refs)
            assert selected.receipt_phase == "outcome_selected"
    assert tuple(case.transport_calls) == before
    assert all(
        control._artifact_store.get_bytes(ref) == blob for ref, blob in retained_negative.items()
    )
    pending = AcquisitionActionService._phase_receipt(
        closure=closure,
        job_id=job_id,
        decision_ref=decision_ref,
        receipt_phase="world_committed_reentry_pending",
        predecessor_receipt_ref=selected.receipt_ref,
        owner_receipt_refs=result.owner_receipt_refs,
    )
    with pytest.raises(ControlJobLeaseLostError, match="execution identity is not bound"):
        case.port.reenter(closure, result)
    assert sink.get_head(pending) == selected
    with store.job_execution_fence(**lease):
        admission = store.current_execution_job_admission()
        with control._install_execution_scope(admission.scope):
            terminal = persist_world_commit_and_reenter(
                sink=sink,
                pending_receipt=pending,
                reentry=lambda: case.port.reenter(closure, result),
            )
            store.complete_job(job_id=job_id, run_id=closure.run_id)
    return SimpleNamespace(
        control=control,
        closure=closure,
        result=result,
        supplier_receipt_ref=terminal.receipt_ref,
        case=case,
    )
