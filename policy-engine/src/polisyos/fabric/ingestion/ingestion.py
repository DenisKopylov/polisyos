"""Public fabric ingestion module API."""

from __future__ import annotations

import importlib
import json
import math
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, cast

from polisyos.common.async_tools import run_coro_sync
from polisyos.common.logger import get_logger
from polisyos.core.artifacts.manifest import ArtifactRef, input_ref_from_artifact_ref
from polisyos.core.canon import content_hash
from polisyos.core.contracts.fabric import EvidenceBundleRef, IngestionExecutionContext
from polisyos.core.observability import get_metrics, get_tracer
from polisyos.fabric._adapters.observability import FABRIC_TRACE_NAMES
from polisyos.fabric.connectors.base import ConnectionConfig, _bind_fetch_source_namespace
from polisyos.fabric.connectors.cache.policy import (
    PolicyRegistry,
    SmartExpiryPolicy,
    StaticDataPolicy,
    TTLPolicy,
    VolatileDataPolicy,
)
from polisyos.fabric.connectors.cache.store import ConnectorCacheStore
from polisyos.fabric.connectors.registry import ConnectorRegistry
from polisyos.fabric.connectors.types import FetchError
from polisyos.fabric.data_plane.quarantine import (
    QuarantineRecord,
    persist_quarantine_record,
)
from polisyos.fabric.data_plane.schema_rows import row_schema_violations
from polisyos.fabric.data_plane.tabular import payload_to_dataframe
from polisyos.fabric.data_plane.temporal import parse_datetime_utc, utc_now
from polisyos.fabric.evidence import (
    build_evidence_bundle,
    persist_evidence_bundle,
    persist_provenance_graph,
)
from polisyos.fabric.ingestion.ingestion_providers import (
    ArtifactStoreFactory,
    IngestionDependencies,
    IngestionStoreBindingError,
    _BatchConnectorRegistry,
    _BatchIngestionDependencies,
    resolve_ingestion_cache_namespace,
    resolve_ingestion_dependencies,
    resolve_ingestion_sidecar_scope,
    resolve_ingestion_store,
)
from polisyos.fabric.provenance.core import (
    ActivityType,
    AgentType,
    EntityType,
    ProvenanceActivity,
    ProvenanceAgent,
    ProvenanceCoreGraph,
    ProvenanceEntity,
)
from polisyos.fabric.provenance.lineage import FabricLineageTracker
from polisyos.ir.connectors import AnyFetchResult, FetchRequest, FetchResult

if TYPE_CHECKING:
    from pandas import DataFrame

    from polisyos.core.artifacts import ArtifactStore, RootedArtifactStore
    from polisyos.core.observability import MetricsRegistry, PolicyOSTracer
    from polisyos.fabric.connectors import RawHTTPResponseObserver
    from polisyos.fabric.connectors._registry_models import _ConnectorRegistrationBinding
    from polisyos.fabric.connectors.base import SourceConnectorInstance
    from polisyos.fabric.connectors.cache import CacheFetchReceipt
    from polisyos.fabric.connectors.contracts import DataSchema
    from polisyos.fabric.connectors.transform.pipeline import (
        CompiledPipeline,
        TransformContext,
        TransformResult,
    )
    from polisyos.fabric.data_plane.streaming import StreamSchemaBinding
    from polisyos.fabric.storage.tenant_cas import TenantSidecarScope

logger = get_logger(__name__)


class _TransformPipeline(Protocol):
    """Minimum allowlisted pipeline behavior used by connector ingestion."""

    def compile(self) -> CompiledPipeline: ...

    def apply(
        self,
        data: DataFrame,
        context: TransformContext | None = None,
    ) -> TransformResult: ...


TransformPipelineFactory = Callable[[], _TransformPipeline]
PreTransformFetchResultSink = Callable[[str, str, FetchRequest, AnyFetchResult], None]
FetchRequestTransform = Callable[[str, FetchRequest], FetchRequest]
RawFetchResultSink = PreTransformFetchResultSink
PersistedFetchResultSink = Callable[
    [str, str, FetchRequest, AnyFetchResult, AnyFetchResult, ArtifactRef, EvidenceBundleRef],
    None,
]
FetchFailureSink = Callable[[str, str, str], None]
_TRANSFORM_PIPELINE_REGISTRY: dict[str, TransformPipelineFactory] = {}


def _require_text(raw: Mapping[str, object], field: str) -> str:
    value = raw.get(field)
    if isinstance(value, str):
        normalized = value.strip()
        if normalized:
            return normalized
    raise ValueError(f"connector manifest field {field!r} must be a non-empty string")


def _optional_text(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        normalized = value.strip()
        return normalized or None
    return str(value).strip() or None


def _optional_bool(value: object) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    raise ValueError(f"Expected bool-compatible value, got {value!r}")


def _coerce_filter_map(value: object) -> dict[str, list[str]]:
    if not isinstance(value, Mapping):
        raise ValueError("connector manifest field 'filters' must be a mapping")

    def _is_filter_scalar(item: object) -> bool:
        return type(item) in (str, int, bool) or (type(item) is float and math.isfinite(item))

    normalized: dict[str, list[str]] = {}
    for key, raw_values in value.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError("connector manifest filter keys must be non-empty strings")
        if raw_values is None:
            raise ValueError(f"connector manifest filter {key!r} must not be null")
        if isinstance(raw_values, list):
            if any(not _is_filter_scalar(item) for item in raw_values):
                raise ValueError(f"connector manifest filter {key!r} has an invalid value")
            normalized[key] = [str(item) for item in raw_values]
        elif _is_filter_scalar(raw_values):
            normalized[key] = [str(raw_values)]
        else:
            raise ValueError(f"connector manifest filter {key!r} has an invalid value")
    return normalized


def _optional_int(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"Expected integer-compatible value, got {value!r}")
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        normalized = value.strip()
        if normalized:
            return int(normalized)
    raise ValueError(f"Expected integer-compatible value, got {value!r}")


def _load_yaml_document(text: str) -> object:
    yaml_module = importlib.import_module("yaml")
    safe_load = getattr(yaml_module, "safe_load", None)
    if not callable(safe_load):  # pragma: no cover - defensive import contract
        raise RuntimeError("PyYAML safe_load is unavailable")
    return safe_load(text)


def _is_dataframe_like(value: object) -> bool:
    return hasattr(value, "to_dict") and hasattr(value, "columns")


@dataclass(frozen=True, slots=True)
class DatasetFetchSpec:
    """Describe one dataset request for a connector ingestion run.

    The specification carries connector and dataset identifiers, optional
    filters and date bounds, and optional retry and page-size hints. It can be
    parsed from and serialized to the connector manifest mapping; it does not
    perform the fetch itself.
    """

    connector_id: str
    dataset_id: str
    filters: dict[str, list[str]] = field(default_factory=dict)
    date_start: str | None = None
    date_end: str | None = None
    retryable: bool | None = None
    page_size: int | None = None

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> DatasetFetchSpec:
        filters = _coerce_filter_map(raw["filters"]) if "filters" in raw else {}
        return cls(
            connector_id=_require_text(raw, "connector_id"),
            dataset_id=_require_text(raw, "dataset_id"),
            filters=filters,
            date_start=_optional_text(raw.get("date_start")),
            date_end=_optional_text(raw.get("date_end")),
            retryable=_optional_bool(raw.get("retryable")),
            page_size=_optional_int(raw.get("page_size")),
        )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "connector_id": self.connector_id,
            "dataset_id": self.dataset_id,
            "filters": self.filters,
        }
        if self.date_start is not None:
            payload["date_start"] = self.date_start
        if self.date_end is not None:
            payload["date_end"] = self.date_end
        if self.retryable is not None:
            payload["retryable"] = self.retryable
        if self.page_size is not None:
            payload["page_size"] = self.page_size
        return payload


