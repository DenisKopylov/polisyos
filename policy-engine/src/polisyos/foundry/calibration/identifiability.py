"""Identifiability diagnostics via Hessian eigenstructure."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from enum import Enum
from hashlib import sha256
from math import fsum, isfinite
from numbers import Real
from typing import TYPE_CHECKING, Any, ClassVar, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from polisyos.core.artifacts import (
    artifact_manifest_profile_sha256,
    ensure_ir_artifact_store,
    read_core_manifest_profile,
    resolve_manifest_by_profile,
    validate_core_model_json_artifact,
)
from polisyos.core.artifacts.manifest import (
    ArtifactRef,
    InputRef,
    SchemaInfo,
    input_ref_from_artifact_ref,
)
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts.foundry import (
    ExecPlan,
    ExecuteRequest,
    FeedbackConfigRef,
    FoundryExecConfig,
    FoundryInputBindings,
    FoundryInputBindingsRef,
    IdentifiabilityDiagnosticRef,
    Metrics,
    ParameterOverrideBundle,
    ParameterOverrideBundleRef,
    ProgramGraph,
    SimulationResult,
    SimulationResultRef,
    StateSnapshot,
)
from polisyos.foundry.calibration.execution_basis import canonical_input_sha256
from polisyos.foundry.methods.catalog.simulation.dynamics import (
    build_abm_result_from_simulation,
)
from polisyos.ir import CanonSpec as IRCanonSpec
from polisyos.ir import InputRef as IRInputRef
from polisyos.ir.analytics.phase4_dynamics import persist_abm_result

if TYPE_CHECKING:
    from polisyos.foundry.calibration.hessian import HessianResult
    from polisyos.foundry.execute import ExecutionSourceAdmission
    from polisyos.ir.registry.refs import ABMResultRef
else:  # pragma: no cover - import guard for environments without JAX
    HessianResult = Any

SummaryEvaluator = Callable[[Mapping[str, float], int | None], Mapping[str, float]]


class IdentifiabilityStatus(str, Enum):
    """Per-parameter identifiability classification."""

    IDENTIFIED = "identified"
    SLOPPY = "sloppy"
    NON_IDENTIFIED = "non_identified"


class ParamIdentifiability(BaseModel):
    """Identifiability diagnostic for a single parameter."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    status: IdentifiabilityStatus
    eigenvalue: float
    std: float


class IdentifiabilityReport(BaseModel):
    """Aggregate identifiability diagnostics for all calibrated parameters."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    params: list[ParamIdentifiability] = Field(default_factory=list)
    n_identified: int = 0
    n_sloppy: int = 0
    n_non_identified: int = 0
    effective_dimension: int = 0


def diagnose_identifiability(
    hessian_result: HessianResult,
    *,
    identified_threshold: float = 1e-3,
    sloppy_threshold: float = 1e-8,
) -> IdentifiabilityReport:
    """Check parameter identifiability via Hessian eigenstructure.

    Per-parameter classification based on the diagonal of H (which reflects
    the curvature of the loss w.r.t. each parameter):
      - identified:     eigenvalue contribution > *identified_threshold*
      - sloppy:         eigenvalue contribution in (*sloppy_threshold*, *identified_threshold*]
      - non_identified: eigenvalue contribution <= *sloppy_threshold*
    """
    n = len(hessian_result.param_names)
    hessian_diag = np.diag(hessian_result.hessian)

    params: list[ParamIdentifiability] = []
    n_identified = 0
    n_sloppy = 0
    n_non_identified = 0

    for i in range(n):
        ev = float(hessian_diag[i])
        std_i = float(hessian_result.std[i])

        if ev > identified_threshold:
            status = IdentifiabilityStatus.IDENTIFIED
            n_identified += 1
        elif ev > sloppy_threshold:
            status = IdentifiabilityStatus.SLOPPY
            n_sloppy += 1
        else:
            status = IdentifiabilityStatus.NON_IDENTIFIED
            n_non_identified += 1

        params.append(
            ParamIdentifiability(
                name=hessian_result.param_names[i],
                status=status,
                eigenvalue=ev,
                std=std_i,
            )
        )

    effective_dimension = int(np.sum(hessian_result.eigenvalues > sloppy_threshold))

    return IdentifiabilityReport(
        params=params,
        n_identified=n_identified,
        n_sloppy=n_sloppy,
        n_non_identified=n_non_identified,
        effective_dimension=effective_dimension,
    )


class IdentifiabilityMomentClass(str, Enum):
    """Summary-statistic family used by an aggregate identifiability diagnostic."""

    MEAN_VARIANCE = "mean_variance"
    QUANTILES = "quantiles"
    COMBINED = "combined"


class IdentifiabilityDiagnosticStatus(str, Enum):
    """Run-level aggregate-moment identifiability classification."""

    IDENTIFIED = "identified"
    SLOPPY = "sloppy"
    NON_IDENTIFIED = "non_identified"
    INCONCLUSIVE = "inconclusive"
    NUMERIC_FAILURE = "numeric_failure"


class IdentifiabilityDiagnosticConfig(BaseModel):
    """Controls local aggregate-moment identifiability diagnostics."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    quantiles: tuple[float, ...] = (0.10, 0.25, 0.50, 0.75, 0.90)
    simulation_reps: int = Field(default=32, ge=1)
    bootstrap_reps: int = Field(default=128, ge=0)
    profile_grid_size: int = Field(default=21, ge=0)
    alpha: float = Field(default=0.05, gt=0.0, lt=1.0)
    ridge: float = Field(default=1e-8, gt=0.0)
    finite_diff_rel_step: float = Field(default=1e-4, gt=0.0)
    use_common_random_numbers: bool = True
    rank_tol: float = Field(default=1e-8, ge=0.0)
    sloppy_eigen_tol: float = Field(default=1e-3, ge=0.0)
    condition_warn_threshold: float = Field(default=1e6, gt=0.0)
    condition_block_threshold: float = Field(default=1e10, gt=0.0)
    bootstrap_rank_stability_warn: float = Field(default=0.75, ge=0.0, le=1.0)
    persist_profiles: bool = True
    persist_sensitivity_matrix: bool = True
    allow_underidentified: bool = False
    profile_rel_radius: float = Field(default=0.25, gt=0.0)
    profile_optimize_nuisance: bool = True
    profile_nuisance_grid_size: int = Field(default=3, ge=1)
    profile_nuisance_refinements: int = Field(default=1, ge=0)
    seed: int | None = None

    @field_validator("quantiles")
    @classmethod
    def _validate_quantiles(cls, value: tuple[float, ...]) -> tuple[float, ...]:
        quantiles = tuple(float(item) for item in value)
        if any(not 0.0 < item < 1.0 for item in quantiles):
            raise ValueError("quantiles must be strictly inside (0, 1)")
        if tuple(sorted(quantiles)) != quantiles or len(set(quantiles)) != len(quantiles):
            raise ValueError("quantiles must be unique and sorted ascending")
        return quantiles


_DEFAULT_IDENTIFIABILITY_DIAGNOSTIC_CONFIG = IdentifiabilityDiagnosticConfig()
_DEFAULT_IDENTIFIABILITY_QUANTILES = _DEFAULT_IDENTIFIABILITY_DIAGNOSTIC_CONFIG.quantiles


