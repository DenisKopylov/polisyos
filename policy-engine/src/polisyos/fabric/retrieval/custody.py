"""Persist complete connector results with replayable catalog-selection custody.

This receipt proves the catalog binding and custody of the returned result. It
does not upgrade connector assertions into independently measured source truth.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict

from polisyos.common.canonical_profile import CanonicalProfileRefusalError
from polisyos.core import artifacts as core_artifacts
from polisyos.core import canon, scan_secret_and_pii
from polisyos.core.artifacts.protocol import ProfileAddressedManifestStore
from polisyos.core.contracts.control import FetchPlan
from polisyos.data_forge.read_api import catalog as catalog_api
from polisyos.ir.connectors import AnyFetchResult, FetchRequest, FetchResult

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactStore
    from polisyos.fabric.connectors.contracts import ConnectorSchemaContract
    from polisyos.fabric.connectors.registry import ConnectorRegistry

    from .providers import RetrievalProviders


@runtime_checkable
class _RuntimeProfileAddressedStore(ProfileAddressedManifestStore, Protocol):
    """Runtime-narrowable view of the existing optional manifest capability."""


_CANON = canon.CanonSpec(forbid_floats=False, exclude_none=False)
_PRODUCER = core_artifacts.ProducerInfo(
    component="polisyos.fabric.retrieval.executor.FetchExecutor", version="1.0.0"
)
_SCHEMA_VERSION = "1.0.0"
_FETCH_KIND = "fabric.fetch_receipt"
_BINDING_KIND = "fabric.catalog_fetch_binding"
_PAYLOAD_KIND = "fabric.fetch_payload"
_CAPTURED_SCHEMA_KIND = "fabric.captured_schema_contract"
_CAPTURED_SCHEMA_NAME = "polisyos.fabric.CapturedSchemaContract"
_CAPTURED_SCHEMA_PRODUCER = core_artifacts.ProducerInfo(component=__name__, version="1.0.0")
_JSON = "application/json"
_ARROW = "application/vnd.apache.arrow.stream"
_FetchPayloadEncoding = Literal["canonical_json", "pandas_arrow_ipc", "arrow_ipc"]


class FabricFetchCustodyError(ValueError):
    """Refuse a missing, detached, stale, or malformed fetch custody chain."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class FabricFetchReceipt(BaseModel):
    """Carry the actual request and every FetchResult field with full data in CAS."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["polisyos.fabric.fetch_receipt.v1"] = "polisyos.fabric.fetch_receipt.v1"
    used_plan: FetchPlan
    request: FetchRequest
    result: FetchResult[core_artifacts.ArtifactRef]
    payload_encoding: _FetchPayloadEncoding
    catalog_binding_ref: core_artifacts.ArtifactRef
    authority_scope: Literal["catalog_selection_and_returned_result_custody"] = (
        "catalog_selection_and_returned_result_custody"
    )


@dataclass(frozen=True)
class ResolvedFabricFetch:
    """Expose verified full data and the concrete catalog target to downstream owners."""

    result: FetchResult[Any]
    used_plan: FetchPlan
    catalog_binding: catalog_api.CatalogFetchBinding
    payload_ref: core_artifacts.ArtifactRef
    fetch_receipt_ref: core_artifacts.ArtifactRef
    catalog_binding_ref: core_artifacts.ArtifactRef
    checked_at: datetime
    replayed_result: FetchResult[Any]
    source_agreement: Literal["recomputed"] = "recomputed"


@dataclass(frozen=True)
class CapturedFabricFetch:
    """Exact retained fetch and its decoded result, without a connector replay."""

    receipt: FabricFetchReceipt
    catalog_binding: catalog_api.CatalogFetchBinding
    result: FetchResult[Any]
    fetch_receipt_ref: core_artifacts.ArtifactRef
    _payload_bytes: bytes

    @property
    def payload_ref(self) -> core_artifacts.ArtifactRef:
        """Return the exact selected result bytes reference."""
        return self.receipt.result.data

    @property
    def catalog_binding_ref(self) -> core_artifacts.ArtifactRef:
        """Return the exact selected catalog binding reference."""
        return self.receipt.catalog_binding_ref


def _require_catalog(catalog: object) -> catalog_api.DatasetCatalogGraph:
    if not isinstance(catalog, catalog_api.DatasetCatalogGraph):
        raise FabricFetchCustodyError("catalog_fetch_owner_missing")
    return catalog


def _bind_plan(catalog: object, plan: FetchPlan) -> catalog_api.CatalogFetchBinding:
    graph = _require_catalog(catalog)
    try:
        return catalog_api.DatasetCatalogGraph.bind_fetch_target(
            graph,
            metric_id=plan.metric_id,
            connector_id=plan.connector_id,
            request_dataset_id=plan.dataset_id,
            profile_id=plan.profile_id,
            filters=plan.filters,
        )
    except (OSError, ValueError, RuntimeError) as exc:
        raise FabricFetchCustodyError("catalog_fetch_target_not_admitted") from exc


def _encode_payload(data: object) -> tuple[bytes, str, _FetchPayloadEncoding]:
    import pandas as pd
    import pyarrow as pa

    if isinstance(data, pd.DataFrame):
        table = pa.Table.from_pandas(data, preserve_index=True)
        encoding: _FetchPayloadEncoding = "pandas_arrow_ipc"
    elif isinstance(data, pa.Table):
        table = data
        encoding = "arrow_ipc"
    else:
        return canon.to_canonical_bytes(data, spec=_CANON), _JSON, "canonical_json"

    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, table.schema) as writer:
        writer.write_table(table)
    return sink.getvalue().to_pybytes(), _ARROW, encoding


def _decode_payload(data: bytes, encoding: _FetchPayloadEncoding) -> object:
    if encoding == "canonical_json":
        return canon.from_canonical_bytes(data)
    import pyarrow as pa

    table = pa.ipc.open_stream(data).read_all()
    return table.to_pandas() if encoding == "pandas_arrow_ipc" else table


def _validate_payload(result: FetchResult[Any]) -> None:
    import pandas as pd
    import pyarrow as pa

    data = result.data
    count = None
    scan_data: object
    if isinstance(data, pd.DataFrame):
        count = len(data)
        scan_data = {
            "columns": list(data.columns),
            "index": list(data.index),
            "records": data.to_dict(orient="records"),
            "attrs": data.attrs,
        }
    elif isinstance(data, pa.Table):
        count = data.num_rows
        scan_data = data.to_pylist()
    else:
        scan_data = data
        if isinstance(data, list):
            count = len(data)
    if count is not None and result.row_count != count:
        raise FabricFetchCustodyError("fabric_fetch_row_count_mismatch")
    scan = scan_secret_and_pii(
        {"data": scan_data, "result": result.model_dump(mode="json", exclude={"data"})},
        scope="connector request/response payloads",
        artifact_ref_or_route="fabric-fetch://payload",
        redact=False,
        block_on_findings=True,
    )
    if scan.has_findings:
        raise FabricFetchCustodyError("fabric_fetch_secret_or_pii_blocked")


def _result_semantics(result: FetchResult[Any]) -> dict[str, Any]:
    """Compare all result fields except explicitly non-authoritative capture timing.

    Current content agreement does not prove the original transport occurred at
    its recorded time. Version timestamp is omitted only when a separate source
    content hash establishes the identical version; source_updated_at, version
    value, paging, schema, quality, provenance and all other fields remain exact.
    """
    if not math.isfinite(result.fetch_duration_ms) or result.fetch_duration_ms < 0:
        raise FabricFetchCustodyError("fabric_fetch_timing_invalid")
    metadata = result.model_dump(mode="json", exclude={"data", "fetched_at", "fetch_duration_ms"})
    if result.version.content_hash is not None:
        metadata["version"].pop("timestamp")
    return metadata


def _require_source_agreement(
    *,
    result: FetchResult[Any],
    raw: bytes,
    encoding: _FetchPayloadEncoding,
    replayed: FetchResult[Any],
) -> None:
    _validate_payload(replayed)
    replayed_raw, _, replayed_encoding = _encode_payload(replayed.data)
    if (
        raw != replayed_raw
        or encoding != replayed_encoding
        or _result_semantics(result) != _result_semantics(replayed)
    ):
        raise FabricFetchCustodyError("fabric_fetch_source_changed")


def _put_json(
    store: ArtifactStore,
    payload: BaseModel,
    *,
    kind: str,
    schema: str,
    inputs: list[core_artifacts.InputRef],
) -> core_artifacts.ArtifactRef:
    ref = store.put_json(
        payload.model_dump(mode="json"),
        core_artifacts.PutOptions(
            kind=kind,
            media_type=_JSON,
            schema=core_artifacts.SchemaInfo(name=schema, version=_SCHEMA_VERSION),
            producer=_PRODUCER,
            inputs=inputs,
        ),
        canon_spec=_CANON,
        return_selected_profile=True,
    )
    if ref.manifest_profile_sha256 is None:
        raise FabricFetchCustodyError("fabric_fetch_profile_unverified")
    return ref


def _persist_fetched_result(
    *,
    store: ArtifactStore,
    plan: FetchPlan,
    request: FetchRequest,
    result: FetchResult[Any],
    catalog: object,
    binding: catalog_api.CatalogFetchBinding,
) -> tuple[core_artifacts.ArtifactRef, core_artifacts.ArtifactRef]:
    """Persist only from the executor's actual full-fetch continuation."""
    graph = _require_catalog(catalog)
    try:
        rebound = catalog_api.DatasetCatalogGraph.verify_fetch_binding(graph, binding)
        if rebound != _bind_plan(graph, plan):
            raise FabricFetchCustodyError("catalog_fetch_plan_changed")
        _validate_payload(result)
        payload, media_type, encoding = _encode_payload(result.data)
        # Rebuilding validates concrete metadata even if a connector used model_copy.
        metadata = result.model_dump(mode="json", exclude={"data"})
        payload_options = core_artifacts.PutOptions(
            kind=_PAYLOAD_KIND,
            media_type=media_type,
            schema=core_artifacts.SchemaInfo(
                name="polisyos.fabric.fetch_payload.v1", version=_SCHEMA_VERSION
            ),
            producer=_PRODUCER,
            inputs=[],
        )
        if media_type == _JSON:
            # Persist the exact object snapshot represented by the already
            # encoded bytes; never serialize a second read of mutable connector data.
            payload_snapshot = canon.from_canonical_bytes(payload)
            payload_ref = store.put_json(
                payload_snapshot,
                payload_options,
                canon_spec=_CANON,
                return_selected_profile=True,
            )
        else:
            payload_ref = store.put_bytes(payload, payload_options, return_selected_profile=True)
        if payload_ref.manifest_profile_sha256 is None:
            raise FabricFetchCustodyError("fabric_fetch_profile_unverified")
        binding_ref = _put_json(
            store,
            rebound,
            kind=_BINDING_KIND,
            schema="polisyos.data_forge.catalog_fetch_binding.v1",
            inputs=[],
        )
        receipt = FabricFetchReceipt(
            used_plan=plan,
            request=request,
            result=FetchResult[core_artifacts.ArtifactRef].model_validate(
                {**metadata, "data": payload_ref}
            ),
            payload_encoding=encoding,
            catalog_binding_ref=binding_ref,
        )
        receipt_ref = _put_json(
            store,
            receipt,
            kind=_FETCH_KIND,
            schema="polisyos.fabric.fetch_receipt.v1",
            inputs=[
                core_artifacts.input_ref_from_artifact_ref(payload_ref, role="fetched_payload"),
                core_artifacts.input_ref_from_artifact_ref(binding_ref, role="catalog_binding"),
            ],
        )
        return payload_ref, receipt_ref
    except FabricFetchCustodyError:
        raise
    except (OSError, ValueError, TypeError) as exc:
        raise FabricFetchCustodyError("fabric_fetch_persistence_refused") from exc