@dataclass(frozen=True, slots=True)
class ConnectorManifestSpec:
    """Hold the dataset requests and run-level options in a connector manifest.

    Dataset entries are represented as :class:`DatasetFetchSpec` instances.
    The remaining fields describe an optional transform DAG, whether local
    transform resolution is allowed, a cache policy, and retry policy data.
    Parsing validates the dataset-list and retry-policy container shapes and
    defaults the dataset list and local-transform permission when omitted; the
    manifest itself does not execute ingestion. Its local-transform flag is a
    caller-supplied opt-in, not an attestation that a local Python transform is
    safe.
    """

    datasets: list[DatasetFetchSpec] = field(default_factory=list)
    transform_dag: str | None = None
    allow_local_transform_dag: bool = False
    cache_policy: str | None = None
    retry_policy: dict[str, Any] | None = None

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> ConnectorManifestSpec:
        if "datasets" not in raw:
            datasets: list[DatasetFetchSpec] = []
        else:
            raw_datasets = raw["datasets"]
            if not isinstance(raw_datasets, list):
                raise ValueError("connector manifest 'datasets' must be a list of mappings")
            datasets = []
            for index, dataset in enumerate(raw_datasets):
                if not isinstance(dataset, Mapping):
                    raise ValueError(
                        f"connector manifest 'datasets' entries must be mappings (index {index})"
                    )
                datasets.append(DatasetFetchSpec.from_mapping(dataset))

        retry_policy = raw.get("retry_policy")
        if retry_policy is not None and not isinstance(retry_policy, Mapping):
            raise ValueError("connector manifest field 'retry_policy' must be a mapping")
        normalized_retry_policy = dict(retry_policy) if isinstance(retry_policy, Mapping) else None
        if "allow_local_transform_dag" in raw:
            allow_local_transform_dag = _optional_bool(raw["allow_local_transform_dag"])
            if allow_local_transform_dag is None:
                raise ValueError(
                    "connector manifest field 'allow_local_transform_dag' must be boolean"
                )
        else:
            allow_local_transform_dag = False
        return cls(
            datasets=datasets,
            transform_dag=_optional_text(raw.get("transform_dag")),
            allow_local_transform_dag=allow_local_transform_dag,
            cache_policy=_optional_text(raw.get("cache_policy")),
            retry_policy=normalized_retry_policy,
        )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "datasets": [dataset.to_dict() for dataset in self.datasets],
            "allow_local_transform_dag": self.allow_local_transform_dag,
        }
        if self.transform_dag is not None:
            payload["transform_dag"] = self.transform_dag
        if self.cache_policy is not None:
            payload["cache_policy"] = self.cache_policy
        if self.retry_policy is not None:
            payload["retry_policy"] = dict(self.retry_policy)
        return payload


def _canon_scalar(value: object) -> object:
    """Convert non-canonical scalars (e.g. float) to canonical-friendly values."""
    if isinstance(value, float):
        return str(value)
    return value


def _load_manifest_file(path: Path) -> dict[str, Any]:
    suffix = path.suffix.lower()
    text = path.read_text(encoding="utf-8")
    data = _load_yaml_document(text) if suffix in {".yml", ".yaml"} else json.loads(text)
    if not isinstance(data, dict):
        raise ValueError(f"Connector manifest file must map to a dict: {path}")
    return cast("dict[str, Any]", data)


def _connector_manifest_mapping(
    manifest: Mapping[str, object] | Path | str,
) -> Mapping[str, object]:
    """Load one manifest mapping and validate its optional document wrapper."""
    if isinstance(manifest, (str, Path)):
        path = Path(manifest)
        if not path.exists():
            raise FileNotFoundError(f"Connector manifest not found: {path}")
        raw: Mapping[str, object] = _load_manifest_file(path)
    elif isinstance(manifest, Mapping):
        raw = manifest
    else:
        raise TypeError("connector_manifest must be a mapping, Path, or str")

    if "connector_manifest" in raw:
        wrapped = raw["connector_manifest"]
        if not isinstance(wrapped, Mapping):
            raise ValueError("connector manifest field 'connector_manifest' must be a mapping")
        raw = wrapped
    return raw


def _normalize_connector_manifest(
    manifest: Mapping[str, object] | Path | str | ConnectorManifestSpec,
) -> ConnectorManifestSpec:
    if isinstance(manifest, ConnectorManifestSpec):
        return manifest
    return ConnectorManifestSpec.from_mapping(_connector_manifest_mapping(manifest))


def _build_cache_registry(policy_spec: str | None) -> PolicyRegistry:
    if not policy_spec or policy_spec == "default":
        return PolicyRegistry()

    if policy_spec.startswith("ttl:"):
        raw = policy_spec.split(":", 1)[1].strip()
        try:
            seconds = int(raw)
        except ValueError:
            logger.warning("Invalid ttl cache_policy: %s", policy_spec)
            return PolicyRegistry()
        return PolicyRegistry(default_policy=TTLPolicy(ttl=timedelta(seconds=seconds)))

    if policy_spec == "static":
        return PolicyRegistry(default_policy=StaticDataPolicy())
    if policy_spec == "volatile":
        return PolicyRegistry(default_policy=VolatileDataPolicy())
    if policy_spec == "smart":
        return PolicyRegistry(default_policy=SmartExpiryPolicy())

    logger.warning("Unknown cache_policy '%s' — falling back to default.", policy_spec)
    return PolicyRegistry()


def register_transform_pipeline(name: str, builder: TransformPipelineFactory) -> None:
    """Register an allowlisted ingestion transform pipeline."""
    key = str(name or "").strip().lower()
    if not key:
        raise ValueError("transform pipeline name must not be empty")
    _TRANSFORM_PIPELINE_REGISTRY[key] = builder


def _validate_transform_pipeline_instance(pipeline: object) -> _TransformPipeline:
    from polisyos.fabric.connectors.transform.pipeline import TransformPipeline

    if not isinstance(pipeline, TransformPipeline):
        raise TypeError("transform_dag must produce a TransformPipeline instance")
    return pipeline


def _load_local_transform_pipeline(transform_dag: str) -> _TransformPipeline:
    import importlib.util

    path = Path(transform_dag)
    if not path.exists():
        raise FileNotFoundError(f"transform_dag not found: {transform_dag}")

    module_name = f"polisyos_transform_dag_{path.stem}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ValueError(f"Could not load transform_dag: {transform_dag}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    pipeline = getattr(module, "PIPELINE", None)
    if pipeline is None and hasattr(module, "build_pipeline"):
        pipeline = module.build_pipeline()
    if pipeline is None:
        raise ValueError("transform_dag must define PIPELINE or build_pipeline()")
    return _validate_transform_pipeline_instance(pipeline)


def _load_transform_pipeline(
    transform_dag: str | None,
    *,
    allow_local_trust: bool = False,
) -> _TransformPipeline | None:
    if not transform_dag:
        return None

    key = str(transform_dag).strip().lower()
    if key in _TRANSFORM_PIPELINE_REGISTRY:
        return _validate_transform_pipeline_instance(_TRANSFORM_PIPELINE_REGISTRY[key]())

    path = Path(transform_dag)
    if path.exists():
        if not allow_local_trust:
            raise ValueError(
                "Local transform_dag Python loading is disabled by default because it "
                "executes arbitrary code. Register an allowlisted transform pipeline "
                "or set allow_local_transform_dag=true only for trusted local manifests."
            )
        logger.warning(
            "Loading trusted local transform_dag from %s. This executes Python and "
            "should only be enabled for local, trusted manifests.",
            transform_dag,
        )
        return _load_local_transform_pipeline(transform_dag)

    raise ValueError(
        f"Unknown transform_dag '{transform_dag}'. Register it in the transform registry "
        "or provide a trusted local file with allow_local_transform_dag=true."
    )


