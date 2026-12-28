"""Synthetic-world orchestration layer."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from datetime import date
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, overload

import numpy as np

if TYPE_CHECKING:
    import pandas as pd

    from polisyos.core.artifacts import ArtifactRef, FileSystemCAS

from polisyos.ir.model_layer.canon import CanonSpec, content_hash, to_canonical_bytes

from .core.truth_api import select_truth_targets
from .evaluators import build_hook_diagnostics, build_plot_specs, evaluate_prediction
from .models import (
    BenchmarkSuiteBinding,
    EvaluationRun,
    MeasurementErrorKind,
    MissingnessMechanism,
    SamplingDesignKind,
    SpatialScreenRule,
    SyntheticHoldoutScreen,
    SyntheticWorldDGP,
    SyntheticWorldSample,
    TruthManifest,
    TruthQuery,
    WorldArtifact,
    WorldFamily,
    _SyntheticHoldoutBinding,
    _SyntheticHoldoutLinearModel,
    json_safe,
)
from .templates import (
    MaterializedWorldPayload,
    materialize_cross_sectional_world,
    materialize_panel_dynamic_world,
    materialize_spatio_temporal_world,
    materialize_survey_repeated_cross_section_world,
)

_TEMPLATE_REGISTRY = {
    WorldFamily.CROSS_SECTIONAL: materialize_cross_sectional_world,
    WorldFamily.PANEL_DYNAMIC: materialize_panel_dynamic_world,
    WorldFamily.SPATIO_TEMPORAL: materialize_spatio_temporal_world,
    WorldFamily.SURVEY_REPEATED_CROSS_SECTION: materialize_survey_repeated_cross_section_world,
}

_TRUTH_PREFIX_FLAGS = {
    "bayesian": "include_bayesian",
    "ml": "include_ml",
    "forecast": "include_forecasting",
    "econometrics": "include_econometrics",
    "survey": "include_survey",
    "distributional": "include_distributional",
    "causal": "include_causal",
}
_SYNTHETIC_SPEC_KIND = "foundry.agent_sim.synthetic_world_spec"
_SYNTHETIC_SAMPLE_KIND = "foundry.agent_sim.synthetic_world_sample"
_SYNTHETIC_EVALUATION_KIND = "foundry.agent_sim.synthetic_world_evaluation"
_SYNTHETIC_SCHEMA_VERSION = "1.0.0"
_SYNTHETIC_HOLDOUT_METRIC_SET_V1 = "synthetic_holdout_diagnostic"
_SYNTHETIC_HOLDOUT_METRIC_SET_V2 = "synthetic_holdout_diagnostic.v2"
_HOLDOUT_COORDINATE_AXES = frozenset({"unit_id", "region_id", "time"})


def _table_slice(table: Mapping[str, np.ndarray], rows: np.ndarray) -> dict[str, np.ndarray]:
    return {name: np.asarray(values)[rows] for name, values in table.items()}


def _hash_payload(payload: Any) -> str:
    canonical = to_canonical_bytes(
        _sanitize_non_finite(json_safe(payload)), spec=CanonSpec(forbid_floats=False)
    )
    return content_hash(canonical, prefix=True)


def _artifact_ref(kind: str, digest: str) -> str:
    return f"synthetic-world://{kind}/{digest}"


def _load_persisted_synthetic_sample(
    store: FileSystemCAS, ref: ArtifactRef
) -> tuple[SyntheticWorldSample, SyntheticWorldDGP]:
    """Read a selected synthetic sample and replay it from its exact DGP spec."""
    from polisyos.core.artifacts import (
        ArtifactRef,
        input_ref_from_artifact_ref,
        load_core_json_artifact,
    )

    if (
        type(ref) is not ArtifactRef
        or ref.kind != _SYNTHETIC_SAMPLE_KIND
        or ref.media_type != "application/json"
        or ref.manifest_profile_sha256 is None
        or not store.verify(ref).ok
    ):
        raise ValueError("synthetic_world_sample_ref_unverified")
    manifest = store.get_manifest(ref)
    if (
        manifest.kind != _SYNTHETIC_SAMPLE_KIND
        or manifest.media_type != "application/json"
        or manifest.artifact_schema is None
        or manifest.artifact_schema.name != "polisyos.foundry.agent_sim.SyntheticWorldSample"
        or manifest.artifact_schema.version != _SYNTHETIC_SCHEMA_VERSION
        or len(manifest.inputs) != 1
        or manifest.inputs[0].role != "world_spec"
    ):
        raise ValueError("synthetic_world_sample_manifest_invalid")
    spec_edge = manifest.inputs[0]
    spec_ref = ArtifactRef(
        artifact_id=spec_edge.artifact_id,
        kind=_SYNTHETIC_SPEC_KIND,
        media_type="application/json",
        manifest_profile_sha256=spec_edge.manifest_profile_sha256,
    )
    if not store.verify(spec_ref).ok:
        raise ValueError("synthetic_world_sample_spec_unverified")
    spec_manifest = store.get_manifest(spec_ref)
    if (
        spec_manifest.kind != _SYNTHETIC_SPEC_KIND
        or spec_manifest.media_type != "application/json"
        or spec_manifest.artifact_schema is None
        or spec_manifest.artifact_schema.name != "polisyos.foundry.agent_sim.SyntheticWorldDGP"
    ):
        raise ValueError("synthetic_world_sample_spec_manifest_invalid")
    expected_edge = input_ref_from_artifact_ref(spec_ref, role="world_spec")
    if manifest.inputs[0] != expected_edge:
        raise ValueError("synthetic_world_sample_spec_selection_mismatch")
    spec = SyntheticWorldDGP.model_validate(load_core_json_artifact(store, spec_ref))
    if spec_manifest.artifact_schema.version != spec.world_spec_version:
        raise ValueError("synthetic_world_sample_spec_version_mismatch")
    sample = SyntheticWorldSample.model_validate(load_core_json_artifact(store, ref))
    if (
        sample.world_id != spec.world_id
        or sample.family is not spec.family
        or sample.seed != spec.seed
        or sample.config_hash != spec.config_hash()
        or sample.row_count <= 0
        or sample.metadata.get("observed") is not True
        or sample.metadata.get("requested_format") != "python"
    ):
        raise ValueError("synthetic_world_sample_spec_binding_mismatch")
    replayed = SyntheticWorld.from_spec(spec).sample(split=sample.split, observed=True)
    if not isinstance(replayed, SyntheticWorldSample) or _sanitize_non_finite(
        replayed.model_dump(mode="json")
    ) != _sanitize_non_finite(sample.model_dump(mode="json")):
        raise ValueError("synthetic_world_sample_replay_mismatch")
    return sample, spec


_SYNTHETIC_LINEAR_MODEL_KIND = "foundry.agent_sim.synthetic_holdout_linear_model"


def _finite_numeric_column(sample: SyntheticWorldSample, name: str, *, role: str) -> np.ndarray:
    if name not in sample.columns:
        raise ValueError(f"synthetic_holdout_{role}_column_missing")
    try:
        values = np.asarray(sample.columns[name], dtype=float)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"synthetic_holdout_{role}_column_not_numeric") from exc
    if values.ndim != 1 or values.size != sample.row_count or not np.isfinite(values).all():
        raise ValueError(f"synthetic_holdout_{role}_column_invalid")
    return values


def _fit_synthetic_linear_parameters(
    sample: SyntheticWorldSample, *, target_column: str, feature_columns: tuple[str, ...]
) -> tuple[float, ...]:
    if (
        sample.split != "train"
        or sample.family is not WorldFamily.CROSS_SECTIONAL
        or "unit_id" not in sample.columns
    ):
        raise ValueError("synthetic_holdout_linear_training_source_invalid")
    ids = np.asarray(sample.columns["unit_id"])
    if ids.ndim != 1 or len(set(ids.tolist())) != sample.row_count:
        raise ValueError("synthetic_holdout_training_entity_ids_invalid")
    target = _finite_numeric_column(sample, target_column, role="training_target")
    features = np.column_stack(
        [_finite_numeric_column(sample, name, role="training_feature") for name in feature_columns]
    )
    design = np.column_stack((np.ones(sample.row_count, dtype=float), features))
    if np.linalg.matrix_rank(design) != design.shape[1]:
        raise ValueError("synthetic_holdout_linear_training_rank_deficient")
    coefficients, *_ = np.linalg.lstsq(design, target, rcond=None)
    if not np.isfinite(coefficients).all():
        raise ValueError("synthetic_holdout_linear_coefficients_non_finite")
    return tuple(float(value) for value in coefficients)


def _predict_synthetic_linear_model(
    sample: SyntheticWorldSample, model: _SyntheticHoldoutLinearModel
) -> list[float]:
    if sample.family is not WorldFamily.CROSS_SECTIONAL or "unit_id" not in sample.columns:
        raise ValueError("synthetic_holdout_linear_scoring_source_invalid")
    ids = np.asarray(sample.columns["unit_id"])
    if ids.ndim != 1 or len(set(ids.tolist())) != sample.row_count:
        raise ValueError("synthetic_holdout_scoring_entity_ids_invalid")
    design = np.column_stack(
        (
            np.ones(sample.row_count, dtype=float),
            *(
                _finite_numeric_column(sample, name, role="scoring_feature")
                for name in model.feature_columns
            ),
        )
    )
    values = design @ np.asarray(model.coefficients, dtype=float)
    if not np.isfinite(values).all():
        raise ValueError("synthetic_holdout_linear_prediction_non_finite")
    return [float(value) for value in values]


def _load_persisted_synthetic_linear_model(
    store: FileSystemCAS, ref: ArtifactRef
) -> tuple[_SyntheticHoldoutLinearModel, SyntheticWorldSample, SyntheticWorldDGP]:
    from polisyos.core.artifacts import (
        ArtifactRef,
        input_ref_from_artifact_ref,
        load_core_json_artifact,
    )

    if (
        type(ref) is not ArtifactRef
        or ref.kind != _SYNTHETIC_LINEAR_MODEL_KIND
        or ref.media_type != "application/json"
        or ref.manifest_profile_sha256 is None
        or not store.verify(ref).ok
    ):
        raise ValueError("synthetic_holdout_linear_model_ref_unverified")
    manifest = store.get_manifest(ref)
    if (
        manifest.kind != _SYNTHETIC_LINEAR_MODEL_KIND
        or manifest.media_type != "application/json"
        or manifest.artifact_schema is None
        or manifest.artifact_schema.name != "polisyos.foundry.agent_sim.SyntheticHoldoutLinearModel"
        or manifest.artifact_schema.version != "1.0.0"
        or len(manifest.inputs) != 1
        or manifest.inputs[0].role != "training_sample"
    ):
        raise ValueError("synthetic_holdout_linear_model_manifest_invalid")
    model = _SyntheticHoldoutLinearModel.model_validate(load_core_json_artifact(store, ref))
    if manifest.inputs[0] != input_ref_from_artifact_ref(
        model.training_sample_ref, role="training_sample"
    ):
        raise ValueError("synthetic_holdout_linear_model_training_edge_mismatch")
    sample, spec = _load_persisted_synthetic_sample(store, model.training_sample_ref)
    coefficients = _fit_synthetic_linear_parameters(
        sample, target_column=model.target_column, feature_columns=model.feature_columns
    )
    if (
        sample.world_id != model.world_id
        or sample.config_hash != model.config_hash
        or sample.row_count != model.training_row_count
        or spec.family is not WorldFamily.CROSS_SECTIONAL
        or model.coefficients != coefficients
    ):
        raise ValueError("synthetic_holdout_linear_model_replay_mismatch")
    return model, sample, spec


def _holdout_vector(
    value: Any,
    *,
    name: str,
    denominator: int,
) -> np.ndarray:
    try:
        result = np.asarray(value, dtype=float)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"synthetic_holdout_{name}_not_numeric") from exc
    if result.ndim != 1 or result.size != denominator:
        raise ValueError(f"synthetic_holdout_{name}_denominator_mismatch")
    if not np.isfinite(result).all():
        raise ValueError(f"synthetic_holdout_{name}_non_finite")
    return result


def _holdout_coordinate_values(value: Any, *, denominator: int) -> list[Any]:
    """Normalize one explicit row-coordinate vector for exact held-out comparison."""
    try:
        values = np.asarray(value, dtype=object)
    except (TypeError, ValueError) as exc:
        raise ValueError("synthetic_holdout_prediction_coordinates_invalid") from exc
    if values.ndim != 1 or values.size != denominator:
        raise ValueError("synthetic_holdout_prediction_coordinates_denominator_mismatch")
    normalized = [json_safe(item) for item in values.tolist()]
    if any(
        item is None or (isinstance(item, float) and not np.isfinite(item)) for item in normalized
    ):
        raise ValueError("synthetic_holdout_prediction_coordinates_invalid")
    return normalized


def _prediction_coordinate_binding(
    sample: SyntheticWorldSample,
    coordinates: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Validate caller coordinates against the exact persisted test-row identity."""
    if coordinates is None:
        return {"status": "positional_consumer_asserted"}
    if not isinstance(coordinates, Mapping) or not coordinates:
        raise ValueError("synthetic_holdout_prediction_coordinates_missing")
    if any(not isinstance(name, str) for name in coordinates):
        raise ValueError("synthetic_holdout_prediction_coordinates_axis_unavailable")
    columns = tuple(sorted(coordinates))
    if any(name not in sample.columns for name in columns):
        raise ValueError("synthetic_holdout_prediction_coordinates_axis_unavailable")
    if any(name not in _HOLDOUT_COORDINATE_AXES for name in columns):
        raise ValueError("synthetic_holdout_prediction_coordinates_not_row_identity")

    supplied: dict[str, list[Any]] = {}
    expected: dict[str, list[Any]] = {}
    for name in columns:
        supplied[name] = _holdout_coordinate_values(coordinates[name], denominator=sample.row_count)
        expected[name] = _holdout_coordinate_values(
            sample.columns[name], denominator=sample.row_count
        )
    if _hash_payload(supplied) != _hash_payload(expected):
        raise ValueError("synthetic_holdout_prediction_coordinates_mismatch")

    row_keys = {
        json.dumps(
            tuple(supplied[name][index] for name in columns),
            sort_keys=True,
            allow_nan=False,
        )
        for index in range(sample.row_count)
    }
    if len(row_keys) != sample.row_count:
        raise ValueError("synthetic_holdout_prediction_coordinates_not_row_identity")
    return {
        "status": "consumer_asserted_row_identity",
        "coordinate_columns": list(columns),
        "row_count": sample.row_count,
        "sample_coordinate_hash": _hash_payload(expected),
        "coordinate_match": "recomputed",
        "prediction_association": "consumer_asserted",
    }


