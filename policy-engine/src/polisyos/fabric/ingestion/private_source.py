"""Rights-bound intake of a limited projection from the stock tabular connector."""

from __future__ import annotations

import hmac
import re
from dataclasses import dataclass, field
from datetime import date
from hashlib import sha256
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from polisyos.core.artifacts import (
    ArtifactGovernanceInfo,
    ArtifactTenantContextInfo,
    ArtifactWriteOptions,
    ProducerInfo,
    SchemaInfo,
    input_ref_from_artifact_ref,
    validate_core_model_json_artifact,
)
from polisyos.core.contracts import DataSnapshot
from polisyos.fabric.connectors.base import ConnectionConfig, FetchRequest
from polisyos.fabric.connectors.sources._file_common import (
    _bind_bounded_local_file_read,
    _capture_bounded_local_file,
)
from polisyos.fabric.connectors.sources.file_tabular import FileTabularConnector
from polisyos.fabric.ingestion.source_rights import (
    SourceAccessRefusal,
    SourceHolder,
    SourceUseRequest,
)
from polisyos.fabric.security.access_control import DataClassification, classification_allowed

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

    from polisyos.core.artifacts import ArtifactRef, CoreJSONArtifactStore
    from polisyos.core.security import AccessScope
    from polisyos.fabric.ingestion.source_rights import (
        SourceEffect,
        SourceRightsHead,
        SourceRightsJournal,
    )

_PRIVATE_SOURCE_PRODUCER = "fabric.private_source"
_VALUE_CAP = 1_000_000_000
_BYTE_CAP = 1_048_576


@dataclass(frozen=True, slots=True, kw_only=True)
class PrivateSourceLocation:
    """Deployment-owned file and admitted columns under one approved folder."""

    approved_folder: Path = field(repr=False)
    relative_file: Path = field(repr=False)
    holder: SourceHolder
    source_id: str
    storage_profile: str
    date_column: str
    value_column: str
    protected_unit_column: str | None = None
    _root_identity: tuple[int, int] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        names = (self.source_id, self.storage_profile, self.date_column, self.value_column)
        if (
            not self.approved_folder.is_absolute()
            or self.relative_file.is_absolute()
            or ".." in self.relative_file.parts
            or self.relative_file.suffix not in {".csv", ".jsonl"}
            or any(not name or name != name.strip() for name in names)
            or self.date_column == self.value_column
            or self.protected_unit_column in {self.date_column, self.value_column, ""}
        ):
            raise ValueError("private_source_location_invalid")
        folder = self.approved_folder.resolve(strict=True)
        if self.approved_folder.is_symlink() or not folder.is_dir():
            raise ValueError("private_source_location_invalid")
        metadata = folder.stat(follow_symlinks=False)
        object.__setattr__(self, "approved_folder", folder)
        object.__setattr__(self, "_root_identity", (metadata.st_dev, metadata.st_ino))

    @property
    def dataset_id(self) -> str:
        """Return the dataset identifier reported by the stock connector."""
        return self.relative_file.stem.replace(".", "_")

    def _config(self) -> ConnectionConfig:
        return ConnectionConfig(
            url=str(self.approved_folder / self.relative_file),
            headers={"X-File-MaxBytes": str(_BYTE_CAP)},
        )


class PrivateSourceDescription(BaseModel):
    """Safe catalog metadata for the grant-selected source version."""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    request: SourceUseRequest
    holder: SourceHolder
    dataset_id: str
    connector_id: Literal["files.tabular"] = "files.tabular"
    connector_version: str
    legal_profile: str
    storage_profile: str
    rights_revision: int
    grant_event_sha256: str
    effective_at: AwareDatetime
    expires_at: AwareDatetime
    source_version_status: Literal["appointed"] = "appointed"


