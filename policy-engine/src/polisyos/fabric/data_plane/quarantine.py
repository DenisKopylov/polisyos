"""CAS-backed dead-letter quarantine storage, reporting, and deterministic replay."""

from __future__ import annotations

import json
import threading
import uuid
from collections import OrderedDict
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, cast, runtime_checkable

from polisyos.core.artifacts import ArtifactID, is_artifact_id
from polisyos.core.artifacts.manifest import (
    ArtifactRef,
    InputRef,
    SchemaInfo,
    input_ref_from_artifact_ref,
)
from polisyos.core.artifacts.write_contract import ArtifactWriteOptions
from polisyos.core.canon import CanonSpec
from polisyos.core.observability import get_metrics
from polisyos.fabric.data_plane.temporal import utc_now
from polisyos.fabric.io.atomic import append_text_locked, file_lock

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from polisyos.core.artifacts.manifest import ArtifactManifest
    from polisyos.core.observability import MetricsRegistry
    from polisyos.fabric.connectors.contracts import DataSchema

_QUARANTINE_SCHEMA = SchemaInfo(
    name="polisyos.fabric.QuarantineRecord",
    version="1.0",
)
_QUARANTINE_PAYLOAD_SCHEMA = SchemaInfo(
    name="polisyos.fabric.QuarantinePayload",
    version="1.0",
)
_QUARANTINE_REPROCESS_SCHEMA = SchemaInfo(
    name="polisyos.fabric.QuarantineReprocessResult",
    version="1.0",
)
_QUARANTINE_VALIDATION_SCHEMA = SchemaInfo(
    name="polisyos.fabric.QuarantineValidationSchema",
    version="1.0",
)
_SCHEMA_VALIDATION_CONTEXT_KEY = "schema_validation"
_SCHEMA_VALIDATION_INPUT_ROLE = "validation_schema"
_INDEX_NAME = "quarantine_records.jsonl"
_INDEX_LOCK_NAME = "quarantine_records.lock"
_DEFAULT_RETRY_POLICY = {"mode": "deterministic_reprocess", "max_attempts": 1}
_MISSING_RAW_PAYLOAD = object()
_MAX_REPROCESSORS = 512
_REPROCESSORS: OrderedDict[str, Callable[[Any, QuarantineRecord], Any]] = OrderedDict()
_REPROCESSORS_LOCK = threading.RLock()


def _default_metrics() -> MetricsRegistry:
    return get_metrics()


@runtime_checkable
class _ToDictLike(Protocol):
    """Dynamically discovered ``to_dict`` serializer used for connector payloads."""

    def to_dict(self, *args: object, **kwargs: object) -> object: ...


@runtime_checkable
class IndexedArtifactStore(Protocol):
    """Artifact store protocol with read access to its local root path."""

    @property
    def root(self) -> Path: ...

    def has(self, artifact_id: ArtifactID) -> bool: ...

    def get_bytes(self, artifact_id: ArtifactID) -> bytes: ...

    def get_manifest(self, artifact_id: ArtifactID | ArtifactRef | str) -> ArtifactManifest: ...

    def put_json(
        self,
        obj: object,
        opts: ArtifactWriteOptions,
        canon_spec: CanonSpec | None = None,
        *,
        return_selected_profile: bool = False,
    ) -> ArtifactRef: ...


