"""Public simulate run causal evaluation module API."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from math import isclose
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any, Literal

import numpy as np
from pydantic import ValidationError

from polisyos.core import artifacts as core_artifacts
from polisyos.core.artifacts import ensure_ir_artifact_store as _ensure_ir_artifact_store
from polisyos.core.canon import CanonSpec, to_canonical_bytes
from polisyos.core.components import Capability, ComponentId, ComponentKind, ComponentMetadata
from polisyos.core.contracts import build_skip_blocker_record
from polisyos.foundry.data_plane import materialize_method_contract
from polisyos.foundry.methods import (
    MethodDispatcher,
    MethodRegistry,
    causal_worker_execution_context,
    validate_source_bound_causal_worker_response,
)
from polisyos.foundry.methods.catalog import (
    ensure_all_methods_registered as ensure_causal_methods_registered,
)
from polisyos.foundry.methods.causal import (
    DoWhyIdentifyEstimate,
    GraphCausalData,
    GraphCausalDataV1,
    HTEObservationalData,
    PanelObservationalData,
    RDDObservationalData,
    StaggeredDifferenceInDifferences,
    StandardDifferenceInDifferences,
    TMLEEstimator,
)
from polisyos.foundry.methods.selection import method_accepts_input_contract
from polisyos.ir.analytics.causal import (
    CausalEffectReport,
    CausalMethod,
    EstimationStatus,
    persist_causal_effect_report,
)
from polisyos.ir.analytics.hte import (
    HTEResult,
    PolicyRecommendation,
    persist_hte_result,
    persist_policy_recommendation,
)
from polisyos.ir.analytics.sensitivity import SensitivityResult, persist_sensitivity_result
from polisyos.ir.analytics.uncertainty import UncertaintyEnvelope, persist_uncertainty_envelope
from polisyos.ir.observation import OBSERVATION_METHOD_INPUT_KIND, ObservationMethodInputEnvelope
from polisyos.pdc import (
    EvalSafetyAdmissionChallenge,
    EvaluationExecutionContext,
    evaluation_safety_consumer_admission_is_verified,
)
from polisyos.scientist.compute.job_spec import JobResult, JobSpec
from polisyos.scientist.compute.runner import run_job
from polisyos.scientist.evidence.claims.projections import project_causal_effect_claims
from polisyos.scientist.evidence.claims.validators import is_claim_spine_enabled
from polisyos.scientist.methods.causal.validity import (
    is_causal_validity_enabled,
    persist_causal_validity_bundle,
)
from polisyos.scientist.nodes.builtins import errors as node_errors
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_CAUSAL_ENVELOPE_REF,
    ARTIFACT_CAUSAL_METHOD_EVIDENCE_REF,
    ARTIFACT_CAUSAL_METHOD_RESULT_REF,
    ARTIFACT_CAUSAL_REPORT_REF,
    ARTIFACT_CAUSAL_VALIDITY_BUNDLE_REF,
    ARTIFACT_CLAIMS_REF,
    ARTIFACT_HTE_RESULT_REF,
    ARTIFACT_POLICY_RECOMMENDATION_REF,
    ARTIFACT_SENSITIVITY_RESULT_REF,
    INPUT_UKRAINE_FOUNDRY_METHOD_BUNDLE_REF,
    INPUT_UKRAINE_SELECTED_METHOD_CONTRACT_REF,
)
from polisyos.scientist.orchestration.engine.context import ClaimCapableExecutionContext
from polisyos.scientist.orchestration.engine.protocol import (
    InputOutputAwareNodeSpec,
    NodeError,
    NodeEvent,
    NodeInputCondition,
    NodeInputRule,
    NodeOutcome,
    NodeOutputDisposition,
    NodeOutputRefusal,
    NodeOutputRule,
    NodeSpec,
    OutputAwareNodeOutcome,
)
from polisyos.scientist.orchestration.engine.state_branching import branch_state

if TYPE_CHECKING:
    from polisyos.scientist.orchestration.engine.context import ExecutionContext
    from polisyos.scientist.orchestration.engine.state import ExperimentState

_METADATA = ComponentMetadata(
    component_id=ComponentId.parse("scientist.node_run_causal_evaluation@2.0.0"),
    kind=ComponentKind.SCIENTIST_NODE,
    abi_targets={"world_abi": "1.x"},
    display_name="Run Causal Evaluation",
    description="Execute causal inference method job and persist report/envelope artifacts.",
    tags=["builtin", "simulate", "causal"],
    capabilities=Capability.SCIENTIST_NODE,
)

_CAUSAL_OUTPUT_KEYS = (
    ARTIFACT_CAUSAL_REPORT_REF,
    ARTIFACT_CAUSAL_ENVELOPE_REF,
    ARTIFACT_CAUSAL_METHOD_RESULT_REF,
    ARTIFACT_CAUSAL_METHOD_EVIDENCE_REF,
    ARTIFACT_CAUSAL_VALIDITY_BUNDLE_REF,
    ARTIFACT_CLAIMS_REF,
    ARTIFACT_HTE_RESULT_REF,
    ARTIFACT_POLICY_RECOMMENDATION_REF,
    ARTIFACT_SENSITIVITY_RESULT_REF,
)
_REQUIRED_CAUSAL_OUTPUT_KEYS = frozenset(
    {
        ARTIFACT_CAUSAL_REPORT_REF,
        ARTIFACT_CAUSAL_METHOD_RESULT_REF,
        ARTIFACT_CAUSAL_METHOD_EVIDENCE_REF,
    }
)

_UKRAINE_METHOD_SELECTION_CONFIG_KEY = "ukraine_foundry_method_selection"
_UKRAINE_METHOD_SELECTION_PATH = f"params.{_UKRAINE_METHOD_SELECTION_CONFIG_KEY}"
_UKRAINE_METHOD_SELECTION_CONTRACT_KEY_PATH = f"{_UKRAINE_METHOD_SELECTION_PATH}.contract_key"
_UKRAINE_METHOD_SELECTION_FQN_PATH = f"{_UKRAINE_METHOD_SELECTION_PATH}.method_fqn"
_UKRAINE_METHOD_SELECTED = (
    NodeInputCondition(path=_UKRAINE_METHOD_SELECTION_PATH, operator="present"),
)
_UKRAINE_D2_PANEL_SELECTED = (
    NodeInputCondition(
        path=_UKRAINE_METHOD_SELECTION_CONTRACT_KEY_PATH,
        operator="equals",
        value="d2_panel_observational",
    ),
)

_SPEC = InputOutputAwareNodeSpec(
    metadata=_METADATA,
    state_reads=[
        "run_id",
        "observational_data_ref",
        "causal_method_fqn",
        "causal_method_params",
        "params.random_seed",
        # The flat dotted flag key cannot be expressed as one dot-delimited state path.
        "params",
        "params.causal_method_fqn",
        "params.causal_method_params",
        "params.enable_causal_refutation",
        "params.causal_refutation_params",
        "params.enable_causal_sensitivity",
        "params.causal_sensitivity_params",
        "params.causal_validity",
        _UKRAINE_METHOD_SELECTION_PATH,
        _UKRAINE_METHOD_SELECTION_CONTRACT_KEY_PATH,
        _UKRAINE_METHOD_SELECTION_FQN_PATH,
        f"inputs.{INPUT_UKRAINE_FOUNDRY_METHOD_BUNDLE_REF}",
        f"inputs.{INPUT_UKRAINE_SELECTED_METHOD_CONTRACT_REF}",
        "artifacts_index.ukraine_foundry_intake_receipt_ref",
    ],
    input_rules=(
        NodeInputRule(path="run_id"),
        NodeInputRule(
            path="observational_data_ref",
            availability="optional",
            allow_null=True,
            required_when=_UKRAINE_D2_PANEL_SELECTED,
        ),
        NodeInputRule(
            path="causal_method_fqn",
            availability="optional",
            allow_null=True,
            required_when=_UKRAINE_D2_PANEL_SELECTED,
        ),
        NodeInputRule(path="causal_method_params", availability="optional", allow_null=True),
        NodeInputRule(path="params.random_seed", availability="optional", allow_null=True),
        NodeInputRule(path="params"),
        NodeInputRule(path="params.causal_method_fqn", availability="optional", allow_null=True),
        NodeInputRule(path="params.causal_method_params", availability="optional", allow_null=True),
        NodeInputRule(
            path="params.enable_causal_refutation", availability="optional", allow_null=True
        ),
        NodeInputRule(
            path="params.causal_refutation_params", availability="optional", allow_null=True
        ),
        NodeInputRule(
            path="params.enable_causal_sensitivity", availability="optional", allow_null=True
        ),
        NodeInputRule(
            path="params.causal_sensitivity_params", availability="optional", allow_null=True
        ),
        NodeInputRule(path="params.causal_validity", availability="optional", allow_null=True),
        NodeInputRule(
            path=_UKRAINE_METHOD_SELECTION_PATH, availability="optional", allow_null=True
        ),
        NodeInputRule(
            path=_UKRAINE_METHOD_SELECTION_CONTRACT_KEY_PATH,
            availability="optional",
            allow_null=True,
            required_when=_UKRAINE_METHOD_SELECTED,
        ),
        NodeInputRule(
            path=_UKRAINE_METHOD_SELECTION_FQN_PATH,
            availability="optional",
            allow_null=True,
            required_when=_UKRAINE_METHOD_SELECTED,
        ),
        NodeInputRule(
            path=f"inputs.{INPUT_UKRAINE_FOUNDRY_METHOD_BUNDLE_REF}",
            availability="optional",
            allow_null=True,
            required_when=_UKRAINE_METHOD_SELECTED,
        ),
        NodeInputRule(
            path=f"inputs.{INPUT_UKRAINE_SELECTED_METHOD_CONTRACT_REF}",
            availability="optional",
            allow_null=True,
            required_when=_UKRAINE_METHOD_SELECTED,
        ),
        NodeInputRule(
            path="artifacts_index.ukraine_foundry_intake_receipt_ref",
            availability="optional",
            allow_null=True,
            required_when=_UKRAINE_METHOD_SELECTED,
        ),
    ),
    state_writes=[
        "params.query_treatment",
        "params.claim_ledger_status",
        "params.claim_ledger_limitation_code",
        f"artifacts_index.{ARTIFACT_CAUSAL_REPORT_REF}",
        f"artifacts_index.{ARTIFACT_CAUSAL_ENVELOPE_REF}",
        f"artifacts_index.{ARTIFACT_CAUSAL_METHOD_RESULT_REF}",
        f"artifacts_index.{ARTIFACT_CAUSAL_METHOD_EVIDENCE_REF}",
        f"artifacts_index.{ARTIFACT_CAUSAL_VALIDITY_BUNDLE_REF}",
        f"artifacts_index.{ARTIFACT_CLAIMS_REF}",
        f"artifacts_index.{ARTIFACT_HTE_RESULT_REF}",
        f"artifacts_index.{ARTIFACT_POLICY_RECOMMENDATION_REF}",
        f"artifacts_index.{ARTIFACT_SENSITIVITY_RESULT_REF}",
    ],
    produces=list(_CAUSAL_OUTPUT_KEYS),
    output_rules=tuple(
        NodeOutputRule(output_key=key)
        if key in _REQUIRED_CAUSAL_OUTPUT_KEYS
        else NodeOutputRule(
            output_key=key,
            availability="owner_verified_refusal",
            verifier_rule_ref="polisyos.scientist.causal_output.v1:" + key,
        )
        for key in _CAUSAL_OUTPUT_KEYS
    ),
)

_MARKET_WIDE_TREATMENT_KEYWORDS: tuple[str, ...] = (
    "tax_rate",
    "monetary_policy",
    "interest_rate",
    "trade_policy",
    "exchange_rate",
    "minimum_wage",
    "fiscal_policy",
    "subsidy",
    "tariff",
    "regulation",
    "licensing",
    "antitrust",
    "market_wide",
)

_CAUSAL_EVALUATION_LOAD_ERRORS = (
    TypeError,
    ValueError,
    ValidationError,
    FileNotFoundError,
    OSError,
)
_CAUSAL_EVALUATION_VALIDATION_ERRORS = (TypeError, ValueError, ValidationError)
_UKRAINE_INTAKE_RECEIPT_KEY = "ukraine_foundry_intake_receipt_ref"
_EVAL_SAFETY_BLOCKER_PREFIX = "polisyos.eval_safety"


def _eval_safety_blocker(name: str) -> str:
    return f"{_EVAL_SAFETY_BLOCKER_PREFIX}.{name}@1.0.0"


def _actual_causal_input_identities(
    state: ExperimentState, *, store: core_artifacts.ArtifactStore
) -> tuple[tuple[str, str], ...]:
    """Resolve the complete input set under the maintained CAS byte-hash profile.

    This is input identity only. PDC semantic hashes and evaluation authority
    require their respective owner contracts; neither is inferred from a ref.
    """
    if state.observational_data_ref is None:
        raise ValueError("causal observational source missing")
    optional = (
        (
            state.inputs.get(INPUT_UKRAINE_SELECTED_METHOD_CONTRACT_REF),
            "foundry.ukraine_method_input",
        ),
        (
            state.inputs.get(INPUT_UKRAINE_FOUNDRY_METHOD_BUNDLE_REF),
            "foundry.ukraine_method_input_bundle",
        ),
        (state.artifacts_index.get(_UKRAINE_INTAKE_RECEIPT_KEY), "foundry.ukraine_intake_receipt"),
    )
    if any(ref is not None for ref, _ in optional) and not all(
        ref is not None for ref, _ in optional
    ):
        raise ValueError("causal staged input set incomplete")
    resolved: list[tuple[str, str]] = []
    root = _revalidate_causal_artifact_ref(state.observational_data_ref)
    selection = state.params.get(_UKRAINE_METHOD_SELECTION_CONFIG_KEY)
    for offered, expected_kind in ((root, None), *optional):
        if offered is None:
            continue
        ref = _to_core_artifact_ref(offered)
        assert ref is not None
        # Exact typed views matter when several manifests share physical bytes.
        raw = store.get_bytes(ref)
        manifest = core_artifacts.ArtifactManifest.model_validate(store.get_manifest(ref))
        digest = sha256(raw).hexdigest()
        if (
            str(manifest.artifact_id) != str(ref.artifact_id)
            or manifest.kind != ref.kind
            or manifest.media_type != ref.media_type
            or ref.media_type != "application/json"
            or (expected_kind is not None and ref.kind != expected_kind)
            or manifest.integrity.sha256 != digest
            or manifest.byte_size != len(raw)
            or str(ref.artifact_id) != "sha256:" + digest
            or not store.verify(ref).ok
        ):
            raise ValueError("causal input byte/manifest identity mismatch")
        # The direct D2 producer assigns the very same selected view to two
        # roles. Validate both roles, then challenge the verifier once per input.
        if (
            expected_kind == "foundry.ukraine_method_input"
            and isinstance(selection, Mapping)
            and selection.get("contract_key") == "d2_panel_observational"
            and selection.get("method_fqn") == state.causal_method_fqn
            and state.causal_method_fqn
            and core_artifacts.artifact_ref_identity_key(ref)
            == core_artifacts.artifact_ref_identity_key(root)
        ):
            continue
        resolved.append((str(ref.artifact_id), "sha256:" + digest))
    if len(resolved) != len({identity for identity, _ in resolved}):
        raise ValueError("causal input references duplicated")
    return tuple(resolved)


def _panel_matches_selection(
    state: ExperimentState,
    store: core_artifacts.ArtifactStore,
    *,
    selected: core_artifacts.ArtifactRef,
    observation: core_artifacts.ArtifactRef,
    method_fqn: str,
) -> bool:
    """Verify both direct and independently rooted observations before admission."""
    from polisyos.foundry.data_plane import load_selected_ukraine_panel_input

    direct = core_artifacts.artifact_ref_identity_key(
        observation
    ) == core_artifacts.artifact_ref_identity_key(selected)
    if not direct and (
        observation.kind != OBSERVATION_METHOD_INPUT_KIND
        or observation.artifact_id == selected.artifact_id
    ):
        return False
    panel = load_selected_ukraine_panel_input(
        store,
        selected_ref=selected,
        bundle_ref=_revalidate_causal_artifact_ref(
            state.inputs.get(INPUT_UKRAINE_FOUNDRY_METHOD_BUNDLE_REF)
        ),
        receipt_ref=_revalidate_causal_artifact_ref(
            state.artifacts_index.get(_UKRAINE_INTAKE_RECEIPT_KEY)
        ),
    )
    registry = MethodRegistry.get_instance()
    if registry.get_signature(method_fqn) is None:
        ensure_causal_methods_registered()
    if registry.get_signature(method_fqn) is None or not method_accepts_input_contract(
        registry.get(method_fqn), PanelObservationalData.contract_id
    ):
        return False
    if direct:
        return True
    envelope = ObservationMethodInputEnvelope.model_validate(
        core_artifacts.load_core_json_artifact(store, observation)
    )
    materialized = materialize_method_contract(
        contract_target=envelope.contract_target, contract_payload=envelope.contract_payload
    )
    return isinstance(materialized, PanelObservationalData) and _output_identity(
        panel
    ) == _output_identity(materialized) == _output_identity(envelope.contract_payload)


def _selected_foundry_input_issues(
    state: ExperimentState, *, store: core_artifacts.ArtifactStore
) -> tuple[str, ...]:
    """Return missing or mismatched paths in an explicit Ukraine method selection."""
    selection = state.params.get(_UKRAINE_METHOD_SELECTION_CONFIG_KEY)
    if selection is None:
        selected_contract_ref = state.inputs.get(INPUT_UKRAINE_SELECTED_METHOD_CONTRACT_REF)
        foundry_refs_present = any(
            (
                selected_contract_ref,
                state.inputs.get(INPUT_UKRAINE_FOUNDRY_METHOD_BUNDLE_REF),
                state.artifacts_index.get(_UKRAINE_INTAKE_RECEIPT_KEY),
            )
        )
        if selected_contract_ref is not None:
            return ("params.ukraine_foundry_method_selection:missing_for_selected_contract",)
        if foundry_refs_present and state.observational_data_ref is not None:
            return ("params.ukraine_foundry_method_selection:missing_for_mixed_inputs",)
        return ()
    selection_path = f"params.{_UKRAINE_METHOD_SELECTION_CONFIG_KEY}"
    if not isinstance(selection, Mapping):
        return (f"{selection_path}:invalid_mapping",)

    required_paths = [
        f"inputs.{INPUT_UKRAINE_FOUNDRY_METHOD_BUNDLE_REF}",
        f"inputs.{INPUT_UKRAINE_SELECTED_METHOD_CONTRACT_REF}",
        f"artifacts_index.{_UKRAINE_INTAKE_RECEIPT_KEY}",
    ]
    issues: list[str] = []
    contract_key = selection.get("contract_key")
    selected_method_fqn = selection.get("method_fqn")
    if not isinstance(contract_key, str) or not contract_key:
        issues.append(f"{selection_path}.contract_key:required")
    if not isinstance(selected_method_fqn, str) or not selected_method_fqn:
        issues.append(f"{selection_path}.method_fqn:required")

    for path in required_paths:
        if path.startswith("inputs."):
            value = state.inputs.get(path.removeprefix("inputs."))
        elif path.startswith("artifacts_index."):
            value = state.artifacts_index.get(path.removeprefix("artifacts_index."))
        else:
            value = getattr(state, path)
        if value is None:
            issues.append(path)

    branch_fields = (
        "observational_data_ref",
        "causal_method_fqn",
    )
    if contract_key == "d2_panel_observational":
        for path in branch_fields:
            if getattr(state, path) is None:
                issues.append(path)
        if (
            isinstance(selected_method_fqn, str)
            and state.causal_method_fqn is not None
            and state.causal_method_fqn != selected_method_fqn
        ):
            issues.append("causal_method_fqn:selection_mismatch")
        if not issues and isinstance(selected_method_fqn, str):
            try:
                if not _panel_matches_selection(
                    state,
                    store,
                    selected=_revalidate_causal_artifact_ref(
                        state.inputs.get(INPUT_UKRAINE_SELECTED_METHOD_CONTRACT_REF)
                    ),
                    observation=_revalidate_causal_artifact_ref(state.observational_data_ref),
                    method_fqn=selected_method_fqn,
                ):
                    issues.append("observational_data_ref:selected_contract_ref_mismatch")
            except _CAUSAL_EVALUATION_LOAD_ERRORS:
                issues.append("observational_data_ref:selected_contract_ref_invalid")
    elif contract_key:
        for path in branch_fields:
            if getattr(state, path) is not None:
                issues.append(f"{path}:stale_for_non_observational_selection")
    return tuple(dict.fromkeys(issues))


def _causal_evaluation_safety_blockers(
    ctx: ExecutionContext,
    state: ExperimentState,
    *,
    evaluator_owner_id: ComponentId,
) -> tuple[str, ...]:
    context: EvaluationExecutionContext | None = ctx.eval_safety_execution_context
    if context is None:
        return (_eval_safety_blocker("execution_context_missing"),)

    mode_resolution = context.mode_resolution
    if mode_resolution.status != "accepted":
        return (mode_resolution.blocker_code or _eval_safety_blocker("evaluation_mode_unknown"),)
    if context.evaluator_owner_id != evaluator_owner_id:
        return (_eval_safety_blocker("evaluator_owner_mismatch"),)

    try:
        actual_identities = _actual_causal_input_identities(state, store=ctx.store)
    except _CAUSAL_EVALUATION_LOAD_ERRORS:
        return (_eval_safety_blocker("execution_input_resolution_failed"),)
    context_identities = tuple(
        (ref.artifact_id, ref.content_hash) for ref in context.evaluation_input_refs
    )
    provenance_identities = tuple(
        (row.input_ref.artifact_id, row.input_ref.content_hash)
        for row in context.evaluation_input_provenance
    )
    inputs_bind = bool(
        actual_identities
        and len(actual_identities) == len(set(actual_identities))
        and len(context_identities) == len(set(context_identities))
        and len(provenance_identities) == len(set(provenance_identities))
        and set(actual_identities) == set(context_identities) == set(provenance_identities)
        and all(
            row.predicate_provenance in {"recomputed", "independently_reconciled"}
            for row in context.evaluation_input_provenance
        )
    )
    if not inputs_bind or context.attempt_class != "non_simulation":
        return (_eval_safety_blocker("execution_context_binding_mismatch"),)
    if context.evaluation_mode == "simulate_only":
        return (_eval_safety_blocker("simulation_provenance_not_established"),)

    verifier = ctx.eval_safety_verifier
    if verifier is None:
        return (_eval_safety_blocker("verifier_unresolved"),)
    challenge = EvalSafetyAdmissionChallenge.fresh(consumer_component_id=evaluator_owner_id)
    receipt = verifier.require_admission(context, challenge)
    if not evaluation_safety_consumer_admission_is_verified(receipt, context, challenge):
        return receipt.blocker_codes or (_eval_safety_blocker("consumer_admission_blocked"),)
    return ()


def _is_rdd_method(method_fqn: str) -> bool:
    return method_fqn.split("@", 1)[0] in {
        "causal.inference.regression_discontinuity",
        "causal.inference.regression_discontinuity_kernel_hc0",
    }


def _is_hte_method(method_fqn: str) -> bool:
    return (
        method_fqn.startswith("causal.hte.")
        or method_fqn.startswith("causal.targeting.")
        or method_fqn.split("@", 1)[0] == "causal.treatment_effects.tmle"
    )


def _is_dowhy_method(method_fqn: str) -> bool:
    return "dowhy_identify_estimate" in method_fqn


def _is_dowhy_method_v1(method_fqn: str) -> bool:
    return "dowhy_identify_estimate@1." in method_fqn


def _coerce_method_params(raw: object) -> dict[str, Any]:
    if isinstance(raw, dict):
        return {str(key): value for key, value in raw.items()}
    return {}


def _supports_dowhy_refutation(report: CausalEffectReport) -> bool:
    return report.method in {
        CausalMethod.DOWHY_BACKDOOR,
        CausalMethod.DOWHY_IV,
        CausalMethod.DOWHY_FRONTDOOR,
    }


def _coerce_refutation_input(
    data: (
        PanelObservationalData
        | RDDObservationalData
        | HTEObservationalData
        | GraphCausalData
        | GraphCausalDataV1
    ),
) -> GraphCausalData | None:
    if isinstance(data, GraphCausalData):
        return data
    if isinstance(data, GraphCausalDataV1):
        return GraphCausalData(
            data=data.data,
            column_names=list(data.column_names),
            treatment=data.treatment,
            outcome=data.outcome,
            graph_dot=data.graph_gml,
            graph_ref=data.graph_ref,
            covariates=list(data.covariates),
        )
    return None


def _coerce_sensitivity_input(
    data: (
        PanelObservationalData
        | RDDObservationalData
        | HTEObservationalData
        | GraphCausalData
        | GraphCausalDataV1
    ),
) -> GraphCausalData | None:
    if isinstance(data, (GraphCausalData, GraphCausalDataV1)):
        return _coerce_refutation_input(data)
    if not isinstance(data, HTEObservationalData):
        return None

    feature_names = (
        [str(item) for item in data.feature_names]
        if data.feature_names is not None
        else [f"x{idx}" for idx in range(data.covariates.shape[1])]
    )
    confounder_names: list[str] = []
    matrices = [
        np.asarray(data.treatment, dtype=float).reshape(-1, 1),
        np.asarray(data.outcome, dtype=float).reshape(-1, 1),
        np.asarray(data.covariates, dtype=float),
    ]
    if data.confounders is not None:
        confounder_names = (
            [str(item) for item in data.confounder_names]
            if data.confounder_names is not None
            else [f"w{idx}" for idx in range(data.confounders.shape[1])]
        )
        matrices.append(np.asarray(data.confounders, dtype=float))
    return GraphCausalData(
        data=np.column_stack(matrices),
        column_names=["treatment", "outcome", *feature_names, *confounder_names],
        treatment="treatment",
        outcome="outcome",
        covariates=[*feature_names, *confounder_names],
    )


_DOWHY_REFUTATION_FQN = "causal.refutation.dowhy_refute@1.0.0"
_REFUTATION_TUNING_PARAMS = frozenset(
    {
        "p_value_threshold",
        "effect_ratio_tolerance",
        "absolute_effect_tolerance",
        "data_subset_fraction",
        "bootstrap_num_simulations",
    }
)


def _unsupported_refutation_reason(
    report: CausalEffectReport,
    *,
    data: GraphCausalData | None,
    selected_params: dict[str, Any],
) -> str | None:
    if report.status != EstimationStatus.SUCCESS:
        return "selected_estimate_unsuccessful"
    if not _supports_dowhy_refutation(report):
        return "unsupported_refutation_method"
    if (
        selected_params.get("execution_profile") != "legacy-inprocess"
        or "worker" in report.metadata
    ):
        return "unsupported_refutation_execution_profile"
    # The in-process refuter currently estimates the 0-to-1 population ATE.
    contrast = {"control_value": 0, "treatment_value": 1, "target_units": "ate"}
    if any(
        params.get(key, expected) != expected
        for params in (selected_params, report.method_params)
        for key, expected in contrast.items()
    ):
        return "unsupported_refutation_target_or_contrast"
    if (
        report.estimand_type != "nonparametric-ate"
        or report.estimand != report.estimand_type
        or selected_params.get("estimand_type", "nonparametric-ate") != report.estimand_type
        or not report.identified_estimand
    ):
        return "unsupported_refutation_estimand"
    if selected_params.get("method_name", "backdoor.linear_regression") != report.inference_method:
        return "selected_refutation_method_mismatch"
    if data is None:
        return "unsupported_refutation_input"
    if (
        not (data.graph_dot and data.graph_dot.strip())
        or report.graph_ref != data.graph_ref
        or report.metadata.get("graph_supplied") is not True
    ):
        return "selected_refutation_graph_unbound"
    if (report.metadata.get("treatment"), report.metadata.get("outcome")) != (
        data.treatment,
        data.outcome,
    ):
        return "selected_refutation_target_mismatch"
    n_treated = int(np.count_nonzero(data.data[:, data.column_names.index(data.treatment)]))
    if (report.sample_size, report.n_treated, report.n_control) != (
        data.sample_size,
        n_treated,
        data.sample_size - n_treated,
    ):
        return "selected_refutation_data_mismatch"
    return None


def _read_bound_refutation_report(
    *,
    ctx: ExecutionContext,
    result: JobResult,
    inputs: dict[str, core_artifacts.ArtifactRef],
) -> CausalEffectReport:
    _reconcile_selected_causal_output(ctx=ctx, result=result)
    result_ref = _revalidate_causal_artifact_ref(result.method_result_ref)
    manifest = ctx.store.get_manifest(result_ref)
    for role, ref in inputs.items():
        expected = core_artifacts.input_ref_from_artifact_ref(ref, role=f"input:{role}")
        if [edge for edge in manifest.inputs if edge.role == expected.role] != [expected]:
            raise ValueError("refutation job input lineage mismatch")
    return CausalEffectReport.model_validate(result.final_state["report"])


def _refutation_report_mismatch(
    selected: CausalEffectReport, refuted: CausalEffectReport
) -> str | None:
    if refuted.status != EstimationStatus.SUCCESS:
        return "refutation_report_unsuccessful"
    report_fields = (
        "method",
        "inference_method",
        "estimand",
        "estimand_type",
        "identified_estimand",
        "graph_ref",
        "sample_size",
        "n_treated",
        "n_control",
    )
    metadata_fields = ("treatment", "outcome", "graph_supplied")
    if any(getattr(selected, key) != getattr(refuted, key) for key in report_fields) or any(
        selected.metadata.get(key) != refuted.metadata.get(key) for key in metadata_fields
    ):
        return "refutation_report_basis_mismatch"
    if not refuted.refutation_results:
        return "refutation_report_rows_missing"
    original = selected.point_estimate
    if (
        original is None
        or refuted.point_estimate is None
        or not isclose(original, refuted.point_estimate, rel_tol=1e-12)
        or any(
            not isclose(original, row.original_estimate, rel_tol=1e-12)
            for row in refuted.refutation_results
        )
    ):
        return "refutation_report_original_effect_mismatch"
    return None


def _run_dowhy_refutation(
    *,
    ctx: ExecutionContext,
    state: ExperimentState,
    report: CausalEffectReport,
    primary_spec: JobSpec,
    primary_result: JobResult,
    data: GraphCausalData | None,
    input_refs: list[core_artifacts.InputRef],
) -> tuple[CausalEffectReport | None, dict[str, Any]]:
    auto: dict[str, Any] = {
        "enabled": state.params.get("enable_causal_refutation", True) is not False,
        "attempted": False,
        "status": "skipped",
        "method_fqn": _DOWHY_REFUTATION_FQN,
    }
    if not auto["enabled"]:
        return None, auto
    reason = _unsupported_refutation_reason(
        report, data=data, selected_params=primary_spec.method_params
    )
    if reason is not None:
        return None, {**auto, "reason": reason}

    source = _revalidate_causal_artifact_ref(state.observational_data_ref)
    try:
        estimate_ref = _revalidate_causal_artifact_ref(primary_result.method_result_ref)
        _read_bound_refutation_report(
            ctx=ctx, result=primary_result, inputs={"dowhy_observational_data": source}
        )
    except (KeyError, OSError, TypeError, ValueError):
        return None, {**auto, "reason": "selected_refutation_result_unbound"}

    tuning = _coerce_method_params(state.params.get("causal_refutation_params"))
    params = {key: value for key, value in tuning.items() if key in _REFUTATION_TUNING_PARAMS}
    params.update(method_name=report.inference_method, estimand_type=report.estimand_type)
    spec = JobSpec(
        job_kind="method",
        method_fqn=_DOWHY_REFUTATION_FQN,
        method_params=params,
        input_refs={"dowhy_observational_data": source, "selected_estimate": estimate_ref},
        seed=primary_spec.seed,
    )
    auto["attempted"] = True
    result = run_job(spec, cas_root=ctx.store.root, method_state=data)
    if result.issues:
        return None, {**auto, "status": "failed", "issues": list(result.issues)}
    try:
        refuted = _read_bound_refutation_report(ctx=ctx, result=result, inputs=spec.input_refs)
    except (KeyError, OSError, TypeError, ValueError):
        return None, {**auto, "status": "failed", "reason": "refutation_result_unbound"}
    reason = _refutation_report_mismatch(report, refuted)
    if reason is not None:
        return None, {**auto, "status": "failed", "reason": reason}

    _append_input_ref(
        input_refs, artifact_ref=result.method_result_ref, role="causal_refutation_method_result"
    )
    _append_input_ref(
        input_refs,
        artifact_ref=result.method_evidence_ref,
        role="causal_refutation_method_evidence",
    )
    return refuted, {
        **auto,
        "status": "success",
        "refutation_tests_total": len(refuted.refutation_results),
        "refutation_tests_passed": len(refuted.verified_refutations),
    }


def _build_sensitivity_params(
    *,
    report: CausalEffectReport,
    state: ExperimentState,
    data: GraphCausalData,
) -> dict[str, Any]:
    """Bind sensitivity analysis to the selected estimate and observation count."""
    params = _coerce_method_params(state.params.get("causal_sensitivity_params"))
    params.update(
        point_estimate=report.point_estimate,
        confidence_interval=(
            list(report.confidence_interval) if report.confidence_interval is not None else None
        ),
        standard_error=report.standard_error,
        sample_size=data.sample_size,
        conversion_method="omit_e_value",
    )
    params.setdefault("covariates", list(data.covariates))
    # The current causal report carries no independently selected risk scale or baseline.
    params.pop("baseline_risk", None)
    return params


def _append_input_ref(
    refs: list[core_artifacts.InputRef],
    *,
    artifact_ref: object | None,
    role: str,
) -> None:
    ref = _to_core_artifact_ref(artifact_ref)
    if ref is not None:
        refs.append(core_artifacts.input_ref_from_artifact_ref(ref, role=role))


def _run_primary_causal_job(
    *,
    ctx: ExecutionContext,
    state: ExperimentState,
    spec: JobSpec,
    observational_data: Any,
) -> JobResult:
    """Bind the already-admitted input around the existing method runner.

    The evaluator calls this only after its separate EvalSafety admission.
    Resolving a CAS source here establishes numerical input identity, not
    evaluation permission, identification or real-world provenance.
    """
    from polisyos.core.artifacts import load_core_json_artifact

    source = _to_core_artifact_ref(state.observational_data_ref)
    if source is None:
        raise ValueError("primary causal job requires its actual observational source")
    is_dowhy = (spec.method_fqn or "").split("@", 1)[0] == (
        "causal.inference.dowhy_identify_estimate"
    )
    role = "dowhy_observational_data" if is_dowhy else "causal_observational_data"
    refs = dict(spec.input_refs)
    if role in refs and core_artifacts.artifact_ref_identity_key(refs[role]) != (
        core_artifacts.artifact_ref_identity_key(source)
    ):
        raise ValueError("primary causal job source reference mismatch")
    refs[role] = source
    bound_spec = spec.model_copy(update={"input_refs": refs})
    rdd_data = None
    if _is_rdd_method(spec.method_fqn or ""):
        rdd_data = _load_observational_data(ctx, state, spec.method_fqn)
        if not isinstance(observational_data, RDDObservationalData) or not isinstance(
            rdd_data, RDDObservationalData
        ):
            raise ValueError("selected RDD requires its typed observational source")
        if observational_data.model_dump(mode="json") != rdd_data.model_dump(mode="json"):
            raise ValueError("selected RDD materialization/source mismatch")
    tmle_data = None
    if (spec.method_fqn or "").split("@", 1)[0] == "causal.treatment_effects.tmle":
        tmle_data = _load_observational_data(ctx, state, spec.method_fqn)
        if not isinstance(observational_data, HTEObservationalData) or not isinstance(
            tmle_data, HTEObservationalData
        ):
            raise ValueError("selected TMLE requires its typed observational source")
        if observational_data.model_dump(mode="json") != tmle_data.model_dump(mode="json"):
            raise ValueError("selected TMLE materialization/source mismatch")
    if is_dowhy:
        with causal_worker_execution_context(store=ctx.store, source_ref=source):
            result = run_job(bound_spec, cas_root=ctx.store.root, method_state=observational_data)
        if not result.issues and spec.method_params.get("execution_profile", "dowhy-014") == (
            "dowhy-014"
        ):
            if result.method_result_ref is None:
                raise ValueError("selected DoWhy job has no persisted result")
            _reconcile_selected_causal_output(ctx=ctx, result=result)
            saved = load_core_json_artifact(ctx.store, result.method_result_ref)
            report = CausalEffectReport.model_validate(saved["report"])
            offered = CausalEffectReport.model_validate(result.final_state["report"])
            if report.model_dump(mode="json") != offered.model_dump(mode="json"):
                raise ValueError("selected DoWhy persisted/offered report mismatch")
            response = report.metadata.get("worker")
            if response is not None:
                validate_source_bound_causal_worker_response(
                    response=response,
                    state=observational_data,
                    store=ctx.store,
                    source_ref=source,
                )
                _verify_dowhy_worker_projection(
                    report,
                    response=response,
                    observational_data=observational_data,
                    params=spec.method_params,
                )
            elif report.status is EstimationStatus.SUCCESS:
                raise ValueError("selected DoWhy success lacks actual worker provenance")
    else:
        result = run_job(bound_spec, cas_root=ctx.store.root, method_state=observational_data)
    did_method = (spec.method_fqn or "").split("@", 1)[0]
    if not result.issues and did_method == "causal.treatment_effects.tmle":
        _reconcile_selected_causal_output(ctx=ctx, result=result)
        assert isinstance(tmle_data, HTEObservationalData)
        _verify_selected_tmle_projection(
            result.final_state,
            observational_data=tmle_data,
            params=spec.method_params,
        )
    if not result.issues and did_method in {
        "causal.inference.did.standard",
        "causal.inference.did.staggered",
    }:
        bound_data = _load_observational_data(ctx, state, spec.method_fqn)
        for current_data in (observational_data, bound_data):
            _verify_selected_did_diagnostics(
                result.final_state,
                observational_data=current_data,
                staggered=did_method == "causal.inference.did.staggered",
            )
            if did_method == "causal.inference.did.staggered":
                _verify_selected_did_target(
                    result.final_state,
                    observational_data=current_data,
                    params=spec.method_params,
                )
        _reconcile_selected_causal_output(
            ctx=ctx, result=result, observational_data=bound_data, spec=spec
        )
    if not result.issues and _is_rdd_method(spec.method_fqn or ""):
        _reconcile_selected_causal_output(
            ctx=ctx, result=result, observational_data=rdd_data, spec=spec
        )
    return result


def _verify_selected_tmle_projection(
    output: dict[str, Any],
    *,
    observational_data: HTEObservationalData,
    params: dict[str, Any],
) -> None:
    """Reconcile the report with its persisted native numerical result.

    This uses the maintained producer's projection, preserving its regular iid
    profile and unsupported-profile refusals. It establishes no identification,
    execution permission, or shared production resource admission.
    """
    report = CausalEffectReport.model_validate(output["report"])
    expected = TMLEEstimator.report_from_result(
        data=observational_data, params=params, result=output["result"]
    )
    if report.model_dump(mode="json") != expected.model_dump(mode="json"):
        raise ValueError("selected TMLE numerical report projection mismatch")
    if UncertaintyEnvelope.model_validate(output["envelope"]) != expected.to_uncertainty_envelope():
        raise ValueError("selected TMLE uncertainty projection mismatch")


def _reconcile_selected_causal_output(
    *,
    ctx: ExecutionContext,
    result: JobResult,
    observational_data: PanelObservationalData | RDDObservationalData | None = None,
    spec: JobSpec | None = None,
) -> None:
    """Reconcile complete peers and, for selected DiD/RDD, current source replay.

    The caller loads the admitted typed source.  Replaying the actual registered
    method with its declared backend, defaults and seed distinguishes coherent
    report/envelope substitution from correct numerical output.  It establishes
    neither empirical assumptions nor independent numerical-method validation.
    Other methods retain their own source/worker/native-result validators.
    """
    from polisyos.core.artifacts import load_core_json_artifact

    if result.method_result_ref is None:
        raise ValueError("selected causal job has no persisted result")
    saved = load_core_json_artifact(ctx.store, result.method_result_ref)
    report = CausalEffectReport.model_validate(saved["report"])
    offered = CausalEffectReport.model_validate(result.final_state["report"])
    if report.model_dump(mode="json") != offered.model_dump(mode="json"):
        raise ValueError("selected causal persisted/offered report mismatch")
    derived = report.to_uncertainty_envelope()
    if (
        UncertaintyEnvelope.model_validate(saved["envelope"]) != derived
        or UncertaintyEnvelope.model_validate(result.final_state["envelope"]) != derived
    ):
        raise ValueError("selected causal uncertainty projection mismatch")
    if (observational_data is None) != (spec is None):
        raise ValueError("selected causal source replay requires both source and request")
    if spec is not None:
        name = (spec.method_fqn or "").split("@", 1)[0]
        if name not in {"causal.inference.did.standard", "causal.inference.did.staggered"} and not (
            _is_rdd_method(name)
        ):
            raise ValueError("selected causal source replay requires a declared DiD/RDD method")
        registry = MethodRegistry.get_instance()
        resolved_name = spec.method_fqn or ""
        if spec.method_version and "@" not in resolved_name:
            resolved_name = f"{resolved_name}@{spec.method_version}"
        if registry.get_signature(resolved_name) is None:
            ensure_causal_methods_registered()
        owner = registry.get(resolved_name, version=spec.method_version)
        expected_output = (
            MethodDispatcher(enable_runtime_selection=False)
            .dispatch(
                method_class=owner,
                signature=owner.signature,
                state=observational_data,
                params=spec.method_params,
                seed=spec.seed,
            )
            .output
        )
        expected_report = CausalEffectReport.model_validate(expected_output["report"])
        if report.model_dump(mode="json") != expected_report.model_dump(mode="json"):
            raise ValueError("selected causal numerical report projection mismatch")
        if derived != expected_report.to_uncertainty_envelope():
            raise ValueError("selected causal numerical uncertainty projection mismatch")
        # DiD declares historical aliases as actual output ports.  They must not
        # diverge from the checked current report, including in persisted bytes.
        for payload in (saved, result.final_state):
            if "result" in expected_output and (
                CausalEffectReport.model_validate(payload.get("result")).model_dump(mode="json")
                != expected_report.model_dump(mode="json")
            ):
                raise ValueError("selected causal numerical report alias mismatch")
            if "uncertainty_envelope" in expected_output and (
                UncertaintyEnvelope.model_validate(payload.get("uncertainty_envelope")) != derived
            ):
                raise ValueError("selected causal numerical uncertainty alias mismatch")


def _verify_dowhy_worker_projection(
    report: CausalEffectReport,
    *,
    response: dict[str, Any],
    observational_data: GraphCausalData,
    params: dict[str, Any],
) -> None:
    """Reconcile the whole report through its single canonical producer projection."""
    expected = DoWhyIdentifyEstimate.report_from_worker_result(
        data=observational_data, params=params, response=response
    )
    if report.model_dump(mode="json") != expected.model_dump(mode="json"):
        raise ValueError("selected DoWhy report does not project its validated worker result")


def _verify_selected_did_target(
    output: Any, *, observational_data: PanelObservationalData, params: dict[str, Any]
) -> None:
    """Recompute the selected scalar's identity at its consuming boundary."""
    if not isinstance(output, dict) or "report" not in output:
        raise ValueError("selected DiD output is missing its report")
    report = CausalEffectReport.model_validate(output["report"])
    if report.status is not EstimationStatus.SUCCESS:
        return
    expected = StaggeredDifferenceInDifferences.target_contract(observational_data, params)
    if report.estimand != "theta_sel" or any(
        report.method_params.get(key) != value for key, value in expected.items()
    ):
        raise ValueError("selected DiD target does not bind the actual data and fixed periods")


