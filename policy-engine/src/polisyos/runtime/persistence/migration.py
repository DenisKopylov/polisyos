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
    ReadOnlyFileSystemCAS,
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


type _MigrationStore = FileSystemCAS | ReadOnlyFileSystemCAS


@dataclass(frozen=True)
class MigrationView:
    """One selected, verified JSON artifact with its original byte identity."""

    material: MigrationMaterial
    manifest: ArtifactManifest
    value: dict[str, Any]
    raw: bytes


def _scope(store: _MigrationStore, tenant_id: str, cell_id: str | None) -> None:
    if (
        type(tenant_id) is not str
        or not tenant_id.strip()
        or (cell_id is not None and (type(cell_id) is not str or not cell_id.strip()))
    ):
        raise ValueError("migration requires the expected tenant and cell")
    if type(store) is FileSystemCAS or type(store) is ReadOnlyFileSystemCAS:
        scoped_owner = store.has_scoped_read_owner(tenant_id=tenant_id, cell_id=cell_id)
    else:
        scoped_owner = False
    if not scoped_owner:
        raise ValueError("migration requires the expected tenant and cell")


def _ref(ref: ArtifactRef) -> ArtifactRef:
    return ArtifactRef.model_validate(ref.model_dump(mode="json"))


def read_migration_view(
    store: _MigrationStore, ref: ArtifactRef, *, tenant_id: str, cell_id: str | None = None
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


def requires_migration_reissue(manifest: ArtifactManifest) -> bool:
    """Identify manifest restrictions that require a new issue from the original owner."""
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
        or requires_migration_reissue(manifest)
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


def _selected_evidence(store: _MigrationStore, source: MigrationView) -> ArtifactRef | None:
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
    if (
        requires_migration_reissue(target.manifest)
        or target.manifest.inputs != source.manifest.inputs
    ):
        raise ValueError("record session evidence lineage changed")


def _reconstruct(source: MigrationView) -> RecordSession | MigrationRefusal:
    if requires_migration_reissue(source.manifest):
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
    store: _MigrationStore,
    receipt_ref: ArtifactRef,
    *,
    tenant_id: str,
    cell_id: str | None = None,
) -> MigrationReceipt:
    """Reopen a selected migration audit without granting current use.

    RecordSession receipts are replayed through their checked owner. Generic
    document receipts establish only the exact source/target CAS views and the
    restricted audit event recorded between them; current-rule applicability
    still belongs to ``verify_document_migration``.
    """
    view = read_migration_view(store, receipt_ref, tenant_id=tenant_id, cell_id=cell_id)
    receipt = MigrationReceipt.model_validate_json(view.raw)
    if receipt.tenant_id != tenant_id or receipt.cell_id != cell_id:
        raise ValueError("migration receipt scope mismatch")
    _check_receipt_manifest(view, receipt)
    if receipt.rule.family != RECORD_SESSION_RULE.family:
        _validate_document_migration_history(store, receipt, tenant_id=tenant_id)
        return receipt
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
    store: _MigrationStore,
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


# Generic offline document carriers are deliberately distinct from owner artifacts.
# Their schema version is copied from the document itself and the selected MigrationRule.
MIGRATION_DOCUMENT_SCHEMA = "polisyos.runtime.MigrationDocument"
MIGRATION_DOCUMENT_SOURCE_KIND = "runtime.migration_document.source"
MIGRATION_DOCUMENT_TARGET_KIND = "runtime.migration_document.target"
_MIGRATION_DOCUMENT_PRODUCER = "polisyos.runtime.persistence.migration"
_MIGRATION_DOCUMENT_PRODUCER_VERSION = "1.0"
_MIGRATION_DOCUMENT_CANON = CanonSpec(forbid_floats=False)
_MIGRATION_DOCUMENT_USE_LIMITS = ("source_admission", "publication", "execution")


def _document_rule(rule: MigrationRule) -> MigrationRule:
    """Revalidate a selected versioned-document rule and exclude special owner routes."""
    checked = MigrationRule.model_validate(rule)
    if checked.family == RECORD_SESSION_RULE.family:
        raise ValueError("record_session migration must use its owner-specific path")
    if checked.family == "duckdb_to_postgresql" or (
        checked.family == "run_manifest"
        and not (
            checked.owner == "team-runtime"
            and checked.converter
            == "polisyos.runtime.manifest_migrations.migrate_run_manifest_paths"
            and checked.source_version == checked.target_version == "1.0"
        )
    ):
        raise ValueError("path-only and database-copy routes cannot claim a schema conversion")
    return checked


