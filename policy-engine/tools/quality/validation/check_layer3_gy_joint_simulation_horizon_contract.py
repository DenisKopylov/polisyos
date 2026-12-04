#!/usr/bin/env python3
"""Validate the Layer 3 GY-N5 joint simulation horizon contract."""

from __future__ import annotations

from time import perf_counter as _timing_perf_counter

_TIMING_STARTED_AT = _timing_perf_counter()

# Completed-work terminals per mode, owned here because this module's own return mapping is the
# only place that knows them. ``corrupt_field_drift_check`` reports "fail" when the drift was
# DETECTED (the correct outcome) and "pass" when it was missed, while ``main`` exits
# ``0 if status == "pass" else 1`` -- so this lane's healthy terminal is exit 1 and its DEFECT
# terminal is exit 0. The default {0} would admit exactly the failures and reject the good runs.
TIMING_HEALTHY_TERMINAL_EXIT_CODES: dict[str, list[int]] = {
    "corrupt-field-drift-check": [1],
}

import argparse
import ast
import copy
import hashlib
import json
import math
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import jax.numpy as jnp
from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import ensure_ir_artifact_store
from polisyos.core.artifacts.manifest import SchemaInfo
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.canon import CanonSpec, to_canonical_bytes
from polisyos.core.contracts.foundry import (
    ExecPlan,
    ExecPlanRef,
    LoweredIR,
    LoweredIRRef,
    MetricsRef,
    ProgramGraph,
    ProgramGraphRef,
    ProgramNode,
    ProgramOp,
    SimulationResult,
    SimulationResultRef,
)
from polisyos.foundry.calibration import (
    IdentifiabilityDiagnosticConfig,
    attach_abm_identifiability_certificate_ref,
    identifiability_diagnostic,
    load_identifiability_diagnostic_result,
)
from polisyos.foundry.contracts.state import GlobalState
from polisyos.foundry.methods.catalog.simulation.dynamics import (
    _abm_result_stub,
    build_content_bound_abm_result,
)
from polisyos.ir.analytics.interventions import (
    InterventionContext,
    NodeIntervention,
    QueryTarget,
    VariableAssignment,
    identification_plan_for_intervention,
)
from polisyos.ir.analytics.ncm import NCMSpec, StructuralEquation
from polisyos.ir.analytics.phase4_dynamics import load_abm_result
from polisyos.ir.governance.policy_spec import InterventionSpec, PolicySpec
from polisyos.ir.governance.problem_frame import ProblemDomain, ProblemFrame
from polisyos.ir.governance.schedule import ScheduleSpec
from polisyos.ir.governance.selector_expr import SelectorPredicate
from polisyos.ir.kernel import (
    DEFAULT_MECHANISM_REGISTRY,
    DEFAULT_MERGE_RULE_REGISTRY,
    DEFAULT_METRIC_REGISTRY,
    DEFAULT_SELECTOR_FIELD_REGISTRY,
    DEFAULT_SLOT_REGISTRY,
    DEFAULT_UNITS_REGISTRY,
    ConstraintRegistry,
)
from polisyos.ir.linker import LinkedIntervention, link_trinity
from polisyos.ir.model_layer.model_spec import ModelSpec
from polisyos.ir.model_layer.types import SelectorOperator
from polisyos.ir.registry.registry_fragments import RegistryBundle
from polisyos.ir.trinity import TrinityBundle
from polisyos.runtime.quality.design_axes.coupling_composition import (
    CouplingEdge,
    build_coupling_graph,
)
from polisyos.runtime.quality.intervention_atom_binding import (
    InterventionAtomBinding,
    build_intervention_atom_binding,
    intervention_atom_target_selector_ref,
)
from polisyos.runtime.quality.joint_simulation_horizon import (
    JOINT_SIMULATION_HORIZON_NUMERIC_TOLERANCE_SCHEMA_VERSION,
    EnginePlan,
    HorizonSpec,
    JointSimulationControllerError,
    JointSimulationHorizonController,
    JointSimulationRequest,
    JointSimulationResult,
    ProofReceiptError,
    ReplicationSamplingSummary,
    SimulationTrajectory,
    _higher_order_residual_sampling_from_fields,
    _higher_order_residuals_from_fields,
    _interaction_coverage_for_fields,
    _interaction_sampling_status,
    _interaction_terms_from_fields,
    _numeric_interaction_classification,
    build_content_bound_simulation_receipt,
    verify_simulation_receipt,
)
from polisyos.runtime.quality.proving_ground.pinned_route_demand_home import (
    LAYER3_GX_PINNED_REQUEST_FILENAME,
    Layer3GXPinnedRequest,
    resolve_layer3_gx_data_home_selection,
)
from polisyos.runtime.quality.world_model_record import (
    BranchMode,
    DataForgeBindingRef,
    FabricWorldRef,
    FoundryBindingRef,
    PolicySlotBinding,
    ResolvedSubstrateEntryRef,
    SimulationModelRef,
    SkgCausalPriorRef,
    SubstrateRegistryRef,
    WorldModelRecord,
    world_model_record_content_hash,
)
from tools.lib.timing import parse_args_for_timing, run_timed_entrypoint

_REPO_ROOT = Path(__file__).resolve().parents[3]
_PROBE_INPUT_PATH = Path(
    "tools/quality/validation/fixtures/layer3_gy_joint_horizon_probe_inputs.json"
)
OUTPUT_PATH = "architecture/policy_design_case/layer3_gy_joint_simulation_horizon_contract.json"
SCHEMA_VERSION = "policyos.policy_design_case.layer3_gy.joint_simulation_horizon_contract.v2"
EXPECTED_QA_REFERENCE_SCHEMA_VERSION = (
    "policyos.policy_design_case.layer3_gy.joint_simulation_horizon_expected_qa.v1"
)
EXPECTED_QA_REFERENCE_LIMITATIONS = [
    "non_authoritative_expected_qa_reference_only",
    "source_identity_not_asserted",
    "historical_cas_membership_not_asserted",
    "protected_replay_not_permitted",
    "receipt_payload_hash_alias_not_compared",
]
_N5_RESULT_REQUIRED_WIRE_FIELDS = frozenset(
    {"schema_version"}
    | {
        field_name
        for field_name, field in JointSimulationResult.model_fields.items()
        if field.is_required()
    }
)
ABM_STUB_SOURCE_FLIP_MUTATION_ID = "source_flip_abm_production_stub_restored"


class _JointHorizonProbeInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["policyos.tools.layer3_gy_joint_horizon_probe_inputs.v1"]
    authority_purpose: Literal["synthetic_validator_control_only"]
    case_ref: str = Field(min_length=1)
    query_target: QueryTarget
    ncm: NCMSpec
    objective_ref: str = Field(min_length=1)
    baseline_state: dict[str, float]
    world_credal_state_before: dict[str, dict[str, float]]

    @model_validator(mode="after")
    def _check_query_model_binding(self) -> _JointHorizonProbeInput:
        outcomes = self.query_target.outcome_variables
        equations = {equation.variable: equation for equation in self.ncm.structural_equations}
        if not self.ncm.is_acyclic or len(outcomes) != 1 or outcomes[0] not in equations:
            raise ValueError("probe requires an outcome equation in the acyclic model")
        outcome = outcomes[0]
        parents = equations[outcome].parents
        if not parents or parents[0] not in equations:
            raise ValueError("probe requires an outcome parent for the cycle control")
        if set(self.ncm.endogenous_vars) != set(equations) or set(equations) != set(
            self.baseline_state
        ):
            raise ValueError("probe baseline must assign the declared model variables")
        if set(self.world_credal_state_before) != {outcome}:
            raise ValueError("probe credal reading must bind to the selected outcome")
        return self


class _ProbeInputError(ValueError):
    """The registered controller control could not load its typed input."""


def _load_probe_input(repo_root: Path) -> _JointHorizonProbeInput:
    try:
        probe = _JointHorizonProbeInput.model_validate_json(
            (repo_root / _PROBE_INPUT_PATH).read_bytes()
        )
        selection = resolve_layer3_gx_data_home_selection(repo_root, case=probe.case_ref)
        request_path = selection.data_home_artifact_path(LAYER3_GX_PINNED_REQUEST_FILENAME)
        request = Layer3GXPinnedRequest.model_validate_json((repo_root / request_path).read_bytes())
        effects = tuple(
            row.construct_ref for row in request.requested_constructs if row.role == "effect"
        )
        if request.case_id != selection.case_id or effects != probe.query_target.outcome_variables:
            raise ValueError(f"probe outcome does not bind to {request_path.as_posix()}")
        return probe
    except (OSError, ValueError) as exc:
        raise _ProbeInputError(str(exc)) from exc


def declared_outputs() -> list[str]:
    """Return generated artifacts owned by this validator."""

    return [OUTPUT_PATH]


def _replication_sampling_projection(result: Any) -> dict[str, Any]:
    """Expose source trajectories and every derived interaction summary for recomputation."""

    return _result_gate(result, tuple(result.atom_ids))


def _typed_v5_result_wire(
    projection: Mapping[str, Any],
) -> tuple[JointSimulationResult | None, dict[str, Any], dict[str, str] | None]:
    """Construct a V5 result from present wire fields and reconcile its canonical wire."""

    raw_result = {
        field_name: projection[field_name]
        for field_name in JointSimulationResult.model_fields
        if field_name in projection
    }
    try:
        result = JointSimulationResult.model_validate(raw_result)
        if result.schema_version != JOINT_SIMULATION_HORIZON_NUMERIC_TOLERANCE_SCHEMA_VERSION:
            return None, raw_result, {"code": "typed_result_schema_version_invalid"}
        expected_wire = result.model_dump(mode="json")
        if to_canonical_bytes(raw_result, _REPLICATION_ENGINE_STATE_CANON_SPEC) != (
            to_canonical_bytes(expected_wire, _REPLICATION_ENGINE_STATE_CANON_SPEC)
        ):
            return None, raw_result, {"code": "typed_result_wire_mismatch"}
    except (ProofReceiptError, TypeError, ValueError) as exc:
        return None, raw_result, {"code": "typed_result_invalid", "detail": str(exc)}
    return result, raw_result, None


def _typed_v5_result_issues(
    projection: Mapping[str, Any],
    *,
    issue_prefix: str,
    expected_count: int | None = None,
) -> list[dict[str, Any]]:
    """Validate the complete v5 result wire and its quality-gate projection."""

    if (
        projection.get("schema_version")
        != JOINT_SIMULATION_HORIZON_NUMERIC_TOLERANCE_SCHEMA_VERSION
    ):
        return [{"code": f"{issue_prefix}_schema_version_not_v5"}]
    result, raw_result, typed_issue = _typed_v5_result_wire(projection)
    if typed_issue is not None:
        issue = {key: value for key, value in typed_issue.items() if key != "code"}
        return [{"code": f"{issue_prefix}_{typed_issue['code']}", **issue}]
    if result is None:
        return [{"code": f"{issue_prefix}_typed_result_invalid"}]

    joint_atom_ids = projection.get("joint_atom_ids")
    if not isinstance(joint_atom_ids, list) or tuple(joint_atom_ids) != result.atom_ids:
        return [{"code": f"{issue_prefix}_joint_atom_projection_mismatch"}]
    if expected_count is not None and result.diagnostics.get("requested_replications") != (
        expected_count
    ):
        return [{"code": f"{issue_prefix}_request_count_mismatch"}]

    try:
        expected_projection = _result_gate(result, tuple(joint_atom_ids))
    except LookupError:
        return [{"code": f"{issue_prefix}_joint_trajectory_unavailable"}]
    if set(projection) != set(expected_projection):
        return [
            {
                "code": f"{issue_prefix}_projection_keyset_mismatch",
                "missing_fields": sorted(
                    str(field) for field in set(expected_projection) - set(projection)
                ),
                "unexpected_fields": sorted(
                    str(field) for field in set(projection) - set(expected_projection)
                ),
            }
        ]

    try:
        payload_without_receipt = dict(raw_result)
        payload_without_receipt.pop("receipt", None)
        verify_simulation_receipt(result.receipt, payload_without_receipt)
    except (ProofReceiptError, TypeError, ValueError) as exc:
        return [{"code": f"{issue_prefix}_typed_result_invalid", "detail": str(exc)}]

    for field_name, expected_value in expected_projection.items():
        try:
            matches = field_name in projection and to_canonical_bytes(
                projection[field_name], _REPLICATION_ENGINE_STATE_CANON_SPEC
            ) == to_canonical_bytes(expected_value, _REPLICATION_ENGINE_STATE_CANON_SPEC)
        except (TypeError, ValueError) as exc:
            return [
                {
                    "code": f"{issue_prefix}_projection_invalid",
                    "field": field_name,
                    "detail": str(exc),
                }
            ]
        if not matches:
            return [
                {
                    "code": f"{issue_prefix}_projection_mismatch",
                    "field": field_name,
                }
            ]
    return []


_REPLICATION_ENGINE_STATE_CANON_SPEC = CanonSpec(
    forbid_floats=False,
    forbid_nan_inf=True,
)


def _replication_engine_state_bytes(value: Any) -> bytes:
    """Encode JSON-ready engine state without Python cross-type equality."""

    if not isinstance(value, Mapping) or any(not isinstance(key, str) for key in value):
        raise ValueError("replication_engine_state_not_canonical_json")
    return to_canonical_bytes(value, _REPLICATION_ENGINE_STATE_CANON_SPEC)