def _verify_selected_did_diagnostics(
    output: Any, *, observational_data: PanelObservationalData, staggered: bool
) -> None:
    """Recompute the complete diagnostic basis and result at the actual reader."""
    if not isinstance(output, dict) or "report" not in output:
        raise ValueError("selected DiD output is missing its report")
    report = CausalEffectReport.model_validate(output["report"])
    if report.status is not EstimationStatus.SUCCESS and not report.diagnostics:
        # Invalid inputs refused before producing diagnostics remain invalid.
        return
    owner = StaggeredDifferenceInDifferences if staggered else StandardDifferenceInDifferences
    expected = owner._diagnostic_contract(observational_data)
    if any(report.method_params.get(key) != value for key, value in expected.items()):
        raise ValueError("selected DiD diagnostic basis/result does not bind current panel")
    if [diagnostic.model_dump(mode="json") for diagnostic in report.diagnostics] != expected[
        "diagnostic_contract"
    ]["diagnostics"]:
        raise ValueError("selected DiD diagnostics do not project the current panel")


def _to_core_artifact_ref(ref: object | None) -> core_artifacts.ArtifactRef | None:
    if ref is None:
        return None
    if isinstance(ref, core_artifacts.ArtifactRef):
        return ref
    model_dump = getattr(ref, "model_dump", None)
    if callable(model_dump):
        return core_artifacts.ArtifactRef.model_validate(model_dump(mode="json"))
    return core_artifacts.ArtifactRef.model_validate(ref)