def _read(
    store: ArtifactStore,
    ref: core_artifacts.ArtifactRef,
    *,
    kind: str,
    media_type: str,
    schema: str,
    inputs: list[core_artifacts.InputRef] | None = None,
    max_bytes: int | None = None,
    producer: core_artifacts.ProducerInfo = _PRODUCER,
) -> bytes:
    checked = core_artifacts.ArtifactRef.model_validate(ref.model_dump(mode="python"))
    if checked.manifest_profile_sha256 is None:
        raise FabricFetchCustodyError("fabric_fetch_profile_unverified")
    if isinstance(store, _RuntimeProfileAddressedStore):
        manifest = store.get_manifest_by_profile(
            checked.artifact_id,
            checked.manifest_profile_sha256,
        )
    else:
        manifest = core_artifacts.resolve_manifest_by_profile(
            store,
            checked.artifact_id,
            checked.manifest_profile_sha256,
        )
    if (
        checked.kind != kind
        or checked.media_type != media_type
        or manifest.kind != kind
        or manifest.media_type != media_type
        or manifest.artifact_schema
        != core_artifacts.SchemaInfo(name=schema, version=_SCHEMA_VERSION)
        or manifest.producer != producer
        or core_artifacts.artifact_manifest_profile_sha256(manifest)
        != checked.manifest_profile_sha256
        or (inputs is not None and manifest.inputs != inputs)
    ):
        raise FabricFetchCustodyError("fabric_fetch_manifest_mismatch")
    if max_bytes is not None and manifest.byte_size > max_bytes:
        raise FabricFetchCustodyError("fabric_fetch_payload_size_limit")
    data = store.get_bytes(checked)
    if manifest.byte_size != len(data):
        raise FabricFetchCustodyError("fabric_fetch_manifest_mismatch")
    if media_type == _JSON:
        try:
            core_artifacts.read_core_json_artifact_bytes(store, checked, raw_payload_bytes=data)
        except CanonicalProfileRefusalError as exc:
            raise FabricFetchCustodyError("fabric_fetch_profile_unverified") from exc
    elif hashlib.sha256(data).hexdigest() != checked.artifact_id.hex:
        raise FabricFetchCustodyError("fabric_fetch_payload_digest_mismatch")
    return data