class PrivateSourceBasis(BaseModel):
    """Connector-observed input version and schema for a persisted projection."""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    schema_version: Literal["1.0"] = "1.0"
    description: PrivateSourceDescription
    source_schema_id: str
    source_schema_version: str
    transport_version: str
    observed_at: AwareDatetime
    admitted_columns: tuple[Literal["observation_date", "value"], ...] = (
        "observation_date",
        "value",
    )
    row_count: Annotated[int, Field(ge=0)]


class PrivateSourceRow(BaseModel):
    """Purpose-limited row with holder-only fields removed."""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    observation_date: date
    value: Annotated[int, Field(ge=-_VALUE_CAP, le=_VALUE_CAP)]


class PrivateSourceRows(BaseModel):
    """Normalized data consumed through a standard DataSnapshot reference."""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    schema_version: Literal["1.0"] = "1.0"
    grant_event_sha256: str
    rows: tuple[PrivateSourceRow, ...]


@dataclass(frozen=True, slots=True)
class _PrivateSourceSlice:
    """Keep selected rows in memory and return only keyed identities for disclosure."""

    basis: PrivateSourceBasis
    rows: PrivateSourceRows
    protected_unit_digests: tuple[str, ...] = ()


def _normal_row(day: object, value: object, request: SourceUseRequest) -> PrivateSourceRow | None:
    try:
        observed = date.fromisoformat(str(day))
    except ValueError:
        raise SourceAccessRefusal("private_source_observation_date_invalid") from None
    if not request.window.start <= observed <= request.window.end:
        return None
    integer = str(value)
    if re.fullmatch(r"-?[0-9]{1,10}", integer) is None or abs(int(integer)) > _VALUE_CAP:
        raise SourceAccessRefusal("private_source_value_outside_profile")
    return PrivateSourceRow(observation_date=observed, value=int(integer))