def _verify_prediction_coordinate_binding(
    sample: SyntheticWorldSample,
    value: Any,
) -> dict[str, Any]:
    """Reconcile persisted coordinate metadata against its selected held-out sample."""
    if not isinstance(value, Mapping):
        raise ValueError("synthetic_holdout_prediction_coordinates_binding_invalid")
    if value == {"status": "positional_consumer_asserted"}:
        return {"status": "positional_consumer_asserted"}
    columns = value.get("coordinate_columns")
    if not isinstance(columns, (list, tuple)) or not columns:
        raise ValueError("synthetic_holdout_prediction_coordinates_binding_invalid")
    if any(not isinstance(name, str) for name in columns) or len(set(columns)) != len(columns):
        raise ValueError("synthetic_holdout_prediction_coordinates_binding_invalid")
    expected = _prediction_coordinate_binding(
        sample,
        {name: sample.columns.get(name) for name in columns},
    )
    if dict(value) != expected:
        raise ValueError("synthetic_holdout_prediction_coordinates_binding_mismatch")
    return expected


def _score_holdout_target(
    *,
    target: str,
    actual: np.ndarray,
    prediction: Any,
    include_outcome_mae: bool = False,
) -> dict[str, float]:
    if isinstance(prediction, Mapping) and {"lower", "upper"}.issubset(prediction):
        lower = _holdout_vector(prediction["lower"], name="interval_lower", denominator=actual.size)
        upper = _holdout_vector(prediction["upper"], name="interval_upper", denominator=actual.size)
        if np.any(lower > upper):
            raise ValueError("synthetic_holdout_interval_bounds_reversed")
        return {
            "coverage": float(np.mean((lower <= actual) & (actual <= upper))),
            "mean_interval_width": float(np.mean(upper - lower)),
        }
    raw_values = prediction.get("values") if isinstance(prediction, Mapping) else prediction
    values = _holdout_vector(raw_values, name="prediction", denominator=actual.size)
    if target == "ml.classification.probability":
        scored_prediction: Any = {"values": values, "labels": actual}
    elif target.startswith("distributional.quantile."):
        scored_prediction = {"value": values}
    else:
        scored_prediction = {"values": values}
    truth_payload = (
        {"value": actual} if target.startswith("distributional.quantile.") else {"values": actual}
    )
    metrics, _ = evaluate_prediction(
        target_name=target,
        truth_payload=truth_payload,
        prediction=scored_prediction,
    )
    if include_outcome_mae and target == "outcome":
        metrics["mae"] = float(np.mean(np.abs(values - actual)))
    if not metrics or any(not np.isfinite(value) for value in metrics.values()):
        raise ValueError("synthetic_holdout_metric_not_established")
    return metrics