def _build_identity_transform_pipeline() -> _TransformPipeline:
    from polisyos.fabric.connectors.transform.pipeline import TransformPipeline

    return TransformPipeline()


register_transform_pipeline("identity", _build_identity_transform_pipeline)


def _pipeline_supports_row_isolation(pipeline: _TransformPipeline | None) -> bool:
    if pipeline is None:
        return False
    try:
        compiled = pipeline.compile()
    except Exception:
        return False
    safe_classes = {
        "NormalizationTransform",
        "ValidationTransform",
        "FilterTransform",
        "CodeHarmonizationTransform",
        "ImputationTransform",
    }
    return all(stage.transform.__class__.__name__ in safe_classes for stage in compiled.stages)


def _persist_quarantine_entry(
    *,
    cas_store: RootedArtifactStore | None,
    source: str,
    reason: str,
    severity: str,
    raw_payload: object,
    schema_version: str | None,
    traceback_class: str | None,
    trace_id: str,
    downstream_impacts: tuple[str, ...],
    context: dict[str, Any],
    input_artifact_ids: list[str] | None = None,
    validation_schema: DataSchema | None = None,
    execution_context: IngestionExecutionContext | None = None,
) -> str | None:
    if cas_store is None:
        return None
    if execution_context is not None:
        context = {
            **context,
            "execution_context": execution_context.model_dump(mode="json"),
        }
    ref = persist_quarantine_record(
        cas_store,
        record=QuarantineRecord.new(
            reason=reason,
            severity=severity,
            source=source,
            schema_version=schema_version,
            traceback_class=traceback_class,
            trace_id=trace_id,
            downstream_impacts=downstream_impacts,
            context=context,
        ),
        raw_payload=raw_payload,
        validation_schema=validation_schema,
        input_artifact_ids=input_artifact_ids or [],
        selected_inputs=(
            [
                input_ref_from_artifact_ref(
                    execution_context.selected_record_session_ref,
                    role="fabric.ingestion.record_session",
                )
            ]
            if execution_context is not None
            and execution_context.selected_record_session_ref is not None
            else ()
        ),
    )
    return str(ref.artifact_id)


def _rows_from_payload(
    payload: object,
) -> tuple[list[Any] | None, str | None, list[str] | None]:
    if _is_dataframe_like(payload):
        rows = cast("Any", payload).to_dict(orient="records")
        columns = [str(col) for col in cast("Any", payload).columns]
        if isinstance(rows, list):
            return rows, "dataframe", columns
    if isinstance(payload, list):
        return list(payload), "records", None
    return None, None, None


def _rows_to_payload(kind: str, rows: list[Any], columns: list[str] | None) -> object:
    if kind == "dataframe":
        pandas_module = importlib.import_module("pandas")
        return cast("Any", pandas_module).DataFrame(rows, columns=columns)
    return rows


def _sanitize_fetch_result(
    result: FetchResult[Any],
    *,
    connector_id: str,
    dataset_id: str,
    cas_store: RootedArtifactStore | None = None,
    execution_context: IngestionExecutionContext | None = None,
    schema_binding: StreamSchemaBinding | None = None,
) -> tuple[FetchResult[Any], list[str], int]:
    rows, payload_kind, columns = _rows_from_payload(result.data)
    if rows is None or payload_kind is None:
        return result, [], 0

    schema = schema_binding.schema if schema_binding is not None else None
    signature_counts = Counter(
        tuple(sorted(str(key) for key in row))
        for row in rows
        if schema is None and isinstance(row, dict)
    )
    expected_keys = max(
        signature_counts,
        key=lambda item: (signature_counts[item], -len(item), item),
        default=(),
    )

    valid_rows: list[Any] = []
    warnings: list[str] = []
    quarantined = 0
    for index, row in enumerate(rows):
        reason: str | None = None
        context: dict[str, Any] = {"row_index": index}

        if schema_binding is not None:
            context["schema_binding"] = schema_binding.snapshot()
        if not isinstance(row, dict):
            reason = "poison_row"
            context["message"] = "payload row is not a JSON object"
            context["field_violations"] = {"": "schema_type_mismatch"}
        elif expected_keys and tuple(sorted(str(key) for key in row)) != expected_keys:
            reason = "invalid_schema_row"
            context["expected_fields"] = list(expected_keys)
            context["actual_fields"] = sorted(str(key) for key in row)
        else:
            violations = row_schema_violations(row, schema)
            if violations:
                context["field_violations"] = violations
                invalid_numbers = sorted(
                    path for path, code in violations.items() if code == "schema_non_finite"
                )
                reason = "non_finite_metric" if invalid_numbers else "invalid_schema_row"
                if invalid_numbers:
                    context["fields"] = invalid_numbers

        if reason is None:
            valid_rows.append(row)
            continue

        quarantined += 1
        warning = f"quarantined {connector_id}:{dataset_id} row {index} because of {reason}"
        warnings.append(warning)
        _persist_quarantine_entry(
            cas_store=cas_store,
            source=f"connector.fetch:{connector_id}:{dataset_id}",
            reason=reason,
            severity="error",
            raw_payload=row,
            schema_version=str(schema.version) if schema is not None else result.schema_version,
            validation_schema=schema,
            traceback_class=None,
            trace_id=f"{connector_id}:{dataset_id}:row:{index}",
            downstream_impacts=(
                "connector_ingestion",
                "connector_cache",
                "evidence_bundle",
                "data_snapshot",
            ),
            context=context,
            execution_context=execution_context,
        )

    if quarantined == 0:
        return result, [], 0

    total_rows = max(len(rows), 1)
    cleaned_payload = _rows_to_payload(payload_kind, valid_rows, columns)
    updated_quality_flags = frozenset(set(result.quality_flags).union({"quarantine_applied"}))
    cleaned_result = result.model_copy(
        update={
            "data": cleaned_payload,
            "row_count": len(valid_rows),
            "completeness": min(result.completeness, len(valid_rows) / total_rows),
            "quality_flags": updated_quality_flags,
        }
    )
    return cleaned_result, warnings, quarantined