def _refresh_v5_mutation_receipt(gate: dict[str, Any]) -> None:
    """Rebind a controlled v5 wire mutation before testing its semantic refusal."""

    if gate.get("schema_version") != JOINT_SIMULATION_HORIZON_NUMERIC_TOLERANCE_SCHEMA_VERSION:
        return
    raw_result = {
        field_name: gate[field_name]
        for field_name in JointSimulationResult.model_fields
        if field_name in gate
    }
    previous_receipt = raw_result.get("receipt")
    if not isinstance(previous_receipt, Mapping):
        return
    payload = dict(raw_result)
    payload.pop("receipt", None)
    diagnostics = payload.get("diagnostics")
    if not isinstance(diagnostics, Mapping):
        return
    receipt = build_content_bound_simulation_receipt(
        engine_kind=str(previous_receipt.get("engine_kind")),
        payload=payload,
        diagnostics=diagnostics,
    )
    gate["receipt"] = receipt.model_dump(mode="json")
    gate["receipt_payload_hash"] = receipt.payload_hash


def _has_v5_typed_refusal(
    issues: list[dict[str, Any]], *, issue_prefix: str, detail_fragment: str
) -> bool:
    """Match the exact typed-owner refusal without accepting a stale-receipt error."""

    return any(
        issue.get("code") == f"{issue_prefix}_typed_result_invalid"
        and detail_fragment in str(issue.get("detail", ""))
        and "payload_hash" not in str(issue.get("detail", ""))
        for issue in issues
    )


def _replication_sampling_issues(
    projection: Mapping[str, Any], *, expected_count: int | None
) -> list[dict[str, Any]]:
    """Recompute means and standard errors from the complete persisted draw values."""

    if (
        projection.get("schema_version")
        == JOINT_SIMULATION_HORIZON_NUMERIC_TOLERANCE_SCHEMA_VERSION
    ):
        return _typed_v5_result_issues(
            projection,
            issue_prefix="replication",
            expected_count=expected_count,
        )
    issues: list[dict[str, Any]] = []
    if projection.get("schema_version") != "policyos.runtime.joint_simulation_horizon.v4":
        return [{"code": "replication_schema_version_not_v4"}]
    producer_diagnostics = projection.get("diagnostics")
    if not isinstance(producer_diagnostics, Mapping):
        return [{"code": "replication_result_diagnostics_missing"}]
    producer_count = producer_diagnostics.get("requested_replications")
    producer_seeds = producer_diagnostics.get("replication_seeds")
    if (
        isinstance(producer_count, bool)
        or not isinstance(producer_count, int)
        or producer_count < 1
        or not isinstance(producer_seeds, list)
        or len(producer_seeds) != producer_count
        or any(isinstance(seed, bool) or not isinstance(seed, int) for seed in producer_seeds)
        or len(set(producer_seeds)) != len(producer_seeds)
        or (expected_count is not None and producer_count != expected_count)
    ):
        return [{"code": "replication_request_diagnostics_invalid"}]
    trajectories = projection.get("trajectories")
    if not isinstance(trajectories, list) or not trajectories:
        return [{"code": "replication_trajectories_missing"}]
    for trajectory in trajectories:
        if not isinstance(trajectory, dict):
            issues.append({"code": "replication_trajectory_invalid"})
            continue
        diagnostics = trajectory.get("diagnostics")
        if not isinstance(diagnostics, dict):
            issues.append({"code": "replication_diagnostics_missing"})
            continue
        requested = diagnostics.get("requested_replications")
        actual = diagnostics.get("actual_replications")
        seeds = diagnostics.get("replication_seeds")
        if (
            isinstance(requested, bool)
            or not isinstance(requested, int)
            or isinstance(actual, bool)
            or not isinstance(actual, int)
            or not isinstance(seeds, list)
            or requested < 1
            or requested != actual
            or actual != len(seeds)
            or any(isinstance(seed, bool) or not isinstance(seed, int) for seed in seeds)
            or len(set(seeds)) != len(seeds)
            or (expected_count is not None and actual != expected_count)
            or requested != producer_count
            or seeds != producer_seeds
        ):
            issues.append({"code": "replication_diagnostics_denominator_invalid"})
            continue
        points = trajectory.get("points")
        if not isinstance(points, list) or not points:
            issues.append({"code": "replication_points_missing"})
            continue
        for point in points:
            if not isinstance(point, dict):
                issues.append({"code": "replication_point_invalid"})
                continue
            summary = point.get("replication_sampling")
            if not isinstance(summary, dict):
                issues.append({"code": "replication_sampling_summary_missing"})
                continue
            summary_count = summary.get("replicate_count")
            summary_seeds = summary.get("seeds")
            samples = summary.get("samples")
            if (
                isinstance(summary_count, bool)
                or not isinstance(summary_count, int)
                or summary_count != actual
                or not isinstance(summary_seeds, list)
                or any(
                    isinstance(seed, bool) or not isinstance(seed, int) for seed in summary_seeds
                )
                or len(set(summary_seeds)) != len(summary_seeds)
                or summary_seeds != seeds
                or not isinstance(samples, list)
                or len(samples) != actual
            ):
                issues.append({"code": "replication_summary_denominator_mismatch"})
                continue
            outcome_maps = [
                sample.get("outcomes") for sample in samples if isinstance(sample, dict)
            ]
            effect_maps = [sample.get("effects") for sample in samples if isinstance(sample, dict)]
            sample_seeds = [sample.get("seed") for sample in samples if isinstance(sample, dict)]
            sample_states = [
                sample.get("engine_state") for sample in samples if isinstance(sample, dict)
            ]
            point_engine_state = point.get("engine_state")
            sidecar_states = (
                point_engine_state.get("replication_engine_states")
                if isinstance(point_engine_state, dict)
                else None
            )
            if (
                len(outcome_maps) != actual
                or len(effect_maps) != actual
                or any(isinstance(seed, bool) or not isinstance(seed, int) for seed in sample_seeds)
                or sample_seeds != seeds
                or len(sample_states) != actual
                or any(not isinstance(state, dict) for state in sample_states)
            ):
                issues.append({"code": "replication_samples_invalid"})
                continue
            if any(
                not isinstance(metric_map, dict) for metric_map in (*outcome_maps, *effect_maps)
            ):
                issues.append({"code": "replication_sample_metric_mapping_invalid"})
                continue
            sidecar_count = (
                point_engine_state.get("replication_count")
                if isinstance(point_engine_state, dict)
                else None
            )
            sidecar_seeds = (
                point_engine_state.get("replication_seeds")
                if isinstance(point_engine_state, dict)
                else None
            )
            if (
                not isinstance(point_engine_state, dict)
                or isinstance(sidecar_count, bool)
                or not isinstance(sidecar_count, int)
                or sidecar_count != actual
                or not isinstance(sidecar_seeds, list)
                or any(
                    isinstance(seed, bool) or not isinstance(seed, int) for seed in sidecar_seeds
                )
                or len(set(sidecar_seeds)) != len(sidecar_seeds)
                or sidecar_seeds != seeds
                or not isinstance(sidecar_states, list)
                or len(sidecar_states) != actual
                or any(not isinstance(state, dict) for state in sidecar_states)
            ):
                issues.append({"code": "replication_engine_state_denominator_invalid"})
                continue
            try:
                sidecar_state_bytes = tuple(
                    _replication_engine_state_bytes(state) for state in sidecar_states
                )
                sample_state_bytes = tuple(
                    _replication_engine_state_bytes(state) for state in sample_states
                )
            except (TypeError, ValueError):
                issues.append({"code": "replication_engine_state_not_canonical_json"})
                continue
            if sidecar_state_bytes != sample_state_bytes:
                issues.append({"code": "replication_engine_state_binding_mismatch"})
            outcomes = point.get("outcomes")
            effects = point.get("effect")
            outcome_errors = summary.get("outcomes_standard_error")
            effect_errors = summary.get("effects_standard_error")
            if not all(
                isinstance(item, dict)
                for item in (outcomes, effects, outcome_errors, effect_errors)
            ):
                issues.append({"code": "replication_metric_mapping_invalid"})
                continue
            if (
                any(set(item) != set(outcomes) for item in outcome_maps)
                or any(set(item) != set(effects) for item in effect_maps)
                or set(outcome_errors) != set(outcomes)
                or set(effect_errors) != set(effects)
            ):
                issues.append({"code": "replication_metric_keys_mismatch"})
                continue
            status = "standard_error_not_estimated" if actual == 1 else "estimated"
            if summary.get("status") != status:
                issues.append({"code": "replication_sampling_status_mismatch"})
            for observed_maps, means, errors in (
                (outcome_maps, outcomes, outcome_errors),
                (effect_maps, effects, effect_errors),
            ):
                for key, mean_value in means.items():
                    observed = [sample[key] for sample in observed_maps]
                    if (
                        any(
                            isinstance(value, bool)
                            or not isinstance(value, int | float)
                            or not math.isfinite(float(value))
                            for value in observed
                        )
                        or isinstance(mean_value, bool)
                        or not isinstance(mean_value, int | float)
                    ):
                        issues.append({"code": "replication_sample_value_invalid"})
                        continue
                    recomputed_mean = sum(float(value) for value in observed) / actual
                    if not math.isfinite(float(mean_value)) or not math.isclose(
                        float(mean_value), recomputed_mean, rel_tol=1e-12, abs_tol=1e-12
                    ):
                        issues.append({"code": "replication_mean_recomputation_mismatch"})
                    error = errors[key]
                    if actual == 1:
                        if error is not None:
                            issues.append(
                                {"code": "replication_single_draw_error_must_be_unestimated"}
                            )
                        continue
                    if (
                        isinstance(error, bool)
                        or not isinstance(error, int | float)
                        or not math.isfinite(float(error))
                    ):
                        issues.append({"code": "replication_standard_error_invalid"})
                        continue
                    sample_mean = recomputed_mean
                    squared = sum((float(value) - sample_mean) ** 2 for value in observed)
                    recomputed_error = math.sqrt(squared / (actual - 1) / actual)
                    if not math.isclose(
                        float(error), recomputed_error, rel_tol=1e-12, abs_tol=1e-12
                    ):
                        issues.append({"code": "replication_standard_error_recomputation_mismatch"})
    return issues