def _revalidate_causal_artifact_ref(ref: object) -> core_artifacts.ArtifactRef:
    """Normalize a typed or structured ref through the canonical ArtifactRef owner."""
    normalized = _to_core_artifact_ref(ref)
    if normalized is None:
        raise ValueError("causal_artifact_ref_required")
    return core_artifacts.ArtifactRef.model_validate(normalized.model_dump(mode="json"))


def _load_observational_data(
    ctx: ExecutionContext,
    state: ExperimentState,
    method_fqn: str,
) -> (
    PanelObservationalData
    | RDDObservationalData
    | HTEObservationalData
    | GraphCausalData
    | GraphCausalDataV1
):
    from polisyos.core.artifacts import load_core_json_artifact

    if state.observational_data_ref is None:
        raise ValueError("observational_data_ref is required for causal evaluation")
    ref = _to_core_artifact_ref(state.observational_data_ref)
    assert ref is not None
    payload = load_core_json_artifact(ctx.store, ref)
    manifest = ctx.store.get_manifest(ref)
    envelope_fields = ObservationMethodInputEnvelope.model_fields
    schema_namespace = envelope_fields["schema_version"].default.rsplit(".", 1)[0] + "."
    discriminator = payload.get("schema_version") if isinstance(payload, dict) else None
    envelope_supplied = (
        ref.kind == OBSERVATION_METHOD_INPUT_KIND
        or manifest.kind == OBSERVATION_METHOD_INPUT_KIND
        or (
            isinstance(payload, dict)
            and bool((envelope_fields.keys() - {"schema_version"}) & payload.keys())
        )
        or (isinstance(discriminator, str) and discriminator.startswith(schema_namespace))
    )
    if envelope_supplied:
        if (
            ref.kind != OBSERVATION_METHOD_INPUT_KIND
            or manifest.kind != ref.kind
            or ref.media_type != "application/json"
            or manifest.media_type != ref.media_type
            or not ctx.store.verify(ref).ok
        ):
            raise ValueError("observational_envelope_artifact_identity_mismatch")
        envelope = ObservationMethodInputEnvelope.model_validate(payload)
        registry = MethodRegistry.get_instance()
        if registry.get_signature(method_fqn) is None:
            ensure_causal_methods_registered()
        if not method_accepts_input_contract(
            registry.get(method_fqn),
            envelope.contract_target.contract_id,
        ):
            raise ValueError("observational_envelope_method_contract_mismatch")
        data = materialize_method_contract(
            contract_target=envelope.contract_target,
            contract_payload=envelope.contract_payload,
        )
        if not isinstance(
            data,
            (
                PanelObservationalData,
                RDDObservationalData,
                HTEObservationalData,
                GraphCausalData,
                GraphCausalDataV1,
            ),
        ):
            raise ValueError("observational_envelope_causal_contract_required")
        return data
    if _is_rdd_method(method_fqn):
        return RDDObservationalData.model_validate(payload)
    if _is_hte_method(method_fqn):
        return HTEObservationalData.model_validate(payload)
    if _is_dowhy_method(method_fqn):
        if _is_dowhy_method_v1(method_fqn):
            return GraphCausalDataV1.model_validate(payload)
        return GraphCausalData.model_validate(payload)
    return PanelObservationalData.model_validate(payload)