def _apply_transform_pipeline(
    result: FetchResult[Any],
    pipeline: _TransformPipeline | None,
    *,
    connector_id: str,
    dataset_id: str,
    cas_store: RootedArtifactStore | None = None,
    execution_context: IngestionExecutionContext | None = None,
) -> tuple[FetchResult[Any], ProvenanceCoreGraph | None, list[str], int]:
    if pipeline is None:
        return result, None, [], 0

    df = payload_to_dataframe(result.data)
    if df is None:
        logger.warning("transform_dag skipped (unsupported payload type)")
        return result, None, [], 0

    context = None
    tracker: FabricLineageTracker | None = None
    try:
        from polisyos.fabric.connectors.transform.pipeline import TransformContext

        tracker = FabricLineageTracker(
            graph_id=(
                f"connector_transform_{connector_id}_{dataset_id}_"
                f"{result.version.value or 'noversion'}"
            ),
            metadata={
                "connector_id": connector_id,
                "dataset_id": dataset_id,
                "schema_id": result.schema_id or "",
                "schema_version": result.schema_version or "",
            },
        )
        tracker.register_source_dataset(
            connector_id=connector_id,
            dataset_id=dataset_id,
            fields=[str(column) for column in df.columns],
            schema_id=result.schema_id,
        )
        context = TransformContext(
            metadata={"lineage_tracker": tracker},
        )
    except Exception:
        context = None

    try:
        transform_result = pipeline.apply(df, context=context)
        if transform_result.warnings:
            logger.warning("transform_dag warnings: %s", transform_result.warnings)
        data = transform_result.data
        return (
            result.model_copy(update={"data": data, "row_count": len(data)}),
            tracker.graph if tracker is not None else None,
            list(transform_result.warnings),
            0,
        )
    except Exception as exc:
        if not _pipeline_supports_row_isolation(pipeline):
            raise

        warnings = [
            (
                f"transform_dag row isolation fallback for {connector_id}:{dataset_id} "
                f"after {type(exc).__name__}"
            )
        ]
        good_frames: list[Any] = []
        quarantined = 0
        for index in range(len(df)):
            row_frame = df.iloc[[index]].copy()
            try:
                row_result = pipeline.apply(row_frame, context=context)
                good_frames.append(row_result.data)
            except Exception as row_exc:
                quarantined += 1
                warnings.append(
                    f"quarantined transform row {index} for {connector_id}:{dataset_id} "
                    f"({type(row_exc).__name__})"
                )
                _persist_quarantine_entry(
                    cas_store=cas_store,
                    source=f"connector.transform:{connector_id}:{dataset_id}",
                    reason="transform_error",
                    severity="error",
                    raw_payload=row_frame.to_dict(orient="records"),
                    schema_version=result.schema_version,
                    traceback_class=type(row_exc).__name__,
                    trace_id=f"{connector_id}:{dataset_id}:transform:{index}",
                    downstream_impacts=(
                        "connector_ingestion",
                        "connector_cache",
                        "evidence_bundle",
                        "data_snapshot",
                    ),
                    context={
                        "row_index": index,
                        "message": str(row_exc),
                        "pipeline_stages": [stage.name for stage in pipeline.compile().stages],
                    },
                    execution_context=execution_context,
                )

        data = (
            cast("Any", importlib.import_module("pandas")).concat(
                good_frames,
                ignore_index=True,
            )
            if good_frames
            else df.iloc[0:0].copy()
        )
        return (
            result.model_copy(update={"data": data, "row_count": len(data)}),
            tracker.graph if tracker is not None else None,
            warnings,
            quarantined,
        )


def _parse_optional_datetime(value: str | None) -> datetime | None:
    if value is None:
        return None
    return parse_datetime_utc(value, what="manifest datetime")


def _sync_fetch(
    registry: _BatchConnectorRegistry,
    connector_id: str,
    connector: SourceConnectorInstance[Any],
    request: FetchRequest,
    *,
    connection_config: ConnectionConfig | None = None,
    raw_http_response_observer: RawHTTPResponseObserver | None = None,
    _live_acquire_permit: object | None = None,
    _registration_binding: _ConnectorRegistrationBinding | None = None,
) -> FetchResult[Any]:
    async def _do_fetch() -> FetchResult[Any]:
        config = connection_config
        if config is None:
            entry = registry.get_entry(connector_id)
            if entry.default_config is None:
                raise ValueError(f"No default_config registered for connector '{connector_id}'")
            config = entry.default_config
        if _live_acquire_permit is None:
            if _registration_binding is None:
                handle = await registry.get_connection(connector_id, config)
            else:
                handle = await registry.get_connection(
                    connector_id,
                    config,
                    _registration_binding=_registration_binding,
                )
        else:
            if _registration_binding is None:
                handle = await registry._get_connection_with_live_permit(
                    connector_id,
                    config,
                    dataset_id=request.dataset_id,
                    permit=_live_acquire_permit,
                )
            else:
                handle = await registry._get_connection_with_live_permit(
                    connector_id,
                    config,
                    dataset_id=request.dataset_id,
                    permit=_live_acquire_permit,
                    _registration_binding=_registration_binding,
                )
        remove_observer: Callable[[Any], None] | None = None
        try:
            if raw_http_response_observer is not None:
                from polisyos.fabric.connectors.sources.http_base import (
                    _install_raw_http_response_observer,
                    _remove_raw_http_response_observer,
                )

                _install_raw_http_response_observer(handle, raw_http_response_observer)
                remove_observer = _remove_raw_http_response_observer
            return await connector.fetch(handle, request)
        finally:
            try:
                if remove_observer is not None:
                    remove_observer(handle)
            finally:
                await registry.release_connection(connector_id, handle)

    async def _do_scoped_fetch() -> FetchResult[Any]:
        # Acquisition may perform connector-owned HTTP health checks, and
        # release may close a transport. They belong to the same selected source.
        with _bind_fetch_source_namespace(connector_id, request.dataset_id):
            return await _do_fetch()

    return run_coro_sync(_do_scoped_fetch())


def _sync_fetch_with_receipt(
    registry: _BatchConnectorRegistry,
    connector_id: str,
    connector: SourceConnectorInstance[Any],
    request: FetchRequest,
    *,
    connection_config: ConnectionConfig | None = None,
    cas_store: RootedArtifactStore | None = None,
    raw_http_response_observer: RawHTTPResponseObserver | None = None,
    _live_acquire_permit: object | None = None,
    _registration_binding: _ConnectorRegistrationBinding | None = None,
) -> tuple[FetchResult[Any], CacheFetchReceipt]:
    """Fetch through the registry's cache proxy and retain its actual write receipt."""
    from polisyos.fabric.connectors.cache import (
        CacheFetchReceipt,
        CachingConnectorProxy,
        capture_cache_source_intent,
        verify_selected_cache_payload_ref,
    )

    if not isinstance(connector, CachingConnectorProxy):
        raise TypeError("connector_cache_receipt_requires_caching_proxy")
    if connector.connector_id != connector_id:
        raise ValueError("connector_cache_fetch_receipt_owner_mismatch")

    async def _do_fetch() -> tuple[FetchResult[Any], CacheFetchReceipt]:
        config = connection_config
        if config is None:
            entry = registry.get_entry(connector_id)
            if entry.default_config is None:
                raise ValueError(f"No default_config registered for connector '{connector_id}'")
            config = entry.default_config
        if _live_acquire_permit is None:
            if _registration_binding is None:
                handle = await registry.get_connection(connector_id, config)
            else:
                handle = await registry.get_connection(
                    connector_id,
                    config,
                    _registration_binding=_registration_binding,
                )
        else:
            if _registration_binding is None:
                handle = await registry._get_connection_with_live_permit(
                    connector_id,
                    config,
                    dataset_id=request.dataset_id,
                    permit=_live_acquire_permit,
                )
            else:
                handle = await registry._get_connection_with_live_permit(
                    connector_id,
                    config,
                    dataset_id=request.dataset_id,
                    permit=_live_acquire_permit,
                    _registration_binding=_registration_binding,
                )
        remove_observer: Callable[[Any], None] | None = None
        try:
            selected_intent = capture_cache_source_intent(
                handle,
                request,
                expected_connector_id=connector_id,
            )
            if raw_http_response_observer is not None:
                from polisyos.fabric.connectors.sources.http_base import (
                    _install_raw_http_response_observer,
                    _remove_raw_http_response_observer,
                )

                _install_raw_http_response_observer(handle, raw_http_response_observer)
                remove_observer = _remove_raw_http_response_observer
            receipt = await connector.fetch_with_receipt(
                handle,
                request,
                require_selected_profile=True,
            )
            if not isinstance(receipt, CacheFetchReceipt):
                raise TypeError("connector_cache_fetch_receipt_invalid")
            if receipt.lookup_outcome not in {"hit", "miss"}:
                raise ValueError("connector_cache_fetch_receipt_outcome_invalid")
            if receipt.selected_intent != selected_intent:
                raise ValueError("connector_cache_fetch_receipt_owner_mismatch")
            if receipt.lookup_outcome == "hit" and receipt.cache_result is None:
                raise ValueError("connector_cache_hit_receipt_missing_payload")
            if receipt.cache_result is not None:
                if cas_store is None:
                    raise ValueError("connector_cache_receipt_store_unavailable")
                metadata = receipt.cache_result.metadata
                expected_source_scope = handle.config.cache_scope_fingerprint
                payload_ref = receipt.payload_ref
                if (
                    receipt.cache_result.result is not receipt.result
                    or metadata.request_key != request.request_key
                    or metadata.source_scope_fingerprint != expected_source_scope
                    or metadata.dataset_id != request.dataset_id
                    or metadata.connector_id != connector.connector_id
                ):
                    raise ValueError("connector_cache_fetch_receipt_owner_mismatch")
                if payload_ref is None or payload_ref != metadata.payload_ref:
                    raise ValueError("connector_cache_fetch_receipt_ref_binding_mismatch")
                if cas_store is None or not verify_selected_cache_payload_ref(
                    cas_store,
                    payload_ref,
                    connector_id=connector.connector_id,
                    request=request,
                    source_config=handle.config,
                    result=receipt.result,
                ):
                    raise ValueError("connector_cache_fetch_receipt_payload_binding_invalid")
            return receipt.result, receipt
        finally:
            try:
                if remove_observer is not None:
                    remove_observer(handle)
            finally:
                await registry.release_connection(connector_id, handle)

    async def _do_scoped_fetch() -> tuple[FetchResult[Any], CacheFetchReceipt]:
        with _bind_fetch_source_namespace(connector_id, request.dataset_id):
            return await _do_fetch()

    return run_coro_sync(_do_scoped_fetch())


