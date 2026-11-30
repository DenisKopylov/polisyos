"""
Schema registry for managing and discovering schemas.

Provides:
- Schema registration and lookup
- Version management
- CAS-based caching
- Schema discovery
"""

from __future__ import annotations

import json
import re
import threading
from contextlib import suppress
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.common.logger import get_logger
from polisyos.core.artifacts import ensure_directory_durable, fsync_directory, write_bytes_once
from polisyos.core.errors import ErrorCategory, PolicyOSError
from polisyos.fabric.connectors.contracts.evolution import EvolutionReport, SchemaEvolution
from polisyos.fabric.connectors.contracts.governance import SchemaApprovalMetadata
from polisyos.fabric.connectors.contracts.schema import SCHEMA_ID_PATTERN, DataSchema, SchemaVersion
from polisyos.fabric.io.atomic import (
    atomic_write_json,
    file_lock,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

logger = get_logger(__name__)

REGISTRY_SCHEMA_VERSION = "1.0"
_CANONICAL_VERSION = r"[0-9]+\.[0-9]+\.[0-9]+"


class SchemaNotFoundError(PolicyOSError):
    """Raised when a schema is not found in the registry."""

    default_stage = "fabric.connectors.schema_registry"
    default_category = ErrorCategory.VALIDATION

    def __init__(self, schema_id: str, version: SchemaVersion | None = None) -> None:
        self.schema_id = schema_id
        self.version = version
        msg = f"Schema '{schema_id}' not found"
        if version:
            msg = f"Schema '{schema_id}' version {version} not found"
        super().__init__(msg)


class SchemaVersionConflictError(PolicyOSError):
    """Raised when registering a schema with conflicting version."""

    default_stage = "fabric.connectors.schema_registry"
    default_category = ErrorCategory.VALIDATION

    def __init__(
        self,
        schema_id: str,
        existing_version: SchemaVersion,
        new_version: SchemaVersion,
        existing_hash: str | None = None,
        new_hash: str | None = None,
    ) -> None:
        self.schema_id = schema_id
        self.existing_version = existing_version
        self.new_version = new_version
        self.existing_hash = existing_hash
        self.new_hash = new_hash
        msg = (
            f"Schema '{schema_id}' version {new_version} conflicts with existing {existing_version}"
        )
        if existing_hash and new_hash:
            msg += f" (hash {existing_hash[:8]} != {new_hash[:8]})"
        super().__init__(msg)


class SchemaRegistration(BaseModel):
    """Metadata about a registered schema."""

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        populate_by_name=True,
        serialize_by_alias=True,
    )

    registered_schema: DataSchema = Field(alias="schema")
    content_hash: str
    registered_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    registered_by: str = ""
    approval: SchemaApprovalMetadata = Field(default_factory=SchemaApprovalMetadata)

    @model_validator(mode="after")
    def _validate_content_hash(self) -> SchemaRegistration:
        if self.content_hash != self.registered_schema.content_hash:
            raise ValueError(
                "SchemaRegistration content_hash does not match registered schema content_hash"
            )
        return self

    # Preserve the existing instance accessor over BaseModel.schema's classmethod.
    # N5 permits a narrow override residual after the compatibility check.
    @property
    def schema(self) -> DataSchema:  # type: ignore[override]
        """Backwards-compatible accessor for callers using ``registration.schema``."""
        return self.registered_schema

    @classmethod
    def from_schema(
        cls,
        schema: DataSchema,
        registered_by: str = "",
        approval: SchemaApprovalMetadata | None = None,
    ) -> SchemaRegistration:
        return cls(
            registered_schema=schema,
            content_hash=schema.content_hash,
            registered_by=registered_by,
            approval=approval or SchemaApprovalMetadata(),
        )