def read_captured_fetch(
    *,
    store: ArtifactStore,
    fetch_receipt_ref: core_artifacts.ArtifactRef,
    catalog: catalog_api.DatasetCatalogGraph | None,
    max_payload_bytes: int | None = None,
    max_rows: int | None = None,
) -> CapturedFabricFetch:
    """Read selected stored data, without executing a connector.

    Provide the current Catalog to recompute the stored binding against its
    source. With no Catalog, the result verifies the immutable CAS chain and
    preserves the selected historical binding. Neither mode verifies current
    source data or grants current-use permission.
    """
    graph = _require_catalog(catalog) if catalog is not None else None
    try:
        receipt = FabricFetchReceipt.model_validate(
            canon.from_canonical_bytes(
                _read(
                    store,
                    fetch_receipt_ref,
                    kind=_FETCH_KIND,
                    media_type=_JSON,
                    schema="polisyos.fabric.fetch_receipt.v1",
                )
            )
        )
        if (
            receipt.result.data.manifest_profile_sha256 is None
            or receipt.catalog_binding_ref.manifest_profile_sha256 is None
        ):
            raise FabricFetchCustodyError("fabric_fetch_profile_unverified")
        expected_inputs = [
            core_artifacts.input_ref_from_artifact_ref(receipt.result.data, role="fetched_payload"),
            core_artifacts.input_ref_from_artifact_ref(
                receipt.catalog_binding_ref, role="catalog_binding"
            ),
        ]
        _read(
            store,
            fetch_receipt_ref,
            kind=_FETCH_KIND,
            media_type=_JSON,
            schema="polisyos.fabric.fetch_receipt.v1",
            inputs=expected_inputs,
        )
        binding = catalog_api.CatalogFetchBinding.model_validate(
            canon.from_canonical_bytes(
                _read(
                    store,
                    receipt.catalog_binding_ref,
                    kind=_BINDING_KIND,
                    media_type=_JSON,
                    schema="polisyos.data_forge.catalog_fetch_binding.v1",
                    inputs=[],
                )
            )
        )
        plan = receipt.used_plan
        if (
            binding.metric_id != plan.metric_id
            or binding.connector_id != plan.connector_id
            or binding.request_dataset_id != plan.dataset_id
            or binding.profile_id != (plan.profile_id or None)
            or binding.requested_filters != plan.filters
        ):
            raise FabricFetchCustodyError("catalog_fetch_plan_changed")
        if graph is not None:
            rebound = catalog_api.DatasetCatalogGraph.verify_fetch_binding(graph, binding)
            if rebound != _bind_plan(graph, receipt.used_plan):
                raise FabricFetchCustodyError("catalog_fetch_plan_changed")
            binding = rebound
        from .executor import _fetch_request

        if receipt.request != _fetch_request(receipt.used_plan, page_size=None):
            raise FabricFetchCustodyError("fabric_fetch_request_mismatch")
        if max_rows is not None and receipt.result.row_count > max_rows:
            raise FabricFetchCustodyError("fabric_fetch_row_count_limit")
        raw = _read(
            store,
            receipt.result.data,
            kind=_PAYLOAD_KIND,
            media_type=_JSON if receipt.payload_encoding == "canonical_json" else _ARROW,
            schema="polisyos.fabric.fetch_payload.v1",
            inputs=[],
            max_bytes=max_payload_bytes,
        )
        result = AnyFetchResult.model_validate(
            {
                **receipt.result.model_dump(mode="python", exclude={"data"}),
                "data": _decode_payload(raw, receipt.payload_encoding),
            }
        )
        _validate_payload(result)
        return CapturedFabricFetch(receipt, binding, result, fetch_receipt_ref, raw)
    except FabricFetchCustodyError:
        raise
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        raise FabricFetchCustodyError("fabric_fetch_custody_invalid") from exc