def _cache_payload_ref_matches_result(
    cas_store: ArtifactStore | None,
    payload_ref: ArtifactRef,
    result: FetchResult[Any],
) -> bool:
    """Check whether a selected cache payload stores this exact serialized result."""
    from polisyos.fabric.connectors.cache.store import ResultSerializer

    if cas_store is None or not _cache_payload_ref_is_verified(cas_store, payload_ref):
        return False
    result_bytes, media_type = ResultSerializer.serialize(result)
    if payload_ref.media_type != media_type:
        return False
    return cas_store.get_bytes(payload_ref) == result_bytes


def _cache_payload_ref_is_verified(
    cas_store: ArtifactStore | None,
    payload_ref: ArtifactRef,
) -> bool:
    """Require the selected cache view to resolve as an intact CAS artifact."""
    from polisyos.fabric.connectors.cache.store import CACHE_PAYLOAD_KIND

    if cas_store is None:
        return False
    if payload_ref.kind != CACHE_PAYLOAD_KIND or payload_ref.manifest_profile_sha256 is None:
        return False
    return cas_store.verify(payload_ref).ok


def _manifest_fingerprint(spec: ConnectorManifestSpec) -> str:
    payload = spec.to_dict()
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return str(content_hash(canonical))


def _build_connector_provenance_graph(
    *,
    datasets: list[dict[str, Any]],
    source: str,
    license_name: str,
    started_at: datetime,
    ended_at: datetime,
    manifest_hash: str,
    transform_lineage_graphs: list[ProvenanceCoreGraph] | None = None,
    execution_context: IngestionExecutionContext | None = None,
) -> ProvenanceCoreGraph:
    """Build provenance for the supplied connector operations.

    This records declared operations and execution context; it does not verify
    source authority, currency, licensing entitlement or scientific validity.

    Args:
        datasets: Declared fetched datasets and their content bindings.
        source: Declared connector source label.
        license_name: Reported license label, not an entitlement decision.
        started_at: Operation start time.
        ended_at: Operation completion time.
        manifest_hash: Content identity of the connector manifest.
        transform_lineage_graphs: Existing lineage graphs to retain.
        execution_context: Optional captured execution and selected replay view.

    Returns:
        Provenance graph over these declared operations and inputs.
    """
    graph = ProvenanceCoreGraph(
        graph_id=f"connector_ingestion_{started_at.strftime('%Y%m%dT%H%M%S')}",
        created_at=started_at,
        metadata={"source": source, "license": license_name},
    )
    if execution_context is not None:
        graph.metadata["execution_mode"] = execution_context.mode
        graph.metadata["capture_session_id"] = execution_context.capture_session_id

    graph.add_agent(
        ProvenanceAgent(
            agent_id="ConnectorRegistry",
            agent_type=AgentType.SYSTEM,
            label="ConnectorRegistry singleton",
        )
    )

    activity_id = "connector_ingestion_run"
    graph.add_activity(
        ProvenanceActivity(
            activity_id=activity_id,
            activity_type=ActivityType.INGEST,
            label="Connector-based ingestion",
            started_at=started_at,
            ended_at=ended_at,
            parameters={
                "source": source,
                "license": license_name,
                "dataset_count": len(datasets),
                "manifest_hash": manifest_hash,
                **(
                    {"execution_context": execution_context.model_dump(mode="json")}
                    if execution_context is not None
                    else {}
                ),
            },
        )
    )

    graph.add_association(activity_id, "ConnectorRegistry")

    manifest_entity_id = f"connector_manifest.{manifest_hash[:12]}"
    graph.add_entity(
        ProvenanceEntity(
            entity_id=manifest_entity_id,
            entity_type=EntityType.DATASET,
            label="connector_manifest",
            created_at=started_at,
            attributes={"manifest_hash": manifest_hash},
        )
    )
    graph.add_usage(activity_id, manifest_entity_id)

    for ds in datasets:
        entity_id = f"dataset.{ds['connector_id']}.{ds['dataset_id']}"
        if ds.get("fetch_status") == "failed":
            graph.add_entity(
                ProvenanceEntity(
                    entity_id=entity_id,
                    entity_type=EntityType.DATASET,
                    label=f"{ds['connector_id']}:{ds['dataset_id']}",
                    created_at=started_at,
                    attributes={
                        "fetch_status": "failed",
                        "cache_key": ds["cache_key"],
                        "failure_type": ds["failure_type"],
                    },
                )
            )
            graph.add_generation(entity_id, activity_id)
            continue
        attributes = {
            "fetch_status": "complete",
            "row_count": ds["row_count"],
            "completeness": ds["completeness"],
            "cache_key": ds["cache_key"],
            "schema_id": ds.get("schema_id"),
            "schema_version": ds.get("schema_version"),
            "version_strategy": ds.get("version_strategy"),
            "version_value": ds.get("version_value"),
            "source_updated_at": ds.get("source_updated_at"),
            "fetch_duration_ms": ds.get("fetch_duration_ms"),
        }
        if ds.get("content_hash"):
            attributes["content_hash"] = ds["content_hash"]
        if ds.get("quality_flags"):
            attributes["quality_flags"] = ",".join(ds["quality_flags"])
        if ds.get("data_artifact_id"):
            attributes["data_artifact_id"] = ds["data_artifact_id"]
        if ds.get("pii_max_severity"):
            attributes["pii_max_severity"] = ds["pii_max_severity"]
        if ds.get("pii_entities_total") is not None:
            attributes["pii_entities_total"] = int(ds["pii_entities_total"])
        if ds.get("pii_sampled") is not None:
            attributes["pii_sampled"] = bool(ds["pii_sampled"])
        if ds.get("quarantined_records_count") is not None:
            attributes["quarantined_records_count"] = int(ds["quarantined_records_count"])
        if ds.get("quarantine_sources"):
            attributes["quarantine_sources"] = ",".join(ds["quarantine_sources"])
        if ds.get("quarantine_downstream_impacts"):
            attributes["quarantine_downstream_impacts"] = ",".join(
                ds["quarantine_downstream_impacts"]
            )

        graph.add_entity(
            ProvenanceEntity(
                entity_id=entity_id,
                entity_type=EntityType.DATASET,
                label=f"{ds['connector_id']}:{ds['dataset_id']}",
                created_at=parse_datetime_utc(ds["fetched_at"], what="fetched_at"),
                attributes=attributes,
            )
        )
        graph.add_generation(entity_id, activity_id)

    for lineage_graph in transform_lineage_graphs or ():
        graph.merge(lineage_graph)

    return graph


