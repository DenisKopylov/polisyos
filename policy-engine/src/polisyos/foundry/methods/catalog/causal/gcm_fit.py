"""Public causal gcm fit module API."""

from __future__ import annotations

import hashlib
import math
from collections.abc import Mapping
from typing import Any, ClassVar, Literal

import numpy as np

from polisyos.core.observability import DeterminismTier
from polisyos.foundry.methods.base import (
    ComplexityClass,
    ComputeBackend,
    FidelityLevel,
    MethodMetadata,
    MethodSignature,
    ParameterSpec,
    SlotSpec,
    SlotType,
    Unit,
    foundry_method,
)
from polisyos.foundry.methods.catalog.causal._graph_projection import pag_to_dag_projection
from polisyos.foundry.methods.catalog.causal.protocols import SCMFitData
from polisyos.ir import (
    ArtifactRefModel,
    ArtifactStore,
    CausalGraphModelRef,
    InputRef,
    StructuralCausalModelSpecRef,
    get_json_artifact_with_bytes,
)
from polisyos.ir.analytics.causal_graph import (
    CausalGraphModel,
    GraphProjectionStatus,
    GraphType,
    expand_temporal_graph,
    graph_content_sha256,
    graph_projection_disposition,
    load_causal_graph_model,
    persist_causal_graph_model,
)
from polisyos.ir.analytics.structural_causal_model import (
    MechanismFamily,
    MechanismSource,
    NodeMechanism,
    SCMFitProvenance,
    SCMTrainingRows,
    StructuralCausalModelSpec,
    load_structural_causal_model_spec,
    persist_structural_causal_model_spec,
)


class _SelectedGCMGraphRefusal(ValueError):
    """Keep the ValueError boundary while exposing a typed graph-refusal reason."""

    reason_code: ClassVar[Literal["graph_not_declared_static_dag"]] = (
        "graph_not_declared_static_dag"
    )


def _manifest_input_identities(manifest: object) -> list[tuple[str, str, str | None]]:
    """Read selected lineage from typed or mapping-compatible store manifests."""
    inputs = (
        manifest.get("inputs")
        if isinstance(manifest, Mapping)
        else getattr(manifest, "inputs", None)
    )
    if not isinstance(inputs, (list, tuple)):
        raise ValueError("selected artifact manifest has invalid input lineage")
    identities: list[tuple[str, str, str | None]] = []
    for item in inputs:
        if isinstance(item, Mapping):
            role = item.get("role")
            artifact_id = item.get("artifact_id")
            profile = item.get("manifest_profile_sha256")
        else:
            role = getattr(item, "role", None)
            artifact_id = getattr(item, "artifact_id", None)
            profile = getattr(item, "manifest_profile_sha256", None)
        if (
            not isinstance(role, str)
            or artifact_id is None
            or not (profile is None or isinstance(profile, str))
        ):
            raise ValueError("selected artifact manifest has invalid input identity")
        identities.append((role, str(artifact_id), profile))
    return identities


def temporal_fit_data_from_observations(
    store: ArtifactStore,
    *,
    expanded_graph_ref: CausalGraphModelRef,
    observations_ref: ArtifactRefModel,
) -> SCMFitData:
    """Align a selected temporal observation corpus to a finite expanded DAG.

    The JSON corpus declares ``schema_version='1.0'``, ``source_graph_ref``,
    ``time_unit``, and ``rows`` containing ``trajectory_id``, ``variable``,
    integer ``step`` and finite ``value``.  Each trajectory is one fit row;
    every selected graph coordinate must be explicitly observed.  The time and
    graph claims remain declared model inputs, not established causal authority.

    Args:
        store: IR artifact store for exact selected graph and observation reads.
        expanded_graph_ref: Selected finite expanded graph artifact.
        observations_ref: Selected JSON observation artifact.

    Returns:
        Existing SCM fit input with an aligned matrix and persisted graph binding.

    Raises:
        ValueError: Input source, unit, mapping, rows, or boundary is inconsistent.
    """
    return _temporal_fit_data_from_observations(
        store,
        expanded_graph_ref=expanded_graph_ref,
        observations_ref=observations_ref,
        selected_bound_ref=None,
    )


