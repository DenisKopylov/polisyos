"""World Bank WDI connector implementation for REST JSON indicator fetches."""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, ClassVar

import pandas as pd

from polisyos.core.canon import streaming_hash
from polisyos.fabric.connectors.base import (
    ConnectionHandle,
    DatasetCapabilitySnapshot,
    FetchRequest,
    FetchResult,
    HealthStatus,
)
from polisyos.fabric.connectors.live_transport import (
    LiveAcquisitionTransportCapability,
    LiveTransportProjection,
    LiveTransportResponseValidation,
    LiveTransportValidationError,
)
from polisyos.fabric.connectors.sources._contracts.world_bank_contracts import WDI_GENERIC_SCHEMA
from polisyos.fabric.connectors.sources.http_base import HTTPConnectorBase, HTTPResilienceProfile
from polisyos.fabric.connectors.sources.http_common import (
    frame_completeness,
    retry_after_seconds,
    safe_float,
    safe_int,
)
from polisyos.fabric.connectors.types import DatasetDescriptor, FetchError
from polisyos.fabric.quality.safety import UnsafePathSegmentError, safe_path_segment
from polisyos.ir.connectors import (
    ConnectorCapability,
    ConnectorMetadataSpec,
    QualityTier,
    TrustLevel,
    capabilities_from_flags,
)


def normalize_worldbank_records(
    records: Sequence[Mapping[str, Any]],
    indicator_id: str,
) -> pd.DataFrame:
    """Project World Bank v2 records into the canonical eight-field WDI schema.

    This pure projection is the shared owner for both connector production and
    independent raw-versus-normalized verification. It performs only the
    long-standing WDI field selection and scalar coercions; it does not infer,
    repair, or substitute observation values.

    Args:
        records: World Bank v2 observation objects from one response carrier.
        indicator_id: Requested indicator used only when a record omits its
            nested indicator identifier.

    Returns:
        A DataFrame whose columns exactly match ``WDI_GENERIC_SCHEMA``.
    """

    rows: list[dict[str, Any]] = []
    for row in records:
        country_info = row.get("country")
        if not isinstance(country_info, Mapping):
            country_info = {}
        indicator_info = row.get("indicator")
        if not isinstance(indicator_info, Mapping):
            indicator_info = {}

        rows.append(
            {
                "country_code": row.get("countryiso3code") or country_info.get("id"),
                "country_name": country_info.get("value"),
                "indicator_id": indicator_info.get("id") or indicator_id,
                "indicator_name": indicator_info.get("value"),
                "year": safe_int(row.get("date")),
                "value": safe_float(row.get("value")),
                "unit": row.get("unit"),
                "decimal": safe_int(row.get("decimal")),
            }
        )

    frame = pd.DataFrame(rows, columns=WDI_GENERIC_SCHEMA.field_names())
    if frame.empty:
        return pd.DataFrame(columns=WDI_GENERIC_SCHEMA.field_names())
    return frame


def _worldbank_country_path(request: FetchRequest) -> str:
    """Project canonical country filters without consulting connector overrides."""

    filters = {key: list(values) for key, values in request.filters}
    countries = filters.get("country")
    if not countries:
        return "all"
    encoded = [
        safe_path_segment(str(value).strip(), what="World Bank country code")
        for value in sorted({value for value in countries if str(value).strip()})
    ]
    return ";".join(encoded) if encoded else "all"


def _worldbank_indicator_batch(dataset_id: str) -> str:
    """Normalize the selected indicator IDs into World Bank path segments."""

    indicators = [
        token.strip() for token in str(dataset_id or "").split(";") if token and token.strip()
    ]
    encoded = [
        safe_path_segment(token, what="World Bank indicator id")
        for token in dict.fromkeys(indicators)
    ]
    if not encoded:
        raise UnsafePathSegmentError("Unsafe World Bank indicator id: empty segment list")
    return ";".join(encoded)


def _worldbank_page_size(request: FetchRequest) -> int:
    """Bound the requested page size to the connector's supported interval."""

    return max(1, min(int(request.page_size or 1000), 20_000))