class IdentifiabilityDiagnosticResult(BaseModel):
    """Persistable aggregate-moment identifiability sidecar payload."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ARTIFACT_KIND: ClassVar[Literal["foundry.identifiability_diagnostic"]] = (
        "foundry.identifiability_diagnostic"
    )
    ARTIFACT_MEDIA_TYPE: ClassVar[Literal["application/json"]] = "application/json"
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = "polisyos.core.IdentifiabilityDiagnosticResult"
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.0"

    schema_version: str = "1.0"
    status: IdentifiabilityDiagnosticStatus
    moment_classes: tuple[IdentifiabilityMomentClass, ...]
    parameter_names: tuple[str, ...]
    effective_dimension: int | None = Field(default=None, ge=0)
    jacobian_rank: int | None = Field(default=None, ge=0)
    fisher_eigenvalues: tuple[float, ...] = ()
    condition_number: float | None = Field(default=None, ge=0.0)
    min_eigenvalue: float | None = Field(default=None, ge=0.0)
    sloppy_directions: tuple[dict[str, Any], ...] = ()
    profile_intervals: dict[str, tuple[float, float] | None] = Field(default_factory=dict)
    profile_hit_boundary: dict[str, bool] = Field(default_factory=dict)
    bootstrap_rank_stability: float | None = None
    bootstrap_min_eigen_ci: tuple[float, float] | None = None
    observed_moments: dict[str, float] = Field(default_factory=dict)
    fitted_moments: dict[str, float] = Field(default_factory=dict)
    alias_groups: tuple[tuple[str, ...], ...] = ()
    warnings: tuple[str, ...] = ()
    blocking_reasons: tuple[str, ...] = ()
    metadata: dict[str, Any] = Field(default_factory=dict)
    sensitivity_matrix_ref: ArtifactRef | None = None
    profile_trace_ref: ArtifactRef | None = None
    diagnostic_ref: IdentifiabilityDiagnosticRef | None = Field(default=None, exclude=True)


def identifiability_diagnostic(
    store: FileSystemCAS,
    *,
    simulation_result_ref: SimulationResultRef,
    observed_moment_bundle: Mapping[str, float] | ArtifactRef,
    parameter_center: Mapping[str, Any] | ArtifactRef | None = None,
    config: IdentifiabilityDiagnosticConfig = _DEFAULT_IDENTIFIABILITY_DIAGNOSTIC_CONFIG,
    summary_evaluator: SummaryEvaluator | None = None,
    moment_names: Sequence[str] | None = None,
    parameter_bounds: Mapping[str, tuple[float, float]] | None = None,
    response_slots: Mapping[str, str] | None = None,
) -> IdentifiabilityDiagnosticResult:
    """Compute and persist aggregate-moment identifiability diagnostics.

    `summary_evaluator` maps a parameter vector plus optional seed to simulated
    summary statistics. If it is omitted, the function attempts a conservative
    execute-backed replay using `node_id.parameter` keys from `parameter_center`.
    `response_slots` instead requests declared global scalar state slots from
    real persisted replays; its Jacobian-only basis is local and non-gating.
    This profile requires inline moments/center and zero bootstrap/profile reps.
    """
    sim_ref = SimulationResultRef.model_validate(simulation_result_ref.model_dump(mode="python"))
    selected_sim_ref = _selected_simulation_result_ref(store, sim_ref)
    simulation_result = _load_model(store, selected_sim_ref, SimulationResult)
    sim_ref = selected_sim_ref
    observed_ref = (
        observed_moment_bundle if isinstance(observed_moment_bundle, ArtifactRef) else None
    )
    parameter_ref = parameter_center if isinstance(parameter_center, ArtifactRef) else None

    observed = _resolve_float_mapping(store, observed_moment_bundle, label="observed_moment_bundle")
    center = _resolve_parameter_center(store, sim_ref, parameter_center)
    if not center:
        raise ValueError("parameter_center is required for local identifiability diagnostics")

    names = tuple(str(name) for name in (moment_names or observed.keys()))
    missing = [name for name in names if name not in observed]
    if missing:
        raise ValueError(f"observed_moment_bundle is missing requested moments: {missing}")
    observed = {name: float(observed[name]) for name in names}
    parameter_names = tuple(center.keys())
    moment_classes = _infer_moment_classes(names)

    if len(names) < len(parameter_names) and not config.allow_underidentified:
        result = IdentifiabilityDiagnosticResult(
            status=IdentifiabilityDiagnosticStatus.NON_IDENTIFIED,
            moment_classes=moment_classes,
            parameter_names=parameter_names,
            effective_dimension=len(names),
            jacobian_rank=len(names),
            observed_moments=observed,
            blocking_reasons=(
                f"underidentified_summary_vector:{len(names)}<parameters:{len(parameter_names)}",
            ),
            metadata=_base_metadata(config, names),
        )
        return _persist_diagnostic_result(
            store,
            result,
            simulation_result_ref=sim_ref,
            observed_ref=observed_ref,
            parameter_ref=parameter_ref,
        )

    response_evaluator = None
    if response_slots is not None:
        if observed_ref is not None or parameter_ref is not None or parameter_center is None:
            raise ValueError(
                "state response profile requires explicit inline moments and parameter center"
            )
        if summary_evaluator is not None:
            raise ValueError("response_slots requires actual execute, not a callback")
        if config.bootstrap_reps or config.profile_grid_size:
            raise ValueError("state response basis supports local Jacobian only")
        response_evaluator = _ExecuteResponseEvaluator(
            store, sim_ref, response_slots, center, names, config
        )
        summary_evaluator = response_evaluator

    if summary_evaluator is None:
        try:
            summary_evaluator = _build_execute_summary_evaluator(
                store,
                simulation_result_ref=sim_ref,
                simulation_result=simulation_result,
            )
        except Exception as exc:
            result = IdentifiabilityDiagnosticResult(
                status=IdentifiabilityDiagnosticStatus.INCONCLUSIVE,
                moment_classes=moment_classes,
                parameter_names=parameter_names,
                observed_moments=observed,
                warnings=(f"summary_evaluator_unavailable:{type(exc).__name__}:{exc}",),
                blocking_reasons=("summary_evaluator_required_for_local_jacobian",),
                metadata=_base_metadata(config, names),
            )
            return _persist_diagnostic_result(
                store,
                result,
                simulation_result_ref=sim_ref,
                observed_ref=observed_ref,
                parameter_ref=parameter_ref,
            )

    try:
        result = _compute_identifiability_diagnostic(
            store,
            summary_evaluator=summary_evaluator,
            observed=observed,
            center=center,
            config=config,
            moment_classes=moment_classes,
            parameter_bounds=parameter_bounds or {},
            response_evaluator=response_evaluator,
        )
    except Exception as exc:
        result = IdentifiabilityDiagnosticResult(
            status=IdentifiabilityDiagnosticStatus.NUMERIC_FAILURE,
            moment_classes=moment_classes,
            parameter_names=parameter_names,
            observed_moments=observed,
            warnings=(f"diagnostic_numeric_failure:{type(exc).__name__}:{exc}",),
            blocking_reasons=("diagnostic_numeric_failure",),
            metadata=_base_metadata(config, names),
        )

    return _persist_diagnostic_result(
        store,
        result,
        simulation_result_ref=sim_ref,
        observed_ref=observed_ref,
        parameter_ref=parameter_ref,
    )


def aggregate_moment_summary(
    values: Sequence[float],
    *,
    quantiles: Sequence[float] = _DEFAULT_IDENTIFIABILITY_QUANTILES,
    prefix: str = "",
) -> dict[str, float]:
    """Build the default mean/variance/quantile summary vector from raw outcomes."""

    array = np.asarray(values, dtype=float).reshape(-1)
    array = array[np.isfinite(array)]
    if array.size == 0:
        raise ValueError("aggregate_moment_summary requires at least one finite value")
    name_prefix = f"{prefix}_" if prefix else ""
    summary = {
        f"{name_prefix}mean": float(np.mean(array)),
        f"{name_prefix}variance": float(np.var(array)),
    }
    for quantile in quantiles:
        q = float(quantile)
        if not 0.0 < q < 1.0:
            raise ValueError("quantiles must be strictly inside (0, 1)")
        label = f"q{int(round(q * 100)):02d}"
        summary[f"{name_prefix}{label}"] = float(np.quantile(array, q))
    return summary


def load_identifiability_diagnostic_result(
    store: FileSystemCAS,
    ref: IdentifiabilityDiagnosticRef,
) -> IdentifiabilityDiagnosticResult:
    """Load a persisted aggregate-moment identifiability sidecar from CAS."""
    manifest, _declaration = read_core_manifest_profile(store, ref)
    selected_ref = IdentifiabilityDiagnosticRef(
        artifact_id=ref.artifact_id,
        manifest_profile_sha256=artifact_manifest_profile_sha256(manifest),
    )
    result = validate_core_model_json_artifact(
        IdentifiabilityDiagnosticResult,
        store,
        selected_ref,
    )
    return result.model_copy(update={"diagnostic_ref": selected_ref})


def _selected_simulation_result_ref(
    store: FileSystemCAS,
    ref: SimulationResultRef,
) -> SimulationResultRef:
    """Resolve a typed simulation reference to its exact selected CAS manifest."""
    manifest, _declaration = read_core_manifest_profile(store, ref)
    if manifest.kind != "foundry.simulation_result" or manifest.media_type != "application/json":
        raise ValueError("simulation result reference does not resolve to a Core simulation result")
    return SimulationResultRef(
        artifact_id=ref.artifact_id,
        manifest_profile_sha256=artifact_manifest_profile_sha256(manifest),
    )


def _require_diagnostic_simulation_lineage(
    store: FileSystemCAS,
    *,
    diagnostic_ref: IdentifiabilityDiagnosticRef,
    simulation_result_ref: SimulationResultRef,
) -> IdentifiabilityDiagnosticResult:
    """Resolve a sidecar and require its persisted input to be this exact simulation view."""
    diagnostic = load_identifiability_diagnostic_result(store, diagnostic_ref)
    selected_diagnostic_ref = diagnostic.diagnostic_ref
    if selected_diagnostic_ref is None:
        raise ValueError("persisted identifiability diagnostic has no selected CAS profile")
    manifest, _declaration = read_core_manifest_profile(store, selected_diagnostic_ref)
    matching_inputs = [item for item in manifest.inputs if item.role == "simulation_result"]
    if len(matching_inputs) != 1:
        raise ValueError("identifiability diagnostic must bind exactly one simulation result")
    source = matching_inputs[0]
    if (
        source.artifact_id != simulation_result_ref.artifact_id
        or source.manifest_profile_sha256 != simulation_result_ref.manifest_profile_sha256
    ):
        raise ValueError("identifiability diagnostic is not bound to this selected simulation")
    return diagnostic


def attach_identifiability_diagnostic_ref(
    store: FileSystemCAS,
    *,
    simulation_result_ref: SimulationResultRef,
    diagnostic_ref: IdentifiabilityDiagnosticRef,
) -> SimulationResultRef:
    """Persist a new `SimulationResult` artifact that points at a diagnostic sidecar."""

    sim_ref = _selected_simulation_result_ref(store, simulation_result_ref)
    simulation_result = _load_model(store, sim_ref, SimulationResult)
    diagnostic = _require_diagnostic_simulation_lineage(
        store,
        diagnostic_ref=diagnostic_ref,
        simulation_result_ref=sim_ref,
    )
    selected_diagnostic_ref = diagnostic.diagnostic_ref
    if selected_diagnostic_ref is None:
        raise ValueError("identifiability diagnostic has no selected CAS profile")
    updated = simulation_result.model_copy(
        update={"identifiability_diagnostic_ref": selected_diagnostic_ref}
    )
    update_inputs = [
        input_ref_from_artifact_ref(sim_ref, role="artifact.simulation_result_ref"),
        input_ref_from_artifact_ref(
            selected_diagnostic_ref,
            role="artifact.identifiability_diagnostic_ref",
        ),
    ]
    if updated.execution_input_basis_ref is not None:
        update_inputs.append(
            InputRef(
                artifact_id=updated.execution_input_basis_ref.artifact_id,
                role="execution_input_basis",
                manifest_profile_sha256=updated.execution_input_basis_ref.manifest_profile_sha256,
            )
        )
    if updated.feedback_result_ref is not None:
        update_inputs.append(
            InputRef(
                artifact_id=updated.feedback_result_ref.artifact_id,
                role="artifact.feedback_result_ref",
                manifest_profile_sha256=updated.feedback_result_ref.manifest_profile_sha256,
            )
        )
    ref = store.put_json(
        updated.to_artifact_payload(),
        PutOptions(
            kind="foundry.simulation_result",
            media_type="application/json",
            schema=SchemaInfo(
                name=SimulationResult.ARTIFACT_SCHEMA_NAME,
                version=updated.schema_version,
            ),
            inputs=update_inputs,
        ),
        canon_spec=CanonSpec(forbid_floats=False, forbid_nan_inf=False),
        return_selected_profile=True,
    )
    return SimulationResultRef.model_validate(ref.model_dump(mode="python"))


def attach_abm_identifiability_certificate_ref(
    store: FileSystemCAS,
    *,
    simulation_result_ref: SimulationResultRef,
    diagnostic_ref: IdentifiabilityDiagnosticRef,
) -> ABMResultRef:
    """Persist an exact Phase-4 ``ABMResult`` with identifiability certificate populated."""

    sim_ref = _selected_simulation_result_ref(store, simulation_result_ref)
    simulation_result = _load_model(store, sim_ref, SimulationResult)
    diagnostic = _require_diagnostic_simulation_lineage(
        store,
        diagnostic_ref=diagnostic_ref,
        simulation_result_ref=sim_ref,
    )
    selected_diagnostic_ref = diagnostic.diagnostic_ref
    if selected_diagnostic_ref is None:
        raise ValueError("identifiability diagnostic has no selected CAS profile")
    abm_result = build_abm_result_from_simulation(simulation_result)
    result_payload = abm_result.model_dump(mode="python")
    result_payload["identifiability_diagnostic_ref"] = selected_diagnostic_ref.model_dump(
        mode="python"
    )
    result_payload["identifiability_certificate"] = {
        "status": "diagnostic_attached",
        "diagnostic_ref": selected_diagnostic_ref.model_dump(mode="python"),
        "identified": None,
        "summary": (
            f"candidate aggregate-moment diagnostic status: {diagnostic.status.value}; "
            "verifier provenance not admitted"
        ),
        "metadata": {
            "evidence_grade": "candidate",
            "limitation_codes": ["diagnostic_verifier_provenance_not_admitted"],
            "reported_diagnostic_status": diagnostic.status.value,
        },
    }
    abm_result = type(abm_result).model_validate(result_payload)
    return persist_abm_result(
        ensure_ir_artifact_store(store),
        abm_result,
        schema_name="polisyos.ir.ABMResult",
        inputs=[
            IRInputRef.model_validate(
                input_ref_from_artifact_ref(
                    sim_ref,
                    role="artifact.simulation_result_ref",
                ).model_dump(mode="python")
            ),
            IRInputRef.model_validate(
                input_ref_from_artifact_ref(
                    selected_diagnostic_ref,
                    role="artifact.identifiability_diagnostic_ref",
                ).model_dump(mode="python")
            ),
        ],
        canon_spec=IRCanonSpec(forbid_floats=False, forbid_nan_inf=False),
    )


def _compute_identifiability_diagnostic(
    store: FileSystemCAS,
    *,
    summary_evaluator: SummaryEvaluator,
    observed: Mapping[str, float],
    center: Mapping[str, float],
    config: IdentifiabilityDiagnosticConfig,
    moment_classes: tuple[IdentifiabilityMomentClass, ...],
    parameter_bounds: Mapping[str, tuple[float, float]],
    response_evaluator: _ExecuteResponseEvaluator | None = None,
) -> IdentifiabilityDiagnosticResult:
    moment_names = tuple(observed.keys())
    parameter_names = tuple(center.keys())
    center_theta = {name: float(value) for name, value in center.items()}
    seeds = _replicate_seeds(config)
    observed_vec = np.asarray([observed[name] for name in moment_names], dtype=float)

    center_samples = _evaluate_samples(
        summary_evaluator,
        center_theta,
        seeds,
        moment_names=moment_names,
    )
    fitted_vec = np.mean(center_samples, axis=0)
    fitted_moments = _vector_to_mapping(moment_names, fitted_vec)
    weighting_matrix, weighting_warnings = _weighting_matrix(center_samples, config.ridge)

    jacobian, plus_samples, minus_samples, steps = _finite_difference_jacobian(
        summary_evaluator,
        center_theta,
        seeds,
        moment_names=moment_names,
        config=config,
    )
    fisher = np.asarray(jacobian.T @ weighting_matrix @ jacobian, dtype=float)
    fisher = 0.5 * (fisher + fisher.T)
    eigenvalues, eigenvectors = np.linalg.eigh(fisher)
    eigenvalues = np.maximum(np.asarray(eigenvalues, dtype=float), 0.0)
    jacobian_rank = int(np.sum(eigenvalues > config.rank_tol))
    min_eigenvalue = float(eigenvalues[0]) if eigenvalues.size else 0.0
    max_eigenvalue = float(eigenvalues[-1]) if eigenvalues.size else 0.0
    condition_number = (
        float("inf")
        if min_eigenvalue <= 0.0
        else float(max_eigenvalue / max(min_eigenvalue, np.finfo(float).tiny))
    )

    warnings = list(weighting_warnings)
    if np.allclose(np.ptp(center_samples, axis=0), 0.0):
        warnings.append("zero_replicate_summary_variation")

    bootstrap_rank_stability, bootstrap_ci, bootstrap_warnings = _bootstrap_fisher_stability(
        center_samples=center_samples,
        plus_samples=plus_samples,
        minus_samples=minus_samples,
        steps=steps,
        config=config,
    )
    warnings.extend(bootstrap_warnings)

    profile_intervals: dict[str, tuple[float, float] | None] = {}
    profile_hit_boundary: dict[str, bool] = {}
    profile_trace: dict[str, Any] | None = None
    if config.profile_grid_size >= 2 and config.persist_profiles:
        profile_trace, profile_intervals, profile_hit_boundary = _profile_traces(
            summary_evaluator,
            center_theta,
            observed_vec,
            weighting_matrix,
            seeds,
            moment_names=moment_names,
            config=config,
            parameter_bounds=parameter_bounds,
        )
        for name, hit_boundary in profile_hit_boundary.items():
            if hit_boundary:
                warnings.append(f"profile_hit_boundary:{name}")

    blocking_reasons: list[str] = []
    if jacobian_rank < len(parameter_names):
        blocking_reasons.append(f"rank_deficient:{jacobian_rank}<parameters:{len(parameter_names)}")
    if np.allclose(jacobian, 0.0):
        blocking_reasons.append("zero_summary_sensitivity")
    if condition_number >= config.condition_block_threshold:
        blocking_reasons.append("condition_number_exceeds_block_threshold")
    if (
        bootstrap_ci is not None
        and bootstrap_ci[1] <= config.sloppy_eigen_tol
        and config.bootstrap_reps > 0
    ):
        blocking_reasons.append("bootstrap_min_eigen_ci_below_sloppy_threshold")

    if not np.all(np.isfinite(fisher)):
        status = IdentifiabilityDiagnosticStatus.NUMERIC_FAILURE
        blocking_reasons.append("non_finite_fisher_information")
    elif "bootstrap_success_rate_below_25_percent" in warnings:
        status = IdentifiabilityDiagnosticStatus.INCONCLUSIVE
    elif blocking_reasons:
        status = IdentifiabilityDiagnosticStatus.NON_IDENTIFIED
    elif (
        min_eigenvalue <= config.sloppy_eigen_tol
        or condition_number >= config.condition_warn_threshold
        or (
            bootstrap_rank_stability is not None
            and bootstrap_rank_stability < config.bootstrap_rank_stability_warn
        )
        or any(profile_hit_boundary.values())
    ):
        status = IdentifiabilityDiagnosticStatus.SLOPPY
    else:
        status = IdentifiabilityDiagnosticStatus.IDENTIFIED

    sloppy_directions = _sloppy_directions(
        eigenvalues,
        eigenvectors,
        parameter_names,
        threshold=config.sloppy_eigen_tol,
    )
    alias_groups = tuple(
        tuple(direction["parameters"])
        for direction in sloppy_directions
        if len(direction.get("parameters", ())) >= 2
    )

    sensitivity_ref = None
    if config.persist_sensitivity_matrix:
        sensitivity_ref = _persist_sensitivity_matrix(
            store,
            moment_names=moment_names,
            parameter_names=parameter_names,
            jacobian=jacobian,
            fisher=fisher,
            weighting_matrix=weighting_matrix,
            steps=steps,
            response_basis=(None if response_evaluator is None else response_evaluator.basis()),
        )

    profile_ref = None
    if profile_trace is not None:
        profile_ref = _persist_profile_trace(store, profile_trace)

    return IdentifiabilityDiagnosticResult(
        status=status,
        moment_classes=moment_classes,
        parameter_names=parameter_names,
        effective_dimension=jacobian_rank,
        jacobian_rank=jacobian_rank,
        fisher_eigenvalues=tuple(float(value) for value in eigenvalues.tolist()),
        condition_number=float(condition_number),
        min_eigenvalue=min_eigenvalue,
        sloppy_directions=sloppy_directions,
        profile_intervals=profile_intervals,
        profile_hit_boundary=profile_hit_boundary,
        bootstrap_rank_stability=bootstrap_rank_stability,
        bootstrap_min_eigen_ci=bootstrap_ci,
        observed_moments=dict(observed),
        fitted_moments=fitted_moments,
        alias_groups=alias_groups,
        warnings=tuple(dict.fromkeys(warnings)),
        blocking_reasons=tuple(dict.fromkeys(blocking_reasons)),
        metadata=_base_metadata(config, moment_names),
        sensitivity_matrix_ref=sensitivity_ref,
        profile_trace_ref=profile_ref,
    )


def _finite_difference_jacobian(
    summary_evaluator: SummaryEvaluator,
    center: Mapping[str, float],
    seeds: tuple[int, ...],
    *,
    moment_names: tuple[str, ...],
    config: IdentifiabilityDiagnosticConfig,
) -> tuple[np.ndarray, dict[str, np.ndarray], dict[str, np.ndarray], dict[str, float]]:
    parameter_names = tuple(center.keys())
    jacobian = np.zeros((len(moment_names), len(parameter_names)), dtype=float)
    plus_samples: dict[str, np.ndarray] = {}
    minus_samples: dict[str, np.ndarray] = {}
    steps: dict[str, float] = {}
    base_seed = 0 if config.seed is None else int(config.seed)

    for index, name in enumerate(parameter_names):
        step = config.finite_diff_rel_step * max(abs(float(center[name])), 1.0)
        steps[name] = float(step)
        plus_theta = dict(center)
        minus_theta = dict(center)
        plus_theta[name] = float(center[name]) + step
        minus_theta[name] = float(center[name]) - step
        plus_seeds = seeds
        minus_seeds = seeds
        if not config.use_common_random_numbers:
            minus_seeds = tuple(
                base_seed + 100_000 * (index + 1) + offset for offset in range(len(seeds))
            )
        plus = _evaluate_samples(
            summary_evaluator,
            plus_theta,
            plus_seeds,
            moment_names=moment_names,
        )
        minus = _evaluate_samples(
            summary_evaluator,
            minus_theta,
            minus_seeds,
            moment_names=moment_names,
        )
        plus_samples[name] = plus
        minus_samples[name] = minus
        jacobian[:, index] = (np.mean(plus, axis=0) - np.mean(minus, axis=0)) / (2.0 * step)

    return jacobian, plus_samples, minus_samples, steps


def _bootstrap_fisher_stability(
    *,
    center_samples: np.ndarray,
    plus_samples: Mapping[str, np.ndarray],
    minus_samples: Mapping[str, np.ndarray],
    steps: Mapping[str, float],
    config: IdentifiabilityDiagnosticConfig,
) -> tuple[float | None, tuple[float, float] | None, tuple[str, ...]]:
    if config.bootstrap_reps <= 0:
        return None, None, ()
    n_reps = int(center_samples.shape[0])
    if n_reps < 2:
        return None, None, ("bootstrap_requires_at_least_two_simulation_reps",)

    parameter_names = tuple(steps.keys())
    rng = np.random.default_rng(config.seed)
    ranks: list[int] = []
    min_eigenvalues: list[float] = []
    warnings: list[str] = []

    for _ in range(config.bootstrap_reps):
        sample_idx = rng.integers(0, n_reps, size=n_reps)
        try:
            weighting_matrix, _ = _weighting_matrix(center_samples[sample_idx], config.ridge)
            jacobian = np.zeros((center_samples.shape[1], len(parameter_names)), dtype=float)
            for col, name in enumerate(parameter_names):
                plus = plus_samples[name][sample_idx]
                minus = minus_samples[name][sample_idx]
                jacobian[:, col] = (np.mean(plus, axis=0) - np.mean(minus, axis=0)) / (
                    2.0 * float(steps[name])
                )
            fisher = np.asarray(jacobian.T @ weighting_matrix @ jacobian, dtype=float)
            fisher = 0.5 * (fisher + fisher.T)
            eigenvalues = np.maximum(np.linalg.eigvalsh(fisher), 0.0)
            ranks.append(int(np.sum(eigenvalues > config.rank_tol)))
            min_eigenvalues.append(float(eigenvalues[0]) if eigenvalues.size else 0.0)
        except Exception:
            continue

    success_rate = len(min_eigenvalues) / max(config.bootstrap_reps, 1)
    if success_rate < 0.25:
        return None, None, ("bootstrap_success_rate_below_25_percent",)
    if success_rate < 1.0:
        warnings.append("bootstrap_partial_failures")
    full_rank = len(parameter_names)
    rank_stability = float(sum(rank == full_rank for rank in ranks) / len(ranks))
    lower, upper = np.quantile(
        np.asarray(min_eigenvalues, dtype=float),
        [config.alpha / 2.0, 1.0 - config.alpha / 2.0],
    )
    return rank_stability, (float(lower), float(upper)), tuple(warnings)


def _profile_traces(
    summary_evaluator: SummaryEvaluator,
    center: Mapping[str, float],
    observed_vec: np.ndarray,
    weighting_matrix: np.ndarray,
    seeds: tuple[int, ...],
    *,
    moment_names: tuple[str, ...],
    config: IdentifiabilityDiagnosticConfig,
    parameter_bounds: Mapping[str, tuple[float, float]],
) -> tuple[dict[str, Any], dict[str, tuple[float, float] | None], dict[str, bool]]:
    traces: dict[str, list[dict[str, Any]]] = {}
    intervals: dict[str, tuple[float, float] | None] = {}
    boundary_hits: dict[str, bool] = {}
    threshold = _chi_square_one_threshold(config.alpha)

    for name, value in center.items():
        grid = _profile_grid(float(value), config, parameter_bounds.get(name))
        losses: list[float] = []
        records: list[dict[str, Any]] = []
        for point in grid:
            theta_star, distance = _profile_loss_at_value(
                summary_evaluator,
                center,
                fixed_parameter=name,
                fixed_value=float(point),
                observed_vec=observed_vec,
                weighting_matrix=weighting_matrix,
                seeds=seeds,
                moment_names=moment_names,
                config=config,
                parameter_bounds=parameter_bounds,
            )
            losses.append(distance)
            records.append(
                {
                    "value": float(point),
                    "distance": distance,
                    "theta_star": {key: float(val) for key, val in theta_star.items()},
                }
            )
        traces[name] = records
        if not losses:
            intervals[name] = None
            boundary_hits[name] = False
            continue
        losses_arr = np.asarray(losses, dtype=float)
        cutoff = float(np.nanmin(losses_arr) + threshold)
        inside = np.flatnonzero(losses_arr <= cutoff)
        if inside.size == 0:
            intervals[name] = None
            boundary_hits[name] = False
        else:
            intervals[name] = (
                float(grid[int(inside[0])]),
                float(grid[int(inside[-1])]),
            )
            boundary_hits[name] = bool(int(inside[0]) == 0 or int(inside[-1]) == len(grid) - 1)

    return (
        {
            "schema_version": "1.0",
            "profile_method": (
                "grid_coordinate_minimized_nuisance"
                if config.profile_optimize_nuisance
                else "fixed_other_parameters"
            ),
            "moment_names": list(moment_names),
            "traces": traces,
            "alpha": float(config.alpha),
            "threshold": float(threshold),
        },
        intervals,
        boundary_hits,
    )


def _profile_loss_at_value(
    summary_evaluator: SummaryEvaluator,
    center: Mapping[str, float],
    *,
    fixed_parameter: str,
    fixed_value: float,
    observed_vec: np.ndarray,
    weighting_matrix: np.ndarray,
    seeds: tuple[int, ...],
    moment_names: tuple[str, ...],
    config: IdentifiabilityDiagnosticConfig,
    parameter_bounds: Mapping[str, tuple[float, float]],
) -> tuple[dict[str, float], float]:
    theta = {name: float(value) for name, value in center.items()}
    theta[fixed_parameter] = float(fixed_value)
    nuisance_names = tuple(name for name in theta if name != fixed_parameter)
    if not config.profile_optimize_nuisance or not nuisance_names:
        return theta, _profile_distance(
            summary_evaluator,
            theta,
            observed_vec=observed_vec,
            weighting_matrix=weighting_matrix,
            seeds=seeds,
            moment_names=moment_names,
        )

    best_theta = dict(theta)
    best_loss = _profile_distance(
        summary_evaluator,
        best_theta,
        observed_vec=observed_vec,
        weighting_matrix=weighting_matrix,
        seeds=seeds,
        moment_names=moment_names,
    )
    search_bounds = {
        name: _local_profile_bounds(float(center[name]), config, parameter_bounds.get(name))
        for name in nuisance_names
    }

    for _ in range(config.profile_nuisance_refinements + 1):
        improved = False
        for nuisance_name in nuisance_names:
            lower, upper = search_bounds[nuisance_name]
            for candidate in np.linspace(
                lower,
                upper,
                int(config.profile_nuisance_grid_size),
                dtype=float,
            ):
                trial = dict(best_theta)
                trial[nuisance_name] = float(candidate)
                loss = _profile_distance(
                    summary_evaluator,
                    trial,
                    observed_vec=observed_vec,
                    weighting_matrix=weighting_matrix,
                    seeds=seeds,
                    moment_names=moment_names,
                )
                if loss + np.finfo(float).eps < best_loss:
                    best_loss = loss
                    best_theta = trial
                    improved = True
            lower, upper = search_bounds[nuisance_name]
            width = max((upper - lower) / 4.0, config.finite_diff_rel_step)
            center_value = best_theta[nuisance_name]
            bounds = parameter_bounds.get(nuisance_name)
            new_lower = center_value - width
            new_upper = center_value + width
            if bounds is not None:
                new_lower = max(new_lower, float(bounds[0]))
                new_upper = min(new_upper, float(bounds[1]))
            search_bounds[nuisance_name] = (new_lower, new_upper)
        if not improved:
            break

    return best_theta, float(best_loss)


def _profile_distance(
    summary_evaluator: SummaryEvaluator,
    theta: Mapping[str, float],
    *,
    observed_vec: np.ndarray,
    weighting_matrix: np.ndarray,
    seeds: tuple[int, ...],
    moment_names: tuple[str, ...],
) -> float:
    fitted = np.mean(
        _evaluate_samples(summary_evaluator, theta, seeds, moment_names=moment_names),
        axis=0,
    )
    residual = observed_vec - fitted
    return float(residual.T @ weighting_matrix @ residual)


def _local_profile_bounds(
    value: float,
    config: IdentifiabilityDiagnosticConfig,
    bounds: tuple[float, float] | None,
) -> tuple[float, float]:
    if bounds is not None:
        lower, upper = float(bounds[0]), float(bounds[1])
    else:
        radius = config.profile_rel_radius * max(abs(value), 1.0)
        lower, upper = value - radius, value + radius
    if lower > upper:
        lower, upper = upper, lower
    if np.isclose(lower, upper):
        upper = lower + max(abs(lower), 1.0) * config.finite_diff_rel_step
    return lower, upper


def _evaluate_samples(
    summary_evaluator: SummaryEvaluator,
    theta: Mapping[str, float],
    seeds: Sequence[int],
    *,
    moment_names: tuple[str, ...],
) -> np.ndarray:
    rows: list[list[float]] = []
    for seed in seeds:
        summary = summary_evaluator(theta, int(seed))
        rows.append(_summary_vector(summary, moment_names))
    return np.asarray(rows, dtype=float)


def _summary_vector(summary: Mapping[str, float], moment_names: tuple[str, ...]) -> list[float]:
    row: list[float] = []
    for name in moment_names:
        if name not in summary:
            raise KeyError(f"summary_evaluator did not return moment {name!r}")
        value = summary[name]
        if isinstance(value, bool) or not isinstance(value, Real) or not isfinite(float(value)):
            raise ValueError(f"summary moment {name!r} must be a finite numeric value")
        row.append(float(value))
    return row


def _weighting_matrix(samples: np.ndarray, ridge: float) -> tuple[np.ndarray, tuple[str, ...]]:
    warnings: list[str] = []
    if samples.shape[0] >= 2:
        covariance = np.cov(samples, rowvar=False)
        covariance = np.atleast_2d(np.asarray(covariance, dtype=float))
    else:
        covariance = np.zeros((samples.shape[1], samples.shape[1]), dtype=float)
        warnings.append("weighting_matrix_regularized")
    covariance = 0.5 * (covariance + covariance.T)
    if covariance.size and np.linalg.matrix_rank(covariance) < covariance.shape[0]:
        warnings.append("weighting_matrix_regularized")
    regularized = covariance + float(ridge) * np.eye(covariance.shape[0], dtype=float)
    try:
        condition = np.linalg.cond(regularized)
        if not np.isfinite(condition) or condition > 1.0 / max(float(ridge), np.finfo(float).tiny):
            warnings.append("weighting_matrix_regularized")
        inverse = np.linalg.inv(regularized)
    except np.linalg.LinAlgError:
        warnings.append("weighting_matrix_pseudoinverse_used")
        inverse = np.linalg.pinv(regularized)
    return inverse, tuple(warnings)


def _replicate_seeds(config: IdentifiabilityDiagnosticConfig) -> tuple[int, ...]:
    base = 0 if config.seed is None else int(config.seed)
    return tuple(base + offset for offset in range(config.simulation_reps))


def _profile_grid(
    value: float,
    config: IdentifiabilityDiagnosticConfig,
    bounds: tuple[float, float] | None,
) -> np.ndarray:
    lower, upper = _local_profile_bounds(value, config, bounds)
    return np.linspace(lower, upper, int(config.profile_grid_size), dtype=float)


def _chi_square_one_threshold(alpha: float) -> float:
    if abs(alpha - 0.05) < 1e-12:
        return 3.841458820694124
    if abs(alpha - 0.10) < 1e-12:
        return 2.705543454095404
    if abs(alpha - 0.01) < 1e-12:
        return 6.6348966010212145
    return float(-2.0 * np.log(max(alpha, np.finfo(float).tiny)))


def _sloppy_directions(
    eigenvalues: np.ndarray,
    eigenvectors: np.ndarray,
    parameter_names: tuple[str, ...],
    *,
    threshold: float,
) -> tuple[dict[str, Any], ...]:
    directions: list[dict[str, Any]] = []
    if eigenvalues.size == 0:
        return ()
    cutoff = max(float(threshold), float(eigenvalues[0]))
    for index, eigenvalue in enumerate(eigenvalues):
        if eigenvalue > cutoff and index > 0:
            continue
        vector = np.asarray(eigenvectors[:, index], dtype=float)
        weights = {
            name: float(vector[param_index])
            for param_index, name in enumerate(parameter_names)
            if abs(float(vector[param_index])) >= 0.10
        }
        parameters = tuple(
            name
            for name, _ in sorted(weights.items(), key=lambda item: abs(item[1]), reverse=True)
            if abs(weights[name]) >= 0.25
        )
        directions.append(
            {
                "eigenvalue": float(eigenvalue),
                "weights": weights,
                "parameters": parameters,
            }
        )
    return tuple(directions)


def _persist_sensitivity_matrix(
    store: FileSystemCAS,
    *,
    moment_names: tuple[str, ...],
    parameter_names: tuple[str, ...],
    jacobian: np.ndarray,
    fisher: np.ndarray,
    weighting_matrix: np.ndarray,
    steps: Mapping[str, float],
    response_basis: _ResponseBasis | None = None,
) -> ArtifactRef:
    payload = {
        "schema_version": "1.0",
        "moment_names": list(moment_names),
        "parameter_names": list(parameter_names),
        "jacobian": np.asarray(jacobian, dtype=float).tolist(),
        "fisher_information": np.asarray(fisher, dtype=float).tolist(),
        "weighting_matrix": np.asarray(weighting_matrix, dtype=float).tolist(),
        "finite_diff_steps": {name: float(step) for name, step in steps.items()},
    }
    inputs = []
    if response_basis is not None:
        payload["response_basis"] = response_basis.model_dump(mode="json")
        inputs = _response_basis_inputs(response_basis)
    return store.put_json(
        payload,
        PutOptions(
            kind="foundry.identifiability_sensitivity_matrix",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.core.IdentifiabilitySensitivityMatrix", version="1.0"),
            inputs=inputs,
        ),
        canon_spec=CanonSpec(forbid_floats=False, forbid_nan_inf=False),
        return_selected_profile=True,
    )


def _persist_profile_trace(store: FileSystemCAS, payload: Mapping[str, Any]) -> ArtifactRef:
    return store.put_json(
        dict(payload),
        PutOptions(
            kind="foundry.identifiability_profile_trace",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.core.IdentifiabilityProfileTrace", version="1.0"),
        ),
        canon_spec=CanonSpec(forbid_floats=False, forbid_nan_inf=False),
    )


def _persist_diagnostic_result(
    store: FileSystemCAS,
    result: IdentifiabilityDiagnosticResult,
    *,
    simulation_result_ref: SimulationResultRef,
    observed_ref: ArtifactRef | None = None,
    parameter_ref: ArtifactRef | None = None,
) -> IdentifiabilityDiagnosticResult:
    selected_simulation_ref = _selected_simulation_result_ref(store, simulation_result_ref)
    inputs = [input_ref_from_artifact_ref(selected_simulation_ref, role="simulation_result")]
    if observed_ref is not None:
        inputs.append(input_ref_from_artifact_ref(observed_ref, role="observed_moment_bundle"))
    if parameter_ref is not None:
        inputs.append(input_ref_from_artifact_ref(parameter_ref, role="parameter_center"))
    if result.sensitivity_matrix_ref is not None:
        inputs.append(
            input_ref_from_artifact_ref(
                result.sensitivity_matrix_ref,
                role="artifact.sensitivity_matrix_ref",
            )
        )
    if result.profile_trace_ref is not None:
        inputs.append(
            input_ref_from_artifact_ref(
                result.profile_trace_ref,
                role="artifact.profile_trace_ref",
            )
        )

    ref = store.put_json(
        result,
        PutOptions(
            kind=IdentifiabilityDiagnosticResult.ARTIFACT_KIND,
            media_type=IdentifiabilityDiagnosticResult.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=IdentifiabilityDiagnosticResult.ARTIFACT_SCHEMA_NAME,
                version=IdentifiabilityDiagnosticResult.ARTIFACT_SCHEMA_VERSION,
            ),
            inputs=inputs,
        ),
        canon_spec=CanonSpec(forbid_floats=False, forbid_nan_inf=False),
        return_selected_profile=True,
    )
    return result.model_copy(
        update={
            "diagnostic_ref": IdentifiabilityDiagnosticRef.model_validate(
                ref.model_dump(mode="python")
            )
        }
    )


def _base_metadata(
    config: IdentifiabilityDiagnosticConfig,
    moment_names: Sequence[str],
) -> dict[str, Any]:
    return {
        "diagnostic_method": "aggregate_moment_local_fisher_profile_bootstrap",
        "moment_names": list(moment_names),
        "config": config.model_dump(mode="json", exclude_none=True),
    }


def _infer_moment_classes(
    moment_names: Sequence[str],
) -> tuple[IdentifiabilityMomentClass, ...]:
    lowered = [name.lower() for name in moment_names]
    has_mean_variance = any(
        "mean" in name or "var" in name or "variance" in name for name in lowered
    )
    has_quantiles = any("quantile" in name or name.startswith("q") for name in lowered)
    if has_mean_variance and has_quantiles:
        return (IdentifiabilityMomentClass.COMBINED,)
    if has_quantiles:
        return (IdentifiabilityMomentClass.QUANTILES,)
    if has_mean_variance:
        return (IdentifiabilityMomentClass.MEAN_VARIANCE,)
    return ()


def _resolve_float_mapping(
    store: FileSystemCAS,
    bundle: Mapping[str, Any] | ArtifactRef,
    *,
    label: str,
) -> dict[str, float]:
    from polisyos.core.artifacts import load_core_json_artifact

    if isinstance(bundle, ArtifactRef):
        payload = load_core_json_artifact(store, bundle)
        if isinstance(payload, Mapping) and isinstance(payload.get("values"), Mapping):
            payload = payload["values"]
    else:
        payload = bundle
    if not isinstance(payload, Mapping):
        raise ValueError(f"{label} must resolve to a mapping")
    values: dict[str, float] = {}
    for key, value in payload.items():
        if isinstance(value, bool) or not isinstance(value, Real):
            continue
        numeric = float(value)
        if not isfinite(numeric):
            continue
        values[str(key)] = numeric
    if not values:
        raise ValueError(f"{label} contains no finite numeric values")
    return values


def _resolve_parameter_center(
    store: FileSystemCAS,
    simulation_result_ref: SimulationResultRef,
    parameter_center: Mapping[str, Any] | ArtifactRef | None,
) -> dict[str, float]:
    from polisyos.core.artifacts import load_core_json_artifact

    if parameter_center is None:
        manifest = store.get_manifest(simulation_result_ref)
        bundle_input = next(
            (
                item
                for item in manifest.inputs
                if item.role in {"parameter_override_bundle", "feedback.parameter_override_bundle"}
            ),
            None,
        )
        if bundle_input is None:
            return {}
        parameter_center = ParameterOverrideBundleRef(artifact_id=bundle_input.artifact_id)

    if isinstance(parameter_center, ArtifactRef):
        payload = load_core_json_artifact(store, parameter_center)
        if isinstance(payload, Mapping) and "overrides" in payload:
            bundle = _load_model(store, parameter_center, ParameterOverrideBundle)
            return _flatten_parameter_overrides(bundle.overrides)
        return _resolve_float_mapping(store, parameter_center, label="parameter_center")

    if any(isinstance(value, Mapping) for value in parameter_center.values()):
        nested = {
            str(node_id): dict(values)
            for node_id, values in parameter_center.items()
            if isinstance(values, Mapping)
        }
        return _flatten_parameter_overrides(nested)
    return _resolve_float_mapping(store, parameter_center, label="parameter_center")


def _flatten_parameter_overrides(
    overrides: Mapping[str, Mapping[str, Any]],
) -> dict[str, float]:
    values: dict[str, float] = {}
    for node_id, node_values in overrides.items():
        for param_name, raw_value in node_values.items():
            if isinstance(raw_value, bool) or not isinstance(raw_value, Real):
                continue
            value = float(raw_value)
            if isfinite(value):
                values[f"{node_id}.{param_name}"] = value
    return values


def _build_execute_summary_evaluator(
    store: FileSystemCAS,
    *,
    simulation_result_ref: SimulationResultRef,
    simulation_result: SimulationResult,
) -> SummaryEvaluator:
    from polisyos.foundry.execute import admit_execution_source

    source_context = admit_execution_source(store, simulation_result_ref)
    source = source_context.simulation_result
    if source.model_dump(mode="json") != simulation_result.model_dump(mode="json"):
        raise ValueError("execute-backed source object differs from its admitted CAS view")
    if source_context.mode == "single_step_basis":
        source_mode: Literal["legacy_profileless", "single_step_basis"] = "single_step_basis"
        if source_context.basis is None:
            raise ValueError("selected execution source admission has no typed input basis")
        base_request = source_context.basis.request
    elif source_context.mode == "legacy_profileless":
        source_mode = "legacy_profileless"
        manifest = source_context.simulation_manifest
        binding_edges = [
            item for item in manifest.inputs if item.role == "input.input_bindings_ref"
        ]
        if len(binding_edges) != 1:
            raise ValueError("simulation result manifest requires one input.input_bindings_ref")
        bindings_ref = FoundryInputBindingsRef.model_validate(
            _response_input_ref(store, binding_edges[0]).model_dump(mode="python")
        )
        bindings = _load_model(store, bindings_ref, FoundryInputBindings)
        feedback_edges = [
            item for item in manifest.inputs if item.role == "input.feedback_config_ref"
        ]
        if len(feedback_edges) > 1:
            raise ValueError("simulation result manifest has duplicate feedback config inputs")
        feedback_config_ref = (
            None
            if not feedback_edges
            else FeedbackConfigRef.model_validate(
                _response_input_ref(store, feedback_edges[0]).model_dump(mode="python")
            )
        )
        parameter_override_ref = _legacy_parameter_override_ref(store, manifest.inputs)
        base_request = ExecuteRequest(
            exec_plan_ref=source.exec_plan_ref,
            input_bindings_ref=bindings_ref,
            registry_bundle_ref=bindings.registry_bundle_ref,
            feedback_config_ref=feedback_config_ref,
            parameter_override_bundle_ref=parameter_override_ref,
            return_selected_profile=False,
        )
    else:
        raise ValueError(
            f"execute-backed identifiability does not replay {source_context.mode} source "
            f"{simulation_result_ref.artifact_id}"
        )
    if base_request.parameter_override_bundle_ref is not None:
        _source_parameter_override_bundle(store, base_request.parameter_override_bundle_ref)

    def evaluate(theta: Mapping[str, float], seed: int | None) -> Mapping[str, float]:
        from polisyos.foundry.execute.api import execute

        selected = source_mode == "single_step_basis"
        bundle_ref = _persist_flat_parameter_overrides(
            store,
            theta,
            base_parameter_override_bundle_ref=base_request.parameter_override_bundle_ref,
            return_selected_profile=selected,
        )
        request = _execution_replay_request(
            base_request,
            parameter_override_bundle_ref=bundle_ref,
            seed=seed,
            return_selected_profile=selected,
        )
        result = execute(store, request)
        if not result.ok or result.simulation_result_ref is None:
            raise RuntimeError(f"execute-backed diagnostic replay failed: {result.notes}")
        replay_context = _require_execution_replay_result(
            store,
            result.simulation_result_ref,
            request=request,
            expected_mode=source_mode,
        )
        replay_simulation = replay_context.simulation_result
        if replay_simulation.metrics_ref is None:
            raise ValueError("execute-backed diagnostic replay has no Metrics result")
        metrics = _load_model(store, replay_simulation.metrics_ref, Metrics)
        return {
            str(key): float(value)
            for key, value in metrics.values.items()
            if isinstance(value, Real) and not isinstance(value, bool)
        }

    return evaluate


def _execution_replay_request(
    base_request: ExecuteRequest,
    *,
    parameter_override_bundle_ref: ParameterOverrideBundleRef,
    seed: int | None,
    return_selected_profile: bool,
) -> ExecuteRequest:
    """Preserve the admitted request and change only replay override, seed, and mode."""
    return base_request.model_copy(
        update={
            "parameter_override_bundle_ref": parameter_override_bundle_ref,
            "exec_config": base_request.exec_config.model_copy(
                update={"seed": 0 if seed is None else int(seed)}
            ),
            "return_selected_profile": return_selected_profile,
        }
    )


def _require_execution_replay_result(
    store: FileSystemCAS,
    simulation_result_ref: SimulationResultRef,
    *,
    request: ExecuteRequest,
    expected_mode: Literal["legacy_profileless", "single_step_basis"],
) -> ExecutionSourceAdmission:
    """Read a child result through the Foundry owner and bind it to the sent request."""
    from polisyos.foundry.execute import admit_execution_source

    child = admit_execution_source(store, simulation_result_ref)
    if child.mode != expected_mode:
        raise ValueError("execute-backed replay result mode differs from its admitted request")
    if expected_mode == "single_step_basis" and (
        child.basis is None
        or child.basis.request.model_dump(mode="json") != request.model_dump(mode="json")
    ):
        raise ValueError("execute-backed replay result basis differs from its sent request")
    return child


def _find_input(inputs: Sequence[InputRef], role: str) -> InputRef | None:
    return next((item for item in inputs if item.role == role), None)


def _source_parameter_override_bundle(
    store: FileSystemCAS, ref: ParameterOverrideBundleRef
) -> ParameterOverrideBundle:
    """Load a source override only through its exact selected manifest profile."""
    if ref.manifest_profile_sha256 is None:
        raise ValueError("response source parameter override has no selected manifest profile")
    return _load_model(store, ref, ParameterOverrideBundle)


def _merge_parameter_override_maps(
    base: Mapping[str, Mapping[str, Any]],
    extra: Mapping[str, Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Apply a partial node/parameter map over its exact selected source map."""
    merged: dict[str, dict[str, Any]] = {}
    for node_id, values in base.items():
        if not isinstance(node_id, str) or not isinstance(values, Mapping):
            raise ValueError("source parameter override bundle has an invalid node map")
        merged[node_id] = dict(values)
    for node_id, values in extra.items():
        if not isinstance(node_id, str) or not isinstance(values, Mapping):
            raise ValueError("response parameter override has an invalid node map")
        merged.setdefault(node_id, {}).update(dict(values))
    return merged


