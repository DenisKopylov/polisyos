"""Public simulate run simulation module API."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import ValidationError

from polisyos.common.logger import get_logger
from polisyos.core.artifacts import PutOptions, artifact_ref_identity_key, load_core_json_artifact
from polisyos.core.artifacts import (
    ensure_ir_artifact_store as _ensure_ir_artifact_store,
)
from polisyos.core.artifacts.manifest import (
    ArtifactRef,
    ArtifactTenantContextInfo,
    ProducerInfo,
    SchemaInfo,
)
from polisyos.core.components import (
    Capability,
    ComponentId,
    ComponentKind,
    ComponentMetadata,
)
from polisyos.core.contracts import (
    RetainedFabricInputScope,
    RetainedFabricInputScopeProjection,
    RetainedFabricInputSource,
    load_resolved_input_binding_manifest,
)
from polisyos.core.contracts.foundry import (
    ExecPlanRef,
    ExecuteRequest,
    FoundryExecConfig,
    FoundryInputBindings,
    FoundryInputBindingsRef,
    ParameterOverrideBundleRef,
    SimulationResult,
    SimulationResultRef,
)
from polisyos.core.contracts.variable_binding import (
    FabricMeasurementOccurrence,
    SelectedVariableBindingRef,
    load_scoped_measurement_occurrence,
)
from polisyos.core.observability import get_metrics
from polisyos.foundry.data_plane import load_input_bindings
from polisyos.foundry.methods.catalog.causal.strategic import evaluate_strategic_hook
from polisyos.ir.analytics.phase4_dynamics import (
    Phase4DynamicsGate,
    Phase4DynamicsGateError,
)
from polisyos.ir.analytics.simulation_proof_bridge import (
    SimulationProofBridgeArtifacts,
    build_simulation_proof_bridge_artifacts,
)
from polisyos.scientist.nodes.builtins import errors as node_errors
from polisyos.scientist.nodes.builtins.c6c_runtime_support import (
    build_runtime_abstraction_metadata,
    load_runtime_abstraction_certificate,
    maybe_materialize_policy_override_bundle,
    persist_runtime_strategic_artifacts,
    resolve_baseline_policy_value,
)
from polisyos.scientist.nodes.builtins.decide.policy_runtime_support import (
    ensure_policy_candidate_ref,
    load_simulation_metrics,
)
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_ABSTRACTION_CERTIFICATE_REF,
    ARTIFACT_CAUSAL_EVIDENCE_BUNDLE_REF,
    ARTIFACT_CAUSAL_QUERY_RESULT_REF,
    ARTIFACT_CAUSAL_READINESS_BUNDLE_REF,
    ARTIFACT_CAUSAL_VALIDITY_BUNDLE_REF,
    ARTIFACT_CONSTRAINT_REPORT_REF,
    ARTIFACT_ENVIRONMENT_MANIFEST_REF,
    ARTIFACT_EXEC_PLAN_REF,
    ARTIFACT_INTERFACE_MAPPING_REF,
    ARTIFACT_LOWERED_IR_REF,
    ARTIFACT_METHOD_EXECUTION_BUNDLE_REF,
    ARTIFACT_METHOD_METRIC_BINDING_SET_REF,
    ARTIFACT_METRICS_REF,
    ARTIFACT_PROGRAM_GRAPH_REF,
    ARTIFACT_PROOF_BUNDLE_REF,
    ARTIFACT_PROOF_COMPOSABILITY_CERTIFICATE_REF,
    ARTIFACT_PROOF_WITNESS_INDEX_REF,
    ARTIFACT_RETAINED_FABRIC_INPUT_SCOPE_REF,
    ARTIFACT_SBOM_REF,
    ARTIFACT_SIMULATION_CALIBRATION_RECEIPT_REF,
    ARTIFACT_SIMULATION_PROOF_BRIDGE_REF,
    ARTIFACT_SIMULATION_RESULT_REF,
    ARTIFACT_STATE_DELTA_REF,
    ARTIFACT_STATE_SNAPSHOT_REF,
    ARTIFACT_STRATEGIC_RESPONSE_BUNDLE_REF,
    ARTIFACT_STRATEGIC_SCM_REF,
    ARTIFACT_TEE_ATTESTATION_REF,
    INPUT_INPUT_BINDINGS_REF,
    INPUT_PARAMETER_OVERRIDE_BUNDLE_REF,
    INPUT_REGISTRY_BUNDLE_REF,
    INPUT_TRINITY_BUNDLE_REF,
)
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.protocol import (
    NodeError,
    NodeEvent,
    NodeOutcome,
    NodeSpec,
)
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.orchestration.engine.state_branching import branch_state
from polisyos.scientist.policy_design.schema import PolicyCandidateSchema

logger = get_logger(__name__)


def _default_metrics():
    return get_metrics()


_SIMULATION_VALIDATION_ERRORS = (TypeError, ValueError, ValidationError)
_SIMULATION_LOAD_ERRORS = (
    TypeError,
    ValueError,
    ValidationError,
    FileNotFoundError,
    OSError,
)

_METADATA = ComponentMetadata(
    component_id=ComponentId.parse("scientist.node_run_simulation@1.0.1"),
    kind=ComponentKind.SCIENTIST_NODE,
    abi_targets={"world_abi": "1.x"},
    display_name="Run Simulation",
    description="Execute Foundry exec plan against a data snapshot.",
    tags=["builtin", "simulate"],
    capabilities=Capability.SCIENTIST_NODE,
)

_SPEC = NodeSpec(
    metadata=_METADATA,
    state_reads=[
        f"artifacts_index.{ARTIFACT_EXEC_PLAN_REF}",
        f"artifacts_index.{ARTIFACT_LOWERED_IR_REF}",
        f"artifacts_index.{ARTIFACT_PROGRAM_GRAPH_REF}",
        f"artifacts_index.{ARTIFACT_ABSTRACTION_CERTIFICATE_REF}",
        f"artifacts_index.{ARTIFACT_INTERFACE_MAPPING_REF}",
        f"artifacts_index.{ARTIFACT_CAUSAL_READINESS_BUNDLE_REF}",
        f"artifacts_index.{ARTIFACT_CAUSAL_VALIDITY_BUNDLE_REF}",
        f"artifacts_index.{ARTIFACT_CAUSAL_QUERY_RESULT_REF}",
        f"artifacts_index.{ARTIFACT_PROOF_BUNDLE_REF}",
        f"inputs.{INPUT_INPUT_BINDINGS_REF}",
        f"inputs.{INPUT_PARAMETER_OVERRIDE_BUNDLE_REF}",
        f"inputs.{INPUT_REGISTRY_BUNDLE_REF}",
        f"inputs.{INPUT_TRINITY_BUNDLE_REF}",
        "params.policy_candidate_schema",
        "params.lex_policy_bundle_input",
        "params.capture_method_metric_environment",
        "params.simulation_method",
        "params.simulation_horizon",
        "params.horizon",
        "params.n_periods",
        "params.regime_shift_forecast_bundle",
        "params.regime_shift_forecast_bundle_ref",
        "params.strategic_scm",
        "params.strategic_payoff_tables",
        "params.macro_strategic_payoff_tables",
        "params.performative_loop_spec",
        "params.causal_query",
        "params.backtest_native_forecast_request_ref",
        "params.random_seed",
    ],
    state_writes=[
        f"inputs.{INPUT_PARAMETER_OVERRIDE_BUNDLE_REF}",
        f"artifacts_index.{ARTIFACT_SIMULATION_RESULT_REF}",
        f"artifacts_index.{ARTIFACT_RETAINED_FABRIC_INPUT_SCOPE_REF}",
        f"artifacts_index.{ARTIFACT_METHOD_EXECUTION_BUNDLE_REF}",
        f"artifacts_index.{ARTIFACT_METHOD_METRIC_BINDING_SET_REF}",
        f"artifacts_index.{ARTIFACT_METRICS_REF}",
        "artifacts_index.backtest_native_forecast_ref",
        f"artifacts_index.{ARTIFACT_STATE_DELTA_REF}",
        f"artifacts_index.{ARTIFACT_STATE_SNAPSHOT_REF}",
        f"artifacts_index.{ARTIFACT_CONSTRAINT_REPORT_REF}",
        f"artifacts_index.{ARTIFACT_ENVIRONMENT_MANIFEST_REF}",
        f"artifacts_index.{ARTIFACT_TEE_ATTESTATION_REF}",
        f"artifacts_index.{ARTIFACT_SBOM_REF}",
        f"artifacts_index.{ARTIFACT_CAUSAL_EVIDENCE_BUNDLE_REF}",
        f"artifacts_index.{ARTIFACT_PROOF_BUNDLE_REF}",
        f"artifacts_index.{ARTIFACT_PROOF_WITNESS_INDEX_REF}",
        f"artifacts_index.{ARTIFACT_PROOF_COMPOSABILITY_CERTIFICATE_REF}",
        f"artifacts_index.{ARTIFACT_SIMULATION_CALIBRATION_RECEIPT_REF}",
        f"artifacts_index.{ARTIFACT_SIMULATION_PROOF_BRIDGE_REF}",
        f"artifacts_index.{ARTIFACT_STRATEGIC_SCM_REF}",
        f"artifacts_index.{ARTIFACT_STRATEGIC_RESPONSE_BUNDLE_REF}",
        "params.strategic_response",
        "params.strategic_response_source",
    ],
    produces=[
        ARTIFACT_SIMULATION_RESULT_REF,
        ARTIFACT_RETAINED_FABRIC_INPUT_SCOPE_REF,
        ARTIFACT_METHOD_EXECUTION_BUNDLE_REF,
        ARTIFACT_METHOD_METRIC_BINDING_SET_REF,
        ARTIFACT_METRICS_REF,
        "backtest_native_forecast_ref",
        ARTIFACT_STATE_DELTA_REF,
        ARTIFACT_STATE_SNAPSHOT_REF,
        ARTIFACT_CONSTRAINT_REPORT_REF,
        ARTIFACT_ENVIRONMENT_MANIFEST_REF,
        ARTIFACT_TEE_ATTESTATION_REF,
        ARTIFACT_SBOM_REF,
        ARTIFACT_CAUSAL_EVIDENCE_BUNDLE_REF,
        ARTIFACT_PROOF_BUNDLE_REF,
        ARTIFACT_PROOF_WITNESS_INDEX_REF,
        ARTIFACT_PROOF_COMPOSABILITY_CERTIFICATE_REF,
        ARTIFACT_SIMULATION_CALIBRATION_RECEIPT_REF,
        ARTIFACT_SIMULATION_PROOF_BRIDGE_REF,
        ARTIFACT_STRATEGIC_SCM_REF,
        ARTIFACT_STRATEGIC_RESPONSE_BUNDLE_REF,
    ],
)


@dataclass(frozen=True)
class RunSimulationNode:
    """Simulation-stage DAG node that executes the Foundry plan with materialized runtime bindings.

    Requires an execution plan, input bindings, and a configured Foundry port, then
    writes simulation results, metrics, state deltas, snapshots, constraint reports,
    and environment manifests back into workflow state.
    """

    exec_config: FoundryExecConfig = field(default_factory=FoundryExecConfig)
    return_selected_profile: bool = field(default=False, kw_only=True)

    @property
    def spec(self) -> NodeSpec:
        return _SPEC

    def bind(self, params: dict[str, Any]) -> RunSimulationNode:
        if not params:
            return self
        config = self.exec_config.model_copy(deep=False)
        for key, value in params.items():
            if key in config.model_fields:
                setattr(config, key, value)
        return replace(self, exec_config=config)

    def execute(self, ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
        from polisyos.core.artifacts import (
            load_core_json_artifact,
            validate_core_model_json_artifact,
        )

        injected_metrics = ctx.metrics if ctx.metrics is not None else None
        metrics = (
            injected_metrics
            if injected_metrics is not None
            and hasattr(injected_metrics, "record_slo_simulation_run")
            else _default_metrics()
        )
        method = str(state.params.get("simulation_method", "foundry.execute"))
        new_state = branch_state(
            state,
            write_paths=(
                f"inputs.{INPUT_PARAMETER_OVERRIDE_BUNDLE_REF}",
                f"artifacts_index.{ARTIFACT_SIMULATION_RESULT_REF}",
                f"artifacts_index.{ARTIFACT_RETAINED_FABRIC_INPUT_SCOPE_REF}",
                f"artifacts_index.{ARTIFACT_METHOD_EXECUTION_BUNDLE_REF}",
                f"artifacts_index.{ARTIFACT_METHOD_METRIC_BINDING_SET_REF}",
                f"artifacts_index.{ARTIFACT_METRICS_REF}",
                "artifacts_index.backtest_native_forecast_ref",
                f"artifacts_index.{ARTIFACT_STATE_DELTA_REF}",
                f"artifacts_index.{ARTIFACT_STATE_SNAPSHOT_REF}",
                f"artifacts_index.{ARTIFACT_CONSTRAINT_REPORT_REF}",
                f"artifacts_index.{ARTIFACT_ENVIRONMENT_MANIFEST_REF}",
                f"artifacts_index.{ARTIFACT_TEE_ATTESTATION_REF}",
                f"artifacts_index.{ARTIFACT_SBOM_REF}",
                f"artifacts_index.{ARTIFACT_CAUSAL_EVIDENCE_BUNDLE_REF}",
                f"artifacts_index.{ARTIFACT_PROOF_BUNDLE_REF}",
                f"artifacts_index.{ARTIFACT_PROOF_WITNESS_INDEX_REF}",
                f"artifacts_index.{ARTIFACT_PROOF_COMPOSABILITY_CERTIFICATE_REF}",
                f"artifacts_index.{ARTIFACT_SIMULATION_CALIBRATION_RECEIPT_REF}",
                f"artifacts_index.{ARTIFACT_SIMULATION_PROOF_BRIDGE_REF}",
                f"artifacts_index.{ARTIFACT_STRATEGIC_SCM_REF}",
                f"artifacts_index.{ARTIFACT_STRATEGIC_RESPONSE_BUNDLE_REF}",
                "params.strategic_response",
                "params.strategic_response_source",
            ),
        ).state
        for artifact_key in (
            ARTIFACT_SIMULATION_RESULT_REF,
            ARTIFACT_RETAINED_FABRIC_INPUT_SCOPE_REF,
            ARTIFACT_METHOD_EXECUTION_BUNDLE_REF,
            ARTIFACT_METHOD_METRIC_BINDING_SET_REF,
            "backtest_native_forecast_ref",
        ):
            new_state.artifacts_index.pop(artifact_key, None)
        materialized_artifacts = []
        runtime_events: list[NodeEvent] = []

        if ctx.foundry is None:
            error = NodeError(
                code=node_errors.ERROR_FOUNDATION_MISSING,
                message="Foundry port is not configured",
            )
            metrics.record_slo_simulation_run("error", method=method)
            return NodeOutcome(status="fail", state=new_state, error=error)

        input_bindings_ref = new_state.inputs.get(INPUT_INPUT_BINDINGS_REF)
        opened_bindings = None
        return_selected_profile = self.return_selected_profile
        if (
            not return_selected_profile
            and state.execution_profile in {"dev", "research"}
            and input_bindings_ref is not None
            and input_bindings_ref.manifest_profile_sha256 is not None
        ):
            try:
                selected_bindings = FoundryInputBindingsRef.model_validate(
                    input_bindings_ref.model_dump(mode="json")
                )
                opened_bindings = load_input_bindings(ctx.store, selected_bindings)
                return_selected_profile = opened_bindings.resolved_binding_manifest_ref is not None
            except _SIMULATION_LOAD_ERRORS as exc:
                error = NodeError(
                    code=node_errors.ERROR_INVALID_STATE,
                    message=f"Unable to open selected simulation input bindings: {exc}",
                )
                metrics.record_slo_simulation_run("error", method=method)
                return NodeOutcome(status="fail", state=new_state, error=error)

        try:
            materialized = maybe_materialize_policy_override_bundle(
                ctx,
                new_state,
                **({"return_selected_profile": True} if return_selected_profile else {}),
            )
        except _SIMULATION_VALIDATION_ERRORS as exc:
            error = NodeError(
                code=node_errors.ERROR_INVALID_STATE,
                message=f"Failed to materialize policy override bundle: {exc}",
            )
            metrics.record_slo_simulation_run("error", method=method)
            return NodeOutcome(status="fail", state=new_state, error=error)
        if materialized.bundle_ref is not None:
            new_state.inputs[INPUT_PARAMETER_OVERRIDE_BUNDLE_REF] = materialized.bundle_ref
            materialized_artifacts.append(materialized.bundle_ref)

        exec_plan_ref = new_state.artifacts_index.get(ARTIFACT_EXEC_PLAN_REF)
        if exec_plan_ref is None:
            error = NodeError(
                code=node_errors.ERROR_MISSING_INPUT,
                message="Missing exec_plan_ref for simulation",
                details={"required": ARTIFACT_EXEC_PLAN_REF},
            )
            metrics.record_slo_simulation_run("error", method=method)
            return NodeOutcome(status="fail", state=new_state, error=error)

        if input_bindings_ref is None:
            error = NodeError(
                code=node_errors.ERROR_MISSING_INPUT,
                message=("Missing input source for simulation: input_bindings_ref is required"),
                details={"required": [INPUT_INPUT_BINDINGS_REF]},
            )
            metrics.record_slo_simulation_run("error", method=method)
            return NodeOutcome(status="fail", state=new_state, error=error)

        registry_ref = new_state.inputs.get(INPUT_REGISTRY_BUNDLE_REF)
        parameter_override_bundle_ref = new_state.inputs.get(INPUT_PARAMETER_OVERRIDE_BUNDLE_REF)
        native_request_ref = state.params.get("backtest_native_forecast_request_ref")
        native_horizon: int | None = None
        if native_request_ref is not None:
            from polisyos.scientist.methods.backtesting.native_replay import load_native_request

            try:
                native_request = load_native_request(
                    ctx.store, ArtifactRef.model_validate(native_request_ref)
                )
                native_horizon = len(native_request.profile.time_index)
            except _SIMULATION_LOAD_ERRORS as exc:
                error = NodeError(
                    code=node_errors.ERROR_INVALID_STATE,
                    message=f"Native predictive request refused: {exc}",
                )
                metrics.record_slo_simulation_run("error", method=method)
                return NodeOutcome(status="fail", state=new_state, error=error)
        try:
            Phase4DynamicsGate().enforce(
                horizon=(
                    native_horizon
                    if native_horizon is not None
                    else int(
                        state.params.get(
                            "simulation_horizon",
                            state.params.get("horizon", state.params.get("n_periods", 1)),
                        )
                        or 1
                    )
                ),
                regime_bundle=state.params.get("regime_shift_forecast_bundle"),
                regime_bundle_ref=state.params.get("regime_shift_forecast_bundle_ref"),
                artifact_store=ctx.store,
                metadata={"surface": "scientist.run_simulation", "method": method},
            )
        except Phase4DynamicsGateError as exc:
            error = NodeError(
                code=exc.code,
                message=str(exc),
                details=exc.verdict.model_dump(mode="json"),
            )
            metrics.record_slo_simulation_run("error", method=method)
            return NodeOutcome(status="fail", state=new_state, error=error)

        capture_environment = state.params.get("capture_method_metric_environment", False)
        if type(capture_environment) is not bool:
            return NodeOutcome(
                status="fail",
                state=new_state,
                error=NodeError(
                    code=node_errors.ERROR_INVALID_STATE,
                    message="capture_method_metric_environment must be a boolean",
                ),
            )
        exec_config = self.exec_config.model_copy(
            update={"capture_env": True} if capture_environment else {}
        )
        try:
            if native_request_ref is not None:
                requested_seed = state.params.get("random_seed")
                if isinstance(requested_seed, bool) or not isinstance(requested_seed, int):
                    raise ValueError("native forecast requires an integer runtime seed")
                exec_config = FoundryExecConfig.model_validate(
                    {
                        **exec_config.model_dump(mode="python", exclude_unset=True),
                        "seed": requested_seed,
                    }
                )
            request = ExecuteRequest(
                exec_plan_ref=ExecPlanRef.model_validate(exec_plan_ref.model_dump(mode="json")),
                input_bindings_ref=FoundryInputBindingsRef.model_validate(
                    input_bindings_ref.model_dump(mode="json")
                ),
                registry_bundle_ref=registry_ref,
                parameter_override_bundle_ref=(
                    ParameterOverrideBundleRef.model_validate(
                        parameter_override_bundle_ref.model_dump(mode="json")
                    )
                    if parameter_override_bundle_ref is not None
                    else None
                ),
                exec_config=exec_config,
                **({"return_selected_profile": True} if return_selected_profile else {}),
            )
        except _SIMULATION_VALIDATION_ERRORS as exc:
            error = NodeError(
                code=node_errors.ERROR_INVALID_STATE,
                message=f"Simulation request is invalid: {exc}",
            )
            metrics.record_slo_simulation_run("error", method=method)
            return NodeOutcome(status="fail", state=new_state, error=error)

        tenant_context = None
        if native_request_ref is None:
            tenant_context = ctx.run.artifact_tenant_context()
            if tenant_context is None:
                result = ctx.foundry.execute(ctx.store, request)
            else:
                result = ctx.foundry.execute(
                    ctx.store, request, derived_tenant_context=tenant_context
                )
        else:
            from polisyos.scientist.methods.backtesting.native_replay import (
                execute_native_forecast,
            )

            try:
                result = execute_native_forecast(
                    ctx, request, ArtifactRef.model_validate(native_request_ref)
                )
            except _SIMULATION_LOAD_ERRORS as exc:
                error = NodeError(
                    code=node_errors.ERROR_FOUNDRY_EXECUTE_FAILED,
                    message=f"Native predictive replay refused: {exc}",
                )
                metrics.record_slo_simulation_run("error", method=method)
                return NodeOutcome(status="fail", state=new_state, error=error)

        artifacts = list(materialized_artifacts)
        simulation_payload: dict[str, Any] | None = None
        simulation_result = None

        if result.simulation_result_ref is not None:
            new_state.artifacts_index[ARTIFACT_SIMULATION_RESULT_REF] = result.simulation_result_ref
            artifacts.append(result.simulation_result_ref)

            try:
                raw_payload = ctx.store.get_bytes(result.simulation_result_ref)
                payload = load_core_json_artifact(
                    ctx.store,
                    result.simulation_result_ref,
                    raw_payload_bytes=raw_payload,
                )
                if isinstance(payload, dict):
                    simulation_payload = dict(payload)
                simulation_result = validate_core_model_json_artifact(
                    SimulationResult,
                    ctx.store,
                    result.simulation_result_ref,
                    raw_payload_bytes=raw_payload,
                )
                if simulation_result.state_snapshot_ref is not None:
                    new_state.artifacts_index[ARTIFACT_STATE_SNAPSHOT_REF] = (
                        simulation_result.state_snapshot_ref
                    )
            except _SIMULATION_LOAD_ERRORS as exc:
                simulation_payload = None
                logger.debug(
                    "Failed to load simulation result payload for runtime bookkeeping: %s",
                    exc,
                    exc_info=True,
                )
                runtime_events.append(
                    NodeEvent(
                        level="warn",
                        code="simulation_result_payload_invalid",
                        message=(
                            "Simulation result payload could not be loaded "
                            "for state snapshot bookkeeping"
                        ),
                        attrs={"reason": str(exc)},
                    )
                )

        bundle_ref = getattr(result, "method_execution_bundle_ref", None)
        if isinstance(bundle_ref, ArtifactRef):
            new_state.artifacts_index[ARTIFACT_METHOD_EXECUTION_BUNDLE_REF] = bundle_ref
            if bundle_ref not in artifacts:
                artifacts.append(bundle_ref)

        run_manifest_updates: dict[str, object] = {}
        for item in result.derived_refs:
            if item.ref not in artifacts:
                artifacts.append(item.ref)
            if item.role == "metrics":
                new_state.artifacts_index[ARTIFACT_METRICS_REF] = item.ref
            elif item.role == "backtest_native_forecast_ref":
                new_state.artifacts_index["backtest_native_forecast_ref"] = item.ref
            elif item.role == "state_delta":
                new_state.artifacts_index[ARTIFACT_STATE_DELTA_REF] = item.ref
            elif item.role == "constraint_report":
                new_state.artifacts_index[ARTIFACT_CONSTRAINT_REPORT_REF] = item.ref
            elif item.role == "method_metric_binding_set":
                new_state.artifacts_index[ARTIFACT_METHOD_METRIC_BINDING_SET_REF] = item.ref
            elif item.role == "method_execution_bundle":
                new_state.artifacts_index[ARTIFACT_METHOD_EXECUTION_BUNDLE_REF] = item.ref
            elif item.role == "environment_manifest":
                new_state.artifacts_index[ARTIFACT_ENVIRONMENT_MANIFEST_REF] = item.ref
                run_manifest_updates["environment_manifest_ref"] = item.ref
            elif item.role == "tee_attestation":
                new_state.artifacts_index[ARTIFACT_TEE_ATTESTATION_REF] = item.ref
                run_manifest_updates["tee_attestation_ref"] = item.ref
            elif item.role == "sbom":
                new_state.artifacts_index[ARTIFACT_SBOM_REF] = item.ref
                run_manifest_updates["sbom_ref"] = item.ref

        if run_manifest_updates:
            ctx.run.update_manifest(**run_manifest_updates)

        if not result.ok:
            error = NodeError(
                code=node_errors.ERROR_FOUNDRY_EXECUTE_FAILED,
                message="Foundry execute failed",
                details={
                    "simulation_result_ref": getattr(
                        result.simulation_result_ref, "model_dump", lambda: None
                    )(),
                    "notes": list(result.notes),
                },
            )
            event = NodeEvent(level="error", message="Foundry execute returned ok=False")
            metrics.record_slo_simulation_run("error", method=method)
            return NodeOutcome(
                status="fail",
                state=new_state,
                artifacts=artifacts,
                events=[*runtime_events, event],
                error=error,
            )

        proof_events: list[NodeEvent] = []
        if result.simulation_result_ref is not None:
            try:
                bridge_output = _materialize_simulation_proof_bridge(
                    ctx,
                    new_state,
                    simulation_result_ref=result.simulation_result_ref,
                    simulation_payload=simulation_payload,
                    method=method,
                )
            except _SIMULATION_LOAD_ERRORS as exc:
                logger.debug(
                    "Failed to materialize simulation proof bridge: %s",
                    exc,
                    exc_info=True,
                )
                event = NodeEvent(
                    level="error",
                    code="simulation_proof_bridge_failed",
                    message="Simulation proof bridge could not be materialized",
                    attrs={"reason": str(exc)},
                )
                error = NodeError(
                    code=node_errors.ERROR_SIMULATION_PROOF_BRIDGE_FAILED,
                    message="Simulation proof bridge failed after Foundry execute",
                    details={
                        "simulation_result_ref": result.simulation_result_ref.model_dump(
                            mode="json"
                        ),
                        "reason": str(exc),
                    },
                )
                metrics.record_slo_simulation_run("error", method=method)
                return NodeOutcome(
                    status="fail",
                    state=new_state,
                    artifacts=artifacts,
                    events=[*runtime_events, event],
                    error=error,
                )
            else:
                _attach_simulation_proof_bridge(new_state, bridge_output)
                artifacts.extend(_simulation_proof_bridge_artifacts(bridge_output))
                proof_events.append(
                    NodeEvent(
                        level="info",
                        code="simulation_proof_bridge_materialized",
                        message="Simulation result linked to calibration receipt and proof bundle",
                        attrs={"certification_status": bridge_output.certification_status.value},
                    )
                )

        if _has_nan_signal(result):
            metrics.record_slo_simulation_run("nan", method=method)
        else:
            metrics.record_slo_simulation_run("ok", method=method)

        strategic_events: list[NodeEvent] = []
        if new_state.params.get("strategic_scm") is not None:
            hook_params = dict(new_state.params)
            abstraction_certificate = load_runtime_abstraction_certificate(
                ctx,
                new_state.artifacts_index,
            )
            if abstraction_certificate is not None:
                hook_params["abstraction_certificate"] = abstraction_certificate
            hook_summary, hook_warnings, _ = evaluate_strategic_hook(
                params=hook_params,
                baseline_policy_value=resolve_baseline_policy_value(
                    load_simulation_metrics(ctx, new_state) or simulation_payload
                ),
            )
            for warning in hook_warnings:
                strategic_events.append(
                    NodeEvent(
                        level="warn",
                        message=f"Strategic hook warning: {warning}",
                    )
                )

            candidate_ref = None
            candidate = _coerce_policy_candidate(new_state.params.get("policy_candidate_schema"))
            if candidate is not None:
                candidate_ref = ensure_policy_candidate_ref(
                    ctx,
                    new_state,
                    candidate,
                    None,
                )
            evidence_ref = new_state.artifacts_index.get(
                ARTIFACT_METRICS_REF
            ) or new_state.artifacts_index.get(ARTIFACT_SIMULATION_RESULT_REF)
            strategic_output = persist_runtime_strategic_artifacts(
                ctx,
                new_state,
                artifacts_index=dict(new_state.artifacts_index),
                candidate_ref=candidate_ref,
                evidence_ref=evidence_ref,
                evidence_role="metrics"
                if evidence_ref == new_state.artifacts_index.get(ARTIFACT_METRICS_REF)
                else "simulation_result",
                baseline_payload=load_simulation_metrics(ctx, new_state) or simulation_payload,
            )
            if strategic_output.strategic_scm_ref is not None:
                new_state.artifacts_index[ARTIFACT_STRATEGIC_SCM_REF] = (
                    strategic_output.strategic_scm_ref
                )
                artifacts.append(strategic_output.strategic_scm_ref)
            if strategic_output.strategic_response_bundle_ref is not None:
                new_state.artifacts_index[ARTIFACT_STRATEGIC_RESPONSE_BUNDLE_REF] = (
                    strategic_output.strategic_response_bundle_ref
                )
                artifacts.append(strategic_output.strategic_response_bundle_ref)
            final_summary = strategic_output.strategic_response_summary or hook_summary
            if final_summary is not None:
                final_summary = {
                    **dict(final_summary),
                    **build_runtime_abstraction_metadata(
                        ctx,
                        artifacts_index=new_state.artifacts_index,
                    ),
                }
                new_state.params["strategic_response"] = final_summary
                new_state.params["strategic_response_source"] = "run_simulation"
            for warning in strategic_output.warnings:
                strategic_events.append(
                    NodeEvent(
                        level="warn",
                        message=f"Strategic runtime warning: {warning}",
                    )
                )

        if (
            tenant_context is not None
            and tenant_context.cell_id is not None
            and result.simulation_result_ref is not None
            and simulation_result is not None
            and simulation_result.execution_source_status == "single_step_basis"
        ):
            try:
                scope_ref = _persist_retained_fabric_input_scope(
                    ctx,
                    tenant_context=tenant_context,
                    simulation_ref=result.simulation_result_ref,
                    bindings_ref=request.input_bindings_ref,
                    opened_bindings=opened_bindings,
                )
            except _SIMULATION_LOAD_ERRORS as exc:
                runtime_events.append(
                    NodeEvent(
                        level="warn",
                        code="retained_fabric_input_scope_not_established",
                        message="The retained input scope could not be verified",
                        attrs={"reason_type": type(exc).__name__},
                    )
                )
            else:
                if scope_ref is not None:
                    new_state.artifacts_index[ARTIFACT_RETAINED_FABRIC_INPUT_SCOPE_REF] = scope_ref
                    artifacts.append(scope_ref)

        return NodeOutcome(
            status="ok",
            state=new_state,
            artifacts=artifacts,
            events=[*runtime_events, *proof_events, *strategic_events],
        )


def _persist_retained_fabric_input_scope(
    ctx: ExecutionContext,
    *,
    tenant_context: ArtifactTenantContextInfo,
    simulation_ref: SimulationResultRef,
    bindings_ref: FoundryInputBindingsRef,
    opened_bindings: FoundryInputBindings | None,
) -> ArtifactRef | None:
    """Publish the replayed coordinates of the exact consumed Fabric bindings."""
    from polisyos.data_forge.read_api import catalog
    from polisyos.fabric import FabricFetchReceipt
    from polisyos.foundry.execute import admit_execution_source

    if (
        simulation_ref.manifest_profile_sha256 is None
        or bindings_ref.manifest_profile_sha256 is None
    ):
        return None
    bindings = opened_bindings or load_input_bindings(ctx.store, bindings_ref)
    selected_ref = bindings.resolved_binding_manifest_ref
    if selected_ref is None or bindings.registered_sql_admission_ref is not None:
        return None
    selection = load_resolved_input_binding_manifest(ctx.store, selected_ref)
    if selection.schema_version != "1.0":
        return None
    admission = admit_execution_source(ctx.store, simulation_ref)
    if (
        admission.mode != "single_step_basis"
        or admission.basis is None
        or admission.simulation_manifest.tenant_context != tenant_context
        or artifact_ref_identity_key(admission.basis.input_bindings_ref)
        != artifact_ref_identity_key(bindings_ref)
        or "source_currentness_not_established"
        not in (admission.semantic_input_limitation_codes or ())
    ):
        raise ValueError("retained_fabric_input_scope_execution_binding_not_established")
    rules = {rule.binding_id: rule for rule in bindings.rules}
    observations = []
    for row in selection.measurements:
        occurrence = load_scoped_measurement_occurrence(ctx.store, row.selected_occurrence_ref)
        if type(occurrence) is not FabricMeasurementOccurrence:
            return None
        rule = rules.get(row.binding_id)
        source = occurrence.source_selection
        if rule is None or rule.source_path != source.source_path:
            raise ValueError("retained_fabric_input_scope_rule_selection_mismatch")
        receipt = FabricFetchReceipt.model_validate(
            load_core_json_artifact(ctx.store, source.fetch_receipt_ref)
        )
        if artifact_ref_identity_key(receipt.catalog_binding_ref) != artifact_ref_identity_key(
            source.catalog_binding_ref
        ):
            raise ValueError("retained_fabric_input_scope_catalog_binding_mismatch")
        catalog_binding = catalog.CatalogFetchBinding.model_validate(
            load_core_json_artifact(ctx.store, source.catalog_binding_ref)
        )
        root = load_core_json_artifact(ctx.store, source.measurement_root_ref)
        if not isinstance(root, dict):
            raise ValueError("retained_fabric_input_scope_measurement_root_invalid")
        version = receipt.result.version
        facts = RetainedFabricInputSource.model_validate(
            {
                "occurrence_ref": row.selected_occurrence_ref,
                "data_snapshot_ref": source.snapshot_ref,
                "catalog_binding_ref": source.catalog_binding_ref,
                "fetch_receipt_ref": source.fetch_receipt_ref,
                "measurement_root_ref": source.measurement_root_ref,
                "catalog_dataset_id": catalog_binding.target.catalog_dataset_id,
                "distribution_id": catalog_binding.target.distribution_id,
                "observation_id": occurrence.observation_id,
                "source_version_strategy": version.strategy.value,
                "source_version": version.value,
                "row_index": source.row.index,
                "canonical_variable": source.canonical_variable,
                "target_slot_id": rule.target_slot_id,
                "canonical_value": Decimal(occurrence.canonical_value),
                "fetched_at": receipt.result.fetched_at,
                "source_agreement_checked_at": _retained_source_checked_at(root),
                "source_updated_at": receipt.result.source_updated_at,
            }
        )
        observations.append(
            RetainedFabricInputScope(
                binding_id=row.binding_id,
                scope=occurrence.source_scope,
                unit_id=occurrence.canonical_unit,
                source=facts,
            )
        )
    view = RetainedFabricInputScopeProjection(
        run_id=ctx.run.run_manifest.run_id,
        simulation_result_ref=SelectedVariableBindingRef.model_validate(
            simulation_ref.model_dump()
        ),
        input_bindings_ref=SelectedVariableBindingRef.model_validate(bindings_ref.model_dump()),
        resolved_binding_manifest_ref=selected_ref,
        observations=tuple(observations),
    )
    return ctx.store.put_json(
        view,
        PutOptions(
            kind=view.ARTIFACT_KIND,
            media_type=view.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(name=view.ARTIFACT_SCHEMA_NAME, version=view.ARTIFACT_SCHEMA_VERSION),
            producer=ProducerInfo(
                component=view.ARTIFACT_PRODUCER_COMPONENT,
                version=view.ARTIFACT_PRODUCER_VERSION,
            ),
            tenant_context=tenant_context,
            inputs=view.lineage_inputs(),
        ),
        return_selected_profile=True,
    )


def _retained_source_checked_at(root: dict[str, Any]) -> datetime:
    checked_at = root.get("source_agreement_checked_at")
    if not isinstance(checked_at, str):
        raise ValueError("retained_fabric_input_scope_check_time_missing")
    return datetime.fromisoformat(checked_at)


def _materialize_simulation_proof_bridge(
    ctx: ExecutionContext,
    state: ExperimentState,
    *,
    simulation_result_ref: ArtifactRef,
    simulation_payload: dict[str, Any] | None,
    method: str,
) -> SimulationProofBridgeArtifacts:
    metrics_ref = _state_or_payload_ref(
        state,
        ARTIFACT_METRICS_REF,
        simulation_payload,
        "metrics_ref",
    )
    state_snapshot_ref = _state_or_payload_ref(
        state,
        ARTIFACT_STATE_SNAPSHOT_REF,
        simulation_payload,
        "state_snapshot_ref",
    )
    causal_query = state.params.get("causal_query")
    return build_simulation_proof_bridge_artifacts(
        _ensure_ir_artifact_store(ctx.store),
        run_id=state.run_id,
        simulation_result_ref=simulation_result_ref,
        metrics_ref=metrics_ref,
        state_snapshot_ref=state_snapshot_ref,
        constraint_report_ref=state.artifacts_index.get(ARTIFACT_CONSTRAINT_REPORT_REF),
        environment_manifest_ref=state.artifacts_index.get(ARTIFACT_ENVIRONMENT_MANIFEST_REF),
        tee_attestation_ref=state.artifacts_index.get(ARTIFACT_TEE_ATTESTATION_REF),
        sbom_ref=state.artifacts_index.get(ARTIFACT_SBOM_REF),
        interface_mapping_ref=state.artifacts_index.get(ARTIFACT_INTERFACE_MAPPING_REF),
        causal_readiness_bundle_ref=state.artifacts_index.get(ARTIFACT_CAUSAL_READINESS_BUNDLE_REF),
        causal_validity_bundle_ref=state.artifacts_index.get(ARTIFACT_CAUSAL_VALIDITY_BUNDLE_REF),
        causal_query_ref=state.artifacts_index.get(ARTIFACT_CAUSAL_QUERY_RESULT_REF),
        base_proof_bundle_ref=state.artifacts_index.get(ARTIFACT_PROOF_BUNDLE_REF),
        simulation_payload=simulation_payload,
        causal_query=causal_query if isinstance(causal_query, str) else None,
        metadata={"simulation_method": method},
    )


def _state_or_payload_ref(
    state: ExperimentState,
    state_key: str,
    payload: dict[str, Any] | None,
    payload_key: str,
) -> ArtifactRef | None:
    ref = state.artifacts_index.get(state_key)
    if ref is not None:
        return ref
    if not isinstance(payload, dict):
        return None
    raw = payload.get(payload_key)
    if raw is None:
        return None
    return ArtifactRef.model_validate(raw)


def _attach_simulation_proof_bridge(
    state: ExperimentState,
    output: SimulationProofBridgeArtifacts,
) -> None:
    state.artifacts_index[ARTIFACT_SIMULATION_PROOF_BRIDGE_REF] = _to_core_ref(output.bridge_ref)
    state.artifacts_index[ARTIFACT_SIMULATION_CALIBRATION_RECEIPT_REF] = _to_core_ref(
        output.calibration_receipt_ref
    )
    state.artifacts_index[ARTIFACT_CAUSAL_EVIDENCE_BUNDLE_REF] = _to_core_ref(
        output.evidence_bundle_ref
    )
    state.artifacts_index[ARTIFACT_PROOF_BUNDLE_REF] = _to_core_ref(output.proof_bundle_ref)
    state.artifacts_index[ARTIFACT_PROOF_WITNESS_INDEX_REF] = _to_core_ref(output.witness_index_ref)
    state.artifacts_index[ARTIFACT_PROOF_COMPOSABILITY_CERTIFICATE_REF] = _to_core_ref(
        output.composability_certificate_ref
    )


def _simulation_proof_bridge_artifacts(
    output: SimulationProofBridgeArtifacts,
) -> list[ArtifactRef]:
    return [
        _to_core_ref(output.bridge_ref),
        _to_core_ref(output.calibration_receipt_ref),
        _to_core_ref(output.evidence_bundle_ref),
        _to_core_ref(output.proof_bundle_ref),
        _to_core_ref(output.witness_index_ref),
        _to_core_ref(output.composability_certificate_ref),
    ]


def _to_core_ref(ref: Any) -> ArtifactRef:
    if isinstance(ref, ArtifactRef):
        return ref
    if hasattr(ref, "model_dump"):
        return ArtifactRef.model_validate(ref.model_dump(mode="json"))
    return ArtifactRef.model_validate(ref)


def _has_nan_signal(result: Any) -> bool:
    notes = getattr(result, "notes", None)
    if isinstance(notes, list):
        for note in notes:
            if isinstance(note, str) and "nan" in note.lower():
                return True
    return False


def _coerce_policy_candidate(payload: Any) -> PolicyCandidateSchema | None:
    if isinstance(payload, PolicyCandidateSchema):
        return payload
    if payload is None:
        return None
    try:
        return PolicyCandidateSchema.model_validate(payload)
    except _SIMULATION_VALIDATION_ERRORS:
        return None
