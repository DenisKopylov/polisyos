"""Runtime-safe provenance DTOs for Data Forge snapshot bindings."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ._lazy import lazy_dir, load_lazy_export

if TYPE_CHECKING:
    from polisyos.data_forge._impl.provenance_manifest import (
        OfficialSnapshotAnswer as OfficialSnapshotAnswer,
    )

_EXPORTS = {
    "OfficialSnapshotAnswer": "polisyos.data_forge._impl.provenance_manifest",
}


def __getattr__(name: str) -> object:
    """Resolve a provenance DTO only when the consumer requests it."""
    return load_lazy_export(name, exports=_EXPORTS, module_name=__name__, namespace=globals())


def __dir__() -> list[str]:
    """Return the public provenance names without resolving their implementations."""
    return lazy_dir(globals(), _EXPORTS)


__all__ = sorted(_EXPORTS)