def _temporal_fit_data_from_observations(
    store: ArtifactStore,
    *,
    expanded_graph_ref: CausalGraphModelRef,
    observations_ref: ArtifactRefModel,
    selected_bound_ref: CausalGraphModelRef | None,
) -> SCMFitData:
    """Prepare or verify an exact graph/data binding without extra writes on read."""
    graph_ref = CausalGraphModelRef.from_selected_write(dict(expanded_graph_ref))
    data_ref = ArtifactRefModel.from_selected_write(dict(observations_ref))
    if data_ref.media_type != "application/json":
        raise ValueError("temporal observations require a selected JSON artifact")
    graph = load_causal_graph_model(store, graph_ref)
    expansion = graph.metadata.get("temporal_expansion")
    if (
        not isinstance(expansion, Mapping)
        or expansion.get("profile") != "finite_directed_temporal_v1"
    ):
        raise ValueError("temporal fit requires a selected finite expansion")
    try:
        source_ref = CausalGraphModelRef.from_selected_write(dict(expansion["source_graph_ref"]))
        expected = expand_temporal_graph(
            store,
            source_ref,
            query_coordinates=expansion["query_coordinates"],
            start_step=expansion["start_step"],
            end_step=expansion["end_step"],
            boundary_coordinates=expansion["boundary_coordinates"],
            lag_unit=expansion["lag_unit"],
            time_unit=expansion["time_unit"],
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("temporal expansion binding is invalid") from exc
    if graph_content_sha256(graph) != graph_content_sha256(expected):
        raise ValueError("temporal expansion differs from its selected source and mapping")

    # This owner resolves the selected manifest, verifies its content and
    # canonical profile, and decodes tagged finite numeric values.
    payload, payload_bytes = get_json_artifact_with_bytes(store, data_ref)
    if (
        not isinstance(payload, dict)
        or set(payload) != {"schema_version", "source_graph_ref", "time_unit", "rows"}
        or payload["schema_version"] != "1.0"
    ):
        raise ValueError("temporal observation corpus has an unsupported shape or version")
    try:
        declared_source = CausalGraphModelRef.from_selected_write(dict(payload["source_graph_ref"]))
    except (TypeError, ValueError) as exc:
        raise ValueError("temporal observations require their selected source graph") from exc
    if declared_source != source_ref:
        raise ValueError("temporal observations bind a different source graph")
    if payload["time_unit"] != expansion["time_unit"]:
        raise ValueError("temporal observations and expansion use different time units")
    rows = payload["rows"]
    if not isinstance(rows, list):
        raise ValueError("temporal observations require a list of rows")
    coordinates = expansion["coordinates"]
    coordinate_nodes = {(entry["variable"], entry["step"]): entry["node"] for entry in coordinates}
    required = set(coordinate_nodes)
    observed: dict[tuple[str, str, int], float] = {}
    trajectory_ids: set[str] = set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"trajectory_id", "variable", "step", "value"}:
            raise ValueError("temporal observation row has an unsupported shape")
        trajectory, variable, step, value = (
            row["trajectory_id"],
            row["variable"],
            row["step"],
            row["value"],
        )
        if (
            type(trajectory) is not str
            or not trajectory.strip()
            or type(variable) is not str
            or not variable.strip()
            or type(step) is not int
            or type(value) not in (int, float)
            or not math.isfinite(value)
        ):
            raise ValueError("temporal observation row has invalid identity, step, or value")
        key = (trajectory, variable, step)
        if key in observed:
            raise ValueError("temporal observations contain a duplicate trajectory coordinate")
        observed[key] = float(value)
        if (variable, step) in required:
            trajectory_ids.add(trajectory)
    ordered_trajectories = sorted(trajectory_ids)
    if len(ordered_trajectories) < 2:
        raise ValueError("temporal fit requires at least two complete trajectories")
    ordered_coordinates = [(entry["variable"], entry["step"]) for entry in coordinates]
    matrix: list[list[float]] = []
    for trajectory in ordered_trajectories:
        try:
            matrix.append(
                [observed[(trajectory, variable, step)] for variable, step in ordered_coordinates]
            )
        except KeyError as exc:
            raise ValueError(
                f"temporal trajectory is missing a required coordinate: {exc.args[0]}"
            ) from exc

    observation_binding = {
        "profile": "aligned_discrete_trajectories_v1",
        "expanded_graph_ref": graph_ref.model_dump(mode="json"),
        "observations_ref": data_ref.model_dump(mode="json"),
        "observations_sha256": hashlib.sha256(payload_bytes).hexdigest(),
        "time_unit": payload["time_unit"],
        "time_basis": "source_declared_discrete_steps",
        "trajectory_ids": ordered_trajectories,
    }
    metadata = {**dict(graph.metadata), "temporal_observation_binding": observation_binding}
    bound_graph = CausalGraphModel.model_validate(
        {**graph.model_dump(mode="python"), "metadata": metadata}
    )
    if selected_bound_ref is None:
        bound_ref = persist_causal_graph_model(
            store,
            bound_graph,
            inputs=[
                InputRef(
                    artifact_id=graph_ref.artifact_id,
                    role="temporal_expansion",
                    manifest_profile_sha256=graph_ref.manifest_profile_sha256,
                ),
                InputRef(
                    artifact_id=data_ref.artifact_id,
                    role="temporal_observations",
                    manifest_profile_sha256=data_ref.manifest_profile_sha256,
                ),
            ],
            return_selected_profile=True,
        )
    else:
        bound_ref = CausalGraphModelRef.from_selected_write(dict(selected_bound_ref))
        existing = load_causal_graph_model(store, bound_ref)
        if graph_content_sha256(existing) != graph_content_sha256(bound_graph):
            raise ValueError("selected temporal graph differs from its observation binding")
        actual = _manifest_input_identities(store.get_manifest(bound_ref))
        actual_inputs = set(actual)
        expected_inputs = {
            ("temporal_expansion", str(graph_ref.artifact_id), graph_ref.manifest_profile_sha256),
            ("temporal_observations", str(data_ref.artifact_id), data_ref.manifest_profile_sha256),
        }
        if len(actual) != len(expected_inputs) or actual_inputs != expected_inputs:
            raise ValueError("selected temporal graph manifest has foreign or missing inputs")
    return SCMFitData(
        data=np.asarray(matrix, dtype=float),
        column_names=[entry["node"] for entry in coordinates],
        graph=bound_graph,
        graph_ref=str(bound_ref.artifact_id),
        metadata={
            "temporal_observation_binding": observation_binding,
            "temporal_bound_graph_ref": bound_ref.model_dump(mode="json"),
        },
    )


