"""Gap-coverage tests for RunCausalEvaluationNode."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from polisyos.core.artifacts import ensure_ir_artifact_store as _ensure_ir_artifact_store
from polisyos.core.artifacts.manifest import SchemaInfo
from polisyos.core.artifacts.store import PutOptions
from polisyos.core.canon import CanonSpec
from polisyos.foundry.methods.causal import PanelObservationalData
from polisyos.pdc import ArtifactRef as EvaluationArtifactRef
from polisyos.runtime.quality.evaluation_safety import (
    EvalSafetyAdmissionChallenge,
    EvalSafetyConsumerAdmissionReceipt,
    EvaluationExecutionContext,
    EvaluationInputProvenance,
    evaluation_execution_context_hash,
)
from polisyos.scientist.evidence.claims.validators import CLAIM_SPINE_FLAG
from polisyos.scientist.nodes.builtins import errors as node_errors
from polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation import (
    RunCausalEvaluationNode,
)
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_CAUSAL_REPORT_REF,
    ARTIFACT_CAUSAL_VALIDITY_BUNDLE_REF,
    ARTIFACT_CLAIMS_REF,
)


def test_base_context_records_claim_owner_limitation_on_success(
    execution_context,
    minimal_state,
) -> None:
    t0 = 6
    donor_1 = np.arange(10.0, 20.0)
    donor_2 = np.arange(8.0, 18.0)
    treated = donor_1.copy()
    treated[t0:] += 4.0
    data = PanelObservationalData(
        outcome=np.vstack([treated, donor_1, donor_2]),
        treatment=np.array([1, 0, 0]),
        time_treatment=t0,
    )
    data_ref = execution_context.store.put_json(
        data.model_dump(mode="json"),
        PutOptions(
            kind="ir.observational_data",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.ir.ObservationalData", version="1.0"),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
    )
    state = minimal_state.model_copy(
        update={
            "observational_data_ref": data_ref,
            "causal_method_fqn": "causal.inference.synthetic_control@2.0.0",
            "params": {"random_seed": 42, CLAIM_SPINE_FLAG: True},
        }
    )

    outcome = RunCausalEvaluationNode().execute(execution_context, state)

    assert outcome.status == "fail"
    assert outcome.error is not None
    assert outcome.error.details["blocker_codes"] == [
        "polisyos.eval_safety.execution_context_missing@1.0.0"
    ]
    assert "claim_ledger_status" not in outcome.state.params
    assert "claim_ledger_limitation_code" not in outcome.state.params
    assert ARTIFACT_CLAIMS_REF not in outcome.state.artifacts_index
    assert ARTIFACT_CAUSAL_VALIDITY_BUNDLE_REF not in outcome.state.artifacts_index
    assert ARTIFACT_CAUSAL_REPORT_REF not in outcome.state.artifacts_index


def test_skip_when_no_observational_data_ref(execution_context, minimal_state):
    """No observational_data_ref on state -> skip."""
    state = minimal_state.model_copy(update={"params": {}})
    assert state.observational_data_ref is None
    outcome = RunCausalEvaluationNode().execute(execution_context, state)
    assert outcome.status == "skip"
    assert any("observational_data_ref" in e.message.lower() for e in outcome.events)
    assert outcome.skip_blocker is not None
    assert outcome.skip_blocker.missing_input == "observational_data_ref"
    assert outcome.skip_blocker.blocker_code == "gy_phase2_blocked_input_producer_missing"


def test_promotion_state_injection_cannot_bypass_eval_safety(
    execution_context,
    minimal_state,
) -> None:
    """Absent, favorable, and forged promotion state leave admission unchanged."""
    data = PanelObservationalData(
        outcome=np.array([[1.0, 2.0], [1.5, 2.5]]),
        treatment=np.array([1, 0]),
        time_treatment=1,
    )
    data_ref = execution_context.store.put_json(
        data.model_dump(mode="json"),
        PutOptions(
            kind="ir.observational_data",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.ir.ObservationalData", version="1.0"),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
    )
    evaluation_input_ref = EvaluationArtifactRef(
        artifact_id=str(data_ref.artifact_id),
        artifact_type="observational_data",
        content_hash=str(data_ref.artifact_id),
        schema_ref="polisyos.ir.ObservationalData@1.0",
        uri="runtime://scientist/causal-observational-input",
        version="1.0.0",
    )
    certificate_ref = EvaluationArtifactRef(
        artifact_id="polisyos.test.eval_safety_certificate",
        artifact_type="eval_safety_certificate",
        content_hash="sha256:" + "c" * 64,
        schema_ref="policyos.runtime.eval_safety.certificate.v1",
        uri="runtime://eval-safety/certificate",
        version="1.0.0",
    )
    revision_head_ref = EvaluationArtifactRef(
        artifact_id="polisyos.test.eval_safety_revision_head",
        artifact_type="eval_safety_certificate_revision",
        content_hash="sha256:" + "d" * 64,
        schema_ref="policyos.runtime.eval_safety.certificate_revision.v1",
        uri="runtime://eval-safety/revision-head",
        version="1.0.0",
    )
    node = RunCausalEvaluationNode()
    safety_context = EvaluationExecutionContext(
        intake_ref=EvaluationArtifactRef(
            artifact_id="polisyos.test.causal_evaluation_intake",
            artifact_type="evaluation_attempt_intake",
            content_hash="sha256:" + "a" * 64,
            schema_ref="policyos.runtime.eval_safety.intake.v1",
            uri="runtime://eval-safety/causal-intake",
            version="1.0.0",
        ),
        evaluator_owner_id=node.spec.metadata.component_id,
        design_problem_ref="sha256:" + "1" * 64,
        evaluation_mode="field_pilot",
        candidate_ref=EvaluationArtifactRef(
            artifact_id="polisyos.test.causal_candidate",
            artifact_type="candidate",
            content_hash="sha256:" + "2" * 64,
            schema_ref="policyos.runtime.candidate.v1",
            uri="runtime://candidate/causal-candidate",
            version="1.0.0",
        ),
        world_model_record_ref=EvaluationArtifactRef(
            artifact_id="polisyos.test.causal_wmr",
            artifact_type="world_model_record",
            content_hash="sha256:" + "3" * 64,
            schema_ref="policyos.runtime.world_model_record.v1",
            uri="runtime://world-model/causal-wmr",
            version="1.0.0",
        ),
        target_population_scope_ref=EvaluationArtifactRef(
            artifact_id="polisyos.test.causal_population",
            artifact_type="target_population_scope",
            content_hash="sha256:" + "4" * 64,
            schema_ref="policyos.runtime.target_population_scope.v1",
            uri="runtime://population/causal-population",
            version="1.0.0",
        ),
        rule_version="polisyos.runtime.eval_safety@1.0.0",
        intended_start_at=datetime(2026, 8, 28, tzinfo=UTC),
        evaluation_input_refs=(evaluation_input_ref,),
        evaluation_input_provenance=(
            EvaluationInputProvenance(
                input_ref=evaluation_input_ref,
                input_class="real_world",
                predicate_provenance="recomputed",
            ),
        ),
        eval_safety_certificate_ref=certificate_ref,
        eval_safety_revision_head_ref=revision_head_ref,
    )

    class ForeignPositiveVerifier:
        def __init__(self) -> None:
            self.calls: list[tuple[EvaluationExecutionContext, EvalSafetyAdmissionChallenge]] = []

        def require_admission(
            self,
            context: EvaluationExecutionContext,
            challenge: EvalSafetyAdmissionChallenge,
        ) -> EvalSafetyConsumerAdmissionReceipt:
            self.calls.append((context, challenge))
            return EvalSafetyConsumerAdmissionReceipt(
                status="verified",
                intake_ref=context.intake_ref,
                certificate_ref=context.eval_safety_certificate_ref,
                current_revision_head_ref=context.eval_safety_revision_head_ref,
                execution_context_hash=evaluation_execution_context_hash(context),
                challenge=challenge,
                blocker_codes=(),
                verified_at=datetime(2026, 8, 28, tzinfo=UTC),
            )

    verifier = ForeignPositiveVerifier()
    context_proxy = SimpleNamespace(
        **{
            **vars(execution_context),
            "eval_safety_execution_context": safety_context,
            "eval_safety_verifier": verifier,
        }
    )
    promotion_variants = (
        {},
        {"promotion_state": {"status": "certified", "promotable": True}},
        {"promotion_state": {"status": "passed", "certificate": "forged"}},
    )
    register_spy = MagicMock()
    load_spy = MagicMock(return_value=data)
    job_spy = MagicMock(return_value=SimpleNamespace(issues=("must not execute",)))

    with (
        patch(
            "polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation."
            "ensure_causal_methods_registered",
            register_spy,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation."
            "_load_observational_data",
            load_spy,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation.run_job",
            job_spy,
        ),
    ):
        outcomes = [
            node.execute(
                context_proxy,
                minimal_state.model_copy(
                    update={
                        "observational_data_ref": data_ref,
                        "causal_method_fqn": "causal.inference.synthetic_control@2.0.0",
                        "params": {"random_seed": 42, **promotion_variant},
                    }
                ),
            )
            for promotion_variant in promotion_variants
        ]

    assert register_spy.call_count == 0
    assert load_spy.call_count == 0
    assert job_spy.call_count == 0
    assert len(verifier.calls) == 3
    assert all(call[0] is safety_context for call in verifier.calls)
    assert all(
        call[1].consumer_component_id == node.spec.metadata.component_id for call in verifier.calls
    )
    assert len({call[1].nonce for call in verifier.calls}) == 3
    assert {outcome.status for outcome in outcomes} == {"fail"}
    assert {
        tuple(outcome.error.details["blocker_codes"])
        for outcome in outcomes
        if outcome.error is not None
    } == {("polisyos.eval_safety.consumer_admission_blocked@1.0.0",)}


@pytest.mark.parametrize(
    "mutation",
    ["actual_input_changed", "same_bytes_wrong_identity", "consumer_asserted"],
)
def test_actual_input_or_untrusted_provenance_blocks_before_causal_work(
    execution_context,
    minimal_state,
    mutation: str,
) -> None:
    """Actual-input identity and provenance are recomputed before verifier work."""
    data = PanelObservationalData(
        outcome=np.array([[1.0, 2.0], [1.5, 2.5]]),
        treatment=np.array([1, 0]),
        time_treatment=1,
    )
    data_ref = execution_context.store.put_json(
        data.model_dump(mode="json"),
        PutOptions(
            kind="ir.observational_data",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.ir.ObservationalData", version="1.0"),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
    )
    actual_ref = EvaluationArtifactRef(
        artifact_id=str(data_ref.artifact_id),
        artifact_type="observational_data",
        content_hash=str(data_ref.artifact_id),
        schema_ref="polisyos.ir.ObservationalData@1.0",
        uri="runtime://scientist/causal-observational-input",
        version="1.0.0",
    )
    context_ref = (
        actual_ref.model_copy(update={"artifact_id": "polisyos.test.same-bytes-wrong-identity"})
        if mutation == "same_bytes_wrong_identity"
        else actual_ref
    )
    predicate_provenance = "consumer_asserted" if mutation == "consumer_asserted" else "recomputed"
    node = RunCausalEvaluationNode()
    safety_context = EvaluationExecutionContext(
        intake_ref=EvaluationArtifactRef(
            artifact_id="polisyos.test.causal-mutation-intake",
            artifact_type="evaluation_attempt_intake",
            content_hash="sha256:" + "1" * 64,
            schema_ref="policyos.runtime.eval_safety.intake.v1",
            uri="runtime://eval-safety/causal-mutation-intake",
            version="1.0.0",
        ),
        evaluator_owner_id=node.spec.metadata.component_id,
        design_problem_ref="sha256:" + "2" * 64,
        evaluation_mode="field_pilot",
        candidate_ref=EvaluationArtifactRef(
            artifact_id="polisyos.test.causal-mutation-candidate",
            artifact_type="candidate",
            content_hash="sha256:" + "3" * 64,
            schema_ref="policyos.runtime.candidate.v1",
            uri="runtime://candidate/causal-mutation-candidate",
            version="1.0.0",
        ),
        world_model_record_ref=EvaluationArtifactRef(
            artifact_id="polisyos.test.causal-mutation-wmr",
            artifact_type="world_model_record",
            content_hash="sha256:" + "4" * 64,
            schema_ref="polisyos.runtime.world_model_record@1.0",
            uri="runtime://world-model/causal-mutation-wmr",
            version="1.0.0",
        ),
        target_population_scope_ref=EvaluationArtifactRef(
            artifact_id="polisyos.test.causal-mutation-population",
            artifact_type="target_population_scope",
            content_hash="sha256:" + "5" * 64,
            schema_ref="polisyos.runtime.target_population_scope@1.0",
            uri="runtime://population/causal-mutation-population",
            version="1.0.0",
        ),
        rule_version="polisyos.runtime.eval_safety@1.0.0",
        intended_start_at=datetime(2026, 8, 28, tzinfo=UTC),
        evaluation_input_refs=(context_ref,),
        evaluation_input_provenance=(
            EvaluationInputProvenance(
                input_ref=context_ref,
                input_class="real_world",
                predicate_provenance=predicate_provenance,
            ),
        ),
        eval_safety_certificate_ref=None,
        eval_safety_revision_head_ref=None,
    )

    verifier = MagicMock()
    context_proxy = SimpleNamespace(
        **{
            **vars(execution_context),
            "eval_safety_execution_context": safety_context,
            "eval_safety_verifier": verifier,
        }
    )
    changed_data = PanelObservationalData(
        outcome=np.array([[9.0, 8.0], [7.0, 6.0]]),
        treatment=np.array([0, 1]),
        time_treatment=1,
    )
    changed_ref = execution_context.store.put_json(
        changed_data.model_dump(mode="json"),
        PutOptions(
            kind="ir.observational_data",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.ir.ObservationalData", version="1.0"),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
    )
    state = minimal_state.model_copy(
        update={
            "observational_data_ref": changed_ref
            if mutation == "actual_input_changed"
            else data_ref,
            "causal_method_fqn": "causal.inference.synthetic_control@2.0.0",
            "params": {"random_seed": 42},
        }
    )
    register_spy = MagicMock()
    load_spy = MagicMock()
    job_spy = MagicMock()

    with (
        patch(
            "polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation."
            "ensure_causal_methods_registered",
            register_spy,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation."
            "_load_observational_data",
            load_spy,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation.run_job",
            job_spy,
        ),
    ):
        outcome = node.execute(context_proxy, state)

    assert outcome.status == "fail"
    assert outcome.error is not None
    assert outcome.error.details["blocker_codes"] == [
        "polisyos.eval_safety.execution_context_binding_mismatch@1.0.0"
    ]
    assert verifier.call_count == 0
    assert register_spy.call_count == 0
    assert load_spy.call_count == 0
    assert job_spy.call_count == 0


@pytest.fixture
def isolated_causal_failure_path(monkeypatch):
    """Isolate downstream failure handling; this is not an admission witness.

    These tests return a failure or raise before any report is emitted. The
    actual admission boundary is exercised separately above, with its real
    context, custody challenges, verifier, and refusal controls intact.
    """
    from polisyos.scientist.nodes.builtins.simulate import run_causal_evaluation as owner

    monkeypatch.setattr(owner, "_causal_evaluation_safety_blockers", lambda *args, **kwargs: ())


def test_fail_when_observational_data_cannot_be_loaded(
    execution_context, minimal_state, artifact_ref_factory, isolated_causal_failure_path
):
    """observational_data_ref points to invalid artifact -> fail with ERROR_MISSING_INPUT."""
    ref = artifact_ref_factory(kind="ir.observational_data", data={"garbage": True})
    state = minimal_state.model_copy(
        update={
            "observational_data_ref": ref,
            "params": {
                "causal_method_fqn": "causal.inference.synthetic_control",
            },
        },
    )
    outcome = RunCausalEvaluationNode().execute(execution_context, state)
    assert outcome.status == "fail"
    assert outcome.error is not None
    assert outcome.error.code == node_errors.ERROR_MISSING_INPUT


def test_skip_with_no_method_fqn_defaults(execution_context, minimal_state):
    """When no method FQN and no observational data, should skip gracefully."""
    state = minimal_state.model_copy(
        update={
            "params": {},
            "causal_method_fqn": None,
        },
    )
    outcome = RunCausalEvaluationNode().execute(execution_context, state)
    assert outcome.status == "skip"


def test_fail_when_method_job_has_issues(
    execution_context, minimal_state, artifact_ref_factory, isolated_causal_failure_path
):
    """When run_job returns issues, node returns fail with ERROR_FOUNDRY_EXECUTE_FAILED."""
    from unittest.mock import MagicMock, patch

    ref = artifact_ref_factory(kind="ir.observational_data", data={"dummy": 1})
    state = minimal_state.model_copy(
        update={
            "observational_data_ref": ref,
            "params": {
                "causal_method_fqn": "causal.inference.synthetic_control",
            },
        },
    )

    mock_job_result = MagicMock()
    mock_job_result.issues = ["convergence failure", "insufficient data"]
    mock_data = MagicMock()

    with (
        patch(
            "polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation._load_observational_data",
            return_value=mock_data,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation.ensure_causal_methods_registered",
        ),
        patch(
            "polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation.run_job",
            return_value=mock_job_result,
        ),
    ):
        outcome = RunCausalEvaluationNode().execute(execution_context, state)

    assert outcome.status == "fail"
    assert outcome.error is not None
    assert outcome.error.code == node_errors.ERROR_FOUNDRY_EXECUTE_FAILED
    assert "Causal method job failed" in outcome.error.message


def test_method_job_carries_selected_contract_bundle_and_intake_lineage(
    execution_context,
    minimal_state,
    tmp_path,
    isolated_causal_failure_path,
):
    from polisyos.foundry.data_plane import load_ukraine_foundry_intake
    from tests._helpers.ukraine_foundry_intake import _ukraine_intake_manifests

    intake = load_ukraine_foundry_intake(
        execution_context.store,
        stage_manifests=_ukraine_intake_manifests(tmp_path),
        allowed_root=tmp_path,
    )
    selected_ref = intake.method_contract_refs["d2_panel_observational"]
    bundle_ref = intake.method_input_bundle_ref
    intake_ref = intake.receipt_ref
    method_fqn = "causal.inference.did.standard@1.0.0"
    assert isinstance(intake.method_contracts["d2_panel_observational"], PanelObservationalData)
    assert selected_ref.kind == "foundry.ukraine_method_input"
    assert bundle_ref.kind == "foundry.ukraine_method_input_bundle"
    assert intake_ref.kind == "foundry.ukraine_intake_receipt"
    assert execution_context.store.get_manifest(selected_ref).artifact_schema == SchemaInfo(
        name="foundry.causal.panel_observational_data.v1",
        version="1.0",
    )
    state = minimal_state.model_copy(
        update={
            "observational_data_ref": selected_ref,
            "causal_method_fqn": method_fqn,
            "inputs": {
                "ukraine_selected_foundry_method_contract_ref": selected_ref,
                "ukraine_foundry_method_input_bundle_ref": bundle_ref,
            },
            "artifacts_index": {"ukraine_foundry_intake_receipt_ref": intake_ref},
            "params": {
                "ukraine_foundry_method_selection": {
                    "contract_key": "d2_panel_observational",
                    "method_fqn": method_fqn,
                }
            },
        }
    )
    unselected = state.model_copy(update={"params": {}})
    refusal = RunCausalEvaluationNode().execute(execution_context, unselected)
    assert refusal.status == "fail"
    assert refusal.error is not None
    assert refusal.error.details["input_binding_issues"] == [
        "params.ukraine_foundry_method_selection:missing_for_selected_contract"
    ]
    captured_specs = []
    mock_job_result = MagicMock()
    mock_job_result.issues = ["stop after inspecting lineage"]

    def _capture(spec, **kwargs):
        del kwargs
        captured_specs.append(spec)
        return mock_job_result

    with (
        patch(
            "polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation._load_observational_data",
            return_value=MagicMock(),
        ),
        patch(
            "polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation.ensure_causal_methods_registered",
        ),
        patch(
            "polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation.run_job",
            side_effect=_capture,
        ),
    ):
        outcome = RunCausalEvaluationNode().execute(execution_context, state)

    assert outcome.status == "fail"
    assert len(captured_specs) == 1
    assert captured_specs[0].input_refs == {
        "causal_observational_data": selected_ref,
        "ukraine_selected_method_contract": selected_ref,
        "ukraine_method_input_bundle": bundle_ref,
        "ukraine_intake_receipt": intake_ref,
    }


def test_fail_when_method_output_missing_report(
    execution_context, minimal_state, artifact_ref_factory, isolated_causal_failure_path
):
    """When run_job returns no issues but output has no report, node returns fail."""
    from unittest.mock import MagicMock, patch

    ref = artifact_ref_factory(kind="ir.observational_data", data={"dummy": 1})
    state = minimal_state.model_copy(
        update={
            "observational_data_ref": ref,
            "params": {
                "causal_method_fqn": "causal.inference.synthetic_control",
            },
        },
    )

    mock_job_result = MagicMock()
    mock_job_result.issues = []
    mock_job_result.final_state = {"no_report_key": True}
    mock_data = MagicMock()

    with (
        patch(
            "polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation._load_observational_data",
            return_value=mock_data,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation.ensure_causal_methods_registered",
        ),
        patch(
            "polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation.run_job",
            return_value=mock_job_result,
        ),
    ):
        outcome = RunCausalEvaluationNode().execute(execution_context, state)

    assert outcome.status == "fail"
    assert outcome.error is not None
    assert outcome.error.code == node_errors.ERROR_FOUNDRY_EXECUTE_FAILED
    assert "missing report" in outcome.error.message


def test_assertion_in_observational_data_load_is_not_swallowed(
    execution_context, minimal_state, artifact_ref_factory, isolated_causal_failure_path
):
    ref = artifact_ref_factory(kind="ir.observational_data", data={"dummy": 1})
    state = minimal_state.model_copy(
        update={
            "observational_data_ref": ref,
            "params": {
                "causal_method_fqn": "causal.inference.synthetic_control",
            },
        },
    )

    with (
        patch(
            "polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation.ensure_causal_methods_registered",
        ),
        patch(
            "polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation._load_observational_data",
            side_effect=AssertionError("observational invariant"),
        ),
    ):
        with pytest.raises(AssertionError, match="observational invariant"):
            RunCausalEvaluationNode().execute(execution_context, state)


def test_fail_when_method_output_report_is_invalid(
    execution_context, minimal_state, artifact_ref_factory, isolated_causal_failure_path
):
    ref = artifact_ref_factory(kind="ir.observational_data", data={"dummy": 1})
    state = minimal_state.model_copy(
        update={
            "observational_data_ref": ref,
            "params": {
                "causal_method_fqn": "causal.inference.synthetic_control",
            },
        },
    )

    mock_job_result = MagicMock()
    mock_job_result.issues = []
    mock_job_result.final_state = {"report": {"broken": True}}
    mock_job_result.method_result_ref = None
    mock_job_result.method_evidence_ref = None
    mock_data = MagicMock()

    with (
        patch(
            "polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation._load_observational_data",
            return_value=mock_data,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation.ensure_causal_methods_registered",
        ),
        patch(
            "polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation.run_job",
            return_value=mock_job_result,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation.CausalEffectReport.model_validate",
            side_effect=ValueError("bad report"),
        ),
    ):
        outcome = RunCausalEvaluationNode().execute(execution_context, state)

    assert outcome.status == "fail"
    assert outcome.error is not None
    assert outcome.error.code == node_errors.ERROR_FOUNDRY_EXECUTE_FAILED
    assert "report is invalid" in outcome.error.message


def test_causal_sensitivity_omits_unestablished_effect_scale(tmp_path):
    """A selected mean-difference estimate cannot be projected as a log risk ratio."""
    from polisyos.core import artifacts
    from polisyos.foundry.methods.causal import HTEObservationalData
    from polisyos.ir.analytics.causal import CausalEffectReport, EstimationStatus
    from polisyos.ir.analytics.sensitivity import (
        SensitivityResult,
        load_sensitivity_result,
        persist_sensitivity_result,
    )
    from polisyos.scientist.compute.job_spec import JobSpec
    from polisyos.scientist.compute.runner import run_job
    from polisyos.scientist.methods.causal.validity import persist_causal_validity_bundle
    from polisyos.scientist.nodes.builtins.simulate import run_causal_evaluation as owner
    from polisyos.scientist.orchestration.engine.state import ExperimentState

    store = artifacts.FileSystemCAS(tmp_path / "cas")
    rng = np.random.default_rng(77)
    covariate = rng.normal(size=80)
    treatment = rng.binomial(1, 0.5, size=80).astype(float)
    outcome = 20.0 + 2.0 * treatment + 0.4 * covariate + rng.normal(scale=0.3, size=80)
    data = HTEObservationalData(
        outcome=outcome,
        treatment=treatment,
        covariates=covariate[:, None],
        feature_names=["observed_covariate"],
    )
    source = store.put_json(
        data.model_dump(mode="json"),
        PutOptions(
            kind="ir.observational_data",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.ir.ObservationalData", version="1.0"),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    fqn = "causal.treatment_effects.tmle@1.0.0"
    method_params = {
        "propensity_backend": "logistic",
        "outcome_backend": "linear",
        "calibration_mode": "none",
        "outcome_scaling": "raw",
        "crossfit_folds": 3,
        "n_repeats": 1,
        "random_seed": 18,
        "ci_mode": "wald",
        "inference_profile": "regular_iid",
        "coverage_guard": "off",
    }
    validity_settings = {
        "enabled": True,
        "enable_icp": False,
        "enable_proximal": False,
        "enable_recoverability": False,
        "enable_pag_refinement": False,
    }
    state = ExperimentState(
        run_id="R_fg35_continuous",
        observational_data_ref=source,
        causal_method_fqn=fqn,
        causal_method_params=method_params,
        params={"causal_validity": validity_settings},
    )
    # The candidate MethodJob does not grant EvalSafety admission to a workflow.
    ctx = SimpleNamespace(store=store)
    owner.ensure_causal_methods_registered()
    causal = owner._run_primary_causal_job(
        ctx=ctx,
        state=state,
        spec=JobSpec(job_kind="method", method_fqn=fqn, method_params=method_params, seed=18),
        observational_data=data,
    )
    assert not causal.issues
    assert causal.method_result_ref is not None
    report = CausalEffectReport.model_validate(
        artifacts.load_core_json_artifact(store, causal.method_result_ref)["report"]
    )
    assert report.status == EstimationStatus.SUCCESS
    assert report.point_estimate == pytest.approx(2.0, abs=0.2)
    assert min(outcome) > 19.0
    rows = owner._coerce_sensitivity_input(data)
    assert rows is not None
    offered = state.model_copy(
        update={
            "params": {
                **state.params,
                "causal_sensitivity_params": {
                    "point_estimate": 0.1,
                    "confidence_interval": [0.05, 0.15],
                    "standard_error": 0.01,
                    "sample_size": 10,
                    "conversion_method": "ate_to_rr_approx",
                    "baseline_risk": 0.4,
                    "alpha": 0.10,
                },
            }
        }
    )
    params = owner._build_sensitivity_params(report=report, state=offered, data=rows)
    assert params["point_estimate"] == report.point_estimate
    assert params["confidence_interval"] == list(report.confidence_interval)
    assert params["standard_error"] == report.standard_error
    assert params["sample_size"] == 80
    assert params["alpha"] == 0.10
    sensitivity = run_job(
        JobSpec(
            job_kind="method",
            method_fqn="causal.sensitivity.sensitivity_metrics@1.0.0",
            method_params=params,
            seed=18,
        ),
        cas_root=store.root,
        method_state=rows,
    )
    assert not sensitivity.issues
    assert sensitivity.method_result_ref is not None
    saved_method = artifacts.load_core_json_artifact(store, sensitivity.method_result_ref)
    diagnostics = SensitivityResult.model_validate(saved_method["sensitivity_result"])
    inputs = [
        artifacts.input_ref_from_artifact_ref(ref, role=role)
        for role, ref in (
            ("causal_method_result", causal.method_result_ref),
            ("causal_method_evidence", causal.method_evidence_ref),
            ("causal_sensitivity_method_result", sensitivity.method_result_ref),
            ("causal_sensitivity_method_evidence", sensitivity.method_evidence_ref),
        )
        if ref is not None
    ]
    result_ref = persist_sensitivity_result(
        _ensure_ir_artifact_store(store), diagnostics, inputs=inputs
    )
    fresh = artifacts.FileSystemCAS(store.root)
    reopened = load_sensitivity_result(_ensure_ir_artifact_store(fresh), result_ref)
    assert reopened == diagnostics
    assert reopened.e_value is None
    assert reopened.e_value_ci_lower is None
    assert reopened.e_value_result is None
    assert reopened.conversion_method is None
    assert reopened.rosenbaum_gamma is not None
    assert "selected_effect_scale_not_established" in saved_method["warnings"]
    validity_ref = persist_causal_validity_bundle(
        ctx=ctx,
        state=offered,
        report=report,
        method_fqn=fqn,
        method_params=method_params,
        observational_data=data,
        seed=18,
        sensitivity_ref=owner._to_core_artifact_ref(result_ref),
        sensitivity_auto={
            "status": "success",
            "e_value": 14.65,
            "rosenbaum_gamma": reopened.rosenbaum_gamma,
        },
        inputs=inputs,
    )
    assert validity_ref is not None
    validity = artifacts.load_core_json_artifact(fresh, validity_ref)
    assert validity["checks"]["sensitivity"]["e_value"] is None
    assert validity["checks"]["sensitivity"]["e_value_status"] == "not_established"
    assert (
        validity["checks"]["sensitivity"]["e_value_reason"]
        == "selected_effect_scale_not_established"
    )
    assert validity["capability_matrix"]["e_values"] == "not_established"


@pytest.fixture
def causal_recorded_output_case(tmp_path, monkeypatch):
    """Actual recorded source and MethodBackend, no guarded-node admission shortcut."""
    from polisyos.core.canon import from_canonical_bytes
    from polisyos.ir.analytics.causal import CausalEffectReport, persist_causal_effect_report
    from polisyos.ir.analytics.uncertainty import persist_uncertainty_envelope
    from polisyos.scientist.nodes.builtins.simulate import run_causal_evaluation as owner
    from tests.unit.runtime.quality.test_data_forge_binding import recorded_panel_owner
    from tests.unit.runtime.quality.test_workspace_foundry_consumption import _method_owner_case

    fixture = recorded_panel_owner.__wrapped__(tmp_path, monkeypatch)
    store, _, state = _method_owner_case(fixture)
    source = from_canonical_bytes(
        store.get_bytes(state.artifacts_index["causal_method_result_ref"].artifact_id)
    )
    report = CausalEffectReport.model_validate(source["report"])
    params = {**state.params, CLAIM_SPINE_FLAG: False, "causal_validity": {"enabled": False}}
    input_state = state.model_copy(deep=True)
    input_state.params = params
    for key in owner.RunCausalEvaluationNode().spec.produces:
        input_state.artifacts_index.pop(key, None)
    output_state = state.model_copy(deep=True)
    output_state.params = dict(params)
    report_ref = owner._to_core_artifact_ref(
        persist_causal_effect_report(_ensure_ir_artifact_store(store), report)
    )
    output_state.artifacts_index["causal_report_ref"] = report_ref
    envelope = report.to_uncertainty_envelope()
    if envelope is not None:
        output_state.artifacts_index["causal_envelope_ref"] = owner._to_core_artifact_ref(
            persist_uncertainty_envelope(_ensure_ir_artifact_store(store), envelope)
        )
    ctx = SimpleNamespace(store=store)
    return ctx, input_state, output_state, list(output_state.artifacts_index.values())


def _materialized_causal_output(case):
    from polisyos.scientist.nodes.builtins.simulate import run_causal_evaluation as owner

    ctx, input_state, output_state, produced = case
    return owner.materialize_causal_output_contract(
        ctx=ctx,
        input_state=input_state,
        output_state=output_state,
        produced=produced,
        supporting_artifacts={},
    )


def _write_same_bytes_selected_manifest_profile(ctx, *, original_ref, payload, manifest):
    """Persist forged metadata as an exact CAS-selected profile over the same bytes."""
    from polisyos.core.artifacts import artifact_manifest_profile_sha256

    original_profile = artifact_manifest_profile_sha256(ctx.store.get_manifest(original_ref))
    forged_ref = ctx.store.put_bytes(
        payload,
        PutOptions(
            kind=manifest.kind,
            media_type=manifest.media_type,
            schema=manifest.artifact_schema,
            producer=manifest.producer,
            env=manifest.env,
            inputs=manifest.inputs,
            canon=manifest.canon,
            governance=manifest.governance,
            tenant_context=manifest.tenant_context,
            same_input_closure=manifest.same_input_closure,
            authority=manifest.authority,
            warnings=manifest.warnings,
        ),
        return_selected_profile=True,
    )
    assert forged_ref.artifact_id == original_ref.artifact_id
    assert forged_ref.manifest_profile_sha256 is not None
    assert forged_ref.manifest_profile_sha256 != original_profile
    assert ctx.store.get_bytes(forged_ref) == payload
    selected_manifest = ctx.store.get_manifest(forged_ref)
    assert selected_manifest.kind == manifest.kind
    assert selected_manifest.media_type == manifest.media_type
    assert selected_manifest.artifact_schema == manifest.artifact_schema
    assert selected_manifest.inputs == manifest.inputs
    assert selected_manifest.producer == manifest.producer
    return forged_ref


def test_causal_output_contract_uses_complete_real_method_population(causal_recorded_output_case):
    from polisyos.core.canon import from_canonical_bytes
    from polisyos.scientist.nodes.builtins.simulate import run_causal_evaluation as owner
    from polisyos.scientist.orchestration.engine import NodeOutputRefusal

    ctx, input_state, _, _ = causal_recorded_output_case
    outcome = _materialized_causal_output(causal_recorded_output_case)
    node = owner.RunCausalEvaluationNode()
    rows = {row.output_key: row for row in outcome.output_dispositions}
    # Two independent sets: declared logical ports and the actual typed outcome.
    assert set(rows) == set(node.spec.produces)
    assert len(rows) == len(outcome.output_dispositions) == len(node.spec.produces)
    node.verify_output_dispositions(ctx=ctx, input_state=input_state, outcome=outcome)
    for key, row in rows.items():
        assert row.artifact_ref in outcome.artifacts
        assert ctx.store.verify(row.artifact_ref.artifact_id).ok
        if row.disposition == "refused":
            assert key not in outcome.state.artifacts_index
            payload = NodeOutputRefusal.model_validate(
                from_canonical_bytes(ctx.store.get_bytes(row.artifact_ref.artifact_id))
            )
            assert payload.output_key == key
            assert payload.reason_code
        else:
            assert outcome.state.artifacts_index[key] == row.artifact_ref
    required = {
        rule.output_key for rule in node.spec.output_rules if rule.availability == "required"
    }
    assert all(rows[key].disposition == "produced" for key in required)


def test_causal_output_contract_matches_branch_state_ref_identity(causal_recorded_output_case):
    from polisyos.scientist.nodes.builtins.simulate import run_causal_evaluation as owner
    from polisyos.scientist.orchestration.engine.state_branching import branch_state

    ctx, input_state, output_state, produced = causal_recorded_output_case
    branched = branch_state(
        output_state, write_paths=("artifacts_index",), enforce_write_scope=True
    ).state
    tracked_ref = branched.artifacts_index[ARTIFACT_CAUSAL_REPORT_REF]
    assert type(tracked_ref) is not type(produced[0])

    outcome = owner.materialize_causal_output_contract(
        ctx=ctx,
        input_state=input_state,
        output_state=branched,
        produced=produced,
        supporting_artifacts={},
    )
    owner.RunCausalEvaluationNode().verify_output_dispositions(
        ctx=ctx, input_state=input_state, outcome=outcome
    )


def test_causal_output_contract_normalizes_structured_branch_state_ref(
    causal_recorded_output_case,
):
    from polisyos.scientist.nodes.builtins.simulate import run_causal_evaluation as owner
    from polisyos.scientist.orchestration.engine.state_branching import branch_state

    ctx, input_state, output_state, produced = causal_recorded_output_case
    branched = branch_state(
        output_state, write_paths=("artifacts_index",), enforce_write_scope=True
    ).state
    current_ref = branched.artifacts_index[ARTIFACT_CAUSAL_REPORT_REF]
    branched.artifacts_index[ARTIFACT_CAUSAL_REPORT_REF] = current_ref.model_dump(mode="json")

    outcome = owner.materialize_causal_output_contract(
        ctx=ctx,
        input_state=input_state,
        output_state=branched,
        produced=produced,
        supporting_artifacts={},
    )
    owner.RunCausalEvaluationNode().verify_output_dispositions(
        ctx=ctx, input_state=input_state, outcome=outcome
    )


def test_causal_output_contract_fails_closed_on_malformed_structured_ref(
    causal_recorded_output_case,
):
    from pydantic import ValidationError

    from polisyos.scientist.nodes.builtins.simulate import run_causal_evaluation as owner
    from polisyos.scientist.orchestration.engine.state_branching import branch_state

    ctx, input_state, output_state, produced = causal_recorded_output_case
    branched = branch_state(
        output_state, write_paths=("artifacts_index",), enforce_write_scope=True
    ).state
    branched.artifacts_index[ARTIFACT_CAUSAL_REPORT_REF] = {
        "artifact_id": "sha256:" + "b" * 64,
        "kind": "ir.causal_effect_report",
    }

    with pytest.raises(ValidationError):
        owner.materialize_causal_output_contract(
            ctx=ctx,
            input_state=input_state,
            output_state=branched,
            produced=produced,
            supporting_artifacts={},
        )


@pytest.mark.parametrize("mutation", ["kind", "media_type", "profile", "foreign_ref"])
def test_causal_output_contract_rejects_nonemitted_ref_identity(
    causal_recorded_output_case, mutation
):
    from polisyos.core.artifacts import ArtifactRef
    from polisyos.scientist.nodes.builtins.simulate import run_causal_evaluation as owner
    from polisyos.scientist.orchestration.engine.state_branching import branch_state

    ctx, input_state, output_state, produced = causal_recorded_output_case
    branched = branch_state(
        output_state, write_paths=("artifacts_index",), enforce_write_scope=True
    ).state
    current_ref = ArtifactRef.model_validate(
        branched.artifacts_index[ARTIFACT_CAUSAL_REPORT_REF].model_dump(mode="json")
    )
    if mutation == "kind":
        foreign_ref = current_ref.model_copy(update={"kind": "foreign.causal_report"})
    elif mutation == "media_type":
        foreign_ref = current_ref.model_copy(update={"media_type": "application/octet-stream"})
    elif mutation == "profile":
        foreign_ref = current_ref.model_copy(
            update={"manifest_profile_sha256": "sha256:" + "a" * 64}
        )
    else:
        from polisyos.core.artifacts.store import PutOptions

        foreign_ref = ctx.store.put_json(
            {"foreign": "report"},
            PutOptions(kind=current_ref.kind, media_type="application/json"),
            canon_spec=CanonSpec(forbid_floats=False),
        )
    branched.artifacts_index[ARTIFACT_CAUSAL_REPORT_REF] = foreign_ref

    with pytest.raises(ValueError, match="output_not_emitted_current_attempt:causal_report_ref"):
        owner.materialize_causal_output_contract(
            ctx=ctx,
            input_state=input_state,
            output_state=branched,
            produced=produced,
            supporting_artifacts={},
        )


@pytest.mark.parametrize(
    "mutation",
    ["raw_member_now_present", "validity_now_enabled", "different_input", "refusal_reason"],
)
def test_causal_output_refusal_readback_checks_substance(causal_recorded_output_case, mutation):
    from polisyos.scientist.nodes.builtins.simulate import run_causal_evaluation as owner
    from tests.unit.runtime.quality.test_workspace_foundry_consumption import _rewrite_artifact

    ctx, input_state, _, _ = causal_recorded_output_case
    outcome = _materialized_causal_output(causal_recorded_output_case)
    if mutation == "raw_member_now_present":
        ref = outcome.state.artifacts_index["causal_method_result_ref"]
        outcome.state.artifacts_index["causal_method_result_ref"] = _rewrite_artifact(
            ctx.store,
            ref,
            lambda payload: payload.update({"hte_result": {"real_payload_required": True}}),
        )
    elif mutation == "validity_now_enabled":
        input_state.params["causal_validity"] = {"enabled": True}
    elif mutation == "different_input":
        input_state.run_id = "different-attempt"
    else:
        rows = list(outcome.output_dispositions)
        index = next(index for index, row in enumerate(rows) if row.disposition == "refused")
        changed = _rewrite_artifact(
            ctx.store,
            rows[index].artifact_ref,
            lambda payload: payload.update({"reason_code": "invented_reason"}),
        )
        rows[index] = rows[index].model_copy(update={"artifact_ref": changed})
        outcome = outcome.model_copy(update={"output_dispositions": tuple(rows)})
    with pytest.raises(ValueError):
        owner.RunCausalEvaluationNode().verify_output_dispositions(
            ctx=ctx, input_state=input_state, outcome=outcome
        )


def test_causal_output_contract_rejects_each_missing_required_output(causal_recorded_output_case):
    from polisyos.scientist.nodes.builtins.simulate import run_causal_evaluation as owner

    ctx, input_state, output_state, produced = causal_recorded_output_case
    required = {
        rule.output_key
        for rule in owner.RunCausalEvaluationNode().spec.output_rules
        if rule.availability == "required"
    }
    for key in required:
        changed = output_state.model_copy(deep=True)
        changed.artifacts_index.pop(key)
        with pytest.raises((ValueError, KeyError)):
            owner.materialize_causal_output_contract(
                ctx=ctx,
                input_state=input_state,
                output_state=changed,
                produced=produced,
                supporting_artifacts={},
            )


@pytest.mark.parametrize("mutation", ["kind", "media_type"])
def test_causal_output_refusal_readback_rejects_matching_wrong_manifest_header(
    causal_recorded_output_case, mutation
):
    from polisyos.scientist.nodes.builtins.simulate import run_causal_evaluation as owner

    ctx, input_state, _, _ = causal_recorded_output_case
    outcome = _materialized_causal_output(causal_recorded_output_case)
    rows = list(outcome.output_dispositions)
    index = next(index for index, row in enumerate(rows) if row.disposition == "refused")
    old_ref = rows[index].artifact_ref
    original_payload = ctx.store.get_bytes(old_ref)
    manifest = ctx.store.get_manifest(old_ref)
    if mutation == "kind":
        changed_manifest = manifest.model_copy(update={"kind": "foreign.node_output_refusal"})
    else:
        changed_manifest = manifest.model_copy(update={"media_type": "text/plain"})
    assert changed_manifest.artifact_schema == manifest.artifact_schema
    assert changed_manifest.producer == manifest.producer
    changed_ref = _write_same_bytes_selected_manifest_profile(
        ctx,
        original_ref=old_ref,
        payload=original_payload,
        manifest=changed_manifest,
    )

    rows[index] = rows[index].model_copy(update={"artifact_ref": changed_ref})
    changed_outcome = outcome.model_copy(
        update={
            "artifacts": [changed_ref if ref == old_ref else ref for ref in outcome.artifacts],
            "output_dispositions": tuple(rows),
        }
    )
    with pytest.raises(
        ValueError, match=f"causal_output_refusal_lineage_mismatch:{rows[index].output_key}"
    ):
        owner.RunCausalEvaluationNode().verify_output_dispositions(
            ctx=ctx, input_state=input_state, outcome=changed_outcome
        )


@pytest.mark.parametrize("mutation", ["drop_parent", "forge_role", "schema", "kind", "producer"])
def test_causal_output_refusal_readback_binds_actual_manifest(
    causal_recorded_output_case, mutation
):
    from polisyos.core.artifacts import InputRef, ProducerInfo, SchemaInfo
    from polisyos.scientist.nodes.builtins.simulate import run_causal_evaluation as owner

    ctx, input_state, _, _ = causal_recorded_output_case
    outcome = _materialized_causal_output(causal_recorded_output_case)
    rows = list(outcome.output_dispositions)
    index = next(index for index, row in enumerate(rows) if row.disposition == "refused")
    ref = rows[index].artifact_ref
    original_payload = ctx.store.get_bytes(ref)
    manifest = ctx.store.get_manifest(ref)
    if mutation == "drop_parent":
        changed = manifest.model_copy(update={"inputs": manifest.inputs[1:]})
    elif mutation == "forge_role":
        changed = manifest.model_copy(
            update={
                "inputs": [
                    InputRef(artifact_id=row.artifact_id, role="forged:" + str(row.role))
                    for row in manifest.inputs
                ]
            }
        )
    elif mutation == "schema":
        changed = manifest.model_copy(
            update={"artifact_schema": SchemaInfo(name="forged.refusal", version="1.0")}
        )
    elif mutation == "kind":
        changed = manifest.model_copy(update={"kind": "forged.refusal"})
    else:
        changed = manifest.model_copy(
            update={"producer": ProducerInfo(component="other.owner", version="1.0")}
        )
    changed_ref = _write_same_bytes_selected_manifest_profile(
        ctx,
        original_ref=ref,
        payload=original_payload,
        manifest=changed,
    )
    rows[index] = rows[index].model_copy(update={"artifact_ref": changed_ref})
    changed_outcome = outcome.model_copy(
        update={
            "artifacts": [changed_ref if item == ref else item for item in outcome.artifacts],
            "output_dispositions": tuple(rows),
        }
    )
    with pytest.raises(
        ValueError, match=f"causal_output_refusal_lineage_mismatch:{rows[index].output_key}"
    ):
        owner.RunCausalEvaluationNode().verify_output_dispositions(
            ctx=ctx, input_state=input_state, outcome=changed_outcome
        )