def _flat_theta_parameter_overrides(
    theta: Mapping[str, float],
) -> dict[str, dict[str, float]]:
    """Convert one complete differentiated point to Foundry's nested override shape."""
    varied: dict[str, dict[str, float]] = {}
    for key, value in theta.items():
        if "." not in key:
            raise ValueError(
                "execute-backed identifiability diagnostics require node_id.parameter keys"
            )
        node_id, param_name = key.split(".", 1)
        if not node_id or not param_name:
            raise ValueError(
                "execute-backed identifiability diagnostics require node_id.parameter keys"
            )
        varied.setdefault(node_id, {})[param_name] = float(value)
    return varied


def _persist_flat_parameter_overrides(
    store: FileSystemCAS,
    theta: Mapping[str, float],
    *,
    base_parameter_override_bundle_ref: ParameterOverrideBundleRef | None = None,
    return_selected_profile: bool = False,
) -> ParameterOverrideBundleRef:
    varied = _flat_theta_parameter_overrides(theta)
    if type(return_selected_profile) is not bool:
        raise TypeError("return_selected_profile must be a bool")

    source_bundle = (
        None
        if base_parameter_override_bundle_ref is None
        else _source_parameter_override_bundle(store, base_parameter_override_bundle_ref)
    )
    overrides = _merge_parameter_override_maps(
        {} if source_bundle is None else source_bundle.overrides,
        varied,
    )
    sources = (
        {}
        if source_bundle is None
        else {node_id: list(values) for node_id, values in source_bundle.sources.items()}
    )
    for node_id in varied:
        node_sources = sources.setdefault(node_id, [])
        if "identifiability_diagnostic" not in node_sources:
            node_sources.append("identifiability_diagnostic")
    notes = [] if source_bundle is None else list(source_bundle.notes)
    notes.append("aggregate_moment_identifiability_replay")
    inputs = (
        []
        if base_parameter_override_bundle_ref is None
        else [
            input_ref_from_artifact_ref(
                base_parameter_override_bundle_ref,
                role="input.original_parameter_override_bundle_ref",
            )
        ]
    )
    ref = store.put_json(
        ParameterOverrideBundle(overrides=overrides, sources=sources, notes=notes),
        PutOptions(
            kind="foundry.parameter_override_bundle",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.core.ParameterOverrideBundle", version="1.0"),
            inputs=inputs,
        ),
        canon_spec=CanonSpec(forbid_floats=False, forbid_nan_inf=False),
        return_selected_profile=return_selected_profile,
    )
    return ParameterOverrideBundleRef.model_validate(ref.model_dump(mode="python"))