def persist_temporal_scm_fit(
    store: ArtifactStore,
    *,
    fit_data: SCMFitData,
    scm_spec: StructuralCausalModelSpec,
) -> StructuralCausalModelSpecRef:
    """Persist the native temporal fit with exact selected graph/data lineage.

    Args:
        store: Artifact store holding the selected input graph and data.
        fit_data: The temporal adapter's aligned fit input.
        scm_spec: The native hybrid SCM produced from that input.

    Returns:
        A selected SCM reference whose manifest names the bound graph profile.

    Raises:
        ValueError: The selected source, data or fitted model is inconsistent.
    """
    try:
        bound_ref = CausalGraphModelRef.from_selected_write(
            dict(fit_data.metadata["temporal_bound_graph_ref"])
        )
        binding = fit_data.metadata["temporal_observation_binding"]
        reconstructed = _temporal_fit_data_from_observations(
            store,
            expanded_graph_ref=CausalGraphModelRef.from_selected_write(
                dict(binding["expanded_graph_ref"])
            ),
            observations_ref=ArtifactRefModel.from_selected_write(
                dict(binding["observations_ref"])
            ),
            selected_bound_ref=bound_ref,
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("temporal fit input has an invalid selected source binding") from exc
    if (
        fit_data.graph != reconstructed.graph
        or fit_data.column_names != reconstructed.column_names
        or fit_data.graph_ref != reconstructed.graph_ref
        or not np.array_equal(fit_data.data, reconstructed.data)
    ):
        raise ValueError("temporal fit input differs from its selected observation rows")
    expected = HybridSCMFit.pure_step(reconstructed, {"fit_backend": "native_hybrid"})["scm_spec"]
    if expected.model_dump(mode="json") != scm_spec.model_dump(mode="json"):
        raise ValueError("temporal SCM differs from its selected source-row native fit")
    return persist_structural_causal_model_spec(
        store,
        scm_spec,
        inputs=[
            InputRef(
                artifact_id=bound_ref.artifact_id,
                role="temporal_bound_graph",
                manifest_profile_sha256=bound_ref.manifest_profile_sha256,
            )
        ],
    )


def _load_dowhy_gcm_dependencies() -> Any:
    from dowhy import gcm

    return gcm


def _pag_to_dag_projection(graph: CausalGraphModel) -> tuple[CausalGraphModel, list[str]]:
    """
    Backward-compatible alias kept for tests/importers.

    Use `pag_to_dag_projection()` directly in new code.
    """
    return pag_to_dag_projection(graph)


def _parents_by_node(graph: CausalGraphModel) -> dict[str, list[str]]:
    parents: dict[str, list[str]] = {node: [] for node in graph.nodes}
    for edge in graph.edges:
        if edge.lag not in (None, 0):
            continue
        parent_list = parents.setdefault(edge.dst, [])
        # Parallel graph occurrences carry separate provenance, but an SCM
        # mechanism has one coefficient and one data column per variable.
        if edge.src not in parent_list:
            parent_list.append(edge.src)
    return parents


def _fit_linear_ols(y: np.ndarray, x: np.ndarray, parent_names: list[str]) -> dict[str, Any]:
    design = np.column_stack([np.ones(y.shape[0]), x])
    coeff = np.linalg.lstsq(design, y, rcond=None)[0]
    fitted = design @ coeff
    residual = y - fitted
    noise_std = float(np.std(residual))
    return {
        "intercept": float(coeff[0]),
        "coefficients": {name: float(coeff[i + 1]) for i, name in enumerate(parent_names)},
        "noise_std": noise_std,
        "design_rank": int(np.linalg.matrix_rank(design)),
        "fit_mode": "ols",
    }


def _fit_additive_noise_poly(
    y: np.ndarray,
    x: np.ndarray,
    parent_names: list[str],
    *,
    degree: int = 2,
) -> dict[str, Any]:
    """Fit an additive-noise model Y = f(pa_Y) + U using polynomial regression.

    Stores both the linear (OLS) params (for backward-compatible prediction via
    ``_linear_predict``) and the higher-degree polynomial coefficients.  The
    linear params serve as a first-order approximation; downstream abduction
    uses the residual U = Y − f_poly(pa_Y) for a better noise estimate.

    Parameters
    ----------
    y:
        1-D outcome array.
    x:
        2-D parent data array of shape (n_obs, n_parents).
    parent_names:
        Ordered list of parent variable names matching columns of *x*.
    degree:
        Polynomial degree for the non-linear f().  Default 2 (quadratic).

    Returns
    -------
    dict
        ``family_params`` payload compatible with
        :class:`~polisyos.ir.analytics.structural_causal_model.MechanismFamily.ADDITIVE_NOISE`.
    """
    n_parents = x.shape[1] if x.ndim == 2 else 0

    # --- Linear baseline (always computed, used as fallback) -----------------
    ols_params = _fit_linear_ols(y, x, parent_names)

    if n_parents == 0 or degree <= 1:
        # No parents or linear-only: degenerate additive noise == OLS
        return {**ols_params, "fit_mode": "additive_noise_linear"}

    # --- Polynomial design matrix -------------------------------------------
    # For simplicity: degree-d Vandermonde expansion of each parent separately,
    # then concatenate (no cross-terms).  This keeps the design interpretable
    # and serialisable as plain lists.
    poly_cols: list[np.ndarray] = [np.ones(y.shape[0])]
    poly_feature_names: list[str] = ["__intercept__"]
    for i, name in enumerate(parent_names):
        col = x[:, i]
        for d in range(1, degree + 1):
            poly_cols.append(col**d)
            poly_feature_names.append(f"{name}^{d}")
    design_poly = np.column_stack(poly_cols)

    try:
        coeff_poly = np.linalg.lstsq(design_poly, y, rcond=None)[0]
    except np.linalg.LinAlgError:
        # Degenerate: fall back to linear OLS
        return {**ols_params, "fit_mode": "additive_noise_linear"}

    fitted_poly = design_poly @ coeff_poly
    residual_poly = y - fitted_poly
    noise_std_poly = float(np.std(residual_poly))

    return {
        # Linear params kept for backward-compatible _linear_predict calls
        "intercept": float(ols_params["intercept"]),
        "coefficients": ols_params["coefficients"],
        "noise_std": noise_std_poly,  # poly residual std (better for abduction)
        "design_rank": int(np.linalg.matrix_rank(design_poly)),
        "fit_mode": "additive_noise_poly",
        # Polynomial coefficients for exact residual computation
        "poly_degree": int(degree),
        "poly_coefficients": {
            name: float(coeff_poly[idx]) for idx, name in enumerate(poly_feature_names)
        },
    }


def _empirical_params(y: np.ndarray) -> dict[str, Any]:
    return {
        "mean": float(np.mean(y)),
        "std": float(np.std(y)),
        "n_samples": int(y.shape[0]),
    }


def _bayesian_linear_gaussian(
    *,
    y: np.ndarray,
    x: np.ndarray,
    parent_names: list[str],
    prior_spec: Mapping[str, Mapping[str, float]],
    ridge: float = 1e-6,
) -> dict[str, Any]:
    design = np.column_stack([np.ones(y.shape[0]), x])
    names = ["__intercept__", *parent_names]

    prior_mean = np.zeros(len(names), dtype=float)
    prior_std = np.full(len(names), 10.0, dtype=float)
    for idx, name in enumerate(names):
        stats = prior_spec.get(name)
        if stats is None:
            continue
        raw_mean = float(stats.get("mean", 0.0))
        raw_std = float(stats.get("std", 10.0))
        if not np.isfinite(raw_mean):
            raise ValueError(f"prior mean for '{name}' is non-finite")
        if not np.isfinite(raw_std) or raw_std <= 0.0:
            raise ValueError(f"prior std for '{name}' must be > 0")
        prior_mean[idx] = raw_mean
        prior_std[idx] = raw_std

    ols = np.linalg.lstsq(design, y, rcond=None)[0]
    residual = y - design @ ols
    sigma2 = float(np.var(residual))
    if not np.isfinite(sigma2) or sigma2 <= 0.0:
        sigma2 = 1.0

    prior_precision = np.diag(1.0 / (prior_std**2))
    posterior_precision = (
        prior_precision + (design.T @ design) / sigma2 + ridge * np.eye(len(names))
    )
    posterior_cov = np.linalg.inv(posterior_precision)
    posterior_mean = posterior_cov @ (prior_precision @ prior_mean + (design.T @ y) / sigma2)
    posterior_std = np.sqrt(np.diag(posterior_cov))
    fit_residual = y - design @ posterior_mean

    return {
        "posterior_mean": {name: float(posterior_mean[idx]) for idx, name in enumerate(names)},
        "posterior_std": {name: float(posterior_std[idx]) for idx, name in enumerate(names)},
        "noise_std": float(np.std(fit_residual)),
        "design_rank": int(np.linalg.matrix_rank(design)),
        "bayes_mode": "linear_gaussian_closed_form",
    }


def _compute_sensitivity_to_latent(
    *,
    variable: str,
    parents: list[str],
    latent_vars: set[str],
    data: np.ndarray,
    column_index: dict[str, int],
) -> float | None:
    latent_parents = [
        parent for parent in parents if parent in latent_vars or parent.startswith("U_")
    ]
    if not latent_parents:
        return None
    if variable not in column_index:
        return 1.0

    y = data[:, column_index[variable]]
    target_std = float(np.std(y))
    if target_std <= 1e-12:
        return 0.0

    observed_parents = [
        parent for parent in parents if parent not in latent_parents and parent in column_index
    ]
    if observed_parents:
        x = data[:, [column_index[parent] for parent in observed_parents]]
        design = np.column_stack([np.ones(y.shape[0]), x])
        coeff = np.linalg.lstsq(design, y, rcond=None)[0]
        residual = y - design @ coeff
    else:
        residual = y - np.mean(y)

    sensitivity = float(np.std(residual) / (target_std + 1e-12))
    if not np.isfinite(sensitivity):
        return 1.0
    return float(np.clip(sensitivity, 0.0, 1.0))


def _fit_method_from_summary(summary: Mapping[str, int]) -> str:
    if (
        summary.get(MechanismSource.HYBRID.value, 0) == 0
        and summary.get(MechanismSource.LITERATURE_PRIOR.value, 0) == 0
        and summary.get(MechanismSource.DEFAULT.value, 0) == 0
    ):
        return "gcm"
    return "hybrid"


def _gcm_number(value: Any) -> float:
    """Require an actual finite JSON number before interpreting a GCM export."""
    if type(value) not in {int, float}:
        raise ValueError("GCM numerical exports require finite JSON numbers, not coercible values")
    try:
        number = float(value)
    except OverflowError as exc:
        raise ValueError("GCM numerical export is outside finite floating-point range") from exc
    if not np.isfinite(number):
        raise ValueError("GCM numerical exports must be finite")
    return number


def _gcm_vector(value: Any) -> np.ndarray:
    if not isinstance(value, list):
        raise ValueError("GCM numerical export vector must be a JSON array")
    return np.asarray([_gcm_number(item) for item in value], dtype=float)


def _gcm_spec_from_worker(
    payload: SCMFitData,
    response: Mapping[str, Any],
    model: Mapping[str, Any],
    *,
    seed: int,
    resample_indices: list[int] | None = None,
) -> StructuralCausalModelSpec:
    """Validate exported fitted mechanisms against the bound parent rows."""
    data = np.asarray(payload.data, dtype=float)
    graph = payload.graph
    parents = _parents_by_node(graph)
    if set(model) - {"bootstrap_models"} != {"mechanisms", "fit_function", "row_ids"}:
        raise ValueError("unexpected GCM fitted model fields")
    if model["fit_function"] != "dowhy.gcm.fit":
        raise ValueError("selected GCM model must be produced by dowhy.gcm.fit")
    source = response["source"]
    source_ref = source["artifact_ref"]
    row_ids = [f"{source_ref['artifact_id']}:{i}" for i in range(len(data))]
    selected = resample_indices if resample_indices is not None else list(range(len(data)))
    selected_ids = [row_ids[i] for i in selected]
    if model["row_ids"] != selected_ids:
        raise ValueError("GCM fitted rows differ from the bound source row identities")
    fitted = model["mechanisms"]
    if not isinstance(fitted, Mapping) or set(fitted) != set(graph.nodes):
        raise ValueError("GCM fitted mechanisms must cover the exact declared graph")
    mechanisms: list[NodeMechanism] = []
    columns = {name: i for i, name in enumerate(payload.column_names)}
    frame = data[selected]
    for node in graph.nodes:
        result = fitted[node]
        expected_parents = sorted(parents[node])
        if not isinstance(result, Mapping) or result.get("parents") != expected_parents:
            raise ValueError(f"GCM parent binding mismatch for {node}")
        y = frame[:, columns[node]]
        if not expected_parents:
            if (
                set(result) != {"parents", "family", "observed_samples"}
                or result["family"] != "empirical"
            ):
                raise ValueError(f"unsupported GCM root mechanism for {node}")
            observed = _gcm_vector(result["observed_samples"])
            if observed.shape != y.shape or not np.array_equal(observed, y):
                raise ValueError(f"GCM root samples differ from source rows for {node}")
            family = MechanismFamily.EMPIRICAL
            params = {
                **_empirical_params(y),
                "observed_samples": observed.tolist(),
                "observed_samples_source": source_ref["artifact_id"],
                "observed_sample_alignment": "source_row_ids",
                "observed_row_ids": selected_ids,
                "joint_sample_group": response["data_sha256"],
            }
        else:
            fields = {
                "parents",
                "family",
                "intercept",
                "coefficients",
                "residual_samples",
                "noise_std",
            }
            if set(result) != fields or result["family"] != "linear_additive_noise":
                raise ValueError(f"unsupported GCM conditional mechanism for {node}")
            coefficients = result["coefficients"]
            if not isinstance(coefficients, Mapping) or set(coefficients) != set(expected_parents):
                raise ValueError(f"GCM coefficient binding mismatch for {node}")
            intercept = _gcm_number(result["intercept"])
            coefficients = {parent: _gcm_number(value) for parent, value in coefficients.items()}
            noise_std = _gcm_number(result["noise_std"])
            residual = _gcm_vector(result["residual_samples"])
            prediction = intercept + sum(
                float(coefficients[parent]) * frame[:, columns[parent]]
                for parent in expected_parents
            )
            # Numerical fields of a persisted reply require a source-row
            # oracle too. This verifies the actual worker export; it never
            # substitutes a native fit for selected backend execution.
            design = np.column_stack(
                [np.ones(len(frame)), frame[:, [columns[p] for p in expected_parents]]]
            )
            if np.linalg.matrix_rank(design) != design.shape[1]:
                raise ValueError(f"GCM linear mechanism is unidentified on source rows for {node}")
            oracle = np.linalg.lstsq(design, y, rcond=None)[0]
            actual = np.asarray(
                [intercept, *(coefficients[p] for p in expected_parents)], dtype=float
            )
            if not np.allclose(actual, oracle, atol=1.0e-8, rtol=1.0e-8):
                raise ValueError(
                    f"GCM exported linear fit differs from source-row oracle for {node}"
                )
            if (
                residual.shape != y.shape
                or not np.isfinite(residual).all()
                or not np.allclose(residual, y - prediction, atol=1.0e-8, rtol=1.0e-8)
            ):
                raise ValueError(f"GCM fitted residuals differ from source rows for {node}")
            if not np.isfinite(prediction).all() or noise_std < 0:
                raise ValueError(f"nonfinite GCM conditional mechanism for {node}")
            if not np.isclose(noise_std, float(np.std(residual)), atol=1.0e-8, rtol=1.0e-8):
                raise ValueError(
                    f"GCM residual scale differs from actual source-row residuals for {node}"
                )
            family = MechanismFamily.LINEAR
            params = {
                "intercept": intercept,
                "coefficients": dict(coefficients),
                "noise_std": noise_std,
                "residual_samples": residual.tolist(),
                "fit_mode": "dowhy_linear_additive_noise",
            }
        mechanisms.append(
            NodeMechanism(
                variable=node,
                parents=expected_parents,
                family=family,
                family_params=params,
                noise_distribution="empirical",
                source=MechanismSource.DATA_FITTED,
            )
        )
    training = SCMTrainingRows(
        rows=data.tolist(),
        columns=list(payload.column_names),
        row_ids=row_ids,
        source_ref=source_ref,
        source_sha256=source["content_sha256"],
        data_sha256=response["data_sha256"],
        row_sha256=response["row_sha256"],
        graph_sha256=response["graph_sha256"],
        graph_payload={"nodes": list(graph.nodes), "edges": [[e.src, e.dst] for e in graph.edges]},
        fit_input=payload.model_dump(mode="json"),
    )
    provenance = SCMFitProvenance(
        python=response["python"],
        versions={
            name.lower().replace("_", "-"): version
            for name, version in response["versions"].items()
        },
        seed=seed,
        request_id=response["request_id"],
        request_sha256=response["request_sha256"],
        worker_code_sha256=response["parent_observed"]["worker_code_sha256"],
        worker_lock_sha256=response["parent_observed"]["worker_lock_sha256"],
        worker_response=dict(response),
        resample_indices=resample_indices,
    )
    return StructuralCausalModelSpec(
        schema_version="1.2",
        graph=graph,
        mechanisms=mechanisms,
        fitted=True,
        fit_method="gcm",
        training_rows=training,
        fit_provenance=provenance,
        fit_metrics={"dowhy_available": 1.0, "n_nodes": float(len(graph.nodes))},
        mechanism_source_summary={"data_fitted": len(mechanisms)},
        skg_snapshot_ref=payload.skg_snapshot_ref,
        source_graph=graph,
        source_graph_ref=payload.graph_ref,
        graph_projection=graph_projection_disposition(
            graph,
            graph,
            status=GraphProjectionStatus.IDENTITY,
        ),
    )


def _fit_gcm_specs(
    payload: SCMFitData,
    *,
    seed: int,
    bootstrap_indices: list[list[int]] | None = None,
) -> tuple[StructuralCausalModelSpec, list[StructuralCausalModelSpec]]:
    """Run actual selected GCM fits on complete source-bound frames."""
    if payload.graph.graph_type is not GraphType.DAG or set(payload.column_names) != set(
        payload.graph.nodes
    ):
        raise _SelectedGCMGraphRefusal(
            "selected GCM profile requires a fully observed declared static DAG"
        )
    if payload.literature_priors:
        raise ValueError("selected GCM profile does not support literature-prior mechanism fitting")
    parents = _parents_by_node(payload.graph)
    try:
        from polisyos.foundry.methods.catalog.causal._dowhy_worker import run_worker
    except ModuleNotFoundError as exc:
        raise RuntimeError("selected GCM worker bridge unavailable") from exc
    indices = bootstrap_indices or []
    response = run_worker(
        operation="gcm_fit",
        state=payload,
        seed=seed,
        payload={
            "graph": {
                "nodes": list(payload.graph.nodes),
                "edges": [[e.src, e.dst] for e in payload.graph.edges],
            },
            "mechanisms": {
                node: "linear_additive_noise" if parents[node] else "empirical"
                for node in payload.graph.nodes
            },
            "bootstrap_indices": indices,
        },
    )
    model = response["result"]
    replicas = model.get("bootstrap_models")
    if not isinstance(replicas, list) or len(replicas) != len(indices):
        raise ValueError("GCM worker must refit every requested bootstrap replicate")
    base = _gcm_spec_from_worker(payload, response, model, seed=seed)
    refits = [
        _gcm_spec_from_worker(payload, response, replica, seed=seed, resample_indices=index)
        for replica, index in zip(replicas, indices, strict=True)
    ]
    return base, refits


def validate_persisted_gcm_spec(
    scm_spec: StructuralCausalModelSpec,
    store: Any,
    *,
    scm_ref: StructuralCausalModelSpecRef | None = None,
) -> None:
    """Resolve source custody and reconcile the actual persisted GCM consumer.

    Args:
        scm_spec: The model freshly decoded from its CAS artifact.
        store: The enclosing Scientist job's existing authorized artifact store.
        scm_ref: Exact selected model reference, required for temporal bindings.
    """
    source_metadata = scm_spec.source_graph.metadata if scm_spec.source_graph is not None else {}
    if "temporal_expansion" in source_metadata or "temporal_observation_binding" in source_metadata:
        if scm_ref is None:
            raise ValueError("temporal SCM requires its selected manifest reference")
        if scm_spec.fit_method != "native_hybrid":
            raise ValueError("temporal source binding supports the native hybrid profile only")
        from polisyos.core.artifacts import ensure_ir_artifact_store

        reader = ensure_ir_artifact_store(store)
        selected_scm = StructuralCausalModelSpecRef.from_selected_write(dict(scm_ref))
        restored = load_structural_causal_model_spec(reader, selected_scm)
        if restored.model_dump(mode="json") != scm_spec.model_dump(mode="json"):
            raise ValueError("temporal SCM differs from its selected persisted model")
        links = [
            item
            for item in _manifest_input_identities(reader.get_manifest(selected_scm))
            if item[0] == "temporal_bound_graph"
        ]
        if len(links) != 1 or links[0][2] is None:
            raise ValueError("temporal SCM requires one selected bound graph lineage input")
        bound_ref = CausalGraphModelRef.from_selected_write(
            {
                "artifact_id": links[0][1],
                "kind": "ir.causal_graph_model",
                "media_type": "application/json",
                "manifest_profile_sha256": links[0][2],
            }
        )
        binding = source_metadata.get("temporal_observation_binding")
        if not isinstance(binding, Mapping):
            raise ValueError("temporal SCM is missing its observation binding")
        try:
            reconstructed = _temporal_fit_data_from_observations(
                reader,
                expanded_graph_ref=CausalGraphModelRef.from_selected_write(
                    dict(binding["expanded_graph_ref"])
                ),
                observations_ref=ArtifactRefModel.from_selected_write(
                    dict(binding["observations_ref"])
                ),
                selected_bound_ref=bound_ref,
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("temporal SCM source binding failed revalidation") from exc
        expected = HybridSCMFit.pure_step(reconstructed, {"fit_backend": "native_hybrid"})[
            "scm_spec"
        ]
        if expected.model_dump(mode="json") != scm_spec.model_dump(mode="json"):
            raise ValueError("temporal SCM differs from its selected source-row native fit")
    if scm_spec.schema_version not in {"1.1", "1.2"} or scm_spec.fit_method != "gcm":
        return  # Historical/manual research models make no new backend assertion.
    from polisyos.core import artifacts
    from polisyos.foundry.methods.catalog.causal._dowhy_worker import (
        validate_persisted_worker_response,
    )

    training, provenance = scm_spec.training_rows, scm_spec.fit_provenance
    if training is None or provenance is None:
        raise ValueError("persisted selected GCM model lacks source-bound fit records")
    state = SCMFitData.model_validate(training.fit_input)
    validate_persisted_worker_response(
        response=provenance.worker_response,
        state=state,
        store=store,
        source_ref=artifacts.ArtifactRef.model_validate(
            training.source_ref.model_dump(mode="json")
        ),
    )
    expected = _gcm_spec_from_worker(
        state,
        provenance.worker_response,
        provenance.worker_response["result"],
        seed=provenance.seed,
        resample_indices=provenance.resample_indices,
    )
    if expected.model_dump(mode="json") != scm_spec.model_dump(mode="json"):
        raise ValueError("persisted GCM model differs from its content-bound fitted worker output")


@foundry_method(
    namespace="causal.structural",
    version="1.0.0",
    tags={"causal", "gcm", "structural", "hybrid"},
)
class HybridSCMFit:
    """Selected actual GCM fit, or an explicit native hybrid research profile."""

    default_worker_profile: ClassVar[str] = "dowhy-014"
    determinism_tier: ClassVar[DeterminismTier] = DeterminismTier.STATISTICAL

    signature: ClassVar[MethodSignature] = MethodSignature(
        name="gcm_fit",
        namespace="",
        version="0.0.0",
        input_slots=frozenset(
            {
                SlotSpec(
                    name="scm_fit_data",
                    slot_type=SlotType.MATRIX,
                    unit=Unit("observations", "rows"),
                    shape=("n_obs", "n_features"),
                )
            }
        ),
        output_slots=frozenset(
            {
                SlotSpec(
                    name="structural_causal_model_spec",
                    slot_type=SlotType.SCALAR,
                    unit=Unit("report", "json"),
                ),
            }
        ),
        parameters=(
            ParameterSpec(name="fit_backend", default="dowhy_gcm"),
            ParameterSpec(name="latent_sensitivity_threshold", default=0.3),
            ParameterSpec(name="bayes_ridge", default=1e-6),
        ),
        fidelity=FidelityLevel.HIGH,
        complexity=ComplexityClass.O_N2,
        backend=ComputeBackend.NUMPY,
        supports_jit=False,
        supports_vmap=False,
        supports_grad=False,
    )

    metadata: ClassVar[MethodMetadata] = MethodMetadata(
        description="Fit declared empirical/linear mechanisms with the selected source-bound DoWhy GCM worker, or explicitly request native_hybrid research fitting.",
        tags=frozenset({"causal", "gcm", "structural", "hybrid"}),
        assumptions={
            "graph_validity": "Selected GCM requires a fully observed declared static DAG; no automatic mechanism or DAG assignment is claimed.",
            "linear_hybrid_scope": (
                "Strict Bayesian hybrid fit is implemented for linear-gaussian mechanisms."
            ),
            "law_h": "Mechanism params must remain JSON-serializable.",
        },
        when_to_use="Fit Graphical Causal Model to data given known DAG structure; estimate mechanisms for causal queries",
        citations=(
            "Pearl, J. (2009). Causality: Models, Reasoning, and Inference. Cambridge University Press.",
        ),
        when_not_to_use="Selected GCM worker/profile or actual source custody unavailable; unknown DAG or undeclared iid sampling law for bootstrap inference.",
        typical_min_obs=200,
        output_interpretation="Fitted causal mechanisms (noise models) per node. Use downstream for counterfactual/attribution queries.",
    )

    @staticmethod
    def pure_step(
        state: SCMFitData | Mapping[str, Any], params: Mapping[str, Any]
    ) -> dict[str, Any]:
        payload = state if isinstance(state, SCMFitData) else SCMFitData.model_validate(state)
        graph = (
            payload.graph
            if isinstance(payload.graph, CausalGraphModel)
            else CausalGraphModel.model_validate(payload.graph)
        )
        graph_content_sha256(graph)
        if any(edge.lag not in (None, 0) for edge in graph.edges):
            raise ValueError(
                "gcm_fit is a static consumer; temporal edges require a temporal "
                "fit/expansion before GCM fitting"
            )
        backend = str(params.get("fit_backend", "dowhy_gcm"))
        if backend == "dowhy_gcm":
            scm_spec, _ = _fit_gcm_specs(payload, seed=int(params.get("__seed__", 0) or 0))
            return {
                "structural_causal_model_spec": scm_spec,
                "scm_spec": scm_spec,
                "projected_graph": scm_spec.graph,
                "latent_vars": [],
                "warnings": [],
                "__determinism_tier__": DeterminismTier.STATISTICAL,
            }
        if backend != "native_hybrid":
            raise ValueError("fit_backend must be dowhy_gcm or native_hybrid")
        threshold = float(params.get("latent_sensitivity_threshold", 0.3))
        ridge = float(params.get("bayes_ridge", 1e-6))
        warnings: list[str] = []

        projected_graph = graph
        latent_vars: list[str] = []
        projection_status = GraphProjectionStatus.IDENTITY
        if graph.graph_type is not GraphType.DAG:
            projected_graph, latent_vars = pag_to_dag_projection(graph)
            projection_status = GraphProjectionStatus.PROJECTED

        dowhy_available = 0.0

        data = np.asarray(payload.data, dtype=float)
        column_index = {name: idx for idx, name in enumerate(payload.column_names)}
        parents_map = _parents_by_node(projected_graph)
        non_roots = {edge.dst for edge in projected_graph.edges}

        mechanisms: list[NodeMechanism] = []
        source_summary = {source.value: 0 for source in MechanismSource}
        hybrid_fallback_count = 0
        unstable_due_to_latent = False
        observed_root_count = 0
        missing_root_count = 0

        latent_set = set(latent_vars)
        for variable in projected_graph.nodes:
            is_root = variable not in non_roots

            parents = list(parents_map.get(variable, []))
            has_node_data = variable in column_index
            has_parent_data = all(parent in column_index for parent in parents)
            prior_spec = payload.literature_priors.get(variable, {})
            has_prior = bool(prior_spec)

            if is_root and not has_node_data and not has_prior:
                missing_root_count += 1
                warnings.append(
                    f"missing root mechanism for '{variable}'; query will use a declared "
                    "hypothesis only when explicitly requested"
                )
                continue

            if has_node_data and has_parent_data and has_prior:
                source = MechanismSource.HYBRID
            elif has_node_data and has_parent_data:
                source = MechanismSource.DATA_FITTED
            elif has_prior:
                source = MechanismSource.LITERATURE_PRIOR
            else:
                source = MechanismSource.DEFAULT

            if has_node_data:
                y = data[:, column_index[variable]]
            else:
                y = np.zeros(data.shape[0], dtype=float)
            if has_parent_data and parents:
                x = data[:, [column_index[parent] for parent in parents]]
            else:
                x = np.zeros((data.shape[0], 0), dtype=float)

            family = MechanismFamily.EMPIRICAL
            family_params: dict[str, Any]
            if is_root and has_node_data:
                observed_root_count += 1
                family = MechanismFamily.EMPIRICAL
                family_params = _empirical_params(y)
                family_params.update(
                    {
                        "observed_samples": y.tolist(),
                        "observed_samples_source": "SCMFitData.data",
                        "observed_sample_alignment": "column_row_order",
                        "joint_sample_group": "SCMFitData.observed_roots",
                    }
                )
            elif source is MechanismSource.DATA_FITTED:
                if parents:
                    family = MechanismFamily.LINEAR
                    family_params = _fit_linear_ols(y, x, parents)
                else:
                    family = MechanismFamily.EMPIRICAL
                    family_params = _empirical_params(y)
            elif source is MechanismSource.LITERATURE_PRIOR:
                family = MechanismFamily.PARAMETRIC_PRIOR
                family_params = {"prior": dict(prior_spec), "prior_only": True}
            elif source is MechanismSource.HYBRID:
                try:
                    family = MechanismFamily.LINEAR
                    family_params = _bayesian_linear_gaussian(
                        y=y,
                        x=x,
                        parent_names=parents,
                        prior_spec=prior_spec,
                        ridge=ridge,
                    )
                except Exception as exc:
                    hybrid_fallback_count += 1
                    family = (
                        MechanismFamily.ADDITIVE_NOISE if parents else MechanismFamily.EMPIRICAL
                    )
                    if has_node_data:
                        family_params = _empirical_params(y)
                    else:
                        family_params = {"default_prior": "wide", "uncertainty": "high"}
                    family_params.update(
                        {
                            "hybrid_fallback": "nonlinear_not_supported_phase10",
                            "fallback_reason": str(exc),
                        }
                    )
                    warnings.append(f"Hybrid fallback for '{variable}': {exc}")
            else:
                family = MechanismFamily.EMPIRICAL
                if has_node_data:
                    family_params = _empirical_params(y)
                else:
                    family_params = {"default_prior": "wide", "uncertainty": "high"}

            sensitivity_to_latent = _compute_sensitivity_to_latent(
                variable=variable,
                parents=parents,
                latent_vars=latent_set,
                data=data,
                column_index=column_index,
            )
            if sensitivity_to_latent is not None and sensitivity_to_latent > threshold:
                unstable_due_to_latent = True

            mechanisms.append(
                NodeMechanism(
                    variable=variable,
                    parents=parents,
                    family=family,
                    family_params=family_params,
                    source=source,
                    literature_prior=dict(prior_spec) if has_prior else None,
                    sensitivity_to_latent=sensitivity_to_latent,
                )
            )
            source_summary[source.value] += 1

        fit_metrics: dict[str, float] = {
            "dowhy_available": float(dowhy_available),
            "n_nodes": float(len(projected_graph.nodes)),
            "n_non_roots": float(len(non_roots)),
            "n_mechanisms": float(len(mechanisms)),
            "n_data_fitted": float(source_summary[MechanismSource.DATA_FITTED.value]),
            "n_literature_prior": float(source_summary[MechanismSource.LITERATURE_PRIOR.value]),
            "n_hybrid": float(source_summary[MechanismSource.HYBRID.value]),
            "n_default": float(source_summary[MechanismSource.DEFAULT.value]),
            "n_hybrid_fallback": float(hybrid_fallback_count),
            "n_observed_roots": float(observed_root_count),
            "n_missing_roots": float(missing_root_count),
            "latent_vars_count": float(len(latent_vars)),
            "unstable_due_to_latent": 1.0 if unstable_due_to_latent else 0.0,
        }
        fit_method = "native_hybrid"
        scm_spec = StructuralCausalModelSpec(
            graph=projected_graph,
            source_graph=graph,
            source_graph_ref=payload.graph_ref,
            graph_projection=graph_projection_disposition(
                graph,
                projected_graph,
                status=projection_status,
            ),
            mechanisms=mechanisms,
            fitted=True,
            fit_method=fit_method,
            fit_metrics=fit_metrics,
            mechanism_source_summary={k: int(v) for k, v in source_summary.items() if v > 0},
            skg_snapshot_ref=payload.skg_snapshot_ref,
        )

        return {
            "structural_causal_model_spec": scm_spec,
            "scm_spec": scm_spec,
            "projected_graph": projected_graph,
            "latent_vars": latent_vars,
            "warnings": warnings,
            "__determinism_tier__": DeterminismTier.STATISTICAL,
        }


__all__ = [
    "HybridSCMFit",
    "_pag_to_dag_projection",
    "persist_temporal_scm_fit",
    "temporal_fit_data_from_observations",
]