def _worldbank_additional_params(request: FetchRequest) -> dict[str, str]:
    """Project the supported non-core WDI filters."""

    filters = {key: list(values) for key, values in request.filters}
    params: dict[str, str] = {}
    for key in ("mrv", "mrnev", "frequency"):
        values = [str(value).strip() for value in filters.get(key, []) if str(value).strip()]
        if values:
            params[key] = values[0]
    return params


def _worldbank_date_range(request: FetchRequest) -> str | None:
    """Project the request's inclusive observation year range."""

    if request.date_start is not None and request.date_end is not None:
        return f"{request.date_start.year}:{request.date_end.year}"
    filters = {key: list(values) for key, values in request.filters}
    date_values = filters.get("date")
    return date_values[0] if date_values else None


def _project_worldbank_v2_request(
    *,
    base_url: str,
    indicator_id: str,
    countries: str,
    date_range: str | None,
    page_size: int,
    additional_params: Mapping[str, str],
    page: int,
) -> LiveTransportProjection:
    """Build a pure World Bank v2 request from already-derived path and query inputs."""

    if isinstance(page, bool) or page < 1:
        raise LiveTransportValidationError("live_transport_page_invalid")
    params: dict[str, str] = {
        "format": "json",
        "per_page": str(page_size),
        "page": str(page),
    }
    if date_range:
        params["date"] = date_range
    params.update(additional_params)
    return LiveTransportProjection(
        url=f"{base_url}/country/{countries}/indicator/{indicator_id}",
        params=tuple(params.items()),
    )


