from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from polisyos.core.artifacts import ensure_ir_artifact_store
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.foundry.extensions.registry import controlled_builtin_foundry_method_registry_scope
from polisyos.foundry.methods.selection import (
    MethodSelectionReceipt,
    select_value_method_for_problem,
)
from polisyos.ir import CanonSpec, put_json_artifact
from polisyos.runtime.quality import generation_cycle as gc


def _put_json(
    store: Any,
    payload: Any,
    *,
    kind: str,
    schema: str,
    inputs: list[Any] | None = None,
) -> gc.ValueArtifactBindingRefV1:
    raw_ref = put_json_artifact(
        store,
        payload,
        kind=kind,
        schema_name=schema,
        schema_version="1.0",
        inputs=inputs,
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    return gc._value_artifact_ref(raw_ref, expected_kind=kind)


def _method_context(
    *,
    store: Any,
    registry: Any,
    method_fqn: str,
    one_arm_control: bool = False,
) -> tuple[
    MethodSelectionReceipt,
    gc.ValueArtifactBindingRefV1,
    gc.ValueArtifactBindingRefV1,
    gc.ValueArtifactBindingRefV1,
    dict[str, Any],
]:
    selection = select_value_method_for_problem(
        candidate={"candidate_id": f"precondition-substitution:{method_fqn}"},
        problem={
            "problem_statement": "Estimate a candidate treatment effect.",
            "domain": "generic_policy",
        },
        registry=registry,
        requested_method_fqn=method_fqn,
    )
    receipt = MethodSelectionReceipt.model_validate(selection["selection_receipt"])
    assert selection["selected_method_fqn"] == method_fqn
    assert receipt.schema_version == "policyos.foundry.method_selection_receipt.v4"
    assert receipt.selected_method_preconditions

    profile_ref = _put_json(
        store,
        {"fixture": "candidate-only-profile", "method": method_fqn},
        kind="runtime.value_owner_profile",
        schema="runtime.value_owner_profile.fixture.v1",
    )
    assignment_ref = _put_json(
        store,
        {"fixture": "candidate-only-assignment", "method": method_fqn},
        kind="runtime.value_owner_assignment",
        schema="runtime.value_owner_assignment.fixture.v1",
    )
    intent_ref = _put_json(
        store,
        {"fixture": "candidate-only-intent", "method": method_fqn},
        kind="runtime.value_owner_run_intent",
        schema="runtime.value_owner_run_intent.fixture.v1",
    )

    panel_payload = {
        "X": [[float((index // 2) % 2)] for index in range(120)],
        "treatment": [0.0 if one_arm_control else float(index % 2) for index in range(120)],
    }
    panel_ref = _put_json(
        store,
        panel_payload,
        kind="runtime.value_owner_method_panel_input",
        schema="runtime.value_owner_method_panel_input.fixture.v1",
        inputs=[
            gc._value_input_ref(profile_ref, role="selected_owner_profile"),
            gc._value_input_ref(assignment_ref, role="owner_assignment"),
            gc._value_input_ref(intent_ref, role="immutable_run_intent"),
        ],
    )

    selection_inputs = {"candidate_id": f"precondition-substitution:{method_fqn}"}
    selection_payload = {
        "schema_version": "policyos.runtime.value_owner_method_selection_input.v1",
        "selection_receipt": receipt.model_dump(mode="json"),
        "selection_inputs": selection_inputs,
    }
    selection_ref = _put_json(
        store,
        selection_payload,
        kind="runtime.value_owner_method_selection_receipt",
        schema="runtime.value_owner_method_selection_receipt.v1",
        inputs=[gc._value_input_ref(profile_ref, role="selected_owner_profile")],
    )

    method_parameters: dict[str, Any] = {
        "propensity_clipping": 0.05,
        "propensity_trimming": 0.05,
        "overlap_trim": 0.05,
    }
    method_parameters_json = json.dumps(
        method_parameters, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    panel_sha256 = (
        "sha256:" + hashlib.sha256(store.get_bytes(panel_ref.model_dump(mode="python"))).hexdigest()
    )
    request_fields = {
        "schema_version": "policyos.runtime.value_owner_method_runner_request.v1",
        "authority_scope": "candidate_fixture_only",
        "production_value_eligible": False,
        "intent_ref": intent_ref.model_dump(mode="json"),
        "profile_ref": profile_ref.model_dump(mode="json"),
        "assignment_ref": assignment_ref.model_dump(mode="json"),
        "panel_input_ref": panel_ref.model_dump(mode="json"),
        "selected_method_fqn": method_fqn,
        "method_parameters_json": method_parameters_json,
        "seed": 17,
        "runner_input_sha256": panel_sha256,
        "native_estimand_binding": {"fixture_scope": "candidate_only"},
    }
    request = gc.ValueOwnerMethodRunnerRequestV1.model_validate(
        {**request_fields, "content_hash": gc.gy_content_hash(request_fields)}
    )
    request_ref = _put_json(
        store,
        request.model_dump(mode="json"),
        kind="runtime.value_owner_method_runner_request",
        schema="runtime.value_owner_method_runner_request.v1",
        inputs=[
            gc._value_input_ref(intent_ref, role="immutable_run_intent"),
            gc._value_input_ref(profile_ref, role="selected_owner_profile"),
            gc._value_input_ref(assignment_ref, role="owner_assignment"),
            gc._value_input_ref(panel_ref, role="exact_method_input_bytes"),
            gc._value_input_ref(selection_ref, role="method_selection_receipt"),
        ],
    )
    return receipt, selection_ref, request_ref, panel_ref, method_parameters


def test_valid_alternate_method_cas_evidence_cannot_replace_selected_method_proof(
    tmp_path: Path,
) -> None:
    """A real checker artifact from another method cannot satisfy this method's prerequisite."""
    from polisyos.foundry.methods.catalog.causal.treatment_effects import (
        AIPWEstimator,
        TMLEEstimator,
    )

    store = ensure_ir_artifact_store(FileSystemCAS(tmp_path / "method-precondition-cas"))
    with controlled_builtin_foundry_method_registry_scope() as (registry, report):
        assert report.success
        aipw_receipt, aipw_selection_ref, aipw_request_ref, aipw_panel_ref, aipw_parameters = (
            _method_context(store=store, registry=registry, method_fqn=AIPWEstimator.signature.fqn)
        )
        tmle_receipt, tmle_selection_ref, tmle_request_ref, tmle_panel_ref, tmle_parameters = (
            _method_context(store=store, registry=registry, method_fqn=TMLEEstimator.signature.fqn)
        )

        aipw_resolution_refs = gc._value_produce_method_precondition_resolutions(
            store=store,
            selection_receipt=aipw_receipt,
            selection_receipt_ref=aipw_selection_ref,
            runner_request_ref=aipw_request_ref,
            panel_input_ref=aipw_panel_ref,
            selected_method_class=registry.get(AIPWEstimator.signature.fqn),
            registry=registry,
            method_parameters=aipw_parameters,
            seed=17,
        )
        tmle_resolution_refs = gc._value_produce_method_precondition_resolutions(
            store=store,
            selection_receipt=tmle_receipt,
            selection_receipt_ref=tmle_selection_ref,
            runner_request_ref=tmle_request_ref,
            panel_input_ref=tmle_panel_ref,
            selected_method_class=registry.get(TMLEEstimator.signature.fqn),
            registry=registry,
            method_parameters=tmle_parameters,
            seed=17,
        )
        assert len(aipw_resolution_refs) == len(tmle_resolution_refs) == 1

        aipw_panel = gc._value_load_ref_payload(store, aipw_panel_ref)
        assert isinstance(aipw_panel, dict)
        assert all(
            {
                aipw_panel["treatment"][index]
                for index, row in enumerate(aipw_panel["X"])
                if row[0] == covariate
            }
            == {0.0, 1.0}
            for covariate in (0.0, 1.0)
        )
        aipw_resolution = gc._value_verify_method_precondition_resolution(
            store=store,
            resolution_ref=aipw_resolution_refs[0],
            expected_method_fqn=AIPWEstimator.signature.fqn,
            expected_spec=aipw_receipt.selected_method_preconditions[0],
        )
        tmle_resolution = gc._value_verify_method_precondition_resolution(
            store=store,
            resolution_ref=tmle_resolution_refs[0],
            expected_method_fqn=TMLEEstimator.signature.fqn,
            expected_spec=tmle_receipt.selected_method_preconditions[0],
        )
        assert aipw_resolution.outcome.status == tmle_resolution.outcome.status == "satisfied"
        assert aipw_resolution.outcome.evidence_ref is not None
        assert tmle_resolution.outcome.evidence_ref is not None
        assert aipw_resolution.outcome.evidence_ref != tmle_resolution.outcome.evidence_ref
        assert aipw_resolution.production_value_eligible is False
        assert aipw_resolution.pre_screen_scope == "candidate_pre_screen_only"

        substituted_ref = gc._value_persist_method_precondition_resolution(
            store=store,
            spec=aipw_receipt.selected_method_preconditions[0],
            method_fqn=AIPWEstimator.signature.fqn,
            method_signature_digest=AIPWEstimator.signature.abi_digest(),
            panel_input_ref=aipw_panel_ref,
            runner_request_ref=aipw_request_ref,
            selection_receipt_ref=aipw_selection_ref,
            status="satisfied",
            evidence_ref=tmle_resolution.evidence_ref,
            replay_ref=tmle_resolution.replay_provenance_ref,
        )
        with pytest.raises(
            ValueError,
            match="value_method_precondition_evidence_binding_mismatch",
        ):
            gc._value_verify_method_precondition_resolution(
                store=store,
                resolution_ref=substituted_ref,
                expected_method_fqn=AIPWEstimator.signature.fqn,
                expected_spec=aipw_receipt.selected_method_preconditions[0],
            )


def test_missing_treatment_arm_blocks_aipw_applicability_pre_screen(tmp_path: Path) -> None:
    """The pre-screen refuses before AIPW when one treatment arm is absent."""
    from polisyos.foundry.methods.catalog.causal.treatment_effects import AIPWEstimator

    store = ensure_ir_artifact_store(FileSystemCAS(tmp_path / "one-arm-method-precondition-cas"))
    with controlled_builtin_foundry_method_registry_scope() as (registry, report):
        assert report.success
        receipt, selection_ref, request_ref, panel_ref, method_parameters = _method_context(
            store=store,
            registry=registry,
            method_fqn=AIPWEstimator.signature.fqn,
            one_arm_control=True,
        )
        panel = gc._value_load_ref_payload(store, panel_ref)
        assert isinstance(panel, dict)
        assert set(panel["treatment"]) == {0.0}
        with pytest.raises(gc._ValueMethodPreconditionBlockedError) as blocked:
            gc._value_produce_method_precondition_resolutions(
                store=store,
                selection_receipt=receipt,
                selection_receipt_ref=selection_ref,
                runner_request_ref=request_ref,
                panel_input_ref=panel_ref,
                selected_method_class=registry.get(AIPWEstimator.signature.fqn),
                registry=registry,
                method_parameters=method_parameters,
                seed=17,
            )

        (resolution_ref,) = blocked.value.resolution_refs
        resolution = gc._value_verify_method_precondition_resolution(
            store=store,
            resolution_ref=resolution_ref,
            expected_method_fqn=AIPWEstimator.signature.fqn,
            expected_spec=receipt.selected_method_preconditions[0],
        )
        assert resolution.outcome.status == "violated"
        assert resolution.outcome.evidence_ref is not None
        assert resolution.outcome.verifier_provenance_ref is not None
        assert resolution.production_value_eligible is False
        assert resolution.pre_screen_scope == "candidate_pre_screen_only"