def run_connectors_ingestion(
    *,
    connector_manifest: dict[str, Any] | Path | str | ConnectorManifestSpec,
    source: str,
    license_name: str,
    cas_root: Path | None = Path(".polisyos/cas"),
    connection_config: ConnectionConfig | None = None,
    registry: ConnectorRegistry | None = None,
    tracer: PolicyOSTracer | None = None,
    metrics: MetricsRegistry | None = None,
    store_factory: ArtifactStoreFactory | None = None,
    dependencies: _BatchIngestionDependencies | None = None,
    sidecar_scope: TenantSidecarScope | None = None,
    raw_result_sink: PreTransformFetchResultSink | None = None,
    request_transform: FetchRequestTransform | None = None,
    persisted_result_sink: PersistedFetchResultSink | None = None,
    continue_on_fetch_error: bool = False,
    fetch_failure_sink: FetchFailureSink | None = None,
    raw_http_response_observer: RawHTTPResponseObserver | None = None,
    _live_acquire_permit: object | None = None,
    _registration_binding: _ConnectorRegistrationBinding | None = None,
    cache_namespace: str | None = None,
    execution_context: IngestionExecutionContext | None = None,
) -> EvidenceBundleRef | None:
    """Run connector ingestion with optional HTTP and normalized-result witnesses.

    Args:
        raw_result_sink: Receives the connector-normalized ``FetchResult`` immediately
            after ``fetch`` and before transforms, PII processing, sanitization, or CAS.
            It is not a raw HTTP-body witness.
        persisted_result_sink: Receives the exact connector result and the final persisted
            per-source result only after the source artifact, provenance graph, and evidence
            bundle have all been persisted.
        continue_on_fetch_error: Continue after a typed source-local ``FetchError`` so
            independent sources can produce evidence; other failures still abort the run.
        fetch_failure_sink: Receives source identity and the safe exception type name for a
            typed source-local fetch failure.
        raw_http_response_observer: Authorizes each HTTP attempt and receives its exact
            bounded response bytes before HTTP-status or JSON interpretation.
        cache_namespace: Optional index namespace, independent of the CAS blob root.
        execution_context: Internal mode-handler context. Captured runs fetch through the
            connector and persist into a purpose/session cache namespace with durable
            execution provenance; ordinary ingestion retains its cache behavior.
    """
    if connection_config is not None and not isinstance(connection_config, ConnectionConfig):
        raise TypeError("connector_ingestion_selected_connection_config_invalid")
    if execution_context is not None:
        if not isinstance(execution_context, IngestionExecutionContext):
            raise TypeError("connector_ingestion_execution_context_invalid")
        execution_context = IngestionExecutionContext.model_validate(
            execution_context.model_dump(mode="python")
        )
    spec = _normalize_connector_manifest(connector_manifest)
    if not spec.datasets:
        logger.warning("connector_ingestion: manifest.datasets is empty — nothing to fetch.")
        return None
    resolved_dependencies = dependencies or resolve_ingestion_dependencies(
        registry=registry,
        tracer=tracer,
        metrics=metrics,
        store_factory=store_factory,
        registry_factory=ConnectorRegistry.get_instance,
        tracer_factory=get_tracer,
        metrics_factory=get_metrics,
    )
    if cas_root is not None:
        resolved_sidecar_scope = resolve_ingestion_sidecar_scope(
            Path(cas_root),
            sidecar_scope=sidecar_scope,
        )
    elif sidecar_scope is not None:
        raise IngestionStoreBindingError("ingestion_sidecar_scope_requires_cas_root")
    else:
        resolved_sidecar_scope = None

    with resolved_dependencies.tracer.start_as_current_span(
        FABRIC_TRACE_NAMES["data_plane_ingest"],
        attributes={
            "ingestion.source": source,
            "ingestion.dataset_count": len(spec.datasets),
            "ingestion.has_transform_pipeline": bool(spec.transform_dag),
        },
    ) as span:
        cas_store = (
            resolve_ingestion_store(
                Path(cas_root),
                resolved_dependencies,
                sidecar_scope=resolved_sidecar_scope,
            )
            if cas_root is not None
            else None
        )
        if cas_store is None:
            logger.warning(
                "connector_ingestion: cas_root is None — evidence will not be persisted."
            )

        cache_registry = _build_cache_registry(spec.cache_policy)
        if cas_store is not None and resolved_sidecar_scope is None:
            raise RuntimeError("ingestion_sidecar_scope_missing")
        resolved_cache_namespace = (
            resolve_ingestion_cache_namespace(
                cache_namespace,
                sidecar_scope=resolved_sidecar_scope,
            )
            if cas_store is not None and resolved_sidecar_scope is not None
            else cache_namespace
        )
        cache_store = (
            ConnectorCacheStore(
                cas_store,
                cache_registry,
                namespace=(resolved_cache_namespace or "connector_cache"),
                tenant_id=(
                    resolved_sidecar_scope.tenant_id if resolved_sidecar_scope is not None else None
                ),
                metrics=resolved_dependencies.metrics,
                tracer=resolved_dependencies.tracer,
                execution_context=execution_context,
            )
            if cas_store
            else None
        )
        pipeline = _load_transform_pipeline(
            spec.transform_dag,
            allow_local_trust=spec.allow_local_transform_dag,
        )
        pii_stage = None
        try:
            from polisyos.fabric.pii import PIIDetectionStage

            pii_stage = PIIDetectionStage.from_env()
        except Exception as exc:
            logger.warning("connector_ingestion: failed to initialize PII stage: %s", exc)
            pii_stage = None

        ingestion_started_at = utc_now()
        artifact_refs: list[ArtifactRef] = []
        fetch_activities: list[dict[str, Any]] = []
        persisted_source_results: list[
            tuple[str, str, FetchRequest, FetchResult[Any], FetchResult[Any], ArtifactRef]
        ] = []
        transform_lineage_graphs: list[ProvenanceCoreGraph] = []
        from polisyos.fabric.connectors.cache import CachingConnectorProxy
        from polisyos.fabric.connectors.reference.rest_json import (
            GenericRESTConnector,
            bind_rest_physical_attempt_authorizers,
        )
        from polisyos.fabric.ingestion.ingestion_providers import RESTIngestionAttemptBinding

        for idx, ds_spec in enumerate(spec.datasets):
            connector_id = ds_spec.connector_id
            dataset_id = ds_spec.dataset_id
            filters = ds_spec.filters or {}
            rest_binding = resolved_dependencies.rest_attempt_bindings.get(
                (connector_id, dataset_id)
            )
            if rest_binding is not None and type(rest_binding) is not RESTIngestionAttemptBinding:
                raise TypeError("REST ingestion attempt binding is untyped")
            # Recording and replay must reach the HTTP capture/replay boundary
            # for every connector. A normalized-result cache hit would skip
            # that boundary and could substitute bytes from another execution.
            enable_cache = rest_binding is None and execution_context is None

            logger.info(
                "connector_ingestion: fetching dataset %d/%d (%s:%s)",
                idx + 1,
                len(spec.datasets),
                connector_id,
                dataset_id,
            )

            if execution_context is not None:
                if _registration_binding is None:
                    if _live_acquire_permit is None:
                        connector = resolved_dependencies.registry.get(
                            connector_id,
                            enable_cache=enable_cache,
                        )
                    else:
                        connector = resolved_dependencies.registry.get(
                            connector_id,
                            enable_cache=enable_cache,
                            _require_exact_live_class=True,
                        )
                else:
                    if _live_acquire_permit is None:
                        connector = resolved_dependencies.registry.get(
                            connector_id,
                            enable_cache=enable_cache,
                            _registration_binding=_registration_binding,
                        )
                    else:
                        connector = resolved_dependencies.registry.get(
                            connector_id,
                            enable_cache=enable_cache,
                            _registration_binding=_registration_binding,
                            _require_exact_live_class=True,
                        )
            else:
                if _registration_binding is None:
                    if _live_acquire_permit is None:
                        connector = resolved_dependencies.registry.get(
                            connector_id, enable_cache=enable_cache
                        )
                    else:
                        connector = resolved_dependencies.registry.get(
                            connector_id,
                            enable_cache=enable_cache,
                            _require_exact_live_class=True,
                        )
                else:
                    if _live_acquire_permit is None:
                        connector = resolved_dependencies.registry.get(
                            connector_id,
                            enable_cache=enable_cache,
                            _registration_binding=_registration_binding,
                        )
                    else:
                        connector = resolved_dependencies.registry.get(
                            connector_id,
                            enable_cache=enable_cache,
                            _registration_binding=_registration_binding,
                            _require_exact_live_class=True,
                        )
            if execution_context is not None and isinstance(connector, CachingConnectorProxy):
                raise ValueError("record_replay_connector_cache_bypass_unavailable")
            selected_connection_config = connection_config
            if selected_connection_config is None:
                registry_entry = resolved_dependencies.registry.get_entry(connector_id)
                selected_connection_config = registry_entry.default_config
                if selected_connection_config is None:
                    raise ValueError(f"No default_config registered for connector '{connector_id}'")
            if connection_config is None and not isinstance(
                selected_connection_config, ConnectionConfig
            ):
                raise TypeError("connector_ingestion_selected_connection_config_invalid")
            if rest_binding is not None:
                if not isinstance(connector, GenericRESTConnector):
                    raise ValueError("REST ingestion physical owner requires exact REST connector")
                selected_connection_config = rest_binding.config

            filter_tuple = tuple((k, tuple(v)) for k, v in sorted(filters.items()))
            request = FetchRequest(
                dataset_id=dataset_id,
                filters=filter_tuple,
                date_start=_parse_optional_datetime(ds_spec.date_start),
                date_end=_parse_optional_datetime(ds_spec.date_end),
                include_metadata=True,
                include_schema=True,
                retryable=ds_spec.retryable,
                page_size=ds_spec.page_size,
            )

            if request_transform is not None:
                request = request_transform(connector_id, request)
                if not isinstance(request, FetchRequest) or request.dataset_id != dataset_id:
                    raise ValueError("ingestion_request_transform_changed_dataset")

            from polisyos.fabric.data_plane.streaming import (
                _assert_stream_schema_binding_current,
                _resolve_stream_schema_binding,
            )

            schema_binding = _resolve_stream_schema_binding(
                resolved_dependencies.registry,
                connector_id=connector_id,
                dataset_id=dataset_id,
            )
            fetch_receipt: CacheFetchReceipt | None = None
            try:
                if rest_binding is not None:
                    with bind_rest_physical_attempt_authorizers(
                        rest_binding.data_authorizer,
                        rest_binding.health_authorizer,
                    ):
                        result = _sync_fetch(
                            resolved_dependencies.registry,
                            connector_id,
                            connector,
                            request,
                            connection_config=selected_connection_config,
                            raw_http_response_observer=raw_http_response_observer,
                            _live_acquire_permit=_live_acquire_permit,
                            _registration_binding=_registration_binding,
                        )
                elif isinstance(connector, CachingConnectorProxy):
                    result, fetch_receipt = _sync_fetch_with_receipt(
                        resolved_dependencies.registry,
                        connector_id,
                        connector,
                        request,
                        connection_config=selected_connection_config,
                        cas_store=cas_store,
                        raw_http_response_observer=raw_http_response_observer,
                        _live_acquire_permit=_live_acquire_permit,
                        _registration_binding=_registration_binding,
                    )
                else:
                    result = _sync_fetch(
                        resolved_dependencies.registry,
                        connector_id,
                        connector,
                        request,
                        connection_config=selected_connection_config,
                        raw_http_response_observer=raw_http_response_observer,
                        _live_acquire_permit=_live_acquire_permit,
                        _registration_binding=_registration_binding,
                    )
            except FetchError as exc:
                if not continue_on_fetch_error:
                    raise
                failure_type = type(exc).__name__
                fetch_activities.append(
                    {
                        "connector_id": connector_id,
                        "dataset_id": dataset_id,
                        "fetch_status": "failed",
                        "cache_key": request.cache_key,
                        "failure_type": failure_type,
                    }
                )
                if fetch_failure_sink is not None:
                    fetch_failure_sink(connector_id, dataset_id, failure_type)
                logger.warning(
                    "connector_ingestion: source fetch failed for %s:%s (%s)",
                    connector_id,
                    dataset_id,
                    failure_type,
                )
                continue
            source_result = result
            if raw_result_sink is not None:
                raw_result_sink(connector_id, dataset_id, request, source_result)
            # Validate the source before a transform can erase a bad nested value.
            # A transformed table need not share the original column layout.
            source_quarantined = 0
            source_warnings: list[str] = []
            if schema_binding is not None:
                result, source_warnings, source_quarantined = _sanitize_fetch_result(
                    result,
                    connector_id=connector_id,
                    dataset_id=dataset_id,
                    cas_store=cas_store,
                    execution_context=execution_context,
                    schema_binding=schema_binding,
                )
            result, transform_graph, transform_warnings, transform_quarantined = (
                _apply_transform_pipeline(
                    result,
                    pipeline,
                    connector_id=connector_id,
                    dataset_id=dataset_id,
                    cas_store=cas_store,
                    execution_context=execution_context,
                )
            )
            if transform_graph is not None:
                transform_lineage_graphs.append(transform_graph)
            if transform_warnings:
                logger.warning(
                    "transform pipeline warnings for %s:%s: %s",
                    connector_id,
                    dataset_id,
                    transform_warnings,
                )
            if pii_stage is not None:
                try:
                    result, _ = pii_stage.process_fetch_result(result)
                except Exception as exc:
                    logger.warning(
                        "connector_ingestion: PII scan failed for %s:%s: %s",
                        connector_id,
                        dataset_id,
                        exc,
                    )
            if schema_binding is None or pipeline is not None:
                result, quarantine_warnings, fetch_quarantined = _sanitize_fetch_result(
                    result,
                    connector_id=connector_id,
                    dataset_id=dataset_id,
                    cas_store=cas_store,
                    execution_context=execution_context,
                )
                fetch_quarantined += source_quarantined
                quarantine_warnings.extend(source_warnings)
            else:
                quarantine_warnings = source_warnings
                fetch_quarantined = source_quarantined
            _assert_stream_schema_binding_current(
                resolved_dependencies.registry,
                schema_binding,
                connector_id=connector_id,
                dataset_id=dataset_id,
            )
            if quarantine_warnings:
                logger.warning(
                    "connector_ingestion quarantine warnings for %s:%s: %s",
                    connector_id,
                    dataset_id,
                    quarantine_warnings,
                )

            payload_ref: ArtifactRef | None = None
            if cache_store is not None:
                connector_metadata = getattr(connector, "metadata", None)
                receipt_payload_ref = (
                    fetch_receipt.payload_ref if fetch_receipt is not None else None
                )
                receipt_payload_verified = (
                    receipt_payload_ref is not None
                    and _cache_payload_ref_is_verified(cas_store, receipt_payload_ref)
                )
                if (
                    fetch_receipt is not None
                    and fetch_receipt.lookup_outcome == "hit"
                    and not receipt_payload_verified
                ):
                    raise ValueError("connector_cache_hit_payload_unverified")

                if receipt_payload_ref is not None and receipt_payload_verified:
                    if _cache_payload_ref_matches_result(cas_store, receipt_payload_ref, result):
                        payload_ref = receipt_payload_ref
                    else:
                        payload_ref = cache_store.put_derived_payload(
                            result,
                            input_payload_ref=receipt_payload_ref,
                            classification=getattr(
                                connector_metadata,
                                "data_classification",
                                None,
                            ),
                            column_classification=getattr(
                                connector_metadata,
                                "column_classification",
                                None,
                            ),
                        )
                else:
                    metadata = cache_store.put(
                        request,
                        result,
                        connector_id=connector_id,
                        source_config=selected_connection_config,
                        classification=getattr(
                            connector_metadata,
                            "data_classification",
                            None,
                        ),
                        column_classification=getattr(
                            connector_metadata,
                            "column_classification",
                            None,
                        ),
                    )
                    payload_ref = metadata.payload_ref
                if payload_ref is None:
                    raise ValueError("connector_ingestion_payload_ref_unavailable")
                artifact_refs.append(payload_ref)

            fetch_activities.append(
                {
                    "connector_id": connector_id,
                    "dataset_id": dataset_id,
                    "fetch_status": "complete",
                    "fetched_at": result.fetched_at.isoformat(),
                    "cache_key": request.cache_key,
                    "row_count": result.row_count,
                    "completeness": _canon_scalar(result.completeness),
                    "schema_id": result.schema_id,
                    "schema_version": result.schema_version,
                    "version_strategy": result.version.strategy.value,
                    "version_value": result.version.value,
                    "content_hash": result.version.content_hash,
                    "source_updated_at": (
                        result.source_updated_at.isoformat()
                        if result.source_updated_at is not None
                        else None
                    ),
                    "fetch_duration_ms": _canon_scalar(result.fetch_duration_ms),
                    "quality_flags": sorted(str(flag) for flag in result.quality_flags),
                    "not_modified": result.not_modified,
                    "data_artifact_id": payload_ref.artifact_id.hex if payload_ref else None,
                    "pii_max_severity": (result.pii_scan.max_severity if result.pii_scan else None),
                    "pii_entities_total": (
                        result.pii_scan.total_entities_found if result.pii_scan else None
                    ),
                    "pii_sampled": result.pii_scan.sampled if result.pii_scan else None,
                    "pii_scan": (
                        result.pii_scan.model_dump(mode="json") if result.pii_scan else None
                    ),
                    "quarantined_records_count": int(transform_quarantined + fetch_quarantined),
                    "quarantine_sources": tuple(
                        source_name
                        for source_name, count in (
                            (
                                f"connector.transform:{connector_id}:{dataset_id}",
                                transform_quarantined,
                            ),
                            (
                                f"connector.fetch:{connector_id}:{dataset_id}",
                                fetch_quarantined,
                            ),
                        )
                        if count > 0
                    ),
                    "quarantine_downstream_impacts": tuple(
                        dict.fromkeys(
                            impact_name
                            for impact_names, count in (
                                (("connector_ingestion",), transform_quarantined),
                                (
                                    (
                                        "connector_cache",
                                        "evidence_bundle",
                                        "data_snapshot",
                                    ),
                                    fetch_quarantined,
                                ),
                            )
                            if count > 0
                            for impact_name in impact_names
                        )
                    ),
                }
            )
            if payload_ref is not None:
                persisted_source_results.append(
                    (connector_id, dataset_id, request, source_result, result, payload_ref)
                )

        ingestion_completed_at = utc_now()
        span.set_attribute(
            "ingestion.completed_dataset_count",
            sum(activity.get("fetch_status") == "complete" for activity in fetch_activities),
        )
        span.set_attribute(
            "ingestion.failed_dataset_count",
            sum(activity.get("fetch_status") == "failed" for activity in fetch_activities),
        )

        if getattr(resolved_dependencies.metrics, "record_fabric_lineage_graph", None):
            for graph in transform_lineage_graphs:
                resolved_dependencies.metrics.record_fabric_lineage_graph(
                    graph_id=graph.graph_id,
                    node_count=len(graph.entities) + len(graph.activities) + len(graph.agents),
                    edge_count=len(graph.edges),
                )

        if cas_store is None:
            return None

        manifest_hash = _manifest_fingerprint(spec)
        prov_graph = _build_connector_provenance_graph(
            datasets=fetch_activities,
            source=source,
            license_name=license_name,
            started_at=ingestion_started_at,
            ended_at=ingestion_completed_at,
            manifest_hash=manifest_hash,
            transform_lineage_graphs=transform_lineage_graphs,
            execution_context=execution_context,
        )
        provenance_inputs = [
            input_ref_from_artifact_ref(ref, role="fabric.ingestion.payload")
            for ref in artifact_refs
        ]
        if (
            execution_context is not None
            and execution_context.selected_record_session_ref is not None
        ):
            provenance_inputs.append(
                input_ref_from_artifact_ref(
                    execution_context.selected_record_session_ref,
                    role="fabric.ingestion.record_session",
                )
            )
        provenance_ref = persist_provenance_graph(
            cas_store,
            prov_graph,
            inputs=provenance_inputs or None,
            return_selected_profile=True,
        )

        dataset_notes = [
            (
                f"{activity['connector_id']}:{activity['dataset_id']} "
                f"rows={activity['row_count']} "
                f"version={activity['version_strategy']}:{activity['version_value']}"
            )
            for activity in fetch_activities
            if activity.get("fetch_status") == "complete"
        ]
        failure_notes = [
            (
                f"source_fetch_failed:{activity['connector_id']}:"
                f"{activity['dataset_id']}:{activity['failure_type']}"
            )
            for activity in fetch_activities
            if activity.get("fetch_status") == "failed"
        ]
        evidence_bundle = build_evidence_bundle(
            sources=artifact_refs,
            notes=[
                f"connector_ingestion: {len(dataset_notes)} dataset(s) fetched",
                f"manifest_hash: {manifest_hash}",
                *dataset_notes,
                *failure_notes,
            ],
            provenance_ref=provenance_ref,
            execution_context=execution_context,
        )
        evidence_ref = persist_evidence_bundle(
            cas_store,
            evidence_bundle,
            return_selected_profile=True,
        )
        if persisted_result_sink is not None:
            for (
                connector_id,
                dataset_id,
                request,
                source_result,
                persisted_result,
                payload_ref,
            ) in persisted_source_results:
                persisted_result_sink(
                    connector_id,
                    dataset_id,
                    request,
                    source_result,
                    persisted_result,
                    payload_ref,
                    evidence_ref,
                )
        return evidence_ref


__all__ = [
    "ConnectorManifestSpec",
    "DatasetFetchSpec",
    "IngestionDependencies",
    "PreTransformFetchResultSink",
    "RawFetchResultSink",
    "resolve_ingestion_dependencies",
    "run_connectors_ingestion",
]