def _document_canonical_bytes(document: dict[str, Any]) -> bytes:
    """Return the canonical JSON representation used for offline document CAS bytes."""
    if type(document) is not dict:
        raise ValueError("migration document must be a JSON object")
    return to_canonical_bytes(document, spec=_MIGRATION_DOCUMENT_CANON)


def _document_version(document: dict[str, Any], expected: str, *, role: str) -> None:
    """Require the document's real declared schema version to match the selected rule."""
    if type(document) is not dict:
        raise ValueError(f"migration {role} document must be a JSON object")
    observed = document.get("schema_version")
    if not isinstance(observed, str) or not observed.strip() or observed != expected:
        raise ValueError(f"migration {role} document schema version mismatch")


def _document_preflight(
    source: dict[str, Any],
    target: dict[str, Any],
    rule: MigrationRule,
    environment: MigrationEnvironment,
    *,
    tenant_id: str,
    actor: str,
    origin: str,
    event_time: datetime,
    record_time: datetime,
) -> tuple[MigrationRule, MigrationEnvironment, bytes, bytes]:
    """Validate the non-CAS inputs before creating either document artifact."""
    checked_rule = _document_rule(rule)
    checked_environment = MigrationEnvironment.model_validate(environment)
    if not tenant_id.strip() or not actor.strip() or not origin.strip():
        raise ValueError("document migration requires tenant, actor and origin")
    if event_time.tzinfo is None or event_time.utcoffset() is None:
        raise ValueError("migration event_time must be timezone-aware")
    if record_time.tzinfo is None or record_time.utcoffset() is None:
        raise ValueError("migration record_time must be timezone-aware")
    if record_time < event_time:
        raise ValueError("migration record precedes event")
    _document_version(source, checked_rule.source_version, role="source")
    _document_version(target, checked_rule.target_version, role="target")
    source_bytes = _document_canonical_bytes(source)
    target_bytes = _document_canonical_bytes(target)
    return checked_rule, checked_environment, source_bytes, target_bytes


def _document_options(
    environment: MigrationEnvironment,
    *,
    tenant_id: str,
    version: str,
    role: str,
) -> ArtifactWriteOptions:
    """Describe an offline carrier without assigning it source-admission authority."""
    if role == "source":
        kind = MIGRATION_DOCUMENT_SOURCE_KIND
    elif role == "target":
        kind = MIGRATION_DOCUMENT_TARGET_KIND
    else:
        raise ValueError("unknown migration document role")
    # The carrier writer is the producer of these CAS representations. The
    # transformation identity stays in MigrationRule and the receipt producer.
    return ArtifactWriteOptions(
        kind=kind,
        media_type="application/json",
        schema=SchemaInfo(name=MIGRATION_DOCUMENT_SCHEMA, version=version),
        producer=ProducerInfo(
            component=_MIGRATION_DOCUMENT_PRODUCER,
            version=_MIGRATION_DOCUMENT_PRODUCER_VERSION,
        ),
        env=EnvInfo(
            python=environment.python,
            platform=environment.platform,
            deps_lock_hash=environment.deps_lock_hash,
        ),
        tenant_context=ArtifactTenantContextInfo(tenant_id=tenant_id, cell_id=None),
    )


def _read_document_view(
    store: _MigrationStore,
    ref: ArtifactRef,
    *,
    tenant_id: str,
    rule: MigrationRule,
    environment: MigrationEnvironment,
    role: str,
) -> MigrationView:
    """Reopen one exact canonical document carrier and verify its declared profile."""
    if role == "source":
        version = rule.source_version
        expected_kind = MIGRATION_DOCUMENT_SOURCE_KIND
    elif role == "target":
        version = rule.target_version
        expected_kind = MIGRATION_DOCUMENT_TARGET_KIND
    else:
        raise ValueError("unknown migration document role")
    view = read_migration_view(store, ref, tenant_id=tenant_id)
    expected_options = _document_options(
        environment, tenant_id=tenant_id, version=version, role=role
    )
    manifest = view.manifest
    if (
        view.material.ref.kind != expected_kind
        or view.material.ref.media_type != "application/json"
        or view.material.schema_name != MIGRATION_DOCUMENT_SCHEMA
        or view.material.schema_version != version
        or manifest.kind != expected_options.kind
        or manifest.media_type != expected_options.media_type
        or manifest.artifact_schema != expected_options.schema
        or manifest.producer != expected_options.producer
        or manifest.env != expected_options.env
        or manifest.tenant_context != expected_options.tenant_context
        or manifest.inputs
        or requires_migration_reissue(manifest)
    ):
        raise ValueError(f"migration {role} document manifest mismatch")
    _document_version(view.value, version, role=role)
    if view.raw != _document_canonical_bytes(view.value):
        raise ValueError(f"migration {role} document is not canonical JSON")
    return view