class WorldBankConnector(HTTPConnectorBase[pd.DataFrame]):
    """Connector for World Bank WDI indicator retrieval.

    Fetches country and aggregate indicators from the World Bank v2 API with
    grouped series requests and profile-driven rate limiting.

    Data source:
        https://api.worldbank.org/v2
    Protocol:
        REST JSON
    Auth:
        None
    Async support:
        No dedicated async bulk API; standard async HTTP execution only
    Profile:
        ``worldbank_wdi``
    """

    namespace: ClassVar[str] = "worldbank"
    short_id: ClassVar[str] = "wdi"
    connector_id: ClassVar[str] = f"{namespace}.{short_id}"
    _BASE_URL: ClassVar[str] = "https://api.worldbank.org/v2"
    resilience_profile: ClassVar[HTTPResilienceProfile] = HTTPResilienceProfile(base_delay=1.0)
    live_acquisition_transport: ClassVar[LiveAcquisitionTransportCapability]

    capabilities: ClassVar[ConnectorCapability] = (
        ConnectorCapability.FULL_FETCH
        | ConnectorCapability.DATE_RANGE_FILTER
        | ConnectorCapability.DIMENSION_FILTER
        | ConnectorCapability.CATALOG_BROWSE
        | ConnectorCapability.SCHEMA_INTROSPECTION
        | ConnectorCapability.RATE_LIMIT_AWARE
    )

    metadata: ClassVar[ConnectorMetadataSpec] = ConnectorMetadataSpec(
        connector_id=short_id,
        version="1.0.0",
        namespace=namespace,
        source_name="World Development Indicators",
        source_organization="The World Bank Group",
        source_url=_BASE_URL,
        trust_level=TrustLevel.AUTHORITATIVE,
        quality_tier=QualityTier.GOLD,
        capabilities=capabilities_from_flags(
            ConnectorCapability.FULL_FETCH,
            ConnectorCapability.DATE_RANGE_FILTER,
            ConnectorCapability.DIMENSION_FILTER,
            ConnectorCapability.CATALOG_BROWSE,
            ConnectorCapability.SCHEMA_INTROSPECTION,
            ConnectorCapability.RATE_LIMIT_AWARE,
        ),
    )

    async def health_check(self, handle: ConnectionHandle) -> HealthStatus:
        base_url = self._base_url(handle)
        url = f"{base_url}/country/US/indicator/NY.GDP.MKTP.CD"
        params = {"format": "json", "per_page": "1"}
        started = time.monotonic()
        try:
            _body, headers, _raw = await self._resilient_request_json(
                handle,
                url,
                params=params,
            )
            return HealthStatus(
                healthy=True,
                message="HTTP 200",
                latency_ms=self._elapsed_ms(started),
                rate_limit_remaining=safe_int(headers.get("X-RateLimit-Remaining")),
            )
        except Exception as exc:
            status_code = getattr(exc, "status_code", None)
            message = f"HTTP {status_code}" if status_code is not None else str(exc)
            return HealthStatus(
                healthy=False,
                message=message,
                latency_ms=self._elapsed_ms(started),
            )

    async def list_datasets(
        self,
        handle: ConnectionHandle,
    ) -> AsyncIterator[DatasetDescriptor]:
        base_url = self._base_url(handle)
        url = f"{base_url}/indicator"
        params = {"format": "json", "per_page": "200", "page": "1"}
        body, _headers, _raw = await self._resilient_request_json(
            handle,
            url,
            params=params,
        )
        records = body[1] if isinstance(body, list) and len(body) > 1 else []
        for row in records:
            if not isinstance(row, dict):
                continue
            dataset_id = str(row.get("id") or "").strip()
            if not dataset_id:
                continue
            yield DatasetDescriptor(
                dataset_id=dataset_id,
                name=str(row.get("name") or dataset_id),
                description=str(row.get("sourceNote") or ""),
                tags=("worldbank", "wdi"),
                metadata={
                    "source_organization": row.get("sourceOrganization"),
                    "unit": row.get("unit"),
                },
            )

    async def fetch_indicator_metadata_raw(
        self,
        handle: ConnectionHandle,
        indicator_id: str,
    ) -> tuple[Any, dict[str, str], bytes]:
        """Fetch one exact indicator-metadata envelope without interpreting it.

        The operation is a distinct characterization call class. It returns the
        decoded object and the untouched response bytes so a journal-first owner
        can classify current/retired/unknown status after persistence.
        """

        normalized = self._normalize_indicator_batch(indicator_id)
        if ";" in normalized:
            raise ValueError("indicator metadata requires exactly one indicator")
        base_url = self._base_url(handle)
        return await self._resilient_request_json(
            handle,
            f"{base_url}/indicator/{normalized}",
            params={"format": "json", "page": "1", "per_page": "1"},
            connector_id=self.connector_id,
        )

    async def fetch(
        self,
        handle: ConnectionHandle,
        request: FetchRequest,
    ) -> FetchResult[pd.DataFrame]:
        base_url = self._base_url(handle)
        indicator_id = self._normalize_indicator_batch(request.dataset_id)
        started = time.monotonic()

        payload_chunks: list[bytes] = []
        all_records: list[dict[str, Any]] = []
        bytes_transferred = 0
        pages = 1
        page = 1

        etag: str | None = None
        last_modified: str | None = None
        etag_conflict = False
        last_modified_conflict = False

        while page <= pages:
            projection = _project_worldbank_v2_request(
                base_url=base_url,
                indicator_id=indicator_id,
                countries=self._parse_countries(request),
                date_range=self._parse_date_range(request),
                page_size=self._parse_per_page(request),
                additional_params=self._parse_additional_params(request),
                page=page,
            )
            url = projection.url
            params = projection.params_mapping()

            body, headers, raw = await self._resilient_request_json(
                handle,
                url,
                params=params,
            )
            payload_chunks.append(raw)
            bytes_transferred += len(raw)

            etag, etag_conflict = _update_header_consensus(
                current=etag,
                conflicted=etag_conflict,
                candidate=headers.get("ETag"),
            )
            last_modified, last_modified_conflict = _update_header_consensus(
                current=last_modified,
                conflicted=last_modified_conflict,
                candidate=headers.get("Last-Modified"),
            )

            if not isinstance(body, list) or len(body) < 2:
                raise FetchError(
                    message=f"Unexpected response format for indicator {indicator_id}",
                    connector_id=self.connector_id,
                    dataset_id=indicator_id,
                )

            meta = body[0] if isinstance(body[0], dict) else {}
            rows = body[1] if isinstance(body[1], list) else []
            pages = max(1, safe_int(meta.get("pages")) or 1)
            for row in rows:
                if isinstance(row, dict):
                    all_records.append(row)
            page += 1

        frame = self._normalize_records(all_records, indicator_id)
        now = datetime.now(UTC)
        return self._build_fetch_result(
            data=frame,
            row_count=len(frame),
            schema_id=WDI_GENERIC_SCHEMA.schema_id,
            schema_version=str(WDI_GENERIC_SCHEMA.version),
            quality_tier=QualityTier.GOLD,
            bytes_transferred=bytes_transferred,
            completeness=frame_completeness(frame),
            fetched_at=now,
            fetch_duration_ms=self._elapsed_ms(started),
            content_hash=streaming_hash(payload_chunks, prefix=True),
            etag=etag if not etag_conflict else None,
            last_modified=last_modified if not last_modified_conflict else None,
        )

    async def get_dataset_schema(
        self,
        handle: ConnectionHandle,
        dataset_id: str,
    ) -> dict[str, Any]:
        del handle, dataset_id
        return WDI_GENERIC_SCHEMA.model_dump(mode="python")

    async def describe_dataset(
        self,
        handle: ConnectionHandle,
        dataset_id: str,
    ) -> DatasetCapabilitySnapshot:
        del handle
        normalized = self._normalize_indicator_batch(dataset_id)
        indicators = [token for token in normalized.split(";") if token]
        return DatasetCapabilitySnapshot(
            source=self.namespace,
            dataset_id=dataset_id,
            resolved_dataset_id=normalized,
            preferred_transport="worldbank_v2",
            dimension_order=("country", "indicator", "date"),
            allowed_positions={},
            estimated_cardinality=max(len(indicators), 1),
            version_hint="v2",
            last_checked_at=datetime.now(UTC),
        )

    @staticmethod
    def _parse_countries(request: FetchRequest) -> str:
        return _worldbank_country_path(request)

    @staticmethod
    def _normalize_indicator_batch(dataset_id: str) -> str:
        return _worldbank_indicator_batch(dataset_id)

    @staticmethod
    def _parse_per_page(request: FetchRequest) -> int:
        return _worldbank_page_size(request)

    @staticmethod
    def _parse_additional_params(request: FetchRequest) -> dict[str, str]:
        return _worldbank_additional_params(request)

    @staticmethod
    def _parse_date_range(request: FetchRequest) -> str | None:
        return _worldbank_date_range(request)

    @staticmethod
    def _normalize_records(
        records: Sequence[Mapping[str, Any]],
        indicator_id: str,
    ) -> pd.DataFrame:
        """Delegate connector normalization to the shared projection owner."""

        return normalize_worldbank_records(records, indicator_id)