def _load_model[ModelT: BaseModel](
    store: FileSystemCAS,
    ref: ArtifactRef,
    model_cls: type[ModelT],
) -> ModelT:
    return validate_core_model_json_artifact(model_cls, store, ref)


def _vector_to_mapping(names: Sequence[str], values: np.ndarray) -> dict[str, float]:
    return {str(name): float(value) for name, value in zip(names, values, strict=True)}


class ExecuteResponseSourceIdentity(BaseModel):
    """Exact CAS content and selected manifest identity used by a response diagnostic."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    ref: ArtifactRef
    content_sha256: str
    manifest_sha256: str


class _ResponseReplay(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    theta: dict[str, float]
    seed: int
    result: ExecuteResponseSourceIdentity
    request: ExecuteResponseSourceIdentity
    override: ExecuteResponseSourceIdentity


_ACTIVE_AGENT_SUM_PREFIX = "aggregate.active_sum_v1."


class ActiveAgentSumBinding(BaseModel):
    """Bind one per-agent state slot to a cross-sectional active-position sum."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["1.0"] = "1.0"
    source_slot_id: str = Field(min_length=1)
    state_path: str = Field(min_length=1)
    unit_id: str = Field(min_length=1)
    reducer: Literal["sum"] = "sum"
    population: Literal["active_positions_per_snapshot_v1"] = "active_positions_per_snapshot_v1"
    active_count: int = Field(ge=1)
    capacity: int = Field(ge=1)
    active_mask_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")

    @property
    def subject_id(self) -> str:
        """Return the canonical derived response subject identifier."""
        return f"{_ACTIVE_AGENT_SUM_PREFIX}{self.source_slot_id}"

    @model_validator(mode="after")
    def validate_population(self) -> ActiveAgentSumBinding:
        if self.active_count > self.capacity:
            raise ValueError("active count must not exceed the snapshot capacity")
        if not self.state_path.startswith("agents."):
            raise ValueError("active-position aggregation requires an agents state path")
        return self


