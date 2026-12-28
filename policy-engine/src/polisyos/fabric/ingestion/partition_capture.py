"""Bounded, persisted captures of finite source-partition observations.

This module composes the existing finite source owner with an exact selected
CAS witness. It records a local source cut; it does not assert live-provider
currentness, external rights, or a LIF-03 frontier commit.
"""

from __future__ import annotations

import hashlib
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import (
    ArtifactRef,
    ArtifactWriteOptions,
    CoreJSONArtifactStore,
    SchemaInfo,
    artifact_manifest_profile_sha256,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
)
from polisyos.core.canon import CanonSpec, to_canonical_bytes
from polisyos.core.security import (
    get_current_access_scope_or_none,
    get_current_cell_id,
    get_current_tenant_id_or_none,
)
from polisyos.fabric.connectors.base import ConnectionConfig
from polisyos.fabric.ingestion.source_progress import (
    FiniteSourceProgressReader,
    ReconciledSourceFrame,
    load_source_progress_witness,
)

_CAPTURE_KIND = "fabric.verified_partition_capture"
_CAPTURE_SCHEMA = SchemaInfo(name="fabric.VerifiedPartitionCapture", version="1.0")
_CAPTURE_CANON = CanonSpec(forbid_floats=False)
_CAPTURE_INPUT_ROLE = "source_progress_witness"