def _validate_document_migration_history(
    store: _MigrationStore,
    receipt: MigrationReceipt,
    *,
    tenant_id: str,
) -> None:
    """Check historical document receipt facts against both selected CAS views.

    This is deliberately not a current-rule replay. The generic document
    writer records caller-validated bytes; the historical reader can establish
    their selected identity and receipt restrictions, while a caller that needs
    current applicability must use ``verify_document_migration``.
    """
    rule = _document_rule(receipt.rule)
    if receipt.cell_id is not None:
        raise ValueError("document migration receipt cannot carry a cell scope")
    if (
        not receipt.actor.strip()
        or not receipt.origin.strip()
        or receipt.event_time.tzinfo is None
        or receipt.event_time.utcoffset() is None
        or receipt.record_time.tzinfo is None
        or receipt.record_time.utcoffset() is None
        or receipt.record_time < receipt.event_time
    ):
        raise ValueError("document migration receipt audit metadata is invalid")
    if (
        receipt.audience != "migration_auditor"
        or receipt.purpose != "migration_verification"
        or receipt.may_not_use_for != _MIGRATION_DOCUMENT_USE_LIMITS
        or receipt.source_statuses
        or not isinstance(receipt.result, MigrationSuccess)
    ):
        raise ValueError("document migration receipt outcome or restrictions mismatch")
    if (
        receipt.source.schema_name != MIGRATION_DOCUMENT_SCHEMA
        or receipt.result.target.schema_name != MIGRATION_DOCUMENT_SCHEMA
        or receipt.source.schema_version != rule.source_version
        or receipt.result.target.schema_version != rule.target_version
    ):
        raise ValueError("document migration receipt material schema mismatch")

    source = _read_document_view(
        store,
        _ref(receipt.source.ref),
        tenant_id=tenant_id,
        rule=rule,
        environment=receipt.environment,
        role="source",
    )
    target = _read_document_view(
        store,
        _ref(receipt.result.target.ref),
        tenant_id=tenant_id,
        rule=rule,
        environment=receipt.environment,
        role="target",
    )
    if source.material != receipt.source or target.material != receipt.result.target:
        raise ValueError("document migration receipt does not match selected profiles")


def _read_document_receipt(
    store: _MigrationStore, receipt_ref: ArtifactRef, *, tenant_id: str
) -> tuple[MigrationView, MigrationReceipt]:
    """Read a generic document receipt before caller-supplied current verification."""
    view = read_migration_view(store, receipt_ref, tenant_id=tenant_id)
    if (
        view.material.ref.kind != MIGRATION_RECEIPT_KIND
        or view.material.ref.media_type != "application/json"
        or view.material.schema_name != MIGRATION_RECEIPT_SCHEMA
        or view.material.schema_version != "1.0"
    ):
        raise ValueError("unrecognized document migration receipt schema")
    receipt = MigrationReceipt.model_validate_json(view.raw)
    _check_receipt_manifest(view, receipt)
    if receipt.rule.family == RECORD_SESSION_RULE.family:
        raise ValueError("record_session migration must use its owner-specific reader")
    return view, receipt