def _extract_query_treatment(
    data: (
        PanelObservationalData
        | RDDObservationalData
        | HTEObservationalData
        | GraphCausalData
        | GraphCausalDataV1
    ),
    *,
    method_params: dict[str, Any],
) -> str | None:
    if isinstance(data, (GraphCausalData, GraphCausalDataV1)):
        candidate = str(data.treatment).strip()
        return candidate or None

    for key in ("treatment", "treatment_name", "query_treatment"):
        raw = method_params.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return None


def _infer_sutva_risk(query_treatment: str | None) -> str | None:
    if not query_treatment:
        return None
    lowered = query_treatment.lower()
    if any(keyword in lowered for keyword in _MARKET_WIDE_TREATMENT_KEYWORDS):
        return "high"
    return None


def _output_identity(value: object) -> str:
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json")
    return "sha256:" + sha256(to_canonical_bytes(value, CanonSpec(forbid_floats=False))).hexdigest()


def _load_output_contract_json(
    ctx: ExecutionContext, ref: core_artifacts.ArtifactRef
) -> dict[str, Any]:
    from polisyos.core.artifacts import load_core_json_artifact

    ref = core_artifacts.ArtifactRef.model_validate(ref)
    if not ctx.store.verify(ref).ok:
        raise ValueError("output_contract_cas_integrity_failed")
    manifest = ctx.store.get_manifest(ref)
    if manifest.kind != ref.kind or manifest.media_type != ref.media_type:
        raise ValueError("output_contract_ref_identity_mismatch")
    payload = load_core_json_artifact(ctx.store, ref)
    if not isinstance(payload, dict):
        raise ValueError("output_contract_source_object_required")
    return payload