class _ResponseBasis(BaseModel):
    """Local numerical provenance, never scientific or runtime gate authority."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    profile: Literal["execute_scalar_state_response_v1", "execute_aggregate_state_response_v1"] = (
        "execute_scalar_state_response_v1"
    )
    gate_eligible: Literal[False] = False
    source_inputs: dict[str, ExecuteResponseSourceIdentity]
    parameter_names: tuple[str, ...]
    moment_names: tuple[str, ...]
    parameter_units: dict[str, dict[str, Any]]
    parameter_unit_ids: dict[str, str]
    parameter_spec_sha256: dict[str, str]
    mechanism_registry_sha256: str
    moment_units: dict[str, dict[str, Any]]
    moment_unit_ids: dict[str, str]
    response_slots: dict[str, str]
    state_paths: dict[str, str]
    aggregate_bindings: dict[str, ActiveAgentSumBinding] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )
    center: dict[str, float]
    config: IdentifiabilityDiagnosticConfig
    execution_config: FoundryExecConfig = FoundryExecConfig()
    replays: tuple[_ResponseReplay, ...] = ()

    @model_validator(mode="after")
    def validate_response_bindings(self) -> _ResponseBasis:
        _validate_response_aggregate_bindings(
            profile=self.profile,
            moment_names=self.moment_names,
            response_slots=self.response_slots,
            state_paths=self.state_paths,
            moment_unit_ids=self.moment_unit_ids,
            aggregate_bindings=self.aggregate_bindings,
        )
        return self


class ExecuteResponseBasisCandidate(BaseModel):
    """Freshly revalidated local response; candidate evidence, never authority.

    Instances are returned by :func:`load_execute_response_basis_candidate` after
    the selected result, diagnostic, matrix, and replay states are reopened from
    CAS. The model carries local numerical provenance only; it does not bind an
    external measurement law, causal interpretation, or downstream eligibility.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["1.0"] = "1.0"
    response_profile: Literal[
        "execute_scalar_state_response_v1", "execute_aggregate_state_response_v1"
    ] = Field(
        default="execute_scalar_state_response_v1",
        exclude_if=lambda value: value == "execute_scalar_state_response_v1",
    )
    evidence_grade: Literal["candidate"] = "candidate"
    gate_eligible: Literal[False] = False
    selected_simulation_result_ref: SimulationResultRef
    source_simulation_result_ref: SimulationResultRef
    source_inputs: dict[str, ExecuteResponseSourceIdentity]
    diagnostic_ref: IdentifiabilityDiagnosticRef
    sensitivity_matrix_ref: ArtifactRef
    diagnostic_status: IdentifiabilityDiagnosticStatus
    parameter_names: tuple[str, ...] = Field(min_length=1)
    moment_names: tuple[str, ...] = Field(min_length=1)
    jacobian: tuple[tuple[float, ...], ...] = Field(min_length=1)
    parameter_units: dict[str, dict[str, Any]]
    parameter_unit_ids: dict[str, str]
    parameter_spec_sha256: dict[str, str]
    mechanism_registry_sha256: str
    moment_units: dict[str, dict[str, Any]]
    moment_unit_ids: dict[str, str]
    response_slots: dict[str, str]
    state_paths: dict[str, str]
    aggregate_bindings: dict[str, ActiveAgentSumBinding] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )
    parameter_center: dict[str, float]
    fitted_moments: dict[str, float]

    @model_validator(mode="after")
    def validate_candidate_basis(self) -> ExecuteResponseBasisCandidate:
        if len(set(self.parameter_names)) != len(self.parameter_names):
            raise ValueError("candidate parameter axis must be unique")
        if len(set(self.moment_names)) != len(self.moment_names):
            raise ValueError("candidate moment axis must be unique")
        if len(self.jacobian) != len(self.moment_names) or any(
            len(row) != len(self.parameter_names) for row in self.jacobian
        ):
            raise ValueError("candidate Jacobian dimensions must match its ordered axes")
        if any(not isfinite(value) for row in self.jacobian for value in row):
            raise ValueError("candidate Jacobian must be finite")
        if (
            set(self.parameter_units) != set(self.parameter_names)
            or set(self.parameter_unit_ids) != set(self.parameter_names)
            or set(self.parameter_spec_sha256) != set(self.parameter_names)
        ):
            raise ValueError("candidate parameter units must cover the ordered parameter axis")
        if set(self.parameter_center) != set(self.parameter_names):
            raise ValueError("candidate center must cover the ordered parameter axis")
        if set(self.moment_units) != set(self.moment_names) or set(self.moment_unit_ids) != set(
            self.moment_names
        ):
            raise ValueError("candidate moment units must cover the ordered moment axis")
        if set(self.response_slots) != set(self.moment_names) or set(self.state_paths) != set(
            self.moment_names
        ):
            raise ValueError("candidate response slots must cover the ordered moment axis")
        if len(set(self.response_slots.values())) != len(self.response_slots):
            raise ValueError("candidate response slots must identify unique state subjects")
        if set(self.fitted_moments) != set(self.moment_names):
            raise ValueError("candidate fitted moments must cover the ordered moment axis")
        _validate_response_aggregate_bindings(
            profile=self.response_profile,
            moment_names=self.moment_names,
            response_slots=self.response_slots,
            state_paths=self.state_paths,
            moment_unit_ids=self.moment_unit_ids,
            aggregate_bindings=self.aggregate_bindings,
        )
        return self