def persist_captured_schema_contract(
    *,
    store: ArtifactStore,
    captured: CapturedFabricFetch,
    measurement_root_ref: core_artifacts.ArtifactRef,
    schema_identity: tuple[str, str, str],
    registry: ConnectorRegistry,
) -> core_artifacts.ArtifactRef:
    """Preserve the registered schema bytes that the selected root already pins."""
    plan = captured.receipt.used_plan
    contract, _revision = registry.resolve_schema_contract(
        connector_id=plan.connector_id, dataset_id=plan.dataset_id
    )
    if contract is None:
        raise FabricFetchCustodyError("fabric_captured_schema_not_established")
    _require_captured_schema_identity(captured, contract, schema_identity)
    return store.put_json(
        contract.model_dump(
            mode="json",
            by_alias=True,
            exclude={"created_at", "created_by", "description", "approval"},
        ),
        core_artifacts.PutOptions(
            kind=_CAPTURED_SCHEMA_KIND,
            media_type=_JSON,
            schema=core_artifacts.SchemaInfo(name=_CAPTURED_SCHEMA_NAME, version=_SCHEMA_VERSION),
            producer=_CAPTURED_SCHEMA_PRODUCER,
            inputs=[
                core_artifacts.input_ref_from_artifact_ref(
                    measurement_root_ref, role="measurement_root"
                )
            ],
        ),
        canon_spec=_CANON,
        return_selected_profile=True,
    )