def _recompute_failed_sensitivity(
    *,
    ctx: ExecutionContext,
    state: ExperimentState,
    report: CausalEffectReport,
    data: GraphCausalData,
    attempt_ref: core_artifacts.ArtifactRef | None,
) -> dict[str, Any]:
    """Re-run the actual auxiliary job; a status label is never a failure proof."""
    if attempt_ref is None:
        raise ValueError("sensitivity_failure_evidence_missing")
    offered = _load_output_contract_json(ctx, attempt_ref)
    spec = JobSpec(
        job_kind="method",
        method_fqn="causal.sensitivity.sensitivity_metrics@1.0.0",
        method_params=_build_sensitivity_params(report=report, state=state, data=data),
        seed=int(state.params.get("random_seed", 0) or 0),
    )
    if offered.get("spec") != spec.model_dump(mode="json"):
        raise ValueError("sensitivity_attempt_spec_mismatch")
    with TemporaryDirectory(prefix="causal-output-readback-") as temporary:
        replay = run_job(spec, cas_root=Path(temporary), method_state=data)
    if offered.get("result") != replay.model_dump(mode="json"):
        raise ValueError("sensitivity_attempt_result_not_reproduced")
    if replay.issues:
        return {"job_issues": replay.issues}
    output = replay.final_state
    if not isinstance(output, dict):
        return {"result_shape": "not_object"}
    if "sensitivity_result" not in output:
        return {"result_member": "absent"}
    if output["sensitivity_result"] is None:
        return {"result_member": "present_null"}
    try:
        SensitivityResult.model_validate(output["sensitivity_result"])
    except _CAUSAL_EVALUATION_VALIDATION_ERRORS:
        return {"result_member": "invalid_typed_payload"}
    raise ValueError("sensitivity_output_required_by_recomputed_job")


