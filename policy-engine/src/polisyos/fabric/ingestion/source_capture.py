"Read one held, host-installed finite source and verify its selected capture."

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from .finite_source_owner import FiniteJsonlSourceOwner as _FiniteJsonlSourceOwner
from .finite_source_owner import FiniteSourceOwnerError
from .partition_capture import (
    VerifiedPartitionCapture,
    read_verified_partition_capture,
    require_current_partition_capture,
)

if TYPE_CHECKING:
    from contextlib import AbstractContextManager

    from polisyos.fabric.connectors.base import ConnectionConfig

    from .source_progress import FiniteSourceProgressReader, ReconciledSourceFrame

__all__ = [
    "FiniteSourceOwnerError",
    "FiniteSourceReadPort",
    "VerifiedPartitionCapture",
    "is_finite_source_owner",
    "read_verified_partition_capture",
    "require_current_partition_capture",
]


class FiniteSourceReadPort(Protocol):
    """Describe the read operations Runtime needs, without a publication method."""

    @property
    def reader(self) -> FiniteSourceProgressReader: ...

    @property
    def tenant_id(self) -> str: ...

    @property
    def cell_id(self) -> str: ...

    @property
    def capture_spiffe_id(self) -> str: ...

    def hold_current_generation(
        self, *, expected_history_sha256: str, connection: ConnectionConfig
    ) -> AbstractContextManager[ReconciledSourceFrame]:
        """Hold the requested source generation while the caller verifies its cut."""
        ...


def is_finite_source_owner(value: object) -> bool:
    """Check exact native type only. Scope, grants and freshness need separate checks."""
    return type(value) is _FiniteJsonlSourceOwner