def read_captured_schema_contract(
    *,
    store: ArtifactStore,
    captured: CapturedFabricFetch,
    measurement_root_ref: core_artifacts.ArtifactRef,
    schema_identity: tuple[str, str, str],
    schema_ref: core_artifacts.ArtifactRef,
) -> ConnectorSchemaContract:
    """Verify the preserved contract against the source root without a live registry."""
    from polisyos.fabric.connectors.contracts import ConnectorSchemaContract

    raw = _read(
        store,
        schema_ref,
        kind=_CAPTURED_SCHEMA_KIND,
        media_type=_JSON,
        schema=_CAPTURED_SCHEMA_NAME,
        inputs=[
            core_artifacts.input_ref_from_artifact_ref(
                measurement_root_ref, role="measurement_root"
            )
        ],
        max_bytes=128 * 1024,
        producer=_CAPTURED_SCHEMA_PRODUCER,
    )
    contract = ConnectorSchemaContract.model_validate(canon.from_canonical_bytes(raw))
    _require_captured_schema_identity(captured, contract, schema_identity)
    return contract


def _require_captured_schema_identity(
    captured: CapturedFabricFetch,
    contract: ConnectorSchemaContract,
    schema_identity: tuple[str, str, str],
) -> None:
    if (
        (contract.contract_id, str(contract.schema_version), contract.content_hash)
        != schema_identity
        or contract.connector_id != captured.receipt.used_plan.connector_id
        or not contract.matches_dataset(captured.receipt.used_plan.dataset_id)
        or contract.connector_schema.schema_id != captured.result.schema_id
        or str(contract.schema_version) != captured.result.schema_version
        or contract.measurement_observation_roles is None
    ):
        raise FabricFetchCustodyError("fabric_captured_schema_identity_mismatch")