def _compute_synthetic_holdout_metrics(
    binding: _SyntheticHoldoutBinding,
    sample: SyntheticWorldSample,
    *,
    include_outcome_mae: bool = False,
) -> tuple[dict[str, float], dict[str, Any]]:
    if sample.split != "test" or sample.row_count <= 0:
        raise ValueError("synthetic_holdout_scored_split_not_test")
    if any(name not in sample.columns for name in binding.group_by):
        raise ValueError("synthetic_holdout_group_column_missing")
    metrics: dict[str, float] = {}
    diagnostics: dict[str, Any] = {}
    group_rows: list[tuple[tuple[Any, ...], str]] = []
    if binding.group_by:
        for index in range(sample.row_count):
            values = tuple(sample.columns[name][index] for name in binding.group_by)
            if any(value is None for value in values):
                raise ValueError("synthetic_holdout_group_value_unavailable")
            safe_values = tuple(json_safe(value) for value in values)
            if any(isinstance(value, float) and not np.isfinite(value) for value in safe_values):
                raise ValueError("synthetic_holdout_group_value_non_finite")
            group_rows.append((safe_values, json.dumps(safe_values, sort_keys=True)))

    for target, prediction in binding.predictions.items():
        actual_column = binding.actual_columns[target]
        if actual_column not in sample.columns:
            raise ValueError("synthetic_holdout_actual_column_missing")
        actual = _holdout_vector(
            sample.columns[actual_column],
            name="actual",
            denominator=sample.row_count,
        )
        target_metrics = _score_holdout_target(
            target=target,
            actual=actual,
            prediction=prediction,
            include_outcome_mae=include_outcome_mae,
        )
        for metric_name, value in target_metrics.items():
            metrics[f"{target}.{metric_name}"] = value

        group_metrics: list[dict[str, Any]] = []
        for group_key in sorted({key for _values, key in group_rows}):
            mask = np.asarray([key == group_key for _values, key in group_rows], dtype=bool)
            group_prediction = prediction
            if isinstance(prediction, Mapping):
                group_prediction = {
                    name: (
                        np.asarray(value)[mask].tolist()
                        if name in {"values", "lower", "upper"}
                        else value
                    )
                    for name, value in prediction.items()
                }
            else:
                group_prediction = np.asarray(prediction)[mask].tolist()
            group_values = next(values for values, key in group_rows if key == group_key)
            group_result = _score_holdout_target(
                target=target,
                actual=actual[mask],
                prediction=group_prediction,
                include_outcome_mae=include_outcome_mae,
            )
            group_metrics.append(
                {
                    "group": dict(zip(binding.group_by, group_values, strict=True)),
                    "row_count": int(np.count_nonzero(mask)),
                    "metrics": group_result,
                }
            )
            for metric_name, value in group_result.items():
                metrics[f"{target}.group[{group_key}].{metric_name}"] = value
        diagnostics[target] = {
            "actual_column": actual_column,
            "denominator": sample.row_count,
            "group_metrics": group_metrics,
            "synthetic_only": True,
        }
    return metrics, diagnostics


def _verify_synthetic_holdout_evaluation(
    store: FileSystemCAS,
    run: EvaluationRun,
    *,
    manifest: Any | None = None,
) -> None:
    from polisyos.core.artifacts import input_ref_from_artifact_ref

    if type(run) is not EvaluationRun or run.holdout_binding is None:
        raise ValueError("synthetic_holdout_binding_missing")
    binding = run.holdout_binding
    training, _training_spec = _load_persisted_synthetic_sample(store, binding.training_sample_ref)
    heldout, _heldout_spec = _load_persisted_synthetic_sample(store, binding.heldout_sample_ref)
    if training.split != "train" or heldout.split != "test":
        raise ValueError("synthetic_holdout_source_split_invalid")
    if binding.fitted_model_ref is not None:
        model, fitted_training, training_spec = _load_persisted_synthetic_linear_model(
            store, binding.fitted_model_ref
        )
        _, heldout_spec = _load_persisted_synthetic_sample(store, binding.heldout_sample_ref)
        if (
            model.training_sample_ref != binding.training_sample_ref
            or fitted_training != training
            or training_spec.model_dump(mode="json") != heldout_spec.model_dump(mode="json")
            or model.target_column not in training.columns
            or binding.actual_columns.get(model.target_column) != model.target_column
            or binding.predictions
            != {model.target_column: _predict_synthetic_linear_model(heldout, model)}
            or not set(np.asarray(training.columns["unit_id"]).tolist()).isdisjoint(
                set(np.asarray(heldout.columns["unit_id"]).tolist())
            )
        ):
            raise ValueError("synthetic_holdout_fitted_model_binding_mismatch")
    metric_set = run.metric_set
    include_outcome_mae = metric_set == _SYNTHETIC_HOLDOUT_METRIC_SET_V2
    expected_metrics, expected_diagnostics = _compute_synthetic_holdout_metrics(
        binding,
        heldout,
        include_outcome_mae=include_outcome_mae,
    )
    expected_policy = {
        "authority_purpose": binding.authority_purpose,
        "heldout_split": heldout.split,
        "training_usage_status": binding.training_usage_status,
        "metric_denominators": dict.fromkeys(binding.predictions, heldout.row_count),
    }
    if "prediction_coordinate_binding" in run.evaluation_policy:
        expected_policy["prediction_coordinate_binding"] = _verify_prediction_coordinate_binding(
            heldout, run.evaluation_policy["prediction_coordinate_binding"]
        )
    if (
        run.world_id != heldout.world_id
        or metric_set not in {_SYNTHETIC_HOLDOUT_METRIC_SET_V1, _SYNTHETIC_HOLDOUT_METRIC_SET_V2}
        or run.queried_targets != tuple(sorted(binding.predictions))
        or run.metrics != expected_metrics
        or run.diagnostics != expected_diagnostics
        or run.evaluation_policy != expected_policy
        or run.hooks
        or run.plots
    ):
        raise ValueError("synthetic_holdout_evaluation_replay_mismatch")
    if manifest is not None:
        expected_input_rows = [
            input_ref_from_artifact_ref(binding.training_sample_ref, role="training_sample"),
            input_ref_from_artifact_ref(binding.heldout_sample_ref, role="heldout_sample"),
        ]
        if binding.fitted_model_ref is not None:
            expected_input_rows.append(
                input_ref_from_artifact_ref(binding.fitted_model_ref, role="fitted_model")
            )
        expected_inputs = tuple(
            sorted(expected_input_rows, key=lambda item: (str(item.artifact_id), item.role))
        )
        actual_inputs = tuple(
            sorted(manifest.inputs, key=lambda item: (str(item.artifact_id), item.role))
        )
        if actual_inputs != expected_inputs:
            raise ValueError("synthetic_holdout_evaluation_manifest_lineage_mismatch")


