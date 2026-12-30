"""Prove a fresh singleton replay binds the actual native mask and state snapshots."""

from __future__ import annotations

from typing import Any

import numpy as np
import pytest
from pydantic import ValidationError

from polisyos.core.artifacts import artifact_ref_identity_key
from polisyos.core.contracts import ExecuteRequest
from polisyos.foundry.execute import (
    admit_execution_source,
    create_program_graph_actuation_selection,
    load_state_snapshot,
    recompute_single_actuation_rows,
    state_snapshot_value_projection,
)
from polisyos.runtime.quality.design_axes import executed_composition as owner
from polisyos.runtime.quality.policy_package import _basis
from tests._helpers.policy_package import PackageCase, build_policy_package_case

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def policy_case(tmp_path_factory: pytest.TempPathFactory) -> PackageCase:
    """Build one selected native policy search for the focused replay checks."""
    return build_policy_package_case(tmp_path_factory.mktemp("single-actuation"))


def _request(case: PackageCase, selected: tuple[str, ...]) -> ExecuteRequest:
    """Build a fresh exact selection from the admitted package source."""
    package_request = case.requests["capacity_clash"]
    basis = _basis(case.store, package_request, case.trust)
    selection = create_program_graph_actuation_selection(
        case.store,
        program_ref=basis.source.program_graph_ref,
        exec_plan_ref=basis.source.exec_plan_ref,
        selected_intervention_ids=selected,
    )
    return ExecuteRequest.model_validate(
        {
            **basis.source.request.model_dump(mode="python"),
            "schema_version": "1.1",
            "actuation_selection_ref": selection,
        }
    )


def test_recompute_single_actuation_binds_nonempty_native_rows_and_rejects_tampering(
    policy_case: PackageCase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A singleton proof follows the actual call and fails if its observer mask drifts."""
    request = _request(policy_case, ("a",))
    candidate_ref = policy_case.requests["capacity_clash"].candidate_id
    composition_ref, proof = owner.recompute_single_actuation(
        policy_case.store, request, candidate_ref=candidate_ref
    )

    assert type(proof) is owner.SingleActuationProof
    assert proof.authority_purpose == "candidate_replay_diagnostic"
    assert proof.selected_rows_status == "recomputed"
    assert artifact_ref_identity_key(proof.composition_ref) == artifact_ref_identity_key(
        composition_ref
    )
    assert proof.step == 0
    assert proof.plan_index >= 0
    assert proof.node_id
    assert proof.selected_rows and proof.selected_rows == tuple(sorted(set(proof.selected_rows)))
    for field in (
        "composition_ref",
        "step",
        "plan_index",
        "node_id",
        "selected_rows",
        "before_ref",
        "after_ref",
    ):
        incomplete = proof.model_dump(mode="python")
        del incomplete[field]
        with pytest.raises(ValidationError):
            owner.SingleActuationProof.model_validate(incomplete)
    record = owner.read_executed_composition(policy_case.store, composition_ref)
    assert record.selected_rows_status == "consumer_asserted"
    assert len(record.participants) == 1
    assert (record.participants[0].plan_index, record.participants[0].node_id) == (
        proof.plan_index,
        proof.node_id,
    )
    assert record.participants[0].selected_rows == proof.selected_rows

    admission = admit_execution_source(policy_case.store, record.result_ref)
    assert admission.basis is not None
    assert admission.simulation_result.state_snapshot_ref is not None
    expected_rows = recompute_single_actuation_rows(
        policy_case.store,
        admission.basis,
        node_id=proof.node_id,
        plan_index=proof.plan_index,
    )
    assert proof.selected_rows == expected_rows
    assert artifact_ref_identity_key(proof.before_ref) == artifact_ref_identity_key(
        admission.basis.bound_state_snapshot_ref
    )
    assert artifact_ref_identity_key(proof.after_ref) == artifact_ref_identity_key(
        admission.simulation_result.state_snapshot_ref
    )
    before = load_state_snapshot(policy_case.store, snapshot_ref=proof.before_ref)
    after = load_state_snapshot(policy_case.store, snapshot_ref=proof.after_ref)
    assert state_snapshot_value_projection(before) != state_snapshot_value_projection(after)

    real_execute = owner.execute

    def tamper_observed_mask(store: Any, selected: ExecuteRequest, *, observer: Any) -> Any:
        """Corrupt only the observer's mask while leaving the native call untouched."""

        class ObserverProxy:
            def __getattr__(self, name: str) -> Any:
                return getattr(observer, name)

            def mechanism_started(self, **values: Any) -> None:
                mask = values["target_mask"]
                assert mask is not None
                values["target_mask"] = np.zeros_like(np.asarray(mask), dtype=bool)
                observer.mechanism_started(**values)

        return real_execute(store, selected, observer=ObserverProxy())

    with monkeypatch.context() as patch:
        patch.setattr(owner, "execute", tamper_observed_mask)
        with pytest.raises(ValueError):
            owner.recompute_single_actuation(
                policy_case.store, request, candidate_ref=candidate_ref
            )


def test_recompute_single_actuation_rejects_multiple_native_actions_before_execution(
    policy_case: PackageCase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A multi-action selection cannot enter the singleton replay producer."""
    request = _request(policy_case, ("a", "b"))
    calls: list[bool] = []

    def unexpected_execute(*_args: Any, **_kwargs: Any) -> Any:
        calls.append(True)
        raise AssertionError("a non-singleton selection reached native execution")

    with monkeypatch.context() as patch:
        patch.setattr(owner, "execute", unexpected_execute)
        with pytest.raises(ValueError):
            owner.recompute_single_actuation(
                policy_case.store,
                request,
                candidate_ref=policy_case.requests["capacity_clash"].candidate_id,
            )
    assert calls == []