class _WorldBankWDITransportCapability:
    """World Bank WDI's exact request and raw-response interpretation."""

    connector_id = WorldBankConnector.connector_id

    def project_request(
        self,
        *,
        base_url: str,
        request: FetchRequest,
        page: int = 1,
    ) -> LiveTransportProjection:
        return _project_worldbank_v2_request(
            base_url=base_url,
            indicator_id=_worldbank_indicator_batch(request.dataset_id),
            countries=_worldbank_country_path(request),
            date_range=_worldbank_date_range(request),
            page_size=_worldbank_page_size(request),
            additional_params=_worldbank_additional_params(request),
            page=page,
        )

    def validate_response(
        self,
        *,
        request: FetchRequest,
        raw_body: bytes,
        status_code: int | None,
        data: object,
        row_count: int,
    ) -> LiveTransportResponseValidation:
        if status_code is None or not 200 <= status_code < 300:
            raise LiveTransportValidationError(
                "live_http_status_not_success",
                str(status_code),
            )
        try:
            raw_payload = json.loads(raw_body)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise LiveTransportValidationError(
                "live_raw_response_not_json",
                type(exc).__name__,
            ) from exc
        if (
            not isinstance(raw_payload, list)
            or len(raw_payload) < 2
            or not isinstance(raw_payload[0], Mapping)
            or not isinstance(raw_payload[1], list)
        ):
            raise LiveTransportValidationError("live_raw_response_shape_drift")
        metadata = raw_payload[0]
        raw_rows = raw_payload[1]
        try:
            page_metadata = (
                int(str(metadata.get("page"))),
                int(str(metadata.get("pages"))),
                int(str(metadata.get("per_page"))),
                int(str(metadata.get("total"))),
            )
        except (TypeError, ValueError) as exc:
            raise LiveTransportValidationError("live_raw_page_metadata_drift") from exc
        expected_page_size = WorldBankConnector._parse_per_page(request)
        if page_metadata != (1, 1, expected_page_size, len(raw_rows)):
            raise LiveTransportValidationError("live_raw_page_metadata_drift")
        if any(not isinstance(row, Mapping) for row in raw_rows):
            raise LiveTransportValidationError("live_raw_response_row_shape_drift")

        filters = dict(request.filters)
        countries = filters.get("country", ())
        if (
            set(filters) != {"country"}
            or len(countries) != 1
            or request.date_start is None
            or request.date_end is None
        ):
            raise LiveTransportValidationError("live_normalized_request_drift")
        country_code = countries[0]
        start_year = request.date_start.year
        end_year = request.date_end.year
        for row in raw_rows:
            indicator = row.get("indicator")
            if (
                not isinstance(indicator, Mapping)
                or indicator.get("id") != request.dataset_id
                or row.get("countryiso3code") != country_code
                or not _year_in_transport_scope(
                    row.get("date"),
                    start_year=start_year,
                    end_year=end_year,
                )
            ):
                raise LiveTransportValidationError("live_normalized_scope_drift")

        expected_frame = normalize_worldbank_records(raw_rows, request.dataset_id)
        if isinstance(data, pd.DataFrame):
            actual_frame = data
        elif isinstance(data, Sequence) and not isinstance(data, (str, bytes, bytearray)):
            records = list(data)
            if any(not isinstance(row, Mapping) for row in records):
                raise LiveTransportValidationError("live_normalized_rows_unresolved")
            actual_frame = pd.DataFrame(records)
        else:
            raise LiveTransportValidationError("live_normalized_rows_unresolved")

        normalized_rows = actual_frame.to_dict(orient="records")
        if (
            row_count != len(normalized_rows)
            or len(raw_rows) != len(normalized_rows)
            or any(
                row.get("indicator_id") != request.dataset_id
                or row.get("country_code") != country_code
                or not _year_in_transport_scope(
                    row.get("year"),
                    start_year=start_year,
                    end_year=end_year,
                )
                for row in normalized_rows
            )
        ):
            raise LiveTransportValidationError("live_normalized_scope_drift")
        if list(actual_frame.columns) != list(
            expected_frame.columns
        ) or not actual_frame.reset_index(drop=True).equals(expected_frame.reset_index(drop=True)):
            raise LiveTransportValidationError("live_normalized_raw_projection_drift")

        return LiveTransportResponseValidation(
            page_count=page_metadata[1],
            raw_rows=tuple(raw_rows),
            normalized_rows=tuple(expected_frame.to_dict(orient="records")),
        )


def _year_in_transport_scope(
    value: object,
    *,
    start_year: int,
    end_year: int,
) -> bool:
    """Check a source-native year without accepting boolean integer aliases."""

    if isinstance(value, bool):
        return False
    try:
        year = int(str(value))
    except (TypeError, ValueError):
        return False
    return start_year <= year <= end_year


WorldBankConnector.live_acquisition_transport = _WorldBankWDITransportCapability()


def _update_header_consensus(
    *,
    current: str | None,
    conflicted: bool,
    candidate: str | None,
) -> tuple[str | None, bool]:
    if conflicted:
        return None, True
    if candidate is None:
        return current, False
    if current is None:
        return candidate, False
    if current == candidate:
        return current, False
    return None, True


_retry_after_seconds = retry_after_seconds

__all__ = ["WorldBankConnector", "_retry_after_seconds", "normalize_worldbank_records"]