def _validate_response_aggregate_bindings(
    *,
    profile: str,
    moment_names: Sequence[str],
    response_slots: Mapping[str, str],
    state_paths: Mapping[str, str],
    moment_unit_ids: Mapping[str, str],
    aggregate_bindings: Mapping[str, ActiveAgentSumBinding],
) -> None:
    """Require every reserved aggregate subject to carry its complete binding."""
    aggregate_moments = {
        moment
        for moment, slot_id in response_slots.items()
        if slot_id.startswith(_ACTIVE_AGENT_SUM_PREFIX)
    }
    if aggregate_moments != set(aggregate_bindings):
        raise ValueError("aggregate response slots and typed bindings must match exactly")
    expected_profile = (
        "execute_aggregate_state_response_v1"
        if aggregate_bindings
        else "execute_scalar_state_response_v1"
    )
    if profile != expected_profile:
        raise ValueError("response profile does not match its aggregation bindings")
    if set(response_slots) != set(moment_names):
        raise ValueError("response slots must cover the ordered moment axis")
    if set(state_paths) != set(moment_names) or set(moment_unit_ids) != set(moment_names):
        raise ValueError("response paths and units must cover the ordered moment axis")
    for moment, binding in aggregate_bindings.items():
        if response_slots[moment] != binding.subject_id:
            raise ValueError("aggregate response subject differs from its source slot binding")
        if state_paths[moment] != binding.state_path:
            raise ValueError("aggregate response path differs from its source slot binding")
        if moment_unit_ids[moment] != binding.unit_id:
            raise ValueError("aggregate response unit differs from its source slot binding")


def _response_identity(store: FileSystemCAS, ref: ArtifactRef) -> ExecuteResponseSourceIdentity:
    return ExecuteResponseSourceIdentity(
        ref=ref,
        content_sha256="sha256:" + sha256(store.get_bytes(ref)).hexdigest(),
        manifest_sha256="sha256:" + sha256(store.get_manifest_bytes(ref)).hexdigest(),
    )


def _response_input_ref(store: FileSystemCAS, item: InputRef) -> ArtifactRef:
    # InputRef carries the selected view, not the artifact's type. Resolve the
    # canonical type before preserving and verifying that exact selected view.
    if item.manifest_profile_sha256 is None:
        manifest = store.get_manifest(item.artifact_id)
    else:
        manifest = resolve_manifest_by_profile(
            store,
            item.artifact_id,
            item.manifest_profile_sha256,
        )
    ref = ArtifactRef(
        artifact_id=item.artifact_id,
        kind=manifest.kind,
        media_type=manifest.media_type,
        manifest_profile_sha256=item.manifest_profile_sha256,
    )
    store.get_manifest(ref)
    return ref


def _legacy_parameter_override_ref(
    store: FileSystemCAS, inputs: Sequence[InputRef]
) -> ParameterOverrideBundleRef | None:
    """Recover one exactly selected override input from a legacy result manifest."""
    matches = [item for item in inputs if item.role == "parameter_override_bundle"]
    if len(matches) > 1:
        raise ValueError("legacy response source has duplicate parameter override inputs")
    if not matches:
        return None
    if matches[0].manifest_profile_sha256 is None:
        raise ValueError(
            "legacy response source parameter override has no selected manifest profile"
        )
    ref = _response_input_ref(store, matches[0])
    return ParameterOverrideBundleRef.model_validate(ref.model_dump(mode="python"))


def _response_snapshot_inputs(store: FileSystemCAS, ref: ArtifactRef) -> dict[str, ArtifactRef]:
    """Resolve the finite, maintained current StateSnapshot leaf contract."""
    from polisyos.core.artifacts import load_core_json_artifact

    snapshot = StateSnapshot.model_validate(load_core_json_artifact(store, ref))
    manifest = store.get_manifest(ref)
    if snapshot.schema_version != "2.2" or manifest.artifact_schema != SchemaInfo(
        name="polisyos.core.StateSnapshot", version="2.2.0"
    ):
        raise ValueError("state response requires current exact-view StateSnapshot 2.2")
    if (
        snapshot.state_ref.kind != "foundry.state_blob"
        or snapshot.state_ref.media_type != "application/x-npz"
    ):
        raise ValueError("state response has an unsupported state blob type")
    expected_leaf = input_ref_from_artifact_ref(snapshot.state_ref, role="state_blob")
    leaves = [item for item in manifest.inputs if item.role == "state_blob"]
    if leaves != [expected_leaf] or snapshot.lineage_inputs != manifest.inputs:
        raise ValueError("state response snapshot has missing/duplicate/contradictory leaf lineage")
    identity = _response_identity(store, snapshot.state_ref)
    if (
        snapshot.checksum_sha256 is None
        or identity.content_sha256 != "sha256:" + snapshot.checksum_sha256
    ):
        raise ValueError("state response snapshot checksum differs from declared bytes")
    refs = {"state_blob": snapshot.state_ref}
    if snapshot.schema_ref is not None:
        _response_identity(store, snapshot.schema_ref)
        refs["schema"] = snapshot.schema_ref
    return refs


def _response_context(
    store: FileSystemCAS,
    source_ref: SimulationResultRef,
    slots: Mapping[str, str],
    center: Mapping[str, float],
    names: tuple[str, ...],
    config: IdentifiabilityDiagnosticConfig,
) -> tuple[
    _ResponseBasis,
    SimulationResult,
    FoundryInputBindingsRef,
    FeedbackConfigRef | None,
    Literal["legacy_profileless", "single_step_basis"],
    ExecuteRequest,
]:
    from polisyos.core import registry as core_registry
    from polisyos.foundry.execute import admit_execution_source

    if config.bootstrap_reps or config.profile_grid_size or not config.persist_sensitivity_matrix:
        raise ValueError("state response basis requires a persisted local Jacobian-only profile")
    if any(isinstance(value, bool) or not isfinite(float(value)) for value in center.values()):
        raise ValueError("response center must contain finite numeric values")
    if not names or len(set(names)) != len(names) or tuple(slots) != names:
        raise ValueError("response slots must match the unique ordered moment axis")
    if not center or len(set(center)) != len(center):
        raise ValueError("response parameter axis must be nonempty and unique")
    source_context = admit_execution_source(store, source_ref)
    if source_context.mode in {"feedback_uncomposed", "feedback_basis"}:
        reason = (
            "its source basis is not composed"
            if source_context.mode == "feedback_uncomposed"
            else "feedback response replay is not composed"
        )
        raise ValueError(
            f"state response cannot replay {source_context.mode} source "
            f"{source_ref.artifact_id}; {reason}"
        )
    source = source_context.simulation_result
    manifest = source_context.simulation_manifest
    if source_context.mode == "single_step_basis":
        if source_context.basis is None:
            raise ValueError("selected response source has no admitted execution basis")
        base_request = source_context.basis.request
    else:
        binding_edges = [
            item for item in manifest.inputs if item.role == "input.input_bindings_ref"
        ]
        if len(binding_edges) != 1:
            raise ValueError("response source requires one input bindings edge")
        bindings_ref = FoundryInputBindingsRef.model_validate(
            _response_input_ref(store, binding_edges[0]).model_dump(mode="python")
        )
        feedback_edges = [
            item for item in manifest.inputs if item.role == "input.feedback_config_ref"
        ]
        if len(feedback_edges) > 1:
            raise ValueError("response source has duplicate feedback config edges")
        feedback_ref = (
            None
            if not feedback_edges
            else FeedbackConfigRef.model_validate(
                _response_input_ref(store, feedback_edges[0]).model_dump(mode="python")
            )
        )
        parameter_override_ref = _legacy_parameter_override_ref(store, manifest.inputs)
        legacy_bindings = _load_model(store, bindings_ref, FoundryInputBindings)
        base_request = ExecuteRequest(
            exec_plan_ref=source.exec_plan_ref,
            input_bindings_ref=bindings_ref,
            registry_bundle_ref=legacy_bindings.registry_bundle_ref,
            feedback_config_ref=feedback_ref,
            parameter_override_bundle_ref=parameter_override_ref,
            return_selected_profile=False,
        )
    if base_request.parameter_override_bundle_ref is not None:
        _source_parameter_override_bundle(store, base_request.parameter_override_bundle_ref)
    bindings_ref = FoundryInputBindingsRef.model_validate(
        base_request.input_bindings_ref.model_dump(mode="python")
    )
    bindings = _load_model(store, bindings_ref, FoundryInputBindings)
    feedback_ref = base_request.feedback_config_ref
    registry_ref = base_request.registry_bundle_ref or bindings.registry_bundle_ref
    plan = _load_model(store, source.exec_plan_ref, ExecPlan)
    program = _load_model(store, plan.program_ref, ProgramGraph)
    registry = core_registry.load_registry_bundle_content(store, registry_ref)
    registry_payload = core_registry.load_registry_bundle_payload(store, registry_ref)
    if registry.units_registry is None:
        raise ValueError("state response requires a units registry")
    refs: dict[str, ArtifactRef] = {
        "source": source_ref,
        "exec_plan": source.exec_plan_ref,
        "program": plan.program_ref,
        "model": program.ir_ref,
        "bindings": bindings_ref,
        "registry": registry_ref,
        "data": bindings.data_snapshot_ref,
    }
    for optional_name, optional_ref in (
        ("bound_state", bindings.bound_state_snapshot_ref),
        ("lowered_model", program.lowered_ir_ref),
        ("environment", plan.environment_ref),
        ("feedback", feedback_ref),
        ("quality", bindings.quality_report_ref),
    ):
        if optional_ref is not None:
            refs[optional_name] = optional_ref
    for name, value in registry_payload:
        if value is not None:
            refs[f"registry.{name}"] = value
    for item in manifest.inputs:
        refs[f"source.{item.role}"] = _response_input_ref(store, item)
    source_override_identity = refs.get("source.parameter_override_bundle")
    source_override_ref = base_request.parameter_override_bundle_ref
    if source_override_ref is None:
        if source_override_identity is not None:
            raise ValueError("response source has an unrequested parameter override input")
    else:
        if source_override_identity is None or source_override_identity.model_dump(
            mode="json"
        ) != source_override_ref.model_dump(mode="json"):
            raise ValueError(
                "response source parameter override differs from its exact manifest edge"
            )
        _source_parameter_override_bundle(store, source_override_ref)
    if bindings.bound_state_snapshot_ref is None:
        raise ValueError("state response requires an explicit bound initial state")
    for role, ref in _response_snapshot_inputs(store, bindings.bound_state_snapshot_ref).items():
        refs[f"source_state.{role}"] = ref
    for node in program.nodes:
        parameter_source: Any = node.params_ref
        if node.node_kind == "op" and node.op is not None:
            if node.op.op_kind == "apply_mechanism":
                parameter_source = node.op.params.get("params_ref") or parameter_source
        if isinstance(parameter_source, ArtifactRef):
            refs[f"params.{node.node_id}"] = parameter_source
    parameter_units = {}
    parameter_unit_ids = {}
    parameter_spec_sha256 = {}
    nodes = {node.node_id: node for node in program.nodes}
    for key in center:
        node_id, separator, parameter = key.rpartition(".")
        response_node = nodes.get(node_id)
        if (
            not separator
            or response_node is None
            or response_node.mechanism_type not in registry.mechanism_registry.mechanisms
        ):
            raise ValueError(f"unknown response parameter: {key}")
        spec = registry.mechanism_registry.mechanisms[response_node.mechanism_type].params.get(
            parameter
        )
        if spec is None or spec.unit_id not in registry.units_registry.units:
            raise ValueError(f"response parameter has no declared unit: {key}")
        parameter_units[key] = registry.units_registry.units[spec.unit_id].model_dump(mode="json")
        parameter_unit_ids[key] = spec.unit_id
        parameter_spec_sha256[key] = canonical_input_sha256(spec)
    paths = {}
    units = {}
    unit_ids = {}
    aggregate_bindings: dict[str, ActiveAgentSumBinding] = {}
    bound_state: Any = None
    for name, response_slot_id in slots.items():
        is_aggregate = response_slot_id.startswith(_ACTIVE_AGENT_SUM_PREFIX)
        source_slot_id = (
            response_slot_id[len(_ACTIVE_AGENT_SUM_PREFIX) :] if is_aggregate else response_slot_id
        )
        if not source_slot_id or source_slot_id.startswith(_ACTIVE_AGENT_SUM_PREFIX):
            raise ValueError(f"invalid response slot identifier: {response_slot_id}")
        slot = registry.slot_registry.slots.get(source_slot_id)
        if slot is None or not slot.state_path or slot.unit is None:
            raise ValueError(
                f"unsupported scalar or aggregate state response slot: {response_slot_id}"
            )
        unit = registry.units_registry.units.get(slot.unit.unit_id)
        if unit is None:
            raise ValueError(f"response slot has no declared unit: {source_slot_id}")
        if is_aggregate:
            merge_rule = registry.merge_registry.rules.get(slot.merge_rule.rule_id)
            if (
                slot.scope.value != "per_agent"
                or slot.kind.value != "flow"
                or slot.value_type.value != "decimal"
                or not slot.state_path.startswith("agents.")
                or merge_rule is None
                or merge_rule.kind.value != "sum"
                or merge_rule.commutativity is not True
                or merge_rule.associativity is not True
                or (
                    merge_rule.allowed_value_types is not None
                    and slot.value_type.value not in merge_rule.allowed_value_types
                )
                or getattr(unit.kind, "value", unit.kind) != "money"
                or not isinstance(getattr(unit, "currency", None), str)
                or not unit.currency
            ):
                raise ValueError(
                    f"unsupported active-agent additive monetary response slot: {source_slot_id}"
                )
            if bound_state is None:
                from polisyos.foundry.execute.executor import load_state_snapshot

                bound_state = load_state_snapshot(
                    store, snapshot_ref=bindings.bound_state_snapshot_ref
                )
            _, capacity, active_count, mask_digest = _active_agent_sum_descriptor(
                bound_state, slot.state_path
            )
            aggregate_bindings[name] = ActiveAgentSumBinding(
                source_slot_id=source_slot_id,
                state_path=slot.state_path,
                unit_id=slot.unit.unit_id,
                active_count=active_count,
                capacity=capacity,
                active_mask_sha256=mask_digest,
            )
        elif slot.scope.value != "global":
            raise ValueError(f"unsupported scalar state response slot: {response_slot_id}")
        paths[name] = slot.state_path
        units[name] = unit.model_dump(mode="json")
        unit_ids[name] = slot.unit.unit_id
    return (
        _ResponseBasis(
            profile=(
                "execute_aggregate_state_response_v1"
                if aggregate_bindings
                else "execute_scalar_state_response_v1"
            ),
            source_inputs={role: _response_identity(store, ref) for role, ref in refs.items()},
            parameter_names=tuple(center),
            moment_names=names,
            parameter_units=parameter_units,
            parameter_unit_ids=parameter_unit_ids,
            parameter_spec_sha256=parameter_spec_sha256,
            mechanism_registry_sha256=canonical_input_sha256(registry.mechanism_registry),
            moment_units=units,
            moment_unit_ids=unit_ids,
            response_slots=dict(slots),
            state_paths=paths,
            aggregate_bindings=aggregate_bindings,
            center=dict(center),
            config=config,
            execution_config=base_request.exec_config,
        ),
        source,
        bindings_ref,
        feedback_ref,
        source_context.mode,
        base_request,
    )


