"""Decision-grade publication shares the epoch owner fence with late batches."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from polisyos.scientist.evidence.claims.head_index import ClaimLedgerHeadResolutionNonReceipt
from polisyos.scientist.publishing.publisher import (
    OutputAudience,
    apply_current_decision_grade_export,
    compile_decision_grade_export,
    persist_decision_grade_export,
)
from tests.integration.scientist.governance.test_epoch_claim_atomicity import (
    _claim_and_epoch_owners,
)
from tests.unit.scientist.orchestration.orchestrator.test_decision_grade_compiler import (
    _TEST_READ_LIMITS,
    _dag,
    _ref,
)


def test_late_epoch_batch_waits_until_export_write_finishes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A batch starting at the CAS write boundary cannot stale a partial export."""
    fixture, service, owner, owner_key, _, _ = _claim_and_epoch_owners(tmp_path)
    current_head = owner.resolve_current(owner_key=owner_key)
    assert not isinstance(current_head, ClaimLedgerHeadResolutionNonReceipt)
    dag_template = _dag()
    research_dag = dag_template.model_copy(
        update={
            "run_id": "epoch-fence",
            "claim_ledger_ref": current_head.statement.ledger_artifact_ref,
            "nodes": [
                node.model_copy(update={"run_id": "epoch-fence"}) for node in dag_template.nodes
            ],
        }
    )
    export = compile_decision_grade_export(
        run_id="epoch-fence",
        audience=OutputAudience.MACHINE,
        research_dag_ref=_ref("fenced-dag", kind="scientist.research_dag"),
        claim_owner=owner,
        claim_owner_key=owner_key,
        research_dag=research_dag,
    )

    put_entered = threading.Event()
    writer_started = threading.Event()
    writer_finished = threading.Event()
    failures: list[BaseException] = []
    original_put_json = fixture.store.put_json

    def admit_late_batch() -> None:
        writer_started.set()
        try:
            service.admit_epoch_validity_batch(
                transition_artifact_ref=fixture.transition_ref,
                requested_query_context_ref=fixture.query_ref,
            )
        except BaseException as error:
            failures.append(error)
        finally:
            writer_finished.set()

    writer = threading.Thread(target=admit_late_batch)

    def fenced_put_json(*args, **kwargs):
        if not put_entered.is_set():
            put_entered.set()
            writer.start()
            assert writer_started.wait(2)
            # The export's store write is already underway, but the batch is
            # held behind the same owner snapshot until that write commits.
            assert not writer_finished.wait(0.1)
        return original_put_json(*args, **kwargs)

    monkeypatch.setattr(fixture.store, "put_json", fenced_put_json)
    export_ref = persist_decision_grade_export(
        fixture.store,
        export,
        claim_owner=owner,
        claim_owner_key=owner_key,
    )

    writer.join(timeout=20)
    assert not writer.is_alive()
    assert writer_finished.is_set()
    assert failures == []
    assert put_entered.is_set()
    with pytest.raises(ValueError):
        apply_current_decision_grade_export(
            fixture.store,
            export_ref,
            audience=OutputAudience.MACHINE,
            claim_owner=owner,
            claim_owner_key=owner_key,
            read_limits=_TEST_READ_LIMITS,
            apply=lambda _selected, _head, _claims: None,
        )
