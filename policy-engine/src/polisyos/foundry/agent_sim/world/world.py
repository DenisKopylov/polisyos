"""Synthetic-world orchestration layer."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from datetime import date
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, overload

import numpy as np

if TYPE_CHECKING:
    import pandas as pd

    from polisyos.core.artifacts.manifest import ArtifactRef
    from polisyos.core.artifacts.store import FileSystemCAS

from polisyos.ir.model_layer.canon import CanonSpec, content_hash, to_canonical_bytes

from .core.truth_api import select_truth_targets
from .evaluators import build_hook_diagnostics, build_plot_specs, evaluate_prediction
from .models import (
    BenchmarkSuiteBinding,
    EvaluationRun,
    MeasurementErrorKind,
    MissingnessMechanism,
    SamplingDesignKind,
    SyntheticWorldDGP,
    SyntheticWorldSample,
    TruthManifest,
    TruthQuery,
    WorldArtifact,
    WorldFamily,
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


def _table_slice(table: Mapping[str, np.ndarray], rows: np.ndarray) -> dict[str, np.ndarray]:
    return {name: np.asarray(values)[rows] for name, values in table.items()}


def _hash_payload(payload: Any) -> str:
    canonical = to_canonical_bytes(
        _sanitize_non_finite(json_safe(payload)), spec=CanonSpec(forbid_floats=False)
    )
    return content_hash(canonical, prefix=True)


def _artifact_ref(kind: str, digest: str) -> str:
    return f"synthetic-world://{kind}/{digest}"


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
        targets: Iterable[str] | None = None,
        prefixes: Iterable[str] | None = None,
        subset: Mapping[str, Any] | None = None,
    ) -> TruthManifest:
        query = TruthQuery(
            targets=tuple(str(item) for item in (targets or ())),
            prefixes=tuple(str(item) for item in (prefixes or ())),
            subset=dict(subset or {}),
        )
        selected = select_truth_targets(self._materialized.truth_registry, query)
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