def _response_replay(store: FileSystemCAS, ref: ArtifactRef) -> SimulationResult:
    replay = _load_model(store, ref, SimulationResult)
    manifest = store.get_manifest(ref)
    updates = {}
    # Legacy SimulationResult fields may carry bare refs even when its native
    # manifest binds selected output views. Resolve the actual declared view;
    # never flatten a selector that the payload explicitly supplied.
    for role, field in (
        ("metrics", "metrics_ref"),
        ("state_snapshot", "state_snapshot_ref"),
    ):
        payload_ref = getattr(replay, field)
        matches = [item for item in manifest.inputs if item.role == role]
        if (
            payload_ref is None
            or len(matches) != 1
            or matches[0].artifact_id != payload_ref.artifact_id
        ):
            raise ValueError(f"response replay lineage mismatch: {role}")
        if (
            payload_ref.manifest_profile_sha256 is not None
            and payload_ref.manifest_profile_sha256 != matches[0].manifest_profile_sha256
        ):
            raise ValueError(f"response replay lineage mismatch: {role} selected view")
        resolved = _response_input_ref(store, matches[0])
        updates[field] = type(payload_ref).model_validate(resolved.model_dump(mode="python"))
    normalized = replay.model_copy(update=updates)
    normalized_state_ref = normalized.state_snapshot_ref
    if normalized_state_ref is None:
        raise ValueError("response replay has no persisted state")
    _response_snapshot_inputs(store, normalized_state_ref)
    return normalized


def _active_agent_sum_descriptor(state: Any, state_path: str) -> tuple[float, int, int, str]:
    """Read one finite per-agent vector and bind its active-position population."""
    from polisyos.foundry.contracts.state import GlobalState

    if not isinstance(state, GlobalState):
        raise ValueError("active-agent aggregation requires a Foundry GlobalState snapshot")
    parts = state_path.split(".")
    if len(parts) < 2 or parts[0] != "agents" or any(not part for part in parts):
        raise ValueError("active-agent aggregation path must select an agents state field")
    active = np.asarray(state.agents.active)
    if active.ndim != 1 or not np.issubdtype(active.dtype, np.bool_):
        raise ValueError("active-agent population mask must be a one-dimensional boolean array")
    vector: Any = state.agents
    try:
        for component in parts[1:]:
            vector = getattr(vector, component)
    except AttributeError as error:
        raise ValueError("active-agent aggregation path is absent from the state") from error
    values = np.asarray(vector)
    if (
        values.ndim != 1
        or values.shape != active.shape
        or not np.issubdtype(values.dtype, np.number)
        or np.issubdtype(values.dtype, np.bool_)
        or not np.isrealobj(values)
        or not np.isfinite(values).all()
    ):
        raise ValueError("active-agent source vector must align and contain only finite reals")
    capacity = int(active.size)
    active_count = int(np.count_nonzero(active))
    if capacity < 1 or active_count < 1:
        raise ValueError("active-agent aggregation requires a nonempty active population")
    mask_bytes = np.asarray(active, dtype=np.uint8).tobytes(order="C")
    digest = (
        "sha256:"
        + sha256(
            b"policyos.active_agent_mask.v1\0"
            + capacity.to_bytes(8, byteorder="big", signed=False)
            + mask_bytes
        ).hexdigest()
    )
    try:
        total = fsum(float(value) for value in values[active])
    except (OverflowError, ValueError) as error:
        raise ValueError("active-agent aggregate is not finite") from error
    if not isfinite(total):
        raise ValueError("active-agent aggregate is not finite")
    return total, capacity, active_count, digest


def _active_agent_sum_value(state: Any, binding: ActiveAgentSumBinding) -> float:
    """Recompute and verify an aggregate binding against one persisted snapshot."""
    total, capacity, active_count, mask_digest = _active_agent_sum_descriptor(
        state, binding.state_path
    )
    if (
        capacity != binding.capacity
        or active_count != binding.active_count
        or mask_digest != binding.active_mask_sha256
    ):
        raise ValueError("active-agent aggregation population differs from its bound snapshot")
    return total


def _response_state_values(
    store: FileSystemCAS,
    simulation: SimulationResult,
    paths: Mapping[str, str],
    aggregate_bindings: Mapping[str, ActiveAgentSumBinding] | None = None,
) -> dict[str, float]:
    from polisyos.foundry.execute.executor import load_state_snapshot

    if simulation.state_snapshot_ref is None:
        raise ValueError("response replay has no persisted state")
    state = load_state_snapshot(store, snapshot_ref=simulation.state_snapshot_ref)
    bindings = aggregate_bindings or {}
    values = {}
    for name, path in paths.items():
        if name in bindings:
            values[name] = _active_agent_sum_value(state, bindings[name])
            continue
        value = state
        for component in path.split("."):
            value = getattr(value, component)
        array = np.asarray(value)
        if array.shape != () or not np.isfinite(array).all():
            raise ValueError(f"response slot is not a finite scalar: {name}")
        values[name] = float(array)
    return values


class _ExecuteResponseEvaluator:
    def __init__(
        self,
        store: FileSystemCAS,
        source_ref: SimulationResultRef,
        slots: Mapping[str, str],
        center: Mapping[str, float],
        names: tuple[str, ...],
        config: IdentifiabilityDiagnosticConfig,
    ) -> None:
        self.store = store
        (
            self.context,
            self.source,
            self.bindings_ref,
            self.feedback_ref,
            self.source_mode,
            self.source_request,
        ) = _response_context(store, source_ref, slots, center, names, config)
        self.records: list[_ResponseReplay] = []

    def __call__(self, theta: Mapping[str, float], seed: int | None) -> Mapping[str, float]:
        from polisyos.foundry.execute.api import execute

        selected_source = self.source_mode == "single_step_basis"
        override = _persist_flat_parameter_overrides(
            self.store,
            theta,
            base_parameter_override_bundle_ref=self.source_request.parameter_override_bundle_ref,
            return_selected_profile=selected_source,
        )
        request = _execution_replay_request(
            self.source_request,
            parameter_override_bundle_ref=override,
            seed=seed,
            return_selected_profile=selected_source,
        )
        request_ref = self.store.put_json(
            request,
            PutOptions(
                kind="foundry.identifiability_replay_request",
                media_type="application/json",
                inputs=[
                    input_ref_from_artifact_ref(
                        self.context.source_inputs["source"].ref, role="response.source"
                    ),
                    input_ref_from_artifact_ref(override, role="response.override"),
                ],
            ),
            canon_spec=CanonSpec(forbid_floats=False),
        )
        result = execute(self.store, request)
        if not result.ok or result.simulation_result_ref is None:
            raise ValueError(f"state response execute failed: {result.notes}")
        replay_context = _require_execution_replay_result(
            self.store,
            result.simulation_result_ref,
            request=request,
            expected_mode=self.source_mode,
        )
        raw_replay = _load_model(self.store, result.simulation_result_ref, SimulationResult)
        if raw_replay.model_dump(mode="json") != replay_context.simulation_result.model_dump(
            mode="json"
        ):
            raise ValueError("state response replay differs from its admitted source view")
        replay = _response_replay(self.store, result.simulation_result_ref)
        values = _response_state_values(
            self.store,
            replay,
            self.context.state_paths,
            self.context.aggregate_bindings,
        )
        self.records.append(
            _ResponseReplay(
                theta=dict(theta),
                seed=request.exec_config.seed,
                result=_response_identity(self.store, result.simulation_result_ref),
                request=_response_identity(self.store, request_ref),
                override=_response_identity(self.store, override),
            )
        )
        return values

    def basis(self) -> _ResponseBasis:
        return self.context.model_copy(update={"replays": tuple(self.records)})


def _response_basis_inputs(basis: _ResponseBasis) -> list[InputRef]:
    inputs = [
        input_ref_from_artifact_ref(identity.ref, role=f"response.{role}")
        for role, identity in sorted(basis.source_inputs.items())
    ]
    for index, replay in enumerate(basis.replays):
        inputs.extend(
            (
                input_ref_from_artifact_ref(replay.result.ref, role=f"response.replay.{index}"),
                input_ref_from_artifact_ref(replay.request.ref, role=f"response.request.{index}"),
                input_ref_from_artifact_ref(replay.override.ref, role=f"response.override.{index}"),
            )
        )
    return inputs