@dataclass(frozen=True)
class QuarantineRecord:
    """One poisoned record/message/claim isolated from the happy-path batch."""

    record_id: str
    created_at: str
    reason: str
    severity: str
    source: str
    raw_payload_ref: str | None = None
    schema_version: str | None = None
    traceback_class: str | None = None
    trace_id: str | None = None
    retry_policy: dict[str, Any] = field(default_factory=dict)
    downstream_impacts: tuple[str, ...] = ()
    context: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def new(
        cls,
        *,
        reason: str,
        severity: str,
        source: str,
        raw_payload_ref: str | None = None,
        schema_version: str | None = None,
        traceback_class: str | None = None,
        trace_id: str | None = None,
        retry_policy: Mapping[str, Any] | None = None,
        downstream_impacts: Sequence[str] = (),
        context: Mapping[str, Any] | None = None,
    ) -> QuarantineRecord:
        return cls(
            record_id=f"quarantine.{uuid.uuid4().hex}",
            created_at=utc_now(drop_microseconds=True).isoformat().replace("+00:00", "Z"),
            reason=str(reason),
            severity=str(severity),
            source=str(source),
            raw_payload_ref=str(raw_payload_ref) if raw_payload_ref else None,
            schema_version=str(schema_version) if schema_version else None,
            traceback_class=str(traceback_class) if traceback_class else None,
            trace_id=str(trace_id) if trace_id else None,
            retry_policy=dict(retry_policy or _DEFAULT_RETRY_POLICY),
            downstream_impacts=tuple(
                dict.fromkeys(str(item) for item in downstream_impacts if str(item).strip())
            ),
            context=dict(context or {}),
        )


@dataclass(frozen=True)
class QuarantineReport:
    """Aggregated DLQ summary for metrics, lineage, and operator review."""

    total_records: int
    by_reason: dict[str, int]
    by_severity: dict[str, int]
    by_source: dict[str, int]
    downstream_impacts: dict[str, int]
    affected_sources: tuple[str, ...]


@dataclass(frozen=True)
class QuarantineReprocessResult:
    """Outcome of deterministic replay over quarantined records."""

    attempted: int
    succeeded: int
    failed: int
    result_refs: tuple[str, ...] = ()
    failed_record_ids: tuple[str, ...] = ()


def quarantine_index_path(store: IndexedArtifactStore) -> Path:
    """Mutable JSONL index tracking persisted quarantine record artifact refs."""
    return Path(store.root) / "quarantine" / _INDEX_NAME


def _quarantine_index_lock_path(store: IndexedArtifactStore) -> Path:
    return Path(store.root) / "quarantine" / _INDEX_LOCK_NAME


def _record_dlq_metric(
    store: IndexedArtifactStore,
    *,
    metrics: MetricsRegistry | None = None,
) -> None:
    resolved_metrics = metrics if metrics is not None else _default_metrics()
    if resolved_metrics is None or getattr(resolved_metrics, "set_fabric_dlq_count", None) is None:
        return
    index_path = quarantine_index_path(store)
    if not index_path.exists():
        resolved_metrics.set_fabric_dlq_count(0.0, queue_name="fabric.quarantine")
        return
    with (
        file_lock(_quarantine_index_lock_path(store)),
        index_path.open("r", encoding="utf-8") as handle,
    ):
        count = sum(1 for line in handle if line.strip())
    resolved_metrics.set_fabric_dlq_count(float(count), queue_name="fabric.quarantine")


def _artifact_ref_from_str(value: str) -> ArtifactID:
    return ArtifactID.model_validate(value)


def _json_payload(value: object) -> object:
    if hasattr(value, "to_dict"):
        try:
            return cast("_ToDictLike", value).to_dict(orient="records")
        except TypeError:
            return cast("_ToDictLike", value).to_dict()
    return value


def _put_payload_artifact(
    store: IndexedArtifactStore,
    *,
    payload: object,
    kind: str = "fabric.quarantine_payload",
    media_type: str = "application/json",
    schema_version: str = "1.0",
    inputs: Sequence[str] = (),
    selected_inputs: Sequence[InputRef] = (),
    return_selected_profile: bool = False,
) -> ArtifactRef:
    payload_obj = _json_payload(payload)
    input_refs = [
        InputRef(artifact_id=_artifact_ref_from_str(artifact_id), role="quarantine_input")
        for artifact_id in inputs
    ]
    input_refs.extend(selected_inputs)
    ref = store.put_json(
        payload_obj,
        ArtifactWriteOptions(
            kind=kind,
            media_type=media_type,
            schema=SchemaInfo(name=_QUARANTINE_PAYLOAD_SCHEMA.name, version=schema_version),
            inputs=input_refs or None,
        ),
        canon_spec=CanonSpec(forbid_floats=False, forbid_nan_inf=False),
        return_selected_profile=return_selected_profile or bool(selected_inputs),
    )
    return ArtifactRef.model_validate(ref.model_dump())