def _interaction_sampling_issues(gate: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Recompute every pair and aggregate residual sample from common-seed trajectories."""

    if gate.get("schema_version") == JOINT_SIMULATION_HORIZON_NUMERIC_TOLERANCE_SCHEMA_VERSION:
        return _typed_v5_result_issues(gate, issue_prefix="interaction")
    issues: list[dict[str, Any]] = []
    if gate.get("schema_version") != "policyos.runtime.joint_simulation_horizon.v4":
        return [{"code": "interaction_sampling_schema_version_not_v4"}]
    diagnostics = gate.get("diagnostics")
    atom_ids = gate.get("atom_ids")
    selected_outcomes = gate.get("selected_outcomes")
    expected_steps = gate.get("expected_horizon_steps")
    raw_trajectories = gate.get("trajectories")
    if (
        not isinstance(diagnostics, Mapping)
        or not isinstance(atom_ids, list)
        or not isinstance(selected_outcomes, list)
        or not isinstance(expected_steps, list)
        or not isinstance(raw_trajectories, list)
    ):
        return [{"code": "interaction_sampling_source_missing"}]
    seeds = diagnostics.get("replication_seeds")
    if not isinstance(seeds, list) or any(
        isinstance(seed, bool) or not isinstance(seed, int) for seed in seeds
    ):
        return [{"code": "interaction_sampling_seed_denominator_invalid"}]
    try:
        trajectories = tuple(SimulationTrajectory.model_validate(item) for item in raw_trajectories)
        coverage = _interaction_coverage_for_fields(
            atom_ids=atom_ids,
            selected_outcomes=selected_outcomes,
            expected_steps=expected_steps,
            trajectories=trajectories,
        )
        pair_issues: list[str] = []
        expected_terms = tuple(
            _interaction_terms_from_fields(
                atom_ids=atom_ids,
                selected_outcomes=selected_outcomes,
                coverage=coverage,
                replication_seeds=seeds,
                sampling_issues=pair_issues,
            )
        )
        expected_residuals = _higher_order_residuals_from_fields(
            atom_ids=atom_ids,
            selected_outcomes=selected_outcomes,
            coverage=coverage,
        )
        expected_residual_sampling: dict[str, dict[int, ReplicationSamplingSummary]] = {}
        residual_issues: tuple[str, ...] = ()
        if len(atom_ids) >= 3 and not coverage.issues:
            expected_residual_sampling, residual_issues = (
                _higher_order_residual_sampling_from_fields(
                    atom_ids=atom_ids,
                    selected_outcomes=selected_outcomes,
                    coverage=coverage,
                    replication_seeds=seeds,
                )
            )
        sampling_issues = tuple(
            sorted(
                set(
                    pair_issues
                    + list(residual_issues)
                    + (["interaction_evidence_incomplete"] if coverage.issues else [])
                )
            )
        )
        status = _interaction_sampling_status(
            expected_terms,
            expected_residual_sampling,
            (*sampling_issues, *coverage.issues),
            no_interactions_applicable=len(atom_ids) < 2,
        )
        numeric = _numeric_interaction_classification(
            interaction_terms=expected_terms,
            higher_order_residuals=expected_residuals,
            higher_order_residual_sampling=expected_residual_sampling,
            sampling_status=status,
            sampling_issues=(*sampling_issues, *coverage.issues),
            interaction_evidence_issues=coverage.issues,
            aggregate_order_three_plus=len(atom_ids) >= 4,
            interaction_required=len(atom_ids) >= 2,
        )
    except (TypeError, ValueError, KeyError) as exc:
        return [{"code": "interaction_sampling_source_recomputation_failed", "detail": str(exc)}]
    reported_terms = gate.get("interaction_terms")
    if not isinstance(reported_terms, list):
        issues.append({"code": "interaction_sampling_terms_missing"})
    elif [
        {
            **term.model_dump(mode="json"),
            "by_step": {str(step): value for step, value in term.by_step.items()},
            "replication_sampling_by_step": {
                str(step): summary.model_dump(mode="json")
                for step, summary in term.replication_sampling_by_step.items()
            },
        }
        for term in expected_terms
    ] != reported_terms:
        issues.append({"code": "interaction_sampling_terms_source_mismatch"})
    expected_residual_json = {
        outcome: {str(step): value for step, value in by_step.items()}
        for outcome, by_step in expected_residuals.items()
    }
    expected_residual_sampling_json = {
        outcome: {str(step): summary.model_dump(mode="json") for step, summary in by_step.items()}
        for outcome, by_step in expected_residual_sampling.items()
    }
    if gate.get("higher_order_residuals") != expected_residual_json:
        issues.append({"code": "higher_order_residual_mean_source_mismatch"})
    if gate.get("higher_order_residual_sampling") != expected_residual_sampling_json:
        issues.append({"code": "higher_order_residual_sampling_source_mismatch"})
    feedback = gate.get("feedback_classification")
    if not isinstance(feedback, Mapping):
        issues.append({"code": "interaction_feedback_classification_missing"})
    else:
        basis = (
            "finite_checked_model_point_estimate_only"
            if status == "estimated" and not sampling_issues and not coverage.issues
            else "not_established"
        )
        if feedback.get("interaction_sampling_status") != status:
            issues.append({"code": "interaction_sampling_status_source_mismatch"})
        if feedback.get("numeric_interaction_basis") != basis:
            issues.append({"code": "interaction_point_estimate_basis_source_mismatch"})
        if feedback.get("numeric_interaction") != numeric:
            issues.append({"code": "numeric_interaction_classification_source_mismatch"})
    if gate.get("interaction_sampling_issues") != list(sampling_issues):
        issues.append({"code": "interaction_sampling_issues_source_mismatch"})
    if gate.get("interaction_evidence_issues") != list(coverage.issues):
        issues.append({"code": "interaction_evidence_issues_source_mismatch"})
    return issues


def _validate_replication_uncertainty_gate(gate: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Require an actual one-draw limitation and a real estimated multi-draw result."""

    issues: list[dict[str, Any]] = []
    for label, expected_count in (("one_draw", 1), ("two_draw", 2)):
        projection = gate.get(label)
        if not isinstance(projection, Mapping):
            issues.append({"code": f"replication_{label}_missing"})
            continue
        if projection.get("schema_version") == (
            JOINT_SIMULATION_HORIZON_NUMERIC_TOLERANCE_SCHEMA_VERSION
        ):
            issues.extend(
                _typed_v5_result_issues(
                    projection,
                    issue_prefix=f"replication_{label}",
                    expected_count=expected_count,
                )
            )
        else:
            issues.extend(_replication_sampling_issues(projection, expected_count=expected_count))
            issues.extend(_interaction_sampling_issues(projection))
    return issues


def build_live_payload(repo_root: Path) -> dict[str, Any]:
    """Recompute the N5 contract by exercising the live controller."""

    probe = _load_probe_input(repo_root)
    controller = JointSimulationHorizonController()
    static_request = _request(probe=probe)
    dynamic_request = _dynamic_request(probe=probe)
    static_result = controller.run(static_request)
    dynamic_result = controller.run(dynamic_request)
    two_draw_result = controller.run(
        dynamic_request.model_copy(update={"replications": 2, "seed": 1})
    )
    none_result = controller.run(_declared_request(static_request, "none"))
    time_unrolled_result = controller.run(_declared_request(dynamic_request, "time_unrolled_SCM"))
    with tempfile.TemporaryDirectory(prefix="gy-n5-program-graph-") as tmp_dir:
        program_graph_result = controller.run(_program_graph_request(Path(tmp_dir), probe=probe))
    coupling_blocked = controller.run(
        static_request.model_copy(update={"coupling_graph": _coupling_graph("shared_resource")})
    )
    coupled_supported = controller.run(_coupled_request(probe=probe))
    queue_output_shape_gate = controller.run(_queue_tag_counterexample_request(probe=probe))
    unbacked_semantics = controller.run(
        static_request.model_copy(
            update={
                "engine_plan": (
                    static_request.engine_plan[0].model_copy(
                        update={"declared_equilibrium_semantics": "game_model"}
                    ),
                )
            }
        )
    )
    payload = {
        "schema_version": SCHEMA_VERSION,
        "contract_id": "policyos.runtime.joint_simulation_horizon",
        "producer": "tools.quality.validation.check_layer3_gy_joint_simulation_horizon_contract",
        "source_modules": [
            "src/polisyos/runtime/quality/joint_simulation_horizon.py",
            "src/polisyos/runtime/quality/intervention_atom_binding.py",
            "src/polisyos/runtime/quality/world_model_record.py",
            "src/polisyos/foundry/execute/_internal/graph/__init__.py",
            "src/polisyos/foundry/methods/catalog/causal/ncm_engine.py",
            "src/polisyos/foundry/methods/catalog/simulation/coupled.py",
            "src/polisyos/foundry/methods/catalog/simulation/dynamics.py",
            "src/polisyos/ir/analytics/phase4_dynamics.py",
        ],
        "pattern_pass": {
            "relevant_ids": [
                "P01",
                "P02",
                "P04",
                "P05",
                "P08",
                "P14",
                "P17",
                "P28",
                "P29",
                "P31",
                "P32",
                "P33",
                "P37",
                "P38",
                "P40",
            ],
            "target_correct_pattern": (
                "real engine run plus content-bound K_sim receipt; no K_world shrinkage"
            ),
            "missing_capability_labels": [],
            "acceptance_signal": "controller_run_and_sampling_recompute_and_removal_red",
        },
        "positive_gate": {
            "status": "pass",
            "static_scm": _result_gate(static_result, ("income_subsidy", "balance_grant")),
            "dynamic_horizon": _result_gate(
                dynamic_result,
                ("capacity_inflow", "demand_inflow"),
            ),
            "replication_uncertainty_gate": {
                "one_draw": _replication_sampling_projection(dynamic_result),
                "two_draw": _replication_sampling_projection(two_draw_result),
            },
            "none_semantics": _result_gate(none_result, ("income_subsidy", "balance_grant")),
            "time_unrolled_scm": _result_gate(
                time_unrolled_result,
                ("capacity_inflow", "demand_inflow"),
            ),
            "program_graph_equilibrium_scm": _result_gate(
                program_graph_result,
                ("income_subsidy", "balance_grant"),
            ),
            "registry_output_shape_gate": _registry_output_shape_gate(queue_output_shape_gate),
            "coupling_gate": _coupling_gate_result(coupling_blocked, coupled_supported),
            "equilibrium_resolution_gate": _equilibrium_resolution_gate(unbacked_semantics),
            "abm_stub_strangle": _abm_stub_strangle_probe(repo_root),
        },
    }
    payload["behavioral_mutations"] = _mutation_reports(dynamic_result, payload, probe=probe)
    return payload


def validate_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate a committed or mutated payload semantically."""

    issues = _validate_payload_core(payload)
    mutation_reports = payload.get("behavioral_mutations")
    if not isinstance(mutation_reports, list) or not mutation_reports:
        issues.append({"code": "behavioral_mutations_missing"})
    else:
        for report in mutation_reports:
            if not isinstance(report, dict):
                issues.append({"code": "behavioral_mutation_invalid"})
                continue
            if report.get("status") != "red":
                issues.append(
                    {
                        "code": "behavioral_mutation_not_red",
                        "mutation": report.get("mutation"),
                    }
                )
    return {"status": "pass" if not issues else "fail", "issues": issues}


def _validate_payload_core(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Validate the semantic contract, excluding the mutation-report wrapper."""

    issues: list[dict[str, Any]] = []
    if payload.get("schema_version") != SCHEMA_VERSION:
        issues.append({"code": "schema_version_drift"})
    positive = payload.get("positive_gate")
    if not isinstance(positive, dict):
        issues.append({"code": "positive_gate_missing"})
        return issues
    static_gate = positive.get("static_scm")
    dynamic_gate = positive.get("dynamic_horizon")
    none_gate = positive.get("none_semantics")
    time_unrolled_gate = positive.get("time_unrolled_scm")
    program_graph_gate = positive.get("program_graph_equilibrium_scm")
    if not isinstance(static_gate, dict):
        issues.append({"code": "static_scm_gate_missing"})
    else:
        issues.extend(
            _validate_gate(
                static_gate,
                expected_engine="ncm_parallel_worlds",
                expected_temporal="static",
                expected_output_shape="static_point",
                expected_semantics="static_SCM",
                require_evolving_state=False,
            )
        )
    if not isinstance(dynamic_gate, dict):
        issues.append({"code": "dynamic_horizon_gate_missing"})
    else:
        issues.extend(
            _validate_gate(
                dynamic_gate,
                expected_engine="system_dynamics",
                expected_temporal="multi_period",
                expected_output_shape="time_series_trajectory",
                expected_semantics="dynamic_SCM",
                require_evolving_state=True,
            )
        )
    sampling_gate = positive.get("replication_uncertainty_gate")
    if not isinstance(sampling_gate, dict):
        issues.append({"code": "replication_uncertainty_gate_missing"})
    else:
        issues.extend(_validate_replication_uncertainty_gate(sampling_gate))
    if not isinstance(none_gate, dict):
        issues.append({"code": "none_semantics_gate_missing"})
    else:
        issues.extend(
            _validate_gate(
                none_gate,
                expected_engine="ncm_parallel_worlds",
                expected_temporal="static",
                expected_output_shape="static_point",
                expected_semantics="none",
                require_evolving_state=False,
            )
        )
    if not isinstance(time_unrolled_gate, dict):
        issues.append({"code": "time_unrolled_scm_gate_missing"})
    else:
        issues.extend(
            _validate_gate(
                time_unrolled_gate,
                expected_engine="system_dynamics",
                expected_temporal="multi_period",
                expected_output_shape="time_series_trajectory",
                expected_semantics="time_unrolled_SCM",
                require_evolving_state=True,
            )
        )
    if not isinstance(program_graph_gate, dict):
        issues.append({"code": "program_graph_equilibrium_scm_gate_missing"})
    else:
        issues.extend(
            _validate_gate(
                program_graph_gate,
                expected_engine="program_graph",
                expected_temporal="multi_period",
                expected_output_shape="program_state_trajectory",
                expected_semantics="equilibrium_SCM",
                require_evolving_state=True,
            )
        )
    registry_shape_gate = positive.get("registry_output_shape_gate")
    if not isinstance(registry_shape_gate, dict):
        issues.append({"code": "registry_output_shape_gate_missing"})
    else:
        issues.extend(_validate_registry_output_shape_gate(registry_shape_gate))
    coupling_gate = positive.get("coupling_gate")
    if not isinstance(coupling_gate, dict):
        issues.append({"code": "coupling_gate_missing"})
    else:
        issues.extend(_validate_coupling_gate(coupling_gate))
    semantics_gate = positive.get("equilibrium_resolution_gate")
    if not isinstance(semantics_gate, dict):
        issues.append({"code": "equilibrium_resolution_gate_missing"})
    else:
        issues.extend(_validate_equilibrium_resolution_gate(semantics_gate))
    strangle = positive.get("abm_stub_strangle")
    if not isinstance(strangle, dict):
        issues.append({"code": "abm_stub_strangle_missing"})
    else:
        issues.extend(_validate_abm_stub_strangle(strangle))
    return issues


def _project_n5_result_gates(value: Any) -> tuple[Any, int]:
    """Replace full V5 result wires with the canonical expected-QA projection bytes."""

    if isinstance(value, Mapping):
        if value.get(
            "schema_version"
        ) == JOINT_SIMULATION_HORIZON_NUMERIC_TOLERANCE_SCHEMA_VERSION and set(
            _N5_RESULT_REQUIRED_WIRE_FIELDS
        ).issubset(value):
            from polisyos.runtime.quality.n5_replay_numerical_projection import (
                project_n5_diagnostic_freshness_bytes,
            )

            result, _raw_result, typed_issue = _typed_v5_result_wire(value)
            if typed_issue is not None or result is None:
                detail = "" if typed_issue is None else typed_issue.get("detail", "")
                code = "typed_result_invalid" if typed_issue is None else typed_issue["code"]
                raise ValueError(f"{code}:{detail}")
            projection_bytes = project_n5_diagnostic_freshness_bytes(result)
            if type(projection_bytes) is not bytes:
                raise ValueError("n5_expected_qa_projection_bytes_invalid")
            projection_text = projection_bytes.decode("utf-8")
            try:
                projection = json.loads(projection_text)
            except json.JSONDecodeError as exc:
                raise ValueError("n5_expected_qa_projection_json_invalid") from exc
            if (
                not isinstance(projection, dict)
                or set(projection) != {"mapping"}
                or not isinstance(projection.get("mapping"), list)
            ):
                raise ValueError("n5_expected_qa_projection_contract_invalid")

            projected_gate: dict[str, Any] = {
                "n5_diagnostic_freshness_json": projection_text,
            }
            nested_count = 0
            for field_name, field_value in value.items():
                if field_name in JointSimulationResult.model_fields:
                    continue
                # The helper explicitly declares this duplicate receipt alias as not compared;
                # the full typed receipt remains verified and projected inside its canonical bytes.
                if field_name == "receipt_payload_hash":
                    continue
                projected_gate[field_name], field_count = _project_n5_result_gates(field_value)
                nested_count += field_count
            return projected_gate, 1 + nested_count

        projected_mapping: dict[str, Any] = {}
        count = 0
        for field_name, field_value in value.items():
            projected_value, nested_count = _project_n5_result_gates(field_value)
            projected_mapping[field_name] = projected_value
            count += nested_count
        return projected_mapping, count
    if isinstance(value, (tuple, list)):
        projected_items: list[Any] = []
        count = 0
        for item in value:
            projected_item, nested_count = _project_n5_result_gates(item)
            projected_items.append(projected_item)
            count += nested_count
        return projected_items, count
    return value, 0


def _expected_qa_reference(live_payload: dict[str, Any]) -> dict[str, Any]:
    """Build a nonauthoritative expected-QA reference from a validated live payload."""

    projected_contract, result_count = _project_n5_result_gates(live_payload)
    if result_count == 0:
        raise ValueError("n5_expected_qa_result_projection_missing")
    return {
        "schema_version": EXPECTED_QA_REFERENCE_SCHEMA_VERSION,
        "authority_purpose": "expected_qa_contract_only",
        "limitations": list(EXPECTED_QA_REFERENCE_LIMITATIONS),
        "contract": projected_contract,
    }


def _expected_qa_projection_issue(exc: Exception) -> dict[str, Any]:
    """Return a stable failure when a live result cannot form the QA reference."""

    return {
        "code": "joint_simulation_expected_qa_projection_not_established",
        "detail": str(exc),
    }


def check(repo_root: Path) -> dict[str, Any]:
    """Validate fresh raw behavior before comparing the stored expected-QA reference."""

    output_path = repo_root / OUTPUT_PATH
    try:
        live = build_live_payload(repo_root)
    except _ProbeInputError as exc:
        return {
            "status": "fail",
            "issues": [
                {
                    "code": "joint_horizon_probe_input_unavailable",
                    "path": _PROBE_INPUT_PATH.as_posix(),
                    "detail": str(exc),
                }
            ],
        }
    live_report = validate_payload(live)
    if live_report["status"] != "pass":
        return {
            "status": "fail",
            "issues": [
                {"code": "joint_simulation_live_payload_invalid"},
                *live_report["issues"],
            ],
        }
    try:
        expected = _expected_qa_reference(live)
    except (ImportError, TypeError, UnicodeDecodeError, ValueError) as exc:
        return {"status": "fail", "issues": [_expected_qa_projection_issue(exc)]}

    if not output_path.exists():
        return {
            "status": "fail",
            "issues": [{"code": "joint_simulation_contract_missing", "path": OUTPUT_PATH}],
        }
    try:
        committed = json.loads(output_path.read_text(encoding="utf-8"))
        matches = to_canonical_bytes(
            committed,
            _REPLICATION_ENGINE_STATE_CANON_SPEC,
        ) == to_canonical_bytes(expected, _REPLICATION_ENGINE_STATE_CANON_SPEC)
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
        return {
            "status": "fail",
            "issues": [
                {
                    "code": "joint_simulation_expected_qa_reference_invalid",
                    "detail": str(exc),
                }
            ],
        }
    issues = [] if matches else [{"code": "joint_simulation_contract_drift", "path": OUTPUT_PATH}]
    return {"status": "pass" if not issues else "fail", "issues": issues}


def validate(repo_root: Path) -> dict[str, Any]:
    """Validate committed artifact drift and live behavior."""

    return check(repo_root)


def rederive_audit(repo_root: Path) -> dict[str, Any]:
    """Run and validate the live N5 owners without reading the frozen artifact."""

    return validate_payload(build_live_payload(repo_root))


def write(repo_root: Path) -> dict[str, Any]:
    """Write one expected-QA reference only after the fresh raw payload passes its gate."""

    live = build_live_payload(repo_root)
    live_report = validate_payload(live)
    if live_report["status"] != "pass":
        return live_report
    try:
        expected = _expected_qa_reference(live)
    except (ImportError, TypeError, UnicodeDecodeError, ValueError) as exc:
        return {"status": "fail", "issues": [_expected_qa_projection_issue(exc)]}
    output_path = repo_root / OUTPUT_PATH
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(expected, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return {"status": "pass", "issues": []}


def corrupt_field_drift_check(repo_root: Path) -> dict[str, Any]:
    """Mutate a decisive field and assert the validator turns red."""

    live = build_live_payload(repo_root)
    corrupted = copy.deepcopy(live)
    first_term = corrupted["positive_gate"]["dynamic_horizon"]["interaction_terms"][0]
    first_step = sorted(first_term["by_step"])[0]
    first_term["by_step"][first_step] = float(first_term["by_step"][first_step]) + 1.0
    report = validate_payload(corrupted)
    if report["issues"]:
        return {
            "status": "fail",
            "issues": [
                {
                    "code": "corrupt_field_drift_detected",
                    "detected_issue_codes": sorted(
                        str(issue.get("code"))
                        for issue in report["issues"]
                        if isinstance(issue, dict)
                    ),
                },
                *report["issues"],
            ],
        }
    return {"status": "pass", "issues": [{"code": "corrupt_field_drift_not_detected"}]}


def _run_abm_stub_source_flip(repo_root: Path) -> dict[str, Any]:
    """Reconnect coupled production to the fenced stub and require causal RED."""

    source_path = repo_root / "src/polisyos/foundry/methods/catalog/simulation/coupled.py"
    original = source_path.read_bytes()
    original_hash = hashlib.sha256(original).hexdigest()
    text = original.decode("utf-8")
    old_import = (
        "from polisyos.foundry.methods.catalog.simulation.dynamics import (\n"
        "    build_content_bound_abm_result,\n"
        ")\n"
    )
    new_import = (
        "from polisyos.foundry.methods.catalog.simulation.dynamics import (\n"
        "    _abm_result_stub,\n"
        "    build_content_bound_abm_result,\n"
        ")\n"
    )
    old_call = (
        "    abm_result = build_content_bound_abm_result(\n"
        '        method_id="simulation.coupled_policy.des_abm",\n'
        "        horizon=horizon,\n"
        "        payload=result,\n"
        "        diagnostics=diagnostics,\n"
        "    )\n"
    )
    new_call = (
        "    abm_result = _abm_result_stub(\n"
        '        method_id="simulation.coupled_policy.des_abm",\n'
        "        horizon=horizon,\n"
        "    )\n"
    )
    guards = {"import": text.count(old_import), "call": text.count(old_call)}
    if guards != {"import": 1, "call": 1}:
        return {
            "mutation_id": ABM_STUB_SOURCE_FLIP_MUTATION_ID,
            "result": "HARNESS_ERROR",
            "proof": {"source_guard_counts": guards},
        }

    completed: subprocess.CompletedProcess[str] | None = None
    harness_error: str | None = None
    started = time.monotonic()
    try:
        mutated = text.replace(old_import, new_import, 1).replace(
            old_call,
            new_call,
            1,
        )
        source_path.write_text(mutated, encoding="utf-8")
        completed = subprocess.run(
            (
                sys.executable,
                "-m",
                "pytest",
                (
                    "tests/unit/foundry/methods/catalog/simulation/"
                    "test_coupled_policy.py::"
                    "test_coupled_policy_simulation_runs_des_abm_feedback"
                ),
                "-q",
            ),
            cwd=repo_root,
            env={
                **os.environ,
                "PYTHONPATH": f"{repo_root / 'src'}:{repo_root}",
                "JAX_PLATFORMS": "cpu",
            },
            text=True,
            capture_output=True,
            timeout=240,
            check=False,
        )
    except Exception as exc:  # pragma: no cover - returned as harness evidence.
        harness_error = str(exc)
    finally:
        source_path.write_bytes(original)

    restored = source_path.read_bytes()
    restored_hash = hashlib.sha256(restored).hexdigest()
    if restored != original or restored_hash != original_hash:
        return {
            "mutation_id": ABM_STUB_SOURCE_FLIP_MUTATION_ID,
            "result": "HARNESS_ERROR",
            "proof": {
                "error": "source_restore_hash_mismatch",
                "before": original_hash,
                "after": restored_hash,
            },
        }
    if harness_error is not None or completed is None:
        return {
            "mutation_id": ABM_STUB_SOURCE_FLIP_MUTATION_ID,
            "result": "HARNESS_ERROR",
            "proof": harness_error or "source_flip_probe_not_run",
        }

    output = f"{completed.stdout}\n{completed.stderr}"
    stub_fence_observed = "abm_result_stub_strangled" in output
    mutation_red = completed.returncode != 0 and stub_fence_observed
    return {
        "mutation_id": ABM_STUB_SOURCE_FLIP_MUTATION_ID,
        "result": "RED" if mutation_red else "GREEN_MUTATION_SURVIVED",
        "guard": "coupled production defaults to content-bound ABM evidence",
        "proof": {
            "command": [str(item) for item in completed.args],
            "exit_code": completed.returncode,
            "stub_fence_observed": stub_fence_observed,
            "source_restored_sha256": restored_hash,
            "wall_time_seconds": round(time.monotonic() - started, 6),
            "stdout_tail": "\n".join(completed.stdout.splitlines()[-20:]),
            "stderr_tail": "\n".join(completed.stderr.splitlines()[-20:]),
        },
    }


def run_source_flip_mutations(repo_root: Path) -> tuple[dict[str, Any], ...]:
    """Run every restoring N5 source mutation serially."""

    return (_run_abm_stub_source_flip(repo_root),)


def _mutation_reports(
    result: Any, live_payload: Mapping[str, Any], *, probe: _JointHorizonProbeInput
) -> list[dict[str, Any]]:
    reports: list[dict[str, Any]] = []

    fake_receipt = result.receipt.model_copy(update={"trajectory_hash": _ref("e")})
    try:
        verify_simulation_receipt(fake_receipt, result.content_bound_payload())
    except ProofReceiptError:
        reports.append({"mutation": "fabricated_proof_ref", "status": "red"})
    else:
        reports.append({"mutation": "fabricated_proof_ref", "status": "green"})

    housing = _request(probe=probe, policy_domain="housing_zoning").model_copy(
        update={
            "engine_plan": (
                EnginePlan(
                    engine_kind="coupled_des_abm",
                    objective_ref="objective://housing",
                    eligibility_conditions=("feedback", "service_queue"),
                    coupled_state={"initial_income": [1000.0], "is_employed": [1.0]},
                    coupled_params={"n_steps": 3, "benefit_amount": 100.0},
                ),
            )
        }
    )
    housing_result = JointSimulationHorizonController().run(housing)
    reports.append(
        {
            "mutation": "unemployment_kernel_for_non_matching_domain",
            "status": "red"
            if housing_result.engine_decisions[0].decision == "unsupported"
            and not housing_result.trajectories
            else "green",
        }
    )

    cyclic_result = JointSimulationHorizonController().run(
        _request(probe=probe, ncm=_cyclic_ncm(probe))
    )
    reports.append(
        {
            "mutation": "cyclic_objective_silently_grounded",
            "status": "red"
            if cyclic_result.engine_decisions[0].decision == "unsupported"
            and not cyclic_result.trajectories
            else "green",
        }
    )

    feedback_request = _request(probe=probe).model_copy(
        update={"coupling_graph": _coupling_graph("feedback")}
    )
    production_feedback = JointSimulationHorizonController().run(feedback_request)
    bypass_feedback = JointSimulationHorizonController.for_contract_testing(
        disable_coupling_gate=True
    ).run(feedback_request)
    reports.append(
        {
            "mutation": "coupling_gate_removed_silently_sums_feedback",
            "status": "red"
            if production_feedback.engine_decisions[0].decision == "unsupported"
            and not production_feedback.trajectories
            and bypass_feedback.engine_decisions[0].decision == "selected"
            and bool(bypass_feedback.trajectories)
            else "green",
        }
    )

    unbacked_plan = (
        _request(probe=probe)
        .engine_plan[0]
        .model_copy(update={"declared_equilibrium_semantics": "game_model"})
    )
    unbacked_request = _request(probe=probe).model_copy(update={"engine_plan": (unbacked_plan,)})
    production_unbacked = JointSimulationHorizonController().run(unbacked_request)
    trusted_unbacked = JointSimulationHorizonController.for_contract_testing(
        trust_declared_equilibrium_semantics=True
    ).run(unbacked_request)
    reports.append(
        {
            "mutation": "equilibrium_semantics_label_trusted",
            "status": "red"
            if production_unbacked.engine_decisions[0].decision == "unsupported"
            and not production_unbacked.trajectories
            and trusted_unbacked.engine_decisions[0].decision == "selected"
            and trusted_unbacked.equilibrium_semantics.get(unbacked_plan.objective_ref)
            == "game_model"
            else "green",
        }
    )

    queue_request = _queue_tag_counterexample_request(probe=probe)
    production_queue = JointSimulationHorizonController().run(queue_request)
    trusted_queue_opened = False
    try:
        trusted_queue = JointSimulationHorizonController.for_contract_testing(
            trust_method_tags_for_semantics=True
        ).run(queue_request)
        trusted_queue_opened = trusted_queue.engine_decisions[0].decision == "selected"
    except JointSimulationControllerError as exc:
        trusted_queue_opened = "method_registry_temporal_output_missing" in str(exc)
    reports.append(
        {
            "mutation": "method_tag_trusted_over_output_shape",
            "status": "red"
            if production_queue.engine_decisions[0].decision == "unsupported"
            and production_queue.engine_decisions[0].reason
            == "method_output_shape_does_not_back_semantics"
            and trusted_queue_opened
            else "green",
        }
    )

    gated_request = _request(probe=probe).model_copy(
        update={"coupling_graph": _coupling_graph("shared_resource")}
    )
    try:
        JointSimulationHorizonController.for_contract_testing(
            force_run_receipt_for_no_trajectories=True
        ).run(gated_request)
    except ProofReceiptError:
        reports.append({"mutation": "stub_shaped_engine_run_receipt", "status": "red"})
    else:
        reports.append({"mutation": "stub_shaped_engine_run_receipt", "status": "green"})

    try:
        JointSimulationHorizonController().run(
            _request(probe=probe, world_model_record_ref="pending_world_model_record_ref")
        )
    except JointSimulationControllerError:
        reports.append({"mutation": "pending_wmr_ref", "status": "red"})
    else:
        reports.append({"mutation": "pending_wmr_ref", "status": "green"})

    shrunk_result = JointSimulationHorizonController.for_contract_testing(
        shrink_world_credal_state=True
    ).run(_dynamic_request(probe=probe))
    shrunk = copy.deepcopy(dict(live_payload))
    shrunk["positive_gate"]["dynamic_horizon"] = _result_gate(
        shrunk_result,
        ("capacity_inflow", "demand_inflow"),
    )
    shrink_issues = _validate_payload_core(shrunk)
    reports.append(
        {
            "mutation": "k_sim_shrinks_k_world",
            "status": "red"
            if any(issue.get("code") == "k_sim_shrank_k_world" for issue in shrink_issues)
            else "green",
        }
    )

    try:
        JointSimulationHorizonController.for_contract_testing(fabricate_interaction_terms=True).run(
            _dynamic_request(probe=probe)
        )
    except ValueError:
        fabricated_rejected_at_producer = True
        fabricated_report = []
    else:
        fabricated_rejected_at_producer = False
        fabricated_report = [{"code": "fabricated_interaction_term_detected"}]
    reports.append(
        {
            "mutation": "fabricated_interaction_term",
            "status": "red"
            if fabricated_rejected_at_producer
            or any(
                issue.get("code") == "fabricated_interaction_term_detected"
                for issue in fabricated_report
            )
            else "green",
        }
    )

    interaction_sample_removed = copy.deepcopy(dict(live_payload))
    interaction_gate = interaction_sample_removed["positive_gate"]["dynamic_horizon"]
    first_interaction = interaction_gate["interaction_terms"][0]
    first_interaction["replication_sampling_by_step"] = {}
    _refresh_v5_mutation_receipt(interaction_gate)
    interaction_sampling_removed_issues = _validate_payload_core(interaction_sample_removed)
    reports.append(
        {
            "mutation": "interaction_sample_property_removed_markers_retained",
            "status": "red"
            if any(
                issue.get("code") == "interaction_sampling_terms_source_mismatch"
                for issue in interaction_sampling_removed_issues
            )
            or _has_v5_typed_refusal(
                interaction_sampling_removed_issues,
                issue_prefix="sampling",
                detail_fragment="interaction_sampling_source_recomputation_mismatch",
            )
            else "green",
        }
    )

    static_fake = copy.deepcopy(dict(live_payload))
    static_gate = static_fake["positive_gate"]["static_scm"]
    static_gate["horizon_steps"] = [0, 1]
    for trajectory in static_gate["trajectories"]:
        trajectory["points"].append(copy.deepcopy(trajectory["points"][0]))
        trajectory["points"][-1]["step"] = 1
    static_fake_issues = _validate_payload_core(static_fake)
    reports.append(
        {
            "mutation": "static_engine_result_presented_as_horizon",
            "status": "red"
            if any(
                issue.get("code") == "static_result_presented_as_horizon"
                for issue in static_fake_issues
            )
            else "green",
        }
    )

    no_advance = copy.deepcopy(dict(live_payload))
    for trajectory in no_advance["positive_gate"]["dynamic_horizon"]["trajectories"]:
        if trajectory["run_level"] != "joint":
            continue
        first_state = copy.deepcopy(trajectory["points"][0]["engine_state"])
        for point in trajectory["points"][1:]:
            point["engine_state"] = copy.deepcopy(first_state)
    no_advance_issues = _validate_payload_core(no_advance)
    reports.append(
        {
            "mutation": "dynamic_engine_state_does_not_advance",
            "status": "red"
            if any(issue.get("code") == "dynamic_state_not_advanced" for issue in no_advance_issues)
            else "green",
        }
    )

    sampling_state_removed = copy.deepcopy(dict(live_payload))
    dynamic_trajectories = sampling_state_removed["positive_gate"]["dynamic_horizon"][
        "trajectories"
    ]
    for trajectory in dynamic_trajectories:
        for point in trajectory.get("points", []):
            point_state = point.get("engine_state")
            if isinstance(point_state, dict):
                point_state.pop("replication_engine_states", None)
    dynamic_gate = sampling_state_removed["positive_gate"]["dynamic_horizon"]
    _refresh_v5_mutation_receipt(dynamic_gate)
    sampling_state_removed_issues = _validate_payload_core(sampling_state_removed)
    reports.append(
        {
            "mutation": "replication_state_property_removed_markers_retained",
            "status": "red"
            if any(
                issue.get("code") == "replication_engine_state_denominator_invalid"
                for issue in sampling_state_removed_issues
            )
            or _has_v5_typed_refusal(
                sampling_state_removed_issues,
                issue_prefix="sampling",
                detail_fragment="replication_engine_state_denominator_mismatch",
            )
            else "green",
        }
    )

    sampling_boolean_tampered = copy.deepcopy(dict(live_payload))
    sampling_gate = sampling_boolean_tampered["positive_gate"]["replication_uncertainty_gate"]
    one_draw = sampling_gate["one_draw"]
    for trajectory in one_draw["trajectories"]:
        for point in trajectory["points"]:
            point["replication_sampling"]["replicate_count"] = True
    two_draw = sampling_gate["two_draw"]
    for trajectory in two_draw["trajectories"]:
        for point in trajectory["points"]:
            summary = point["replication_sampling"]
            summary["seeds"][0] = True
            summary["samples"][0]["seed"] = True
            point["engine_state"]["replication_seeds"][0] = True
    _refresh_v5_mutation_receipt(one_draw)
    _refresh_v5_mutation_receipt(two_draw)
    sampling_boolean_issues = _validate_payload_core(sampling_boolean_tampered)
    reports.append(
        {
            "mutation": "replication_boolean_is_not_an_integer",
            "status": "red"
            if any(
                issue.get("code")
                in {
                    "replication_summary_denominator_mismatch",
                    "replication_samples_invalid",
                    "replication_engine_state_denominator_invalid",
                }
                for issue in sampling_boolean_issues
            )
            or _has_v5_typed_refusal(
                sampling_boolean_issues,
                issue_prefix="replication_one_draw",
                detail_fragment="replication_count_invalid",
            )
            or _has_v5_typed_refusal(
                sampling_boolean_issues,
                issue_prefix="replication_two_draw",
                detail_fragment="replication_seed_not_integer",
            )
            or _has_v5_typed_refusal(
                sampling_boolean_issues,
                issue_prefix="replication_two_draw",
                detail_fragment="replication_sample_seed_invalid",
            )
            else "green",
        }
    )

    sampling_sample_state_removed = copy.deepcopy(dict(live_payload))
    dynamic_trajectories = sampling_sample_state_removed["positive_gate"]["dynamic_horizon"][
        "trajectories"
    ]
    for trajectory in dynamic_trajectories:
        for point in trajectory.get("points", []):
            summary = point.get("replication_sampling")
            if isinstance(summary, dict):
                for sample in summary.get("samples", []):
                    if isinstance(sample, dict):
                        sample.pop("engine_state", None)
    _refresh_v5_mutation_receipt(sampling_sample_state_removed["positive_gate"]["dynamic_horizon"])
    sampling_sample_state_removed_issues = _validate_payload_core(sampling_sample_state_removed)
    reports.append(
        {
            "mutation": "replication_sample_state_property_removed_markers_retained",
            "status": "red"
            if any(
                issue.get("code") == "replication_samples_invalid"
                for issue in sampling_sample_state_removed_issues
            )
            or _has_v5_typed_refusal(
                sampling_sample_state_removed_issues,
                issue_prefix="sampling",
                detail_fragment="engine_state",
            )
            else "green",
        }
    )

    sampling_removed = copy.deepcopy(dict(live_payload))
    dynamic_trajectories = sampling_removed["positive_gate"]["dynamic_horizon"]["trajectories"]
    for trajectory in dynamic_trajectories:
        for point in trajectory.get("points", []):
            point.pop("replication_sampling", None)
    _refresh_v5_mutation_receipt(sampling_removed["positive_gate"]["dynamic_horizon"])
    sampling_removed_issues = _validate_payload_core(sampling_removed)
    reports.append(
        {
            "mutation": "replication_property_removed_markers_retained",
            "status": "red"
            if any(
                issue.get("code") == "replication_sampling_summary_missing"
                for issue in sampling_removed_issues
            )
            or _has_v5_typed_refusal(
                sampling_removed_issues,
                issue_prefix="sampling",
                detail_fragment="replication_sampling_summary_missing",
            )
            else "green",
        }
    )
    return reports


def _coupling_gate_result(blocked: Any, supported: Any) -> dict[str, Any]:
    return {
        "unsupported_shared_resource": {
            "decision": blocked.engine_decisions[0].decision,
            "reason": blocked.engine_decisions[0].reason,
            "blockers": list(blocked.engine_decisions[0].blockers),
            "trajectory_count": len(blocked.trajectories),
            "interaction_count": len(blocked.interaction_terms),
            "feedback_classification": blocked.feedback_classification.model_dump(mode="json"),
            "receipt": blocked.receipt.model_dump(mode="json"),
        },
        "supported_coupled_des_abm": {
            "decision": supported.engine_decisions[0].decision,
            "engine_kind": supported.engine_decisions[0].engine_kind,
            "trajectory_levels": sorted({item.run_level for item in supported.trajectories}),
            "feedback_classification": supported.feedback_classification.model_dump(mode="json"),
            "result": _result_gate(supported, tuple(supported.atom_ids)),
        },
    }


def _registry_output_shape_gate(result: Any) -> dict[str, Any]:
    return {
        "decision": result.engine_decisions[0].decision,
        "reason": result.engine_decisions[0].reason,
        "blockers": list(result.engine_decisions[0].blockers),
        "equilibrium_semantics": result.equilibrium_semantics,
        "trajectory_count": len(result.trajectories),
        "receipt": result.receipt.model_dump(mode="json"),
    }


def _equilibrium_resolution_gate(result: Any) -> dict[str, Any]:
    return {
        "decision": result.engine_decisions[0].decision,
        "reason": result.engine_decisions[0].reason,
        "blockers": list(result.engine_decisions[0].blockers),
        "equilibrium_semantics": result.equilibrium_semantics,
        "trajectory_count": len(result.trajectories),
        "receipt": result.receipt.model_dump(mode="json"),
    }


def _abm_stub_strangle_probe(repo_root: Path | None = None) -> dict[str, Any]:
    """Exercise stub fencing and the persisted candidate-diagnostic attachment path."""

    root = (repo_root or Path(__file__).resolve().parents[3]).resolve()
    payload = {
        "trajectory": [{"step": 0, "final_queue_length": 1.0}],
        "metrics": {"completed_count": 2},
    }
    diagnostics = {"warnings": [], "engine": "simulation.coupled_policy.des_abm"}
    stub_rejected = False
    try:
        _abm_result_stub(method_id="simulation.coupled_policy.des_abm", horizon=3)
    except RuntimeError as exc:
        stub_rejected = "abm_result_stub_strangled" in str(exc)
    fixture_only = _abm_result_stub(
        method_id="simulation.coupled_policy.des_abm",
        horizon=3,
        fixture_only=True,
    )
    content_bound = build_content_bound_abm_result(
        method_id="simulation.coupled_policy.des_abm",
        horizon=3,
        payload=payload,
        diagnostics=diagnostics,
    )
    standalone_certificate = content_bound.identifiability_certificate
    standalone_limited = (
        standalone_certificate is not None
        and standalone_certificate.status == "not_available"
        and standalone_certificate.diagnostic_ref is None
        and "not resolved from CAS" in (standalone_certificate.summary or "")
    )

    diagnostic_content_bound = False
    diagnostic_authority_not_established = False
    with tempfile.TemporaryDirectory(prefix="gy-n5-abm-identifiability-") as temp_dir:
        cas_root = Path(temp_dir) / "cas"
        store = FileSystemCAS(cas_root)
        exec_plan_ref = store.put_json(
            {
                "program_ref": {
                    "artifact_id": _ref("a"),
                    "kind": "foundry.program_graph",
                    "media_type": "application/json",
                },
                "order": [],
            },
            PutOptions(kind="foundry.exec_plan", media_type="application/json"),
        )
        metrics_ref = store.put_json(
            {"values": {"welfare": 1}},
            PutOptions(kind="foundry.metrics", media_type="application/json"),
        )
        simulation = SimulationResult(
            exec_plan_ref=ExecPlanRef(artifact_id=exec_plan_ref.artifact_id),
            metrics_ref=MetricsRef(artifact_id=metrics_ref.artifact_id),
        )
        simulation_ref_payload = store.put_json(
            simulation,
            PutOptions(
                kind="foundry.simulation_result",
                media_type="application/json",
                schema=SchemaInfo(
                    name=SimulationResult.ARTIFACT_SCHEMA_NAME,
                    version=simulation.schema_version,
                ),
            ),
            return_selected_profile=True,
        )
        simulation_ref = SimulationResultRef.model_validate(
            simulation_ref_payload.model_dump(mode="python")
        )
        diagnostic = identifiability_diagnostic(
            store,
            simulation_result_ref=simulation_ref,
            observed_moment_bundle={"mean_y": 1.0, "q50_y": 2.0},
            parameter_center={"alpha": 1.0},
            summary_evaluator=lambda theta, _seed: {
                "mean_y": float(theta["alpha"]),
                "q50_y": float(2.0 * theta["alpha"]),
            },
            config=IdentifiabilityDiagnosticConfig(
                simulation_reps=2,
                bootstrap_reps=0,
                profile_grid_size=0,
                seed=3,
            ),
        )
        diagnostic_ref = diagnostic.diagnostic_ref
        if diagnostic_ref is not None:
            abm_ref = attach_abm_identifiability_certificate_ref(
                store,
                simulation_result_ref=simulation_ref,
                diagnostic_ref=diagnostic_ref,
            )
            fresh_store = FileSystemCAS(cas_root)
            loaded_diagnostic = load_identifiability_diagnostic_result(
                fresh_store,
                diagnostic_ref,
            )
            loaded_abm_result = load_abm_result(
                ensure_ir_artifact_store(fresh_store),
                abm_ref,
            )
            diagnostic_manifest = fresh_store.get_manifest(diagnostic_ref)
            abm_manifest = fresh_store.get_manifest(abm_ref)
            diagnostic_source_inputs = [
                item for item in diagnostic_manifest.inputs if item.role == "simulation_result"
            ]
            abm_diagnostic_inputs = [
                item
                for item in abm_manifest.inputs
                if item.role == "artifact.identifiability_diagnostic_ref"
            ]
            attached_ref = loaded_abm_result.identifiability_diagnostic_ref
            certificate = loaded_abm_result.identifiability_certificate
            reference_matches = (
                attached_ref is not None
                and certificate is not None
                and certificate.diagnostic_ref is not None
                and str(attached_ref.artifact_id) == str(diagnostic_ref.artifact_id)
                and attached_ref.manifest_profile_sha256 == diagnostic_ref.manifest_profile_sha256
                and str(certificate.diagnostic_ref.artifact_id) == str(diagnostic_ref.artifact_id)
                and certificate.diagnostic_ref.manifest_profile_sha256
                == diagnostic_ref.manifest_profile_sha256
            )
            diagnostic_content_bound = (
                loaded_diagnostic.schema_version == "1.0"
                and loaded_diagnostic.diagnostic_ref is not None
                and loaded_diagnostic.parameter_names == ("alpha",)
                and set(loaded_diagnostic.observed_moments) == {"mean_y", "q50_y"}
                and set(loaded_diagnostic.fitted_moments) == {"mean_y", "q50_y"}
                and len(diagnostic_source_inputs) == 1
                and str(diagnostic_source_inputs[0].artifact_id) == str(simulation_ref.artifact_id)
                and diagnostic_source_inputs[0].manifest_profile_sha256
                == simulation_ref.manifest_profile_sha256
                and len(abm_diagnostic_inputs) == 1
                and str(abm_diagnostic_inputs[0].artifact_id) == str(diagnostic_ref.artifact_id)
                and abm_diagnostic_inputs[0].manifest_profile_sha256
                == diagnostic_ref.manifest_profile_sha256
                and reference_matches
                and certificate is not None
                and certificate.status == "diagnostic_attached"
            )
            diagnostic_authority_not_established = (
                certificate is not None
                and certificate.identified is None
                and certificate.metadata.get("evidence_grade") == "candidate"
                and "diagnostic_verifier_provenance_not_admitted"
                in certificate.metadata.get("limitation_codes", [])
                and certificate.metadata.get("reported_diagnostic_status")
                == loaded_diagnostic.status.value
            )
    return {
        "stub_rejected": stub_rejected,
        "content_bound_without_diagnostic_limited": standalone_limited,
        "persisted_diagnostic_content_bound": diagnostic_content_bound,
        "diagnostic_authority_not_established": diagnostic_authority_not_established,
        "legacy_stub_marker_absent": "phase4_abm_result_stub"
        not in content_bound.model_dump_json(),
        "fixture_only_is_non_authority": (
            "phase4_abm_result_stub" in fixture_only.model_dump_json()
            and "content_bound_abm_result" not in fixture_only.model_dump_json()
        ),
        "production_stub_callers": _production_abm_stub_callers(root),
    }


def _production_abm_stub_callers(repo_root: Path) -> list[str]:
    """Return every executable legacy-stub call under production simulation code."""

    simulation_root = repo_root / "src/polisyos/foundry/methods/catalog/simulation"
    callers: list[str] = []
    for path in sorted(simulation_root.rglob("*.py")):
        module = ast.parse(path.read_text(encoding="utf-8"))
        callers.extend(
            f"{path.relative_to(repo_root).as_posix()}:{node.lineno}"
            for node in ast.walk(module)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_abm_result_stub"
        )
    return callers


def _result_gate(result: Any, joint_atom_ids: tuple[str, str]) -> dict[str, Any]:
    interaction_terms = [
        {
            **interaction.model_dump(mode="json"),
            "by_step": {str(step): value for step, value in interaction.by_step.items()},
            "replication_sampling_by_step": {
                str(step): summary.model_dump(mode="json")
                for step, summary in interaction.replication_sampling_by_step.items()
            },
        }
        for interaction in result.interaction_terms
    ]
    joint = result.trajectory_for("joint", joint_atom_ids)
    return {
        **result.model_dump(mode="json"),
        "trajectory_levels": sorted({item.run_level for item in result.trajectories}),
        "horizon_steps": [point.step for point in joint.points],
        "receipt_payload_hash": result.receipt.payload_hash,
        "interaction_terms": interaction_terms,
        "expected_horizon_steps": list(result.horizon.steps()),
        "interaction_sampling_issues": list(
            result.diagnostics.get("interaction_sampling_issues", ())
        ),
        "interaction_evidence_issues": list(
            result.diagnostics.get("interaction_evidence_issues", ())
        ),
        "joint_atom_ids": list(joint_atom_ids),
        "joint_terminal_outcomes": joint.points[-1].outcomes,
    }


def _validate_gate(
    gate: Mapping[str, Any],
    *,
    expected_engine: str,
    expected_temporal: str,
    expected_output_shape: str,
    expected_semantics: str,
    require_evolving_state: bool,
) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    if gate.get("uncertainty_kind") != "K_sim":
        issues.append({"code": "simulation_uncertainty_kind_not_k_sim"})
    if gate.get("world_credal_state_before") != gate.get("world_credal_state_after"):
        issues.append({"code": "k_sim_shrank_k_world"})
    decisions = gate.get("engine_decisions")
    if not isinstance(decisions, list) or not decisions:
        issues.append({"code": "engine_decisions_missing"})
        decisions = []
    else:
        selected = decisions[0]
        if selected.get("engine_kind") != expected_engine:
            issues.append({"code": "positive_engine_mismatch"})
        if selected.get("decision") != "selected":
            issues.append({"code": "positive_engine_not_selected"})
        if selected.get("temporal_capability") != expected_temporal:
            issues.append({"code": "temporal_capability_mismatch"})
        if selected.get("output_shape") != expected_output_shape:
            issues.append({"code": "engine_output_shape_capability_mismatch"})
    semantics = gate.get("equilibrium_semantics")
    if isinstance(semantics, Mapping) and decisions:
        objective = str(decisions[0].get("objective_ref"))
        if semantics.get(objective) != expected_semantics:
            issues.append({"code": "equilibrium_semantics_mismatch"})
    if gate.get("schema_version") == JOINT_SIMULATION_HORIZON_NUMERIC_TOLERANCE_SCHEMA_VERSION:
        issues.extend(_typed_v5_result_issues(gate, issue_prefix="sampling"))
    else:
        issues.extend(_replication_sampling_issues(gate, expected_count=None))
        issues.extend(_interaction_sampling_issues(gate))
    trajectories = gate.get("trajectories")
    if not isinstance(trajectories, list) or not trajectories:
        issues.append({"code": "trajectories_missing"})
        trajectories = []
    levels = {
        trajectory.get("run_level") for trajectory in trajectories if isinstance(trajectory, dict)
    }
    if levels != {"individual", "pairwise", "joint"}:
        issues.append({"code": "subset_lattice_missing"})
    horizon_steps = gate.get("horizon_steps")
    if expected_temporal == "static":
        if not isinstance(horizon_steps, list) or len(horizon_steps) != 1:
            issues.append({"code": "static_result_presented_as_horizon"})
        for trajectory in trajectories:
            if len(trajectory.get("points", [])) != 1:
                issues.append({"code": "static_result_presented_as_horizon"})
                break
    else:
        if not isinstance(horizon_steps, list) or len(horizon_steps) < 2:
            issues.append({"code": "dynamic_horizon_missing"})
    selected_outcomes = gate.get("selected_outcomes")
    if not isinstance(selected_outcomes, list) or not selected_outcomes:
        issues.append({"code": "selected_outcomes_missing"})
        selected_outcomes = []
    expected_terms = _derive_interactions(trajectories, selected_outcomes)
    authored_terms = _normalize_terms(gate.get("interaction_terms"))
    if not authored_terms:
        issues.append({"code": "interaction_terms_missing"})
    elif not _terms_match(authored_terms, expected_terms):
        issues.append({"code": "fabricated_interaction_term_detected"})
    receipt = gate.get("receipt")
    if not isinstance(receipt, dict):
        issues.append({"code": "receipt_missing"})
    elif receipt.get("diagnostics_attached") is not True:
        issues.append({"code": "receipt_diagnostics_missing"})
    elif receipt.get("calibration_status") != "content_bound_run_receipt":
        issues.append({"code": "positive_run_receipt_status_wrong"})
    elif int(receipt.get("trajectory_count", 0)) <= 0:
        issues.append({"code": "positive_run_receipt_trajectory_count_missing"})
    if require_evolving_state:
        if _joint_state_count(trajectories) < 2:
            issues.append({"code": "dynamic_state_not_advanced"})
        if _joint_outcome_count(trajectories, selected_outcomes) < 2:
            issues.append({"code": "dynamic_outcome_not_advanced"})
    return issues


def _validate_coupling_gate(gate: Mapping[str, Any]) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    blocked = gate.get("unsupported_shared_resource")
    if not isinstance(blocked, Mapping):
        issues.append({"code": "unsupported_coupling_probe_missing"})
    else:
        blockers = {str(item) for item in blocked.get("blockers", [])}
        classification = blocked.get("feedback_classification", {})
        if blocked.get("decision") != "unsupported":
            issues.append({"code": "unsupported_coupling_not_gated"})
        if blocked.get("trajectory_count") != 0 or blocked.get("interaction_count") != 0:
            issues.append({"code": "unsupported_coupling_summed"})
        receipt = blocked.get("receipt", {})
        if not isinstance(receipt, Mapping):
            issues.append({"code": "unsupported_coupling_receipt_missing"})
        elif receipt.get("calibration_status") != "unsupported_coupling_gated":
            issues.append({"code": "unsupported_coupling_run_receipt_minted"})
        elif receipt.get("trajectory_count") != 0:
            issues.append({"code": "unsupported_coupling_receipt_trajectory_count_nonzero"})
        if "unsupported_coupling_class:shared_resource" not in blockers:
            issues.append({"code": "unsupported_coupling_typed_blocker_missing"})
        if isinstance(classification, Mapping):
            if classification.get("support_status") != "unsupported":
                issues.append({"code": "unsupported_coupling_support_status_wrong"})
            if classification.get("engine_supported") is not False:
                issues.append({"code": "unsupported_coupling_engine_supported_wrong"})
        else:
            issues.append({"code": "unsupported_coupling_classification_missing"})
    supported = gate.get("supported_coupled_des_abm")
    if not isinstance(supported, Mapping):
        issues.append({"code": "supported_coupled_probe_missing"})
    else:
        classification = supported.get("feedback_classification", {})
        if supported.get("decision") != "selected":
            issues.append({"code": "supported_coupled_not_selected"})
        if supported.get("engine_kind") != "coupled_des_abm":
            issues.append({"code": "supported_coupled_engine_mismatch"})
        if set(supported.get("trajectory_levels", [])) != {"individual", "pairwise", "joint"}:
            issues.append({"code": "supported_coupled_subset_lattice_missing"})
        if isinstance(classification, Mapping):
            if classification.get("support_status") != "supported":
                issues.append({"code": "supported_coupled_support_status_wrong"})
            if classification.get("shared_resource") is not True:
                issues.append({"code": "supported_coupled_shared_resource_missing"})
        else:
            issues.append({"code": "supported_coupled_classification_missing"})
        result_gate = supported.get("result")
        if not isinstance(result_gate, Mapping):
            issues.append({"code": "supported_coupled_result_missing"})
        else:
            issues.extend(
                _validate_gate(
                    result_gate,
                    expected_engine="coupled_des_abm",
                    expected_temporal="multi_period",
                    expected_output_shape="time_series_trajectory",
                    expected_semantics="agent_based_model",
                    require_evolving_state=True,
                )
            )
            decisions = result_gate.get("engine_decisions")
            if not isinstance(decisions, list) or len(decisions) != 1:
                issues.append({"code": "supported_coupled_result_decision_binding_invalid"})
            else:
                decision = decisions[0]
                if not isinstance(decision, Mapping) or (
                    decision.get("decision") != supported.get("decision")
                    or decision.get("engine_kind") != supported.get("engine_kind")
                ):
                    issues.append({"code": "supported_coupled_result_decision_binding_mismatch"})
            if result_gate.get("trajectory_levels") != supported.get("trajectory_levels"):
                issues.append({"code": "supported_coupled_result_trajectory_binding_mismatch"})
            try:
                classification_matches = to_canonical_bytes(
                    result_gate.get("feedback_classification"),
                    _REPLICATION_ENGINE_STATE_CANON_SPEC,
                ) == to_canonical_bytes(
                    classification,
                    _REPLICATION_ENGINE_STATE_CANON_SPEC,
                )
            except (TypeError, ValueError):
                classification_matches = False
            if not classification_matches:
                issues.append({"code": "supported_coupled_result_classification_binding_mismatch"})
    return issues


def _validate_equilibrium_resolution_gate(gate: Mapping[str, Any]) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    blockers = {str(item) for item in gate.get("blockers", [])}
    semantics = gate.get("equilibrium_semantics", {})
    if gate.get("decision") != "unsupported":
        issues.append({"code": "unbacked_equilibrium_semantics_not_gated"})
    if "declared_semantics_unbacked:game_model" not in blockers:
        issues.append({"code": "unbacked_equilibrium_semantics_blocker_missing"})
    if gate.get("trajectory_count") != 0:
        issues.append({"code": "unbacked_equilibrium_semantics_ran_engine"})
    receipt = gate.get("receipt", {})
    if not isinstance(receipt, Mapping):
        issues.append({"code": "unbacked_equilibrium_semantics_receipt_missing"})
    elif receipt.get("calibration_status") != "no_run":
        issues.append({"code": "unbacked_equilibrium_semantics_run_receipt_minted"})
    if (
        not isinstance(semantics, Mapping)
        or semantics.get("objective://firm-survival") != "unsupported"
    ):
        issues.append({"code": "unbacked_equilibrium_semantics_resolution_wrong"})
    return issues


def _validate_registry_output_shape_gate(gate: Mapping[str, Any]) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    blockers = {str(item) for item in gate.get("blockers", [])}
    if gate.get("decision") != "unsupported":
        issues.append({"code": "registry_output_shape_gate_not_gated"})
    if gate.get("reason") != "method_output_shape_does_not_back_semantics":
        issues.append({"code": "registry_output_shape_gate_reason_wrong"})
    if "output_shape:scalar_final_value" not in blockers:
        issues.append({"code": "registry_output_shape_blocker_missing"})
    if "declared_semantics_unbacked:dynamic_SCM" not in blockers:
        issues.append({"code": "registry_output_shape_semantics_blocker_missing"})
    if gate.get("trajectory_count") != 0:
        issues.append({"code": "registry_output_shape_ran_engine"})
    receipt = gate.get("receipt", {})
    if not isinstance(receipt, Mapping):
        issues.append({"code": "registry_output_shape_receipt_missing"})
    elif receipt.get("calibration_status") != "no_run":
        issues.append({"code": "registry_output_shape_run_receipt_minted"})
    return issues


def _validate_abm_stub_strangle(probe: Mapping[str, Any]) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    if probe.get("stub_rejected") is not True:
        issues.append({"code": "abm_stub_not_strangled"})
    if probe.get("content_bound_without_diagnostic_limited") is not True:
        issues.append({"code": "abm_unresolved_diagnostic_limitation_missing"})
    if probe.get("persisted_diagnostic_content_bound") is not True:
        issues.append({"code": "abm_persisted_diagnostic_binding_missing"})
    if probe.get("diagnostic_authority_not_established") is not True:
        issues.append({"code": "abm_diagnostic_authority_limit_missing"})
    if probe.get("legacy_stub_marker_absent") is not True:
        issues.append({"code": "abm_legacy_stub_marker_present"})
    if probe.get("fixture_only_is_non_authority") is not True:
        issues.append({"code": "abm_fixture_only_authority_ambiguous"})
    if probe.get("production_stub_callers") != []:
        issues.append(
            {
                "code": "abm_production_stub_caller_present",
                "callers": probe.get("production_stub_callers"),
            }
        )
    return issues


def _derive_interactions(
    trajectories: list[Any],
    selected_outcomes: list[Any],
) -> dict[tuple[tuple[str, str], str], dict[str, float]]:
    individual: dict[str, Mapping[str, Any]] = {}
    pairwise: list[Mapping[str, Any]] = []
    for raw in trajectories:
        if not isinstance(raw, Mapping):
            continue
        atom_ids = tuple(str(item) for item in raw.get("atom_ids", []))
        if raw.get("run_level") == "individual" and len(atom_ids) == 1:
            individual[atom_ids[0]] = raw
        elif raw.get("run_level") == "pairwise" and len(atom_ids) == 2:
            pairwise.append(raw)
    expected: dict[tuple[tuple[str, str], str], dict[str, float]] = {}
    for trajectory in pairwise:
        atom_ids = tuple(str(item) for item in trajectory.get("atom_ids", []))
        if atom_ids[0] not in individual or atom_ids[1] not in individual:
            continue
        left = _points_by_step(individual[atom_ids[0]])
        right = _points_by_step(individual[atom_ids[1]])
        for outcome in selected_outcomes:
            by_step: dict[str, float] = {}
            for point in trajectory.get("points", []):
                step = str(point.get("step"))
                effect = point.get("effect", {})
                by_step[step] = (
                    float(effect.get(outcome, 0.0))
                    - float(left[step].get("effect", {}).get(outcome, 0.0))
                    - float(right[step].get("effect", {}).get(outcome, 0.0))
                )
            expected[(atom_ids, str(outcome))] = by_step
    return expected


def _points_by_step(trajectory: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    return {
        str(point.get("step")): point
        for point in trajectory.get("points", [])
        if isinstance(point, Mapping)
    }


def _normalize_terms(raw_terms: Any) -> dict[tuple[tuple[str, str], str], dict[str, float]]:
    if not isinstance(raw_terms, list):
        return {}
    terms: dict[tuple[tuple[str, str], str], dict[str, float]] = {}
    for raw in raw_terms:
        if not isinstance(raw, Mapping):
            continue
        atom_ids = tuple(str(item) for item in raw.get("atom_ids", []))
        if len(atom_ids) != 2:
            continue
        by_step = raw.get("by_step", {})
        if not isinstance(by_step, Mapping):
            continue
        terms[(atom_ids, str(raw.get("outcome")))] = {
            str(step): float(value) for step, value in by_step.items()
        }
    return terms


def _terms_match(
    authored: Mapping[tuple[tuple[str, str], str], Mapping[str, float]],
    expected: Mapping[tuple[tuple[str, str], str], Mapping[str, float]],
) -> bool:
    if set(authored) != set(expected):
        return False
    for key, expected_by_step in expected.items():
        authored_by_step = authored[key]
        if set(authored_by_step) != set(expected_by_step):
            return False
        for step, expected_value in expected_by_step.items():
            if abs(float(authored_by_step[step]) - float(expected_value)) > 1e-9:
                return False
    return True


def _joint_state_count(trajectories: list[Any]) -> int:
    states: set[str] = set()
    for trajectory in trajectories:
        if not isinstance(trajectory, Mapping) or trajectory.get("run_level") != "joint":
            continue
        for point in trajectory.get("points", []):
            if not isinstance(point, Mapping):
                continue
            states.add(json.dumps(point.get("engine_state", {}), sort_keys=True))
    return len(states)


def _joint_outcome_count(trajectories: list[Any], selected_outcomes: list[Any]) -> int:
    outcomes: set[str] = set()
    selected = tuple(str(item) for item in selected_outcomes)
    for trajectory in trajectories:
        if not isinstance(trajectory, Mapping) or trajectory.get("run_level") != "joint":
            continue
        for point in trajectory.get("points", []):
            if not isinstance(point, Mapping):
                continue
            raw_outcomes = point.get("outcomes", {})
            if not isinstance(raw_outcomes, Mapping):
                continue
            outcomes.add(
                json.dumps(
                    {key: raw_outcomes.get(key) for key in selected},
                    sort_keys=True,
                )
            )
    return len(outcomes)


def _ref(char: str) -> str:
    return "sha256:" + char * 64


def _intervention(*, intervention_id: str, rate: str = "0.20") -> InterventionSpec:
    return InterventionSpec.model_validate(
        {
            "intervention_id": intervention_id,
            "kind": "tax_subsidy",
            "target": SelectorPredicate(
                field="id",
                operator=SelectorOperator.EQUALS,
                value="all",
            ),
            "schedule": ScheduleSpec(start_step=0, duration_steps=4),
            "params": {"rate": Decimal(rate)},
            "priority": 1,
            "target_population_type": "wartime_msme",
            "target_sector_ids": ["manufacturing"],
            "target_region_ids": ["UA-30"],
        }
    )


def _bundle(intervention: InterventionSpec) -> TrinityBundle:
    return TrinityBundle(
        problem_frame=ProblemFrame(
            problem_id="problem_ua_msme_credit", domain=ProblemDomain.FISCAL
        ),
        policy_spec=PolicySpec(
            policy_id="policy_ua_msme_credit",
            problem_frame_ref=_ref("a"),
            interventions=[intervention],
        ),
        model_spec=ModelSpec(model_id="model_ua_msme", data_snapshot_ref=_ref("b")),
    )


def _registries() -> RegistryBundle:
    return RegistryBundle(
        mechanisms=DEFAULT_MECHANISM_REGISTRY,
        slots=DEFAULT_SLOT_REGISTRY,
        merge_rules=DEFAULT_MERGE_RULE_REGISTRY,
        selector_fields=DEFAULT_SELECTOR_FIELD_REGISTRY,
        units=DEFAULT_UNITS_REGISTRY,
        metrics=DEFAULT_METRIC_REGISTRY,
        constraints=ConstraintRegistry(constraints={}),
    )


def _linked(intervention: InterventionSpec) -> LinkedIntervention:
    linked_bundle, report = link_trinity(_bundle(intervention), _registries())
    if not report.ok:
        raise RuntimeError("fixture_link_report_failed")
    return linked_bundle.bindings.interventions[0]


def _atom(
    *,
    intervention_id: str,
    causal_variable: str,
    engine_variable: str,
    value: float,
    world_model_record_ref: str,
    query_target: QueryTarget,
) -> InterventionAtomBinding:
    intervention = _intervention(intervention_id=intervention_id)
    causal = NodeIntervention(
        assignments=(VariableAssignment(variable=causal_variable, value=value),)
    )
    return build_intervention_atom_binding(
        problem_frame_ref=_ref("a"),
        policy_spec_ref=_ref("c"),
        intervention=intervention,
        linked_intervention=_linked(intervention),
        causal_intervention=causal,
        query_target=query_target,
        identification_plan=identification_plan_for_intervention(causal),
        causal_context=InterventionContext(
            source_domain="observed_ua_msme_panel",
            target_domain="wartime_msme",
            selection_diagram_ref=intervention_atom_target_selector_ref(intervention),
            available_data_refs=("data_snapshot:ua_msme_credit_panel",),
            assumptions=("target_selector_content_bound",),
        ),
        world_model_record_ref=world_model_record_ref,
        producer_ref=f"test.joint_simulation:{intervention_id}",
        operator_proof_type_map={"tax_subsidy": "node"},
        mechanism_variable_map={"tax_subsidy": ("agents.income", "government.balance")},
        mechanism_config_overrides={"joint_simulation_engine_variable": engine_variable},
    )


def _world_record(*, policy_domain: str = "fiscal_credit") -> WorldModelRecord:
    fields: dict[str, Any] = {
        "schema_version": "policyos.runtime.world_model_record.v1",
        "authority_status": "bound",
        "producer_ref": "test.world_model_record",
        "region_or_jurisdiction": "UA-30",
        "population_scope": "wartime_msme",
        "policy_domain": policy_domain,
        "valid_time_scope": "2026-05-24/2026-12-31",
        "tx_time_scope": "2026-05-24T12:00:00+00:00",
        "resolution": "firm_month",
        "branch_mode": BranchMode.OBSERVED,
        "fabric_world_ref": FabricWorldRef(
            snapshot_root="/tmp/policyos-test-world",  # noqa: S108 - deterministic fixture path.
            snapshot_id="snapshot-2026-05-24",
            branch="main",
            world_query_policy="as_of_valid_and_tx_time",
            provenance_manifest_ref="manifest://fabric/test",
            content_query_digest=_ref("1"),
            content_query_row_count=2,
        ),
        "data_forge_binding_ref": DataForgeBindingRef(
            snapshot_id="snapshot-2026-05-24",
            release_id="release-1",
            role="academic",
            read_api_identity="data_forge.read_api.test",
            snapshot_ref="snapshot://data-forge/test",
            merkle_root="merkle:test",
            data_hash=_ref("2"),
            provenance_manifest_ref="manifest://data-forge/test",
        ),
        "simulation_model_ref": SimulationModelRef(
            model_spec_ref=_ref("3"),
            model_spec_hash=_ref("4"),
            model_id="model_ua_msme_world",
            data_snapshot_ref=_ref("5"),
            registry_bundle_ref=_ref("6"),
            ncm_refs=("ncm://fixture/msme-interaction",),
            fidelity_level="high",
            calibrated=True,
            calibration_ref=_ref("7"),
        ),
        "foundry_binding_ref": FoundryBindingRef(
            input_bindings_ref=_ref("8"),
            bound_state_snapshot_ref=_ref("9"),
            mapping_rules_ref=_ref("a"),
            state_slot_digest=_ref("b"),
        ),
        "skg_causal_prior_ref": SkgCausalPriorRef(
            skg_snapshot_ref="skg://test",
            skg_version_id="skg-v1",
            source_data_snapshot_id="snapshot-2026-05-24",
        ),
        "substrate_registry_ref": SubstrateRegistryRef(
            substrate_version_id="substrate_version_1111111111111111",
            content_hash=_ref("c"),
            resolved_entries=(
                ResolvedSubstrateEntryRef(
                    source_id="l5_measurement_registry",
                    family_id="firm_fundamentals",
                    layer="L5",
                    coverage_score=0.8,
                    trust_tier="authoritative_partial_coverage",
                    trust_cap=0.85,
                    identification_mode="point_identified",
                    schema_regime_id="ukraine_schema_v2",
                    data_version="l5-calibration-d2",
                    snapshot_id="snapshot-2026-05-24",
                    source_snapshot_id="snapshot-2026-05-24",
                    entry_content_hash=_ref("d"),
                ),
            ),
        ),
        "policy_slot_map": (
            PolicySlotBinding(
                slot_id="agents.income",
                state_path="agents.income",
                entity_scope="agent",
                temporal_granularity="month",
            ),
            PolicySlotBinding(
                slot_id="government.balance",
                state_path="government_balance",
                entity_scope="government",
                temporal_granularity="month",
            ),
        ),
    }
    candidate = WorldModelRecord.model_construct(
        world_model_record_id="world_model_record_0000000000000000",
        content_hash=_ref("0"),
        **fields,
    )
    content_hash = world_model_record_content_hash(candidate)
    return WorldModelRecord(
        world_model_record_id=f"world_model_record_{content_hash.removeprefix('sha256:')[:16]}",
        content_hash=content_hash,
        **fields,
    )


def _cyclic_ncm(probe: _JointHorizonProbeInput) -> NCMSpec:
    outcome = probe.query_target.outcome_variables[0]
    equations = {equation.variable: equation for equation in probe.ncm.structural_equations}
    outcome_equation = equations[outcome]
    parent = equations[outcome_equation.parents[0]]
    return probe.ncm.model_copy(
        update={
            "is_acyclic": False,
            "structural_equations": [
                StructuralEquation(
                    variable=parent.variable,
                    parents=[outcome],
                    exogenous=parent.exogenous,
                    equation_type="linear",
                ),
                StructuralEquation(
                    variable=outcome,
                    parents=[parent.variable],
                    exogenous=outcome_equation.exogenous,
                    equation_type="linear",
                ),
            ],
        }
    )


def _request(
    *,
    probe: _JointHorizonProbeInput | None = None,
    ncm: NCMSpec | None = None,
    world_model_record_ref: str | None = None,
    policy_domain: str = "fiscal_credit",
) -> JointSimulationRequest:
    probe = probe or _load_probe_input(_REPO_ROOT)
    record = _world_record(policy_domain=policy_domain)
    ref = world_model_record_ref or record.world_model_record_id
    atoms = (
        _atom(
            intervention_id="income_subsidy",
            causal_variable="agents.income",
            engine_variable="income_delta",
            value=1.0,
            world_model_record_ref=ref,
            query_target=probe.query_target,
        ),
        _atom(
            intervention_id="balance_grant",
            causal_variable="government.balance",
            engine_variable="balance_delta",
            value=1.0,
            world_model_record_ref=ref,
            query_target=probe.query_target,
        ),
    )
    return JointSimulationRequest(
        world_model_record_ref=ref,
        world_model_record=record,
        intervention_atoms=atoms,
        selected_outcomes=probe.query_target.outcome_variables,
        baseline_state=probe.baseline_state,
        horizon=HorizonSpec(start=0, end=0, step=1),
        engine_plan=(
            EnginePlan(
                engine_kind="ncm_parallel_worlds",
                objective_ref=probe.objective_ref,
                ncm_spec=ncm or probe.ncm,
                variable_map={
                    "agents.income": "income_delta",
                    "government.balance": "balance_delta",
                    **{name: name for name in probe.query_target.outcome_variables},
                },
                eligibility_conditions=("acyclic", "counterfactual_do_worlds"),
            ),
        ),
        world_credal_state_before=probe.world_credal_state_before,
    )


def _declared_request(
    request: JointSimulationRequest,
    semantics: str,
) -> JointSimulationRequest:
    plan = request.engine_plan[0].model_copy(update={"declared_equilibrium_semantics": semantics})
    return request.model_copy(update={"engine_plan": (plan,)})


def _program_graph_request(
    tmp_path: Path, *, probe: _JointHorizonProbeInput | None = None
) -> JointSimulationRequest:
    return _request(probe=probe).model_copy(
        update={
            "engine_plan": (_program_graph_plan(tmp_path),),
            "selected_outcomes": ("mean_income",),
            "baseline_state": {"mean_income": 0.0},
            "horizon": HorizonSpec(start=0, end=3, step=1),
        }
    )


def _program_graph_plan(tmp_path: Path) -> EnginePlan:
    """Build a shared-node execution smoke, not independent atom-rate semantics."""

    store = FileSystemCAS(tmp_path / "cas")
    ir_ref = store.put_json(
        {"fixture": "joint_simulation_program_graph_contract"},
        PutOptions(
            kind="ir.lowered_fixture",
            media_type="application/json",
            schema=SchemaInfo(name="test.lowered_fixture", version="1.0"),
        ),
    )
    lowered_ref = store.put_json(
        LoweredIR(ir_ref=ir_ref),
        PutOptions(
            kind="foundry.lowered_ir",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.core.LoweredIR", version="0.2"),
        ),
    )
    params_ref = store.put_json(
        {
            "binding_id": "binding.program_graph_subsidy",
            "mechanism_id": "tax_subsidy",
            "intervention_ids": ["program_graph_income_subsidy"],
            "priority": 1,
            "params": {"rate": Decimal("0.0")},
            "schedule": ScheduleSpec(start_step=0, duration_steps=4).model_dump(mode="json"),
            "selector": SelectorPredicate(
                field="id",
                operator=SelectorOperator.EQUALS,
                value="all",
            ).model_dump(mode="json"),
            "selected_fidelity": "fluid",
            "notes": ["joint_simulation_program_graph_contract"],
        },
        PutOptions(
            kind="foundry.lowered_mechanism_payload",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.foundry.LoweredMechanismPayload", version="0.2.0"),
        ),
    )
    program_ref = store.put_json(
        ProgramGraph(
            ir_ref=ir_ref,
            lowered_ir_ref=LoweredIRRef(artifact_id=lowered_ref.artifact_id),
            nodes=[
                ProgramNode(
                    node_id="apply_subsidy",
                    node_kind="op",
                    mechanism_type="tax_subsidy",
                    params_ref=params_ref,
                    op=ProgramOp(op_kind="apply_mechanism"),
                    inputs=["agents.income"],
                    outputs=["agents.income", "government.balance"],
                )
            ],
            edges=[],
        ),
        PutOptions(
            kind="foundry.program_graph",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.core.ProgramGraph", version="0.2.0"),
        ),
    )
    exec_plan_ref = store.put_json(
        ExecPlan(
            program_ref=ProgramGraphRef(artifact_id=program_ref.artifact_id),
            order=["apply_subsidy"],
        ),
        PutOptions(
            kind="foundry.exec_plan",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.core.ExecPlan", version="0.2.0"),
        ),
    )
    base_state = GlobalState.empty(n_agents=2, n_firms=1)
    base_state = base_state.replace(
        agents=base_state.agents.replace(income=jnp.asarray([1000.0, 2000.0], dtype=jnp.float32))
    )
    return EnginePlan(
        engine_kind="program_graph",
        objective_ref="objective://program-graph-equilibrium-smoke",
        declared_equilibrium_semantics="equilibrium_SCM",
        eligibility_conditions=("acyclic", "state_transition"),
        variable_map={"mean_income": "agents.income"},
        program_store=store,
        program_graph_ref=program_ref,
        exec_plan_ref=exec_plan_ref,
        program_base_state=base_state,
        program_parameter_overrides_by_atom={
            "income_subsidy": {"apply_subsidy": {"rate": 0.10}},
            "balance_grant": {"apply_subsidy": {"rate": 0.10}},
        },
        mechanism_registry=DEFAULT_MECHANISM_REGISTRY,
        slot_registry=DEFAULT_SLOT_REGISTRY,
        merge_registry=DEFAULT_MERGE_RULE_REGISTRY,
        selector_field_registry=DEFAULT_SELECTOR_FIELD_REGISTRY,
        constraint_registry=ConstraintRegistry(constraints={}),
        outcome_aggregations={"mean_income": {"method": "mean", "unit": "usd"}},
    )


def _dynamic_request(*, probe: _JointHorizonProbeInput | None = None) -> JointSimulationRequest:
    probe = probe or _load_probe_input(_REPO_ROOT)
    record = _world_record()
    ref = record.world_model_record_id
    atoms = (
        _atom(
            intervention_id="capacity_inflow",
            causal_variable="agents.income",
            engine_variable="exogenous_inflows.0",
            value=2.0,
            world_model_record_ref=ref,
            query_target=probe.query_target,
        ),
        _atom(
            intervention_id="demand_inflow",
            causal_variable="government.balance",
            engine_variable="exogenous_inflows.1",
            value=3.0,
            world_model_record_ref=ref,
            query_target=probe.query_target,
        ),
    )
    return JointSimulationRequest(
        world_model_record_ref=ref,
        world_model_record=record,
        intervention_atoms=atoms,
        selected_outcomes=("stock0", "stock1"),
        baseline_state={"stock0": 10.0, "stock1": 0.0},
        horizon=HorizonSpec(start=0, end=3, step=1),
        engine_plan=(
            EnginePlan(
                engine_kind="system_dynamics",
                objective_ref="objective://stock-flow",
                variable_map={
                    "agents.income": "exogenous_inflows.0",
                    "government.balance": "exogenous_inflows.1",
                    "stock0": "stock:0",
                    "stock1": "stock:1",
                },
                eligibility_conditions=("multi_period", "dynamic_scm"),
                system_dynamics_state={
                    "initial_stocks": [10.0, 0.0],
                    "flow_matrix": [[0.0, 0.1], [0.0, 0.0]],
                    "exogenous_inflows": [0.0, 0.0],
                },
                system_dynamics_params={"dt": 1.0},
            ),
        ),
        world_credal_state_before={"stock0": {"low": 8.0, "high": 12.0}},
    )


def _coupled_request(*, probe: _JointHorizonProbeInput | None = None) -> JointSimulationRequest:
    return _request(probe=probe, policy_domain="unemployment_claims_benefit").model_copy(
        update={
            "coupling_graph": _coupling_graph("shared_resource"),
            "selected_outcomes": ("final_queue_length",),
            "baseline_state": {"final_queue_length": 0.0},
            "horizon": HorizonSpec(start=0, end=3, step=1),
            "engine_plan": (
                EnginePlan(
                    engine_kind="coupled_des_abm",
                    objective_ref="objective://claims-queue",
                    eligibility_conditions=(
                        "unemployment_claims",
                        "benefit_queue",
                        "service_queue",
                    ),
                    variable_map={
                        "agents.income": "benefit_amount",
                        "government.balance": "service_rate",
                    },
                    coupled_state={
                        "initial_income": [1000.0, 600.0, 400.0],
                        "initial_savings": [0.0, 0.0, 0.0],
                        "is_employed": [0.0, 0.0, 0.0],
                    },
                    coupled_params={
                        "benefit_amount": 0.0,
                        "service_rate": 0.5,
                        "initial_queue_length": 0.0,
                        "seed": 7,
                    },
                ),
            ),
        }
    )


def _queue_tag_counterexample_request(
    *, probe: _JointHorizonProbeInput | None = None
) -> JointSimulationRequest:
    """Create a scalar queue result that must not claim dynamic trajectory output."""

    return _request(probe=probe, policy_domain="unemployment_claims_benefit").model_copy(
        update={
            "selected_outcomes": ("final_queue_length",),
            "baseline_state": {"final_queue_length": 0.0},
            "horizon": HorizonSpec(start=0, end=3, step=1),
            "engine_plan": (
                EnginePlan(
                    engine_kind="method_registry_estimator",
                    objective_ref="objective://queue-tag-counterexample",
                    method_fqn="simulation.discrete_event.queue@1.0.0",
                    declared_equilibrium_semantics="dynamic_SCM",
                    eligibility_conditions=("multi_period", "agent_based_model"),
                    variable_map={
                        "agents.income": "arrival_rate",
                        "government.balance": "service_rate",
                    },
                    coupled_state={
                        "queue_length": 0.0,
                        "arrival_rate": 2.0,
                        "service_rate": 1.0,
                    },
                    system_dynamics_params={
                        "service_rate": 1.0,
                        "arrival_rate": 2.0,
                        "n_steps": 3,
                    },
                ),
            ),
        }
    )


def _coupling_graph(kind: str) -> Any:
    if kind == "shared_resource":
        edges = (
            CouplingEdge(
                boundary_ref="boundary://eligibility-delivery",
                source_module_ref="module://eligibility",
                target_module_ref="module://delivery",
                relation="shared_resource:budget_capacity",
                interaction_strength="medium",
                feedback_intensity="none",
                evidence_ref="evidence://shared-resource",
            ),
        )
    elif kind == "feedback":
        edges = (
            CouplingEdge(
                boundary_ref="boundary://eligibility-delivery",
                source_module_ref="module://eligibility",
                target_module_ref="module://delivery",
                relation="claim_volume",
                interaction_strength="medium",
                feedback_intensity="medium",
                evidence_ref="evidence://feedback-forward",
            ),
            CouplingEdge(
                boundary_ref="boundary://delivery-eligibility",
                source_module_ref="module://delivery",
                target_module_ref="module://eligibility",
                relation="queue_delay_response",
                interaction_strength="medium",
                feedback_intensity="medium",
                evidence_ref="evidence://feedback-return",
            ),
        )
    else:
        raise RuntimeError(f"unknown coupling graph fixture {kind}")
    return build_coupling_graph(
        design_ref=f"design://joint-simulation/{kind}",
        module_refs=("module://eligibility", "module://delivery"),
        module_discovery_ref="discovery://fixture",
        interaction_edges=edges,
        evidence_state="observed",
        rule_version_ref="policyos.layer2.s5.coupling_composition.test",
    )


def main(argv: list[str] | None = None) -> int:
    started_at = time.perf_counter()
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--rederive-audit", action="store_true")
    parser.add_argument("--corrupt-field-drift-check", action="store_true")
    parser.add_argument("--source-flip-mutations", action="store_true")
    args = parse_args_for_timing(
        parser,
        argv,
        mode_options=(
            "--check",
            "--corrupt-field-drift-check",
            "--rederive-audit",
            "--source-flip-mutations",
            "--write",
        ),
    )
    repo_root = args.repo_root.resolve()
    if args.source_flip_mutations:
        results = run_source_flip_mutations(repo_root)
        report = {"results": list(results)}
        report["validator_wall_time_seconds"] = round(
            time.perf_counter() - started_at,
            6,
        )
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0 if all(row.get("result") == "RED" for row in results) else 1
    if args.rederive_audit:
        report = rederive_audit(repo_root)
        report["validator_wall_time_seconds"] = round(
            time.perf_counter() - started_at,
            6,
        )
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0 if report["status"] == "pass" else 1
    if args.write:
        write_report = write(repo_root)
        if write_report["status"] != "pass":
            write_report["validator_wall_time_seconds"] = round(
                time.perf_counter() - started_at,
                6,
            )
            print(json.dumps(write_report, indent=2, sort_keys=True))
            return 1
    if args.corrupt_field_drift_check:
        report = corrupt_field_drift_check(repo_root)
        report["validator_wall_time_seconds"] = round(time.perf_counter() - started_at, 6)
        print(json.dumps(report, indent=2, sort_keys=True))
        return 1 if report["status"] == "fail" else 0
    if args.check or not args.write:
        report = check(repo_root)
        report["validator_wall_time_seconds"] = round(time.perf_counter() - started_at, 6)
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0 if report["status"] == "pass" else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(
        run_timed_entrypoint(
            main,
            script_path=__file__,
            argv=sys.argv[1:],
            started_perf_counter=_TIMING_STARTED_AT,
        )
    )