def persist_document_migration(
    store: FileSystemCAS,
    *,
    source: dict[str, Any],
    target: dict[str, Any],
    rule: MigrationRule,
    environment: MigrationEnvironment,
    tenant_id: str,
    actor: str,
    origin: str,
    event_time: datetime,
    record_time: datetime,
) -> ArtifactRef:
    """Persist caller-validated versioned JSON documents and their restricted receipt.

    Source and target are copied as canonical JSON carriers. Their top-level
    ``schema_version`` values must be the actual versions selected by ``rule``;
    this function does not infer a version for path-only or database operations.
    The receipt is evidence of offline conversion only and grants no document use.
    """
    _scope(store, tenant_id, None)
    checked_rule, checked_environment, source_bytes, target_bytes = _document_preflight(
        source,
        target,
        rule,
        environment,
        tenant_id=tenant_id,
        actor=actor,
        origin=origin,
        event_time=event_time,
        record_time=record_time,
    )
    source_ref = store.put_json(
        source,
        _document_options(
            checked_environment,
            tenant_id=tenant_id,
            version=checked_rule.source_version,
            role="source",
        ),
        canon_spec=_MIGRATION_DOCUMENT_CANON,
        return_selected_profile=True,
    )
    source_view = _read_document_view(
        store,
        source_ref,
        tenant_id=tenant_id,
        rule=checked_rule,
        environment=checked_environment,
        role="source",
    )
    if source_view.raw != source_bytes:
        raise ValueError("migration source document changed during canonical persistence")
    target_ref = store.put_json(
        target,
        _document_options(
            checked_environment,
            tenant_id=tenant_id,
            version=checked_rule.target_version,
            role="target",
        ),
        canon_spec=_MIGRATION_DOCUMENT_CANON,
        return_selected_profile=True,
    )
    target_view = _read_document_view(
        store,
        target_ref,
        tenant_id=tenant_id,
        rule=checked_rule,
        environment=checked_environment,
        role="target",
    )
    if target_view.raw != target_bytes:
        raise ValueError("migration target document changed during canonical persistence")
    receipt = MigrationReceipt(
        schema_version="1.0",
        source=source_view.material,
        rule=checked_rule,
        environment=checked_environment,
        actor=actor,
        origin=origin,
        tenant_id=tenant_id,
        audience="migration_auditor",
        purpose="migration_verification",
        may_not_use_for=_MIGRATION_DOCUMENT_USE_LIMITS,
        event_time=event_time,
        record_time=record_time,
        source_statuses=(),
        result=MigrationSuccess(outcome="converted", target=target_view.material),
    )
    return _persist(store, receipt)


def verify_document_migration(
    store: _MigrationStore,
    receipt_ref: ArtifactRef,
    *,
    expected_source: dict[str, Any],
    expected_target: dict[str, Any],
    current_rule: MigrationRule,
    expected_environment: MigrationEnvironment,
    tenant_id: str,
    actor: str,
    origin: str,
    event_time: datetime,
    record_time: datetime,
) -> MigrationReceipt:
    """Verify one document receipt against caller-rerun owner payloads and selected CAS views.

    ``current_rule`` is explicit caller-selected verification context.
    ``read_migration_history`` separately checks the historical selected views
    without treating a recorded rule as current.
    """
    _scope(store, tenant_id, None)
    checked_rule, checked_environment, source_bytes, target_bytes = _document_preflight(
        expected_source,
        expected_target,
        current_rule,
        expected_environment,
        tenant_id=tenant_id,
        actor=actor,
        origin=origin,
        event_time=event_time,
        record_time=record_time,
    )
    receipt_view, receipt = _read_document_receipt(store, receipt_ref, tenant_id=tenant_id)
    del receipt_view  # Its selected manifest was checked by _read_document_receipt.
    if (
        receipt.rule != checked_rule
        or receipt.environment != checked_environment
        or receipt.tenant_id != tenant_id
        or receipt.cell_id is not None
        or receipt.actor != actor
        or receipt.origin != origin
        or receipt.audience != "migration_auditor"
        or receipt.purpose != "migration_verification"
        or receipt.may_not_use_for != _MIGRATION_DOCUMENT_USE_LIMITS
        or receipt.event_time != event_time
        or receipt.record_time != record_time
        or receipt.source_statuses
        or not isinstance(receipt.result, MigrationSuccess)
    ):
        raise ValueError("document migration receipt facts do not match the selected run")
    if (
        receipt.source.schema_name != MIGRATION_DOCUMENT_SCHEMA
        or receipt.result.target.schema_name != MIGRATION_DOCUMENT_SCHEMA
        or receipt.source.schema_version != checked_rule.source_version
        or receipt.result.target.schema_version != checked_rule.target_version
    ):
        raise ValueError("document migration receipt material schema mismatch")
    source_view = _read_document_view(
        store,
        _ref(receipt.source.ref),
        tenant_id=tenant_id,
        rule=checked_rule,
        environment=checked_environment,
        role="source",
    )
    target_view = _read_document_view(
        store,
        _ref(receipt.result.target.ref),
        tenant_id=tenant_id,
        rule=checked_rule,
        environment=checked_environment,
        role="target",
    )
    if (
        source_view.material != receipt.source
        or target_view.material != receipt.result.target
        or source_view.raw != source_bytes
        or target_view.raw != target_bytes
    ):
        raise ValueError("document migration receipt does not match the owner payloads")
    return receipt