class PrivateSourceService:
    """Use the stock tabular connector within one exact signed source assignment."""

    def __init__(
        self, journal: SourceRightsJournal, locations: Iterable[PrivateSourceLocation]
    ) -> None:
        self._rights = journal
        self._locations: dict[str, PrivateSourceLocation] = {}
        for location in locations:
            if location.source_id in self._locations:
                raise ValueError("private_source_location_duplicate")
            self._locations[location.source_id] = location

    @property
    def rights(self) -> SourceRightsJournal:
        """Share the canonical source authority with the downstream egress fence."""
        return self._rights

    def _protected_unit_column_basis(self) -> tuple[tuple[str, str, str, str], ...]:
        """Bind disclosure state to the deployment's row and unit columns."""
        return tuple(
            sorted(
                (
                    location.source_id,
                    location.date_column,
                    location.value_column,
                    location.protected_unit_column or "",
                )
                for location in self._locations.values()
            )
        )

    def _location(self, head: SourceRightsHead) -> PrivateSourceLocation:
        grant = head.grant
        location = self._locations.get(grant.source_id)
        if (
            location is None
            or location.holder != grant.holder
            or location.storage_profile != grant.storage_profile
        ):
            raise SourceAccessRefusal("private_source_deployment_binding_mismatch")
        return location

    @staticmethod
    def _description(
        request: SourceUseRequest, location: PrivateSourceLocation, head: SourceRightsHead
    ) -> PrivateSourceDescription:
        return PrivateSourceDescription(
            request=request,
            holder=location.holder,
            dataset_id=location.dataset_id,
            connector_version=FileTabularConnector.metadata.version,
            legal_profile=head.grant.legal_profile,
            storage_profile=location.storage_profile,
            rights_revision=head.rights_revision,
            grant_event_sha256=head.grant_event_sha256,
            effective_at=head.grant.effective_at,
            expires_at=head.grant.expires_at,
        )

    async def inspect(
        self, scope: AccessScope, request: SourceUseRequest
    ) -> PrivateSourceDescription:
        """Discover the one approved file without opening its contents."""
        with self.rights.admit(scope, request, ("discover",)) as head:
            location = self._location(head)
            connector = FileTabularConnector()
            handle = await connector.connect(location._config())
            try:
                ids = [item.dataset_id async for item in connector.list_datasets(handle)]
            finally:
                await connector.disconnect(handle)
            if ids != [location.dataset_id]:
                raise SourceAccessRefusal("private_source_catalog_binding_mismatch")
            return self._description(request, location, head)

    async def _read_slice(
        self,
        scope: AccessScope,
        request: SourceUseRequest,
        effects: tuple[SourceEffect, ...],
        *,
        require_distinct_units: bool = False,
        unit_digest_key: bytes | None = None,
    ) -> _PrivateSourceSlice:
        if unit_digest_key is not None and (
            type(unit_digest_key) is not bytes or len(unit_digest_key) < 32
        ):
            raise ValueError("private_source_protected_unit_digest_key_invalid")
        allowed, _ = classification_allowed(
            scope, DataClassification.CONFIDENTIAL, purpose_of_use=request.purpose
        )
        with self.rights.admit(scope, request, effects) as head:
            if not allowed:
                raise SourceAccessRefusal("private_source_classification_forbidden")
            location = self._location(head)
            connector = FileTabularConnector()
            try:
                root = location.approved_folder.resolve(strict=True)
                absolute_file = root / location.relative_file
                if absolute_file.resolve(strict=True) != absolute_file:
                    raise SourceAccessRefusal("private_source_file_alias_refused")
                config = location._config()
                selection = _capture_bounded_local_file(
                    approved_root=root,
                    resolved_file=absolute_file,
                    config_fingerprint=config.cache_scope_fingerprint,
                )
                if selection.root_identity != location._root_identity:
                    raise SourceAccessRefusal("private_source_folder_changed")
                handle = await connector.connect(config)
                try:
                    with _bind_bounded_local_file_read(selection, config):
                        result = await connector.fetch(
                            handle, FetchRequest(dataset_id=location.dataset_id)
                        )
                finally:
                    await connector.disconnect(handle)
            except SourceAccessRefusal:
                raise
            except (OSError, TypeError, ValueError):
                raise SourceAccessRefusal("private_source_transport_refused") from None
            if result.version.content_hash != request.source_sha256:
                raise SourceAccessRefusal("private_source_version_not_admitted")
            columns = [location.date_column, location.value_column]
            if require_distinct_units:
                if location.protected_unit_column is None:
                    raise SourceAccessRefusal("private_source_protected_unit_not_established")
                columns.append(location.protected_unit_column)
            if not set(columns).issubset(result.data.columns):
                raise SourceAccessRefusal("private_source_schema_not_admitted")
            rows: list[PrivateSourceRow] = []
            units: set[str] = set()
            unit_digests: list[str] = []
            for item in result.data[columns].itertuples(index=False, name=None):
                row = _normal_row(item[0], item[1], request)
                if row is None:
                    continue
                if require_distinct_units:
                    unit = str(item[2])
                    if unit.casefold() in {"", "nan", "none", "<na>"} or unit in units:
                        raise SourceAccessRefusal("private_source_protected_unit_not_unique")
                    units.add(unit)
                    if unit_digest_key is not None:
                        unit_digests.append(
                            hmac.new(unit_digest_key, unit.encode("utf-8"), sha256).hexdigest()
                        )
                rows.append(row)
            basis = PrivateSourceBasis(
                description=self._description(request, location, head),
                source_schema_id=result.schema_id,
                source_schema_version=result.schema_version,
                transport_version=result.version.value,
                observed_at=result.fetched_at,
                row_count=len(rows),
            )
            return _PrivateSourceSlice(
                basis=basis,
                rows=PrivateSourceRows(
                    grant_event_sha256=head.grant_event_sha256, rows=tuple(rows)
                ),
                protected_unit_digests=tuple(unit_digests),
            )

    @staticmethod
    def _require_store(scope: AccessScope, store: CoreJSONArtifactStore) -> None:
        scope_check = getattr(store, "has_scoped_read_owner", None)
        if (
            scope.cell_id is None
            or not callable(scope_check)
            or not scope_check(tenant_id=scope.tenant_id, cell_id=scope.cell_id)
        ):
            raise SourceAccessRefusal("private_source_cas_scope_not_admitted")

    async def materialize(
        self, scope: AccessScope, request: SourceUseRequest, *, store: CoreJSONArtifactStore
    ) -> ArtifactRef:
        """Return a selected DataSnapshot after its source dependencies are enrolled."""
        self._require_store(scope, store)
        selected = await self._read_slice(scope, request, ("read", "derive", "store", "release"))
        basis, rows = selected.basis, selected.rows
        with self.rights.admit(scope, request, ("derive", "store", "release")):
            data_ref = self._write(
                store, scope, rows, kind="fabric.private_source_rows", schema="PrivateSourceRows"
            )
            basis_ref = self._write(
                store, scope, basis, kind="fabric.private_source_basis", schema="PrivateSourceBasis"
            )
            snapshot = DataSnapshot(
                data_ref=data_ref,
                data_schema_ref=basis_ref,
                stats={"row_count": len(rows.rows)},
            )
            snapshot_ref = self._write(
                store,
                scope,
                snapshot,
                kind=DataSnapshot.ARTIFACT_KIND,
                schema=DataSnapshot.ARTIFACT_SCHEMA_NAME,
                inputs=((data_ref, "data_ref"), (basis_ref, "data_schema_ref")),
                version=DataSnapshot.ARTIFACT_SCHEMA_VERSION,
            )
        self.rights.bind_artifacts(scope, request, (data_ref, basis_ref, snapshot_ref))
        return snapshot_ref

    @staticmethod
    def _write(
        store: CoreJSONArtifactStore,
        scope: AccessScope,
        payload: BaseModel,
        *,
        kind: str,
        schema: str,
        version: str = "1.0",
        inputs: tuple[tuple[ArtifactRef, str], ...] = (),
    ) -> ArtifactRef:
        return store.put_json(
            payload,
            ArtifactWriteOptions(
                kind=kind,
                media_type="application/json",
                schema=SchemaInfo(name=schema, version=version),
                producer=ProducerInfo(component=_PRIVATE_SOURCE_PRODUCER, version="1"),
                inputs=[input_ref_from_artifact_ref(ref, role=role) for ref, role in inputs],
                governance=ArtifactGovernanceInfo(classification="internal"),
                tenant_context=ArtifactTenantContextInfo(
                    tenant_id=scope.tenant_id, cell_id=scope.cell_id
                ),
            ),
            return_selected_profile=True,
        )

    def read_snapshot(
        self,
        scope: AccessScope,
        request: SourceUseRequest,
        ref: ArtifactRef,
        *,
        store: CoreJSONArtifactStore,
        for_model: bool = False,
    ) -> DataSnapshot:
        """Reopen one governed selected snapshot under its exact current use."""
        self._require_store(scope, store)
        effects: tuple[SourceEffect, ...] = (
            ("read", "derive", "model") if for_model else ("read", "derive", "release")
        )
        with self.rights.admit(scope, request, effects) as head:
            binding = self.rights.source_binding_for_ref(ref)
            if binding is None or binding.grant_event_sha256 != head.grant_event_sha256:
                raise SourceAccessRefusal("private_source_snapshot_binding_missing")
            snapshot = validate_core_model_json_artifact(DataSnapshot, store, ref)
            for item in (snapshot.data_ref, snapshot.data_schema_ref):
                if item is None:
                    raise SourceAccessRefusal("private_source_snapshot_binding_missing")
                child = self.rights.source_binding_for_ref(item)
                if child is None or child.grant_event_sha256 != head.grant_event_sha256:
                    raise SourceAccessRefusal("private_source_snapshot_binding_missing")
            return snapshot
