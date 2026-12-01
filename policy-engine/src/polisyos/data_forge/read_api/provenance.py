"""Runtime-safe provenance DTOs for Data Forge snapshot bindings."""

from __future__ import annotations

from typing import TYPE_CHECKING

from polisyos.ir.api import lazy_dir, resolve_lazy_export

from ._lazy import PROVENANCE_EXPORTS as _EXPORTS

if TYPE_CHECKING:
    from polisyos.data_forge._impl.provenance_manifest import (
        OfficialSnapshotAnswer as OfficialSnapshotAnswer,
    )


def __getattr__(name: str) -> object:
    """Resolve a provenance DTO only when the consumer requests it."""
    return resolve_lazy_export(name, exports=_EXPORTS, namespace=globals())


def __dir__() -> list[str]:
    """Return the public provenance names without resolving their implementations."""
    return lazy_dir(globals(), _EXPORTS)


__all__ = sorted(_EXPORTS)
