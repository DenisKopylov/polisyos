"""Produce a diagnostic risk-ratio candidate from a selected causal invocation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import numpy as np

from polisyos.common.serialization import to_python_data
from polisyos.core import artifacts
from polisyos.core.canon import CanonSpec, content_hash, to_canonical_bytes
from polisyos.core.components import Capability, ComponentId, ComponentKind, ComponentMetadata
from polisyos.foundry.methods.causal import HTEObservationalData, TMLEEstimator
from polisyos.ir import (
    ArtifactRefModel,
    CausalEffectReport,
    CausalMethod,
    CausalSensitivityResultRef,
    EstimandASTRef,
    EstimationStatus,
)
from polisyos.ir.analytics import (
    BinaryRiskSensitivityCandidate,
    BinaryRiskSensitivityResult,
    SensitivityResult,
    load_sensitivity_result,
    persist_sensitivity_result,
    validate_binary_event_estimand,
)
from polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation import (
    RunCausalEvaluationNode,
    _load_observational_data,
)
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_BINARY_RISK_SENSITIVITY_RESULT_REF,
    ARTIFACT_CAUSAL_METHOD_EVIDENCE_REF,
    ARTIFACT_CAUSAL_METHOD_RESULT_REF,
    ARTIFACT_SENSITIVITY_RESULT_REF,
    INPUT_CAUSAL_BINARY_EVENT_ESTIMAND_REF,
)
from polisyos.scientist.orchestration.engine.context import (
    _load_engine_owned_invocation_input_state,
)
from polisyos.scientist.orchestration.engine.producer_currentness import (
    resolve_engine_produced_artifact,
)
from polisyos.scientist.orchestration.engine.protocol import (
    NodeEvent,
    NodeOutcome,
    NodeOutputDisposition,
    NodeOutputRefusal,
    NodeOutputRule,
    OutputAwareNodeOutcome,
    OutputAwareNodeSpec,
)
from polisyos.scientist.orchestration.engine.state_branching import branch_state

if TYPE_CHECKING:
    from polisyos.scientist.orchestration.engine.context import ExecutionContext
    from polisyos.scientist.orchestration.engine.state import ExperimentState

_CAUSAL_OUTPUTS = (
    ARTIFACT_CAUSAL_METHOD_RESULT_REF,
    ARTIFACT_CAUSAL_METHOD_EVIDENCE_REF,
    ARTIFACT_SENSITIVITY_RESULT_REF,
)
_CANDIDATE_OUTPUT_PATH = f"artifacts_index.{ARTIFACT_BINARY_RISK_SENSITIVITY_RESULT_REF}"
_UNAVAILABLE = "binary_risk_sensitivity_not_established"
_REFUSAL_RULE = "polisyos.scientist.binary_risk_sensitivity.selected_source.v1"
_SPEC = OutputAwareNodeSpec(
    metadata=ComponentMetadata(
        component_id=ComponentId.parse("scientist.node_run_binary_risk_sensitivity@1.0.0"),
        kind=ComponentKind.SCIENTIST_NODE,
        abi_targets={"world_abi": "1.x"},
        display_name="Run Binary Risk Sensitivity",
        description="Recompute a diagnostic risk ratio from selected completed binary TMLE.",
        tags=["builtin", "simulate", "diagnostic"],
        capabilities=Capability.SCIENTIST_NODE,
    ),
    state_reads=[
        "run_id",
        "observational_data_ref",
        "params.random_seed",
        f"inputs.{INPUT_CAUSAL_BINARY_EVENT_ESTIMAND_REF}",
        *(f"artifacts_index.{key}" for key in _CAUSAL_OUTPUTS),
    ],
    state_writes=[_CANDIDATE_OUTPUT_PATH],
    produces=[ARTIFACT_BINARY_RISK_SENSITIVITY_RESULT_REF],
    output_rules=(
        NodeOutputRule(
            output_key=ARTIFACT_BINARY_RISK_SENSITIVITY_RESULT_REF,
            availability="owner_verified_refusal",
            verifier_rule_ref=_REFUSAL_RULE,
        ),
    ),
)
_METHOD_JSON_CANON = CanonSpec(forbid_floats=False)
_MAX_OBSERVATION_BYTES = 512 * 1024
_SELECTION_ERRORS = (
    AttributeError,
    KeyError,
    OSError,
    OverflowError,
    StopIteration,
    TypeError,
    ValueError,
)
_REFUSAL_SCHEMA = artifacts.SchemaInfo(name="polisyos.scientist.NodeOutputRefusal", version="1.0")
_REFUSAL_PRODUCER = artifacts.ProducerInfo(
    component=str(_SPEC.metadata.component_id), version=_REFUSAL_RULE
)


def _require_current_causal_outputs(
    ctx: ExecutionContext, state: ExperimentState, refs: tuple[artifacts.ArtifactRef, ...]
) -> None:
    current_input = _load_engine_owned_invocation_input_state(ctx, state)
    binding = ctx._engine_invocation
    if (
        current_input is None
        or binding is None
        or current_input.observational_data_ref != state.observational_data_ref
        or current_input.inputs.get(INPUT_CAUSAL_BINARY_EVENT_ESTIMAND_REF)
        != state.inputs.get(INPUT_CAUSAL_BINARY_EVENT_ESTIMAND_REF)
        or tuple(current_input.artifacts_index.get(key) for key in _CAUSAL_OUTPUTS) != refs
    ):
        raise ValueError("binary_sensitivity_selection_not_owner_linked")

    attempts = ctx.run.read_runtime_invocation_attempts()
    current = next(
        attempt
        for attempt in attempts
        if attempt.basis.attempt_id == binding.attempt_id and attempt.basis_ref == binding.basis_ref
    )
    if current.basis.component_id != str(_SPEC.metadata.component_id):
        raise ValueError("binary_sensitivity_invocation_owner_mismatch")
    producer_spec = RunCausalEvaluationNode().spec
    producer_id = str(producer_spec.metadata.component_id)
    producer = next(
        (
            attempt
            for attempt in reversed(attempts)
            if attempt.basis.node_alias == "run_causal_evaluation"
            and attempt.basis.component_id == producer_id
            and attempt.basis.workflow_spec_ref == current.basis.workflow_spec_ref
        ),
        None,
    )
    if (
        producer is None
        or producer.outcome is None
        or producer.outcome.status != "ok"
        or not set(map(artifacts.artifact_ref_identity_key, refs)).issubset(
            map(artifacts.artifact_ref_identity_key, producer.outcome.output_refs)
        )
        or not resolve_engine_produced_artifact(
            ctx,
            state,
            refs[0],
            expected_component_id=producer_id,
            expected_node_spec=producer_spec,
            source_read_paths=tuple(producer_spec.state_reads),
            expected_attempt_id=producer.basis.attempt_id,
            expected_basis_ref=producer.basis_ref,
        ).is_current
    ):
        raise ValueError("binary_sensitivity_causal_output_not_current")


def _selected_candidate(
    ctx: ExecutionContext, state: ExperimentState
) -> tuple[BinaryRiskSensitivityResult, artifacts.ArtifactRef]:
    source = state.observational_data_ref
    event = state.inputs[INPUT_CAUSAL_BINARY_EVENT_ESTIMAND_REF]
    result_ref, evidence_ref, base_ref = refs = tuple(
        state.artifacts_index[key] for key in _CAUSAL_OUTPUTS
    )
    if (
        source is None
        or any(ref.manifest_profile_sha256 is None for ref in (source, event, *refs))
        or result_ref.kind != "scientist.method_result.causal.treatment_effects"
        or evidence_ref.kind != "scientist.method_evidence"
        or base_ref.kind != "ir.sensitivity_result"
    ):
        raise ValueError("binary_sensitivity_selected_inputs_required")
    _require_current_causal_outputs(ctx, state, refs)

    for bound, role, selected in (
        (result_ref, "input:causal_observational_data", source),
        (evidence_ref, "method_result", result_ref),
        (base_ref, "causal_method_result", result_ref),
        (base_ref, "causal_method_evidence", evidence_ref),
    ):
        recorded = [row for row in ctx.store.get_manifest(bound).inputs if row.role == role]
        if recorded != [artifacts.input_ref_from_artifact_ref(selected, role=role)]:
            raise ValueError("binary_sensitivity_method_lineage_mismatch")

    ir_store = artifacts.ensure_ir_artifact_store(ctx.store)
    estimand_ref = EstimandASTRef.model_validate(event.model_dump(mode="json"))
    observation_ref = ArtifactRefModel.model_validate(source.model_dump(mode="json"))
    validate_binary_event_estimand(ir_store, estimand_ref, observation_ref)
    if ctx.store.get_manifest(source).byte_size > _MAX_OBSERVATION_BYTES:
        raise ValueError("binary_sensitivity_observation_size_exceeded")

    evidence = artifacts.load_core_json_artifact(ctx.store, evidence_ref)
    method = TMLEEstimator.signature.fqn
    seed = evidence["reproducibility"]["seed"]
    if (
        evidence["method_fqn"] != method
        or evidence["result_ref"] != str(result_ref.artifact_id)
        or evidence["method_result_ref"] != result_ref.model_dump(mode="json")
        or type(seed) is not int
        or seed != int(state.params.get("random_seed", 0) or 0)
    ):
        raise ValueError("binary_sensitivity_method_evidence_mismatch")

    saved_bytes = artifacts.read_core_json_artifact_bytes(ctx.store, result_ref)
    saved = artifacts.load_core_json_artifact(ctx.store, result_ref, raw_payload_bytes=saved_bytes)
    report = CausalEffectReport.model_validate(saved["report"])
    if (
        report.method is not CausalMethod.TMLE
        or report.status is not EstimationStatus.SUCCESS
        or report.point_estimate is None
    ):
        raise ValueError("binary_sensitivity_successful_tmle_required")

    data = _load_observational_data(ctx, state, method)
    replay = (
        TMLEEstimator.replay_selected_binary_risks(data, params=report.method_params)
        if isinstance(data, HTEObservationalData)
        else None
    )
    if replay is None or not isinstance(data, HTEObservationalData):
        raise ValueError("binary_sensitivity_replay_profile_unsupported")
    replayed_output, (risk_control, risk_treated) = replay
    if (
        to_canonical_bytes(to_python_data(replayed_output, sort_keys=True), _METHOD_JSON_CANON)
        != saved_bytes
    ):
        raise ValueError("binary_sensitivity_method_output_replay_mismatch")

    treatment = np.asarray(data.treatment).reshape(-1)
    outcome = np.asarray(data.outcome).reshape(-1)
    control = treatment == 0
    treated = treatment == 1
    candidate = BinaryRiskSensitivityCandidate(
        run_id=state.run_id,
        observational_data_ref=observation_ref,
        estimand_ref=estimand_ref,
        method_result_ref=ArtifactRefModel.model_validate(result_ref.model_dump(mode="json")),
        method_evidence_ref=ArtifactRefModel.model_validate(evidence_ref.model_dump(mode="json")),
        risk_control=risk_control,
        risk_treated=risk_treated,
        control_event_count=int(np.count_nonzero(outcome[control])),
        control_count=int(np.count_nonzero(control)),
        treated_event_count=int(np.count_nonzero(outcome[treated])),
        treated_count=int(np.count_nonzero(treated)),
    )
    base = load_sensitivity_result(
        ir_store, CausalSensitivityResultRef.model_validate(base_ref.model_dump(mode="json"))
    )
    if type(base) is not SensitivityResult:
        raise ValueError("binary_sensitivity_legacy_base_required")
    return BinaryRiskSensitivityResult.model_validate(
        {
            **base.model_dump(mode="json"),
            "schema_version": "1.1",
            "binary_risk_candidate": candidate,
        }
    ), base_ref


def _selected_output_refusal(state: ExperimentState) -> NodeOutputRefusal:
    event_ref = state.inputs.get(INPUT_CAUSAL_BINARY_EVENT_ESTIMAND_REF)
    previous = state.artifacts_index[ARTIFACT_BINARY_RISK_SENSITIVITY_RESULT_REF]
    return NodeOutputRefusal(
        node_id=str(_SPEC.metadata.component_id),
        output_key=ARTIFACT_BINARY_RISK_SENSITIVITY_RESULT_REF,
        verifier_rule_ref=_REFUSAL_RULE,
        reason_code=_UNAVAILABLE,
        premise_presence="absent" if event_ref is None else "value",
        input_state_hash=content_hash(
            to_canonical_bytes(state.model_dump(mode="json"), _METHOD_JSON_CANON), prefix=True
        ),
        node_spec_hash=content_hash(
            to_canonical_bytes(_SPEC.model_dump(mode="json"), _METHOD_JSON_CANON), prefix=True
        ),
        source_refs=tuple(
            ref for ref in (state.observational_data_ref, event_ref, previous) if ref is not None
        ),
        premise={"run_id": state.run_id},
    )


def _refuse_selected_output(ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
    """Retire this node's prior output while preserving the rest of the state."""
    key = ARTIFACT_BINARY_RISK_SENSITIVITY_RESULT_REF
    events = [
        NodeEvent(
            code=_UNAVAILABLE, message="Selected binary-risk sensitivity evidence is unavailable."
        )
    ]
    if key not in state.artifacts_index:
        return NodeOutcome(status="skip", state=state, events=events)
    refusal = _selected_output_refusal(state)
    refused_ref = ctx.store.put_json(
        refusal.model_dump(mode="json"),
        artifacts.PutOptions(
            kind="scientist.node_output_refusal",
            media_type="application/json",
            schema=_REFUSAL_SCHEMA,
            producer=_REFUSAL_PRODUCER,
        ),
        return_selected_profile=True,
    )
    updated = branch_state(state, write_paths=(_CANDIDATE_OUTPUT_PATH,)).state
    del updated.artifacts_index[key]
    return OutputAwareNodeOutcome(
        status="ok",
        state=updated,
        artifacts=[refused_ref],
        events=events,
        output_dispositions=(
            NodeOutputDisposition(output_key=key, disposition="refused", artifact_ref=refused_ref),
        ),
    )