def _target_families(registry: Mapping[str, Mapping[str, Any]]) -> tuple[str, ...]:
    families = sorted({target.split(".", 1)[0] for target in registry})
    return tuple(families)


def _sanitize_non_finite(value: Any) -> Any:
    if isinstance(value, float):
        if np.isnan(value):
            return "__nan__"
        if np.isposinf(value):
            return "__inf__"
        if np.isneginf(value):
            return "__-inf__"
        return value
    if isinstance(value, Mapping):
        return {str(key): _sanitize_non_finite(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_sanitize_non_finite(item) for item in value]
    if isinstance(value, tuple):
        return [_sanitize_non_finite(item) for item in value]
    return value


def _filter_truth_registry(
    spec: SyntheticWorldDGP, registry: Mapping[str, Mapping[str, Any]]
) -> dict[str, dict[str, Any]]:
    truth_spec = spec.truth
    extra_targets = set(truth_spec.extra_targets)
    filtered: dict[str, dict[str, Any]] = {}
    for key, payload in registry.items():
        prefix = key.split(".", 1)[0]
        include_flag_name = _TRUTH_PREFIX_FLAGS.get(prefix)
        include_flag = (
            True if include_flag_name is None else bool(getattr(truth_spec, include_flag_name))
        )
        if include_flag or key in extra_targets:
            filtered[key] = dict(payload)
    return filtered


class SyntheticWorld:
    """Materialized synthetic world with a truth-centric API."""

    def __init__(self, spec: SyntheticWorldDGP) -> None:
        self.spec = spec
        self._materialized = self._materialize()

    @classmethod
    def from_spec(cls, spec: SyntheticWorldDGP) -> SyntheticWorld:
        return cls(spec)

    @classmethod
    def from_yaml(cls, path: str | Path, *, seed: int | None = None) -> SyntheticWorld:
        return cls(SyntheticWorldDGP.from_path(path, seed=seed))

    def _materialize(self) -> MaterializedWorldPayload:
        try:
            builder = _TEMPLATE_REGISTRY[self.spec.family]
        except KeyError as exc:
            raise ValueError(f"Unsupported world family: {self.spec.family}") from exc
        payload = builder(self.spec)
        return MaterializedWorldPayload(
            latent_table=payload.latent_table,
            observed_table=payload.observed_table,
            truth_registry=_filter_truth_registry(self.spec, payload.truth_registry),
            metadata=payload.metadata,
            splits=payload.splits,
        )

    @overload
    def sample(
        self,
        *,
        split: str = "train",
        n: int | None = None,
        observed: bool = True,
        format: Literal["python"] = "python",
    ) -> SyntheticWorldSample: ...

    @overload
    def sample(
        self,
        *,
        split: str = "train",
        n: int | None = None,
        observed: bool = True,
        format: Literal["records"],
    ) -> list[dict[str, Any]]: ...

    @overload
    def sample(
        self,
        *,
        split: str = "train",
        n: int | None = None,
        observed: bool = True,
        format: Literal["pandas"],
    ) -> pd.DataFrame: ...

    @overload
    def sample(
        self,
        *,
        split: str = "train",
        n: int | None = None,
        observed: bool = True,
        format: Literal["parquet"],
    ) -> SyntheticWorldSample: ...

    @overload
    def sample(
        self,
        *,
        split: str = "train",
        n: int | None = None,
        observed: bool = True,
        format: str,
    ) -> SyntheticWorldSample | list[dict[str, Any]] | pd.DataFrame: ...

    def sample(
        self,
        *,
        split: str = "train",
        n: int | None = None,
        observed: bool = True,
        format: str = "python",
    ) -> SyntheticWorldSample | list[dict[str, Any]] | pd.DataFrame:
        """Select one split and return its requested typed representation."""
        if format not in {"python", "records", "pandas", "parquet"}:
            raise ValueError(
                "SyntheticWorld.sample supports format='python', 'records', 'pandas', or 'parquet'"
            )

        sample = self._select_sample(split=split, n=n, observed=observed, format=format)
        if format == "records":
            return self._export_records(sample)
        if format == "pandas":
            return self._export_pandas(sample)
        if format == "parquet":
            return self._export_parquet(sample)
        return sample

    def _select_sample(
        self,
        *,
        split: str,
        n: int | None,
        observed: bool,
        format: str,
    ) -> SyntheticWorldSample:
        """Select a split once before handing it to a representation exporter."""
        table = self._materialized.observed_table if observed else self._materialized.latent_table
        rows = self._materialized.splits.get(split)
        if rows is None:
            raise KeyError(
                f"Unknown split {split!r}; expected one of {sorted(self._materialized.splits)}"
            )
        if n is not None:
            rows = rows[: max(0, min(int(n), rows.shape[0]))]
        return SyntheticWorldSample(
            world_id=self.spec.world_id,
            family=self.spec.family,
            split=split,
            seed=self.spec.seed,
            config_hash=self.spec.config_hash(),
            row_count=int(rows.shape[0]),
            format=format,
            columns=_table_slice(table, rows),
            metadata={
                **self._materialized.metadata,
                "observed": bool(observed),
                "requested_format": format,
            },
        )

    @staticmethod
    def _export_records(sample: SyntheticWorldSample) -> list[dict[str, Any]]:
        """Serialize selected rows as JSON-safe Python records."""
        keys = list(sample.columns)
        return [
            {key: json_safe(np.asarray(sample.columns[key])[row_idx]) for key in keys}
            for row_idx in range(sample.row_count)
        ]

    @staticmethod
    def _export_pandas(sample: SyntheticWorldSample) -> pd.DataFrame:
        """Serialize selected columns as a pandas DataFrame."""
        import pandas as pd

        return pd.DataFrame({key: np.asarray(values) for key, values in sample.columns.items()})

    @staticmethod
    def _export_parquet(sample: SyntheticWorldSample) -> SyntheticWorldSample:
        """Serialize selected columns as genuine Parquet bytes or refuse the export."""
        try:
            import pyarrow as pa
            import pyarrow.parquet as pq
        except ModuleNotFoundError as exc:
            if exc.name is None or not exc.name.startswith("pyarrow"):
                raise
            raise ModuleNotFoundError(
                "Parquet export requires the optional dependency 'pyarrow'."
            ) from exc

        buffer = BytesIO()
        table_payload = pa.table(
            {key: np.asarray(values) for key, values in sample.columns.items()}
        )
        pq.write_table(table_payload, buffer)
        return SyntheticWorldSample(
            world_id=sample.world_id,
            family=sample.family,
            split=sample.split,
            seed=sample.seed,
            config_hash=sample.config_hash,
            row_count=sample.row_count,
            format=sample.format,
            columns={"parquet_bytes": buffer.getvalue()},
            metadata=sample.metadata,
        )

    def truth(
        self,
        *,
        query: TruthQuery | None = None,
        targets: Iterable[str] | None = None,
        prefixes: Iterable[str] | None = None,
        subset: Mapping[str, Any] | None = None,
    ) -> TruthManifest:
        if query is not None:
            if targets is not None or prefixes is not None or subset is not None:
                raise ValueError("truth_query_legacy_arguments_conflict")
            resolved_query = TruthQuery.model_validate(query)
        else:
            resolved_query = TruthQuery(
                targets=tuple(str(item) for item in (targets or ())),
                prefixes=tuple(str(item) for item in (prefixes or ())),
                subset=dict(subset or {}),
            )
        selected = select_truth_targets(self._materialized.truth_registry, resolved_query)
        return TruthManifest(
            world_id=self.spec.world_id,
            family=self.spec.family,
            world_spec_version=self.spec.world_spec_version,
            truth_schema_version=self.spec.truth_schema_version,
            seed=self.spec.seed,
            config_hash=self.spec.config_hash(),
            truth_policy=self.spec.truth.model_dump(mode="python"),
            available_targets=tuple(sorted(self._materialized.truth_registry)),
            target_families=_target_families(self._materialized.truth_registry),
            targets=selected,
        )

    def artifact(self, *, split: str = "train") -> WorldArtifact:
        rows = self._materialized.splits.get(split)
        if rows is None:
            raise KeyError(f"Unknown split {split!r}")
        latent_slice = _table_slice(self._materialized.latent_table, rows)
        observed_slice = _table_slice(self._materialized.observed_table, rows)
        truth_manifest = self.truth()
        latent_hash = _hash_payload(latent_slice)
        observed_hash = _hash_payload(observed_slice)
        truth_hash = _hash_payload(truth_manifest.targets)
        return WorldArtifact(
            world_id=self.spec.world_id,
            family=self.spec.family,
            world_spec_version=self.spec.world_spec_version,
            truth_schema_version=self.spec.truth_schema_version,
            artifact_schema_version=self.spec.artifact_schema_version,
            seed=self.spec.seed,
            config_hash=self.spec.config_hash(),
            split=split,
            row_count=int(rows.shape[0]),
            observed_columns=tuple(sorted(self._materialized.observed_table)),
            available_targets=tuple(sorted(self._materialized.truth_registry)),
            latent_hash=latent_hash,
            observed_hash=observed_hash,
            truth_hash=truth_hash,
            replay_key=f"{self.spec.world_id}:{self.spec.world_spec_version}:{self.spec.seed}:{self.spec.config_hash()}",
            latent_artifact_ref=_artifact_ref("latent", latent_hash),
            observed_artifact_ref=_artifact_ref("observed", observed_hash),
            truth_artifact_ref=_artifact_ref("truth", truth_hash),
            metadata=self._materialized.metadata,
        )

    def persist_sample(self, store: FileSystemCAS, *, split: str) -> ArtifactRef:
        """Persist one observed split with its exact generating specification.

        The stored sample is synthetic diagnostics input. It cannot establish
        external-world calibration or intervention effects.
        """
        from polisyos.core.artifacts import PutOptions, SchemaInfo, input_ref_from_artifact_ref
        from polisyos.core.canon import CanonSpec as CoreCanonSpec

        sample = self.sample(split=split, observed=True, format="python")
        if not isinstance(sample, SyntheticWorldSample) or sample.row_count == 0:
            raise ValueError("synthetic_world_persisted_sample_empty_or_untyped")
        spec_ref = store.put_json(
            self.spec.model_dump(mode="json"),
            PutOptions(
                kind=_SYNTHETIC_SPEC_KIND,
                media_type="application/json",
                schema=SchemaInfo(
                    name="polisyos.foundry.agent_sim.SyntheticWorldDGP",
                    version=self.spec.world_spec_version,
                ),
            ),
            canon_spec=CoreCanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
        return store.put_json(
            _sanitize_non_finite(sample.model_dump(mode="json")),
            PutOptions(
                kind=_SYNTHETIC_SAMPLE_KIND,
                media_type="application/json",
                schema=SchemaInfo(
                    name="polisyos.foundry.agent_sim.SyntheticWorldSample",
                    version=_SYNTHETIC_SCHEMA_VERSION,
                ),
                inputs=[input_ref_from_artifact_ref(spec_ref, role="world_spec")],
            ),
            canon_spec=CoreCanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )

    def fit_holdout_linear_model(
        self,
        store: FileSystemCAS,
        *,
        training_sample_ref: ArtifactRef,
        target_column: str,
        feature_columns: Iterable[str],
    ) -> ArtifactRef:
        """Fit and persist one replayable cross-sectional synthetic diagnostic."""
        from polisyos.core.artifacts import PutOptions, SchemaInfo, input_ref_from_artifact_ref
        from polisyos.core.canon import CanonSpec as CoreCanonSpec

        training, spec = _load_persisted_synthetic_sample(store, training_sample_ref)
        features = tuple(str(name) for name in feature_columns)
        coefficients = _fit_synthetic_linear_parameters(
            training, target_column=target_column, feature_columns=features
        )
        model = _SyntheticHoldoutLinearModel(
            training_sample_ref=training_sample_ref,
            world_id=training.world_id,
            config_hash=training.config_hash,
            target_column=target_column,
            feature_columns=features,
            coefficients=coefficients,
            training_row_count=training.row_count,
        )
        if training.world_id != spec.world_id or spec.family is not WorldFamily.CROSS_SECTIONAL:
            raise ValueError("synthetic_holdout_linear_training_spec_mismatch")
        return store.put_json(
            model.model_dump(mode="json"),
            PutOptions(
                kind=_SYNTHETIC_LINEAR_MODEL_KIND,
                media_type="application/json",
                schema=SchemaInfo(
                    name="polisyos.foundry.agent_sim.SyntheticHoldoutLinearModel",
                    version="1.0.0",
                ),
                inputs=[input_ref_from_artifact_ref(training_sample_ref, role="training_sample")],
            ),
            canon_spec=CoreCanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )

    def evaluate_fitted_holdout(
        self,
        store: FileSystemCAS,
        *,
        fitted_model_ref: ArtifactRef,
        heldout_sample_ref: ArtifactRef,
        group_by: Iterable[str] = (),
    ) -> EvaluationRun:
        """Reopen a train-bound model and score it against a disjoint held-out split."""
        model, training, training_spec = _load_persisted_synthetic_linear_model(
            store, fitted_model_ref
        )
        heldout, heldout_spec = _load_persisted_synthetic_sample(store, heldout_sample_ref)
        if (
            heldout.split != "test"
            or heldout_spec.model_dump(mode="json") != training_spec.model_dump(mode="json")
            or heldout.world_id != model.world_id
            or heldout.config_hash != model.config_hash
            or "unit_id" not in heldout.columns
        ):
            raise ValueError("synthetic_holdout_fitted_model_test_source_mismatch")
        training_ids = set(np.asarray(training.columns["unit_id"]).tolist())
        heldout_ids = set(np.asarray(heldout.columns["unit_id"]).tolist())
        if not training_ids.isdisjoint(heldout_ids):
            raise ValueError("synthetic_holdout_training_test_entities_overlap")
        predictions = {model.target_column: _predict_synthetic_linear_model(heldout, model)}
        run = self.evaluate_holdout(
            store,
            training_sample_ref=model.training_sample_ref,
            heldout_sample_ref=heldout_sample_ref,
            predictions=predictions,
            actual_columns={model.target_column: model.target_column},
            group_by=group_by,
            prediction_coordinates={"unit_id": heldout.columns["unit_id"]},
        )
        assert run.holdout_binding is not None
        binding = run.holdout_binding.model_copy(
            update={
                "fitted_model_ref": fitted_model_ref,
                "training_usage_status": "owner_recomputed_linear_fit",
            }
        )
        return run.model_copy(
            update={
                "holdout_binding": binding,
                "evaluation_policy": {
                    **run.evaluation_policy,
                    "training_usage_status": binding.training_usage_status,
                },
            }
        )

    def evaluate_holdout(
        self,
        store: FileSystemCAS,
        *,
        training_sample_ref: ArtifactRef,
        heldout_sample_ref: ArtifactRef,
        predictions: Mapping[str, Any],
        actual_columns: Mapping[str, str],
        group_by: Iterable[str] = (),
        prediction_coordinates: Mapping[str, Any] | None = None,
    ) -> EvaluationRun:
        """Score predictions against a fresh-read synthetic test sample.

        The training source must be the persisted ``train`` split and the
        scored source must be the persisted ``test`` split. Training use is
        recorded as ``consumer_asserted``; this diagnostic does not qualify a
        real-world method or policy recommendation. Predictions remain positional
        unless callers supply row coordinates. Supplied coordinates are checked
        against the selected test rows; their association with the predictions
        remains consumer-asserted.
        """
        if not isinstance(predictions, Mapping) or not predictions:
            raise ValueError("synthetic_holdout_predictions_missing")
        if not isinstance(actual_columns, Mapping) or set(actual_columns) != set(predictions):
            raise ValueError("synthetic_holdout_prediction_target_binding_mismatch")
        training, _training_spec = _load_persisted_synthetic_sample(store, training_sample_ref)
        heldout, heldout_spec = _load_persisted_synthetic_sample(store, heldout_sample_ref)
        if training.split != "train":
            raise ValueError("synthetic_holdout_training_split_not_train")
        if heldout.split != "test":
            raise ValueError("synthetic_holdout_scored_split_not_test")
        if (
            heldout.world_id != self.spec.world_id
            or heldout.config_hash != self.spec.config_hash()
            or heldout_spec.model_dump(mode="json") != self.spec.model_dump(mode="json")
        ):
            raise ValueError("synthetic_holdout_scored_world_mismatch")
        coordinate_binding = _prediction_coordinate_binding(heldout, prediction_coordinates)
        binding = _SyntheticHoldoutBinding(
            training_sample_ref=training_sample_ref,
            heldout_sample_ref=heldout_sample_ref,
            actual_columns=dict(actual_columns),
            predictions=json_safe(dict(predictions)),
            group_by=tuple(str(name) for name in group_by),
        )
        metrics, diagnostics = _compute_synthetic_holdout_metrics(
            binding,
            heldout,
            include_outcome_mae=True,
        )
        return EvaluationRun(
            world_id=heldout.world_id,
            queried_targets=tuple(sorted(binding.predictions)),
            metric_set=_SYNTHETIC_HOLDOUT_METRIC_SET_V2,
            metrics=metrics,
            evaluation_policy={
                "authority_purpose": binding.authority_purpose,
                "heldout_split": heldout.split,
                "training_usage_status": binding.training_usage_status,
                "metric_denominators": dict.fromkeys(binding.predictions, heldout.row_count),
                "prediction_coordinate_binding": coordinate_binding,
            },
            diagnostics=diagnostics,
            holdout_binding=binding,
        )

    @staticmethod
    def persist_evaluation(store: FileSystemCAS, run: EvaluationRun) -> ArtifactRef:
        """Persist one verified synthetic holdout diagnostic and its source refs."""
        from polisyos.core.artifacts import PutOptions, SchemaInfo, input_ref_from_artifact_ref
        from polisyos.core.canon import CanonSpec as CoreCanonSpec

        _verify_synthetic_holdout_evaluation(store, run)
        binding = run.holdout_binding
        if binding is None:
            raise ValueError("synthetic_holdout_binding_missing")
        return store.put_json(
            run.model_dump(mode="json"),
            PutOptions(
                kind=_SYNTHETIC_EVALUATION_KIND,
                media_type="application/json",
                schema=SchemaInfo(
                    name="polisyos.foundry.agent_sim.SyntheticHoldoutEvaluation",
                    version=_SYNTHETIC_SCHEMA_VERSION,
                ),
                inputs=[
                    input_ref_from_artifact_ref(
                        binding.training_sample_ref, role="training_sample"
                    ),
                    input_ref_from_artifact_ref(binding.heldout_sample_ref, role="heldout_sample"),
                    *(
                        [input_ref_from_artifact_ref(binding.fitted_model_ref, role="fitted_model")]
                        if binding.fitted_model_ref is not None
                        else []
                    ),
                ],
            ),
            canon_spec=CoreCanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )

    @staticmethod
    def read_evaluation(store: FileSystemCAS, ref: ArtifactRef) -> EvaluationRun:
        """Read and recompute one persisted synthetic holdout diagnostic."""
        from polisyos.core.artifacts import load_core_json_artifact

        if ref.kind != _SYNTHETIC_EVALUATION_KIND or ref.media_type != "application/json":
            raise ValueError("synthetic_holdout_evaluation_ref_invalid")
        if ref.manifest_profile_sha256 is None:
            raise ValueError("synthetic_holdout_evaluation_ref_unselected")
        if not store.verify(ref).ok:
            raise ValueError("synthetic_holdout_evaluation_cas_unverified")
        manifest = store.get_manifest(ref)
        if (
            manifest.kind != _SYNTHETIC_EVALUATION_KIND
            or manifest.media_type != "application/json"
            or manifest.artifact_schema is None
            or manifest.artifact_schema.name
            != "polisyos.foundry.agent_sim.SyntheticHoldoutEvaluation"
            or manifest.artifact_schema.version != _SYNTHETIC_SCHEMA_VERSION
        ):
            raise ValueError("synthetic_holdout_evaluation_schema_mismatch")
        run = EvaluationRun.model_validate(load_core_json_artifact(store, ref))
        _verify_synthetic_holdout_evaluation(store, run, manifest=manifest)
        return run

    @staticmethod
    def screen_holdout_group(
        store: FileSystemCAS,
        ref: ArtifactRef,
        *,
        group_column: str,
        group_values: tuple[int, ...],
        interval_target: str,
        max_overall_mae: float,
        max_group_mae: float,
        min_group_coverage: float,
    ) -> SyntheticHoldoutScreen:
        """Recompute an empirical group screen from one verified synthetic evaluation.

        A pass describes the scored sample only. It does not establish independence,
        identify a causal effect or authorize reuse on another population.
        """
        limits = (max_overall_mae, max_group_mae, min_group_coverage)
        if (
            any(type(value) not in (int, float) or not np.isfinite(value) for value in limits)
            or min(limits) < 0
            or min_group_coverage > 1
            or not group_values
            or any(type(value) is not int for value in group_values)
            or len(group_values) != len(set(group_values))
        ):
            raise ValueError("synthetic_holdout_screen_invalid_limits_or_group")
        run = SyntheticWorld.read_evaluation(store, ref)
        binding = run.holdout_binding
        if (
            binding is None
            or binding.group_by != (group_column,)
            or binding.actual_columns.get("outcome") != "outcome"
            or binding.actual_columns.get(interval_target) != "outcome"
            or "outcome.mae" not in run.metrics
            or f"{interval_target}.coverage" not in run.metrics
        ):
            raise ValueError("synthetic_holdout_screen_target_or_group_unavailable")

        train, train_spec = _load_persisted_synthetic_sample(store, binding.training_sample_ref)
        test, test_spec = _load_persisted_synthetic_sample(store, binding.heldout_sample_ref)
        design = train_spec.evaluation.spatial_holdout
        if design != test_spec.evaluation.spatial_holdout:
            raise ValueError("synthetic_holdout_screen_design_mismatch")
        if design is not None and (
            not set(train.columns["region_id"]).isdisjoint(test.columns["region_id"])
            or max(train.columns["time"]) >= min(test.columns["time"])
        ):
            raise ValueError("synthetic_holdout_screen_overlapping_partition")
        rule = None if design is None else design.screen
        if rule is not None and (
            group_column != "region_id"
            or rule
            != SpatialScreenRule(
                regions=group_values,
                interval_target=interval_target,
                max_overall_mae=max_overall_mae,
                max_group_mae=max_group_mae,
                min_group_coverage=min_group_coverage,
            )
        ):
            raise ValueError("synthetic_holdout_screen_rule_mismatch")

        def summarize(target: str, metric: str) -> tuple[float, int]:
            expected = set(group_values)
            total, count = 0.0, 0
            for row in run.diagnostics[target]["group_metrics"]:
                value = row["group"][group_column]
                if type(value) is not int:
                    raise ValueError("synthetic_holdout_screen_requires_integer_groups")
                if value in expected:
                    expected.remove(value)
                    total += row["metrics"][metric] * row["row_count"]
                    count += row["row_count"]
            if expected or not count:
                raise ValueError("synthetic_holdout_screen_incomplete_group")
            return total / count, count

        mae, count = summarize("outcome", "mae")
        # Count hits in the reopened rows. Weighted, rounded subgroup rates
        # need not reproduce an exact integer numerator at the decision boundary.
        selected = np.isin(test.columns[group_column], group_values)
        interval = binding.predictions[interval_target]
        actual = np.asarray(test.columns["outcome"], dtype=float)
        lower = np.asarray(interval["lower"], dtype=float)
        upper = np.asarray(interval["upper"], dtype=float)
        if count != int(np.count_nonzero(selected)):
            raise ValueError("synthetic_holdout_screen_denominator_mismatch")
        covered = int(np.count_nonzero(selected & (lower <= actual) & (actual <= upper)))
        coverage = covered / count
        overall = run.metrics["outcome.mae"]
        failed = tuple(
            name
            for name, violation in (
                ("overall_mae", overall > max_overall_mae),
                ("group_mae", mae > max_group_mae),
                ("group_coverage", coverage < min_group_coverage),
            )
            if violation
        )
        return SyntheticHoldoutScreen(
            evaluation_ref=ref,
            limits_source="world_design" if rule is not None else "consumer_asserted",
            group_column=group_column,
            group_values=group_values,
            interval_target=interval_target,
            max_overall_mae=max_overall_mae,
            max_group_mae=max_group_mae,
            min_group_coverage=min_group_coverage,
            row_count=run.diagnostics["outcome"]["denominator"],
            distinct_group_count=len(group_values),
            group_row_count=count,
            covered_row_count=covered,
            overall_mae=overall,
            group_mae=mae,
            group_coverage=coverage,
            failed_limits=failed,
        )

    def register_distributional_targets_for_split(
        self,
        *,
        store: FileSystemCAS,
        source_refs: Sequence[ArtifactRef],
        batch_ref: ArtifactRef,
        match_id: str,
        override_ref: ArtifactRef | None,
        as_of: date,
        sample_as_of: date,
        split: str,
        outcome_column: str,
        row_scope_ids: Sequence[str],
    ) -> dict[str, dict[str, Any]]:
        """Register scoped targets from one complete observed cross-sectional split.

        Each selected row is assigned to its declared synthetic scenario scope.
        The audit basis binds the sample day, source world, split, and row-to-scope
        mapping without altering the generated world.

        Args:
            store: Artifact store used to resolve source cohort evidence.
            source_refs: Selected source records for this synthetic calculation.
            batch_ref: Candidate batch containing the proposed source relationship.
            match_id: Identifier of the proposed relationship to resolve.
            override_ref: Current scoped review artifact, when one exists.
            as_of: Day used to evaluate the source transition window.
            sample_as_of: Declared day for this single-day synthetic sample.
            split: Explicit split whose complete observed rows supply the outcomes.
            outcome_column: Numeric observed outcome column to register.
            row_scope_ids: One exact source scope ID for each selected row.

        Returns:
            Distributional targets with cohort and world-sample audit bases.

        Raises:
            ValueError: If the world family, observed values, or row denominator
                does not match the declared synthetic sample and source scopes.
        """
        if self.spec.family is not WorldFamily.CROSS_SECTIONAL:
            raise ValueError("world_distributional_cohort_requires_cross_sectional")
        if not isinstance(split, str) or not split.strip():
            raise ValueError("world_distributional_split_invalid")
        if not isinstance(outcome_column, str) or not outcome_column.strip():
            raise ValueError("world_distributional_outcome_column_invalid")

        sample = self.sample(split=split, n=None, observed=True, format="python")
        if not isinstance(sample, SyntheticWorldSample):
            raise ValueError("world_distributional_observed_sample_invalid")
        if sample.row_count <= 0:
            raise ValueError("world_distributional_observed_sample_empty")
        if outcome_column not in sample.columns:
            raise ValueError("world_distributional_outcome_column_missing")

        raw_outcomes = np.asarray(sample.columns[outcome_column])
        if raw_outcomes.ndim != 1:
            raise ValueError("world_distributional_outcome_not_1d")
        if raw_outcomes.size != sample.row_count:
            raise ValueError("world_distributional_outcome_denominator_mismatch")
        if raw_outcomes.dtype.kind not in {"i", "u", "f"}:
            raise ValueError("world_distributional_outcome_not_numeric")
        outcomes = np.asarray(raw_outcomes, dtype=float)
        if not np.isfinite(outcomes).all():
            raise ValueError("world_distributional_outcome_non_finite")

        if isinstance(row_scope_ids, (str, bytes, bytearray)):
            raise ValueError("world_distributional_row_scope_ids_invalid")
        try:
            ordered_row_scopes = tuple(row_scope_ids)
        except TypeError as exc:
            raise ValueError("world_distributional_row_scope_ids_invalid") from exc
        if len(ordered_row_scopes) != sample.row_count:
            raise ValueError("world_distributional_row_scope_denominator_mismatch")
        if any(
            not isinstance(scope_id, str) or not scope_id.strip() for scope_id in ordered_row_scopes
        ):
            raise ValueError("world_distributional_row_scope_id_invalid")

        artifact = self.artifact(split=split)
        if (
            artifact.world_id != sample.world_id
            or artifact.family is not sample.family
            or artifact.seed != sample.seed
            or artifact.config_hash != sample.config_hash
            or artifact.split != sample.split
            or artifact.row_count != sample.row_count
        ):
            raise ValueError("world_distributional_sample_identity_mismatch")

        member_samples: dict[str, list[float]] = {}
        for scope_id, outcome in zip(ordered_row_scopes, outcomes, strict=True):
            member_samples.setdefault(scope_id, []).append(float(outcome))
        if sum(len(values) for values in member_samples.values()) != sample.row_count:
            raise ValueError("world_distributional_row_denominator_mismatch")

        from .targets.distributional import register_entity_distributional_targets

        targets = register_entity_distributional_targets(
            store=store,
            source_refs=source_refs,
            batch_ref=batch_ref,
            match_id=match_id,
            override_ref=override_ref,
            as_of=as_of,
            sample_as_of=sample_as_of,
            samples=member_samples,
        )
        subgroup_means = targets["distributional.subgroup_means"]
        scope_row_counts = dict(sorted(Counter(ordered_row_scopes).items()))
        world_sample_basis = {
            "world_id": sample.world_id,
            "family": sample.family.value,
            "seed": sample.seed,
            "config_hash": sample.config_hash,
            "split": sample.split,
            "row_count": sample.row_count,
            "observed_hash": artifact.observed_hash,
            "observed_artifact_ref": artifact.observed_artifact_ref,
            "outcome_column": outcome_column,
            "row_scope_ids": list(ordered_row_scopes),
            "scope_row_counts": scope_row_counts,
            "sample_basis_sha256": subgroup_means["sample_basis"]["sha256"],
            "cohort_resolution_sha256": _hash_payload(subgroup_means["cohort_resolution"]),
        }
        subgroup_means["world_sample_basis"] = {
            **world_sample_basis,
            "sha256": _hash_payload(world_sample_basis),
        }
        return targets

    def evaluate(
        self,
        *,
        predictions: Mapping[str, Any],
        metrics: str | Iterable[str] = "default",
        hooks: Iterable[str] | None = None,
    ) -> EvaluationRun:
        resolved_hooks = tuple(str(item) for item in (hooks or self.spec.evaluation.default_hooks))
        spatial_holdout = self.spec.evaluation.spatial_holdout
        screen = None if spatial_holdout is None else spatial_holdout.screen
        if screen is not None and screen.interval_target in predictions:
            self.truth(
                query=TruthQuery(
                    targets=(screen.interval_target,),
                    required_axis_values={"region_id": screen.regions},
                )
            )
        truth_manifest = self.truth(targets=predictions.keys())
        metric_payload: dict[str, float] = {}
        diagnostics: dict[str, Any] = {}
        plots: dict[str, Any] = {}

        if metrics == "default":
            resolved_metric_set = self.spec.evaluation.default_metric_set
            allowed_metrics: set[str] | None = None
        elif isinstance(metrics, str):
            resolved_metric_set = metrics
            allowed_metrics = {metrics}
        else:
            allowed_metrics = {str(item) for item in metrics}
            resolved_metric_set = ",".join(sorted(allowed_metrics))
        for target, prediction in predictions.items():
            truth_payload = truth_manifest.targets[target]
            resolved_prediction = prediction
            if (
                target == "ml.classification.probability"
                and isinstance(prediction, Mapping)
                and "labels" not in prediction
                and "ml.classification.label" in self._materialized.truth_registry
            ):
                resolved_prediction = {
                    **prediction,
                    "labels": self._materialized.truth_registry["ml.classification.label"][
                        "values"
                    ],
                }
            target_metrics, target_diagnostics = evaluate_prediction(
                target_name=target,
                truth_payload=truth_payload,
                prediction=resolved_prediction,
            )
            for metric_name, value in target_metrics.items():
                qualified_name = f"{target}.{metric_name}"
                if (
                    allowed_metrics is None
                    or metric_name in allowed_metrics
                    or qualified_name in allowed_metrics
                ):
                    metric_payload[qualified_name] = float(value)
            diagnostics[target] = {
                **target_diagnostics,
                **build_hook_diagnostics(
                    hooks=resolved_hooks,
                    target_name=target,
                    truth_payload=truth_payload,
                    prediction=resolved_prediction,
                    metrics=target_metrics,
                ),
            }
            plot_specs = build_plot_specs(
                target_name=target,
                truth_payload=truth_payload,
                prediction=resolved_prediction,
            )
            if plot_specs:
                plots[target] = plot_specs

        return EvaluationRun(
            world_id=self.spec.world_id,
            queried_targets=tuple(str(key) for key in predictions),
            metric_set=resolved_metric_set,
            metrics=metric_payload,
            evaluation_policy=self.spec.evaluation.model_dump(mode="python"),
            diagnostics=diagnostics,
            hooks=resolved_hooks,
            plots=plots,
        )


def phase0_seed_world_specs() -> tuple[SyntheticWorldDGP, ...]:
    """Default Phase-0 seed worlds spanning the required DGP classes."""
    return (
        SyntheticWorldDGP(
            world_id="sw.phase0.cross_sectional.calibrated.v1",
            family=WorldFamily.CROSS_SECTIONAL,
            seed=20260421,
            n_units=180,
            n_features=4,
            truth={"posterior_mode": "exact_posterior"},
            missingness={
                "mechanism": MissingnessMechanism.MAR,
                "rate": 0.07,
                "strength": 0.9,
                "targets": ("outcome", "feature_0"),
            },
            measurement={
                "kind": MeasurementErrorKind.CLASSICAL_ADDITIVE,
                "scale": 0.08,
                "targets": ("outcome", "feature_0", "feature_1"),
            },
            sampling={"kind": SamplingDesignKind.BERNOULLI, "inclusion_rate": 0.85},
            metadata={"phase": "phase0", "calibrated_world": True},
        ),
        SyntheticWorldDGP(
            world_id="sw.phase0.survey_repeated_cs.seed.v1",
            family=WorldFamily.SURVEY_REPEATED_CROSS_SECTION,
            seed=20260424,
            n_units=220,
            n_features=4,
            n_waves=4,
            n_strata=5,
            n_clusters=10,
            truth={"posterior_mode": "reference_posterior"},
            missingness={
                "mechanism": MissingnessMechanism.MAR,
                "rate": 0.05,
                "targets": ("outcome", "feature_0"),
            },
            measurement={
                "kind": MeasurementErrorKind.CLASSICAL_ADDITIVE,
                "scale": 0.06,
                "targets": ("outcome", "feature_0"),
            },
            sampling={
                "kind": SamplingDesignKind.STRATIFIED,
                "inclusion_rate": 0.7,
                "response_rate": 0.82,
                "n_strata": 5,
                "n_clusters": 10,
                "calibrate_weights": True,
            },
            intervention={"style": "survey_wave", "treatment_share": 0.5},
            metadata={"phase": "phase0"},
        ),
        SyntheticWorldDGP(
            world_id="sw.phase0.panel_dynamic.seed.v1",
            family=WorldFamily.PANEL_DYNAMIC,
            seed=20260422,
            n_units=72,
            n_features=3,
            n_periods=9,
            truth={"posterior_mode": "reference_posterior"},
            missingness={
                "mechanism": MissingnessMechanism.MCAR,
                "rate": 0.04,
                "targets": ("outcome",),
            },
            measurement={
                "kind": MeasurementErrorKind.CLASSICAL_ADDITIVE,
                "scale": 0.05,
                "targets": ("outcome",),
            },
            sampling={"kind": SamplingDesignKind.BERNOULLI, "inclusion_rate": 0.9},
            intervention={"style": "dynamic", "treatment_start_period": 4},
            metadata={"phase": "phase0"},
        ),
        SyntheticWorldDGP(
            world_id="sw.phase0.spatio_temporal.seed.v1",
            family=WorldFamily.SPATIO_TEMPORAL,
            seed=20260423,
            n_regions=10,
            n_periods=8,
            truth={"posterior_mode": "reference_posterior"},
            missingness={
                "mechanism": MissingnessMechanism.MCAR,
                "rate": 0.03,
                "targets": ("outcome",),
            },
            measurement={"kind": MeasurementErrorKind.NONE},
            sampling={"kind": SamplingDesignKind.BERNOULLI, "inclusion_rate": 0.95},
            intervention={"style": "spatial", "treatment_start_period": 4},
            metadata={"phase": "phase0"},
        ),
    )


def phase0_seed_benchmark_binding() -> BenchmarkSuiteBinding:
    """Benchmark-harness binding for the synthetic-world seed suite."""
    specs = phase0_seed_world_specs()
    return BenchmarkSuiteBinding(
        suite_id="synthetic_world_seed",
        benchmark_family="synthetic_world",
        case_ids=(
            "synthetic_world::cross_sectional_seed",
            "synthetic_world::survey_repeated_cs_seed",
            "synthetic_world::panel_dynamic_seed",
            "synthetic_world::spatio_temporal_seed",
        ),
        world_ids=tuple(spec.world_id for spec in specs),
    )


__all__ = [
    "SyntheticWorld",
    "phase0_seed_benchmark_binding",
    "phase0_seed_world_specs",
]