def _causal_output_refusal(
    *,
    ctx: ExecutionContext,
    input_state: ExperimentState,
    outcome: NodeOutcome,
    output_key: str,
    supporting_artifacts: dict[str, core_artifacts.ArtifactRef],
) -> NodeOutputRefusal:
    """Recompute one conditional premise from this attempt's actual source objects."""
    rule = next(row for row in _SPEC.output_rules if row.output_key == output_key)
    if rule.availability != "owner_verified_refusal":
        raise ValueError(f"required_output_missing:{output_key}")
    state = outcome.state
    result_ref = core_artifacts.ArtifactRef.model_validate(
        state.artifacts_index[ARTIFACT_CAUSAL_METHOD_RESULT_REF]
    )
    evidence_ref = core_artifacts.ArtifactRef.model_validate(
        state.artifacts_index[ARTIFACT_CAUSAL_METHOD_EVIDENCE_REF]
    )
    report_ref = core_artifacts.ArtifactRef.model_validate(
        state.artifacts_index[ARTIFACT_CAUSAL_REPORT_REF]
    )
    source = _load_output_contract_json(ctx, result_ref)
    _load_output_contract_json(ctx, evidence_ref)
    report = CausalEffectReport.model_validate(_load_output_contract_json(ctx, report_ref))
    sources = [result_ref, evidence_ref, report_ref]
    reason = ""
    presence: Literal["absent", "present_null", "value"] = "value"
    premise: dict[str, Any]
    member = {
        ARTIFACT_HTE_RESULT_REF: "hte_result",
        ARTIFACT_POLICY_RECOMMENDATION_REF: "policy_recommendation",
    }.get(output_key)
    if member is not None:
        if member not in source:
            presence = "absent"
        elif source[member] is None:
            presence = "present_null"
        else:
            raise ValueError(f"conditional_output_source_requires_value:{output_key}")
        reason = "method_output_member_unavailable"
        premise = {"member": member}
    elif output_key == ARTIFACT_CAUSAL_ENVELOPE_REF:
        if "envelope" in source and source["envelope"] is not None:
            raise ValueError("conditional_output_source_requires_value:causal_envelope_ref")
        if report.to_uncertainty_envelope() is not None:
            raise ValueError("conditional_output_report_requires_envelope")
        presence = "present_null" if "envelope" in source else "absent"
        reason = "report_envelope_projection_unavailable"
        premise = {
            "report_status": report.status.value,
            "point_estimate": report.point_estimate,
            "confidence_interval": report.confidence_interval,
        }
    elif output_key == ARTIFACT_CLAIMS_REF:
        enabled = is_claim_spine_enabled(input_state.params)
        owner_available = isinstance(ctx, ClaimCapableExecutionContext)
        if enabled and owner_available:
            raise ValueError("conditional_output_claim_owner_requires_ledger")
        reason = "claim_spine_disabled" if not enabled else "claim_ledger_owner_unavailable"
        premise = {"effective_enabled": enabled, "claim_owner_available": owner_available}
    else:
        method_fqn = input_state.causal_method_fqn or str(input_state.params["causal_method_fqn"])
        data = _load_observational_data(ctx, input_state, method_fqn)
        sources.append(input_state.observational_data_ref)
        if output_key == ARTIFACT_CAUSAL_VALIDITY_BUNDLE_REF:
            if is_causal_validity_enabled(state=input_state, observational_data=data):
                raise ValueError("conditional_output_validity_owner_requires_bundle")
            reason = "validity_disabled_by_effective_configuration"
            premise = {"effective_enabled": False}
        elif output_key == ARTIFACT_SENSITIVITY_RESULT_REF:
            base_report = CausalEffectReport.model_validate(source["report"])
            enabled = input_state.params.get("enable_causal_sensitivity", True) is not False
            if base_report.status != EstimationStatus.SUCCESS:
                reason = "base_method_not_successful"
                premise = {"base_status": base_report.status.value}
            elif not enabled:
                reason = "sensitivity_disabled_by_effective_configuration"
                premise = {"effective_enabled": False}
            else:
                sensitivity_input = _coerce_sensitivity_input(data)
                if sensitivity_input is None:
                    reason = "sensitivity_input_not_supported"
                    premise = {"input_type": type(data).__qualname__}
                else:
                    attempt_ref = supporting_artifacts.get("causal_sensitivity_attempt")
                    premise = _recompute_failed_sensitivity(
                        ctx=ctx,
                        state=input_state,
                        report=report,
                        data=sensitivity_input,
                        attempt_ref=attempt_ref,
                    )
                    assert attempt_ref is not None
                    sources.append(attempt_ref)
                    reason = "sensitivity_job_failure_reproduced"
        else:
            raise ValueError(f"conditional_output_verifier_unknown:{output_key}")
    assert rule.verifier_rule_ref is not None
    return NodeOutputRefusal(
        node_id=str(_SPEC.metadata.component_id),
        output_key=output_key,
        verifier_rule_ref=rule.verifier_rule_ref,
        reason_code=reason,
        premise_presence=presence,
        input_state_hash=_output_identity(input_state),
        node_spec_hash=_output_identity(_SPEC),
        source_refs=tuple(sources),
        premise=premise,
    )


def _persist_output_refusal(
    ctx: ExecutionContext, refusal: NodeOutputRefusal
) -> core_artifacts.ArtifactRef:
    return ctx.store.put_json(
        refusal.model_dump(mode="json"),
        core_artifacts.PutOptions(
            kind="scientist.node_output_refusal",
            media_type="application/json",
            schema=core_artifacts.SchemaInfo(
                name="polisyos.scientist.NodeOutputRefusal", version="1.0"
            ),
            producer=core_artifacts.ProducerInfo(
                component=refusal.node_id, version="polisyos.scientist.causal_output.v1"
            ),
            inputs=[
                core_artifacts.input_ref_from_artifact_ref(ref, role=f"source:{index}")
                for index, ref in enumerate(refusal.source_refs)
            ],
        ),
        canon_spec=CanonSpec(forbid_floats=False),
    )


def materialize_causal_output_contract(
    *,
    ctx: ExecutionContext,
    input_state: ExperimentState,
    output_state: ExperimentState,
    produced: list[core_artifacts.ArtifactRef],
    supporting_artifacts: dict[str, core_artifacts.ArtifactRef],
) -> OutputAwareNodeOutcome:
    """Complete the current causal output contract; this grants no EvalSafety authority."""
    current = list(produced)
    current_identities = {
        core_artifacts.artifact_ref_identity_key(_revalidate_causal_artifact_ref(ref))
        for ref in current
    }
    provisional = NodeOutcome(status="ok", state=output_state, artifacts=current)
    dispositions: list[NodeOutputDisposition] = []
    for output_key in _SPEC.produces:
        if output_key in output_state.artifacts_index:
            ref = _revalidate_causal_artifact_ref(output_state.artifacts_index[output_key])
            if core_artifacts.artifact_ref_identity_key(ref) not in current_identities:
                raise ValueError(f"output_not_emitted_current_attempt:{output_key}")
            dispositions.append(
                NodeOutputDisposition(
                    output_key=output_key,
                    disposition="produced",
                    artifact_ref=ref,
                )
            )
        else:
            refusal = _causal_output_refusal(
                ctx=ctx,
                input_state=input_state,
                outcome=provisional,
                output_key=output_key,
                supporting_artifacts=supporting_artifacts,
            )
            refusal_ref = _persist_output_refusal(ctx, refusal)
            current.append(refusal_ref)
            dispositions.append(
                NodeOutputDisposition(
                    output_key=output_key,
                    disposition="refused",
                    artifact_ref=refusal_ref,
                )
            )
    current.extend(supporting_artifacts.values())
    return OutputAwareNodeOutcome(
        status="ok",
        state=output_state,
        artifacts=current,
        output_dispositions=tuple(dispositions),
        supporting_artifacts=supporting_artifacts,
    )