@dataclass(frozen=True)
class RunBinaryRiskSensitivityNode:
    """Persist a selected, diagnostic-only sensitivity result beside the causal outputs."""

    @property
    def spec(self) -> OutputAwareNodeSpec:
        """Return the explicit selected-input and candidate-output contract."""
        return _SPEC

    def verify_output_dispositions(
        self,
        *,
        ctx: ExecutionContext,
        input_state: ExperimentState,
        outcome: OutputAwareNodeOutcome,
    ) -> None:
        """Reconcile the current producer evidence with the positive or refused port."""
        (row,) = outcome.output_dispositions
        key = ARTIFACT_BINARY_RISK_SENSITIVITY_RESULT_REF
        if row.output_key != key or outcome.artifacts != [row.artifact_ref]:
            raise ValueError("binary_sensitivity_disposition_binding_mismatch")
        try:
            selected, _ = _selected_candidate(ctx, input_state)
        except _SELECTION_ERRORS:
            if row.disposition != "refused" or key in outcome.state.artifacts_index:
                raise ValueError("binary_sensitivity_refused_slot_mismatch") from None
            manifest = ctx.store.get_manifest(row.artifact_ref)
            actual = NodeOutputRefusal.model_validate(
                artifacts.load_core_json_artifact(ctx.store, row.artifact_ref)
            )
            if (
                manifest.kind != "scientist.node_output_refusal"
                or manifest.artifact_schema != _REFUSAL_SCHEMA
                or manifest.producer != _REFUSAL_PRODUCER
                or actual != _selected_output_refusal(input_state)
            ):
                raise ValueError("binary_sensitivity_refusal_basis_mismatch") from None
        else:
            if (
                row.disposition != "produced"
                or outcome.state.artifacts_index.get(key) != row.artifact_ref
            ):
                raise ValueError("binary_sensitivity_positive_slot_mismatch")
            actual = load_sensitivity_result(
                artifacts.ensure_ir_artifact_store(ctx.store),
                CausalSensitivityResultRef.model_validate(row.artifact_ref.model_dump(mode="json")),
            )
            if actual != selected:
                raise ValueError("binary_sensitivity_positive_basis_mismatch")

    def execute(self, ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
        """Replay the bounded diagnostic after the established causal evaluation."""
        key = ARTIFACT_BINARY_RISK_SENSITIVITY_RESULT_REF
        try:
            result, base_ref = _selected_candidate(ctx, state)
            inputs = [
                *result.binary_risk_candidate.lineage_inputs(),
                artifacts.input_ref_from_artifact_ref(base_ref, role="causal_base_sensitivity"),
            ]
            ref = persist_sensitivity_result(
                artifacts.ensure_ir_artifact_store(ctx.store),
                result,
                inputs=inputs,
                schema_version="1.1",
            )
        except _SELECTION_ERRORS:
            return _refuse_selected_output(ctx, state)
        output = artifacts.ArtifactRef.model_validate(ref.model_dump(mode="json"))
        updated = branch_state(state, write_paths=(_CANDIDATE_OUTPUT_PATH,)).state
        updated.artifacts_index[key] = output
        return OutputAwareNodeOutcome(
            status="ok",
            state=updated,
            artifacts=[output],
            output_dispositions=(
                NodeOutputDisposition(output_key=key, disposition="produced", artifact_ref=output),
            ),
        )


__all__ = ["RunBinaryRiskSensitivityNode"]