class _CaptureModel(BaseModel):
    """Strict immutable wire model for one finite partition observation."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class CaptureTransportIdentity(_CaptureModel):
    """Physical local transport identity bound by ``ReconciledSourceFrame``."""

    kind: Literal["finite_history_file", "jsonl_file"]
    path: str = Field(min_length=1)
    device: str = Field(min_length=1)
    inode: str = Field(min_length=1)
    connection_scope: str = Field(min_length=1)
    partition_key: str = Field(min_length=1)


class VerifiedPartitionCapture(_CaptureModel):
    """Exact persisted finite source cut with explicit limits on its scope."""

    schema_version: Literal["fabric.verified_partition_capture.v1"] = (
        "fabric.verified_partition_capture.v1"
    )
    admission_scope: Literal["finite_source_fixture"] = "finite_source_fixture"
    predicate_class: Literal["recomputed"] = "recomputed"
    production_currentness: Literal["not_established"] = "not_established"
    attempt_id: str = Field(min_length=1)
    actor_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    scope_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    tenant_id: str | None = None
    cell_id: str | None = None
    connector_id: str = Field(min_length=1)
    dataset_id: str = Field(min_length=1)
    partition_key: str = Field(min_length=1)
    version_strategy: str = Field(min_length=1)
    source_versions: tuple[str, ...] = Field(min_length=1)
    source_cut_hashes: tuple[str, ...] = Field(min_length=1)
    source_cursor: str = Field(min_length=1)
    cardinality: int = Field(ge=0)
    source_history_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    transport_identity: CaptureTransportIdentity
    transport_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    witness_ref: ArtifactRef
    witness_content_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _cut_is_bound(self) -> Self:
        if self.attempt_id != self.attempt_id.strip():
            raise ValueError("partition_capture_attempt_id_not_canonical")
        if len(self.source_versions) != len(self.source_cut_hashes):
            raise ValueError("partition_capture_history_cut_denominator_mismatch")
        if any(
            len(value) != 64 or any(char not in "0123456789abcdef" for char in value)
            for value in self.source_cut_hashes
        ):
            raise ValueError("partition_capture_history_cut_hash_invalid")
        if self.source_cursor != self.source_versions[-1]:
            raise ValueError("partition_capture_cursor_is_not_latest_owner_version")
        if self.witness_ref.kind != "fabric.source_progress_witness":
            raise ValueError("partition_capture_witness_kind_mismatch")
        if self.witness_ref.media_type != "application/json":
            raise ValueError("partition_capture_witness_media_type_mismatch")
        if self.witness_ref.manifest_profile_sha256 is None:
            raise ValueError("partition_capture_witness_selected_profile_missing")
        if self.witness_content_hash != str(self.witness_ref.artifact_id):
            raise ValueError("partition_capture_witness_content_hash_mismatch")
        if self.transport_identity.partition_key != self.partition_key:
            raise ValueError("partition_capture_transport_partition_mismatch")
        return self


def resolve_partition_capture_access_scope() -> tuple[str | None, str | None]:
    """Resolve the active tenant/cell pair from the canonical access scope.

    Authenticated ``AccessScope`` is authoritative when present. Legacy
    tenant/cell context values remain a supported fallback; if both are set,
    disagreement is rejected instead of choosing one silently.
    """

    access_scope = get_current_access_scope_or_none()
    if access_scope is not None:
        tenant_id = access_scope.tenant_id
        cell_id = access_scope.cell_id
        context_tenant = get_current_tenant_id_or_none()
        context_cell = get_current_cell_id()
        if context_tenant is not None and context_tenant != tenant_id:
            raise ValueError("partition_capture_tenant_scope_conflict")
        if context_cell is not None and context_cell != cell_id:
            raise ValueError("partition_capture_cell_scope_conflict")
        return tenant_id, cell_id
    return get_current_tenant_id_or_none(), get_current_cell_id()


def resolve_partition_capture_actor() -> str | None:
    """Hash the authenticated actor identity without persisting raw identity data.

    Host-only legacy contexts have no authenticated actor and return ``None``.
    An installed ``AccessScope`` must carry a subject, SPIFFE identity, or token
    identifier so a present-but-empty scope cannot masquerade as an actor.
    """

    access_scope = get_current_access_scope_or_none()
    if access_scope is None:
        return None
    identity = {
        "schema_version": "fabric.verified_partition_capture.actor.v1",
        "principal_type": access_scope.principal_type,
        "user_sub": access_scope.user_sub,
        "spiffe_id": access_scope.spiffe_id,
        "delegation_jti": access_scope.delegation_jti,
        "jwt_jti": access_scope.jwt_jti,
    }
    if not any(identity[name] for name in ("user_sub", "spiffe_id", "delegation_jti", "jwt_jti")):
        raise ValueError("partition_capture_actor_identity_not_established")
    return hashlib.sha256(to_canonical_bytes(identity, _CAPTURE_CANON)).hexdigest()


def _bind_current_frame(
    *, reader: FiniteSourceProgressReader, connection: ConnectionConfig
) -> tuple[ReconciledSourceFrame, str | None]:
    """Resolve the exact native finite owner and bind its actual local transport."""

    if type(reader) is not FiniteSourceProgressReader:
        raise TypeError("partition capture requires the configured finite source owner")
    if not isinstance(connection, ConnectionConfig):
        raise TypeError("partition capture requires the native connection configuration")
    tenant_id, cell_id = resolve_partition_capture_access_scope()
    frame = reader.freeze(tenant_id=tenant_id).bind_transport(
        connection, partition_key=reader.extension.partition_key
    )
    frame.assert_current()
    frame.assert_transport_current()
    if frame.transport_identity is None or frame.transport_bytes_hash is None:
        raise ValueError("partition_capture_actual_transport_not_established")
    return frame, cell_id


def _transport_identity(frame: ReconciledSourceFrame) -> CaptureTransportIdentity:
    """Validate and freeze the complete physical transport identity."""

    identity = frame.transport_identity
    if identity is None or set(identity) != {
        "kind",
        "path",
        "device",
        "inode",
        "connection_scope",
        "partition_key",
    }:
        raise ValueError("partition_capture_transport_identity_incomplete")
    return CaptureTransportIdentity.model_validate(identity)


def _scope_sha256(*, frame: ReconciledSourceFrame, cell_id: str | None) -> str:
    """Hash stable owner/configuration identity, excluding the advancing cut."""

    payload = {
        "schema_version": "fabric.verified_partition_capture.scope.v1",
        "tenant_id": frame.tenant_id,
        "cell_id": cell_id,
        "source_contract": frame.reader.source_contract.model_dump(mode="json"),
        "extension": frame.extension.model_dump(mode="json"),
        "transport_identity": _transport_identity(frame).model_dump(mode="json"),
    }
    return hashlib.sha256(to_canonical_bytes(payload, _CAPTURE_CANON)).hexdigest()


def _source_cut_hashes(frame: ReconciledSourceFrame) -> tuple[str, ...]:
    """Hash every exact ordered owner snapshot for prefix-safe local comparison."""

    snapshots = frame.fixture_payload.get("snapshots")
    if not isinstance(snapshots, (list, tuple)) or len(snapshots) != len(frame.snapshots):
        raise ValueError("partition_capture_owner_history_denominator_mismatch")
    return tuple(
        hashlib.sha256(to_canonical_bytes(snapshot, _CAPTURE_CANON)).hexdigest()
        for snapshot in snapshots
    )


def resolve_partition_capture_scope(
    *, reader: FiniteSourceProgressReader, connection: ConnectionConfig
) -> str:
    """Resolve the stable local capture scope before a caller reserves its attempt.

    The scope includes the pinned source contract, extension, active tenant/cell,
    and physical transport identity. History and transport bytes are deliberately
    excluded so an append advances within this scope; replacing the physical file
    changes its device/inode/path identity and therefore the scope.
    """

    frame, cell_id = _bind_current_frame(reader=reader, connection=connection)
    return _scope_sha256(frame=frame, cell_id=cell_id)


def require_current_partition_capture(
    capture: VerifiedPartitionCapture,
    *,
    reader: FiniteSourceProgressReader,
    connection: ConnectionConfig,
) -> None:
    """Require a selected capture to still match the current native source cut.

    Callers first load ``capture`` through ``read_verified_partition_capture``.
    This check then rebinds the real local owner and physical transport in the
    active tenant/cell scope. It proves current local fixture identity at the
    call boundary; it does not establish live-provider currentness.
    """

    if type(capture) is not VerifiedPartitionCapture:
        raise TypeError("partition currentness requires the verified capture DTO")
    try:
        frame, cell_id = _bind_current_frame(reader=reader, connection=connection)
    except ValueError as exc:
        raise ValueError("partition_capture_current_source_mismatch") from exc
    current = (
        _scope_sha256(frame=frame, cell_id=cell_id),
        frame.tenant_id,
        cell_id,
        resolve_partition_capture_actor(),
        frame.extension.connector_id,
        frame.extension.dataset_id,
        frame.extension.partition_key,
        frame.current.version.strategy.value,
        tuple(snapshot.version.value for snapshot in frame.snapshots),
        _source_cut_hashes(frame),
        frame.current.version.value,
        len(frame.current.rows),
        frame.fixture_hash,
        _transport_identity(frame),
        frame.transport_bytes_hash,
    )
    selected = (
        capture.scope_sha256,
        capture.tenant_id,
        capture.cell_id,
        capture.actor_sha256,
        capture.connector_id,
        capture.dataset_id,
        capture.partition_key,
        capture.version_strategy,
        capture.source_versions,
        capture.source_cut_hashes,
        capture.source_cursor,
        capture.cardinality,
        capture.source_history_sha256,
        capture.transport_identity,
        capture.transport_sha256,
    )
    if selected != current:
        raise ValueError("partition_capture_current_source_mismatch")
    frame.assert_current()
    frame.assert_transport_current()
    if capture.actor_sha256 != resolve_partition_capture_actor():
        raise ValueError("partition_capture_current_source_mismatch")


def capture_verified_partition_source(
    store: CoreJSONArtifactStore,
    *,
    reader: FiniteSourceProgressReader,
    connection: ConnectionConfig,
    attempt_id: str,
) -> ArtifactRef:
    """Persist one bounded source cut bound to actual transport and attempt.

    This does not write a source frontier or claim a LIF-03 conditional commit.
    The caller owns attempt reservation and compares the returned ``scope_sha256``
    with its reserved scope.
    """

    if not isinstance(attempt_id, str) or not attempt_id.strip():
        raise ValueError("partition_capture_attempt_id_required")
    if attempt_id != attempt_id.strip():
        raise ValueError("partition_capture_attempt_id_not_canonical")
    actor_sha256 = resolve_partition_capture_actor()
    frame, cell_id = _bind_current_frame(reader=reader, connection=connection)
    if actor_sha256 != resolve_partition_capture_actor():
        raise ValueError("partition_capture_actor_changed_during_capture")
    scope_sha256 = _scope_sha256(frame=frame, cell_id=cell_id)
    witness_ref = frame.witness(store)
    frame.assert_current()
    frame.assert_transport_current()
    capture = VerifiedPartitionCapture(
        attempt_id=attempt_id,
        actor_sha256=actor_sha256,
        scope_sha256=scope_sha256,
        tenant_id=frame.tenant_id,
        cell_id=cell_id,
        connector_id=frame.extension.connector_id,
        dataset_id=frame.extension.dataset_id,
        partition_key=frame.extension.partition_key,
        version_strategy=frame.current.version.strategy.value,
        source_versions=tuple(snapshot.version.value for snapshot in frame.snapshots),
        source_cut_hashes=_source_cut_hashes(frame),
        source_cursor=frame.current.version.value,
        cardinality=len(frame.current.rows),
        source_history_sha256=frame.fixture_hash,
        transport_identity=_transport_identity(frame),
        transport_sha256=frame.transport_bytes_hash or "",
        witness_ref=witness_ref,
        witness_content_hash=str(witness_ref.artifact_id),
    )
    ref = store.put_json(
        capture.model_dump(mode="json"),
        ArtifactWriteOptions(
            kind=_CAPTURE_KIND,
            media_type="application/json",
            schema=_CAPTURE_SCHEMA,
            inputs=[input_ref_from_artifact_ref(witness_ref, role=_CAPTURE_INPUT_ROLE)],
        ),
        canon_spec=_CAPTURE_CANON,
        return_selected_profile=True,
    )
    if ref.manifest_profile_sha256 is None:
        raise ValueError("partition_capture_selected_profile_missing")
    if read_verified_partition_capture(store, ref) != capture:
        raise ValueError("partition_capture_persisted_readback_mismatch")
    frame.assert_current()
    frame.assert_transport_current()
    if actor_sha256 != resolve_partition_capture_actor():
        raise ValueError("partition_capture_actor_changed_during_capture")
    return ref


def _read_selected_json(
    store: CoreJSONArtifactStore,
    ref: ArtifactRef,
    *,
    kind: str,
    schema: SchemaInfo,
) -> tuple[object, bytes]:
    """Read one exact selected Core JSON artifact with its named schema."""

    if ref.kind != kind or ref.media_type != "application/json":
        raise ValueError("partition_capture_artifact_identity_mismatch")
    if ref.manifest_profile_sha256 is None:
        raise ValueError("partition_capture_selected_profile_missing")
    try:
        manifest = store.get_manifest(ref)
    except FileNotFoundError as exc:
        raise ValueError("partition_capture_selected_manifest_mismatch") from exc
    if (
        manifest.kind != kind
        or manifest.media_type != "application/json"
        or manifest.artifact_schema != schema
        or manifest.artifact_id != ref.artifact_id
        or artifact_manifest_profile_sha256(manifest) != ref.manifest_profile_sha256
        or not store.verify(ref).ok
    ):
        raise ValueError("partition_capture_selected_manifest_mismatch")
    raw = store.get_bytes(ref)
    return load_core_json_artifact(store, ref, raw_payload_bytes=raw), raw


def read_verified_partition_capture(
    store: CoreJSONArtifactStore, ref: ArtifactRef
) -> VerifiedPartitionCapture:
    """Independently reload an exact capture and its complete persisted witness."""

    _, capture_bytes = _read_selected_json(store, ref, kind=_CAPTURE_KIND, schema=_CAPTURE_SCHEMA)
    capture = VerifiedPartitionCapture.model_validate_json(capture_bytes)
    capture_manifest = store.get_manifest(ref)
    expected_capture_inputs = [
        input_ref_from_artifact_ref(capture.witness_ref, role=_CAPTURE_INPUT_ROLE)
    ]
    if capture_manifest.inputs != expected_capture_inputs:
        raise ValueError("partition_capture_input_denominator_mismatch")

    witness, _witness_bytes = _read_selected_json(
        store,
        capture.witness_ref,
        kind="fabric.source_progress_witness",
        schema=SchemaInfo(name="fabric.FiniteSourceProgressWitness", version="1.0"),
    )
    if not isinstance(witness, dict):
        raise ValueError("partition_capture_witness_payload_invalid")
    frame = load_source_progress_witness(store, capture.witness_ref)
    transport_identity = _transport_identity(frame)
    actual_cut_hashes = _source_cut_hashes(frame)
    if (
        capture.scope_sha256 != _scope_sha256(frame=frame, cell_id=capture.cell_id)
        or capture.tenant_id != frame.tenant_id
        or (capture.connector_id, capture.dataset_id, capture.partition_key)
        != (
            frame.extension.connector_id,
            frame.extension.dataset_id,
            frame.extension.partition_key,
        )
        or capture.version_strategy != frame.current.version.strategy.value
        or capture.source_versions != tuple(snapshot.version.value for snapshot in frame.snapshots)
        or capture.source_cut_hashes != actual_cut_hashes
        or capture.source_cursor != frame.current.version.value
        or capture.cardinality != len(frame.current.rows)
        or capture.source_history_sha256 != frame.fixture_hash
        or capture.transport_identity != transport_identity
        or capture.transport_sha256 != frame.transport_bytes_hash
        or capture.witness_content_hash != str(capture.witness_ref.artifact_id)
        or witness.get("transport_sha256") != capture.transport_sha256
    ):
        raise ValueError("partition_capture_witness_binding_mismatch")
    return capture


def verify_partition_capture_successor(
    store: CoreJSONArtifactStore,
    *,
    prior_ref: ArtifactRef,
    current_ref: ArtifactRef,
) -> bool:
    """Return whether a newly persisted full source cut strictly extends its prior.

    Exact replay, an opaque-version non-advance, a non-prefix history, a new
    physical incarnation, or a different tenant/cell/configuration is not a
    successor. Corrupt or profileless receipt evidence raises instead of being
    interpreted as a negative semantic result.
    """

    prior = read_verified_partition_capture(store, prior_ref)
    current = read_verified_partition_capture(store, current_ref)
    if prior.attempt_id == current.attempt_id:
        return False
    if (
        prior.scope_sha256 != current.scope_sha256
        or prior.transport_identity != current.transport_identity
        or prior.tenant_id != current.tenant_id
        or prior.cell_id != current.cell_id
        or prior.connector_id != current.connector_id
        or prior.dataset_id != current.dataset_id
        or prior.partition_key != current.partition_key
        or prior.version_strategy != current.version_strategy
    ):
        return False
    prior_length = len(prior.source_versions)
    return (
        len(current.source_versions) > prior_length
        and current.source_versions[:prior_length] == prior.source_versions
        and current.source_cut_hashes[:prior_length] == prior.source_cut_hashes
        and current.source_cursor != prior.source_cursor
        and current.source_cursor == current.source_versions[-1]
        and current.source_history_sha256 != prior.source_history_sha256
    )


__all__ = [
    "CaptureTransportIdentity",
    "VerifiedPartitionCapture",
    "capture_verified_partition_source",
    "read_verified_partition_capture",
    "require_current_partition_capture",
    "resolve_partition_capture_access_scope",
    "resolve_partition_capture_actor",
    "resolve_partition_capture_scope",
    "verify_partition_capture_successor",
]
