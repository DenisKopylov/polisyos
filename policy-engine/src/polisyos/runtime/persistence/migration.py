"""Write and reconcile offline migration receipts against selected CAS material."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from polisyos.core.artifacts import (
    ArtifactManifest,
    ArtifactRef,
    ArtifactTenantContextInfo,
    ArtifactWriteOptions,
    EnvInfo,
    FileSystemCAS,
    ProducerInfo,
    SchemaInfo,
    artifact_ref_for_manifest,
    input_ref_from_artifact_ref,
    read_core_json_artifact,
    read_core_manifest_profile,
)
from polisyos.core.canon import CanonSpec, content_hash, to_canonical_bytes
from polisyos.core.contracts.migration import (
    MIGRATION_RECEIPT_KIND,
    MIGRATION_RECEIPT_SCHEMA,
    MigrationEnvironment,
    MigrationMaterial,
    MigrationReceipt,
    MigrationRefusal,
    MigrationRule,
    MigrationStatus,
    MigrationSuccess,
)
from polisyos.core.contracts.owned_attempt_anchor import SelectedArtifactRef
from polisyos.fabric.data_plane.record_session_migration import (
    migrate_record_session_1_to_2,
    record_session_statuses,
)
from polisyos.fabric.data_plane.replay_store import RecordSession, ReplayStore

if TYPE_CHECKING:
    from datetime import datetime


@dataclass(frozen=True)
class MigrationView:
    """One selected, verified JSON artifact with its original byte identity."""

    material: MigrationMaterial
    manifest: ArtifactManifest
    value: dict[str, Any]
    raw: bytes


def _scope(store: FileSystemCAS, tenant_id: str, cell_id: str | None) -> None:
    if (
        not tenant_id.strip()
        or (cell_id is not None and not cell_id.strip())
        or not FileSystemCAS.has_scoped_read_owner(store, tenant_id=tenant_id, cell_id=cell_id)
    ):
        raise ValueError("migration requires the expected tenant and cell")


def _ref(ref: ArtifactRef) -> ArtifactRef:
    return ArtifactRef.model_validate(ref.model_dump(mode="json"))


def read_migration_view(
    store: FileSystemCAS, ref: ArtifactRef, *, tenant_id: str, cell_id: str | None = None
) -> MigrationView:
    """Resolve a selected view, validating its bytes, schema and effective ownership."""
    _scope(store, tenant_id, cell_id)
    if ref.manifest_profile_sha256 is None:
        raise ValueError("migration requires a selected manifest profile")
    selector = _ref(ref)
    manifest, _ = read_core_manifest_profile(store, selector)
    if artifact_ref_for_manifest(manifest) != selector or manifest.artifact_schema is None:
        raise ValueError("migration manifest identity or schema mismatch")
    if manifest.tenant_context is not None and manifest.tenant_context != ArtifactTenantContextInfo(
        tenant_id=tenant_id, cell_id=cell_id
    ):
        raise ValueError("migration manifest scope mismatch")
    raw = store.get_bytes(selector)
    value = read_core_json_artifact(store, selector, raw_payload_bytes=raw).value
    if not isinstance(value, dict):
        raise ValueError("migration requires an object")
    material = MigrationMaterial(
        ref=SelectedArtifactRef.model_validate_json(selector.model_dump_json()),
        schema_name=manifest.artifact_schema.name,
        schema_version=manifest.artifact_schema.version,
        payload_sha256="sha256:" + content_hash(raw),
    )
    return MigrationView(material, manifest, value, raw)


def _options(receipt: MigrationReceipt) -> ArtifactWriteOptions:
    links = [input_ref_from_artifact_ref(receipt.source.ref, role="migration.source")]
    if isinstance(receipt.result, MigrationSuccess):
        links.append(
            input_ref_from_artifact_ref(receipt.result.target.ref, role="migration.target")
        )
    return ArtifactWriteOptions(
        kind=MIGRATION_RECEIPT_KIND,
        media_type="application/json",
        schema=SchemaInfo(name=MIGRATION_RECEIPT_SCHEMA, version=receipt.schema_version),
        producer=ProducerInfo(component=receipt.rule.converter, version=receipt.rule.version),
        env=EnvInfo(
            python=receipt.environment.python,
            platform=receipt.environment.platform,
            deps_lock_hash=receipt.environment.deps_lock_hash,
        ),
        inputs=links,
        tenant_context=ArtifactTenantContextInfo(
            tenant_id=receipt.tenant_id, cell_id=receipt.cell_id
        ),
    )


def _requires_reissue(manifest: ArtifactManifest) -> bool:
    # ReplayStore cannot issue a new authority or reinterpret an existing restriction.
    return (
        manifest.authority is not None
        or manifest.governance is not None
        or manifest.same_input_closure is not None
        or bool(manifest.warnings)
    )


def _check_receipt_manifest(view: MigrationView, receipt: MigrationReceipt) -> None:
    opts = _options(receipt)
    manifest = view.manifest
    if (
        manifest.kind != opts.kind
        or manifest.media_type != opts.media_type
        or manifest.artifact_schema != opts.schema
        or manifest.inputs != opts.inputs
        or manifest.env != opts.env
        or manifest.producer != opts.producer
        or manifest.tenant_context != opts.tenant_context
        or _requires_reissue(manifest)
    ):
        raise ValueError("migration receipt manifest mismatch")


RECORD_SESSION_RULE = MigrationRule(
    family="record_session",
    owner="team-fabric",
    converter=f"{migrate_record_session_1_to_2.__module__}.{migrate_record_session_1_to_2.__qualname__}",
    version="request-identity/1",
    source_version="1.0",
    target_version="2.0",
)


def _check_record_schema(view: MigrationView, version: str) -> None:
    item = view.material
    if (
        item.ref.kind != "fabric.record_session"
        or item.ref.media_type != "application/json"
        or item.schema_name != "polisyos.fabric.RecordSession"
        or item.schema_version != version
    ):
        raise ValueError("migration record session schema mismatch")


def _source_statuses(view: MigrationView) -> tuple[MigrationStatus, ...]:
    return record_session_statuses(view.value)


def _selected_evidence(store: FileSystemCAS, source: MigrationView) -> ArtifactRef | None:
    edges = source.manifest.inputs
    if not edges:
        return None
    if (
        len(edges) != 1
        or edges[0].role != "fabric.ingestion.evidence"
        or edges[0].manifest_profile_sha256 is None
    ):
        raise ValueError("record session migration requires selected ingestion evidence")
    edge = edges[0]
    manifest = store.get_manifest_by_profile(edge.artifact_id, edge.manifest_profile_sha256)
    ref = artifact_ref_for_manifest(manifest)
    if (
        ref.kind != "fabric.evidence_bundle"
        or input_ref_from_artifact_ref(ref, role=edge.role) != edge
    ):
        raise ValueError("record session evidence selection mismatch")
    return ref


def _check_record_lineage(source: MigrationView, target: MigrationView) -> None:
    if _requires_reissue(target.manifest) or target.manifest.inputs != source.manifest.inputs:
        raise ValueError("record session evidence lineage changed")


def _reconstruct(source: MigrationView) -> RecordSession | MigrationRefusal:
    if _requires_reissue(source.manifest):
        return MigrationRefusal(outcome="blocked", reason="record_session_owner_reissue_required")
    try:
        return migrate_record_session_1_to_2(source.value)
    except ValueError:
        return MigrationRefusal(outcome="blocked", reason="record_session_not_reconstructable")


_OUTPUT_FAILURE = MigrationRefusal(outcome="error", reason="record_session_output_io_error")


def migrate_record_session(
    store: FileSystemCAS,
    source_ref: ArtifactRef,
    *,
    tenant_id: str,
    environment: MigrationEnvironment,
    actor: str,
    origin: str,
    event_time: datetime,
    record_time: datetime,
    cell_id: str | None = None,
) -> ArtifactRef:
    """Migrate one selected v1 capture and persist the receipt as a separate audit artifact.

    An unreadable source, unknown status or missing owner cannot be attested.
    A known source with an untranslatable request retains only a refusal.
    """
    source = read_migration_view(store, source_ref, tenant_id=tenant_id, cell_id=cell_id)
    _check_record_schema(source, RECORD_SESSION_RULE.source_version)
    evidence = _selected_evidence(store, source)
    ReplayStore(store).validate_record_session_evidence(source.value["session_id"], evidence)
    converted = _reconstruct(source)
    receipt = MigrationReceipt(
        schema_version="1.0",
        source=source.material,
        rule=RECORD_SESSION_RULE,
        environment=environment,
        actor=actor,
        origin=origin,
        tenant_id=tenant_id,
        cell_id=cell_id,
        audience="migration_auditor",
        purpose="migration_verification",
        may_not_use_for=("source_admission", "publication", "execution"),
        event_time=event_time,
        record_time=record_time,
        source_statuses=_source_statuses(source),
        result=converted if isinstance(converted, MigrationRefusal) else _OUTPUT_FAILURE,
    )
    if isinstance(converted, MigrationRefusal):
        return _persist(store, receipt)
    try:
        output_ref = ReplayStore(store).save_record_session(converted, evidence_ref=evidence)
    except OSError:
        return _persist(store, receipt)
    target = read_migration_view(store, output_ref, tenant_id=tenant_id, cell_id=cell_id)
    _check_record_schema(target, RECORD_SESSION_RULE.target_version)
    _check_record_lineage(source, target)
    if (
        target.raw != to_canonical_bytes(converted.to_dict(), spec=CanonSpec(forbid_floats=False))
        or _source_statuses(target) != receipt.source_statuses
    ):
        raise ValueError("record session migration did not preserve its output")
    return _persist(
        store,
        receipt.model_copy(
            update={"result": MigrationSuccess(outcome="converted", target=target.material)}
        ),
    )


def _persist(store: FileSystemCAS, receipt: MigrationReceipt) -> ArtifactRef:
    checked = MigrationReceipt.model_validate(receipt)
    return store.put_json(
        checked.model_dump(mode="json", exclude_none=True),
        _options(checked),
        return_selected_profile=True,
    )


def read_migration_history(
    store: FileSystemCAS,
    receipt_ref: ArtifactRef,
    *,
    tenant_id: str,
    cell_id: str | None = None,
) -> MigrationReceipt:
    """Reopen the exact evidence for an audit. A past event cannot grant current use."""
    view = read_migration_view(store, receipt_ref, tenant_id=tenant_id, cell_id=cell_id)
    receipt = MigrationReceipt.model_validate_json(view.raw)
    if receipt.tenant_id != tenant_id or receipt.cell_id != cell_id:
        raise ValueError("migration receipt scope mismatch")
    _check_receipt_manifest(view, receipt)
    if receipt.rule != RECORD_SESSION_RULE:
        raise ValueError("unrecognized migration rule or converter")
    source = read_migration_view(store, receipt.source.ref, tenant_id=tenant_id, cell_id=cell_id)
    if source.material != receipt.source:
        raise ValueError("migration source does not match the selected profile")
    _check_record_schema(source, receipt.rule.source_version)
    if _source_statuses(source) != receipt.source_statuses:
        raise ValueError("migration source statuses changed")
    ReplayStore(store).validate_record_session_evidence(
        source.value["session_id"], _selected_evidence(store, source)
    )
    expected = _reconstruct(source)
    if isinstance(expected, MigrationRefusal):
        if receipt.result != expected:
            raise ValueError("migration refusal differs from owner replay")
    elif isinstance(receipt.result, MigrationRefusal):
        if receipt.result != _OUTPUT_FAILURE:
            raise ValueError("migration refusal differs from owner replay")
    else:
        target = read_migration_view(
            store, receipt.result.target.ref, tenant_id=tenant_id, cell_id=cell_id
        )
        _check_record_schema(target, receipt.rule.target_version)
        if target.material != receipt.result.target:
            raise ValueError("migration target does not match the selected profile")
        _check_record_lineage(source, target)
        if (
            target.raw
            != to_canonical_bytes(expected.to_dict(), spec=CanonSpec(forbid_floats=False))
            or _source_statuses(target) != receipt.source_statuses
        ):
            raise ValueError("migration output differs from owner replay")
    return receipt


def verify_migration(
    store: FileSystemCAS,
    receipt_ref: ArtifactRef,
    *,
    tenant_id: str,
    expected_source: ArtifactRef,
    current_rule: MigrationRule,
    expected_environment: MigrationEnvironment,
    cell_id: str | None = None,
) -> MigrationMaterial:
    """Replay an observed conversion under an independently selected current rule.

    This returns a target for migration reconciliation only. Reissue of any
    assertion in it still requires the evidence owner's current decision.
    """
    receipt = read_migration_history(store, receipt_ref, tenant_id=tenant_id, cell_id=cell_id)
    if receipt.rule != current_rule or receipt.environment != expected_environment:
        raise ValueError("migration rule or execution environment is no longer applicable")
    if _ref(receipt.source.ref) != expected_source:
        raise ValueError("migration receipt is for a different input")
    if not isinstance(receipt.result, MigrationSuccess):
        raise ValueError("migration did not produce a verified output")
    return receipt.result.target