class SchemaRegistry:
    """
    In-memory schema registry with version management.

    Usage:
        registry = SchemaRegistry()

        # Register a schema
        registry.register(my_schema)

        # Get latest version
        schema = registry.get("my.schema.id")

        # Get specific version
        schema = registry.get("my.schema.id", version=SchemaVersion(1, 0, 0))

        # Check compatibility
        compatible = registry.is_compatible_upgrade(old_schema, new_schema)
    """

    def __init__(self) -> None:
        self._schemas: dict[str, dict[SchemaVersion, SchemaRegistration]] = {}
        self._evolution = SchemaEvolution()
        self._lock = threading.Lock()

    def register(
        self,
        schema: DataSchema,
        registered_by: str = "",
        allow_overwrite: bool = False,
        approval: SchemaApprovalMetadata | None = None,
    ) -> SchemaRegistration:
        """
        Register a schema in the registry.

        Args:
            schema: Schema to register
            registered_by: Identifier of who registered it
            allow_overwrite: If True, allow overwriting existing version

        Returns:
            SchemaRegistration with metadata

        Raises:
            SchemaVersionConflictError: If version already exists and allow_overwrite=False
        """
        schema_id = schema.schema_id
        version = schema.version

        with self._lock:
            versions = self._schemas.setdefault(schema_id, {})
            existing = versions.get(version)
            registration = self._registration_for_write(
                schema,
                existing=existing,
                registered_by=registered_by,
                allow_overwrite=allow_overwrite,
                approval=approval,
            )
            if registration is existing:
                return registration
            versions[version] = registration

        self._log_registration(registration)
        return registration

    @staticmethod
    def _registration_for_write(
        schema: DataSchema,
        *,
        existing: SchemaRegistration | None,
        registered_by: str,
        allow_overwrite: bool,
        approval: SchemaApprovalMetadata | None,
    ) -> SchemaRegistration:
        if existing is not None and not allow_overwrite:
            if existing.content_hash != schema.content_hash:
                raise SchemaVersionConflictError(
                    schema.schema_id,
                    existing.schema.version,
                    schema.version,
                    existing_hash=existing.content_hash,
                    new_hash=schema.content_hash,
                )
            return existing
        return SchemaRegistration.from_schema(schema, registered_by, approval=approval)

    @staticmethod
    def _log_registration(registration: SchemaRegistration) -> None:
        schema = registration.registered_schema
        logger.info(
            "Schema registered",
            extra={
                "schema_id": schema.schema_id,
                "version": str(schema.version),
                "content_hash": registration.content_hash,
            },
        )

    def get(self, schema_id: str, version: SchemaVersion | None = None) -> DataSchema:
        """
        Get a schema by ID and optional version.

        Args:
            schema_id: Schema identifier
            version: Specific version, or None for latest

        Returns:
            DataSchema

        Raises:
            SchemaNotFoundError: If schema not found
        """
        if schema_id not in self._schemas:
            raise SchemaNotFoundError(schema_id, version)

        versions = self._schemas[schema_id]

        if version is not None:
            if version not in versions:
                raise SchemaNotFoundError(schema_id, version)
            return versions[version].schema

        latest_version = max(versions.keys())
        return versions[latest_version].schema

    def get_registration(
        self, schema_id: str, version: SchemaVersion | None = None
    ) -> SchemaRegistration:
        """Get schema registration with metadata."""
        if schema_id not in self._schemas:
            raise SchemaNotFoundError(schema_id, version)

        versions = self._schemas[schema_id]

        if version is not None:
            if version not in versions:
                raise SchemaNotFoundError(schema_id, version)
            return versions[version]

        latest_version = max(versions.keys())
        return versions[latest_version]

    def list_schemas(self) -> list[str]:
        """List all registered schema IDs."""
        return list(self._schemas.keys())

    def list_versions(self, schema_id: str) -> list[SchemaVersion]:
        """List all versions of a schema."""
        if schema_id not in self._schemas:
            return []
        return sorted(self._schemas[schema_id].keys())

    def contains(self, schema_id: str, version: SchemaVersion | None = None) -> bool:
        """Check if schema exists in registry."""
        if schema_id not in self._schemas:
            return False
        if version is None:
            return True
        return version in self._schemas[schema_id]

    def compare_versions(
        self,
        schema_id: str,
        source_version: SchemaVersion,
        target_version: SchemaVersion,
    ) -> EvolutionReport:
        """Compare two versions of the same schema."""
        source = self.get(schema_id, source_version)
        target = self.get(schema_id, target_version)
        return self._evolution.compare(source, target)

    def is_compatible_upgrade(
        self,
        schema_id: str,
        from_version: SchemaVersion,
        to_version: SchemaVersion,
    ) -> bool:
        """Check if upgrading between versions is backward-compatible."""
        report = self.compare_versions(schema_id, from_version, to_version)
        return report.is_compatible

    def unregister(self, schema_id: str, version: SchemaVersion | None = None) -> bool:
        """
        Remove a schema from the registry.

        Args:
            schema_id: Schema to remove
            version: Specific version, or None to remove all versions

        Returns:
            True if something was removed
        """
        with self._lock:
            if schema_id not in self._schemas:
                return False

            if version is None:
                del self._schemas[schema_id]
                return True

            if version in self._schemas[schema_id]:
                del self._schemas[schema_id][version]
                if not self._schemas[schema_id]:
                    del self._schemas[schema_id]
                return True

        return False

    def __contains__(self, schema_id: str) -> bool:
        return schema_id in self._schemas

    def __len__(self) -> int:
        return sum(len(versions) for versions in self._schemas.values())

    def __iter__(self) -> Iterator[DataSchema]:
        """Iterate over all schema versions."""
        for versions in self._schemas.values():
            for registration in versions.values():
                yield registration.schema


