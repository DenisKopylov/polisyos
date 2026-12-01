"""Internal contracts for registered, protected live connector transports."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from collections.abc import Mapping

    from polisyos.fabric.connectors._registry_models import _ConnectorRegistrationBinding
    from polisyos.fabric.connectors.base import FetchRequest
    from polisyos.fabric.connectors.components import ConnectorComponent
    from polisyos.fabric.connectors.registry_core_parts import ConnectorRegistry


@dataclass(frozen=True, slots=True)
class LiveTransportProjection:
    """One code-owned connector request projection."""

    url: str
    params: tuple[tuple[str, str], ...]

    def params_mapping(self) -> dict[str, str]:
        """Return the connector parameters in their established insertion order."""

        return dict(self.params)


@dataclass(frozen=True, slots=True)
class LiveTransportResponseValidation:
    """Recomputed response facts returned by a registered transport owner."""

    page_count: int
    raw_rows: tuple[Mapping[str, Any], ...]
    normalized_rows: tuple[Mapping[str, Any], ...]


class LiveTransportValidationError(ValueError):
    """Typed refusal from a connector-owned raw-to-normalized verifier."""

    def __init__(self, code: str, detail: str | None = None) -> None:
        self.code = code
        self.detail = detail or code
        super().__init__(f"{code}: {self.detail}")


class LiveAcquisitionTransportCapability(Protocol):
    """Code-owned request projection and response verifier for one connector."""

    connector_id: str

    def project_request(
        self,
        *,
        base_url: str,
        request: FetchRequest,
        page: int = 1,
    ) -> LiveTransportProjection:
        """Project one request using the selected connector's transport rules."""

    def validate_response(
        self,
        *,
        request: FetchRequest,
        raw_body: bytes,
        status_code: int | None,
        data: object,
        row_count: int,
    ) -> LiveTransportResponseValidation:
        """Recompute response paging, source scope, and normalized projection."""


@dataclass(frozen=True, slots=True)
class LiveAcquisitionTransportSelection:
    """One capability tied to its exact admitted connector registration."""

    registry: ConnectorRegistry
    capability: LiveAcquisitionTransportCapability
    registration_binding: _ConnectorRegistrationBinding
    component: ConnectorComponent
    component_id: str
    connector_class: str


__all__ = [
    "LiveAcquisitionTransportCapability",
    "LiveAcquisitionTransportSelection",
    "LiveTransportProjection",
    "LiveTransportResponseValidation",
    "LiveTransportValidationError",
]