def _load_execute_response_matrix(
    store: FileSystemCAS,
    matrix_ref: ArtifactRef,
    *,
    source_ref: SimulationResultRef,
    response_slots: Mapping[str, str],
    parameter_center: Mapping[str, float],
    config: IdentifiabilityDiagnosticConfig,
) -> dict[str, Any]:
    """Recompute a local response's exact basis and Jacobian from persisted states.

    Internal companion for an upstream adapter; it issues no scientific authority.
    The caller supplies the expected source, axes, units contract, and seed/config.
    """
    from polisyos.core.artifacts import load_core_json_artifact

    payload = load_core_json_artifact(store, matrix_ref)
    if not isinstance(payload, dict) or any(not isinstance(key, str) for key in payload):
        raise ValueError("response matrix payload must be an object with string keys")
    typed_payload: dict[str, object] = dict(payload)
    basis = _ResponseBasis.model_validate(typed_payload.get("response_basis"))
    (
        expected,
        source,
        _bindings_ref,
        feedback_ref,
        source_mode,
        source_request,
    ) = _response_context(
        store,
        source_ref,
        response_slots,
        parameter_center,
        tuple(response_slots),
        config,
    )
    # RESPONSE_BASIS_GUARD: retained-marker control removes this runtime predicate.
    if basis.model_copy(update={"replays": ()}).model_dump(mode="json") != expected.model_dump(
        mode="json"
    ):
        raise ValueError("response basis differs from expected source/axes/units/config")
    if typed_payload["moment_names"] != list(expected.moment_names) or typed_payload[
        "parameter_names"
    ] != list(expected.parameter_names):
        raise ValueError("response matrix axis order differs from its basis")
    expected_inputs = [item.model_dump(mode="json") for item in _response_basis_inputs(basis)]
    actual_inputs = [item.model_dump(mode="json") for item in store.get_manifest(matrix_ref).inputs]
    if sorted(actual_inputs, key=lambda item: item["role"]) != sorted(
        expected_inputs, key=lambda item: item["role"]
    ):
        raise ValueError("response matrix manifest input roster differs from its basis")
    seeds = _replicate_seeds(config)
    evaluations = [(dict(parameter_center), seed) for seed in seeds]
    steps = {}
    for index, name in enumerate(expected.parameter_names):
        step = config.finite_diff_rel_step * max(abs(parameter_center[name]), 1.0)
        steps[name] = step
        plus_parameters, minus_parameters = dict(parameter_center), dict(parameter_center)
        plus_parameters[name] += step
        minus_parameters[name] -= step
        minus_seeds = (
            seeds
            if config.use_common_random_numbers
            else tuple(
                (config.seed or 0) + 100_000 * (index + 1) + offset for offset in range(len(seeds))
            )
        )
        evaluations.extend((plus_parameters, seed) for seed in seeds)
        evaluations.extend((minus_parameters, seed) for seed in minus_seeds)
    if len(evaluations) != len(basis.replays) or typed_payload["finite_diff_steps"] != steps:
        raise ValueError("response finite-difference evaluation roster mismatch")
    replay_sources = []
    for record, (theta, seed) in zip(basis.replays, evaluations, strict=True):
        if record.theta != theta or record.seed != seed:
            raise ValueError("response replay parameter/seed roster mismatch")
        if _response_identity(store, record.result.ref).model_dump(
            mode="json"
        ) != record.result.model_dump(mode="json") or _response_identity(
            store, record.override.ref
        ).model_dump(mode="json") != record.override.model_dump(mode="json"):
            raise ValueError("response replay content/manifest identity mismatch")
        if _response_identity(store, record.request.ref).model_dump(
            mode="json"
        ) != record.request.model_dump(mode="json"):
            raise ValueError("response replay request identity mismatch")
        request = ExecuteRequest.model_validate(load_core_json_artifact(store, record.request.ref))
        expected_request = _execution_replay_request(
            source_request,
            parameter_override_bundle_ref=ParameterOverrideBundleRef.model_validate(
                record.override.ref.model_dump(mode="python")
            ),
            seed=seed,
            return_selected_profile=source_mode == "single_step_basis",
        )
        if request.model_dump(mode="json") != expected_request.model_dump(mode="json"):
            raise ValueError("response replay request/config differs from its declared basis")
        source_override_ref = source_request.parameter_override_bundle_ref
        source_override_identity = expected.source_inputs.get("source.parameter_override_bundle")
        if source_override_ref is None:
            if source_override_identity is not None:
                raise ValueError("response basis has an unrequested source override edge")
            source_override_bundle = None
            expected_original_override_input: list[InputRef] = []
        else:
            if source_override_identity is None or source_override_identity.ref.model_dump(
                mode="json"
            ) != source_override_ref.model_dump(mode="json"):
                raise ValueError("response basis source override differs from the admitted request")
            source_override_bundle = _source_parameter_override_bundle(store, source_override_ref)
            expected_original_override_input = [
                input_ref_from_artifact_ref(
                    source_override_ref,
                    role="input.original_parameter_override_bundle_ref",
                )
            ]
        override = _load_model(store, record.override.ref, ParameterOverrideBundle)
        expected_overrides = _merge_parameter_override_maps(
            {} if source_override_bundle is None else source_override_bundle.overrides,
            _flat_theta_parameter_overrides(theta),
        )
        if override.overrides != expected_overrides:
            raise ValueError(
                "response replay override differs from the merged source/finite-difference map"
            )
        expected_sources = (
            {}
            if source_override_bundle is None
            else {
                node_id: list(values) for node_id, values in source_override_bundle.sources.items()
            }
        )
        for node_id in (name.rpartition(".")[0] for name in theta):
            node_sources = expected_sources.setdefault(node_id, [])
            if "identifiability_diagnostic" not in node_sources:
                node_sources.append("identifiability_diagnostic")
        expected_notes = (
            [] if source_override_bundle is None else list(source_override_bundle.notes)
        )
        expected_notes.append("aggregate_moment_identifiability_replay")
        if override.sources != expected_sources or override.notes != expected_notes:
            raise ValueError(
                "response replay override provenance differs from the source/varied map"
            )
        override_manifest = store.get_manifest(record.override.ref)
        if override_manifest.inputs != expected_original_override_input:
            raise ValueError(
                "response replay override lineage differs from its exact source override"
            )
        manifest = store.get_manifest(record.result.ref)
        replay_context = _require_execution_replay_result(
            store,
            SimulationResultRef.model_validate(record.result.ref.model_dump(mode="python")),
            request=request,
            expected_mode=source_mode,
        )
        raw_replay = _load_model(store, record.result.ref, SimulationResult)
        if raw_replay.model_dump(mode="json") != replay_context.simulation_result.model_dump(
            mode="json"
        ):
            raise ValueError("response replay differs from its admitted Foundry result")
        replay = _response_replay(store, record.result.ref)
        expected_basis_ref = replay_context.basis_ref
        output_roles = {"metrics", "state_delta", "state_snapshot"}
        replay_owned_roles = output_roles | {"parameter_override_bundle", "execution_input_basis"}
        required = {
            item.role: _response_input_ref(store, item)
            for item in store.get_manifest(source_ref).inputs
            if item.role not in replay_owned_roles
        }
        required["parameter_override_bundle"] = record.override.ref
        if expected_basis_ref is not None:
            required["execution_input_basis"] = expected_basis_ref
        if len(manifest.inputs) != len(required) + len(output_roles):
            raise ValueError("response replay lineage mismatch: input roster")
        if feedback_ref is not None:
            required["input.feedback_config_ref"] = feedback_ref
        for role, ref in required.items():
            matches = [item for item in manifest.inputs if item.role == role]
            if matches != [input_ref_from_artifact_ref(ref, role=role)]:
                raise ValueError(f"response replay lineage mismatch: {role}")
        if replay.exec_plan_ref != source.exec_plan_ref:
            raise ValueError("response replay has a different execution plan")
        for role, output_ref in (
            ("metrics", replay.metrics_ref),
            ("state_snapshot", replay.state_snapshot_ref),
        ):
            if output_ref is None or [item for item in manifest.inputs if item.role == role] != [
                input_ref_from_artifact_ref(output_ref, role=role)
            ]:
                raise ValueError(f"response replay lineage mismatch: {role}")
        if len([item for item in manifest.inputs if item.role == "state_delta"]) != 1:
            raise ValueError("response replay lineage mismatch: state_delta")
        replay_sources.append(replay)
    # Validate the admitted initial state through the maintained reader only
    # after every source/replay leaf, basis and roster has passed.
    from polisyos.foundry.execute.executor import load_state_snapshot

    load_state_snapshot(store, snapshot_ref=expected.source_inputs["bound_state"].ref)
    replay_values_by_record = []
    for replay in replay_sources:
        state_values = _response_state_values(
            store, replay, expected.state_paths, expected.aggregate_bindings
        )
        replay_values_by_record.append([state_values[name] for name in expected.moment_names])
    samples = np.asarray(replay_values_by_record, dtype=float)
    n = len(seeds)
    jacobian = np.empty((len(expected.moment_names), len(expected.parameter_names)))
    offset = n
    for index, name in enumerate(expected.parameter_names):
        plus_samples = samples[offset : offset + n]
        minus_samples = samples[offset + n : offset + 2 * n]
        jacobian[:, index] = (plus_samples.mean(axis=0) - minus_samples.mean(axis=0)) / (
            2 * steps[name]
        )
        offset += 2 * n
    weighting, _ = _weighting_matrix(samples[:n], config.ridge)
    fisher = jacobian.T @ weighting @ jacobian
    fisher = 0.5 * (fisher + fisher.T)
    if not np.array_equal(
        np.asarray(typed_payload["weighting_matrix"], dtype=float), weighting
    ) or not np.array_equal(np.asarray(typed_payload["fisher_information"], dtype=float), fisher):
        raise ValueError("response weighting/Fisher matrix differs from persisted states")
    if not np.array_equal(np.asarray(typed_payload["jacobian"], dtype=float), jacobian):
        raise ValueError("response matrix differs from persisted-state finite differences")
    return typed_payload


def _selected_response_input_ref(
    store: FileSystemCAS,
    *,
    manifest: Any,
    role: str,
    expected_kind: str,
    ref_type: type[ArtifactRef],
) -> ArtifactRef:
    """Resolve one exact selected-profile edge of a response-bearing artifact."""
    matches = [item for item in manifest.inputs if item.role == role]
    if len(matches) != 1:
        raise ValueError(f"response lineage must bind exactly one {role} input")
    item = matches[0]
    if item.manifest_profile_sha256 is None:
        raise ValueError(f"response lineage {role} input must select its manifest profile")
    resolved = _response_input_ref(store, item)
    if resolved.kind != expected_kind or resolved.media_type != "application/json":
        raise ValueError(f"response lineage {role} input has the wrong artifact kind")
    return ref_type.model_validate(resolved.model_dump(mode="python"))


def load_execute_response_basis_candidate(
    store: FileSystemCAS,
    selected_simulation_result_ref: SimulationResultRef,
) -> ExecuteResponseBasisCandidate:
    """Load and revalidate a selected execute-backed response candidate.

    Args:
        store: CAS containing the selected simulation and diagnostic artifacts.
        selected_simulation_result_ref: Exact selected SimulationResult view whose
            diagnostic edge identifies the response to revalidate.

    Returns:
        A candidate-grade local response bound to its selected persisted states.

    Raises:
        ValueError: If a selected artifact, manifest edge, or replay does not
            satisfy the response-basis contract.
        ArtifactIntegrityError: If selected CAS content fails integrity checks.

    The result deliberately does not establish an external measurement law,
    causal interpretation, or downstream eligibility. Output-to-moment selection
    and external parameter/unit relationships remain consumer declarations.
    """
    from polisyos.core.artifacts import load_core_json_artifact

    selected_ref = _selected_simulation_result_ref(store, selected_simulation_result_ref)
    if selected_ref.manifest_profile_sha256 is None:
        raise ValueError("response-bearing simulation result must select its manifest profile")
    selected_result = _load_model(store, selected_ref, SimulationResult)
    diagnostic_payload_ref = selected_result.identifiability_diagnostic_ref
    if diagnostic_payload_ref is None:
        raise ValueError("selected simulation result has no identifiability diagnostic")

    selected_manifest = store.get_manifest(selected_ref)
    source_ref = _selected_response_input_ref(
        store,
        manifest=selected_manifest,
        role="artifact.simulation_result_ref",
        expected_kind=SimulationResult.ARTIFACT_KIND,
        ref_type=SimulationResultRef,
    )
    diagnostic_ref = _selected_response_input_ref(
        store,
        manifest=selected_manifest,
        role="artifact.identifiability_diagnostic_ref",
        expected_kind=IdentifiabilityDiagnosticResult.ARTIFACT_KIND,
        ref_type=IdentifiabilityDiagnosticRef,
    )
    if (
        diagnostic_payload_ref.artifact_id != diagnostic_ref.artifact_id
        or diagnostic_payload_ref.manifest_profile_sha256 != diagnostic_ref.manifest_profile_sha256
    ):
        raise ValueError("selected result diagnostic payload differs from its exact input edge")

    diagnostic = _require_diagnostic_simulation_lineage(
        store,
        diagnostic_ref=diagnostic_ref,
        simulation_result_ref=source_ref,
    )
    selected_diagnostic_ref = diagnostic.diagnostic_ref
    if selected_diagnostic_ref is None or diagnostic.sensitivity_matrix_ref is None:
        raise ValueError("selected diagnostic has no persisted sensitivity matrix")
    diagnostic_manifest = store.get_manifest(selected_diagnostic_ref)
    matrix_ref = _selected_response_input_ref(
        store,
        manifest=diagnostic_manifest,
        role="artifact.sensitivity_matrix_ref",
        expected_kind="foundry.identifiability_sensitivity_matrix",
        ref_type=ArtifactRef,
    )
    matrix_payload_ref = diagnostic.sensitivity_matrix_ref
    if (
        matrix_payload_ref.artifact_id != matrix_ref.artifact_id
        or matrix_payload_ref.manifest_profile_sha256 != matrix_ref.manifest_profile_sha256
    ):
        raise ValueError("diagnostic matrix payload differs from its exact input edge")
    matrix_manifest = store.get_manifest(matrix_ref)
    if matrix_manifest.artifact_schema != SchemaInfo(
        name="polisyos.core.IdentifiabilitySensitivityMatrix",
        version="1.0",
    ):
        raise ValueError("selected sensitivity matrix has an unsupported schema")
    matrix_payload = load_core_json_artifact(store, matrix_ref)
    if not isinstance(matrix_payload, dict) or matrix_payload.get("schema_version") != "1.0":
        raise ValueError("selected sensitivity matrix payload is invalid")
    response_basis = _ResponseBasis.model_validate(matrix_payload.get("response_basis"))

    verified_payload = _load_execute_response_matrix(
        store,
        matrix_ref,
        source_ref=source_ref,
        response_slots={
            name: response_basis.response_slots[name] for name in response_basis.moment_names
        },
        parameter_center={
            name: response_basis.center[name] for name in response_basis.parameter_names
        },
        config=response_basis.config,
    )
    if diagnostic.parameter_names != response_basis.parameter_names:
        raise ValueError("diagnostic parameter axis differs from its execute response basis")

    seeds = _replicate_seeds(response_basis.config)
    center_replays = response_basis.replays[: len(seeds)]
    if len(center_replays) != len(seeds):
        raise ValueError("execute response basis has no complete center replay")
    center_rows: list[list[float]] = []
    for replay, seed in zip(center_replays, seeds, strict=True):
        if replay.theta != response_basis.center or replay.seed != seed:
            raise ValueError("execute response basis center replay roster is invalid")
        replay_result = _response_replay(store, replay.result.ref)
        values = _response_state_values(
            store,
            replay_result,
            response_basis.state_paths,
            response_basis.aggregate_bindings,
        )
        center_rows.append([values[name] for name in response_basis.moment_names])
    actual_fitted_moments = _vector_to_mapping(
        response_basis.moment_names,
        np.mean(np.asarray(center_rows, dtype=float), axis=0),
    )
    if diagnostic.fitted_moments != actual_fitted_moments:
        raise ValueError("diagnostic fitted moments differ from its persisted center replays")

    return ExecuteResponseBasisCandidate(
        selected_simulation_result_ref=selected_ref,
        source_simulation_result_ref=source_ref,
        source_inputs=response_basis.source_inputs,
        response_profile=response_basis.profile,
        diagnostic_ref=selected_diagnostic_ref,
        sensitivity_matrix_ref=matrix_ref,
        diagnostic_status=diagnostic.status,
        parameter_names=response_basis.parameter_names,
        moment_names=response_basis.moment_names,
        jacobian=tuple(
            tuple(float(value) for value in row) for row in verified_payload["jacobian"]
        ),
        parameter_units=response_basis.parameter_units,
        parameter_unit_ids=response_basis.parameter_unit_ids,
        parameter_spec_sha256=response_basis.parameter_spec_sha256,
        mechanism_registry_sha256=response_basis.mechanism_registry_sha256,
        moment_units=response_basis.moment_units,
        moment_unit_ids=response_basis.moment_unit_ids,
        response_slots=response_basis.response_slots,
        state_paths=response_basis.state_paths,
        aggregate_bindings=response_basis.aggregate_bindings,
        parameter_center=response_basis.center,
        fitted_moments=actual_fitted_moments,
    )