class FileBackedSchemaRegistry(SchemaRegistry):
    """
    Schema registry with one directory per exact stored identity.

    Stores schemas under ``_by_schema_id/<schema_id>/<version>.json``. Opening
    an older registry validates its stored records before moving their original
    bytes out of the former dot-to-underscore directories.

    Conflicting records for the same ID and version stop migration.
    """

    def __init__(self, base_dir: Path) -> None:
        super().__init__()
        self._base_dir = base_dir
        self._canonical_root = base_dir / "_by_schema_id"
        self._lock_path = base_dir / ".schema_registry.lock"
        ensure_directory_durable(base_dir)
        with file_lock(self._lock_path):
            if self._canonical_root.is_symlink():
                raise ValueError("Schema registry storage root must be a directory")
            self._recover_temporary_records()
            self._load_all()

    def _recover_temporary_records(self) -> None:
        version = _CANONICAL_VERSION
        writer_name = rf"(?:\.{version}\.json\.[^.]+\.tmp|{version}\.json\.tmp-[0-9a-f]{{32}})"
        for path in self._canonical_root.glob("*/*"):
            if (
                not path.parent.is_symlink()
                and re.fullmatch(SCHEMA_ID_PATTERN, path.parent.name) is not None
                and re.fullmatch(writer_name, path.name) is not None
            ):
                with suppress(OSError):
                    path.unlink()

    def _schema_dir(self, schema_id: str) -> Path:
        if re.fullmatch(SCHEMA_ID_PATTERN, schema_id) is None:
            raise ValueError(f"Invalid schema identity: {schema_id!r}")
        path = self._canonical_root / schema_id
        if self._canonical_root.is_symlink() or path.is_symlink():
            raise ValueError(f"Invalid schema registry directory: {path}")
        return path

    def _schema_file(self, schema_id: str, version: SchemaVersion) -> Path:
        return self._schema_dir(schema_id) / f"{version}.json"

    def _prepare_schema_directory(self, path: Path) -> None:
        ensure_directory_durable(path.parent)
        fsync_directory(self._base_dir)
        fsync_directory(self._canonical_root)

    def _read_registration(self, path: Path, *, legacy: bool = False) -> SchemaRegistration:
        if path.is_symlink() or path.parent.is_symlink():
            raise ValueError(f"Invalid schema registry path: {path}")
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Schema registry record must be a JSON object")
        if data.get("registry_schema_version", REGISTRY_SCHEMA_VERSION) != REGISTRY_SCHEMA_VERSION:
            raise ValueError("Unsupported schema registry version")
        schema = DataSchema.model_validate(data.get("schema", data))
        expected = (
            (self._base_dir / schema.schema_id.replace(".", "_") / path.name)
            if legacy
            else self._schema_file(schema.schema_id, schema.version)
        )
        if path != expected or SchemaVersion.parse(path.stem) != schema.version:
            raise ValueError(
                f"Schema registry path does not match its stored ID and version: {path}"
            )
        registered_at = data.get("registered_at")
        return SchemaRegistration(
            registered_schema=schema,
            content_hash=data.get("content_hash", schema.content_hash),
            registered_at=datetime.fromisoformat(registered_at)
            if registered_at
            else datetime.now(UTC),
            registered_by=data.get("registered_by", ""),
            approval=SchemaApprovalMetadata.model_validate(data.get("approval") or {}),
        )

    def _remember_registration(self, registration: SchemaRegistration) -> None:
        schema = registration.registered_schema
        with self._lock:
            self._schemas.setdefault(schema.schema_id, {})[schema.version] = registration

    def _load_all(self) -> None:
        records: dict[Path, tuple[Path, SchemaRegistration]] = {}
        identical_legacy_files: list[tuple[Path, Path]] = []
        for root in (self._canonical_root, self._base_dir):
            legacy = root == self._base_dir
            for path in sorted(root.glob("*/*.json")):
                if (legacy and path.parent == self._canonical_root) or (
                    not legacy and re.fullmatch(_CANONICAL_VERSION, path.stem) is None
                ):
                    continue
                try:
                    registration = self._read_registration(path, legacy=legacy)
                except (OSError, TypeError, ValueError) as exc:
                    logger.warning(f"Failed to load schema from {path}: {exc}")
                    continue
                schema = registration.registered_schema
                target = self._schema_file(schema.schema_id, schema.version)
                existing = records.get(target)
                if existing is None:
                    records[target] = (path, registration)
                    continue
                existing_path, existing_registration = existing
                if (
                    registration != existing_registration
                    and path.read_bytes() != existing_path.read_bytes()
                ):
                    raise ValueError(
                        f"Conflicting schema registry records: {existing_path}, {path}"
                    )
                identical_legacy_files.append((path, target))

        for target, (path, _) in records.items():
            if path != target and (target.exists() or target.is_symlink()):
                raise ValueError(f"Conflicting schema registry destination: {target}")
        for target, (path, registration) in records.items():
            if path != target:
                self._prepare_schema_directory(target)
                if not write_bytes_once(target, path.read_bytes(), durable_parent=True):
                    raise ValueError(f"Conflicting schema registry destination: {target}")
                path.unlink()
                fsync_directory(path.parent)
            self._remember_registration(registration)
        for path, target in identical_legacy_files:
            self._prepare_schema_directory(target)
            fsync_directory(target.parent)
            path.unlink()
            fsync_directory(path.parent)

    def register(
        self,
        schema: DataSchema,
        registered_by: str = "",
        allow_overwrite: bool = False,
        approval: SchemaApprovalMetadata | None = None,
    ) -> SchemaRegistration:
        """Register and persist schema."""
        with file_lock(self._lock_path):
            schema_file = self._schema_file(schema.schema_id, schema.version)
            existing = (
                self._read_registration(schema_file)
                if schema_file.exists() or schema_file.is_symlink()
                else None
            )
            registration = self._registration_for_write(
                schema,
                existing=existing,
                registered_by=registered_by,
                allow_overwrite=allow_overwrite,
                approval=approval,
            )
            if registration is not existing:
                self._prepare_schema_directory(schema_file)
                payload = registration.model_dump(mode="json")
                payload["registry_schema_version"] = REGISTRY_SCHEMA_VERSION
                _atomic_write_json(schema_file, payload)
                self._log_registration(registration)
            self._remember_registration(registration)
        return registration

    def unregister(self, schema_id: str, version: SchemaVersion | None = None) -> bool:
        """Remove schema and delete from disk."""
        if re.fullmatch(SCHEMA_ID_PATTERN, schema_id) is None:
            return False
        with file_lock(self._lock_path):
            schema_dir = self._schema_dir(schema_id)
            if version is None:
                files = tuple(
                    path
                    for path in schema_dir.glob("*.json")
                    if re.fullmatch(_CANONICAL_VERSION, path.stem) is not None
                )
            else:
                schema_file = self._schema_file(schema_id, version)
                files = (schema_file,) if schema_file.exists() else ()
            for path in files:
                self._read_registration(path)
            for path in files:
                path.unlink()
            if files:
                fsync_directory(schema_dir)
                if version is None and not any(schema_dir.iterdir()):
                    schema_dir.rmdir()
                    fsync_directory(self._canonical_root)
            super().unregister(schema_id, version)
            return bool(files)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    def _validate_tmp(tmp_path: Path) -> None:
        data = json.loads(tmp_path.read_text(encoding="utf-8"))
        if data.get("registry_schema_version") != REGISTRY_SCHEMA_VERSION:
            raise ValueError("invalid registry schema version")
        schema = DataSchema.model_validate(data.get("schema"))
        SchemaApprovalMetadata.model_validate(data.get("approval") or {})
        if data.get("content_hash") != schema.content_hash:
            raise ValueError("schema registry content_hash mismatch")

    atomic_write_json(path, payload, validate_tmp=_validate_tmp)
    fsync_directory(path.parent)