@dataclass(frozen=True)
class RunCausalEvaluationNode:
    """Run causal evaluation node implementation."""

    @property
    def spec(self) -> NodeSpec:
        return _SPEC

    def verify_output_dispositions(
        self,
        *,
        ctx: ExecutionContext,
        input_state: ExperimentState,
        outcome: OutputAwareNodeOutcome,
    ) -> None:
        """Consult current source objects, never the offered refusal's status words."""
        rows = {row.output_key: row for row in outcome.output_dispositions}
        if len(rows) != len(outcome.output_dispositions) or set(rows) != set(self.spec.produces):
            raise ValueError("causal_output_disposition_population_mismatch")
        for key, row in rows.items():
            if row.disposition == "produced":
                state_ref = _revalidate_causal_artifact_ref(outcome.state.artifacts_index[key])
                disposition_ref = _revalidate_causal_artifact_ref(row.artifact_ref)
                if core_artifacts.artifact_ref_identity_key(
                    state_ref
                ) != core_artifacts.artifact_ref_identity_key(disposition_ref):
                    raise ValueError(f"causal_output_disposition_ref_mismatch:{key}")
                continue
            if key in outcome.state.artifacts_index:
                raise ValueError(f"refused_output_positive_slot_present:{key}")
            expected = _causal_output_refusal(
                ctx=ctx,
                input_state=input_state,
                outcome=outcome,
                output_key=key,
                supporting_artifacts=outcome.supporting_artifacts,
            )
            actual = NodeOutputRefusal.model_validate(
                _load_output_contract_json(ctx, row.artifact_ref)
            )
            actual_source_identities = tuple(
                core_artifacts.artifact_ref_identity_key(_revalidate_causal_artifact_ref(ref))
                for ref in actual.source_refs
            )
            expected_source_identities = tuple(
                core_artifacts.artifact_ref_identity_key(_revalidate_causal_artifact_ref(ref))
                for ref in expected.source_refs
            )
            if (
                actual.model_dump(mode="json", exclude={"source_refs"})
                != expected.model_dump(mode="json", exclude={"source_refs"})
                or actual_source_identities != expected_source_identities
            ):
                raise ValueError(f"causal_output_refusal_content_mismatch:{key}")
            manifest = ctx.store.get_manifest(row.artifact_ref)
            actual_lineage = tuple(
                core_artifacts.InputRef.model_validate(
                    input_ref.model_dump(mode="json")
                ).model_dump(mode="json")
                for input_ref in manifest.inputs
            )
            expected_lineage = tuple(
                core_artifacts.InputRef.model_validate(
                    core_artifacts.input_ref_from_artifact_ref(
                        _revalidate_causal_artifact_ref(ref),
                        role=f"source:{index}",
                    ).model_dump(mode="json")
                ).model_dump(mode="json")
                for index, ref in enumerate(expected.source_refs)
            )
            if (
                manifest.kind != "scientist.node_output_refusal"
                or manifest.media_type != "application/json"
                or manifest.artifact_schema
                != core_artifacts.SchemaInfo(
                    name="polisyos.scientist.NodeOutputRefusal", version="1.0"
                )
                or manifest.producer
                != core_artifacts.ProducerInfo(
                    component=expected.node_id, version="polisyos.scientist.causal_output.v1"
                )
                or actual_lineage != expected_lineage
            ):
                raise ValueError(f"causal_output_refusal_lineage_mismatch:{key}")

    def execute(self, ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
        selected_issues = _selected_foundry_input_issues(state, store=ctx.store)
        if selected_issues:
            return NodeOutcome(
                status="fail",
                state=state,
                error=NodeError(
                    code=node_errors.ERROR_MISSING_INPUT,
                    message="Selected Ukraine Foundry method bindings are incomplete or mismatched.",
                    details={"input_binding_issues": list(selected_issues)},
                ),
            )
        if state.observational_data_ref is None:
            return NodeOutcome(
                status="skip",
                state=state,
                events=[
                    NodeEvent(
                        level="info", message="No observational_data_ref; skip causal evaluation"
                    )
                ],
                skip_blocker=_phase2_missing_input_blocker(
                    missing_input="observational_data_ref",
                    reason="No observational measurement root was produced for causal evaluation.",
                    phase="run_causal_evaluation",
                ),
            )

        method_fqn = state.causal_method_fqn or str(
            state.params.get("causal_method_fqn", "causal.inference.synthetic_control")
        )
        method_params = {}
        method_params.update(_coerce_method_params(state.causal_method_params))
        if not method_params:
            method_params.update(_coerce_method_params(state.params.get("causal_method_params")))
        seed = int(state.params.get("random_seed", 0) or 0)

        safety_blockers = _causal_evaluation_safety_blockers(
            ctx,
            state,
            evaluator_owner_id=self.spec.metadata.component_id,
        )
        if safety_blockers:
            return NodeOutcome(
                status="fail",
                state=state,
                error=NodeError(
                    code=node_errors.ERROR_FOUNDRY_EXECUTE_FAILED,
                    message="Attempted-evaluation safety admission blocked causal evaluation.",
                    details={"blocker_codes": list(safety_blockers)},
                ),
            )

        try:
            ensure_causal_methods_registered()
            observational_data = _load_observational_data(ctx, state, method_fqn)
        except _CAUSAL_EVALUATION_LOAD_ERRORS as exc:
            return NodeOutcome(
                status="fail",
                state=state,
                error=NodeError(
                    code=node_errors.ERROR_MISSING_INPUT,
                    message=f"Failed to load observational data for causal evaluation: {exc}",
                ),
            )

        method_job_input_refs = {}
        selected_contract_ref = state.inputs.get(INPUT_UKRAINE_SELECTED_METHOD_CONTRACT_REF)
        method_input_bundle_ref = state.inputs.get(INPUT_UKRAINE_FOUNDRY_METHOD_BUNDLE_REF)
        intake_receipt_ref = state.artifacts_index.get(_UKRAINE_INTAKE_RECEIPT_KEY)
        if selected_contract_ref is not None:
            method_job_input_refs["ukraine_selected_method_contract"] = selected_contract_ref
        if method_input_bundle_ref is not None:
            method_job_input_refs["ukraine_method_input_bundle"] = method_input_bundle_ref
        if intake_receipt_ref is not None:
            method_job_input_refs["ukraine_intake_receipt"] = intake_receipt_ref

        spec = JobSpec(
            job_kind="method",
            method_fqn=method_fqn,
            method_params=method_params,
            seed=seed,
            input_refs=method_job_input_refs,
        )
        try:
            result = _run_primary_causal_job(
                ctx=ctx, state=state, spec=spec, observational_data=observational_data
            )
        except (OSError, KeyError, TypeError, ValueError) as exc:
            return NodeOutcome(
                status="fail",
                state=state,
                error=NodeError(
                    code=node_errors.ERROR_FOUNDRY_EXECUTE_FAILED,
                    message=f"Causal method input/result binding failed: {exc}",
                ),
            )
        if result.issues:
            return NodeOutcome(
                status="fail",
                state=state,
                error=NodeError(
                    code=node_errors.ERROR_FOUNDRY_EXECUTE_FAILED,
                    message="Causal method job failed",
                    details={"issues": result.issues},
                ),
            )

        output = result.final_state if isinstance(result.final_state, dict) else {}
        report_raw = output.get("report")
        if report_raw is None:
            return NodeOutcome(
                status="fail",
                state=state,
                error=NodeError(
                    code=node_errors.ERROR_FOUNDRY_EXECUTE_FAILED,
                    message="Causal method output missing report",
                ),
            )

        try:
            report = CausalEffectReport.model_validate(report_raw)
        except _CAUSAL_EVALUATION_VALIDATION_ERRORS as exc:
            return NodeOutcome(
                status="fail",
                state=state,
                error=NodeError(
                    code=node_errors.ERROR_FOUNDRY_EXECUTE_FAILED,
                    message=f"Causal method output report is invalid: {exc}",
                ),
            )
        query_treatment = _extract_query_treatment(
            observational_data,
            method_params=method_params,
        )
        inferred_sutva_risk = _infer_sutva_risk(query_treatment)
        report_update: dict[str, Any] = {}
        if report.sutva_violation_risk is None and inferred_sutva_risk is not None:
            report_update["sutva_violation_risk"] = inferred_sutva_risk
        if query_treatment:
            metadata = dict(report.metadata)
            metadata.setdefault("query_treatment", query_treatment)
            report_update["metadata"] = metadata
        if report_update:
            report = report.model_copy(update=report_update)
        input_refs: list[core_artifacts.InputRef] = []
        if result.method_result_ref is not None:
            _append_input_ref(
                input_refs,
                artifact_ref=result.method_result_ref,
                role="causal_method_result",
            )
        if result.method_evidence_ref is not None:
            _append_input_ref(
                input_refs,
                artifact_ref=result.method_evidence_ref,
                role="causal_method_evidence",
            )

        if _is_dowhy_method(method_fqn):
            refuted, auto = _run_dowhy_refutation(
                ctx=ctx,
                state=state,
                report=report,
                primary_spec=spec,
                primary_result=result,
                data=_coerce_refutation_input(observational_data),
                input_refs=input_refs,
            )
            diagnostics = [
                item for item in report.diagnostics if not item.test_name.startswith("refutation.")
            ]
            if refuted is not None:
                diagnostics.extend(refuted.diagnostics)
            report = report.model_copy(
                update={
                    "refutation_results": [] if refuted is None else refuted.refutation_results,
                    "diagnostics": diagnostics,
                    "metadata": {**report.metadata, "refutation_auto": auto},
                }
            )

        sensitivity_ref = None
        supporting_artifacts: dict[str, core_artifacts.ArtifactRef] = {}
        sensitivity_auto: dict[str, Any] = {
            "enabled": state.params.get("enable_causal_sensitivity", True) is not False,
            "attempted": False,
            "status": "skipped",
            "method_fqn": "causal.sensitivity.sensitivity_metrics@1.0.0",
        }
        should_sensitivity = (
            report.status == EstimationStatus.SUCCESS
            and state.params.get("enable_causal_sensitivity", True) is not False
        )
        if should_sensitivity:
            sensitivity_auto["attempted"] = True
            sensitivity_input = _coerce_sensitivity_input(observational_data)
            if sensitivity_input is None:
                sensitivity_auto["status"] = "failed"
                sensitivity_auto["reason"] = "unsupported_sensitivity_input"
            else:
                sensitivity_spec = JobSpec(
                    job_kind="method",
                    method_fqn="causal.sensitivity.sensitivity_metrics@1.0.0",
                    method_params=_build_sensitivity_params(
                        report=report,
                        state=state,
                        data=sensitivity_input,
                    ),
                    seed=seed,
                )
                sensitivity_job = run_job(
                    sensitivity_spec,
                    cas_root=ctx.store.root,
                    method_state=sensitivity_input,
                )
                if sensitivity_job.method_result_ref is not None:
                    _append_input_ref(
                        input_refs,
                        artifact_ref=sensitivity_job.method_result_ref,
                        role="causal_sensitivity_method_result",
                    )
                if sensitivity_job.method_evidence_ref is not None:
                    _append_input_ref(
                        input_refs,
                        artifact_ref=sensitivity_job.method_evidence_ref,
                        role="causal_sensitivity_method_evidence",
                    )
                supporting_artifacts["causal_sensitivity_attempt"] = ctx.store.put_json(
                    {
                        "spec": sensitivity_spec.model_dump(mode="json"),
                        "result": sensitivity_job.model_dump(mode="json"),
                    },
                    core_artifacts.PutOptions(
                        kind="scientist.causal_sensitivity_attempt",
                        media_type="application/json",
                        schema=core_artifacts.SchemaInfo(
                            name="polisyos.scientist.CausalSensitivityAttempt", version="1.0"
                        ),
                        inputs=input_refs or None,
                    ),
                    canon_spec=CanonSpec(forbid_floats=False),
                )
                if sensitivity_job.issues:
                    sensitivity_auto["status"] = "failed"
                    sensitivity_auto["issues"] = list(sensitivity_job.issues)
                else:
                    sensitivity_output = (
                        sensitivity_job.final_state
                        if isinstance(sensitivity_job.final_state, dict)
                        else {}
                    )
                    sensitivity_raw = sensitivity_output.get("sensitivity_result")
                    if sensitivity_raw is None:
                        sensitivity_auto["status"] = "failed"
                        sensitivity_auto["reason"] = "missing_sensitivity_result"
                    else:
                        try:
                            sensitivity_result = SensitivityResult.model_validate(sensitivity_raw)
                        except _CAUSAL_EVALUATION_VALIDATION_ERRORS as exc:
                            sensitivity_auto["status"] = "failed"
                            sensitivity_auto["reason"] = f"invalid_sensitivity_result: {exc}"
                        else:
                            sensitivity_ref = _to_core_artifact_ref(
                                persist_sensitivity_result(
                                    _ensure_ir_artifact_store(ctx.store),
                                    sensitivity_result,
                                    inputs=input_refs or None,
                                )
                            )
                            sensitivity_auto = {
                                **sensitivity_auto,
                                "status": "success",
                                "is_robust": sensitivity_result.is_robust,
                                "e_value": sensitivity_result.e_value,
                                "rosenbaum_gamma": sensitivity_result.rosenbaum_gamma,
                                "artifact_id": str(sensitivity_ref.artifact_id),
                                "warnings": (
                                    list(sensitivity_output.get("warnings", []))
                                    if isinstance(sensitivity_output.get("warnings"), list)
                                    else []
                                ),
                            }

        metadata = dict(report.metadata)
        metadata["sensitivity_auto"] = sensitivity_auto
        report = report.model_copy(update={"metadata": metadata})

        validity_bundle_ref = persist_causal_validity_bundle(
            ctx=ctx,
            state=state,
            report=report,
            method_fqn=method_fqn,
            method_params=method_params,
            observational_data=observational_data,
            seed=seed,
            sensitivity_ref=sensitivity_ref,
            sensitivity_auto=sensitivity_auto,
            inputs=input_refs,
        )

        report_ref = _to_core_artifact_ref(
            persist_causal_effect_report(
                _ensure_ir_artifact_store(ctx.store),
                report,
                inputs=input_refs or None,
                return_selected_profile=True,
            )
        )

        envelope_ref = None
        envelope_raw = output.get("envelope")
        envelope = None
        if envelope_raw is not None:
            try:
                envelope = UncertaintyEnvelope.model_validate(envelope_raw)
            except _CAUSAL_EVALUATION_VALIDATION_ERRORS as exc:
                return NodeOutcome(
                    status="fail",
                    state=state,
                    error=NodeError(
                        code=node_errors.ERROR_FOUNDRY_EXECUTE_FAILED,
                        message=f"Causal method output envelope is invalid: {exc}",
                    ),
                )
        else:
            envelope = report.to_uncertainty_envelope()
        if envelope is not None:
            envelope_ref = _to_core_artifact_ref(
                persist_uncertainty_envelope(
                    _ensure_ir_artifact_store(ctx.store),
                    envelope,
                    inputs=input_refs or None,
                )
            )

        hte_ref = None
        hte_raw = output.get("hte_result")
        if hte_raw is not None:
            try:
                hte_result = HTEResult.model_validate(hte_raw)
            except _CAUSAL_EVALUATION_VALIDATION_ERRORS as exc:
                return NodeOutcome(
                    status="fail",
                    state=state,
                    error=NodeError(
                        code=node_errors.ERROR_FOUNDRY_EXECUTE_FAILED,
                        message=f"Causal method output hte_result is invalid: {exc}",
                    ),
                )
            hte_ref = _to_core_artifact_ref(
                persist_hte_result(
                    _ensure_ir_artifact_store(ctx.store),
                    hte_result,
                    inputs=input_refs or None,
                )
            )

        recommendation_ref = None
        recommendation_raw = output.get("policy_recommendation")
        if recommendation_raw is not None:
            try:
                recommendation = PolicyRecommendation.model_validate(recommendation_raw)
            except _CAUSAL_EVALUATION_VALIDATION_ERRORS as exc:
                return NodeOutcome(
                    status="fail",
                    state=state,
                    error=NodeError(
                        code=node_errors.ERROR_FOUNDRY_EXECUTE_FAILED,
                        message=f"Causal method output policy_recommendation is invalid: {exc}",
                    ),
                )
            recommendation_ref = _to_core_artifact_ref(
                persist_policy_recommendation(
                    _ensure_ir_artifact_store(ctx.store),
                    recommendation,
                    inputs=input_refs or None,
                )
            )

        claims_ref = None
        if is_claim_spine_enabled(state.params):
            claim_source_refs = [
                ref
                for ref in (
                    report_ref,
                    envelope_ref,
                    _to_core_artifact_ref(result.method_result_ref),
                    _to_core_artifact_ref(result.method_evidence_ref),
                    validity_bundle_ref,
                    sensitivity_ref,
                    hte_ref,
                    recommendation_ref,
                )
                if ref is not None
            ]
            claim_ledger = project_causal_effect_claims(
                report,
                run_id=state.run_id,
                source_artifact_refs=claim_source_refs,
            )
            if isinstance(ctx, ClaimCapableExecutionContext):
                claims_ref = ctx.claim_ledger_owner.persist_candidate_ledger(ledger=claim_ledger)

        new_state = branch_state(
            state,
            write_paths=(
                "params.query_treatment",
                "params.claim_ledger_status",
                "params.claim_ledger_limitation_code",
                f"artifacts_index.{ARTIFACT_CAUSAL_REPORT_REF}",
                f"artifacts_index.{ARTIFACT_CAUSAL_ENVELOPE_REF}",
                f"artifacts_index.{ARTIFACT_CAUSAL_METHOD_RESULT_REF}",
                f"artifacts_index.{ARTIFACT_CAUSAL_METHOD_EVIDENCE_REF}",
                f"artifacts_index.{ARTIFACT_CAUSAL_VALIDITY_BUNDLE_REF}",
                f"artifacts_index.{ARTIFACT_CLAIMS_REF}",
                f"artifacts_index.{ARTIFACT_HTE_RESULT_REF}",
                f"artifacts_index.{ARTIFACT_POLICY_RECOMMENDATION_REF}",
                f"artifacts_index.{ARTIFACT_SENSITIVITY_RESULT_REF}",
            ),
        ).state
        if query_treatment:
            new_state.params["query_treatment"] = query_treatment
        else:
            new_state.params.pop("query_treatment", None)
        if is_claim_spine_enabled(state.params) and not isinstance(
            ctx, ClaimCapableExecutionContext
        ):
            new_state.params["claim_ledger_status"] = "not_established"
            new_state.params["claim_ledger_limitation_code"] = "claim_ledger_owner_not_established"
        # Clear the full prior output population before installing this attempt.
        for output_key in self.spec.produces:
            new_state.artifacts_index.pop(output_key, None)
        new_state.artifacts_index[ARTIFACT_CAUSAL_REPORT_REF] = report_ref
        if envelope_ref is not None:
            new_state.artifacts_index[ARTIFACT_CAUSAL_ENVELOPE_REF] = envelope_ref
        if result.method_result_ref is not None:
            new_state.artifacts_index[ARTIFACT_CAUSAL_METHOD_RESULT_REF] = result.method_result_ref
        if result.method_evidence_ref is not None:
            new_state.artifacts_index[ARTIFACT_CAUSAL_METHOD_EVIDENCE_REF] = (
                result.method_evidence_ref
            )
        if validity_bundle_ref is not None:
            new_state.artifacts_index[ARTIFACT_CAUSAL_VALIDITY_BUNDLE_REF] = validity_bundle_ref
        if claims_ref is not None:
            new_state.artifacts_index[ARTIFACT_CLAIMS_REF] = claims_ref
        if hte_ref is not None:
            new_state.artifacts_index[ARTIFACT_HTE_RESULT_REF] = hte_ref
        if recommendation_ref is not None:
            new_state.artifacts_index[ARTIFACT_POLICY_RECOMMENDATION_REF] = recommendation_ref
        if sensitivity_ref is not None:
            new_state.artifacts_index[ARTIFACT_SENSITIVITY_RESULT_REF] = sensitivity_ref

        produced = [report_ref]
        if envelope_ref is not None:
            produced.append(envelope_ref)
        if result.method_result_ref is not None:
            produced.append(result.method_result_ref)
        if result.method_evidence_ref is not None:
            produced.append(result.method_evidence_ref)
        if validity_bundle_ref is not None:
            produced.append(validity_bundle_ref)
        if claims_ref is not None:
            produced.append(claims_ref)
        if hte_ref is not None:
            produced.append(hte_ref)
        if recommendation_ref is not None:
            produced.append(recommendation_ref)
        if sensitivity_ref is not None:
            produced.append(sensitivity_ref)

        try:
            completed = materialize_causal_output_contract(
                ctx=ctx,
                input_state=state,
                output_state=new_state,
                produced=produced,
                supporting_artifacts=supporting_artifacts,
            )
        except (ValueError, TypeError, KeyError, OSError) as exc:
            return NodeOutcome(
                status="fail",
                state=state,
                error=NodeError(
                    code=node_errors.ERROR_FOUNDRY_EXECUTE_FAILED,
                    message=f"Causal output contract could not be verified: {exc}",
                ),
            )
        return completed.model_copy(
            update={
                "events": [
                    NodeEvent(
                        level="info",
                        message=(
                            f"Causal evaluation completed: method={report.method.value}, "
                            f"status={report.status.value}, "
                            f"refutation={report.metadata.get('refutation_auto', {}).get('status')}, "
                            f"sensitivity={report.metadata.get('sensitivity_auto', {}).get('status')}, "
                            f"claims={'yes' if claims_ref is not None else 'no'}, "
                            f"validity_bundle={'yes' if validity_bundle_ref is not None else 'no'}"
                        ),
                    )
                ]
            }
        )


def _phase2_missing_input_blocker(
    *,
    missing_input: str,
    reason: str,
    phase: str,
):
    return build_skip_blocker_record(
        node_id=str(_SPEC.metadata.component_id),
        alias="run_causal_evaluation",
        node_kind="causal",
        reason=reason,
        missing_input=missing_input,
        owner="gy_phase2_blocked_input_producer",
        phase=phase,
        downstream_impact="Phase-2 ESTIMATE cannot consume Foundry output without this input.",
        allowed_profile="dev",
        closeout_blocking_policy="blocks_authority",
        scorecard_blocking_policy="blocks_authority",
        approval_blocking_policy="blocks_authority",
        public_export_blocking_policy="blocks_authority",
        blocker_code="gy_phase2_blocked_input_producer_missing",
    )


__all__ = ["RunCausalEvaluationNode"]