def resolve_persisted_fetch(
    *,
    store: ArtifactStore,
    fetch_receipt_ref: core_artifacts.ArtifactRef,
    catalog: catalog_api.DatasetCatalogGraph,
    providers: RetrievalProviders | None = None,
) -> ResolvedFabricFetch:
    """Resolve full result bytes and recompute the exact selected catalog binding.

    Args:
        store: The CAS holding this fetch and its direct inputs.
        fetch_receipt_ref: The executor-emitted receipt reference.
        catalog: The real selected catalog owner, including its optional overlay.
        providers: The selected real connector/profile providers; defaults to
            the ordinary runtime provider owner.

    Returns:
        The complete historical result and a fresh, full connector result that
        agrees with it now. Historical transport occurrence and scientific truth
        are not established by this current-source comparison.

    Raises:
        FabricFetchCustodyError: The source, selected tuple, or CAS chain differs.
    """
    graph = _require_catalog(catalog)
    captured = read_captured_fetch(
        store=store,
        fetch_receipt_ref=fetch_receipt_ref,
        catalog=graph,
    )
    receipt = captured.receipt
    from .executor import FetchExecutor

    try:
        executor = FetchExecutor(providers=providers)
        execution_binding = executor._bind_execution(receipt.used_plan)
        replayed = executor.refetch_exact_request(
            plan=receipt.used_plan,
            request=receipt.request,
            execution_binding=execution_binding,
        )
    except Exception as exc:
        raise FabricFetchCustodyError("fabric_fetch_source_unverifiable") from exc
    try:
        _require_source_agreement(
            result=captured.result,
            raw=captured._payload_bytes,
            encoding=receipt.payload_encoding,
            replayed=replayed,
        )
        catalog_api.DatasetCatalogGraph.verify_fetch_binding(graph, captured.catalog_binding)
        return ResolvedFabricFetch(
            result=captured.result,
            used_plan=receipt.used_plan,
            catalog_binding=captured.catalog_binding,
            payload_ref=captured.payload_ref,
            fetch_receipt_ref=captured.fetch_receipt_ref,
            catalog_binding_ref=captured.catalog_binding_ref,
            checked_at=datetime.now(UTC),
            replayed_result=replayed,
        )
    except FabricFetchCustodyError:
        raise
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        raise FabricFetchCustodyError("fabric_fetch_custody_invalid") from exc