def _persist_validation_schema(
    store: IndexedArtifactStore,
    schema: DataSchema,
) -> ArtifactRef:
    """Persist one exact DataSchema snapshot for later quarantined-row replay."""
    ref = store.put_json(
        {
            "schema_id": schema.schema_id,
            "schema_version": str(schema.version),
            "schema_content_hash": schema.content_hash,
            "schema": schema.model_dump(mode="json", exclude_none=True),
        },
        ArtifactWriteOptions(
            kind="fabric.quarantine_validation_schema",
            media_type="application/json",
            schema=_QUARANTINE_VALIDATION_SCHEMA,
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    return ArtifactRef.model_validate(ref.model_dump())


def persist_quarantine_record(
    store: IndexedArtifactStore,
    *,
    record: QuarantineRecord,
    raw_payload: object = _MISSING_RAW_PAYLOAD,
    input_artifact_ids: Sequence[str] = (),
    selected_inputs: Sequence[InputRef] = (),
    validation_schema: DataSchema | None = None,
    metrics: MetricsRegistry | None = None,
) -> ArtifactRef:
    """Persist one quarantine record and append its immutable ref to the JSONL index."""

    raw_payload_ref = record.raw_payload_ref
    raw_payload_provided = raw_payload is not _MISSING_RAW_PAYLOAD
    selected_raw_payload_ref: ArtifactRef | None = None
    selected_validation_schema_ref: ArtifactRef | None = None
    if validation_schema is not None:
        from polisyos.fabric.connectors.contracts import DataSchema

        if not isinstance(validation_schema, DataSchema):
            raise TypeError("validation_schema must be a DataSchema")
        if record.schema_version not in (None, str(validation_schema.version)):
            raise ValueError("quarantine record schema_version differs from validation_schema")
        if raw_payload_ref is not None:
            raise ValueError("schema-bound quarantine must persist its original payload here")
        if not raw_payload_provided:
            raise ValueError("schema-bound quarantine requires a persisted original payload")
        if any(
            item.role in {_SCHEMA_VALIDATION_INPUT_ROLE, "raw_payload"} for item in selected_inputs
        ):
            raise ValueError("schema-bound quarantine lineage roles are owned by persistence")
        context = dict(record.context)
        if _SCHEMA_VALIDATION_CONTEXT_KEY in context:
            raise ValueError("schema validation binding is owned by quarantine persistence")
        selected_validation_schema_ref = _persist_validation_schema(store, validation_schema)
        context[_SCHEMA_VALIDATION_CONTEXT_KEY] = {
            "required": True,
            "schema_id": validation_schema.schema_id,
            "schema_version": str(validation_schema.version),
            "schema_content_hash": validation_schema.content_hash,
            "ref": selected_validation_schema_ref.model_dump(mode="json", exclude_none=True),
        }
        record = replace(
            record,
            schema_version=str(validation_schema.version),
            context=context,
        )
    if raw_payload_provided and raw_payload_ref is None:
        payload_ref = _put_payload_artifact(
            store,
            payload=raw_payload,
            inputs=input_artifact_ids,
            schema_version=record.schema_version or "1.0",
            selected_inputs=selected_inputs,
            return_selected_profile=validation_schema is not None,
        )
        selected_raw_payload_ref = payload_ref
        raw_payload_ref = str(payload_ref.artifact_id)
        record = QuarantineRecord(
            record_id=record.record_id,
            created_at=record.created_at,
            reason=record.reason,
            severity=record.severity,
            source=record.source,
            raw_payload_ref=raw_payload_ref,
            schema_version=record.schema_version,
            traceback_class=record.traceback_class,
            trace_id=record.trace_id,
            retry_policy=dict(record.retry_policy),
            downstream_impacts=tuple(record.downstream_impacts),
            context=dict(record.context),
        )

    input_refs = [
        InputRef(artifact_id=_artifact_ref_from_str(artifact_id), role="quarantine_input")
        for artifact_id in input_artifact_ids
    ]
    input_refs.extend(selected_inputs)
    if selected_validation_schema_ref is not None:
        input_refs.append(
            input_ref_from_artifact_ref(
                selected_validation_schema_ref,
                role=_SCHEMA_VALIDATION_INPUT_ROLE,
            )
        )
    if raw_payload_ref:
        input_refs.append(
            input_ref_from_artifact_ref(selected_raw_payload_ref, role="raw_payload")
            if selected_raw_payload_ref is not None
            else InputRef(artifact_id=_artifact_ref_from_str(raw_payload_ref), role="raw_payload")
        )

    ref = store.put_json(
        asdict(record),
        ArtifactWriteOptions(
            kind="fabric.quarantine_record",
            media_type="application/json",
            schema=_QUARANTINE_SCHEMA,
            inputs=input_refs or None,
        ),
        canon_spec=CanonSpec(forbid_floats=False, forbid_nan_inf=False),
        return_selected_profile=bool(selected_inputs) or validation_schema is not None,
    )
    artifact_ref = ArtifactRef.model_validate(ref.model_dump())
    index_entry = {
        "artifact_id": str(artifact_ref.artifact_id),
        "record_id": record.record_id,
        "created_at": record.created_at,
        "reason": record.reason,
        "severity": record.severity,
        "source": record.source,
    }
    if artifact_ref.manifest_profile_sha256 is not None:
        index_entry["manifest_profile_sha256"] = artifact_ref.manifest_profile_sha256
    append_text_locked(
        quarantine_index_path(store),
        json.dumps(index_entry, sort_keys=True) + "\n",
        lock_path=_quarantine_index_lock_path(store),
    )
    _record_dlq_metric(store, metrics=metrics)
    return artifact_ref


def load_quarantine_record(
    store: IndexedArtifactStore,
    artifact_id: str | ArtifactID | ArtifactRef,
    *,
    manifest_profile_sha256: str | None = None,
) -> QuarantineRecord:
    """Load a quarantine record from its selected CAS manifest view."""
    from polisyos.core.artifacts import load_core_json_artifact

    if type(artifact_id) is ArtifactRef:
        if (
            manifest_profile_sha256 is not None
            and manifest_profile_sha256 != artifact_id.manifest_profile_sha256
        ):
            raise ValueError("quarantine record profile conflicts with ArtifactRef")
        if (
            artifact_id.kind != "fabric.quarantine_record"
            or artifact_id.media_type != "application/json"
        ):
            raise ValueError("quarantine record ArtifactRef has the wrong kind or media type")
        manifest_profile_sha256 = artifact_id.manifest_profile_sha256
        aid = artifact_id.artifact_id
    elif is_artifact_id(artifact_id):
        aid = artifact_id
    elif type.__subclasscheck__(str, type(artifact_id)):
        aid = _artifact_ref_from_str(str.__str__(cast("str", artifact_id)))
    else:
        raise TypeError("quarantine artifact id must be a Core ArtifactID or string")
    if manifest_profile_sha256 is None:
        payload = load_core_json_artifact(store, aid)
    else:
        record_ref = ArtifactRef(
            artifact_id=aid,
            kind="fabric.quarantine_record",
            media_type="application/json",
            manifest_profile_sha256=manifest_profile_sha256,
        )
        manifest = store.get_manifest(record_ref)
        if (
            manifest.kind != record_ref.kind
            or manifest.media_type != record_ref.media_type
            or manifest.artifact_schema != _QUARANTINE_SCHEMA
        ):
            raise ValueError("quarantine_record_manifest_invalid")
        payload = load_core_json_artifact(
            store,
            aid,
            manifest_profile_sha256=manifest_profile_sha256,
        )
    if not isinstance(payload, dict):
        raise TypeError("quarantine record payload must be a JSON object")
    return QuarantineRecord(
        record_id=str(payload["record_id"]),
        created_at=str(payload["created_at"]),
        reason=str(payload["reason"]),
        severity=str(payload["severity"]),
        source=str(payload["source"]),
        raw_payload_ref=str(payload["raw_payload_ref"]) if payload.get("raw_payload_ref") else None,
        schema_version=str(payload["schema_version"]) if payload.get("schema_version") else None,
        traceback_class=(
            str(payload["traceback_class"]) if payload.get("traceback_class") else None
        ),
        trace_id=str(payload["trace_id"]) if payload.get("trace_id") else None,
        retry_policy=dict(payload.get("retry_policy", {})),
        downstream_impacts=tuple(payload.get("downstream_impacts", ())),
        context=dict(payload.get("context", {})),
    )


def load_quarantine_payload(
    store: IndexedArtifactStore,
    raw_payload_ref: str | ArtifactID | ArtifactRef | None,
    *,
    manifest_profile_sha256: str | None = None,
) -> object | bytes | None:
    """Load the raw payload artifact through the requested manifest profile, if any."""
    from polisyos.core.artifacts import load_core_json_artifact

    if raw_payload_ref is None or raw_payload_ref == "":
        return None
    if type(raw_payload_ref) is ArtifactRef:
        aid = raw_payload_ref.artifact_id
        if (
            manifest_profile_sha256 is not None
            and manifest_profile_sha256 != raw_payload_ref.manifest_profile_sha256
        ):
            raise ValueError("raw payload profile conflicts with ArtifactRef")
        manifest_profile_sha256 = raw_payload_ref.manifest_profile_sha256
        manifest = store.get_manifest(raw_payload_ref)
    else:
        aid = (
            raw_payload_ref
            if is_artifact_id(raw_payload_ref)
            else _artifact_ref_from_str(str(raw_payload_ref))
        )
        if manifest_profile_sha256 is None:
            manifest = store.get_manifest(aid)
        else:
            selected_ref = ArtifactRef(
                artifact_id=aid,
                kind="fabric.quarantine_payload",
                media_type="application/json",
                manifest_profile_sha256=manifest_profile_sha256,
            )
            manifest = store.get_manifest(selected_ref)
    raw = store.get_bytes(aid)
    if manifest.media_type == "application/json":
        payload: object = load_core_json_artifact(
            store,
            aid,
            raw_payload_bytes=raw,
            manifest_profile_sha256=manifest_profile_sha256,
        )
        return payload
    return raw


def _list_quarantine_record_entries(
    store: IndexedArtifactStore,
    *,
    source: str | None = None,
    reason: str | None = None,
    severity: str | None = None,
) -> list[tuple[str, str | None, QuarantineRecord]]:
    index_path = quarantine_index_path(store)
    if not index_path.exists():
        return []
    rows: list[tuple[str, str | None, QuarantineRecord]] = []
    with (
        file_lock(_quarantine_index_lock_path(store)),
        index_path.open("r", encoding="utf-8") as handle,
    ):
        for line in handle:
            raw = line.strip()
            if not raw:
                continue
            row = json.loads(raw)
            artifact_id = str(row["artifact_id"])
            profile = row.get("manifest_profile_sha256")
            if profile is not None and not isinstance(profile, str):
                raise TypeError("quarantine index manifest profile must be a string")
            record = load_quarantine_record(
                store,
                artifact_id,
                manifest_profile_sha256=profile,
            )
            if source is not None and record.source != source:
                continue
            if reason is not None and record.reason != reason:
                continue
            if severity is not None and record.severity != severity:
                continue
            rows.append((artifact_id, profile, record))
    rows.sort(key=lambda item: (item[2].created_at, item[0], item[1] or ""))
    return rows


def list_quarantine_records(
    store: IndexedArtifactStore,
    *,
    source: str | None = None,
    reason: str | None = None,
    severity: str | None = None,
) -> list[tuple[str, QuarantineRecord]]:
    """List quarantine records in deterministic creation order."""
    return [
        (artifact_id, record)
        for artifact_id, _profile, record in _list_quarantine_record_entries(
            store,
            source=source,
            reason=reason,
            severity=severity,
        )
    ]


def build_quarantine_report(
    records: Sequence[tuple[str, QuarantineRecord]] | Sequence[QuarantineRecord],
) -> QuarantineReport:
    """Aggregate quarantine records into operator-friendly DLQ counters."""

    normalized: list[QuarantineRecord] = []
    for record in records:
        if isinstance(record, tuple):
            normalized.append(record[1])
        else:
            normalized.append(record)

    by_reason: dict[str, int] = {}
    by_severity: dict[str, int] = {}
    by_source: dict[str, int] = {}
    downstream_impacts: dict[str, int] = {}
    for record in normalized:
        by_reason[record.reason] = by_reason.get(record.reason, 0) + 1
        by_severity[record.severity] = by_severity.get(record.severity, 0) + 1
        by_source[record.source] = by_source.get(record.source, 0) + 1
        for impact in record.downstream_impacts:
            downstream_impacts[impact] = downstream_impacts.get(impact, 0) + 1

    return QuarantineReport(
        total_records=len(normalized),
        by_reason=dict(sorted(by_reason.items())),
        by_severity=dict(sorted(by_severity.items())),
        by_source=dict(sorted(by_source.items())),
        downstream_impacts=dict(sorted(downstream_impacts.items())),
        affected_sources=tuple(sorted(by_source)),
    )


def register_quarantine_reprocessor(
    source: str,
    handler: Callable[[Any, QuarantineRecord], Any],
) -> None:
    """Register a deterministic replay handler for one quarantine source prefix."""

    key = str(source).strip()
    if not key:
        raise ValueError("quarantine reprocessor source must not be empty")
    with _REPROCESSORS_LOCK:
        _REPROCESSORS.pop(key, None)
        _REPROCESSORS[key] = handler
        while len(_REPROCESSORS) > _MAX_REPROCESSORS:
            _REPROCESSORS.popitem(last=False)


def _resolve_reprocessor(
    source: str,
    handler: Callable[[Any, QuarantineRecord], Any] | None = None,
) -> Callable[[Any, QuarantineRecord], Any]:
    if handler is not None:
        return handler
    with _REPROCESSORS_LOCK:
        for prefix in sorted(_REPROCESSORS, key=len, reverse=True):
            if source == prefix or source.startswith(prefix):
                resolved = _REPROCESSORS[prefix]
                _REPROCESSORS.move_to_end(prefix)
                return resolved
    raise KeyError(f"no quarantine reprocessor registered for source {source!r}")


def _load_validation_schema_for_record(
    store: IndexedArtifactStore,
    record: QuarantineRecord,
    manifest_inputs: Sequence[InputRef],
) -> DataSchema | None:
    """Resolve and verify the exact schema binding persisted with a record."""
    binding = record.context.get(_SCHEMA_VALIDATION_CONTEXT_KEY)
    schema_inputs = [item for item in manifest_inputs if item.role == _SCHEMA_VALIDATION_INPUT_ROLE]
    if binding is None and not schema_inputs:
        # Legacy stream identities do not contain the constraints needed for replay.
        if "schema_binding" in record.context or _SCHEMA_VALIDATION_CONTEXT_KEY in record.context:
            raise ValueError("quarantine_validation_schema_snapshot_missing")
        return None
    if not isinstance(binding, dict) or binding.get("required") is not True:
        raise ValueError("quarantine_validation_schema_binding_missing")
    if len(schema_inputs) != 1:
        raise ValueError("quarantine_validation_schema_input_missing_or_ambiguous")
    raw_ref = binding.get("ref")
    if not isinstance(raw_ref, dict):
        raise ValueError("quarantine_validation_schema_ref_missing")
    schema_ref = ArtifactRef.model_validate(raw_ref)
    input_ref = schema_inputs[0]
    if (
        str(input_ref.artifact_id) != str(schema_ref.artifact_id)
        or input_ref.manifest_profile_sha256 != schema_ref.manifest_profile_sha256
    ):
        raise ValueError("quarantine_validation_schema_lineage_mismatch")
    if (
        schema_ref.kind != "fabric.quarantine_validation_schema"
        or schema_ref.media_type != "application/json"
        or schema_ref.manifest_profile_sha256 is None
    ):
        raise ValueError("quarantine_validation_schema_ref_invalid")

    from polisyos.core.artifacts import load_core_json_artifact
    from polisyos.fabric.connectors.contracts import DataSchema

    manifest = store.get_manifest(schema_ref)
    if (
        str(manifest.artifact_id) != str(schema_ref.artifact_id)
        or manifest.kind != schema_ref.kind
        or manifest.media_type != schema_ref.media_type
        or manifest.artifact_schema != _QUARANTINE_VALIDATION_SCHEMA
    ):
        raise ValueError("quarantine_validation_schema_manifest_mismatch")
    payload = load_core_json_artifact(
        store,
        schema_ref.artifact_id,
        manifest_profile_sha256=schema_ref.manifest_profile_sha256,
    )
    if not isinstance(payload, dict) or set(payload) != {
        "schema_id",
        "schema_version",
        "schema_content_hash",
        "schema",
    }:
        raise ValueError("quarantine_validation_schema_payload_invalid")
    schema = DataSchema.model_validate(payload["schema"])
    schema_id = schema.schema_id
    schema_version = str(schema.version)
    schema_hash = schema.content_hash
    if (
        payload["schema_id"] != schema_id
        or payload["schema_version"] != schema_version
        or payload["schema_content_hash"] != schema_hash
        or binding.get("schema_id") != schema_id
        or binding.get("schema_version") != schema_version
        or binding.get("schema_content_hash") != schema_hash
        or record.schema_version != schema_version
    ):
        raise ValueError("quarantine_validation_schema_identity_mismatch")
    if "schema_binding" in record.context:
        original = record.context["schema_binding"]
        if (
            not isinstance(original, dict)
            or original.get("status") != "bound"
            or original.get("schema_id") != schema_id
            or original.get("schema_version") != schema_version
            or original.get("schema_content_hash") != schema_hash
        ):
            raise ValueError("quarantine_original_schema_binding_mismatch")
    return schema


def _raw_payload_profile_for_record(
    store: IndexedArtifactStore,
    record: QuarantineRecord,
    manifest_inputs: Sequence[InputRef],
    *,
    schema_bound: bool,
) -> str | None:
    if record.raw_payload_ref is None:
        if schema_bound:
            raise ValueError("schema-bound quarantine original ref missing")
        return None
    raw_inputs = [item for item in manifest_inputs if item.role == "raw_payload"]
    if not raw_inputs:
        if schema_bound:
            raise ValueError("schema-bound quarantine raw lineage missing")
        return None
    if len(raw_inputs) != 1 or str(raw_inputs[0].artifact_id) != record.raw_payload_ref:
        raise ValueError("quarantine raw payload lineage mismatch")
    profile = raw_inputs[0].manifest_profile_sha256
    if schema_bound:
        if profile is None or record.schema_version is None:
            raise ValueError("schema-bound quarantine raw profile missing")
        raw_ref = ArtifactRef(
            artifact_id=raw_inputs[0].artifact_id,
            kind="fabric.quarantine_payload",
            media_type="application/json",
            manifest_profile_sha256=profile,
        )
        manifest = store.get_manifest(raw_ref)
        expected_schema = SchemaInfo(
            name=_QUARANTINE_PAYLOAD_SCHEMA.name,
            version=record.schema_version,
        )
        if (
            str(manifest.artifact_id) != record.raw_payload_ref
            or manifest.kind != raw_ref.kind
            or manifest.media_type != raw_ref.media_type
            or manifest.artifact_schema != expected_schema
        ):
            raise ValueError("schema-bound quarantine raw manifest mismatch")
    return profile


def reprocess_quarantine_records(
    store: IndexedArtifactStore,
    *,
    artifact_ids: Sequence[str] | None = None,
    source: str | None = None,
    handler: Callable[[Any, QuarantineRecord], Any] | None = None,
) -> QuarantineReprocessResult:
    """Replay quarantined raw payloads in deterministic order after a fix is deployed."""

    candidates = _list_quarantine_record_entries(store, source=source)
    if artifact_ids is not None:
        allowed = {str(artifact_id) for artifact_id in artifact_ids}
        candidates = [item for item in candidates if item[0] in allowed]
    result_refs: list[str] = []
    failed_record_ids: list[str] = []

    for artifact_id, record_profile, record in candidates:
        try:
            record_ref: ArtifactID | ArtifactRef = _artifact_ref_from_str(artifact_id)
            if record_profile is not None:
                record_ref = ArtifactRef(
                    artifact_id=record_ref,
                    kind="fabric.quarantine_record",
                    media_type="application/json",
                    manifest_profile_sha256=record_profile,
                )
            record_manifest = store.get_manifest(record_ref)
            if (
                record_manifest.kind != "fabric.quarantine_record"
                or record_manifest.media_type != "application/json"
                or record_manifest.artifact_schema != _QUARANTINE_SCHEMA
            ):
                raise ValueError("quarantine_record_manifest_invalid")
            validation_schema = _load_validation_schema_for_record(
                store, record, record_manifest.inputs
            )
            raw_profile = _raw_payload_profile_for_record(
                store,
                record,
                record_manifest.inputs,
                schema_bound=validation_schema is not None
                or _SCHEMA_VALIDATION_CONTEXT_KEY in record.context,
            )
            payload = load_quarantine_payload(
                store,
                record.raw_payload_ref,
                manifest_profile_sha256=raw_profile,
            )
            from polisyos.fabric.data_plane.schema_rows import (
                non_finite_paths,
                row_schema_violations,
            )

            if validation_schema is not None:
                if row_schema_violations(payload, validation_schema):
                    failed_record_ids.append(record.record_id)
                    continue
            elif non_finite_paths(payload):
                failed_record_ids.append(record.record_id)
                continue
            resolved_handler = _resolve_reprocessor(record.source, handler=handler)
            replay_result = resolved_handler(payload, record)
            replay_ref = store.put_json(
                {
                    "quarantine_artifact_id": artifact_id,
                    "record_id": record.record_id,
                    "source": record.source,
                    "reason": record.reason,
                    "replayed_at": utc_now(drop_microseconds=True)
                    .isoformat()
                    .replace("+00:00", "Z"),
                    "result": replay_result,
                },
                ArtifactWriteOptions(
                    kind="fabric.quarantine_reprocess_result",
                    media_type="application/json",
                    schema=_QUARANTINE_REPROCESS_SCHEMA,
                    inputs=[
                        InputRef(
                            artifact_id=_artifact_ref_from_str(artifact_id),
                            role="quarantine_record",
                            manifest_profile_sha256=record_profile,
                        ),
                        *(
                            [
                                InputRef(
                                    artifact_id=_artifact_ref_from_str(record.raw_payload_ref),
                                    role="raw_payload",
                                    manifest_profile_sha256=raw_profile,
                                )
                            ]
                            if record.raw_payload_ref
                            else []
                        ),
                    ],
                ),
                canon_spec=CanonSpec(forbid_floats=False, forbid_nan_inf=False),
            )
            result_refs.append(str(replay_ref.artifact_id))
        except Exception:
            failed_record_ids.append(record.record_id)

    return QuarantineReprocessResult(
        attempted=len(candidates),
        succeeded=len(result_refs),
        failed=len(failed_record_ids),
        result_refs=tuple(result_refs),
        failed_record_ids=tuple(failed_record_ids),
    )


__all__ = [
    "QuarantineRecord",
    "QuarantineReport",
    "QuarantineReprocessResult",
    "build_quarantine_report",
    "list_quarantine_records",
    "load_quarantine_payload",
    "load_quarantine_record",
    "persist_quarantine_record",
    "quarantine_index_path",
    "register_quarantine_reprocessor",
    "reprocess_quarantine_records",
]
