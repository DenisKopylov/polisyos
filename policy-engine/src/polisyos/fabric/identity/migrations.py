"""Schema migrations owned by the Fabric identity manifest model."""

from __future__ import annotations

from typing import TYPE_CHECKING

from polisyos.common import migrations as common_migrations

from .manifest import MANIFEST_CURRENT_VERSION

if TYPE_CHECKING:
    from polisyos.common.migrations import ArtifactPayload


def migrate_manifest_0_9_to_1_0(data: ArtifactPayload) -> ArtifactPayload:
    """Rename the supported 0.9 manifest aliases without inventing fields.

    This is a format conversion only.  It deliberately does not validate the
    Fabric DTO, resolve duplicate aliases, or manufacture provenance and
    timestamp fields that were not present in the legacy payload.
    """
    if "datasetName" in data and "dataset_name" not in data:
        data["dataset_name"] = data.pop("datasetName")
    if "rawHash" in data and "raw_hash" not in data:
        data["raw_hash"] = data.pop("rawHash")
    return data


def register_manifest_migration() -> None:
    """Register the Fabric-owned manifest migration with Common's engine."""
    common_migrations.register_migration("dataset_manifest", "0.9", MANIFEST_CURRENT_VERSION)(
        migrate_manifest_0_9_to_1_0
    )


__all__ = [
    "MANIFEST_CURRENT_VERSION",
    "migrate_manifest_0_9_to_1_0",
    "register_manifest_migration",
]
